"""A setting changed while a workspace opens is kept: the open applies its saved values when
the last Link settles, except those the user changed after the first Link appeared, and one
note names them. A geometry setting counts as changed only after the user input that changes
it, so the window's own layout passes keep nothing. Offscreen Qt."""
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import inflight
import pytest
from conftest import pump_loads
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog
from test_links_gui import _with_added_link

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """A two-Link workspace file, saved with distinctive values."""
    win, _a, _b = _with_added_link()
    win._links[0].name = "Alpha"
    win._grid_rows_edit.setText("32")
    win._on_grid_rows_edit()
    path = str(tmp_path / "ws.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    win.save_workspace()
    win.close()
    return path


def _opening(path, monkeypatch, size=None):
    """A window opening `path`, held after its first Link has appeared."""
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    if size:
        w.resize(*size)
    w.show()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (path, ""))
    return w


def _open_with(path, monkeypatch, change, size=None, turns=0):
    """Open `path`, apply `change(win)` once the first Link has appeared and the events it
    posted have run (and `turns` more passes of the event loop), release the rest; return
    the window and the notes the open gave."""
    w = _opening(path, monkeypatch, size)
    notes: list = []
    monkeypatch.setattr(w, "show_import_warnings", lambda found, *_a: notes.extend(found))
    with inflight.hold(w, monkeypatch, kind="add") as held:
        w.open_workspace()
        while not (len(w._links) == 1 and w._load_kind == "add" and w._load_thread):
            _app.processEvents()
        for _ in range(1 + turns):          # the events the first Link posted run first
            _app.processEvents()
        change(w)
        held.release()
        pump_loads(w)
    return w, notes


def _set_name(w):
    w._links[0].name = "Changed"


def _rows(w):
    w._grid_rows_edit.setText("48")
    w._on_grid_rows_edit()


