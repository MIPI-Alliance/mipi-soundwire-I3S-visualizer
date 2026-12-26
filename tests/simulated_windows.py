"""Import modules of tests/ and tools/ as Windows would, on any system: a quick check, ahead
of the authority, which is the guest gate importing every module on Windows itself
(`test_platform_names.test_every_module_imports_on_this_system`).

`python tests/simulated_windows.py [--here] < list` imports each file `list` names, one path per
line in UTF-8 on standard input, so the list has no length limit (tests/x.py as `x`, tools/y.py
as `y`), in this one process and prints a JSON object mapping each file to the error its import
raised, or null. A pytest skip at module level counts as collected. With `--here`, the files
are imported as this system imports them, with no simulation.

What the simulation does, in the modules of tests/ and tools/ (every module of either that
another imports is loaded the same way):
- `sys`, `os`, `signal`, `time`, `select`, `socket`, `errno`, `subprocess` and `mmap`, imported
  by the module itself, have the names Windows' have (`windows_names.json`): a name only this
  system has is absent, and a name only Windows has is a stand-in object. The forms pinned by
  `test_platform_names.FORMS` are read as Windows reads them.
- `sys.platform` is "win32", `os.name` is "nt" and `platform.system()` is "Windows".
- A top-level standard-library module Windows cannot import raises ModuleNotFoundError; one
  only Windows has is a stand-in module.

Its declared limits. Forms it does not see, which import here and fail on Windows: a module
imported by `importlib.import_module` or reached through `sys.modules` or another module
(`shutil.os.killpg`); a member of `signal.Signals` (`Signals.SIGHUP`, `Signals['SIGKILL']`)
or of `signal.valid_signals()`; `multiprocessing.get_context('fork')`; `pathlib.PosixPath()`;
a POSIX-only submodule (`asyncio.unix_events`) or private module (`_posixsubprocess`). Guards
it misreads, which fail here and import on Windows: a Windows-only name of a module outside
the list above behind a correct guard (`ctypes.windll`,
`asyncio.WindowsSelectorEventLoopPolicy`, `import asyncio.windows_events`), and a platform
test it does not set (`platform.uname()`, `platform.platform()`, `sysconfig.get_platform()`,
`importlib.util.find_spec`, `os.sep`). Not simulated at all: the values of the names both
systems have (`os.sep`, `os.path` stay this system's), the package and the third-party
modules (they import as they do here), and names read inside a function that is not called
on import. `windows_names.json` is Windows' Python 3.11's; `python tests/simulated_windows.py
--capture`, run on Windows, writes it again.
"""
from __future__ import annotations

import builtins
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import traceback
import types
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(_HERE)
NAMES_FILE = os.path.join(_HERE, "windows_names.json")
# The modules whose names are Windows'.
MODULES = ("sys", "os", "signal", "time", "select", "socket", "errno", "subprocess", "mmap")
# Importing these has an effect beyond the import; --capture does not try them.
_NOT_TRIED = frozenset({"antigravity", "this"})


def capture() -> dict:
    """This system's names: each of MODULES' names, and the standard-library modules (no
    leading underscore) that import."""
    names = {m: sorted(n for n in dir(importlib.import_module(m)) if not n.startswith("__"))
             for m in MODULES}
    importable = []
    for m in sorted(sys.stdlib_module_names):
        if m.startswith("_") or m in _NOT_TRIED:
            continue
        r = subprocess.run([sys.executable, "-c", f"import {m}"], capture_output=True)
        if r.returncode == 0:
            importable.append(m)
    return {"python": "%d.%d" % sys.version_info[:2], "platform": sys.platform,
            "names": names, "stdlib": importable}


def _module(real: types.ModuleType, names: list[str], **values) -> types.ModuleType:
    """`real` as Windows has it: `names`, each this system's value where it has one."""
    m = types.ModuleType(real.__name__, real.__doc__)
    for n in names:
        setattr(m, n, getattr(real, n) if hasattr(real, n) else mock.MagicMock(name=n))
    for n, v in values.items():
        setattr(m, n, v)
    return m


