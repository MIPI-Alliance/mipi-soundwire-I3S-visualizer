"""Visualizer config-CSV version upgrader.

The SWI3S Visualizer / Studio has written its dataport-configuration CSV in
several formats over time:

* **legacy (v1.73 / v1.74)** — human-readable field names (``Columns per Row
  (2-32)``, ``Data Port Enabled``, ``Data Port Horizontal Start`` …) with a
  ``Save file using excess one`` encoding flag. v1.74 split the interval into
  ``Data Port Interval Integer`` + ``Data Port Interval Numerator`` and renamed
  the denominator; v1.73 used a single ``Data Port Interval``.
* **v2.0** — register-style field names (``NumColumns_REG``,
  ``EnableCh_REG`` …). This is what the C++ ``SwI3sConfig::LoadCsvText`` /
  ``swi3score.read_config`` parser reads.
* **v3.0.0 (current)** — v2.0 plus a per-DP ``DataPortNumber`` row (logical DP
  number, distinct from the column index).

This module detects the format and upgrades any older one to the CURRENT format
so old files open everywhere (Compare, the decode config, the authoring panel).
What an upgrade could not carry over (an unrecognised field, a v2.0 file the model
could not read, a file with no config fields at all) is reported through
``import_notes`` under the original file's name, and ``report_csv_warnings`` reports
what the native loader did not read as written. The upgrade always converges on the
swviz model — parse into an ``Interface`` / ``VizConfig`` then re-serialise with
``CSVHandler.save_csv`` — so
new fields added in future versions are written automatically; the converter
only has to learn how to READ each older layout, not how to emit the newest one.

``convert()`` (legacy dict → model) is shared with the standalone
``tools/csv_converter/convert_174.py`` CLI, which wraps it.
"""
from __future__ import annotations

import csv
import io
import logging
import math
import re
from typing import Callable, Dict, List, Optional, Tuple

from .. import import_notes
from ..model import config_csv
from ..untrusted import clipped, quoted, read_text_head

logger = logging.getLogger(__name__)

NUM_DP = 12

# ---- legacy (human-readable) field vocabulary -----------------------------
# Field names (already normalised: trailing "(range)" descriptors stripped).
_INTERFACE_FIELDS = {
    'Columns per Row', 'S0 S1 Enabled', 'S0 Width', 'CDS Guard Enabled',
    'CDS Guard Polarity', 'CDS Tail Width', 'Interval Denominator', 'Skipping Denominator',
    'CDS/S0 Handover Width', 'Draw S0 Handover', 'Row Rate [kHz]', 'Rows to Draw',
}
_DP_FIELDS = {
    'Data Port Name', 'Data Port Device Number', 'Data Port Channels',
    'Data Port Channel Grouping', 'Data Port Channel Group Spacing',
    'Data Port Sample Width', 'Data Port Sample Grouping',
    'Data Port Interval', 'Data Port Interval Integer', 'Data Port Interval Numerator',
    'Data Port Offset', 'Data Port Horizontal Start', 'Data Port Horizontal Count',
    'Data Port Tail Width', 'Data Port Bit Width', 'Source', 'Draw Data Port Handover',
    'Data Port Guard Enabled', 'Data Port Enabled', 'Data Port In Manager', 'Data Port DRI',
}
# Legacy files may include an encoding flag; act on it (see convert) but don't warn.
_SILENT_SKIP = {'Save file using excess one'}
_KNOWN = _INTERFACE_FIELDS | _DP_FIELDS | _SILENT_SKIP

# Field names that only the legacy human-readable export has (never register-style).
_LEGACY_MARKERS = ('Columns per Row', 'Save file using excess one', 'Data Port Name')

# Trailing "(2-32)", "(0-8)", "[kHz] (1-48000)" are descriptive — drop when matching.
_RANGE_RE = re.compile(r'\s*\([^)]*\)\s*$')


def _normalize(name: str) -> str:
    return _RANGE_RE.sub('', name).strip()


_TRUE_TEXT = ('true', '1', 'yes')
_FALSE_TEXT = ('false', '0', 'no')


