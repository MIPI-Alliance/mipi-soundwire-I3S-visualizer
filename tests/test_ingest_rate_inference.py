"""The sample rate of a capture stored as transition TIMES: digital CSV and v0 .bin.

Neither format stores the rate, and an export with one row (or one time) per transition
has no two timestamps closer than the shortest gap between edges, which on the demo
capture is 10 samples. The rate is the grid the timestamps sit on (timebase), so an
export reopened without a rate gives back the same rate and the same edges.

Everything here is synthetic: the demo capture and generated timestamps.
"""
import warnings

import numpy as np
import pytest

from swi3s_studio.ingest import digital_csv, probe, raw_export, saleae_binary, timebase
from swi3s_studio.ingest.capture import Capture
from swi3s_studio.ingest.transitions import demo_capture


@pytest.fixture(scope="module")
def cap():
    c = demo_capture(300)
    assert c.sample_rate_hz == 500_000_000
    gaps = np.diff(np.unique(np.concatenate([c.clock_edges, c.data_edges])))
    assert int(gaps.min()) > 1, "the premise: no two edges one sample apart"
    return c


def _same_edges(a, b):
    return (np.array_equal(a.clock_edges, b.clock_edges)
            and np.array_equal(a.data_edges, b.data_edges)
            and a.initial_clock == b.initial_clock and a.initial_data == b.initial_data)


def test_a_csv_export_reopens_at_its_own_rate_with_the_same_edges(cap, tmp_path):
    path = str(tmp_path / "c.csv")
    raw_export.export_csv(cap, path)
    got = digital_csv.load_capture(path, 1, 2)
    assert got.sample_rate_hz == cap.sample_rate_hz
    assert _same_edges(got, cap)
    assert digital_csv.scan(path)[1] == cap.sample_rate_hz
    pr = probe.probe([path])
    assert pr.sample_rate_hz == cap.sample_rate_hz          # what the dialog shows


def test_a_bin_export_reports_its_own_rate_and_reloads_the_same_edges(cap, tmp_path):
    written = raw_export.export_bin(cap, str(tmp_path / "c.bin"))
    got = saleae_binary.load_capture(written[0], written[1])
    assert got.sample_rate_hz == cap.sample_rate_hz
    assert probe.probe(written).sample_rate_hz == cap.sample_rate_hz
    assert _same_edges(got, cap)


def test_a_pretrigger_csv_printed_to_the_nanosecond_keeps_its_rate(tmp_path):
    # A Logic-style export: times from a negative pre-trigger origin, nine decimals.
    rate = 500_000_000
    e = np.cumsum(np.random.default_rng(4).integers(9, 31, 20_000)).astype(np.uint64)
    path = tmp_path / "logic.csv"
    lines = ["Time [s],Channel 0,Channel 1"]
    lvl = 0
    for s in e.tolist():
        lvl ^= 1
        lines.append(f"{s / rate - 0.0012:.9f},{lvl},0")
    path.write_text("\n".join(lines) + "\n")
    from swi3s_studio import import_notes
    with import_notes.collect() as notes:
        got = digital_csv.load_capture(str(path), 1, 2)
    assert got.sample_rate_hz == rate
    assert np.array_equal(got.clock_edges, (e[1:] - e[0]).astype(np.uint64))
    # a 1 ns print does not decide a 2 ns grid: the guess reads the standard rate that holds
    # every time, and names the others the times allow
    text = " ".join(n.message for n in notes)
    assert "guessed as 500,000,000 Hz" in text and "Open Capture" in text, text


def test_the_csv_scan_and_the_loader_agree_on_a_long_file(cap, tmp_path, monkeypatch):
    # Both read every row; a small engine prefix puts most rows past it.
    monkeypatch.setattr(timebase, "PREFIX_TIMES", 1000)
    path = str(tmp_path / "c.csv")
    raw_export.export_csv(cap, path)
    assert digital_csv.scan(path)[1] == digital_csv.load_capture(path, 1, 2).sample_rate_hz \
        == cap.sample_rate_hz