_CASES = {
    "link_name": (_set_name, lambda w: w._links[0].name, "Changed"),
    "offset": (lambda w: w.set_link_offset(0, 1_000_000) if hasattr(w, "set_link_offset")
               else setattr(w._links[0], "offset_ps", 1_000_000),
               lambda w: w._links[0].offset_ps, 1_000_000),
    "rows_to_draw": (_rows, lambda w: w._grid_rows, 48),
    "tx_map": (lambda w: w._toggles_btn.setChecked(True), lambda w: w._tx_map, True),
    "hide_clock": (lambda w: w._raw_view.set_show_clock(False),
                   lambda w: w._raw_view.show_clock, False),
    "show_rsp": (lambda w: w._raw_view._cds_btn.setChecked(True),
                 lambda w: w._raw_view._cds_btn.isChecked(), True),
    "mode": (lambda w: w._mode_mgr.switch_to("Timing"), lambda w: w._mode_mgr.current(),
             "Timing"),
    "cursor": (lambda w: w._on_seek(12345), lambda w: w.cursor.sample, 12345),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_change_during_open_kept(saved, monkeypatch, case):
    change, read, want = _CASES[case]
    w, notes = _open_with(saved, monkeypatch, change)
    w.switch_link(0) if case in ("hide_clock", "show_rsp") else None
    assert read(w) == want
    assert any("Kept the changes" in n.message for n in notes), [n.message for n in notes]


def test_untouched_settings_are_applied(saved, monkeypatch):
    """Control: with nothing changed, the saved values are applied and nothing is kept."""
    w, notes = _open_with(saved, monkeypatch, lambda w: None)
    assert w._links[0].name == "Alpha" and w._grid_rows == 32
    assert not any("Kept the changes" in n.message for n in notes)


@pytest.mark.parametrize("turns", [0, 1, 5])
@pytest.mark.parametrize("size", [None, (1920, 1080), (1280, 720)],
                         ids=["default", "1920x1080", "1280x720"])
def test_open_no_user_action_dirty_empty(saved, monkeypatch, size, turns):
    """The window's own layout passes during the open keep nothing."""
    w, notes = _open_with(saved, monkeypatch, lambda w: None, size=size, turns=turns)
    assert not any("Kept the changes" in n.message for n in notes), [n.message for n in notes]
    assert w._links[0].name == "Alpha"


def test_user_resize_kept(saved, monkeypatch):
    """A resize from the window system (the QWindow resized, as a platform resize does) is
    the user's: the size is kept."""
    w, _notes = _open_with(saved, monkeypatch,
                           lambda w: w.windowHandle().resize(1111, 777))
    assert (w.width(), w.height()) == (1111, 777)


def test_programmatic_resize_is_not_kept(saved, monkeypatch):
    """Control: a resize that is not spontaneous counts for nothing."""
    w, notes = _open_with(saved, monkeypatch, lambda w: w.resize(1111, 777))
    assert not any("geometry" in n.message for n in notes)


def test_user_timeline_drag_kept(saved, monkeypatch):
    """A press on the main window where no child is under it (a dock separator), then the
    timeline resized, is the user's: the layout is kept."""
    def drag(w):
        x = w.width() // 2
        y = next(y for y in range(w.height()) if w.childAt(QPoint(x, y)) is None)
        QTest.mousePress(w, Qt.LeftButton, pos=QPoint(x, y))
        QTest.mouseRelease(w, Qt.LeftButton, pos=QPoint(x, y))
        w.resizeDocks([w._timeline_dock], [200], Qt.Vertical)
    w, notes = _open_with(saved, monkeypatch, drag)
    msg = " ".join(n.message for n in notes)
    assert "Kept the changes" in msg and ("timeline_height" in msg or "docks" in msg), msg


def test_save_during_open_is_refused_at_the_request(saved, monkeypatch, tmp_path):
    """A Save asked while a workspace opens is refused when asked, with another action
    waiting too: nothing is queued for later, so nothing is written once it has opened or at
    Quit."""
    from PySide6.QtWidgets import QInputDialog, QMessageBox
    boxes: list = []
    monkeypatch.setattr(QMessageBox, "information",
                        staticmethod(lambda *a, **_k: boxes.append(a[1]) or QMessageBox.Ok))
    monkeypatch.setattr(QInputDialog, "getInt", staticmethod(lambda *_a, **_k: (13, True)))
    later = str(tmp_path / "later.swi3s")
    seen: dict = {}

    def save(w):
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (later, ""))
        w.force_column_count()
        w.save_workspace()
        seen["waiting"] = [e.what for e in w._waiting]
        seen["boxes"] = list(boxes)
    w, _notes = _open_with(saved, monkeypatch, save)
    w.close()
    assert "Save Workspace" not in seen["waiting"]
    assert seen["boxes"] == ["Workspace opening"] and not os.path.exists(later)


