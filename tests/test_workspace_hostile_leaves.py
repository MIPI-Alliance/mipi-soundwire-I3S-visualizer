"""A workspace with a hostile value at any leaf opens: the rest reads as it was saved, the leaf
is left out or reset with a note, and no note prints a saved value whole."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import hostile_values as hv
import pytest
from handoff_ledger import assert_matches

pytestmark = pytest.mark.platform        # the digit limit is per Python process


def demo_doc() -> dict:
    """A saved two-Link workspace holding every per-Link list and map, cursors, the cursor and
    a window view."""
    link = {"source": {"type": "demo", "audio_samples_per_channel": 300, "phy": 2},
            "offset_ps": 1000, "overlay": [[0, 1, 64, 7]],
            "device_regmaps": {"1": {"_meta": {"name": "Amp"}, "registers": [
                {"name": "GAIN", "address": "0x00000040", "reset": "0x07", "access": "RW",
                 "fields": []}]}},
            "device_names": {"1": "Amp"}, "device_hub_depths": {"1": 1},
            "device_scramblers": [[1, 2, True], [-1, 1, False]],
            "stream_colors": [[1, 2, "dark", "#112233"]],
            "stream_processing": [[1, 2, {"gain_db": 3.0, "highpass_hz": 20.0,
                                          "allow_clipping": False, "dc_block": True}]],
            "even_timing": [[1, 2]],
            "view": {"commands": {"col_widths": {"Row": 40}}, "audio": {"zoom": [0, 5]}}}
    return {"version": 4, "active_link": 1, "cursor": 10, "mode": "Analysis",
            "bookmarks": [{"sample": 5, "group": "A", "index": 1, "label": "x", "link": 0}, 7],
            "view": {"grid_rows": 16, "tx_start_row": 3, "tx_map": True,
                     "timeline_ps": [0, 100]},
            "links": [dict(link, name="A"), dict(link, name="B", offset_ps=-5)]}


_LOAD_GRID = """
import json, sys
import hostile_values as hv
from test_workspace_hostile_leaves import demo_doc, read_points
print(json.dumps(sorted(read_points(demo_doc(), hv.NUMBERS, hv.numeric_leaves))))
"""


def _flat(ws) -> dict:
    from dataclasses import asdict
    return dict(hv.leaves(asdict(ws)))


def _region(leaf: str) -> str:
    """The list a value at `leaf` may drop its entry from when it does not read (a row list,
    the cursors), below the Link's own level; otherwise the leaf alone."""
    import re
    ends = [m.start() for m in re.finditer(r"\[\d+\]", leaf)
            if not re.fullmatch(r"links", leaf[:m.start()])]
    return leaf[:ends[0]] if ends else leaf


def _entries(flat: dict, region: str) -> int:
    import re
    return len({m.group(0) for p in flat if p.startswith(region + "[")
                for m in [re.match(re.escape(region) + r"\[\d+\]", p)] if m})


def read_points(doc: dict, values, which) -> set[str]:
    """The points (leaf × value) at which reading the spliced document raises, changes a leaf
    outside the spliced leaf's row or entry, or gives a note over NOTE_LIMIT characters."""
    from swi3s_studio import import_notes
    from swi3s_studio.workspace import Workspace
    control = _flat(Workspace.from_json(json.dumps(doc), "h.swi3s"))
    bad = set()
    for leaf in which(doc):
        region = _region(leaf)
        for literal, name in values:
            try:
                with import_notes.collect() as notes:
                    got = _flat(Workspace.from_json(hv.splice(doc, leaf, literal), "h.swi3s"))
            except Exception:  # noqa: BLE001 - any exception is a failing point
                bad.add(hv.point(leaf, name))
                continue
            moved = [p for p in set(control) | set(got) if control.get(p) != got.get(p)
                     and not p.startswith(region)]
            moved += ["entries"] * (_entries(got, region) < _entries(control, region) - 1)
            if moved or any(len(n.message) > hv.NOTE_LIMIT for n in notes):
                bad.add(hv.point(leaf, name))
    return bad


