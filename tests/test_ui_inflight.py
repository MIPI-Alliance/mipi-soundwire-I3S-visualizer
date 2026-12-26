"""Requested decode state against live state (T-U1-prop, T-U1-gate, T-U1-struct).

T-U1-prop: each kind of re-decode is held in flight (`inflight.hold`) while an action is taken,
alone or between two requests; after it lands, the window equals `inflight.sequential`'s, the
same steps with each re-decode landing at its request: the cursor, every Link's decode inputs,
the saved workspace's Links, and what each dialog was filled with. The status line has its own
property: one landing message at most. T-U1-gate: an action that reads the decode does not
open while a re-decode runs, and opens once it lands. T-U1-struct: decode inputs are read only
where the decode is stable or through `link_intent`. Offscreen Qt.
"""
import ast
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import inflight
import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox

from swi3s_studio.ui import link_intent

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_UI = Path(__file__).resolve().parent.parent / "swi3s_studio" / "ui"


@pytest.fixture
def rec(monkeypatch, tmp_path):
    """Dialogs answered and recorded: Force Column Count's default, message boxes, and the
    file Save Workspace writes."""
    seen = {"fills": [], "path": str(tmp_path / "ws.swi3s")}

    def get_int(_parent, title, _label, default, *_a, **_k):
        seen["fills"].append((title, default))
        return 13, True
    monkeypatch.setattr(QInputDialog, "getInt", staticmethod(get_int))
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(
            lambda *_a, n=name, **_k: seen["fills"].append((n,)) or QMessageBox.Yes))
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *_a, **_k: (seen["path"], "")))
    return seen


def _win():
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    w.load_demo()
    w._on_register_edited(1, 0x40, 0x11)                 # an edit for Clear All to clear
    pump_loads(w)
    return w


_KINDS = {
    "hub_depths": lambda w: w._apply_hub_depths_async({1: 2}),
    "register_edit": lambda w: w._on_register_edited(1, 0x48, 0x5A),
    "register_clear": lambda w: w._on_register_overrides_cleared(),
    "ssp": lambda w: w.set_ssp_row_async(7),
    "force_columns": lambda w: w.force_column_count(),
    "ssp_step": lambda w: w.step_ssp_row(+1),
}


def _cursor(f):
    return lambda w: w._on_seek(int(f * w._session.last_sample()))


_OPS = {
    "cursor@0.1": _cursor(0.1), "cursor@0.5": _cursor(0.5), "cursor@0.9": _cursor(0.9),
    "save": lambda w: w.save_workspace(),
    "force_dialog": lambda w: w.force_column_count(),
    "clear_all": lambda w: w._on_register_overrides_cleared(),
    "register_edit": lambda w: w._on_register_edited(1, 0x48, 0x5B),
    "register_edit_back": lambda w: w._on_register_edited(1, 0x40, 0x11),
    "ssp_step": lambda w: w.step_ssp_row(+1),
}
_SECOND = lambda w: w.set_ssp_row_async(9)      # noqa: E731 - a second request


def _state(win, rec):
    saved = None
    if os.path.exists(rec["path"]):
        doc = json.loads(Path(rec["path"]).read_text(encoding="utf-8"))
        saved = [{k: link.get(k) for k in ("overlay", "device_hub_depths", "device_scramblers")}
                 | {"ssp_row": link["source"].get("ssp_row"),
                    "forced": link["source"].get("forced_column_sections")}
                 for link in doc["links"]]
    return {"cursor": win.cursor.sample, "inputs": inflight.inputs(win), "saved": saved,
            "fills": list(rec["fills"])}


@pytest.mark.parametrize("mode", ["single", "queued"])
@pytest.mark.parametrize("op", sorted(_OPS))
@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_in_flight_equals_sequential(monkeypatch, rec, kind, op, mode):
    steps = [_KINDS[kind]] + ([_SECOND] if mode == "queued" else []) + [_OPS[op]]
    win = _win()
    rec["fills"].clear()
    with inflight.hold(win, monkeypatch) as held:
        for step in steps:
            step(win)
        held.release()
    got = _state(win, rec)
    os.path.exists(rec["path"]) and os.remove(rec["path"])
    ref = _win()
    rec["fills"].clear()
    inflight.sequential(ref, steps)
    assert got == _state(ref, rec)
    win.close()
    ref.close()


def test_status_one_landing(monkeypatch, rec):
    """Seven SSP steps asked while a re-decode runs leave one landing message."""
    win = _win()
    win._status.setText("")
    with inflight.hold(win, monkeypatch) as held:
        for _ in range(7):
            win.step_ssp_row(+1)
        held.release()
    assert win._status.text().count("SSP") == 1, win._status.text()


