"""View state with one owner that outlives the widgets:

- the Commands filter remembered for a Link, or saved, is the one the proxy applies (or holds
  as refused), never the box's text;
- the Audio pane's window is the pane's (`AudioView._window`), kept with no track, through
  rebuilds and through SSP steps, and written once per pan;
- bookmark lines belong to their track;
- Hide Clock is kept per Link and saved with its workspace.
Offscreen Qt."""
import json
import os
import random
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication, QFileDialog
from test_links_gui import _with_added_link

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])


def _type_filter(win, text, apply=True):
    win._filter_expression_box()
    win._expr_edit.setText(text)
    if apply:
        win._apply_expr_filter()


def _save(win, tmp_path, monkeypatch, name="ws.swi3s"):
    path = str(tmp_path / name)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    win.save_workspace()
    return path


def _open(path, monkeypatch):
    from swi3s_studio.ui.main_window import MainWindow
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (path, ""))
    w = MainWindow()
    w.open_workspace()
    pump_loads(w, seconds=60.0)
    return w


# ---- the Commands filter ----
@pytest.mark.parametrize("path", ["switch", "all_links", "save"])
@pytest.mark.parametrize("depth", [40, 330, 3000])
def test_remembered_is_applied(tmp_path, monkeypatch, depth, path):
    """A typed expression the proxy refuses leaves the applied filter "ping" in use; that is
    what a Link switch, All Links on and off, and Save remember."""
    win, _a, _b = _with_added_link()
    win.switch_link(0)
    _type_filter(win, "ping")
    _type_filter(win, "(" * depth + "write")
    if path == "switch":
        win.switch_link(1)
        win.switch_link(0)
        got = win._cmd_proxy.filter_text()
    elif path == "all_links":
        win.set_commands_scope_all(True)
        win.set_commands_scope_all(False)
        got = win._cmd_proxy.filter_text()
    else:
        doc = json.loads(Path(_save(win, tmp_path, monkeypatch)).read_text(encoding="utf-8"))
        got = doc["links"][0]["view"]["commands"]["filters"]["text"]
    assert got == "ping"


@pytest.mark.parametrize("text", ["write", "(" * 32 + "write"])
def test_a_pending_debounce_is_applied_before_it_is_remembered(text):
    """Control: an expression still waiting on its debounce is applied, then remembered."""
    win, _a, _b = _with_added_link()
    win.switch_link(0)
    _type_filter(win, text, apply=False)
    assert win._expr_timer.isActive()
    win.switch_link(1)
    win.switch_link(0)
    assert win._cmd_proxy.filter_text() == text


def test_refused_filter_kept(tmp_path, monkeypatch):
    """A saved expression past the limits: reopened, the box shows it, the note says why, and
    a re-save writes it back unchanged."""
    win, _a, _b = _with_added_link()
    win.switch_link(0)
    doc = json.loads(Path(_save(win, tmp_path, monkeypatch)).read_text(encoding="utf-8"))
    deep = "(" * 40 + "write"
    doc["links"][0]["view"]["commands"]["filters"]["text"] = deep
    edited = tmp_path / "edited.swi3s"
    edited.write_text(json.dumps(doc), encoding="utf-8")
    w = _open(str(edited), monkeypatch)
    w.switch_link(0)
    w._filter_expression_box()
    assert w._expr_edit.text() == deep and "at most 32" in w._expr_note.text()
    assert w._cmd_proxy.filter_text() == "" and w._cmd_proxy.refused_text == deep
    again = json.loads(Path(_save(w, tmp_path, monkeypatch, "again.swi3s"))
                       .read_text(encoding="utf-8"))
    assert again["links"][0]["view"]["commands"]["filters"]["text"] == deep


# ---- the Audio window ----
@pytest.fixture
def win():
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    w.show()
    w.load_demo()
    _app.processEvents()
    yield w
    w.close()


def _zoom(av, a=0.40, b=0.45):
    t0, t1 = av.x_range_seconds()
    av.set_x_range_seconds(t0 + (t1 - t0) * a, t0 + (t1 - t0) * b)
    return av.x_range_seconds()


def _seq_hide_show(win, av, window):
    keep = sorted(av.channel_selection())
    av.set_channel_selection(set())
    av.set_channel_selection({keep[0]})
    return av.x_range_seconds()


def _seq_range_on_empty(win, av, window):
    av.set_channel_selection(set())
    t0, t1 = window
    av.set_x_range_seconds(t0, (t0 + t1) / 2)
    av.set_channel_selection(set(av._checks))
    return av.x_range_seconds(), (t0, (t0 + t1) / 2)


