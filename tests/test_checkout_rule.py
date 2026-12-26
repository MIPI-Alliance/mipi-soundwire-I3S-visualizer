"""Whether this tree is a git checkout is decided in one place, `conftest.in_checkout`, and
every test whose own code runs git in this tree skips by that rule outside one.

`test_a_test_that_runs_git_in_this_tree_skips_by_the_rule` reads each module of tests/. A
call runs git when it starts a process (`run`, `check_output`, `check_call`, `call`, `Popen`)
whose first argument is a list or tuple whose first item is "git", or when it is conftest's
`git_in`. It runs in this tree when its working directory (`cwd=`, `-C`, or `git_in`'s first
argument) is built from a name whose module-level value is built from `__file__`, but for the
names of another repository (`_OTHER_REPOSITORIES`), or when it gives no directory; a call of a function of the same module that runs
git in its parameter's directory runs in this tree when that argument does. Such a function
skips by the rule when it carries `needs_checkout` (or its module's `pytestmark` does), calls
`skip_outside_checkout()` or reads `IN_CHECKOUT`, or when every function of the module that
names it, calls it or takes it as a fixture does.

`test_no_module_but_conftest_decides_whether_this_is_a_checkout` reads a call with the
literal ".git" as an argument and a name built from `__file__`, and a comparison of a
`returncode` on its left with the literal 128 on its right.

Both scans are quick checks with declared limits; the authority is the guest gate's run of
the tree exported without git, where a test that needs a checkout and does not skip fails.
The first does not see git reached through another module's function (a tool's, for one); a
command not written as a list or tuple whose first item is the literal "git" (built by
concatenation, from `shutil.which`, from a variable, passed as `args=`, a shell string,
`os.system`); a directory that comes from a fixture or a name local to the function; or an
unguarded method of a class another of whose methods is guarded, a class being one unit. The second does not see `Path / ".git"`, ".git"
inside an f-string, `returncode in (128,)`, `128 == returncode`, or a module's own copy of
`git rev-parse`.
"""
from __future__ import annotations

import ast
import glob
import os
import subprocess
import sys

import pytest
from conftest import in_checkout, isolated_git_env

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_ROOT, "tools"))
import pydefs  # noqa: E402

_GUARDS = {"needs_checkout", "skip_outside_checkout", "IN_CHECKOUT"}
_STARTS = {"run", "check_output", "check_call", "call", "Popen"}
# Module-level names built from `__file__` that name another repository: a declared list.
_OTHER_REPOSITORIES = {"_SIBLING", "_REF_DIR"}      # test_timing_vs_reference: the reference


@pytest.mark.parametrize("tree", ["repository", "exported", "inside-another", "dangling",
                                  "empty-git-folder"])
def test_in_checkout_is_git_naming_the_tree(tmp_path, isolated_git, tree):
    """A tree is a checkout when `git rev-parse --show-toplevel` run in it names it: not an
    exported tree, a folder inside another repository, a worktree link to a repository that is
    gone, or an empty .git folder."""
    root = tmp_path / "tree"
    root.mkdir()
    if tree in ("repository", "inside-another"):
        subprocess.run(["git", "init", "-q"], cwd=tmp_path if tree == "inside-another" else root,
                       check=True, env=isolated_git_env())
    elif tree == "dangling":
        (root / ".git").write_text(f"gitdir: {tmp_path / 'gone' / 'worktrees' / 'x'}\n")
    elif tree == "empty-git-folder":
        (root / ".git").mkdir()
    assert in_checkout(str(root)) is (tree == "repository")


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _root_names(module: ast.Module) -> set[str]:
    """The module-level names whose value is built from `__file__`, directly or through
    another such name."""
    found: set[str] = set()
    while True:
        more = {t.id for st in module.body if isinstance(st, (ast.Assign, ast.AnnAssign))
                for t in (st.targets if isinstance(st, ast.Assign) else [st.target])
                if isinstance(t, ast.Name) and st.value is not None
                and _names(st.value) & (found | {"__file__"}) and t.id not in _OTHER_REPOSITORIES}
        if more <= found:
            return found - _OTHER_REPOSITORIES
        found |= more


