"""A saved authoring config (a workspace's `authoring`) is read as a config CSV is: each saved
value is written into its field's config-CSV cell and the core's config reader judges the
text, so one literal read as a saved value and as a CSV cell reads alike, field by field,
apart from the differences `_DECLARED` lists by policy."""
import csv
import io
import json

import hostile_values as hv
import pytest

from swi3s_studio import import_notes, untrusted
from swi3s_studio.model.bus_config import (
    DP_FIELDS,
    IFACE_FIELDS,
    BusConfig,
    Device,
    Manager,
    Unset,
    demo_config,
    on_bus,
)

PORT = 0                      # demo_config's enabled port
SOURCE = 1                    # the per-source column of Device 0
_FLOAT_RANGE_DIGITS = 309

# The literals each field is read with: whole numbers in and out of every field's domain,
# 64-bit edges and past them, an integer past float range, fractions, non-finite numbers,
# flags, text, null and the empty containers.
LITERALS = ["0", "-0", "1", "-1", "2", "3", "7", "8", "11", "12", "31", "32", "4095", "4096",
            "70000", str(2 ** 31 + 5), str(2 ** 63), str(2 ** 64), str(2 ** 70),
            "9" * (_FLOAT_RANGE_DIGITS + 1), "1.0", "1.5", "-1.5", "1e400", "-1e400", "NaN",
            "Infinity", "true", "false", "null", '"12"', '"abc"', '"DP0"', '""', "[]", "{}"]

_PER_SOURCE = {"cds_guard_enable": ("CDS_GuardEnable_REG_PerSource", "bool"),
               "cds_guard_polarity": ("CDS_GuardPolarity_REG_PerSource", "bool"),
               "cds_tail": ("CDS_TailWidth_REG_PerSource", "int"),
               "cds_drive_type": ("CDS_DriveType_REG_PerSource", "int"),
               "cds_end_drive_early": ("CDS_EndDriveEarly_REG_PerSource", "int")}


def _fields():
    """(saved path, CSV row, CSV column (1-based), kind) of every field a saved config holds,
    DisplayFields aside (a bitmask saved, letters in the CSV)."""
    out = [((attr,), key, 1, kind) for key, attr, kind in IFACE_FIELDS]
    out.append((("description",), "Description", 1, "str"))
    out += [((attr, SOURCE), key, SOURCE + 1, kind) for attr, (key, kind) in _PER_SOURCE.items()]
    for key, attr, kind in DP_FIELDS:
        saved = "device_number" if attr == "device" else attr
        out.append((("dataports", PORT, saved), key, PORT + 1,
                    "int" if attr == "device" else kind))
    out.append((("dataports", PORT, "manager"), "ManagerDataport", PORT + 1, "bool"))
    return out


FIELDS = _fields()


def _value(literal: str):
    return untrusted.loads(literal, source="t", max_chars=10 ** 6)[0]


def _cell(literal: str) -> str:
    """The CSV cell of `literal`: a JSON string's text, any other literal as written."""
    return _value(literal) if literal.startswith('"') else literal


def _saved_route(path, literal):
    d = demo_config().to_dict()
    at = d
    for k in path[:-1]:
        at = at[k]
    at[path[-1]] = _value(literal)
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, source="t")
    return cfg, [n.message for n in notes]


def _csv_route(key, column, literal):
    rows = list(csv.reader(io.StringIO(demo_config().to_csv())))
    if not any(r and r[0] == key for r in rows):
        rows.append([key, ""])
    for r in rows:
        if r and r[0] == key:
            r[column] = _cell(literal)
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    with import_notes.collect() as notes:
        cfg = BusConfig.from_csv_text(buf.getvalue(), source="t")
    return cfg, [n.message for n in notes]


def _past_float_range(literal: str) -> bool:
    v = _value(literal)
    return isinstance(v, float) and v in (float("inf"), float("-inf"))


# Each difference the two routes may show, by policy: (name, applies(literal, kind, key)).
_DECLARED = [
    # untrusted.loads reads a number past float range as ±inf; a Whole or Flag cell is then
    # the ±2^64 literal (a Keep field its low bits, 0), a Decimal or Text one Infinity.
    ("past float range", lambda lit, kind, key: _past_float_range(lit)),
    # A JSON float with no fraction is the whole number in a Whole or Flag field; the CSV
    # cell 1.0 is not a whole number.
    ("float with no fraction", lambda lit, kind, key: lit == "1.0" and kind in ("int", "bool")),
    # A Text field takes text only: a saved value that is not a string reads as the default
    # and is noted; the CSV cell is text.
    ("text field, not a string",
     lambda lit, kind, key: kind == "str" and not lit.startswith('"')),
    # The saved form's -1 is DataPortNumber unset: the column's number, not noted.
    ("dp_number -1 is unset", lambda lit, kind, key: key == "DataPortNumber" and lit == "-1"),
    # A saved integer is written as its value: -0 is 0.
    ("integer as its value", lambda lit, kind, key: lit == "-0"),
    # A saved list or mapping is shown by its shape in the note.
    ("container shown by shape", lambda lit, kind, key: lit in ("[]", "{}")),
    # A device saved as blank text is the text `none`, so the port is disabled; a blank
    # CSV cell is Device 0.
    ("blank device text", lambda lit, kind, key: key == "DeviceNumber_REG" and lit == '""'),
]


