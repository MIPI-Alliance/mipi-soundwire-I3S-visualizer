"""A register map can never stop start-up: every shape a JSON map can take is read, reported
and skipped, or refused whole so the bundled map is used.

The shapes are `hostile_values`' numbers and texts, and a list, an object and null, put at
every place of a small map (`splice`), a container included. The oracle: `RegisterMap.load`
returns a map or raises ValueError, and `RegisterMap.default` under `$SWI3S_REGISTERS` naming
the file always returns a map. What a map builds is bounded with its text: a map that would
hold more than MAX_REGISTER_MAP_BYTES (`BUILDS_PAST`) is refused whole, within the time and
memory ceiling of `test_perf.py::test_a_register_map_that_builds_past_its_limit_stops_within_budget`.
"""
import json
import os
import re
import sys

import pytest
from hostile_values import NUMBERS, TEXTS, splice

from swi3s_studio import import_notes
from swi3s_studio.model import registers
from swi3s_studio.model.registers import RegisterMap
from swi3s_studio.paths import data_file

_MAP = {"blocks": [{"name": "SLC", "registers": [
    {"name": "R0", "offset": "0x00", "reset": "0x01", "access": "RW", "dual_ranked": True,
     "fields": [{"name": "F", "bits": "[3:0]", "reset": 1, "access": "RW", "excess1": False,
                 "description": "d", "valid": "0x0=A,0x1=B"}]},
    {"name": "A", "offset": "0x20-0x21", "array": {"kind": "register", "first": 0, "digits": 2},
     "fields": [{"name": "C", "bits": "[7:0]"}]}]}]}


def _paths(doc, path=""):
    """Every place of `doc`, the containers included, as `splice` paths."""
    if path:
        yield path
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from _paths(v, f"{path}.{k}" if path else k)
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            yield from _paths(v, f"{path}[{i}]")


_SHAPES = ([lit for lit, _n in NUMBERS] + [lit for lit, _n in TEXTS if len(lit) < 10 ** 5]
           + ["[null]", "[5]", '"ab"', "[[]]", '{"x": 1}'])
PATHS = list(_paths(_MAP))


@pytest.fixture(autouse=True)
def _fresh_default(monkeypatch):
    monkeypatch.setattr(registers, "_DEFAULT", None)


def _load(text, tmp_path):
    path = tmp_path / "map.json"
    path.write_text(text, encoding="utf-8")
    with import_notes.collect() as notes:
        try:
            return RegisterMap.load(str(path)), [n.message for n in notes]
        except ValueError as exc:
            return exc, [n.message for n in notes]


@pytest.mark.parametrize("path", PATHS)
def test_every_shape_at_every_place_is_read_or_refused(tmp_path, monkeypatch, path):
    for shape in _SHAPES:
        got, _notes = _load(splice(_MAP, path, shape), tmp_path)
        assert isinstance(got, (RegisterMap, ValueError)), (path, shape)
    monkeypatch.setenv("SWI3S_REGISTERS", str(tmp_path / "map.json"))
    assert isinstance(RegisterMap.default(), RegisterMap)


@pytest.mark.parametrize("path,shape,said", [
    ("blocks[0].registers[0].fields", "5", "value(s) of another kind"),
    ("blocks[0].registers[0].fields", '"ab"', "value(s) of another kind"),
    ("blocks[0].registers[0].fields[0]", "5", "that are not an object"),
    ("blocks[0].registers[0].fields[0]", "null", "that are not an object"),
    ("blocks[0].registers[0]", "null", "that are not an object"),
    ("blocks[0].registers[0].dual_ranked", '"false"', "value(s) of another kind"),
    ("blocks[0].registers[0].fields[0].name", "7", "value(s) of another kind"),
    ("blocks[0].registers[0].reset", "true", "value(s) of another kind"),
    ("blocks[0].registers[0].offset", '"0x0-0x100"', "offset that is neither"),
    ("blocks[0].registers[0].offset", '"0x0-0xFFFF"', "offset that is neither"),
    ("blocks[0].registers[0].offset", '"0x0-0x7FFFFFFF"', "offset that is neither"),
    ("blocks[0].registers[0].offset", '"0x100"', "offset that is neither"),
])
def test_a_damaged_entry_is_reported_and_skipped(tmp_path, path, shape, said):
    got, notes = _load(splice(_MAP, path, shape), tmp_path)
    assert isinstance(got, RegisterMap)
    assert any(said in n for n in notes), notes
    assert all(spec.span <= registers.BLOCK_SIZE for spec in got.blocks["SLC"])


def test_an_oversized_map_is_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr(registers, "MAX_REGISTER_MAP_BYTES", 100)
    path = tmp_path / "big.json"
    path.write_text(json.dumps({"blocks": [], "pad": "é" * 60}), encoding="utf-8")
    with pytest.raises(ValueError, match=r"big\.json: too large for a register map"):
        RegisterMap.load(str(path))


