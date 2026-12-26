"""No silent broad handler: a bare `except`, or one that catches `Exception` or `BaseException`,
re-raises, reports or names what it caught.

A handler speaks when its body raises; passes on the exception it binds, as a call argument
(an inspecting call such as `isinstance(e, T)` aside), a returned value, or a value stored where
it outlives the handler (an attribute, an entry, a global or top-level name); or calls a
reporter's emitting method (`_EMITS`: `import_notes.warn`, `logger.warning`, `warnings.warn`,
`traceback.print_exc`, `QMessageBox.critical`, ...) or `print`. A nested def in the body does
not speak for it. `contextlib.suppress` of a broad class is a silent broad handler. The check reads
the syntax trees of the package and of tools/. `_SILENT` names today's remaining handlers, by
function and count, each with the owner step that narrows it, makes it report, or justifies it
by a test (`handoff_ledger.assert_ratchet`): a handler not listed fails as new, and a listed
one that is gone fails until its entry is deleted.
"""
from __future__ import annotations

import ast
import sys
import textwrap
from collections import Counter
from pathlib import Path
from typing import Collection

import pytest
from handoff_ledger import assert_ratchet

_ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(_ROOT / "tools"))
import pydefs  # noqa: E402

_TREES = ("swi3s_studio", "tools")
_BROAD = {"Exception", "BaseException"}
# A reporter, by the names it is reached under, and the methods of it that emit a report.
_LOG = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"}
_EMITS = {"import_notes": {"warn", "extend"}, "logging": _LOG, "logger": _LOG, "log": _LOG,
          "_log": _LOG, "LOG": _LOG, "warnings": {"warn", "warn_explicit"},
          "traceback": {"print_exc", "print_exception", "print_last", "print_tb",
                        "print_stack"},
          "QMessageBox": {"critical", "warning", "information", "question", "about"},
          "plain": {"critical", "warning", "information", "question"}}
_PRINTS = {"print"}                     # a builtin that emits what it is given
# Calls that inspect an object without passing it on.
_INSPECT = {"isinstance", "issubclass", "type", "id", "hasattr", "getattr", "len", "bool"}
# Calls that convert an object to text: the text holds the object, as an f-string does, and
# the call passes it on to nothing.
_CONVERT = {"str", "repr", "format"}
# The modules of the paved roads and the workspace: none has a silent broad handler listed.
_PAVED = ("swi3s_studio/workspace.py", "swi3s_studio/untrusted.py", "swi3s_studio/fsutil.py",
          "swi3s_studio/paths.py", "swi3s_studio/ui/workspace_controller.py")

# function -> (owner step, silent broad handlers in it).
_SILENT = {
    "swi3s_studio/ingest/probe.py::_probe_vcd": ("P4 ingest", 2),
    "swi3s_studio/ingest/probe.py::_probe_analog_csv": ("P4 ingest", 2),
    "swi3s_studio/ingest/saleae_sal.py::_avail_from_proc_meminfo": ("P4 ingest", 1),
    "swi3s_studio/ingest/saleae_sal.py::_avail_from_global_memory_status": ("P4 ingest", 1),
    "swi3s_studio/ingest/saleae_sal.py::_avail_from_vm_stat": ("P4 ingest", 1),
    "swi3s_studio/ingest/saleae_sal.py::available_memory_bytes": ("P4 ingest", 2),
    "swi3s_studio/ingest/saleae_sal.py::total_memory_bytes": ("P4 ingest", 2),
    "swi3s_studio/swviz/version.py::app_version": ("P3 model", 1),
    "swi3s_studio/ui/authoring_controller.py::_authored_slot_names": ("P3 model", 1),
}


def _is_broad(types: list[ast.expr]) -> bool:
    return any((t.id if isinstance(t, ast.Name) else getattr(t, "attr", "")) in _BROAD
               for t in types)


def _broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    return _is_broad(h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])


def _holds(e: ast.AST | None, name: str) -> bool:
    """Whether `e` passes on the object `name` holds: it is there outside an inspecting call
    (`isinstance(e, T)`, `type(e)`)."""
    stack = [] if e is None else [e]
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Name) and n.id == name:
            return True
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and
                n.func.id in _INSPECT):
            stack.extend(ast.iter_child_nodes(n))
    return False


