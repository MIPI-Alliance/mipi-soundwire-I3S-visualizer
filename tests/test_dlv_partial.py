"""Partial DLV (PHY3) capture detection: a mid-stream differential capture with no
cold-start bring-up is recognised as DLV, loaded at the true sample rate, and its
column count blind-detected — so RSPs, CDS and the recovered clock come out without
the §5.1.2 PHY-select ever being on the wire. Complements the FBCSE partial path. A pair
sampled too slowly for one sample per DLV UI is not decoded as DLV and says so, and a DLV
TX-map region ends at the last recovered Row Sync Point. Detection needs both min_valid
CRC-valid commands and a valid ratio of min_valid_ratio, and a caller's forced column count
wins over the detected one, as a Force Column Count pin on the first section does (the row
phase derived at the pinned count, no guess note); the rate reader raises ValueError
naming the file for a CSV it cannot read as text, reads the times in the header's Time unit,
and stops at the first blank row. A pair is complementary while at most 0.5 % of its edges
are missing or sit on another sample.

Run: python3 -m pytest tests/test_dlv_partial.py -q
"""
import os
import tempfile

import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.analysis import dlv_detect
from swi3s_studio.ingest import raw_export, transitions
from swi3s_studio.ingest.capture import Capture
from swi3s_studio.session import Session


def test_a_differential_pair_is_a_pair():
    dlv = transitions.demo_capture(200, phy=3)             # differential pair
    fbcse = transitions.demo_capture(200, phy=2)           # forwarded clock + NRZS data
    assert dlv_detect.is_pair(dlv)
    assert not dlv_detect.is_pair(fbcse)


def test_detect_columns_on_partial_dlv():
    cap = transitions.demo_capture(400, phy=3)
    pick = dlv_detect.detect_columns(cap)
    assert pick.columns == 4 and pick.evidence             # the demo starts in Safe-Lock-4
    assert pick.inverted is False                          # not DP/DN-swapped


def test_detect_handles_swapped_dp_dn():
    """A DP/DN-swapped capture inverts every logical level, so the CDS/8b10b fail at the
    default polarity; detection must try the flipped polarity and report inverted=True
    (still recovering the same column count)."""
    cap = transitions.demo_capture(400, phy=3)
    swapped = Capture(cap.clock_edges, cap.data_edges,
                      not cap.initial_clock, not cap.initial_data, cap.sample_rate_hz, source="test")
    pick = dlv_detect.detect_columns(swapped)
    assert pick.inverted is True and pick.evidence and pick.columns == 4


def test_from_digital_csv_dlv_swapped():
    """A swapped DLV edge CSV still loads as DLV: the polarity is auto-corrected at
    ingest (dlv_detected reports it inverted), the swap is the first import note, the rest
    being the join notes of a file that cannot say it starts at reset, and commands come
    out CRC-valid."""
    cap = transitions.demo_capture(400, phy=3)
    swapped = Capture(cap.clock_edges, cap.data_edges,
                      not cap.initial_clock, not cap.initial_data, cap.sample_rate_hz, source="test")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "swapped_dlv.csv")
        raw_export.export_csv(swapped, p, clock_name="DN", data_name="DP")  # wires reversed
        with import_notes.collect() as notes:
            s = Session.from_digital_csv(p, 1, 2)
    swap = ("swapped_dlv.csv", "the differential pair's two channels are swapped (DN on the "
                               "clock channel); they are read the other way round")
    assert swap in [(n.source, n.message) for n in notes], notes
    assert all("does not hold its" in n.message or "descrambler settles" in n.message
               or "may run unseen" in n.message
               or n.message.startswith(f"the times sit on the {cap.sample_rate_hz:,} Hz grid")
               for n in notes if (n.source, n.message) != swap), notes
    assert s.sample_rate_hz == cap.sample_rate_hz
    assert s.is_dlv and s.dlv_detected[1] is True
    assert s.commands and all(c["crc_valid"] for c in s.commands)


