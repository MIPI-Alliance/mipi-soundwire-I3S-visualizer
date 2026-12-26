"""swi3s_studio.untrusted: every number reads, under every digit limit; nesting has one limit;
a note never prints a saved value whole; the clip rule has one home."""
from __future__ import annotations

import ast
import functools
import gc
import json
import math
import os
import random
import sys
import threading
from pathlib import Path

import hostile_values as hv
import pytest
from handoff_ledger import assert_matches

pytestmark = pytest.mark.platform        # the digit limit is per Python process

_LOADS_GRID = """
import json, math, sys
import hostile_values as hv
from swi3s_studio import untrusted
FLOAT_MAX = int(sys.float_info.max)
bad = []
for literal, name in hv.NUMBERS:
    try:
        got = untrusted.loads('{"v": ' + literal + '}', source="s", max_chars=10**6)[0]["v"]
    except Exception as e:
        bad.append(f"{name}: raised {type(e).__name__}")
        continue
    if literal.lstrip("-").isdigit():
        n = len(literal.lstrip("-"))
        want_inf = n > 309 or (n == 309 and abs(int(literal)) > FLOAT_MAX)
        ok = (got == (-math.inf if literal.startswith("-") else math.inf)) if want_inf else (
            type(got) is int and str(got) == literal.lstrip("0") or got == 0)
        if not ok:
            bad.append(f"{name}: read as {type(got).__name__}")
print(json.dumps(bad))
"""


@pytest.mark.parametrize("limit", hv.LIMITS, ids=["default", "640", "0"])
def test_loads_reads_every_number(limit):
    """Every NUMBERS literal reads, under each digit limit: an integer inside float range as
    that int, every other integer as ±inf."""
    assert json.loads(hv.run_under_digit_limits(_LOADS_GRID, limit)) == []


@pytest.mark.parametrize("n", hv.NESTING)
def test_depth_is_one_rule(n):
    from swi3s_studio import untrusted
    text = "[" * n + "]" * n
    if n <= untrusted.MAX_DEPTH:
        assert untrusted.loads(text, source="nest", max_chars=10 ** 6)[0] is not None
    else:
        with pytest.raises(ValueError, match="^nest: nested deeper than"):
            untrusted.loads(text, source="nest", max_chars=10 ** 6)


_TEXT_CHARS = '"\\[]{}0123456789,: aé\n\U0001d11e'
_FLOAT_MAX = int(sys.float_info.max)


def _document(rng: random.Random, levels: int, repeated: list) -> tuple[str, object, int]:
    """A random JSON text at most `levels` deep, the value it reads as and its nesting depth
    (a value a repeated key drops counts): integers of 1 to
    5,000 digits both signs, fractions and exponents, NaN and ±Infinity, texts over the
    characters JSON is made of, and objects that name a key twice (each such key is added to
    `repeated`)."""
    kind = rng.choice(["int", "float", "const", "text", "word"]
                      + (["list", "object"] * 3 if levels else []))
    if kind == "int":
        digits = rng.choice([1, 2, 18, 308, 309, 310, 4300, 4301, 5000])
        sign = rng.choice(["", "-"])
        literal = sign + rng.choice("123456789") + "".join(
            rng.choice("0123456789") for _ in range(digits - 1))
        if digits < 309 or digits == 309 and int(literal[-309:]) <= _FLOAT_MAX:
            return literal, int(literal), 0
        return literal, -math.inf if sign else math.inf, 0
    if kind == "float":
        literal = (rng.choice(["0", "-0", "1", "-12", "9" * 400]) + rng.choice(["", ".5", ".0"])
                   + rng.choice(["", "e400", "E-400", "e+2", "e-0"]))
        literal = literal if "." in literal or "e" in literal.lower() else literal + ".25"
        return literal, float(literal), 0
    if kind == "const":
        literal = rng.choice(["NaN", "Infinity", "-Infinity"])
        return literal, float(literal), 0
    if kind == "word":
        literal = rng.choice(["true", "false", "null"])
        return literal, json.loads(literal), 0
    if kind == "text":
        text = "".join(rng.choice(_TEXT_CHARS) for _ in range(rng.randrange(12)))
        return json.dumps(text, ensure_ascii=rng.random() < 0.5), text, 0
    children = [_document(rng, levels - 1, repeated) for _ in range(rng.randrange(4))]
    depth = 1 + max((d for _t, _v, d in children), default=0)
    if kind == "list":
        return ("[" + ", ".join(t for t, _v, _d in children) + "]",
                [v for _t, v, _d in children], depth)
    keys = [rng.choice(["a", "b", "[", '"', "\\", "0"]) for _ in children]
    repeated += [k for i, k in enumerate(keys) if k in keys[:i]]
    return ("{" + ", ".join(f"{json.dumps(k)}: {t}" for k, (t, _v, _d) in zip(keys, children))
            + "}"), dict(zip(keys, (v for _t, v, _d in children))), depth


