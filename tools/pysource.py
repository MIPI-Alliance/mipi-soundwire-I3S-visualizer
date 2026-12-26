"""Python source read as structure: the modules a file imports, the paths it builds from
constants and the directories it lists.

    own = namespace(helper_text, "tests/help0.py")       # its path values and path builders
    refs = references(text, path="tests/test_x.py", namespaces={"help0": own})

`references` walks the syntax tree, never the text:
- **modules:** every `import`/`from` name (relative ones resolved against `path`; `from P import
  n` gives P and P.n); the first argument of `import_module` and `setattr`; `X` and
  `X.__main__` after `-m`, in a list, a tuple or a command string; and every name of a *script
  string*, a string or f-string holding `import`, read by the same walk once dedented, each
  f-string field standing as a placeholder name.
- **paths:** every path value outside a listing call's arguments and a builder's body: an
  `os.path.join` or a pathlib `/` chain, a `Path(...)` call, a call of a *path builder*, a
  string built from a constant (an f-string, `+`), a name bound to one of these, and every
  other string constant outside a docstring that holds no glob character (`*`, `?`), with
  each word of one holding blanks (a command string).
- **listings:** (directory, pattern) for `glob`, `rglob` and `iterdir` on a path value, for
  `os.listdir`, `os.walk` and `glob.glob` given one first, and for a command holding
  `ls-files` (the repository root, recursively); a path value holding glob characters is split
  at its first such component. A pattern's `**` is recursive where the call makes it so
  (pathlib, `rglob`, `os.walk`, `recursive=True`), else it is `*`.
- **calls** and **params:** the names a file calls, a name an import binds as the dotted name
  it stands for (`M.n`), and the parameter names of its functions.

A value is evaluated to a POSIX path, normalised (`.` and `..` resolved): `__file__` is the
file's own repository path, anchored at the root and written under `ANCHOR`, which
`dirname`, `parent`, `parents[k]`, `abspath`, `realpath`, `normpath`, `resolve`, `absolute`,
`fspath` and `str` follow; a join's absolute part, anchored or led by `/`, starts the path
again, as Python's does; any other value that is not a constant is a root at the start and
any string after it, `/` included (`*` within its component, or `*/**/*` across several),
so a path whose last part is a variable lists every file below its directory. A scope sees the
names of the scope enclosing it but those it binds itself anywhere in it, as Python does: a
parameter, any assignment, `for`, `with` or `except` target, an import, a def or class. A
name is bound when assigned once in its scope (or an enclosing one) from such a value,
iterated by a `for` over a constant list or tuple, given values by `pytest.mark.parametrize`,
imported by `from M import NAME` or reached as `M.NAME` after `import M`, from a module
`namespaces` holds, or passed in `names`. A value bound to several strings stands for each,
and a conditional expression for both of its branches. f-strings and `+` build
the same way, a field a wildcard unless bound.

A path builder is a function, not a method, one of whose parameters flows into a path value in
its body. It is bound as a name is: defined in the scope, or imported from a module
`namespaces` holds, so a call reaches the builder its own scope binds to the name it calls,
never another file's of the same name. A call of one evaluates the body's path values with
its positional arguments in place of the parameters and the names of the builder's own scope,
a parameter whose argument is not read (not a value above, given by keyword or not given)
standing as any other unknown part does, so no call of a builder whose body builds a path
from the root gives nothing; any other call is no builder call, and its arguments are path
values of their own.
`namespace` gives the names a module scope binds, builders included.

Not read: a module constant reached by a dotted module path (`pkg.mod.NAME`, `mod.NAME` after
`from pkg import mod`) or re-exported through more than one module; a path bound as a class
attribute; a directory given to a call that is no listing (`shutil.copytree`, a command's
argument), which lists none of its files; a listing's directory given by keyword (`root_dir=`,
`path=`, `top=`); the listing calls `os.scandir` and `glob.iglob` (their argument is still a
path value, so a glob in it lists); a load by `__import__`, `run_module`, `importorskip`,
`find_spec`, `mock.patch`, `mock.patch.dict`, `mock.patch.multiple`, `delattr` or
`pkgutil.resolve_name`, a loader's module given by keyword or relative to a package, and `-mX`
as one word; strings built by `str.format` or `%`; `joinpath`, `os.pardir`, `os.curdir`,
`os.sep` and a set literal; a path derived from `__file__` by `with_suffix` or `splitext`; a
glob class `[...]`, whose `[` is a character.

Reading or walking a source raises what Python raises for it: a decoding or syntax error, or,
for nesting deeper than the walk allows, RecursionError or MemoryError.
"""
from __future__ import annotations