def test_from_digital_csv_auto_detects_dlv():
    """The headline path: a partial DLV capture as a Logic edge CSV loads straight
    through Session.from_digital_csv as DLV — RSPs, CDS-driven CRC-valid commands,
    the recovered clock, and the 16-column geometry, with no cold start."""
    cap = transitions.demo_capture(400, phy=3)
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "partial_dlv.csv")
        raw_export.export_csv(cap, p, clock_name="SW_CLK", data_name="SW_DATA")
        s = Session.from_digital_csv(p, 1, 2)
    assert s.is_dlv
    assert s.dlv_detected[0] in (2, 4, 8, 16)
    # The detection is not a decode input: the source descriptor does not carry it.
    assert not {"dlv", "dlv_columns", "dlv_inverted"} & set(s.source)
    assert s.sample_rate_hz == cap.sample_rate_hz           # true rate, not the UI rate
    assert s.column_count == 16                             # commits Safe-Lock -> 16
    assert s.commands and all(c["crc_valid"] for c in s.commands)
    rc = s.recovered_clock()
    assert rc is not None and rc[0].size > 0 and rc[1] > 0.0   # RSP samples + recovered UI


def test_session_autodetects_partial_dlv():
    """Any source (not just the CSV importer) auto-detects a partial DLV capture: a
    complementary pair with no cold-start decodes through the recovered-clock path."""
    s = Session(transitions.demo_capture(600, phy=3))          # no dlv= -> auto-detect
    assert s.is_dlv and s.column_count == 16
    assert s.commands and all(c["crc_valid"] for c in s.commands)
    assert not Session(transitions.demo_capture(200, phy=2)).is_dlv   # FBCSE not misdetected


def test_sal_roundtrip_redetects_dlv():
    """Exporting a partial DLV capture to .sal and re-importing must decode
    (the DLV auto-detection runs in the Session ctor, so it covers .sal / .bin, not just
    the CSV importer)."""
    s = Session(transitions.demo_capture(600, phy=3))
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "rt.sal")
        s.export_sal(p, clock_name="DP", data_name="DN")
        s2 = Session.from_sal(p, 0, 1)
    assert s2.is_dlv and s2.column_count == 16
    assert s2.commands and all(c["crc_valid"] for c in s2.commands)


def test_tx_raster_dlv_cds_at_column_2():
    """Show Toggles (TX map) for a DLV capture's operational region flags the CDS at
    Column 2 and draws the full operational width — not the CDS at col 0 with a shifted
    frame."""
    s = Session(transitions.demo_capture(600, phy=3))
    r = s.tx_raster(0, 6, s.sample_at_bus_row(int(s.segments[-1]["row_base"]) + 200))
    assert r["column_count"] == 16 and r["cds_col"] == 2
    assert r["tx"].shape == (6, 16)


def test_a_dlv_tx_region_ends_at_the_last_recovered_row_sync():
    """A region whose next region starts past the last recovered Row Sync Point ends at that
    point: the TX map counts only rows that have one."""
    s = Session.from_demo(48, phy=3, cold_start=True)
    nrsp = int(s._recovered_row_syncs().size)
    s.segments = [s.segments[0], {**s.segments[1], "row_base": nrsp + 1000}]
    first = s.row_clock.segments[0]
    assert (first.row_base, first.row_base + first.rows) == (int(s.segments[0]["row_base"]), nrsp)


def test_partial_dlv_visualizer_config_has_geometry():
    """A DLV capture with no bring-up: config_dataports_at in its operational region has
    the 16-column width and flags PHY3, so the Visualizer shows the DLV frame."""
    from swi3s_studio.model.bus_config import BusConfig
    s = Session(transitions.demo_capture(600, phy=3))
    d = s.config_dataports_at(s.sample_at_bus_row(int(s.segments[-1]["row_base"]) + 200))
    assert int(d["num_columns"]) + 1 == 16 and d["phy3_enabled"] is True
    cfg, _n = BusConfig.from_decoder_config(d)
    assert cfg.column_count() == 16 and cfg.phy3_enabled is True
    # the whole-capture (sample=None) config must flag PHY3 too (Export Visualizer CSV)
    assert s.config_dataports_at(None).get("phy3_enabled") is True


