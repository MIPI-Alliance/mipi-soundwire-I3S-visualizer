"""An interrupted release tool leaves no descendant running and no child unreaped.

Each case starts one child site of the release tools with a stand-in child (tests/proc_shapes.py,
shape `own-session`: a leaf in a session of its own), signals the tool once the leaf runs, and
asserts that the tool ends within the grace plus a margin, that every recorded process has ended,
and that the tool reaped every child before it exited. The sites: publish_tree's native core
build, its suite on the assembled tree, its leak scan and its name review, each called inside
`proctree.interruptible()` as the tool's entry point runs them; and leak_scan and name_review run
as tools, whose git is a stand-in on PATH. The signals: SIGTERM, SIGHUP and SIGINT to the tool,
and SIGINT to its process group.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import proc_shapes
import psutil
import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TOOLS = os.path.join(_ROOT, "tools")
posix_only = pytest.mark.skipif(os.name == "nt", reason="signals and sessions are POSIX")

_SIGNALS = {"term": (signal.SIGTERM if os.name != "nt" else 15, False),
            "hup": (getattr(signal, "SIGHUP", 1), False),
            "int": (signal.SIGINT, False), "int-group": (signal.SIGINT, True)}
_SITES = ("build_core", "suite", "check_leak_scan", "check_names", "leak_scan", "name_review")
# A terminal's Ctrl+C reaches a tool whose SIGINT is at its default. A launcher that runs this
# file in the background can leave SIGINT ignored, which a child inherits and Python keeps, so on
# POSIX each tool starts through this program: SIGINT back to its default, then exec of the tool.
_DEFAULT_SIGINT = ("import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); "
                   "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])")
# Seconds a tool may take to end after the signal: proctree's grace, then a margin for a loaded
# machine.
_END_WITHIN = 2.0 + 4.0

_DRIVER = textwrap.dedent("""
    import json, os, sys
    sys.path.insert(0, {tools!r})
    import importlib.util, proctree, psutil
    spec = importlib.util.spec_from_file_location("publish_tree", {tools!r} + "/publish_tree.py")
    pt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pt)
    site, dest, work, root, report = sys.argv[1:6]
    calls = {{"build_core": lambda: pt.build_core(dest, work),
             "suite": lambda: pt.run_assembled_suite(dest, dict(os.environ)),
             "check_leak_scan": lambda: pt.check_leak_scan(dest),
             "check_names": lambda: pt.check_names(dest, "HEAD", None)}}
    pt._ROOT = root
    try:
        with proctree.interruptible():
            calls[site]()
    except KeyboardInterrupt:
        pass
    finally:
        zombies = [p.pid for p in psutil.Process().children()
                   if p.status() == psutil.STATUS_ZOMBIE]
        with open(report, "w", encoding="utf-8") as f:
            json.dump(zombies, f)
""")


def _stand_in_script(path: str) -> None:
    """An executable at `path` that runs the stand-in child."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"#!/bin/sh\nexec {sys.executable!r} {proc_shapes.__file__!r} \"$@\"\n")
    os.chmod(path, 0o755)


def _start(site: str, tmp_path, env: dict[str, str]) -> tuple[subprocess.Popen, str]:
    """The tool process for `site`, in a session of its own, and the file it reports its
    unreaped children in (none for a tool run whole)."""
    dest, work, root = tmp_path / "dest", tmp_path / "work", tmp_path / "root"
    for d in (dest / "native", work, root / "tools"):
        d.mkdir(parents=True)
    _stand_in_script(str(dest / "native" / "build_local.sh"))
    proc_shapes.stand_in(str(dest), "pytest")
    for tool in ("leak_scan.py", "name_review.py"):
        with open(root / "tools" / tool, "w", encoding="utf-8") as f:
            f.write(f"import runpy\nrunpy.run_path({proc_shapes.__file__!r}, "
                    f"run_name='__main__')\n")
    report = str(tmp_path / "zombies.json")
    if site in ("leak_scan", "name_review"):
        (tmp_path / "bin").mkdir()
        _stand_in_script(str(tmp_path / "bin" / "git"))
        env = dict(env, PATH=str(tmp_path / "bin") + os.pathsep + env["PATH"])
        argv = [sys.executable, os.path.join(_TOOLS, f"{site}.py"),
                *(["HEAD"] if site == "leak_scan" else [f"--tree={dest}", "--baseline=HEAD"])]
        report = ""
    else:
        driver = tmp_path / "driver.py"
        driver.write_text(_DRIVER.format(tools=_TOOLS), encoding="utf-8")
        argv = [sys.executable, str(driver), site, str(dest), str(work), str(root), report]
    if os.name != "nt":
        argv = [sys.executable, "-c", _DEFAULT_SIGINT, *argv[1:]]
    return subprocess.Popen(argv, cwd=str(tmp_path), env=env, start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), report


def _recorded(pids_file) -> list[int]:
    if not os.path.exists(pids_file):
        return []
    with open(pids_file, encoding="utf-8") as f:
        return [int(p) for p in f.read().split()]


def _running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


@posix_only
@pytest.mark.parametrize("how", sorted(_SIGNALS))
@pytest.mark.parametrize("site", _SITES)
def test_an_interrupted_release_tool_leaves_no_descendant_and_no_zombie(site, how, tmp_path):
    import json
    pids_file = str(tmp_path / "pids")
    env = dict(os.environ, PROC_SHAPE="own-session", PROC_PIDS=pids_file, PROC_SLEEP="60",
               PYTHONPATH=os.path.join(_ROOT, "tests"))
    tool, report = _start(site, tmp_path, env)
    try:
        deadline = time.monotonic() + 60
        while len(_recorded(pids_file)) < 2 and tool.poll() is None and \
                time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(_recorded(pids_file)) >= 2, "the stand-in child never started its leaf"
        signum, group = _SIGNALS[how]
        sent = time.monotonic()
        if group:
            os.killpg(tool.pid, signum)
        else:
            os.kill(tool.pid, signum)
        try:
            tool.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        took = time.monotonic() - sent
        survivors = [p for p in _recorded(pids_file) if _running(p)]
        zombies = []
        if report and os.path.exists(report):
            with open(report, encoding="utf-8") as f:
                zombies = json.load(f)
        assert (survivors, zombies, tool.returncode is not None and took <= _END_WITHIN) == \
            ([], [], True), f"survivors {survivors}, unreaped {zombies}, ended after {took:.1f} s"
    finally:
        for p in _recorded(pids_file):
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        if tool.poll() is None:
            tool.kill()
            tool.wait()
