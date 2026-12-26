"""The transport reading of a port channel (store.transport, through AudioStore): gaps, the
average step and the measured rate, over generated streams (tests/audio_streams.py) whose
in-interval layouts include the core's reference slot grid. The oracle is the rule restated
over each stream's own schedule; a step within audio_streams.AMBIGUOUS of a time threshold
may read either way."""
from __future__ import annotations

import itertools
from fractions import Fraction

import numpy as np
import pytest
from audio_streams import (
    IN_ROW,
    MULTI_ROW,
    REFERENCE,
    SKIPS,
    Config,
    Damage,
    Stream,
    active_intervals,
    bound,
    columns_of,
    generate,
    layouts,
    packet_fed,
    random_fed,
    rows_for,
    transport_columns,
)

from swi3s_studio.store.audio_store import ASSUMED_RATE_HZ, AudioStore

CAPTURE_HZ = 48_000_000.0

_IN_ROW, _MULTI_ROW, _REFERENCE, _SKIPS = IN_ROW, MULTI_ROW, REFERENCE, SKIPS
LAYOUTS = layouts()
_rows_for = rows_for


def _cells():
    for (name, lay), skip in itertools.product(LAYOUTS.items(), _SKIPS):
        for rows in _rows_for(lay):
            if name.startswith("ref") and rows != 12:
                continue
            yield pytest.param(lay, rows, skip, id=f"{name}-rows{rows}-{skip}")


columns = transport_columns


def read(stream, flow=0, rates=None):
    st = AudioStore.from_audio_columns(columns(stream, flow), rates or {},
                                       capture_rate_hz=CAPTURE_HZ)
    return st, np.asarray(st.transport_gaps(0, 1, 0)), st.transport_step(0, 1, 0)


def _wrong_gaps(stream, found):
    found = set(found.tolist())
    must, may = set(stream.gaps.tolist()), set(stream.either.tolist())
    return sorted(must - found)[:5], sorted(found - must - may)[:5]


def _step_ok(stream, st, step, flow=False):
    from swi3s_studio.store.transport import read_transport
    r = read_transport(stream.positions, stream.transport_row, flow=flow)
    return abs(step - stream.true_step) / stream.true_step <= bound(stream, r)


@pytest.mark.parametrize("layout, rows, skip", list(_cells()))
def test_dropout_free_stream_has_no_gaps(layout, rows, skip):
    """No gap on any dropout-free stream, multi-row and reference layouts included, and its
    step within the bound of the schedule's: exact to the position quantum when it does not
    skip."""
    s = generate(Config(layout, rows=rows, skip=_SKIPS[skip], intervals=3000))
    st, gaps, step = read(s)
    assert gaps.size == 0
    assert _step_ok(s, st, step), (step, s.true_step)


_DROPS = (1, 2, 3, 4, 10, 100, 1000)


@pytest.mark.parametrize("skip", sorted(_SKIPS))
@pytest.mark.parametrize("layout", ["g1", "g4 clumped", "g4 over rows", "ref 1ch g4 16b ch0",
                                    "ref 2ch cg1 g2 ch1"])
def test_gaps_are_exactly_the_dropouts(layout, skip):
    """Whole intervals removed, of every length, are gaps exactly when the rule says so, and
    nothing else is; the step stays within the bound with the lost samples counted."""
    lay = LAYOUTS[layout]
    rows = 12 if layout.startswith("ref") or "rows" in layout else 4
    drops = [(300 + 400 * i, n) for i, n in enumerate(_DROPS)]
    s = generate(Config(lay, rows=rows, skip=_SKIPS[skip], intervals=8000), Damage(drop=drops))
    st, gaps, step = read(s)
    assert _wrong_gaps(s, gaps) == ([], [])
    assert _step_ok(s, st, step)


@pytest.mark.parametrize("units, lost", [(0.5, 0), (3, 0), (3, 1), (10, 5), (10, 40),
                                         (None, 0), (None, 40)])
@pytest.mark.parametrize("rows", [1, 4, 12])
def test_clock_stop_is_a_gap(units, lost, rows):
    """A clock stop adding S of time while the rows continue is a gap iff it adds more than 2U
    rows of time (S in units of U rows; None: half a second), whatever the intervals lost."""
    cfg = Config(_IN_ROW["g2 even"], rows=rows, intervals=3000)
    u_time = rows * cfg.P
    S = 0.5 * CAPTURE_HZ if units is None else units * u_time + (4 if units > 2 else -4)
    s = generate(cfg, Damage(stops=[(1500, S, lost)]))
    st, gaps, step = read(s)
    assert _wrong_gaps(s, gaps) == ([], [])
    assert (gaps.size == 1) == (units is None or units > 2 or lost * rows > 2 * rows)


