"""Saved capture paths: a name is read by the rules of the system that saved it, never looked
up in the working directory, and Locate maps one folder onto another instead of matching base
names."""
from __future__ import annotations

import os
import shutil

import path_forms as pf
import pytest

pytestmark = pytest.mark.platform        # path rules are per OS and Python version


@pytest.mark.parametrize("name,windows,posix", pf.CLASSES)
def test_path_classes(name, windows, posix):
    from swi3s_studio.paths import path_class
    assert (path_class(name, "windows"), path_class(name, "posix")) == (windows, posix)


def _bin_pair(folder, name):
    os.makedirs(folder, exist_ok=True)
    out = []
    for kind in ("clk", "dat"):
        path = os.path.join(folder, f"{name}.{kind}")
        with open(path, "wb") as f:
            f.write(b"x")
        out.append(path)
    csv = os.path.join(folder, f"{name}.csv")
    with open(csv, "w", encoding="utf-8") as f:
        f.write("x")
    return {"type": "saleae_binary", "clock": out[0], "data": out[1], "config_csv": csv}


@pytest.mark.skipif(os.name == "nt", reason="':' cannot be in a Windows file name")
def test_a_moved_folder_finds_every_name(tmp_path):
    """Every name with a ':' after its first one, two or three characters, on every file key,
    is found under the moved folder."""
    from swi3s_studio.workspace import LinkSpec, Workspace
    old = tmp_path / "old"
    lost = []
    for start in range(0, len(pf.NAMES), 64):
        if start:
            shutil.rmtree(tmp_path / "new")
        old.mkdir(exist_ok=True)
        links = [LinkSpec(source=_bin_pair(str(old), n), name=f"L{i}")
                 for i, n in enumerate(pf.NAMES[start:start + 64])]
        Workspace(links=links).save(str(old / "w.swi3s"))
        os.rename(old, tmp_path / "new")
        lost += Workspace.load(str(tmp_path / "new" / "w.swi3s")).missing_files()
    assert lost == []


def test_the_working_directory_is_never_read(tmp_path, monkeypatch):
    """A relative name found nowhere is listed missing under the workspace's folder; a file of
    that name in the working directory is never taken."""
    from swi3s_studio.workspace import Workspace
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    text_names = ["clk.bin", "c:clk.bin", "sub/clk.bin"] if os.name != "nt" else ["clk.bin"]
    for name in text_names:
        os.makedirs(os.path.dirname(cwd / name) or cwd, exist_ok=True)
        (cwd / name).write_bytes(b"decoy")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    for name in text_names:
        doc = ('{"links": [{"source": {"type": "sal", "path": %s, "saved_at": {"path": %s}}}]}'
               % (_q(name), _q(str(tmp_path / "gone" / "x.sal"))))
        (ws_dir / "w.swi3s").write_text(doc, encoding="utf-8")
        ws = Workspace.load(str(ws_dir / "w.swi3s"))
        path = ws.links[0].source["path"]
        assert not os.path.samefile(path, cwd / name) if os.path.exists(path) else True, name
        assert [m[2] for m in ws.missing_files()] == [path], name


def _q(s: str) -> str:
    import json
    return json.dumps(s)


_UNRESOLVABLE = ["C:clk.bin", "\\caps\\clk.bin", "\\\\x"]


@pytest.mark.parametrize("name", _UNRESOLVABLE)
@pytest.mark.parametrize("saved_at", [True, False], ids=["saved_at", "no_saved_at"])
def test_an_unresolvable_name_is_listed_never_looked_up(tmp_path, monkeypatch, name, saved_at):
    """A Windows name with a drive and no root, a root and no drive, or no share is listed as
    saved when a Windows save wrote it; with no `saved_at` it reads by the running system's
    rules, under the workspace's folder. No path given to the file system is relative: each
    is under the workspace's folder, or is the `saved_at` path where that is fully qualified
    on the running system (Windows), which is looked for."""
    from swi3s_studio import paths, workspace
    from swi3s_studio.workspace import Workspace
    seen: list = []
    real = os.path.isfile
    monkeypatch.setattr(workspace.os.path, "isfile", lambda p: seen.append(p) or real(p))
    at = "D:\\caps\\clk.bin"
    src = '{"type": "sal", "path": %s%s}' % (
        _q(name), f', "saved_at": {{"path": {_q(at)}}}' if saved_at else "")
    (tmp_path / "w.swi3s").write_text('{"links": [{"source": %s}]}' % src, encoding="utf-8")
    ws = Workspace.load(str(tmp_path / "w.swi3s"))
    missing = [m[2] for m in ws.missing_files()]
    assert all(paths.fully_qualified(p) for p in seen), seen
    assert all(p.startswith(str(tmp_path)) or p == at for p in seen), seen
    assert (at in seen) == (saved_at and paths.fully_qualified(at)), seen
    if saved_at or os.name == "nt":
        assert missing == [name]
    else:
        assert missing == [os.path.join(str(tmp_path), *name.split("/"))]


