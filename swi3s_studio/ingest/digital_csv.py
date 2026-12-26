"""Reader for a Saleae Logic 2 **digital CSV** export.

Logic 2 (Export → CSV, digital) writes a header row ``Time [s], Channel 0,
Channel 1, …`` then one row per sample-or-transition: an absolute time in seconds
and a 0/1 per channel. We turn two chosen channels (clock, data) into edge
(transition) arrays and read the sample rate with `timebase.infer_rate` over three lines:
the rows where the clock changes, those where the data changes (a row where both change is
in both), and every other row, which merges the unchosen columns, so a column skewed against
the others is weighed with them. The Time column's precision is its print format, classified
over every cell (`timebase.TimeCells`).

The first row is the header and must not start with a number. Its first cell may name
the Time unit in brackets (``Time [ms]``; see `_TIME_UNITS`), the unit the times are read
in. A byte-order mark before the first cell is not part of it. A row is one line of at most
`MAX_LINE_CHARS` characters, and a line whose double quotes do not all open and close a cell
is read with them removed (`_data_lines`).
"""
from __future__ import annotations

import csv
import re
from fractions import Fraction
from operator import itemgetter
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .. import import_notes
from ..untrusted import quoted
from .capture import Capture, hold_edges
from .timebase import (
    MAX_LINE_CHARS,
    Declared,
    RateReading,
    TimeCells,
    TimeRangeError,
    check_rate,
    infer_rate,
    rate_bytes,
    repeats,
    require_distinct,
    same_sample_note,
    text_csv,
)

# Cell texts read as level 1; any other cell is level 0.
_TRUE = ("1", "1.0", "True")


def _trim_header(header: List[str]) -> List[str]:
    """`header` without its trailing empty cells (a row ending in a comma)."""
    n = len(header)
    while n > 1 and not header[n - 1].strip():
        n -= 1
    return header[:n]


# The first row of a capture CSV is at most `MAX_LINE_CHARS` characters and this many
# cells. A longer first row (a file with no line breaks, or text that is not a capture
# export) is refused before it is split into cells.
_MAX_HEADER_CELLS = 1024


def _is_number(cell: str) -> bool:
    """True when `cell` reads as a finite number."""
    try:
        return bool(np.isfinite(float(cell)))
    except ValueError:
        return False


def _header_row(f, path: str) -> Optional[List[str]]:
    """The first row of the open file `f`, read as one bounded line, or None for an empty
    file. ValueError when the row is longer than `MAX_LINE_CHARS`, has more than
    `_MAX_HEADER_CELLS` cells, or starts with a number (a file with no header row: its first
    data row would be read as column names). The rows after it are read from `f`."""
    line = f.readline(MAX_LINE_CHARS + 2)
    if len(line.rstrip("\r\n")) > MAX_LINE_CHARS:
        raise ValueError(f"{path}: not a capture CSV (the first row is longer than "
                         f"{MAX_LINE_CHARS:,} characters)")
    if not line:
        return None
    row = next(csv.reader([line]), [])
    if len(row) > _MAX_HEADER_CELLS:
        raise ValueError(f"{path}: not a capture CSV (the first row has {len(row):,} "
                         f"columns; at most {_MAX_HEADER_CELLS:,} are read)")
    if row and _is_number(row[0]):
        raise ValueError(f"{path}: not a capture CSV (the first row starts with the number "
                         f"{row[0].strip()!r}; the file needs a header row naming its columns)")
    return row


# Time units a header cell such as ``Time [ms]`` may name, in seconds.
_TIME_UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6,
               "ns": 1e-9, "ps": 1e-12}


def time_unit(header: List[str]) -> Tuple[float, str]:
    """(seconds per Time-column unit, the unit text when it is not recognised). The unit
    is the bracketed text of the first header cell; a header without one is in seconds."""
    m = re.search(r"\[([^\]]*)\]", header[0]) if header else None
    if m is None:
        return 1.0, ""
    unit = m.group(1).strip()
    scale = _TIME_UNITS.get(unit.lower())
    return (scale, "") if scale is not None else (1.0, unit)


def _quotes_balanced(line: str) -> bool:
    """True when every double quote of `line` opens or closes a whole cell, so that
    `csv` reads the line as one row and no cell stays open at its end."""
    try:
        for _ in csv.reader([line], strict=True):
            pass
    except csv.Error:
        return False
    return True


