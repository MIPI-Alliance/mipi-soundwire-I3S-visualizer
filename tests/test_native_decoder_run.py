"""Decoder.run() framing, resync and windowed-replay rules, and the native demo fixtures.

- The command-confidence resync holds the column count: it re-hunts the comma at the
  current count, the framing carries on, and the segments and audio equal the undisturbed
  decode's. Only a second command-free window re-runs the blind detector; a different count
  it adopts is seeded with the detected Column 0 (the audio after it equals the aligned
  decode's) and recorded (a `resync` guess). A CRC-valid command between the windows
  makes the next resync hold again. A resync that keeps its count and phase with no
  CRC-valid command to place them (the held count's phase search or the blind detector
  found none) records a `resync` guess at its window's first UI when no CRC-valid command
  decodes before the watchdog fires again or the decode ends, and a resync the capture
  ends before is recorded at the sample the watchdog fired at, as is each 8192
  command-free rows of a DLV decode at a forced count, and the stretch before a resync
  that moves Column 0 to another count or phase, each outside the stretch a
  `leading-detect` guess records and only in a capture holding a CRC-valid command;
  framing is unchanged.
- A resync whose new column count configures nothing records no config epoch, so the
  windowed bit-sample replay agrees with the live decode.
- A commit that changes no data port rebuilds no port, scrambler overrides included: the
  other port's sample indices run on, and the overridden port decodes as without the commit.
- A clock edge at the largest sample value decodes without a crash.
- A known column count framed with no CRC-valid command in the window is reported as a
  guessed framing (a guess whose basis is that no command places Column 0); one validated by a single command is not, and
  an empty leading window that stops at a restart point records none.
- A resync or a clock resume into a pinned section searches the pinned count's Column-0
  phase (one CRC-valid command places it); a pinned width the window does not carry is
  reported as a guessed framing.
- A DLV section-0 column pin frames the leading window too (uniform Row Sync spacing).
- A DLV CDS column outside 1..columns-2 reads at the register's reset value; one inside it
  is read there.
- The blind detector finds every even column count up to 32; a command whose CRC fails
  does not place Column 0, so a known count framed over such commands is a guess; on a tie
  between Column-0 phases the first even offset is taken; a config CSV keeps its column
  count across a clock resume.
- run() runs once per Decoder, also when the first run read no UI; a non-positive grid
  row count lays out no rows.
- Decoder.cancel() from another thread ends an in-flight run() promptly, and
  cancelled says so; request_stop() ends it the same way and sets stopped instead. A
  cancel before run() makes it return without reading the source; a completed run is
  not cancelled, whatever is asked after it.
- The single-event fixtures keep Pinging and decode clean, both on a long run and at the
  smallest samples_per_channel that holds their event block; a DSCR fixture too short to
  place its DSCR before its commit point
  raises, and from the smallest that holds it each further sample moves the DSCR one
  interval; the demo sine is correct at SampleSize 31; the PHY3 demo rejects a CDS column on
  a port.

Every input is synthetic.
"""
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import swi3score
from config_text import text_of
from demo_samples import sine_sample
from framing_guesses import framing_samples, kept_framings, width_changes
from test_native_command_parser import _bus

from swi3s_studio.ingest import transitions
from swi3s_studio.session import Session

_RATE, _SPU = 98_304_000, 4


def _decode_levels(levels, settings=None):
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU),
                          settings or swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    return d


def _sine(channel: int, index: int, size: int) -> int:
    """Demo.cpp sineSample(channel, index, size): `size` is the SampleSize field (bits - 1)."""
    return sine_sample(channel, index, size)


# ---- resync ---------------------------------------------------------------------------

def _cds_held(lo, hi):
    """make_demo_levels(3000) with its 16-column segment's CDS held flat over the segment's
    rows lo..hi, payload untouched. Returns (the held levels, the clean decode)."""
    levels = list(swi3score.make_demo_levels(3000))
    clean = _decode_levels(levels)
    seg = clean.segments()[-1]
    assert seg["column_count"] == 16
    held = list(levels)
    for rel in range(lo, hi):
        ui = seg["start_ui"] + rel * 16
        held[ui - 1] = held[ui - 2]
    return held, clean


def _sample_of_row(clean, rel):
    seg = clean.segments()[-1]
    return (seg["start_ui"] + rel * 16) * _SPU


def test_a_resync_holds_the_column_count_and_keeps_the_payload_engine_in_step():
    """The 16-column region's CDS held flat for 15000 rows, payload untouched: the resync
    after 8192 command-free rows re-hunts at 16 columns, the framing carries on, so the
    segments and every audio sample equal the undisturbed decode's, and no width change and
    no kept framing is recorded (commands decode in the resync's window)."""
    held, clean = _cds_held(18000, 33000)
    d = _decode_levels(held)
    assert d.segments() == clean.segments()
    assert width_changes(d) == []
    assert kept_framings(d) == []

    def keyed(dec):
        return {(a["dp"], a["channel"], a["start_sample"]): a["value"] for a in dec.audio()}

    want, got = keyed(clean), keyed(d)
    assert len(want) > 1000
    assert got == want


def _commands(d):
    return [(c["start_sample"], c["command"], c["crc_valid"]) for c in d.commands()]


def _confidence_lost(clean, rel):
    """The sample 8192 rows after the clean decode's last CRC-valid command before row
    `rel` of its 16-column segment."""
    last = max(c[0] for c in _commands(clean) if c[2] and c[0] < _sample_of_row(clean, rel))
    return last + 8192 * 16 * _SPU


def test_a_held_resync_that_keeps_a_phase_no_command_places_records_it():
    """The CDS held flat over rows 18000..46000: the held resync's window (16384 rows) holds
    no CRC-valid command at 16 columns, so the phase is kept, and with no CRC-valid command
    before the watchdog fires again it is recorded once, as a `resync` guess at the window's
    first UI, with the count; the next resync's window places Column 0 in phase and records
    none. Framing and commands are the unrecorded decode's: the segments equal the clean
    decode's, and no CRC-valid command decodes from the guess to the end of the held rows."""
    held, clean = _cds_held(18000, 46000)
    d = _decode_levels(held)
    assert d.segments() == clean.segments()
    [(at, cols)] = kept_framings(d)
    assert cols == 16
    assert _confidence_lost(clean, 18000) <= at < _sample_of_row(clean, 46000 - 16384)
    assert not [c for c in _commands(d) if at <= c[0] < _sample_of_row(clean, 46000) and c[2]]
    assert width_changes(d) == []


