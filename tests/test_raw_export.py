"""Round-trip tests for the workaround data-out paths (ingest.raw_export):
per-channel .bin and Logic-2 digital CSV must reconstruct the same Capture.

Run: python3 -m pytest tests/test_raw_export.py -q
"""
import os
import tempfile

import numpy as np
import pytest
import swi3score

from swi3s_studio.ingest import digital_csv, raw_export, saleae_binary
from swi3s_studio.ingest.transitions import build_capture_from_levels


def _assert_edges_equal(cap, cap2):
    np.testing.assert_array_equal(np.asarray(cap2.clock_edges, dtype=np.int64),
                                  np.asarray(cap.clock_edges, dtype=np.int64))
    np.testing.assert_array_equal(np.asarray(cap2.data_edges, dtype=np.int64),
                                  np.asarray(cap.data_edges, dtype=np.int64))
    assert bool(cap2.initial_clock) == bool(cap.initial_clock)
    assert bool(cap2.initial_data) == bool(cap.initial_data)


def test_bin_export_roundtrip():
    cap = build_capture_from_levels(swi3score.make_demo_levels(64))
    with tempfile.TemporaryDirectory() as d:
        base = os.path.join(d, "capture.bin")
        written = raw_export.export_bin(cap, base, clock_channel=0, data_channel=1)
        assert [os.path.basename(p) for p in written] == \
            ["capture-digital-0.bin", "capture-digital-1.bin"]
        cap2 = saleae_binary.load_capture(written[0], written[1], cap.sample_rate_hz)
    _assert_edges_equal(cap, cap2)
    assert int(cap2.sample_rate_hz) == int(cap.sample_rate_hz)


def test_csv_export_roundtrip():
    cap = build_capture_from_levels(swi3score.make_demo_levels(64))
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "capture.csv")
        raw_export.export_csv(cap, p, clock_channel=0, data_channel=1)
        # Header + first data row sanity.
        with open(p, encoding="utf-8") as f:
            header = f.readline().strip()
        assert header == "Time [s],Channel 0,Channel 1"
        # column 0 = Time, 1 = clock, 2 = data (digital_csv is 1-based on channels)
        cap2 = digital_csv.load_capture(p, clock_col=1, data_col=2,
                                        sample_rate_hz=cap.sample_rate_hz)
    _assert_edges_equal(cap, cap2)


def test_bin_export_rejects_same_channel():
    cap = build_capture_from_levels(swi3score.make_demo_levels(8))
    with tempfile.TemporaryDirectory() as d:
        with pytest.raises(ValueError, match=r"clock_channel and data_channel must differ "
                                             r"\(both 1\)"):
            raw_export.export_bin(cap, os.path.join(d, "x.bin"),
                                  clock_channel=1, data_channel=1)


def test_csv_export_refuses_two_edges_of_one_line_at_one_sample(tmp_path):
    from swi3s_studio.ingest.capture import Capture
    cap = Capture(clock_edges=[10, 20, 20, 30, 40], data_edges=[15], initial_clock=False,
                  initial_data=False, sample_rate_hz=1_000_000, source="test")
    p = tmp_path / "dup.csv"
    with pytest.raises(ValueError, match="two edges at sample 20"):
        raw_export.export_csv(cap, str(p))
    assert not p.exists()
    raw_export.export_csv(cap, str(p), include_clock=False)        # data alone is clean
    assert p.read_text(encoding="utf-8").splitlines() == [
        "Time [s],Channel 1", "0.000000000,0", "0.000015000,1"]     # the data edge at sample 15