@pytest.mark.parametrize("seed", range(40))
def test_loads_reads_a_valid_document_as_its_value(seed):
    """A generated valid document reads as its value (an integer outside float range as ±inf,
    every other number as Python reads its literal, the last of a repeated key), every key
    named twice is reported, and one nested past MAX_DEPTH, by one level or by thousands, is
    refused naming its source."""
    from swi3s_studio import untrusted
    rng = random.Random(seed)
    for _ in range(25):
        repeated: list = []
        text, want, depth = _document(rng, 5, repeated)
        wrap = rng.choice([0, 0, untrusted.MAX_DEPTH - 6, untrusted.MAX_DEPTH - 1,
                           untrusted.MAX_DEPTH, untrusted.MAX_DEPTH + 1, 5000])
        text = "[" * wrap + text + "]" * wrap
        if wrap + depth > untrusted.MAX_DEPTH:
            with pytest.raises(ValueError, match=f"^d: nested deeper than {untrusted.MAX_DEPTH} "
                                                 "levels$"):
                untrusted.loads(text, source="d", max_chars=10 ** 7)
            continue
        want = functools.reduce(lambda v, _: [v], range(wrap), want)
        got, with_repeats = untrusted.loads(text, source="d", max_chars=10 ** 7)
        assert repr(got) == repr(want), text[:200]
        assert sorted(k for o in with_repeats for k in o.repeated) == sorted(repeated)


def _objects(v):
    """Every object in `v`, the values a repeated key dropped included."""
    if isinstance(v, dict):
        yield v
    for c in (v if isinstance(v, list) else [*v.values(), *getattr(v, "dropped", ())]
              if isinstance(v, dict) else ()):
        yield from _objects(c)


@pytest.mark.parametrize("seed", range(20))
def test_loads_builds_a_parsed_only_for_an_object_that_repeats_a_key(seed):
    """In a generated document every object that names a key twice reads as a `Parsed`, listed
    once in the objects `loads` returns with it, and every other object as a plain dict. A
    `Parsed` holds no attribute dictionary."""
    from swi3s_studio import untrusted
    rng = random.Random(seed)
    for _ in range(25):
        text, _want, _depth = _document(rng, 5, [])
        got, with_repeats = untrusted.loads(text, source="d", max_chars=10 ** 7)
        found = {id(o): o for o in _objects(got)}
        assert all(type(o) is dict for i, o in found.items()
                   if i not in {id(p) for p in with_repeats}), text[:200]
        assert all(type(p) is untrusted.Parsed and p.repeated and id(p) in found
                   for p in with_repeats), text[:200]
        assert len({id(p) for p in with_repeats}) == len(with_repeats)
    assert not hasattr(untrusted._parsed([("a", 0), ("a", 1)]), "__dict__")


# Complete JSON nested far past MAX_DEPTH: refused as nesting whether the parser stops at its
# own depth or reads every level and check_depth refuses the value, so the case holds however
# deep the machine's stack lets the parser go.
_PAST_THE_PARSER = "[1, " * 100_000 + "1" + "]" * 100_000
_COLLECTED = [("a value", "[1, {\"a\": 2}]", None),
              ("a repeated key", '{"a": 1, "a": {"b": 2, "b": 3}}', None),
              ("text that is not JSON", "[1, ", "not JSON"),
              ("nesting past the parser", _PAST_THE_PARSER, "nested deeper"),
              ("nesting past MAX_DEPTH", "[" * 201 + "1" + "]" * 201, "nested deeper")]


@pytest.mark.parametrize("collecting", [True, False], ids=["collector on", "collector off"])
@pytest.mark.parametrize("text, refused", [c[1:] for c in _COLLECTED],
                         ids=[c[0] for c in _COLLECTED])
def test_loads_reads_with_the_collector_off_and_leaves_it_as_it_was(text, refused, collecting,
                                                                     monkeypatch):
    """Automatic garbage collection is off while the parser builds the values and the depth is
    checked, and is as it was after `loads`, for a value read and for each refusal."""
    from swi3s_studio import untrusted
    seen = []

    def spy(real):
        def call(*a, **k):
            seen.append(gc.isenabled())
            return real(*a, **k)
        return call
    monkeypatch.setattr(untrusted, "_read_int", spy(untrusted._read_int))
    monkeypatch.setattr(untrusted, "check_depth", spy(untrusted.check_depth))
    was = gc.isenabled()
    (gc.enable if collecting else gc.disable)()
    try:
        if refused:
            with pytest.raises(ValueError, match=refused):
                untrusted.loads(text, source="s", max_chars=10 ** 6)
        else:
            untrusted.loads(text, source="s", max_chars=10 ** 6)
        assert gc.isenabled() is collecting
    finally:
        (gc.enable if was else gc.disable)()
    assert seen and not any(seen)


