"""The container headers' family: one parse of a version-0 <SALEAE> header for the .bin pair,
the .sal v0 member (whole and windowed) and the probe, and one parse of a .wfm header for
read_header and read_wfm.

Every file is built in the test from the header layouts (`saleae_binary.V0_HEADER`, the
.wfm offsets of `test_analog_import._write_synthetic_wfm`).
"""
import json
import struct
import zipfile
from pathlib import Path

import numpy as np
import pytest
from test_analog_import import _write_synthetic_wfm

from swi3s_studio import import_notes
from swi3s_studio.ingest import analog, probe, saleae_binary, saleae_sal, wfm

RATE = 1_000_000
# 50 clock transitions 1 us apart from 10 us, and 20 data transitions 2 us apart from 11 us.
CLK_T = 10e-6 + np.arange(50) * 1e-6
DAT_T = 11e-6 + np.arange(20) * 2e-6


def v0_blob(times, *, initial=0, begin=0.0, end=None) -> bytes:
    """A version-0 digital blob of `times` (s) whose header holds the given fields; `end`
    defaults to the last time."""
    t = np.asarray(times, dtype="<f8")
    end = float(t[-1]) if end is None else end
    return saleae_binary.V0_HEADER.pack(b"<SALEAE>", 0, 0, initial, begin, end,
                                        t.size) + t.tobytes()


def bin_pair(tmp_path, clk: bytes, dat: bytes):
    c, d = tmp_path / "clk.bin", tmp_path / "dat.bin"
    c.write_bytes(clk)
    d.write_bytes(dat)
    return str(c), str(d)


def v0_sal(tmp_path, clk: bytes, dat: bytes, *more: bytes) -> str:
    """A .sal of the channels `clk`, `dat` and `more`, numbered from 0."""
    blobs = (clk, dat) + more
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": RATE}}},
            "binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(len(blobs))]}
    path = tmp_path / "v0.sal"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(meta))
        for i, blob in enumerate(blobs):
            z.writestr(f"digital-{i}.bin", blob)
    return str(path)


READERS = ("bin", "sal", "sal_window")


def load(tmp_path, reader: str, clk: bytes, dat: bytes):
    """``(Capture, import warning texts)`` of the pair read by `reader`."""
    with import_notes.collect() as notes:
        if reader == "bin":
            cap = saleae_binary.load_capture(*bin_pair(tmp_path, clk, dat), RATE)
        else:
            window = (0, 10_000) if reader == "sal_window" else None
            cap = saleae_sal.load_capture(v0_sal(tmp_path, clk, dat), 0, 1, window=window)
    return cap, [n.message for n in notes]


def has(notes, *words) -> bool:
    return any(all(w in n for w in words) for n in notes)


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("line", ["clock", "data"])
@pytest.mark.parametrize("initial", [2, 256, 2 ** 31 - 1, 0xFFFFFFFF])
def test_v0_initial_state(tmp_path, reader, line, initial):
    """An initial-state field other than 0 or 1 is read as its bit 0, with a note."""
    fields = {"clock": dict(initial=0), "data": dict(initial=0)}
    fields[line]["initial"] = initial
    cap, notes = load(tmp_path, reader, v0_blob(CLK_T, **fields["clock"]),
                      v0_blob(DAT_T, **fields["data"]))
    level = cap.initial_clock if line == "clock" else cap.initial_data
    assert level is bool(initial & 1)
    assert has(notes, f"initial state reads {initial:,}", "not 0 or 1"), notes


BAD_ENDS = {"before_begin": -1e-3, "nan": float("nan"), "+inf": float("inf"),
            "-inf": float("-inf")}


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("end", list(BAD_ENDS), ids=list(BAD_ENDS))
def test_v0_bounds(tmp_path, reader, end):
    """An end time that is not finite or lies before the begin time is noted and is no
    bound; the probe's duration is finite and is the loader's span."""
    clk, dat = v0_blob(CLK_T, end=BAD_ENDS[end]), v0_blob(DAT_T)
    cap, notes = load(tmp_path, reader, clk, dat)
    assert has(notes, "end time", "not used as the capture's end"), notes
    assert not has(notes, "past the end time"), notes
    pr = probe.probe(list(bin_pair(tmp_path, clk, dat)))
    assert pr.duration_s is not None and np.isfinite(pr.duration_s)
    assert pr.duration_s == pytest.approx(cap.duration_s, abs=1.0 / RATE)
    assert any("end time" in n for n in pr.notes), pr.notes


