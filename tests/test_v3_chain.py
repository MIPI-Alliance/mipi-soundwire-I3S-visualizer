"""One v3 chain walker: every block of a version-3 digital blob is checked the same way,
whether it lies before, inside or after a window, and the whole read, the in-memory window and
the streamed window give one answer per file.

The family dimensions (tests/format_readers.py builds the blobs): the writer (`logic`: metadata
and a stated block count; `minimal`: neither), the channel (the clock, 13 blocks; the data line,
7), the block damaged or cut, the damage (a level xor 1 / 0xFF / 2 / 0x100; a body byte xor 0x01
/ 0x80, or an over-long code; a cut at every block boundary and inside a run), and the read
(whole; a streamed window in blocks 0, 3, 6, 10 and at the capture's end; the in-memory
window)."""
from __future__ import annotations

import format_readers as fr
import numpy as np
import pytest
from v3_oracle import decode_v3_deltas

from swi3s_studio.ingest import probe, saleae_binary, saleae_sal

CLK = fr.edges(5, 400, 3, 300)
END = int(CLK[-1]) + 1000
DAT = fr.edges(6, 200, 20, 600)
DAT = DAT[DAT < END - 10]
WINDOWS = {f"win{j}": (int(CLK[j * 32 + 3]) - 1, int(CLK[j * 32 + 3]) + 3999)
           for j in (0, 3, 6, 10)}
WINDOWS["win_end"] = (int(CLK[-40]), END)
WRITERS = ("logic", "minimal")


def _members(writer: str):
    logic = writer == "logic"
    return [fr.blob(False, CLK, END, logic=logic), fr.blob(True, DAT, END, logic=logic)]


def _replace(members, ch, data):
    out = list(members)
    out[ch] = data
    return out


def _blob_answer(data: bytes, window):
    """The in-memory whole read of `data`, restricted to `window` as a window read gives it."""
    (samples, initial), _notes = fr.read_blob(data)
    s = np.asarray(samples, dtype=np.uint64)
    s0, s1 = window
    return s[(s > s0) & (s < s1)].tolist(), bool(initial) ^ bool(int(np.count_nonzero(s <= s0)) & 1)


def _nblocks(writer, ch):
    return len(fr.headers(_members(writer)[ch]))


LEVEL_CASES = [(w, ch, k, m) for w in WRITERS for ch in (0, 1)
               for k in range(min(13, _nblocks(w, ch))) for m in fr.LEVEL_MUTATIONS]


@pytest.mark.parametrize("writer, ch, k, mutation", LEVEL_CASES,
                         ids=[f"{w}-ch{c}-blk{k}-{m}" for w, c, k, m in LEVEL_CASES])
def test_v3_levels(tmp_path, writer, ch, k, mutation):
    """A block level that contradicts the transitions before it, or is not 0 or 1, is named in
    one note, and the line is read at the level most blocks give, by every read."""
    good = _members(writer)
    bad = _replace(good, ch, fr.with_level(good[ch], k, mutation))
    p_good, p_bad = fr.sal(tmp_path, good, "good.sal"), fr.sal(tmp_path, bad, "bad.sal")
    fails = []
    for name, w in [("whole", None)] + list(WINDOWS.items()):
        want, _ = fr.load(p_good, w)
        got, notes = fr.load(p_bad, w)
        if got != want or not fr.has(notes, "block levels"):
            fails.append((name, got == want, notes))
    for name, w in WINDOWS.items():
        want_b, _ = fr.read_blob(good[ch], w)
        got_b, notes = fr.read_blob(bad[ch], w)
        if got_b != want_b or not fr.has(notes, "block levels"):
            fails.append((f"memory-{name}", got_b == want_b, notes))
    assert not fails


@pytest.mark.parametrize("damaged, nblocks, majority_is_true, contradicting", [
    ((0, 1), 13, True, 2),       # two of thirteen: the majority is the true level
    ((0, 1), 4, False, 2),       # a tie: block 0's level, here the damaged one
    ((1, 2), 3, False, 1),       # two of three: the majority, here the damaged one
])
def test_v3_levels_majority(damaged, nblocks, majority_is_true, contradicting):
    """The line's initial level is the one most block levels imply; a tie goes to block 0's."""
    s = CLK[:nblocks * 32 - 1]
    data = fr.blob(False, s, int(s[-1]) + 10, logic=False)
    assert len(fr.headers(data)) == nblocks
    for k in damaged:
        data = fr.with_level(data, k, "xor1")
    (samples, initial), notes = fr.read_blob(data)
    assert samples == s.tolist()
    assert initial is (not majority_is_true)
    assert notes[0].startswith(f"{contradicting} of {nblocks} block levels")


CUT_CASES = [(w, ch, k) for w in WRITERS for ch in (0, 1) for k in range(1, _nblocks(w, ch))]


@pytest.mark.parametrize("writer, ch, k", CUT_CASES,
                         ids=[f"{w}-ch{c}-at{k}" for w, c, k in CUT_CASES])
