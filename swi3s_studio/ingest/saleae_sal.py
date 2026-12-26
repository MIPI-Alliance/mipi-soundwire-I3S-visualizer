"""Reader for the Saleae Logic 2 ``.sal`` project file.

A ``.sal`` is a ZIP containing ``meta.json`` + one ``digital-N.bin`` per captured
digital channel (and analog files). ``meta.json`` gives the digital sample rate
and the channel <-> file mapping. Each ``digital-N.bin`` begins with the
``<SALEAE>`` header; we decode both **version 0** (the documented export layout,
absolute transition times) and **versions 3 and 4** (Logic 2's compressed internal
format, per-block sample deltas — see ``saleae_v3``; 4 is the
same format with only the version field bumped). Other versions raise
UnsupportedSaleaeVersion with guidance to export Binary/CSV.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import struct
import sys
import zipfile
import zlib
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, List, Optional, Sequence

import numpy as np

from .. import import_notes
from ..nputil import searchsorted
from . import saleae_binary, saleae_v3
from .capture import Capture, hold_edges
from .timebase import (
    MAX_RATE_HZ,
    OPEN_CAPTURE,
    Declared,
    Precision,
    TimeRangeError,
    check_rate,
    declared_rate,
    drop_nonfinite,
    repeats,
    require_distinct,
    same_sample_note,
)

logger = logging.getLogger(__name__)


@dataclass
class SalInfo:
    # the declared rate (`timebase.declared_rate`): meta.json's and the channels' headers',
    # decided
    sample_rate_hz: int
    # device-channel -> "digital-N.bin" name
    digital_files: Dict[int, str] = field(default_factory=dict)
    # device-channel numbers of enabled digital channels, in order
    channels: List[int] = field(default_factory=list)
    # what reading meta.json and the headers passed over or assumed, as import warning texts
    notes: List[str] = field(default_factory=list)
    # what the rates meta.json and the headers declare gave, as import warning texts: each
    # declared rate that is not used; a typed rate replaces these and the decision
    rate_notes: List[str] = field(default_factory=list)
    # the decision's notes (`timebase.declared_rate`), without the members' times
    decided: List[str] = field(default_factory=list)
    # meta.json's rate (0: none) and each channel's header rate, as read
    meta_rate_hz: int = 0
    header_rates: Dict[int, int] = field(default_factory=dict)


@dataclass
class SalCost:
    """Predicted memory cost of opening a .sal, WITHOUT decoding it.

    A .sal is a zip of delta-coded blobs, so its decoded edge arrays can be many
    times the file size. Every figure here comes from the zip central directory
    plus a few KB of header, so the estimate itself costs nothing.
    """
    file_bytes: int                    # the .sal on disk
    uncompressed_bytes: int            # blobs once inflated (what z.read() materialises)
    est_transitions: int               # summed across the channels that will be loaded
    est_edge_bytes: int                # uint64 edge arrays built from them
    sample_rate_hz: int
    per_channel: Dict[int, int] = field(default_factory=dict)   # channel -> est transitions
    # Every priced channel is a v3/v4 block chain, so a window streams instead of
    # inflating the blob (see window_peak_bytes).
    streamable: bool = True

    @property
    def est_peak_bytes(self) -> int:
        """Rough peak RSS for a whole-file open: the inflated blobs and the edge
        arrays are both live at once (the blob is only released after the last
        channel is decoded), plus the decoder's own working set.

        THE EDGE TERM CARRIES THE DECODE TRANSIENT (`_WHOLE_FILE_TRANSIENT`) and the
        blob term does not: the inflated blob is one flat allocation. A whole-channel
        decode counts the transitions, then decodes `saleae_v3.STREAM_CHUNK` bytes of run
        at a time straight into the one output (saleae_v3.read_bytes), so what is live is
        the output plus one chunk's decode. A windowed open is priced by
        :meth:`window_peak_bytes` instead.
        """
        return int(self.uncompressed_bytes + self.est_edge_bytes * _WHOLE_FILE_TRANSIENT)

    def window_peak_bytes(self, model: "SalWindowModel", window: tuple) -> int:
        """Rough peak for the window ``(start, end)`` samples: the streaming model of
        `model` (:meth:`SalWindowModel.peak_bytes`, priced by the blocks the window
        decodes, plus the whole read of any channel whose chain did not walk) when
        every channel is a v3/v4 blob, else the whole-file peak (a v0 blob is read
        whole whatever the window)."""
        if not self.streamable:
            return self.est_peak_bytes
        return model.peak_bytes(int(window[0]), int(window[1]))

    def summary(self) -> str:
        def gb(n: int) -> str:
            return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"
        return (f"{gb(self.file_bytes)} on disk -> {gb(self.uncompressed_bytes)} "
                f"uncompressed, ~{self.est_transitions:,} transitions "
                f"(~{gb(self.est_edge_bytes)} of edge arrays); "
                f"estimated peak ~{gb(self.est_peak_bytes)}")


# One transition costs 8 bytes in the uint64 edge array the decoder walks.
_EDGE_BYTES = 8
# A v3 transition is one base-128 varint: >= 1 byte, and on a fast bus the great
# majority are exactly 1 (small deltas). Counting payload bytes therefore gives an
# UPPER bound on the transition count, which is the safe direction for a guard.
_V3_BYTES_PER_TRANSITION = 1.0
# A v0 blob is a fixed-width table of f64 transition times.
_V0_BYTES_PER_TRANSITION = 8.0


def estimate_cost(path: str, channels: Optional[List[int]] = None) -> SalCost:
    """Predict the memory cost of opening `path` from its zip directory alone.

    `channels` limits the estimate to the device-channels that will actually be
    loaded (default: all digital channels). Never inflates or decodes a blob.
    """
    import os

    info = read_info(path)
    want = set(info.channels if channels is None else channels)
    uncompressed = 0
    per_channel: Dict[int, int] = {}
    streamable = True
    with _zip_errors(path), zipfile.ZipFile(path) as z:
        sizes = {i.filename: i.file_size for i in z.infolist()}
        for ch, name in info.digital_files.items():
            if ch not in want:
                continue
            blob = int(sizes.get(name, 0))
            uncompressed += blob
            # Probe just the header to tell v0 (f64 table) from v3 (varint stream).
            with z.open(name) as fh:
                head = fh.read(16)
            per_tr = _V3_BYTES_PER_TRANSITION
            version = (int.from_bytes(head[8:12], "little")
                       if len(head) >= 12 and head[:8] == saleae_binary.SALEAE_MAGIC else -1)
            if version == 0:
                per_tr = _V0_BYTES_PER_TRANSITION
            if version not in saleae_binary.V3_LIKE_VERSIONS:
                streamable = False
            per_channel[ch] = int(blob / per_tr) if per_tr else 0
    est_tr = sum(per_channel.values())
    return SalCost(file_bytes=int(os.path.getsize(path)),
                   uncompressed_bytes=uncompressed,
                   est_transitions=est_tr,
                   est_edge_bytes=est_tr * _EDGE_BYTES,
                   sample_rate_hz=info.sample_rate_hz,
                   per_channel=per_channel,
                   streamable=streamable)


def _avail_from_proc_meminfo() -> int:
    """`MemAvailable` from /proc/meminfo (Linux), or 0. The kernel's own estimate of what a
    new allocation can have without swapping."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024        # reported in kB
    except Exception:
        pass
    return 0


