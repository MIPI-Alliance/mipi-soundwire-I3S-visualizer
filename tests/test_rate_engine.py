"""The rate engine (`timebase.infer_rate`) on the oracle's cases (`rate_cases`), fed directly:
printed times at their column's precision, float times, and typed or declared rates; and the
engine's own rules: order and chunking, exactness, evidence, the guess and its candidates."""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import List, Tuple

import numpy as np
import pytest
from rate_cases import (
    GAPS,
    ORIGINS,
    PRINTS,
    RATES_HZ,
    Case,
    acceptable,
    divisor_note,
    holds,
    kind,
    level_span,
    named_rates,
    names,
    rate_notes,
)

from swi3s_studio.ingest import timebase
from swi3s_studio.ingest.timebase import Declared, Precision, TimeCells, infer_rate

_UNIT = {"repr": 1, "%.9f": 1, "%g": 1, "%.12g": 1, "us3": Fraction(1, 10 ** 6),
         "ms6": Fraction(1, 10 ** 3)}


def printed(case, order=None):
    """The case's lines as a CSV reader holds them: floats in the Time unit, and the column's
    precision from every cell."""
    cells = TimeCells()
    vals = {}
    for ln, name in ((0, "clock"), (1, "data")):
        c = case.cells(ln)
        cells.add(c)
        vals[name] = np.array([float(x) for x in c])
    first = min(float(v.min()) for v in vals.values())
    prec = cells.precision(first)
    return vals, {k: prec for k in vals}, Fraction(_UNIT[case.print])


def floats(case):
    vals = {"clock": case.times(0), "data": case.times(1)}
    first = min(float(v.min()) for v in vals.values())
    prec = Precision("float", origin=first)
    return vals, {k: prec for k in vals}, Fraction(1)


def read(vals, prec, unit, **kw):
    r = infer_rate(vals, precision=prec, unit=unit, source="case", **kw)
    if r.moved or r.off_grid:
        assert r.notes, r                      # a count is never silent
    return r


def _clean(r):
    """Whether the reading's only note is the one every reading at the coarsest grid has."""
    return divisor_note(rate_notes(r.notes), r.rate_hz)


def check(case, container="csv"):
    vals, prec, unit = printed(case) if container == "csv" else floats(case)
    r = read(vals, prec, unit)
    edges = (r.samples(vals["clock"]), r.samples(vals["data"]))
    why = acceptable(r.rate_hz, r.notes, case,
                     None if r.how == "guessed" else edges, container)
    assert why is None, (why, r)
    return r


_PRINTED = list(itertools.product(RATES_HZ, ORIGINS, GAPS, PRINTS))


@pytest.mark.parametrize("rate,origin,gaps,fmt", _PRINTED,
                         ids=[f"{r // 1000}k-{o}-{g}-{f}" for r, o, g, f in _PRINTED])
def test_printed_times(rate, origin, gaps, fmt):
    check(Case(rate, origin, gaps, fmt).build())


_FLOAT = list(itertools.product(RATES_HZ, ORIGINS, GAPS))


@pytest.mark.parametrize("rate,origin,gaps", _FLOAT,
                         ids=[f"{r // 1000}k-{o}-{g}" for r, o, g in _FLOAT])
def test_float_times(rate, origin, gaps):
    check(Case(rate, origin, gaps, "repr").build(), "float")


_STRAYS = list(itertools.product((12_288_000, 48_000_000, 491_520_000), (1, 3, 70),
                                 (0.03, 0.25, 0.37), (False, True), (300, 20_000)))


@pytest.mark.parametrize("rate,k,at,late,n", _STRAYS,
                         ids=[f"{p[0] // 1000}k-k{p[1]}-at{p[2]}-{'late' if p[3] else 'early'}"
                              f"-n{p[4]}" for p in _STRAYS])
@pytest.mark.parametrize("where", ["csv_exact", "csv_ns", "float"])
def test_strays(rate, k, at, late, n, where):
    case = Case(rate, "t0", "random", "%.9f" if where == "csv_ns" else "%.12g", n=n,
                strays=k, stray_at=at, late=late).build()
    check(case, "float" if where == "float" else "csv")


def test_strays_at_a_gap_divisor_name_the_coarsest_grid_holding_the_rest():
    """1 GHz, every gap 3 samples, 40 strays 0.03 of a sample off: the guess names the grid
    the rest sit on with the whole-hertz range holding its exact rates (1 GHz / 3 is no whole
    rate), and says the rate may be any whole multiple of a rate named."""
    case = Case(1_000_000_000, "zero", "x3", "%.12g", n=400, strays=40, stray_at=0.03,
                seed=76).build()
    r = check(case)
    assert r.how == "guessed" and "(a grid from 333,33" in r.notes[0], r.notes


@pytest.mark.parametrize("n", [64, 2000])
def test_no_rate_off_its_own_grid(n):
    """1 GHz, every gap a multiple of 3, whole ns: read 1 GHz (a standard multiple of the
    R/3 grid), never a kHz rounding off it."""
    r = check(Case(1_000_000_000, "t0", "x3", "%.9f", n=n).build())
    assert r.rate_hz == 1_000_000_000


def test_finer_grid_kept():
    """A clock every 100th sample and two data edges at +37: the true rate, edges unmoved."""
    r = check(Case(48_000_000, "t0", "x100", "repr", n=2000).build(), "float")
    assert r.rate_hz == 48_000_000 and _clean(r)


def test_a_skewed_line_is_not_called_damage():
    """An idle bus whose data line sits one sample after the clock on a few edges."""
    rng = np.random.default_rng(3)
    clock = np.arange(1, 4000) * 50
    data = np.sort(rng.choice(clock, 160, replace=False)) + 1
    case = Case(48_000_000, "t0", "random", "%.12g")
    case.lines = [clock, data]
    r = check(case)
    assert r.rate_hz == 48_000_000 and _clean(r)


@pytest.mark.parametrize("offset", range(20))
def test_tick_base_never_read_below(offset):
    """1 ps ticks, a slow clock and one asynchronous edge on its own line: read at the tick
    (the base), the edge unmoved, no note."""
    clock = np.arange(1, 400, dtype=np.int64) * 50_000
    reset = np.array([3_712_345 + 7_919 * offset], dtype=np.int64)
    prec = {"clk": Precision("tick"), "rst": Precision("tick")}
    r = read({"clk": clock, "rst": reset}, prec, Fraction(1, 10 ** 12),
             base=Fraction(1))
    assert r.rate_hz == 10 ** 12 and not r.notes and r.moved == 0
    assert r.samples(reset).tolist() == [int(reset[0]) - 50_000]


def test_tick_base_coarser_grid_read():
    """Ticks whose every change sits on a coarser grid read at that grid."""
    case = Case(12_288_000, "zero", "random").build()
    ticks = {f"l{ln}": np.array([round(Fraction(int(p), 12_288_000) * 10 ** 12)
                                 for p in case.lines[ln]], dtype=np.int64) for ln in (0, 1)}
    r = read(ticks, {k: Precision("tick") for k in ticks}, Fraction(1, 10 ** 12),
             base=Fraction(1))
    assert r.rate_hz == 12_288_000 and _clean(r)
    assert r.samples(ticks["l0"]).tolist() == (case.lines[0] - case.lines[0][0]).tolist()


def test_tick_rescale_exact():
    """Ticks far past 2**53 convert exactly: round(tick * rate * unit) in Python integers."""
    rate, tick = 12_288_000, Fraction(1, 10 ** 12)
    pos = np.array([0, 1, 2, 5, 9] + [10 ** 13 + i for i in (0, 1, 3, 4)], dtype=np.int64)
    ticks = np.array([round(Fraction(int(p), rate) / tick) for p in pos], dtype=np.int64)
    r = read({"a": ticks[::2], "b": ticks[1::2]}, {"a": Precision("tick"),
                                                   "b": Precision("tick")}, tick,
             declared=[Declared(Fraction(rate), "typed")])
    want = [round(Fraction(int(t)) * tick * rate) for t in ticks]
    assert r.samples(ticks).tolist() == want


def test_coincidence_grid_refused():
    """Whole-ns strays that a finer grid would hold only by chance are moved, not read as R*j."""
    case = Case(48_000_000, "t0", "random", "%.9f", strays=3, stray_at=0.37).build()
    r = check(case)
    assert r.rate_hz == 48_000_000 and r.moved == case.off_count()


def test_no_grid_is_a_guess():
    """Jittered times (no grid holds them, more than the damage share off any) are a guess
    with the moves counted and the largest named."""
    rng = np.random.default_rng(5)
    t = np.cumsum(rng.integers(2, 40, 400)) / 48e6 + rng.normal(0, 0.2 / 48e6, 400)
    t.sort()
    r = read({"a": t}, {"a": Precision("float", origin=float(t[0]))}, Fraction(1))
    assert r.how == "guessed" and r.moved > 0
    assert "guess" in r.notes[0] and "largest" in r.notes[0] and "Open Capture" in r.notes[0]


