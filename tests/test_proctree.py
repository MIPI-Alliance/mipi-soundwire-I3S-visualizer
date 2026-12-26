"""tools/proctree.py and the tools that start children through it: an interrupted or timed-out
tool ends every process it started and their descendants (docs/TESTING.md §1.1)."""
from __future__ import annotations

import ast
import functools
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

import proc_shapes
import psutil
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TOOLS = os.path.join(_ROOT, "tools")
sys.path.append(_TOOLS)
import proctree  # noqa: E402

# The process cases send POSIX signals to process groups and sessions, which Windows has not;
# the source rule for starting children holds on every platform.
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and sessions")


@pytest.fixture
def inherited_sigint(request):
    """SIGINT as this process inherited it: Python's handler, or ignored ("ignored"), as a
    shell starts a background job and the guest gate starts the suite."""
    saved = signal.getsignal(signal.SIGINT)
    if getattr(request, "param", "default") == "ignored":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    yield
    signal.signal(signal.SIGINT, saved if saved is not None else signal.SIG_DFL)


@pytest.fixture(autouse=True)
def sigint_raises(inherited_sigint):
    """SIGINT raises KeyboardInterrupt in this process, whatever it inherited, so an interrupt
    a test sends itself arrives, and every tool a test starts begins with SIGINT at its
    default: exec resets a handled signal and keeps an ignored one."""
    saved = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, saved if saved is not None else signal.SIG_DFL)


_INHERITED = pytest.mark.parametrize("inherited_sigint", ["default", "ignored"], indirect=True)


def _marked(mark: str) -> list[psutil.Process]:
    out = []
    for p in psutil.process_iter():
        try:
            if p.environ().get("PROC_MARK") == mark and p.status() != psutil.STATUS_ZOMBIE:
                out.append(p)
        except (psutil.Error, OSError, SystemError):
            continue
    return out


_PIDS_OF: dict[str, str] = {}


def _left(mark: str) -> list[psutil.Process]:
    """The live processes carrying `mark`, and those whose pid the stand-in recorded under it
    (a platform binary's environment may not be readable)."""
    out = {p.pid: p for p in _marked(mark)}
    path = _PIDS_OF.get(mark, "")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for pid in f.read().split():
                try:
                    p = psutil.Process(int(pid))
                    if p.status() != psutil.STATUS_ZOMBIE and \
                            p.create_time() >= _STARTED[mark] - 1 and \
                            (p.name() == "sleep" or "proc_shapes" in " ".join(p.cmdline())):
                        out[p.pid] = p
                except (psutil.Error, OSError, SystemError):
                    continue
    return list(out.values())


_STARTED: dict[str, float] = {}


@pytest.fixture
def shapes(tmp_path, monkeypatch):
    """The environment the stand-in reads, with a fresh mark; whatever carries the mark or was
    recorded under it is killed afterwards, so a failing case leaves nothing behind."""
    mark = uuid.uuid4().hex
    env = {"PROC_MARK": mark, "PROC_PIDS": str(tmp_path / "pids"), "PROC_TOOLS": _TOOLS,
           "PROC_SIGNAL": str(tmp_path / "signal")}
    _PIDS_OF[mark], _STARTED[mark] = env["PROC_PIDS"], time.time()
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    yield env
    for p in _left(mark):
        try:
            p.kill()
        except psutil.Error:
            pass


def _pids(env) -> list[int]:
    if not os.path.exists(env["PROC_PIDS"]):
        return []
    with open(env["PROC_PIDS"], encoding="utf-8") as f:
        return [int(p) for p in f.read().split()]


def _wait_pids(env, count: int, limit: float = 60) -> None:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if len(_pids(env)) >= count:
            return
        time.sleep(0.05)
    raise AssertionError("the stand-in did not start its processes")


def _gone(mark: str, limit: float = 3) -> list[psutil.Process]:
    end = time.monotonic() + limit
    while time.monotonic() < end and _left(mark):
        time.sleep(0.1)
    return _left(mark)


@functools.lru_cache(maxsize=None)
def _environment_hidden() -> bool:
    """Whether this system hides a platform binary's environment from psutil."""
    probe = subprocess.Popen(["/bin/sleep", "5"], env=dict(os.environ, PROC_PROBE="1"))
    try:
        time.sleep(0.2)
        return psutil.Process(probe.pid).environ().get("PROC_PROBE") != "1"
    except psutil.Error:
        return True
    finally:
        probe.kill()
        probe.wait()


def _the_limit(shape: str, leaf: str, parent_ended: bool) -> bool:
    """Whether a leaf of `shape` is the module docstring's stated limit: its environment
    hidden, outside the child's group, its parent ended before the run ends."""
    return leaf == "platform" and parent_ended and shape in ("own-session", "orphaned") and \
        _environment_hidden()


