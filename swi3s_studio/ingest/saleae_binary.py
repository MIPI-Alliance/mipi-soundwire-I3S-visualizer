"""Reader/writer for the Saleae digital capture binary format.

This implements the documented Saleae **binary export** format (one file per
digital channel): an 8-byte ``<SALEAE>`` identifier, version/type ints, then the
initial state and the absolute transition *times in seconds*. SWI3S Studio reads
a forwarded-clock channel + a data channel and converts the transition times to
sample numbers at the rate :func:`rate_reading` reads (typed, else inferred from every time
by `timebase.infer_rate`) to build a :class:`Capture`.

The writer round-trips the same format, so tests can synthesise capture files.

The Logic 2 project ``.sal`` (a ZIP of ``meta.json`` + per-channel ``digital-N.bin``)
is handled by ``saleae_sal``, which reuses :func:`parse_channel` for version-0 digital blobs
and ``saleae_v3`` for Logic 2's **version-3 compressed internal** format (version 4 is the
same format under another number, see _V3_LIKE_VERSIONS). This module writes that format
(:func:`build_channel_v3`, :func:`build_logic2_channel_v3`, the delta codec
:func:`encode_v3_deltas`); ``saleae_v3`` documents its layout and reads it. Other versions
raise :class:`UnsupportedSaleaeVersion`.
"""
from __future__ import annotations

import math
import os
import struct
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .. import import_notes
from ..fsutil import write_whole
from .capture import Capture
from .timebase import (
    Declared,
    Precision,
    RateReading,
    TimeRangeError,
    check_rate,
    drop_nonfinite,
    infer_rate,
    rate_bytes,
    repeats,
    require_distinct,
    require_finite,
    same_sample_note,
)

_MAGIC = b"<SALEAE>"
_TYPE_DIGITAL = 0
# <8s identifier> <i version> <i type> <I initial_state> <d begin> <d end> <Q n>
V0_HEADER = struct.Struct("<8s i i I d d Q")


class UnsupportedSaleaeVersion(Exception):
    """A <SALEAE> blob whose version the container being read does not decode: a .bin
    pair decodes version 0, a .sal decodes versions 0, 3 and 4 (3 and 4 are the same format
    under two version numbers). Any other version, or a version 3 or 4 blob read as a .bin
    pair, raises this."""

    def __init__(self, version: int, label: str = ""):
        self.version = version
        super().__init__(
            f"{label or 'channel'}: unsupported <SALEAE> digital format "
            f"(version {version}). SWI3S Studio reads versions 0, 3 and 4: a .bin pair "
            f"holds version 0, a .sal holds versions 0, 3 and 4; "
            f"in Logic 2 use Export → Raw data → Binary (or CSV) and open that.")


@dataclass
class DigitalChannel:
    """A version-0 channel as read: its header's fields (:class:`V0Header`) and its
    transition times, with the import warnings the header and the times give (`notes`)."""
    initial_state: bool
    times_s: np.ndarray          # float64 absolute transition times (seconds)
    begin_time: float = 0.0
    end_time: Optional[float] = None
    notes: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class V0Header:
    """A version-0 header as :func:`read_header` reads it: the initial level (bit 0 of its
    field), the finite begin time, the end time when it is a bound (finite and not before
    the begin time, else None), and the transitions it counts."""
    initial: bool
    begin: float
    end: Optional[float]
    count: int


_V3_VERSION = 3
_V4_VERSION = 4
# Logic 2's version-4 digital blob is the version-3 format with only the version number
# changed: the 26-byte block header, the block chain and the base-128 delta codec are
# identical. The readers accept this SET; any other version raises UnsupportedSaleaeVersion
# rather than being decoded.
_V3_LIKE_VERSIONS = frozenset({_V3_VERSION, _V4_VERSION})
_V3_TYPE_DIGITAL = 100
# Public aliases for the v3 codec surface, so exporters (sal_export, saleae_sal)
# don't reach into these privates. The codec + block-chain layout lives here (one
# owner); callers pick the header (minimal round-trip vs full Logic-2).
SALEAE_MAGIC = _MAGIC
V3_VERSION = _V3_VERSION
V4_VERSION = _V4_VERSION
V3_LIKE_VERSIONS = _V3_LIKE_VERSIONS
V3_TYPE_DIGITAL = _V3_TYPE_DIGITAL
# The v3 code of `delta - 1 = v` is one byte below 0x40, two bytes below 0x80 (a zero MSB
# digit, then the raw digit), and otherwise one byte per base-128 digit: k bytes from 128**(k-1)
# up to 128**k. A uint64 holds at most ten digits, so no code is longer.
V3_MAX_CODE_BYTES = 10
# A v3 block header: A_start, B_end, level, delta-run byte count.
V3_BLOCK_HEADER = struct.Struct("<QQHQ")
_V3_DIGIT_FLOORS = tuple(np.uint64(1 << (7 * k)) for k in range(2, V3_MAX_CODE_BYTES))
# Deltas encoded per pass of encode_v3_deltas: the pass holds about 40 bytes per delta.
_V3_ENCODE_CHUNK = 1 << 20


