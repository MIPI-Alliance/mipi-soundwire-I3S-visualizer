"""A data port's device is a DeviceRef (Device, Manager, Unset) inside the model; a sentinel
exists only in a codec: the config CSV (DeviceNumber_REG with ManagerDataport), the saved
workspace (`device_number` with `manager`) and the legacy Visualizer CSV (In Manager). Each
codec maps every DeviceRef both ways, and only the Manager flag makes a Manager."""
import os
import tempfile

import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest.visualizer_csv import convert, legacy_dict_from_text
from swi3s_studio.model import config_csv
from swi3s_studio.model.bus_config import (
    BusConfig,
    Device,
    Manager,
    Target,
    Unset,
    demo_config,
    on_bus,
)
from swi3s_studio.swviz.io.csv_handler import CSVHandler

PORT = 0                                    # demo_config's enabled port

# DeviceNumber_REG cells and the DeviceRef each reads as without the ManagerDataport flag.
_CELLS = {"-13": Device(-13), "-12": Device(-12), "-5": Device(-5), "-3": Device(-3),
          "-2": Device(-2), "-1": Device(-1), "0": Device(0), "11": Device(11),
          "12": Device(12), "99": Device(99), str(2 ** 40): Device(2 ** 40),
          "abc": Unset("abc"), "nan": Unset("nan"), "": Device(0),
          str(2 ** 70): Device(2 ** 70)}


def _csv_with(cell: str, flag: bool) -> str:
    """demo_config's CSV with PORT's DeviceNumber_REG cell `cell` and its flag `flag`."""
    rows = []
    for line in demo_config().to_csv().splitlines():
        key, *cells = line.split(",")
        if key == "DeviceNumber_REG":
            cells[PORT] = cell
        elif key == "ManagerDataport":
            cells[PORT] = str(flag)
        rows.append(",".join([key, *cells]))
    return "\n".join(rows) + "\n"


def _read(text: str):
    with import_notes.collect() as notes:
        cfg = BusConfig.from_csv_text(text, source="t.csv")
    return cfg, [n.message for n in notes]


def _decoded_port(text: str) -> dict:
    """The decode's reading of PORT (the core's config reader)."""
    with import_notes.collect():
        d = config_csv.read_config(text, source="t.csv").fields["dataports"][PORT]
    return {k: d[k] for k in ("enabled", "device_number")}


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("cell", sorted(_CELLS))
def test_csv_device_roundtrip(cell, flag):
    """Load a config CSV, Save Settings, reload: the same DeviceRef and the same decode. The
    flag alone makes the Manager; a port whose device is not on the bus is disabled."""
    text = _csv_with(cell, flag)
    cfg, _notes = _read(text)
    want = Manager() if flag else _CELLS[cell]
    assert cfg.dataports[PORT].device == want
    assert cfg.dataports[PORT].enabled is on_bus(want)
    saved = cfg.to_csv(Target.ANALYZER)
    back, _notes = _read(saved)
    assert back.dataports[PORT].device == want
    assert _decoded_port(saved) == _decoded_port(text)


_REFS = [Manager(), Device(-1), Device(-2), Device(-13), Device(0), Device(11), Device(12),
         Device(2 ** 40), Unset("abc"), Unset("nan"), Unset("1.5")]


@pytest.mark.parametrize("ref", _REFS, ids=repr)
def test_workspace_device_roundtrip(ref):
    """Every DeviceRef survives the saved workspace, and a CSV opened, saved in a workspace,
    reopened and saved as settings writes the cells it was read from."""
    cfg = demo_config()
    cfg.dataports[PORT].device = ref
    with import_notes.collect():
        back = BusConfig.from_dict(cfg.to_dict(), source="ws")
    assert back.dataports[PORT].device == ref
    assert back.dataports[PORT].enabled is on_bus(ref)
    text = cfg.to_csv()
    opened, _notes = _read(text)
    with import_notes.collect():
        reopened = BusConfig.from_dict(opened.to_dict(), source="ws")
    assert reopened.to_csv().splitlines()[1:] == opened.to_csv().splitlines()[1:]


