"""Capture ingestion tests: .sal (ZIP) meta + version handling, and digital CSV.

Synthesises a v0 .sal, a v3 (compressed-internal) .sal, and a digital CSV from
the demo capture and checks each decodes to the same commands/columns. Also
confirms a real Logic 2 .sal in the directory named by SWI3S_REAL_SAL_DIR (skipped when
it is unset) decodes to a clean, strictly-monotonic
transition stream, and that a broken v3 blob raises a clear MalformedSaleaeV3.

Run: python3 -m pytest tests/test_ingest_formats.py
"""
import json
import os
import struct
import tempfile
import zipfile

import numpy as np
import pytest

from swi3s_studio import decode_capture
from swi3s_studio.ingest import digital_csv, saleae_binary, saleae_sal, saleae_v3, transitions

_HEADER = struct.Struct("<8s i i I d d Q")


def _v0_blob(initial: bool, edges_samples, rate) -> bytes:
    times = (np.asarray(edges_samples, dtype=np.float64) / rate)
    head = _HEADER.pack(b"<SALEAE>", 0, 0, int(initial), 0.0,
                        float(times[-1]) if times.size else 0.0, times.size)
    return head + times.astype("<f8").tobytes()


def _v0_blob_begin(initial: bool, edges_samples, rate, begin_time: float) -> bytes:
    """v0 blob for a capture that started at `begin_time` s (negative = pre-trigger).
    Edges are sample indices from capture start, stored as the absolute times
    begin_time + s/rate — how Logic records a pre-trigger capture."""
    times = begin_time + np.asarray(edges_samples, dtype=np.float64) / rate
    head = _HEADER.pack(b"<SALEAE>", 0, 0, int(initial), float(begin_time),
                        float(times[-1]) if times.size else float(begin_time), times.size)
    return head + times.astype("<f8").tobytes()


def _make_sal(path, cap, clk_blob_fn, dat_blob_fn=None):
    """Write a .sal; each blob_fn is blob_fn(initial, edges, rate). The clock and
    data channels may use different encoders (e.g. v3 clock + v0 data)."""
    dat_blob_fn = dat_blob_fn or clk_blob_fn
    rate = cap.sample_rate_hz
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": rate}}},
            "binData": [
                {"type": "Digital", "deviceChannel": 0, "file": "./digital-0.bin"},
                {"type": "Analog",  "deviceChannel": 0, "file": "./analog-0.bin"},
                {"type": "Digital", "deviceChannel": 1, "file": "./digital-1.bin"},
            ]}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", clk_blob_fn(cap.initial_clock, cap.clock_edges, rate))
        z.writestr("digital-1.bin", dat_blob_fn(cap.initial_data, cap.data_edges, rate))


def test_v0_chunked_edge_conversion_matches_whole_array(monkeypatch):
    """A rate reading converts times to uint64 samples in chunks (`timebase._SAMPLE_CHUNK`)
    to avoid multi-GiB float64 temporaries on a big capture. It must be bit-identical to
    the whole-array expression at every chunk boundary."""
    from fractions import Fraction

    from swi3s_studio.ingest import timebase
    rng = np.random.default_rng(1)
    times = np.sort(rng.uniform(0.0, 5.0, 10_000)).astype(np.float64)
    origin = float(times[0])
    rate = 500_000_000
    ref = np.rint((times - origin) * rate).astype(np.uint64)
    reading = timebase.RateReading(rate, "typed", None, None, 0, 0, 0, (), Fraction(origin),
                                   Fraction(1))
    for step in (1, 2, 7, 999, 10_000, 1 << 20):          # spans single- and multi-chunk
        monkeypatch.setattr(timebase, "_SAMPLE_CHUNK", step)
        got = reading.samples(times)
        assert got.dtype == np.uint64
        np.testing.assert_array_equal(got, ref)


def test_sal_v0_roundtrip():
    cap = transitions.demo_capture(16)
    ref = decode_capture(cap)
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo.sal")
        _make_sal(p, cap, _v0_blob)
        info = saleae_sal.read_info(p)
        assert info.sample_rate_hz == cap.sample_rate_hz
        assert info.channels == [0, 1]
        cap2 = saleae_sal.load_capture(p, 0, 1)
        res = decode_capture(cap2)
    assert res.column_count == ref.column_count == 16
    assert [c["command"] for c in res.commands] == [c["command"] for c in ref.commands]


