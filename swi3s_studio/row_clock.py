"""One row clock per decode: every conversion between capture samples, UIs, bus rows and decode
segments. No Qt.

The rules every query keeps:
- a window is [lo, hi) in capture samples, and a query returns exactly the marks whose sample
  lies in it;
- UIs and rows are numbered as the decoder numbers them, from 0;
- converting a sample to a UI and back is the identity for every UI that holds a sample
  (`ui_of(first_sample_of_ui(u)) == u`); a UI that holds none (a tied clock edge) maps to the
  next UI that holds one, and the decoder still counts it;
- a sample belongs to the segment whose rows hold the sample's row; a segment's rows are
  [row_base, next row_base), the decoder's numbering, so a region opens at its first row's
  Row Sync Point; a sample before the first Row Sync Point is in the first row.

A forwarded clock (FBCSE) numbers UI u as the clock interval [ce[u-1], ce[u]) and latches its
bit at ce[u]. A recovered clock (DLV) reads the DLV source's row log: row n opens at
row_sync[n], its Column 0 is UI first_ui[n], and its column c is sampled at
row_sync[n] + (c + 0.5) * ui_samples[n], rounded.

A DLV row can overrun: its UIs, at its UI width, reach past the next row's Row Sync Point, and
the decoder reads its last UI's bit on that Row Sync Point. That sample is shared by two UIs:
it belongs to the next row's Column 0 (the row it opens), so `ui_of` and `row_of` name the
next row there, while the earlier UI's bit is still read at it. A window query selects bits by
their sample point, not by the UI holding the sample: `uis_covering`, and so
`Session.port_bit_marks`, return every bit whose sample point lies in the window, the
earlier UI's bit at a shared sample included.
"""
from __future__ import annotations

import abc
import bisect
import functools
import math
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np

from .nputil import searchsorted, window_bound


@dataclass(frozen=True)
class Segment:
    """One decode segment (a config region): its bus rows [row_base, row_base + rows), its
    column count, its CDS column, the UI of its first row's Column 0 (`first_ui`), the
    decoder's anchor UI (`start_ui`, its first CDS bit), and the sample its first row opens
    at (`start_sample`)."""
    index: int
    row_base: int
    rows: int
    columns: int
    cds: int
    first_ui: int
    start_ui: int
    start_sample: int


def _ints(values) -> np.ndarray:
    return np.asarray(values, dtype=np.int64)


def _out(values: np.ndarray, like):
    """`values` as a Python int when the query was one sample, UI or row, else an array."""
    return int(values) if np.ndim(like) == 0 else values


