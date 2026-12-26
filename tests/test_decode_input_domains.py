"""A decode-input setter admits exactly what a workspace reopen restores, read from one table
(`session.DECODE_INPUT_DOMAINS`), and the Stream Sync Point choice is one value (a manual row,
or Auto) whose session state equals its reopen's.

- Every setter field (the region setters' section and column count included), crossed with `hostile_values.ARGS` and the values around each range,
  with and without a config CSV: the setter accepts a value iff the workspace's reader of the
  same field reads it, stores it unmasked, and an accepted value reopens equal; a refused
  one raises ValueError naming the field and changes nothing.
- The SSP grid (a capture whose SSPA can anchor the phase, and one whose wire anchors it) ×
  (manual, clear, step, manual then clear, manual then remove the CSV then clear) × (the CSV
  on the whole capture, on the first region) × (each step direct, through fork and adopt):
  (ssp_row, ssp_locked_from_sspa, audio count) in the session equal those after a reopen of
  its source.
"""

from decimal import Decimal
from fractions import Fraction

import numpy as np
import pytest
from hostile_values import ARGS
from test_sspa_ssp_lock import _SAMPLES, _slice_from

import swi3s_studio.session as S
from swi3s_studio import untrusted, workspace
from swi3s_studio.model.bus_config import BusConfig
from swi3s_studio.session import DECODE_INPUT_DOMAINS, Session

_OVERLAY_READ = dict((key, read) for key, read, *_ in workspace._ROW_LISTS)["overlay"]
_EDGES = (-2, -1, 0, 1, 5, 11, 12, 255, 256, 300, 2 ** 31 - 1, 2 ** 32 - 1, 2 ** 40,
          2 ** 63 - 1)
_ODD = (True, False, 2.0, 2.7, 8.7, "7", "0", None, float("inf"), float("nan"), np.int64(-1),
        np.int64(3), np.uint8(2), np.bool_(True))
_VALUES = tuple(dict.fromkeys(ARGS + _EDGES)) + _ODD
_BASE = {"section": 0, "device": 1, "address": 0x2090, "value": 3}


@pytest.fixture(scope="module")
def demo_csv(tmp_path_factory):
    from swi3s_studio.model.bus_config import demo_config
    return demo_config().to_csv_file(str(tmp_path_factory.mktemp("cfg") / "cfg.csv"))


def _reopen(s: Session) -> Session:
    """The Session a workspace reopen of `s` builds: its source, then its overlay as the
    workspace reads and applies it."""
    back = Session.from_source(dict(s.source))
    rows = [_OVERLAY_READ([sec, d, a, v]) for (sec, d, a), v in s.register_overrides.items()]
    back.set_register_overrides({(r[0], r[1], r[2]): r[3] for r in rows if r is not None})
    return back


def _restores(field: str, v) -> bool:
    if field == "columns":                       # None or 0 (no pin), or a width the decode takes
        got = 0 if v is None else untrusted.whole(v, 0, S._MAX_COLUMNS)
        return got is not None and got != 1
    return untrusted.whole(v, *DECODE_INPUT_DOMAINS[_DOMAIN.get(field, field)]) is not None


# The region setters' arguments: (setter field, its DECODE_INPUT_DOMAINS row).
_DOMAIN = {"pin_section": "section", "csv_section": "section"}


def _shown(v) -> str:
    return untrusted.shown(v)


@pytest.mark.parametrize("csv", [False, True], ids=["no-csv", "csv"])
@pytest.mark.parametrize("v", _VALUES, ids=_shown)
@pytest.mark.parametrize("field", ["ssp_row", "section", "device", "address", "value",
                                   "pin_section", "columns", "csv_section"])
def test_a_setter_admits_what_the_reopen_restores(demo_csv, field, v, csv):
    s = Session.from_demo(32, phy=2, config_csv=demo_csv if csv else "")
    before = (dict(s.source), dict(s.register_overrides), s.ssp_row)
    if field == "ssp_row":
        def call():
            s.set_ssp_row(v)
    elif field in ("pin_section", "columns", "csv_section"):
        _check_region_setter(s, demo_csv, field, v, before)
        return
    else:
        key = dict(_BASE, **{field: v})

        def call():
            s.set_register_override(key["section"], key["device"], key["address"],
                                    key["value"])
    if not _restores(field, v):
        with pytest.raises(ValueError, match=r"SSP row|section|device|address|value"):
            call()
        assert (dict(s.source), dict(s.register_overrides), s.ssp_row) == before
        return
    call()
    back = _reopen(s)
    if field == "ssp_row":
        assert s.ssp_row == back.ssp_row == (int(v) if int(v) >= 0 else back.ssp_row)
    else:
        want = {(key["section"], key["device"], key["address"]): int(key["value"])}
        assert s.register_overrides == back.register_overrides == want