def test_v3_array_roundtrip():
    # Pure encode->decode of the reverse-engineered v3 layout, single-block and
    # multi-chunk (chunk_size splits the run into block 0 + following chunks).
    for init in (False, True):
        for edges in ([], [3], [3, 7, 8, 200, 455], list(range(5, 5000, 7))):
            arr = np.array(edges, dtype=np.uint64)
            for cs in (0, 1, 4, 50):
                blob = saleae_binary.build_channel_v3(init, arr, chunk_size=cs)
                assert saleae_binary.peek_version(blob) == 3
                ch = saleae_v3.read_bytes(blob)
                assert ch.level_at_start == init
                np.testing.assert_array_equal(ch.samples, arr)


def test_v3_zero_run_in_metadata_keeps_initial_state():
    # A zero run in the variable-length metadata (capture timestamp / channel names)
    # must NOT be accepted as a spurious empty first block: that would steal the
    # initial state as 0 (inverting the data line) while the real transitions still
    # decode. The block scan must skip it and find the real first block.
    for init in (True, False):
        blob = saleae_binary.build_channel_v3(init, np.array([3, 7, 20], dtype=np.uint64))
        # Inject a 26-byte all-zero run (a plausible empty-block-shaped header match)
        # right after the 16-byte <SALEAE>/version/type header.
        tampered = blob[:16] + b"\x00" * 26 + blob[16:]
        ch = saleae_v3.read_bytes(tampered, label="clk")
        assert ch.level_at_start is init, (init, ch.level_at_start)
        np.testing.assert_array_equal(ch.samples, [3, 7, 20])
    # A genuinely empty channel (its only block IS empty) still parses.
    for init in (True, False):
        ch = saleae_v3.read_bytes(
            saleae_binary.build_channel_v3(init, np.zeros(0, dtype=np.uint64)))
        assert ch.level_at_start is init and ch.samples.size == 0


def test_sal_v3_multichunk_roundtrip():
    # Encode the demo's clock as a *multi-chunk* v3 blob (the layout Logic uses
    # for long channels) and the data as v0, then decode back through the real
    # pipeline -- exercising the v3 reader's block chain on a real decode.
    cap = transitions.demo_capture(16)
    ref = decode_capture(cap)

    def v3_chunked(initial, edges, rate):
        return saleae_binary.build_channel_v3(initial, edges, chunk_size=4096)

    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo_v3clk.sal")
        _make_sal(p, cap, clk_blob_fn=v3_chunked, dat_blob_fn=_v0_blob)
        cap2 = saleae_sal.load_capture(p, 0, 1)
        np.testing.assert_array_equal(cap2.clock_edges, cap.clock_edges)
        np.testing.assert_array_equal(cap2.data_edges, cap.data_edges)
        res = decode_capture(cap2)
    assert res.column_count == ref.column_count == 16
    assert [c["command"] for c in res.commands] == [c["command"] for c in ref.commands]


def test_sal_mixed_version_pretrigger_alignment():
    # A .sal mixing a v3 clock (samples from capture start) with a v0 data channel
    # (absolute seconds) MUST stay aligned when the capture has a negative pre-trigger
    # begin_time. The v0 channel is rebased on begin_time (capture start == v3 sample 0),
    # NOT on its own first-transition floor — else the two lines skew by the pre-trigger
    # amount.
    cap = transitions.demo_capture(16)
    ref = decode_capture(cap)
    begin = -0.001                        # 1 ms pre-trigger, as Logic 2 records
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "demo_pretrig.sal")
        _make_sal(p, cap,
                  clk_blob_fn=lambda i, e, r: saleae_binary.build_channel_v3(i, e),
                  dat_blob_fn=lambda i, e, r: _v0_blob_begin(i, e, r, begin))
        cap2 = saleae_sal.load_capture(p, 0, 1)
    # Both channels land on the SAME sample timeline despite the pre-trigger offset.
    np.testing.assert_array_equal(cap2.clock_edges, cap.clock_edges)
    np.testing.assert_array_equal(cap2.data_edges, cap.data_edges)
    res = decode_capture(cap2)
    assert res.column_count == ref.column_count == 16
    assert [c["command"] for c in res.commands] == [c["command"] for c in ref.commands]


