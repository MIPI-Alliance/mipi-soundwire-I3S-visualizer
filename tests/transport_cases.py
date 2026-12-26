"""The transport family as named cases, and the oracle's verdict on a store's reading of each:
the generated families of test_audio_transport.py (dropout-free cells, interval dropouts,
clock stops, idle bursts, per-sample flow dropouts, a loss after every eight samples), the
packet-fed and random-delivery flow sources, the flow-control demo's flow ports, and the wider
flow-controlled field of tests/flow_schedules.py. Imports numpy, tests/audio_streams.py and
tests/flow_schedules.py only, so that any build of the store can be read over the same cases;
a demo case decodes the demo when it is made.
"""
from __future__ import annotations

import functools
import itertools
from fractions import Fraction
from types import SimpleNamespace

import flow_schedules
import numpy as np
from audio_streams import (
    IN_ROW,
    SKIPS,
    Config,
    Damage,
    Stream,
    bound,
    generate,
    layouts,
    lower_quartile,
    packet_fed,
    random_fed,
    rows_for,
    transport_columns,
)

CAPTURE_HZ = 48_000_000.0


def cases():
    """(id, stream, flow) for every case, in a fixed order."""
    lays = layouts()
    for (name, lay), skip in itertools.product(lays.items(), SKIPS):
        for rows in rows_for(lay):
            if not name.startswith("ref") or rows == 12:
                yield (f"free {name} rows{rows} {skip}",
                       lambda lay=lay, rows=rows, skip=skip: generate(
                           Config(lay, rows=rows, skip=SKIPS[skip], intervals=3000)), 0)
    drops = [(300 + 400 * i, n) for i, n in enumerate((1, 2, 3, 4, 10, 100, 1000))]
    for name in ("g1", "g4 clumped", "g4 over rows", "ref 1ch g4 16b ch0", "ref 2ch cg1 g2 ch1"):
        rows = 12 if name.startswith("ref") or "rows" in name else 4
        for skip in sorted(SKIPS):
            yield (f"drops {name} {skip}",
                   lambda lay=lays[name], rows=rows, skip=skip: generate(
                       Config(lay, rows=rows, skip=SKIPS[skip], intervals=8000),
                       Damage(drop=drops)), 0)
    for units, lost in ((0.5, 0), (3, 0), (3, 1), (10, 5), (10, 40), (None, 0), (None, 40)):
        for flow, rows in itertools.product((0, 1), (1, 4, 12)):
            yield f"stop {units} {lost} flow{flow} rows{rows}", _stop(units, lost, rows), flow
    for burst, idle in ((10, 10), (100, 1000), (1000, 2000), (50, 3)):
        n = 40 * (burst + idle)
        yield (f"idle {burst} {idle}",
               lambda n=n, burst=burst, idle=idle: generate(
                   Config(IN_ROW["g1"], rows=1, intervals=n),
                   Damage(drop=[(a, idle) for a in range(burst, n, burst + idle)])), 0)
    for fs, (p, L) in itertools.product((44_100, 24_000, 8_000), (
            (0.0, 0), (0.02, 5), (0.02, 10), (0.02, 20), (0.05, 40), (0.01, 400))):
        yield f"flow drops {fs} {p} {L}", _flow_drops(fs, p, L), 1
    yield ("every eight", lambda: generate(
        Config(IN_ROW["g1"], rows=1, intervals=9 * 20_000),
        Damage(drop=[(a, 5) for a in range(8, 9 * 20_000 - 9, 13)])), 1)
    for fs, ms in itertools.product((44_100, 32_000, 16_000, 8_000), (1.0, 2.0, 4.0, 10.0)):
        for loss in [None] + [(w, n) for n in (40, 400) for w in ("start", "middle", "end")]:
            yield (f"packets {fs} {ms} {loss}",
                   lambda fs=fs, ms=ms, loss=loss: packet_fed(
                       fs, ms, ms=max(400.0, 40 * ms), loss=loss, seed=fs + int(ms)), 1)
    for fs, delivery, losses, n in itertools.product(
            (48_000, 44_100), ("geometric 2", "geometric 4", "uniform 3", "uniform 7"),
            ((), (5,), (10,), (40,), (40, 40, 40), (400,)), (2000, 20_000)):
        yield (f"random {fs} {delivery} {losses} {n}",
               lambda fs=fs, delivery=delivery, losses=losses, n=n: random_fed(
                   fs, delivery, n=n, losses=losses, seed=fs + n + sum(losses)), 1)
    for device in (1, 2, 3):
        yield f"flow demo device {device}", lambda device=device: demo_stream(device), 1
    for cid, make in _wide():
        yield f"wide {cid}", make, 1


