"""File writing shared by every saver and exporter: `write_whole`, and `remove_unheld`, the
liveness test of the temporary files it leaves behind when a writer is killed."""
from __future__ import annotations

import atexit
import contextlib
import errno
import io
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
from typing import IO, Callable, Iterable, Iterator

# Windows' file rules: an open file can be neither removed nor replaced, and there is no
# flock. Every Windows branch taken while writing reads this switch, so a test patches it
# alone. Two branches read sys.platform instead and do not follow a patch: the import of
# fcntl with `_flock` below, and `_sync`'s macOS F_FULLFSYNC.
_WINDOWS = sys.platform == "win32"
if sys.platform != "win32":
    import fcntl

    def _flock(fd: int, wait: bool) -> None:
        """An exclusive flock of `fd`, waiting for it or failing at once."""
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
else:
    def _flock(fd: int, wait: bool) -> None:
        """Windows has no flock: a writer holds its file by keeping it open."""

# The temporary file a write fills beside its target: a fixed length, whatever the target.
TEMP_PATTERN = re.compile(r"\.swi3s-[0-9a-f]{16}\.tmp")
# A temporary file named after its target, the form `.{name}.{8 hex}.tmp`: it holds no lock.
_TARGET_TEMP = re.compile(r"\.(.+)\.[0-9a-f]{8}\.tmp")
SWEEP_AFTER_S = 60                   # a temporary file younger than this is never swept
TARGET_TEMP_AFTER_S = 3600           # nor is a target-named one younger than this
# Sync errors that mean the file system has no sync: the write goes ahead unsynced.
_NO_SYNC = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})
_CHUNK = 1 << 20
_BINARY = getattr(os, "O_BINARY", 0)
_writing: set[str] = set()           # the temporary files this process is writing


def _renamed(e: OSError, where: str) -> OSError:
    """`e` naming `where`; an error with no errno is returned as it is."""
    if e.errno is None:
        return e
    winerror = getattr(e, "winerror", None)
    if winerror:
        return OSError(e.errno, e.strerror, where, winerror)
    return OSError(e.errno, e.strerror, where)


@contextlib.contextmanager
def _naming(where: str) -> Iterator[None]:
    """An OSError of the block, re-raised naming `where` (`_renamed`)."""
    try:
        yield
    except OSError as e:
        named = _renamed(e, where)
        if named is e:
            raise
        raise named from e


def _close(f: int | IO, where: str, cleanup: bool = False) -> None:
    """Close `f`, a descriptor or a file object. Every descriptor and file object this module
    opens is closed here; a target that is not a regular file is written through `open` directly.
    A close on the write's path is part of the write: its error raises naming `where`. A
    cleanup close, after a failure, does not raise: its error is added as a note to the error
    being handled."""
    failing = sys.exc_info()[1]
    try:
        with _naming(where):
            if isinstance(f, int):
                os.close(f)
            else:
                f.close()
    except OSError as e:
        if not cleanup:
            raise
        if failing is not None:
            failing.add_note(f"closing {where} after it also failed: {e}")


class _TargetFileIO(io.FileIO):
    """The raw file a builder writes: an error of its own writes, which a write system call
    raises naming no file, names `where` (`_naming`)."""

    def __init__(self, fd: int, where: str) -> None:
        super().__init__(fd, "wb", closefd=False)
        self._where = where

    def write(self, b) -> int:
        with _naming(self._where):
            return super().write(b)


def _file_object(fd: int, mode: str, where: str, open_kwargs: dict) -> IO:
    """What `open(fd, mode, **open_kwargs)` gives, on `_TargetFileIO`; it leaves `fd` open."""
    buffered = io.BufferedWriter(_TargetFileIO(fd, where))
    if "b" in mode:
        return buffered
    return io.TextIOWrapper(buffered, **open_kwargs)


def _fill(fd: int, write: Callable[[IO], object], mode: str, where: str,
          open_kwargs: dict) -> None:
    """`write(f)` on a file object over `fd`, flushed and closed (`_close`); `fd` stays open."""
    f = _file_object(fd, mode, where, open_kwargs)
    try:
        write(f)
        f.flush()
    except BaseException:
        _close(f, where, cleanup=True)
        raise
    _close(f, where)


def _sync(fd: int, where: str) -> None:
    """Put `fd`'s content on the disk (macOS: F_FULLFSYNC, else os.fsync). A file system with
    no sync is left unsynced; any other sync error raises naming `where`."""
    try:
        if sys.platform == "darwin":
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
                return
            except OSError as e:
                if e.errno not in _NO_SYNC:
                    raise
        os.fsync(fd)
    except OSError as e:
        if e.errno in _NO_SYNC:
            return
        raise _renamed(e, where) from e