def test_sal_v3_malformed_clear_error():
    # A v3 channel whose block chain is broken (byte_count overruns the blob): we
    # surface a clear MalformedSaleaeV3 rather than mis-decode or crash.
    blob = bytearray(saleae_binary.build_channel_v3(
        True, np.arange(5, 105, dtype=np.uint64), chunk_size=10))
    # First block header is right after the 16-byte magic/version/type; corrupt its
    # byte_count so no self-consistent chain can tile the blob.
    struct.pack_into("<Q", blob, 16 + struct.calcsize("<QQH"), len(blob))
    try:
        saleae_v3.read_bytes(bytes(blob), label="clk")
        assert False, "expected MalformedSaleaeV3"
    except saleae_binary.MalformedSaleaeV3 as exc:
        assert exc.version == 3 and "Raw data" in str(exc)
        assert isinstance(exc, saleae_binary.UnsupportedSaleaeVersion)


def test_sal_unknown_version_error():
    blob = _HEADER.pack(b"<SALEAE>", 7, 100, 1, 0.0, 1.0, 0) + b"\x00" * 32
    try:
        saleae_v3.read_bytes(blob, label="ch")
        assert False, "expected UnsupportedSaleaeVersion"
    except saleae_binary.UnsupportedSaleaeVersion as exc:
        assert exc.version == 7


def test_digital_csv_unsorted_rows_yield_ascending_edges():
    # A CSV whose rows aren't in time order must still yield ASCENDING edge arrays
    # (the C++ TransitionSampleSource requires it). Clock toggles every sample, so
    # every row is a transition.
    rate = 1_000_000
    clk = {0: 0, 1: 1, 2: 0, 3: 1}          # toggles every sample
    order = [0, 3, 1, 2]                     # deliberately out of time order
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "unsorted.csv")
        with open(p, "w") as f:
            f.write("Time [s], Clock, Data\n")
            for s in order:
                f.write(f"{s/rate:.12g},{clk[s]},0\n")
        cap = digital_csv.load_capture(p, 1, 2, sample_rate_hz=rate)
    assert cap.clock_edges.tolist() == [1, 2, 3], cap.clock_edges.tolist()
    assert cap.clock_edges.tolist() == sorted(cap.clock_edges.tolist())   # ascending
    assert cap.initial_clock is False       # sample 0 level is 0


def test_digital_csv_roundtrip():
    cap = transitions.demo_capture(16)
    ref = decode_capture(cap)
    rate = cap.sample_rate_hz
    # Build a per-sample digital CSV (Time, Clock, Data) from the capture edges.
    last = int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 2
    clk = np.zeros(last, dtype=np.int8)
    dat = np.zeros(last, dtype=np.int8)
    cs, ds = int(cap.initial_clock), int(cap.initial_data)
    ci = di = 0
    ce, de = cap.clock_edges, cap.data_edges
    for s in range(last):
        while ci < ce.size and ce[ci] == s:
            cs ^= 1; ci += 1
        while di < de.size and de[di] == s:
            ds ^= 1; di += 1
        clk[s] = cs; dat[s] = ds
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "cap.csv")
        with open(p, "w") as f:
            f.write("Time [s], Clock, Data\n")
            for s in range(last):
                f.write(f"{s/rate:.12g},{clk[s]},{dat[s]}\n")
        assert digital_csv.read_header(p)[1].strip() == "Clock"
        cap2 = digital_csv.load_capture(p, 1, 2)         # cols: 1=Clock, 2=Data
        res = decode_capture(cap2)
    assert res.column_count == 16
    assert [c["command"] for c in res.commands] == [c["command"] for c in ref.commands]


