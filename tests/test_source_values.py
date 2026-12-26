"""A workspace source descriptor's values are untrusted: every numeric leaf of every source
kind, spliced with every hostile number and read as a workspace reads it, reopens or is
refused with ValueError naming the field or the file, never another exception. An analog
channel index is a whole number in the file's channel range (text selects by name), and a
threshold past the float range is read as the range's end with a note.

The readers behind each factory are stubbed: these tests pin `Session.from_source` and the
analog channel and threshold rules, not the capture readers."""
import json
from types import SimpleNamespace

import numpy as np
import pytest
from hostile_values import NOTE_LIMIT, NUMBERS, numeric_leaves, splice

from swi3s_studio import import_notes, untrusted
from swi3s_studio.session import Session

_DEMO = {"type": "demo", "audio_samples_per_channel": 100, "phy": 2, "cold_start": False,
         "delay_samples": 0, "ssp_row": 3}
_SOURCES = {
    "demo": _DEMO,
    "saleae_binary": {"type": "saleae_binary", "clock": "c.bin", "data": "d.bin",
                      "sample_rate_hz": 1_000_000, "ssp_row": 3},
    "sal": {"type": "sal", "path": "a.sal", "clock_channel": 0, "data_channel": 1,
            "sample_rate_hz": 1_000_000},
    "digital_csv": {"type": "digital_csv", "path": "a.csv", "clock_col": 1, "data_col": 2,
                    "sample_rate_hz": 1_000_000},
    "vcd": {"type": "vcd", "path": "a.vcd", "clock_ident": "!", "data_ident": "\""},
    "wfm": {"type": "wfm", "clock_path": "c.wfm", "data_path": "d.wfm",
            "clock_thresh": [1.0, 0.5], "data_thresh": [1.0, 0.5], "sample_rate_hz": 0},
    "analog_csv": {"type": "analog_csv", "path": "scope.csv", "clock": 0, "data": 1,
                   "clock_thresh": [1.0, 0.5], "data_thresh": [1.0, 0.5]},
}
_CHANNELS = ("CH1", "CH2", "CH3")


@pytest.fixture
def opened(monkeypatch):
    """Stub every reader under from_source; returns the list of (factory, args) it reached."""
    from swi3s_studio.ingest import analog, analog_csv
    calls = []

    def factory(name):
        def run(cls, *args, **kw):
            calls.append((name, args, kw))
            return name
        return classmethod(run)

    for name in ("from_demo", "from_saleae_binary", "from_sal", "from_digital_csv",
                 "from_vcd", "from_wfm"):
        monkeypatch.setattr(Session, name, factory(name))
    parsed = {"time": np.arange(4) * 1e-9, "sample_rate_hz": 1e9, "sample_rate_how": "inferred",
              "channels": {c: np.zeros(4) for c in _CHANNELS}}
    monkeypatch.setattr(analog_csv, "read_analog_csv", lambda path: parsed)

    def capture(time, clock, data, rate, clock_thresh, data_thresh, **kw):
        calls.append(("capture_from_analog", (clock_thresh, data_thresh), kw))
        return SimpleNamespace(sample_rate_hz=1_000_000_000, rate_how=None)
    monkeypatch.setattr(analog, "capture_from_analog", capture)
    monkeypatch.setattr(Session, "_cut", classmethod(lambda cls, cap, src, w, ws=None: cap))

    def init(self, cap, **kw):
        calls.append(("Session", (cap,), kw))
    monkeypatch.setattr(Session, "__init__", init)
    return calls


def _cases():
    for kind, doc in _SOURCES.items():
        for leaf in numeric_leaves(doc):
            for literal, name in NUMBERS:
                yield pytest.param(kind, leaf, literal, id=f"{kind}-{leaf}-{name}")


@pytest.mark.parametrize("kind,leaf,literal", list(_cases()))
def test_every_numeric_leaf_of_every_source_kind_reopens_or_is_refused_naming_it(
        opened, kind, leaf, literal):
    """The spliced descriptor, read as a workspace reads it (`untrusted.loads`), reopens or
    raises ValueError naming the leaf's field or the file; the message is no longer than a
    note may be."""
    doc, _ = untrusted.loads(splice(_SOURCES[kind], leaf, literal), source="w",
                             max_chars=10 ** 7)
    field = leaf.split(".")[0].split("[")[0]
    with import_notes.collect() as notes:
        try:
            Session.from_source(doc)
        except ValueError as exc:
            msg = str(exc)
            assert field in msg or "scope.csv" in msg, msg
            assert len(msg) <= NOTE_LIMIT, len(msg)
    assert all(len(n.message) <= NOTE_LIMIT for n in notes)