def test_v0_an_end_at_the_begin_time_is_a_bound(tmp_path):
    clk = v0_blob(CLK_T, end=0.0)
    cap, notes = load(tmp_path, "bin", clk, v0_blob(DAT_T))
    assert has(notes, "50 past the end time 0 s", "the first is transition 1"), notes
    assert cap.clock_edges.size == CLK_T.size


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("k", [1, 5])
@pytest.mark.parametrize("where", ["before", "past"])
def test_v0_times_outside_the_bounds(tmp_path, reader, k, where):
    """`k` times before the begin time or past the end time are kept, counted and noted
    with the first; a time before the begin time moves the capture's start to it."""
    if where == "before":
        begin, end = CLK_T[k] - 0.5e-6, None
    else:
        begin, end = 0.0, CLK_T[-k - 1] + 0.5e-6
    cap, notes = load(tmp_path, reader, v0_blob(CLK_T, begin=begin, end=end),
                      v0_blob(DAT_T, begin=min(begin, 0.0)))
    first = 1 if where == "before" else CLK_T.size - k + 1
    assert has(notes, f"{k:,} {where} the", f"the first is transition {first:,}"), notes
    if reader != "sal_window":
        assert cap.clock_edges.size == CLK_T.size
    assert (where == "before") is has(notes, "the capture starts at the earliest")


def test_v0_a_header_within_its_bounds_gives_no_note(tmp_path):
    end = float(CLK_T[-1])
    for reader in READERS:
        _cap, notes = load(tmp_path, reader, v0_blob(CLK_T, end=end), v0_blob(DAT_T, end=end))
        assert notes == [], (reader, notes)


PAIR_ENDS = {"equal": (1.0, 1.0), "clock x10": (10.0, 1.0), "clock 1e300": (1e300, 1.0),
             "both 1e300": (1e300, 1e300), "clock nan": (float("nan"), 1.0)}


@pytest.mark.parametrize("container", ["bin", "sal"])
@pytest.mark.parametrize("begin", [0.0, -1e-6, -0.5])
@pytest.mark.parametrize("ends", list(PAIR_ENDS), ids=list(PAIR_ENDS))
def test_v0_pair_end_times(tmp_path, begin, ends, container):
    """The header end times of a version-0 pair, as a .bin pair or a .sal's two channels
    (multiples of the capture's end, 60 us): two that differ give one warning naming both,
    in the load and the probe alike; equal ones or one that is no bound give none. The
    probe's duration is the loader's span, from the begin time to the last transition,
    whatever the end times and the begin time."""
    clk_x, dat_x = PAIR_ENDS[ends]
    clk = v0_blob(CLK_T, begin=begin, end=60e-6 * clk_x)
    dat = v0_blob(DAT_T, begin=begin, end=60e-6 * dat_x)
    cap, notes = load(tmp_path, container, clk, dat)
    pr = probe.probe(list(bin_pair(tmp_path, clk, dat)) if container == "bin"
                     else [v0_sal(tmp_path, clk, dat)])
    differ = ends in ("clock x10", "clock 1e300")
    for got in (notes, pr.notes):
        assert sum("end together" in n for n in got) == differ, got
    if differ:
        assert has(notes, f"ends at {60e-6 * clk_x:g} s", "ends at 6e-05 s"), notes
    assert pr.duration_s == pytest.approx(cap.duration_s, abs=1.0 / RATE)
    assert pr.duration_s == pytest.approx(CLK_T[-1] - begin, abs=1.0 / RATE)