import ast
import functools
import itertools
import posixpath
import re
import shlex
import textwrap
import tokenize
from dataclasses import dataclass, field

_JOIN = {"join"}
_PATH_CALLS = {"Path", "PurePath", "PosixPath", "PurePosixPath", "WindowsPath", "PureWindowsPath"}
_SAME = {"abspath", "realpath", "normpath", "resolve", "absolute", "fspath", "str"}
_METHOD_LISTINGS = {"glob", "rglob", "iterdir"}
_FUNCTION_LISTINGS = {"listdir", "walk", "glob"}
_MODULE_LOADERS = {"import_module", "setattr"}         # the module is the first argument
_COMMAND_LISTINGS = {"ls-files"}
_GLOB = set("*?")
ANCHOR = "<root>"
_SCRIPT_DEPTH = 3
_MAX_VALUES = 64
_ANY = ["*", "*/**/*"]      # an unknown part: any string, within a component or across several


@dataclass
class Refs:
    modules: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    listings: set[tuple[str, str]] = field(default_factory=set)
    calls: set[str] = field(default_factory=set)
    params: set[str] = field(default_factory=set)


def read(path: str) -> str:
    """The text of the source file at `path`, decoded as Python decodes it (PEP 263)."""
    with tokenize.open(path) as f:
        return f.read()


@functools.lru_cache(maxsize=None)
def parse(text: str, path: str) -> ast.Module:
    """`text`, the source at repository path `path`, parsed."""
    return ast.parse(text, filename=path)


def _name(call: ast.Call) -> str | None:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None


def _is_str_join(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Constant)


def _is_path_value(n: ast.AST) -> bool:
    return (isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)) or \
        (isinstance(n, ast.Call) and not _is_str_join(n) and
         (_name(n) in _JOIN or _name(n) in _PATH_CALLS))


def _is_text_value(n: ast.AST) -> bool:
    """Whether `n` builds a string from a constant: an f-string, or a `+` with a string
    constant on one side."""
    def text(x):
        return isinstance(x, ast.Constant) and isinstance(x.value, str)
    return isinstance(n, ast.JoinedStr) or \
        isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add) and (
            text(n.left) or text(n.right) or _is_text_value(n.left))


def _parametrized(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[str, ast.expr]]:
    """(parameter, a list of its values) for each name one `parametrize` decorator gives."""
    out = []
    for d in fn.decorator_list:
        if not (isinstance(d, ast.Call) and _name(d) == "parametrize" and len(d.args) >= 2 and
                isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str) and
                isinstance(d.args[1], (ast.List, ast.Tuple))):
            continue
        names = [s.strip() for s in d.args[0].value.split(",") if s.strip()]
        for i, name in enumerate(names):
            values = [e if len(names) == 1 else
                      e.elts[i] if isinstance(e, (ast.Tuple, ast.List)) and len(e.elts) > i
                      else ast.Constant(None) for e in d.args[1].elts]
            out.append((name, ast.List(elts=values)))
    return out


