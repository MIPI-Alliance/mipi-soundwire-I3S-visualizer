"""The shared oracle for windows over a capture's edges and the session's row clock.

Captures: the PHY1/PHY2/PHY3 demos from a Cold Start and cut mid-stream (`DEMOS`); the PHY3
demos resampled to 245.76, 491.52 and 500 MHz at -100, 0 and +100 ppm (`DLV`); and forwarded-
clock demos with tied clock edges, each tie a UI that holds no sample (`TIED`); and the PHY3
demo joined mid-stream with its wire edges jittered by up to two samples, or with five
row-opening edges removed (`WIRE`); and DLV rows that overrun their next Row Sync Point: the
PHY3 demo resampled to 100, 125 and 200 MHz at -100, 0 and +100 ppm, and a stretch of random
wire edges at the demo's own rate, each with its ports where the demo puts them (columns 4-9)
and with DP3 moved to columns 14-15 (`OVERRUN`). Each is built once per process (`session`).

The oracles read the decode's own records, never a session query: the UIs that hold a sample
and the row syncs come from the clock edges and the segments (FBCSE) or the DLV source's row
log, and `in_window` masks a whole-capture array to [lo, hi).
"""
from __future__ import annotations

import dataclasses
import functools
import math
import random

import numpy as np

from swi3s_studio.session import Session

DEMOS = [f"phy{p}-{start}" for p in (1, 2, 3) for start in ("cold", "cut")]
DLV = [f"dlv-{cold}-{rate}-{ppm:+d}" for cold in ("cold", "join")
       for rate in ("245.76", "491.52", "500") for ppm in (-100, 0, 100)]
TIED = ["tied-phy1", "tied-phy2"]
WIRE = ["wire-jitter", "wire-dropped"]
OVERRUN = [f"over-{start}-{rate}-{ppm:+d}-{cols}"
           for rate in ("100", "125", "200") for start, ppm in (("cold", 0), ("join", 100),
                                                                ("cold", -100))
           for cols in ("4", "14")] + ["over-burst-0-+0-4", "over-burst-0-+0-14"]


def _demo(phy: int, start: str) -> Session:
    s = Session.from_demo(600, phy=phy, cold_start=True)
    if start == "cold":
        return s
    cap = s.capture
    t0 = int(s.segments[-1]["start_sample"]) + 4000
    return Session(cap.subcapture(t0, int(cap.clock_edges[-1])), source={"type": "test"})


def _resampled(cold: bool, rate_mhz: float, ppm: int) -> Session:
    c0 = Session.from_demo(96, phy=3, cold_start=cold).capture
    f = rate_mhz * 1e6 / c0.sample_rate_hz * (1 + ppm * 1e-6)
    scale = lambda e: np.round(np.asarray(e, dtype=np.float64) * f).astype(np.uint64)  # noqa: E731
    cap = dataclasses.replace(c0, clock_edges=scale(c0.clock_edges),
                              data_edges=scale(c0.data_edges), sample_rate_hz=int(rate_mhz * 1e6))
    return Session(cap, source={"type": "test"})


def _tied(phy: int) -> Session:
    """The forwarded-clock demo with every 997th audio clock edge moved onto the edge before
    it: each such UI holds no sample."""
    s = Session.from_demo(200, phy=phy, cold_start=True)
    c = s.capture
    ce = np.array(c.clock_edges, dtype=np.uint64)
    first = int(s.segments[-1]["start_ui"]) + 50
    for k in range(first, ce.size - 1, 997):
        ce[k] = ce[k - 1]
    cap = dataclasses.replace(c, clock_edges=ce)
    return Session(cap, source={"type": "test"})


