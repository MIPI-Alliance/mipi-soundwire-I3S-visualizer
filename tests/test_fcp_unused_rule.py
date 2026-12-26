"""One "flow control port unused" rule (`csv_handler.fcp_unused`) decides which ports' FCP
registers BusConfig's v2.0 upgrade (`clear_unused_fcp`) and the Visualizer's save write as 0.
"""
import pytest

from swi3s_studio.model.bus_config import BusConfig
from swi3s_studio.swviz.io import csv_handler
from swi3s_studio.swviz.io.csv_handler import CSVHandler
from swi3s_studio.swviz.models.interface import Interface
from swi3s_studio.swviz.viz import VizConfig


def _swviz(text, tmp_path, name="a.csv"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    iface, viz = Interface(), VizConfig()
    res = CSVHandler.load_csv(str(path), iface, viz)
    assert res.success, res.error_message
    return iface, viz


def _config():
    cfg = BusConfig()
    for mode, dp in enumerate(cfg.dataports[:4]):
        dp.flow_mode, dp.fcp_offset, dp.fcp_horizontal_start, dp.fcp_guard_enable = mode, 3, 5, True
    return cfg


def _fcp_rows(text):
    return {r.split(",")[0]: r.split(",")[1:5] for r in text.splitlines() if r.startswith("FCP_")}


@pytest.mark.parametrize("unused", [None, lambda mode: False, lambda mode: True])
def test_one_rule_decides_which_fcp_registers_both_writers_clear(tmp_path, monkeypatch, unused):
    if unused is not None:
        monkeypatch.setattr(csv_handler, "fcp_unused", unused)
    rule = unused or csv_handler.fcp_unused
    cfg = _config()
    swviz = _fcp_rows(CSVHandler.save_csv_text(*_swviz(cfg.to_csv(), tmp_path)))
    cfg.clear_unused_fcp()
    ours = _fcp_rows(cfg.to_csv())
    for mode in range(4):
        cleared = {row: cells[mode] for row, cells in ours.items()}
        assert all(v in ("0", "False") for v in cleared.values()) == rule(mode)
        assert {row: cells[mode] in ("0", "False") for row, cells in swviz.items()} == {
            row: v in ("0", "False") for row, v in cleared.items()}
