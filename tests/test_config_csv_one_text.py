"""Every reader of a config CSV reads one text: the file's bytes become text once
(`visualizer_csv.current_text`, by `untrusted.decode_text`), and Bus Config, the decode, the
expected registers, the import warnings, the column count, the Import Visualizer CSV
dialog and the capture probe (which refuse a file that is not a config, or is one) all read
that text. The core is handed text only.

The oracle is the same config written as UTF-8: each encoding of it reads the same values
and the same notes in every reader, plus one note naming an encoding that is not UTF-8.
"""
import codecs
import types

import pytest
import swi3score

from swi3s_studio import api, import_notes
from swi3s_studio.config_csv_import import ConfigCsvImporter
from swi3s_studio.ingest import visualizer_csv
from swi3s_studio.model.bus_config import BusConfig, Device, Manager


def _config(name: str, description: str) -> str:
    cfg = BusConfig(description=description)
    for i in (0, 1):
        dp = cfg.dataports[i]
        dp.enabled, dp.enable_ch, dp.sample_size, dp.horizontal_start = True, 1, 7, 2 + 8 * i
        dp.horizontal_count, dp.device = 7, Device(i)
    cfg.dataports[0].name = name
    rows = cfg.to_csv().split("\r\n")
    # A non-ASCII white space next to a value: the cell reads as the value.
    return "\r\n".join(r.replace("SampleSize_REG,7,", "SampleSize_REG,7\u00a0,", 1)
                       for r in rows)


# Each encoding with a text it can hold: (text, bytes, the encoding a note names or None).
_UNICODE = _config("Café €", "Gerät “q”")
ENCODINGS = {
    "utf-8": (_UNICODE, _UNICODE.encode("utf-8"), None),
    "utf-8-bom": (_UNICODE, codecs.BOM_UTF8 + _UNICODE.encode("utf-8"), None),
    "utf-16-le-bom": (_UNICODE, codecs.BOM_UTF16_LE + _UNICODE.encode("utf-16-le"), None),
    "utf-16-be-bom": (_UNICODE, codecs.BOM_UTF16_BE + _UNICODE.encode("utf-16-be"), None),
    "utf-32-le-bom": (_UNICODE, codecs.BOM_UTF32_LE + _UNICODE.encode("utf-32-le"), None),
    "utf-32-be-bom": (_UNICODE, codecs.BOM_UTF32_BE + _UNICODE.encode("utf-32-be"), None),
    "cp1252": (_UNICODE, _UNICODE.encode("cp1252"), "cp1252"),
    "latin-1": (_config("A\x81B é", "x\x9dy ä"),
                _config("A\x81B é", "x\x9dy ä").encode("latin-1"), "latin-1"),
}


def _bus(cfg: BusConfig) -> dict:
    def device(ref):
        if isinstance(ref, Manager):
            return -1
        return ref.number if isinstance(ref, Device) else 0      # the core reads Unset as 0
    return {"description": cfg.description, "columns": cfg.num_columns + 1,
            "ports": [(dp.name, dp.enabled, dp.sample_size, device(dp.device))
                      for dp in cfg.dataports[:3]]}


def _fields(text: str) -> dict:
    return _fields_of(swi3score.read_config(text).fields)


def _fields_of(got: dict) -> dict:
    return {"description": got["description"], "columns": got["num_columns"] + 1,
            "ports": [(d["name"] if d["name"] != f"DP{i}" else "", d["enabled"],
                       d["sample_size"], d["device_number"])
                      for i, d in enumerate(got["dataports"][:3])]}


def _bus_config(path):
    return _bus(BusConfig.from_csv(path))


def _decode(path, monkeypatch):
    seen = []
    real = swi3score.Decoder

    def decoder(source, settings):
        seen.append(settings)
        return real(source, settings)
    monkeypatch.setattr(swi3score, "Decoder", decoder)
    api.decode(swi3score.MemorySampleSource(swi3score.make_demo_levels(4), 98_304_000, 4),
               starts_at_cold_start=True, config_csv=path)
    [settings] = seen
    return _fields(settings.config_text)


def _registers(path):
    session = types.SimpleNamespace(_config_text=visualizer_csv.config_csv_text(path))
    ConfigCsvImporter(session).reload_seed()
    return session._csv_snap


def _warnings(path):
    return visualizer_csv.config_csv_text(path) and None


def _column_count(path):
    return ConfigCsvImporter.column_count(visualizer_csv.config_csv_text(path))


def _probe(path):
    from swi3s_studio.ingest import probe
    with pytest.raises(ValueError) as refused:
        probe.probe([path])
    return str(refused.value)


_WINDOW: list = []


