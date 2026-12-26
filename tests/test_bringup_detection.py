"""Where a bring-up is: every start sequence is found from its start pulse, read from the levels.

A start pulse is a stretch of at least ACK_VS_WARM_US in which neither line moves, DP is high and
DN is low, which DP enters by rising out of a stretch in which both lines are low and still. It
is a bring-up when the capture's start, a link-idle stretch of at least LINK_IDLE_MIN_US or its
own length anchors it (`link_control`'s module header). The captures are generated at the spec's
levels (`link_shapes`).
"""
import hashlib

import link_shapes as ls
import numpy as np
import pytest

from swi3s_studio.analysis import link_control as lc
from swi3s_studio.analysis.link_control import decode_link_control, decode_link_controls

pytestmark = pytest.mark.gui

_NS = (10, 30, 100, 1000, 4000, 7000, 7800, 8000, 8100, 8192, 8300, 9000, 10000, 12000, 15000,
       18000, 20000, 25000, 30000)
_GAPS = (0.0002, 0.005)


def _later_rise(r):
    return lc._start_pulse(r)


def _part_rise(b, kind):
    """Where the part's start pulse rises, in the part's samples."""
    if kind == "warm":
        return int(b.clock_edges[0])
    if kind == "cold_dl":
        return int(b.data_edges[2])
    return int(b.clock_edges[2])


def _settled_edges(cap):
    """The capture's edges on both lines under the glitch rule, as the anchors count them."""
    rate = cap.sample_rate_hz / 1e6
    gap = max(1, int(lc.GLITCH_MAX_US * rate))
    span = max(gap + 1, int(lc.MAN_TCLOCK_MIN_US * rate))
    return sum(int(lc._settled(cap.edges(line), gap, span).size) for line in ("clock", "data"))


def _restart_commands_hold(got, ref):
    """The restart's commands end with the reference's from some command on, and the decode
    reads at least the last one. Returns how many of the reference's first commands are lost."""
    g, r = ls.texts(got), ls.texts(ref)
    k = next(k for k in range(len(r) + 1) if g[len(g) - (len(r) - k):] == r[k:])
    assert k < len(r), "the restart decodes none of the reference's commands"
    return k


