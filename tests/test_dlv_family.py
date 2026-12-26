"""Each capture's PHY family, orientation and column count.

A capture's family is decided on its first audio stretch of at least PAIR_MIN_EDGES edges: by
the PHY its opening bring-up names, else by a pair test of edges matched in time over that
stretch (`dlv_detect`). DP is the line high in a start pulse, else the orientation whose decode
reads CRC-valid commands. The column count at a mid-stream join is native's scoring rule
(`column_pick_cases`). Every decision taken without evidence is noted once, by its one owner.
"""
from collections import Counter

import link_shapes as ls
import numpy as np
import pytest
import swi3score
from column_pick_cases import CASES

from swi3s_studio.analysis import dlv_detect
from swi3s_studio.analysis.link_control import decode_link_control
from swi3s_studio.analysis.subcapture import locate_subcapture
from swi3s_studio.ingest import transitions

pytestmark = pytest.mark.gui

_F = (0.0005, 0.005, 0.05, 0.5, 0.995, 0.9999)
_PICK_NOTE = "column count"
_LOCK_NOTE = "row phase"
_FAMILY_NOTE = "switches between the forwarded clock and DLV"
_SWAP_NOTE = "two channels are swapped"


def _ref(phy=3):
    return ls.texts(ls.valid(ls.session(ls.plain(phy))[0].commands))


def _defective(defect, f):
    p = ls.plain(3)
    ce, de = p.clock_edges.astype(np.int64), p.data_edges.astype(np.int64)
    k = min(int(f * ce.size), ce.size - 2)
    if defect == "glitch":
        t = (int(ce[k]) + int(ce[k + 1])) // 2
        ce = np.sort(np.concatenate([ce, [t, t + 1]]))
    elif defect == "dropped":
        de = np.delete(de, min(int(f * de.size), de.size - 1))
    elif defect == "skewed":
        ce = ce.copy()
        ce[k] += 1
    return ls.capture(ce, de, p.initial_clock, p.initial_data, p.sample_rate_hz)


def _pair_cases():
    rows = [pytest.param(d, f, id=f"{d}-{f:g}") for d in ("glitch", "dropped", "skewed")
            for f in _F]
    rows += [pytest.param("warm-prefixed", None, id="warm-prefixed"),
             pytest.param("residual-link-control", None, id="residual-link-control")]
    return rows


def _pair_capture(defect, f):
    if defect == "warm-prefixed":
        return ls.part(3, "warm")
    if defect == "residual-link-control":
        c = ls.cold(3)
        return ls.opening_inside(c, int(c.clock_edges[8]))
    return _defective(defect, f)


def _sub(cap, where):
    ce = cap.clock_edges
    if where == "opening":
        return cap.subcapture(0, int(ce[3000]))
    return cap.subcapture(int(ce[20000]), int(ce[23000]))


@pytest.mark.parametrize("defect,f", _pair_cases())
def test_a_pair_is_recognised_by_time(defect, f):
    """A DLV pair with an unmatched edge anywhere, or link control before its first audio
    stretch, is a DLV capture: it decodes as PHY3, and Locate refuses it."""
    cap = _pair_capture(defect, f)
    s, _notes = ls.session(cap)
    assert s.is_dlv
    got, ref = Counter(ls.texts(ls.valid(s.commands))), Counter(_ref())
    assert sum((ref - got).values()) <= 1
    with pytest.raises(ValueError, match="PHY3"):
        locate_subcapture(cap, _sub(ls.plain(2), "mid"))


@pytest.mark.parametrize("cold_start", [False, True], ids=["plain", "cold"])
@pytest.mark.parametrize("phy", [1, 2])
def test_fbcse_is_never_a_pair(phy, cold_start):
    """No cut of an FBCSE demo is a DLV capture: 60 cuts each, from every part of it."""
    whole = ls.cold(phy) if cold_start else ls.plain(phy)
    ce = whole.clock_edges
    failed = []
    for k in np.linspace(0, ce.size - 200, 60).astype(int):
        s, _notes = ls.session(ls.opening_inside(whole, int(ce[k]) - 1 if k else 0))
        if s.is_dlv:
            failed.append(int(k))
    assert not failed


