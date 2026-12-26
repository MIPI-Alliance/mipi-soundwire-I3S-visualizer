"""A Link reopened from its workspace source reads its sample rate as the open did.

Every factory that reads a file records how its rate was decided (`sample_rate_how`, one of
`timebase.How`) beside the rate. A reopen passes the saved rate back as `Session._SAVED_RATE`
gives for the kind: for a reader that takes a rate, only when it was typed or the source
predates the key; for a VCD or analog CSV, never. Otherwise the files are read again, so the
reopen's reader notes equal the open's, and a rate that now reads differently is noted once. A
note on the window as given (a bound that is not a whole sample, a start before the capture,
an end past any capture) is not repeated, as the workspace keeps the window as read, and is
the only note a reopen may lose.

The captures are generated: the rate oracle's cases (`rate_cases.Case`) in each container
that stores times, the `.sal` declared-rate shapes of `test_sal_declared_rate`, and `.wfm`
and analog CSV time axes. The workspace round trip is `Workspace.to_json`/`from_json`.
"""
from __future__ import annotations

import collections
import dataclasses
import itertools
import re
import typing
from fractions import Fraction

import pytest
from rate_cases import Case
from test_import_warnings_captures import _square, _write_wfm
from test_sal_declared_rate import METAS, SHAPES, expected, members, sal

from swi3s_studio import import_notes, untrusted
from swi3s_studio.ingest import digital_csv, transitions
from swi3s_studio.ingest.timebase import MAX_RATE_HZ, How
from swi3s_studio.session import Session
from swi3s_studio.workspace import Workspace, session_from_source

HOWS = typing.get_args(How)


def _opened(build):
    """(session, its import notes as a multiset of (source, message))."""
    with import_notes.collect() as notes:
        s = build()
    return s, collections.Counter((n.source, n.message) for n in notes)


def _saved(source: dict) -> dict:
    """`source` as a workspace file carries it back."""
    return Workspace.from_json(Workspace.single(source).to_json()).links[0].source


def _reopened(source: dict):
    return _opened(lambda: session_from_source(_saved(source)))


# The notes on a window as given, which a workspace keeps as read: a bound that is not a whole
# sample, a start before the capture, an end past any capture.
_WINDOW_AS_GIVEN = re.compile(r"the window's (start|end) sample .* is not a whole sample; "
                              r"|the window starts at .* s, before the capture; "
                              r"|the window ends at .* s, past any capture; ")


def _is_window_note(note) -> bool:
    return _WINDOW_AS_GIVEN.match(note[1]) is not None


def _reader_notes(notes):
    return collections.Counter({n: k for n, k in notes.items() if not _is_window_note(n)})


def _assert_reopen_equals_open(build):
    """The reopen's reader notes, rate and source equal the open's; any other note the open
    gave and the reopen does not is a window note, and the reopen gives none the open did
    not."""
    s, opened = _opened(build)
    r, reopened = _reopened(s.source)
    assert _reader_notes(reopened) == _reader_notes(opened), (sorted(opened), sorted(reopened))
    assert all(_is_window_note(n) for n in opened - reopened), sorted(opened - reopened)
    assert not reopened - opened, sorted(reopened - opened)
    assert r.sample_rate_hz == s.sample_rate_hz
    assert r.source == s.source
    return s


# ---- the containers and outcomes ------------------------------------------------------------

# The rate oracle's outcome kinds: the true rate, strays read as moved or at a finer rate, a
# guess the print cannot place, and gaps that a coarser grid divides.
_OUTCOMES = {"true": dict(gaps="random", print="%.12g"),
             "strays": dict(gaps="random", print="%.12g", strays=3, stray_at=0.37),
             "guessed": dict(gaps="random", print="%g"),
             "divisor": dict(gaps="x3", print="%.9f")}
_RATES = (12_288_000, 48_000_000, 491_520_000)


def _csv_case(tmp_path, rate, outcome, window=None):
    case = Case(rate, "t0", **_OUTCOMES[outcome]).build()
    path = case.write_csv(str(tmp_path / "cap.csv"))
    return lambda: Session.from_digital_csv(path, 1, 2, window=window)


def _vcd_case(tmp_path, rate, outcome, tick):
    case = Case(rate, "zero", **_OUTCOMES[outcome]).build()
    path = case.write_vcd(str(tmp_path / "cap.vcd"), tick)
    return lambda: Session.from_vcd(path, "!", '"')


