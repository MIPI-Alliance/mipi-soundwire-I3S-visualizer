"""Cross-engine placement guardrail — the two LIVE placement engines must agree.

Analysis mode renders the bus grid from the C++ core (`swi3score.grid_from_csv`);
Visualization-mode authoring renders it from the Python `swviz` engine (via
`model/viz_engine.py::render_payload`). Their §14.2.5 placement is held equal
transitively through the golden suite, but this asserts it DIRECTLY: for each data
port (solo-placed to avoid clash-interaction differences), the two engines put the
same DP-owned cells at the same (row, col, slot); a Sink port's wide bit has a cell on its
sample UI alone in both (`test_sink_wide_bit_follows_swviz`).

If one engine's cascade changes without the other, this fails. The
`test_cross_engine_all_configs_*` sweep runs EVERY example config (all flow modes), so a
placement rule such as {ASW5203} TX_PRESENT in RX_CONTROLLED must land in both engines.

Scope note: the sweep compares DATA + TX_PRESENT, which are DataPort-exclusive slots.
The Flow Control Port's guard and tail share their slot kinds with the data port's, so the
sweep leaves the FCP out; the DataPort guard/tail are covered by test_visualizer_placement's
golden. The DRQ of a port with interval skipping is compared directly
(`test_a_drq_in_the_last_ui_of_an_interval_follows_that_intervals_skip`).

Run: PYTHONPATH=. python3 -m pytest tests/test_grid_cross_engine.py
"""
import glob
import os
import tempfile

import swi3score
from config_text import text_of

from swi3s_studio import import_notes
from swi3s_studio.model import viz_engine
from swi3s_studio.model.bus_config import BusConfig, Device, Manager, demo_config
from swi3s_studio.model.grid_slots import GridSlot

# DP-owned kinds both engines emit as bit cells (GridSlot 1–6 == C++ SwI3sSlot 1–6).
# S0/S1/HANDOVER (viz-only) and CDS (is_cds) are system slots handled separately.
_DATA_KINDS = {int(GridSlot.DATA), int(GridSlot.TX_PRESENT), int(GridSlot.GUARD_0),
               int(GridSlot.GUARD_1), int(GridSlot.TAIL), int(GridSlot.DRQ)}
# DataPort-EXCLUSIVE slots — the FCP never emits DATA/TX_PRESENT, so these compare
# cleanly across all flow modes (see the module scope note).
_DP_ONLY_KINDS = {int(GridSlot.DATA), int(GridSlot.TX_PRESENT)}
_TXP = int(GridSlot.TX_PRESENT)
_CDS_COL = 0     # Studio reserves column 0 for the control stream

_HERE = os.path.dirname(os.path.abspath(__file__))
_EXAMPLES = os.path.join(os.path.dirname(_HERE), "visualizer_examples")


def _owned(cells, kinds=_DATA_KINDS):
    """DP-owned cells as (dp,row,col,slot), excluding the CDS column."""
    return {(c["dp"], c["row"], c["col"], c["slot"]) for c in cells
            if c["dp"] >= 0 and not c.get("is_cds") and c["slot"] in kinds
            and c["col"] != _CDS_COL}


def _solo_paths(cfg, td):
    """Yield (dp_index, csv_path) for each enabled data port, solo-enabled."""
    for i, dp in enumerate(cfg.dataports):
        if not dp.enabled:
            continue
        solo = BusConfig.from_dict(cfg.to_dict())
        for j, other in enumerate(solo.dataports):
            other.enabled = (j == i)
        yield i, solo.to_csv_file(os.path.join(td, f"solo{i}.csv"))


def test_cross_engine_solo_placement_matches():
    cfg = demo_config()
    rows = max(1, min(int(cfg.rows_to_draw), 64))
    with tempfile.TemporaryDirectory() as d:
        placed = False
        for i, path in _solo_paths(cfg, d):
            placed = True
            cpp = _owned(swi3score.grid_from_config(text_of(path), rows))
            viz = _owned(viz_engine.render_payload(path, rows)[0])
            assert cpp == viz, (f"DP{i} placement differs between C++ and swviz engines: "
                                f"C++-only={sorted(cpp - viz)[:5]} "
                                f"swviz-only={sorted(viz - cpp)[:5]}")
        assert placed, "demo config has no enabled data ports"


