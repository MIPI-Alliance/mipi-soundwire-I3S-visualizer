#!/usr/bin/env python3
"""Every `except` handler and every `raise` in a function the change touches is executed by
some test (docs/DEVELOPMENT.md, "Test the family, not the case").

    python3 tools/exception_paths.py              # the change since the previous release
    python3 tools/exception_paths.py --base REF   # the change since REF
    python3 tools/exception_paths.py -n 4         # at most 4 test processes

Inputs. The change is `git diff` of the working tree (staged and unstaged) against the base,
plus the untracked files git does not ignore, in the Python files under swi3s_studio/ and
tools/. The base is the previous release tag unless --base names one: the newest `vX.Y.Z`
tag (no pre-release suffix) reachable from HEAD and not on HEAD itself.

Scope. A function is its definition, not its dotted name: a property's getter and setter are
two. A function's span is its def through its last line, its decorators included. A line
the change adds or edits touches the innermost function whose span holds it. A line it
deletes is placed in the base's own source: it touches the innermost function whose span held
it there and whose `def` line the change keeps, the function on that line now, so a deleted
decorator or trailing block touches its function and a deleted nested def the function
around it. The targets are the
`except` handlers and `raise` statements whose innermost function is touched: a handler or
raise of a nested function belongs to that function, not to the one around it. A deleted
function has no targets. The diff is read by its hunk counts, with the prefixes and options
this tool gives git (no external diff, no textconv), so no user configuration of git changes
it. A file the diff names on its new side that is not in the checkout is an error.

Oracle. The test files tools/changed_tests.py selects for the files holding targets run once
under coverage (its `patch = subprocess` measuring the Python processes they start),
measuring only those files. A handler is probed at the first statement of its body that
coverage counts as a statement, one with code (`global` and `nonlocal` have none) that it does
not exclude (a lone `...`, `# pragma: no cover`); a `raise` at its line. A target whose probe
line coverage does not report executed is a finding. A target with no such line is excluded:
it is reported and is no finding. A line cannot tell a statement that shares it with the code before it
(`except E: pass`, `if c: raise E`, `x(); raise E`) from that code, so such a target coverage
sees is a finding whatever coverage says: put it on its own line (`shares_its_line`;
tests/test_exception_paths.py refuses the form in the package and tools/).

Outcome (tools/outcome.py): PASS when coverage sees a target and every one it sees is
executed; FAIL naming each unexecuted target (with no test file selected, every target
coverage sees is one); NO RESULT when the scope is empty (no change since the base, no
handler or raise in the functions it touches, or every target excluded), when there is no
previous release tag and no --base, when coverage cannot run (it
is not installed, pytest could not run or collected nothing, or no coverage data was
written), or when it is started inside the test run of another check of this kind (`NESTED`
set); exit 2 for a bad command line, a --base git cannot resolve, or a diff it cannot
read. A test that fails under coverage is noted and its coverage counts; the suite check
reports the failure.

Out of scope: module-level code; tests/; C++ (the gate's native coverage); code run only on a
thread Python did not start (a QThread), or in a process that is not Python; a test that
reaches a target but that changed_tests does not select.
"""
from __future__ import annotations

import ast
import codecs
import importlib.util
import os
import re
import sys
import tempfile
from dataclasses import dataclass

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import changed_tests  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file
import outcome  # noqa: E402
import proctree  # noqa: E402
import pydefs  # noqa: E402

