"""Locate a SUB capture's logical (data, clock) pattern inside a larger MAIN capture.

Use case: the user has a short reference waveform (a sub-capture — a snippet from
another session, or a re-triggered capture of "the same thing") and wants every place
it recurs in a big capture, so the caller can drop a bookmark at each occurrence.

**Logical data pattern — rate-independent.** Each capture is reduced to its per-UI
DATA bits: the data-line level (0/1) sampled at each clock edge, in order — the same
bit stream the decoder reads off the wire — with the clock's gaps in time and the data
activity inside each gap beside them. The bits are the ORDERED sequence, not absolute
sample counts, so the same signal captured at a different rate reduces to the SAME bits.

RULE: a match agrees on at least `score_threshold` of the data bits, and on every clock gap
and every gap's data activity: each clock gap of the sub, in time, equals the main's
corresponding gap within one sample of each capture plus a jitter budget of one sample of
the coarser capture on each edge (`_shape_tolerance`); and each gap's extra data activity
(its data edges, less one if the data level changed across it) is equal, where a data edge
within the tolerance of a clock edge may count on either side of it (`_activity`). A gap
whose true difference exceeds twice the tolerance, or a pair of data edges further than twice
the tolerance from every clock edge that one capture holds and the other does not, is always
refused; one waveform sampled by two captures at any phases, with edge jitter within the
budget, is always accepted.

**Matching.** Finding the sub is a direct search for its bit SEQUENCE inside the main's.
For normal-size captures the per-offset match count is computed with a direct sliding
convolution (:func:`numpy.convolve` — no FFT). For a very large main (tens of millions of
edges), where a direct O(N·M) convolution would take too long, exact occurrences are
found instead by an O(N) byte-substring search (the bits packed one per byte) — the same
pattern match, just the scalable form.

Public API:
    capture_to_symbols(capture)              -> SymbolSequence
    locate_subcapture(main, sub, ...)         -> list[dict]
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass

import numpy as np

from ..nputil import searchsorted as _ss

# Opt-in timing: set SWI3S_LOCATE_DEBUG=1 to print how long each locate stage takes
# (to stderr, visible in run.sh's terminal), for diagnosing a slow/hung search.
_DEBUG = bool(os.environ.get("SWI3S_LOCATE_DEBUG"))


def _timed(label, fn, *args, **kw):
    if not _DEBUG:
        return fn(*args, **kw)
    t = time.perf_counter()
    r = fn(*args, **kw)
    n = len(args[0]) if args and isinstance(args[0], SymbolSequence) else None
    print(f"[locate] {label}: {time.perf_counter() - t:.2f}s"
          + (f" (n={n:,})" if n else ""), file=sys.stderr, flush=True)
    return r

# A match must agree on at least this FRACTION of the sub's data bits (and on the clock's
# timing, module header). A genuine recurrence reproduces the data bits exactly (score 1.0)
# even across sample rates, while a coincidental overlap of unrelated traffic scores far
# lower. 0.98 admits only a stray flipped bit.
DEFAULT_SCORE_THRESHOLD = 0.98

# Above this many (offsets × sub-symbols) multiply-adds, the direct numpy.convolve
# match-count is too slow, so fall back to the O(N) exact byte-substring search. ~4e8
# keeps the convolve path well under a second; a 100M-edge capture lands in the exact path.
_CONVOLVE_BUDGET = 400_000_000

# Cap on raw exact-match hits collected before collapsing. A low-entropy sub (a constant
# or idle data run) matches at a huge number of overlapping offsets; without a cap the
# hit-collection loop is O(N * hits) and hangs. The cap's worth of adjacent hits collapses
# to a handful of reported occurrences, so a distinctive sub is unaffected.
_MAX_HITS = 8192


@dataclass
class SymbolSequence:
    """A capture reduced to its logical (data, clock) pattern.

    ``syms``    one uint8 per clock edge: the data-line level (0/1) sampled at that
                clock edge — the per-UI data bit the decoder reads off the wire. It
                carries no absolute sample-rate information, so the same signal at a
                different rate reduces to the SAME sequence.
    ``samples`` the capture's sample number of each clock edge, so a match index maps
                back to a sample number for bookmarking.
    ``gaps``    the samples between consecutive clock edges (one fewer than edges).
    ``data``    the capture's data edges, as it holds them.
    ``rate``    the capture's sample rate, which puts `gaps` in time.
    """
    syms: np.ndarray
    samples: np.ndarray
    gaps: np.ndarray = None  # type: ignore[assignment]
    data: np.ndarray = None  # type: ignore[assignment]
    rate: float = 1.0

    def __len__(self) -> int:
        return int(self.syms.size)


def capture_to_symbols(capture) -> SymbolSequence:
    """Reduce `capture` to its :class:`SymbolSequence`: the data-line level (0/1) at
    each clock edge, in order — the per-UI data bit the clock samples. One searchsorted,
    O(N), no sort. Rate-independent — see module docstring.

    The data line is read at the sample before the clock edge (sample 0 reads itself), the
    decoder's rule: a data transition ON a clock-edge sample is not yet seen by that edge."""
    clk = np.asarray(capture.clock_edges, dtype=np.int64)
    dat = np.asarray(capture.data_edges, dtype=np.int64)
    rate = float(capture.sample_rate_hz) or 1.0
    if clk.size == 0:
        return SymbolSequence(syms=np.zeros(0, dtype=np.uint8),
                              samples=np.zeros(0, dtype=np.uint64),
                              gaps=np.zeros(0, dtype=np.int64),
                              data=capture.data_edges, rate=rate)
    seen = _ss(dat, np.maximum(clk - 1, 0), side="right").astype(np.int64)  # data edges read
    dlevel = np.bool_(capture.initial_data) ^ ((seen & 1) == 1)   # data bit at each clock edge
    return SymbolSequence(syms=dlevel.astype(np.uint8), samples=clk.astype(np.uint64),
                          gaps=np.diff(clk), data=capture.data_edges, rate=rate)


