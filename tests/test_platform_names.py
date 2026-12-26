"""Every module of tests/ and of tools/ collects on Windows. The authority is the import on
the platform itself: the guest gate, on Windows and Linux, imports every module
(`test_every_module_imports_on_this_system`) and runs every test file. The quick check, on any
system, imports each one as Windows would (`simulated_windows`), within the limits its
docstring declares; the cases below pin the forms it reads.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SIMULATOR = os.path.join(_ROOT, "tests", "simulated_windows.py")


def _modules() -> list[str]:
    found = glob.glob(os.path.join(_ROOT, "tests", "**", "*.py"), recursive=True)
    found += glob.glob(os.path.join(_ROOT, "tools", "**", "*.py"), recursive=True)
    return sorted(found)


def _simulate(files: list[str], here: bool = False) -> dict[str, str | None]:
    """Each file imported as Windows would import it (as this system does, with `here`), in
    one child that reads the list on its standard input: its error, or None."""
    r = subprocess.run([sys.executable, _SIMULATOR, *(["--here"] if here else [])],
                       input="".join(f"{p}\n" for p in files), encoding="utf-8", cwd=_ROOT,
                       capture_output=True, timeout=600)
    assert r.returncode == 0, r.stderr[-4000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_every_module_imports_as_windows_would():
    failed = {os.path.relpath(p, _ROOT): e for p, e in _simulate(_modules()).items() if e}
    assert failed == {}


@pytest.mark.platform
def test_every_module_imports_on_this_system():
    """Every module of tests/ and tools/ imports on the system running the suite: on the
    Windows guest, Windows' own collection, which decides over the simulation."""
    failed = {os.path.relpath(p, _ROOT): e for p, e in _simulate(_modules(), here=True).items()
              if e}
    assert failed == {}


def test_a_list_past_a_command_lines_limit_reaches_the_simulation_whole(tmp_path):
    """The list of files reaches the child whole however long it is: 8 MB, past a command
    line's limit on each platform (Windows' 32,767 characters, macOS's 1 MiB, Linux's at most
    6 MiB), each file imported both ways. A file is named many times, each spelling with its
    own run of `.` folders, so the list is long and the files few."""
    for i in range(20):
        (tmp_path / f"m{i:02d}.py").write_text("X = 1\n", encoding="utf-8")
    files = [os.path.join(str(tmp_path), *["."] * (450 + k), f"m{i:02d}.py")
             for i in range(20) for k in range(400)]
    assert sum(len(f) + 1 for f in files) > 8 * 10 ** 6
    for here in (False, True):
        assert _simulate(files, here=here) == dict.fromkeys(files)


def test_the_simulation_refuses_a_file_on_its_command_line():
    """The files come on standard input only: an argument but `--here` or `--capture` is
    refused with the usage."""
    r = subprocess.run([sys.executable, _SIMULATOR, _SIMULATOR], input="", cwd=_ROOT,
                       capture_output=True, text=True, timeout=60)
    assert (r.returncode, r.stdout) == (2, "") and "usage:" in r.stderr


def test_the_modules_include_each_folder_under_tools():
    """The authority reads every module under tools/, a subfolder's included."""
    found = {os.path.relpath(p, _ROOT).replace(os.sep, "/") for p in _modules()}
    nested = {os.path.relpath(p, _ROOT).replace(os.sep, "/")
              for p in glob.glob(os.path.join(_ROOT, "tools", "*", "**", "*.py"), recursive=True)}
    assert nested and nested <= found


def test_the_names_are_windows():
    """`windows_names.json` was captured on Windows, for each module the simulation covers."""
    sys.path.insert(0, os.path.dirname(_SIMULATOR))
    try:
        import simulated_windows as sw
    finally:
        sys.path.remove(os.path.dirname(_SIMULATOR))
    with open(sw.NAMES_FILE, encoding="utf-8") as f:
        data = json.load(f)
    assert data["platform"] == "win32"
    assert sorted(data["names"]) == sorted(sw.MODULES)
    assert "msvcrt" in data["stdlib"] and "fcntl" not in data["stdlib"]
    assert "getpid" in data["names"]["os"] and "killpg" not in data["names"]["os"]


