"""fsutil.write_whole under faults: a failed, interrupted or killed write leaves the old
file or the new one whole, every error names what it is about, every path syncs when asked,
and the next write in a folder removes the temporary files of dead writers."""
from __future__ import annotations

import errno
import os
import sys
import tempfile
from pathlib import Path

import fault_fs as ff
import pytest

pytestmark = pytest.mark.platform        # file systems, locks and signals are per OS

posix_only = pytest.mark.skipif(os.name == "nt", reason="file-size limits and flock are POSIX")


def _target(tmp_path: Path, exists: bool) -> tuple[str, bytes | None]:
    path = tmp_path / "target.bin"
    if exists:
        path.write_bytes(ff.OLD)
        return str(path), ff.OLD
    return str(path), None


@pytest.mark.parametrize("files", ["native", "windows"])
@pytest.mark.parametrize("fsync", [False, True], ids=["nosync", "fsync"])
@pytest.mark.parametrize("fault", ff.FAULTS)
@pytest.mark.parametrize("exists", [True, False], ids=["exists", "absent"])
@pytest.mark.parametrize("where", ff.FOLDERS)
def test_old_or_new_whole(tmp_path, monkeypatch, where, exists, fault, fsync, files):
    """Whatever fails, `path` holds its previous content byte for byte (or is absent if it
    was), or the new content complete, and no temporary file is left beside it: under this
    system's file rules, and under Windows' rule that a file still open is neither removed
    nor replaced (`ff.windows_files`) on every system. A close that fails raises naming
    `path`; where it comes before the replace (Windows) or writes in place, the previous
    content stays."""
    if fault == "efbig" and os.name == "nt":
        pytest.skip("file-size limits are POSIX")
    path, old = _target(tmp_path, exists)
    ff.folder(monkeypatch, where)
    if files == "windows":
        ff.windows_files(monkeypatch)
    with ff.inject(monkeypatch, fault):
        err = ff.run(path, ff.builder(fault), fsync=fsync)
    assert ff.whole(path, old) is None, f"{where}/{fault}: {ff.whole(path, old)}"
    assert ff.leftovers(str(tmp_path), {"target.bin"}) == []
    if fault in ("raises", "interrupt"):
        assert err is not None
    if fault == "close_fails":
        assert isinstance(err, OSError) and err.filename == path, repr(err)
        if where != "normal" or files == "windows" or os.name == "nt":
            assert (Path(path).read_bytes() if Path(path).exists() else None) == old


@pytest.mark.parametrize("files", ["native", "windows"])
@pytest.mark.parametrize("exists", [True, False], ids=["exists", "absent"])
def test_a_failed_close_of_the_target_written_in_place_keeps_the_old(tmp_path, monkeypatch,
                                                                     exists, files):
    """Written in place, a close of the target's own descriptor that fails raises naming
    `path`; the previous content is put back, and a new target removed."""
    path, old = _target(tmp_path, exists)
    ff.folder(monkeypatch, "refuses")
    if files == "windows":
        ff.windows_files(monkeypatch)
    ff.fail_close(monkeypatch, lambda p, flags: str(p) == path and bool(flags & os.O_WRONLY),
                  once=True)
    err = ff.run(path, lambda f: f.write(ff.NEW))
    assert isinstance(err, OSError) and err.filename == path, repr(err)
    assert (Path(path).read_bytes() if Path(path).exists() else None) == old
    assert ff.leftovers(str(tmp_path), {"target.bin"}) == []


def test_a_staging_file_that_cannot_be_made_closes_the_one_already_made(tmp_path, monkeypatch):
    """Written in place, when the second staging file cannot be made, the first is closed, the
    error names the staging folder, and the target keeps its content."""
    path, old = _target(tmp_path, True)
    ff.folder(monkeypatch, "refuses")
    made: list = []
    real = tempfile.TemporaryFile

    def staging_file(*args, **kwargs):
        if made:
            raise OSError(errno.ENOSPC, "no space")
        made.append(real(*args, **kwargs))
        return made[0]

    monkeypatch.setattr(tempfile, "TemporaryFile", staging_file)
    err = ff.run(path, lambda f: f.write(ff.NEW))
    assert isinstance(err, OSError) and err.errno == errno.ENOSPC, repr(err)
    assert err.filename == tempfile.gettempdir(), repr(err)
    assert len(made) == 1 and made[0].closed
    assert Path(path).read_bytes() == old