def _parse_bool(s: str, field: str = '', clamped: Optional[Callable[[str], None]] = None
                ) -> bool:
    """`s` as a flag: true/1/yes and false/0/no, in any case. Any other text is false and,
    with `clamped`, reported as a value that did not fit, naming `field`."""
    text = str(s).strip().lower()
    if text in _TRUE_TEXT:
        return True
    if text not in _FALSE_TEXT and clamped:
        clamped(f"{field or 'a flag'} is {quoted(str(s).strip())}, not true or false; "
                f"false is used")
    return False


def _rows(text: str) -> List[Tuple[str, List[str]]]:
    """(field name, values) per row. A row the csv module cannot read (a cell over its
    field limit) raises ValueError naming the line."""
    out: List[Tuple[str, List[str]]] = []
    reader = csv.reader(io.StringIO(text))
    try:
        for row in reader:
            if not row or not row[0].strip():
                continue
            out.append((_normalize(row[0]), [v.strip() for v in row[1:]]))
    except csv.Error as exc:
        raise ValueError(f"line {reader.line_num}: {exc}") from None
    return out


def legacy_dict_from_text(text: str) -> Dict[str, List[str]]:
    """Parse legacy CSV text into {normalised field name -> values}."""
    return {f: v for f, v in _rows(text)}


def read_config_text(path, source: str = "") -> str:
    """The text of the config CSV at `path` (`config_csv.read_config_file`); what reading its
    bytes noted is reported through import_notes under `source` (default the file's name).
    ValueError naming the file when it is over `config_csv.MAX_CONFIG_BYTES`."""
    name = import_notes.source_name(str(source or path))
    text, notes = config_csv.read_config_file(path, source=name)
    for note in notes:
        import_notes.warn(name, note)
    return text


def read_legacy_csv(path) -> Dict[str, List[str]]:
    """Read a legacy CSV file into {normalised field name -> values}; ValueError naming
    the file as `read_config_text` does."""
    return legacy_dict_from_text(read_config_text(path))


def _whole(text: str, field: str, port: Optional[int] = None) -> int:
    """`text` as a whole number; ValueError naming the field (and data port) when it is
    not one."""
    try:
        return int(text)
    except ValueError:
        where = f" for data port {port}" if port is not None else ""
        raise ValueError(f"{field}{where} is {quoted(text)}, not a whole number") from None


def _get_int(old: Dict[str, List[str]], field: str, i: int, default: int) -> int:
    vals = old.get(field, [])
    return _whole(vals[i], field, i) if i < len(vals) else default


def _get_bool(old: Dict[str, List[str]], field: str, i: int, default: bool,
              clamped: Optional[Callable[[str], None]] = None) -> bool:
    vals = old.get(field, [])
    if i >= len(vals):
        return default
    return _parse_bool(vals[i], f"{field} for data port {i}", clamped)


def _get_str(old: Dict[str, List[str]], field: str, i: int, default: str) -> str:
    vals = old.get(field, [])
    return vals[i] if i < len(vals) else default


# Most unrecognised legacy field names one import warning lists.
_LISTED_FIELDS = 8

# Most channels a data port enables (EnableCh_REG is 16 bits).
_MAX_CHANNELS = 16


def _store(obj, attr: str, value, field: str, text: str) -> None:
    """Set `obj.attr` to `value`, read from the legacy row `field` as `text`; a value the
    model refuses raises ValueError naming the field and the cell."""
    try:
        setattr(obj, attr, value)
    except ValueError as exc:
        raise ValueError(f"{field} is {quoted(text)}, which the model refuses "
                         f"({exc})") from None