def _data_lines(f, path: str, notes: Optional["_RowNotes"] = None):
    """The lines of open file `f` after its header, for `csv.reader`, each read as one
    bounded line: a line longer than `MAX_LINE_CHARS` raises ValueError naming `path`. A row
    is one line: a line holding an odd number of double quotes, or one that `csv` reads
    strictly as a cell left open or text after a closing quote, has them removed, so no
    quote can join the lines after it into one cell; a cell quoted whole is kept. With
    `notes`, those lines are counted there (line numbers count the header as line 1)."""
    n = 1
    while True:
        line = f.readline(MAX_LINE_CHARS + 2)
        if not line:
            return
        n += 1
        if len(line.rstrip("\r\n")) > MAX_LINE_CHARS:
            raise ValueError(f"{path}: not a capture CSV (line {n:,} is longer than "
                             f"{MAX_LINE_CHARS:,} characters)")
        if '"' in line and (line.count('"') & 1 or not _quotes_balanced(line)):
            if notes is not None:
                if not notes.quoted[0]:
                    notes.quoted[1] = n
                notes.quoted[0] += 1
            line = line.replace('"', "")
        yield line


@text_csv
def read_header(path: str) -> List[str]:
    """The header row, `Time` then one name per channel column; trailing empty cells
    (a header row ending in a comma) name no column and are dropped. ValueError for an
    empty file or a first row that is not a header (`_header_row`)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        row = _header_row(f, path)
    if row is None:
        raise ValueError(f"{path}: the file is empty")
    return _trim_header(row)


# Rows per batch of `scan`: smaller than the loader's, since a probe keeps nothing per
# row and its peak is the batch (every cell a Python string).
_SCAN_CHUNK = 50_000

@text_csv
def scan(path: str, max_rows: int = 2_000_000) -> Tuple[List[int], int]:
    """(transitions per channel column, inferred rate) from ONE pass over up to `max_rows`
    data rows, read in batches, so a pre-decode look at a large export costs one bounded
    read and a few MB. Counts are per channel column (index 0 == CSV column 1), the
    forwarded clock toggling every UI. The rate is `scan_reading`'s, or 0 when the rows give
    none. The columns are the header's (`read_header`). A level cell a row lacks keeps its
    column's level (`_Rows`). A line longer than `MAX_LINE_CHARS` raises ValueError
    (`_data_lines`)."""
    counts, reading = scan_reading(path, max_rows)
    return counts, reading.rate_hz if reading is not None else 0


@text_csv
def scan_reading(path: str, max_rows: int = 2_000_000
                 ) -> Tuple[List[int], Optional[RateReading]]:
    """`scan`'s counts and its rate reading (None when the rows give none): the reading
    `load_capture` makes with no typed rate, from the same lines (`_Rows`), over the rows
    read."""
    from itertools import islice
    with open(path, newline="", encoding="utf-8-sig") as f:
        header = _header_row(f, path)
        r = csv.reader(_data_lines(f, path))
        if not header or len(_trim_header(header)) < 2:
            return [], None
        scale = time_unit(header)[0]
        ncols = len(_trim_header(header)) - 1          # channel columns after Time
        rows = _Rows(ncols)
        cells = TimeCells()
        left = max_rows
        while left > 0:
            raw = list(islice(r, min(_SCAN_CHUNK, left)))
            if not raw:
                break
            left -= len(raw)
            batch = [row for row in raw if len(row) > 1]        # a time and a channel cell
            del raw
            if batch:
                t, ok = _times(batch, cells)
                rows.add(t, _levels(batch, ncols)[ok])
    try:
        return rows.counts, _infer(path, rows, cells, scale, None)
    except ValueError:                       # the times give no rate
        return rows.counts, None


def _unit(scale: float) -> Fraction:
    """The exact seconds per Time unit of a `time_unit` scale (a power of ten)."""
    return Fraction(repr(scale))



# Rows converted to arrays per batch. Big enough that the per-batch NumPy calls are
# amortised; the batch's Python-object working set (`_batch_bytes`) is a constant whatever
# the file's length.
_ROW_CHUNK = 200_000

# Peak bytes per row and channel column of `load_capture` on a time-ascending file, an
# upper bound, phase by phase:
# - reading: a row's time is on the line of each column whose level it changes, or on the
#   line of rows that change none (`_READ_BYTES_PER_ROW` per channel column);
# - joining: a line's per-batch arrays are joined into one, which copies that line once
#   (`_BYTES_PER_ROW` per channel column and one more);
# - converting: the lines but the chosen two are released; each chosen line is converted to
#   samples (`RateReading.samples`) and released, and its samples are held as the Capture's
#   checked edges (`hold_edges`, one copy) and released: at most three arrays of 8 per row
#   at once, the other chosen line or its held edges, this line or its samples, and the
#   copy (`_SAMPLE_BYTES_PER_ROW`).
_READ_BYTES_PER_ROW = 8
_BYTES_PER_ROW = 8
_SAMPLE_BYTES_PER_ROW = 24
# Peak bytes per row on a file whose rows are not in time order, an upper bound: it is read
# whole into arrays (the float64 time and an int8 level per channel column) and sorted (the
# int64 sort order and one sorted copy of the time, 16), then its lines are built as for an
# ascending file; each level array is held twice while it is joined and sorted.
_UNSORTED_BYTES_PER_ROW = 32
_UNSORTED_BYTES_PER_COLUMN = 10
# Python-object bytes per row of a batch, beyond the row's text: the row list with its
# GC header, the time cell's str header, and the batch's pointer lists. An upper bound,
# enforced by test_a_digital_csv_peaks_within_its_prediction. A one-character level cell
# is a cached str, so a cell costs its list pointer.
_ROW_OBJECT_BYTES = 200
_CELL_POINTER_BYTES = 8


def _batch_bytes(ncols: int, row_text_bytes: float) -> int:
    """Peak working set of one batch of `_ROW_CHUNK` rows of `ncols` cells each: the rows,
    and an int8 level per cell (`_levels`)."""
    per_row = _ROW_OBJECT_BYTES + ncols * (_CELL_POINTER_BYTES + 1) + row_text_bytes
    return int(_ROW_CHUNK * per_row)


def _row_text_bytes(sample_bytes: bytes) -> float:
    """Mean length of the data rows in `sample_bytes` (the header dropped), or 0."""
    lines = [ln.rstrip(b"\r\n") for ln in sample_bytes.splitlines(keepends=True)[1:]]
    lines = [ln for ln in lines if ln]
    return sum(len(ln) for ln in lines) / len(lines) if lines else 0.0


def predict_peak_bytes(rows: int, ncols: int, sample_bytes: bytes,
                       ascending: bool = True) -> int:
    """Predicted peak of `load_capture` on a file of `rows` data rows of `ncols` cells,
    `sample_bytes` being the head of the file: the larger of the peak while reading
    (a batch, the rows the rate is inferred from, and the edges so far) and the peak
    while joining the edge arrays.
    `ascending=False` prices a file whose rows are not in time order."""
    batch = (_batch_bytes(ncols, _row_text_bytes(sample_bytes))
             + rate_bytes(int(rows)))
    rows = int(rows)
    lines = max(1, ncols - 1)                       # the channel columns, each a line
    if not ascending:
        return rows * (_UNSORTED_BYTES_PER_ROW + ncols * _UNSORTED_BYTES_PER_COLUMN) + batch
    return max(rows * _READ_BYTES_PER_ROW * lines + batch,
               rows * _BYTES_PER_ROW * (lines + 1),
               rows * _SAMPLE_BYTES_PER_ROW)


class CsvTooLargeError(MemoryError):
    """Opening this digital CSV is predicted to exhaust memory.

    Raised BEFORE the file is read, like the .sal guard. There is no windowed CSV
    path, so the remedies are a smaller export or more RAM.
    """

    def __init__(self, path: str, rows: int, predicted: int, budget: int):
        self.path = path
        self.rows = int(rows)
        self.predicted = int(predicted)
        self.budget = int(budget)
        MemoryError.__init__(
            self,
            f"{path}: about {rows:,} rows would need roughly "
            f"{predicted / 1e9:.1f} GB of arrays, but only {budget / 1e9:.1f} GB is "
            f"budgeted. Export a shorter capture (or fewer columns), free memory, or "
            f"pass max_bytes=0 to override.")


def predict_rows(path: str, sample_bytes: bytes) -> int:
    """Rows in the file, estimated from its size and the width of a sampled row.

    Divides the file size by the mean length, line end included, of the first few data
    rows. A line ends in LF, CRLF or a lone CR, as the reader accepts. Row width in a
    digital CSV export is near-constant (fixed-precision timestamps and single-digit levels), so
    this is accurate to a few percent.
    """
    import os
    size = os.path.getsize(path)
    lines = sample_bytes.splitlines(keepends=True)[1:]              # drop the header
    lines = [ln for ln in lines if ln.rstrip(b"\r\n")]
    if not lines:
        return 0
    mean = sum(len(ln) for ln in lines) / len(lines)
    return int(size / mean) if mean > 0 else 0


# Level cells read as written: anything else is read as 0 and reported.
_LEVELS = frozenset(_TRUE + ("0", "0.0", "False"))


class _RowNotes:
    """What one read of a digital CSV passed over, for its import warnings: rows too
    short for the chosen columns, rows whose time is not a number, and level cells
    that are not 0 or 1, each as [count, first line, first text]; rows with a
    non-blank cell past the header's `columns` and lines with an unmatched double quote
    (`_data_lines`), each as [count, first line]; and a Time-column unit that is not
    recognised. `columns` 0 turns the check for cells past the header off."""

    def __init__(self, columns: int = 0) -> None:
        self.columns = columns
        self.short: List[int] = [0, 0]
        self.extra: List[int] = [0, 0]
        self.quoted: List[int] = [0, 0]
        self.time_unit = ""
        self.bad_time: List[Any] = [0, 0, ""]
        self.bad_level: Dict[str, List[Any]] = {}
        self.unsorted = False

    def report(self, path: str) -> None:
        src = import_notes.source_name(path)
        if self.time_unit:
            import_notes.warn(src, f"the Time column's unit [{self.time_unit}] is not "
                                   f"recognised; the times are read as seconds")
        n, first = self.quoted
        if n:
            import_notes.warn(src, f"{n:,} line{'s' if n != 1 else ''} with an unmatched "
                                   f"double quote {'were' if n != 1 else 'was'} read with the "
                                   f"quote ignored (first at line {first:,})")
        n, first = self.short
        if n:
            import_notes.warn(src, f"{n:,} row{'s' if n != 1 else ''} too short for the "
                                   f"chosen columns {'were' if n != 1 else 'was'} skipped "
                                   f"(first at line {first:,})")
        n, first = self.extra
        if n:
            import_notes.warn(src, f"{n:,} row{'s' if n != 1 else ''} with cells past the "
                                   f"{self.columns} columns of the header: those cells are "
                                   f"ignored (first at line {first:,})")
        n, first, text = self.bad_time
        if n:
            import_notes.warn(src, f"{n:,} row{'s' if n != 1 else ''} with a time that is "
                                   f"not a finite number {'were' if n != 1 else 'was'} skipped "
                                   f"(first at line {first:,}: {quoted(text)})")
        for role, (n, first, text) in self.bad_level.items():
            import_notes.warn(src, f"{n:,} {role} cell{'s' if n != 1 else ''} not 0 or 1 "
                                   f"{'were' if n != 1 else 'was'} read as 0 (first at "
                                   f"line {first:,}: {quoted(text)})")
        if self.unsorted:
            import_notes.warn(src, "the rows are not in time order; they are sorted by time")


def _check_levels(batch: List[list], col: int, role: str, base: int,
                  lines: Optional[List[int]], notes: _RowNotes) -> None:
    """Count the cells of column `col` in `batch` that are not a 0/1 level."""
    vals = set(map(itemgetter(col), batch))
    if vals <= _LEVELS:
        return
    bad = {v for v in vals if v.strip() not in _LEVELS}
    if not bad:
        return
    rec = notes.bad_level.setdefault(role, [0, 0, ""])
    for k, row in enumerate(batch):
        if row[col] in bad:
            if not rec[0]:
                rec[1] = lines[k] if lines is not None else base + k
                rec[2] = row[col]
            rec[0] += 1


def _times(batch: List[list], cells: Optional[TimeCells] = None
           ) -> Tuple[np.ndarray, np.ndarray]:
    """(each row's time float64 in the Time column's unit, whether it is a finite number) of
    one batch; with `cells`, the finite cells' print format is added there."""
    tcol = [row[0] for row in batch]
    try:
        tt = np.asarray(tcol, dtype=np.float64)        # fast path: all numeric
    except ValueError:
        # Rare: a stray non-numeric time cell. Parse per row; the bad ones fail the filter.
        tt = np.full(len(tcol), np.nan, dtype=np.float64)
        for i, s in enumerate(tcol):
            try:
                tt[i] = float(s)
            except ValueError:
                pass
    ok = np.isfinite(tt)               # nan and +-inf are not times
    if cells is not None:
        cells.add(tcol if ok.all() else [c for c, keep in zip(tcol, ok.tolist()) if keep])
    return tt[ok] if not ok.all() else tt, ok