def _wide():
    """The flow-controlled cases of tests/flow_schedules.py: packet-fed sources over rates,
    packet lengths and port rates with losses at the middle, start and end; with clock stops,
    changes of the row period and 4-row intervals; per-sample sources; random delivery; long
    packets on fast ports; and packet-fed sources whose port now and then declines."""
    fifo, rand = flow_schedules.fifo_fed, flow_schedules.random_delivery
    for fs, ms, port, loss in itertools.product(
            (44100, 32000, 16000, 8000, 22050, 12000), (0.125, 1, 2, 5), (48000, 96000),
            (None, (0.5, 3), (0.5, 10), (0.5, 40), (0.5, 400), ("start", 40), ("end", 40),
             "multi")):
        losses = () if loss is None else ([(0.25, 20), (0.5, 40), (0.75, 120)]
                                          if loss == "multi" else [loss])
        yield (f"packet {fs} {ms} {port} {loss}",
               lambda fs=fs, ms=ms, port=port, losses=losses: fifo(
                   fs, packet_ms=ms, port_hz=port, n=8000 if fs > 16000 else 4000,
                   losses=losses, seed=fs + port))
    for fs, ms, x in itertools.product((44100, 16000, 8000), (1, 2, 5), (
            "stop big", "stop small", "stop big+loss", "P 48->96", "P 96->48k",
            "P 48->64 +loss", "rpi4", "rpi4 loss")):
        kw = dict(port_hz=48000, n=6000)
        if x.startswith("stop"):
            kw["stops"] = [(0.5, 40 if "big" in x else 0.3)]
        if "loss" in x:
            kw["losses"] = [(0.3, 40)]
        kw.update({"P 48->96": dict(p1_hz=96000), "P 96->48k": dict(port_hz=96000, p1_hz=48000),
                   "P 48->64 +loss": dict(p1_hz=64000)}.get(x, {}))
        if x.startswith("rpi4"):
            kw["rpi"] = 4
        yield f"packetx {fs} {ms} {x}", lambda fs=fs, ms=ms, kw=kw: fifo(
            fs, packet_ms=ms, seed=fs, **kw)
    for fs, port, loss in itertools.product((44100, 32000, 16000, 8000, 22050, 12000),
                                            (48000, 96000),
                                            (None, (0.5, 3), (0.5, 10), (0.5, 40), (0.5, 400))):
        yield f"steady {fs} {port} {loss}", lambda fs=fs, port=port, loss=loss: fifo(
            fs, port_hz=port, n=8000, losses=[loss] if loss else [], seed=fs)
    deliveries = [("geom", 1.5), ("geom", 2), ("geom", 4), ("geom", 6), ("unif", 3),
                  ("unif", 7), ("unif", 12), ("bursty", 0.1, 14), ("two", 1, 6, 0.2)]
    loss_sets = [(), ((0.5, 5),), ((0.5, 40),), ((0.5, 400),),
                 ((0.3, 40), (0.6, 40), (0.9, 40)), (("start", 40),), (("end", 40),),
                 (("start", 400),), ((0.5, 100),)]
    for d, fs, n, losses in itertools.product(deliveries, (48000, 44100, 32000),
                                              (500, 2000, 20000, 50000), loss_sets):
        if (n == 500 and any(L >= 100 for _, L in losses)) or (n == 50000 and fs != 44100):
            continue
        yield (f"random {d} {fs} {n} {losses}",
               lambda d=d, fs=fs, n=n, losses=losses: rand(
                   fs, d, n=n, losses=losses, seed=n + fs + len(losses)))
    for fs, ms, port, loss, seed in itertools.product((8000, 12000, 16000, 44100), (5, 10, 20),
                                                      (48000, 96000, 192000),
                                                      (None, (0.5, 40)), (0, 1)):
        yield (f"plong {fs} {ms} {port} {loss} s{seed}",
               lambda fs=fs, ms=ms, port=port, loss=loss, seed=seed: fifo(
                   fs, packet_ms=ms, port_hz=port, n=6000, losses=[loss] if loss else [],
                   seed=fs + seed))
    for fs, ms, L, declines, seed in itertools.product(
            (44100, 16000, 8000), (1, 2), (0, 10, 40),
            ([2, 4, 8], [2, 4, 8, 16, 32], [3, 6, 12, 24, 48, 96], [1, 2, 3, 5, 8, 13, 21, 34]),
            (0, 1)):
        base = fifo(fs, packet_ms=ms, port_hz=48000, n=6000, losses=[(0.5, L)] if L else [],
                    seed=fs + seed)
        if max(declines) < np.diff(base.transport_row).max() - 3:
            yield (f"declines {fs} {ms} {L} {declines} s{seed}",
                   lambda base=base, declines=declines, seed=seed, L=L:
                   flow_schedules.with_declines(base, declines, seed + L))


