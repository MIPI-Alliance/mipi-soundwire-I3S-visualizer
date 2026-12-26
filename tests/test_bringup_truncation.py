"""A sequence the capture cuts: a result holds only what the capture shows.

Measured against the capture's last edge on either line: every sample field lies at or before
it; a PHY is named only from all PHY_NUMBER_BITS bits; PhyStart only when an edge lies at least
PHYSTART_LOW_MIN_US after it with no DP rise between; an audio start only when an edge lies at or
after it; a length row and `bus_reset_sample` only when the pulse's rise is in the capture
(`LinkControlResult`). A sequence the capture ends inside starts no decode.
"""
import link_shapes as ls
import numpy as np
import pytest

from swi3s_studio.analysis import link_control as lc
from swi3s_studio.analysis.link_control import decode_link_control, decode_link_controls
from swi3s_studio.analysis.measurements import _bringup_rows
from swi3s_studio.ingest import transitions

pytestmark = pytest.mark.gui

_RATES = (2_000_000, 10_000_000, 100_000_000, 500_000_000)
# DP edge indices in `transitions.cold_start_edges`: the LC:10 rise and fall, each PHY-number
# bit's falling edge, PhyStart.
_RISE, _FALL, _BIT_FALLS, _PHYSTART = 2, 3, (5, 7, 9, 11), 13


def _lc_then_audio(phy_number, rate, audio_us=2000.0):
    """A Cold Start selecting `phy_number`, then audio mode: the clock toggling every 0.25 µs
    (at least one sample) and the data line every fourth clock edge, half a UI after it.
    (capture, its DP edges in the link control)."""
    dp, dn, end, dn_end = transitions.cold_start_edges(phy_number, rate)
    spp = rate / 1e6
    ui = max(2, int(round(0.25 * spp)))
    n = int(audio_us * spp / ui)
    clk = end + np.arange(n, dtype=np.int64) * ui
    dat = clk[1::4] + ui // 2
    cap = ls.capture(np.concatenate([dp.astype(np.int64), clk]),
                     np.concatenate([dn.astype(np.int64), dat]), False, False,
                     rate)
    return cap, dp.astype(np.int64)


def _claims(r, last, rate, rise_in=True, bits_in=None, phy_number=None):
    """The clauses `r` breaks, measured against `last`, the capture's last edge."""
    spp = rate / 1e6
    bad = []
    for name in ("bus_reset_sample", "phy_select_sample", "phystart_sample", "audio_start_sample"):
        v = getattr(r, name)
        if v is not None and int(v) > last:
            bad.append(f"{name} past the end")
    if r.phy_number is not None:
        if bits_in is not None and not bits_in:
            bad.append("phy from fewer than 4 bits")
        elif phy_number is not None and r.phy_number != phy_number:
            bad.append(f"phy {r.phy_number} for {phy_number}")
    if r.phystart_sample is not None and last < int(r.phystart_sample) + lc.PHYSTART_LOW_MIN_US * spp:
        bad.append("phystart with no edge after its low")
    if r.audio_start_sample is not None and last < int(r.audio_start_sample):
        bad.append("audio start with no edge after it")
    if not rise_in and (r.bus_reset_sample is not None or any(
            t["param"] in ("Man_tReset10", "Man_tWarmStart10") for t in r.timing)):
        bad.append("length of a pulse whose rise is cut")
    return bad


def _ends(cap, upto):
    """Each edge of either line up to sample `upto`, plus one sample, and the middle of each gap
    after one."""
    e = np.unique(np.concatenate([cap.edges("clock"), cap.edges("data")]))
    e = e[e <= upto]
    mids = (e[:-1] + e[1:]) // 2
    return sorted(set((e + 1).tolist()) | set(mids.tolist()))


@pytest.mark.parametrize("swapped", [False, True], ids=["stored", "swapped"])
@pytest.mark.parametrize("rate", _RATES, ids=lambda r: f"{r // 1_000_000}MHz")
@pytest.mark.parametrize("phy_number", range(16))
def test_a_capture_cut_inside_a_start_sequence_claims_nothing_it_does_not_show(
        phy_number, rate, swapped):
    whole, dp = _lc_then_audio(phy_number, rate)
    if swapped:
        whole = whole.exchanged()
    upto = int(dp[_PHYSTART]) + int(200 * rate / 1e6)
    failed = []
    for end in _ends(whole, upto):
        cut = ls.ending_at(whole, end)
        last = ls.last_edge(cut)
        bits_in = int(dp[_BIT_FALLS[-1]]) < end
        for r in decode_link_controls(cut):
            for why in _claims(r, last, rate, bits_in=bits_in, phy_number=phy_number):
                failed.append((end, why))
    assert not failed, f"{len(failed)} cut points: {failed[:6]}"


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_cut_after_each_bit_clock_edge_names_no_wrong_phy(phy):
    """Cut one sample after each DP edge of the PHY-number burst: no PHY is named before the
    fourth bit is clocked, and no audio start is given before audio mode."""
    rate = 10_000_000
    whole, dp = _lc_then_audio(phy, rate)
    failed = []
    for i in range(_RISE, _PHYSTART + 2):
        end = int(dp[i]) + 1 if i < dp.size else int(dp[-1]) + int(81 * rate / 1e6)
        r = decode_link_control(ls.ending_at(whole, end))
        if r.phy_name is not None and i < _BIT_FALLS[-1]:
            failed.append((i, r.phy_name))
        if r.audio_start_sample is not None and int(r.audio_start_sample) >= end:
            failed.append((i, "audio start past the end"))
    assert not failed