def test_an_older_workspace_minus_one_is_the_manager():
    """A saved port with device_number -1 and no `manager` key (a file that predates the key)
    is the Manager's; with `manager: false` it is Device -1, which names no device."""
    d = demo_config().to_dict()
    port = d["dataports"][PORT]
    port["device_number"] = -1
    del port["manager"]
    assert BusConfig.from_dict(d).dataports[PORT].device == Manager()
    port["manager"] = False
    with import_notes.collect():
        assert BusConfig.from_dict(d).dataports[PORT].device == Device(-1)


@pytest.mark.parametrize("in_manager", [False, True])
@pytest.mark.parametrize("number", [-13, -2, -1, 0, 1, 5, 11, 12, 40, 99])
def test_legacy_device_number(number, in_manager):
    """A legacy Visualizer CSV upgraded and read: only In Manager makes the Manager; a device
    number outside 0..11 disables the port, with a note."""
    others = ",False" * 11
    text = ("Columns per Row,16\nData Port Enabled,True" + others + "\nData Port Channels,2"
            + ",1" * 11 + f"\nData Port Device Number,{number}" + ",0" * 11
            + f"\nData Port In Manager,{in_manager}" + others + "\n")
    notes: list = []
    iface, viz = convert(legacy_dict_from_text(text), notes.append, clamped=notes.append)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "up.csv")
        CSVHandler.save_csv(path, iface, viz)
        with import_notes.collect():
            cfg = BusConfig.from_csv(path)
    dp = cfg.dataports[PORT]
    if in_manager:
        assert dp.device == Manager() and dp.enabled
    elif 0 <= number <= 11:
        assert dp.device == Device(number) and dp.enabled
    else:
        assert not dp.enabled and dp.device != Manager()
        assert any("names no device" in n for n in notes), notes
    assert not any("names no device" in n for n in notes) or not in_manager


@pytest.mark.parametrize("form", ["abc", "nan", "inf", "1.5", "", " "])
def test_unreadable_device_disables(form):
    """A device that is not a whole number, in a saved workspace or (non-blank) in a config
    CSV: the port is disabled, the reading is noted, and it is saved as written (a blank text
    reads and is saved as `none`, so it reads back as not a number)."""
    d = demo_config().to_dict()
    d["dataports"][PORT]["device_number"] = form
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, source="ws")
    dp = cfg.dataports[PORT]
    want = Unset(form if form.strip() else "none")
    assert dp.device == want and not dp.enabled
    assert any("DeviceNumber_REG" in n.message for n in notes), notes
    assert cfg.to_dict()["dataports"][PORT]["device_number"] == want.text
    saved, _notes = _read(cfg.to_csv())
    assert saved.dataports[PORT].device == want
    assert not saved.dataports[PORT].enabled
    if form.strip():
        csv_cfg, csv_notes = _read(_csv_with(form, False))
        assert csv_cfg.dataports[PORT].device == Unset(form)
        assert not csv_cfg.dataports[PORT].enabled
        assert any("DeviceNumber_REG" in n for n in csv_notes), csv_notes


def test_a_visualizer_text_writes_a_device_that_is_no_number_as_one_naming_no_device():
    """A Visualizer-bound text writes 12 for an Unset device, and says so; it writes a Device
    number as read."""
    cfg = demo_config()
    cfg.dataports[PORT].device = Unset("abc")
    cfg.dataports[1].device = Device(-2)
    rows = {line.split(",")[0]: line.split(",")[1:] for line in
            cfg.to_csv(Target.VISUALIZER).splitlines()}
    assert rows["DeviceNumber_REG"][:2] == ["12", "-2"]
    notes = [n for _v, n in cfg.visualizer_replacements().values()]
    assert any("DP0" in n and "12" in n for n in notes), notes