def test_nesting_past_the_parser_is_refused_as_nesting_however_deep_the_parser_reaches():
    """With a stack deep enough for the parser to read every level (a thread with a 128 MiB
    stack, under Windows' ceiling for a thread's stack, and a raised recursion limit),
    `_PAST_THE_PARSER` is still refused as nesting."""
    from swi3s_studio import untrusted
    got = []

    def read():
        try:
            untrusted.loads(_PAST_THE_PARSER, source="s", max_chars=10 ** 6)
        except ValueError as e:
            got.append(str(e))
    limit, size = sys.getrecursionlimit(), threading.stack_size()
    try:
        sys.setrecursionlimit(1_000_000)
        threading.stack_size(128 * 1024 * 1024)
        worker = threading.Thread(target=read)
        worker.start()
        worker.join()
    finally:
        threading.stack_size(size)
        sys.setrecursionlimit(limit)
    assert len(got) == 1 and "nested deeper" in got[0], got


def test_max_depth_reads_from_a_deep_stack():
    """Text MAX_DEPTH deep reads with 500 calls already on the stack, so a RecursionError of
    the parser is nesting deeper than MAX_DEPTH."""
    from swi3s_studio import untrusted
    text = "[" * untrusted.MAX_DEPTH + "]" * untrusted.MAX_DEPTH

    def at(frames: int):
        return at(frames - 1) if frames else untrusted.loads(text, source="s", max_chars=999)
    assert at(500)[0] is not None


def test_size_and_syntax_name_the_source():
    from swi3s_studio import untrusted
    with pytest.raises(ValueError, match="^f: over 3 characters"):
        untrusted.loads("[1, 2]", source="f", max_chars=3)
    with pytest.raises(ValueError, match="^f: not JSON"):
        untrusted.loads("[1, ", source="f", max_chars=99)


_SHOWN = ([json.loads(t) for t, _n in hv.NUMBERS if len(t) < 4000] + [
    10 ** 5000, -(10 ** 5000), list(range(10 ** 5)), {str(i): i for i in range(1000)},
    "\ud800", "x" * 10 ** 6, None, math.nan, b"bytes"])


@pytest.mark.parametrize("value", _SHOWN, ids=range(len(_SHOWN)))
def test_shown_never_raises(value):
    from swi3s_studio.untrusted import NOTE_CHARS, shown
    assert len(shown(value)) <= NOTE_CHARS + 30


@pytest.mark.parametrize("digits", [1, 59, 60, 61, 100, 308, 309, 600])
@pytest.mark.parametrize("sign", [1, -1])
def test_shown_prints_an_int_whole_or_by_its_exact_digit_count(digits, sign):
    """An int of up to NOTE_CHARS digits shows whole, a wider one as its exact digit count,
    at both ends of each width and at the powers of two between."""
    from swi3s_studio.untrusted import NOTE_CHARS, shown
    lo, hi = 10 ** (digits - 1), 10 ** digits - 1
    for v in {lo, hi, 1 << (hi.bit_length() - 1), (1 << lo.bit_length()) - 1} - {0}:
        want = str(sign * v) if digits <= NOTE_CHARS else f"a {digits}-digit number"
        assert len(str(v)) == digits and shown(sign * v) == want


@pytest.mark.parametrize("v,lo,hi,want", [
    (3, 0, 5, 3), (3.0, 0, 5, 3), (3.5, 0, 5, None), (True, 0, 5, None), ("3", 0, 5, None),
    (math.inf, 0, None, None), (math.nan, None, None, None), (6, 0, 5, None),
    (-1, 0, None, None), (10 ** 300, None, None, 10 ** 300), (1e300, 0, 5, None)])
def test_whole_reads_a_whole_number_in_its_range(v, lo, hi, want):
    from swi3s_studio.untrusted import whole
    assert whole(v, lo, hi) == want


@pytest.mark.parametrize("text,lo,hi,want", [
    ("3", 0, 5, 3), ("0", 0, 5, 0), ("6", 0, 5, None), ("03", 0, 5, None), ("+3", 0, 5, None),
    ("-1", -1, 5, None), (" 3", 0, 5, None), ("3 ", 0, 5, None), ("3.0", 0, 5, None),
    ("1_0", 0, 99, None), ("٣", 0, 5, None), ("", 0, 5, None), ("15", 0, 15, 15),
    ("100", 0, 15, None), ("9" * 309, None, None, None), ("1" * 309, None, None, int("1" * 309)),
    ("9" * 310, None, None, None), ("1" + "0" * 5000, None, None, None)],
    ids=lambda v: f"{len(v)} digits" if isinstance(v, str) and len(v) > 20 else None)
