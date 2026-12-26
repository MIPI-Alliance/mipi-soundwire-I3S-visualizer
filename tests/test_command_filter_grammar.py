"""The Filter Expression's grammar, limits and cost.

- T-U3-gen: generated term/and/or trees, rendered to text, match a brute-force evaluation of
  the tree within the limits, raise FilterError past them, and give the same result from a
  caller nested near the recursion limit.
- T-U3-diff: free text over the grammar's alphabet matches the 3.3.1 parser and evaluator,
  frozen below as `ref_parse`/`ref_eval`, within the limits, and raises FilterError past
  them; text where `and`/`or` touches punctuation is compared with the stated grammar's own
  tokenizer (`_stated_tokens`) under the same parser instead.
- T-U3-crash: in a child process, the Commands proxy applies every shape up to 3,000 operands
  and nesting, and either filters or refuses with FilterError.
- T-U3-cost: Python calls per filtered row are bounded per shape.
- T-U3-words: operators are whole words delimited by white space or parentheses.
"""
import gc
import os
import random
import re
import subprocess
import sys
import textwrap

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from swi3s_studio.ui import command_table as ct

pytestmark = pytest.mark.gui

DEPTH, TERMS = 32, 256          # the stated limits (MAX_FILTER_DEPTH, MAX_FILTER_TERMS)


def _match(text, hay):
    return ct.compile_filter(ct.parse_filter(text))(hay)


# ---- the 3.3.1 parser and evaluator, frozen as the differential oracle ----
import re as _re  # noqa: E402

_REF_TOK_RE = _re.compile(r"\s*(\(|\)|\band\b|\bor\b)\s*", re.IGNORECASE)


def _ref_tokenize(text: str) -> list:
    toks = []
    for part in _REF_TOK_RE.split(text):
        if not part:
            continue
        s = part.strip()
        if not s:
            continue
        low = s.lower()
        if s in ("(", ")"):
            toks.append(s)
        elif low in ("and", "or"):
            toks.append(low.upper())
        else:
            toks.append(("TERM", low))
    return toks


def _ref_join(op: str, a, b):
    if a is None:
        return b
    if b is None:
        return a
    return (op, a, b)


def ref_parse(text: str, tokenize=None):
    toks = []
    depth = 0
    for t in (tokenize or _ref_tokenize)(text or ""):
        if t == ")":
            if depth == 0:
                continue                                  # unmatched ')'
            depth -= 1
        elif t == "(":
            depth += 1
        toks.append(t)
    if not toks:
        return None
    pos = 0

    def peek():
        return toks[pos] if pos < len(toks) else None

    def parse_or():
        nonlocal pos
        node = parse_and()
        while peek() == "OR":
            pos += 1
            node = _ref_join("or", node, parse_and())
        return node

    def parse_and():
        nonlocal pos
        node = parse_factor()
        while True:
            t = peek()
            if t == "AND":
                pos += 1
                node = _ref_join("and", node, parse_factor())
            elif t == "(" or isinstance(t, tuple):       # adjacency = implicit AND
                node = _ref_join("and", node, parse_factor())
            else:
                return node

    def parse_factor():
        nonlocal pos
        t = peek()
        if t == "(":
            pos += 1
            node = parse_or()
            if peek() == ")":
                pos += 1
            return node
        if isinstance(t, tuple):                          # TERM
            pos += 1
            return t
        return None                                       # operator / ')' / end: no operand

    return parse_or()


def ref_eval(node, hay: str) -> bool:
    if node is None:
        return True
    op = node[0]
    if op == "TERM":
        return node[1] in hay
    if op == "and":
        return ref_eval(node[1], hay) and ref_eval(node[2], hay)
    if op == "or":
        return ref_eval(node[1], hay) or ref_eval(node[2], hay)
    return True


def _stated_tokens(text):
    """The stated grammar's tokens, read independently of the product's tokenizer: a piece
    between white space and parentheses that is `and`/`or` (any case) is an operator."""
    toks, term = [], []

    def flush():
        t = "".join(term).strip().lower()
        if t:
            toks.append(("TERM", t))
        term.clear()
    for piece in re.split(r"([()]|\s+)", text):
        if piece in ("(", ")"):
            flush()
            toks.append(piece)
        elif piece.lower() in ("and", "or"):
            flush()
            toks.append(piece.upper())
        else:
            term.append(piece)
    flush()
    return toks


