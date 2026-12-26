"""The sample rate every reader of a time-stamped capture reads, over the oracle's cases
(`rate_cases`), each against `acceptable`, and each probe against its loader: the digital
CSV and the `.bin` pair."""
from __future__ import annotations

import itertools
from fractions import Fraction

import numpy as np
import pytest
from rate_cases import (
    GAPS,
    ORIGINS,
    PRINTS,
    RATES_HZ,
    Case,
    acceptable,
    divisor_note,
    names,
    rate_notes,
)
from test_rate_engine import _Built

from swi3s_studio import import_notes
from swi3s_studio.ingest import digital_csv, probe, raw_export, saleae_binary, timebase
from swi3s_studio.ingest.capture import Capture


def _csv(case, tmp_path, order="sorted"):
    path = case.write_csv(str(tmp_path / f"cap-{order}.csv"), order)
    with import_notes.collect() as notes:
        cap = digital_csv.load_capture(path, 1, 2)
    return cap, [n.message for n in notes]


def _ok(case, cap, notes, container="csv", edges=True):
    why = acceptable(cap.sample_rate_hz, notes, case,
                     (cap.clock_edges, cap.data_edges) if edges else None, container)
    assert why is None, why


_PRINTED = list(itertools.product(RATES_HZ, ORIGINS, GAPS, PRINTS))


@pytest.mark.parametrize("rate,origin,gaps,fmt", _PRINTED,
                         ids=[f"{r // 1000}k-{o}-{g}-{f}" for r, o, g, f in _PRINTED])
def test_printed_times(rate, origin, gaps, fmt, tmp_path):
    """Every case reads acceptably, and the probe reads the rate the load reads, a guess as a
    guess (one builder of the reading's lines)."""
    case = Case(rate, origin, gaps, fmt).build()
    cap, notes = _csv(case, tmp_path)
    guessed = any("guess" in n for n in notes)
    _ok(case, cap, notes, edges=not guessed)
    _counts, reading = digital_csv.scan_reading(str(tmp_path / "cap-sorted.csv"))
    assert reading is not None
    assert (reading.rate_hz, reading.how == "guessed") == (cap.sample_rate_hz, guessed)


_STRAYS = list(itertools.product((12_288_000, 48_000_000, 491_520_000), (1, 3, 70),
                                 (0.03, 0.25, 0.37), (False, True)))


@pytest.mark.parametrize("rate,k,at,late", _STRAYS,
                         ids=[f"{p[0] // 1000}k-k{p[1]}-at{p[2]}-{'late' if p[3] else 'early'}"
                              for p in _STRAYS])
@pytest.mark.parametrize("where", ["csv_exact", "csv_ns", "bin"])
def test_strays(rate, k, at, late, where, tmp_path):
    case = Case(rate, "t0", "random", "%.9f" if where == "csv_ns" else "%.12g",
                strays=k, stray_at=at, late=late).build()
    if where == "bin":
        cap, notes = _bin(case, tmp_path)
        _ok(case, cap, notes, container="bin", edges=False)
        return
    cap, notes = _csv(case, tmp_path)
    _ok(case, cap, notes, edges=False)


def _bin(case, tmp_path):
    clk, dat = case.write_bin(str(tmp_path))
    with import_notes.collect() as notes:
        cap = saleae_binary.load_capture(clk, dat)
    return cap, [n.message for n in notes]


_FLOAT = list(itertools.product(RATES_HZ, ORIGINS, GAPS))


@pytest.mark.parametrize("rate,origin,gaps", _FLOAT,
                         ids=[f"{r // 1000}k-{o}-{g}" for r, o, g in _FLOAT])
def test_a_bin_pair_reads_acceptably_and_its_probe_reads_what_it_loads(rate, origin, gaps,
                                                                       tmp_path):
    """A `.bin` pair with no rate typed reads the rate every time of both files gives,
    acceptably, and the probe reads the same rate, a guess as a guess: one reading of the same
    times."""
    case = Case(rate, origin, gaps, "repr").build()
    cap, notes = _bin(case, tmp_path)
    guessed = cap.rate_how == "guessed"
    _ok(case, cap, notes, container="bin", edges=not guessed)
    pr = probe.probe([str(tmp_path / "digital_0.bin"), str(tmp_path / "digital_1.bin")])
    assert (pr.sample_rate_hz, pr.rate_guessed) == (cap.sample_rate_hz, guessed)


@pytest.mark.parametrize("late", [False, True])
def test_strays_past_the_seed(late, tmp_path):
    """80,000 rows with three strays among the first or the last rows: every row is read."""
    case = Case(48_000_000, "t0", "random", "%.12g", n=80_000, strays=3, stray_at=0.25,
                late=late).build()
    cap, notes = _csv(case, tmp_path)
    _ok(case, cap, notes, edges=False)


@pytest.mark.parametrize("n", [64, 2000])
def test_no_rate_off_its_own_grid(n, tmp_path):
    case = Case(1_000_000_000, "t0", "x3", "%.9f", n=n).build()
    cap, notes = _csv(case, tmp_path)
    assert cap.sample_rate_hz == 1_000_000_000, notes


@pytest.mark.parametrize("order", ["reversed", "swap2"])
@pytest.mark.parametrize("rate", [48_000_000, 491_520_000])
def test_unsorted_reads_as_sorted(rate, order, tmp_path):
    case = Case(rate, "t0", "random", "%.12g", n=70_000).build()
    a, na = _csv(case, tmp_path)
    b, nb = _csv(case, tmp_path, order)
    assert a.sample_rate_hz == b.sample_rate_hz == rate
    assert a.clock_edges.tolist() == b.clock_edges.tolist()
    assert [n for n in nb if "time order" not in n] == na
    path = str(tmp_path / f"cap-{order}.csv")
    assert probe.probe([path]).sample_rate_hz == rate


