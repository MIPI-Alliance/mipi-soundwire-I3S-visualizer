"""The version-3 chain search: where a chain may start, what a member whose chain does not
account for its bytes gives, the forward passes the search makes over any source, at most
four, and decoys ahead of the chain.

Every blob here is built in the test.
"""
import io
import json
import re
import struct
import zipfile
import zlib

import numpy as np
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import probe, saleae_binary, saleae_sal, saleae_v3

_RATE = 500_000_000
_HDR = saleae_v3.BLOCK_HEADER
_MAGIC = b"<SALEAE>" + struct.pack("<II", 3, 100)


def _edges():
    """Edges with runs of one-sample deltas, whose zero codes put candidates inside the
    chain's delta runs."""
    d = np.random.default_rng(7).integers(2, 40, 1_500)
    d[100:120] = 1
    d[700:740] = 1
    return np.cumsum(d).astype(np.uint64)


def _blob(shape: str) -> bytes:
    e = _edges()
    end = int(e[-1]) + 3
    if shape == "minimal":
        return saleae_binary.build_channel_v3(False, e, chunk_size=64, capture_end=end)
    return saleae_binary.build_logic2_channel_v3(False, e, sample_rate_hz=_RATE, unix_ms=1,
                                                 frac_ms=0.5, capture_end=end, block_deltas=64)


def _stream(data: bytes):
    return saleae_v3.StreamSource(io.BytesIO(data), len(data))


# ---- a member whose chain does not account for its bytes ----------------------------------

_TAILS = (0, 1, 25, 26, 35, 40, 4096, "rest")
_FILLS = ("zeros", "0xFF", "random")
_STARTS = ("end", 0.3, 0.7)
_DAMAGE = [(t, f, s) for t in _TAILS for f in _FILLS for s in _STARTS
           if (t, s) not in ((0, "end"), ("rest", "end"))]


def _damaged(blob: bytes, tail, fill: str, start):
    """`blob` kept up to where the damage starts, then `tail` bytes of `fill` ("rest": as
    many as the blob held past that point)."""
    cut = len(blob) if start == "end" else int(len(blob) * start)
    n = len(blob) - cut if tail == "rest" else tail
    pad = {"zeros": bytes(n), "0xFF": b"\xff" * n,
           "random": np.random.default_rng(n * 7 + cut).integers(0, 256, n, np.uint8).tobytes()}
    return blob[:cut] + pad[fill]


def _window_reads(data: bytes, window):
    yield "bytes", lambda: saleae_v3.read_bytes(data, window=window, label="ch")
    yield "stream", lambda: saleae_v3.read_stream(_stream(data), window=window, label="ch")


