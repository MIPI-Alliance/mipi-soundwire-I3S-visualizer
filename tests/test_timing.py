"""Timing-mode tests.

- The TimingView renders its eleven headings over the 17 inequalities and the summary
  table, and its inputs round-trip through the workspace dict.
- Every displayed symbol follows one naming scheme and every crossing, ramp and anchor term
  names its edge; no leg reads, or moves with, a lane it
  has no business reading (`_LEGAL_LANES`); terms read in physical time order; P->P legs
  letter A as the driver and B as the sampler; the inequalities are numbered in display
  order; a click and the painted row agree.
- One supply per device, each leg at its worst assignment; the F_max column, and the toggle
  ceiling no UI-scaled leg's F_max passes (`toggle_ceiling_MHz`).
- A Manager that forces its keeper leaves keeper_Man not applicable and moves no other leg.
- A keeper leg's timeline draws the keeper's threshold at the corner the leg is priced on.

Run: QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 -m pytest tests/test_timing.py
"""
import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from swi3s_studio.timing import INEQUALITIES, CalcInputs, compute
from swi3s_studio.timing.spec_source import LaunchMode

pytestmark = pytest.mark.usefixtures("shared_compute")


def test_compute_defaults_shape():
    res = compute(CalcInputs())
    assert set(res.breakdowns) == set(INEQUALITIES)
    for ineq, b in res.breakdowns.items():
        assert b.terms, ineq
        assert b.is_setup == ("setup" in ineq)      # MP_setup, MP_setup_ho, PM_setup*
    assert res.binding_inequality in INEQUALITIES
    assert res.F_max_binding_MHz >= 0.0


@pytest.mark.parametrize("kw,match", [
    (dict(tRF_tolerance_frac=1.0), "per-edge slew tolerance"),
    (dict(tRF_tolerance_frac=1.5), "per-edge slew tolerance"),
    (dict(tRF_tolerance_frac=-0.01), "per-edge slew tolerance"),
    (dict(V_SEOS_tol_frac=1.0), "V_SEOS_tol_frac"),
    (dict(V_SEOS_tol_frac=1.5), "V_SEOS_tol_frac"),
    (dict(V_SEOS_tol_frac=-0.01), "V_SEOS_tol_frac"),
    (dict(Per_t_IS_max_ns=float("nan")), "Per_t_IS_max_ns"),
    (dict(tRF_Man_CLK_ns=float("nan")), "tRF_Man_CLK_ns"),
    (dict(handover_UIs=float("inf")), "handover_UIs"),
    (dict(Man_t_DD_floor_ns=float("inf")), "Man_t_DD_floor_ns"),
    (dict(F_CLK_target_MHz=0.0), "F_CLK_target_MHz"),
    (dict(vPCB_cm_per_ns=0.0), "vPCB_cm_per_ns"),
    (dict(V_SEOS_nom_V=0.0), "V_SEOS_nom_V"),
    (dict(duty_min=0.0), "duty_min"),
    (dict(duty_min=0.0, launch_mode=LaunchMode.CLK2), "duty_min"),
    (dict(duty_min=-0.1), "duty_min"),
    (dict(duty_min=0.6), "duty_min"),
    (dict(handover_UIs=-1.0), "handover_UIs"),
    (dict(tRF_Man_CLK_ns=-5.0), "tRF_Man_CLK_ns"),
    (dict(tRF_Man_DATA_ns=-0.1), "tRF_Man_DATA_ns"),
    (dict(tRF_Per_DATA_ns=-0.1), "tRF_Per_DATA_ns"),
    (dict(bus_length_cm=-10.0), "bus_length_cm"),
    (dict(vPCB_err_frac=-0.01), "vPCB_err_frac"),
    (dict(V_noise_pp_frac=-0.01), "V_noise_pp_frac"),
    (dict(t_keeper_ns=-2.0), "t_keeper_ns"),
])
def test_an_input_no_leg_can_be_evaluated_at_is_refused_with_a_value_error(kw, match):
    """`compute` refuses, with a ValueError naming the input, a number that is not finite, a
    per-edge slew tolerance or supply tolerance outside [0, 1), a clock rate, trace velocity
    or nominal supply that is not positive, a duty floor outside (0, 0.5], a negative
    handover UI count, and a negative slew, bus length, trace mismatch, noise fraction or
    keeper response; the Timing view shows that message in place of the margins. A slew
    tolerance just below 100 %, a zero supply tolerance, a duty floor of one half, zero
    handover UIs and a zero bus length, mismatch, noise fraction and keeper response are
    still evaluated."""
    with pytest.raises(ValueError, match=match):
        compute(CalcInputs(**kw))
    assert compute(CalcInputs(tRF_tolerance_frac=0.99)).breakdowns
    assert compute(CalcInputs(V_SEOS_tol_frac=0.0)).breakdowns
    assert compute(CalcInputs(duty_min=0.5, handover_UIs=0.0)).breakdowns
    assert compute(CalcInputs(bus_length_cm=0.0, vPCB_err_frac=0.0, V_noise_pp_frac=0.0,
                              t_keeper_ns=0.0)).breakdowns


def test_a_tie_between_supply_assignments_is_one_to_the_rounding_of_its_sums():
    """`compute` keeps, of the runs whose margins are within 1e-12 ns of a leg's least, one
    whose case is the leg's first (`_worse_case`) where there is one, as `_worse_case` does
    between polarities. Checked where PM_hold's runs tie to the last bit and the exact least is
    the leg's second case."""
    from dataclasses import replace

    from swi3s_studio.timing.calculator import _compute_at

    def second(b):
        return ((b.sampling_rising is not None and b.sampling_rising == b.is_setup)
                or b.closing_rising is False)

    for inp in (CalcInputs(tRF_Man_CLK_ns=3.0, tRF_Man_DATA_ns=5.0, tRF_Per_DATA_ns=3.0,
                           V_noise_pp_frac=0.0, tRF_tolerance_frac=0.0, bus_length_cm=0.0,
                           handover_UIs=0.0), CalcInputs()):
        lanes = inp.fast_edge_lanes()
        edges = [frozenset(), frozenset(lanes)] if lanes else [frozenset()]
        runs = [_compute_at(replace(inp, fast_data_edge=e), s)
                for e in edges for s in inp.supply_corners()]
        reported = compute(inp).breakdowns
        for leg in INEQUALITIES:
            least = min(r.breakdowns[leg].margin_ns for r in runs)
            tied = [r.breakdowns[leg] for r in runs
                    if r.breakdowns[leg].margin_ns <= least + 1e-12]
            assert reported[leg].margin_ns <= least + 1e-12, leg
            if any(not second(b) for b in tied):
                assert not second(reported[leg]), (leg, inp)


def test_a_clocked_manager_launch_carries_its_placement_note_on_every_leg():
    """A clocked Manager t_DD or t_ZD placed off its row's value says so wherever it is
    shown: every `Man_t_DD` and `Man_t_ZD` term carries one note, the setup and hold legs',
    the keeper's and an EndDriveEarly release's alike."""
    for ede in (False, True):
        inp = CalcInputs(launch_mode=LaunchMode.CLK4, Man_t_DD_max_ns=9.0,
                         Man_t_DD_floor_ns=9.0, F_CLK_target_MHz=12.288, Man_ede=ede)
        notes: dict[str, set[str]] = {}
        legs: dict[str, set[str]] = {}
        for leg, b in compute(inp).breakdowns.items():
            for t in b.terms:
                if t.symbol in ("Man_t_DD", "Man_t_ZD"):
                    notes.setdefault(t.symbol, set()).add(t.note)
                    legs.setdefault(t.symbol, set()).add(leg)
        assert len(notes["Man_t_DD"]) == 1 and "snapped" in next(iter(notes["Man_t_DD"]))
        assert len(notes["Man_t_ZD"]) == 1 and next(iter(notes["Man_t_ZD"]))
        assert ("MP_contention" if ede else "keeper_Man") in legs["Man_t_DD"], legs


def test_the_lane_decomposition_check_scales_with_the_slews():
    """The check that each displayed `coefficient · t_RF` equals the envelope's ns value is
    relative to the values, so a slew far past the spin boxes' range is evaluated rather than
    refused for its rounding."""
    r = compute(CalcInputs(tRF_Man_CLK_ns=1e7, tRF_Man_DATA_ns=1e7, tRF_Per_DATA_ns=7e6))
    assert set(r.breakdowns) == set(INEQUALITIES)


@pytest.mark.gui
def test_view_renders_and_roundtrips():
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    # The summary names the setup and hold directions.
    txt = tv.summary_text()
    for label in ("1) Manager Setup for Peripheral", "3) Manager Holding for Peripheral",
                  "5) Peripheral Setup for Manager", "7) Peripheral Holding for Manager"):
        assert label in txt, label
    # Eleven headings over the 17 inequalities (blank spacer rows sit between them). The
    # setup and hold headings carry two inequalities — the normal one and the handover
    # (t_ZD) variant — stacked under one title, each with an equation + Spec/Example rows.
    tops = [tv._tree.topLevelItem(i) for i in range(tv._tree.topLevelItemCount())]
    heads = [it for it in tops if it.text(0)]        # spacers have empty text

    def _plain(item):
        """A heading's title: its text less the span that washes it."""
        return re.sub(r"<[^>]+>", "", item.text(0))

    # SIX setup/hold headings — Manager/Peripheral, Peripheral/Manager and the two
    # peripherals, setup and hold each — then the three handover ones, then ONE
    # BUS KEEPER HEADING PER RELEASING DEVICE: the same single keeper (it is in the Manager,
    # {ASW3805}) asked about each device that can be the one letting go, so a fail names the
    # device to change instead of leaving two margins under one title.
    assert len(heads) == 11
    # TITLED FOR THE OBLIGATION, not the direction: each of these legs pairs one device's
    # output timing against another's receiver window. The REQUIREMENT names the leg rather
    # than the mechanism — "Setup", not "Launching", since the launch is a step on the way.
    # The P->P pair carries the same letters its terms do (A drives, B samples — see
    # test_A_drives_and_B_samples_on_every_pp_leg).
    assert [_plain(it) for it in heads if "Peripheral A" in _plain(it)] == \
        ["Peripheral A Setup for Peripheral B",
         "Peripheral A Holding for Peripheral B"]
    assert [_plain(it) for it in heads if _plain(it).startswith("Manager ")] == \
        ["Manager Setup for Peripheral", "Manager Holding for Peripheral"]
    assert [_plain(it) for it in heads
            if _plain(it).endswith("for Manager")] == \
        ["Peripheral Setup for Manager", "Peripheral Holding for Manager"]
    keeper_heads = [_plain(it) for it in heads if "Bus Keeper" in _plain(it)]
    assert keeper_heads == ["Bus Keeper — Manager Releasing",
                            "Bus Keeper — Peripheral Releasing"], keeper_heads
    setup_head = next(it for it in heads if "Setup" in _plain(it))
    assert _plain(setup_head) == "Manager Setup for Peripheral"
    assert setup_head.isExpanded()
    kids = [setup_head.child(c) for c in range(setup_head.childCount())]
    # Handover variant present (its equation swaps in t_ZD).
    assert any("ZD" in k.text(0) for k in kids)
    spec_rows = [k for k in kids if "Specification" in k.text(0)]
    assert len(spec_rows) == 2 and all(_fmax_shown(r) not in ("", "—") for r in spec_rows)

    # Corners are auto-selected (no pick UI); inputs() is the nominal midpoint, so
    # pin min == max to make the round-trip assertion exact.
    tv._min[("proposed", "bus length (cm)")].setValue(60.0)
    tv._max[("proposed", "bus length (cm)")].setValue(60.0)
    assert tv.inputs("proposed").bus_length_cm == 60.0
    # workspace round-trip
    # The P→P placement is a control-bar selector (not a corner row), so it needs its own
    # key; a workspace without the key falls back to "unknown" — each P→P leg at its own
    # worst end of the flight bracket.
    tv._pp_combo.setCurrentIndex(tv._pp_combo.findData("driver_far"))
    d = tv.to_dict()
    assert d["pp_placement"] == "driver_far"
    tv2 = TimingView()
    tv2.set_from_dict(d)
    assert tv2.inputs("spec").pp_placement == "driver_far"
    tv3 = TimingView()
    tv3.set_from_dict({k: v for k, v in d.items() if k != "pp_placement"})
    assert tv3.inputs("spec").pp_placement == "unknown"
    assert tv2.inputs("proposed").bus_length_cm == 60.0
    # Ramp models are shared across Spec/Example (one key each), and drive both.
    assert tv2.to_dict()["man_shape"] == d["man_shape"]
    assert tv2.inputs("spec").Man_shape == tv2.inputs("proposed").Man_shape


def test_the_toggle_ceiling_is_one_slowest_edge_per_shortest_half_period():
    """`toggle_ceiling_MHz` is 1000·duty_min / t_RF,max: the top of the slowest lane's spec
    range (8.3 ns on SWI3S, t_Slew_Clock's max on SoundWire), or a lane's row value above it."""
    from dataclasses import replace

    from swi3s_studio.timing.calculator import toggle_ceiling_MHz
    inp = CalcInputs()
    assert toggle_ceiling_MHz(inp) == pytest.approx(1000.0 * 0.45 / 8.3)
    assert toggle_ceiling_MHz(replace(inp, tRF_Per_DATA_ns=10.0)) == pytest.approx(45.0)
    assert toggle_ceiling_MHz(replace(inp, duty_min=0.5)) == pytest.approx(500.0 / 8.3)
    sw = replace(inp, Man_spec="SW13_1V2", Per_spec="SW13_1V2", tRF_Man_CLK_ns=3.0,
                 tRF_Man_DATA_ns=3.0, tRF_Per_DATA_ns=3.0)
    assert toggle_ceiling_MHz(sw) == pytest.approx(1000.0 * 0.45 / 5.0)
    assert toggle_ceiling_MHz(replace(sw, system_size="large")) == pytest.approx(75.0)