def test_a_target_that_cannot_be_read_back_is_closed_and_left_as_it_was(tmp_path, monkeypatch):
    """Written in place, a read of the existing target that fails, while its previous content
    is copied aside, closes the descriptor reading it and raises that error naming `path`;
    the target keeps its content and no file is left beside it."""
    path, old = _target(tmp_path, True)
    ff.folder(monkeypatch, "refuses")
    real_open, real_read, real_close = os.open, os.read, os.close
    readers: list[int] = []
    closed: list[int] = []

    def opening(p, flags, *a, **k):
        fd = real_open(p, flags, *a, **k)
        if str(p) == path and not flags & (os.O_WRONLY | os.O_RDWR):
            readers.append(fd)
        return fd

    def reading(fd, n):
        if fd in readers:
            raise OSError(errno.EIO, "input/output error")
        return real_read(fd, n)

    def closing(fd):
        closed.append(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "read", reading)
    monkeypatch.setattr(os, "close", closing)
    err = ff.run(path, lambda f: f.write(ff.NEW))
    assert isinstance(err, OSError) and err.errno == errno.EIO, repr(err)
    assert err.filename == path, repr(err)
    assert len(readers) == 1 and readers[0] in closed
    assert Path(path).read_bytes() == old
    assert ff.leftovers(str(tmp_path), {"target.bin"}) == []


@pytest.mark.parametrize("fault", ["sync_eio", "sync_enospc", "sync_edquot"])
@pytest.mark.parametrize("where", ["normal", "refuses"])
def test_a_failed_sync_raises_and_keeps_the_old(tmp_path, monkeypatch, where, fault):
    path, old = _target(tmp_path, True)
    ff.folder(monkeypatch, where)
    ff.inject(monkeypatch, fault)
    err = ff.run(path, lambda f: f.write(ff.NEW), fsync=True)
    assert isinstance(err, OSError) and err.filename == path, repr(err)
    assert Path(path).read_bytes() == old


@pytest.mark.parametrize("fault", ff.NO_SYNC)
def test_a_file_system_with_no_sync_saves_unsynced(tmp_path, monkeypatch, fault):
    path, _old = _target(tmp_path, True)
    ff.inject(monkeypatch, fault)
    assert ff.run(path, lambda f: f.write(ff.NEW), fsync=True) is None
    assert Path(path).read_bytes() == ff.NEW


@pytest.mark.parametrize("case", ["temp", "inplace", "inplace_new"])
def test_every_path_syncs(tmp_path, monkeypatch, case):
    """With `fsync`, each way of writing syncs the content it leaves at `path`."""
    path, _old = _target(tmp_path, case != "inplace_new")
    if case != "temp":
        ff.refuse_temps(monkeypatch, errno.EACCES if case == "inplace" else errno.ENAMETOOLONG)
    calls: list = []
    ff.fail_sync(monkeypatch, 0, calls)
    assert ff.run(path, lambda f: f.write(ff.NEW), fsync=True) is None
    assert Path(path).read_bytes() == ff.NEW
    assert calls, "the content was not synced"


def _longest_name(tmp_path: Path) -> Path:
    for length in range(255, 200, -1):
        candidate = tmp_path / ("a" * (length - 4) + ".csv")
        try:
            candidate.write_bytes(ff.OLD)
        except OSError:
            continue
        return candidate
    pytest.skip("this file system takes no name longer than 200 bytes")


@pytest.mark.parametrize("fault", ["raises", "interrupt"])
def test_a_long_name_uses_a_temp(tmp_path, fault):
    """A target name of the file system's longest length still goes through a temporary file:
    a failed write leaves it as it was."""
    name = _longest_name(tmp_path)
    err = ff.run(str(name), ff.builder(fault))
    assert err is not None
    assert name.read_bytes() == ff.OLD
    assert [p.name for p in tmp_path.iterdir()] == [name.name]


@posix_only
@pytest.mark.parametrize("how", ["temp", "inplace"])
def test_a_kill_leaves_the_old_whole(tmp_path, how):
    """A writer killed inside `write(f)`, through a temporary file or while the new content is
    staged for an in-place write, leaves the old file whole."""
    path, old = _target(tmp_path, True)
    ff.kill_mid_write(path, how)
    assert Path(path).read_bytes() == old