# ------------------------------------------------------------------ tools interrupted on a path
_COUNTS = {"same-group": 2, "own-session": 2, "orphaned": 3, "nested": 2}
# (os function, signal) by name, read when a case sends it: os.killpg and SIGHUP are POSIX.
_SIGNALS = {"int-pid": ("kill", "SIGINT"), "int-group": ("killpg", "SIGINT"),
            "term": ("kill", "SIGTERM"), "hup": ("kill", "SIGHUP")}
_TOOL_ARGV = {"changed_tests": ["tools/changed_tests.py", "--run", "-n", "1"],
              "gate": ["tools/gate.py", "--only", "suite"]}


def _checkout(root) -> None:
    """A checkout holding the tools, one test file and a stand-in pytest."""
    os.makedirs(root / "tools")
    for f in os.listdir(_TOOLS):
        if f.endswith(".py"):
            shutil.copy(os.path.join(_TOOLS, f), root / "tools" / f)
    os.makedirs(root / "tests")
    (root / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    proc_shapes.stand_in(str(root), "pytest")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], cwd=root, check=True)


_LEAVES = ["python", "platform"]


@posix_only
@pytest.mark.parametrize("leaf", _LEAVES)
@pytest.mark.parametrize("shape", sorted(_COUNTS))
@pytest.mark.parametrize("sig", sorted(_SIGNALS))
@pytest.mark.parametrize("tool", sorted(_TOOL_ARGV))
def test_an_interrupted_tool_leaves_no_descendant(tmp_path, shapes, tool, sig, shape, leaf):
    _checkout(tmp_path)
    env = dict(os.environ, PROC_SHAPE=shape, PROC_SLEEP="20", PROC_LEAF=leaf)
    started = subprocess.Popen([sys.executable, *_TOOL_ARGV[tool]], cwd=tmp_path, env=env,
                               start_new_session=True, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        _wait_pids(shapes, _COUNTS[shape])
        send, number = _SIGNALS[sig]
        sent = time.monotonic()
        getattr(os, send)(started.pid, getattr(signal, number))
        started.wait(timeout=15)
        took = time.monotonic() - sent
    finally:
        if started.poll() is None:
            started.kill()
            started.wait()
    left = _gone(shapes["PROC_MARK"])
    assert (left != []) == _the_limit(shape, leaf, shape == "orphaned"), left
    assert took < proctree._GRACE + 3


@posix_only
@_INHERITED
def test_changed_tests_forwards_the_interrupt_to_pytest(tmp_path, shapes):
    _checkout(tmp_path)
    started = subprocess.Popen([sys.executable, *_TOOL_ARGV["changed_tests"]], cwd=tmp_path,
                               env=dict(os.environ, PROC_SHAPE="record-signal"),
                               start_new_session=True, stdout=subprocess.DEVNULL)
    try:
        _wait_pids(shapes, 1)
        time.sleep(0.3)
        os.kill(started.pid, signal.SIGINT)
        started.wait(timeout=15)
    finally:
        if started.poll() is None:
            started.kill()
            started.wait()
    with open(shapes["PROC_SIGNAL"], encoding="utf-8") as f:
        assert f.read().split()[0] == str(int(signal.SIGINT))


# ------------------------------------------------------------------------- proctree directly
_STAND_IN = [sys.executable, proc_shapes.__file__]


def _env(**shape) -> dict[str, str]:
    return dict(os.environ, **shape)


@posix_only
def test_a_process_started_during_the_grace_is_ended(shapes):
    got = proctree.run(_STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="grace-spawn"), timeout=2)
    assert got.timed_out and _gone(shapes["PROC_MARK"]) == []


_DEEP = [f"deep-{g}-{leaf}" for g in ("group", "session") for leaf in ("group", "session")]


@posix_only
@pytest.mark.parametrize("leaf", _LEAVES)
@pytest.mark.parametrize("shape", ["same-group", "own-session", "orphaned", "nested", *_DEEP])
@pytest.mark.parametrize("end", ["normal exit", "timeout"])
def test_a_descendant_is_ended_after_a_normal_exit_or_a_timeout(shapes, end, shape, leaf):
    """Every shape and leaf is ended, a leaf under a living intermediate in any group or
    session included, but for the stated limit: a leaf whose environment is hidden, outside
    the child's group, whose parent has ended before the run ends."""
    timeout = 2 if end == "timeout" else None
    got = proctree.run(_STAND_IN, cwd=_ROOT, timeout=timeout,
                       env=_env(PROC_SHAPE=shape, PROC_LEAF=leaf, PROC_EXIT="0",
                                PROC_SLEEP="20" if timeout else "1", PROC_LEAF_SLEEP="20"))
    assert got.timed_out == bool(timeout)
    left = _gone(shapes["PROC_MARK"])
    limit = _the_limit(shape, leaf, end == "normal exit" or shape == "orphaned")
    assert (left != []) == limit, (left, limit)