_ROOT = changed_tests._ROOT
_SCOPE = ("swi3s_studio/", "tools/")
# Set in the environment of the tests this check runs; a check started with it set has no
# result, so a test that reaches the real check does not run the suite again inside it.
NESTED = "SWI3S_EXCEPTION_PATHS_RUN"
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# git diff with every option that user configuration could otherwise set for it.
DIFF = ["-c", "core.quotePath=false", "diff", "-U0", "--no-renames", "--no-color",
        "--no-ext-diff", "--no-textconv", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/"]


@dataclass(frozen=True)
class Target:
    """An `except` handler or `raise` statement: where it is, its function, what it is, the
    lines it may be probed at in order (each statement of a handler's body, a raise's own),
    and those of them whose statement holds code before it on its line (`shares_its_line`),
    which no line coverage can judge."""
    path: str
    line: int
    func: str
    what: str
    probes: tuple[int, ...]
    shared: frozenset[int] = frozenset()

    def probe(self, seen: dict[str, set[int]]) -> int | None:
        """The line it is probed at: the first of `probes` among its file's statements in
        `seen` ({path: the lines coverage counts as statements}); None when there is none."""
        statements = seen.get(self.path, set())
        return next((line for line in self.probes if line in statements), None)


_LINE_END = re.compile(r"\r\n|\r|\n")


def source_lines(source: str) -> list[str]:
    """The lines of `source` as Python's tokenizer numbers them: split at LF, CRLF and CR
    only, not at the other characters str.splitlines ends a line at."""
    return _LINE_END.split(source)


def shares_its_line(stmt: ast.stmt, lines: list[str]) -> bool:
    """Whether code comes before `stmt` on its first line (`lines`, `source_lines` of the
    source)."""
    return bool(lines[stmt.lineno - 1][:stmt.col_offset].strip())


@dataclass
class Change:
    """A file's change: the new-side `lines` it adds or edits, the base-side `deleted` lines
    it removes, and whether the file is `new` (every function touched)."""
    lines: set[int]
    deleted: set[int]
    new: bool = False


def _path(header: str, prefix: str) -> str | None:
    """The path a `---`/`+++` header names under `prefix`, None for /dev/null. git ends a
    name holding a space with a TAB and C-quotes one holding a special character."""
    name = header[4:].removesuffix("\t")
    if name.startswith('"'):                 # git's C-style quoting of a special character
        name = codecs.escape_decode(name[1:-1].encode("utf-8"))[0].decode("utf-8")
    if name == "/dev/null":
        return None
    if not name.startswith(prefix):
        raise RuntimeError(f"a diff header without the {prefix!r} prefix: {header!r}")
    return name[len(prefix):]


def parse_diff(text: str) -> dict[str, Change]:
    """{path: Change} for each file a `git diff -U0 --src-prefix=a/ --dst-prefix=b/` text
    names on its new side. A hunk's lines are read by its counts, so a content line that
    starts like a header is content."""
    out: dict[str, Change] = {}
    cur: Change | None = None
    old_left = new_left = 0
    old_at = new_at = 0
    for raw in text.split("\n"):
        if old_left or new_left:
            tag = raw[:1]
            if tag in ("-", " "):
                if cur is not None and tag == "-":
                    cur.deleted.add(old_at)
                old_at, old_left = old_at + 1, old_left - 1
            if tag in ("+", " "):
                if cur is not None and tag == "+":
                    cur.lines.add(new_at)
                new_at, new_left = new_at + 1, new_left - 1
            if tag not in ("-", "+", " ", "\\"):
                raise RuntimeError(f"a hunk line git does not write: {raw!r}")
            continue
        if raw.startswith("+++ "):
            name = _path(raw, "b/")
            cur = None if name is None else out.setdefault(name, Change(set(), set()))
        elif raw.startswith("@@"):
            m = _HUNK.match(raw)
            if m is None:
                raise RuntimeError(f"a hunk header git does not write: {raw!r}")
            old_at, old_left = int(m.group(1)), int(m.group(2) or 1)
            new_at, new_left = int(m.group(3)), int(m.group(4) or 1)
    return out


def _functions(tree: ast.AST) -> list[ast.AST]:
    """Every def in `tree`, outer before inner."""
    return [d.node for d in pydefs.defs(tree) if d.is_function]


def _span(fn) -> tuple[int, int]:
    return min([fn.lineno] + [d.lineno for d in fn.decorator_list]), fn.end_lineno


def _holding(funcs, line: int) -> list:
    """The functions of `funcs` whose span holds `line`, innermost last."""
    out = []
    for fn in funcs:
        lo, hi = _span(fn)
        if lo <= line <= hi:
            out.append(fn)
    return out


def _kept(base: str, source: str, change: Change) -> dict[int, int]:
    """{line of `base`: its line in `source`} for each line `change` keeps: in order, the lines
    it neither deletes from `base` nor adds to `source`."""
    out = {}
    old = new = 1
    old_end, new_end = len(source_lines(base)), len(source_lines(source))
    while old <= old_end and new <= new_end:
        if old in change.deleted:
            old += 1
        elif new in change.lines:
            new += 1
        else:
            out[old] = new
            old, new = old + 1, new + 1
    return out


def targets(path: str, source: str, change: Change, base: str = "") -> list[Target]:
    """The handlers and raises of the functions `change` touches in `source`, the file's
    text now; `base` is its text at the base, where its deleted lines are placed."""
    tree = ast.parse(source)
    funcs = _functions(tree)
    held = {id(fn) for fn in funcs} if change.new else set()
    for line in change.lines:
        held.update(id(fn) for fn in _holding(funcs, line)[-1:])
    if change.deleted:
        before = _functions(ast.parse(base))
        kept = _kept(base, source, change)
        at = {fn.lineno: fn for fn in funcs}
        for line in change.deleted:
            now = [at[kept[fn.lineno]] for fn in _holding(before, line)
                   if kept.get(fn.lineno) in at]
            held.update(id(fn) for fn in now[-1:])
    owner = pydefs.owner_defs(tree)
    text = source_lines(source)
    out = []
    for n in ast.walk(tree):
        d = owner[id(n)]
        if d is None or id(d.node) not in held:
            continue
        if isinstance(n, ast.ExceptHandler):
            what = "except" if n.type is None else \
                "except " + " ".join((ast.get_source_segment(source, n.type) or "").split())
            first: dict[int, ast.stmt] = {}
            for stmt in n.body:
                first.setdefault(stmt.lineno, stmt)
            out.append(Target(path, n.lineno, d.qual, what, tuple(first),
                              frozenset(k for k, v in first.items() if shares_its_line(v, text))))
        elif isinstance(n, ast.Raise):
            out.append(Target(path, n.lineno, d.qual, "raise", (n.lineno,),
                              frozenset({n.lineno} if shares_its_line(n, text) else ())))
    return sorted(out, key=lambda t: (t.path, t.line))


def excluded(found: list[Target], seen: dict[str, set[int]]) -> list[Target]:
    """The targets coverage cannot see: those with no probe line in `seen` ({path: the lines
    coverage counts as statements})."""
    return [t for t in found if t.probe(seen) is None]


def unexecuted(found: list[Target], executed: dict[str, set[int]],
               seen: dict[str, set[int]]) -> list[Target]:
    """The targets coverage sees whose probe line shares its line with code before it, or is
    not among their file's `executed` lines."""
    out = []
    for t in found:
        line = t.probe(seen)
        if line is not None and (line in t.shared or line not in executed.get(t.path, set())):
            out.append(t)
    return out


def _git_run(args: list[str], root: str) -> proctree.Run:
    got = proctree.run(["git", *args], cwd=root, capture=True)
    if got.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {got.err.strip()}")
    return got


def _git(args: list[str], root: str = _ROOT) -> str:
    return _git_run(args, root).out


_RELEASE = ["describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "--exclude", "*-*"]


def release_base() -> str:
    """The previous release tag (module docstring); RuntimeError when there is none."""
    head = _git(["rev-parse", "HEAD"]).strip()
    tag = _git([*_RELEASE, "HEAD"]).strip()
    if _git(["rev-parse", f"{tag}^{{commit}}"]).strip() == head:
        tag = _git([*_RELEASE, "HEAD^"]).strip()
    return tag


def change_targets(base: str, root: str = _ROOT) -> list[Target]:
    """The targets of the change since `base` in the checkout at `root` (module
    docstring)."""
    changes = parse_diff(_git([*DIFF, base, "--", *_SCOPE], root))
    for name in _git_run(["ls-files", "--others", "--exclude-standard", "-z", "--", *_SCOPE],
                         root).names():
        changes[name] = Change(set(), set(), new=True)
    found: list[Target] = []
    for path, change in sorted(changes.items()):
        full = os.path.join(root, path)
        if not path.endswith(".py") or not path.startswith(_SCOPE):
            continue
        if not os.path.isfile(full):
            raise RuntimeError(f"the diff names a file that is not in the checkout: {path!r}")
        with open(full, encoding="utf-8") as f:
            source = f.read()
        before = _git(["show", f"{base}:{path}"], root) if change.deleted else ""
        found += targets(path, source, change, before)
    return found


def coverage_files(work: str, files: list[str]) -> tuple[str, str]:
    """(the configuration file, the data file) of a coverage run in `work` measuring `files`."""
    rc = os.path.join(work, "coveragerc")
    data = os.path.join(work, ".coverage")
    with open(rc, "w", encoding="utf-8") as f:
        f.write("[run]\nparallel = True\npatch = subprocess\n"
                f"data_file = {data}\ninclude =\n"
                + "".join(f"    {os.path.join(_ROOT, p)}\n" for p in files))
    return rc, data


def measure(tests: list[str], rc: str, data: str, workers: str) -> outcome.Result:
    """Run `tests` under the coverage configuration `rc`, combining its data into `data`;
    the pytest outcome, NO RESULT when coverage measured no file."""
    env = dict(os.environ, PYTHONPATH=".", QT_QPA_PLATFORM="offscreen",
               PYQTGRAPH_QT_LIB="PySide6", PYTHONUTF8="1", **{NESTED: "1"})
    cov = [sys.executable, "-m", "coverage"]
    with proctree.arg_file(tests) as listed:
        report = os.path.join(os.path.dirname(data), "report.xml")
        run = proctree.run([*cov, "run", "--rcfile", rc, "-m", "pytest", "-q", "-p",
                            "no:cacheprovider", "-m", "not perf", "-n", workers, "--dist",
                            "loadfile", "--junitxml", report, f"@{listed}"], cwd=_ROOT, env=env)
    result = outcome.from_exit(run, tool="pytest under coverage", child=outcome.Child.PYTEST,
                               report=report)
    proctree.run([*cov, "combine", "--rcfile", rc, "-q"], cwd=_ROOT, env=env, capture=True)
    if not _measured(data):
        return outcome.Result(outcome.Outcome.NO_RESULT, ["coverage wrote no data"])
    return result


def _measured(data: str) -> bool:
    """Whether the coverage data file `data` exists and measured some file."""
    import coverage
    if not os.path.isfile(data):
        return False
    got = coverage.CoverageData(basename=data)
    try:
        got.read()
        return bool(got.measured_files())
    finally:
        got.close()


def lines_seen(files: list[str], rc: str,
               data: str) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    """({path: the lines coverage counts as statements}, {path: those the data at `data`
    reports executed}) for each of `files`, under the configuration `rc`; with no data,
    none is executed."""
    import coverage
    cov = coverage.Coverage(data_file=data, config_file=rc)
    cov.load()
    seen, executed = {}, {}
    try:
        for path in files:
            _, statements, _, missing, _ = cov.analysis2(os.path.join(_ROOT, path))
            seen[path] = set(statements)
            executed[path] = set(statements) - set(missing)
    finally:
        cov.get_data().close()
    return seen, executed


def _parse(argv: list[str]) -> tuple[str | None, str] | None:
    base, workers, args = None, "auto", list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--base" and args and not args[0].startswith("-"):
            base = args.pop(0)
        elif arg in ("-n", "--workers") and args and changed_tests._worker_count(args[0]):
            workers = changed_tests._worker_count(args.pop(0)) or "auto"
        else:
            return None
    return base, workers


def main(argv: list[str]) -> int:
    parsed = _parse(argv)
    if parsed is None:
        print("usage: exception_paths.py [--base REF] [-n N]", file=sys.stderr)
        return 2
    base, workers = parsed
    if os.environ.get(NESTED):
        print(f"exception_paths: no result: started inside the test run of another ({NESTED} "
              "is set)")
        return 3
    if base is None:
        try:
            base = release_base()
        except RuntimeError as e:
            print("exception_paths: no result: no previous release tag to diff against; give "
                  f"--base REF ({e})")
            return 3
    try:
        found = change_targets(base)
    except RuntimeError as e:
        print(f"exception_paths: {e}", file=sys.stderr)
        return 2
    if not found:
        print(f"exception_paths: no result: no except handler or raise in a function changed "
              f"since {base}, so nothing was checked")
        return 3
    files = sorted({t.path for t in found})
    tests = changed_tests.tests_for(files)
    print(f"{len(found)} handler(s) and raise(s) in the functions changed since {base}, "
          f"in {len(files)} file(s); {len(tests)} test file(s) selected", flush=True)
    if importlib.util.find_spec("coverage") is None:
        print("exception_paths: no result: coverage is not installed")
        return 3
    with tempfile.TemporaryDirectory(prefix="swi3s-exc-") as work:
        rc, data = coverage_files(work, files)
        if tests:
            result = measure(tests, rc, data, workers)
            if result.outcome not in (outcome.Outcome.PASS, outcome.Outcome.FAIL):
                print(f"exception_paths: no result: {'; '.join(result.notes)}")
                return 3
            if result.outcome is outcome.Outcome.FAIL:
                print("a test failed under coverage (the suite check names it); its coverage "
                      "counts")
        seen, executed = lines_seen(files, rc, data)
    hidden = excluded(found, seen)
    for t in hidden:
        print(f"  excluded, coverage cannot see it: {t.path}:{t.line} {t.func}: {t.what}")
    if len(hidden) == len(found):
        print(f"exception_paths: no result: coverage can see no handler or raise in the "
              f"functions changed since {base}, so nothing was checked")
        return 3
    missed = unexecuted(found, executed, seen)
    for t in missed:
        why = "shares its line with the code before it; put it on its own line" \
            if t.probe(seen) in t.shared else "not executed by any test"
        print(f"  {why}: {t.path}:{t.line} {t.func}: {t.what}")
    checked = len(found) - len(hidden)
    if missed:
        print(f"{len(missed)} of {checked} not executed"
              + ("" if tests else ": no test file reaches these files"))
        return 1
    print(f"all {checked} executed")
    return 0


if __name__ == "__main__":
    outcome.tool_main(main)