def _levels(batch: List[list], ncols: int) -> np.ndarray:
    """(rows, `ncols`) int8 levels of the channel cells of one batch, -1 for a cell a row
    lacks."""
    n = len(batch)
    out = np.empty((n, ncols), dtype=np.int8)
    full = all(len(row) > ncols for row in batch)
    for c in range(ncols):
        k = c + 1
        out[:, c] = (np.fromiter((row[k].strip() in _TRUE for row in batch),
                                 dtype=np.int8, count=n) if full else
                     np.fromiter(((row[k].strip() in _TRUE) if len(row) > k else -1
                                  for row in batch), dtype=np.int8, count=n))
    return out


def _convert(batch: List[list], ncols: int, clock_col: int, data_col: int,
             notes: Optional[_RowNotes] = None, base: int = 0,
             lines: Optional[List[int]] = None, cells: Optional[TimeCells] = None
             ) -> Tuple[np.ndarray, np.ndarray]:
    """(time float64 in the Time column's unit, the `_levels` of its `ncols` channel
    columns) of one batch of rows, dropping any row whose time cell is not a finite number;
    with `cells`, the kept time cells' print format is added there.

    With `notes`, the batch's unreadable clock and data cells are counted there; a row's
    line number is `lines[k]`, or `base + k` when `lines` is None.
    """
    if notes is not None:
        _check_levels(batch, clock_col, "clock", base, lines, notes)
        _check_levels(batch, data_col, "data", base, lines, notes)
    lv = _levels(batch, ncols)
    tt, ok = _times(batch, cells)
    if not ok.all():
        if notes is not None:
            bad = np.flatnonzero(~ok)
            k = int(bad[0])
            if not notes.bad_time[0]:
                notes.bad_time[1] = lines[k] if lines is not None else base + k
                notes.bad_time[2] = batch[k][0]
            notes.bad_time[0] += int(bad.size)
        lv = lv[ok]
    return tt, lv