def _all_example_csvs():
    return sorted(glob.glob(os.path.join(_EXAMPLES, "**", "*.csv"), recursive=True))


def test_cross_engine_all_configs_data_placement():
    """Every example config, every flow mode: the C++ core and swviz place the same
    DATA + TX_PRESENT cells for each solo data port, so a placement rule (e.g. {ASW5203}
    TX_PRESENT) must land in both engines."""
    csvs = _all_example_csvs()
    assert len(csvs) == 96, f"expected the vendored example corpus of 96 configs, found {len(csvs)}"
    fails = []
    for csv in csvs:
        cfg = BusConfig.from_csv(csv)
        rows = max(1, min(int(cfg.rows_to_draw), 64))
        with tempfile.TemporaryDirectory() as d:
            for i, path in _solo_paths(cfg, d):
                cpp = _owned(swi3score.grid_from_config(text_of(path), rows), _DP_ONLY_KINDS)
                viz = _owned(viz_engine.render_payload(path, rows)[0], _DP_ONLY_KINDS)
                if cpp != viz:
                    rel = os.path.relpath(csv, _EXAMPLES)
                    fails.append(f"{rel} DP{i}: C++-only={sorted(cpp - viz)[:3]} "
                                 f"swviz-only={sorted(viz - cpp)[:3]}")
    assert not fails, "cross-engine DATA/TX_PRESENT mismatches:\n  " + "\n  ".join(fails)


def test_sink_wide_bit_follows_swviz(tmp_path):
    """Each enabled demo port as a solo Sink with a wide bit (BitWidth_REG 1 and 2), in every
    flow mode: on every configuration swviz does not flag as an error, the core places the
    DATA and TX_PRESENT cells swviz places, each on its sample UI alone."""
    from swi3s_studio.analysis.issues import ERROR
    compared = 0
    for bit_width in (1, 2):
        for flow_mode in (0, 1, 2, 3):
            cfg = demo_config()
            for dp in cfg.dataports:
                if dp.enabled:
                    dp.port_direction, dp.bit_width, dp.flow_mode = True, bit_width, flow_mode
            for i, path in _solo_paths(cfg, str(tmp_path)):
                cells, _clashes, issues, _ncols, _nrows = viz_engine.render_payload(path, 16)
                if any(x.severity == ERROR for x in issues):
                    continue
                cpp = _owned(swi3score.grid_from_config(text_of(path), 16), _DP_ONLY_KINDS)
                viz = _owned(cells, _DP_ONLY_KINDS)
                assert cpp == viz, (f"DP{i} BitWidth {bit_width} FlowMode {flow_mode}: "
                                    f"C++-only={sorted(cpp - viz)[:3]} "
                                    f"swviz-only={sorted(viz - cpp)[:3]}")
                compared += 1
    assert compared, "no configuration swviz accepts was compared"


def test_txpresent_present_iff_flow_controlled():
    """{ASW5203}: TX_PRESENT is placed iff the DP is flow-controlled (TX_CONTROLLED,
    RX_CONTROLLED, or ASYNC) and never in NORMAL — asserted for BOTH engines. This is a
    SPEC-conformance check, not an equivalence one, so it catches a defect present
    identically in both engines."""
    from swi3s_studio.swviz.models.enums import FlowMode
    base = BusConfig.from_csv(
        os.path.join(_EXAMPLES, "directed_tests", "rx_synchronous_flow_control.csv"))
    cases = [(int(FlowMode.NORMAL), False), (int(FlowMode.TX_CONTROLLED), True),
             (int(FlowMode.RX_CONTROLLED), True), (int(FlowMode.ASYNC), True)]
    with tempfile.TemporaryDirectory() as d:
        for fm, expect_txp in cases:
            cfg = BusConfig.from_dict(base.to_dict())
            for dp in cfg.dataports:
                if dp.enabled:
                    dp.flow_mode = fm
            rows = max(1, min(int(cfg.rows_to_draw), 64))
            path = cfg.to_csv_file(os.path.join(d, f"fm{fm}.csv"))
            cpp_txp = any(c["slot"] == _TXP and not c.get("is_cds")
                          for c in swi3score.grid_from_config(text_of(path), rows))
            viz_txp = any(c["slot"] == _TXP and not c.get("is_cds")
                          for c in viz_engine.render_payload(path, rows)[0])
            assert cpp_txp == expect_txp, (
                f"C++ FlowMode={fm}: TX_PRESENT present={cpp_txp}, expected {expect_txp}")
            assert viz_txp == expect_txp, (
                f"swviz FlowMode={fm}: TX_PRESENT present={viz_txp}, expected {expect_txp}")