def _warm_then_audio(rate):
    spp = rate / 1e6
    rise, fall = int(50 * spp), int(510 * spp)
    start = fall + int(80 * spp)
    ui = max(2, int(round(0.25 * spp)))
    clk = start + np.arange(int(2000 * spp / ui), dtype=np.int64) * ui
    return ls.capture(np.concatenate([[rise, fall], clk]), clk[1::4] + ui // 2, False, False,
                      rate), fall


@pytest.mark.parametrize("after_us", [1, 10, 40, 79, 100])
@pytest.mark.parametrize("rate", _RATES, ids=lambda r: f"{r // 1_000_000}MHz")
def test_a_capture_cut_after_a_warm_start_pulse(rate, after_us):
    """A Warm Start cut before 80 µs of its PhyStart low shows no audio start; one that holds
    audio mode after it does."""
    whole, fall = _warm_then_audio(rate)
    end = fall + int(after_us * rate / 1e6)
    r = decode_link_control(ls.ending_at(whole, end))
    assert r.sequence == "warm"
    if after_us < 80:
        assert r.audio_start_sample is None
    else:
        assert r.audio_start_sample == fall + int(round(80 * rate / 1e6))


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_capture_starting_inside_a_start_sequence(phy):
    """A capture opening before the LC:10 rise holds the whole sequence; one opening inside
    LC:10 with at least ACK_VS_WARM_US of it left is a Cold Start with its PHY and no Bus Reset
    length; one opening later in the sequence holds no bring-up."""
    whole = ls.cold(phy)
    dp = whole.edges("clock")
    rise, fall = int(dp[_RISE]), int(dp[_FALL])
    min_visible = int(lc.ACK_VS_WARM_US * whole.sample_rate_hz / 1e6)
    e = np.unique(np.concatenate([dp[:_PHYSTART + 3], whole.edges("data")[:12]]))
    starts = sorted({int(x) + d for x in e for d in (-1, 0, 1)} | set(((e[:-1] + e[1:]) // 2)
                                                                     .tolist()))
    failed = []
    for s in starts:
        r = decode_link_control(ls.opening_inside(whole, s))
        has_len = any(t["param"] == "Man_tReset10" for t in r.timing)
        if s < rise:
            want = ("cold", f"PHY{phy}", True, rise - s)
        elif s <= fall - min_visible:
            want = ("cold", f"PHY{phy}", False, None)
        else:
            want = ("none", None, False, None)
        got = (r.sequence, r.phy_name, has_len, r.bus_reset_sample)
        if got != want:
            failed.append((s, got, want))
    assert not failed, f"{len(failed)} of {len(starts)}: {failed[:5]}"


@pytest.mark.parametrize("kind", ["cold", "warm"])
@pytest.mark.parametrize("phy", [1, 2])
def test_a_capture_ending_inside_a_later_start_sequence(phy, kind):
    """A later start sequence the capture ends inside is shown as far as it goes, claims nothing
    past the end, and restarts no decode; the lead-in keeps its commands."""
    cap, a, b, shift = ls.relinked(phy, kind, "late", 20000, 0.005)
    lead_ref = ls.texts(ls.valid(ls.session(a)[0].commands))
    seq_edges = np.unique(np.concatenate([b.edges("clock")[:_PHYSTART + 1],
                                          b.edges("data")[:12]])) + shift
    failed = []
    for end in (seq_edges + 1).tolist():
        cut = ls.ending_at(cap, end)
        last = ls.last_edge(cut)
        later = decode_link_controls(cut)[1:]
        bits_in = kind == "cold" and int(b.edges("clock")[_BIT_FALLS[-1]]) + shift < end
        for r in later:
            failed += [(end, why) for why in _claims(r, last, cap.sample_rate_hz,
                                                     bits_in=bits_in, phy_number=phy)]
            if r.audio_start_sample is not None:
                failed.append((end, "a cut sequence with an audio start"))
        s, _notes = ls.session(cut)
        if s._restart_points():
            failed.append((end, "restart"))
        if ls.texts(ls.valid(s.commands, 0, shift)) != lead_ref:
            failed.append((end, "lead-in commands"))
    assert not failed, f"{len(failed)} points: {failed[:6]}"


def test_statistics_show_no_bring_up_for_a_cut_sequence():
    """The Statistics rows of a Cold Start cut before its fourth bit name no PHY and no Safe-Lock
    width, and one cut inside its PhyStart low has no Man_tPhyStart row."""
    whole, dp = _lc_then_audio(2, 500_000_000)
    rows = _bringup_rows(decode_link_control(ls.ending_at(whole, int(dp[_BIT_FALLS[-1]]) - 1)))
    assert not [r for r in rows if r[0] in ("Selected PHY", "Safe-Lock")]
    rows = _bringup_rows(decode_link_control(ls.ending_at(whole, int(dp[_PHYSTART]) + 1000)))
    assert not [r for r in rows if r[0] == "Man_tPhyStart"]
