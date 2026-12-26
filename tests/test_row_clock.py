"""One row clock per decode (`swi3s_studio/row_clock.py`): the session's sample, UI, row and
segment conversions keep the rules its header states, on every capture of `edge_windows`.

- (iii) `ui_index(sample_at_ui(u)) == u` for every UI u that holds a sample, and the next UI
  that holds one for a UI that holds none; UI 0 holds sample 0.
- (iv) on DLV, the sample the decoder reads each UI's bit at maps to that UI, and every bit a
  window read returns maps into the window's UIs; where a row overruns, the sample its last
  UI is read at, on the next Row Sync Point, is the next row's Column 0, and every window
  holding a bit's sample point returns the bit
  (`test_an_overrunning_dlv_row_keeps_every_bit_in_its_windows`).
- (v) `total_uis()` is the decoder's UI count, the last sample is in the last UI, and the
  bus-row count ends at that UI's row.
- (vi) a sample belongs to the segment whose rows hold its row: a region opens at its first
  row's Row Sync Point, and a sample before the first Row Sync Point is in the first row.
- On DLV the row clock is the one source of Row Sync Points: the drawn recovered clock, the
  missing-edge marks and the per-section UI read it (`test_dlv_row_syncs_have_one_source`).
- The session holds no clock arithmetic of its own (`test_session_holds_no_clock_arithmetic`).
"""
from __future__ import annotations

import ast
import dataclasses
import gc
import pathlib
import random
import tracemalloc
import weakref

import numpy as np
import pytest
from edge_windows import (
    DEMOS,
    DLV,
    OVERRUN,
    TIED,
    WIRE,
    dropped_syncs,
    empty_uis,
    row_log,
    rsps,
    sample_points,
    session,
    ui_count,
    windows,
)

from swi3s_studio.nputil import window_bound
from swi3s_studio.row_clock import DlvClock
from swi3s_studio.session import Session

ALL = DEMOS + DLV + TIED + WIRE + OVERRUN
_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _probe_uis(s: Session, n: int = 400) -> np.ndarray:
    """UIs 0..3, each segment's first UIs, the last four, every empty UI and `n` seeded
    others."""
    total = ui_count(s)
    rng = np.random.default_rng(total)
    picks = [np.arange(4), rng.integers(0, total, n), np.arange(total - 4, total), empty_uis(s)]
    for g in s.segments:
        first = int(g["start_ui"]) - int(g.get("cds_column", 0))
        picks.append(np.arange(first - 2, first + 3))
    u = np.unique(np.concatenate(picks))
    return u[(u >= 0) & (u < total)]


@pytest.mark.parametrize("name", ALL)
def test_ui_numbering_inverts(name):
    s = session(name)
    empty = set(empty_uis(s).tolist())
    assert s.ui_index(0) == 0 and s.sample_at_ui(0) == 0
    bad = []
    for u in _probe_uis(s).tolist():
        want = u
        while want in empty:
            want += 1
        got = s.ui_index(s.sample_at_ui(u))
        if got != want:
            bad.append((u, got, want))
    assert not bad, f"{len(bad)} UIs do not invert, first {bad[:5]}"


@pytest.mark.parametrize("name", ALL)
def test_total_uis_is_decoders(name):
    s = session(name)
    assert s.total_uis() == ui_count(s) == s.decoder.total_uis
    assert s.ui_index(s.last_sample()) == ui_count(s) - 1
    assert s.total_bus_rows() == int(s.row_clock.row_of_ui(ui_count(s) - 1)) + 1
    assert s.ui_index(s.sample_at_ui(ui_count(s) - 1)) == ui_count(s) - 1