def test_single_region_dlv_config_roundtrips_clean():
    """Applying a DLV capture's own saved config re-decodes cleanly when the capture is a
    single region (no reconfiguration) — the multi-region case is the one that misframes
    (a single config imposed from row 0 can't represent Safe-Lock-4 -> 16-col), which the
    UI warns about before imposing."""
    from swi3s_studio.model.bus_config import BusConfig
    cap = transitions.demo_capture(700, phy=3)
    op = cap.subcapture(cap.clock_edges[-1] // 2, int(cap.clock_edges[-1]))   # operational-only
    s = Session(op)
    assert s.is_dlv and len({seg["column_count"] for seg in s.segments}) == 1  # one region
    before = sum(c["crc_valid"] for c in s.commands)
    assert before > 0, "the operational slice decodes no valid command"
    cfg, _ = BusConfig.from_decoder_config(s.config_dataports_at(None))
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "c.csv")
        cfg.to_csv_file(p)
        s.apply_config_csv(p)
    assert sum(c["crc_valid"] for c in s.commands) == before   # unchanged (clean)


def test_from_digital_csv_fbcse_stays_fbcse():
    """A forwarded-clock CSV is not read as DLV: its two lines are no complementary pair."""
    cap = transitions.demo_capture(200, phy=2)
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "fbcse.csv")
        raw_export.export_csv(cap, p, clock_name="CLK", data_name="DATA")
        s = Session.from_digital_csv(p, 1, 2)
    assert not s.is_dlv
    assert s.dlv_detected is None


@pytest.mark.parametrize("samples", [160, 600])
def test_detection_keeps_the_width_the_capture_starts_at(samples):
    """A capture that starts in Safe-Lock-4 and commits to 16 columns is detected at 4: a
    decode forced to 16 also decodes cleanly, but only the commands after the commit, so it
    must not win. The Session then reads every command, the Safe-Lock config included, and
    follows the commit to 16 columns."""
    cap = transitions.demo_capture(samples, phy=3)
    at = {cols: dlv_detect.detect_columns(cap, candidates=(cols,)) for cols in (4, 16)}
    assert at[16].evidence                                  # clean at 16 ...
    assert at[4].valid > at[16].valid                       # ... but 4 reads more
    assert dlv_detect.detect_columns(cap).columns == 4
    s = Session(cap)
    assert [seg["column_count"] for seg in s.segments] == [4, 16]
    assert len(s.commands) == at[4].valid and all(c["crc_valid"] for c in s.commands)
    first_write = next(c for c in s.commands if c["command"] == "WriteA32")
    assert first_write["address"] == 0x1081                 # NumColumns: the Safe-Lock setup


def test_a_callers_forced_count_wins_over_the_detected_one():
    """A partial DLV capture the pick reads at 4 columns decodes at the caller's forced 16
    from its first sample, with no measured count recorded; unforced it frames at the
    pick's 4."""
    cap = transitions.demo_capture(600, phy=3)
    forced = Session(cap, forced_column_count=16)
    assert forced.is_dlv and [seg["column_count"] for seg in forced.segments] == [16]
    assert forced.dlv_detected is None
    assert Session(cap).dlv_detected.columns == 4