# Gaps compared at a time when a candidate's clock timing is checked (bounded scratch).
_SHAPE_CHUNK = 1 << 16


def _shape_tolerance(main: SymbolSequence, sub: SymbolSequence) -> float:
    """The seconds two corresponding clock gaps may differ by: one sample of each capture
    (each quantises an edge to under one of its samples) plus a jitter budget of one sample
    of the coarser capture on each of the gap's two edges."""
    return 1.0 / main.rate + 1.0 / sub.rate + 2.0 / min(main.rate, sub.rate)


def _activity(seq: SymbolSequence, lo: int, hi: int, tol: float) -> tuple:
    """(low, high): per clock gap lo..hi-1 of `seq`, the least and most extra data activity it
    can hold (its data edges, less one when odd). A data edge on a clock edge's sample is in
    the gap that edge opens; one within `tol` seconds of a clock edge may count in either gap
    beside that edge."""
    c = seq.samples[lo:hi + 1].astype(np.int64)
    d = seq.data[int(_ss(seq.data, int(c[0]))):int(_ss(seq.data, int(c[-1])))].astype(np.int64)
    g = np.searchsorted(c, d, side="right") - 1
    n = hi - lo
    opens = (d - c[g]) / seq.rate <= tol
    closes = (c[g + 1] - d) / seq.rate <= tol
    inner = np.bincount(g[~(opens | closes)], minlength=n)
    spill = np.bincount(g, minlength=n)
    spill[1:] += np.bincount(g[closes], minlength=n)[:-1]     # from the gap before, across
    spill[:-1] += np.bincount(g[opens], minlength=n)[1:]      # from the gap after, across
    return inner & ~np.int64(1), spill & ~np.int64(1)


def _shape_matches(main: SymbolSequence, sub: SymbolSequence, o: int) -> bool:
    """Whether the main's clock gaps and their data activity from clock edge `o` agree with
    the sub's (module header)."""
    m = int(sub.gaps.size)
    tol = _shape_tolerance(main, sub)
    for lo in range(0, m, _SHAPE_CHUNK):
        hi = min(m, lo + _SHAPE_CHUNK)
        a = main.gaps[o + lo:o + hi] / main.rate
        if np.any(np.abs(a - sub.gaps[lo:hi] / sub.rate) > tol):
            return False
        main_lo, main_hi = _activity(main, o + lo, o + hi, tol)
        sub_lo, sub_hi = _activity(sub, lo, hi, tol)
        if np.any(np.maximum(main_lo, sub_lo) > np.minimum(main_hi, sub_hi)):
            return False
    return True