# Module bodies, each with whether it imports on Windows.
_FAILS, _IMPORTS = False, True
FORMS = {
    "attribute": ("import os\nX = {'a': (os.killpg, 2)}\n", _FAILS),
    "decorator": ("import signal, pytest\n@pytest.mark.parametrize('s', [signal.SIGKILL])\n"
                  "def test(s):\n  pass\n", _FAILS),
    "default": ("import os\ndef f(x=os.getuid()):\n  pass\n", _FAILS),
    "class body": ("import os\nclass C:\n  k = os.setsid\n", _FAILS),
    "import fcntl": ("import fcntl\n", _FAILS),
    "from resource": ("from resource import RLIMIT_FSIZE\n", _FAILS),
    "from os import": ("from os import killpg\n", _FAILS),
    "from signal import": ("from signal import SIGHUP\n", _FAILS),
    "os alias": ("import os as o\nX = o.killpg\n", _FAILS),
    "signal alias": ("import signal as s\nX = s.SIGKILL\n", _FAILS),
    "getattr": ("import os\nX = getattr(os, 'killpg')\n", _FAILS),
    "getattr signal": ("import signal\nX = getattr(signal, 'SIGHUP')\n", _FAILS),
    "if win32": ("import os, sys\nif sys.platform == 'win32':\n  X = os.killpg\n", _FAILS),
    "if win32 import": ("import sys\nif sys.platform == 'win32':\n  import fcntl\n", _FAILS),
    "if Windows": ("import platform\nif platform.system() == 'Windows':\n  import fcntl\n",
                   _FAILS),
    "nt and": ("import os\nX = os.name == 'nt' and os.killpg\n", _FAILS),
    "not nt or": ("import os\nX = os.name != 'nt' or os.killpg\n", _FAILS),
    "posix name first": ("import os\nX = os.geteuid() == 0 or os.name == 'nt'\n", _FAILS),
    "if nt else": ("import os\nX = os.killpg if os.name == 'nt' else None\n", _FAILS),
    "else of posix": ("import os\nif os.name == 'posix':\n  pass\nelse:\n  X = os.killpg\n",
                      _FAILS),
    "unrelated hasattr": ("import sys\nif hasattr(sys, 'frozen') or True:\n  import fcntl\n",
                          _FAILS),
    "wrong handler import": ("try:\n  import fcntl\nexcept AttributeError:\n  pass\n", _FAILS),
    "wrong handler name": ("import os\ntry:\n  X = os.killpg\nexcept ImportError:\n"
                           "  X = None\n", _FAILS),
    # A module-level annotation is evaluated at import before 3.14 and lazily from 3.14.
    "annotation": ("import os\nX: os.killpg = 1\n",
                   _IMPORTS if sys.version_info >= (3, 14) else _FAILS),
    "comprehension": ("import os\nX = [os.killpg for _ in range(1)]\n", _FAILS),
    "os.fdatasync": ("import os\nX = os.fdatasync\n", _FAILS),
    "os.O_SYNC": ("import os\nX = os.O_SYNC\n", _FAILS),
    "os.setpgrp": ("import os\nX = os.setpgrp\n", _FAILS),
    "os.WIFSIGNALED": ("import os\nX = os.WIFSIGNALED\n", _FAILS),
    "select.poll": ("import select\nX = select.poll\n", _FAILS),
    "socket.AF_UNIX": ("import socket\nX = socket.AF_UNIX\n", _FAILS),
    "time.clock_gettime": ("import time\nX = time.clock_gettime\n", _FAILS),
    "import readline": ("import readline\n", _FAILS),
    "import curses": ("import curses\n", _FAILS),
    "through a sibling": ("import form_sibling\n", _FAILS),
    "in a function": ("import os\ndef f():\n  os.killpg(1, 2)\n  import fcntl\n", _IMPORTS),
    "if not win32": ("import sys\nif sys.platform != 'win32':\n  import fcntl\n", _IMPORTS),
    "else of nt": ("import os\nif os.name == 'nt':\n  pass\nelse:\n  X = os.killpg\n",
                   _IMPORTS),
    "ImportError handled": ("try:\n  import fcntl\nexcept ImportError:\n  fcntl = None\n",
                            _IMPORTS),
    "nt or": ("import os\nX = os.name == 'nt' or (hasattr(os, 'geteuid') and "
              "os.geteuid() == 0)\n", _IMPORTS),
    "hasattr else": ("import os\nX = os.geteuid() if hasattr(os, 'geteuid') else 0\n",
                     _IMPORTS),
    "getattr default": ("import os, signal\nX = getattr(signal, 'SIGHUP', 15)\n"
                        "Y = lambda: os.killpg(1, 2)\n", _IMPORTS),
    "guard in a with": ("import sys\nwith open(__file__):\n  if sys.platform != 'win32':\n"
                        "    import fcntl\n", _IMPORTS),
    "deferred annotation": ("from __future__ import annotations\nimport os\nX: os.killpg = 1\n",
                            _IMPORTS),
    "windows-only name": ("import os, subprocess\nF = subprocess.CREATE_NEW_PROCESS_GROUP if "
                          "os.name == 'nt' else 0\nB = os.O_BINARY\n", _IMPORTS),
    "windows-only module": ("import sys\nif sys.platform == 'win32':\n  import msvcrt\n"
                            "  X = msvcrt.LK_NBLCK\n", _IMPORTS),
    "os.path": ("import os.path\nfrom os.path import join\nX = os.path.join('a', join('b'))\n",
                _IMPORTS),
    "module skip": ("import pytest\npytest.skip('POSIX', allow_module_level=True)\n"
                    "import fcntl\n", _IMPORTS),
}


@pytest.fixture(scope="module")
def simulated_forms(tmp_path_factory) -> dict[str, str | None]:
    folder = tmp_path_factory.mktemp("forms")
    (folder / "form_sibling.py").write_text("import os\nX = os.killpg\n")
    files = {}
    for i, (label, (text, _imports)) in enumerate(FORMS.items()):
        path = folder / f"form_{i}.py"
        path.write_text(text)
        files[str(path)] = label
    return {files[p]: e for p, e in _simulate(list(files)).items()}


@pytest.mark.parametrize("label", FORMS)
def test_a_form_imports_as_it_does_on_windows(simulated_forms, label):
    imports = FORMS[label][1]
    assert (simulated_forms[label] is None) is imports, simulated_forms[label]