def _joined_on_a_row_periodic_line(k: int) -> Capture:
    """A 16-column PHY3 stream joined mid-stream whose free columns carry the same edge in
    every 16-column row (column k): the pick frames it at a narrower count and phase."""
    import swi3score
    base = swi3score.make_demo_levels_phy3(1500)
    rc = np.asarray(base["row_columns"], np.int64)
    starts = np.concatenate(([0], np.cumsum(rc)[:-1]))
    busy = rc == 16
    lv = np.asarray(base["levels"], bool).copy()
    for r0 in starts[busy]:
        lv[r0 + 10:r0 + 15] = False
        lv[r0 + k - 1] = False
        lv[r0 + k] = True
        if k == 8:
            lv[r0 + 7] = False
    rate = 491_520_000
    spu = rate / transitions.DLV_ROW_RATE_HZ / 16.0
    cap = transitions.build_dlv_capture_from_levels(lv, rc, spu, rate)
    at = int(round((int(np.nonzero(busy)[0][0]) + 401.37) * spu * 16))
    return cap.subcapture(at, int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 1)


def _framing(s: Session):
    return (list(s.decoder.row_sync_samples()),
            sum(1 for c in s.commands if c.get("crc_valid")),
            [seg["column_count"] for seg in s.segments])


def _guess_sites(s: Session):
    native = list(s.decoder.guesses())
    return [g["site"] for g in native + s._link_guesses(native)]


@pytest.mark.parametrize("k", [8, 13])
@pytest.mark.parametrize("pin", ["whole", "region"])
def test_a_pinned_count_frames_as_the_forced_count_does(k, pin):
    """Force Column Count on the first section re-derives the row phase at the pinned
    count: the pinned Session decodes the same row syncs and CRC-valid commands as one
    constructed with that forced count, and neither the Session's guesses nor the
    re-decode's notes call the count a guess; removing the pin frames at the pick again."""
    cap = _joined_on_a_row_periodic_line(k)
    forced = Session(cap, forced_column_count=16)
    s = Session(cap)
    picked = _framing(s)
    assert s.dlv_detected.columns != 16 and "dlv-columns" in _guess_sites(s)
    with import_notes.collect() as notes:
        if pin == "whole":
            s.force_column_count_in(0, 16)
        else:
            assert s.force_column_count_at(int(s.segments[0]["start_sample"]), 16) == 0
    assert _framing(s) == _framing(forced) and _framing(s)[1] > 0
    assert "dlv-columns" not in _guess_sites(s)
    assert not [n for n in notes if "column count" in n.message]
    s.force_column_count_in(0, 0)
    assert _framing(s) == picked


def test_a_pin_at_the_detected_count_changes_nothing():
    """A pin at the count the pick already frames at decodes as the unpinned Session."""
    cap = transitions.demo_capture(600, phy=3)
    s = Session(cap)
    before = _framing(s)
    s.force_column_count_in(0, s.dlv_detected.columns)
    assert _framing(s) == before and before[1] > 0
    cap = _joined_on_a_row_periodic_line(13)
    s = Session(cap)
    before = _framing(s)
    s.force_column_count_at(0, s.dlv_detected.columns)
    assert _framing(s) == before and before[1] > 0