def _avail_from_global_memory_status() -> int:
    """`ullAvailPhys` from GlobalMemoryStatusEx (Windows), or 0.

    Windows has no `sysconf`; this is the stdlib route there when psutil is absent (see
    available_memory_bytes).
    """
    if sys.platform != "win32":                     # mypy narrows on this, and so must we:
        return 0                                    # ctypes.windll does not exist elsewhere
    try:
        import ctypes
        from ctypes import wintypes

        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD),
                        ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullAvailPhys)
    except Exception:
        pass
    return 0


def _avail_from_vm_stat() -> int:
    """Free + inactive + speculative pages from `vm_stat` (macOS), or 0.

    macOS publishes no `SC_AVPHYS_PAGES`, so this is the stdlib route. INACTIVE pages are
    counted because Darwin will hand them to a new allocation rather than swap.
    Excludes purgeable/compressed accounting — this is a floor, not a model.
    """
    try:
        import re
        import subprocess
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r"page size of (\d+) bytes", out)
        page = int(m.group(1)) if m else 4096
        total = 0
        for key in ("Pages free", "Pages inactive", "Pages speculative"):
            m = re.search(rf"^{key}:\s+(\d+)\.", out, re.M)
            if m:
                total += int(m.group(1))
        return total * page
    except Exception:
        return 0


def available_memory_bytes() -> int:
    """Best-effort physical memory available for a load, or 0 if unknown.

    Prefers genuinely free memory over total RAM: a 24 GB box with 20 GB in use
    cannot absorb an 18 GB load.

    EVERY PLATFORM HAS A STDLIB ROUTE, not just psutil (a declared dependency and the
    accurate path): sysconf `SC_AVPHYS_PAGES` or /proc/meminfo on Linux,
    GlobalMemoryStatusEx on Windows (no `sysconf`), and vm_stat on macOS (no
    `SC_AVPHYS_PAGES`).
    """
    try:                                        # psutil is the accurate path
        import psutil
        return int(psutil.virtual_memory().available)
    except Exception:
        pass
    try:                                        # POSIX: free pages * page size (Linux only)
        import os
        if sys.platform != "win32":             # Windows has no sysconf
            names = os.sysconf_names
            if "SC_AVPHYS_PAGES" in names and "SC_PAGE_SIZE" in names:
                avail = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
                if avail > 0:
                    return int(avail)
    except Exception:
        pass
    for probe in (_avail_from_proc_meminfo,          # Linux, if sysconf was unavailable
                  _avail_from_global_memory_status,  # Windows
                  _avail_from_vm_stat):              # macOS
        got = probe()
        if got > 0:
            return int(got)
    return 0


def total_memory_bytes() -> int:
    """Total physical RAM, or 0 if unknown.

    A weaker figure than `available_memory_bytes` and used only when that one fails: it says
    nothing about what is already in use. It is readable from the stdlib on every
    platform. See memory_budget.
    """
    try:
        import os
        if sys.platform != "win32":                     # Linux and macOS both publish these
            names = os.sysconf_names
            if "SC_PHYS_PAGES" in names and "SC_PAGE_SIZE" in names:
                total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
                if total > 0:
                    return int(total)
    except Exception:
        pass
    if sys.platform != "win32":                         # see _avail_from_global_memory_status
        return 0
    try:                                                # Windows
        import ctypes
        from ctypes import wintypes

        class _MEMSTAT(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        stat = _MEMSTAT()
        stat.dwLength = ctypes.sizeof(_MEMSTAT)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys)
    except Exception:
        pass
    return 0


# Fraction of TOTAL RAM allowed when total is known but free is not. Lower than
# _MEM_HEADROOM because it is a weaker figure: some unknown share of that total is already
# spoken for, and this has to be safe on a machine that is mostly full.
_UNKNOWN_TOTAL_FRACTION = 0.25
# The total this ASSUMES when even total RAM is unreadable — a deliberately small machine.
# Budget when NOTHING about memory can be read is then the same rule applied to that
# assumption, which is what keeps the tiers consistent: a weaker reading can never buy a
# BIGGER load. An explicit max_bytes (or max_bytes=0 to opt out) overrides it.
_ASSUMED_TOTAL_WHEN_UNKNOWN = 4 << 30
_UNKNOWN_BUDGET = int(_ASSUMED_TOTAL_WHEN_UNKNOWN * _UNKNOWN_TOTAL_FRACTION)
# Predicted peak past which the Open Capture dialog calls a load LARGE (large_load_bytes).
# It informs and does not refuse; memory_budget refuses, and a running decode is watched
# (decode_memory_floor).
_LARGE_LOAD = 8 << 30


def large_load_bytes() -> int:
    """The predicted peak above which an open is labelled large (and may be slow) rather
    than refused; memory_budget() is what refuses."""
    return _LARGE_LOAD

# How the last budget was derived, for callers that report a guard running in a degraded
# mode. Set by memory_budget.
_BUDGET_SOURCE = "not computed yet"


def budget_source() -> str:
    """A short phrase describing how the last `memory_budget()` figure was obtained.

    The UI uses it to tell the user when the memory guard is working from a weaker
    reading than free RAM.
    """
    return _BUDGET_SOURCE


# Warn ONCE per process, not per open: the guard is consulted on every capture open and on
# every window prompt.
_WARNED_DEGRADED = False


def _warn_degraded_budget(source: str) -> None:
    global _WARNED_DEGRADED
    if _WARNED_DEGRADED:
        return
    _WARNED_DEGRADED = True
    logger.warning(
        "large-capture memory guard is using %s. Free memory could not be read, so the "
        "guard is working from a weaker figure and may allow a load this machine cannot "
        "hold. Installing psutil (a declared dependency: pip install -r requirements.txt) "
        "restores the accurate reading.", source)


