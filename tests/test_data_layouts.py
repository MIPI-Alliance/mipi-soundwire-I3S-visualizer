"""The app's data files are found in the layout the running package came from
(`paths.data_file`): every install scheme, a distribution's local scheme, `pip --target`, a
frozen bundle and a source tree, through each lookup that reads them.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from path_forms import LAYOUTS, TARGET_TAILS, folder_params, illegal_here, lay_out

from swi3s_studio import paths, workspace
from swi3s_studio.model import registers, regmap_import

ROOT = Path(__file__).resolve().parents[1]
RELS = ["data/registers.json", "data/demos", "data/regmaps", "docs/USER_GUIDE.md"]


def _data() -> dict[str, bytes]:
    out = {"data/registers.json": (ROOT / "data" / "registers.json").read_bytes(),
           "docs/USER_GUIDE.md": b"# guide\n"}
    for folder in ("data/demos", "data/regmaps"):
        for p in (ROOT / folder).iterdir():
            out[f"{folder}/{p.name}"] = p.read_bytes()
    return out


@pytest.mark.parametrize("where", folder_params("plain", "glob[1]", "glob*?"))
@pytest.mark.parametrize("layout", LAYOUTS)
def test_data_file_resolves_in_every_install_layout(monkeypatch, tmp_path, layout, where):
    """Each data file and folder resolves under the layout's own data root, at a path plain or
    holding glob characters, and the register map, the demo workspaces and the register-map
    library are read from there."""
    root = lay_out(monkeypatch, tmp_path / where, layout, _data())
    wrong = {rel: paths.data_file(rel) for rel in RELS
             if paths.data_file(rel) != os.path.join(root, *rel.split("/"))}
    assert not wrong, f"{layout}: {wrong} (root {root})"
    assert workspace.demo_dir() == os.path.join(root, "data", "demos")
    assert regmap_import.library_dir() == os.path.join(root, "data", "regmaps")
    assert workspace.demo_workspace("phy1", 100).links
    monkeypatch.setattr(registers, "_DEFAULT", None)
    monkeypatch.delenv("SWI3S_REGISTERS", raising=False)
    assert registers.RegisterMap.default().blocks


@pytest.mark.parametrize("layout", LAYOUTS)
def test_data_file_takes_no_other_layouts_file(monkeypatch, tmp_path, layout):
    """A layout holding no data gives None for each file, whatever lies beside its site
    directory; the lookups that need a file say which one is missing."""
    lay_out(monkeypatch, tmp_path, layout, {})
    assert [paths.data_file(rel) for rel in RELS] == [None] * len(RELS)
    assert regmap_import.library_dir() == "" and workspace.demo_dir() is None
    with pytest.raises(FileNotFoundError, match="phy1.swi3s"):
        workspace.demo_workspace("phy1", 100)
    monkeypatch.setattr(registers, "_DEFAULT", None)
    monkeypatch.delenv("SWI3S_REGISTERS", raising=False)
    with pytest.raises(FileNotFoundError, match="data/registers.json"):
        registers.RegisterMap.default()


@pytest.mark.parametrize("record", ["kept", "deleted", "other-hash", "same-copy-above",
                                    "only-above"])
def test_data_file_under_target_takes_the_recorded_copy(monkeypatch, tmp_path, record):
    """`--target`: the copy below the target whose sha256 the record's row gives, never one
    where the row as written points (another install's, stale or the same); no record, or no
    matching copy below the target: None."""
    data = _data()
    root = lay_out(monkeypatch, tmp_path, "target", data)
    rec = next((tmp_path / "a" / "b" / "c" / "T").glob("*.dist-info")) / "RECORD"
    above = tmp_path / "a" / "share" / "swi3s-studio" / "data" / "registers.json"
    if record == "deleted":
        rec.unlink()
    elif record == "other-hash":
        rec.write_text(rec.read_text().replace("sha256=", "sha256=x", 1))
    elif record in ("same-copy-above", "only-above"):
        above.write_bytes(data["data/registers.json"])
        if record == "only-above":
            (root / "data" / "registers.json").unlink()
    got = paths.data_file("data/registers.json")
    want = record in ("kept", "same-copy-above")
    assert got == (str(root / "data" / "registers.json") if want else None)


@pytest.mark.parametrize("layout", [t for t in TARGET_TAILS if t != "target"])
def test_a_target_at_a_scheme_shaped_path_reads_below_the_target(monkeypatch, tmp_path, layout):
    """`--target` at a path ending as a scheme's purelib does: the copy below the target, never
    another install's at that scheme's data directory."""
    root = lay_out(monkeypatch, tmp_path, layout, _data())
    other = tmp_path / "x" / "share" / "swi3s-studio"
    for rel in ("data/registers.json", "docs/USER_GUIDE.md"):
        (other / rel).parent.mkdir(parents=True, exist_ok=True)
        (other / rel).write_bytes(b"another install")
    for rel in ("data/registers.json", "docs/USER_GUIDE.md"):
        assert paths.data_file(rel) == os.path.join(root, *rel.split("/")), rel


@pytest.mark.parametrize("fault", ["directory", "no_permission", "not_utf8"])
def test_an_unreadable_target_record_names_no_copy(monkeypatch, tmp_path, fault):
    lay_out(monkeypatch, tmp_path, "target", _data())
    rec = next((tmp_path / "a" / "b" / "c" / "T").glob("*.dist-info")) / "RECORD"
    if fault == "directory":
        rec.unlink()
        rec.mkdir()
    elif fault == "no_permission":
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("POSIX file modes, not as root")
        rec.chmod(0)
    else:
        rec.write_bytes(b"\xff\xfe" + rec.read_bytes())
    assert paths.data_file("data/registers.json") is None


def test_data_file_refuses_a_path_leaving_the_data_folders(monkeypatch, tmp_path):
    lay_out(monkeypatch, tmp_path, "source", {"data/registers.json": b"{}", "pyproject.toml": b"",
                                              "tools/gate.py": b""})
    assert paths.data_file("data/registers.json") is not None
    for rel in ("data/../pyproject.toml", "docs/../tools/gate.py", "data/x/../../pyproject.toml"):
        assert paths.data_file(rel) is None, rel


WINDOWS_NAMES = {"backslash": ["data\\registers.json", "data/..\\..\\pyproject.toml"],
                 "drive": ["data/C:/pyproject.toml", "data/C:pyproject.toml"],
                 "dotdot": ["data/x/../../pyproject.toml"]}


@pytest.mark.parametrize("rule", WINDOWS_NAMES)
def test_data_file_refuses_a_name_windows_reads_as_leaving_the_data_folders(monkeypatch, tmp_path,
                                                                            rule):
    """A name holding a backslash, a drive or a `..` part is refused on every platform, also
    where the platform reads it as a name inside a data folder."""
    root = lay_out(monkeypatch, tmp_path, "source", {"data/registers.json": b"{}",
                                                     "pyproject.toml": b""})
    for rel in WINDOWS_NAMES[rule]:
        if os.name != "nt":                 # the name as a POSIX file inside data/
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(b"")
        assert paths.data_file(rel) is None, rel


def test_data_file_reads_every_data_folder(monkeypatch, tmp_path):
    root = lay_out(monkeypatch, tmp_path, "posix_prefix", {"extra/notes/x.txt": b"x"})
    monkeypatch.setattr(paths, "DATA_FOLDERS", (*paths.DATA_FOLDERS, "extra"))
    assert paths.data_file("extra/notes/x.txt") == os.path.join(root, "extra", "notes", "x.txt")


def test_a_name_windows_refuses_is_skipped_there():
    """A folder name holding `*` or `?` is skipped on Windows, which refuses it; `[1]` runs."""
    names = ("plain", "glob[1]", "glob*?", "co*", "co?x")
    assert [illegal_here(n, windows=True) for n in names] == [False, False, True, True, True]
    assert not any(illegal_here(n, windows=False) for n in names)
    skipped = [p.values[0] for p in folder_params(*names[:3], windows=True)
               if any(m.args[0] for m in p.marks)]
    assert skipped == ["glob*?"]


def test_a_demo_workspace_with_a_link_that_is_no_demo_is_refused(monkeypatch, tmp_path):
    """Every Link of a bundled demo workspace has a demo source; one that does not raises
    ValueError naming the file and the Link."""
    import json
    real = paths.data_file("data/demos/phy1.swi3s")
    assert real is not None
    ws = json.loads(Path(real).read_text(encoding="utf-8"))
    ws["links"][0]["source"] = {"type": "sal", "path": "capture.sal"}
    planted = tmp_path / "phy1.swi3s"
    planted.write_text(json.dumps(ws), encoding="utf-8")
    monkeypatch.setattr(paths, "data_file", lambda rel: str(planted))
    with pytest.raises(ValueError, match="phy1.swi3s: Link 'Link 1' is not a demo source"):
        workspace.demo_workspace("phy1", 100)