def _declared(literal, kind, key):
    return [name for name, applies in _DECLARED if applies(literal, kind, key)]


@pytest.mark.parametrize("path,key,column,kind", FIELDS, ids=[f[1] for f in FIELDS])
def test_saved_and_csv_judged_alike(path, key, column, kind):
    """Literal L as the saved leaf and as the CSV cell: the same config and the same notes,
    for every literal no `_DECLARED` policy covers."""
    differ = []
    for literal in LITERALS:
        saved, saved_notes = _saved_route(path, literal)
        read, csv_notes = _csv_route(key, column, literal)
        if (saved, saved_notes) != (read, csv_notes) and not _declared(literal, kind, key):
            differ.append((literal, saved_notes, csv_notes))
    assert not differ, differ[:3]


def test_every_declared_difference_occurs():
    """Each `_DECLARED` policy names a difference some field and literal show."""
    seen = set()
    for path, key, column, kind in FIELDS:
        for literal in LITERALS:
            names = _declared(literal, kind, key)
            if names and _saved_route(path, literal) != _csv_route(key, column, literal):
                seen.update(names)
    assert seen == {name for name, _a in _DECLARED}


@pytest.mark.parametrize("literal,name", hv.NUMBERS, ids=[n for _t, n in hv.NUMBERS])
def test_a_saved_device_that_names_no_device_disables_its_port(literal, name):
    """Any number at a saved port's device_number: from_dict returns, and the port is
    enabled only on a device of the bus; a value that is not a whole number disables it. A
    whole float (1.0, 1e-400 is 0.0) and a text of digits read as the number, as the CSV
    grammar and `untrusted.whole` read them."""
    d = demo_config().to_dict()
    text = hv.splice(d, f"dataports[{PORT}].device_number", literal)
    with import_notes.collect():
        cfg = BusConfig.from_dict(untrusted.loads(text, source="t", max_chars=10 ** 7)[0])
    dp = cfg.dataports[PORT]
    assert dp.enabled is on_bus(dp.device)
    v = _value(literal) if len(literal) < 5000 else None
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 11:
        assert dp.device == Device(v) and dp.enabled
    if isinstance(v, (bool, list, dict, type(None))) or (
            isinstance(v, float) and not (v - v == 0 and v.is_integer())):
        assert not dp.enabled, (literal, dp.device)


def test_a_saved_config_with_any_integer_returns():
    """A config built in memory with an integer past float range, or past the digit limit
    `str()` prints, reads with no exception."""
    d = demo_config().to_dict()
    d["row_rate_khz"] = 10 ** 400
    d["dataports"][PORT]["interval"] = 10 ** 5000
    d["dataports"][PORT]["device_number"] = -(10 ** 5000)
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d)
    assert notes and cfg.row_rate_khz == 0.0 and not cfg.dataports[PORT].enabled


def test_a_default_label_reads_as_no_name_on_the_workspace_route():
    """A saved name DP<slot> or DP<number> reads as no name, as the CSV reads it; another
    name is kept."""
    d = demo_config().to_dict()
    d["dataports"][PORT]["name"] = f"DP{PORT}"
    d["dataports"][3]["name"] = "DP3"
    d["dataports"][4]["name"] = "Mic"
    cfg = BusConfig.from_dict(d)
    assert [cfg.dataports[i].name for i in (PORT, 3, 4)] == ["", "", "Mic"]


def test_the_saved_form_reads_back_as_written():
    """to_dict then from_dict gives the config, the Manager and every device form included,
    with no note."""
    cfg = demo_config()
    cfg.dataports[1].device = Manager()
    cfg.dataports[2].device = Unset("abc")
    cfg.dataports[3].dp_number = 7
    cfg.description = "a, \"quoted\"\nline"
    with import_notes.collect() as notes:
        back = BusConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    assert back.dataports[1].device == Manager() and back.dataports[3].dp_number == 7
    assert back.dataports[2].device == Unset("abc")
    assert back.description == cfg.description
    assert [n.message for n in notes if "DeviceNumber_REG" not in n.message] == []


def test_the_older_saved_guard_and_tail_keys_read_for_every_source():
    """A saved config with no per-source guard or tail lists: `cds_guard_enabled` and
    `cds_tail_width` stand for every source, and a packed `cds_guard` may be one value for
    every source; a packed guard that is not a list or a value, and a list of the wrong
    length, are reported."""
    d = demo_config().to_dict()
    for key in ("cds_guard_enable", "cds_guard_polarity", "cds_tail"):
        del d[key]
    d.update(cds_guard_enabled=True, cds_tail_width=2)
    cfg = BusConfig.from_dict(d)
    assert cfg.cds_guard_enable == [True] * 13 and cfg.cds_tail == [2] * 13
    del d["cds_guard_enabled"]
    d["cds_guard"] = 2
    cfg = BusConfig.from_dict(d)
    assert cfg.cds_guard_enable == [True] * 13 and cfg.cds_guard_polarity == [1] * 13
    for packed, said in (("x", "CDS_GuardEnable_REG_PerSource: 13 cells"),
                         ([1, 1], "cds_guard has 2 values")):
        d["cds_guard"] = packed
        with import_notes.collect() as notes:
            BusConfig.from_dict(d, source="t")
        assert any(said in n.message for n in notes), notes
