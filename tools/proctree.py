"""The child processes a tool starts, and their ending with every descendant.

    with proctree.interruptible():
        got = proctree.run([sys.executable, "-m", "pytest"], cwd=root, timeout=600)

Every child a tool under tools/ starts goes through `run` (tests/test_proctree.py checks the
sources). The child gets a session of its own (a process group of its own on Windows) and
the variable SWI3S_PROCTREE_RUN: the tokens of every enclosing run, os.pathsep-separated,
with this run's own appended. A run's processes are those whose environment holds its token,
which finds a descendant in any process group or session, one whose parent has ended
included; the members of the child's process group, which is also signalled as a whole; and
every descendant, by ancestry, of each of these and of the child. A process whose environment
cannot be read (one that cleared it, or a platform binary whose environment the system hides)
is found by the group or through a found ancestor, so it is missed only when it has left the
child's group and no ancestor of it is found: it, or an ancestor of it, had lost its parent
before the run ends, and every process from it up to that one is outside the group with an
environment that cannot be read. On
POSIX the child is reaped only at the end, so its pid and its group's id stay its own while
the run signals them.

A run ends after its child exits, on its timeout, on any exception in the thread waiting
for it, and when `interruptible()` is left by an exception or `closed()` is entered:
1. its processes are found (by the token, by the group, and by ancestry);
2. the child's group gets SIGINT when the tool was interrupted, else SIGTERM, and every other
   process found gets SIGTERM (Windows: each is terminated);
3. they get `_GRACE` seconds to end;
4. its processes are found again, a process started during the grace included, and killed
   with those found in step 1 and the child's group;
5. the child is reaped.

`closed(interrupted)` ends every live run from every thread and refuses new runs until its
block is left; a block that waits for the threads starting runs (a pool's shutdown) leaves
none started behind it. `interruptible()` makes SIGTERM and SIGHUP raise KeyboardInterrupt in
the main thread and, left by any exception, ends every live run as `closed()` does; nested,
only the outermost installs the handlers. Runs are refused only while a `closed()` block
runs, so an exception a caller handles leaves later runs free to start. While a run starts or
an interrupt ends runs, a further SIGINT, SIGTERM or SIGHUP is recorded and raised once that
is done, so it cannot leave a child unrecorded or cut an ending short.

No pipes: a child's output is the tool's, or, with `capture=True`, temporary files read back
once the run has ended: `out` and `err` as UTF-8 text, an undecodable byte replaced, and
`names()`, the NUL-separated names on the output (`git ... -z`), each a byte that is not
UTF-8 included: on POSIX decoded as the file system decodes a name, so it is the file's own;
on Windows, whose names are Unicode, such a byte kept as a surrogate escape, so the name is
read and names no file there.
"""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field

try:
    import psutil
except ImportError:
    # Every tool imports this module before its main; without psutil it cannot run (exit 2).
    print(f"{os.path.basename(sys.argv[0]) or 'tools'}: could not run: psutil is not installed "
          "for this interpreter (pip install -r requirements.txt)", file=sys.stderr)
    raise SystemExit(2) from None

TOKEN = "SWI3S_PROCTREE_RUN"
_GRACE = 2.0
_WINDOWS = os.name == "nt"
_SIGNALS = tuple(getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n))
_lock = threading.Lock()
_live: dict[str, _Live] = {}
_state = {"closing": False, "depth": 0}


@dataclass
class _Live:
    """A run being waited for: its child, the child held unreaped (POSIX), and the lock the
    one ending of the run holds."""
    child: subprocess.Popen
    held: psutil.Process | None
    lock: threading.Lock = field(default_factory=threading.Lock)
    ended: bool = False


@dataclass
class Run:
    argv: list[str]
    returncode: int
    out: str
    err: str
    timed_out: bool
    raw: bytes = b""

    def names(self) -> list[str]:
        """The NUL-separated names on the captured output (module docstring)."""
        return [n.decode(sys.getfilesystemencoding(), "surrogateescape")
                for n in self.raw.split(b"\0") if n]


