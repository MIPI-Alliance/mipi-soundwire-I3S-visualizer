"""Each refusal and handler of the .sal, .bin, .wfm and VCD readers and writers is reached by a
generated input: the v3 header checks and the decode's block checks, the v0 and v3 builders'
argument checks, the v0 and .wfm header checks, the probe's handlers, the export's rate
check, a subcapture's bounds and the digital CSV loader's last refusals. Every file is built in
the test.
"""
import io
import struct
import zipfile
import zlib
from pathlib import Path

import numpy as np
import pytest
from test_analog_import import _write_synthetic_wfm

from swi3s_studio.ingest import probe, sal_export, saleae_binary, saleae_sal, saleae_v3, vcd, wfm
from swi3s_studio.ingest.capture import Capture

H = struct.Struct("<QQHQ")
V3 = b"<SALEAE>" + struct.pack("<II", 3, 100)


def v3_blob(blocks) -> bytes:
    """A minimal v3 blob of `blocks`, each (A_start, B_end, level, run bytes)."""
    return V3 + b"".join(H.pack(a, b, lvl, len(run)) + run for a, b, lvl, run in blocks)


class Breaking:
    """A zip member's stream that raises zlib.error once `after` bytes have been read."""

    def __init__(self, data: bytes, after: int) -> None:
        self.f, self.after = io.BytesIO(data), after

    def read(self, n):
        if self.f.tell() + n > self.after:
            raise zlib.error("Error -3 while decompressing data")
        return self.f.read(n)

    def seek(self, pos):
        self.f.seek(pos)


@pytest.mark.parametrize("head, match", [(b"<NOTSAL>" + bytes(40), "bad identifier"),
                                         (b"<SALEAE>" + struct.pack("<II", 3, 103)
                                          + bytes(40), "not a digital channel")])
def test_a_v3_blob_that_is_not_a_digital_one_is_refused(head, match):
    with pytest.raises(ValueError, match=match):
        saleae_v3.walk_headers(saleae_v3.BytesSource(head))


def test_a_stream_that_fails_inside_the_first_kilobytes_gives_the_chain_it_read():
    runs = [bytes([0]) * 5000, bytes([0]) * 5000]
    blob = v3_blob([(0, 5000, 0, runs[0]), (5000, 10000, 1, runs[1])])
    chain = saleae_v3.walk_headers(saleae_v3.StreamSource(Breaking(blob, 4500), len(blob)))
    assert chain.blocks == 1 and chain.unreadable is not None
    assert "cannot be read" in chain.unreadable[1]


def test_a_stream_that_fails_in_the_last_run_of_a_tiling_chain_is_known_to_the_walk():
    """Every header is read before the stream fails in the last block's run: the chain
    tiles, and its `unreadable` names the last block's start."""
    runs = [bytes([0]) * 5000, bytes([0]) * 5000]
    blob = v3_blob([(0, 5000, 0, runs[0]), (5000, 10000, 1, runs[1])])
    chain = saleae_v3.walk_headers(saleae_v3.StreamSource(Breaking(blob, len(blob) - 100),
                                                          len(blob)))
    assert chain.blocks == 2 and chain.unreadable is not None
    assert chain.unreadable[0] == 5000 and "cannot be read" in chain.unreadable[1]


def test_a_stream_shorter_than_its_chain_ends_inside_a_header():
    blob = v3_blob([(0, 5, 0, bytes([4])), (5, 9, 1, bytes([3]))])
    chain = saleae_v3.walk_headers(saleae_v3.BytesSource(blob))
    with pytest.raises(EOFError, match="inside a block header"):
        list(saleae_v3.blocks(saleae_v3.BytesSource(blob[:40]), chain))


@pytest.mark.parametrize("blocks, match", [
    ([(0, 1 << 63, 0, bytes([0]))], "its end sample .* passes 2\\*\\*63"),
    ([(0, 5, 0, bytes([4, 4]))], "it decodes past its header's end sample"),
])
def test_a_block_the_decode_refuses_names_its_block(blocks, match):
    with pytest.raises(saleae_binary.MalformedSaleaeV3, match="block 0 at sample 0: " + match):
        saleae_v3.read_bytes(v3_blob(blocks))


def test_a_run_that_ends_early_is_refused():
    blob = v3_blob([(0, 5, 0, bytes([4]))])
    chain = saleae_v3.walk_headers(saleae_v3.BytesSource(blob))
    with pytest.raises(saleae_binary.MalformedSaleaeV3, match="the delta run ends early"):
        saleae_v3.decode(saleae_v3.BytesSource(blob[:-1] + b""), chain=chain)


def test_a_chunk_holding_no_whole_code_is_refused(monkeypatch):
    monkeypatch.setattr(saleae_v3, "STREAM_CHUNK", 16)
    run = bytes([0x41]) + bytes([0x80]) * 40 + bytes([0])
    with pytest.raises(saleae_binary.MalformedSaleaeV3, match="too long for int64"):
        saleae_v3.read_bytes(v3_blob([(0, 10, 0, run)]))


