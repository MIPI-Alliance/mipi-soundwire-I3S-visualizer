"""Hostile values for the readers of saved files: the shared oracle of the untrusted-value tests.

`NUMBERS` and `TEXTS` are what a hand-edited or damaged file can hold where a number or a text
is expected; `numeric_leaves` and `string_leaves` enumerate the places a document holds them;
`splice` puts a literal into a document's text, so a huge integer never goes through
`json.dumps`; `run_under_digit_limits` runs a check in a child per PYTHONINTMAXSTRDIGITS.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Iterator

_BIG = [2 ** 31 - 1, 2 ** 31, 2 ** 32, 2 ** 53 + 1, 2 ** 63 - 1, 2 ** 63, 2 ** 64]
_DIGITS = (308, 309, 310, 400, 640, 641, 4300, 4301, 5000)


def _digits(n: int) -> str:
    return "1" + "0" * (n - 1)


# (JSON literal, name). 10**308 has 309 digits and is inside float range; 309 nines are not.
NUMBERS: list[tuple[str, str]] = (
    [(t, t) for t in ("0", "-0", "1", "-1", "1.0", "1.5", "-1.5", "true", "false", '"1"', '""',
                      "null", "[]", "{}")]
    + [(str(n), f"2^{n.bit_length() - 1}{'-1' if n & 1 else ''}") for n in _BIG]
    + [(sign + ("9" * 309 if n == 309 and nines else _digits(n)),
        f"{sign}{n}{'nines' if n == 309 and nines else ''}digits")
       for n in _DIGITS for nines in ((False, True) if n == 309 else (False,))
       for sign in ("", "-")]
    + [(t, t) for t in ("1e308", "1e400", "-1e400", "Infinity", "-Infinity", "NaN", "1e-400")])

TEXTS: list[tuple[str, str]] = [
    (json.dumps("x" * 2000), "text2000"), (json.dumps("x" * 10 ** 6), "text1e6"),
    (json.dumps("ünïcødé ✓"), "nonascii"), ('"\\ud800"', "lone_surrogate"),
    ("[" + ",".join(["0"] * 10 ** 5) + "]", "list1e5")]

NESTING = (199, 200, 201, 500, 995, 996, 1000, 100000)

# Integers past the C types a native binding converts to: each is outside an int, an unsigned
# int or a 64-bit range (bindings.cpp checkedArg).
ARGS: tuple[int, ...] = (-1, -2 ** 31 - 1, 2 ** 31, 2 ** 32, 2 ** 63, 2 ** 64, -2 ** 64)

NOTE_LIMIT = 600          # fixed text + NAMES_SHOWN × NOTE_CHARS


def leaves(doc: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    """(path, value) of every scalar in `doc`; a path is `links[1].view.grid_rows`."""
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from leaves(v, f"{path}.{k}" if path else str(k))
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            yield from leaves(v, f"{path}[{i}]")
    else:
        yield path, doc


def numeric_leaves(doc: Any) -> list[str]:
    return [p for p, v in leaves(doc) if isinstance(v, (int, float))]


def string_leaves(doc: Any) -> list[str]:
    return [p for p, v in leaves(doc) if isinstance(v, str)]


def point(path: str, name: str) -> str:
    """A ledger point: the path with every list index replaced by `*`, and the value's name."""
    return re.sub(r"\[\d+\]", "[*]", path) + "×" + name


_MARK = "\u0000SPLICE\u0000"


def _set(doc: Any, path: str, value: Any) -> Any:
    parts = re.findall(r"[^.\[\]]+|\[\d+\]", path)
    node = doc
    for part in parts[:-1]:
        node = node[int(part[1:-1])] if part.startswith("[") else node[part]
    last = parts[-1]
    if last.startswith("["):
        node[int(last[1:-1])] = value
    else:
        node[last] = value
    return doc


def splice(doc: Any, path: str, literal: str) -> str:
    """The JSON text of `doc` with the leaf at `path` replaced by `literal` as written."""
    text = json.dumps(_set(json.loads(json.dumps(doc)), path, _MARK))
    return text.replace(json.dumps(_MARK), literal)


def splice_all(doc: Any, paths: list[str], literal: str) -> str:
    """The JSON text of `doc` with every leaf in `paths` replaced by `literal`."""
    copy = json.loads(json.dumps(doc))
    for p in paths:
        _set(copy, p, _MARK)
    return json.dumps(copy).replace(json.dumps(_MARK), literal)


LIMITS = (None, "640", "0")


def run_under_digit_limits(code: str, limit: str | None) -> str:
    """Run `code` in a child with PYTHONINTMAXSTRDIGITS = `limit` (None: unset) and the tree
    and tests on its path; returns its standard output. Not under -I, which ignores the
    variable."""
    here = os.path.dirname(os.path.abspath(__file__))
    env = {k: v for k, v in os.environ.items() if k != "PYTHONINTMAXSTRDIGITS"}
    if limit is not None:
        env["PYTHONINTMAXSTRDIGITS"] = limit
    env["PYTHONPATH"] = os.pathsep.join([os.path.dirname(here), here,
                                         env.get("PYTHONPATH", "")])
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                          text=True, timeout=600)
    assert done.returncode == 0, done.stderr[-3000:]
    return done.stdout
