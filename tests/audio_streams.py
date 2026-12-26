"""Generated port streams for the transport-reading family tests: per channel, each sample's
capture position and transport row, and the oracle (the true gaps, the true step, the bound).

A stream is a schedule of transport intervals, each `rows` bus rows long (or `per_row` of them
sharing one row, SubRowInterval), carrying `g` samples of the channel at fixed places in the
interval: (row in the interval, fraction of the row). Payload Interval Skipping makes interval
k active when floor((k+1)·p/q) != floor(k·p/q), the reference accumulator. Rows open every `P`
capture samples, each position carries ±`jitter` capture samples.

Damage, applied to the active intervals in order: whole intervals removed, single samples
removed, clock stops (time jumps while the rows continue, some intervals lost across the stop)
and frozen rows (the transport row stops advancing for a stretch while time passes).

A packet-fed stream (`packet_fed`) is a flow-controlled port that takes one sample per
interval while its FIFO holds data, the FIFO filled at `fs` in packets every `packet_ms`, with
one run of samples optionally lost in transport from the middle packet. A random-delivery
stream (`random_fed`) is a flow-controlled port whose source sends each sample a random number
of opportunities after the one before, with runs of samples optionally lost in transport.

The oracle states the reading's rule over the generator's own schedule: a step is a gap when
its advance exceeds 2U (U the lower quartile of the undamaged stream's positive advances), when
a step of advance a > 0 adds more than 2U rows of time, or when a step of advance 0 takes more
than 3U rows; a step within `AMBIGUOUS` of a time threshold may read either way.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from fractions import Fraction
from typing import List, Optional, Sequence, Tuple

import numpy as np

AMBIGUOUS = 0.02                 # a fraction of a time threshold that may read either way
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@dataclass
class Config:
    layout: Sequence[Tuple[int, float]]          # (row in interval, fraction of row) per sample
    rows: int = 1                                # rows per interval (Interval + 1)
    per_row: int = 1                             # intervals per row (SubRowInterval), rows = 1
    skip: Fraction = Fraction(1)                 # active fraction of intervals
    P: float = 1000.0                            # capture samples per row
    jitter: int = 1
    intervals: int = 4000


@dataclass
class Damage:
    drop: List[Tuple[int, int]] = field(default_factory=list)       # (active interval, count)
    drop_samples: List[int] = field(default_factory=list)            # sample indices
    stops: List[Tuple[int, float, int]] = field(default_factory=list)  # (active, S, lost)
    frozen: List[Tuple[int, int]] = field(default_factory=list)      # (active interval, count)


@dataclass
class Stream:
    positions: np.ndarray
    transport_row: np.ndarray
    gaps: np.ndarray                 # the steps the rule must read as gaps
    either: np.ndarray               # steps within AMBIGUOUS of a time threshold
    true_step: float                 # capture samples per sample of the schedule
    unit: int                        # U, in rows
    g: int                           # samples per interval
    skipping: bool
    lost: int                        # samples removed inside steps that are not gaps
    stop_time: float                 # time of clock stops inside steps that are not gaps
    band: float = 0.0                # width of a flow port's FIFO band, in capture samples


def active_intervals(skip: Fraction, n: int) -> np.ndarray:
    k = np.arange(n, dtype=np.int64)
    return k[((k + 1) * skip.numerator // skip.denominator)
             != (k * skip.numerator // skip.denominator)]


def lower_quartile(adv: np.ndarray) -> int:
    pos = np.sort(adv[adv > 0])
    return int(pos[(pos.size - 1) // 4]) if pos.size else 0


def generate(cfg: Config, dmg: Optional[Damage] = None, seed: int = 0) -> Stream:
    dmg = dmg or Damage()
    rng = np.random.default_rng(seed)
    act = active_intervals(cfg.skip, cfg.intervals)
    lay = np.asarray(cfg.layout, dtype=np.float64).reshape(-1, 2)
    g = lay.shape[0]
    # Each sample: its interval's index among the active ones, and the time it adds.
    a_idx = np.repeat(np.arange(act.size), g)
    which = np.tile(np.arange(g), act.size)
    k = act[a_idx]
    if cfg.per_row > 1:
        row0 = k // cfg.per_row
        frac = ((k % cfg.per_row) + lay[which, 1]) / cfg.per_row
        t_rows = row0 + frac
    else:
        row0 = k * cfg.rows
        t_rows = row0 + lay[which, 0] + lay[which, 1]
    trow = row0.astype(np.int64)
    undamaged_unit = lower_quartile(np.diff(trow[::g]) if g else trow)
    extra = np.zeros(a_idx.size)                 # capture samples a clock stop adds
    keep = np.ones(a_idx.size, dtype=bool)
    for a0, cnt in dmg.drop:
        keep &= ~((a_idx >= a0) & (a_idx < a0 + cnt))
    keep[np.asarray(dmg.drop_samples, dtype=np.int64)] = False
    for a0, s, lost in dmg.stops:
        extra[a_idx >= a0 + lost] += s
        keep &= ~((a_idx >= a0) & (a_idx < a0 + lost))
    for a0, cnt in dmg.frozen:
        held = (a_idx >= a0) & (a_idx < a0 + cnt)
        trow = np.where(held, trow[np.searchsorted(a_idx, a0)], trow)
    pos = np.rint(t_rows * cfg.P + extra).astype(np.int64)
    pos = pos + rng.integers(-cfg.jitter, cfg.jitter + 1, pos.size)
    pos = np.maximum.accumulate(pos)

    kept = np.flatnonzero(keep)
    P, U = cfg.P, undamaged_unit
    adv = np.diff(trow[kept])
    removed_in = np.diff(kept) - 1               # samples removed inside each step
    added = np.diff(extra[kept])
    dt = np.diff(t_rows[kept]) * P + added
    # Time a step adds beyond its schedule: from its interval's first kept sample.
    first = np.maximum.accumulate(np.where(np.concatenate(([True], adv > 0)),
                                           np.arange(kept.size), 0))
    over = (t_rows[kept][1:] - t_rows[kept][first[:-1]] - adv) * P + \
        (extra[kept][1:] - extra[kept][first[:-1]])
    thr = np.where(adv > 0, 2 * U * P, 3 * U * P)
    value = np.where(adv > 0, over, dt)
    row_gap = adv > 2 * U
    time_gap = value > thr
    either = ~row_gap & (np.abs(value - thr) <= AMBIGUOUS * thr + 2 * cfg.jitter + 1)
    gaps = row_gap | (time_gap & ~either)
    ok = ~(row_gap | time_gap)
    if cfg.per_row > 1:
        step = cfg.P / (g * cfg.per_row * float(cfg.skip))
    else:
        step = cfg.rows * cfg.P / (g * float(cfg.skip))
    return Stream(positions=pos[kept], transport_row=trow[kept], gaps=np.flatnonzero(gaps),
                  either=np.flatnonzero(either), true_step=step, unit=U, g=g,
                  skipping=cfg.skip != 1, lost=int(removed_in[ok].sum()),
                  stop_time=float(added[ok].sum()))


def bound(s: Stream, reading) -> float:
    """The reading's error bound on its step, as a fraction (the reading's rule 6)."""
    e = s.g if s.skipping else 0
    return ((reading.runs * e + s.lost) / reading.count
            + (2 * reading.runs + s.stop_time + reading.runs * s.band) / reading.time + 1e-9)


def packet_fed(fs: int, packet_ms: float, ms: float = 400.0, loss: Optional[Tuple[str, int]] = None,
               seed: int = 0, P: float = 1000.0, intervals_per_ms: int = 48, jitter: int = 1) -> Stream:
    """A packet-fed flow-controlled stream (module docstring), one row per interval. `loss` is
    (where, L): L samples lost from the middle packet's "start", "middle" or "end"; the step
    across them is the stream's one gap."""
    rng = np.random.default_rng(seed)
    rows, first, fifo, acc = [], [], 0, 0.0
    per_packet = int(round(intervals_per_ms * packet_ms))
    for k in range(int(round(ms / packet_ms))):
        acc += fs * packet_ms / 1000
        add = int(acc)
        acc -= add
        first.append(len(rows) + fifo)
        fifo += add
        take = min(fifo, per_packet)
        rows.extend(range(k * per_packet, k * per_packet + take))
        fifo -= take
    row = np.asarray(rows, dtype=np.int64)
    pos = np.rint(row * P + 0.3 * P).astype(np.int64) + rng.integers(-jitter, jitter + 1, row.size)
    pause = float(np.diff(row).max() * P) if row.size > 1 else 0.0
    gaps: List[int] = []
    if loss:
        where, n_lost = loss
        k = int(np.searchsorted(first, row.size // 2))
        a = {"start": first[k], "middle": (first[k] + first[k + 1]) // 2,
             "end": first[k + 1] - n_lost}[where]
        keep = np.ones(row.size, dtype=bool)
        keep[a:a + n_lost] = False
        row, pos, gaps = row[keep], pos[keep], [a - 1]
    return Stream(positions=np.maximum.accumulate(pos), transport_row=row,
                  gaps=np.asarray(gaps, dtype=np.int64), either=np.zeros(0, dtype=np.int64),
                  true_step=intervals_per_ms * 1000 * P / fs, unit=1, g=1, skipping=False,
                  lost=0, stop_time=0.0, band=pause)


def random_fed(fs: int, delivery: str, n: int = 20_000, losses: Sequence[int] = (),
               seed: int = 0, capture_hz: float = 48e6, jitter: int = 1) -> Stream:
    """A flow-controlled port whose source delivers at random, one row per opportunity: each
    sample goes out a random number of opportunities after the one before, drawn from
    `delivery` ("geometric m": geometric of mean m; "uniform k": 1 to k), the opportunities
    spaced so that the source's mean rate is `fs`. Each of `losses` is a run of that many
    samples lost in transport, the runs spread evenly over the stream. The true step is the
    source's own over the samples it delivered, outside the steps across the losses that are
    gaps.

    The step across a loss of L is a gap when L·S exceeds 3W + 2θ (S the true step, W the
    source's longest step, θ = 2U rows + 2S). A shorter loss may read either way, its samples
    counted in `lost`."""
    rng = np.random.default_rng(seed)
    kind, arg = delivery.split()
    if kind == "geometric":
        mean = float(arg)
        adv = rng.geometric(1.0 / mean, n - 1)
    else:
        mean = (int(arg) + 1) / 2
        adv = rng.integers(1, int(arg) + 1, n - 1)
    P = capture_hz / (fs * mean)
    row = np.concatenate(([0], np.cumsum(adv))).astype(np.int64)
    pos = np.rint(row * P + 0.3 * P).astype(np.int64) + rng.integers(-jitter, jitter + 1, n)
    pos = np.maximum.accumulate(pos)
    S = (pos[-1] - pos[0]) / (n - 1)
    W = float(adv.max() * P)
    limit = 3 * W + 2 * (2 * lower_quartile(adv) * P + 2 * S)
    keep = np.ones(n, dtype=bool)
    at = [n * (j + 1) // (len(losses) + 1) for j in range(len(losses))]
    for a, lost in zip(at, losses):
        keep[a:a + lost] = False
    kept = np.flatnonzero(keep)
    steps = np.flatnonzero(np.diff(kept) > 1)
    read = np.asarray([lost * S > limit for lost in losses], dtype=bool)
    across = np.diff(pos[kept])[steps[read]].sum()
    S = (pos[-1] - pos[0] - across) / (n - 1 - int(sum(np.asarray(losses)[read] + 1)))
    return Stream(positions=pos[kept], transport_row=row[kept], gaps=steps[read],
                  either=steps[~read], true_step=S, unit=lower_quartile(adv), g=1,
                  skipping=False, lost=int(sum(np.asarray(losses, dtype=np.int64)[~read])),
                  stop_time=0.0, band=W)


# ---- the family's dimensions ----

# In-interval layouts: (row in the interval, fraction of the row) per sample.
IN_ROW = {
    "g1": [(0, 0.3)],
    "g2 even": [(0, 0.1), (0, 0.6)],
    "g4 clumped": [(0, 0.05), (0, 0.06), (0, 0.07), (0, 0.08)],
    "g8 uneven": [(0, f) for f in (0.0, 0.01, 0.3, 0.31, 0.5, 0.52, 0.9, 0.95)],
    "g3 late": [(0, 0.7), (0, 0.8), (0, 0.9)],
}
MULTI_ROW = {"g4 over rows": [(0, 0.1), (1, 0.4), (2, 0.8), (4, 0.2)],
              "g2 spread": [(0, 0.5), (3, 0.5)]}
REFERENCE = {  # (channels, ChannelGrouping, SampleGrouping-1, SampleSize-1, HorizontalCount)
    "ref 1ch g4 16b": (1, 1, 3, 15, 15), "ref 1ch g4 16b wide": (1, 1, 3, 15, 31),
    "ref 1ch g8 16b": (1, 1, 7, 15, 15), "ref 2ch cg1 g1": (2, 1, 0, 15, 15),
    "ref 2ch cg1 g2": (2, 1, 1, 15, 31), "ref 4ch cg2 g2 8b": (4, 2, 1, 7, 15)}
SKIPS = {"none": Fraction(1), "147/160": Fraction(147, 160), "1/2": Fraction(1, 2),
          "3/4": Fraction(3, 4), "13/160": Fraction(13, 160), "1/4": Fraction(1, 4)}


def layouts():
    out = dict(IN_ROW, **MULTI_ROW)
    for name, cfg in REFERENCE.items():
        for ch, lay in reference_layouts(*cfg).items():
            out[f"{name} ch{ch}"] = lay
    return out



def rows_for(layout):
    return [r for r in (1, 2, 4, 8, 12) if r > max(row for row, _ in layout)]


def transport_columns(stream, flow=0, size=16, device=0, dp=1, channel=0) -> dict:
    """The audio columns of one channel carrying `stream`."""
    n = stream.positions.size
    return {"device": np.full(n, device, np.int32), "dp": np.full(n, dp, np.int32),
            "channel": np.full(n, channel, np.int32), "sample_size": np.full(n, size, np.int32),
            "value": (np.arange(n) % 1000).astype(np.uint32),
            "index": np.arange(n, dtype=np.uint64),
            "start_sample": stream.positions.astype(np.uint64),
            "flow_mode": np.full(n, flow, np.int32),
            "transport_row": stream.transport_row.astype(np.int64)}


# ---- in-interval layouts from the reference slot grid ----

_TEMPLATE = os.path.join(ROOT, "visualizer_examples", "directed_tests", "intentional_errors",
                         "partial_channel_group_sample_grouping.csv")


def reference_layouts(nch: int, cg: int, sg: int, ss: int, hc: int, interval: int = 11):
    """Per channel, the (row in interval, fraction of row) of each sample's first slot in one
    interval of DP0 configured so, from the core's reference-matched slot grid."""
    import swi3score
    rows = (interval + 1) * 2
    rep = {"EnableCh_REG": f"{bin((1 << nch) - 1)},0b0," + ",".join(["0b0"] * 10),
           "ChannelGrouping_REG": f"{cg},0," + ",".join(["0"] * 10),
           "SampleGrouping_REG": f"{sg},0," + ",".join(["0"] * 10),
           "SampleSize_REG": f"{ss},0," + ",".join(["0"] * 10),
           "HorizontalCount_REG": f"{hc},0," + ",".join(["0"] * 10),
           "Interval_REG": f"{interval},0," + ",".join(["0"] * 10),
           "Enabled": "True,False," + ",".join(["False"] * 10), "RowsToDraw": f"{rows}"}
    out = []
    with open(_TEMPLATE, encoding="utf-8") as f:
        for line in f.read().splitlines():
            key = line.split(",", 1)[0]
            out.append(f"{key},{rep[key]}" if key in rep else line)
    cells = [c for c in swi3score.grid_from_config("\n".join(out) + "\n", rows)
             if not c["is_cds"] and c.get("dp", -1) == 0 and c["slot"] == 1
             and c["row"] < interval + 1]
    cols = 1 + max(c["col"] for c in swi3score.grid_from_config("\n".join(out) + "\n", 1))
    layouts = {}
    for ch in sorted({c["channel"] for c in cells}):
        first = {}
        for c in sorted((c for c in cells if c["channel"] == ch), key=lambda c: (c["row"], c["col"])):
            first.setdefault(c["sample"], (c["row"], c["col"] / cols))
        layouts[ch] = [first[s] for s in sorted(first)]
    return layouts


# ---- columns for tests that build a store from their own samples ----

def one_row_each(cols: dict) -> dict:
    """`cols` with each sample transported in an interval of its own, one row after the
    previous sample in the order given, where `cols` names no transport rows."""
    n = len(cols["start_sample"])
    return {**cols, "transport_row": cols.get("transport_row", np.arange(n, dtype=np.int64))}


def columns_of(samples) -> dict:
    """The columns of a list of per-sample dicts (the form `Decoder.audio()` returns), each
    sample in an interval of its own where a dict names no transport row."""
    get = lambda k, d: [a.get(k, d) for a in samples]                         # noqa: E731
    return {"device": np.asarray(get("device", -1), np.int32),
            "dp": np.asarray(get("dp", 0), np.int32),
            "channel": np.asarray(get("channel", 0), np.int32),
            "sample_size": np.asarray(get("sample_size", 16), np.int32),
            "value": np.asarray(get("value", 0), np.uint32),
            "index": np.asarray(get("index", 0), np.uint64),
            "start_sample": np.asarray(get("start_sample", 0), np.uint64),
            "flow_mode": np.asarray(get("flow_mode", 0), np.int32),
            "transport_row": np.asarray([a.get("transport_row", i) for i, a in enumerate(samples)],
                                        np.int64)}
