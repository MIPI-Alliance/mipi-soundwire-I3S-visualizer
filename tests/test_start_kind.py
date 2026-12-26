"""The start kind a Session decodes with is the one it states, for the capture as finally read.

Contract (Session._configure_phy, _BringupInputs, DecoderSettings.starts_at_cold_start):
- The start kind is one of the decode inputs a first bring-up sets, with the PHY it names,
  its Safe-Lock count, a DLV source's audio start and the clock pauses it accounts for
  (resume_points). Each decode records every DecoderSettings field it ran with and its DLV
  source; a first bring-up rejected after a decode is decoded again whenever a decode
  prepared without it would run with other ones. The decode kept received the restart and
  resume points the Session's final bring-ups give.
- The kind is True exactly when the capture says it starts at reset (a generated stream that
  is not cut) or opens with a whole Cold Start the Session keeps; a cut capture, a capture that
  opens with a Warm Start, and one that joins a running bus are False, a later Cold Start
  included.

Dimensions: source (file, demo) x first bring-up (none, Cold, Warm, a rejected Cold with an
unrecognised PHY, a later Cold after a join) x cut, and a rejected Cold or Warm whose audio
start follows a clock pause, which the rejection makes a resume point, uncut (none, inside the bring-up, just after it,
deep into audio). Each case asserts that the kind the Decoder received equals the kind the
Session states and the kind the case's construction implies; that the audio and the guesses
equal those of a decode of the same capture and settings with that kind; and that the import
notes follow from it: a file's notes include each guess's note, a demo gives none, a capture
decoded from reset names no unknown field, and a join that decodes audio names one.

Oracle: the construction of each case. Every input is synthetic (the PHY2 demo)."""
import functools

import numpy as np
import pytest
import swi3score
import test_link_restart as lr
from handoff_ledger import assert_matches

from swi3s_studio import import_notes
from swi3s_studio.analysis.link_control import clock_resumes, decode_link_control
from swi3s_studio.ingest import transitions
from swi3s_studio.ingest.capture import Capture
from swi3s_studio.session import Session

pytestmark = pytest.mark.gui

_AUDIO = 64
_JOIN_NOTES = ("does not hold its", "descrambler settles")


def _end(cap) -> int:
    return int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 1


def _joined_late(cut):
    """The PHY2 Cold Start demo from sample `cut` on: a capture that joins its audio."""
    full = transitions.demo_capture(300, cold_start=True, phy=2)
    edges, levels = [], []
    for e, initial in ((full.clock_edges, full.initial_clock), (full.data_edges, full.initial_data)):
        edges.append(e[e >= cut] - np.uint64(cut))
        levels.append(bool(initial) ^ bool(int(np.sum(e < cut)) & 1))
    return Capture(edges[0], edges[1], levels[0], levels[1], full.sample_rate_hz, source="test")


def _paused(cap, at, gap):
    """`cap` with its clock and data held from sample `at` for `gap` samples."""
    clk, dat = (np.where(e > at, e + np.uint64(gap), e) for e in (cap.clock_edges, cap.data_edges))
    return Capture(clk, dat, cap.initial_clock, cap.initial_data, cap.sample_rate_hz, source="test")


def _paused_phantom_warm():
    """A joined-late PHY2 demo with a 5 ms clock pause 1.2 ms in: audio mode on both sides of
    a pause, which holds no start pulse."""
    b = _joined_late(2_000_000)
    return _paused(b, lr._us(b, 1200), int(lr._GAP_S * b.sample_rate_hz))


def _paused_phantom_cold():
    """A plain PHY2 demo's first 300000 samples, a 5 ms clock stop, then a joined-late PHY2
    demo: audio mode on both sides of a stop, which holds no start pulse."""
    plain = transitions.demo_capture(_AUDIO)
    b = _joined_late(2_000_000)
    cap, _shift = lr._relinked(plain.subcapture(0, 300_000), b,
                               int(lr._GAP_S * b.sample_rate_hz))
    return cap


@functools.lru_cache(maxsize=None)
def _base(bringup):
    """(capture, audio start of its genuine first bring-up or 0, written from reset)."""
    if bringup == "none":
        return transitions.demo_capture(_AUDIO), 0, True
    if bringup == "cold":
        cap = transitions.demo_capture(_AUDIO, cold_start=True)
        return cap, int(decode_link_control(cap).audio_start_sample), True
    if bringup == "warm":
        full = Session.from_demo(200, phy=2, cold_start=True)
        a = full.capture
        b = a.subcapture(int(full.segments[-1]["start_sample"]) + 2000, _end(a) - 1)
        if b.initial_clock:
            b = b.subcapture(int(b.clock_edges[0]), int(b.clock_edges[-1]))
        cap = lr._warm_prefixed(b)
        return cap, int(decode_link_control(cap).audio_start_sample), False
    plain = transitions.demo_capture(_AUDIO)
    if bringup == "rejected cold":
        return plain.subcapture(1000, _end(plain)), 0, False
    if bringup == "paused join after a stop":
        return _paused_phantom_cold(), 0, True
    if bringup == "paused join":
        return _paused_phantom_warm(), 0, False
    assert bringup == "later cold"
    cold = transitions.demo_capture(_AUDIO, cold_start=True)
    cap, _shift = lr._relinked(plain.subcapture(200_000, _end(plain)), cold,
                               int(lr._GAP_S * cold.sample_rate_hz))
    return cap, 0, False


