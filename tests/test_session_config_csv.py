"""An imposed config CSV is one value, read as text: every re-decode reads it again
(`ConfigCsvSource.current`). A current-format file edited on disk is decoded as it now is and
the register baseline follows it, with one note; one that no longer reads is decoded as it
was read at import, with one note; an older-format file is decoded as upgraded at import,
with one note when it changes. A re-decode gives one note when the file's text, or whether it
reads, differs from what the previous decode found, and none when it is the same; notes are
given by a decode that is kept.
A region CSV is read before anything is stored, and refused as a global import refuses it;
one a reopen cannot read stays listed on its region and decodes nothing. A reopen whose global
CSV does not open decodes as the wire says, with one note naming the file, and keeps the CSV
in its source.

The oracle is a fresh import, in the same process, of the file as it now is (or of the
import-time file), with the same trigger applied."""
import ast
import os
import pathlib
import shutil
import sys

import fault_fs
import pytest
from test_config_csv import _past_the_setup

import swi3s_studio.session as S
from swi3s_studio import import_notes
from swi3s_studio.config_csv_import import read_reason
from swi3s_studio.model.bus_config import demo_config
from swi3s_studio.session import Session

_LEGACY = "Columns per Row (2-32),8\nRow Rate [kHz],3072\n"


def _write(path: str, fmt: str) -> str:
    if fmt == "current":
        demo_config().to_csv_file(path)
    else:
        with open(path, "w", encoding="utf-8") as f:
            f.write(_LEGACY)
    return path


def _fate(path: str, fate: str, tmp=None) -> None:
    """Change the file at `path` as `fate` says."""
    if fate == "kept":
        return
    if fate == "deleted":
        os.remove(path)
    elif fate == "dir":
        os.remove(path)
        os.mkdir(path)
    elif fate == "unreadable":
        os.chmod(path, 0)
    elif fate == "emptied":
        open(path, "w").close()
    elif fate == "overwritten":                    # another valid CSV, of an older format
        with open(path, "w", encoding="utf-8") as f:
            f.write(_LEGACY.replace(",8", ",12"))
    elif fate == "garbage":
        with open(path, "wb") as f:
            f.write(b"\xff\xfe\x00\x81 not a config \x9d\n" * 4)


_GONE = {"deleted", "dir", "unreadable"}
_FATES = ["kept", "deleted", "dir", "unreadable", "emptied", "overwritten", "garbage"]


def _hub(s):
    s.set_hub_depths({1: 2})


def _override(s):
    s.set_register_override(0, 1, 0x2090, 3)


def _scrambler(s):
    s.set_scrambler_overrides({(1, 0): False})


def _fork_adopt(s):
    f = s.fork()
    f.set_hub_depths({1: 2})
    s.adopt(f)


_TRIGGERS = {"hub": _hub, "override": _override, "scrambler": _scrambler,
             "fork-adopt": _fork_adopt}


def _print(s: Session):
    return (s.column_count, len(s.commands), s.audio_count, list(s._csv_snap))


def _csv_notes(notes, name: str):
    return [n.message for n in notes if n.source == name and
            ("changed on disk" in n.message or "can no longer be read" in n.message)]


@pytest.fixture(scope="module")
def capture():
    return _past_the_setup().capture


@pytest.mark.parametrize("trigger", list(_TRIGGERS))
@pytest.mark.parametrize("fate", _FATES)
@pytest.mark.parametrize("fmt", ["current", "legacy"])
def test_a_redecode_reads_the_config_csv_as_an_import_would(capture, tmp_path, fmt, fate,
                                                           trigger):
    if fate == "unreadable" and (sys.platform == "win32" or os.geteuid() == 0):
        pytest.skip("permission bits do not stop this reader")
    path = _write(str(tmp_path / "cfg.csv"), fmt)
    kept = shutil.copy(path, str(tmp_path / "at-import.csv"))
    s = Session(capture, config_csv=path)
    _fate(path, fate, tmp_path)
    with import_notes.collect() as notes:
        _TRIGGERS[trigger](s)
        s.set_hub_depths({1: 3})                 # a second decode gives no second note
    try:
        follows = fmt == "current" and fate not in _GONE
        with import_notes.collect():
            ref = Session(capture, config_csv=path if follows else kept)
            _TRIGGERS[trigger](ref)
            ref.set_hub_depths({1: 3})
        assert _print(s) == _print(ref)
        assert s.config_csv == path
        assert len(_csv_notes(notes, "cfg.csv")) == (0 if fate == "kept" else 1)
    finally:
        if fate == "unreadable":
            os.chmod(path, 0o600)


