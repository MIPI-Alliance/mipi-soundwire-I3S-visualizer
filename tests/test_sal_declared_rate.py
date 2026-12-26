"""The declared rates of a .sal: meta.json's and each digital member's header rate, decided by
`timebase.declared_rate` for the whole read, the windowed read and the probe alike, and, where
a loaded channel is a version-0 member, by the declared rates its times sit on (the load reads
the times; the probe does not, and follows the rows without times).

The members are built in the test: a Logic-written version-3 blob carries its rate in its
fixed prefix (flag 1 at byte 16, f64 rate at 17); a minimal version-3 blob and a version-0
blob carry none.
"""
import json
import struct
import zipfile

import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import probe, saleae_binary, saleae_sal

EDGES = np.arange(40, 4000, 40, dtype=np.uint64)
END = 4100
V0_TIMES = 2e-6 * (1 + np.arange(30))         # on the grid of every rate below


def logic(rate, edges=EDGES) -> bytes:
    return saleae_binary.build_logic2_channel_v3(False, edges, sample_rate_hz=rate, unix_ms=1,
                                                 frac_ms=0.5, capture_end=END)


def minimal(edges=EDGES) -> bytes:
    return saleae_binary.build_channel_v3(False, edges, chunk_size=32, capture_end=END)


def v0(times=V0_TIMES) -> bytes:
    t = np.asarray(times, dtype="<f8")
    end = float(t[-1]) if t.size else float(V0_TIMES[-1])
    return saleae_binary.V0_HEADER.pack(b"<SALEAE>", 0, 0, 0, 0.0, end, t.size) + t.tobytes()


def sal(tmp_path, members, meta_rate, name="c.sal") -> str:
    meta = {"binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(len(members))]}
    if meta_rate is not None:
        meta["data"] = {"legacySettings": {"sampleRate": {"digital": meta_rate}}}
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta))
        for i, m in enumerate(members):
            z.writestr(f"digital-{i}.bin", m)
    return str(path)


HEADER_RATES = [50_000_000, 500_000_000, 12_500_000.5]
METAS = {"equal": lambda h: int(h), "x0.8": lambda h: int(h * 0.8),
         "x10": lambda h: int(h * 10), "absent": lambda h: None, "zero": lambda h: 0}
SHAPES = ("agree", "v3+v0", "disagree", "single", "v3+v0@meta", "disagree+v0@2h",
          "v3+v0empty", "v3+v0one", "v0empty+v0empty")


def on_only(rate):
    """Thirty times on the grid of `rate`, samples 1 to 30, which the grid of a rate it is no
    whole divisor of misses in part at every phase."""
    return np.arange(1, 31) / rate
READERS = ("whole", "window", "probe")


def members(shape, h, meta=None):
    """(the members, the header rates they declare, the rate the loaded version-0 member's
    times are built on, or None)."""
    if shape == "agree":
        return [logic(h), logic(h)], {0: h, 1: h}, None
    if shape == "v3+v0":
        return [logic(h), v0()], {0: h}, None
    if shape == "v3+v0@meta":
        return [logic(h), v0(on_only(meta) if meta else V0_TIMES)], {0: h}, meta or None
    if shape == "disagree":
        return [logic(h), logic(2 * h)], {0: h, 1: 2 * h}, None
    if shape == "v3+v0empty":
        return [logic(h), v0([])], {0: h}, None
    if shape == "v3+v0one":
        return [logic(h), v0([2e-6])], {0: h}, None
    if shape == "v0empty+v0empty":
        return [v0([]), v0([]), logic(h)], {2: h}, None
    if shape == "disagree+v0@2h":
        return ([logic(h), v0(on_only(2 * h)), logic(2 * h)], {0: h, 2: 2 * h},
                2 * h if float(h).is_integer() else None)
    return [logic(h), minimal()], {0: h}, None


def expected(meta, declared, on=None):
    """The table: ``(rate, words of the rate note or None)``; a rate of 0 is refused. `on` is
    the rate a loaded version-0 member's times are built on (`on_only`): the declared rates
    that are whole multiples of it hold them, and the others do not."""
    rates = {ch: int(r) for ch, r in declared.items() if float(r).is_integer()}
    meta = meta or 0
    if not rates:
        return meta, None
    held = ({r for r in {*rates.values(), meta} if r and on and r % int(on) == 0}
            if on else set())
    if len(set(rates.values())) > 1:
        if len(held) == 1:
            (x,) = held
            return x, ("headers disagree", f"times sit on the {x:,} Hz grid only")
        return meta, ("headers disagree",) + tuple(f"digital ch{c} {r:,} Hz"
                                                    for c, r in rates.items())
    (r,) = set(rates.values())
    if r == meta:
        return r, None
    if not meta:
        return r, ("meta.json gives no sample rate", f"{r:,} Hz")
    if len(rates) == 1 and held == {meta}:
        return meta, (f"meta.json gives {meta:,} Hz", f"times sit on the {meta:,} Hz grid only")
    return r, (f"meta.json gives {meta:,} Hz", f"headers give {r:,} Hz")