@pytest.mark.parametrize("third", ["end x10", "last transition x3"])
def test_the_probe_counts_only_the_v0_channels_a_load_reads(tmp_path, third):
    """A .sal's third version-0 channel, with the fewest transitions, so not among the two
    the probe prices as the load (`priced_pair`), whose end time or last transition lies
    past the other two's: the probe's end-time note and duration count the two alone, as
    the load does."""
    late = CLK_T[:5] * (3 if third == "last transition x3" else 1)
    extra = v0_blob(late, end=60e-6 * (10 if third == "end x10" else 3))
    clk, dat = v0_blob(CLK_T, end=60e-6), v0_blob(DAT_T, end=60e-6)
    pr = probe.probe([v0_sal(tmp_path, clk, dat, extra)])
    cap, notes = load(tmp_path, "sal", clk, dat)
    assert pr.priced_pair == (0, 1)
    assert not any("end together" in n for n in pr.notes + notes), pr.notes
    assert pr.duration_s == pytest.approx(cap.duration_s, abs=1.0 / RATE)


CLK2_T, DAT2_T = CLK_T + 0.5e-6, DAT_T + 2e-6
DEFAULT_PAIR_SHAPES = {
    "3ch, data ends x10": [(CLK_T, 1), (CLK2_T, 1), (DAT_T, 10)],
    "4ch Links, data0 ends x10": [(CLK_T, 1), (DAT_T, 10), (CLK2_T, 1), (DAT2_T, 1)],
    "4ch Links, clock1 ends x10": [(CLK_T, 1), (DAT_T, 1), (CLK2_T, 10), (DAT2_T, 1)],
}


@pytest.mark.parametrize("shape", list(DEFAULT_PAIR_SHAPES))
def test_the_probe_prices_the_pair_the_open_capture_dialog_loads_by_default(tmp_path, shape):
    """A .sal's version-0 channels: the probe prices the pair the Open Capture dialog offers
    first (`busiest_pair`), and its end-time note and duration are the default load's."""
    blobs = [v0_blob(t, end=60e-6 * x) for t, x in DEFAULT_PAIR_SHAPES[shape]]
    path = v0_sal(tmp_path, *blobs)
    pr = probe.probe([path])
    pair = tuple(pr.channels[i].value for i in pr.busiest_pair())
    assert pr.priced_pair == pair
    with import_notes.collect() as notes:
        cap = saleae_sal.load_capture(path, *pair, max_bytes=0)
    ends = [n.message for n in notes if "end together" in n.message]
    assert [n for n in pr.notes if "end together" in n] == ends, (pr.notes, ends)
    assert pr.duration_s == pytest.approx(cap.duration_s, abs=1.0 / RATE)


@pytest.mark.parametrize("container", ["bin", "sal"])
def test_the_probe_notes_a_truncated_v0_channel_the_load_refuses(tmp_path, container):
    """A version-0 channel holding fewer times than its header counts: the load refuses it
    as truncated, and the probe lists the same reason among its notes."""
    full = v0_blob(CLK_T)
    clk, dat = full[:len(full) - 8 * 20], v0_blob(DAT_T)
    with pytest.raises(ValueError, match=r"truncated \(the header counts 50 transitions, "
                                         r"the file holds 30\)"):
        load(tmp_path, container, clk, dat)
    pr = probe.probe(list(bin_pair(tmp_path, clk, dat)) if container == "bin"
                     else [v0_sal(tmp_path, clk, dat)])
    assert any("truncated (the header counts 50 transitions, the file holds 30)" in n
               for n in pr.notes), pr.notes


# ---- .wfm -----------------------------------------------------------------------------------

_HEADER_END = 0x33E


@pytest.mark.parametrize("field", ["curve_buffer_start", "data_start"])
def test_wfm_curve_inside_the_header(tmp_path, field):
    """A curve that would start at any offset inside the header, through either field, is
    refused by read_header and read_wfm alike, naming the file."""
    p = str(tmp_path / "in.wfm")
    _write_synthetic_wfm(p, np.zeros(64, dtype="<i2"))
    base = bytearray(Path(p).read_bytes())
    accepted = []
    for off in range(0, _HEADER_END, 2):
        buf = bytearray(base)
        if field == "curve_buffer_start":
            struct.pack_into("<i", buf, 0x010, off)
            struct.pack_into("<I", buf, 0x336, 0)
        else:
            struct.pack_into("<i", buf, 0x010, 0)
            struct.pack_into("<I", buf, 0x336, off)
            struct.pack_into("<I", buf, 0x33A, off + 128)
        with open(p, "wb") as f:
            f.write(buf)
        for read in (wfm.read_header, wfm.read_wfm):
            try:
                read(p)
            except ValueError as e:
                assert "in.wfm" in str(e) and "inside the" in str(e), str(e)
            else:
                accepted.append((read.__name__, off))
    assert accepted == []