def _wfm_files(tmp_path, dt):
    c, d = str(tmp_path / "c.wfm"), str(tmp_path / "d.wfm")
    _write_wfm(c, _square(4000, 20), dt=dt)
    _write_wfm(d, _square(4000, 60), dt=dt)
    return c, d


def _wfm_case(tmp_path, dt):
    c, d = _wfm_files(tmp_path, dt)
    return lambda: Session.from_wfm(c, d)


def _analog_case(tmp_path, dt):
    p = tmp_path / "a.csv"
    rows = ["TIME,CH1,CH2"] + [f"{i * dt:.12g},{1.0 if (i // 10) % 2 else 0.0},"
                               f"{1.0 if (i // 30) % 2 else 0.0}" for i in range(4000)]
    p.write_text("\n".join(rows) + "\n")
    return lambda: Session.from_analog_csv(str(p))


def _analog_preamble_case(tmp_path):
    """An analog CSV whose TIME values, far from 0, are too coarse for its 1 ns steps, so the
    preamble's Sample Interval gives the rate."""
    p = tmp_path / "a.csv"
    rows = ["Model,SCOPE1", "Sample Interval,1e-09", "", "TIME,CH1,CH2"] + [
        f"{1e7 + i * 1e-9!r},{1.0 if (i // 10) % 2 else 0.0},{1.0 if (i // 30) % 2 else 0.0}"
        for i in range(4000)]
    p.write_text("\n".join(rows) + "\n")
    return lambda: Session.from_analog_csv(str(p))


_SAL_RATE = 50_000_000


def _sal_case(tmp_path, shape, meta):
    ms = members(shape, _SAL_RATE, METAS[meta](_SAL_RATE))[0]
    path = sal(tmp_path, ms, METAS[meta](_SAL_RATE))
    return lambda: Session.from_sal(path, 0, 1)


def _dlv_pair_case(tmp_path):
    path = str(tmp_path / "dlv.csv")
    Session.from_demo(64, phy=3).export_csv(path)
    return lambda: Session.from_digital_csv(path, 1, 2)


def _bin_case(tmp_path):
    case = Case(48_000_000, "t0", gaps="random", print="repr").build()
    clk, dat = case.write_bin(str(tmp_path))
    return lambda: Session.from_saleae_binary(clk, dat, 48_000_000)


# Windows whose notes are on the window as given: bounds that are not whole samples, a start
# before the capture, an end past any sample count.
_WINDOWS = {"fraction": (40.4, 600.6), "before": (-50, 600), "past": (40, 10 ** 30)}
_TICKS = {"1ns": Fraction(1, 10 ** 9), "1ps": Fraction(1, 10 ** 12)}
CASES = {
    **{f"csv-{r // 1000}k-{o}": (lambda t, r=r, o=o: _csv_case(t, r, o))
       for r, o in itertools.product(_RATES, _OUTCOMES)},
    **{f"csv-windowed-{r // 1000}k-{o}": (lambda t, r=r, o=o: _csv_case(t, r, o, (40, 600)))
       for r, o in itertools.product(_RATES, ("true", "strays"))},
    **{f"vcd-{k}-{o}": (lambda t, k=k, o=o: _vcd_case(t, 48_000_000, o, _TICKS[k]))
       for k, o in itertools.product(_TICKS, ("true", "strays"))},
    **{f"sal-{s}-{m}": (lambda t, s=s, m=m: _sal_case(t, s, m))
       for s, m in itertools.product(SHAPES, ("equal", "x0.8", "absent"))
       if expected(METAS[m](_SAL_RATE), *members(s, _SAL_RATE, METAS[m](_SAL_RATE))[1:])[0]},
    **{f"csv-window-{w}": (lambda t, b=b: _csv_case(t, 48_000_000, "true", b))
       for w, b in _WINDOWS.items()},
    # a window that holds no transition: a note on the capture, which a reopen repeats
    "csv-window-empty": lambda t: _csv_case(t, 48_000_000, "true", (1, 2)),
    "wfm-1GSps": lambda t: _wfm_case(t, 1e-9),
    "wfm-axis-below-1Hz": lambda t: _wfm_case(t, 2.0),
    "wfm-non-integer-rate": lambda t: _wfm_case(t, 1.3e-9),
    "analog-csv-1GSps": lambda t: _analog_case(t, 1e-9),
    "analog-csv-axis-below-1Hz": lambda t: _analog_case(t, 2.0),
    "analog-csv-preamble-interval": _analog_preamble_case,
    "csv-dlv-pair": _dlv_pair_case,
    "bin-pair-typed": _bin_case,
}


