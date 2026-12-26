"""Synthetic checkouts whose dependencies are written as source text, with the selection
brute-force reachability over the drawn edges gives.

`checkout(seed)` returns (files, expected): `files` is {path: text}; `expected` is {path: the
test files a change to it selects}. Each drawn edge is written in a drawn form: an import
spelling; a path form (an `os.path.join` or a pathlib chain from a root, a constant holding
`/`, a base name, a path builder defined in a helper or conftest, imported and called with a
constant, a name assigned once, a zero-argument conftest function imported and called, a
conftest fixture a test requests, a path given to a call of a local function or a method
that has the name of a path builder another file defines, or given, one or two functions
deep, to a call of a name the innermost function binds itself (a def, a parameter, an
assignment, a `for` or `with` target, a lambda parameter) where the module imports a path
builder of that name);
a listing form (`glob.glob` pattern, recursive `glob.glob`, `rglob`, `os.listdir`, `os.walk`
of a directory or of the root); a package import.
Noise that is no edge is written too: directory names and tool stems as dict keys, file names
in docstrings and comments, a path value at conftest's module level.

The rules the expected selection applies: an import runs the module and each enclosing
package's `__init__.py`; a tests/ source naming a swi3s_studio sub-package also selects for the
package's modules, a step not followed further; every test file has conftest and conftest's
import targets, a step not followed further; every path under native/ is the node native/.
"""
from __future__ import annotations

import random

TESTS = [f"tests/test_t{i}.py" for i in range(4)]
HELPERS = ["tests/help0.py", "tests/help1.py"]
TOOLS = ["tools/tool0.py", "tools/tool1.py"]
PACKAGE = ["swi3s_studio/pa.py", "swi3s_studio/pb.py", "swi3s_studio/sub/pc.py"]
INITS = ["swi3s_studio/__init__.py", "swi3s_studio/sub/__init__.py"]
DATA = ["data/d0.json", "data/sub/d1.txt"]
SCRIPT = "tests/run0.sh"
NATIVE = "native/core/n0.cpp"
CONFTEST = "tests/conftest.py"
EVERYTHING_FILES = TESTS + HELPERS + TOOLS + PACKAGE + INITS + DATA + [SCRIPT, NATIVE, CONFTEST]
SOURCES = TESTS + HELPERS + TOOLS + PACKAGE


def _head(path: str) -> str:
    """The imports and the checkout's root, as `ROOT` and `PROOT`, at `path`'s depth."""
    depth = path.count("/") + 1
    return ("import glob, os, pathlib, pytest\nROOT = " + "os.path.dirname(" * depth +
            "os.path.abspath(__file__)" + ")" * depth + "\n"
            f"PROOT = pathlib.Path(__file__).resolve().parents[{depth - 1}]\n")


_LISTINGS = {  # form -> (code, the files it lists)
    "glob": ("glob.glob(os.path.join(ROOT, 'data', '*.json'))", ["data/d0.json"]),
    "rglob": ("(PROOT / 'data').rglob('*.txt')", ["data/sub/d1.txt"]),
    "listdir": ("os.listdir(os.path.join(ROOT, 'swi3s_studio', 'sub'))",
                ["swi3s_studio/sub/__init__.py", "swi3s_studio/sub/pc.py"]),
    "walk": ("os.walk(os.path.join(ROOT, 'native'))", [NATIVE]),
    "glob_recursive": ("glob.glob(os.path.join(ROOT, 'swi3s_studio', '**', '*.py'), "
                       "recursive=True)", PACKAGE + INITS),
    "root_walk": ("os.walk(ROOT)", EVERYTHING_FILES),
}


def _module(path: str) -> str:
    if path.startswith("swi3s_studio/"):
        return path[:-3].replace("/", ".").removesuffix(".__init__")
    return path.rsplit("/", 1)[1][:-3]


