#!/usr/bin/env python3
"""The dev loop: the test files a change touches, run in parallel (docs/TESTING.md §1.1).

    python3 tools/changed_tests.py              # list the files for the working tree's changes
    python3 tools/changed_tests.py --run        # and run them, one file per worker
    python3 tools/changed_tests.py --run -n 4   # at most 4 test processes (--workers 4)
    python3 tools/changed_tests.py --base main  # changes since a ref, not since HEAD

A changed file runs every test file that reaches it, along the forms tools/pysource.py reads
(its docstring names those it does not): by importing it (code, a script string, a loader
call, `-m`), including through the package `__init__` files an import runs; by building its path (from constants, through a function that builds paths, defined in the
file or imported, or a name bound to one, a variable part listing its directory); by listing a directory that holds it,
the root included; directly or through other
test files, helpers, tools and package modules (tools/pysource.py reads each source). A test
that imports a package also runs for the package's modules. tests/conftest.py and the files it
imports directly run every test file; what those files import in turn runs the tests that
reach it themselves; a conftest function's paths run the tests that import and call it, and
a fixture's the tests that request it (an autouse fixture's, every test). A source or script that cannot be read, for any reason (a syntax
error, an undecodable byte, no permission, nesting deeper than the reader can walk), is named
and reaches every file, so the tests reaching it run for any change. A change under native/ runs every test
reaching swi3score. A change to tests/conftest.py, pyproject.toml or requirements*.txt runs
everything. A file no test reaches runs nothing and is listed as "not mapped"; the commit gate
runs the whole suite. With --run, a changed file under swi3s_studio/ or native/ that is not
mapped makes the exit status 3 when no test failed.

--run exits 0 when the picked tests pass, 1 when one fails, 2 when pytest could not run (a
usage error, an internal error or an interrupt) and 3 when nothing was compared: pytest
collected no test, or a package or native file is unmapped and no test failed
(tools/outcome.py).

--run leaves out the perf scope (`-m "not perf"`, tests/test_perf.py): a pick of only perf
files runs nothing and exits 3, saying so. `pytest -m perf` runs it.

With --run, `-n N` / `--workers N` (N a whole number of at least 1) runs the files in N test
processes; without it, $SWI3S_TEST_WORKERS when it is a whole number, blanks around it
ignored (0 reads as 1, as in the gate), else one per CPU. An option value that is not a whole number of at least 1 is a
usage error (exit 2).
"""
from __future__ import annotations

import ast
import os
import posixpath
import sys
import tempfile
from collections.abc import Callable
from typing import TypeVar

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import outcome  # noqa: I001 — tools/ is not a package; its modules are loaded from beside this file
import proctree
import pysource
T = TypeVar("T")
_EVERYTHING = ("tests/conftest.py", "pyproject.toml", "requirements.txt", "requirements-dev.txt")


def changed_files(base: str) -> list[str]:
    """Paths changed against `base`, tracked or new and not ignored, relative to the root.
    Raises RuntimeError, carrying git's message, when a git command fails (an unknown `base`)."""
    out = set()
    for args in (["diff", "--name-only", "--no-renames", "-z", base],
                 ["diff", "--name-only", "--no-renames", "--cached", "-z", base],
                 ["ls-files", "--others", "--exclude-standard", "-z"]):
        out.update(_git(args))
    return sorted(out)


def tests_for(paths: list[str]) -> list[str]:
    """The test files `paths` touch (see the module docstring), sorted."""
    return sorted(set().union(*tests_by_path(paths).values()))


def tests_by_path(paths: list[str]) -> dict[str, set[str]]:
    """{path: the test files it touches} for each of `paths`; every source is read and parsed
    once for all of them."""
    return _selection(paths)[0]


def _selection(paths: list[str]) -> tuple[dict[str, set[str]], dict[str, str]]:
    """`tests_by_path(paths)`, and {source: why it could not be read} for each source that
    is not readable as Python (it reaches every file)."""
    graph = _Graph(sorted(set(_files()) | set(paths)))
    return {p: graph.selected(p) for p in paths}, graph.unread