@pytest.mark.parametrize("mode", list(LaunchMode))
def test_no_ui_scaled_leg_reports_an_fmax_past_the_toggle_ceiling(mode):
    """A leg that passes up to the ceiling fails there, and its note names the ceiling with the
    numbers of its formula, 1000 × duty_min / t_RF,max; a leg with no UI-scaled part keeps inf
    or 0.0. MP_hold_ho at N_HO = 1 under the analog launch passes up to the ceiling."""
    import math

    from swi3s_studio.timing.calculator import toggle_ceiling_MHz
    inp = CalcInputs(launch_mode=mode)
    ceiling = toggle_ceiling_MHz(inp)
    res = compute(inp)
    for ineq, b in res.breakdowns.items():
        assert b.F_max_MHz <= ceiling or math.isinf(b.F_max_MHz), (ineq, b.F_max_MHz)
        at = math.isclose(b.F_max_MHz, ceiling, rel_tol=1e-12)
        assert at == ("toggle ceiling" in b.F_max_note), (ineq, b.F_max_note)
        if at:
            assert (f"1000 × 0.45 / t_RF,max = 1000 × 0.45 / 8.30 ns = {ceiling:.2f} MHz"
                    in b.F_max_note), (ineq, b.F_max_note)
    if mode is LaunchMode.ANALOG:
        assert res.breakdowns["MP_hold_ho"].F_max_MHz == pytest.approx(ceiling)
    assert res.breakdowns["PM_hold"].F_max_MHz == math.inf


@pytest.mark.parametrize("hi, quoted", [(100.0, "100 %"), (10000.0, "10000 %")])
def test_a_row_end_the_model_refuses_is_quoted_as_typed(hi, quoted):
    """The corner search checks each row's two ends first: a τ row of 0 % to `hi` is
    refused naming τ at `hi`, the value the row holds, not its midpoint, and not as a
    division by zero."""
    from swi3s_studio.timing.calculator import (
        INEQUALITIES,
        CalcRow,
        ParamRange,
        apply_row_picks,
        default_swi3s_rows,
        find_worst_corner_rows_all,
    )
    rows = [CalcRow(r.name, r.binds, ParamRange(0.0, hi / 200.0, hi / 100.0), r.linked_to,
                    r.is_window)
            if r.binds == ("tRF_tolerance_frac",) else r
            for r in default_swi3s_rows(lock_mgr_lanes=True)]
    base = apply_row_picks(CalcInputs(), rows,
                           {r.name: "typ" for r in rows if r.linked_to is None})
    with pytest.raises(ValueError, match=f"τ is {quoted};"):
        find_worst_corner_rows_all(INEQUALITIES, rows, base)


def test_every_corner_of_a_set_of_slew_rows_has_the_ceiling_of_their_slowest_edge():
    """With the three t_RF rows at 3-12 ns, every leg evaluated at its own worst corner,
    whatever slews that corner picks, has F_max at most 1000 × 0.45 / 12 = 37.5 MHz, and a
    leg stopped there says so with 12.00 ns."""
    import math

    from swi3s_studio.timing.calculator import (
        INEQUALITIES,
        CalcRow,
        ParamRange,
        apply_row_picks,
        default_swi3s_rows,
        find_worst_corner_rows_all,
        toggle_ceiling_MHz,
    )
    rows = [CalcRow(r.name, r.binds, ParamRange(3.0, 7.5, 12.0), r.linked_to, r.is_window)
            if r.name.startswith("t_RF") else r
            for r in default_swi3s_rows(lock_mgr_lanes=True)]
    base = apply_row_picks(CalcInputs(), rows,
                           {r.name: "typ" for r in rows if r.linked_to is None})
    picks = find_worst_corner_rows_all(INEQUALITIES, rows, base)
    stopped = []
    for leg in INEQUALITIES:
        inp = apply_row_picks(base, rows, picks[leg])
        assert toggle_ceiling_MHz(inp) == pytest.approx(37.5), leg
        b = compute(inp).breakdowns[leg]
        assert b.F_max_MHz <= 37.5 + 1e-9 or math.isinf(b.F_max_MHz), (leg, b.F_max_MHz)
        if math.isclose(b.F_max_MHz, 37.5, rel_tol=1e-12):
            stopped.append(leg)
            assert "/ 12.00 ns = 37.50 MHz" in b.F_max_note, (leg, b.F_max_note)
    assert {"PM_hold_ho", "MP_contention"} <= set(stopped), stopped


@pytest.mark.parametrize("kw", [{}, {"Man_ede": True, "Per_ede": True},
                                {"Man_spec": "SW13_1V2", "Per_spec": "SW13_1V2"},
                                {"launch_mode": LaunchMode.CLK4}],
                         ids=["default", "ede", "soundwire", "4x"])
def test_a_forced_keeper_leaves_keeper_man_not_applicable_and_moves_no_other_leg(kw):
    """`CalcInputs.Man_keeper_forced`: keeper_Man has no terms, an infinite margin and F_max
    and a reason; every other leg, keeper_Per included, keeps its terms, margin and F_max,
    and so, at these inputs, where keeper_Man does not bind, the binding rate is unchanged."""
    import math
    from dataclasses import replace
    inp = CalcInputs(**kw)
    free, forced = compute(inp), compute(replace(inp, Man_keeper_forced=True))
    k = forced.breakdowns["keeper_Man"]
    assert k.not_applicable and not k.terms
    assert k.margin_ns == math.inf and k.F_max_MHz == math.inf
    assert not free.breakdowns["keeper_Man"].not_applicable
    for ineq in INEQUALITIES:
        if ineq == "keeper_Man":
            continue
        a, b = free.breakdowns[ineq], forced.breakdowns[ineq]
        assert (a.margin_ns, a.F_max_MHz, [t.symbol for t in a.terms]) == (
            b.margin_ns, b.F_max_MHz, [t.symbol for t in b.terms]), ineq
    assert free.binding_inequality != "keeper_Man"
    assert forced.F_max_binding_MHz == free.F_max_binding_MHz


def test_a_forced_keeper_moves_the_binding_rate_off_keeper_man_where_it_binds(monkeypatch):
    """Where keeper_Man binds (`_BINDING_CASES` in tests/test_timing_fmax_rate.py) the free
    result binds on it at about 15.55 MHz; with the Manager forcing its keeper the binding
    moves to MP_setup at its own F_max, about 16.09 MHz. A leg that does not apply never
    bounds `F_max_binding_MHz` or names `binding_inequality`, whatever its rate bound reads."""
    from dataclasses import replace

    from swi3s_studio.timing.calculator import CalcResults
    inp = CalcInputs(Man_t_DZ_max_ns=0.0, Man_t_DD_min_ns=12.0, Man_t_DD_max_ns=21.0,
                     Per_t_DD_max_ns=6.0, Per_t_IS_max_ns=2.0, t_keeper_ns=4.0,
                     F_CLK_target_MHz=12.288)
    free, forced = compute(inp), compute(replace(inp, Man_keeper_forced=True))
    assert free.binding_inequality == "keeper_Man"
    assert free.F_max_binding_MHz == pytest.approx(15.55, abs=0.01)
    assert forced.binding_inequality == "MP_setup"
    assert forced.F_max_binding_MHz == forced.breakdowns["MP_setup"].F_max_MHz
    assert forced.F_max_binding_MHz == pytest.approx(16.09, abs=0.01)
    assert forced.F_max_binding_MHz > free.F_max_binding_MHz
    monkeypatch.setattr(CalcResults, "_rate_bound_MHz", staticmethod(
        lambda b: 0.0 if b.not_applicable else b.F_max_MHz))
    assert forced.binding_inequality == "MP_setup"
    assert forced.F_max_binding_MHz == pytest.approx(16.09, abs=0.01)


def test_the_binding_rate_at_own_corners_reads_each_leg_from_its_own_result():
    """`binding_at_own_corners` reads each leg from the result at its own corner, over the
    legs `F_max_binding_MHz` reads: given one result for every leg it is that result's
    `F_max_binding_MHz` and `binding_inequality`; given a leg a result where it binds lower,
    that leg and its rate; a Peripheral-to-Peripheral data leg or a leg that does not apply
    never binds, whatever its rate."""
    from dataclasses import replace

    from swi3s_studio.timing.calculator import binding_at_own_corners
    inp = CalcInputs(Man_t_DZ_max_ns=0.0, Man_t_DD_min_ns=12.0, Man_t_DD_max_ns=21.0,
                     Per_t_DD_max_ns=6.0, Per_t_IS_max_ns=2.0, t_keeper_ns=4.0,
                     F_CLK_target_MHz=12.288)
    free, forced = compute(inp), compute(replace(inp, Man_keeper_forced=True))
    assert binding_at_own_corners({leg: forced for leg in INEQUALITIES}) == (
        forced.F_max_binding_MHz, forced.binding_inequality)
    # keeper_Man binds lower in the free result than MP_setup does in the forced one.
    mixed = {leg: forced for leg in INEQUALITIES} | {"keeper_Man": free}
    assert binding_at_own_corners(mixed) == (free.breakdowns["keeper_Man"].F_max_MHz,
                                             "keeper_Man")
    # Read from the forced result, keeper_Man does not apply, so it does not bind.
    assert forced.breakdowns["keeper_Man"].not_applicable
    low = replace(free, breakdowns=free.breakdowns | {
        "PP_hold": replace(free.breakdowns["PP_hold"], F_max_MHz=0.0)})
    assert binding_at_own_corners(mixed | {"PP_hold": low}) == binding_at_own_corners(mixed)
    assert binding_at_own_corners({}) is None


def _fmax_shown(item) -> str:
    """The F_max a substitution row shows after its margin ("(F<sub>MAX</sub> …)"), or ""; the
    row's
    `_FMAX_ROLE` holds the same."""
    import re

    from swi3s_studio.ui.timing_view import _FMAX_ROLE
    assert "F_max" not in item.text(0), item.text(0)
    m = re.search(r" \(F<sub>MAX</sub> (.*)\)</td>", item.text(0))
    shown = re.sub(r"<[^>]+>", "", m.group(1)) if m else ""
    assert (item.data(0, _FMAX_ROLE) or "") == shown, (item.text(0), item.data(0, _FMAX_ROLE))
    return shown


def _shown_fmaxes(tv):
    """{(inequality, column): the F_max its substitution row shows, or ""} and {inequality:
    the summary's margin-table cells}."""
    from swi3s_studio.ui.timing_view import _heading_title
    tv.flush_recompute()
    shown: dict[tuple[str, str], str] = {}
    for i in range(tv._tree.topLevelItemCount()):
        head = tv._tree.topLevelItem(i)
        current = None
        for c in range(head.childCount()):
            kid = head.child(c)
            if "≥ 0" in kid.text(0):
                current = INEQUALITIES[int(kid.text(0).split(")")[0]) - 1]
            elif current:
                for col in ("Specification", "Example"):
                    if f"{col}:" in kid.text(0):
                        shown[current, col] = _fmax_shown(kid)
    # The margin table runs from the header to the first blank line; the "Terms" block follows.
    table = tv.summary_text().split("\n\n", 1)[0].splitlines()[1:]
    rows = {line.split(" | ")[0]: line.split(" | ") for line in table}
    return shown, {ineq: rows[_heading_title(ineq)] for ineq in INEQUALITIES}


@pytest.mark.gui
def test_f_max_shows_only_where_the_inequality_holds_a_ui_term():
    """A substitution row shows its column's worst-corner F_max only where that column's
    inequality holds a UI term with a nonzero coefficient (UI, or N·UI with N > 0); the
    summary's F_max cells read "—" where it does not, and so does their difference.

    On the default PHY2 page, whose Handover UI box is ticked, every inequality but the three
    plain holds (MP_hold, PM_hold, PP_hold) holds one and shows its F_max, among them
    MP_hold_ho's 1·UI; with the box cleared the six handover legs lose their 1·UI and MP_hold_ho
    and the other two handover holds show none.
    """
    import math

    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    assert tv._ho_ui_check.isChecked()

    def cell(x):
        return "" if not math.isfinite(x) else ("FAIL" if x <= 0 else f"{x:.3f} MHz")

    plain = {"MP_hold", "PM_hold", "PP_hold"}
    for ticked, without in ((True, plain),
                            (False, plain | {"MP_hold_ho", "PM_hold_ho", "PP_hold_ho"})):
        tv._ho_ui_check.setChecked(ticked)
        spec_w = tv._per_inequality_worst("spec")
        prop_w = tv._per_inequality_worst("proposed")
        shown, rows = _shown_fmaxes(tv)
        for ineq in INEQUALITIES:
            cells = rows[ineq]
            for col, worst, k in (("Specification", spec_w, 4), ("Example", prop_w, 5)):
                b = worst[ineq]
                has_ui = any(t.symbol == "UI" or t.symbol.endswith("·UI") for t in b.terms)
                if ineq in without:
                    assert not has_ui, (ticked, ineq, col)
                    assert shown[ineq, col] == "" and cells[k] == "—", (ticked, ineq, col)
                    assert cells[6] == "—", (ticked, ineq, cells)
                elif has_ui:
                    assert shown[ineq, col] == cell(b.F_max_MHz), (ticked, ineq, col)
                    assert cells[k] == tv._fmt_fmax(b.F_max_MHz), (ticked, ineq, cells)
        if ticked:
            assert {i for i in INEQUALITIES if shown[i, "Specification"]} \
                == set(INEQUALITIES) - plain
        else:
            assert shown["MP_hold_ho", "Specification"] == ""
    tv._ho_ui_check.setChecked(True)
    shown, _ = _shown_fmaxes(tv)
    assert shown["MP_hold_ho", "Specification"].endswith(" MHz"), shown["MP_hold_ho",
                                                                       "Specification"]


