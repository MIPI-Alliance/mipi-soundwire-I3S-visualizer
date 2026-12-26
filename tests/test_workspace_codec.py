"""Save Workspace writes exactly what Open Workspace opens whole: it refuses, keeping the file
already there, a workspace Open would refuse or cut, and the limits have one home."""
from __future__ import annotations

import json
import os
import random

import pytest
import roundtrip

from swi3s_studio import import_notes, untrusted, workspace
from swi3s_studio.workspace import Workspace, WorkspaceNotSaved

_SMALL = 1 << 20          # a size limit a generated register map can pass


def _opens_whole(text: str, tmp_path) -> bool:
    path = tmp_path / "probe.swi3s"
    path.write_text(text, encoding="utf-8")
    try:
        with import_notes.collect() as notes:
            Workspace.load(str(path))
    except ValueError:
        return False
    return not any("not opened" in n.message for n in notes)


@pytest.mark.parametrize("seed", range(24))
def test_save_refuses_exactly_what_open_refuses(tmp_path, monkeypatch, seed):
    """For a generated in-domain workspace, Save refuses iff Open would refuse the same text
    or cut its Links; what Save writes reopens equal, with no note."""
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_CHARS", _SMALL)
    ws = roundtrip.state(random.Random(seed))
    path = str(tmp_path / "w.swi3s")
    text = workspace._saved_text(ws.to_data(str(tmp_path)))
    try:
        ws.save(path)
        refused = False
    except WorkspaceNotSaved as e:
        refused = True
        assert str(e).startswith(f"{path}: not saved: ")
    assert refused is not _opens_whole(text, tmp_path)
    if not refused:
        with import_notes.collect() as notes:
            back = Workspace.load(path)
        assert notes == [] and back.to_data() == ws.to_data()


@pytest.mark.parametrize("case", ["regmap", "links"])
def test_a_refused_save_keeps_the_previous_file(tmp_path, monkeypatch, case):
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_CHARS", _SMALL)
    path = tmp_path / "w.swi3s"
    path.write_text("previous", encoding="utf-8")
    rng = random.Random(0)
    ws = roundtrip.state(rng)
    ws.links = [workspace.LinkSpec(source={"type": "demo"}) for _ in range(
        65 if case == "links" else 1)]
    if case == "regmap":
        ws.links[0].device_regmaps = {"1": roundtrip._regmap(7000)}
    with pytest.raises(WorkspaceNotSaved, match="Link 1's 'device_regmaps'" if case == "regmap"
                       else "65 Links, more than the 64"):
        ws.save(str(path))
    assert path.read_text(encoding="utf-8") == "previous"
    assert os.listdir(tmp_path) == ["w.swi3s"]


_PARTS = {
    "Link 1's 'device_regmaps'": lambda ws, fill: ws.links[0].device_regmaps.update(
        {"1": {"name": fill}}),
    "Link 1's 'device_names'": lambda ws, fill: ws.links[0].device_names.update({"1": fill}),
    "Link 2's 'name'": lambda ws, fill: setattr(ws.links[1], "name", fill),
    "Link 2's 'view'": lambda ws, fill: setattr(ws.links[1], "view", {"note": fill}),
    "'authoring'": lambda ws, fill: setattr(ws, "authoring", {"description": fill}),
    "'timing'": lambda ws, fill: setattr(ws, "timing", {"note": fill}),
    "'view'": lambda ws, fill: setattr(ws, "view", {"note": fill}),
}


@pytest.mark.parametrize("char", ["x", "\u00e9", "\U0001d11e", "\ud800"],
                         ids=["ascii", "bmp", "astral", "lone-surrogate"])
