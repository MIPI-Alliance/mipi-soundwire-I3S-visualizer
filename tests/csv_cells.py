"""The config CSV cell grammar and field table, stated in Python: the oracle the native reader
and BusConfig are tested against.

A cell is trimmed of every character `str.isspace()` accepts. A whole-number cell is a number
exactly when it fully matches INT_FORM, and its value is the exact integer it writes; a decimal
cell is a number exactly when it fully matches DEC_FORM. Anything else is not a number. A field
reads a number inside its domain as written; outside it, by the field's policy:

- KEEP: the low `bits` of the value (two's complement): what the register holds;
- DISABLE: the port is disabled;
- CLAMP: the nearest end of the domain;
- UNSET: not set (RowRate 0, the decode measures the rate; DataPortNumber the column's).

A blank or missing cell, and one that is not a number, read the field's `missing` value; a
DISABLE field's cell that is not a number disables the port, where a blank one keeps it. Every
cell not read as written is reported.
"""
import re
from dataclasses import dataclass

import boundary

INT_FORM = re.compile(r"[+-]?(0[xX][0-9a-fA-F]+|0[bB][01]+|[0-9]+)")
DEC_FORM = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")
INT32 = (-(1 << 31), (1 << 31) - 1)
ROW_RATE_KHZ = (1.0, 48000.0)
MAX_DEVICE = 11

AS_WRITTEN, BLANK, NOT_A_NUMBER, OUT_OF_DOMAIN = "as_written", "blank", "not_a_number", "out_of_domain"


def whole(cell: str) -> int | None:
    """The exact value of a trimmed whole-number cell, or None when it is not a number."""
    if not INT_FORM.fullmatch(cell):
        return None
    sign = -1 if cell[0] == "-" else 1
    body = cell.lstrip("+-")
    base = {"x": 16, "b": 2}.get(body[1:2].lower(), 10) if body[:1] == "0" else 10
    return sign * int(body[2:] if base != 10 else body, base)


def decimal(cell: str) -> float | None:
    """The value of a trimmed decimal cell, or None when it is not a number."""
    return float(cell) if DEC_FORM.fullmatch(cell) else None


@dataclass(frozen=True)
class Field:
    row: str
    attr: str | None     # the read_config `fields` key (port fields: in dataports[PORT])
    port: bool
    policy: str          # "keep", "disable", "clamp", "flag", "unset"
    lo: int = INT32[0]
    hi: int = INT32[1]
    bits: int = 0
    missing: object = 0  # what a missing cell reads
    source: str = "register"   # where `missing` comes from: "visualizer", "register",
    #                            "declared" (registers.json says ImpDef or has no field)
    cds: bool = False    # a per-source CDS row (13 cells)

    def cell(self, raw: str) -> object:
        """The value `read_config` reports for the cell text `raw`: the value read, apart from
        a DISABLE field's, which is the number as written when it fits in 64 bits and the
        missing value otherwise, and a Whole UNSET field's, which is the number in the domain
        and 0 (not set) otherwise."""
        value, status = self.read(raw)
        if self.policy == "disable":
            n = whole(raw.strip())
            return n if n is not None and -2 ** 63 <= n < 2 ** 63 else self.missing
        if self.policy == "unset" and self.attr == "dp_number":
            return value if status == AS_WRITTEN else 0
        return value

    def read(self, raw: str) -> tuple[object, str]:
        """(the value read, the cell's status) for the cell text `raw`."""
        t = raw.strip()
        if self.policy == "flag":
            low = t.lower()
            if low in ("true", "yes", "1"):
                return True, AS_WRITTEN
            if low in ("false", "no", "0"):
                return False, AS_WRITTEN
            return bool(self.missing), (BLANK if not t else NOT_A_NUMBER)
        if self.policy == "unset" and self.attr == "row_rate_khz":
            if not t:
                return 0.0, BLANK
            v = decimal(t)
            if v is None or v != v or v in (float("inf"), float("-inf")) or v < 0:
                return 0.0, NOT_A_NUMBER
            if v != 0 and not ROW_RATE_KHZ[0] <= v <= ROW_RATE_KHZ[1]:
                return 0.0, OUT_OF_DOMAIN
            return v, AS_WRITTEN
        if not t:
            return (True if self.policy == "disable" else self.missing), BLANK
        v = whole(t)
        if v is None:
            return (False if self.policy == "disable" else self.missing), NOT_A_NUMBER
        if self.lo <= v <= self.hi:
            return (True if self.policy == "disable" else v), AS_WRITTEN
        if self.policy == "keep":
            return v & ((1 << self.bits) - 1), OUT_OF_DOMAIN
        if self.policy == "disable":
            return False, OUT_OF_DOMAIN
        if self.policy == "unset":
            return self.missing, OUT_OF_DOMAIN
        return (self.lo if v < self.lo else self.hi), OUT_OF_DOMAIN


