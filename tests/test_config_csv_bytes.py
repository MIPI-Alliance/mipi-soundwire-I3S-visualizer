"""A config CSV's bytes become text once, by one rule, whichever reader opens the file.

The oracle is the rule stated here: a UTF-8 byte-order mark is dropped; UTF-8 text reads as
itself; other bytes read as Windows-1252, else Latin-1, with one note naming the encoding.
A file over the size limit is refused, naming the file, unread past the limit.
"""


import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import visualizer_csv
from swi3s_studio.model import config_csv
from swi3s_studio.model.bus_config import BusConfig

_BODY = "NumColumns_REG,7\nRowRate,3072\nDescription,{}\nName,{}\n"
CAP = 400

ENCODINGS = {
    "utf8": _BODY.format("plain", "Mic").encode("utf-8"),
    "utf8-bom": b"\xef\xbb\xbf" + _BODY.format("plain", "Mic").encode("utf-8"),
    "utf8-crlf": _BODY.format("café", "Mic").replace("\n", "\r\n").encode("utf-8"),
    "cp1252-name": _BODY.format("plain", "café €").encode("cp1252"),
    "cp1252-description": _BODY.format("“q”", "Mic").encode("cp1252"),
    "invalid-utf8": _BODY.format("a\xc3(", "Mic").encode("latin-1"),
    "cp1252-undefined": _BODY.format("x\x81y", "Mic").encode("latin-1"),
    "at-cap": (_BODY.format("", "Mic") + "Description," + "x" * CAP).encode("ascii")[:CAP],
    "past-cap": (_BODY.format("", "Mic") + "Description," + "x" * CAP).encode("ascii")[:CAP + 1],
}


def _expected(raw: bytes):
    """(text, notes) by the rule above, or None for a refused file."""
    if len(raw) > CAP:
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        return text, ([] if enc == "utf-8" else [enc])
    raise AssertionError


def _set_cap(monkeypatch):
    monkeypatch.setattr(config_csv, "MAX_CONFIG_BYTES", CAP)


def _panel(path):
    return BusConfig.from_csv(str(path))


def _text(path):
    return visualizer_csv.read_config_text(str(path))


READERS = {"panel": _panel, "read_config_text": _text}


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
def test_bytes_read_once(tmp_path, monkeypatch, encoding, reader):
    _set_cap(monkeypatch)
    raw = ENCODINGS[encoding]
    path = tmp_path / "bytes.csv"
    path.write_bytes(raw)
    want = _expected(raw)
    if want is None:
        with pytest.raises(ValueError, match=r"bytes\.csv: too large for a config CSV"):
            READERS[reader](path)
        return
    text, encs = want
    with import_notes.collect() as notes:
        got = READERS[reader](path)
    with import_notes.collect():
        expected = BusConfig.from_csv_text(text, source="bytes.csv") if reader == "panel" else text
    assert got == expected
    named = [n.message for n in notes if "not UTF-8" in n.message]
    assert len(named) == len(encs) and all(e in m for e, m in zip(encs, named))
