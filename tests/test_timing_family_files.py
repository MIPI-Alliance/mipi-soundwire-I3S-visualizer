"""Family tests of the Timing readers: Diagram Settings files (`ui/diagram_style.py`), the stored
Diagram Settings (QSettings), Timing settings files (Open Timing Settings, a workspace's timing
document) and Example settings (Load Example), over `tests/hostile_values.py`.

- every leaf of each document × every hostile number (and every text leaf × every hostile text)
  reads without raising, with every note at most `NOTE_LIMIT` characters;
- a number past its field's range, however large (±inf and a 400- or 5000-digit integer
  included), reads as the range's end with a note; NaN, a flag, text or null is "not a number"
  and leaves the default;
- one bad stored entry leaves every other stored setting;
- a saved Specification value is compared with this version's table: a number outside half a
  displayed step of it differs, with one note, and anything else is noted as not a number;
- nesting of `untrusted.MAX_DEPTH` reads, one more is refused naming the file;
- a Diagram Settings file naming another format is refused; a later or non-whole version is
  read with the workspace's wording.
"""
from __future__ import annotations

import json
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hostile_values as hv
import pytest

from swi3s_studio import import_notes, untrusted

pytestmark = pytest.mark.gui

_PAST = {"1e400", "-1e400", "Infinity", "-Infinity", "400digits", "-400digits",
         "5000digits", "-5000digits", "4301digits", "-4301digits", "309ninesdigits",
         "-309ninesdigits", "310digits", "-310digits", "640digits", "641digits"}
_NOT_NUMBERS = {"true", "false", '"1"', '""', "null", "[]", "{}", "NaN"}


def _app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _read_style(text: str) -> tuple[dict, list[str]]:
    from swi3s_studio.ui import diagram_style as ds
    with import_notes.collect() as notes:
        prefs = ds.from_json(text, "style.json")
    return prefs, [n.message for n in notes]


_MARK = "\u0000leaf\u0000"


def _spliced(doc, keys: tuple, literal: str) -> str:
    """The JSON text of `doc` with the leaf at `keys` (a key may hold a dot) as `literal`."""
    copy = json.loads(json.dumps(doc))
    node = copy
    for k in keys[:-1]:
        node = node[k]
    node[keys[-1]] = _MARK
    return json.dumps(copy).replace(json.dumps(_MARK), literal)


def _short(notes):
    long = [n for n in notes if len(n) > hv.NOTE_LIMIT]
    assert not long, long[0][:200]


# --- Diagram Settings files -------------------------------------------------------------------
def _style_doc():
    from swi3s_studio.ui import diagram_style as ds
    return json.loads(ds.to_json({}))


@pytest.mark.parametrize("literal,name", hv.NUMBERS, ids=[n for _, n in hv.NUMBERS])
def test_every_numeric_diagram_setting_reads_any_number(literal, name):
    from swi3s_studio.ui import diagram_style as ds
    doc = _style_doc()
    for path, v0 in doc["values"].items():
        if isinstance(v0, str):
            continue
        prefs, notes = _read_style(_spliced(doc, ("values", path), literal))
        _short(notes)
        _dflt, _kind, lo, hi = ds.VALUES[path]
        got = prefs["values"].get(path, ds.default(path))
        if name in _NOT_NUMBERS:
            assert got == ds.default(path)
            assert any(path in n and "not a number" in n for n in notes), (path, notes)
        else:
            v = untrusted.loads(literal, source="x", max_chars=10 ** 6)[0]
            want = min(max(float(v), lo), hi)
            assert got == want, (path, name, got)
            outside = name in _PAST or float(v) != want
            assert any(path in n and "outside" in n for n in notes) == outside, (path, notes)


@pytest.mark.parametrize("literal,name", hv.NUMBERS + hv.TEXTS,
                         ids=[n for _, n in hv.NUMBERS + hv.TEXTS])