@pytest.mark.parametrize("name", list(CASES))
def test_reopen_rate_notes_equal_open(name, tmp_path):
    """For every container and rate outcome, the reopen's reader notes, rate and source equal
    the open's (`_assert_reopen_equals_open`)."""
    _assert_reopen_equals_open(CASES[name](tmp_path))


@pytest.mark.parametrize("window", list(_WINDOWS))
def test_a_window_note_on_the_window_as_given_is_not_repeated(window, tmp_path):
    """The workspace keeps the window as read, so its notes on the window as given are the
    open's notes the reopen does not repeat."""
    s, opened = _opened(_csv_case(tmp_path, 48_000_000, "true", _WINDOWS[window]))
    _r, reopened = _reopened(s.source)
    assert opened - reopened and all(_is_window_note(n) for n in opened - reopened)


@pytest.mark.parametrize("name", list(CASES))
def test_every_factory_records_how_its_rate_was_decided(name, tmp_path):
    s = CASES[name](tmp_path)()
    assert s.source["sample_rate_hz"] == s.sample_rate_hz
    assert s.source["sample_rate_how"] in HOWS


# How each reader that is not the digital CSV's decides the rate of its CASES: a `.sal` from its
# declaration, a scope time axis from its steps (1 MHz assumed below 1 Hz), an analog CSV's
# preamble from its Sample Interval, and a `.bin` pair at the rate it is given.
_READER_HOW = {**{n: "declared" for n in CASES if n.startswith("sal-")},
               **{n: "declared" for n in CASES if n.startswith("vcd-")},
               "wfm-1GSps": "inferred", "wfm-axis-below-1Hz": "guessed",
               "wfm-non-integer-rate": "inferred", "analog-csv-1GSps": "inferred",
               "analog-csv-axis-below-1Hz": "guessed",
               "analog-csv-preamble-interval": "declared", "bin-pair-typed": "typed"}


@pytest.mark.parametrize("name", list(_READER_HOW))
def test_each_reader_records_how_it_decides_the_rate(name, tmp_path):
    assert CASES[name](tmp_path)().source["sample_rate_how"] == _READER_HOW[name]


def test_a_dlv_pairs_rate_is_recorded_inferred(tmp_path):
    """A complementary pair's rate, read from its times, is saved as inferred, so a reopen
    reads it again."""
    assert CASES["csv-dlv-pair"](tmp_path)().source["sample_rate_how"] == "inferred"


def test_the_readings_how_is_recorded_as_given(tmp_path, monkeypatch):
    """A factory given no rate records the how its reader's reading states, "typed" included."""
    from swi3s_studio.ingest import vcd
    load = vcd.load_capture
    monkeypatch.setattr(vcd, "load_capture",
                        lambda *a, **k: dataclasses.replace(load(*a, **k), rate_how="typed"))
    assert CASES["vcd-1ns-true"](tmp_path)().source["sample_rate_how"] == "typed"


# ---- typed, how and the rate change ---------------------------------------------------------

def _csv_at(t):
    path = Case(48_000_000, "t0", gaps="random", print="%.12g").build().write_csv(
        str(t / "cap.csv"))
    return lambda rate=0: Session.from_digital_csv(path, 1, 2, rate)


def _sal_at(t):
    path = sal(t, members("agree", _SAL_RATE, _SAL_RATE)[0], _SAL_RATE)
    return lambda rate=0: Session.from_sal(path, 0, 1, rate)


def _wfm_at(t):
    c, d = _wfm_files(t, 1e-9)
    return lambda rate=0: Session.from_wfm(c, d, sample_rate_hz=rate)


def _bin_at(t):
    clk, dat = Case(48_000_000, "t0", gaps="random", print="repr").build().write_bin(str(t))
    return lambda rate=0: Session.from_saleae_binary(clk, dat, rate)


# Every factory that takes a rate: (its opener over generated files, a rate those files do not
# read as).
TAKES_RATE = {"csv": (_csv_at, 96_000_000), "sal": (_sal_at, 40_000_000),
              "wfm": (_wfm_at, 500_000_000), "bin": (_bin_at, 96_000_000)}


@pytest.mark.parametrize("kind", list(TAKES_RATE))
def test_typed_rate_reopens_typed(kind, tmp_path):
    """A typed rate is saved as typed and passed back: the reopen reads the files at it,
    with the open's notes, though the files alone read another rate."""
    opener, rate = TAKES_RATE[kind]
    at = opener(tmp_path)
    s = _assert_reopen_equals_open(lambda: at(rate))
    assert (s.sample_rate_hz, s.source["sample_rate_how"]) == (rate, "typed")


