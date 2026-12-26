"""One copy of each structural-test rule: tools/pydefs.py names the definition that owns a
node, and `handoff_ledger.assert_ratchet` checks an exemption list.

The walk is checked over each shape a definition takes; the structure is checked over tests/
and tools/: no module but pydefs.py matches a node against both a function and a class
definition in one `isinstance`, and every exemption list (a module-level dict whose values are
(owner step, count) pairs, `OWNER_STEP`) is checked by `assert_ratchet`.
"""
from __future__ import annotations

import ast
import sys
from collections import Counter
from pathlib import Path

import pytest
from handoff_ledger import OWNER_STEP, assert_matches, assert_ratchet

_ROOT = Path(__file__).resolve().parent.parent
sys.path.append(str(_ROOT / "tools"))
import exception_paths as ep  # noqa: E402
import pydefs  # noqa: E402
import test_broad_handlers as broad  # noqa: E402

_SHAPES = '''\
import functools
x = len("module")


@functools.lru_cache(maxsize=len("decorator"))
def top(a=len("default")):
    def nested():
        return len("nested")
    return lambda: len("lambda")


class C:
    attr = len("class body")

    def method(self):
        class Local:
            def m(self):
                return len("local method")
        return Local


if x:
    def guarded():
        try:
            return len("guarded")
        except ValueError:
            pass
'''
# each string constant -> the dotted name of the definition that owns it
_OWNERS = {"module": pydefs.MODULE, "decorator": "top", "default": "top", "nested": "top.nested",
           "lambda": "top", "class body": "C", "local method": "C.method.Local.m",
           "guarded": "guarded"}


def test_each_node_is_owned_by_its_innermost_definition():
    """A definition owns its body, decorators and defaults; a lambda is none; a def inside an
    `if` or a class inside a method is found; the top level is MODULE."""
    tree = ast.parse(_SHAPES)
    owner = pydefs.owners(tree)
    got = {n.value: owner[id(n)] for n in ast.walk(tree)
           if isinstance(n, ast.Constant) and n.value in _OWNERS}
    assert got == _OWNERS


def test_two_definitions_sharing_a_dotted_name_are_two_owners():
    tree = ast.parse("class C:\n    @property\n    def x(self):\n        return 'get'\n"
                     "    @x.setter\n    def x(self, v):\n        return 'set'\n")
    owner = pydefs.owner_defs(tree)
    got = {n.value: owner[id(n)] for n in ast.walk(tree) if isinstance(n, ast.Constant)}
    assert got["get"].qual == got["set"].qual == "C.x" and got["get"] is not got["set"]
    assert got["get"].node.lineno == 3 and got["set"].node.lineno == 6


def _deep(depth: int) -> str:
    """A broad handler of a method whose call argument is an attribute chain `depth` long."""
    return ("class C:\n    def m(self):\n        try:\n            g()\n"
            "        except Exception as e:\n            h(a" + ".b" * depth + ", e)\n")


def _deepest() -> int:
    """The longest chain `_deep` holds that ast.parse accepts on this interpreter, at the
    recursion limit it runs under."""
    lo, hi = 1, 1 << 16
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            ast.parse(_deep(mid))
            lo = mid
        except (RecursionError, MemoryError, SyntaxError):
            hi = mid - 1
    return lo


def test_every_walk_pydefs_feeds_reads_the_deepest_source_ast_parse_accepts():
    """pydefs and the walks over what it gives (exception_paths' targets, the broad-handler
    check) are iterative: the deepest tree ast.parse gives is read, never a RecursionError."""
    source = _deep(_deepest())
    tree = ast.parse(source)
    assert [d.qual for d in pydefs.defs(tree)] == ["C", "C.m"]
    assert {pydefs.owners(tree)[id(n)] for n in ast.walk(tree)
            if isinstance(n, ast.ExceptHandler)} == {"C.m"}
    found = ep.targets("m.py", source, ep.Change({4}, set()))
    assert [(t.func, t.what) for t in found] == [("C.m", "except Exception")]
    assert broad.silent_broad(tree) == []
    typed = source.replace("except Exception as e:\n            h(a", "except (a").replace(
        ", e)\n", "):\n            pass\n")
    found = ep.targets("m.py", typed, ep.Change({4}, set()))
    assert [t.what[:12] for t in found] == ["except a.b.b"] and len(found[0].what) > 2 * 100


def test_inline_leaves_out_each_def_class_and_lambda():
    body = ast.parse("a()\ndef f():\n    b()\nclass C:\n    c()\nx = lambda: d()\n"
                     "if e():\n    g()\n").body
    assert sorted(n.func.id for n in pydefs.inline(body) if isinstance(n, ast.Call)) == \
        ["a", "e", "g"]


