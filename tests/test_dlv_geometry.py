"""Recovered-clock geometry (PHY3): the geometry the decode frames with is the geometry the
source recovered with.

Contract (DlvSampleSource, Decoder.run in DLV mode):
- nominal_ui_samples must be finite and positive: 0, a negative value, NaN or infinity
  raises ValueError.
- The source stores the row period (nominal UI x initial count). A forced or pinned count
  reaches the source before its first row, its row period held; with none the decode
  frames at the source's seed. So a decode seeded at S and forced to N equals a decode
  seeded at N with the same row period, and an unforced one equals the seed's own.
- The row phase is chosen by evidence: among the rising edges of the first locked row
  period, the one whose CDS reads the most CRC-valid commands. A capture cut anywhere in
  three row periods (every half UI) of a row-periodic data wire recovers the uncut decode's
  Row Sync Points and commands over the span both hold.
- A gap the clock relocks across restarts the locking search after it: a prefix of
  row-aperiodic pulses followed by a stretch with no edges does not shift the rows.
- With no CRC-valid command to score by, the lock's own phase is kept and a `dlv-lock`
  guess records it.

Out of scope: the CDS-column scan (none exists); detect_columns' gates; ppm and rate
variants beyond the demo's (the half-UI sweep runs at the demo's rate). Oracle: the uncut
decode of the PHY3 demo. Every input is synthetic."""
import math

import numpy as np
import pytest
import swi3score

from swi3s_studio.ingest import transitions
from swi3s_studio.ingest.capture import Capture

_ROW_HZ = 3_072_000.0


_UI = 10.0                          # samples per 16-column UI of the built wires
_RATE = 100_000_000


@pytest.fixture(scope="module")
def demo():
    cap = transitions.demo_capture(400, phy=3)
    return cap, _decode(cap, 4, None)


def _periodic_capture():
    """The PHY3 demo's levels with a rising edge at column 7 of every 16-column row (column
    6 low, column 7 high): a data edge as periodic as the Row Sync."""
    d = swi3score.make_demo_levels_phy3(400)
    levels, cols = list(d["levels"]), list(d["row_columns"])
    at = 0
    for n in cols:
        if n == 16:
            levels[at + 6], levels[at + 7] = False, True
        at += n
    return transitions.build_dlv_capture_from_levels(levels, cols, _UI, _RATE)


@pytest.fixture(scope="module", params=["plain", "periodic"])
def wire(request):
    if request.param == "plain":
        d = swi3score.make_demo_levels_phy3(400)
        cap = transitions.build_dlv_capture_from_levels(d["levels"], d["row_columns"], _UI, _RATE)
    else:
        cap = _periodic_capture()
    return cap, _decode(cap, 4, None)


def _row(cap):
    return cap.sample_rate_hz / _ROW_HZ if cap.sample_rate_hz != _RATE else 16 * _UI


def _source(cap, seed, start=0):
    edges = np.asarray(cap.clock_edges, dtype=np.uint64)
    return swi3score.DlvSampleSource(edges, bool(cap.initial_clock), int(cap.sample_rate_hz),
                                     seed, _row(cap) / seed)


def _decode(cap, seed, forced, cds=2):
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.dlv = True
    s.cds_horizontal_start = cds
    s.forced_column_count = forced or 0
    d = swi3score.Decoder(_source(cap, seed), s)
    d.run()
    return d


def _valid(d, offset=0):
    return [(int(c["start_sample"]) + offset, c["command"])
            for c in d.commands() if c["crc_valid"]]


@pytest.mark.parametrize("ui", [0.0, -1.0, math.nan, math.inf])
def test_nominal_ui_must_be_positive(ui):
    with pytest.raises(ValueError, match="nominal_ui_samples"):
        swi3score.DlvSampleSource(np.arange(0, 1000, 10, dtype=np.uint64), False,
                                  100_000_000, 4, ui)


@pytest.mark.parametrize("forced", [None, 4, 16])
@pytest.mark.parametrize("seed", [2, 4, 8, 16])
def test_dlv_seed_and_forced_count(demo, seed, forced):
    cap, _whole = demo
    mine = _decode(cap, seed, forced)
    want = _decode(cap, forced or seed, forced or seed)
    assert _valid(mine) == _valid(want)
    assert mine.segments()[0]["column_count"] == (forced or seed)


def _cut(cap, start, rows):
    end = start + int(rows * _row(cap))
    return cap.subcapture(start, end)