def _check_region_setter(s: Session, csv_path: str, field: str, v, before) -> None:
    """force_column_count_in(section, columns) and apply_config_csv_in(section, path): a value
    the reopen restores is stored as it reopens, any other raises ValueError naming the field
    and changes nothing."""
    if field == "csv_section":
        def call():
            s.apply_config_csv_in(v, csv_path)
    else:
        def call():
            s.force_column_count_in(*((v, 8) if field == "pin_section" else (0, v)))
    if not _restores(field, v):
        with pytest.raises(ValueError, match="section" if field != "columns" else "column count"):
            call()
        assert (dict(s.source), dict(s.register_overrides), s.ssp_row) == before
        return
    call()
    back = _reopen(s)
    if field == "csv_section":
        assert s.csv_sections == back.csv_sections == {int(v): csv_path}
    else:
        assert s.forced_column_sections == back.forced_column_sections
        assert s.forced_column_sections == ({int(v): 8} if field == "pin_section" else
                                            {0: int(v)} if v is not None and int(v) else {})


def test_the_bulk_override_setter_reads_the_same_table():
    """set_register_overrides refuses an entry the reopen would drop, before storing any."""
    s = Session.from_demo(32, phy=2)
    for bad in ({(0, 1, 0x2090): 256}, {(0, 12, 0x2090): 1}, {(-1, 1, 0x2090): 1},
                {(0, 1, 2 ** 32): 1}, {(0, 1, 0x2090): True}):
        with pytest.raises(ValueError):
            s.set_register_overrides(bad)
        assert s.register_overrides == {}


def test_moving_a_row_of_the_table_moves_the_setter_and_the_reader_together(monkeypatch):
    monkeypatch.setitem(DECODE_INPUT_DOMAINS, "value", (0, 0x7F))
    s = Session.from_demo(32, phy=2)
    with pytest.raises(ValueError, match="value"):
        s.set_register_override(0, 1, 0x2090, 0x80)
    assert _OVERLAY_READ([0, 1, 0x2090, 0x80]) is None
    s.set_register_override(0, 1, 0x2090, 0x7F)


# ---- the SSP choice: session = reopen ----

@pytest.fixture(scope="module")
def ssp_captures(tmp_path_factory):
    full = Session.from_demo(_SAMPLES, phy=2, cold_start=True)
    seg = full.segments[-1]
    cfg, _n = BusConfig.from_decoder_config(
        full.config_dataports_at(int(seg["start_sample"]) + 60000))
    path = str(tmp_path_factory.mktemp("ssp") / "cfg.csv")
    cfg.to_csv_file(path)
    partial = _slice_from(full.capture, int(seg["start_sample"]) + 20000)
    return {"sspa": partial, "wire": full.capture}, path


def _ssp_state(s: Session):
    return s.ssp_row, s.ssp_locked_from_sspa, s.audio_count


def _remove_csv(s: Session) -> None:
    if s.csv_sections:
        s.apply_config_csv_in(0, None)
    else:
        s.apply_config_csv(None)


_ACTIONS = {
    "manual": [lambda s: s.set_ssp_row(5)],
    "clear": [lambda s: s.set_ssp_row(-1)],
    "step": [lambda s: s.set_ssp_row(max(0, s.ssp_row) + 1)],
    "manual-then-clear": [lambda s: s.set_ssp_row(5), lambda s: s.set_ssp_row(-1)],
    "manual-remove-csv-clear": [lambda s: s.set_ssp_row(5), _remove_csv,
                                lambda s: s.set_ssp_row(-1)],
    "manual-remove-csv-clear-hub": [lambda s: s.set_ssp_row(5), _remove_csv,
                                    lambda s: s.set_ssp_row(-1),
                                    lambda s: s.set_hub_depths({1: 2})],
}


def _run(s: Session, step, through: str) -> None:
    if through == "direct":
        step(s)
    else:                                        # the UI's route: a fork, then adopt
        fork = s.fork()
        step(fork)
        s.adopt(fork)


@pytest.mark.parametrize("through", ["direct", "fork"])
@pytest.mark.parametrize("route", ["global", "region"])
@pytest.mark.parametrize("action", list(_ACTIONS))
@pytest.mark.parametrize("kind", ["sspa", "wire"])
def test_the_ssp_choice_in_the_session_equals_its_reopen(ssp_captures, kind, action, route,
                                                         through):
    """Clear returns to Auto: the SSPA's anchor where the capture has one, as a reopen
    derives it, else the decode start; with the config CSV imposed on the whole capture or on
    the first region, removed or kept, each step taken directly or through fork and adopt."""
    caps, path = ssp_captures
    imposed = {"config_csv": path} if route == "global" else {"csv_sections": {0: path}}
    s = Session(caps[kind], **imposed)
    for step in _ACTIONS[action]:
        _run(s, step, through)
    back = Session(caps[kind], config_csv=s.source.get("config_csv", ""),
                   csv_sections=S._csv_section_entries(s.source),
                   ssp_row=s.source.get("ssp_row", -1))
    if s.hub_depths:                             # saved with the workspace, applied after
        back.set_hub_depths(dict(s.hub_depths))
    assert _ssp_state(s) == _ssp_state(back)


def test_clear_right_after_the_sspa_lock_changes_nothing(ssp_captures):
    caps, path = ssp_captures
    s = Session(caps["sspa"], config_csv=path)
    assert s.ssp_locked_from_sspa
    before = _ssp_state(s)
    s.set_ssp_row(-1)
    assert _ssp_state(s) == before