def test_every_text_diagram_setting_reads_any_value(literal, name):
    from swi3s_studio.ui import diagram_style as ds
    doc = _style_doc()
    paths = [("colors", mode, k) for mode, entries in doc["colors"].items() for k in entries]
    paths += [("values", k) for k, v in doc["values"].items() if isinstance(v, str)]
    value = untrusted.loads(literal, source="x", max_chars=10 ** 7)[0]
    for path in paths:
        prefs, notes = _read_style(_spliced(doc, path, literal))
        _short(notes)
        family = path[0] == "values" and ds.VALUES[path[1]][1] == "family"
        if family and isinstance(value, str) and len(value) <= ds.FAMILY_MAX:
            assert prefs["values"].get(path[1], "") == value and not notes
        else:
            assert any("default is kept" in n for n in notes), (path, notes)


def test_a_diagram_settings_file_names_its_format_and_version():
    doc = _style_doc()
    with pytest.raises(ValueError, match="not a diagram settings file"):
        _read_style(json.dumps({**doc, "format": "something else"}))
    _p, notes = _read_style(json.dumps({**doc, "version": 2}))
    assert notes == ["saved in format 2, newer than the 1 this version reads: what that "
                     "format adds is not restored"]
    _p, notes = _read_style(json.dumps({**doc, "version": "x"}))
    assert notes == ["the saved format version is not a whole number; the file is read as "
                     "the current format"]
    _p, notes = _read_style(json.dumps({k: v for k, v in doc.items() if k != "format"}))
    assert notes == []


def _nested(depth: int) -> str:
    doc = _style_doc()
    doc["values"]["x"] = "["
    return json.dumps(doc).replace('"["', "[" * (depth - 2) + "]" * (depth - 2))


@pytest.mark.parametrize("depth", [200, 201, 1000, 100000])
def test_a_diagram_settings_file_nested_past_the_limit_is_refused(depth):
    if depth <= untrusted.MAX_DEPTH:
        _p, notes = _read_style(_nested(depth))
        assert any("x" in n for n in notes)
    else:
        with pytest.raises(ValueError, match="style.json: .*nest"):
            _read_style(_nested(depth))


def test_import_diagram_settings_reports_what_it_refuses(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    _app()
    from swi3s_studio.ui import diagram_style as ds
    page = DiagramStylePage(ds.preferences())
    boxes: list = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: boxes.append(a[2]))
    for text in (_nested(1000), "1e400", json.dumps({"format": "other"})):
        path = tmp_path / "s.json"
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
        page._ask_import()
    assert len(boxes) == 3 and all("Import failed" in b for b in boxes), boxes


def test_one_bad_stored_entry_keeps_the_other_stored_settings(tmp_path, monkeypatch):
    from PySide6.QtCore import QSettings

    from swi3s_studio.ui import diagram_style as ds
    _app()
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmp_path))
    monkeypatch.setattr(ds, "QSettings", lambda: QSettings(str(tmp_path / "s.ini"),
                                                            QSettings.IniFormat))
    doc = {"colors": {}, "values": {"font.axis.size": 1.5, "axis.weight": "1e400"}}
    for bad in ("1e400", "-" + "9" * 5000, "NaN", '"x"', "null"):
        text = json.dumps(doc).replace('"1e400"', bad)
        ds.QSettings().setValue(ds.STYLE_KEY, text)
        ds.reset_cache()
        try:
            assert ds.value("font.axis.size") == 1.5, bad
        finally:
            ds.reset_cache()
    ds.QSettings().setValue(ds.STYLE_KEY, "[" * 1000)
    assert ds.value("font.axis.size") == ds.default("font.axis.size")
    ds.reset_cache()


# --- Timing settings and Example settings -----------------------------------------------------
@pytest.fixture(scope="module")
def page():
    _app()
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv.flush_recompute()
    return tv


