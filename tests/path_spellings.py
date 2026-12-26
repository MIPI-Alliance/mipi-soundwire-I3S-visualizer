"""Directory listings and path spellings written as source text, with the files each one
reaches, recorded by running it.

`LISTINGS` holds every listing form × directory × pattern: `glob.glob` with and without
`recursive=True`, pathlib's `glob`, `rglob` and `iterdir`, `os.listdir`, `os.walk` and
`git ls-files`, of the checkout's root, a directory in it and one below that, by patterns with
and without `**`. `listed(root)` gives the checkout files each
one lists, run in a child interpreter in a git checkout holding `CHECKOUT`.

`PATHS` holds every path spelling × target: `..` in a join or a pathlib chain, an absolute
later part, which starts a join or a pathlib chain again, a part Python reads and pysource
cannot holding `/` (a whole stem, or the rest of a name after its first two characters), an
f-string
and `+` on the root, a command string run through a shell or `shlex`, a constant or
`module.NAME` imported from a helper, a path builder called from a `for` loop, under
`parametrize`, and with an argument pysource cannot read. `evaluated(root)`
gives the path each evaluable one builds, run in a child interpreter.
"""
from __future__ import annotations

import json
import subprocess
import sys

import import_spellings

CHECKOUT = {f: "x = 1\n" for f in (
    "top.py", "top.txt", "pkg/a.py", "pkg/b.txt", "pkg/sub/c.py", "pkg/sub/d.txt",
    "pkg/sub/deep/e.py", "pkg/sub/deep/f.txt", "other/pkg/g.py", "other/pkg/sub/h.txt",
    "tools/tool0.py", "tests/run0.sh", "data/d0.json", "data/sub/d1.txt")}
CHECKOUT["tests/help0.py"] = ("import os\nROOT = os.path.dirname(os.path.dirname("
                              "os.path.abspath(__file__)))\nDATA = os.path.join(ROOT, 'data')\n")
CHECKOUT["tests/conftest.py"] = (
    "import os\n\n\ndef build(name, where='data'):\n"
    "    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "
    "where, name)\n")
HEAD = ("import glob, os, pathlib, shlex, subprocess, sys\nimport pytest\n"
        "ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
        "PROOT = pathlib.Path(__file__).resolve().parent.parent\n")

_DIRS = {"root": [], "pkg": ["pkg"], "pkg/sub": ["pkg", "sub"]}
_PATTERNS = ["*.py", "**/*.py", "*/*.py", "s*/**/*.txt", "*"]


def _join(d: list[str], *more: str) -> str:
    return "os.path.join(" + ", ".join(["ROOT", *map(repr, d), *map(repr, more)]) + ")"


def _chain(d: list[str]) -> str:
    return "(" + " / ".join(["PROOT", *map(repr, d)]) + ")"


_WITH_PATTERN = {
    "glob": lambda d, p: f"glob.glob({_join(d, p)})",
    "glob_recursive": lambda d, p: f"glob.glob({_join(d, p)}, recursive=True)",
    "path_glob": lambda d, p: f"list({_chain(d)}.glob({p!r}))",
    "rglob": lambda d, p: f"list({_chain(d)}.rglob({p!r}))",
}
_WITHOUT_PATTERN = {
    "listdir": lambda d: f"os.listdir({_join(d)})",
    "walk": lambda d: f"[os.path.join(w, f) for w, _s, fs in os.walk({_join(d)}) for f in fs]",
    "iterdir": lambda d: f"list({_chain(d)}.iterdir())",
}
LISTINGS: dict[str, str] = {}
for _form, _code in _WITH_PATTERN.items():
    for _d, _parts in _DIRS.items():
        for _p in _PATTERNS:
            LISTINGS[f"{_form}-{_d}-{_p}"] = _code(_parts, _p)
for _form, _code in _WITHOUT_PATTERN.items():
    for _d, _parts in _DIRS.items():
        LISTINGS[f"{_form}-{_d}"] = _code(_parts)
LISTINGS["git_ls_files"] = ("subprocess.run(['git', 'ls-files'], cwd=ROOT, capture_output=True,"
                            " text=True).stdout.split()")

_RECORD = r"""
import json, os, sys
root, test = os.path.realpath(sys.argv[1]), sys.argv[2]
out = {}
for key, (head, code) in json.loads(sys.stdin.read()).items():
    scope = {"__file__": os.path.join(root, test), "__name__": "x"}
    sys.path[:0] = [os.path.join(root, "tests")]
    exec(compile(head, key, "exec"), scope)
    got = eval(compile(code, key, "eval"), scope)
    items = got if isinstance(got, (list, tuple)) else [got]
    out[key] = [os.path.relpath(os.path.realpath(os.path.join(scope.get("_DIR", root), str(i))),
                                root).replace(os.sep, "/") for i in items]
print(json.dumps(out))
"""


