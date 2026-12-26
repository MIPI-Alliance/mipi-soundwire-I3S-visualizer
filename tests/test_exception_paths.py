"""tools/exception_paths.py: every handler and raise in a changed function is executed by a test.

The diffs are generated: a module of every function shape (a function, a method, a nested
function and the one around it, a decorated function, one to delete) is committed, one edit
is made, and `git diff -U0` gives the change. The expected targets are the edited function's
own handlers and raises; each is hit or not by the executed lines given.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from conftest import commit_files, git_in, isolated_git_env

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_ROOT, "tools"))
import exception_paths as ep  # noqa: E402

_MODULE = '''\
import functools


def plain(x):
    try:
        y = x  # edit plain
    except ValueError:
        y = 0
    if y:
        raise KeyError(y)
    return y


class C:
    def method(self, x):
        try:
            y = x  # edit method
            y += 1  # drop method
        except ValueError:
            y = 0
        return y


def outer(x):
    try:
        y = x  # edit outer
    except TypeError:
        y = 1

    def inner(z):
        try:
            return z  # edit inner
        except KeyError:
            raise
    return inner(y)


@functools.lru_cache  # edit decorated
def decorated(x):
    try:
        return x
    except OSError:
        return None


def doomed(x):
    try:
        return x
    except ValueError:
        raise
'''
# edit -> the (function, target) pairs it makes targets
_EDITS = {
    "edit plain": [("plain", "except ValueError"), ("plain", "raise")],
    "edit method": [("C.method", "except ValueError")],
    "drop method": [("C.method", "except ValueError")],
    "edit outer": [("outer", "except TypeError")],
    "edit inner": [("outer.inner", "except KeyError"), ("outer.inner", "raise")],
    "edit decorated": [("decorated", "except OSError")],
    "delete doomed": [],
}


def _edited(edit: str) -> str:
    if edit == "delete doomed":
        return _MODULE[:_MODULE.index("\n\ndef doomed")] + "\n"
    lines = []
    for line in _MODULE.splitlines(keepends=True):
        if line.rstrip().endswith(f"# {edit}"):
            if edit.startswith("drop"):
                continue
            line = line.replace(f"# {edit}", f"# {edit}, edited")
        lines.append(line)
    return "".join(lines)


def _targets(tmp_path, old: str, new: str, config: dict | None = None,
             name: str = "swi3s_studio/m.py") -> list:
    """The targets `change_targets` finds when `name` goes from `old` to `new`, in a
    repository whose own git configuration holds `config` and whose attributes give every
    .py file the diff driver `f1conv`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.py diff=f1conv\n", encoding="utf-8")
    for key, value in (config or {}).items():
        git_in(repo, "config", key, value)
    base = commit_files(repo, {name: old}, "base")
    (repo / name).write_text(new, encoding="utf-8")
    return ep.change_targets(base, root=str(repo))


@pytest.mark.parametrize("edit", sorted(_EDITS))
@pytest.mark.parametrize("hit", ["none", "all", "first"])
def test_the_targets_of_a_changed_function_and_those_not_executed(tmp_path, edit, hit):
    """An edit touches its innermost function only: its own handlers and raises are the
    targets, a nested function's are not, an unchanged function's are ignored, and a deleted
    function has none; a target is unexecuted unless its probe line was executed."""
    text = _edited(edit)
    found = _targets(tmp_path, _MODULE, text)
    assert [(t.func, t.what) for t in found] == _EDITS[edit]
    probes = {"none": set(), "all": {t.probes[0] for t in found},
              "first": {t.probes[0] for t in found[:1]}}[hit]
    seen = {"swi3s_studio/m.py": {t.probes[0] for t in found}}
    missed = ep.unexecuted(found, {"swi3s_studio/m.py": probes}, seen)
    assert missed == [t for t in found if t.probes[0] not in probes]
    for t in found:
        line = text.splitlines()[t.line - 1].strip()
        assert line.startswith(t.what.split()[0])
        if t.what == "raise":
            assert t.probes == (t.line,)
        else:
            assert t.probes[0] == t.line + 1


