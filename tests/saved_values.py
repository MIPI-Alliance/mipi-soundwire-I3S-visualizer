"""The values a saved document holds, followed through the package's syntax trees: the sites
that read one by a rule `swi3s_studio.untrusted` or `swi3s_studio.paths` owns.

A saved value is
- the result of `json.load`, `json.loads`, or the first of `untrusted.loads`'s pair;
- an attribute a saved-document class hands over unread (`handed_off`), read on a name the
  function knows holds that class: by its annotation, a callee's return annotation, or as an
  entry of a list of that class;
- an entry, key or element of a saved container, either operand of `x or y`, and either
  branch of `x if c else y`;
- a parameter that some call in the package passes a saved value.

`isinstance` narrows a name, as does a `match` class pattern: to `str` or `bytes`, the value
is saved text, whose truthiness reads safely but whose number or path does not; to other
scalar types, it is no longer saved; to container types, its truthiness reads safely and its
entries stay saved. A string method that gives a string (`strip`, `lower`, ...) and `str()`
give saved text of a saved value, and one that gives a list of strings (`split`, `rsplit`,
`splitlines`, `partition`, `rpartition`) a saved list. Any other call returns an unsaved
value, so a reader
(`untrusted.whole`, `paths.resolve_saved`) ends the chain.

A name is bound by an assignment, a `for`, `with` or `except` target, an assignment
expression (`:=`) in a test, and a `match` capture. A path value is a call of a pathlib class,
a `/` with one on its left, a path method (`_PATH_METHODS`) called on one, or a name or
parameter (annotated `Path`) holding one; `/` or `/=` joining one and a saved value, or a
path method of one given a saved value, is a path rule.

A call resolves by name: to a function of the module or one it imports, a function nested in
the caller, a method of the caller's own class or of a named class, or a method whose name
the package defines once.

Out of scope, stated as limits: a lambda's parameters and a callable passed as an argument;
a saved value stored on an attribute other than `handed_off`, and one a helper returns (its
return value is followed only through a return annotation naming a `handed_off` class); a
path value held on an attribute or returned by a call; the result of arithmetic on a saved
value; a parameter filled from a starred argument; settings stores and CSV cells, which no
JSON parse produces; a saved value read through an f-string (`int(f'{v}')`); a name an
assignment expression binds inside a comprehension, read after it; an expression nested deeper than the interpreter's recursion limit lets
this module's recursive evaluator follow, which raises RecursionError (pydefs reads any
depth).
"""
from __future__ import annotations

import ast
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "tools"))
import pydefs  # noqa: E402

CLEAN, CONTAINER, VALUE = 0, 1, 2       # unsaved; a saved list or mapping; any saved value
KEYED = "keyed"                         # a mapping whose keys were read and values were not
TEXT = "text"                           # a saved value known to be a string
_PAIR = "pair"                          # untrusted.loads's (value, repeats)
_KEYED_ITEMS = "keyed items"            # KEYED.items(): (read key, saved value) pairs
_PAIR_KV = "key, value"                 # one of KEYED.items(): unpacks as (CLEAN, VALUE)


@dataclass(frozen=True)
class Obj:
    """A name holding an instance of a saved-document class, or (`many`) a list of them."""
    cls: str
    many: bool = False


Level = Union[int, str, Obj]

_SCALARS = {"int", "float", "str", "bool", "bytes", "complex", "Number", "Real", "Integral"}
_STRINGS = {"str", "bytes"}
_CONTAINERS = {"list", "dict", "tuple", "set", "frozenset", "Mapping", "Sequence",
               "MutableMapping", "Parsed"}
_ENTRY = {"get": VALUE, "pop": VALUE, "setdefault": VALUE, "values": CONTAINER,
          "items": CONTAINER, "keys": CONTAINER, "copy": CONTAINER}
_WRAPS = {"dict", "list", "tuple", "sorted", "reversed", "enumerate", "zip", "filter", "set",
          "frozenset", "iter"}
# Calls that read a number from their first argument, and `bool`, which reads its truth.
_READS = {"int", "float", "bool", "round", "math.floor", "math.ceil", "math.trunc",
          "operator.index"}
# String methods that give a string: on a saved value, their result is saved text.
_TEXT_METHODS = {"strip", "lstrip", "rstrip", "lower", "upper", "casefold", "title",
                 "replace", "removeprefix", "removesuffix", "zfill", "expandtabs", "format",
                 "encode", "decode", "translate", "center", "ljust", "rjust"}