def _copy(src: int, dst: int, src_where: str, dst_where: str) -> int:
    """Copy all of `src` over `dst` from the start of each; returns the bytes copied."""
    with _naming(src_where):
        os.lseek(src, 0, os.SEEK_SET)
    with _naming(dst_where):
        os.lseek(dst, 0, os.SEEK_SET)
    total = 0
    while True:
        with _naming(src_where):
            chunk = os.read(src, _CHUNK)
        if not chunk:
            return total
        view = memoryview(chunk)
        while view:
            with _naming(dst_where):
                n = os.write(dst, view)
            view = view[n:]
            total += n


def remove_unheld(path: str) -> bool:
    """Remove `path` when no process holds it; True when it was removed. POSIX: a writer holds
    its file with `flock`, so a non-blocking lock that succeeds means none does, and the name
    is removed only while it still names the file locked. Windows: an open file cannot be
    removed. A file that cannot be opened or locked (EACCES, a file system with no `flock`)
    is held; nothing here raises."""
    if _WINDOWS:
        try:
            os.remove(path)
        except OSError:
            return False
        return True
    else:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return False
        try:
            _flock(fd, wait=False)
            if os.fstat(fd).st_ino != os.lstat(path).st_ino:
                return False
            os.remove(path)
            return True
        except OSError:
            return False
        finally:
            _close(fd, path, cleanup=True)