@functools.lru_cache(maxsize=1)
def _demo_columns():
    from swi3s_studio.session import Session
    return Session.from_demo(2000, phy=2, cold_start=True, variant="flow_control").audio_columns()


def demo_stream(device):
    """The flow-control demo's (2000 samples per channel) first channel of `device`'s flow
    port, as a stream: its sources decline opportunities at random and lose nothing, so it
    has no gap. Its true step is its own mean step, its band its longest step."""
    cols = _demo_columns()
    port = (cols["device"] == device) & (cols["flow_mode"] != 0)
    m = port & (cols["channel"] == cols["channel"][port].min())
    order = np.argsort(cols["start_sample"][m], kind="stable")
    pos = cols["start_sample"][m][order].astype(np.int64)
    row = cols["transport_row"][m][order].astype(np.int64)
    none = np.zeros(0, dtype=np.int64)
    return Stream(positions=pos, transport_row=row, gaps=none, either=none,
                  true_step=(pos[-1] - pos[0]) / (pos.size - 1), unit=lower_quartile(np.diff(row)),
                  g=1, skipping=False, lost=0, stop_time=0.0, band=float(np.diff(pos).max()))


def _stop(units, lost, rows):
    def make():
        cfg = Config(IN_ROW["g2 even"], rows=rows, intervals=3000)
        S = 0.5 * CAPTURE_HZ if units is None else units * rows * cfg.P + (4 if units > 2 else -4)
        return generate(cfg, Damage(stops=[(1500, S, lost)]))
    return make


def _flow_drops(fs, p, L):
    def make():
        rng = np.random.default_rng(fs + L)
        n = 20_000
        drops = [(int(a), L) for a in np.flatnonzero(rng.random(n) < p / max(L, 1)) if a + L < n]
        return generate(Config(IN_ROW["g1"], rows=1, skip=Fraction(fs, 48_000), P=1000.0,
                               intervals=n), Damage(drop=drops), seed=fs)
    return make


def verdict(store_type, stream, flow):
    """(gaps right, rate right) for `store_type`'s reading of `stream`: the gaps are the
    oracle's (a step it marks either way may read either way), and the rate is within the
    bound over the oracle's own runs."""
    st = store_type.from_audio_columns(transport_columns(stream, flow), {},
                                       capture_rate_hz=CAPTURE_HZ)
    found = set(np.asarray(st.transport_gaps(0, 1, 0)).tolist())
    must = set(stream.gaps.tolist())
    gaps_ok = must <= found <= must | set(stream.either.tolist())
    rate = st.rate(0, 1)
    pos = stream.positions
    # The runs' spans, short of the oracle's by up to the longest step at each end.
    edge = 2 * int(np.diff(pos).max()) if pos.size > 1 else 0
    runs = SimpleNamespace(runs=len(must) + 1, count=max(pos.size - 1, 1),
                           time=max(int(pos[-1]) - int(pos[0]) - edge, 1))
    rate_ok = bool(rate > 0 and abs(CAPTURE_HZ / rate - stream.true_step) / stream.true_step
                   <= bound(stream, runs))
    return gaps_ok, rate_ok