def _restore(tv, text: str) -> list[str]:
    """The notes of restoring the Timing settings `text` as Open Timing Settings and a
    workspace read it."""
    d, _ = untrusted.loads(text, source="t.json", max_chars=10 ** 7)
    with import_notes.collect() as notes:
        tv.set_from_dict(d, source="t.json")
    return [n.message for n in notes]


def _box_range(tv, key):
    side, name, end = key.split("::")
    box = (tv._min if end == "min" else tv._max)[(side, name)]
    return box, box.minimum(), box.maximum()


@pytest.mark.parametrize("literal,name", hv.NUMBERS, ids=[n for _, n in hv.NUMBERS])
def test_every_example_number_in_a_timing_file_reads_any_number(page, literal, name):
    tv = page
    tv._reset_to_defaults()
    tv.flush_recompute()
    doc = tv.to_dict()
    keys = [k for k in hv.numeric_leaves(doc) if k.startswith("proposed::")
            and k.endswith(("::min", "::max"))]
    notes = _restore(tv, hv.splice_all(doc, keys, literal))
    _short(notes)
    assert tv._status.text() == "" and not tv._loading
    if name in _NOT_NUMBERS:
        assert any("not numbers" in n for n in notes), notes
    elif name in _PAST:
        assert any(f"{len(keys)} value(s) outside their field's range" in n
                   for n in notes), notes
        for k in keys:
            box, lo, hi = _box_range(tv, k)
            assert box.value() == pytest.approx(hi if not literal.startswith("-") else lo), k


def _spec_rows(tv):
    """(key, table value, half step) of every Specification number: the rows whose table
    value is a box's range end, and two others."""
    from swi3s_studio.ui.timing_view import _decimals_for, _side_rows
    ends, inner = [], []
    for row in _side_rows("spec"):
        h = 0.5 * 10 ** -_decimals_for(row)
        for end, boxes in (("min", tv._min), ("max", tv._max)):
            box = boxes[("spec", row.name)]
            t = box.value()
            (ends if t in (box.minimum(), box.maximum()) else inner).append(
                (f"spec::{row.name}::{end}", t, h))
    return ends + inner[:2]


def test_a_saved_specification_value_is_compared_with_the_table(page):
    tv = page
    tv._reset_to_defaults()
    tv.flush_recompute()
    doc = tv.to_dict()
    rows = _spec_rows(tv)
    assert len(rows) >= 12
    for key, t, h in rows:
        for literal, differs in ((repr(t), False), (repr(t + 2 * h), True),
                                 (repr(t - 2 * h), True), ("-1e300", True), ("-1e400", True),
                                 ("-1" + "0" * 400, True), ("1e400", True),
                                 ("NaN", None), ('"x"', None)):
            notes = _restore(tv, hv.splice(doc, key, literal))
            _short(notes)
            said = [n for n in notes if "Specification value(s) differ" in n]
            if differs is None:
                assert not said and any(key in n and "not numbers" in n for n in notes), (
                    key, literal, notes)
            else:
                assert bool(said) == differs and (not said or key in said[0]), (
                    key, literal, notes)


