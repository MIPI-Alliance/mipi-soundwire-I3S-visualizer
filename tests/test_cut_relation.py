"""Decoding a cut capture equals decoding the whole capture after the cut: every CRC-valid
command of the whole decode from the cut decode's first CRC-valid command on is in the cut
decode, at the same sample, and the cut decode has no other. A cut that holds fewer than two
CRC-valid commands gives the column detector no evidence (two phases at least) and may decode
none. Cuts fall at even UIs through the region after the demos' last column-count change, with
and without the config CSV. The whole capture is decoded from reset and a cut as a join
(DecoderSettings.starts_at_cold_start)."""
import os

import pytest
import swi3score

_RATE, _SPU = 98_304_000, 4          # MemorySampleSource: sample = UI x _SPU
_CSV = os.path.join(os.path.dirname(__file__), "fixtures", "flow_control_demo.csv")
FRACTIONS = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)


def _decode(levels, text=None, *, cold):
    st = swi3score.DecoderSettings(starts_at_cold_start=cold)
    if text is not None:
        st.config_text = text
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), st)
    d.run()
    return d


def _commands(d, shift=0):
    return {(c["command"], int(c["start_sample"]) + shift, bytes(c.get("data") or b""))
            for c in d.commands() if c["crc_valid"]}


@pytest.fixture(scope="module", params=["flow_control", "phy2"])
def whole(request):
    if request.param == "flow_control":
        levels = swi3score.make_demo_levels_flow_control(400)
        with open(_CSV, encoding="utf-8") as fh:
            text = fh.read()
    else:
        levels = swi3score.make_demo_levels(400)
        text = None
    d = _decode(levels, cold=True)
    last = int(d.segments()[-1]["start_ui"])
    return levels, text, last, _commands(d)


@pytest.mark.parametrize("with_csv", [False, True])
@pytest.mark.parametrize("fraction", FRACTIONS)
def test_a_cut_decodes_the_whole_captures_commands_after_the_cut(whole, fraction, with_csv):
    levels, text, last, reference = whole
    if with_csv and text is None:
        pytest.skip("this demo has no config CSV")
    k = (last + int(fraction * (len(levels) - last))) & ~1
    cut = _commands(_decode(levels[k:], text if with_csv else None, cold=False), shift=k * _SPU)
    if not cut:
        assert len([c for c in reference if c[1] >= k * _SPU]) < 2
        return
    first = min(c[1] for c in cut)
    assert cut == {c for c in reference if c[1] >= first}


def test_a_cut_between_the_write_and_the_commit_takes_the_csv_s_column_count():
    """Under a whole config CSV, a cut that holds a Commit Group 0 commit but not the
    NumColumns_Next write before it frames the commit at the CSV's NumColumns, and decodes
    after the commit the audio the whole capture decodes."""
    levels = swi3score.make_demo_levels_flow_control(64)
    with open(_CSV, encoding="utf-8") as fh:
        text = fh.read()

    def audio(d, shift=0, after=0):
        return {(a["device"], a["dp"], a["channel"], int(a["start_sample"]) + shift, a["value"])
                for a in d.audio() if int(a["start_sample"]) + shift > after}

    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.decode_audio = True
    st.config_text = text
    full = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), st)
    full.run()
    cmds = full.commands()
    write = max(int(c["end_sample"]) for c in cmds
                if c["crc_valid"] and c["command"].startswith("Write") and c["address"] == 0x1081)
    commit = min(int(c["start_sample"]) for c in cmds if c["crc_valid"] and c["is_commit"])
    assert write < commit
    k = (write // _SPU + 16) & ~1
    st = swi3score.DecoderSettings(starts_at_cold_start=False)
    st.decode_audio = True
    st.config_text = text
    cut = swi3score.Decoder(swi3score.MemorySampleSource(levels[k:], _RATE, _SPU), st)
    cut.run()
    assert cut.segments()[-1]["column_count"] == 16
    assert not [g for g in cut.guesses() if g["site"] == "re-detect"]
    reference = audio(full, after=commit)
    assert reference
    assert audio(cut, shift=k * _SPU, after=commit) == reference