@pytest.mark.parametrize("after", ["cursor_move", "link_switch"])
def test_waiting_binds_request(monkeypatch, rec, after):
    """A register edit waiting for a re-decode acts on the Link and the cursor sample it was
    asked at, whatever moves before the re-decode lands."""
    from test_links_gui import _with_added_link
    win, first, _second = _with_added_link()
    win.switch_link(0)
    win._on_seek(int(0.2 * first.last_sample()))
    asked = win.cursor.sample
    sect = first.segment_index_for_sample(asked)
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win._on_register_edited(1, 0x48, 0x5A)
        if after == "cursor_move":
            win._on_seek(int(0.9 * first.last_sample()))
        else:
            win.switch_link(1)
        held.release()
    assert first.register_overrides.get((sect, 1, 0x48)) == 0x5A
    assert not win._links[1].session.register_overrides.get((sect, 1, 0x48))


def test_waiting_save_runs_at_close(monkeypatch, rec):
    """A Save asked behind a waiting action runs when the window closes, holding every
    change asked before it."""
    win = _win()
    with inflight.hold(win, monkeypatch):
        win.set_ssp_row_async(7)
        win.force_column_count()                       # waits: it reads the decode
        win.save_workspace()                           # waits behind it, in order
        assert len(win._waiting) == 2 and not os.path.exists(rec["path"])
        win.close()
        doc = json.loads(Path(rec["path"]).read_text(encoding="utf-8"))
    assert doc["links"][0]["source"].get("ssp_row") == 7


def test_save_holds_a_step_queued_behind_an_import(monkeypatch, rec, tmp_path):
    """An SSP step, then a whole-capture config CSV import queued, then Save: the file holds
    the stepped row."""
    csv = [Path(__file__).parent / "fixtures" / "flow_control_demo.csv"]
    win = _win()
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win._request_redecode(win._session, {("config_csv", None): str(csv[0])}, "")
        win.save_workspace()
        held.release()
    doc = json.loads(Path(rec["path"]).read_text(encoding="utf-8"))
    assert doc["links"][0]["source"].get("ssp_row") == 7


def test_a_failing_waiting_action_leaves_the_list_running(monkeypatch, rec):
    """A waiting action that raises is named in the status line, and the Save waiting
    behind it, and a Save asked after, still run."""
    from swi3s_studio.ui import main_window as mw

    def boom(*_a, **_k):
        raise RuntimeError("the write broke")
    monkeypatch.setattr(mw, "write_commands_csv", boom)
    win = _win()
    lines: list = []
    real_set = win._status.setText
    monkeypatch.setattr(win._status, "setText", lambda t: lines.append(t) or real_set(t))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.export_commands()                          # waits; raises when it runs
        win.save_workspace()                           # waits behind it
        held.release()
    for _ in range(20):
        _app.processEvents()
    assert not win._waiting and os.path.exists(rec["path"])
    assert "Export Commands failed: the write broke" in lines
    os.remove(rec["path"])
    win.save_workspace()
    assert os.path.exists(rec["path"])


def test_an_action_asked_behind_an_idle_list_runs(monkeypatch, rec):
    """An action queued behind a list that no landing will drain still runs."""
    win = _win()
    win._waiting.append(link_intent.Waiting(lambda: None, False, "Earlier", win._session, 0))
    win.save_workspace()
    for _ in range(20):
        _app.processEvents()
    assert not win._waiting and os.path.exists(rec["path"])


def test_waiting_filter_gain_keeps_its_link(monkeypatch, rec):
    """Filter & Gain asked on a Link while a re-decode runs opens on that Link's audio,
    though a Link before it is removed before it runs."""
    from test_links_gui import _flow_control
    from test_links_gui import _win as links_win

    from swi3s_studio.ui import audio_process_dialog as apd
    win = links_win()
    for _ in range(3):
        win.load_session(_flow_control(win), add_link=True)
    win.switch_link(0)
    asked = win._bottom_link_state(2).audio_store
    opened = []
    monkeypatch.setattr(apd.StreamProcessingDialog, "exec",
                        lambda dlg: opened.append(dlg._store) or 0, raising=False)
    dev, dp = next(iter(asked.streams()))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.edit_stream_processing(dev, dp, link=2)
        win.remove_link(1, confirm=False)
        held.release()
    assert opened == [asked]