def convert(old: Dict[str, List[str]], warn: Callable[[str], None],
            source_stem: str = '', clamped: Optional[Callable[[str], None]] = None):
    """Convert a parsed legacy (v1.73/v1.74) config dict to (Interface, VizConfig).

    Shared by the app's silent open path and the convert_174 CLI. Unrecognised
    fields are reported via ``warn``. A value the converter changes to fit (a count below
    1, more channels than a port has, Row Rate or Rows to Draw outside its range, a flag that is not
    true/false/1/0/yes/no, which reads as false, a CDS/S0 Handover Width outside 0..3, a
    Device Number naming no device, whose port is disabled) is reported via ``clamped`` as text
    naming the field, the port and the value used. The CDS guard, polarity and tail width
    are written to every CDS source. A cell that is not a whole number, a Row Rate that is
    not a finite number, and an interface value the model refuses (Columns per Row, S0 Width,
    CDS Tail Width, Skipping Denominator) raise ValueError naming the field and the cell.
    Per-port numbers are written as given; the native loader range-checks them."""
    from ..swviz.config.constants import DataPortRanges, InterfaceRanges, SpecialDevices
    from ..swviz.models import Interface
    from ..swviz.models.enums import DisplayField
    from ..swviz.version import app_version
    from ..swviz.viz import VizConfig

    # app_version(), not the APP_VERSION literal.
    note = f'converted from SWI3S legacy CSV to v{app_version()}'
    iface = Interface()
    viz = VizConfig()
    iface.description = f'{source_stem} — {note}' if source_stem else note

    # Legacy writes `Save file using excess one,True` when the four count-style DP
    # fields (Channels, Sample Width, Sample Grouping, Interval) are stored as raw
    # REGs; otherwise they're 1-based counts needing a -1. `Columns per Row` is
    # always a natural value regardless, so NumColumns_REG is always value - 1.
    already_excess_one = _parse_bool((old.get('Save file using excess one') or ['False'])[0],
                                     'Save file using excess one', clamped)

    def flag(field: str) -> bool:
        """The first value of the legacy row `field` as a flag."""
        return _parse_bool(old[field][0], field, clamped)

    # --- Interface --- (guard on truthiness: a present-but-empty row has [] values,
    # so `in old` would pass but old[k][0] would IndexError.)
    if old.get('Columns per Row'):
        _store(iface, 'NumColumns_REG',
               _whole(old['Columns per Row'][0], 'Columns per Row') - 1,
               'Columns per Row', old['Columns per Row'][0])
    if old.get('S0 S1 Enabled'):
        iface.phy3_enabled = flag('S0 S1 Enabled')
    if old.get('S0 Width'):
        _store(iface, 's0_width', _whole(old['S0 Width'][0], 'S0 Width'),
               'S0 Width', old['S0 Width'][0])
    if old.get('CDS Guard Enabled'):
        iface.CDS_GuardEnabled_REG = flag('CDS Guard Enabled')
    # A file with no polarity row reads polarity 0 (Guard 0).
    if old.get('CDS Guard Polarity'):
        iface.CDS_GuardPolarity_REG = flag('CDS Guard Polarity')
    # One guard for every source, as the current format's per-source rows carry it: the
    # enable and the polarity independently, a polarity kept whether or not the guard is on.
    sources = len(iface.CDS_GuardEnable_PerSource)
    iface.CDS_GuardEnable_PerSource = [bool(iface.CDS_GuardEnabled_REG)] * sources
    iface.CDS_GuardPolarity_PerSource = [int(bool(iface.CDS_GuardPolarity_REG))] * sources
    if old.get('CDS Tail Width'):
        _store(iface, 'CDS_TailWidth_REG', _whole(old['CDS Tail Width'][0], 'CDS Tail Width'),
               'CDS Tail Width', old['CDS Tail Width'][0])
        # One width for every source, as the current format's per-source row carries it.
        iface.CDS_Tail_PerSource = [iface.CDS_TailWidth_REG] * len(iface.CDS_Tail_PerSource)
    # v1.74's UI label is "Skipping Denominator"; its loader expects "Interval
    # Denominator". Accept either; prefer the newer name if both exist.
    denom = old.get('Skipping Denominator') or old.get('Interval Denominator')
    if denom:
        _store(iface, 'SkippingDenominator_REG', _whole(denom[0], 'Skipping Denominator'),
               'Skipping Denominator', denom[0])
    if old.get('CDS/S0 Handover Width'):
        # Legacy packed CDS handover and S1 tail into one width field. Split:
        # EnforceCDSHandover on when width>=1; S1TailWidth_REG is 0 for width 0-1,
        # 1 for width 2, 2 for width >=3.
        w = _whole(old['CDS/S0 Handover Width'][0], 'CDS/S0 Handover Width')
        iface.cds_handover_enabled = w > 0
        iface.tail_width = min(2, max(0, w - 1))
        if not 0 <= w <= 3 and clamped:
            clamped(f"CDS/S0 Handover Width {w} is outside 0 to 3; "
                    f"{'a handover and ' if w > 0 else ''}an S1 tail width of "
                    f"{iface.tail_width} {'are' if w > 0 else 'is'} used")
    if old.get('Draw S0 Handover'):
        iface.s1_handover_enabled = flag('Draw S0 Handover')
    if old.get('Row Rate [kHz]'):
        text = old['Row Rate [kHz]'][0]
        try:
            rate = float(text)
        except ValueError:
            raise ValueError(f"Row Rate [kHz] is {quoted(text)}, not a number") from None
        if not math.isfinite(rate):
            raise ValueError(f"Row Rate [kHz] is {quoted(text)}, not a finite number")
        low, high = InterfaceRanges.MIN_ROW_RATE, InterfaceRanges.MAX_ROW_RATE
        iface.row_rate = min(high, max(low, rate))
        if iface.row_rate != rate and clamped:
            clamped(f"Row Rate [kHz] {clipped(text)} is outside {low:g} to {high:g}; "
                    f"{iface.row_rate:g} is used")
    if old.get('Rows to Draw'):
        rows = _whole(old['Rows to Draw'][0], 'Rows to Draw')
        low, high = InterfaceRanges.MIN_ROWS, InterfaceRanges.MAX_ROWS
        viz.rows_to_draw = min(high, max(low, rows))
        if viz.rows_to_draw != rows and clamped:
            clamped(f"Rows to Draw {rows} is outside {low} to {high}; "
                    f"{viz.rows_to_draw} is used")

    # Subtract 1 unless the file was saved in excess-one mode (REGs on disk).
    def excess1(field: str, i: int, default: int) -> int:
        raw = _get_int(old, field, i, default)
        if already_excess_one:
            return raw
        if raw < 1 and clamped:
            clamped(f"{field} {raw} for data port {i} is below 1; 1 is used")
        return max(0, raw - 1)

    # v1.74 splits the interval into Integer + Numerator; v1.73 has a single
    # "Data Port Interval". Accept whichever the file carries.
    interval_field = ('Data Port Interval Integer'
                      if 'Data Port Interval Integer' in old else 'Data Port Interval')

    # --- Per-DP ---
    for i in range(NUM_DP):
        cfg = iface.data_ports[i].config

        # Channels: human form is a count N (1 -> 1 channel); excess-one form stores
        # N-1 on disk. Both end at a (1<<count)-1 bitmask.
        raw_ch = _get_int(old, 'Data Port Channels', i, 1)
        n_channels = (raw_ch + 1) if already_excess_one else raw_ch
        # The count the file means, when it stores one less.
        means = f" ({n_channels} channels)" if already_excess_one else ""
        if n_channels > _MAX_CHANNELS:
            if clamped:
                clamped(f"Data Port Channels {raw_ch}{means} for data port {i} is above "
                        f"{_MAX_CHANNELS}; {_MAX_CHANNELS} channels are enabled")
            n_channels = _MAX_CHANNELS
        elif n_channels < 1 and clamped:
            clamped(f"Data Port Channels {raw_ch}{means} for data port {i} is below 1; no "
                    f"channel is enabled")
        cfg.EnableCh_REG = (1 << n_channels) - 1 if n_channels > 0 else 0

        cfg.ChannelGrouping_REG = _get_int(old, 'Data Port Channel Grouping', i, 0)
        cfg.Spacing_REG = _get_int(old, 'Data Port Channel Group Spacing', i, 0)
        cfg.SampleSize_REG = excess1('Data Port Sample Width', i, 1)
        cfg.SampleGrouping_REG = excess1('Data Port Sample Grouping', i, 1)
        cfg.Interval_REG = excess1(interval_field, i, 1)
        cfg.SkippingNumerator_REG = _get_int(old, 'Data Port Interval Numerator', i, 0)
        cfg.Offset_REG = _get_int(old, 'Data Port Offset', i, 0)
        cfg.HorizontalStart_REG = _get_int(old, 'Data Port Horizontal Start', i, 0)
        cfg.HorizontalCount_REG = _get_int(old, 'Data Port Horizontal Count', i, 0)
        cfg.TailWidth_REG = _get_int(old, 'Data Port Tail Width', i, 0)
        cfg.BitWidth_REG = _get_int(old, 'Data Port Bit Width', i, 0)
        # Legacy Source=True means "is a source". PortDirection_REG=0 for source.
        cfg.PortDirection_REG = not _get_bool(old, 'Source', i, True, clamped)
        cfg.GuardEnable_REG = _get_bool(old, 'Data Port Guard Enabled', i, False, clamped)
        cfg.SubRowInterval_REG = _get_bool(old, 'Data Port DRI', i, False, clamped)

        # _REG fields with no legacy source — user-specified defaults.
        cfg.GuardPolarity_REG = False
        cfg.FlowMode_REG = 0
        cfg.PortMode_REG = 0
        cfg.ScramblerEn_REG = False

        fcp_cfg = iface.flow_control_ports[i].config
        fcp_cfg.FCP_HorizontalStart_REG = 0
        fcp_cfg.FCP_BitWidth_REG = 0
        fcp_cfg.FCP_TailWidth_REG = 0
        fcp_cfg.FCP_Offset_REG = 0
        fcp_cfg.FCP_GuardEnable_REG = False
        fcp_cfg.FCP_GuardPolarity_REG = False

        viz_dp = viz.data_ports[i]
        viz_dp.name = _get_str(old, 'Data Port Name', i, f'DP{i}')
        viz_dp.enabled = _get_bool(old, 'Data Port Enabled', i, False, clamped)
        viz_dp.enable_handover = _get_bool(old, 'Draw Data Port Handover', i, True, clamped)
        viz_dp.display_fields = DisplayField.SAMPLE | DisplayField.CHANNEL

        # Only In Manager makes the Manager's port. A device number naming no device is not
        # assigned (the model holds the Manager and the CDS on negative numbers): the port
        # is disabled, as the config CSV reader disables it.
        number = _get_int(old, 'Data Port Device Number', i, 0)
        if _get_bool(old, 'Data Port In Manager', i, False, clamped):
            iface.set_dp_device(i, SpecialDevices.MANAGER)
        elif 0 <= number <= DataPortRanges.MAX_DEVICE_NUMBER:
            iface.set_dp_device(i, number)
        else:
            viz_dp.enabled = False
            if clamped:
                clamped(f"Data Port Device Number {number} for data port {i} names no device "
                        f"(0 to {DataPortRanges.MAX_DEVICE_NUMBER}); the port is disabled")

    for name in old:
        if name not in _KNOWN:
            warn(name)

    return iface, viz