def test_a_foreign_path_is_listed_as_saved(tmp_path, monkeypatch):
    from swi3s_studio.workspace import Workspace
    foreign = "/data/x.bin" if os.name == "nt" else "D:\\caps\\clk.bin"
    at = '"saved_at": {"path": %s}' % _q(foreign)
    for extra in (at, None):
        src = '{"type": "sal", "path": %s%s}' % (_q(foreign), f", {extra}" if extra else "")
        (tmp_path / "w.swi3s").write_text('{"links": [{"source": %s}]}' % src,
                                          encoding="utf-8")
        assert Workspace.load(str(tmp_path / "w.swi3s")).missing_files() == [(0, "path",
                                                                              foreign)]


def _two_runs(root):
    """Link 1 in runA, Link 2 in runB, both pairs under the same base names."""
    from swi3s_studio.workspace import LinkSpec, Workspace
    return Workspace(links=[LinkSpec(source=_bin_pair(str(root / "runA"), "cap.bin"), name="A"),
                            LinkSpec(source=_bin_pair(str(root / "runB"), "cap.bin"), name="B")])


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["same_folder", "moved_tree", "deeper"])
def test_locate_maps_one_folder_onto_another(tmp_path, depth):
    """Locating Link 1's clock maps the folder it was looked for in onto the folder picked:
    the files that were under it are taken from the same place under the new one, and no file
    is taken by base name from another folder."""
    from swi3s_studio.workspace import Workspace
    old = tmp_path / "old" / ("x" if depth == 2 else "")
    ws = _two_runs(old)
    ws.save(str(tmp_path / "w.swi3s"))
    new = tmp_path / "new" / ("x" if depth == 2 else "")
    os.rename(tmp_path / "old", tmp_path / "new")
    if depth == 0:                           # only Link 1's folder is found, as a flat copy
        shutil.copytree(new / "runA", tmp_path / "flat")
    ws = Workspace.load(str(tmp_path / "w.swi3s"))
    assert len(ws.missing_files()) == 6
    picked = (tmp_path / "flat" if depth == 0 else new / "runA") / "cap.bin.clk"
    ws.locate(0, "clock", str(picked))
    sources = [link.source for link in ws.links]
    assert sources[0]["data"] == str(picked.parent / "cap.bin.dat")
    if depth == 0:
        assert [m[0] for m in ws.missing_files()] == [1, 1, 1]
    else:
        assert ws.missing_files() == []
        assert sources[1]["clock"] == str(new / "runB" / "cap.bin.clk")


def test_locate_never_takes_a_same_named_file_of_another_folder(tmp_path):
    from swi3s_studio.workspace import Workspace
    _two_runs(tmp_path / "old").save(str(tmp_path / "w.swi3s"))
    os.rename(tmp_path / "old", tmp_path / "moved")
    ws = Workspace.load(str(tmp_path / "w.swi3s"))
    shutil.rmtree(tmp_path / "moved" / "runB")
    ws.locate(0, "clock", str(tmp_path / "moved" / "runA" / "cap.bin.clk"))
    assert sorted(m[0] for m in ws.missing_files()) == [1, 1, 1]


@pytest.mark.parametrize("name,want", [
    ("c:clk.sal", "c:clk.sal" if os.name != "nt" else "clk.sal"),
    ("D:\\caps\\clk.bin", "clk.bin"), ("/data/x.bin", "x.bin"),
    ("run\\A_clk.bin", "run\\A_clk.bin" if os.name != "nt" else "A_clk.bin"),
    ("\\\\srv\\share\\x.bin", "x.bin")])
def test_display_name_follows_the_writer(name, want):
    from swi3s_studio.import_notes import source_name
    assert source_name(name) == want