class _Facts:
    """One traversal of a parsed source: its nodes in source order with the scope (module or
    function) each lies in; per scope, every name it binds (Python's rule: a parameter, a
    target, an import, a def or class, an `except` or `match` name, but a name it declares
    `global` or `nonlocal` and a comprehension's own target), how often an assignment, import
    or def binds each, its imports and the functions it defines (a method binds no name);
    which nodes are docstrings or parts of a larger path value."""

    def __init__(self, tree: ast.Module):
        self.nodes: list[tuple[ast.AST, int]] = []
        self.scopes: list[tuple[ast.AST, int]] = [(tree, -1)]       # (scope, enclosing scope)
        self.binds: list[set[str]] = [set()]
        self.counts: list[dict[str, int]] = [{}]
        self.assigned: list[list[tuple[str, ast.expr]]] = [[]]
        self.imports: list[list[tuple[str, str, str | None]]] = [[]]  # (local, module, name)
        self.defs: list[list[tuple[str, int]]] = [[]]                 # (name, its scope)
        self.docstrings: set[int] = set()
        self.parts: set[int] = set()
        self.paths: dict[int, list[ast.expr]] = {}      # a function's own whole path values
        self.valued: set[int] = set()                   # path and text values
        self._shapes: dict[int, tuple[list[str], str | None, list[ast.expr]] | None] = {}
        methods: set[int] = set()
        own_targets: set[int] = set()               # a comprehension's targets bind in it
        declared: list[set[str]] = [set()]          # global and nonlocal names, per scope
        todo: list[tuple[ast.AST, int]] = [(c, 0) for c in reversed(list(
            ast.iter_child_nodes(tree)))]
        while todo:
            n, scope = todo.pop()
            self.nodes.append((n, scope))
            children = list(ast.iter_child_nodes(n))
            path_value, text_value = _is_path_value(n), _is_text_value(n)
            if path_value or text_value:
                self.valued.add(id(n))
            if scope and path_value and id(n) not in self.parts:
                self.paths.setdefault(scope, []).append(n)      # type: ignore[arg-type]
            inner = scope
            bound: list[str] = []
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                self.scopes.append((n, scope))
                for per_scope in (self.counts, self.assigned, self.imports, self.defs):
                    per_scope.append([] if per_scope is not self.counts else {})  # type: ignore
                self.binds.append(set())
                declared.append(set())
                inner = len(self.scopes) - 1
                if not isinstance(n, ast.Lambda):
                    for name, values in _parametrized(n):
                        self.counts[inner][name] = 1
                        self.assigned[inner].append((name, values))
                    if id(n) not in methods:
                        self.defs[scope].append((n.name, inner))
                        bound.append(n.name)
            elif isinstance(n, ast.ClassDef):
                methods.update(id(c) for c in n.body)
                bound.append(n.name)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    self.imports[scope].append((a.asname or a.name, a.name, None))
                    bound.append(a.asname or a.name)
            elif isinstance(n, ast.ImportFrom):
                for a in n.names:
                    self.imports[scope].append((a.asname or a.name, "." * n.level +
                                                (n.module or ""), a.name))
                    bound.append(a.asname or a.name)
            elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
                self.docstrings.add(id(n.value))
            elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
                self.parts.update((id(n.left), id(n.right)))
            elif isinstance(n, ast.Call) and path_value:
                self.parts.update(id(a) for a in n.args)
                if isinstance(n.func, ast.Attribute):
                    self.parts.add(id(n.func.value))
            if text_value:
                self.parts.update(id(c) for c in children)
            if isinstance(n, ast.comprehension):
                own_targets.update(id(x) for x in ast.walk(n.target))
            elif isinstance(n, (ast.Global, ast.Nonlocal)):
                declared[scope].update(n.names)
            elif isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load) and \
                    id(n) not in own_targets:
                self.binds[scope].add(n.id)
            elif isinstance(n, ast.arg):
                self.binds[scope].add(n.arg)
            elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
                self.binds[scope].add(n.name)
            elif isinstance(n, ast.MatchMapping) and n.rest:
                self.binds[scope].add(n.rest)
            targets = n.targets if isinstance(n, ast.Assign) else \
                [n.target] if isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.For)) else []
            bound += [x.id for t in targets for x in ast.walk(t) if isinstance(x, ast.Name)]
            for name in bound:
                self.counts[scope][name] = self.counts[scope].get(name, 0) + 1
                self.binds[scope].add(name)
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and \
                    isinstance(n.targets[0], ast.Name):
                self.assigned[scope].append((n.targets[0].id, n.value))
            elif isinstance(n, ast.For) and isinstance(n.target, ast.Name) and \
                    isinstance(n.iter, (ast.List, ast.Tuple)):
                self.assigned[scope].append((n.target.id, n.iter))
            todo.extend((c, inner) for c in reversed(children))
        for binds, names in zip(self.binds, declared):
            binds -= names

    def envs(self, path: str, namespaces: dict[str, dict[str, object]],
             seed: dict[str, object], scopes: int | None = None) -> list[dict[str, object]]:
        """Per scope (the first `scopes` of them, the module's first), what it inherits from
        `seed` (module scope) or its enclosing scope (`_inherit`), and what it binds exactly
        once: an import of a name
        `namespaces` (module name: its namespace) holds, `import M` binding each `M.NAME`; a
        path builder it defines; a name assigned a path value or several."""
        out: list[dict[str, object]] = []
        for i, (_scope, parent) in enumerate(self.scopes[:scopes]):
            env = _inherit(out[parent] if parent >= 0 else seed, self.binds[i])
            once = {name for name, k in self.counts[i].items() if k == 1}
            for local, module, name in self.imports[i]:
                if local in once:
                    held = namespaces.get(_absolute(path, module), {})
                    if name is None:
                        env.update((f"{local}.{k}", v) for k, v in held.items())
                    elif name in held:
                        env[local] = held[name]
            for name, scope in self.defs[i]:
                builder = self.builder(scope, env)
                if name in once and builder is not None:
                    env[name] = builder
            for name, value in self.assigned[i]:
                if name in once:
                    v = _value(value, env)
                    if isinstance(v, frozenset) or isinstance(v, str) and v:
                        env[name] = v
            out.append(env)
        return out

    def aliases(self, path: str) -> list[dict[str, str]]:
        """Per scope, the dotted name each name its imports (or, by `_inherit`, an enclosing
        scope's) bind stands for: `M` for `import M as n`, `M.x` for `from M import x as n`."""
        out: list[dict[str, str]] = []
        for i, (_scope, parent) in enumerate(self.scopes):
            own = _inherit(out[parent], self.binds[i]) if parent >= 0 else {}
            for local, module, name in self.imports[i]:
                own[local] = _absolute(path, module) + (f".{name}" if name else "")
            out.append(own)
        return out

    def builder(self, scope: int, home: dict[str, object]) -> _Builder | None:
        """The function of `scope` as a path builder whose body sees `home`, or None when no
        parameter of it flows into a path value in its body."""
        if scope not in self._shapes:
            fn = self.scopes[scope][0]
            assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            params = [a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs]
            star = fn.args.vararg.arg if fn.args.vararg else None
            names = set(params) | ({star} if star else set())
            using = [e for e in self.paths.get(scope, ())
                     if any(isinstance(x, ast.Name) and x.id in names for x in ast.walk(e))]
            self._shapes[scope] = (params, star, using) if using else None
        shape = self._shapes[scope]
        return _Builder(*shape, home) if shape else None