def _batches(r, m: int, ncols: int, clock_col: int, data_col: int,
             notes: Optional[_RowNotes] = None, cells: Optional[TimeCells] = None):
    """Yield `_convert`ed batches of the rows left in reader `r` that have a cell at
    column `m`. A batch none of whose rows has a cell at `m` yields nothing; a batch whose
    time cells are all not numbers yields empty arrays, so the caller can tell a file
    with no usable rows from one with no numeric times. With `notes`, the skipped rows
    and the rows with cells past the header are counted there (line numbers count the
    header as line 1). With `cells`, the time cells' print format is added there."""
    # Read a batch with `list(islice(r, _ROW_CHUNK))` and filter it with a comprehension.
    from itertools import islice
    line = 2                           # the first data row's line
    while True:
        raw = list(islice(r, _ROW_CHUNK))
        if not raw:
            return
        base = line
        line += len(raw)
        batch = [row for row in raw if len(row) > m]
        lines = None
        if notes is not None and len(batch) != len(raw):
            lines = [base + k for k, row in enumerate(raw) if len(row) > m]
            short = [base + k for k, row in enumerate(raw)
                     if len(row) <= m and any(c.strip() for c in row)]
            if short:
                if not notes.short[0]:
                    notes.short[1] = short[0]
                notes.short[0] += len(short)
        if notes is not None and notes.columns:
            cols = notes.columns
            if max(map(len, raw)) > cols:
                for k, row in enumerate(raw):
                    if len(row) > cols and any(c.strip() for c in row[cols:]):
                        if not notes.extra[0]:
                            notes.extra[1] = base + k
                        notes.extra[0] += 1
        del raw
        if batch:
            out = _convert(batch, ncols, clock_col, data_col, notes, base, lines, cells)
            del batch                  # released before the next batch is read
            yield out