class RowClock(abc.ABC):
    """The conversions of one decode (`RowClock.of`). Each query takes one value or an array
    and returns the same shape."""
    segments: Tuple[Segment, ...]
    total_uis: int

    @staticmethod
    def of(segments: list, columns: int, capture, row_log=None) -> "RowClock":
        """The clock of a finished decode, over its segments (Decoder.segments; one of
        `columns` columns from UI 0 when there are none): DLV over `row_log`
        (DlvSampleSource.row_log), FBCSE over the capture's clock edges when it is None."""
        raw = list(segments) or [{"start_ui": 0, "row_base": 0, "cds_column": 0,
                                  "column_count": max(2, int(columns))}]
        if row_log is not None:
            return DlvClock(raw, row_log, capture)
        return FbcseClock(raw, capture)

    def _build_segments(self, raw: list) -> None:
        self._row_bases = _ints([max(0, int(g.get("row_base", 0))) for g in raw])
        self._row_base_list = self._row_bases.tolist()
        self._cols = _ints([max(1, int(g["column_count"])) for g in raw])
        cds = [int(g.get("cds_column", 0)) for g in raw]
        self._first_uis = _ints([self._first_ui(int(b), int(g.get("start_ui", 0)) - c)
                                 for b, g, c in zip(self._row_bases, raw, cds)])
        self.segments = tuple(
            Segment(index=i, row_base=int(self._row_bases[i]), rows=self._rows(i),
                    columns=int(self._cols[i]), cds=cds[i], first_ui=int(self._first_uis[i]),
                    start_ui=int(g.get("start_ui", 0)),
                    start_sample=int(self.row_sync(int(self._row_bases[i]))))
            for i, g in enumerate(raw))

    # -- segments ----------------------------------------------------------------------------

    def segment_at_row(self, row: int) -> Segment:
        """The segment whose rows hold bus `row`: the last with row_base <= row (the first
        for a row before it)."""
        return self.segments[max(0, bisect.bisect_right(self._row_base_list, int(row)) - 1)]

    def segment_of(self, sample: int) -> Segment:
        """The segment whose rows hold the row of `sample`: a bisect of the segments' first
        samples, so a cursor query makes no row conversion."""
        k = bisect.bisect_right(self._segment_starts, int(sample)) - 1
        return self.segments[max(0, k)]

    @functools.cached_property
    def _segment_starts(self) -> list:
        """Each segment's first sample: the least int64 sample whose row (`row_of`, which
        rises with the sample) is at or past the segment's row_base; 2**63 when none is. It
        differs from the segment's `start_sample` for:
        - segment 0, whose first sample is -2**63 (every sample before the first row is in
          it, which `segment_of`'s `max(0, k)` also gives);
        - a forwarded-clock segment whose first UI lies past the clock edges, though it
          counts rows;
        - a segment holding no row (a row_base shared with the next segment, or past the
          decode's rows), which has a `start_sample` but holds no sample."""
        starts = []
        for g in self.segments:
            lo, hi = -2 ** 63, 2 ** 63
            while lo < hi:
                mid = (lo + hi) // 2
                if int(self.row_of(mid)) >= g.row_base:
                    hi = mid
                else:
                    lo = mid + 1
            starts.append(lo)
        return starts

    def segment_after(self, seg: Segment) -> Optional[Segment]:
        """The segment that follows `seg`, or None for the last."""
        k = seg.index + 1
        return self.segments[k] if k < len(self.segments) else None

    def end_ui(self, seg: Segment) -> int:
        """The UI where `seg`'s UIs end: the next segment's first UI, at most the UI count."""
        nxt = self.segment_after(seg)
        return min(nxt.first_ui, self.total_uis) if nxt is not None else self.total_uis

    # -- rows ----------------------------------------------------------------------------------

    def row_of(self, samples, *, closing: bool = False):
        """The bus row holding each sample. A sample on a row's opening edge belongs to the row
        it opens; with `closing`, a forwarded clock's edge belongs to the UI it closes (where
        that UI's bit is latched), so the last column's bit stays in its row."""
        return self.row_of_ui(self.ui_of(samples, closing=closing))

    def rows_in(self, lo, hi) -> range:
        """The rows whose opening sample (`row_sync`) lies in [lo, hi)."""
        lo, hi = window_bound(lo), window_bound(hi)
        first, end = self.rows.start, self.rows.stop
        r0, r1 = (self._first_row_at(b, first, end) for b in (lo, hi))
        return range(r0, max(r0, r1))

    def _first_row_at(self, bound: int, first: int, end: int) -> int:
        """The first row in [first, end) whose row_sync is at or past `bound`, else `end`."""
        if bound <= 0 or first >= end:
            return first
        row = max(first, min(int(self.row_of(min(bound, 2 ** 63 - 1))), end - 1))
        while row < end and int(self.row_sync(row)) < bound:
            row += 1
        return row

    def ui_of_row(self, rows, column: int = 0):
        """The decoder's UI of each row's `column`."""
        r = _ints(rows)
        k = np.clip(np.searchsorted(self._row_bases, r, side="right") - 1, 0, None)
        return _out(self._ui_of_row(r, k) + int(column), rows)

    def row_of_ui(self, uis):
        """The bus row holding each UI."""
        u = _ints(uis)
        k = np.clip(np.searchsorted(self._first_uis, u, side="right") - 1, 0, None)
        return _out(self._row_of_ui(u, k), uis)

    # -- per-PHY ------------------------------------------------------------------------------

    @abc.abstractmethod
    def ui_of(self, samples, *, closing: bool = False):
        """The UI holding each sample: UI 0 before the first, the last UI past the end. With
        `closing`, a sample on a forwarded clock's edge is in the UI that edge closes; a
        recovered clock reads every sample alike."""

    @abc.abstractmethod
    def first_sample_of_ui(self, uis):
        """The sample each UI opens at (0 for UI 0); for the UI count, the sample the last UI
        closes at."""

    @abc.abstractmethod
    def row_sync(self, rows):
        """The sample each row opens at, its Row Sync Point."""

    @abc.abstractmethod
    def uis_covering(self, lo, hi) -> Tuple[int, int]:
        """[u0, u1): exactly the UIs whose bit the decoder reads at a sample in [lo, hi)."""

    @abc.abstractmethod
    def transitions(self, seg: Segment, row_a: int, row_b: int) -> Tuple[np.ndarray, np.ndarray]:
        """(row, column) of each UI in `seg`'s rows [row_a, row_b) whose data level differs
        from the previous UI's."""

    @abc.abstractmethod
    def ui_widths(self, seg: Segment) -> np.ndarray:
        """The width in samples of `seg`'s UIs as the clock measures them, as a new array:
        on a forwarded clock the interval ce[u] - ce[u-1] of each UI u from the segment's
        first (UI 1 at the least) to `end_ui`, on a recovered clock each row's recovered UI."""

    @property
    @abc.abstractmethod
    def rows(self) -> range:
        """The rows that open at a sample of the capture."""

    @abc.abstractmethod
    def _first_ui(self, base: int, first: int) -> int:
        """The first UI of the segment whose rows start at `base`, the decoder giving `first`."""

    @abc.abstractmethod
    def _rows(self, i: int) -> int:
        """The number of rows segment `i` holds."""

    @abc.abstractmethod
    def _ui_of_row(self, rows: np.ndarray, k: np.ndarray) -> np.ndarray:
        """The Column-0 UI of each row, `k` the index of its segment."""

    @abc.abstractmethod
    def _row_of_ui(self, uis: np.ndarray, k: np.ndarray) -> np.ndarray:
        """The row holding each UI, `k` the index of its segment."""


