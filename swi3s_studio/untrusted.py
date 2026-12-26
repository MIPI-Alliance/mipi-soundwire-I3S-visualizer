"""Values read from a file the user hands over: one rule for numbers, nesting and notes.

A file's bytes become text by `decode_text`. A reader never raises on a value. It returns
the value read, or None, and its caller reports the reason as an import note. Only a text
that cannot be read at all raises: ValueError naming its source, for text past the reader's
size limit, nesting past `MAX_DEPTH`, or text that is not JSON. A note prints a saved value
only through `shown`, `clipped` or `quoted`.

After `loads`, a number is an int inside the range of a float, or a float (±inf and nan
included): every integer literal outside that range reads as ±inf, so `float()` and
`math.isfinite()` hold on every number read, under every PYTHONINTMAXSTRDIGITS.

Reading is the JSON parser and one pass over the values it built, so it is linear in the
text: the parser hands each integer literal to `_read_int` as its digits, and text nested
deeper than the parser goes is refused from its RecursionError. `loads` runs on the main
thread only.
"""
from __future__ import annotations

import codecs
import gc
import json
import operator
import os
import re
import stat
import sys
from itertools import chain
from typing import Any, Callable, List, Optional, Sequence, Tuple, TypeVar

MAX_DEPTH = 200                     # the deepest nesting read; the parser goes deeper
NOTE_CHARS = 60                     # the most characters of a saved text a note shows

_FLOAT_MAX = int(sys.float_info.max)
_FLOAT_DIGITS = len(str(_FLOAT_MAX))          # 309: the longest integer inside float range
_EXACT_BITS = 2000                  # str() prints an int this wide under every digit limit
_D = TypeVar("_D", bound=Optional[bool])


class Parsed(dict):
    """A JSON object that names a key more than once, as `loads` reads it: `repeated` lists
    each key named again (the last value is kept, and `dropped` holds the earlier ones), and
    `reported` is set once a note names them. Every other object reads as a plain dict."""
    __slots__ = ("repeated", "dropped", "reported")
    repeated: List[str]
    dropped: List[Any]
    reported: bool


def _parsed(items: Sequence[Tuple[str, Any]]) -> Parsed:
    out = Parsed()
    out.repeated, out.dropped, out.reported = [], [], False
    for k, v in items:
        if k in out:
            out.repeated.append(k)
            out.dropped.append(out[k])
        out[k] = v
    return out


def repeats(mapping) -> List[str]:
    """The keys `mapping` named twice in its text, marked as reported."""
    if not isinstance(mapping, Parsed):
        return []
    mapping.reported = True
    return mapping.repeated


def check_depth(value, *, source: str) -> None:
    """Raise ValueError("<source>: nested deeper than MAX_DEPTH levels") when `value` nests
    lists and mappings deeper than MAX_DEPTH (a scalar is 0 deep, [] is 1), counting the
    values a `Parsed` dropped, so the depth is the text's. Each container is visited once,
    down to MAX_DEPTH + 1 levels."""
    level = [value] if isinstance(value, (list, dict)) else []
    for _ in range(MAX_DEPTH + 1):
        if not level:
            return
        level = [c for v in level for c in (v if isinstance(v, list) else _held(v))
                 if isinstance(c, (list, dict))]
    raise _too_deep(source)


def _held(mapping: dict):
    if isinstance(mapping, Parsed):
        return chain(mapping.values(), mapping.dropped)
    return mapping.values()


def _too_deep(source: str) -> ValueError:
    return ValueError(f"{source}: nested deeper than {MAX_DEPTH} levels")


def int_as_read(v: int) -> int | float:
    """Int `v` as `loads` reads its literal: itself inside a float's range (a magnitude of at
    most the largest float, 2^1024 - 2^971), else ±inf with its sign."""
    if -_FLOAT_MAX <= v <= _FLOAT_MAX:
        return v
    return float("inf") if v > 0 else float("-inf")


def _read_int(literal: str) -> int | float:
    """An integer literal, by `int_as_read`. int() never sees more digits than the largest
    float's, so no digit limit applies."""
    if len(literal) - (literal[0] == "-") > _FLOAT_DIGITS:
        return float("-inf") if literal[0] == "-" else float("inf")
    return int_as_read(int(literal))