@pytest.mark.parametrize("sel", [0, 1, 2, 1.0, 2.0, "CH2"], ids=repr)
def test_an_analog_channel_is_a_whole_index_or_a_header_name(opened, sel):
    """A whole number in 0..channels-1 (a float with no fraction included) or a header name
    selects that channel."""
    Session.from_analog_csv("scope.csv", clock=sel, data="CH3" if sel != 2 else "CH1")
    assert opened[-1][0] == "Session"


@pytest.mark.parametrize("sel", [1.5, -1, 3, True, "1", "ch2", None, float("inf"),
                                 float("nan"), 1e400, 10 ** 400, 10 ** 5000], ids=untrusted.shown)
def test_any_other_analog_channel_selection_is_refused_naming_the_file(opened, sel):
    """A fraction, a bool, an index outside the file's channels, text that is no header name
    (an index is a number, never text), or a number of any size is refused with ValueError
    naming the file and its channels."""
    with pytest.raises(ValueError, match=r"scope\.csv: no channel .*; the file has CH1, CH2, CH3"):
        Session.from_analog_csv("scope.csv", clock=sel, data="CH3")


_FLOAT_MAX = 1.7976931348623157e308


@pytest.mark.parametrize("pair,read", [
    ([1e400, 0], [_FLOAT_MAX, 0.0]),
    ([10 ** 400, 0], [_FLOAT_MAX, 0.0]),
    ([0, -1e400], [0.0, -_FLOAT_MAX]),
    ([0, -10 ** 400], [0.0, -_FLOAT_MAX]),
    ([float("inf"), float("-inf")], [_FLOAT_MAX, -_FLOAT_MAX]),
], ids=str)
def test_a_threshold_past_the_float_range_is_read_as_its_end_with_a_note(pair, read):
    """A threshold element past the float range (±inf included) is read as the range's end,
    with one note per element read so, naming the field."""
    with import_notes.collect() as notes:
        got = Session._source_threshold({"clock_thresh": pair}, "clock_thresh")
    assert got == read
    clamped = sum(abs(v) == _FLOAT_MAX for v in read)
    assert len(notes) == clamped and all("clock_thresh" in n.message for n in notes)


@pytest.mark.parametrize("pair", [[0, 1e400], [0, 10 ** 400], [float("nan"), 0], [True, 0],
                                  ["1", 0], [1.0], [1.0, 0.5, 0.0], 5, [0.5, 1.0]],
                         ids=str)
def test_a_threshold_that_is_no_high_low_pair_is_refused_naming_the_field(pair):
    """NaN, a bool, text, a wrong length, or high below low (after the clamp) is refused with
    ValueError naming the field."""
    with pytest.raises(ValueError, match="clock_thresh"):
        Session._source_threshold({"clock_thresh": pair}, "clock_thresh")


def test_the_field_readers_print_a_saved_value_through_the_clip_rule():
    """A refused value is printed by `untrusted.shown`: a 5000-digit number is named by its
    digit count, never printed whole and never raising past the digit limit."""
    with pytest.raises(ValueError) as exc:
        Session._source_int({"phy": "x" * 5000}, "phy")
    assert len(str(exc.value)) <= NOTE_LIMIT
    with pytest.raises(ValueError, match="digit"):
        Session._source_bounded({"ssp_row": 10 ** 5000}, "ssp_row", -1, -1, 2 ** 63 - 1)
    json.dumps(_SOURCES)                                  # the fixtures are JSON


def test_an_unknown_source_type_is_refused_naming_it():
    with pytest.raises(ValueError, match="unknown workspace source type: .*nope"):
        Session.from_source({"type": "nope"})


def test_a_section_map_drops_a_key_that_is_no_whole_section_index():
    dropped: list = []
    assert Session._load_int_map({1.5: 3, "2": 4, -1: 1}, dropped) == {2: 4}
    assert dropped == ["1.5", "-1"]
