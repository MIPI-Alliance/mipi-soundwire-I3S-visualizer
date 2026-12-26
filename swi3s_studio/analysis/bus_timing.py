"""Measured bus setup/hold ("eye") margins from the capture's raw edges.

SWI3S PHY2 is a forwarded-clock DDR link: the data line is sampled once per UI (one
clock edge per UI, alternating rising/falling); the decoder samples just before each
clock edge (the settled end of the UI).

Straight off `Capture.clock_edges`/`data_edges` (no decode), for EVERY data transition
in [start_sample, end_sample) it reports: setup (transition -> the sample edge that
samples the new value), hold (the previous sample edge -> transition), the polarity of
each of those two edges, the transition direction, the capture sample and the frame
column — enough for the Timing pane to bin/colour the four (clock-edge polarity × data
direction) categories, filter by column/driver, and find the tightest margins. Plus the
UI period and clock high/low split (duty).

Every transition in the range is measured; only the duty is estimated from a window.
The range is one audio-mode region (Session.timing_regions), a span of constant clock
rate; each region is measured on its own.

RULE: work and memory follow the region's edges, not the capture's (`Capture.window`): a
region is measured exactly as if it were cut out, so the edge-count gate counts the region's
edges.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from ..nputil import searchsorted as _ss


@dataclass
class BusTiming:
    sample_rate_hz: int
    ui_ns: float
    clock_high_ns: float     # median gap after a rising edge (high phase)
    clock_low_ns: float      # median gap after a falling edge (low phase)
    # Per-transition arrays (parallel, one entry per measured data transition): the
    # source of truth the Timing pane bins, colours (4-way clock-pol × data-dir), filters
    # by column and searches for the tightest margins.
    tr_setup_ns: np.ndarray          # setup of each transition (-> its sampling edge)
    tr_hold_ns: np.ndarray           # hold of each transition (-> the previous edge)
    tr_data_rising: np.ndarray       # bool: this transition drove the data line HIGH
    tr_setup_clk_rising: np.ndarray  # bool: the sampling edge (setup) is a rising clock edge
    tr_hold_clk_rising: np.ndarray   # bool: the previous edge (hold) is a rising clock edge
    tr_sample: np.ndarray            # capture sample number of each transition
    tr_column: np.ndarray            # frame column of each transition (-1 if geometry unknown)
    n_clock_edges: int          # clock edges in the region (PHY3: mid-UI sample points)
    n_data_edges: int           # data transitions measured


def measure_bus_timing(capture, *, segments=None, start_sample: int = 0,
                       end_sample: Optional[int] = None, max_edges: int = 3_000_000,
                       recovered_clock=None) -> Optional[BusTiming]:
    """Measure setup/hold for `capture` over the audio-mode region [start_sample,
    end_sample). Returns None when the region holds fewer than 100 clock edges or fewer than
    16 data edges (PHY3: 16 DP edges), as the region cut out does.

    Every data transition in the range is measured. The §5.1.2 link-control / cold-start
    region (long idle gaps, not sampled UIs) is excluded: it precedes the audio start.
    Only the clock duty / UI period is estimated, from a window of up to `max_edges`
    clock gaps (PHY3: row periods) within the region.

    `segments` (a list of {start_ui, column_count}, from the decode) lets each
    transition be tagged with its frame column (`tr_column`) so the caller can filter
    by column / data port / driver; omit it and `tr_column` is all -1 (unknown).

    `recovered_clock` = (row_sync_samples, ui_samples) switches to the PHY3 (DLV) model:
    there is no forwarded clock, so setup/hold are measured against the RECOVERED mid-UI
    SAMPLE POINT (where DLV latches the bit), not a clock edge. Pass it for a DLV capture:
    its DP and DN toggle at the same samples, so the forwarded-clock path does not apply."""
    if recovered_clock is not None:
        return _measure_dlv_timing(capture, segments, start_sample, end_sample,
                                   recovered_clock, max_edges)
    all_clk, all_dat = capture.edges("clock"), capture.edges("data")
    rate = int(capture.sample_rate_hz) or 1
    to_ns = 1e9 / rate
    n = int(all_clk.size)
    initial_clock = bool(capture.initial_clock)
    initial_data = bool(capture.initial_data)

    # Clock-edge bounds of the region: [c0, c1) in edge-index space. c1 is the boundary
    # edge (the next region's first edge) — a transition sampled there sits in the
    # handover UI that spans the clock-rate change, so it's excluded from BOTH regions.
    # An edge exactly at a start past 0 is the level the region starts at, not one of its
    # edges, as `Capture.subcapture` folds it.
    c0 = int(_ss(all_clk, int(start_sample), side="right")) if start_sample > 0 else 0
    c1 = int(_ss(all_clk, int(end_sample), side="left")) if end_sample is not None else n
    in_region = (int(_ss(all_dat, (1 << 62) if end_sample is None else int(end_sample),
                         side="left"))
                 - int(_ss(all_dat, int(start_sample),
                           side="right" if start_sample > 0 else "left")))
    if c1 - c0 < 100 or in_region < 16:
        return None
    # The region's clock edges and one more on each side (`i0` is the first one's index), and
    # the data edges a measured transition can be: from edge c0 to edge c1 - 1 (`j0` first).
    i0 = max(0, c0 - 1)
    clk = all_clk[i0:min(n, c1 + 1)]
    j0 = int(_ss(all_dat, int(all_clk[c0]), side="left"))
    dat = all_dat[j0:int(_ss(all_dat, int(all_clk[c1 - 1]), side="left"))]

    # Clock duty + UI period from a window of up to `max_edges` of THIS region's gaps.
    # Edge k (0-based) leaves state = initial_clock ^ ((k+1) & 1); `rising` is that state.
    w0 = c0
    # The duty window stays strictly inside [c0, c1), never past the handover edge at c1.
    # A region with < 2 edges has no measurable gap; ui/high/low then fall back to 0
    # (unknown).
    clkw = clk[w0 - i0:min(c1, w0 + max_edges) - i0]
    rising_w = (initial_clock ^ (((np.arange(w0, w0 + clkw.size) + 1) & 1) == 1))
    gapw = np.diff(clkw) * to_ns
    after_rising = rising_w[:-1]
    ui_ns = float(np.median(gapw)) if gapw.size else 0.0
    clk_high = float(np.median(gapw[after_rising])) if after_rising.any() else ui_ns
    clk_low = float(np.median(gapw[~after_rising])) if (~after_rising).any() else ui_ns

    # Setup/hold, measured per data transition over the region: each transition sits
    # between two sample edges and contributes exactly one setup and one hold.
    #
    # A transition d falls in the UI [clk[e-1], clk[e]) whose END sample edge is e (the
    # edge that samples the new value). A transition on a clock edge's own sample is not
    # seen by that edge (the decoder reads the data line one sample before the edge), so it
    # belongs to the next edge: hold 0, setup one UI. Its SETUP is that edge's margin (clk[e] - d, how
    # long the value was stable before it was sampled). Its HOLD is the PREVIOUS edge's
    # margin (d - clk[e-1], how long the old value was held after it was last sampled).
    # Both bounding edges must lie strictly inside the region (c0 < end_i < c1), which
    # excludes the handover UI at the boundary.
    end_i = i0 + np.searchsorted(clk, dat, side="right")  # first sample edge > d (UI end)
    ok = (end_i >= c0 + 1) & (end_i <= min(c1, n) - 1)
    # A transition is measured only inside a real UI: its bounding clock gap is at most 1.5
    # times that clock phase's median, plus one sample. A longer gap is a clock pause, not a
    # UI, and its margins have no meaning.
    if clk_high > 0.0 and clk_low > 0.0:
        ei = np.clip(end_i, c0 + 1, c1 - 1)
        starts_high = initial_clock ^ (((ei - 1) & 1) == 0)    # edge ei-1 rose: clock high
        phase = np.where(starts_high, clk_high, clk_low) / to_ns
        ok &= (clk[ei - i0] - clk[ei - 1 - i0]) <= 1.5 * phase + 1
    d, end_i = dat[ok], end_i[ok]
    start_i = end_i - 1
    setup = (clk[end_i - i0] - d) * to_ns                # data edge -> its sampling edge
    hold = (d - clk[start_i - i0]) * to_ns               # previous sample edge -> data edge
    # Polarity from the absolute edge-index parity (no need to materialise a full array).
    setup_pol = (initial_clock ^ (((end_i + 1) & 1) == 1))      # sampling edge
    hold_pol = (initial_clock ^ ((start_i & 1) == 0))           # previous edge (== end_i-1)
    # Data-transition direction: the data line's level *after* the edge (its index in
    # `dat` sets the toggle parity, same convention as the clock's `rising`).
    d_abs = j0 + np.flatnonzero(ok)
    data_rising = (initial_data ^ (((d_abs + 1) & 1) == 1))
    # Frame column of each transition: its UI (end_i) minus the containing segment's
    # start_ui, modulo that segment's column count. -1 when geometry is unknown.
    tr_column = np.full(d.size, -1, dtype=np.int64)
    if segments:
        starts = np.array([int(s["start_ui"]) for s in segments], dtype=np.int64)
        colcs = np.array([max(1, int(s["column_count"])) for s in segments], dtype=np.int64)
        seg_i = np.clip(np.searchsorted(starts, end_i, side="right") - 1, 0, starts.size - 1)
        tr_column = (end_i - starts[seg_i]) % colcs[seg_i]

    return BusTiming(
        sample_rate_hz=rate, ui_ns=ui_ns, clock_high_ns=clk_high, clock_low_ns=clk_low,
        tr_setup_ns=setup, tr_hold_ns=hold, tr_data_rising=data_rising,
        tr_setup_clk_rising=setup_pol, tr_hold_clk_rising=hold_pol,
        tr_sample=d, tr_column=tr_column,
        n_clock_edges=max(0, min(c1, n) - c0), n_data_edges=int(d.size),
    )


def _measure_dlv_timing(capture, segments, start_sample, end_sample, recovered_clock, max_edges):
    """PHY3 (DLV) setup/hold: the bit is latched MID-UI by the recovered clock, and the
    signal (the DP wire's own transitions) settles at the UI boundaries. So for each DP
    transition we report setup = distance to the NEXT mid-UI sample point (how long the new
    value was stable before it was latched) and hold = distance from the PREVIOUS sample
    point (how long the old value was held after it was last latched). A clean, centered
    DLV eye is therefore ~half a UI setup and hold; jitter/skew on a real capture widens
    or narrows them. The mid-UI sample grid is built from the recovered row-opening (RSP)
    edges + each row's column count (the row rate is constant; UI = row_period / columns),
    so it tracks the 4x bit-clock change across a Safe-Lock -> operational commit."""
    syncs, ui = recovered_clock
    syncs = np.asarray(syncs)                                # read in place, not copied
    rate = int(capture.sample_rate_hz) or 1
    to_ns = 1e9 / rate
    lo = int(start_sample)
    hi = int(end_sample) if end_sample is not None else int(syncs[-1])
    all_dp = capture.edges("clock")                          # DLV: the DP wire's transitions
    j0 = int(_ss(all_dp, lo, side="left"))
    dp = capture.window("clock", lo, hi)                     # the region's DP transitions
    if syncs.size < 2 or dp.size < 16 or not (ui and ui > 0):
        return None
    # Whole rows strictly inside [lo, hi]. Partial boundary rows are excluded: a row that
    # straddles a commit would be subdivided at the adjacent region's column count.
    i0 = int(_ss(syncs, lo, side="left"))                      # first row starting at/after lo
    i1 = int(_ss(syncs, hi, side="right")) - 1                 # last row starting at/before hi
    if i1 - i0 < 1:
        return None
    starts = syncs[i0:i1].astype(np.float64)
    ends = syncs[i0 + 1:i1 + 1].astype(np.float64)
    # Column count per row (from its segment) → mid-UI sample points for that row.
    if segments:
        seg_starts = np.array([int(s["start_sample"]) for s in segments], dtype=np.int64)
        seg_cols = np.array([max(1, int(s["column_count"])) for s in segments], dtype=np.int64)
        seg = np.clip(np.searchsorted(seg_starts, starts.astype(np.int64), side="right") - 1,
                      0, seg_cols.size - 1)
        cols_per_row = seg_cols[seg]
    else:
        cols_per_row = np.full(starts.shape,
                               max(1, int(round((ends[0] - starts[0]) / ui))) if ends.size else 1,
                               dtype=np.int64)
    # One mid-UI latch point per column of every row, built without a per-row loop:
    # `row_of` names each point's row and `spc` its column within that row.
    n_rows = cols_per_row.size
    row_of = np.repeat(np.arange(n_rows), cols_per_row)
    first_of_row = np.cumsum(cols_per_row) - cols_per_row
    spc = (np.arange(row_of.size) - first_of_row[row_of]).astype(np.int32)
    row_ui = (ends - starts) / cols_per_row                  # each row's UI (row_period / cols)
    sp = starts[row_of] + (spc + 0.5) * row_ui[row_of]
    if sp.size < 2:
        return None
    # Each DP transition d in [lo, hi] sits between two mid-UI sample points; both must
    # exist (strictly inside the grid) so setup AND hold are defined.
    d = dp.astype(np.float64)
    j = np.searchsorted(sp, d, side="left")                  # first sample point >= d
    ok = (j >= 1) & (j <= sp.size - 1)
    d, j, d_abs = d[ok], j[ok], j0 + np.flatnonzero(ok)
    setup = (sp[j] - d) * to_ns                              # value stable before it was latched
    hold = (d - sp[j - 1]) * to_ns                           # value held after the previous latch
    # UI period of THIS region (row period / its columns), from the region's own rows, not
    # the global operational UI; estimated from the first `max_edges` rows of the region.
    ui_samps = float(np.median(row_ui[:max_edges])) if row_ui.size else float(ui)
    ui_ns = ui_samps * to_ns
    # Frame column = the column of the mid-UI sample point that latches the new value. It
    # must be a real column index (not -1): the Timing pane's column filter drops -1.
    tr_column = spc[j].astype(np.int64)
    # DLV samples on the recovered clock's mid-UI (falling) edge only — there is no dual-
    # edge forwarded clock, so the clock-polarity split is not meaningful; report both
    # sample instants as the (single) latch edge (False) and full duty as the UI.
    n = d.size
    # Data direction = the DP wire's level AFTER the transition (dp IS the DP wire /
    # clock_edges). Level after the k-th edge = initial ^ ((k+1) odd) — the same parity the
    # FBCSE path uses; a bare (k odd) is inverted (swaps the eye's rising/falling colours).
    data_rising = (bool(capture.initial_clock) ^ (((d_abs + 1) & 1) == 1))   # DP level after the transition
    return BusTiming(
        sample_rate_hz=rate, ui_ns=ui_ns, clock_high_ns=ui_ns * 0.5, clock_low_ns=ui_ns * 0.5,
        tr_setup_ns=setup, tr_hold_ns=hold, tr_data_rising=data_rising,
        tr_setup_clk_rising=np.zeros(n, dtype=bool), tr_hold_clk_rising=np.zeros(n, dtype=bool),
        tr_sample=d.astype(np.int64), tr_column=tr_column,
        n_clock_edges=int(sp.size), n_data_edges=int(n),
    )