_PATH_MODULES = ("os.path.", "ntpath.", "posixpath.")
# os.path functions that only ask the file system about a name; every other one applies a
# system's rules to the name itself.
_FS_QUERIES = {"exists", "lexists", "isfile", "isdir", "islink", "ismount", "getsize",
               "getmtime", "getatime", "getctime", "samefile", "sameopenfile", "samestat",
               "expanduser", "expandvars", "supports_unicode_filenames"}
_PATH_CLASSES = {"pathlib.Path", "pathlib.PurePath", "pathlib.PureWindowsPath",
                 "pathlib.PurePosixPath", "pathlib.WindowsPath", "pathlib.PosixPath"}
_PATH_NAMES = {c.rsplit(".", 1)[-1] for c in _PATH_CLASSES}
# Path methods that apply a system's rules to their arguments and give a path.
_PATH_METHODS = {"joinpath", "with_name", "with_stem", "with_suffix", "relative_to"}
# String methods that give a list of strings: on a saved value, their result is a saved list.
_SPLITS = {"split", "rsplit", "splitlines", "partition", "rpartition"}
_TERMINAL = (ast.Return, ast.Raise, ast.Continue, ast.Break)


@dataclass(frozen=True)
class Site:
    """A read of a saved value: `kind` is "json" (a parse outside untrusted), "int", "float",
    "bool" or "truth" (a number or truthiness read), or the path rule applied ("os.path.join",
    "pathlib.Path")."""
    path: str
    func: str
    kind: str
    line: int


def _join(a: Level, b: Level) -> Level:
    if a == b:
        return a
    if a == CLEAN:
        return b
    if b == CLEAN:
        return a
    if isinstance(a, (str, Obj)) or isinstance(b, (str, Obj)):
        return VALUE
    return max(a, b)                     # type: ignore[type-var]


def _element(v: Level) -> Level:
    if isinstance(v, Obj):
        return Obj(v.cls) if v.many else CLEAN
    if v == _KEYED_ITEMS:
        return _PAIR_KV
    return VALUE if v in (CONTAINER, VALUE) else CLEAN


def _join_env(envs: Iterable[Optional[dict]]) -> Optional[dict]:
    out: Optional[dict] = None
    for e in envs:
        if e is None:
            continue
        if out is None:
            out = dict(e)
            continue
        for k in set(out) | set(e):
            out[k] = _join(out.get(k, CLEAN), e.get(k, CLEAN))
    return out


def _ends(body: List[ast.stmt]) -> bool:
    if not body:
        return False
    last = body[-1]
    if isinstance(last, _TERMINAL):
        return True
    return isinstance(last, ast.If) and _ends(last.body) and _ends(last.orelse)


@dataclass
class _Func:
    key: Tuple[str, str]                 # (module path, qualified name)
    node: Union[ast.FunctionDef, ast.AsyncFunctionDef]
    module: "_Module"
    cls: Optional[str]                   # the enclosing class's dotted name
    kind: str                            # "function", "method", "classmethod", "staticmethod"
    params: List[str]
    local_defs: Dict[str, Tuple[str, str]]


class _Module:
    def __init__(self, rel: str, dotted: str, tree: ast.Module) -> None:
        self.rel, self.dotted, self.tree = rel, dotted, tree
        self.names: Dict[str, str] = {}  # a module-level name -> its dotted target


