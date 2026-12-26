"""A DeviceNumber_REG cell that names no device on the bus gives one note, whatever it holds
(a number past the bus, a negative one, text): on a port that is enabled and carries a
channel, the note that the port is disabled; on an empty port, none.
"""
import pytest
import swi3score

from swi3s_studio.model.bus_config import BusConfig

CELLS = ["12", "40", "-1", "abc", "1.5", "0x"]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("cell", CELLS)
def test_a_device_naming_nothing_gives_one_note_on_a_running_port(cell, enabled):
    cfg = BusConfig()
    cfg.dataports[0].enabled, cfg.dataports[0].enable_ch = enabled, 1 if enabled else 0
    text = "\n".join(r.replace("DeviceNumber_REG,0,", f"DeviceNumber_REG,{cell},", 1)
                     for r in cfg.to_csv().splitlines()) + "\n"
    about = [w for w in swi3score.read_config(text).warnings if "DeviceNumber_REG" in w]
    assert len(about) == (1 if enabled else 0), about
