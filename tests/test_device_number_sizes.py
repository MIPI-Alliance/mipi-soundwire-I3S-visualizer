"""A data port's device reads back as saved: Device(n) round-trips through a config CSV for
any whole number, and through a workspace for any whole number in a float's range (a
magnitude of at most the largest float, 2^1024 - 2^971), past which the workspace's reader
(`untrusted.loads`) reads the number as ±Infinity. A saved device that is NaN or ±Infinity
reads as no number (Unset of its literal), not as a number the file does not hold.
"""
import copy
import json
import sys

import pytest

from swi3s_studio import import_notes, untrusted
from swi3s_studio.model.bus_config import BusConfig, Device, Unset

_FLOAT_MAX = int(sys.float_info.max)


def _id(n: int) -> str:
    """A short test id for `n`: itself, or its sign, digit count and last digits."""
    text = str(abs(n))
    return str(n) if len(text) <= 20 else f"{'-' * (n < 0)}{len(text)}digits...{text[-6:]}"


def _from_file(cfg: BusConfig) -> dict:
    """`cfg` saved in a workspace and read back by the workspace's reader."""
    text = json.dumps(cfg.to_dict())
    return untrusted.loads(text, source="w", max_chars=len(text))[0]

NUMBERS = [0, 11, 12, -1, 2 ** 31, 2 ** 63 - 1, 2 ** 63, 2 ** 64 - 1, 2 ** 64, -2 ** 63,
           -2 ** 63 - 1, -2 ** 64, 2 ** 70, 10 ** 30, _FLOAT_MAX, -_FLOAT_MAX]
# Past the largest float: the first int past it, the first float() overflows at
# (2^1024 - 2^970) and the band between, 2^1024 - 1, 2^1024, and a 401-digit number.
PAST_FLOAT = [_FLOAT_MAX + 1, -_FLOAT_MAX - 1, 2 ** 1024 - 2 ** 970 - 1, 2 ** 1024 - 2 ** 970,
              2 ** 1024 - 1, -2 ** 1024 + 1, 2 ** 1024, -2 ** 1024, 10 ** 400]


@pytest.mark.parametrize("n", NUMBERS, ids=_id)
def test_a_device_of_any_size_round_trips(n):
    cfg = BusConfig()
    cfg.dataports[0].device = Device(n)
    with import_notes.collect():
        via_text = BusConfig.from_csv_text(cfg.to_csv()).dataports[0].device
        via_saved = BusConfig.from_dict(copy.deepcopy(cfg.to_dict())).dataports[0].device
        via_file = BusConfig.from_dict(_from_file(cfg)).dataports[0].device
    assert via_text == via_saved == via_file == Device(n)


@pytest.mark.parametrize("n", PAST_FLOAT, ids=_id)
def test_a_device_past_a_floats_range_reads_from_a_workspace_as_the_file_holds_it(n):
    """Saved in a workspace, a device past the largest float reads as the workspace's reader
    reads the number, ±Infinity: no number, with a note, from the file and from the saved dict
    alike. A config CSV keeps it."""
    cfg = BusConfig()
    cfg.dataports[0].enabled, cfg.dataports[0].enable_ch = True, 1
    cfg.dataports[0].device = Device(n)
    literal = "Infinity" if n > 0 else "-Infinity"
    saved, from_file = copy.deepcopy(cfg.to_dict()), _from_file(cfg)
    assert from_file["dataports"][0]["device_number"] == float(literal)
    for saved in (saved, from_file):
        with import_notes.collect() as notes:
            got = BusConfig.from_dict(saved).dataports[0].device
        assert got == Unset(literal)
        assert any("DeviceNumber_REG" in m.message and f"({literal})" in m.message
                   for m in notes)
    with import_notes.collect():
        assert BusConfig.from_csv_text(cfg.to_csv()).dataports[0].device == Device(n)


@pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "NaN"])
def test_a_saved_non_finite_device_reads_as_no_number(literal):
    cfg = BusConfig()
    cfg.dataports[0].enabled, cfg.dataports[0].enable_ch = True, 1
    saved = json.loads(json.dumps(cfg.to_dict()).replace(
        '"device_number": 0', f'"device_number": {literal}', 1))
    with import_notes.collect() as notes:
        got = BusConfig.from_dict(saved).dataports[0].device
    assert got == Unset(literal)
    assert any("DeviceNumber_REG" in n.message and literal in n.message for n in notes)
