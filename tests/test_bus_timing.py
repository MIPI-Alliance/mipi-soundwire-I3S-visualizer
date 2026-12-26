"""Tests for analysis.bus_timing — per-transition setup/hold from a synthetic capture
with known geometry. Validates the tr_* arrays the Timing pane actually consumes.
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pytest

from swi3s_studio.analysis.bus_timing import measure_bus_timing
from swi3s_studio.ingest.capture import Capture

RATE = 250_000_000   # 4 ns/sample


def _synthetic(ui_samples=20, data_offset=4, n=4000):
    """Clock toggling every `ui_samples` samples; the data line transitions
    `data_offset` samples into each UI. So every UI: setup = (ui-offset), hold =
    offset, and the transition phase within the UI = offset/ui."""
    clk = np.arange(ui_samples, ui_samples * (n + 1), ui_samples, dtype=np.uint64)
    dat = clk + data_offset
    return Capture(clock_edges=clk, data_edges=dat.astype(np.uint64),
                   initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")


def test_a_clock_pause_inside_a_region_is_not_measured():
    """A clock paused for 1000 UIs, with one data edge inside the paused UI: that
    transition is dropped and no margin exceeds one UI plus one sample."""
    cap = _synthetic(ui_samples=20, data_offset=4)
    clk = cap.clock_edges.astype(np.int64).copy()
    k, pause = 2001, 20_000
    clk[k:] += pause
    dat = cap.data_edges.astype(np.int64).copy()
    dat[k:] += pause
    dat[k - 1] = clk[k - 1] + 10_000                     # a data edge in the paused UI
    paused = Capture(clock_edges=clk.astype(np.uint64), data_edges=dat.astype(np.uint64),
                     initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")
    whole, t = measure_bus_timing(cap), measure_bus_timing(paused)
    one_ui_and_a_sample = t.ui_ns + 1e9 / RATE
    assert max(t.tr_setup_ns.max(), t.tr_hold_ns.max()) <= one_ui_and_a_sample
    assert t.tr_setup_ns.size == whole.tr_setup_ns.size - 1


def test_setup_hold_geometry():
    t = measure_bus_timing(_synthetic(ui_samples=20, data_offset=4))
    assert t is not None
    assert abs(t.ui_ns - 80.0) < 1.0, t.ui_ns
    # every transition: setup 64 ns ((20-4)*4), hold 16 ns (4*4)
    assert abs(float(np.median(t.tr_setup_ns)) - 64.0) < 2.0, np.median(t.tr_setup_ns)
    assert abs(float(np.median(t.tr_hold_ns)) - 16.0) < 2.0, np.median(t.tr_hold_ns)
    # both clock polarities carry the same geometry (setup keyed to the sampling edge,
    # hold to the previous edge)
    for want in (True, False):
        s = t.tr_setup_ns[t.tr_setup_clk_rising == want]
        h = t.tr_hold_ns[t.tr_hold_clk_rising == want]
        assert s.size > 100 and h.size > 100, (s.size, h.size)
        assert abs(float(np.median(s)) - 64.0) < 2.0, np.median(s)
        assert abs(float(np.median(h)) - 16.0) < 2.0, np.median(h)
    # each transition contributes exactly one setup and one hold — equal counts
    assert t.tr_setup_ns.size == t.tr_hold_ns.size == t.n_data_edges


def test_a_transition_on_a_clock_edge_sample_belongs_to_the_next_edge():
    """The decoder reads the data line one sample before each clock edge, so a data edge
    on a clock edge's own sample is seen at the NEXT edge: hold 0, setup one UI, and the
    next column."""
    cap = _synthetic(ui_samples=20, data_offset=0, n=4000)
    segs = [{"start_ui": 0, "column_count": 16}]
    t = measure_bus_timing(cap, segments=segs)
    assert t is not None
    ui_ns = 20 * 1e9 / RATE
    assert np.all(t.tr_hold_ns == 0.0)
    assert np.all(t.tr_setup_ns == ui_ns)
    clk = cap.clock_edges.astype(np.int64)
    # transition at clk[k] is sampled by edge k+1 (UI index k+1), so its column is (k+1) % 16
    k = np.searchsorted(clk, t.tr_sample.astype(np.int64))
    assert np.array_equal(t.tr_column, (k + 1) % 16)


def test_transition_phase():
    # phase within the UI = hold / (setup + hold) = offset/ui = 4/20 = 0.2
    t = measure_bus_timing(_synthetic(ui_samples=20, data_offset=4))
    phase = t.tr_hold_ns / (t.tr_setup_ns + t.tr_hold_ns)
    assert abs(float(np.median(phase)) - 0.2) < 0.05, float(np.median(phase))


def test_too_few_edges_returns_none():
    cap = Capture(clock_edges=np.arange(10, dtype=np.uint64),
                  data_edges=np.arange(5, dtype=np.uint64),
                  initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")
    assert measure_bus_timing(cap) is None


def test_tight_setup():
    # data transitions 1 sample before the sample edge -> setup ~4 ns (near zero)
    t = measure_bus_timing(_synthetic(ui_samples=20, data_offset=19))
    assert float(np.percentile(t.tr_setup_ns, 5)) < 8.0, np.percentile(t.tr_setup_ns, 5)
    assert abs(float(np.median(t.tr_hold_ns)) - 76.0) < 2.0, np.median(t.tr_hold_ns)  # 19*4


def test_held_bits_no_multi_ui():
    # Data transitions only once every `stride` UIs (the line holds in between). Each
    # measured margin is bounded by its own UI (setup/hold <= UI), so a held run never
    # inflates a margin into a multi-UI gap; only the ~1/stride real transitions count.
    ui, off, stride, n = 20, 4, 5, 4000
    clk = np.arange(ui, ui * (n + 1), ui, dtype=np.uint64)
    dat = (clk[::stride] + off).astype(np.uint64)
    cap = Capture(clock_edges=clk, data_edges=dat,
                  initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")
    t = measure_bus_timing(cap)
    assert t is not None
    assert abs(float(np.median(t.tr_setup_ns)) - 64.0) < 4.0, np.median(t.tr_setup_ns)
    assert abs(float(np.median(t.tr_hold_ns)) - 16.0) < 4.0, np.median(t.tr_hold_ns)
    assert float(t.tr_setup_ns.max()) < 1.5 * t.ui_ns, t.tr_setup_ns.max()   # no multi-UI
    assert t.n_data_edges < 0.6 * n, t.n_data_edges   # ~1/stride of the UIs transitioned


def test_region_bounds_exclude_out_of_range():
    # start_sample/end_sample restrict to a sub-range; transitions outside are dropped.
    t_all = measure_bus_timing(_synthetic(ui_samples=20, data_offset=4, n=4000))
    lo, hi = 20_000, 40_000                         # samples ~ UIs 1000..2000
    t = measure_bus_timing(_synthetic(ui_samples=20, data_offset=4, n=4000),
                           start_sample=lo, end_sample=hi)
    assert t is not None
    assert t.n_data_edges < t_all.n_data_edges
    assert t.tr_sample.min() >= lo and t.tr_sample.max() < hi
    assert abs(float(np.median(t.tr_setup_ns)) - 64.0) < 2.0   # geometry unchanged


def test_n_clock_edges_counts_the_region_not_the_capture():
    cap = _synthetic(ui_samples=20, data_offset=4, n=4000)
    whole = measure_bus_timing(cap)
    half = measure_bus_timing(cap, start_sample=19_999, end_sample=40_000)
    assert whole.n_clock_edges == 4000
    assert half.n_clock_edges == 1000        # clock edges in [19999, 40000), one per 20 samples


@pytest.mark.parametrize("ui", [20, 21])
def test_a_region_that_starts_on_a_clock_edge_is_measured_as_cut_out(ui):
    """The clock edge at a region's start is the level it starts at, as `Capture.subcapture`
    folds it: neither it nor the transition after it is counted or measured."""
    cap = _synthetic(ui_samples=ui, data_offset=4, n=4000)
    lo, hi = int(cap.clock_edges[1000]), int(cap.clock_edges[2000])
    region = measure_bus_timing(cap, start_sample=lo, end_sample=hi)
    cut = measure_bus_timing(cap.subcapture(lo, hi))
    cut.tr_sample = cut.tr_sample + lo
    assert region.n_clock_edges == 999
    _assert_same(region, cut)


def _dlv_capture(rows=200, cols=16, ui=20, offset=3):
    """A DP wire toggling at every UI boundary (+offset), and the row-start samples."""
    row = cols * ui
    syncs = np.arange(rows + 1, dtype=np.int64) * row + 100
    dp = (syncs[:-1, None] + np.arange(cols)[None, :] * ui + offset).reshape(-1)
    cap = Capture(clock_edges=dp.astype(np.uint64), data_edges=dp.astype(np.uint64),
                  initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")
    return cap, (syncs, float(ui)), [{"start_sample": int(syncs[0]), "start_ui": 0,
                                      "column_count": cols}]


def test_dlv_margins_match_the_mid_ui_grid_and_columns():
    cap, rc, segs = _dlv_capture()
    t = measure_bus_timing(cap, segments=segs, recovered_clock=rc)
    assert t is not None
    # A transition 3 samples after a UI boundary: the latch point 10 samples into the UI is
    # 7 samples later (setup 28 ns), and the previous latch point 13 samples earlier (hold
    # 52 ns).
    assert abs(float(np.median(t.tr_setup_ns)) - 28.0) < 0.5
    assert abs(float(np.median(t.tr_hold_ns)) - 52.0) < 0.5
    assert set(np.unique(t.tr_column).tolist()) <= set(range(16))
    assert abs(t.ui_ns - 80.0) < 0.5
    assert t.n_clock_edges == 200 * 16             # mid-UI points of the rows measured


def test_dlv_ui_estimate_uses_at_most_max_edges_rows():
    cap, (syncs, ui), segs = _dlv_capture(rows=50)
    row = 16 * 20
    lengths = np.where(np.arange(50) < 10, row, 2 * row)    # rows from 10 on are twice as long
    syncs = 100 + np.concatenate([[0], np.cumsum(lengths)])
    t_all = measure_bus_timing(cap, segments=segs, recovered_clock=(syncs, ui))
    t_few = measure_bus_timing(cap, segments=segs, recovered_clock=(syncs, ui), max_edges=5)
    assert t_few.ui_ns == 80.0 and t_all.ui_ns > 80.0


# ---------------------------------------------------------------------------
# Asymmetric geometry: every (clock polarity x data direction) category differs
# ---------------------------------------------------------------------------

def _eye_capture(groups=300):
    """A forwarded-clock capture with unequal phases (24 samples high, 16 low) whose
    transitions fall in four different categories, one offset each.

    Clock edge k is rising for even k (initial clock low). Group g places four
    transitions in the UIs ending at sample edges 10+8g + (0, 2, 3, 5): the first two
    are sampled by a rising edge, the last two by a falling edge, and the data
    direction alternates with the transition's index (even = rising). Offsets after the
    previous edge are 2, 5, 8, 11 samples."""
    n = 10 + 8 * groups + 8
    gaps = np.where(np.arange(n) % 2 == 0, 24, 16)           # the gap AFTER edge k
    clk = 20 + np.concatenate([[0], np.cumsum(gaps[:-1])]).astype(np.int64)
    end_i = (10 + 8 * np.arange(groups)[:, None] + np.array([0, 2, 3, 5])[None, :]).reshape(-1)
    off = np.tile(np.array([2, 5, 8, 11]), groups)
    dat = clk[end_i - 1] + off
    cap = Capture(clock_edges=clk.astype(np.uint64), data_edges=dat.astype(np.uint64),
                  initial_clock=False, initial_data=False, sample_rate_hz=RATE, source="test")
    return cap, clk, dat, end_i


def test_eye_arrays_pin_clock_polarity_data_direction_and_duty():
    cap, clk, dat, end_i = _eye_capture()
    t = measure_bus_timing(cap)
    assert t is not None and t.n_data_edges == dat.size
    j = np.arange(dat.size)
    assert t.tr_sample.tolist() == dat.tolist()
    assert np.allclose(t.tr_setup_ns, (clk[end_i] - dat) * 4.0)
    assert np.allclose(t.tr_hold_ns, (dat - clk[end_i - 1]) * 4.0)
    # The sampling edge is rising for an even edge index; the previous edge is the other.
    assert t.tr_setup_clk_rising.tolist() == (end_i % 2 == 0).tolist()
    assert t.tr_hold_clk_rising.tolist() == (end_i % 2 == 1).tolist()
    # The first transition drives the line high from its low initial level, then they alternate.
    assert t.tr_data_rising.tolist() == (j % 2 == 0).tolist()
    # The four categories are all present, each with its own setup: a UI ending in a
    # rising edge is a low phase (16 samples), one ending in a falling edge a high phase (24).
    combos = {(bool(c), bool(d)): float(np.median(t.tr_setup_ns[(t.tr_setup_clk_rising == c)
                                                                  & (t.tr_data_rising == d)]))
              for c in (True, False) for d in (True, False)}
    assert combos == {(True, True): 56.0, (True, False): 44.0,
                      (False, True): 64.0, (False, False): 52.0}
    # Clock phases: high after a rising edge, low after a falling one.
    assert t.clock_high_ns == 96.0 and t.clock_low_ns == 64.0


def test_eye_columns_count_from_the_segment_start():
    cap, clk, dat, end_i = _eye_capture()
    segs = [{"start_ui": 4, "column_count": 7}, {"start_ui": 1000, "column_count": 12}]
    t = measure_bus_timing(cap, segments=segs)
    want = np.where(end_i < 1000, (end_i - 4) % 7, (end_i - 1000) % 12)
    assert t.tr_column.tolist() == want.tolist()
    assert (measure_bus_timing(cap).tr_column == -1).all()


def test_the_edge_count_floors_are_exact():
    def cap(n_clk, n_dat):
        clk = np.arange(1, n_clk + 1, dtype=np.uint64) * 20
        dat = clk[10:10 + n_dat] + 4
        return Capture(clock_edges=clk, data_edges=dat, initial_clock=False,
                       initial_data=False, sample_rate_hz=RATE, source="test")
    assert measure_bus_timing(cap(99, 40)) is None
    assert measure_bus_timing(cap(100, 40)) is not None
    assert measure_bus_timing(cap(200, 15)) is None
    assert measure_bus_timing(cap(200, 16)) is not None


def test_dlv_columns_name_the_column_that_latches_each_transition():
    cap, rc, segs = _dlv_capture()
    t = measure_bus_timing(cap, segments=segs, recovered_clock=rc)
    # Row starts are at 100 + 320 r and columns are 20 samples wide; a transition just
    # after a column boundary is latched by that column.
    want = ((t.tr_sample - 100) // 20) % 16
    assert t.tr_column.tolist() == want.tolist()
    # A transition exactly at end_sample is outside the region.
    stop = int(t.tr_sample[40])
    cut = measure_bus_timing(cap, segments=segs, recovered_clock=rc, end_sample=stop)
    assert cut.tr_sample.max() < stop


# ---- a region is measured as if it were cut out --------------------------------------------

_BIG_UI = {"1M": 1_000_000, "4M": 4_000_000}


def _sparse(n_ui, ui=20, every=1):
    """A clock toggling every `ui` samples for `n_ui` UIs, its data line moving 4 samples into
    every `every`-th UI, and two decode segments (16 columns, then 8 from the middle)."""
    clk = np.arange(1, n_ui + 1, dtype=np.uint64) * np.uint64(ui)
    dat = clk[::every] + np.uint64(4)
    cap = Capture(clock_edges=clk, data_edges=dat, initial_clock=False, initial_data=False,
                  sample_rate_hz=RATE, source="test")
    return cap, [{"start_ui": 0, "column_count": 16},
                 {"start_ui": n_ui // 2 + 3, "column_count": 8}]


def _cut_out(cap, segs, lo, hi):
    """measure_bus_timing of the region [lo, hi) of `cap`, and of the same region of `cap` cut
    to [lo - 2 UI, hi + 2 UI), its samples and UI indices shifted back to `cap`'s."""
    whole = measure_bus_timing(cap, segments=segs, start_sample=lo, end_sample=hi)
    c0 = lo - 40
    cut = cap.subcapture(c0, hi + 40)
    k0 = int(np.searchsorted(cap.clock_edges, c0, side="right"))
    shifted = [dict(s, start_ui=int(s["start_ui"]) - k0) for s in segs]
    alone = measure_bus_timing(cut, segments=shifted, start_sample=lo - c0, end_sample=hi - c0)
    if alone is not None:
        alone.tr_sample = alone.tr_sample + c0
    return whole, alone