def _dialog(path, monkeypatch):
    """Decode ▸ Import Visualizer CSV, comparing the file: the text the compare reads, or
    the warning that refuses the file; the notes it shows are reported again here."""
    from PySide6.QtWidgets import QApplication, QMessageBox
    from shiboken6 import isValid

    from swi3s_studio.ui import open_config_dialog
    from swi3s_studio.ui.main_window import MainWindow
    QApplication.instance() or QApplication([])
    if not (_WINDOW and isValid(_WINDOW[0])):     # one window per test: closed after each
        _WINDOW[:] = [MainWindow()]
        _WINDOW[0].load_demo()
    win, seen = _WINDOW[0], []

    class Dialog:
        use_authoring, do_update, do_compare = False, False, True

        def __init__(self, *_a, **_k):
            self.path = path

        def exec(self):
            return 1
    monkeypatch.setattr(open_config_dialog, "OpenVisualizerConfigDialog", Dialog)
    monkeypatch.setattr(win, "_run_compare", lambda text: seen.append(_fields(text)))
    monkeypatch.setattr(win, "show_import_warnings", lambda notes, *_a: [
        import_notes.warn(n.source, n.message) for n in notes])
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _t, text: seen.append(text))
    win.open_visualizer_config()
    monkeypatch.undo()
    return seen


READERS = {"bus_config": _bus_config, "decode": _decode, "registers": _registers,
           "warnings": _warnings, "column_count": _column_count,
           "dialog": _dialog, "probe": _probe}


def _read(reader, path, monkeypatch):
    fn = READERS[reader]
    with import_notes.collect() as notes:
        got = fn(path, monkeypatch) if reader in ("decode", "dialog") else fn(path)
    return got, sorted(n.message for n in notes)