def test_an_unsorted_csv_reloads_the_same_as_its_sorted_rows(cap, tmp_path):
    path = tmp_path / "c.csv"
    raw_export.export_csv(cap, str(path))
    lines = path.read_text().splitlines()
    lines[5], lines[6] = lines[6], lines[5]               # one pair out of time order
    shuffled = tmp_path / "s.csv"
    shuffled.write_text("\n".join(lines) + "\n")
    got = digital_csv.load_capture(str(shuffled), 1, 2)
    assert got.sample_rate_hz == cap.sample_rate_hz
    assert _same_edges(got, cap)


def test_a_capture_with_one_sample_gaps_is_unchanged(tmp_path):
    # Edges one sample apart: the finest spacing IS the period.
    ce = np.arange(10, 4010, 2, dtype=np.uint64)
    de = ce + 1
    c = Capture(ce, de, False, True, 250_000_000, source="test")
    path = str(tmp_path / "c.csv")
    raw_export.export_csv(c, path)
    got = digital_csv.load_capture(path, 1, 2)
    assert got.sample_rate_hz == 250_000_000 and _same_edges(got, c)


def test_a_subnormal_spacing_is_refused_as_a_rate_above_the_limit_not_an_overflow(tmp_path):
    """Two times of a line 5e-324 s apart give no rate up to the limit: the probe and the
    scan read none (0), and the loader refuses naming the limit and Open Capture, with no
    overflow on the way."""
    path = tmp_path / "tiny.csv"
    path.write_text("Time,A,B\n0,0,0\n5e-324,1,0\n1e-323,0,1\n")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert digital_csv.scan(str(path))[1] == 0
        with pytest.raises(ValueError, match=r"tiny\.csv: the timestamps give a sample rate "
                                             r"of at least .*Open Capture"):
            digital_csv.load_capture(str(path), 1, 2)


def test_a_csv_with_one_time_off_the_grid_reads_the_grid_and_moves_the_time(tmp_path):
    """One time printed 0.3 of a sample off a 1 MHz grid is no evidence for the 10 MHz grid
    that would hold it: the CSV reads 1 MHz and the warning counts and locates the move."""
    from swi3s_studio import import_notes
    e = np.cumsum(np.random.default_rng(5).integers(2, 40, 5_000))
    t = e / 1e6
    t[700] += 0.3e-6
    path = tmp_path / "off.csv"
    path.write_text("Time [s],A,B\n" + "".join(f"{x:.9f},{i & 1},0\n" for i, x in enumerate(t)))
    with import_notes.collect() as notes:
        got = digital_csv.load_capture(str(path), 1, 2)
    assert got.sample_rate_hz == 1_000_000
    text = " ".join(n.message for n in notes)
    assert "1 of the 5,000 times is off the 1,000,000 Hz grid" in text, text
    assert "moved to its nearest sample (the largest move 0.300 of a sample" in text, text


def _grid_csv(path, first_rows, later_rows):
    """Rows on a 100 MHz grid, then rows half a sample off it: every row sits on the 200 MHz
    grid."""
    lines = ["Time [s],A,B"]
    for i in range(first_rows):
        lines.append(f"{i * 1e-8:.10f},{i & 1},{(i >> 1) & 1}")
    for i in range(later_rows):
        lines.append(f"{1e-5 + i * 1e-8 + 5e-9:.10f},{i & 1},{(i >> 1) & 1}")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def test_the_probe_and_the_loader_read_the_rate_from_every_row(tmp_path, monkeypatch):
    """The rows half a sample off the first ones are one place, no evidence for 200 MHz: the
    scan, over several batches, and the loader read one guess, 200 MHz (the grid that holds
    every time), naming the 100 MHz grid the rest sit on."""
    from swi3s_studio import import_notes
    monkeypatch.setattr(digital_csv, "_SCAN_CHUNK", 400)
    path = _grid_csv(tmp_path / "g.csv", 1000, 3000)
    assert digital_csv.scan(path)[1] == 200_000_000
    with import_notes.collect() as notes:
        assert digital_csv.load_capture(path, 1, 2).sample_rate_hz == 200_000_000
    text = " ".join(n.message for n in notes)
    assert "guessed as 200,000,000 Hz" in text and "off the 100,000,000 Hz grid" in text