def test_v3_cut_at_a_boundary(tmp_path, writer, ch, k):
    """A member cut at a block boundary tiles, so only its header's stated block count or the
    other channel's end shows the cut: every read names it."""
    good = _members(writer)
    cut = good[ch][:fr.headers(good[ch])[k].offset]
    p = fr.sal(tmp_path, _replace(good, ch, cut))
    fails = []
    for name, w in (("whole", None), ("win3", WINDOWS["win3"]), ("win_end", WINDOWS["win_end"])):
        got, notes = fr.load(p, w)
        if got[0] != "REFUSED" and not (fr.has(notes, "states", "blocks")
                                        or fr.has(notes, "ends at sample")):
            fails.append((name, notes))
    assert not fails


def _stated_notes(tmp_path, stated, *, nblocks_cut=0):
    good = _members("logic")
    clk = fr.blob(False, CLK, END, stated=stated)
    if nblocks_cut:
        clk = clk[:fr.headers(clk)[-nblocks_cut].offset]
    return {name: fr.load(fr.sal(tmp_path, [clk, good[1]], f"{name}.sal"), w)[1]
            for name, w in (("whole", None), ("win3", WINDOWS["win3"]))}


def test_v3_cut_at_a_boundary_stated_below(tmp_path):
    """An intact chain longer than its header states is named."""
    for notes in _stated_notes(tmp_path, 12 * 256).values():
        assert fr.has(notes, "states 12 blocks, 13 are present")


def test_v3_cut_at_a_boundary_stated_above(tmp_path):
    for notes in _stated_notes(tmp_path, 20 * 256).values():
        assert fr.has(notes, "states 20 blocks, 13 are present")


def test_v3_cut_at_a_boundary_stated_not_256(tmp_path):
    """A block-count field that is not a whole number of blocks is named, and nothing else."""
    for notes in _stated_notes(tmp_path, 13 * 256 + 7).values():
        assert fr.has(notes, f"reads {13 * 256 + 7}, not a whole number of blocks")
        assert len(notes) == 1


@pytest.mark.parametrize("writer", WRITERS)
def test_v3_cut_at_a_boundary_intact(tmp_path, writer):
    """An intact pair whose chains end together and agree with their stated counts has no
    note, by any read."""
    p = fr.sal(tmp_path, _members(writer))
    for w in [None] + list(WINDOWS.values()):
        got, notes = fr.load(p, w)
        assert got[0] != "REFUSED" and notes == []


@pytest.mark.parametrize("writer", WRITERS)
def test_v3_cut_at_a_boundary_empty_channel(tmp_path, writer):
    """A never-toggling channel's chain ends at sample 0 and states no end: no note."""
    logic = writer == "logic"
    p = fr.sal(tmp_path, [fr.blob(False, CLK, END, logic=logic),
                          fr.blob(True, [], 0, logic=logic)])
    for w in [None] + list(WINDOWS.values()):
        got, notes = fr.load(p, w)
        assert got[0] != "REFUSED" and notes == [] and got[1] == [] and got[3] is True


def test_probe_names_a_cut_channel(tmp_path):
    """The Open Capture probe names what the loader names about a cut chain, and nothing for
    an intact one."""
    good = _members("logic")
    assert probe.probe([fr.sal(tmp_path, good, "good.sal")]).notes == []
    cut = good[0][:fr.headers(good[0])[2].offset]
    p = fr.sal(tmp_path, [cut, good[1]], "cut.sal")
    pr = probe.probe([p])
    _got, loaded = fr.load(p)
    assert fr.has(pr.notes, "states 13 blocks, 2 are present")
    assert fr.has(pr.notes, "ends at sample")
    assert set(pr.notes) <= set(loaded)


def _window_block(writer, ch):
    return 7 if _nblocks(writer, ch) > 9 else _nblocks(writer, ch) - 2


DAMAGE_CASES = [(w, ch, tag, ks, kind) for w in WRITERS for ch in (0, 1)
                for tag, ks in ([(f"before{k}", (k,)) for k in range(_window_block(w, ch))]
                                + [("after", (_window_block(w, ch) + 1,)),
                                   ("both", (0, _window_block(w, ch) + 1)),
                                   ("two_before", (1, 3))])
                for kind in ("^01", "^80", "overlong")]


@pytest.mark.parametrize("writer, ch, tag, ks, kind", DAMAGE_CASES,
                         ids=[f"{w}-ch{c}-{t}-{k}" for w, c, t, _ks, k in DAMAGE_CASES])