def _found(token: str, child: subprocess.Popen) -> dict[int, psutil.Process]:
    """By pid, every process of the run but the child (module docstring): those whose
    SWI3S_PROCTREE_RUN holds `token`, the members of the child's process group, and every
    descendant of these and of the child."""
    found: dict[int, psutil.Process] = {}
    for p in psutil.process_iter():
        try:
            if token in p.environ().get(TOKEN, "").split(os.pathsep) or _in_group(p, child.pid):
                found[p.pid] = p
        except (psutil.Error, OSError, SystemError):    # it ended while being read
            continue
    searched: set[int] = set()
    for pid in [child.pid, *found]:
        if pid in searched:
            continue
        with contextlib.suppress(psutil.Error):
            for p in psutil.Process(pid).children(recursive=True):
                found.setdefault(p.pid, p)
                searched.add(p.pid)
    found.pop(child.pid, None)
    return found


def _in_group(p: psutil.Process, pgid: int) -> bool:
    """Whether `p` is in process group `pgid` (never on Windows)."""
    return not _WINDOWS and os.getpgid(p.pid) == pgid


def _exited(child: subprocess.Popen, held: psutil.Process | None) -> bool:
    """Whether `child` has exited. On POSIX it is not reaped (`held` is it), so its pid and its
    process group's id stay its own until the run has ended."""
    if held is None or child.returncode is not None:     # Windows, or reaped by an ending
        return child.poll() is not None
    try:
        return held.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


def _wait(child: subprocess.Popen, held: psutil.Process | None, timeout: float | None) -> bool:
    """Whether `child` exits within `timeout` seconds (None: waits for it), not reaping it."""
    deadline = None if timeout is None else time.monotonic() + timeout
    delay = 0.0005
    while not _exited(child, held):
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(delay)
        delay = min(2 * delay, 0.05)
    return True


