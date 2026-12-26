"""The Audio envelope's contract (AudioStore.envelope): at most 3 x max_points points, each
point's min/max exact over the samples it covers, the points' coverage contiguous over the
window, consecutive points connected iff their coverage lies in one run, a middle point
disconnected on both sides, and no gap-free bin split; checked against brute force over gap
layouts up to a gap after every other sample."""
from __future__ import annotations

import numpy as np
import pytest

from swi3s_studio.store.audio_store import AudioStore

_N = 500_000


def _store(gaps_every: int, seed: int = 0):
    """One 16-bit channel of _N samples whose transport has a dropout after every
    `gaps_every`-th sample (0: none), as rows that jump by 10 intervals."""
    rng = np.random.default_rng(seed)
    adv = np.ones(_N, dtype=np.int64)
    if gaps_every:
        adv[gaps_every::gaps_every] = 10
    rows = np.cumsum(adv) - 1
    cols = {"device": np.zeros(_N, np.int32), "dp": np.ones(_N, np.int32),
            "channel": np.zeros(_N, np.int32), "sample_size": np.full(_N, 16, np.int32),
            "value": rng.integers(0, 65536, _N).astype(np.uint32),
            "index": np.arange(_N, dtype=np.uint64),
            "start_sample": (rows * 100).astype(np.uint64), "transport_row": rows}
    return AudioStore.from_audio_columns(cols, {(0, 1): 48000.0}, capture_rate_hz=4.8e6)


_LAYOUTS = {"no gaps": 0, "G=999": 500, "G=62499": 8, "G=249999": 2}


@pytest.fixture(scope="module", params=sorted(_LAYOUTS))
def layout(request):
    return request.param, _store(_LAYOUTS[request.param])


def test_points_bounded(layout):
    name, st = layout
    for max_points in (64, 2048):
        for lo, hi in ((0, _N), (_N // 3, _N // 3 + _N // 100), (123, 124 + 7 * max_points)):
            x, _, _ = st.envelope(0, 1, 0, lo, hi, max_points)
            assert x.size <= (max_points if name == "no gaps" else 3 * max_points)


def test_envelope_contract_against_brute_force(layout):
    name, st = layout
    samples = np.asarray(st.samples(0, 1, 0), dtype=np.int64)
    gaps = np.asarray(st.transport_gaps(0, 1, 0))
    is_gap = np.zeros(_N, dtype=bool)
    is_gap[gaps] = True
    rng = np.random.default_rng(len(name))
    for _ in range(25):
        lo = int(rng.integers(0, _N - 2))
        hi = int(rng.integers(lo + 1, min(_N, lo + int(rng.choice([50, 5000, _N])))) + 1)
        x, mn, mx, first, end = st._envelope(0, 1, 0, lo, hi, int(rng.choice([16, 256, 2048])))
        assert np.all(np.diff(x) > 0) and np.all(first < end)
        for k in range(x.size):                      # exact over what each point covers
            seg = samples[first[k]:end[k]]
            assert (mn[k], mx[k]) == (seg.min(), seg.max())
            assert first[k] <= x[k] < end[k]
        assert np.array_equal(first[1:], end[:-1])    # coverage contiguous, in order
        assert first[0] <= lo and end[-1] >= hi       # and over the whole window
        cum = np.concatenate(([0], np.cumsum(is_gap)))
        connected = cum[x[1:]] == cum[x[:-1]]         # no gap g with x[k] <= g < x[k+1]
        one_run = cum[end[1:] - 1] == cum[first[:-1]]
        assert np.array_equal(connected, one_run)
        inner = cum[end - 1] - cum[first] > 0         # a point covering a gap: a middle one
        assert not np.any(inner[1:] & connected) and not np.any(inner[:-1] & connected)