@posix_only
def test_the_next_write_sweeps_dead_temps(tmp_path, monkeypatch):
    """A write removes every temporary file of this kind in its folder that no process holds
    and that is a minute old; it keeps a live writer's, a young one, an unreadable one, a
    symbolic link, and files of other kinds. A target-named temporary file of the target older
    than an hour is removed; one younger, or of another target, is kept."""
    path, _old = _target(tmp_path, True)
    ff.kill_mid_write(path, "temp")
    killed = [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]
    assert len(killed) == 1, killed
    ff.age(str(tmp_path / killed[0]), 120)
    young = tmp_path / ".swi3s-00000000000000aa.tmp"
    young.write_bytes(b"x")
    unreadable = tmp_path / ".swi3s-00000000000000bb.tmp"
    unreadable.write_bytes(b"x")
    ff.age(str(unreadable), 120)
    os.chmod(unreadable, 0)
    link = tmp_path / ".swi3s-00000000000000cc.tmp"
    link.symlink_to(path)
    ff.age(str(link), 120)
    users = tmp_path / ".x.tmp"
    users.write_bytes(b"x")
    ff.age(str(users), 7200)
    old_own = tmp_path / ".target.bin.0123abcd.tmp"
    old_young = tmp_path / ".target.bin.89abcdef.tmp"
    old_other = tmp_path / ".other.bin.0123abcd.tmp"
    for p, a in ((old_own, 7200), (old_young, 600), (old_other, 7200)):
        p.write_bytes(b"x")
        ff.age(str(p), a)
    live = tmp_path / ".swi3s-00000000000000dd.tmp"
    try:
        with ff.hold_temp(str(live)):
            ff.age(str(live), 120)
            assert ff.run(str(tmp_path / "another.bin"), lambda f: f.write(b"x")) is None
            assert ff.run(path, lambda f: f.write(b"y")) is None
            assert live.exists(), "a live writer's temporary file was removed"
        left = set(os.listdir(tmp_path))
    finally:
        os.chmod(unreadable, 0o600)
    assert killed[0] not in left, "a dead writer's temporary file was left"
    assert old_own.name not in left
    for kept in (young, unreadable, link, users, old_young, old_other):
        assert kept.name in left, kept.name


@posix_only
def test_a_file_system_without_locks_keeps_every_temp(tmp_path, monkeypatch):
    import fcntl
    dead = tmp_path / ".swi3s-00000000000000ee.tmp"
    dead.write_bytes(b"x")
    ff.age(str(dead), 120)

    def no_flock(*_a):
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))
    monkeypatch.setattr(fcntl, "flock", no_flock)
    assert ff.run(str(tmp_path / "t.bin"), lambda f: f.write(b"x")) is None
    assert dead.exists()


@posix_only
def test_a_folder_that_refuses_a_new_file_is_written_in_place(tmp_path):
    """In a 0o555 folder a writable file is written in place; the sweep's refusals there are
    not raised."""
    path, _old = _target(tmp_path, True)
    dead = tmp_path / ".swi3s-00000000000000ff.tmp"
    dead.write_bytes(b"x")
    ff.age(str(dead), 120)
    os.chmod(tmp_path, 0o555)
    try:
        if os.access(tmp_path, os.W_OK):
            pytest.skip("this account writes into read-only folders (superuser)")
        assert ff.run(path, lambda f: f.write(ff.NEW)) is None
        assert Path(path).read_bytes() == ff.NEW
        err = ff.run(path, ff.builder("raises"))
        assert isinstance(err, RuntimeError)
        assert Path(path).read_bytes() == ff.NEW
    finally:
        os.chmod(tmp_path, 0o755)


