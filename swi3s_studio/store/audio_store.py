"""Audio results store + WAV export.

Organizes decoded audio samples into per-(dataport, channel) signed arrays and
writes one interleaved multichannel WAV per dataport (channels ascending, gaps
zero-filled). Multi-bit sample values come off the wire as unsigned bit patterns
of `sample_size` bits and are sign-extended (two's-complement) for playback. A
1-bit `sample_size` is a PDM density stream, NOT a 1-bit two's-complement sample;
it is decoded to PCM at build time (map {0,1}->±1 and band-limit + decimate, see
decode_pdm). The per-dataport sample rate comes from the C++ core's verified
SampleRateHz (and is replaced by the decimated rate for PDM streams).

A channel whose sample_size changes mid-capture is decoded run by run, each run by its
own size, and MSB-aligned to the channel's widest decoded width (_decode_mixed_sizes). A
channel with a decimated PDM run plays and exports at that run's decimated rate.

Each channel has a lazily built min/max render pyramid that serves the waveform
envelope (see `AudioStore.envelope`).
"""
from __future__ import annotations

import math
import os
import struct
import sys
from dataclasses import dataclass, field
from typing import Callable, ClassVar, Dict, Iterable, List, Optional, Tuple

import numpy as np

from .. import untrusted
from ..fsutil import write_whole
from ..nputil import blockwise
from ..nputil import searchsorted as _ss
from .arrays import Arrays
from .transport import FLOW_TOLERANCE, Transport, read_transport


def sign_extend(values: np.ndarray, bits: int) -> np.ndarray:
    """Interpret an array of unsigned `bits`-wide values as two's complement.

    A 1-bit `bits` is a PDM density code, not a 1-bit two's-complement sample (that
    would map {0,1}->{0,-1}); it maps bipolar to {-1,+1}. PDM streams are normally
    decoded via decode_pdm; this keeps a direct caller correct for bits<=1 too."""
    v = np.asarray(values, dtype=np.int64)
    if bits <= 1:
        return v * 2 - 1                      # {0,1} -> {-1,+1}
    half = 1 << (bits - 1)
    return np.where(v >= half, v - (1 << bits), v)


def container_bits(sample_bits: int) -> int:
    """Smallest standard signed-PCM container that holds `sample_bits`."""
    if sample_bits <= 16:
        return 16
    if sample_bits <= 24:
        return 24
    return 32


def _playback_scale(sample_bits: int, out_bits: int) -> float:
    """The factor taking a `sample_bits` stream to `out_bits` playback PCM: a power of two, so a
    stream of the output width plays unchanged and a wider or narrower one is left-justified
    exactly as export_wav writes it (a stream of one bit or an unknown size is left as is)."""
    return 2.0 ** (out_bits - sample_bits) if sample_bits and sample_bits > 1 else 1.0


# KSDATAFORMAT_SUBTYPE_PCM, the SubFormat GUID of a WAVE_FORMAT_EXTENSIBLE integer-PCM stream.
_KSDATAFORMAT_SUBTYPE_PCM = bytes.fromhex("0100000000001000800000aa00389b71")
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_WAV_MAX_U32 = 0xFFFFFFFF                        # the largest value of a WAV header field
_WAV_MAX_DATA_BYTES = _WAV_MAX_U32 - 80          # the RIFF size field is 32 bits