def test_digital_csv_negative_pretrigger():
    """Logic CSV exports timestamp from a negative pre-trigger origin; the reader
    must rebase to it (a negative time * rate would wrap through the uint64 cast).
    Build the same capture shifted to start well before t=0 and confirm it decodes
    identically with no overflow warning."""
    import warnings
    cap = transitions.demo_capture(16)
    ref = decode_capture(cap)
    rate = cap.sample_rate_hz
    last = int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 2
    clk = np.zeros(last, dtype=np.int8); dat = np.zeros(last, dtype=np.int8)
    cs, ds = int(cap.initial_clock), int(cap.initial_data)
    ci = di = 0
    ce, de = cap.clock_edges, cap.data_edges
    for s in range(last):
        while ci < ce.size and ce[ci] == s:
            cs ^= 1; ci += 1
        while di < de.size and de[di] == s:
            ds ^= 1; di += 1
        clk[s] = cs; dat[s] = ds
    shift = 8.389700564                       # pre-trigger seconds, like a real capture
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "neg.csv")
        with open(p, "w") as f:
            f.write("Time [s], Clock, Data\n")
            for s in range(last):
                f.write(f"{s/rate - shift:.12g},{clk[s]},{dat[s]}\n")
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)   # overflow -> failure
            cap2 = digital_csv.load_capture(p, 1, 2)
        assert np.all(np.diff(cap2.clock_edges) >= 0)         # monotonic, not wrapped
        res = decode_capture(cap2)
    assert res.column_count == 16
    assert [c["command"] for c in res.commands] == [c["command"] for c in ref.commands]


def test_real_sal_if_present():
    """Exercise the .sal files in the directory named by SWI3S_REAL_SAL_DIR (skipped when
    the variable is unset; real captures are never read implicitly). The
    clock channel is typically multi-chunk; assert it decodes to a clean,
    strictly-monotonic transition stream.

    A big capture is expected to be REFUSED rather than loaded whole — est_peak_bytes
    carries the decode transient and the budget is capped absolutely, so a multi-GB file
    raises SalTooLargeError on any machine. The test then loads a window of the same file,
    which proves it decodes and covers the streaming window path on real Logic 2 data.
    """
    import glob
    root = os.environ.get("SWI3S_REAL_SAL_DIR")
    if not root:
        pytest.skip("SWI3S_REAL_SAL_DIR is not set")
    paths = sorted(glob.glob(os.path.join(os.path.expanduser(root), "*.sal")))
    if not paths:
        pytest.skip("no .sal files in SWI3S_REAL_SAL_DIR")
    for p in paths:
        info = saleae_sal.read_info(p)
        assert info.sample_rate_hz > 0 and len(info.channels) >= 1
        name = os.path.basename(p)
        if len(info.channels) < 2:
            print(f"   {name}: {len(info.channels)} digital ch — skipped (need 2)")
            continue
        clk_ch, dat_ch = info.channels[0], info.channels[1]
        try:
            try:
                cap = saleae_sal.load_capture(p, clk_ch, dat_ch)
                how = "whole"
            except saleae_sal.SalTooLargeError as exc:
                # Too big to open whole: the guard refused before allocating, which is the
                # documented behaviour. Prove it decodes through a window instead.
                span = saleae_sal.window_model(p, channels=[clk_ch, dat_ch]).span_samples
                assert span > 0, f"{name}: refused ({exc}) and no block index to window by"
                hi = min(span, int(0.2 * info.sample_rate_hz) or span)
                cap = saleae_sal.load_capture(p, clk_ch, dat_ch, window=(0, hi))
                how = f"window 0-{hi/info.sample_rate_hz:.3f}s (refused whole)"
            assert np.all(np.diff(cap.clock_edges) > 0)      # strictly increasing
            assert np.all(np.diff(cap.data_edges) > 0)
            print(f"   {name}: decoded ({cap.clock_edges.size} clk / "
                  f"{cap.data_edges.size} dat edges, {cap.sample_rate_hz/1e6:g} MHz, {how})")
        except saleae_binary.UnsupportedSaleaeVersion as exc:
            if isinstance(exc, saleae_binary.MalformedSaleaeV3):
                raise
            print(f"   {name}: clean error — {type(exc).__name__}")