_TRY = "    try:\n        a()\n    except ValueError:\n        raise\n"
# a deletion -> (the module before, after, the functions it touches)
_DELETIONS = {
    "a trailing block after a blank line": (
        "def f():\n" + _TRY + "\n    try:\n        c()\n    except KeyError:\n        d()\n",
        "def f():\n" + _TRY, {"f"}),
    "a trailing block after a comment": (
        "def f():\n" + _TRY + "    # then\n    return c()\n", "def f():\n" + _TRY + "    # then\n",
        {"f"}),
    "a decorator at the top level": (
        "def g():\n    pass\n\n\n@functools.cache\ndef f():\n" + _TRY,
        "def g():\n    pass\n\n\ndef f():\n" + _TRY, {"f"}),
    "a decorator of a method": (
        "class C:\n    def g(self):\n        pass\n\n    @contextlib.contextmanager\n"
        "    def f(self):\n" + textwrap.indent(_TRY, "    "),
        "class C:\n    def g(self):\n        pass\n\n    def f(self):\n"
        + textwrap.indent(_TRY, "    "), {"C.f"}),
    "one of two decorators": (
        "@a\n@b\ndef f():\n" + _TRY, "@a\ndef f():\n" + _TRY, {"f"}),
    "a nested def at the end": (
        "def f():\n" + _TRY + "\n    def inner():\n        pass\n", "def f():\n" + _TRY, {"f"}),
    "a line in the middle": (
        "def f():\n" + _TRY + "    x = 1\n    return x\n", "def f():\n" + _TRY + "    return 1\n",
        {"f"}),
    "a line of the function after": (
        "def f():\n" + _TRY + "\n\ndef g():\n" + _TRY + "    x = 1\n",
        "def f():\n" + _TRY + "\n\ndef g():\n" + _TRY, {"g"}),
    "a blank line between two functions": (
        "def f():\n" + _TRY + "\n\n\ndef g():\n" + _TRY, "def f():\n" + _TRY + "\n\ndef g():\n" + _TRY,
        set()),
    "a whole function": ("def f():\n" + _TRY + "\n\ndef g():\n" + _TRY, "def f():\n" + _TRY,
                         set()),
}


@pytest.mark.parametrize("case", sorted(_DELETIONS))
def test_a_deleted_line_touches_the_function_that_held_it(tmp_path, case):
    """A deleted line is placed in the base's source: it touches the innermost function
    whose span (decorators included) held it there and that still exists."""
    old, new, touched = _DELETIONS[case]
    assert {t.func for t in _targets(tmp_path, old, new)} == touched


_SAME_NAME = """\
class C:
    @property
    def x(self):
        try:
            return g()  # edit getter
        except OSError:
            return 0

    @x.setter
    def x(self, v):
        try:
            h(v)  # edit setter
        except ValueError:
            raise


if FLAG:
    def f():
        try:
            a()  # edit first f
        except KeyError:
            pass
else:
    def f():
        try:
            b()
        except TypeError:
            pass
"""
_GETTER = _SAME_NAME[_SAME_NAME.index("    @property"):_SAME_NAME.index("    @x.setter")]
_SETTER = _SAME_NAME[_SAME_NAME.index("    @x.setter"):_SAME_NAME.index("\n\nif FLAG")]
# a change -> the module after it, and the (line, target) pairs it makes targets
_SAME_NAME_CHANGES = {
    "edit the getter": (_SAME_NAME.replace("# edit getter", "# edited"), [(6, "except OSError")]),
    "edit the setter": (_SAME_NAME.replace("# edit setter", "# edited"),
                        [(13, "except ValueError"), (14, "raise")]),
    "edit the first f": (_SAME_NAME.replace("# edit first f", "# edited"), [(21, "except KeyError")]),
    "delete the setter": (_SAME_NAME.replace(_SETTER, "").replace("\n\n\n\n", "\n\n\n"), []),
    "delete the getter": (_SAME_NAME.replace(_GETTER, ""), []),
}


