"""Reader for a scope ``.wfm`` waveform file (one analog channel per file).

A scope exports each analog channel as a self-describing binary waveform: a
fixed-layout header (endianness + version tag, then a "static" description block and
a "frame" curve-object block whose *field offsets* depend on the file version)
followed by the raw sample codes. Voltages are ``code * v_scale + v_offset``; the time
axis is ``t0 + arange(n) * dt``. Only version 3 is implemented — see `read_wfm` for
the guard.

Layout reference (little-endian byte offsets, version 3)::

    0x000  u16      byte-order tag (0x0F0F == this file's endianness)
    0x002  char[8]  ":WFM#00x"  (x = version digit)
    0x00F  u8       bytes_per_point (curve sample size)
    0x010  i32      curve_buffer_start (offset of the curve *object*, not data)
    0x07A  i32      data_type (2 == this reader's expectation: single-valued)
    0x0A8  f64      v_scale
    0x0B0  f64      v_offset
    0x0F0  i32      v_format (numeric code of the curve's element type)
    0x1E8  f64      dt (horizontal sample interval)
    0x1F0  f64      t0 (horizontal time of the first sample)
    0x336  u32      data_start   (frame-0 curve: offset of sample data, within
                                  the curve buffer)
    0x33A  u32      postcharge_start (offset just past the sample data)

``curve_buffer_start + data_start`` is the absolute file offset of sample 0;
``(postcharge_start - data_start) / bytes_per_point`` is the sample count.
"""
from __future__ import annotations

import math
import os
import re
import struct
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import numpy as np

from . import analog
from .timebase import MAX_RATE_HZ

_BOM_LE = 0x0F0F
_BOM_BE = 0xF0F0

_VERSION_OFF = 0x002
_VERSION_LEN = 8                    # ":WFM#00x"

_BYTES_PER_POINT_OFF = 0x00F
_CURVE_BUFFER_START_OFF = 0x010
_DATA_TYPE_OFF = 0x07A
_EXPECTED_DATA_TYPE = 2              # "single-valued" curve (one sample per point)

_V_SCALE_OFF = 0x0A8
_V_OFFSET_OFF = 0x0B0
_V_FORMAT_OFF = 0x0F0

_DT_OFF_V3 = 0x1E8
_T0_OFF_V3 = 0x1F0

_DATA_START_OFF_V3 = 0x336
_POSTCHARGE_START_OFF_V3 = 0x33A

# v_format code -> (struct format char, byte size)
_V_FORMAT_CODES = {
    0: ("h", 2),   # int16
    1: ("i", 4),   # int32
    2: ("I", 4),   # uint32
    3: ("Q", 8),   # uint64
    4: ("f", 4),   # float32
    5: ("d", 8),   # float64
    6: ("B", 1),   # uint8
    7: ("b", 1),   # int8
}


def _endianness(data: bytes, path: str) -> str:
    """The struct byte-order prefix of a .wfm header; ValueError naming `path` otherwise."""
    tag = struct.unpack_from("<H", data, 0x000)[0]
    if tag == _BOM_LE:
        return "<"
    if tag == _BOM_BE:
        return ">"
    raise ValueError(f"{path}: .wfm unrecognised byte-order tag 0x{tag:04x} at offset 0x000")


def _version(data: bytes, path: str) -> int:
    """The .wfm format version; ValueError naming `path` for a tag that is not one."""
    tag = data[_VERSION_OFF:_VERSION_OFF + _VERSION_LEN]
    # ":WFM#00x" — the version digit is the last of the 8 ASCII bytes.
    try:
        text = tag.decode("ascii")
        return int(text[5:8])
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{path}: .wfm unrecognised version tag {tag!r} at offset "
                         f"0x{_VERSION_OFF:03x}") from exc


# Bytes the header fields read_wfm parses span: every one sits below 0x340.
_HEADER_BYTES = 1024

# Bytes per point held while reading a .wfm pair (read_wfm twice): one shared float64
# time axis and two float64 volts arrays (24), and one file's raw codes while they are
# converted (at most 8). The analog front end comes on top (analog.front_end_bytes).
_PAIR_READ_BYTES_PER_POINT = 32