def _v3_encode_np(v: np.ndarray) -> tuple:
    """``(codes, lengths)`` for a uint64 array of ``delta - 1`` values: the concatenated v3
    codes as a uint8 array and each code's byte length (int64). Codes of one byte length
    are written together, one byte position at a time."""
    lens = np.ones(v.size, dtype=np.int64)
    lens += v >= np.uint64(0x40)
    for floor in _V3_DIGIT_FLOORS:
        lens += v >= floor
    ends = np.cumsum(lens)
    out = np.empty(int(ends[-1]) if ends.size else 0, dtype=np.uint8)
    starts = ends - lens
    for k in range(1, V3_MAX_CODE_BYTES + 1):
        sel = np.flatnonzero(lens == k)
        if sel.size == 0:
            continue
        vk = v[sel]
        st = starts[sel]
        if k == 1:
            out[st] = vk
            continue
        for j in range(k):
            digit = (vk >> np.uint64(7 * (k - 1 - j))) & np.uint64(0x7f)
            if j == 0:
                digit += np.uint64(0x40)           # MSB
            elif j < k - 1:
                digit += np.uint64(0x80)           # interior; the terminal digit stays raw
            out[st + j] = digit
    return out, lens


def _v3_delta_values(deltas) -> np.ndarray:
    """``deltas - 1`` as uint64, after checking every delta is an integer >= 1."""
    d = np.asarray(deltas)
    if d.dtype.kind not in "iu":
        raise TypeError(f"v3 deltas must be integers, not {d.dtype}")
    if d.size and (d.min() < 1):
        raise ValueError("v3 delta must be >= 1")
    return d.astype(np.uint64, copy=False).ravel() - np.uint64(1)


def encode_v3_deltas(deltas) -> bytes:
    """Encode an integer array of sample deltas (each in 1 .. 2**64 - 1) as the v3 base-128
    code run, the inverse of :func:`saleae_v3.decode_deltas`: per delta, the big-endian base-128
    digits of ``delta - 1`` where the MSB byte adds 0x40, interior bytes add 0x80 and the final
    byte is the raw low digit (< 0x80); a value below 0x40 is the single byte itself. Raises
    ValueError for a delta below 1 and TypeError for a non-integer array."""
    v = _v3_delta_values(deltas)
    parts = [_v3_encode_np(v[i:i + _V3_ENCODE_CHUNK])[0].tobytes()
             for i in range(0, v.size, _V3_ENCODE_CHUNK)]
    return b"".join(parts)


def encode_v3_delta(delta: int) -> bytes:
    """Encode one sample delta (1 .. 2**64 - 1) as its v3 code (see
    :func:`encode_v3_deltas`)."""
    d = int(delta)
    if d < 1:
        raise ValueError("v3 delta must be >= 1")
    return encode_v3_deltas(np.array([d], dtype=np.uint64))