def _check_wav_format(n_channels: int, rate: int, container: int) -> None:
    """Raise ValueError unless `rate` is 1..2**32-1 Hz and `rate` times the block size of
    `n_channels` channels of `container` bits fits the header's 32-bit byte-rate field."""
    if not 1 <= rate <= _WAV_MAX_U32 or rate * n_channels * (container // 8) > _WAV_MAX_U32:
        raise ValueError(f"a WAV file cannot carry {rate} Hz in {n_channels} channels of "
                         f"{container} bits: the rate must be 1..{_WAV_MAX_U32} Hz and the "
                         f"byte rate must fit 32 bits")


def wav_header(n_channels: int, rate: int, container: int, valid_bits: int,
               data_bytes: int) -> bytes:
    """RIFF header and `fmt ` chunk (WAVE_FORMAT_EXTENSIBLE, integer PCM) plus the `data`
    chunk header, for `data_bytes` of interleaved little-endian samples.

    `container` is the width each sample occupies (wBitsPerSample), `valid_bits` the
    sample size in it (wValidBitsPerSample); the samples are left-justified in the
    container. The channel mask is 0: the channels name no speaker positions. `rate` must be
    1..2**32-1 and `rate` times the block size must fit the 32-bit byte-rate field, else
    ValueError."""
    _check_wav_format(n_channels, rate, container)
    block_align = n_channels * container // 8
    fmt = struct.pack(
        "<HHIIHHHHI16s", _WAVE_FORMAT_EXTENSIBLE, n_channels, rate, rate * block_align,
        block_align, container, 22, valid_bits, 0, _KSDATAFORMAT_SUBTYPE_PCM)
    riff_size = 4 + 8 + len(fmt) + 8 + data_bytes + (data_bytes & 1)
    return (b"RIFF" + struct.pack("<I", riff_size) + b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", data_bytes))


_INT32_MIN, _INT32_MAX = -(1 << 31), (1 << 31) - 1
_PDM_PCM_RATE = 48000   # 1-bit PDM streams are decimated to this PCM rate at build
ASSUMED_RATE_HZ = 48000  # the rate a stream of unknown rate (0) plays and exports at


def decode_pdm(bits: np.ndarray, native_rate: float,
               target_rate: int = _PDM_PCM_RATE, dc_block: bool = False):
    """Decode a 1-bit PDM density stream to signed PCM (int16 full-scale range).

    PDM is a bipolar *density* code, not a two's-complement sample: {0,1}->{-1,+1},
    and the audio is the local average, recovered by band-limited decimation
    (low-pass below the output Nyquist, then downsample — see dsp.pdm_to_pcm).

    `dc_block` (default False) subtracts the mean, removing a mic's density bias (a
    density well off 50%). Off, the result is the TRUE density on the wire: an all-ones
    stream reads full-scale +1 (DC), all-zeros −1, 50% ~0. The app does not set it:
    Filter & Gain ▸ DC blocker (StreamProcessing.dc_block) high-passes any stream, PDM
    or PCM, at 1 Hz as its first step. A constant/DC pattern decodes to ~0 when blocked
    (its mean is the whole signal).

    The result is rounded but NOT clipped to int16: a stream whose bias plus signal reaches
    full scale (the low-pass can also overshoot a little) keeps its shape, so Filter & Gain's
    DC blocker can still centre it. Playback, WAV export and any Filter & Gain setting clip
    to the output range themselves.

    Returns (pcm: int64, about the int16 range, out_rate_hz, M) where M is the integer
    decimation factor (input samples per output sample). When the native rate is
    unknown or already <= target, decimation isn't possible and the ±1 mapping is
    returned at unit amplitude (M = 1) so it stays sign-correct and quiet, not a
    full-scale square-wave blast."""
    native = float(native_rate)
    if native <= target_rate:
        return np.asarray(bits, dtype=np.int64) * 2 - 1, native, 1
    from ..dsp import pdm_to_pcm
    M = max(2, int(round(native / target_rate)))
    out_rate = native / M
    pcm = pdm_to_pcm(bits, native, out_rate)              # float ~[-1, 1], DC = density bias
    if dc_block and pcm.size:
        pcm = pcm - pcm.mean()                            # optional: remove the mic density bias
    signed = np.rint(pcm * 32767.0).astype(np.int64)
    return signed, out_rate, M


def _even_runs(sample_at: np.ndarray, gaps: np.ndarray) -> Iterable[Tuple[int, np.ndarray]]:
    """`sample_at` respaced evenly within each run between transport gaps, as (offset, block)
    pairs: a run keeps its first and last positions and the samples between are spread
    uniformly across it."""
    n = sample_at.size
    starts = np.concatenate(([0], np.asarray(gaps, dtype=np.int64) + 1))
    ends = np.concatenate((starts[1:] - 1, [n - 1]))
    first = np.asarray(sample_at[starts], dtype=np.int64) if n else starts
    span = np.asarray(sample_at[ends], dtype=np.int64) - first if n else starts
    per = span / np.maximum(ends - starts, 1)
    for sl in blockwise(n):
        i = np.arange(sl.start, sl.stop)
        run = np.searchsorted(starts, i, side="right") - 1
        yield sl.start, first[run] + np.rint((i - starts[run]) * per[run]).astype(np.int64)


# --- min/max render pyramid -------------------------------------------------
# Multi-resolution min/max so pan/zoom renders from pre-binned envelopes and
# never scans the full per-channel array.
_PYRAMID_FACTOR = 8
_PYRAMID_MIN_LEN = 1024


def _decode_pdm_run(bits: np.ndarray, sample_at: np.ndarray, rows: np.ndarray,
                    native_rate: float, dc_block: bool):
    """Decode one 1-bit PDM run with decode_pdm and rebase its capture anchors and transport
    rows onto the decimated grid. Returns (pcm, sample_at, rows, out_rate_hz, M)."""
    signed, out_rate, M = decode_pdm(bits, native_rate, dc_block=dc_block)
    n = bits.size
    if M > 1 and signed.size:
        ratio = n / signed.size
        sat_idx = np.clip(np.rint(np.arange(signed.size) * ratio),
                          0, n - 1).astype(np.int64)
        sample_at, rows = sample_at[sat_idx], rows[sat_idx]
    return signed, sample_at, rows, out_rate, M


def _decode_mixed_sizes(values: np.ndarray, sample_at: np.ndarray, rows: np.ndarray,
                        sizes: np.ndarray, cuts: np.ndarray, native_rate: float,
                        capture_rate_hz: float, flow: bool, dc_block: bool):
    """Decode a channel whose sample_size changes between runs.

    Each run of equal sample_size is decoded by its own size: a 1-bit run is PDM,
    decoded to 16-bit-scale PCM at `native_rate`, or with none at the bit rate its own
    transport reads (store.transport); a wider run is sign-extended at its
    width. Every run is then shifted left to the widest decoded width, so a sample at
    its run's full scale stays at the channel's full scale. Returns
    (signed, sample_at, rows, width, pdm_rate, pdm_native): the positions and transport rows
    of the decoded samples, and the decimated and the bit rate of the first PDM run that was
    decimated (0.0, 0.0 when none was)."""
    pdm_rate = pdm_native = 0.0
    bounds = np.concatenate(([0], cuts, [values.size])).tolist()
    pieces = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        size = int(sizes[a])
        v, at, tr = values[a:b], sample_at[a:b], rows[a:b]
        if size == 1:
            rate = native_rate or _measured(read_transport(at, tr, flow=flow), capture_rate_hz)
            dec, at, tr, out_rate, m = _decode_pdm_run(v, at, tr, rate, dc_block)
            if m > 1 and not pdm_rate:
                pdm_rate, pdm_native = float(out_rate), float(rate)
            pieces.append((dec, at, tr, 16))
        else:
            pieces.append((sign_extend(v, size), at, tr, size))
    width = max(p[3] for p in pieces)
    signed = np.concatenate([np.left_shift(d, width - w) for d, _, _, w in pieces])
    return (signed, np.concatenate([p[1] for p in pieces]),
            np.concatenate([p[2] for p in pieces]), width, pdm_rate, pdm_native)


def _measured(reading: Transport, capture_rate_hz: float) -> float:
    """The rate (Hz) a transport reading measures, 0.0 when it cannot."""
    step = reading.step()
    return capture_rate_hz / step if step and capture_rate_hz > 0.0 else 0.0


def _build_pyramid(raw: np.ndarray, arrays: "Arrays") -> List[Tuple[int, np.ndarray, np.ndarray]]:
    """The channel's min/max levels, built level by level from the channel's map: each level
    reads the one below once, in blocks of whole groups of _PYRAMID_FACTOR (the last group may
    be short), and is kept by `arrays`."""
    levels: List[Tuple[int, np.ndarray, np.ndarray]] = [(1, raw, raw)]
    mn = mx = raw
    factor, f = 1, _PYRAMID_FACTOR
    while len(mn) > _PYRAMID_MIN_LEN:
        factor *= f
        n = -(-len(mn) // f)

        def reduced(a: np.ndarray, op) -> Iterable[Tuple[int, np.ndarray]]:
            for sl in blockwise(len(a), (1 << 20) // f * f):
                b = np.asarray(a[sl])
                whole = b.size // f * f
                out = op(b[:whole].reshape(-1, f), axis=1)
                if whole < b.size:
                    out = np.append(out, op(b[whole:]))
                yield sl.start // f, out
        mn = arrays.put(f"min{factor}", mn.dtype, n, reduced(mn, np.min))
        mx = arrays.put(f"max{factor}", mx.dtype, n, reduced(mx, np.max))
        levels.append((factor, mn, mx))
    return levels



@dataclass(frozen=True)
class StreamProcessing:
    """A stream's DC blocker, high-pass and gain, applied to every channel of one
    (device, dp), in that order.

    `dc_block` runs the DC blocker (dsp.filters.dc_block: a 2nd-order zero-phase Butterworth
    high-pass at 1 Hz), for a PDM mic's density bias or a PCM stream's offset, drifting or
    not. `highpass_hz` is the corner of the 4th-order zero-phase Butterworth high-pass, or
    None for none, applied at most at the stream's dsp.filters.max_cutoff_hz; `gain_db` is
    applied after it. A stream whose rate cannot be filtered (dsp.filters.can_filter: an
    unknown rate) takes neither filter and keeps its gain. The result is rounded and saturates at the
    stream's full scale, as a DAC would. `allow_clipping` is the choice the user made in
    the dialog (whether a gain that clips may be applied); it is kept so a saved workspace
    reopens the dialog as it was left.

    The domain is the type's: `gain_db` lies in ±GAIN_LIMIT_DB and `highpass_hz` is None or a
    finite corner of at least dsp.filters.MIN_CUTOFF_HZ; anything else raises ValueError naming
    the field, so every setting that exists can be described, saved and applied."""
    GAIN_LIMIT_DB: ClassVar[float] = 100.0

    highpass_hz: Optional[float] = None
    gain_db: float = 0.0
    allow_clipping: bool = False
    dc_block: bool = False

    def __post_init__(self) -> None:
        from ..dsp.filters import MIN_CUTOFF_HZ
        lim = self.GAIN_LIMIT_DB
        if not -lim <= self.gain_db <= lim:
            raise ValueError(f"gain_db {self.gain_db!r} is outside -{lim:g}..{lim:g} dB")
        hp = self.highpass_hz
        if hp is not None and not (hp >= MIN_CUTOFF_HZ and math.isfinite(hp)):
            raise ValueError(f"highpass_hz {hp!r} is not a finite corner of at least "
                             f"{MIN_CUTOFF_HZ:g} Hz")

    def is_identity(self) -> bool:
        """Whether it leaves the samples as decoded (Allow clipping alone changes none)."""
        return self.highpass_hz is None and self.gain_db == 0.0 and not self.dc_block

    def is_default(self) -> bool:
        """Whether there is nothing to keep: the samples as decoded and Allow clipping off."""
        return self.is_identity() and not self.allow_clipping

    def describe(self) -> str:
        """Short label for the stream's checkbox: "HPF 20 Hz, +12.0 dB"."""
        parts = []
        if self.dc_block:
            parts.append("DC blocked")
        if self.highpass_hz is not None:
            parts.append(f"HPF {self.highpass_hz:g} Hz")
        if self.gain_db:
            parts.append(f"{self.gain_db:+.1f} dB")
        return ", ".join(parts)

    def to_json(self) -> dict:
        return {"highpass_hz": self.highpass_hz, "gain_db": self.gain_db,
                "allow_clipping": self.allow_clipping, "dc_block": self.dc_block}

    @classmethod
    def from_json(cls, d) -> Optional["StreamProcessing"]:
        """None for anything that is not a usable setting (a hand-edited workspace): a number
        that is not a finite JSON number in its field's range (gain −GAIN_LIMIT_DB…GAIN_LIMIT_DB
        dB, corner at least dsp.filters.MIN_CUTOFF_HZ), a boolean or a string where a number
        belongs, or an on/off flag that is not true, false, 0 or 1."""
        from ..dsp.filters import MIN_CUTOFF_HZ
        if not isinstance(d, dict):
            return None
        lim = cls.GAIN_LIMIT_DB
        gain, gain_note = untrusted.real(d.get("gain_db", 0.0), -lim, lim)
        hp, hp_note = (None, "") if d.get("highpass_hz") is None else untrusted.real(
            d["highpass_hz"], MIN_CUTOFF_HZ, sys.float_info.max)
        flags = [_flag(d.get(k, False)) for k in ("allow_clipping", "dc_block")]
        if gain is None or gain_note or hp_note or None in flags:
            return None
        return cls(highpass_hz=hp, gain_db=gain, allow_clipping=bool(flags[0]),
                   dc_block=bool(flags[1]))


def _flag(v) -> Optional[bool]:
    """A saved on/off flag: JSON true or false, or the integer 0 or 1; None for anything else."""
    if type(v) is int and v in (0, 1):
        return bool(v)
    return untrusted.flag(v)


def _range_extrema(levels, top: int, a: np.ndarray, b: np.ndarray):
    """The exact (min, max) of each non-empty range [a[i], b[i]) of a channel from its
    pyramid `levels`: at each level below `top` the unaligned head and tail (under one group
    each) are read, and what remains is read at `top`."""
    f = _PYRAMID_FACTOR
    lo_v = np.full(a.size, np.iinfo(np.int64).max, dtype=np.int64)
    hi_v = np.full(a.size, np.iinfo(np.int64).min, dtype=np.int64)
    lo_i, hi_i = a.astype(np.int64), b.astype(np.int64)
    for level, (_factor, mn, mx) in enumerate(levels[:top + 1]):
        if level == top:
            parts, width = [(lo_i, hi_i)], int((hi_i - lo_i).max(initial=0))
        else:
            head = np.minimum(hi_i, -(-lo_i // f) * f)
            tail = np.maximum(head, hi_i // f * f)
            parts, width = [(lo_i, head), (tail, hi_i)], f - 1
        for p0, p1 in parts:
            if width <= 0:
                continue
            idx = p0[:, None] + np.arange(width)[None, :]
            valid = idx < p1[:, None]
            at = np.where(valid, idx, 0).ravel()
            got_lo = np.asarray(mn[at], dtype=np.int64).reshape(idx.shape)
            got_hi = np.asarray(mx[at], dtype=np.int64).reshape(idx.shape)
            lo_v = np.minimum(lo_v, np.where(valid, got_lo, lo_v[:, None]).min(axis=1))
            hi_v = np.maximum(hi_v, np.where(valid, got_hi, hi_v[:, None]).max(axis=1))
        lo_i, hi_i = -(-lo_i // f), np.maximum(-(-lo_i // f), hi_i // f)
    return lo_v, hi_v


def _int64(column) -> np.ndarray:
    """A column of non-negative counts as int64, viewing a uint64 one rather than copying."""
    a = np.asarray(column)
    return a.view(np.int64) if a.dtype == np.uint64 else a.astype(np.int64, copy=False)


_NO_GAPS = np.zeros(0, dtype=np.int64)
_NO_GAPS.flags.writeable = False


def full_scale(bits: int) -> int:
    """Magnitude of the most negative value of a signed `bits`-bit sample."""
    return 1 << (max(2, int(bits)) - 1)


class PcmStream:
    """Interleaved playback PCM of a stream's channels, made a block at a time as it is read.

    `frames` frames of `channels` samples at `rate` Hz, int16 for 16 `out_bits` and int32 for
    32 (`qt_format` "Int16" or "Int32"). Each sources entry is (samples, scale): a channel's
    values times its scale, rounded and clipped to the sample type; a channel shorter than the
    longest is zero past its end. A read touches only the frames it returns, so any split of
    [0, frames) into reads gives the same PCM."""

    def __init__(self, sources: List[Tuple[np.ndarray, float]], out_bits: int, rate: int):
        self._sources = sources
        self.dtype = np.dtype(np.int16 if out_bits == 16 else np.int32)
        self.qt_format = "Int16" if out_bits == 16 else "Int32"
        self.rate = rate
        self.channels = len(sources)
        self.frames = max((len(src) for src, _ in sources), default=0)

    def read(self, frame: int, count: int) -> np.ndarray:
        """Frames [frame, frame + count) within [0, frames), interleaved."""
        f0, f1 = max(0, frame), min(self.frames, frame + count)
        nch = self.channels
        out = np.zeros(max(0, f1 - f0) * nch, dtype=self.dtype)
        info = np.iinfo(self.dtype)
        for i, (src, scale) in enumerate(self._sources):
            b = min(f1, len(src))
            if b > f0:
                v = np.asarray(src[f0:b], dtype=np.float64) * scale
                out[i:(b - f0) * nch:nch] = np.clip(np.round(v), info.min, info.max)
        return out

    def whole(self) -> np.ndarray:
        """Every frame, interleaved, read a block at a time."""
        out = np.empty(self.frames * self.channels, dtype=self.dtype)
        for sl in blockwise(self.frames):
            out[sl.start * self.channels:sl.stop * self.channels] = self.read(
                sl.start, sl.stop - sl.start)
        return out


@dataclass
class AudioStore:
    """Decoded audio by (device, dp, channel), with its rates, positions and Filter & Gain.

    A call made on a closed store raises RuntimeError naming the store and the call; an array
    the store handed out is read-only and stays valid, and unchanged, until Python drops it;
    nothing a caller does crashes the process."""
    # Keyed by (device, dp, channel). Two devices may each expose a DP0, so the
    # device is part of the key everywhere.
    _channels: Dict[Tuple[int, int, int], np.ndarray] = field(default_factory=dict)
    _sample_bits: Dict[Tuple[int, int, int], int] = field(default_factory=dict)
    # On-bus sample size in bits (before PDM decode promotes 1-bit → 16-bit PCM).
    # Used for the true DP bandwidth; _sample_bits holds the stored/PCM width.
    _native_bits: Dict[Tuple[int, int, int], int] = field(default_factory=dict)
    # (smallest, widest) on-bus size of a channel whose SampleSize changes between runs.
    _native_sizes: Dict[Tuple[int, int, int], Tuple[int, int]] = field(default_factory=dict)
    _rates: Dict[Tuple[int, int], float] = field(default_factory=dict)   # (device, dp) -> Hz
    # Native (pre-decimation) per-DP sample rate. `_rates` is overwritten with the
    # decimated PCM rate for 1-bit/PDM streams (for playback/render); this keeps the
    # true on-bus rate for display + bandwidth, which must not show the 48 kHz
    # playback decimation.
    _native_rates: Dict[Tuple[int, int], float] = field(default_factory=dict)
    _pyramids: Dict[Tuple[int, int, int], list] = field(default_factory=dict)
    _sample_at: Dict[Tuple[int, int, int], np.ndarray] = field(default_factory=dict)
    # Each channel's transport reading (store.transport), taken once at build.
    _transport: Dict[Tuple[int, int, int], Transport] = field(default_factory=dict)
    # Channels of flow-controlled ports (flow_mode != 0), respaced per run at build.
    _flow: set = field(default_factory=set)
    # The transported positions of an Evenly Spaced stream, whose _sample_at holds respaced
    # ones (see set_evenly_spaced).
    _transport_at: Dict[Tuple[int, int, int], np.ndarray] = field(default_factory=dict)
    # Per-stream Filter & Gain (see set_processing). While a stream is processed its
    # decoded samples wait here, so Revert returns them exactly, and _channels holds the
    # processed ones that every view, playback and export reads.
    _processing: Dict[Tuple[int, int], StreamProcessing] = field(default_factory=dict)
    _raw: Dict[Tuple[int, int, int], np.ndarray] = field(default_factory=dict)
    # Streams drawn EVENLY SPACED rather than where each sample was transported (see
    # set_evenly_spaced).
    _even: set = field(default_factory=set)
    # The streams whose rate was measured from their transport (store.transport).
    _measured_ports: set = field(default_factory=set)
    # What the build could not decide for certain, and a move of the arrays to RAM at any
    # time, one sentence each, for the import warning.
    notes: List[str] = field(default_factory=list)
    # Where the per-sample arrays live (store.arrays): RAM, or a scratch folder's files.
    _arrays: Arrays = field(default_factory=Arrays)
    # Set by close(): the sample arrays are released and must not be read.
    _closed: bool = False

    @classmethod
    def from_session(cls, session) -> "AudioStore":
        """The store of a Session's decode: on disk (`Arrays.on_disk`) for a large capture
        (`session.large_results`), in RAM otherwise."""
        return cls.from_audio_columns(
            session.audio_columns(), session.decoder.audio_sample_rates(),
            arrays=Arrays.on_disk() if session.large_results else Arrays(),
            capture_rate_hz=float(getattr(session, "sample_rate_hz", 0.0)))

    @classmethod
    def from_audio_columns(cls, cols: Dict[str, np.ndarray],
                           rates: Dict[Tuple[int, int], float], *,
                           arrays: Optional[Arrays] = None,
                           pdm_dc_block: bool = False,
                           capture_rate_hz: float = 0.0) -> "AudioStore":
        """Build from columnar (struct-of-arrays) audio, ``Decoder.audio_columns()``: parallel
        arrays device, dp, channel, sample_size, value, index, start_sample, transport_row
        and, optionally, flow_mode (absent: NORMAL). Samples are grouped per (device, dp,
        channel) with one lexsort, each group in capture order.

        Each channel's transport reading (store.transport) gives its gaps, its step and its
        irregularity. A port with no verified rate in `rates`, and every flow-controlled port,
        is measured: `capture_rate_hz` × the samples over the capture samples of its runs,
        pooled over its channels of one sample size and its PCM channels whose size changes
        (a 1-bit PDM port's bit rate on its bits, each 1-bit run of a channel that mixes 1-bit
        and PCM runs on its own run). A port that cannot be measured
        keeps the core's rate, 0 for none.

        Every per-sample array the store keeps is made by `arrays` (default: RAM), a channel's
        samples and positions one block at a time; the lexsort permutation is the build's one
        whole-capture temporary."""
        arrays = arrays if arrays is not None else Arrays()
        store = cls(_rates=dict(rates), _native_rates=dict(rates), _arrays=arrays,
                    notes=arrays.notes)
        native_rates = dict(rates)   # every channel decimates from the port's bit rate
        device = np.asarray(cols["device"])
        dp = np.asarray(cols["dp"])
        channel = np.asarray(cols["channel"])
        value = np.asarray(cols["value"])
        sample_size = np.asarray(cols["sample_size"])
        start_sample = _int64(cols["start_sample"])
        transport_row = _int64(cols["transport_row"])
        flow_mode = cols.get("flow_mode")
        flow_mode = np.asarray(flow_mode) if flow_mode is not None else None
        total = device.shape[0]
        if total == 0:
            return store
        # np.lexsort orders by its LAST key first: device, dp, channel, then start_sample,
        # which is monotonic across bus reconfigurations (the core's `index` restarts), so a
        # run of equal (device, dp, channel) is one time-ordered slice.
        order = np.lexsort((start_sample, channel, dp, device))
        found = [np.zeros(0, dtype=np.int64)]
        for sl in blockwise(total - 1):
            a = order[sl.start:sl.stop + 1]
            d, p, c = device[a], dp[a], channel[a]
            found.append(np.flatnonzero((d[1:] != d[:-1]) | (p[1:] != p[:-1])
                                        | (c[1:] != c[:-1])) + sl.start + 1)
        cuts = np.concatenate(found)
        groups = []
        pooled: Dict[Tuple[int, int], List[int]] = {}
        for s, e in zip(np.concatenate(([0], cuts)).tolist(), np.concatenate((cuts, [total])).tolist()):
            rows = order[s:e]
            r0 = rows[0]
            key = (int(device[r0]), int(dp[r0]), int(channel[r0]))
            flow = flow_mode is not None and int(flow_mode[r0]) != 0
            n = rows.size

            def gathered(col):
                return ((sl.start, col[rows[sl]]) for sl in blockwise(n))
            at = arrays.put("positions", np.int64, n, gathered(start_sample))
            tr = arrays.put("rows", np.int64, n, gathered(transport_row))   # dropped after use
            lo = min(int(b.min()) for _, b in gathered(sample_size))
            hi = max(int(b.max()) for _, b in gathered(sample_size))
            reading = read_transport(at, tr, flow=flow)
            groups.append((key, rows, flow, at, tr, lo, hi, reading))
            if lo == hi or lo > 1:          # a PCM channel's transport is size-free
                acc = pooled.setdefault(key[:2], [0, 0])
                acc[0] += reading.count
                acc[1] += reading.time
        measured = {devp: capture_rate_hz * c / t for devp, (c, t) in pooled.items()
                    if c and t and capture_rate_hz > 0.0}
        while groups:
            key, rows, flow, dense_sat, dense_tr, lo, bits, reading = groups.pop(0)
            devp = key[:2]
            verified = native_rates.get(devp, 0.0) > 0.0 and not flow   # flow: always measured
            n = rows.size
            if lo != bits:
                # Each run of one sample_size is decoded by its own size (1: PDM to 16-bit
                # PCM), then MSB-aligned to the widest decoded width.
                sizes = sample_size[rows]
                signed, dense_sat, dense_tr, sbits, pdm_rate, pdm_native = _decode_mixed_sizes(
                    value[rows].astype(np.int64), np.asarray(dense_sat), np.asarray(dense_tr),
                    sizes, np.flatnonzero(np.diff(sizes)) + 1,
                    native_rates[devp] if verified else 0.0, capture_rate_hz, flow, pdm_dc_block)
                store._native_sizes[key] = (lo, bits)
                if pdm_rate:
                    store._rates[devp] = pdm_rate
                    if not verified and pdm_native > 0.0:
                        store._native_rates[devp] = pdm_native
                elif not verified and lo > 1 and devp in measured:
                    store._rates[devp] = store._native_rates[devp] = measured[devp]
                samples: Iterable[Tuple[int, np.ndarray]] = [(0, signed)]
            elif bits == 1:
                native = (native_rates[devp] if verified
                          else measured.get(devp, native_rates.get(devp, 0.0)))
                if native > 0.0:
                    store._native_rates[devp] = native
                signed, dense_sat, dense_tr, out_rate, M = _decode_pdm_run(
                    value[rows].astype(np.int64), np.asarray(dense_sat), np.asarray(dense_tr),
                    native, pdm_dc_block)
                sbits = 16
                if M > 1:
                    store._rates[devp] = float(out_rate)
                samples = [(0, signed)]
            else:
                samples = ((sl.start, sign_extend(value[rows[sl]], bits)) for sl in blockwise(n))
                signed, sbits = None, bits
                if not verified and devp in measured:
                    store._rates[devp] = store._native_rates[devp] = measured[devp]
            if not verified and (lo != bits or devp in measured):
                store._measured_ports.add(devp)
            m = n if signed is None else signed.size
            if m != n:                        # decimated: read the decoded samples' own spans
                reading = read_transport(dense_sat, dense_tr, flow=flow)
            store._transport[key] = Transport(**{**vars(reading), "gaps": arrays.put(
                "gaps", np.int64, reading.gaps.size, [(0, reading.gaps)])})
            if flow and m > 1:
                # A receiver clocks a flow-controlled port's samples out of its FIFO at the
                # average rate: each run is respaced evenly between its first and last
                # transport, so a dropout is neither filled with audio nor counted.
                store._flow.add(key)
                dense_sat = arrays.put("even", np.int64, m, _even_runs(dense_sat, reading.gaps))
            elif m != n:
                dense_sat = arrays.put("positions", np.int64, m, [(0, dense_sat)])
            del dense_tr, reading
            store._sample_at[key] = dense_sat
            # An unclipped PDM overshoot left-shifted into a wider channel can pass the int32
            # range: put holds it at full scale rather than wrap.
            store._channels[key] = arrays.put("samples", np.int32, m, samples)
            store._sample_bits[key] = sbits
            store._native_bits[key] = bits          # widest on-bus size (1 for PDM), for bandwidth
        store._note_measured()
        return store

    def _note_measured(self) -> None:
        """Say in `notes` what the readings leave uncertain (store.transport, rules 4, 5 and 7):
        each stretch in a reading's `returns` and `crowded`; for each measured stream whose
        readings hold two non-gap advances, that its schedule absorbed steps of up to 2 intervals
        (a flow-controlled stream: up to its gap tolerance); and for each flow-controlled stream
        with steps read as dropouts, how many. A stream's channels share its transport, so its runs
        and dropouts are counted once: the most any of its channels reads."""
        tolerance = f"{FLOW_TOLERANCE:g} times its average step"
        for devp in sorted({key[:2] for key in self._transport}):
            readings = [r for (d, p, _c), r in self._transport.items() if (d, p) == devp]
            dropped = max(r.dropouts for r in readings)
            measured = devp in self._measured_ports
            name = f"device {devp[0]} DP{devp[1]}"
            for first, end, old, new in max((r.returns for r in readings), key=len):
                self.notes.append(
                    f"{name}: capture samples {first} to {end} were read at a row period of "
                    f"{new:.4g} capture samples instead of {old:.4g}; this may be a run of clock "
                    "stops read as a change of period, so its gaps and measured rate there may "
                    "be wrong")
            for first, end, old, new in max((r.crowded for r in readings), key=len):
                self.notes.append(
                    f"{name}: capture samples {first} to {end} hold clock stops in more than half "
                    f"of the intervals around each, at a row period of {old:.4g} capture samples "
                    f"and {new:.4g} on average; such stops read as schedule, so its gaps and "
                    "measured rate there may be wrong")
            two = measured and not all(r.single_advance for r in readings)
            if not (two or dropped):
                continue
            one = dropped == 1
            steps = f"{dropped} step{'' if one else 's'}"
            as_dropouts = "as a dropout" if one else "as dropouts"
            if not measured:
                self.notes.append(f"{name}: {steps} longer than {tolerance} "
                                  f"{'was' if one else 'were'} read {as_dropouts}, and its rate "
                                  "could not be measured from its transport")
                continue
            runs = max(r.runs for r in readings)
            flow = any(key[:2] == devp for key in self._flow)
            note = (f"{name}: the rate was measured from its transport over {runs} "
                    f"run{'s' * (runs != 1)}; steps of up to "
                    f"{tolerance if flow else '2 intervals'} were read as its schedule")
            if dropped:
                note += f", and {steps} longer {as_dropouts}"
            self.notes.append(note)

    # ---- queries ----
    def _stream_index(self) -> Dict[Tuple[int, int], List[int]]:
        """(device, dp) -> sorted channel list, built once from the (immutable-after-build)
        channel keys and cached."""
        idx = getattr(self, "_stream_idx", None)
        if idx is None:
            idx = {}
            for (dev, dp, ch) in self._channels:
                idx.setdefault((dev, dp), []).append(ch)
            for chans in idx.values():
                chans.sort()
            self._stream_idx = idx
        return idx

    def streams(self) -> List[Tuple[int, int]]:
        """Sorted (device, dp) pairs that carry audio."""
        self._open("streams")
        return sorted(self._stream_index().keys())

    def channels(self, device: int, dp: int) -> List[int]:
        self._open("channels")
        return list(self._stream_index().get((device, dp), ()))     # already sorted

    def samples(self, device: int, dp: int, channel: int) -> np.ndarray:
        self._open("samples")
        return self._channels.get((device, dp, channel), np.zeros(0, dtype=np.int64))

    def sample_bits(self, device: int, dp: int, channel: int) -> int:
        self._open("sample_bits")
        return self._sample_bits.get((device, dp, channel), 16)

    def native_sample_bits(self, device: int, dp: int, channel: int) -> int:
        """On-bus sample size in bits (1 for a PDM stream), for the DP bandwidth.
        Falls back to the stored width when no native size was recorded."""
        self._open("native_sample_bits")
        key = (device, dp, channel)
        return self._native_bits.get(key) or self._sample_bits.get(key, 16)

    def native_size_range(self, device: int, dp: int,
                          channel: int) -> Optional[Tuple[int, int]]:
        """``(smallest, widest)`` on-bus sample size of a channel whose SampleSize changes
        between runs, None for a channel of one size."""
        self._open("native_size_range")
        return self._native_sizes.get((device, dp, channel))

    def rate(self, device: int, dp: int) -> float:
        self._open("rate")
        return self._rates.get((device, dp), 0.0)

    def rate_known(self, device: int, dp: int) -> bool:
        """Whether the stream has a sample rate: one of 0 (under 0.5 Hz) is unknown."""
        self._open("rate_known")
        return int(round(self.rate(device, dp))) > 0

    def output_rate(self, device: int, dp: int) -> int:
        """The rate (Hz) the stream plays and exports at: its rate, or ASSUMED_RATE_HZ when
        that is unknown (`rate_known`). A caller says so where it plays or writes one."""
        self._open("output_rate")
        return int(round(self.rate(device, dp))) or ASSUMED_RATE_HZ

    def native_rate(self, device: int, dp: int) -> float:
        """The on-bus sample rate (Hz) before any playback decimation — what to
        show as the stream's sample rate and use for its bandwidth. Falls back to
        rate() for streams that were never decimated."""
        self._open("native_rate")
        return self._native_rates.get((device, dp)) or self._rates.get((device, dp), 0.0)

    def is_empty(self) -> bool:
        self._open("is_empty")
        return not self._channels

    def close(self) -> None:
        """Drop the store's arrays and mark it closed: a later call raises RuntimeError. An
        array already handed out stays valid, and unchanged, until Python drops it. Safe to
        call repeatedly; also usable as a context manager."""
        for value in vars(self).values():
            if isinstance(value, (dict, set)):
                value.clear()
        self._closed = True

    def on_note(self, listener: Optional[Callable[[str], None]]) -> None:
        """Give each note added to `notes` from now on (a move of the arrays to RAM) to
        `listener(note)` when the move takes effect, on the thread that made it; None gives
        them to no one."""
        self._open("on_note")
        self._arrays.listener = listener

    def _open(self, call: str) -> None:
        """Raise RuntimeError naming the store and `call` once the store is closed."""
        if self._closed:
            raise RuntimeError(f"AudioStore.{call}: the store is closed")

    @property
    def closed(self) -> bool:
        """True once `close()` has run."""
        return self._closed

    def __enter__(self) -> "AudioStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _pyramid(self, key):
        """The render pyramid for a channel, built + memoised on first use (lazy)."""
        lv = self._pyramids.get(key)
        if lv is None:
            arr = self._channels.get(key)
            lv = _build_pyramid(arr, self._arrays) if arr is not None and len(arr) else []
            self._pyramids[key] = lv
        return lv

    def envelope(self, device: int, dp: int, channel: int, start: int, stop: int,
                 max_points: int = 2048):
        """Min/max envelope of [start, stop) for a channel, as (anchor index, min, max).

        The window is cut into at most `max_points` bins on the render pyramid (consecutive
        pyramid bins merged when the level holds more). A bin holding no transport gap gives
        one point; a bin holding gaps g1 <= ... <= gL gives up to three: the samples up to g1
        (anchored at g1), from g1+1 to gL when L >= 2 (anchored at g1+1, several runs), and
        from gL+1 (anchored at gL+1). So the result has at most 3 x `max_points` points; each
        point's min/max is exact over the samples it covers; two consecutive points are
        connected (no gap index g with anchor[k] <= g < anchor[k+1]) iff the samples from the
        first's through the second's lie in one run, and a middle point is disconnected from
        both neighbours. Time is O(points + levels), whatever the channel's length and gaps."""
        self._open("envelope")
        return self._envelope(device, dp, channel, start, stop, max_points)[:3]

    def _envelope(self, device: int, dp: int, channel: int, start: int, stop: int,
                  max_points: int):
        """`envelope`, with each point's covered samples [first, end) as two more arrays."""
        key = (device, dp, channel)
        levels = self._pyramid(key)
        empty = np.zeros(0, dtype=np.int64)
        if not levels:
            return empty, empty, empty, empty, empty
        n = len(self._channels[key])
        start = max(0, min(start, n))
        stop = max(start, min(stop, n))
        if stop <= start:
            return empty, empty, empty, empty, empty
        target = max(1, (stop - start) // max(1, max_points))
        level = max(i for i, (f, _mn, _mx) in enumerate(levels) if f <= target or i == 0)
        f, mn, mx = levels[level]
        i0, i1 = start // f, -(-stop // f)
        k = -(-(i1 - i0) // max(1, max_points))
        cuts = np.arange(0, i1 - i0, k)
        lo = np.minimum.reduceat(np.asarray(mn[i0:i1], dtype=np.int64), cuts)
        hi = np.maximum.reduceat(np.asarray(mx[i0:i1], dtype=np.int64), cuts)
        first = (i0 + cuts) * f
        end = np.minimum(first + k * f, min(i1 * f, n))
        x = np.minimum(first + (k * f) // 2, end - 1)
        gaps = self.transport_gaps(device, dp, channel)
        # A bin holds gap g when it holds both g and g+1.
        g_first = np.searchsorted(gaps, first, side="left")
        g_last = np.searchsorted(gaps, end - 1, side="left") - 1
        split = np.flatnonzero(g_last >= g_first)
        if not split.size:
            return x, lo, hi, first, end
        g1, gl = gaps[g_first[split]], gaps[g_last[split]]
        a, b = first[split], end[split]
        mid = gl > g1
        pieces = [(g1, a, g1 + 1), (g1[mid] + 1, g1[mid] + 1, gl[mid] + 1), (gl + 1, gl + 1, b)]
        keep = np.ones(x.size, dtype=bool)
        keep[split] = False
        xs, los, his, fs, es = [x[keep]], [lo[keep]], [hi[keep]], [first[keep]], [end[keep]]
        for anchor, p0, p1 in pieces:
            pl, ph = _range_extrema(levels, level, p0, p1)
            xs.append(anchor)
            los.append(pl)
            his.append(ph)
            fs.append(p0)
            es.append(p1)
        x = np.concatenate(xs)
        order = np.argsort(x, kind="stable")
        return (x[order], np.concatenate(los)[order], np.concatenate(his)[order],
                np.concatenate(fs)[order], np.concatenate(es)[order])

    def pyramid_levels(self, device: int, dp: int, channel: int) -> int:
        self._open("pyramid_levels")
        return len(self._pyramid((device, dp, channel)))

    def index_range_for_samples(self, device: int, dp: int, channel: int,
                                start_sample: int, stop_sample: int) -> Tuple[int, int]:
        """Map a capture-sample window to the [i0, i1) sample-index slice."""
        self._open("index_range_for_samples")
        sat = self._sample_at.get((device, dp, channel))
        if sat is None or sat.size == 0:
            return 0, 0
        i0 = int(_ss(sat, start_sample, side="left"))
        i1 = int(_ss(sat, stop_sample, side="right"))
        return i0, i1

    def stream_index_range(self, device: int, dp: int,
                           start_sample: int, stop_sample: int) -> Tuple[int, int]:
        """Map a capture-sample window to the [i0, i1) sample-index slice of one
        (device, dataport), through its first channel's sample positions (the slice
        export_wav applies to every channel). (0, 0) for a stream with no channels."""
        self._open("stream_index_range")
        chs = self.channels(device, dp)
        if not chs:
            return 0, 0
        return self.index_range_for_samples(device, dp, chs[0], start_sample, stop_sample)

    def sample_at_index(self, device: int, dp: int, channel: int,
                        index: int) -> Optional[int]:
        """Capture sample where audio sample `index` of this channel began (the
        inverse of index_range_for_samples), clamped to range. None if empty."""
        self._open("sample_at_index")
        sat = self._sample_at.get((device, dp, channel))
        if sat is None or sat.size == 0:
            return None
        i = max(0, min(int(index), sat.size - 1))
        return int(sat[i])

    def sample_positions(self, device: int, dp: int, channel: int):
        """The per-audio-index → capture-sample map for a channel (the array behind
        sample_at_index), or None. Lets a caller plot in capture-sample space by
        indexing this directly instead of calling sample_at_index() per point."""
        self._open("sample_positions")
        return self._sample_at.get((device, dp, channel))

    def transport_gaps(self, device: int, dp: int, channel: int) -> np.ndarray:
        """Audio-sample indices `i` where the step from sample `i` to `i+1` is a transport
        gap (store.transport's rule): a step that skips more than twice the channel's usual
        transport spacing, or across which time passes with no transport. A renderer breaks
        its line there. Read-only int64 indices; empty for an absent channel."""
        self._open("transport_gaps")
        reading = self._transport.get((device, dp, channel))
        return reading.gaps if reading is not None else _NO_GAPS

    # ---- even spacing for a stream transported on an irregular schedule ----
    #
    # Payload Interval Skipping carries a stream whose rate does not divide the row rate
    # (44.1 kHz over 48 kHz rows: 147 of every 160 intervals carry a sample), so the samples
    # arrive in a regular pattern of steps and skips. Drawn where they arrived, a sine is
    # visibly lumpy and the spectrogram's columns are placed by that schedule. A receiver
    # clocks them out evenly, so the Audio pane can too: each run of samples between real
    # transport gaps is respaced evenly from its first sample to its last, which is the
    # stream's average rate and moves no sample by more than the skip pattern's spread.
    # Flow-controlled ports are respaced the same way, per run, when the store is built
    # (see from_audio_columns), and are not offered this.

    def timing_is_irregular(self, device: int, dp: int) -> bool:
        """Whether the stream's samples arrive unevenly (store.transport, rule 8), so drawing
        them evenly spaced changes the picture. False for flow-controlled ports, already even."""
        self._open("timing_is_irregular")
        keys = [(device, dp, ch) for ch in self.channels(device, dp)]
        return any(self._transport[k].irregular for k in keys if k not in self._flow)

    def evenly_spaced(self, device: int, dp: int) -> bool:
        self._open("evenly_spaced")
        return (int(device), int(dp)) in self._even

    def transport_step(self, device: int, dp: int, channel: int) -> float:
        """The channel's average step between transported samples, in capture samples, over
        its runs (store.transport, rule 6): the step Evenly Spaced draws it at; 0.0 when it
        cannot be measured."""
        self._open("transport_step")
        reading = self._transport.get((int(device), int(dp), int(channel)))
        return (reading.step() or 0.0) if reading is not None else 0.0

    def set_evenly_spaced(self, device: int, dp: int, on: bool) -> bool:
        """Draw the (device, dp) stream evenly spaced (on) or where it was transported (off).
        Returns whether anything changed."""
        self._open("set_evenly_spaced")
        devp = (int(device), int(dp))
        if bool(on) == (devp in self._even) or (on and not self.timing_is_irregular(*devp)):
            return False
        for ch in self.channels(*devp):
            key = (devp[0], devp[1], ch)
            if on:
                true = self._sample_at[key]
                self._transport_at[key] = true
                self._sample_at[key] = self._arrays.put(
                    "even", np.int64, true.size, _even_runs(true, self._transport[key].gaps))
            elif key in self._transport_at:
                self._sample_at[key] = self._transport_at.pop(key)
        (self._even.add if on else self._even.discard)(devp)
        return True

    # ---- per-stream Filter & Gain (DC blocker, high-pass, gain) ----
    def raw_samples(self, device: int, dp: int, channel: int) -> np.ndarray:
        """The decoded samples, whatever processing the stream has."""
        self._open("raw_samples")
        key = (device, dp, channel)
        raw = self._raw.get(key)
        return raw if raw is not None else self.samples(device, dp, channel)

    def processing(self, device: int, dp: int) -> Optional[StreamProcessing]:
        """The stream's setting when it changes the samples, else None."""
        self._open("processing")
        proc = self._processing.get((device, dp))
        return None if proc is None or proc.is_identity() else proc

    def setting(self, device: int, dp: int) -> Optional[StreamProcessing]:
        """The stream's kept setting, one that only allows clipping included."""
        self._open("setting")
        return self._processing.get((device, dp))

    def _filtered(self, device: int, dp: int, channel: int, highpass_hz: Optional[float],
                  dc_block: bool):
        """The channel's decoded samples through the DC blocker and the high-pass, as far as
        its rate allows, each filter's result kept by the store's backend for the next."""
        from ..dsp import filters
        x = self.raw_samples(device, dp, channel)
        rate = self.rate(device, dp)
        if len(x) and filters.can_filter(rate):
            put = self._arrays.put
            if dc_block:
                x = filters.dc_block(x, rate, put=put)
            if highpass_hz is not None:
                x = filters.highpass(x, min(highpass_hz, filters.max_cutoff_hz(rate)), rate,
                                     put=put)
        return x

    def _processed(self, device: int, dp: int, channel: int,
                   proc: StreamProcessing) -> np.ndarray:
        """The channel through `proc`: filtered, then the gain, rounded and saturated at its
        full scale, a block at a time."""
        x = self._filtered(device, dp, channel, proc.highpass_hz, proc.dc_block)
        gain = 10.0 ** (proc.gain_db / 20.0)
        fs = full_scale(self.sample_bits(device, dp, channel))

        def blocks():
            for sl in blockwise(len(x)):
                b = np.asarray(x[sl], dtype=np.float64)
                if proc.gain_db:
                    b = b * gain
                yield sl.start, np.clip(np.rint(b), -fs, fs - 1)
        return self._arrays.put("processed", np.int32, len(x), blocks())

    def set_processing(self, device: int, dp: int,
                       proc: Optional[StreamProcessing]) -> None:
        """Apply `proc` to every channel of the stream, replacing any earlier processing
        (it always starts from the decoded samples), or revert to them with None or an
        identity setting; an identity setting that allows clipping is kept (setting()).
        The render pyramid and envelope memo of each channel are dropped, so the waveform,
        playback and export all follow."""
        self._open("set_processing")
        changed = []
        if proc is None or proc.is_identity():
            for ch in self.channels(device, dp):
                key = (device, dp, ch)
                if key in self._raw:
                    self._channels[key] = self._raw.pop(key)
                    changed.append(key)
            if proc is None or proc.is_default():
                self._processing.pop((device, dp), None)
            else:
                self._processing[(device, dp)] = proc
        else:
            for ch in self.channels(device, dp):
                key = (device, dp, ch)
                self._raw.setdefault(key, self._channels[key])
                self._channels[key] = self._processed(device, dp, ch, proc)
                changed.append(key)
            self._processing[(device, dp)] = proc
        for key in changed:
            self._pyramids.pop(key, None)

    def peak_db(self, device: int, dp: int, highpass_hz: Optional[float] = None,
                dc_block: bool = False) -> Optional[float]:
        """The stream's peak over all its channels, in dB relative to full scale, of the
        decoded samples through the DC blocker (if `dc_block`) and the high-pass at
        `highpass_hz` (None: none). Gain is not included: it is what the caller is
        choosing. None for a silent stream."""
        self._open("peak_db")
        peak = 0.0
        for ch in self.channels(device, dp):
            x = self._filtered(device, dp, ch, highpass_hz, dc_block)
            fs = float(full_scale(self.sample_bits(device, dp, ch)))
            for sl in blockwise(len(x)):
                peak = max(peak, float(np.max(np.abs(np.asarray(x[sl], dtype=np.float64)))) / fs)
        return 20.0 * np.log10(peak) if peak > 0 else None

    def pcm_stream(self, device: int, dp: int, channels: Optional[List[int]] = None,
                   start: int = 0, stop: Optional[int] = None, depth: int = 16,
                   target_rate: Optional[int] = None) -> "PcmStream":
        """The PCM `pcm_play` returns, as a `PcmStream` that makes each block when it is read,
        so a stream played from its start holds no more than one block of PCM. A resampled
        stream is resampled once, through the store's backend, before the first read."""
        self._open("pcm_stream")
        chans = [c for c in (channels if channels is not None
                             else self.channels(device, dp))
                 if (device, dp, c) in self._channels]
        native = self.output_rate(device, dp)
        if not chans:
            return PcmStream([], 16, native)
        out_rate = int(target_rate) if target_rate else native
        return self._pcm_stream(device, dp, chans, start, stop, 32 if depth >= 24 else 16,
                                out_rate)

    def pcm_play(self, device: int, dp: int, channels: Optional[List[int]] = None,
                 start: int = 0, stop: Optional[int] = None, depth: int = 16,
                 target_rate: Optional[int] = None):
        """Interleaved PCM for in-app playback at the requested bit `depth`
        (16 or 24). Returns (bytes, sample_rate_hz, n_channels, qt_format) where
        qt_format is the QAudioFormat.SampleFormat name to use ("Int16" or
        "Int32"). 16-bit packs to int16; 24-bit scales to a full-scale int32
        container (Qt has no Int24 format) so 24-bit sources keep their fidelity.
        Each channel is scaled from its own bit width so all play at comparable
        loudness; `start`/`stop` window by sample index. `target_rate` (Hz)
        band-limited-resamples before packing (e.g. play a PDM/odd-rate stream
        decimated to 48 kHz); the returned rate is the actual playback rate. A stream of
        unknown rate plays at, and resamples from, ASSUMED_RATE_HZ (`output_rate`).
        `pcm_stream` gives the same PCM a block at a time."""
        self._open("pcm_play")
        stream = self.pcm_stream(device, dp, channels, start, stop, depth, target_rate)
        return stream.whole().tobytes(), stream.rate, stream.channels, stream.qt_format

    def _pcm_stream(self, device: int, dp: int, chans: List[int], start: int,
                    stop: Optional[int], out_bits: int, out_rate: int) -> "PcmStream":
        """`chans` over [start, stop) as a `PcmStream` of `out_bits` (16 or 32) PCM, each
        channel left-justified from its own size (`_playback_scale`), resampled to `out_rate`
        when that is not the stream's `output_rate`."""
        native = self.output_rate(device, dp)
        sources = []
        for ch in chans:
            src = self.samples(device, dp, ch)[start:stop]
            if out_rate != native:
                from ..dsp import resample
                src = resample(src, native, out_rate, put=self._arrays.put)
            sources.append((src, _playback_scale(self.sample_bits(device, dp, ch), out_bits)))
        return PcmStream(sources, out_bits, out_rate)

    # ---- Playback PCM and WAV export ----
    def pcm_int16(self, device: int, dp: int, channels: Optional[List[int]] = None,
                  start: int = 0, stop: Optional[int] = None):
        """Interleaved 16-bit PCM for a (device, dataport), for in-app playback. Returns
        (np.int16 interleaved, sample_rate_hz, n_channels). Each channel is left-justified
        from its own bit width (`_playback_scale`: a 16-bit stream plays unchanged) so all
        play at comparable loudness; `start`/`stop` window by sample index."""
        self._open("pcm_int16")
        chans = [c for c in (channels if channels is not None
                             else self.channels(device, dp))
                 if (device, dp, c) in self._channels]
        rate = self.output_rate(device, dp)
        if not chans:
            return np.zeros(0, dtype=np.int16), rate, 0
        return self._pcm_stream(device, dp, chans, start, stop, 16, rate).whole(), rate, len(chans)

    def wav_rate(self, device: int, dp: int, target_rate: Optional[float] = None) -> int:
        """The sample rate (Hz) export_wav writes the stream at with `target_rate`: the
        target rounded to whole Hz, or with none the stream's output_rate. The stream is
        resampled when this differs from wav_rate(device, dp)."""
        self._open("wav_rate")
        native = self.output_rate(device, dp)
        if target_rate and int(round(target_rate)) != native:
            return int(round(target_rate))
        return native

    def export_wav(self, device: int, dp: int, path: str,
                   channels: Optional[List[int]] = None,
                   index_range: Optional[Tuple[int, int]] = None,
                   target_rate: Optional[float] = None) -> str:
        """Write one interleaved multichannel WAV for a (device, dataport).

        `target_rate` (Hz) resamples every channel to that rate before writing
        (band-limited; see dsp.resample) — e.g. decimate a PDM/odd-rate stream to
        48 kHz. None keeps the native rate. A stream of unknown rate is written at, and
        resampled from, ASSUMED_RATE_HZ (`output_rate`).

        The file is WAVE_FORMAT_EXTENSIBLE integer PCM. The container is 16, 24 or 32 bits
        (the widest channel's size, `container_bits`) and wValidBitsPerSample is that size.
        Each sample is its signed value left-justified in the container by its OWN channel's
        size, so a channel narrower than the widest reads at its true level, as in-app
        playback (`pcm_int16`) plays it. A value past a channel's size (resampling overshoots,
        and a PDM stream at full scale is kept unclipped, see decode_pdm) is clipped to it,
        not wrapped. The file is complete before it replaces an existing `path`."""
        self._open("export_wav")
        chans = channels if channels is not None else self.channels(device, dp)
        chans = [c for c in chans if (device, dp, c) in self._channels]
        if not chans:
            raise ValueError(f"device {device} dp {dp} has no channels to export")
        slices = {ch: self.samples(device, dp, ch) for ch in chans}
        if index_range is not None:
            i0, i1 = index_range
            slices = {ch: s[i0:i1] for ch, s in slices.items()}

        native = self.wav_rate(device, dp)
        out_rate = self.wav_rate(device, dp, target_rate)
        bits = max(self.sample_bits(device, dp, ch) for ch in chans)
        cbits = container_bits(bits)
        try:                                    # before any resampling work
            _check_wav_format(len(chans), out_rate, cbits)
        except ValueError as exc:
            raise ValueError(f"device {device} dp {dp}: {exc}") from None
        if out_rate != native:
            from ..dsp import resample
            slices = {ch: resample(s, native, out_rate, put=self._arrays.put)
                      for ch, s in slices.items()}

        length = max((len(s) for s in slices.values()), default=0)
        data_bytes = length * len(chans) * (cbits // 8)
        if data_bytes > _WAV_MAX_DATA_BYTES:
            raise ValueError(f"{data_bytes} bytes of audio exceed the 4 GiB a WAV file holds; "
                             "export a narrower range or fewer channels")

        # Frames are built a block at a time at the container width (little-endian): 16-bit
        # in int16, 24- and 32-bit in int32, 24-bit packing the low 3 bytes. Each value is
        # rounded, clipped to its channel's size, then shifted up to the container's top bit.
        dt = np.dtype("<i2") if cbits == 16 else np.dtype("<i4")
        tops = [(1 << (self.sample_bits(device, dp, ch) - 1)) - 1 for ch in chans]

        def write(f) -> None:
            f.write(wav_header(len(chans), out_rate, cbits, bits, data_bytes))
            for sl in blockwise(length):
                frames = np.zeros((sl.stop - sl.start, len(chans)), dtype=dt)
                for col, (ch, top) in enumerate(zip(chans, tops)):
                    part = np.rint(np.asarray(slices[ch][sl]))
                    own = self.sample_bits(device, dp, ch)
                    frames[:part.size, col] = np.left_shift(
                        np.clip(part, -top - 1, top).astype(np.int64), cbits - own)
                flat = frames.reshape(-1)
                if cbits == 24:          # low 3 little-endian bytes of the int32 two's complement
                    f.write(np.ascontiguousarray(flat.view(np.uint8).reshape(-1, 4)[:, :3]).tobytes())
                else:
                    f.write(flat.tobytes())
            if data_bytes & 1:
                f.write(b"\0")                 # chunks are word-aligned

        write_whole(path, write)
        return path

    def export_all(self, directory: str, prefix: str = "swi3s",
                   streams: Optional[List[Tuple[int, int]]] = None,
                   sample_range: Optional[Tuple[int, int]] = None,
                   target_rate: Optional[float] = None) -> List[str]:
        """Export selected (device, dp) streams (default all), optionally
        resampled to `target_rate` Hz."""
        self._open("export_all")
        out = []
        for dev, dp in (streams if streams is not None else self.streams()):
            rng = None
            if sample_range is not None and self.channels(dev, dp):
                rng = self.stream_index_range(dev, dp, *sample_range)
            path = os.path.join(directory, f"{prefix}_dev{dev}_dp{dp}.wav")
            out.append(self.export_wav(dev, dp, path, index_range=rng,
                                       target_rate=target_rate))
        return out