@pytest.mark.parametrize("given,forced,noted", [
    (None, 0, False), (0, 0, False), (2, 2, False), (32, 32, False), (2.0, 2, False),
    (1, 0, True), (33, 0, True), (2 ** 64, 0, True), (np.int64(8), 8, False),
    (np.uint8(1), 0, True)], ids=str)
def test_a_forced_column_count_is_none_zero_or_in_range(given, forced, noted):
    """Session(forced_column_count) and api.decode take None or 0 as detect, 2..32 as the
    count; a whole count outside 2..32 is detected with a note."""
    from swi3s_studio import api, import_notes
    cap = Session.from_demo(32).capture
    with import_notes.collect() as notes:
        s = Session(cap, forced_column_count=given)
        api.decode(cap.sample_source(), starts_at_cold_start=False,
                   forced_column_count=given)
    assert s._forced_column_count == forced
    assert any("forced column count" in n.message for n in notes) == noted


@pytest.mark.parametrize("given", [True, np.bool_(True), 2.5, "8", [8]], ids=str)
def test_a_forced_column_count_that_is_no_whole_number_is_refused(given):
    from swi3s_studio import api
    cap = Session.from_demo(32).capture
    with pytest.raises(ValueError, match="forced column count"):
        Session(cap, forced_column_count=given)
    with pytest.raises(ValueError, match="forced column count"):
        api.decode(cap.sample_source(), starts_at_cold_start=False, forced_column_count=given)


_COUNTS = [None, 0, 1, 2, 16, 32, 33, -1, 2 ** 64, 2.0, 8.7, True, "8", np.int64(8),
           np.uint8(1), Fraction(8), Decimal(8)]


def test_a_region_column_pin_takes_what_a_forced_column_count_takes():
    """force_column_count_in and a reopened pin read the one column-count rule: a count the
    decode reads as detect with a note, or refuses, the setter refuses with the same message
    and the reopen leaves out with the field's note; None and 0 remove the pin, silently on a
    reopen, and a count in 2..32 sets it."""
    from swi3s_studio import import_notes
    s = Session.from_demo(32)
    for given in _COUNTS:
        with import_notes.collect() as notes:
            try:
                read, problem = S.checked_forced_column_count(given, "decode"), None
            except ValueError as e:
                read, problem = None, str(e)
        problem = problem or next((n.message.split(";")[0] for n in notes), None)
        with import_notes.collect() as notes:
            reopened = Session(s.capture, source={"type": "test"},
                               forced_column_sections={0: given})
        pin_notes = [n.message for n in notes
                     if "forced column count" in n.message or "forced_column_sections" in n.message]
        if problem is None:
            s.force_column_count_in(0, given)
            assert s.forced_column_sections.get(0, 0) == read, given
            assert reopened.forced_column_sections.get(0, 0) == read and not pin_notes, given
            continue
        before = dict(s.forced_column_sections)
        with pytest.raises(ValueError) as err:
            s.force_column_count_in(0, given)
        assert str(err.value) == problem and s.forced_column_sections == before, given
        assert reopened.forced_column_sections == {}, given
        assert [m for m in pin_notes if m.startswith("forced_column_sections: 1 entry")], given


_SETTER_FIELDS = ("ssp_row", "section", "device", "address", "value")


@pytest.mark.parametrize("field", _SETTER_FIELDS)
def test_the_decode_input_table_drives_the_setters_boundaries(field):
    """For each DECODE_INPUT_DOMAINS row a setter reads, `boundary.inside` is accepted and
    `boundary.outside` and the wrong types are refused (a float with no fraction is a whole
    number, as the workspace reads it)."""
    import boundary
    lo, hi = DECODE_INPUT_DOMAINS[field]
    s = Session.from_demo(32, phy=2)

    def call(v):
        if field == "ssp_row":
            s.set_ssp_row(v)
        else:
            key = dict(_BASE, **{field: v})
            s.set_register_override(key["section"], key["device"], key["address"],
                                    key["value"])
    for v in boundary.inside(lo, hi):
        call(v)
    for v in boundary.outside(lo, hi) + [w for w in boundary.WRONG_TYPES
                                         if not isinstance(w, float)]:
        with pytest.raises(ValueError):
            call(v)


@pytest.mark.parametrize("key", [5, (0, 1), (0, 1, 2, 3), "abc"], ids=str)
def test_a_what_if_key_that_is_not_a_triple_is_refused_naming_it(key):
    s = Session.from_demo(32, phy=2)
    with pytest.raises(ValueError, match="register override key"):
        s.set_register_overrides({key: 1})
    assert s.register_overrides == {}


def test_the_column_roles_read_the_grid_of_every_demo():
    """timing_column_roles reads the grid at a sample and with none, on each PHY."""
    for phy in (1, 2, 3):
        s = Session.from_demo(64, phy=phy, cold_start=True)
        assert s.timing_column_roles(None)
        assert s.timing_column_roles(int(s.segments[-1]["start_sample"]) + 100)
