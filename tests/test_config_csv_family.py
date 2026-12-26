"""A config CSV is read once, by the core's config reader and its field table, whichever part
of Studio reads it: the decode, Bus Config (BusConfig.from_csv_text) and Save Settings.

The oracle is `tests/csv_cells.py` (the grammar and the field table). A missing cell's value
is checked against its own source: the Visualizer's defaults (a fresh swviz Interface and
VizConfig) for an interface or CDS row, data/registers.json's reset for a data-port row, and
the literal list here for the rows registers.json leaves ImpDef or does not hold, which is a
statement of the table rather than an independent oracle.
"""
import json
import re
from pathlib import Path

import csv_cells as cc
import pytest
import swi3score

from swi3s_studio import import_notes
from swi3s_studio.model.bus_config import BusConfig, Device, Manager
from swi3s_studio.swviz.io.csv_handler import CSVHandler
from swi3s_studio.swviz.models.interface import Interface
from swi3s_studio.swviz.viz import VizConfig

BASE = (Path(__file__).parent / "fixtures" / "flow_control_demo.csv").read_text(encoding="utf-8")
FORMS = {f.row: cc.forms(f) for f in cc.FIELDS}
CASES = [pytest.param(f, raw, id=f"{f.row}-{raw.encode('unicode_escape').decode()[:40]}")
         for f in cc.FIELDS for raw in FORMS[f.row]]


def _panel(text):
    with import_notes.collect() as notes:
        cfg = BusConfig.from_csv_text(text, source="t.csv")
    return cfg, [n.message for n in notes]


def _bus_value(cfg: BusConfig, field: cc.Field):
    if field.row == "ManagerDataport":
        return cfg.dataports[cc.PORT].device == Manager()
    if field.port:
        return getattr(cfg.dataports[cc.PORT], field.attr)
    v = getattr(cfg, field.attr)
    return v[cc.SOURCE] if field.cds else v


@pytest.mark.parametrize("field, raw", CASES)
def test_one_reading_per_cell(field, raw):
    """The decode's config, Bus Config's and the one Save Settings writes hold one value for
    every cell, and Bus Config's notes are the decode's. Save Settings writes a device that is
    not a number as read, so only that cell is noted again."""
    text = cc.with_cell(BASE, field, raw)
    read = swi3score.read_config(text)
    cfg, notes = _panel(text)
    if field.attr is not None or field.row == "ManagerDataport":
        want = field.read(raw)[0]
        assert _bus_value(cfg, field) == want
    assert notes == list(read.warnings)
    saved = swi3score.read_config(cfg.to_csv())
    assert saved.fields == read.fields
    assert not [w for w in saved.warnings if ("valid value" in w or "outside" in w)
                and not w.startswith("DeviceNumber_REG")]


def _without(text, row):
    return "".join(line for line in text.splitlines(keepends=True)
                   if line.split(",")[0] != row)


def _with_row(text, row, cells):
    return _without(text, row) + ",".join([row] + cells) + "\n"


def _shapes(field):
    """The texts in which `field`'s varied cell is missing: no row, a bare row, a row short of
    the cell, a row of blank cells, a blank cell."""
    width = 13 if field.cds else 12 if field.port else 1
    col = cc.column(field)
    full = next((line.rstrip("\n").split(",")[1:] for line in BASE.splitlines(keepends=True)
                 if line.split(",")[0] == field.row), [str(int(field.missing))] * width)
    return {
        "absent": _without(BASE, field.row),
        "bare": _with_row(BASE, field.row, []),
        "short": _with_row(BASE, field.row, full[:col - 1]),
        "blank-row": _with_row(BASE, field.row, [""] * width),
        "blank-cell": cc.with_cell(BASE, field, ""),
    }


def _visualizer_default(row: str):
    """What the Visualizer gives a file without `row`: a fresh Interface and VizConfig."""
    iface, viz = Interface(), VizConfig()
    iface.reset_to_defaults()
    maps = {k: (iface, a) for k, a, _t in CSVHandler.INTERFACE_FIELD_MAP}
    maps.update({k: (viz, a) for k, a, _t in CSVHandler.INTERFACE_VIZ_FIELD_MAP})
    per_source = {"CDS_GuardEnable_REG_PerSource": "CDS_GuardEnable_PerSource",
                  "CDS_GuardPolarity_REG_PerSource": "CDS_GuardPolarity_PerSource",
                  "CDS_TailWidth_REG_PerSource": "CDS_Tail_PerSource",
                  "CDS_DriveType_REG_PerSource": "CDS_DriveType_PerSource",
                  "CDS_EndDriveEarly_REG_PerSource": "CDS_EndDriveEarly_PerSource"}
    if row in per_source:
        return getattr(iface, per_source[row])[cc.SOURCE]
    if row == "EnforceHandover":
        return viz.data_ports[cc.PORT].enable_handover
    obj, attr = maps[row]
    return getattr(obj, attr)