@pytest.mark.parametrize("name", [n for n in ALL if n.startswith(("phy3", "dlv", "wire"))])
def test_decoder_sample_points_map_to_their_ui(name):
    s = session(name)
    rs, fu, _w, total = row_log(s)
    rows = np.unique(np.linspace(0, rs.size - 1, 300).astype(np.int64))
    bad_rows = [(int(r), s.ui_index(int(rs[r])), int(fu[r])) for r in rows
                if s.ui_index(int(rs[r])) != int(fu[r])]
    uis = _probe_uis(s, 2000)
    sp = sample_points(s, uis)
    bad_uis = [(int(u), int(p), s.ui_index(int(p))) for u, p in zip(uis, sp)
               if s.ui_index(int(p)) != int(u)]
    rng = random.Random(total)
    bad_bits = []
    for _ in range(64):
        u0 = rng.randrange(1, total - 200)
        u1 = u0 + rng.choice((1, 16, 199))
        for p in np.asarray(s.decoder.bit_samples_window(u0, u1)["sample"]).tolist():
            if not u0 <= s.ui_index(int(p)) <= u1:
                bad_bits.append((u0, u1, int(p), s.ui_index(int(p))))
    assert not (bad_rows or bad_uis or bad_bits), (bad_rows[:3], bad_uis[:3], bad_bits[:3])


@pytest.mark.parametrize("name", ALL)
def test_a_window_covers_exactly_the_uis_whose_bit_it_holds(name):
    """row_clock.uis_covering(lo, hi) is [u0, u1) over exactly the UIs whose bit the decoder
    reads at a sample in [lo, hi): a bit is read at its own UI's sample point, so no UI past
    either end is included."""
    s = session(name)
    sp = sample_points(s, np.arange(ui_count(s)))
    assert np.all(np.diff(sp) >= 0)
    bad = []
    for lo, hi in windows(s, rsps(s), random.Random(ui_count(s))):
        u0 = int(np.searchsorted(sp, window_bound(lo), side="left"))
        u1 = max(u0, int(np.searchsorted(sp, window_bound(hi), side="left")))
        if range(*s.row_clock.uis_covering(lo, hi)) != range(u0, u1):
            bad.append((lo, hi, s.row_clock.uis_covering(lo, hi), (u0, u1)))
    assert not bad, bad[:5]


