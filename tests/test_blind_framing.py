"""Framing a capture with no bring-up across a column-count change.

Contract (Decoder.run, the commit re-detect, Decoder.guesses):
- A window is framed by the count the capture holds where it starts: the commands and audio
  before a later count change are kept (the detector's leading framing), and the change is
  followed at its commit.
- A commit whose NumColumns_Next the capture does not hold re-detects at once: the UIs from
  its SSP row are scored at every even count with Column 0 at that row, the count with the
  most CRC-valid command phases (at least two; ties to the smaller count) is stated as the
  NumColumns_Next the commit copies, and the commit takes effect at its SSP as for a written
  one: the new count from the SSP row, the ports it configures placed from it. Each such
  inference is one `re-detect` guess; it makes NumColumns_Next known, so a later commit
  that writes no NumColumns needs none.
- With no evidence (fewer than two phases) the count is kept and a guess records it.
- A leading window that frames no CRC-valid command at any count is framed at the cold-start
  count (or a whole CSV's), which is not held: the first resync after it runs the blind
  detector, so a capture that opens with more noise than the window decodes the audio that
  follows as the stream alone does, and its commands from that resync on, with a `resync`
  and a `leading-detect` guess. A command the stream holds before that resync (in the window
  the noise ends in) may be lost; no command is decoded that the stream alone does not hold.

Dimensions: the count pair (even counts 2..32), where the capture starts (before the
NumColumns write, between it and the commit, after the commit), and the second commit; for
the noise prefix, its length (shorter and longer than the window) x the PHY2 demo's cut in
its 8-column region.
Out of scope: PHY3 (its count is the recovered clock's, N-F); the memory source's odd-UI
cut (tests cut at even UIs). Oracle: the uncut stream decoded from its start
(starts_at_cold_start True), whose commands and audio the cut must reproduce from the first
command it frames on. Every input is synthetic."""
import json
import random
import re
from pathlib import Path

import pytest
import swi3score
from register_fields import address, registers_of

_RATE, _SPU = 100_000_000, 4
_BEFORE, _AFTER = 6000, 12000


def _decode(levels, cold):
    s = swi3score.DecoderSettings(starts_at_cold_start=cold)
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), s)
    d.run()
    return d


def _valid(d, offset=0):
    return [(c["start_sample"] + offset, c["command"]) for c in d.commands() if c["crc_valid"]]


def _audio(d, offset=0):
    a = d.audio_columns()
    return {(int(t) + offset, int(v)) for t, v in zip(a["start_sample"], a["value"])}