def test_waiting_bus_grid_export_is_its_links(monkeypatch, rec, tmp_path):
    """Export Bus Grid asked while the grid shows Link 1 exports Link 1's grid, though the
    grid is switched to Link 2 before it runs; the grid shows Link 2 after."""
    from test_links_gui import _with_added_link
    win, first, second = _with_added_link()
    win.set_group_link("grid", 0)
    win.switch_link(0)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(
        lambda *_a, **_k: (str(tmp_path / "g.svg"), "SVG (*.svg)")))
    seen = []
    monkeypatch.setattr(type(win._grid_view), "export_image",
                        lambda g, _p: seen.append((win._session, win._pane_link["grid"])))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win._for_group("grid", win.export_bus_grid)()
        win.set_group_link("grid", 1)
        drawn = win._grid_view._content_key
        held.release()
    assert seen == [(first, 0)]
    assert win._pane_link["grid"] == 1 and win._grid_view._content_key == drawn


def test_waiting_audio_export_offers_the_window_asked_at(monkeypatch, rec):
    """Export Audio asked while a re-decode runs offers its Link's store and the window the
    Audio view showed at the request, though another Link is shown and zoomed before it runs."""
    from test_links_gui import _with_added_link

    from swi3s_studio.ui import audio_export_dialog as aed
    win, _first, _second = _with_added_link()
    win.switch_link(0)
    end = win._audio_view._x_extent()[1] / win._audio_view._capture_rate
    win._audio_view.set_x_range_seconds(0.1 * end, 0.2 * end)
    _app.processEvents()
    window, store = win._audio_view.visible_sample_range(), win._audio_store
    seen = []

    class Dialog(QDialog):
        def __init__(self, st, visible_sample_range=None, **_k):
            super().__init__()
            seen.append((st, visible_sample_range))

        def exec(self):
            return 0
    monkeypatch.setattr(aed, "AudioExportDialog", Dialog)
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.export_audio()
        win.switch_link(1)
        win._audio_view.set_x_range_seconds(0.6 * end, 0.9 * end)
        held.release()
    assert len(seen) == 1 and seen[0][1] == window
    with win._as_link(0):
        assert seen[0][0] is win._audio_store and store is not None


def test_waiting_commands_export_keeps_its_scope(monkeypatch, rec, tmp_path):
    """Export Commands asked while Commands shows one Link writes that Link's table, though
    All Links is shown before it runs."""
    from test_links_gui import _with_added_link

    from swi3s_studio.ui import main_window as mw
    win, _first, _second = _with_added_link()
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *_a, **_k: (str(tmp_path / "c.csv"), "")))
    wrote = []
    monkeypatch.setattr(mw, "write_commands_csv", lambda *_a, **_k: wrote.append("one"))
    monkeypatch.setattr(mw, "write_links_commands_csv", lambda *_a, **_k: wrote.append("all"))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.export_commands()
        win.set_commands_scope_all(True)
        held.release()
    assert wrote == ["one"]


def test_waiting_save_runs_after_its_active_link_is_removed(monkeypatch, rec):
    """A Save waiting behind a decode reader belongs to the window: it runs though the Link
    active at its request is removed; the reader of that Link is not run."""
    from test_links_gui import _with_added_link
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.Yes))
    win, _first, second = _with_added_link()
    win.switch_link(0)
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.force_column_count()
        win.save_workspace()
        win.remove_link(0, confirm=False)
        held.release()
    doc = json.loads(Path(rec["path"]).read_text(encoding="utf-8"))
    assert len(doc["links"]) == 1 and not win._waiting
    assert ("information",) not in rec["fills"] and win._links[0].session is second


def test_ssp_steps_behind_a_waiting_action_add_up(monkeypatch, rec):
    """Two SSP steps asked behind a waiting decode reader each step from the row before
    them, as when run in order."""
    steps = [lambda w: w.set_ssp_row_async(7), lambda w: w.force_column_count(),
             lambda w: w.step_ssp_row(+1), lambda w: w.step_ssp_row(+1)]
    win = _win()
    with inflight.hold(win, monkeypatch) as held:
        for step in steps:
            step(win)
        held.release()
    ref = _win()
    inflight.sequential(ref, steps)
    assert win._session.source.get("ssp_row") == ref._session.source.get("ssp_row") == 9


