"""Every config CSV cell is read by one grammar and its field's policy (tests/csv_cells.py):
a cell that fully matches a number form is that exact number, anything else is not a number;
a number outside its field's domain is kept as its low bits, disables the port, is clamped or
unsets the field, as the field says, and every cell not read as written is reported.
`read_config(text)` is the same reading as the path bindings, with each cell's status."""
import csv
import io

import csv_cells as cc
import pytest
import swi3score
from config_text import text_of
from csv_cells import FIELDS, PORT

with open(__import__("os").path.join(__import__("os").path.dirname(__file__), "fixtures",
                                     "flow_control_demo.csv"), encoding="utf-8") as fh:
    BASE = fh.read()

CASES = [pytest.param(f, raw, id=f"{f.row}-{raw.encode('unicode_escape').decode()[:40]}")
         for f in FIELDS for raw in cc.forms(f)]


def _read_path(text, tmp_path):
    path = tmp_path / "config.csv"
    path.write_bytes(text.encode("utf-8"))
    return swi3score.read_config(text_of(str(path))).fields, swi3score.read_config(text_of(str(path))).warnings


@pytest.mark.parametrize("field, raw", CASES)
def test_cell_reads_by_its_field_policy(field, raw, tmp_path):
    fields, warnings = _read_path(cc.with_cell(BASE, field, raw), tmp_path)
    want, status = field.read(raw)
    if field.attr is not None:
        assert cc.value(fields, field) == want
    t = raw.strip()
    written = cc.whole(t) if field.policy not in ("flag", "unset") else None
    named = [w for w in warnings if field.row in w and (t[:20] in w or f" {written}" in w)]
    if status in (cc.NOT_A_NUMBER, cc.OUT_OF_DOMAIN):
        assert named, warnings
    elif status == cc.BLANK:
        assert [w for w in warnings if w.startswith(f"{field.row}: ") and "blank" in w], warnings
    else:
        assert not [w for w in warnings if f"'{t}'" in w], warnings


@pytest.mark.parametrize("field, raw", CASES)
def test_read_config_is_the_path_reading(field, raw, tmp_path):
    text = cc.with_cell(BASE, field, raw)
    fields, warnings = _read_path(text, tmp_path)
    read = swi3score.read_config(text)
    assert read.fields == fields
    assert read.warnings == warnings
    cell = [c for c in read.cells if c[1] == field.row and c[2] == cc.column(field)]
    assert [c[5] for c in cell] == [field.read(raw)[1]]
    assert cell[0][3] == raw
    want = field.cell(raw)
    assert (cell[0][4] == want) and (type(cell[0][4]) is type(want) or field.policy == "flag")


SPACES = [chr(c) for c in range(0x110000) if chr(c).isspace()]
NOT_SPACES = [chr(c) for c in range(0x3100) if not chr(c).isspace() and not 0xD800 <= c < 0xE000
              and chr(c) not in ',"\r\n'] + ["﻿", "​", "᠎", "�", "\U0001F600"]


def test_the_trimmed_characters_are_pythons_white_space():
    interval = next(f for f in FIELDS if f.row == "Interval_REG")
    for ch in SPACES:
        if ch in "\r\n":
            continue
        read = swi3score.read_config(cc.with_cell(BASE, interval, f"{ch}7{ch}"))
        assert read.fields["dataports"][PORT]["interval"] == 7, repr(ch)
    for ch in NOT_SPACES:
        if ch.isdigit() or ch in "+-":
            continue
        read = swi3score.read_config(cc.with_cell(BASE, interval, f"{ch}7"))
        status = [c[5] for c in read.cells if c[1] == "Interval_REG" and c[2] == PORT + 1]
        assert status == [cc.NOT_A_NUMBER], repr(ch)


EMPTY_KEY_ROWS = {
    ",,,": 0, ",": 0, '""': 0, '"",""': 0, ",1": 1, "   ,  ": 0, "\t,\t": 0, ",,,\r\n": 0,
    " ,1": 1, " ,,,7": 1,
}


@pytest.mark.parametrize("row", sorted(EMPTY_KEY_ROWS), ids=lambda r: r.encode("unicode_escape").decode())
def test_a_row_with_no_field_name(row):
    base = swi3score.read_config(BASE).warnings
    warnings = swi3score.read_config(BASE + row + "\n").warnings
    assert not [w for w in warnings if "not a config field" in w]
    extra = [w for w in warnings if w not in base]
    assert len(extra) == EMPTY_KEY_ROWS[row], warnings
    if extra:
        assert extra[0] == f"Line {BASE.count(chr(10)) + 1} has values but no field name; it is ignored."


@pytest.mark.parametrize("rows", [1, 2, 3, 4, 20_000])
def test_rows_with_no_field_name_are_one_warning_listing_three(rows):
    """However many rows hold values and no field name, one warning names the first three
    lines and counts the rest."""
    first = BASE.count("\n") + 1
    warnings = swi3score.read_config(BASE + ",1\n" * rows).warnings
    lines = [str(first + i) for i in range(min(rows, 3))]
    named = ", ".join(lines) + (f" and {rows - 3} more" if rows > 3 else "")
    want = (f"Line {named} has values but no field name; it is ignored." if rows == 1 else
            f"Lines {named} have values but no field name; they are ignored.")
    assert [w for w in warnings if "no field name" in w] == [want]


KEY_FORMS = [lead + key + trail for lead in ("", " ", "\t", "\u3000")
             for key in ("Interval_REG", '"Interval_REG"', '"Interval_REG" ', '"Interval_"REG')
             for trail in ("", " ")]


@pytest.mark.parametrize("key", KEY_FORMS, ids=lambda k: k.encode("unicode_escape").decode())
def test_a_key_reads_as_pythons_csv_reader_reads_it(key):
    """A key is the first cell as Python's csv reader (newline='') splits the row, trimmed: a
    quote after white space is a character of the key."""
    lines = BASE.splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if line.startswith("Interval_REG,"))
    lines[at] = key + lines[at][len("Interval_REG"):]
    text = "".join(lines)
    row = list(csv.reader(io.StringIO(text, newline="")))[at]
    read = swi3score.read_config(text)
    base = swi3score.read_config(BASE)
    unknown = [w for w in read.warnings if "not a config field" in w]
    if row[0].strip() == "Interval_REG":
        assert read.fields["dataports"] == base.fields["dataports"] and not unknown
    else:
        assert unknown and row[0].strip() in unknown[0], (row[0], unknown)


def test_a_byte_order_mark_mid_file_is_a_character_of_the_key():
    warnings = swi3score.read_config(BASE + "﻿,1\n").warnings
    assert [w for w in warnings if "﻿" in w and "not a config field" in w]


def test_the_shipped_config_reads_every_cell_as_written():
    read = swi3score.read_config(BASE)
    assert {c[5] for c in read.cells} == {cc.AS_WRITTEN}
    assert not [w for w in read.warnings if "not a valid value" in w or "outside" in w]