@pytest.mark.parametrize("part", list(_PARTS))
def test_a_save_over_the_size_limit_names_its_largest_part(tmp_path, monkeypatch, part, char):
    """Whatever fills a workspace past the size limit, in any encoding, the refusal names that
    part and the characters its saved form holds."""
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_CHARS", _SMALL)
    ws = Workspace(links=[workspace.LinkSpec(source={"type": "demo"}, device_regmaps={
        "2": roundtrip._regmap(4)}) for _ in range(2)])
    fill = char * (_SMALL // (len(workspace._saved_text(char)) - 2) + 1)
    _PARTS[part](ws, fill)
    with pytest.raises(WorkspaceNotSaved) as got:
        ws.save(str(tmp_path / "w.swi3s"))
    assert f"its largest part, {part}, holds " in str(got.value)
    assert int(str(got.value).rsplit(" ", 1)[1].replace(",", "")) >= len(
        workspace._saved_text(fill))


def _span(data: dict, part: str) -> int:
    """The characters the value of `part` takes in the saved text of `data`: the text's length
    less its length with that value written as null, plus null's four."""
    copy = json.loads(json.dumps(data))
    link, _, key = part.rpartition("'s ")
    holder = copy["links"][int(link.split()[1]) - 1] if link else copy
    holder[key.strip("'")] = None
    return (len(workspace._saved_text(data)) - len(workspace._saved_text(copy))
            + len("null"))


def _many_lines(n: int) -> dict:
    return {f"k{i}": i for i in range(n)}


# The parts that can hold many short lines, each set to a value.
_LINES = {
    "Link 1's 'device_regmaps'": lambda ws, v: ws.links[0].device_regmaps.update({"1": v}),
    "Link 2's 'view'": lambda ws, v: setattr(ws.links[1], "view", v),
    "'authoring'": lambda ws, v: setattr(ws, "authoring", v),
    "'timing'": lambda ws, v: setattr(ws, "timing", v),
    "'view'": lambda ws, v: setattr(ws, "view", v),
}


@pytest.mark.parametrize("seed", range(24))
def test_a_refused_save_names_the_part_that_takes_most_of_its_file(tmp_path, monkeypatch,
                                                                   seed):
    """Two to four parts at the workspace's and a Link's level, each one long line or many
    short ones, sized so that a part's own text and what it takes in the file rank them
    differently: the refusal names the part that takes the most of the file, and the
    characters it takes there."""
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_CHARS", _SMALL)
    rng = random.Random(seed)
    ws = Workspace(links=[workspace.LinkSpec(source={"type": "demo"}) for _ in range(2)])
    lines = rng.randrange(5000, 40000)
    own = len(json.dumps(_many_lines(lines), indent=2))
    for part in rng.sample(list(_PARTS), rng.randrange(2, 5)):
        if part in _LINES and rng.random() < 0.5:
            _LINES[part](ws, _many_lines(lines))
        else:
            _PARTS[part](ws, "x" * max(1, own + rng.randrange(-2 * lines, 8 * lines)))
    path = str(tmp_path / "w.swi3s")
    data = ws.to_data(str(tmp_path))
    if len(workspace._saved_text(data)) <= _SMALL:
        _PARTS["'timing'"](ws, "x" * _SMALL)
        data = ws.to_data(str(tmp_path))
    parts = [f"Link {i + 1}'s '{k}'" for i, link in enumerate(data["links"]) for k in link]
    parts += [f"'{k}'" for k in data if k != "links"]
    spans = {p: _span(data, p) for p in parts}
    with pytest.raises(WorkspaceNotSaved) as got:
        ws.save(path)
    named = str(got.value).split("its largest part, ", 1)[1].rsplit(", holds ", 1)
    assert spans[named[0]] == max(spans.values())
    assert int(named[1].replace(",", "")) == spans[named[0]]


@pytest.mark.parametrize("seed", range(12))
def test_a_workspace_saves_each_character_as_one(tmp_path, monkeypatch, seed):
    """Text of ASCII, two-, three- and four-byte characters and high and low surrogates,
    filling a workspace to just under the size limit in the characters Open reads: Save
    writes it, each character as itself and a surrogate as its six-character escape, and it
    reopens equal, except that a high surrogate directly before a low one reopens as the
    character they spell."""
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_CHARS", _SMALL)
    rng = random.Random(seed)
    chars = rng.sample(["x", "\u00e9", "\u4e2d", "\U0001d11e", "\ud800", "\udc00"],
                       rng.randrange(1, 5))
    ws = Workspace(links=[workspace.LinkSpec(source={"type": "demo"})])
    room = _SMALL - len(workspace._saved_text(ws.to_data(str(tmp_path)))) - 40
    width = {c: 6 if "\ud800" <= c <= "\udfff" else 1 for c in chars}
    note: list[str] = []
    while room > 6:
        c = rng.choice(chars)
        note.append(c)
        room -= width[c]
    ws.view = {"note": "".join(note)}
    path = str(tmp_path / "w.swi3s")
    ws.save(path)
    with open(path, encoding="utf-8") as f:
        assert len(f.read()) <= _SMALL
    with import_notes.collect() as notes:
        back = Workspace.load(path)
    spelled = ws.view["note"].encode("utf-16-le", "surrogatepass").decode("utf-16-le",
                                                                           "surrogatepass")
    assert notes == [] and back.view == {"note": spelled}


def test_the_limits_are_one_table(tmp_path, monkeypatch):
    """Open reads 64 MiB of text and 64 Links, and moving a limit moves Save and Open
    together."""
    assert (workspace.MAX_WORKSPACE_CHARS, workspace.MAX_WORKSPACE_LINKS) == (64 << 20, 64)
    ws = Workspace(links=[workspace.LinkSpec(source={"type": "demo"}) for _ in range(3)],
                   view={"deep": roundtrip._nested(8)})
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_LINKS", 2)
    with pytest.raises(WorkspaceNotSaved):
        ws.save(str(tmp_path / "a.swi3s"))
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_LINKS", 64)
    monkeypatch.setattr(untrusted, "MAX_DEPTH", 5)
    with pytest.raises(WorkspaceNotSaved, match="nested deeper than 5"):
        ws.save(str(tmp_path / "b.swi3s"))
    (tmp_path / "c.swi3s").write_text(ws.to_json(), encoding="utf-8")
    with pytest.raises(ValueError, match="nested deeper than 5"):
        Workspace.load(str(tmp_path / "c.swi3s"))


@pytest.mark.gui
def test_a_save_that_is_refused_shows_save_failed(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    monkeypatch.setattr(workspace, "MAX_WORKSPACE_LINKS", 1)
    path = str(tmp_path / "w.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, ""))
    boxes: list = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: boxes.append(a[1:3]))
    status = win._status.text()
    win.save_workspace()
    assert boxes and boxes[0][0] == "Save failed" and "2 Links" in boxes[0][1]
    assert not os.path.exists(path) and win._status.text() == status


@pytest.mark.gui
def test_snapshot_is_pure(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from dataclasses import asdict

    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    ctl = win._workspace_ctl
    stored = [asdict(ctl.link_spec(link)) for link in win._links]
    first = ctl.snapshot().to_data()
    assert ctl.snapshot().to_data() == first
    assert [asdict(ctl.link_spec(link)) for link in win._links] == stored
    ctl.keep_shown_views()
    assert [asdict(s) for s in ctl.snapshot().links] == [asdict(ctl.link_spec(link))
                                                          for link in win._links]