def _match_counts(main_syms: np.ndarray, sub_syms: np.ndarray) -> np.ndarray:
    """Per-offset count of matching symbols between `sub_syms` and every equal-length
    window of `main_syms`, via a direct sliding convolution (numpy.convolve, one pass
    per symbol value present in the sub — no FFT). Length N - M + 1. Only called on the
    convolve path (bounded problem size); the caller gates on `_CONVOLVE_BUDGET`."""
    m = sub_syms.size
    n = main_syms.size
    out_len = n - m + 1
    counts = np.zeros(out_len, dtype=np.float64)
    rev = sub_syms[::-1]
    # Only symbol values actually in the sub can contribute a match — iterate those
    # (the capture alphabet is binary 0/1, so this is 1-2 passes).
    for v in np.unique(rev):
        a = (main_syms == v).astype(np.float64)
        k = (rev == v).astype(np.float64)
        counts += np.convolve(a, k, mode="valid")
    return counts


def _exact_offsets(main_syms: np.ndarray, sub_syms: np.ndarray,
                   limit: int = 0) -> tuple:
    """Start indices where `sub_syms` occurs EXACTLY in `main_syms`, via a C-level
    byte-substring search (one byte per symbol) — O(N), tiny memory, no FFT.

    Returns (offsets, truncated). A LOW-ENTROPY sub (a constant/idle data run) matches
    at a huge number of overlapping offsets in a large capture, which would make this
    an O(N * hits) blowup (a real hang). `limit` caps how many hits are collected: once
    reached, the search stops and `truncated=True` — such a sub isn't a distinctive
    reference, and the collected hits still collapse to a few reported matches."""
    m = sub_syms.size
    if m == 0 or main_syms.size < m:
        return [], False
    hay = np.ascontiguousarray(main_syms, dtype=np.uint8).tobytes()
    needle = np.ascontiguousarray(sub_syms, dtype=np.uint8).tobytes()
    out: list[int] = []
    start = 0
    while True:
        i = hay.find(needle, start)
        if i < 0:
            return out, False
        out.append(i)
        if limit and len(out) >= limit:
            return out, True
        start = i + 1


def _best_partial(main_syms: np.ndarray, sub_syms: np.ndarray,
                  seed_len: int = 32) -> tuple:
    """Closest near-miss when there is no exact occurrence (for the "best candidate"
    bookmark): among offsets that share the sub's first `seed_len` symbols, the one with
    the longest matching prefix. Returns (score_fraction, start_index) or (0.0, None).
    Cheap — a short-seed byte search (capped, so a low-entropy seed can't blow up) plus a
    prefix compare at each hit."""
    m = sub_syms.size
    if m == 0 or main_syms.size < m:
        return 0.0, None
    s = min(seed_len, m)
    # Cap the seed hits low (this path only needs the SINGLE best near-miss): a
    # low-entropy seed can still match widely, and each hit costs an O(m) prefix
    # compare below, so an uncapped seed set would be O(hits * m) — another hang.
    seeds, _ = _exact_offsets(main_syms, sub_syms[:s], limit=256)
    best_run, best_i = 0, None
    for i in seeds:
        w = main_syms[i:i + m]
        eq = (w == sub_syms[:w.size])
        run = int(w.size) if eq.all() else int(np.argmax(~eq))
        if run > best_run:
            best_run, best_i = run, i
    return (best_run / m, best_i) if best_i is not None else (0.0, None)