def test_non_whole_rate_is_a_guess():
    """Times on a grid of 1/3 Hz no whole rate under the limit holds exactly: a guess that
    names the exact grid."""
    t = np.cumsum(np.random.default_rng(2).integers(1, 9, 300)) * 3.0
    r = read({"a": t}, {"a": Precision("float", origin=0.0)}, Fraction(1))
    assert r.rate_hz >= 1
    assert r.how in ("inferred", "guessed")
    if r.how == "inferred":            # 1 Hz holds every multiple of 3 s
        assert r.rate_hz == 1 and _clean(r)


def test_unplaced_times_counted():
    """Late %g cells too coarse to place a sample are neither for nor against the grid; they
    are counted and nothing moves."""
    pos = np.concatenate([np.arange(1, 200) * 7, 10 ** 7 + np.arange(1, 50) * 7])
    t = pos / 48e6
    cells = ["{:g}".format(x) for x in t]
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    r = read({"a": v}, {"a": tc.precision(float(v[0]))}, Fraction(1))
    assert r.unplaced > 0 and r.moved == 0
    assert r.rate_hz % 48_000_000 == 0 or r.how == "guessed"


def test_seed_on_tied_and_distinct_spacings():
    """A complementary pair (every time on both lines) and all-distinct wide gaps."""
    rate = 48_000_000
    rng = np.random.default_rng(7)
    pos = np.cumsum(rng.integers(3, 30, 3000))
    pair = {"a": pos / rate, "b": pos / rate}
    r = read(pair, {k: Precision("float", origin=0.0) for k in pair}, Fraction(1))
    assert r.rate_hz == rate and _clean(r)
    wide = np.cumsum(np.arange(1, 400) * 13 + 5) / rate
    r = read({"a": wide}, {"a": Precision("float", origin=0.0)}, Fraction(1))
    assert r.rate_hz == rate and _clean(r)


@pytest.mark.parametrize("seed", range(40))
def test_feasible_interval_is_exact(seed):
    """`feasible_hz` is the exact set of rates one phase holds every time at (each time the
    interval of its float at its precision), against a brute force over the endpoints: each
    endpoint holds every time; just outside, none does."""
    rng = np.random.default_rng(seed)
    rate = int(rng.choice([12_288_000, 48_000_000, 96_000_000]))
    pos = np.cumsum(rng.integers(1, 30, int(rng.integers(5, 40))))
    cells = ["{:.9f}".format(p / rate) for p in pos]
    v = np.array([float(c) for c in cells])
    tc = TimeCells()
    tc.add(cells)
    r = read({"a": v}, {"a": tc.precision(float(v[0]))}, Fraction(1))
    if r.how != "inferred" or r.feasible_hz is None:
        return
    lo, hi = r.feasible_hz
    prec = tc.precision(float(v[0]))
    iv = [(Fraction(float(x)), Fraction(float(e))) for x, e in zip(v, prec.eps(v))]

    def held(rate_hz):
        """One phase holds every interval at `rate_hz`: some arc's start lies in every arc."""
        period = 1 / rate_hz
        arcs = [((x - e) % period, 2 * e) for x, e in iv if 2 * e < period]
        return any(all((s - a) % period <= w for a, w in arcs) for s, _ in arcs)
    assert held(lo) and held(hi), (lo, hi)
    tiny = Fraction(1, 10 ** 12)
    assert not held(lo * (1 - tiny)) and not held(hi * (1 + tiny)), (lo, hi)


@pytest.mark.parametrize("rate", [48_000_000, 491_520_000])
def test_same_times_same_reading(rate):
    """The same times, fed in another order, split across lines differently, or reversed:
    one reading."""
    case = Case(rate, "t0", "random", "%.12g", n=3000, strays=3, stray_at=0.25).build()
    vals, prec, unit = printed(case)
    a = read(vals, prec, unit)
    rng = np.random.default_rng(1)
    shuffled = {k: v[rng.permutation(v.size)] for k, v in vals.items()}
    b = read(shuffled, prec, unit)
    swapped = {"data": vals["clock"][::-1].copy(), "clock": vals["data"]}
    c = read(swapped, {k: prec["clock"] for k in swapped}, unit)
    assert (a.rate_hz, a.notes, a.feasible_hz) == (b.rate_hz, b.notes, b.feasible_hz)
    assert (a.rate_hz, a.off_grid, a.moved) == (c.rate_hz, c.off_grid, c.moved)


def test_late_change_revises():
    """A finer grid that shows only after the first 2**16 times decides the reading as the
    whole set does."""
    rate = 48_000_000
    pos = np.arange(1, 200_000) * 2
    pos[150_000:] += 1                          # odd positions late: the R grid, not R/2
    t = pos / rate
    r = read({"a": t}, {"a": Precision("float", origin=0.0)}, Fraction(1))
    assert r.rate_hz == rate


def test_declared_rate_counts_every_off_time():
    case = Case(48_000_000, "t0", "random", "repr", n=2000, strays=3, stray_at=0.25).build()
    vals, prec, unit = floats(case)
    r = read(vals, prec, unit, declared=[Declared(Fraction(48_000_000), "typed")])
    assert (r.rate_hz, r.how, r.off_grid) == (48_000_000, "typed", 3)
    assert "3 " in r.notes[0] and "48,000,000 Hz" in r.notes[0]


def test_declared_far_off_names_inferred():
    case = Case(48_000_000, "t0", "random", "repr", n=2000).build()
    vals, prec, unit = floats(case)
    r = read(vals, prec, unit, declared=[Declared(Fraction(50_000_000), "meta.json")])
    assert r.rate_hz == 50_000_000 and r.how == "declared" and r.off_grid > 0
    assert any("48,000,000 Hz" in n for n in r.notes)


def test_typed_rate_is_never_searched():
    case = Case(48_000_000, "t0", "random", "repr", n=500).build()
    vals, prec, unit = floats(case)
    r = read(vals, prec, unit, declared=[Declared(Fraction(96_000_000), "typed")])
    assert (r.rate_hz, r.how, r.off_grid, r.notes) == (96_000_000, "typed", 0, ())


@pytest.mark.parametrize("rate", [400_000_000, 600_000_000])
def test_incomparable_grids_are_a_guess_naming_both(rate):
    """Whole-ns times of a 400 or 600 MHz capture: both grids hold every printed time, and
    neither is a multiple of the other, so the reading is a guess that names both."""
    rng = np.random.default_rng(11)
    pos = np.cumsum(rng.integers(1, 9, 300))
    case = Case(rate, "zero", "random", "%.9f")
    case.lines = [pos, np.sort(rng.choice(pos, 70, replace=False))]
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    iv = [x for ln in (0, 1) for x in case.intervals(ln)]
    assert holds(400_000_000, iv) and holds(600_000_000, iv)
    assert r.how == "guessed", r
    names = named_rates(" ".join(r.notes))
    assert {400_000_000, 600_000_000} <= set(names) and r.rate_hz in names


def test_a_reading_at_a_finer_rate_places_each_time_through_the_grid_they_sit_on():
    """12.5 MHz times on every third sample printed with `%g` from a nonzero origin: each
    interval is wider than a 12.5 MHz sample, so each time is placed at three times its
    sample of the 4,166,667 Hz grid they all sit on, at the true positions."""
    check(Case(12_500_000, "t0", "x3", "%g").build())


def test_too_few_times_refused():
    with pytest.raises(ValueError, match="Open Capture"):
        infer_rate({"a": np.array([1.0])}, precision={"a": Precision("float")},
                   unit=Fraction(1), source="x")


def test_declared_without_times():
    r = infer_rate({}, precision={}, unit=Fraction(1), source="x",
                   declared=[Declared(Fraction(10 ** 6), "meta.json")])
    assert (r.rate_hz, r.how) == (10 ** 6, "declared")


def test_standard_rates_hold_the_menu():
    assert set(timebase.ROUND_DIVISOR_RATES_HZ) <= set(timebase.STANDARD_RATES_HZ)
    assert {245_760_000, 491_520_000} <= set(timebase.STANDARD_RATES_HZ)


# -- the rules of the engine's paths, one each ------------------------------------------------

def _x100_at_one_ns(rate):
    """A clock every 100th sample and two data edges 3 samples after a clock edge, printed to
    the nanosecond: the asynchronous edges are too few to decide among the rates the
    printed times allow."""
    case = Case(rate, "t0", "x100", "%.9f", n=200)
    clock = np.arange(200, dtype=np.int64) * 100
    case.lines = [clock, np.array([3 + 100 * 60, 3 + 100 * 130], dtype=np.int64)]
    return case


def test_a_guess_names_the_true_rate_past_its_cap():
    """More than `NAMED` candidates past the standard rates: each standard rate is named,
    first, with `NAMED` more, and the note counts the rest, so 125 MHz is named. The range of rates the level allows
    is read apart from the rates named, and holds 125 MHz."""
    case = _x100_at_one_ns(125_000_000)
    r = read(*printed(case))
    assert r.how == "guessed" and len(r.candidates) > timebase.NAMED + 1, r
    text = r.notes[0]
    assert "125,000,000 Hz" in text, text
    others = [x for x in r.candidates if x != r.rate_hz]
    rest = len(others) - timebase.NAMED - len(set(others) & set(timebase.STANDARD_RATES_HZ))
    assert f"and {rest} more rate" in text, text
    span = level_span(text)
    assert span is not None, text
    lo, hi = span
    assert lo <= 125_000_000 <= hi, (lo, hi)
    named = named_rates(re.sub(r"from [\d,]+ to [\d,]+ Hz", "", text))
    assert set(named) <= set(r.candidates), set(named) - set(r.candidates)