def memory_budget(max_bytes: Optional[int] = None) -> int:
    """The peak-memory budget a capture open is allowed, in bytes.

    ONE definition, shared by the loader's guard and the UI's window prompt.

    A positive `max_bytes` overrides the computed budget. `0`/`None` mean "no explicit
    cap", and this returns the computed budget for them — opting OUT of the guard
    entirely is the caller's job (load_capture short-circuits on `max_bytes == 0`
    before asking), because a budget function has no way to express "unlimited"
    without handing back a number that silently disables the check.

    IT IS A QUESTION OF CAPACITY ONLY. large_load_bytes() is a label the dialog shows,
    not a refusal (see _LARGE_LOAD).

    WHEN FREE MEMORY CANNOT BE READ IT DEGRADES IN STEPS, and says which one it took
    (`budget_source`). Free RAM, then a quarter of TOTAL RAM, then a small constant, each a
    weaker reading than the last, and each used only when the one before it cannot be read.
    They are not ordered by size: a quarter of total RAM can exceed 60% of what is free, and
    the constant exceeds a quarter of a 2 GB machine.
    """
    global _BUDGET_SOURCE
    if max_bytes:
        _BUDGET_SOURCE = "caller-specified max_bytes"
        return int(max_bytes)
    avail = available_memory_bytes()
    if avail > 0:
        _BUDGET_SOURCE = "free memory"
        return int(avail * _MEM_HEADROOM)
    total = total_memory_bytes()
    if total > 0:
        _BUDGET_SOURCE = (f"{_UNKNOWN_TOTAL_FRACTION:.0%} of total RAM "
                          "(free memory unreadable — is psutil installed?)")
        _warn_degraded_budget(_BUDGET_SOURCE)
        return int(total * _UNKNOWN_TOTAL_FRACTION)
    # Fail CLOSED when memory is unknown: a guard that silently disables itself is worse
    # than none, because the caller believes it is protected.
    _BUDGET_SOURCE = "a conservative fixed budget (no memory reading available at all)"
    _warn_degraded_budget(_BUDGET_SOURCE)
    return _UNKNOWN_BUDGET


# The free memory a running decode must leave: past this the watchdog stops it (Session).
# A decode's own growth (the audio it produces) cannot be predicted before it runs, so it is
# watched instead: 10% of total RAM and at least 1 GiB, the point where macOS starts
# compressing memory well before it swaps.
_DECODE_FLOOR_FRACTION = 0.10
_DECODE_FLOOR_MIN = 1 << 30


def decode_memory_floor() -> int:
    """Free memory, in bytes, a running decode is stopped to keep, or 0 if free memory cannot
    be read (then there is nothing to watch with)."""
    if available_memory_bytes() <= 0:
        return 0
    total = total_memory_bytes()
    return max(_DECODE_FLOOR_MIN, int(total * _DECODE_FLOOR_FRACTION)) if total > 0 \
        else _DECODE_FLOOR_MIN


# Never plan to consume ALL free memory: the decode, the audio store and Qt itself
# still need room, and an allocation that exactly fills RAM thrashes rather than fails.
_MEM_HEADROOM = 0.6
# Peak/final ratio for a streaming windowed decode: a channel's in-window int64 edges
# and their concatenation are live at once, while the channel decoded first is kept.
# The rebase to the window start is done in place. An upper bound, enforced by
# test_a_window_of_a_one_block_channel_peaks_within_the_guard.
_STREAM_TRANSIENT = 2.0
# Peak/final ratio for a whole-file decode: the output plus one block's int64 deltas, and
# one block can be the whole channel. See SalCost.est_peak_bytes.
_WHOLE_FILE_TRANSIENT = 2.0
# Delta-run bytes a streaming decode inflates and decodes at a time, whatever the
# block's size: a block can be the whole channel.
_STREAM_CHUNK = saleae_v3.STREAM_CHUNK
# Peak working set of decoding one chunk, per byte of delta run in it: the int64 deltas,
# their positions and the code-boundary masks. An upper bound, enforced by
# test_a_window_of_a_one_block_channel_peaks_within_the_guard. A constant whatever the
# window.
_STREAM_DECODE_BYTES_PER_BYTE = 24
# Fixed working set of a streaming decode whatever the window: the zip member's reader
# and inflater, one block header at a time and the small per-call arrays. An upper bound,
# enforced by test_a_window_of_a_one_block_channel_peaks_within_the_guard.
_STREAM_FIXED_BYTES = 1 << 20


def window_peak_bytes(edge_bytes: int, max_block_bytes: int = _STREAM_CHUNK) -> int:
    """Rough peak of a streaming windowed decode whose in-window edge arrays are at most
    `edge_bytes`: those edges times `_STREAM_TRANSIENT`, plus the decode of one chunk,
    the smaller of `_STREAM_CHUNK` and the largest block (`max_block_bytes`, its
    delta-run bytes), plus `_STREAM_FIXED_BYTES`. `edge_bytes` comes from
    :meth:`SalWindowModel.edge_bytes`."""
    chunk = min(max(0, int(max_block_bytes)), _STREAM_CHUNK)
    return (int(max(0, int(edge_bytes)) * _STREAM_TRANSIENT)
            + chunk * _STREAM_DECODE_BYTES_PER_BYTE + _STREAM_FIXED_BYTES)


@dataclass
class SalWindowModel:
    """What a windowed open of a .sal costs, from one header walk of each channel:
    the capture's length in samples, the largest block's delta-run bytes, and each
    channel's :class:`saleae_v3.BlockIndex`.

    A window is priced by the blocks it decodes, not by its share of the capture: a
    v3 transition is at least one byte of delta run and at least one sample, so a
    channel holds at most ``min(bytes of the blocks overlapping the window, samples in
    the window)`` transitions in it. Shared by the loader's guard and the Open Capture
    probe.

    A channel the header walk refuses is named in `notes`, and a load of it is refused; a
    version-0 channel has no block chain, and a window of a capture holding one is read
    whole (:attr:`SalCost.streamable`)."""
    span_samples: int = 0
    max_block_bytes: int = 0
    channels: Dict[int, saleae_v3.BlockIndex] = field(default_factory=dict)
    block_bytes: Dict[int, int] = field(default_factory=dict)   # each streamed channel's largest
    # The import warnings the chains' headers give (saleae_v3.Chain.notes, saleae_v3.ends_note);
    # a model taken by `of` carries none.
    notes: List[str] = field(default_factory=list)

    def edge_bytes(self, s0: int, s1: int) -> int:
        """Upper bound on the in-window edge arrays of ``[s0, s1)``, summed over the
        channels."""
        s0, s1 = int(s0), int(s1)
        total = 0
        for idx in self.channels.values():
            end = int(idx.ends[-1]) if idx.ends.size else 0
            samples = max(0, min(s1, end) - s0)
            total += min(idx.bytes_overlapping(s0, s1), samples)
        return total * _EDGE_BYTES

    def of(self, channels: Sequence[int]) -> "SalWindowModel":
        """The model of `channels` alone (the two a Link loads), as window_model of them
        gives it."""
        keep = set(channels)
        idx = {ch: i for ch, i in self.channels.items() if ch in keep}
        big = {ch: b for ch, b in self.block_bytes.items() if ch in keep}
        return SalWindowModel(span_samples=self.span_samples,
                              max_block_bytes=max(big.values(), default=0),
                              channels=idx,
                              block_bytes=big)

    def peak_bytes(self, s0: int, s1: int) -> int:
        """Rough peak of a windowed decode of ``[s0, s1)``: :func:`window_peak_bytes` of
        the channels' edges in it."""
        return window_peak_bytes(self.edge_bytes(s0, s1), self.max_block_bytes)


