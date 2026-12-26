"""Every integer a binding takes is converted by one rule (bindings.cpp checkedArg): outside its C
type's range it raises ValueError naming the argument and the value, and a bool or a
non-integer raises TypeError; NumPy integers read as their value. Integers inside a list or
a tuple of a list argument are named by their position.

The structural test reads every bound callable's signature, so a binding that takes an integer
through pybind11's own caster fails it whatever its name."""
from __future__ import annotations

import re

import boundary
import numpy as np
import pytest
import swi3score

I32 = (-2 ** 31, 2 ** 31 - 1)
U16 = (0, 2 ** 16 - 1)
U32 = (0, 2 ** 32 - 1)
U64 = (0, 2 ** 64 - 1)
I64 = (-2 ** 63, 2 ** 63 - 1)
U8 = (0, 255)


def _callables():
    for name, obj in vars(swi3score).items():
        if callable(obj) and not isinstance(obj, type):
            yield name, obj
        if isinstance(obj, type):
            for attr, member in vars(obj).items():
                if isinstance(member, property):
                    if member.fset is not None:
                        yield f"{name}.{attr}", member.fset
                elif callable(member) or isinstance(member, staticmethod):
                    yield f"{name}.{attr}", getattr(obj, attr)


# pybind11's integer caster, as it renders in a signature: `SupportsInt` (pybind11 3) or a bare
# `int` type (pybind11 2). The demo generators' own signatures read `int lo..hi`.
_RAW_INT = re.compile(r"SupportsInt|[:\[(,]\s*int\s*[,)\]=]")


def test_no_binding_takes_an_integer_through_the_default_caster():
    raw = []
    for name, fn in _callables():
        for line in (getattr(fn, "__doc__", None) or "").splitlines():
            if "(" not in line or not re.match(r"^\s*(\d+\.\s*)?[\w.]*\(", line):
                continue
            params = line.split(" -> ")[0]
            if _RAW_INT.search(params):
                raw.append(f"{name}: {params[:120]}")
    assert not raw, "\n".join(raw)


def _levels():
    return swi3score.make_demo_levels(16)


def _memory_source():
    return swi3score.MemorySampleSource(_levels(), 98_304_000, 4)


EDGES = np.frombuffer(np.arange(10, 400, 10, dtype=np.uint64).tobytes(), np.uint64)