def _sweep(folder: str, name: str) -> None:
    """Remove the temporary files in `folder` that no process holds and that are older than
    SWEEP_AFTER_S, and target-named temporary files of `name` older than TARGET_TEMP_AFTER_S."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    now = time.time()
    for entry in entries:
        ours = TEMP_PATTERN.fullmatch(entry.name)
        theirs = None if ours else _TARGET_TEMP.fullmatch(entry.name)
        if not ours and not (theirs and theirs.group(1) == name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or entry.path in _writing:
                continue
            if ours and now - st.st_mtime > SWEEP_AFTER_S:
                remove_unheld(entry.path)
            elif theirs and now - st.st_mtime > TARGET_TEMP_AFTER_S:
                os.remove(entry.path)
        except OSError:
            continue


def _refuses_new_file(e: OSError) -> bool:
    """Whether the temporary file's create failed because the folder will not take a new file
    of its name (permission, or a path past the length limit)."""
    if isinstance(e, PermissionError) or e.errno == errno.ENAMETOOLONG:
        return True
    return _WINDOWS and (e.errno == errno.EINVAL or getattr(e, "winerror", 0) == 206)


def _through_temp(path: str, target: str, fd: int, tmp: str, st: os.stat_result | None,
                  write, mode: str, fsync: bool, open_kwargs: dict) -> None:
    """Fill `tmp` through `fd` and move it over `target`. Windows closes `fd` before the
    replace, since it replaces a closed file only; POSIX closes it after, its lock keeping a
    sweep of another process off `tmp`. That close is part of the write (`_close`): on
    Windows a failed close leaves the replace undone. On any failure `fd` is closed as a
    cleanup and `tmp` removed."""
    open_fd: int | None = fd

    def commit_close() -> None:
        nonlocal open_fd
        open_fd = None                   # a failed close releases the descriptor too
        _close(fd, path)
    try:
        _writing.add(tmp)
        if not _WINDOWS:
            with contextlib.suppress(OSError):   # no flock here: no sweep removes it either
                _flock(fd, wait=True)
        _fill(fd, write, mode, path, open_kwargs)
        if fsync:
            _sync(fd, path)
        if st is not None:
            with _naming(path):
                os.chmod(tmp, stat.S_IMODE(st.st_mode))
        if _WINDOWS:
            commit_close()
        with _naming(path):
            os.replace(tmp, target)
        if open_fd is not None:
            commit_close()
    except BaseException:
        if open_fd is not None:
            _close(open_fd, path, cleanup=True)
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    finally:
        _writing.discard(tmp)


def _in_place(path: str, target: str, exists: bool, write, mode: str, fsync: bool,
              open_kwargs: dict) -> None:
    """Write `target` in place (`write_whole`). A close of the target's descriptor is part of
    the write (`_close`); a close of a staging file is a cleanup. After any failure, a target
    that existed gets its previous content back, through a descriptor opened again when the
    failure was the close of the one writing it, and a new target is removed."""
    staging = tempfile.gettempdir()
    if not exists:
        with _naming(path):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o666)
        open_fd: int | None = fd
        try:
            _fill(fd, write, mode, path, open_kwargs)
            if fsync:
                _sync(fd, path)
            open_fd = None               # a failed close releases the descriptor too
            _close(fd, path)
        except BaseException:
            if open_fd is not None:
                _close(open_fd, path, cleanup=True)
            with contextlib.suppress(OSError):
                os.remove(target)
            raise
        return
    with _naming(staging):
        new = tempfile.TemporaryFile()
    try:
        with _naming(staging):
            old = tempfile.TemporaryFile()
    except BaseException:
        _close(new, staging, cleanup=True)
        raise
    try:
        _fill(new.fileno(), write, mode, staging, open_kwargs)
        with _naming(path):
            src = os.open(target, os.O_RDONLY | _BINARY)
        try:
            old_size = _copy(src, old.fileno(), path, staging)
        except BaseException:
            _close(src, path, cleanup=True)
            raise
        _close(src, path)
        _over(path, target, new, old, old_size, fsync)
    finally:
        _close(old, staging, cleanup=True)
        _close(new, staging, cleanup=True)


def _over(path: str, target: str, new: IO, old: IO, old_size: int, fsync: bool) -> None:
    """Copy `new` over `target`, sync it and close it; after any failure, put `old` back."""
    staging = tempfile.gettempdir()
    with _naming(path):
        fd = os.open(target, os.O_WRONLY | _BINARY)
    open_fd: int | None = fd
    try:
        size = _copy(new.fileno(), fd, staging, path)
        with _naming(path):
            os.ftruncate(fd, size)
        if fsync:
            _sync(fd, path)
        open_fd = None                   # a failed close releases the descriptor too
        _close(fd, path)
    except BaseException:
        try:
            if open_fd is None:
                with _naming(path):
                    open_fd = os.open(target, os.O_WRONLY | _BINARY)
            _copy(old.fileno(), open_fd, staging, path)
            with _naming(path):
                os.ftruncate(open_fd, old_size)
            back, open_fd = open_fd, None
            _close(back, path)
        except OSError as r:
            raise OSError(r.errno, "its previous content could not be put back: "
                          f"{r.strerror or r}", path) from r
        finally:
            if open_fd is not None:
                _close(open_fd, path, cleanup=True)
        raise


def write_whole(path: str, write: Callable[[IO], object], mode: str = "wb", fsync: bool = False,
                **open_kwargs) -> None:
    """Write `path` with `write(f)` (its return value is ignored). `mode` ("wb" or "w") and
    `open_kwargs` (encoding, newline, errors) are `open`'s.

    `write(f)` fills a new file beside `path`, which replaces `path` once complete: after a
    failure, an interrupt or a crash `path` holds its previous content or the new content,
    whole. In a folder that does not allow a new file beside `path`, `path` is written in
    place from copies of the new and the previous content made first in the system's
    temporary folder (twice the file's size there); a failure puts the previous content back,
    and only a process killed while the new content is copied in can leave `path` partial
    (or, for a new file, a partial new file). With `fsync` the content is on the disk before
    it replaces `path`; a sync that fails raises and keeps the previous content, and a file
    system with no sync is written unsynced. A close of the new file that fails raises naming
    `path`: on Windows, which closes it before the replace, `path` keeps its previous content;
    on POSIX, which closes it after, the new content is in place. Written in place, a close
    that fails is a failure like any other: the previous content is put back.

    An error of the write's own file operations names `path` (the temporary folder for the
    copies); an error the writer raises is passed on as it is, except that one from writing
    the new file names `path`. A write removes the temporary files of this kind in the folder
    that no running process holds (`remove_unheld`).

    The new file takes an existing target's mode; a symbolic link at `path` stays a link. An
    existing target the user cannot write raises PermissionError and is left alone. A target
    that is not a regular file (os.devnull, a pipe) is written directly. Hard links to the
    target are not preserved: the other names keep the old content."""
    target = os.path.realpath(path)
    folder, name = os.path.split(target)
    try:
        st: os.stat_result | None = os.stat(target)
    except OSError:
        st = None
    if st is not None and not stat.S_ISREG(st.st_mode):
        with open(path, mode, **open_kwargs) as f:
            write(f)
        return
    if st is not None and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
    _sweep(folder, name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY
    while True:
        tmp = os.path.join(folder, f".swi3s-{secrets.token_hex(8)}.tmp")
        try:
            fd = os.open(tmp, flags, 0o666)
            break
        except FileExistsError:
            continue
        except OSError as e:
            if not _refuses_new_file(e):
                raise _renamed(e, path) from e
            _in_place(path, target, st is not None, write, mode, fsync, open_kwargs)
            return
    _through_temp(path, target, fd, tmp, st, write, mode, fsync, open_kwargs)


SCRATCH_PREFIX = "swi3s-scratch-"
SCRATCH_STALE_S = 3600               # a scratch folder with no owner file older than this is swept
_OWNER = "owner"


class Handle:
    """One file in a scratch folder, with one owner: `release()` removes it, and the folder
    once it is empty. Safe to call more than once; nothing here raises."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._released = False

    def fill(self, size: int, chunks: Iterable[tuple[int, bytes]],
             done: Callable[[], None]) -> None:
        """Create the file at `size` bytes and write every byte of each (byte offset, bytes)
        chunk at its offset, unbuffered, calling `done()` after each. A write that writes no
        byte is an OSError; an OSError leaves every chunk before it written."""
        with open(self.path, "wb", buffering=0) as f:
            f.truncate(size)
            for off, data in chunks:
                f.seek(off)
                rest = memoryview(data)
                while rest:
                    wrote = f.write(rest)
                    if not wrote:
                        raise OSError(errno.EIO, "no byte could be written", self.path)
                    rest = rest[wrote:]
                done()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        for remove, where in ((os.remove, self.path), (os.rmdir, os.path.dirname(self.path))):
            try:
                remove(where)
            except OSError:          # held (Windows), already gone, or the folder not empty
                return