def test_digital_csv_auto_clock_and_rate():
    """The forwarded clock toggles every UI, so it has far more transitions than
    the data line — scan must rank it first (this drives the
    auto clock/data pick on CSV load), and must recover the rate."""
    cap = transitions.demo_capture(16)
    rate = cap.sample_rate_hz
    last = int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 2
    clk = np.zeros(last, dtype=np.int8); dat = np.zeros(last, dtype=np.int8)
    cs, ds = int(cap.initial_clock), int(cap.initial_data)
    ci = di = 0
    ce, de = cap.clock_edges, cap.data_edges
    for s in range(last):
        while ci < ce.size and ce[ci] == s:
            cs ^= 1; ci += 1
        while di < de.size and de[di] == s:
            ds ^= 1; di += 1
        clk[s] = cs; dat[s] = ds
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "auto.csv")
        with open(p, "w") as f:
            # Put data in column 1 and clock in column 2 — auto-detect must NOT
            # rely on column order, only on transition counts.
            f.write("Time [s], Data, Clock\n")
            # %.15g so the per-sample timestamp spacing (1/rate ~ 1.3 ns at 786 MHz)
            # survives to kHz precision — a real analyzer CSV carries full/integer
            # timestamps; %.12g rounding alone would drift the rate a few ppm.
            for s in range(last):
                f.write(f"{s/rate:.15g},{dat[s]},{clk[s]}\n")
        counts = digital_csv.scan(p)[0]
        assert len(counts) == 2, counts
        # Clock (column index 1 here) has the most edges.
        assert counts[1] > counts[0], counts
        got = digital_csv.scan(p)[1]
        assert got == rate, (got, rate)


def test_a_v3_delta_code_too_long_for_int64_is_refused():
    """The v3 decode does int64 arithmetic, and 128**9 is exactly 2**63.

    So a code with 10 base-128 digits overflows and 11 wraps right around to 1, where the
    block chain's own `sum == B_end - A_start` check is satisfied by a crafted B_end of 1.
    `saleae_v3.read_bytes` must raise MalformedSaleaeV3 rather than return an empty channel.

    The smallest delta needing ten digits is 2**63 samples (585 years at 500 MS/s), so only
    a corrupt or crafted file reaches this.
    """
    import struct

    import numpy as np

    from swi3s_studio.ingest import saleae_binary as sb

    def code(digits):
        """One v3 code on the wire: MSB byte | 0x40, interiors | 0x80, raw terminal."""
        return bytes([0x40 | digits[0]] + [0x80 | d for d in digits[1:-1]] + [digits[-1]])

    def blob(a, b, payload):
        head = sb.SALEAE_MAGIC + struct.pack("<II", sb.V3_VERSION, sb.V3_TYPE_DIGITAL)
        return head + struct.pack("<QQHQ", a, b, 0, len(payload)) + payload

    # The decoder's boundary: nine digits is the most int64 holds (seven interior bytes).
    for digits, overlong in ((2, False), (5, False), (9, False), (10, True), (11, True)):
        wire = np.frombuffer(code([1] + [0] * (digits - 1)), dtype=np.uint8)
        try:
            saleae_v3.decode_deltas(wire)
        except sb.MalformedSaleaeV3:
            refused = True
        else:
            refused = False
        assert refused is overlong, f"{digits} digits"

    # A crafted file whose 11-digit code wraps to 1.
    crafted = blob(0, 1, code([1] + [0] * 10))          # 11 digits -> wraps to 1
    try:
        channel = saleae_v3.read_bytes(crafted, label="crafted")
    except sb.MalformedSaleaeV3:
        pass                                            # the required outcome
    else:
        raise AssertionError(
            "an 11-digit delta code was accepted, yielding "
            f"{len(channel.samples)} transitions — a silently empty channel")

    # A legal nine-digit delta must still decode: the guard is about the arithmetic's limit,
    # not about long codes being suspicious.
    digits = [1] + [0] * 8
    value = 0
    for d in digits:
        value = value * 128 + d
    value += 1
    ok = saleae_v3.read_bytes(blob(0, value, code(digits)), label="legal")
    assert ok.samples.size == 0, \
        "one delta is the gap to capture end, which is dropped — so no transitions"