def _joined(parts: List[np.ndarray]) -> np.ndarray:
    """`parts` as one array; the list is emptied, so each part is released once copied."""
    if not parts:
        return np.zeros(0)
    if len(parts) == 1:
        return parts.pop()
    out = np.concatenate(parts)
    parts.clear()
    return out


class _Rows:
    """The rate reading's lines of a read, built a batch at a time from each row's time and
    its channel levels in time order: one line per channel column, the times of the rows that
    change its level, and one of the rows that change none (the first row changes none), so
    the lines are the same whatever columns are chosen; a chosen column's line is its edges.
    A level cell a row lacks keeps its column's level. Each column's changes are counted."""

    def __init__(self, ncols: int) -> None:
        self.counts = [0] * ncols
        self.last = np.full(ncols, -1, dtype=np.int8)     # each column's level so far
        self.initial = np.full(ncols, -1, dtype=np.int8)  # each column's first level
        self.parts: List[List[np.ndarray]] = [[] for _ in range(ncols + 1)]
        self.joined: Dict[str, np.ndarray] = {}
        self.first: Optional[float] = None
        self.rows = 0

    def add(self, t: np.ndarray, levels: np.ndarray) -> None:
        n = int(t.size)
        if not n:
            return
        if self.first is None:
            self.first = float(t[0])
        self.rows += n
        ncols = len(self.counts)
        rest = np.ones(n, dtype=bool)
        for c in range(ncols):
            lv = levels[:, c]
            gone = lv < 0
            if gone.any():                         # a lacked cell keeps the level before it
                at = np.where(gone, -1, np.arange(n))
                np.maximum.accumulate(at, out=at)
                lv = np.where(at >= 0, lv[np.maximum(at, 0)], self.last[c])
            if self.initial[c] < 0:
                known = np.flatnonzero(lv >= 0)
                if known.size:
                    self.initial[c] = lv[known[0]]
            change = np.empty(n, dtype=bool)
            change[0] = self.last[c] >= 0 and lv[0] >= 0 and lv[0] != self.last[c]
            change[1:] = (lv[1:] != lv[:-1]) & (lv[:-1] >= 0)
            self.last[c] = lv[-1]
            k = int(np.count_nonzero(change))
            self.counts[c] += k
            if k:
                self.parts[c].append(t[change])
                rest &= ~change
        if rest.any():
            self.parts[ncols].append(t[rest])

    def lines(self) -> Dict[str, np.ndarray]:
        """The lines as one array each, joined one at a time; the parts are released."""
        names = [f"column {c + 1}" for c in range(len(self.counts))] + ["rest"]
        self.joined = {name: _joined(p) for name, p in zip(names, self.parts)}
        return self.joined

    def level_lines(self) -> List[str]:
        """The lines whose consecutive times are changes of one level: the columns' lines."""
        return [f"column {c + 1}" for c in range(len(self.counts))]

    def keep_only(self, cols: Tuple[int, ...]) -> None:
        """Release every joined line but those of `cols`."""
        names = {f"column {c + 1}" for c in cols}
        self.joined = {k: v for k, v in self.joined.items() if k in names}

    def held_samples(self, col: int, reading: RateReading, name: str) -> np.ndarray:
        """Channel column `col`'s change times as samples of `reading`, held as checked edges
        (`hold_edges`, named `name`); the line is released once converted, and the unheld
        samples once held."""
        line = self.joined.pop(f"column {col + 1}")
        samples = reading.samples(line)
        del line
        return hold_edges(samples, name)