@pytest.mark.parametrize("outcome,how", [("true", "inferred"), ("guessed", "guessed")])
def test_rate_how_round_trips(outcome, how, tmp_path):
    """The how a reading gives is saved, read back by a workspace and given again by the
    reopen."""
    s = _csv_case(tmp_path, 12_288_000, outcome)()
    assert s.source["sample_rate_how"] == how
    assert _saved(s.source)["sample_rate_how"] == how
    assert session_from_source(_saved(s.source)).source["sample_rate_how"] == how


def _rewritten(tmp_path, rate):
    """A digital CSV opened at 48 MHz and then rewritten with the same pattern at `rate`."""
    path = str(tmp_path / "cap.csv")
    Case(48_000_000, "t0", gaps="random", print="%.12g").build().write_csv(path)
    s = Session.from_digital_csv(path, 1, 2, window=(40, 600))
    Case(rate, "t0", gaps="random", print="%.12g").build().write_csv(path)
    return s


def test_reopen_rate_change_is_noted(tmp_path):
    """A rate read again that differs from the saved one is used, with one note naming
    both; the window keeps its sample numbers."""
    s = _rewritten(tmp_path, 24_576_000)
    r, notes = _reopened(s.source)
    assert (r.sample_rate_hz, r.source["window"]) == (24_576_000, s.source["window"])
    said = [m for _src, m in notes if "workspace was saved at" in m]
    assert said == ["the rate read from the files is now 24,576,000 Hz; the workspace was "
                    "saved at 48,000,000 Hz; the window follows the new rate"]


def test_a_two_file_links_reopen_notes_are_filed_under_its_one_name(tmp_path):
    """A `.wfm` pair's reader notes, window notes and rate-change note all name the Link."""
    s = Session.from_wfm(*_wfm_files(tmp_path, 1e-9), window=(40.5, 3000))
    _wfm_files(tmp_path, 2.0)
    r, notes = _reopened(s.source)
    assert r.sample_rate_hz == 1_000_000
    assert {src for src, _m in notes} == {"c.wfm & d.wfm"}
    assert any("saved at" in m for _src, m in notes)
    assert any("1 MHz is assumed" in m for _src, m in notes)
    assert any("holds no transition" in m for _src, m in notes)


@pytest.mark.parametrize("how", HOWS)
def test_saved_how_decides_the_reopen(how, tmp_path):
    """`typed` keeps the saved rate; every other how reads the files again."""
    s = _rewritten(tmp_path, 24_576_000)
    r, notes = _reopened({**s.source, "sample_rate_how": how})
    noted = any("workspace was saved at" in m for _src, m in notes)
    assert (r.sample_rate_hz, noted) == ((48_000_000, False) if how == "typed"
                                         else (24_576_000, True))


@pytest.mark.parametrize("kind", list(TAKES_RATE))
def test_a_source_without_how_reopens_at_its_saved_rate(kind, tmp_path):
    """A source from before the key passes its saved rate back, as it always did, and keeps it
    typed when the workspace is saved again."""
    opener, rate = TAKES_RATE[kind]
    s = opener(tmp_path)()
    old = {k: v for k, v in s.source.items() if k != "sample_rate_how"}
    r, notes = _reopened({**old, "sample_rate_hz": rate})
    assert (r.sample_rate_hz, r.source["sample_rate_how"]) == (rate, "typed")
    assert not any("sample_rate_how" in m or "saved at" in m for _src, m in notes)
    assert session_from_source(_saved(r.source)).sample_rate_hz == rate


def test_unknown_rate_how_reads_typed(tmp_path):
    s = _rewritten(tmp_path, 24_576_000)
    r, notes = _reopened({**s.source, "sample_rate_how": "measured"})
    assert r.sample_rate_hz == 48_000_000
    assert [m for _src, m in notes if "sample_rate_how" in m] == [
        "source sample_rate_how: 'measured' is not one of typed, declared, inferred, guessed; "
        "the saved rate is used as typed"]


# A factory that takes no rate, opened and then its file rewritten to read another rate.
_REWRITTEN_NO_RATE = {
    "vcd": (lambda t: _vcd_case(t, 48_000_000, "true", _TICKS["1ns"]),
            lambda t: _vcd_case(t, 48_000_000, "true", _TICKS["1ps"])),
    "analog-csv": (lambda t: _analog_case(t, 1e-9), lambda t: _analog_case(t, 1e-6)),
}


