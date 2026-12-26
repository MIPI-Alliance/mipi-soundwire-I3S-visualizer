"""SWI3S Visualizer placement regression.

Asserts that **Studio's per-data-port placement (the C++ core) matches the
visualizer's** for every example config that has a per-port golden: 90 of the 96.
The six without one are CDS_split_tail_1 and _2, CDS_split_guard_1, _2 and _3, and
partial_channel_group_sample_grouping; they are intentional-error configs, covered by the
bus-model golden of the swviz engine only.

Fixtures:
- `visualizer_examples/<category>/<name>.csv` (repo root) — the visualizer's
  example configs (directed tests, spec figures, use cases), the source of inputs.
- `tests/visualizer/golden/<category>/<name>.txt` — the per-data-port placement for
  that config: one `dp row col SLOT` line per owned slot, with a `# rows N` header.
  The placements are dumped from the vendored swviz engine, so this test is a
  change-detector for the C++ core against that engine, NOT an independent oracle —
  the spec + reviewed CSVs are the authority when a golden changes.

Comparison: for each config we solo-place every enabled data port through the C++
cascade (`swi3score.grid_from_csv` with only that DP enabled — the same trick the
clash detector uses) and compare the `(dp, row, col, slot)` set to the golden.
Column 0 (the CDS column, which Studio reserves) is excluded: the visualizer's
*raw* model can place a misconfigured DP there, but Studio gives the CDS column to
the control stream (the visualizer's engine flags it as a clash too).

`test_a_source_port_places_its_tail_width_of_tail_cells_per_row` checks the swviz engine
(`viz_engine.render_payload`) only; it reads neither the C++ core nor a golden.

Run: PYTHONPATH=. python3 -m pytest tests/test_visualizer_placement.py
"""
import glob
import os
import tempfile
from collections import defaultdict

import pytest
import swi3score
from config_text import text_of

from swi3s_studio.model.bus_config import BusConfig, demo_config
from swi3s_studio.model.grid_slots import GridSlot

_HERE = os.path.dirname(os.path.abspath(__file__))
_VIZ = os.path.join(_HERE, "visualizer")
# Example configs are the repo-root visualizer_examples/ folder; the golden
# placements stay vendored under tests/visualizer/golden.
_EXAMPLES = os.path.join(os.path.dirname(_HERE), "visualizer_examples")

# Studio SLOT_NAMES -> the visualizer's slot strings.
_S2V = {"Data": "DATA", "TxPresent": "TX_PRESENT", "Guard0": "GUARD_0",
        "Guard1": "GUARD_1", "Tail": "TAIL", "Drq": "DRQ"}
_SLOT = list(swi3score.SLOT_NAMES)
_CDS_COL = 0


def _read_golden(path):
    rows = 0
    slots = set()
    with open(path) as f:
        for line in f:
            if line.startswith("# rows"):
                rows = int(line.split()[2])
                continue
            p = line.split()
            if len(p) == 4 and int(p[2]) != _CDS_COL:
                slots.add((int(p[0]), int(p[1]), int(p[2]), p[3]))
    return rows, slots


def _studio_placement(cfg: BusConfig, rows: int):
    """Per-DP placement: solo-place each enabled data port through the C++
    cascade and collect its (dp, row, col, slot) slots (excluding the CDS column)."""
    out = set()
    with tempfile.TemporaryDirectory() as td:
        for i, dp in enumerate(cfg.dataports):
            if not dp.enabled:
                continue
            solo = BusConfig.from_dict(cfg.to_dict())
            for j, other in enumerate(solo.dataports):
                if j != i:
                    other.enabled = False
            path = solo.to_csv_file(os.path.join(td, f"solo{i}.csv"))
            for c in swi3score.grid_from_config(text_of(path), rows):
                if c["is_cds"] or c["dp"] < 0 or c["col"] == _CDS_COL:
                    continue
                name = _SLOT[c["slot"]]
                if name in _S2V:
                    out.add((i, c["row"], c["col"], _S2V[name]))
    return out


def _cases():
    for gold in sorted(glob.glob(os.path.join(_VIZ, "golden", "**", "*.txt"), recursive=True)):
        base = os.path.relpath(gold, os.path.join(_VIZ, "golden"))[:-4]
        csv = os.path.join(_EXAMPLES, base + ".csv")
        if os.path.exists(csv):
            yield base, csv, gold


def test_visualizer_examples_present():
    cases = list(_cases())
    # 59 directed + 30 spec-figure + 1 use-case configs have a per-port golden; the six
    # intentional-error configs named in the module docstring have none.
    assert len(cases) == 90, f"expected 90 vendored configs, found {len(cases)}"


def test_placement_matches_visualizer():
    fails = []
    n = 0
    for base, csv, gold in _cases():
        rows, want = _read_golden(gold)
        cfg = BusConfig.from_csv(csv)
        got = _studio_placement(cfg, rows)
        if got != want:
            fails.append(f"{base}: missing={len(want - got)} extra={len(got - want)}")
        n += 1
    assert n == 90, n
    assert not fails, "placement mismatches:\n  " + "\n  ".join(fails)


@pytest.mark.parametrize("guard", [False, True])
@pytest.mark.parametrize("tail", [1, 2, 3])
def test_a_source_port_places_its_tail_width_of_tail_cells_per_row(tmp_path, guard, tail):
    """Under the swviz engine, each data row of a solo Source port ends with `tail` Tail
    cells (TailWidth_REG 1..3) and one Guard cell when the guard is enabled."""
    from swi3s_studio.model import viz_engine
    cfg = demo_config()
    dp = next(d for d in cfg.dataports if d.enabled)
    dp.guard_enable, dp.tail_width = guard, tail
    path = cfg.to_csv_file(str(tmp_path / "tail.csv"))
    per_row = defaultdict(lambda: defaultdict(int))
    for c in viz_engine.render_payload(path, 64)[0]:
        if c["dp"] == 0 and not c.get("is_cds"):
            per_row[c["row"]][c["slot"]] += 1
    rows = [r for r in per_row.values() if r[int(GridSlot.DATA)]]
    assert rows
    guards = int(GridSlot.GUARD_0), int(GridSlot.GUARD_1)
    for r in rows:
        assert r[int(GridSlot.TAIL)] == tail, dict(r)
        assert sum(r[g] for g in guards) == (1 if guard else 0), dict(r)
