"""A decoded analysis session: capture -> decode -> commands, audio, register
files, and bus-grid layout. Keeps the C++ Decoder alive so the grid can be
re-queried, and rebuilds register state as-of a time cursor.
"""
from __future__ import annotations

import bisect
import contextlib
import copy
import dataclasses
import math
import operator
import os
import sys
import threading
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple, Union, get_args

import numpy as np
import swi3score

from . import dlv_clock, untrusted
from .analysis.dlv_detect import ColumnPick, Family, capture_family
from .analysis.link_control import (
    LinkControlResult,
    _start_pulse,
    clock_resumes,
    decode_link_control,
    decode_link_controls,
)
from .config_csv_import import ConfigCsvImporter, ConfigCsvSource, CsvChange, UnreadCsv, read_reason
from .ingest import saleae_binary, transitions
from .ingest.capture import Capture
from .ingest.timebase import MAX_RATE_HZ, How
from .model import DeviceRegisterFile, Provenance, RegisterMap
from .model.registers import commit_takes_effect
from .nputil import blockwise, in_window, window_bound
from .nputil import searchsorted as _searchsorted
from .row_clock import RowClock, Segment

# ABI the Python side expects from the swi3score native module; bindings.cpp `score_abi`
# states the same number and rule. Bump both together whenever a core built before a change
# would read, accept or decode differently, once per release: a number no release carries yet
# is not bumped again. tests/test_release_gate.py enforces the rule by a conservative proxy:
# when the native sources (the .cpp, .h and .hpp under native/swi3score and the build files
# that compile them, not README or other docs) changed since the last release tag reachable
# from HEAD, this number is above that tag's.
_REQUIRED_SCORE_ABI = 22


# A config CSV imposed on ONE region (Session.apply_config_csv_at) is kept in the source
# descriptor as "config_csv@<section index>": a flat key, so the workspace treats it like
# every other file (relative paths, Locate), with the index after the "@".
CSV_SECTION_KEY = "config_csv@"


class DecodeCancelled(Exception):
    """A decode was cancelled (decoder.cancel(), called from another thread) before it
    finished. Raised by run_watched in place of returning what the decode produced, which is
    incomplete. A Session keeps its previous decode and the inputs that decode was made
    with, like DecodeMemoryError."""


class DecodeMemoryError(MemoryError):
    """A decode was stopped because free memory fell below the floor it must leave
    (saleae_sal.decode_memory_floor). Raised instead of letting the machine compress and
    swap its way through the rest; the Session keeps its previous decode, if it had one,
    and the inputs that decode was made with."""

    def __init__(self, available: int, floor: int, progress: float):
        self.available, self.floor, self.progress = int(available), int(floor), float(progress)
        at = f" {progress:.0%} of the way through" if 0.0 < progress < 1.0 else ""
        MemoryError.__init__(
            self,
            f"The decode was stopped{at}: free memory fell to {available / 1e9:.1f} GB, "
            f"below the {floor / 1e9:.1f} GB it must leave. The audio it produces grows with "
            "the capture and cannot be predicted before decoding. Open a shorter window "
            "(Open Capture ▸ From … to …), or close other applications and try again.")


# How often the watchdog reads free memory while a decode runs. psutil's read is
# microseconds; the stdlib fallback on macOS runs vm_stat, so not every millisecond.
_WATCH_PERIOD_S = 0.25


def _raise_if_cancelled(decoder) -> None:
    if decoder.cancelled:
        raise DecodeCancelled()


# The callback `announcing_decoders` installs for the current thread.
_announcer = threading.local()


@contextlib.contextmanager
def announcing_decoders(decoder_ready):
    """Within the block, hand each decoder a Session builds on this thread to
    `decoder_ready(decoder)` before it runs: the first decode, a re-decode and every decode
    a setter or a bring-up check starts, so a caller on another thread can poll its
    progress or cancel it. Nests; the inner callback applies inside the inner block."""
    previous = getattr(_announcer, "decoder_ready", None)
    _announcer.decoder_ready = decoder_ready
    try:
        yield
    finally:
        _announcer.decoder_ready = previous


def _announce(decoder, decoder_ready=None) -> None:
    """Hand `decoder`, about to run, to `decoder_ready` when one is given and to the
    callback `announcing_decoders` installed on this thread when that is another."""
    if decoder_ready is not None:
        decoder_ready(decoder)
    scoped = getattr(_announcer, "decoder_ready", None)
    if scoped is not None and scoped != decoder_ready:
        scoped(decoder)


def run_watched(decoder) -> None:
    """decoder.run(), stopped if free memory falls below saleae_sal.decode_memory_floor().

    Raises DecodeCancelled when decoder.cancel() ended the run (decoder.cancelled), and
    DecodeMemoryError after a stop, and also
    before the audio is copied out (Session._refresh_audio) when that copy would cross the
    floor: it is the largest single allocation after the decode, and one that cannot be
    stopped once begun."""
    from .ingest import saleae_sal
    floor = saleae_sal.decode_memory_floor()
    if floor <= 0:
        decoder.run()
        _raise_if_cancelled(decoder)
        return
    done = threading.Event()
    low: List[int] = []

    def watch() -> None:
        while not done.wait(_WATCH_PERIOD_S):
            avail = saleae_sal.available_memory_bytes()
            if 0 < avail < floor:
                low.append(avail)
                decoder.request_stop()
                return

    t = threading.Thread(target=watch, name="decode-memory-watchdog", daemon=True)
    t.start()
    try:
        decoder.run()
    finally:
        done.set()
        t.join()
    _raise_if_cancelled(decoder)
    if decoder.stopped:
        raise DecodeMemoryError(low[0] if low else 0, floor, float(decoder.progress))
    need = int(decoder.audio_count) * _AUDIO_ROW_BYTES
    avail = saleae_sal.available_memory_bytes()
    if need and 0 < avail and avail - need < floor:
        raise DecodeMemoryError(avail, floor, 1.0)


class RegionCsv(NamedTuple):
    """One region's imported config CSV, as the decode and the views use it."""
    overrides: Dict[Tuple[int, int], int]   # (device, address) -> value; _CURR ranks too
    columns: int                             # its NumColumns + 1, or 0 if it names none
    written: Set[Tuple[int, int]]            # (device, address) as the CSV writes them
    replay: List[dict]                       # the CSV as a write + commit replay


#: Every DecoderSettings field, read from the binding, so a field it gains is listed too.
_SETTINGS_FIELDS = tuple(name for name, attr in vars(swi3score.DecoderSettings).items()
                         if isinstance(attr, property))


class _BringupInputs(NamedTuple):
    """What a decode runs with (Session._configure_phy): every DecoderSettings field, in
    _SETTINGS_FIELDS order, and the DLV source it reads, (audio start, columns, the
    detection's (columns, channels exchanged) or None), None for the forwarded-clock source.
    It holds every field, those the bring-ups set included: a field no bring-up sets is the
    same in two decodes of one call, so it never makes two of them differ."""
    settings: Tuple[Any, ...]
    dlv_source: Optional[Tuple[int, int, Optional["ColumnPick"]]]


def _settings_copy(settings) -> Any:
    """A DecoderSettings holding every field of `settings`."""
    out = swi3score.DecoderSettings()
    for name in _SETTINGS_FIELDS:
        setattr(out, name, getattr(settings, name))
    return out


def _csv_section_entries(source: dict) -> Dict[str, Any]:
    """{section index as written: value as written} for each region config CSV entry a
    source carries; Session reads each value with _region_csv_path."""
    return {str(key)[len(CSV_SECTION_KEY):]: path for key, path in (source or {}).items()
            if str(key).startswith(CSV_SECTION_KEY)}


def _region_csv_path(value) -> str:
    """A region config CSV entry's path; a value that is not non-empty text raises
    ValueError, so the entry is left out and reported."""
    if not isinstance(value, str) or not value:
        raise ValueError(value)
    return value


# The bus column-count range, swi3score.min_column_count..max_column_count: a forced or
# pinned count outside it is one the decode ignores.
_MIN_COLUMNS, _MAX_COLUMNS = 2, 32

# The deepest hub a device can sit behind (Devices ▸ Hub Depths…). The decoder clamps a depth
# to 0..MAX_HUB_DEPTH; a saved workspace reads this same limit (DECODE_INPUT_DOMAINS).
MAX_HUB_DEPTH = 5

# The range (lo, hi) of each decode input, as the core takes it, for the setters and for a
# saved workspace alike: a config section index, a peripheral, a peripheral or the Manager
# (-1, the core's key for a Manager data port), a data port, a register address and value,
# a hub depth, a Stream Sync Point row (-1 is Auto, `AUTO_SSP`). A setter refuses a value
# outside its range; a saved workspace leaves it out with a note.
DECODE_INPUT_DOMAINS = {
    "section": (0, 2 ** 31 - 1),
    "device": (0, 11),
    "scrambler_device": (-1, 11),
    "port": (0, 2 ** 31 - 1),
    "address": (0, 2 ** 32 - 1),
    "value": (0, 0xFF),
    "hub_depth": (0, MAX_HUB_DEPTH),
    "ssp_row": (-1, 2 ** 63 - 1),
}
_DEVICES = DECODE_INPUT_DOMAINS["device"][1] + 1
_MAX_SECTION = DECODE_INPUT_DOMAINS["section"][1]
_MAX_PORT = DECODE_INPUT_DOMAINS["port"][1]

# What a source-descriptor entry that does not parse raises.
_BAD_ENTRY = (ValueError, TypeError, OverflowError)


def _whole_entry(value) -> int:
    """`value` as an int; a float with a fractional part raises ValueError (`_BAD_ENTRY`)
    instead of being truncated."""
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(value)
    return int(value)


_DROPPED_SHOWN = 3        # keys named in one "left out" note


def warn_dropped_entries(label: str, dropped: Dict[str, List[str]]) -> None:
    """One import note, for `label`, per decode-input field with entries left out."""
    from . import import_notes
    for field, keys in dropped.items():
        if not keys:
            continue
        shown = ", ".join(keys[:_DROPPED_SHOWN])
        more = len(keys) - _DROPPED_SHOWN
        if more > 0:
            shown += f" and {more} more"
        n = len(keys)
        import_notes.warn(label,
                          f"{field}: {n} entr{'ies' if n != 1 else 'y'} that "
                          f"{'do' if n != 1 else 'does'} not read ({shown}) "
                          f"{'are' if n != 1 else 'is'} left out")


def checked_forced_column_count(value, label: Optional[str]) -> int:
    """`value` as the decode takes a forced column count: None or 0 (detect the count) or
    _MIN_COLUMNS.._MAX_COLUMNS. A whole count outside that range is reported for `label` and
    read as 0, or raises ValueError with no `label` (a setter refuses it); a value that is no
    whole number (a bool, a fraction, text) raises ValueError naming the range."""
    if value is None:
        return 0
    count = untrusted.whole(value)
    if count is None:
        raise ValueError(f"forced column count {untrusted.shown(value)} is not None, 0 or a "
                         f"whole number in {_MIN_COLUMNS}..{_MAX_COLUMNS}")
    if count and not _MIN_COLUMNS <= count <= _MAX_COLUMNS:
        outside = f"forced column count {untrusted.shown(count)} is outside " \
                  f"{_MIN_COLUMNS}..{_MAX_COLUMNS}"
        if label is None:
            raise ValueError(outside)
        from . import import_notes
        import_notes.warn(label, f"{outside}; the column count is detected")
        return 0
    return count


def checked_scrambler_overrides(overrides, label: str) -> Dict[Tuple[int, int], bool]:
    """`overrides` ({(device, dp): on}) as the decode takes them. An entry whose key is not a
    tuple or list of (device -1..11, data port 0.._MAX_PORT) whole numbers is left out and
    reported for `label`, naming the key."""
    out: Dict[Tuple[int, int], bool] = {}
    bad: List[str] = []
    for key, on in dict(overrides or {}).items():
        try:
            if not isinstance(key, (tuple, list)) or len(key) != 2:
                raise ValueError(key)
            dev, dp = (_whole_entry(k) for k in key)
            if not (-1 <= dev < _DEVICES and 0 <= dp <= _MAX_PORT):
                raise ValueError(key)
        except _BAD_ENTRY:
            bad.append(repr(key))
            continue
        out[(dev, dp)] = bool(on)
    warn_dropped_entries(label, {"scrambler_overrides": bad})
    return out


@dataclass(frozen=True)
class ManualSsp:
    """A Stream Sync Point the user set: every data port is anchored at bus `row`."""
    row: int


class _AutoSsp:
    """The Stream Sync Point a capture gives: the anchor its first SSPA announces where a
    config CSV supplies the ports and the wire commits no sync point, else the decode start.
    One instance, `AUTO_SSP`."""
    __slots__ = ()

    def __repr__(self) -> str:
        return "AUTO_SSP"


AUTO_SSP = _AutoSsp()
SspChoice = Union[ManualSsp, _AutoSsp]


def ssp_choice(row) -> SspChoice:
    """The SSP choice an `ssp_row` argument or a saved `ssp_row` names: -1 is `AUTO_SSP`, a row
    0..2**63-1 is `ManualSsp(row)`. Anything else raises ValueError naming the range
    (`untrusted.checked_whole` over DECODE_INPUT_DOMAINS["ssp_row"])."""
    row = untrusted.checked_whole(row, *DECODE_INPUT_DOMAINS["ssp_row"], "SSP row")
    return AUTO_SSP if row < 0 else ManualSsp(row)


# The spacings section_ui_stats reads at a time: its band mask and copy stay under 1 MB.
_STATS_BLOCK = 1 << 15


def _median_in_place(a: np.ndarray) -> float:
    """np.median of `a`, reordering `a` instead of copying it."""
    k = a.size // 2
    if a.size % 2:
        a.partition(k)
        return float(a[k])
    a.partition([k - 1, k])
    return (float(a[k - 1]) + float(a[k])) / 2


def zero_based_row(bus_row, origin) -> int:
    """0-based display row: the internal bus row minus the capture's row origin (the
    leading partial row of a mid-row-start capture bumps the decoder's counter), floored
    at 0. One source of truth for the app-wide 0-based row display."""
    return max(0, int(bus_row) - int(origin))


def _require_score_abi() -> None:
    """Fail with a clear, actionable message unless the loaded swi3score native module's
    score_abi equals the one this Python code expects, as the gate requires. The .so is
    built locally (not tracked in git), so pulling or switching commits without rebuilding
    leaves one built from other sources."""
    abi = int(getattr(swi3score, "score_abi", 0))
    if abi != _REQUIRED_SCORE_ABI:
        state = "out of date" if abi < _REQUIRED_SCORE_ABI else "newer than this app"
        raise RuntimeError(
            f"The swi3score native decode core is {state} (ABI {abi}; this app "
            f"needs {_REQUIRED_SCORE_ABI}). Rebuild it after pulling or switching commits:\n"
            f"    python3 -m pip install ./native\n"
            f"(or, offline:  bash native/build_local.sh)")