@pytest.mark.parametrize("shape", ["minimal", "logic"])
@pytest.mark.parametrize("tail, fill, start", _DAMAGE)
def test_a_damaged_tail_is_never_a_silent_or_empty_channel(shape, tail, fill, start):
    """A member kept up to a point (its end, 30 % or 70 % in) and followed by a tail of
    zeros, 0xFF or random bytes: its chain does not tile, so a whole read and a windowed
    read, in memory or streamed, are refused. Damage after a complete chain is refused
    naming the blob offset where the chain breaks."""
    blob = _blob(shape)
    data = _damaged(blob, tail, fill, start)
    edges = _edges()
    with pytest.raises(saleae_binary.MalformedSaleaeV3) as whole:
        saleae_v3.read_bytes(data, label="ch")
    if start == "end":
        assert f"breaks at offset {len(blob):,}:" in str(whole.value), str(whole.value)
    window = (0, int(edges[len(edges) // 10]))
    for kind, read in _window_reads(data, window):
        with pytest.raises(saleae_binary.MalformedSaleaeV3, match="^ch: "):
            read()


def _sal(tmp_path, damaged: bytes, intact: bytes) -> str:
    path = tmp_path / "c.sal"
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": _RATE}}},
            "binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(2)]}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta))
        z.writestr("digital-0.bin", damaged)
        z.writestr("digital-1.bin", intact)
    return str(path)


@pytest.mark.parametrize("shape", ["minimal", "logic"])
@pytest.mark.parametrize("tail, fill, start", _DAMAGE)
def test_a_damaged_tail_in_a_sal_is_refused_by_the_load_and_noted_by_the_probe(
        shape, tail, fill, start, tmp_path):
    """The same damage as a .sal's channel 0: the load refuses it, whole and by window,
    naming the channel, and the Open Capture probe notes it."""
    blob = _blob(shape)
    path = _sal(tmp_path, _damaged(blob, tail, fill, start), blob)
    window = (0, int(_edges()[len(_edges()) // 10]))
    for w in (None, window):
        with import_notes.collect():
            with pytest.raises(saleae_binary.MalformedSaleaeV3, match="digital ch0: "):
                saleae_sal.load_capture(path, 0, 1, window=w, max_bytes=0)
    notes = probe.probe([path]).notes
    assert any(n.startswith("digital ch0: could not decode") for n in notes), notes


@pytest.mark.parametrize("shape", ["minimal", "logic"])
def test_an_intact_member_reads_whole_and_by_window_with_no_warning(shape):
    blob, edges = _blob(shape), _edges()
    whole = saleae_v3.read_bytes(blob)
    assert np.array_equal(whole.samples, edges) and whole.notes == []
    window = (0, int(edges[len(edges) // 10]))
    for kind, read in _window_reads(blob, window):
        got = read()
        assert np.array_equal(got.samples, edges[edges < window[1]]) and got.notes == [], kind


def _logic_prefix(stated_raw: int) -> bytes:
    """A Logic-shaped prefix: magic, version, type, metadata, and a preamble stating
    `stated_raw`."""
    return _MAGIC + struct.pack("<BdQd", 1, float(_RATE), 1, 0.5) + struct.pack(
        "<BQB", 0, stated_raw, 0)


@pytest.mark.parametrize("prefix, chain", [
    (_MAGIC, True),                                   # offset 16: a minimal blob
    (_logic_prefix(256), True),                       # after a preamble stating one block
    (_logic_prefix(0), False),                        # zeros where the preamble stands
    (_logic_prefix(512), False),                      # a preamble stating two blocks
    (_MAGIC + b"\x07" * 30, False),                   # no preamble
])
def test_an_empty_first_block_is_a_chain_only_where_the_prefix_allows_a_block(prefix, chain):
    """An empty first block (A_start = B_end = 0, no delta run) is a chain at blob offset
    16 or directly after a preamble stating one block, and nowhere else."""
    data = prefix + _HDR.pack(0, 0, 0, 0)
    if chain:
        got = saleae_v3.walk_headers(saleae_v3.BytesSource(data))
        assert (got.start, got.blocks, got.end_sample) == (len(prefix), 1, 0)
        assert saleae_v3.read_bytes(data).samples.size == 0
    else:
        with pytest.raises(saleae_binary.MalformedSaleaeV3):
            saleae_v3.walk_headers(saleae_v3.BytesSource(data))


# ---- one forward pass over any source ------------------------------------------------------


class _Recording:
    """A stream recording every seek and the bytes each read returns."""

    def __init__(self, data: bytes) -> None:
        self.f, self.size, self.seeks, self.read_bytes = io.BytesIO(data), len(data), [], 0

    def read(self, n):
        out = self.f.read(n)
        self.read_bytes += len(out)
        return out

    def seek(self, pos):
        self.seeks.append(pos)
        self.f.seek(pos)


def _far_candidates(n: int, size: int) -> bytes:
    """`n` first blocks past the first 64 KiB, each pointing at a header far ahead, in
    incompressible bytes with no zero qword."""
    rng = np.random.default_rng(1)
    out = bytearray(_MAGIC + rng.integers(1, 256, (128 << 10) - 16, np.uint8).tobytes())
    far = (size - 1000, size - 1000 - (1 << 20))
    for i in range(n):
        out += _HDR.pack(0, 1, 0, far[i % 2] - (len(out) + _HDR.size)) + b"\xff"
    return bytes(out) + rng.integers(1, 256, size - len(out), np.uint8).tobytes()


def _fan(m: int) -> bytes:
    """`m` first blocks that all join one chain of `m` blocks that does not tile."""
    b1 = len(_MAGIC) + _HDR.size * (m + 1)
    fan = b"".join(_HDR.pack(0, 1, 0, b1 - (len(_MAGIC) + _HDR.size * (j + 2)))
                   for j in range(m))
    chain = b"".join(_HDR.pack(a, a + 1, 0, 0) for a in range(1, m))
    return _MAGIC + _HDR.pack(0, 1, 0, len(fan)) + fan + chain + b"\x01"


def _passes(src: _Recording) -> int:
    assert src.seeks == [0] * len(src.seeks), src.seeks
    return len(src.seeks)


@pytest.mark.parametrize("kind", ["minimal", "logic", "far candidates", "fan"])
def test_the_chain_search_reads_the_source_in_order_at_most_four_times(kind):
    """Each pass reads the source in order from its start, and the search makes at most
    `SEARCH_PASSES`: one for a blob whose first candidate tiles; two for one whose metadata
    holds a candidate, the first stopping where that candidate breaks."""
    data = {"minimal": lambda: _blob("minimal"), "logic": lambda: _blob("logic"),
            "far candidates": lambda: _far_candidates(2_000, 3 << 20),
            "fan": lambda: _fan(2_000)}[kind]()
    src = _Recording(data)
    try:
        saleae_v3.walk_headers(src)
    except saleae_binary.MalformedSaleaeV3:
        assert kind in ("far candidates", "fan")
    passes = _passes(src)
    assert passes <= saleae_v3.SEARCH_PASSES and src.read_bytes <= passes * len(data)
    if kind == "minimal":
        assert (passes, src.read_bytes) == (1, len(data))
    if kind == "logic":
        assert passes == 2 and src.read_bytes <= len(data) + saleae_v3.SEARCH_READ


def test_walks_meeting_at_one_header_go_on_as_one(monkeypatch):
    """First blocks that all join one chain that does not tile: a pass walks one group of
    candidates, so the block headers read are at most the passes times the blob's headers,
    and grow with the blob, not its square. The refusal names where the chain breaks."""
    real = saleae_v3.BLOCK_HEADER
    reads = []

    class Counting:
        size = real.size

        def unpack_from(self, *a):
            reads.append(1)
            return real.unpack_from(*a)
    monkeypatch.setattr(saleae_v3, "BLOCK_HEADER", Counting())
    counts = {}
    for m in (2_000, 4_000):
        blob = _fan(m)
        reads.clear()
        with pytest.raises(saleae_binary.MalformedSaleaeV3,
                           match=f"from offset 16, breaks at offset {len(blob) - 1:,}: "):
            saleae_v3.walk_headers(saleae_v3.BytesSource(blob))
        counts[m] = len(reads)
        assert len(reads) <= saleae_v3.SEARCH_PASSES * len(blob) // _HDR.size, (m, len(reads))
    assert counts[4_000] < 2.2 * counts[2_000], counts


# ---- decoys ahead of the chain -------------------------------------------------------------


def _long_edges():
    return np.cumsum(np.random.default_rng(8).integers(2, 40, 60_000)).astype(np.uint64)


def _decoyed(decoys: int, edges=None) -> tuple:
    """(blob, chain offset): a minimal chain of `edges` (default `_edges()`) behind `decoys`
    first blocks, each one group of candidates, whose delta runs cover the chain's start and
    end inside its first delta run."""
    chain = (_blob("minimal") if edges is None else saleae_binary.build_channel_v3(
        False, edges, chunk_size=64, capture_end=int(edges[-1]) + 3))[16:]
    at = 16 + decoys * (_HDR.size + 1)
    body = b"".join(_HDR.pack(0, 0x0101010101010101, 0x0101,
                              at + 40 + i - (16 + i * (_HDR.size + 1) + _HDR.size)) + b"\xff"
                    for i in range(decoys))
    return _MAGIC + body + chain, at


_DECOYS = range(7)
_REFUSED = (r"^ch: .*no block chain tiles the blob in the search's 4 passes; of the "
            r"4 candidates tried \(offsets 16 to [\d,]+\), the longest, from offset 16, breaks "
            r"at offset [\d,]+: ")


@pytest.mark.parametrize("decoys", _DECOYS)
def test_a_chain_behind_up_to_three_decoys_is_read_and_behind_four_is_refused(decoys,
                                                                              tmp_path):
    """Decoys ahead of the chain, in memory and as a .sal's deflated channel 0, read whole,
    by window and by the Open Capture probe: the chain behind three is read in four passes,
    and one behind four or more is refused naming the passes, the candidates tried and where
    the longest breaks."""
    data, at = _decoyed(decoys)
    edges = _edges()
    window = (int(edges[600]), int(edges[900]))
    want = edges[(edges > window[0]) & (edges < window[1])]
    reads = [("whole", lambda: saleae_v3.read_bytes(data, label="ch"), edges)] + [
        (kind, read, want) for kind, read in _window_reads(data, window)]
    path = _sal(tmp_path, data, _blob("minimal"))
    for kind, read, expected in reads:
        if decoys <= 3:
            got = read()
            assert np.array_equal(got.samples, expected) and got.notes == [], kind
            assert got.read.chain.start == at, kind
        else:
            with pytest.raises(saleae_binary.MalformedSaleaeV3, match=_REFUSED):
                read()
    for w in (None, window):
        with import_notes.collect():
            if decoys <= 3:
                saleae_sal.load_capture(path, 0, 1, window=w, max_bytes=0)
            else:
                with pytest.raises(saleae_binary.MalformedSaleaeV3, match="digital ch0: "):
                    saleae_sal.load_capture(path, 0, 1, window=w, max_bytes=0)
    notes = probe.probe([path]).notes
    assert any(n.startswith("digital ch0: could not decode") for n in notes) == (decoys > 3)


def _blockless_decoyed(decoys: int) -> bytes:
    """A Logic 2 chain behind `decoys` zero runs, each one group of candidates whose reading
    breaks at its first header."""
    e = np.arange(1, 100_001, dtype=np.int64) * 3
    chain = saleae_binary.build_logic2_channel_v3(False, e, sample_rate_hz=25e6,
                                                  unix_ms=1700000000123, frac_ms=0.3,
                                                  capture_end=int(e[-1]) + 5)
    return chain[:41] + (bytes(8) + b"\x01" * 18 + b"\xff" * 4) * decoys + chain[41:]


@pytest.mark.parametrize("decoys", [4, 5, 6])
def test_a_chain_behind_decoys_that_break_at_their_first_header_is_refused_naming_the_passes(
        decoys):
    data = _blockless_decoyed(decoys)
    for src in (saleae_v3.BytesSource(data), _stream(data)):
        with pytest.raises(saleae_binary.MalformedSaleaeV3,
                           match=r"^ch: .*no transition-block chain found in the search's 4 "
                                 r"passes; none of the 4 candidates tried \(offsets [\d,]+ to "
                                 r"[\d,]+\) reads a block"):
            saleae_v3.walk_headers(src, "ch")


def _block_offsets(data: bytes, chain) -> list:
    """(A_start, B_end, header offset) of each block of `chain`."""
    out, x, src = [], chain.start, saleae_v3.BytesSource(data)
    for blk in saleae_v3.blocks(src, chain):
        out.append((blk.a_start, blk.b_end, x))
        x += _HDR.size + blk.count
        src.seek(x)
    return out


def _failing_at(size: int, at: int):
    """A StreamSource class whose streams of `size` bytes fail with zlib.error on a read
    past byte `at`, losing that read, as an inflating stream does."""
    class Failing(saleae_v3.StreamSource):
        def read(self, n):
            if self.size == size and self._fh.tell() + n > at:
                raise zlib.error("invalid stored block lengths")
            return super().read(n)
    return Failing


@pytest.mark.parametrize("decoys", range(4))
@pytest.mark.parametrize("where", ["before", "inside", "after"])
def test_a_stream_error_behind_decoys_reads_the_window_with_a_note_only_after_it(
        decoys, where, tmp_path, monkeypatch):
    """A .sal's channel 0 whose stream fails before, inside or after the window, three
    reads of the search from it, with the chain behind decoys: a walk the stream cut is not
    a broken one, so the chain is found, and the window is read with a note when the failure
    is after it and refused, naming the sample, when it is not."""
    edges = _long_edges()
    data, at = _decoyed(decoys, edges)
    window = (int(edges[20_000]), int(edges[30_000]))
    offs = _block_offsets(data, saleae_v3.walk_headers(saleae_v3.BytesSource(data)))
    inside = [x for a, b, x in offs if a < window[1] and b > window[0]]
    margin = 3 * saleae_v3.SEARCH_READ
    fail_at = {"before": inside[0] - margin, "inside": (inside[0] + inside[-1]) // 2,
               "after": inside[-1] + margin}[where]
    path = _sal(tmp_path, data, saleae_binary.build_channel_v3(
        False, edges, chunk_size=64, capture_end=int(edges[-1]) + 3))
    monkeypatch.setattr(saleae_v3, "StreamSource", _failing_at(len(data), fail_at))
    with import_notes.collect() as notes:
        if where == "after":
            got = saleae_sal.load_capture(path, 0, 1, window=window, max_bytes=0)
            assert got.clock_edges.size == ((edges > window[0]) & (edges < window[1])).sum()
            assert any("digital ch0: the capture cannot be read past sample" in str(n)
                       for n in notes), list(notes)
        else:
            with pytest.raises(ValueError, match=r"digital ch0 cannot be read past sample "
                                                 r"[\d,]+ .*, inside the window"):
                saleae_sal.load_capture(path, 0, 1, window=window, max_bytes=0)


# ---- a preamble or a header across the search's reads -------------------------------------


def _cut_logic_chain(first_block: int) -> bytes:
    """A Logic-shaped blob whose first block is at `first_block` and whose preamble states
    32 blocks where 29 are present."""
    edges = np.arange(5, 5 * 232, 5, dtype=np.uint64)
    full = saleae_binary.build_logic2_channel_v3(False, edges, sample_rate_hz=_RATE,
                                                 unix_ms=1, frac_ms=0.5,
                                                 capture_end=5 * 232, block_deltas=8)
    meta = full[16:41]
    filler = b"\xff" * (first_block - 51)
    return _MAGIC + meta + filler + struct.pack("<BQB", 0, 32 * 256, 0) + full[51:]


def _cut_chain_misses(firsts):
    missed = []
    for first in firsts:
        data = _cut_logic_chain(first)
        for kind, src in (("bytes", saleae_v3.BytesSource(data)), ("stream", _stream(data))):
            chain = saleae_v3.walk_headers(src, "ch")
            if (chain.start, chain.notes("ch")) != (
                    first, ["ch: the header states 32 blocks, 29 are present; the channel "
                            "may be cut short or damaged"]):
                missed.append((first, kind, chain.start, chain.notes("ch")))
    return missed


def test_a_cut_chain_is_noted_wherever_its_preamble_falls_against_the_reads(monkeypatch):
    """Reads of 37 bytes: a first block at each of 202 consecutive offsets
    puts the preamble and the first header across a read boundary in every way, and every
    reader states the blocks present against those the preamble states."""
    monkeypatch.setattr(saleae_v3, "SEARCH_READ", 37)
    missed = _cut_chain_misses(range(51, 51 + 202))
    assert not missed, missed[:4]


@pytest.mark.parametrize("around", [65_508, 65_508 + (4 << 20)])
def test_a_cut_chain_is_noted_with_its_first_block_near_64_kib_and_4_mib_past(around):
    missed = _cut_chain_misses(range(around - 20, around + 31))
    assert not missed, missed[:4]


def test_the_refusal_names_no_block_count():
    data = _damaged(_blob("logic"), 40, "zeros", "end")
    with pytest.raises(saleae_binary.MalformedSaleaeV3) as caught:
        saleae_v3.read_bytes(data)
    assert not re.search(r"\d+ blocks", str(caught.value))


# Each refusal of a chain search, and the words of the user guide's list that state it.
_REFUSALS = [
    (lambda: _damaged(_blob("logic"), 40, "zeros", "end"),
     r"no block chain tiles the blob( in the search's 4 passes)?; of the [\d,]+ candidates? tried \(offsets? [\d, to]+\), "
     r"the longest, from offset [\d,]+, breaks at offset [\d,]+: ",
     "the byte offset where the longest of the possible chains it tried breaks"),
    (lambda: _MAGIC + b"\xff" * 4096, "no self-consistent transition-block chain found",
     "that none was found"),
    (lambda: _decoyed(4)[0], r"no block chain tiles the blob in the search's 4 passes; ",
     "the search stopped after its four passes"),
    (lambda: _blockless_decoyed(4), r"no transition-block chain found in the search's 4 passes; ",
     "the search stopped after its four passes"),
]


def test_each_refusal_names_the_channel_and_why():
    """A chain that breaks names the candidates tried and the offset where the longest
    breaks; a blob where no chain starts says none was found; a blob with candidates left
    after the last pass says the search made its passes."""
    for data, why, _guide in _REFUSALS:
        with pytest.raises(saleae_binary.MalformedSaleaeV3) as caught:
            saleae_v3.walk_headers(saleae_v3.BytesSource(data()), "digital ch3")
        assert str(caught.value).startswith("digital ch3: "), str(caught.value)
        assert re.search(why, str(caught.value)), str(caught.value)


def test_the_user_guide_lists_each_refusal_and_the_four_pass_rule():
    """The user guide's paragraph on a refused version-3 channel states each refusal and the
    number of passes the search makes."""
    from pathlib import Path
    guide = " ".join((Path(__file__).resolve().parents[1] / "docs" / "USER_GUIDE.md")
                     .read_text(encoding="utf-8").split())
    assert saleae_v3.SEARCH_PASSES == 4
    for _data, _why, words in _REFUSALS:
        assert words in guide, words
    assert "searched for its chain at most four times" in guide