@pytest.mark.parametrize("skip", sorted(_SKIPS))
@pytest.mark.parametrize("dropout", [0, 50])
def test_frozen_rows_dropout_is_a_gap(skip, dropout):
    """Rows that stop advancing for a stretch give no false gap inside it at any skip; a
    dropout inside the frozen stretch is found by the time rule. The step that ends the
    stretch is a gap by the rule: it adds the stretch's time to its interval."""
    cfg = Config(_IN_ROW["g2 even"], rows=4, skip=_SKIPS[skip], intervals=16_000)
    n = active_intervals(cfg.skip, cfg.intervals).size
    drop = [(3 * n // 8, dropout)] if dropout else []
    s = generate(cfg, Damage(frozen=[(n // 4, n // 2)], drop=drop))
    st, gaps, step = read(s)
    assert _wrong_gaps(s, gaps) == ([], [])
    assert gaps.size == (2 if dropout else 1)            # the dropout, then the stretch's end


@pytest.mark.parametrize("burst, idle", [(10, 10), (100, 1000), (1000, 2000), (50, 3)])
def test_idle_bursts_are_gaps(burst, idle):
    """A NORMAL port carrying bursts separated by idle intervals reads each idle stretch of
    more than 2U as a gap, and measures its rate over the bursts."""
    n = 40 * (burst + idle)
    drops = [(a, idle) for a in range(burst, n, burst + idle)]
    s = generate(Config(_IN_ROW["g1"], rows=1, intervals=n), Damage(drop=drops))
    st, gaps, step = read(s)
    assert _wrong_gaps(s, gaps) == ([], [])
    assert _step_ok(s, st, step)


@pytest.mark.parametrize("fs", [44_100, 24_000, 8_000])
@pytest.mark.parametrize("p, L", [(0.0, 0), (0.02, 5), (0.02, 10), (0.02, 20), (0.05, 40),
                                  (0.01, 400)])
def test_flow_dropouts_are_gaps_and_out_of_rate(fs, p, L):
    """A flow-controlled port fed per sample (fs over 48 kHz opportunities) reads a dropout of
    L transports as a gap iff its step exceeds 32 average steps: every dropout of 40 or more is
    a gap and none of 20 or fewer is (the stated limit), no gap is read where none was, and the
    rate is measured over the runs between the gaps, within the bound when every dropout is
    read."""
    rng = np.random.default_rng(fs + L)
    n = 20_000
    starts = np.flatnonzero(rng.random(n) < p / max(L, 1))
    drops = [(int(a), L) for a in starts if a + L < n]
    s = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(fs, 48_000), P=1000.0,
                        intervals=n), Damage(drop=drops), seed=fs)
    st, gaps, step = read(s, flow=1)
    assert gaps.tolist() == (s.gaps.tolist() if L >= 40 else [])
    assert st.rate(0, 1) == pytest.approx(CAPTURE_HZ / step)
    if L >= 40 or not drops:
        assert _step_ok(s, st, step, flow=True)


def _flow_rule(pos):
    """Rule 5 restated: the steps longer than 32 times the median, over the whole blocks of b
    samples from the first, of each block's average step."""
    n = len(pos)
    b = max(1, min(64, (n - 1) // 16))
    blocks = sorted(Fraction(int(pos[j + b]) - int(pos[j]), b) for j in range(0, n - b, b))
    if not blocks:
        return []
    m = len(blocks)
    step = blocks[m // 2] if m % 2 else (blocks[m // 2 - 1] + blocks[m // 2]) / 2
    return [i for i in range(n - 1) if step > 0 and int(pos[i + 1]) - int(pos[i]) > 32 * step]


def _replaced(stream, positions, transport_row):
    return Stream(**{**vars(stream), "positions": np.asarray(positions, dtype=np.int64),
                     "transport_row": np.asarray(transport_row, dtype=np.int64)})


def _flow_streams():
    g1 = Config(_IN_ROW["g1"], rows=1, intervals=3000)
    yield "steady", generate(g1)
    yield "loss of 30", generate(g1, Damage(drop=[(1500, 30)]))
    yield "loss of 32", generate(g1, Damage(drop=[(1500, 32)]))
    exact = generate(g1, Damage(drop=[(1500, 31)]))         # its step: exactly 32 average steps
    rows = exact.transport_row
    yield "loss of 31 without jitter", _replaced(exact, rows * int(g1.P), rows)
    past = rows * int(g1.P)
    past[int(np.argmax(np.diff(rows))) + 1:] += 1          # that step one capture sample longer
    yield "loss of 31, its step one sample past 32", _replaced(exact, past, rows)
    for units in (3, 30, 40, None):
        S = 0.5 * CAPTURE_HZ if units is None else units * g1.P
        yield f"clock stop of {units} rows", generate(g1, Damage(stops=[(1500, S, 0)]))
    yield "frozen rows", generate(g1, Damage(frozen=[(1000, 500)]))
    yield "loss in the first block", generate(g1, Damage(drop=[(10, 40)]))
    yield "loss in the last block", generate(g1, Damage(drop=[(2950, 40)]))
    for fs, ms in ((44_100, 10.0), (16_000, 1.0), (32_000, 4.0)):
        yield f"packets {fs} {ms}", packet_fed(fs, ms, loss=("middle", 40), seed=fs)
    for delivery in ("geometric 2", "uniform 7"):
        yield f"random {delivery}", random_fed(48_000, delivery, n=2000, losses=(40,), seed=1)
    for n in (2, 3, 17, 33, 34, 1025):
        cut = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(3, 4), intervals=2 * n),
                       Damage(drop=[(n // 2, 40)]))
        yield f"{n} samples", _replaced(cut, cut.positions[:n], cut.transport_row[:n])
    # 96 samples, so blocks of (n - 1) // 16 = 5, in packets of six 10 apart every 6000, five
    # packets lost: that step is a gap by the average of 6-sample blocks, not by the rule's.
    k = np.flatnonzero((np.arange(126) // 6 < 8) | (np.arange(126) // 6 >= 13))
    yield "96 samples in packets", _replaced(generate(g1), k // 6 * 6000 + k % 6 * 10, k // 6)


@pytest.mark.parametrize("name, stream", list(_flow_streams()), ids=lambda v: v
                         if isinstance(v, str) else "")
def test_a_flow_port_reads_a_gap_iff_a_step_exceeds_32_average_steps(name, stream):
    """On a flow-controlled port a step is a gap iff it exceeds 32 times the stream's average
    step, whatever stopped it, and each gap is a dropout: over steady, damaged, packet-fed,
    random-delivery and short streams, the gaps and the dropout count are the rule's. A loss of
    30 samples on a steady source is not read and one of 32 is; a step of exactly 32 average
    steps is not a gap and one a capture sample longer is; a 96-sample stream reads its average
    over blocks of 5."""
    from swi3s_studio.store.transport import read_transport
    want = _flow_rule(stream.positions)
    r = read_transport(stream.positions, stream.transport_row, flow=True)
    assert r.gaps.tolist() == want and r.dropouts == len(want)
    if name.startswith("loss of"):
        assert (r.gaps.size == 1) == name.endswith("32")


def test_a_flow_port_without_two_interval_starts_in_a_run_counts_runs_of_two_samples():
    """Rule 6 on a flow port whose rows never advance: a sample alone between two dropouts is
    no run, and samples that take no capture time give no run and no step."""
    from swi3s_studio.store.transport import read_transport
    p = np.arange(40, dtype=np.int64) * 6000
    p = np.concatenate((p, [p[-1] + 10**7], p[-1] + 2 * 10**7 + np.arange(40) * 6000))
    r = read_transport(p, np.zeros(p.size, dtype=np.int64), flow=True)
    assert r.gaps.tolist() == [39, 40] and r.runs == 2 and r.step() == 6000.0
    r = read_transport(np.full(40, 500, dtype=np.int64), np.zeros(40, dtype=np.int64), flow=True)
    assert (r.time, r.count, r.runs) == (0, 0, 0) and r.step() is None


def test_a_flow_port_whose_steps_take_no_time_has_no_gap():
    """A flow port whose average step is 0 (every sample at one capture position) has none."""
    from swi3s_studio.store.transport import read_transport
    pos = np.zeros(100, dtype=np.int64)
    pos[60:] = 10**6
    r = read_transport(pos, np.arange(100, dtype=np.int64), flow=True)
    assert r.gaps.size == 0 and r.dropouts == 0


def test_a_loss_after_every_eight_samples_reads_as_a_slower_source():
    """Eight samples, then five intervals lost, over and over: the transport is that of a
    source delivering eight samples every thirteen intervals, so it reads as that source, with
    no gap and 8/13 of the interval rate."""
    n = 9 * 20_000
    s = generate(Config(_IN_ROW["g1"], rows=1, intervals=n),
                 Damage(drop=[(a, 1 + 4) for a in range(8, n - 9, 13)]))
    st, gaps, _ = read(s, flow=1)
    assert gaps.size == 0
    assert st.rate(0, 1) == pytest.approx(48_000 * 8 / 13, rel=1e-3)


@pytest.mark.parametrize("case", ["one sample", "one interval", "rows never advance"])
def test_unmeasurable_rate_is_unknown(case):
    """With no run holding two interval starts the step is unmeasurable: the port's rate is
    unknown and plays at the assumed rate."""
    s = generate(Config(_IN_ROW["g4 clumped"], rows=4, intervals=1 if case != "rows never "
                        "advance" else 500),
                 Damage(frozen=[(0, 500)]) if case == "rows never advance" else None)
    if case == "one sample":
        s.positions, s.transport_row = s.positions[:1], s.transport_row[:1]
    st, gaps, step = read(s)
    assert gaps.size == 0 and step == 0.0
    assert not st.rate_known(0, 1) and st.output_rate(0, 1) == ASSUMED_RATE_HZ


def test_step_within_bound_of_verified():
    """A grouped stream's step agrees with its verified rate within the bound."""
    lay = LAYOUTS["ref 1ch g4 16b ch0"]
    s = generate(Config(lay, rows=12, skip=Fraction(147, 160), intervals=6000))
    st, gaps, step = read(s, rates={(0, 1): CAPTURE_HZ / s.true_step})
    assert _step_ok(s, st, step) and gaps.size == 0


def test_grouped_stream_is_irregular_and_respaces():
    s = generate(Config(_IN_ROW["g4 clumped"], rows=4, skip=Fraction(147, 160), intervals=3000))
    st, gaps, step = read(s)
    assert st.timing_is_irregular(0, 1)
    assert st.set_evenly_spaced(0, 1, True)
    moved = np.asarray(st.sample_positions(0, 1, 0)) != s.positions
    assert moved.sum() > s.positions.size // 2


def test_no_sample_drawn_inside_a_gap():
    """Evenly Spaced and a flow port's respacing keep each run inside its own span: no
    respaced sample lies inside a dropout."""
    for flow in (0, 1):
        s = generate(Config(_IN_ROW["g4 clumped"], rows=4, skip=Fraction(147, 160),
                            intervals=4000), Damage(drop=[(500, 30), (2000, 300)]))
        st, gaps, _ = read(s, flow)
        if not flow:
            st.set_evenly_spaced(0, 1, True)
        at = np.asarray(st.sample_positions(0, 1, 0))
        for gi in s.gaps:
            assert at[gi] <= s.positions[gi] and at[gi + 1] >= s.positions[gi + 1]


def test_port_rate_pools_channels():
    """A port with no verified rate measures over every channel, whatever their order."""
    a = generate(Config(_IN_ROW["g1"], rows=4, intervals=3000), seed=1)
    b = generate(Config(_IN_ROW["g1"], rows=4, intervals=1500), Damage(drop=[(700, 40)]),
                 seed=2)
    rates = []
    for order in ((a, b), (b, a)):
        cols = [columns(x, channel=ch) for ch, x in enumerate(order)]
        cat = {k: np.concatenate([c[k] for c in cols]) for k in cols[0]}
        rates.append(AudioStore.from_audio_columns(cat, {}, capture_rate_hz=CAPTURE_HZ)
                     .rate(0, 1))
    assert rates[0] == rates[1] > 0


_MEASURED = "device 0 DP1: the rate was measured from its transport"


def test_a_measured_rate_and_its_note():
    """A verified rate is kept, with no note; a measured one is the capture rate over the
    step, with no note when the non-gap advances take one value and exactly one note naming
    the stream when they take two."""
    one = generate(Config(_IN_ROW["g2 even"], rows=4, intervals=2000), Damage(drop=[(900, 40)]))
    two = generate(Config(_IN_ROW["g2 even"], rows=4, skip=Fraction(147, 160), intervals=2000))
    st, _, _ = read(one, rates={(0, 1): 47_000.0})
    assert st.rate(0, 1) == 47_000.0 and st.notes == []
    for s, notes in ((one, 0), (two, 1)):
        st, _, step = read(s)
        assert st.rate(0, 1) == pytest.approx(CAPTURE_HZ / step) and _step_ok(s, st, step)
        assert len(st.notes) == notes and all(n.startswith(_MEASURED) for n in st.notes)


def test_one_interval_drop_reads_as_skip_and_is_reported():
    """One interval dropped in every 100 of a stream that does not skip reads as a stream
    skipping 1 in 100: no gap, and the measured rate is reported as a guess."""
    dropped = generate(Config(_IN_ROW["g1"], rows=2, intervals=10_000),
                       Damage(drop=[(a, 1) for a in range(50, 9_900, 99)]))
    skipping = generate(Config(_IN_ROW["g1"], rows=2, skip=Fraction(99, 100), intervals=10_000))
    for s in (dropped, skipping):
        st, gaps, step = read(s)
        assert gaps.size == 0 and len(st.notes) == 1 and st.notes[0].startswith(_MEASURED)
        assert _step_ok(s, st, step)


@pytest.mark.parametrize("demo", ["phy1", "phy2", "flow"])
def test_measured_agrees_with_verified_on_demos(demo):
    """On each demo capture, every port with a verified rate measures, from the decoder's own
    transport rows, a rate within the bound of the verified one."""
    from swi3s_studio.session import Session
    from swi3s_studio.store.transport import read_transport
    kw = {"variant": "flow_control"} if demo == "flow" else {}
    s = Session.from_demo(200, phy=2 if demo == "flow" else int(demo[-1]), cold_start=True, **kw)
    cols, rates = s.audio_columns(), s.decoder.audio_sample_rates()
    checked = 0
    for (dev, dp), rate in rates.items():
        port = (cols["device"] == dev) & (cols["dp"] == dp)
        m = port & (cols["channel"] == (cols["channel"][port].min() if port.any() else 0))
        if rate <= 0 or m.sum() < 100:
            continue
        order = np.argsort(cols["start_sample"][m], kind="stable")
        at, tr = cols["start_sample"][m][order].astype(np.int64), cols["transport_row"][m][order]
        flow = bool(cols["flow_mode"][m].any())
        r = read_transport(at, tr, flow=flow)
        per = np.max(np.unique(tr, return_counts=True)[1])
        tol = (r.runs * per) / r.count + 2 * r.runs / r.time
        measured = s.sample_rate_hz * r.count / r.time
        if not flow:
            assert r.gaps.size == 0
            assert abs(measured - rate) / rate <= tol, (dev, dp, measured, rate)
        checked += 1
    assert checked


def test_the_flow_demo_reads_no_dropouts():
    """The flow-control demo's sources decline opportunities at random and lose nothing: no
    step reads as a dropout on any port, and no import note names dropouts."""
    from swi3s_studio import import_notes
    from swi3s_studio.session import Session
    s = Session.from_demo(2000, phy=2, cold_start=True, variant="flow_control")
    with import_notes.collect() as warned:
        st = s.audio_store()
    assert [n.message for n in warned] == st.notes
    flow = [k for k in st._transport if k in st._flow]
    assert {k[0] for k in flow} == {1, 2, 3}
    for key in flow:
        assert st._transport[key].dropouts == 0 and st.transport_gaps(*key).size == 0
    assert not any("dropout" in n for n in st.notes), st.notes


@pytest.mark.parametrize("scale", [2, 3, 10])
def test_scaling_the_capture_rate_scales_the_times(scale):
    """The same transport captured `scale` times faster: the same gaps, the step scaled by
    `scale`, and the same measured rate."""
    s = generate(Config(_IN_ROW["g4 clumped"], rows=4, skip=Fraction(147, 160), intervals=6000,
                        jitter=0), Damage(drop=[(900, 40), (3000, 2)]))
    st, gaps, step = read(s)
    fast = columns(s)
    fast["start_sample"] = fast["start_sample"] * scale
    st2 = AudioStore.from_audio_columns(fast, {}, capture_rate_hz=CAPTURE_HZ * scale)
    assert np.array_equal(st2.transport_gaps(0, 1, 0), gaps)
    assert st2.transport_step(0, 1, 0) == pytest.approx(step * scale, rel=1e-12)
    assert st2.rate(0, 1) == pytest.approx(st.rate(0, 1), rel=1e-12)


def test_every_flow_dropout_is_counted_in_the_note():
    """A flow port fed in 10 ms packets at 44.1 kHz pauses more than 32 of its average steps
    between them, and loses 40 samples from one packet: every pause and the loss read as
    dropouts, and the import note counts each one."""
    s = packet_fed(44_100, 10.0, loss=("middle", 40))
    st, gaps, _ = read(s, flow=1)
    assert gaps.size > 1 and set(s.gaps.tolist()) <= set(gaps.tolist())
    noted = [n for n in st.notes if "as dropouts" in n]
    assert len(noted) == 1 and noted[0].startswith(_MEASURED)
    assert ("steps of up to 32 times its average step were read as its schedule, and "
            f"{gaps.size} steps longer as dropouts") in noted[0]


def test_a_source_in_packets_reads_its_burst_rate():
    """An 8 kHz source delivered in 10 ms packets on a 96 kHz port: each pause between packets
    is a dropout, and the rate, measured over the packets, is the burst rate, about 96 kHz."""
    s = packet_fed(8_000, 10.0, P=500.0, intervals_per_ms=96)
    st, gaps, _ = read(s, flow=1)
    assert gaps.size == 400 // 10 - 1
    assert st.rate(0, 1) == pytest.approx(96_000, rel=1e-3)


def test_a_flow_ports_note_counts_its_dropouts_and_runs_once_for_all_its_channels():
    """The channels of a flow port share its transport: a two-channel port with one loss says
    1 step was read as a dropout, over the 2 runs either channel reads."""
    s = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(1, 6), intervals=12_000),
                 Damage(drop=[(1000, 100)]))
    one = [columns(s, 1, channel=c) for c in (0, 1)]
    both = {k: np.concatenate([c[k] for c in one]) for k in one[0]}
    st = AudioStore.from_audio_columns(both, {}, capture_rate_hz=CAPTURE_HZ)
    assert [len(st.transport_gaps(0, 1, c)) for c in (0, 1)] == [1, 1]
    assert st.notes == [f"{_MEASURED} over 2 runs; steps of up to 32 times its average step "
                        "were read as its schedule, and 1 step longer as a dropout"]


@pytest.mark.parametrize("packets, capture_hz, said", [
    (16, CAPTURE_HZ, "16 steps longer than 32 times its average step were read as dropouts"),
    (2, 0.0, "1 step longer than 32 times its average step was read as a dropout")])
def test_a_flow_port_with_dropouts_and_no_measurable_step_says_both(packets, capture_hz, said):
    """A flow port that reads dropouts and measures no rate says both in its note: packets of
    40 samples, each at one capture position (no time inside a run), and a port on a capture of
    unknown rate."""
    row = np.repeat(np.arange(packets, dtype=np.int64), 40 if packets > 2 else 3)
    pos = row * 10**6 + (0 if packets > 2 else np.tile([0, 10, 20], packets))
    if packets > 2:                                    # the last packet's step
        pos, row = np.append(pos, pos[-1] + 10**6), np.append(row, row[-1] + 1)
    s = _replaced(generate(Config(_IN_ROW["g1"], rows=1, intervals=10)), pos, row)
    st = AudioStore.from_audio_columns(columns(s, 1), {}, capture_rate_hz=capture_hz)
    assert len(st.transport_gaps(0, 1, 0)) == int(said.split()[0]) and not st.rate_known(0, 1)
    assert st.notes == [f"device 0 DP1: {said}, and its rate could not be measured from its "
                        "transport"]


def _flow_span_rate(pos):
    """The sample-span rate of a flow port: its samples less the gaps' over its time less the
    gaps' steps, times the capture rate; 0 when either is 0 or less."""
    g = np.asarray(_flow_rule(pos), dtype=np.int64)
    time = int(pos[-1]) - int(pos[0]) - int((pos[g + 1] - pos[g]).sum()) if len(pos) > 1 else 0
    steps = len(pos) - 1 - g.size
    return steps / time * CAPTURE_HZ if time > 0 and steps > 0 else 0.0


def _unstarted():
    for fs, n in itertools.product((8_000, 44_100), (600, 2_000, 6_000)):
        s = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(fs, 48_000), intervals=n),
                     Damage(frozen=[(0, n)]))
        yield f"frozen throughout {fs} {n}", s.positions, s.transport_row
    for fs, ms in itertools.product((8_000, 44_100), (1.0, 2.0, 5.0)):
        s = packet_fed(fs, ms, ms=60.0, seed=fs)
        yield f"frozen throughout {fs} {ms} ms", s.positions, np.zeros_like(s.transport_row)
    for fs, at in itertools.product((8_000, 16_000, 32_000, 44_100, 48_000), (0, 10, 100)):
        s = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(fs, 48_000), intervals=2_000))
        yield f"2 samples {fs} at {at}", s.positions[at:at + 2], s.transport_row[at:at + 2]
    for fs in (8_000, 16_000, 44_100, 48_000):
        s = generate(Config(_IN_ROW["g1"], rows=1, skip=Fraction(fs, 48_000), intervals=40))
        pos = s.positions[:4].copy()
        pos[2:] += 10**7
        yield f"4 samples, a gap in the middle {fs}", pos, s.transport_row[:4]


@pytest.mark.parametrize("name, pos, row", list(_unstarted()), ids=lambda v: v
                         if isinstance(v, str) else "")
def test_a_flow_port_with_no_two_interval_starts_in_a_run_measures_its_sample_span(name, pos,
                                                                                   row):
    """A flow port where no run holds two interval starts (rows frozen throughout, two
    samples, four samples with a gap) measures its rate over its samples' spans: the samples
    less the gaps over the time less the gaps' steps."""
    s = _replaced(generate(Config(_IN_ROW["g1"], rows=1, intervals=10)), pos, row)
    st, gaps, _ = read(s, flow=1)
    assert gaps.tolist() == _flow_rule(s.positions)
    want = _flow_span_rate(s.positions)
    assert want > 0 and st.rate(0, 1) == pytest.approx(want, rel=1e-12)


@pytest.mark.parametrize("pos", [[5_000], [5_000, 5_000]], ids=["one sample", "no time"])
def test_a_flow_port_with_no_sample_span_has_no_rate(pos):
    """A flow port of one sample, or of samples that take no time, measures no rate."""
    s = _replaced(generate(Config(_IN_ROW["g1"], rows=1, intervals=10)), pos, [0] * len(pos))
    st, _, step = read(s, flow=1)
    assert step == 0.0 and not st.rate_known(0, 1)


def _rule_read(pos, row):
    from swi3s_studio.store.transport import read_transport
    return read_transport(np.asarray(pos, dtype=np.int64), np.asarray(row, dtype=np.int64),
                          flow=False).gaps.tolist()


@pytest.mark.parametrize("before, after", [(10, 1), (10, 2), (4, 1), (12, 1)])
def test_a_unit_that_falls_reads_no_gap(before, after):
    """An interval that shortens from `before` rows to `after` mid-channel, with no dropout,
    reads no gap: a step reads the largest unit of its run and the runs beside it."""
    row = np.concatenate((before * np.arange(2500), before * 2500 + after * np.arange(5000)))
    assert _rule_read(row * 1000, row) == []


@pytest.mark.parametrize("second", [1, 2])
def test_clock_stops_close_together_are_each_a_gap(second):
    """A clock stop of 50 intervals and one of 5 intervals `second` steps later are two gaps:
    the row period is a median, so one stop moves it for neither."""
    pos = np.arange(6000, dtype=np.int64) * 1000
    pos[3000:] += 50_000
    pos[2999 + second + 1:] += 5_000
    assert _rule_read(pos, np.arange(6000)) == [2999, 2999 + second]


@pytest.mark.parametrize("group, at", [(1, 0), (4, 0), (4, 1), (4, 2)])
def test_a_clock_stop_in_the_first_interval_is_a_gap(group, at):
    """A clock stop at a step of the channel's first interval is a gap: the first interval's
    row period is taken from the intervals that follow it. With four samples an interval, the
    interval's start step that follows reads the stop as well."""
    row = np.repeat(np.arange(0, group * 2000, group), group)
    pos = (row + np.tile(np.arange(group), 2000)) * 1000
    pos[at + 1:] += 50_000
    assert _rule_read(pos, row) == ([at] if group == 1 else sorted({at, group - 1}))


@pytest.mark.parametrize("at", [4000, 4001, 4002])
@pytest.mark.parametrize("extra", [0, 1])
def test_an_advance_0_step_is_a_gap_past_3_units(at, extra):
    """Four samples an interval, a row apart: a step inside an interval is a gap iff its time
    exceeds 3U rows by more than the ends' jitter. A stop of more than 2U rows of time is a gap
    at the interval's next start either way."""
    row = np.repeat(np.arange(0, 4 * 2000, 4), 4)
    pos = (row + np.tile(np.arange(4), 2000)) * 1000
    pos[at + 1:] += 3 * 4 * 1000 + 2 + extra - 1000         # the step's time: 3U rows + 2 + extra
    assert _rule_read(pos, row) == ([at, 4003] if extra else [4003])


def _period_change(p0, p1, group, rows=4, n=4000, at=2000):
    """`group` samples an interval of `rows` rows whose row period, in capture samples, goes
    from p0 to p1 at interval `at` (a column-count change), with no dropout."""
    period = np.where(np.arange(n) < at, p0, p1)
    start = np.concatenate(([0], np.cumsum(period[:-1] * rows)))
    frac = np.array([0.3]) if group == 1 else 0.05 + 0.01 * np.arange(group)
    pos = (start[:, None] + period[:, None] * frac[None, :]).astype(np.int64).ravel()
    return pos, np.repeat(np.arange(n) * rows, group)


@pytest.mark.parametrize("p1", [3000, 4000, 8000, 250, 125])
@pytest.mark.parametrize("group", [1, 4])
def test_a_row_period_change_reads_no_gap(group, p1):
    """A row period that grows or shrinks mid-channel (1000 to p1 capture samples a row) reads
    no gap: R reads the new period from its first interval."""
    assert _rule_read(*_period_change(1000, p1, group)) == []


@pytest.mark.parametrize("offsets", [(0, 1, 2), (0, 1, 3), (0, 2, 4), (0, 3, 5)])
@pytest.mark.parametrize("units", [5, 50])
@pytest.mark.parametrize("group", [1, 2])
def test_three_clock_stops_close_together_are_each_a_gap(group, units, offsets):
    """Three clock stops of `units` intervals at interval starts `offsets` apart are three
    gaps: no two others of a stop's six nearest start ratios move its R."""
    row = np.repeat(np.arange(0, 3000), group)
    pos = (row * 1000 + np.tile(np.arange(group) * 300, 3000)).astype(np.int64)
    want = []
    for k in offsets:
        step = (1500 + k) * group - 1                 # the step into interval 1500 + k
        pos[step + 1:] += units * 1000
        want.append(step)
    assert _rule_read(pos, row) == want


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
@pytest.mark.parametrize("units", [5, 50])
@pytest.mark.parametrize("group", [1, 2])
@pytest.mark.parametrize("stops", [4, 5, 8, 16])
def test_clock_stops_in_consecutive_intervals_are_each_a_gap(stops, group, units, block):
    """`stops` clock stops of `units` intervals in consecutive intervals, up to sixteen, are
    each a gap at any block size, and the measured step is the schedule's exactly."""
    from swi3s_studio.store.transport import read_transport
    row = np.repeat(np.arange(0, 3000), group)
    pos = (row * 1000 + np.tile(np.arange(group) * 300, 3000)).astype(np.int64)
    want = []
    for k in range(stops):
        step = (1500 + k) * group - 1                 # the step into interval 1500 + k
        pos[step + 1:] += units * 1000
        want.append(step)
    got = read_transport(pos, row.astype(np.int64), flow=False, block=block)
    assert got.gaps.tolist() == want
    assert got.step() == 1000 / group


def test_a_longer_stretch_at_a_longer_row_period_is_a_change_of_period():
    """Seventeen consecutive intervals at four times the row period read as a change of the
    row period and back, not as clock stops: no gap."""
    row = np.arange(0, 3000)
    step = np.full(2999, 1000, dtype=np.int64)
    step[1500:1517] = 4000
    assert _rule_read(np.concatenate(([0], np.cumsum(step))), row) == []


def _stopped(stops, group=1, units=5):
    """3000 intervals of `group` samples, 1000 capture samples per row, with clock stops of
    `units` intervals in the `stops` consecutive intervals from interval 1499."""
    row = np.repeat(np.arange(0, 3000), group)
    pos = (row * 1000 + np.tile(np.arange(group) * 300, 3000)).astype(np.int64)
    for k in range(stops):
        pos[(1500 + k) * group:] += units * 1000
    return pos, row.astype(np.int64)


def _longer_note(first, end, new, old):
    return (f"device 0 DP1: capture samples {first} to {end} were read at a row period of {new} "
            f"capture samples instead of {old}; this may be a run of clock stops read as a "
            "change of period, so its gaps and measured rate there may be wrong")


def _noted(pos, row, flow):
    st = AudioStore.from_audio_columns(columns_of([
        {"dp": 1, "device": 0, "start_sample": int(p), "transport_row": int(r), "flow_mode": flow}
        for p, r in zip(pos, row)]), {}, capture_rate_hz=CAPTURE_HZ)
    return st, [n for n in st.notes if "clock stops" in n]


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
@pytest.mark.parametrize("group", [1, 2])
@pytest.mark.parametrize("stops", [17, 20, 40])
def test_a_stretch_read_at_a_longer_period_and_back_is_noted_once(stops, group, block):
    """More than sixteen consecutive clock stops on a port that is not flow-controlled read as a
    change of period and back: the reading names the stretch and its two periods once, and its
    gaps, spans and step stay the change of period's (no gap, every interval start counted)."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _stopped(stops, group)
    got = read_transport(pos, row, flow=False, block=block)
    end = 1000 * (1499 + stops) + 5000 * stops
    assert got.returns == ((1499000, end, 1000.0, 6000.0),)
    assert got.gaps.tolist() == []
    assert (got.time, got.count, got.runs) == (int(pos[-group] - pos[group]), 2998 * group, 1)
    if group == 1 and block == 1 << 20:
        st, noted = _noted(pos, row, 0)
        assert noted == [_longer_note(1499000, end, 6000, 1000)]
        assert st.rate(0, 1) == pytest.approx(CAPTURE_HZ * got.count / got.time, rel=1e-12)


@pytest.mark.parametrize("stops", [0, 4, 5, 8, 16])
def test_clock_stops_read_as_stops_are_not_noted(stops):
    """Up to sixteen consecutive clock stops read as stops (each a gap): no stretch, no note."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _stopped(stops)
    got = read_transport(pos, row, flow=False)
    assert got.returns == () and got.gaps.tolist() == list(range(1499, 1499 + stops))
    assert got.step() == 1000
    assert _noted(pos, row, 0)[1] == []


@pytest.mark.parametrize("factor", [4, 1 / 4])
def test_a_lasting_change_of_period_is_not_noted(factor):
    """A change of the row period, four times longer or a quarter, that the capture never
    leaves: no stretch, no note, and no gap."""
    from swi3s_studio.store.transport import read_transport
    row = np.arange(3000)
    pos = np.concatenate(([0], np.cumsum(np.where(np.arange(2999) < 1500, 1000, 1000 * factor))))
    pos = pos.astype(np.int64)
    got = read_transport(pos, row, flow=False)
    assert got.returns == () and got.gaps.tolist() == []
    assert (got.time, got.count) == (int(pos[-1] - pos[1]), 2998)
    assert _noted(pos, row, 0)[1] == []


def _patterned(units):
    """3000 intervals, 1000 capture samples per row, interval 1500 + k stopped for units[k]
    intervals."""
    row = np.arange(3000, dtype=np.int64)
    pos = row * 1000
    for k, u in enumerate(units):
        pos[1500 + k:] += u * 1000
    return pos, row


def _crowded_note(first, end, old, new):
    return (f"device 0 DP1: capture samples {first} to {end} hold clock stops in more than half "
            f"of the intervals around each, at a row period of {old} capture samples and {new} "
            "on average; such stops read as schedule, so its gaps and measured rate there may "
            "be wrong")


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
@pytest.mark.parametrize("units, want", [
    ([5, 5, 0] * 40, (1537000, 1980000, 1000.0, 443000 / 103)),
    ([5, 5, 5, 0] * 30, (1524000, 2043000, 1000.0, 519000 / 109))])
def test_clock_stops_in_more_than_half_of_rule_4s_window_are_noted(units, want, block):
    """Clock stops in two of every three, or three of every four, consecutive intervals: more
    than half of each start's 32 nearest ratios are stops, so they read as schedule; the
    reading names the stretch once, from its first such start to the start after its last,
    with the least period and its average, and its gaps and spans stay as read."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _patterned(units)
    got = read_transport(pos, row, flow=False, block=block)
    assert got.crowded == (want[:3] + (pytest.approx(want[3]),),) and got.returns == ()
    whole = read_transport(pos, row, flow=False)
    assert vars(got) | {"gaps": None} == vars(whole) | {"gaps": None}
    assert np.array_equal(got.gaps, whole.gaps)
    if block == 1 << 20:
        st, noted = _noted(pos, row, 0)
        assert noted == [_crowded_note(want[0], want[1], 1000, f"{want[3]:.4g}")]
        assert st.rate(0, 1) == pytest.approx(CAPTURE_HZ * got.count / got.time, rel=1e-12)


@pytest.mark.parametrize("units", [
    [5, 0] * 40,
    [5 if (k + 1) * 15 // 32 > k * 15 // 32 else 0 for k in range(96)]])
def test_clock_stops_in_at_most_half_of_rule_4s_window_are_not_noted(units):
    """Clock stops in one of every two, or fifteen of every 32, consecutive intervals read as
    stops (each a gap): no stretch, no note."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _patterned(units)
    got = read_transport(pos, row, flow=False)
    assert got.crowded == () and got.returns == ()
    assert got.gaps.tolist() == [1499 + k for k, u in enumerate(units) if u]
    assert got.step() == 1000
    assert _noted(pos, row, 0)[1] == []


def _misread_outside(units, got, pos):
    """The clock stops of `units` (as `_patterned` lays them) that `got` reads as schedule and
    no stretch of its `crowded` or `returns` holds."""
    g = set(got.gaps.tolist())
    named = got.crowded + got.returns
    return [i for i in (1499 + k for k, u in enumerate(units) if u)
            if i not in g and not any(f <= pos[i] < e for f, e, _o, _n in named)]


@pytest.mark.parametrize("units", [
    [5 if (k + 1) * 17 // 32 > k * 17 // 32 else 0 for k in range(128)],
    list((np.random.default_rng(1).random(200) < 0.55) * 5),
    list((np.random.default_rng(2).random(200) < 0.55) * 5)])
@pytest.mark.parametrize("block", [1, 7, 1 << 20])
def test_every_crowded_stop_read_as_schedule_lies_in_a_named_stretch(units, block):
    """Clock stops in seventeen of every 32 intervals, or at random in 55 % of 200: each stop
    that reads as schedule lies in a stretch of `crowded`, each stretch holds stops, and the
    capture has at most two notes, at any block size."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _patterned(units)
    got = read_transport(pos, row, flow=False, block=block)
    assert got.crowded == read_transport(pos, row, flow=False).crowded
    assert _misread_outside(units, got, pos) == []
    stops = [int(pos[1499 + k]) for k, u in enumerate(units) if u]
    assert all(any(f <= p < e for p in stops) for f, e, _o, _n in got.crowded)
    assert 1 <= len(got.crowded) <= 2 and got.returns == ()
    assert len(_noted(pos, row, 0)[1]) <= 2


@pytest.mark.parametrize("block", [7, 1 << 20])
@pytest.mark.parametrize("units", [
    [5] * 20 + [5, 5, 0] * 20,
    [5] * 20 + [5, 5, 0] * 100,
    [5] * 17 + [5, 5, 0] * 100,
    [5] * 40 + [5, 5, 5, 0] * 100])
def test_a_stretch_read_at_a_longer_period_then_crowded_stops_names_every_misread_stop(units,
                                                                                     block):
    """17, 20 or 40 consecutive clock stops, then stops in two of every three or three of every
    four intervals: every stop read as schedule lies in a stretch of `returns` or `crowded`, no
    stretch of `crowded` overlaps one of `returns`, the reading is that of the whole capture,
    and the capture has one stretch of each and two notes."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _patterned(units)
    got = read_transport(pos, row, flow=False, block=block)
    whole = read_transport(pos, row, flow=False)
    assert (got.crowded, got.returns) == (whole.crowded, whole.returns)
    assert np.array_equal(got.gaps, whole.gaps)
    assert _misread_outside(units, got, pos) == []
    assert not any(c[0] < e and f < c[1] for c in got.crowded for f, e, _o, _n in got.returns)
    assert len(got.returns) == 1 and len(got.crowded) == 1
    assert len(_noted(pos, row, 0)[1]) == 2


def test_a_lasting_change_to_twice_the_period_with_jitter_is_not_noted():
    """Intervals of 32 rows at 162.75 capture samples per row, then at twice that with one
    capture sample of jitter (two ratios in three just above twice the old one): no stretch, no
    note."""
    from swi3s_studio.store.transport import read_transport
    step = np.where(np.arange(2999) < 1500, 5208, 10416 + (np.arange(2999) % 3 > 0))
    pos = np.concatenate(([0], np.cumsum(step))).astype(np.int64)
    row = np.arange(3000, dtype=np.int64) * 32
    got = read_transport(pos, row, flow=False)
    assert got.crowded == () and got.returns == ()
    assert _noted(pos, row, 0)[1] == []


def _periods_at(ratios, rows):
    """Interval starts `rows` rows apart, interval i taking ratios[i] · 1000 capture samples per
    row."""
    pos = np.concatenate(([0], np.cumsum(np.asarray(ratios) * 1000 * rows))).astype(np.int64)
    return pos, np.arange(pos.size, dtype=np.int64) * rows


@pytest.mark.parametrize("rows", [1, 64])
@pytest.mark.parametrize("then", [2, 1.5, 0.6])
def test_a_change_of_period_that_never_returns_to_the_old_one_is_not_noted(then, rows):
    """Four times the row period, then a lasting second change to a period that is not the old
    one (twice, one and a half times or 0.6 times it): no stretch, no note."""
    from swi3s_studio.store.transport import read_transport
    r = np.ones(3000)
    r[1000:], r[2000:] = 4, then
    pos, row = _periods_at(r, rows)
    got = read_transport(pos, row, flow=False)
    assert got.returns == () and got.crowded == ()
    if rows == 1:
        assert _noted(pos, row, 0)[1] == []


@pytest.mark.parametrize("rows", [1, 64])
@pytest.mark.parametrize("length", [17, 40, 1000])
@pytest.mark.parametrize("factor", [2.01, 2.5, 3, 4])
def test_a_change_of_period_that_returns_to_the_old_one_is_noted(factor, length, rows):
    """A change of the row period to more than twice it, for more than sixteen intervals, and
    back to the old period: one stretch, from its first interval start to the first back."""
    from swi3s_studio.store.transport import read_transport
    r = np.ones(3000)
    r[1500:1500 + length] = factor
    pos, row = _periods_at(r, rows)
    first = 1500 * 1000 * rows
    end = first + round(length * factor * 1000 * rows)
    got = read_transport(pos, row, flow=False)
    assert got.returns == ((first, end, 1000.0, pytest.approx(factor * 1000)),)
    assert got.crowded == ()


def test_a_flow_port_with_a_long_stretch_of_stops_is_not_noted():
    """A flow-controlled port with forty consecutive clock stops has no stretch and no note,
    and reads rule 5's gaps (none: each stop is within the tolerance)."""
    from swi3s_studio.store.transport import read_transport
    pos, row = _stopped(40)
    got = read_transport(pos, row, flow=True)
    assert got.returns == () and got.gaps.tolist() == [] and got.dropouts == 0
    assert (got.time, got.count) == (int(pos[-1] - pos[1]), 2998)
    assert _noted(pos, row, 1)[1] == []


@pytest.mark.parametrize("block", [1, 2, 3, 7, 64, 1023])
def test_the_reading_does_not_depend_on_the_block(block):
    """read_transport reads the same gaps, spans and flags at any block size, over skipping,
    dropouts, frozen rows, clock stops and a row-period change."""
    from swi3s_studio.store.transport import read_transport
    cfg = Config(_IN_ROW["g2 even"], rows=4, skip=Fraction(147, 160), intervals=3000)
    s = generate(cfg, Damage(drop=[(300, 1), (700, 5), (1200, 40)], frozen=[(1500, 100)],
                             stops=[(2000, 10 * 4 * cfg.P, 0), (2001, 3 * 4 * cfg.P, 0)]))
    pos, row = s.positions.astype(np.int64), s.transport_row.astype(np.int64)
    at = pos.size * 4 // 5
    pos[at:] = pos[at] + (pos[at:] - pos[at]) * 5          # the row period x5
    for flow in (False, True):
        whole = read_transport(pos, row, flow=flow)
        # NORMAL: the drops of 5 and 40, the stretch, the stops; flow: the first stop.
        assert whole.gaps.size == (1 if flow else 5)
        part = read_transport(pos, row, flow=flow, block=block)
        assert np.array_equal(part.gaps, whole.gaps)
        assert vars(part) | {"gaps": None} == vars(whole) | {"gaps": None}