def test_defs_are_outer_before_inner_with_their_parent():
    found = [(d.qual, d.parent.qual if d.parent else None, d.is_function)
             for d in pydefs.defs(ast.parse(_SHAPES))]
    assert found == [("top", None, True), ("top.nested", "top", True), ("C", None, False),
                     ("C.method", "C", True), ("C.method.Local", "C.method", False),
                     ("C.method.Local.m", "C.method.Local", True), ("guarded", None, True)]


@pytest.mark.parametrize("found,ok", [
    ({"a": 2, "b": 1}, True), ({"a": 3, "b": 1}, False), ({"a": 1, "b": 1}, False),
    ({"a": 2}, False), ({"a": 2, "b": 1, "c": 1}, False), ({}, False)],
    ids=["equal", "one-more", "one-fewer", "one-gone", "one-new", "none"])
def test_the_ratchet_fails_on_a_new_site_and_on_a_stale_entry(found, ok):
    exempt = {"a": ("P3 model", 2), "b": ("P9 uix", 1)}
    if ok:
        assert_ratchet("sites", Counter(found), exempt)
    else:
        with pytest.raises(AssertionError, match="new|gone"):
            assert_ratchet("sites", Counter(found), exempt)


def test_an_entry_without_an_owner_step_fails():
    with pytest.raises(AssertionError, match="no owner step"):
        assert_ratchet("sites", Counter({"a": 1}), {"a": ("later", 1)})


def test_the_ledger_is_the_ratchet_over_points():
    with pytest.raises(AssertionError, match="no-such-point"):
        assert_matches("test_one_clip_rule", {"no-such-point"})


def _sources():
    for top in ("tests", "tools"):
        for p in sorted((_ROOT / top).rglob("*.py")):
            yield p.relative_to(_ROOT).as_posix(), ast.parse(p.read_text(encoding="utf-8"))


def _walks(tree: ast.AST) -> list[int]:
    """The lines of each `isinstance` that matches a function and a class definition at once."""
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and \
                n.func.id == "isinstance" and len(n.args) == 2:
            names = {getattr(t, "attr", getattr(t, "id", "")) for t in ast.walk(n.args[1])}
            if "ClassDef" in names and names & {"FunctionDef", "AsyncFunctionDef"}:
                out.append(n.lineno)
    return out


def _exemption_lists(tree: ast.Module) -> list[str]:
    """The module-level dicts whose values are all (owner step, integer) pairs."""
    out = []
    for n in tree.body:
        value = n.value if isinstance(n, (ast.Assign, ast.AnnAssign)) else None
        target = (n.targets[0] if isinstance(n, ast.Assign) else n.target) if value else None
        if not isinstance(value, ast.Dict) or not value.values or \
                not isinstance(target, ast.Name):
            continue
        if all(isinstance(v, ast.Tuple) and len(v.elts) == 2 and
               all(isinstance(e, ast.Constant) for e in v.elts) and
               isinstance(v.elts[0].value, str) and OWNER_STEP.match(v.elts[0].value) and
               type(v.elts[1].value) is int
               for v in value.values):
            out.append(target.id)
    return out


def _ratcheted(tree: ast.AST) -> set[str]:
    return {a.id for n in ast.walk(tree) if isinstance(n, ast.Call) and
            getattr(n.func, "id", None) == "assert_ratchet" for a in ast.walk(n) if
            isinstance(a, ast.Name)}


def test_one_definition_walk_and_one_ratchet():
    walks = {rel: lines for rel, tree in _sources() if rel != "tools/pydefs.py"
             if (lines := _walks(tree))}
    assert walks == {}, "name a node's definition with tools/pydefs.py"
    unchecked = {rel: names for rel, tree in _sources()
                 if (names := sorted(set(_exemption_lists(tree)) - _ratcheted(tree)))}
    assert unchecked == {}, "check an exemption list with handoff_ledger.assert_ratchet"


@pytest.mark.parametrize("source,walks,lists", [
    ("isinstance(n, (ast.FunctionDef, ast.ClassDef))", [1], []),
    ("isinstance(n, ast.FunctionDef) or isinstance(n, ast.ClassDef)", [], []),
    ("_L = {'a': ('P3 model', 1)}\nassert_ratchet('x', c, _L)", [], []),
    ("_L = {'a': ('P3 model', 1)}\nok(c, _L)", [], ["_L"]),
    ("_L = {'a': ('P3 model', 'x')}", [], []), ("_L = {'a': ('a field', 2)}", [], [])])
def test_the_structure_check_reads_each_form(source, walks, lists):
    tree = ast.parse(source)
    assert _walks(tree) == walks
    assert sorted(set(_exemption_lists(tree)) - _ratcheted(tree)) == lists
