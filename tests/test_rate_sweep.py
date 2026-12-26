"""A sweep of generated captures through the rate engine, under the oracle (`rate_cases`).

The families are the cross product of rate, gap shape, print, origin and strays below, the
strays on every gap shape. The sweep reads a deterministic sample of it: every `_STRIDE`-th
case in product order, less the cases outside the Nyquist criterion (`Case.nyquist`), one
test per rate. Each sampled case is fed as `test_rate_engine.check` feeds it and its reading
judged by `acceptable` and `kind`:

- no reading is silent;
- every case in `rate_sweep_passing.PASSING` passes, or reads in the known class;
- the known class (`rate_cases.ALIASED_DIVISOR`) holds at most `_KNOWN_PER_RATE` of a rate's
  cases;
- a silent reading is one of the known-open class `X100_STRAYS_OPEN`, which holds at most
  `_X100_STRAYS_BOUND` cases; `test_rate_sweep_class.py` reads every `x100` case with strays,
  sampled or not, and each reads silent exactly when it is in the class.

`X100_STRAYS_OPEN` is the cases, by index in product order, of the `x100` gap shape (a clock on
every 100th sample and two data edges 37 samples past it) with strays, whose reading is a rate
neither the true rate nor a divisor of it and whose notes name neither: the true grid's two data
edges share one place between its samples, so the times evidence it no better than the grid the
stray sits on. Its bound may shrink as cases leave it and never grows, and no other case joins it.

The phase families move every time of a capture with no strays by a sixth, a third, a half,
two thirds or five sixths of a sample (`Case.phase`), over the rates above but 400 and 800 MHz,
then 750 and 800 MHz, sampled the same way: every sampled case passes.

A case is 300 times, so each test holds a few MB and runs in seconds.
"""
from __future__ import annotations

import itertools

import pytest
from rate_cases import Case, acceptable, kind
from rate_sweep_passing import PASSING
from test_rate_engine import printed, read

_BASE_RATES = (1_000_000, 3_072_000, 12_288_000, 12_500_000, 19_200_000, 24_576_000,
               48_000_000, 98_304_000, 100_000_000, 245_760_000, 480_000_000, 491_520_000,
               500_000_000, 600_000_000, 1_000_000_000)
# the rates past `_BASE_RATES` are appended, so a case's index in product order is kept
RATES = _BASE_RATES + (400_000_000, 800_000_000)
GAPS = ("random", "dense", "even", "x2", "x3", "x100")
PRINTS = ("repr", "%.9f", "%g", "%.12g", "us3", "ms6")
ORIGINS = ("zero", "lead", "t0")
STRAYS = ((0, 0.0, False), (1, 0.5, False), (3, 0.3, False), (3, 0.5, True))
_STRIDE = 11                      # coprime with every family size, so each value is sampled
_KNOWN_PER_RATE = 5
_X100_STRAYS_BOUND = 15
X100_STRAYS_OPEN = frozenset((
    385, 397, 1253, 2981, 3411, 3817, 3841, 3853, 4709, 5574, 5586, 6005, 6409, 6433, 6445,
))


def _sampled(rate):
    """(index in product order, name, case) of each sampled case of `rate` that meets the
    Nyquist criterion."""
    out = []
    for i, (r, gaps, fmt, origin, (k, at, late)) in enumerate(
            itertools.product(RATES, GAPS, PRINTS, ORIGINS, STRAYS)):
        if i % _STRIDE or r != rate:
            continue
        case = Case(rate, origin, gaps, fmt, strays=k, stray_at=at, late=late).build()
        if case.nyquist:
            out.append((i, f"#{i} {gaps} {fmt} {origin} {k}@{at}{' late' if late else ''}",
                        case))
    return out


def _kind(case):
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    edges = None if r.how == "guessed" else (r.samples(vals["clock"]),
                                             r.samples(vals["data"]))
    why = acceptable(r.rate_hz, r.notes, case, edges)
    return kind(why, r.rate_hz, r.notes, case), why


@pytest.mark.parametrize("rate", RATES)
def test_a_generated_capture_reads_acceptably(rate):
    silent, lost, known = [], [], []
    for i, name, case in _sampled(rate):
        got, why = _kind(case)
        if got == "silent" and i not in X100_STRAYS_OPEN:
            silent.append((name, why))
        if i in PASSING and got not in ("pass", "known"):
            lost.append((name, why))
        if got == "known":
            known.append(name)
    assert not silent, silent
    assert not lost, lost
    assert len(known) <= _KNOWN_PER_RATE, known


PHASE_RATES = _BASE_RATES + (750_000_000, 800_000_000)
PHASES = (1 / 6, 1 / 3, 1 / 2, 2 / 3, 5 / 6)
PHASE_GAPS = ("random", "dense", "even", "x3")


@pytest.mark.parametrize("rate", PHASE_RATES)
def test_a_capture_at_a_phase_of_a_sample_reads_acceptably(rate):
    failed = []
    for i, (r, phase, fmt, origin, gaps) in enumerate(
            itertools.product(PHASE_RATES, PHASES, PRINTS, ORIGINS, PHASE_GAPS)):
        if i % _STRIDE or r != rate:
            continue
        case = Case(rate, origin, gaps, fmt, phase=phase).build()
        if not case.nyquist:
            continue
        got, why = _kind(case)
        if got != "pass":
            failed.append((f"#{i} {gaps} {fmt} {origin} phase {phase:.3f}", got, why))
    assert not failed, failed


_CASES = list(itertools.product(RATES, GAPS, PRINTS, ORIGINS, STRAYS))


@pytest.mark.parametrize("gaps", ["random", "dense"])
def test_400_mhz_printed_to_the_ns_with_three_half_sample_strays_reads_acceptably(gaps):
    """At 400 MHz, times printed to the ns or coarser hold on the 600 MHz grid with fewer
    moves than on 400 MHz's: with three late strays at half a sample, every print and origin
    reads acceptably, a guess naming both rates where the times hold both."""
    got = []
    for fmt, origin in itertools.product(("%.9f", "%g", "us3", "ms6"), ORIGINS):
        case = Case(400_000_000, origin, gaps, fmt, strays=3, stray_at=0.5, late=True).build()
        got.append((fmt, origin, *_kind(case)))
    assert all(k == "pass" for _f, _o, k, _w in got), got