def _seq_save_all_hidden(win, av, window):
    from swi3s_studio.ui import view_state
    av.set_channel_selection(set())
    return tuple(view_state.audio_state(av)["x_range_s"])


def _seq_ssp_all_hidden(win, av, window):
    av.set_channel_selection(set())
    win.step_ssp_row(+1)
    pump_loads(win)
    return win._audio_view.x_range_seconds()


def _seq_export_range(win, av, window):
    av.set_channel_selection(set())
    s0, s1 = av.visible_sample_range()
    rate = av._capture_rate
    return s0 / rate, s1 / rate


_SEQS = {"hide_all_show_one": _seq_hide_show, "range_on_empty": _seq_range_on_empty,
         "save_all_hidden": _seq_save_all_hidden, "ssp_all_hidden": _seq_ssp_all_hidden,
         "export_all_hidden": _seq_export_range}


@pytest.mark.parametrize("seq", sorted(_SEQS))
def test_window_owned_by_pane(win, seq):
    av = win._audio_view
    window = _zoom(av)
    got = _SEQS[seq](win, av, window)
    want = window
    if isinstance(got, tuple) and len(got) == 2 and isinstance(got[0], tuple):
        got, want = got
    assert got == pytest.approx(want, rel=1e-6, abs=1e-6)


@pytest.mark.parametrize("req", [(-1.0, 2.0), (-0.25, 0.25), (0.75, 1.25), (0.3, 0.1)],
                         ids=["wider", "across_start", "across_end", "inverted"])
def test_window_is_the_range_shown(win, req):
    """A window asked past the data, or inverted, is clamped as the tracks show it; the
    pane's window, its visible range and the saved range are what the tracks show."""
    from swi3s_studio.ui import view_state
    av = win._audio_view
    rate, end = av._capture_rate, av._x_extent()[1] / av._capture_rate
    av.set_x_range_seconds(0.0, end / 2)
    for _ in range(2):                # the second asks for the range already shown
        av.set_x_range_seconds(req[0] * end, req[1] * end)
        _app.processEvents()
    x0, x1 = av._link.getViewBox().viewRange()[0]
    assert av.x_range_seconds() == pytest.approx((x0 / rate, x1 / rate))
    assert av.visible_sample_range() == (int(max(0, x0)), int(max(0, x1)))
    assert view_state.audio_state(av)["x_range_s"] == pytest.approx([x0 / rate, x1 / rate])


def test_saved_window_past_the_data_reads_back_clamped(win):
    from swi3s_studio.ui import view_state
    av = win._audio_view
    end = av._x_extent()[1] / av._capture_rate
    view_state.restore_audio(av, {"x_range_s": [-1.0, 100.0]})
    _app.processEvents()
    assert view_state.audio_state(av)["x_range_s"] == pytest.approx([0.0, end])


def test_window_kept_through_a_link_round_trip_with_all_hidden():
    w, _a, _b = _with_added_link()
    w.switch_link(0)
    av = w._audio_view
    window = _zoom(av)
    av.set_channel_selection(set())
    w.switch_link(1)
    w.switch_link(0)
    assert w._audio_view.x_range_seconds() == pytest.approx(window)


def _toggle_spectrogram(av):
    key = sorted(av.channel_selection())[0]
    av.set_spectrogram_channels({key})


_REBUILDS = {"hide_one": lambda av: av.set_channel_selection(set(sorted(av._checks)[1:])),
             "show_one": lambda av: (av.set_channel_selection({sorted(av._checks)[0]}),
                                     av.set_channel_selection(set(av._checks))),
             "spectrogram": _toggle_spectrogram,
             "vertical_zoom": lambda av: av._vzoom_btn.setChecked(not av._vzoom_btn.isChecked())}


@pytest.mark.parametrize("change", sorted(_REBUILDS))
def test_window_survives_rebuild(win, change):
    av = win._audio_view
    window = _zoom(av)
    _REBUILDS[change](av)
    assert av.x_range_seconds() == pytest.approx(window)
    x0, x1 = av._plots[0][0].viewRange()[0]
    rate = av._capture_rate
    assert (x0 / rate, x1 / rate) == pytest.approx(window)