def test_a_resync_whose_detector_finds_no_count_records_the_kept_framing():
    """The CDS held flat over rows 10000..52000: the held resync keeps its phase (one
    guess), and the next, one window on with no CRC-valid command between, runs the blind
    detector, which finds no count in its window: the count and phase are kept and, with no
    CRC-valid command before the watchdog fires again, recorded as a second `resync` guess.
    The resync after it detects 16 columns in phase and records none."""
    held, clean = _cds_held(10000, 52000)
    d = _decode_levels(held)
    assert d.segments() == clean.segments()
    (first, c1), (second, c2) = kept_framings(d)
    assert c1 == c2 == 16
    assert _confidence_lost(clean, 10000) <= first
    assert 16384 * 16 * _SPU <= second - first < 16385 * 16 * _SPU   # the held one's window
    assert second < _sample_of_row(clean, 52000 - 16384)
    assert width_changes(d) == []


@pytest.mark.parametrize("tail_rows, then_pings, guessed",
                         [(8000, False, False), (8300, False, True), (9000, True, False)])
def test_a_resync_the_capture_ends_before_records_the_kept_framing(tail_rows, then_pings,
                                                                  guessed):
    """40 Pings on a 4-column bus, then the CDS held flat for tail_rows, all inside the
    leading window: a stretch past 8192 command-free rows calls for a resync the capture
    ends before, recorded as one `resync` guess at the count where the watchdog fired, in
    the row 8192 rows after the last command; a shorter stretch calls for none, and 40 more
    Pings after it clear the one it called for. The commands are decoded either way."""
    bus = _bus(4, {0: _cds(_pings(40))})
    d = _decode_levels(bus + [bus[-1]] * (4 * tail_rows) + (bus if then_pings else []))
    assert sum(c["crc_valid"] for c in d.commands()) == (80 if then_pings else 40)
    last = max(c["end_sample"] for c in d.commands()
               if c["crc_valid"] and c["start_sample"] < len(bus) * _SPU)
    row = 4 * _SPU
    kept = kept_framings(d)
    assert len(kept) == guessed
    for at, cols in kept:
        assert cols == 4 and last + 8192 * row <= at <= last + 8194 * row


@pytest.mark.parametrize("slip", [0, 2])
def test_a_resync_that_moves_column_0_records_the_stretch_before_it(slip):
    """1200 Pings on a 4-column bus, a slip of `slip` UIs, then 1200 more, past the leading
    window: after a 2-UI slip no Ping decodes until the watchdog's resync places Column 0 at
    the new phase, which proves the framing kept since the watchdog fired was wrong, so it
    is recorded as one `resync` guess at 4 columns, in the row 8192 rows after the last
    command; a capture with no slip decodes every Ping and records none."""
    bus = _bus(4, {0: _cds(_pings(1200))})
    d = _decode_levels(bus + [bus[-1]] * slip + bus)
    ok = [c for c in d.commands() if c["crc_valid"]]
    kept = kept_framings(d)
    if not slip:
        assert len(ok) == 2400 and kept == []
        return
    assert 2300 < len(ok) < 2400
    row = 4 * _SPU
    last = max(c["end_sample"] for c in ok if c["start_sample"] < len(bus) * _SPU)
    [(at, cols)] = kept
    assert cols == 4 and last + 8192 * row <= at <= last + 8194 * row
    assert [c for c in ok if c["start_sample"] > at]          # the resync's framing decodes


@pytest.mark.parametrize("rows", [70_000, 140_000])
def test_a_command_free_opening_records_its_framing_once_as_the_leading_window_s(rows):
    """A 4-column bus held low for `rows` rows, then 200 Pings: the leading window frames no
    CRC-valid command at any count, recorded as the `leading-detect` guess, and the resyncs
    over the rest of the opening, before any CRC-valid command, record no `resync` guess of
    a kept framing inside that stretch."""
    bus = _bus(4, {0: _cds(_pings(200))})
    d = _decode_levels([False] * (4 * rows) + bus)
    assert sum(c["crc_valid"] for c in d.commands()) == 200
    assert [g["site"] for g in d.guesses()].count("leading-detect") == 1
    assert kept_framings(d) == []


def test_a_forced_decode_records_the_kept_framing_before_its_first_command():
    """The PHY3 demo forced to 8 columns, which its 16-column region does not carry: one
    CRC-valid command decodes, and the command-free stretches before it, which no
    leading-detect guess covers at a forced count, are recorded as `resync` guesses."""
    demo = swi3score.make_demo_levels_phy3(3000)
    d = _dlv_demo_decode(list(demo["levels"]), list(demo["row_columns"]), 8)
    first = min(c["start_sample"] for c in d.commands() if c["crc_valid"])
    assert "leading-detect" not in {g["site"] for g in d.guesses()}
    assert [at for at, cols in kept_framings(d) if at < first and cols == 8]


@pytest.mark.parametrize("bus", ["corrupt", "flat", "dlv-forced"])
def test_a_capture_with_no_crc_valid_command_records_no_kept_framing(bus):
    """A 4-column bus of Pings whose CRC fails, or with its CDS held low, for over three
    watchdog windows, or the PHY3 demo with its CDS held idle throughout, decoded at a
    forced count (no leading-detect guess): the watchdog fires and the framing is kept with
    no CRC-valid command, but the capture holds none, so no `resync` guess is recorded."""
    if bus == "dlv-forced":
        demo = swi3score.make_demo_levels_phy3(3000)
        levels, columns = list(demo["levels"]), list(demo["row_columns"])
        starts = np.concatenate([[0], np.cumsum(columns)[:-1]])
        for r in range(len(columns)):
            levels[starts[r] + 2] = True                  # the CDS (column 2) idle
        d = _dlv_demo_decode(levels, columns, 4)
        assert len(columns) > 3 * 8192
    else:
        flat = [False] * (4 * 30_000)
        lv = _bus(4, {0: _cds(_pings(4000, corrupt=True))}) if bus == "corrupt" else flat
        assert len(lv) > 4 * 3 * 8192
        d = _decode_levels(lv)
    assert not any(c["crc_valid"] for c in d.commands())
    assert kept_framings(d) == []