def _imported(path: str) -> list[str]:
    """The files an import of the module at `path` runs."""
    out = [path]
    if path.startswith("swi3s_studio/"):
        out.append(INITS[0])
        if "/sub/" in path:
            out.append(INITS[1])
    return out


def _node(path: str) -> str:
    return "native/" if path.startswith("native/") else path


_BINDERS = ["def", "parameter", "assignment", "for", "with", "lambda"]


def _shadowed(name: str, arg: str, depth: int, binder: str) -> str:
    """A call of `name` on `arg` inside `depth` nested functions, the innermost of which binds
    `name` itself by `binder`: a call of that binding, which builds no path."""
    call = f"{name}({arg})"
    lines = {"def": [f"def {name}(p):", "    return open(p).read()", call],
             "parameter": [call],
             "assignment": [f"{name} = open", call],
             "for": [f"for {name} in (open,):", f"    {call}"],
             "with": [f"with open(os.devnull) as {name}:", f"    {call}"],
             "lambda": [f"R = lambda {name}: {call}"]}[binder]
    for level in range(depth, 0, -1):
        params = f"{name}=open" if binder == "parameter" and level == depth else ""
        lines = [f"def g_{name}_{level}({params}):", *("    " + x for x in lines)]
    return "\n".join(lines) + "\n"