# The column the port fields are varied in: an enabled peripheral port with two channels;
# the source the CDS rows are varied in.
PORT = 5
SOURCE = 3


def _reg(row, attr, bits, **kw):
    return Field(row, attr, True, "keep", lo=0, hi=(1 << bits) - 1, bits=bits, **kw)


def _flag(row, attr, missing=False, port=True, **kw):
    return Field(row, attr, port, "flag", missing=missing, **kw)


# Every row of the field table but the text rows (Description, Name, DisplayFields,
# AppVersion) and the legacy CDS scalars.
FIELDS = (
    Field("NumColumns_REG", "num_columns", False, "clamp", lo=1, hi=31, missing=15,
          source="visualizer"),
    Field("SkippingDenominator_REG", "skipping_denominator", False, "clamp", lo=1, hi=4095,
          missing=1, source="visualizer"),
    _flag("PHY3Enabled", "phy3_enabled", port=False, source="visualizer"),
    Field("S0Width", "s0_width", False, "clamp", lo=1, hi=8, missing=1, source="visualizer"),
    Field("S1TailWidth_REG", "s1_tail_width", False, "clamp", lo=0, hi=2, source="visualizer"),
    _flag("EnforceS1Handover", "enforce_s1_handover", True, port=False, source="visualizer"),
    Field("CDS_BitWidth_REG", "cds_bit_width", False, "clamp", lo=0, hi=7, source="visualizer"),
    Field("RowRate", "row_rate_khz", False, "unset", missing=0.0, source="declared"),
    Field("RowsToDraw", "rows_to_draw", False, "clamp", lo=1, hi=10240, missing=64,
          source="visualizer"),
    _flag("EnforceCDSHandover", "enforce_cds_handover", True, port=False, source="visualizer"),
    _flag("CDS_GuardEnable_REG_PerSource", "cds_guard_enable", port=False, cds=True,
          source="visualizer"),
    _flag("CDS_GuardPolarity_REG_PerSource", "cds_guard_polarity", port=False, cds=True,
          source="visualizer"),
    Field("CDS_TailWidth_REG_PerSource", "cds_tail", False, "keep", lo=0, hi=3, bits=2,
          cds=True, source="visualizer"),
    Field("CDS_DriveType_REG_PerSource", "cds_drive_type", False, "keep", lo=0, hi=1, bits=1,
          missing=1, cds=True, source="visualizer"),
    Field("CDS_EndDriveEarly_REG_PerSource", "cds_end_drive_early", False, "keep", lo=0, hi=1,
          bits=1, cds=True, source="visualizer"),
    _flag("Enabled", "enabled", source="declared"),
    # `attr` is the port's enable: a DeviceNumber that names no device disables the port.
    Field("DeviceNumber_REG", "enabled", True, "disable", lo=0, hi=MAX_DEVICE, missing=0,
          source="declared"),
    _flag("PortDirection_REG", "port_direction", source="declared"),
    _reg("EnableCh_REG", "enable_ch", 16),
    _reg("SampleSize_REG", "sample_size", 5, source="declared"),
    _reg("SampleGrouping_REG", "sample_grouping", 3),
    _reg("ChannelGrouping_REG", "channel_grouping", 4),
    _reg("Spacing_REG", "spacing", 4),
    _reg("Interval_REG", "interval", 12, source="declared"),
    _reg("Offset_REG", "offset", 12, source="declared"),
    _reg("HorizontalStart_REG", "horizontal_start", 5),
    _reg("HorizontalCount_REG", "horizontal_count", 5),
    _reg("BitWidth_REG", "bit_width", 2),
    _reg("TailWidth_REG", "tail_width", 2),
    _reg("SkippingNumerator_REG", "skipping_numerator", 12),
    _flag("SubRowInterval_REG", "sub_row_interval"),
    _reg("FlowMode_REG", "flow_mode", 2),
    _reg("PortMode_REG", "port_mode", 2),
    _flag("ScramblerEn_REG", "scrambler_en", True),
    _flag("GuardEnable_REG", "guard_enable"),
    _flag("GuardPolarity_REG", "guard_polarity"),
    _reg("FCP_HorizontalStart_REG", "fcp_horizontal_start", 5),
    _reg("FCP_BitWidth_REG", "fcp_bit_width", 2),
    _reg("FCP_TailWidth_REG", "fcp_tail_width", 2),
    _reg("FCP_Offset_REG", "fcp_offset", 12, source="declared"),
    _flag("FCP_GuardEnable_REG", "fcp_guard_enable"),
    _flag("FCP_GuardPolarity_REG", "fcp_guard_polarity"),
    Field("DataPortNumber", "dp_number", True, "unset", lo=0, hi=31, bits=5, missing=PORT,
          source="declared"),
    _flag("ManagerDataport", None, source="declared"),
    _flag("EnforceHandover", "enforce_handover", True, source="visualizer"),
)