def _dlv_demo_decode(levels, columns, forced):
    from swi3s_studio.ingest.transitions import DLV_ROW_RATE_HZ, build_dlv_capture_from_levels
    rate = 491_520_000
    cap = build_dlv_capture_from_levels(levels, columns, 10.0, rate)
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.dlv, st.forced_column_count, st.cds_horizontal_start = True, forced, 2
    src = swi3score.DlvSampleSource(np.asarray(cap.clock_edges, np.uint64),
                                    bool(cap.initial_clock), rate, 4,
                                    rate / (DLV_ROW_RATE_HZ * 4))
    d = swi3score.Decoder(src, st)
    d.run()
    return d


@pytest.mark.parametrize("forced", [4, 0])
@pytest.mark.parametrize("held_to, guesses", [(25_000, 0), (27_000, 0), (40_000, 1),
                                              (48_000, 2)])
def test_a_dlv_decode_records_each_command_free_stretch_it_does_not_resync(
        forced, held_to, guesses):
    """The PHY3 demo with its CDS held idle over rows 20000..held_to of its 16-column
    region, decoded at a forced count (4, the Safe-Lock seed) and without one: each 8192
    rows with no CRC-valid command keep the framing from there, 8192 rows after the last
    command or the last such point (the forced decode runs no resync; the unforced one
    resyncs and keeps its phase), and each that the next 8192 rows confirm, with no CRC-valid
    command in them, records one `resync` guess at 16 columns; one a CRC-valid command
    follows records none. The forced decode also records the lapse of the Ping interval,
    4096 rows after the last command's start. The segments are the clean decode's, and so
    are the commands outside the held rows."""
    demo = swi3score.make_demo_levels_phy3(3000)
    levels, columns = list(demo["levels"]), list(demo["row_columns"])
    starts = np.concatenate([[0], np.cumsum(columns)[:-1]])
    held = list(levels)
    for r in range(20_000, held_to):
        held[starts[r] + 2] = True                    # the CDS (column 2) idle
    clean, d = _dlv_demo_decode(levels, columns, forced), _dlv_demo_decode(held, columns, forced)
    assert d.segments() == clean.segments()
    syncs = np.asarray(clean.row_sync_samples())
    lo, hi = syncs[20_000 - 4], syncs[held_to + 4]

    def outside(dec):
        return [c for c in _commands(dec) if not lo <= c[0] < hi]

    assert outside(d) == outside(clean)
    kept = sorted(kept_framings(d))
    assert all(cols == 16 for _at, cols in kept)
    before = [c for c in clean.commands() if c["crc_valid"] and c["start_sample"] < lo]
    if forced:
        lapse, kept = kept[0], kept[1:]
        start = max(c["start_sample"] for c in before)
        assert np.searchsorted(syncs, lapse[0]) - np.searchsorted(syncs, start) == 4096
    assert len(kept) == guesses
    last = max(c["end_sample"] for c in before)
    for at, _cols in kept:
        assert 8192 <= np.searchsorted(syncs, at) - np.searchsorted(syncs, last) <= 8194
        last = at


@pytest.mark.parametrize("forced", [4, 0])
@pytest.mark.parametrize("after", [None, 4096, 4097])
def test_a_forced_dlv_decode_records_a_lapse_of_the_ping_interval(forced, after):
    """The PHY3 demo's CDS held idle from a Ping in its 16-column region through the next
    two Pings, with a Ping copied back `after` rows after the first one's start (none for
    None). At a forced count, a Ping more than 4096 rows (the Ping interval) after the one
    before, or none before the next, records one `resync` guess at 16 columns, at the row
    the interval ran out; a Ping 4096 rows after records none. Without a forced count the
    watchdog's resync governs and none is recorded. The segments are the clean decode's."""
    demo = swi3score.make_demo_levels_phy3(3000)
    levels, columns = list(demo["levels"]), list(demo["row_columns"])
    starts = np.concatenate([[0], np.cumsum(columns)[:-1]])
    clean = _dlv_demo_decode(levels, columns, forced)
    syncs = np.asarray(clean.row_sync_samples())

    def row(sample):
        return int(np.searchsorted(syncs, sample))

    pings = [(row(c["start_sample"]), row(c["end_sample"])) for c in clean.commands()
             if c["crc_valid"] and c["command"] == "Ping" and row(c["start_sample"]) > 19_000]
    first, copied, last = pings[0], pings[1], pings[3]
    assert last[0] - first[0] < 2 * 4096
    held = list(levels)
    for r in range(first[1] + 4, last[0] - 8):
        held[starts[r] + 2] = True                    # the CDS (column 2) idle
    if after:
        for i in range(-6, copied[1] - copied[0] + 6):
            held[starts[first[0] + after + i] + 2] = levels[starts[copied[0] + i] + 2]
    d = _dlv_demo_decode(held, columns, forced)
    assert d.segments() == clean.segments()
    pinged = [row(c["start_sample"]) - first[0] for c in d.commands()
              if c["crc_valid"] and first[0] <= row(c["start_sample"]) <= last[0]]
    assert pinged == [0] + ([after] if after else []) + [last[0] - first[0]]
    lapsed = forced and after != 4096
    assert [(row(at) - first[0], cols) for at, cols in kept_framings(d)] == (
        [(4096, 16)] if lapsed else [])