@pytest.mark.parametrize("limit", hv.LIMITS, ids=["default", "640", "0"])
def test_a_hostile_leaf_opens_the_rest(limit):
    """Every numeric leaf × every NUMBERS literal, under each digit limit: the workspace
    reads, every other leaf as saved, and no note is over NOTE_LIMIT characters."""
    assert json.loads(hv.run_under_digit_limits(_LOAD_GRID, limit)) == []


def test_a_hostile_text_leaf_opens_the_rest():
    assert read_points(demo_doc(), hv.TEXTS, hv.string_leaves) == set()


def test_a_long_integer_opens_from_a_file(tmp_path):
    from swi3s_studio import import_notes
    from swi3s_studio.workspace import Workspace
    path = tmp_path / "long.swi3s"
    path.write_text(hv.splice(demo_doc(), "links[0].offset_ps", "9" * 5000), encoding="utf-8")
    with import_notes.collect() as notes:
        ws = Workspace.load(str(path))
    assert ws.links[0].offset_ps == 0 and ws.links[1].offset_ps == -5
    assert [n.message for n in notes] == [
        f"Link 1 (A): its saved time offset is outside ±{2 ** 63 - 1} ps; 0 is used"]


@pytest.mark.parametrize("digits", [2, 13, 4301, 5000])
@pytest.mark.parametrize("key", ["device_names", "device_hub_depths", "device_regmaps"])
def test_a_long_device_key_is_a_dropped_key(key, digits):
    from swi3s_studio import import_notes
    from swi3s_studio.workspace import Workspace
    doc = demo_doc()
    doc["links"][0][key]["9" * digits] = doc["links"][0][key]["1"]
    with import_notes.collect() as notes:
        ws = Workspace.from_json(json.dumps(doc), "k.swi3s")
    assert list(getattr(ws.links[0], key)) == ["1"]
    assert any("not read: the device is not 0..11" in n.message for n in notes)


@pytest.mark.parametrize("key", ["stream_colors", "stream_processing"])
@pytest.mark.parametrize("bad", ["1e400", "-1e400", "1.5", "true", '"1"', "9" * 641, "12"])
@pytest.mark.parametrize("at", [0, 1], ids=["device", "port"])
def test_a_stream_row_whose_key_does_not_read_is_dropped_with_a_note(key, bad, at):
    from swi3s_studio import import_notes
    from swi3s_studio.workspace import Workspace
    if at == 1 and bad == "12":
        pytest.skip("a data port of 12 is a port")
    doc = demo_doc()
    with import_notes.collect() as notes:
        ws = Workspace.from_json(hv.splice(doc, f"links[0].{key}[0][{at}]", bad), "r.swi3s")
    assert getattr(ws.links[0], key) == [] and getattr(ws.links[1], key) == doc["links"][1][key]
    assert len([n for n in notes if "not read (not [device" in n.message]) == 1


_NOTE_MODULES = ("workspace.py", "ui/workspace_controller.py")
_CLIP_CALLS = {"shown", "clipped", "quoted", "names_listed", "listed", "link_lead", "_plural",
               "_was", "len", "_span", "str"}


def _safe(v: ast.AST, clean: set) -> bool:
    """Whether an interpolated field cannot carry a saved value whole: a constant, an
    UPPERCASE constant, a clip or count call, a choice between such, or a name assigned only
    from such."""
    if isinstance(v, ast.Constant):
        return True
    if isinstance(v, ast.Name):
        return v.id.lstrip("_").isupper() or v.id in clean
    if isinstance(v, ast.Attribute):
        return v.attr.lstrip("_").isupper()
    if isinstance(v, (ast.Tuple, ast.List)):
        return all(_safe(e, clean) for e in v.elts)
    if isinstance(v, ast.JoinedStr):
        return all(_safe(f.value, clean) for f in v.values if isinstance(f, ast.FormattedValue))
    if isinstance(v, ast.IfExp):
        return _safe(v.body, clean) and _safe(v.orelse, clean)
    if isinstance(v, ast.BinOp):
        return _safe(v.left, clean) and _safe(v.right, clean)
    if isinstance(v, ast.Call):
        f = v.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        if name in _CLIP_CALLS and name != "str":
            return True
        return name in ("join", "min", "max", "str") and all(_safe(a, clean) for a in v.args)
    return False