def test_guess_candidates_by_evidence():
    """Standard rates first, then the named rates, then the rest, each by the rate domain
    (`_domain`: the rate of fewer significant digits, then the higher) when no more than
    `NAMED` are to be named."""
    case = _x100_at_one_ns(125_000_000)
    vals, prec, unit = printed(case)
    lines = timebase._Lines(vals, prec)
    got = timebase._by_evidence(lines, unit, [300_000_000, 250_000_000, 125_000_000, 7],
                                timebase._named_rates(lines, unit))
    assert got == [250_000_000, 125_000_000, 300_000_000, 7]


def test_gap_divisor_guess_says_any_whole_multiple():
    """24.576 MHz, every gap 10 samples, `%g`: the times hold only grids of R/5, so the
    guess names them and says the rate may be any whole multiple, typed in Open Capture;
    never a rate read with no note."""
    case = Case(24_576_000, "t0", "even", "%g").build()
    r = read(*printed(case))
    assert r.how == "guessed", r
    text = r.notes[0]
    assert {4_915_000, 4_915_200} <= set(named_rates(text)), text
    assert "may also be any whole multiple of a rate named here" in text, text
    assert "Open Capture" in text
    assert check(case).how == "guessed"


def test_late_near_strays_read_the_true_rate():
    """12.288 MHz with 70 late strays 0.03 of a sample off, printed to the nanosecond: the
    strays at one place are one coincidence, so no finer grid is read for them."""
    case = Case(12_288_000, "t0", "random", "%.9f", n=20_000, strays=70, stray_at=0.03,
                late=True).build()
    r = check(case)
    assert r.rate_hz == 12_288_000, r


def test_a_loose_seed_branches_on_a_deferred_time():
    """480 MHz, dense gaps, whole ns: the seed's period is too loose to assign any time but
    its anchor's, so the fit branches on the nearest deferred time and reads the rate."""
    r = check(Case(480_000_000, "t0", "dense", "%.9f").build())
    assert r.rate_hz == 480_000_000 and _clean(r), r


def test_the_coarsest_grid_holding_every_time():
    """A fit at period 1 over times on every third unit is reduced to period 3 (R3); times
    whose steps (6 and 11) share no divisor are not."""
    t = np.array([3.0, 9.0, 12.0, 21.0, 30.0])
    lines = timebase._Lines({"a": t}, {"a": Precision("float")})
    fit = timebase._Fit(timebase._Poly.box(Fraction(999, 1000), Fraction(1001, 1000),
                                           Fraction(-1, 10), Fraction(1, 10)),
                        np.array([5]), timebase._Pts.empty())
    got, g = timebase._coarsest(fit, lines)
    assert g == 3
    lo, hi = got.poly.p_range()
    assert lo <= 3 <= hi and lo > 2
    t1 = np.array([3.0, 9.0, 14.0])
    lines1 = timebase._Lines({"a": t1}, {"a": Precision("float")})
    assert timebase._coarsest(fit, lines1)[1] == 1


def test_times_at_one_place_count_once():
    """Strays at one place between two samples are one coincidence (`_places`): each
    distinct place keeps one time."""
    period, phase = 10.0, 0.0
    t = np.array([3.0, 13.0, 23.0, 33.0, 7.0, 17.0, 5.0])
    pts = timebase._Pts(t, np.zeros(t.size, dtype=np.int16))
    lines = timebase._Lines({"a": t}, {"a": Precision("tick")})
    got = timebase._places(lines, pts, period, phase)
    assert sorted(np.mod(got.t, period).tolist()) == [3.0, 5.0, 7.0]


def test_poly_holds_an_exact_tie():
    """`_Poly.holds` decides in whole numbers: a value equal to an interval's end is held,
    one a 10**-30 inside the end is not, where floats cannot tell them apart."""
    poly = timebase._Poly.box(Fraction(1, 10), Fraction(1, 10), 0, 0)
    assert poly.holds(3, Fraction(0), Fraction(3, 10))
    assert 3 * float(Fraction(1, 10)) > float(Fraction(3, 10))      # floats say outside
    assert not poly.holds(3, Fraction(0), Fraction(3, 10) - Fraction(1, 10 ** 30))
    assert not poly.holds(3, Fraction(3, 10) + Fraction(1, 10 ** 30), Fraction(1))


@pytest.mark.parametrize("seed", range(5))
def test_poly_margins_are_exact_beyond_their_bound(seed):
    """`_Poly.margins`' sign is exact wherever its value is beyond `_dd_bound`, at n where
    a float evaluation errs by far more than the margin."""
    rng = np.random.default_rng(seed)
    p = Fraction(int(rng.integers(10 ** 8, 10 ** 9)), 3 * 10 ** 9 + 1)
    f = Fraction(int(rng.integers(1, 10 ** 6)), 7 * 10 ** 9 + 3)
    poly = timebase._Poly([(p, f), (p, f)])
    ns = np.array([float(10 ** 9 + k) for k in range(8)])
    exact = [f + int(n) * p for n in ns]
    for d in (Fraction(1, 10 ** 13), -Fraction(1, 10 ** 13)):
        a = np.array([float(v - d) for v in exact])
        b = np.array([float(v + d) for v in exact])
        m_lo, m_hi = poly.margins(ns, a, b)
        bound = timebase._dd_bound(np.abs(a) + float(f) + ns * float(p))
        for i, v in enumerate(exact):
            lo, hi = v - Fraction(float(a[i])), Fraction(float(b[i])) - v
            for got, want in ((m_lo[i], lo), (m_hi[i], hi)):
                if abs(want) > bound[i]:
                    assert (got > 0) == (want > 0), (got, float(want))


def test_the_times_decide_a_coarse_grid_over_a_fine_one():
    """Whole-ns times of 4.8 MHz: 400 MHz also holds every time, but as samples of 400 MHz
    they would land on 4.8 MHz's grid only by chance, and not the other way round: read
    4.8 MHz with no note (`_prefers`)."""
    case = Case(4_800_000, "zero", "random", "%.9f", n=2000).build()
    vals, prec, unit = printed(case)
    lines = timebase._Lines(vals, prec)
    assert timebase._prefers(lines, unit, 4_800_000, 400_000_000)
    assert not timebase._prefers(lines, unit, 400_000_000, 4_800_000)
    r = read(vals, prec, unit)
    assert r.rate_hz == 4_800_000 and _clean(r), r


def test_a_refit_feeds_the_missed_times_first():
    """Times on whole seconds but the one nearest the anchor, 0.004 late: fed first, it
    narrows the period away from 1 s and every later time is missed; the second pass feeds
    the missed times first, and only the stray is missed."""
    t = np.arange(0.0, 400.0)
    t[1] = 1.004
    lines = timebase._Lines({"a": t}, {"a": Precision("float", origin=0.0)})
    fit = timebase._fit_from(lines, 0.0, 0.0, 0.99, 1.01, 1, 399.0, early=False)
    assert fit.missed.t.tolist() == [1.004]
    lo, hi = fit.poly.p_range()
    assert lo <= 1 <= hi


def test_a_guess_without_an_outcome_reads_the_rate_with_fewest_off():
    """The grid most times sit on with no outcome (here a 49 MHz fit missing 100 times) is
    replaced by the standard rate that holds most times on evidence with fewer off: 50 MHz
    times with two strays hold the 500 MHz grid, two off, the first such rate."""
    rng = np.random.default_rng(4)
    pos = np.cumsum(rng.integers(2, 40, 2000)).astype(np.float64)
    pos[[100, 900]] += 0.37
    t = pos / 50e6
    lines = timebase._Lines({"a": t}, {"a": Precision("float", origin=0.0)})
    miss = timebase._Pts(t[:100], np.zeros(100, dtype=np.int16))
    fit = timebase._Fit(timebase._Poly.box(1 / 49e6, 1 / 49e6, 0, 0), np.array([1900]), miss)
    assert timebase._fewest_off(lines, Fraction(1), (49_000_000, fit)) == 500_000_000


def _rows_at_15_significant_digits():
    """The rows of a cold-start demo capture at 500 MHz, each time written with `%.15g`:
    before 10 ms every cell shows at most 7 significant digits, so each interval is half a
    sample and no grid seeded there extends, and the first cell is an exact 0."""
    from swi3s_studio.session import Session
    cap = Session.from_demo(300, cold_start=True).capture
    pos = np.unique(np.concatenate([[0], cap.clock_edges, cap.data_edges]))
    cells = [f"{p / cap.sample_rate_hz:.15g}" for p in pos.tolist()]
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    return {"rows": v}, {"rows": tc.precision(0.0)}