def test_a_map_that_is_not_utf8_is_read_as_any_text_file_is(tmp_path):
    path = tmp_path / "cp.json"
    path.write_bytes(json.dumps(_MAP).replace('"d"', '"caf\\u00e9"').encode("ascii")
                     .replace(b"\\u00e9", b"\xe9"))
    with import_notes.collect() as notes:
        got = RegisterMap.load(str(path))
    assert got.blocks["SLC"][0].fields[0].description == "café"
    assert [n.message for n in notes] == ["the file is not UTF-8: read as cp1252"]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a FIFO")
def test_a_fifo_is_refused_without_being_opened(tmp_path, monkeypatch):
    fifo = tmp_path / "map.fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match=r"map\.fifo: not a regular file"):
        RegisterMap.load(str(fifo))
    monkeypatch.setenv("SWI3S_REGISTERS", str(fifo))
    assert RegisterMap.default().blocks
    assert re.search(r"not a regular file", " ".join(RegisterMap.default_notes()))


def array_rows(rows: int, kind: str, digits: int) -> str:
    """A map of `rows` full-block array rows of `kind` with `digits`-digit indices."""
    return json.dumps({"blocks": [{"name": "B", "registers": [
        {"name": f"R{k}", "offset": "0x0-0xFF", "array": {"kind": kind, "digits": digits},
         "fields": [{"name": "F", "bits": "[0]"}]} for k in range(rows)]}]})


def many_blocks(blocks: int) -> str:
    """A map of `blocks` blocks, each a dual-ranked register over every address."""
    return json.dumps({"blocks": [{"name": f"B{k}", "registers": [
        {"offset": "0x0-0xFF", "dual_ranked": True}]} for k in range(blocks)]})


# Small maps that build far more than their text: array members with 65,536-digit names, and
# blocks of registers over every address.
BUILDS_PAST = {f"{rows} {kind} rows, 65536 digits": (array_rows, (rows, kind, 1 << 16))
               for rows in (1, 100) for kind in ("bits", "register")}
BUILDS_PAST["20000 blocks over every address"] = (many_blocks, (20000,))


def _held(rm: RegisterMap) -> int:
    """What `rm` holds, counted as `RegisterMap.load` counts it."""
    def size(name) -> int:
        return len(name.encode("utf-8"))
    specs = [s for regs in rm.blocks.values() for s in regs]
    return (registers.ENTRY_BYTES * (len(rm.blocks) + sum(
        1 + len(s.fields) + s.span * (1 + s.dual_ranked) for s in specs))
        + sum(map(size, rm.blocks)) + sum(size(s.name) + sum(size(f.name) for f in s.fields)
                                          for s in specs))


@pytest.mark.parametrize("shape", sorted(BUILDS_PAST))
def test_a_map_that_builds_past_its_limit_is_too_large(tmp_path, monkeypatch, shape):
    """A map whose blocks, registers, fields, addresses and names take over
    MAX_REGISTER_MAP_BYTES is refused whole, and start-up uses the bundled map and says so."""
    make, args = BUILDS_PAST[shape]
    path = tmp_path / "map.json"
    path.write_text(make(*args), encoding="utf-8")
    with pytest.raises(ValueError, match=r"map\.json: too large for a register map \(its "
                                         r"blocks, registers, fields, addresses and names"):
        RegisterMap.load(str(path))
    monkeypatch.setenv("SWI3S_REGISTERS", str(path))
    assert RegisterMap.default().blocks.keys() == RegisterMap.load(
        data_file("data/registers.json")).blocks.keys()
    [note] = RegisterMap.default_notes()
    assert "too large for a register map" in note and "the bundled register map is used" in note


@pytest.mark.parametrize("text", [json.dumps(_MAP), array_rows(3, "bits", 2),
                                  many_blocks(3)], ids=["small", "array", "blocks"])
def test_a_map_is_read_up_to_its_limit_and_refused_past_it(tmp_path, monkeypatch, text):
    """The limit counts what the map holds: a map holding exactly MAX_REGISTER_MAP_BYTES is
    read, and is too large under a limit one byte smaller."""
    path = tmp_path / "map.json"
    path.write_text(text, encoding="utf-8")
    with import_notes.collect():
        held = _held(RegisterMap.load(str(path)))
    assert held >= len(text)
    monkeypatch.setattr(registers, "MAX_REGISTER_MAP_BYTES", held)
    with import_notes.collect():
        assert _held(RegisterMap.load(str(path))) == held
    monkeypatch.setattr(registers, "MAX_REGISTER_MAP_BYTES", held - 1)
    with pytest.raises(ValueError, match=r"too large for a register map \(its blocks"):
        RegisterMap.load(str(path))


def test_the_bundled_map_holds_well_under_the_limit():
    held = _held(RegisterMap.load(data_file("data/registers.json")))
    assert held * 10 < registers.MAX_REGISTER_MAP_BYTES