def loads(text: str, *, source: str, max_chars: int) -> Tuple[Any, List[Parsed]]:
    """`text` as JSON values, and every object in it that names a key twice (`Parsed`).
    Raises ValueError("<source>: …") only for text over `max_chars` characters, nested
    deeper than MAX_DEPTH (`check_depth`, or past the parser's own depth) or not JSON.
    Automatic garbage collection is off while it reads, and back as it was after.
    Call it on the main thread only: the parser recurses up to the interpreter's recursion
    limit, and a worker thread's stack can end before that limit is reached, which crashes
    the process instead of raising RecursionError."""
    if len(text) > max_chars:
        raise ValueError(f"{source}: over {max_chars:,} characters, too large to read")
    with_repeats: List[Parsed] = []

    def pairs(items):
        out = dict(items)
        if len(out) == len(items):
            return out
        with_repeats.append(_parsed(items))
        return with_repeats[-1]
    collecting = gc.isenabled()
    gc.disable()                    # the values being built hold no cycle for it to find
    try:
        try:
            value = json.loads(text, object_pairs_hook=pairs, parse_int=_read_int)
        except RecursionError:
            raise _too_deep(source) from None
        except ValueError as e:
            raise ValueError(f"{source}: not JSON ({e})") from None
        check_depth(value, source=source)
    finally:
        if collecting:
            gc.enable()
    return value, with_repeats


def whole(v, lo: Optional[int] = None, hi: Optional[int] = None) -> Optional[int]:
    """`v` as an int in lo..hi (None: no bound) when it is an integer (an int or any integer
    type, `operator.index`) or a float with no fraction; None for a bool, text, a fraction,
    ±inf, nan or a number outside the range."""
    if isinstance(v, bool):
        return None
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")) or v != int(v):
            return None
        v = int(v)
    else:
        try:
            v = operator.index(v)
        except TypeError:
            return None
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        return None
    return v


def checked_index(v, n: int, what: str) -> int:
    """`v` as a position in a sequence of `n` items: an int, or any integer type
    (`operator.index`), in 0..n-1. TypeError for a bool, a float, text or anything else;
    IndexError for a position outside 0..n-1, a negative one included. Each names `what`."""
    if isinstance(v, bool):
        raise TypeError(f"a {what} index is a whole number, not {shown(v)}")
    try:
        i = operator.index(v)
    except TypeError:
        raise TypeError(f"a {what} index is a whole number, not {shown(v)}") from None
    if not 0 <= i < n:
        raise IndexError(f"no {what} at index {shown(i)} (have {n})")
    return i


def checked_whole(v, lo: int, hi: int, what: str) -> int:
    """`v` as an argument that must be a whole number in lo..hi (`whole`). ValueError naming
    `what`, the value (`shown`) and the range for anything else: a bool, a fraction, ±inf,
    nan, text, None, or a number outside lo..hi."""
    got = whole(v, lo, hi)
    if got is None:
        raise ValueError(f"{what} {shown(v)} is not a whole number in {lo}..{hi}")
    return got


def finite(v) -> Optional[float]:
    """`v` as a float when it is an int or float inside the float range and finite; None for
    a bool, text, ±inf, nan, an integer past the float range or anything else."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, int):
        return float(v) if abs(v) <= _FLOAT_MAX else None
    return v if v - v == 0.0 else None


def real(v, lo: float, hi: float) -> Tuple[Optional[float], str]:
    """(`v` as a float held to lo..hi, a note): an int or float is read as itself, or as the
    end of the range it lies past (±inf and an integer past the float range included), with
    the note "outside lo..hi; read as <end>"; the note is "" when nothing was clamped. NaN, a
    bool, text or anything else reads as (None, "not a number")."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None, "not a number"
    for end, past in ((lo, v < lo), (hi, v > hi)):
        if past:
            return float(end), f"outside {lo:g}..{hi:g}; read as {end:g}"
    return float(v), ""


def whole_text(text: str, lo: Optional[int] = None,
               hi: Optional[int] = None) -> Optional[int]:
    """`text` as an int in lo..hi (`whole`) when it is decimal ASCII digits with no sign,
    space, separator or leading zero, read as `loads` reads an integer literal (`_read_int`);
    None for any other text."""
    if not (text.isascii() and text.isdigit()) or (len(text) > 1 and text[0] == "0"):
        return None
    return whole(_read_int(text), lo, hi)


def flag(v) -> Optional[bool]:
    """`v` when it is a JSON true or false; None for anything else."""
    return v if isinstance(v, bool) else None


def saved_flag(mapping: dict, key: str, default: _D) -> Tuple[bool | _D, bool]:
    """(mapping[key], True) when it is a JSON true or false; (default, True) when `key` is
    absent; (default, False) for any other value, null included: its caller notes `key`."""
    if key not in mapping:
        return default, True
    v = flag(mapping[key])
    return (default, False) if v is None else (v, True)


def row(v, *fields: Callable[[Any], Any]) -> Optional[list]:
    """`v` as a list of exactly len(fields) entries, each read by its field reader; None when
    `v` is not such a list or any entry reads as None."""
    if not isinstance(v, list) or len(v) != len(fields):
        return None
    out = [read(x) for read, x in zip(fields, v)]
    return None if any(x is None for x in out) else out