class Session:
    # The global config CSV's grid / register baseline (ConfigCsvImporter.reload_seed).
    _csv_replay: List[dict]
    _csv_snap: list
    _csv_base: Optional[Any]           # swi3score.ReplayCheckpoint, or None
    _ssp: SspChoice
    # The SSP row the current decode was built with, None before the first decode.
    _ssp_used: Optional[int]
    # (the decoder it was read from, its SSPA anchor): `_sspa_anchor` of the current decode.
    _ssp_anchor_of: Optional[Tuple[Any, int]]
    _mark_cache: Optional[Dict[str, Any]]
    # (the replay it is over, the interval, {replay start: [snapshot every interval]})
    _reg_checkpoints: Optional[Tuple[list, int, Dict[int, List[list]]]]

    def __init__(self, capture: Capture, *, forced_column_count: Optional[int] = None,
                 decode_audio: bool = True, config_csv: str = "",
                 scrambler_overrides=None, hub_depths=None, device_names=None,
                 register_map: Optional[RegisterMap] = None,
                 source: Optional[dict] = None, ssp_row=-1,
                 dlv: bool = False, decoder_ready=None,
                 forced_column_sections=None, label_fields=None, csv_sections=None,
                 dp_names=None, region_names=None):
        _require_score_abi()                          # clear error if the .so is stale
        self.capture = capture
        self.source = source or {"type": "capture"}   # workspace descriptor
        # Force the DLV (PHY3) recovered-clock path even without a cold-start bring-up
        # to name the PHY — set for a PARTIAL DLV capture (mid-stream differential pair),
        # detected up front (see analysis.dlv_detect / Session.from_digital_csv). The
        # column count arrives via forced_column_count. is_dlv / _configure_phy
        # honour it, so RSP recovery, the CDS symbol table, and the recovered clock all
        # work as they do for a cold-start DLV capture.
        self._dlv_forced = bool(dlv)
        # The column pick of a DLV capture whose family was measured, or None when no pick
        # ran (_autodetect_partial_dlv, which reports a swapped pair as an import warning).
        self.dlv_detected: Optional[ColumnPick] = None
        self._dlv_join = 0                          # the sample the pick's stretch starts at
        # Per-(device, dp) scrambler override: {(device, dp): bool}.
        self.scrambler_overrides = self._checked_scrambler_overrides(scrambler_overrides)
        # Per-device hub depth {device: 0..MAX_HUB_DEPTH}: a peripheral N hubs deep has its
        # response delayed 2*N frame rows; fed to the decoder so responses align.
        self.hub_depths = self._checked_hub_depths(hub_depths)
        # Per-device display names {device: str} (UI metadata; no decode effect).
        self.device_names = {int(d): str(v) for d, v in dict(device_names or {}).items()}
        # Per-(device, dp) Bus Grid label fields: 1=Sample, 2=Channel, 4=Bit, OR-ed —
        # the same DisplayField flags the Visualizer uses. Absent ports fall back to
        # _DEFAULT_LABEL_FIELDS (Channel|Bit). PURE DISPLAY: consumed by the grid
        # renderer, never by the decode, so changing it re-renders and does NOT
        # re-decode. Persisted in the source descriptor (workspace only — a new
        # capture always starts at the default).
        # Each loader leaves out an entry that does not parse; those are reported.
        dropped: Dict[str, List[str]] = {"label_fields": [], "dp_names": [],
                                         "region_names": [], "forced_column_sections": [],
                                         "csv_sections": []}
        self.label_fields: Dict[Tuple[int, int], int] = self._load_label_fields(
            label_fields if label_fields is not None
            else self.source.get("label_fields"), dropped["label_fields"])
        self._store_label_fields()               # normalise into the descriptor
        # Per-(device, dp) names the user gave the data ports, {(device, dp): str}. Display
        # only, like the label fields, and kept in the source descriptor the same way.
        self.dp_names: Dict[Tuple[int, int], str] = self._load_dp_names(
            dp_names if dp_names is not None else self.source.get("dp_names"),
            dropped["dp_names"])
        self._store_dp_names()
        # Names the user gave config regions, {section index: str} (Timeline ▸ right-click
        # a region band ▸ Rename…). Keyed like forced_column_sections, display only.
        self.region_names: Dict[int, str] = self._load_region_names(
            region_names if region_names is not None else self.source.get("region_names"),
            dropped["region_names"])
        self._store_region_names()
        self._register_map_arg = register_map
        self._source = capture.sample_source()       # keep alive for the decoder
        forced_column_count = checked_forced_column_count(forced_column_count,
                                                          self.source_label())
        # The caller's count, apart from the Safe-Lock seed that `_forced_column_count` also
        # carries: it outranks the seed and a config CSV, as it does in Decoder::run.
        self._caller_forced_columns = forced_column_count
        self._forced_column_count = forced_column_count
        self._decode_audio = bool(decode_audio)
        # Per-data-bit sample points (Raw Capture "Port Samples" overlay) are decoded
        # ON DEMAND per visible window (session.port_bit_marks → decoder.bit_samples_window),
        # reconstructed from transport checkpoints the initial decode records — so there
        # is no lazy full-capture collection / re-decode. Nothing to set here.
        # The global config CSV (ConfigCsvSource): its path is kept in the source
        # descriptor so a workspace reopen applies it again. The change notes each re-decode
        # finds wait in `_csv_unreported` until a decode is kept (`_warn_csv_changes`).
        self._csv: Optional[ConfigCsvSource] = None
        if config_csv:
            self._csv = ConfigCsvSource.read(config_csv)
            self.source["config_csv"] = self._csv.path
        self._csv_unreported: Tuple[CsvChange, ...] = ()
        # The Stream Sync Point choice (ssp_choice): a manual row is persisted in the source
        # so it survives a workspace reopen; AUTO_SSP is derived from every decode.
        self._ssp = ssp_choice(ssp_row)
        self._ssp_used = None
        self._ssp_anchor_of = None
        self._store_ssp()
        # Region-scoped forced column count {section_index: column_count}: pins ONE
        # config region's bus geometry over the snooped NumColumns / blind detector
        # (see force_column_count_at). Taken from the argument, else the source
        # descriptor. Resolved BEFORE the first decode — it changes the decode, so a
        # reopened workspace has to carry it into run() rather than re-decode after.
        pins = (forced_column_sections
                if forced_column_sections is not None
                else self.source.get("forced_column_sections") or {})
        # Each pin is read as force_column_count_in reads it (checked_forced_column_count):
        # None or 0 is no pin, and a value the setter refuses is left out with the field's
        # note.
        self.forced_column_sections: Dict[int, int] = {
            k: v for k, v in self._load_int_map(
                pins, dropped["forced_column_sections"],
                value=lambda v: checked_forced_column_count(v, None)).items() if v}
        self._store_forced_columns()             # normalise into the descriptor
        # Config CSVs imposed on one region each (apply_config_csv_at), {section: path}:
        # like the pins, read before the first decode, which they change.
        self.csv_sections: Dict[int, str] = self._load_int_map(
            csv_sections if csv_sections is not None
            else _csv_section_entries(self.source), dropped["csv_sections"],
            value=_region_csv_path)
        self._store_csv_sections()
        self._warn_dropped_entries(dropped)
        self.register_map = register_map or RegisterMap.default()   # resolves the CSVs' ranks
        self._csv_region: Dict[int, Any] = {sect: self._read_region_csv(sect, path)
                                            for sect, path in self.csv_sections.items()}
        self._csv_section_cfg = self._region_configs()
        # Debug what-if register overrides, keyed by (section_index, device, address)
        # -> byte. Section-scoped (a capture can change config mid-stream); folded
        # into the C++ decode for the matching section so the SAME override drives
        # the audio decode, bus grid, and register map (Provenance.UI). Changing an
        # override re-decodes. Empty here, so the first decode has none; saved with the
        # workspace as LinkSpec.overlay, which a reopen applies with set_register_overrides
        # once the Session is built (one more decode).
        self.register_overrides: Dict[Tuple[int, int, int], int] = {}
        settings = self._decoder_settings()
        # PHY3 (DLV) uses a recovered-clock source instead of the forwarded-clock one:
        # decode the §5.1.2 bring-up to learn the selected PHY. When it's PHY3, build a
        # DlvSampleSource over the DP wire STARTING at audio_start (so the virtual PLL
        # locks to the DLV Row-Sync edges, not the single-ended cold-start LC pulses),
        # and tell the decoder to skip NRZS and read the CDS at CDS_HorizontalStart.
        # FBCSE (PHY1/2) and mid-stream captures keep the forwarded-clock source.
        self._link_control = decode_link_control(capture)
        self._later_link_controls: Optional[List[LinkControlResult]] = None   # link_controls
        # Every decode __init__ runs is warned about once, at its end, for the decode kept.
        self._framing_warning_deferred = 1
        self._decode_checking_bringup(settings, decoder_ready)

        # Per-device peripheral (vendor) register maps, keyed by device number.
        # Imported via the register-map assistant; addresses in device-defined
        # space resolve against the matching device's map.
        self.peripheral_maps: Dict[int, object] = {}
        # CSV-import baseline: the register snapshot + grid replay an applied config
        # CSV encodes (Provenance.CSV). Empty unless a config CSV is applied — see
        # apply_config_csv / _reload_csv_seed.
        self._reload_csv_seed()
        # Whole-capture register state, sourced from the C++ decode authority (same
        # as register_files_at, whole-capture / no overrides).
        self.register_files: Dict[int, DeviceRegisterFile] = self._build_register_files(
            self._config_commands_since_reset(), None)
        # For DLV, the recovered Row Sync Points are computed now, in the load worker.
        # Sorted confirmed-commit RSP samples (viewport-independent).
        self._commit_rsp_cache = None
        if self.is_dlv:
            self._recovered_row_syncs()
        if self._ssp_anchor_moved():
            self._redecode()
        self._framing_warning_deferred = 0
        self._warn_guesses()
        self._warn_csv_changes()

    def _decode_with(self, settings, decoder_ready=None) -> None:
        """Pick the source for the PHY the bring-up named, run the decode, and take its
        results. Run once, or again when a detected bring-up is rejected after the first
        decode and had steered it (`_check_first_bringup`, `_check_later_bringups`)."""
        self._decoded_bringup = self._prepare_decode(settings)
        self._source = self._source_for_phy()
        self._build_decoder(settings)
        # The caller (e.g. the UI's decode worker thread) gets the decoder BEFORE the
        # blocking run() call, through `decoder_ready` or `announcing_decoders`, so it can
        # poll decoder.progress / progress_uis / total_uis or cancel it from another thread
        # while run() executes on this one.
        _announce(self.decoder, decoder_ready)
        run_watched(self.decoder)
        self._new_clocks(settings)

        self.commands: List[dict] = self.decoder.commands()
        # Audio is kept columnar (struct-of-arrays): a dense mic-array capture decodes
        # tens of millions of samples. `audio` (the dict list) is available as a lazy
        # property for any caller that wants it.
        self._refresh_audio()
        self.column_count: int = self.decoder.column_count
        self.row_rate_khz: float = self.decoder.row_rate_khz
        self.ui_rate_hz: float = self.decoder.measured_ui_rate_hz
        self.segments: List[dict] = self.decoder.segments()

    def _starts_at_cold_start(self) -> bool:
        """Whether the bus is at a Cold Start's reset at the capture's first UI
        (DecoderSettings.starts_at_cold_start): the capture says so (a generated stream,
        Capture.starts_at_reset), or the bring-up the decode follows first is a whole Cold
        Start (its Bus Reset rises in the capture)."""
        lc = getattr(self, "_link_control", None) or self.link_control
        return bool(self.capture.starts_at_reset) or (lc.sequence == "cold"
                                                      and lc.bus_reset_sample is not None)

    def _prepare_decode(self, settings) -> "_BringupInputs":
        """Detect a mid-stream DLV pair and set every field of `settings` the bring-ups and
        the PHY decide (`_configure_phy`); returns what the decode runs with."""
        # A mid-stream DLV (PHY3) capture has no cold-start to name the PHY. Detect it
        # from the differential-pair signature (any source: .sal / .bin / CSV / reopen),
        # so re-importing an exported partial-DLV .sal decodes like the original. Skips
        # when the PHY is already known (cold start) or DLV was forced by the caller.
        self._autodetect_partial_dlv(settings)
        return self._configure_phy(settings)

    def _decode_inputs(self, settings) -> "_BringupInputs":
        """What a decode of `settings` from `_source_for_phy` runs with."""
        dlv = ((int(self.link_control.audio_start_sample or 0), self._dlv_columns(),
                self.dlv_detected) if self.is_dlv else None)
        return _BringupInputs(tuple(getattr(settings, n) for n in _SETTINGS_FIELDS), dlv)

    _GUESSED_FRAMING_SHOWN = 5
    _framing_warning_deferred = 0

    @contextlib.contextmanager
    def _framing_warning_after(self):
        """Around a step that may decode more than once: the decodes inside it raise no
        guessed-framing warning, and on leaving the outermost one the decode kept, when it
        is a new one, is warned about once."""
        before = getattr(self, "decoder", None)
        self._framing_warning_deferred += 1
        try:
            yield
        finally:
            self._framing_warning_deferred -= 1
            kept = getattr(self, "decoder", None)
            if not self._framing_warning_deferred and kept is not before:
                self._warn_guesses()
                self._warn_csv_changes()

    # The import note for each Decoder.guesses() site, or for a (site, what) pair where the
    # guess's `what` changes the advice: a format over the guess's fields.
    _FRAMING_NOTE = ("The decode framed {what} columns at sample {sample} where {basis}; the "
                     "framing from there is a guess.")
    _GUESS_NOTES: Dict[str, str] = {
        "leading-detect": _FRAMING_NOTE,
        "resume": _FRAMING_NOTE,
        "restart": _FRAMING_NOTE,
        "resync": _FRAMING_NOTE,
        "re-detect": _FRAMING_NOTE,
        "ssp-phase": "The data ports the config CSV supplies run from sample {sample} at an "
                     "interval phase the capture does not fix ({basis}): a port of more than "
                     "one row per interval decodes garbled until one; set the SSP row to "
                     "phase it.",
        "dlv-lock": "The recovered clock's row phase from sample {sample} is a guess: {basis}.",
        "dlv-columns": "The PHY3 column count from sample {sample} ({what}) is a guess: {basis}.",
        "other-family": "The bring-up at sample {sample} selects {what}, which switches between "
                        "the forwarded clock and DLV; the decode runs on through it.",
        "warm-start": "The Warm Start at sample {sample} is framed at {what} columns, the count "
                      "before the clock stopped: the capture holds no committed NumColumns.",
        "no-configuration": "The capture configures no data port, so ports that were already "
                            "running cannot be decoded; import the Visualizer config CSV.",
        "csv-enables-no-port": "The config CSV enables no data port, so ports that were "
                               "already running cannot be decoded.",
        "csv-columns": "The config CSV places its data ports in {what}-column rows and the "
                       "capture frames none, so its ports are not decoded.",
        "csv-geometry": "The capture frames its first rows at {what} columns where {basis}: "
                        "they are decoded at {what}, and a pin on the region sets the CSV's "
                        "count.",
        "unknown-field": "{what}: {basis}.",
        "settling": "The samples of {what} from sample {sample} may be wrong ({basis} of "
                    "them): the capture joined the port running, and its descrambler settles "
                    "on the wire's bits.",
        "no-audio": "{what} runs enabled from sample {sample}, but {basis}.",
        "low-rate": "{what} is decoded from sample {sample} at {basis} samples per UI of the "
                    "recovered PHY3 clock, below 3: its data columns may be mis-sampled at "
                    "that rate.",
    }

    #: The guess sites a capture that opens with a Cold Start makes moot: no port runs before it.
    _MOOT_AFTER_A_COLD_START = frozenset({"no-configuration"})

    def _warn_guesses(self) -> None:
        """Warn (import_notes) for each decision the decode took without evidence
        (Decoder.guesses(), one note per site wording in _GUESS_NOTES), except a site
        _MOOT_AFTER_A_COLD_START names on a capture that opens with one. A site gets at
        most _GUESSED_FRAMING_SHOWN notes, then one counting the rest. A generated demo
        capture has no user file to warn about."""
        if (self.source or {}).get("type") == "demo":
            return
        from . import import_notes
        cold = self.link_control.sequence == "cold"
        shown: Dict[str, int] = {}
        guesses = list(self.decoder.guesses())
        for g in guesses + self._link_guesses(guesses):
            site = g["site"]
            if cold and site in self._MOOT_AFTER_A_COLD_START:
                continue
            shown[site] = shown.get(site, 0) + 1
            if shown[site] <= self._GUESSED_FRAMING_SHOWN:
                import_notes.warn(self.source_label(), self._GUESS_NOTES[site].format(**g))
        for site, n in shown.items():
            if n > self._GUESSED_FRAMING_SHOWN:
                import_notes.warn(self.source_label(),
                                  f"{n - self._GUESSED_FRAMING_SHOWN} more decisions of the "
                                  f"kind above ({site}) were taken without evidence.")

    def _link_guesses(self, native: List[dict]) -> List[dict]:
        """The link-control decisions the render loop notes beside the decode's (`native`):
        a DLV column count measured at a join (`dlv_detected`) that frames the first section
        (no pin and no CSV sets it) and that no NumColumns commit the decode follows in its
        stretch confirms, whatever its CRC-valid commands, unless the
        decode recorded the join's row phase as a guess (`dlv-lock`), which says so; and each
        bring-up of the other family than the capture's (`_family`), the first included,
        which the decode does not follow (`link_controls`)."""
        out = []
        pick = self.dlv_detected
        if self.is_dlv and pick is not None and self._columns_measured() and not any(
                g["site"] == "dlv-lock" for g in native):
            out.append({"site": "dlv-columns", "sample": self._dlv_join,
                "what": f"{pick.columns} columns",
                "basis": f"no NumColumns commit the decode follows confirms it, and "
                         f"{pick.valid} CRC-valid command(s) decode at it"})
        dlv = self.is_dlv
        out += [{"site": "other-family", "sample": _start_pulse(r), "what": r.phy_name,
                 "basis": ""}
                for r in [self.link_control] + self._later_bringups()
                if r.phy_name is not None and (r.phy_name == "PHY3") != dlv]
        return out

    def _columns_measured(self) -> bool:
        """Whether the first section frames at the measured pick's count alone: no pin and no
        CSV sets it (its source is the wire), and the decode follows no NumColumns commit
        before its first restart (no section there frames at another count than the one
        before it)."""
        segs = self.segments
        if not segs or self.forced_column_sections.get(0) or segs[0].get("config_source") != "wire":
            return False
        end = next((i for i, g in enumerate(segs) if g.get("restart")), len(segs))
        return not any(int(segs[i]["column_count"]) != int(segs[i - 1]["column_count"])
                       for i in range(1, end))

    def _decode_checking_bringup(self, settings, decoder_ready=None) -> None:
        """Decode, then drop any detected bring-up the decode contradicts: the first
        (`_check_first_bringup`), then each later one (`_check_later_bringups`)."""
        self._check_first_bringup(settings, decoder_ready)
        self._check_later_bringups(settings, decoder_ready)

    def _check_first_bringup(self, settings, decoder_ready=None) -> None:
        """Decode, then drop the detected first bring-up if the decode contradicts it.

        The detector reads only the raw edges, and a capture with NO bring-up can satisfy
        it. A real bring-up precedes audio mode, so no CRC-valid command (CRC-16: not by
        chance) decodes inside one.

        A detection also STEERS the decode: the PHY3 path, a column seed, the start kind,
        the clock pauses it accounts for (every input `_BringupInputs` holds). So a rejected
        one is decoded again without it whenever the inputs a decode prepared without it
        would run with differ from the kept decode's (the later bring-ups found after it
        among them, as the restart and resume points they set), and one that steered the
        decode into no valid command at all, which leaves
        nothing to contradict it, is checked by decoding without it once: kept if that finds
        no valid command inside it either. A genuine bring-up decodes valid commands after
        it, so it never pays the extra decode."""
        from . import import_notes
        lc = self._link_control
        before = (settings.forced_column_count, self._forced_column_count, settings.dlv,
                  settings.cds_horizontal_start, self._dlv_forced, self.capture,
                  self.dlv_detected)

        def restore(target=settings) -> None:
            (target.forced_column_count, self._forced_column_count, target.dlv,
             target.cds_horizontal_start, self._dlv_forced, self.capture,
             self.dlv_detected) = before

        def changes(first: Optional[LinkControlResult] = None) -> bool:
            # Whether a decode prepared with the first bring-up taken (or `first`) runs with
            # other inputs than the kept one: prepared on a copy of `settings`, with the
            # Session's attributes put back after and the preparation's notes dropped (the
            # decode kept raised them, and a decode that follows raises them again).
            kept = dict(self.__dict__)
            scratch = _settings_copy(settings)
            try:
                with import_notes.collect():
                    restore(scratch)
                    if first is not None:
                        take_first(first)
                    return self._prepare_decode(scratch) != self._decoded_bringup
            finally:
                self.__dict__.clear()
                self.__dict__.update(kept)

        def take_first(first: LinkControlResult) -> None:
            # The later bring-ups are looked for after the first one's audio start, so they
            # are searched again whenever the first changes (`link_controls`).
            self._link_control = first
            self._later_link_controls = None

        self._decode_with(settings, decoder_ready)
        if lc is None or lc.sequence == "none":
            return
        inside = self._valid_commands_inside(lc)
        if inside:
            take_first(self._no_bringup(lc, inside))
            if changes():
                restore()
                self._decode_with(settings, decoder_ready)
            return
        if not any(c.get("crc_valid") for c in self.commands) and changes(LinkControlResult()):
            restore()
            take_first(LinkControlResult())                # decode as if there were none
            self._decode_with(settings, decoder_ready)
            inside = self._valid_commands_inside(lc)
            if inside:
                take_first(self._no_bringup(lc, inside))
                return
            restore()                                      # no evidence either way: keep it
            take_first(lc)
            self._decode_with(settings, decoder_ready)

    def _check_later_bringups(self, settings, decoder_ready=None) -> None:
        """Drop a later bring-up the decode contradicts.

        The decode does not run inside a later one (from its clock stop to its restart the
        Link is inactive and nothing is decoded), so the evidence is what follows it: a
        genuine bring-up decodes CRC-valid commands after its restart, framed at the
        Safe-Lock count it selected. One after which none decodes, up to the next bring-up
        or the end, is checked by decoding once without it, and dropped if that decode finds
        CRC-valid commands from its clock stop to there (the Link never went down: its
        clock only paused). A genuine bring-up never pays the extra decode."""
        later = self.link_controls[1:]
        if not later:
            return
        spans = self._later_spans(later)
        suspects = [r for r, (restart, _stop, end) in zip(later, spans)
                    if not self._valid_commands_between(restart, end)]
        if not suspects:
            return
        everything = self._later_link_controls or []
        self._later_link_controls = [r for r in everything
                                     if not any(r is x for x in suspects)]
        self._decode_with(settings, decoder_ready)
        dropped = [r for r, (_restart, stop, end) in zip(later, spans)
                   if any(r is x for x in suspects) and self._valid_commands_between(stop, end)]
        self._later_link_controls = [r for r in everything
                                     if not any(r is x for x in dropped)]
        if len(dropped) < len(suspects):
            self._decode_with(settings, decoder_ready)      # the kept ones restart again

    def _later_spans(self, later) -> List[Tuple[int, int, int]]:
        """(restart, clock stop, end) per later bring-up: where the decode restarts, where
        the Link stopped before it, and where the next one's stop (or the capture) ends
        what it opens."""
        stops = [int(r.clock_stop_sample if r.clock_stop_sample is not None
                     else self._restart_sample(r)) for r in later]
        ends = stops[1:] + [1 << 62]
        return [(self._restart_sample(r), stop, end)
                for r, stop, end in zip(later, stops, ends)]

    def _valid_commands_between(self, lo: int, hi: int) -> bool:
        """Whether a CRC-valid command decodes with its start in [lo, hi)."""
        return self._valid_command_count(lo, hi) > 0

    def _valid_command_count(self, lo: int, hi: int) -> int:
        """CRC-valid commands with their start in [lo, hi): two binary searches over the
        commands' start samples and a prefix count of the CRC-valid ones, built once per
        `commands` list (a re-decode assigns a new one)."""
        cached = self.__dict__.get("_valid_index")
        if cached is None or cached[0] is not self.commands:
            commands = self.commands
            starts = np.fromiter((int(c.get("start_sample", 0)) for c in commands),
                                 dtype=np.int64, count=len(commands))
            valid = np.fromiter((bool(c.get("crc_valid")) for c in commands),
                                dtype=bool, count=len(commands))
            order = np.argsort(starts, kind="stable")
            prefix = np.concatenate(([0], np.cumsum(valid[order], dtype=np.int64)))
            cached = (commands, starts[order], prefix)
            self.__dict__["_valid_index"] = cached
        _commands, starts, prefix = cached
        i = int(np.searchsorted(starts, int(lo), side="left"))
        j = int(np.searchsorted(starts, int(hi), side="left"))
        return int(prefix[j] - prefix[i]) if j > i else 0

    def _valid_commands_inside(self, lc) -> int:
        """CRC-valid commands decoded inside a detected bring-up: from its first non-Idle
        phase to where audio mode begins (its audio start, or the first clock edge after its
        PhyStart when that is earlier: Man_tPhyStart may be shorter than nominal), or to the
        end of its last phase where it has none. Traffic
        BEFORE a Bus Reset is a bus that was running and then reset, which is real, so it
        does not count. A structural test, not a timing one: a genuine bring-up with
        out-of-spec timing (which the timing checks exist to report) is kept."""
        phases = [sec for sec in (lc.sections or []) if sec.get("name") != "Idle"]
        start = int(phases[0]["start"]) if phases else 0
        end = int(lc.audio_start_sample or 0)
        if not end:
            end = max((int(sec["end"]) for sec in phases), default=0)
        elif lc.phystart_sample is not None:
            end = min(end, self._restart_sample(lc))
        return self._valid_command_count(start, end)

    @staticmethod
    def _no_bringup(lc, inside: int) -> LinkControlResult:
        return LinkControlResult(
            note=f"A {lc.sequence} start was detected from the edges but {inside} "
                 f"CRC-valid command(s) decode inside it, so the capture has no bring-up "
                 f"(it starts in audio mode).")

    # ---- audio (columnar) ----
    _AUDIO_FIELDS = ("device", "dp", "channel", "sample_size", "value",
                     "index", "start_sample", "end_sample", "flow_mode", "drq_sample",
                     "transport_row")
    _AUDIO_DTYPES = {"device": np.int32, "dp": np.int32, "channel": np.int32,
                     "sample_size": np.int32, "value": np.uint32,
                     "index": np.uint64, "start_sample": np.uint64,
                     "end_sample": np.uint64, "flow_mode": np.int32,
                     "drq_sample": np.uint64, "transport_row": np.int64}

    def _build_audio_columns(self) -> Dict[str, np.ndarray]:
        """Audio as a dict of parallel NumPy arrays, from the core's `audio_columns()`."""
        return self.decoder.audio_columns()

    def _refresh_audio(self) -> None:
        self._audio_cols = self._build_audio_columns()
        # The columns above are a FULL COPY of the decode's own audio vector, and that
        # vector has no second reader: the audio store, playback, the plots, PDM decode and
        # WAV export all consume the columns, `audio` below builds its dict list from them,
        # and a re-decode constructs a new Decoder rather than re-reading this one. So hand
        # the native memory back (72 B/sample against the columns' 56).
        self.decoder.release_audio()
        self._audio_list: Optional[List[dict]] = None      # lazy dict-list cache
        self._mark_cache = None                            # lazy per-value read-mark index
        self._filtered_cache: Optional[tuple] = None        # invalidate _filtered_positions memo
        es = self._audio_cols.get("end_sample")
        self.audio_count: int = int(self._audio_cols["dp"].shape[0])
        self.audio_end_sample: int = int(es.max()) if es is not None and es.size else 0
        old = self.__dict__.get("_audio_store")
        if old is not None:                  # a new list: a failed re-decode restores the old
            self._replaced_stores = [*self.__dict__.get("_replaced_stores", ()), old]
        self._audio_store: Optional[Any] = None   # an AudioStore, built by audio_store()

    # ---- a large capture's audio on disk ----
    #: A decode whose audio columns take more bytes than this keeps its audio store's
    #: per-sample arrays in files of a scratch folder (`audio_store`). Equal to the memory
    #: watchdog's minimum free-memory floor (saleae_sal._DECODE_FLOOR_MIN).
    LARGE_CAPTURE_AUDIO_BYTES = 1 << 30

    @property
    def large_results(self) -> bool:
        """True when the decode's audio columns exceed LARGE_CAPTURE_AUDIO_BYTES."""
        return self.audio_count * _AUDIO_ROW_BYTES > self.LARGE_CAPTURE_AUDIO_BYTES

    def close(self) -> None:
        """Close the decode's audio store and every store a re-decode replaced
        (`release_replaced`). A store closed here raises on use; arrays taken from it still
        read. The Session's in-memory results stay usable, and `audio_store()` builds a new
        store. Safe to call more than once."""
        store = self.__dict__.pop("_audio_store", None)
        if store is not None:
            store.close()
        self.release_replaced()

    def release_replaced(self) -> None:
        """Close the audio stores a re-decode replaced (`_redecode`, `adopt`). A store closed
        here raises on use; arrays taken from it still read. Call it once nothing reads a
        store the Session made before the re-decode. Safe to call more than once."""
        for store in self.__dict__.pop("_replaced_stores", None) or ():
            store.close()

    def audio_columns(self) -> Dict[str, np.ndarray]:
        """The decoded audio as columnar NumPy arrays (the fast path the audio
        store consumes), one per name in `_AUDIO_FIELDS` with the dtype `_AUDIO_DTYPES`
        gives it: device, dp, channel, sample_size, value, index, start_sample,
        end_sample, flow_mode, drq_sample and transport_row."""
        return self._audio_cols

    @property
    def audio(self) -> List[dict]:
        """Audio as a list of per-sample dicts (built lazily from the columns).
        Prefer `audio_columns()` / `audio_count` / `audio_end_sample` in hot paths —
        materialising this list is expensive for large captures."""
        if self._audio_list is None:
            c = self._audio_cols
            cs = {f: c[f].tolist() for f in self._AUDIO_FIELDS}
            self._audio_list = [
                {f: cs[f][i] for f in self._AUDIO_FIELDS}
                for i in range(self.audio_count)]
        return self._audio_list

    @property
    def link_control(self) -> LinkControlResult:
        """The decoded §5.1.2 Cold/Warm Start link bring-up (PHY selection etc.),
        recovered from the raw DP/DN edges — lazy + cached (the capture's edges
        don't change across re-decodes, so this survives scrambler re-runs)."""
        if self._link_control is None:
            self._link_control = decode_link_control(self.capture)
        return self._link_control

    @property
    def link_controls(self) -> List[LinkControlResult]:
        """The capture's link bring-ups: `link_control` first, of either family (sequence
        'none' when the capture starts in audio mode), then each later start sequence after
        the Link went inactive (decode_link_controls) that the decode follows, restarting at
        it (`_restart_points`). Lazy + cached, and computed with the decode in __init__, so
        the gap search runs in the load worker rather than on the GUI thread.

        A later bring-up is listed only when it is of the decode's PHY family or names no
        PHY: PHY3 ones on a DLV decode, PHY1 and PHY2 ones on an FBCSE one. The first is
        listed whatever its family; the decode frames on the capture's family (`_family`)
        and does not follow a first bring-up of the other. A bring-up of the other family
        would switch the decode between the forwarded clock and the recovered one, while the
        sample source, the UI index every sample maps through and the Capture pane's drawing
        are each fixed per capture; so the decode runs on through it in the old geometry,
        and nothing presents it as a restart: not the Timeline, the Bus Grid or the register
        replay."""
        # The first is read live: a rejected bring-up replaces it after the first decode.
        dlv = self.is_dlv
        later = [r for r in self._later_bringups()
                 if r.phy_name is None or (r.phy_name == "PHY3") == dlv]
        return [self.link_control] + later

    def _later_bringups(self) -> List[LinkControlResult]:
        """Every later bring-up decode_link_controls finds after `link_control`, of either
        family. Cached until the first bring-up changes."""
        found = getattr(self, "_later_link_controls", None)
        if found is None:
            found = self._later_link_controls = decode_link_controls(
                self.capture, first=self.link_control)[1:]
        return found

    @staticmethod
    def _strip_start(r: LinkControlResult) -> int:
        """Where a later bring-up's strip begins: its first section (its Idle, the stretch
        the clock stopped for)."""
        return int(r.sections[0]["start"]) if r.sections else int(r.audio_start_sample or 0)

    def bringup_at(self, sample: int) -> Optional[LinkControlResult]:
        """The link bring-up whose strip contains `sample` — from its first section (a later
        one's Idle, the stretch the clock stopped for) to its audio start — or None in audio
        mode. The first bring-up's strip runs from the start of the capture; a capture that
        starts in audio mode has none, and its later bring-ups still have theirs."""
        lcs = self.link_controls
        first = lcs[0]
        if first.sequence != "none" and sample < int(first.audio_start_sample or 0):
            return first
        for r in lcs[1:]:
            if r.audio_start_sample is not None and (
                    self._strip_start(r) <= sample < int(r.audio_start_sample)):
                return r
        return None

    def phy_at(self, sample: int) -> Optional[str]:
        """The PHY named by the bring-up in force at `sample`: the last one whose strip
        begins at or before it, the first's from the start of the capture. None where that
        bring-up names none (no bring-up, or an unrecognised PHY number)."""
        phy = self.link_control.phy_name
        for r in self.link_controls[1:]:
            if self._strip_start(r) <= sample:
                phy = r.phy_name
        return phy

    @staticmethod
    def _bus_reset_start(r: LinkControlResult) -> int:
        """Where a Cold Start's Bus Reset begins (its LC:00, else the LC:10 rise)."""
        sec = next((x for x in r.sections if x.get("name") == "Bus Reset"), None)
        if sec is not None:
            return int(sec["start"])
        return int(r.bus_reset_sample if r.bus_reset_sample is not None
                   else r.audio_start_sample or 0)

    def _replay_start(self, sample: Optional[int]) -> int:
        """The sample the config replay starts from for state as-of `sample` (None = the
        end of the capture): the Bus Reset of the last later Cold Start the decode restarted
        at, at or before it, else 0. Keyed on the Bus Reset, not on the segment the restart
        opens: the bus is reset from there, while the decode has nothing to decode until
        the restart (the Link is inactive), so from the reset on the registers read their
        reset values. The resets are fixed per decode (`_configure_phy`)."""
        resets = getattr(self, "_replay_resets", [])
        i = len(resets) if sample is None else bisect.bisect_right(resets, int(sample))
        return resets[i - 1] if i else 0

    def _config_commands_since_reset(self) -> List[dict]:
        """_config_commands() from the last Cold Start: the configuration the capture ends
        in, which nothing before a bus reset contributes to."""
        start = self._replay_start(None)
        if not start:
            return self._config_commands()
        return [c for c in self._config_commands() if int(c.get("start_sample", 0)) >= start]

    @property
    def audio_start_sample(self) -> int:
        """Sample at which audio mode begins (after PhyStart). 0 when the capture
        has no observable bring-up, so callers can gate without special-casing."""
        return self.link_control.audio_start_sample or 0

    @property
    def is_dlv(self) -> bool:
        """True when this is a DLV (PHY3) capture — differential, recovered-clock, which
        the Raw Capture view renders as one signal + a recovered bit clock: the caller
        forced it (`dlv=True`), a bring-up names the capture's family (`_family`,
        analysis.dlv_detect) DLV, or the pair test measured it DLV and the column pick ran
        (`_autodetect_partial_dlv` forces it)."""
        family = self._family()
        return self._dlv_forced or (family.kind, family.basis) == ("DLV", "named")

    def _family(self) -> Family:
        """The capture's PHY family (`capture_family`) over the bring-ups as validated, found
        once per capture and first bring-up."""
        key = (self.capture, self.link_control)
        cached = self.__dict__.get("_family_of")
        if cached is None or cached[0][0] is not key[0] or cached[0][1] is not key[1]:
            cached = self._family_of = (key, capture_family(
                self.capture, [self.link_control] + self._later_bringups()))
        return cached[1]

    # ---- the DLV recovered clock (dlv_clock.DlvClockAnalysis, one per decode) ----
    PLL_UNLOCK_MISSING_THRESHOLD = dlv_clock.PLL_UNLOCK_MISSING_THRESHOLD

    @property
    def _rsp_analysis_cache(self):
        """The decode's cached (rsp, missing, ui), or None before it is computed."""
        clock = self.__dict__.get("_dlv_clock")
        return clock.rsp_cache if clock is not None else None

    @_rsp_analysis_cache.setter
    def _rsp_analysis_cache(self, value) -> None:
        self._dlv_clock.rsp_cache = value

    @property
    def _rec_syncs_cache(self):
        """The decode's cached Row Sync Points, or None before they are computed."""
        clock = self.__dict__.get("_dlv_clock")
        return clock.row_syncs_cache if clock is not None else None

    @_rec_syncs_cache.setter
    def _rec_syncs_cache(self, value) -> None:
        self._dlv_clock.row_syncs_cache = value

    def _new_clocks(self, settings) -> None:
        """Drop the previous decode's clocks and the UI statistics read from them: the row
        clock is rebuilt on its next read, and each DLV analysis query is given that clock
        (`row_clock`), so the analysis holds no reference to this or any other session."""
        self._row_clock_memo: Optional[Tuple[Any, list, RowClock]] = None
        self._ui_stats: Optional[Tuple[Any, List[dict]]] = None
        self._dlv_clock = dlv_clock.DlvClockAnalysis(self.capture, settings, self._source)

    @property
    def row_clock(self) -> RowClock:
        """The decode's row clock (row_clock.py): every sample, UI, row and segment
        conversion goes through it. Built once per decode and segment list, from the DLV
        source's row log or the capture's clock edges."""
        memo = self.__dict__.get("_row_clock_memo")
        if memo is None or memo[0] is not self.decoder or memo[1] is not self.segments:
            log = self._source.row_log() if self.is_dlv else None
            memo = (self.decoder, self.segments,
                    RowClock.of(self.segments, self.column_count, self.capture, log))
            self._row_clock_memo = memo
        return memo[2]

    def recovered_clock(self):
        """For a DLV capture, the recovered clock: (row_sync_samples ndarray, ui_samples
        float); None for FBCSE. See DlvClockAnalysis.recovered_clock."""
        return self._dlv_clock.recovered_clock(self.row_clock)

    def _rsp_analysis(self):
        """(rsp, missing, ui) for a DLV capture, cached. See DlvClockAnalysis.rsp_analysis."""
        return self._dlv_clock.rsp_analysis(self.row_clock)

    def missing_rsp_samples(self, lo_sample: int, hi_sample: int,
                            max_marks: int = 4000) -> np.ndarray:
        """DLV Row Sync Points in [lo, hi) whose opening 0→1 (S0→S1) edge is MISSING on
        the wire, at the expected edge position. Empty for FBCSE / when too dense to draw."""
        return self._dlv_clock.missing_rsp_samples(self.row_clock, lo_sample, hi_sample, max_marks)

    @property
    def pll_missing_rsp_count(self) -> int:
        """Total DLV Row Sync Points whose opening 0→1 edge is missing (0 for FBCSE)."""
        return self._dlv_clock.missing_rsp_count(self.row_clock)

    @property
    def pll_unlocked(self) -> bool:
        """True when a DLV capture has more than PLL_UNLOCK_MISSING_THRESHOLD missing
        Row-Sync edges — the recovered clock did not stay locked to the row cadence."""
        return self._dlv_clock.pll_unlocked(self.row_clock)

    @property
    def has_bringup(self) -> bool:
        """True when the capture contains an observable Cold/Warm Start sequence."""
        return self.link_control.sequence != "none"

    @property
    def row_origin(self) -> int:
        """Internal bus row of the capture's FIRST complete row (segment 0's anchor).
        A capture that starts mid-row anchors at row_base > 0 (the leading partial row
        bumps the decoder's counter); subtract this to display 0-based row numbers so
        the first row reads as 0 across the UI (bus grid, command table)."""
        return self.row_clock.segments[0].row_base

    def display_row(self, bus_row) -> int:
        """0-based display row for an internal bus row (see zero_based_row)."""
        return zero_based_row(bus_row, self.row_origin)

    def audio_streams(self):
        """Distinct (device, dp) pairs present in the decoded audio."""
        # The decoder already tracks a sample rate per (device, dp), i.e. it knows
        # the distinct audio streams. Use that — it's a handful of keys — instead of
        # a unique() over the tens of millions of audio rows.
        keys = self.decoder.audio_sample_rates()
        if keys:
            return sorted((int(d), int(p)) for d, p in keys)
        # No stream has a rate: collapse the (device, dp) columns to a single int64 key so
        # unique() stays a fast 1-D C sort.
        dev, dp = self._audio_cols["device"], self._audio_cols["dp"]
        if dev.size == 0:
            return []
        key = (dev.astype(np.int64) << 32) | (dp.astype(np.int64) & 0xFFFFFFFF)
        return [(int(k >> 32), int(k & 0xFFFFFFFF)) for k in np.unique(key)]

    def set_scrambler_overrides(self, overrides) -> None:
        """Re-decode in place with a new per-(device, dp) scrambler override map
        ({(device, dp): bool}); absent entries keep the snooped/CSV value."""
        new = self._checked_scrambler_overrides(overrides)
        if new == self.scrambler_overrides:
            return                               # unchanged -> skip the full re-decode
        with self._undone_on_failure():
            self.scrambler_overrides = new
            self._redecode()

    def _checked_scrambler_overrides(self, overrides) -> Dict[Tuple[int, int], bool]:
        """`overrides` as the decode takes them (`checked_scrambler_overrides`)."""
        return checked_scrambler_overrides(overrides, self.source_label())

    def _checked_hub_depths(self, depths) -> Dict[int, int]:
        """`depths` ({device: depth}) with each depth held to 0..MAX_HUB_DEPTH, so the
        session, the decode and the saved workspace carry one value. A depth outside the
        range is clamped and reported, naming the device and the value. An entry whose
        device is not an integer 0..11, or whose depth is not an integer, is left out and
        reported."""
        out: Dict[int, int] = {}
        bad: List[str] = []
        for dev, depth in dict(depths or {}).items():
            try:
                key, depth = _whole_entry(dev), _whole_entry(depth)
            except _BAD_ENTRY:
                bad.append(repr(dev))
                continue
            if not 0 <= key < _DEVICES:
                bad.append(repr(dev))
                continue
            dev = key
            if not 0 <= depth <= MAX_HUB_DEPTH:
                from . import import_notes
                held = max(0, min(depth, MAX_HUB_DEPTH))
                import_notes.warn(self.source_label(),
                                  f"device {dev} hub depth {depth} is outside "
                                  f"0..{MAX_HUB_DEPTH}; using {held}")
                depth = held
            out[dev] = depth
        if bad:
            self._warn_dropped_entries({"hub_depths": bad})
        return out

    def set_hub_depths(self, depths) -> None:
        """Re-decode in place with new per-device hub depths ({device: 0..MAX_HUB_DEPTH}). A
        deeper device's response is read 2*depth frame rows later; a depth outside the range
        is clamped and reported."""
        new = self._checked_hub_depths(depths)
        if new == self.hub_depths:
            return                               # unchanged -> skip the full re-decode
        with self._undone_on_failure():
            self.hub_depths = new
            self._redecode()

    def _autodetect_partial_dlv(self, settings) -> None:
        """Decide the capture's family (`capture_family`) and, for a DLV capture, its
        orientation and column seed, once per capture, before the decode. DP's channel is
        the start pulses' when the capture holds one, else the column pick's; the capture is
        exchanged once when DP is on its data channel (`dlv_clock.oriented`). A family the
        pair test measured is seeded with the pick's count (`dlv_clock.detect_partial_dlv`);
        a named one with its bring-up's Safe-Lock count. A caller's forced column count wins
        over the pick, which then seeds nothing. No-op when DLV was forced by the
        caller, and a no-op decision when the first bring-up names PHY3 on the clock channel."""
        if self._dlv_forced:
            return
        bringups = [self.link_control] + self._later_bringups()
        family = self._family()
        if family.kind != "DLV":
            return
        swapped = next((r.lc_on_data_line for r in bringups if r.sequence != "none"), None)
        named_first = family.basis == "named" and self.link_control.phy_name == "PHY3"
        if named_first and not swapped:
            return
        pick = None
        if family.basis == "measured":
            found = dlv_clock.detect_partial_dlv(self.capture, self.source_label,
                                                 *family.stretch, inverted=swapped)
            if found is None:
                return
            capture, pick = found
        else:
            capture = dlv_clock.oriented(self.capture, bool(swapped), self.source_label)
        if capture is not self.capture:
            self.capture = capture
            self._later_link_controls = None       # found on the channels before the exchange
            lc = self._link_control
            if lc is not None and lc.sequence != "none":
                self._link_control = dataclasses.replace(lc, lc_on_data_line=False)
        if named_first:
            return
        self._dlv_forced = True
        if pick is not None and not self._caller_forced_columns:
            self._forced_column_count = pick.columns
            settings.forced_column_count = pick.columns
            # The detection is not a decode input: a reopen detects again from the capture.
            self.dlv_detected = pick
            self._dlv_join = family.stretch[0]

    def _dlv_columns(self) -> int:
        """The column count a DLV decode seeds its recovered clock with, and so derives the
        row phase at: the caller's forced count, else the first section's pin (Force Column
        Count), else a partial capture's blind detection (`dlv_detected`), else the cold
        start's Safe-Lock count, else 4. A pin on the first section therefore decodes it as
        the constructor's `forced_column_count` of the same count does."""
        pick = self.dlv_detected
        return int(self._caller_forced_columns or self.forced_column_sections.get(0)
                   or (pick.columns if pick is not None else 0)
                   or self.link_control.safe_lock_columns or 4)

    def _make_dlv_source(self):
        """A fresh DlvSampleSource for this capture from its audio start (0 for a partial
        capture), seeded with `_dlv_columns` (dlv_clock.make_dlv_source). Shared by the main
        decode and the CDS symbol re-decode so their framing and UI indexing match."""
        return dlv_clock.make_dlv_source(
            self.capture, int(self.link_control.audio_start_sample or 0), self._dlv_columns())

    def _symbol_source(self, seg: Segment):
        """(source, dlv, cds_column) for the CDS symbol re-decode of segment `seg`. DLV needs
        the recovered-clock source + plain-NRZ CDS at the segment's CDS column, and reuses the
        ALREADY-RUN main decode source (self._source): only after its run does it hold the
        row log its Seek needs. The rule for a source handed out this way: a window read
        needs a source whose run finished, one window read runs at a time, and the record it
        reads was frozen at the end of the run. FBCSE seeks a fresh, stateless source."""
        if self.is_dlv:
            return self._source, True, self._seg_cds(seg)
        return self.capture.sample_source(), False, 0

    def _seg_cds(self, seg: Segment) -> int:
        """The CDS column of a decode segment: 0 for FBCSE; for DLV the CDS_HorizontalStart
        in effect there (its reset value, 2, until a commit moves it), and the session's when
        the decode has no segment."""
        return seg.cds if self.segments else int(self._cds_horizontal_start)

    def cds_column_at(self, sample: Optional[int] = None) -> int:
        """The CDS column of the region under `sample` (the first region without one)."""
        clock = self.row_clock
        return self._seg_cds(clock.segments[0] if sample is None else clock.segment_of(sample))

    def _source_for_phy(self) -> object:
        """The decoder's sample source for this capture's PHY (`_configure_phy`)."""
        return self._make_dlv_source() if self.is_dlv else self.capture.sample_source()

    def _configure_phy(self, settings) -> "_BringupInputs":
        """Set every field of `settings` the bring-ups and the PHY decide: the restart and
        resume points, the column seed, the DLV fields and the start kind; returns what a
        decode of `settings` from `_source_for_phy` runs with (`_decode_inputs`).

        PHY3 (DLV) has no forwarded clock: a DlvSampleSource recovers the bit clock over
        the DP wire STARTING at audio_start (so the virtual PLL locks to the DLV Row-Sync
        edges, not the single-ended cold-start LC pulses), and the decoder skips NRZS and
        reads the CDS at CDS_HorizontalStart: Column 2, its PHY3 reset value, until a
        commit moves it. FBCSE (PHY1/2) keeps the forwarded-clock source. Shared by the initial decode AND every in-place re-decode
        (_redecode), so a DLV session never silently reverts to FBCSE framing when a
        scrambler / hub-depth / register what-if / config-CSV change re-runs the decode."""
        self._cds_horizontal_start = 0             # DLV CDS column (0 = FBCSE, CDS at Col 0)
        settings.starts_at_cold_start = self._starts_at_cold_start()
        settings.restart_points = self._restart_points()
        settings.resume_points = [] if self.is_dlv else clock_resumes(self.capture,
                                                                      self.link_controls)
        self._replay_resets: List[int] = sorted(
            self._bus_reset_start(r) for r in self.link_controls[1:]
            if r.sequence == "cold" and r.audio_start_sample is not None)
        if self.is_dlv:
            cols = self._dlv_columns()
            self._cds_horizontal_start = dlv_clock.configure_dlv(settings, cols)
            self._forced_column_count = cols
            return self._decode_inputs(settings)
        # FBCSE (PHY1/PHY2): the decode is seeded with the caller's count, else the Safe-Lock
        # count the cold-start bring-up selected, else none: a config CSV's NumColumns then
        # frames a capture that starts mid-stream (Decoder::run). The snoop's NumColumns
        # commits drive the count from there. Each is applied afresh, so no earlier seed
        # survives a re-decode.
        seed = self._caller_forced_columns or int(self.link_control.safe_lock_columns or 0)
        self._forced_column_count = seed
        settings.forced_column_count = seed
        return self._decode_inputs(settings)

    def _restart_points(self) -> List[tuple]:
        """The decoder's restart_points: one (restart, Safe-Lock columns, cold, inactive
        from) per later bring-up in `link_controls`, whether or not the capture had a first
        one. `restart` is the first clock edge after the bring-up's PhyStart, where audio
        mode actually begins (Man_tPhyStart is 64–96 µs, so the nominal audio start can be
        16 µs out either way); `inactive from` is the first sample after the clock stopped.
        On DLV the clock is the DP wire, whose first edge after PhyStart is the first Row
        Sync, where the recovered clock locks again."""
        return [(self._restart_sample(r), int(r.safe_lock_columns or 0), r.sequence == "cold",
                 int(r.clock_stop_sample) + 1 if r.clock_stop_sample is not None else 0)
                for r in self.link_controls[1:] if r.audio_start_sample is not None]

    def _restart_sample(self, r: LinkControlResult) -> int:
        """The first clock edge after `r`'s PhyStart (its nominal audio start when there is
        none): the UI the decoder restarts at."""
        if r.phystart_sample is not None:
            ce = self.capture.edges("clock")
            i = int(_searchsorted(ce, int(r.phystart_sample), side="right"))
            if i < len(ce):
                return int(ce[i])
        return int(r.audio_start_sample or 0)

    # The inputs a re-decode reads that a setter writes first: mappings restored in place,
    # and values restored by assignment.
    _DECODE_INPUT_MAPS = ("forced_column_sections", "scrambler_overrides", "hub_depths",
                          "register_overrides", "csv_sections", "_csv_region",
                          "_csv_section_cfg")
    _DECODE_INPUT_VALUES = ("_csv", "_csv_seed_key", "_ssp", "_csv_unreported")

    @contextlib.contextmanager
    def _undone_on_failure(self, whole: bool = False):
        """Around a setter that writes decode inputs and then calls `_redecode`: when that
        decode fails, is stopped by the memory watchdog or is cancelled, or the binding
        refuses an input, every input (and the source descriptor that persists them)
        returns to what the kept decode was made with, so the Session reports and saves
        only what it decoded and the same call can be retried. `_redecode` keeps the
        previous decode in place itself. With `whole`, a scope holding more than one decode
        also puts back every attribute a decode inside it set, so the decode kept is the one
        from before the scope."""
        maps = {a: dict(getattr(self, a)) for a in self._DECODE_INPUT_MAPS}
        values = {a: getattr(self, a) for a in self._DECODE_INPUT_VALUES if hasattr(self, a)}
        source = copy.deepcopy(self.source)
        attrs = dict(self.__dict__) if whole else None
        try:
            yield
        except BaseException:
            if attrs is not None:
                self.__dict__.clear()
                self.__dict__.update(attrs)
            for a, saved in maps.items():
                cur = getattr(self, a)
                cur.clear()
                cur.update(saved)
            for a, v in values.items():
                setattr(self, a, v)
            self.source.clear()
            self.source.update(source)
            raise

    def _redecode(self) -> None:
        """Rebuild the decoder from the current settings + overrides and re-run; under
        AUTO_SSP, decode once more when the decode's SSPA anchor differs from the one it
        used (`_ssp_anchor_moved`). The guessed-framing warning is given once, for the
        decode kept (`_framing_warning_after`)."""
        with self._framing_warning_after():
            self._redecode_kept()

    def _decoder_settings(self):
        """The DecoderSettings of the Session's current decode inputs."""
        settings = swi3score.DecoderSettings()
        settings.forced_column_count = self._forced_column_count
        settings.decode_audio = self._decode_audio
        settings.config_text = self._config_text
        settings.ssp_row = self._ssp_decode_row()
        settings.scrambler_overrides = [(int(d), int(p), 1 if on else 0)
                                        for (d, p), on in self.scrambler_overrides.items()]
        settings.hub_depth_overrides = [(d, v) for d, v in self.hub_depths.items() if v]
        settings.register_overrides = self._decode_register_overrides()
        settings.forced_column_sections = self._decode_forced_sections()
        settings.imported_config_sections = sorted(self._csv_section_cfg)
        return settings

    def _refresh_csvs(self) -> None:
        """Read every imposed config CSV again (`ConfigCsvSource.current`): the sources a
        decode reads now, and their changes added to `_csv_unreported`."""
        changes = []
        if self._csv is not None:
            self._csv, change = self._csv.current()
            changes.append(change)
        regions = dict(self._csv_region)
        for sect, src in self._csv_region.items():
            if isinstance(src, ConfigCsvSource):
                regions[sect], change = src.current()
                changes.append(change)
        if any(regions[k] is not self._csv_region[k] for k in regions):
            self._csv_region = regions
            self._csv_section_cfg = self._region_configs()
        self._csv_unreported += tuple(c for c in changes if c is not None)

    def _warn_csv_changes(self) -> None:
        """Give the notes of each change in `_csv_unreported` (import_notes, under the file's
        name); called for a decode that is kept."""
        from . import import_notes
        for change in self._csv_unreported:
            for note in change.notes:
                import_notes.warn(import_notes.source_name(change.path), note)
        self._csv_unreported = ()

    def _redecode_kept(self) -> None:
        """_redecode's decodes, kept together or not at all."""
        # Rebuild the PHY-correct source (DLV needs the recovered-clock source + settings;
        # without this a DLV session silently reverts to FBCSE framing on re-decode).
        # A source, decoder or decode that fails, a decode the watchdog stops, or a failure
        # in any step that installs its results (commands, audio, segments, registers),
        # leaves the previous decode in place: every attribute this method sets is put back
        # together, so the decoder and the source it reads by reference, its commands, audio
        # and register files stay one decode.
        attrs = dict(self.__dict__)
        try:
            self._refresh_csvs()
            self._install_decode(self._decoder_settings())
            if self._ssp_anchor_moved():
                self._install_decode(self._decoder_settings())
        except BaseException:
            self.__dict__.clear()
            self.__dict__.update(attrs)
            raise

    def _build_decoder(self, settings) -> None:
        """The decoder of `settings` over the current source, and the SSP row it uses."""
        self.decoder = swi3score.Decoder(self._source, settings)
        self._ssp_used = settings.ssp_row

    def _install_decode(self, settings) -> None:
        """Build the source and decoder for `settings`, run it, and set every attribute the
        Session derives from it (_redecode's body)."""
        self._decoded_bringup = self._configure_phy(settings)
        self._source = self._source_for_phy()
        self._build_decoder(settings)
        _announce(self.decoder)                  # to an `announcing_decoders` caller
        run_watched(self.decoder)
        self._new_clocks(settings)
        if not self._framing_warning_deferred:
            self._warn_guesses()
        self.commands = self.decoder.commands()
        self._rel_cmds: Optional[list] = None    # invalidate config-command cache
        self._eff_sorted: Optional[tuple] = None  # invalidate effective-sample sort cache
        self._reg_replay_cache: Optional[tuple] = None   # invalidate register-replay sort cache
        self._reg_checkpoints = None             # and the register checkpoint log over it
        self._tx_persist_cache: Dict[tuple, tuple] = {}   # invalidate tx_persist_columns memo (segments may move)
        self._commit_rsp_cache = None            # invalidate confirmed-commit RSP sample cache
        self._refresh_audio()
        self.column_count = self.decoder.column_count
        self.row_rate_khz = self.decoder.row_rate_khz
        self.ui_rate_hz = self.decoder.measured_ui_rate_hz
        self.segments = self.decoder.segments()
        self._reload_csv_seed()                  # config CSV may have changed (apply_config_csv)
        self.register_files = self._build_register_files(self._config_commands_since_reset(), None)

    @property
    def config_csv(self) -> str:
        """The path of the global config CSV applied, as the user named it, or ''."""
        return self._csv.path if self._csv is not None else ""

    @property
    def _config_text(self) -> Optional[str]:
        """The text the decode reads of the global config CSV, or None."""
        return self._csv.text if self._csv is not None else None

    def apply_config_csv(self, path: Optional[str]) -> None:
        """Impose a Visualizer config CSV on the ALREADY-OPEN capture (no reopen) and
        re-decode with it, seeding the bus grid and register map from it (Provenance.CSV);
        `path` None/"" removes it. The original path is kept in the source descriptor so it
        survives a workspace reopen. A CSV that does not read, or a decode that fails or is
        stopped, leaves the Session, its decode and its source descriptor as they were. See
        ConfigCsvImporter.apply."""
        ConfigCsvImporter(self).apply(path)

    def config_csv_column_count(self) -> int:
        """The column count the decode frames the global config CSV in, or 0 when there is
        none or it states none it can read (ConfigCsvImporter.column_count)."""
        text = self._config_text
        return ConfigCsvImporter.column_count(text) if text else 0

    _csv_writes_replay = staticmethod(ConfigCsvImporter.writes_replay)

    def _reload_csv_seed(self) -> None:
        """(Re)build the CSV-import baseline (`_csv_replay`, `_csv_snap`) from the applied
        config CSV; called from __init__ and every re-decode. See
        ConfigCsvImporter.reload_seed."""
        ConfigCsvImporter(self).reload_seed()

    def sspa_ssp_row(self) -> Optional[int]:
        """Bus row of the first decoded SSPA's Stream Sync Point, or None if there is no
        SSPA to read one from. An SSPA whose Row_Delay the decode rejected
        (`row_delay_error`) announces nothing and is passed over.

        An SSPA announces an SSP without committing anything, and its SSP lands
        Row_Delay rows after the phase ends — the same arithmetic the decoder uses
        (Decoder's sspaReanchor path), derived here from the command's END row because
        `bus_row` is the phase START."""
        for c in self._first_link_session_commands():
            if (c.get("has_sync_point") and not c.get("is_commit")
                    and c.get("crc_valid") and not c.get("row_delay_error")
                    and c.get("end_sample") is not None):
                last = self.bus_row_for_sample(int(c["end_sample"]))
                return last + 1 + int(c.get("row_delay", 0))
        return None

    def _wire_supplies_an_ssp(self) -> bool:
        """Does the capture itself establish the data ports' SSP? True when a confirmed
        sync-point COMMIT that takes effect (`commit_takes_effect`) is on the wire — that
        both configures the ports and anchors their phase, so nothing needs deriving."""
        return any(commit_takes_effect(c)
                   and c.get("has_sync_point") and c.get("crc_valid")
                   for c in self._first_link_session_commands())

    def _first_link_session_commands(self) -> List[dict]:
        """The commands before the Link first goes inactive: those of the ports the capture
        starts with. A later bring-up restarts every port, so its commits and SSPAs phase
        the ports of that Link session only."""
        points = self._restart_points()
        if not points:
            return self.commands
        end = int(points[0][3] or points[0][0])
        return [c for c in self.commands if int(c["start_sample"]) < end]

    def _sspa_anchor(self) -> int:
        """The bus row AUTO_SSP anchors the data ports at in the current decode
        (`_sspa_anchor_read`), read once per decoder."""
        memo = self._ssp_anchor_of
        if memo is None or memo[0] is not self.decoder:
            memo = self._ssp_anchor_of = (self.decoder, self._sspa_anchor_read())
        return memo[1]

    def _sspa_anchor_read(self) -> int:
        """The bus row AUTO_SSP anchors the data ports at in the current decode: the first
        SSPA's Stream Sync Point (`sspa_ssp_row`) when a config CSV supplies the ports of
        the section the decode starts in and the wire commits no sync point of its own
        (`_wire_supplies_an_ssp`), else -1, the decode start.

        A capture that starts after its setup commit has no SSP on the wire, so ports of
        interval > 1 decode at an arbitrary phase; an SSPA announces a real one. Fed through
        the manual-SSP path it phases every port from the decode's first UI, SSPs recurring
        every pattern period (CPayloadEngine::AnchorBeforeSsp), so the rows before the
        SSPA decode at its phase too; a sample in flight at the first UI is not emitted, and
        a scrambled channel's samples before its descrambler settles are counted as
        settling."""
        if self._wire_supplies_an_ssp() or not self._csv_starts_the_decode():
            return -1
        row = self.sspa_ssp_row()
        return -1 if row is None else int(row)

    def _ssp_anchor_moved(self) -> bool:
        """Whether the SSP row in effect (`_ssp_decode_row`) differs from the row the current
        decode used: under AUTO_SSP, its anchor moved. Each decode is followed by this step
        and one more decode when it holds, so the anchor a session decodes at is the one a
        reopen derives."""
        return self._ssp is AUTO_SSP and self._ssp_decode_row() != self._ssp_used

    def _ssp_decode_row(self) -> int:
        """The SSP row in effect, which the next decode uses: the manual row, or under
        AUTO_SSP the current decode's anchor (`_sspa_anchor`; -1, the decode start, when
        there is none or before the first decode)."""
        if isinstance(self._ssp, ManualSsp):
            return self._ssp.row
        return -1 if self._ssp_used is None else self._sspa_anchor()

    @property
    def ssp_locked_from_sspa(self) -> bool:
        """True when the SSP anchor in effect was derived from an SSPA (AUTO_SSP) rather than
        set by hand, for the UI to say so instead of implying the user chose it."""
        return self._ssp is AUTO_SSP and self._ssp_decode_row() >= 0

    def set_ssp_row(self, row: int) -> None:
        """Set the Stream Sync Point choice and re-decode: `row` 0..2**63-1 anchors every
        data port at that bus row (row_in_interval == 0 there); -1 returns to Auto, the
        SSPA's anchor where the capture has one, else the decode start (`AUTO_SSP`). Any
        other value raises ValueError naming the range, and nothing changes. A capture that
        starts after its setup commit has no SSP on the wire, so ports of interval > 1
        decode at an arbitrary phase; stepping the row by 1 cycles the phases. A manual row
        is persisted in the source and survives a workspace reopen."""
        choice = ssp_choice(row)
        if choice == self._ssp:
            return                               # unchanged -> skip the full re-decode
        # A manual SSP only re-phases anything when a config CSV supplied the ports of the
        # section the decode starts in (see ssp_effective); without one the choice is
        # stored for persistence and the decode it would repeat is skipped.
        if not self._csv_starts_the_decode():
            self._ssp = choice
            self._store_ssp()
            return
        with self._undone_on_failure():
            self._ssp = choice
            self._store_ssp()
            self._redecode()

    def _store_ssp(self) -> None:
        """Mirror the SSP choice into the source descriptor: a manual row as `ssp_row`, Auto
        as no entry."""
        if isinstance(self._ssp, ManualSsp):
            self.source["ssp_row"] = self._ssp.row
        else:
            self.source.pop("ssp_row", None)

    @property
    def ssp_row(self) -> int:
        """The SSP bus row in effect: the manual row, the SSPA's derived anchor, or -1
        (Auto at the decode start)."""
        return self._ssp_decode_row()

    @property
    def ssp_effective(self) -> bool:
        """True when a manual SSP would actually re-phase the audio. The decoder only
        arms the manual SSP when the payload engine is enabled at decode start — i.e. a
        config CSV supplied the ports of the first section AND audio decoded. On a
        snoop/no-audio capture the manual SSP is a no-op, so callers can message honestly."""
        return self.ssp_row >= 0 and self._csv_starts_the_decode() and self.audio_count > 0

    def _section_source(self, section: Optional[int]) -> str:
        """The configuration source the decode resolved for config section `section`: "wire",
        "whole" or "region" (Decoder.segments()' config_source). With no such section, the
        last one's; "wire" when the decode has none."""
        segs = self.segments or []
        if not segs:
            return "wire"
        if section is None or not 0 <= int(section) < len(segs):
            section = len(segs) - 1
        return str(segs[int(section)]["config_source"])

    def _csv_starts_the_decode(self) -> bool:
        """Whether a config CSV supplies the ports of the section the decode starts in."""
        return bool(self.segments) and self._section_source(0) != "wire"

    # ---- factories ----
    # The demo's audio samples per channel: at least 1, at most one second of 48 kHz audio,
    # the size the demo menu builds. It equals swi3score.max_demo_samples, the longest
    # stream the native generators build.
    DEMO_SAMPLES_MAX = 48_000

    @classmethod
    def from_demo(cls, audio_samples_per_channel: int = 32, *,
                  cold_start: bool = False, phy: int = 2, variant: str = "",
                  delay_samples: int = 0, **kw) -> "Session":
        """Synthetic demo session. `phy` = 1 or 2 (FBCSE) or 3 (DLV); with cold_start the
        matching §5.1.2 bring-up selects that PHY on the wire (and, for PHY3, is what
        makes the session pick the recovered-clock DLV decode path). PHY1 is the slow
        4-column variant and synthesizes three ports where 2 and 3 synthesize four.
        `variant` ="flow_control" selects the four-mode flow-control demo (PHY2 framing).
        `delay_samples` starts the bus that much later in the capture (the two-Link demo's
        second Link); it is recorded in `source` only when set, so a plain demo's source
        is unchanged. `audio_samples_per_channel` outside 1..DEMO_SAMPLES_MAX raises
        ValueError."""
        if not 1 <= int(audio_samples_per_channel) <= cls.DEMO_SAMPLES_MAX:
            raise ValueError(f"audio_samples_per_channel {audio_samples_per_channel} is "
                             f"outside 1..{cls.DEMO_SAMPLES_MAX:,}")
        cap = transitions.demo_capture(audio_samples_per_channel, cold_start=cold_start,
                                       phy=phy, variant=variant)
        source = {"type": "demo",
                  "audio_samples_per_channel": int(audio_samples_per_channel),
                  "cold_start": bool(cold_start), "phy": int(phy), "variant": str(variant)}
        if delay_samples:
            cap = transitions.delay_capture(cap, delay_samples)
            source["delay_samples"] = int(delay_samples)
        return cls(cap, source=source, **kw)

    @staticmethod
    def window_samples(window_s, rate_hz: float):
        """(start_sample, end_sample) for `window_s` = (t0, t1) seconds at `rate_hz`: the
        nearest samples, the end inclusive (end_sample is one past the sample at t1, as
        Capture.subcapture's range is half-open). A product past the float range is taken
        exactly, so a finite time however large gives its sample number, which the window
        rule then clamps (saleae_sal._normalise_window). A `window_s` that is not a pair of
        numbers, a time or rate that is not finite, or an end before the start, raises
        ValueError."""
        try:
            t0, t1 = float(window_s[0]), float(window_s[1])
            rate = float(rate_hz)
        except (TypeError, ValueError, IndexError, KeyError):
            raise ValueError(f"window_s: {window_s!r} is not a pair of numbers") from None
        if not (math.isfinite(t0) and math.isfinite(t1)):
            raise ValueError(f"window_s: ({t0}, {t1}) is not a pair of finite times")
        if not math.isfinite(rate):
            raise ValueError(f"window_s: the sample rate {rate} Hz is not finite")
        if t1 < t0:
            raise ValueError(f"window_s: the end ({t1} s) is before the start ({t0} s)")
        def sample(t: float) -> int:
            x = t * rate
            return round(x) if math.isfinite(x) else round(Fraction(t) * Fraction(rate))
        return sample(t0), sample(t1) + 1

    @classmethod
    def _cut(cls, cap, src: dict, window, window_s=None):
        """Keep only `window` = (start_sample, end_sample) of a capture read whole, rebased
        to 0, and record it in `src` so a workspace reopens the same slice. The formats
        without a windowed reader (all but .sal) come through here: the file is read, then
        cut, so a window saves decode time and memory after the read, not the read.
        `window_s` gives it in seconds instead, converted at the rate the capture was
        LOADED at (a complementary CSV pair loads at its true DLV rate, not the rate its
        edge spacing suggests, so only the loaded capture knows).

        The window is read by .sal's own rule, saleae_sal._normalise_window: a pair of
        finite numbers, a bound that is not a whole number of samples rounded to the nearest
        (noted), a start before the capture read from 0 and an end past any sample count to
        the capture's end (each noted), and an end not past the start a ValueError. `src`
        records the window as read. A window that holds no transition on either channel is
        noted. The notes and errors name the Link (`label_of`)."""
        if window is None and window_s is not None:
            window = cls.window_samples(window_s, cap.sample_rate_hz)
        if window is None:
            return cap
        from . import import_notes
        from .ingest import saleae_sal
        label = cls.label_of(src)
        s0, s1 = saleae_sal._normalise_window(label, window, max(1, int(cap.sample_rate_hz)))
        src["window"] = [int(s0), int(s1)]
        cut = cap.subcapture(s0, s1)
        if cut.edges("clock").size == 0 and cut.edges("data").size == 0:
            rate = max(1, int(cap.sample_rate_hz))
            import_notes.warn(label, f"the window from {s0 / rate:.9g} s to {s1 / rate:.9g} s "
                                     f"holds no transition on either channel")
        return cut

    @staticmethod
    def _stamp_rate(src: dict, cap, how: str) -> dict:
        """`src` with `cap`'s rate and `how`, the `timebase.How` its caller states for it
        (`sample_rate_how`), recorded as given. Each factory states "typed" when its caller gave
        the rate and it was used, else the reading's how (`Capture.rate_how`), else how its
        reader decides a rate. A reopen passes the saved rate back as `_SAVED_RATE` gives for
        the kind (`from_source`)."""
        src["sample_rate_hz"] = int(cap.sample_rate_hz)
        src["sample_rate_how"] = how
        return src

    @classmethod
    def from_saleae_binary(cls, clock_path: str, data_path: str,
                           sample_rate_hz: Optional[int] = None, window=None, window_s=None,
                           **kw) -> "Session":
        """Open a .bin pair at `sample_rate_hz` typed, or with None at the rate its times
        give (`saleae_binary.load_capture`). The source keeps the rate with how it was
        decided; a reopen passes it back to the factory only when it was typed, and otherwise
        reads the times again, with their notes."""
        cap = saleae_binary.load_capture(clock_path, data_path, sample_rate_hz or None)
        src = cls._stamp_rate({"type": "saleae_binary", "clock": clock_path,
                               "data": data_path}, cap, cap.rate_how or "inferred")
        return cls(cls._cut(cap, src, window, window_s), source=src, **kw)

    @classmethod
    def from_sal(cls, path: str, clock_channel: int, data_channel: int,
                 sample_rate_hz: int = 0, auto_clock: bool = False,
                 window=None, max_bytes=None, window_s=None, **kw) -> "Session":
        """Open a .sal. `window` is an optional (start_sample, end_sample) range (or
        `window_s`, in seconds) —
        only that span is decoded (cheaply, by seeking the v3 block chain) and the
        resulting Session is rebased so the window starts at sample 0. `max_bytes`
        caps the predicted memory (0 disables the pre-flight guard, which otherwise
        raises saleae_sal.SalTooLargeError rather than let a huge capture exhaust
        RAM). The window is recorded in `source` so a workspace reopens the same
        slice."""
        from . import import_notes
        from .ingest import saleae_sal
        if window is not None or window_s is not None:
            rate = sample_rate_hz or saleae_sal.read_info(path).sample_rate_hz
            if window is None:
                window = cls.window_samples(window_s, rate)
            # Read once here, by the rule _cut shares, so the source records the window
            # the capture is cut to.
            window = saleae_sal._normalise_window(import_notes.source_name(path), window,
                                                  max(1, int(rate)))
        cap = saleae_sal.load_capture(path, clock_channel, data_channel,
                                      sample_rate_hz or None, auto_clock=auto_clock,
                                      window=window, max_bytes=max_bytes)
        src = cls._stamp_rate({"type": "sal", "path": path,
                               "clock_channel": int(clock_channel),
                               "data_channel": int(data_channel),
                               "auto_clock": bool(auto_clock)}, cap,
                              "typed" if sample_rate_hz else cap.rate_how or "declared")
        if window is not None:
            src["window"] = [int(window[0]), int(window[1])]
        return cls(cap, source=src, **kw)

    @classmethod
    def from_digital_csv(cls, path: str, clock_col: int, data_col: int,
                         sample_rate_hz: int = 0, window=None,
                         window_s=None, **kw) -> "Session":
        """Build a Session from a digital-CSV export, at `sample_rate_hz` typed, or with 0 at
        the rate its times give (`digital_csv.load_capture`). A complementary pair is a DLV
        (PHY3) capture, which the constructor detects with its column count and polarity
        (`_autodetect_partial_dlv`, `analysis.dlv_detect`)."""
        from .ingest import digital_csv
        cap = digital_csv.load_capture(path, clock_col, data_col, sample_rate_hz or None)
        src = cls._stamp_rate({"type": "digital_csv", "path": path,
                               "clock_col": int(clock_col), "data_col": int(data_col)},
                              cap, cap.rate_how or "inferred")
        return cls(cls._cut(cap, src, window, window_s), source=src, **kw)

    @classmethod
    def from_vcd(cls, path: str, clock_ident: str, data_ident: str,
                 auto_clock: bool = False, window=None, window_s=None, **kw) -> "Session":
        from .ingest import vcd
        cap = vcd.load_capture(path, clock_ident, data_ident, auto_clock=auto_clock)
        src = cls._stamp_rate({"type": "vcd", "path": path, "clock_ident": str(clock_ident),
                               "data_ident": str(data_ident), "auto_clock": bool(auto_clock)},
                              cap, cap.rate_how or "inferred")
        return cls(cls._cut(cap, src, window, window_s), source=src, **kw)

    @classmethod
    def from_wfm(cls, clock_path: str, data_path: str, *,
                 clock_thresh=None, data_thresh=None, auto_clock: bool = True,
                 sample_rate_hz: int = 0, window=None, window_s=None, **kw) -> "Session":
        """Build a Session from a pair of Tektronix .wfm scope exports — one analog
        channel per file, both channels of the SAME capture (they share a time base,
        taken from the first file). `clock_thresh`/`data_thresh` are optional (hi, lo)
        Schmitt pairs, auto-detected per channel when omitted (see
        analog.auto_threshold). `auto_clock` (default) assigns the forwarded clock by
        transition count — the clock toggles every UI, so the busier channel is the clock, as
        `CaptureProbe.busiest_pair` and the `auto_clock` option of the .sal and VCD readers
        choose it — which makes the `clock_path`/
        `data_path` argument ORDER irrelevant. Pass `auto_clock=False` to honour the
        given order verbatim. One file given as both the clock and the data raises
        ValueError."""
        from .ingest import analog
        from .ingest import wfm as wfm_ingest
        from .ingest.timebase import require_distinct
        require_distinct(clock_path, os.path.realpath(clock_path), os.path.realpath(data_path),
                         "file")
        clk, dat = wfm_ingest.read_wfm_pair(clock_path, data_path)
        cap = analog.capture_from_analog(clk["time"], clk["volts"], dat["volts"],
                                         sample_rate_hz or None, clock_thresh, data_thresh,
                                         auto_clock=auto_clock,
                                         source=cls.label_of({"clock_path": clock_path,
                                                              "data_path": data_path}))
        src = cls._stamp_rate({"type": "wfm", "clock_path": clock_path,
                               "data_path": data_path, "auto_clock": auto_clock,
                               "clock_thresh": clock_thresh, "data_thresh": data_thresh},
                              cap, cap.rate_how or "typed")
        return cls(cls._cut(cap, src, window, window_s), source=src, **kw)

    @classmethod
    def from_analog_csv(cls, path: str, *, clock="CH1", data="CH2",
                        clock_thresh=None, data_thresh=None, auto_clock: bool = False,
                        window=None, window_s=None, **kw) -> "Session":
        """Build a Session from a Tektronix scope analog CSV export (one file, all
        channels). `clock`/`data` select the forwarded-clock and data channels, by
        header name (e.g. "CH1") or by integer index into the file's channel order
        (excluding TIME). `auto_clock` assigns the forwarded clock between the two
        SELECTED channels by transition count (the busier line) — the UI turns it on
        for a plain two-channel file and off when the user has explicitly picked which
        of several channels is clock vs data. `clock_thresh`/`data_thresh` are optional
        (hi, lo) Schmitt pairs; auto-detected when omitted. A clock and data selection that
        name one channel (by name or index) raises ValueError."""
        from . import import_notes
        from .ingest import analog, analog_csv
        from .ingest.timebase import require_distinct
        parsed = analog_csv.read_analog_csv(path)
        channels = parsed["channels"]
        names = list(channels.keys())

        def _select(sel):
            """A channel by header name (text selects by name only), or by a whole-number
            index into the file's channels (`untrusted.whole`); any other selection raises
            ValueError naming the file and its channels."""
            if isinstance(sel, str):
                if sel in channels:
                    return sel
                idx = None
            else:
                idx = untrusted.whole(sel, 0, len(names) - 1)
            if idx is None:
                raise ValueError(f"{path}: no channel {untrusted.shown(sel)}; the file has "
                                 f"{import_notes.names_listed(names) or 'none'}")
            return names[idx]

        clock_name = _select(clock)
        data_name = _select(data)
        require_distinct(path, clock_name, data_name, "channel")
        cap = analog.capture_from_analog(parsed["time"], channels[clock_name],
                                         channels[data_name],
                                         parsed["sample_rate_hz"] or None,
                                         clock_thresh, data_thresh, auto_clock=auto_clock,
                                         source=import_notes.source_name(path))
        src = cls._stamp_rate({"type": "analog_csv", "path": path, "clock": clock_name,
                               "data": data_name, "auto_clock": auto_clock,
                               "clock_thresh": clock_thresh, "data_thresh": data_thresh},
                              cap, cap.rate_how or parsed["sample_rate_how"])
        return cls(cls._cut(cap, src, window, window_s), source=src, **kw)

    @classmethod
    def _demo_samples_in(cls, source: dict) -> int:
        """A demo source's audio_samples_per_channel, clamped to 1..DEMO_SAMPLES_MAX with
        an import note when it is outside; one that is not a whole number (`_source_int`)
        raises ValueError naming the field."""
        n = cls._source_int(source, "audio_samples_per_channel", 32)
        kept = min(max(n, 1), cls.DEMO_SAMPLES_MAX)
        if kept != n:
            from . import import_notes
            import_notes.warn(cls.label_of(source),
                              f"audio_samples_per_channel {n:,} is outside "
                              f"1..{cls.DEMO_SAMPLES_MAX:,}; the demo is built with {kept:,}")
        return kept

    # Reconstruct a Session from a persisted `source` descriptor (workspace reload,
    # in-place re-decode). One dispatch, co-located with the from_* factories above, so
    # adding a capture format is a single-file change: add its from_* factory and one
    # branch here. The workspace layer just calls this (workspace.session_from_source).
    @staticmethod
    def _source_int(source: dict, key: str, default=None) -> int:
        """`source[key]` (or `default` when absent and given) as an int. A value that is not
        a whole number (`untrusted.whole`: a bool, a fraction, ±inf, text) raises ValueError
        naming the field."""
        if key not in source and default is not None:
            return int(default)
        raw: Any = source.get(key)
        v = untrusted.whole(raw)
        if v is None:
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not an integer")
        return v

    @staticmethod
    def _source_window(source: dict) -> Optional[tuple]:
        """The source's `window` as a (start, end) pair of numbers, or None when it has
        none. Anything else (a wrong length, a bool, text, a null) raises ValueError naming
        the field; the bounds are then read by the .sal window rule."""
        win = source.get("window")
        if win is None:
            return None
        if (not isinstance(win, (list, tuple)) or len(win) != 2
                or not all(isinstance(v, (int, float, np.integer, np.floating))
                           and not isinstance(v, bool) for v in win)):
            raise ValueError(f"source window: {untrusted.shown(win)} is not a (start, end) "
                             f"pair of sample numbers")
        return tuple(win)

    @staticmethod
    def _source_bounded(source: dict, key: str, default: Optional[int], lo: int,
                        hi: int) -> int:
        """`source[key]` read by _source_int (absent reads as `default`, and is refused naming
        the field when `default` is None), held to lo..hi: a value outside raises ValueError
        naming the field."""
        v = Session._source_int(source, key, default)
        if not lo <= v <= hi:
            raise ValueError(f"source {key}: {untrusted.shown(v)} is outside {lo}..{hi}")
        return v

    @staticmethod
    def _source_path(source: dict, key: str, *, optional: bool = False) -> str:
        """`source[key]` as a file path. A path that is not non-empty text raises ValueError
        naming the field; an `optional` one that is absent, null or empty reads as ""."""
        raw = source.get(key)
        if optional and (raw is None or raw == ""):
            return ""
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not a file path")
        return raw

    @staticmethod
    def _source_text(source: dict, key: str) -> str:
        """`source[key]` as non-empty text (a signal identifier); anything else, an absent
        key included, raises ValueError naming the field."""
        raw = source.get(key)
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not a name")
        return raw

    @staticmethod
    def _source_flag(source: dict, key: str, default: bool) -> bool:
        """`source[key]` as true/false; absent or null reads as `default`. Anything other
        than a JSON true or false raises ValueError naming the field."""
        raw = source.get(key)
        if raw is None:
            return bool(default)
        if not isinstance(raw, bool):
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not true or false")
        return raw

    @staticmethod
    def _source_threshold(source: dict, key: str) -> Optional[List[float]]:
        """`source[key]` as a (high, low) threshold pair in volts, or None when absent or
        null. Each element is a real number read by `untrusted.real` over the finite floats:
        one past them (±inf included) is read as their end, with a note naming the field.
        A value that is not two numbers (NaN, a bool and text are none), or whose high is
        below its low once read, raises ValueError naming the field."""
        from . import import_notes
        raw = source.get(key)
        if raw is None:
            return None
        read = ([untrusted.real(v, -sys.float_info.max, sys.float_info.max) for v in raw]
                if isinstance(raw, (list, tuple)) and len(raw) == 2 else [(None, "")])
        high, low = (v for v, _note in read) if len(read) == 2 else (None, None)
        if high is None or low is None or high < low:
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not a (high, low) pair "
                             f"of numbers with high at least low")
        for (_v, note), end in zip(read, ("high", "low")):
            if note:
                import_notes.warn(Session.label_of(source), f"source {key}: the {end} "
                                                            f"threshold is {note}")
        return [high, low]

    @staticmethod
    def _source_map(source: dict, key: str) -> dict:
        """`source[key]` as a mapping; absent or null reads as {}. Anything else raises
        ValueError naming the field."""
        raw = source.get(key)
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise ValueError(f"source {key}: {untrusted.shown(raw)} is not a mapping")
        return raw

    # The demo PHYs and variants from_demo builds.
    _DEMO_PHYS = (1, 2, 3)
    _DEMO_VARIANTS = ("", "flow_control")

    @staticmethod
    def _openable_config_csv(path: str) -> str:
        """A saved global config CSV `path` as a reopen applies it: the path when the file
        opens, else "" with one note naming the file, and the capture decodes as the wire
        says. A file that opens and does not read as a config CSV raises, as an import does."""
        if not path:
            return path
        try:
            with open(path, "rb"):
                return path
        except OSError as exc:
            from . import import_notes
            import_notes.warn(import_notes.source_name(path),
                              f"not read ({read_reason(exc)}); the capture decodes as the "
                              "wire says.")
            return ""

    @staticmethod
    def _keeping_config_csv(s: "Session", path: str) -> "Session":
        """`s` with the saved global config CSV `path` named in its source when the reopen
        could not open it: it stays listed, as an unread region CSV does, so a re-save keeps
        it and a reopen that finds the file applies it."""
        if path and not s.config_csv:
            s.source["config_csv"] = path
        return s

    @classmethod
    def from_source(cls, source: dict, register_map=None) -> "Session":
        """Rebuild a Session from a workspace `source` descriptor (keyed by
        ``source['type']``, the tag each from_* factory stamps). A numeric field that does
        not read or lies outside its range (ssp_row DECODE_INPUT_DOMAINS, delay_samples
        0..2**63-1),
        a malformed window, a file path that is not text, or a map field that is not a
        mapping, a signal identifier that is not text, a flag (auto_clock, cold_start) that
        is not true or false, or a threshold that is not a (high, low) pair of numbers
        raises ValueError naming the field; a threshold past the float range is read as its
        end, with a note (`_source_threshold`). A region config CSV entry that is not a
        path is left out and reported, as Session reads it, and a global config CSV that does
        not open decodes nothing, with a note, and stays in the source
        (`_openable_config_csv`, `_keeping_config_csv`). A demo phy other than 1, 2 or 3,
        or an unknown variant, builds the PHY2 or plain demo with an import warning.

        The saved sample_rate_hz (0..MAX_RATE_HZ) goes back to the factory as `_SAVED_RATE`
        gives for the kind: for "typed", only when it was typed (`_rate_is_typed`); for
        "never", not at all. Any other rate is read from the files again, with that
        reading's notes, and a rate read that differs from a saved non-zero one is noted."""
        kind = source.get("type")
        num = cls._source_int
        top = 2 ** 63 - 1
        # Decode inputs common to every source: an optional config-driving CSV, a
        # manual Stream Sync Point row, any region column-count pins, and the Bus Grid
        # label fields (all persisted in the source descriptor). Each factory rebuilds
        # `source` from its own args, so these must be forwarded explicitly or a reopen
        # silently drops them.
        common = dict(register_map=register_map,
                      config_csv=cls._source_path(source, "config_csv", optional=True),
                      ssp_row=cls._source_bounded(source, "ssp_row", -1,
                                                  *DECODE_INPUT_DOMAINS["ssp_row"]),
                      forced_column_sections=cls._source_map(source, "forced_column_sections"),
                      csv_sections=_csv_section_entries(source),
                      label_fields=cls._source_map(source, "label_fields"),
                      dp_names=cls._source_map(source, "dp_names"),
                      region_names=cls._source_map(source, "region_names"))
        saved_csv = common["config_csv"]
        common["config_csv"] = cls._openable_config_csv(saved_csv)
        if kind == "demo":
            n = cls._demo_samples_in(source)
            phy = num(source, "phy", 2)
            variant = source.get("variant", "")
            if phy not in cls._DEMO_PHYS or variant not in cls._DEMO_VARIANTS:
                from . import import_notes
                if phy not in cls._DEMO_PHYS:
                    import_notes.warn(cls.label_of(source), f"demo phy {phy} is not 1, 2 or "
                                                            f"3; the PHY2 demo is built")
                    phy = 2
                if variant not in cls._DEMO_VARIANTS:
                    import_notes.warn(cls.label_of(source), f"demo variant {variant!r} is not "
                                                            f"known; the plain demo is built")
                    variant = ""
            return cls._keeping_config_csv(cls.from_demo(
                n, cold_start=cls._source_flag(source, "cold_start", False), phy=phy,
                variant=variant, delay_samples=cls._source_bounded(source, "delay_samples", 0,
                                                                   0, top), **common),
                saved_csv)
        if kind not in cls._SAVED_RATE:
            raise ValueError(f"unknown workspace source type: {untrusted.shown(kind)}")
        # Every capture kind carries its window: a workspace saved from a windowed open
        # must reopen the same slice, not the whole (possibly unopenable) capture.
        win = cls._source_window(source)
        path = cls._source_path
        flag, thresh = cls._source_flag, cls._source_threshold
        # The saved rate goes back to the factory as `_SAVED_RATE` gives for the kind;
        # otherwise the files are read again, with the notes of that reading.
        saved = cls._source_bounded(source, "sample_rate_hz", 0, 0, int(MAX_RATE_HZ))
        typed = cls._SAVED_RATE[kind] == "typed" and cls._rate_is_typed(source)
        rate = saved if typed else 0
        if kind == "saleae_binary":
            s = cls.from_saleae_binary(path(source, "clock"), path(source, "data"), rate,
                                       window=win, **common)
        elif kind == "sal":
            s = cls.from_sal(path(source, "path"), num(source, "clock_channel"),
                             num(source, "data_channel"), rate,
                             auto_clock=flag(source, "auto_clock", False), window=win,
                             **common)
        elif kind == "digital_csv":
            s = cls.from_digital_csv(path(source, "path"), num(source, "clock_col"),
                                     num(source, "data_col"), rate, window=win, **common)
        elif kind == "vcd":
            s = cls.from_vcd(path(source, "path"), cls._source_text(source, "clock_ident"),
                             cls._source_text(source, "data_ident"),
                             auto_clock=flag(source, "auto_clock", False), window=win,
                             **common)
        elif kind == "wfm":
            s = cls.from_wfm(path(source, "clock_path"), path(source, "data_path"),
                             clock_thresh=thresh(source, "clock_thresh"),
                             data_thresh=thresh(source, "data_thresh"),
                             auto_clock=flag(source, "auto_clock", True),
                             sample_rate_hz=rate, window=win, **common)
        else:                                   # analog_csv
            s = cls.from_analog_csv(path(source, "path"), clock=source.get("clock", "CH1"),
                                    data=source.get("data", "CH2"),
                                    clock_thresh=thresh(source, "clock_thresh"),
                                    data_thresh=thresh(source, "data_thresh"),
                                    auto_clock=flag(source, "auto_clock", False),
                                    window=win, **common)
        if not typed and saved and s.sample_rate_hz != saved:
            from . import import_notes
            follows = "; the window follows the new rate" if win is not None else ""
            import_notes.warn(cls.label_of(source),
                              f"the rate read from the files is now {s.sample_rate_hz:,} Hz; "
                              f"the workspace was saved at {saved:,} Hz{follows}")
        return cls._keeping_config_csv(s, saved_csv)

    # Each capture kind a source may name, with how a reopen gives its factory the saved rate:
    # "typed" passes it only when `sample_rate_how` says it was typed (`_rate_is_typed`);
    # "never" passes none, as the factory reads its files' rate.
    _SAVED_RATE = {"saleae_binary": "typed", "sal": "typed", "digital_csv": "typed",
                   "wfm": "typed", "vcd": "never", "analog_csv": "never"}

    @classmethod
    def _rate_is_typed(cls, source: dict) -> bool:
        """Whether `source`'s saved rate goes back to its factory as typed: its
        `sample_rate_how` is "typed", or absent (a source saved before the key). A how that is
        not text raises ValueError naming the field (`_source_text`); a text that is not a
        `timebase.How` reads as "typed", with a note."""
        if "sample_rate_how" not in source:
            return True
        how = cls._source_text(source, "sample_rate_how")
        if how not in get_args(How):
            from . import import_notes
            import_notes.warn(cls.label_of(source),
                              f"source sample_rate_how: {untrusted.shown(how)} is not one of "
                              f"{', '.join(get_args(How))}; the saved rate is used "
                              f"as typed")
            return True
        return how == "typed"

    # ---- sub-capture / export ----
    def locate_subcapture(self, sub_capture, **kw) -> List[dict]:
        """Find every place `sub_capture`'s signal pattern occurs in this session's
        capture — sample-rate-independent (see analysis.subcapture). Returns
        {"start_sample", "end_sample", "score"} dicts, sorted by start_sample."""
        from .analysis import subcapture
        return subcapture.locate_subcapture(self.capture, sub_capture, **kw)

    def export_sal(self, path: str, *, clock_channel: int = 0, data_channel: int = 1,
                   clock_name: str = "SW_CLK", data_name: str = "SW_DATA",
                   sample_range=None) -> None:
        """Write this session's capture out as a Logic 2 .sal project (see
        ingest.sal_export) — a portable, round-trippable shrink of a large .bin/.csv
        capture down to a single file. `sample_range` (s0, s1) exports just that
        window (rebased to 0); None exports the whole capture."""
        from .ingest import sal_export
        sal_export.export_sal(self._capture_for_range(sample_range), path,
                              clock_channel=clock_channel, data_channel=data_channel,
                              clock_name=clock_name, data_name=data_name)

    def export_bin(self, path: str, *, clock_channel: int = 0, data_channel: int = 1,
                   include_clock: bool = True, include_data: bool = True,
                   sample_range=None) -> list:
        """Write the capture's clock+data lines as version-0 <SALEAE> binary blobs
        (one per included channel; see ingest.raw_export). Returns the paths written.
        `sample_range` (s0, s1) exports just that window; None the whole capture."""
        from .ingest import raw_export
        return raw_export.export_bin(self._capture_for_range(sample_range), path,
                                     clock_channel=clock_channel, data_channel=data_channel,
                                     include_clock=include_clock, include_data=include_data)

    def export_csv(self, path: str, *, clock_channel: int = 0, data_channel: int = 1,
                   clock_name: str = "Channel 0", data_name: str = "Channel 1",
                   include_clock: bool = True, include_data: bool = True,
                   sample_range=None) -> None:
        """Write the capture as a Logic-2 digital CSV (Time [s] + one 0/1 column per
        included line, a row per transition; see ingest.raw_export). `sample_range`
        (s0, s1) exports just that window; None the whole capture."""
        from .ingest import raw_export
        raw_export.export_csv(self._capture_for_range(sample_range), path,
                              clock_channel=clock_channel, data_channel=data_channel,
                              clock_name=clock_name, data_name=data_name,
                              include_clock=include_clock, include_data=include_data)

    # ---- export range conversions (drive the Export Capture dialog) ----
    def last_sample(self) -> int:
        """Last edge sample across both channels (the export/range upper bound)."""
        ce, de = self.capture.edges("clock"), self.capture.edges("data")
        last = 0
        if ce.size:
            last = max(last, int(ce[-1]))
        if de.size:
            last = max(last, int(de[-1]))
        return last

    def rate_regions(self) -> List[Tuple[int, int, Optional[float], Optional[float]]]:
        """(start_sample, end_sample, ui_rate_hz, row_rate_hz) for each stretch of the
        capture that runs one bus geometry, in capture order and covering [0, last_sample].

        A capture's timing changes with its geometry: on FBCSE the UI rate holds while a
        column-count change moves the row rate (the PHY2 demo runs 3.072 then 1.536 MRows/s
        across its 8 and 16 columns); on DLV the row rate holds while the UI rate follows the
        columns. So each decode segment, from its first row's Row Sync Point, is measured on
        its own, between the opening edges of its first and last whole rows — exact samples,
        so two regions at one rate measure the same — and its UI rate is that times its column
        count. A §5.1.2 bring-up runs its own, slower clock, so the first region starts at
        its audio start. Before that, and in a region under two whole rows, both are None."""
        last = max(0, int(self.last_sample()))
        rate = float(self.sample_rate_hz or 0)
        if not self.segments or rate <= 0:
            return [(0, last, None, None)]
        clock = self.row_clock
        lc = self.link_control
        audio = int(getattr(lc, "audio_start_sample", 0) or 0) if lc is not None else 0
        segs = clock.segments
        first = max(segs[0].start_sample, audio)
        out: List[Tuple[int, int, Optional[float], Optional[float]]] = []
        if first > 0:
            out.append((0, first, None, None))
        for k, seg in enumerate(segs):
            start = max(seg.start_sample, first)
            end = segs[k + 1].start_sample if k + 1 < len(segs) else last
            if end <= start:
                continue
            r_a = self.bus_row_for_sample(start) + 1          # whole rows only
            r_b = self.bus_row_for_sample(end) - 1
            s_a, s_b = self.sample_at_bus_row(r_a), self.sample_at_bus_row(r_b)
            if r_b - r_a < 2 or s_b <= s_a:
                out.append((start, end, None, None))
                continue
            row_rate = (r_b - r_a) * rate / (s_b - s_a)
            out.append((start, end, row_rate * seg.columns, row_rate))
        return out

    def ui_index(self, sample: int) -> int:
        """The UI holding `sample`, numbered as the decoder numbers them, from 0 (row_clock).
        The difference of two is a UI COUNT, which a sample gap over one capture-wide UI rate
        is not wherever the UI rate changes."""
        return int(self.row_clock.ui_of(max(0, int(sample))))

    def sample_at_bus_row(self, row: int) -> int:
        """Capture sample opening bus `row` (its Row Sync Point), the rising edge that opens
        its Column 0, where a commit's Commit Synchronization Point lies. Clamped; the inverse
        of bus_row_for_sample, which gives an RSP its own row."""
        return int(self.row_clock.row_sync(max(0, int(row))))

    def total_bus_rows(self) -> int:
        """Bus-row count (last row index + 1) — the upper bound for a row range."""
        return int(self.bus_row_for_sample(self.last_sample())) + 1

    def sample_at_ui(self, ui: int) -> int:
        """The sample UI `ui` opens at: the inverse of `ui_index` for every UI that holds a
        sample, and the capture's last sample past its last UI. Turns a UI export range into
        samples."""
        clock = self.row_clock
        if int(ui) >= clock.total_uis:
            return int(self.last_sample())
        return int(clock.first_sample_of_ui(max(0, int(ui))))

    def total_uis(self) -> int:
        """The decode's UI count, the decoder's own (row_clock): the upper bound for a UI
        range."""
        return self.row_clock.total_uis

    def _capture_for_range(self, sample_range):
        """The capture to export: the whole capture (sample_range None) or a rebased
        sub-window (s0, s1)."""
        if sample_range is None:
            return self.capture
        s0, s1 = int(sample_range[0]), int(sample_range[1])
        return self.capture.subcapture(s0, s1)

    # ---- queries ----
    def grid_cells(self, rows: int = 32) -> List[dict]:
        if self._section_source(None) == "whole":
            # The last section runs the config CSV's ports (apply_config_csv): draw the grid
            # from the CSV baseline + any wire config so it matches the CSV, rather than the
            # decoder's snoop-only grid (empty for a post-commit capture).
            replay = self._grid_replay(self._config_commands_since_reset())
            return swi3score.grid_from_commands(replay, rows, force_columns=self.column_count,
                                                dlv=self.is_dlv,
                                                cds_horizontal_start=self._cds_horizontal_start,
                                                base=self._csv_base)
        if self._dlv_forced and self.column_count > 0:
            # Partial DLV: no config commits on the wire, so force the operational width
            # (as grid_cells_at does) — else the frame collapses to the 2-column S1/S0
            # default with no CDS column. Replay the decoded config from the last Cold
            # Start so any writes show, as the CSV branch and the registers do.
            return swi3score.grid_from_commands(
                self._grid_replay(self._config_commands_since_reset()), rows,
                force_columns=int(self.column_count), dlv=True,
                cds_horizontal_start=self._cds_horizontal_start)
        return self.decoder.grid_cells(rows)

    @staticmethod
    def _grid_replay(cmds) -> List[dict]:
        """Write/commit replay for the C++ grid/register authority, from a config-
        command list (CRC-valid WriteA32 + every Commit) — shared by grid_cells,
        grid_cells_at and the CSV-baseline prepend."""
        replay: List[dict] = []
        for c in cmds:
            if c.get("command") == "WriteA32" and c.get("crc_valid") and c.get("has_address"):
                replay.append({"is_write": True,
                               "device_mask": int(c.get("device_mask", 0)),
                               "address": int(c.get("address", 0)),
                               "data": bytes(c.get("data", b""))})
            elif c.get("is_commit"):
                # A commit that does not take effect replays as unconfirmed.
                replay.append({"is_commit": True,
                               "commit_confirmed": commit_takes_effect(c),
                               "group_mask": int(c.get("group_mask", 0)),
                               "device_mask": int(c.get("device_mask", 0))})
        return replay

    def grid_cells_at(self, sample: Optional[int], rows: int = 32) -> List[dict]:
        """Bus-grid layout as-of a time cursor. Replays the decoded write/commit
        commands up to `sample` through the real register model, so the grid only
        reflects config that has actually taken effect: a dual-ranked _NEXT write
        stages and changes the grid ONLY when a confirmed commit targeting its
        commit group arrives (matching the hardware and the streaming decode) —
        not the instant the _NEXT write is seen. `sample=None` falls back to the
        decoder's final grid.

        A confirmed *sync-point* commit (SSCR/SSPA) does not take effect when the
        command completes — it commits at the SSP, Row_Delay rows later. So its
        effects (e.g. a dataport EnableCh, the column count) are deferred to the SSP
        sample, which is the decode-segment boundary it produced; otherwise the grid
        would enable the dataport ~Row_Delay rows before the width actually changes.

        When the capture genuinely reconfigures its column count mid-stream
        (distinct segment widths, e.g. cold-start 2col -> 8col), the segment under
        the cursor forces that physical width so each region draws at the geometry
        that was actually on the wire."""
        if sample is None:
            return self.grid_cells(rows)
        # WriteA32s stage / apply and confirmed commits promote, exactly as the live
        # decoder does — replayed in EFFECT order (see _commands_in_effect) so a
        # sync-point commit's deferred promotion lands after any write that physically
        # precedes its SSP. The replay dicts are precomputed once per decode.
        replay = self._grid_replay_in_effect(sample)
        # The config the section under the cursor decodes from (_section_source). A section
        # whose source is the whole-capture config CSV replays the wire's commands on the
        # register model the CSV's write+commit replay left (base): the decode's rule
        # (Decoder.h, ConfigSource), so a post-commit capture matches the CSV and the bus's
        # writes layer on top (later writes win).
        # What-if overrides for the section under the cursor, folded in by the C++
        # via the SAME force-write + commit-all as the audio decode (so grid and
        # audio agree). Section-scoped: only overrides whose section index matches
        # the cursor's section apply here.
        seg = self.row_clock.segment_of(int(sample))
        sect = seg.index
        source = self._section_source(sect)
        base = self._csv_base if source == "whole" else None
        overrides = self._section_overrides(sect)
        if source == "region":
            # A region's imported CSV is its whole config, as the decode treats it
            # (imported_config_sections): the wire's writes do not show through.
            replay = self._csv_section_cfg[sect].replay
        # Force the segment width ONLY for a true multi-width reconfiguration (see
        # below); otherwise defer to the decoder's authoritative column_count — a
        # cold-start capture's lone segment is often LABELLED with the slow-preamble
        # width while the bus operates wider, and forcing that would collapse the grid.
        force = 0
        if len({g.columns for g in self.row_clock.segments}) > 1:
            force = seg.columns
        elif self._dlv_forced and self.column_count > 0:
            # A PARTIAL DLV capture (forced, no cold-start) has no NumColumns commit on
            # the wire for the grid to build from, and its detected operational width is
            # authoritative — so without forcing it here grid_from_commands collapses to
            # the default 2-column S1/S0 framing (no CDS column, Sync0 mis-drawn at col 1
            # instead of the last column). Force the real width so the frame draws Sync1
            # at Column 0, the CDS at its column, and Sync0 at the last column.
            force = int(self.column_count)
        return swi3score.grid_from_commands(replay, rows, force_columns=force,
                                            register_overrides=overrides,
                                            dlv=self.is_dlv,
                                            cds_horizontal_start=self._cds_horizontal_start,
                                            base=base)

    def config_dataports_at(self, sample: Optional[int]) -> dict:
        """The decoded config in effect AS-OF `sample` — the geometry the Bus Grid is
        showing at the cursor — as visualizer-CSV fields (BusConfig attrs). So Save
        Visualizer Config exports the config you're viewing (e.g. the 8-col segment)
        rather than always the final operational config. Uses the SAME command replay +
        segment force-width as :meth:`grid_cells_at`, so grid and export agree. `sample`
        None falls back to the decoder's final config."""
        if sample is None:
            cfg = self.decoder.config_dataports()
            if self.is_dlv:
                cfg["phy3_enabled"] = True          # a DLV capture (consistent with the sampled path)
            return cfg
        replay = self._grid_replay_in_effect(int(sample))
        sect = self.segment_index_for_sample(int(sample))
        source = self._section_source(sect)
        if source == "whole":
            replay = self._csv_replay + replay
        overrides = self._section_overrides(sect)
        if source == "region":
            # A region's imported CSV is its whole config, as the decode treats it
            # (imported_config_sections): the wire's writes do not show through.
            replay = self._csv_section_cfg[sect].replay
        force = 0
        if len({g.columns for g in self.row_clock.segments}) > 1:
            force = self.row_clock.segment_of(int(sample)).columns
        elif self._dlv_forced and self.column_count > 0:
            # Partial DLV: no NumColumns commit on the wire, so force the detected width
            # (as grid_cells_at does) — else the exported/visualized config reports 1
            # column instead of the operational DLV geometry.
            force = int(self.column_count)
        cfg = swi3score.config_from_commands(replay, force_columns=force,
                                             register_overrides=overrides)
        # BuildConfig can't know the row rate (it's set from capture timing, not the
        # registers). On FBCSE the UI rate holds across a capture's segments, so the row
        # rate is the measured UI rate over this segment's column count (8-col reads
        # 3.072 MRows/s where 16-col reads 1.536). On DLV the row rate holds and the UI
        # rate follows the columns, so the row rate is the one rate_regions measures for
        # the region under `sample`, else the decoder's.
        cols = int(cfg.get("num_columns", 0)) + 1
        if self.is_dlv:
            row_rate_hz = next((row for start, end, _ui, row in self.rate_regions()
                                if start <= int(sample) <= end and row), None)
            if row_rate_hz:
                cfg["row_rate_khz"] = row_rate_hz / 1000.0
            elif self.row_rate_khz:
                cfg["row_rate_khz"] = float(self.row_rate_khz)
            cfg["phy3_enabled"] = True             # a DLV capture, even with no config commit
        elif self.ui_rate_hz and cols > 0:
            cfg["row_rate_khz"] = self.ui_rate_hz / cols / 1000.0
        return cfg

    def _tx_region(self, sample: Optional[int]) -> Segment:
        """The config region the TX map draws for `sample`: the region under it past the
        bring-up, else the operational one — the segment of the decoder's column_count, else
        the widest — so the raster, its scrollbar and its persistence agree."""
        clock = self.row_clock
        if sample is not None and int(sample) >= int(self.audio_start_sample):
            return clock.segment_of(int(sample))
        return next((g for g in clock.segments if g.columns == int(self.column_count)),
                    None) or max(clock.segments, key=lambda g: g.columns)

    def _tx_bounds(self, sample=None):
        """(origin_ui, cols, end_ui) the TX map draws: the UIs of the region `_tx_region`
        picks, from its first row's Column 0. A single raster can't honestly span regions of
        different widths, so scrolling stays within the region; move the cursor to inspect
        another."""
        seg = self._tx_region(sample)
        return seg.first_ui, max(2, seg.columns), self.row_clock.end_ui(seg)

    def tx_total_rows(self, sample: Optional[int] = None) -> int:
        """Total 0-based bus rows the TX map can scroll through: the rows of the region
        `_tx_region` picks for `sample`, a trailing partial row included, so the scrollbar
        matches the raster; 0 when the decode has under two UIs."""
        if self.row_clock.total_uis < 2:
            return 0
        origin, cols, end_ui = self._tx_bounds(sample)
        return max(1, (max(0, int(end_ui) - origin) + cols - 1) // cols)

    def tx_row_for_sample(self, sample: int) -> int:
        """0-based TX-map row containing `sample`: its bus row counted from the first row of
        the region tx_raster draws, so Show Toggles opens at (and scrolls to) the cursor's
        row. Clamped to [0, tx_total_rows-1]."""
        row = int(self.row_clock.row_of(int(sample))) - self._tx_region(sample).row_base
        return int(max(0, min(row, self.tx_total_rows(sample) - 1)))

    def timing_column_roles(self, sample: Optional[int] = None) -> dict:
        """Map each frame column to its driver role, for the Timing pane's filter.

        From the decoded grid as-of `sample` (or the final grid when None — used so a
        specific reconfiguration region's geometry is reflected): column 0 (CDS) is the
        differential control stream, not a data column; a column owned by a *source* data
        port is peripheral-driven (by that device); a column owned by a *sink* port, or
        with no port cell at all (command / guard band), is manager-driven. A port's
        columns are the same on every row it occupies, so a handful of rows reveals every
        active column's owner (a large interval only changes *which rows* carry cells).

        Returns {col: {"kind": "cds"|"peripheral"|"manager", "device", "dp",
        "is_source"}}; columns with no cell default to manager-driven."""
        cols = max(2, int(self.column_count_at(sample)) if sample is not None
                   else int(self.column_count))
        roles: Dict[int, dict] = {}
        cells = self.grid_cells_at(sample, rows=128) if sample is not None \
            else self.grid_cells(rows=128)
        for cell in cells:
            c = int(cell.get("col", -1))
            if c < 0 or c >= cols or c in roles:
                continue
            if cell.get("is_cds"):
                roles[c] = {"kind": "cds", "device": 0, "dp": 0, "is_source": False}
            else:
                src = bool(cell.get("is_source"))
                roles[c] = {"kind": "peripheral" if src else "manager",
                            "device": int(cell.get("device", 0)),
                            "dp": int(cell.get("dp", 0)), "is_source": src}
        for c in range(cols):        # command / guard columns carry no cell — manager
            roles.setdefault(c, {"kind": "manager", "device": 0, "dp": 0, "is_source": False})
        return roles

    def timing_regions(self) -> List[dict]:
        """Audio-mode regions for the Timing pane — one per decode segment from the audio
        start on. A commit can change the bus clock rate / column count mid-capture (e.g.
        2 col → 16 col), and setup/hold only makes sense within a single clock rate, so
        each region is analysed on its own. Each: {label, section, start_sample,
        end_sample, column_count, edges, mid_sample}; a region runs from its first row's Row
        Sync Point to the next one's (the last to the capture's last edge), `edges` is its UI
        count, `label` leads with region_label and `section` is the segment index. The
        column→driver map is NOT precomputed here (see timing_column_roles) — the caller
        resolves it lazily for the region it shows, keyed by mid_sample. The link-control
        region before audio start, and any zero-width region, are skipped. A region ends where
        the Link stopped before a later bring-up (its clock stop), so no region holds a clock
        stop or a bring-up's link control."""
        clock = self.row_clock
        if clock.total_uis == 0 or not self.segments:
            return []
        rate = self.sample_rate_hz or 1
        a = int(self.audio_start_sample)
        stops = sorted(int(r.clock_stop_sample) + 1 for r in self.link_controls[1:]
                       if r.clock_stop_sample is not None)
        out: List[dict] = []
        for seg in clock.segments:
            nxt = clock.segment_after(seg)
            end_s = nxt.start_sample if nxt is not None else int(self.last_sample())
            if end_s <= a:                       # entirely link-control — skip
                continue
            start_s = max(seg.start_sample, a)
            end_s = min([end_s] + [st for st in stops if start_s < st < end_s])
            if end_s <= start_s:                 # zero/negative width (truncated) — skip
                continue
            t0, t1 = start_s / rate, end_s / rate
            out.append({
                "label": f"{self.region_label(seg.index)}  ({t0:.2f}–{t1:.2f} s)",
                "section": seg.index,
                "start_sample": start_s, "end_sample": end_s,
                "column_count": seg.columns,
                "edges": clock.end_ui(seg) - seg.first_ui,
                "mid_sample": (start_s + end_s) // 2,
            })
        return out

    def tx_raster(self, start_row: int = 0, rows: int = 64,
                  sample: Optional[int] = None) -> dict:
        """Physical data-line TRANSITION raster for the TX map — a where-is-real-data
        inspection that needs NO config CSV.

        For `rows` rows of the region `_tx_region` picks for `sample`, starting at 0-based
        `start_row` (row 0 = the region's first row), and each column of its geometry, report
        whether that UI carried a data transition (row_clock.transitions). This is raw
        payload activity (NOT the CDS's NRZS bit): idle/DC columns stay blank, columns
        actually transporting toggle, and an interval/skipping port shows as row-periodic
        gaps. `start_row` lets the view scroll the region a window at a time (see
        tx_total_rows).

        Column 0 is the row opening (Sync1); the CDS column is `cds_col` (Column 0 for
        FBCSE; for DLV the region's CDS_HorizontalStart), flagged separately. Returns
        {column_count, cds_col, row_labels (0-based, len == nrows), tx (nrows x ncols bool
        ndarray)}. Column geometry is the auto-detected/segment count, so it works pre-CSV."""
        seg = self._tx_region(sample)
        cols = max(2, seg.columns)
        nrows = max(1, int(rows))
        start_row = max(0, int(start_row))
        tx = np.zeros((nrows, cols), dtype=bool)
        a = seg.row_base + start_row
        k, col = self.row_clock.transitions(seg, a, min(seg.row_base + seg.rows, a + nrows))
        tx[k - a, col] = True
        return {"column_count": cols, "cds_col": self.cds_column_at(sample),
                "row_labels": [start_row + i for i in range(nrows)], "tx": tx}

    def tx_persist_key(self, sample: Optional[int]) -> "tuple[int, int, int]":
        """The (origin_ui, columns, end_ui) region key tx_persist_columns memoizes on: the
        region `_tx_region` picks for `sample` (`_tx_bounds`)."""
        return self._tx_bounds(sample)

    def tx_persist_cached(self, sample: Optional[int] = None):
        """The memoized tx_persist_columns result for `sample`'s region if it has already
        been computed, else None — WITHOUT triggering the (whole-region) scan. Lets the UI
        render instantly on a cache hit and only go off-thread on the first visit to a
        region (see the persistence worker in main_window)."""
        cache = getattr(self, "_tx_persist_cache", None)
        return cache.get(self.tx_persist_key(sample)) if cache else None

    def tx_persist_columns(self, sample: Optional[int] = None) -> "tuple[np.ndarray, int]":
        """(per-column ever-toggled boolean, column_count) for the CONFIGURATION REGION
        `_tx_region` picks for `sample` — the TX-map persistence summary. Scoped to one config
        region (a segment), NOT the whole capture: a capture can reconfigure mid-stream
        (e.g. 2col preamble -> 16col audio) and those geometries don't overlay. Every UI in
        the region counts, read through its data transitions (row_clock.transitions), so the
        cost follows the region's data edges. Column 0 is CDS.

        Memoized on the region's (origin, cols, end_ui), since the cursor can sit anywhere
        within a region. Invalidated on re-decode (_redecode) — a scrambler/hub/
        SSP/override change can move segment boundaries."""
        key = self.tx_persist_key(sample)
        cache = getattr(self, "_tx_persist_cache", None)
        if cache is None:
            cache = self._tx_persist_cache = {}
        hit = cache.get(key)
        if hit is not None:
            return hit
        seg = self._tx_region(sample)
        cols = key[1]
        _k, col = self.row_clock.transitions(seg, seg.row_base, seg.row_base + seg.rows)
        result = (np.bincount(col, minlength=cols).astype(bool), cols)
        cache[key] = result
        return result

    def _commands_in_effect(self, sample: int) -> List[dict]:
        """Config-relevant commands whose effect is visible as-of `sample`, ordered by
        effective sample (a confirmed sync-point commit defers to its SSP, so it sorts
        after any write that physically precedes that SSP — keeping the staged-then-
        promoted replay correct). Stable, so same-sample commands keep decode order."""
        eff, cmds, _replay, _reff = self._effective_sorted()
        return cmds[:bisect.bisect_right(eff, int(sample))]

    def _grid_replay_in_effect(self, sample: int) -> List[dict]:
        """The C++ write/commit replay for the commands in effect as-of `sample`. The
        replay dicts are precomputed once per decode (in effective order), so a cursor
        move is a bisect + list slice — no per-move dict rebuild of every command."""
        _eff, _cmds, replay, replay_eff = self._effective_sorted()
        lo = bisect.bisect_left(replay_eff, self._replay_start(sample))   # a bus reset since?
        return replay[lo:bisect.bisect_right(replay_eff, int(sample))]

    def _effective_sorted(self):
        """(eff_samples, commands, replay, replay_eff) — the config commands sorted by
        effective sample, with the parallel C++ write/commit replay, cached. Called on
        every cursor move (grid + register views); building it once turns each
        `_commands_in_effect` / grid replay into a bisect + slice instead of an
        O(n log n) sort + per-command `_effective_commit_sample` recompute AND a
        per-move rebuild of the replay dict list. Invalidated in _redecode.

        `replay` keeps only writes+commits (reads don't drive the grid), so it is SHORTER
        than `eff`/`commands` (which include reads). `replay_eff` is the parallel list of
        effective samples for exactly those replay entries, so `_grid_replay_in_effect`
        bisects on IT — slicing `replay` by an `eff` index (which counts reads too) would
        over-include future writes/commits (a read before the cursor would pull one extra
        replay entry from AFTER it)."""
        cache = getattr(self, "_eff_sorted", None)
        if cache is None:
            pairs = sorted(((self._effective_commit_sample(c), c)
                            for c in self._config_commands()), key=lambda p: p[0])
            eff = [p[0] for p in pairs]
            cmds = [p[1] for p in pairs]
            # Precompute the replay dicts once (they're a pure function of the config
            # commands) so grid_cells_at doesn't rebuild them every cursor move. Keep a
            # parallel effective-sample list aligned to the replay (writes+commits only).
            replay, replay_eff = [], []
            for e, c in zip(eff, cmds):
                r = self._grid_replay([c])
                if r:
                    replay.append(r[0])
                    replay_eff.append(e)
            cache = (eff, cmds, replay, replay_eff)
            self._eff_sorted = cache
        return cache

    def _effective_commit_sample(self, c: dict) -> int:
        """Sample at which command `c`'s effects become visible in the as-of-cursor
        grid. Writes and non-sync-point commits take effect at their start. A
        confirmed sync-point commit (SSCR/SSPA) commits at its SSP — Row_Delay rows
        after it completes — so align it to the decode-segment boundary it produced
        (exact, and identical to where the column-count change renders); fall back to
        a Row_Delay estimate when the commit changed no geometry (no new segment)."""
        start = int(c.get("start_sample", 0))
        if not (c.get("has_sync_point") and commit_takes_effect(c)):
            return start
        # The decode core records the exact row where this commit took effect (its SSP:
        # command-end row + 1 + Row_Delay - SyncPointOffset). Use that authoritative
        # commit point directly — no re-estimating, so the marker can't drift from where
        # the decode actually committed (registers + audio). The sample-space estimate
        # below is only the fallback for a commit the streaming decode never fired
        # (effective_row < 0), e.g. one whose SSP falls past the end of the capture.
        eff_row = int(c.get("effective_row", -1))
        if eff_row >= 0:
            return self.sample_at_bus_row(eff_row)
        end = int(c.get("end_sample", start))
        row_delay = int(c.get("row_delay", 0))
        spU = (self.sample_rate_hz / self.ui_rate_hz) if self.ui_rate_hz else 0.0
        if spU <= 0:
            return start
        old_cols = max(2, self.column_count_at(end))
        est = end + int((row_delay + 1) * old_cols * spU)
        # Prefer the actual segment boundary the streaming decoder anchored at the
        # SSP (so the DP-enable edge coincides exactly with the width change). The
        # window must be sized with the POST-commit width, not the stale cold-start
        # width at `end`: a 2col->16col commit's SSP boundary is ~Row_Delay rows of
        # the NEW (wide) geometry away, and a window sized with old_cols=2 lands inside
        # the stale 2-col segment.
        after = [g.start_sample for g in self.row_clock.segments if g.start_sample > end]
        wide = max(old_cols, self.column_count)
        window = end + int((row_delay + 3) * wide * spU * 1.5)
        cand = [b for b in after if b <= window]
        if cand:
            return min(cand)
        # No geometry change near the SSP: a best-effort Row_Delay estimate (spU is the
        # final measured UI rate, only approximate on a rate-changing cold start), but
        # never defer past the next real geometry change.
        return min([est] + [b for b in after if b > window])

    def commit_point_samples(self) -> List[int]:
        """Samples where a sync-point commit (SSCR/SSPA) that takes effect
        (`commit_takes_effect`) actually TAKES EFFECT — the SSP, Row_Delay rows after the
        command. The timeline draws a dotted commit marker at each; distinct from the
        commit command's own tick at its start."""
        return sorted(self._effective_commit_sample(c) for c in self.commands
                      if c.get("has_sync_point") and commit_takes_effect(c))

    def commit_point_rows(self) -> List[dict]:
        """Synthetic 'Commit Point' command rows — one per sync-point commit that takes
        effect (`commit_takes_effect`), placed at the SSP where it takes effect (Row_Delay
        rows after the command), so the command table can show a row for the deferred
        effect (opcode/devices/group populated). These rows live only in the command-table
        list, not in the decoded
        `commands`, so timeline ticks, error counts and audio exclude them. Code indexed by
        a command-table position reads the table model, not `commands`."""
        rows = []
        for c in self.commands:
            if not (c.get("has_sync_point") and commit_takes_effect(c)):
                continue
            eff = self._effective_commit_sample(c)
            rows.append({
                "command": "Commit Point", "phase": "",
                "start_sample": eff, "end_sample": eff,
                "bus_row": self.bus_row_for_sample(eff),
                "device_mask": int(c.get("device_mask", 0)),
                "group_mask": int(c.get("group_mask", 0)),
                "opcode": int(c.get("opcode", 0)),
                "is_commit": True, "is_commit_point": True,
                "has_manager_packet": False, "crc_valid": True,
                "peripheral_response": -1, "ping_status": None,
            })
        return rows

    def command_cursor_sample(self, cmd: dict) -> int:
        """Sample to place the shared cursor at when command `cmd` is selected: its Row
        Sync Point — the rising edge that opens the command's row (Column 0). The decoded
        start_sample is the Column-0 bit's CLOSING (falling) edge one UI later; the RSP is
        where the row actually begins, and for a confirmed commit the Commit
        Synchronization Point is coincident with it (spec §Commit Sync Point). Anchoring
        the cursor here lands it ON the CDS / commit RSP marker instead of the next falling
        edge. (A 'Commit Point' row's start_sample already IS its SSP/RSP, so the grid /
        register map there show the post-commit state.)"""
        row = cmd.get("bus_row")
        if row is None:
            row = self.bus_row_for_sample(int(cmd.get("start_sample", 0)))
        return self.sample_at_bus_row(int(row))

    def row_sync_sample(self, sample: int) -> int:
        """The Row Sync Point sample (the RSP rising edge that opens Column 0) of the bus
        row containing `sample`. Anchors the cursor on a row-sync when selecting a CDS
        symbol or jumping to a commit, so it lands ON the RSP marker exactly as a command
        does (see command_cursor_sample). Idempotent: an RSP maps back to its own row."""
        clock = self.row_clock
        return int(clock.row_sync(clock.row_of(int(sample))))

    def audio_store(self):
        """The decode's audio store, built on the first call and kept until the next decode;
        a replaced store is closed by `release_replaced()` or `close()`. What the build could
        not decide for certain (`AudioStore.notes`) is an import warning, and so is a note the
        store adds later (a move of its arrays to RAM), when it is added (`AudioStore.on_note`).
        A large capture's store (`large_results`) keeps its arrays in files of a scratch folder
        of its own (`AudioStore.from_session`)."""
        store = self.__dict__.get("_audio_store")
        if store is None:
            from .store.audio_store import AudioStore
            store = self._audio_store = AudioStore.from_session(self)
            from . import import_notes
            label = self.source_label()
            for note in store.notes:
                import_notes.warn(label, note)
            store.on_note(lambda note: import_notes.warn(label, note))
        return store

    def segment_index_for_sample(self, sample: int) -> int:
        """Index (in segments()) of the config section covering `sample`: the region whose
        rows hold the sample's row, so a region opens at its first row's Row Sync Point, where
        a width-changing commit takes effect. The key for section-scoped what-if register
        overrides; 0 when there are no segments."""
        return self.row_clock.segment_of(int(sample)).index

    def source_label(self) -> str:
        """A short human name for the loaded capture (for the window title / UI),
        e.g. the .sal/.csv/.vcd file's basename, or 'PHY3 Demo Capture'. A two-file
        source (Saleae binary pair or .wfm pair) shows BOTH channel files (clock &
        data)."""
        return self.label_of(self.source)

    @staticmethod
    def label_of(source: Optional[dict]) -> str:
        """source_label for a source descriptor. A file is named by
        `import_notes.source_name`, so a path saved on Windows reads the same on every
        platform."""
        from . import import_notes
        s = source or {}

        def name(key: str) -> Optional[str]:
            v = s.get(key)
            got = import_notes.source_name(v) if isinstance(v, (str, bytes, os.PathLike)) else ""
            return got or None
        if s.get("type") == "demo":
            # Name which demo is loaded (one per audio-mode PHY, plus the flow-control
            # variant). A label never raises: a phy that is not a whole number is named by
            # the check that reads it (`_source_int`).
            if s.get("variant") == "flow_control":
                return "Flow Control Demo Capture"
            phy = untrusted.whole(s.get("phy"), 1)
            return f"PHY{phy} Demo Capture" if phy is not None else "Demo Capture"
        # Single-file sources carry the file in "path"; any clock/data there are CHANNELS
        # within it (analog CSV "CH1"/"CH2", .sal channel indices), so "path" is read first.
        # Two-file sources (a .wfm pair, a Saleae binary pair) show both files. A value that
        # is not text or a path names nothing.
        names = [name(k) for k in ("path", "clock_path", "data_path", "clock", "data")]
        if names[0]:
            return names[0]
        for pair in ((names[1], names[2]), (names[3], names[4])):
            if all(pair):
                return f"{pair[0]} & {pair[1]}"
        return next((n for n in names[1:] if n), None) or "Capture"

    def section_ui_stats(self) -> List[dict]:
        """Per config-section UI (unit-interval) period statistics, in nanoseconds:
        mean / min / max of the UI widths the row clock measures in each section
        (row_clock.ui_widths: the clock-edge spacing on a forwarded clock, each row's
        recovered UI on DLV). UI can change between sections (a mid-stream reconfiguration), so this
        is reported per section rather than one figure. Idle gaps (> 4x the section
        median, e.g. between bursts) are excluded so they don't dwarf the real UI.

        The UI is the MEAN of the spacings, not their median: edges land on whole
        samples, so a UI of 20.35 samples is spaced 20, 20, 21, ... and the median is
        the commoner integer (off by up to half a sample per UI). Returns one dict per
        section: section, column_count, ui_ns,
        ui_min_ns, ui_max_ns (empty if there are no clock edges).

        Computed once per decode (memoised on the decoder it describes): a section's
        widths are one array, the only allocation."""
        memo = getattr(self, "_ui_stats", None)
        if memo is not None and memo[0] is self.decoder:
            return memo[1]
        stats = self._section_ui_stats()
        self._ui_stats = (self.decoder, stats)
        return stats

    def _section_ui_stats(self) -> List[dict]:
        rate = int(self.sample_rate_hz) or 1
        to_ns = 1e9 / rate
        clock = self.row_clock
        out: List[dict] = []
        for i, g in enumerate(clock.segments):
            gaps = clock.ui_widths(g)
            if gaps.size == 0:
                continue
            med = _median_in_place(gaps)
            lo_g, hi_g = (0, 4 * med) if med > 0 else (-np.inf, np.inf)
            total, count, least, most = 0.0, 0, np.inf, -np.inf
            for blk in blockwise(gaps.size, _STATS_BLOCK):
                part = gaps[blk]
                band = part[(part > lo_g) & (part < hi_g)]
                if band.size:
                    total += float(band.sum())
                    count += band.size
                    least, most = min(least, float(band.min())), max(most, float(band.max()))
            if not count:                                  # no spacing inside the band
                total, count = float(gaps.sum()), gaps.size
                least, most = float(gaps.min()), float(gaps.max())
            out.append({"section": i, "column_count": g.columns,
                        "ui_ns": total / count * to_ns, "ui_min_ns": least * to_ns,
                        "ui_max_ns": most * to_ns})
        return out

    def column_count_at(self, sample: Optional[int]) -> int:
        """Bus column count in effect at `sample`. A capture that reconfigures its
        geometry mid-stream (e.g. PHY2's Safe-Lock-2 2-col entry → 8-col audio) has
        one segment per width, so the grid axis must follow the segment under the
        cursor rather than always using the final `column_count`."""
        if sample is None or len(self.segments) <= 1:
            return self.column_count
        return self.row_clock.segment_of(int(sample)).columns

    def _recovered_row_syncs(self) -> np.ndarray:
        """The DLV Row Sync Points as a sorted int64 array, entry k bus row k (empty for
        FBCSE). See DlvClockAnalysis.recovered_row_syncs."""
        return self._dlv_clock.recovered_row_syncs(self.row_clock)

    def cds_column_samples(self, lo_sample: int, hi_sample: int,
                           max_marks: int = 4000) -> np.ndarray:
        """Row Sync Points within [lo_sample, hi_sample): the sample each bus row opens at,
        the rising edge that begins its Column 0 (row_clock.rows_in, row_sync) — the clock
        edge before each Column-0 UI on FBCSE, the recovered per-row Sync1 on DLV.

        Returns an empty array when the window holds more than `max_marks` rows — too dense
        to be legible, so the caller hides the marks and lets the user zoom in."""
        clock = self.row_clock
        rows = clock.rows_in(lo_sample, hi_sample)
        if len(rows) == 0 or len(rows) > max_marks:      # none / too dense to be legible
            return np.zeros(0, dtype=np.uint64)
        return np.ascontiguousarray(clock.row_sync(np.arange(rows.start, rows.stop)),
                                    dtype=np.uint64)

    def commit_column_samples(self, lo_sample: int, hi_sample: int) -> np.ndarray:
        """Row-Sync-Point sample positions of confirmed Commits within
        [lo_sample, hi_sample) (`in_window`) — placed where each commit actually **takes effect**,
        not where the commit command sits.

        A sync-point commit (SSCR/SSPA) doesn't take effect when it completes: it
        commits at its SSP, Row_Delay rows later, and that is where its payload /
        dataport-enable begins and where the bus grid flips (see
        :meth:`_effective_commit_sample`). Marking the effect RSP — rather than the
        commit command's own row — makes the commit marker coincide with where the
        port sample bits start and where the grid activates, so the three agree on
        screen. Snapped to the Column-0 RSP of the row that contains the effect
        sample (same RSP edge as :meth:`cds_column_samples`)."""
        # The commit RSP samples don't depend on the viewport, so compute them ONCE
        # (cached, invalidated on re-decode) and bisect to the window: the Raw Capture
        # pan/zoom calls this continuously.
        return np.ascontiguousarray(in_window(self._commit_rsp_samples_all(), lo_sample,
                                              hi_sample))

    def _commit_rsp_samples_all(self) -> np.ndarray:
        """All confirmed-commit effect RSP samples (sorted, unique) for the whole capture —
        the viewport-independent basis for :meth:`commit_column_samples`: the Row Sync Point
        of the row holding each commit's effect sample, where that row opens at or before it.
        Built lazily and cached; invalidated on re-decode."""
        cached = getattr(self, "_commit_rsp_cache", None)
        if cached is not None:
            return cached
        clock = self.row_clock
        out = set()
        for cmd in self._config_commands():        # commits are in the small config list
            if not commit_takes_effect(cmd):
                continue
            eff = int(self._effective_commit_sample(cmd))    # SSP for sync-point commits
            row = int(clock.row_of(eff))
            rsp = int(clock.row_sync(row))
            if row in clock.rows and rsp <= eff:
                out.add(rsp)
        self._commit_rsp_cache = np.asarray(sorted(out), dtype=np.uint64)
        return self._commit_rsp_cache

    def _port_marks_sorted(self) -> Dict[str, np.ndarray]:
        """Per-value read spans (device, dp, start_sample, end_sample) sorted by
        start_sample — the index behind :meth:`port_sample_marks`. Built lazily
        from the decoded audio columns and invalidated on re-decode."""
        cache = self._mark_cache
        if cache is None:
            c = self._audio_cols
            st = np.asarray(c["start_sample"], dtype=np.int64)
            order = np.argsort(st, kind="stable")
            cache = {
                "start": st[order],
                "end": np.asarray(c["end_sample"], dtype=np.int64)[order],
                "device": np.asarray(c["device"], dtype=np.int32)[order],
                "dp": np.asarray(c["dp"], dtype=np.int32)[order],
                "channel": np.asarray(c["channel"], dtype=np.int32)[order],
                "value": np.asarray(c["value"], dtype=np.uint32)[order],
                "sample_size": np.asarray(c["sample_size"], dtype=np.int32)[order],
                "index": np.asarray(c["index"], dtype=np.uint64)[order],
            }
            # Precompute the signed decimal value once (it only depends on the decoded
            # audio).
            cache["signed"] = self._signed(cache["value"], cache["sample_size"])
            # Widest value span (marks are sorted by start; a value can only straddle
            # `lo` if its start is within max_span of it) — lets port_sample_marks back
            # up exactly instead of by a fixed count that a long interval could exceed.
            spans = cache["end"] - cache["start"]
            cache["max_span"] = int(spans.max()) if spans.size else 0
            self._mark_cache = cache
        return cache

    def bus_row_for_sample(self, sample: int) -> int:
        """The SWI3S bus row covering `sample`, on the same continuous scale as the command
        table / symbol viewer (row_clock.row_of). A sample on a Row Sync Point belongs to the
        row it opens, so a commit point or command anchored at its RSP maps back to its own
        row."""
        return int(self.row_clock.row_of(int(sample)))

    def bus_rows_for_samples(self, samples: np.ndarray) -> np.ndarray:
        """Vectorised :meth:`bus_row_for_sample` for an array of samples — used to row-number
        a whole window at once. A forwarded clock's edge belongs to the UI it closes, where an
        audio bit is latched, so the last column's bit (on the next row's RSP edge) stays in
        its row."""
        s = np.asarray(samples, dtype=np.int64)
        if s.size == 0:
            return np.zeros(0, dtype=np.int64)
        return np.asarray(self.row_clock.row_of(np.maximum(s, 0), closing=True),
                          dtype=np.int64)

    @staticmethod
    def _signed(values: np.ndarray, bits: np.ndarray) -> np.ndarray:
        """Signed (two's-complement) interpretation of `values` given per-element
        `bits`; a 1-bit value is a PDM density code mapped {0,1}->{-1,+1}."""
        v = np.asarray(values, dtype=np.int64)
        b = np.asarray(bits, dtype=np.int64)
        half = np.where(b > 0, 1 << np.maximum(b - 1, 0), 1)
        full = 1 << np.maximum(b, 1)
        signed = np.where(v >= half, v - full, v)
        return np.where(b <= 1, v * 2 - 1, signed)     # PDM: {0,1}->{-1,+1}

    def _filtered_positions(self, ports=None, channels=None, value_pred=None):
        """(m, base): the start-sorted marks dict and an int64 array of the positions
        into it that pass the filters — or base=None when no filter is active (positions
        are the full 0..N-1). Filters are vectorised over the whole capture.

        Memoized on the normalized (hashable) filter tuple: the Samples pane calls this
        (via sample_marks_total / sample_position_of / samples_by_position) up to 4x per
        cursor move with the SAME filters. Invalidated whenever `_mark_cache` is
        (re-decode; see _refresh_audio)."""
        key = self._filter_key(ports, channels, value_pred)
        cache = self._filtered_cache
        if cache is not None and cache[0] == key:
            return cache[1]
        m = self._port_marks_sorted()
        st = m["start"]
        if st.size == 0:
            result = (m, np.zeros(0, dtype=np.int64))
        elif not ports and not channels and not value_pred:
            result = (m, None)
        else:
            keep = np.ones(st.size, dtype=bool)
            if ports:
                want = {(int(d), int(p)) for d, p in ports}
                key_arr = (m["device"].astype(np.int64) << 16) | (m["dp"].astype(np.int64) & 0xFFFF)
                wantkey = np.array(sorted((d << 16) | (p & 0xFFFF) for d, p in want), dtype=np.int64)
                keep &= np.isin(key_arr, wantkey)
            if channels:
                want_ch = np.array(sorted({int(c) for c in channels}), dtype=np.int64)
                keep &= np.isin(m["channel"].astype(np.int64), want_ch)
            if value_pred:
                op, thr = value_pred
                keep &= self._VALUE_OPS[str(op)](m["signed"], int(thr))
            result = (m, np.flatnonzero(keep))
        self._filtered_cache = (key, result)
        return result

    @staticmethod
    def _filter_key(ports, channels, value_pred):
        """Normalize (ports, channels, value_pred) to a hashable, order-independent
        key for the `_filtered_positions` memo. A value_pred operator other than the
        _VALUE_OPS keys raises ValueError."""
        p = tuple(sorted((int(d), int(p)) for d, p in ports)) if ports else None
        c = tuple(sorted(int(x) for x in channels)) if channels else None
        v = (str(value_pred[0]), int(value_pred[1])) if value_pred else None
        if v is not None and v[0] not in Session._VALUE_OPS:
            raise ValueError(f"value_pred: {v[0]!r} is not one of "
                             f"{', '.join(Session._VALUE_OPS)}")
        return (p, c, v)

    # The value filter's comparisons of a sample's signed value with the threshold.
    _VALUE_OPS = {"<=": operator.le, "<": operator.lt, "==": operator.eq,
                  "!=": operator.ne, ">=": operator.ge, ">": operator.gt}

    def _marks_rows(self, m, sel) -> List[dict]:
        """Build row dicts for `sel` (positions into the start-sorted marks)."""
        sel = np.asarray(sel, dtype=np.int64)
        if sel.size == 0:
            return []
        starts = m["start"][sel]
        rows = self.bus_rows_for_samples(starts)
        signed = m["signed"][sel]
        dev, dp, ch = m["device"][sel], m["dp"][sel], m["channel"][sel]
        val, ss, ix = m["value"][sel], m["sample_size"][sel], m["index"][sel]
        # Convert each column to a Python list ONCE (.tolist() also yields native ints, so
        # no per-row int() cast) instead of scalar-indexing a NumPy array per row.
        dev, dp, ch = dev.tolist(), dp.tolist(), ch.tolist()
        val, ss, ix = val.tolist(), ss.tolist(), ix.tolist()
        starts, rows, signed = starts.tolist(), rows.tolist(), signed.tolist()
        return [{"device": dev[i], "dp": dp[i], "channel": ch[i],
                 "value": val[i], "sample_size": ss[i], "index": ix[i],
                 "start_sample": starts[i], "row": rows[i],
                 "signed": signed[i]}
                for i in range(sel.size)]

    def sample_marks_total(self, ports=None, channels=None, value_pred=None) -> int:
        """Total decoded-sample count matching the filters (the full scrollable extent)."""
        m, base = self._filtered_positions(ports, channels, value_pred)
        return int(m["start"].size if base is None else base.size)

    def sample_position_of(self, sample: int, ports=None, channels=None,
                           value_pred=None) -> int:
        """Position (row index) of `sample` within the filtered, start-sorted samples."""
        m, base = self._filtered_positions(ports, channels, value_pred)
        st = m["start"]
        if st.size == 0 or (base is not None and base.size == 0):
            return 0
        return self._filtered_index(st, base, sample)

    @staticmethod
    def _filtered_index(st: np.ndarray, base: Optional[np.ndarray], sample: int) -> int:
        """The position of `sample` among the starts `st[base]` (all of `st` when `base` is
        None), as `np.searchsorted` on them gives it: `st` is sorted and `base` ascending, so
        it is the count of `base` below `st`'s own position, with no filtered copy made."""
        k = int(np.searchsorted(st, int(sample)))
        return k if base is None else int(np.searchsorted(base, k))

    def samples_by_position(self, lo: int, hi: int, ports=None, channels=None,
                            value_pred=None) -> List[dict]:
        """Decoded samples for filtered row positions [lo, hi) — the slice primitive the
        Samples pane uses to lazily extend its window when scrolled to either end."""
        m, base = self._filtered_positions(ports, channels, value_pred)
        n = m["start"].size if base is None else base.size
        lo = max(0, int(lo))
        hi = min(int(n), int(hi))
        if hi <= lo:
            return []
        sel = np.arange(lo, hi) if base is None else base[lo:hi]
        return self._marks_rows(m, sel)

    def samples_around(self, sample: int, half_window: int = 400,
                       ports=None, channels=None, value_pred=None) -> List[dict]:
        """Decoded audio samples near `sample` (windowed for scalability), sorted by
        their MSB position. Each dict has device, dp, channel, value, sample_size,
        index, start_sample, row (MSB bus row) and signed (signed decimal value).

        Optional filters (applied vectorised over the whole capture, so navigation
        stays cheap): `ports` = iterable of (device, dp) to keep; `channels` =
        iterable of channel numbers to keep; `value_pred` = (op, threshold) applied
        to the signed decimal value, op in {'<=','<','==','!=','>=','>'}. Clicking a
        row seeks to start_sample."""
        m, base = self._filtered_positions(ports, channels, value_pred)
        st = m["start"]
        if st.size == 0 or (base is not None and base.size == 0):
            return []
        c = self._filtered_index(st, base, sample)
        if base is None:
            sel = np.arange(max(0, c - half_window), min(st.size, c + half_window))
        else:
            sel = base[max(0, c - half_window):min(base.size, c + half_window)]
        return self._marks_rows(m, sel)

    def port_sample_marks(self, lo_sample: int, hi_sample: int,
                          max_marks: int = 4000) -> Dict[str, np.ndarray]:
        """Read markers for the **active data ports** whose decoded values overlap
        [lo_sample, hi_sample): start < hi and end >= lo.

        Unlike the per-UI clock grid, this reflects only the ports that actually
        transported audio: each decoded value carries the (device, dp, channel)
        that read it and the sample span [start_sample, end_sample] over which its
        bits were latched — start_sample being the beginning of that sample
        interval. The caller lanes/colours each by (device, dp, channel). Returns
        parallel arrays `start, end, device, dp, channel`; empty when the window
        holds more than `max_marks` values (too dense — the caller hides them and
        lets the user zoom in)."""
        empty = {"start": np.zeros(0, np.int64), "end": np.zeros(0, np.int64),
                 "device": np.zeros(0, np.int32), "dp": np.zeros(0, np.int32),
                 "channel": np.zeros(0, np.int32)}
        m = self._port_marks_sorted()
        st = m["start"]
        if st.size == 0:
            return empty
        lo, hi = window_bound(lo_sample), window_bound(hi_sample)
        if hi <= lo:                                            # an empty window
            return empty
        hi_idx = int(_searchsorted(st, hi, side="left"))        # start < hi
        # Back up to the first mark that could still straddle `lo`: any value with
        # start < lo - max_span has already ended before lo. Exact (a fixed backup
        # count could miss a value with a very long sample interval).
        a = int(_searchsorted(st, lo - m["max_span"], side="left"))
        end = m["end"][a:hi_idx]
        keep = np.flatnonzero(end >= lo)                        # overlaps the window
        if keep.size == 0 or keep.size > max_marks:
            return empty
        return {"start": m["start"][a:hi_idx][keep], "end": end[keep],
                "device": m["device"][a:hi_idx][keep], "dp": m["dp"][a:hi_idx][keep],
                "channel": m["channel"][a:hi_idx][keep]}

    def port_bit_marks(self, lo_sample: int, hi_sample: int,
                       max_marks: int = 8000) -> Dict[str, np.ndarray]:
        """Per-data-bit sample points for the active data ports within
        [lo_sample, hi_sample).

        Each record is the sample at which one data bit was latched, with the (device, dp,
        channel) that read it and `is_start` set on the MSB — the bit that begins that
        sample's interval. This is what shows *which* edges are bit samples (vs the value's
        start/end span from :meth:`port_sample_marks`).

        Decoded ON DEMAND for exactly the UIs whose bit is read inside the window
        (row_clock.uis_covering): the C++ core restores the nearest transport-phase checkpoint
        recorded during the initial decode and ticks the schedule across those UIs (see
        Decoder::bitSamplesInWindow) — so enabling the overlay and navigating are cheap
        and every region (however far into the capture) resolves. Returns parallel arrays
        `sample, device, dp, channel, is_start`; empty when the window holds more than
        `max_marks` bits (too dense — the caller hides them and lets the user zoom in)."""
        empty = {"sample": np.zeros(0, np.int64), "device": np.zeros(0, np.int32),
                 "dp": np.zeros(0, np.int32), "channel": np.zeros(0, np.int32),
                 "is_start": np.zeros(0, np.uint8)}
        u0, u1 = self.row_clock.uis_covering(lo_sample, hi_sample)
        if u1 <= u0:
            return empty
        b = self.decoder.bit_samples_window(u0, u1 - 1)
        s = np.asarray(b["sample"], dtype=np.int64)
        if s.size == 0 or s.size > max_marks:
            return empty
        # Bits come out in tick (ascending-UI) order == ascending sample; sort defensively
        # so multi-port interleaving at a shared UI stays sample-ordered for the overlay.
        order = np.argsort(s, kind="stable")
        return {"sample": s[order],
                "device": np.asarray(b["device"], dtype=np.int32)[order],
                "dp": np.asarray(b["dp"], dtype=np.int32)[order],
                "channel": np.asarray(b["channel"], dtype=np.int32)[order],
                "is_start": np.asarray(b["is_start"], dtype=np.uint8)[order]}

    def _symbol_start_ui(self, row: int, dlv: bool) -> int:
        """The UI a symbol decode starts at to frame bus `row`: its Column 0, the UI
        decode_symbols counts columns from. A DLV window read seeks the shared source, which
        needs a start past UI 0, so row 0 of a DLV decode starts at row 1 (row 0 carries only
        Sync/CDS framing)."""
        ui = int(self.row_clock.ui_of_row(row))
        return int(self.row_clock.ui_of_row(row + 1)) if dlv and ui <= 0 else ui

    def _hub_depth_list(self) -> List[int]:
        """Device i's hub depth at index i, for decode_symbols: the symbol pane frames a
        hub-delayed response token as the decode's command parser does."""
        return [int(self.hub_depths.get(d, 0)) for d in range(12)]   # Devices 0..11

    def symbols(self, max_symbols: int = 1024, start_ui: int = 0) -> List[dict]:
        """Re-decode the CDS into classified 8b/10b symbols (fresh source), framed with the
        session's hub depths as the decode frames them.

        Decodes the FIRST segment with that segment's column count (not the final one), so
        the start of a multi-config capture frames correctly, from the Column 0 of the row
        holding `start_ui` (the segment's first row with none). Rows match the streaming
        decoder (the segment's anchor UI + row base). The decode ends at the next segment's
        anchor UI, as symbols_around's does, so no symbol is framed with the first segment's
        column count past it.
        """
        clock = self.row_clock
        seg = clock.segments[0]
        src, dlv, cds = self._symbol_source(seg)
        if not self.segments:
            return swi3score.decode_symbols(src, self.column_count, max_symbols, max(0, start_ui),
                                            2 ** 64 - 1, 0, 0, dlv, cds,
                                            hub_depths=self._hub_depth_list())
        row = max(seg.row_base, int(clock.row_of_ui(start_ui))) if start_ui else seg.row_base
        nxt = clock.segment_after(seg)
        return swi3score.decode_symbols(src, seg.columns, max_symbols,
                                        self._symbol_start_ui(row, dlv), seg.start_ui,
                                        seg.row_base, nxt.start_ui if nxt else 0, dlv, cds,
                                        hub_depths=self._hub_depth_list())

    def symbols_around(self, sample: int, max_symbols: int = 1024) -> List[dict]:
        """Symbols at/just before the row containing `sample`, framed with the column count
        of the segment that covers `sample` and numbered on the same continuous bus-row scale
        as the command table.

        The window starts a margin of rows BEFORE the target row (about half the window), so
        selecting a command JUMPS to its comma (an SPM comma sits ~10 rows before the
        start_sample the parser reports) and keeps the earlier symbols in the buffer for the
        user to scroll back to.

        The decode is capped at the NEXT segment's anchor UI so a seek into the tail of a
        segment can't run this segment's framing into the next region's different width."""
        if not self.segments:
            return self.symbols(max_symbols)
        clock = self.row_clock
        seg = clock.segment_of(int(sample))
        backup_rows = max(24, max_symbols // 2)
        row = max(seg.row_base, int(clock.row_of(int(sample))) - backup_rows)
        nxt = clock.segment_after(seg)
        src, dlv, cds = self._symbol_source(seg)
        return swi3score.decode_symbols(src, max(2, seg.columns), max_symbols,
                                        self._symbol_start_ui(row, dlv), seg.start_ui,
                                        seg.row_base, nxt.start_ui if nxt else 0, dlv, cds,
                                        hub_depths=self._hub_depth_list())

    def symbols_before(self, sample: int, max_symbols: int = 512) -> List[dict]:
        """The nearest chunk of CDS symbols BEFORE `sample` — for decode-on-scroll
        back-history in the symbol pane. Decoded with the framing of the section covering
        that region (on the continuous bus-row scale), so repeated calls walk backward chunk
        by chunk, crossing config-section boundaries (each with its own column count).
        Returns [] only at the capture start (nothing earlier).

        A window of ROWS ending at the anchor's UI is walked backward until it decodes to
        symbols. Realistic captures idle the CDS between the Manager's periodic keep-alive
        Pings ({ASW2601}), so the rows immediately before a Ping can be pure idle with no
        symbols — that is NOT the start, so skip the idle gap and keep looking rather than
        dead-ending. The window spans several Ping intervals, so the previous symbols are
        normally found in one step."""
        anchor = int(sample)
        clock = self.row_clock
        end_ui = int(clock.ui_of(anchor))
        if end_ui <= 1 or not self.segments:
            return []
        # Rows per window: wide enough to comfortably span an idle Ping interval so a
        # single step lands on the previous symbols in the common case (~10 rows/symbol
        # when the CDS is dense, so max_symbols*10 also yields ~max_symbols there).
        win_rows = max(4096, max_symbols * 10)
        seg: Optional[Segment] = clock.segment_of(max(0, anchor - 1))
        for _ in range(4096):
            if seg is None:
                break
            rows_end = int(clock.row_of_ui(end_ui)) - seg.row_base     # window end, in rows
            k = max(0, rows_end - win_rows)
            if rows_end > 0:
                src, dlv, cds = self._symbol_source(seg)
                start_ui = self._symbol_start_ui(seg.row_base + k, dlv)
                syms = swi3score.decode_symbols(src, max(2, seg.columns), max_symbols + 64,
                                                start_ui, seg.start_ui, seg.row_base, end_ui,
                                                dlv, cds, hub_depths=self._hub_depth_list())
                syms = [s for s in syms if int(s.get("start_sample", 0)) < anchor]
                if syms:
                    return syms
                if k > 0:                       # idle window: step it further back
                    end_ui = start_ui
                    continue
            # Before this section's rows: the previous section, up to this one's anchor.
            end_ui = seg.start_ui
            seg = clock.segments[seg.index - 1] if seg.index > 0 else None
        return []

    def register_files_at(self, sample: Optional[int]) -> Dict[int, DeviceRegisterFile]:
        """Per-device register state as-of `sample` (None = whole capture).

        Register VALUES and provenance come from the SAME C++ decode authority the
        grid and audio use (swi3score.registers_from_commands), so there is one notion
        of the decoded config — not a parallel Python replay. Writes/commits, bus reads
        (READ provenance), and section-scoped what-if overrides (UI provenance) are all
        folded into that one model; reads reveal live values in the map without
        perturbing the grid/audio config."""
        if sample is None:
            return self.register_files
        # The register replay is precomputed once (in effective order) and sliced by
        # bisect per cursor move — mirroring the grid path (_grid_replay_in_effect) —
        # instead of rebuilding the whole replay from the in-effect commands every move.
        reg_replay, reg_eff = self._reg_replay_sorted()
        reset = self._replay_start(sample)                              # a bus reset since?
        lo = bisect.bisect_left(reg_eff, reset)
        hi = bisect.bisect_right(reg_eff, int(sample))
        start, at = self._reg_checkpoint(reg_replay, lo, hi)
        seg = self.row_clock.segment_of(int(sample))
        # Between a later Cold Start's Bus Reset and its restart the decode is still in the
        # old section, but the bus was reset: that section's what-ifs do not apply.
        stale = bool(reset and self.segments and seg.start_sample < reset)
        return self._build_register_files_from_replay(reg_replay[at:hi],
                                                      None if stale else seg.index, start=start)

    #: Register-replay entries between two register checkpoints (`_reg_checkpoint`).
    REG_CHECKPOINT_EVERY = 512

    def _reg_checkpoint(self, reg_replay: List[dict], lo: int, hi: int) -> Tuple[list, int]:
        """(snapshot, at): the register state after `reg_replay[lo:at]`, replayed from the
        reset state with no overrides (swi3score.registers_from_commands), for the latest
        checkpoint `at` = lo + k * REG_CHECKPOINT_EVERY at or before `hi`; ([], lo) before
        the first. The checkpoint log is kept per replay start `lo` (the replay restarts at
        each later Cold Start's Bus Reset), built forward on demand, each checkpoint from
        the one before, and rebuilt when the register replay changes, so register state at a
        cursor replays at most REG_CHECKPOINT_EVERY entries after its checkpoint."""
        every = max(1, int(self.REG_CHECKPOINT_EVERY))
        log = self.__dict__.get("_reg_checkpoints")
        if log is None or log[0] is not reg_replay or log[1] != every:
            by_start: Dict[int, List[list]] = {}
            log = self._reg_checkpoints = (reg_replay, every, by_start)
        snaps = log[2].get(lo, [[]])
        k = (hi - lo) // every
        if len(snaps) <= k:
            snaps = list(snaps)                  # extended aside, then installed whole
            while len(snaps) <= k:
                j = len(snaps)
                chunk = reg_replay[lo + (j - 1) * every:lo + j * every]
                snaps.append(self._registers_snapshot(chunk, [], start=snaps[-1]))
            log[2][lo] = snaps
        return snaps[k], lo + k * every

    @staticmethod
    def _reg_replay_entry(c):
        """The C++ register-model replay dict for one config command — a write, a commit,
        or a read (reads reveal live values without perturbing the grid/audio config) — or
        None if the command isn't register-relevant."""
        if c.get("command") == "WriteA32" and c.get("crc_valid") and c.get("has_address"):
            return {"is_write": True, "device_mask": int(c.get("device_mask", 0)),
                    "address": int(c.get("address", 0)), "data": bytes(c.get("data", b""))}
        if c.get("is_commit"):
            # A commit that does not take effect replays as unconfirmed.
            return {"is_commit": True,
                    "commit_confirmed": commit_takes_effect(c),
                    "group_mask": int(c.get("group_mask", 0)),
                    "device_mask": int(c.get("device_mask", 0))}
        if (c.get("has_read_data") and c.get("read_data_crc_valid") and c.get("has_address")):
            return {"is_read": True, "device_mask": int(c.get("device_mask", 0)),
                    "address": int(c.get("address", 0)),
                    "data": bytes(c.get("read_data") or b"")}
        return None

    def _reg_replay_sorted(self):
        """(reg_replay, reg_eff): the per-command register-replay dicts in effective-sample
        order, with their parallel effective samples, cached — the register-view counterpart
        of _effective_sorted's grid replay. register_files_at bisects reg_eff and slices
        reg_replay, so a cursor move is a slice not an O(prefix) rebuild. Invalidated on
        re-decode (alongside _eff_sorted)."""
        cache = getattr(self, "_reg_replay_cache", None)
        if cache is None:
            eff, cmds, _r, _re = self._effective_sorted()
            reg_replay, reg_eff = [], []
            for e, c in zip(eff, cmds):
                entry = self._reg_replay_entry(c)
                if entry is not None:
                    reg_replay.append(entry)
                    reg_eff.append(e)
            cache = (reg_replay, reg_eff)
            self._reg_replay_cache = cache
        return cache

    def _build_register_files(self, cmds, section: Optional[int]
                              ) -> Dict[int, DeviceRegisterFile]:
        """Build per-device files for an arbitrary config-command list (whole-capture
        init / re-decode). Builds the replay then delegates; the per-cursor
        register_files_at uses the cached sliced replay via _build_register_files_from_replay."""
        replay = [r for c in cmds if (r := self._reg_replay_entry(c)) is not None]
        return self._build_register_files_from_replay(replay, section)

    @staticmethod
    def _registers_snapshot(replay: List[dict], overrides: List[Tuple[int, int, int]],
                            start: Optional[list] = None) -> list:
        """swi3score.registers_from_commands for `replay`, from the register state `start`
        (a snapshot this returned with no overrides; None or [] = the reset state): each
        confirmed Commit promotes the devices its device mask selects, none when the mask is
        0 (Section 8.1.1.5.1, Table 74), as register_history and
        model.registers.apply_commands do."""
        return swi3score.registers_from_commands(replay, register_overrides=overrides,
                                                 start=start or [])

    def bus_reset_samples(self) -> List[int]:
        """The samples where each later Cold Start's Bus Reset begins, ascending: the
        points the register replay restarts from (`_replay_start`)."""
        return list(getattr(self, "_replay_resets", []))

    def _build_register_files_from_replay(self, replay, section: Optional[int],
                                          start: Optional[list] = None
                                          ) -> Dict[int, DeviceRegisterFile]:
        """Build per-device files from the C++ register authority for a prebuilt `replay`
        (write/commit/read dicts). Register VALUES and their provenance (written vs read)
        come from the one C++ model — writes/commits, reads, and the section's what-if
        overrides all folded in there (reads reveal live values in the map without
        perturbing the grid/audio config). `section` = the config-section index to
        scope overrides to (None = whole capture: no overrides). `start` is the register
        state the replay continues from (`_reg_checkpoint`; None = the reset state)."""
        overrides = self._section_overrides(section) if section is not None else []
        # Map each override to the (device, base) it forces and the RANK it edits, so we
        # colour ONLY that rank UI: a _NEXT edit doesn't touch _CURR and vice-versa. The
        # C++ snapshot is keyed by the _NEXT-base address; a _CURR alias maps down to it.
        ov_next, ov_curr = set(), set()
        for (sect, d, a), _ in self.register_overrides.items():
            if sect != section:                           # the region CSV's are not UI
                continue
            res = self.register_map.resolve(a)
            if res is not None and res.register.dual_ranked and res.rank == "CURR":
                sp = res.register
                delta = (sp.curr_offset - sp.offset) if sp.curr_offset is not None else 0x40
                ov_curr.add((d, a - delta))
            elif res is not None and res.register.dual_ranked:
                ov_next.add((d, a))                       # _NEXT-base rank
            else:
                ov_curr.add((d, a))                       # single-ranked: its one bank is _CURR
        # The section's config CSV is a baseline: CSV provenance, under any what-if (the same
        # address in ov_* wins as UI). Which one is the section's configuration source
        # (_section_source; the last section's for the whole capture).
        source = self._section_source(section)
        region = (self._csv_section_cfg.get(section)
                  if section is not None and source == "region" else None)
        csv_bases = region.written if region is not None else set()
        override_bases = ov_next | ov_curr
        snap = self._registers_snapshot(replay, overrides, start)

        files: Dict[int, DeviceRegisterFile] = {}

        def file_for(dev: int) -> DeviceRegisterFile:
            f = files.get(dev)
            if f is None:
                f = files[dev] = DeviceRegisterFile(self.register_map, dev,
                                                    self.peripheral_maps.get(dev))
            return f

        # C++ Source tag -> display Provenance; a what-if override wins as UI.
        src_prov = {1: Provenance.WRITTEN, 2: Provenance.READ}
        # CSV-import baseline (Provenance.CSV) of a section running the whole-capture CSV's
        # ports: seed UNDERNEATH the snooped writes/reads so a post-commit capture (nothing
        # on the wire) shows the CSV config, while any real bus write/read re-seeds the same
        # address below and wins.
        for dev, addr, cur, has_cur, _cs, nxt, has_next, _ns in (
                self._csv_snap if source == "whole" else []):
            if (dev, addr) in override_bases:
                continue
            file_for(dev).seed(addr, cur, bool(has_cur), Provenance.CSV,
                               nxt, bool(has_next), Provenance.CSV)
        for dev, addr, cur, has_cur, cur_src, nxt, has_next, next_src in snap:
            in_csv = (dev, addr) in csv_bases
            cur_p = (Provenance.UI if (dev, addr) in ov_curr
                     else Provenance.CSV if in_csv
                     else src_prov.get(int(cur_src), Provenance.WRITTEN))
            next_p = (Provenance.UI if (dev, addr) in ov_next
                      else Provenance.CSV if in_csv
                      else src_prov.get(int(next_src), Provenance.WRITTEN))
            file_for(dev).seed(addr, cur, bool(has_cur), cur_p, nxt, bool(has_next), next_p)
        return files

    def set_register_override(self, section_index: int, device: int, address: int,
                              value: int) -> None:
        """Debug what-if: force (device, address) to `value` for config section
        `section_index`. Re-decodes so the Bus Grid, Register Map AND audio all
        reflect it (Provenance.UI in the map). Section-scoped — see register_overrides.
        Each argument is read in its DECODE_INPUT_DOMAINS range (`_checked_override`); one
        outside raises ValueError naming it, and nothing changes."""
        key, v = self._checked_override((section_index, device, address), value)
        with self._undone_on_failure():
            self.register_overrides[key] = v
            self._redecode()

    @staticmethod
    def _checked_override(key, value) -> Tuple[Tuple[int, int, int], int]:
        """((section, device, address), value) of a what-if, each a whole number in its
        DECODE_INPUT_DOMAINS range (`untrusted.checked_whole`), as a reopen reads it."""
        if not isinstance(key, (tuple, list)) or len(key) != 3:
            raise ValueError(f"register override key {untrusted.shown(key)} is not "
                             f"(section, device, address)")
        sect, dev, addr = (untrusted.checked_whole(k, *DECODE_INPUT_DOMAINS[f], f)
                           for k, f in zip(key, ("section", "device", "address")))
        return (sect, dev, addr), untrusted.checked_whole(value, *DECODE_INPUT_DOMAINS["value"],
                                                          "value")

    # ---- Bus Grid label fields (pure display; no decode effect) ----
    #: Visualizer default: Channel|Bit (DisplayField.CHANNEL | DisplayField.BIT).
    DEFAULT_LABEL_FIELDS = 6

    @staticmethod
    def _load_label_fields(raw, dropped: Optional[List[str]] = None
                           ) -> Dict[Tuple[int, int], int]:
        """Parse persisted label fields. Keys round-trip through JSON as "dev.dp"
        strings (a JSON object can't hold a tuple key). An entry whose key does not parse,
        or whose value is not an integer 0..7 (a fraction included), is dropped rather than
        raising — a hand-edited or older workspace must still open, just without that
        port's preference — and, given `dropped`, listed there."""
        out: Dict[Tuple[int, int], int] = {}
        for k, v in dict(raw or {}).items():
            try:
                dev, dp = str(k).split(".")
                if isinstance(v, float) and not v.is_integer():
                    raise ValueError(v)
                fields = int(v)
                if not 0 <= fields <= 7:
                    raise ValueError(v)
                out[(int(dev), int(dp))] = fields
            except _BAD_ENTRY:
                if dropped is not None:
                    dropped.append(repr(k))
        return out

    @staticmethod
    def _load_int_map(raw, dropped: Optional[List[str]] = None, value=int) -> dict:
        """Parse a persisted map keyed by config section index (integers 0.._MAX_SECTION,
        strings in JSON) with `value`(v) values; an entry whose key is not such an integer,
        or whose value `value` refuses (for int, also a fraction or one outside the core's
        32-bit range), is dropped and, given `dropped`, listed there."""
        out: dict = {}
        for k, v in dict(raw or {}).items():
            try:
                if value is int and isinstance(v, float) and not v.is_integer():
                    raise ValueError(v)
                if isinstance(k, float) and not k.is_integer():
                    raise ValueError(k)
                key, got = int(k), value(v)
                if not 0 <= key <= _MAX_SECTION:
                    raise ValueError(k)
                if value is int and not -2 ** 31 <= got <= _MAX_SECTION:
                    raise ValueError(v)
                out[key] = got
            except _BAD_ENTRY:
                if dropped is not None:
                    dropped.append(repr(k))
        return out

    def _warn_dropped_entries(self, dropped: Dict[str, List[str]]) -> None:
        """One import note per source-descriptor field with entries a loader left out."""
        warn_dropped_entries(self.source_label(), dropped)

    def set_label_fields(self, device: int, dp: int, fields: int) -> None:
        """Set the Bus Grid label fields for one data port (1=Sample, 2=Channel,
        4=Bit, OR-ed). Display only — the caller re-renders; there is no re-decode."""
        self.label_fields[(int(device), int(dp))] = int(fields) & 7
        self._store_label_fields()

    def label_fields_for(self, device: int, dp: int) -> int:
        """Label fields for a port, falling back to the Visualizer default."""
        return int(self.label_fields.get((int(device), int(dp)),
                                         self.DEFAULT_LABEL_FIELDS))

    def dp_display_map(self) -> Dict[Tuple[int, int], dict]:
        """`dp_display` for GridView.set_cells — {(device, dp): {"display_fields": n}}.
        Only ports that differ from the default are stored, so an untouched session
        passes an empty map and the renderer keeps its own default."""
        out: Dict[Tuple[int, int], dict] = {k: {"display_fields": v}
                                            for k, v in self.label_fields.items()}
        for k, name in self.dp_names.items():           # the grid's colour key shows it
            out.setdefault(k, {})["name"] = name
        return out

    # ---- data-port names (pure display) ----
    @staticmethod
    def _load_dp_names(raw, dropped: Optional[List[str]] = None
                       ) -> Dict[Tuple[int, int], str]:
        """Parse persisted names ("dev.dp" keys, as for the label fields); a blank entry
        is dropped, and an unparseable one or one whose name is not text (a null, a number,
        a list) is dropped and, given `dropped`, listed there."""
        out: Dict[Tuple[int, int], str] = {}
        for k, v in dict(raw or {}).items():
            try:
                dev, dp = str(k).split(".")
                if not isinstance(v, str):
                    raise ValueError(v)
                name = v.strip()
                if name:
                    out[(int(dev), int(dp))] = name
            except _BAD_ENTRY:
                if dropped is not None:
                    dropped.append(repr(k))
        return out

    def set_dp_name(self, device: int, dp: int, name: str) -> None:
        """Name a data port, or clear its name with "". Display only: the caller
        relabels the panes; there is no re-decode."""
        key = (int(device), int(dp))
        name = str(name or "").strip()
        if name:
            self.dp_names[key] = name
        else:
            self.dp_names.pop(key, None)
        self._store_dp_names()

    # ---- config-region names (pure display) ----
    @staticmethod
    def _load_region_names(raw, dropped: Optional[List[str]] = None) -> Dict[int, str]:
        """Parse persisted region names (section-index keys); a blank entry is dropped,
        and an unparseable one or one whose name is not text (a null, a number, a list) is
        dropped and, given `dropped`, listed there."""
        out: Dict[int, str] = {}
        for k, v in dict(raw or {}).items():
            try:
                if not isinstance(v, str):
                    raise ValueError(v)
                name = v.strip()
                if name:
                    out[int(k)] = name
            except _BAD_ENTRY:
                if dropped is not None:
                    dropped.append(repr(k))
        return out

    def set_region_name(self, section: int, name: str) -> None:
        """Name config region `section` (an index into segments), or clear it with "".
        Display only: no re-decode. Like a region pin it follows the index, so a re-decode
        that changes which regions exist can move it to another."""
        name = str(name or "").strip()
        if name:
            self.region_names[int(section)] = name
        else:
            self.region_names.pop(int(section), None)
        self._store_region_names()

    def region_numbers(self) -> List[Optional[int]]:
        """Per segment index, the region's number among the segments of its column count,
        counted from 1 over the whole capture, or None when no other segment has that
        count. A user's region name does not change the numbering."""
        counts = [int(s.get("column_count", 0)) for s in self.segments]
        seen: Dict[int, int] = {}
        out: List[Optional[int]] = []
        for c in counts:
            seen[c] = seen.get(c, 0) + 1
            out.append(seen[c] if counts.count(c) > 1 else None)
        return out

    def region_label(self, section: int, user: bool = True) -> str:
        """Config region `section`'s display name: the user's name for it (unless `user` is
        False), else its column count ("16-col"), numbered when the count repeats
        ("16-col 2")."""
        section = int(section)
        if user and section in self.region_names:
            return self.region_names[section]
        if not 0 <= section < len(self.segments):
            return f"Region {section + 1}"
        k = self.region_numbers()[section]
        cols = int(self.segments[section].get("column_count", 0))
        return f"{cols}-col" if k is None else f"{cols}-col {k}"

    def _store_region_names(self) -> None:
        if self.region_names:
            self.source["region_names"] = {str(k): v for k, v in sorted(self.region_names.items())}
        else:
            self.source.pop("region_names", None)

    def _store_dp_names(self) -> None:
        if self.dp_names:
            self.source["dp_names"] = {f"{d}.{p}": n for (d, p), n in sorted(self.dp_names.items())}
        else:
            self.source.pop("dp_names", None)

    def _store_label_fields(self) -> None:
        """Mirror label fields into the source descriptor (workspace persistence).
        Entries equal to the default are dropped so a workspace only records real
        choices — and so changing the default later doesn't leave ports pinned to
        the old one."""
        keep = {f"{d}.{p}": int(v) for (d, p), v in sorted(self.label_fields.items())
                if int(v) != self.DEFAULT_LABEL_FIELDS}
        if keep:
            self.source["label_fields"] = keep
        else:
            self.source.pop("label_fields", None)

    def clear_register_overrides(self) -> None:
        if not self.register_overrides:
            return
        with self._undone_on_failure():
            self.register_overrides.clear()
            self._redecode()

    # ---- region-scoped forced column count ----
    def force_column_count_at(self, sample: Optional[int], columns: int) -> int:
        """Pin the bus column count for the config region containing `sample`
        (`force_column_count_in`), and return the section index affected.

        Per-region: a capture that reconfigures mid-stream has several real widths, so
        only the region under the cursor is pinned and the rest decode as the wire says.

        The section index is resolved from the CURRENT segments, before the re-decode:
        a pin changes framing *within* a region, but re-detected framing can also move
        which regions exist, and re-deriving the index afterwards would let the pin walk
        to a different region on each call."""
        sect = self.segment_index_for_sample(int(sample)) if sample is not None else 0
        self.force_column_count_in(sect, columns)
        return sect

    def force_column_count_in(self, section: int, columns: int) -> None:
        """Pin the bus column count of config section `section` to `columns` and re-decode;
        `columns` 0 or None removes the pin. A section outside DECODE_INPUT_DOMAINS
        (`_checked_section`), or a count `checked_forced_column_count` does not take, raises
        ValueError naming it."""
        section = self._checked_section(section)
        cols = checked_forced_column_count(columns, None)
        if cols:
            if self.forced_column_sections.get(section) == cols:
                return                           # unchanged -> skip the full re-decode
        elif section not in self.forced_column_sections:
            return
        with self._undone_on_failure():
            if cols:
                self.forced_column_sections[section] = cols
            else:
                del self.forced_column_sections[section]
            self._store_forced_columns()
            self._redecode()

    @staticmethod
    def _checked_section(section) -> int:
        """`section` as a config section index in its DECODE_INPUT_DOMAINS range
        (`untrusted.checked_whole`); ValueError naming it otherwise."""
        return untrusted.checked_whole(section, *DECODE_INPUT_DOMAINS["section"], "section")

    def clear_forced_column_sections(self) -> None:
        """Remove every region column-count pin and re-decode."""
        if not self.forced_column_sections:
            return
        with self._undone_on_failure():
            self.forced_column_sections.clear()
            self._store_forced_columns()
            self._redecode()

    def _store_forced_columns(self) -> None:
        """Mirror the pins into the source descriptor so they survive a workspace
        reopen (present when any, removed when none) — see __init__, which reads them
        back before the first decode."""
        if self.forced_column_sections:
            self.source["forced_column_sections"] = {
                str(k): int(v) for k, v in sorted(self.forced_column_sections.items())}
        else:
            self.source.pop("forced_column_sections", None)

    # ---- a config CSV imposed on one region ----
    def apply_config_csv_at(self, sample: Optional[int], path: Optional[str]) -> int:
        """Impose a Visualizer config CSV on the config region containing `sample` only
        (`apply_config_csv_in`), and return the section index. The index is resolved before
        the re-decode, as force_column_count_at does, so the CSV cannot walk to another
        region on a second call."""
        sect = self.segment_index_for_sample(int(sample)) if sample is not None else 0
        self.apply_config_csv_in(sect, path)
        return sect

    def apply_config_csv_in(self, section: int, path: Optional[str]) -> None:
        """Impose a Visualizer config CSV on config section `section` only, and re-decode;
        `path` None/"" removes that region's CSV. The file is read first
        (`ConfigCsvSource.read`): one a global import refuses is refused with the same
        exception, and nothing changes.

        The CSV becomes the region's register state (its configuration source is "region",
        which outranks a whole-capture CSV there), through the section-scoped what-if path
        (both ranks, so it is in effect without a commit) plus its width as a region pin. A
        whole-capture CSV (apply_config_csv) is the register state the capture starts from in
        each region framed at its NumColumns: the capture's writes and commits apply on top of
        it and later writes win, as the decode, the bus grid, the register map and the
        exported config all build it (Decoder.h, ConfigSource). The capture's bring-ups and
        commits frame the geometry, so every region with no CSV of its own decodes by that
        rule, the wire's ports where no CSV applies. An explicit pin or what-if on the region
        still wins."""
        section = self._checked_section(section)
        if not path and section not in self.csv_sections:
            return
        src = ConfigCsvSource.read(path) if path else None
        with self._undone_on_failure():
            regions = dict(self._csv_region)
            if src is not None:
                self.csv_sections[section] = src.path
                regions[section] = src
            else:
                del self.csv_sections[section]
                regions.pop(section, None)
            self._csv_region = regions
            self._csv_section_cfg = self._region_configs()
            self._store_csv_sections()
            self._redecode()

    def csv_section_at(self, sample: Optional[int]) -> str:
        """The config CSV imposed on the region containing `sample`, or "" if none."""
        if sample is None:
            return ""
        return self.csv_sections.get(self.segment_index_for_sample(int(sample)), "")

    def _store_csv_sections(self) -> None:
        for key in [k for k in self.source if str(k).startswith(CSV_SECTION_KEY)]:
            del self.source[key]
        for sect, path in sorted(self.csv_sections.items()):
            self.source[f"{CSV_SECTION_KEY}{sect}"] = path

    def _read_region_csv(self, section: int, path: str):
        """The region CSV entry a Session is made with: its `ConfigCsvSource`, or, for a file
        that cannot be read (the workspace's Locate asks for a missing one before this
        runs), an `UnreadCsv` that stays listed and decodes nothing, with a note."""
        from . import import_notes
        try:
            return ConfigCsvSource.read(path)
        except (OSError, ValueError) as exc:
            import_notes.warn(import_notes.source_name(path),
                              f"not read ({read_reason(exc)}); region {int(section) + 1} "
                              "decodes as the wire says.")
            return UnreadCsv()

    def _region_configs(self) -> Dict[int, RegionCsv]:
        """Each region CSV the decode reads (`_csv_region`), as the decode and the views use
        it. Its overrides set a dual-ranked register's _CURR rank as well as the _NEXT the
        CSV writes, so the config is in effect from the region's start without the commit
        the wire never sent; `written` keeps the addresses as the CSV names them, which is
        how the register snapshot keys them."""
        out: Dict[int, RegionCsv] = {}
        for sect, src in self._csv_region.items():
            if not isinstance(src, ConfigCsvSource):
                continue
            seed = swi3score.registers_from_config(src.text)
            regs: Dict[Tuple[int, int], int] = {}
            written: Set[Tuple[int, int]] = set()
            width = 0
            for d, a, v in seed:
                regs[(int(d), int(a))] = int(v) & 0xFF
                written.add((int(d), int(a)))
                res = self.register_map.resolve(int(a))
                if res is None:
                    continue
                if res.register.name == "NumColumns":
                    width = int(v) + 1
                if res.register.dual_ranked and res.rank == "NEXT":
                    sp = res.register
                    delta = (sp.curr_offset - sp.offset) if sp.curr_offset is not None else 0x40
                    regs[(int(d), int(a) + delta)] = int(v) & 0xFF
            out[int(sect)] = RegionCsv(regs, width, written, self._csv_writes_replay(seed))
        return out

    def _section_overrides(self, section: int) -> List[Tuple[int, int, int]]:
        """(device, address, value) forced on `section`: its region CSV, then what-ifs."""
        region = self._csv_section_cfg.get(section)
        merged = dict(region.overrides) if region is not None else {}
        merged.update({(d, a): v for (s, d, a), v in self.register_overrides.items()
                       if s == section})
        return [(int(d), int(a), int(v)) for (d, a), v in merged.items()]

    def _decode_register_overrides(self) -> list:
        """settings.register_overrides: every section's region CSV, what-ifs on top."""
        merged = {(s, d, a): v for s, region in self._csv_section_cfg.items()
                  for (d, a), v in region.overrides.items()}
        merged.update(self.register_overrides)
        return [(int(s), int(d), int(a), int(v)) for (s, d, a), v in merged.items()]

    def _decode_forced_sections(self) -> list:
        """settings.forced_column_sections: region CSV widths, explicit pins on top."""
        widths = {s: r.columns for s, r in self._csv_section_cfg.items() if r.columns}
        widths.update(self.forced_column_sections)
        return sorted(widths.items())

    def forced_column_count_at(self, sample: Optional[int]) -> int:
        """The pinned column count for the region containing `sample`, or 0 if that
        region isn't pinned. Drives the timeline's 'forced' region badge."""
        if sample is None:
            return 0
        return int(self.forced_column_sections.get(
            self.segment_index_for_sample(int(sample)), 0))


    def set_register_overrides(self, overrides) -> None:
        """Bulk-replace the section-scoped what-if register overrides
        ({(section, device, address): value}) and re-decode once. Used to restore a
        saved workspace's overlay in a single decode. Every entry is read as
        set_register_override reads one, before any is stored."""
        new = dict(self._checked_override(k, v) for k, v in dict(overrides or {}).items())
        if new == self.register_overrides:
            return                               # unchanged -> skip the full re-decode
        with self._undone_on_failure():
            self.register_overrides = new
            self._redecode()

    def set_peripheral_map(self, device: int, pmap: Optional[object], *,
                           rebuild: bool = True) -> None:
        """Bind (or clear, with pmap=None) a device's vendor register map and
        rebuild the register files so device-defined addresses resolve against it.
        Pass rebuild=False to only stash the map when a re-decode (which rebuilds the
        files itself) is about to run — avoids a redundant whole-capture build."""
        if pmap is None:
            self.peripheral_maps.pop(device, None)
        else:
            self.peripheral_maps[device] = pmap
        if rebuild:
            self.register_files = self._build_register_files(self._config_commands_since_reset(), None)

    def _config_commands(self):
        """The config-relevant commands only — CRC-valid WriteA32, every Commit, and
        CRC-valid read-backs — in decode order. Cached: the cursor-driven grid and
        register views filter this small list each tick instead of scanning the
        millions of Ping/audio commands. Kept in decode order (not sorted) so the
        replay/apply order matches apply_commands exactly."""
        rel = getattr(self, "_rel_cmds", None)
        if rel is None:
            rel = [c for c in self.commands
                   if (c.get("command") == "WriteA32" and c.get("crc_valid") and c.get("has_address"))
                   or c.get("is_commit")
                   or (c.get("has_read_data") and c.get("read_data_crc_valid") and c.get("has_address"))]
            self._rel_cmds = rel
        return rel

    @property
    def sample_rate_hz(self) -> int:
        return self.capture.sample_rate_hz

    # ---- a re-decode on another thread (fork / adopt) ----
    def fork(self) -> "Session":
        """A copy of this Session for a re-decode to change on another thread while this one
        stays whole and in use. Every attribute is shared except the dict, list and set
        values, which are copied (`source` deeply), so nothing done to the fork reaches this
        Session, and the fork's decoder and source are its own once it re-decodes. The fork
        starts with no audio store of its own, so `close()` on a fork that is not adopted
        closes only the stores it built. Make it on the thread that owns this Session;
        `adopt(fork)` there takes the result back."""
        fork = object.__new__(_SessionFork)
        state = fork.__dict__
        for k, v in self.__dict__.items():
            state[k] = copy.copy(v) if type(v) in (dict, list, set) else v
        state["source"] = copy.deepcopy(self.source)
        state["_audio_store"] = None
        state.pop("_replaced_stores", None)
        state[_FORK_ASSIGNED] = set()
        state[_FORK_SOURCE_BASE] = copy.deepcopy(self.source)
        state[_FORK_PERIPHERAL_BASE] = dict(self.peripheral_maps)
        return fork

    def adopt(self, fork: "Session") -> None:
        """Take a fork's re-decode into this Session, on the thread that owns it. Taken from
        the fork: every attribute it assigned or deleted, and the decode inputs
        (`_DECODE_INPUT_MAPS`). `source` is merged per key: a key the fork changed takes the
        fork's value, any other keeps this Session's. Every other attribute keeps this
        Session's value, so a name, label or register map set here while the fork decoded
        stays; a register map bound here meanwhile rebuilds the register files over the
        adopted decode.

        A fork's audio store, built or cleared by its re-decode, takes the place of this
        Session's. The replaced one is kept, with the stores the fork replaced, until
        `release_replaced()` (or `close()`), since a view of it may still be on screen."""
        if not isinstance(fork, _SessionFork):
            raise TypeError("adopt() takes a Session made by fork()")
        state = fork.__dict__
        mine = self.__dict__
        if "_audio_store" in state[_FORK_ASSIGNED] and mine.get("_audio_store") is not None:
            mine["_replaced_stores"] = [*mine.get("_replaced_stores", ()), mine["_audio_store"]]
        mine["_replaced_stores"] = [*mine.get("_replaced_stores", ()),
                                    *state.get("_replaced_stores", ())]
        taken = (state[_FORK_ASSIGNED] | set(self._DECODE_INPUT_MAPS)) - {"source", "_replaced_stores"}
        for k in taken:
            if k in state:
                mine[k] = state[k]
            else:
                mine.pop(k, None)
        base, theirs = state[_FORK_SOURCE_BASE], state["source"]
        missing = object()
        for k in set(base) | set(theirs):
            new = theirs.get(k, missing)
            if new == base.get(k, missing):
                continue
            if new is missing:
                self.source.pop(k, None)
            else:
                self.source[k] = new
        if self.peripheral_maps != state[_FORK_PERIPHERAL_BASE]:
            self.register_files = self._build_register_files(
                self._config_commands_since_reset(), None)


# The bookkeeping a fork keeps for Session.adopt, held in its __dict__ and never adopted.
_FORK_ASSIGNED = "_fork_assigned"
_FORK_SOURCE_BASE = "_fork_source_base"
_FORK_PERIPHERAL_BASE = "_fork_peripheral_base"


class _SessionFork(Session):
    """A Session made by Session.fork: it records the name of every attribute assigned or
    deleted on it, for Session.adopt."""

    def __setattr__(self, name: str, value: Any) -> None:
        self.__dict__[_FORK_ASSIGNED].add(name)
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        self.__dict__[_FORK_ASSIGNED].add(name)
        object.__delattr__(self, name)


# Bytes per decoded audio sample once copied out as columns (Session._AUDIO_DTYPES).
_AUDIO_ROW_BYTES = sum(np.dtype(t).itemsize for t in Session._AUDIO_DTYPES.values())