def _emits(call: ast.Call) -> bool:
    """Whether `call` is a reporter's emitting method (`logger.warning`, `import_notes.warn`,
    `logging.getLogger(n).error`) or `print`."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id in _PRINTS
    if not isinstance(f, ast.Attribute):
        return False
    root = f.value
    while isinstance(root, (ast.Attribute, ast.Call)):
        root = root.func if isinstance(root, ast.Call) else root.value
    return isinstance(root, ast.Name) and f.attr in _EMITS.get(root.id, ())


def _kept(t: ast.expr, kept: Collection[str] | None) -> bool:
    """Whether a store to `t` outlives the handler: an attribute, an entry, or a name in
    `kept` (None: every name, at the top level)."""
    if isinstance(t, (ast.Attribute, ast.Subscript)):
        return True
    if isinstance(t, ast.Name):
        return kept is None or t.id in kept
    return isinstance(t, (ast.Tuple, ast.List)) and any(_kept(e, kept) for e in t.elts)


def _passes_on(call: ast.Call) -> bool:
    """Whether `call` passes its arguments on: it is no inspecting call (`_INSPECT`) and no
    conversion to text (`_CONVERT`, a `.format` method)."""
    f = call.func
    if isinstance(f, ast.Name):
        return f.id not in _INSPECT | _CONVERT
    return not (isinstance(f, ast.Attribute) and f.attr == "format")


def _catches(h: ast.ExceptHandler, r: ast.Raise) -> bool:
    """Whether `h` catches what `r` raises: `h` is bare or broad, or names the class `r`
    raises (a bare `raise`, re-raising the broad handler's exception, is caught only by a
    bare or broad one)."""
    if _broad(h):
        return True
    exc = r.exc.func if isinstance(r.exc, ast.Call) else r.exc
    types = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return exc is not None and _last(exc) != "" and _last(exc) in {_last(t) for t in types}


def _last(e: ast.expr) -> str:
    return e.attr if isinstance(e, ast.Attribute) else e.id if isinstance(e, ast.Name) else ""


def _speaks(h: ast.ExceptHandler, kept: Collection[str] | None = ()) -> bool:
    """Whether the handler raises out of its body (a raise no `try` inside it catches:
    `_catches`), passes on the exception it binds (a call argument, a returned or yielded
    value, a value stored or added where it outlives the handler: `_kept`; through its
    text, `_CONVERT`, as through an f-string), or calls a reporter's emitting method.
    `kept` is the names a store outlives the handler through (`_outliving`)."""
    caught = {id(r) for t in pydefs.inline(h.body) if isinstance(t, (ast.Try, ast.TryStar))
              for r in pydefs.inline(t.body) if isinstance(r, ast.Raise)
              and any(_catches(inner, r) for inner in t.handlers)}
    for n in pydefs.inline(h.body):
        if isinstance(n, ast.Raise) and id(n) not in caught:
            return True
        if isinstance(n, ast.Call) and _emits(n):
            return True
        if not h.name:
            continue
        if isinstance(n, ast.Call) and _passes_on(n) and \
                any(_holds(a, h.name) for a in [*n.args, *(k.value for k in n.keywords)]):
            return True
        if isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and _holds(n.value, h.name):
            return True
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and \
                _holds(n.value, h.name) and \
                any(_kept(t, kept)
                    for t in (n.targets if isinstance(n, ast.Assign) else [n.target])):
            return True
    return False


def _suppresses_broadly(n: ast.AST) -> bool:
    """Whether `n` is a `with` item `contextlib.suppress(...)` of a broad class."""
    return isinstance(n, ast.withitem) and isinstance(n.context_expr, ast.Call) and \
        (getattr(n.context_expr.func, "attr", None) == "suppress" or
         getattr(n.context_expr.func, "id", None) == "suppress") and \
        _is_broad(n.context_expr.args)


def silent_broad(tree: ast.AST) -> list[str]:
    """The function (dotted, "<module>" at the top level) of each silent broad handler: a
    broad `except` that does not speak (`_speaks`), and a `suppress` of a broad class, which
    cannot."""
    owner = pydefs.owner_defs(tree)
    kept: dict[int, set[str]] = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Global, ast.Nonlocal)) and owner[id(n)] is not None:
            kept.setdefault(id(owner[id(n)]), set()).update(n.names)
    return [pydefs.MODULE if owner[id(n)] is None else owner[id(n)].qual
            for n in ast.walk(tree)
            if (isinstance(n, ast.ExceptHandler) and _broad(n) and not _speaks(
                n, _outliving(n, owner[id(n)], kept)))
            or _suppresses_broadly(n)]


def _outliving(h: ast.ExceptHandler, d: pydefs.Def | None,
               kept: dict[int, set[str]]) -> set[str] | None:
    """The names a store in `h` outlives it through: the global and nonlocal names of its
    function `d`, and each name the function reads outside `h`; None (every name) at the top
    level."""
    if d is None:
        return None
    inside = {id(n) for n in ast.walk(h)}
    return kept.get(id(d), set()) | {n.id for n in ast.walk(d.node) if isinstance(n, ast.Name)
                                     and isinstance(n.ctx, ast.Load) and id(n) not in inside}


def test_no_new_silent_broad_handler():
    """Every broad handler in the package and tools/ speaks, but those `_SILENT` names."""
    found: Counter = Counter()
    for top in _TREES:
        for p in sorted((_ROOT / top).rglob("*.py")):
            rel = p.relative_to(_ROOT).as_posix()
            found.update(f"{rel}::{f}" for f in silent_broad(ast.parse(p.read_text("utf-8"))))
    assert_ratchet("silent broad handlers", found, _SILENT)


def test_the_paved_road_modules_have_no_silent_broad_handler_listed():
    assert not [s for s in _SILENT if s.startswith(_PAVED)]


@pytest.mark.parametrize("clause", ["except:", "except Exception:", "except BaseException:",
                                    "except (ValueError, Exception):",
                                    "except builtins.Exception:", "except* Exception:"])
@pytest.mark.parametrize("body,silent", [
    ("pass", True), ("return None", True), ("x = 0", True), ("log = 0", True),
    ("raise", False), ("raise ValueError('x') from None", False),
    ("import_notes.warn('s', 'it failed')", False), ("logger.warning('x')", False),
    ("logging.exception('x')", False), ("logging.getLogger(__name__).error('x')", False),
    ("warnings.warn('x')", False), ("QMessageBox.critical(None, 't', 'x')", False),
    ("traceback.print_exc()", False), ("print('it failed')", False),
    ("logging.getLogger(__name__)", True), ("logger.isEnabledFor(10)", True),
    ("warnings.simplefilter('ignore')", True), ("traceback.format_exc()", True),
    ("QMessageBox(None)", True), ("def later():\n    raise", True),
    ("cb = lambda: logger.error('x')", True)])
def test_the_check_finds_each_silent_body(clause, body, silent):
    """A broad clause with each body: found unless the body raises or calls a reporter's
    emitting method; a reporter's other calls and a def it only defines do not speak."""
    if clause.startswith("except*") and body.startswith("return"):
        pytest.skip("an except* block cannot return")
    indented = textwrap.indent(body, "            ")
    tree = ast.parse(f"def f():\n    for _ in ():\n        try:\n            g()\n"
                     f"        {clause}\n{indented}\n")
    assert silent_broad(tree) == (["f"] if silent else [])