def _inherit(outer: dict, binds: set[str]) -> dict:
    """The names a scope sees from `outer`, its enclosing scope's (or the seed): all but those
    it binds itself, anywhere in it, `M.n` going with `M`."""
    return {k: v for k, v in outer.items() if k.split(".", 1)[0] not in binds}


@dataclass(eq=False)
class _Builder:
    """A path builder (module docstring): its parameters, its *args name, the path values of
    its body using a parameter, and the names its body sees."""
    params: list[str]
    star: str | None
    exprs: list[ast.expr]
    home: dict[str, object]


@functools.lru_cache(maxsize=None)
def _facts(text: str, path: str) -> _Facts:
    return _Facts(parse(text, path))


def namespace(text: str, path: str,
              namespaces: dict[str, dict[str, object]] | None = None) -> dict[str, object]:
    """The names the module scope of source `text` (at repository path `path`) binds to a
    path value or a path builder, its imports read from `namespaces` (module name: its
    namespace)."""
    return _facts(text, path).envs(path, namespaces or {}, _seed(path), scopes=1)[0]


class _Unknown:
    pass


_UNKNOWN = _Unknown()


def anchored(v: str) -> bool:
    """Whether path value `v` is anchored at the repository root."""
    return v == ANCHOR or v.startswith(ANCHOR + "/")