def test_follower_echo_single_write(win, monkeypatch):
    """A pan on a following track writes the window once, through the first track."""
    av = win._audio_view
    _zoom(av)
    writes = []
    real = type(av)._on_window

    def counting(self, vb, rng):
        writes.append(tuple(rng))
        real(self, vb, rng)
    monkeypatch.setattr(type(av), "_on_window", counting)
    av._clear_tracks()
    av._rebuild_plots()
    assert len(av._plots) >= 2 and writes == []
    follower = av._plots[1][0]
    x0, x1 = follower.viewRange()[0]
    follower.setXRange(x0 + 10, x1 + 10, padding=0)
    assert len(writes) == 1


_WINDOWS = [(0.0, 0.05), (0.10, 0.11), (0.333, 0.334), (0.5, 0.9), (0.95, 1.0), (0.2, 0.2001)]


@pytest.mark.parametrize("w", _WINDOWS, ids=[f"{a}-{b}" for a, b in _WINDOWS])
def test_ssp_holds_window(win, w):
    """Three SSP steps keep the window exactly."""
    av = win._audio_view
    window = _zoom(av, *w)
    for _ in range(3):
        win.step_ssp_row(+1)
        pump_loads(win)
        assert win._audio_view.x_range_seconds() == pytest.approx(window, rel=1e-9, abs=1e-12)


# ---- bookmark lines ----
def test_bookmark_lines_belong_to_their_track(win):
    """300 seeded rebuilds with bookmarks moving: each track shows one line per bookmark, at
    its sample, and no line is on a track that is gone."""
    av = win._audio_view
    rng = random.Random(114)
    keys = sorted(av._checks)
    gone = []
    for i in range(300):
        av.set_channel_selection(set(rng.sample(keys, rng.randint(1, len(keys)))))
        marks = [(rng.randrange(0, 40_000), lb) for lb in rng.sample("ABCD", rng.randint(0, 4))]
        av.set_bookmarks(marks)
        want = {lb: s for s, lb in marks}
        for plot, *_r in av._plots:
            lines = plot.bookmark_lines
            assert {lb: int(ln.value()) for lb, ln in lines.items()} == want
            assert all(ln.scene() is plot.scene() for ln in lines.values())
        gone.extend(p for p, *_r in av._plots if i % 50 == 0)
    live = [q for q, *_ in av._plots]
    left = [p for p in gone if p not in live]
    assert left and all(ln.scene() not in {q.scene() for q in live}
                        for p in left for ln in p.bookmark_lines.values())


# ---- Hide Clock ----
@pytest.mark.parametrize("pattern", [(True, False), (False, True), (False, False)])
@pytest.mark.parametrize("path", ["switch", "reopen", "all_links"])
def test_hide_clock_per_link(tmp_path, monkeypatch, pattern, path):
    """Each Link's Hide Clock is its own, through a Link switch, a reopen, and the All Links
    lanes on and off."""
    win, _a, _b = _with_added_link()
    for k, on in enumerate(pattern):
        win.switch_link(k)
        win._raw_view.set_show_clock(on)
    win.switch_link(0)
    if path == "reopen":
        win = _open(_save(win, tmp_path, monkeypatch), monkeypatch)
    elif path == "all_links":
        win.set_bottom_scope_all(True)
        win.set_bottom_scope_all(False)
    got = []
    for k in range(2):
        win.switch_link(k)
        got.append(win._raw_view.show_clock)
    assert tuple(got) == pattern


def test_a_window_wide_clock_is_the_default_for_links_with_none(tmp_path, monkeypatch):
    """Control: a workspace with only the window-wide flag applies it to every Link."""
    win, _a, _b = _with_added_link()
    doc = json.loads(Path(_save(win, tmp_path, monkeypatch)).read_text(encoding="utf-8"))
    doc["view"]["show_clock"] = False
    for link in doc["links"]:
        link["view"].get("capture", {}).pop("show_clock", None)
    p = tmp_path / "old.swi3s"
    p.write_text(json.dumps(doc), encoding="utf-8")
    w = _open(str(p), monkeypatch)
    for k in range(2):
        w.switch_link(k)
        assert w._raw_view.show_clock is False


def test_a_range_change_over_a_closed_store_draws_nothing(win):
    """A range change that arrives once the Audio pane's store is closed, as one can while the
    window closes, draws nothing and raises nothing."""
    av = win._audio_view
    store = av._store
    _zoom(av)
    store.close()
    errors: list = []
    real = sys.excepthook
    sys.excepthook = lambda *a: errors.append(a[1])
    try:
        x0, x1 = av._link.getViewBox().viewRange()[0]
        av._link.setXRange(x0 + 1, x1 + 1, padding=0)
        _app.processEvents()
    finally:
        sys.excepthook = real
    assert errors == []