def _git_dir(call: ast.Call) -> ast.AST | None | bool:
    """The directory expression a git call runs in: None for none given, False when `call`
    does not run git."""
    func = call.func
    if isinstance(func, ast.Name) and func.id == "git_in":
        return call.args[0] if call.args else False
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name not in _STARTS or not call.args or not isinstance(call.args[0], (ast.List, ast.Tuple)):
        return False
    items = call.args[0].elts
    if not items or not (isinstance(items[0], ast.Constant) and items[0].value == "git"):
        return False
    for i, item in enumerate(items[:-1]):
        if isinstance(item, ast.Constant) and item.value == "-C":
            return items[i + 1]
    return next((k.value for k in call.keywords if k.arg == "cwd"), None)


class _Module:
    def __init__(self, text: str) -> None:
        self.tree = ast.parse(text)
        self.roots = _root_names(self.tree) | {"__file__"}
        self.units: dict[str, list[ast.AST]] = {}     # a referable name: its functions
        self.guarded_module = any(
            isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark"
                                               for t in st.targets)
            and "needs_checkout" in _names(st.value) for st in self.tree.body)
        top = [d.node for d in pydefs.defs(self.tree) if d.parent is None]
        for node in top:
            self.units.setdefault(node.name, []).append(node)
        self.top_ids = {id(node) for node in top}
        self.params = {name: [a.arg for a in fn.args.args] for name, fns in self.units.items()
                       for fn in fns if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def _in_tree(self, where: ast.AST | None) -> bool:
        return where is None or bool(_names(where) & self.roots)

    def _param_git(self, fn: ast.AST) -> set[str]:
        """The parameters of `fn` that a git call in it runs in."""
        out = set()
        for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
            where = _git_dir(call)
            if isinstance(where, ast.Name):
                out.add(where.id)
        return out

    def runs_git_here(self, fn: ast.AST) -> list[int]:
        """The lines in `fn` that run git in this tree."""
        lines = []
        for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
            where = _git_dir(call)
            if where is not False and not (isinstance(where, ast.Name)
                                           and where.id in self._own_params(fn)):
                if self._in_tree(where):
                    lines.append(call.lineno)
                continue
            if isinstance(call.func, ast.Name) and call.func.id in self.params:
                callee = call.func.id
                dirs = set().union(*(self._param_git(f) for f in self.units[callee]))
                params = self.params[callee]
                given = {params[i]: a for i, a in enumerate(call.args) if i < len(params)}
                given.update({k.arg: k.value for k in call.keywords if k.arg})
                if any(p in given and self._in_tree(given[p]) for p in dirs):
                    lines.append(call.lineno)
        return lines

    @staticmethod
    def _own_params(fn: ast.AST) -> set[str]:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return {a.arg for a in fn.args.args}
        return set()

    @staticmethod
    def _guards_itself(fn: ast.AST) -> bool:
        decorators = getattr(fn, "decorator_list", [])
        return any(_names(d) & {"needs_checkout"} for d in decorators) or \
            bool(_names(fn) & (_GUARDS - {"needs_checkout"}))

    def _referrers(self, name: str) -> list[ast.AST]:
        out = []
        for other, fns in self.units.items():
            for fn in fns:
                if other == name:
                    continue
                takes = isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                    name in {a.arg for a in fn.args.args}
                if takes or name in _names(fn):
                    out.append(fn)
        return out

    def guarded(self, name: str, fn: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        if self.guarded_module or self._guards_itself(fn):
            return True
        if name in seen:
            return False
        referrers = self._referrers(name)
        names = {r.name: r for r in referrers}   # type: ignore[attr-defined]
        return bool(names) and all(self.guarded(n, r, seen | {name}) for n, r in names.items())

    def unguarded(self) -> list[int]:
        out = []
        for name, fns in self.units.items():
            for fn in fns:
                lines = self.runs_git_here(fn)
                if lines and not self.guarded(name, fn):
                    out += lines
        for st in self.tree.body:
            if id(st) not in self.top_ids:
                out += self.runs_git_here(st)
        return sorted(out)


def _unguarded(text: str) -> list[int]:
    return _Module(text).unguarded()


def test_a_test_that_runs_git_in_this_tree_skips_by_the_rule():
    found = {}
    for path in sorted(glob.glob(os.path.join(_ROOT, "tests", "*.py"))):
        if os.path.basename(path) == "conftest.py":
            continue
        with open(path, encoding="utf-8") as f:
            lines = _unguarded(f.read())
        if lines:
            found[os.path.relpath(path, _ROOT)] = lines
    assert found == {}


def test_no_module_but_conftest_decides_whether_this_is_a_checkout():
    """No module of tests/ reads this tree's `.git` or git's exit 128 (not a repository)."""
    found = []
    for path in sorted(glob.glob(os.path.join(_ROOT, "tests", "*.py"))):
        if os.path.basename(path) in ("conftest.py", os.path.basename(__file__)):
            continue
        with open(path, encoding="utf-8") as f:
            module = ast.parse(f.read())
        roots = _root_names(module) | {"__file__"}
        for node in ast.walk(module):
            if isinstance(node, ast.Call) and any(
                    isinstance(a, ast.Constant) and a.value == ".git" for a in node.args) \
                    and _names(node) & roots:
                found.append(f"{os.path.basename(path)}:{node.lineno}")
            if isinstance(node, ast.Compare) and any(
                    isinstance(c, ast.Constant) and c.value == 128 for c in node.comparators) \
                    and "returncode" in ast.unparse(node.left):
                found.append(f"{os.path.basename(path)}:{node.lineno}")
    assert found == []


_HEAD = "import os, subprocess\n_ROOT = os.path.dirname(os.path.abspath(__file__))\n"


@pytest.mark.parametrize("text, lines", [
    ("def test():\n  subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n", [4]),
    ("def test():\n  subprocess.run(['git', '-C', _ROOT, 'ls-files'])\n", [4]),
    ("def test():\n  subprocess.run(['git', 'ls-files'])\n", [4]),
    ("def test():\n  subprocess.run(['git', 'ls-files'], cwd=os.path.join(_ROOT, 'x'))\n", [4]),
    ("def test():\n  git_in(_ROOT, 'ls-files')\n", [4]),
    ("def test():\n  subprocess.Popen(('git', 'log'), cwd=_ROOT)\n", [4]),
    ("def test():\n  proctree.Run(['git'], 0, '', '', False, b'')\n", []),
    ("_REF_DIR = os.path.join(_ROOT, '..', 'ref')\ndef test():\n"
     "  subprocess.run(['git', '-C', _REF_DIR, 'log'])\n", []),
    ("def h(root):\n  subprocess.run(['git', 'tag'], cwd=root)\n"
     "def test():\n  h(_ROOT)\n", [6]),
    ("def h(root):\n  subprocess.run(['git', 'tag'], cwd=root)\n"
     "def test(tmp_path):\n  h(tmp_path)\n", []),
    ("def test(tmp_path):\n  subprocess.run(['git', 'init'], cwd=tmp_path)\n", []),
    ("@needs_checkout\ndef test():\n  subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n", []),
    ("def test():\n  skip_outside_checkout()\n  subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n",
     []),
    ("def test():\n  if IN_CHECKOUT:\n    subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n", []),
    ("pytestmark = [needs_checkout]\ndef test():\n  subprocess.run(['git', 'x'], cwd=_ROOT)\n",
     []),
    ("class T:\n  def __init__(self):\n    subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n"
     "def tree():\n  skip_outside_checkout()\n  return T()\n"
     "def test(tree):\n  pass\n", []),
    ("class T:\n  def __init__(self):\n    subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n"
     "def tree():\n  return T()\n", [5]),
    ("def h():\n  return subprocess.run(['git', 'ls-files'], cwd=_ROOT)\n"
     "@needs_checkout\ndef test_a():\n  h()\ndef test_b():\n  h()\n", [4]),
], ids=lambda v: None if isinstance(v, list) else v.splitlines()[-1].strip()[:40])
def test_the_rule_reads_the_listed_forms(text, lines):
    assert _unguarded(_HEAD + text) == lines