def _limits_of(text):
    """(deepest nesting, terms) of `text` by the stated grammar."""
    depth = deepest = terms = 0
    for t in _stated_tokens(text):
        if t == "(":
            depth += 1
            deepest = max(deepest, depth)
        elif t == ")":
            depth = max(0, depth - 1)
        elif isinstance(t, tuple):
            terms += 1
    return deepest, terms


# ---- T-U3-gen ----
_WORDS = ["write", "Ping", "dp0.or.1", "write-or-ping", "a&b", "ssp", "bank", "orb", "sandor",
          "x_and_y", "Read"]


def _term(rng):
    words = rng.sample(_WORDS, rng.choice((1, 1, 1, 2)))
    return rng.choice((" ", "\t", "  ")).join(words)


def _tree(rng, depth, width):
    if depth == 0 or width <= 1:
        return ("T", _term(rng))
    op = rng.choice(("all", "any"))
    n = rng.randint(2, max(2, min(width, 6)))
    return (op, [_tree(rng, depth - 1, width // n) for _ in range(n)])


def _render(node, rng):
    if node[0] == "T":
        return node[1]
    parts = ["(" + _render(c, rng) + ")" if c[0] != "T" or rng.random() < 0.2 else
             _render(c, rng) for c in node[1]]
    if node[0] == "any":
        return rng.choice((" or ", " OR ", ") or (".join(("", "")) and " or ")).join(parts)
    if all(c[0] != "T" for c in node[1]) and rng.random() < 0.5:
        return rng.choice(("", " ")).join(p if p.startswith("(") else f"({p})" for p in parts)
    return rng.choice((" and ", " AND ", "\tand\t")).join(parts)


def _brute(node, hay):
    if node[0] == "T":
        return node[1].strip().lower() in hay
    f = all if node[0] == "all" else any
    return f(_brute(c, hay) for c in node[1])


def _flat(width, op):
    return (op, [("T", _WORDS[i % len(_WORDS)] + str(i)) for i in range(width)])


def _nested(depth):
    node = ("T", "write")
    for i in range(depth):
        node = ("all" if i % 2 else "any", [node, ("T", f"ping{i}")])
    return node


def _hays(rng):
    return [" ".join(rng.sample([w.lower() for w in _WORDS] + [str(i) for i in range(300)],
                                rng.randint(1, 12))) for _ in range(12)]


def _gen_cases():
    rng = random.Random(3)
    cases = [_tree(rng, rng.randint(0, 6), rng.randint(1, 300)) for _ in range(150)]
    cases += [_flat(w, op) for w in (1, 2, 255, 256, 257, 300) for op in ("all", "any")]
    cases += [_nested(d) for d in (0, 1, 8, 31, 32, 33, 40)]
    return cases


def _rendered(i, node):
    rng = random.Random(1000 + i)
    text = _render(node, rng)
    return text, _limits_of(text)


@pytest.mark.parametrize("i", range(len(_gen_cases())))
def test_generated_trees(i):
    """Within the limits the result equals the tree's; past them FilterError; and the same
    from a caller nested near the recursion limit, leaving the frames the compiled predicate
    nests (one per group level, at most DEPTH + 1, twice over for compiling and evaluating)
    and 30 more."""
    node = _gen_cases()[i]
    text, (deep, terms) = _rendered(i, node)
    if deep > DEPTH or terms > TERMS:
        with pytest.raises(ct.FilterError, match=str(DEPTH if deep > DEPTH else TERMS)):
            ct.parse_filter(text)
        return
    rng = random.Random(i)
    hays = _hays(rng) + [node[1].strip().lower()] if node[0] == "T" else _hays(rng)
    want = [_brute(node, h) for h in hays]
    assert [_match(text, h) for h in hays] == want, text

    def deep_call(k):
        if k > 0:
            return deep_call(k - 1)
        return [_match(text, h) for h in hays]
    room = sys.getrecursionlimit() - 2 * (DEPTH + 1) - 30 - len(__import__("inspect").stack(0))
    assert deep_call(max(0, room)) == want


# ---- T-U3-diff ----
_ALPHABET = ["a", "b", "ab c", "and", "or", "AND", "(", ")", " ", "\t", "-", "."]


def _free_text(rng):
    n = rng.randint(0, 120)
    out = [rng.choice(_ALPHABET) for _ in range(n)]
    if rng.random() < 0.2:                       # deep or long: past the limits
        k = rng.choice((33, 40, 120, 299))
        out = ["("] * k + out + [")"] * rng.randint(0, k)
    if rng.random() < 0.1:
        out = [" or ".join(["a"] * rng.choice((256, 257, 300)))]
    return "".join(out)[:600 * 4]


def _touches_punctuation(text):
    return re.search(r"(?i)(?:[^\s()\w](?:and|or)\b|\b(?:and|or)[^\s()\w])", text) is not None


@pytest.mark.parametrize("seed", range(40))
def test_free_text_against_331(seed):
    rng = random.Random(seed)
    for _ in range(25):
        text = _free_text(rng)
        deep, terms = _limits_of(text)
        if deep > DEPTH or terms > TERMS:
            with pytest.raises(ct.FilterError):
                ct.parse_filter(text)
            continue
        tokenize = _stated_tokens if _touches_punctuation(text) else None
        ref = ref_parse(text, tokenize)
        for hay in ("a", "b", "ab c", "a b", "ab", "x", "a-b", "a.b", "ab c a", ""):
            assert _match(text, hay) == ref_eval(ref, hay), (text, hay)


# ---- T-U3-crash ----
_CHILD = textwrap.dedent('''
    import sys
    from PySide6.QtCore import QModelIndex
    from PySide6.QtWidgets import QApplication
    from swi3s_studio.model.registers import RegisterMap
    from swi3s_studio.session import Session
    from swi3s_studio.ui import command_table as ct
    QApplication.instance() or QApplication([])
    model = ct.CommandTableModel(list(Session.from_demo(200).commands)[:20],
                                 RegisterMap.default(), 1_000_000)
    proxy = ct.CommandFilterProxy()
    proxy.setSourceModel(model)
    shape = sys.argv[1]
    for n in map(int, sys.argv[2:]):
        text = {"or": lambda: " or ".join(f"w{i}" for i in range(n)),
                "and": lambda: " and ".join(f"w{i}" for i in range(n)),
                "adjacent": lambda: "".join(f"(w{i})" for i in range(n)),
                "or_of_and": lambda: " or ".join(f"w{i} and v{i}" for i in range(n // 2)),
                "nest": lambda: "(" * n + "w" + ")" * n,
                "unclosed": lambda: "(" * n + "w"}[shape]()
        try:
            proxy.set_text(text)
            proxy.rowCount()
            [proxy.filterAcceptsRow(r, QModelIndex()) for r in range(model.rowCount())]
            print(n, "applied", flush=True)
        except ct.FilterError:
            print(n, "refused", flush=True)
''')
_CRASH = {"or": (990, 1000, 1100, 1500, 3000), "and": (990, 1000, 1100, 1500, 3000),
          "adjacent": (990, 1000, 1100, 1500, 3000), "or_of_and": (990, 1000, 1100, 1500, 3000),
          "nest": (330, 340, 400, 3000), "unclosed": (330, 340, 400, 3000)}


@pytest.mark.parametrize("shape", sorted(_CRASH))
def test_no_crash_at_any_size(shape):
    """Each size exits cleanly, applied or refused; a size the child did not report failed."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-c", _CHILD, shape, *map(str, _CRASH[shape])],
                       capture_output=True, text=True, cwd=root, timeout=300,
                       env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": root})
    done = {int(line.split()[0]) for line in r.stdout.split("\n")
            if line.split() and line.split()[1] in ("applied", "refused")}
    assert r.returncode == 0 and done == set(_CRASH[shape]), (r.returncode, r.stderr[-800:])


# ---- T-U3-cost ----
@pytest.fixture(scope="module")
def proxy():
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.model.registers import RegisterMap
    from swi3s_studio.session import Session
    QApplication.instance() or QApplication([])
    model = ct.CommandTableModel(list(Session.from_demo(200).commands)[:5],
                                 RegisterMap.default(), 1_000_000)
    p = ct.CommandFilterProxy()
    p.setSourceModel(model)
    p.rowCount()
    return p


def _calls(proxy, text):
    """Python calls in one filterAcceptsRow of a row no term matches."""
    from PySide6.QtCore import QModelIndex
    proxy.set_text(text)
    proxy.filterAcceptsRow(0, QModelIndex())            # the row text cache is warm
    n = [0]

    def count(_frame, event, _arg):
        if event == "call":
            n[0] += 1
    sys.setprofile(count)
    try:
        proxy.filterAcceptsRow(0, QModelIndex())
    finally:
        sys.setprofile(None)
    return n[0]


def _or_of_and(g):
    return " or ".join(f"zq{i} and zr{i}" for i in range(g))


def _chain_nest(d):
    text = "zq"
    for i in range(d):
        text = f"zr{i} or ({text})" if i % 2 else f"zs{i} and ({text})"
    return text


def test_flat_chain_cost_is_constant(proxy):
    assert (_calls(proxy, " or ".join(f"zq{i}" for i in range(10)))
            == _calls(proxy, " or ".join(f"zq{i}" for i in range(256))))


@pytest.mark.parametrize("g", [2, 16, 128])
def test_or_of_and_cost(proxy, g):
    c = _calls(proxy, "zq") - 1
    assert _calls(proxy, _or_of_and(g)) <= g + 1 + c


@pytest.mark.parametrize("d", [1, 8, 32])
def test_chain_nesting_cost(proxy, d):
    c = _calls(proxy, "zq") - 1
    assert _calls(proxy, _chain_nest(d)) <= d + 1 + c


# ---- T-U3-words ----
@pytest.mark.parametrize("text,hay,want", [
    ("write-or-ping", "write-or-ping", True),       # one term: `or` touches `-`
    ("write-or-ping", "write", False),
    ("write-or-ping", "write-ping", False),
    ("dp0.or.1", "dp0.or.1", True),
    ("dp0.or.1", "dp0", False),
    ("dp0.or.1", "dp0.x.1", False),
    ("a-and-b", "a-b", False),
    ("write or ping", "ping", True),
    ("(write)or(ping)", "ping", True),
    ("write OR\tping", "ping", True),
    ("sandor", "sandor", True),
    ("write ping", "write x ping", False),            # words with no operator: one phrase
    ("write ping", "write ping", True),
    ("(write) (ping)", "ping x write", True),         # groups side by side: AND
])
def test_operators_are_whole_words(text, hay, want):
    assert _match(text, hay) is want


@pytest.mark.parametrize("text,limit", [("(" * 33 + "a", DEPTH), ("a " + "or a " * 256, TERMS)],
                         ids=["depth", "terms"])
def test_the_refusal_names_the_limit(text, limit):
    with pytest.raises(ct.FilterError, match=f"at most {limit} are read"):
        ct.parse_filter(text)


# ---- the proxy and the window ----
def test_set_text_past_a_limit_changes_nothing(proxy):
    proxy.set_text("zq")
    with pytest.raises(ct.FilterError):
        proxy.set_text("(" * 33 + "a")
    assert proxy.filter_text() == "zq" and proxy.rowCount() == 0


@pytest.fixture(scope="module")
def win():
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.main_window import MainWindow
    QApplication.instance() or QApplication([])
    w = MainWindow()
    w.load_demo()
    yield w
    w.close()
    w.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    w.__dict__.clear()                    # what the window's cancelled timers still hold
    gc.collect()


@pytest.mark.parametrize("depth", [33, 330, 3000])
def test_a_typed_expression_past_a_limit_keeps_the_filter_in_use(win, depth):
    win._filter_expression_box()
    win._expr_edit.setText("ping")
    win._apply_expr_filter()
    win._expr_edit.setText("(" * depth + "write")
    win._apply_expr_filter()
    assert win._cmd_proxy.filter_text() == "ping"
    assert "at most 32" in win._expr_note.text()
    assert win._expr_edit.text() == "(" * depth + "write"


@pytest.mark.parametrize("depth", [33, 330, 3000])
def test_a_restored_expression_past_a_limit_is_kept_and_reported(win, depth):
    """The other criteria are restored, no text filter applies, the text is held as
    refused, and the status line says why."""
    win._filter_expression_box()
    text = "(" * depth + "write"
    snap = {**win._filter_snapshot(), "errors_only": True, "text": text}
    win._restore_filters(snap)
    p = win._cmd_proxy
    assert p.filter_text() == "" and p.refused_text == text and "at most 32" in p.refusal
    assert win._errors_only_act.isChecked()
    assert "not applied" in win._status.text() and win._expr_edit.text() == text
    win._restore_filters({**snap, "errors_only": False, "text": "ping"})
    assert p.filter_text() == "ping" and p.refused_text == ""
