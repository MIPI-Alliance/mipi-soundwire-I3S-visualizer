"""Family tests of the timing model (`timing/timeline.py`, `timing/calculator.py`), over the
generator `tests/timing_inputs.py`.

Clock edge identity:
- every leg builds a timeline at every flight the page admits (to 40 UI: 10000 cm at 27 MHz);
- at each pin the clock's edges, the timeline's and those `clock_edges` adds, are numbered
  consecutively, their references exactly a UI apart, their polarities alternating, and edge n
  has one polarity at every pin;
- the flight oracle, independent of the timeline: the references of one edge at two pins are
  `j·t_PD + i·t_PD,mis` apart, j in −2..2 and i in {−1, 0, 1}, from the calculator's flights;
  flights below UI/2 are the control. At an even whole-UI flight an even fold keeps both the
  multiple and the polarity, so the non-whole flights are the ones that cover a fold;
- a clock ramp built without its edge number is refused at build.

The gathered term's structure:
- every leg builds at every noise fraction and supply tolerance, under both joiners of a
  gathered bracket (" − " and " + ");
- a gathered term carries its crossings (`Term.parts`), one fewer than its factors, keyed by
  the two peripherals (P→P) or the two corners (keeper_Per); no other term carries any;
- on a " − " bracket, the control, its detections are labelled with the crossings its text
  names.
"""
from __future__ import annotations

import collections
import itertools
import math

import pytest
import timing_inputs as TI

from swi3s_studio.timing import CalcInputs, compute
from swi3s_studio.timing.timeline import (
    SUPPORTED_LEGS,
    LegTimeline,
    Ramp,
    _Builder,
    clock_edges,
    leg_timeline,
)

_EPS = 1e-6


def _ref(tl: LegTimeline, r: Ramp) -> float:
    return r.start_ns + tl.clock_ref_frac[r.rising] * r.t_rf_ns


def _clock_faults(inp: CalcInputs, tl: LegTimeline) -> list[str]:
    """What breaks the clock-edge invariants and the flight oracle in `tl`."""
    clocks = [r for r in tl.ramps if r.signal == "clock"]
    if not clocks:
        return []
    ui = tl.ui_ns
    starts = [r.start_ns for r in tl.ramps if math.isfinite(r.start_ns)]
    lo = min(starts) - 3 * ui
    hi = max(r.start_ns + r.t_rf_ns for r in tl.ramps if math.isfinite(r.start_ns)) + 3 * ui
    faults: list[str] = []
    at: dict[str, dict[int, Ramp]] = {}
    for pin in sorted({r.pin for r in clocks}):
        edges = clock_edges(tl, pin, lo, hi)
        numbers = [r.clock_edge for r in edges]
        if None in numbers:
            faults.append(f"{pin}: an edge with no number")
            continue
        at[pin] = {r.clock_edge: r for r in edges}
        if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
            faults.append(f"{pin}: edges numbered {numbers}")
        for a, b in zip(edges, edges[1:]):
            if abs(_ref(tl, b) - _ref(tl, a) - ui) > _EPS:
                faults.append(f"{pin}: edges {a.clock_edge}, {b.clock_edge} not a UI apart")
            if a.rising == b.rising:
                faults.append(f"{pin}: edges {a.clock_edge}, {b.clock_edge} one polarity")
    flights = {j * inp.t_PD_ns() + i * inp.t_PD_mis_ns()
               for j in range(-2, 3) for i in (-1, 0, 1)}
    for p, q in itertools.combinations(sorted(at), 2):
        for n in sorted(set(at[p]) & set(at[q])):
            a, b = at[p][n], at[q][n]
            if a.rising != b.rising:
                faults.append(f"edge {n}: rising at {p} {a.rising}, at {q} {b.rising}")
            d = _ref(tl, b) - _ref(tl, a)
            if not any(abs(d - f) <= _EPS * max(1.0, abs(f)) for f in flights):
                faults.append(f"edge {n}: {p} → {q} {d:.6f} ns is no flight "
                              f"(t_PD {inp.t_PD_ns():.6f}, t_PD,mis {inp.t_PD_mis_ns():.6f})")
    return faults


