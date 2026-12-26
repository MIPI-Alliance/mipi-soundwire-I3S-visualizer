"""A Visualizer-bound config CSV never holds a value the Visualizer refuses: it writes the
nearest value the Visualizer accepts, or the Visualizer's default for a row rate of 0 (no
rate), and says so (`BusConfig.visualizer_replacements`).

The oracle is the Visualizer's own loader (`CSVHandler.load_csv`), run over each interface
and data-port field's values: a value is refused when the file holding it does not load.
"""
import math

import pytest

from swi3s_studio.model.bus_config import DP_FIELDS, IFACE_FIELDS, BusConfig, Target
from swi3s_studio.swviz.io.csv_handler import CSVHandler
from swi3s_studio.swviz.models.interface import Interface
from swi3s_studio.swviz.viz import VizConfig

_INTS = sorted(set(range(-2, 70)) | {127, 128, 255, 256, 1023, 1024, 4095, 4096, 4097, 2 ** 31})
_FLOATS = [0.0, 0.5, 1.0, 2.5, 3072.0, 48000.0, 48000.5, 1e9, -1.0, math.inf]


def _loads(text, tmp_path) -> bool:
    path = tmp_path / "v.csv"
    path.write_text(text, encoding="utf-8")
    return CSVHandler.load_csv(str(path), Interface(), VizConfig()).success


def _port(attr, value):
    cfg = BusConfig()
    cfg.dataports[0].enabled, cfg.dataports[0].enable_ch = True, 1
    setattr(cfg.dataports[0], attr, value)
    return cfg


IFACE = [(attr, kind) for _key, attr, kind in IFACE_FIELDS if kind in ("int", "float")]
PORTS = [attr for _key, attr, kind in DP_FIELDS if kind == "int"]


@pytest.mark.parametrize("attr,kind", IFACE)
def test_an_interface_value_the_visualizer_refuses_is_written_as_the_nearest_it_accepts(
        tmp_path, attr, kind):
    values = _INTS if kind == "int" else _FLOATS
    accepted = [v for v in values if _loads(BusConfig(**{attr: v}).to_csv(), tmp_path)]
    for v in values:
        cfg = BusConfig(**{attr: v})
        replaced = cfg.visualizer_replacements()
        assert (attr in replaced) == (v not in accepted), (attr, v)
        assert _loads(cfg.to_csv(Target.VISUALIZER), tmp_path)
        if attr in replaced and (attr, v) == ("row_rate_khz", 0.0):
            assert replaced[attr][0] == 3072.0     # no rate: the Visualizer's default
        elif attr in replaced:
            near = replaced[attr][0]
            assert _loads(BusConfig(**{attr: near}).to_csv(), tmp_path)
            assert all(abs(a - v) >= abs(near - v) for a in accepted), (attr, v, near)


@pytest.mark.parametrize("attr", PORTS)
def test_a_port_value_is_one_the_visualizer_accepts_or_is_replaced(tmp_path, attr):
    for v in _INTS:
        cfg = _port(attr, v)
        assert (_loads(cfg.to_csv(), tmp_path)
                or f"dataports[0].{attr}" in cfg.visualizer_replacements()), (attr, v)


def test_a_row_rate_of_0_is_written_as_the_visualizers_default_rate(tmp_path):
    """RowRate 0 is no rate (the decode measures it): a Visualizer-bound text writes the
    Visualizer's default rate for it, and says so."""
    cfg = BusConfig(row_rate_khz=0.0)
    path = tmp_path / "v.csv"
    path.write_text(cfg.to_csv(Target.VISUALIZER), encoding="utf-8")
    iface = Interface()
    assert CSVHandler.load_csv(str(path), iface, VizConfig()).success
    assert iface.row_rate == Interface().row_rate == 3072.0
    [(written, note)] = cfg.visualizer_replacements().values()
    assert written == 3072.0
    assert note == ("RowRate 0.0 is no row rate; the Visualizer-bound file writes the "
                    "Visualizer's default, 3072.0.")
