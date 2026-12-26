"""Faults for `fsutil.write_whole` and its callers: the shared oracle of the file-writing tests;
and the paths a reader of a named file cannot read (`READ_FAULTS`, `unreadable`).

`inject(monkeypatch, fault)` installs one fault; `run(path, ...)` writes NEW over the target
and returns the exception raised, or None; `whole(path, old)` is the property every case
asserts. A file-size limit stands in for a full disk: a write past it fails with EFBIG from
the file object itself, as ENOSPC does on a full disk.
"""
from __future__ import annotations

import contextlib
import errno
import os
import subprocess
import sys
import tempfile
import textwrap
import time

OLD = b"OLD-CONTENT\n" * 8                 # 96 bytes, under every size limit used here
NEW = b"NEW-CONTENT-" * 8192               # 96 KiB, past every size limit used here
SIZE_LIMIT = 16384                         # where a limited write fails (EFBIG)

# Where a temporary file of the writer can be refused: by name, so the target itself and the
# system temporary folder are not.
FOLDERS = ("normal", "refuses", "too_long")
FAULTS = ("raises", "efbig", "interrupt", "sync_eio", "sync_enospc", "sync_edquot",
          "replace_fails", "staging_enospc", "close_fails")
NO_SYNC = ("sync_einval", "sync_enotsup", "sync_enosys")

_SYNC_ERRNO = {"sync_eio": errno.EIO, "sync_enospc": errno.ENOSPC,
               "sync_edquot": errno.EDQUOT, "sync_einval": errno.EINVAL,
               "sync_enotsup": errno.ENOTSUP, "sync_enosys": errno.ENOSYS}


def _is_temp(path) -> bool:
    return str(path).endswith(".tmp")


def refuse_temps(monkeypatch, err: int) -> None:
    """Every temporary file beside a target fails to be created with `err`."""
    real = os.open

    def opening(path, flags, *a, **k):
        if _is_temp(path) and flags & os.O_CREAT:
            raise OSError(err, os.strerror(err), path)
        return real(path, flags, *a, **k)
    monkeypatch.setattr(os, "open", opening)


def fail_sync(monkeypatch, err: int, calls: list | None = None) -> None:
    """Every file sync (os.fsync and macOS F_FULLFSYNC) fails with `err`, or is counted in
    `calls` when `err` is 0."""
    def syncing(*_a):
        if calls is not None:
            calls.append(1)
        if err:
            raise OSError(err, os.strerror(err))
    monkeypatch.setattr(os, "fsync", syncing)
    if sys.platform == "darwin":
        import fcntl
        real_fcntl = fcntl.fcntl

        def fcntl_call(fd, cmd, *a):
            if cmd == fcntl.F_FULLFSYNC:
                return syncing()
            return real_fcntl(fd, cmd, *a)
        monkeypatch.setattr(fcntl, "fcntl", fcntl_call)


@contextlib.contextmanager
def size_limit(nbytes: int = SIZE_LIMIT):
    """Writes past `nbytes` in any regular file fail with EFBIG (POSIX), as on a full disk."""
    import resource
    import signal
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    old = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (nbytes, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, old)


def fail_close(monkeypatch, which=lambda path, flags: True, once: bool = False) -> None:
    """Closing a descriptor os.open returned for (`path`, `flags`) matching `which` (every
    one, by default) releases it and then fails with EIO, as a write-behind error reported at
    close does; with `once`, only the first such close fails."""
    real_open, real_close = os.open, os.close
    failing: set[int] = set()
    failed: list[int] = []

    def opening(path, flags, *a, **k):
        fd = real_open(path, flags, *a, **k)
        if which(path, flags) and not (once and failed):
            failing.add(fd)
        return fd

    def closing(fd):
        real_close(fd)
        if fd in failing:
            if once:
                failing.clear()
            failing.discard(fd)
            failed.append(fd)
            raise OSError(errno.EIO, os.strerror(errno.EIO))
    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "close", closing)


def inject(monkeypatch, fault: str) -> contextlib.AbstractContextManager:
    """Install `fault`; returns the context the write must run in (the size limit, or none)."""
    if fault == "close_fails":
        fail_close(monkeypatch)
    elif fault in _SYNC_ERRNO:
        fail_sync(monkeypatch, _SYNC_ERRNO[fault])
    elif fault == "replace_fails":
        def replacing(src, dst, *a, **k):
            raise OSError(errno.EIO, os.strerror(errno.EIO), src, dst)
        monkeypatch.setattr(os, "replace", replacing)
    elif fault == "staging_enospc":
        def staging(*a, **k):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), tempfile.gettempdir())
        monkeypatch.setattr(tempfile, "TemporaryFile", staging)
    elif fault == "efbig":
        return size_limit()
    return contextlib.nullcontext()