def test_cell_dp_is_the_logical_dataport_number_not_the_slot_index():
    """A cell's `dp` must be the DataPortNumber, identically in both engines.

    Every config in the example corpus numbers its ports by position, so this fixture — four
    peripheral ports each using their own DP0, on devices 0-3 — is named explicitly to
    separate the two. The C++ core reports `dpNumber >= 0 ? dpNumber : index`; swviz must
    map its slot index the same way.

    Asserted as an equivalence AND against the CSV's own declaration, so the test also fails
    if both engines drift the same way.
    """
    csv = os.path.join(_HERE, "fixtures", "flow_control_demo.csv")
    assert os.path.isfile(csv), f"missing fixture {csv}"
    with import_notes.collect():               # the fixture's missing CDS rows are noted
        cfg = BusConfig.from_csv(csv)
    rows = max(1, min(int(cfg.rows_to_draw), 64))

    declared = {i: (-1 if dp.device == Manager() else dp.device.number, dp.dp_number)
                for i, dp in enumerate(cfg.dataports) if dp.enabled}
    numbers = [n for _dev, n in declared.values()]
    assert numbers != sorted(set(declared)), \
        "fixture no longer separates DataPortNumber from slot index — this test is now blind"

    with tempfile.TemporaryDirectory() as d:
        for i, path in _solo_paths(cfg, d):
            dev_declared, dp_declared = declared[i]
            cpp = {(c["device"], c["dp"]) for c in swi3score.grid_from_config(text_of(path), rows)
                   if c["dp"] >= 0 and not c.get("is_cds")}
            viz = {(c["device"], c["dp"]) for c in viz_engine.render_payload(path, rows)[0]
                   if c["dp"] >= 0 and not c.get("is_cds")}

            # Both engines report the DECLARED DataPortNumber, never the slot index.
            for label, seen in (("C++", cpp), ("swviz", viz)):
                assert {n for _dev, n in seen} == {dp_declared}, (
                    f"slot {i} declares DataPortNumber={dp_declared} but {label} reports "
                    f"dp={sorted({n for _dev, n in seen})} — a slot index leaked through")

            # ...and on the device, INCLUDING the manager sentinel. A config encodes the
            # manager as device 0 + ManagerDataport=True because DeviceNumber_REG holds 0..11
            # and cannot carry -1; both engines must recombine that pair. This config also
            # has a genuine device-0 peripheral port.
            assert cpp == viz, (
                f"DP slot {i}: engines disagree on (device, dp): "
                f"C++-only={sorted(cpp - viz)} swviz-only={sorted(viz - cpp)}")
            assert viz == {(dev_declared, dp_declared)}, \
                f"slot {i} should be ({dev_declared}, {dp_declared}), got {sorted(viz)}"

    assert any(dev < 0 for dev, _n in declared.values()), \
        "fixture no longer contains a manager data port — the sentinel case is now untested"


_TAIL_FIGURE = os.path.join(_EXAMPLES, "spec_figures", "PCM_AND_PDM_Streams_with_PHY_Tail_Bits.csv")
_TAIL = int(GridSlot.TAIL)
_S0 = int(GridSlot.S0)


def _cells_at(cells):
    """{(row, col): {(dp, slot)}} of `cells`, the CDS excluded."""
    out: dict = {}
    for c in cells:
        if not c.get("is_cds"):
            out.setdefault((c["row"], c["col"]), set()).add((c["dp"], c["slot"]))
    return out