def _run(root: str, cases: dict[str, tuple[str, str]], test: str) -> dict[str, list[str]]:
    return json.loads(subprocess.run(
        [sys.executable, "-I", "-c", _RECORD, root, test], input=json.dumps(cases),
        capture_output=True, text=True, check=True, cwd=root).stdout)


def listed(root: str) -> dict[str, set[str]]:
    """{listing: the CHECKOUT files it lists}, run at `root` (an empty directory)."""
    import_spellings.write_checkout(root, CHECKOUT)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    cases = {}
    for key, code in LISTINGS.items():
        form, _, d = key.partition("-")
        # os.listdir gives names; they are read in the directory it lists
        cases[key] = (HEAD + (f"_DIR = {_join(_DIRS[d])}\n" if form == "listdir" else ""), code)
    ran = _run(root, cases, "tests/test_l.py")
    return {k: {f for f in v if f in CHECKOUT} for k, v in ran.items()}


_TARGETS = {"root": "top.txt", "data": "data/d0.json", "nested": "data/sub/d1.txt"}


def _forms(target: str) -> dict[str, tuple[str, bool]]:
    """{form: (the statement, whether it is evaluable as an expression)} reaching `target`."""
    d, _, base = target.rpartition("/")
    parts = d.split("/") if d else []
    args = ", ".join(map(repr, parts + [base]))
    dotdot = ", ".join(map(repr, ["tests", "..", *parts, base]))
    stem, dot, ext = target.rpartition(".")
    def unread(s: str) -> str:
        """`s` built by a call pysource does not evaluate, holding no constant naming a file."""
        return f"''.join(reversed({s[::-1]!r}))"
    return {
        "dotdot_join": (f"os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', "
                        f"{args})", True),
        "dotdot_chain": ("(pathlib.Path(__file__).parent / '..' / " +
                         " / ".join(map(repr, parts + [base])) + ")", True),
        "dotdot_inside": (f"os.path.join(ROOT, {dotdot})", True),
        "absolute_join": (f"os.path.join(ROOT, 'tests', os.path.join(ROOT, {args}))", True),
        "absolute_chain": (f"(PROOT / 'tests' / pathlib.Path(ROOT, {args}))", True),
        "unread_stem": (f"os.path.join(ROOT, {unread(stem)} + {dot + ext!r})", True),
        "unread_rest": (f"ROOT + {'/' + target[:2]!r} + {unread(target[2:])}", True),
        "fstring": (f"f'{{ROOT}}/{target}'", True),
        "plus": (f"ROOT + '/{target}'", True),
        "shell": (f"subprocess.run(f'{{sys.executable}} -c pass {target}', shell=True)", False),
        "shlex": (f"shlex.split('cat {target} --x')", False),
        "helper_constant": (f"os.path.join(DATA, {', '.join(map(repr, parts[1:] + [base]))})"
                            if parts[:1] == ["data"] else f"os.path.join(DATA, '..', {args})",
                            True),
        "helper_attribute": (f"os.path.join(help0.ROOT, {args})", True),
        "builder_loop": (f"[build(n, {d or '.'!r}) for n in ({base!r},)][0]", False),
        "builder_parametrize": ("build", False),
        "builder_unread": (f"build({unread(base)}, {d or '.'!r})", True),
    }


PATHS = [(t, form) for t in _TARGETS for form in _forms(_TARGETS[t])]


def text(t: str, form: str) -> str:
    """The test file holding spelling `form` of target `t`."""
    target = _TARGETS[t]
    statement, _ = _forms(target)[form]
    d, _, base = target.rpartition("/")
    head = HEAD + "import help0\nfrom help0 import DATA\nfrom conftest import build\n"
    if form == "builder_loop":
        return head + f"for n in ({base!r},):\n    P = build(n, {d or '.'!r})\n"
    if form == "builder_parametrize":
        return head + (f"@pytest.mark.parametrize('name', [{base!r}])\n"
                       f"def test_p(name):\n    build(name, {d or '.'!r})\n")
    return head + f"P = {statement}\n"


def target(t: str) -> str:
    return _TARGETS[t]


def evaluated(root: str) -> dict[tuple[str, str], str]:
    """{(target, form): the checkout path the evaluable spelling builds}, run at `root`."""
    import_spellings.write_checkout(root, CHECKOUT)
    head = HEAD + "import help0\nfrom help0 import DATA\nfrom conftest import build\n"
    cases = {f"{t}|{form}": (head, _forms(_TARGETS[t])[form][0]) for t, form in PATHS
             if _forms(_TARGETS[t])[form][1]}
    ran = _run(root, cases, "tests/test_s.py")
    return {tuple(k.split("|")): v[0] for k, v in ran.items()}      # type: ignore[misc]
