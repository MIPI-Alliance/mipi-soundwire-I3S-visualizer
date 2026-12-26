"""Captures whose gaps take a few values, printed to the ns: forwarded clocks (each edge at
round(k * s) samples of a rate in the rate domain, so the gaps take two values, or four with an
uneven duty), and the PHY3 demo's complementary pair exported as a digital CSV. Other grids
hold such times too; when the true rate holds every time to the print, the reading is that
rate, or a guess that names it first among the rates the times also allow. No reading is a
silent other rate.
"""
import itertools
import re

import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import digital_csv, raw_export, transitions
from swi3s_studio.session import Session
from swi3s_studio.workspace import session_from_source

_HZ = re.compile(r"(?<![\d,.])(\d[\d,]*) Hz")


def _first_named(notes) -> list:
    """The rates the rate note's "also allow" sentence names, in its order."""
    for n in notes:
        if "also allow" in n:
            return [int(x.replace(",", "")) for x in
                    _HZ.findall(n.split("also allow", 1)[1].split(".")[0])]
    return []


def _read_or_named_first(rate: int, how: str, notes, true: int) -> bool:
    return rate == true or how == "guessed" and _first_named(notes)[:1] == [true]


def _clock_csv(path, rate, s, n, duty, fmt):
    """A CSV of a clock edge at round(k * s + duty * (k odd)) samples of `rate`, k = 1..n,
    and a data line changing at a random eighth of the rising edges, times printed `fmt`."""
    k = np.arange(1, n + 1)
    clk = np.rint(k * s + duty * (k % 2)).astype(np.int64)
    rng = np.random.default_rng(int(s * 100) + n)
    dat = np.sort(rng.choice(clk[::2], n // 8, replace=False))
    a = b = 0
    rows = ["Time [s],CLK,DAT", fmt % 0.0 + ",0,0"]
    cs, ds = set(clk.tolist()), set(dat.tolist())
    for e in sorted(cs | ds):
        a ^= e in cs
        b ^= e in ds
        rows.append(f"{fmt % (e / rate)},{a},{b}")
    with open(path, "w") as f:
        f.write("\n".join(rows) + "\n")


_CLOCKS = [c for c in itertools.product(
    (100_000_000, 125_000_000, 200_000_000, 250_000_000, 400_000_000, 500_000_000,
     800_000_000, 1_000_000_000), (5.25, 7.3, 10.4, 12.7, 20.35, 40.69), (0.0, 0.4),
    ((300, "%.9f"), (3000, "%.9f"), (300, "%.12f")))]


@pytest.mark.parametrize("rate,s,duty,nf", _CLOCKS,
                         ids=[f"{r // 10**6}M-s{s}-d{d}-n{n}-{f}" for r, s, d, (n, f) in _CLOCKS])
def test_a_forwarded_clock_reads_its_rate_or_names_it_first(tmp_path, rate, s, duty, nf):
    n, fmt = nf
    path = str(tmp_path / "c.csv")
    _clock_csv(path, rate, s, n, duty, fmt)
    with import_notes.collect() as notes:
        cap = digital_csv.load_capture(path, 1, 2)
    texts = [x.message for x in notes]
    assert _read_or_named_first(cap.sample_rate_hz, cap.rate_how, texts, rate) or (
        cap.rate_how == "guessed"
        and rate in {int(x.replace(",", "")) for t in texts for x in _HZ.findall(t)}), texts


def _dlv_csv(path, n=60, fmt="%.15g", **kw):
    """The PHY3 demo's pair exported as a digital CSV, its times printed `fmt`."""
    cap = transitions.demo_capture(n, phy=3, **kw)
    raw_export.export_csv(cap, path, clock_name="DP", data_name="DN")
    with open(path) as f:
        lines = f.read().splitlines()
    out = [lines[0]] + [fmt % float(ln.split(",", 1)[0]) + "," + ln.split(",", 1)[1]
                        for ln in lines[1:]]
    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")
    return cap


@pytest.mark.parametrize("fmt", ["%.15g", "%.9f", "%.12g"])
@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("kw", [{}, {"sample_rate_hz": 500_000_000, "samples_per_ui": 7.3,
                                     "n": 400}], ids=["demo", "spu7.3-n400"])
def test_a_dlv_pair_csv_reads_500_mhz_or_names_it_first(tmp_path, fmt, swap, kw):
    path = str(tmp_path / "dlv.csv")
    kw = dict(kw)
    cap = _dlv_csv(path, kw.pop("n", 60), fmt, **kw)
    assert cap.sample_rate_hz == 500_000_000
    with import_notes.collect() as notes:
        s = Session.from_digital_csv(path, 2 if swap else 1, 1 if swap else 2)
    texts = [x.message for x in notes]
    assert s.is_dlv
    assert _read_or_named_first(s.capture.sample_rate_hz, s.source["sample_rate_how"], texts,
                                500_000_000), texts


@pytest.mark.parametrize("swap", [False, True])
def test_a_mixed_precision_dlv_pair_csv_is_read_at_the_coarsest_grid_holding_it(tmp_path, swap):
    """The pair at 1 GHz, 9.1 samples a UI, printed `%g` (every time a whole ns, some cells to
    10 or 100 ns): the grid of a 91st of the UI holds every time, and so does its
    divisor 1 GHz; the reading is at the coarsest grid holding them, 1 GHz."""
    path = str(tmp_path / "dlv.csv")
    _dlv_csv(path, 60, "%g", sample_rate_hz=1_000_000_000, samples_per_ui=9.1)
    with import_notes.collect() as notes:
        s = Session.from_digital_csv(path, 2 if swap else 1, 1 if swap else 2)
    texts = [x.message for x in notes]
    assert s.is_dlv
    assert (s.capture.sample_rate_hz, s.source["sample_rate_how"]) == (
        1_000_000_000, "inferred"), texts
    assert any("whole multiple of 1,000,000,000 Hz" in t for t in texts), texts


def test_a_dlv_pair_workspace_saved_at_500_mhz_reopens_at_the_rate_read_with_a_note(tmp_path):
    """A workspace that recorded the pair's 500 MHz as inferred reads the files again: the
    rate read now, a guess naming 500 MHz first, with the note naming both rates."""
    path = str(tmp_path / "dlv.csv")
    _dlv_csv(path)
    source = {"type": "digital_csv", "path": path, "clock_col": 1, "data_col": 2,
              "sample_rate_hz": 500_000_000, "sample_rate_how": "inferred"}
    with import_notes.collect() as notes:
        s = session_from_source(source)
    texts = [x.message for x in notes]
    rate = s.capture.sample_rate_hz
    assert rate != 500_000_000 and s.source["sample_rate_how"] == "guessed"
    assert _first_named(texts)[:1] == [500_000_000], texts
    assert any(f"the rate read from the files is now {rate:,} Hz; the workspace was saved at "
               f"500,000,000 Hz" in t for t in texts), texts
