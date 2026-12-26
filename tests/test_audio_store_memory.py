"""An audio store's memory on a disk-backed store: every operation's peak traced RAM is
independent of the channel's length (a fixed multiple of one block plus the value it returns),
playback from the start included, read a sink's block at a time, and the block algorithms
equal the whole-array ones exactly."""
from __future__ import annotations

import numpy as np
import pytest
from native_states import run_child

from swi3s_studio.dsp import filters, resample

# Each operation on a store `st` of one 16-bit channel (device 0, DP 1) at 48 kHz.
OPS = {
    "set_processing gain": "st.set_processing(0, 1, SP(gain_db=6.0))",
    "set_processing hpf": "st.set_processing(0, 1, SP(highpass_hz=20.0))",
    "set_processing dc": "st.set_processing(0, 1, SP(dc_block=True))",
    "set_processing all": "st.set_processing(0, 1, SP(dc_block=True, highpass_hz=20.0, gain_db=6.0))",
    "peak_db": "st.peak_db(0, 1)",
    "peak_db hpf": "st.peak_db(0, 1, highpass_hz=20.0, dc_block=True)",
    "transport_gaps": "st.transport_gaps(0, 1, 0)",
    "envelope": "st.envelope(0, 1, 0, 0, n, 2048)",
    "timing_is_irregular": "st.timing_is_irregular(0, 1)",
    "transport_step": "st.transport_step(0, 1, 0)",
    "pcm_int16": "st.pcm_int16(0, 1, start=n // 2, stop=n // 2 + 48000)",
    "pcm_play 24 resampled": "st.pcm_play(0, 1, start=n // 2, stop=n // 2 + 48000, depth=24, target_rate=44100)",
    "play from the start": "play(st.pcm_stream(0, 1))",
    "play from the start 24 resampled": "play(st.pcm_stream(0, 1, depth=24, target_rate=44100))",
    "play a mix from the start": "play(Mix([(0, st.pcm_stream(0, 1, target_rate=44100)), "
                                 "(4800, st.pcm_stream(0, 1, target_rate=44100))], 44100))",
    "export_wav": "st.export_wav(0, 1, os.path.join(folder, 'a.wav'))",
    "export_wav resampled": "st.export_wav(0, 1, os.path.join(folder, 'b.wav'), target_rate=44100)",
}

_CHILD = """
import os, tempfile, tracemalloc
import numpy as np
from swi3s_studio.store.arrays import Arrays
from swi3s_studio.store.audio_store import AudioStore, StreamProcessing as SP
from swi3s_studio.ui.audio_view import _MixPcm as Mix
def play(stream, block=4096):
    for f in range(0, stream.frames, block):
        stream.read(f, block)
n = {n}
folder = tempfile.mkdtemp()
cols = {{"device": np.zeros(n, np.int32), "dp": np.ones(n, np.int32),
        "channel": np.zeros(n, np.int32), "sample_size": np.full(n, 16, np.int32),
        "value": (np.arange(n) * 7919 % 65536).astype(np.uint32),
        "index": np.arange(n, dtype=np.uint64),
        "start_sample": (np.arange(n) * 10).astype(np.uint64),
        "flow_mode": np.zeros(n, np.int32), "transport_row": np.arange(n, dtype=np.int64)}}
tracemalloc.start()
base = tracemalloc.get_traced_memory()[0]
st = AudioStore.from_audio_columns(cols, {{(0, 1): 48000.0}}, capture_rate_hz=480000.0,
                                   arrays=Arrays(tempfile.mkdtemp(dir=folder)))
peaks = {{"build": tracemalloc.get_traced_memory()[1] - base}}
for name, op in {ops!r}.items():
    tracemalloc.reset_peak()
    before = tracemalloc.get_traced_memory()[0]
    out = eval(op)
    size = sum(getattr(v, "nbytes", 0) if not isinstance(v, bytes) else len(v)
               for v in (out if isinstance(out, tuple) else (out,)))
    peaks[name] = tracemalloc.get_traced_memory()[1] - before - size
    del out
print(repr(peaks))
"""

_SMALL, _LARGE = (2 << 20) + 1, (6 << 20) + 3   # past one block, so blocks overlap in both
_SLACK = 2 << 20                         # bytes a peak may grow from the one to the other