def _held(pid: int) -> bool:
    """Whether `pid` is still this process's child, exited or not: not yet reaped."""
    try:
        return psutil.Process(pid).ppid() == os.getpid()
    except psutil.ZombieProcess:
        return True
    except psutil.Error:
        return False


@posix_only
@pytest.mark.parametrize("end", ["normal exit", "failing exit", "timeout", "closed"])
def test_every_signal_to_the_childs_group_is_sent_while_its_pid_is_held(shapes, monkeypatch, end):
    """The child is reaped only after the last signal to its process group, so the group's id
    cannot name another process's group by then."""
    sent: list[tuple[int, bool]] = []
    real = os.killpg

    def killpg(pgid, sig):
        sent.append((sig, _held(pgid)))
        return real(pgid, sig)
    monkeypatch.setattr(proctree.os, "killpg", killpg)
    env = _env(PROC_SHAPE="same-group", PROC_SLEEP="20" if end in ("timeout", "closed") else "0.2",
               PROC_EXIT="1" if end == "failing exit" else "0", PROC_LEAF_SLEEP="20")
    if end == "closed":
        threading.Thread(target=lambda: proctree.run(_STAND_IN, cwd=_ROOT, env=env),
                         daemon=True).start()
        _wait_pids(shapes, 2)
        with proctree.closed(False):
            pass
    else:
        proctree.run(_STAND_IN, cwd=_ROOT, env=env, timeout=1 if end == "timeout" else None)
    assert sent and [s for s, held in sent if not held] == []