@pytest.mark.gui
def test_f_max_shows_where_a_clocked_manager_timing_makes_the_margin_rate_dependent():
    """A clocked Manager launch places Man_t_DD, Man_t_ZD and Man_t_DZ at a fraction of the
    UI, so a column whose inequality holds one of them at its corner shows its F_max as it
    would for a UI term, in the substitution row and the copied summary.

    Example column, 4x CLK at 12.288 MHz: with the Handover UI box ticked MP_hold shows
    "12.167 MHz" with its note as the tooltip, PM_hold and PP_hold none; with it cleared
    MP_hold_ho (Man_t_ZD) shows 12.167 MHz and PM_contention (Man_t_ZD) 6.310 MHz, while
    PP_contention, which reads no Manager timing, shows none. The Specification column is
    analog, so its plain holds still show none.
    """
    import math

    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv._launch_combo.setCurrentIndex(tv._launch_combo.findData("4x"))
    assert tv._fclk.value() == pytest.approx(12.288)
    clocked = {"Man_t_DD", "Man_t_ZD", "Man_t_DZ"}

    def cell(x):
        return "" if not math.isfinite(x) else ("FAIL" if x <= 0 else f"{x:.3f} MHz")

    for ticked, shows, none in (
            (True, {"MP_hold": "12.167 MHz"}, {"PM_hold", "PP_hold"}),
            (False, {"MP_hold": "12.167 MHz", "MP_hold_ho": "12.167 MHz",
                     "PM_contention": "6.310 MHz"},
             {"PM_hold", "PP_hold", "PM_hold_ho", "PP_hold_ho", "PP_contention"})):
        tv._ho_ui_check.setChecked(ticked)
        prop_w = tv._per_inequality_worst("proposed")
        shown, rows = _shown_fmaxes(tv)
        for ineq in INEQUALITIES:
            b = prop_w[ineq]
            rate_dependent = any(
                (t.symbol == "UI" or t.symbol.endswith("·UI") or t.symbol in clocked)
                and t.value_ns != 0.0 for t in b.terms)
            want = cell(b.F_max_MHz) if rate_dependent else ""
            assert shown[ineq, "Example"] == want, (ticked, ineq, shown[ineq, "Example"])
            assert rows[ineq][5] == (tv._fmt_fmax(b.F_max_MHz) if rate_dependent else "—"), \
                (ticked, ineq, rows[ineq])
        for ineq, f_max in shows.items():
            assert shown[ineq, "Example"] == f_max, (ticked, ineq, shown[ineq, "Example"])
            assert rows[ineq][5] == f_max.removesuffix(" MHz"), (ticked, ineq, rows[ineq])
        for ineq in none:
            assert shown[ineq, "Example"] == "" and rows[ineq][5] == "—", (ticked, ineq)
        for ineq in ("MP_hold", "PM_hold", "PP_hold"):
            assert shown[ineq, "Specification"] == "" and rows[ineq][4] == "—", (ticked, ineq)
    tv._ho_ui_check.setChecked(True)
    tv.flush_recompute()
    note = tv._worst["proposed"]["MP_hold"].breakdowns["MP_hold"].F_max_note
    assert note
    tips = [kid.toolTip(0) for i in range(tv._tree.topLevelItemCount())
            for head in [tv._tree.topLevelItem(i)]
            for kid in (head.child(c) for c in range(head.childCount()))
            if "Example:" in kid.text(0) and _fmax_shown(kid) == "12.167 MHz"]
    assert any(note in tip for tip in tips), tips


@pytest.mark.gui
def test_phy1_selector_reseeds_spec_and_persists():
    """PHY1 is chosen per side, via the spec selector — there is no PHY picker.

    PHY1 (the SWI3S specification §11.2, the "PHY1 & PHY2 Output Timing" table) has slower
    Peripheral output / high-Z timing and a lower F_CLK target; the shared PHY1&2 values
    (Man_t_DD, V thresholds, t_IS/t_IH) are unchanged. The selection round-trips via
    to_dict.
    """
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    # Defaults to PHY2 on both sides, with the PHY2 spec values.
    assert tv._man_spec_combo.currentData() == "SWI3S_PHY2"
    assert "PHY2" in tv._title.toolTip()
    assert (tv._min[("spec", "Per_t_DD")].value(),
            tv._max[("spec", "Per_t_DD")].value()) == (2.0, 20.0)

    # The Spec column is read-only; only the Example column is editable — both PHYs.
    assert tv._min[("spec", "Per_t_DD")].isReadOnly()
    assert not tv._min[("proposed", "Per_t_DD")].isReadOnly()

    # Switch BOTH sides to PHY1: only the three split output-timing rows and
    # F_CLK change. (Per-side mixing is covered in test_timing_cross_spec.)
    for combo in (tv._man_spec_combo, tv._per_spec_combo):
        combo.setCurrentIndex(combo.findData("SWI3S_PHY1"))
    assert "PHY1" in tv._title.toolTip()
    assert tv._fclk.value() == 6.6                                   # clock target
    for name, lo, hi in [("Per_t_DD", 14.0, 50.0),                   # output timing, PHY1
                         ("Per_t_ZD", 14.0, 50.0),
                         ("Man_t_ZD", 14.0, 30.0)]:
        assert tv._min[("spec", name)].value() == lo, name
        assert tv._max[("spec", name)].value() == hi, name
    # Shared PHY1&2 values are untouched by the switch.
    assert (tv._min[("spec", "Man_t_DD")].value(),
            tv._max[("spec", "Man_t_DD")].value()) == (7.0, 18.0)
    assert tv._max[("spec", "Per_t_IH")].value() == 4.5

    # The selection persists through the workspace dict.
    d = tv.to_dict()
    assert d["man_spec"] == "SWI3S_PHY1" and d["per_spec"] == "SWI3S_PHY1"
    tv2 = TimingView()
    tv2.set_from_dict(d)
    assert "PHY1" in tv2._title.toolTip()
    assert tv2._max[("spec", "Per_t_DD")].value() == 50.0
    # A legacy dict with no spec keys predates the selector → PHY2 both sides.
    for k in ("man_spec", "per_spec"):
        d.pop(k)
    tv3 = TimingView(); tv3.set_from_dict(d)
    assert tv3._man_spec_combo.currentData() == "SWI3S_PHY2"


@pytest.mark.gui
def test_every_displayed_symbol_follows_one_naming_scheme():
    """The vocabulary on the page, pinned.

    THIS IS THE STYLE GATE FOR NEW INEQUALITIES. A leg added later inherits the scheme by
    failing this test if it does not.

    The scheme, in one place because it is checked in one place:

      * A crossing is `X_<pair>[,<device>],<edge>[,slow|fast],<role> · <device>_t_RF,<LANE>`,
        its qualifiers in that order.
      * `<pair>` ∈ MP / PM / PP / K, named for a single crossing's direction, driver then
        receiver: a Peripheral's detection of the Manager's clock is `X_MP`
        (`calculator.clock_detection`), `X_PM` a Peripheral's data crossing at the
        Manager or a Sigma_cross,PM sum's addend, `X_PP` A's data crossing at B on a P→P data
        leg, on `Per_t_RF,DATA` only, and `X_K` the data's crossing of the keeper's threshold.
      * `<device>` is P→P's device letter: `A` or `B` on `X_MP` (A drives, B samples), `B` on
        `X_PP`. A leg with a single Peripheral carries none. The letter narrows the crossing,
        it never replaces the role.
      * `<edge>` IS MANDATORY: every crossing names the polarity of its edge, `rise` or
        `fall`, and a Sigma_cross,PM sum's two addends both carry the sum's case letters,
        the clock edge then the data edge, `rr` / `rf` / `fr` / `ff` (`X_PM` only). No
        polarity is implied by an unqualified symbol.
      * An EDGE QUALIFIER may sit between the polarity and the role: `slow` before `early`,
        `fast` before `late`. It names a clock detection on an edge two peripherals share
        whose slew factor is the other corner's, (1 + τ) for `slow` and (1 − τ) for `fast`
        (`calculator._role_on_edge`), so the symbol names a coefficient distinct from the
        corner's own. `fast` also sits before `late` on a data crossing whose slow-edge role
        is evaluated on the fast edge (`CalcInputs.fast_data_edge`), `X_PM,rr,fast,late` and
        `X_K,rise,fast,late`. `slow,late` and `fast,early` do not exist: those are the role's
        own factor, written without a qualifier.
      * `<role>` ∈ late / early — setup is eroded by a LATE crossing and hold by an EARLY one
        — MANDATORY and LAST. Never `clk`/`data`: that is the lane, and the lane is named by
        the t_RF beside it. Where a leg reads ONE lane twice the two crossings are GATHERED
        into a parenthesised expression, `(X_MP,A,rise,late − X_MP,B,fall,early) ·
        Man_t_RF,CLK`, because one pin has one slew; every symbol inside the bracket obeys
        this same grammar (see `_gather_lane_terms`).
      * THE LANE IS ALWAYS QUALIFIED, `,CLK` or `,DATA`, on every term including the swing
        addend.
      * The ramp from a launch's anchor to V_OH / V_OL is `<device>_t_RF,DATA,rise` or
        `,fall`, naming the edge it is priced on, then `,fast` where it is priced on the fast
        edge (`calculator.to_voh_symbol`). A SoundWire anchor correction names its edges
        (`calculator.anchor_symbol`): a Peripheral's data edge, `<device>_t_<DD|ZD>,anchor,rise`
        / `,fall`, a Manager's clock then data edge with the case letters, `,anchor,rr` /
        `,rf` / `,fr` / `,ff`, then `,fast` where it is priced on the fast data edge.
      * A SoundWire receive-row correction names its sampling clock edge
        (`calculator.receive_symbol`): `<device>_t_<IS|IH>,ref,rise` / `,fall`.
      * Every symbol subscripts. The underscore before a token is the marker, so a symbol
        rendering with a bare `_` left in it is misspelled (the spec writes `Man_tDD`; this
        file writes `Man_t_DD`).
      * The lane a term's symbol names is the lane whose row value its factor carries,
        checked with the three lanes at distinct slews so no lane can stand in for another.
    """
    import re
    from dataclasses import replace

    from swi3s_studio.timing import CalcInputs, compute
    from swi3s_studio.ui.timing_view import _subscript

    _LANE_FIELD = {("Man", "CLK"): "tRF_Man_CLK_ns", ("Man", "DATA"): "tRF_Man_DATA_ns",
                   ("Per", "DATA"): "tRF_Per_DATA_ns"}

    configs = [{}, {"Man_ede": True, "Per_ede": True}, {"handover_UIs": 0.0},
               {"handover_UIs": 2.0}, {"pp_placement": "driver_far"}, {"Man_spec": "SW13_1V2"},
               {"V_IH_min_frac": 0.40, "V_IL_max_frac": 0.50},
               {"V_IL_min_frac": 0.30, "V_IH_max_frac": 0.60},
               {"V_IL_max_frac": 0.60, "tRF_Man_CLK_ns": 8.3, "V_noise_pp_frac": 0.0},
               # Sigma_cross,PM,hold's same-polarity cases, rr and ff, at zero noise.
               {"V_noise_pp_frac": 0.0, "V_SEOS_tol_frac": 0.0, "tRF_tolerance_frac": 0.0,
                "tRF_Man_CLK_ns": 3.0, "tRF_Man_DATA_ns": 3.0, "tRF_Per_DATA_ns": 8.3},
               # Exponential ramps at V_OH + V_OL ≠ 1, where the two polarities' ramps to
               # V_OH / V_OL differ.
               *({"V_OH_min_frac": 0.85, "V_OL_max_frac": 0.25, "Man_shape": "exp",
                  "Per_shape": "exp", **kw} for kw in (
                   {}, {"Man_ede": True, "Per_ede": True},
                   {"Man_spec": "SW13_1V2", "Man_ede": True, "Per_ede": True},
                   {"Per_spec": "SW13_1V2"})),
               {"Per_spec": "SW13_1V2", "tRF_Per_DATA_ns": 8.3},
               # A ramp priced on the fast edge facing a SoundWire Manager's keeper.
               {"Man_spec": "SW13_1V2", "Per_spec": "SWI3S_PHY2_EDE", "Man_ede": True,
                "Per_ede": True}]
    symbols = {}
    for kw in configs:
        for name, b in compute(replace(CalcInputs(), **kw)).breakdowns.items():
            for term in b.terms:
                symbols.setdefault(term.symbol, name)
    assert symbols, "no terms to check"

    def _heads(sym: str) -> list[str]:
        """The crossing symbols in a term's head.

        A GATHERED term's head is a parenthesised expression —
        `(X_MP,A,rise,late − X_MP,B,fall,early)` — because two crossings of one pin net into one
        product. Every symbol inside it must
        satisfy the same grammar as a lone one.
        """
        head = sym.partition(" · ")[0]
        if head.startswith("(") and head.endswith(")"):
            return [h.strip() for h in re.split(r"[−+]", head[1:-1]) if h.strip()]
        return [head]

    seen: set[str] = set()
    ramp_seen: set[str] = set()
    anchor_seen: set[str] = set()
    for sym in sorted(symbols):
        rendered = _subscript(sym)
        assert "_" not in re.sub(r"<sub>.*?</sub>|[A-Za-z]+_t(?=<sub>)", "", rendered), \
            f"{sym!r} renders as {rendered!r} with an underscore still showing"

        if " · " not in sym:
            if ",anchor" in sym:
                m = (re.fullmatch(r"Man_t_(DD|ZD),anchor,(rr|rf|fr|ff)(,fast)?", sym)
                     or re.fullmatch(r"Per_t_(DD|ZD),anchor,(rise|fall)(,fast)?", sym))
                assert m, f"{sym!r}: an anchor correction reads `<device>_t_<row>,anchor`, " \
                    "then `,rr` / `,rf` / `,fr` / `,ff` on a Manager or `,rise` / `,fall` on a " \
                    "Peripheral, then `,fast`"
                anchor_seen.add(f"{sym[:3]}:{m.group(2)}{m.group(3) or ''}")
            if ",ref" in sym:
                assert re.fullmatch(r"(Man|Per)_t_(IS|IH),ref,(rise|fall)", sym), \
                    f"{sym!r}: a receive-row correction reads `<device>_t_<IS|IH>,ref`, " \
                    "then its sampling clock edge, `,rise` / `,fall`"
            if "_t_RF," in sym:
                m = re.fullmatch(r"(Man|Per)_t_RF,DATA,(rise|fall)(,fast)?", sym)
                assert m, f"{sym!r}: the ramp to V_OH / V_OL reads " \
                    "`<device>_t_RF,DATA,<rise|fall>`, then `,fast`"
                ramp_seen.add(",".join(q for q in (m.group(2), m.group(3) and "fast") if q))
            continue
        _head, _, lane_sym = sym.partition(" · ")
        m = re.fullmatch(r"(Man|Per)_t_RF,(CLK|DATA)", lane_sym)
        assert m, f"{sym!r}: the multiplied lane must read `<device>_t_RF,<CLK|DATA>`"
        assert (m.group(1), m.group(2)) in _LANE_FIELD, f"{sym!r}: no such lane"

        for head in _heads(sym):
            if not head.startswith("X_"):
                continue
            parts = head.split(",")
            assert parts[0] in ("X_MP", "X_PM", "X_PP", "X_K"), sym
            seen.update(parts)
            for qual in parts[1:]:
                assert qual not in ("clk", "data"), \
                    f"{sym!r}: the lane is named by {lane_sym!r}; role must be late/early"
            m = re.fullmatch(r"X_(MP|PM|PP|K)(?:,(A|B))?,(rise|fall|rr|rf|fr|ff)"
                             r"(?:,(slow|fast))?,(late|early)", head)
            assert m, f"{sym!r}: a crossing reads " \
                "`X_<pair>[,<device>],<edge>[,slow|fast],<role>`, its edge mandatory"
            pair, device, edge, slew, role = m.groups()
            # The device letter is P->P's: A or B on a clock detection, B on A's data at B.
            assert device in {"MP": (None, "A", "B"), "PP": ("B",), "PM": (None,),
                              "K": (None,)}[pair], f"{sym!r}: no {device!r} on X_{pair}"
            # The case letters name a Sigma_cross,PM sum's two edges; a single crossing names
            # its one edge.
            assert (len(edge) == 2) <= (pair == "PM"), \
                f"{sym!r}: `{edge}` names a Sigma_cross,PM sum's two edges"
            # A P->P data crossing is on the Peripheral's data lane; a clock detection is X_MP.
            assert pair != "PP" or lane_sym == "Per_t_RF,DATA", \
                f"{sym!r}: a clock detection is X_MP, driver then receiver"
            # The edge qualifier names the OTHER corner's factor: a clock detection on a
            # shared edge, or a data crossing on a fast edge.
            if slew:
                assert (slew, role) in (("slow", "early"), ("fast", "late")), \
                    f"{sym!r}: an edge qualifier names the OTHER corner's slew factor"
                assert lane_sym == "Man_t_RF,CLK" or (slew, lane_sym[-4:]) == (
                    "fast", "DATA"), \
                    f"{sym!r}: a clock detection on a shared edge, or a data crossing on a " \
                    "fast edge"
    # Every qualifier the scheme names is produced by the swept configs, so each rule above
    # runs on at least one symbol.
    named = {"X_MP", "X_PM", "X_PP", "X_K", "A", "B", "late", "early", "slow", "fast", "fall",
             "rise", "rr", "rf", "fr", "ff"}
    assert named <= seen, f"the sweep yields no symbol with {sorted(named - seen)}"
    assert ramp_seen == {"rise", "fall", "rise,fast", "fall,fast"}, ramp_seen
    assert {"Per:rise", "Per:fall"} <= anchor_seen, anchor_seen
    assert {"Man:rr", "Man:rf", "Man:fr", "Man:ff"} <= anchor_seen, anchor_seen
    assert any(a.endswith(",fast") for a in anchor_seen), anchor_seen

    # ...and the lane a term NAMES is the lane it READS. Checked through `factors`, not
    # through the term's value: `Term.factors` is `(coefficient, t_RF)` and the SECOND
    # element is the lane's own number, so it can be compared against the row directly.
    #
    # The value cannot be used for this. Σ_cross,PM,setup is a MAX over two ΔGND polarities
    # and which pair wins depends on BOTH t_RF values, so bumping the Per DATA row legitimately
    # changes the clock leg's coefficient — a term's value moving with another lane is not
    # evidence that it names the wrong one. (That is real behaviour, documented on
    # `sigma_pm_setup_lanes`.)
    #
    # The three lanes carry distinct slews, so a factor carrying another lane's row fails.
    base = CalcInputs(tRF_Man_CLK_ns=3.0, tRF_Man_DATA_ns=4.0, tRF_Per_DATA_ns=7.0)
    assert len({getattr(base, f) for f in _LANE_FIELD.values()}) == len(_LANE_FIELD)
    checked = 0
    for (device, which), field in _LANE_FIELD.items():
        want = f"{device}_t_RF,{which}"
        for leg, b in compute(base).breakdowns.items():
            for term in b.terms:
                if not term.factors or " · " not in term.symbol:
                    continue
                if not term.symbol.endswith(want):
                    continue
                # `factors[-1]` IS the row value: a gathered term carries its coefficients
                # first and the t_RF last, so the position is what makes this read right for
                # both shapes (see `Term.factors`).
                allowed_values = {getattr(base, field)}
                # ONE CLOCK, ONE PIN, ONE VALUE. The Manager drives the clock from one pin,
                # so every crossing on this lane multiplies the row's picked value and a leg
                # reading it twice gathers the two into one product (`_gather_lane_terms`).
                # So the allowed set is the row, full stop.
                assert any(term.factors[-1] == pytest.approx(v) for v in allowed_values), (
                    f"{leg}: {term.symbol!r} names {want} but multiplies {term.factors[-1]}, "
                    f"and that row offers {sorted(allowed_values)}")
                checked += 1
    assert checked, "no term names a lane's t_RF"