@pytest.mark.parametrize("damage", ["postcharge -120", "postcharge 0", "postcharge 1",
                                    "cut 1", "cut 2", "cut curve", "none"])
def test_wfm_read_header_refuses_what_read_wfm_refuses(tmp_path, damage):
    """A postcharge start before, at or one byte past the data start (no whole point), or a
    file cut short of its curve: read_header raises read_wfm's error, word for word; an
    intact file gives both the same length."""
    p = str(tmp_path / "d.wfm")
    _write_synthetic_wfm(p, np.arange(64, dtype="<i2"))
    buf = bytearray(Path(p).read_bytes())
    data_start = struct.unpack_from("<I", buf, 0x336)[0]
    kind, _, amount = damage.partition(" ")
    if kind == "postcharge":
        start = data_start + max(0, -int(amount))
        struct.pack_into("<I", buf, 0x336, start)
        struct.pack_into("<I", buf, 0x33A, start + int(amount))
    elif kind == "cut":
        buf = buf[:-2 * 64] if amount == "curve" else buf[:-int(amount)]
    Path(p).write_bytes(bytes(buf))
    errors = []
    for read in (wfm.read_header, wfm.read_wfm):
        try:
            got = read(p)
        except ValueError as e:
            errors.append(str(e))
        else:
            errors.append(None)
            n = got["n_points"] if read is wfm.read_header else got["volts"].size
            assert n == 64, (read.__name__, n)
    assert errors[0] == errors[1], errors
    assert (errors[0] is None) is (damage == "none"), errors


def test_wfm_a_curve_just_past_the_header_is_read(tmp_path):
    p = str(tmp_path / "edge.wfm")
    _write_synthetic_wfm(p, np.arange(64, dtype="<i2"))
    buf = bytearray(Path(p).read_bytes())
    struct.pack_into("<i", buf, 0x010, _HEADER_END)
    with open(p, "wb") as f:
        f.write(buf[:_HEADER_END] + buf[0x346:])
    assert wfm.read_header(p)["n_points"] == 64
    assert wfm.read_wfm(p)["volts"].tolist() == list(range(64))


def test_wfm_negative_scale_reads_relative_to_swing(tmp_path):
    """A negative vertical scale is not inverted: a line between -4 V and -3 V reads -3 V
    as high, so its Capture is that of a positive-scale file swinging 0..1 V in the same
    shape."""
    rng = np.random.default_rng(3)
    shape = np.repeat(rng.integers(0, 2, 200), 8)          # 1 = high
    clock = np.tile([0, 0, 0, 0, 1, 1, 1, 1], 200)

    def read(codes_of, scale, name):
        paths = []
        for i, s in enumerate((clock, shape)):
            p = str(tmp_path / f"{name}{i}.wfm")
            _write_synthetic_wfm(p, codes_of(s), dt=1e-9, v_scale=scale)
            paths.append(p)
        a, b = wfm.read_wfm_pair(*paths)
        return a["volts"], analog.capture_from_analog(a["time"], a["volts"], b["volts"])

    # Negative scale: high (code 3000) is -3 V, low (code 4000) is -4 V.
    neg_v, neg = read(lambda s: np.where(s == 1, 3000, 4000).astype("<i2"), -1e-3, "neg")
    pos_v, pos = read(lambda s: np.where(s == 1, 1000, 0).astype("<i2"), 1e-3, "pos")
    assert neg_v.min() == pytest.approx(-4.0) and neg_v.max() == pytest.approx(-3.0)
    assert pos_v.min() == pytest.approx(0.0) and pos_v.max() == pytest.approx(1.0)
    assert neg.initial_data == pos.initial_data == bool(shape[0])
    assert np.array_equal(neg.clock_edges, pos.clock_edges)
    assert np.array_equal(neg.data_edges, pos.data_edges)