def _overrides(dec, section):
    """Settings imposing `dec`'s committed register state on `section` alone, both ranks of
    a dual-ranked register (as a region CSV is imposed)."""
    from swi3s_studio.model.registers import RegisterMap
    rm = RegisterMap.default()
    regs = {}
    for dev, addr, value in dec.committed_registers():
        regs[(dev, addr)] = value
        res = rm.resolve(int(addr))
        if res and res.register.dual_ranked and res.rank == "NEXT":
            sp = res.register
            delta = (sp.curr_offset - sp.offset) if sp.curr_offset is not None else 0x40
            regs[(dev, addr + delta)] = value
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.register_overrides = [(section, d, a, v) for (d, a), v in regs.items()]
    st.imported_config_sections = [section]
    return st


def _mislocked():
    """A 4-column Ping prefix ahead of an 8-column ramp stream entered mid-row: the
    leading window locks 4 columns, which frames no command on the 8-column wire. Returns
    the prefix, the 8-column stream and the ramp port's committed registers' decode."""
    setup = _decode_levels(list(swi3score.make_skipping_levels(200, 0, 1)))
    assert setup.segments()[-1]["column_count"] == 8 and setup.audio()
    full = list(swi3score.make_skipping_levels(4000, 0, 1))
    body = full[setup.segments()[-1]["start_ui"] - 1 + 8 * 3000 + 2:]
    prefix = _bus(4, {0: _cds(_pings(150))})
    assert len(prefix) % 4 == 0
    return prefix, body, setup


def test_a_mislocked_count_is_held_once_then_re_detected_with_its_column_0_seed():
    """The 4-column lock over the 8-column wire: the first resync holds 4 columns and only
    the one after a second command-free window re-detects, adopting 8 at the Column 0 the
    detector placed and recording the change. Every ramp sample decoded from 8 columns on
    equals the decode of the 8-column stream alone (both re-anchored by the stream's SSPA),
    which holds only with the engine seeded at that Column 0."""
    prefix, body, setup = _mislocked()
    ref = _decode_levels(body, _overrides(setup, 0))
    d = _decode_levels(prefix + body, _overrides(setup, 1))
    assert [g["column_count"] for g in d.segments()] == [4, 8]
    [(at, old, new)] = width_changes(d)
    assert (old, new) == (4, 8) and at == d.segments()[1]["start_sample"]
    held = len(prefix) + 4 * 8192 + 262_144         # the hold's own window, after 8192 rows
    assert at >= held * _SPU
    sspa = next(c for c in d.commands()
                if c["command"] == "SSPA" and c["crc_valid"] and c["start_sample"] > at)
    sspa = sspa["end_sample"] + (sspa["row_delay"] + 1 + 32) * 8 * _SPU   # past its SSP
    shift = len(prefix) * _SPU
    want = {(a["dp"], a["channel"], a["start_sample"] + shift): a["value"]
            for a in ref.audio() if a["start_sample"] + shift > sspa}
    got = {(a["dp"], a["channel"], a["start_sample"]): a["value"]
           for a in d.audio() if a["start_sample"] > sspa}
    assert len(want) > 1000
    assert got == want


def test_a_crc_valid_command_between_the_windows_resets_the_fallback():
    """The same mis-lock with one 4-column Ping spliced in after the hold's window: the next
    resync holds again instead of re-detecting, so 8 columns are adopted one window later."""
    prefix, body, _setup = _mislocked()
    base = _decode_levels(prefix + body)
    [(at, _old, _new)] = width_changes(base)
    cut = 4 * 8192 + 262_144 + 4 * 2000             # inside the second confidence window
    ping = _bus(4, {0: _cds(_pings(1))})
    d = _decode_levels(prefix + body[:cut] + ping + body[cut:])
    assert any(c["command"] == "Ping" and c["crc_valid"] and
               (len(prefix) + cut) * _SPU <= c["start_sample"] < (len(prefix) + cut + len(ping)) * _SPU
               for c in d.commands()), "the spliced Ping does not decode"
    [(later, old, new)] = width_changes(d)
    assert (old, new) == (4, 8)
    assert later >= at + 262_144 * _SPU            # one more hold, and its window


def test_a_resync_that_configures_nothing_records_no_epoch():
    """Cold restart at Safe-Lock 2 on a 16-column wire: the registers reset, the ports
    stop, and the watchdog later re-detects 16 columns with nothing to configure. The
    windowed replay shows no port bits where the live decode decoded none."""
    full = Session.from_demo(3000, phy=2, cold_start=False)
    cap = full.capture
    ce = np.asarray(cap.clock_edges, dtype=np.int64)
    ui0 = int(full.segments[-1]["start_ui"]) + 16 * 5000
    restart = int(ce[ui0])
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.restart_points = [(restart, 2, True, int(ce[ui0 - 100]))]
    st.collect_bit_samples = True
    d = swi3score.Decoder(cap.sample_source(), st)
    d.run()
    last = d.segments()[-1]
    assert last["column_count"] == 16 and not last["restart"], d.segments()
    assert [w[1:] for w in width_changes(d)] == [(2, 16)]
    live = np.asarray(d.bit_samples()["sample"], dtype=np.int64)
    assert not np.any(live > restart)
    window = d.bit_samples_window(int(last["start_ui"]) + 1000, int(last["start_ui"]) + 5000)
    assert len(window["sample"]) == 0


def test_a_commit_that_changes_no_port_leaves_the_ports_running_under_an_override():
    """A second SSCR (the setup SSCR's CDS bits replayed mid-audio, interval-aligned)
    commits nothing new. Forcing dp0's scrambler off must not rebuild dp1 there: dp1
    decodes the same with and without the dp0 override."""
    levels = list(swi3score.make_dscr_disable_levels(64))
    clean = _decode_levels(levels)
    s0, s1 = clean.segments()
    sscr = next(c for c in clean.commands() if c["command"] == "SSCR")
    first, ssp = sscr["bus_row"], sscr["effective_row"]
    length = ssp - sscr["row_delay"] - first          # through the CONFIRM_COMMIT bit
    start = ssp + 2400
    start += (first - start) % 64                     # its SSP lands on an interval start
    spliced = list(levels)
    for r in range(length):
        src = s0["start_ui"] + (first + r - s0["row_base"]) * 2
        bit = levels[src - 1] == levels[src - 2]      # NRZS: same level -> 1
        dst = s1["start_ui"] + (start + r - s1["row_base"]) * 8
        spliced[dst - 1] = spliced[dst - 2] if bit else not spliced[dst - 2]

    def port(dp, overrides, lv=spliced):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.scrambler_overrides = overrides
        d = _decode_levels(lv, st)
        if lv is spliced:
            assert [c["bus_row"] for c in d.commands() if c["command"] == "SSCR"] == \
                [first, start]
        return [(a["index"], a["start_sample"], a["value"])
                for a in sorted(d.audio(), key=lambda a: a["end_sample"]) if a["dp"] == dp]

    plain = port(1, [])
    assert [i for i, _s, _v in plain] == list(range(64))   # no restart at the second SSCR
    assert port(1, [(0, 0, 0)]) == plain
    assert port(0, [(0, 0, 0)]) == port(0, [(0, 0, 0)], levels)