@pytest.mark.gui
def test_every_crossing_and_ramp_symbol_names_its_edge():
    """No polarity is implied by an unqualified symbol. Every crossing `X_…` names its edge,
    `rise` or `fall`, or on a Sigma_cross,PM sum's addend the sum's case letters, clock edge
    then data edge, `rr` / `rf` / `fr` / `ff`; every ramp from a launch's anchor to V_OH /
    V_OL is `<device>_t_RF,DATA,rise` or `,fall`, then `,fast`; every SoundWire anchor term
    names its edges, and every SoundWire receive-row correction its sampling clock edge; and
    no detection of the Manager's clock is `X_PP`, which is A's data at
    B alone.

    Swept over every pairing of the spec sources, EndDriveEarly on either side and zero, one
    and two handover UIs; linear and exponential ramps at symmetric and asymmetric V_OH /
    V_OL; each P->P placement at unequal slews; zero noise, where Sigma_cross,PM's
    same-polarity cases bind; every leg at every supply assignment on both data-edge sets
    (`CalcInputs.fast_data_edge`); and the Timing view's Specification and Proposed
    columns."""
    import itertools
    import re
    from dataclasses import replace

    from PySide6.QtWidgets import QApplication

    from swi3s_studio.timing.calculator import _compute_at
    from swi3s_studio.timing.spec_source import SPEC_SOURCES

    crossing = re.compile(r"X_(MP|PM|PP|K)(?:,(A|B))?,(rise|fall|rr|rf|fr|ff)"
                          r"(?:,(slow|fast))?,(late|early)")
    ramp = re.compile(r"(Man|Per)_t_RF,DATA,(rise|fall)(,fast)?")
    anchor = re.compile(r"Man_t_(DD|ZD),anchor,(rr|rf|fr|ff)(,fast)?"
                        r"|Per_t_(DD|ZD),anchor,(rise|fall)(,fast)?")
    receive = re.compile(r"(Man|Per)_t_(IS|IH),ref,(rise|fall)")
    seen: dict[str, set[str]] = {"X": set(), "ramp": set(), "anchor": set(), "ref": set()}

    def check(breakdowns, where):
        for leg, b in breakdowns.items():
            for t in b.terms:
                sym = t.symbol
                if " · " in sym:
                    head, _, lane = sym.partition(" · ")
                    heads = [h.strip() for h in re.split(r"[−+]", head.strip("()"))
                             if h.strip().startswith("X_")]
                    for h in heads:
                        m = crossing.fullmatch(h)
                        assert m, f"{where} {leg}: {sym!r} names no edge"
                        pair, _dev, edge, _slew, _role = m.groups()
                        assert edge in ("rise", "fall") or pair == "PM", \
                            f"{where} {leg}: {sym!r}: case letters belong to an X_PM sum"
                        assert pair != "PP" or lane == "Per_t_RF,DATA", \
                            f"{where} {leg}: {sym!r}: a clock detection is X_MP"
                        seen["X"].add(f"{pair}:{edge}")
                elif ",anchor" in sym:
                    m = anchor.fullmatch(sym)
                    assert m, f"{where} {leg}: {sym!r} names no edge"
                    seen["anchor"].add(sym)
                elif ",ref" in sym:
                    m = receive.fullmatch(sym)
                    assert m, f"{where} {leg}: {sym!r} names no edge"
                    seen["ref"].add(sym)
                elif "_t_RF," in sym:
                    m = ramp.fullmatch(sym)
                    assert m, f"{where} {leg}: {sym!r} names no edge"
                    seen["ramp"].add(sym)

    configs = [dict(Man_spec=man, Per_spec=per, Man_ede=me, Per_ede=pe, handover_UIs=n)
               for man, per, (me, pe), n in itertools.product(
                   SPEC_SOURCES, SPEC_SOURCES,
                   ((False, False), (True, False), (False, True), (True, True)),
                   (0.0, 1.0, 2.0))]
    configs += [dict(Man_spec=man, Per_spec=per, Man_shape=ms, Per_shape=ps, Man_ede=e,
                     Per_ede=e, handover_UIs=n, V_OH_min_frac=voh, V_OL_max_frac=vol)
                for (ms, ps), (man, per), e, n, (voh, vol) in itertools.product(
                    (("exp", "exp"), ("exp", "linear"), ("linear", "exp")),
                    (("SWI3S_PHY2", "SWI3S_PHY2"), ("SW13_1V2", "SWI3S_PHY2_EDE"),
                     ("SWI3S_PHY2_EDE", "SW13_1V2")),
                    (False, True), (0.0, 1.0), ((0.80, 0.20), (0.85, 0.25), (0.90, 0.10)))]
    configs += [dict(tRF_Man_CLK_ns=clk, tRF_Man_DATA_ns=md, tRF_Per_DATA_ns=pd,
                     pp_placement=pl, handover_UIs=n, Man_ede=e, Per_ede=e)
                for (clk, md, pd), pl, n, e in itertools.product(
                    ((3.0, 5.0, 8.3), (8.3, 6.0, 3.0)),
                    ("unknown", "both_near", "driver_near", "driver_far", "both_far"),
                    (0.0, 1.0), (False, True))]
    # Without noise, where Sigma_cross,PM's same-polarity cases, rr and ff, bind.
    configs += [{"V_noise_pp_frac": 0.0},
                {"V_noise_pp_frac": 0.0, "V_SEOS_tol_frac": 0.0, "tRF_tolerance_frac": 0.0,
                 "tRF_Man_CLK_ns": 3.0, "tRF_Man_DATA_ns": 3.0, "tRF_Per_DATA_ns": 8.3},
                {"V_noise_pp_frac": 0.0, "tRF_tolerance_frac": 0.0, "handover_UIs": 2.0,
                 "V_IL_max_frac": 0.60}]
    for kw in configs:
        inp = CalcInputs(**kw)
        lanes = inp.fast_edge_lanes()
        for e in ([frozenset(), frozenset(lanes)] if lanes else [frozenset()]):
            for sup in inp.supply_corners():
                check(_compute_at(replace(inp, fast_data_edge=e), sup).breakdowns,
                      f"{kw} {sorted(e)} {sup}")

    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    for man, per in (("SWI3S_PHY2", "SWI3S_PHY2"), ("SWI3S_PHY2_EDE", "SWI3S_PHY2_EDE"),
                     ("SW13_1V2", "SWI3S_PHY2"), ("SWI3S_PHY2", "SW13_1V2")):
        tv = TimingView()
        tv._man_spec_combo.setCurrentIndex(tv._man_spec_combo.findData(man))
        tv._per_spec_combo.setCurrentIndex(tv._per_spec_combo.findData(per))
        for side in ("spec", "proposed"):
            check(tv._per_inequality_worst(side), f"view {man}/{per} {side}")
        tv.deleteLater()

    # Every kind of edge name is reached, so each rule above runs.
    assert {f"{p}:{e}" for p in ("MP", "PP", "K") for e in ("rise", "fall")} | {
        f"PM:{e}" for e in ("rise", "fall", "rr", "rf", "fr", "ff")} <= seen["X"], seen["X"]
    assert {f"{d}_t_RF,DATA,{e}{f}" for d in ("Man", "Per") for e in ("rise", "fall")
            for f in ("", ",fast")} <= seen["ramp"], seen["ramp"]
    assert {"Per_t_DD,anchor,rise", "Per_t_DD,anchor,fall", "Man_t_DD,anchor,rr",
            "Man_t_ZD,anchor,ff"} <= seen["anchor"], seen["anchor"]
    assert {f"{d}_t_IS,ref,{e}" for d in ("Man", "Per") for e in ("rise", "fall")} | {
        "Man_t_IH,ref,rise", "Man_t_IH,ref,fall"} <= seen["ref"], seen["ref"]


# Which t_RF lanes each leg is ALLOWED to read, declared per leg. Wrong-lane bugs are
# consistent — the symbol and the factors agree with each other and both name the wrong row —
# so no invariant over the symbol can catch them. Only a statement of intent can, and this is
# it: adding a leg means adding a row here and defending it, which is the review step.
#
#   Man CLK    the forwarded clock, wherever a device's detection of it enters
#   Man DATA   data the MANAGER drives
#   Per DATA   data a PERIPHERAL drives
#
# So an M→P leg reads the Manager's two lanes; P→M reads the Manager's clock and the
# peripheral's data; and P→P reads the Manager's clock (both peripherals take it) and the
# PERIPHERAL's data — never Man DATA, because no Manager drives that link. A keeper leg reads
# its releaser's data, and keeper_Per also the clock, through its Peripheral's detections of
# the edges that open and close the UI.
_LEGAL_LANES = {
    "MP_setup": {"Man CLK", "Man DATA"}, "MP_setup_ho": {"Man CLK", "Man DATA"},
    "MP_hold": {"Man CLK", "Man DATA"},  "MP_hold_ho": {"Man CLK", "Man DATA"},
    "PM_setup": {"Man CLK", "Per DATA"}, "PM_setup_ho": {"Man CLK", "Per DATA"},
    "PM_hold": {"Man CLK", "Per DATA"},  "PM_hold_ho": {"Man CLK", "Per DATA"},
    "PP_setup": {"Man CLK", "Per DATA"}, "PP_setup_ho": {"Man CLK", "Per DATA"},
    "PP_hold": {"Man CLK", "Per DATA"},  "PP_hold_ho": {"Man CLK", "Per DATA"},
    "MP_contention": {"Man CLK"}, "PM_contention": {"Man CLK"},
    "PP_contention": {"Man CLK"},
    "keeper_Man": {"Man DATA"}, "keeper_Per": {"Man CLK", "Per DATA"},
}


def test_no_leg_reads_a_lane_it_has_no_business_reading():
    """Every leg's lanes, declared — the check the naming gate cannot make.

    A wrong-lane bug is CONSISTENT: the symbol says `Man_t_RF,DATA`, the factors carry the
    Man DATA value, and the term moves with the Man DATA row. Symbol, factors and behaviour
    all agree, so no invariant over them objects.

    The only thing that catches it is a statement of what each leg SHOULD read. Adding a leg
    means adding a row to `_LEGAL_LANES` and defending it — which is the review step.
    """
    from dataclasses import replace

    lane_of = {"Man_t_RF,CLK": "Man CLK", "Man_t_RF,DATA": "Man DATA",
               "Per_t_RF,DATA": "Per DATA"}

    for kw in ({}, {"Man_ede": True, "Per_ede": True}, {"handover_UIs": 0.0},
               {"pp_placement": "driver_far"}, {"Man_spec": "SW13_1V2"},
               {"Per_spec": "SW13_1V2"}):
        for leg, b in compute(replace(CalcInputs(), **kw)).breakdowns.items():
            allowed = _LEGAL_LANES.get(leg)
            assert allowed is not None, (
                f"{leg} has no declared lane set — add one to _LEGAL_LANES and say why")
            for term in b.terms:
                if " · " not in term.symbol:
                    continue
                lane_sym = term.symbol.split(" · ")[1]
                lane = lane_of.get(lane_sym)
                assert lane is not None, f"{leg}: {term.symbol!r} names an unknown lane"
                assert lane in allowed, (
                    f"{leg}: reads {lane!r} via {term.symbol!r}, but that leg may only read "
                    f"{sorted(allowed)} — either the leg is wrong or _LEGAL_LANES is")