def test_a_stream_that_fails_inside_a_whole_read_is_refused_naming_the_block():
    blob = v3_blob([(0, 5, 0, bytes([4])), (5, 9, 1, bytes([3]))])
    chain = saleae_v3.walk_headers(saleae_v3.BytesSource(blob))
    with pytest.raises(saleae_binary.MalformedSaleaeV3,
                       match="block 1 at sample 5: the archive member cannot be read"):
        saleae_v3.decode(saleae_v3.StreamSource(Breaking(blob, len(blob) - 2), len(blob)),
                         chain=chain)


@pytest.mark.parametrize("build, edges, kw, match", [
    (saleae_binary.build_channel_v3, [5, 5], {}, "strictly increasing"),
    (saleae_binary.build_channel_v3, [5, 9], {"capture_end": 9}, "past the last transition"),
    (saleae_binary.build_logic2_channel_v3, [1 << 63], {"capture_end": 1}, ">= 0"),
    (saleae_binary.build_logic2_channel_v3, [5, 9], {"capture_end": 9},
     "past the last transition"),
])
def test_a_v3_builder_refuses_edges_it_cannot_write(build, edges, kw, match):
    if build is saleae_binary.build_logic2_channel_v3:
        kw = dict(kw, sample_rate_hz=1e6, unix_ms=1, frac_ms=0.5)
    with pytest.raises(ValueError, match=match):
        build(False, np.array(edges, dtype=np.uint64), **kw)


@pytest.mark.parametrize("fields, match", [((0, 3, 0, 0.0, 1.0, 0), "not a digital channel"),
                                           ((0, 0, 0, float("nan"), 1.0, 0),
                                            "the header's begin time is nan")])
def test_a_v0_header_it_cannot_read_is_refused(fields, match):
    head = saleae_binary.V0_HEADER.pack(b"<SALEAE>", *fields)
    with pytest.raises(ValueError, match=match):
        saleae_binary.read_header(head, "c.bin")


def test_the_probe_of_a_pair_with_a_file_that_is_not_version_0_reads_no_rate(tmp_path):
    from swi3s_studio.ingest import probe
    paths = []
    for name in ("a.bin", "b.bin"):
        p = tmp_path / name
        p.write_bytes(v3_blob([(0, 5, 0, bytes([4]))]))
        paths.append(str(p))
    pr = probe._probe_bin(paths)
    assert pr.sample_rate_hz is None
    assert any("the sample rate cannot be read" in n for n in pr.notes), pr.notes


def test_a_sal_member_of_another_version_is_refused_naming_it(tmp_path):
    path = tmp_path / "v7.sal"
    blob = b"<SALEAE>" + struct.pack("<II", 7, 0) + bytes(40)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", '{"data": {"legacySettings": {"sampleRate": {"digital": 1000}}}}')
        z.writestr("digital-0.bin", blob)
        z.writestr("digital-1.bin", blob)
    with pytest.raises(saleae_binary.UnsupportedSaleaeVersion, match="version 7"):
        saleae_sal.load_capture(str(path), 0, 1, max_bytes=0)


def test_a_native_allocation_failure_is_a_memory_error(tmp_path):
    p = tmp_path / "t.vcd"
    p.write_text("$enddefinitions $end\n#0\n", encoding="utf-8")

    class Scanner:
        def feed(self, _chunk):
            return True

        def error(self):
            return ("oom",)
    with pytest.raises(MemoryError, match="out of memory reading the value changes"):
        vcd._native_read(str(p), Scanner())


def _wfm(tmp_path, edit=None, size=None):
    p = str(tmp_path / "w.wfm")
    _write_synthetic_wfm(p, np.zeros(64, dtype="<i2"))
    buf = bytearray(Path(p).read_bytes()) if edit or size else None
    if buf is not None:
        if edit:
            edit(buf)
        with open(p, "wb") as f:
            f.write(buf[:size] if size else buf)
    return p


@pytest.mark.parametrize("edit, size, error, match", [
    (None, 0x200, ValueError, "too short for a .wfm header"),
    (lambda b: b.__setitem__(slice(2, 10), b":WFM#002"), None, NotImplementedError,
     "version 2 is not supported"),
    (lambda b: struct.pack_into("<i", b, 0x07A, 3), None, NotImplementedError, "data_type 3"),
    (lambda b: struct.pack_into("<i", b, 0x0F0, 99), None, NotImplementedError,
     "v_format code 99"),
    (lambda b: struct.pack_into("<i", b, 0x0F0, 1), None, ValueError,
     "doesn't match v_format"),
    (lambda b: struct.pack_into("<I", b, 0x33A, 0), None, ValueError,
     "empty or malformed curve"),
])
def test_a_wfm_header_it_cannot_read_is_refused(tmp_path, edit, size, error, match):
    p = _wfm(tmp_path, edit, size)
    with pytest.raises(error, match=match):
        wfm.read_wfm(p, max_bytes=0)


