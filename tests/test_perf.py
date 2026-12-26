"""Performance-regression benchmarks: wall-clock CEILINGS on the hot paths.

These are cliff detectors, not micro-benchmarks — an order-of-magnitude regression
(multi-second engine builds, per-row CSV loops) FAILS here. They catch a change in
complexity, not a constant-factor difference between machines. Marked `perf` so they run in
their own CI job (`pytest -m perf`) and are excluded from the normal suite
(`pytest -m "not perf"`).

Ceilings per machine and per workload kind (tests/perf_scale.py):
- A ceiling here, median, worst or single run, is written for the reference machine that
  tests/perf_reference.json names, and goes through `ceiling(seconds, kind=...)`.
- `ceiling()` scales it by this machine's speed factor for that kind,
  max(1, measured / reference): the median of 5 runs of the kind's calibration workload,
  measured once per session, over the reference machine's recorded median. The
  `perf margins` section prints every kind's factor.
- A ceiling names its kind; `ceiling()` with none, or with a kind perf_scale does not
  define, is an error (tests/test_perf_scale.py). A case's kind is what its timed code
  spends its time on:
  - allocation (building and freeing millions of small Python objects):
    test_reading_a_workspace_at_its_size_limit_budget,
    test_a_register_map_that_builds_past_its_limit_stops_within_budget,
    test_reading_a_sal_meta_json_at_its_size_limit_budget
  - compute (Python and NumPy work over existing data, the native core, Qt):
    test_decode_demo_capture_ceiling, test_engine_build_ceiling,
    test_digital_csv_import_ceiling, test_sal_v3_encode_ceiling, test_vcd_import_ceiling,
    test_link_control_decode_ceiling, test_tx_persist_columns_ceiling,
    test_command_filter_first_keystroke_ceiling,
    test_guard_suppressing_build_stays_linear_in_rows, test_low_entropy_locate_ceiling,
    test_decoded_samples_rebuild_ceiling, test_tx_persist_inline_threshold_stays_inline,
    test_cursor_move_budget_with_every_dock_visible,
    test_link_switch_budget_with_every_dock_visible, test_zoom_and_pan_budget,
    test_the_widest_line_weight_paints_within_budget, test_timing_recompute_budget,
    test_a_timing_diagram_lays_out_within_its_ceiling,
    test_grid_cells_at_with_a_config_csv_does_not_replay_the_csv,
    test_the_registers_rebuild_at_a_register_maps_size_limit_budget,
    test_the_v3_chain_search_over_hostile_blobs_budget,
    test_the_v3_chain_search_over_hostile_zip_members_budget,
    test_the_path_forms_of_a_line_at_the_name_reviews_limit_budget,
    test_the_whitespace_judgement_of_a_long_path_budget,
    test_check_2_is_linear_in_each_hostile_family_budget,
    test_the_rate_engine_stays_linear_at_its_size_limit,
    test_the_rate_engine_ends_on_rows_whose_grids_no_seed_extends,
    test_the_link_control_walk_stays_linear_in_the_edges_it_reads,
    test_envelope_time_independent_of_gaps, test_even_runs_vectorised,
    test_a_transport_reading_with_many_stretch_starts_takes_a_plain_readings_time,
    test_a_bin_pair_loads_in_the_time_its_rate_reading_takes,
    test_the_probe_of_a_20m_edge_bin_pair_is_bounded,
    test_a_version_0_sal_loads_in_the_time_its_rate_reading_takes
- Not caught: a uniform constant-factor slowdown of a workload on a machine that is slow at
  that kind. The factor absorbs it there, so only the reference machine sees it.
- A factor is never below 1, which stops a ceiling from tightening, not from loosening: a
  factor varies between sessions on one machine, the reference machine included, by more
  than the code under test moves with it, so a ceiling has headroom for that variation.
- Not scaled: the ratios that check a growth rate or compare two paths in one process, and
  memory bounds.
- On a shared CI runner, a ceiling given `shared_runner_s` takes that value unscaled.
- A reference recorded under another interpreter series is reported in `perf margins` and
  as a warning. Re-record the reference on the reference machine, after changing a
  calibration workload:
      python tests/perf_scale.py --record
  and on a new reference machine:
      python tests/perf_scale.py --record --new-machine

Run: PYTHONPATH=. python3 -m pytest -m perf tests/test_perf.py
(A bare `pytest` skips these: pyproject.toml's addopts default is -m "not perf".)
"""
import gc
import os
import pathlib
import random
import statistics
import tempfile
import time

import perf_scale
import pytest
import swi3score
from conftest import record_perf
from perf_scale import ceiling

from swi3s_studio import decode
from swi3s_studio.ingest import digital_csv
from swi3s_studio.paths import data_file

pytestmark = pytest.mark.perf


@pytest.fixture(scope="session", autouse=True)
def _calibration():
    """This machine's speed factor, measured once per session before the first ceiling."""
    return perf_scale.calibrate()


@pytest.fixture(autouse=True)
def _no_gc_pause():
    """Collect first, then keep the cyclic GC out of the timed region. A gen-2 pass over
    whatever an earlier test left behind lands on one timed call at random and can double
    it; that cost is the host process, not the code under test."""
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()

_RATE = 98_304_000


def _elapsed(fn) -> float:
    t0 = time.perf_counter()
    fn()
    return time.perf_counter() - t0


def test_decode_demo_capture_ceiling():
    """Decode a few thousand UIs of synthetic bus — guards the C++ decode + Python glue."""
    levels = swi3score.make_demo_levels(2000)
    dt = _elapsed(lambda: decode(swi3score.MemorySampleSource(levels, _RATE, 4),
                             starts_at_cold_start=True))
    limit = ceiling(8.0, kind="compute")
    assert dt < limit, f"decode took {dt:.2f}s (ceiling {limit:.1f}s) — perf regression?"


def test_engine_build_ceiling():
    """Build the visualizer bus model at a moderate row count with several data ports —
    guards the engine's per-tick placement loop (O(rows x cols x DPs)) + the popcount.

    Speed is NOT a goal of the Python model. swi3score, the C++ core, is the fast
    implementation; swviz/models/dataport.py is a functional model of a hardware
    implementation, published in the MIPI specification, and it optimises for a spec
    reader's comprehension instead. The ceiling below is a runaway guard (an accidental
    O(n^2), a re-decode per tick), not a defence of micro-optimisation.
    """
    from swi3s_studio.swviz.core.engine import BusModelBuilder
    from swi3s_studio.swviz.models.interface import Interface
    from swi3s_studio.swviz.viz import VizConfig

    def build():
        iface, viz = Interface(), VizConfig()
        iface.NumColumns_REG = 15
        for i in range(4):                       # 4 DPs in NON-overlapping column windows
            dp = iface.data_ports[i].config      # (clash-free, so no warning-log spam skews
            dp.EnableCh_REG = 0b1                #  the timing) — still ticks every rowxcol.
            dp.HorizontalStart_REG = 1 + i * 3
            dp.HorizontalCount_REG = 2
            viz.data_ports[i].enabled = True
            iface.set_dp_device(i, i)
        BusModelBuilder(iface, 512, viz).build()

    dt = _elapsed(build)
    limit = ceiling(15.0, kind="compute")
    assert dt < limit, f"engine build took {dt:.2f}s (ceiling {limit:.1f}s) — perf regression?"


def test_digital_csv_import_ceiling():
    """Vectorized digital-CSV import over ~100k rows — guards scan and load_capture (all
    vectorized, no per-row Python loops)."""
    n = 100_000
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "big.csv")
        with open(p, "w") as f:
            f.write("Time [s], Clock, Data\n")
            f.writelines(f"{s / _RATE:.12g},{s & 1},{(s // 3) & 1}\n" for s in range(n))

        def run():
            digital_csv.scan(p)
            digital_csv.load_capture(p, clock_col=1, data_col=2)

        dt = _elapsed(run)
    limit = ceiling(12.0, kind="compute")
    assert dt < limit, (f"digital-CSV import took {dt:.2f}s (ceiling {limit:.1f}s) — "
                        "perf regression?")



def test_sal_v3_encode_ceiling():
    """Write 10M transitions as a Logic-2 version-3 blob — guards the array delta encoder
    (saleae_binary.encode_v3_deltas; no per-transition Python loop)."""
    import numpy as np

    from swi3s_studio.ingest import saleae_binary
    rng = np.random.default_rng(0)
    s = np.cumsum(rng.integers(1, 400, 10_000_000)).astype(np.uint64)
    dt = _elapsed(lambda: saleae_binary.build_logic2_channel_v3(
        False, s, sample_rate_hz=500e6, unix_ms=0, frac_ms=0.0, capture_end=int(s[-1]) + 5))
    limit = ceiling(6.0, kind="compute")
    assert dt < limit, f"v3 encode took {dt:.2f}s (ceiling {limit:.1f}s) — perf regression?"

def _write_busy_vcd(path, steps: int) -> int:
    """A VCD of `steps` time steps: a clock change at every one, and a data, an enable, an
    8-bit bus and a long-named signal changing every 4th, 8th, 8th and 16th. Returns the
    number of value changes."""
    changes = 5
    with open(path, "w", encoding="utf-8") as f:
        f.write("$timescale 1ns $end\n$var wire 1 ! clk $end\n$var wire 1 % dat $end\n"
                "$var wire 1 a en $end\n$var wire 8 v bus $end\n"
                "$var wire 1 longer_ident x $end\n$enddefinitions $end\n"
                "#0\n$dumpvars\n0!\n0%\n0a\nb0 v\n0longer_ident\n$end\n")
        block = 200_000
        for base in range(1, steps + 1, block):
            out = []
            for t in range(base, min(base + block, steps + 1)):
                out.append(f"#{t}\n{t & 1}!\n")
                if t & 3 == 0:
                    out.append(f"{(t >> 2) & 1}%\n")
                if t & 7 == 0:
                    out.append(f"{(t >> 3) & 1}a\nb{t & 255:b} v\n")
                if t & 15 == 0:
                    out.append(f"{(t >> 4) & 1}longer_ident\n")
            f.write("".join(out))
    return changes + steps + steps // 4 + 2 * (steps // 8) + steps // 16