# Functions whose result's last element is a count.
_COUNTS = {"processing_from_json", "_rows"}


def _clean_names(fn: ast.AST) -> set:
    """Names in `fn` bound only to safe values: assigned from a safe expression or as the
    count a _COUNTS function returns, a loop target whose column of an inline table is safe,
    or a parameter typed int (an index or a count the caller chose)."""
    clean = {a.arg for a in fn.args.args
             if isinstance(a.annotation, ast.Name) and a.annotation.id == "int"}
    for _ in range(3):
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign) and len(n.targets) == 1:
                t, v = n.targets[0], n.value
                pairs = [(t, v)]
                if isinstance(t, ast.Tuple) and isinstance(v, ast.Tuple):
                    pairs = list(zip(t.elts, v.elts))
                elif isinstance(t, ast.Tuple) and isinstance(v, ast.Call) and getattr(
                        v.func, "id", getattr(v.func, "attr", "")) in _COUNTS:
                    pairs = [(t.elts[-1], ast.Constant(0))]
                clean |= {t.id for t, v in pairs if isinstance(t, ast.Name) and _safe(v, clean)}
            if isinstance(n, (ast.For, ast.comprehension)):
                if _safe(n.iter, clean):
                    clean |= {t.id for t in ast.walk(n.target) if isinstance(t, ast.Name)}
                elif isinstance(n.iter, ast.Tuple) and isinstance(n.target, ast.Tuple) and all(
                        isinstance(r, ast.Tuple) and len(r.elts) == len(n.target.elts)
                        for r in n.iter.elts):
                    for i, t in enumerate(n.target.elts):
                        if isinstance(t, ast.Name) and all(_safe(r.elts[i], clean)
                                                           for r in n.iter.elts):
                            clean.add(t.id)
    return clean


def _unclipped(tree: ast.AST) -> list[str]:
    """(function: field) of each field a note's f-string interpolates that is not `_safe`, or
    that it formats with !r. A function nested in another takes its arguments from the code
    around it, so its parameters count as chosen there."""
    tops = [n for n in tree.body if isinstance(n, ast.FunctionDef)] + [
        m for c in tree.body if isinstance(c, ast.ClassDef) for m in c.body
        if isinstance(m, ast.FunctionDef)]
    found = []
    for fn in tops:
        nested = [n for n in ast.walk(fn) if n is not fn and isinstance(
            n, (ast.FunctionDef, ast.Lambda))]
        clean = _clean_names(fn) | {a.arg for n in nested for a in n.args.args}
        for call in ast.walk(fn):
            if not (isinstance(call, ast.Call) and isinstance(call.func, (ast.Attribute,
                                                                          ast.Name))):
                continue
            name = call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id
            if name not in ("warn", "note", "report", "critical", "information", "warning"):
                continue
            for arg in call.args[-1:]:            # the message; a note's path is not shown
                for fs in [n for n in ast.walk(arg) if isinstance(n, ast.FormattedValue)]:
                    if fs.conversion == ord("r") or not _safe(fs.value, clean):
                        found.append(f"{fn.name}:{ast.unparse(fs.value)}")
    return sorted(set(found))


def test_notes_interpolate_through_the_clip_rule():
    """Every field a workspace note interpolates is clipped, a count, a constant or a name
    the code chose; the observed set equals the hand-off ledger's."""
    root = Path(__file__).resolve().parent.parent / "swi3s_studio"
    seen = set()
    for rel in _NOTE_MODULES:
        for site in _unclipped(ast.parse((root / rel).read_text(encoding="utf-8"))):
            seen.add(f"{rel}::{site}")
    assert_matches("test_notes_interpolate_through_the_clip_rule", seen)