def _emit_v3_blocks(init: int, deltas: np.ndarray, block_size: int) -> bytes:
    """Emit the v3 transition-block chain body — the part shared by the minimal
    (:func:`build_channel_v3`) and full-Logic (:func:`build_logic2_channel_v3`)
    blobs. Each block is ``u64 A_start, u64 B_end, u16 level, u64 byte_count`` then
    the base-128 delta codec run; blocks chain (``A_start == prev B_end``).

    ``init`` is the line level at the first delta, and each block carries its true level
    (``init ^ (start_index & 1)``). ``block_size <= 0`` emits a single block. An empty ``deltas`` still emits one
    (empty) block carrying just the initial level.

    The deltas are encoded a group of whole blocks at a time (about `_V3_ENCODE_CHUNK`
    deltas), and each block's run is cut from the group's codes by its code lengths."""
    step = block_size if block_size and block_size > 0 else max(deltas.size, 1)
    if deltas.size == 0:
        return V3_BLOCK_HEADER.pack(0, 0, init, 0)
    group = step * max(1, _V3_ENCODE_CHUNK // step)
    out = bytearray()
    a = 0
    for g in range(0, deltas.size, group):
        seg = deltas[g:g + group]
        codes, lens = _v3_encode_np(_v3_delta_values(seg))
        firsts = np.arange(0, seg.size, step)
        sums = np.add.reduceat(seg, firsts).tolist()
        cuts = np.concatenate(([0], np.cumsum(lens)[np.minimum(firsts + step, seg.size) - 1]))
        cuts = cuts.tolist()
        for b, first in enumerate(firsts.tolist()):
            i = g + first
            level = init ^ (i & 1)
            b_end = a + int(sums[b])
            out += V3_BLOCK_HEADER.pack(a, b_end, level, cuts[b + 1] - cuts[b])
            out += codes[cuts[b]:cuts[b + 1]].data
            a = b_end
    return bytes(out)



class MalformedSaleaeV3(UnsupportedSaleaeVersion):
    """A version-3 digital blob whose block/chunk structure doesn't decode (it
    doesn't tile the file, or a chunk header looks wrong). Treated like an
    unsupported format so the caller can suggest a Raw-Binary/CSV export."""

    def __init__(self, label: str, detail: str):
        self.version = _V3_VERSION
        self.detail = detail
        Exception.__init__(
            self,
            f"{label or 'channel'}: could not decode Logic 2 version-3 digital "
            f"data ({detail}). Try Logic 2 → Export → Raw data → Binary (or CSV) "
            f"and open that instead.")


def peek_version(data: bytes, label: str = "") -> int:
    """Return the <SALEAE> format version of a digital blob (ValueError naming `label` on
    bad magic)."""
    if len(data) < 12 or data[:8] != _MAGIC:
        raise ValueError(f"{label or 'data'}: not a Saleae binary capture (bad identifier)")
    return int(struct.unpack_from("<I", data, 8)[0])


def build_channel_v3(initial_state: bool, transition_samples: np.ndarray,
                     chunk_size: int = 0, version: int = _V3_VERSION,
                     capture_end: Optional[int] = None) -> bytes:
    """Serialise a version-3 digital blob (the inverse of ``saleae_v3.read_bytes``).

    Writes a minimal header (`<SALEAE>` · version · type) followed by the transition-block
    chain, each block carrying the line level at its first delta. Deltas are
    `[s0] + diff(s) + [capture_end - s_last]`, the last the gap to the capture's end that
    the reader drops; `capture_end` defaults to one past the last transition, and the
    channels of one capture share it. `chunk_size > 0` splits the deltas across multiple
    blocks; 0 uses a single block. Any delta magnitude is supported (variable-length
    codec).

    For a Logic-2-openable blob (full metadata header + block-count preamble) use
    :func:`build_logic2_channel_v3` instead."""
    s = np.ascontiguousarray(transition_samples, dtype=np.uint64).astype(np.int64)
    out = bytearray(_MAGIC)
    out += struct.pack("<II", int(version), _V3_TYPE_DIGITAL)

    if s.size == 0:                               # no transitions: one empty block
        out += V3_BLOCK_HEADER.pack(0, 0, int(bool(initial_state)), 0)
        return bytes(out)
    if np.any(np.diff(s) <= 0) or s[0] < 0:
        raise ValueError("build_channel_v3: transition samples must be strictly increasing and >= 0")
    deltas = np.empty(s.size + 1, dtype=np.int64)
    deltas[0] = s[0]                              # gap from capture start to first edge
    deltas[1:s.size] = np.diff(s)
    end = int(s[-1]) + 1 if capture_end is None else int(capture_end)
    if end <= int(s[-1]):
        raise ValueError("build_channel_v3: capture_end must be past the last transition")
    deltas[s.size] = end - int(s[-1])             # trailing gap to capture end (dropped on read)
    out += _emit_v3_blocks(int(bool(initial_state)), deltas, chunk_size)
    return bytes(out)


# Transitions per Logic-2 version-3 block. Logic itself chunks the transition stream
# by time (per capture-buffer flush); this writer chunks at a fixed count. The only
# invariant Logic needs is that the preamble's block-count field matches the number of
# blocks written.
V3_LOGIC_BLOCK_DELTAS = 4096


def build_logic2_channel_v3(initial_state: bool, transition_samples: np.ndarray, *,
                            sample_rate_hz: float, unix_ms: int, frac_ms: float,
                            capture_end: int,
                            block_deltas: int = V3_LOGIC_BLOCK_DELTAS,
                            version: int = _V3_VERSION) -> bytes:
    """Build one Logic-2-openable version-3 <SALEAE> digital blob (full metadata
    header + block chain). Unlike :func:`build_channel_v3` (minimal header, internal
    round-trip), this writes the header Logic requires:

      `<SALEAE>` · version · type · u8 flag=1 · f64 sample_rate · u64 unix_ms ·
      f64 frac_ms · 10-byte preamble `[u8 flag=0, u64 block_count×256, u8=0]`

    then the block chain (first block at offset 51). Logic reads block_count =
    u64 // 256; a 0/one-giant-block count stalls it at "Preparing session".

    Transitions are the channel's absolute edge samples (strictly increasing). The
    gap stream `[s0] + diff(s) + [capture_end - s_last]` (trailing gap to the shared
    capture end, dropped on read) is chunked into blocks of `block_deltas`. Each
    block's `level` is the true line state at its first delta (`init ^ (start & 1)`),
    which the reader checks against the transitions before it. An edge at
    sample 0 (no >=1 gap from capture start) is folded into the initial level. An
    empty channel gets one empty block carrying just the initial state."""
    s = np.ascontiguousarray(transition_samples, dtype=np.uint64).astype(np.int64)
    init = int(bool(initial_state))
    if s.size and s[0] < 0:
        raise ValueError("build_logic2_channel_v3: transition samples must be >= 0")
    # A .sal holds at most one transition per sample; the check runs on the channel as
    # given, so the transitions it names are numbered as the channel numbers them.
    steps = np.diff(s)
    if np.any(steps <= 0):
        k = int(np.argmax(steps <= 0))
        raise ValueError(
            f"a .sal holds at most one transition per sample, and transitions "
            f"{k + 1:,} and {k + 2:,} of a channel fall on or out of order around "
            f"sample {int(s[k + 1]):,}: the capture cannot be exported at "
            f"{float(sample_rate_hz):,.0f} Hz")
    # An edge at sample 0 has no gap from capture start (a v3 delta must be >= 1), so
    # fold it into the initial level: start at the post-edge level with no edge at 0.
    if s.size and s[0] == 0:
        init ^= 1
        s = s[1:]

    if s.size == 0:                                   # empty channel: one empty block
        deltas = np.zeros(0, dtype=np.int64)
    else:
        if capture_end <= int(s[-1]):
            raise ValueError("build_logic2_channel_v3: capture_end must be past the last transition")
        deltas = np.empty(s.size + 1, dtype=np.int64)
        deltas[0] = s[0]                              # gap from capture start to first edge
        deltas[1:s.size] = np.diff(s)
        deltas[s.size] = int(capture_end) - int(s[-1])   # trailing gap to shared capture end

    nblocks = len(list(range(0, deltas.size, block_deltas))) or 1

    out = bytearray(_MAGIC)
    out += struct.pack("<II", int(version), _V3_TYPE_DIGITAL)
    # Fixed metadata: constant flag, sample rate, capture wall-clock time.
    out += struct.pack("<B", 1)
    out += struct.pack("<d", float(sample_rate_hz))
    out += struct.pack("<Q", int(unix_ms))
    out += struct.pack("<d", float(frac_ms))
    # 10-byte preamble [u8 flag=0, u64 block-count×256, u8=0], then the first block.
    out += struct.pack("<BQB", 0, nblocks * 256, 0)
    out += _emit_v3_blocks(init, deltas, block_deltas)
    return bytes(out)



def read_header(data: bytes, label: str = "") -> Tuple[V0Header, List[str]]:
    """The one parse of a version-0 digital header (the first `V0_HEADER.size` bytes of
    `data`): ``(header, import warnings)``. ValueError naming `label` for a blob that is
    not a <SALEAE> digital one or whose begin time is not finite, UnsupportedSaleaeVersion
    for another version. An initial-state field other than 0 or 1 is noted and read as its
    bit 0; an end time that is not finite, or lies before the begin time, is noted and is
    no bound."""
    if len(data) < V0_HEADER.size or data[:8] != _MAGIC:
        raise ValueError(f"{label or 'data'}: not a Saleae binary capture (bad identifier)")
    _magic, version, ctype, initial, begin, end, n = V0_HEADER.unpack_from(data, 0)
    if version != 0:
        raise UnsupportedSaleaeVersion(version, label)
    if ctype != _TYPE_DIGITAL:
        raise ValueError(f"{label or 'data'}: not a digital channel (type={ctype})")
    begin = require_finite(begin, label or "data", "the header's begin time")
    notes = []
    if initial not in (0, 1):
        notes.append(f"the header's initial state reads {initial:,}, not 0 or 1; the "
                     f"channel starts {'high' if initial & 1 else 'low'}, its bit 0")
    bound: Optional[float] = float(end)
    if not math.isfinite(end) or end < begin:
        notes.append(f"the header's end time {end:g} s is "
                     f"{'not a finite number' if not math.isfinite(end) else 'before its begin time'}"
                     f"; it is not used as the capture's end")
        bound = None
    return V0Header(bool(initial & 1), begin, bound, int(n)), notes


def bounds_note(times: np.ndarray, header: V0Header) -> Optional[str]:
    """The import warning for finite transition times before the header's begin time or
    past its end time (when that is a bound): how many, and the first of each, counted
    `_TIMES_CHUNK` times at a time. Every time is kept, so a time before the begin time
    moves the capture's start to it."""
    end = math.inf if header.end is None else header.end
    early, late = [0, -1], [0, -1]                   # [count, first position]
    for lo in range(0, times.size, _TIMES_CHUNK):
        t = times[lo:lo + _TIMES_CHUNK]
        for rec, hit in ((early, (t < header.begin) & (t > -math.inf)),
                         (late, (t > end) & (t < math.inf))):
            idx = np.flatnonzero(hit)
            if idx.size:
                rec[1] = lo + int(idx[0]) if rec[0] == 0 else rec[1]
                rec[0] += int(idx.size)
    parts = []
    if early[0]:
        parts.append(f"{early[0]:,} before the begin time {header.begin:g} s (the first is "
                     f"transition {early[1] + 1:,}), so the capture starts at the earliest")
    if late[0]:
        parts.append(f"{late[0]:,} past the end time {end:g} s (the first is transition "
                     f"{late[1] + 1:,})")
    if not parts:
        return None
    return "transition times outside the header's bounds are kept: " + "; ".join(parts)


def parse_channel(data: bytes, label: str = "",
                  max_times: Optional[int] = None) -> DigitalChannel:
    """Parse a documented (version 0) <SALEAE> digital blob from memory: its header
    (:func:`read_header`) and the times it counts, at most its first `max_times` when given,
    ValueError naming `label` for a blob that holds fewer. `notes` holds the header's
    warnings and :func:`bounds_note` of the times taken.

    The times are a native float64 array of their own, aligned: the blob's times start at
    an offset that is not a multiple of 8, and a search over an unaligned view copies the
    whole view on every call."""
    header, notes = read_header(data, label)
    n = header.count if max_times is None else min(header.count, max_times)
    short = _truncated(n, len(data))
    if short:
        raise ValueError(f"{label or 'data'}: {short}")
    times = np.frombuffer(data, dtype="<f8", count=n,
                          offset=V0_HEADER.size).astype(np.float64)
    note = bounds_note(times, header)
    return DigitalChannel(header.initial, times, header.begin, header.end,
                          notes + ([note] if note else []))


def read_channel(path: str, max_times: Optional[int] = None) -> DigitalChannel:
    """:func:`parse_channel` of the file at `path`, read whole, or with `max_times` only as
    far as its first `max_times` times."""
    with open(path, "rb") as f:
        data = f.read() if max_times is None else f.read(V0_HEADER.size + 8 * max_times)
    return parse_channel(data, path, max_times)


def transition_count(path: str) -> int:
    """Read just the version-0 <SALEAE> header and return its transition count
    (cheap: no need to load the whole edge array). Used to tell the forwarded
    clock (toggles every UI -> most transitions) from the data line. Returns -1
    if the file isn't a readable version-0 digital blob.

    The count is capped at the f64 times the file's size can hold, so a truncated
    file or a damaged count field is counted, and priced, by what is there;
    :func:`parse_channel` then refuses it as truncated."""
    try:
        with open(path, "rb") as f:
            head = f.read(V0_HEADER.size)
            size = os.fstat(f.fileno()).st_size
        header, _notes = read_header(head, path)
    except (OSError, ValueError, UnsupportedSaleaeVersion):
        return -1
    return min(header.count, (size - V0_HEADER.size) // 8)


def ends_note(ends: Sequence[Tuple[str, Optional[float]]],
              at: Callable[[float], str]) -> Optional[str]:
    """The import warning for channels of one capture whose stated ends differ. `ends`
    holds ``(label, end)``, None for a channel that states no end, and `at` words an
    end."""
    stated = [(label, e) for label, e in ends if e is not None]
    if len({e for _l, e in stated}) < 2:
        return None
    return (", ".join(f"{label} ends at {at(e)}" for label, e in stated)
            + ": the channels of one capture end together, so one may be cut short")


def v0_ends_note(ends: Sequence[Tuple[str, Optional[float]]]) -> Optional[str]:
    """:func:`ends_note` of version-0 channels' header end times (None: no bound)."""
    return ends_note(ends, lambda e: f"{e:g} s")


def time_span(path: str) -> Tuple[float, float, Optional[float], List[str]]:
    """``(start, end, header end, header warnings)`` of a version-0 file from its header
    and its first and last stored times, without reading the rest: the start is the
    earlier of the begin time and the first finite time, the end the later of the begin
    time and the last finite time, the span `load_capture` reads for a file whose times
    ascend. The header's end time (None when it is no bound) is not part of the span; a
    pair's are compared by :func:`v0_ends_note`. Raises as :func:`read_header` does, and
    OSError."""
    with open(path, "rb") as f:
        return stored_span(f, os.fstat(f.fileno()).st_size, path)


def _truncated(count: int, size: int) -> Optional[str]:
    """Why a version-0 blob of `size` bytes whose header counts `count` times is refused as
    truncated, or None when it holds them."""
    held = (int(size) - V0_HEADER.size) // 8
    if count <= held:
        return None
    return f"truncated (the header counts {count:,} transitions, the file holds {held:,})"


def stored_span(f, size: int, label: str) -> Tuple[float, float, Optional[float], List[str]]:
    """:func:`time_span` of the version-0 blob of `size` bytes that the seekable binary
    file `f` holds from its current position 0, its errors naming `label`; a blob holding
    fewer times than its header counts is noted as the load refuses it."""
    header, notes = read_header(f.read(V0_HEADER.size), label)
    short = _truncated(header.count, size)
    if short:
        notes = notes + [short]
    held = min(header.count, (int(size) - V0_HEADER.size) // 8)
    first = last = header.begin
    if held:
        first = struct.unpack("<d", f.read(8))[0]
        f.seek(V0_HEADER.size + 8 * (held - 1))
        last = struct.unpack("<d", f.read(8))[0]
    finite = [t for t in (first, last) if math.isfinite(t)]
    return min([header.begin] + finite), max([header.begin] + finite), header.end, notes


def write_channel(path: str, initial_state: bool, times_s: np.ndarray,
                  begin_time: float | None = None, end_time: float | None = None) -> None:
    times = np.ascontiguousarray(times_s, dtype="<f8")
    if begin_time is None:
        begin_time = 0.0
    if end_time is None:
        end_time = float(times[-1]) if times.size else 0.0
    header = V0_HEADER.pack(_MAGIC, 0, _TYPE_DIGITAL, int(bool(initial_state)),
                            float(begin_time), float(end_time), int(times.size))

    def write(f):
        f.write(header)
        f.write(times.tobytes())
    write_whole(path, write)


_TIMES_CHUNK = 1 << 20        # edges per conversion block (bounds transient float64 memory)


# Peak bytes per transition of `load_capture`: the file's f64 times, read whole and kept
# until the pair is built (8), and the uint64 edge array built from them (8); with the rate
# reading's working set (`timebase.rate_bytes`) and the fixed bytes below, an upper bound,
# enforced by test_a_bin_pair_peaks_within_its_prediction.
_PAIR_BYTES_PER_EDGE = 16
# The two headers, the Capture, the small per-call arrays and the interpreter's own
# allocations during a load, which differ by platform (about 130 KB on Windows).
_PAIR_FIXED_BYTES = 1 << 20


def predict_peak_bytes(clock_path: str, data_path: str) -> int:
    """Predicted peak of :func:`load_capture` on the pair, from the two headers alone.
    Each count is :func:`transition_count`'s, capped at what the file holds. `read_channel`
    reads a file whole, so the bytes past what its count accounts for (a low or zero count)
    are charged too, and a file whose header is not a version-0 digital one is charged its
    size, which `read_channel` reads before refusing it."""
    counts = []
    cost = _PAIR_FIXED_BYTES
    for p in (clock_path, data_path):
        n = transition_count(p)
        size = os.path.getsize(p)
        if n < 0:
            cost += size
            n = 0
        else:
            cost += max(0, size - V0_HEADER.size - 8 * n)
        counts.append(n)
    return cost + sum(counts) * _PAIR_BYTES_PER_EDGE + rate_bytes(sum(counts))


def check_budget(clock_path: str, data_path: str, max_bytes: Optional[int] = None) -> None:
    """Raise :class:`BinTooLargeError` when :func:`predict_peak_bytes` of the pair is over the
    memory budget, from the two headers, before either file is read. `max_bytes` follows the
    .sal convention: None uses the shared `memory_budget()`, a positive value overrides it,
    and 0 opts out."""
    if max_bytes == 0:
        return
    from .saleae_sal import memory_budget  # ONE definition of the budget
    predicted = predict_peak_bytes(clock_path, data_path)
    budget = memory_budget(max_bytes)
    if predicted > budget:
        raise BinTooLargeError((clock_path, data_path), predicted, budget)


class BinTooLargeError(MemoryError):
    """Opening this .bin pair is predicted to exhaust memory.

    Raised BEFORE either file is read, like the .sal guard. A .bin pair is read
    whole, so the remedies are a shorter export or more RAM."""

    def __init__(self, paths, predicted: int, budget: int):
        self.paths = tuple(paths)
        self.predicted = int(predicted)
        self.budget = int(budget)
        MemoryError.__init__(
            self,
            f"{' + '.join(self.paths)}: the pair would need roughly "
            f"{predicted / 1e9:.1f} GB, but only {budget / 1e9:.1f} GB is budgeted. "
            f"Export a shorter capture, free memory, or pass max_bytes=0 to override.")


def _descending_steps(times: np.ndarray) -> int:
    """Places where `times` steps back, checked `_TIMES_CHUNK` steps at a time."""
    n = 0
    for i in range(0, max(0, times.size - 1), _TIMES_CHUNK):
        j = min(i + _TIMES_CHUNK, times.size - 1)
        n += int(np.count_nonzero(times[i + 1:j + 1] < times[i:j]))
    return n


def time_order(times: np.ndarray) -> tuple:
    """``(times in time order, import warning)`` for one version-0 channel. The warning is
    "" when the times already ascend; otherwise the times are returned sorted (stable)."""
    back = _descending_steps(times)
    if not back:
        return times, ""
    return (np.sort(times, kind="stable"),
            f"the transition times step back at {back:,} place{'s' if back != 1 else ''}; "
            f"they are sorted into time order")


def begin_times_note(clock_begin: float, data_begin: float, rate: int) -> str:
    """The import warning for two version-0 channels whose header begin times differ by
    more than a sample period; "" otherwise."""
    period = 1.0 / rate if rate > 0 else 0.0
    if abs(clock_begin - data_begin) <= period:
        return ""
    return (f"the two files start at different times ({clock_begin:.9g} s and "
            f"{data_begin:.9g} s); both are read on one timeline from the earlier start")


def trailing_bytes_note(blob_bytes: int, n: int) -> Optional[str]:
    """The import warning for a version-0 blob of `blob_bytes` bytes holding more than
    the `n` transitions its header counts, or None when it holds no more."""
    extra = int(blob_bytes) - V0_HEADER.size - 8 * int(n)
    if extra <= 0:
        return None
    return (f"{extra:,} byte{'s' if extra != 1 else ''} past the {int(n):,} transitions "
            f"the header counts {'are' if extra != 1 else 'is'} ignored")


def rate_channels(paths: Sequence[str], max_times: Optional[int] = None
                  ) -> Tuple[List[Tuple[str, DigitalChannel]], list]:
    """Each version-0 file of `paths` read (:func:`read_channel`, whole, or with `max_times`
    only its first `max_times` times) as (its label, its channel), the channel's times
    finite and in time order, with the import warnings that reading gives: [(source,
    message)] for its header (:func:`read_header`), bytes past the transitions it counts (a
    whole read), times that are not finite (skipped) and times out of order (sorted). The
    labels are :func:`channel_labels`', one per file."""
    chans, notes = [], []
    for label, path in zip(channel_labels(paths), paths):
        src = import_notes.source_name(path)
        ch = read_channel(path, max_times)
        notes += [(src, n) for n in ch.notes]
        note = (trailing_bytes_note(os.path.getsize(path), ch.times_s.size)
                if max_times is None else None)
        if note:
            notes.append((src, note))
        ch.times_s, gone, first = drop_nonfinite(ch.times_s)
        if gone:
            notes.append((src, skipped_times_note(gone, first)))
        ch.times_s, note = time_order(ch.times_s)
        if note:
            notes.append((src, note))
        chans.append((label, ch))
    return chans, notes


def channel_labels(paths: Sequence[str]) -> List[str]:
    """One distinct label per file of `paths`: its base name, or, when two files share a base
    name, each file's path as given."""
    names = [import_notes.source_name(p) for p in paths]
    if len(set(names)) == len(names):
        return names
    return [os.fsdecode(os.fspath(p)) for p in paths]


def rate_reading(times: Mapping[str, np.ndarray], begins: Sequence[float],
                 declared: Sequence[Declared], source: str) -> RateReading:
    """The rate reading of version-0 channels' `times` (seconds, finite, in time order, by
    name) whose headers begin at `begins`: `timebase.infer_rate` over every time at the
    float's own precision, at the first of `declared` (typed, or the file's) when given;
    sample 0 is the grid's sample nearest the capture start, the earliest begin time or
    time. ValueError naming `source` when the times give no rate."""
    origin = min([*begins, *(float(t[0]) for t in times.values() if t.size)])
    reading = infer_rate(times, precision={k: Precision("float", origin=origin) for k in times},
                         unit=Fraction(1), source=source, declared=declared)
    return reading.at(origin)


def typed(sample_rate_hz: Optional[int]) -> List[Declared]:
    """The declared rates of a rate typed in Open Capture: it, or none."""
    return [Declared(Fraction(sample_rate_hz), "typed")] if sample_rate_hz else []


def _pair_notes(clock_path: str, data_path: str, clk: DigitalChannel, dat: DigitalChannel,
                rate: int) -> list:
    """The import warnings of one `load_capture` on the pair's headers: [(source,
    message)], the source the pair's."""
    out = []
    pair = f"{import_notes.source_name(clock_path)} + {import_notes.source_name(data_path)}"
    note = begin_times_note(clk.begin_time, dat.begin_time, rate)
    if note:
        out.append((pair, note))
    ends = v0_ends_note([(import_notes.source_name(clock_path), clk.end_time),
                         (import_notes.source_name(data_path), dat.end_time)])
    if ends:
        out.append((pair, ends))
    return out


def skipped_times_note(gone: int, first: int) -> str:
    """The import warning for `gone` version-0 transition times that are not finite and
    were skipped, the first being transition `first` + 1. A v0 channel stores only
    transition times, each toggling the level, so a skipped one leaves the channel's
    level inverted from there on."""
    return (f"{gone:,} transition time{'s' if gone != 1 else ''} "
            f"that {'are' if gone != 1 else 'is'} not a finite number "
            f"(the first is transition {first + 1:,}) "
            f"{'were' if gone != 1 else 'was'} skipped; each skipped transition inverts "
            f"the channel's level from there on, so its decode is unreliable")


def load_capture(clock_path: str, data_path: str, sample_rate_hz: Optional[int] = None,
                 max_bytes: int | None = None) -> Capture:
    """Read a clock + data channel pair into a :class:`Capture`, at the rate
    :func:`rate_reading` reads: `sample_rate_hz` typed, or with None the rate every time of
    both files gives.

    `max_bytes` is :func:`check_budget`'s, which raises :class:`BinTooLargeError` before
    either file is read when the pair is over the budget.

    A header begin time that is not finite raises ValueError naming the file, and so does
    a time more than 2**63 samples from the capture start, and times that give no rate
    (naming the Open Capture dialog). Import warnings (import_notes) report what
    :func:`rate_channels` reads, the rate reading's notes (times off the grid read, a guess,
    the rates the times allow), times outside a header's bounds (:func:`bounds_note`),
    transitions that land on one sample, and two files that start at different times. A
    `sample_rate_hz` below 1 Hz, above `timebase.MAX_RATE_HZ` or not a number raises
    ValueError, and so does a clock file that is also the data file."""
    if sample_rate_hz is not None:
        check_rate(sample_rate_hz, clock_path)
    require_distinct(clock_path, os.path.realpath(clock_path), os.path.realpath(data_path),
                     "file")
    check_budget(clock_path, data_path, max_bytes)
    chans, notes = rate_channels((clock_path, data_path))
    (_, clk), (_, dat) = chans
    pair = f"{import_notes.source_name(clock_path)} + {import_notes.source_name(data_path)}"
    reading = rate_reading({name: ch.times_s for name, ch in chans},
                           [ch.begin_time for _, ch in chans], typed(sample_rate_hz), pair)
    notes += [(pair, n) for n in reading.notes]
    notes += _pair_notes(clock_path, data_path, clk, dat, reading.rate_hz)
    sampled = []
    for path, ch in ((clock_path, clk), (data_path, dat)):
        try:
            sampled.append(reading.samples(ch.times_s))
        except TimeRangeError as e:
            raise ValueError(f"{path}: {e}") from None
    cap = Capture(
        clock_edges=sampled[0],
        data_edges=sampled[1],
        initial_clock=clk.initial_state,
        initial_data=dat.initial_state,
        sample_rate_hz=reading.rate_hz,
        source=f"{clock_path} + {data_path}",
        rate_how=reading.how,
    )
    for path, edges in ((clock_path, cap.clock_edges), (data_path, cap.data_edges)):
        same = repeats(edges)
        if same:
            notes.append((import_notes.source_name(path),
                          same_sample_note(same, reading.rate_hz)))
    for source, message in notes:
        import_notes.warn(source, message)
    return cap


def write_capture(capture: Capture, clock_path: str, data_path: str) -> None:
    """Write a :class:`Capture` out as a clock + data channel pair, both headers ending at
    the capture's end (:attr:`Capture.duration_s`)."""
    rate = capture.sample_rate_hz
    write_channel(clock_path, capture.initial_clock,
                  capture.clock_edges.astype("<f8") / rate, end_time=capture.duration_s)
    write_channel(data_path, capture.initial_data,
                  capture.data_edges.astype("<f8") / rate, end_time=capture.duration_s)