@pytest.mark.parametrize("change", sorted(_SAME_NAME_CHANGES))
def test_functions_sharing_a_dotted_name_are_two_functions(tmp_path, change):
    """A property's getter and setter, or a def in each branch, share a dotted name and are
    two functions: an edit touches its own, and deleting one touches neither."""
    new, want = _SAME_NAME_CHANGES[change]
    assert [(t.line, t.what) for t in _targets(tmp_path, _SAME_NAME, new)] == want


# Content lines that begin as a file or hunk header does once the diff adds its "+" or "-".
_HEADER_LIKE = {"added '++ '": ("x = 1\n", "x = 1\n++ x\n"),
                "deleted '-- '": ("x = 1\n-- x\n", "x = 1\n"),
                "added '+++'": ("x = 1\n", "x = 1\n+++x\n"),
                "deleted '---'": ("x = 1\n---x\n", "x = 1\n")}


@pytest.mark.parametrize("case", sorted(_HEADER_LIKE))
def test_a_content_line_that_looks_like_a_header_is_content(tmp_path, case):
    """A hunk is read by its counts: a line it adds or deletes is content whatever it starts
    with, and the hunks after it stay with their file."""
    top_old, top_new = _HEADER_LIKE[case]
    tail = "\n\ndef f():\n" + _TRY
    found = _targets(tmp_path, top_old + tail + "    y = 0\n", top_new + tail + "    y = 1\n")
    assert [(t.path, t.func) for t in found] == [("swi3s_studio/m.py", "f")] * 2


_CONFIGS = {"none": {}, "diff.noprefix": {"diff.noprefix": "true"},
            "diff.mnemonicPrefix": {"diff.mnemonicPrefix": "true"},
            "diff.srcPrefix and dstPrefix": {"diff.srcPrefix": "old/", "diff.dstPrefix": "new/"},
            "diff.relative": {"diff.relative": "true"},
            "diff.interHunkContext": {"diff.interHunkContext": "20"},
            "color.diff": {"color.diff": "always", "color.ui": "always"},
            "core.quotePath": {"core.quotePath": "true"},
            "diff.external": {"diff.external": "false"},
            # eleven lines before the text: read through it, the edit of plain is C.method's
            "a textconv driver": {"diff.f1conv.textconv":
                                  "printf '%.0s\\n' 1 2 3 4 5 6 7 8 9 10 11; cat"}}


@pytest.mark.parametrize("config", sorted(_CONFIGS))
def test_no_git_configuration_changes_the_targets(tmp_path, config):
    """The diff is git's under the options and prefixes the tool gives it, whatever the
    user's configuration sets."""
    found = _targets(tmp_path, _MODULE, _edited("edit plain") + "\n\ndef extra():\n    pass\n",
                     _CONFIGS[config])
    assert [(t.func, t.what) for t in found] == _EDITS["edit plain"]


def test_a_new_file_touches_every_function():
    change = ep.Change(set(), set(), new=True)
    found = ep.targets("tools/x.py", _MODULE, change)
    assert {t.func for t in found} == {"plain", "C.method", "outer", "outer.inner",
                                       "decorated", "doomed"}


# a function body -> whether its one handler or raise shares its line with the code before it
_LINE_FORMS = {
    "try:\n    a()\nexcept ValueError: pass": True,
    "try:\n    a()\nexcept ValueError: return None": True,
    "try:\n    a()\nexcept ValueError:  b(); c()": True,
    "if x: raise ValueError(x)": True,
    "if x:\n    pass\nelse: raise ValueError(x)": True,
    "a(); raise ValueError(x)": True,
    "try: raise ValueError(x)\nfinally:\n    a()": True,
    "with a(): raise ValueError(x)": True,
    "while x: raise ValueError(x)": True,
    "for y in x: raise ValueError(y)": True,
    "try:\n    a()\nexcept ValueError:\n    pass": False,
    "try:\n    a()\nexcept ValueError:\n    b(); c()": False,
    "if x:\n    raise ValueError(x)": False,
    "if (x and\n        a()):\n    raise ValueError(\n        x)": False,
}