# --- Logic 2 version 4 -------------------------------------------------------
# v4 is v3 with the version field bumped and NOTHING else changed; the v3 reader decodes
# both. See saleae_binary._V3_LIKE_VERSIONS.


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize("chunk", [0, 50])
def test_v3_and_v4_blobs_decode_identically(version, chunk):
    """The reader must treat 3 and 4 as one format, whole-blob and windowed.

    Parametrised over the version so the two are asserted to produce the SAME transitions
    from the same input rather than merely each being self-consistent.
    """
    e = np.cumsum(np.random.default_rng(5).integers(1, 300, size=800)).astype(np.uint64)
    blob = saleae_binary.build_channel_v3(False, e, chunk_size=chunk, version=version)
    assert saleae_binary.peek_version(blob) == version, "builder ignored version="

    ch = saleae_v3.read_bytes(blob, label="ch")
    assert np.array_equal(ch.samples, e), f"v{version} whole-blob decode"

    lo, hi = int(e[len(e) // 4]), int(e[3 * len(e) // 4])
    win = saleae_v3.read_bytes(blob, window=(lo, hi), label="ch")
    assert np.array_equal(win.samples, e[(e > lo) & (e < hi)]), \
        f"v{version} windowed decode"
    assert win.level_at_start == bool(int(np.count_nonzero(e <= lo)) & 1), \
        f"v{version} windowed initial level"


@pytest.mark.parametrize("version", [3, 4])
def test_a_v4_sal_loads_and_streams_a_window(tmp_path, version):
    """End to end through load_capture, including the streaming window path.

    The window path has its own version gate (saleae_v3.walk_headers refuses anything outside
    V3_LIKE_VERSIONS before it looks for the chain), and window_model uses it to
    measure the capture. A Logic-2-shaped blob is used so the header-level fast path
    applies: v4 stamps per-block `level` correctly.
    """
    rate = 500_000_000                       # a Logic 2 sample rate
    e = np.cumsum(np.random.default_rng(6).integers(1, 300, size=2000)).astype(np.uint64)
    end = int(e[-1]) + 1000
    kw = dict(sample_rate_hz=rate, unix_ms=1787088006852, frac_ms=0.767,
              capture_end=end, block_deltas=250, version=version)
    path = str(tmp_path / f"v{version}.sal")
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": rate}}},
            "binData": [{"type": "Digital", "file": "digital-0.bin", "deviceChannel": 0},
                        {"type": "Digital", "file": "digital-1.bin", "deviceChannel": 1}]}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", saleae_binary.build_logic2_channel_v3(False, e, **kw))
        z.writestr("digital-1.bin", saleae_binary.build_logic2_channel_v3(False, e + 1, **kw))

    assert saleae_sal.window_model(path, channels=[0, 1]).span_samples == end, \
        f"v{version}: the span walk did not accept the chain"

    cap = saleae_sal.load_capture(path, 0, 1)
    assert np.array_equal(cap.clock_edges.astype(np.int64), e.astype(np.int64))

    lo, hi = int(e[500]), int(e[1500])
    wcap = saleae_sal.load_capture(path, 0, 1, window=(lo, hi))
    exp = e[(e > lo) & (e < hi)].astype(np.int64) - lo
    assert np.array_equal(wcap.clock_edges.astype(np.int64), exp), \
        f"v{version}: windowed load"


def test_the_supported_version_set_is_exactly_three_and_four():
    """The supported v3-like version set is pinned to {3, 4}; v5 is refused.

    Widening the set requires verifying the new version against a v0 export of the same
    capture, and updating this test.
    """
    assert saleae_binary.V3_LIKE_VERSIONS == frozenset({3, 4})
    blob = _HEADER.pack(b"<SALEAE>", 5, 100, 1, 0.0, 1.0, 0) + b"\x00" * 32
    with pytest.raises(saleae_binary.UnsupportedSaleaeVersion) as ei:
        saleae_v3.read_bytes(blob, label="ch")
    assert ei.value.version == 5
    assert "0, 3 and 4" in str(ei.value), \
        "the error must name the versions actually supported, or it misdirects the user"