class Windows:
    """The names a simulated module imports: `importer` is its `__import__`."""

    def __init__(self, data: dict) -> None:
        self.stdlib = frozenset(data["stdlib"])
        self.either_stdlib = self.stdlib | sys.stdlib_module_names
        real_platform = importlib.import_module("platform")
        platform = types.ModuleType("platform", real_platform.__doc__)
        platform.__dict__.update({k: v for k, v in vars(real_platform).items()
                                  if not k.startswith("__")})
        platform.system = lambda: "Windows"
        self.modules = {"platform": platform}
        for name in MODULES:
            values = {"sys": {"platform": "win32"}, "os": {"name": "nt"}}.get(name, {})
            self.modules[name] = _module(importlib.import_module(name), data["names"][name],
                                         **values)

    def _top(self, name: str) -> types.ModuleType:
        """Module `name` (a top-level name of the standard library) as Windows imports it."""
        if name in self.modules:
            return self.modules[name]
        if name not in self.stdlib:
            raise ModuleNotFoundError(f"No module named {name!r} (Windows)", name=name)
        try:
            return importlib.import_module(name)
        except ImportError:
            stand_in = mock.MagicMock(name=name)
            self.modules[name] = stand_in
            return stand_in

    def importer(self, name, globals=None, locals=None, fromlist=(), level=0):
        top = name.split(".")[0]
        if level or top.startswith("_") or top not in self.either_stdlib:
            return builtins.__import__(name, globals, locals, fromlist, level)
        module = self._top(top)
        if module is not self.modules.get(top):
            return builtins.__import__(name, globals, locals, fromlist, level)
        if fromlist and name != top and not isinstance(module, mock.MagicMock):
            return builtins.__import__(name, globals, locals, fromlist, level)
        return module


class _Loader(importlib.abc.Loader):
    """Runs a module's code with the simulated `__import__`."""

    def __init__(self, inner: importlib.machinery.SourceFileLoader, windows: Windows) -> None:
        self.inner, self.windows = inner, windows

    def create_module(self, spec):
        return None

    def exec_module(self, module) -> None:
        bi = dict(vars(builtins))
        bi["__import__"] = self.windows.importer
        module.__dict__["__builtins__"] = bi
        code = self.inner.get_code(module.__name__)
        exec(code, module.__dict__)


class _Finder(importlib.abc.MetaPathFinder):
    """Loads every module whose file is in one of `folders` with `_Loader`."""

    def __init__(self, folders: list[str], windows: Windows) -> None:
        self.folders = [os.path.normcase(os.path.abspath(f)) + os.sep for f in folders]
        self.windows = windows

    def find_spec(self, fullname, path, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not spec.origin or not spec.origin.endswith(".py"):
            return None
        origin = os.path.normcase(os.path.abspath(spec.origin))
        if not any(origin.startswith(f) for f in self.folders):
            return None
        assert isinstance(spec.loader, importlib.machinery.SourceFileLoader)
        spec.loader = _Loader(spec.loader, self.windows)
        return spec


def install(folders: list[str], data: dict | None = None) -> None:
    """From now on, modules in `folders` import as Windows would."""
    if data is None:
        with open(NAMES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    for folder in folders:
        if folder not in sys.path:
            sys.path.insert(0, folder)
    sys.meta_path.insert(0, _Finder(folders, Windows(data)))


def import_each(files: list[str]) -> dict[str, str | None]:
    """Each file imported as its folder's top-level module: the error it raised, or None."""
    from _pytest.outcomes import Skipped
    results: dict[str, str | None] = {}
    for path in files:
        name = os.path.splitext(os.path.basename(path))[0]
        try:
            importlib.import_module(name)
            results[path] = None
        except Skipped:
            results[path] = None
        except BaseException as e:  # noqa: BLE001 - every failure to collect is reported
            frame = traceback.extract_tb(e.__traceback__)[-1]
            results[path] = (f"{type(e).__name__}: {e} "
                             f"({os.path.basename(frame.filename)}:{frame.lineno})")
    return results


def main(argv: list[str]) -> int:
    if argv == ["--capture"]:
        with open(NAMES_FILE, "w", encoding="utf-8", newline="\n") as f:
            json.dump(capture(), f, indent=1, sort_keys=True)
            f.write("\n")
        return 0
    if argv not in ([], ["--here"]):
        print("usage: simulated_windows.py [--here] < list | --capture", file=sys.stderr)
        return 2
    files = [p for p in sys.stdin.buffer.read().decode("utf-8").splitlines() if p]
    folders = sorted({os.path.dirname(os.path.abspath(p)) for p in files})
    if argv:
        sys.path[:0] = [f for f in folders if f not in sys.path]
    else:
        install(folders)
    sys.path.insert(0, ROOT)
    print(json.dumps(import_each(files)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