def _assert_same(a, b):
    assert (a is None) == (b is None)
    if a is None:
        return
    for f in ("ui_ns", "clock_high_ns", "clock_low_ns", "n_clock_edges", "n_data_edges"):
        assert getattr(a, f) == getattr(b, f), f
    for f in ("tr_setup_ns", "tr_hold_ns", "tr_data_rising", "tr_setup_clk_rising",
              "tr_hold_clk_rising", "tr_sample", "tr_column"):
        assert np.array_equal(getattr(a, f), getattr(b, f)), f


@pytest.mark.parametrize("where", ["start", "middle", "end"])
@pytest.mark.parametrize("region_ui", [20_000, 2_000_000])
@pytest.mark.parametrize("size", list(_BIG_UI))
def test_a_region_is_measured_as_if_cut_out(size, region_ui, where):
    n = _BIG_UI[size]
    if region_ui >= n:
        pytest.skip("the region is the capture")
    cap, segs = _sparse(n)
    k = {"start": 5, "middle": n // 2 - region_ui // 2, "end": n - region_ui - 5}[where]
    lo, hi = int(cap.clock_edges[k]), int(cap.clock_edges[k + region_ui])
    _assert_same(*_cut_out(cap, segs, lo, hi))


@pytest.mark.parametrize("clock,data", [(99, None), (100, None), (101, None),
                                        (None, 15), (None, 16), (None, 17)])
def test_the_edge_count_gate_counts_the_region(clock, data):
    """A region of 99, 100 or 101 clock edges, or of 15, 16 or 17 data edges, inside a large
    capture is measured as it is cut out: None below the gate, a result at it."""
    every = 1 if data is None else 20
    cap, segs = _sparse(1_000_000, every=every)
    k = 400_000
    if clock is not None:
        lo, hi = int(cap.clock_edges[k]) - 1, int(cap.clock_edges[k + clock])
    else:
        lo = int(cap.data_edges[k // 20]) - 4
        hi = int(cap.data_edges[k // 20 + data]) - 4
    whole, alone = _cut_out(cap, segs, lo, hi)
    _assert_same(whole, alone)
    assert (whole is None) == ((clock or 100) < 100 or (data or 16) < 16)


def _big_dlv(rows, cols=16, ui=20):
    cap, (syncs, u), segs = _dlv_capture(rows=rows, cols=cols, ui=ui)
    return cap, syncs, u, segs


@pytest.mark.parametrize("dp_edges", [15, 16, 17])
def test_a_dlv_region_gate_counts_the_regions_dp_edges(dp_edges):
    """A DLV region holding 15, 16 or 17 DP edges inside a large capture is measured as it is
    cut out: None below 16, a result at it."""
    cap, (syncs, ui), segs = _dlv_capture(rows=20_000)
    dp = syncs[:-1] + 3                                # one DP edge per row
    cap = Capture(clock_edges=dp.astype(np.uint64), data_edges=dp.astype(np.uint64),
                  initial_clock=False, initial_data=True, sample_rate_hz=RATE, source="test")
    lo, hi = int(syncs[10_000]) - 1, int(syncs[10_000 + dp_edges]) - 1
    t = measure_bus_timing(cap, segments=segs, start_sample=lo, end_sample=hi,
                           recovered_clock=(syncs, ui))
    c0 = lo - 400
    alone = measure_bus_timing(cap.subcapture(c0, hi + 400),
                               segments=[dict(s, start_sample=int(s["start_sample"]) - c0)
                                         for s in segs],
                               start_sample=lo - c0, end_sample=hi - c0,
                               recovered_clock=(syncs - c0, ui))
    assert (t is None) == (alone is None) == (dp_edges < 16)
    if t is not None:
        assert np.array_equal(t.tr_sample, alone.tr_sample + c0)
        assert np.array_equal(t.tr_column, alone.tr_column)


@pytest.mark.parametrize("path", ["fbcse", "dlv"])
def test_a_regions_memory_follows_the_region(path):
    """Measuring a 20000-UI region of a 4M-UI capture takes at most four times the memory of
    measuring the region cut out, plus 1 MB."""
    import tracemalloc
    if path == "fbcse":
        cap, segs = _sparse(4_000_000)
        k = 2_000_000
        lo, hi = int(cap.clock_edges[k]), int(cap.clock_edges[k + 20_000])
        kw = {"segments": segs}
        cut = cap.subcapture(lo - 40, hi + 40)
        cut_kw = {"segments": [dict(s, start_ui=int(s["start_ui"]) - k + 2) for s in segs],
                  "start_sample": 40, "end_sample": hi - lo + 40}
    else:
        cap, syncs, ui, segs = _big_dlv(250_000)
        lo, hi = int(syncs[125_000]), int(syncs[125_000 + 1250])
        kw = {"segments": segs, "recovered_clock": (syncs, ui)}
        cut = cap.subcapture(lo - 400, hi + 400)
        cut_kw = {"segments": [dict(s, start_sample=int(s["start_sample"]) - lo + 400)
                               for s in segs],
                  "recovered_clock": (syncs - (lo - 400), ui),
                  "start_sample": 400, "end_sample": hi - lo + 400}

    def peak(fn):
        tracemalloc.start()
        try:
            fn()
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    region = peak(lambda: measure_bus_timing(cap, start_sample=lo, end_sample=hi, **kw))
    alone = peak(lambda: measure_bus_timing(cut, **cut_kw))
    assert region <= 4 * alone + (1 << 20), (region, alone)


def test_a_dlv_region_reads_the_row_syncs_in_place():
    """A DLV region of 20000 UI of a 2e7-UI capture whose row syncs are read-only uint64 (as
    the Session holds them) reads them in place: the peak stays under half of one copy of them."""
    import tracemalloc

    from swi3s_studio.ingest.capture import Capture
    spu, cols, n_ui = 10, 16, 20_000_000
    syncs = np.arange(0, n_ui * spu, cols * spu, dtype=np.uint64)
    syncs.flags.writeable = False
    u0 = n_ui // 2
    flips = np.flatnonzero(np.random.default_rng(7).integers(0, 2, 20_000).astype(bool))
    dp = ((u0 + flips) * spu).astype(np.uint64)
    cap = Capture(dp, dp + 1, False, True, 100_000_000, source="test")
    lo, hi = u0 * spu, (u0 + 20_000) * spu
    tracemalloc.start()
    try:
        t = measure_bus_timing(cap, start_sample=lo, end_sample=hi,
                               recovered_clock=(syncs, float(spu)),
                               segments=[{"start_ui": 0, "start_sample": 0, "column_count": cols}])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert t is not None and t.n_data_edges > 1000
    assert peak < syncs.nbytes // 2, (peak, syncs.nbytes)