def _v3_chains(path: str, info: "SalInfo", channels: Sequence[int]) -> Dict[int, tuple]:
    """``{channel: (chain, blob bytes)}`` from one header walk of each channel's blob
    (:func:`saleae_v3.walk_headers`). Where the walk raises, the chain is its exception
    (:func:`_version_0` tells a version-0 blob, which has none), with blob bytes 0 when the
    blob's size cannot be read either. A windowed load walks each channel once and hands the
    result to both the guard and the decode."""
    out: Dict[int, tuple] = {}
    with zipfile.ZipFile(path) as z:
        for ch in channels:
            size = 0
            try:
                name = info.digital_files[ch]
                size = int(z.getinfo(name).file_size)
                with z.open(name) as fh:
                    out[ch] = (saleae_v3.walk_headers(saleae_v3.StreamSource(fh, size),
                                                      f"digital ch{ch}"), size)
            except (ValueError, KeyError, RuntimeError, NotImplementedError,
                    saleae_binary.UnsupportedSaleaeVersion, *saleae_v3.STREAM_ERRORS) as exc:
                out[ch] = (exc, size)
    return out


def _version_0(walked) -> bool:
    """Whether a header walk's outcome (`walked`, a chain or the walk's exception) is a
    version-0 blob, which has no block chain and is read whole."""
    return (type(walked) is saleae_binary.UnsupportedSaleaeVersion
            and walked.version == 0)


def _refusal(ch: int, walked: BaseException) -> str:
    """The import warning for channel `ch`, whose header walk raised `walked`."""
    if isinstance(walked, (ValueError, saleae_binary.UnsupportedSaleaeVersion)):
        return str(walked)
    return f"digital ch{ch}: {saleae_v3.stream_reason(walked)}"


def _model_from_chains(chains: Dict[int, tuple]) -> SalWindowModel:
    walked = {ch: c for ch, (c, _size) in sorted(chains.items())
              if isinstance(c, saleae_v3.Chain)}
    notes = [_refusal(ch, c) for ch, (c, _size) in sorted(chains.items())
             if isinstance(c, BaseException) and not _version_0(c)]
    notes += [n for ch, c in walked.items() for n in c.notes(f"digital ch{ch}")]
    end = saleae_v3.ends_note([(f"digital ch{ch}", c.end_sample) for ch, c in walked.items()])
    return SalWindowModel(span_samples=max((c.end_sample for c in walked.values()), default=0),
                          max_block_bytes=max((c.largest_run for c in walked.values()),
                                              default=0),
                          channels={ch: c.index for ch, c in walked.items()},
                          block_bytes={ch: int(c.largest_run) for ch, c in walked.items()},
                          notes=notes + ([end] if end else []))


def v0_spans(path: str, info: "SalInfo") -> Dict[int, tuple]:
    """``{channel: saleae_binary.stored_span of its blob}`` for each version-0 digital
    channel of `path` (`info` from :func:`read_info`), read from the member's header and its
    first and last stored times. Raises as stored_span does, and ValueError for an archive
    that cannot be read."""
    out: Dict[int, tuple] = {}
    with _zip_errors(path), zipfile.ZipFile(path) as z:
        for ch, name in sorted(info.digital_files.items()):
            with z.open(name) as fh:
                head = fh.read(12)
                if (len(head) < 12 or head[:8] != saleae_binary.SALEAE_MAGIC
                        or head[8:12] != bytes(4)):
                    continue
                fh.seek(0)
                out[ch] = saleae_binary.stored_span(fh, z.getinfo(name).file_size,
                                                    f"digital ch{ch}")
    return out


def window_model(path: str, channels: Optional[Sequence[int]] = None) -> SalWindowModel:
    """The :class:`SalWindowModel` of `channels` (default: all digital channels), from
    one header walk of each. Its `span_samples` is 0 when no channel is a v3 chain."""
    info = read_info(path)
    return _model_from_chains(
        _v3_chains(path, info, list(info.channels if channels is None else channels)))


def _dig(meta: dict, *path, default=None):
    cur = meta
    for k in path:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return default
    return cur


# The largest meta.json read: a project's is a few hundred KB, and reading it is
# bounded before anything is priced.
_META_MAX_BYTES = 8 << 20


