"""The failure paths of the model's writers and readers, each executed: the CLI's build and
write failures, Export Bus Grid as Visualizer settings' write failure, a register-map text of
no known format, Save bus config's write failure, an authored grid the engine cannot build and
an Export Bus Grid image that cannot be written; and every writer of a Visualizer-bound file shows the notes of the values it
replaces (`BusConfig.visualizer_notes`).
"""
import io
import os

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from swi3s_studio import cli
from swi3s_studio.model import config_csv, regmap_import
from swi3s_studio.model.bus_config import BusConfig, demo_config

_NOTE = "RowRate 0.0 is no row rate; the Visualizer-bound file writes the Visualizer's default"


def _refused() -> BusConfig:
    cfg = demo_config()
    cfg.row_rate_khz = 0.0
    return cfg


def test_the_cli_names_a_config_it_cannot_build_from(tmp_path, monkeypatch, capsys):
    path = demo_config().to_csv_file(str(tmp_path / "c.csv"))
    monkeypatch.setattr(config_csv, "MAX_CONFIG_BYTES", 10)
    assert cli.run_headless(path, str(tmp_path / "m.json"), out=io.StringIO()) == cli._EXIT_ERROR
    assert "could not build a model from" in capsys.readouterr().err


def test_the_cli_names_an_output_it_cannot_write(tmp_path, capsys):
    path = demo_config().to_csv_file(str(tmp_path / "c.csv"))
    (tmp_path / "file").write_text("x")
    out = str(tmp_path / "file" / "m.json")
    assert cli.run_headless(path, out, out=io.StringIO()) == cli._EXIT_ERROR
    assert f"could not write {out}" in capsys.readouterr().err


def test_the_cli_warns_of_each_value_it_replaces(tmp_path, capsys):
    path = _refused().to_csv_file(str(tmp_path / "c.csv"))
    cli.run_headless(path, str(tmp_path / "m.json"), out=io.StringIO())
    assert _NOTE in capsys.readouterr().err


def test_a_register_map_text_of_no_known_format_is_refused():
    with pytest.raises(ValueError, match="no importer matched"):
        regmap_import.import_text("<root><thing/></root>", "chip.xml")


@pytest.fixture
def win():
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    w.load_demo()
    QApplication.processEvents()
    yield w
    w.close()


@pytest.mark.gui
def test_export_grid_csv_says_it_could_not_write_and_names_a_replaced_value(win, monkeypatch,
                                                                            tmp_path):
    shown, told = [], []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: shown.append(a[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: told.append(a[2]))
    out = str(tmp_path / "missing" / "dir" / "g.csv")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (out, "CSV (*.csv)"))
    real = BusConfig.from_decoder_config

    def refused(d, names=None):
        cfg, n = real(d, names)
        cfg.row_rate_khz = 0.0
        return cfg, n
    monkeypatch.setattr(BusConfig, "from_decoder_config", staticmethod(refused))
    win.cursor.set_sample(2_000_000)
    win.export_grid_csv()
    assert shown and not os.path.exists(out), told
    out = str(tmp_path / "g.csv")
    win.export_grid_csv()
    assert os.path.exists(out) and _NOTE in win._status.text()


@pytest.mark.gui
def test_the_json_export_names_a_replaced_value(win, monkeypatch, tmp_path):
    out = str(tmp_path / "m.json")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (out, "JSON (*.json)"))
    win._authoring.set_config(_refused())
    win._authoring_ctl.export_bus_model_json()
    assert os.path.exists(out), win._status.text()
    assert _NOTE in win._status.text(), (win._status.text(), win._authoring.config().row_rate_khz)


