"""The paved roads: each risky idiom has one module, and no other module spells it raw.

- a value from a file or a saved document is parsed and read through `swi3s_studio.untrusted`;
- a saved path is joined and classified through `swi3s_studio.paths`;
- a user-visible file is written through `fsutil.write_whole`.

Each check reads the package's syntax trees (`tests/saved_values.py` follows saved values).
Each exemption list names today's remaining sites, each with the owner step that removes it
(`handoff_ledger.assert_ratchet`): a site not listed fails as new, and a listed site that is
gone fails until its entry is deleted.
"""
from __future__ import annotations

import ast
import dataclasses
import functools
import os
import re
import sys
import textwrap
from collections import Counter
from pathlib import Path

import pytest
import saved_values as sv
from handoff_ledger import assert_ratchet

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "tools"))
import pydefs  # noqa: E402

_PKG = Path(__file__).resolve().parent.parent / "swi3s_studio"
_VENDORED = ("swviz/models/dataport.py", "swviz/models/flow_control_port.py")

# What workspace.py hands over unread, by the class that holds it: the readers of these
# attributes are the components that own them.
_HANDED_OFF = {
    "Workspace": {"authoring": sv.CONTAINER, "timing": sv.CONTAINER, "view": sv.CONTAINER,
                  "links": "LinkSpec"},
    "LinkSpec": {"source": sv.CONTAINER, "view": sv.CONTAINER,
                 "stream_processing": sv.CONTAINER, "stream_colors": sv.CONTAINER,
                 "device_regmaps": sv.KEYED},
}
# The readers WorkspaceController's ApplyPlan hands a saved value to, through its entries.
_FROM_THE_PLAN = {
    "ui/timing_view.py::TimingView.set_from_dict": ["d"],
    **{f"ui/view_state.py::restore_{pane}": ["d"]
       for pane in ("audio", "capture", "commands_header", "samples", "registers",
                    "statistics", "timing")},
}
# JSON the package wrote itself or ships, which is no saved document.
_OWN_TEXT = ("model/viz_engine.py::model_json",)           # the bus model it has just written            # the bus model it has just written

# site -> (owner step, sites in that function).
_RAW_READS = {
    "ingest/saleae_sal.py::_read_meta": ("P4 ingest", 1),
    "model/registers.py::_parse_int": ("P3 model", 3),
    "model/regmap_import.py::PeripheralRegisterMap.from_json_dict": ("P3 model", 3),
    "swviz/io/json_handler.py::JSONHandler.load_bus_model": ("P3 model", 1),
}
_RAW_PATHS: dict[str, tuple[str, int]] = {}
# A user-visible file written without write_whole.
_RAW_WRITES = {
}
# A scratch or temporary file the package creates for itself: `fsutil.Scratch` will own them,
# or their step removes them.
_SCRATCH_WRITES = {
    "model/viz_engine.py::model_json": ("P6 store: Scratch", 1),
}


def _sites(root: Path, **kw) -> list[sv.Site]:
    return sv.Package(root, _HANDED_OFF, skip=_VENDORED, **kw).sites()


@functools.lru_cache(maxsize=1)
def _package_sites() -> list[sv.Site]:
    return _sites(_PKG, receives=_FROM_THE_PLAN, own_text=_OWN_TEXT)


def _is_path_rule(s: sv.Site) -> bool:
    return s.kind.startswith(("os.path.", "ntpath.", "posixpath.", "pathlib."))


def test_the_handed_off_attributes_are_fields():
    """Every attribute `_HANDED_OFF` names is a field of its class, so a rename cannot leave
    the walk following nothing."""
    from swi3s_studio import workspace
    for cls, attrs in _HANDED_OFF.items():
        names = {f.name for f in dataclasses.fields(getattr(workspace, cls))}
        assert set(attrs) <= names, (cls, set(attrs) - names)


def test_every_saved_value_is_read_through_untrusted():
    """No module but untrusted parses file text with `json.load`/`json.loads`, or reads a
    saved value with `int()`, `float()`, `bool()` or its truthiness; `json.loads` of
    `json.dumps` (a copy) is not a parse of file text."""
    found = Counter(f"{s.path}::{s.func}" for s in _package_sites()
                    if s.path != "untrusted.py" and not _is_path_rule(s))
    assert_ratchet("raw reads", found, _RAW_READS)