def folder(monkeypatch, kind: str) -> None:
    if kind == "refuses":
        refuse_temps(monkeypatch, errno.EACCES)
    elif kind == "too_long":
        refuse_temps(monkeypatch, errno.ENAMETOOLONG)


def windows_files(monkeypatch) -> None:
    """Windows' rule for open files, on every system, with `fsutil` taking its Windows path
    (`fsutil._WINDOWS`; nothing else sees Windows): os.remove of a file, or os.replace from or onto one, that a descriptor os.open returned
    still holds open fails with PermissionError, as a sharing violation does."""
    from swi3s_studio import fsutil
    real_open, real_remove, real_replace = os.open, os.remove, os.replace
    opened: list[int] = []

    def opening(path, flags, *a, **k):
        fd = real_open(path, flags, *a, **k)
        opened.append(fd)
        return fd

    def refuse_if_held(path) -> None:
        try:
            st = os.stat(path)
        except OSError:
            return
        for fd in opened:
            try:
                held = os.fstat(fd)
            except OSError:
                continue
            if (held.st_dev, held.st_ino) == (st.st_dev, st.st_ino):
                raise PermissionError(errno.EACCES, "the file is open", path)

    def removing(path, *a, **k):
        refuse_if_held(path)
        return real_remove(path, *a, **k)

    def replacing(src, dst, *a, **k):
        refuse_if_held(src)
        refuse_if_held(dst)
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(fsutil, "_WINDOWS", True)
    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "remove", removing)
    monkeypatch.setattr(os, "replace", replacing)


def builder(fault: str):
    """The `write(f)` of a case: NEW, written in pieces, failing half-way for the builder faults."""
    def write(f):
        half = len(NEW) // 2
        f.write(NEW[:half])
        if fault == "raises":
            raise RuntimeError("the builder failed")
        if fault == "interrupt":
            raise KeyboardInterrupt
        f.write(NEW[half:])
    return write


def run(path: str, write, fsync: bool = False, **kw) -> BaseException | None:
    from swi3s_studio.fsutil import write_whole
    try:
        write_whole(path, write, fsync=fsync, **kw)
    except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt is a case
        return e
    return None


def whole(path: str, old: bytes | None) -> str | None:
    """None when `path` holds `old` byte for byte (absent when `old` is None) or NEW complete;
    otherwise what it holds instead."""
    try:
        with open(path, "rb") as f:
            got: bytes | None = f.read()
    except FileNotFoundError:
        got = None
    if got == old or got == NEW:
        return None
    return "absent" if got is None else f"{len(got)} bytes starting {got[:12]!r}"


def leftovers(folder_path: str, keep: set[str]) -> list[str]:
    return sorted(set(os.listdir(folder_path)) - keep)


_CHILD = textwrap.dedent("""
    import errno, os, sys, time
    sys.path.insert(0, sys.argv[1])
    from swi3s_studio.fsutil import write_whole
    path, how = sys.argv[2], sys.argv[3]
    if how == "inplace":
        real = os.open
        def opening(p, flags, *a, **k):
            if str(p).endswith(".tmp") and flags & os.O_CREAT:
                raise PermissionError(errno.EACCES, "refused", p)
            return real(p, flags, *a, **k)
        os.open = opening
    def write(f):
        f.write(b"PART" * 4096)
        f.flush()
        print("ready", flush=True)
        time.sleep(60)
    write_whole(path, write)
""")


def kill_mid_write(path: str, how: str) -> None:
    """A child writes to `path` ("temp": through a temporary file; "inplace": in a folder that
    refuses one), stops half-way through `write(f)`, and is killed there."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = subprocess.Popen([sys.executable, "-c", _CHILD, root, path, how],
                         stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "ready"
    finally:
        _stop(p)


_HOLD = textwrap.dedent("""
    import fcntl, os, sys, time
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX)
    print("held", flush=True)
    time.sleep(60)
""")


@contextlib.contextmanager
def hold_temp(path: str):
    """A live writer in another process: it creates `path` and holds its lock until the block
    ends (POSIX)."""
    p = subprocess.Popen([sys.executable, "-c", _HOLD, path], stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "held"
        yield
    finally:
        _stop(p)


def _stop(p: subprocess.Popen) -> None:
    p.kill()
    p.wait()
    if p.stdout is not None:
        p.stdout.close()


def age(path: str, seconds: float) -> None:
    """Set `path`'s modification time `seconds` in the past."""
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


# Paths a reader cannot read, each with the OSError subclass and errno it raises.
READ_FAULTS = ("missing", "directory", "no_permission", "dangling_link", "link_loop",
               "through_a_file", "name_too_long")