def test_a_second_edit_is_a_new_change_with_one_more_note(capture, tmp_path):
    path = _write(str(tmp_path / "cfg.csv"), "current")
    s = Session(capture, config_csv=path)
    with import_notes.collect() as notes:
        _fate(path, "overwritten", tmp_path)
        _hub(s)
        s.set_ssp_row(4)
        s.set_ssp_row(5)
        _fate(path, "emptied", tmp_path)
        s.set_hub_depths({1: 4})
        s.set_hub_depths({1: 1})
    assert len(_csv_notes(notes, "cfg.csv")) == 2


def _columns_edited(path: str, out: str) -> str:
    """A current-format copy of the CSV at `path` with another NumColumns_REG."""
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    for i, line in enumerate(lines):
        if line.startswith("NumColumns"):
            cells = line.split(",")
            cells[1] = "16" if cells[1] != "16" else "12"
            lines[i] = ",".join(cells)
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return out


def _restore(src: str, path: str) -> None:
    if os.path.isdir(path):
        os.rmdir(path)
    shutil.copy(src, path)


def test_each_change_of_the_csv_text_gets_one_note_and_the_same_text_none(capture, tmp_path):
    """Each re-decode runs in a scope of its own. One whose file text, or whether the file
    reads, differs from what the previous decode found gives one note, also when it goes back
    to a text or a fate seen before; one that finds what the previous decode found gives
    none."""
    path = _write(str(tmp_path / "cfg.csv"), "current")
    a = shutil.copy(path, str(tmp_path / "a.csv"))
    b = _columns_edited(path, str(tmp_path / "b.csv"))
    s = Session(capture, config_csv=path)
    steps = [("a", None), ("b", lambda: _restore(b, path)), ("a", lambda: _restore(a, path)),
             ("b", lambda: _restore(b, path)), ("b", None), ("deleted", lambda: os.remove(path)),
             ("deleted", None), ("a", lambda: _restore(a, path)), ("dir", lambda: _fate(path, "dir")),
             ("a", lambda: _restore(a, path)), ("dir", lambda: _fate(path, "dir")),
             ("dir", None)]
    got, depth = [], 1
    previous = "a"
    for fate, change in steps:
        if change:
            change()
        depth = 1 + depth % 4
        with import_notes.collect() as notes:
            s.set_hub_depths({1: depth})
        got.append(len(_csv_notes(notes, "cfg.csv")))
        assert got[-1] == (fate != previous), (fate, got)
        previous = fate
    assert got == [0, 1, 1, 1, 0, 1, 0, 1, 1, 1, 1, 0]


@pytest.mark.parametrize("fate", ["deleted", "dir"])
def test_an_edited_file_that_no_longer_reads_decodes_the_import_text(capture, tmp_path, fate):
    """Import A, edit it to B and re-decode (B), then make it unreadable and re-decode: the
    decode is A's, as a fresh import of A gives it, with one note."""
    path = _write(str(tmp_path / "cfg.csv"), "current")
    a = shutil.copy(path, str(tmp_path / "a.csv"))
    b = _columns_edited(path, str(tmp_path / "b.csv"))
    s = Session(capture, config_csv=path)
    _restore(b, path)
    _hub(s)
    with import_notes.collect():
        edited = Session(capture, config_csv=b)
        _hub(edited)
    assert _print(s) == _print(edited)
    _fate(path, fate)
    with import_notes.collect() as notes:
        s.set_hub_depths({1: 3})
    with import_notes.collect():
        ref = Session(capture, config_csv=a)
        ref.set_hub_depths({1: 3})
    assert _print(s) == _print(ref) != _print(edited)
    assert len(_csv_notes(notes, "cfg.csv")) == 1


def test_a_two_decode_scope_whose_second_decode_fails_gives_no_note(capture, tmp_path,
                                                                    monkeypatch):
    """A change read by a decode that is not kept is not reported; the next kept decode
    reports it once."""
    path = _write(str(tmp_path / "cfg.csv"), "current")
    s = Session(capture, config_csv=path)
    _fate(path, "overwritten", tmp_path)
    real = S.run_watched
    runs = []

    def second_stops(decoder):
        runs.append(decoder)
        if len(runs) == 2:
            raise S.DecodeMemoryError(1, 2, 0.5)
        real(decoder)
    before = s.decoder
    with monkeypatch.context() as m:
        m.setattr(Session, "_sspa_anchor", lambda self: 100 if runs else -1)  # moves once
        m.setattr(S, "run_watched", second_stops)
        with import_notes.collect() as notes, pytest.raises(S.DecodeMemoryError):
            _hub(s)
    assert len(runs) == 2 and not _csv_notes(notes, "cfg.csv")
    assert s.decoder is before
    with import_notes.collect() as notes:
        _hub(s)
    assert len(_csv_notes(notes, "cfg.csv")) == 1