def _whole_number(value) -> Optional[int]:
    """`value` as an int when it is a whole number (an int of any size, an integral float,
    or a string of either), else None. A bool, NaN, infinity and a fraction are not."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)                      # exact, whatever the size
        except ValueError:
            pass
    try:
        number = float(value) if isinstance(value, (float, str)) else None
    except (ValueError, OverflowError):
        return None
    if number is None or number != number or number in (float("inf"), float("-inf")):
        return None
    return int(number) if number == int(number) else None


@contextlib.contextmanager
def _zip_errors(path: str, what: str = "a .sal capture"):
    """Raise ValueError naming `path` for what a damaged zip, blob or meta.json raises
    (a bad archive, a corrupt deflate stream, a missing entry, an unreadable or too deeply
    nested meta.json, a read error), so the caller sees the file and not the codec. An
    OSError naming a file (the path cannot be opened: missing, a directory, no permission,
    a link loop, a name too long, a path through a file) and a ValueError pass through."""
    try:
        yield
    except OSError as e:
        if e.filename is not None:
            raise
        raise ValueError(f"{path}: cannot read as {what} ({type(e).__name__}: {e})") from None
    except (zipfile.BadZipFile, zlib.error, EOFError, KeyError, RuntimeError,
            NotImplementedError, OverflowError) as e:     # RuntimeError: encrypted, too deep
        reason = e.args[0] if isinstance(e, KeyError) and e.args else e
        raise ValueError(f"{path}: cannot read as {what} "
                         f"({type(e).__name__}: {reason})") from None


# The fixed prefix of a Logic-written version-3/4 digital blob, through its sample rate:
# magic, version (8), type (12), the metadata flag (16, 1) and the f64 rate (17).
_RATE_PREFIX = struct.Struct("<8sIIBd")


def _header_rate(prefix: bytes) -> tuple:
    """``(rate, note)`` a digital member's first `_RATE_PREFIX.size` bytes declare. A
    prefix of the Logic layout (version 3 or 4, digital type, flag 1) gives its rate when
    that is a whole number of hertz from 1 to `MAX_RATE_HZ`, else a note and no rate; any
    other prefix (version 0, a blob with no metadata) declares no rate."""
    if len(prefix) < _RATE_PREFIX.size:
        return None, None
    magic, version, ctype, flag, rate = _RATE_PREFIX.unpack_from(prefix)
    if (magic != saleae_binary.SALEAE_MAGIC or version not in saleae_binary.V3_LIKE_VERSIONS
            or ctype != saleae_binary.V3_TYPE_DIGITAL or flag != 1):
        return None, None
    whole = _whole_number(rate)
    if whole is None or not 1 <= whole <= MAX_RATE_HZ:
        return None, (f"its header's sample rate {rate!r} is not a whole number of hertz "
                      f"from 1 to {MAX_RATE_HZ:,.0f}")
    return whole, None


def read_info(path: str) -> SalInfo:
    """The declared sample rate (`timebase.declared_rate`), digital channels and import notes
    of a .sal, from its meta.json and the fixed prefix of each digital member
    (:func:`_header_rate`). A file that is not a readable zip with a JSON meta.json raises
    ValueError naming it; a member whose prefix cannot be read is noted and declares no
    rate."""
    with _zip_errors(path):
        with zipfile.ZipFile(path) as z:
            with z.open("meta.json") as fh:
                raw = fh.read(_META_MAX_BYTES + 1)
            names = set(z.namelist())
            info = _read_meta(path, raw, names)
            del raw
            for ch in info.channels:
                try:
                    with z.open(info.digital_files[ch]) as fh:
                        prefix = fh.read(_RATE_PREFIX.size)
                except saleae_v3.STREAM_ERRORS + (RuntimeError, NotImplementedError) as e:
                    info.notes.append(f"digital ch{ch}: {saleae_v3.stream_reason(e)}; its "
                                      f"header gives no rate")
                    continue
                rate, note = _header_rate(prefix)
                if note:
                    info.rate_notes.append(f"digital ch{ch}: {note}")
                if rate is not None:
                    info.header_rates[ch] = rate
    info.sample_rate_hz, info.decided = declared_rate(info.meta_rate_hz, info.header_rates)
    return info


def _read_meta(path: str, raw: bytes, names: set) -> SalInfo:
    """The SalInfo meta.json gives (`raw`, of an archive holding `names`), its rate
    meta.json's alone, with a rate note for a rate field that is no rate."""
    if len(raw) > _META_MAX_BYTES:
        raise ValueError(f"{path}: meta.json is larger than {_META_MAX_BYTES:,} bytes")
    try:
        meta = json.loads(raw)
    except ValueError as e:                        # not JSON, not UTF-8, a huge integer
        raise ValueError(f"{path}: meta.json is not readable JSON ({e})") from None
    notes: List[str] = []
    rate_notes: List[str] = []
    rate_raw = _dig(meta, "data", "legacySettings", "sampleRate", "digital", default=0)
    sample_rate = _whole_number(rate_raw or 0)
    if sample_rate is None or not 0 <= sample_rate <= MAX_RATE_HZ:
        rate_notes.append(f"meta.json sampleRate {rate_raw!r:.60} is not a whole number of "
                          f"hertz from 1 to {MAX_RATE_HZ:,.0f}")
        sample_rate = 0
    # binData[i] maps a per-channel file to its device channel & type. It mixes
    # Digital and Analog entries (and the file name isn't positional), so key off
    # entry["type"]=="Digital" and entry["file"].
    digital_files: Dict[int, str] = {}
    bin_data = _dig(meta, "binData", default=[]) or []
    named = False                          # a note says the file names give the channels
    if not isinstance(bin_data, list):
        notes.append("meta.json binData is not a list; the digital-N.bin file names "
                     "are used")
        bin_data, named = [], True
    unusable: List[str] = []
    repeated: List[str] = []
    for entry in bin_data:
        if not isinstance(entry, dict) or entry.get("type") != "Digital":
            continue
        name = str(entry.get("file", "")).lstrip("./")
        channel = _whole_number(entry.get("deviceChannel"))
        if name in names and channel is not None:
            if channel in digital_files:
                repeated.append(f"{name} (channel {channel})")
            else:
                digital_files[channel] = name
        else:
            unusable.append(name or "(no file)")
    if repeated:
        n = len(repeated)
        notes.append(f"{n} digital channel entr{'ies' if n != 1 else 'y'} in meta.json "
                     f"repeat{'' if n != 1 else 's'} a device channel already listed and "
                     f"{'are' if n != 1 else 'is'} skipped: "
                     f"{', '.join(repeated[:4])}{' …' if n > 4 else ''}")
    if unusable:
        n = len(unusable)
        notes.append(f"{n} digital channel entr{'ies' if n != 1 else 'y'} in meta.json "
                     f"name{'' if n != 1 else 's'} no file in the archive or no device "
                     f"channel and {'are' if n != 1 else 'is'} skipped: "
                     f"{', '.join(unusable[:4])}{' …' if n > 4 else ''}")
    # Fall back to positional digital-N.bin if binData is absent/uninformative, and say so.
    if not digital_files:
        i = 0
        while f"digital-{i}.bin" in names:
            digital_files[i] = f"digital-{i}.bin"
            i += 1
        if digital_files and not named:
            notes.append("meta.json binData lists no usable digital channel; the channel "
                         "numbers are taken from the digital-N.bin file names")
    channels = sorted(digital_files)
    return SalInfo(sample_rate_hz=sample_rate, digital_files=digital_files, channels=channels,
                   notes=notes, rate_notes=rate_notes, meta_rate_hz=sample_rate)


def _decode_channel(data: bytes, label: str, window=None, src: str = ""):
    """Decode one digital-N blob to (initial_state, times_s, samples, begin_time, end).

    For version 0 `times_s` is the transition times in seconds, `begin_time` is the
    recorded capture-start time and `end` the header's end time in seconds (None when it is
    no bound; `samples` is None); for version 3 `end` is the chain's end sample and
    `samples` is the transition sample numbers from capture start, strictly inside
    `window` when one is given, and the initial state is the level at the window's start
    (`times_s` is None, `begin_time` 0.0). The v0 seconds→samples conversion is deferred to
    load_capture so v0 and v3 channels share ONE capture-start origin: a v3 channel's
    sample 0 IS the v0 begin_time. Raises UnsupportedSaleaeVersion for any other version.
    With `src`, the import warnings of the blob are warnings of `src`: a v0 blob holding
    bytes past the transitions its header counts, and every note of the v3 decode."""
    version = saleae_binary.peek_version(data, label)
    if version == 0:
        ch = saleae_binary.parse_channel(data, f"{src}: {label}" if src else label)
        note = saleae_binary.trailing_bytes_note(len(data), ch.times_s.size)
        for text in (ch.notes + ([note] if note else [])) if src else ():
            import_notes.warn(src, f"{label}: {text}")
        times = np.asarray(ch.times_s, dtype=np.float64)
        return ch.initial_state, times, None, float(ch.begin_time), ch.end_time
    if version in saleae_binary.V3_LIKE_VERSIONS:
        got = saleae_v3.read_bytes(data, window=window, label=label)
        for note in got.notes if src else ():
            import_notes.warn(src, note)
        return got.level_at_start, None, got.samples, 0.0, got.read.chain.end_sample
    raise saleae_binary.UnsupportedSaleaeVersion(version, label)


