"""Each config-CSV writer is its reader's inverse, per target: an Analyzer-bound text reads
back as the config it came from, with no notes; a Visualizer-bound text loads in the
Visualizer's reader, its values those of the config but where the Visualizer refuses one,
each replacement named; every cell swviz writes reads back as written.
"""
import math
import random

import csv_cells as cc
import pytest
import swi3score
from config_files import current_file

from swi3s_studio import import_notes
from swi3s_studio.model.bus_config import BusConfig, Target
from swi3s_studio.swviz.io.csv_handler import CSVHandler, FieldType
from swi3s_studio.swviz.models.interface import Interface
from swi3s_studio.swviz.viz import VizConfig

_RNG = random.Random(80)
ROW_RATES = sorted({0.0, 1.0, 48000.0, 3072.0, 12288.375, 47999.99, 1.0000001, 2822.4,
                    1411.2001}
                   | {round(_RNG.uniform(1.0, 48000.0), _RNG.randint(0, 9)) for _ in range(77)})


_ZERO_RATE = "RowRate is 0; the decode uses the row rate it measures."


def _state(field: cc.Field, value) -> BusConfig:
    """A config with `field` at `value`. An unset data-port number and the column's number
    select one data port and are one state; the state holds the column's."""
    cfg = BusConfig()
    for i, dp in enumerate(cfg.dataports):
        dp.dp_number = i
    cfg.dataports[cc.PORT].enabled = True
    cfg.dataports[cc.PORT].enable_ch = 0b11
    target = cfg.dataports[cc.PORT] if field.port else cfg
    if field.cds:
        getattr(cfg, field.attr)[cc.SOURCE] = value
    else:
        setattr(target, field.attr, value)
    return cfg


def _edges(field: cc.Field):
    if field.policy == "flag":
        return [False, True]
    if field.attr == "row_rate_khz":
        return ROW_RATES
    return sorted({field.lo, field.hi, (field.lo + field.hi) // 2})


STATES = [pytest.param(f, v, id=f"{f.row}-{v!r}") for f in cc.FIELDS
          if f.attr not in (None, "enabled") for v in _edges(f)]


@pytest.mark.parametrize("field, value", STATES)
def test_analyzer_roundtrip_exact(field, value):
    cfg = _state(field, value)
    with import_notes.collect() as notes:
        back = BusConfig.from_csv_text(cfg.to_csv(Target.ANALYZER), "t.csv")
    assert back == cfg
    # A value the reader keeps and names (a Reserved encoding, a RowRate of 0, the decode
    # measuring the rate) is the only note.
    assert not [n.message for n in notes
                if " is Reserved " not in n.message and n.message != _ZERO_RATE]


VIZ_RATES = [0.0, -1.0, 0.5, math.nan, math.inf, 48000.5, 1e300, 3072.0, 12288.375, 1.0]


@pytest.mark.parametrize("rate", VIZ_RATES, ids=repr)
def test_visualizer_text_loads(tmp_path, rate):
    cfg = BusConfig(row_rate_khz=rate)
    path = tmp_path / "viz.csv"
    cfg.to_csv_file(str(path), Target.VISUALIZER)
    iface, viz = Interface(), VizConfig()
    result = CSVHandler.load_csv(str(path), iface, viz)
    assert result.success, result.error_message
    accepted = 1.0 <= rate <= 48000.0
    nearest = 1.0 if not rate >= 1.0 else min(rate, 48000.0)
    assert iface.row_rate == (3072.0 if rate == 0.0 else nearest)   # 0 is no rate
    notes = cfg.visualizer_replacements()
    assert ("row_rate_khz" in notes) == (not accepted)


CELLS = ([(FieldType.BINARY_INT, v) for v in (-65536, -5, -1, 0, 1, 3, 0xFFFF, 1 << 40)]
         + [(FieldType.INT, v) for v in (-4096, -1, 0, 7, 4095)]
         + [(FieldType.BOOL, v) for v in (False, True)]
         + [(FieldType.FLOAT, v) for v in (0.0, 1.0, 3072.0, 12288.375, 47999.99)]
         + [(FieldType.STRING, v) for v in ("", "DP1", "a,b", 'q"t')])


@pytest.mark.parametrize("field_type, value", CELLS, ids=lambda v: repr(v))
def test_swviz_every_cell_reparses(field_type, value):
    cell = CSVHandler.write_cell(value, field_type)
    assert CSVHandler.parse_value(cell, field_type) == value


def _v2_text(cell: str) -> str:
    """A v2.0 config (no DataPortNumber row) whose port 1 holds `cell` in EnableCh_REG."""
    text = BusConfig().to_csv()
    lines = [line for line in text.splitlines() if not line.startswith("DataPortNumber,")]
    out = []
    for line in lines:
        cells = line.split(",")
        if cells[0] == "EnableCh_REG":
            cells[2] = cell
        if cells[0] in ("Enabled", "HorizontalCount_REG"):
            cells[2] = "True" if cells[0] == "Enabled" else "3"
        out.append(",".join(cells))
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("cell", ["-1", "-2", "3", "0b11"])
def test_upgrade_snapshot_decodes_as_read(tmp_path, cell):
    path = tmp_path / "v2.csv"
    path.write_text(_v2_text(cell), encoding="utf-8")
    with import_notes.collect():
        upgraded = current_file(str(path))
    want = swi3score.read_config(path.read_text(encoding="utf-8")).fields["dataports"][1]
    with open(upgraded, encoding="utf-8") as f:
        got = swi3score.read_config(f.read()).fields["dataports"][1]
    assert got["enable_ch"] == want["enable_ch"]
