"""The window's own file paths under the file faults of `fault_fs`: Save Workspace, Save
Timing Settings and Export Commands keep the old file byte for byte or write the new one whole,
and a write that does not land, or whose close fails, is reported; Open Workspace and Open Timing Settings report a
file they cannot read and change nothing, and Open Demo Capture reports a bundled workspace it
cannot use. Offscreen Qt."""
import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fault_fs as ff
import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

pytestmark = pytest.mark.gui

# The OS faults a writer meets; the builder faults ("raises", "interrupt") are fsutil's own.
_FAULTS = [f for f in ff.FAULTS if f not in ("raises", "interrupt")]


def _window(demo: bool):
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    if demo:
        w.load_demo()
        pump_loads(w)
    return w


def _answer(monkeypatch, name: str, path: str) -> list:
    """File dialogs answer `path`; the message boxes shown are recorded, (icon, title, text)."""
    monkeypatch.setattr(QFileDialog, name, staticmethod(lambda *_a, **_k: (path, "")))
    boxes: list = []
    for icon in ("critical", "warning", "information"):
        monkeypatch.setattr(QMessageBox, icon, staticmethod(
            lambda _p, title, text, *_a, _i=icon, **_k: boxes.append((_i, title, text))))
    return boxes


def _complete_workspace(raw: bytes) -> bool:
    from swi3s_studio.workspace import Workspace
    return bool(Workspace.from_json(raw.decode("utf-8")).links)


def _complete_json(raw: bytes) -> bool:
    return isinstance(json.loads(raw), dict)


def _complete_csv(raw: bytes) -> bool:
    return raw.endswith(b"\n") and raw.count(b"\n") > 2


_WRITERS = {
    "workspace": ("ws.swi3s", True, lambda w: w._workspace_ctl.save(), _complete_workspace),
    "timing_settings": ("timing.json", False, lambda w: w.save_timing_settings(),
                        _complete_json),
    "commands_csv": ("commands.csv", True, lambda w: w.export_commands(), _complete_csv),
}


@pytest.mark.parametrize("fault", _FAULTS)
@pytest.mark.parametrize("writer", sorted(_WRITERS))
def test_a_save_keeps_the_old_file_or_writes_the_new_whole_and_says_when_it_fails(
        tmp_path, monkeypatch, writer, fault):
    if fault == "efbig" and sys.platform == "win32":
        pytest.skip("RLIMIT_FSIZE is POSIX")
    name, demo, save, complete = _WRITERS[writer]
    w = _window(demo)
    path = str(tmp_path / name)
    with open(path, "wb") as f:
        f.write(ff.OLD)
    boxes = _answer(monkeypatch, "getSaveFileName", path)
    with ff.inject(monkeypatch, fault):
        save(w)
        if writer == "workspace":
            pump_loads(w)
    monkeypatch.undo()
    with open(path, "rb") as f:
        raw = f.read()
    failed = [b for b in boxes if b[0] == "critical"]
    if raw == ff.OLD:
        assert failed, f"{writer}/{fault}: the old file was kept and nothing was said"
        assert failed[0][2], "the report names what failed"
    else:
        assert complete(raw), f"{writer}/{fault}: {len(raw)} bytes, not the whole file"
    if fault == "close_fails":                  # fsutil raises a failed close, landed or not
        assert failed, f"{writer}: a failed close was not reported"
    assert ff.leftovers(str(tmp_path), {name}) == []


_OPENERS = {
    "workspace": (lambda w: w._workspace_ctl.open(), "critical"),
    "timing_settings": (lambda w: w.open_timing_settings(), "warning"),
}


@pytest.mark.parametrize("kind", [k for k in ff.READ_FAULTS
                                  if os.name != "nt" or k not in ("no_permission",
                                                                  "dangling_link",
                                                                  "link_loop")])
@pytest.mark.parametrize("opener", sorted(_OPENERS))
def test_an_open_reports_a_file_it_cannot_read_and_changes_nothing(tmp_path, monkeypatch,
                                                                   opener, kind):
    open_, icon = _OPENERS[opener]
    w = _window(False)
    timing = w._timing_page.to_dict()
    path, _error, _number = ff.unreadable(kind, tmp_path)
    boxes = _answer(monkeypatch, "getOpenFileName", path)
    open_(w)
    assert [b[0] for b in boxes] == [icon], boxes
    assert boxes[0][2]
    assert w._session is None and w._timing_page.to_dict() == timing


@pytest.mark.parametrize("what", ["all_links_commands", "bus_grid_settings"])
def test_an_export_of_a_name_its_encoding_cannot_hold_says_so_and_keeps_the_file(
        tmp_path, monkeypatch, what):
    """A name holding a lone surrogate (a workspace keeps one) cannot be written as UTF-8:
    Export Commands of All Links and Export Bus Grid Settings report it naming the file,
    and the previous file stays byte for byte."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    w.load_demo_links()
    pump_loads(w)
    path = tmp_path / f"{what}.csv"
    path.write_bytes(b"previous\n")
    boxes = _answer(monkeypatch, "getSaveFileName", str(path))
    if what == "all_links_commands":
        w._links[0].name = "Link\ud800A"
        w.set_commands_scope_all(True)
        w.export_commands()
    else:
        dev, dp = w._audio_view.streams()[0]
        w._session.set_dp_name(dev, dp, "Port\udc00A")
        w._on_seek(int(w._session.segments[-1]["start_sample"]) + 10)
        w.export_grid_csv()
    assert [(i, t) for i, t, _ in boxes] == [("critical", "Export failed")]
    assert str(path) in boxes[0][2]
    assert path.read_bytes() == b"previous\n"


def _shown(monkeypatch) -> list:
    """The `plain` message boxes shown, recorded as (icon, title, text)."""
    from swi3s_studio.ui import plain
    shown: list = []
    for icon in ("critical", "warning", "information"):
        monkeypatch.setattr(plain, icon, lambda _p, title, text, *_a, _i=icon, **_k:
                            shown.append((_i, title, text)))
    return shown


def test_open_timing_settings_reports_json_that_is_no_settings_object(tmp_path, monkeypatch):
    path = tmp_path / "timing.json"
    path.write_text("[1, 2]", encoding="utf-8")
    w = _window(False)
    before = w._timing_page.to_dict()
    shown = _shown(monkeypatch)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    w.open_timing_settings()
    assert shown == [("warning", "Open timing settings",
                      "Couldn't read that file: not a timing-settings object")]
    assert w._timing_page.to_dict() == before
    w.close()


def test_open_demo_reports_a_bundled_workspace_it_cannot_use(tmp_path, monkeypatch):
    """A bundled demo workspace with a Link that is no demo source is reported by Open Demo
    Capture, naming the file and the Link, and nothing is opened."""
    from swi3s_studio import paths
    real = paths.data_file("data/demos/phy1.swi3s")
    assert real is not None
    with open(real, encoding="utf-8") as f:
        ws = json.load(f)
    ws["links"][0]["source"] = {"type": "sal", "path": "capture.sal"}
    planted = tmp_path / "phy1.swi3s"
    planted.write_text(json.dumps(ws), encoding="utf-8")
    monkeypatch.setattr(paths, "data_file", lambda rel: str(planted))
    w = _window(False)
    shown = _shown(monkeypatch)
    w.open_demo("phy1")
    assert shown == [("critical", "Open Demo Capture failed",
                      "phy1.swi3s: Link 'Link 1' is not a demo source")]
    assert w._session is None and len(w.links) == 0
    w.close()