@pytest.mark.parametrize("handler,found", [
    ("except Exception as e:\n    return str(e)", []),
    ("except Exception as e:\n    return None, e", []),
    ("except Exception as e:\n    self.error = e", []),
    ("except Exception as e:\n    self.errors[k] = f'{e}'", []),
    ("except Exception as e:\n    report(e)", []),
    ("except Exception as e:\n    report(why=repr(e))", []),
    ("except Exception as e:\n    pass", ["C.m"]),
    ("except Exception as e:\n    del e", ["C.m"]),
    ("except Exception as e:\n    _ = e", ["C.m"]),
    ("except Exception as e:\n    e = None", ["C.m"]),
    ("except Exception as e:\n    if isinstance(e, KeyError):\n        return None", ["C.m"]),
    ("except Exception as e:\n    return isinstance(e, KeyError)", ["C.m"]),
    ("except Exception as e:\n    return type(e) is KeyError", ["C.m"]),
    ("except ValueError:\n    pass", []),
    ("except (OSError, ValueError):\n    return None", []),
    ("except Exception as e:\n    yield e", []),
    ("except Exception as e:\n    yield from [e]", []),
    ("except Exception as e:\n    self.errors += [e]", []),
    ("except Exception as e:\n    self.text += str(e)", []),
    ("except Exception as e:\n    self.count += len(e)", ["C.m"]),
    ("except Exception as e:\n    report('{}'.format(e))", []),
    ("except Exception as e:\n    msg = f'{e}'", ["C.m"]),
    ("except Exception as e:\n    msg = str(e)", ["C.m"]),
    ("except Exception as e:\n    msg = repr(e)", ["C.m"]),
    ("except Exception as e:\n    msg = format(e)", ["C.m"]),
    ("except Exception as e:\n    msg = '{}'.format(e)", ["C.m"]),
    ("except Exception as e:\n    str(e)", ["C.m"]),
    ("except Exception:\n    try:\n        raise KeyError\n    except KeyError:\n        pass",
     ["C.m"]),
    ("except Exception:\n    try:\n        raise KeyError('x')\n    except (OSError, KeyError):\n"
     "        pass", ["C.m"]),
    ("except Exception:\n    try:\n        raise\n    except Exception:\n        pass",
     ["C.m", "C.m"]),                                    # the inner handler is silent too
    ("except Exception:\n    try:\n        raise KeyError\n    except ValueError:\n        pass",
     []),
    ("except Exception:\n    try:\n        raise\n    except KeyError:\n        pass", []),
    ("except Exception:\n    try:\n        g()\n    except KeyError:\n        raise", []),
    ("except Exception:\n    try:\n        g()\n    finally:\n        raise", [])])