def _named(case: str, tmp_path: Path, monkeypatch) -> tuple[BaseException | None, object]:
    """Run one naming case; returns (the error, what it must name)."""
    path, _old = _target(tmp_path, True)
    write = lambda f: f.write(ff.NEW)   # noqa: E731
    fsync = False
    if case == "missing_folder":
        path = str(tmp_path / "gone" / "t.bin")
    elif case == "temp_erofs":
        ff.refuse_temps(monkeypatch, errno.EROFS)
    elif case == "replace":
        ff.inject(monkeypatch, "replace_fails")
    elif case == "sync":
        ff.inject(monkeypatch, "sync_eio")
        fsync = True
    elif case in ("write_efbig", "staging_efbig"):
        if os.name == "nt":
            pytest.skip("file-size limits are POSIX")
        if case == "staging_efbig":
            ff.refuse_temps(monkeypatch, errno.EACCES)
        with ff.size_limit():
            err = ff.run(path, write)
        return err, path if case == "write_efbig" else tempfile.gettempdir()
    elif case == "encode":
        def encode(f):
            raise OSError("the PNG could not be encoded")
        return ff.run(path, encode), ("the PNG could not be encoded",)
    elif case == "source_eio":
        def source(f):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return ff.run(path, source), None
    elif case == "source_missing":
        missing = str(tmp_path / "no-such-source.bin")

        def reading(f):
            with open(missing, "rb") as src:
                f.write(src.read())
        return ff.run(path, reading), missing
    return ff.run(path, write, fsync=fsync), path


NAMING = ("missing_folder", "temp_erofs", "replace", "sync", "write_efbig", "staging_efbig",
          "encode", "source_eio", "source_missing")


@pytest.mark.parametrize("case", NAMING)
def test_errors_name_what_failed(tmp_path, monkeypatch, case):
    """An error of the write's own file operations names `path` (the system temporary folder
    for an in-place write's staging); an error the builder raises passes as it is."""
    err, want = _named(case, tmp_path, monkeypatch)
    assert isinstance(err, OSError), repr(err)
    if isinstance(want, tuple):
        assert err.args == want and err.filename is None
    else:
        assert err.filename == want, f"{case}: names {err.filename!r}, not {want!r}"


def test_a_failed_restore_says_so(tmp_path, monkeypatch):
    """In place, when the new content cannot be put in and the previous content cannot be put
    back either, the error names `path` and says so."""
    path, _old = _target(tmp_path, True)
    ff.refuse_temps(monkeypatch, errno.EACCES)

    def no_truncate(*_a):
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    monkeypatch.setattr(os, "ftruncate", no_truncate)
    err = ff.run(path, lambda f: f.write(ff.NEW))
    assert isinstance(err, OSError), repr(err)
    assert err.filename == path
    assert "previous content could not be put back" in str(err)


@posix_only
def test_remove_unheld_keeps_a_live_writers_file(tmp_path):
    from swi3s_studio.fsutil import remove_unheld
    held = tmp_path / ".swi3s-0000000000000011.tmp"
    with ff.hold_temp(str(held)):
        assert remove_unheld(str(held)) is False
        assert held.exists()
    assert remove_unheld(str(held)) is True
    assert not held.exists()


if sys.platform == "darwin":
    def test_a_workspace_save_is_a_full_sync(tmp_path, monkeypatch):
        """On macOS a synced write asks the drive to flush (F_FULLFSYNC), not only the
        kernel."""
        import fcntl
        cmds: list = []
        real = fcntl.fcntl

        def recording(fd, cmd, *a):
            cmds.append(cmd)
            return real(fd, cmd, *a)
        monkeypatch.setattr(fcntl, "fcntl", recording)
        from swi3s_studio.workspace import LinkSpec, Workspace
        Workspace(links=[LinkSpec(source={"type": "demo"})]).save(str(tmp_path / "w.swi3s"))
        assert fcntl.F_FULLFSYNC in cmds


# ------------------------------------------------------- each failure path, by injection
@posix_only
@pytest.mark.parametrize("mode", ["wb", "w"], ids=["binary", "text"])
@pytest.mark.parametrize("where,exists,named", [
    ("normal", True, "target"), ("normal", False, "target"),
    ("refuses", True, "staging"), ("refuses", False, "target")])