# ---- a pinned section's Column-0 phase ---------------------------------------------------

def _one_command_window():
    """make_demo_levels(3000) with the 16-column segment's CDS held flat over its rows
    18000..52000 except one Ping's: a window there holds one CRC-valid command, too few for
    the blind detector (two) and enough for a known count's phase search (one). Returns the
    held levels, the clean decode's segments and the kept Ping's row in its segment."""
    levels = list(swi3score.make_demo_levels(3000))
    clean = _decode_levels(levels)
    segs = clean.segments()
    seg = segs[-1]
    assert seg["column_count"] == 16
    keep = next(c for c in clean.commands() if c["command"] == "Ping" and c["crc_valid"]
                and 32_000 < c["bus_row"] - seg["row_base"] < 34_000)
    k0 = keep["bus_row"] - seg["row_base"]
    rows = (keep["end_sample"] - keep["start_sample"]) // (16 * _SPU) + 2
    held = list(levels)
    for rel in range(18_000, 52_000):
        if not k0 - 2 <= rel <= k0 + rows:
            ui = seg["start_ui"] + rel * 16
            held[ui - 1] = held[ui - 2]
    return held, segs, k0


def _pings_after(d, sample):
    return [c["start_sample"] for c in d.commands()
            if c["command"] == "Ping" and c["crc_valid"] and c["start_sample"] >= sample]


def test_a_resync_into_a_pinned_section_searches_the_pinned_count_s_phase():
    """The command-confidence resync opens a section pinned to 16 columns over a window
    with one CRC-valid command: the pinned count's Column-0 phase is searched there, so
    the command decodes and the framing is not a guess. Unpinned, the resync holds 16
    columns and searches their phase the same way, so the command decodes too; pinned to a
    width the wire does not carry, the framing is reported as guessed."""
    held, segs, k0 = _one_command_window()
    seg = segs[-1]
    kept_from = (seg["start_ui"] + (k0 - 2) * 16) * _SPU

    def decode(pins):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.forced_column_sections = pins
        return _decode_levels(held, st)

    def kept(d):
        return [x for x in _pings_after(d, kept_from) if x < kept_from + 300 * 16 * _SPU]

    def guessed(d):
        return [x for x in framing_samples(d) if x >= seg["start_sample"]]

    unpinned = decode([])
    assert len(kept(unpinned)) == 1 and guessed(unpinned) == []
    pinned = decode([(len(segs), 16)])
    assert len(kept(pinned)) == 1 and guessed(pinned) == []
    assert guessed(decode([(len(segs), 8)]))


@pytest.mark.parametrize("pin", [4, 8])
def test_a_resync_into_a_pinned_section_no_command_places_records_one_guess(pin):
    """The command-confidence resync opens a section pinned to a width the wire does not
    carry: the pinned section's own `resync` guess is the one guess there, the stretch kept
    before the resync recording none beside it."""
    held, segs, _k0 = _one_command_window()
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.forced_column_sections = [(len(segs), pin)]
    d = _decode_levels(held, st)
    opened = d.segments()[-1]
    assert opened["column_count"] == pin
    near = [x for x, _cols in kept_framings(d)
            if abs(x - opened["start_sample"]) < 4 * pin * _SPU]
    assert near == [opened["start_sample"]]


def test_a_resume_into_a_pinned_section_searches_the_pinned_count_s_phase():
    """A clock pause inside the 2-column cold-start segment, after which a 16-column wire
    resumes, a window holding one CRC-valid command: with the section the resume opens
    pinned to 16 the pinned count's Column-0 phase is searched and the command decodes;
    unpinned nothing decodes; pinned to a width the wire does not carry, the framing is
    reported as guessed."""
    held, segs, k0 = _one_command_window()
    join = 6_000                                   # inside the 2-column segment
    src0 = segs[-1]["start_ui"] - 1 + (k0 - 3_000) * 16 + 6
    levels = list(swi3score.make_demo_levels(3000))[:join] + held[src0:src0 + 20_000 * 16]

    def decode(pins):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.resume_points = [join * _SPU]
        st.forced_column_sections = pins
        return _decode_levels(levels, st)

    assert _pings_after(decode([]), join * _SPU) == []
    assert len(_pings_after(decode([(1, 16)]), join * _SPU)) == 1
    wrong = decode([(1, 8)])
    assert _pings_after(wrong, join * _SPU) == []
    assert [x for x in framing_samples(wrong) if x >= join * _SPU]


def test_an_empty_leading_window_at_a_restart_point_records_no_guessed_framing():
    """A restart point on the first UI after the alignment edge, with a forced count: the
    leading window holds no UI, so the decode begins at the restart and no framing guess
    is recorded for it."""
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.forced_column_count = 2
    st.restart_points = [(6, 2, True, 0)]
    d = _decode_levels(list(swi3score.make_demo_levels(32)), st)
    assert d.segments()[0]["restart"]
    assert list(framing_samples(d)) == []


@pytest.mark.parametrize("before, idle, kept", [(200, 3000, False), (200, 5000, True),
                                               (0, 5000, False), (200, 70000, False)])