@pytest.mark.parametrize("kind", ["missing", "dir", "unreadable"])
def test_a_region_import_refuses_what_a_global_import_refuses(capture, tmp_path, kind):
    if kind == "unreadable" and (sys.platform == "win32" or os.geteuid() == 0):
        pytest.skip("permission bits do not stop this reader")
    path = str(tmp_path / "cfg.csv")
    if kind == "dir":
        os.mkdir(path)
    elif kind == "unreadable":
        _write(path, "current")
        os.chmod(path, 0)
    s = Session(capture, source={"type": "test"})
    with pytest.raises(Exception) as whole:
        s.apply_config_csv(path)
    before = (dict(s.csv_sections), dict(s.source), s.decoder)
    try:
        with pytest.raises(whole.type):
            s.apply_config_csv_at(None, path)
        assert (dict(s.csv_sections), dict(s.source), s.decoder) == before
    finally:
        if kind == "unreadable":
            os.chmod(path, 0o600)


@pytest.mark.parametrize("fate", ["kept", "deleted", "overwritten"])
def test_a_region_csv_is_read_again_by_every_redecode(capture, tmp_path, fate):
    path = _write(str(tmp_path / "region.csv"), "current")
    kept = shutil.copy(path, str(tmp_path / "at-import.csv"))
    s = Session(capture, source={"type": "test"})
    s.apply_config_csv_at(None, path)
    _fate(path, fate, tmp_path)
    with import_notes.collect() as notes:
        _hub(s)
    ref = Session(capture, source={"type": "test"})
    ref.apply_config_csv_at(None, path if fate == "overwritten" else kept)
    _hub(ref)
    assert (s.column_count, len(s.commands), s.audio_count) == \
        (ref.column_count, len(ref.commands), ref.audio_count)
    assert s.csv_sections == {0: path}
    assert len(_csv_notes(notes, "region.csv")) == (0 if fate == "kept" else 1)


def test_a_region_entry_a_reopen_cannot_read_stays_listed_and_decodes_nothing(capture,
                                                                             tmp_path):
    missing = str(tmp_path / "gone.csv")
    with import_notes.collect() as notes:
        s = Session(capture, source={"type": "test"}, csv_sections={0: missing})
    with pytest.raises(OSError) as e:
        os.stat(missing)                        # the region read's error, in the system's words
    assert [n.message for n in notes if n.source == "gone.csv"] == [
        f"not read ({read_reason(e.value)}); region 1 decodes as the wire says."]
    plain = Session(capture, source={"type": "test"})
    assert (s.column_count, len(s.commands)) == (plain.column_count, len(plain.commands))
    _hub(s)
    assert s.csv_sections == {0: missing} and s.source["config_csv@0"] == missing
    assert s.csv_section_at(0) == missing
    s.apply_config_csv_at(0, None)
    assert s.csv_sections == {} and "config_csv@0" not in s.source


def test_a_reopen_whose_global_csv_is_gone_decodes_as_the_wire_says(tmp_path):
    path = str(tmp_path / "gone.csv")
    demo_config().to_csv_file(path)
    with import_notes.collect():
        source = dict(Session.from_demo(300, config_csv=path).source)
    os.remove(path)
    with import_notes.collect() as notes:
        s = Session.from_source(source)
    assert [n.message for n in notes if n.source == "gone.csv"] == [
        "not read (No such file or directory); the capture decodes as the wire says."]
    plain = Session.from_demo(300)
    assert s.config_csv == "" and (s.column_count, len(s.commands), s.audio_count) == \
        (plain.column_count, len(plain.commands), plain.audio_count)


def test_a_global_csv_a_reopen_cannot_open_stays_in_a_resaved_workspace(tmp_path):
    """A workspace saved again from a reopen that could not open its global CSV still names
    it, and a reopen that finds the file again decodes with it, with no note."""
    from swi3s_studio.workspace import Workspace
    path = str(tmp_path / "gone.csv")
    demo_config().to_csv_file(path)
    with import_notes.collect():
        with_csv = Session.from_demo(300, config_csv=path)
    os.rename(path, path + ".away")
    with import_notes.collect():
        reopened = Session.from_source(dict(with_csv.source))
    ws_path = str(tmp_path / "w.swi3s")
    Workspace.single(dict(reopened.source)).save(ws_path)
    os.rename(path + ".away", path)
    source = Workspace.load(ws_path).links[0].source
    assert source["config_csv"] == path
    with import_notes.collect() as notes:
        s = Session.from_source(source)
    assert [n for n in notes if n.source == "gone.csv"] == []
    assert s.config_csv == path and (s.column_count, len(s.commands), s.audio_count) == \
        (with_csv.column_count, len(with_csv.commands), with_csv.audio_count)