def _check(points) -> tuple[int, list[str]]:
    """The leg-points built and the first fault of each failing one."""
    n, bad = 0, []
    for pt in points:
        for leg in SUPPORTED_LEGS:
            n += 1
            try:
                tl = leg_timeline(pt.inp, leg)
            except ValueError as e:
                if "does not apply" in str(e):
                    continue
                raise
            except AssertionError as e:
                bad.append(f"{leg} at {pt.flight_ui:g} UI, F {pt.inp.F_CLK_target_MHz:g}, "
                           f"{pt.inp.pp_placement}: {e}")
                continue
            faults = _clock_faults(pt.inp, tl)
            if faults:
                bad.append(f"{leg} at {pt.flight_ui:g} UI, F {pt.inp.F_CLK_target_MHz:g}, "
                           f"{pt.inp.pp_placement}: {faults[0]}")
    return n, bad


def _report(bad: list[str]) -> str:
    return f"{len(bad)} failing leg-points, first: " + "; ".join(bad[:5])


def test_every_leg_numbers_its_clock_edges_at_the_boundary_flights():
    pts = list(TI.boundary_inputs())
    assert max(p.flight_ui for p in pts) == 40.0
    assert any(p.flight_ui > 0.5 for p in pts)
    _, bad = _check(pts)
    assert not bad, _report(bad)


def test_every_leg_numbers_its_clock_edges_at_random_inputs():
    pts = list(TI.random_inputs(3311, 300))
    assert sum(p.flight_ui > 0.5 for p in pts) >= 30
    _, bad = _check(pts)
    assert not bad, _report(bad)


@pytest.mark.slow
def test_every_leg_numbers_its_clock_edges_over_the_full_grid():
    pts = [*TI.boundary_inputs(full=True), *TI.random_inputs(3311, 5500),
           *TI.random_inputs(85086, 5500)]
    _, bad = _check(pts)
    assert not bad, _report(bad)


def test_the_flight_oracle_holds_below_half_a_ui():
    """The control: flights below UI/2, where every edge is numbered from its own pin."""
    n, bad = _check(TI.control_inputs())
    assert n == 3400
    assert not bad, _report(bad)


def test_a_clock_ramp_without_its_edge_number_is_refused():
    b = _Builder(CalcInputs(), "MP_setup")
    with pytest.raises(TypeError, match="edge number"):
        b.ramp("clk@x", pin="Manager", signal="clock", lane="Man CLK", rising=True,
               role="late", start=0.0)
    r = b.ramp("data@x", pin="Manager", signal="data", lane="Man DATA", rising=True,
               role="late", start=0.0)
    assert r.clock_edge is None


# --- the gathered term's structure ------------------------------------------------------------
# A gathered term is the one crossing product two detections of one clock row fold into
# (`calculator._gather_lane_terms`): on the P→P legs and PP_contention keyed by the device,
# on keeper_Per with a conventional release by the corner. The noise fraction and the supply tolerance decide whether its
# bracket joins with " − " or " + ".
_ALPHAS = (0.0, 0.10, 0.12, 0.19, 0.20, 0.24, 0.25, 0.30)
_DELTAS = (0.0, 0.05, 0.10)
_SPEC_PAIRS = (("SWI3S_PHY2", "SWI3S_PHY2"), ("SWI3S_PHY1", "SWI3S_PHY1"),
               ("SWI3S_PHY2_PROP", "SWI3S_PHY2"), ("SWI3S_PHY2_EDE", "SWI3S_PHY2"),
               ("SWI3S_PHY2", "SW13_1V2"))
_GATHERED_BY = {"PP_setup": "device", "PP_setup_ho": "device", "PP_hold": "device",
                "PP_hold_ho": "device", "PP_contention": "device", "keeper_Per": "corner"}
_KEYS = {"device": {"A", "B"}, "corner": {"late", "early"}}