def _collapse(offsets: list, scores: list, m: int) -> list:
    """Collapse overlapping hits (offsets within `m` of each other — the same
    occurrence) to the single best-scoring one; return [(offset, score)] by offset."""
    order = sorted(range(len(offsets)), key=lambda k: offsets[k])
    kept: list[tuple] = []
    for k in order:
        o, sc = offsets[k], scores[k]
        if kept and o - kept[-1][0] < m:
            if sc > kept[-1][1]:
                kept[-1] = (o, sc)
        else:
            kept.append((o, sc))
    return kept


def _search_one(main_seq, sub_seq, score_threshold: float, max_matches: int):
    """Find `sub_seq`'s symbol sequence in `main_seq`. Returns (matches, best, cuts):
    matches is the above-threshold, overlap-collapsed, capped list of
    ``{"start_sample","end_sample","score"}``; best describes the single closest
    candidate (score/location) regardless of threshold, for the no-match bookmark; cuts is
    ``{"total": occurrences before the max_matches cut, "hits_capped": the raw hit list was
    limited to _MAX_HITS}``, so ``total`` is a lower bound when ``hits_capped``."""
    _NONE = {"score": 0.0, "start_sample": None, "end_sample": None}
    cuts = {"total": 0, "hits_capped": False}
    m = len(sub_seq)
    n = len(main_seq)
    if m == 0 or n < m:
        return [], dict(_NONE), cuts

    def _rec(off, score):
        end = min(off + m, n - 1)
        return {"start_sample": int(main_seq.samples[off]),
                "end_sample": int(main_seq.samples[end]),
                "score": float(score)}

    use_convolve = 4 * (n - m + 1) * m <= _CONVOLVE_BUDGET
    if use_convolve:
        counts = _match_counts(main_seq.syms, sub_seq.syms)
        if counts.size == 0:
            return [], dict(_NONE), cuts
        peak = int(np.argmax(counts))
        best = _rec(peak, counts[peak] / m)              # global peak (for the no-match bookmark)
        hit = np.flatnonzero(counts >= score_threshold * m)
        if hit.size == 0:
            return [], best, cuts
        # Cap the hit list like the exact-search path (_MAX_HITS): a low-entropy sub
        # (idle/constant run) clears the threshold at a huge number of overlapping offsets,
        # and _collapse over millions of Python-list hits is an O(hits) stall. flatnonzero
        # is ascending, so the kept prefix's adjacent hits still collapse to their
        # occurrences; beyond the cap the sub simply isn't distinctive.
        if hit.size > _MAX_HITS:
            hit = hit[:_MAX_HITS]
            cuts["hits_capped"] = True
        hit = [int(o) for o in hit if _shape_matches(main_seq, sub_seq, int(o))]
        if not hit:
            return [], dict(best, shape_matched=False), cuts
        top = max(hit, key=lambda o: counts[o])
        best = _rec(top, counts[top] / m)
        collapsed = _collapse(hit, [counts[i] / m for i in hit], m)
        matches = [_rec(o, sc) for o, sc in collapsed]
    else:
        # Huge main: exact byte-substring search (O(N)); a genuine occurrence is exact.
        # Capped: a low-entropy sub (idle/constant run) matches at millions of offsets,
        # which without a cap is an O(N * hits) hang. Adjacent hits from a constant run
        # then collapse to one occurrence; beyond the cap the sub simply isn't distinctive.
        hits, cuts["hits_capped"] = _exact_offsets(main_seq.syms, sub_seq.syms,
                                                   limit=_MAX_HITS)
        shaped = [o for o in hits if _shape_matches(main_seq, sub_seq, int(o))]
        if hits and not shaped:
            return [], dict(_rec(hits[0], 1.0), shape_matched=False), cuts
        hits = shaped
        if not hits:
            frac, bi = _best_partial(main_seq.syms, sub_seq.syms)
            return [], (_rec(bi, frac) if bi is not None else dict(_NONE)), cuts
        collapsed = _collapse(hits, [1.0] * len(hits), m)   # merge overlapping edge-index hits
        matches = [_rec(o, sc) for o, sc in collapsed]      # exact => score 1.0
        best = matches[0]

    matches.sort(key=lambda d: d["start_sample"])
    cuts["total"] = len(matches)
    if len(matches) > max_matches:
        matches.sort(key=lambda d: d["score"], reverse=True)
        matches = matches[:max_matches]
        matches.sort(key=lambda d: d["start_sample"])
    return matches, best, cuts


