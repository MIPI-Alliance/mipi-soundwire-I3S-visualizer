"""Rules of the config writers: a value the Visualizer model holds reloads from its saved text
(`CSVHandler.write_cell`), and a saved packed CDS guard sets the polarity only when the saved
config holds none (`bus_config._put_packed_guard`).
"""
import pytest

from swi3s_studio.model.bus_config import CDS_NUM_SOURCES, BusConfig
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


def test_a_negative_cell_the_visualizer_holds_reloads_from_its_saved_text(tmp_path):
    cfg = BusConfig()
    cfg.dataports[1].enabled, cfg.dataports[1].horizontal_count = True, 3
    text = "\n".join(",".join("-5" if r.startswith("EnableCh_REG,") and j == 2 else c
                              for j, c in enumerate(r.split(",")))
                     for r in cfg.to_csv().splitlines()) + "\n"
    iface, viz = _swviz(text, tmp_path)
    held = iface.data_ports[1].config.EnableCh_REG
    again, _viz = _swviz(CSVHandler.save_csv_text(iface, viz), tmp_path, "b.csv")
    assert again.data_ports[1].config.EnableCh_REG == held


@pytest.mark.parametrize("saved_polarity", [None, [0] * CDS_NUM_SOURCES])
def test_a_packed_guard_sets_the_polarity_only_without_a_saved_one(saved_polarity):
    d = {"cds_guard": [2] * CDS_NUM_SOURCES}
    if saved_polarity is not None:
        d["cds_guard_polarity"] = saved_polarity
    cfg = BusConfig.from_dict(d)
    assert cfg.cds_guard_enable == [True] * CDS_NUM_SOURCES
    assert cfg.cds_guard_polarity == ([1] * CDS_NUM_SOURCES if saved_polarity is None
                                      else saved_polarity)
