"""Generated flow-controlled port streams over a wider field, in active time, for the transport
relation test (tests/transport_cases.py). Imports numpy and tests/audio_streams.py only.

Time runs in capture samples with clock stops left out (active time). Rows have a period that a
change of the row period switches once; an interval is `rpi` rows. A FIFO-fed port takes one
sample per opportunity (interval start) while its FIFO holds one; its source fills it per
sample at a steady rate or in packets every `packet_ms`. A random-delivery port sends each
sample a random number of opportunities after the one before. A capture position is the
active time, plus the clock stops before it, plus 0.3 of a row, plus ±`jitter`. Losses remove
captured samples.

The oracle: a FIFO-fed loss of L samples is a gap when L·S exceeds θ = 2U·R + 2S (S the
source's step, R the longer row period), else either way with its samples counted in `lost`; a
clock stop is a gap when it lasts more than 2.5 intervals, else either way with its time
counted in `stop_time`. A random-delivery loss is a gap when L·S exceeds 3W + 2θ (W the
source's longest step).
"""
from __future__ import annotations

import numpy as np
from audio_streams import Stream

CAPTURE_HZ = 48e6


def _rows_tau(k, rpi, p0, p1=None, change_at=None):
    rows = np.arange(k, dtype=np.int64) * rpi
    per = np.full(k, float(p0))
    if p1 is not None:
        per[change_at:] = p1
    tau = np.concatenate(([0.0], np.cumsum(per[:-1] * rpi)))
    return rows, tau, per