def test_one_signal_on_both_channels_is_no_pair():
    """One signal recorded on both channels matches in time edge for edge, but its levels are
    equal, not opposite: no pair."""
    p = ls.plain(3)
    cap = ls.capture(p.clock_edges, p.clock_edges, p.initial_clock, p.initial_clock,
                     p.sample_rate_hz)
    assert not ls.session(cap)[0].is_dlv


@pytest.mark.parametrize("where", ["opening", "mid"])
@pytest.mark.parametrize("main", ["plain", "cold", "glitch", "dropped", "warm-prefixed"])
def test_locate_refuses_every_phy3_capture(main, where):
    cap = {"plain": ls.plain(3), "cold": ls.cold(3), "warm-prefixed": ls.part(3, "warm")}.get(
        main) or _defective(main, 0.005)
    with pytest.raises(ValueError, match="PHY3"):
        locate_subcapture(cap, _sub(cap, where))
    if main != "dropped":           # past a dropped DN edge both lines hold one level: no pair
        with pytest.raises(ValueError, match="PHY3"):
            locate_subcapture(ls.plain(2), _sub(cap, where))


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_column_pick_rule(case):
    _id, scores, known, want = case
    pick = dlv_detect.ColumnPick.choose(scores, inverted=known)
    assert (pick.columns, pick.inverted, pick.evidence) == want


def _rate_demo(rate):
    """The PHY3 demo stream at `rate`, built from its levels after a Cold Start, so its rows
    hold CRC-valid commands at every rate: Safe-Lock-4 until the commit to 16 columns."""
    d = swi3score.make_demo_levels_phy3(300, 2)
    spu = (rate / transitions.DLV_ROW_RATE_HZ) / 16.0
    return transitions.prepend_cold_start(transitions.build_dlv_capture_from_levels(
        d["levels"], d["row_columns"], spu, rate), phy_number=3)


_SAID = {"dlv-columns", "dlv-lock", "resync"}


@pytest.mark.parametrize("rate", [500_000_000, 491_520_000, 250_000_000, 245_760_000,
                                  125_000_000], ids=lambda r: f"{r / 1e6:g}MHz")
@pytest.mark.parametrize("swapped", [False, True], ids=["stored", "swapped"])
def test_a_phy3_pair_joined_anywhere_keeps_its_commands(swapped, rate):
    """A PHY3 capture joined at any edge of its bring-up, every 100 µs through its Safe-Lock
    stretch, or anywhere in audio mode, decodes every CRC-valid command of the whole capture
    that starts more than a row after the join, or says its column count or row phase is a
    guess: a lost command is never silent."""
    whole = _rate_demo(rate)
    full, _ = ls.session(whole)
    row = rate / transitions.DLV_ROW_RATE_HZ
    ce = whole.edges("clock")
    cuts = {int(e) + d for e in ce[:14] for d in (-1, 0, 1)} | set(whole.edges("data")[:12].tolist())
    audio = int(full.link_control.audio_start_sample)
    commit = int(full.segments[1]["start_sample"])
    assert [int(g["column_count"]) for g in full.segments] == [4, 16]
    cuts |= set(range(audio + ls.us(whole, 50), commit + ls.us(whole, 200), ls.us(whole, 100)))
    rng = np.random.default_rng(rate)
    last = max(start for _text, start in ls.valid(full.commands))
    cuts |= set(rng.integers(audio, last - int(2 * row), size=20).tolist())
    silent = []
    for cut in sorted(cuts):
        part = ls.opening_inside(whole, cut)
        s, _notes = ls.session(part.exchanged() if swapped else part)
        want = Counter(ls.texts(ls.valid(full.commands, cut + int(row))))
        assert want, cut
        got = Counter(ls.texts(ls.valid(s.commands)))
        native = s.decoder.guesses()
        said = {g["site"] for g in native + s._link_guesses(native)} & _SAID
        if want - got and not said:
            silent.append((cut, sum((want - got).values())))
    assert not silent, f"{len(silent)} of {len(cuts)} joins lose commands silently: {silent[:6]}"


def _phystart_moved(phy, low_us):
    c = ls.cold(phy)
    ps = int(c.clock_edges[13])
    d = ls.us(c, low_us - 80)

    def moved(e):
        e = e.astype(np.int64)
        return np.where(e > ps, e + d, e)
    return ls.capture(moved(c.clock_edges), moved(c.data_edges), c.initial_clock,
                      c.initial_data, c.sample_rate_hz), ps