def test_a_timing_file_nested_past_the_limit_is_refused(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from swi3s_studio.ui.timing_view import TimingView
    _app()
    tv = TimingView()
    boxes: list = []
    for kind in ("warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: boxes.append(a[2]))
    for depth in (200, 201, 100000):
        path = tmp_path / "e.json"
        path.write_text('{"x": ' + "[" * (depth - 1) + "]" * (depth - 1) + "}",
                        encoding="utf-8")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
        tv._load_proposed()
    assert len(boxes) == 2 and all("e.json" in b and "nest" in b for b in boxes), boxes


@pytest.mark.parametrize("literal,name", hv.NUMBERS, ids=[n for _, n in hv.NUMBERS])
def test_every_example_settings_number_reads_any_number(tmp_path, monkeypatch, page,
                                                        literal, name):
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    tv = page
    boxes: list = []
    for kind in ("warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: boxes.append(a[2]))
    shown: list = []
    monkeypatch.setattr(type(tv), "window", lambda self: type("W", (), {
        "show_import_warnings": lambda _s, notes, src: shown.extend(notes)})())
    payload = tv._serialize_side("proposed")
    paths = hv.numeric_leaves(payload)
    path = tmp_path / "e.json"
    path.write_text(hv.splice_all(payload, paths, literal), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    tv._load_proposed()
    assert not boxes, boxes
    _short([n.message for n in shown])
    assert tv._status.text() == ""


def test_open_timing_settings_reads_a_number_past_float_range(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    boxes: list = []
    for kind in ("warning", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: boxes.append(a[2]))
    doc = win._timing_page.to_dict()
    key = "proposed::Per_t_DD::max"
    # The last text nests past the JSON parser's own depth on every supported Python.
    for literal in ("1" + "0" * 400, "-" + "9" * 5000, "1e400", "[" * 1_000_000):
        path = tmp_path / "t.json"
        text = hv.splice(doc, key, literal) if literal[0] != "[" else literal
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
        win.open_timing_settings()
        if literal[0] == "[":
            assert len(boxes) == 1 and "nest" in boxes[0], boxes
        else:
            assert not boxes, boxes
            tv = win._timing_page
            box = tv._max[("proposed", "Per_t_DD")]
            end = box.maximum() if literal[0] != "-" else box.minimum()
            # A value read as the lower end below the minimum is then exchanged with it.
            assert end in (box.value(), tv._min[("proposed", "Per_t_DD")].value())


_SMALL_TEXTS = [(t, n) for t, n in hv.TEXTS if len(t) < 10 ** 4]   # at every leaf at once


@pytest.mark.parametrize("literal,name", hv.NUMBERS + _SMALL_TEXTS,
                         ids=[n for _, n in hv.NUMBERS + _SMALL_TEXTS])
def test_every_leaf_of_a_timing_file_reads_any_value(page, literal, name):
    """Every leaf of a Timing settings file at once, numbers, flags and choices alike."""
    tv = page
    tv._reset_to_defaults()
    tv.flush_recompute()
    doc = tv.to_dict()
    paths = [p for p, _v in hv.leaves(doc)]
    notes = _restore(tv, json.dumps({k: _MARK for k in paths}).replace(json.dumps(_MARK),
                                                                       literal))
    _short(notes)
    assert tv._status.text() == "" and not tv._loading


# --- writing a Diagram Settings file ----------------------------------------------------------
@pytest.mark.parametrize("exists", [True, False], ids=["existing", "new"])
@pytest.mark.parametrize("kind", ["normal", "refuses", "too_long"])
@pytest.mark.parametrize("fault", ["efbig", "builder", "interrupt", "none"])
def test_export_diagram_settings_keeps_the_file_it_replaces(tmp_path, monkeypatch, exists,
                                                             kind, fault):
    """Export Diagram Settings leaves the target holding its old content or the complete new
    one, and no other file; a failure is shown in a message naming the file."""
    import fault_fs
    if fault == "efbig" and sys.platform == "win32":
        pytest.skip("RLIMIT_FSIZE is POSIX")
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    _app()
    page = DiagramStylePage(ds.preferences())
    path = tmp_path / "style.json"
    if exists:
        path.write_bytes(fault_fs.OLD)
    full = ds.to_json(ds.preferences())
    if fault == "builder":
        monkeypatch.setattr(ds, "to_json", lambda prefs: (_ for _ in ()).throw(
            ValueError("the settings could not be written")))
    elif fault == "interrupt":
        monkeypatch.setattr(ds, "to_json", lambda prefs: (_ for _ in ()).throw(
            KeyboardInterrupt()))
    fault_fs.folder(monkeypatch, kind)
    boxes: list = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: boxes.append(a[2]))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    ctx = fault_fs.size_limit(1024) if fault == "efbig" else fault_fs.contextlib.nullcontext()
    raised = None
    with ctx:
        try:
            page._ask_export()
        except KeyboardInterrupt as e:
            raised = e
    got = path.read_bytes() if path.exists() else None
    assert got in ((fault_fs.OLD if exists else None), full.encode("utf-8")), (got or b"")[:40]
    assert fault_fs.leftovers(str(tmp_path), {"style.json"}) == []
    if fault == "interrupt":
        assert raised is not None and not boxes
    elif got != full.encode("utf-8"):
        assert len(boxes) == 1 and "style.json" in boxes[0], boxes
    else:
        assert not boxes


def test_export_diagram_settings_writes_lf_line_ends_on_every_platform(tmp_path, monkeypatch):
    """Export Diagram Settings writes each line end as LF, whatever line end a text file
    written with the platform's default gets (here CRLF, as on Windows): the file's bytes are
    the settings' text in UTF-8, the same on every platform."""
    from swi3s_studio import fsutil
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    _app()
    real = fsutil._file_object
    monkeypatch.setattr(fsutil, "_file_object", lambda fd, mode, where, kw: real(
        fd, mode, where, {"newline": "\r\n", **kw}))
    page = DiagramStylePage(ds.preferences())
    path = tmp_path / "style.json"
    page.export_settings(str(path))
    got = path.read_bytes()
    assert b"\n" in got and b"\r\n" not in got
    assert got == ds.to_json(page.preferences()).encode("utf-8")


# --- export names and folders -----------------------------------------------------------------
_FILTERS = ["PNG, 2× scale (*.png)", "PNG, 1× scale (*.png)", "PNG, 3× scale (*.png)",
            "PNG, 4× scale (*.png)", "SVG (*.svg)", "PDF (*.pdf)"]
_TYPED = ([f"d.{x}" for f in ("png", "svg", "pdf") for x in (f, f.upper(), f.title())]
          + ["d", "d.jpg", "d.tar.gz", "run 1.5"])


@pytest.fixture(scope="module")
def drawn_page():
    _app()
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv.flush_recompute()
    return tv


@pytest.mark.parametrize("chosen", _FILTERS)
def test_a_typed_extension_picks_the_export_format(drawn_page, tmp_path, monkeypatch, chosen):
    """A png, svg or pdf typed in the name, in any case, picks the format (a PNG at the chosen
    filter's scale where that is a PNG filter, else 2×) and the file keeps the name; any other
    name takes the chosen filter's format and extension."""
    from PySide6.QtWidgets import QFileDialog

    from swi3s_studio.ui import timing_view
    tv = drawn_page
    written: list = []
    monkeypatch.setattr(timing_view, "write_whole", lambda p, w, **k: written.append(p))
    monkeypatch.setattr(tv._diagram, "export", lambda fmt, scale, light: (
        written.append((fmt, scale)) or b""))
    want_fmt = chosen.split()[0].rstrip(",").lower()
    want_scale = float(chosen.split()[1].rstrip("×")) if want_fmt == "png" else 1.0
    bad = []
    for typed in _TYPED:
        path = str(tmp_path / typed)
        written.clear()
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (path, chosen))
        tv.export_diagram()
        ext = typed.rpartition(".")[2].lower() if "." in typed else ""
        if ext in ("png", "svg", "pdf"):
            scale = (want_scale if ext == want_fmt else 2.0) if ext == "png" else 1.0
            want = [(ext, scale), path]
        else:
            want = [(want_fmt, want_scale), path + "." + want_fmt]
        if written != want:
            bad.append((typed, written, want))
    assert not bad, bad


def _dialogs(win_or_tv):
    """(name, the dialog function it calls, run) for every Timing dialog the page owns."""
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    tv = win_or_tv
    page = DiagramStylePage(ds.preferences())
    return [("Export Diagram", "getSaveFileName", tv.export_diagram),
            ("Export Results", "getSaveFileName", tv.export_results),
            ("Save Example", "getSaveFileName", tv._save_proposed),
            ("Load Example", "getOpenFileName", tv._load_proposed),
            ("Export Diagram Settings", "getSaveFileName", page._ask_export),
            ("Import Diagram Settings", "getOpenFileName", page._ask_import)]


def test_every_timing_dialog_starts_in_and_remembers_the_timing_folder(drawn_page, tmp_path,
                                                                       monkeypatch):
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QFileDialog, QMessageBox
    tv = drawn_page
    for kind in ("critical", "warning", "information"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    bad = []
    for name, fn, run in _dialogs(tv):
        start, chosen = tmp_path / f"start {name}", tmp_path / f"chosen {name}"
        start.mkdir()
        chosen.mkdir()
        QSettings().setValue("capture/last_dir_timing", str(start))
        seen: list = []

        def dialog(parent, title, where="", *a, **k):
            seen.append(where)
            return str(chosen / "f.json"), ""
        monkeypatch.setattr(QFileDialog, fn, dialog)
        (chosen / "f.json").write_text("{}", encoding="utf-8")
        run()
        if not seen or not os.path.normpath(seen[0]).startswith(os.path.normpath(str(start))):
            bad.append(f"{name} started in {seen[:1]}")
        if QSettings().value("capture/last_dir_timing", "", type=str) != str(chosen):
            bad.append(f"{name} did not remember {chosen.name}")
    assert not bad, bad


def test_a_diagram_settings_file_in_another_encoding_reads_with_a_note(tmp_path):
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    _app()
    page = DiagramStylePage(ds.preferences())
    doc = _style_doc()
    doc["values"]["font.axis.family"] = "Café"
    path = tmp_path / "s.json"
    path.write_bytes(json.dumps(doc, ensure_ascii=False).encode("cp1252"))
    notes = [n.message for n in page.import_settings(str(path))]
    assert notes == ["the file is not UTF-8: read as cp1252"], notes
    path.write_bytes(b" " * (1 << 20) + b"{}")
    with pytest.raises(ValueError, match="too large for Diagram Settings"):
        page.import_settings(str(path))


def test_inputs_the_model_refuses_show_no_margins(monkeypatch, page):
    """A column whose inputs the model refuses while they are read shows its refusal at once,
    and the copied summary says there are no margins."""
    from swi3s_studio.ui import timing_view
    tv = page
    tv._reset_to_defaults()
    tv.flush_recompute()

    def refused(*a, **k):
        raise ValueError("the duty floor duty_min is 0")
    monkeypatch.setattr(timing_view, "apply_row_picks", refused)
    tv._fclk.setValue(tv._fclk.value() + 0.1)
    tv._recompute()
    assert "duty_min is 0" in tv._ceiling_label.text()
    assert "⚠ No margins." in tv.summary_text()


@pytest.mark.parametrize("kind", __import__("fault_fs").READ_FAULTS)
def test_every_timing_reader_reports_a_file_it_cannot_read(tmp_path, monkeypatch, page, kind):
    """Load Example and Import Diagram Settings, given a path that cannot be read, show one
    message and change nothing."""
    import fault_fs
    from PySide6.QtWidgets import QFileDialog, QMessageBox

    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.diagram_style_page import DiagramStylePage
    if os.name == "nt" and kind in ("no_permission", "dangling_link", "link_loop"):
        pytest.skip("POSIX file modes and symlinks")
    path, _err, _no = fault_fs.unreadable(kind, tmp_path)
    boxes: list = []
    for box in ("critical", "warning"):
        monkeypatch.setattr(QMessageBox, box, lambda *a, **k: boxes.append(a[2]))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (path, ""))
    before = page.to_dict()
    page._load_proposed()
    assert page.to_dict() == before
    style = DiagramStylePage(ds.preferences())
    style._ask_import()
    assert len(boxes) == 2 and all("failed" in b for b in boxes), boxes
