"""The relations of the capture readers: a window read is the whole read cut to it
(`Capture.subcapture`), for the .sal reader's own windows (v3 members streamed, v0 members
clipped) and for every format Session cuts; and a capture exported then imported is the
capture, for .sal, .bin and digital CSV.

Every capture is generated in the test.
"""
import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import digital_csv, raw_export, sal_export, saleae_binary, saleae_sal
from swi3s_studio.ingest.capture import Capture
from swi3s_studio.session import Session

RATES = (500_000_000, 12_500_000, 1_000)


def capture(seed: int, rate: int, n: int = 3_000) -> Capture:
    rng = np.random.default_rng(seed)
    clk = np.cumsum(rng.integers(1, 40, n)).astype(np.uint64)
    dat = np.cumsum(rng.integers(1, 120, n // 3)).astype(np.uint64)
    return Capture(clock_edges=clk, data_edges=dat, initial_clock=bool(seed & 1),
                   initial_data=bool(seed & 2), sample_rate_hz=rate, source="test")


def same(a: Capture, b: Capture) -> bool:
    return (np.array_equal(a.clock_edges, b.clock_edges)
            and np.array_equal(a.data_edges, b.data_edges)
            and a.initial_clock == b.initial_clock and a.initial_data == b.initial_data
            and a.sample_rate_hz == b.sample_rate_hz)


def windows(cap: Capture, seed: int):
    """Windows over `cap`: random ones, one starting and one ending on an edge, the whole."""
    rng = np.random.default_rng(seed)
    last = int(cap.clock_edges[-1])
    out = [(0, last + 1)]
    for _ in range(6):
        a = int(rng.integers(0, last))
        out.append((a, a + int(rng.integers(1, last - a + 2))))
    edge = int(cap.clock_edges[len(cap.clock_edges) // 2])
    out += [(edge, edge + 500), (edge - 500, edge)]
    return out


def v0_member(edges, initial: bool, rate: int) -> bytes:
    t = np.asarray(edges, dtype="<f8") / rate
    return saleae_binary.V0_HEADER.pack(b"<SALEAE>", 0, 0, int(initial), 0.0,
                                        float(t[-1]), t.size) + t.tobytes()


def v0_sal(tmp_path, cap: Capture) -> str:
    import json
    import zipfile
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": cap.sample_rate_hz}}},
            "binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(2)]}
    path = str(tmp_path / "v0.sal")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", v0_member(cap.clock_edges, cap.initial_clock,
                                              cap.sample_rate_hz))
        z.writestr("digital-1.bin", v0_member(cap.data_edges, cap.initial_data,
                                              cap.sample_rate_hz))
    return path


@pytest.mark.parametrize("members", ["v3", "v0"])
@pytest.mark.parametrize("seed", range(4))
def test_a_sal_window_is_the_whole_read_cut(tmp_path, members, seed):
    cap = capture(seed, 500_000_000)
    if members == "v3":
        path = str(tmp_path / "v3.sal")
        sal_export.export_sal(cap, path)
    else:
        path = v0_sal(tmp_path, cap)
    whole = saleae_sal.load_capture(path, 0, 1, max_bytes=0)
    for w in windows(whole, seed):
        got = saleae_sal.load_capture(path, 0, 1, window=w, max_bytes=0)
        assert same(got, whole.subcapture(*w)), (members, w)


def _bin(tmp_path, cap):
    clk, dat = raw_export.export_bin(cap, str(tmp_path / "c.bin"))
    return lambda **kw: Session.from_saleae_binary(clk, dat, cap.sample_rate_hz, **kw)


def _csv(tmp_path, cap):
    path = str(tmp_path / "c.csv")
    raw_export.export_csv(cap, path)
    return lambda **kw: Session.from_digital_csv(path, 1, 2, cap.sample_rate_hz, **kw)


def _sal(tmp_path, cap):
    path = str(tmp_path / "c.sal")
    sal_export.export_sal(cap, path)
    return lambda **kw: Session.from_sal(path, 0, 1, **kw)


OPENERS = {"bin": _bin, "csv": _csv, "sal": _sal}


@pytest.mark.parametrize("fmt", sorted(OPENERS))
def test_a_session_window_is_the_whole_read_cut(tmp_path, fmt):
    cap = capture(5, 12_500_000)
    open_ = OPENERS[fmt](tmp_path, cap)
    with import_notes.collect():
        whole = open_().capture
        for w in windows(whole, 5):
            assert same(open_(window=w).capture, whole.subcapture(*w)), (fmt, w)


def _import_sal(tmp_path, cap):
    path = str(tmp_path / "rt.sal")
    sal_export.export_sal(cap, path)
    return saleae_sal.load_capture(path, 0, 1, max_bytes=0)


def _import_bin(tmp_path, cap):
    clk, dat = raw_export.export_bin(cap, str(tmp_path / "rt.bin"))
    return saleae_binary.load_capture(clk, dat, cap.sample_rate_hz, max_bytes=0)


def _import_csv(tmp_path, cap):
    path = str(tmp_path / "rt.csv")
    raw_export.export_csv(cap, path)
    return digital_csv.load_capture(path, 1, 2, sample_rate_hz=cap.sample_rate_hz,
                                    max_bytes=0)


ROUND_TRIPS = {"sal": _import_sal, "bin": _import_bin, "csv": _import_csv}


@pytest.mark.parametrize("rate", RATES)
@pytest.mark.parametrize("fmt", sorted(ROUND_TRIPS))
@pytest.mark.parametrize("seed", range(3))
def test_export_then_import_is_the_capture(tmp_path, fmt, rate, seed):
    cap = capture(seed, rate)
    with import_notes.collect() as notes:
        got = ROUND_TRIPS[fmt](tmp_path, cap)
    assert same(got, cap), fmt
    assert list(notes) == [], [n.message for n in notes]