@pytest.fixture(scope="module")
def peaks():
    out = {}
    for n in (_SMALL, _LARGE):
        got = run_child(_CHILD.format(n=n, ops=OPS), timeout=600)
        assert got.startswith("{"), got
        out[n] = eval(got)                                              # noqa: S307
    return out


@pytest.mark.platform                     # a child process per length
@pytest.mark.parametrize("op", ["build", *OPS])
def test_peak_independent_of_length(peaks, op):
    """From 2M to 6M samples an operation's peak traced RAM, less the value it returns, grows
    by at most 2 MiB; the build's by at most the lexsort permutation, its one whole-capture
    temporary (8 bytes a sample)."""
    allowed = _SLACK + (8 * (_LARGE - _SMALL) if op == "build" else 0)
    assert peaks[_LARGE][op] - peaks[_SMALL][op] <= allowed, (peaks[_SMALL][op], peaks[_LARGE][op])


def _blocks_put(block):
    """A put that receives its blocks split again at `block` and assembles them."""
    def put(_name, dtype, n, blocks):
        out = np.empty(n, dtype=dtype)
        for off, b in blocks:
            out[off:off + len(b)] = b
        return out
    return put


@pytest.mark.parametrize("block", [7, 4096, 1 << 20])
@pytest.mark.parametrize("corner, rate", [(1.0, 48000.0), (20.0, 48000.0), (2000.0, 44100.0),
                                          (1.0, 8000.0)])
def test_block_equals_whole(monkeypatch, block, corner, rate):
    """The zero-phase filter run a block at a time, carrying its state, equals one pass over
    the whole signal sample for sample, at every block size."""
    rng = np.random.default_rng(int(corner))
    x = rng.normal(size=20_011) * 1000 + 300
    whole = filters.highpass(x, corner, rate)
    monkeypatch.setattr(filters, "_BLOCK", block)
    assert np.array_equal(filters.highpass(x, corner, rate, put=_blocks_put(block)), whole)
    assert np.array_equal(filters.highpass(x.astype(np.int32), corner, rate),
                          filters.highpass(x.astype(np.int32).astype(np.float64), corner, rate))


@pytest.mark.parametrize("rates", [(48000, 44100), (3_072_000, 48000), (44100, 96000)])
def test_resample_reader_matches_array(rates):
    """Resampling reads its input a window at a time in its own dtype and writes its output
    through a sink: the numbers equal resampling the float64 array into memory."""
    x = (np.random.default_rng(1).normal(size=50_000) * 3000).astype(np.int32)
    want = resample(x.astype(np.float64), *rates)
    got = resample(x, *rates, put=_blocks_put(0))
    assert np.array_equal(got, want)


@pytest.mark.parametrize("n", [0, 1])
def test_a_signal_of_fewer_than_two_samples_comes_back_unchanged(n):
    x = np.arange(n, dtype=np.int32) + 7
    got = filters.highpass(x, 20.0, 48000.0)
    assert got.dtype == np.float64 and np.array_equal(got, x)


@pytest.mark.parametrize("block", [7, 1 << 20])
@pytest.mark.parametrize("n, padlen", [(2, None), (5, None), (500, 0), (2, 0)])
def test_a_short_or_unextended_signal_is_filtered_both_ways(monkeypatch, block, n, padlen):
    """With no extension (padlen 0) the forward pass starts from the steady state of the first
    sample and the backward one from that of the forward pass's last; a signal of two or five
    samples, its extension shrunk to fit, is filtered; a constant comes back as zero, with
    no transient, either way."""
    monkeypatch.setattr(filters, "_BLOCK", block)
    sos = filters.butter_highpass_sos(20.0, 48000.0)
    x = np.random.default_rng(n).normal(size=n) * 1000 + 300
    got = filters.sosfiltfilt(sos, x, padlen=padlen)
    if padlen == 0:
        zi = filters.sosfilt_zi(sos)
        fwd = filters.sosfilt(sos, x, zi * x[0])[0]
        want = filters.sosfilt(sos, fwd[::-1], zi * fwd[-1])[0][::-1]
        assert np.allclose(got, want, rtol=0, atol=1e-9)
    assert got.shape == (n,) and np.all(np.isfinite(got))
    flat = filters.sosfiltfilt(sos, np.full(n, 300.0), padlen=padlen)
    assert np.allclose(flat, 0.0, rtol=0, atol=1e-6)