# ---- version detection + upgrade ------------------------------------------

def looks_like_config(lines) -> bool:
    """Whether the first `lines` of a CSV are a Visualizer config: a row whose name (its
    first field) is AppVersion or NumColumns, ends _REG, or starts with a legacy
    v1.73/v1.74 field name (_LEGACY_MARKERS). A capture CSV's first field is Time, so a
    channel named …_REG does not make one."""
    for ln in lines:
        name = _normalize(ln.split(",", 1)[0].strip().strip('"'))
        if (name.startswith(("AppVersion", "NumColumns")) or name.endswith("_REG")
                or name.startswith(_LEGACY_MARKERS)):
            return True
    return False


SNIFF_BYTES = 1 << 16          # the start of a file `is_config_file` reads
SNIFF_LINES = 40


def is_config_file(path) -> bool:
    """Whether the file at `path` is a Visualizer config: `looks_like_config` of the first
    SNIFF_LINES whole lines of its first SNIFF_BYTES, read as text as every reader of a config
    CSV reads it (`untrusted.read_text_head`). ValueError for a path that is not a regular
    file; OSError when the file cannot be read."""
    text, cut = read_text_head(path, SNIFF_BYTES, source=import_notes.source_name(str(path)))
    lines = re.split(r"\r\n|\r|\n", text)
    whole = lines[:-1] if cut else lines          # a line the cut divides is not read
    return looks_like_config(whole[:SNIFF_LINES])