def test_whole_text_reads_plain_decimal_digits_in_range(text, lo, hi, want):
    """Only plain ASCII decimal digits with no leading zero read, an integer past float
    range none, so no text reaches int() past its digit limit."""
    from swi3s_studio.untrusted import whole_text
    assert whole_text(text, lo, hi) == want


@pytest.mark.parametrize("hi", [None, 15, 10 ** 400])
def test_whole_text_reads_a_number_as_whole_reads_the_same_json_literal(hi):
    """One rule decides an integer inside float range: each plain-digit literal reads as
    `whole` reads the value `loads` gives for it."""
    from swi3s_studio.untrusted import loads, whole, whole_text
    literals = [t for t, _ in hv.NUMBERS if t.isdigit()] + ["9" * 309, "1" * 309, "15", "16"]
    assert "9" * 309 in literals and len({len(t) for t in literals}) > 5
    for t in literals:
        assert whole_text(t, 0, hi) == whole(loads(t, source="s", max_chars=10 ** 4)[0], 0, hi), \
            len(t)


def _clip_copies(tree: ast.AST) -> list[str]:
    """The functions that cut text to a length and append an ellipsis (`t[:n] + "…"`), and
    the clip-length constants a module defines."""
    owner, inner = {}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.BinOp) and isinstance(n.left, ast.BinOp):
            inner.add(id(n.left))                 # t[:k] + "…" + t[-j:] elides a middle
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in ast.walk(fn):
                owner.setdefault(id(n), fn.name)
    found = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            found += [t.id for t in n.targets if isinstance(t, ast.Name)
                      and ("QUOTED_CHARS" in t.id or t.id == "NOTE_CHARS")]
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add) \
                and isinstance(n.left, ast.Subscript) and isinstance(n.left.slice, ast.Slice) \
                and n.left.slice.lower is None and n.left.slice.upper is not None \
                and isinstance(n.right, ast.Constant) and isinstance(n.right.value, str) \
                and n.right.value.strip() in ("\u2026", "...") and id(n) not in inner:
            found.append(owner.get(id(n), "<module>"))
    return found


def test_one_clip_rule():
    """No module but untrusted defines a clip length or cuts text to a length and appends an
    ellipsis."""
    root = Path(__file__).resolve().parent.parent / "swi3s_studio"
    seen = set()
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        if rel == "untrusted.py":
            continue
        for name in _clip_copies(ast.parse(p.read_text(encoding="utf-8"))):
            seen.add(f"{rel}::{name}")
    assert_matches("test_one_clip_rule", seen)



@pytest.mark.parametrize("v, want", [
    (5, (5.0, "")), (-1.5, (-1.5, "")), (-2, (-2.0, "")), (10, (10.0, "")),
    (10.5, (10.0, "outside -2..10; read as 10")), (-2.1, (-2.0, "outside -2..10; read as -2")),
    (math.inf, (10.0, "outside -2..10; read as 10")),
    (-math.inf, (-2.0, "outside -2..10; read as -2")),
    (10 ** 400, (10.0, "outside -2..10; read as 10")),
    (math.nan, (None, "not a number")), (True, (None, "not a number")),
    ("5", (None, "not a number")), (None, (None, "not a number")), ([5], (None, "not a number")),
])
def test_real_reads_a_number_held_to_its_range(v, want):
    from swi3s_studio import untrusted
    assert untrusted.real(v, -2.0, 10.0) == want


_FMAX = int(sys.float_info.max)


def untrusted_id(v) -> str:
    from swi3s_studio.untrusted import shown
    return shown(v)


@pytest.mark.parametrize("v,want", [
    (0, 0.0), (-3, -3.0), (1.5, 1.5), (_FMAX, float(_FMAX)), (-_FMAX, -float(_FMAX)),
    (_FMAX + 1, None), (-10 ** 400, None), (10 ** 5000, None), (math.inf, None),
    (-math.inf, None), (math.nan, None), (True, None), (False, None), ("1", None),
    (None, None), ([1], None), (sys.float_info.max, sys.float_info.max),
], ids=lambda v: untrusted_id(v))
def test_finite_reads_a_finite_real_and_nothing_else(v, want):
    from swi3s_studio import untrusted
    got = untrusted.finite(v)
    assert got == want and (got is None or type(got) is float)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
def test_a_path_that_is_no_regular_file_once_opened_is_refused(tmp_path, monkeypatch):
    """A path that names a regular file when looked up but a pipe when opened is refused by
    the open descriptor's own type, naming the source, without reading."""
    import os

    from swi3s_studio import untrusted
    regular = tmp_path / "regular.txt"
    regular.write_text("text")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    real_stat = os.stat
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: real_stat(
        regular if str(p) == str(pipe) else p, *a, **k))
    with pytest.raises(ValueError, match="settings.json: not a regular file"):
        untrusted.read_text_file(str(pipe), 1024, source="settings.json", what="settings")