def _case(source, bringup, cut):
    """(capture, Session source, the start kind the construction implies)."""
    cap, a0, from_reset = _base(bringup)
    at = {"none": 0, "inside": a0 // 2 if a0 else 1000, "after": a0 + 5000,
          "deep": a0 + 200_000}[cut]
    if at:
        cap = cap.subcapture(at, _end(cap))
    else:
        cap = cap.subcapture(0, _end(cap))           # a copy, whose flag is set below
        cap.starts_at_reset = source == "demo" and from_reset
    kind = not at and (bringup == "cold" or cap.starts_at_reset)
    return cap, ({"type": "demo"} if source == "demo" else {"type": "file", "path": "x"}), kind


@pytest.fixture
def received(monkeypatch):
    """{id(decoder): (decoder, settings.starts_at_cold_start, settings, (restart points,
    resume points) as received)} for each Decoder built."""
    made = {}
    real = swi3score.Decoder

    def spy(source, settings):
        d = real(source, settings)
        made[id(d)] = (d, settings.starts_at_cold_start, settings,
                       (list(settings.restart_points), list(settings.resume_points)))
        return d
    monkeypatch.setattr(swi3score, "Decoder", spy)
    return made


def _bare(capture, settings, kind):
    settings.starts_at_cold_start = kind
    d = swi3score.Decoder(capture.sample_source(), settings)
    d.run()
    return d


def _audio(cols):
    return [tuple(int(cols[f][i]) for f in ("device", "dp", "channel", "start_sample", "value"))
            for i in range(len(cols["value"]))]


def _expected_notes(session, guesses):
    shown, notes = {}, []
    cold = session.link_control.sequence == "cold"
    for g in guesses:
        if cold and g["site"] in Session._MOOT_AFTER_A_COLD_START:
            continue
        shown[g["site"]] = shown.get(g["site"], 0) + 1
        if shown[g["site"]] <= Session._GUESSED_FRAMING_SHOWN:
            notes.append(Session._GUESS_NOTES[g["site"]].format(**g))
    return notes


def _final_points(s):
    """The restart and resume points the Session's final bring-ups give."""
    return s._restart_points(), [] if s.is_dlv else clock_resumes(s.capture, s.link_controls)


# The paused bases are read whole: each holds a clock pause in audio mode, no bring-up.
_CASES = ([(b, c) for b in ("none", "cold", "warm", "rejected cold", "later cold")
           for c in ("none", "inside", "after", "deep")]
          + [("paused join after a stop", "none"), ("paused join", "none")])


@pytest.mark.parametrize("bringup, cut", _CASES)
@pytest.mark.parametrize("source", ["file", "demo"])
def test_the_session_decodes_with_the_start_kind_it_states(received, source, bringup, cut):
    cap, src, kind = _case(source, bringup, cut)
    with import_notes.collect() as collected:
        s = Session(cap, source=src)
    d, got, settings, points = received[id(s.decoder)]
    assert (got, s._starts_at_cold_start()) == (kind, kind)
    assert points == _final_points(s)
    bare = _bare(s.capture, settings, kind)
    assert _audio(s.audio_columns()) == _audio(bare.audio_columns())
    assert list(s.decoder.guesses()) == list(bare.guesses())
    messages = [n.message for n in collected]
    if source == "demo":
        assert not any(m in n for n in messages for m in _JOIN_NOTES), messages
    else:
        assert set(_expected_notes(s, bare.guesses())) <= set(messages)
    sites = {g["site"] for g in bare.guesses()}
    if kind:
        assert not sites & {"unknown-field", "settling"}, sites
    elif s.audio_count and bringup != "warm":
        assert "unknown-field" in sites, sites


def test_the_rejected_cold_case_is_what_it_claims():
    """The rejected-Cold base, a demo joined after audio began, holds no start pulse: the
    edges read no bring-up."""
    cap, _a0, _reset = _base("rejected cold")
    assert decode_link_control(cap).sequence == "none"
    with import_notes.collect():
        s = Session(cap, source={"type": "test"})
    assert s.link_control.sequence == "none"


@pytest.mark.parametrize("bringup, sequences", [("warm", ["warm"]),
                                                ("later cold", ["none", "cold"]),
                                                ("paused join after a stop", ["none"]),
                                                ("paused join", ["none"])])
