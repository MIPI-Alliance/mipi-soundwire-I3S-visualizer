"""Text that is not a string literal reaches a QLabel or a QMessageBox as plain text: through
`ui/plain.py`, or at a named rich site with every interpolated value escaped. Names the user
typed are shown as typed, never as formatting. Offscreen Qt."""
import ast
import os
import re
import sys
from collections import Counter
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_ROOT = Path(__file__).resolve().parent.parent
_UI = _ROOT / "swi3s_studio" / "ui"
sys.path.append(str(_ROOT / "tools"))
import pydefs  # noqa: E402

_ICONS = {"information", "warning", "critical", "question"}


def _plain(arg) -> bool:
    """A literal, or text passed through `plain.literal`."""
    return isinstance(arg, ast.Constant) or (
        isinstance(arg, ast.Call) and getattr(arg.func, "attr", "") == "literal")


def _names_a_name(arg) -> bool:
    """Text, not through `plain.literal`, that interpolates a value called `name` or `.name`:
    a name a user or a file gives."""
    return not _plain(arg) and any(
        isinstance(v, ast.FormattedValue)
        and (getattr(v.value, "id", "") == "name" or getattr(v.value, "attr", "") == "name")
        for v in ast.walk(arg))


def _sites() -> Counter:
    """Each non-literal text that reaches a QMessageBox's static call (a), a QLabel built
    with it (b), setText on a label a class built with QLabel (c), setText on a QMessageBox a
    function built (d), or a tooltip interpolating a name (e), by file::function."""
    found: Counter = Counter()
    for p in sorted(_UI.rglob("*.py")):
        if p.name == "plain.py":
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        owner = pydefs.owners(tree)
        rel = p.relative_to(_UI).as_posix()
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            labels = {t.attr for n in ast.walk(cls) if isinstance(n, ast.Assign)
                      and isinstance(n.value, ast.Call)
                      and getattr(n.value.func, "id", getattr(n.value.func, "attr", "")) == "QLabel"
                      for t in n.targets if isinstance(t, ast.Attribute)}
            for n in ast.walk(cls):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "setText" and isinstance(n.func.value, ast.Attribute)
                        and n.func.value.attr in labels and n.args
                        and not isinstance(n.args[0], ast.Constant)):
                    found[f"{rel}::{owner[id(n)]}"] += 1
        seen: set = set()
        for fn in ast.walk(tree):            # (d) setText on a QMessageBox built here
            boxes = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign)
                     and isinstance(n.value, ast.Call)
                     and getattr(n.value.func, "id", "") == "QMessageBox"
                     for t in n.targets if isinstance(t, ast.Name)}
            for n in ast.walk(fn) if boxes and isinstance(fn, ast.FunctionDef) else ():
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "setText" and getattr(n.func.value, "id", "") in boxes
                        and n.args and not _plain(n.args[0]) and id(n) not in seen):
                    seen.add(id(n))
                    found[f"{rel}::{owner[id(n)]}"] += 1
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            if (isinstance(n.func, ast.Attribute) and n.func.attr == "setToolTip" and n.args
                    and _names_a_name(n.args[0])):          # (e) a tooltip naming a name
                found[f"{rel}::{owner[id(n)]}"] += 1
            static = (isinstance(n.func, ast.Attribute) and n.func.attr in _ICONS
                      and getattr(n.func.value, "id", "") == "QMessageBox" and len(n.args) >= 3
                      and not isinstance(n.args[2], ast.Constant))
            label = (getattr(n.func, "id", "") == "QLabel" and n.args
                     and not isinstance(n.args[0], ast.Constant))
            if static or label:
                found[f"{rel}::{owner[id(n)]}"] += 1
    return found


# Rich by design, by file::function: each value interpolated into markup is escaped
# (`test_rich_sites_escape_what_they_interpolate`).
_RICH = {
    "open_capture_dialog.py::OpenCaptureDialog.__init__": 2,
    "register_history_dialog.py::RegisterHistoryDialog.set_events": 1,
    "regmap_import_dialog.py::RegisterMapImportDialog._reimport": 1,
    "regmap_import_dialog.py::RegisterMapImportDialog._show": 1,
    "timing_view.py::TimingView._render_binding": 1,
    "main_window.py::MainWindow._info_box": 1,
}


def test_no_markup_paths():
    found = _sites()
    rich = Counter({k: found.pop(k) for k in list(found) if k in _RICH})
    assert rich == Counter(_RICH)
    assert found == Counter(), sorted(found)


