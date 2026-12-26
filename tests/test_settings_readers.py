"""Every reader of a settings file the user hands over opens a file holding an integer of more
digits than the interpreter converts at a numeric leaf: the leaf is left out or read with a
note, and the rest reads. The readers that refuse such a file are the hand-off ledger's."""
from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hostile_values as hv
import pytest
from handoff_ledger import assert_matches

pytestmark = pytest.mark.gui

_LONG = [(t, n) for t, n in hv.NUMBERS if n in ("4301digits", "5000digits", "-5000digits")]
_ROOT = Path(__file__).resolve().parent


_MARK = "\u0000long integer\u0000"


def _with_long(doc, literal: str) -> str:
    """The JSON text of `doc` with `literal` at its first numeric leaf (its format version
    aside), put in as text so the integer never goes through json."""
    def walk(node, top=True):
        items = node.items() if isinstance(node, dict) else enumerate(node) \
            if isinstance(node, list) else ()
        for k, v in items:
            if isinstance(v, (int, float)) and not isinstance(v, bool) \
                    and not (top and k == "version"):
                node[k] = _MARK
                return True
            if walk(v, False):
                return True
        return False
    doc = json.loads(json.dumps(doc))
    assert walk(doc), "no numeric leaf"
    return json.dumps(doc).replace(json.dumps(_MARK), literal)


def _regmap(tmp_path, literal):
    from swi3s_studio.model.regmap_import import PeripheralRegisterMap
    doc = {"_meta": {"name": "Amp"}, "registers": [
        {"name": "GAIN", "address": "0x40", "reset": 0, "access": "RW", "fields": []},
        {"name": "VOL", "address": "0x41", "reset": "0x01", "access": "RW", "fields": []}]}
    PeripheralRegisterMap.from_json(_with_long(doc, literal), "amp.json")


def _diagram_style(tmp_path, literal):
    from swi3s_studio.ui import diagram_style
    doc = json.loads(diagram_style.to_json({}))
    diagram_style.from_json(_with_long(doc, literal), "style.json")


def _bus_model(tmp_path, literal):
    from swi3s_studio.swviz.io.json_handler import JSONHandler
    src = _ROOT / "visualizer" / "golden_json" / "directed_tests" / "pcm_1.json"
    doc = json.loads(src.read_text(encoding="utf-8"))
    path = tmp_path / "bus.json"
    path.write_text(_with_long(doc, literal), encoding="utf-8")
    JSONHandler.load_bus_model(str(path))


def _gui_route(tmp_path, literal, monkeypatch, *, payload, run, title):
    """Run a window route that opens `payload` with `literal` at its first numeric leaf;
    raise the text of any box it shows."""
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    path = tmp_path / "settings.json"
    path.write_text(_with_long(payload, literal), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    boxes: list = []
    for kind in ("warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: boxes.append(a[2]))
    run()
    if boxes:
        raise ValueError(f"{title}: {boxes[0]}")


def _open_timing_settings(tmp_path, literal, monkeypatch):
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    _gui_route(tmp_path, literal, monkeypatch, payload=win._timing_page.to_dict(),
               run=win.open_timing_settings, title="Open timing settings")


def _load_example(tmp_path, literal, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.timing_view import TimingView
    _app = QApplication.instance() or QApplication([])
    view = TimingView()
    _gui_route(tmp_path, literal, monkeypatch, payload=view._serialize_side("proposed"),
               run=view._load_proposed, title="Load Example Settings")


_READERS = {
    "model/regmap_import.py::PeripheralRegisterMap.from_json": _regmap,
    "ui/diagram_style.py::from_json": _diagram_style,
    "swviz/io/json_handler.py::JSONHandler.load_bus_model": _bus_model,
    "ui/main_window.py::open_timing_settings": _open_timing_settings,
    "ui/timing_view.py::_load_proposed": _load_example,
}


def test_every_settings_reader_opens_a_long_integer(tmp_path, monkeypatch):
    """Each reader × an integer of 4,301 or 5,000 digits, either sign, at its first numeric
    leaf: the file opens, or is refused for that value naming it as outside its field (a
    number past float range reads as infinite); the readers that refuse it for its digits,
    or overflow on it, equal the hand-off ledger's."""
    seen = set()
    for name, read in _READERS.items():
        for literal, value in _LONG:
            args = (tmp_path, literal, monkeypatch)[:read.__code__.co_argcount]
            try:
                read(*args)
            except OverflowError:
                seen.add(name)
                break
            except ValueError as e:
                if "inf" in str(e) and "digits" not in str(e):
                    continue
                assert "digits" in str(e), f"{name} × {value}: {e}"
                seen.add(name)
                break
    assert_matches("test_every_settings_reader_opens_a_long_integer", seen)