def test_vcd_import_ceiling(tmp_path):
    """Count the transitions of a 10M-change VCD and load its clock and data — guards the
    native value-change reader (swi3score.VcdScanner; no per-token Python loop, and no
    NumPy pass per read step)."""
    from swi3s_studio.ingest import vcd
    path = str(tmp_path / "busy.vcd")
    changes = _write_busy_vcd(path, 6_400_000)
    assert changes >= 10_000_000

    def run():
        counts, cut, _t = vcd.transition_counts_until(path)
        cap = vcd.load_capture(path, "!", "%", max_bytes=0)
        assert not cut and counts["!"] == cap.clock_edges.size == 6_400_000

    dt = _elapsed(run)
    limit = ceiling(1.5, kind="compute")
    assert dt < limit, f"VCD import took {dt:.2f}s (ceiling {limit:.2f}s) — perf regression?"


_V0_EDGES = 8_000_000       # big enough that a search per chunk over an unaligned view is seconds


def _v0_times():
    """The clock (4/5 of `_V0_EDGES` times at random gaps of 2 to 39 samples at 48 MHz) and
    the data (1/5, a subset of the clock's)."""
    import numpy as np
    rng = np.random.default_rng(1)
    c = np.cumsum(rng.integers(2, 40, _V0_EDGES * 4 // 5))
    return c / 48e6, np.sort(rng.choice(c, _V0_EDGES // 5, replace=False)) / 48e6


def _v0_blob(times) -> bytes:
    from swi3s_studio.ingest import saleae_binary as sb
    return (sb.V0_HEADER.pack(b"<SALEAE>", 0, 0, 0, 0.0, float(times[-1]) + 1e-6, times.size)
            + times.astype("<f8").tobytes())


def test_a_bin_pair_loads_in_the_time_its_rate_reading_takes(tmp_path):
    """Loading a version-0 .bin pair takes at most 1.5 times the rate reading of the same
    times in aligned arrays, plus a fixed allowance: the reader hands the engine aligned
    arrays, whose searches cost the chunk they read, not the line."""
    from swi3s_studio.ingest import saleae_binary as sb
    clk, dat = _v0_times()
    a, b = str(tmp_path / "digital_0.bin"), str(tmp_path / "digital_1.bin")
    sb.write_channel(a, False, clk)
    sb.write_channel(b, False, dat)
    aligned = _elapsed(lambda: sb.rate_reading({"a": clk.copy(), "b": dat.copy()},
                                               [0.0, 0.0], [], "x"))
    dt = _elapsed(lambda: sb.load_capture(a, b, max_bytes=0))
    limit = 1.5 * aligned + ceiling(0.5, kind="compute")
    record_perf(".bin pair load, 8M edges", dt, limit, dt, limit)
    assert dt < limit, (f"the .bin load took {dt:.2f}s against {aligned:.2f}s for the aligned "
                        f"rate reading (ceiling {limit:.2f}s)")


def test_the_probe_of_a_20m_edge_bin_pair_is_bounded(tmp_path):
    """Probing a .bin pair of 20M transitions a file reads the rate from the probe's bound of
    times, in a second or two (the peak's bound is test_ingest_memory_guards')."""
    import numpy as np

    from swi3s_studio.ingest import probe
    from swi3s_studio.ingest import saleae_binary as sb
    paths = [str(tmp_path / "c.bin"), str(tmp_path / "d.bin")]
    for path, seed in zip(paths, (1, 2)):
        s = np.cumsum(np.random.default_rng(seed).integers(2, 40, 20_000_000)) / 500e6
        sb.write_channel(path, False, s, 0.0, float(s[-1]) + 1e-6)
        del s
    dt = _elapsed(lambda: probe.probe(paths))
    limit = ceiling(4.0, kind="compute")
    record_perf(".bin probe, 20M edges a file", dt, limit, dt, limit)
    assert dt < limit, f"the .bin probe took {dt:.2f}s (ceiling {limit:.2f}s)"


def test_a_version_0_sal_loads_in_the_time_its_rate_reading_takes(tmp_path):
    """Loading a .sal of two version-0 members at their declared rate takes at most twice the
    rate reading of the same times in aligned arrays at that rate, plus a fixed allowance."""
    import json
    import zipfile
    from fractions import Fraction

    from swi3s_studio.ingest import saleae_binary as sb
    from swi3s_studio.ingest import saleae_sal
    from swi3s_studio.ingest.timebase import Declared
    clk, dat = _v0_times()
    path = str(tmp_path / "c.sal")
    meta = {"binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(2)],
            "data": {"legacySettings": {"sampleRate": {"digital": 48_000_000}}}}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", _v0_blob(clk))
        z.writestr("digital-1.bin", _v0_blob(dat))
    declared = [Declared(Fraction(48_000_000), "the file")]
    aligned = _elapsed(lambda: sb.rate_reading({"a": clk.copy(), "b": dat.copy()},
                                               [0.0, 0.0], declared, "x"))
    dt = _elapsed(lambda: saleae_sal.load_capture(path, 0, 1, max_bytes=0))
    limit = 2 * aligned + ceiling(0.3, kind="compute")
    record_perf("version-0 .sal load, 8M edges", dt, limit, dt, limit)
    assert dt < limit, (f"the v0 .sal load took {dt:.2f}s against {aligned:.2f}s for the "
                        f"aligned rate reading (ceiling {limit:.2f}s)")


# --- Whole-capture-scan cliff detectors -------------------------------------
# A per-cursor-move / per-toggle op must not scan the WHOLE capture (O(#UIs)) instead of
# O(active/#edges).
# It hides from the other perf tests because they use tiny captures — these use a large
# SYNTHETIC capture (edges only, no decode) so the O(#UIs) path is unmistakably slow
# while the correct O(#edges) path stays sub-second.

_BIG_UIS = 30_000_000     # clock edges (≈ UIs); big enough that an O(#UIs) scan is seconds


def _big_capture():
    """A large synthetic Capture — 30M clock edges (one per UI) + SPARSE data edges — for
    the whole-capture-scan ceilings. No decode; just the two edge arrays the scans walk."""
    import numpy as np

    from swi3s_studio.ingest.capture import Capture
    ce = np.arange(_BIG_UIS, dtype=np.uint64) * 4 + 10
    de = np.arange(0, _BIG_UIS, 500, dtype=np.uint64) * 4 + 12    # 1 data edge / 500 UIs
    return Capture(clock_edges=ce, data_edges=de, initial_clock=False,
                   initial_data=True, sample_rate_hz=500_000_000, source="test")


def test_link_control_decode_ceiling():
    """Cold/Warm-start detection must read only a bounded PREFIX of the edges — a bring-up
    is a few dozen slow pulses at the very start. The cost is independent of the capture's
    length. The capture is built before the timer starts: the ceiling times the decode
    alone."""
    from swi3s_studio.analysis.link_control import decode_link_control
    cap = _big_capture()
    dt = _elapsed(lambda: decode_link_control(cap))
    limit = ceiling(0.5, kind="compute")
    assert dt < limit, (f"decode_link_control took {dt:.2f}s (ceiling {limit:.2f}s) — "
                        "decode_link_control must not scan every edge")


def _reset_then(n: int, line: str):
    """A 1.6 ms LC:10 reset at 500 MHz, then `n` edges after it: on DP 10 µs apart (a pulse
    train), or on DN as glitch pairs 2 µs apart, each of which the glitch rule cancels."""
    import numpy as np

    from swi3s_studio.ingest.capture import Capture
    r = 500
    dp = np.array([50 * r, 1650 * r], dtype=np.uint64)
    if line == "clock":
        dp = np.concatenate([dp, (1730 * r + np.arange(n) * 10 * r).astype(np.uint64)])
        dn = np.zeros(0, dtype=np.uint64)
    else:
        dn = (1700 * r + np.arange(n) // 2 * 2 * r + np.arange(n) % 2 * 10).astype(np.uint64)
    return Capture(clock_edges=dp, data_edges=dn, initial_clock=False, initial_data=False,
                   sample_rate_hz=500_000_000, source="test")


@pytest.mark.parametrize("line", ["clock", "data"])
def test_the_link_control_walk_stays_linear_in_the_edges_it_reads(line):
    """Reading settled edges costs time linear in the raw edges read: each doubling of the
    edges after a reset (80k to 320k) costs at most 2.5x the time (best of three each). On
    DP the walk also stops at COLD_START_TRANSITIONS."""
    from swi3s_studio.analysis.link_control import decode_link_controls
    times = []
    for n in (80_000, 160_000, 320_000):
        caps = [_reset_then(n, line) for _ in range(3)]        # found once per capture
        times.append(min(_elapsed(lambda: decode_link_controls(c)) for c in caps))
    for small, large in zip(times, times[1:]):
        assert large / max(small, 5e-3) <= 2.5, times
    assert times[-1] < ceiling(1.0, kind="compute"), times


def test_tx_persist_columns_ceiling():
    """TX-map persistence must scan the region's DATA EDGES (O(#edges)), never every UI
    with np.logical_or.at. Drive the scan over a 30M-UI region with sparse data edges; the
    cost follows the data edges, not the UI count. (A throwaway demo
    session's capture/segment is swapped for the big synthetic one — tx_persist_columns
    only reads those two.)"""
    from swi3s_studio.session import Session
    cap = _big_capture()
    sess = Session.from_demo(64)
    sess.capture = cap
    sess.segments = [{"start_ui": 1, "column_count": 8,
                      "start_sample": int(cap.clock_edges[2]),
                      "end_sample": int(cap.clock_edges[-1]), "row_base": 0}]
    sess._tx_persist_cache = {}
    dt = _elapsed(lambda: sess.tx_persist_columns(int(cap.clock_edges[100])))
    limit = ceiling(1.5, kind="compute")
    assert dt < limit, (f"tx_persist_columns took {dt:.2f}s (ceiling {limit:.2f}s) — "
                        "tx_persist_columns must not scan every UI")


def test_command_filter_first_keystroke_ceiling():
    """The free-text filter's FIRST sweep after a model reset, which is the expensive one.

    QSortFilterProxyModel re-tests every source row on the first invalidateFilter, and the
    row-text cache is cold after set_commands/set_peripheral_maps — so the first character
    typed into Filter ▸ Expression renders the whole table on the GUI thread, after every
    load, re-decode and Clear All Filters. The row string is built via _display_text (no
    QModelIndex, no role dispatch), not through self.data(self.index(row, col)) for all
    twelve columns.

    A CEILING, NOT A BENCHMARK: generous enough for a loaded runner, tight enough to catch
    a row string built through the index and role path at 50k rows.
    """
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.model.registers import RegisterMap
    from swi3s_studio.session import Session
    from swi3s_studio.ui.command_table import CommandFilterProxy, CommandTableModel

    QApplication.instance() or QApplication([])
    cmds = list(Session.from_demo(2000).commands)
    assert cmds, "the demo produced no commands to filter"
    rows = 50_000
    model = CommandTableModel((cmds * (rows // len(cmds) + 1))[:rows],
                             RegisterMap.default(), 1_000_000)
    proxy = CommandFilterProxy()
    proxy.setSourceModel(model)

    def first_sweep():
        proxy.set_text("wr")
        proxy.rowCount()          # forces the filter to run over every source row

    dt = _elapsed(first_sweep)
    assert proxy.rowCount() > 0, "the filter matched nothing — the measurement is hollow"
    limit = ceiling(3.0, kind="compute")
    assert dt < limit, (
        f"the first filter keystroke took {dt:.2f}s over {rows:,} commands "
        f"(ceiling {limit:.1f}s). "
        "The row cache must be built through _display_text, not data()/index() per cell, "
        "which runs on the GUI thread.")


def test_guard_suppressing_build_stays_linear_in_rows():
    """A build whose data writes suppress their own guards, once per row.

    `remove_bits_matching` defers its removals to one `compact()`, so the build stays linear
    in the row count; rebuilding the whole `bits` list per call is QUADRATIC.

    Asserts the SHAPE, not just a ceiling: a wall-clock limit alone would pass on a fast
    machine even if the quadratic term came back, so this checks that 4x the rows costs well
    under 8x the time. The ceiling is there too, for the case where everything is slow.
    """
    import logging

    from swi3s_studio.swviz.core.engine import BusModelBuilder
    from swi3s_studio.swviz.models.interface import Interface
    from swi3s_studio.swviz.viz import VizConfig

    logging.disable(logging.CRITICAL)
    try:
        def build(rows):
            iface, viz = Interface(), VizConfig()
            iface.NumColumns_REG = 30
            for slot in (0, 1):
                dp = iface.data_ports[slot].config
                dp.EnableCh_REG = 0b11
                dp.SampleSize_REG = 7
                dp.HorizontalStart_REG = 1 + slot * 12
                dp.HorizontalCount_REG = 10
                dp.Interval_REG = 0
                dp.GuardEnable_REG = True
                dp.TailWidth_REG = 1
                viz.data_ports[slot].enabled = True
                iface.set_dp_device(slot, 3)
            return BusModelBuilder(iface, rows, viz).build()

        small = _elapsed(lambda: build(500))
        large = _elapsed(lambda: build(2000))          # 4x the rows
        limit = ceiling(8.0, kind="compute")
        assert large < limit, (
            f"a 2000-row guarded build took {large:.2f}s (ceiling {limit:.1f}s)")
        # Guard the growth rate, with room for timer noise on a tiny `small`.
        ratio = large / max(small, 1e-3)
        assert ratio < 8.0, (
            f"4x the rows cost {ratio:.1f}x the time ({small:.2f}s -> {large:.2f}s): the "
            "cost must stay linear: bus_model.bits must not be rebuilt per removal")
    finally:
        logging.disable(logging.NOTSET)


def test_low_entropy_locate_ceiling():
    """The tight wall-clock ceiling for the low-entropy sub-capture search.

    A constant (never-toggling) sub-pattern makes almost every offset in the main capture an
    exact match, which without a cap on collected hits is O(N * hits). tests/test_subcapture.py
    keeps a LOOSE bound in the default suite — a hang is worth catching on every config — and
    the ceiling that would notice a slowdown lives here, where runner jitter cannot redden an
    ordinary run. The ceiling is a cliff detector.
    """
    import numpy as np

    from swi3s_studio.analysis.subcapture import locate_subcapture
    from swi3s_studio.ingest.capture import Capture

    n = 8_000_000
    clk = (np.arange(1, n + 1, dtype=np.int64) * 2).astype(np.uint64)
    main = Capture(clock_edges=clk, data_edges=np.zeros(0, dtype=np.uint64),
                   initial_clock=False, initial_data=False, sample_rate_hz=1_000_000, source="test")
    sub_clk = (np.arange(1, 601, dtype=np.int64) * 2).astype(np.uint64)
    sub = Capture(clock_edges=sub_clk, data_edges=np.zeros(0, dtype=np.uint64),
                  initial_clock=False, initial_data=False, sample_rate_hz=1_000_000, source="test")
    # A data line that toggles a sample after every clock edge matches nothing in `main` (whose
    # data line is constant) and is not the complement of its clock (a PHY3 pair is refused).
    sub_no_match = Capture(clock_edges=sub_clk, data_edges=sub_clk + np.uint64(1),
                           initial_clock=False, initial_data=False,
                           sample_rate_hz=1_000_000, source="test")

    found = {}

    def both():
        found["exact"] = locate_subcapture(main, sub)              # the exact-match path (capped)
        found["none"] = locate_subcapture(main, sub_no_match)      # the seed path (no matches)

    dt = _elapsed(both)
    assert found["exact"] and all(m["score"] == 1.0 for m in found["exact"]), (
        "the constant sub-pattern matched nothing: the exact-match path was not timed")
    assert found["none"] == [], "the toggling sub-pattern matched: the seed path was not timed"
    limit = ceiling(1.0, kind="compute")
    assert dt < limit, (f"low-entropy locate took {dt:.2f}s (ceiling {limit:.2f}s) — "
                        "perf regression?")


def test_decoded_samples_rebuild_ceiling():
    """A cursor move that leaves the Samples window rebuilds the pane — bound that rebuild.

    The Decoded Samples pane is a QTableWidget refilled WHOLESALE, not a virtual model, so
    re-centring costs 2 * _SAMPLE_HALF_WINDOW * len(_COLS) fresh QTableWidgetItems, on the
    GUI thread, on every cursor move that leaves the loaded window.

    Two things can redden this: raising _SAMPLE_HALF_WINDOW, or making _fill_row more
    expensive per cell. The ceiling is loose because offscreen Qt elides the per-item layout
    that dominates on a real display — it is here to catch the order of magnitude, and 8000
    rows would need ~9x the budget.
    """
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.decoded_sample_view import DecodedSampleView
    from swi3s_studio.ui.main_window import _SAMPLE_HALF_WINDOW

    QApplication.instance() or QApplication([])

    assert _SAMPLE_HALF_WINDOW <= 1000, (
        f"_SAMPLE_HALF_WINDOW is {_SAMPLE_HALF_WINDOW}: the pane rebuild is O(window) and a "
        "bigger window only buys a CHANCE of staying inside it, so this trades the common "
        "case away for the rare one. See the constant's comment in main_window.")

    view = DecodedSampleView()
    view.set_sample_rate(_RATE)
    rows = [{"start_sample": i * 64, "value": 0xABCD, "sample_size": 16, "device": 1,
             "dp": 2, "channel": 0, "row": i, "signed": -1} for i in range(2 * _SAMPLE_HALF_WINDOW)]
    view.set_samples(rows)                      # warm the font metrics / column sizing
    dt = _elapsed(lambda: view.set_samples(rows))
    assert view.shown_span() is not None, "the pane loaded nothing — the measurement is hollow"
    limit = ceiling(1.0, kind="compute")
    assert dt < limit, (
        f"the Samples pane rebuild took {dt:.2f}s for {len(rows):,} rows "
        f"(ceiling {limit:.2f}s) — "
        "a wholesale QTableWidget refill on the GUI thread, on every cursor move that "
        "leaves the loaded window.")


def test_tx_persist_inline_threshold_stays_inline():
    """_TX_PERSIST_SYNC_MAX_UIS must bound the scan to an INLINE budget, not to what the
    scan can eventually manage.

    TX-map persistence scans a whole config region. main_window computes it on the GUI
    thread when the region is at or below this many UIs and on a worker thread above, so
    the constant IS the freeze a cursor move can cause.

    This drives the scan over a region of exactly the threshold size and holds it to a
    ceiling a user would not notice, so raising the constant reddens the gate. The ceiling
    is generous for a loaded runner; test_tx_persist_columns_ceiling separately guards the
    scan's own O(#edges) behaviour at a much larger size.
    """
    import numpy as np

    from swi3s_studio.ingest.capture import Capture
    from swi3s_studio.session import Session
    from swi3s_studio.ui.main_window import _TX_PERSIST_SYNC_MAX_UIS

    n = int(_TX_PERSIST_SYNC_MAX_UIS)
    ce = (np.arange(1, n + 1, dtype=np.int64) * 4).astype(np.uint64)
    de = (np.arange(0, n, 500, dtype=np.int64) * 4 + 2).astype(np.uint64)
    cap = Capture(clock_edges=ce, data_edges=de, initial_clock=False,
                  initial_data=False, sample_rate_hz=_RATE, source="test")
    sess = Session.from_demo(64)
    sess.capture = cap
    sess.segments = [{"start_ui": 1, "column_count": 8,
                      "start_sample": int(ce[2]), "end_sample": int(ce[-1]),
                      "row_base": 0}]
    sess._tx_persist_cache = {}
    dt = _elapsed(lambda: sess.tx_persist_columns(int(ce[100])))
    limit = ceiling(0.35, kind="compute")
    assert dt < limit, (
        f"a region of {n:,} UIs -- the largest computed INLINE on the GUI thread -- took "
        f"{dt:.2f}s (ceiling {limit:.2f}s). Either the scan got slower or "
        f"_TX_PERSIST_SYNC_MAX_UIS was raised; every millisecond here is a cursor-move "
        f"freeze. Send bigger regions to _start_tx_persist_worker instead.")


def test_cursor_move_budget_with_every_dock_visible():
    """The WHOLE cursor cascade, with every dock open.

    Every other ceiling here times one function; this drives the cascade across every dock,
    all ten of them visible: raw view, register replay, command selection, CDS symbols,
    Decoded Samples, and the bus grid among them.

    THE FIXTURE SIZE IS THE POINT: on a small demo a capture-PROPORTIONAL per-move cost
    barely registers. from_demo(20000) holds over 5 M UIs and more than one config region,
    the scale of a multi-second real capture; the test asserts both.

    The ceilings are cliff detectors with headroom for a slower runner, not for drift; the
    medians are in the `perf margins` section.

    A KNOWN constant being raised is caught deterministically elsewhere: by
    _SAMPLE_HALF_WINDOW <= 1000 in test_decoded_samples_rebuild_ceiling and by the counts in
    tests/test_cursor_cost.py. This wall clock catches the cost nobody has bounded yet: a
    new scan on the cascade, a pane that stopped checking its dock, an O(capture) call added
    to a paint path.
    """
    import time

    from PySide6.QtWidgets import QApplication, QDockWidget

    from swi3s_studio.session import Session
    from swi3s_studio.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.resize(1800, 1000)
    w.show()
    w.load_session(Session.from_demo(20000, cold_start=True, register_map=w._rmap))
    docks = w.findChildren(QDockWidget)
    for d in docks:
        d.setVisible(True)
    app.processEvents()
    shown = sum(1 for d in docks if d.isVisible())
    assert shown == len(docks) >= 10, (
        f"{shown}/{len(docks)} docks visible — the cascade is not loaded on every dock")
    s = w._session
    assert len(s.capture.clock_edges) > 5_000_000, (
        f"fixture is only {len(s.capture.clock_edges):,} UIs — too small for a "
        "capture-proportional per-move cost to show, which is the whole reason it is this big")
    assert len(s.segments) >= 2, (
        f"fixture has {len(s.segments)} config region(s); the per-region cold paths "
        "(tx_persist_columns) need more than one to be exercised at all")

    ce = s.capture.clock_edges
    targets = [int(ce[int(len(ce) * f)]) for f in (0.1, 0.35, 0.6, 0.85, 0.2, 0.7, 0.45, 0.9)]
    w._on_cursor(targets[0])                      # warm caches / first-show costs
    app.processEvents()

    times = []
    for smp in targets:
        t0 = time.perf_counter()
        w._on_cursor(smp)
        app.processEvents()
        times.append(time.perf_counter() - t0)
    times.sort()
    median, worst = times[len(times) // 2], times[-1]
    ceiling_s = ceiling(0.12, kind="compute", shared_runner_s=0.24)
    worst_ceiling = ceiling(0.25, kind="compute", shared_runner_s=0.5)
    record_perf("cursor move", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s, (
        f"median cursor move {median * 1000:.0f} ms across {shown} visible docks over "
        f"{len(ce):,} UIs (ceiling {ceiling_s * 1000:.0f} ms; worst "
        f"{worst * 1000:.0f} ms). "
        "Something on the cascade is doing work proportional to the capture on the GUI "
        "thread — see tests/test_cursor_cost.py for which counts to check first.")
    assert worst < worst_ceiling, (
        f"worst cursor move {worst * 1000:.0f} ms (ceiling {worst_ceiling * 1000:.0f} ms), "
        f"median {median * 1000:.0f} ms. A single move stalling while the rest are fast is a COLD "
        "path — a first-visit scan must run on a worker (_TX_PERSIST_SYNC_MAX_UIS), not inline.")



def test_link_switch_budget_with_every_dock_visible():
    """Switching Links with every dock open, on two Links at the cursor test's scale.

    A switch re-binds every per-Link pane to the other Link's cached state. The caches that
    make it cheap (the Timing pane's measurement, the command table's column fit) are pinned DETERMINISTICALLY by counts in
    tests/test_links_gui.py, because a ceiling loose enough for a shared runner cannot see
    them. This is the cliff detector for what those counts do not cover, a new O(capture)
    step on the bind. The ceilings are cliff detectors; the medians are in the `perf margins`
    section. A shared CI runner gets ceilings of 1.5 s and 2.4 s.
    """
    import time

    from PySide6.QtWidgets import QApplication, QDockWidget

    from swi3s_studio.session import Session
    from swi3s_studio.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.resize(1800, 1000)
    w.show()
    w.load_session(Session.from_demo(20000, cold_start=True, register_map=w._rmap))
    w.load_session(Session.from_demo(20000, cold_start=True, variant="flow_control",
                                     register_map=w._rmap), add_link=True)
    docks = w.findChildren(QDockWidget)
    for d in docks:
        d.setVisible(True)
    app.processEvents()
    hidden = [d.objectName() for d in docks if not d.isVisible()]
    assert not hidden, f"docks not visible, so the switch does not bind them: {hidden}"
    for i in (0, 1):                                    # first shows build the caches
        w.switch_link(i)
        app.processEvents()
    times = []
    for i in (0, 1, 0, 1, 0, 1, 0, 1):
        t0 = time.perf_counter()
        w.switch_link(i)
        app.processEvents()
        times.append(time.perf_counter() - t0)
    times.sort()
    median, worst = times[len(times) // 2], times[-1]
    ceiling_s = ceiling(0.75, kind="compute", shared_runner_s=1.5)
    worst_ceiling = ceiling(1.2, kind="compute", shared_runner_s=2.4)
    record_perf("Link switch", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s, (
        f"median Link switch {median * 1000:.0f} ms (ceiling {ceiling_s * 1000:.0f} ms; "
        f"worst {worst * 1000:.0f} ms). Something on the bind is doing "
        "work proportional to the capture — check the counts in tests/test_links_gui.py "
        "first.")
    assert worst < worst_ceiling, (
        f"worst Link switch {worst * 1000:.0f} ms (ceiling {worst_ceiling * 1000:.0f} ms), "
        f"median {median * 1000:.0f} ms.")

_SAL_WRITER = r"""
import json, sys, zipfile
import numpy as np
from swi3s_studio.ingest import saleae_binary as sb
n, path = int(sys.argv[1]), sys.argv[2]
rng = np.random.default_rng(7)
meta = {"data": {"legacySettings": {"sampleRate": {"digital": 500000000}}},
        "binData": [{"type": "Digital", "file": "digital-0.bin", "deviceChannel": 0},
                    {"type": "Digital", "file": "digital-1.bin", "deviceChannel": 1}]}
with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("meta.json", json.dumps(meta))
    for i in (0, 1):
        e = np.cumsum(rng.integers(1, 40, size=n)).astype(np.uint64)
        z.writestr("digital-%d.bin" % i, sb.build_channel_v3(False, e, chunk_size=65536,
                                                              capture_end=40 * n + 1))
        del e
"""

# SAMPLE CURRENT RSS ACROSS THE LOAD AND TAKE THE MAX. Not `ru_maxrss`, which is a
# high-water mark for the whole PROCESS and therefore measures the load only when the load is
# the biggest thing that process ever did (on some platforms IMPORTING peaks higher than a
# small load). Sampling the CURRENT footprint is immune to anything that happened before the
# load, and it measures precisely what est_peak_bytes models — the peak of the load itself.
_SAL_PEAK_PROBE = r"""
import json, sys, threading, time
try:
    import psutil
except Exception:
    print(json.dumps({"no_psutil": True})); raise SystemExit(0)
from swi3s_studio.ingest import saleae_sal as ss

proc = psutil.Process()
path = sys.argv[1]
cost = ss.estimate_cost(path, channels=[0, 1])
rss = lambda: proc.memory_info().rss
before = rss()
peak = [before]
stop = threading.Event()

def sample():
    while not stop.is_set():
        peak[0] = max(peak[0], rss())
        time.sleep(0.002)

t = threading.Thread(target=sample, daemon=True)
t.start()
cap = ss.load_capture(path, 0, 1, max_bytes=0)
peak[0] = max(peak[0], rss())
stop.set(); t.join(timeout=1.0)
print(json.dumps({"predicted": cost.est_peak_bytes, "before": before, "peak": peak[0],
                  "edges": int(len(cap.clock_edges) + len(cap.data_edges))}))
"""


def test_the_peak_estimate_matches_a_measured_load(tmp_path):
    """est_peak_bytes is a PREDICTION OF RSS; this compares it to a measured RSS.

    Build a .sal (10M transitions per channel), load it whole in a clean subprocess, and
    compare the prediction against that process's own peak RSS. Two bounds, and the
    directions mean different things:
      * predicted >= actual -- the guard must never promise a load will fit and be wrong,
        so the whole-file branch must carry _STREAM_TRANSIENT, not the bare sum.
      * predicted <= 3x actual -- the guard must not refuse loads that would have fitted,
        which is the failure mode of "just multiply everything by a big number".
    """
    import json
    import subprocess
    import sys

    import swi3s_studio

    repo = str(pathlib.Path(swi3s_studio.__file__).resolve().parent.parent)
    env = dict(os.environ, PYTHONPATH=repo)
    sal = str(tmp_path / "measured.sal")
    n = 10_000_000                         # ~0.16 GB of edges: dominates interpreter baseline

    write = subprocess.run([sys.executable, "-c", _SAL_WRITER, str(n), sal],
                           env=env, capture_output=True, text=True)
    assert write.returncode == 0, f"fixture writer failed:\n{write.stderr[-2000:]}"

    def probe(src, label):
        r = subprocess.run([sys.executable, "-c", src, sal],
                           env=env, capture_output=True, text=True)
        assert r.returncode == 0, f"{label} probe failed:\n{r.stderr[-2000:]}"
        return json.loads(r.stdout.strip().splitlines()[-1])

    loaded = probe(_SAL_PEAK_PROBE, "peak")
    if loaded.get("no_psutil"):
        pytest.skip("psutil unavailable, so the load's peak footprint cannot be sampled — "
                    "the model's arithmetic is still covered by "
                    "test_the_peak_estimate_carries_the_decode_transient")
    predicted = int(loaded["predicted"])
    actual = int(loaded["peak"]) - int(loaded["before"])

    assert actual > 100_000_000, (
        f"the load's peak footprint was only {actual / 1e9:.3f} GB "
        f"({int(loaded['before']) / 1e9:.3f} GB before, {int(loaded['peak']) / 1e9:.3f} GB at "
        "peak), close enough to noise that the comparison below is meaningless — either the "
        "fixture needs to be bigger or the load did not happen")
    assert predicted >= actual, (
        f"est_peak_bytes predicted {predicted / 1e9:.3f} GB but the load actually took "
        f"{actual / 1e9:.3f} GB ({actual / predicted:.2f}x). The guard UNDER-predicts, so it "
        "will let a capture through that does not fit. The transient belongs on the edge term "
        "(uncompressed + est_edge_bytes * _STREAM_TRANSIENT).")
    assert predicted <= 3 * actual, (
        f"est_peak_bytes predicted {predicted / 1e9:.3f} GB for a load that took "
        f"{actual / 1e9:.3f} GB ({predicted / actual:.2f}x). Over-predicting refuses captures "
        "that would have opened fine, and the window prompt is not free to the user.")


def test_zoom_and_pan_budget():
    """Wheel-zoom and pan on a timeline ribbon carrying 100k commands.

    What a zoom costs is the ribbon's per-pixel tick decimation: a bisect to the view and a
    vectorised per-column maximum (tests/test_timeline_decimation.py pins the answer). The
    ceilings are cliff detectors that a slow shared runner clears and a per-command Python
    loop does not.
    tests/test_timeline_interaction.py pins by COUNT that a zoom moves no cursor and rebuilds
    no pane, which is the rest.
    """
    import time

    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.timeline import TimelineRibbon

    app = QApplication.instance() or QApplication([])
    n = 100_000
    r = TimelineRibbon()
    r.resize(1600, TimelineRibbon.BAND_HEIGHT)
    r.show()
    kinds = ("Ping", "WriteA32", "ReadA32", "Commit")
    r.set_events([{"start_sample": i * 1000 + (i * 37) % 500, "command": kinds[i % 4],
                   "bus_row": i} for i in range(n)], n * 1000)
    app.processEvents()

    def wheel(dy=0, dx=0):
        pos = QPointF(r.width() * 0.4, r.height() / 2)
        QApplication.sendEvent(r, QWheelEvent(pos, r.mapToGlobal(pos), QPoint(0, 0),
                                              QPoint(dx, dy), Qt.NoButton, Qt.NoModifier,
                                              Qt.NoScrollPhase, False))
        r.repaint()                                   # the paint is the cost being timed

    wheel(dy=120)                                     # warm the first paint
    times = []
    for kw in [dict(dy=120)] * 6 + [dict(dx=-120)] * 6 + [dict(dy=-120)] * 6:
        t0 = time.perf_counter()
        wheel(**kw)
        times.append(time.perf_counter() - t0)
    times.sort()
    median, worst = times[len(times) // 2], times[-1]
    ceiling_s, worst_ceiling = ceiling(0.025, kind="compute"), ceiling(0.05, kind="compute")
    assert median < ceiling_s, (
        f"median zoom/pan step {median * 1000:.1f} ms over {n:,} commands "
        f"(ceiling {ceiling_s * 1000:.0f} ms, "
        f"worst {worst * 1000:.1f} ms): the ribbon's tick decimation is "
        "doing per-command work; the decimation must not loop over every command")
    assert worst < worst_ceiling, (
        f"worst zoom/pan step {worst * 1000:.1f} ms (ceiling {worst_ceiling * 1000:.0f} ms)")


def test_the_widest_line_weight_paints_within_budget(monkeypatch):
    """Preferences ▸ Waveforms lets the Audio and Capture traces be up to 4 px wide, and a
    pen wider than 1 px is stroked far more slowly. Each pane is timed on the full-size demo
    at 4 px, a 1400 px wide paint, median of 7. The cost is a step from 1 px to anything
    wider, not a slope. The ceilings catch a cliff, not drift."""
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui import line_style
    from swi3s_studio.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("SWI3S_DEMO_SAMPLES", "48000")   # the app's demo, not conftest's 300
    line_style.set_preferences({"weights": {"audio": line_style.MAX_WEIGHT,
                                            "capture": line_style.MAX_WEIGHT}})
    win = MainWindow()
    win.resize(1600, 1000)
    win.show()
    win.load_demo()
    app.processEvents()
    audio, raw = win._audio_view, win._raw_view
    assert {curve.opts["pen"].width() for _p, curve, *_r in audio._plots} == {4}
    assert raw._dp_curve.opts["pen"].width() == 4

    def paint_audio():
        audio.reset_zoom()
        audio._tracks_host.resize(1400, 4 * 130)
        audio._tracks_host.grab()

    def paint_capture():
        raw._plot.setXRange(0, raw._total / raw._rate * 0.02, padding=0)
        raw._plot.resize(1400, 400)
        raw._plot.grab()

    for name, fn, reference_s in (("Audio", paint_audio, 0.08),
                                  ("Capture", paint_capture, 0.15)):
        fn()                                           # warm
        times = sorted(_elapsed(fn) for _ in range(7))
        limit = ceiling(reference_s, kind="compute")
        assert times[3] < limit, (
            f"{name} paints in {times[3] * 1000:.1f} ms median at 4 px (ceiling "
            f"{limit * 1000:.0f} ms)")


def _time_recompute(tv, app, repeats: int = 5) -> tuple:
    """(median, worst) seconds of `repeats` recomputes of `tv`, each from its start to its
    result applied (the corner search runs on the page's worker; `flush_recompute` waits for
    it), and each asserted to have computed margins: a recompute refused (a page still
    loading, an input the model cannot evaluate) returns at once and would time nothing."""
    times = []
    assert not tv._loading, "the Timing page is still loading, so a recompute does nothing"
    tv.flush_recompute()                # the page's first recompute is not timed
    for _ in range(repeats):
        tv._rendered = None
        t0 = time.perf_counter()
        tv._recompute()
        tv.flush_recompute()
        app.processEvents()
        times.append(time.perf_counter() - t0)
        assert tv._compute_error == "" and tv._rendered is not None, (
            f"the recompute computed no margins: {tv._compute_error or 'nothing rendered'}")
    times.sort()
    return times[len(times) // 2], times[-1]


def test_timing_recompute_budget():
    """One Timing Calculator recompute: every inequality's worst corner in both columns.

    The corner search evaluates each perturbed row once for all inequalities together
    (`find_worst_corner_rows_all`), searching alpha and delta jointly with the slews and tau,
    and each evaluation runs every leg at each device-supply assignment. The ceilings are
    1.5 s (median) and 2.25 s (worst) on the reference machine, and 3.0 s and 4.5 s on a
    shared CI runner. A page with a SoundWire Peripheral is timed separately, against its
    own ceilings of 2.4 s and 3.5 s (4.5 s and 6.5 s on a shared CI runner). The
    `perf margins` section prints the medians.
    """
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.timing.spec_source import is_soundwire
    from swi3s_studio.ui.timing_view import TimingView

    app = QApplication.instance() or QApplication([])
    tv = TimingView()
    tv.show()
    app.processEvents()
    ceiling_s = ceiling(1.5, kind="compute", shared_runner_s=3.0)
    worst_ceiling = ceiling(2.25, kind="compute", shared_runner_s=4.5)
    median, worst = _time_recompute(tv, app)
    record_perf("Timing recompute", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s, (
        f"median Timing recompute {median * 1000:.0f} ms (ceiling {ceiling_s * 1000:.0f} ms): "
        "the worst-corner search must evaluate each perturbed row once for all inequalities")
    assert worst < worst_ceiling, (
        f"worst Timing recompute {worst * 1000:.0f} ms (ceiling {worst_ceiling * 1000:.0f} ms)")

    combo = tv._per_spec_combo
    index = combo.findData("SW13_1V2")
    assert index >= 0, "the Peripheral spec list has no SW13_1V2 entry to time"
    combo.setCurrentIndex(index)
    app.processEvents()
    assert is_soundwire(combo.currentData()), "the SoundWire Peripheral page is not selected"
    ceiling_s = ceiling(2.4, kind="compute", shared_runner_s=4.5)
    worst_ceiling = ceiling(3.5, kind="compute", shared_runner_s=6.5)
    median, worst = _time_recompute(tv, app)
    record_perf("Timing recompute (SoundWire Peripheral)", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s, (
        f"median Timing recompute with a SoundWire Peripheral {median * 1000:.0f} ms "
        f"(ceiling {ceiling_s * 1000:.0f} ms)")
    assert worst < worst_ceiling, (
        f"worst Timing recompute with a SoundWire Peripheral {worst * 1000:.0f} ms "
        f"(ceiling {worst_ceiling * 1000:.0f} ms)")
    tv.close()


def test_grid_cells_at_with_a_config_csv_does_not_replay_the_csv():
    """The as-of-cursor Bus Grid under a 275-register config CSV continues from the CSV's
    replayed register model. One grid_cells_at costs less than a quarter of the way from the
    grid built on that model from the cursor's own commands to the grid built by replaying the
    CSV's commands before them: a path that replays the CSV lies about three quarters of the
    way, one that continues below the first. Both are measured in this process through the
    same native call, so the platform's ratio of grid building to replay cancels. The median
    stays under an absolute ceiling."""
    from swi3s_studio.session import Session
    csv = (pathlib.Path(__file__).resolve().parent.parent / "visualizer_examples" /
           "directed_tests" / "intentional_errors" / "CDS_split_guard_1.csv")
    s = Session.from_demo(600, phy=3)
    s.apply_config_csv(str(csv))
    assert len(s._csv_replay) > 250, f"the CSV replays only {len(s._csv_replay)} commands"
    last = int(s.last_sample())
    xs = [last * k // 39 for k in range(40)]

    def median(fn):
        times = []
        for _ in range(7):
            t0 = time.perf_counter()
            for x in xs:
                fn(x)
            times.append((time.perf_counter() - t0) / len(xs))
        times.sort()
        return times[len(times) // 2], times[-1]

    own = {x: s._grid_replay_in_effect(x) for x in xs}       # the cursor's own commands
    assert s._csv_base is not None and any(own.values())
    median(s.grid_cells_at)                                  # warm
    based, _ = median(lambda x: swi3score.grid_from_commands(own[x], 32, base=s._csv_base))
    again, _ = median(lambda x: swi3score.grid_from_commands(s._csv_replay + own[x], 32))
    med, worst = median(s.grid_cells_at)
    ceiling_s = ceiling(0.002, kind="compute", shared_runner_s=0.004)
    worst_ceiling = ceiling(0.004, kind="compute", shared_runner_s=0.008)
    record_perf("grid_cells_at under a config CSV", med, ceiling_s, worst, worst_ceiling)
    assert med < based + 0.25 * (again - based), (
        f"grid_cells_at {med * 1e6:.0f} us against {based * 1e6:.0f} us continuing from the "
        f"CSV's register model and {again * 1e6:.0f} us replaying the CSV first: the cursor "
        "path is replaying the CSV prefix again")
    assert med < ceiling_s, f"grid_cells_at median {med * 1e6:.0f} us (ceiling {ceiling_s * 1e6:.0f} us)"
    assert worst < worst_ceiling, (
        f"grid_cells_at worst {worst * 1e6:.0f} us (ceiling {worst_ceiling * 1e6:.0f} us)")


def _hostile_texts(n: int):
    """(kind, text) for texts of `n` characters: each shape of content that reaches deep into
    the parser, and random sequences over the characters JSON's structure and numbers are
    made of, read alone, inside an opened string and inside 150 opened arrays."""
    def pad(text: str) -> str:
        return text + " " * (n - len(text))
    k = n // 2 - 4
    yield "settings", pad("[" + ",".join(['{"name": "Amp", "rows": [[1, 2, 3, 4]], "on": true}']
                                         * (n // 53)) + "]")
    for unit in ("{}", '{"a":0}', '{"a":0,"a":0}'):
        yield f"objects {unit}", pad("[" + ",".join([unit] * ((n - 2) // (len(unit) + 1))) + "]")
    yield "1-digit integers", pad("[" + "0," * k + "0]")
    yield "308-digit integers", pad("[" + ",".join(["1" * 308] * (n // 310)) + "]")
    yield "one integer", pad("[" + "9" * (n - 2) + "]")
    yield "one fraction", pad("[0." + "9" * (n - 4) + "]")
    yield "one exponent", pad("[1e" + "9" * (n - 4) + "]")
    yield "openers", "[" * n
    yield "200 deep, then integers", pad("[" * 200 + "0," * (k - 200) + "0" + "]" * 200)
    yield "brackets", "[]" * (n // 2)
    yield "quotes", '"' * n
    yield "escaped quotes, closed", pad('["' + '\\"' * k + '"]')
    yield "escaped quotes, never closed", pad('["' + '\\"' * k)
    yield "escaped quotes, a backslash last", (" " * (n % 2 == 0) + '["' + '\\"' * ((n - 3) // 2)
                                               + "\\")
    yield "escaped backslashes", pad('["' + "\\\\" * k + '"]')
    yield "brackets inside a string", pad('["' + "[{" * k + '"]')
    yield "digits and letters", pad("[" + "1a" * k)
    alphabet = '"\\[]{}0123456789,: '
    table = bytes(ord(alphabet[i % len(alphabet)]) for i in range(256))
    rng = random.Random(n)
    for seed in range(3):
        for prefix in ("", '["', "[" * 150):
            noise = rng.randbytes(n - len(prefix)).translate(table).decode("ascii")
            yield f"random {seed} after {prefix[:2]!r}", prefix + noise


def test_reading_a_workspace_at_its_size_limit_budget():
    """untrusted.loads over texts of MAX_WORKSPACE_CHARS characters (`_hostile_texts`) stays
    under a ceiling linear in the text, with automatic garbage collection on as Open has it."""
    from swi3s_studio import untrusted
    from swi3s_studio.workspace import MAX_WORKSPACE_CHARS
    n = MAX_WORKSPACE_CHARS
    gc.enable()
    times = {}
    for kind, text in _hostile_texts(n):
        assert len(text) == n, kind
        t0 = time.perf_counter()
        try:
            untrusted.loads(text, source="w", max_chars=n)
        except ValueError:
            pass                          # refused, which is the reader's answer
        times[kind] = time.perf_counter() - t0
    median, worst = statistics.median(times.values()), max(times.values())
    ceiling_s = ceiling(3.0, kind="allocation", shared_runner_s=6.0)
    worst_ceiling = ceiling(6.0, kind="allocation", shared_runner_s=12.0)
    record_perf("workspace read at its size limit", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s and worst < worst_ceiling, (
        f"loads at {n:,} characters: "
        + ", ".join(f"{k} {t:.2f} s" for k, t in times.items())
        + f" (ceilings {ceiling_s:.1f} s, {worst_ceiling:.1f} s)")



def test_a_register_map_that_builds_past_its_limit_stops_within_budget(tmp_path):
    """`RegisterMap.load` of maps that build far more than their text (array rows with
    65,536-digit names, blocks of registers over every address), and of maps holding about
    their limit, stays under a time ceiling and under four times MAX_REGISTER_MAP_BYTES of
    memory, whether it reads the map or refuses it."""
    import tracemalloc

    from test_regmap_shapes import BUILDS_PAST, array_rows, many_blocks

    from swi3s_studio import import_notes
    from swi3s_studio.model.registers import MAX_REGISTER_MAP_BYTES, RegisterMap
    texts = {shape: make(*args) for shape, (make, args) in BUILDS_PAST.items()}
    for rows in (10_000, 19_000):
        for kind in ("bits", "register"):
            texts[f"{rows} {kind} rows, 65536 digits"] = array_rows(rows, kind, 1 << 16)
    texts["80 register rows, about the limit"] = array_rows(80, "register", 0)
    texts["9 bits rows"] = array_rows(9, "bits", 0)
    texts["2000 blocks"] = many_blocks(2000)
    path = str(tmp_path / "map.json")
    gc.enable()
    times, peaks = {}, {}
    for shape, text in texts.items():
        pathlib.Path(path).write_text(text, encoding="utf-8")
        for traced in (False, True):
            if traced:
                tracemalloc.start()
            t0 = time.perf_counter()
            with import_notes.collect():
                try:
                    RegisterMap.load(path)
                except ValueError:
                    pass                  # refused, which is the reader's answer
            if traced:
                peaks[shape] = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
            else:
                times[shape] = time.perf_counter() - t0
    median, worst = statistics.median(times.values()), max(times.values())
    ceiling_s = ceiling(0.5, kind="allocation", shared_runner_s=1.0)
    worst_ceiling = ceiling(1.0, kind="allocation", shared_runner_s=2.0)
    record_perf("register map past its limit", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s and worst < worst_ceiling, (
        ", ".join(f"{k} {t:.2f} s" for k, t in times.items())
        + f" (ceilings {ceiling_s:.1f} s, {worst_ceiling:.1f} s)")
    assert max(peaks.values()) < 4 * MAX_REGISTER_MAP_BYTES, {
        k: f"{v / 2**20:.0f} MiB" for k, v in peaks.items()}


def test_the_registers_rebuild_at_a_register_maps_size_limit_budget(tmp_path):
    """The Registers pane's rebuild, run on every settled cursor move, at 32 active data
    ports, for the bundled map whose DP block lists as many registers as the map's size limit
    admits (every address listed many times): a block shows one register per address, so the
    rebuild stays within a ceiling the map's size does not move."""
    import json

    from PySide6.QtWidgets import QApplication
    from test_regmap_shapes import _held

    from swi3s_studio import import_notes
    from swi3s_studio.model import DeviceRegisterFile, RegisterMap, registers
    from swi3s_studio.model.registers import DP_BASE, DP_STRIDE, MAX_REGISTER_MAP_BYTES
    from swi3s_studio.ui.register_view import RegisterView

    QApplication.instance() or QApplication([])
    with open(data_file("data/registers.json"), encoding="utf-8") as f:
        doc = json.load(f)
    [dp] = [b for b in doc["blocks"] if b["name"] == "DP"]
    path = tmp_path / "map.json"

    def load(n: int) -> RegisterMap:
        dp["registers"] = [{"name": f"R{k:05d}", "offset": f"0x{k % 256:x}"} for k in range(n)]
        path.write_text(json.dumps(doc), encoding="utf-8")
        with import_notes.collect():
            return RegisterMap.load(str(path))
    each = 2 * registers.ENTRY_BYTES + len("R00000")
    n = (MAX_REGISTER_MAP_BYTES - _held(load(0))) // each
    rmap = load(n)
    assert _held(rmap) > MAX_REGISTER_MAP_BYTES - each and len(rmap.blocks["DP"]) == n
    f = DeviceRegisterFile(rmap, 1)
    for port in range(32):
        f.apply_write(DP_BASE + port * DP_STRIDE + 1, bytes([1]))
    view = RegisterView(rmap)
    view.set_files({1: f})
    assert view._tree.topLevelItemCount() > 32, "the pane built no data port"
    times = [_elapsed(view._rebuild) for _ in range(3)]
    median, worst = statistics.median(times), max(times)
    ceiling_s = ceiling(0.4, kind="compute", shared_runner_s=0.8)
    worst_ceiling = ceiling(0.8, kind="compute", shared_runner_s=1.6)
    record_perf("Registers rebuild at a map's size limit", median, ceiling_s, worst,
                worst_ceiling)
    assert median < ceiling_s and worst < worst_ceiling, (
        f"the Registers rebuild of {n:,} DP registers at 32 data ports took median "
        f"{median:.2f} s, worst {worst:.2f} s (ceilings {ceiling_s:.1f} s, "
        f"{worst_ceiling:.1f} s)")
    view.deleteLater()


def test_reading_a_sal_meta_json_at_its_size_limit_budget(tmp_path):
    """saleae_sal.read_info over meta.json texts of `_META_MAX_BYTES` (`_hostile_texts`), each
    in a stored archive beside two digital members, stays under a ceiling linear in the text."""
    import zipfile

    from swi3s_studio.ingest import saleae_sal
    n = saleae_sal._META_MAX_BYTES
    path = str(tmp_path / "meta.sal")
    gc.enable()
    times = {}
    for kind, text in _hostile_texts(n):
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
            z.writestr("meta.json", text)
            for i in range(2):
                z.writestr(f"digital-{i}.bin", b"<SALEAE>" + bytes(40))
        t0 = time.perf_counter()
        try:
            saleae_sal.read_info(path)
        except ValueError:
            pass                          # refused, which is the reader's answer
        times[kind] = time.perf_counter() - t0
    median, worst = statistics.median(times.values()), max(times.values())
    ceiling_s = ceiling(1.0, kind="allocation", shared_runner_s=2.0)
    worst_ceiling = ceiling(3.0, kind="allocation", shared_runner_s=6.0)
    record_perf("sal meta.json at its size limit", median, ceiling_s, worst, worst_ceiling)
    assert median < ceiling_s and worst < worst_ceiling, (
        f"read_info at {n:,} bytes: " + ", ".join(f"{k} {t:.2f} s" for k, t in times.items())
        + f" (ceilings {ceiling_s:.1f} s, {worst_ceiling:.1f} s)")


def _hostile_v3_blobs(n: int):
    """(kind, blob) for version-3 blobs of about `n` bytes whose chain search does the most
    work: zero qwords throughout, a zero qword every nine bytes, a fan of first blocks that
    all join one chain that does not tile, empty blocks, a tiling chain of one-delta blocks,
    four first blocks, each its own group of candidates, that all lead into one chain of
    one-delta blocks breaking at the blob's end (the search's four passes, each walking the
    whole blob), and (`_DENSE_CLOCK`, whose chain tiles) a channel of a clock at fs / 2.17f,
    whose delta runs are zero codes broken by a one."""
    import struct

    import numpy as np

    from swi3s_studio.ingest import saleae_binary
    head = b"<SALEAE>" + struct.pack("<II", 3, 100)
    hdr = struct.Struct("<QQHQ")
    k = (n - len(head)) // hdr.size
    yield "zeros", head + bytes(n - len(head))
    yield "0xFF", head + b"\xff" * (n - len(head))
    yield "zero runs of eight", head + (bytes(8) + b"\x01") * ((n - len(head)) // 9)
    m = k // 2
    b1 = len(head) + hdr.size * (m + 1)
    fan = b"".join(hdr.pack(0, 1, 0, b1 - (len(head) + hdr.size * (j + 2)))
                   for j in range(m))
    chain = b"".join(hdr.pack(a, a + 1, 0, 0) for a in range(1, k - m))
    yield "fan into one broken chain", head + hdr.pack(0, 1, 0, len(fan)) + fan + chain + b"\x01"
    yield "empty blocks", head + hdr.pack(0, 0, 0, 0) * k
    yield "one-delta blocks", head + b"".join(hdr.pack(a, a + 1, 0, 1) + b"\x00"
                                              for a in range(k * hdr.size // (hdr.size + 1)))
    b1 = len(head) + 4 * (hdr.size + 1)
    decoys = b"".join(hdr.pack(0, 1, 0x0101, b1 - (len(head) + j * (hdr.size + 1) + hdr.size))
                      + b"\xff" for j in range(4))
    yield "four decoys into one long broken chain", head + decoys + b"".join(
        hdr.pack(a, a + 1, 0, 1) + b"\x00" for a in range(1, (n - b1) // (hdr.size + 1))) + b"\x01"
    edges = (np.arange(1, n - 64, dtype=np.int64) * 1085 + 999) // 1000
    yield _DENSE_CLOCK, saleae_binary.build_logic2_channel_v3(
        False, edges, sample_rate_hz=25e6, unix_ms=1, frac_ms=0.0, capture_end=int(edges[-1]) + 5)


_DENSE_CLOCK = "a clock just above twice its rate"


def _chain_search_times(source_of):
    """Seconds walk_headers takes over each 16 MiB `_hostile_v3_blobs` blob, read through
    the context manager `source_of(blob)`."""
    from swi3s_studio.ingest import saleae_binary, saleae_v3
    times = {}
    for kind, blob in _hostile_v3_blobs(16 << 20):
        with source_of(blob) as src:
            t0 = time.perf_counter()
            try:
                saleae_v3.walk_headers(src)
            except saleae_binary.MalformedSaleaeV3:
                assert kind != _DENSE_CLOCK, "the chain of a dense clock was refused"
            times[kind] = time.perf_counter() - t0
    return times


def _assert_chain_search(times, what, worst_ceiling):
    worst = max(times.values())
    record_perf(what, statistics.median(times.values()), worst_ceiling, worst, worst_ceiling)
    assert worst < worst_ceiling, (", ".join(f"{k} {t:.2f} s" for k, t in times.items())
                                   + f" (ceiling {worst_ceiling:.1f} s)")


def test_the_v3_chain_search_over_hostile_blobs_budget():
    """saleae_v3.walk_headers over 16 MiB blobs in memory shaped to make the chain search do
    the most work (`_hostile_v3_blobs`) stays under a ceiling linear in the blob."""
    import contextlib

    from swi3s_studio.ingest import saleae_v3
    _assert_chain_search(_chain_search_times(
        lambda blob: contextlib.nullcontext(saleae_v3.BytesSource(blob))),
        "v3 chain search over hostile blobs", ceiling(8.0, kind="compute", shared_runner_s=16.0))


def test_the_v3_chain_search_over_hostile_zip_members_budget():
    """The same blobs as deflated zip members, read through their inflating stream, which
    cannot seek back without inflating again from the start: the same linear ceiling."""
    import contextlib
    import io
    import zipfile

    from swi3s_studio.ingest import saleae_v3

    @contextlib.contextmanager
    def member(blob):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("digital-0.bin", blob)
        with zipfile.ZipFile(buf) as z, z.open("digital-0.bin") as fh:
            yield saleae_v3.StreamSource(fh, len(blob))
    _assert_chain_search(_chain_search_times(member), "v3 chain search over hostile zip members",
                         ceiling(8.0, kind="compute", shared_runner_s=16.0))


def test_the_path_forms_of_a_line_at_the_name_reviews_limit_budget():
    """leak_scan.forms, through which name_review reads a whole file, over one line at the name
    review's size limit nested as deep as it goes (`a/` n times, then `../` n times) stays
    under a ceiling linear in the line, and resolves it whole."""
    from conftest import load_tool
    name_review = load_tool("name_review")
    n = name_review._MAX_BYTES // 5
    line = "a/" * n + "../" * n
    t0 = time.perf_counter()
    words = list(name_review.words_in(line))
    took = time.perf_counter() - t0
    limit = ceiling(4.0, kind="compute", shared_runner_s=8.0)
    record_perf("path forms of a nested line at the name review's limit", took, limit, took, limit)
    assert took < limit and words == [] and name_review.leak_scan.path_form(line) == ""


def test_the_whitespace_judgement_of_a_long_path_budget():
    """Check 3b's whitespace judgement (publish_tree._content) over one path where upstream
    respaced every third gap and the tree writes a word of its own every seventh, many
    conflicts: git's histogram alignment of the words is quadratic in them where they differ
    densely, the stated bound. At 64k words it stays under a ceiling, and doubling the words
    from 32k at most quintuples the time."""
    from conftest import load_tool
    publish_tree = load_tool("publish_tree")

    def judged(n: int) -> float:
        w = [f"w{i}" for i in range(n)]
        sides = (" ".join(w) + "\n",
                 "".join(("  " if i % 3 == 0 and i else " " if i else "") + x
                         for i, x in enumerate(w)) + "\n",
                 "".join(("\t" if i % 3 == 0 and i else " " if i else "") + x
                         + (" T" if i % 7 == 3 else "") for i, x in enumerate(w)) + "\n")
        t0 = time.perf_counter()
        kind, _places = publish_tree._content(*((s.encode(), "100644") for s in sides))
        took = time.perf_counter() - t0
        assert kind == "EDIT"
        return took

    half, whole = judged(32000), judged(64000)
    limit = ceiling(8.0, kind="compute", shared_runner_s=16.0)
    record_perf("whitespace judgement of a 64k-word path", whole, limit, whole, limit)
    assert whole < limit and whole < 5 * half, (half, whole)


# Check 2's hostile families: a run of one piece, in prose and in each link target its rules
# read, on one line and split over lines.
_CHECK_2_RUNS = {"blanks": " ", "brackets": "[", "line breaks": "\n",
                 "blank-and-break pairs": " \n", "link openers": "](", "angle brackets": "<",
                 "backticks": "`", "underscores between words": "_", "image openers": "![",
                 "escaped brackets": "[\\"}
_CHECK_2_PLACES = ("{r}", "[a]({r}x)", "[a](<{r}x>)", "[a](x {r}", "[{r}]: x", "[a]: x{r}z",
                   "> {r}[a]: x", 'href="{r}x"', "href=x{r}y", "`a <{r}x>`_", ":doc:`x{r}",
                   "[a](x\n{r}y)", 'href="x\n{r}y"', "[a]: x\n{r}y", "`a <x\n{r}y>`_")
# The largest run of a family, 64k characters unless named here: the slowest families to read
# stop at 32k, so their times stay as far under the ceiling as the others'.
_CHECK_2_LARGEST = {"escaped brackets": 32000, "link openers": 32000}


@pytest.mark.parametrize("family", sorted(_CHECK_2_RUNS))
def test_check_2_is_linear_in_each_hostile_family_budget(family):
    """Check 2 (publish_tree.references_internal) over a file holding a run of one hostile
    piece in every place of _CHECK_2_PLACES, at 8k, 16k, 32k and 64k characters a run, up to
    the family's largest (_CHECK_2_LARGEST): each doubling at most triples the time (best of
    three, from a floor of 5 ms), and every size stays under a ceiling."""
    from conftest import load_tool
    publish_tree = load_tool("publish_tree")
    tier = publish_tree.internal_tier([publish_tree._INTERNAL + "x.md", *publish_tree._INTERNAL_FILES])
    run = _CHECK_2_RUNS[family]
    limit = ceiling(2.0, kind="compute", shared_runner_s=6.0)
    before = None
    sizes = [n for n in (8000, 16000, 32000, 64000) if n <= _CHECK_2_LARGEST.get(family, 64000)]
    for n in sizes:
        text = "\n".join(p.format(r=run * (n // len(run))) for p in _CHECK_2_PLACES)
        took = min(_elapsed(lambda: publish_tree.references_internal("docs/GUIDE.md", text, tier))
                   for _ in range(3))
        assert took < limit, (family, n, took, limit)
        if before is not None:
            assert took <= 3 * max(before, 0.005), (family, n, before, took)
        before = took
    record_perf(f"check 2 over {sizes[-1] // 1000}k-character runs of {family}", took, limit, took,
                limit)


# The times `timebase.infer_rate` is measured at: 2**21 per shape, and a quarter of that.
# Past the prefix (`timebase.PREFIX_TIMES`) each time costs the same, so the slope measured
# here prices a larger set: a digital CSV has no row limit but the import memory budget.
_RATE_ENGINE_TIMES = 1 << 21
# The times at which `infer_rate` costs only its fixed part (the prefix's seeds and fits).
_RATE_ENGINE_FIXED = 1 << 14


def _rate_engine_shape(n: int, shape: str):
    """Two lines of float times at 48 MHz, n on the first: random gaps of 2 to 39 samples
    ("random"), all-distinct gaps ("distinct"), one time in 200 moved 0.37 of a sample
    ("strays"), the last 1 % half a sample late (a late revision, "late"), or uniform times
    on no grid ("nogrid")."""
    import numpy as np
    rng = np.random.default_rng(7)
    if shape == "nogrid":
        span = n * 20 / 48e6
        return {"clock": np.sort(rng.uniform(0, span, n)),
                "data": np.sort(rng.uniform(0, span, n // 4))}
    if shape == "distinct":
        gaps = rng.permutation(np.arange(1, n + 1)) % 997 + 1
    else:
        gaps = rng.integers(2, 40, n)
    clock = np.cumsum(gaps)
    data = np.sort(rng.choice(clock, n // 4, replace=False))
    c, d = -0.012345678 + clock / 48e6, -0.012345678 + data / 48e6
    if shape == "strays":
        c[rng.choice(n, n // 200, replace=False)] += 0.37 / 48e6
    if shape == "late":
        c[-(n // 100):] += 0.5 / 48e6
    return {"clock": c, "data": d}


def test_the_rate_engine_ends_on_rows_whose_grids_no_seed_extends():
    """`timebase.infer_rate` over the rows of a cold-start 500 MHz demo capture written with
    `%.15g` (about 197,000 rows, cells of up to 7 significant digits before 10 ms, so each
    interval is half a sample, and an exact 0 first): the ladder's fits are bounded
    (`timebase._FITS`, `timebase._BACKTRACK`), so the read ends within its ceiling."""
    from fractions import Fraction

    import numpy as np

    from swi3s_studio.ingest import timebase
    from swi3s_studio.session import Session
    cap = Session.from_demo(300, cold_start=True).capture
    pos = np.unique(np.concatenate([[0], cap.clock_edges, cap.data_edges]))
    cells = [f"{p / cap.sample_rate_hz:.15g}" for p in pos.tolist()]
    tc = timebase.TimeCells()
    tc.add(cells)
    v = np.array([float(c) for c in cells])
    dt = _elapsed(lambda: timebase.infer_rate({"rows": v}, precision={"rows": tc.precision(0.0)},
                                              unit=Fraction(1), source="perf"))
    limit = ceiling(20.0, kind="compute")
    record_perf("rate engine, rows no seed extends", dt, limit, dt, limit)
    assert dt < limit, f"infer_rate took {dt:.2f}s (ceiling {limit:.1f}s)"


# Printed shapes: the float shape's times written as text, read at the column's print.
_RATE_ENGINE_PRINTS = {"coarse %g": ("random", "{:g}"), "%.12f strays": ("strays", "{:.12f}")}


@pytest.mark.parametrize("shape", ["random", "distinct", "strays", "late", "nogrid",
                                   *_RATE_ENGINE_PRINTS])
def test_the_rate_engine_stays_linear_at_its_size_limit(shape):
    """`timebase.infer_rate` over float times read exactly (each a `Fraction` clip when it
    may cut the polygon), and over times printed coarsely (`%g`) or to fixed decimals with
    strays, at `_RATE_ENGINE_TIMES` per shape: within a ceiling, and linear in N: past the
    fixed cost (the time at `_RATE_ENGINE_FIXED`), four times the times take under five times
    as long."""
    from fractions import Fraction

    import numpy as np

    from swi3s_studio.ingest import timebase

    def run(n):
        base, fmt = _RATE_ENGINE_PRINTS.get(shape, (shape, None))
        vals = _rate_engine_shape(n, base)
        first = min(float(v.min()) for v in vals.values())
        prec = {k: timebase.Precision("float", origin=first) for k in vals}
        if fmt is not None:
            cells = timebase.TimeCells()
            for k, v in vals.items():
                text = [fmt.format(t) for t in v.tolist()]
                cells.add(text)
                vals[k] = np.array([float(c) for c in text])
            prec = {k: cells.precision(first) for k in vals}
        return _elapsed(lambda: timebase.infer_rate(vals, precision=prec, unit=Fraction(1),
                                                     source="perf"))

    fixed = run(_RATE_ENGINE_FIXED)
    small, big = run(_RATE_ENGINE_TIMES // 4), run(_RATE_ENGINE_TIMES)
    limit = ceiling(12.0 if shape not in _RATE_ENGINE_PRINTS else 30.0, kind="compute")
    record_perf(f"rate engine {shape}", big, limit, big, limit)
    assert big < limit, (f"infer_rate over {_RATE_ENGINE_TIMES:,} {shape} times took "
                         f"{big:.2f}s (ceiling {limit:.1f}s)")
    assert big - fixed < 5 * max(small - fixed, 0.1), (
        f"infer_rate is not linear in N on {shape} times: {fixed:.2f}s at "
        f"{_RATE_ENGINE_FIXED:,} (the fixed cost), {small:.2f}s at a quarter, {big:.2f}s at "
        f"the limit")


@pytest.mark.parametrize("every", [0, 500, 8, 2])
def test_envelope_time_independent_of_gaps(every):
    """The whole-view and a 1 % window's envelope of a 500 000-sample channel take the same
    time however many transport gaps it holds (none to a gap after every other sample): the
    envelope reads only the gaps in its window and the pyramid, never per gap in Python."""
    import time

    from test_audio_envelope import _N, _store
    st = _store(every)
    st.envelope(0, 1, 0, 0, _N, 2048)                  # the pyramid is built on first use

    def views():
        st.envelope(0, 1, 0, 0, _N, 2048)
        st.envelope(0, 1, 0, _N // 3, _N // 3 + _N // 100, 2048)
    took = []
    for _ in range(5):
        t = time.perf_counter()
        views()
        took.append(time.perf_counter() - t)
    median = sorted(took)[2]
    limit = ceiling(0.05, kind="compute")
    assert median < limit, (every, median, limit)
    record_perf(f"envelope over a gap after every {every or 'no'} sample", median, limit,
                max(took), limit)


def test_even_runs_vectorised():
    """Evenly Spaced respacing of 500 000 positions in 62 499 runs is one vectorised pass."""
    import numpy as np

    from swi3s_studio.store.audio_store import _even_runs
    pos, gaps = np.arange(500_000) * 10, np.arange(7, 499_999, 8)
    took = min(_elapsed(lambda: [b for _o, b in _even_runs(pos, gaps)]) for _ in range(3))
    limit = ceiling(0.3, kind="compute")
    assert took < limit, (took, limit)
    record_perf("Evenly Spaced over 62 499 runs", took, limit, took, limit)


@pytest.mark.parametrize("shape", ["a stop every 2", "ratios alternating 1/2.5",
                                   "stops in 2 of every 3"])
def test_a_transport_reading_with_many_stretch_starts_takes_a_plain_readings_time(shape):
    """`read_transport` of a 1M-interval channel that is not flow-controlled, every other start
    ratio able to open a stretch (a clock stop of five rows, or a ratio 2.5 times the one
    before), takes at most three times the reading of the same channel without them, plus
    0.1 s; with clock stops of five rows in two of every three intervals (one crowded stretch,
    every start read with its wide period) at most four times, plus 0.1 s: rule 4's stretches
    are read per block, not per start."""
    import numpy as np

    from swi3s_studio.store.transport import read_transport
    n = 1_000_000
    row = np.arange(n + 1, dtype=np.int64)
    r = np.ones(n)
    if shape == "stops in 2 of every 3":
        r[np.arange(n) % 3 != 2] = 6.0
    else:
        r[::2] = 6.0 if shape == "a stop every 2" else 2.5
    pos = np.concatenate(([0], np.cumsum(r * 1000))).astype(np.int64)
    plain = row * 1000
    base = min(_elapsed(lambda: read_transport(plain, row, flow=False)) for _ in range(3))
    took = min(_elapsed(lambda: read_transport(pos, row, flow=False)) for _ in range(3))
    limit = (4 if shape == "stops in 2 of every 3" else 3) * base + ceiling(0.1, kind="compute")
    if shape == "stops in 2 of every 3":
        assert len(read_transport(pos, row, flow=False).crowded) == 1
    record_perf(f"transport reading, 1M intervals, {shape}", took, limit, took, limit)
    assert took < limit, (f"the reading took {took:.2f}s against {base:.2f}s without the "
                          f"stretch starts (ceiling {limit:.2f}s)")


# The Timing diagrams' layout ceilings: (id, drawn whole, input case or specification, leg or
# (leg, term), width, side by side, Diagram Settings values, seconds on the reference machine,
# seconds on a shared CI runner). A fresh layout is timed: the row-floor search and the paint,
# the layout caches cleared.
_DIAGRAM_CEILINGS = (
    ("whole default PP_setup_ho 380", True, "default", "PP_setup_ho", 380, False, {}, 1.0, 2.0),
    ("whole SoundWire Peripheral PP_hold 462", True, "SoundWire Peripheral", "PP_hold", 462,
     False, {}, 2.5, 1.6),
    ("whole SoundWire Peripheral t_PD,mis 10000 % PP_hold_ho 1580", True, "sw mis",
     "PP_hold_ho", 1580, True, {}, 1.5, 1.3),
    ("whole t_PD,mis 10000 % PP_contention 2400", True, "mis", "PP_contention", 2400, True,
     {}, 1.0, 0.85),
    ("whole span 2.5 PM_hold 462", True, "default", "PM_hold", 462, False,
     {"font.span.size": 2.5}, 4.0, 8.0),
    ("term span 2.5 MP_setup_ho Per_t_IS 900", False, "SWI3S_PHY2", ("MP_setup_ho", "Per_t_IS"),
     900, False, {"font.span.size": 2.5}, 1.0, 2.4),
    ("term keeper_Per t_RF Per DATA 380", False, "SWI3S_PHY2", ("keeper_Per", "t_RF Per DATA"),
     380, False, {}, 0.3, 0.75),
)


def _diagram_sections(case, leg):
    import test_inequality_diagram as tid

    from swi3s_studio.timing import CalcInputs
    mis = CalcInputs(vPCB_err_frac=100.0)
    sw_mis = CalcInputs(Per_spec="SW13_1V2", vPCB_err_frac=100.0)
    cases = {c[0]: c[1:] for c in (*tid._CASES, *tid._LABEL_CASES)}
    cases.update({"mis": (mis, mis), "sw mis": (sw_mis, sw_mis)})
    return tid._sections(*cases[case], leg)


@pytest.mark.parametrize("row", [pytest.param(r, id=r[0]) for r in _DIAGRAM_CEILINGS])
def test_a_timing_diagram_lays_out_within_its_ceiling(row):
    """A fresh layout of each `_DIAGRAM_CEILINGS` point, the row-floor search and the paint,
    the best of three, within its ceiling (`compute`)."""
    import diagram_extents as ext
    import test_inequality_diagram as tid

    from swi3s_studio.ui import diagram_style as ds
    name, whole, case, leg, width, side, values, limit, shared_limit = row
    ds.set_preview({"colors": {}, "values": values})
    try:
        d = tid._diagram(900)
        if whole:
            d.show_inequality(f"1) {leg}", _diagram_sections(case, leg))
        else:
            d.show_term(leg[0], leg[1], ext.sections(case, leg[0]))
        d.set_side_by_side(side)
        d.resize(width, 600)
        best = float("inf")
        for _ in range(3):
            d._floor = None
            d._forget_layout()
            best = min(best, _elapsed(lambda: (d.resize(width, d.minimumHeight()), d.grab())))
            d.resize(width, 600)
        ceiling_s = ceiling(limit, kind="compute", shared_runner_s=shared_limit)
        record_perf(f"Timing diagram {name}", best, ceiling_s, best, ceiling_s)
        assert best < ceiling_s, f"{name}: {best * 1000:.0f} ms (ceiling {ceiling_s * 1000:.0f} ms)"
        d.close()
    finally:
        ds.set_preview(None)
