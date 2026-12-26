"""A port channel's transport reading: its gaps, its average step and its rate, from where each
sample was captured and the bus row its transport interval opened at.

The rule (`read_transport`), the one source of every gap and measured rate in the store:

1. **Advances.** Step i, from sample i to i+1, advances `transport_row[i+1] − transport_row[i]`
   rows. An advance of 0 means the same interval (SampleGrouping, SubRowInterval, a pattern
   spread over rows, channel groups, Spacing): such a step is never a *row* gap.
2. **Unit.** U is the lower quartile of the positive advances, taken over each run of `CHUNK`
   consecutive positive advances; a step reads the largest U of its run and the two beside it.
   A schedule that changes within the channel (a reconfiguration) is read with one unit near
   the change: the smaller part's steps in the run that holds the change, and in the run beside
   it in the smaller part when the change's run has the larger U, read with the larger part's
   U, at most two runs of `CHUNK` positive advances, so a dropout there of up to 2U of the
   larger part reads as schedule. Further from the change each part reads its own unit. A
   run's U is wrong only when more than three quarters of its steps are dropouts.
3. **Row gap.** A step whose advance exceeds 2U is a gap. Payload Interval Skipping spaces
   active intervals by two adjacent counts {k, k+1} (k ≥ 1), so a dropout-free stream's
   positive advances never exceed 2U.
4. **Time gap.** A start ratio is Δposition/Δtransport_row between two consecutive interval
   starts (the first sample of each interval). R, the row period in capture samples at a step,
   is read twice from the start ratios nearest the one its interval opens, those that exist:
   the upper middle of six (the three ending at its interval start and the three after that)
   and the upper middle of 32 (sixteen each side). A step is a time gap when it is one under
   either R. A step of advance a > 0 adds `pos[i+1] − pos[k(i)] − a·R` beyond its schedule,
   k(i) being the first sample of i's interval: it is a gap when that exceeds 2U rows of time.
   A step of advance 0 is a gap when its time exceeds 3U rows, the longest schedule spacing
   plus one interval's pattern. Both thresholds allow the two ends' one-sample capture jitter.
   A channel with fewer than two interval starts has no time rule. Clock stops in up to
   sixteen consecutive intervals are each read, as are stops at most fifteen of whose 32
   nearest ratios are stops too. A change of the row period (a reconfiguration) reads with its
   new period from its first interval when it lasts more than sixteen intervals; a stretch of
   sixteen or fewer at a row period long enough to read as a clock stop reads as clock stops.
   `returns` marks each stretch read with a longer period that the capture leaves again: more
   than sixteen consecutive start ratios, the first more than twice both the old period (the
   median of the sixteen ratios before the stretch) and the ratio before it, ended by the
   first ratio back at the old period, whose interval's time is within twice the two ends'
   capture jitter (4 capture samples) of the old period times its rows. Each is (the
   position of the stretch's first interval start, the position where the first interval back
   at the old period starts, the old period, the stretch's average period), positions in
   capture samples, periods in capture samples per row. A change to a longer period that never
   returns to the old one, a later change to another period included, and a flow-controlled
   port, have none. `crowded` marks each stretch of clock stops that read as schedule among
   others. An interval start is crowded when more than half of its 33 nearest ratios, its own
   and sixteen each side, those that exist, are stops (a ratio more than twice the least of the
   33). Crowded starts at most 2·16 starts apart join into one stretch, from its first crowded
   start to the start after its last. A stretch is named when it holds a crowded start whose
   own ratio and six-ratio R are both stops, a ratio that is not a stop among the sixteen
   before its first start, and a start, from its first to the 32 after its last, whose own
   interval is back at its first start's least ratio (as `returns` reads it). Each is (the
   position of its first start, the position of the start after its last, the least ratio of
   its first start's 33 nearest, its average period), in the units of `returns`. Each named
   stretch is clipped by those in `returns`: the positions one of them holds are cut out, a
   stretch wholly inside one is left out, and each part left is a stretch with the least ratio
   and its own average period. A change of the row period, lasting or not, has none.
   `returns` and `crowded` change no gap, step or rate.
5. **Flow-controlled ports.** Rules 1 and 2 hold; rules 3 and 4 are replaced. The port declines
   transport opportunities while its FIFO is empty, so a run of declined opportunities can be
   many of the stream's steps long. The stream's average step is the median, over the
   consecutive blocks of b samples from the first (b = (n − 1) // 16, held to 1..64, n the
   samples; a last block shorter than b is left out), of each block's average step. A step is
   a gap iff its time exceeds `FLOW_TOLERANCE` times that average, and every such gap is a
   dropout: a source's pause, a clock stop or a loss alike. A channel whose average step is 0
   has no gap. A loss whose step stays within the tolerance, about 30 samples or fewer on a
   steady source, is not read: it reads as transport inside a run, and its samples are not
   reported. `dropouts` counts the gaps. A source delivered in packets that pause longer than
   the tolerance is read over its packets: its rate is the burst rate (an 8 kHz source in
   10 ms packets on a 96 kHz port reads about 96 kHz), each pause a dropout.
6. **Runs, step and rate.** Runs are the stretches between gaps. Each run contributes from the
   first interval start after its first sample to its last interval start: the samples between
   (`count`) and the capture samples between (`time`). On a flow-controlled port where no run
   holds two interval starts, each run contributes from its first sample to its last instead:
   `count` is n − 1 less the gaps, `time` the last sample's position less the first's less the
   gaps' steps, and `runs` the runs of two samples or more.
   `step()` is time / count, None when `count` is 0; on the samples' spans a `time` of 0 or
   less gives no run (`time`, `count` and `runs` 0). Over interval starts, its error, as a
   fraction, is at most (Σ_runs e·G + lost) / count + (2·runs + stopped + runs·W) / time,
   W a flow port's longest step that is not a gap (0 otherwise): G samples per interval,
   e = 1 for a run of a skipping stream (0 otherwise), `lost` the samples dropped inside
   steps the rule reads as schedule (a whole interval at most 2U, or part of one, which
   leaves no advance and is not reported, or a flow port's loss within the tolerance),
   `stopped` the time of clock stops it reads as schedule.
7. `single_advance` is whether the non-gap positive advances of at most 2U take one value:
   with two, a dropout of up to one interval cannot be told from the schedule.
8. `irregular` is whether the non-gap time steps spread by more than a quarter of their mean.

Gaps, step and irregularity depend on positions and transport rows only, never on a rate,
and not on `block`. Memory: two passes of `block` samples, and a flow port's 8 B per b samples.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from ..nputil import blockwise

CHUNK = 1024                    # positive advances per run that U is taken over
_ENDS = 2                       # capture samples of jitter the two ends of a step may carry
_AHEAD = 4                      # start ratios after a block's last interval start its R reads
_WIDE = 16                      # start ratios on each side of a start that its wide R reads
_JOIN = 2 * _WIDE               # crowded interval starts at most this far apart are one stretch
_LOOK = _WIDE + 1               # start ratios after a block's last interval start the survey keeps
FLOW_TOLERANCE = 32.0           # a flow port's gap: multiples of the stream's average step
_FLOW_BLOCK = 64                # the most samples per block of a flow port's average step


@dataclass(frozen=True)
class Transport:
    """One channel's reading (see the module docstring)."""
    gaps: np.ndarray            # int64, read-only: i where the step from i to i+1 is a gap
    time: int                   # capture samples over the runs' interval-start spans
    count: int                  # samples over the same spans
    runs: int                   # runs that contributed
    irregular: bool
    single_advance: bool
    dropouts: int
    returns: Tuple[Tuple[int, int, float, float], ...] = ()   # rule 4
    crowded: Tuple[Tuple[int, int, float, float], ...] = ()   # rule 4

    def step(self) -> Optional[float]:
        """Capture samples per sample over the runs, None when unmeasurable."""
        return self.time / self.count if self.count else None