def _gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


class SalTooLargeError(MemoryError):
    """Opening this .sal is predicted to exhaust memory.

    Raised BEFORE anything is inflated or decoded, so the app can offer a windowed
    load. Carries the estimate so a caller can show the numbers and suggest a window
    size: `peak` is the figure that was compared with `available`, the whole-file
    peak or, when `window` (start, end samples) was asked for, the window's.
    `streamed` is False when a window was asked for but the channels are read whole
    whatever the window (a v0 blob).
    """

    def __init__(self, path: str, cost: "SalCost", available: int,
                 peak: Optional[int] = None, window: Optional[tuple] = None,
                 streamed: bool = True):
        self.path = path
        self.cost = cost
        self.available = int(available)
        self.peak = int(cost.est_peak_bytes if peak is None else peak)
        self.window = None if window is None else (int(window[0]), int(window[1]))
        self.streamed = bool(streamed)
        if self.window is None:
            text = (f"{path}: {cost.summary()}, but only "
                    f"{available / 1e9:.1f} GB is available for one load. Open it again "
                    f"and choose a window (Decode: From … to …) in the Open Capture "
                    f"dialog, or free memory / use a machine with more RAM.")
        elif not self.streamed:
            text = (f"{path}: {cost.summary()}, but only "
                    f"{available / 1e9:.1f} GB is available for one load, and these "
                    f"channels are read whole whatever the window. Free memory / use a "
                    f"machine with more RAM, or export a shorter capture.")
        else:
            s0, s1 = self.window
            text = (f"{path}: the window from sample {s0:,} to {s1:,} is estimated to "
                    f"peak at ~{_gb(self.peak)}, but only {available / 1e9:.1f} GB is "
                    f"available for one load (whole capture: {cost.summary()}). Choose "
                    f"a shorter window, or free memory / use a machine with more RAM.")
        MemoryError.__init__(self, text)


# The largest end of a window the readers take; an end past it is read to the capture's end.
MAX_WINDOW_END = 1 << 62


def _seconds(sample: int, rate: int) -> float:
    """`sample` / `rate` as seconds; infinite for a sample count beyond float64."""
    if abs(sample) >= 1 << 1000:
        return math.inf if sample > 0 else -math.inf
    return sample / rate


