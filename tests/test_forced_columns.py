"""Config-CSV import geometry, and the region-scoped forced column count.

1. **Config CSV import geometry.** The capture frames its rows under an imported config
   CSV as without one: the cold-start Safe-Lock seed `_configure_phy` stores,
   the column detector, and the commits. The CSV's count frames only a leading window that
   holds no CRC-valid command at any count, and the grid of a section running the CSV's
   ports (sized `max(column_count, furthest placed cell + 1)`) spans the CSV's columns.

2. **Region-scoped pin.** `Session.force_column_count_at` overrides the width of one
   config region (for geometry the wire never carried, or a mis-locked blind detection),
   leaving the other regions at their own widths.
"""
import json

import pytest
import swi3score
from config_text import text_of

from swi3s_studio.session import Session

pytestmark = pytest.mark.gui

CSV_COLUMNS = 16          # NumColumns_REG 15 -> 16 columns


def _write_config_csv(path, *, columns=CSV_COLUMNS, second_port=True):
    """A minimal v3 config CSV: two 3-channel ports, DP1 optional.

    With DP1 the furthest placed cell is column 15, so a collapsed grid still spans 16.
    Dropping DP1 moves the furthest cell to column 6, so a collapsed grid spans 7.
    """
    enable = "0b111,0b111" if second_port else "0b111,0b0"
    rows = [
        "AppVersion,3.0.10",
        f"NumColumns_REG,{columns - 1}",
        "SkippingDenominator_REG,1",
        "PHY3Enabled,False",
        "S0Width,1",
        "S1TailWidth_REG,0",
        "EnforceS1Handover,True",
        "CDS_BitWidth_REG,0",
        "CDS_GuardEnabled_REG,False",
        "CDS_GuardPolarity_REG,False",
        "CDS_TailWidth_REG,0",
        "EnforceCDSHandover,False",
        "RowRate,3072.0",
        "Description,\"forced-column-count directed test\"",
        "RowsToDraw,8",
        "DeviceNumber_REG," + ",".join(["0"] * 12),
        "ManagerDataport," + ",".join(["False"] * 12),
        f"EnableCh_REG,{enable}," + ",".join(["0b0"] * 10),
        "SampleSize_REG," + ",".join(["0"] * 12),
        "SampleGrouping_REG,1,1," + ",".join(["0"] * 10),
        "ChannelGrouping_REG,2,2," + ",".join(["0"] * 10),
        "Spacing_REG," + ",".join(["0"] * 12),
        "Interval_REG,11,11," + ",".join(["0"] * 10),
        "Offset_REG," + ",".join(["0"] * 12),
        "HorizontalStart_REG,4,13," + ",".join(["0"] * 10),
        "HorizontalCount_REG,2,2," + ",".join(["0"] * 10),
        "TailWidth_REG," + ",".join(["0"] * 12),
        "BitWidth_REG," + ",".join(["0"] * 12),
        "SkippingNumerator_REG," + ",".join(["0"] * 12),
        "PortDirection_REG," + ",".join(["False"] * 12),
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return str(path)


def _grid_width(session, sample):
    """What the Bus Grid actually draws: max(axis width, furthest placed cell + 1).

    Mirrors GridView.set_cells so the assertion is about the rendered grid, not just a
    session attribute.
    """
    cells = session.grid_cells_at(int(sample), 8)
    axis = int(session.column_count_at(int(sample)))
    return max(axis, max((c["col"] for c in cells), default=-1) + 1)


# --------------------------------------------------------------------------
# 1. Config CSV import and the Safe-Lock seed
# --------------------------------------------------------------------------

def test_config_csv_import_decodes_at_the_csv_width(tmp_path):
    """A capture with no bring-up whose first rows hold no CRC-valid command at any count
    decodes at an imported config CSV's column count."""
    from test_session_guessed_framing_warning import _noise_capture
    csv = _write_config_csv(tmp_path / "cfg.csv")
    s = Session(_noise_capture(), source={"type": "test"})
    assert [seg["column_count"] for seg in s.segments] != [CSV_COLUMNS]
    s.apply_config_csv(csv)
    assert s.column_count == CSV_COLUMNS
    assert [seg["column_count"] for seg in s.segments] == [CSV_COLUMNS]


@pytest.mark.parametrize("phy", [2, 1])
def test_a_capture_framed_at_another_count_keeps_its_frames_and_names_both(tmp_path, phy):
    """A capture with no bring-up whose commands frame its first rows at another count than
    an imported config CSV's is framed as without the CSV, and a `csv-geometry` guess names
    both counts."""
    csv = _write_config_csv(tmp_path / "cfg.csv")
    s = Session.from_demo(48, phy=phy, cold_start=False)
    before = [seg["column_count"] for seg in s.segments]
    assert before[0] != CSV_COLUMNS
    s.apply_config_csv(csv)
    assert [seg["column_count"] for seg in s.segments] == before
    [g] = [g for g in s.decoder.guesses() if g["site"] == "csv-geometry"]
    assert g["what"] == str(before[0]) and f"{CSV_COLUMNS}-column rows" in g["basis"]


@pytest.mark.parametrize("decode_audio", [True, False])
def test_csv_geometry_is_recorded_only_by_a_decode_of_the_ports(tmp_path, decode_audio):
    """`csv-geometry` names the count a config CSV's ports are decoded at, so a decode with
    decode_audio off, which decodes no port, does not record it."""
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.config_text = text_of(str(_write_config_csv(tmp_path / "cfg.csv")))
    st.decode_audio = decode_audio
    d = swi3score.Decoder(swi3score.MemorySampleSource(swi3score.make_demo_levels(48),
                                                       98_304_000, 4), st)
    d.run()
    assert d.segments()[0]["column_count"] != CSV_COLUMNS
    assert ("csv-geometry" in {g["site"] for g in d.guesses()}) == decode_audio


def test_config_csv_import_keeps_the_safe_lock_seed(tmp_path):
    """The Safe-Lock count a Cold Start selected frames its rows under an imported config
    CSV as without one, and the wire's NumColumns commits frame the rows after them."""
    csv = _write_config_csv(tmp_path / "cfg.csv")
    s = Session.from_demo(48, phy=2, cold_start=True)
    before = [seg["column_count"] for seg in s.segments]
    assert s._forced_column_count == 2 and before == [2, 8, 16]
    s.apply_config_csv(csv)
    assert s._forced_column_count == 2
    assert [seg["column_count"] for seg in s.segments] == before


def test_config_csv_import_does_not_collapse_the_grid(tmp_path):
    """A 16-column config draws as 16 columns.

    DP1 is disabled so the furthest placed cell is column 6; the grid must still be sized
    by the CSV's 16, not that cell (7).
    """
    csv = _write_config_csv(tmp_path / "cfg.csv", second_port=False)
    s = Session.from_demo(48, phy=2, cold_start=False)
    s.apply_config_csv(csv)
    [section] = [g for g in s.segments if g["config_source"] == "whole"]
    sample = int(section["start_sample"]) + 1000
    assert _grid_width(s, sample) == CSV_COLUMNS


def test_config_csv_import_keeps_commands_decodable(tmp_path):
    """After a CSV import, every command the wire sends at the CSV's width decodes
    CRC-valid and unchanged: pins the parse, not just the geometry.

    The wire's geometry frames every region; the CSV's ports run in the region at its width.
    """
    s = Session.from_demo(48, phy=2, cold_start=True)
    lo, hi = (int(s.segments[i]["start_sample"]) for i in (1, 2))
    assert int(s.segments[1]["column_count"]) == 8

    def in_region(cmds):
        return [(c["command"], int(c["start_sample"])) for c in cmds
                if lo <= int(c["start_sample"]) < hi and c.get("crc_valid", True)]

    expected = in_region(s.commands)
    assert expected and all(c.get("crc_valid", True) for c in s.commands
                            if lo <= int(c["start_sample"]) < hi)
    s.apply_config_csv(_write_config_csv(tmp_path / "cfg.csv", columns=8, second_port=False))
    assert in_region(s.commands) == expected


def test_cold_start_without_csv_still_seeds_safe_lock():
    """Without a CSV the cold start still seeds the Safe-Lock width, so the blind
    detector cannot mis-lock on a tightly-packed layout."""
    s = Session.from_demo(48, phy=2, cold_start=True)
    assert s._forced_column_count == 2
    assert [seg["column_count"] for seg in s.segments][0] == 2


def test_dlv_still_forces_its_own_column_count():
    """PHY3 returns before the FBCSE branch and must keep forcing its recovered width —
    the DlvSampleSource subdivides each row by it."""
    s = Session.from_demo(48, phy=3, cold_start=True)
    assert s._forced_column_count == 4


# --------------------------------------------------------------------------
# 2. Region-scoped pin
# --------------------------------------------------------------------------

def test_force_column_count_pins_only_the_cursor_region():
    """Pinning one region leaves the earlier ones at the width read off the wire."""
    s = Session.from_demo(48, phy=2, cold_start=True)
    assert len(s.segments) >= 2, "need a multi-geometry capture"
    first_width = int(s.segments[0]["column_count"])
    sample = int(s.segments[1]["start_sample"]) + 500

    sect = s.force_column_count_at(sample, 12)

    assert sect == 1
    assert int(s.segments[0]["column_count"]) == first_width, "region 0 must be untouched"
    assert 12 in [int(x["column_count"]) for x in s.segments]


def test_force_column_count_reports_the_pin_back():
    s = Session.from_demo(48, phy=2, cold_start=True)
    sample = int(s.segments[1]["start_sample"]) + 500
    s.force_column_count_at(sample, 12)
    assert s.forced_column_count_at(sample) == 12


def test_force_column_count_zero_removes_the_pin():
    s = Session.from_demo(48, phy=2, cold_start=True)
    before = [int(x["column_count"]) for x in s.segments]
    sample = int(s.segments[1]["start_sample"]) + 500
    s.force_column_count_at(sample, 12)
    assert [int(x["column_count"]) for x in s.segments] != before
    s.force_column_count_at(sample, 0)
    assert [int(x["column_count"]) for x in s.segments] == before
    assert s.forced_column_sections == {}


def test_clear_forced_column_sections_restores_the_wire_geometry():
    s = Session.from_demo(48, phy=2, cold_start=True)
    before = [int(x["column_count"]) for x in s.segments]
    s.force_column_count_at(int(s.segments[1]["start_sample"]) + 500, 12)
    s.clear_forced_column_sections()
    assert [int(x["column_count"]) for x in s.segments] == before
    assert s.source.get("forced_column_sections") is None


def test_force_column_count_rejects_an_illegal_width():
    s = Session.from_demo(48, phy=2, cold_start=True)
    with pytest.raises(ValueError):
        s.force_column_count_at(int(s.segments[0]["start_sample"]), 33)
    with pytest.raises(ValueError):
        s.force_column_count_at(int(s.segments[0]["start_sample"]), 1)


def test_repinning_the_same_width_is_a_no_op():
    """Setting a pin to its current value does not re-decode (mirrors set_ssp_row /
    set_register_overrides)."""
    s = Session.from_demo(48, phy=2, cold_start=True)
    sample = int(s.segments[1]["start_sample"]) + 500
    s.force_column_count_at(sample, 12)
    decoder_before = s.decoder
    s.force_column_count_at(sample, 12)
    assert s.decoder is decoder_before, "unchanged pin should skip the re-decode"


def test_pin_survives_a_workspace_round_trip():
    """The pin changes the DECODE, so a reopen has to carry it into run() — and the
    descriptor round-trips through JSON, which turns the int section keys into strings.
    """
    s = Session.from_demo(48, phy=2, cold_start=True)
    sample = int(s.segments[1]["start_sample"]) + 500
    s.force_column_count_at(sample, 12)
    live = [int(x["column_count"]) for x in s.segments]

    reopened = Session.from_source(json.loads(json.dumps(s.source)))

    assert reopened.forced_column_sections == {1: 12}
    assert [int(x["column_count"]) for x in reopened.segments] == live


def test_timeline_label_carries_the_forced_badge_of_a_pinned_section():
    """A pinned section is recorded, and the timeline label of a forced band reads
    '(forced)'; an unforced one does not."""
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.timeline import TimelineRibbon

    QApplication.instance() or QApplication([])
    s = Session.from_demo(48, phy=2, cold_start=True)
    sample = int(s.segments[1]["start_sample"]) + 500
    sect = s.force_column_count_at(sample, 12)
    assert s.forced_column_sections == {sect: 12}

    tl = TimelineRibbon()
    assert tl._segment_label(sect, 12, True) == "12-col (forced)"
    assert tl._segment_label(sect, 12, False) == "12-col"
    assert tl._segment_label(sect, 12, True, number=2) == "12-col 2 (forced)"


def test_forced_outline_is_confined_to_the_pinned_region():
    """Render check: the '(forced)' outline must cover the pinned band and nothing else.

    The outline is drawn with drawRect, which FILLS with the painter's current brush.
    Diffing a forced against an unforced render localises the pixels the flag changes,
    without asserting on a theme colour.
    """
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui.timeline import TimelineRibbon

    QApplication.instance() or QApplication([])

    def render(forced):
        tl = TimelineRibbon()
        tl.resize(900, 92)
        segs = [{"start_sample": 0, "column_count": 2, "row_base": 0},
                {"start_sample": 500_000, "column_count": 12, "row_base": 100}]
        if forced:
            segs[1]["forced"] = True
        # set_events before set_segments: only set_events resets the view window
        # (load_session uses the same order).
        tl.set_events([{"start_sample": 0}, {"start_sample": 999_999}], 1_000_000)
        tl.set_segments(segs, 1_000_000)
        return tl, tl.grab().toImage()

    tl, plain = render(False)
    _, forced = render(True)

    diff_x = [x for y in range(plain.height()) for x in range(plain.width())
              if plain.pixelColor(x, y) != forced.pixelColor(x, y)]
    assert diff_x, "the forced flag changed nothing on screen"

    band_start = tl._x_for(500_000)
    track_right = tl._track_rect().right()
    assert min(diff_x) >= band_start - 2, (
        f"outline starts at x={min(diff_x)}, before the pinned band at x={band_start}")
    assert max(diff_x) <= track_right + 2


def test_menu_action_pins_the_cursor_region_and_labels_it():
    """The whole feature through the real UI: Analyzer ▸ Force Column Count re-decodes
    off the GUI thread, and when it lands the timeline band says '(forced)'.

    Covers the wiring: main_window tags the band segments, the async `done` callback
    runs, and an untouched region keeps its own label.
    """
    import time

    from PySide6.QtWidgets import QApplication, QInputDialog

    from swi3s_studio.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    try:
        w.load_session(Session.from_demo(48, phy=2, cold_start=True))
        app.processEvents()
        assert len(w._session.segments) >= 2
        w.cursor.set_sample(int(w._session.segments[1]["start_sample"]) + 500)
        app.processEvents()

        original = QInputDialog.getInt
        QInputDialog.getInt = staticmethod(lambda *a, **k: (12, True))
        try:
            w.force_column_count()
            deadline = time.time() + 60
            while getattr(w, "_load_thread", None) is not None and time.time() < deadline:
                app.processEvents()
                time.sleep(0.01)
            app.processEvents()
        finally:
            QInputDialog.getInt = original

        assert w._session.forced_column_sections == {1: 12}
        bands = w._timeline._segments
        labels = [w._timeline._segment_label(i, int(b["column_count"]),
                                             bool(b.get("forced")))
                  for i, b in enumerate(bands)]
        assert "12-col (forced)" in labels
        assert not bands[0].get("forced"), "an untouched region must not read as forced"
    finally:
        w.join_worker_threads()


def test_pin_applies_to_an_imported_csv_region(tmp_path):
    """The two halves together: import a CSV, then pin the region to its width."""
    csv = _write_config_csv(tmp_path / "cfg.csv", second_port=False)
    s = Session.from_demo(48, phy=2, cold_start=True)
    s.apply_config_csv(csv)
    sample = int(s.segments[0]["start_sample"]) + 1000
    s.force_column_count_at(sample, CSV_COLUMNS)
    assert s.forced_column_count_at(sample) == CSV_COLUMNS
    assert _grid_width(s, sample) == CSV_COLUMNS


# ------------------------------------------------ a caller's forced count, decode_capture

@pytest.mark.parametrize("with_csv", [False, True], ids=["safe-lock seed", "config csv"])
def test_a_callers_forced_count_outranks_the_safe_lock_seed_and_a_config_csv(tmp_path, with_csv):
    """decode_capture and api.decode agree: the caller's count is the decode's, over the
    Safe-Lock width the capture's bring-up recovered, with a config CSV of another width or
    without; without the caller's count the Safe-Lock width seeds the decode either way."""
    from swi3s_studio import api
    cap = Session.from_demo(48, phy=2, cold_start=True).capture
    csv = _write_config_csv(tmp_path / "cfg.csv") if with_csv else ""
    s = Session(cap, forced_column_count=8, config_csv=csv)
    assert s._forced_column_count == 8
    assert s.segments[0]["column_count"] == 8
    assert api.decode_capture(cap, forced_column_count=8, config_csv=csv).commands == s.commands
    s.apply_config_csv(_write_config_csv(tmp_path / "again.csv", columns=12))
    assert s._forced_column_count == 8 and s.segments[0]["column_count"] == 8
    assert Session(cap, config_csv=csv)._forced_column_count == 2