def _register_reset(row: str):
    """The data-port field's reset in data/registers.json, or None when it is ImpDef or the
    file holds no such field."""
    name = row.removesuffix("_REG")
    regs = json.loads((Path(__file__).parents[1] / "data" / "registers.json").read_text())
    resets = []
    for block in regs["blocks"]:
        for r in block["registers"]:
            for f in r["fields"]:
                base = re.sub(r"(<.*>|\[.*\])$", "", f["name"])
                if base == name or base == f"{name}0":
                    resets.append(f["reset"])
    if not resets or any(not isinstance(v, int) for v in resets):
        return None
    return int(any(resets)) if len(resets) > 1 else resets[0]


# The rows whose missing value the table states (registers.json: ImpDef, or no field), each
# with its reason. Not an independent oracle.
DECLARED = {
    "RowRate": (0.0, "0 = the decode measures the rate (plan §5)"),
    "Enabled": (False, "no register: a port no row enables is off"),
    "DeviceNumber_REG": (True, "ImpDef: Device 0, the port stays enabled"),
    "PortDirection_REG": (False, "ImpDef: Source"),
    "SampleSize_REG": (0, "ImpDef"),
    "Interval_REG": (0, "ImpDef"),
    "Offset_REG": (0, "ImpDef"),
    "FCP_Offset_REG": (0, "ImpDef"),
    "DataPortNumber": (cc.PORT, "unset: the column's number"),
    "ManagerDataport": (False, "no register: a peripheral port"),
}


@pytest.mark.parametrize("shape", ["absent", "bare", "short", "blank-row", "blank-cell"])
@pytest.mark.parametrize("field", cc.FIELDS, ids=lambda f: f.row)
def test_missing_value_by_source(field, shape):
    text = _shapes(field)[shape]
    cfg, _notes = _panel(text)
    got = _bus_value(cfg, field)
    if field.source == "visualizer":
        want = _visualizer_default(field.row)
    elif field.source == "register":
        want = _register_reset(field.row)
        assert want is not None, f"{field.row}: registers.json gives no reset"
    else:
        assert _register_reset(field.row) is None, f"{field.row} has a register reset"
        want = DECLARED[field.row][0]
    fields = swi3score.read_config(text).fields
    decoded = cc.value(fields, field) if field.attr else None
    if field.row == "DeviceNumber_REG":
        got = cfg.dataports[cc.PORT].enabled and cfg.dataports[cc.PORT].device == Device(0)
        decoded = fields["dataports"][cc.PORT]["enabled"]
    elif field.row == "ManagerDataport":
        decoded = fields["dataports"][cc.PORT]["device_number"] == -1
    assert (got, decoded) == (want, want), (field.row, shape)
    assert field.read("")[0] == want or field.policy == "disable"


def test_every_row_busconfig_writes_is_one_the_reader_knows():
    """Save Settings writes every row the reader requires and no row it does not know."""
    read = swi3score.read_config(BusConfig().to_csv())
    assert not [w for w in read.warnings if "missing" in w or "not a config field" in w]


def _calls(names):
    """{(module path, enclosing function): count} of calls to any attribute or name in
    `names` in swi3s_studio outside swviz/."""
    import ast
    from collections import Counter
    root = Path(__file__).parents[1] / "swi3s_studio"
    found: Counter = Counter()
    for path in root.rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith("swviz/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    f = node.func
                    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                    if name in names:
                        found[(rel, fn.name)] += 1
    return found


def test_swviz_reads_only_text_studio_wrote():
    """The Visualizer's reader is called in one function, and every caller of it outside the
    model writes its input from a BusConfig as Visualizer-bound text; the Visualizer's writer
    is called in one function."""
    readers = _calls({"load_csv", "load_csv_text"})
    assert set(readers) == {("model/viz_engine.py", "build_bus_model")}, readers
    writers = _calls({"save_csv", "save_csv_text"})
    assert set(writers) == {("ingest/visualizer_csv.py", "_model_to_text")}, writers
    builders = _calls({"build_bus_model", "render_payload", "model_json"})
    outside = {k for k in builders if k[0] != "model/viz_engine.py"}
    assert outside == {("cli.py", "run_headless"),
                       ("ui/authoring_controller.py", "refresh_grid")}, outside
    import inspect

    from swi3s_studio import cli
    from swi3s_studio.model import viz_engine
    from swi3s_studio.ui import authoring_controller
    for fn in (cli.run_headless, authoring_controller.AuthoringController.refresh_grid,
               viz_engine.authored_model_json):
        assert "Target.VISUALIZER" in inspect.getsource(fn), fn