def test_a_restart_records_its_framing_when_no_command_begins_in_the_ping_interval(
        before, idle, kept):
    """A 4-column Ping bus (`before` Pings, or 3000 command-free rows for 0), a Cold Start
    restart point at its end, then `idle` command-free rows and 200 Pings. Where no command
    begins within 4096 rows (the Ping interval) of the restart's first row and a CRC-valid
    command decoded before the restart, the restart's framing is one `resync` guess at the
    restart's segment; a Ping inside the interval, no command before the restart, or a
    restart window too long idle to place Column 0 (its own `restart` guess) records none."""
    a = _bus(4, {0: _cds(_pings(before))}) if before else [False] * (4 * 3000)
    b = _bus(4, {0: [True] * idle + _cds(_pings(200))})
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.restart_points = [(len(a) * _SPU, 4, True, 0)]
    d = _decode_levels(a + b, st)
    assert sum(c["crc_valid"] for c in d.commands()) == before + 200
    restart = d.segments()[-1]
    assert restart["restart"]
    assert kept_framings(d) == ([(restart["start_sample"], 4)] if kept else [])
    sites = {g["site"] for g in d.guesses() if g["sample"] == restart["start_sample"]}
    assert ("restart" in sites) == (idle == 70000)


# ---- source edge values ---------------------------------------------------------------

@pytest.mark.parametrize("edges", ["[M] * 3", "list(range(10, 1010, 10)) + [M]"])
def test_an_edge_at_the_largest_sample_decodes_without_a_crash(edges):
    code = textwrap.dedent(f"""
        import numpy as np, swi3score
        M = 2**63 - 1                  # the largest edge a source takes
        clk = np.array({edges}, dtype=np.uint64)
        src = swi3score.TransitionSampleSource(clk, np.array([], dtype=np.uint64),
                                               True, False, 1_000_000_000)
        swi3score.Decoder(src, swi3score.DecoderSettings(starts_at_cold_start=True)).run()
    """)
    root = Path(swi3score.__file__).resolve().parent     # the module under test
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(root), os.environ.get("PYTHONPATH", "")) if p))
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           cwd=root, env=env, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("the decode of an edge at the largest sample did not end within 60 s")
    assert r.returncode == 0, (r.returncode, r.stderr[-500:])


# ---- DLV ------------------------------------------------------------------------------

def test_a_dlv_section_zero_pin_frames_the_leading_window():
    s = Session.from_demo(48, phy=3, cold_start=True)
    s.force_column_count_at(int(s.segments[0]["start_sample"]) + 100, 8)
    rs = np.asarray(s.decoder.row_sync_samples(), dtype=np.int64)
    period = np.diff(rs)
    assert period.size > 300
    assert period.max() < 1.5 * np.median(period), period[:8]


def _dlv_valid_commands(cds_column):
    """The CRC-valid commands of the 4-column PHY3 demo decoded with CDS_HorizontalStart
    `cds_column`."""
    cap = transitions.demo_capture(100, phy=3)
    nominal = cap.sample_rate_hz / (3_072_000.0 * 4)
    src = swi3score.DlvSampleSource(cap.clock_edges.astype(np.uint64),
                                    bool(cap.initial_clock), int(cap.sample_rate_hz),
                                    4, nominal)
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.dlv = True
    st.cds_horizontal_start = cds_column
    st.forced_column_count = 4
    d = swi3score.Decoder(src, st)
    d.run()
    return [c for c in d.commands() if c["crc_valid"]]


@pytest.mark.parametrize("cds", [0, 3, 20, -1])
def test_a_dlv_cds_column_off_the_row_reads_at_the_reset_column(cds):
    def commands(cds_column):
        return [(c["command"], c["bus_row"]) for c in _dlv_valid_commands(cds_column)]

    reset = commands(2)
    assert reset
    assert commands(cds) == reset


def test_a_dlv_cds_column_in_the_row_is_read_there():
    """The contrast to the reset rule: an in-range CDS column other than the reset value
    moves the CDS read, so the demo (CDS at column 2) decodes no CRC-valid command at 1."""
    assert _dlv_valid_commands(2)
    assert _dlv_valid_commands(1) == []


# ---- API edges ------------------------------------------------------------------------

def test_run_runs_once_per_decoder():
    d = _decode_levels(swi3score.make_demo_levels(32))
    n = len(d.commands())
    with pytest.raises(RuntimeError, match="already run"):
        d.run()
    assert len(d.commands()) == n
    assert d.audio_sample_rates()


@pytest.mark.parametrize("first", ["empty", "cancelled"])
def test_run_runs_once_when_the_first_run_fed_nothing(first):
    """A first run that read no UI (an empty source, or a cancel before run()) still
    counts: a second call raises."""
    if first == "empty":
        d = swi3score.Decoder(swi3score.MemorySampleSource([], _RATE, _SPU),
                              swi3score.DecoderSettings(starts_at_cold_start=True))
    else:
        d = _endless_dlv_decoder()
        d.cancel()
    d.run()
    assert d.progress_uis == 0
    with pytest.raises(RuntimeError, match="already run"):
        d.run()


def _endless_dlv_decoder():
    """A recovered-clock decode of ~4e8 UIs: a Row Sync pulse every 60 rows of 32 UIs, which
    the DLL coasts between, so the run lasts seconds unless ended."""
    row = 32 * 10
    starts = np.arange(200_000, dtype=np.uint64) * np.uint64(60 * row) + np.uint64(100)
    edges = np.empty(2 * starts.size, dtype=np.uint64)
    edges[0::2], edges[1::2] = starts, starts + np.uint64(10)
    src = swi3score.DlvSampleSource(edges, False, 100_000_000, 32, 10.0)
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.dlv = True
    st.forced_column_count = 32
    st.decode_audio = False
    return swi3score.Decoder(src, st)