def test_join_locks_to_row_sync(wire):
    """Cuts every half UI through three row periods of the 16-column region, on the demo's
    wire and on one with a data edge at the same phase in every row."""
    cap, whole = wire
    seg = whole.segments()[-1]
    assert seg["column_count"] == 16
    row = _row(cap)
    ui = row / 16
    base = int(seg["start_sample"]) + int(20 * row)
    span_rows = 9000
    syncs = np.asarray(whole.row_sync_samples(), dtype=np.int64)
    failures = []
    for k in range(96):
        start = base + int(round(k * ui / 2))
        part = _cut(cap, start, span_rows)
        d = _decode(part, 16, 16)
        lo, hi = start + 2 * row, start + (span_rows - 1500) * row
        theirs = {c for c in _valid(whole) if lo <= c[0] <= hi}
        mine = set(_valid(d, start))
        mine_syncs = np.asarray(d.row_sync_samples(), dtype=np.int64) + start
        inside = syncs[(syncs >= lo) & (syncs <= hi)]
        near = np.abs(mine_syncs[np.clip(np.searchsorted(mine_syncs, inside), 0,
                                         mine_syncs.size - 1)] - inside) if mine_syncs.size else inside
        if not theirs <= mine or (near > ui).any():
            failures.append(k)
    assert failures == []


def test_first_locking_stretch_after_a_prefix(demo):
    """A burst of row-aperiodic pulses, then more than kMaxCoastRows rows with no edge,
    ahead of a cut: the rows and commands equal the cut's alone."""
    cap, whole = demo
    seg = whole.segments()[-1]
    row = _row(cap)
    start = int(seg["start_sample"]) + int(40 * row)
    part = _cut(cap, start, 9000)
    gap = int(100 * row)
    pulses = np.array([5, 9, 40, 47, 300, 333], dtype=np.uint64)
    level = bool(part.initial_clock)
    if level:                                  # pulses start from a low line
        pulses = np.concatenate([[1], pulses]).astype(np.uint64)
    shifted = np.asarray(part.clock_edges, dtype=np.uint64) + np.uint64(gap)
    edges = np.concatenate([pulses, shifted]).astype(np.uint64)
    if (len(pulses) % 2 == 1) != level:        # the line returns to the cut's level
        edges = np.concatenate([pulses, [pulses[-1] + 1], shifted]).astype(np.uint64)
    prefixed = Capture(edges, np.zeros(0, np.uint64), False, False, part.sample_rate_hz, source="test")
    alone, ahead = _decode(part, 16, 16), _decode(prefixed, 16, 16)
    assert _valid(ahead, -gap) == _valid(alone)


def _idle_cds_levels(rows, seed=3):
    """16-column DLV rows: Sync1, random data, an idle CDS (column 2) at 1, Sync0."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(rows):
        r = [True] + [bool(x) for x in rng.integers(0, 2, 14)] + [False]
        r[2] = True
        out.extend(r)
    return out


def test_join_with_no_command_reports_the_guess():
    levels = _idle_cds_levels(10_000)
    cap = transitions.build_dlv_capture_from_levels(levels, [16] * 10_000, 10.0, 100_000_000)
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.dlv = True
    s.cds_horizontal_start = 2
    s.forced_column_count = 16
    src = swi3score.DlvSampleSource(np.asarray(cap.clock_edges, np.uint64),
                                    bool(cap.initial_clock), 100_000_000, 16, 10.0)
    d = swi3score.Decoder(src, s)
    d.run()
    assert [(g["site"], g["basis"]) for g in d.guesses() if g["site"] == "dlv-lock"] == [
        ("dlv-lock", "no CRC-valid command in 8192 rows")]


@pytest.mark.parametrize("which", [0, 1, 2])
def test_cut_on_a_row_sync_keeps_that_row(wire, which):
    """A cut exactly on a Row Sync edge: the edge is the cut's initial level, and the row it
    opened is the cut's first."""
    cap, whole = wire
    seg = whole.segments()[-1]
    syncs = np.asarray(whole.row_sync_samples(), dtype=np.int64)
    edges = np.asarray(cap.clock_edges, dtype=np.int64)
    after = syncs[syncs > int(seg["start_sample"]) + 30 * _row(cap)]
    # The rising edge that opens that row.
    edge = int(edges[np.searchsorted(edges, after[which]) - 1])
    part = _cut(cap, edge, 9000)
    d = _decode(part, 16, 16)
    first = int(np.asarray(d.row_sync_samples(), dtype=np.int64)[0]) + edge
    assert abs(first - after[which]) <= _UI, (first, after[which])