def locate_subcapture(main, sub, *, max_matches: int = 64,
                      score_threshold: float = DEFAULT_SCORE_THRESHOLD,
                      progress=None,
                      diagnostics: dict | None = None) -> list:
    """Find every place `sub`'s logical (data, clock) pattern occurs in `main`.

    Both are :class:`~swi3s_studio.ingest.capture.Capture` and may have different
    ``sample_rate_hz`` — matching is on the ORDERED sequence of data bits sampled at
    each clock edge (see module docstring), not absolute sample counts, so it is
    rate-independent. `score_threshold` is the minimum fraction of matching symbols
    (default near-exact).

    Raises ValueError for a PHY3 (DLV) capture, `main` or `sub` (`dlv_detect.capture_family`):
    its two lines are complementary, so sampling the data line at the clock edges yields a
    bit stream with no information (it alternates), and every sub would match everywhere.

    Orientation: `sub` is searched as-loaded first; if that finds nothing it is retried
    with clock/data SWAPPED, so a sub whose lines were assigned opposite to `main`'s
    still matches. Overlapping hits from one occurrence are collapsed to their best.

    If `diagnostics` (a dict) is given, it is populated with ``best_score`` (the closest
    candidate's matching fraction, even below threshold), ``best_start_sample`` /
    ``best_end_sample`` (that candidate's span, for a no-match bookmark; may be None), and
    ``orientation`` ('as-loaded', 'clock/data swapped', or None). It also reports the two
    cuts: ``total_matches`` (occurrences found before the `max_matches` cut),
    ``hits_capped`` (the raw hit list was limited, so ``total_matches`` is a lower bound)
    and ``truncated`` (either cut dropped matches from the returned list).

    Returns up to `max_matches` dicts sorted by ``start_sample`` ascending:
        {"start_sample": int, "end_sample": int, "score": float}
    Empty list if nothing meets `score_threshold`.
    """
    from .dlv_detect import capture_family
    for role, cap in (("main", main), ("sub", sub)):
        if capture_family(cap).kind == "DLV":
            raise ValueError(
                f"The {role} capture is a PHY3 (DLV) differential pair: its data line is "
                f"the complement of its clock, so there is no per-UI data bit to match. "
                f"Locate Sub-Capture compares PHY1 and PHY2 captures.")
    _p = progress or (lambda *_a: None)      # progress(fraction 0..1, phase label)
    _p(0.02, "Decoding capture…")
    main_seq = _timed("reduce main", capture_to_symbols, main)
    _p(0.55, "Decoding sub-capture…")
    sub_seq = _timed("reduce sub", capture_to_symbols, sub)

    _p(0.65, "Searching (as-loaded)…")
    matches, best, cuts = _timed("search as-loaded", _search_one,
                                 main_seq, sub_seq, score_threshold, max_matches)
    orientation = "as-loaded" if matches else None

    if not matches:
        _p(0.80, "Searching (clock/data swapped)…")
        swapped_seq = _timed("reduce sub (swapped)", capture_to_symbols, sub.exchanged())
        swap_matches, swap_best, swap_cuts = _timed(
            "search swapped", _search_one, main_seq, swapped_seq, score_threshold,
            max_matches)
        if swap_best["score"] > best["score"]:
            best = swap_best
        if swap_matches:
            matches, cuts = swap_matches, swap_cuts
            orientation = "clock/data swapped"

    _p(1.0, "Done")
    if diagnostics is not None:
        diagnostics["best_score"] = best["score"]
        diagnostics["best_start_sample"] = best["start_sample"]
        diagnostics["best_end_sample"] = best["end_sample"]
        diagnostics["shape_matched"] = best.get("shape_matched", True)
        diagnostics["orientation"] = orientation
        diagnostics["total_matches"] = cuts["total"]
        diagnostics["hits_capped"] = cuts["hits_capped"]
        diagnostics["truncated"] = cuts["hits_capped"] or cuts["total"] > len(matches)
    return matches
