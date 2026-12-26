"""Authoring document for Visualization mode: a bus configuration built from
scratch (an Interface + 12 DataPorts, each with its Flow Control Port fields).

This mirrors the standalone SWI3S Visualizer's config vocabulary (the `_REG`
fields in its `CSVFields`). It serialises to the **same v2.0 CSV** the C++ core's
`SwI3sConfig::LoadCsvText` reads (`native/swi3score/core/CDpConfig.cpp`), so
the authored config is placed by the *same* verified cascade used for decoded
captures: `BusConfig.to_csv()` → `swi3score.grid_from_config()` for the grid,
and `swi3score.registers_from_config()` for the expected register writes.

Values are register-level (excess-1 encoded where the field is — the placement
core adds the +1 internally), exactly as the Visualizer's `_REG` columns.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Dict, List, Mapping, Optional, Tuple, Union

from .. import untrusted
from ..fsutil import write_whole
from ..untrusted import clipped, quoted, shown

NUM_DATA_PORTS = 12

# Per-source CDS guard/tail: the CDS (Column 0) is time-multiplexed, so the Manager
# and each peripheral device can drive their own guard / tail width without a bus clash.
# Stored as lists of CDS_NUM_SOURCES values, index 0 = Manager, index i = Device (i-1).
# The guard is two independent lists, as its two register fields are: enable (bool) and
# polarity (0 or 1).
CDS_NUM_SOURCES = 13                          # Manager + Device 0..11
# The packed per-source guard a saved workspace may hold under `cds_guard`: 0 off with
# polarity 0, 1 on with polarity 0, 2 on with polarity 1. Read by from_dict, never written.
CDS_GUARD_OFF, CDS_GUARD_G0, CDS_GUARD_G1 = 0, 1, 2

# CDS_DriveType (registers.json CDS block, offset 0x86 bit 7, the spec's encoding):
# 0 = Special (PassiveOne / ActiveZero), where a CDS bit of 1 is
# left high-Z and the Manager's bus keeper holds the level, which affects NRZS decode;
# 1 = Normal, where both levels are actively driven. PHY3 mandates Normal; PHY1/2 make it
# optional.
#
# PER SOURCE, like the guard and the tail. The register lives in each device's own CDS
# block, so the Manager and each of devices 0-11 carry their own value — it is not one
# bus-wide bit. Stored as a CDS_NUM_SOURCES list on the same index convention (0 =
# Manager, i = Device i-1).
CDS_DRIVE_SPECIAL, CDS_DRIVE_NORMAL = 0, 1
CDS_DRIVE_LABELS = {CDS_DRIVE_SPECIAL: "Special (passive 1)",
                    CDS_DRIVE_NORMAL: "Normal (actively driven)"}
CDS_BIT_WIDTH_MAX = 7                  # CDS_BitWidth_REG is a 3-bit field

# CDS_EndDriveEarly (CDS block 0x87 bit 4). The spec's "Control Data Stream Transport
# Register Fields (CDS_*)" table, verbatim:
#   0: Drive to the end of the UI.
#   1: Stop driving before the end of the last UI.
# Per source, like the drive type: the register is in each device's own CDS block. PHY3
# mandatory, PHY2 optional, PHY1 read-only 0.
#
# No duration is modelled: the granularity is bits, not UIs (a Wide Bit / guard / tail
# group gets one early release, Sec. 10.1.14 "Scope of EndDriveEarly"), and the exact point
# is ImpDef inside a PHY-specific bound (PHY2: Per_tZD_Actual + Per_tRampTime_Actual +
# 3.0 ns to UI - 2.0 ns, the "PHY2 Output Timing: Effect of EndDriveEarly" table). The name
# HALF_EARLY denotes the register value 1, not a duration.
#
# Every source defaults to the register's reset, 0 (drive to the end of the UI). The
# neighbouring CDS_DriveType defaults to Normal, opposite to its reset.
#
# Not the timing calculator's `Man_ede` / `Per_ede`, which model EndDriveEarly for a DATA
# handover (swi3s_studio/timing/); this is the CDS bit's own register.
CDS_EDE_FULL_UI, CDS_EDE_HALF_EARLY = 0, 1
CDS_EDE_LABELS = {CDS_EDE_FULL_UI: "Full", CDS_EDE_HALF_EARLY: "Early"}

# Per-source CDS fields that serialise as ONE plain 13-wide integer CSV row:
# (csv_key, attribute, default per source). The guard is NOT here — it splits into an
# enable row and a polarity row to mirror its two registers, and is handled on its own.
#
# Both engines' CSV loops read this shape. Adding a field: one entry here, one in the swviz
# handler's equivalent, and a dialog.
_CDS_PER_SOURCE_INT_ROWS = (
    ("CDS_TailWidth_REG_PerSource", "cds_tail", 0),
    ("CDS_DriveType_REG_PerSource", "cds_drive_type", CDS_DRIVE_NORMAL),
    ("CDS_EndDriveEarly_REG_PerSource", "cds_end_drive_early", CDS_EDE_FULL_UI),
)


# RowRate's range in kHz; a rate outside it reads as 0 (the decode uses the rate it measures).
ROW_RATE_MIN_KHZ, ROW_RATE_MAX_KHZ = 1.0, 48000.0


class Target(Enum):
    """Who reads a config CSV Studio writes: the Analyzer (Save Settings, the expected
    registers) or the Visualizer (the authored grid, Export Bus Model, Export Bus Grid as
    Visualizer settings)."""
    ANALYZER = "analyzer"
    VISUALIZER = "visualizer"


# Interface values that mean none, with what they are not: RowRate 0 is no row rate (the
# decode measures the rate). A Visualizer-bound text writes the Visualizer's default for one.
_NO_VALUE = {"row_rate_khz": (0.0, "row rate")}


def _visualizer_domains() -> Dict[str, Tuple[str, float, float, object]]:
    """{attribute: (row, lowest, highest, the Visualizer's default)} of each interface value
    the Visualizer's model holds in a range (the bounds of its validated attribute,
    `swviz.utils.descriptors`, and the value a new model holds), found through the CSV row the
    Visualizer reads it from (`CSVHandler.INTERFACE_FIELD_MAP`)."""
    from ..swviz.io.csv_handler import CSVHandler
    from ..swviz.models.interface import Interface
    from ..swviz.viz import VizConfig
    model: Dict[str, Tuple[type, object, str]] = {
        key: (Interface, Interface(), a) for key, a, _t in CSVHandler.INTERFACE_FIELD_MAP}
    model.update({key: (VizConfig, VizConfig(), a)
                  for key, a, _t in CSVHandler.INTERFACE_VIZ_FIELD_MAP})
    out: Dict[str, Tuple[str, float, float, object]] = {}
    for key, attr, _kind in IFACE_FIELDS:
        if key not in model:
            continue
        cls, new, name = model[key]
        lo = getattr(getattr(cls, name, None), "min_val", None)
        hi = getattr(getattr(cls, name, None), "max_val", None)
        if lo is not None and hi is not None:
            out[attr] = (key, lo, hi, getattr(new, name))
    return out


def _cds_flag(values, odd_value: int, name: str) -> str:
    """One CDS cell flag, or "" — `name` when every source is at `odd_value`, `name`+"x" when
    only some are.

    The trailing `x` follows the guard labels' `Gx` convention for "the sources disagree"
    (GridView._cds_guard_core): the CDS bit is one cell driven by each source in turn.
    """
    kinds = {int(v) == odd_value for v in values}
    if kinds == {True}:
        return name
    return f"{name}x" if True in kinds else ""


def cds_symbol(drive_type, end_drive_early=None) -> str:
    """What a CDS cell is labelled: "CDS", or "CDS" over a line of flags.

    The cell reads

        CDS            (nothing unusual: every source drives both levels for the full UI)
        CDS / SP       (every source leaves a CDS 1 high-Z for the bus keeper)
        CDS / SPx      (only some do)
        CDS / SP EDE   (...and every source also stops driving before the UI ends)
        CDS / SPx EDEx (both, and the sources disagree about both)

    The flags line is omitted when no flag applies.

    Returned as one string with a newline; the renderer splits it to insert a merged run's
    " x{n}" into the first line, and sizes the CDS column to whichever line is wider (see
    GridView._cds_label).

    Both arguments accept a bare int (one device's value, or a legacy scalar) or a list.
    """
    def _as_list(v):
        return [v] if isinstance(v, (int, bool)) else list(v)

    flags = [_cds_flag(_as_list(drive_type), CDS_DRIVE_SPECIAL, "SP")]
    if end_drive_early is not None:
        flags.append(_cds_flag(_as_list(end_drive_early), CDS_EDE_HALF_EARLY, "EDE"))
    line2 = " ".join(f for f in flags if f)
    return f"CDS\n{line2}" if line2 else "CDS"


# Per-dataport fields: (csv_key, attribute, kind). `kind` is "int" or "bool".
# Order here is also the row order shown in the authoring table.
DP_FIELDS = [
    ("Enabled", "enabled", "bool"),
    ("DeviceNumber_REG", "device", "device"),             # with ManagerDataport: _device_cells
    ("PortDirection_REG", "port_direction", "bool"),       # True = Sink, False = Source
    ("EnableCh_REG", "enable_ch", "int"),                  # channel-enable bitmask
    ("SampleSize_REG", "sample_size", "int"),
    ("SampleGrouping_REG", "sample_grouping", "int"),
    ("ChannelGrouping_REG", "channel_grouping", "int"),
    ("Spacing_REG", "spacing", "int"),
    ("Interval_REG", "interval", "int"),
    ("Offset_REG", "offset", "int"),
    ("HorizontalStart_REG", "horizontal_start", "int"),
    ("HorizontalCount_REG", "horizontal_count", "int"),
    ("BitWidth_REG", "bit_width", "int"),
    ("TailWidth_REG", "tail_width", "int"),
    ("SkippingNumerator_REG", "skipping_numerator", "int"),
    ("SubRowInterval_REG", "sub_row_interval", "bool"),
    ("FlowMode_REG", "flow_mode", "int"),                  # 0 Normal 1 Tx 2 Rx 3 Async
    ("PortMode_REG", "port_mode", "int"),                  # 0 Normal 2 Test0 3 Test1
    ("ScramblerEn_REG", "scrambler_en", "bool"),
    ("GuardEnable_REG", "guard_enable", "bool"),
    ("GuardPolarity_REG", "guard_polarity", "bool"),
    ("FCP_HorizontalStart_REG", "fcp_horizontal_start", "int"),
    ("FCP_BitWidth_REG", "fcp_bit_width", "int"),
    ("FCP_TailWidth_REG", "fcp_tail_width", "int"),
    ("FCP_Offset_REG", "fcp_offset", "int"),
    ("FCP_GuardEnable_REG", "fcp_guard_enable", "bool"),
    ("FCP_GuardPolarity_REG", "fcp_guard_polarity", "bool"),
    ("EnforceHandover", "enforce_handover", "bool"),       # visualizer display flag
    ("Name", "name", "str"),                               # per-DP display name
    ("DataPortNumber", "dp_number", "int"),                # written resolved: number(slot)
]

# Interface fields: (csv_key, attribute, kind). Mirrors the Visualizer's
# INTERFACE_FIELD_NAMES so a saved config round-trips its full "Other Parameters"
# set. The C++ placement core reads NumColumns, SkippingDenominator, PHY3Enabled,
# S1TailWidth, EnforceS1Handover, RowRate, CDS_BitWidth and the per-source CDS rows
# (SwI3sConfig::LoadCsvText); S0Width, EnforceCDSHandover and RowsToDraw are Visualizer-level
# fields that round-trip through this class and leave Studio's grid unchanged.
IFACE_FIELDS = [
    ("NumColumns_REG", "num_columns", "int"),              # excess-1: columns = +1
    ("SkippingDenominator_REG", "skipping_denominator", "int"),
    ("PHY3Enabled", "phy3_enabled", "bool"),
    ("S0Width", "s0_width", "int"),
    ("S1TailWidth_REG", "s1_tail_width", "int"),
    ("EnforceS1Handover", "enforce_s1_handover", "bool"),
    ("CDS_BitWidth_REG", "cds_bit_width", "int"),
    # CDS guard/tail/drive-type are per-source (see to_csv/from_csv_text); the legacy
    # CDS_GuardEnabled_REG / CDS_GuardPolarity_REG / CDS_TailWidth_REG keys are written
    # (derived) and read (migrated) there, not through this scalar map.
    ("EnforceCDSHandover", "enforce_cds_handover", "bool"),
    ("RowRate", "row_rate_khz", "float"),
    ("RowsToDraw", "rows_to_draw", "int"),
]


def _disp_letters(df: int) -> str:
    """display_fields bitmask (1=Sample 2=Channel 4=Bit) -> the 'scb' letter string
    the Visualizer's CSV uses."""
    return "".join(c for c, b in (("s", 1), ("c", 2), ("b", 4)) if int(df) & b)


def _disp_bits(letters: str) -> int:
    """Inverse of _disp_letters: 'scb' letter string -> display_fields bitmask."""
    s = str(letters).lower()
    return sum(b for c, b in (("s", 1), ("c", 2), ("b", 4)) if c in s)


def display_fields_note(cells) -> Optional[str]:
    """The note on the DisplayFields cells of a config CSV's read (`ConfigRead.cells`) that
    hold a letter other than s, c and b, each with what it reads as (its letters s, c and b);
    None when there is none. Every reader of a config CSV gives it."""
    odd = []
    for c in cells:
        port, letters = c[2] - 1, c[3]
        if c[1] != "DisplayFields" or not 0 <= port < NUM_DATA_PORTS:
            continue
        if set(letters.strip().lower()) - set("scb"):
            bits = _disp_bits(letters)
            kept = f"'{_disp_letters(bits)}'" if bits else "no fields"
            odd.append(f"DP{port} {quoted(letters)} read as {kept}")
    if not odd:
        return None
    return (f"DisplayFields: {len(odd)} {'cells are' if len(odd) != 1 else 'cell is'} not a "
            f"valid value: {_listed(odd)}.")


def _fmt(value, kind: str) -> str:
    if kind == "bool":
        return "True" if value else "False"
    if kind == "float":
        return repr(float(value))
    if kind == "str":
        return str(value)
    return str(int(value))


# The flow control port's register fields, as (attribute, CSV row).
_FCP_FIELDS = tuple((attr, key) for key, attr, _kind in DP_FIELDS if key.startswith("FCP_"))

# Names an import warning lists before it says "and N more".
_SHOWN = 3
# Names a saved-config warning lists before it says "and N more" (a saved config can hold
# many per-port and per-source values).
_SAVED_SHOWN = 20


def _echo(value) -> str:
    """`value` as text for an import warning, cut as `untrusted.clipped` cuts it (the
    native loader and the Visualizer reader cut a quoted cell the same way)."""
    return clipped(str(value))


def _listed(items, shown: int = _SHOWN) -> str:
    """The first `shown` of `items` comma-joined, then 'and N more' for the rest."""
    from .. import import_notes
    return import_notes.listed(items, shown)


# The highest peripheral address a DeviceNumber_REG can hold (Devices 0..11).
MAX_DEVICE_NUMBER = CDS_NUM_SOURCES - 2


@dataclass(frozen=True)
class Device:
    """A peripheral's data port: `number` as read, any whole number; on the bus when it is
    0..MAX_DEVICE_NUMBER."""
    number: int


@dataclass(frozen=True)
class Manager:
    """The Manager's data port."""


@dataclass(frozen=True)
class Unset:
    """A device that is not a whole number: `text` as written."""
    text: str


DeviceRef = Union[Device, Manager, Unset]


def on_bus(ref: DeviceRef) -> bool:
    """Whether `ref` names a device on the bus: the Manager, or Device 0..MAX_DEVICE_NUMBER.
    A port whose device is not on the bus is disabled."""
    return isinstance(ref, Manager) or (isinstance(ref, Device)
                                        and 0 <= ref.number <= MAX_DEVICE_NUMBER)


def device_label(ref: DeviceRef) -> str:
    """`ref` as a person reads it: "Manager", "Device 3", or the text as written."""
    if isinstance(ref, Manager):
        return "Manager"
    return f"Device {ref.number}" if isinstance(ref, Device) else quoted(ref.text)


# The DeviceNumber_REG a Visualizer-bound text writes for a device that is not a whole
# number: the first number naming no device, so the Visualizer disables the port too.
_VISUALIZER_NO_DEVICE = MAX_DEVICE_NUMBER + 1


def _device_cells(ref: DeviceRef) -> Tuple[str, bool]:
    """(DeviceNumber_REG, ManagerDataport) of `ref` in a config CSV: the Manager is device 0
    with the flag (the register cannot hold it), a Device its number as read, and an Unset its
    text as written (`none` for a text that is blank, so it reads back as not a number). A
    Visualizer-bound text writes the device `visualizer_replacements` gives instead."""
    if isinstance(ref, Manager):
        return "0", True
    if isinstance(ref, Device):
        return str(ref.number), False
    return (ref.text if ref.text.strip() else "none"), False


def _device_read(cell: Optional[tuple], manager: bool) -> DeviceRef:
    """The DeviceRef of a port read from a config CSV: `cell` its DeviceNumber_REG cell
    (`ConfigRead.cells`: line, key, column, raw, value, status) or None when the row does not
    reach the port, `manager` its ManagerDataport flag. The flag makes the Manager; a missing
    or blank cell is Device 0; a cell the core reads as a whole number (status as_written or
    out_of_domain) is Device of the number it writes, whatever its size; any other cell is
    Unset with its text."""
    if manager:
        return Manager()
    if cell is None:
        return Device(0)
    raw, status = cell[3], cell[5]
    if status == "blank":
        return Device(0)
    if status in ("as_written", "out_of_domain"):
        return Device(_whole_cell(raw))
    return Unset(raw)


def _whole_cell(raw: str) -> int:
    """The number of a cell the core reads as a whole number: [+-]?(0x hex|0b binary|decimal),
    trimmed."""
    text = raw.strip()
    sign = -1 if text.startswith("-") else 1
    digits = text.lstrip("+-")
    base = {"0x": 16, "0b": 2}.get(digits[:2].lower(), 10)
    return sign * int(digits[2:] if base != 10 else digits, base)


@dataclass
class DataPortConfig:
    enabled: bool = False
    device: DeviceRef = Device(0)
    port_direction: bool = False        # True = Sink, False = Source
    enable_ch: int = 0                  # channel-enable bitmask (e.g. 0b11 = ch 0,1)
    sample_size: int = 0                # excess-1 (bits = +1)
    sample_grouping: int = 0            # excess-1
    channel_grouping: int = 0
    spacing: int = 0
    interval: int = 0                   # excess-1 (rows = +1)
    offset: int = 0
    horizontal_start: int = 0
    horizontal_count: int = 0           # excess-1 (cols owned = +1)
    bit_width: int = 0                  # excess-1 (wide-bit replay = +1)
    tail_width: int = 0
    skipping_numerator: int = 0
    sub_row_interval: bool = False
    flow_mode: int = 0
    port_mode: int = 0
    scrambler_en: bool = True           # PortControl.ScramblerEn resets to 1
    guard_enable: bool = False
    guard_polarity: bool = False
    enforce_handover: bool = True       # visualizer display flag
    name: str = ""                      # per-DP display name (defaults to "DP{n}")
    dp_number: Optional[int] = None     # logical data-port number 0-31 (analyzer DP id);
                                        # None: the slot index. See number().
    display_fields: int = 6             # bitmask: 1=Sample 2=Channel 4=Bit (cell labels);
                                        # 6 = Channel|Bit matches the Visualizer default
    fcp_horizontal_start: int = 0
    fcp_bit_width: int = 0
    fcp_tail_width: int = 0
    fcp_offset: int = 0
    fcp_guard_enable: bool = False
    fcp_guard_polarity: bool = False

    def num_channels(self) -> int:
        return bin(self.enable_ch & 0xFFFF).count("1")

    def number(self, slot_index: int) -> int:
        """Logical data-port number 0-31: the slot index when dp_number is None, as in a
        config without an explicit number."""
        return slot_index if self.dp_number is None else self.dp_number


@dataclass
class BusConfig:
    num_columns: int = 15               # register value; column count = num_columns + 1
    row_rate_khz: float = 3072.0
    skipping_denominator: int = 16      # a new document's seed; a CSV without the row reads 1
    phy3_enabled: bool = False
    s0_width: int = 1
    s1_tail_width: int = 0
    enforce_s1_handover: bool = True
    cds_bit_width: int = 0
    # Per-source CDS guard/tail (index 0 = Manager, 1..12 = Device 0..11). The guard is
    # two independent per-source lists, its GuardEnable and GuardPolarity register fields:
    # a source keeps its polarity whether or not its guard is enabled, and a guard cell is
    # drawn only where it is enabled. Tail: width 0-2 UI (CDS_TailWidth 3 is Reserved). The
    # cds_guard_enabled/cds_tail_enabled derived properties (below) serve single-value
    # consumers.
    cds_guard_enable: List[bool] = field(default_factory=lambda: [False] * CDS_NUM_SOURCES)
    cds_guard_polarity: List[int] = field(default_factory=lambda: [0] * CDS_NUM_SOURCES)
    cds_tail: List[int] = field(default_factory=lambda: [0] * CDS_NUM_SOURCES)
    # Per-source CDS_DriveType (see the constants above): the register is in each device's
    # own CDS block, so this is a 13-entry list on the same index convention as the guard
    # and the tail. Defaults to Normal for every source, not the register's reset of 0
    # (Special): a config that omits the field reads as Normal.
    cds_drive_type: List[int] = field(
        default_factory=lambda: [CDS_DRIVE_NORMAL] * CDS_NUM_SOURCES)
    # Per-source CDS_EndDriveEarly (see the constants above): 0 full UI, 1 stop early.
    # Defaults to the register's reset.
    cds_end_drive_early: List[int] = field(
        default_factory=lambda: [CDS_EDE_FULL_UI] * CDS_NUM_SOURCES)
    enforce_cds_handover: bool = True
    rows_to_draw: int = 64
    description: str = ""
    dataports: List[DataPortConfig] = field(
        default_factory=lambda: [DataPortConfig() for _ in range(NUM_DATA_PORTS)])

    # ---- derived CDS guard/tail views (legacy names) ----
    @property
    def cds_guard_enabled(self) -> bool:
        """Any source drives a CDS guard (drives the 'CDS Guard Enabled' checkbox and
        whether the frame reserves a guard column)."""
        return any(self.cds_guard_enable)

    @property
    def cds_tail_enabled(self) -> bool:
        """Any source drives a CDS tail ('CDS Tail Enabled' checkbox)."""
        return any(w > 0 for w in self.cds_tail)

    def column_count(self) -> int:
        return int(self.num_columns) + 1

    def duplicate_dp_numbers(self) -> List[int]:
        """Slot indices that share a (device, data-port number) pair with another
        slot — ALL members of each colliding group, not just the later one, so a
        caller catches the collision no matter which slot was edited. A device may
        not reuse a data-port number; the same number across different devices is
        fine. (Slots default to distinct numbers = their column index, so collisions
        only arise from explicit edits.)"""
        by_key: dict = {}
        for i, dp in enumerate(self.dataports):
            by_key.setdefault((dp.device, dp.number(i)), []).append(i)
        dups: List[int] = []
        for slots in by_key.values():
            if len(slots) > 1:
                dups.extend(slots)
        return sorted(dups)

    # ---- serialisation to the v2.0 CSV the C++ core reads ----
    def clear_unused_fcp(self) -> List[str]:
        """Set to 0 the flow control port registers (the FCP_ rows of DP_FIELDS) of each port
        whose FlowMode leaves its flow control port unused (`csv_handler.fcp_unused`), as the
        Visualizer saves them. Returns one entry per port that held a non-zero one, as
        'DP<slot> (FCP_X_REG=v, ...)'."""
        from ..swviz.io.csv_handler import fcp_unused
        out: List[str] = []
        for i, dp in enumerate(self.dataports):
            if not fcp_unused(dp.flow_mode):
                continue
            held = [f"{row}={getattr(dp, attr)}" for attr, row in _FCP_FIELDS
                    if getattr(dp, attr)]
            for attr, _row in _FCP_FIELDS:
                setattr(dp, attr, type(getattr(dp, attr))(0))
            if held:
                out.append(f"DP{i} ({', '.join(held)})")
        return out

    def visualizer_replacements(self) -> Dict[str, Tuple[object, str]]:
        """{attribute: (the value a Visualizer-bound text writes, the note saying so)} for each
        value the Visualizer refuses (outside `_visualizer_domains`), which is written as the
        nearest value it accepts, or as the Visualizer's default for a value meaning none
        (`_NO_VALUE`), and `dataports[<slot>].device` for each port whose device is not a
        whole number (`_device_cells`)."""
        out: Dict[str, Tuple[object, str]] = {}
        for attr, (key, lo, hi, default) in _visualizer_domains().items():
            value = getattr(self, attr)
            none, what = _NO_VALUE.get(attr, (None, ""))
            if lo <= value <= hi:
                continue
            if value == none:
                out[attr] = (default, f"{key} {value!r} is no {what}; the Visualizer-bound "
                                      f"file writes the Visualizer's default, {default!r}.")
            else:
                near = type(value)(lo if not value >= lo else hi)
                out[attr] = (near, f"{key} {value!r} is outside {lo:g}..{hi:g}, which the "
                                   f"Visualizer accepts; the Visualizer-bound file writes "
                                   f"{near!r}.")
        for i, dp in enumerate(self.dataports):
            if isinstance(dp.device, Unset):
                out[f"dataports[{i}].device"] = (
                    _VISUALIZER_NO_DEVICE,
                    f"DeviceNumber_REG {device_label(dp.device)} of DP{i} is not a number; the "
                    f"Visualizer-bound file writes {_VISUALIZER_NO_DEVICE}, which names no "
                    "device.")
        return out

    def visualizer_notes(self) -> List[str]:
        """The note of each value a Visualizer-bound text replaces (`visualizer_replacements`),
        which every writer of one shows."""
        return [note for _value, note in self.visualizer_replacements().values()]

    def to_csv(self, target: Target = Target.ANALYZER) -> str:
        """The config CSV of this config. An ANALYZER text writes every value as held; a
        VISUALIZER text writes the Visualizer's default for each value the Visualizer refuses
        (`visualizer_replacements`)."""
        return _csv_text(self._cells(target))

    def _cells(self, target: Target) -> Dict[str, List[str]]:
        """{row: its cells} of this config's CSV for `target`, in the order the rows are
        written."""
        from swi3s_studio.swviz.version import app_version
        replaced = self.visualizer_replacements() if target is Target.VISUALIZER else {}
        rows: Dict[str, List[str]] = {"AppVersion": [app_version()]}  # the live version
        for key, attr, kind in IFACE_FIELDS:
            value = replaced[attr][0] if attr in replaced else getattr(self, attr)
            rows[key] = [_fmt(value, kind)]
        # CDS guard/tail: authoritative per-source rows (Manager, Device 0..11). The guard's
        # enable and polarity rows are written from their own lists, each the source's
        # register field. The scalar CDS_Guard*/Tail summary rows are not written.
        rows["CDS_GuardEnable_REG_PerSource"] = ["1" if e else "0" for e in self.cds_guard_enable]
        rows["CDS_GuardPolarity_REG_PerSource"] = ["1" if p else "0"
                                                   for p in self.cds_guard_polarity]
        # The plain 13-wide integer rows (tail, drive type, end-drive-early). Always
        # written, so a saved file is explicit rather than relying on a reader's default.
        for key, attr, _default in _CDS_PER_SOURCE_INT_ROWS:
            rows[key] = [str(int(v)) for v in getattr(self, attr)]
        rows["Description"] = [self.description]
        for key, attr, kind in DP_FIELDS:
            if attr == "name":
                # Always write a name per DP (default "DP{i}", like the Visualizer),
                # not an empty cell for un-renamed ports; from_csv_text reads it back as
                # no name.
                rows[key] = [(dp.name or f"DP{i}") for i, dp in enumerate(self.dataports)]
            elif attr == "dp_number":
                # The RESOLVED logical number, so a reader has a DP number per column.
                rows[key] = [str(dp.number(i)) for i, dp in enumerate(self.dataports)]
            elif attr == "device":
                rows[key] = [str(replaced[f"dataports[{i}].device"][0])
                             if f"dataports[{i}].device" in replaced
                             else _device_cells(dp.device)[0]
                             for i, dp in enumerate(self.dataports)]
            else:
                rows[key] = [_fmt(getattr(dp, attr), kind) for dp in self.dataports]
        # Visualizer viz-fields the engine reads for label/manager semantics.
        rows["ManagerDataport"] = ["True" if _device_cells(dp.device)[1] else "False"
                                   for dp in self.dataports]
        rows["DisplayFields"] = [_disp_letters(dp.display_fields) for dp in self.dataports]
        return rows

    def to_csv_file(self, path: str, target: Target = Target.ANALYZER) -> str:
        """Write `to_csv(target)` to `path` (`fsutil.write_whole`); returns `path`. A failed
        write raises OSError, and `path` then holds its previous content or the new content,
        whole: a close of the new file that fails, for one, raises with the new content in
        place on POSIX (`fsutil.write_whole` says which, where)."""
        text = _csv_text(self._cells(target))

        def put(f) -> None:
            f.write(text)
        write_whole(path, put, mode="w", encoding="utf-8",
                    newline="")
        return path

    @classmethod
    def from_csv(cls, path: str, source: str = "") -> "BusConfig":
        """The config of the config CSV at `path`, read as every reader of a config CSV
        reads it (`visualizer_csv.current_text`: the bytes become text once, a legacy or
        v2.0 file is upgraded); import warnings name `source` (default `path`)."""
        from .. import import_notes
        from ..ingest import visualizer_csv
        name = import_notes.source_name(source or path)
        return cls.from_csv_text(visualizer_csv.current_text(path, name), source=name)

    @classmethod
    def from_csv_text(cls, text: str, source: str = "") -> "BusConfig":
        """The config the core's config reader reads from config-CSV `text`
        (`config_csv.read_config`, the field table `kConfigFields` in CDpConfig.cpp); its
        notes are reported through import_notes for `source`. A missing or blank cell reads
        as the field's default (the Visualizer's for an interface or CDS field, the register
        reset for a data-port field); a cell that is not a value, or is outside its field,
        reads as the field's table says, and each is reported. A number or flag cell is trimmed;
        a text cell (Name, Description, DisplayFields) and a device that is not a number read
        as written.

        A Name of `DP<slot>` or `DP<number>` reads as no name (the form to_csv writes for an
        unnamed port). A DisplayFields cell reads its letters s, c and b; other letters are
        reported, and a port the row does not cover keeps the default."""
        from .. import import_notes
        from . import config_csv
        read = config_csv.read_config(text, source=source)
        got = read.fields
        cfg = cls(description=got["description"],
                  **{attr: got[attr] for _key, attr, _kind in IFACE_FIELDS})
        for attr in cls._IFACE_LIST_ATTRS:
            setattr(cfg, attr, [bool(v) for v in got[attr]] if attr == "cds_guard_enable"
                    else list(got[attr]))
        letters = {c[2] - 1: c[3] for c in read.cells if c[1] == "DisplayFields"}
        devices = {c[2] - 1: c for c in read.cells if c[1] == "DeviceNumber_REG"}
        for i, d in enumerate(got["dataports"][:NUM_DATA_PORTS]):
            dp = DataPortConfig(**{attr: d[attr] for _key, attr, kind in DP_FIELDS
                                   if kind != "device"})
            dp.device = _device_read(devices.get(i), d["device_number"] == -1)
            # A Name that is the default one ("DP<slot>", which to_csv writes for an unnamed
            # port, or "DP<number>", which the identity dialog treats as unset) reads as no
            # name, so the chip keeps following the port's number.
            if dp.name in (f"DP{i}", f"DP{dp.number(i)}"):
                dp.name = ""
            if i in letters:
                dp.display_fields = _disp_bits(letters[i])
            cfg.dataports[i] = dp
        display = display_fields_note(read.cells)
        for note in list(read.warnings) + ([display] if display else []):
            import_notes.warn(source, note)
        return cfg

    # ---- workspace (dict) serialisation ----
    _IFACE_ATTRS = ("num_columns", "row_rate_khz", "skipping_denominator",
                    "phy3_enabled", "s0_width", "s1_tail_width", "enforce_s1_handover",
                    "cds_bit_width", "cds_guard_enable", "cds_guard_polarity", "cds_tail",
                    "cds_drive_type", "cds_end_drive_early",
                    "enforce_cds_handover", "rows_to_draw", "description")

    # Attributes carrying a PER-SOURCE list rather than a scalar. `from_dict` copies these
    # (so a loaded workspace never shares the caller's list) and reads a scalar as the
    # value of every source.
    _IFACE_LIST_ATTRS = ("cds_guard_enable", "cds_guard_polarity", "cds_tail",
                         "cds_drive_type", "cds_end_drive_early")

    def to_dict(self) -> dict:
        """The saved form of this config (a workspace's `authoring`). Each port's device is
        `device_number` with `manager`: the Manager -1 with true, a Device its number, an
        Unset its text; `dp_number` None is -1."""
        d = {a: getattr(self, a) for a in self._IFACE_ATTRS}
        d["dataports"] = [_saved_port(dp) for dp in self.dataports]
        return d

    @classmethod
    def from_dict(cls, d: dict, source: str = "") -> "BusConfig":
        """Read a saved config (`to_dict`). Each value is written into its field's config-CSV
        cell (`_saved_cell`: a number, true, false and null as their JSON literal, a text as
        itself; a port's device by `_saved_device_cells`) over a new config's cells, and the
        text is read by `from_csv_text`: a saved config and a config CSV are read by the same
        grammar and reported in the same words, so a text a number field's grammar reads
        ("0x5", "true") is that value, and a value it does not read is reported and reads as
        the field's default. A per-source value that is not a list is one value for every
        source. Reported through import_notes under `source`, each reading as the default: a
        text field's value that is not a string, `dataports` that is not a list and a port
        that is not a mapping. Also reported: a per-source list that is not CDS_NUM_SOURCES
        long (padded with the default or cut), keys this version does not read and data ports
        past NUM_DATA_PORTS (ignored)."""
        from .. import import_notes
        rows = cls()._cells(Target.ANALYZER)
        bad: List[str] = []

        def put(key: str, i: int, value, kind: str, where: str) -> None:
            if kind == "str" and not isinstance(value, str):
                bad.append(f"{where} {shown(value)}")
            else:
                rows[key][i] = _saved_cell(value, kind)

        for key, attr, kind in IFACE_FIELDS:
            if attr in d:
                put(key, 0, d[attr], kind, attr)
        if "description" in d:
            put("Description", 0, d["description"], "str", "description")
        for attr, saved in cls._saved_per_source(d).items():
            key, kind = _PER_SOURCE_ROWS[attr]
            if not isinstance(saved, (list, tuple)):
                saved = [saved] * CDS_NUM_SOURCES
            if len(saved) != CDS_NUM_SOURCES:
                import_notes.warn(source, f"{attr} has {len(saved)} values for "
                                          f"{CDS_NUM_SOURCES} sources; the missing ones take "
                                          "their default, extra ones are ignored.")
            for i, value in enumerate(list(saved)[:CDS_NUM_SOURCES]):
                put(key, i, value, kind, f"{attr}[{i}]")
        if "cds_guard_enable" not in d and "cds_guard" in d:
            _put_packed_guard(rows, d["cds_guard"], "cds_guard_polarity" not in d, source)
        dps = d.get("dataports", [])
        if not isinstance(dps, (list, tuple)):
            bad.append(f"dataports {shown(dps)}")
            dps = []
        for i, dd in enumerate(dps[:NUM_DATA_PORTS]):
            if not isinstance(dd, dict):
                bad.append(f"dataports[{i}] {shown(dd)}")
                continue
            for key, attr, kind in DP_FIELDS:
                if attr in dd and attr not in ("device", "dp_number"):
                    put(key, i, dd[attr], kind, f"dataports[{i}].{attr}")
            number = dd.get("dp_number")
            if isinstance(number, int) and not isinstance(number, bool) and number == -1:
                rows["DataPortNumber"][i] = str(i)          # the saved form's unset
            elif "dp_number" in dd:
                rows["DataPortNumber"][i] = _saved_cell(number, "int")
            rows["DeviceNumber_REG"][i], rows["ManagerDataport"][i] = _saved_device_cells(dd)
            if "display_fields" in dd:
                bits = untrusted.whole(dd["display_fields"], 0, 7)
                rows["DisplayFields"][i] = (_disp_letters(bits) if bits is not None
                                            else _saved_cell(dd["display_fields"], "str"))
        cfg = cls.from_csv_text(_csv_text(rows), source=source)
        if bad:
            import_notes.warn(source, "values that are not valid for their field read as "
                                      f"its default: {_listed(bad, _SAVED_SHOWN)}.")
        known = set(cls._IFACE_ATTRS) | {"dataports", "cds_guard", "cds_guard_enabled",
                                         "cds_tail_width"}
        unknown = sorted(_echo(k) for k in d if k not in known)
        port_keys = {f.name for f in fields(DataPortConfig)} - {"device"} | _SAVED_DEVICE_KEYS
        unknown += [f"data port {k}" for k in sorted(
            {_echo(k) for dd in dps[:NUM_DATA_PORTS] if isinstance(dd, dict)
             for k in dd if k not in port_keys})]
        if unknown:
            import_notes.warn(source, "Visualizer config: settings this version does not "
                                      f"read, ignored: {_listed(unknown, _SAVED_SHOWN)}.")
        if len(dps) > NUM_DATA_PORTS:
            import_notes.warn(source, f"Visualizer config: {len(dps)} data ports saved; the "
                                      f"{len(dps) - NUM_DATA_PORTS} past the "
                                      f"{NUM_DATA_PORTS}th are not read.")
        return cfg

    @classmethod
    def _saved_per_source(cls, d: dict) -> dict:
        """{per-source attribute: its saved value} of saved config `d`. A config that holds no
        `cds_guard_enable` may hold the scalar `cds_guard_enabled` (when it holds no packed
        `cds_guard`), and one with no `cds_tail` the scalar `cds_tail_width`; each stands for
        every source."""
        out = {a: d[a] for a in cls._IFACE_LIST_ATTRS if a in d}
        if "cds_guard_enable" not in d and "cds_guard" not in d and "cds_guard_enabled" in d:
            out["cds_guard_enable"] = d["cds_guard_enabled"]
        if "cds_tail" not in d and "cds_tail_width" in d:
            out["cds_tail"] = d["cds_tail_width"]
        return out

    @classmethod
    def from_decoder_config(cls, d: dict, names: Optional[Mapping[Tuple[int, int], str]] = None
                            ) -> Tuple["BusConfig", int]:
        """Build (BusConfig, enabled port count) from the decoder's snooped config (swi3score
        `config_dataports()`), so an analyzed capture's bus grid can be exported as
        a visualizer settings CSV. The decoder's dataport vector is sparse and may
        exceed 12; pack the ENABLED ports into the 12 visualizer columns, preserving
        each port's device number and logical DP number. The count is the number of
        enabled decoder ports, which may exceed the 12 that fit.

        The CDS fields come across as per-source lists, so a capture's snooped CDS state
        reaches the exported CSV. Their MANAGER slot (index 0) is always the default:
        only peripherals have an addressable CDS register block, so nothing on the wire
        says how the Manager drives the CDS. A missing key keeps the constructed default.

        `names` maps (device, data port number) to a name (Session.dp_names): each packed
        port found there takes it as its `name`, the field Save Settings writes; a port
        with no entry, or whose decoder number is unset (dp_number < 0), keeps the empty name,
        which the Visualizer shows as its default.
        """
        cfg = cls()
        for a in ("num_columns", "skipping_denominator", "phy3_enabled",
                  "row_rate_khz", "description", "cds_bit_width"):
            if a in d:
                setattr(cfg, a, d[a])
        for a in cls._IFACE_LIST_ATTRS:
            if a in d and d[a]:
                v = list(d[a])
                # Tolerate a short list rather than truncating the 13 slots to it.
                got = [v[i] if i < len(v) else getattr(cfg, a)[i]
                       for i in range(CDS_NUM_SOURCES)]
                if a == "cds_guard_enable":
                    got = [bool(e) for e in got]
                setattr(cfg, a, got)
        fields_ = {f.name for f in fields(DataPortConfig)} - {"device", "dp_number"}
        enabled = [dd for dd in d.get("dataports", []) if dd.get("enabled")]
        for i, dd in enumerate(enabled[:NUM_DATA_PORTS]):
            port = DataPortConfig(**{k: v for k, v in dd.items() if k in fields_})
            device, number = dd.get("device_number", 0), dd.get("dp_number", -1)
            port.device = Manager() if device == -1 else Device(device)
            port.dp_number = number if number >= 0 else None
            if names and number >= 0:
                port.name = (names.get((device, number)) or "").strip()
            cfg.dataports[i] = port
        return cfg, len(enabled)


# The keys a saved port holds its device under (`_saved_port`, `_saved_device_cells`).
_SAVED_DEVICE_KEYS = {"device_number", "manager"}


def _saved_port(dp: DataPortConfig) -> dict:
    """The saved form of `dp` (`BusConfig.to_dict`)."""
    out = {f.name: getattr(dp, f.name) for f in fields(dp) if f.name != "device"}
    ref = dp.device
    out["device_number"] = (-1 if isinstance(ref, Manager)
                            else ref.number if isinstance(ref, Device) else ref.text)
    out["manager"] = isinstance(ref, Manager)
    out["dp_number"] = -1 if dp.dp_number is None else dp.dp_number
    return out


# The per-source rows a saved per-source list is read into: attribute -> (row, kind).
_PER_SOURCE_ROWS = {"cds_guard_enable": ("CDS_GuardEnable_REG_PerSource", "bool"),
                    "cds_guard_polarity": ("CDS_GuardPolarity_REG_PerSource", "bool"),
                    **{attr: (key, "int") for key, attr, _d in _CDS_PER_SOURCE_INT_ROWS}}

# The cell a saved number past float range is written as in a whole-number or flag field:
# 2^64 with the number's sign, outside every field's domain.
_PAST_64_BITS = str(2 ** 64)


def _as_read(v):
    """Saved value `v` as a workspace's reader reads its literal: an int by
    `untrusted.int_as_read`, ±inf past a float's range, anything else itself."""
    if isinstance(v, int) and not isinstance(v, bool):
        return untrusted.int_as_read(v)
    return v


def _saved_cell(v, kind: str) -> str:
    """The config-CSV cell a saved value `v` of a `kind` field ("int", "bool", "float" or
    "str") is read from. A value is written as its JSON literal: an int as its digits, true,
    false and null, NaN, Infinity and -Infinity, a list or mapping by its shape
    (`untrusted.shown`); a text as itself, which the CSV grammar then reads. In an "int" or
    "bool" field ±inf is the ±2^64 literal and a float with no fraction its whole number."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    v = _as_read(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if v in (float("inf"), float("-inf")):
            if kind in ("int", "bool"):
                return ("-" if v < 0 else "") + _PAST_64_BITS
            return "-Infinity" if v < 0 else "Infinity"
        if kind in ("int", "bool") and v.is_integer():
            return str(int(v))
        return repr(v)
    return v if isinstance(v, str) else shown(v)


def _saved_device_cells(dd: dict) -> Tuple[str, str]:
    """(DeviceNumber_REG, ManagerDataport) cells of saved port `dd`. `manager` true makes the
    Manager, and so does a `device_number` of -1 with no `manager` key (a file that predates
    the key); otherwise `device_number` is the device cell (`_saved_cell`; no key is Device
    0, and NaN or ±Infinity, as which an int past a float's range is read (`_as_read`), is
    written as its literal, which reads as no number) and `manager` the flag cell. A blank
    text is `none`, which reads as no number."""
    number = _as_read(dd.get("device_number", 0))
    older_manager = ("manager" not in dd and isinstance(number, int)
                     and not isinstance(number, bool) and number == -1)
    if dd.get("manager") is True or older_manager:
        return _device_cells(Manager())[0], "true"
    finite = not isinstance(number, float) or number - number == 0
    cell = _saved_cell(number, "int" if finite else "float")
    return (_device_cells(Unset(cell))[0],
            _saved_cell(dd["manager"], "bool") if "manager" in dd else "false")


def _put_packed_guard(rows: Dict[str, List[str]], packed, with_polarity: bool,
                      source: str) -> None:
    """Write a saved packed `cds_guard` (a list; a value that is not one is one value for
    every source) into the per-source guard cells: 0 off with polarity 0, 1 on with polarity
    0, 2 on with polarity 1; the polarity only `with_polarity`. Another entry is written into
    the enable cell, which reads it. A list that is not CDS_NUM_SOURCES long is reported
    under `source`."""
    if not isinstance(packed, (list, tuple)):
        packed = [packed] * CDS_NUM_SOURCES
    if len(packed) != CDS_NUM_SOURCES:
        from .. import import_notes
        import_notes.warn(source, f"cds_guard has {len(packed)} values for "
                                  f"{CDS_NUM_SOURCES} sources; the missing ones take "
                                  f"their default, extra ones are ignored.")
    for i, v in enumerate(list(packed)[:CDS_NUM_SOURCES]):
        got = untrusted.whole(v, CDS_GUARD_OFF, CDS_GUARD_G1)
        if got is None:
            rows["CDS_GuardEnable_REG_PerSource"][i] = _saved_cell(v, "bool")
            continue
        rows["CDS_GuardEnable_REG_PerSource"][i] = "0" if got == CDS_GUARD_OFF else "1"
        if with_polarity:
            rows["CDS_GuardPolarity_REG_PerSource"][i] = "1" if got == CDS_GUARD_G1 else "0"


def _csv_text(rows: Dict[str, List[str]]) -> str:
    """The config CSV of `rows` ({row: its cells}, in order); a Description row with an empty
    cell is not written."""
    buf = io.StringIO()
    w = csv.writer(buf)
    for key, cells in rows.items():
        if key != "Description" or cells[0]:
            w.writerow([key] + cells)
    return buf.getvalue()


def demo_config() -> BusConfig:
    """A small, valid starting point: one stereo PCM source on DP0 at 16 columns
    (4-bit samples, two channels) so a fresh authoring view shows a clean,
    clash-free placement. Data starts at column 2, leaving Column 0 for the CDS
    and Column 1 for the CDS handover."""
    cfg = BusConfig(num_columns=15, row_rate_khz=3072.0)
    dp = cfg.dataports[0]
    dp.enabled = True
    dp.enable_ch = 0b11          # two channels (stereo)
    dp.sample_size = 3           # 4-bit samples
    dp.interval = 7              # 8-row interval
    dp.horizontal_start = 2      # start at column 2 (CDS = col 0, CDS handover = col 1)
    dp.horizontal_count = 7      # owns 8 columns (excess-1) → 2 ch × 4 bits
    dp.scrambler_en = True
    return cfg