def _norm(v: str) -> str:
    """`v` with `.`, `..` and repeated `/` resolved; `ANCHOR` kept at its start, a `..` above
    it or above an unknown root dropped."""
    out: list[str] = []
    for p in v.split("/")[1:] if anchored(v) else v.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if out:
                out.pop()
            continue
        out.append(p)
    s = "/".join(out)
    return (ANCHOR + "/" + s if s else ANCHOR) if anchored(v) else \
        ("/" + s if v.startswith("/") else s)


def _strings(v) -> set[str]:
    return {v} if isinstance(v, str) else set(v) if isinstance(v, frozenset) else set()


def _options(v) -> list[str] | None:
    """The strings value `v` stands for; None when it is unknown (or a bare root)."""
    if isinstance(v, frozenset):
        return sorted(v) or None
    return [v] if isinstance(v, str) and v else None


def _combine(parts: list, sep: str):
    """Values `parts` joined by `sep` (module docstring): an unknown part is a root at the
    start and `_ANY` after it; for string concatenation (`sep` ""), a leading unknown part is a
    root only before a `/`; for a path join (`sep` "/"), an absolute part, anchored or led by
    `/`, starts the path again. A value standing for several strings gives each."""
    known = [_options(p) for p in parts]
    if sep == "" and not any(k for k in known):
        return _UNKNOWN
    pieces: list[list[str]] = []
    for i, k in enumerate(known):
        if k is not None:
            pieces.append(k)
        elif any(pieces):
            pieces.append(_ANY)
        elif sep == "" and not (i + 1 < len(known) and known[i + 1] and
                                all(s.startswith("/") for s in known[i + 1])):
            pieces.append(_ANY)
    out = set()
    for combo in itertools.islice(itertools.product(*pieces), _MAX_VALUES):
        if sep:
            start = max((i for i, c in enumerate(combo) if anchored(c) or c.startswith("/")),
                        default=0)
            out.add(sep.join(c for c in combo[start:] if c))
        else:
            out.add("".join(combo))
    if not out:
        return ""
    return next(iter(out)) if len(out) == 1 else frozenset(out)


def _up(v, levels: int):
    """`v` with `levels` trailing parts removed when anchored at the root, else a root."""
    out = set()
    for s in _strings(v):
        if anchored(s):
            s = _norm(s)
            for _ in range(levels):
                s = posixpath.dirname(s) if s != ANCHOR else s
            out.add(s)
    if not out:
        return ""
    return next(iter(out)) if len(out) == 1 else frozenset(out)