@pytest.mark.parametrize("name", ALL)
def test_segment_of_sample_by_row(name):
    """Samples from 3 UIs before to 3 UIs after each region's first Row Sync Point belong to
    the region the row holds, and take its column count."""
    s = session(name)
    bad = []
    for i, g in enumerate(s.segments[1:], start=1):
        rsp = s.sample_at_bus_row(int(g["row_base"]))
        ui = max(1, (s.sample_at_bus_row(int(g["row_base"]) + 1) - rsp) // int(g["column_count"]))
        for d in range(-3, 4):
            x = rsp + d * ui
            want = i if x >= rsp else i - 1
            got = (s.segment_index_for_sample(x), s.column_count_at(x))
            if got != (want, int(s.segments[want]["column_count"])):
                bad.append((i, d, got, want))
    assert not bad, bad


@pytest.mark.parametrize("name", ALL)
def test_segment_of_is_the_segment_of_the_samples_row(name):
    """`segment_of` names the segment holding `row_of(sample)` at each segment's first sample
    and two samples either side, at the capture's ends and before sample 0."""
    s = session(name)
    clock = s.row_clock
    xs = {-1, 0, 1, s.last_sample(), s.last_sample() + 1}
    for g in clock.segments:
        xs |= {g.start_sample + d for d in range(-2, 3)}
    bad = [x for x in sorted(xs)
           if clock.segment_of(x) != clock.segment_at_row(int(clock.row_of(x)))]
    assert not bad, bad


def _segment_of_a_segment_holding_no_row(kind: str):
    """(clock, index of a segment holding no row) over a synthetic decode: a forwarded clock
    whose second segment shares the third's row_base, or a recovered clock whose last segment
    starts past the rows the decode holds."""
    from types import SimpleNamespace

    from swi3s_studio.row_clock import RowClock
    edges = np.arange(10, 10 * 41, 10, dtype=np.uint64)           # 40 UIs, 10 samples each
    capture = SimpleNamespace(edges=lambda _name: edges, window=lambda *_a: edges[:0])
    seg = [{"start_ui": u, "row_base": b, "cds_column": 0, "column_count": 4}
           for u, b in ((0, 0), (8, 2), (12, 2))]
    if kind == "forwarded":
        return RowClock.of(seg, 4, capture), 1
    log = SimpleNamespace(ui_count=40, first_ui=np.arange(0, 40, 4, dtype=np.uint64),
                          row_sync=np.arange(5, 405, 40, dtype=np.uint64),
                          ui_samples=np.full(10, 10.0))
    seg = seg[:1] + [dict(seg[1], row_base=10)]
    return RowClock.of(seg, 4, capture, log), 1


@pytest.mark.parametrize("kind", ["forwarded", "recovered"])
def test_a_segment_holding_no_row_holds_no_sample(kind):
    """A segment the row rule never selects (one holding no row) holds no sample, though its
    `start_sample` (the Row Sync Point of its row_base) lies inside the capture: `segment_of`
    is the segment of the sample's row at every sample, not the segment `start_sample` opens."""
    clock, empty = _segment_of_a_segment_holding_no_row(kind)
    assert clock.segments[empty].rows == 0
    xs = range(-2, 420)
    by_row = [clock.segment_at_row(int(clock.row_of(x))).index for x in xs]
    assert [clock.segment_of(x).index for x in xs] == by_row
    assert empty not in by_row and 0 < clock.segments[empty].start_sample < 410


@pytest.mark.parametrize("name", ["phy2-cold", "phy3-cold"])
def test_the_cursor_grid_makes_no_row_conversion(name, monkeypatch):
    """The as-of-cursor Bus Grid finds its segment without converting a sample to a row or UI,
    so a cursor move costs the grid build alone."""
    s = session(name)
    clock = s.row_clock
    assert len({g.columns for g in clock.segments}) > 1
    xs = [g.start_sample + d for g in clock.segments for d in (-1, 0)] + [s.last_sample()]
    want = [s.grid_cells_at(x) for x in xs]

    def refused(*_a, **_k):
        raise AssertionError("a cursor grid converted a sample")

    for name_ in ("row_of", "ui_of"):
        monkeypatch.setattr(type(clock), name_, refused)
    assert [s.grid_cells_at(x) for x in xs] == want


@pytest.mark.parametrize("name", [n for n in DEMOS if not n.startswith("phy3")])
def test_a_forwarded_clocks_ui_widths_are_its_segments_clock_intervals(name):
    """On a forwarded clock a segment's UI widths are ce[u] - ce[u-1] for each UI u from its
    first (UI 1 at the least) up to the next segment's first UI, or the UI count."""
    s = session(name)
    clock = s.row_clock
    ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
    for g in clock.segments:
        u = np.arange(max(1, g.first_ui), clock.end_ui(g))
        assert np.array_equal(clock.ui_widths(g), ce[u] - ce[u - 1]), g


@pytest.mark.parametrize("name", ALL)
def test_samples_before_the_first_row_sync_are_in_the_first_row(name):
    """A sample before the capture's first Row Sync Point is in the first row, and its Row
    Sync Point is that first one."""
    s = session(name)
    first = int(rsps(s)[0])
    row = s.bus_row_for_sample(first)
    assert row >= 0 and s.row_sync_sample(first) == first
    for x in sorted({0, first // 2, max(0, first - 1)}):
        assert (s.bus_row_for_sample(x), s.row_sync_sample(x)) == (row, first), x


@pytest.mark.parametrize("name", DEMOS + DLV)
def test_a_region_starts_at_its_first_row_sync(name):
    """Each later region's rate and timing region starts at its first row's Row Sync Point,
    where the decoder reads that region's first CDS bit cds + 1 UIs later on a forwarded clock
    (the CDS column 0 on these captures: one UI) and cds + 0.5 UIs later on DLV (column 2:
    2.5 UIs)."""
    s = session(name)
    rate_starts = [int(r[0]) for r in s.rate_regions()]
    timing_starts = [int(d["start_sample"]) for d in s.timing_regions()]
    for g, raw in list(zip(s.row_clock.segments, s.segments))[1:]:
        assert g.start_sample in rate_starts and g.start_sample in timing_starts
        assert g.start_sample == s.row_clock.row_sync(g.row_base)
        assert g.start_ui - g.first_ui == g.cds == (2 if s.is_dlv else 0)
        assert int(raw["start_sample"]) == int(sample_points(s, np.array([g.start_ui]))[0])
        if not s.is_dlv:
            ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
            assert (g.start_sample, int(raw["start_sample"])) == \
                (int(ce[g.first_ui - 1]), int(ce[g.first_ui]))


@pytest.mark.parametrize("name", [n for n in DEMOS if n.endswith("cold")])
def test_symbols_before_a_region_start_come_from_the_region_before(name):
    """The chunk of symbols before a later region's first Row Sync Point is decoded in the
    region before, on its rows."""
    s = session(name)
    for g in s.row_clock.segments[1:]:
        x = g.start_sample + 1
        before = s.symbols_before(x, max_symbols=32)
        assert before, g.index
        assert all(int(sym["start_sample"]) < g.start_sample for sym in before)
        assert all(int(sym["row"]) < g.row_base for sym in before)
        assert all(int(sym["row"]) == s.bus_row_for_sample(int(sym["start_sample"]))
                   for sym in before)


@pytest.mark.parametrize("edges", [0, 1])
def test_an_empty_row_log_answers_every_query(edges):
    """A forced DLV decode of a capture too short to log a row holding a UI: every clock query
    answers sample, UI and row 0, an empty window and no transition, as one value or an
    array."""
    c0 = Session.from_demo(96, phy=2, cold_start=True).capture
    cap = dataclasses.replace(c0, clock_edges=np.asarray(c0.clock_edges)[:edges],
                              data_edges=np.asarray(c0.data_edges)[:edges])
    s = Session(cap, source={"type": "test"}, dlv=True)
    clock = s.row_clock
    assert isinstance(clock, DlvClock) and len(clock.rows) == 0 and clock.total_uis == 0
    many = np.array([0, 5, 10 ** 9])
    for query in (clock.ui_of, clock.row_of, clock.first_sample_of_ui, clock.row_sync,
                  clock.ui_of_row, clock.row_of_ui):
        assert query(7) == 0 and np.array_equal(query(many), np.zeros(3)), query
    assert clock.uis_covering(0, 10 ** 9) == (0, 0)
    seg = clock.segments[0]
    assert all(a.size == 0 for a in clock.transitions(seg, 0, 4))
    assert clock.ui_widths(seg).size == 0
    assert s.missing_rsp_samples(0, 10 ** 9).size == 0 and s.port_bit_marks(0, 10 ** 9)["sample"].size == 0


@pytest.mark.parametrize("name", DEMOS)
def test_symbol_windows_follow_row_clock(name):
    """Each symbol around a sample, and in the chunk before it, is numbered with the bus row
    that holds its first sample, and the chunk before a sample ends before it."""
    s = session(name)
    marks = rsps(s)
    bad = []
    for k in np.linspace(marks.size // 4, marks.size - 5, 6).astype(int).tolist():
        x = int(marks[k]) + 1
        before = s.symbols_before(x, max_symbols=64)
        if any(int(sym["start_sample"]) >= x for sym in before):
            bad.append(("before", k))
        for sym in s.symbols_around(x, max_symbols=256) + before:
            if int(sym["row"]) != s.bus_row_for_sample(int(sym["start_sample"])):
                bad.append((k, int(sym["row"]), s.bus_row_for_sample(int(sym["start_sample"]))))
                break
    assert not bad, bad


@pytest.mark.parametrize("name", DEMOS + TIED)
def test_tx_row_is_raster_row(name):
    """The TX map's row of a sample is its bus row counted from the first row of the region
    the raster draws, within the raster's rows."""
    s = session(name)
    marks = rsps(s)
    bad = []
    for x in [int(marks[k]) + 1 for k in np.linspace(0, marks.size - 2, 40).astype(int)]:
        if x < s.audio_start_sample:
            continue
        g = s.segments[s.segment_index_for_sample(x)]
        want = min(s.bus_row_for_sample(x) - int(g["row_base"]), s.tx_total_rows(x) - 1)
        if s.tx_row_for_sample(x) != want:
            bad.append((x, s.tx_row_for_sample(x), want))
    assert not bad, bad[:5]


@pytest.mark.parametrize("name", DEMOS + TIED)
def test_commit_marks_are_the_row_syncs_of_their_effect(name):
    """Each commit mark is the last Row Sync Point at or before the sample the commit takes
    effect at."""
    s = session(name)
    marks = rsps(s)
    want = set()
    for eff in s.commit_point_samples():
        k = int(np.searchsorted(marks, eff, side="right")) - 1
        if k >= 0:
            want.add(int(marks[k]))
    assert sorted(want) == np.asarray(s.commit_column_samples(0, 2 ** 64)).tolist()


@pytest.mark.parametrize("start", ["cold", "join"])
def test_scaling_the_rate_keeps_the_ui_and_row_numbering(start):
    """The PHY3 demo resampled to every rate and clock error of the family numbers the same
    UIs and rows: each row's Row Sync Point is in the same UI and row at every rate."""
    names = [n for n in DLV if n.split("-")[1] == start]
    ref = None
    for name in names:
        s = session(name)
        syncs = rsps(s)
        got = (s.total_uis(), [(s.ui_index(int(x)), s.bus_row_for_sample(int(x)))
                               for x in syncs[::97]])
        ref = ref or got
        assert got == ref, name


def _decoder_bits(s: Session) -> np.ndarray:
    """Every bit sample the decoder reads, sorted."""
    return np.sort(np.asarray(s.decoder.bit_samples_window(0, ui_count(s) + 64)["sample"],
                              dtype=np.int64))


@pytest.mark.parametrize("name", DLV + WIRE + OVERRUN + ["phy3-cold"])
def test_the_decoder_reads_each_bit_at_the_oracles_sample_point(name):
    """On DLV the decoder reads each UI's port bits at `edge_windows.sample_points`: the
    oracle the window tests select by is the decoder's own."""
    s = session(name)
    total = ui_count(s)
    sp = sample_points(s, np.arange(total))
    full = _decoder_bits(s)
    assert full.size and np.isin(full, sp).all()
    rng = np.random.default_rng(total)
    for u in rng.choice(np.unique(np.searchsorted(sp, full)), 120, replace=False).tolist():
        got = np.asarray(s.decoder.bit_samples_window(u, u)["sample"], dtype=np.int64)
        assert got.size == 0 or np.all(got == sp[u]), (u, got.tolist(), int(sp[u]))


@pytest.mark.parametrize("name", OVERRUN)
def test_an_overrunning_dlv_row_keeps_every_bit_in_its_windows(name):
    """Where a DLV row's last UI is read on the next row's Row Sync Point, that sample is the
    next row's Column 0, the decoder still reads the earlier UI's bit there, and every window
    that holds a bit's sample point returns it. A row's last UI otherwise runs to the next
    row's Row Sync Point, and the decoder reads each UI's bit at its sample point."""
    s = session(name)
    rs, fu, w, total = row_log(s)
    sp = sample_points(s, np.arange(total))
    full = _decoder_bits(s)
    assert full.size and np.all(np.diff(sp) >= 0)
    rng = np.random.default_rng(total)
    last = fu[1:] - 1
    shared = np.flatnonzero(sp[last] == rs[1:])          # read on the next Row Sync Point
    if name.split("-")[2] in ("100", "125"):
        assert shared.size
    for n in shared[:200].tolist():
        x = int(rs[n + 1])
        assert (s.ui_index(x), s.bus_row_for_sample(x)) == (int(fu[n + 1]), n + 1)
    with_bit = shared[np.isin(rs[1:][shared], full)]
    if name.endswith("-14") and name.split("-")[2] in ("100", "125"):
        assert with_bit.size                 # a port bit is read on a Row Sync Point
    picks = np.concatenate([rs[1:][with_bit][:60], rng.choice(full, 100)])
    bad = []
    for v in np.unique(picks).tolist():
        for lo, hi in ((v, v + 1), (v, v + 200), (v - 200, v + 1)):
            got = np.sort(np.asarray(s.port_bit_marks(lo, hi)["sample"], dtype=np.int64))
            if not np.array_equal(got, full[(full >= lo) & (full < hi)]):
                bad.append((lo, hi))
    assert not bad, (len(bad), bad[:4])
    holds = np.flatnonzero(rs[:-1] + (fu[1:] - fu[:-1] - 1) * w[:-1] <= rs[1:] - 1)
    ends = np.asarray(s.row_clock.ui_of(rs[1:][holds] - 1), dtype=np.int64)
    assert np.array_equal(ends, last[holds])


@pytest.mark.parametrize("name", ["phy3-cold", "phy3-cut", "dlv-join-245.76-+100"] + WIRE)
def test_dlv_row_syncs_have_one_source(name):
    """The recovered clock rises on each row's Row Sync Point from the row log, every drawn
    edge in its own bus row; a Row Sync Point is missing exactly when no DP-wire 0→1 edge
    lies within half its row's UI (at least one sample); each section's UI statistics span
    its rows' recovered UIs."""
    s = session(name)
    rs, _fu, w, _n = row_log(s)
    drawn = np.asarray(s.recovered_clock()[0], dtype=np.int64)
    assert np.array_equal(drawn, rs)
    assert np.array_equal(s._recovered_row_syncs(), rs)
    own = np.asarray(s.bus_rows_for_samples(drawn), dtype=np.int64)
    assert np.flatnonzero(own != np.arange(rs.size)).tolist() == []
    ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
    rising = ce[int(bool(s.capture.initial_clock))::2]
    near = np.minimum(*(np.abs(rising[np.clip(np.searchsorted(rising, rs) + d, 0,
                                                     rising.size - 1)] - rs) for d in (-1, 0)))
    want = rs[near > np.maximum(np.ceil(w) / 2, 1)]
    assert np.asarray(s.missing_rsp_samples(0, 2 ** 63, 10 ** 9)).tolist() == want.tolist()
    if name == "wire-dropped":
        for x in dropped_syncs().tolist():
            assert x in want and rs[s.bus_row_for_sample(x)] == x
    to_ns = 1e9 / s.sample_rate_hz
    for st in s.section_ui_stats():
        g = s.row_clock.segments[st["section"]]
        band = w[g.row_base:g.row_base + g.rows] * to_ns
        assert band.min() <= st["ui_min_ns"] <= st["ui_ns"] <= st["ui_max_ns"] <= band.max()


@pytest.mark.parametrize("phy", [2, 3])
def test_a_new_decode_drops_the_row_clock(phy):
    """A re-decode drops the previous decode's row clock with its other caches: with the
    collector off, the old decoder is freed once the re-decode returns, and the clock read
    next is the new decode's."""
    gc.collect()
    gc.disable()
    try:
        s = Session.from_demo(96, phy=phy, cold_start=True)
        s.ui_index(1000)
        s.section_ui_stats()
        s.missing_rsp_samples(0, 10 ** 9)
        old_clock, old_decoder = s.row_clock, weakref.ref(s.decoder)
        s.force_column_count_in(1, 8)
        assert old_decoder() is None
        assert s.row_clock is not old_clock
    finally:
        gc.enable()


def test_a_row_sync_is_missing_past_half_its_rows_ui_and_at_least_one_sample():
    """A Row Sync Point is present when a rising wire edge lies within half its row's UI
    (Column 1's opening less the Row Sync Point, halved), the bound included, and at least one
    sample: on rows whose UI is 10 samples an edge 5 samples off is present and one 6 off is
    missing; on rows whose UI is 1 sample an edge 1 sample off is present and one 2 off is
    missing."""
    from types import SimpleNamespace

    from swi3s_studio.dlv_clock import DlvClockAnalysis
    rs = np.array([100, 200, 300, 400, 500], dtype=np.int64)
    col1 = rs + np.array([10, 10, 10, 1, 1])
    rising = rs + np.array([5, 6, -5, 1, 2])
    edges = np.sort(np.concatenate([rising, rising + 40])).astype(np.uint64)
    capture = SimpleNamespace(edges=lambda _name: edges, initial_clock=False)
    clock = SimpleNamespace(rows=range(5), row_sync=lambda r: rs[r],
                            ui_of_row=lambda r, c: np.asarray(r) * 16 + c,
                            first_sample_of_ui=lambda u: col1[(np.asarray(u) - 1) // 16])
    source = SimpleNamespace(recovered_ui_samples=lambda: 10.0)
    analysis = DlvClockAnalysis(capture, SimpleNamespace(dlv=True), source)
    rsp, missing, ui = analysis.rsp_analysis(clock)
    assert rsp.tolist() == rs.tolist() and ui == 10.0
    assert missing.tolist() == [200, 500]


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_deleted_session_is_freed_with_the_collector_off(phy):
    """A Session whose clocks and Row Sync Points have been read holds no reference cycle:
    deleting its last reference frees it, with its DLV clock analysis, without a garbage
    collection."""
    gc.collect()
    gc.disable()
    try:
        s = Session.from_demo(96, phy=phy, cold_start=True)
        s.ui_index(1000)
        s.missing_rsp_samples(0, 10 ** 9)
        s.section_ui_stats()
        held, analysis = weakref.ref(s), weakref.ref(s._dlv_clock)
        del s
        assert held() is None and analysis() is None
    finally:
        gc.enable()


_DLV_CLOCK_QUERIES = {
    "recovered_clock": lambda s: s.recovered_clock(),
    "missing_rsp_samples": lambda s: s.missing_rsp_samples(0, 10 ** 9),
    "pll_missing_rsp_count": lambda s: s.pll_missing_rsp_count,
    "pll_unlocked": lambda s: s.pll_unlocked,
    "recovered_row_syncs": lambda s: s._recovered_row_syncs(),
}


def _same_answer(a, b) -> bool:
    if isinstance(a, tuple):
        return len(a) == len(b) and all(_same_answer(x, y) for x, y in zip(a, b))
    if isinstance(a, np.ndarray):
        return np.array_equal(a, b)
    return a == b


@pytest.mark.parametrize("query", sorted(_DLV_CLOCK_QUERIES))
@pytest.mark.parametrize("cold", [True, False], ids=["cold", "join"])
def test_an_adopted_dlv_fork_answers_after_the_fork_is_freed(cold, query):
    """A DLV re-decode made on a fork and adopted answers each recovered-clock query once
    the fork is gone, with what the same re-decode made in place answers."""
    fresh = Session.from_demo(96, phy=3, cold_start=cold)
    fresh.force_column_count_in(1, 8)
    s = Session.from_demo(96, phy=3, cold_start=cold)
    fork = s.fork()
    fork.force_column_count_in(1, 8)
    s.adopt(fork)
    held = weakref.ref(fork)
    del fork
    gc.collect()
    assert held() is None
    ask = _DLV_CLOCK_QUERIES[query]
    assert _same_answer(ask(s), ask(fresh))


def test_the_dlv_clock_analysis_keeps_no_decoder_alive():
    """A DLV clock analysis reads the decode through the row clock it is given alone: kept
    past its session with that clock, neither keeps the session's decoder alive."""
    gc.collect()
    gc.disable()
    try:
        s = Session.from_demo(96, phy=3, cold_start=True)
        s.missing_rsp_samples(0, 10 ** 9)
        analysis, clock, decoder = s._dlv_clock, s.row_clock, weakref.ref(s.decoder)
        del s
        assert decoder() is None and analysis.missing_rsp_count(clock) >= 0
    finally:
        gc.enable()


@pytest.mark.parametrize("name", ["phy2-cold", "phy3-cold"])
def test_sample_at_ui_is_one_lookup(name):
    """sample_at_ui allocates nothing that grows with the capture."""
    s = session(name)
    total = ui_count(s)
    s.sample_at_ui(total // 2)
    tracemalloc.start()
    for u in range(total // 3, total, total // 7):
        s.sample_at_ui(u)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 64 * 1024, peak


# ---- structural ----

_GEOMETRY_KEYS = {"start_ui", "row_base", "start_sample", "column_count"}
# The functions that must convert only through the clock (`self.is_dlv` refused in them).
_CONVERTERS = {
    "ui_index", "sample_at_ui", "total_uis", "bus_row_for_sample", "bus_rows_for_samples",
    "sample_at_bus_row", "row_sync_sample", "cds_column_samples", "port_bit_marks",
    "_commit_rsp_samples_all", "tx_row_for_sample", "segment_index_for_sample",
    "column_count_at", "symbols", "symbols_around", "symbols_before", "_tx_region",
    "tx_total_rows", "tx_persist_key", "tx_raster", "tx_persist_columns", "timing_regions",
    "rate_regions", "_effective_commit_sample", "register_files_at"}


def _segment_reads(tree: ast.AST) -> list:
    """(function, line) of each subscript or .get of a geometry key on a value taken from
    `segments` (iterated, indexed or bound from it), and of each searchsorted over an edge
    array, and each `self.is_dlv` in a converter."""
    found = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        seg_names = set()
        for node in ast.walk(fn):
            if isinstance(node, (ast.For, ast.comprehension)) and "segments" in ast.dump(node.iter):
                seg_names |= {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
            if isinstance(node, ast.Assign) and "segments" in ast.dump(node.value):
                seg_names |= {n.id for t in node.targets for n in ast.walk(t)
                              if isinstance(n, ast.Name)}
        for node in ast.walk(fn):
            key = base = None
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                key, base = node.slice.value, node.value
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "get" and node.args
                  and isinstance(node.args[0], ast.Constant)):
                key, base = node.args[0].value, node.func.value
            if key in _GEOMETRY_KEYS and base is not None and (
                    "segments" in ast.dump(base)
                    or (isinstance(base, ast.Name) and base.id in seg_names)):
                found.append((fn.name, node.lineno, f"segment[{key!r}]"))
            if (isinstance(node, ast.Call) and isinstance(node.func, (ast.Attribute, ast.Name))
                    and getattr(node.func, "attr", getattr(node.func, "id", "")).lstrip("_")
                    in ("searchsorted",) and node.args
                    and any(isinstance(n, ast.Constant) and n.value in ("clock", "data")
                            or isinstance(n, ast.Name) and n.id in ("ce", "de", "edges")
                            for n in ast.walk(node.args[0]))):
                found.append((fn.name, node.lineno, "edge searchsorted"))
            if (fn.name in _CONVERTERS and isinstance(node, ast.Attribute)
                    and node.attr == "is_dlv" and isinstance(node.value, ast.Name)
                    and node.value.id == "self"):
                found.append((fn.name, node.lineno, "self.is_dlv"))
    return found


# Functions that read what the scan matches without converting, each with its reason.
_NOT_CONVERSIONS = {
    "_restart_sample": "the first clock edge after a restart's PhyStart, a decode input",
    "region_numbers": "numbers regions by their column count",
    "region_label": "names a region by its column count",
}


def test_session_holds_no_clock_arithmetic():
    """session.py reads no segment geometry from `segments`, searches no edge array, and its
    converters do not branch on the PHY: row_clock.py does all three."""
    src = (_ROOT / "swi3s_studio" / "session.py").read_text(encoding="utf-8")
    found = _segment_reads(ast.parse(src))
    assert {f for f, _line, _what in found} == set(_NOT_CONVERSIONS), found


def test_the_structural_scan_sees_each_idiom():
    """The scan finds each idiom it refuses, in each form."""
    src = '''
def a(self):
    for g in self.segments:
        g["start_ui"]
def b(self):
    seg = self.segments[0]
    return seg.get("row_base")
def c(self):
    return self.segments[1]["start_sample"]
def d(self, ce):
    return np.searchsorted(ce, 3)
def e(self):
    return _searchsorted(self.capture.edges("clock"), 3)
def ui_index(self):
    return self.is_dlv
def f(self, cmd):
    return cmd["start_sample"], self.is_dlv
'''
    got = sorted((f, what) for f, _line, what in _segment_reads(ast.parse(src)))
    assert got == [("a", "segment['start_ui']"), ("b", "segment['row_base']"),
                   ("c", "segment['start_sample']"), ("d", "edge searchsorted"),
                   ("e", "edge searchsorted"), ("ui_index", "self.is_dlv")]


def test_a_new_decode_builds_a_new_dlv_analysis():
    """An in-place column re-decode answers the recovered-clock queries as a fresh Session
    re-decoded the same way does, though the first decode's answers were read before it."""
    s = session.__wrapped__("wire-jitter")
    before = (s.pll_missing_rsp_count, s.pll_unlocked)
    k = len(s.segments) - 1
    s.force_column_count_in(k, 8)
    fresh = session.__wrapped__("wire-jitter")
    fresh.force_column_count_in(k, 8)
    after = (s.pll_missing_rsp_count, s.pll_unlocked)
    assert after == (fresh.pll_missing_rsp_count, fresh.pll_unlocked)
    assert after != before