class Scratch:
    """The process's scratch folder, `<temp>/swi3s-scratch-<16 hex>/`, for files the
    application makes for itself (a large capture's audio). An owner file in it is held, by
    `flock` (POSIX) or by being open (Windows), for the process's lifetime, so `sweep_stale`
    removes exactly the folders of processes that are gone. `Scratch.get()` makes it on first
    use and then sweeps; the application also sweeps at start-up. `dir(kind)` gives a new
    subfolder in it. Every failure is an OSError naming the folder.

    A normal exit removes the folder: every file in it, then the owner file and the folder.
    A file that cannot be removed, one a live map still holds on Windows, stays, and so does
    the owner file, no longer held, for the next sweep to remove the folder."""

    _the: "Scratch | None" = None

    def __init__(self) -> None:
        root = tempfile.mkdtemp(prefix=SCRATCH_PREFIX)
        try:
            fd = os.open(os.path.join(root, _OWNER), os.O_CREAT | os.O_RDWR | _BINARY, 0o600)
        except OSError:
            os.rmdir(root)
            raise
        _flock(fd, wait=False)
        self.root = root
        self._owner: int | None = fd
        atexit.register(self._leave)

    @classmethod
    def get(cls) -> "Scratch":
        if cls._the is None:
            cls._the = cls()
            cls.sweep_stale()
        return cls._the

    def _leave(self) -> None:
        """Remove the folder at a normal exit (the class docstring), once; nothing here
        raises."""
        if self._owner is None:
            return
        with contextlib.suppress(OSError):
            os.close(self._owner)
        self._owner = None
        owner = os.path.join(self.root, _OWNER)
        try:
            entries = [e.path for e in os.scandir(self.root) if e.path != owner]
        except OSError:
            return
        for path in entries:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    os.remove(path)
        with contextlib.suppress(OSError):
            if os.listdir(self.root) == [_OWNER]:
                os.remove(owner)
                os.rmdir(self.root)

    def dir(self, kind: str) -> str:
        """A new, empty subfolder `<kind>-<hex>` of the scratch folder."""
        return tempfile.mkdtemp(prefix=f"{kind}-", dir=self.root)

    @classmethod
    def sweep_stale(cls, temp: str | None = None) -> int:
        """Remove the scratch folders in `temp` (the system temporary folder) whose owner
        file no process holds, and those with no owner file older than SCRATCH_STALE_S; this
        process's is kept, and so is one whose owner file is younger than SWEEP_AFTER_S (its
        process may not hold it yet). Returns how many were removed; a folder that cannot be
        removed is left."""
        temp = temp or tempfile.gettempdir()
        mine = cls._the.root if cls._the is not None else None
        removed = 0
        try:
            entries = [e for e in os.scandir(temp) if e.name.startswith(SCRATCH_PREFIX)]
        except OSError:
            return 0
        for entry in entries:
            if entry.path == mine or not entry.is_dir(follow_symlinks=False):
                continue
            owner = os.path.join(entry.path, _OWNER)
            try:
                if os.path.exists(owner):
                    stale = (time.time() - os.stat(owner).st_mtime > SWEEP_AFTER_S
                             and remove_unheld(owner))
                else:
                    stale = time.time() - entry.stat(follow_symlinks=False).st_mtime > SCRATCH_STALE_S
            except OSError:
                continue
            if stale:
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += not os.path.exists(entry.path)
        return removed