def test_dropped_value_labels_are_counted_per_register_and_field():
    """Two registers each with a field MODE across both bytes and 3 value labels: 6 labels
    are dropped, listed by register and field."""
    vals = "".join(f'<Value Value="{k}"><Description>L{k}</Description></Value>' for k in range(3))
    regs, flds = [], []
    for name, addr in (("CTRLA", 0x10000100), ("CTRLB", 0x10000200)):
        regs.append(f"<Register><Name>{name}</Name><Address>0x{addr:08X}</Address>"
                    "<DefaultValue>0x0</DefaultValue></Register>")
        flds.append(f"<Field><Name>MODE</Name><Address>{name}[11:4]</Address>"
                    f"<Values>{vals}</Values></Field>")
    xml = f"<Registers>{''.join(regs)}</Registers><Fields>{''.join(flds)}</Fields>"
    from swi3s_studio import import_notes
    with import_notes.collect():
        _pmap, report = regmap_import.import_text(xml, "amp.xml")
    [said] = [w for w in report.warnings if "label" in w]
    assert said.startswith("6 value label(s)") and "CTRLA.MODE, CTRLB.MODE" in said


def test_the_documented_byte_limits_are_the_readers():
    """USER_GUIDE's 8 MiB config CSV and PACKAGING's 16 MiB register map are the limits the
    readers apply."""
    from pathlib import Path

    from swi3s_studio.model import registers
    docs = Path(__file__).resolve().parent.parent / "docs"
    assert config_csv.MAX_CONFIG_BYTES == 8 << 20
    assert "larger than 8 MiB is refused" in (docs / "USER_GUIDE.md").read_text(encoding="utf-8")
    assert registers.MAX_REGISTER_MAP_BYTES == 16 << 20
    assert "over 16 MiB" in (docs / "PACKAGING.md").read_text(encoding="utf-8")


def _shown(monkeypatch) -> list:
    """The `plain` message boxes shown, recorded as (icon, title, text)."""
    from swi3s_studio.ui import plain
    shown: list = []
    for icon in ("critical", "warning", "information"):
        monkeypatch.setattr(plain, icon, lambda _p, title, text, *_a, _i=icon, **_k:
                            shown.append((_i, title, text)))
    return shown


@pytest.mark.gui
def test_an_authored_grid_the_engine_cannot_build_is_an_engine_issue(win, monkeypatch):
    """When the engine fails on the authored config, the Visualizer grid is cleared to one
    row and the failure is the panel's one issue, an error from "Engine"."""
    from swi3s_studio.analysis.issues import ERROR
    from swi3s_studio.model import viz_engine

    def render(*_a, **_k):
        raise RuntimeError("the engine stopped")
    monkeypatch.setattr(viz_engine, "render_payload", render)
    issues: list = []
    monkeypatch.setattr(win._authoring, "set_issues", issues.append)
    models: list = []
    monkeypatch.setattr(win._viz_grid, "set_bus_model", lambda *a, **k: models.append(a))
    win._authoring_ctl.refresh_grid()
    assert [(i.severity, i.source, i.message) for i in issues[0]] == [
        (ERROR, "Engine", "could not build: the engine stopped")]
    assert len(issues) == 1 and len(models) == 1
    cells, clashes, _columns, rows = models[0]
    assert (cells, clashes, rows) == ([], {}, 1)


@pytest.mark.gui
def test_save_bus_config_reports_a_file_it_cannot_write(win, monkeypatch, tmp_path):
    """Save bus config onto a path it cannot write shows "Save config" with the error,
    naming the file, and does not say it saved."""
    path = tmp_path / "bus_config.csv"
    path.mkdir()                                     # a folder where the file would go
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(path), "CSV (*.csv)"))
    shown = _shown(monkeypatch)
    win._authoring_ctl.save_csv()
    assert len(shown) == 1 and shown[0][:2] == ("critical", "Save config"), shown
    # The file's name, not its whole path: an OSError's text quotes the path as a repr, which
    # doubles each backslash of a Windows path.
    assert path.name in shown[0][2]
    assert "Config saved" not in win._status.text()


@pytest.mark.gui
def test_export_bus_grid_reports_an_image_it_cannot_write(win, monkeypatch, tmp_path):
    """An image export that fails shows "Export failed" with the error, and the
    Visualizer grid's hidden key is hidden again."""
    grid = win._viz_grid
    grid.set_show_key(False)
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(tmp_path / "grid.svg"), "SVG (*.svg)"))

    def export_image(_path):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(grid, "export_image", export_image)
    shown = _shown(monkeypatch)
    win.export_grid(grid)
    assert shown == [("critical", "Export failed", "[Errno 28] No space left on device")]
    assert grid.show_key is False
