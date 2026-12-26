"""Applying a workspace with a hostile value at any leaf returns, applies the rest, and notes
nothing longer than NOTE_LIMIT; the read changes nothing and every note comes from the read."""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hostile_values as hv
import pytest
from handoff_ledger import assert_matches, expected
from test_links_gui import _with_added_link

pytestmark = pytest.mark.gui


def _saved(win, tmp_path, monkeypatch) -> dict:
    """The document Save Workspace writes for `win`, with a Link name and device data."""
    from PySide6.QtWidgets import QFileDialog
    win._links[1].name = "Amp"
    win._links[0].session.device_names = {1: "Amp"}
    path = str(tmp_path / "saved.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    win.save_workspace()
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _apply(win, text: str) -> tuple[str | None, list]:
    """Read and apply `text` to `win`'s two Links: (the exception raised, or None; notes)."""
    from swi3s_studio import import_notes
    from swi3s_studio.workspace import Workspace
    with import_notes.collect() as notes:
        try:
            ws = Workspace.from_json(text, "h.swi3s")
            win.apply_workspace(ws, where={0: 0, 1: 1}, source="h.swi3s")
        except Exception as e:  # noqa: BLE001 - any exception is a failing point
            return f"{type(e).__name__}: {e}"[:200], list(notes)
    return None, list(notes)


def _failing(win, doc: dict, which: list[str], values) -> set[str]:
    """The points (leaf pattern × value) at which applying raises or gives a note over
    NOTE_LIMIT, one leaf per pattern: the leaves are set all at once per value, and a set
    that fails is halved until each failing leaf is found."""
    by_pattern: dict[str, str] = {}
    for leaf in which:
        by_pattern.setdefault(hv.point(leaf, ""), leaf)

    def fails(leaves: list[str], literal: str) -> bool:
        err, notes = _apply(win, hv.splice_all(doc, leaves, literal))
        return err is not None or any(len(n.message) > hv.NOTE_LIMIT for n in notes)

    def search(leaves: list[str], literal: str, name: str, bad: set) -> None:
        if not fails(leaves, literal):
            return
        if len(leaves) == 1:
            bad.add(hv.point(leaves[0], name))
            return
        half = len(leaves) // 2
        search(leaves[:half], literal, name, bad)
        search(leaves[half:], literal, name, bad)
    bad: set = set()
    for literal, name in values:
        search(list(by_pattern.values()), literal, name, bad)
    return bad


# Each sign, each pole a divisor or a size meets (0, -1), each kind of value that is not a
# number, and each range edge: int32, uint32, int64, float, and past the float range.
_APPLY_NUMBERS = [(t, n) for t, n in hv.NUMBERS if n in (
    "0", "-0", "-1", "1.5", "-1.5", "true", '"1"', "null", "[]", "{}", "2^31", "2^32", "2^63",
    "309digits", "640digits", "-640digits", "Infinity", "-Infinity", "NaN", "1e-400")]
_APPLY_TEXTS = [(json.dumps("x" * 2000), "text2000"), (json.dumps("x" * 10 ** 5), "text1e5"),
                ("[" + ",".join(["0"] * 10 ** 5) + "]", "list1e5")]


def test_apply_survives_every_leaf(tmp_path, monkeypatch):
    """Every numeric leaf × `_APPLY_NUMBERS`, every text leaf × {2,000 and 10^5 characters, a
    10^5-entry list}: apply returns and no note is over NOTE_LIMIT; the failing points equal
    the hand-off ledger's."""
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    files = [p for p in hv.numeric_leaves(doc) if ".source." not in p]
    texts = [p for p in hv.string_leaves(doc) if ".source." not in p and p != "version"]
    seen = _failing(win, doc, files, _APPLY_NUMBERS) | _failing(win, doc, texts, _APPLY_TEXTS)
    assert_matches("test_apply_survives_every_leaf", seen)


@pytest.mark.parametrize("key", ["stream_processing", "stream_colors"])
@pytest.mark.parametrize("bad", ["1e400", "-1e400", "1.5", "true", '"1"', "9" * 641])
def test_apply_survives_a_hostile_row(tmp_path, monkeypatch, key, bad):
    """A Filter & Gain or stream colour row whose device does not read: apply returns, the
    row is counted unread, and the settings after it are applied."""
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    doc["links"][0][key] = [[1, 2, {"gain_db": 3.0}] if key == "stream_processing"
                            else [1, 2, "dark", "#112233"]]
    doc["mode"] = "Timing"
    err, notes = _apply(win, hv.splice(doc, f"links[0].{key}[0][0]", bad))
    assert err is None
    assert win._mode_mgr.current() == "Timing"
    assert any("not read" in n.message for n in notes)


def test_a_reader_that_raises_leaves_the_window_unchanged(tmp_path, monkeypatch):
    """A reader that fails partway through leaves every earlier setting unapplied: nothing is
    set until everything is read."""
    from swi3s_studio.model import bus_config
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    doc["links"][0]["name"] = "Renamed"

    def boom(*_a, **_k):
        raise RuntimeError("a reader failed")
    monkeypatch.setattr(bus_config.BusConfig, "from_dict", classmethod(boom))
    err, _notes = _apply(win, json.dumps(doc))
    assert err is not None and "a reader failed" in err
    assert win._links[0].name != "Renamed"


def test_read_changes_nothing(tmp_path, monkeypatch):
    from dataclasses import asdict

    from swi3s_studio.workspace import Workspace
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    doc["links"][0]["name"] = "Renamed"
    doc["cursor"] = 7
    ctl = win._workspace_ctl

    def state():
        return ([asdict(ctl.link_spec(link)) for link in win._links], win.cursor.sample,
                win._bookmarks_ctl.bookmarks.to_json())
    before = state()
    ctl._read(Workspace.from_json(json.dumps(doc), "h"), None, {0: 0, 1: 1})
    assert state() == before


@pytest.mark.parametrize("where", ["numbers", "texts"])
def test_every_note_comes_from_the_read(tmp_path, monkeypatch, where):
    """Each hostile value at every leaf at once, the hand-off ledger's points aside: applying
    gives exactly the notes the read gave, so the commit reads nothing but what its docstring
    names (Timing settings and the panes' own state, stubbed here)."""
    from swi3s_studio import import_notes
    from swi3s_studio.ui import view_state
    from swi3s_studio.workspace import Workspace
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    for name in dir(view_state):
        if name.startswith("restore_"):
            monkeypatch.setattr(view_state, name, lambda *a, **k: None)
    monkeypatch.setattr(win._timing_page, "set_from_dict", lambda *a, **k: None)
    if where == "numbers":
        leaves = [p for p in hv.numeric_leaves(doc) if ".source." not in p and p != "version"]
        values = _APPLY_NUMBERS
    else:
        leaves = [p for p in hv.string_leaves(doc) if ".source." not in p and p != "version"]
        values = _APPLY_TEXTS
    ctl = win._workspace_ctl
    handed_off = expected("test_apply_survives_every_leaf")
    for literal, name in values:
        text = hv.splice_all(doc, [p for p in leaves if hv.point(p, name) not in handed_off],
                             literal)
        with import_notes.collect() as opened:
            ws = Workspace.from_json(text, "h.swi3s")
        ctl.source = "h.swi3s"                       # as apply sets it
        plan = ctl._read(ws, None, {0: 0, 1: 1})
        ctl.source = None
        err, notes = _apply(win, text)
        assert err is None, f"{name}: {err}"
        assert [n.message for n in notes] == (
            [n.message for n in opened] + [n.message for _, n in plan.notes]), name


def test_open_reads_the_workspace_on_the_main_thread(tmp_path, monkeypatch):
    """Open Workspace calls `untrusted.loads` on the main thread."""
    import threading

    from PySide6.QtWidgets import QFileDialog

    from swi3s_studio import untrusted
    win, _first, _second = _with_added_link()
    on_main: list[bool] = []
    real = untrusted.loads

    def spy(*a, **k):
        on_main.append(threading.current_thread() is threading.main_thread())
        return real(*a, **k)
    _saved(win, tmp_path, monkeypatch)
    monkeypatch.setattr(untrusted, "loads", spy)
    monkeypatch.setattr(QFileDialog, "getOpenFileName",
                        lambda *a, **k: (str(tmp_path / "saved.swi3s"), ""))
    win._workspace_ctl.open()
    assert on_main and all(on_main)


# The literals a bus-model flag reads as a config-CSV flag cell does.
_CSV_FLAGS = ("0", "1", '"false"', '"true"')
_NOT_FLAGS = [('"false"', "text-false"), ('"true"', "text-true"), ("0", "0"), ("1", "1"),
              ("0.5", "0.5"), ("[0]", "[0]"), ("[]", "[]"), ("{}", "{}"), ("null", "null")]
_WINDOW_FLAGS = {"commands_all": False, "bottom_all": False, "show_clock": True,
                 "tx_map": False, "tx_persist": False}


def _flag_leaves(doc: dict) -> list[str]:
    """Every true/false leaf of `doc` outside the Link sources, and each window flag."""
    found = {p for p, v in hv.leaves(doc) if isinstance(v, bool) and ".source." not in p}
    return sorted(found | {f"view.{k}" for k in _WINDOW_FLAGS})


def _key(leaf: str) -> str:
    return leaf.rsplit(".", 1)[-1].split("[", 1)[0]


def _names(leaf: str, message: str) -> bool:
    """Whether a note names `leaf`: its key, or for a bus-model leaf the config-CSV row it is
    read as (`guard_enable` as GuardEnable_REG, `manager` as ManagerDataport)."""
    if _key(leaf) in message:
        return True
    return leaf.startswith("authoring.") and \
        _key(leaf).replace("_", "") in message.lower().replace("_", "")


def test_a_saved_flag_reads_as_true_false_or_its_default(tmp_path, monkeypatch):
    """Every true/false leaf a saved workspace holds and each of the five window flags, given
    a value that is not true or false, null included: apply returns with a note naming the
    leaf's key, and a window flag reads as its default. The leaves are set all at once per
    value, and those no note names are tried again in halves, since a note lists its first
    few names. The bus model's flags also read 0, 1 and the texts true and false, as a config
    CSV's do, and are named by their config-CSV row. The
    points that fail are the hand-off ledger's."""
    from swi3s_studio.workspace import Workspace
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    doc["view"].update({k: not v for k, v in _WINDOW_FLAGS.items()})
    bad: list[str] = []

    def unnamed(leaves: list[str], literal: str, name: str) -> None:
        text = hv.splice_all(doc, leaves, literal)
        err, notes = _apply(win, text)
        if err is not None:
            bad.append(f"{name}: {err}")
            return
        left = [p for p in leaves if not any(_names(p, n.message) for n in notes)]
        if len(left) == 1 and len(leaves) == 1:
            bad.append(hv.point(left[0], name))
        elif left:
            half = max(1, len(left) // 2) if left == leaves else len(left)
            unnamed(left[:half], literal, name)
            if left[half:]:
                unnamed(left[half:], literal, name)
    for literal, name in _NOT_FLAGS:
        unnamed([p for p in _flag_leaves(doc)
                 if not (p.startswith("authoring.") and literal in _CSV_FLAGS)], literal, name)
        text = hv.splice_all(doc, [f"view.{k}" for k in _WINDOW_FLAGS], literal)
        plan = win._workspace_ctl._read(Workspace.from_json(text, "h.swi3s"), None,
                                        {0: 0, 1: 1})
        bad.extend(f"view.{k}×{name}: read as {plan.entries.get(f'view.{k}')!r}"
                   for k, default in _WINDOW_FLAGS.items()
                   if plan.entries.get(f"view.{k}") is not default)
    assert_matches("test_a_saved_flag_reads_as_true_false_or_its_default", set(bad))


@pytest.mark.parametrize("literal", ["0", "false", '""', "[]", "{}"])
def test_a_saved_range_that_reads_false_is_noted(tmp_path, monkeypatch, literal):
    """A pane's saved X range that is not two times is noted for its pane, whatever its truth
    value."""
    win, _first, _second = _with_added_link()
    doc = _saved(win, tmp_path, monkeypatch)
    ranges = [p[:-len("[0]")] for p, _v in hv.leaves(doc) if p.endswith(".x_range_s[0]")]
    assert ranges
    err, notes = _apply(win, hv.splice_all(doc, ranges, literal))
    assert err is None
    panes = {p.split(".")[2].title() for p in ranges}
    assert {pane for pane in panes for n in notes
            if f"saved {pane} view" in n.message and "x_range_s" in n.message} == panes
