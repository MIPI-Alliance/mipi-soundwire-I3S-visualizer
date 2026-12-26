"""A number typed into a spin box is the number used when OK is clicked, also by a click that
does not take focus (the macOS style's buttons take focus by Tab only): Export Capture's
From/To, every Timing Diagrams number, and no spin box under swi3s_studio/ui with keyboard
tracking off. Offscreen Qt; on a macOS host the same cases also run under the macOS style."""
import ast
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QStyleFactory

from swi3s_studio.session import Session

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_UI = Path(__file__).resolve().parent.parent / "swi3s_studio" / "ui"
_STYLES = ["default"] + (["macOS"] if sys.platform == "darwin"
                         and "macos" in [k.lower() for k in QStyleFactory.keys()] else [])


@pytest.fixture(params=_STYLES)
def style(request):
    if request.param == "default":
        yield
        return
    old = _app.style().name()
    _app.setStyle(QStyleFactory.create(request.param))
    yield
    _app.setStyle(QStyleFactory.create(old))


def _type(box, text):
    box.setFocus()
    box.selectAll()
    QTest.keyClicks(box, text)


def _tab_focus_click(parent):
    """Click a button that takes focus by Tab only; return whether it took focus."""
    b = QPushButton("OK", parent)
    b.setFocusPolicy(Qt.TabFocus)
    QTest.mouseClick(b, Qt.LeftButton)
    return b.hasFocus()


# (range key, From text, To text, the sample range those texts give)
def _expected(s, key, a, b):
    if key == "time":
        return int(round(float(a) * s.sample_rate_hz)), int(round(float(b) * s.sample_rate_hz))
    if key == "rows":
        return s.sample_at_bus_row(int(a)), s.sample_at_bus_row(int(b) + 1)
    return s.sample_at_ui(int(a)), s.sample_at_ui(int(b) + 1)


_TEXTS = {"time": ("0.0001", "0.001"), "rows": ("1", "3"), "ui": ("10", "200")}


@pytest.mark.parametrize("field", ["from", "to"])
@pytest.mark.parametrize("key", sorted(_TEXTS))
def test_capture_export_range_tabfocus(style, key, field):
    from swi3s_studio.ui.capture_export_dialog import CaptureExportDialog
    s = Session.from_demo(200, cold_start=True, phy=2)
    dlg = CaptureExportDialog(s, default_dir="")
    dlg._range.setCurrentIndex(dlg._range.findData(key))
    a, b = _TEXTS[key]
    if field == "from":
        _type(dlg._end, b)
        dlg._end.interpretText()
        _type(dlg._start, a)
    else:
        _type(dlg._start, a)
        dlg._start.interpretText()
        _type(dlg._end, b)
    assert not _tab_focus_click(dlg)
    assert dlg.sample_range() == _expected(s, key, a, b)
    dlg.deleteLater()


def _spin_keys():
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    page = DiagramStylePage(ds.preferences(), units=(20.0, 15))
    keys = sorted(page._spins)
    page.deleteLater()
    return keys


@pytest.mark.parametrize("key", _spin_keys())
def test_diagram_style_tabfocus(style, key):
    """Each Timing Diagrams number typed, then a click that does not take focus: the
    working copy holds the typed number."""
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    page = DiagramStylePage(ds.preferences(), units=(20.0, 15))
    spin = page._spins[key]
    want = spin.minimum() + (spin.maximum() - spin.minimum()) / 3
    text = f"{want:.{spin.decimals()}f}"
    _type(spin, text)
    assert not _tab_focus_click(page)
    assert page.value(key) * page._factor(key) == pytest.approx(float(text), abs=1e-6)
    page.deleteLater()


def test_no_tracking_off():
    """No spin box under swi3s_studio/ui has keyboard tracking off."""
    sites = [f"{p.name}:{n.lineno}" for p in sorted(_UI.rglob("*.py"))
             for n in ast.walk(ast.parse(p.read_text()))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == "setKeyboardTracking"
             and not (n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value)]
    assert sites == []