def test_every_saved_path_is_read_through_paths():
    """No module but paths applies a system's path rules (`os.path`, `ntpath`, `posixpath`,
    a `pathlib` class) to a saved value: joining, splitting, normalising or classifying it.
    Asking the file system about a name (`os.path.isfile`) is not a path rule."""
    found = Counter(f"{s.path}::{s.func}" for s in _package_sites()
                    if s.path != "paths.py" and _is_path_rule(s))
    assert_ratchet("raw path rules", found, _RAW_PATHS)


# ----------------------------------------------------------------------------- writes
_WRITE_FLAGS = ("O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC")
_ALWAYS = "always"                       # writes or creates a file whatever its arguments
_FLAGS = "flags"                         # writes with a writing flag (`_WRITE_FLAGS`)
_OPENS = ("mode", 1, "r")                # opens a file in its second argument's mode
# The functions that write or create a file, by the qualified name a call resolves to
# (`_qualified`): what each does, or the position and default of the mode it opens a file in.
_FUNCTIONS: dict[str, object] = {
    **{name: _OPENS for name in ("open", "builtins.open", "io.open", "codecs.open",
                                 "gzip.open", "bz2.open", "lzma.open", "wave.open",
                                 "tarfile.open", "os.fdopen")},
    "os.open": _FLAGS,
    "io.FileIO": _OPENS, "zipfile.ZipFile": _OPENS, "tarfile.TarFile": _OPENS,
    "numpy.memmap": ("mode", 2, "r+"), "numpy.lib.format.open_memmap": ("mode", 1, "r+"),
    **{name: _ALWAYS for name in (
        "os.replace", "os.rename", "os.renames", "shutil.move", "shutil.copy",
        "shutil.copy2", "shutil.copyfile", "shutil.copytree", "tempfile.mkstemp",
        "tempfile.NamedTemporaryFile", "tempfile.TemporaryFile",
        "tempfile.SpooledTemporaryFile", "numpy.save", "numpy.savez",
        "numpy.savez_compressed", "numpy.savetxt", "pyarrow.parquet.write_table",
        "pyarrow.feather.write_feather", "pyarrow.dataset.write_dataset")},
}
# The methods of a value that write a file whatever their arguments.
_WRITER_METHODS = {"write_text", "write_bytes", "tofile", "write_table"}
# Table writer methods that write the file they are given (to_csv with none returns text).
_GIVEN_A_FILE = {"to_csv", "to_parquet", "to_feather", "to_pickle", "to_excel", "to_hdf",
                 "to_stata"}
_READ_ONLY = {"r", "rb", "rt", "c", "readonly", "copyonwrite"}
_MODE_SHAPE = re.compile(r"[rwxabtU+]{1,4}")


_MEMORY = {"QBuffer", "BytesIO", "StringIO"}       # file-like objects that are no file
_OPEN_FLAGS = ("WriteOnly", "ReadWrite", "Append", "Truncate", "NewOnly")   # Qt's OpenMode


def _imports(tree: ast.AST) -> dict[str, str]:
    """{name the module's imports bind: the qualified name it holds}: `import a.b` binds `a`
    to a, `import a.b as c` binds `c` to a.b, `from m import n as c` binds `c` to m.n (a
    relative module keeps its dots)."""
    out: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                out[a.asname or a.name.split(".")[0]] = a.name if a.asname else \
                    a.name.split(".")[0]
        elif isinstance(n, ast.ImportFrom):
            module = "." * n.level + (n.module or "")
            for a in n.names:
                out[a.asname or a.name] = f"{module}.{a.name}" if module else a.name
    return out


def _qualified(func: ast.expr, imports: dict[str, str]) -> str | None:
    """The qualified name a callee resolves to: a bare name through `imports` (an unbound one
    is itself, a builtin's or a local's), a dotted chain on an imported name with its first
    name resolved (`sh.copy` is shutil.copy after `import shutil as sh`); None for a method
    of a value, a chain on a name no import binds or on anything but a name."""
    attrs = []
    while isinstance(func, ast.Attribute):
        attrs.append(func.attr)
        func = func.value
    if not isinstance(func, ast.Name) or (attrs and func.id not in imports):
        return None
    return ".".join([imports.get(func.id, func.id), *reversed(attrs)])