@posix_only
def test_a_child_another_threads_ending_reaped_reads_as_exited():
    """Once an ending in another thread has reaped the child, its pid may name another, live
    process (here this one); the run waiting for the child reads the child's own return code
    and not that pid's status."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert proctree._wait(child, psutil.Process(os.getpid()), timeout=1)


@posix_only
def test_a_run_whose_child_leaves_nothing_takes_no_grace():
    """The exited child, held unreaped, is no member left in its group: a run with nothing
    left to end does not wait out the grace."""
    started = time.monotonic()
    proctree.run([sys.executable, "-c", "pass"], cwd=_ROOT)
    assert time.monotonic() - started < proctree._GRACE / 2


@posix_only
def test_a_concurrent_runs_processes_are_untouched(shapes, monkeypatch):
    """One run times out and is ended while another runs on in its thread and keeps its own
    exit status."""
    results = {}

    def other():
        results["other"] = proctree.run(
            [sys.executable, "-c", "import time, sys; time.sleep(4); sys.exit(1)"], cwd=_ROOT)
    thread = threading.Thread(target=other)
    thread.start()
    time.sleep(0.5)
    ended = proctree.run(_STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="own-session"), timeout=1)
    assert thread.is_alive()
    thread.join()
    assert ended.timed_out and results["other"].returncode == 1


@posix_only
@_INHERITED
def test_an_interrupt_while_a_child_starts_kills_it(shapes, monkeypatch):
    real = subprocess.Popen

    def popen_then_interrupt(*a, **kw):
        child = real(*a, **kw)
        os.kill(os.getpid(), signal.SIGINT)
        return child
    monkeypatch.setattr(proctree.subprocess, "Popen", popen_then_interrupt)
    with pytest.raises(KeyboardInterrupt), proctree.interruptible():
        proctree.run(_STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="own-session"))
    assert _gone(shapes["PROC_MARK"]) == []


@posix_only
@_INHERITED
def test_a_second_interrupt_does_not_cut_the_kill_short(shapes):
    def interrupt_twice():
        _wait_pids(shapes, 1)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.3)
        os.kill(os.getpid(), signal.SIGINT)
    threading.Thread(target=interrupt_twice, daemon=True).start()
    with pytest.raises(KeyboardInterrupt), proctree.interruptible():
        proctree.run(_STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="grace-spawn"))
    assert _gone(shapes["PROC_MARK"]) == []


def _nested(levels: int):
    """`levels` interruptible() blocks, one inside the other."""
    import contextlib
    stack = contextlib.ExitStack()
    for _ in range(levels):
        stack.enter_context(proctree.interruptible())
    return stack


_HANDLED = [RuntimeError, OSError, KeyboardInterrupt]


@posix_only
@pytest.mark.parametrize("exc", _HANDLED, ids=[e.__name__ for e in _HANDLED])
@pytest.mark.parametrize("through", [1, 2, 3])
@pytest.mark.parametrize("around", [0, 1, 2])
def test_a_run_starts_after_a_handled_exception_left_interruptible_levels(around, through, exc):
    """An exception that leaves `through` levels and is handled inside `around` others leaves
    the next run, in this thread or another, free to start."""
    trivial = [sys.executable, "-c", "pass"]
    with _nested(around):
        try:
            with _nested(through):
                raise exc("handled below the outer levels")
        except BaseException:   # noqa: BLE001 — the handler under test
            pass
        got: dict[str, object] = {}

        def start(key):
            try:
                got[key] = proctree.run(trivial, cwd=_ROOT).returncode
            except KeyboardInterrupt:
                got[key] = "refused"
        start("this thread")
        worker = threading.Thread(target=start, args=("another thread",))
        worker.start()
        worker.join()
        assert got == {"this thread": 0, "another thread": 0}


@posix_only
def test_closed_refuses_runs_from_every_thread_until_its_block_is_left(shapes):
    """Inside closed() a live run has ended and a new one, from any thread, is refused; after
    it a run starts."""
    trivial = [sys.executable, "-c", "pass"]
    started = threading.Thread(target=lambda: proctree.run(
        _STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="own-session")), daemon=True)
    started.start()
    _wait_pids(shapes, 2)
    refused = []

    def attempt():
        try:
            proctree.run(trivial, cwd=_ROOT)
        except KeyboardInterrupt:
            refused.append(True)
    with proctree.closed(False):
        assert _gone(shapes["PROC_MARK"]) == []
        for target in (attempt, None):
            if target is None:
                attempt()
            else:
                t = threading.Thread(target=target)
                t.start()
                t.join()
    started.join(timeout=10)
    assert refused == [True, True]
    assert proctree.run(trivial, cwd=_ROOT).returncode == 0


@posix_only
def test_a_run_inside_a_run_carries_both_tokens(shapes, monkeypatch):
    monkeypatch.delenv(proctree.TOKEN, raising=False)
    got = proctree.run([sys.executable, "-c", f"import os; print(os.environ[{proctree.TOKEN!r}])"],
                       cwd=_ROOT, env=dict(os.environ, **{proctree.TOKEN: "outer"}), capture=True)
    os.environ[proctree.TOKEN] = "outer"
    try:
        inner = proctree.run([sys.executable, "-c",
                              f"import os; print(os.environ[{proctree.TOKEN!r}])"],
                             cwd=_ROOT, capture=True)
    finally:
        del os.environ[proctree.TOKEN]
    assert len(got.out.split(os.pathsep)) == 1
    assert inner.out.strip().split(os.pathsep)[0] == "outer" and \
        len(inner.out.strip().split(os.pathsep)) == 2


@posix_only
def test_a_descendant_that_clears_its_environment_is_the_stated_limit(shapes):
    """A process with an empty environment in a session of its own, whose parent has ended,
    carries no token and is no descendant, so it is not found: the limit the module docstring
    states."""
    proctree.run(_STAND_IN, cwd=_ROOT, env=_env(PROC_SHAPE="clear-env", PROC_SLEEP="1"))
    leaf = psutil.Process(_pids(shapes)[-1])
    assert leaf.is_running()
    leaf.kill()


# ----------------------------------------------------------------------------- the one rule
_STARTS = {"subprocess": {"run", "Popen", "call", "check_call", "check_output", "getoutput",
                          "getstatusoutput"},
           "os": {"system", "popen", "posix_spawn", "posix_spawnp", "fork", "forkpty"}}


def _starts(path: str) -> list[str]:
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and \
                isinstance(n.func.value, ast.Name):
            owner, name = n.func.value.id, n.func.attr
            if name in _STARTS.get(owner, ()) or owner == "os" and \
                    name.startswith(("spawn", "exec")):
                out.append(f"{owner}.{name}:{n.lineno}")
    return out


def test_every_tool_starts_its_children_through_proctree():
    """No tool but proctree, the implementation, starts a process itself, and every tool's
    entry point runs under proctree.interruptible(), through outcome.tool_main."""
    found = {}
    for dirpath, _dirs, files in os.walk(_TOOLS):
        for f in files:
            if f.endswith(".py") and f != "proctree.py":
                starts = _starts(os.path.join(dirpath, f))
                if starts:
                    found[f] = starts
    assert found == {}
    for f in os.listdir(_TOOLS):
        path = os.path.join(_TOOLS, f)
        if not f.endswith(".py"):
            continue
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        if 'if __name__ == "__main__":' in text:
            main = text[text.index('if __name__ == "__main__":'):]
            assert "outcome.tool_main(" in main or "proctree.interruptible()" in main, f