# The last time axis built, by (record length, interval, start): the two files of one
# acquisition share one read-only array. Held weakly, so it lives as long as a caller
# keeps it.
_LAST_TIME: Dict[Tuple[int, float, float], "weakref.ref[np.ndarray]"] = {}


def predict_pair_peak_bytes(n_points: int) -> int:
    """Predicted peak of reading a pair of `n_points`-point .wfm files and thresholding
    them with analog.capture_from_analog: `_PAIR_READ_BYTES_PER_POINT` per point plus
    `analog.front_end_bytes`. It stays above the peak tracemalloc measures for a pair."""
    n = int(n_points)
    return n * _PAIR_READ_BYTES_PER_POINT + analog.front_end_bytes(n)


def _time_axis(n: int, dt: float, t0: float) -> np.ndarray:
    """``t0 + arange(n) * dt`` as a read-only float64 array, shared with the last call
    that asked for the same axis while that array is still alive."""
    key = (int(n), float(dt), float(t0))
    ref = _LAST_TIME.get(key)
    time = ref() if ref is not None else None
    if time is None:
        time = np.arange(n, dtype=np.float64)
        time *= dt
        time += t0
        time.flags.writeable = False
        _LAST_TIME.clear()
        _LAST_TIME[key] = weakref.ref(time)
    return time


def _check_interval(path: str, dt: float) -> None:
    """ValueError naming `path` unless the sample interval `dt` (s) is a positive number
    giving a rate of at most `MAX_RATE_HZ`."""
    if not (math.isfinite(dt) and dt > 0):
        raise ValueError(f"{path}: .wfm sample interval {dt!r} s is not a positive number")
    if not 1.0 / dt <= MAX_RATE_HZ:
        raise ValueError(f"{path}: .wfm sample interval {dt!r} s gives a sample rate "
                         f"above {MAX_RATE_HZ:,.0f} Hz")


def _base_name(path: str) -> str:
    """The last component of `path` under either separator."""
    return re.split(r"[\\/]", str(path))[-1]