def _marks(levels, whole):
    """UI positions in the uncut stream: the NumColumns write's start and end, the first
    commit's end and its SSP's first UI."""
    cmds = [c for c in whole.commands() if c["crc_valid"]]
    write = next(c for c in cmds if c["command"] == "WriteA32" and c["address"] == 0x1081)
    commit = next(c for c in cmds if c["command"] == "SSCR")
    ssp = whole.segments()[1]["start_ui"]
    return (write["start_sample"] // _SPU, write["end_sample"] // _SPU,
            commit["end_sample"] // _SPU, int(ssp))


_PAIRS = [(2, 4), (2, 8), (2, 16), (8, 16), (4, 2), (16, 8), (6, 12)]
_PAIRS += random.Random(0x5EED).sample(
    [(a, b) for a in range(2, 33, 2) for b in range(2, 33, 2) if a != b], 6)


@pytest.fixture(scope="module", params=_PAIRS, ids=[f"{a}to{b}" for a, b in _PAIRS])
def pair(request):
    a, b = request.param
    levels = swi3score.make_column_change_levels(a, b, _BEFORE, _AFTER)
    whole = _decode(levels, True)
    assert [g["column_count"] for g in whole.segments()][:2] == [a, b]
    return a, b, levels, whole


@pytest.mark.parametrize("where", ["start", "before-write", "after-write", "after-commit"])
def test_nothing_lost_at_a_blind_start(pair, where):
    a, b, levels, whole = pair
    write, written, commit, ssp = _marks(levels, whole)
    cut = {"start": 0, "before-write": write - 4000, "after-write": written,
           "after-commit": commit + 64}[where] // 2 * 2
    d = _decode(levels[cut:], False)
    offset = cut * _SPU
    mine = _valid(d, offset)
    assert mine, "no command framed"
    first = mine[0][0]
    theirs = [c for c in _valid(whole) if c[0] >= first]
    assert set(theirs) <= set(mine)
    # No sample at a wrong count or position; every sample, with its value, when the cut
    # holds every write of the port's setup. The fields it names are then only those the
    # stream never writes, which the whole decode reads at the same reset.
    assert ({t for t, _v in _audio(d, offset) if t >= first}
            <= {t for t, _v in _audio(whole)})
    if where in ("start", "before-write"):
        assert {x for x in _audio(whole) if x[0] >= first} <= _audio(d, offset)
        written = {(dev, a) for dev, a, _v in whole.committed_registers()}
        for g in d.guesses():
            port = re.fullmatch(r"device (\d+) DP(\d+)", g["what"])
            if g["site"] == "unknown-field" and port:      # a device's unheld enables: no port
                dev, dp = (int(x) for x in port.groups())
                assert not [f for f in g["values"] if any(
                    (dev, address(b, dp, o)) in written for b, o in registers_of(f))], g


@pytest.mark.parametrize("where", ["after-write", "mid-setup"])
def test_commit_of_unknown_next_follows_at_once(pair, where):
    a, b, levels, whole = pair
    write, written, commit, ssp = _marks(levels, whole)
    cut = (written if where == "after-write" else (written + commit) // 2) // 2 * 2
    d = _decode(levels[cut:], False)
    segs = d.segments()
    at_b = [g for g in segs if g["column_count"] == b]
    assert at_b, segs
    # The new count from the SSP row: within one row of the uncut decode's.
    assert abs(at_b[0]["start_ui"] + cut - ssp) <= b, (at_b[0], ssp, cut)
    redetects = [g for g in d.guesses() if g["site"] == "re-detect"]
    assert [g["what"] for g in redetects] == [str(b)]


def test_second_commit_needs_no_redetect():
    levels = swi3score.make_column_change_levels(2, 16, _BEFORE, _AFTER)
    whole = _decode(levels, True)
    _write, written, _commit, _ssp = _marks(levels, whole)
    d = _decode(levels[written // 2 * 2:], False)
    assert sum(c["command"] == "SSCR" and c["crc_valid"] for c in d.commands()) == 2
    assert len([g for g in d.guesses() if g["site"] == "re-detect"]) == 1


def test_a_written_next_needs_no_redetect():
    levels = swi3score.make_column_change_levels(2, 16, _BEFORE, _AFTER)
    whole = _decode(levels, True)
    write, _written, _commit, _ssp = _marks(levels, whole)
    d = _decode(levels[(write - 4000) // 2 * 2:], False)
    assert not [g for g in d.guesses() if g["site"] == "re-detect"]
    assert [g["column_count"] for g in d.segments()][:2] == [2, 16]


def test_no_evidence_keeps_the_count_and_records_it():
    """A leading window with no CRC-valid command at any count is framed at the cold-start
    count and recorded, when commands appear later; a capture with none records nothing."""
    rng = random.Random(7)
    noise = [bool(rng.getrandbits(1)) for _ in range(300_000)]
    stream = noise + swi3score.make_demo_levels(32)
    d = _decode(stream, False)
    lead = [g for g in d.guesses() if g["site"] == "leading-detect"]
    assert [(g["basis"], g["what"]) for g in lead] == [("no CRC-valid command at any count", "2")]
    assert any(c["crc_valid"] for c in d.commands())
    assert not [g for g in _decode(noise, False).guesses() if g["site"] == "leading-detect"]


def test_the_session_notes_a_re_detect():
    from swi3s_studio import import_notes
    from swi3s_studio.ingest.transitions import build_capture_from_levels
    from swi3s_studio.session import Session
    levels = swi3score.make_column_change_levels(2, 16, _BEFORE, _AFTER)
    _write, written, _commit, _ssp = _marks(levels, _decode(levels, True))
    with import_notes.collect() as notes:
        Session(build_capture_from_levels(levels[written // 2 * 2:]), source={"type": "test"})
    assert any("framed 16 columns" in n.message and "NumColumns_Next is not in the capture"
               in n.message for n in notes)


def _phy12_counts_are_even():
    """Whether data/registers.json's SLC NumColumns states the PHY1/2 even-count rule."""
    regs = json.loads((Path(__file__).parents[1] / "data" / "registers.json").read_text())
    field = next(f for b in regs["blocks"] if b["name"] == "SLC" for r in b["registers"]
                 for f in r["fields"] if f["name"] == "NumColumns")
    return field["valid"] == "PHY1/2: even ColumnCount only"


@pytest.mark.parametrize("a, b", [(2, 3), (3, 2), (5, 7), (31, 32), (32, 31)])
def test_the_fixture_refuses_a_count_phy2_cannot_frame(a, b):
    """make_column_change_levels builds a PHY2 stream, which by the SLC NumColumns rule frames
    an even ColumnCount only: an odd count raises ValueError naming the rule."""
    assert _phy12_counts_are_even()
    with pytest.raises(ValueError, match="even ColumnCount only"):
        swi3score.make_column_change_levels(a, b, 10, 10)


def test_the_fixture_builds_every_even_pair_at_the_ends_of_the_range():
    for a, b in [(2, 32), (32, 2), (2, 2), (32, 32)]:
        assert swi3score.make_column_change_levels(a, b, 10, 10)


_DEMO = swi3score.make_demo_levels(200)


@pytest.mark.parametrize("cut", [10_000, 30_000])
@pytest.mark.parametrize("noise", [20_000, 300_000, 500_000, 600_000])
def test_a_capture_that_opens_with_noise_frames_what_follows(noise, cut):
    """Random levels, then the PHY2 demo cut in its 8-column region: the audio equals the cut
    alone's, shifted by the noise. A prefix shorter than the detector's window decodes the
    cut's commands too; a longer one decodes them from the resync that ends the leading
    window's count on, a command before that resync may be lost (500000: the noise ends in
    the second window), and no other command is decoded. It records the count it framed the
    noise at and the one the resync adopted."""
    rng = random.Random(7)
    prefix = [bool(rng.getrandbits(1)) for _ in range(noise)]
    alone = _decode(_DEMO[cut:], False)
    d = _decode(prefix + _DEMO[cut:], False)
    theirs, mine = _valid(alone, noise * _SPU), _valid(d)
    assert theirs and _audio(alone) and _audio(d) == _audio(alone, noise * _SPU)
    if noise <= 262_144:
        assert mine == theirs
    else:
        resync = d.segments()[1]["start_ui"] * _SPU
        assert set(mine) <= set(theirs)
        assert [c for c in theirs if c[0] >= resync] == [c for c in mine if c[0] >= resync]
        assert all(c[0] < resync for c in set(theirs) - set(mine))
        assert (set(theirs) - set(mine) != set()) == (noise == 500_000)
    sites = {g["site"] for g in d.guesses()}
    assert ({"resync", "leading-detect"} <= sites) == (noise > 262_144), sites