def _unescaped(fn) -> list:
    """The lines of `fn` where a value interpolated into markup (an f-string holding a tag) is
    not html.escape(...), a colour's .name(), or a fragment the function built itself."""
    local = {t.id for a in ast.walk(fn) if isinstance(a, ast.Assign)
             for t in a.targets if isinstance(t, ast.Name)}
    markup = [j for j in ast.walk(fn) if isinstance(j, ast.JoinedStr)
              and any(isinstance(c, ast.Constant) and re.search(r"<[A-Za-z/]", str(c.value))
                      for c in j.values)]
    bad = []
    for v in (n for j in markup for n in j.values if isinstance(n, ast.FormattedValue)):
        ok = (isinstance(v.value, ast.Call)
              and getattr(v.value.func, "attr", getattr(v.value.func, "id", ""))
              in ("escape", "name")) or (isinstance(v.value, ast.Name)
                                         and v.value.id in local)
        if not ok:
            bad.append(f"{fn.name}:{v.lineno}")
    return bad


def test_info_box_escapes_what_it_interpolates():
    """The Keyboard Shortcuts and Timeline Marks boxes are rich by design: each function that
    calls `_info_box` escapes what it interpolates into markup."""
    tree = ast.parse((_UI / "main_window.py").read_text(encoding="utf-8"))
    callers = [fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
               and fn.name != "_info_box"
               and any(isinstance(c, ast.Call) and getattr(c.func, "attr", "") == "_info_box"
                       for c in ast.walk(fn))]
    assert callers and [b for fn in callers for b in _unescaped(fn)] == []


@pytest.mark.parametrize("site", sorted(_RICH))
def test_rich_sites_escape_what_they_interpolate(site):
    rel, qual = site.split("::")
    tree = ast.parse((_UI / rel).read_text(encoding="utf-8"))
    fn = next(d.node for d in pydefs.defs(tree) if d.qual == qual)
    assert _unescaped(fn) == []


@pytest.mark.parametrize("icon", sorted(_ICONS))
@pytest.mark.parametrize("text", ["<b>Mic</b> failed", "a < b\nand c", "Mic <L>", "x &amp; y"])
def test_a_message_shows_its_text_as_typed(monkeypatch, icon, text):
    """plain's message boxes hand Qt text it draws character for character, and leave text
    Qt reads as plain unchanged."""
    from PySide6.QtGui import Qt, QTextDocument
    from PySide6.QtWidgets import QMessageBox

    from swi3s_studio.ui import plain
    seen = []
    monkeypatch.setattr(QMessageBox, icon, lambda _p, _t, shown, *_a: seen.append(shown))
    getattr(plain, icon)(None, "Title", text)
    if not Qt.mightBeRichText(text):
        assert seen == [text]
    else:
        doc = QTextDocument()
        doc.setHtml(seen[0])
        assert doc.toPlainText() == text


@pytest.mark.parametrize("name", ["<b>Mic</b>", "<i>x</i>", "a&amp;b"])
def test_name_plain_text(monkeypatch, name):
    """A Link named with markup is shown as typed in the status bar, Set Time Offset and its
    timeline label's tooltip."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QLabel
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    win._links[1].name = name
    win.switch_link(1)
    seen = []
    monkeypatch.setattr(QDialog, "exec", lambda dlg: seen.extend(
        (lb.text(), lb.textFormat()) for lb in dlg.findChildren(QLabel)) or 0)
    win.set_link_offset_dialog()
    assert any(name in t and f == Qt.PlainText for t, f in seen), seen
    win._status.setText(f"Renamed to {name}")
    assert win._status.textFormat() == Qt.PlainText
    from PySide6.QtWidgets import QWidget
    win._sync_timeline_rows()                 # the timeline labels show the new name
    tips = [w.toolTip() for w in win.findChildren(QWidget) if "show this Link" in w.toolTip()]
    from PySide6 import QtGui
    shown = [_shown(t) if QtGui.Qt.mightBeRichText(t) else t for t in tips]   # as Qt reads it
    assert any(t.startswith(f"{name}: click") for t in shown), shown


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("name", ["L&R mics", "Amp <left>", "Mic  2"])
def test_a_link_band_label_shows_its_name_as_typed(name, active):
    """The timeline band label is plain text: a name with markup characters or runs of
    spaces draws as typed, in a bold font for the Link on screen."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.main_window import _LinkBandLabel
    QApplication.instance() or QApplication([])
    band = _LinkBandLabel()
    band.set_link(name, active)
    assert (band.text(), band.textFormat(), band.font().bold()) == (
        name, Qt.PlainText, active)
    band.set_link(name, not active)
    assert band.font().bold() == (not active)


def _shown(tip: str) -> str:
    """Rich text as it draws."""
    from PySide6.QtGui import QTextDocument
    doc = QTextDocument()
    doc.setHtml(tip)
    return doc.toPlainText()