def _value(n: ast.AST, env: dict[str, object], depth: int = 0):
    """The value of `n` as a path (module docstring): a POSIX string, a frozenset of them
    when it stands for several, "" for a bare unknown root, or _UNKNOWN."""
    if depth > 12:
        return _UNKNOWN

    def rec(x):
        return _value(x, env, depth + 1)
    if isinstance(n, ast.Constant):
        return n.value if isinstance(n.value, str) else _UNKNOWN
    if isinstance(n, ast.Name):
        return env.get(n.id, "")
    if isinstance(n, ast.Starred):
        return rec(n.value)
    if isinstance(n, (ast.List, ast.Tuple, ast.IfExp)):
        values = [rec(e) for e in ((n.body, n.orelse) if isinstance(n, ast.IfExp) else n.elts)]
        if not values or not all(isinstance(v, (str, frozenset)) and v for v in values):
            return _UNKNOWN
        return frozenset(s for v in values for s in _strings(v))
    if isinstance(n, ast.JoinedStr):
        return _combine([v.value if isinstance(v, ast.Constant) else rec(v.value)
                         for v in n.values], "")
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
        return _combine([rec(n.left), rec(n.right)], "/")
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
        return _combine([rec(n.left), rec(n.right)], "")
    if isinstance(n, ast.Attribute):
        if n.attr == "parent":
            return _up(rec(n.value), 1)
        if isinstance(n.value, ast.Name) and f"{n.value.id}.{n.attr}" in env:
            return env[f"{n.value.id}.{n.attr}"]
        return _UNKNOWN
    if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute) and \
            n.value.attr == "parents" and isinstance(n.slice, ast.Constant) and \
            isinstance(n.slice.value, int):
        return _up(rec(n.value.value), n.slice.value + 1)
    if not isinstance(n, ast.Call):
        return _UNKNOWN
    f = _name(n)
    receiver = n.func.value if isinstance(n.func, ast.Attribute) else None
    if f in _JOIN and not _is_str_join(n):
        return _combine([rec(a) for a in n.args], "/")
    if f in _PATH_CALLS:
        return _combine([rec(a) for a in n.args], "/")
    if f in _SAME:
        target = n.args[0] if n.args else receiver
        return rec(target) if target is not None else _UNKNOWN
    if f == "dirname" and n.args:
        return _up(rec(n.args[0]), 1)
    builder = _callee(n, env)
    if builder is not None:
        return _built(n, builder, rec, depth)
    return _UNKNOWN


def _callee(n: ast.Call, env: dict[str, object]) -> _Builder | None:
    """The path builder call `n` names in `env`, by a name or `M.name`, or None."""
    f = n.func
    key = f.id if isinstance(f, ast.Name) else f"{f.value.id}.{f.attr}" \
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
    found = env.get(key) if key else None
    return found if isinstance(found, _Builder) else None


def _built(n: ast.Call, builder: _Builder, rec, depth: int):
    """The values of builder call `n`, its arguments by position, its body seeing the
    builder's own scope; a parameter the call does not give by position is a root."""
    out: set[str] = set()
    params, star = builder.params, builder.star
    given: dict[str, object] = dict(zip(params, (rec(a) for a in n.args)))
    options = {k: o for k, v in given.items() if (o := _options(v)) is not None}
    rest = [rec(a) for a in n.args[len(params):]] if star else []
    unbound = dict.fromkeys(params + ([star] if star else []), "")
    for combo in itertools.islice(itertools.product(*options.values()), _MAX_VALUES):
        bound: dict[str, object] = {**builder.home, **unbound, **dict(zip(options, combo))}
        if star:
            joined = _combine(rest, "/")
            bound[star] = joined if isinstance(joined, (str, frozenset)) else ""
        for x in builder.exprs:
            out |= {s for s in _strings(_value(x, bound, depth + 1)) if s}
    return frozenset(out) if out else _UNKNOWN


def _absolute(path: str, module: str) -> str:
    """Module `module` as named in the file at `path`, a leading `.` resolved against it."""
    level = len(module) - len(module.lstrip("."))
    return _relative(path, level, module[level:] or None) if level else module


def _relative(path: str, level: int, module: str | None) -> str:
    package = path[:-3].replace("/", ".").split(".")[:-1]
    base = package[: len(package) - level + 1]
    return ".".join(base + ([module] if module else []))


def _listing(directory: str, pattern: str, recursive: bool) -> tuple[str, str]:
    """(directory, pattern) of a listing of `directory` (which may hold glob characters)
    by `pattern`; `**` stays recursive only when `recursive` is set."""
    whole = _norm(f"{directory}/{pattern}" if directory else pattern).strip("/")
    parts = whole.split("/")
    i = next((k for k, p in enumerate(parts) if _GLOB & set(p)), len(parts))
    rest = [p if recursive or p != "**" else "*" for p in parts[i:]] or ["*"]
    return "/".join(parts[:i]), "/".join(rest)