def column(field: Field) -> int:
    """The cell the field is varied in: the port's or the source's column, else the value's."""
    return 1 + (PORT if field.port else SOURCE if field.cds else 0)


def value(fields: dict, field: Field):
    """The value read_config's `fields` holds for `field` at its varied cell."""
    if field.port:
        return fields["dataports"][PORT][field.attr]
    v = fields[field.attr]
    return v[SOURCE] if field.cds else v


_P31, _P32, _P63, _P64 = 1 << 31, 1 << 32, 1 << 63, 1 << 64
MAGNITUDES = (_P31 - 1, _P31, _P32 - 1, _P32, _P63, _P64, 10 ** 19, 10 ** 399)

WHOLE_FORMS = (
    # sound
    "0", "5", "0x5", "0X1f", "-1", "-0x1", "+5", "05", "0b101", "0B1", "\t7", " 7 ", "\v7\f",
    " 7　", " 7 ", "\x1c7\x85",
    # not a number
    "0x0x5", "0x0X5", "0X0Xa", "0x0x7FFFFFFF", "0b0b1", "5x", "1e3", "5_0", "0x", "0b", "0b2",
    "x5", "+-5", "--5", "5 5", "﻿5", "​5", "True", "15.7", "0x 5", "- 5", "+", "-",
    # blank
    "", " ", "　",
) + tuple(
    form
    for m in MAGNITUDES
    for form in (str(m), str(-m), hex(m), "-" + hex(m), bin(m) if m < 10 ** 30 else hex(m).upper())
)

FLAG_FORMS = (
    "True", "false", "YES", "no", "1", "0", " true ", " False　", "", "tru", "2", "on",
    "﻿True", "1.0",
)

DECIMAL_FORMS = (
    "1536", "1536.0", ".5", "5.", "1e3", "1E+3", "5x", "1536x", "1e400", "inf", "nan", "0x10",
    "-1", "0", "48000", "48000.5", "0.5", "+3072", " 3072 ", "　3072", "", "1.5.2", "e3",
    # below a normal double: subnormal, or rounding to 0
    "1e-310", "2.5e-310", "-1e-310", "2e-324", "1e-307",
)


def forms(field: Field) -> tuple[str, ...]:
    """The cell forms a field is tested with: its kind's forms, and for a whole-number field
    the boundary points of its domain (tests/boundary.py)."""
    if field.policy == "flag":
        return FLAG_FORMS
    if field.policy == "unset" and field.attr == "row_rate_khz":
        return DECIMAL_FORMS
    edges = boundary.inside(field.lo, field.hi) + boundary.outside(field.lo, field.hi)
    return WHOLE_FORMS + tuple(str(v) for v in edges if str(v) not in WHOLE_FORMS)


def with_cell(base: str, field: Field, raw: str) -> str:
    """`base` (a config CSV's text) with `field`'s cell (`column`) replaced by `raw`, quoted
    as the csv module would quote it."""
    cell = '"' + raw.replace('"', '""') + '"' if any(c in raw for c in ',"\r\n') else raw
    out = []
    lines = base.splitlines()
    if not any(line.split(",")[0] == field.row for line in lines):
        lines.append(",".join([field.row] + [str(int(field.missing))] * 13))
    for line in lines:
        cells = line.split(",")
        if cells[0] == field.row:
            cells[column(field)] = cell
            line = ",".join(cells)
        out.append(line)
    return "\n".join(out) + "\n"