def _gathered_points(full: bool):
    k = 0
    for a, d, place in itertools.product(_ALPHAS, _DELTAS, TI.PLACEMENTS):
        rot = list(itertools.product(_SPEC_PAIRS, TI.EDES))
        for (ms, ps), (me, pe) in (rot if full else [rot[k % len(rot)]]):
            k += 1
            yield CalcInputs(V_noise_pp_frac=a, V_SEOS_tol_frac=d, pp_placement=place,
                             Man_spec=ms, Per_spec=ps, Man_ede=me, Per_ede=pe)


def _gathered_faults(inputs) -> tuple[collections.Counter, list[str]]:
    joiners: collections.Counter = collections.Counter()
    bad: list[str] = []
    for inp in inputs:
        try:
            bds = compute(inp).breakdowns
        except ValueError as e:
            # A threshold the noise and tolerance push past the rail: refused, not drawn.
            assert "never crosses" in str(e), e
            continue
        for leg in SUPPORTED_LEGS:
            if bds[leg].not_applicable:
                continue
            gathered = [i for i, t in enumerate(bds[leg].terms) if t.parts]
            where = (f"{leg} at α {inp.V_noise_pp_frac:g}, δ {inp.V_SEOS_tol_frac:g}, "
                     f"{inp.pp_placement}, {inp.Man_spec}/{inp.Per_spec}")
            try:
                tl = leg_timeline(inp, leg)
            except (AssertionError, KeyError) as e:
                bad.append(f"{where}: {type(e).__name__} {e}")
                continue
            if leg not in _GATHERED_BY or (leg == "keeper_Per" and inp.Per_ede):
                if gathered:
                    bad.append(f"{where}: an unexpected gathered term")
                continue
            if len(gathered) != 1:
                bad.append(f"{where}: {len(gathered)} gathered terms")
                continue
            g = gathered[0]
            term = bds[leg].terms[g]
            key = _GATHERED_BY[leg]
            joiners[" + " in term.symbol] += 1
            if len(term.parts) != len(term.factors) - 1:
                bad.append(f"{where}: {len(term.parts)} parts for {term.factors}")
            if {getattr(c, key) for c in term.parts} != _KEYS[key]:
                bad.append(f"{where}: parts keyed {[getattr(c, key) for c in term.parts]}")
            if any(t.parts for i, t in enumerate(bds[leg].terms) if i != g):
                bad.append(f"{where}: parts on an ungathered term")
            assert tl.whole is not None
            labels = sorted(sp.label for ch in tl.whole.chains for sp in ch.spans
                            if sp.term == g)
            if " − " in term.symbol:
                # The control: the labels the bracket's own text names.
                head, _, lane = term.symbol.partition(" · ")
                want = sorted(f"{p} · {lane}" for p in head.strip("()").split(" − "))
                if labels != want:
                    bad.append(f"{where}: detections labelled {labels}, not {want}")
    return joiners, bad


def test_every_gathered_term_carries_its_crossings():
    joiners, bad = _gathered_faults(_gathered_points(full=False))
    assert joiners[True] and joiners[False], joiners
    assert not bad, f"{len(bad)} failing leg-points, first: " + "; ".join(bad[:5])


@pytest.mark.slow
def test_every_gathered_term_carries_its_crossings_over_the_full_grid():
    _, bad = _gathered_faults([*_gathered_points(full=True),
                               *(p.inp for p in TI.random_inputs(3311, 5500))])
    assert not bad, f"{len(bad)} failing leg-points, first: " + "; ".join(bad[:5])


def test_a_clock_edge_of_the_wrong_polarity_is_refused_naming_the_leg(monkeypatch):
    """`complete_clock` raises AssertionError, naming the leg, where two clock edges' numbers
    and polarities disagree."""
    from swi3s_studio.timing import timeline
    monkeypatch.setattr(timeline, "_rising", lambda known, known_n, n: not known.rising)
    with pytest.raises(AssertionError, match=r"MP_setup: clock edge .* wrong polarity"):
        leg_timeline(CalcInputs(), "MP_setup")


def test_a_leg_with_no_gathered_term_says_so_naming_the_leg():
    """`_Builder.gathered` raises AssertionError, naming the leg, where no term is gathered."""
    with pytest.raises(AssertionError, match="MP_setup: no gathered term"):
        _Builder(CalcInputs(), "MP_setup").gathered()