def _held_points(path: str, curve_off: int, bytes_per_point: int) -> int:
    """The curve points the file at `path` holds from byte `curve_off` on."""
    return max(0, (os.path.getsize(path) - max(0, curve_off)) // max(1, bytes_per_point))


# The end of the header fields read: a curve starting before it would read them as samples.
_HEADER_END = _POSTCHARGE_START_OFF_V3 + 4


@dataclass(frozen=True)
class WfmHeader:
    """The fields of a version-3 .wfm header that the readers take (:func:`_header`):
    the curve's element type, its absolute file offset and the points the header gives,
    the sample interval and start time, and the vertical scale and offset."""
    version: int
    dtype: np.dtype
    curve_off: int
    n_points: int
    dt: float
    t0: float
    v_scale: float
    v_offset: float


def _header(data: bytes, path: str) -> WfmHeader:
    """The one parse of a .wfm header (`data`, the file's first `_HEADER_BYTES`).
    ValueError, or NotImplementedError for a layout this reader does not implement, naming
    `path`: a header too short, an unrecognised byte order or version tag, a version other
    than 3, a data type other than single-valued, an unknown element type or one whose
    size is not the header's bytes per point, a sample interval `_check_interval` refuses,
    and a curve that starts inside the header (before `_HEADER_END`, through either the
    curve buffer start or the data start)."""
    if len(data) < _HEADER_END:
        raise ValueError(f"{path}: too short for a .wfm header ({len(data)} bytes)")
    endian = _endianness(data, path)
    version = _version(data, path)
    if version != 3:
        # Only version 3 field offsets are implemented. Earlier/later versions move
        # the static/horizontal/curve-object field offsets used below, so bail
        # loudly rather than misread the header.
        raise NotImplementedError(
            f"{path}: .wfm version {version} is not supported (only version 3 "
            f"field offsets are implemented); add offsets for this version "
            f"before reading it")

    def field(fmt: str, off: int):
        return struct.unpack_from(f"{endian}{fmt}", data, off)[0]

    bytes_per_point = field("B", _BYTES_PER_POINT_OFF)
    data_type = field("i", _DATA_TYPE_OFF)
    if data_type != _EXPECTED_DATA_TYPE:
        raise NotImplementedError(
            f"{path}: .wfm data_type {data_type} is not supported (expected "
            f"{_EXPECTED_DATA_TYPE}, single-valued)")
    v_format = field("i", _V_FORMAT_OFF)
    if v_format not in _V_FORMAT_CODES:
        raise NotImplementedError(f"{path}: .wfm v_format code {v_format} is not supported")
    fmt_char, fmt_size = _V_FORMAT_CODES[v_format]
    if fmt_size != bytes_per_point:
        raise ValueError(
            f"{path}: bytes_per_point ({bytes_per_point}) doesn't match v_format "
            f"{v_format} ('{fmt_char}', {fmt_size} bytes) — unrecognised layout")
    dt = field("d", _DT_OFF_V3)
    _check_interval(path, dt)
    curve_buffer_start = field("i", _CURVE_BUFFER_START_OFF)
    data_start = field("I", _DATA_START_OFF_V3)
    curve_off = curve_buffer_start + data_start
    if curve_off < _HEADER_END:
        raise ValueError(f"{path}: .wfm curve offset {curve_off} (curve buffer start "
                         f"{curve_buffer_start} + data start {data_start}) lies inside the "
                         f"{_HEADER_END}-byte header (malformed header)")
    n = (field("I", _POSTCHARGE_START_OFF_V3) - data_start) // bytes_per_point
    return WfmHeader(version, np.dtype(f"{endian}{fmt_char}"), curve_off, int(n),
                     float(dt), float(field("d", _T0_OFF_V3)), float(field("d", _V_SCALE_OFF)),
                     float(field("d", _V_OFFSET_OFF)))


def _checked_header(path: str) -> WfmHeader:
    """The header of the .wfm at `path` (:func:`_header`), refused as :func:`_header`
    refuses it and, naming `path`, when its curve holds no point or runs past the file's
    end. The one validation of `read_header` and `read_wfm`."""
    with open(path, "rb") as f:
        h = _header(f.read(_HEADER_BYTES), path)
    if h.n_points <= 0:
        raise ValueError(f"{path}: empty or malformed curve ({h.n_points} points between the "
                         f"data start and the postcharge start)")
    held = _held_points(path, h.curve_off, h.dtype.itemsize)
    if held < h.n_points:
        raise ValueError(f"{path}: truncated curve ({held * h.dtype.itemsize} of "
                         f"{h.n_points * h.dtype.itemsize} bytes at offset {h.curve_off})")
    return h


def read_header(path: str) -> Dict[str, float]:
    """What a .wfm is, from its first kilobyte and its size: ``{"sample_rate_hz",
    "n_points", "t0", "duration_s"}``. Every field read_wfm takes before the curve is in
    the header, so the Open Capture dialog learns a pair's length without reading either
    record; a file read_wfm refuses before reading the curve is refused here with the same
    error (:func:`_checked_header`)."""
    h = _checked_header(path)
    return {"sample_rate_hz": 1.0 / h.dt, "n_points": float(h.n_points), "t0": h.t0,
            "duration_s": float(h.n_points * h.dt)}


def read_wfm_pair(clock_path: str, data_path: str, max_bytes: Optional[int] = None
                  ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(read_wfm(clock_path), read_wfm(data_path))`` with the pair priced ONCE, from
    both headers, before either curve is read: `predict_pair_peak_bytes` of the longer
    record against `memory_budget(max_bytes)` (the .sal convention: None uses the
    computed budget, a positive value overrides it, 0 opts out), raising
    :class:`analog.AnalogTooLargeError` over budget. The two reads then run unchecked,
    so the second is not priced against memory the first already holds.

    The two files must be the two channels of ONE acquisition, since a caller takes the
    first file's time axis for both: a different record length, sample rate or start time
    raises ValueError ("from_wfm: clock/data .wfm files disagree ...")."""
    if max_bytes != 0:
        n = max(int(read_header(p)["n_points"]) for p in (clock_path, data_path))
        analog.check_budget(f"{clock_path} + {data_path}", n, predict_pair_peak_bytes(n),
                            max_bytes)
    clk = read_wfm(clock_path, max_bytes=0)
    dat = read_wfm(data_path, max_bytes=0)
    _require_one_time_base(clock_path, clk, data_path, dat)
    return clk, dat


def _require_one_time_base(clock_path: str, clk: Dict[str, Any],
                           data_path: str, dat: Dict[str, Any]) -> None:
    """ValueError unless the two parsed records share a record length, a sample rate
    (to 1e-6 relative) and a start time (to a thousandth of a sample period)."""
    n_clk, n_dat = clk["time"].size, dat["time"].size
    rate_clk, rate_dat = clk["sample_rate_hz"], dat["sample_rate_hz"]
    rate_tol = 1e-6 * max(abs(rate_clk), abs(rate_dat))
    t0_clk = float(clk["time"][0]) if n_clk else 0.0
    t0_dat = float(dat["time"][0]) if n_dat else 0.0
    dt = 1.0 / rate_clk if rate_clk else 0.0
    t0_tol = max(1e-12, 1e-3 * dt)
    if n_clk != n_dat or abs(rate_clk - rate_dat) > rate_tol \
            or abs(t0_clk - t0_dat) > t0_tol:
        raise ValueError(
            "from_wfm: clock/data .wfm files disagree (different record length or "
            "time base) — are they the two channels of one acquisition? "
            f"({clock_path}: {n_clk} samples @ {rate_clk:.6g} Hz, t0={t0_clk:.6g}s vs "
            f"{data_path}: {n_dat} samples @ {rate_dat:.6g} Hz, t0={t0_dat:.6g}s)")


def read_wfm(path: str, max_bytes: Optional[int] = None) -> Dict[str, Any]:
    """Parse a scope .wfm file into ``{"time", "volts", "sample_rate_hz",
    "label", "version"}``. `time` is seconds (may start negative, pre-trigger),
    READ-ONLY, and the same array for two files with the same record length,
    interval and start (the two channels of one acquisition); `volts` is the decoded
    channel in volts; `label` is the file's base name (scope .wfm files carry no
    channel name field we rely on, so callers should prefer their own
    filename-derived label).

    Only the header and the curve are read; the codes are converted in place. A .wfm
    is one channel of a pair, so the memory guard prices the pair
    (`predict_pair_peak_bytes`) before the curve is read: `max_bytes` follows the
    .sal convention (None uses the shared `memory_budget()`, a positive value
    overrides it, 0 opts out) and :class:`analog.AnalogTooLargeError` is raised over
    budget. A curve the file does not hold is refused as truncated before it is priced.
    To read both files of a pair, use :func:`read_wfm_pair`, which checks the pair once
    before either is read."""
    h = _checked_header(path)
    n, curve_off, dtype = h.n_points, h.curve_off, h.dtype
    analog.check_budget(path, n, predict_pair_peak_bytes(n), max_bytes)
    with open(path, "rb") as f:
        f.seek(curve_off)
        raw = f.read(n * dtype.itemsize)
    if len(raw) < n * dtype.itemsize:
        raise ValueError(f"{path}: truncated curve ({len(raw)} of {n * dtype.itemsize} "
                         f"bytes at offset {curve_off})")
    codes = np.frombuffer(raw, dtype=dtype, count=n)

    # Converted in place: the same per-element arithmetic as codes * v_scale + v_offset.
    volts = codes.astype(np.float64)
    del codes, raw
    volts *= h.v_scale
    volts += h.v_offset
    return {
        "time": _time_axis(n, h.dt, h.t0),
        "volts": volts,
        "sample_rate_hz": 1.0 / h.dt,
        "label": _base_name(path),
        "version": h.version,
    }
