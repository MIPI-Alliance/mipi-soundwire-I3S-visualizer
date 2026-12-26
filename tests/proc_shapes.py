"""A stand-in child for the process tests: started as `python -m pytest` or `python -m mypy`
through a stand-in package, or directly, it takes the shape $PROC_SHAPE names.

    same-group      a leaf in its own process group
    own-session     a leaf in a session of its own
    orphaned        a leaf in a session of its own whose parent exits at once
    nested          a leaf started through tools/proctree.py, as a tool under a tool starts one
    clear-env       a leaf started with an empty environment
    grace-spawn     on SIGINT or SIGTERM, a new leaf in a session of its own, the signal ignored
    record-signal   the first SIGINT or SIGTERM it gets written to $PROC_SIGNAL, then exit
    deep-G-L        a python intermediate that lives on, in the stand-in's process group
                    (G group) or a session of its own (G session), starting a leaf in the
                    intermediate's group (L group) or a session of its own (L session)

Every process appends its pid to $PROC_PIDS. The stand-in then sleeps $PROC_SLEEP seconds (30
by default) and exits $PROC_EXIT (0); a leaf and an intermediate sleep $PROC_LEAF_SLEEP (else
$PROC_SLEEP), a leaf as
this interpreter or, with
$PROC_LEAF=platform, as /bin/sleep (a platform binary, whose environment macOS hides), keeping
its pid. `stand_in(root, name)` writes the package that makes `python -m <name>` run this file
from `root`.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

_HERE = os.path.abspath(__file__)


def stand_in(root: str, name: str) -> None:
    """A package `name` in `root` whose __main__ runs this file."""
    os.makedirs(os.path.join(root, name), exist_ok=True)
    for f, text in (("__init__.py", ""),
                    ("__main__.py", f"import runpy\nrunpy.run_path({_HERE!r}, run_name='__main__')\n")):
        with open(os.path.join(root, name, f), "w", encoding="utf-8") as out:
            out.write(text)


def _record() -> None:
    with open(os.environ["PROC_PIDS"], "a", encoding="utf-8") as f:
        f.write(f"{os.getpid()}\n")


def _leaf(**kw) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, _HERE, "--leaf"], **kw)


def _sleep(seconds: str | None = None) -> None:
    end = time.monotonic() + float(seconds or os.environ.get("PROC_SLEEP", "30"))
    while time.monotonic() < end:
        time.sleep(0.05)


def main() -> int:
    _record()
    if sys.argv[1:] == ["--leaf"]:
        seconds = os.environ.get("PROC_LEAF_SLEEP", os.environ.get("PROC_SLEEP", "30"))
        if os.environ.get("PROC_LEAF") == "platform":
            os.execv("/bin/sleep", ["sleep", seconds])
        _sleep(seconds)
        return 0
    if sys.argv[1:] == ["--orphan-parent"]:
        _leaf(start_new_session=True)
        return 0
    if sys.argv[1:2] == ["--intermediate"]:
        _leaf(start_new_session=sys.argv[2] == "session")
        _sleep(os.environ.get("PROC_LEAF_SLEEP"))
        return 0
    shape = os.environ.get("PROC_SHAPE", "")
    if shape == "same-group":
        _leaf()
    elif shape == "own-session":
        _leaf(start_new_session=True)
    elif shape == "orphaned":
        subprocess.Popen([sys.executable, _HERE, "--orphan-parent"]).wait()
    elif shape == "clear-env":
        _leaf(env={"PROC_PIDS": os.environ["PROC_PIDS"], "PROC_SLEEP": "30"},
              start_new_session=True)
    elif shape == "nested":
        sys.path.append(os.environ["PROC_TOOLS"])
        import proctree
        with proctree.interruptible():
            proctree.run([sys.executable, _HERE, "--leaf"], cwd=os.getcwd())
    elif shape.startswith("deep-"):
        _deep, intermediate, leaf = shape.split("-")
        subprocess.Popen([sys.executable, _HERE, "--intermediate", leaf],
                         start_new_session=intermediate == "session")
    elif shape == "grace-spawn":
        def spawn(_n, _f):
            _leaf(start_new_session=True)
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, spawn)
    elif shape == "record-signal":
        def note(n, _f):
            with open(os.environ["PROC_SIGNAL"], "a", encoding="utf-8") as f:
                f.write(f"{n}\n")
            os._exit(1)
        for s in (signal.SIGINT, signal.SIGTERM):
            signal.signal(s, note)
    _sleep()
    return int(os.environ.get("PROC_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main())