def detect_version(text: str) -> str:
    """Classify config-CSV `text` as 'legacy', 'register_old' (v2.0, no
    DataPortNumber), 'current' (v3.0), or 'unknown'."""
    fields = {f for f, _ in _rows(text)}
    if any(f.startswith(m) for m in _LEGACY_MARKERS for f in fields):
        return "legacy"
    if any(f == "NumColumns_REG" or f.endswith("_REG") for f in fields):
        return "current" if "DataPortNumber" in fields else "register_old"
    return "unknown"


def _model_to_text(iface, viz) -> str:
    """Serialise an (Interface, VizConfig) to CURRENT-format CSV text."""
    from ..swviz.io.csv_handler import CSVHandler
    return CSVHandler.save_csv_text(iface, viz)


def _upgrade_register_text(text: str, source: str = "") -> str:
    """Upgrade a v2.0 register-style CSV to current: it is read by the config reader into a
    BusConfig, with each data port's number its column's (a v2.0 file has no DataPortNumber
    row), and written as Save Settings writes it. The flow control port registers of a port
    in FlowMode 0 or 1 are written as 0, as the Visualizer saves them. Each note reading the
    file gave that reading the upgraded text does not give again, and each non-zero register
    cleared, is an import warning for `source`; what the upgraded text's reader notes is
    that reader's to report."""
    from ..model.bus_config import NUM_DATA_PORTS, BusConfig
    numbers = "DataPortNumber," + ",".join(str(i) for i in range(NUM_DATA_PORTS))
    with import_notes.collect() as read:
        cfg = BusConfig.from_csv_text(text.rstrip("\r\n") + "\n" + numbers + "\n", source)
    cleared = cfg.clear_unused_fcp()
    with import_notes.collect() as again:
        BusConfig.from_csv_text(cfg.to_csv(), source)
    repeated = {n.message for n in again}
    notes = [n.message for n in read if n.message not in repeated]
    if cleared:
        notes.append("a flow control port is not in use in FlowMode 0 or 1, so its non-zero "
                     f"FCP registers are written as 0: {'; '.join(cleared)}.")
    for note in notes:
        import_notes.warn(source, f"upgrading this v2.0 config: {note}")
    return cfg.to_csv()