def test_the_check_reads_the_bound_name_and_narrow_clauses(handler, found):
    """The bound exception speaks passed on: a call argument, a returned or yielded value, a
    value stored on or added to an attribute or an entry, through its text (`str`, `repr`,
    `format`, an f-string) as itself; deleting it, rebinding a local, inspecting it, or
    converting it into a local does not. A raise that a `try` inside the handler catches
    does not speak. A narrow clause is not broad."""
    body = "\n".join("        " + line for line in handler.splitlines())
    tree = ast.parse(f"class C:\n    def m(self):\n        try:\n            g()\n{body}\n")
    assert silent_broad(tree) == found


@pytest.mark.parametrize("where,store,found", [
    ("top", "ERROR = f'{e}'", []), ("function", "ERROR = f'{e}'", ["f"]),
    ("global", "ERROR = f'{e}'", []), ("read after", "ERROR = str(e)", []),
    ("read after", "OTHER = str(e)", ["f"])])
def test_a_name_kept_past_the_handler_records_the_exception(where, store, found):
    """A top-level name, one a function declares global, or a local the function reads
    outside the handler outlives the handler; a local read nowhere else does not."""
    handler = f"try:\n    g()\nexcept Exception as e:\n    {store}\n"
    source = {"top": handler,
              "function": "def f():\n" + textwrap.indent(handler, "    "),
              "global": "def f():\n    global ERROR\n" + textwrap.indent(handler, "    "),
              "read after": "def f():\n    ERROR = None\n" + textwrap.indent(handler, "    ")
              + "    show(ERROR)\n"}[where]
    assert silent_broad(ast.parse(source)) == found


@pytest.mark.parametrize("suppress,found", [
    ("contextlib.suppress(Exception)", ["f"]), ("suppress(BaseException)", ["f"]),
    ("contextlib.suppress(OSError, Exception)", ["f"]), ("contextlib.suppress(OSError)", []),
    ("open(p)", [])])
def test_a_broad_suppress_is_a_silent_broad_handler(suppress, found):
    tree = ast.parse(f"def f():\n    with {suppress}:\n        g()\n")
    assert silent_broad(tree) == found