@pytest.mark.parametrize("fits,back", [(512, 128), (60, 8), (8, 2)])
def test_a_stopped_search_still_names_the_true_rate(monkeypatch, fits, back):
    """However few ladder fits a search may try (`_FITS`, `_BACKTRACK`), on rows whose grids
    no seed can extend it ends with a guess that names the true rate, 500 MHz."""
    vals, prec = _rows_at_15_significant_digits()
    monkeypatch.setattr(timebase, "_FITS", fits)
    monkeypatch.setattr(timebase, "_BACKTRACK", back)
    r = read(vals, prec, Fraction(1))
    assert r.how == "guessed" and "Open Capture" in r.notes[0], r
    assert 500_000_000 in named_rates(r.notes[0]), r.notes


def test_one_exact_time_does_not_bound_the_finest_grid():
    """An exact 0 among `%g` cells has no significant digit of its own, and one time decides
    no grid: the finest width the grid bounds use is the narrowest at which a line has
    `FLOOR` times, never 0."""
    cells = ["0", "5e-05", "0.00011", "0.000334", "0.00222404"]
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    lines = timebase._Lines({"a": v}, {"a": tc.precision(0.0)})
    keys, counts = lines.widths(0)
    assert lines.finest() == keys[int(np.searchsorted(np.cumsum(counts), timebase.FLOOR))] > 0


def test_times_closer_than_the_limit_allows_are_refused():
    """Two times of one line closer than the period of `MAX_RATE_HZ`, beyond both their
    intervals, are refused naming the limit and Open Capture; at the limit they are read."""
    t = np.array([0.0, 1e-16, 2e-15, 3e-15])
    prec = {"a": Precision("fixed", 17)}
    with pytest.raises(ValueError, match=r"x: the timestamps give a sample rate of at least "
                                         r"9\.\d+e\+15 Hz, above the .* limit .*Open Capture"):
        infer_rate({"a": t}, precision=prec, unit=Fraction(1), source="x")
    t = np.arange(0, 6) * 1e-15
    assert infer_rate({"a": t}, precision=prec, unit=Fraction(1),
                      source="x").rate_hz <= timebase.MAX_RATE_HZ


def _fixed_rows(decimals, step, n):
    """`n` rows `step` print steps apart from 0, at `decimals` decimals."""
    cells = [f"{i * step / 10 ** decimals:.{decimals}f}" for i in range(n)]
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    return {"a": v}, {"a": tc.precision(0.0)}


@pytest.mark.parametrize("decimals,step,n", [(3, 1, 10), (3, 3, 10), (9, 1, 12), (3, 1, 2)])
def test_a_guess_at_the_print_step_names_it_and_moves_no_time(decimals, step, n):
    """Rows on the print's own step, every interval a full period wide: the print step's
    rate is named, and every row lands on its own sample."""
    vals, prec = _fixed_rows(decimals, step, n)
    r = read(vals, prec, Fraction(1))
    assert 10 ** decimals in r.candidates or r.rate_hz == 10 ** decimals, r
    q = Fraction(r.rate_hz, 10 ** decimals)
    assert r.samples(vals["a"]).tolist() == [int(i * step * q) for i in range(n)], r