def test_no_config_file_is_created(capture, tmp_path, monkeypatch):
    """Importing an older-format CSV, re-decoding, forking and adopting create no file."""
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    path = _write(str(tmp_path / "legacy.csv"), "legacy")
    s = Session(capture, config_csv=path)
    _fork_adopt(s)
    s.apply_config_csv(path)
    s.apply_config_csv_at(None, path)
    assert list(scratch.iterdir()) == []


def test_one_settings_builder():
    """session.py fills a DecoderSettings in one function, `_decoder_settings` (and copies
    one field by field for the bring-up check, `_settings_copy`). Structural: it guards the
    one-builder rule, which no behaviour shows while a second builder agrees with the first."""
    tree = ast.parse(pathlib.Path(S.__file__).read_text(encoding="utf-8"))
    builders = sorted({fn.name for fn in ast.walk(tree)
                       if isinstance(fn, ast.FunctionDef)
                       for node in ast.walk(fn)
                       if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                       and node.func.attr == "DecoderSettings"})
    assert builders == ["_decoder_settings", "_settings_copy"]


@pytest.mark.parametrize("kind", fault_fs.READ_FAULTS)
def test_every_read_fault_keeps_the_import_text_and_refuses_a_region_import(capture, tmp_path,
                                                                          kind):
    """A re-read that meets a read fault (`fault_fs.READ_FAULTS`) keeps the import-time text
    with one change naming the file; a region import of that path raises what a global import
    raises and changes nothing."""
    if kind in ("no_permission", "dangling_link", "link_loop") and (
            sys.platform == "win32" or os.geteuid() == 0):
        pytest.skip("needs POSIX file modes and symlinks, as a user")
    from dataclasses import replace

    from swi3s_studio.config_csv_import import ConfigCsvSource
    good = ConfigCsvSource.read(_write(str(tmp_path / "cfg.csv"), "current"))
    bad, _error, _errno = fault_fs.unreadable(kind, tmp_path)
    src = replace(good, path=bad)
    got, change = src.current()
    assert got.text == src.text and change is not None
    assert change.notes[0].startswith("can no longer be read")
    s = Session(capture, source={"type": "test"})
    before = (dict(s.csv_sections), s.decoder)
    try:
        with pytest.raises((OSError, ValueError)) as whole:
            s.apply_config_csv(bad)
        with pytest.raises(whole.type):
            s.apply_config_csv_in(0, bad)
        assert (dict(s.csv_sections), s.decoder) == before
    finally:
        if kind == "no_permission":
            os.chmod(bad, 0o600)


def test_a_file_that_changes_and_then_fails_to_read_keeps_the_import_text(tmp_path,
                                                                        monkeypatch):
    """A changed file whose full read then fails (it changed again, or no longer upgrades)
    keeps the import-time source, with the 'can no longer be read' change."""
    from swi3s_studio.config_csv_import import ConfigCsvSource
    src = ConfigCsvSource.read(_write(str(tmp_path / "cfg.csv"), "current"))
    _fate(src.path, "overwritten")

    def gone(cls, path):
        raise FileNotFoundError(2, "No such file or directory", path)
    monkeypatch.setattr(ConfigCsvSource, "read", classmethod(gone))
    got, change = src.current()
    assert got.text == src.text and change.notes[0].startswith("can no longer be read")


@pytest.mark.parametrize("form", ["str", "bytes", "path"])
def test_a_config_csv_path_of_any_form_is_held_as_one_text(capture, tmp_path, form):
    """apply_config_csv, apply_config_csv_in and the constructor take a path as text, bytes
    or a path-like and hold it as one text (`os.fsdecode`) in the source descriptor and the
    imposed source alike; the file reads, so no note says it does not."""
    path = _write(str(tmp_path / "cfg.csv"), "current")
    given = {"str": path, "bytes": os.fsencode(path), "path": pathlib.Path(path)}[form]
    with import_notes.collect() as notes:
        s = Session(capture, source={"type": "test"})
        s.apply_config_csv(given)
        built = Session(capture, config_csv=given)
        s.apply_config_csv_in(0, given)
        _hub(s)
    assert s.source["config_csv"] == s._csv.path == path
    assert built.source["config_csv"] == built._csv.path == path
    assert s.csv_sections == {0: path} and s.source["config_csv@0"] == path
    assert not _csv_notes(notes, "cfg.csv")


@pytest.mark.parametrize("key", ["path", "clock_path"])
def test_a_source_file_given_as_a_path_like_names_the_label(key):
    """label_of names a file given as text, bytes or a path-like by its base name."""
    for v in ("/x/cap.sal", b"/x/cap.sal", pathlib.PurePosixPath("/x/cap.sal")):
        src = {"type": "test", key: v, "data_path": "/x/d.wfm"} if key == "clock_path" else \
            {"type": "test", key: v}
        want = "cap.sal & d.wfm" if key == "clock_path" else "cap.sal"
        assert Session.label_of(src) == want, v