def _legacy_short_rows(old: Dict[str, List[str]]) -> List[str]:
    """Per-DP legacy fields with fewer than NUM_DP values, as 'name (n of 12)'."""
    return [f"{name} ({len(vals)} of {NUM_DP})" for name, vals in old.items()
            if name in _DP_FIELDS and len(vals) < NUM_DP]


# The legacy rows every v1.73 and v1.74 export writes. The interval is one row in v1.73
# and two in v1.74; each name in a tuple is one form of the same row.
_LEGACY_INTERFACE_ROWS: Tuple[Tuple[str, ...], ...] = (('Columns per Row',),
                                                        ('Row Rate [kHz]',))
_LEGACY_DP_ROWS: Tuple[Tuple[str, ...], ...] = (
    ('Data Port Device Number',), ('Data Port Channels',), ('Data Port Sample Width',),
    ('Data Port Interval', 'Data Port Interval Integer'), ('Data Port Offset',),
    ('Data Port Horizontal Start',), ('Data Port Horizontal Count',), ('Source',),
    ('Data Port Enabled',))


def _legacy_absent_rows(old: Dict[str, List[str]]) -> List[str]:
    """The rows of `_LEGACY_INTERFACE_ROWS`, and of `_LEGACY_DP_ROWS` when the file has
    any per-port row, that `old` lacks, each by its last name."""
    want = list(_LEGACY_INTERFACE_ROWS)
    if any(name in _DP_FIELDS for name in old):
        want += _LEGACY_DP_ROWS
    return [forms[-1] for forms in want if not any(f in old for f in forms)]