def unreadable(kind: str, folder, content: bytes = OLD) -> tuple[str, type, int]:
    """(a path in `folder` that cannot be read for `kind`, the OSError subclass, the errno).
    "no_permission" and the links need POSIX file modes and symlinks."""
    folder = os.fspath(folder)
    if kind == "missing":
        return os.path.join(folder, "missing.csv"), FileNotFoundError, errno.ENOENT
    if kind == "directory":
        return _as_the_os_names_it(folder, IsADirectoryError, errno.EISDIR)
    if kind == "no_permission":
        path = os.path.join(folder, "locked.csv")
        with open(path, "wb") as f:
            f.write(content)
        os.chmod(path, 0)
        return path, PermissionError, errno.EACCES
    if kind == "dangling_link":
        path = os.path.join(folder, "dangling.csv")
        os.symlink(os.path.join(folder, "nowhere.csv"), path)
        return path, FileNotFoundError, errno.ENOENT
    if kind == "link_loop":
        path = os.path.join(folder, "loop.csv")
        os.symlink(path, path)
        return path, OSError, errno.ELOOP
    if kind == "through_a_file":
        plain = os.path.join(folder, "plain.csv")
        with open(plain, "wb") as f:
            f.write(content)
        return _as_the_os_names_it(os.path.join(plain, "config.csv"), NotADirectoryError,
                                   errno.ENOTDIR)
    if kind == "name_too_long":
        return _as_the_os_names_it(os.path.join(folder, "n" * 300 + ".csv"), OSError,
                                   errno.ENAMETOOLONG)
    raise ValueError(kind)


def _as_the_os_names_it(path: str, error: type, number: int) -> tuple[str, type, int]:
    """(path, the OSError subclass, the errno) a reader of `path` raises: those given, except
    on Windows, which names a path through a file and a name too long as missing and a folder as
    a path it may not open; there a reader raises what Python's own open() raises."""
    if sys.platform != "win32":
        return path, error, number
    try:
        open(path, "rb").close()
    except OSError as e:
        return path, type(e), e.errno
    raise AssertionError(f"{path} opened")


# ---- the audio store's scratch files (fsutil.Scratch, fsutil.Handle, store.arrays) ----

SCRATCH_ERRNOS = (errno.ENOSPC, errno.EDQUOT, errno.EACCES, errno.EROFS, errno.EMFILE, errno.EIO)
# Where a scratch write can fail: making the store's folder, writing its first file or a later
# one (the third), and mapping a written file.
SCRATCH_POINTS = ("folder", "first file", "later file", "map")


# How a scratch file's write can come up short: every write writes half of what it is given
# (the file completes), or the third file's first write writes half and the next raises
# ENOSPC, or the third file's writes write nothing.
SCRATCH_SHORT = ("short write", "short then full", "zero write")


class _ShortFile:
    """A file whose `write` comes up short as `refuse_scratch`'s `point` says."""

    def __init__(self, f, point: str, third: bool) -> None:
        self._f, self._point, self._third, self._writes = f, point, third, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self._f.close()

    def __getattr__(self, name):
        return getattr(self._f, name)

    def write(self, data) -> int:
        self._writes += 1
        view = memoryview(data).cast("B")
        if self._point != "short write" and self._third:
            if self._point == "zero write":
                return 0
            if self._writes > 1:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return self._f.write(view[:max(1, len(view) // 2)])


def refuse_scratch(monkeypatch, point: str, err: int = errno.ENOSPC) -> None:
    """Make the audio store's scratch path fail with OSError `err` at `point`, one of
    SCRATCH_POINTS, or its writes come up short as `point`, one of SCRATCH_SHORT, says."""
    from swi3s_studio import fsutil
    from swi3s_studio.store import arrays

    def refuse(*_a, **_k):
        raise OSError(err, os.strerror(err))
    if point in SCRATCH_SHORT:
        opened = []

        def short_open(path, mode="r", buffering=-1, **kw):
            f = open(path, mode, buffering, **kw)
            if mode != "wb" or buffering != 0:
                return f
            opened.append(path)
            return _ShortFile(f, point, len(opened) == 3)
        monkeypatch.setattr(fsutil, "open", short_open, raising=False)
    elif point == "folder":
        monkeypatch.setattr(fsutil.Scratch, "dir", refuse)
    elif point == "map":
        monkeypatch.setattr(arrays.np, "memmap", refuse)
    else:
        fail_at, files = {"first file": 1, "later file": 3}[point], []
        real = fsutil.Handle.fill

        def fill(self, size, chunks, done):
            files.append(self.path)
            if len(files) == fail_at:
                refuse()
            real(self, size, chunks, done)
        monkeypatch.setattr(fsutil.Handle, "fill", fill)