@pytest.mark.parametrize("gap", _GAPS, ids=lambda g: f"{g * 1e3:g}ms")
@pytest.mark.parametrize("n", _NS)
@pytest.mark.parametrize("lead", ["start", "late"])
@pytest.mark.parametrize("kind", ["cold", "cold_dl", "warm"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_restart_after_audio_mode_is_followed(phy, kind, lead, n, gap):
    """A Link brought up again after a lead-in of audio mode of any length is followed: the later
    bring-up is found at its start pulse and the decode restarts there; the lead-in decodes as it
    does alone. A Warm Start after an idle under LINK_IDLE_MIN_US is not a bring-up: the decode
    runs on through it. A start pulse at most START_PULSE_MAX_EDGES settled edges into the capture is
    its first bring-up. A Warm Start frames at the
    count before the stop; where the generated part wakes at another count (out of spec,
    `link_shapes.wakes_in_spec`) only that framing is asserted after the restart."""
    cap, a, b, shift = ls.relinked(phy, kind, lead, n, gap)
    s, _notes = ls.session(cap)
    alone_a, _ = ls.session(a)
    lead_ref = ls.valid(alone_a.commands)
    lead_edges = _settled_edges(a)
    kinds = [r.sequence for r in s.link_controls]
    followed = kind != "warm" or gap >= lc.LINK_IDLE_MIN_US / 1e6
    stop = int(max(a.clock_edges[-1], a.data_edges[-1]))
    lead_got = ls.texts(ls.valid(s.commands, 0, stop + 1))
    in_spec = kind != "warm" or ls.wakes_in_spec(phy, lead, n)
    if in_spec or gap >= lc.LINK_IDLE_MIN_US / 1e6:
        assert lead_got[:len(lead_ref)] == ls.texts(lead_ref)                          # (iv)
    if lead_edges <= lc.START_PULSE_MAX_EDGES:          # anchored at the capture's start
        assert kinds == [kind[:4]]
        assert _later_rise(s.link_controls[0]) == shift + _part_rise(b, kind)
        return
    if not followed:
        assert kinds == ["none"]                                                       # (i')
        return
    assert kinds == ["none", kind[:4]]                                                 # (i)
    r = s.link_controls[-1]
    assert _later_rise(r) == shift + _part_rise(b, kind)
    assert [p for p in s._restart_points() if p[0] >= shift]                           # (ii)
    ref = ls.valid(ls.session(b)[0].commands)
    got = ls.valid(s.commands, shift, shift=shift)
    if kind == "warm":                                                                 # (iii)
        before = [g for g in s.segments if int(g["start_sample"]) < shift]
        after = [g for g in s.segments if int(g["start_sample"]) >= shift]
        assert after and (not before or after[0]["column_count"] == before[-1]["column_count"])
        if in_spec and _restart_commands_hold(got, ref):
            assert [g for g in s.decoder.guesses() if g["site"] in ("resync", "warm-start")]
    else:
        assert ls.texts(got) == ls.texts(ref)


@pytest.mark.parametrize("then", ["cold", "audio", "warm"])
@pytest.mark.parametrize("length", [0.00046, 0.0016, 0.005], ids=lambda x: f"{x * 1e3:g}ms")
@pytest.mark.parametrize("levels", ["00", "10", "01", "11"])
@pytest.mark.parametrize("phy", [2, 3])
def test_a_stop_is_never_a_start_pulse(phy, levels, length, then):
    """A stop holds whatever levels the lines had, for any length, and is no start pulse: after
    it a Cold Start is found at its LC:10, audio mode is no bring-up, and a Warm Start is a
    bring-up when the stop anchors it (at least LINK_IDLE_MIN_US)."""
    cap, b, shift = ls.stop_then(phy, levels, length, then)
    found = decode_link_controls(cap)
    assert found[0].sequence == "none"
    if then == "audio":
        assert [r.sequence for r in found] == ["none"]
        return
    if then == "warm" and length < lc.LINK_IDLE_MIN_US / 1e6:
        assert [r.sequence for r in found] == ["none"]
        return
    assert [r.sequence for r in found] == ["none", then]
    assert _later_rise(found[1]) == shift + _part_rise(b, then)
    if then == "cold":
        reset = [t["measured_us"] for t in found[1].timing if t["param"] == "Man_tReset10"]
        assert reset == [pytest.approx(1600.0, abs=0.01)]


@pytest.mark.parametrize("length", [0.0003, 0.002], ids=lambda x: f"{x * 1e3:g}ms")
@pytest.mark.parametrize("levels", ["10", "01"])
@pytest.mark.parametrize("phy", [2, 3])
def test_an_audio_pause_is_no_bring_up(phy, levels, length):
    """Audio mode paused at any level pair is no bring-up: the bring-ups found are the unpaused
    capture's."""
    whole = ls.cold(phy)
    k = int(whole.clock_edges.size // 2)
    at = int(whole.clock_edges[k])
    a = whole.subcapture(0, at)
    b = whole.subcapture(at - 1, ls.last_edge(whole) + 1)
    cap, _shift = ls.join(a, b, int(length * whole.sample_rate_hz),
                          hold=ls.STOP_LEVELS[levels])
    assert ([(r.sequence, r.phy_name) for r in decode_link_controls(cap)]
            == [(r.sequence, r.phy_name) for r in decode_link_controls(whole)])


def test_a_pulse_on_one_line_while_the_other_toggles_is_no_start_pulse():
    """DN held high for 600 µs while the clock runs (a long audio-data pulse) is no start pulse."""
    p = ls.plain(2)
    t0 = int(p.data_edges[p.data_edges.size // 2])
    t1 = t0 + ls.us(p, 600)
    de = p.data_edges.astype(np.int64)
    keep = de[(de <= t0) | (de > t1)]
    if not ls.level_after(keep[keep <= t0], p.initial_data):
        keep = np.sort(np.concatenate([keep, [t0 + 1]]))
    cap = ls.capture(p.clock_edges, keep, p.initial_clock, p.initial_data, p.sample_rate_hz)
    assert decode_link_control(cap).sequence == "none"
    assert decode_link_control(cap.exchanged()).sequence == "none"


@pytest.mark.parametrize("swapped", [False, True], ids=["stored", "swapped"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_dp_is_read_from_the_pulse_levels(phy, swapped):
    """DP is the line that is high during the start pulse, on either channel."""
    cap = ls.cold(phy).exchanged() if swapped else ls.cold(phy)
    r = decode_link_control(cap)
    assert (r.sequence, r.phy_name, r.lc_on_data_line) == ("cold", f"PHY{phy}", swapped)


def _glitched(cap, line, at, n):
    """`cap` with `n` edges 50 ns apart from sample `at` on `line`."""
    step = max(1, ls.us(cap, 0.05))
    extra = np.arange(n, dtype=np.int64) * step + int(at)
    ce, de = cap.clock_edges.astype(np.int64), cap.data_edges.astype(np.int64)
    if line == "DP":
        ce = np.sort(np.concatenate([ce, extra]))
    else:
        de = np.sort(np.concatenate([de, extra]))
    return ls.capture(ce, de, cap.initial_clock, cap.initial_data, cap.sample_rate_hz)


@pytest.mark.parametrize("line,n", [("DP", 2), ("DN", 2), ("DN", 3)])
@pytest.mark.parametrize("at", ["rise+1us", "middle", "fall-1us"])
def test_a_glitch_inside_a_start_pulse_keeps_it(line, n, at):
    """An even glitch cluster inside the LC:10 pulse leaves the bring-up as it was. An odd one on
    DN moves DN inside the pulse, so no start pulse is read: it fails safe as no bring-up."""
    cap = ls.cold(2)
    rise, fall = int(cap.clock_edges[2]), int(cap.clock_edges[3])
    where = {"rise+1us": rise + ls.us(cap, 1), "middle": (rise + fall) // 2,
             "fall-1us": fall - ls.us(cap, 1)}[at]
    got = decode_link_control(_glitched(cap, line, where, n))
    if n == 3:
        assert got.sequence == "none"
        return
    want = decode_link_control(cap)
    assert (got.sequence, got.phy_name, got.bus_reset_sample, got.audio_start_sample) == (
        want.sequence, want.phy_name, want.bus_reset_sample, want.audio_start_sample)


def _ring(cap, at, n=5, span_us=0.6):
    """`cap` with an `n`-edge ring spanning `span_us` on the clock line from its edge at `at`:
    the edge itself and n - 1 more, so the line settles at the edge's level (n odd)."""
    step = ls.us(cap, span_us) // (n - 1)
    extra = np.arange(1, n, dtype=np.int64) * step + int(at)
    ce = np.sort(np.concatenate([cap.clock_edges.astype(np.int64), extra]))
    return ls.capture(ce, cap.data_edges, cap.initial_clock, cap.initial_data,
                      cap.sample_rate_hz)


@pytest.mark.parametrize("edge", ["lc10-rise", "lc10-fall", "bit-fall", "phystart"])
@pytest.mark.parametrize("phy", [1, 2])
def test_a_ring_on_a_link_control_edge_keeps_the_decode(phy, edge):
    """A ring wider than the glitch gap but shorter than Man_tClock's minimum on a link-control
    edge settles to that edge: the bring-up and its Man_tPhyStart are those of the clean capture."""
    cap = ls.cold(phy)
    idx = {"lc10-rise": 2, "lc10-fall": 3, "bit-fall": 7, "phystart": 13}[edge]
    got = decode_link_control(_ring(cap, int(cap.clock_edges[idx])))
    want = decode_link_control(cap)
    row = lambda r: [round(t["measured_us"], 1) for t in r.timing  # noqa: E731
                     if t["param"] == "Man_tPhyStart"]
    assert (got.sequence, got.phy_name, got.audio_start_sample, row(got)) == (
        want.sequence, want.phy_name, want.audio_start_sample, row(want))


def _brute_settled(edges, gap, span):
    """The glitch rule walked edge by edge: runs of edges each within `gap` of the one before;
    a run spanning less than `span` leaves its first edge when odd and nothing when even, and a
    longer run is kept whole."""
    out, i = [], 0
    while i < len(edges):
        j = i + 1
        while j < len(edges) and edges[j] - edges[j - 1] <= gap:
            j += 1
        run = edges[i:j]
        if run[-1] - run[0] >= span:
            out.extend(run)
        elif len(run) % 2:
            out.append(run[0])
        i = j
    return out


def _seeded_edges(seed):
    rng = np.random.default_rng(seed)
    parts, t = [], 0
    for _ in range(40):
        kind = rng.integers(0, 4)
        if kind == 0:                                   # a lone edge
            parts.append([t])
        elif kind == 1:                                 # a glitch cluster within the gap
            k = int(rng.integers(2, 6))
            parts.append(list(t + np.cumsum(rng.integers(1, 4, size=k)) - 1))
        elif kind == 2:                                 # a ring wider than the gap
            k = int(rng.integers(3, 8))
            parts.append(list(t + np.arange(k) * int(rng.integers(3, 6))))
        else:                                           # a fast clock: every gap under the gap
            k = int(rng.integers(50, 400))
            parts.append(list(t + np.arange(k) * int(rng.integers(1, 5))))
        t = int(parts[-1][-1]) + int(rng.integers(8, 200))
    return np.asarray([e for p in parts for e in p], dtype=np.int64)


@pytest.mark.parametrize("seed", range(12))
def test_one_glitch_rule(seed):
    """`_settled` is the glitch rule: equal to a walk of it over seeded lone edges, glitch
    clusters, rings wider than the gap and fast clocks, which it keeps edge for edge."""
    edges = _seeded_edges(seed)
    gap, span = 4, 40
    assert list(lc._settled(edges, gap, span)) == _brute_settled(list(edges), gap, span)


def test_a_fast_audio_clock_is_kept_edge_for_edge():
    """A 500 MHz capture's audio clock, every gap under the glitch gap, is kept whole."""
    p = ls.plain(2)
    rate = p.sample_rate_hz
    ce = p.edges("clock")[:5000]
    gap = max(1, int(lc.GLITCH_MAX_US * rate / 1e6))
    span = int(lc.LC_TIMING_LIMITS["Man_tClock1"][0] * rate / 1e6)
    assert np.array_equal(lc._settled(ce, gap, span), ce)


def _cluster(cap, line, at, n, span_us=0.4):
    """`cap` with `n` edges on `line` ("clock" or "data") from sample `at`, spread over at most
    `span_us` (one sample apart when they do not fit): one cluster under the glitch rule."""
    step = max(1, ls.us(cap, span_us) // max(1, n - 1))
    extra = np.arange(n, dtype=np.int64) * step + int(at)
    ce, de = cap.clock_edges.astype(np.int64), cap.data_edges.astype(np.int64)
    if line == "clock":
        ce = np.unique(np.concatenate([ce, extra]))
    else:
        de = np.unique(np.concatenate([de, extra]))
    return ls.capture(ce, de, cap.initial_clock, cap.initial_data, cap.sample_rate_hz)


def _key(rs):
    return [(r.sequence, r.phy_name, r.bus_reset_sample, r.phystart_sample, r.audio_start_sample)
            for r in rs]


@pytest.mark.parametrize("n", [2, 8, 16, 64, 1000])
@pytest.mark.parametrize("line", ["clock", "data"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_glitch_in_a_link_idle_stretch_keeps_the_bring_up_after_it(phy, line, n):
    """An even cluster spanning under the rule's span, on either line inside the link-idle
    stretch before a Warm Start, settles away: the Warm Start is the same later bring-up."""
    cap, _a, _b, shift = ls.relinked(phy, "warm", "late", 2000, 0.0015)
    want = _key(decode_link_controls(cap))
    assert [k[0] for k in want] == ["none", "warm"]
    got = _key(decode_link_controls(_cluster(cap, line, shift - ls.us(cap, 750), n)))
    assert got == want


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_glitch_in_a_link_idle_stretch_keeps_the_warm_start_note(phy):
    """The Session lists the Warm Start after an idle glitch and carries its `warm-start` note."""
    cap, _a, _b, shift = ls.relinked(phy, "warm", "late", 2000, 0.0015)
    s, _notes = ls.session(_cluster(cap, "data", shift - ls.us(cap, 750), 2, 0.1))
    assert [r.sequence for r in s.link_controls] == ["none", "warm"]
    assert "warm-start" in {g["site"] for g in s.decoder.guesses()}


@pytest.mark.parametrize("n", [2, 16, 1000])
@pytest.mark.parametrize("offset_us", [-0.1, 0.0], ids=["before", "at"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_dn_glitch_at_a_sampling_edge_keeps_the_phy_number(phy, offset_us, n):
    """An even DN cluster on a PHY-number burst edge settles away: the bits read are those of
    the clean capture."""
    cap = ls.cold(phy)
    want = decode_link_control(cap).phy_number
    for at in cap.clock_edges[4:14]:
        got = decode_link_control(_cluster(cap, "data", int(at) + ls.us(cap, offset_us), n, 0.2))
        assert got.phy_number == want == phy, int(at)


@pytest.mark.parametrize("n", [9, 15, 17, 65, 1001])
@pytest.mark.parametrize("where", ["first", "later"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_ring_of_any_count_on_the_reset_rise_keeps_the_bring_up(phy, where, n):
    """An odd DP ring on the LC:10 rise, spanning under the rule's span, settles to the rise."""
    cap, off = (ls.cold(phy), 0) if where == "first" else \
        ls.relinked(phy, "cold", "late", 20000, 0.005)[::3]
    rise = int(cap.clock_edges[int(np.searchsorted(cap.clock_edges, off)) + 2])
    want = _key(decode_link_controls(cap))
    assert want[-1][0] == "cold"
    assert _key(decode_link_controls(_cluster(cap, "clock", rise, n))) == want


@pytest.mark.parametrize("n", [8, 10, 16, 64, 1000])
@pytest.mark.parametrize("at", ["middle", "rise+20ns"])
@pytest.mark.parametrize("where", ["first", "later"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_an_even_dn_cluster_of_any_count_in_the_reset_pulse_keeps_the_bring_up(phy, where, at, n):
    """An even DN cluster inside the LC:10 pulse, spanning under the rule's span, settles away."""
    cap, off = (ls.cold(phy), 0) if where == "first" else \
        ls.relinked(phy, "cold", "late", 20000, 0.005)[::3]
    i = int(np.searchsorted(cap.clock_edges, off)) + 2
    rise, fall = int(cap.clock_edges[i]), int(cap.clock_edges[i + 1])
    want = _key(decode_link_controls(cap))
    sample = (rise + fall) // 2 if at == "middle" else rise + ls.us(cap, 0.02)
    assert _key(decode_link_controls(_cluster(cap, "data", sample, n))) == want


def test_the_burst_walk_reads_only_link_control():
    """Every demo's walk reads its Cold Start; a long DP pulse with audio right after its fall is
    no start sequence."""
    for phy in (1, 2, 3):
        assert decode_link_control(ls.cold(phy)).sequence == "cold"
    p = ls.plain(2)
    rise = ls.us(p, 20)
    cap = ls.capture(np.concatenate([[rise, rise + ls.us(p, 600)],
                                     p.clock_edges.astype(np.int64) + rise + ls.us(p, 601)]),
                     p.data_edges.astype(np.int64) + rise + ls.us(p, 601), False, False,
                     p.sample_rate_hz)
    assert decode_link_control(cap).sequence == "none"


def _reset_then_train(n):
    """LC:00 for 50 µs, a 1.6 ms LC:10 reset, an 80 µs recovery low, then `n` DP edges 10 µs
    apart (link-control pulses), at 500 MHz: a Cold Start's shape for its first edges only."""
    r = 500
    dp = np.concatenate([[50 * r, 1650 * r], 1730 * r + np.arange(n, dtype=np.int64) * 10 * r])
    return ls.capture(dp, np.zeros(0, dtype=np.int64), False, False, 500_000_000)


@pytest.mark.parametrize("n", [11, 12, 50, 1000, 80_000])
def test_a_walk_past_the_longest_cold_start_is_no_bring_up(n):
    """After a Bus Reset, a train of link-control pulses longer than COLD_START_TRANSITIONS is
    no Cold Start: no bring-up, so the decode does not start at a Cold Start's reset."""
    assert [r.sequence for r in decode_link_controls(_reset_then_train(n))] == ["none"]


@pytest.mark.parametrize("n", [1, 5, 10])
def test_a_train_the_capture_ends_inside_is_a_cut_cold_start(n):
    """A train within COLD_START_TRANSITIONS that the capture ends inside is a cut Cold Start:
    shown as far as it goes, with no PhyStart."""
    r = decode_link_control(_reset_then_train(n))
    assert (r.sequence, r.phystart_sample, r.bus_reset_sample) == ("cold", None, 50 * 500)


# The bring-up demos' link-control results and commands, frozen: sha256 of `_digest`.
_DEMO_DIGESTS = {
    (1, 200): "b043a8fe354dbbf39eaeda9df8fac5bef631ed85fd3f8e451ecf2cbcab77902f",
    (1, 3000): "c29f579123f4f452ce4d75649a7bf71622b99a6fdeddd464ee912ad5ed9b6012",
    (2, 200): "4027798ed95736e328990cb8e2bd3fe77021ec3b381a740ccfac48c3e9661c25",
    (2, 3000): "9f7db7cd01286ddde244eea3a95b58c822075aa277eed28ab6f16ce562e4481b",
    (3, 200): "f9b5718fe2f36aaf181b0e85b834a469994260d19db085943054a6041009f2ab",
    (3, 3000): "ee0e8a3b6a05f0ac6e944499d78cbb7d18ac9091c61a53a1e18d63cb007931e3",
}


def _digest(s):
    rows = []
    for r in s.link_controls:
        rows.append((r.sequence, r.phy_number, r.phy_name, r.bus_reset_sample,
                     r.phy_select_sample, r.phystart_sample, r.audio_start_sample,
                     r.safe_lock_columns, r.lc_on_data_line,
                     tuple((x["name"], x["start"], x["end"]) for x in r.sections),
                     tuple((t["param"], round(t["measured_us"], 3), t["ok"]) for t in r.timing)))
    rows.append(tuple((c["command"], int(c["start_sample"]), bool(c["crc_valid"]))
                      for c in s.commands))
    return hashlib.sha256(repr(rows).encode()).hexdigest()


@pytest.mark.parametrize("length", [200, 3000])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_bring_up_demos_decode_as_before(phy, length):
    """The Cold Start demos' bring-ups, timing rows and commands are unchanged."""
    from swi3s_studio.ingest import transitions
    cap = transitions.demo_capture(length, cold_start=True, phy=phy)
    s, _notes = ls.session(cap)
    assert _digest(s) == _DEMO_DIGESTS[(phy, length)]


@pytest.mark.parametrize("then", ["audio", "cold", "warm"])
@pytest.mark.parametrize("levels", ["10", "01"])
@pytest.mark.parametrize("phy", [2, 3])
def test_a_capture_opening_inside_a_held_stop(phy, levels, then):
    """A capture that opens inside a 5 ms stop held at 10 or 01 holds no start pulse at its
    start: what follows the stop is read as it is, a Cold or Warm Start as its first bring-up
    and audio mode as none."""
    cap, b, shift = ls.stop_then(phy, levels, 0.005, then)
    opened = ls.opening_inside(cap, shift - ls.us(cap, 2500))
    found = decode_link_controls(opened)
    assert [r.sequence for r in found] == (["none"] if then == "audio" else [then])
    if then != "audio":
        assert _later_rise(found[0]) == shift - (shift - ls.us(cap, 2500)) + _part_rise(b, then)


@pytest.mark.parametrize("kind", ["cold", "warm"])
@pytest.mark.parametrize("lead", ["start", "late"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_the_first_bring_up_alone_is_the_first_of_all(phy, lead, kind):
    """decode_link_control, which reads the first bring-up alone, gives the first of
    decode_link_controls' list, on captures with a later bring-up."""
    cap = ls.relinked(phy, kind, lead, 4000, 0.005)[0]
    fresh = ls.capture(cap.clock_edges, cap.data_edges, cap.initial_clock, cap.initial_data,
                       cap.sample_rate_hz)
    assert decode_link_control(cap) == decode_link_controls(fresh)[0]


@pytest.mark.parametrize("seed", range(12))
def test_a_walk_from_any_sample_reads_the_settled_edges_from_it(seed):
    """A walk of one line from any sample gives the glitch rule's settled edges of the whole
    line at or after it, and the settled level before it, wherever the sample falls in a
    lone edge, a glitch cluster, a ring or a run kept whole (8 MHz: a 4-sample gap and a
    40-sample span)."""
    edges = _seeded_edges(seed) + 100
    cap = ls.capture(edges, np.zeros(0, dtype=np.int64), False, False, 8_000_000)
    lines = lc._Lines(cap)
    assert (lines.gap, lines.span) == (4, 40)
    settled = lc._settled(edges, 4, 40)
    rng = np.random.default_rng(seed)
    for start in [0, int(edges[-1]) + 1, *rng.integers(0, int(edges[-1]), 40).tolist()]:
        before = bool(np.count_nonzero(settled < start) & 1)
        assert lc._Walk(lines, "clock", start).level() == before, start
        w = lc._Walk(lines, "clock", start)
        got = []
        while (x := w.get(len(got))) is not None:
            got.append(x)
        assert got == settled[settled >= start].tolist(), start
        assert w.level() == before, start


def _us_capture(edges_us, dp_high=False):
    """DP on the clock line at 1 GS/s, with edges at the given µs times; DN low throughout."""
    return ls.capture(np.asarray([round(x * 1000) for x in edges_us], dtype=np.int64),
                      np.zeros(0, dtype=np.int64), dp_high, False, 1_000_000_000)


def test_a_dp_high_whose_fall_settles_away_is_no_start_pulse():
    """DP high from 50 µs whose only fall is a glitch pair has no fall: no start pulse. The
    same high with one fall is a Cold Start's reset."""
    assert decode_link_control(_us_capture([50, 700, 700.2])).sequence == "none"
    assert decode_link_control(_us_capture([50, 700])).sequence == "cold"


@pytest.mark.parametrize("low_us,kind", [(47.9, "none"), (48.0, "none"), (48.1, "warm")])
def test_a_warm_start_needs_more_than_the_phystart_low_after_its_pulse(low_us, kind):
    """A 200 µs DP pulse whose low after it lasts at most PHYSTART_LOW_MIN_US is no Warm Start."""
    r = decode_link_control(_us_capture([50, 250, 250 + low_us, 400]))
    assert r.sequence == kind


@pytest.mark.parametrize("burst,kind", [([10, 10, 10], "cold"), ([10, 10, 2], "none"),
                                        ([10, 2, 10], "none")],
                         ids=["control", "short-high", "short-low"])
def test_a_burst_gap_under_man_tclock_is_audio_mode_not_a_cold_start(burst, kind):
    """After a Bus Reset and a 75 µs recovery low, a PHY-number burst whose high or low lasts
    under Man_tClock's minimum (5 µs) is audio mode: no Cold Start."""
    edges = [50, 650, 725]
    for gap in burst:
        edges.append(edges[-1] + gap)
    assert decode_link_control(_us_capture(edges)).sequence == kind


def test_a_bus_reset_followed_by_long_pulses_names_no_phy():
    """A Bus Reset whose fall is followed by edges 60 µs apart, each longer than a clock
    pulse, has no PHY-number burst: a Cold Start naming no PHY, its PhyStart the tenth edge
    after the fall (COLD_START_TRANSITIONS), where DP's low exceeds the PhyStart low."""
    r = decode_link_control(_us_capture([50, 650] + [650 + 60 * k for k in range(1, 12)]
                                        + [2000]))
    assert (r.sequence, r.phy_number, r.phystart_sample) == ("cold", None, 1_250_000)


_INSIDE_BURST = [1000, 1075] + [1075 + 10 * k for k in range(1, 10)]   # PhyStart at 1165 µs
_INSIDE_AUDIO = [1245 + 0.2 * k for k in range(200)]


@pytest.mark.parametrize("edges,kind", [
    (_INSIDE_BURST + _INSIDE_AUDIO, "cold"),
    (_INSIDE_BURST + [t + 100 for t in _INSIDE_AUDIO], "none"),
    (_INSIDE_BURST[:-2], "none")], ids=["control", "man-tphystart-180us", "cut-in-burst"])
def test_a_capture_opened_inside_a_reset_is_a_cold_start_only_with_its_whole_shape(edges, kind):
    """A capture opened with DP high is a Cold Start only when the recovery low, the burst,
    PhyStart and audio within Man_tPhyStart follow; otherwise it has no bring-up."""
    assert decode_link_control(_us_capture(edges, dp_high=True)).sequence == kind


_REJECTED = {"warm-short-low": [-3800, -3600, -3570, -3540],
             "cold-short-high": [-3800, -3200, -3125, -3115, -3105, -3103],
             "cold-short-low": [-3800, -3200, -3125, -3115, -3113, -3103]}


@pytest.mark.parametrize("candidate", sorted(_REJECTED))
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_rejected_later_start_pulse_hides_no_later_bring_up(phy, candidate):
    """A start pulse in the link-idle stretch before a Warm Start, anchored by that stretch,
    that reads as no start sequence (a Warm Start's low too short, a burst gap under
    Man_tClock): the bring-ups are those without it, the Warm Start after it included."""
    cap, _a, _b, shift = ls.relinked(phy, "warm", "late", 2000, 0.005)
    want = _key(decode_link_controls(cap))
    assert [k[0] for k in want] == ["none", "warm"]
    rise = shift + ls.us(cap, _REJECTED[candidate][0])
    extra = np.asarray([shift + ls.us(cap, x) for x in _REJECTED[candidate]], dtype=np.int64)
    got = ls.capture(np.sort(np.concatenate([cap.clock_edges.astype(np.int64), extra])),
                     cap.data_edges, cap.initial_clock, cap.initial_data, cap.sample_rate_hz)
    assert any(p.rise == rise and p.by_idle for p in lc._start_pulses(got))
    assert _key(decode_link_controls(got)) == want
