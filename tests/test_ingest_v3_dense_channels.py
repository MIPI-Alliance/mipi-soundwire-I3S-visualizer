"""Dense version-3 channels: clocks sampled just above twice their rate and other runs of
one-sample deltas, whose zero delta codes put a candidate chain start throughout every delta
run. Each reads whole and by window with no warning, its chain found in one pass of the
source; as a .sal written by export_sal it is read whole, by window and by the Open Capture
probe, and export then import is the identity.

Every capture here is built in the test.
"""
import io
import os

import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import probe, sal_export, saleae_binary, saleae_sal, saleae_v3
from swi3s_studio.ingest.capture import Capture

_FS = 25_000_000
# fs / 2f in thousandths, 1.000 to 1.200 in steps of 0.005: at 25 MS/s, clocks from 12.5 MHz
# down to 10.42 MHz.
_RATIOS = tuple(range(1000, 1201, 5))
_SIZES_MB = (10, 20, 40)
_CHUNK = 1 << 20


def _clock(milli: int, k0: int, k1: int) -> np.ndarray:
    """Edges k0+1 .. k1 of a clock with half-period `milli` / 1000 samples, at
    ceil(k * milli / 1000)."""
    k = np.arange(k0 + 1, k1 + 1, dtype=np.int64)
    k *= milli
    k += 999
    k //= 1000
    return k


def _shape(kind: str, n: int) -> np.ndarray:
    """`n` edges of a dense shape: their deltas are one sample with a two here and there."""
    if kind.startswith("clock "):
        return _clock(int(kind.split()[1]), 0, n)
    d = np.ones(n, dtype=np.int64)
    if kind == "ones and twos":
        d[1::2] = 2
    elif kind == "eight ones then a two":
        d[8::9] = 2
    elif kind.startswith("a two at random"):
        p = 1 / float(kind.split()[-1])
        d[np.random.default_rng(n).random(n) < p] = 2
    return np.cumsum(d, out=d)


def _equal_by_chunks(got: np.ndarray, kind: str, n: int) -> bool:
    """Whether `got` holds the `n` edges of `kind`, compared a chunk at a time for a clock
    (whose edges are a formula) and whole otherwise."""
    if got.size != n:
        return False
    if not kind.startswith("clock "):
        return np.array_equal(got, _shape(kind, n))
    milli = int(kind.split()[1])
    return all(np.array_equal(got[i:i + _CHUNK], _clock(milli, i, min(n, i + _CHUNK)))
               for i in range(0, n, _CHUNK))


class _Recording:
    """A stream of `data` counting its seeks and the bytes its reads return."""

    def __init__(self, data: bytes) -> None:
        self.f, self.size, self.seeks, self.read_bytes = io.BytesIO(data), len(data), [], 0

    def read(self, n):
        out = self.f.read(n)
        self.read_bytes += len(out)
        return out

    def seek(self, pos):
        self.seeks.append(pos)
        self.f.seek(pos)


def _reads_whole_and_by_window_in_one_pass(kind: str, n: int) -> None:
    edges = _shape(kind, n)
    end = int(edges[-1]) + 5
    i0 = n // 3
    window = (int(edges[i0]), int(edges[i0 + 65_536]))
    want = edges[i0 + 1:i0 + 65_536]
    blob = saleae_binary.build_logic2_channel_v3(False, edges, sample_rate_hz=_FS, unix_ms=1,
                                                 frac_ms=0.0, capture_end=end)
    del edges
    src = _Recording(blob)
    chain = saleae_v3.walk_headers(src, "ch")
    # The metadata's zero run is the first group of candidates, which breaks within the
    # first read: that pass stops there.
    assert src.seeks == [0, 0] and src.read_bytes <= len(blob) + saleae_v3.SEARCH_READ, (
        "the chain search read the blob more than once")
    assert (chain.start, chain.end_sample) == (51, end)
    got = saleae_v3.read_stream(saleae_v3.StreamSource(io.BytesIO(blob), len(blob)),
                                window=window, label="ch")
    assert np.array_equal(got.samples, want) and got.notes == []
    whole = saleae_v3.read_bytes(blob, label="ch")
    del blob
    assert whole.notes == [] and _equal_by_chunks(whole.samples, kind, n)


@pytest.mark.parametrize("size_mb", _SIZES_MB)
@pytest.mark.parametrize("milli", _RATIOS)
def test_a_clock_just_above_twice_its_rate_reads_whole_and_by_window_in_one_pass(milli,
                                                                                  size_mb):
    """A clock at fs / 2f from 1.000 to 1.200 (12.5 to 10.42 MHz at 25 MS/s), as one
    channel of 10, 20 and 40 MB."""
    _reads_whole_and_by_window_in_one_pass(f"clock {milli}", size_mb * 1_000_000)


@pytest.mark.parametrize("size_mb", _SIZES_MB)
@pytest.mark.parametrize("kind", ["ones", "ones and twos", "eight ones then a two",
                                  "a two at random in 2", "a two at random in 40"])
def test_a_dense_channel_reads_whole_and_by_window_in_one_pass(kind, size_mb):
    _reads_whole_and_by_window_in_one_pass(kind, size_mb * 1_000_000)


@pytest.mark.parametrize("milli, size_mb", [
    (1000, 20), (1075, 20), (1080, 20), (1085, 20), (1090, 20), (1095, 20), (1200, 20),
    (1085, 10), (1085, 40)])
def test_an_exported_dense_clock_is_read_back_whole_by_window_and_by_the_probe(
        milli, size_mb, tmp_path):
    """export_sal of a dense clock (and a data line on every seventh clock edge), then the
    probe, a whole load and a windowed load: no note, the probe's duration is the capture's
    span, and the loads give the clock back."""
    n = size_mb * 1_000_000
    clk = _clock(milli, 0, n)
    last = int(clk[-1])
    s0, s1 = int(clk[n // 3]), int(clk[n // 3 + 65_536])
    want = clk[(clk > s0) & (clk < s1)] - s0
    path = os.path.join(tmp_path, "c.sal")
    sal_export.export_sal(Capture(sample_rate_hz=_FS, clock_edges=clk, data_edges=clk[::7],
                                  initial_clock=False, initial_data=False,
                                  source="synthetic"), path)
    del clk
    got = probe.probe([path])
    assert got.notes == [] and got.duration_s == (last + 1) / _FS, (got.notes, got.duration_s)
    with import_notes.collect() as notes:
        cut = saleae_sal.load_capture(path, 0, 1, window=(s0, s1), max_bytes=0)
        assert np.array_equal(cut.clock_edges, want)
        whole = saleae_sal.load_capture(path, 0, 1, max_bytes=0)
    assert list(notes) == []
    assert _equal_by_chunks(whole.clock_edges, f"clock {milli}", n)
    assert np.array_equal(whole.data_edges[:_CHUNK], _clock(milli, 0, 7 * _CHUNK)[::7])