def clipped(text: str) -> str:
    """`text` as a note shows it: whole when it has at most NOTE_CHARS characters, else its
    first NOTE_CHARS - 1 characters and an ellipsis."""
    return text if len(text) <= NOTE_CHARS else text[:NOTE_CHARS - 1] + "\u2026"


def quoted(text: str) -> str:
    """`text` as a note quotes a file's cell: the repr of `clipped(text)`."""
    return repr(clipped(text))


def shown(v) -> str:
    """Any saved value as a note prints it, never longer than NOTE_CHARS + 30 characters and
    never raising: text clipped and quoted; an int whole up to NOTE_CHARS digits, past that
    by its digit count (exact for every int `loads` reads, about for one over 600 digits); a
    list or mapping by its length; anything else by its clipped repr."""
    if isinstance(v, str):
        return quoted(v)
    if isinstance(v, int) and not isinstance(v, bool):
        if v.bit_length() > _EXACT_BITS:
            return f"a number of about {int(v.bit_length() * 0.30103)} digits"
        text = str(v)
        digits = len(text.lstrip("-"))
        return text if digits <= NOTE_CHARS else f"a {digits}-digit number"
    if isinstance(v, list):
        return f"a list of {len(v):,} entries"
    if isinstance(v, dict):
        return f"a mapping of {len(v):,} entries"
    return clipped(repr(v))


def _read_regular(path, nbytes: int, source: str) -> bytes:
    """The first `nbytes` bytes of the regular file at `path`. ValueError naming `source` for
    a path that is not a regular file (refused before it is opened, so a pipe cannot stall
    the read); OSError when the file cannot be read."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError(f"{source}: not a regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError(f"{source}: not a regular file")
        return f.read(nbytes)


def read_text_file(path, max_bytes: int, *, source: str, what: str) -> Tuple[str, List[str]]:
    """(text, notes) of the file at `path` (`decode_text`), read no further than `max_bytes`
    + 1 bytes. ValueError naming `source` for a path that is not a regular file and for a
    file over `max_bytes`, which is "too large for `what`"; OSError when the file cannot be
    read."""
    raw = _read_regular(path, max_bytes + 1, source)
    if len(raw) > max_bytes:
        raise ValueError(f"{source}: too large for {what} (over {max_bytes:,} bytes)")
    return decode_text(raw)


def read_text_head(path, nbytes: int, *, source: str) -> Tuple[str, bool]:
    """(the text of the first `nbytes` bytes of the file at `path`, whether the file goes on
    past them), read as `read_text_file` reads the whole file: `decode_text`, with a character
    the cut divides left out. ValueError and OSError as `read_text_file`."""
    raw = _read_regular(path, nbytes + 1, source)
    cut = len(raw) > nbytes
    return decode_text(raw[:nbytes], whole=not cut)[0], cut


def _decoded(data: bytes, enc: str, whole: bool) -> str:
    """`data.decode(enc)`; unless `whole`, an error at the end of `data` that more bytes could
    complete reads `data` up to the character it begins."""
    if enc == "utf-8-sig":
        data, enc = data.removeprefix(codecs.BOM_UTF8), "utf-8"
    try:
        return data.decode(enc)
    except UnicodeDecodeError as exc:
        if whole or exc.end != len(data) or exc.reason not in ("unexpected end of data",
                                                               "truncated data"):
            raise
        return data[:exc.start].decode(enc)


def decode_text(data: bytes, whole: bool = True) -> Tuple[str, List[str]]:
    """(text, notes) of the bytes of a text file the user hands over. A byte-order mark
    (UTF-8, UTF-16, UTF-32) or valid UTF-8 decides; otherwise the XML declaration's encoding, then
    Windows-1252, then Latin-1. A file that was not UTF-8 says which encoding it was read
    as, so a wrong guess shows in the import warnings. With `whole` false, `data` is the
    start of a file: the bytes at its end that could begin a character are left out."""
    boms = ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
            (codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"),
            (codecs.BOM_UTF16_BE, "utf-16"))
    tries: List[str] = [enc for bom, enc in boms if data.startswith(bom)][:1]
    tries.append("utf-8")
    decl = re.match(rb"\s*<\?xml[^>]*encoding\s*=\s*[\"']([\w.:-]+)[\"']", data)
    if decl:
        tries.append(decl.group(1).decode("ascii"))
    tries += ["cp1252", "latin-1"]
    for enc in tries:
        try:
            text = _decoded(data, enc, whole)
        except (UnicodeDecodeError, LookupError):
            continue
        if enc in ("utf-8", "utf-8-sig", "utf-16", "utf-32"):
            return text, []
        return text, [f"the file is not UTF-8: read as {enc}"]
    raise AssertionError("latin-1 decodes any bytes")      # pragma: no cover