def to_current_text(text: str, source: str = "") -> str:
    """Upgrade config-CSV `text` to the CURRENT register-style format.

    Already-current (or unrecognised) text is returned unchanged; legacy
    (v1.73/v1.74) and v2.0 files are converted. `source` names the file in the import
    warnings: unrecognised legacy fields, legacy rows every legacy export writes that
    are missing (the per-port ones when the file has a per-port row), legacy per-port rows
    short of a value per data port, a v2.0 file that does not upgrade, and text with no config fields at all (an empty
    or blank file included)."""
    version = detect_version(text)
    if version == "unknown":
        import_notes.warn(source, "no config field is recognised (no _REG row and "
                          "no legacy field); every setting takes its default.")
        return text
    if version == "current":
        return text
    if version == "legacy":
        skipped: List[str] = []
        changed: List[str] = []
        try:
            old = legacy_dict_from_text(text)
            iface, viz = convert(old, skipped.append, clamped=changed.append)
            out = _model_to_text(iface, viz)
        except Exception as exc:  # noqa: BLE001 — turn a cryptic model error into a clear one
            # A legacy CSV can't be read as-is (the C++/BusConfig parsers only read
            # register-style), so surface a clear failure rather than a raw
            # descriptor ValueError from an out-of-range field.
            raise ValueError(f"could not convert legacy visualizer CSV: {exc}") from exc
        for name in skipped:
            logger.warning("config CSV: skipped unrecognised legacy field %r", name)
        if skipped:
            n = len(skipped)
            import_notes.warn(source, f"{n} legacy field{'s are' if n != 1 else ' is'} not "
                              f"recognised and {'were' if n != 1 else 'was'} skipped: "
                              + ', '.join(clipped(f) for f in skipped[:_LISTED_FIELDS])
                              + (f" and {n - _LISTED_FIELDS:,} more" if n > _LISTED_FIELDS
                                 else "") + ".")
        if changed:
            n = len(changed)
            shown = '; '.join(changed[:4]) + (' …' if n > 4 else '')
            import_notes.warn(source, f"{n} legacy value{'s' if n != 1 else ''} did not fit "
                              f"and {'were' if n != 1 else 'was'} changed: {shown}.")
        absent = _legacy_absent_rows(old)
        if absent:
            import_notes.warn(source, "legacy rows missing, each taking its default for "
                              f"every data port or the interface: {', '.join(absent)}.")
        short = _legacy_short_rows(old)
        if short:
            import_notes.warn(source, "legacy per-port rows with fewer values than data "
                              f"ports, the missing ports taking defaults: {', '.join(short)}.")
        return out
    return _upgrade_register_text(text, source)       # register_old (v2.0)


def current_text(path, source: str = "") -> str:
    """The current-format text of the config CSV at `path`, which every reader of a config
    CSV the user names reads: the decode (`DecoderSettings.config_text`), the expected
    registers, the column count and Bus Config. Its bytes become text once
    (`read_config_text`) and a legacy or v2.0 file is upgraded (`to_current_text`); what each
    step notes is reported under `source` (default the file's name). What the core's reader
    notes of the text is reported by its reader (`report_csv_warnings`, Bus Config's read).
    ValueError naming the file when it is too large or does not upgrade; OSError when it
    cannot be read."""
    name = import_notes.source_name(str(source or path))
    text = read_config_text(path, name)
    try:
        return to_current_text(text, name)
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None


def report_csv_warnings(text: str, source: str) -> List[str]:
    """Report, as import warnings for `source`, what the core's config reader does not read
    as written in current-format config-CSV `text` (`ConfigRead.warnings`): a port disabled
    for its DeviceNumber_REG, a value masked or clamped to its register field, a Reserved
    value, an unreadable cell, and DisplayFields letters it does not read
    (`bus_config.display_fields_note`). Returns the messages."""
    from ..model.bus_config import display_fields_note
    name = import_notes.source_name(str(source))
    read = config_csv.read_config(text, source=name)
    display = display_fields_note(read.cells)
    msgs = [str(m) for m in read.warnings] + ([display] if display else [])
    for m in msgs:
        import_notes.warn(name, m)
    return msgs


def config_csv_text(path, source: str = "") -> str:
    """`current_text` of the config CSV at `path`, with what the core's reader notes of it
    reported too: the text a decode reads, every note on it reported once under `source`
    (default the file's name)."""
    text = current_text(path, source)
    report_csv_warnings(text, source or path)
    return text