def dropped_syncs() -> np.ndarray:
    """The five Row Sync Points of the joined PHY3 demo whose opening edge `wire-dropped`
    removes."""
    rs = row_log(Session.from_demo(96, phy=3, cold_start=False))[0]
    return rs[np.linspace(rs.size // 2, rs.size - 10, 5).astype(np.int64)]


def _wire(kind: str) -> Session:
    c0 = Session.from_demo(96, phy=3, cold_start=False).capture
    ce = np.asarray(c0.clock_edges, dtype=np.int64)
    if kind == "jitter":
        step = np.arange(ce.size)
        ce = ce + np.random.default_rng(2).integers(-2, 3, ce.size)
        ce = np.maximum.accumulate(ce - step) + step        # each edge after the one before
    else:
        keep = np.ones(ce.size, dtype=bool)
        for x in dropped_syncs().tolist():
            k = int(np.searchsorted(ce, x))
            keep[k:k + 2] = False                  # the opening edge and the one after it
        ce = ce[keep]
    edges = ce.astype(np.uint64)
    return Session(dataclasses.replace(c0, clock_edges=edges, data_edges=edges),
                   source={"type": "test"})


def _burst() -> Session:
    """The PHY3 demo with the wire edges of 30 rows, 150000 samples into its last region,
    replaced by random ones (one per 20 samples)."""
    a = Session.from_demo(300, phy=3, cold_start=True)
    c = a.capture
    t0 = int(a.segments[-1]["start_sample"]) + 150_000
    t1 = t0 + int(30 * c.sample_rate_hz / 3.072e6)
    rng = np.random.default_rng(1)

    def replaced(edges):
        e = np.asarray(edges, dtype=np.int64)
        inside = (e >= t0) & (e < t1)
        new = np.unique(rng.integers(t0, t1, (t1 - t0) // 20))
        if (new.size + int(inside.sum())) % 2:
            new = new[:-1]
        return np.sort(np.concatenate([e[~inside], new])).astype(np.uint64)

    cap = dataclasses.replace(c, clock_edges=replaced(c.clock_edges),
                              data_edges=replaced(c.data_edges))
    return Session(cap, source={"type": "test"})


def _overrun(start: str, rate: str, ppm: int, cols: int) -> Session:
    s = _burst() if start == "burst" else _resampled(start == "cold", float(rate), ppm)
    if cols != 4:
        s.set_register_override(len(s.segments) - 1, 0, 0x23C0, cols)   # DP3's first column
    return s


@functools.lru_cache(maxsize=None)
def session(name: str) -> Session:
    kind, *rest = name.split("-", 3)
    if kind == "over":
        ppm, cols = rest[2].rsplit("-", 1)
        return _overrun(rest[0], rest[1], int(ppm), int(cols))
    if kind == "wire":
        return _wire(rest[0])
    if kind.startswith("phy"):
        return _demo(int(kind[3:]), rest[0])
    if kind == "dlv":
        return _resampled(rest[0] == "cold", float(rest[1]), int(rest[2]))
    return _tied(int(rest[0][3:]))


def row_log(s: Session):
    """(row_sync, first_ui, ui_samples, ui_count) of a DLV decode's rows, the logged rows that
    hold a UI: the source's own record."""
    log = s._source.row_log()
    held = np.asarray(log.first_ui, dtype=np.int64) < int(log.ui_count)
    return (np.asarray(log.row_sync, dtype=np.int64)[held],
            np.asarray(log.first_ui, dtype=np.int64)[held],
            np.asarray(log.ui_samples, dtype=np.float64)[held], int(log.ui_count))


def ui_count(s: Session) -> int:
    """The decoder's UI count: the clock edges (FBCSE) or the UIs the DLV source produced."""
    return row_log(s)[3] if s.is_dlv else int(s.capture.edges("clock").size)


def sample_points(s: Session, uis: np.ndarray) -> np.ndarray:
    """The sample the decoder reads each UI's bit at: the UI's closing clock edge (FBCSE),
    or row_sync + (column + 0.5) x the row's UI, rounded (DLV)."""
    uis = np.asarray(uis, dtype=np.int64)
    if not s.is_dlv:
        return np.asarray(s.capture.edges("clock"), dtype=np.int64)[uis]
    rs, fu, w, _n = row_log(s)
    n = np.searchsorted(fu, uis, side="right") - 1
    return np.floor(rs[n] + (uis - fu[n] + 0.5) * w[n] + 0.5).astype(np.int64)


def empty_uis(s: Session) -> np.ndarray:
    """The UIs that hold no sample: a forwarded clock's tied edges (none on DLV)."""
    if s.is_dlv:
        return np.zeros(0, dtype=np.int64)
    ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
    return np.flatnonzero(np.diff(ce) == 0).astype(np.int64) + 1


def rsps(s: Session) -> np.ndarray:
    """Every Row Sync Point of the capture: the DLV row log's syncs, or for a forwarded clock
    each segment's Column-0 UIs in [first UI, next segment's first UI), the last segment's
    below the edge count, marked at the edge before."""
    if s.is_dlv:
        return row_log(s)[0]
    ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
    segs = s.segments
    out = []
    for i, seg in enumerate(segs):
        origin, cols = int(seg["start_ui"]), max(1, int(seg["column_count"]))
        end = int(segs[i + 1]["start_ui"]) if i + 1 < len(segs) else ce.size
        uis = np.arange(max(origin, 1), min(end, ce.size), dtype=np.int64)
        out.append(ce[uis[(uis - origin) % cols == 0] - 1])
    return np.concatenate(out) if out else np.zeros(0, dtype=np.int64)


def in_window(full: np.ndarray, lo, hi, *, spans: bool = False) -> np.ndarray:
    """The entries of `full` in [lo, hi), the bounds read as numbers (NaN sorts last); with
    `spans`, the rows (start, end) that overlap it (start < hi and end >= lo)."""
    lo_f, hi_f = (math.inf if math.isnan(float(b)) else float(b) for b in (lo, hi))
    if not lo_f < hi_f:
        return full[:0]
    if spans:
        return full[(full[:, 0] < hi_f) & (full[:, 1] >= lo_f)]
    return full[(full >= lo_f) & (full < hi_f)]


def windows(s: Session, marks: np.ndarray, rng: random.Random) -> list:
    """Seeded placements and widths, windows whose ends fall on marks, on a segment boundary
    and on the capture's last edge, empty and reversed windows, and ±inf, NaN, ±2^70 and
    fractional bounds."""
    last = s.last_sample() + 1
    width = max(1, last // 200)
    out = []
    for _ in range(60):
        lo = rng.randrange(0, last)
        out.append((lo, lo + rng.choice((1, width // 4 + 1, width, 4 * width))))
    for _ in range(20):
        a, b = sorted(rng.sample(range(marks.size), 2))
        out.append((int(marks[a]), int(marks[b])))
    ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
    edges = [int(ce[-1])] + [int(ce[min(ce.size - 1, max(0, int(g["start_ui"]) + d))])
                             for g in s.segments for d in (-1, 0)]
    for e in edges:
        out += [(e, e + 1), (e, e), (e - 1, e), (e, e + width), (e - width, e),
                (e, 2 ** 70), (-(2 ** 70), e), (e, math.inf), (-math.inf, e), (e + 1, e)]
    m = int(marks[marks.size // 2])
    out += [(m, m), (m, m - 1), (-math.inf, math.inf), (math.nan, m), (m, math.nan),
            (-(2 ** 70), 2 ** 70), (m + 0.5, m + width + 0.5)]
    return out
