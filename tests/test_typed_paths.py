"""A file name typed into a dialog's field is resolved by `paths.resolve_typed`: `~` expanded,
a name with no folder or a relative one under the folder the dialog starts in (else home),
never under the working folder. Export Capture's typed .sal, .bin or .csv, in any case,
selects that format (`save_path.export_target`). Offscreen Qt."""
import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.paths import resolve_typed
from swi3s_studio.session import Session

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_UI = Path(__file__).resolve().parent.parent / "swi3s_studio" / "ui"

_TYPED = ["run", "run.sal", "sub/run", "./run", "../up/run", "run 1.5", "RUN.CSV", "~/run",
          "~"]


@pytest.fixture
def decoy(tmp_path, monkeypatch):
    """The working folder, a home folder and a remembered folder, all apart."""
    for d in ("cwd", "home", "kept"):
        (tmp_path / d).mkdir()
    monkeypatch.chdir(tmp_path / "cwd")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    return tmp_path


def _inside(path, folder) -> bool:
    return os.path.commonpath([os.path.realpath(path), os.path.realpath(folder)]) \
        == os.path.realpath(folder)


@pytest.mark.parametrize("fmt", ["sal", "bin", "csv"])
@pytest.mark.parametrize("kept", [False, True], ids=["home", "remembered"])
@pytest.mark.parametrize("typed", _TYPED)
def test_capture_export_typed_paths(decoy, typed, kept, fmt):
    from swi3s_studio.ui.capture_export_dialog import CaptureExportDialog
    base = decoy / ("kept" if kept else "home")
    dlg = CaptureExportDialog(Session.from_demo(200), default_dir=str(base) if kept else "")
    keys = [dlg._format.itemData(i)[0] for i in range(dlg._format.count())]
    dlg._format.setCurrentIndex(keys.index(fmt))
    dlg._path.setText(typed)
    out = dlg.output_path()
    assert not _inside(out, decoy / "cwd"), out
    if typed.startswith("~"):
        assert _inside(out, decoy / "home")
    elif not typed.startswith(".."):
        assert _inside(out, base), out
    assert out == resolve_typed(typed, str(base))
    dlg.deleteLater()


@pytest.mark.parametrize("typed", ["cfg.csv", "sub/cfg.csv", "~/cfg.csv"])
def test_config_dialog_typed(decoy, typed):
    from swi3s_studio.ui.open_config_dialog import OpenVisualizerConfigDialog
    dlg = OpenVisualizerConfigDialog(None, has_authoring=False, start_dir=str(decoy / "kept"))
    dlg._path_edit.setText(typed)
    dlg._accept()
    want = decoy / ("home" if typed.startswith("~") else "kept")
    assert _inside(dlg.path, want) and not _inside(dlg.path, decoy / "cwd"), dlg.path
    dlg.deleteLater()


@pytest.mark.parametrize("chosen", ["sal", "bin", "csv"])
@pytest.mark.parametrize("typed, fmt, name", [
    ("run.sal", "sal", "run.sal"), ("run.bin", "bin", "run.bin"), ("run.csv", "csv", "run.csv"),
    ("run.CSV", "csv", "run.CSV"), ("RUN.Sal", "sal", "RUN.Sal"),
    ("run 1.5", None, "run 1.5{ext}"), ("run", None, "run{ext}")])
def test_typed_extension_selects_format(tmp_path, monkeypatch, chosen, typed, fmt, name):
    """A typed format extension picks that format and keeps the name; any other name takes
    the chosen format and its extension."""
    from PySide6.QtWidgets import QMessageBox

    from swi3s_studio.ui.capture_export_dialog import CaptureExportDialog
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_k: QMessageBox.Ok)
    dlg = CaptureExportDialog(Session.from_demo(200), default_dir=str(tmp_path))
    keys = [dlg._format.itemData(i)[0] for i in range(dlg._format.count())]
    dlg._format.setCurrentIndex(keys.index(chosen))
    dlg._path.setText(typed)
    dlg.accept()
    want = fmt or chosen
    assert dlg.fmt() == want
    assert os.path.basename(dlg.output_path()) == name.format(ext="." + want)
    dlg.deleteLater()


def _reads_path_field(node) -> bool:
    """`<x>.<name with "path">.text()`."""
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "text" and isinstance(node.func.value, ast.Attribute)
            and "path" in node.func.value.attr)


def test_typed_text_resolved():
    """In a function that returns a value or reaches the file system, a path field's text is
    read only inside `resolve_typed(...)`."""
    fs = {"open", "exists", "isfile", "isdir", "write_whole", "getSaveFileName",
          "getOpenFileName", "getExistingDirectory"}
    bad = []
    for f in sorted(_UI.glob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
            touches = any(isinstance(n, ast.Return) and n.value is not None
                          for n in ast.walk(fn)) or any(
                (c.func.attr if isinstance(c.func, ast.Attribute) else
                 getattr(c.func, "id", "")) in fs for c in calls)
            if not touches:
                continue
            inside = {id(a) for c in calls if getattr(c.func, "id", "") == "resolve_typed"
                      for a in ast.walk(c)}
            bad += [f"{f.name}:{c.lineno}" for c in calls
                    if _reads_path_field(c) and id(c) not in inside]
    assert bad == []


@pytest.mark.parametrize("typed, want", [
    ("run.sal", "C:\\Data\\Exports\\run.sal"),
    ("..\\run.sal", "C:\\Data\\run.sal"),
    ("\\run.sal", "C:\\run.sal"),
    ("C:run.sal", "C:\\Data\\Exports\\run.sal"),
    ("D:run.sal", "D:\\run.sal"),
    ("d:sub/run.sal", "d:\\sub\\run.sal"),
    ("D:\\x\\run.sal", "D:\\x\\run.sal"),
    ("C:/Data/Exports/run.sal", "C:\\Data\\Exports\\run.sal"),
])
def test_windows_typed_paths_name_one_file(monkeypatch, typed, want):
    """Under Windows path rules every typed name resolves to a fully qualified one: a
    drive-relative name on another drive than the folder's is at that drive's root."""
    import ntpath
    import types

    from swi3s_studio import paths
    monkeypatch.setattr(paths, "os", types.SimpleNamespace(path=ntpath, sep="\\"))
    monkeypatch.setattr(paths, "RUNNING", "windows")
    got = resolve_typed(typed, "C:\\Data\\Exports")
    assert got == want and paths.path_class(got, "windows") == "absolute"