class Package:
    """The modules under `root` (the package directory), read once; `sites()` follows saved
    values through them.

    `handed_off` maps a class's name to {attribute: CONTAINER, KEYED, VALUE, or the class name
    of a list's entries}. `receives` maps a function, "path::qualified name", to the
    parameters it is handed a saved value in through a structure the walk does not follow.
    `own_text` names the functions whose JSON parse reads text the package itself wrote or
    ships: it is not a saved value. `skip` names the modules not read."""

    def __init__(self, root: Path, handed_off: Dict[str, Dict[str, Union[int, str]]],
                 receives: Optional[Dict[str, List[str]]] = None, own_text: Iterable[str] = (),
                 skip: Iterable[str] = ()) -> None:
        self.root, self.handed_off, self.skip = root, handed_off, set(skip)
        self.own_text = set(own_text)
        self.modules: Dict[str, _Module] = {}
        self.funcs: Dict[Tuple[str, str], _Func] = {}
        self.symbols: Dict[str, Union[Tuple[str, str], str]] = {}   # dotted -> func key | "class"
        self.methods: Dict[str, List[Tuple[str, str]]] = {}
        self.class_methods: Dict[str, Dict[str, Tuple[str, str]]] = {}
        self.params: Dict[Tuple[str, str], Dict[str, Level]] = {}
        self.closure: Dict[Tuple[str, str], dict] = {}
        pkg = root.name
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(root).as_posix()
            if rel in self.skip:
                continue
            parts = [pkg] + rel[:-3].split("/")
            if parts[-1] == "__init__":
                parts.pop()
            m = _Module(rel, ".".join(parts), ast.parse(p.read_text(encoding="utf-8")))
            self.modules[m.dotted] = m
        for m in self.modules.values():
            self._index(m)
        for where, names in (receives or {}).items():
            rel, qual = where.split("::")
            assert (rel, qual) in self.funcs, f"{where}: no such function"
            for n in names:
                assert n in self.funcs[rel, qual].params, f"{where}: no parameter {n}"
                self.bind((rel, qual), n, VALUE)

    # ------------------------------------------------------------------ indexing
    def _absolute(self, m: _Module, level: int, module: Optional[str]) -> str:
        if not level:
            return module or ""
        base = m.dotted.split(".")
        if not m.rel.endswith("__init__.py"):
            base = base[:-1]
        base = base[:len(base) - level + 1]
        return ".".join(base + ([module] if module else []))

    def _imports(self, m: _Module, node: ast.stmt, into: Dict[str, str]) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    into[a.asname] = a.name
                else:
                    into[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = self._absolute(m, node.level, node.module)
            for a in node.names:
                into[a.asname or a.name] = f"{base}.{a.name}"

    def _index(self, m: _Module) -> None:
        for node in m.tree.body:
            self._imports(m, node, m.names)
            if isinstance(node, (ast.If, ast.Try)):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        self._imports(m, sub, m.names)
        own: Dict[int, _Func] = {}
        for d in pydefs.defs(m.tree):
            node, parent = d.node, d.parent
            dotted = f"{m.dotted}.{d.qual}"
            cls = f"{m.dotted}.{parent.qual}" if parent and not parent.is_function else None
            if isinstance(node, ast.ClassDef):
                if parent is None:
                    m.names.setdefault(node.name, dotted)
                self.symbols[dotted] = "class"
                self.class_methods.setdefault(dotted, {})
                continue
            decos = {ast.unparse(x) for x in node.decorator_list}
            kind = ("function" if cls is None else "classmethod" if "classmethod" in decos
                    else "staticmethod" if "staticmethod" in decos else "method")
            a = node.args
            params = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
            f = _Func((m.rel, d.qual), node, m, cls, kind, params, {})
            own[id(node)] = f
            self.funcs[f.key] = f
            if parent is not None and parent.is_function:
                own[id(parent.node)].local_defs[node.name] = f.key
            elif cls is None:
                m.names.setdefault(node.name, dotted)
                self.symbols[dotted] = f.key
            else:
                self.class_methods[cls][node.name] = f.key
                self.symbols[f"{cls}.{node.name}"] = f.key
                self.methods.setdefault(node.name, []).append(f.key)

    # ------------------------------------------------------------------ running
    def sites(self) -> List[Site]:
        """Every read of a saved value, in path and line order."""
        work = list(self.funcs)
        while work:
            changed = set()
            for key in work:
                changed |= _Scan(self, self.funcs[key], record=None).run()
            work = sorted(changed)
        found: List[Site] = []
        for key in self.funcs:
            _Scan(self, self.funcs[key], record=found).run()
        return sorted(set(found), key=lambda s: (s.path, s.line, s.kind))

    def bind(self, key: Tuple[str, str], name: str, level: Level) -> bool:
        cur = self.params.setdefault(key, {})
        new = _join(cur.get(name, CLEAN), level)
        if new != cur.get(name, CLEAN):
            cur[name] = new
            return True
        return False

    def enclose(self, key: Tuple[str, str], env: dict) -> bool:
        cur = self.closure.get(key)
        new = _join_env([cur, env])
        if new != cur:
            self.closure[key] = new or {}
            return True
        return False


class _Scan:
    """One function, read statement by statement with each name's level."""

    def __init__(self, pkg: Package, func: _Func, record: Optional[List[Site]]) -> None:
        self.pkg, self.func, self.record = pkg, func, record
        self.local_names: Dict[str, str] = {}
        self.tests: Dict[str, ast.expr] = {}  # a name bound to a test, for `if name:`
        self.path_names: set = set()          # names bound to a path value
        self.changed: set = set()

    # ------------------------------------------------------------------ names
    def dotted(self, e: ast.expr) -> Optional[str]:
        """The dotted name `e` spells, through the module's and the function's imports."""
        if isinstance(e, ast.Name):
            return self.local_names.get(e.id) or self.func.module.names.get(e.id) or (
                e.id if e.id in ("int", "float", "bool", "isinstance", "type") or
                e.id in _WRAPS or e.id in ("next", "round", "any", "all", "str") else None)
        if isinstance(e, ast.Attribute):
            base = self.dotted(e.value)
            return f"{base}.{e.attr}" if base else None
        return None

    def note(self, kind: str, node: ast.AST) -> None:
        if self.record is not None:
            self.record.append(Site(self.func.module.rel, self.func.key[1], kind,
                                    node.lineno))   # type: ignore[attr-defined]

    def callees(self, func: ast.expr, env: dict) -> List[Tuple[Tuple[str, str], int]]:
        """The package functions `func` may name, each with how many leading parameters the
        call fills implicitly."""
        pkg = self.pkg
        if isinstance(func, ast.Name) and func.id in self.func.local_defs:
            return [(self.func.local_defs[func.id], 0)]
        d = self.dotted(func)
        if d in pkg.symbols:
            target = pkg.symbols[d]
            if target == "class":
                init = pkg.class_methods.get(d, {}).get("__init__")
                return [(init, 1)] if init else []
            f = pkg.funcs[target]           # type: ignore[index]
            return [(f.key, 1 if f.kind == "classmethod" else 0)]
        if not isinstance(func, ast.Attribute):
            return []
        recv = func.value
        if isinstance(recv, ast.Name) and recv.id in ("self", "cls") and self.func.cls:
            own = pkg.class_methods.get(self.func.cls, {}).get(func.attr)
            if own:
                return [(own, self._skip(own))]
        if self.dotted(recv) in pkg.symbols:
            return []
        keys = pkg.methods.get(func.attr, [])
        return [(keys[0], self._skip(keys[0]))] if len(keys) == 1 else []

    def _skip(self, key: Tuple[str, str]) -> int:
        return 0 if self.pkg.funcs[key].kind == "staticmethod" else 1

    # ------------------------------------------------------------------ statements
    def run(self) -> set:
        f = self.func
        env: dict = dict(self.pkg.closure.get(f.key, {}))
        a = f.node.args
        for arg in a.posonlyargs + a.args + a.kwonlyargs:
            env[arg.arg] = self.pkg.params.get(f.key, {}).get(arg.arg, CLEAN)
            ann = ast.unparse(arg.annotation).strip("'\"") if arg.annotation else ""
            if ann in self.pkg.handed_off:
                env[arg.arg] = Obj(ann)
            if ann.rsplit(".", 1)[-1] in _PATH_NAMES:
                self.path_names.add(arg.arg)
        for arg in (a.vararg, a.kwarg):
            if arg is not None:
                env[arg.arg] = CLEAN
        self.block(f.node.body, env)
        return self.changed

    def block(self, body: List[ast.stmt], env: Optional[dict]) -> Optional[dict]:
        for s in body:
            if env is None:
                return None
            env = self.stmt(s, env)
        return env

    def stmt(self, s: ast.stmt, env: dict) -> Optional[dict]:
        if isinstance(s, ast.AugAssign) and isinstance(s.op, ast.Div) and \
                self.is_path(s.target):
            if self.expr(s.value, env) in (VALUE, TEXT):
                self.note("pathlib.Path /", s)
            return env                           # the name still holds a path
        if isinstance(s, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = self.expr(s.value, env) if s.value is not None else CLEAN
            targets = s.targets if isinstance(s, ast.Assign) else [s.target]
            for t in targets:
                if isinstance(s, ast.AugAssign) and isinstance(t, ast.Name):
                    value = _join(env.get(t.id, CLEAN), value)
                self.assign(t, value, s.value, env)
                if isinstance(t, ast.Name):
                    self.tests.pop(t.id, None)
                    if s.value is not None and self.is_path(s.value):
                        self.path_names.add(t.id)
                    else:
                        self.path_names.discard(t.id)
                    if isinstance(s.value, (ast.BoolOp, ast.Compare, ast.Call, ast.UnaryOp)) \
                            and t.id not in {n.id for n in ast.walk(s.value)
                                             if isinstance(n, ast.Name)}:
                        self.tests[t.id] = s.value
            return env
        if isinstance(s, ast.If):
            self.walrus(s.test, env)
            self.truth(s.test, env)
            yes, no = self.narrow(s.test, env)
            a = self.block(s.body, yes)
            b = self.block(s.orelse, no)
            return _join_env([a, b])
        if isinstance(s, ast.While):
            self.walrus(s.test, env)
            self.truth(s.test, env)
            out = env
            for _ in range(2):
                out = _join_env([out, self.block(s.body, self.narrow(s.test, out)[0])]) or env
            return self.block(s.orelse, out)
        if isinstance(s, (ast.For, ast.AsyncFor)):
            it = self.expr(s.iter, env)
            out = env
            for _ in range(2):
                inner = dict(out)
                self.assign(s.target, _element(it), None, inner)
                out = _join_env([out, self.block(s.body, inner)]) or env
            return self.block(s.orelse, out)
        if isinstance(s, (ast.With, ast.AsyncWith)):
            for item in s.items:
                v = self.expr(item.context_expr, env)
                if item.optional_vars is not None:
                    self.assign(item.optional_vars, v, None, env)
            return self.block(s.body, env)
        if isinstance(s, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            body = self.block(s.body, dict(env))
            start = _join_env([env, body]) or env
            ends = [self.block(s.orelse, body) if body is not None else None]
            for h in s.handlers:
                inner = dict(start)
                if h.type is not None:
                    self.expr(h.type, inner)
                if h.name:
                    inner[h.name] = CLEAN
                ends.append(self.block(h.body, inner))
            out = _join_env(ends)
            fin = self.block(s.finalbody, dict(out or start))
            return fin if out is not None else None
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in s.decorator_list:
                self.expr(d, env)
            key = self.func.local_defs.get(s.name)
            if key is not None and self.pkg.enclose(key, env):
                self.changed.add(key)
            env[s.name] = CLEAN
            return env
        if isinstance(s, ast.ClassDef):
            env[s.name] = CLEAN
            return env
        if isinstance(s, (ast.Import, ast.ImportFrom)):
            self.pkg._imports(self.func.module, s, self.local_names)
            return env
        if isinstance(s, ast.Return):
            if s.value is not None:
                self.expr(s.value, env)
            return None
        if isinstance(s, ast.Raise):
            for e in (s.exc, s.cause):
                if e is not None:
                    self.expr(e, env)
            return None
        if isinstance(s, (ast.Continue, ast.Break)):
            return None
        if isinstance(s, ast.Assert):
            self.walrus(s.test, env)
            self.truth(s.test, env)
            if s.msg is not None:
                self.expr(s.msg, env)
            return self.narrow(s.test, env)[0]
        if isinstance(s, ast.Expr):
            self.expr(s.value, env)
            return env
        if isinstance(s, ast.Delete):
            for t in s.targets:
                if isinstance(t, ast.Name):
                    env.pop(t.id, None)
            return env
        if isinstance(s, ast.Match):
            subject = self.expr(s.subject, env)
            ends: List[Optional[dict]] = [env]
            for c in s.cases:
                inner = dict(env)
                self.pattern(c.pattern, subject, inner)
                if c.guard is not None:
                    self.walrus(c.guard, inner)
                    self.truth(c.guard, inner)
                    inner = self.narrow(c.guard, inner)[0]
                ends.append(self.block(c.body, inner))
            return _join_env(ends)
        return env                              # pass, global, nonlocal

    def assign(self, t: ast.expr, v: Level, value: Optional[ast.expr], env: dict) -> None:
        if isinstance(t, ast.Name):
            env[t.id] = v
        elif isinstance(t, (ast.Tuple, ast.List)):
            elts = value.elts if isinstance(value, (ast.Tuple, ast.List)) and \
                len(value.elts) == len(t.elts) else None
            for i, sub in enumerate(t.elts):
                if elts is not None:
                    part = self.level_of(elts[i], env)
                elif v == _PAIR:
                    part = VALUE if i == 0 else CLEAN
                elif v == _PAIR_KV:
                    part = CLEAN if i == 0 else VALUE
                else:
                    part = _element(v)
                self.assign(sub.value if isinstance(sub, ast.Starred) else sub,
                            CONTAINER if isinstance(sub, ast.Starred) and part else part,
                            None, env)
        elif isinstance(t, ast.Subscript):
            self.expr(t.slice, env)
            if isinstance(t.value, ast.Name) and v != CLEAN:
                env[t.value.id] = _join(env.get(t.value.id, CLEAN), CONTAINER)
            else:
                self.expr(t.value, env)
        elif isinstance(t, ast.Attribute):
            self.expr(t.value, env)
        elif isinstance(t, ast.Starred):
            self.assign(t.value, CONTAINER if v else CLEAN, None, env)

    def walrus(self, e: ast.expr, env: dict) -> None:
        """Bind each `name := value` in the test `e`, as the test runs before its branches."""
        for n in pydefs.inline([e]):
            if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
                env[n.target.id] = self.level_of(n.value, env)

    def pattern(self, p: ast.pattern, level: Level, env: dict) -> Level:
        """Bind the names a `match` pattern captures from a subject at `level`; the level a
        class pattern narrows it to."""
        saved = level != CLEAN
        if isinstance(p, ast.MatchAs):
            if p.pattern is not None:
                level = self.pattern(p.pattern, level, env)
            if p.name:
                env[p.name] = level
        elif isinstance(p, ast.MatchOr):
            for alt in p.patterns:
                self.pattern(alt, level, env)
        elif isinstance(p, ast.MatchClass):
            cls = p.cls.attr if isinstance(p.cls, ast.Attribute) else getattr(p.cls, "id", "")
            if saved and cls in _SCALARS:
                level = TEXT if cls in _STRINGS else CLEAN
            elif saved and cls in _CONTAINERS:
                level = CONTAINER
            for sub in p.patterns:
                self.pattern(sub, level if cls in _SCALARS else VALUE if saved else CLEAN, env)
            for sub in p.kwd_patterns:
                self.pattern(sub, VALUE if saved else CLEAN, env)
        elif isinstance(p, ast.MatchMapping):
            for sub in p.patterns:
                self.pattern(sub, VALUE if level == KEYED else _element(level), env)
            if p.rest:
                env[p.rest] = CONTAINER if saved else CLEAN
        elif isinstance(p, ast.MatchSequence):
            for sub in p.patterns:
                if isinstance(sub, ast.MatchStar):
                    if sub.name:
                        env[sub.name] = CONTAINER if saved else CLEAN
                else:
                    self.pattern(sub, _element(level), env)
        return level

    def is_path(self, e: ast.expr) -> bool:
        """Whether `e` is a path value (module docstring)."""
        if isinstance(e, ast.Call):
            if isinstance(e.func, ast.Attribute) and e.func.attr in _PATH_METHODS:
                return self.is_path(e.func.value)
            return self.dotted(e.func) in _PATH_CLASSES
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Div):
            return self.is_path(e.left)
        if isinstance(e, ast.Attribute) and e.attr == "parent":
            return self.is_path(e.value)
        return isinstance(e, ast.Name) and e.id in self.path_names

    def level_of(self, e: ast.expr, env: dict) -> Level:
        """`e`'s level, with no site recorded (the statement's evaluation records them)."""
        rec, self.record = self.record, None
        try:
            return self.expr(e, dict(env))
        finally:
            self.record = rec

    # ------------------------------------------------------------------ truth and narrowing
    def truth(self, e: ast.expr, env: dict) -> None:
        """Record a truthiness read of a saved value in a test."""
        if isinstance(e, ast.BoolOp):
            cur = env
            for op in e.values:
                self.truth(op, cur)
                if isinstance(e.op, ast.And):
                    cur = self.narrow(op, cur)[0]
                else:
                    cur = self.narrow(op, cur)[1]
        elif isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            self.truth(e.operand, env)
        elif self.level_of(e, env) == VALUE:
            self.note("truth", e)

    def narrow(self, e: ast.expr, env: dict) -> Tuple[dict, dict]:
        """(the names' levels where `e` is true, where it is false)."""
        if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            yes, no = self.narrow(e.operand, env)
            return no, yes
        if isinstance(e, ast.Name) and e.id in self.tests:
            return self.narrow(self.tests[e.id], env)
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and \
                e.func.id in ("any", "all") and len(e.args) == 1 and \
                isinstance(e.args[0], ast.GeneratorExp):
            return self.narrow_each(e.func.id, e.args[0], env)
        if isinstance(e, ast.BoolOp):
            cur = env
            if isinstance(e.op, ast.And):
                for op in e.values:
                    cur = self.narrow(op, cur)[0]
                return cur, env
            held = []
            for op in e.values:
                yes, cur = self.narrow(op, cur)
                held.append(yes)
            return _join_env(held) or env, cur
        target, types = None, None
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and \
                e.func.id == "isinstance" and len(e.args) == 2:
            target, types = e.args[0], e.args[1]
        elif isinstance(e, ast.Compare) and len(e.ops) == 1 and \
                isinstance(e.ops[0], (ast.Is, ast.Eq)) and isinstance(e.left, ast.Call) and \
                isinstance(e.left.func, ast.Name) and e.left.func.id == "type" and e.left.args:
            target, types = e.left.args[0], e.comparators[0]
        if target is None or types is None:
            return env, env
        names = {(t.attr if isinstance(t, ast.Attribute) else getattr(t, "id", ""))
                 for t in (types.elts if isinstance(types, ast.Tuple) else [types])}
        if names <= _SCALARS:
            level: Level = TEXT if names & _STRINGS else CLEAN
        elif names <= _CONTAINERS:
            level = CONTAINER
        else:
            return env, env
        name = target.id if isinstance(target, ast.Name) else "@" + ast.unparse(target)
        if self.level_of(target, env) not in (CONTAINER, VALUE, TEXT):
            return env, env
        yes = dict(env)
        yes[name] = level
        return yes, env

    def narrow_each(self, which: str, gen: ast.GeneratorExp, env: dict) -> Tuple[dict, dict]:
        """`all(test for x in v)` true, or `any(test for x in v)` false, holds `test` (or
        `not test`) for every entry of `v`: when that leaves each entry unsaved, so is `v`."""
        g = gen.generators[0]
        if len(gen.generators) != 1 or g.ifs or not isinstance(g.target, ast.Name) or \
                not isinstance(g.iter, ast.Name):
            return env, env
        inner = dict(env)
        inner[g.target.id] = _element(env.get(g.iter.id, CLEAN))
        yes, no = self.narrow(gen.elt, inner)
        held = yes if which == "all" else no
        if held.get(g.target.id, CLEAN) != CLEAN:
            return env, env
        out = dict(env)
        out[g.iter.id] = CLEAN
        return (out, env) if which == "all" else (env, out)

    # ------------------------------------------------------------------ expressions
    def expr(self, e: Optional[ast.expr], env: dict) -> Level:
        if e is None:
            return CLEAN
        if isinstance(e, ast.Name):
            return env.get(e.id, CLEAN)
        if isinstance(e, ast.Constant):
            return CLEAN
        if isinstance(e, ast.Attribute):
            v = self.expr(e.value, env)
            if isinstance(v, Obj) and not v.many:
                h = self.pkg.handed_off.get(v.cls, {}).get(e.attr, CLEAN)
                return Obj(h, many=True) if isinstance(h, str) else h
            return CLEAN
        if isinstance(e, (ast.Subscript, ast.Call)) and "@" + ast.unparse(e) in env:
            self.expr(e.func if isinstance(e, ast.Call) else e.value, env)
            return env["@" + ast.unparse(e)]
        if isinstance(e, ast.Subscript):
            v = self.expr(e.value, env)
            self.expr(e.slice, env)
            if v == _PAIR:
                return VALUE if isinstance(e.slice, ast.Constant) and e.slice.value == 0 \
                    else CLEAN
            if isinstance(e.slice, ast.Slice):
                return v
            return VALUE if v == KEYED else _element(v)
        if isinstance(e, ast.Call):
            return self.call(e, env)
        if isinstance(e, ast.BoolOp):
            out: Level = CLEAN
            cur = env
            for i, op in enumerate(e.values):
                if i < len(e.values) - 1:
                    self.truth(op, cur)
                out = _join(out, self.expr(op, cur))
                cur = self.narrow(op, cur)[0 if isinstance(e.op, ast.And) else 1]
            return out
        if isinstance(e, ast.IfExp):
            self.walrus(e.test, env)
            self.truth(e.test, env)
            yes, no = self.narrow(e.test, env)
            return _join(self.expr(e.body, yes), self.expr(e.orelse, no))
        if isinstance(e, ast.UnaryOp):
            if isinstance(e.op, ast.Not):
                self.truth(e.operand, env)
            else:
                self.expr(e.operand, env)
            return CLEAN
        if isinstance(e, ast.NamedExpr):
            v = self.expr(e.value, env)
            env[e.target.id] = v
            return v
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            out = CLEAN
            for x in e.elts:
                out = _join(out, self.expr(x, env))
            return CONTAINER if out != CLEAN else CLEAN
        if isinstance(e, ast.Dict):
            out = CLEAN
            for x in list(e.keys) + list(e.values):
                out = _join(out, self.expr(x, env))
            return CONTAINER if out != CLEAN else CLEAN
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            inner = dict(env)
            for g in e.generators:
                it = self.expr(g.iter, inner)
                self.assign(g.target, _element(it), None, inner)
                for cond in g.ifs:
                    self.walrus(cond, inner)
                    self.truth(cond, inner)
                    inner = self.narrow(cond, inner)[0]
            parts = [e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]
            out = CLEAN
            for p in parts:
                out = _join(out, self.expr(p, inner))
            return CONTAINER if out != CLEAN else CLEAN
        if isinstance(e, ast.Lambda):
            inner = dict(env)
            a = e.args
            for arg in a.posonlyargs + a.args + a.kwonlyargs:
                inner[arg.arg] = CLEAN
            self.expr(e.body, inner)
            return CLEAN
        if isinstance(e, ast.Starred):
            return self.expr(e.value, env)
        if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Div):
            left, right = self.expr(e.left, env), self.expr(e.right, env)
            if (self.is_path(e.left) and right in (VALUE, TEXT)) or \
                    (self.is_path(e.right) and left in (VALUE, TEXT)):
                self.note("pathlib.Path /", e)
            return CLEAN
        for child in ast.iter_child_nodes(e):         # compare, binop, f-string, await, ...
            if isinstance(child, ast.expr):
                self.expr(child, env)
        return CLEAN

    def call(self, e: ast.Call, env: dict) -> Level:
        func = e.func
        recv: Level = CLEAN
        if isinstance(func, ast.Attribute):
            recv = self.expr(func.value, env)
        args = [self.expr(a, env) for a in e.args]
        kws = {k.arg: self.expr(k.value, env) for k in e.keywords}
        name = self.dotted(func) or ""
        if name in ("json.load", "json.loads"):
            if "::".join(self.func.key) in self.pkg.own_text:
                return CLEAN
            dumped = name == "json.loads" and e.args and isinstance(e.args[0], ast.Call) and \
                self.dotted(e.args[0].func) == "json.dumps"
            if not dumped:
                self.note("json", e)
            return VALUE
        if name.endswith("untrusted.loads"):
            return _PAIR
        if name in _READS and args and (args[0] == VALUE or args[0] == TEXT and name != "bool"):
            self.note(name, e)
            return CLEAN
        if name in ("any", "all") and len(args) == 1 and args[0] in (CONTAINER, VALUE) and \
                not isinstance(e.args[0], ast.GeneratorExp):
            self.note("truth", e)                # the truth of each entry
            return CLEAN
        if name == "str" and len(args) == 1 and args[0] in (VALUE, TEXT):
            return TEXT
        if isinstance(func, ast.Attribute) and recv in (VALUE, TEXT) and \
                func.attr in _TEXT_METHODS:
            return TEXT
        if isinstance(func, ast.Attribute) and recv in (VALUE, TEXT) and func.attr in _SPLITS:
            return CONTAINER
        if isinstance(func, ast.Attribute) and func.attr in _PATH_METHODS and \
                self.is_path(func.value):
            if {VALUE, TEXT} & set(args + list(kws.values())):
                self.note(f"pathlib.Path.{func.attr}", e)
            return CLEAN
        if name.startswith(_PATH_MODULES) or name in _PATH_CLASSES:
            if name.rsplit(".", 1)[-1] not in _FS_QUERIES and \
                    {VALUE, TEXT} & set(args + list(kws.values())):
                self.note(name, e)
            return CLEAN
        if isinstance(func, ast.Attribute) and recv == KEYED and func.attr in _ENTRY:
            return {"items": _KEYED_ITEMS, "keys": CLEAN}.get(func.attr, _ENTRY[func.attr])
        if isinstance(func, ast.Attribute) and recv in (CONTAINER, VALUE) and \
                func.attr in _ENTRY:
            return _ENTRY[func.attr]
        if name in _WRAPS:
            return CONTAINER if any(a != CLEAN for a in args) else CLEAN
        if name == "next":
            return _element(args[0]) if args else CLEAN
        ret: Level = CLEAN
        for key, skip in self.callees(func, env):
            f = self.pkg.funcs[key]
            for i, v in enumerate(args):
                if isinstance(e.args[i], ast.Starred):
                    break
                j = i + skip
                if v != CLEAN and j < len(f.params) and self.pkg.bind(key, f.params[j], v):
                    self.changed.add(key)
            for k, v in kws.items():
                if k in f.params and v != CLEAN and self.pkg.bind(key, k, v):
                    self.changed.add(key)
            r = f.node.returns
            ann = ast.unparse(r).strip("'\"") if r is not None else ""
            if ann in self.pkg.handed_off:
                ret = Obj(ann)
        return ret