@pytest.mark.parametrize("origin", [0.0, -0.0123456789, 0.75])
@pytest.mark.parametrize("fmt", ["%.9f", "%.15g", "ns"])
@pytest.mark.parametrize("rate", [1_000_000_000, 500_000_000])
def test_whole_ns_prints_keep_their_rate(rate, fmt, origin):
    """Times on whole nanoseconds: 1 GHz reads 1 GHz and 500 MHz keeps 500 MHz, whatever the
    origin. A grid of twice the step holds every whole-ns time only at the ends of its
    interval (`_ties`), so it does not displace the print step's grid."""
    rng = np.random.default_rng(31)
    pos = np.cumsum(rng.integers(2, 40, 500))
    ns = [round(origin * 1e9) + int(p) * (10 ** 9 // rate) for p in pos]
    cells = ([str(t) for t in ns] if fmt == "ns" else
             [(f"{t / 1e9:.9f}" if fmt == "%.9f" else f"{t / 1e9:.15g}") for t in ns])
    unit = Fraction(1, 10 ** 9) if fmt == "ns" else Fraction(1)
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    r = read({"a": v}, {"a": tc.precision(float(v[0]))}, unit)
    assert r.rate_hz == rate, r
    if r.how == "guessed":
        assert rate in named_rates(r.notes[0]), r.notes


@pytest.mark.parametrize("decimals", [9, 12])
@pytest.mark.parametrize("rate", [12_288_000, 48_000_000, 96_000_000, 491_520_000])
def test_a_fixed_print_with_its_trailing_zeros_stripped_reads_its_rate(rate, decimals):
    """Each cell's interval is at least its own printed last place, and the column's finest
    place bounds every cell (`Precision` `significant` with `decimals`): a fixed print with
    trailing zeros stripped, from t = 0, reads its true rate or a guess naming it."""
    rng = np.random.default_rng(7)
    pos = np.cumsum(rng.integers(2, 40, 600))
    cells = []
    for p in pos.tolist():
        c = f"{p / rate:.{decimals}f}".rstrip("0")
        cells.append(c[:-1] if c.endswith(".") else c)
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    prec = tc.precision(float(v[0]))
    assert prec.kind == "significant" and prec.decimals == decimals
    r = read({"a": v}, {"a": prec}, Fraction(1))
    assert r.rate_hz == rate or (r.how == "guessed" and rate in named_rates(r.notes[0])), r


@pytest.mark.parametrize("digits", [11, 17])
def test_a_column_of_one_decimal_count_is_fixed_whatever_its_digits(digits):
    """Every cell with the same decimals and no exponent: fixed, at 16 or more significant
    digits too; decimals that vary make it `significant` at its finest place."""
    tc = TimeCells()
    tc.add(["20000.00000012207", "0.00000000000"] if digits == 17 else ["1.5", "2.25"])
    p = tc.precision(0.0)
    assert (p.kind, p.digits) == (("fixed", 11) if digits == 17 else ("significant", 3))


def test_time_cells_classify_any_width_in_bounded_chunks(monkeypatch):
    """A cell as long as a line allows among short ones: `TimeCells` reads the same print
    from it as from the cells one by one, and never builds an array of more than
    `_CELL_CHARS` characters."""
    widths = []
    chunk = TimeCells._chunk

    def spy(self, a):
        widths.append(a.size * a.dtype.itemsize // 4)
        return chunk(self, a)
    monkeypatch.setattr(TimeCells, "_chunk", spy)
    cells = [f"{k * 1e-8:.11f}" for k in range(50_000)] + ["0.0000005" + "0" * 65_000]
    tc = TimeCells()
    tc.add(cells)
    assert max(widths) <= max(timebase._CELL_CHARS, 65_009), widths[:4]
    one = TimeCells()
    for c in cells[::997] + cells[-1:]:
        one.add([c])
    assert (tc.exponent, tc.decimals[1], tc.digits) == (one.exponent, one.decimals[1],
                                                         one.digits)


def test_a_coincidence_period_does_not_hide_the_grid_beside_it():
    """480 MHz, gaps of 1 to 8 samples, printed to the ns, with the first row on its own line:
    a fit that sits on 2 ns (a grid holding every whole-ns time at the ends of its interval)
    decides nothing, and each side of it is fitted again: the reading is 480 MHz."""
    case = Case(480_000_000, "zero", "dense", "%.9f").build()
    vals, prec, unit = printed(case)
    first = min(float(v.min()) for v in vals.values())
    lines = {"clock": vals["clock"][vals["clock"] > first], "data": vals["data"],
             "rest": np.array([first])}
    r = read(lines, {k: prec["clock"] for k in lines}, unit)
    assert r.rate_hz == 480_000_000 and r.how == "inferred", r


def test_a_time_far_before_the_rest_moves_nothing_and_says_so():
    """The first row 10**9 samples before the rest: the reading moves no time and gives no
    "moved" note."""
    rate = 48_000_000
    pos = np.concatenate([[0], 10 ** 9 + np.cumsum(np.random.default_rng(2).integers(2, 40, 600))])
    cells = [f"{p / rate:.12f}" for p in pos.tolist()]
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    r = read({"a": v}, {"a": tc.precision(float(v[0]))}, Fraction(1))
    assert r.moved == 0 and not any("moved" in n for n in r.notes), r.notes


def test_a_declared_rate_far_off_names_no_rate_when_the_times_give_none():
    """A typed rate most times are off, on times that give no rate of their own (two of them
    closer than the `MAX_RATE_HZ` period): the times off it are counted, and no inferred rate
    is named."""
    t = np.array([0.0, 0.2e-9, 0.4e-9, 0.6e-9, 0.6e-9 + 1e-16])
    r = infer_rate({"a": t}, precision={"a": Precision("fixed", 18)}, unit=Fraction(1),
                   source="x", declared=[Declared(Fraction(1_000_000_000), "typed")])
    assert r.off_grid >= 3 and len(r.notes) == 1 and "they give" not in r.notes[0], r.notes


def test_a_declared_rate_that_is_no_whole_rate_is_refused():
    with pytest.raises(ValueError, match="x: the sample rate 1.5 Hz from typed is not a whole"):
        infer_rate({"a": np.array([0.0, 1.0])}, precision={"a": Precision("fixed", 3)},
                   unit=Fraction(1), source="x", declared=[Declared(Fraction(3, 2), "typed")])


def test_a_grid_a_note_names_is_named_by_its_standard_multiple():
    """1 MHz times on every third sample with one stray half a sample off: read at 2 MHz, the
    grid that holds them all, with a note naming the grid the rest sit on by the rate `pick`
    reads for it, 1,000,000 Hz, not by the nearest whole rate of its own, 333,333 Hz."""
    r = check(Case(1_000_000, "zero", "x3", "repr", strays=1, stray_at=0.5).build())
    assert "1,000,000 Hz grid the rest sit on" in " ".join(r.notes), r.notes


@pytest.mark.parametrize("rate,origin,gaps,fmt", [(800_000_000, "t0", "random", "%g"),
                                                  (24_576_000, "t0", "dense", "%g"),
                                                  (600_000_000, "zero", "dense", "ms6"),
                                                  (750_000_000, "lead", "dense", "%.9f")])
def test_a_guess_reads_a_rate_whose_sample_is_under_the_level_bound(rate, origin, gaps, fmt):
    """A guess reads a rate whose sample is at most the bound the times put the shortest
    level at, still names the rate the guess would read without it, and states the rates
    the level allows, the true rate among them."""
    case = Case(rate, origin, gaps, fmt).build()
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    assert r.how == "guessed", r
    assert Fraction(1, r.rate_hz) <= case.level_bound(), r
    text = " ".join(r.notes)
    span = level_span(text)
    assert span is not None, text
    lo, hi = span
    assert lo <= rate <= hi and Fraction(1, lo) <= case.level_bound() < Fraction(1, lo - 1)
    assert check(case).rate_hz == r.rate_hz


def test_a_guess_still_names_a_rate_the_level_bound_shows_aliased():
    """Whole-ns times of a 600 MHz capture with one-sample levels: the level bound shows
    400 MHz aliased, so the guess does not read it, and still names it."""
    case = Case(600_000_000, "zero", "dense", "ms6").build()
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    assert case.shown_aliased(400_000_000) and r.rate_hz != 400_000_000, r
    assert {400_000_000, 600_000_000} <= set(named_rates(" ".join(r.notes))), r


def test_only_the_level_lines_bound_the_level():
    """Two times 2 ns apart on a line that is no level (`levels`) leave the level bound to
    the level lines."""
    case = Case(24_576_000, "t0", "dense", "%g").build()
    vals, prec, unit = printed(case)
    vals["rest"] = vals["clock"][0] + np.array([0.0, 2e-9])
    prec["rest"] = Precision("float", origin=float(vals["rest"][0]))
    alone = timebase._Lines(vals, prec, levels=["clock", "data"]).level_bound()
    assert alone == timebase._Lines({k: vals[k] for k in ("clock", "data")}, prec).level_bound()
    assert timebase._Lines(vals, prec).level_bound() < 3e-9 < alone


@pytest.mark.parametrize("rate,gaps,fmt,origin,strays", [
    (48_000_000, "x2", "%g", "lead", (3, 0.5, True)),
    (491_520_000, "x3", "%.9f", "zero", (3, 0.3, False))])
def test_a_moved_reading_reads_the_nicest_rate_near_its_grid(rate, gaps, fmt, origin, strays):
    """Times on every second or third sample with three strays: the grid the rest sit on is
    read at the nicest rate near it, the true rate's divisor, with the strays moved and
    counted, not at a rate the strays narrow it to."""
    k, at, late = strays
    case = Case(rate, origin, gaps, fmt, strays=k, stray_at=at, late=late).build()
    r = check(case)
    assert r.rate_hz == rate // case.gap_divisor and r.moved, r


_BEAT = re.compile(r"also allow ([\d,]+) Hz, whose grid moves ([\d,]+) time")


@pytest.mark.parametrize("rate", [48_000_000, 480_000_000])
def test_a_moved_reading_names_the_rate_whose_grid_moves_fewer(rate):
    """Times on every second sample with three strays half a sample off among the last,
    `%g`, from a lead-in: the reading is the true rate's divisor with the strays moved, and
    its note names the rate the pick reads, whose grid moves fewer times, with its count; the
    reading is never another rate silently."""
    case = Case(rate, "lead", "x2", "%g", strays=3, stray_at=0.5, late=True).build()
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    edges = (r.samples(vals["clock"]), r.samples(vals["data"]))
    why = acceptable(r.rate_hz, r.notes, case, edges)
    beat = _BEAT.search(" ".join(r.notes))
    assert r.rate_hz == rate // 2 and r.moved and beat, r.notes
    assert int(beat.group(1).replace(",", "")) != r.rate_hz, r.notes
    assert int(beat.group(2).replace(",", "")) < r.moved, r.notes
    assert kind(why, r.rate_hz, r.notes, case) != "silent", (why, r)



def _tie_cells(fmt: str, offset: int) -> Tuple[List[str], Fraction]:
    """(cells of one line printed with `fmt`, its print step in the unit): even step counts
    from `offset` units, with one gap of a single step."""
    pos = 2 * np.cumsum(np.random.default_rng(3).integers(1, 9, 64))
    pos[21:] -= pos[21] - pos[20] - 1                     # one gap of one step
    if fmt == "%g":                                       # six significant digits
        return ["{:g}".format(int(k) / 10 ** 11) for k in (pos + 200_000).tolist()], \
            Fraction(1, 10 ** 11)
    places = {"%.9f": 9, "us3": 3, "ms6": 6, "%.12f": 12}[fmt]
    out = []
    for k in (pos + offset * 10 ** places).tolist():
        q, r = divmod(int(k), 10 ** places)
        out.append(f"{q}.{r:0{places}d}")
    return out, Fraction(1, 10 ** places)


@pytest.mark.parametrize("fmt", ["%.9f", "us3", "ms6", "%.12f", "%g"])
@pytest.mark.parametrize("offset", [0, 1, 1234])
def test_a_level_at_a_print_tie_allows_the_rate_that_printed_it(fmt, offset):
    """Two changes of a line one print step apart, each at the far end of its interval (the
    true level two steps, one sample of the rate of two steps): the level bound does not show
    that rate aliased, and the rates the level allows start at or under it."""
    cells, step = _tie_cells(fmt, offset)
    tc = TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    lines = timebase._Lines({"a": v}, {"a": tc.precision(float(v[0]))})
    unit = Fraction(_UNIT.get(fmt, 1))
    assert not lines.shown_aliased(float(2 * step)), (lines.level_bound(), float(2 * step))
    span = timebase._level_range(lines, unit)
    rate = 1 / (2 * step * unit)
    assert span is not None and span[0] <= rate, (span, rate)


@pytest.mark.parametrize("phase,fmt,origin", [(1 / 2, "%.9f", "zero"), (2 / 3, "us3", "t0"),
                                              (5 / 6, "%g", "lead")])
def test_a_grid_at_a_whole_divisor_of_a_standard_rate_is_read_at_it(phase, fmt, origin):
    """98.304 MHz (491.52 MHz / 5), gaps of 1 to 8 samples, every time at a phase of a sample:
    the grid every time sits on is read at its own whole rate, the standard rate's divisor,
    not at the standard rate."""
    r = check(Case(98_304_000, origin, "dense", fmt, phase=phase).build())
    assert r.rate_hz == 98_304_000, r

@pytest.mark.parametrize("phase,fmt,origin,gaps", [(1 / 3, "%.9f", "t0", "dense"),
                                                   (5 / 6, "ms6", "lead", "dense"),
                                                   (1 / 6, "us3", "zero", "random")])
def test_a_grid_whose_sample_is_two_print_steps_or_less_weighs_every_rate_holding_the_times(
        phase, fmt, origin, gaps):
    """800 MHz printed to the ns, at a phase of a sample: its grid (a period of 5/4 print
    steps) holds any whole-ns time, so the times cannot evidence it, and a 600 MHz grid holds
    them too. The reading is a guess naming 800 MHz, never 600 MHz read."""
    r = check(Case(800_000_000, origin, gaps, fmt, phase=phase).build())
    assert r.how == "guessed" and 800_000_000 in named_rates(" ".join(r.notes)), r



@dataclass
class _Built(Case):
    """A case of `n` clock gaps of `lo` to `hi` - 1 times `mult` samples, its data line a third
    of the clock's times, with one level of one sample when `short`, its times from `at`
    seconds."""
    at: float = 0.0
    lo: int = 1
    hi: int = 6
    mult: int = 1
    short: bool = False

    @property
    def t0(self) -> float:
        return self.at

    def build(self) -> "_Built":
        rng = np.random.default_rng(self.seed)
        clock = np.cumsum(rng.integers(self.lo, self.hi, self.n) * self.mult)
        data = np.sort(rng.choice(clock, max(2, self.n // 3), replace=False))
        if self.short:
            data = np.union1d(data, [clock[10], clock[10] + 1])
            clock = np.union1d(clock, [clock[10] + 1])
        self.lines = [clock.astype(np.int64), data.astype(np.int64)]
        return self


_NS_PRINT = list(itertools.product((480_000_000, 600_000_000, 750_000_000),
                                   ("%.9f", "us3", "ms6"), (0.0, 1.0, 1234.0), range(6)))


@pytest.mark.parametrize("rate,fmt,at,k", _NS_PRINT,
                         ids=[f"{r // 10 ** 6}M-{f}-at{a:g}-ph{k}" for r, f, a, k in _NS_PRINT])
def test_times_printed_to_the_ns_read_the_true_rate_or_a_guess_naming_it(rate, fmt, at, k):
    """Times printed to the ns at a rate whose sample is under two print steps, at a phase of
    k/6 of a sample, from 0, 1 or 1234 s, with a one-sample level: the grids of other rates
    hold every time too, so every rate of two significant digits whose grid holds them is
    weighed: the reading is the true rate or a guess naming it among its candidates, never
    another rate."""
    r = check(_Built(rate, print=fmt, phase=k / 6, at=at, short=True).build())
    assert _names(r, rate), r


def _names(r, rate: int) -> bool:
    """Whether the reading `r` is at `rate`, or names it: a guess among its candidates and in
    its note outside the range the shortest level allows."""
    if r.rate_hz == rate:
        return True
    return (r.how != "guessed" or rate in r.candidates) and names(r.notes, rate)


_STRAY_NS = list(itertools.product(("%.9f", "us3"), (0.0, 1234.0), (0, 2, 3), (True, False),
                                   ((1, 0.5, False), (3, 0.3, False), (3, 0.5, True))))


@pytest.mark.parametrize("fmt,at,k,short,stray", _STRAY_NS,
                         ids=[f"{p[0]}-at{p[1]:g}-ph{p[2]}-{'short' if p[3] else 'long'}-"
                              f"{p[4][0]}@{p[4][1]}" for p in _STRAY_NS])
def test_times_printed_to_the_ns_with_strays_are_never_another_rate_silently(fmt, at, k, short, stray):
    """480 MHz printed to the ns at a phase of k/6 of a sample, with one or three strays:
    a moved reading weighs the same rates as a clean one, so it is never another rate
    silently."""
    n, sa, late = stray
    case = _Built(480_000_000, print=fmt, phase=k / 6, at=at, short=short, strays=n,
                  stray_at=sa, late=late).build()
    size = case.lines[0].size
    first = size - n - 2 if late else 2
    case.stray_pos = [(0, i) for i in range(first, first + n) if i not in (10, 11)]
    r = read(*printed(case))
    why = acceptable(r.rate_hz, r.notes, case)
    assert kind(why, r.rate_hz, r.notes, case) != "silent", (why, r)


# strays 0.3 of a sample off among ten times are left out: ten times the rate holds them
_SHORT_STRAYS = [p for p in itertools.product((12_288_000, 48_000_000, 100_000_000, 245_760_000),
                                              ("random", "dense"), ("%.12g", "repr"), (10, 30),
                                              (0.0, 1 / 3), (1, 2, 3), (0.5, 0.3))
                 if (p[3], p[6]) != (10, 0.3)
                 and Case(p[0], "zero", p[1], p[2], n=p[3], strays=p[5], stray_at=p[6],
                          phase=p[4]).build().nyquist]


@pytest.mark.parametrize("rate,gaps,fmt,n,phase,k,at", _SHORT_STRAYS,
                         ids=[f"{p[0] // 1000}k-{p[1]}-{p[2]}-n{p[3]}-ph{p[4]:.2f}-{p[5]}@{p[6]}"
                              for p in _SHORT_STRAYS])
def test_a_short_capture_with_strays_names_both_rates(rate, gaps, fmt, n, phase, k, at):
    """n times at R with one to three strays half a sample off are the times of 2R with
    those edges on odd samples: a reading at 2R holding every time names R with the times
    its grid moves, a reading at R counts the strays moved; either is acceptable, never
    silent. So are strays 0.3 of a sample off among 30 times. Each capture meets the Nyquist
    criterion."""
    check(Case(rate, "zero", gaps, fmt, n=n, strays=k, stray_at=at, phase=phase).build())


_SHORT_X7 = list(itertools.product((100_000_000, 245_760_000, 250_000_000, 500_000_000),
                                   PRINTS, (0.0, -0.012345678), (6, 10, 16, 30), (1, 2)))


@pytest.mark.parametrize("rate,fmt,at,n,seed", _SHORT_X7,
                         ids=[f"{p[0] // 1000}k-{p[1]}-at{p[2]:g}-n{p[3]}-s{p[4]}"
                              for p in _SHORT_X7])
def test_a_short_capture_on_every_seventh_sample_names_the_standard_rate(rate, fmt, at, n,
                                                                         seed):
    """n times 7, 14 or 21 samples apart at a standard rate: the grid, a seventh of it, is no
    whole rate, and a short capture's interval of it can also hold a round rate at a coarser
    multiple of the grid; the standard rate is then read, or named beside it, a guess's
    among its candidates. A print too coarse to place a sample (`Case.coarse`) is a guess,
    unless the standard rate's grid holds every time inside its interval, which the other
    rates holding them by the print do not decide against: that rate is then read."""
    case = _Built(rate, print=fmt, at=at, n=n, seed=seed, lo=1, hi=4, mult=7).build()
    r = read(*printed(case))
    if case.coarse:
        assert (r.how == "guessed" and acceptable(r.rate_hz, r.notes, case) is None
                or r.rate_hz == rate and acceptable(r.rate_hz, r.notes, case) is None), r
    else:
        assert _names(r, rate), r


@pytest.mark.parametrize("fmt", ["us3", "ms6", "%g"])
def test_a_grid_whose_sample_is_the_print_step_is_a_guess_naming_it(fmt):
    """1 GHz on every third sample printed to the ns: the grid's sample is the print step,
    so it holds any time printed and the times cannot evidence it over the other rates
    holding them; the reading is a guess naming 1 GHz."""
    r = read(*printed(_Built(1_000_000_000, print=fmt, lo=1, hi=2, mult=3).build()))
    assert r.how == "guessed" and _names(r, 1_000_000_000), r


def test_the_oracle_takes_no_candidate_from_the_level_range():
    """A guess note holding the true rate only inside the range the shortest level allows
    names no candidate holding it: the oracle rejects it, and accepts the same note once it
    names the true rate."""
    case = _Built(480_000_000, print="%.9f", phase=2 / 6, at=1234.0, short=True).build()
    note = ("the times do not tell the sample rate; it is guessed as 760,000,000 Hz (it holds "
            "every time). The times also allow 970,000,000 Hz, 520,000,000 Hz{}. The shortest "
            "level of the times allows a rate from 333,234,658 to 1,000,000,000,000,000 Hz. "
            "The rate may also be any whole multiple of a rate named here, when the times "
            "fall only on every few samples. Set the rate in the Open Capture dialog if it "
            "is another")
    why = acceptable(760_000_000, [note.format(" and 1 more rate")], case)
    assert why is not None and "names neither 480,000,000 Hz" in why, why
    assert acceptable(760_000_000, [note.format(" and 480,000,000 Hz")], case) is None




_MOVED = ("{} of the 300 times are off the {} Hz grid the rest sit on: each is moved to the "
          "nearest sample.{} Set the rate in the Open Capture dialog to read them at another")


_TOKENS = [(200_000_000, "random", "100,000,000 Hz", "b", None),
           (200_000_000, "random", "100,000,000 Hz", "b", "count"),
           (200_000_000, "random", "100,000,000 Hz", "b", "rate"),
           (100_000_000, "random", "", "c", None), (100_000_000, "random", "", "c", "count"),
           (50_000_000, "x2", "", "h", None), (50_000_000, "x2", "", "h", "count")]


@pytest.mark.parametrize("rate,gaps,named,clause,inside", _TOKENS,
                         ids=[f"{p[3]}-{p[4] or 'whole'}" for p in _TOKENS])
def test_the_oracle_matches_a_rate_or_a_count_only_as_a_whole_token(rate, gaps, named, clause,
                                                                     inside):
    """A moved reading's note passes the (b), (c) or (h) clause only when it names the true
    rate and the off count as whole tokens: with either one alone inside a larger number
    (`inside`), it fails."""
    case = Case(100_000_000, "zero", gaps, "repr", strays=3, stray_at=0.3).build()
    count = "13" if inside == "count" else "3"
    if named and inside == "rate":
        named = "100,000,000,000 Hz"
    also = (f" The times also allow {named}, whose grid moves {count} times." if named
            else " The rate may also be any whole multiple of the rate read." if clause == "h"
            else "")
    note = _MOVED.format(count, f"{rate:,}", also)
    assert (acceptable(rate, [note], case) is None) == (inside is None), note


@pytest.mark.parametrize("fmt,at", [("%.9f", -0.012345678), ("%.12g", 1.0)])
def test_a_guess_keeps_the_rates_the_times_allow_beside_its_grids(fmt, at):
    """200 MHz on every 11th sample, ten times: the grids found are ambiguous already, and
    the rates holding every time are named beside them, 200 MHz among them."""
    case = _Built(200_000_000, print=fmt, at=at, n=10, seed=3, lo=1, hi=4, mult=11).build()
    r = check(case)
    assert _names(r, 200_000_000), r


_IN_DOMAIN = [
    _Built(1_000_000_000, print="%.12g", n=16, seed=1, lo=1, hi=4, mult=11),
    _Built(1_000_000_000, print="repr", n=20, seed=2, lo=1, hi=4, mult=9),
    _Built(800_000_000, print="us3", at=-0.012345678, n=8, seed=2, lo=1, hi=4, mult=7),
    _Built(12_288_000, print="%g", at=-0.012345678, n=16, seed=2, lo=1, hi=4, mult=5),
    _Built(900_000_000, print="%.9f", phase=1 / 12, n=30, short=True, lo=2, hi=40),
    _Built(200_000_000, print="repr", n=6, seed=1, lo=1, hi=4, mult=5),
    _Built(300_000_000, print="us3", at=-0.012345678, n=6, seed=2, lo=1, hi=4, mult=5),
]


@pytest.mark.parametrize("case", _IN_DOMAIN, ids=["1G-x11", "1G-x9", "800M-x7", "12288k-x5",
                                                   "900M-ns", "200M-x5", "300M-x5"])
def test_a_guess_names_an_in_domain_true_rate_inside_its_cap(case):
    """A guess among many rates holding the times names them by the rate domain: the
    standard rates, then the rates of fewer significant digits, then the higher rate, each
    standard rate and `NAMED` more; a standard or round true rate is named in the note, not
    counted past them. A reading
    is acceptable."""
    r = check(case.build())
    assert r.how != "guessed" or _names(r, case.rate), r


def test_a_guess_names_a_rate_a_standard_rate_is_a_multiple_of_inside_its_cap():
    """24.576 MHz on every ninth sample, twenty times printed with `%g`: among the many rates
    holding the times, a guess names 8.192 MHz, of which the standard 24.576 MHz is a whole
    multiple, ahead of the round rates no standard rate is a multiple of."""
    case = _Built(24_576_000, print="%g", at=-0.012345678, n=20, seed=1, lo=1, hi=4, mult=9)
    r = check(case.build())
    assert r.how == "guessed" and _names(r, 8_192_000), r


_BEAT_NOTE = re.compile(r"The times also allow ([\d,]+) Hz, whose grid moves ([\d,]+) time")
_ALSO_ALLOW = re.compile(r"The times also allow")       # one rate named, or several


@pytest.mark.parametrize("n", [300, 3000])
def test_a_clean_capture_at_random_gaps_names_no_coarser_rate(n):
    """48 MHz at random gaps, sixty seeds: the grid of half the rate moves about half the
    times, far more than strays at the damage share give, so no reading names it."""
    named = []
    for seed in range(1, 61):
        r = read(*printed(Case(48_000_000, "zero", "random", "%.12g", n=n, seed=seed).build()))
        if _ALSO_ALLOW.search(" ".join(r.notes)):
            named.append((seed, r.notes))
    assert not named, named


@pytest.mark.parametrize("rate,origin,gaps,fmt,k,at,late,named", [
    (1_000_000, "t0", "random", "repr", 0, 0.0, False, None),
    (1_000_000, "zero", "x2", "%.9f", 0, 0.0, False, None),
    (1_000_000, "t0", "x3", "repr", 0, 0.0, False, None),
    (500_000_000, "zero", "x2", "%.9f", 1, 0.5, False, None),
    (1_000_000, "t0", "x100", "%g", 1, 0.5, False, (1_000_000, 1)),
    (3_072_000, "zero", "x100", "%g", 3, 0.5, True, (3_072_000, 3)),
])
def test_a_coarser_rate_is_named_only_when_its_moves_are_strays(rate, origin, gaps, fmt, k, at,
                                                                late, named):
    """A clean reading names a coarser rate with the times its grid moves only when strays at
    the damage share could move that many: about half the times moved is no such rate, a
    stray or three at half a sample are."""
    case = Case(rate, origin, gaps, fmt, strays=k, stray_at=at, late=late).build()
    r = check(case)
    m = _BEAT_NOTE.search(" ".join(r.notes))
    got = (int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))) if m else None
    assert got == named, r.notes


def test_times_printed_to_the_ns_weigh_the_two_digit_rates_from_an_eighth_of_a_ghz():
    """Times printed to the ns place a time at up to 1 GHz; against a grid that print is
    coarse for, the rates weighed are the standard rates from 125 MHz and every rate of two
    significant digits from an eighth of it, 125 MHz, up to it."""
    case = _Built(750_000_000, print="%.9f", short=True).build()
    vals, prec, unit = printed(case)
    lines = timebase._Lines(vals, prec)
    got = set(timebase._named_rates(lines, unit, [750_000_000]))
    two = {c * 10 ** 7 for c in range(10, 100)} | {c * 10 ** 6 for c in range(10, 100)}
    want = {r for r in two if 125_000_000 <= r < 1_000_000_000}
    std = set(timebase.STANDARD_RATES_HZ)
    assert want <= got and got - want - std <= {1_000_000_000}, sorted(got - want - std)


def test_a_guess_weighs_the_standard_rates_apart_from_the_named_rates_evidence():
    """600 MHz printed to the ns, thirty times at gaps of 2 to 39 samples with a one-sample
    level: a 400 MHz grid holds every time and so does 600 MHz on evidence over the named
    rates tried, the standard rates under an eighth of the print's rate apart; the reading is
    a guess naming 600 MHz."""
    r = check(_Built(600_000_000, print="%.9f", n=30, short=True, lo=2, hi=40).build())
    assert r.how == "guessed" and _names(r, 600_000_000), r


@pytest.mark.parametrize("seed", [1, 2])
def test_a_guess_weighs_every_standard_rate_a_time_can_be_placed_at(seed):
    """245.76 MHz on every seventh sample, six times printed with `%g` from 0 s: a guess
    weighs every standard rate whose sample is wider than every time's interval beside the
    named rates, and reads a standard rate holding every time."""
    r = check(_Built(245_760_000, print="%g", n=6, seed=seed, lo=1, hi=4, mult=7).build())
    assert r.how == "guessed" and r.rate_hz in timebase.STANDARD_RATES_HZ, r


def test_a_guess_names_the_coarser_rate_of_each_rate_holding_every_time():
    """100 MHz on every third sample, six times, two of them strays half a sample off: the
    times hold 200 MHz and its multiples, and 100 MHz with the two strays moved. A guess
    names the coarsest grid holding every time of each rate it names that holds them, and
    the rate that grid's coarser grids allow: 200 MHz and 100 MHz."""
    case = Case(100_000_000, "zero", "x3", "%g", n=6, strays=2, stray_at=0.5,
                phase=1 / 3).build()
    r = check(case)
    assert r.how == "guessed" and 200_000_000 in r.candidates, r
    assert _names(r, 100_000_000), r


_TIED = list(itertools.product((500_000_000, 750_000_000), ("random", "dense"), ("repr", "%.12g"),
                               ("zero", "t0"), (0.0, 1 / 3)))


@pytest.mark.parametrize("rate,gaps,fmt,origin,phase", _TIED,
                         ids=[f"{p[0] // 10 ** 6}M-{p[1]}-{p[2]}-{p[3]}-ph{p[4]:.2f}"
                              for p in _TIED])
def test_a_reading_names_every_coarser_rate_whose_grid_moves_the_fewest(rate, gaps, fmt,
                                                                        origin, phase):
    """Ten times at R with three strays 0.3 of a sample off: 10R holds every time, and the
    grids of 5R, 2R and R each move the three strays. A reading at 10R names every coarser
    rate whose grid moves that fewest, R among them, with the count."""
    case = Case(rate, origin, gaps, fmt, n=10, strays=3, stray_at=0.3, phase=phase).build()
    if not case.nyquist:
        pytest.skip("aliased")
    r = check(case)
    assert r.rate_hz == rate or names(r.notes, rate), r


_LATE_STRAY = list(itertools.product((1_000_000, 12_288_000, 48_000_000, 491_520_000),
                                     ("repr", "%.12g"), (9, 10, 11)))


@pytest.mark.parametrize("rate,fmt,n", _LATE_STRAY,
                         ids=[f"{p[0] // 1000}k-{p[1]}-n{p[2]}" for p in _LATE_STRAY])
def test_a_short_capture_with_a_stray_at_eleven_twentieths_names_the_true_rate(rate, fmt, n):
    """About ten times at R at random gaps, one late time 0.55 of a sample off: 20R holds
    every time, and R, 2R, 4R, 5R and 10R each move that one. The reading names R with the
    one time its grid moves."""
    case = Case(rate, "zero", "random", fmt, n=n, strays=1, stray_at=0.55, late=True).build()
    r = check(case)
    assert r.rate_hz == rate or names(r.notes, rate), r


_TIE_HELD = list(itertools.product(("%.9f", "us3"), (0.0, 1234.0), (0, 3, 7), (None, 0.5, 0.3)))


@pytest.mark.parametrize("fmt,at,k,stray", _TIE_HELD,
                         ids=[f"{p[0]}-at{p[1]:g}-ph{p[2]}-{p[3]}" for p in _TIE_HELD])
def test_a_grid_holding_the_times_by_print_ties_is_weighed_against_every_rate_holding_them(
        fmt, at, k, stray):
    """600 MHz printed to the ns, thirty times at gaps of 3 to 7 samples, at a phase of k/12
    of a sample, with one time 0.5 or 0.3 of a sample off or none: a 400 MHz grid holds every
    time, most only at an end of its printed interval, and so does 600 MHz. A grid held by
    ties is no evidence, so the reading is the true rate or a guess naming it."""
    case = _Built(600_000_000, print=fmt, phase=k / 12, at=at, n=30, lo=3, hi=8,
                  strays=0 if stray is None else 1, stray_at=stray or 0.0).build()
    if stray is not None:
        case.stray_pos = [(0, 3)]
    r = read(*printed(case))
    why = acceptable(r.rate_hz, r.notes, case)
    assert _names(r, 600_000_000), (why, r)


_ROUND_ALONE = list(itertools.product((300_000_000, 600_000_000, 800_000_000), (7, 11),
                                      ("%.9f", "us3"), (0.0, 1.0), (8, 10, 12), (1, 2, 3)))


@pytest.mark.parametrize("rate,mult,fmt,at,n,seed", _ROUND_ALONE,
                         ids=[f"{p[0] // 10 ** 6}M-x{p[1]}-{p[2]}-at{p[3]:g}-n{p[4]}-s{p[5]}"
                              for p in _ROUND_ALONE])
def test_a_short_capture_read_by_roundness_alone_is_never_another_rate_silently(
        rate, mult, fmt, at, n, seed):
    """A few times on every seventh or eleventh sample of a round rate, printed to the ns: the
    grid's interval is wide, and a round rate at a multiple of it may be read by its roundness
    alone. When the grid's own interval holds a rate about as round, or the rate has no
    trailing zero, the reading is a guess naming the rates and the grid's range; the reading
    is never another rate silently."""
    case = _Built(rate, print=fmt, at=at, n=n, seed=seed, lo=1, hi=4, mult=mult).build()
    vals, prec, unit = printed(case)
    r = read(vals, prec, unit)
    edges = None if r.how == "guessed" else (r.samples(vals["clock"]), r.samples(vals["data"]))
    why = acceptable(r.rate_hz, r.notes, case, edges)
    assert kind(why, r.rate_hz, r.notes, case) != "silent", (why, r)


def test_the_one_short_capture_the_roundness_rule_makes_a_disclosed_guess():
    """30 times at 3.072 MHz on even gaps, printed `%g`, with a lead and a third-of-a-sample
    phase: the grid read at 1.536 MHz is taken by roundness alone, and the k = 1 interval
    holds 307.2 kHz, about as round, so the reading is a guess at 1.536 MHz naming 307.2 kHz,
    the grid's exact range and that the rate may be any whole multiple of a rate named. The
    oracle judges it named, not passing: it is the only case of the short-capture families
    the rule leaves worse than a reading at the true rate's grid."""
    case = Case(3_072_000, "lead", "even", "%g", n=30, phase=1 / 3).build()
    r = read(*printed(case))
    assert (r.rate_hz, r.how) == (1_536_000, "guessed"), r
    (note,) = r.notes
    assert "The times also allow 307,200 Hz" in note and "the times sit on a grid from" in note
    assert "any whole multiple of a rate named here" in note


def test_a_note_lists_its_rates_by_one_rule_the_cap_and_the_count_of_the_rest():
    """The rates a moved or clean reading's note names (`_also`) and a guess names
    (`_guess_note`) are listed alike: each standard rate and up to `NAMED` more, with the
    count of the rest."""
    from swi3s_studio.ingest import timebase as tb
    rates = [123_456_000 + 1000 * i for i in range(tb.NAMED + 4)]
    listed = tb._listed(rates)
    assert listed.endswith("and 4 more rates") and f"{rates[tb.NAMED - 1]:,} Hz" in listed
    assert f" The times also allow {listed}," in tb._also((tuple(rates), 1))
    assert f" The times also allow {listed}." in tb._guess_note(1, "b", rates)


def test_a_note_shows_every_standard_rate_it_names_wherever_it_falls_in_the_order():
    """A note names each standard rate among its rates wherever the order puts it, and caps
    and counts only the others; a short capture at 12.288 MHz on every third sample with one
    late stray is read at 12.288 MHz or names 12,288,000 Hz in its note."""
    from swi3s_studio.ingest import timebase as tb
    others = [81_920_000 - 1000 * i for i in range(tb.NAMED + 2)]
    listed = tb._listed(others + [12_288_000])
    assert "12,288,000 Hz" in listed and listed.endswith("and 2 more rates")
    for fmt, n in (("repr", 9), ("repr", 11), ("%g", 10)):
        case = Case(12_288_000, "zero", "x3", fmt, n=n, strays=1, stray_at=0.55,
                    late=True).build()
        r = check(case)
        assert r.rate_hz == 12_288_000 or names(r.notes, 12_288_000), r.notes


def test_a_clean_reading_at_a_coarser_grid_is_built_in_one_place():
    """Every reading at the coarsest grid holding every time, the one whose note is
    `_divisor_note`, is built by `_coarser`: no other function of the engine calls it."""
    import ast
    import inspect

    from swi3s_studio.ingest import timebase as tb
    tree = ast.parse(inspect.getsource(tb))
    callers = {f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               for c in ast.walk(f) if isinstance(c, ast.Call)
               and isinstance(c.func, ast.Name) and c.func.id == "_divisor_note"}
    assert callers == {"_coarser"}


@pytest.mark.parametrize("rate, mult, fmt, at, n, seed, coarsest", [
    (24_576_000, 9, "us3", -0.012345678, 12, 3, 8_192_000),
    (24_576_000, 9, "%.9f", 0.0, 12, 1, 8_192_000),
    (12_500_000, 12, "%g", 0.0, 30, 1, 3_125_000),
    (12_500_000, 12, "repr", 0.0, 30, 2, 3_125_000),
])
def test_a_clean_reading_is_at_the_coarsest_grid_holding_every_time(rate, mult, fmt, at, n,
                                                                    seed, coarsest):
    """A clean reading is at the coarsest grid holding every time, whether or not a grid gives
    its rate, and its note names every whole multiple of it, the rate of the finer grid among
    them: gaps of `mult` samples of `rate` are the same bytes as a capture at `coarsest`, and
    the reading passes for both."""
    case = _Built(rate, print=fmt, at=at, n=n, seed=seed, lo=1, hi=4, mult=mult).build()
    r = check(case)
    assert r.rate_hz == coarsest and rate % coarsest == 0, r
    assert any(f"any whole multiple of {coarsest:,} Hz" in str(x) for x in r.notes), r.notes
    j = rate // coarsest
    twin = _Built(coarsest, print=fmt, at=at, n=n, seed=seed, lo=1, hi=4,
                  mult=mult // j).build()
    assert check(twin).rate_hz == coarsest


def _clean_x3_at_48_mhz():
    """48 MHz times on every third sample, as repr floats: their coarsest grid holding every
    time is 16 MHz."""
    vals, prec, unit = printed(Case(48_000_000, "zero", "x3", "repr", n=200).build())
    return timebase._Lines(vals, prec), unit


def _is_coarsest_clean(lines, unit, r):
    """Whether `r` is a clean reading at the coarsest grid holding every time, its note the
    divisor note."""
    rate = r.rate_hz
    p = 1 / (Fraction(rate) * unit)
    origin = timebase._origin(lines, Fraction(timebase._off_fixed(lines, Fraction(rate),
                                                                  unit)[1]), p)
    return (r.moved == r.off_grid == 0 and timebase._holds_every(lines, Fraction(rate), unit)
            and timebase._coarsest_of(lines, unit, rate, origin) == rate
            and r.notes == (timebase._divisor_note(rate, timebase._coarser_beat(
                lines, unit, rate, origin)),))


def test_a_nice_grid_holding_every_time_reads_its_coarsest_grid():
    """A moved outcome whose nicest near grid holds every time is a clean reading at the
    coarsest grid holding them: a fit near 47.999 MHz on 48 MHz times on every third sample
    reads 16 MHz."""
    from types import SimpleNamespace
    lines, unit = _clean_x3_at_48_mhz()
    pc = 1 / (Fraction(47_999_000) * unit)
    o = SimpleNamespace(grid=SimpleNamespace(poly=SimpleNamespace(centre=lambda: (pc, 0)),
                                             missed=SimpleNamespace(t=np.array([]))))
    own = timebase.RateReading(47_999_000, "inferred", None, None, 5, 5, 0, (), Fraction(0),
                               unit)
    r = timebase._nicest_moved(lines, unit, o, 47_999_000, 1, own)
    assert r is not None and r.rate_hz == 16_000_000 and _is_coarsest_clean(lines, unit, r), r


def test_a_checked_or_named_rate_holding_every_time_reads_its_coarsest_grid():
    """A reading that moves times, where a checked or named rate holds every time, becomes a
    clean reading at the coarsest grid holding them."""
    lines, unit = _clean_x3_at_48_mhz()
    read = timebase.RateReading(47_000_000, "inferred", None, None, 5, 5, 0, (), Fraction(0),
                                unit)
    r = timebase._fewer_moves(lines, unit, read, read)
    assert _is_coarsest_clean(lines, unit, r), r
