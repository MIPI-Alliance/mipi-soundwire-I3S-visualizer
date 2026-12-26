"""The probe behind the Open Capture dialog, and a decode window for every format.

The probe tells the dialog what a file is BEFORE it is decoded (channels and their edge
counts, the sample rate, the length, whether a window is read on its own, roughly what
loading costs), from cheap reads only. Every format is built here from the demo capture
with the writers the suite already has: no real captures (TESTING.md).

Every Session factory takes a `window`, recorded in `source` so a workspace reopens the same slice.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from test_analog_import import _square_wave_codes, _write_synthetic_wfm
from test_vcd import _write_vcd

from swi3s_studio.ingest import probe as probe_mod
from swi3s_studio.ingest import saleae_binary
from swi3s_studio.session import Session

pytestmark = [pytest.mark.gui, pytest.mark.platform]


@pytest.fixture(scope="module")
def demo():
    return Session.from_demo(300, cold_start=True)


def _same_capture(a, b):
    return (np.array_equal(a.clock_edges, b.clock_edges)
            and np.array_equal(a.data_edges, b.data_edges)
            and a.initial_clock == b.initial_clock and a.initial_data == b.initial_data)


def test_sal(demo, tmp_path):
    path = str(tmp_path / "c.sal")
    demo.export_sal(path)
    pr = probe_mod.probe([path])
    cap = demo.capture
    assert pr.kind == "sal" and pr.windowed and not pr.two_file
    assert [c.value for c in pr.channels] == [0, 1]
    assert pr.sample_rate_hz == cap.sample_rate_hz
    assert pr.duration_s == pytest.approx(cap.duration_s, rel=1e-3)
    clk = pr.channels[0]
    assert clk.approx and clk.edges >= cap.clock_edges.size    # an upper bound, as documented
    assert pr.busiest_pair() == (0, 1)
    assert pr.cost_all_bytes and pr.cost_bytes(0, pr.duration_s / 4) < pr.cost_all_bytes


def test_saleae_binary_pair(demo, tmp_path):
    clk, dat = str(tmp_path / "a.bin"), str(tmp_path / "b.bin")
    saleae_binary.write_capture(demo.capture, clk, dat)
    pr = probe_mod.probe([dat, clk])                          # order as the user picked
    cap = demo.capture
    assert pr.kind == "saleae_binary" and pr.two_file and not pr.windowed
    by = {c.value: c.edges for c in pr.channels}
    assert by[clk] == cap.clock_edges.size and by[dat] == cap.data_edges.size
    assert pr.channels[pr.busiest_pair()[0]].value == clk     # the clock is the busier
    # A .bin stores times, not a rate: the probe infers it from the grid the times sit on,
    # which is the capture's own rate, and the pair reloads edge for edge at it.
    loaded = Session.from_saleae_binary(clk, dat, int(pr.sample_rate_hz)).capture
    assert pr.sample_rate_hz == loaded.sample_rate_hz == cap.sample_rate_hz
    assert _same_capture(loaded, cap)
    assert pr.duration_s == pytest.approx(cap.duration_s, rel=1e-2)
    assert pr.cost_bytes(0, 0.001) == pr.cost_all_bytes       # read whole, whatever the window


def test_digital_csv(demo, tmp_path):
    path = str(tmp_path / "c.csv")
    demo.export_csv(path)
    pr = probe_mod.probe([path])
    cap = demo.capture
    assert pr.kind == "digital_csv" and not pr.windowed and len(pr.channels) == 2
    assert pr.channels[0].edges == cap.clock_edges.size and not pr.channels[0].approx
    assert pr.duration_s == pytest.approx(cap.duration_s, rel=1e-3)
    # As for .bin: the capture's own rate, which the loader infers too.
    loaded = Session.from_digital_csv(path, 1, 2).capture
    assert pr.sample_rate_hz == loaded.sample_rate_hz == cap.sample_rate_hz
    assert _same_capture(loaded, cap)


@pytest.mark.parametrize("unit, scale", [("s", 1.0), ("ms", 1e-3), ("us", 1e-6),
                                         ("ns", 1e-9), ("ps", 1e-12)])
def test_a_digital_csv_duration_is_in_seconds_whatever_its_time_unit(tmp_path, unit, scale):
    """The Time column's bracketed unit scales the duration as it scales the loaded
    edges, so the probe's length is the loaded capture's."""
    from swi3s_studio.ingest import digital_csv
    path = tmp_path / "u.csv"
    step = 1e-6 / scale                                  # 1 us per row, in the file's unit
    path.write_text(f"Time [{unit}],Channel 0,Channel 1\n" + "".join(
        f"{i * step:.9g},{i % 2},{(i // 3) % 2}\n" for i in range(2000)))
    pr = probe_mod.probe([str(path)])
    cap = digital_csv.load_capture(str(path), 1, 2)
    assert pr.sample_rate_hz == cap.sample_rate_hz == 1_000_000
    assert pr.duration_s == pytest.approx(1999e-6, rel=1e-6)
    assert pr.duration_s == pytest.approx(cap.duration_s, rel=1e-3)


def test_a_digital_csv_with_a_byte_order_mark_probes_as_one_without(tmp_path):
    body = "Time [s],Channel 0,Channel 1\n" + "".join(
        f"{i * 1e-6:.6f},{i % 2},{(i // 3) % 2}\n" for i in range(500))
    plain, bom = tmp_path / "plain.csv", tmp_path / "bom.csv"
    plain.write_text(body, encoding="utf-8")
    bom.write_text(body, encoding="utf-8-sig")
    a, b = probe_mod.probe([str(plain)]), probe_mod.probe([str(bom)])
    assert [c.label for c in b.channels] == ["Channel 0", "Channel 1"]
    assert (b.kind, b.sample_rate_hz, b.duration_s) == (a.kind, a.sample_rate_hz, a.duration_s)
    assert [c.edges for c in b.channels] == [c.edges for c in a.channels]


def test_vcd(demo, tmp_path):
    path = str(tmp_path / "c.vcd")
    _write_vcd(path, demo.capture, timescale="2ns")
    pr = probe_mod.probe([path])
    cap = demo.capture
    assert pr.kind == "vcd"
    assert [c.label.split(".")[-1] for c in pr.channels] == ["clk", "data"]   # scope-qualified
    assert pr.channels[0].edges == cap.clock_edges.size
    assert pr.sample_rate_hz == pytest.approx(500e6)
    assert pr.duration_s == pytest.approx(cap.duration_s * cap.sample_rate_hz * 2e-9, rel=1e-3)


def test_a_vcd_signal_without_a_change_counts_zero_edges(tmp_path):
    path = tmp_path / "stuck.vcd"
    path.write_text("$timescale 1ns $end\n$scope module t $end\n"
                    "$var wire 1 ! clk $end\n$var wire 1 \" stuck $end\n$upscope $end\n"
                    "$enddefinitions $end\n#0\n0!\n0\"\n#5\n1!\n#10\n0!\n", encoding="ascii")
    pr = probe_mod.probe([str(path)])
    assert {c.label.split(".")[-1]: c.edges for c in pr.channels} == {"clk": 2, "stuck": 0}


def test_wfm_pair(tmp_path):
    a, b = str(tmp_path / "ch1.wfm"), str(tmp_path / "ch2.wfm")
    _write_synthetic_wfm(a, _square_wave_codes(4000, 8), dt=1e-9)
    _write_synthetic_wfm(b, _square_wave_codes(4000, 64), dt=1e-9)
    pr = probe_mod.probe([a, b])
    assert pr.kind == "wfm" and pr.analog and pr.two_file
    assert pr.sample_rate_hz == pytest.approx(1e9)
    assert pr.duration_s == pytest.approx(4000e-9)


def test_analog_csv(tmp_path):
    path = tmp_path / "scope.csv"
    rows = ["Model,SCOPE1", "Sample Interval,1e-09", "TIME,CH1,CH2"]
    rows += [f"{i * 1e-9:.12f},{1.0 if (i // 4) % 2 else 0.0},{1.0 if (i // 32) % 2 else 0.0}"
             for i in range(3000)]
    path.write_text("\n".join(rows) + "\n")
    pr = probe_mod.probe([str(path)])
    assert pr.kind == "analog_csv" and pr.analog
    assert [c.label for c in pr.channels] == ["CH1", "CH2"]
    assert pr.sample_rate_hz == pytest.approx(1e9, rel=1e-3)
    assert pr.duration_s == pytest.approx(2999e-9, rel=1e-3)


@pytest.mark.parametrize("names, match", [
    (["one.wfm"], "BOTH files"),
    (["a.sal", "b.sal"], "one capture"),
    (["x.txt"], "not a capture format"),
    (["a.bin", "b.bin", "c.sal"], "and nothing else"),       # not quietly the .bin pair
    (["a.wfm", "b.bin"], "and nothing else"),
])
def test_a_pick_that_is_not_one_capture_says_so(tmp_path, names, match):
    paths = []
    for n in names:
        (tmp_path / n).write_bytes(b"")
        paths.append(str(tmp_path / n))
    with pytest.raises(ValueError, match=match):
        probe_mod.probe(paths)


def test_a_visualizer_config_csv_is_not_a_capture(tmp_path):
    p = tmp_path / "config.csv"
    p.write_text("AppVersion,1.0\nNumColumns,16\n")
    with pytest.raises(ValueError, match="Visualizer config CSV"):
        probe_mod.probe([str(p)])


def _four_channel_sal(tmp_path):
    """Channels 0 and 1 busy over the first tenth of the capture, 2 and 3 over its last
    tenth only, each ending on the capture's last sample."""
    import json
    import zipfile
    end = 2_000_000
    early = np.arange(10, end // 10, 3, dtype=np.uint64)
    late = np.arange(end - end // 10, end, 5, dtype=np.uint64)
    chans = [np.append(early, end), np.append(early + 1, end), late, late + 1]
    path = tmp_path / "four.sal"
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": 100_000_000}}},
            "binData": [{"type": "Digital", "file": f"digital-{c}.bin", "deviceChannel": c}
                        for c in range(4)]}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        z.writestr("meta.json", json.dumps(meta))
        for c, e in enumerate(chans):
            z.writestr(f"digital-{c}.bin", saleae_binary.build_channel_v3(
                False, e, chunk_size=500, capture_end=end + 1))
    return str(path)


@pytest.mark.gui
def test_each_link_of_a_sal_is_priced_by_its_own_two_channels(tmp_path):
    """The probe prices a Link's window by the loader's model of that Link's channels, not
    by the busiest pair's, and the dialog sums the Links on the page."""
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ingest import saleae_sal
    from swi3s_studio.ui.open_capture_dialog import OpenCaptureDialog
    path = _four_channel_sal(tmp_path)
    pr = probe_mod.probe([path])
    assert set(pr.priced_pair) == {0, 1}
    rate = pr.sample_rate_hz
    late = (0.9 * pr.duration_s, pr.duration_s)
    s0, s1 = int(round(late[0] * rate)), int(round(late[1] * rate)) + 1
    guard = saleae_sal.window_model(path, channels=[2, 3]).peak_bytes(s0, s1)
    assert pr.cost_bytes(*late, channels=(2, 3)) == guard
    assert pr.cost_bytes(*late) == saleae_sal.window_model(path, channels=[0, 1]).peak_bytes(
        s0, s1) < guard
    assert pr.cost_bytes(channels=(2, 3)) < pr.cost_bytes() == pr.cost_all_bytes
    QApplication.instance() or QApplication([])
    dlg = OpenCaptureDialog(pr, [], budget_bytes=10**12)
    dlg._append_row(2, 3)
    pairs = [tuple(pr.channels[i].value for i in r.pair()) for r in dlg.rows()]
    assert sorted(pairs) == [(0, 1), (2, 3)] or sorted(pairs) == [(1, 0), (2, 3)]
    assert dlg._cost(*late) == sum(pr.cost_bytes(*late, channels=p) for p in pairs)


def test_a_legacy_visualizer_config_csv_is_not_a_capture(tmp_path):
    """A v1.73/v1.74 config has none of the register-style rows; its own field names mark it."""
    from test_compare import _OLD_CSV
    p = tmp_path / "old.csv"
    p.write_text(_OLD_CSV)
    with pytest.raises(ValueError, match="Visualizer config CSV"):
        probe_mod.probe([str(p)])


def test_looks_like_config_reads_the_first_field_of_each_row():
    from swi3s_studio.ingest.visualizer_csv import looks_like_config
    for lines in (["AppVersion,3.0\n"], ["NumColumns_REG,0,16\n"], ["Columns per Row (2-32),8\n"],
                  ['"Data Port Name",A,B\n'], ["Save file using excess one,True\n"]):
        assert looks_like_config(lines), lines
    for lines in (["Time,D0_REG,D1\n", "0,0,1\n"], ["TIME,CH1\n"], []):
        assert not looks_like_config(lines), lines


# ---- a window, in every format -------------------------------------------------------------

def _files(demo, tmp_path):
    sal = str(tmp_path / "w.sal")
    demo.export_sal(sal)
    csv = str(tmp_path / "w.csv")
    demo.export_csv(csv)
    vcd = str(tmp_path / "w.vcd")
    _write_vcd(vcd, demo.capture, timescale="2ns")
    b0, b1 = str(tmp_path / "w0.bin"), str(tmp_path / "w1.bin")
    saleae_binary.write_capture(demo.capture, b0, b1)
    rate = demo.capture.sample_rate_hz
    return {
        "sal": lambda w: Session.from_sal(sal, 0, 1, window=w),
        "digital_csv": lambda w: Session.from_digital_csv(csv, 1, 2, window=w),
        "vcd": lambda w: Session.from_vcd(vcd, "!", "%", window=w),
        "saleae_binary": lambda w: Session.from_saleae_binary(b0, b1, rate, window=w),
    }


@pytest.mark.parametrize("kind", ["sal", "digital_csv", "vcd", "saleae_binary"])
def test_every_format_decodes_a_window_and_reopens_it(demo, tmp_path, kind):
    make = _files(demo, tmp_path)[kind]
    whole = make(None)
    last = int(whole.capture.duration_s * whole.capture.sample_rate_hz)
    win = (last // 3, 2 * last // 3)
    part = make(win)
    assert part.source["window"] == list(win)
    assert _same_capture(part.capture, whole.capture.subcapture(*win))
    again = Session.from_source(part.source)                 # as a workspace reopens it
    assert _same_capture(again.capture, part.capture)


# ---- the pair offered ------------------------------------------------------------------

def _counts(*edges):
    return probe_mod.CaptureProbe("sal", ["/x.sal"], "x",
                                  [probe_mod.ProbedChannel(i, f"Ch {i}", e)
                                   for i, e in enumerate(edges)])


def test_two_links_at_different_clock_rates_pair_by_their_wiring():
    # Link 2's clock runs at twice Link 1's: no ratio of counts separates Link 1's clock
    # from a data line, but the adjacent pairs read as Links (each busier than any quiet).
    pr = _counts(162_979, 48_237, 326_444, 68_712)          # the two-Link fixture's counts
    assert pr.busiest_pair() == (0, 1)
    assert pr.busiest_pair(among=[2, 3]) == (2, 3)
    assert _counts(48_237, 162_979).busiest_pair() == (1, 0)   # data wired first


def test_clocks_wired_side_by_side_fall_back_to_the_counts():
    # CLK1, CLK2, D1, D2: the adjacent pairs are not Links (two clocks, two quiet lines).
    pr = _counts(400, 400, 8, 5)
    clock, data = pr.busiest_pair()
    assert pr.channels[clock].edges == 400 and pr.channels[data].edges in (8, 5)


def test_a_window_in_seconds_takes_the_nearest_samples_and_keeps_its_last():
    # A .wfm's rate is 1/dt, here 999999999.9999999 Hz: truncating 1 µs would give 999.
    rate = 1 / 1e-9
    assert Session.window_samples((0.0, 1e-6), rate) == (0, 1001)
    assert Session.window_samples((2.5e-7, 5e-7), 1e9) == (250, 501)
    # The edge AT the window's end is in it (Capture.subcapture's range is half-open).
    from swi3s_studio.ingest.capture import Capture
    cap = Capture(clock_edges=np.array([100, 200, 300], dtype=np.uint64),
                  data_edges=np.array([150], dtype=np.uint64),
                  initial_clock=False, initial_data=False, sample_rate_hz=1_000_000, source="test")
    part = cap.subcapture(*Session.window_samples((50e-6, 300e-6), 1e6))
    assert part.clock_edges.tolist() == [50, 150, 250]


# ---- a probe is bounded, and runs off the GUI thread -----------------------------------------

def test_a_csv_scan_counts_the_same_in_any_batch_size(demo, tmp_path, monkeypatch):
    from swi3s_studio.ingest import digital_csv
    path = str(tmp_path / "c.csv")
    demo.export_csv(path)
    whole = digital_csv.scan(path)
    for chunk in (7, 1000, 4096):                        # transitions across every seam
        monkeypatch.setattr(digital_csv, "_SCAN_CHUNK", chunk)
        assert digital_csv.scan(path) == whole
    cap = Session.from_digital_csv(path, 1, 2).capture
    assert whole[0] == [cap.clock_edges.size, cap.data_edges.size]
    assert digital_csv.scan(path, max_rows=10)[0] != whole[0]   # a prefix, as documented


def test_the_window_probes_off_the_gui_thread_behind_a_busy_dialog(monkeypatch, tmp_path):
    import threading
    import time

    from PySide6.QtWidgets import QApplication, QProgressDialog

    from swi3s_studio.ui.main_window import MainWindow
    QApplication.instance() or QApplication([])
    win = MainWindow()
    monkeypatch.setattr(MainWindow, "_event_loop_live", True)
    seen = {}

    def slow(paths):
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        time.sleep(0.6)
        return "probed"
    monkeypatch.setattr(probe_mod, "probe", slow)
    shown = []
    real_show = QProgressDialog.show
    monkeypatch.setattr(QProgressDialog, "show", lambda d: (shown.append(d.labelText()),
                                                            real_show(d)))
    assert win._probe_files([str(tmp_path / "big.csv")]) == "probed"
    assert seen["thread"] and shown and "big.csv" in shown[0]

    def broken(paths):
        raise ValueError("not a capture")
    monkeypatch.setattr(probe_mod, "probe", broken)
    with pytest.raises(ValueError, match="not a capture"):
        win._probe_files([str(tmp_path / "x.csv")])


def test_a_csv_scan_reads_the_same_rate_across_a_batch_seam(tmp_path, monkeypatch):
    """The scan reads the rate from the set of times, so a batch seam between the two rows
    a nanosecond apart changes nothing: the counts and the rate are the unbatched scan's,
    and the rate is the loader's."""
    from swi3s_studio.ingest import digital_csv
    path = tmp_path / "seam.csv"
    # printed to the picosecond, so the 1 ns step between the last two rows is resolved
    rows = ["Time [s],CLK,DAT", "0.000000000000,0,0", "0.000001000000,1,0",
            "0.000002000000,0,1", "0.000002001000,1,1"]
    path.write_text("\n".join(rows) + "\n")
    whole = digital_csv.scan(str(path))
    monkeypatch.setattr(digital_csv, "_SCAN_CHUNK", 3)   # the 1 ns step spans two batches
    assert digital_csv.scan(str(path)) == whole
    assert whole[0] == [3, 1]
    assert whole[1] == digital_csv.load_capture(str(path), 1, 2).sample_rate_hz



def test_a_csv_header_ending_in_a_comma_counts_what_the_loader_reads(tmp_path):
    from swi3s_studio.ingest import digital_csv
    path = tmp_path / "trail.csv"
    lines = ["Time [s],Channel 0,Channel 1,"]
    lines += [f"{i * 2e-9:.9f},{i % 2},{(i // 3) % 2}" for i in range(2_000)]
    path.write_text("\n".join(lines) + "\n")
    cap = digital_csv.load_capture(str(path), 1, 2)
    assert digital_csv.scan(str(path)) == ([cap.clock_edges.size, cap.data_edges.size],
                                           cap.sample_rate_hz)
    pr = probe_mod.probe([str(path)])
    assert [c.label for c in pr.channels] == ["Channel 0", "Channel 1"]
    assert [c.edges for c in pr.channels] == [cap.clock_edges.size, cap.data_edges.size]
    assert pr.sample_rate_hz == cap.sample_rate_hz and pr.busiest_pair() == (0, 1)


def _volts_csv(path, rows, header="Time [s],Channel 0,Channel 1", preamble=()):
    with open(path, "w") as f:
        f.writelines(ln + "\n" for ln in preamble)
        f.write(header + "\n")
        f.writelines(f"{i * 1e-9:.9e},{0.5 + (i % 4) * 0.3:.4f},{0.1 * (i % 7):.4f}\n"
                     for i in range(rows))


def test_an_analog_csv_without_a_time_header_is_refused_from_its_preamble(tmp_path):
    import tracemalloc

    from swi3s_studio.ingest import analog_csv
    path = str(tmp_path / "volts.csv")
    _volts_csv(path, 300_000)                         # about 11 MB
    assert analog_csv.is_analog_csv(path)
    calls = [lambda: probe_mod.probe([path]), lambda: analog_csv.channel_names(path),
             lambda: analog_csv.read_analog_csv(path),
             lambda: analog_csv.read_analog_csv(path, max_bytes=0)]
    for call in calls:
        tracemalloc.start()
        try:
            with pytest.raises(ValueError, match="no TIME header"):
                call()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 4 << 20, f"{peak / 1e6:.1f} MB read to refuse it"
    assert analog_csv.sample_interval(path) is None
    # A preamble longer than any scope's, with no header row, is refused too.
    _volts_csv(path, 10, header="Note,x",
               preamble=[f"Key {i},v" for i in range(analog_csv._PREAMBLE_MAX_ROWS + 5)])
    with pytest.raises(ValueError, match="no TIME header"):
        analog_csv.channel_names(path)
    _volts_csv(path, 10, header="TIME,CH1,CH2", preamble=["Sample Interval,1e-09", ""])
    assert analog_csv.channel_names(path) == ["CH1", "CH2"]
    assert analog_csv.sample_interval(path) == 1e-9
    pr = probe_mod.probe([path])
    assert pr.kind == "analog_csv" and pr.sample_rate_hz == pytest.approx(1e9)


def test_a_capture_with_a_channel_named_like_a_register_is_a_capture(tmp_path):
    path = tmp_path / "c.csv"
    path.write_text("Time [s],CLK_REG,DATA\n0.0,0,0\n1e-6,1,0\n2e-6,0,1\n3e-6,1,1\n")
    pr = probe_mod.probe([str(path)])
    assert pr.kind == "digital_csv" and [c.label for c in pr.channels] == ["CLK_REG", "DATA"]


def test_an_odd_channel_out_means_the_file_is_not_wired_in_pairs():
    # TRIG, CLK, DATA: pairing 0/1 would offer the trigger as data.
    pr = _counts(4, 20_000, 3_000)
    assert pr.busiest_pair() == (1, 2)
    assert _counts(9_000, 900, 8_800, 700, 5).busiest_pair() in ((0, 1),)


@pytest.mark.parametrize("content", [
    b"",
    b"x" * 300_000,
    b"a," * 100_000 + b"\n1,2\n",
    b",".join(b"c%d" % i for i in range(2000)) + b"\n",
    b"\xff\xfe\x00\x01" * 100,
], ids=["empty", "one_long_line", "a_wide_first_row", "2000_names", "binary"])
def test_a_csv_that_is_not_a_capture_is_refused_with_a_message_not_offered_as_channels(
        tmp_path, content):
    """An empty, over-long, over-wide or non-text first row raises ValueError naming the
    file (the dialog shows it); a bare csv.Error never escapes the probe."""
    p = tmp_path / "x.csv"
    p.write_bytes(content)
    with pytest.raises(ValueError, match=r"x\.csv"):
        probe_mod.probe([str(p)])


def test_a_sal_probe_names_the_v0_end_times_in_the_order_its_load_names_them(tmp_path):
    """A v0 .sal whose busier channel is the second: the probe's note on the channels' end
    times names the pair as a load of that pair does, the clock (the busier) first."""
    import json
    import zipfile

    import numpy as np

    from swi3s_studio import import_notes
    from swi3s_studio.ingest import probe, saleae_binary, saleae_sal

    def v0(times, end):
        t = np.asarray(times, dtype="<f8")
        return saleae_binary.V0_HEADER.pack(b"<SALEAE>", 0, 0, 0, 0.0, end,
                                            t.size) + t.tobytes()

    rate = 1_000_000
    quiet = np.arange(1, 40, 7) / rate
    busy = np.arange(1, 200) / rate
    path = tmp_path / "ends.sal"
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": rate}}},
            "binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(2)]}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", v0(quiet, 1e-3))
        z.writestr("digital-1.bin", v0(busy, 5e-3))
    pr = probe.probe([str(path)])
    ci, di = pr.busiest_pair()
    clock, data = pr.channels[ci].value, pr.channels[di].value
    assert (clock, data) == (1, 0)
    with import_notes.collect() as notes:
        saleae_sal.load_capture(str(path), clock, data, max_bytes=0)
    loaded = [n.message for n in notes if "end" in n.message and "digital ch" in n.message]
    probed = [n for n in pr.notes if "end" in n and "digital ch0" in n and "digital ch1" in n]
    assert loaded and probed == loaded, (probed, loaded)


def test_a_csv_probe_says_what_it_cannot_read(tmp_path, monkeypatch):
    """A digital CSV whose rows cannot be scanned, or whose last Time cell is no number, opens
    in the dialog with a note naming what was not read."""
    from swi3s_studio.ingest import digital_csv, probe
    good = tmp_path / "good.csv"
    good.write_text("Time [s],A,B\n0.0,0,1\n1e-6,1,0\n")

    def fails(path):
        raise ValueError(f"{path}: not a text CSV")
    with monkeypatch.context() as m:
        m.setattr(digital_csv, "scan_reading", fails)
        pr = probe.probe([str(good)])
    assert any(n.startswith("the transitions and the sample rate cannot be read")
               for n in pr.notes), pr.notes
    bad_last = tmp_path / "last.csv"
    bad_last.write_text("Time [s],A,B\n0.0,0,1\n1e-6,1,0\nend,1,1\n")
    pr = probe.probe([str(bad_last)])
    assert pr.duration_s is None
    assert any(n.startswith("the length cannot be read from the first and last rows")
               for n in pr.notes), pr.notes


def test_probe_of_no_file_is_refused():
    with pytest.raises(ValueError, match="no file chosen"):
        probe_mod.probe([])