@contextlib.contextmanager
def _shielded(raise_after: bool) -> Iterator[None]:
    """In the main thread, SIGINT, SIGTERM and SIGHUP only recorded while the block runs; a
    recorded one is raised as KeyboardInterrupt after it when `raise_after` is set."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    seen: list[int] = []
    saved = {s: signal.signal(s, lambda n, _f: seen.append(n)) for s in _SIGNALS}
    try:
        yield
    finally:
        for s, h in saved.items():
            signal.signal(s, h)
    if seen and raise_after:
        raise KeyboardInterrupt


def _end(token: str, live: _Live, interrupted: bool) -> None:
    """End sequence steps 1-5 (module docstring) for the run `token`, once: a second ending,
    from another thread, waits for the first."""
    with live.lock:
        if not live.ended:
            _end_once(token, live.child, live.held, interrupted)
            live.ended = True
    with _lock:
        _live.pop(token, None)


def _end_once(token: str, child: subprocess.Popen, held: psutil.Process | None,
              interrupted: bool) -> None:
    first = signal.SIGINT if interrupted else signal.SIGTERM
    found = _found(token, child)
    if _WINDOWS:
        for p in list(found.values()) + ([psutil.Process(child.pid)]
                                         if not _exited(child, held) else []):
            with contextlib.suppress(psutil.Error):
                p.terminate()
    else:
        with contextlib.suppress(OSError):
            os.killpg(child.pid, first)
        for p in found.values():
            with contextlib.suppress(psutil.Error):
                p.send_signal(signal.SIGTERM)
    deadline = time.monotonic() + _GRACE
    while time.monotonic() < deadline and (not _exited(child, held) or
                                            any(_alive(p) for p in found.values()) or
                                            _group_alive(child.pid)):
        time.sleep(0.05)
    found.update(_found(token, child))
    for p in found.values():
        with contextlib.suppress(psutil.Error):
            p.kill()
    if not _WINDOWS:
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)
    if not _exited(child, held):
        with contextlib.suppress(OSError):
            child.kill()
    child.wait()


def _group_alive(pgid: int) -> bool:
    """Whether process group `pgid` has a member that has not exited."""
    for p in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if _in_group(p, pgid) and _alive(p):
                return True
    return False


def _alive(p: psutil.Process) -> bool:
    try:
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def run(argv: list[str], *, cwd: str, env: dict[str, str] | None = None,
        timeout: float | None = None, capture: bool = False, stdin=None) -> Run:
    """`argv` run in `cwd` with `env` (else this process's environment) to its end and its
    descendants' (module docstring); its output read back when `capture` is set. Past
    `timeout` seconds it is ended and the Run says timed_out."""
    token = uuid.uuid4().hex
    child_env = dict(os.environ if env is None else env)
    child_env[TOKEN] = os.pathsep.join(t for t in (os.environ.get(TOKEN), token) if t)
    with contextlib.ExitStack() as files:
        out, err = ((files.enter_context(tempfile.TemporaryFile()),
                     files.enter_context(tempfile.TemporaryFile())) if capture else (None, None))
        with _shielded(raise_after=True), _lock:
            if _state["closing"]:
                raise KeyboardInterrupt
            child = subprocess.Popen(
                argv, cwd=cwd, env=child_env, stdin=stdin, stdout=out, stderr=err,
                start_new_session=not _WINDOWS,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            held = None if _WINDOWS else psutil.Process(child.pid)
            live = _live[token] = _Live(child, held)
        timed_out = interrupted = False
        try:
            timed_out = not _wait(child, held, timeout)
        except BaseException:
            interrupted = True
            raise
        finally:
            with _shielded(raise_after=not interrupted):
                _end(token, live, interrupted)
        raw = [(f.seek(0), f.read())[1] if f else b"" for f in (out, err)]
    text = [r.decode("utf-8", "replace") for r in raw]
    return Run(list(argv), child.returncode, text[0], text[1], timed_out, raw[0])


@contextlib.contextmanager
def arg_file(args: list[str]) -> Iterator[str]:
    """The path of a temporary file holding `args`, one per line in UTF-8, for the block: a
    list of any length for a child that reads its arguments from a file (pytest's `@path`,
    under PYTHONUTF8=1; llvm-profdata's `--input-files`), where a command line is capped
    (32,767 characters on Windows). An argument holding a line break raises ValueError.

    llvm-profdata reads each line trimmed of surrounding whitespace, skips a line starting
    with `#`, and reads a line holding a comma as `<weight>,<file>`, split at the first comma:
    its caller lists each file as `1,<path>`, for a path that does not end in whitespace."""
    if any(c in a for a in args for c in "\r\n"):
        raise ValueError("an argument holding a line break cannot be listed one per line")
    fd, path = tempfile.mkstemp(prefix="args-", suffix=".txt")
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(f"{a}\n" for a in args))
        yield path
    finally:
        os.remove(path)


@contextlib.contextmanager
def interruptible() -> Iterator[None]:
    """The block with SIGTERM and SIGHUP raising KeyboardInterrupt; left by any exception,
    every live run is ended (module docstring)."""
    outer = _state["depth"] == 0 and threading.current_thread() is threading.main_thread()
    saved = {}
    if outer:
        def _raise(_n, _f):
            raise KeyboardInterrupt
        saved = {getattr(signal, n): signal.signal(getattr(signal, n), _raise)
                 for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n)}
    _state["depth"] += 1
    try:
        yield
    except BaseException as e:
        with closed(isinstance(e, KeyboardInterrupt)):
            pass
        raise
    finally:
        _state["depth"] -= 1
        if outer:
            for s, h in saved.items():
                signal.signal(s, h)


@contextlib.contextmanager
def closed(interrupted: bool) -> Iterator[None]:
    """Every live run ended (steps 1-5; the child's group gets SIGINT when `interrupted`), and
    new runs refused until the block is left."""
    with _lock:
        saved = _state["closing"]
        _state["closing"] = True
        live = list(_live.items())
    try:
        with _shielded(raise_after=False):
            for token, one in live:
                _end(token, one, interrupted)
        yield
    finally:
        _state["closing"] = saved
