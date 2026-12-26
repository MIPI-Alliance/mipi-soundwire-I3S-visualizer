"""Saved values the UI reads: a Link's stream colours, the pane notes that name a saved value,
the Capture-not-found box, and the line-style settings. Each is read through `untrusted`, and a
note never prints a saved value longer than `untrusted.shown` does. Offscreen Qt."""
import gc
import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import hostile_values as hv
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from swi3s_studio import import_notes, untrusted
from swi3s_studio.model.registers import DEVICE_COUNT
from swi3s_studio.ui import line_style, view_state

pytestmark = pytest.mark.gui

_GOOD = [1, 2, "dark", "#112233"]


@pytest.mark.parametrize("field", [0, 1])
@pytest.mark.parametrize("literal", [t for t, _ in hv.NUMBERS], ids=[n for _, n in hv.NUMBERS])
def test_a_stream_colour_row_reads_whole_numbers_in_range(field, literal):
    """Every hostile number at the device or the data-port field: the row is read only when
    the number is a whole one in range (device 0..11, data port 0..15), as `untrusted.whole`
    reads it; nothing raises."""
    text = json.dumps([_GOOD]).replace(f"{_GOOD[field]},", f"{literal},", 1)
    entries, _ = untrusted.loads(text, source="t", max_chars=1 << 20)
    hi = DEVICE_COUNT - 1 if field == 0 else 15
    want = untrusted.whole(entries[0][field], 0, hi)
    got = line_style.overrides_from_json(entries)
    if want is None:
        assert got == {}
    else:
        key = (want, 2, "dark") if field == 0 else (1, want, "dark")
        assert got == {key: "#112233"}


@pytest.mark.parametrize("row", [[12, 2, "dark", "#112233"], [-1, 2, "dark", "#112233"],
                                 [1, 16, "dark", "#112233"], [1, 2, "dusk", "#112233"],
                                 [1, 2, "dark", "#1122"], [1, 2, "dark"], "1,2,dark,#112233",
                                 [1, 2, ["dark"], "#112233"]])
def test_a_stream_colour_row_out_of_range_is_unread(row):
    assert line_style.overrides_from_json([row, _GOOD]) == {(1, 2, "dark"): "#112233"}


@pytest.fixture(scope="module")
def win():
    from swi3s_studio.ui.main_window import MainWindow
    QApplication.instance() or QApplication([])
    w = MainWindow()
    w.load_demo()
    yield w
    w.close()
    w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    w.__dict__.clear()                    # what the window's cancelled timers still hold
    gc.collect()


_HUGE = "x" * 100_000
# (pane attribute, restore, saved entry holding a 100,000-character value at one note site)
_SITES = {
    "commands_sort_order": ("_cmd_view", view_state.restore_commands_header,
                            {"sort": ["Opcode", _HUGE]}),
    "commands_sort": ("_cmd_view", view_state.restore_commands_header, {"sort": [_HUGE, 0]}),
    "samples_op": ("_sample_view", view_state.restore_samples, {"op": _HUGE}),
    "registers_device": ("_reg_view", view_state.restore_registers, {"device": _HUGE}),
    "registers_open_block": ("_reg_view", view_state.restore_registers,
                             {"expanded": [[_HUGE]] * 1000}),
    "registers_filter": ("_reg_view", view_state.restore_registers, {"hidden": [_HUGE] * 1000}),
    "registers_width": ("_reg_view", view_state.restore_registers,
                        {"col_widths": {_HUGE: 10}}),
    "timing_region": ("_eye_view", view_state.restore_timing, {"region": _HUGE}),
}


@pytest.mark.parametrize("site", sorted(_SITES))
def test_view_state_notes_clipped(win, site):
    """A 100,000-character value (or 1,000 of them) at each note site: one note, no longer
    than the shared note limit."""
    attr, restore, saved = _SITES[site]
    with import_notes.collect() as notes:
        restore(getattr(win, attr), saved, source="ws.json")
    assert notes, site
    assert all(len(n.message) <= hv.NOTE_LIMIT for n in notes), [len(n.message) for n in notes]


def test_missing_capture_box_plain(win, monkeypatch):
    """The Capture-not-found box shows the Link name as typed and a saved path clipped."""
    seen = {}

    def fake_exec(box):
        seen["text"], seen["format"] = box.text(), box.textFormat()
        return 0
    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    win._workspace_ctl._ask_missing_capture("<b>x</b>", "/" + "p" * 10_000, 0)
    assert seen["format"] == Qt.PlainText
    assert seen["text"].startswith("<b>x</b>'s capture file")
    assert len(seen["text"]) < 200


def test_a_missing_config_csv_is_named_as_one(win, monkeypatch, tmp_path):
    """A reopen asks about a workspace's missing config CSV, global or on a region, as a
    config CSV, and about a missing capture as a capture file."""
    from swi3s_studio.workspace import Workspace
    seen = []

    def fake_exec(box):
        seen.append(box.text().split(" was not found")[0])
        return 0
    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    gone = str(tmp_path / "gone.csv")
    ws = Workspace.single({"type": "sal", "path": str(tmp_path / "cap.sal"),
                           "config_csv": gone, "config_csv@0": gone})
    assert win._workspace_ctl._locate_missing_captures(ws, str(tmp_path / "w.swi3s")) is None
    assert seen == ["Link 1's capture file"]
    seen.clear()
    for source in ({"type": "demo", "config_csv": gone}, {"type": "demo", "config_csv@0": gone}):
        ws.links[0].source = source
        assert win._workspace_ctl._locate_missing_captures(ws, str(tmp_path / "w.swi3s")) is None
    assert seen == ["Link 1's config CSV"] * 2


@pytest.mark.parametrize("stored", ["{", "[" * 300 + "]" * 300, "x" * (1 << 17), "[1, 2]",
                                    '{"dark": {"dp": ["#zzzzzz"]}}'],
                         ids=["not_json", "deep", "long", "list", "bad_hex"])
def test_line_style_settings_that_do_not_read_are_unset(stored):
    """A stored colour or weight setting that is not JSON, too deep, too long or the wrong
    shape reads as unset: every pane takes the default."""
    QApplication.instance() or QApplication([])
    s = QSettings()
    s.setValue(line_style.COLOR_KEY, stored)
    s.setValue(line_style.WEIGHT_KEY, stored)
    s.sync()
    line_style.reset_cache()
    try:
        assert line_style.palette("dp", "dark") == line_style.defaults("dp", "dark")
        assert line_style.weight("audio") == line_style.DEFAULT_WEIGHTS["audio"]
    finally:
        s.remove(line_style.COLOR_KEY)
        s.remove(line_style.WEIGHT_KEY)
        line_style.reset_cache()