@pytest.mark.parametrize("how", ["cancel", "request_stop"])
def test_a_run_ended_from_another_thread_returns_promptly(how):
    """The run polls the request every few thousand UIs, so it returns long before its
    end; the join is bounded generously for a loaded machine."""
    d = _endless_dlv_decoder()
    worker = threading.Thread(target=d.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 5.0
    while d.progress_uis == 0 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert d.progress_uis > 0
    getattr(d, how)()
    worker.join(5.0)
    assert not worker.is_alive()
    assert (d.cancelled, d.stopped) == ((True, False) if how == "cancel" else (False, True))
    assert 0 < d.progress_uis < d.total_uis // 2


def test_a_cancel_before_run_returns_without_reading_the_source():
    d = _endless_dlv_decoder()
    d.cancel()
    d.run()
    assert d.cancelled and not d.stopped
    assert d.progress_uis == 0
    assert d.commands() == []


def test_a_completed_run_is_not_cancelled():
    d = _decode_levels(swi3score.make_demo_levels(32))
    assert not d.cancelled and not d.stopped
    d.cancel()
    assert not d.cancelled


@pytest.mark.parametrize("rows", [0, -1])
def test_a_non_positive_grid_row_count_lays_out_no_rows(rows):
    assert swi3score.grid_from_registers([], 8, rows) == []


# ---- demo fixtures --------------------------------------------------------------------

_FIXTURES = {
    "dscr_disable": lambda n: swi3score.make_dscr_disable_levels(n),
    "dscr_disable_all": lambda n: swi3score.make_dscr_disable_levels(n, disable_all=True),
    "dscr_enable": lambda n: swi3score.make_dscr_enable_levels(n),
    "dscr_enable_channel": lambda n: swi3score.make_dscr_enable_levels(n, enable_channel=True),
    "immediate_scrambler": lambda n: swi3score.make_immediate_scrambler_levels(n),
    "immediate_scrambler_mid": lambda n: swi3score.make_immediate_scrambler_levels(
        n, mid_interval=True),
    "immediate_sample_size": lambda n: swi3score.make_immediate_sample_size_levels(n),
    "enablech_curr": lambda n: swi3score.make_enablech_curr_write_levels(n, 63),
    "running_port_write": lambda n: swi3score.make_running_port_write_levels(n, 0x0B, 0),
}


def _smallest(make, most=64):
    """The smallest samples_per_channel up to `most` that `make` builds a fixture at (a
    DSCR fixture raises below the count that holds its block); none fails the test."""
    for n in range(1, most + 1):
        try:
            make(n)
            return n
        except ValueError:
            pass
    pytest.fail(f"no samples_per_channel up to {most} builds the fixture")


@pytest.mark.parametrize("length", ["long", "smallest"])
@pytest.mark.parametrize("name", sorted(_FIXTURES))
def test_a_long_fixture_decodes_clean(name, length):
    make = _FIXTURES[name]
    d = _decode_levels(make(400 if length == "long" else _smallest(make)))
    assert [g["column_count"] for g in d.segments()] == [2, 8]
    cmds = d.commands()
    assert all(c["crc_valid"] for c in cmds)
    assert sum(c["command"] == "Ping" for c in cmds) > 10   # keep-alive Pings throughout


@pytest.mark.parametrize("make", [
    lambda n: swi3score.make_dscr_disable_levels(n),
    lambda n: swi3score.make_dscr_disable_levels(n, disable_all=True),
    lambda n: swi3score.make_dscr_enable_levels(n),
    lambda n: swi3score.make_dscr_enable_levels(n, enable_channel=True),
    lambda n: swi3score.make_dscr_channel_set_levels(n, 0x3, 0x1, 0),
])
@pytest.mark.parametrize("count", [0, 3, 8])
def test_a_dscr_fixture_too_short_for_its_block_raises(make, count):
    """The message names the samples_per_channel the caller passed: below the domain
    (demo_arg_domains), or in it and too short for the fixture's other arguments."""
    with pytest.raises(ValueError, match=f"samples_per_channel {count} (is outside|leaves no "
                                         f"room for the event block)"):
        make(count)


def test_the_dscr_lands_one_interval_later_per_sample():
    """From the smallest sample count that holds the DSCR block, each further sample moves
    the DSCR one 64-row interval later, as its documented commit point does."""
    rows = []
    for n in (14, 15, 16):
        d = _decode_levels(swi3score.make_dscr_channel_set_levels(n, 0x3, 0x1, 0))
        [row] = [c["bus_row"] for c in d.commands() if c["command"] == "DSCR"]
        rows.append(row)
    assert np.diff(rows).tolist() == [64, 64]
    with pytest.raises(ValueError):
        swi3score.make_dscr_channel_set_levels(13, 0x3, 0x1, 0)


def test_a_long_dscr_disable_keeps_dp0_uninterrupted():
    n = 400
    d = _decode_levels(swi3score.make_dscr_disable_levels(n))
    dp0 = sorted((a for a in d.audio() if a["dp"] == 0), key=lambda a: a["index"])
    assert len(dp0) == 2 * n
    wrong = [a["index"] for a in dp0 if a["value"] != _sine(0, a["index"], 15)]
    assert not wrong, wrong[:10]


def test_the_demo_sine_is_correct_at_sample_size_31():
    d = _decode_levels(swi3score.make_immediate_sample_size_levels(16, 31, 31, 8))
    dp0 = [a for a in d.audio() if a["dp"] == 0]
    assert len(dp0) == 32
    wrong = [(a["index"], hex(a["value"])) for a in dp0 if a["value"] != _sine(0, a["index"], 31)]
    assert not wrong, wrong[:5]


@pytest.mark.parametrize("cds", [0, 4, 7, 9, 15])
def test_the_phy3_demo_rejects_a_cds_column_off_the_row_or_on_a_port(cds):
    with pytest.raises(ValueError, match="cds_column"):
        swi3score.make_demo_levels_phy3(20, cds_column=cds)


@pytest.mark.parametrize("cds", [2, 3, 12])
def test_the_phy3_demo_accepts_a_free_cds_column(cds):
    assert len(swi3score.make_demo_levels_phy3(20, cds_column=cds)["levels"]) > 0


def test_a_known_count_framed_without_a_valid_command_is_reported_as_guessed():
    def framed(levels, forced):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.forced_column_count = forced
        return list(framing_samples(_decode_levels(levels, st)))

    assert framed(list(swi3score.make_demo_levels(8)), 2) == []
    rng = np.random.default_rng(1)
    noise = [bool(b) for b in rng.integers(0, 2, 50_000)]
    guessed = framed(noise, 8)
    assert len(guessed) == 1 and guessed[0] < 8 * _SPU


def test_one_valid_command_in_the_window_confirms_the_framing():
    """A 4-column stream whose Column-0 CDS carries `n` Pings and idle spacers, the other
    columns holding the level: one CRC-valid command is enough to place Column 0, none is
    a guess."""
    from test_native_command_parser import _idle, _ping

    def framed(n):
        cds = _idle(4)
        for _ in range(n):
            cds += _ping() + _idle(2)
        levels = _bus(4, {0: cds + _idle(4)})
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.forced_column_count, st.decode_audio = 4, False
        d = _decode_levels(levels, st)
        return sum(c["crc_valid"] for c in d.commands()), len(framing_samples(d))

    assert framed(0) == (0, 1)
    assert framed(1) == (1, 0)


# ---- column detection -------------------------------------------------------------------

def _cds(phases):
    from test_native_command_parser import _idle
    out = _idle(4)
    for p in phases:
        out += p + _idle(2)
    return out + _idle(4)


def _pings(n, *, corrupt=False):
    """`n` Pings; `corrupt` replaces each one's first CRC byte after the CRC is computed."""
    from test_native_command_parser import PING, SPACER, _bits, _header, _ping, _tok
    if not corrupt:
        return [_ping() for _ in range(n)]
    syms = _header(PING, 0xFFF, [0x00])
    syms[8] = swi3score.encode_codeword(0x5A)                  # comma, 6 header, 1 packet
    ping = [b for s in [*syms, SPACER] for b in _bits(s)] + [b for _ in range(12)
                                                             for b in _bits(_tok(0))]
    return [ping] * n


def _framing(levels, forced=0):
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.forced_column_count, st.decode_audio = forced, False
    return _decode_levels(levels, st)


@pytest.mark.parametrize("cols", range(2, 33, 2))
def test_the_column_count_is_detected_up_to_the_widest(cols):
    d = _framing(_bus(cols, {0: _cds(_pings(3))}))
    assert d.column_count == cols
    assert sum(c["crc_valid"] for c in d.commands()) == 3


def test_a_command_whose_crc_fails_does_not_place_column_0():
    """A forced 4-column count over Pings whose CRC fails: no CRC-valid command places
    Column 0, so the framing is a guess; the same Pings intact place it."""
    for corrupt, guesses in ((False, 0), (True, 1)):
        d = _framing(_bus(4, {0: _cds(_pings(3, corrupt=corrupt))}), forced=4)
        assert len(framing_samples(d)) == guesses, corrupt


def test_on_a_tie_between_phases_the_first_even_offset_is_column_0():
    """Columns 0 and 2 of a 4-column bus each carry three CRC-valid commands, Pings on one
    and WriteA32s on the other: both phases score alike, and the first (offset 0) is taken
    as Column 0, by the blind detector and by a known count's phase search."""
    from test_native_command_parser import _write
    for forced in (0, 4):
        for col0, col2, name in ((_pings(3), [_write()] * 3, "Ping"),
                                 ([_write()] * 3, _pings(3), "WriteA32")):
            d = _framing(_bus(4, {0: _cds(col0), 2: _cds(col2)}), forced)
            assert d.column_count == 4
            assert {c["command"] for c in d.commands() if c["crc_valid"]} == {name}, forced


def _eight_column_csv(tmp_path) -> str:
    """The demo's config CSV with NumColumns 8."""
    import csv
    import io

    from swi3s_studio.model.bus_config import demo_config
    rows = list(csv.reader(io.StringIO(demo_config().to_csv())))
    for r in rows:
        if r and r[0] == "NumColumns_REG":
            r[1] = "7"
    path = tmp_path / "eight.csv"
    path.write_text("\n".join(",".join(r) for r in rows) + "\n", encoding="utf-8")
    return str(path)


def _sixteen_column_stretch(levels, n_rows):
    """`n_rows` rows of the demo's 16-column stretch, from a row start well past its commit."""
    src0 = _decode_levels(levels).segments()[-1]["start_ui"] - 1 + 33_000 * 16 + 6
    return levels[src0:src0 + n_rows * 16]


def test_a_clock_resume_detects_its_column_count_with_a_config_csv_as_without(tmp_path):
    """A clock pause after which a 16-column wire resumes: the resume adopts the 16 it
    detects and opens a section, with a config CSV of 8 columns as without one."""
    levels = list(swi3score.make_demo_levels(3000))
    join = 6_000                                   # inside the 2-column segment
    resumed = levels[:join] + _sixteen_column_stretch(levels, 20_000)
    path = _eight_column_csv(tmp_path)

    def counts(csv_path):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.resume_points = [join * _SPU]
        st.config_text = text_of(csv_path)
        return [g["column_count"] for g in _decode_levels(resumed, st).segments()]
    assert counts("")[-1] == 16
    assert counts(path) == counts("")


def test_a_command_confidence_resync_reframes_a_config_csvs_count(tmp_path):
    """A capture whose first rows hold no command, then a 16-column wire: a config CSV of 8
    columns frames the first rows at 8, and the command-confidence resync re-frames at the 16
    the wire's commands give, as it re-frames the guessed count of a decode without the CSV."""
    levels = list(swi3score.make_demo_levels(6000))
    quiet = 300_000                                # past the leading detect window
    noise = np.random.default_rng(1).integers(0, 2, quiet).astype(bool).tolist()
    capture = noise + _sixteen_column_stretch(levels, 60_000)

    def decode(csv_path):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.config_text = text_of(csv_path)
        d = _decode_levels(capture, st)
        return d.segments(), [(c["command"], c["start_sample"]) for c in d.commands()
                              if c["crc_valid"]]
    free, eight = decode(""), decode(_eight_column_csv(tmp_path))
    assert eight[0][0]["column_count"] == 8 and free[0][0]["column_count"] != 8
    assert free[0][-1]["column_count"] == eight[0][-1]["column_count"] == 16
    assert eight[1] and eight[1] == free[1]
