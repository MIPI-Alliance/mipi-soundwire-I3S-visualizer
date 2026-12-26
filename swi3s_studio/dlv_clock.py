"""The PHY3 (DLV) recovered clock: the sample source a DLV decode reads, the partial-capture
detection that routes a capture to it, and the Row Sync Points one decode's virtual PLL
recovered.

`DlvClockAnalysis` is built per decode from that decode's capture, settings and sample
source, and caches what it derives; a new decode builds a new one. Each query is given the
decode's row clock, so the analysis holds no reference to a session. The module
functions configure a decode before it runs. Session holds one analysis per decode and
forwards its public names to it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional, Tuple

import numpy as np
import swi3score

from .ingest.capture import Capture
from .nputil import in_window

if TYPE_CHECKING:
    from .analysis.dlv_detect import ColumnPick
    from .row_clock import RowClock

# A recovered clock with more than this many missing Row-Sync edges is reported as unlocked:
# a handful of gaps is tolerable jitter, a sustained run means the virtual PLL lost the row
# cadence.
PLL_UNLOCK_MISSING_THRESHOLD = 5


class DlvClockAnalysis:
    """The Row Sync Points and missing opening edges of one decode. The Row Sync Points are
    those of the row clock each query is given (the decode's row_clock.DlvClock, read from
    the decoder's row log), one per bus row; this analysis only classifies each as present
    or missing on the wire. The first query's clock fills the caches, so every query of one
    analysis is given the same decode's clock. A decode that is not DLV (settings.dlv False)
    has none: empty arrays and a UI of 0.0."""

    def __init__(self, capture: Capture, settings, source) -> None:
        self.capture = capture
        self.source = source
        self.dlv = bool(settings.dlv)
        # (rsp, missing, ui) and the sorted Row Sync Points, computed on first use.
        self.rsp_cache: Optional[Tuple[np.ndarray, np.ndarray, float]] = None
        self.row_syncs_cache: Optional[np.ndarray] = None
        # (the rsp array of rsp_cache, its read-only uint64 copy) for recovered_clock.
        self.clock_cache: Optional[Tuple[np.ndarray, np.ndarray]] = None

    def rsp_analysis(self, clock: "RowClock") -> Tuple[np.ndarray, np.ndarray, float]:
        """(rsp, missing, ui), cached. `rsp` = the Row Sync Point of each bus row, entry k
        row k, from `clock`. `missing` = the subset with no DP-wire 0→1 edge within
        half that row's UI of it (at least one sample): the wire shows no opening edge where
        the decoder opened the row. `ui` = the source's recovered (operational) UI period.
        Empty / 0.0 for FBCSE."""
        if self.rsp_cache is not None:
            return self.rsp_cache
        ui_fn = getattr(self.source, "recovered_ui_samples", None)
        empty = np.zeros(0, dtype=np.int64)
        if not self.dlv or ui_fn is None:
            self.rsp_cache = (empty, empty, 0.0)
            return self.rsp_cache
        rows = np.arange(clock.rows.start, clock.rows.stop, dtype=np.int64)
        rsp = np.asarray(clock.row_sync(rows), dtype=np.int64).reshape(-1)
        col1 = np.asarray(clock.first_sample_of_ui(clock.ui_of_row(rows, 1)),
                          dtype=np.int64).reshape(-1)
        tol = np.maximum((col1 - rsp) / 2.0, 1.0)              # half the row's UI
        ce = self.capture.edges("clock")
        rising = ce[1 if bool(self.capture.initial_clock) else 0::2].astype(np.int64)
        present = np.zeros(rsp.size, dtype=bool)
        if rising.size:
            j = np.searchsorted(rising, rsp, side="left")
            for k in (np.clip(j - 1, 0, rising.size - 1), np.clip(j, 0, rising.size - 1)):
                present |= np.abs(rising[k] - rsp) <= tol
        self.rsp_cache = (rsp, rsp[~present], float(ui_fn()))
        return self.rsp_cache

    def recovered_clock(self, clock: "RowClock"):
        """(row_sync_samples uint64 ndarray, ui_samples float), or None when there is no
        recovered clock (FBCSE: the clock is forwarded).

        The row syncs are the row clock's Row Sync Points, where the decoder opens each row
        (the S0→S1 transition). The Raw view draws one clock cycle per column of each row,
        each cycle the row's period (to the next Row Sync Point) over its column count: it
        rises at the cycle's start and falls half a cycle later. That cycle is not the
        decoder's UI, which is the row log's recovered width for the row (row_clock.DlvClock),
        so a drawn falling edge lies near the decoder's sample point, not on it. `ui_samples`
        is the source's operational UI, one width for the whole capture, not a row's: a
        Safe-Lock row's UI is wider. Where the wire has no 0→1 edge at a Row Sync Point,
        `missing_rsp_samples` lists it. The array is read-only and the same on every call.
        """
        rsp, _missing, ui = self.rsp_analysis(clock)
        if ui <= 0.0:
            return None
        if self.clock_cache is None or self.clock_cache[0] is not rsp:
            held = rsp.astype(np.uint64)
            held.flags.writeable = False
            self.clock_cache = (rsp, held)
        return self.clock_cache[1], ui

    def recovered_row_syncs(self, clock: "RowClock") -> np.ndarray:
        """The Row Sync Points as a sorted int64 array, one per row, so entry k is bus row
        k (`clock`'s row_sync). Empty for FBCSE. Cached."""
        if self.row_syncs_cache is not None:
            return self.row_syncs_cache
        self.row_syncs_cache = np.asarray(self.rsp_analysis(clock)[0], dtype=np.int64)
        return self.row_syncs_cache

    def missing_rsp_samples(self, clock: "RowClock", lo_sample: int, hi_sample: int,
                            max_marks: int = 4000) -> np.ndarray:
        """Row Sync Points in [lo, hi) whose opening 0→1 (S0→S1) edge is missing on the
        wire, at the expected edge position, as uint64. Empty for FBCSE, and when more than
        `max_marks` fall in the window."""
        _on, missing, _ui = self.rsp_analysis(clock)
        if missing.size == 0:
            return np.zeros(0, dtype=np.uint64)
        sel = in_window(missing, lo_sample, hi_sample)
        if sel.size == 0 or sel.size > max_marks:
            return np.zeros(0, dtype=np.uint64)
        return np.ascontiguousarray(sel.astype(np.uint64))

    def missing_rsp_count(self, clock: "RowClock") -> int:
        """Row Sync Points whose opening 0→1 edge is missing (0 for FBCSE)."""
        return int(self.rsp_analysis(clock)[1].size)

    def pll_unlocked(self, clock: "RowClock") -> bool:
        """True when a DLV decode has more than PLL_UNLOCK_MISSING_THRESHOLD missing
        Row-Sync edges."""
        return self.dlv and self.missing_rsp_count(clock) > PLL_UNLOCK_MISSING_THRESHOLD


def make_dlv_source(capture: Capture, audio_start: int, columns: int):
    """A fresh DlvSampleSource over the DP wire (the capture's checked clock edges) from
    `audio_start`, so the virtual PLL locks to the DLV Row-Sync edges rather than the
    single-ended cold-start link-control pulses. The source views the run of checked edges
    from `audio_start` (Capture.checked_edges). The DLL's free-running UI is seeded from
    `columns` (row period = sample rate / DLV_ROW_RATE_HZ; UI = row period / columns), so it
    locks to the once-per-row reference."""
    from .analysis import dlv_detect
    ce, _data = capture.checked_edges()
    n_before = int(np.searchsorted(ce, np.uint64(audio_start), side="left"))
    init_dp = bool(capture.initial_clock) ^ (n_before % 2 == 1)
    seed = columns if 2 <= columns <= 32 else 2    # the source's own reading of a bad count
    nominal_ui = float(capture.sample_rate_hz) / (dlv_detect.DLV_ROW_RATE_HZ * seed)
    return swi3score.DlvSampleSource(ce[n_before:], init_dp, int(capture.sample_rate_hz),
                                     columns, nominal_ui)


def configure_dlv(settings, columns: int) -> int:
    """Set `settings` for a DLV decode at `columns` columns: the recovered-clock path, and
    the CDS read at CDS_HorizontalStart's PHY3 reset value. Returns that CDS column."""
    from .analysis.dlv_detect import DLV_CDS_COLUMN
    settings.dlv = True
    settings.cds_horizontal_start = DLV_CDS_COLUMN
    settings.forced_column_count = columns
    return DLV_CDS_COLUMN


def oriented(capture: Capture, swapped: bool, label: Callable[[], str]) -> Capture:
    """`capture` with DP on its clock channel, where every DLV source reads it: its channels
    exchanged when `swapped` (DP on the data channel), which is reported under `label()`."""
    if not swapped:
        return capture
    from . import import_notes
    import_notes.warn(label(), "the differential pair's two channels are swapped (DN on the "
                               "clock channel); they are read the other way round")
    return capture.exchanged()


def detect_partial_dlv(capture: Capture, label: Callable[[], str], lo: int = 0,
                       hi: Optional[int] = None, inverted: Optional[bool] = None
                       ) -> Optional[Tuple[Capture, "ColumnPick"]]:
    """(capture, pick) for a DLV capture joined mid-stream whose family the stretch [lo, hi)
    measured (`dlv_detect.capture_family`): the column count and polarity picked there
    (`dlv_detect.detect_columns`; `inverted` when a start pulse fixed the polarity), and
    `capture` whole, oriented by the pick (`oriented`). None when the pair is sampled too
    slowly to decode as PHY3, which is reported under `label()`."""
    from . import import_notes
    from .analysis import dlv_detect
    if dlv_detect.rate_too_low(capture.sample_rate_hz):
        import_notes.warn(label(),
                          f"the two channels form a differential pair, but at "
                          f"{int(capture.sample_rate_hz):,} Hz a DLV UI spans under "
                          f"{dlv_detect.MIN_UI_SAMPLES:g} sample; it is not decoded as PHY3")
        return None
    pick = dlv_detect.detect_columns(capture, lo, hi, inverted=inverted)
    return oriented(capture, pick.inverted, label), pick