@pytest.mark.parametrize("reader", [pytest.param(r, marks=pytest.mark.gui) if r == "dialog"
                                    else r for r in sorted(READERS)])
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
def test_one_text_for_every_reader(tmp_path, monkeypatch, encoding, reader):
    text, raw, named = ENCODINGS[encoding]
    path = str(tmp_path / "cfg.csv")
    ref = str(tmp_path / "ref.csv")
    with open(ref, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    with open(path, "wb") as f:
        f.write(raw)
    got, notes = _read(reader, path, monkeypatch)
    want, want_notes = _read(reader, ref, monkeypatch)
    assert got == want
    encoding_notes = [n for n in notes if "not UTF-8" in n]
    # The probe refuses a config before reading it, so it gives no notes.
    assert encoding_notes == ([f"the file is not UTF-8: read as {named}"]
                              if named and reader != "probe" else [])
    assert [n for n in notes if n not in encoding_notes] == want_notes
    if reader == "dialog":
        assert got == [_fields(text)]         # the compare reads the file; nothing refuses it
    if reader == "probe":
        assert got.startswith("This looks like a Visualizer config CSV")
    if reader in ("bus_config", "decode"):
        # The value readers read the values the text holds.
        assert got == _fields(text)
        assert got["ports"][0][0] == text.split("Name,")[1].split(",")[0]


@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
def test_every_reader_reports_the_same_notes(tmp_path, encoding):
    """Bus Config and the decode's read report one list of notes for one file."""
    _text, raw, _named = ENCODINGS[encoding]
    path = tmp_path / "cfg.csv"
    path.write_bytes(raw.replace(b"NumColumns_REG,15", b"NumColumns_REG,99")
                     if not encoding.startswith("utf-16") else raw)
    with import_notes.collect() as panel:
        BusConfig.from_csv(str(path))
    with import_notes.collect() as decode:
        visualizer_csv.config_csv_text(str(path))
    assert sorted(n.message for n in panel) == sorted(n.message for n in decode)


# A repeated row: a full first copy, then the last copy short, blank or unreadable.
_REPEATED = {"DeviceNumber_REG": "5", "SampleSize_REG": "3", "Name": "Early",
             "DisplayFields": "s", "Enabled": "False"}
_LAST = {"short": ",9", "blank": "", "unreadable": ",abc,abc,abc"}


def _without_row(text: str, key: str) -> str:
    return "\r\n".join(r for r in text.split("\r\n") if not r.startswith(key + ","))


@pytest.mark.parametrize("last", sorted(_LAST))
@pytest.mark.parametrize("key", sorted(_REPEATED))
def test_the_last_copy_of_a_repeated_row_supplies_every_cell(tmp_path, monkeypatch, key, last):
    """The oracle is the file with the last copy alone: every reader reads its values, and
    its notes plus one saying the row appears twice."""
    full = ",".join([key] + [_REPEATED[key]] * 12)
    base = _without_row(_UNICODE, key)
    repeated = tmp_path / "rep.csv"
    alone = tmp_path / "alone.csv"
    repeated.write_text(base + full + "\r\n" + key + _LAST[last] + "\r\n", encoding="utf-8")
    alone.write_text(base + key + _LAST[last] + "\r\n", encoding="utf-8")
    for reader in ("bus_config", "decode"):
        got, notes = _read(reader, str(repeated), monkeypatch)
        want, want_notes = _read(reader, str(alone), monkeypatch)
        assert got == want, reader
        assert notes == sorted(want_notes + [f"{key} appears 2 times; the last row is used."])


_SHORT = "AppVersion,Café €\r\nx\U0001d11e"


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32", "cp1252"])
def test_the_start_of_a_file_reads_as_the_whole_file_reads(encoding):
    """`decode_text(start, whole=False)` of every start holding the byte-order mark is the
    text of the characters it holds whole, short of a last byte that could begin one more."""
    from swi3s_studio.untrusted import decode_text
    text = _SHORT if encoding != "cp1252" else _SHORT[:-1]
    raw = text.encode(encoding)
    whole = decode_text(raw)[0]
    assert whole == text
    for n in range(4, len(raw) + 1):
        held = max(k for k in range(len(text) + 1) if len(text[:k].encode(encoding)) <= n)
        got = decode_text(raw[:n], whole=False)[0]
        # A last byte that could begin a UTF-8 character is left out, in any encoding.
        assert got == text[:held] or (encoding == "cp1252" and got == text[:held - 1]), n
    assert decode_text(raw, whole=False) == decode_text(raw)


def test_bytes_no_more_bytes_complete_read_as_the_whole_file_does():
    """Unless the bytes at the end could begin a character, a start reads as the whole
    file: an invalid byte inside it reads as Windows-1252."""
    from swi3s_studio.untrusted import decode_text
    raw = "AppVersion,é".encode("utf-8")[:-1] + b"x"
    assert decode_text(raw, whole=False) == decode_text(raw)
    assert decode_text(raw)[1] == ["the file is not UTF-8: read as cp1252"]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
@pytest.mark.parametrize("first", ["", "Foo_REG,1\r\n"])
def test_a_line_the_sniff_cuts_is_not_read(tmp_path, encoding, first):
    """`is_config_file` reads the whole lines of the file's first SNIFF_BYTES: a line the
    cut divides just after "_REG" does not make a config, a whole line before it does."""
    bom, width = len("".encode(encoding)), len("ab".encode(encoding)) - len("a".encode(encoding))
    ahead = bom + len(first) * width
    name = "y" * ((visualizer_csv.SNIFF_BYTES - ahead) // width - 4) + "_REG"
    assert ahead + len(name) * width == visualizer_csv.SNIFF_BYTES
    path = tmp_path / "cap.csv"
    path.write_bytes(f"{first}{name}X,1\r\nTime,ch0\r\n".encode(encoding))
    assert visualizer_csv.is_config_file(str(path)) is bool(first)


def test_the_sniff_refuses_a_path_that_is_not_a_file(tmp_path):
    with pytest.raises(ValueError, match="not a regular file"):
        visualizer_csv.is_config_file(str(tmp_path))


@pytest.mark.gui
def test_the_import_dialog_refuses_a_path_that_is_not_a_file(tmp_path, monkeypatch):
    [told] = _dialog(str(tmp_path), monkeypatch)
    assert told.startswith("Couldn't read that file: ") and "not a regular file" in told


@pytest.mark.parametrize("version", ["current", "v2.0"])
def test_displayfields_letters_it_does_not_read_are_noted_by_every_reader(tmp_path, version):
    """A DisplayFields cell holding a letter other than s, c and b gives one note, in Bus
    Config's read and in the decode's, for a current file and a v2.0 one."""
    rows = [r if not r.startswith("DisplayFields,") else "DisplayFields,xyz" + ",s" * 11
            for r in _UNICODE.split("\r\n")]
    if version == "v2.0":
        rows = [r for r in rows if not r.startswith("DataPortNumber,")]
    path = tmp_path / "cfg.csv"
    path.write_text("\r\n".join(rows), encoding="utf-8")
    with import_notes.collect() as panel:
        BusConfig.from_csv(str(path))
    with import_notes.collect() as decode:
        visualizer_csv.config_csv_text(str(path))
    said = sorted(n.message for n in panel)
    assert said == sorted(n.message for n in decode)
    assert [m for m in said if "DisplayFields: 1 cell is not a valid value: DP0 'xyz' read as "
            "no fields." in m] == [m for m in said if "DisplayFields" in m] != []