def test_a_kept_leaf_keeps_only_itself(tmp_path, monkeypatch):
    """Hide Clock changed during the open is kept, and the rest of that Link's saved view,
    its Commands filter, is applied; the note names Hide Clock only."""
    win, _a, _b = _with_added_link()
    win.switch_link(0)
    win._cmd_proxy.set_text("ping")
    path = str(tmp_path / "ws.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    win.save_workspace()
    win.close()
    w, notes = _open_with(path, monkeypatch, lambda w: w._raw_view.set_show_clock(False))
    w.switch_link(1)
    w.switch_link(0)
    kept = [n.message for n in notes if "Kept the changes" in n.message]
    assert w._cmd_proxy.filter_text() == "ping" and not w._raw_view.show_clock
    assert len(kept) == 1 and "show_clock" in kept[0] and "filters" not in kept[0], kept


def test_user_column_drag_kept(saved, monkeypatch):
    """A press on the Commands header, as the window system delivers it (to the header's
    viewport), then a column resized, is the user's: the width is kept."""
    def drag(w):
        hdr = w._cmd_view.horizontalHeader()
        c = next(i for i in range(hdr.count()) if not hdr.isSectionHidden(i))
        at = hdr.mapTo(w, QPoint(hdr.sectionViewportPosition(c) + hdr.sectionSize(c) - 1,
                                 hdr.height() // 2))
        QTest.mousePress(w.windowHandle(), Qt.LeftButton, pos=at)
        QTest.mouseRelease(w.windowHandle(), Qt.LeftButton, pos=at)
        hdr.resizeSection(c, 211)
        seen["c"] = c
    seen: dict = {}
    w, notes = _open_with(saved, monkeypatch, drag)
    msg = " ".join(n.message for n in notes)
    w.set_group_link("commands", 0)                    # the Link it was dragged on
    assert w._cmd_view.horizontalHeader().sectionSize(seen["c"]) == 211, msg
    assert "col_widths" in msg, msg


def test_link_switch_kept(tmp_path, monkeypatch):
    """The active Link switched while a three-Link workspace opens, two Links loaded, stays
    active; the note names it."""
    import functools
    import threading

    from test_links_gui import _flow_control
    win, _a, _b = _with_added_link()
    win.load_session(_flow_control(win), add_link=True)
    win.switch_link(2)
    path = str(tmp_path / "ws3.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    win.save_workspace()
    win.close()
    w = _opening(path, monkeypatch)
    notes: list = []
    monkeypatch.setattr(w, "show_import_warnings", lambda found, *_a: notes.extend(found))
    gates: list = []
    real = w._load_async

    def load_async(factory, *a, **kw):
        if kw.get("kind") == "add":
            gate, build = threading.Event(), factory
            gates.append(gate)

            @functools.wraps(build)
            def factory(*fa, **fk):
                gate.wait(60)
                return build(*fa, **fk)
        return real(factory, *a, **kw)
    monkeypatch.setattr(w, "_load_async", load_async)
    w.open_workspace()
    while not gates:
        _app.processEvents()
    gates[0].set()
    while not (len(w._links) == 2 and len(gates) == 2 and w._load_thread):
        _app.processEvents()
    for _ in range(3):
        _app.processEvents()
    w.switch_link(1 - w._links.active_index)
    picked = w._links.active_index
    for g in gates:
        g.set()
    pump_loads(w)
    assert w._links.active_index == picked
    assert any("active_link" in n.message for n in notes), [n.message for n in notes]


def test_recorder_ends_with_a_superseded_open(saved, monkeypatch):
    """An open superseded by a newer one after its first Link appeared leaves no input
    recorder installed, and a later open installs one recorder only."""
    from swi3s_studio.session import Session
    from swi3s_studio.ui.workspace_controller import _UserInput
    installed: set = set()
    real_add, real_remove = QApplication.installEventFilter, QApplication.removeEventFilter

    def add(app, f):
        installed.add(f) if isinstance(f, _UserInput) else None
        real_add(app, f)

    def remove(app, f):
        installed.discard(f)
        real_remove(app, f)
    monkeypatch.setattr(QApplication, "installEventFilter", add)
    monkeypatch.setattr(QApplication, "removeEventFilter", remove)
    w = _opening(saved, monkeypatch)
    with inflight.hold(w, monkeypatch, kind="add") as held:
        w.open_workspace()
        while not (len(w._links) == 1 and w._load_kind == "add" and w._load_thread):
            _app.processEvents()
        _app.processEvents()
        assert len(installed) == 1
        w._load_async(lambda: Session.from_demo(300), kind="open")
        held.release()
        pump_loads(w)
    _app.processEvents()
    assert w._workspace_ctl._input is None and not installed
    w._workspace_ctl._watch_start()
    w._workspace_ctl._watch_start()
    assert installed == {w._workspace_ctl._input}
    w._workspace_ctl._stop_watch()
    assert not installed


def test_plan_leaves_are_snapshot_leaves(saved):
    """Every key a read plan can commit names a leaf, or a group of leaves, of the document
    Save writes, so leaving out the user's leaves covers every setting."""
    from swi3s_studio.ui.workspace_controller import _leaves
    from swi3s_studio.workspace import Workspace
    win, _a, _b = _with_added_link()
    ws = Workspace.load(saved)
    plan = win._workspace_ctl._read(ws, None, {0: 0, 1: 1})
    leaves = set(_leaves(json.loads(Path(saved).read_text(encoding="utf-8"))))
    orphans = [k for k in plan.entries
               if not any(lf == k or lf.startswith((k + ".", k + "[")) for lf in leaves)]
    assert orphans == [] or set(orphans) <= _DERIVED_KEYS, orphans


# Plan keys the read derives from other leaves, with no leaf of their own.
_DERIVED_KEYS = {"view.show_clock", "mode_known", "register_view", "view.all_links_commands"}
