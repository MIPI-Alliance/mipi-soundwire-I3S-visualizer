"""Integer widths in the native core.

A row, a sample index or a count has the same domain on every platform, the one
`session.DECODE_INPUT_DOMAINS` states (up to 2**63-1), and a C `long` is 32 bits on Windows.
So no source under native/ declares a bare `long` (nor `unsigned long`): a value whose domain
passes 2**31 is `std::int64_t` or `long long`, and one a rule bounds below 2**31 takes a
32-bit fixed-width type. Outside the rule: Demo.cpp, and a header under native/swi3score/compat/
that mirrors an external interface keeps that interface's types. A row past 2**31 survives a
setter and decode_symbols on every platform.
"""
import re
from pathlib import Path

import pytest
import swi3score

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native"
OUTSIDE = {"swi3score/Demo.cpp"}
_SOURCES = (".c", ".cc", ".cpp", ".h", ".hpp")
_COMMENT_OR_STRING = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'',
                                re.S)
_BARE_LONG = re.compile(r"(?<!long )\blong\b(?!\s+(?:long|double)\b)")


def bare_longs(text: str) -> list[int]:
    """The 1-based lines of `text` (C++ source) that declare a bare `long`, comments and
    literals aside."""
    code = _COMMENT_OR_STRING.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
    return [code.count("\n", 0, m.start()) + 1 for m in _BARE_LONG.finditer(code)]


def _governed():
    for path in sorted(NATIVE.rglob("*")):
        rel = path.relative_to(NATIVE).as_posix()
        if (path.suffix in _SOURCES and rel not in OUTSIDE
                and not rel.startswith("swi3score/compat/")):
            yield rel, path


def test_no_native_source_declares_a_bare_long():
    found = {rel: lines for rel, path in _governed()
             if (lines := bare_longs(path.read_text(encoding="utf-8")))}
    assert not found, found


def test_the_rule_sees_a_long_in_code_and_not_in_prose():
    assert bare_longs("long a;\nunsigned long b;\nstd::map<int, long> c;\n") == [1, 2, 3]
    assert bare_longs('long long a; long double b;\n// a long run\n"too long"; /* long */\n') == []
    assert list(_governed()), "the rule governs the core's sources"


@pytest.mark.parametrize("row", [2 ** 31, 2 ** 32 + 7, 2 ** 63 - 1])
def test_a_row_past_2_31_survives_the_ssp_row_setter(row):
    st = swi3score.DecoderSettings()
    st.ssp_row = row
    assert st.ssp_row == row


def test_a_row_base_past_2_31_shifts_every_symbols_row_by_itself():
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    d = swi3score.Decoder(swi3score.MemorySampleSource(swi3score.make_demo_levels(64),
                                                       98_304_000, 4), st)
    d.run()
    seg = d.segments()[-1]
    cols, origin = seg["column_count"], seg["start_ui"]

    def rows(base):
        src = swi3score.MemorySampleSource(swi3score.make_demo_levels(64), 98_304_000, 4)
        return [x["row"] for x in swi3score.decode_symbols(src, cols, 50, origin, origin, base)]
    near, far = rows(0), rows(2 ** 31 + 5)
    assert near and far == [r + 2 ** 31 + 5 for r in near]