@functools.lru_cache(maxsize=None)
def glob_regex(pattern: str) -> re.Pattern:
    """The paths below a listed directory that glob `pattern` matches: `*` and `?` within one
    component, a `**` component any number of directories; any other character itself."""
    out = []
    parts = pattern.split("/")
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        if p == "**":
            out.append(".*" if last else "(?:[^/]*/)*")
            continue
        j, rx = 0, ""
        while j < len(p):
            c = p[j]
            if c == "*":
                rx += "[^/]*"
            elif c == "?":
                rx += "[^/]"
            else:
                rx += re.escape(c)
            j += 1
        out.append(rx + ("" if last else "/"))
    return re.compile("".join(out))


def _command_refs(words: list[str], refs: Refs) -> None:
    """The modules after `-m` among `words`, and a listing for `ls-files`."""
    for i, w in enumerate(words):
        name = words[i + 1] if w == "-m" and i + 1 < len(words) else ""
        if name.replace(".", "").replace("_", "a").isalnum() and name[:1].isalpha() or \
                name[:1] == "_":
            refs.modules.update((name, name + ".__main__"))
        if w in _COMMAND_LISTINGS:
            refs.listings.add((ANCHOR, "**/*"))


def _seed(path: str, names: dict[str, object] | None = None) -> dict[str, object]:
    return {"__file__": f"{ANCHOR}/{path}", **(names or {})}


def references(text: str, *, path: str,
               namespaces: dict[str, dict[str, object]] | None = None,
               names: dict[str, object] | None = None) -> Refs:
    """What source `text` (the file at repository path `path`) references (module docstring);
    `namespaces` maps a module name to the names its scope binds, `names` binds more."""
    refs = Refs()
    _read_refs(_facts(text, path), path, namespaces or {}, refs, 0, _seed(path, names))
    return refs


def _arguments(facts: _Facts, envs: list[dict[str, object]]) -> set[int]:
    """The ids of the arguments of builder and listing calls, whose values those calls read."""
    out = set()
    for n, scope in facts.nodes:
        if isinstance(n, ast.Call) and (_callee(n, envs[scope]) or _listing_kind(n)):
            out |= {id(a) for a in n.args} | {id(k.value) for k in n.keywords}
    return out


def _listing_kind(n: ast.Call) -> str | None:
    """"method" for a listing called on a path value, "function" for one given a path value,
    else None."""
    f = _name(n)
    module_form = isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) \
        and n.func.value.id in ("os", "glob")
    if f in _METHOD_LISTINGS and isinstance(n.func, ast.Attribute) and not module_form:
        return "method"
    if f in _FUNCTION_LISTINGS and (module_form or isinstance(n.func, ast.Name)):
        return "function"
    return None


_PARAMETER = "<parameter>"


def _templates(facts: _Facts, envs: list[dict[str, object]]) -> set[int]:
    """The ids of path values holding, after a known part, a parameter of their function that
    nothing binds: a path builder's body, whose values its calls give. A parameter at the
    start is a root."""
    out = set()
    for n, scope in facts.nodes:
        fn = facts.scopes[scope][0]
        if scope and isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                id(n) in facts.valued and _is_path_value(n) and id(n) not in facts.parts:
            free = {a.arg for a in fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs} | \
                ({fn.args.vararg.arg} if fn.args.vararg else set())
            free -= envs[scope].keys()
            if not any(isinstance(x, ast.Name) and x.id in free for x in ast.walk(n)):
                continue
            marked = _value(n, {**envs[scope], **dict.fromkeys(free, _PARAMETER)})
            if any(_PARAMETER in s.removeprefix(_PARAMETER) for s in _strings(marked)):
                out.add(id(n))
    return out


def _record(v, refs: Refs) -> None:
    for s in _strings(v):
        if "\n" in s:
            continue                                # a script, not a path
        s = _norm(s)
        if _GLOB & set(s):
            refs.listings.add(_listing(s, "", True))
        elif s.strip("/"):
            refs.paths.add(s)