@pytest.mark.parametrize("body", sorted(_LINE_FORMS))
@pytest.mark.parametrize("hit", [False, True], ids=["not-hit", "hit"])
def test_a_target_sharing_its_line_is_a_finding_whatever_coverage_says(body, hit):
    """A handler whose first statement, or a raise, comes after other code on its line
    cannot be judged from line coverage, so it is a finding even when its line ran."""
    source = "def f(x):\n" + textwrap.indent(body, "    ") + "\n"
    found = ep.targets("m.py", source, ep.Change(set(), set(), new=True))
    first = found[0].probes[0]
    assert len(found) == 1 and (first in found[0].shared) == _LINE_FORMS[body]
    probes = {first} if hit else set()
    assert ep.unexecuted(found, {"m.py": probes}, {"m.py": {first}}) == \
        ([] if hit and not _LINE_FORMS[body] else found)


def test_no_handler_or_raise_shares_its_line():
    """The package and tools/ hold no handler or raise the check could not judge."""
    found = []
    for top in ("swi3s_studio", "tools"):
        for path in sorted(Path(_ROOT, top).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            lines = ep.source_lines(text)
            for n in ast.walk(ast.parse(text)):
                stmt = n.body[0] if isinstance(n, ast.ExceptHandler) else \
                    n if isinstance(n, ast.Raise) else None
                if stmt is not None and ep.shares_its_line(stmt, lines):
                    found.append(f"{path.relative_to(_ROOT).as_posix()}:{stmt.lineno}")
    assert found == []


@pytest.mark.parametrize("argv", [["--base"], ["-n", "0"], ["-n"], ["--what"]])
def test_a_bad_command_line_exits_two(argv):
    assert ep.main(argv) == 2


def test_a_base_git_cannot_resolve_exits_two_naming_it(monkeypatch, capsys):
    monkeypatch.delenv(ep.NESTED, raising=False)
    assert ep.main(["--base", "no-such-ref-f1"]) == 2
    assert "no-such-ref-f1" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["--base", "HEAD"]])
def test_a_check_started_inside_another_checks_test_run_has_no_result(monkeypatch, capsys, argv):
    monkeypatch.setenv(ep.NESTED, "1")
    assert ep.main(argv) == 3
    assert "no result" in capsys.readouterr().out


def _starts_coverage(tree) -> list[int]:
    """The lines of `tree` that construct a coverage.Coverage."""
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if (isinstance(f, ast.Attribute) and f.attr == "Coverage") or \
                    (isinstance(f, ast.Name) and f.id == "Coverage"):
                out.append(n.lineno)
    return out