def _files() -> list[str]:
    """The checkout's files, tracked or new and not ignored, relative to the root."""
    names = _git(["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    return sorted({f for f in names if os.path.isfile(os.path.join(_ROOT, f))})


def _git(args: list[str]) -> list[str]:
    """The names git lists for `args` (with -z) in the checkout; RuntimeError carrying its
    message on failure."""
    got = proctree.run(["git", *args], cwd=_ROOT, capture=True)
    if got.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {got.err.strip()}")
    return got.names()


_NATIVE = "native/"
_CONFTEST = "tests/conftest.py"
_SOURCE_DIRS = ("tests/", "tools/", "swi3s_studio/")


def _node(path: str) -> str:
    """The graph node of `path`: every path under native/ is the one node native/."""
    return _NATIVE if path.startswith(_NATIVE) else path


def _is_fixture(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, bool]:
    """(is a pytest fixture, is autouse) from `fn`'s decorators."""
    for d in fn.decorator_list:
        call = d if isinstance(d, ast.Call) else None
        target = call.func if call else d
        if (isinstance(target, ast.Attribute) and target.attr == "fixture") or \
                (isinstance(target, ast.Name) and target.id == "fixture"):
            return True, bool(call) and any(
                k.arg == "autouse" and isinstance(k.value, ast.Constant) and k.value.value
                for k in call.keywords)
    return False, False


class _Graph:
    """Repository files and the references between them (tools/pysource.py), with each test
    file's closure: conftest is a one-step source, a package-member edge is terminal."""

    def __init__(self, files: list[str]):
        """`files`: the checkout's files and the changed paths, a deleted one included."""
        self.files = files
        self.suffixes: dict[str, set[str]] = {}
        for f in files:
            parts = f.split("/")
            for i in range(len(parts)):
                self.suffixes.setdefault("/".join(parts[i:]), set()).add(f)
        sources = [f for f in files if f.endswith(".py") and f.startswith(_SOURCE_DIRS)
                   and os.path.isfile(os.path.join(_ROOT, f))]
        self.tests = [f for f in sources if f.startswith("tests/test_") and f.count("/") == 1]
        self.modules: dict[str, set[str]] = {}
        for f in (f for f in files if f.endswith(".py") and f.startswith(_SOURCE_DIRS)):
            if f.startswith("swi3s_studio/"):
                mod = f[:-3].replace("/", ".")
                self.modules.setdefault(mod.removesuffix(".__init__"), set()).add(f)
            elif f.count("/") == 1:
                stem = f[f.index("/") + 1:-3]
                self.modules.setdefault(stem, set()).add(f)
                if f.startswith("tests/"):
                    self.modules.setdefault("tests." + stem, set()).add(f)
        self.unread: dict[str, str] = {}
        texts = self._each({f: "" for f in sources}, lambda f, _t: self._source(f))
        known: dict[str, dict[str, object]] = {}
        for _step in range(2):          # a module's own names, then those it imports too
            names = self._each(texts, lambda f, t: pysource.namespace(t, f, known))
            known = {m: names[f] for m, fs in self.modules.items() for f in fs if f in names}
        self.namespaces = known         # {module: the names it binds}, as references reads them
        refs = self._each(texts, lambda f, t: pysource.references(t, path=f, namespaces=known))
        self.edges: dict[str, set[str]] = {}
        self.terminal: dict[str, set[str]] = {}
        for f, r in refs.items():
            self.edges[f] = self._targets(r) - {f}
            if f.startswith("tests/"):
                self.terminal[f] = {m for name in r.modules for m in self._members(name)}
        scripts = {f: "" for f in files if f.startswith(("tests/", "tools/")) and
                   f.endswith((".sh", ".ps1")) and os.path.isfile(os.path.join(_ROOT, f))}
        self.edges.update(self._each(scripts, lambda f, _t: self._named_in_text(f)))
        self.everyone: set[str] = {_CONFTEST}
        if _CONFTEST in refs:
            self._each({_CONFTEST: texts[_CONFTEST]}, lambda f, t: self._add_conftest(
                t, refs, names.get(_CONFTEST, {})))
        everything = {_node(f) for f in files}
        for f in self.unread:
            self.edges[f] = everything - {f}
        if _CONFTEST in self.unread:
            self.everyone |= everything
        self.reach = {t: self._closure(t) for t in self.tests}

    def _each(self, texts: dict[str, str], step: Callable[[str, str], T]) -> dict[str, T]:
        """{f: step(f, text)} for each of `texts` (path: text) not yet unread; one whose step
        raises anything is unread, its reason recorded."""
        out = {}
        for f, text in texts.items():
            if f in self.unread:
                continue
            try:
                out[f] = step(f, text)
            except Exception as e:      # noqa: BLE001 — any failure to read a source names it
                self.unread[f] = f"{f}: {type(e).__name__}: {e}"
        return out

    @staticmethod
    def _source(f: str) -> str:
        """The text of source `f`, parsed once to show it is Python."""
        text = pysource.read(os.path.join(_ROOT, f))
        pysource.parse(text, f)
        return text

    def _targets(self, r: pysource.Refs) -> set[str]:
        out = {m for name in r.modules for m in self._module_files(name)}
        for p in r.paths:
            if pysource.anchored(p):
                rel = p[len(pysource.ANCHOR) + 1:]
                out |= {_node(rel)} if rel in self.suffixes.get(rel, ()) else set()
            else:
                out |= {_node(f) for f in self.suffixes.get(p.strip("/"), ())}
        for d, pattern in r.listings:
            out |= {_node(f) for f in self._listed(d, pattern)}
        return out

    def _module_files(self, name: str) -> set[str]:
        """The files an import of `name` runs: its module and each enclosing package's
        __init__.py; swi3score is native/."""
        if name.split(".")[0] == "swi3score":
            return {_NATIVE}
        parts = name.split(".")
        return {f for i in range(1, len(parts) + 1)
                for f in self.modules.get(".".join(parts[:i]), ())}

    def _members(self, name: str) -> set[str]:
        """Every module of package `name` when it is a swi3s_studio sub-package."""
        if not name.startswith("swi3s_studio.") or \
                not any(f.endswith("__init__.py") for f in self.modules.get(name, ())):
            return set()
        return {f for m, fs in self.modules.items() if m.startswith(name + ".") for f in fs}

    def _listed(self, directory: str, pattern: str) -> set[str]:
        """The files `pattern` matches below `directory`: the one at that path from the root
        when it is anchored, else any directory ending in it (an unknown root lists none)."""
        match = pysource.glob_regex(pattern).fullmatch
        if pysource.anchored(directory):
            below = directory[len(pysource.ANCHOR):].strip("/")
            return {f for f in self.files
                    if (not below or f.startswith(below + "/")) and
                    match(f[len(below) + 1 if below else 0:])}
        directory = directory.strip("/")
        if not directory:
            return set()
        out = set()
        for f in self.files:
            at = ("/" + f).find("/" + directory + "/")
            while at >= 0:
                if match(f[at + len(directory) + 1:]):
                    out.add(f)
                    break
                at = ("/" + f).find("/" + directory + "/", at + 1)
        return out

    def _named_in_text(self, script: str) -> set[str]:
        """The files a shell script names by repository path or file name."""
        with open(os.path.join(_ROOT, script), encoding="utf-8", errors="replace") as f:
            text = f.read()
        return {_node(f) for f in self.files if f != script and (
            f in text or len(posixpath.basename(f)) > 4 and posixpath.basename(f) in text
            and not f.startswith("docs/"))}

    def _add_conftest(self, text: str, refs: dict[str, pysource.Refs],
                      names: dict[str, object]) -> None:
        """conftest's imports as one-step edges of every test file; each conftest function's
        paths as edges of the sources calling it by import, and each fixture's of the sources
        requesting it by name."""
        everyone = {m for name in refs[_CONFTEST].modules for m in self._module_files(name)}
        own: dict[str, set[str]] = {}
        fixtures: dict[str, set[str]] = {}
        for fn in pysource.parse(text, _CONFTEST).body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            r = pysource.references(ast.unparse(fn), path=_CONFTEST, names=names)
            paths = self._targets(pysource.Refs(paths=r.paths, listings=r.listings))
            fixture, autouse = _is_fixture(fn)
            if fixture:
                fixtures[fn.name] = paths
            for m in (m for m, fs in self.modules.items() if _CONFTEST in fs and not fixture):
                own[f"{m}.{fn.name}"] = paths
            if autouse:
                everyone |= paths
        self.everyone |= everyone
        for f, r in refs.items():
            if f != _CONFTEST:
                self.edges[f] |= {p for c in r.calls & own.keys() for p in own[c]}
                self.edges[f] |= {p for c in r.params & fixtures.keys() for p in fixtures[c]}

    def _closure(self, test: str) -> set[str]:
        seen, todo = {test}, [test]
        while todo:
            for n in self.edges.get(todo.pop(), ()):
                if n not in seen:
                    seen.add(n)
                    if n != _CONFTEST:
                        todo.append(n)
        for n in list(seen):
            seen |= self.terminal.get(n, set())
        return seen | self.everyone

    def selected(self, path: str) -> set[str]:
        """The test files whose closure holds `path` (all of them for `_EVERYTHING`)."""
        if path in _EVERYTHING:
            return set(self.tests)
        node = _node(path)
        return {t for t in self.tests if node in self.reach[t]}


_WORKERS_ENV = "SWI3S_TEST_WORKERS"


def _worker_count(text: str) -> str | None:
    """`text` as a worker count, a whole number of at least 1 in ASCII digits, else None."""
    t = text.strip()
    return str(int(t)) if t.isascii() and t.isdigit() and int(t) >= 1 else None


def _parse(argv: list[str], environ=os.environ) -> tuple[str, bool, str] | None:
    """(base ref, run, pytest worker count) from the command line, or None for a bad one. The
    count is `-n N`'s, else $SWI3S_TEST_WORKERS's, else "auto"."""
    base, run, args = "HEAD", False, list(argv)
    env = environ.get(_WORKERS_ENV, "").strip()
    workers: str | None = str(max(1, int(env))) if env.isascii() and env.isdigit() else "auto"
    while args:
        arg = args.pop(0)
        if arg == "--run":
            run = True
        elif arg == "--base" and args and not args[0].startswith("-"):
            base = args.pop(0)
        elif arg in ("-n", "--workers") and args:
            workers = _worker_count(args.pop(0))
        elif arg.startswith("--workers="):
            workers = _worker_count(arg.partition("=")[2])
        else:
            return None
    return None if workers is None else (base, run, workers)


def main(argv: list[str]) -> int:
    parsed = _parse(argv)
    if parsed is None:
        print("usage: changed_tests.py [--base REF] [--run [-n N | --workers N]]"
              f" (N a whole number of at least 1; default ${_WORKERS_ENV}, else one per CPU)", file=sys.stderr)
        return 2
    base, run, workers = parsed
    try:
        paths = changed_files(base)
    except RuntimeError as e:
        print(f"changed_tests: {e}", file=sys.stderr)
        return 2
    by_path, unread = _selection(paths)
    picked = sorted(set().union(*by_path.values()))
    for f, why in sorted(unread.items()):
        print(f"not read, so it reaches every file: {why}")
    print(f"{len(paths)} changed path(s) since {base}; {len(picked)} test file(s):")
    for t in picked:
        print(f"  {t}")
    unmapped = [p for p in paths if not by_path[p]]
    if unmapped:
        print(f"not mapped (no test file selected): {', '.join(unmapped)}")
    if not run:
        return 0
    results = {"tests": outcome.Result(outcome.Outcome.PASS)}
    if picked:
        # The environment the gate and CI run the suite in.
        env = dict(os.environ, PYTHONPATH=".", QT_QPA_PLATFORM="offscreen",
                   PYQTGRAPH_QT_LIB="PySide6", PYTHONUTF8="1")
        with proctree.arg_file(picked) as listed, \
                tempfile.TemporaryDirectory(prefix="swi3s-changed-") as work:
            report = os.path.join(work, "report.xml")
            results["tests"] = outcome.from_exit(proctree.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-m",
                 "not perf", "-n", workers, "--dist", "loadfile", "--junitxml", report,
                 f"@{listed}"], cwd=_ROOT, env=env),
                tool="pytest", child=outcome.Child.PYTEST, report=report)
        if results["tests"].outcome is outcome.Outcome.NO_RESULT:
            print("the picked file(s) hold no test outside the perf scope: nothing ran "
                  "(`pytest -m perf` runs tests/test_perf.py)")
        elif results["tests"].outcome is outcome.Outcome.ERROR:
            print(f"changed_tests: {'; '.join(results['tests'].notes)}", file=sys.stderr)
    untested = [p for p in unmapped if p.startswith(("swi3s_studio/", "native/"))]
    if untested:
        print(f"no test file covers {', '.join(untested)}: run the gate (tests/gate.sh)")
        results["unmapped"] = outcome.Result(outcome.Outcome.NO_RESULT, untested)
    return outcome.verdict(results, error_status=2)


if __name__ == "__main__":
    outcome.tool_main(main)