def test_a_wfm_curve_shorter_on_reading_than_on_stat_is_refused(tmp_path, monkeypatch):
    p = _wfm(tmp_path)
    monkeypatch.setattr(wfm, "_held_points", lambda *a: 1 << 20)
    with open(p, "r+b") as f:
        f.truncate(0x346 + 10)
    with pytest.raises(ValueError, match="truncated curve"):
        wfm.read_wfm(p, max_bytes=0)


def test_the_sal_probe_names_what_it_cannot_estimate(tmp_path, monkeypatch):
    path = str(tmp_path / "c.sal")
    sal_export.export_sal(Capture(np.array([5, 9], dtype=np.uint64),
                                  np.array([7], dtype=np.uint64), False, False, 1000, source="test"), path)

    def refuse(*_a, **_k):
        raise ValueError("c.sal: cannot read as a .sal capture")
    monkeypatch.setattr(saleae_sal, "estimate_cost", refuse)
    monkeypatch.setattr(saleae_sal, "window_model", refuse)
    pr = probe.probe([path])
    assert pr.cost_all_bytes is None and pr.duration_s is None
    assert any("cannot be estimated" in n for n in pr.notes)
    assert any("length and windows cannot be read" in n for n in pr.notes)


def test_the_bin_probe_names_a_file_it_cannot_read_and_goes_on(tmp_path, monkeypatch):
    good, bad = tmp_path / "a.bin", tmp_path / "b.bin"
    saleae_binary.write_channel(str(good), False, np.array([1e-3, 2e-3]))
    bad.write_bytes(v3_blob([(0, 5, 0, bytes([4]))]))

    def gone(*_a):
        raise FileNotFoundError(2, "No such file", str(bad))
    monkeypatch.setattr(saleae_binary, "predict_peak_bytes", gone)
    pr = probe.probe([str(good), str(bad)])
    assert any(n.startswith("b.bin: ") for n in pr.notes), pr.notes
    assert pr.duration_s == pytest.approx(2e-3) and pr.cost_all_bytes is None


def test_a_capture_with_no_rate_is_not_exported(tmp_path):
    cap = Capture(np.array([5], dtype=np.uint64), np.array([7], dtype=np.uint64), False, False,
                  0, source="test")
    with pytest.raises(ValueError, match="sample_rate_hz must be > 0"):
        sal_export.export_sal(cap, str(tmp_path / "c.sal"))


# ---- the capture and digital CSV refusals ---------------------------------------------------


@pytest.mark.parametrize("start, end", [(5, 5), (10, 3), (-4, 0)])
def test_a_subcapture_whose_end_is_not_past_its_start_is_refused(start, end):
    cap = Capture(np.array([2, 8], dtype=np.uint64), np.array([4], dtype=np.uint64),
                  False, False, 1_000, source="s")
    with pytest.raises(ValueError, match=r"subcapture: end_sample .* must be past start"):
        cap.subcapture(start, end)


def _digital_csv(path, times):
    lines = ["Time [s],CLK,DATA"] + [f"{t:.9f},{i % 2},{(i // 3) % 2}"
                                     for i, t in enumerate(times)]
    Path(path).write_text("\n".join(lines) + "\n")
    return str(path)


def test_an_unsorted_csv_over_the_budget_of_its_second_read_is_refused(tmp_path):
    """Rows out of time order are read again, unsorted, and priced again first: a budget the
    ascending read fits and the unsorted read does not is refused before the second read."""
    from swi3s_studio.ingest import digital_csv
    times = np.arange(4_000) * 1e-6
    times[[100, 101]] = times[[101, 100]]
    path = _digital_csv(tmp_path / "u.csv", times)
    sample = Path(path).read_bytes()[:64 << 10]
    rows = digital_csv.predict_rows(path, sample)
    ascending = digital_csv.predict_peak_bytes(rows, 3, sample)
    assert digital_csv.predict_peak_bytes(rows, 3, sample, ascending=False) > ascending
    with pytest.raises(digital_csv.CsvTooLargeError):
        digital_csv.load_capture(path, 1, 2, max_bytes=ascending)


def test_a_csv_with_one_numeric_row_is_refused(tmp_path):
    from swi3s_studio.ingest import digital_csv
    path = _digital_csv(tmp_path / "one.csv", [0.0])
    with pytest.raises(ValueError, match=r"one\.csv: not enough numeric rows"):
        digital_csv.load_capture(path, 1, 2, sample_rate_hz=1_000_000, max_bytes=0)


@pytest.mark.parametrize("edges", [np.array([[1, 2], [3, 4]], dtype=np.uint64),
                                   np.zeros((0, 2), dtype=np.uint64),
                                   np.array([[5]], dtype=np.int64),
                                   np.uint64(7), [[1, 2]]],
                         ids=["2x2", "0x2", "1x1", "scalar", "nested list"])
@pytest.mark.parametrize("line", ["clock", "data"])
def test_an_edge_array_that_is_not_one_dimensional_is_refused_naming_the_source(edges, line):
    one = np.array([3], dtype=np.uint64)
    clk, dat = (edges, one) if line == "clock" else (one, edges)
    with pytest.raises(ValueError, match=f"src: {line}_edges is a .*-dimensional array"):
        Capture(clk, dat, False, False, 1_000, source="src")