# Lanes a leg reads through a term that carries no `· t_RF` product, declared per leg and per
# releasing side. A releasing EDE side lets go its EDE Delay after its own ramp reaches 80 %, so
# the leg reads the RELEASER's DATA lane through its ramp term, `<dev>_t_RF,DATA`
# (`_ede_release_terms`): the Manager releases on M->P, a peripheral on P->M and P->P.
_LEGAL_LANES_MAN_EDE = {"MP_contention": {"Man DATA"}}
_LEGAL_LANES_PER_EDE = {"PM_contention": {"Per DATA"}, "PP_contention": {"Per DATA"}}
# A SoundWire side's launch carries its anchor correction (`sw13_anchor_correction`), which
# places the 20 % point by the side's data slew and the clock slew: a Manager's turn-on at
# t_ZD + q·k + z·s and t_OV at t_OV + p·k − s, a Peripheral's turn-on at t_ZD + e·k + z·s and
# t_OV at t_OV − s.
_LEGAL_LANES_SW_MAN = {"PM_contention": {"Man DATA"}, "keeper_Man": {"Man CLK"}}
_LEGAL_LANES_SW_PER = {"MP_contention": {"Per DATA"}, "PP_contention": {"Per DATA"}}


def test_no_leg_margin_moves_with_a_lane_it_has_no_business_reading():
    """`_LEGAL_LANES` checked on the MARGIN, not on the symbols.

    A margin computed from a separate `*_required` expression can read a lane its terms do
    not show. So each lane outside a leg's declared set is moved on its own, and the leg's
    margin must not change.
    """
    from dataclasses import replace

    field = {"Man CLK": "tRF_Man_CLK_ns", "Man DATA": "tRF_Man_DATA_ns",
             "Per DATA": "tRF_Per_DATA_ns"}
    for kw in ({}, {"Man_ede": True, "Per_ede": True}, {"handover_UIs": 0.0},
               {"pp_placement": "driver_far"}, {"Man_spec": "SW13_1V2"},
               {"Per_spec": "SW13_1V2"}):
        base = replace(CalcInputs(), **kw)
        ref = compute(base).breakdowns
        for lane, f in field.items():
            for trf in (3.0, 8.3):
                moved = compute(replace(base, **{f: trf})).breakdowns
                for leg, b in ref.items():
                    allowed = set(_LEGAL_LANES[leg])
                    if base.Man_ede:
                        allowed |= _LEGAL_LANES_MAN_EDE.get(leg, set())
                    if base.Per_ede:
                        allowed |= _LEGAL_LANES_PER_EDE.get(leg, set())
                    if base.Man_spec == "SW13_1V2":
                        allowed |= _LEGAL_LANES_SW_MAN.get(leg, set())
                    if base.Per_spec == "SW13_1V2":
                        allowed |= _LEGAL_LANES_SW_PER.get(leg, set())
                    if lane in allowed:
                        continue
                    assert moved[leg].margin_ns == pytest.approx(b.margin_ns, abs=1e-12), (
                        f"{leg}{kw}: margin moves with {lane} ({b.margin_ns:+.4f} -> "
                        f"{moved[leg].margin_ns:+.4f} at {trf} ns), which that leg may not "
                        f"read")


def test_no_leg_shows_a_structurally_zero_term():
    """Checklist rule 5: a structurally zero term is dropped; a parameter at zero is shown.

    Structurally zero means zero for every input: a crossing with a zero coefficient (a
    Manager end of a contention leg has no clock crossing), or a `0·` count. A term whose
    VALUE is zero must be one of the parameters whose row can reach zero.
    """
    from dataclasses import replace

    from swi3s_studio.timing import (
        INEQUALITIES,
        apply_row_picks,
        default_swi3s_rows,
        find_worst_corner_rows_all,
    )
    from swi3s_studio.timing.spec_source import SPEC_SOURCES

    # A SoundWire anchor correction of zero is no term (`_launch_terms`), so none is here.
    may_read_zero = {"Man_t_IH", "t_PD,mis", "t_PD,mis,AB", "t_PD", "Man_t_DZ", "Per_t_DZ",
                     "Man_t_Keeper_Response"}
    rows = default_swi3s_rows()
    for spec in SPEC_SOURCES:
        for kw in ({}, {"Man_ede": True, "Per_ede": True}, {"handover_UIs": 0.0},
                   {"pp_placement": "driver_far"}, {"bus_length_cm": 0.0},
                   {"t_keeper_ns": 0.0}):
            inp = replace(CalcInputs(Man_spec=spec, Per_spec=spec), **kw)
            picks = find_worst_corner_rows_all(INEQUALITIES, rows, inp)
            corners = [inp] + [apply_row_picks(inp, rows, picks[leg]) for leg in INEQUALITIES]
            for c in corners:
                for leg, b in compute(c).breakdowns.items():
                    for t in b.terms:
                        assert not t.symbol.startswith("0·"), (spec, kw, leg, t.symbol)
                        if t.factors:
                            assert t.factors[0] != 0.0, (
                                f"{spec}{kw} {leg}: {t.symbol!r} has a zero coefficient")
                        if abs(t.value_ns) < 1e-12:
                            assert t.symbol in may_read_zero, (
                                f"{spec}{kw} {leg}: {t.symbol!r} reads zero and is not a "
                                f"parameter that can")


def _term_view():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv.resize(1500, 1200)
    tv.show()
    tv.flush_recompute()
    QApplication.processEvents()
    return tv


@pytest.mark.gui
def test_the_click_regions_line_up_with_the_painted_glyphs():
    """Where the terms are DRAWN and where they are CLICKABLE must be the same places.

    The hit-test and paint must lay the document out from the same option:
    `initFrom(view)` copies the palette and the font METRICS but leaves `opt.font` at Qt's
    default, so a hand-built option lays out at a different width and the error grows with x.

    So the invariant is checked directly: for every sample point on every row, what the
    PAINT path has drawn there must equal what the CLICK path resolves there. No hardcoded
    coordinates — a fixed x would test the expectation rather than the agreement.
    """
    from PySide6.QtCore import QPoint, QPointF
    from PySide6.QtWidgets import QStyleOptionViewItem

    tv = _term_view()
    tree, delegate = tv._tree, tv._tree._delegate

    def painted_key(index, point):
        """The key the PAINT path draws at `point` — its own option, doc and origin."""
        opt = QStyleOptionViewItem()
        tree.initViewItemOption(opt)
        opt.rect = tree.visualRect(index)
        delegate.initStyleOption(opt, index)
        doc = delegate._doc(opt)
        href = doc.documentLayout().anchorAt(
            QPointF(point) - delegate._origin(opt, doc, tree))
        return href[2:] if href.startswith("k:") else None

    rows = samples = 0
    for i in range(tree.topLevelItemCount()):
        head = tree.topLevelItem(i)
        for c in range(head.childCount()):
            item = head.child(c)
            index = tree.indexFromItem(item, 0)
            rect = tree.visualRect(index)
            if rect.width() <= 0 or not item.text(0):
                continue
            rows += 1
            y = rect.center().y()
            for x in range(rect.left(), rect.right(), 3):
                point = QPoint(x, y)
                samples += 1
                assert painted_key(index, point) == tree._key_at(point), (
                    f"row {i}.{c} at x={x}: painted "
                    f"{painted_key(index, point)!r} but clicks as {tree._key_at(point)!r}")
    assert rows > 40 and samples > 5000, (rows, samples)


@pytest.mark.gui
def test_a_click_between_terms_is_inert_and_only_empty_space_clears():
    """A 2-pixel miss must not throw away the reader's work.

    The operators are deliberately not click targets, so a click on a `−` lands on the row's
    text but on no term. That is INERT; clearing needs a click in genuinely empty space.
    """
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    tv = _term_view()
    tree = tv._tree

    index = None
    for i in range(tree.topLevelItemCount()):
        head = tree.topLevelItem(i)
        for c in range(head.childCount()):
            if "≥ 0" in head.child(c).text(0):
                index = tree.indexFromItem(head.child(c), 0)
                break
        if index is not None:
            break
    rect = tree.visualRect(index)
    y = rect.center().y()

    # Map the row: term runs, and the gaps between them (the operators).
    keys = [(x, tree._key_at(QPoint(x, y))) for x in range(rect.left(), rect.right())]
    on_term = [x for x, k in keys if k]
    gaps = [x for x, k in keys if k is None and on_term and on_term[0] < x < on_term[-1]]
    assert gaps, "there should be operator gaps between the terms"

    tv._toggle_term("Per_t_IS")
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier,
                     QPoint(gaps[len(gaps) // 2], y))
    assert tv._hl == {"Per_t_IS"}, "a click on an operator must change nothing"

    # Past the end of the equation is empty space, and that does clear.
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier,
                     QPoint(rect.right() - 2, y))
    assert tv._hl == set(), tv._hl


@pytest.mark.gui
def test_every_printed_term_resolves_to_a_key():
    """Every term the model can print must map to an input row, or be declared row-less.

    THE FALLBACK IS SILENT BY DESIGN -- `_term_key` never raises, because a term that
    cannot be identified should still be clickable and self-consistent rather than crash a
    render. That makes this test the only thing standing between a new term and a highlight
    that quietly matches nothing, so it sweeps the configurations that change which terms
    exist at all: EDE swaps in `Per_t_EDE`, a clocked launch changes nothing but a
    SoundWire side adds the anchor corrections, `t_keeper_ns=0` drops a term entirely,
    and a pinned P->P placement adds the two traversals.
    """
    from dataclasses import replace

    from swi3s_studio.timing import default_swi3s_rows
    from swi3s_studio.ui.timing_view import _ROWLESS_TERM_KEYS, _key_class, _term_key

    rows = {r.name for r in default_swi3s_rows()}
    syms = set()
    for kw in ({}, {"handover_UIs": 0.0}, {"Man_ede": True, "Per_ede": True},
               {"pp_placement": "driver_far"}, {"launch_mode": LaunchMode.CLK4},
               {"Man_spec": "SW13_1V2"}, {"Per_spec": "SW13_1V2"}, {"t_keeper_ns": 0.0},
               # The ramp to V_OH / V_OL names its edge at these levels on exponential ramps.
               {"V_OH_min_frac": 0.85, "V_OL_max_frac": 0.25, "Man_shape": "exp",
                "Per_shape": "exp", "Man_ede": True, "Per_ede": True},
               {"V_OH_min_frac": 0.85, "V_OL_max_frac": 0.25, "Man_shape": "exp",
                "Per_shape": "exp", "Man_spec": "SW13_1V2", "Man_ede": True}):
        for b in compute(replace(CalcInputs(), **kw)).breakdowns.values():
            syms |= {t.symbol for t in b.terms}
    assert len(syms) > 30, f"the sweep stopped covering the term set: {len(syms)}"

    keys = {}
    for sym in syms:
        key = _term_key(sym)
        assert key in rows or key in _ROWLESS_TERM_KEYS, (
            f"{sym!r} keys on {key!r}, which is neither an input row nor declared "
            f"row-less -- add the row or add it to _ROWLESS_TERM_KEYS")
        keys[sym] = key

    # The suffixed and bare spellings of one row are ONE key -- that is the whole point of
    # keying on the row: `,anchor` is a SoundWire anchor correction of a value, not a second
    # parameter.
    assert keys["Per_t_DD,anchor,rise"] == keys["Per_t_DD"] == "Per_t_DD"
    # So is `,ref`, a SoundWire receive-row correction of a value.
    assert keys["Per_t_IS,ref,fall"] == keys["Per_t_IS"] == "Per_t_IS"
    assert keys["Man_t_IS,ref,rise"] == keys["Man_t_IS"] == "Man_t_IS"
    assert keys["Man_t_DZ"] == "Man_t_DZ"
    # An EDE release's parts key on the rows they read.
    assert keys["Man_t_EDE"] == "Man_t_EDE" and keys["Per_t_EDE"] == "Per_t_EDE"
    # A crossing keys on its LANE, gathered or not: the coefficient has no row.
    assert keys["X_MP,rise,late · Man_t_RF,CLK"] == "t_RF Man CLK"
    assert keys["(X_MP,A,rise,late − X_MP,B,fall,early) · Man_t_RF,CLK"] == "t_RF Man CLK"
    assert keys["Man_t_RF,DATA,fall"] == "t_RF Man DATA"
    # A ramp named for its edge keys on its lane, and an anchor correction named for its edge
    # on its row.
    ramps = {s for s in syms if "_t_RF," in s and " · " not in s
             and {"rise", "fall"} & set(s.split(","))}
    anchors = {s for s in syms if ",anchor," in s}
    edges = {(r[:3], "rise" if "rise" in r.split(",") else "fall") for r in ramps}
    assert {("Man", "rise"), ("Man", "fall"), ("Per", "rise")} <= edges, ramps
    assert any(s.startswith("Man_t_DD,anchor,") for s in anchors), anchors
    for s in ramps:
        assert keys[s] == f"t_RF {s[:3]} DATA", (s, keys[s])
    for s in anchors:
        assert keys[s] == s.partition(",")[0], (s, keys[s])
    # t_PD IS the bus length in ns, and the mismatch is its own row.
    assert keys["t_PD"] == _term_key("2·t_PD") == "bus length (cm)"
    assert keys["t_PD,mis"] == "t_PD,mis fraction"

    # Distinct keys must give distinct CSS classes, or one term would wash another: the
    # class is a sanitised key, and row names carry spaces, parentheses and Greek.
    distinct = set(keys.values())
    assert len({_key_class(k) for k in distinct}) == len(distinct), \
        "two keys collapsed to one CSS class"


@pytest.mark.gui
def test_clicking_a_term_highlights_it_everywhere_and_a_second_click_clears():
    """The whole feature, end to end, through real mouse events.

    Hit-testing is geometry, so this clicks the VIEWPORT rather than calling the mapper: a
    delegate whose paint origin and hit origin disagree would pass a direct call and fail
    here, and that drift is invisible on screen until someone clicks near a term's edge.
    """
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from swi3s_studio.ui.theme import VizTheme

    tv = _term_view()
    tree = tv._tree
    assert tv._hl == set(), "nothing is highlighted before a click"

    # The first equation row, and the x of each distinct term on it -- discovered by
    # hit-testing rather than by counting characters.
    idx = None
    for i in range(tree.topLevelItemCount()):
        head = tree.topLevelItem(i)
        for c in range(head.childCount()):
            if "≥ 0" in head.child(c).text(0):
                idx = tree.indexFromItem(head.child(c), 0)
                break
        if idx is not None:
            break
    rect = tree.visualRect(idx)
    hits = {}
    for x in range(rect.left(), rect.right(), 3):
        key = tree._key_at(QPoint(x, rect.center().y()))
        if key and key not in hits:
            hits[key] = x
    assert "t_RF Man CLK" in hits and "Per_t_IS" in hits, hits

    x = hits["t_RF Man CLK"]
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier,
                     QPoint(x, rect.center().y()))
    assert tv._hl == {"t_RF Man CLK"}, tv._hl
    # The input row is washed too, which is what keying on rows buys.
    assert VizTheme.HILITE_BG in tv._row_labels["t_RF Man CLK"].styleSheet()
    assert tv._row_labels["Per_t_IS"].styleSheet() == "", "only the clicked row"

    # A SECOND term adds rather than replaces.
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier,
                     QPoint(hits["Per_t_IS"], rect.center().y()))
    assert tv._hl == {"t_RF Man CLK", "Per_t_IS"}, tv._hl

    # A click on a highlighted term in an inequality OTHER than the one the diagram draws keeps
    # the highlight and draws that inequality; a second click there clears the term. The
    # highlight is keyed on the term, so it shows on every occurrence of it.
    other = None
    for i in range(tree.topLevelItemCount()):
        head = tree.topLevelItem(i)
        for c in range(head.childCount()):
            if "≥ 0" not in head.child(c).text(0):
                continue
            r2 = tree.visualRect(tree.indexFromItem(head.child(c), 0))
            if r2 == rect:
                continue
            for x2 in range(r2.left(), r2.right(), 3):
                if tree._key_at(QPoint(x2, r2.center().y())) == "t_RF Man CLK":
                    other = QPoint(x2, r2.center().y())
                    break
            if other:
                break
        if other:
            break
    assert other is not None, "t_RF Man CLK should appear on more than one leg"
    first_leg = idx.data(Qt.UserRole)
    other_leg = tree.indexAt(other).data(Qt.UserRole)
    assert (tv._diagram_leg, tv._diagram_term) == (first_leg, "Per_t_IS")
    assert other_leg != first_leg
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, other)
    assert tv._hl == {"t_RF Man CLK", "Per_t_IS"}, tv._hl
    assert (tv._diagram_leg, tv._diagram_term) == (other_leg, "t_RF Man CLK")
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, other)
    assert tv._hl == {"Per_t_IS"}, tv._hl
    assert (tv._diagram_leg, tv._diagram_term) == (None, "")

    # And a click that lands on no term clears everything.
    QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier,
                     QPoint(rect.right() - 2, rect.center().y()))
    assert tv._hl == set(), tv._hl