def test_a_failed_raw_export_keeps_the_previous_files(tmp_path, monkeypatch):
    cap = build_capture_from_levels(swi3score.make_demo_levels(64))
    csv_path = tmp_path / "capture.csv"
    bin_base = str(tmp_path / "capture.bin")
    bin_path = tmp_path / "capture-digital-0.bin"
    csv_path.write_bytes(b"previous csv")
    bin_path.write_bytes(b"previous bin")

    def fail(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(OSError, match="disk full"):
            raw_export.export_csv(cap, str(csv_path), clock_channel=0, data_channel=1)
        with pytest.raises(OSError, match="disk full"):
            raw_export.export_bin(cap, bin_base, clock_channel=0, data_channel=1)
    assert csv_path.read_bytes() == b"previous csv"
    assert bin_path.read_bytes() == b"previous bin"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture-digital-0.bin", "capture.csv"]
    raw_export.export_csv(cap, str(csv_path), clock_channel=0, data_channel=1)
    raw_export.export_bin(cap, bin_base, clock_channel=0, data_channel=1)
    assert csv_path.read_bytes().startswith(b"Time [s]")
    assert bin_path.read_bytes().startswith(b"<SALEAE>")


@pytest.mark.parametrize("rate, decimals", [(1, 3), (10, 4), (11, 5), (1000, 6),
                                            (12_288_000, 11), (500_000_000, 12),
                                            (1_000_000_000, 12)])
def test_exported_times_have_three_decimals_past_the_sample_period(rate, decimals):
    assert raw_export.time_decimals(rate) == decimals


def test_a_csv_export_shows_its_precision_and_reopens_at_its_rate_untyped(tmp_path):
    """Every Time cell has `time_decimals` decimals, so the reader's precision holds a
    sample to a thousandth and the export reopens at its own rate, the first cell an exact 0
    included, with only the note every rate read from times has: the rate may be a whole
    multiple of it."""
    from swi3s_studio import import_notes
    from swi3s_studio.ingest.capture import Capture
    rng = np.random.default_rng(2)
    ce = np.cumsum(rng.integers(9, 31, 5_000)).astype(np.uint64) + 1_000_000
    de = np.sort(rng.choice(ce, 1_000, replace=False)) + np.uint64(3)
    cap = Capture(ce, de, False, False, 500_000_000, source="t")
    p = tmp_path / "c.csv"
    raw_export.export_csv(cap, str(p))
    cells = [ln.split(",")[0] for ln in p.read_text().splitlines()[1:]]
    assert cells[0] == "0.000000000000"
    assert {len(c.split(".")[1]) for c in cells} == {12}
    with import_notes.collect() as notes:
        got = digital_csv.load_capture(str(p), 1, 2)
    assert got.sample_rate_hz == 500_000_000
    texts = [str(n) for n in notes]
    assert len(texts) == 1 and "any whole multiple of 500,000,000 Hz" in texts[0], texts
    _assert_edges_equal(cap, got)


@pytest.mark.parametrize("rate", [100_000_000, 500_000_000, 1_000_000_000])
def test_a_csv_export_with_an_idle_lead_in_reopens_at_its_rate_or_its_edges_coarsest_grid(
        tmp_path, rate):
    """A capture whose first edge is past sample 0 (a lead-in of up to 50 ms, a clock with a
    half period of 2, 4, 5 or 8 samples, 25 lead-ins) is exported with its capture-start
    row at 0 and reopens untyped at its own rate or the coarsest grid its edges hold, every
    edge at its sample of that rate."""
    from swi3s_studio.ingest.capture import Capture
    rng = np.random.default_rng(5)
    wrong = []
    for trial in range(25):
        half = int(rng.choice([2, 4, 5, 8]))
        lead = int(rng.integers(1, int(rate * 0.05)))
        clk = lead + half * np.arange(2000, dtype=np.int64)
        dat = np.sort(rng.choice(clk[1::2], size=300, replace=False))
        cap = Capture(clk.astype(np.uint64), dat.astype(np.uint64), False, False, rate,
                      source="t")
        p = tmp_path / f"lead{trial}.csv"
        raw_export.export_csv(cap, str(p))
        got = digital_csv.load_capture(str(p), 1, 2)
        r = got.sample_rate_hz
        ce = got.clock_edges.astype(np.int64)
        de = got.data_edges.astype(np.int64)
        if (rate % r or not np.array_equal((ce - ce[0]) * (rate // r), clk - clk[0])
                or not np.array_equal((de - ce[0]) * (rate // r), dat - clk[0])):
            wrong.append((trial, half, lead, r, got.rate_how))
    assert not wrong, wrong