_BURSTS = list(itertools.product(("rev2", "front", "shuffle"), ("s", "us"),
                                 ("evenB", "strayB")))


@pytest.mark.parametrize("order,unit,content", _BURSTS,
                         ids=[f"{o}-{u}-{c}" for o, u, c in _BURSTS])
def test_unsorted_bursts_read_as_sorted(order, unit, content, tmp_path):
    """Two bursts of 140,000 rows, the later one on every other sample or with three strays,
    written latest first, its last rows first or shuffled: the file reads as the sorted one,
    and the probe reads the loader's rate."""
    n, rate = 140_000, 48_000_000
    rng = np.random.default_rng(5)
    half = n // 2
    gb = rng.integers(1, 5, n - half) * (2 if content == "evenB" else 1)
    idx = np.cumsum(np.concatenate([[3], rng.integers(1, 9, half)[1:], [50], gb[1:]]))
    t = idx / rate
    if content == "strayB":
        t[rng.choice(np.arange(half + 5, n - 5), 3, replace=False)] += 0.37 / rate
    scale = {"s": 1.0, "us": 1e-6}[unit]
    rows = [f"{float(x) / scale!r},{i & 1},0" for i, x in enumerate(t)]
    if order == "rev2":
        moved = rows[half:] + rows[:half]
    elif order == "front":
        moved = rows[-1000:] + rows[:-1000]
    else:
        moved = [rows[i] for i in rng.permutation(n)]
    paths = []
    for name, body in (("sorted", rows), ("moved", moved)):
        p = tmp_path / f"{name}.csv"
        p.write_text("\n".join([f"Time [{unit}],Channel 0,Channel 1"] + body) + "\n")
        paths.append(str(p))
    got = []
    for p in paths:
        with import_notes.collect() as notes:
            cap = digital_csv.load_capture(p, 1, 2)
        got.append((cap.sample_rate_hz, cap.clock_edges.tolist(),
                    [x.message for x in notes if "time order" not in x.message]))
    assert got[0] == got[1]
    assert got[0][0] % rate == 0
    assert probe.probe([paths[1]]).sample_rate_hz == got[0][0]


def test_a_skewed_line_is_not_called_damage(tmp_path):
    """An idle bus whose data line sits one sample after the clock on a few edges."""
    rng = np.random.default_rng(3)
    clock = np.arange(1, 4000) * 50
    data = np.sort(rng.choice(clock, 160, replace=False)) + 1
    case = Case(48_000_000, "t0", "random", "%.12g")
    case.lines = [clock, data]
    cap, notes = _csv(case, tmp_path)
    assert cap.sample_rate_hz == 48_000_000
    assert divisor_note(rate_notes(notes), 48_000_000), notes


# Export Capture, then open: the standard rates, a last edge from 1 ms to 200,000 s, and edges
# on every sample, on even samples, or at coprime gaps.
_EXPORTS = list(itertools.product(timebase.STANDARD_RATES_HZ, (1e-3, 1.0, 2e4, 2e5),
                                  ("every", "even", "coprime")))


@pytest.mark.parametrize("rate,last,edges", _EXPORTS,
                         ids=[f"{r // 1000}k-{t:g}s-{e}" for r, t, e in _EXPORTS])
def test_an_export_reopens_at_its_rate_or_its_coarsest_grid(rate, last, edges, tmp_path):
    """Our own export reopens at its rate, or, when every edge is on an even sample, at the
    coarsest grid the edges hold, with the note that the rate may be any whole multiple of
    it; the edges are the exported samples at the rate read."""
    rng = np.random.default_rng(5)
    step = 2 if edges == "even" else 1
    gaps = (np.ones(300, dtype=np.int64) if edges == "every" else
            rng.integers(1, 6, 300)) * step
    ce = np.cumsum(gaps)
    ce = np.append(ce, max(int(ce[-1]) + step, round(last * rate) // step * step))
    de = np.sort(rng.choice(ce[:-1], 80, replace=False))
    path = str(tmp_path / "x.csv")
    raw_export.export_csv(Capture(ce.astype(np.uint64), de.astype(np.uint64), False, False,
                                  rate, source="t"), path)
    with import_notes.collect() as got:
        cap = digital_csv.load_capture(path, 1, 2)
    notes = rate_notes([n.message for n in got])
    read = cap.sample_rate_hz
    assert divisor_note(notes, read), notes
    assert read == rate if edges != "even" else (rate % read == 0 or read == rate), read
    q = Fraction(read, rate)
    want = [int(Fraction(int(x)) * q) for x in ce]
    assert np.diff(cap.clock_edges.astype(np.int64)).tolist() == np.diff(want).tolist()


def test_a_guess_through_the_loader_names_the_true_rate_and_its_export_reopens_at_the_guess(
        tmp_path):
    """480 MHz printed to the ns from 1234 s at a third of a sample, with a one-sample level:
    the load is a guess whose note names 480 MHz, and the probe reads the load's rate. Its
    export holds the times at the guessed rate's samples and reopens at that rate."""
    case = _Built(480_000_000, print="%.9f", phase=2 / 6, at=1234.0, short=True).build()
    cap, notes = _csv(case, tmp_path)
    assert any("guess" in n for n in notes) and names(notes, 480_000_000), notes
    assert probe.probe([str(tmp_path / "cap-sorted.csv")]).sample_rate_hz == cap.sample_rate_hz
    path = str(tmp_path / "x.csv")
    raw_export.export_csv(cap, path)
    with import_notes.collect():
        again = digital_csv.load_capture(path, 1, 2)
    assert again.sample_rate_hz == cap.sample_rate_hz