@pytest.mark.parametrize("kind", list(_REWRITTEN_NO_RATE))
@pytest.mark.parametrize("how", ["measured", "typed", None])
def test_a_factory_that_takes_no_rate_reads_its_files_whatever_the_how(kind, how, tmp_path):
    """A VCD or analog CSV reopens at the rate its file reads now, with the one rate-change note
    and no note on its how, whatever its `sample_rate_how` says, or when it has none."""
    first, then = _REWRITTEN_NO_RATE[kind]
    s = first(tmp_path)()
    now = then(tmp_path)().sample_rate_hz
    source = {k: v for k, v in s.source.items() if k != "sample_rate_how"}
    r, notes = _reopened(source if how is None else {**source, "sample_rate_how": how})
    assert r.sample_rate_hz == now != s.sample_rate_hz
    assert not any("sample_rate_how" in m for _src, m in notes)
    assert [m for _src, m in notes if "saved at" in m] == [
        f"the rate read from the files is now {now:,} Hz; the workspace was saved at "
        f"{s.sample_rate_hz:,} Hz"]


@pytest.mark.parametrize("how", [h for h in HOWS if h != "typed"])
def test_a_bin_source_reads_its_times_again_unless_its_rate_was_typed(how, tmp_path):
    """A `.bin` pair reopens as a digital CSV does: a saved rate that was not typed does not
    go back to the factory; the times are read again, and a rate read that differs from the
    saved one is noted once."""
    s = _bin_at(tmp_path)()
    assert (s.sample_rate_hz, s.source["sample_rate_how"]) == (48_000_000, "inferred")
    r, notes = _reopened({**s.source, "sample_rate_hz": 96_000_000, "sample_rate_how": how})
    assert r.sample_rate_hz == 48_000_000
    assert [m for _src, m in notes if "saved at" in m] == [
        "the rate read from the files is now 48,000,000 Hz; the workspace was saved at "
        "96,000,000 Hz"]


@pytest.mark.parametrize("extra", [{}, {"sample_rate_hz": -1}, {"sample_rate_how": "measured"},
                                   {"sample_rate_how": 5}, {"window": "x"}])
def test_an_unknown_source_type_is_refused_naming_it_first(extra):
    """A source of no known type is refused naming the type, before any rate or window is read
    or noted."""
    with import_notes.collect() as notes:
        with pytest.raises(ValueError, match="^unknown workspace source type: 'capture'$"):
            Session.from_source({"type": "capture", **extra})
    assert not notes


@pytest.mark.parametrize("value", [5, None, "", ["typed"], True])
def test_rate_how_that_is_not_text_is_refused(value, tmp_path):
    s = _rewritten(tmp_path, 48_000_000)
    with pytest.raises(ValueError, match="source sample_rate_how"):
        session_from_source({**s.source, "sample_rate_how": value})


def _saved_rate_cases():
    import boundary
    hi = int(MAX_RATE_HZ)
    return ([pytest.param(v, True, id=f"in-{v}") for v in boundary.inside(0, hi)]
            + [pytest.param(v, False, id=f"out-{untrusted.shown(v)}")
               for v in boundary.outside(0, hi)]
            + [pytest.param(v, v == 1.0 and not isinstance(v, bool), id=f"type-{v!r}")
               for v in boundary.WRONG_TYPES])


@pytest.mark.parametrize("value,reads", _saved_rate_cases())
def test_saved_rate_is_read_in_the_rate_domain(value, reads, tmp_path):
    """A saved rate in 0..MAX_RATE_HZ (a float with no fraction is a whole number) reads;
    any other is refused naming the field, before any file is read."""
    s = _rewritten(tmp_path, 48_000_000)
    source = {**s.source, "sample_rate_how": "inferred", "sample_rate_hz": value}
    if reads:
        assert session_from_source(source).sample_rate_hz == 48_000_000
    else:
        with pytest.raises(ValueError, match="source sample_rate_hz"):
            session_from_source(source)


def test_a_capture_made_from_another_keeps_how_its_rate_was_decided(tmp_path):
    case = Case(12_288_000, "t0", gaps="random", print="%g").build()
    cap = digital_csv.load_capture(case.write_csv(str(tmp_path / "cap.csv")), 1, 2)
    assert cap.rate_how == "guessed"
    assert {c.rate_how for c in (cap.subcapture(0, 100), cap.exchanged(),
                                 transitions.delay_capture(cap, 7))} == {"guessed"}