def test_a_builders_write_error_names_the_file_it_writes(tmp_path, monkeypatch, mode, where,
                                                         exists, named):
    """A write of the builder that fails in the file object write_whole hands it (past the
    size limit) is raised naming what the builder writes: the target, or the system
    temporary folder it stages in when writing in place, from the original error."""
    path, old = _target(tmp_path, exists)
    ff.folder(monkeypatch, where)
    size = ff.SIZE_LIMIT + 1

    def write(f):
        f.write(b"x" * size if "b" in mode else "x" * size)
        f.flush()
    with ff.size_limit():
        err = ff.run(path, write, mode=mode)
    assert isinstance(err, OSError) and err.errno == errno.EFBIG, err
    assert err.filename == {"target": path, "staging": tempfile.gettempdir()}[named]
    assert isinstance(err.__cause__, OSError) and err.__cause__.filename is None
    assert ff.whole(path, old) is None


@pytest.mark.parametrize("removes", [True, False], ids=["removed", "open-elsewhere"])
def test_remove_unheld_on_windows_is_a_remove_that_may_be_refused(tmp_path, monkeypatch,
                                                                  removes):
    from swi3s_studio import fsutil
    path = tmp_path / ".swi3s-0000000000000012.tmp"
    path.write_bytes(b"x")

    def remove(p):
        if not removes:
            raise PermissionError(errno.EACCES, "in use", p)
        os.unlink(p)
    monkeypatch.setattr(fsutil, "_WINDOWS", True)
    monkeypatch.setattr(fsutil.os, "remove", remove)
    assert fsutil.remove_unheld(str(path)) is removes
    assert path.exists() is not removes


def test_a_temp_file_that_cannot_be_read_is_skipped_and_the_sweep_goes_on(tmp_path, monkeypatch):
    """A temporary file gone or unreadable between the listing and its stat is skipped; the
    sweep removes the next dead one."""
    from swi3s_studio import fsutil
    gone, dead = (tmp_path / f".swi3s-{c * 16}.tmp" for c in "ab")
    for p in (gone, dead):
        p.write_bytes(b"x")
        os.utime(p, (1, 1))
    real = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry, self.name, self.path = entry, entry.name, entry.path

        def stat(self, **kw):
            if self.name == gone.name:
                raise FileNotFoundError(errno.ENOENT, "gone", self.path)
            return self._entry.stat(**kw)
    monkeypatch.setattr(fsutil.os, "scandir",
                        lambda folder: [Entry(e) for e in sorted(real(folder), key=lambda e: e.name)])
    fsutil._sweep(str(tmp_path), "target.bin")
    assert gone.exists() and not dead.exists()


def test_a_temporary_name_already_taken_is_drawn_again(tmp_path, monkeypatch):
    """A temporary name another file already holds is not opened; a new one is drawn and the
    write goes on, leaving the other file as it was."""
    from swi3s_studio import fsutil
    taken = tmp_path / f".swi3s-{'c' * 16}.tmp"
    taken.write_bytes(b"theirs")
    names = iter(["c" * 16, "d" * 16])
    monkeypatch.setattr(fsutil.secrets, "token_hex", lambda n: next(names))
    monkeypatch.setattr(fsutil, "_sweep", lambda folder, name: None)
    target = tmp_path / "target.bin"
    fsutil.write_whole(str(target), lambda f: f.write(ff.NEW))
    assert target.read_bytes() == ff.NEW and taken.read_bytes() == b"theirs"
    assert next(names, None) is None


@posix_only
@pytest.mark.parametrize("mode", ["wb", "w"], ids=["binary", "text"])
@pytest.mark.parametrize("where", ["normal", "refuses"])
def test_a_close_that_fails_after_the_builder_failed_is_a_note_on_its_error(tmp_path,
                                                                         monkeypatch, mode,
                                                                         where):
    """The builder fails with bytes still in the file object's buffer, and writing them on
    close fails too (past the size limit): the builder's error is raised, the close's error
    added to it as a note, and the old file is whole."""
    path, old = _target(tmp_path, True)
    ff.folder(monkeypatch, where)
    size = ff.SIZE_LIMIT

    def write(f):
        f.write(b"x" * size if "b" in mode else "x" * size)
        f.flush()
        f.write(b"y" if "b" in mode else "y")
        raise RuntimeError("the builder failed")
    with ff.size_limit(size):
        err = ff.run(path, write, mode=mode)
    assert isinstance(err, RuntimeError), err
    assert any("also failed" in n and os.strerror(errno.EFBIG) in n
               for n in getattr(err, "__notes__", [])), err
    assert ff.whole(path, old) is None