def test_detection_of_a_mid_stream_operational_capture_is_16():
    cap = transitions.demo_capture(700, phy=3)
    op = cap.subcapture(cap.clock_edges[-1] // 2, int(cap.clock_edges[-1]))   # operational-only
    assert dlv_detect.detect_columns(op).columns == 16


def test_a_pair_too_slow_for_a_dlv_ui_is_not_decoded_as_dlv(monkeypatch):
    """At 1 MS/s a 3.072 MRows/s row spans a third of a sample, so no width has a sample per
    UI: detection tries none, and the Session loads the pair without the recovered clock and
    says why."""
    e = np.arange(1, 2001, dtype=np.uint64) * 3
    cap = Capture(clock_edges=e, data_edges=e.copy(), initial_clock=False,
                  initial_data=True, sample_rate_hz=1_000_000, source="test")
    assert dlv_detect.is_pair(cap)
    assert dlv_detect.rate_too_low(1_000_000)
    assert not dlv_detect.rate_too_low(cap.sample_rate_hz * 7)      # 2 columns: >1 sample/UI

    def refused(*a, **k):
        raise AssertionError("a DLV decode was attempted")
    monkeypatch.setattr(dlv_detect.swi3score, "DlvSampleSource", refused)
    assert not dlv_detect.detect_columns(cap).evidence
    with import_notes.collect() as notes:
        sess = Session(cap)
    assert not sess.is_dlv
    [note] = [n for n in notes if "differential pair" in n.message]
    assert "1,000,000 Hz" in note.message and "not decoded as PHY3" in note.message


# ---- detection rules at their limits ---------------------------------------------------

def test_dlv_detect_repeats_the_cores_dlv_constants():
    import swi3score
    assert dlv_detect.DLV_CDS_COLUMN == swi3score.dlv_cds_column
    assert dlv_detect.MIN_UI_SAMPLES == swi3score.dlv_min_ui_samples


def test_the_dlv_row_rate_has_one_definition():
    from swi3s_studio.ingest import transitions
    assert dlv_detect.DLV_ROW_RATE_HZ is transitions.DLV_ROW_RATE_HZ
    assert transitions.DLV_ROW_RATE_HZ == 3_072_000.0


def _fake_core(cmds):
    from types import SimpleNamespace

    class Decoder:
        def __init__(self, src, settings):
            self.row_rate_khz = 3072.0

        def run(self):
            pass

        def commands(self):
            return cmds
    return SimpleNamespace(DlvSampleSource=lambda *a: None, DecoderSettings=SimpleNamespace,
                           Decoder=Decoder)


def test_a_tie_between_widths_goes_to_the_narrowest(monkeypatch):
    """Every candidate width and polarity decodes the same commands from the same sample: the
    smallest count, at the capture's own polarity, is kept."""
    cmds = [{"crc_valid": True, "start_sample": 100}] * 6 + [{"crc_valid": False,
                                                             "start_sample": 50}] * 2
    monkeypatch.setattr(dlv_detect, "swi3score", _fake_core(cmds))
    pick = dlv_detect.detect_columns(transitions.demo_capture(200, phy=3))
    assert (pick.columns, pick.valid, pick.inverted, pick.evidence) == (2, 6, False, True)


def test_a_pair_whose_edge_counts_differ_past_the_tolerance_is_not_a_pair():
    """The edge counts may differ by PAIR_TOL (0.5 %) of the larger: 4 of 1000 do, 6 do not."""
    edges = np.arange(1, 1001, dtype=np.uint64) * 10
    for missing, pair in ((4, True), (6, False)):
        cap = Capture(edges, edges[:-missing], False, True, 1_000_000, source="test")
        assert dlv_detect.is_pair(cap) is pair, missing


def test_a_pair_whose_edges_differ_in_place_past_the_tolerance_is_not_a_pair():
    """Equal edge counts, and PAIR_TOL (0.5 %) of the edges may have no partner within an
    eighth of the edge spacing: 5 of 1000 moved by 3 samples do, 6 do not; one sample is
    within it."""
    edges = np.arange(1, 1001, dtype=np.uint64) * 10
    for moved, by, pair in ((0, 3, True), (5, 3, True), (6, 3, False), (100, 3, False),
                            (100, 1, True)):
        data = edges.copy()
        data[np.arange(moved) * 7 + 3] += np.uint64(by)
        cap = Capture(edges, data, False, True, 1_000_000, source="test")
        assert dlv_detect.is_pair(cap) is pair, (moved, by)


@pytest.mark.parametrize("valid,invalid,detected", [
    (2, 0, True),            # two CRC-valid commands are evidence
    (2, 40, True),           # whatever else fails its CRC
    (1, 0, False),           # one is not
])
def test_a_pick_needs_two_valid_commands(monkeypatch, valid,
                                                                  invalid, detected):
    cmds = ([{"crc_valid": True, "start_sample": 10}] * valid
            + [{"crc_valid": False, "start_sample": 5}] * invalid)
    monkeypatch.setattr(dlv_detect, "swi3score", _fake_core(cmds))
    pick = dlv_detect.detect_columns(transitions.demo_capture(200, phy=3))
    assert pick.evidence is detected, pick
