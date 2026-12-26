"""Each capture's PHY family, and the column count of a DLV (PHY3) capture joined mid-stream.

RULE (:func:`capture_family`): a capture's PHY family is decided on its first audio stretch
holding at least PAIR_MIN_EDGES edges. Audio stretches run from the capture's start or a
bring-up's audio start to the next bring-up's clock stop or the capture's end
(`link_control.decode_link_controls`). The name wins when the bring-up that opens that stretch
names a PHY, because PHY selection is on the wire (spec §5.1.2). Otherwise the family is
measured: the stretch is a DLV pair when every edge of each line in it but PAIR_TOL of them, or
PAIR_SLACK_EDGES where that is more, has an edge of the other line within max(1 sample, 1/8 of
the median edge spacing), and the two
lines' levels are opposite just after its first matched edge (:func:`is_pair`). With no such
stretch the family is FBCSE. DP is the line high in any start pulse; with none, it is the
orientation whose decode reads CRC-valid commands.

The recovered-clock front-end (``DlvSampleSource``) locks to the once-per-row Sync edges
regardless of the column count. The column count at a mid-stream join is native's scoring
rule (`CColumnDetector.h`) over single counts (:class:`ColumnPick`): each Safe-Lock width
is decoded and the one with the most CRC-valid commands, at least two, is kept
(:func:`detect_columns`).

"""
from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple, Optional, Tuple

import numpy as np
import swi3score

from ..ingest.capture import Capture
from ..ingest.transitions import DLV_ROW_RATE_HZ
from ..nputil import searchsorted as _ss
from .link_control import PHY_SAFE_LOCK_COLUMNS, LinkControlResult, _level_at, decode_link_controls

# The DLV row reference rate is constant (§ recovered-clock): 3.072 MRows/s. It is defined
# once, in ingest.transitions (DLV_ROW_RATE_HZ), and shared with the demo builder.

# The recovered clock samples each UI at its middle and needs at least this many samples
# per UI (DlvSampleSource's kMinUiSamples, swi3score.dlv_min_ui_samples); a candidate
# width with fewer is not decoded.
MIN_UI_SAMPLES = 1.0
# PHY3 CDS_HorizontalStart's reset value, the column the CDS is read at until a commit moves
# it: the core's kDlvCdsColumn (swi3score.dlv_cds_column).
DLV_CDS_COLUMN = 2
# Candidate column widths (2/4 = Safe-Lock, 16 = operational).
_CANDIDATE_COLUMNS = (2, 4, 8, 16)
# The fewest edges an audio stretch holds for it to decide the capture's family: fewer hold no
# command to frame (a command spans more than 64 UIs at every column count).
PAIR_MIN_EDGES = 64
# The fraction of a line's edges a DLV pair may leave without a partner on the other line, and
# the edges it may leave in any stretch: the stop that ends a stretch takes the pair to Idle
# (both lines low), which moves one line alone.
PAIR_TOL = 0.005
PAIR_SLACK_EDGES = 2
# Edges matched at a time by the pair test (bounded scratch memory).
_PAIR_CHUNK = 1 << 22


def _matched(a: np.ndarray, b: np.ndarray, tol: int) -> np.ndarray:
    """For each edge of `a`, whether `b` has an edge within `tol` samples of it."""
    out = []
    for lo in range(0, int(a.size), _PAIR_CHUNK):
        x = a[lo:lo + _PAIR_CHUNK]
        j = np.clip(_ss(b, x, side="left"), 1, b.size - 1)
        near = np.minimum(np.abs(b[j] - x), np.abs(x - b[j - 1]))
        out.append(near <= tol if b.size > 1 else np.abs(b[0] - x) <= tol)
    return np.concatenate(out) if out else np.zeros(0, dtype=bool)


def _slack(n: int) -> float:
    """The edges of `n` a DLV pair may leave without a partner."""
    return max(float(PAIR_SLACK_EDGES), PAIR_TOL * n)