@pytest.mark.parametrize("ncols", [3, 5])
def test_the_memory_prediction_prices_the_join_when_the_rows_outweigh_a_batch(ncols):
    """Past a batch's worth of rows the larger of the join (every channel line and one
    copy) and the conversion (three arrays of a row each) is the prediction."""
    cells = ",".join("ABCD"[:ncols - 1])
    sample = f"Time [s],{cells}\n0.000000000{',0' * (ncols - 1)}\n".encode()
    rows = 10 ** 9
    lines = ncols - 1
    reading = (rows * digital_csv._READ_BYTES_PER_ROW * lines
               + digital_csv.predict_peak_bytes(0, ncols, sample))
    joining = rows * digital_csv._BYTES_PER_ROW * (lines + 1)
    converting = rows * digital_csv._SAMPLE_BYTES_PER_ROW
    assert max(joining, converting) > reading
    assert digital_csv.predict_peak_bytes(rows, ncols, sample) == max(joining, converting)


def test_the_row_estimate_counts_each_rows_newline(tmp_path):
    n = 1000
    path = tmp_path / "w.csv"
    path.write_bytes(b"Time [s],A,B\n" + b"0.000000000,0,0\n" * n)       # every row 16 bytes
    sample = path.read_bytes()[:64 << 10]
    assert digital_csv.predict_rows(str(path), sample) == n


def test_a_time_out_of_range_names_the_first_one_that_is():
    with pytest.raises(timebase.TimeRangeError) as caught:
        timebase.to_samples(np.array([0.0, 1.0, -5.0, -7.0]), 0.0, 10.0)
    assert "-5 s" in str(caught.value) and "-7" not in str(caught.value)


def test_a_time_whose_product_with_the_rate_overflows_raises_the_range_error_quietly(tmp_path):
    """The overflow to infinity is the range error's business: no numpy RuntimeWarning
    comes first, so a warnings-as-errors run still gets the error naming the file."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(timebase.TimeRangeError, match="too far from the capture start"):
            timebase.to_samples(np.array([0.0, 1e300]), 0.0, 1e9)
        p = tmp_path / "huge.csv"
        p.write_text("Time,A,B\n" + "".join(
            f"{t!r},{i % 2},{(i // 2) % 2}\n" for i, t in enumerate([0.0, 1e-9, 2e-9, 1e300])))
        with pytest.raises(ValueError, match=r"huge\.csv: the time 1e\+300 s is too far"):
            digital_csv.load_capture(str(p), 1, 2, sample_rate_hz=1_000_000_000)


def test_a_digital_csv_of_only_a_header_scans_to_no_rate(tmp_path, monkeypatch):
    """A file with no data rows has no times to read a rate from: the rate reading refuses
    it with ValueError naming the file and "no times", which the scan reports as no reading
    (rate 0) with no transitions counted."""
    path = tmp_path / "header.csv"
    path.write_text("Time [s],Channel 0,Channel 1\n")
    refused: list[BaseException] = []
    real = digital_csv._infer

    def infer(*args):
        try:
            return real(*args)
        except ValueError as e:
            refused.append(e)
            raise

    monkeypatch.setattr(digital_csv, "_infer", infer)
    assert digital_csv.scan_reading(str(path)) == ([0, 0], None)
    assert [str(e) for e in refused] == [f"{path}: no times"]
    assert digital_csv.scan(str(path)) == ([0, 0], 0)