def _ssp_mix(start, seed):
    """Set the SSP to `start` (a row, or -1 for Auto), ask a waiting decode reader, then
    1 to 9 SSP steps (-1, +1, +2), sets (Auto among them), Set SSP at Cursor and decode
    readers drawn from `seed`."""
    import random
    rng = random.Random(seed)
    steps = [lambda w: w.set_ssp_row_async(start), lambda w: w.force_column_count()]
    for _ in range(1 + seed % 9):
        r = rng.random()
        if r < 0.45:
            d = rng.choice((-1, +1, +2))
            steps.append(lambda w, d=d: w.step_ssp_row(d))
        elif r < 0.85:
            row = rng.choice((-1, 0, 2, 10))
            steps.append(lambda w, row=row: w.set_ssp_row_async(row))
        elif r < 0.93:
            steps.append(lambda w: w.force_column_count())
        else:
            steps.append(lambda w: w.set_ssp_at_cursor())
    return steps


_SSP_SEQS = {
    "set_between_steps": [lambda w: w.set_ssp_row_async(3), lambda w: w.force_column_count(),
                          lambda w: w.step_ssp_row(+1), lambda w: w.set_ssp_row_async(10),
                          lambda w: w.step_ssp_row(+1)],
    # The second step is asked from a row and runs after Auto is set: it steps from the
    # cursor's bus row.
    "auto_between_steps": [lambda w: w.set_ssp_row_async(3), lambda w: w.force_column_count(),
                           lambda w: w.step_ssp_row(+1), lambda w: w.set_ssp_row_async(-1),
                           lambda w: w.step_ssp_row(+1)],
    # Steps asked from Auto run from the row a set asked before them gives.
    "set_after_auto_then_step": [lambda w: w.set_ssp_row_async(-1),
                                 lambda w: w.force_column_count(),
                                 lambda w: w.set_ssp_row_async(5), lambda w: w.step_ssp_row(+1)],
    "steps_from_auto_add_up": [lambda w: w.set_ssp_row_async(-1), lambda w: w.step_ssp_row(+1),
                               lambda w: w.step_ssp_row(+1)],
    **{f"row_mix{seed}": _ssp_mix(3, seed) for seed in range(9)},
    **{f"auto_mix{seed}": _ssp_mix(-1, seed) for seed in range(9)},
}


def test_a_step_from_auto_reads_the_cursors_row_once_the_redecode_lands(monkeypatch, rec):
    """A step asked from Auto while a re-decode runs reads the cursor's bus row only after
    that re-decode lands, from the decode it lands."""
    win = _win()
    reads, landed = [], [False]
    real = win._ssp_step_at_cursor
    monkeypatch.setattr(win, "_ssp_step_at_cursor",
                        lambda delta: reads.append(landed[0]) or real(delta))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(-1)
        win.step_ssp_row(+1)
        landed[0] = True
        held.release()
    assert reads == [True]
    assert not win._waiting


@pytest.mark.parametrize("name", list(_SSP_SEQS))
def test_ssp_steps_and_sets_behind_a_waiting_action_land_in_order(monkeypatch, rec, name):
    """SSP steps and sets asked behind a waiting decode reader land on the row they land on
    when run in order."""
    steps = _SSP_SEQS[name]
    win = _win()
    with inflight.hold(win, monkeypatch) as held:
        for step in steps:
            step(win)
        held.release()
    ref = _win()
    inflight.sequential(ref, steps)
    assert win._session.source.get("ssp_row") == ref._session.source.get("ssp_row")


@pytest.mark.parametrize("asked", ["running", "waiting"])
def test_save_writes_only_accepted_inputs(monkeypatch, rec, tmp_path, asked):
    """A Save asked while a config CSV import that the Session refuses is running, or waiting
    behind another re-decode, writes what the Session holds once it settles, as a Save asked
    after the landing does."""
    gone = str(tmp_path / "missing.csv")
    win = _win()
    with inflight.hold(win, monkeypatch) as held:
        if asked == "running":
            win._request_redecode(win._session, {("config_csv", None): gone}, "imported")
        else:
            win.set_ssp_row_async(7)
            win._apply_config_csv_path(gone)
        win.save_workspace()
        held.release()
    for _ in range(20):
        _app.processEvents()
    doc = json.loads(Path(rec["path"]).read_text(encoding="utf-8"))
    saved = {k for k in doc["links"][0]["source"] if "csv" in k}
    assert saved == {k for k in win._session.source if "csv" in k} == set()


def test_a_waiting_action_of_a_removed_link_is_not_run(monkeypatch, rec):
    """Force Column Count waiting on a Link that is removed before it runs is not run, and
    the status line says so."""
    from test_links_gui import _with_added_link
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.Yes))
    win, _first, _second = _with_added_link()
    win.switch_link(0)
    lines: list = []
    real_set = win._status.setText
    monkeypatch.setattr(win._status, "setText", lambda t: lines.append(t) or real_set(t))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        win.force_column_count()
        win.remove_link(0, confirm=False)
        held.release()
    assert "Force Column Count was not run: its Link was removed." in lines
    assert not [f for f in rec["fills"] if f[0] == "Force Column Count"]


