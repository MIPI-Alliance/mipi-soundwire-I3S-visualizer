"""Manual Stream Sync Point (SSP): Session.set_ssp_row re-anchors the payload phase
and persists; the GUI exposes set/step/clear. For a post-commit capture the SSPA/
SSCR was never on the wire, so interval>1 ports need the phase picked by ear.

Run: QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 -m pytest tests/test_ssp.py
"""
import os
import pathlib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile

import pytest

from swi3s_studio.session import Session
from swi3s_studio.workspace import session_from_source

pytestmark = pytest.mark.gui


def test_manual_ssp_survives_negative_interval_csv():
    """A manual SSP with a malformed config CSV (negative Interval_REG on an enabled
    port) must not crash: Interval+1 == 0 would make the interval-period LCM 0 and the
    SSP-row modulo divide by zero (SIGFPE). The decoder skips negative intervals and
    floors the period at 1."""
    from swi3s_studio.model.bus_config import demo_config
    with tempfile.TemporaryDirectory() as d:
        csv = demo_config().to_csv_file(os.path.join(d, "c.csv"))
        original = pathlib.Path(csv).read_text()
        txt = original.replace("Interval_REG,7,", "Interval_REG,-1,")
        assert txt != original and "Interval_REG,-1," in txt     # the malformed CSV was built
        bad = os.path.join(d, "bad.csv")
        pathlib.Path(bad).write_text(txt)
        s = Session.from_demo(64, config_csv=bad, ssp_row=3)   # must not SIGFPE
        assert s.ssp_row == 3


def test_ssp_row_set_persist_and_clear():
    sess = Session.from_demo(64)
    assert sess.ssp_row == -1                          # auto by default
    n = sess.audio_count

    sess.set_ssp_row(5)
    assert sess.ssp_row == 5
    assert sess.source.get("ssp_row") == 5             # persisted in the descriptor
    assert sess.audio_count == n                        # still decodes (re-groups same bits)

    sess.set_ssp_row(-1)                                # back to auto
    assert sess.ssp_row == -1
    assert "ssp_row" not in sess.source


def test_ssp_row_survives_workspace_reload():
    sess = Session.from_demo(64)
    sess.set_ssp_row(9)
    reloaded = session_from_source(sess.source)
    assert reloaded.ssp_row == 9


def test_gui_exposes_ssp_controls():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    for name in ("set_ssp_at_cursor", "step_ssp_row", "set_ssp_row_async"):
        assert hasattr(win, name), name
    # With a capture, set/step/clear re-decode on the worker path and land on their row.
    from conftest import pump_loads
    win.load_demo()
    cmds = win._session.commands
    win.cursor.set_sample(cmds[len(cmds) // 2]["start_sample"])    # a bus row, not the start
    at_cursor = win._session.bus_row_for_sample(win.cursor.sample)
    assert at_cursor >= 3 and win._session.ssp_row == -1
    win.set_ssp_at_cursor()
    pump_loads(win)
    assert win._session.ssp_row == at_cursor
    win.step_ssp_row(+1)
    pump_loads(win)
    assert win._session.ssp_row == at_cursor + 1
    win.set_ssp_row_async(-1)
    pump_loads(win)
    assert win._session.ssp_row == -1


def test_ssp_steps_pressed_while_a_re_decode_runs_each_count():
    """Three steps pressed before the first re-decode lands step from the row the latest
    request sets, so the SSP lands three rows on; a step with nothing in flight steps from
    the Session's row."""
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from conftest import pump_loads

    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()
    win.set_ssp_row_async(5)
    pump_loads(win)
    assert win._session.ssp_row == 5
    for _ in range(3):
        win.step_ssp_row(+1)                      # the first runs, the others queue
    assert win._load_thread is not None
    pump_loads(win)
    assert win._session.ssp_row == 8
    win.step_ssp_row(-1)
    pump_loads(win)
    assert win._session.ssp_row == 7


def test_ssp_redecode_keeps_audio_view():
    """Stepping the SSP must NOT re-show hidden tracks or reset the zoom — the user
    is watching one spot on one channel to judge sync."""
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from conftest import pump_loads

    from swi3s_studio.ui.main_window import MainWindow

    win = MainWindow()
    win.load_demo()
    av = win._audio_view
    lanes = list(av.channel_selection())
    assert len(lanes) >= 2, lanes                       # two tracks, to hide one
    keep = {lanes[0]}
    av.set_channel_selection(keep)                      # hide all but one
    assert av.channel_selection() == keep
    t0, t1 = av.x_range_seconds()
    av.set_x_range_seconds(t0 + (t1 - t0) * 0.4, t0 + (t1 - t0) * 0.41)   # zoom to a window
    window = av.x_range_seconds()
    win.step_ssp_row(+1)                                # re-decode (async)
    pump_loads(win)
    assert win._session.ssp_row >= 0                    # the re-decode actually ran
    assert av.channel_selection() == keep               # selection preserved
    assert av.x_range_seconds() == pytest.approx(window)   # the same window, not refit