def _mode(call: ast.Call, position: int | None, default: str) -> str:
    """The mode a call gives as `mode=` or at `position`; "?" when it is not a constant.
    With no position (a method), the mode is its first positional string constant shaped as
    a mode (`"w"`, not a member name such as `"meta.json"`)."""
    kw = next((k.value for k in call.keywords if k.arg == "mode"), None)
    if position is None:
        arg = kw or next((a for a in call.args if isinstance(a, ast.Constant) and
                          isinstance(a.value, str) and _MODE_SHAPE.fullmatch(a.value)), None)
        flags = any(isinstance(a, ast.Attribute) and a.attr in _OPEN_FLAGS
                    for a in ast.walk(call))
        if arg is None:
            return "w" if flags else default
    else:
        arg = call.args[position] if len(call.args) > position else kw
        if arg is None:
            return "?" if any(k.arg is None for k in call.keywords) else default
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else "?"


def _writing_mode(mode: str) -> bool:
    return mode not in _READ_ONLY and (mode == "?" or any(c in mode for c in "wxa+") or
                                       mode in ("readwrite", "write"))


@dataclasses.dataclass
class _Module:
    """What a module's syntax tree says about the names a write check reads."""
    imports: dict[str, str]              # `_imports`
    owner: dict[int, str]                # pydefs.owners
    memory: set[tuple[str, str]]         # (function, name) bound to an in-memory file
    builders: dict[str, str]             # a function passed to write_whole -> its file param