def _infer(path: str, rows: _Rows, cells: TimeCells, scale: float,
           rate: Optional[int]) -> RateReading:
    """The rate reading of a read: the rate typed, else the one `infer_rate` reads from its
    lines; sample 0 is the grid's sample nearest the first row. With no rate typed, when the
    first row is the only row that changes no level (the capture's start, no change) and the
    reading of every row is a guess, the rows but the first are read again: that reading,
    when it is no guess, is the one."""
    lines = rows.lines()
    if rows.first is None:
        raise ValueError(f"{path}: no times")
    prec = cells.precision(rows.first)

    def read(lines: Dict[str, np.ndarray]) -> RateReading:
        return infer_rate(lines, precision={k: prec for k in lines}, unit=_unit(scale),
                          source=path, levels=rows.level_lines(),
                          declared=[Declared(Fraction(rate), "typed")] if rate else ())

    reading = read(lines)
    rest = lines["rest"]
    if (not rate and reading.how == "guessed" and rest.size == 1
            and float(rest[0]) == rows.first
            and sum(int(v.size) for k, v in lines.items() if k != "rest") >= 2):
        again = read({**lines, "rest": rest[:0]})
        if again.how != "guessed":
            reading = again
    return reading.at(rows.first)


def _read_ascending(r, m: int, rows: _Rows, clock_col: int, data_col: int,
                    notes: Optional[_RowNotes] = None, cells: Optional[TimeCells] = None):
    """Read a time-ascending file into `rows`, one batch at a time: ``(numeric rows, any
    rows)``, or None at the first row earlier than the row before it."""
    t_last = -np.inf
    any_rows = False
    for t, lv in _batches(r, m, len(rows.counts), clock_col, data_col, notes, cells):
        any_rows = True
        if not t.size:
            continue
        if t[0] < t_last or (t.size > 1 and bool(np.any(t[1:] < t[:-1]))):
            return None
        t_last = float(t[-1])
        rows.add(t, lv)
    return rows.rows, any_rows