def _decoded():
    d = swi3score.Decoder(_memory_source(), swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    return d


_DECODED = []


def _window(start, end):
    if not _DECODED:
        _DECODED.append(_decoded())
    return _DECODED[0].bit_samples_window(start, end)


def _settings(field, value):
    s = swi3score.DecoderSettings(starts_at_cold_start=True)
    setattr(s, field, value)
    return s


def _command(key, v):
    cmd = {"is_write": True, "device_mask": 1, "address": 0x1000, "group_mask": 1, "data": b"\0"}
    cmd[key] = v
    return swi3score.grid_from_commands([cmd])


SNAPSHOT = (0, 0x1000, 0, False, 0, 0, False, 0)


def _snapshot(j, v):
    row = list(SNAPSHOT)
    row[j] = v
    return swi3score.registers_from_commands([], start=[tuple(row)])


def _vcd(j, v):
    args = [0, 0, 16]
    args[j] = v
    return swi3score.VcdScanner.capture(b"!", b'"', *args)


# (name in the message, call taking the integer, its C type's range, a value it accepts)
ROWS = [
    ("sample_rate_hz", lambda v: swi3score.MemorySampleSource(_levels(), v, 4), U64, 98_304_000),
    ("samples_per_ui", lambda v: swi3score.MemorySampleSource(_levels(), 98_304_000, v), U32, 4),
    ("sample_rate_hz", lambda v: swi3score.TransitionSampleSource(EDGES, EDGES, False, False, v),
     U64, 100_000_000),
    ("sample_rate_hz", lambda v: swi3score.DlvSampleSource(EDGES, False, v, 4, 10.0), U64, 491_520_000),
    ("initial_columns", lambda v: swi3score.DlvSampleSource(EDGES, False, 491_520_000, v, 10.0), I32, 4),
    ("scrambler_overrides[0][0]", lambda v: _settings("scrambler_overrides", [(v, 0, 1)]), I32, 1),
    ("scrambler_overrides[0][2]", lambda v: _settings("scrambler_overrides", [(1, 0, v)]), I32, 1),
    ("hub_depth_overrides[0][1]", lambda v: _settings("hub_depth_overrides", [(1, v)]), I32, 2),
    ("register_overrides[0][2]",
     lambda v: _settings("register_overrides", [(0, 1, v, 0)]), U32, 0x1000),
    ("register_overrides[0][3]",
     lambda v: _settings("register_overrides", [(0, 1, 0x1000, v)]), I32, 7),
    ("forced_column_sections[0][1]", lambda v: _settings("forced_column_sections", [(0, v)]),
     I32, 8),
    ("restart_points[0][0]", lambda v: _settings("restart_points", [(v, 2, True, 0)]), U64, 9),
    ("restart_points[0][3]", lambda v: _settings("restart_points", [(9, 2, True, v)]), U64, 3),
    ("resume_points[1]", lambda v: _settings("resume_points", [5, v]), U64, 6),
    ("imported_config_sections[0]", lambda v: _settings("imported_config_sections", [v]), I32, 0),
    ("start_ui", lambda v: _window(v, 10), U64, 0),
    ("end_ui", lambda v: _window(0, v), U64, 900),
    ("hub_depths[0]", lambda v: swi3score.decode_symbols(_memory_source(), 2, 4, hub_depths=[v]),
     I32, 0),
    ("writes[0][1]", lambda v: swi3score.grid_from_registers([(1, v, 0)]), U32, 0x1000),
    ("writes[0][2]", lambda v: swi3score.grid_from_registers([(1, 0x1000, v)]), I32, 7),
    ("register_overrides[0][0]",
     lambda v: swi3score.grid_from_commands([], register_overrides=[(v, 0x1000, 0)]), I32, 1),
    ("register_overrides[0][1]",
     lambda v: swi3score.config_from_commands([], register_overrides=[(1, v, 0)]), U32, 0x1000),
    ("register_overrides[0][2]",
     lambda v: swi3score.registers_from_commands([], register_overrides=[(1, 0x1000, v)]),
     I32, 7),
    ("start[0][0]", lambda v: _snapshot(0, v), I32, 0),
    ("start[0][2]", lambda v: _snapshot(2, v), U8, 5),
    ("start[0][7]", lambda v: _snapshot(7, v), U8, 5),
    ("device_mask", lambda v: _command("device_mask", v), U16, 1),
    ("address", lambda v: _command("address", v), U32, 0x1000),
    ("group_mask", lambda v: _command("group_mask", v), U16, 1),
    ("hub_depths[0]", lambda v: swi3score._parse_cds_test([True] * 40, [v]), I32, 0),
    ("emit_depths[0]", lambda v: swi3score._hub_ping_test([v], [0]), I32, 0),
    ("parse_depths[0]", lambda v: swi3score._hub_ping_test([0], [v]), I32, 0),
    ("off", lambda v: swi3score.decode_saleae_v3_deltas(np.zeros(8, np.uint8), v, 0), U64, 0),
    ("nbytes", lambda v: swi3score.decode_saleae_v3_deltas(np.zeros(8, np.uint8), 0, v), U64, 8),
    ("budget", lambda v: _vcd(0, v), I64, 0),
    ("check_every", lambda v: _vcd(1, v), I64, 0),
    ("bytes_per_edge", lambda v: _vcd(2, v), I64, 16),
    ("max_changes", lambda v: swi3score.VcdScanner.counts(v), I64, -1),
]


@pytest.mark.parametrize("arg,call,domain,ok", ROWS, ids=[f"{i}-{r[0]}" for i, r in enumerate(ROWS)])
def test_an_integer_argument_is_checked_against_its_type(arg, call, domain, ok):
    call(ok)
    call(np.int64(ok))
    for v in boundary.outside(*domain):
        with pytest.raises(ValueError) as e:
            call(v)
        assert arg in str(e.value) and "is outside" in str(e.value)
    for v in (True, np.bool_(True), 1.5, "1"):
        with pytest.raises(TypeError, match=re.escape(arg)):
            call(v)


@pytest.mark.parametrize("field,value", [
    ("scrambler_overrides", [(1, 0)]), ("scrambler_overrides", [1]),
    ("scrambler_overrides", "abc"), ("restart_points", [(9, 2, 1, 0)]),
])
def test_a_list_argument_of_the_wrong_shape_raises(field, value):
    with pytest.raises(TypeError, match=field):
        _settings(field, value)


def test_a_list_field_reads_back_what_was_set():
    s = _settings("restart_points", [(np.uint64(9), 2, np.bool_(True), 3)])
    assert s.restart_points == [(9, 2, True, 3)]
    s = _settings("resume_points", np.array([5, 6], np.uint64))
    assert s.resume_points == [5, 6]