def test_no_test_starts_coverage_in_its_own_process():
    """A Coverage started in a test's process loses the measurement of the process it runs
    in, when that process was started under the check's coverage; a test that needs one
    starts it in a child process."""
    found = {}
    for path in sorted(Path(_ROOT, "tests").glob("*.py")):
        lines = _starts_coverage(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            found[path.name] = lines
    assert found == {}


@pytest.mark.parametrize("source,found", [
    ("import coverage\ncov = coverage.Coverage()\n", [2]),
    ("from coverage import Coverage\ndef t():\n    Coverage(data_file='x').start()\n", [3]),
    ("SCRIPT = 'import coverage; coverage.Coverage().start()'\n", []),
    ("import coverage\ncoverage.CoverageData('x')\n", [])])
def test_the_coverage_check_finds_a_constructor_and_not_a_string(source, found):
    assert _starts_coverage(ast.parse(source)) == found


# characters str.splitlines ends a line at and Python does not
_NOT_LINE_ENDS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("end", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("ch", _NOT_LINE_ENDS, ids=[f"U+{ord(c):04X}" for c in _NOT_LINE_ENDS])
def test_a_line_is_the_line_python_numbers(ch, end):
    """Lines are split at LF, CRLF and CR only: after a character str.splitlines also ends a
    line at, a handler on its own line does not share it and a raise after code on its line
    does."""
    source = end.join([f"X = '{ch}'", "def f():", "    try:", "        a()",
                       "    except ValueError:", "        b()", "    if c:", "        pass", "",
                       "    a(); raise E", ""])
    found = ep.targets("m.py", source, ep.Change(set(), set(), new=True))
    assert [(t.what, t.probes[0] in t.shared) for t in found] == [("except ValueError", False),
                                                                   ("raise", True)]
    assert ep.source_lines(source)[9] == "    a(); raise E"


_STATEMENTS = """\
import json, sys, tempfile
sys.path.insert(0, "tools")
import exception_paths as ep
paths = json.loads(sys.argv[1])
with tempfile.TemporaryDirectory() as work:
    rc, data = ep.coverage_files(work, paths)
    seen, _ = ep.lines_seen(paths, rc, data)
print(json.dumps({p: sorted(lines) for p, lines in seen.items()}))
"""


def _statements(paths: list[str]) -> dict[str, set[int]]:
    """{path: the lines coverage counts as statements} for each of `paths`, read in a child
    process (no test constructs a Coverage in its own)."""
    got = subprocess.run([sys.executable, "-c", _STATEMENTS, json.dumps(paths)], cwd=_ROOT,
                         capture_output=True, text=True, timeout=120,
                         env=dict(os.environ, PYTHONPATH=""))
    assert got.returncode == 0, got.stderr
    return {p: set(lines) for p, lines in json.loads(got.stdout).items()}


# a handler body -> the index of the statement it is probed at (None: coverage sees none)
_PROBES = {
    "...\nreturn 1": 1,
    "global G\nG = 1": 1,
    "nonlocal n\nn = 1": 1,
    "...\nglobal G\n...\nG = 1": 3,
    "pass": 0,
    "y = 0\n...": 0,
    "y = 0  # pragma: no cover\nreturn y": 1,
    "...": None,
    "global G": None,
}


def test_a_handler_is_probed_at_its_first_statement_coverage_counts(tmp_path):
    """A statement with no code (`global`, `nonlocal`) or one coverage excludes (a lone `...`,
    `# pragma: no cover`) is passed over: the probe is the first statement of the body that
    coverage counts, or none."""
    sources = {}
    for i, body in enumerate(sorted(_PROBES)):
        path = str(tmp_path / f"m{i}.py")
        sources[path] = ("def outer():\n    n = 0\n\n    def f():\n        try:\n"
                         "            a()\n        except ValueError:\n"
                         + textwrap.indent(body, " " * 12) + "\n    return f\n")
        Path(path).write_text(sources[path], encoding="utf-8")
    seen = _statements(sorted(sources))
    for i, body in enumerate(sorted(_PROBES)):
        path = str(tmp_path / f"m{i}.py")
        found = ep.targets(path, sources[path], ep.Change(set(), set(), new=True))
        at = _PROBES[body]
        assert [(t.what, t.probe(seen)) for t in found] == \
            [("except ValueError", None if at is None else 8 + at)], body
        assert ep.excluded(found, seen) == (found if at is None else [])


def test_a_target_coverage_cannot_see_is_excluded_and_no_finding():
    """A target with no probe line among coverage's statements is excluded whether or not its
    line ran; a target coverage sees is judged by its line."""
    source = ("def f():\n    try:\n        a()\n    except ValueError:\n        b()\n"
              "    if c():\n        raise KeyError(1)\n    raise OSError\n")
    found = ep.targets("m.py", source, ep.Change(set(), set(), new=True))
    seen = {"m.py": {1, 2, 3, 4, 6, 8}}                    # 5 and 7 excluded
    assert [(t.what, t.probe(seen)) for t in found] == [("except ValueError", None),
                                                        ("raise", None), ("raise", 8)]
    for executed in (set(), {1, 2, 3, 4, 5, 6, 7, 8}):
        assert ep.excluded(found, seen) == found[:2]
        assert ep.unexecuted(found, {"m.py": executed}, seen) == \
            ([] if 8 in executed else found[2:])


_PRAGMA_RAISES = {"swi3s_studio/untrusted.py": "decode_text"}


def test_the_raises_under_no_cover_are_excluded_so_an_edit_of_their_function_passes():
    """untrusted.py's unreachable raise is excluded from coverage: with
    every line coverage counts executed, an edit of their function has no finding."""
    seen = _statements(sorted(_PRAGMA_RAISES))
    for path, func in _PRAGMA_RAISES.items():
        source = Path(_ROOT, path).read_text(encoding="utf-8")
        found = [t for t in ep.targets(path, source, ep.Change(set(), set(), new=True))
                 if t.func == func]
        hidden = ep.excluded(found, seen)
        assert [source.splitlines()[t.line - 1].split("(")[0].strip() for t in hidden] == \
            ["raise AssertionError"], path
        assert "no cover" in source.splitlines()[hidden[0].line - 1]
        assert ep.unexecuted(found, seen, seen) == []


# ----------------------------------------------------------------------------- end to end
_TOOLS = ("exception_paths.py", "changed_tests.py", "pysource.py", "pydefs.py", "proctree.py",
          "outcome.py")
_SOURCE = '''\
def f(x):
    try:
        return 1 // x
    except ZeroDivisionError:
        return 0


def g(x):
    if x < 0:
        raise ValueError(x)
    return x
'''


def _checkout(tmp_path, tests: str, source: str = _SOURCE):
    repo = tmp_path / "co"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    files = {f"tools/{t}": Path(_ROOT, "tools", t).read_text(encoding="utf-8") for t in _TOOLS}
    files.update({"swi3s_studio/__init__.py": "", "swi3s_studio/m.py": "def f(x):\n    pass\n",
                  "tests/__init__.py": ""})
    commit_files(repo, files, "base")
    git_in(repo, "tag", "v2.0.0")
    commit_files(repo, {"README.md": "after the release\n"}, "after")
    (repo / "swi3s_studio" / "m.py").write_text(source, encoding="utf-8")
    (repo / "tests" / "test_m.py").write_text(tests, encoding="utf-8")
    return repo


def _run(repo):
    env = dict(isolated_git_env(), PYTHONPATH="")
    env.pop(ep.NESTED, None)
    return subprocess.run([sys.executable, "tools/exception_paths.py", "-n", "1"], cwd=repo,
                          capture_output=True, text=True, env=env, timeout=600)


@pytest.mark.parametrize("tests,code,missed", [
    ("from swi3s_studio.m import f, g\n\ndef test_f():\n    assert f(0) == 0 and g(1) == 1\n",
     1, ["swi3s_studio/m.py:10 g: raise"]),
    ("import subprocess, sys\nfrom swi3s_studio.m import f\n\ndef test_f():\n"
     "    assert f(0) == 0\n    subprocess.run([sys.executable, '-c', 'from swi3s_studio.m "
     "import g\\ntry:\\n    g(-1)\\nexcept ValueError:\\n    pass'], check=True)\n", 0, []),
    (f"import os, pytest\nfrom swi3s_studio.m import f, g\n\ndef test_f():\n"
     f"    assert f(0) == 0\n    if os.environ.get({ep.NESTED!r}):\n"
     f"        pytest.raises(ValueError, g, -1)\n", 0, []),
    ("from swi3s_studio.m import f, g\n\ndef test_f():\n    assert f(0) == 0\n    g(-1)\n",
     0, []),
    ("from swi3s_studio.m import f\n\ndef test_f(:\n", 3, [])],
    ids=["a-raise-not-reached", "reached-in-a-child", "the-tests-see-nested", "a-test-fails",
         "no-collection"])
def test_the_check_runs_the_selected_tests_under_coverage(tmp_path, tests, code, missed):
    """On a checkout: a raise no test reaches is a finding (exit 1); a raise reached in a
    child process the test starts counts (exit 0); the tests run with `NESTED` set, seen by
    a test that reaches the raise only then; a failing test is noted and its coverage
    counts; a test file pytest cannot collect is no result (exit 3)."""
    got = _run(_checkout(tmp_path, tests))
    assert got.returncode == code, got.stdout + got.stderr
    assert [line.split(": ", 1)[1] for line in got.stdout.splitlines()
            if "not executed by any test" in line] == missed
    assert ("a test failed under coverage" in got.stdout) == ("    g(-1)\n" in tests), got.stdout


_UNSEEN = '''\
def f(x):
    try:
        return 1 // x
    except ZeroDivisionError:
        ...
        return 0


def g(x):
    if x < 0:
        raise ValueError(x)  # pragma: no cover
    return x
'''


@pytest.mark.parametrize("source,code,excluded", [
    (_UNSEEN, 0, ["swi3s_studio/m.py:11 g: raise"]),
    (_UNSEEN.split("\n\n\n")[1], 3, ["swi3s_studio/m.py:3 g: raise"])],
    ids=["a-handler-past-its-ellipsis-and-an-excluded-raise", "every-target-excluded"])
def test_an_excluded_target_is_reported_and_no_finding(tmp_path, source, code, excluded):
    """On a checkout: a handler is probed past its `...`, a raise under `# pragma: no cover`
    is reported excluded and not as unexecuted, and a scope of excluded targets alone is no
    result (exit 3)."""
    tests = ("import swi3s_studio.m as m\n\ndef test_m():\n"
             "    assert getattr(m, 'f', lambda x: 0)(0) == 0 and m.g(1) == 1\n")
    got = _run(_checkout(tmp_path, tests, source))
    assert got.returncode == code, got.stdout + got.stderr
    assert [line.split(": ", 1)[1] for line in got.stdout.splitlines()
            if line.startswith("  excluded")] == excluded
    assert "not executed by any test" not in got.stdout


# ----------------------------------------------------------------------------- the base
_RAISES = "def f(x):\n    return x\n\n\ndef g(x):\n    if x:\n        raise ValueError(x)\n"
_EDITED_F = "def f(x):\n    return x + 0\n"
# state -> (commits, each (files, tags), the command line, exit status, what the output says)
_STATES = {
    "no-tag": ([({}, [])], [], 3, "no previous release tag"),
    "base-is-head": ([({}, [])], ["--base", "HEAD"], 3, "nothing was checked"),
    "only-tag-on-head": ([({}, ["v2.0.0"])], [], 3, "no previous release tag"),
    "no-python-change": ([({}, ["v2.0.0"]), ({"README.md": "x\n"}, [])], [], 3,
                         "nothing was checked"),
    "no-handler-changed": ([({}, ["v2.0.0"]), ({"swi3s_studio/m.py": _EDITED_F}, [])], [], 3,
                           "nothing was checked"),
    "since-the-tag": ([({}, ["v2.0.0"]), ({"swi3s_studio/m.py": _RAISES}, [])], [], 1,
                      "swi3s_studio/m.py:7 g: raise"),
    "tag-on-head": ([({}, ["v2.0.0"]), ({"swi3s_studio/m.py": _RAISES}, ["v2.1.0"])], [], 1,
                    "swi3s_studio/m.py:7 g: raise"),
    "a-candidate-is-no-release": ([({}, ["v2.0.0"]), ({"swi3s_studio/m.py": _RAISES},
                                                       ["v2.1.0-rc1"]),
                                   ({"README.md": "x\n"}, [])], [], 1,
                                  "swi3s_studio/m.py:7 g: raise"),
    "base-names-the-scope": ([({}, ["v2.0.0"]), ({"swi3s_studio/m.py": _RAISES}, [])],
                             ["--base", "HEAD"], 3, "nothing was checked"),
}


def _history(tmp_path, commits) -> Path:
    repo = tmp_path / "hist"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    files = {f"tools/{t}": Path(_ROOT, "tools", t).read_text(encoding="utf-8") for t in _TOOLS}
    files.update({"swi3s_studio/__init__.py": "", "swi3s_studio/m.py": "def f(x):\n    pass\n"})
    for i, (change, tags) in enumerate(commits):
        commit_files(repo, {**(files if i == 0 else {}), **change}, f"c{i}")
        for tag in tags:
            git_in(repo, "tag", tag)
    return repo


@pytest.mark.parametrize("state", sorted(_STATES))
def test_the_scope_is_the_change_since_the_previous_release_and_empty_is_no_result(tmp_path,
                                                                                  state):
    """With no --base the base is the newest release tag not on HEAD, a pre-release tag no
    release; no tag, or a scope holding no handler or raise, is NO RESULT (exit 3), whatever
    the branch state, never PASS."""
    commits, argv, code, says = _STATES[state]
    env = dict(isolated_git_env(), PYTHONPATH="")
    env.pop(ep.NESTED, None)
    got = subprocess.run([sys.executable, "tools/exception_paths.py", *argv],
                         cwd=_history(tmp_path, commits), capture_output=True, text=True,
                         env=env, timeout=300)
    assert got.returncode == code and says in got.stdout + got.stderr, got.stdout + got.stderr


# a file header as git writes it -> the path it names
_HEADERS = {
    "+++ b/swi3s_studio/m.py": "swi3s_studio/m.py",
    "+++ b/swi3s_studio/a b.py\t": "swi3s_studio/a b.py",
    '+++ "b/swi3s_studio/a\\tb.py"': "swi3s_studio/a\tb.py",
    '+++ "b/swi3s_studio/a\\tb c.py"\t': "swi3s_studio/a\tb c.py",
    '+++ "b/swi3s_studio/a\\"b.py"': 'swi3s_studio/a"b.py',
    '+++ "b/swi3s_studio/a\\\\b.py"': "swi3s_studio/a\\b.py",
    '+++ "b/swi3s_studio/a\\nb.py"': "swi3s_studio/a\nb.py",
    '+++ "b/swi3s_studio/\\303\\251\\t.py"': "swi3s_studio/\u00e9\t.py",
    '+++ "b/swi3s_studio/\u00e9\\t.py"': "swi3s_studio/\u00e9\t.py",
}


@pytest.mark.parametrize("header", sorted(_HEADERS))
def test_a_header_name_is_read_back_from_gits_quoting_and_its_tab(header):
    """git ends a name holding a space with a TAB and C-quotes one holding a tab, newline,
    quote, backslash or (octal-escaped or not) non-ASCII byte; the path is the name itself."""
    assert list(ep.parse_diff(header + "\n@@ -0,0 +1 @@\n+x\n")) == [_HEADERS[header]]


def test_a_changed_file_whose_name_holds_a_space_is_read(tmp_path):
    found = _targets(tmp_path, _MODULE, _edited("edit plain"), name="swi3s_studio/a b.py")
    assert [(t.path, t.func, t.what) for t in found] == \
        [("swi3s_studio/a b.py", f, w) for f, w in _EDITS["edit plain"]]


def test_a_file_the_diff_names_that_is_not_in_the_checkout_is_an_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    base = commit_files(repo, {"README.md": "x\n"}, "base")
    monkeypatch.setattr(ep, "parse_diff",
                        lambda text: {"swi3s_studio/gone.py": ep.Change({1}, set())})
    with pytest.raises(RuntimeError, match="not in the checkout: 'swi3s_studio/gone.py'"):
        ep.change_targets(base, root=str(repo))


@pytest.mark.parametrize("diff,says", [
    ("+++ new/m.py\n", "prefix"), ("+++ b/m.py\n@@ -1 +1 @@\n?x\n", "hunk line"),
    ("+++ b/m.py\n@@ bad @@\n", "hunk header")])
def test_a_diff_the_tool_did_not_ask_git_for_is_refused(diff, says):
    """A header without the b/ prefix, or a hunk git does not write, raises naming it."""
    with pytest.raises(RuntimeError, match=says):
        ep.parse_diff(diff)


def test_no_release_tag_is_no_result_in_process(monkeypatch, capsys):
    monkeypatch.delenv(ep.NESTED, raising=False)

    def no_tag():
        raise RuntimeError("no names found")
    monkeypatch.setattr(ep, "release_base", no_tag)
    assert ep.main([]) == 3
    assert "no previous release tag" in capsys.readouterr().out