def _read_unsorted(r, m: int, rows: _Rows, clock_col: int, data_col: int,
                   notes: Optional[_RowNotes] = None, cells: Optional[TimeCells] = None):
    """Read a file whose rows are not in time order into `rows`: every row is read into
    arrays and sorted by time (stable), then added as for an ascending file. Same return
    shape as `_read_ascending`."""
    t_parts: List[np.ndarray] = []
    l_parts: List[np.ndarray] = []
    any_rows = False
    for t, lv in _batches(r, m, len(rows.counts), clock_col, data_col, notes, cells):
        any_rows = True
        t_parts.append(t)
        l_parts.append(lv)
    if not any_rows:
        return 0, False
    t = _joined(t_parts)
    order = np.argsort(t, kind="stable")
    t = t[order]
    lv = _joined(l_parts)[order]
    del order
    for i in range(0, t.size, _ROW_CHUNK):          # bounds the per-row temporaries
        rows.add(t[i:i + _ROW_CHUNK], lv[i:i + _ROW_CHUNK])
    return rows.rows, True


@text_csv
def load_capture(path: str, clock_col: int, data_col: int,
                 sample_rate_hz: Optional[int] = None,
                 max_bytes: Optional[int] = None) -> Capture:
    """Build a Capture from a digital CSV using the chosen clock/data columns
    (column indices into the CSV; column 0 is Time).

    Rows are read in batches of `_ROW_CHUNK`; each batch's times are kept on the rate
    reading's lines and the chosen columns' edges (`_Rows`) and its rows released, so the
    Python-object working set is bounded by `_ROW_CHUNK` and what grows with the file is
    those arrays: one time per row and changed column (`_BYTES_PER_ROW`). Logic captures start at a negative
    (pre-trigger) time, so sample 0 is the earliest timestamp. With no
    `sample_rate_hz` the rate is `timebase.infer_rate` over every row's time; with one,
    every time off its grid is counted. The reading's notes are import warnings.

    A file whose rows are not in time order is read a second time, whole, and sorted
    (the C++ TransitionSampleSource requires ascending edges); its peak is priced at
    `_UNSORTED_BYTES_PER_ROW` and checked again before that read.

    `max_bytes` follows the .sal convention: None/omitted uses the shared
    `memory_budget()`, a positive value overrides it, and 0 opts out of the check.
    The check compares `predict_peak_bytes` with the budget before the file is read.

    A `sample_rate_hz` below 1 Hz, above `timebase.MAX_RATE_HZ` or not a number raises
    ValueError, and so does an inferred rate above it. Transitions that the rate puts on
    the same sample as the one before (counting both channels) are reported in an import
    warning.

    A time too far from the first one to be a sample index (beyond 2**63 samples) raises
    ValueError naming the file; a time cell that is not finite is skipped with a warning.
    A file that is not UTF-8 text, is empty, or has no usable header row (`_header_row`)
    raises ValueError naming it, and so does a clock column that is also the data column.
    """
    if sample_rate_hz:
        check_rate(sample_rate_hz, path)
    try:
        return _load_capture(path, clock_col, data_col, sample_rate_hz, max_bytes)
    except TimeRangeError as e:
        raise ValueError(f"{path}: {e}") from None