def _survey(positions, transport_row, spans):
    """Pass one: each run of CHUNK positive advances' U (rule 2), already the largest of it and
    its two neighbours (a last run shorter than half a CHUNK joins the one before); and for each
    block, the _WIDE + 1 start ratios after its last interval start, NaN past the channel's end."""
    quartiles: List[np.ndarray] = []
    rest = np.zeros(0, dtype=np.int64)
    ahead: List[List[float]] = []
    waiting: List[int] = []                         # blocks short of _LOOK ratios
    last_pos = int(positions[0]) if spans else 0
    last_row = int(transport_row[0]) if spans else 0
    for sl in spans:
        row = np.asarray(transport_row[sl.start:sl.stop + 1], dtype=np.int64)
        adv = np.diff(row)
        rest = np.concatenate((rest, adv[adv > 0]))
        whole = rest.size // CHUNK * CHUNK
        if whole:
            runs = rest[:whole].reshape(-1, CHUNK)
            quartiles.append(np.partition(runs, (CHUNK - 1) // 4, axis=1)[:, (CHUNK - 1) // 4])
            rest = rest[whole:]
        new = np.flatnonzero(adv > 0) + 1
        if new.size:
            pos = np.asarray(positions[sl.start + new[:_LOOK]], dtype=np.int64)
            ratios = (np.diff(np.concatenate(([last_pos], pos)))
                      / np.diff(np.concatenate(([last_row], row[new[:_LOOK]]))))
            for b in waiting:
                ahead[b].extend(ratios[:_LOOK - len(ahead[b])].tolist())
            waiting = [b for b in waiting if len(ahead[b]) < _LOOK]
            last_pos, last_row = int(positions[sl.start + new[-1]]), int(row[new[-1]])
        ahead.append([])
        waiting.append(len(ahead) - 1)
    if rest.size and (rest.size * 2 >= CHUNK or not quartiles):
        quartiles.append(np.partition(rest, (rest.size - 1) // 4)[(rest.size - 1) // 4:][:1])
    u = np.concatenate(quartiles) if quartiles else np.zeros(0, dtype=np.int64)
    if u.size > 1:
        u = np.maximum(u, np.maximum(np.concatenate((u[1:], u[-1:])),
                                     np.concatenate((u[:1], u[:-1]))))
    return u, [np.array(a + [np.nan] * (_LOOK - len(a))) for a in ahead]


def _periods(r: np.ndarray) -> np.ndarray:
    """For each window of seven in `r`, the upper middle of its entries but the fourth that are
    not NaN (NaN for none)."""
    win = np.sort(np.lib.stride_tricks.sliding_window_view(r, 7)[:, [0, 1, 2, 4, 5, 6]], axis=1)
    valid = np.count_nonzero(~np.isnan(win), axis=1)
    out = win[np.arange(win.shape[0]), np.minimum(valid // 2, 5)]
    return np.where(valid > 0, out, np.nan)


def _wide_periods(r: np.ndarray, starts: np.ndarray) -> np.ndarray:
    """For the windows of 2·_WIDE + 1 in `r` at `starts`, the upper middle of each one's entries
    but the middle one that are not NaN (NaN for none)."""
    k = _WIDE
    cols = np.r_[0:k, k + 1:2 * k + 1]
    win = np.sort(np.lib.stride_tricks.sliding_window_view(r, 2 * k + 1)[starts][:, cols], axis=1)
    valid = np.count_nonzero(~np.isnan(win), axis=1)
    mid = win[np.arange(win.shape[0]), np.minimum(valid // 2, 2 * k - 1)]
    return np.where(valid > 0, mid, np.nan)


def _window_min(r: np.ndarray, w: int) -> np.ndarray:
    """For each window of `w` in `r`, the least of its entries, NaN read as +inf."""
    m, k = np.where(np.isnan(r), np.inf, r), 1
    while 2 * k <= w:
        m, k = np.minimum(m[:-k], m[k:]), 2 * k
    return np.minimum(m[:m.size - (w - k)], m[w - k:]) if k < w else m


def _time_gap(r, nxt, s0, adv, dt, unit) -> np.ndarray:
    """Rule 4 at steps of period `r`: `nxt` the position after each, `s0` its interval's start.
    True at more steps for a lower `r`."""
    with np.errstate(invalid="ignore"):
        added = nxt - s0 - adv * r
        return (unit > 0) & np.where(adv > 0, added > 2 * unit * r + _ENDS,
                                     dt > 3 * unit * r + _ENDS)


def read_transport(positions: np.ndarray, transport_row: np.ndarray, *, flow: bool,
                   block: int = 1 << 20) -> Transport:
    """The transport reading of one channel (rule: the module docstring). `positions` are
    the samples' capture samples, non-decreasing; `transport_row` their interval-start rows."""
    n = int(positions.shape[0])
    spans = list(blockwise(n - 1, block)) if n > 1 else []
    units, ahead = _survey(positions, transport_row, spans)
    return _read(positions, transport_row, spans, units, ahead, _flow_limit(positions) if flow else None)


def _flow_limit(positions) -> float:
    """Rule 5: the time past which a flow port's step is a gap, infinite when its average step
    is 0."""
    n = int(positions.shape[0])
    b = max(1, min(_FLOW_BLOCK, (n - 1) // 16))
    marks = np.asarray(positions[::b], dtype=np.int64)
    step = float(np.median(np.diff(marks))) / b if marks.size > 1 else 0.0
    return step * FLOW_TOLERANCE if step > 0.0 else np.inf


def _read(positions, transport_row, spans, units, ahead, limit: Optional[float]) -> Transport:
    """Pass two (rules 1 and 3 to 8) with the survey's units and look-ahead ratios: a flow
    port's gaps are its steps longer than `limit` (rule 5), a port's with `limit` None
    rules 3 and 4's."""
    n = int(positions.shape[0])
    gaps: List[np.ndarray] = []
    time = count = runs = dropouts = gap_time = 0
    lo_step, hi_step, sum_step, n_step = np.inf, -np.inf, 0, 0
    lo_adv, hi_adv = np.inf, -np.inf
    # Carried across blocks: the last interval start (index, position, row), whether it may
    # open a span (it is not a run's first sample), whether a gap lies after it, whether the
    # span before it counted, the positive advances so far, and the last three start ratios.
    start_i, start_pos, start_row = 0, (int(positions[0]) if n else 0), \
        (int(transport_row[0]) if n else 0)
    opens, gap_after, prev_ok, seen = False, False, False, 0
    ratios = np.full(_WIDE, np.nan)     # the ratios ending at the last _WIDE starts
    returns: List[Tuple[int, int, float, float]] = []
    longer: Optional[List[float]] = None  # in a longer stretch: old period, first pos/row, ratios
    crowded: List[Tuple[int, int, float, float]] = []
    crowd: Optional[List[float]] = None   # in a crowded stretch: least period, first pos/row, named
    for b, sl in enumerate(spans):
        row = np.asarray(transport_row[sl.start:sl.stop + 1], dtype=np.int64)
        pos = np.asarray(positions[sl.start:sl.stop + 1], dtype=np.int64)
        adv, dt = np.diff(row), np.diff(pos)
        new = np.flatnonzero(adv > 0) + 1                 # interval starts, block-local
        # U of each step, from the run of positive advances it falls in.
        before = seen + np.concatenate(([0], np.cumsum(adv > 0)[:-1]))
        unit = (units[np.minimum(before // CHUNK, units.size - 1)] if units.size
                else np.zeros(adv.size, dtype=np.int64))
        seen += new.size
        long_ = adv > 2 * unit
        # R of each step: from the six start ratios nearest its interval's own (rule 4).
        s_pos = np.concatenate(([start_pos], pos[new]))
        s_row = np.concatenate(([start_row], row[new]))
        r_all = np.concatenate((ratios, np.diff(s_pos) / np.diff(s_row), ahead[b]))
        which = np.zeros(pos.size, dtype=np.int64)
        which[new] = np.arange(1, new.size + 1)
        which = np.maximum.accumulate(which)[:-1]         # each step's start, 0: carried
        stop = np.zeros(adv.size, dtype=bool)
        if limit is None:
            # Per start, carried then new: the six-ratio period at every step; the wide one at
            # the steps that read as a gap under the least of the start's 33 nearest ratios,
            # which no wide period is below.
            s0, nxt = s_pos[which], pos[1:]
            period = _periods(r_all[_WIDE - 3:r_all.size - (_LOOK - _AHEAD)])
            stop = _time_gap(period[which], nxt, s0, adv, dt, unit)
            least = _window_min(r_all, 2 * _WIDE + 1)
            low = least[which]
            maybe = np.flatnonzero(_time_gap(low, nxt, s0, adv, dt, unit) & ~stop)
            if maybe.size:
                starts, at = np.unique(which[maybe], return_inverse=True)
                wide = _wide_periods(r_all, starts)[at]
                stop[maybe] = _time_gap(wide, nxt[maybe], s0[maybe], adv[maybe], dt[maybe],
                                        unit[maybe])
            longer = _returns(r_all, s_pos, s_row, longer, returns)
            crowd = _crowded(r_all, least, period, s_pos, s_row, crowd, crowded)
        gap = (long_ | stop) if limit is None else (dt > limit)
        ratios = r_all[new.size:new.size + _WIDE]
        gaps.append(np.flatnonzero(gap) + sl.start)
        keep = ~gap
        if keep.any():
            lo_step, hi_step = min(lo_step, int(dt[keep].min())), max(hi_step, int(dt[keep].max()))
            sum_step += int(dt[keep].sum())
            n_step += int(keep.sum())
            pos_adv = adv[keep & (adv > 0) & ~long_]
            if pos_adv.size:
                lo_adv, hi_adv = min(lo_adv, int(pos_adv.min())), max(hi_adv, int(pos_adv.max()))
        if limit is not None:
            dropouts += int(np.count_nonzero(gap))
            gap_time += int(dt[gap].sum())
        if not new.size:
            gap_after |= bool(gap.any())
            continue
        # The spans between consecutive interval starts, the carried one first. A span counts
        # when its first start may open one and no gap lies inside it.
        gaps_before = np.concatenate(([0], np.cumsum(gap)))
        clear = np.empty(new.size, dtype=bool)
        clear[0] = not gap_after and gaps_before[new[0]] == 0
        clear[1:] = gaps_before[new[1:]] == gaps_before[new[:-1]]
        ok = np.concatenate(([opens], ~gap[new[:-1] - 1])) & clear
        s_idx = np.concatenate(([start_i], new + sl.start))
        time += int(np.diff(s_pos)[ok].sum())
        count += int(np.diff(s_idx)[ok].sum())
        runs += int(np.count_nonzero(ok & ~np.concatenate(([prev_ok], ok[:-1]))))
        prev_ok = bool(ok[-1])
        start_i, start_pos, start_row = int(new[-1]) + sl.start, int(pos[new[-1]]), int(row[new[-1]])
        opens = not bool(gap[new[-1] - 1])
        gap_after = bool(gap[new[-1]:].any())
    if crowd is not None:
        _end_crowd(crowd, crowded)
    crowded = _clip(crowded, returns, positions, transport_row)
    g = np.concatenate(gaps) if gaps else np.zeros(0, dtype=np.int64)
    g = g.astype(np.int64, copy=False)
    g.flags.writeable = False
    if limit is not None and not count and n > 1:             # rule 6: the samples' spans
        time = int(positions[n - 1]) - int(positions[0]) - gap_time
        count = n - 1 - g.size
        runs = int(np.count_nonzero(np.diff(g, prepend=-1, append=n - 1) > 1))
        if time <= 0:                     # (the steps are never all gaps: count > 0)
            time = count = runs = 0
    irregular = bool(n_step and hi_step - lo_step > 0.25 * (sum_step / n_step))
    return Transport(gaps=g, time=time, count=count, runs=runs, irregular=irregular,
                     single_advance=bool(lo_adv == hi_adv), dropouts=dropouts,
                     returns=tuple(returns), crowded=tuple(crowded))


def _clip(crowded, returns, positions, transport_row) -> List[Tuple[int, int, float, float]]:
    """Each stretch of `crowded` less the positions a stretch of `returns` holds: a part left
    keeps its least ratio and takes its own average period, a stretch wholly inside one of
    `returns` has none."""
    out: List[Tuple[int, int, float, float]] = []
    for c in crowded:
        parts = [(c[0], c[1])]
        for f, e, _o, _n in returns:
            parts = [q for a, b in parts for q in ((a, min(b, f)), (max(a, e), b)) if q[0] < q[1]]
        for a, b in parts:
            if (a, b) == (c[0], c[1]):
                out.append(c)
                continue
            i, j = np.searchsorted(positions, [a, b])
            rows = int(transport_row[j]) - int(transport_row[i])
            if rows > 0:
                out.append((a, b, c[2], (b - a) / rows))
    return out


def _returns(r_all, s_pos, s_row, longer, out) -> Optional[List[float]]:
    """Rule 4's `returns` over one block's new start ratios, `r_all[_WIDE:]` (each ending at
    `s_pos[j + 1]`), appending each stretch that ends to `out`. `longer` is the open stretch
    carried in, returned as the one carried out (None for none). Each stretch's start and end
    are read from a fixed number of ratios after it, the end of one longer than `_WIDE` from as
    many as it spans."""
    m = s_pos.size - 1
    x = r_all[_WIDE - 1:_WIDE + m]                  # x[j + 1] ends at start j + 1
    dpos, drow = np.diff(s_pos), np.diff(s_row)     # x[k + 1] is dpos[k] / drow[k]
    j = 0
    if longer is not None:
        k = _first_back(dpos, drow, 0, longer[0])
        if k is None:
            longer[3] += m
            return longer
        _close(longer, k, 0, s_pos, s_row, out)
        j = k + 1
    # Every start that may open a stretch, its old period, and where a stretch it opens ends
    # when that is within _WIDE ratios of it.
    with np.errstate(invalid="ignore"):
        cand = np.flatnonzero(x[1:] > 2 * x[:-1])
    cand = cand[cand >= j]
    if not cand.size:
        return None
    win = np.lib.stride_tricks.sliding_window_view(r_all[:_WIDE + m - 1], _WIDE)[cand]
    old = np.full(cand.size, np.nan)
    full = ~np.isnan(win).any(axis=1)
    if full.any():
        part = np.partition(win[full], (_WIDE // 2 - 1, _WIDE // 2), axis=1)
        old[full] = (part[:, _WIDE // 2 - 1] + part[:, _WIDE // 2]) / 2
    for i in np.flatnonzero(~full):
        valid = win[i][~np.isnan(win[i])]
        old[i] = float(np.median(valid)) if valid.size else np.nan
    with np.errstate(invalid="ignore"):
        opens = x[cand + 1] > 2 * old
    o, old = cand[opens], old[opens]
    if not o.size:
        return None
    ks = o[:, None] + np.arange(1, _WIDE + 1)
    hit = _back(dpos, drow, np.minimum(ks, m - 1), old[:, None]) & (ks < m)
    short = hit.any(axis=1)
    nxt = np.searchsorted(o, o + 2 + np.argmax(hit, axis=1))
    walk = np.flatnonzero(~short | (nxt > np.arange(o.size) + 1))
    # Walk the opens from j: one that ends within _WIDE ratios before the next open names
    # nothing, so only the others are visited.
    i = int(np.searchsorted(o, j))
    while i < o.size:
        w = int(np.searchsorted(walk, i))
        if w == walk.size:
            return None
        i = int(walk[w])
        if short[i]:
            i = int(nxt[i])
            continue
        j = int(o[i])
        longer = [float(old[i]), float(s_pos[j]), float(s_row[j]), 0.0]
        k = _first_back(dpos, drow, j, longer[0])
        if k is None:
            longer[3] += m - j
            return longer
        _close(longer, k, j, s_pos, s_row, out)
        i = int(np.searchsorted(o, k + 1))
    return None


def _crowded(r_all, least, period, s_pos, s_row, crowd, out) -> Optional[List[float]]:
    """Rule 4's `crowded` over one block's interval starts but its last (`s_pos[:-1]`; start j's
    own ratio `r_all[_WIDE + j]`, its window `r_all[j:j + 2·_WIDE + 1]`, `least[j]` the least of
    that window, `period[j]` its six-ratio period), appending each named stretch that ends to
    `out`. `crowd` is the open stretch carried in, returned as the one carried out (None for
    none): its least ratio, first position and row, whether a start is back at that ratio,
    whether it holds a misread stop, the position and row of the start after its last crowded
    start, the starts from that last crowded start to this block's first, and whether a ratio
    before its first start is not a stop."""
    m = s_pos.size - 1
    if not m:
        return crowd
    k = 2 * _WIDE + 1
    win = np.lib.stride_tricks.sliding_window_view(r_all[:m + k - 1], k)
    with np.errstate(invalid="ignore"):
        stops = win > 2 * least[:m, None]
    dense = 2 * np.count_nonzero(stops, axis=1) > np.count_nonzero(~np.isnan(win), axis=1)
    c = np.flatnonzero(dense)
    if crowd is not None:
        c = np.concatenate(([-int(crowd[7])], c))
    if not c.size:
        return None
    # Stretches: crowded starts at most _JOIN apart join; each reads starts lo..hi + _JOIN.
    first = np.concatenate(([0], np.flatnonzero(np.diff(c) > _JOIN) + 1))
    lo, hi = c[first], c[np.concatenate((first[1:] - 1, [c.size - 1]))]
    ref = least[np.maximum(lo, 0)].astype(np.float64)
    if crowd is not None:
        ref[0] = crowd[0]
    j = np.arange(m)
    g = np.searchsorted(np.maximum(lo, 0), j, side="right") - 1
    inside = (g >= 0) & (j <= hi[g] + _JOIN)
    bk = inside & _back(np.diff(s_pos), np.diff(s_row), j, ref[g])
    named = np.bincount(g[bk], minlength=lo.size) > 0
    with np.errstate(invalid="ignore"):
        misread = dense & stops[:, _WIDE] & (period[:m] > 2 * least[:m])
    held = np.bincount(g[misread], minlength=lo.size) > 0
    early = ~stops[np.maximum(lo, 0), :_WIDE].all(axis=1)
    pos0 = s_pos[np.maximum(lo, 0)].astype(np.float64)
    row0 = s_row[np.maximum(lo, 0)].astype(np.float64)
    end = s_pos[np.maximum(hi + 1, 0)].astype(np.float64)
    end_row = s_row[np.maximum(hi + 1, 0)].astype(np.float64)
    if crowd is not None:
        pos0[0], row0[0], early[0] = crowd[1], crowd[2], bool(crowd[8])
        named[0] |= bool(crowd[3])
        held[0] |= bool(crowd[4])
        if hi[0] < 0:
            end[0], end_row[0] = crowd[5], crowd[6]
    shut = lo.size - (1 if hi[-1] + _JOIN >= m else 0)
    for t in np.flatnonzero((named & held & early)[:shut]):
        _end_crowd([ref[t], pos0[t], row0[t], 1.0, 1.0, end[t], end_row[t], 0.0, 1.0], out)
    if shut < lo.size:
        return [float(ref[-1]), float(pos0[-1]), float(row0[-1]), float(named[-1]),
                float(held[-1]), float(end[-1]), float(end_row[-1]), float(m - hi[-1]),
                float(early[-1])]
    return None


def _end_crowd(crowd, out) -> None:
    """End the crowded stretch `crowd`: a named one goes to `out`."""
    if crowd[3] and crowd[4] and crowd[8]:
        out.append((int(crowd[1]), int(crowd[5]), float(crowd[0]),
                    (crowd[5] - crowd[1]) / (crowd[6] - crowd[2])))


def _back(dpos, drow, k, old) -> np.ndarray:
    """Whether the interval from start k to k + 1 is back at the period `old`: its time within
    2·_ENDS capture samples of `old` times its rows (its two ends' jitter and the old period's)."""
    with np.errstate(invalid="ignore"):
        return np.abs(dpos[k] - old * drow[k]) <= 2 * _ENDS


def _first_back(dpos, drow, j, old) -> Optional[int]:
    """The first k ≥ j whose interval from start k to k + 1 is back at `old`, None for none in
    the block; it reads at most twice the intervals from j to that k, plus _WIDE + 1."""
    m, lo, w = dpos.size, j, _WIDE + 1
    while lo < m:
        hi = min(m, lo + w)
        hit = np.flatnonzero(_back(dpos, drow, np.arange(lo, hi), old))
        if hit.size:
            return lo + int(hit[0])
        lo, w = hi, 2 * w
    return None


def _close(longer, k, j, s_pos, s_row, out) -> None:
    """End the stretch `longer` at start k (j its first start in this block): a stretch of more
    than _WIDE start ratios goes to `out`."""
    if longer[3] + k - j > _WIDE:
        out.append((int(longer[1]), int(s_pos[k]), longer[0],
                    (int(s_pos[k]) - longer[1]) / (int(s_row[k]) - longer[2])))