@pytest.mark.gui
def test_clicking_a_parameter_row_highlights_it_and_a_second_click_clears():
    """A click on an input row's name highlights that parameter as a click on one of its
    terms does, the row washed and its terms with it, adding to what is highlighted; a second
    click clears it, and the diagram drawing it."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from swi3s_studio.ui.theme import VizTheme

    tv = _term_view()
    lab, other = tv._row_labels["Per_t_IS"], tv._row_labels["t_RF Man CLK"]
    assert lab.cursor().shape() == Qt.PointingHandCursor
    QTest.mouseClick(lab, Qt.LeftButton)
    assert tv._hl == {"Per_t_IS"}
    assert VizTheme.HILITE_BG in lab.styleSheet() and other.styleSheet() == ""
    QTest.mouseClick(other, Qt.LeftButton)
    assert tv._hl == {"Per_t_IS", "t_RF Man CLK"}
    tv._draw_term("Per_t_IS", "MP_setup")
    assert tv._diagram.term == "Per_t_IS" and tv._diagram.panels
    QTest.mouseClick(lab, Qt.LeftButton)
    assert tv._hl == {"t_RF Man CLK"} and lab.styleSheet() == ""
    assert tv._diagram.panels == []


@pytest.mark.gui
def test_a_highlight_is_a_repaint_and_not_a_recompute():
    """Toggling must not re-evaluate the model or re-lay-out the tree.

    The margins are expensive (a corner search per leg) and the tree's width is fitted to
    its content, so a toggle that rebuilt either would both stutter and visibly reflow. The
    wash is applied by the delegate at paint time from a stylesheet, which is why the item
    TEXT is byte-identical before and after. No path the view evaluates the model through
    runs: neither the corner search nor `compute`, on a term's toggle or on a click on a
    parameter row's name.
    """
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    import swi3s_studio.ui.timing_view as view

    tv = _term_view()
    before = [tv._tree.topLevelItem(i).child(c).text(0)
              for i in range(tv._tree.topLevelItemCount())
              for c in range(tv._tree.topLevelItem(i).childCount())]
    width = tv._tree.columnWidth(0)

    calls = []
    real = tv._per_inequality_worst
    tv._per_inequality_worst = lambda side: (calls.append(side), real(side))[1]
    patched = {name: getattr(view, name) for name in ("compute", "find_worst_corner_rows_all")}
    for name, fn in patched.items():
        setattr(view, name, lambda *a, _n=name, _f=fn, **k: (calls.append(_n), _f(*a, **k))[1])
    try:
        tv._toggle_term("t_RF Man CLK")
        QApplication.processEvents()
        assert calls == [], f"a toggle evaluated the model: {calls}"
        label = tv._row_labels["t_RF Per DATA"]
        press = QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(2.0, 2.0),
                            QPointF(label.mapToGlobal(label.rect().topLeft())) + QPointF(2, 2),
                            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(label, press)
        QApplication.processEvents()
        assert "t_RF Per DATA" in tv._hl, "the row click highlighted nothing"
        assert calls == [], f"a click on a parameter row evaluated the model: {calls}"
        tv._toggle_term("t_RF Per DATA")
        QApplication.processEvents()
    finally:
        for name, fn in patched.items():
            setattr(view, name, fn)

    assert calls == [], "a toggle recomputed the margins"
    after = [tv._tree.topLevelItem(i).child(c).text(0)
             for i in range(tv._tree.topLevelItemCount())
             for c in range(tv._tree.topLevelItem(i).childCount())]
    assert after == before, "a toggle rewrote the tree text"
    assert tv._tree.columnWidth(0) == width, "a toggle moved the fitted width"


@pytest.mark.gui
def test_anchored_terms_keep_the_palette_ink_in_both_modes():
    """An anchor must not change the colour of the text it wraps.

    Qt's rich-text CSS resolves `a { color: inherit }` to BLACK, not to the paint context's
    Text role, so an anchor that inherits its colour goes near-invisible on the dark palette.

    Checked by INK, in both palettes: the document's charFormat reports a default black brush
    whether or not a colour was set, so querying the format cannot distinguish the broken
    case from the working one.

    IT COMPARES THE TWO RENDERS, NOT THE PALETTE VALUE: antialiasing may land no pixel on the
    full ink colour, so the property under test — anchoring changes NOTHING — is checked by
    comparing the anchored render against the plain one. An absence of glyphs is a SKIP, so
    the comparison cannot pass vacuously.
    """
    import collections

    from PySide6.QtGui import (
        QAbstractTextDocumentLayout,
        QColor,
        QImage,
        QPainter,
        QPalette,
    )
    from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

    from swi3s_studio.ui import theme
    from swi3s_studio.ui.timing_view import _anchored, _RichTextDelegate, _subscript

    _term_view()          # a QApplication must exist before QImage/QPainter
    delegate = _RichTextDelegate(keys=lambda: frozenset())
    original = theme.VizTheme.MODE
    try:
        for mode in ("dark", "light"):
            theme.apply_palette(mode)
            plain = "1·UI − " + _subscript("Man_t_DZ")
            anchored = (_anchored("UI", "1·UI") + " − "
                        + _anchored("Man_t_DZ", _subscript("Man_t_DZ")))

            def ink(html):
                # THROUGH THE DELEGATE'S OWN `_doc`, not a re-typed copy of its stylesheet: it
                # is the delegate's stylesheet that is under test, so the delegate builds the
                # document.
                opt = QStyleOptionViewItem()
                opt.text = html
                opt.font = QApplication.instance().font()
                doc = delegate._doc(opt)
                img = QImage(int(doc.idealWidth()) + 4, int(doc.size().height()) + 4,
                             QImage.Format_RGB32)
                img.fill(QColor(theme.VizTheme.FRAME_BG))
                painter = QPainter(img)
                ctx = QAbstractTextDocumentLayout.PaintContext()
                ctx.palette.setColor(QPalette.Text, QColor(theme.VizTheme.TEXT))
                doc.documentLayout().draw(painter, ctx)
                painter.end()
                hist = collections.Counter()
                for y in range(img.height()):
                    for x in range(img.width()):
                        hist[QColor(img.pixel(x, y)).name()] += 1
                return {c for c, n in hist.most_common(3)}

            want, got = ink(plain), ink(anchored)
            bg = theme.VizTheme.FRAME_BG.lower()

            # NOT VERIFIABLE WHERE NOTHING RASTERISES, so say so rather than passing vacuously:
            # with no glyphs both renders are pure background, the comparison below is trivially
            # true, and a green test would be claiming a check it never made.
            if not (want - {bg}):
                pytest.skip("no glyphs rasterised here — the ink is unverifiable")

            # THE PROPERTY IS THAT ANCHORING CHANGES NOTHING. An anchor that changed the ink
            # makes the two sets differ, without depending on which pixels a platform's
            # antialiasing happens to produce.
            assert got == want, \
                f"{mode}: anchoring changed the ink: {sorted(want)} -> {sorted(got)}"
    finally:
        theme.apply_palette(original)


@pytest.mark.gui
def test_the_wash_is_applied_by_class_to_exactly_the_active_keys():
    """The mechanism, at the level where it can silently stop working.

    A class selector that Qt did not honour would leave the page looking un-highlighted with
    every other test still green, since the keys, the clicks and the row labels would all be
    correct. So this asserts the DOCUMENT carries a background on the active term and on
    nothing else.
    """
    from PySide6.QtGui import QTextCursor, QTextDocument

    from swi3s_studio.ui.theme import VizTheme
    from swi3s_studio.ui.timing_view import _anchored, _key_class

    _term_view()
    html = _anchored("UI", "UI") + " − " + _anchored("Man_t_DZ", "Man_t_DZ")
    doc = QTextDocument()
    doc.setDefaultStyleSheet(
        f"a {{ color: {VizTheme.TEXT}; text-decoration: none; }}"
        f".{_key_class('UI')} {{ background-color: {VizTheme.HILITE_BG}; }}")
    doc.setHtml(html)

    washed = set()
    for pos in range(1, doc.characterCount()):
        cur = QTextCursor(doc)
        cur.setPosition(pos)
        fmt = cur.charFormat()
        if fmt.background().color().name() == VizTheme.HILITE_BG.lower():
            washed.add(fmt.anchorHref())
    assert washed == {"k:UI"}, f"the wash landed on {washed}"


def test_every_leg_reads_in_physical_time_order():
    """The terms are a NARRATIVE, and the order is part of what the page says.

    Six rules:

      1. The receiver's window is LAST. It is the requirement the whole leg is spent
         satisfying, so it belongs at the end, not two terms in.
      2. A clock-lane crossing comes before a data-lane crossing. The clock edge is what
         a device detects; the data crossing is judged against it. Delta_cross,MP SWAPS
         which lane carries the late crossing between setup and hold, so without a rule
         the two families would print their lanes in opposite orders on one page.
      3. On a leg whose launcher is a PERIPHERAL, the launch sits BETWEEN the two
         crossings: the peripheral must detect the clock before it can launch, and the
         sampler sees the result after the data has crossed the bus.
      4. The two bus traversals are separate terms bracketing that launch — one for the
         clock reaching the launcher, one for the data coming back — not a single
         `2·t_PD` off to the side.
      5. A keeper leg reads from the edge that opens the UI: the launch and its ramp to a
         valid level, the closing edge and the release after it, then the keeper's
         response, the time the level held must cover. With EndDriveEarly, the EDE Delay
         and then the response.
      6. A contention leg reads the releaser first (a peripheral's detection, then the
         release), then the handover UIs, then the acquirer: on M->P the clock's flight
         out, the peripheral's detection, its turn-on and its drive's flight back, two
         `t_PD` terms. On P->P the two detections are one gathered term, first. The trace
         mismatch is last, after the acquirer's drive: `t_PD,mis`, and on P->P
         `t_PD,mis,AB`.

    ORDER IS FREE TO GET WRONG: the margin is a sum, so a reordering changes no number and
    no other test would notice.
    """
    from dataclasses import replace

    SETUP_WINDOW = ("Per_t_IS", "Man_t_IS")
    HOLD_WINDOW = ("Per_t_IH", "Man_t_IH")
    PER_LAUNCHED = ("PM_setup", "PM_setup_ho", "PM_hold", "PM_hold_ho",
                    "PP_setup", "PP_setup_ho", "PP_hold", "PP_hold_ho")

    for kw in ({}, {"handover_UIs": 0.0}, {"pp_placement": "driver_far"},
               {"Man_ede": True, "Per_ede": True},
               {"Man_spec": "SW13_1V2", "Per_spec": "SW13_1V2", "tRF_Man_CLK_ns": 8.3,
                "tRF_Man_DATA_ns": 8.3, "tRF_Per_DATA_ns": 8.3},
               {"Man_spec": "SW13_1V2", "Per_spec": "SWI3S_PHY2_EDE", "Per_ede": True}):
        b = compute(replace(CalcInputs(), **kw)).breakdowns
        for leg in INEQUALITIES:
            if leg.endswith("contention") or leg.startswith("keeper"):
                continue                      # rules 5 and 6, below
            syms = [t.symbol for t in b[leg].terms]
            heads = [s.split(" · ")[0].split(",")[0] for s in syms]

            # 1. the receiver's window is the last term
            want = SETUP_WINDOW if "setup" in leg else HOLD_WINDOW
            assert heads[-1] in want, f"{leg}: {heads[-1]} is last, expected one of {want}"

            # 2. clock before data
            clk = [i for i, s in enumerate(syms) if "_t_RF,CLK" in s]
            data = [i for i, s in enumerate(syms) if "_t_RF,DATA" in s and "X_" in s]
            assert clk and data, (leg, syms)
            assert max(clk) < min(data), f"{leg}: a data crossing precedes a clock one"

            # 3 & 4. a peripheral launcher detects, launches, then the data crosses back
            if leg in PER_LAUNCHED:
                launch = next(i for i, h in enumerate(heads)
                              if h in ("Per_t_DD", "Per_t_ZD"))
                assert max(clk) < launch < min(data), (
                    f"{leg}: the launch must sit between the clock and data crossings")
                pd = [i for i, s in enumerate(syms) if s == "t_PD"]
                if pd or leg.startswith("PM_"):   # P->P may have zero traversals
                    assert len(pd) == 2, f"{leg}: two flights, two terms: {pd}"
                    assert pd[0] < launch < pd[1], (
                        f"{leg}: the traversals must bracket the launch")

    # 5. a keeper leg: the launch, its crossing of the keeper's threshold, the closing edge,
    # for a Peripheral the spacing of its two detections, the release, the response
    # An EDE release: the anchor to the keeper's threshold, the anchor to V_OH, the EDE Delay
    # from there, the response.
    for kw in ({}, {"Man_spec": "SW13_1V2", "tRF_Man_CLK_ns": 8.3},
               {"Man_ede": True, "Per_ede": True},
               {"Man_spec": "SW13_1V2", "Per_spec": "SWI3S_PHY2_EDE", "Per_ede": True}):
        b = compute(replace(CalcInputs(), **kw)).breakdowns
        for leg, dev in (("keeper_Man", "Man"), ("keeper_Per", "Per")):
            syms = [t.symbol for t in b[leg].terms]
            # The held level's crossing names its data edge and, on the fast edge, `fast`
            # (`CalcInputs.fast_data_edge`).
            fast = "fast," if f"{dev} DATA" in b[leg].fast_data_edge else ""
            (edge,) = [s.split(",")[1] for s in syms if s.startswith("X_K,")]
            x_k = f"X_K,{edge},{fast}late"
            if kw.get(f"{dev}_ede"):
                ramp = f"{dev}_t_RF,DATA,{edge}" + (",fast" if fast else "")
                assert syms == [f"{x_k} · {dev}_t_RF,DATA", ramp, f"{dev}_t_EDE",
                                "Man_t_Keeper_Response"], (leg, syms)
                continue
            launch = [f"{dev}_t_DD"] + [s for s in syms if s.startswith(f"{dev}_t_DD,anchor,")]
            ramp = f"{x_k} · {dev}_t_RF,DATA"
            # The Peripheral detects the opening edge late and the closing edge, of the other
            # polarity, early.
            closing = b[leg].closing_rising
            spacing = ([] if dev == "Man" else
                       [f"(X_MP,{'fall' if closing else 'rise'},late − "
                        f"X_MP,{'rise' if closing else 'fall'},early) · Man_t_RF,CLK"])
            assert (closing is None) is (dev == "Man"), (leg, closing)
            assert syms == launch + [ramp, "1·UI", *spacing, f"{dev}_t_DZ",
                                     "Man_t_Keeper_Response"], (kw, leg, syms)

    # 6. a contention leg: the releaser, the handover UIs, the acquirer
    for kw in ({}, {"handover_UIs": 0.0}, {"handover_UIs": 2.0},
               {"handover_UIs": 2.0, "Man_ede": True, "Per_ede": True},
               {"Man_ede": True, "Per_ede": True},
               {"Man_spec": "SW13_1V2", "Per_spec": "SW13_1V2", "tRF_Man_CLK_ns": 8.3,
                "tRF_Man_DATA_ns": 8.3, "tRF_Per_DATA_ns": 8.3}):
        inp = replace(CalcInputs(), **kw)
        b = compute(inp).breakdowns
        ui = [f"{inp.handover_UIs:g}·UI"] if inp.handover_UIs else []
        odd = round(inp.handover_UIs) % 2 == 1

        # The closing edge is of the polarity each leg reports. The acquirer turns on N_HO UIs
        # after it, on the other polarity at an odd count; a releasing peripheral detects it,
        # or under EDE the edge before it, of the other polarity.
        def acq_rise(leg):
            return "rise," if b[leg].closing_rising != odd else "fall,"

        def rel_fall(leg):
            return "rise," if b[leg].closing_rising != inp.Per_ede else "fall,"

        def zd(dev, syms):
            return [f"{dev}_t_ZD"] + [s for s in syms if s.startswith(f"{dev}_t_ZD,anchor,")]

        # An EDE release from the edge opening the driven UI: the launch, its ramp to 80 %,
        # the EDE Delay, and the UI back to the closing edge. A conventional one is t_DZ.
        def release(dev, syms):
            if not getattr(inp, f"{dev}_ede"):
                return [f"{dev}_t_DZ"]
            (ramp,) = [s for s in syms if s.startswith(f"{dev}_t_RF,DATA,")]
            assert ramp.split(",")[2] in ("rise", "fall"), ramp
            return [f"{dev}_t_DD", *[s for s in syms if s.startswith(f"{dev}_t_DD,anchor,")],
                    ramp, f"{dev}_t_EDE", "UI"]

        syms = [t.symbol for t in b["MP_contention"].terms]
        assert syms == [*release("Man", syms), *ui, "t_PD",
                        f"X_MP,{acq_rise('MP_contention')}early · Man_t_RF,CLK",
                        *zd("Per", syms), "t_PD", "t_PD,mis"], (kw, syms)
        syms = [t.symbol for t in b["PM_contention"].terms]
        assert syms == [f"X_MP,{rel_fall('PM_contention')}late · Man_t_RF,CLK",
                        *release("Per", syms), *ui,
                        *zd("Man", syms), "t_PD,mis"], (kw, syms)
        syms = [t.symbol for t in b["PP_contention"].terms]
        # At zero handover UIs a conventional release and the acquirer's turn-on are of one
        # clock edge, so the acquirer's early detection is on the releaser's slow edge.
        shared = not inp.handover_UIs and not inp.Per_ede
        rise = acq_rise("PP_contention")
        acq = f"X_MP,B,{rise}slow,early" if shared else f"X_MP,B,{rise}early"
        rel = f"X_MP,A,{rel_fall('PP_contention')}late"
        assert syms == [f"({rel} − {acq}) · Man_t_RF,CLK", *release("Per", syms), *ui,
                        *zd("Per", syms), "t_PD,mis,AB"], (kw, syms)


@pytest.mark.gui
def test_the_inequalities_are_numbered_for_reference_in_display_order():
    """1) … 17), one numbering, shared by the tree and the summary.

    A number means the same row everywhere: `_INEQ_NUMBER` is derived from the DISPLAY
    grouping and both renderers read it.

    ")" AND NOT ".", deliberately: the equations carry the "·" multiplication operator and
    decimals like "1.44·8.30", so a leading "1." reads as arithmetic.
    """
    from swi3s_studio.ui.timing_view import _INEQ_GROUPS, _INEQ_NUMBER

    flat = [m for _base, members in _INEQ_GROUPS for m in members]
    assert sorted(_INEQ_NUMBER.values()) == list(range(1, len(INEQUALITIES) + 1))
    assert set(_INEQ_NUMBER) == set(INEQUALITIES), "every inequality gets a number"
    # The display order and INEQUALITIES agree today. They are two separate lists, so if
    # one is ever reordered this says so rather than letting the numbers silently move.
    assert flat == list(INEQUALITIES), (flat, list(INEQUALITIES))

    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    txt = tv.summary_text()
    assert "1) Manager Setup for Peripheral" in txt, txt.splitlines()[:3]
    assert "17) Bus Keeper — Peripheral Releasing" in txt, txt.splitlines()[:3]
    assert "1. Manager" not in txt, "a period would read as part of the arithmetic"

    # And on screen: every equation row is numbered, in order, once each.
    seen = []
    tops = [tv._tree.topLevelItem(i) for i in range(tv._tree.topLevelItemCount())]
    for head in tops:
        for c in range(head.childCount()):
            t = head.child(c).text(0)
            if "≥ 0" in t:
                seen.append(int(t.split(")")[0]))
    assert seen == list(range(1, len(INEQUALITIES) + 1)), seen


# Buses with SoundWire Peripherals, at a Peripheral slew off the equivalents' own, so their
# launches carry an `,anchor` term.
_SOUNDWIRE_PERIPHERALS = (
    {"Per_spec": "SW13_1V2", "tRF_Per_DATA_ns": 4.0},
    {"Man_spec": "SW13_1V2", "Per_spec": "SW13_1V2", "tRF_Per_DATA_ns": 4.0,
     "handover_UIs": 0.0},
)


def test_A_drives_and_B_samples_on_every_pp_leg():
    """A is the driver and B the sampler, on all four P→P legs, and never the reverse.

    THIS NEEDS A HUMAN'S STATEMENT OF INTENT, like `_LEGAL_LANES` does. Nothing in the
    arithmetic prevents a fifth P→P leg from lettering the sampler A: the margin would come
    out identical, since both letters read the same `Per` rows, and the equation on screen
    would be self-consistent while telling the reader the wrong device to change.

    THE RULE. On every P→P leg:
      * A contributes the LAUNCH — `Per_t_DD` on the t_DD legs, `Per_t_ZD` on the `_ho`
        ones — and its own clock detection, `X_MP,A,*`.
      * B contributes the RECEIVER WINDOW — `Per_t_IS` for setup, `Per_t_IH` for hold —
        its clock detection, `X_MP,B,*`, and its detection of A's data, `X_PP,B,*`.

    What flips between the families is A's CORNER, not its identity: `X_MP,A,<edge>,late` is
    charged on setup (a late launch eats the setup window) and `X_MP,A,<edge>,early` is
    credited on hold (an early launch leaves the level valid longer past B's edge). A letter that
    followed the corner instead of the device would look just as consistent.

    Note also what "A drives" does NOT settle, which the notes say per leg: on a HOLD
    leg A's launch is the aggressor, and on `PP_hold_ho` the level it destroys belongs to the
    peripheral that just released, not to A.
    """
    import re
    from dataclasses import replace

    LAUNCH = {"PP_setup": "Per_t_DD", "PP_setup_ho": "Per_t_ZD",
              "PP_hold": "Per_t_DD", "PP_hold_ho": "Per_t_ZD"}
    WINDOW = {"PP_setup": "Per_t_IS", "PP_setup_ho": "Per_t_IS",
              "PP_hold": "Per_t_IH", "PP_hold_ho": "Per_t_IH"}

    for kw in ({}, {"handover_UIs": 0.0}, {"handover_UIs": 2.0}, {"pp_placement": "driver_far"},
               {"Man_ede": True, "Per_ede": True}, *_SOUNDWIRE_PERIPHERALS):
        b = compute(replace(CalcInputs(), **kw)).breakdowns
        for leg in LAUNCH:
            # A SoundWire launch's `,anchor` term is part of A's launch, and a SoundWire
            # receive-row correction's `,ref` term part of B's window; neither reads a row.
            anchors = [t.symbol for t in b[leg].terms if ",anchor" in t.symbol]
            assert all(a.startswith(f"{LAUNCH[leg]},anchor") for a in anchors), (leg, anchors)
            for t in b[leg].terms:
                if ",ref," in t.symbol:
                    assert t.symbol.startswith(f"{WINDOW[leg]},ref,"), (leg, t.symbol)
                    assert t.note.startswith("B") and "sampler" in t.note, (leg, t.note)
            terms = {t.symbol.split(" · ")[0].split(",")[0]: t for t in b[leg].terms
                     if ",anchor" not in t.symbol and ",ref," not in t.symbol}
            launch, window = terms.get(LAUNCH[leg]), terms.get(WINDOW[leg])
            assert launch is not None and window is not None, (leg, sorted(terms))
            assert launch.note.startswith("A"), \
                f"{leg}: the launch ({LAUNCH[leg]}) must be A's — got {launch.note[:40]!r}"
            assert "driver" in launch.note, (leg, launch.note[:60])
            assert window.note.startswith("B") and "sampler" in window.note, \
                f"{leg}: the receiver window ({WINDOW[leg]}) must be B's"
            # And the crossings letter the same way round, which is where a swap would
            # actually change a number: A's is the launcher's detection of the clock.
            crossings = [t.symbol for t in b[leg].terms if "X_" in t.symbol]
            assert crossings, leg
            joined = " ".join(crossings)
            assert "X_MP,A," in joined and "X_MP,B," in joined, (leg, crossings)
            assert "X_PP,B," in joined and "X_PP,A" not in joined, (leg, crossings)
            # A's corner follows the FAMILY, not the letter: late erodes setup, early
            # credits hold. If these ever swap, one of the two is reading the wrong end. The
            # role is the symbol's last token, after any edge qualifier.
            want = "late" if leg.startswith("PP_setup") else "early"
            a_roles = set(re.findall(r"X_MP,A,(?:rise|fall),(?:slow,|fast,)?(late|early)",
                                     joined))
            assert a_roles == {want}, (leg, crossings)


def test_no_pp_leg_reads_one_per_row_for_both_devices():
    """No P→P leg reads one `Per` row for both devices.

    A and B are unrelated parts and each realises its own value of every `Per` parameter.
    The symbols do not letter the device parameters because each `Per` row is read AT MOST
    ONCE per leg, and the ordinary corner search already drives a row read once to the end
    that hurts. A row read twice with opposite signs would let one cornered value serve as
    both charge and credit; it needs a per-device band like the clock's, plus `Per_A_*` /
    `Per_B_*` symbols to name the two ends — not a note.
    """
    import re
    from collections import Counter
    from dataclasses import replace

    for kw in ({}, {"handover_UIs": 0.0}, {"handover_UIs": 2.0}, {"Per_ede": True},
               {"pp_placement": "driver_far"}, *_SOUNDWIRE_PERIPHERALS):
        for leg, b in compute(replace(CalcInputs(), **kw)).breakdowns.items():
            if not leg.startswith("PP_"):
                continue
            rows = Counter()
            for term in b.terms:
                head = term.symbol.split(" · ")[0]
                if ",anchor" in head or ",ref," in head:    # a SoundWire correction, no row
                    continue
                m = re.fullmatch(r"(Per_t_[A-Z]{2})(?:,\w+)*", head)
                if m:
                    rows[m.group(1)] += 1
            twice = [r for r, n in rows.items() if n > 1]
            assert not twice, (
                f"{leg} reads {twice} for both A and B: one cornered value is now serving as "
                f"both a charge and a credit for two independent parts. That needs a "
                f"per-device band and lettered symbols — see `_pp_device_note`")


def test_a_gathered_crossing_states_arithmetic_that_actually_adds_up():
    """A gathered term's SYMBOL, factors and note must all describe the same sum.

    `_gather_lane_terms` folds two crossings of one lane into
    `(X_MP,A,rise,late − X_MP,B,fall,early) · Man_t_RF,CLK`, substituted as
    `(c_late − c_early)·t_RF`. The term's VALUE is computed from the signed total and is
    correct however the decomposition is written, so no margin assertion can catch a wrong
    one: the contributions must be signed relative to the operator hoisted out front.

    So the check is the arithmetic itself, three ways round: the coefficients in `factors` must
    sum to the value in force, the bracketed symbol must carry one crossing name per
    coefficient, and the note must state the same sum in words.
    """
    import re
    from dataclasses import replace

    from swi3s_studio.timing import CalcInputs, compute

    seen = 0
    for kw in ({}, {"handover_UIs": 0.0}, {"handover_UIs": 2.0}, {"Man_ede": True, "Per_ede": True},
               {"pp_placement": "driver_far"}):
        for leg, b in compute(replace(CalcInputs(), **kw)).breakdowns.items():
            for term in b.terms:
                if not term.factors or len(term.factors) < 3:
                    continue
                seen += 1
                *coeffs, trf = term.factors

                # 1. The coefficients, with their own signs, produce the term's value.
                total = sum(coeffs)
                assert abs(term.value_ns) == pytest.approx(abs(total) * trf, abs=1e-9), term
                assert (term.op == "-") == (term.value_ns < 0), term
                assert total > 0, (
                    f"{leg}: the coefficients must be signed RELATIVE to the hoisted operator, "
                    f"so their sum is positive: {coeffs}")
                assert coeffs[0] > 0, \
                    f"{leg}: the bracket must not open with a minus: {coeffs}"

                # 2. The symbol is a bracket holding one crossing per coefficient.
                head = term.symbol.partition(" · ")[0]
                assert head.startswith("(") and head.endswith(")"), term.symbol
                names = [h for h in re.split(r"[−+]", head[1:-1]) if h.strip()]
                assert len(names) == len(coeffs), (term.symbol, coeffs)
                # ...and the bracket's operators match the coefficients' signs.
                ops = re.findall(r"[−+]", head)
                assert ops == ["−" if c < 0 else "+" for c in coeffs[1:]], (head, coeffs)

                # 3. The note states the same sum, opening on the positive contribution.
                m = re.fullmatch(r"([\d.]+) = (.+), at t_RF ([\d.]+) ns", term.note)
                assert m, f"{leg}: unexpected gathered note {term.note!r}"
                assert float(m.group(1)) == pytest.approx(abs(total), abs=5e-3), term.note
                assert float(m.group(3)) == pytest.approx(trf, abs=5e-3), term.note
                bits = re.findall(r"([+−]?)\s*([\d.]+)\s+(\w+)", m.group(2))
                assert len(bits) == len(coeffs), (term.note, coeffs)
                assert not bits[0][0], f"{leg}: the note must not open with a sign: {term.note}"
                note_total = sum(-float(v) if s == "−" else float(v) for s, v, _r in bits)
                assert note_total == pytest.approx(abs(total), abs=5e-3), (
                    f"{leg}: the note says {m.group(2)!r} = {note_total:.3f} but claims "
                    f"{abs(total):.3f} — its signs are not relative to the hoisted operator")

    assert seen, "no gathered crossing found — has _gather_lane_terms stopped running?"


def test_a_crossing_term_shows_a_positive_coefficient_under_its_operator():
    """A `coefficient · t_RF` term shows its coefficient positive and carries the sign in its
    operator: the operator is `-` exactly where the value subtracts, and the value is the
    product of the factors. At a large ground shift an early crossing's coefficient is
    negative, its crossing before its edge's 20 % point, and its term's operator flips."""
    from dataclasses import replace

    from swi3s_studio.timing import CalcInputs, compute

    flipped = 0
    for kw in ({}, {"V_noise_pp_frac": 0.2}, {"V_noise_pp_frac": 0.2, "Per_shape": "exp"}):
        for leg, b in compute(replace(CalcInputs(), **kw)).breakdowns.items():
            for term in b.terms:
                if not term.factors or len(term.factors) != 2 or " · " not in term.symbol:
                    continue
                coeff, trf = term.factors
                assert coeff >= 0.0, (leg, term)
                assert abs(term.value_ns) == pytest.approx(coeff * trf, abs=1e-12), (leg, term)
                if term.value_ns:
                    assert (term.op == "-") == (term.value_ns < 0), (leg, term)
                flipped += term.symbol.startswith("X_MP,fall,early") and term.op == "-"
    assert flipped, "the sweep must reach a negative early crossing coefficient"


def test_the_calculator_docstring_counts_the_legs_it_evaluates():
    """The module docstring states how many legs `INEQUALITIES` holds and points at it."""
    from swi3s_studio.timing import INEQUALITIES, calculator

    doc = calculator.__doc__ or ""
    first = doc.splitlines()[0]
    assert f"{len(INEQUALITIES)} inequalities" in first, first
    assert "`INEQUALITIES`" in doc and "ADDING AN INEQUALITY" in doc
    assert "SWI3S_Timing_Analysis.tex" not in doc, \
        "the docstring names no derivation document"


@pytest.mark.gui
def test_the_parameter_sections_and_where_the_ramp_models_live():
    """Rise/Fall Times holds the t_RF rows and the per-edge slew; System Properties holds the
    V_SEOS tolerance, the noise fraction, the bus length and the length mismatch. Each card
    carries its title in its own top-left cell, and the two ramp-model pickers are in the top
    bar, which does not scroll, not in a card."""
    from PySide6.QtWidgets import QApplication, QLabel

    from swi3s_studio.ui.timing_view import SECTIONS, TimingView
    QApplication.instance() or QApplication([])
    sections = dict(SECTIONS)
    assert list(sections) == ["RX Thresholds", "RX Timing", "TX Timing", "Handover Timing",
                              "Rise/Fall Times", "System Properties"]
    assert sections["Rise/Fall Times"][-1] == "τ (per-edge slew)"
    assert sections["System Properties"] == ["δ (V_SEOS tol)", "α (V_noise / V_SEOS)",
                                             "bus length (cm)", "t_PD,mis fraction"]
    tv = TimingView()
    assert len(tv._section_cards) == len(SECTIONS), (len(tv._section_cards), len(SECTIONS))
    for card, (title, _rows) in zip(tv._section_cards, SECTIONS):
        assert title in [lab.text() for lab in card.findChildren(QLabel)]
    for combo in (tv._man_shape, tv._per_shape):
        assert tv._topbar.isAncestorOf(combo)
        assert not any(card.isAncestorOf(combo) for card in tv._section_cards)


# Each crossing corner's (transmitter, receiver) device, indexing `CalcInputs.supply_corners`'s
# (Manager, Peripheral, Peripheral B). A declared table, updated by hand with a new crossing.
_CROSSING_DEVICES = {
    "mp_late_rise": (0, 1), "mp_early_fall": (0, 1),
    "mp_late_rise_b": (0, 2), "mp_early_fall_b": (0, 2), "sigma_pm_hold_rf_clk_b": (0, 2),
    "mp_late_fall": (0, 1), "mp_late_fall_b": (0, 2), "mp_early_rise_per": (1, 2),
    "mp_late_rise_data": (0, 1), "mp_early_fall_data": (0, 1),
    "mp_late_rise_per": (1, 2), "mp_early_fall_per": (1, 2),
    "sigma_pm_setup": (0, 1), "sigma_pm_setup_clk": (0, 1), "sigma_pm_setup_data": (1, 0),
    "sigma_pm_setup_clk_dgnd_pos": (0, 1), "sigma_pm_setup_clk_dgnd_neg": (0, 1),
    "sigma_pm_setup_data_dgnd_pos": (1, 0), "sigma_pm_setup_data_dgnd_neg": (1, 0),
    "sigma_pm_hold_rr": (0, 1), "sigma_pm_hold_rr_clk": (0, 1), "sigma_pm_hold_rr_data": (1, 0),
    "sigma_pm_hold_rf_clk": (0, 1), "sigma_pm_hold_rf_data": (1, 0),
    "mp_late_fall_data": (0, 1), "mp_early_rise_data": (0, 1), "mp_late_fall_per": (1, 2),
    "sigma_pm_setup_fall_clk_dgnd_pos": (0, 1), "sigma_pm_setup_fall_clk_dgnd_neg": (0, 1),
    "sigma_pm_setup_fall_data_dgnd_pos": (1, 0), "sigma_pm_setup_fall_data_dgnd_neg": (1, 0),
    "sigma_pm_hold_ff_clk": (0, 1), "sigma_pm_hold_ff_data": (1, 0),
    "sigma_pm_hold_fr_data": (1, 0),
}


def test_one_device_has_one_supply_and_each_leg_reports_its_worst_assignment():
    """A crossing takes its transmitter's supply as its rail and its receiver's for its
    threshold; each leg's margin is its least over every assignment of V_SEOS ± tolerance to
    the three devices, at the assignment it records, and no supply inside the tolerance
    leaves less: none of each device's nominal, its two ends and the two points halfway to
    them, on a linear and an exponential ramp."""
    import itertools
    from dataclasses import replace

    from swi3s_studio.timing.calculator import _compute_at
    supplies = (0.95, 1.0, 1.05)
    corners = CalcInputs().crossing_corners(supplies)
    assert set(corners) == set(_CROSSING_DEVICES)
    for name, c in corners.items():
        tx, rx = _CROSSING_DEVICES[name]
        assert (c.vdd_tx, c.rx_supply) == (supplies[tx], supplies[rx]), name
    for inp in (CalcInputs(),
                CalcInputs(Man_shape="exp", Per_shape="exp", tRF_Man_CLK_ns=8.3,
                           tRF_Per_DATA_ns=3.0),
                CalcInputs(Man_spec="SW13_1V2", Per_spec="SW13_1V2")):
        d = inp.V_SEOS_tol_frac
        assert len(inp.supply_corners()) == 8
        res = compute(inp)
        # Each supply assignment at each set of fast-edge lanes (`CalcInputs.fast_data_edge`).
        lanes = inp.fast_edge_lanes()
        edges = [frozenset(), frozenset(lanes)]
        runs = [_compute_at(replace(inp, fast_data_edge=e), s)
                for e in edges for s in inp.supply_corners()]
        inside = (1 - d, 1 - d / 2, 1.0, 1 + d / 2, 1 + d)
        inner = [_compute_at(replace(inp, fast_data_edge=e), s) for e in edges
                 for s in itertools.product(inside, repeat=3)]
        for leg in INEQUALITIES:
            b = res.breakdowns[leg]
            # Assignments within 1e-12 ns of the least tie (`compute`).
            assert b.margin_ns == pytest.approx(
                min(r.breakdowns[leg].margin_ns for r in runs), rel=0.0, abs=1e-12), leg
            at = _compute_at(replace(inp, fast_data_edge=b.fast_data_edge), b.supplies)
            assert at.breakdowns[leg].margin_ns == b.margin_ns, leg
            assert min(r.breakdowns[leg].margin_ns for r in inner) >= b.margin_ns - 1e-12, leg
    nominal = compute(CalcInputs(V_SEOS_tol_frac=0.0))
    assert {b.supplies for b in nominal.breakdowns.values()} == {(1.0, 1.0, 1.0)}


def test_a_row_point_survives_copy_deepcopy_and_pickle():
    """A `RowPoint` in the picks `find_worst_corner_rows_all` returns copies and pickles as a
    `RowPoint` with its text and `at`, a slew row's and a fraction row's alike."""
    import copy
    import pickle

    from swi3s_studio.timing.calculator import RowPoint
    for point in (RowPoint(0.3, 7.9), RowPoint(0.25, 0.025, "at 2.50 %")):
        picks = {"MP_setup": {"row": point}}
        for twin in (copy.copy(point), copy.deepcopy(picks)["MP_setup"]["row"],
                     pickle.loads(pickle.dumps(picks))["MP_setup"]["row"]):
            assert type(twin) is RowPoint
            assert (str(twin), twin.at) == (str(point), point.at)


@pytest.mark.parametrize("ede", [False, True])
def test_a_keeper_timeline_draws_the_corner_its_leg_is_priced_on(ede, monkeypatch):
    """Each keeper leg's timeline draws the keeper's threshold at the corner
    `calculator._keeper_case` returns for the leg's supplies, the one the leg prices: with
    `_keeper_case` returning a corner whose threshold is moved 1 % of nominal, the timeline's
    threshold is that corner, on a conventional and on an EndDriveEarly release."""
    from dataclasses import replace

    from swi3s_studio.timing import calculator, timeline
    real = calculator._keeper_case
    returned = []

    def moved(*args, **kwargs):
        corner, coef, note = real(*args, **kwargs)
        corner = replace(corner, rx_threshold=corner.rx_threshold + 0.01)
        returned.append(corner)
        return corner, coef, note

    monkeypatch.setattr(calculator, "_keeper_case", moved)
    inp = CalcInputs(Man_ede=ede, Per_ede=ede, handover_UIs=0.0)
    for leg in ("keeper_Man", "keeper_Per"):
        returned.clear()
        b = compute(inp).breakdowns[leg]
        at = replace(inp, fast_data_edge=b.fast_data_edge)
        tl = timeline.leg_timeline(at, leg)
        drawn = [t.corner for t in tl.thresholds if t.receiver == "Manager"
                 and t.corner.bound in calculator.keeper_threshold_names(at)]
        assert drawn and all(any(d is c for c in returned) for d in drawn), \
            (leg, drawn, returned)


def test_a_lane_decomposition_off_its_envelope_is_refused(monkeypatch):
    """Every crossing envelope equals the sum of its lane decomposition to the sum's
    precision; an envelope off by more raises AssertionError, under `python -O` too."""
    import dataclasses

    from swi3s_studio.timing import calculator
    real = calculator._crossing_lanes

    def off(*args, **kwargs):
        x = real(*args, **kwargs)
        return dataclasses.replace(x, delta_MP={k: v + 1e-6 for k, v in x.delta_MP.items()})
    monkeypatch.setattr(calculator, "_crossing_lanes", off)
    with pytest.raises(AssertionError, match=r"lane decomposition \S+ != envelope \S+; a "
                                             r"displayed coefficient x t_RF must equal"):
        calculator.compute(CalcInputs())