def test_the_bringup_cases_are_what_they_claim(bringup, sequences):
    cap, _a0, _reset = _base(bringup)
    with import_notes.collect():
        s = Session(cap, source={"type": "test"})
    assert [r.sequence for r in s.link_controls] == sequences


@pytest.mark.parametrize("bringup, detected, source, valid", [
    ("paused join after a stop", "none", "demo", 40), ("paused join", "none", "file", 19)])
def test_a_rejected_bringup_decodes_with_the_resume_point_it_leaves(received, bringup, detected,
                                                                     source, valid):
    """A clock pause in audio mode holds no bring-up, so it is a resume point, and the decode
    receives it: the demo-flagged base decodes the commands after the pause, and the file
    route's decodes with the pause."""
    cap, src, _kind = _case(source, bringup, "none")
    assert decode_link_control(cap).sequence == detected
    with import_notes.collect():
        s = Session(cap, source=src)
    _d, _got, _settings, points = received[id(s.decoder)]
    assert s.link_control.sequence == "none"
    assert len(points[1]) == 1 and points == _final_points(s)
    assert sum(1 for c in s.commands if c["crc_valid"]) == valid


def test_a_cold_cut_deep_into_audio_is_decoded_as_a_join(received):
    """The PHY2 Cold Start demo cut 200000 samples into audio holds no start pulse, and the
    decode names the fields it does not hold."""
    cap = transitions.demo_capture(200, cold_start=True)
    a0 = int(decode_link_control(cap).audio_start_sample)
    cut = cap.subcapture(a0 + 200_000, _end(cap))
    assert decode_link_control(cut).sequence == "none"
    with import_notes.collect() as notes:
        s = Session(cut, source={"type": "file", "path": "x"})
    assert received[id(s.decoder)][1] is False
    assert any("does not hold its" in n.message for n in notes)
    assert any("ScramblerEn" in g["values"] for g in s.decoder.guesses()
               if g["site"] == "unknown-field")
    assert np.all(s.audio_columns()["value"] == _bare(
        s.capture, received[id(s.decoder)][2], False).audio_columns()["value"])


_PER_PHY = "test_a_cut_cold_start_demo_decodes_as_a_join_on_every_phy"


def _accounts_for_the_audio(whole, s, at) -> bool:
    """Whether the decode `s` of a capture cut at `at` accounts for the audio of the uncut
    decode `whole` from there: every sample it decodes lies where `whole` has one, a port
    whose values differ is named by an `unknown-field` guess, and a port it runs enabled at
    its end and decodes no sample of is named by a `no-audio` guess."""
    def samples(d, shift):
        cols = d.audio_columns()
        return {(int(dv), int(dp), int(ch), int(t) + shift): int(v) for dv, dp, ch, t, v in zip(
            cols["device"], cols["dp"], cols["channel"], cols["start_sample"], cols["value"])}
    ref = {k: v for k, v in samples(whole, 0).items() if k[3] >= at}
    got = samples(s, at)
    named = {(g["site"], g["what"]) for g in s.decoder.guesses()}
    if any(k not in ref for k in got):
        return False
    for port in {k[:2] for k in got}:
        differs = any(ref[k] != v for k, v in got.items() if k[:2] == port)
        if differs and ("unknown-field", f"device {port[0]} DP{port[1]}") not in named:
            return False
    enabled = {(p["device_number"], p["dp_number"])
               for p in s.decoder.config_dataports()["dataports"] if p["enabled"]}
    return all(("no-audio", f"device {dv} DP{dp}") in named
               for dv, dp in enabled - {k[:2] for k in got})


def test_a_cut_cold_start_demo_decodes_as_a_join_on_every_phy(received):
    """Each PHY's Cold Start demo, cut inside its bring-up, just after it and 100000 and
    200000 samples into audio, read as a file: the Decoder receives False and the Session
    states it, a cut that holds the setup decodes every sample the uncut capture does, and a
    deep cut accounts for the uncut capture's audio from there (`_accounts_for_the_audio`).
    A case the hand-off ledger holds must fail, and is reported as owed."""
    seen = set()
    for phy in (1, 2, 3):
        cap = transitions.demo_capture(_AUDIO, cold_start=True, phy=phy)
        a0 = int(decode_link_control(cap).audio_start_sample)
        with import_notes.collect():
            whole = Session(cap, source={"type": "test"})
        for cut, at in (("inside", a0 // 2), ("after", a0 + 5000), ("deep100k", a0 + 100_000),
                        ("deep", a0 + 200_000)):
            with import_notes.collect():
                s = Session(cap.subcapture(at, _end(cap)), source={"type": "file", "path": "x"})
            ok = received[id(s.decoder)][1] is False and s._starts_at_cold_start() is False
            if cut.startswith("deep"):
                ok = ok and _accounts_for_the_audio(whole, s, at)
            else:
                ok = ok and s.audio_count == whole.audio_count
            if not ok:
                seen.add(f"phy{phy}-{cut}")
    assert_matches(_PER_PHY, seen)