def _load_capture(path: str, clock_col: int, data_col: int,
                  sample_rate_hz: Optional[int] = None,
                  max_bytes: Optional[int] = None) -> Capture:
    """The body of `load_capture`."""
    from .saleae_sal import memory_budget  # ONE definition of the budget

    with open(path, "rb") as fb:               # a raw sample, for the row-width estimate
        sample = fb.read(64 << 10)

    with open(path, newline="", encoding="utf-8-sig") as f:
        raw_header = _header_row(f, path)         # validate the chosen columns up front
        if raw_header is None:
            raise ValueError(f"{path}: the file is empty")
        header = _trim_header(raw_header)         # the columns the probe offers
        notes = _RowNotes(len(header))
        r = csv.reader(_data_lines(f, path, notes))
        scale, notes.time_unit = time_unit(header)
        for label, col in (("clock", clock_col), ("data", data_col)):
            if col < 1 or col >= len(header):
                raise ValueError(f"{path}: {label} column {col} is out of range "
                                 f"(file has {len(header)} columns; column 0 is Time)")
        require_distinct(path, clock_col, data_col, "column")
        m = max(clock_col, data_col)

        # PRE-FLIGHT, BEFORE READING. max_bytes == 0 is the documented opt-out, checked
        # here because memory_budget() has no value for "unlimited".
        rows_est = 0
        ncols = len(header)
        if max_bytes != 0:
            rows_est = predict_rows(path, sample)
            predicted = predict_peak_bytes(rows_est, ncols, sample)
            budget = memory_budget(max_bytes)
            if predicted > budget:
                raise CsvTooLargeError(path, rows_est, predicted, budget)
        keep = (clock_col - 1, data_col - 1)
        cells = TimeCells()
        rows = _Rows(ncols - 1)
        got = _read_ascending(r, m, rows, clock_col, data_col, notes, cells)

    if got is None:
        if max_bytes != 0:
            predicted = predict_peak_bytes(rows_est, ncols, sample, ascending=False)
            budget = memory_budget(max_bytes)
            if predicted > budget:
                raise CsvTooLargeError(path, rows_est, predicted, budget)
        with open(path, newline="", encoding="utf-8-sig") as f:
            _header_row(f, path)
            notes = _RowNotes(len(header))   # the second read covers every row
            notes.unsorted = True
            notes.time_unit = time_unit(header)[1]
            r = csv.reader(_data_lines(f, path, notes))
            cells = TimeCells()
            rows = _Rows(ncols - 1)
            got = _read_unsorted(r, m, rows, clock_col, data_col, notes, cells)

    n_rows, any_rows = got
    if not any_rows:
        n = notes.short[0]
        raise ValueError(f"{path}: not enough rows to form a capture" + (
            f" ({n:,} row{'s' if n != 1 else ''} too short for the chosen columns "
            f"{'were' if n != 1 else 'was'} skipped, the first at line {notes.short[1]:,})"
            if n else ""))
    if n_rows < 2:
        raise ValueError(f"{path}: not enough numeric rows to form a capture")
    notes.report(path)
    initial = (bool(rows.initial[keep[0]] == 1), bool(rows.initial[keep[1]] == 1))
    reading = _infer(path, rows, cells, scale, sample_rate_hz)
    rows.keep_only(keep)
    ce = rows.held_samples(keep[0], reading, f"{path}: clock_edges")
    de = rows.held_samples(keep[1], reading, f"{path}: data_edges")
    src = import_notes.source_name(path)
    for note in reading.notes:
        import_notes.warn(src, note)
    same = repeats(ce) + repeats(de)
    if same:
        import_notes.warn(src, same_sample_note(same, reading.rate_hz))
    return Capture(clock_edges=ce, data_edges=de, initial_clock=initial[0],
                   initial_data=initial[1], sample_rate_hz=reading.rate_hz, source=str(path),
                   rate_how=reading.how)