def _module(tree: ast.AST) -> _Module:
    owner = pydefs.owners(tree)
    memory = {(owner[id(n)], t.id) for n in ast.walk(tree) if isinstance(n, ast.Assign) and
              isinstance(n.value, ast.Call) and _last(n.value.func) in _MEMORY
              for t in n.targets if isinstance(t, ast.Name)}
    handed = {n.args[1].id for n in ast.walk(tree) if isinstance(n, ast.Call) and
              _last(n.func) == "write_whole" and len(n.args) > 1 and
              isinstance(n.args[1], ast.Name)}
    builders = {d.qual: d.node.args.args[0].arg for d in pydefs.defs(tree)
                if isinstance(d.node, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                d.node.name in handed and d.node.args.args}
    return _Module(_imports(tree), owner, memory, builders)


def _last(f: ast.expr) -> str:
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _writes(tree: ast.AST) -> list[str]:
    """The function of every call that opens or creates a file for writing, by what it does
    (`_writes_file`)."""
    m = _module(tree)
    return [m.owner[id(n)] for n in ast.walk(tree)
            if isinstance(n, ast.Call) and _writes_file(n, m)]


def _writes_file(n: ast.Call, m: _Module) -> bool:
    """Whether `n` opens or creates a file for writing. A function, by the qualified name its
    callee resolves to through the module's imports however it is spelled (`_qualified`), is
    read by `_FUNCTIONS`:
    - `open` and the `open` of io, codecs, gzip, bz2, lzma, wave and tarfile, `os.fdopen`,
      `FileIO`, `ZipFile`, `TarFile`, numpy's `memmap` and `open_memmap`, in a writing mode, a
      mode it cannot read included; `os.open` with a writing flag;
    - a copy, move or rename (`shutil.copy`, `copy2`, `copyfile`, `copytree`, `shutil.move`,
      `os.replace`, `os.rename`, `os.renames`), a temporary file (`tempfile`), numpy's
      `save`/`savez`/`savetxt`, pyarrow's `write_table`/`write_feather`/`write_dataset`.
    A method of a value, by its name: `open` (`Path.open`, Qt's `open`; the mode a string
    constant or a Qt write flag) in a writing mode; a one-argument `.replace`/`.rename`, the
    Path methods; `write_text`, `write_bytes`, `tofile`, `write_table`; a `to_*` writer method
    given a file. A method of an in-memory file (`QBuffer`, `BytesIO`), and a call on the file
    object a builder passed to `write_whole` receives, write no file.
    Not read, stated limits: an object's own `save` method (`QImage.save`, a document's
    `save`), which names no mode; a numpy `save` reached by a name no `import` binds; a method
    `open` whose mode is not a constant; and the writers no rule names: `Path.touch`,
    `Path.copy`, `QFile.copy`, `os.link`, `os.symlink`, `os.truncate`, a figure's `savefig`,
    a sound or image writer (`wavfile.write`, `soundfile.write`, `QImageWriter`,
    `QPdfWriter`), `logging.FileHandler`, `sqlite3.connect`, an archive's `extractall`,
    `shutil.make_archive` and `shutil.unpack_archive`."""
    f = n.func
    where = m.owner[id(n)]
    if where in m.builders and n.args and isinstance(n.args[0], ast.Name) and \
            n.args[0].id == m.builders[where]:
        return False
    name = _qualified(f, m.imports)
    if name is not None:
        rule = _FUNCTIONS.get(name)
        if rule == _FLAGS:
            return any(flag in ast.unparse(n) for flag in _WRITE_FLAGS)
        if isinstance(rule, tuple):
            return _writing_mode(_mode(n, rule[1], rule[2]))
        return rule == _ALWAYS
    if not isinstance(f, ast.Attribute):
        return False
    if isinstance(f.value, ast.Name) and (where, f.value.id) in m.memory:
        return False
    if f.attr == "open":
        return _writing_mode(_mode(n, None, "r"))
    if f.attr in ("replace", "rename"):
        return len(n.args) == 1 and not n.keywords
    if f.attr in _WRITER_METHODS:
        return True
    return f.attr in _GIVEN_A_FILE and bool(n.args or n.keywords)


def test_every_file_is_written_through_write_whole():
    """No module but fsutil opens or creates a file for writing (`_writes_file`) but those
    the two lists name: a user-visible file (`_RAW_WRITES`) and a scratch or temporary file
    (`_SCRATCH_WRITES`)."""
    found: Counter = Counter()
    for p in sorted(_PKG.rglob("*.py")):
        rel = p.relative_to(_PKG).as_posix()
        if rel != "fsutil.py":
            found.update(f"{rel}::{func}"
                         for func in _writes(ast.parse(p.read_text(encoding="utf-8"))))
    assert not set(_RAW_WRITES) & set(_SCRATCH_WRITES)
    assert_ratchet("raw writes", found, {**_RAW_WRITES, **_SCRATCH_WRITES})


# ----------------------------------------------------------------------------- the checkers
_SOURCES = {
    "parsed": ("def f(text):\n    d = json.loads(text)\n    v = d.get('k')\n", "v"),
    "untrusted pair": ("def f(text):\n    d, _r = untrusted.loads(text, source='s', "
                       "max_chars=9)\n    v = d['k']\n", "v"),
    "handed off": ("def f(ws: Workspace):\n    v = ws.timing.get('k')\n", "v"),
    "a list entry": ("def f(ws: Workspace):\n    for link in ws.links:\n"
                     "        v = link.source['k']\n", "v"),
    "a parameter": ("def f(text):\n    g(json.loads(text)['k'])\n\ndef g(v):\n", "v"),
    "a method": ("def f(text):\n    C().m(json.loads(text))\n\nclass C:\n"
                 "    def m(self, d):\n        v = d.get('k')\n", "v"),
    "a nested function": ("def f(text):\n    d = json.loads(text)\n    def inner():\n"
                          "        v = d['k']\n", "v"),
}
_RAW = {"int(v)": "int", "float(v)": "float", "bool(v)": "bool", "if v:\n    pass": "truth",
        "x = v or 0": "truth", "x = not v": "truth", "x = 1 if v else 2": "truth",
        "x = [y for y in [1] if v]": "truth", "assert v": "truth",
        "os.path.join('b', v)": "os.path.join", "os.path.basename(v)": "os.path.basename",
        "ntpath.splitdrive(v)": "ntpath.splitdrive", "pathlib.Path(v)": "pathlib.Path",
        "round(v)": "round", "round(v, 2)": "round", "math.floor(v)": "math.floor",
        "operator.index(v)": "operator.index", "int(v, 16)": "int", "any(v)": "truth",
        "int(v.strip())": "int", "int(str(v))": "int",
        "if isinstance(v, str):\n    int(v)": "int",
        "if isinstance(v, (int, str)):\n    float(v)": "float",
        "if isinstance(v, str):\n    os.path.join('b', v)": "os.path.join",
        "pathlib.Path('b') / v": "pathlib.Path /", "x = pathlib.Path('b')\ny = x / 'c' / v":
        "pathlib.Path /", "if (w := v) is not None:\n    int(w)": "int",
        "if (w := v):\n    pass": "truth",
        "match v:\n    case w:\n        int(w)": "int",
        "match v:\n    case {'k': w}:\n        int(w)": "int",
        "match v:\n    case [w, *_]:\n        int(w)": "int",
        "match v:\n    case str(w):\n        int(w)": "int",
        "match v:\n    case w if w:\n        pass": "truth",
        "x = pathlib.Path('b')\nx /= v": "pathlib.Path /",
        "x = pathlib.Path('b')\nx /= 'c'\nx /= v": "pathlib.Path /",
        "x = pathlib.Path('b').joinpath(v)": "pathlib.Path.joinpath",
        "x = pathlib.Path('b').with_name(v)": "pathlib.Path.with_name",
        "x = pathlib.Path('b').joinpath('c') / v": "pathlib.Path /",
        "int(v.split(',')[0])": "int", "float(v.partition(' ')[0])": "float",
        "x, _, _ = v.rpartition(' ')\nint(x)": "int",
        "if isinstance(v, str):\n    int(v.split(',')[0])": "int"}
_SAFE = ("untrusted.whole(v)", "x = untrusted.whole(v) or 0",
         "x = pathlib.Path('b')\nx /= 'c'", "x = pathlib.Path('b').joinpath('c')",
         "x = v.split(',')", "x = untrusted.whole(v.split(',')[0])",
         "if isinstance(v, int) and v:\n    pass",
         "if not isinstance(v, str):\n    return\nif v:\n    pass",
         "if isinstance(v, (dict, list)) and not v:\n    pass",
         "ok = isinstance(v, float)\nif ok:\n    float(v)",
         "if isinstance(v, bool) or isinstance(v, int) and v in (0, 1):\n    bool(v)",
         "if any(not isinstance(x, int) for x in v):\n    return\nint(v[0])",
         "x = v is None", "x = 'k' in v", "x = str(v)", "os.path.isfile(v)",
         "paths.resolve_saved(v, 'b', 'posix')", "json.loads(json.dumps(v))",
         "if isinstance(v, str) and v:\n    pass", "if isinstance(v, str):\n    x = len(v)",
         "match v:\n    case int(w):\n        int(w)", "x = pathlib.Path('b') / 'c'",
         "x = 'a' / 2 if False else 0", "any(x for x in [1])")


def _package(tmp_path: Path, source: str, read: str) -> Path:
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "__init__.py").write_text("")
    (root / "untrusted.py").write_text("def loads(text, *, source, max_chars):\n    pass\n"
                                       "def whole(v, lo=None, hi=None):\n    pass\n")
    (root / "paths.py").write_text("def resolve_saved(p, base, flavour):\n    pass\n")
    (root / "workspace.py").write_text("class LinkSpec:\n    pass\nclass Workspace:\n    pass\n")
    body, _ = _SOURCES[source]
    indent = body.rsplit("\n", 2)[-2]
    indent = indent[:len(indent) - len(indent.lstrip())]
    (root / "mod.py").write_text(
        "import json, math, ntpath, operator, os, pathlib\nfrom . import paths, untrusted\n"
        "from .workspace import LinkSpec, Workspace\n\n"
        + body + textwrap.indent(read, indent or "    ") + "\n")
    return root