def _agreement(capture: Capture, lo: int, hi: Optional[int]) -> Optional[tuple]:
    """(clock edges, data edges, tolerance, agreement, the first matched clock edge's index)
    of [lo, hi), or None when a line holds under two edges or the edge counts are further
    apart than a pair allows. The agreement is the smaller of the two lines' fractions of
    edges that have an edge of the other line within the tolerance, max(1 sample, 1/8 of the
    median spacing of the first 2**16 clock edges)."""
    end = (1 << 62) if hi is None else int(hi)
    ce, de = capture.window("clock", lo, end), capture.window("data", lo, end)
    if ce.size < 2 or de.size < 2 or abs(int(ce.size) - int(de.size)) > _slack(
            max(ce.size, de.size)):
        return None
    tol = max(1, int(np.median(np.diff(ce[:1 << 16]))) // 8)
    from_clock = _matched(ce, de, tol)
    agree = float(min(from_clock.mean(), _matched(de, ce, tol).mean()))
    return ce, de, tol, agree, int(np.argmax(from_clock))


def is_pair(capture: Capture, lo: int = 0, hi: Optional[int] = None) -> bool:
    """Whether [lo, hi) of `capture` is a DLV pair (module header): its edges match in time
    (:func:`_agreement`) and its levels are opposite just after the first matched edge,
    which rejects one signal recorded on both channels."""
    got = _agreement(capture, lo, hi)
    if got is None:
        return False
    ce, de, tol, agree, k = got
    n = max(ce.size, de.size)
    if agree < 1.0 - _slack(n) / n:
        return False
    partner = de[min(int(_ss(de, int(ce[k]) - tol, side="left")), de.size - 1)]
    at = max(int(ce[k]), int(partner))
    return _level_at(capture.edges("clock"), capture.initial_clock, at) != \
        _level_at(capture.edges("data"), capture.initial_data, at)


@dataclass(frozen=True)
class Family:
    """A capture's PHY family: `kind` "FBCSE" or "DLV", `basis` "named" (by a bring-up),
    "measured" (by the pair test) or "default" (no stretch decides), and `stretch`, the
    [lo, hi) samples that decided it (hi None: the capture's end)."""
    kind: str
    basis: str
    stretch: Tuple[int, Optional[int]]


def capture_family(capture: Capture, bringups=None) -> Family:
    """The capture's PHY family (module header). `bringups` is decode_link_controls' list,
    the first included, as the caller has validated it; by default it is decoded."""
    if bringups is None:
        bringups = decode_link_controls(capture)
    ce = capture.edges("clock")
    first = bringups[0]
    lo = 0 if first.sequence == "none" else first.audio_start_sample
    opener: Optional[LinkControlResult] = None if first.sequence == "none" else first
    for nxt in [*bringups[1:], None]:
        hi = None if nxt is None else (int(nxt.clock_stop_sample) + 1
                                       if nxt.clock_stop_sample is not None else
                                       int(nxt.audio_start_sample or 0))
        if lo is not None and int(_ss(ce, (1 << 62) if hi is None else hi, side="left")) \
                - int(_ss(ce, lo, side="left")) >= PAIR_MIN_EDGES:
            if opener is not None and opener.phy_name:
                return Family("DLV" if opener.phy_name == "PHY3" else "FBCSE", "named",
                              (int(lo), hi))
            return Family("DLV" if is_pair(capture, int(lo), hi) else "FBCSE", "measured",
                          (int(lo), hi))
        if nxt is not None:
            lo, opener = nxt.audio_start_sample, nxt
    return Family("FBCSE", "default", (0, None))


class ColumnPick(NamedTuple):
    """A DLV column count picked at a mid-stream join: `columns`, `inverted` (DP is on the
    capture's data channel), the CRC-valid commands it decoded, its first CRC-valid command's
    sample, and `evidence` (at least two commands confirm it)."""
    columns: int
    inverted: bool
    valid: int
    first_valid_sample: Optional[int]
    evidence: bool

    @staticmethod
    def choose(scores, inverted: bool = False) -> "ColumnPick":
        """Native's scoring rule over single counts (`CColumnDetector.h`): of `scores`, each
        (columns, inverted, CRC-valid commands, first CRC-valid sample), the one with the
        most CRC-valid commands, at least two; ties go to the earlier first command, then the
        smaller count. With none at two or more: Safe-Lock-4 at `inverted`, no evidence."""
        ok = [s for s in scores if s[2] >= 2]
        if not ok:
            return ColumnPick(PHY_SAFE_LOCK_COLUMNS["PHY3"], bool(inverted),
                              max((s[2] for s in scores), default=0), None, False)
        c, inv, valid, first = max(ok, key=lambda s: (s[2], -int(s[3]), -s[0]))
        return ColumnPick(int(c), bool(inv), int(valid), int(first), True)


def rate_too_low(sample_rate_hz, candidates=_CANDIDATE_COLUMNS) -> bool:
    """True when no candidate width has :data:`MIN_UI_SAMPLES` samples per UI at
    `sample_rate_hz`, so :func:`detect_columns` tries none."""
    row = float(sample_rate_hz) / DLV_ROW_RATE_HZ
    return not any(c > 0 and row / c >= MIN_UI_SAMPLES for c in candidates)


def detect_columns(capture: Capture, lo: int = 0, hi: Optional[int] = None, *,
                   inverted: Optional[bool] = None, candidates=_CANDIDATE_COLUMNS,
                   max_edges: int = 2_000_000) -> ColumnPick:
    """The DLV column count and polarity of the stretch [lo, hi) of `capture` (the
    :class:`ColumnPick` rule): each candidate width is decoded over the stretch's first
    `max_edges` DP edges, in both polarities, or in `inverted` alone when a start pulse fixed
    it. `inverted` is True when the pair is DP/DN-swapped: a differential swap inverts every
    logical level, so the CDS bits and 8b/10b fail unless the initial DP level is flipped. A
    width whose UI at the capture's rate is under :data:`MIN_UI_SAMPLES` samples is not
    tried. The decode at a count follows the capture's later NumColumns commits, so one
    count per candidate suffices."""
    ce = capture.clock_edges
    i0 = int(np.searchsorted(ce, np.uint64(max(0, int(lo))), side="left"))
    i1 = int(ce.size) if hi is None else int(np.searchsorted(ce, np.uint64(int(hi)), side="left"))
    edges = ce[i0:min(i1, i0 + max_edges)]
    rate = int(capture.sample_rate_hz)
    init_dp = bool(capture.initial_clock) ^ bool(i0 & 1)
    polarities = (False, True) if inverted is None else (bool(inverted),)
    scores = []
    for cols in (candidates if edges.size >= PAIR_MIN_EDGES else ()):
        nominal_ui = rate / (DLV_ROW_RATE_HZ * cols) if cols > 0 else 0.0
        if not nominal_ui >= MIN_UI_SAMPLES:
            continue
        for inv in polarities:
            src = swi3score.DlvSampleSource(edges, init_dp ^ inv, rate, int(cols), nominal_ui)
            # The candidate decode reads a capture that may join a running bus.
            settings = swi3score.DecoderSettings(starts_at_cold_start=False)
            settings.dlv = True
            settings.cds_horizontal_start = DLV_CDS_COLUMN
            settings.forced_column_count = int(cols)
            dec = swi3score.Decoder(src, settings)
            dec.run()
            valid = [int(c["start_sample"]) for c in dec.commands() if c.get("crc_valid")]
            scores.append((int(cols), inv, len(valid), min(valid) if valid else None))
    return ColumnPick.choose(scores, inverted=bool(inverted))