class FbcseClock(RowClock):
    """A forwarded clock: UI u is [ce[u-1], ce[u]) and its bit is latched at ce[u]; rows run
    `columns` UIs from each segment's first UI. A segment holds the rows up to the next
    segment's row_base, the decoder's numbering; its UIs past them (a restart's bring-up)
    are in its last row, and UIs before its first row in that row."""

    def __init__(self, raw: list, capture):
        self._ce = capture.edges("clock")
        self._de = capture.edges("data")
        self.total_uis = int(self._ce.size)
        self._build_segments(raw)
        self._row_counts = _ints([g.rows for g in self.segments])

    def _first_ui(self, _base: int, first: int) -> int:
        return first

    def _rows(self, i: int) -> int:
        if i + 1 < self._row_bases.size:
            return max(0, int(self._row_bases[i + 1] - self._row_bases[i]))
        return max(0, -(-(self.total_uis - int(self._first_uis[i])) // int(self._cols[i])))

    def ui_of(self, samples, *, closing: bool = False):
        u = searchsorted(self._ce, _ints(samples), side="left" if closing else "right")
        return _out(np.minimum(np.asarray(u, dtype=np.int64), max(0, self.total_uis - 1)),
                    samples)

    def first_sample_of_ui(self, uis):
        u = _ints(uis)
        if self._ce.size == 0:
            return _out(np.zeros_like(u), uis)
        s = np.where(u <= 0, 0, self._ce[np.clip(u - 1, 0, self._ce.size - 1)])
        return _out(s.astype(np.int64), uis)

    def row_sync(self, rows):
        return self.first_sample_of_ui(self.ui_of_row(rows))

    def uis_covering(self, lo, hi) -> Tuple[int, int]:
        u0 = int(searchsorted(self._ce, window_bound(lo), side="left"))
        return u0, max(u0, int(searchsorted(self._ce, window_bound(hi), side="left")))

    def transitions(self, seg, row_a, row_b):
        empty = (np.zeros(0, np.int64), np.zeros(0, np.int64))
        origin = int(self.ui_of_row(row_a))
        lo = max(1, origin)
        hi = min(self.end_ui(seg), origin + (row_b - row_a) * seg.columns, self.total_uis)
        if hi <= lo:
            return empty
        d0 = int(searchsorted(self._de, int(self._ce[lo - 1]), side="left"))
        d1 = int(searchsorted(self._de, int(self._ce[hi - 1]), side="left"))
        ui = np.asarray(searchsorted(self._ce, self._de[d0:d1], side="right"), dtype=np.int64)
        ui = np.unique(ui[(ui >= lo) & (ui < hi)])
        return row_a + (ui - origin) // seg.columns, (ui - origin) % seg.columns

    def ui_widths(self, seg):
        u0, u1 = max(1, seg.first_ui), min(self.end_ui(seg), int(self._ce.size))
        return np.diff(self._ce[u0 - 1:max(u0 - 1, u1)])

    @property
    def rows(self) -> range:
        first, last = self.segments[0], self.segments[-1]
        return range(first.row_base + int(first.first_ui < 1), last.row_base + last.rows)

    def _ui_of_row(self, rows, k):
        return self._first_uis[k] + (rows - self._row_bases[k]) * self._cols[k]

    def _row_of_ui(self, uis, k):
        row = self._row_bases[k] + (uis - self._first_uis[k]) // self._cols[k]
        last = self._row_bases[k] + np.maximum(self._row_counts[k], 1) - 1
        return np.clip(row, self._row_bases[k], last)


class DlvClock(RowClock):
    """A recovered clock, read from the DLV source's row log, whose rows that hold a UI are
    the decode's rows. Row n holds first_ui[n+1] - first_ui[n] UIs and the last row the rest
    of the decoder's UIs; UI c of
    row n spans [row_sync[n] + c*w[n], row_sync[n] + (c+1)*w[n]), its last UI reaching to the
    next row's sync, and the samples before row 0 are UI 0."""

    def __init__(self, raw: list, row_log, capture):
        self.total_uis = int(row_log.ui_count)
        fu = np.asarray(row_log.first_ui, dtype=np.int64)
        held = int(np.searchsorted(fu, self.total_uis, side="left"))   # rows that hold a UI
        self._rs = np.asarray(row_log.row_sync, dtype=np.int64)[:held]
        self._fu = fu[:held]
        self._w = np.asarray(row_log.ui_samples, dtype=np.float64)[:held]
        self._wire = capture
        self._count = np.diff(np.append(self._fu, self.total_uis))
        self._build_segments(raw)

    def _first_ui(self, base: int, first: int) -> int:
        return int(self._fu[min(base, self._fu.size - 1)]) if self._fu.size else first

    def _rows(self, i: int) -> int:
        n = int(self._rs.size)
        end = int(self._row_bases[i + 1]) if i + 1 < self._row_bases.size else n
        return max(0, min(end, n) - int(self._row_bases[i]))

    def ui_of(self, samples, *, closing: bool = False):
        s = _ints(samples)
        if self._rs.size == 0:
            return _out(np.zeros_like(s), samples)
        n = np.searchsorted(self._rs, s, side="right") - 1
        k = np.clip(n, 0, None)
        c = np.floor((s - self._rs[k]) / self._w[k]).astype(np.int64)
        c = np.clip(c, 0, np.maximum(self._count[k] - 1, 0))
        u = np.where(n < 0, 0, self._fu[k] + c)
        return _out(np.minimum(u, max(0, self.total_uis - 1)), samples)

    def row_of(self, samples, *, closing: bool = False):
        s = _ints(samples)
        if self._rs.size == 0:
            return _out(np.zeros_like(s), samples)
        return _out(np.maximum(np.searchsorted(self._rs, s, side="right") - 1, 0), samples)

    def first_sample_of_ui(self, uis):
        u = _ints(uis)
        if self._rs.size == 0:
            return _out(np.zeros_like(u), uis)
        n = np.clip(np.searchsorted(self._fu, u, side="right") - 1, 0, None)
        c = u - self._fu[n]
        s = np.where(c <= 0, self._rs[n], np.ceil(self._rs[n] + c * self._w[n])).astype(np.int64)
        s = np.where(u <= 0, 0, s)
        # The closed form is exact up to rounding: step to where ui_of first reaches u. Past
        # the last UI it is where the last row's UIs end.
        inside = u < self.total_uis
        s = s + (inside & (self._ui_of_array(s) < u))
        back = inside & (s > 0) & (self._ui_of_array(s - 1) >= u)
        return _out(s - back, uis)

    def _ui_of_array(self, s: np.ndarray) -> np.ndarray:
        return np.asarray(self.ui_of(np.atleast_1d(s)), dtype=np.int64).reshape(np.shape(s))

    def row_sync(self, rows):
        r = _ints(rows)
        if self._rs.size == 0:
            return _out(np.zeros_like(r), rows)
        return _out(self._rs[np.clip(r, 0, self._rs.size - 1)], rows)

    def _sample_point(self, uis) -> np.ndarray:
        """The sample the decoder reads each UI's bit at."""
        u = _ints(uis)
        n = np.clip(np.searchsorted(self._fu, u, side="right") - 1, 0, None)
        return np.floor(self._rs[n] + (u - self._fu[n] + 0.5) * self._w[n] + 0.5).astype(np.int64)

    def uis_covering(self, lo, hi) -> Tuple[int, int]:
        lo, hi = window_bound(lo), window_bound(hi)
        if hi <= lo or self.total_uis == 0 or self._rs.size == 0:
            return 0, 0
        u0 = self._first_read_at(lo)
        return u0, max(u0, self._first_read_at(hi))

    def _first_read_at(self, bound: int) -> int:
        """The first UI whose sample point is at or past `bound` (the UI count when none):
        the sample points rise with the UI, and one may lie in the next UI's span."""
        u = int(self.ui_of(min(max(bound, 0), 2 ** 63 - 1)))
        while u > 0 and int(self._sample_point(u - 1)) >= bound:
            u -= 1
        while u < self.total_uis and int(self._sample_point(u)) < bound:
            u += 1
        return u

    def transitions(self, seg, row_a, row_b):
        """A DP-wire transition opens the UI nearest it: column round((edge - row_sync) / w)
        of the row whose sync is the last at or before it, modulo the row's columns."""
        empty = (np.zeros(0, np.int64), np.zeros(0, np.int64))
        row_b = min(int(row_b), int(self._rs.size))
        if row_a < 0 or row_a >= row_b:
            return empty
        lo = int(self._rs[row_a])
        hi = int(self._rs[row_b]) if row_b < self._rs.size else \
            int(math.ceil(self._rs[-1] + self._count[-1] * self._w[-1]))
        e = self._wire.window("clock", lo, hi)
        if e.size == 0:
            return empty
        k = np.searchsorted(self._rs, e, side="right") - 1
        return k, np.rint((e - self._rs[k]) / self._w[k]).astype(np.int64) % seg.columns

    def ui_widths(self, seg):
        return self._w[seg.row_base:seg.row_base + seg.rows].copy()

    @property
    def rows(self) -> range:
        return range(int(self._rs.size))

    def _ui_of_row(self, rows, k):
        if self._fu.size == 0:
            return np.zeros_like(rows)
        return self._fu[np.clip(rows, 0, self._fu.size - 1)]

    def _row_of_ui(self, uis, k):
        if self._fu.size == 0:
            return np.zeros_like(uis)
        return np.clip(np.searchsorted(self._fu, uis, side="right") - 1, 0, None)