@pytest.mark.parametrize("source", sorted(_SOURCES))
@pytest.mark.parametrize("read", sorted(_RAW))
def test_the_reader_finds_each_raw_read(tmp_path, source, read):
    """Each raw read of a saved value, from each kind of source, is found once, as its kind."""
    root = _package(tmp_path, source, read)
    found = [s.kind for s in _sites(root) if s.path == "mod.py" and s.kind != "json"]
    assert found == [_RAW[read]], found


@pytest.mark.parametrize("source", sorted(_SOURCES))
@pytest.mark.parametrize("read", _SAFE)
def test_the_reader_passes_each_safe_read(tmp_path, source, read):
    """A read through a reader, after a narrowing `isinstance`, or that reads no number,
    truthiness or path rule, is no site."""
    root = _package(tmp_path, source, read)
    found = [s.kind for s in _sites(root) if s.path == "mod.py" and s.kind != "json"]
    assert found == [], found


def test_the_reader_finds_a_raw_parse_and_passes_a_copy(tmp_path):
    root = _package(tmp_path, "parsed", "json.loads(json.dumps(v))")
    assert [s.kind for s in _sites(root) if s.path == "mod.py"] == ["json"]


# a call -> whether it opens or creates a file for writing
_WRITE_CALLS = {
    "open(p, 'w')": True, "open(p, mode='ab')": True, "open(p, m)": True, "open(p, **kw)": True,
    "open(p)": False, "open(p, 'rb')": False, "io.open(p, 'x')": True,
    "codecs.open(p, 'w')": True, "gzip.open(p, 'wt')": True, "gzip.open(p)": False,
    "wave.open(p, 'wb')": True, "os.fdopen(fd, 'w')": True, "os.fdopen(fd)": False,
    "gzopen(p, 'wb')": True,
    "Path(p).open('w')": True, "p.open('w', encoding='utf-8')": True, "p.open(mode='a')": True,
    "p.open()": False, "p.open('r')": False, "z.open('meta.json')": False,
    "f.open(QIODevice.WriteOnly)": True, "f.open(QIODevice.ReadOnly)": False,
    "buf.open(QIODevice.WriteOnly)": False, "webbrowser.open(url)": False,
    "self._after_open(cb)": False, "subprocess.Popen(cmd)": False,
    "os.open(p, os.O_WRONLY | os.O_CREAT)": True, "os.open(p, os.O_RDONLY)": False,
    "io.FileIO(p, 'w')": True, "io.FileIO(p)": False, "zipfile.ZipFile(p, 'w')": True,
    "zipfile.ZipFile(p)": False, "np.memmap(p, mode='w+')": True, "np.memmap(p)": True,
    "np.memmap(p, mode='r')": False, "np.memmap(p, np.int32, 'c')": False,
    "np.lib.format.open_memmap(p, mode='w+')": True,
    "pq.write_table(t, p)": True, "arr.tofile(p)": True, "np.save(p, a)": True,
    "np.savez(p, a=a)": True, "df.to_csv(p)": True, "df.to_csv()": False,
    "shutil.copyfile(a, p)": True, "shutil.copy2(a, p)": True, "shutil.copy(a, p)": True,
    "os.replace(a, b)": True, "os.rename(a, b)": True, "os.renames(a, b)": True,
    "shutil.move(a, b)": True, "tmp.replace(p)": True, "Path(tmp).rename(p)": True,
    "s.replace('a', 'b')": False, "d.replace(year=1)": False,
    "Path(p).write_text('x')": True, "p.write_bytes(b'x')": True,
    "tempfile.mkstemp()": True, "tempfile.NamedTemporaryFile()": True,
    "os.remove(p)": False, "ws.save(p)": False,
}