def _window_bound(src: str, name: str, v) -> int:
    """`v`, a window bound, as a whole sample number: an int is taken as it is and any
    other number rounded to the nearest sample, noted. A value that is not a number, or
    not finite, raises ValueError naming `src`."""
    if isinstance(v, (int, np.integer)) and not isinstance(v, bool):
        return int(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{src}: window: the {name} sample ({v!r}) is not a number") from None
    if not math.isfinite(f):
        raise ValueError(f"{src}: window: the {name} sample ({v}) is not a finite number")
    n = int(round(f))
    if n != f:
        import_notes.warn(src, f"the window's {name} sample {v} is not a whole sample; "
                               f"it is read as {n}")
    return n


def _normalise_window(src: str, window: tuple, rate: int) -> tuple:
    """`window` as ``(start, end)`` ints a decode can take. `window` must be a pair of
    finite numbers, else ValueError naming `src`; a bound that is not a whole number of
    samples is rounded to the nearest, noted. A start before the capture is read from
    sample 0 (noted), an end beyond what a sample count can hold is read to the end of
    the capture (noted), and an end not past the start raises ValueError.
    Session._cut reads windows the same way."""
    try:
        first, last = window
    except (TypeError, ValueError):
        raise ValueError(f"{src}: window must be a (start, end) pair of sample numbers "
                         f"(got {window!r})") from None
    s0, s1 = _window_bound(src, "start", first), _window_bound(src, "end", last)
    if s0 < 0:
        import_notes.warn(src, f"the window starts at {_seconds(s0, rate):.9g} s, before "
                               f"the capture; it is read from 0 s")
        s0 = 0
    if s1 > MAX_WINDOW_END:
        import_notes.warn(src, f"the window ends at {_seconds(s1, rate):.9g} s, past any "
                               f"capture; it is read to the end of the capture")
        s1 = MAX_WINDOW_END
    if s1 <= s0:
        raise ValueError(f"{src}: window: end_sample ({s1}) must be past start ({s0})")
    return s0, s1


def _check_window(src: str, window: tuple, span: int, rate: int) -> None:
    """Warn when `window` (start, end) samples runs past a capture `span` samples long
    (0: not known). The end is one past the window's last sample, and a window whose
    end is within 0.1 % of the span is taken as one to the end."""
    if span <= 0 or rate <= 0:
        return
    s0, s1 = int(window[0]), int(window[1])
    end_s = span / float(rate)
    if s0 >= span:
        import_notes.warn(src, f"the window starts at {s0 / rate:.9g} s, at or after the "
                               f"capture's end at {end_s:.9g} s; nothing of it is read")
    elif s1 != MAX_WINDOW_END and s1 - 1 > span + max(1, span // 1000):
        import_notes.warn(src, f"the window ends at {(s1 - 1) / rate:.9g} s, past the "
                               f"capture's end at {end_s:.9g} s; it is read to the end of "
                               f"the capture")


def _v0_clean(src: str, label: str, begin: float, times: Optional[np.ndarray]):
    """(begin time, transition times) of a decoded channel with the times that are not
    finite dropped, each noted under `src`; a v3 channel (`times` None) is returned as
    is."""
    if times is None:
        return begin, times
    times, gone, first = drop_nonfinite(times)
    if gone:
        import_notes.warn(src, f"{label}: {saleae_binary.skipped_times_note(gone, first)}")
    return begin, times


def _v0_ordered(src: str, label: str, times: Optional[np.ndarray]) -> Optional[np.ndarray]:
    """The transition times of a decoded v0 channel in time order, a channel whose times
    step back noted under `src`; a v3 channel (`times` None) is returned as is."""
    if times is None:
        return times
    times, note = saleae_binary.time_order(times)
    if note:
        import_notes.warn(src, f"{label}: {note}")
    return times


def rate_undecided(info: SalInfo) -> bool:
    """Whether a .sal's declared rates give no rate that its times could decide: meta.json
    gives none, the channels' headers disagree, and every digital channel's header gives a
    rate (no version-0 member's times weigh them)."""
    return (not info.sample_rate_hz and len(set(info.header_rates.values())) > 1
            and all(ch in info.header_rates for ch in info.channels))


def _refuse_rate(path: str, src: str, info: SalInfo) -> None:
    """Warn the declared rates' notes, then raise ValueError: the file gives no rate. When
    the channels' headers disagree, the error names each header's rate and Open Capture."""
    for note in info.rate_notes + info.decided:
        import_notes.warn(src, note)
    if len(set(info.header_rates.values())) > 1:
        named = ", ".join(f"digital ch{ch} {r:,} Hz" for ch, r in sorted(info.header_rates.items()))
        raise ValueError(f"{path}: no digital sample rate in meta.json or in the channels' "
                         f"headers, which disagree ({named}); set the sample rate in "
                         f"{OPEN_CAPTURE}")
    raise ValueError(f"{path}: no digital sample rate in meta.json or in the channels' "
                     f"headers")


def load_capture(path: str, clock_channel: int, data_channel: int,
                 sample_rate_hz: Optional[int] = None,
                 auto_clock: bool = False,
                 window: Optional[tuple] = None,
                 max_bytes: Optional[int] = None) -> Capture:
    """Build a Capture from a .sal, using the chosen clock & data channels.

    Decodes <SALEAE> version 0, 3 and 4 digital blobs (3 and 4 are one format); raises
    saleae_binary.UnsupportedSaleaeVersion for any other version or a v3 blob that does not
    decode (its subclass MalformedSaleaeV3, whose message names the channel), and ValueError
    if a channel isn't present, the clock and data channel are one channel, or the file is
    not a readable .sal (a damaged archive or meta.json raises ValueError naming it). With
    ``auto_clock`` the forwarded clock is picked as whichever of the two decoded channels
    has more transitions (it toggles every UI), so the caller needn't know the probe
    order.

    ``window`` is an optional ``(start_sample, end_sample)`` range. Only transitions
    inside it are kept — on v3 the block chain is streamed, so memory scales with the
    window rather than the capture — and the returned Capture is REBASED so the window
    starts at sample 0 (matching Capture.subcapture, so every downstream sample number
    is window-relative). Every block of a v3 channel is decoded and checked, whole or by
    window, before, inside and after it (saleae_v3), so a window's time grows with the
    file: a block that fails outside the window is an import warning naming it, and so
    is an archive member that cannot be read past the window (a deflate or CRC failure);
    one inside it raises MalformedSaleaeV3. A member that cannot be read to the window's
    end raises ValueError naming the channel and the sample its stream can be read to. A
    block level that contradicts the transitions before it, a chain longer or shorter
    than its header's block count, and two channels whose chains end at different
    samples are import warnings.

    ``max_bytes`` caps the predicted peak memory. When the estimate exceeds it,
    :class:`SalTooLargeError` is raised before any blob is inflated. Pass 0 to
    disable the check; the default consults available system memory. A ``window``
    small enough to fit is always allowed — the guard tests what will actually be
    decoded (:meth:`SalCost.window_peak_bytes`: the blocks the window overlaps), not
    the file size.

    The rate is `sample_rate_hz` when given, else the declared rate (`read_info`,
    `timebase.declared_rate`, its version-0 members' times weighing the declared rates),
    whose notes are import warnings; with neither, ValueError. Version-0 times are read at
    that rate through `timebase.infer_rate` (`saleae_binary.rate_reading`), which counts
    every time off its grid and names the rate the times give when most of a channel is
    off it.
    A v0 channel whose begin time is not finite raises ValueError naming the channel,
    and so does a time more than 2**63 samples from the capture start. Import warnings
    (import_notes) report meta.json channel entries that were skipped, v0 transition
    times that are not finite (skipped), v0 times out of order (sorted), off the sample
    grid or landing on one sample, v0 channels with different begin times, and a window
    that starts before the capture (read from sample 0) or runs past its end. A window
    whose end is not past its start raises ValueError, and so does a `sample_rate_hz` below
    1 Hz, above `timebase.MAX_RATE_HZ` or not a number.
    """
    info = read_info(path)
    src = import_notes.source_name(path)
    for note in info.notes:
        import_notes.warn(src, note)
    if sample_rate_hz:
        check_rate(sample_rate_hz, path)
    rate = int(sample_rate_hz or info.sample_rate_hz)
    # headers that disagree, with no meta.json rate, are decided by version-0 times or not at
    # all; until the times are read, the windows are read at the highest header rate
    undecided = rate <= 0 and len(set(info.header_rates.values())) > 1
    if rate <= 0 and not undecided:
        _refuse_rate(path, src, info)
    if undecided:
        rate = max(info.header_rates.values())
    for ch, role in ((clock_channel, "clock"), (data_channel, "data")):
        if ch not in info.digital_files:
            raise ValueError(f"{path}: {role} channel {ch} not in capture "
                             f"(available: {info.channels})")
    require_distinct(path, clock_channel, data_channel, "channel")
    if window is not None:
        window = _normalise_window(src, window, rate)
    # One header walk per channel, shared by the guard (the capture's length) and the
    # streaming decode (the validated chain start).
    chains = (_v3_chains(path, info, [clock_channel, data_channel])
              if window is not None else {})
    if window is not None:
        for ch, (c, _size) in sorted(chains.items()):
            if isinstance(c, BaseException) and not _version_0(c):
                with _zip_errors(path):
                    raise c
            cut = c.unreadable if isinstance(c, saleae_v3.Chain) else None
            if cut is not None and int(window[1]) > cut[0]:
                raise ValueError(
                    f"{path}: digital ch{ch} cannot be read past sample {cut[0]:,} "
                    f"({_seconds(cut[0], rate):.9g} s), inside the window: {cut[1]}. "
                    f"A window that ends by then opens")
        _check_window(src, window, _model_from_chains(chains).span_samples, rate)
    # --- pre-flight memory guard -------------------------------------------------
    # Estimate from the zip directory (no inflation) and refuse when over budget. A
    # windowed v3 load streams the blob past instead of holding it, so its cost is
    # the window's own edges, bounded by the blocks it overlaps, plus the whole read
    # of any channel whose chain did not walk.
    if max_bytes != 0:
        cost = estimate_cost(path, channels=[clock_channel, data_channel])
        budget = memory_budget(max_bytes)
        peak = cost.est_peak_bytes
        streamed = False
        if window is not None:
            model = _model_from_chains(chains)
            streamed = cost.streamable and model.span_samples > 0
            if streamed:
                peak = cost.window_peak_bytes(model, window)
        if budget > 0 and peak > budget:
            raise SalTooLargeError(path, cost, budget, peak=peak, window=window,
                                   streamed=streamed)
    with _zip_errors(path), zipfile.ZipFile(path) as z:
        def read_channel(ch: int):
            """Decode one channel. A window of a walked v3 chain streams from the member,
            every block decoded and checked, the blob never held; a whole read, or a window
            of a version-0 channel, reads the blob whole."""
            name = info.digital_files[ch]
            label = f"digital ch{ch}"
            chain, size = chains.get(ch, (None, 0))
            if window is None or not isinstance(chain, saleae_v3.Chain):
                return _decode_channel(z.read(name), label, window=window, src=src)
            with z.open(name) as fh:
                got = saleae_v3.read_stream(saleae_v3.StreamSource(fh, size), window=window,
                                            chain=chain, label=label)
            for note in got.notes:
                import_notes.warn(src, note)
            return got.level_at_start, None, got.samples, 0.0, chain.end_sample

        clk_init, clk_times, clk_samp, clk_begin, clk_end = read_channel(clock_channel)
        dat_init, dat_times, dat_samp, dat_begin, dat_end = read_channel(data_channel)
    # The channels' stated ends: v3 chains' end samples, v0 headers' end times.
    both = ((clock_channel, clk_end, clk_times), (data_channel, dat_end, dat_times))
    for ends in (saleae_v3.ends_note([(f"digital ch{ch}", e) for ch, e, t in both
                                      if t is None and e is not None]),
                 saleae_binary.v0_ends_note([(f"digital ch{ch}", e) for ch, e, t in both
                                             if t is not None])):
        if ends:
            import_notes.warn(src, ends)
    clk_begin, clk_times = _v0_clean(src, f"digital ch{clock_channel}", clk_begin, clk_times)
    dat_begin, dat_times = _v0_clean(src, f"digital ch{data_channel}", dat_begin, dat_times)
    clk_times = _v0_ordered(src, f"digital ch{clock_channel}", clk_times)
    dat_times = _v0_ordered(src, f"digital ch{data_channel}", dat_times)
    # Put both channels on one timeline. A v3 channel is already transition SAMPLES
    # from capture start (sample 0 == capture start). A v0 channel is transition TIMES
    # in seconds; convert them with origin = the capture-start time (begin_time),
    # exactly as the standalone binary loader does. Using begin_time -- NOT the
    # first-transition floor -- is what keeps a v0 channel aligned with a v3 one in a
    # mixed .sal: a negative pre-trigger begin_time would otherwise skew the two lines
    # by |begin_time|*rate samples. begin_time is the single capture start shared by
    # both channels, so any two v0 channels also stay mutually aligned; the `firsts`
    # terms keep the uint64 cast non-negative in the pathological case where a
    # begin_time somehow exceeds the channel's first edge.
    begins = [b for b, t in ((clk_begin, clk_times), (dat_begin, dat_times)) if t is not None]
    firsts = [float(t[0]) for t in (clk_times, dat_times) if t is not None and t.size]
    origin = min(begins + firsts) if (begins or firsts) else 0.0
    # The version-0 times weigh the declared rates, and are read at the rate decided
    # through the rate engine, as the .bin loader reads its pair.
    v0 = {f"digital ch{ch}": t for ch, t in ((clock_channel, clk_times),
                                             (data_channel, dat_times)) if t is not None}
    if v0 and not sample_rate_hz:
        rate, info.decided = declared_rate(
            info.meta_rate_hz, info.header_rates, v0,
            {k: Precision("float", origin=origin) for k in v0})
    if not sample_rate_hz and (rate <= 0 or undecided and not v0):
        _refuse_rate(path, src, info)
    for note in [] if sample_rate_hz else info.rate_notes + info.decided:
        import_notes.warn(src, note)
    reading = (saleae_binary.rate_reading(
        v0, begins, [Declared(Fraction(rate), "typed" if sample_rate_hz else "the file")],
        " + ".join(v0)) if v0 else None)
    for note in reading.notes if reading is not None else ():
        import_notes.warn(src, f"{' + '.join(v0)}: {note}")
    if clk_times is not None and dat_times is not None:
        note = saleae_binary.begin_times_note(clk_begin, dat_begin, rate)
        if note:
            import_notes.warn(src, f"digital ch{clock_channel} + digital ch{data_channel}: "
                                   f"{note}")

    def to_edges(ch, times, samp):
        if times is None or reading is None:
            return samp
        try:
            edges = reading.samples(times)
        except TimeRangeError as e:
            raise ValueError(f"{path}: {e}") from None
        same = repeats(edges)
        if same:
            import_notes.warn(src, f"digital ch{ch}: {same_sample_note(same, rate)}")
        return edges

    clk_edges = to_edges(clock_channel, clk_times, clk_samp)
    clk_times = clk_samp = None            # drop the v0 times once they are edges
    dat_edges = to_edges(data_channel, dat_times, dat_samp)
    dat_times = dat_samp = None
    # The forwarded clock toggles every UI, so it has the most transitions; when the
    # caller can't say which channel is which, pick the busier one as the clock.
    if auto_clock and dat_edges.size > clk_edges.size:
        clk_edges, dat_edges = dat_edges, clk_edges
        clk_init, dat_init = dat_init, clk_init
    if window is not None:
        # A v0 channel decoded its whole table, so trim it to the window here; a v3
        # channel was already seeked and this is a no-op. Then rebase both to 0 so a
        # windowed capture numbers its samples exactly like Capture.subcapture().
        s0, s1 = int(window[0]), int(window[1])

        def clip(edges, initial):
            # Rebased IN PLACE: every edge array here was built by this call, and a
            # streamed v3 channel is already inside the window, so it is not copied.
            lo = int(searchsorted(edges, s0, side="right"))
            hi = int(searchsorted(edges, s1, side="left"))
            kept = edges if (lo == 0 and hi == edges.size) else edges[lo:hi].copy()
            kept -= np.uint64(s0)                # every kept edge is > s0
            return kept, bool(initial) ^ (lo % 2 == 1)

        clk_edges, clk_init = clip(clk_edges, clk_init)
        dat_edges, dat_init = clip(dat_edges, dat_init)
    # Each line is held as checked edges before the next is, so the copy's peak is one line.
    clk_edges = hold_edges(clk_edges, f"{path}: clock_edges")
    dat_edges = hold_edges(dat_edges, f"{path}: data_edges")
    return Capture(
        clock_edges=clk_edges,
        data_edges=dat_edges,
        initial_clock=clk_init,
        initial_data=dat_init,
        sample_rate_hz=rate,
        source=str(path),
    )