def checkout(seed: int) -> tuple[dict[str, str], dict[str, list[str]]]:
    rnd = random.Random(seed)
    code = {f: [_head(f)] for f in SOURCES}
    conftest = [_head(CONFTEST), "NOTES = os.path.join(ROOT, 'data', 'd0.json')\n"]
    edges: dict[str, set[str]] = {f: set() for f in SOURCES}
    terminal: dict[str, set[str]] = {f: set() for f in SOURCES}
    everyone = {CONFTEST}
    n = 0

    def unique() -> str:
        nonlocal n
        n += 1
        return str(n)

    for src in SOURCES:
        code[src].append('"""Reads data/d0.json and tools/tool1.py."""\n# swi3s_studio/pb.py\n'
                         "CFG = {'data': 1, 'tool0': 2, 'sub': 3, 'native': 4}\n")
        for _ in range(rnd.randint(0, 4)):
            kind = rnd.choice(["import", "path", "listing", "package"])
            if kind == "import":
                target = rnd.choice([f for f in TESTS + HELPERS + TOOLS + PACKAGE if f != src])
                mod = _module(target)
                parent, _, last = mod.rpartition(".")
                form = rnd.choice(["import", "later", "from", "script", "dash_m"])
                if form == "from" and not parent:
                    form = "import"
                code[src].append({
                    "import": f"import {mod}\n",
                    "later": f"import os, {mod}\n",
                    "from": f"from {parent} import ({last})\n",
                    "script": f"S{unique()} = '''\n    import {mod}\n    '''\n",
                    "dash_m": f"CMD{unique()} = ['python', '-m', {mod!r}]\n",
                }[form])
                edges[src] |= set(_imported(target))
                if form == "from" and src.startswith("tests/") and parent == "swi3s_studio.sub":
                    terminal[src].add("swi3s_studio/sub/pc.py")
            elif kind == "package":
                code[src].append("import swi3s_studio.sub\n")
                edges[src] |= set(INITS)
                if src.startswith("tests/"):
                    terminal[src].add("swi3s_studio/sub/pc.py")
            elif kind == "listing":
                listed, files = _LISTINGS[rnd.choice(sorted(_LISTINGS))]
                code[src].append(f"L{unique()} = {listed}\n")
                edges[src] |= {_node(f) for f in files}
            else:
                target = rnd.choice([f for f in EVERYTHING_FILES if f not in (src, CONFTEST)])
                d, base = target.rsplit("/", 1)
                k = unique()
                forms = ["join", "chain", "slash", "base", "builder", "once", "zero_arg",
                         "shared_name"]
                form = rnd.choice(forms + (["fixture"] if src in TESTS else []))
                if form == "base" and base == "__init__.py":
                    form = "slash"             # a base name two files share names both
                args = ", ".join(repr(p) for p in d.split("/"))
                if form == "join":
                    code[src].append(f"P{k} = os.path.join(ROOT, {args}, {base!r})\n")
                elif form == "chain":
                    code[src].append(f"P{k} = PROOT / {d!r} / {base!r}\n")
                elif form == "slash":
                    code[src].append(f"P{k} = {target!r}\n")
                elif form == "base":
                    code[src].append(f"P{k} = open({base!r})\n")
                elif form == "once":
                    code[src].append(f"def f{k}():\n    where = os.path.join(ROOT, {args})\n"
                                     f"    return os.path.join(where, {base!r})\n")
                elif form == "builder":
                    home = rnd.choice(HELPERS + [CONFTEST])
                    text = f"def build{k}(name):\n    return os.path.join(ROOT, {args}, name)\n"
                    (conftest if home == CONFTEST else code[home]).append(text)
                    if home != src:
                        code[src].append(f"from {_module(home)} import build{k}\n")
                        edges[src] |= set(_imported(home)) - {CONFTEST}
                    code[src].append(f"P{k} = build{k}({base!r})\n")
                elif form == "zero_arg":
                    conftest.append(f"def where{k}():\n    return os.path.join(ROOT, {args}, "
                                    f"{base!r})\n")
                    code[src].append(f"from conftest import where{k}\nP{k} = where{k}()\n")
                elif form == "shared_name":
                    home = rnd.choice([f for f in HELPERS + TOOLS + PACKAGE + [CONFTEST]
                                       if f != src])
                    text = f"def fetch{k}(name):\n    return os.path.join(ROOT, 'data', name)\n"
                    (conftest if home == CONFTEST else code[home]).append(text)
                    depth = rnd.choice([0, 1, 2])
                    if depth:
                        code[src].append(f"from {_module(home)} import fetch{k}\n")
                        edges[src] |= set(_imported(home)) - {CONFTEST}
                        code[src].append(_shadowed(f"fetch{k}", repr(target), depth,
                                                   rnd.choice(_BINDERS)))
                    else:
                        call = rnd.choice([f"fetch{k}({target!r})", f"fetch{k}(p={target!r})",
                                           f"obj.fetch{k}({target!r})"])
                        if not call.startswith("obj."):
                            code[src].append(f"def fetch{k}(p):\n    return open(p).read()\n")
                        code[src].append(f"R{k} = {call}\n")
                else:
                    conftest.append(f"@pytest.fixture\ndef fx{k}():\n"
                                    f"    return os.path.join(ROOT, {args}, {base!r})\n")
                    code[src].append(f"def test_{k}(fx{k}):\n    pass\n")
                edges[src].add(_node(target))
    for _ in range(rnd.randint(0, 2)):
        target = rnd.choice(HELPERS + PACKAGE)
        conftest.append(f"import {_module(target)}\n")
        everyone |= set(_imported(target))
    tool = rnd.choice(TOOLS)
    files = {f: "".join(parts) for f, parts in code.items()}
    files.update({CONFTEST: "".join(conftest), SCRIPT: f"python {tool}\n", NATIVE: "\n",
                  INITS[0]: "", INITS[1]: "", **{d: "{}\n" for d in DATA}})
    edges[SCRIPT] = {tool}

    def reach(test: str) -> set[str]:
        seen, todo = {test}, [test]
        while todo:
            for x in edges.get(todo.pop(), ()):
                if x not in seen:
                    seen.add(x)
                    todo.append(x)
        return seen | {m for x in seen for m in terminal.get(x, ())} | everyone

    reached = {t: reach(t) for t in TESTS}
    expected = {f: sorted(t for t in TESTS if _node(f) in reached[t]) for f in files}
    expected[CONFTEST] = sorted(TESTS)
    return files, expected