def test_a_drain_asked_while_draining_runs_nothing_twice(monkeypatch, rec):
    """An action run from the wait list that asks for a drain does not run the list from
    inside itself: each action runs once, in the order asked."""
    win = _win()
    ran: list = []

    def first():
        ran.append("first")
        link_intent.drain(win)                     # re-entered: returns at once
        ran.append("first done")
    for what, fn in (("First", first), ("Second", lambda: ran.append("second"))):
        win._waiting.append(link_intent.Waiting(fn, False, what, win._session,
                                                int(win.cursor.sample)))
    link_intent.drain(win)
    assert ran == ["first", "first done", "second"] and not win._waiting


# ---- T-U1-gate ----

_GATED = {"Export Capture": "export_capture", "Export Audio": "export_audio",
          "Export Commands": "export_commands", "Export Bus Grid": "export_bus_grid",
          "Export Bus Grid Settings": "export_grid_csv",
          "Open in Visualizer": "open_grid_in_visualizer",
          "Force Column Count": "force_column_count",
          "Dataport Scramblers": "scrambler_overrides_dialog", "Devices": "manage_hub_depths"}


@pytest.mark.parametrize("what", sorted(_GATED))
def test_a_decode_reader_waits_for_the_landing(monkeypatch, rec, what):
    """No dialog opens while the re-decode runs; one opens once it lands."""
    from PySide6.QtWidgets import QDialog
    win = _win()
    opened = []
    monkeypatch.setattr(QDialog, "exec", lambda self: opened.append(type(self).__name__) or 0)
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *_a, **_k: opened.append("save") or ("", "")))
    monkeypatch.setattr(QInputDialog, "getInt",
                        staticmethod(lambda *_a, **_k: opened.append("int") or (0, False)))
    with inflight.hold(win, monkeypatch) as held:
        win.set_ssp_row_async(7)
        getattr(win, _GATED[what])()
        assert opened == [] and len(win._waiting) == 1
        held.release()
    assert not win._waiting and (opened or rec["fills"] or "waits" not in win._status.text())


def test_no_load_starts_under_a_decode_reader(monkeypatch, rec):
    win = _win()
    with win._output_dialog():
        win.set_ssp_row_async(7)
        assert win._load_thread is None and len(win._load_pending) == 1
    assert win._load_thread is not None or not win._load_pending
    pump_loads(win)


def test_visualizer_exports_open_at_once(monkeypatch, rec):
    """Control: the authored grid's export reads no decode and is not held."""
    win = _win()
    calls = []
    monkeypatch.setattr(win, "export_grid", lambda grid=None: calls.append(grid))
    with inflight.hold(win, monkeypatch):
        win.set_ssp_row_async(7)
        win.export_authored_grid()
        assert calls == [win._viz_grid]


# ---- T-U1-struct ----
_INPUT_READS = {"scrambler_overrides", "hub_depths", "register_overrides",
                "forced_column_sections", "csv_sections", "csv_section_at"}
_SOURCE_KEYS = {"ssp_row", "forced_column_sections", "config_csv"}
# (file, function): a read with its purpose, where the decode inputs are read live.
_ALLOWED = {
    ("main_window.py", "_update_remove_region_csv"),       # the menu item's label
    ("main_window.py", "_band_segments"),                  # a region label's CSV name
    ("devices_dialog.py", "__init__"),                     # the dialog's own result
    ("devices_dialog.py", "accept"),
    ("workspace_controller.py", "_commit"),                # the open path
    ("workspace_controller.py", "build_link_session"),
}


def _decorated_idle(fn) -> bool:
    return any(isinstance(d, ast.Call) and getattr(d.func, "id", "") == "when_idle"
               for d in fn.decorator_list)


def test_decode_inputs_are_read_where_the_decode_is_stable():
    found = []
    for path in sorted(_UI.glob("*.py")):
        if path.name == "link_intent.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or _decorated_idle(fn):
                continue
            for node in ast.walk(fn):
                hit = (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                       and node.attr in _INPUT_READS)
                if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
                        and node.value.attr == "source"):
                    k = node.slice
                    hit = not isinstance(k, ast.Constant) or k.value in _SOURCE_KEYS
                if hit and (path.name, fn.name) not in _ALLOWED:
                    found.append(f"{path.name}:{node.lineno} {fn.name}")
    assert sorted(set(found)) == []