def _arrivals(fs, packet_ms, t_end):
    """A source's arrival times over [0, t_end): in packets every `packet_ms`, or per sample."""
    if not packet_ms:
        step = CAPTURE_HZ / fs
        return (np.arange(int(t_end / step)) + 0.37) * step
    tp = CAPTURE_HZ * packet_ms / 1000.0
    m = int(t_end // tp)
    cum = np.floor(np.arange(1, m + 1) * fs * packet_ms / 1000.0 + 1e-9).astype(np.int64)
    return np.repeat(np.arange(m) * tp, np.diff(np.concatenate(([0], cum))))


def _taken(arrivals, tau_opp):
    """The opportunities that take a sample: one per opportunity while the FIFO holds one."""
    a = np.searchsorted(arrivals, tau_opp, side="right")
    k = np.arange(tau_opp.size)
    c = k + np.minimum(np.minimum.accumulate(a - k), 1)
    return np.flatnonzero(np.diff(np.concatenate(([0], c))) > 0)


def _cut(size, losses, at):
    """Remove each loss (where, L) of `size` samples, `at(where, L)` its first sample: which
    samples are kept and, per loss, (the step across it, L)."""
    keep = np.ones(size, dtype=bool)
    starts = []
    for where, n_lost in losses:
        a = at(where, n_lost)
        keep[a:a + n_lost] = False
        starts.append((a, n_lost))
    newidx = np.cumsum(keep) - 1
    return keep, [(int(newidx[a - 1]), n_lost) for a, n_lost in starts]


def fifo_fed(fs, *, packet_ms=None, n=20000, port_hz=48000, rpi=1, p1_hz=None, stops=(),
             losses=(), seed=0, jitter=1):
    """A FIFO-fed flow port (module docstring). `p1_hz` changes the port's interval rate halfway;
    `stops` are (fraction of the samples, duration in rows of the first period); `losses` are
    (fraction of the samples, "start" or "end"; L)."""
    rng = np.random.default_rng(seed)
    s = CAPTURE_HZ / fs
    p0 = CAPTURE_HZ / port_hz / rpi
    p1 = None if p1_hz is None else CAPTURE_HZ / p1_hz / rpi
    t_end = (n + 50) * s + (packet_ms or 0) * CAPTURE_HZ / 1000 * 2
    k = int(t_end / ((p0 if p1 is None else min(p0, p1)) * rpi)) + 10
    rows, tau, per = _rows_tau(k, rpi, p0, p1, int(t_end * 0.5 / (p0 * rpi)) if p1 else None)
    if p1 is not None:
        k2 = int(np.searchsorted(tau, t_end)) + 1
        rows, tau, per = rows[:k2], tau[:k2], per[:k2]
    opp = _taken(_arrivals(fs, packet_ms, t_end), tau)[:n]
    row = rows[opp]
    pos = tau[opp] + 0.3 * per[opp]
    stopped, stop_time = [], 0.0
    for frac, dur_rows in stops:
        ts = tau[opp[int(frac * opp.size)]] - 0.01
        pos += np.where(tau[opp] >= ts, dur_rows * p0, 0.0)
        big = dur_rows > 2.5 * rpi * (p1 / p0 if p1 else 1)
        stopped.append((int(np.searchsorted(tau[opp], ts)) - 1, big))
        stop_time += 0.0 if big else dur_rows * p0
    pos = np.rint(pos).astype(np.int64) + rng.integers(-jitter, jitter + 1, pos.size)
    pos = np.maximum.accumulate(pos)
    keep, cut = _cut(pos.size, losses, lambda where, n_lost: {
        "start": 30, "end": pos.size - 30 - n_lost}.get(where) or int(where * pos.size))
    adv = np.diff(row)
    adv = adv[adv > 0]
    unit = int(np.partition(adv, (adv.size - 1) // 4)[(adv.size - 1) // 4])
    theta = 2 * unit * (p0 if p1 is None else max(p0, p1)) + 2 * s
    must = [i for i, n_lost in cut if n_lost * s > theta]
    either = [i for i, n_lost in cut if n_lost * s <= theta]
    newidx = np.cumsum(keep) - 1
    for i, big in stopped:
        if keep[i]:
            (must if big else either).append(int(newidx[i]))
    kept = np.flatnonzero(keep)
    return Stream(positions=pos[kept], transport_row=row[kept],
                  gaps=np.asarray(sorted(set(must)), dtype=np.int64),
                  either=np.asarray(sorted(set(either)), dtype=np.int64), true_step=s, unit=unit,
                  g=1, skipping=False, lost=sum(n_lost for _, n_lost in cut
                                                if n_lost * s <= theta),
                  stop_time=stop_time, band=float(np.diff(pos[kept]).max()))


def random_delivery(fs, delivery, *, n=20000, losses=(), seed=0, jitter=1):
    """A random-delivery flow port: the advances are geometric of mean m ("geom", m), uniform
    1..k ("unif", k), mostly 1 with a wait of 3..w at probability p ("bursty", p, w), or b at
    probability p else a ("two", a, b, p). `losses` are (fraction of the samples, "start" or
    "end"; L). The true step is the delivered samples' own outside the steps that are gaps."""
    rng = np.random.default_rng(seed)
    kind = delivery[0]
    if kind == "geom":
        adv = rng.geometric(1.0 / delivery[1], n - 1)
    elif kind == "unif":
        adv = rng.integers(1, delivery[1] + 1, n - 1)
    elif kind == "bursty":
        p, wait = delivery[1], delivery[2]
        adv = np.where(rng.random(n - 1) < p, rng.integers(3, wait + 1, n - 1), 1)
    else:
        a, b, p = delivery[1:]
        adv = np.where(rng.random(n - 1) < p, b, a)
    period = CAPTURE_HZ / (fs * adv.mean())
    row = np.concatenate(([0], np.cumsum(adv))).astype(np.int64)
    pos = np.rint(row * period + 0.3 * period).astype(np.int64) + rng.integers(-jitter, jitter + 1, n)
    pos = np.maximum.accumulate(pos)
    s = (pos[-1] - pos[0]) / (n - 1)
    longest = float(adv.max() * period)
    unit = max(1, int(np.partition(adv, (adv.size - 1) // 4)[(adv.size - 1) // 4]))
    limit = 3 * longest + 2 * (2 * unit * period + 2 * s)
    keep, cut = _cut(pos.size, losses, lambda where, n_lost: {
        "start": 20, "end": n - 20 - n_lost}.get(where) if isinstance(where, str)
        else int(where * n))
    must = [i for i, n_lost in cut if n_lost * s > limit]
    kept = pos[keep]
    across = float(sum(kept[m + 1] - kept[m] for m in must))
    true_step = (kept[-1] - kept[0] - across) / (kept.size - 1 - len(must))
    return Stream(positions=kept, transport_row=row[keep], gaps=np.asarray(sorted(must), np.int64),
                  either=np.asarray(sorted(i for i, n_lost in cut if n_lost * s <= limit),
                                    np.int64),
                  true_step=true_step, unit=unit, g=1, skipping=False,
                  lost=sum(n_lost for _, n_lost in cut if n_lost * s <= limit),
                  stop_time=0.0, band=longest)


def with_declines(stream, declines, seed, period=1000.0):
    """`stream` (FIFO-fed, one row per interval) whose port, inside one burst per entry of
    `declines`, declines d opportunities: the rest of the burst runs d later and its pause is d
    shorter, so nothing is lost. A burst is drawn at random; where the stream has a gap, a burst
    shorter than 4, one whose pause is within d + 3, one ending at the gap or within 40 of it
    is passed over (50 draws at most)."""
    rng = np.random.default_rng(seed)
    pos, row = stream.positions.astype(np.int64).copy(), stream.transport_row.copy()
    must = stream.gaps.tolist()
    adv = np.diff(row)
    long_at = np.flatnonzero(adv > 2)
    for d in declines:
        for _ in range(50):
            j = rng.integers(1, long_at.size - 1)
            e, s = long_at[j], long_at[j - 1] + 1
            if must and (e - s < 4 or adv[e] <= d + 3 or e in must or abs(e - must[0]) < 40):
                continue
            i = rng.integers(s, e - 1)
            row[i + 1:e + 1] += d
            pos[i + 1:e + 1] += int(d * period)
            adv = np.diff(row)
            break
    return Stream(**{**vars(stream), "positions": pos, "transport_row": row})