@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut-at-audio"])
@pytest.mark.parametrize("phy", [1, 2, 3])
@pytest.mark.parametrize("low_us", [64, 72, 80, 88, 90, 96])
def test_a_phystart_low_of_any_legal_length(low_us, phy, cut):
    """A PhyStart low of any length Man_tPhyStart allows: the family, the commands, and an
    audio start set only where the capture holds audio mode after it."""
    cap, ps = _phystart_moved(phy, low_us)
    if cut:
        cap = ls.opening_inside(cap, ps + ls.us(cap, low_us) - 1)
    s, _notes = ls.session(cap)
    assert s.is_dlv == (phy == 3)
    ref = Counter(_ref(phy) if cut else ls.texts(ls.valid(ls.session(ls.cold(phy))[0].commands)))
    assert not ref - Counter(ls.texts(ls.valid(s.commands)))
    r = s.link_control
    if cut:
        assert r.sequence == "none"
    else:
        assert (r.sequence, r.phy_name) == ("cold", f"PHY{phy}")
        assert r.audio_start_sample == ps + ls.us(cap, 80)


def _held_from(got, ref):
    g, r = ls.texts(got), ls.texts(ref)
    return next(k for k in range(len(r) + 1) if g[len(g) - (len(r) - k):] == r[k:])