@pytest.mark.parametrize("call", sorted(_WRITE_CALLS))
def test_the_write_check_classifies_each_call_by_what_it_does(call):
    tree = ast.parse("import codecs, gzip, io, os, shutil, subprocess, tempfile, wave\n"
                     "import webbrowser, zipfile\nimport numpy as np\n"
                     "import pyarrow.parquet as pq\nfrom gzip import open as gzopen\n"
                     "class C:\n    def save(self, p):\n        buf = QBuffer()\n"
                     f"        {call}\n")
    assert _writes(tree) == (["C.save"] if _WRITE_CALLS[call] else [])


# a form the DEVELOPMENT.md row names: (its module, its name, the call's arguments)
_ROW_FORMS = [("shutil", "copy", "(a, p)"), ("shutil", "copy2", "(a, p)"),
              ("shutil", "copyfile", "(a, p)"), ("shutil", "copytree", "(a, p)"),
              ("shutil", "move", "(a, p)"), ("os", "replace", "(a, p)"),
              ("os", "rename", "(a, p)"), ("io", "open", "(p, 'w')"),
              ("builtins", "open", "(p, 'w')"), ("os", "fdopen", "(fd, 'w')")]
# an import spelling -> (the import, the callee) for a module `M` and a name `N`
_SPELLINGS = {"import M": ("import M", "M.N"), "import M as alias": ("import M as al", "al.N"),
              "from M import N": ("from M import N", "N"),
              "from M import N as alias": ("from M import N as al", "al")}


@pytest.mark.parametrize("spelling", sorted(_SPELLINGS))
@pytest.mark.parametrize("form", _ROW_FORMS, ids=lambda f: f"{f[0]}.{f[1]}")
def test_the_write_check_finds_each_form_the_row_names_in_every_import_spelling(form,
                                                                               spelling):
    """A copy, move, replace, rename or open is found however its module or name is
    imported: each callee resolves through the module's imports to one qualified name."""
    module, name, args = form
    imported, callee = (x.replace("M", module).replace("N", name)
                        for x in _SPELLINGS[spelling])
    tree = ast.parse(f"{imported}\ndef save(a, p, fd):\n    {callee}{args}\n")
    assert _writes(tree) == ["save"]
    assert _writes(ast.parse(f"{imported}\ndef save(a, p, fd):\n    other{args}\n")) == []


@pytest.mark.parametrize("call,found", [("zipfile.ZipFile(f, 'w')", []),
                                        ("zipfile.ZipFile(g, 'w')", ["save.write"])])
def test_a_builders_own_file_object_is_no_raw_write(call, found):
    """A call on the file object write_whole hands its builder writes through write_whole."""
    tree = ast.parse("import fsutil, zipfile\ndef save(p, g):\n    def write(f):\n"
                     f"        {call}\n    fsutil.write_whole(p, write)\n")
    assert _writes(tree) == found