def test_a_managers_tail_into_its_own_two_ui_sync0_is_suppressed():
    """The spec's "PCM & PDM Streams with PHY Tail Bits" figure: the Manager's DP8 data ends
    in Column 17 of Rows 0-2 and its Tail is suppressed, the Manager owning the next UI, the
    first of its 2-UI Sync0 in Columns 18 and 19; DP8's Tail in Column 10 of Row 3 and DP2's in
    Column 16 are placed. The swviz engine renders exactly those cells."""
    with import_notes.collect():
        cfg = BusConfig.from_csv(_TAIL_FIGURE)
    assert cfg.s0_width == 2 and cfg.num_columns + 1 == 20
    at = _cells_at(viz_engine.render_payload(_TAIL_FIGURE, 8)[0])
    for row in range(3):
        assert (8, int(GridSlot.DATA)) in at[(row, 17)]
        assert at[(row, 18)] == at[(row, 19)] == {(-1, _S0)}, row
    assert (8, _TAIL) in at[(3, 10)] and (2, _TAIL) in at[(3, 16)]
    tails = {(rc, dp) for rc, owned in at.items() for dp, slot in owned if slot == _TAIL
             and dp >= 0}
    assert {(rc, dp) for rc, dp in tails if rc[1] >= 18} == set()


def test_the_core_places_the_figures_cells_as_the_swviz_engine_does():
    """`grid_from_csv` lays out the same figure as the swviz engine: Sync0 in its S0Width
    columns, 18 and 19, of every row, no Tail in them, and the same per-port cells."""
    cells = swi3score.grid_from_config(text_of(_TAIL_FIGURE), 8)
    at = _cells_at(cells)
    for row in range(8):
        assert (-1, _S0) in at[(row, 18)] and (-1, _S0) in at[(row, 19)], row
        assert not {dp for dp, slot in at[(row, 18)] | at[(row, 19)] if slot == _TAIL}, row
    assert _owned(cells) == _owned(viz_engine.render_payload(_TAIL_FIGURE, 8)[0])


def test_a_one_ui_sync0_leaves_the_managers_tail_before_it(tmp_path):
    """With S0Width 1 the same figure's Sync0 is Column 19 alone, and both engines place
    DP8's Tail in Column 18 of Rows 0-2."""
    with open(_TAIL_FIGURE, encoding="utf-8") as f:
        text = f.read().replace("\nS0Width,2\n", "\nS0Width,1\n")
    path = tmp_path / "s0_1.csv"
    path.write_text(text, encoding="utf-8")
    cpp = _owned(swi3score.grid_from_config(text_of(str(path)), 8))
    assert cpp == _owned(viz_engine.render_payload(str(path), 8)[0])
    assert {(8, row, 18, _TAIL) for row in range(3)} <= cpp


def test_a_drq_in_the_last_ui_of_an_interval_follows_that_intervals_skip(tmp_path):
    """Both engines gate a DRQ in the last UI of an interval by that interval's skip.

    The config of the swviz engine's own test (test_drq_clash.py): a Sink port in
    RX_CONTROLLED with two-row intervals and every second interval skipped, its DRQ at
    FCP_Offset 1 in the last column, so the DRQ is the interval's last UI. The two engines
    place the same DATA, TX_PRESENT and DRQ cells, and the DRQ lands in Rows 1 and 5."""
    from swi3s_studio.swviz.models.enums import FlowMode
    cfg = BusConfig(num_columns=15, skipping_denominator=2, rows_to_draw=8)
    dp = cfg.dataports[0]
    dp.enabled = True
    dp.device = Device(3)
    dp.port_direction = True
    dp.flow_mode = int(FlowMode.RX_CONTROLLED)
    dp.enable_ch = 0b1
    dp.horizontal_start = 2
    dp.interval = 1
    dp.skipping_numerator = 1
    dp.fcp_horizontal_start = 15
    dp.fcp_offset = 1
    path = cfg.to_csv_file(str(tmp_path / "drq_last_ui.csv"))
    kinds = _DP_ONLY_KINDS | {int(GridSlot.DRQ)}
    cpp = _owned(swi3score.grid_from_config(text_of(path), 8), kinds)
    viz = _owned(viz_engine.render_payload(path, 8)[0], kinds)
    assert cpp == viz, f"C++-only={sorted(cpp - viz)} swviz-only={sorted(viz - cpp)}"
    assert sorted(row for _dp, row, _col, slot in cpp if slot == int(GridSlot.DRQ)) == [1, 5]