@pytest.mark.parametrize("n", [1000, 15000, 18000, 20000, 30000])
@pytest.mark.parametrize("lead", ["start", "late"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_an_unnamed_warm_start_keeps_the_count_from_before_the_stop(phy, lead, n):
    """A later Warm Start runs no Safe-Lock rows: it frames at the column count committed before
    the stop, and when the capture holds no committed count, at the count before the stop, which
    one note names. The restart's commands are decoded from the first that count frames on."""
    cap, a, b, shift = ls.relinked(phy, "warm", lead, n, 0.005)
    s, notes = ls.session(cap)
    assert [r.sequence for r in s.link_controls] == ["none", "warm"]
    assert s.link_controls[1].safe_lock_columns is None
    before = [g for g in s.segments if int(g["start_sample"]) < shift][-1]
    after = [g for g in s.segments if int(g["start_sample"]) >= shift and g["restart"]]
    assert after and after[0]["column_count"] == before["column_count"]
    guesses = [g for g in s.decoder.guesses() if g["site"] == "warm-start"]
    assert len(guesses) <= 1
    assert len([m for m in notes if m.startswith("The Warm Start at sample")]) == len(guesses)
    if not ls.wakes_in_spec(phy, lead, n):
        return                       # the part wakes at another count: out of spec after it
    ref = ls.valid(ls.session(b)[0].commands)
    got = ls.valid(s.commands, shift, shift=shift)
    k = _held_from(got, ref)
    assert k < len(ref)
    if k:
        assert [g for g in s.decoder.guesses() if g["site"] in ("resync", "warm-start")]


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_an_opening_warm_start_takes_the_detected_count(phy):
    """A capture that opens with a Warm Start decodes as the capture with no bring-up does, at
    the count the decode detects; PHY3's is a DLV capture."""
    s, _notes = ls.session(ls.part(phy, "warm"))
    assert [r.sequence for r in s.link_controls] == ["warm"]
    assert s.is_dlv == (phy == 3)
    assert ls.texts(ls.valid(s.commands)) == _ref(phy)


@pytest.mark.parametrize("which", ["first", "later-8000", "later-20000"])
def test_a_swapped_phy3_pair_with_a_bring_up(which):
    """A PHY3 capture whose channels are swapped decodes as the capture stored the right way
    round, with one note that says so."""
    if which == "first":
        cap = ls.cold(3)
    else:
        cap = ls.relinked(3, "cold", "start", int(which.split("-")[1]), 0.005)[0]
    s, notes = ls.session(cap.exchanged())
    assert ls.texts(ls.valid(s.commands)) == ls.texts(ls.valid(ls.session(cap)[0].commands))
    assert len([m for m in notes if _SWAP_NOTE in m]) == 1


def _note_case(case):
    p = ls.plain(3)
    ce = p.clock_edges
    if case == "join-many":
        return ls.opening_inside(p, int(ce[20000]))
    if case == "join-none":
        return p.subcapture(int(ce[100]), int(ce[700]))
    if case == "warm-later":
        return ls.relinked(2, "warm", "late", 20000, 0.005)[0]
    assert case == "other-family"
    return ls.join(ls.cold(3), ls.cold(2), ls.us(p, 5000))[0]


@pytest.mark.parametrize("case,want", [("join-many", {"pick": 1}), ("join-none", {"pick": 1}),
                                       ("warm-later", {"warm": 1}),
                                       ("other-family", {"family": 1})])
def test_each_decision_is_noted_once(case, want):
    """One decision, one note: a join whose count no NumColumns commit confirms is noted once,
    however many commands decode at it, by native
    when its recovered clock recorded the phase as a guess and by analysis otherwise; a later
    Warm Start with no committed count once (native); a bring-up of the other family once."""
    _s, notes = ls.session(_note_case(case))
    seen = {"pick": len([m for m in notes if _PICK_NOTE in m or _LOCK_NOTE in m]),
            "warm": len([m for m in notes if m.startswith("The Warm Start at sample")]),
            "family": len([m for m in notes if _FAMILY_NOTE in m])}
    assert seen == {k: want.get(k, 0) for k in seen}


@pytest.mark.parametrize("join_us", [450, 1050])
def test_the_pick_note_names_the_commits_the_decode_follows(join_us):
    """A PHY3 join before the capture's NumColumns commit, which the decode does not follow,
    says that no commit the decode follows confirms the count, not that the capture holds
    none."""
    p = ls.plain(3)
    commit = ls.plain_segments(3)[1]
    cut = ls.us(p, join_us)
    assert cut < commit
    s, notes = ls.session(ls.opening_inside(p, cut))
    assert len(s.segments) == 1
    picked = [m for m in notes if _PICK_NOTE in m and "is a guess" in m]
    assert len(picked) == 1
    assert "no NumColumns commit the decode follows confirms it" in picked[0]
    assert "in the capture" not in picked[0]


@pytest.mark.parametrize("first,then", [(3, 2), (2, 3)])
def test_the_session_decodes_the_family_the_capture_has(first, then):
    """A bring-up followed by 30 audio edges, a stop and a Cold Start of the other family: the
    family is the second's (the first stretch is too short to decide), the Session decodes it,
    and the first bring-up, of the other family, is listed first and noted once."""
    a = ls.part(first, "cold")
    k = int(np.searchsorted(a.clock_edges, decode_link_control(a).audio_start_sample))
    a = a.subcapture(0, int(a.clock_edges[k + 30]) + 1)
    cap, _shift = ls.join(a, ls.part(then, "cold"), ls.us(a, 2000), hold=(False, False))
    s, notes = ls.session(cap)
    family = dlv_detect.capture_family(cap)
    assert (family.kind, family.basis) == ("DLV" if then == 3 else "FBCSE", "named")
    assert s.is_dlv == (then == 3)
    assert [(r.sequence, r.phy_name) for r in s.link_controls] == [("cold", f"PHY{first}"),
                                                                   ("cold", f"PHY{then}")]
    named = [m for m in notes if _FAMILY_NOTE in m]
    assert len(named) == 1 and f"PHY{first}" in named[0]


@pytest.mark.parametrize("first,then", [(3, 2), (2, 3)])
def test_a_bring_up_of_the_other_family_is_named(first, then):
    """A bring-up that would switch between the forwarded clock and DLV is not followed: the
    decode runs on through it, and a note names its sample and its PHY."""
    lead = ls.cold(first)
    cap, shift = ls.join(lead, ls.cold(then), ls.us(lead, 5000))
    s, notes = ls.session(cap)
    assert [r.sequence for r in s.link_controls] == ["cold"]
    named = [m for m in notes if _FAMILY_NOTE in m]
    assert len(named) == 1 and f"PHY{then}" in named[0]
    lead_ref = ls.texts(ls.valid(ls.session(lead)[0].commands))
    assert ls.texts(ls.valid(s.commands, 0, shift)) == lead_ref


def test_a_clock_with_a_near_idle_data_line_is_no_pair():
    """A clock of 200 edges whose data line moves twice, each time beside a clock edge, is no
    pair: the counts differ by more than a pair allows, however few edges the data line has."""
    ce = np.arange(1, 201, dtype=np.int64) * 100
    cap = ls.capture(ce, [6003, 13003], False, False, 125_000_000)
    assert not dlv_detect.is_pair(cap)
    assert dlv_detect.capture_family(cap).kind == "FBCSE"
