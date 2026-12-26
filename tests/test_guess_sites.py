"""Decoder.h holds the one list of the Decoder.guesses() sites.

Contract (Decoder::Guess): the sites the list names are exactly the sites Decoder.cpp records,
and each has an import note (Session._GUESS_NOTES). The sites the list states are recorded
without decode_audio are the only ones a decode with decode_audio False records, and the
re-detect and dlv-lock sites are recorded there. Oracle: the source text, and decodes of
synthetic streams."""
import os
import re
from pathlib import Path

import numpy as np
import pytest
import swi3score
from config_text import text_of
from test_dlv_geometry import _idle_cds_levels

from swi3s_studio.ingest import transitions
from swi3s_studio.session import Session

_NATIVE = Path(__file__).parents[1] / "native" / "swi3score"
_CSV = os.path.join(os.path.dirname(__file__), "fixtures", "flow_control_demo.csv")


def _listed():
    """(every site the Decoder.h list names, the sites it states need no decodeAudio)."""
    text = (_NATIVE / "Decoder.h").read_text(encoding="utf-8")
    block = text[text.index("This is the list of every site."):text.index("struct Guess {")]
    sites = set()
    for line in block.splitlines():
        m = re.match(r"\s*//   (\S.*?)(?:\s{2,}|$)", line)
        if m:
            sites |= {t for t in re.split(r"[,\s]+", m.group(1)) if re.fullmatch(r"[a-z]+(-[a-z]+)*", t)}
    framing = re.search(r"clock sites \(([^)]*)\)", " ".join(
        x.strip(" /") for x in block.splitlines()))
    return sites, {t.strip() for t in framing.group(1).split(",")}


def _recorded():
    """Every site Decoder.cpp pushes, directly, through guessPhase or through nameUnknown."""
    text = (_NATIVE / "Decoder.cpp").read_text(encoding="utf-8")
    sites = set(re.findall(r'mGuesses\.push_back\(\{"([a-z-]+)"', text))
    sites |= set(re.findall(r'guessPhase\("([a-z-]+)"', text))
    sites |= set(re.findall(r'push_back\(\{"(unknown-field)"', text))
    sites |= {"dlv-lock"} if re.search(r'push_back\(\{"dlv-lock"', text) else set()
    return sites


# The sites the Session's link-control decisions add beside the decoder's (`_link_guesses`).
_LINK_SITES = {"dlv-columns", "other-family"}


def test_the_list_names_every_site_the_decoder_records_and_each_has_a_note():
    listed, without_audio = _listed()
    assert listed == _recorded()
    assert without_audio < listed
    assert set(Session._GUESS_NOTES) == listed | _LINK_SITES


def _sites(d):
    return {g["site"] for g in d.guesses()}


def _memory(levels, audio, csv=None):
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.decode_audio = audio
    if csv:
        s.config_text = text_of(csv)
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, 98_304_000, 4), s)
    d.run()
    return d


def _dlv(audio):
    levels = _idle_cds_levels(10_000)
    cap = transitions.build_dlv_capture_from_levels(levels, [16] * 10_000, 10.0, 100_000_000)
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.decode_audio = audio
    s.dlv = True
    s.cds_horizontal_start = 2
    s.forced_column_count = 16
    d = swi3score.Decoder(swi3score.DlvSampleSource(np.asarray(cap.clock_edges, np.uint64),
                                                    bool(cap.initial_clock), 100_000_000, 16,
                                                    10.0), s)
    d.run()
    return d


def _redetect_cut():
    levels = swi3score.make_column_change_levels(2, 16, 6000, 12000)
    return levels[16_000:]            # holds the commit, not its NumColumns write


_CASES = {
    "re-detect": lambda audio: _memory(_redetect_cut(), audio),
    "dlv-lock": _dlv,
    "phy2 join": lambda audio: _memory(swi3score.make_demo_levels(200)[40_000:], audio),
    "flow join under its CSV": lambda audio: _memory(
        swi3score.make_demo_levels_flow_control(200)[200_000:], audio, _CSV),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_only_the_stated_sites_are_recorded_without_decode_audio(case):
    listed, without_audio = _listed()
    quiet, full = _sites(_CASES[case](False)), _sites(_CASES[case](True))
    assert quiet <= without_audio, quiet - without_audio
    assert full <= listed
    if case in ("re-detect", "dlv-lock"):
        assert case in quiet and case in full