def read(path, reader):
    """``(rate, notes)`` of `reader` on `path`; rate 0 for a refusal naming no rate."""
    if reader == "probe":
        pr = probe.probe([path])
        return int(pr.sample_rate_hz or 0), pr.notes
    with import_notes.collect() as notes:
        try:
            cap = saleae_sal.load_capture(path, 0, 1,
                                          window=(0, 1000) if reader == "window" else None)
        except ValueError as e:
            assert "no digital sample rate in meta.json or in the channels' headers" in str(e)
            return 0, [n.message for n in notes]
    return cap.sample_rate_hz, [n.message for n in notes]


CASES = [(h, m, s, r) for h in HEADER_RATES for m in METAS for s in SHAPES for r in READERS]


@pytest.mark.parametrize("h, meta, shape, reader", CASES,
                         ids=[f"{h:g}-{m}-{s}-{r}" for h, m, s, r in CASES])
def test_sal_declared_rate(tmp_path, h, meta, shape, reader):
    meta_rate = METAS[meta](h)
    ms, declared, on = members(shape, h, meta_rate)
    want, words = expected(meta_rate, declared, None if reader == "probe" else on)
    got, notes = read(sal(tmp_path, ms, meta_rate), reader)
    assert got == want, (got, want, notes)
    rate_notes = [n for n in notes if "headers" in n and "sample rate" in n
                  or "headers give" in n]
    if words is None:
        assert rate_notes == [], notes
    else:
        assert any(all(w in n for w in words) for n in rate_notes), (words, notes)
    if not float(h).is_integer():
        first = min(declared)                     # the first member that declares a rate
        assert any(f"digital ch{first}: its header's sample rate 12500000.5 is not a whole "
                   f"number" in n for n in notes), notes


def test_a_typed_rate_is_read_without_a_disagreement_warning(tmp_path):
    path = sal(tmp_path, [logic(50_000_000), logic(50_000_000)], 40_000_000)
    with import_notes.collect() as notes:
        cap = saleae_sal.load_capture(path, 0, 1, sample_rate_hz=25_000_000)
    assert cap.sample_rate_hz == 25_000_000
    assert not any("headers give" in n.message for n in notes)


@pytest.mark.parametrize("meta_rate", ["fast", -3, 1e30])
def test_a_typed_rate_gives_no_rate_warning_and_a_declared_one_is_worded_once(tmp_path,
                                                                             meta_rate):
    """A meta.json rate and a header rate that are no rate: with a rate typed, no warning
    names a rate; without one, the header that gives a rate is used, and no warning says
    the file gives none."""
    path = sal(tmp_path, [logic(50_000_000), logic(12_500_000.5)], meta_rate)
    with import_notes.collect() as notes:
        cap = saleae_sal.load_capture(path, 0, 1, sample_rate_hz=25_000_000, max_bytes=0)
    assert cap.sample_rate_hz == 25_000_000
    assert not [n.message for n in notes if "rate" in n.message], [n.message for n in notes]
    with import_notes.collect() as notes:
        cap = saleae_sal.load_capture(path, 0, 1, max_bytes=0)
    texts = [n.message for n in notes]
    assert cap.sample_rate_hz == 50_000_000
    assert not any("gives no sample rate" in t and "meta.json sampleRate" in t
                   or "the header gives no rate" in t for t in texts), texts
    assert sum("50,000,000 Hz" in t for t in texts) == 1, texts
    for reader in (saleae_sal.read_info(path).rate_notes, probe.probe([path]).notes):
        assert any(t.startswith("meta.json sampleRate") for t in reader), reader
        assert any(t.startswith("digital ch1: its header's sample rate 12500000.5") for t in
                   reader), reader


def test_header_rate_past_64k_metadata(tmp_path):
    """A member whose chain starts past 70,000 bytes still gives its header rate: the rate is
    read from the fixed prefix, not from the chain."""
    blob = logic(50_000_000)
    late = blob[:41] + b"\xff" * 70_000 + blob[41:]
    path = sal(tmp_path, [late, logic(50_000_000)], None)
    info = saleae_sal.read_info(path)
    assert info.header_rates == {0: 50_000_000, 1: 50_000_000}
    assert info.sample_rate_hz == 50_000_000
    cap = saleae_sal.load_capture(path, 0, 1)
    assert cap.clock_edges.tolist() == EDGES.tolist()


def test_one_channel_sal_probe(tmp_path):
    """A one-channel .sal reaches only the probe, which follows the single-header row: the
    header's rate, with a warning naming both."""
    pr = probe.probe([sal(tmp_path, [logic(50_000_000)], 40_000_000)])
    assert pr.sample_rate_hz == 50_000_000
    assert any("meta.json gives 40,000,000 Hz" in n and "headers give 50,000,000 Hz" in n
               for n in pr.notes), pr.notes


@pytest.mark.parametrize("flag, rate, gives", [(1, 5e7, 50_000_000), (0, 5e7, None),
                                                (2, 5e7, None), (1, float("nan"), None),
                                                (1, 0.0, None), (1, -5e7, None),
                                                (1, 2e15, None), (1, 1.0, 1)])
def test_the_header_rate_is_read_only_from_the_logic_layout(flag, rate, gives):
    prefix = bytearray(logic(50_000_000)[:saleae_sal._RATE_PREFIX.size])
    prefix[16] = flag
    struct.pack_into("<d", prefix, 17, rate)
    got, note = saleae_sal._header_rate(bytes(prefix))
    assert got == gives
    assert (note is not None) is (flag == 1 and gives is None)