def test_v3_damage_outside_the_window(tmp_path, writer, ch, tag, ks, kind):
    """A block that fails outside the window, before or after it, is named and the window is
    read as the intact file reads it; the whole read refuses it."""
    good = _members(writer)
    wb = fr.headers(good[ch])[_window_block(writer, ch)]
    window = (wb.a + 1, wb.a + (wb.b - wb.a) // 2)
    want, _ = fr.load(fr.sal(tmp_path, good, "good.sal"), window)
    fails, tried = [], 0
    for rep in range(3):
        data = good[ch]
        for k in ks:
            data = fr.with_body_damage(data, k, kind, seed=rep * 31 + k)
        p = fr.sal(tmp_path, _replace(good, ch, data), f"bad{rep}.sal")
        whole, _ = fr.load(p)
        if whole[0] != "REFUSED":
            continue                       # the damage left a chain that decodes: not this family
        tried += 1
        got, notes = fr.load(p, window)
        if got != want or not fr.has(notes, "not decode"):
            fails.append((rep, got == want, notes))
    assert tried and not fails


def _wrap_blob(prefix: int) -> bytes:
    """One block whose deltas each fit int64 and whose sum passes 2**64, stated as the sum
    modulo 2**64; `prefix` one-sample deltas come first."""
    d62 = 1 << 62
    return fr.blob(False, [], prefix + 5, logic=False, block=1 << 30,
                   deltas=[1] * prefix + [d62] * 4 + [5])


@pytest.mark.parametrize("prefix", [0, saleae_sal._STREAM_CHUNK + 3],
                         ids=["one_chunk", "split_across_chunks"])
def test_v3_sum_cannot_wrap(tmp_path, prefix):
    """A block whose deltas sum past 2**63 is refused by every read, however the stream is
    cut into chunks."""
    bad = _wrap_blob(prefix)
    p = fr.sal(tmp_path, [fr.blob(False, CLK, END, logic=False), bad])
    results = {"whole": fr.load(p)[0], "window": fr.load(p, (0, 1000))[0],
               "memory": fr.read_blob(bad)[0], "memory-window": fr.read_blob(bad, (0, 1000))[0]}
    assert all(r[0] == "REFUSED" for r in results.values()), results


AGREE_CASES = [(w, f, j) for w in WRITERS for f in ("intact", "level0", "level3", "level6",
                                                     "level10")
               for j in WINDOWS]


@pytest.mark.parametrize("writer, file, window", AGREE_CASES,
                         ids=[f"{w}-{f}-{j}" for w, f, j in AGREE_CASES])
def test_v3_reads_agree(tmp_path, writer, file, window):
    """The whole read, the in-memory window and the streamed window give one answer per file,
    and the same notes."""
    members = _members(writer)
    if file != "intact":
        members = _replace(members, 0, fr.with_level(members[0], int(file[5:]), "xor1"))
    p = fr.sal(tmp_path, members)
    w = WINDOWS[window]
    whole, whole_notes = fr.load(p)
    streamed, streamed_notes = fr.load(p, w)
    assert streamed == fr.restrict(whole, w)
    assert streamed_notes == whole_notes
    got, notes = fr.read_blob(members[0], w)
    assert list(got) == list(_blob_answer(members[0], w))
    assert ("intact" == file) is (notes == [])


def test_build_channel_v3_stamps_every_block_level():
    """The minimal writer stamps each block's true level, as the Logic writer does."""
    s = CLK[:200]
    for initial in (False, True):
        hs = fr.headers(saleae_binary.build_channel_v3(initial, s, chunk_size=32))
        assert [h.level for h in hs] == [int(initial) ^ ((32 * i) & 1) for i in range(len(hs))]
        hs = fr.headers(saleae_binary.build_channel_v3(initial, s, chunk_size=31))
        assert [h.level for h in hs] == [int(initial) ^ ((31 * i) & 1) for i in range(len(hs))]


def _sweep_codes():
    """digits 1..12 x the MSB byte class x the interior fill x 20 seeded codes."""
    rng = np.random.default_rng(32)
    classes = {"40-7F": (0x40, 0x80), "80-BF": (0x80, 0xC0), "C0-FF": (0xC0, 0x100)}
    for digits in range(1, 13):
        for msb, (lo, hi) in classes.items():
            for fill in ("0x80", "0xFF", "rand"):
                for _ in range(20):
                    if digits == 1:
                        yield (digits, msb, fill), bytes([int(rng.integers(0, 0x40))])
                        continue
                    inter = {"0x80": [0x80] * (digits - 2), "0xFF": [0xFF] * (digits - 2),
                             "rand": [int(x) for x in rng.integers(0x80, 0x100, digits - 2)]}
                    yield (digits, msb, fill), bytes(
                        [int(rng.integers(lo, hi))] + inter[fill] + [int(rng.integers(0, 0x80))])


def test_v3_decoder_against_oracle():
    """The native decoder equals the scalar oracle on every code whose deltas fit int64 and
    raises on every other, over 2,160 codes."""
    from swi3s_studio.ingest import saleae_v3
    fails, n = [], 0
    for key, c in _sweep_codes():
        n += 1
        want = decode_v3_deltas(c, 0, len(c))
        try:
            got = [int(x) for x in saleae_v3.decode_deltas(c)]
        except saleae_binary.MalformedSaleaeV3:
            got = None
        if (got is None) is not (max(want) >= 1 << 63) or (got is not None and got != want):
            fails.append((key, c.hex(), want, got))
    assert n == 2160 and not fails, (len(fails), fails[:5])