def _read_refs(facts: _Facts, path: str, namespaces: dict[str, dict[str, object]],
               refs: Refs, depth: int, seed: dict[str, object]) -> None:
    envs = facts.envs(path, namespaces, seed)
    aliases = facts.aliases(path)
    arguments = _arguments(facts, envs) | _templates(facts, envs)
    for n, scope in facts.nodes:
        env = envs[scope]
        if isinstance(n, ast.Import):
            refs.modules.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            base = _relative(path, n.level, n.module) if n.level else (n.module or "")
            refs.modules.add(base)
            refs.modules.update(f"{base}.{a.name}" for a in n.names if a.name != "*")
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            refs.params.update(a.arg for a in n.args.posonlyargs + n.args.args
                               + n.args.kwonlyargs)
        elif isinstance(n, (ast.List, ast.Tuple)):
            words = [_options(_value(e, env)) or ["_"] for e in n.elts]
            for combo in itertools.islice(itertools.product(*words), _MAX_VALUES):
                _command_refs(list(combo), refs)
        elif isinstance(n, ast.Call):
            _call(n, env, aliases[scope], refs)
        if id(n) not in facts.parts and id(n) not in arguments and \
                (id(n) in facts.valued or
                 isinstance(n, ast.Call) and _callee(n, env)):
            _record(_value(n, env), refs)
        script = _script_text(n)
        if script is None or id(n) in facts.docstrings:
            continue
        if isinstance(n, ast.Constant) and not _GLOB & set(script) and script.strip() and \
                id(n) not in facts.parts and id(n) not in arguments:
            refs.paths.add(_norm(script) or script)
        if any(c.isspace() for c in script.strip()):
            try:
                words = shlex.split(script)
            except ValueError:
                words = script.split()
            _command_refs(words, refs)
            for w in words:
                if "_x_" not in w and (_GLOB & set(w) and "/" in w or not _GLOB & set(w)):
                    _record(w, refs)
        if "import" in script and depth < _SCRIPT_DEPTH:
            try:
                inner = _Facts(ast.parse(textwrap.dedent(script)))
            except (SyntaxError, ValueError):       # a string that is not a script
                continue
            _read_refs(inner, path, namespaces, refs, depth + 1, seed)


def _script_text(n: ast.AST) -> str | None:
    if isinstance(n, ast.Constant) and isinstance(n.value, str):
        return n.value
    if isinstance(n, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "_x_" for v in n.values)
    return None


def _qualified(f: ast.expr, aliases: dict[str, str]) -> str:
    """The name a call of `f` calls: `n` or `n.attr`, `n` read through `aliases`; else the
    attribute's name."""
    if isinstance(f, ast.Name):
        return aliases.get(f.id, f.id)
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
        return f"{aliases.get(f.value.id, f.value.id)}.{f.attr}"
    return f.attr if isinstance(f, ast.Attribute) else ""


def _call(n: ast.Call, env: dict[str, object], aliases: dict[str, str], refs: Refs) -> None:
    f = _name(n)
    if f is None:
        return
    refs.calls.add(_qualified(n.func, aliases))
    if f in _MODULE_LOADERS and n.args:
        refs.modules.update(_strings(_value(n.args[0], env)))
    kind = _listing_kind(n)
    if kind is None:
        return
    first = n.args[0] if n.args else None
    if kind == "method":
        assert isinstance(n.func, ast.Attribute)
        patterns = _strings(_value(first, env)) if first is not None else {"*"}
        if f == "iterdir":
            patterns, recursive = {"*"}, False
        else:
            patterns = patterns or {"**/*"}
            recursive = True
            if f == "rglob":
                patterns = {"**/" + p for p in patterns}
        directories = _value(n.func.value, env)
    else:
        if first is None:
            return
        recursive = f == "walk" or any(
            k.arg == "recursive" and isinstance(k.value, ast.Constant) and k.value.value
            for k in n.keywords)
        patterns = {"**/*" if f == "walk" else "*" if f in ("listdir", "scandir") else ""}
        directories = _value(first, env)
    for d in (d for d in _strings(directories) if "\n" not in d):
        for p in patterns:
            if p or _GLOB & set(d):
                refs.listings.add(_listing(d, p, recursive))
            else:
                _record(d, refs)                    # glob.glob of a path holding no glob
