"""Version-3 and version-4 <SALEAE> digital blobs (one format under two version numbers): one
walker of the block chain, and the one decode every read of such a blob goes through, whole or
by window, from bytes in memory or from a zip member's stream.

Layout (little-endian)::

    0   char[8]  "<SALEAE>"
    8   u32      version  (3 or 4)
    12  u32      type     (100, digital)
    16  ...      variable metadata (none in a minimal blob; a Logic-written one ends in the
                 preamble [u8 0, u64 blocks*256, u8 0] directly before the first block)
    ..  block:   u64 A_start | u64 B_end | u16 level | u64 byte_count | delta codes
    ..  block:   ...

Each block holds the deltas of its transitions as base-128 codes (``delta - 1``, big-endian
digits, the MSB plus 0x40, interior digits plus 0x80, the terminal digit raw; a value below 0x40
is one byte). `level` is the line state at the block's first delta. The first block starts at
sample 0, each starts where the one before ends, and the last delta of the chain is the gap to
the capture's end, which is not a transition. The first block is the start of the first
candidate (a zero qword) whose chain tiles the blob exactly, among the candidates of the first
`SEARCH_PASSES` groups (candidates at consecutive offsets are one group).

Every block is checked the same way, wherever it lies relative to a window:

- tiling and chaining (:func:`walk_headers`);
- the exact span: an int64 cumulative sum of its deltas, every partial sum positive, the
  total equal to ``B_end - A_start``;
- the level: the line's initial level is the one most block levels imply (``level ^ parity of
  the transitions before the block``), a tie going to the first block whose level is 0 or
  1 (to 0 when none is); each level that is not 0 or 1 or contradicts it is counted in one
  note, and the line is read;
- the end: the preamble's stated block count is compared with the blocks present, either way;
  a count that is not a multiple of 256 is noted; a chain ending at sample 0 states no end.

A block that fails outside a window is named and the window is read; inside it, or in a whole
read, it is refused (:class:`saleae_binary.MalformedSaleaeV3`). After a failed block the level
is taken afresh from the blocks that follow it.
"""
from __future__ import annotations

import re
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional, Protocol, Tuple

import numpy as np
import swi3score

from . import saleae_binary
from .saleae_binary import (
    SALEAE_MAGIC,
    V3_LIKE_VERSIONS,
    V3_TYPE_DIGITAL,
    MalformedSaleaeV3,
    UnsupportedSaleaeVersion,
)
from .saleae_binary import V3_BLOCK_HEADER as BLOCK_HEADER
from .saleae_binary import V3_MAX_CODE_BYTES as _MAX_CODE_BYTES

# Each pass of the chain search reads the blob in order, `SEARCH_READ` bytes at a time. A
# read the stream fails in is lost, so a walk the stream cuts loses at most that many bytes.
SEARCH_READ = 1 << 12
# The passes the chain search makes at most, each walking one group of candidates.
SEARCH_PASSES = 4
# Delta-run bytes decoded at a time, whatever the block's size: a block can be a whole channel.
STREAM_CHUNK = 1 << 18
# What reading an inflating zip member raises when its stream is damaged.
STREAM_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, OSError)
_PREAMBLE = 10
_FIRST_BLOCKS = 8
_ZERO_QWORD = bytes(8)
_NONZERO = re.compile(rb"[^\x00]")
# A preamble stating one block, then the zero A_start and B_end of an empty first block.
_ONE_EMPTY_BLOCK = b"\x00" + (256).to_bytes(8, "little") + b"\x00" + bytes(16)
_NO_CHAIN = "no self-consistent transition-block chain found (unrecognised version-3 layout)"
# Buckets a chain's BlockIndex keeps: on reaching twice this, adjacent buckets merge in pairs.
_INDEX_BUCKETS = 1 << 12


class Source(Protocol):
    """A blob read from its start: `size` bytes, read in order and repositioned by seek."""
    size: int

    def read(self, n: int) -> bytes: ...

    def seek(self, pos: int) -> object: ...


class BytesSource:
    """A blob in memory; a read is a view of it, not a copy."""

    def __init__(self, data) -> None:
        self._mv = memoryview(data).cast("B")
        self.size = len(self._mv)
        self._pos = 0

    def read(self, n: int):
        out = self._mv[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def seek(self, pos: int) -> None:
        self._pos = int(pos)


class StreamSource:
    """A zip member's stream (`fh`, opened by ZipFile.open) of `size` inflated bytes."""

    def __init__(self, fh, size: int) -> None:
        self._fh = fh
        self.size = int(size)

    def read(self, n: int) -> bytes:
        return self._fh.read(n)

    def seek(self, pos: int) -> None:
        self._fh.seek(pos)


def stream_reason(exc: BaseException) -> str:
    """The note wording for a zip member read that failed with `exc`."""
    return f"the archive member cannot be read ({type(exc).__name__}: {exc})"


class BlockIndex:
    """A chain as consecutive buckets of whole blocks: bucket `i` covers samples
    ``[ends[i-1], ends[i]]`` (bucket 0 from sample 0) and holds ``cum[i] - cum[i-1]``
    delta-run bytes. Built one block header at a time (:meth:`add`), under
    ``2 * _INDEX_BUCKETS`` buckets whatever the chain's length."""

    __slots__ = ("ends", "cum", "_e", "_b", "_per", "_n", "_acc", "_end")

    def __init__(self) -> None:
        self._e: List[int] = []
        self._b: List[int] = []
        self._per = 1                     # blocks per bucket
        self._n = 0                       # blocks in the open bucket
        self._acc = 0
        self._end = 0
        self.ends = np.zeros(0, dtype=np.uint64)
        self.cum = np.zeros(0, dtype=np.int64)

    def add(self, b_end: int, nbytes: int) -> None:
        self._acc += int(nbytes)
        self._end = int(b_end)
        self._n += 1
        if self._n == self._per:
            self._close()

    def _close(self) -> None:
        self._e.append(self._end)
        self._b.append(self._acc)
        self._n = self._acc = 0
        if len(self._e) >= 2 * _INDEX_BUCKETS:
            self._e = self._e[1::2]
            self._b = [x + y for x, y in zip(self._b[0::2], self._b[1::2])]
            self._per *= 2

    def finish(self) -> "BlockIndex":
        if self._n:
            self._close()
        self.ends = np.asarray(self._e, dtype=np.uint64)
        self.cum = np.cumsum(np.asarray(self._b, dtype=np.int64))
        self._e, self._b = [], []
        return self

    def bytes_overlapping(self, s0: int, s1: int) -> int:
        """Delta-run bytes of the buckets ending after `s0` and starting before `s1`."""
        if self.ends.size == 0 or s1 <= s0:
            return 0
        first = int(np.searchsorted(self.ends, np.uint64(max(0, s0)), side="right"))
        stop = 1 + int(np.searchsorted(self.ends[:-1], np.uint64(s1), side="left"))
        if stop <= first:
            return 0
        return int(self.cum[stop - 1]) - (int(self.cum[first - 1]) if first else 0)


@dataclass(frozen=True)
class Block:
    """One block header; :func:`blocks` leaves the source at its delta run."""
    index: int
    a_start: int
    b_end: int
    level_field: int
    count: int


@dataclass
class Chain:
    """A located chain, from its headers alone. `stated_raw` is the preamble's block-count
    field (None without a preamble) and `stated_blocks` that field over 256 when it is a
    multiple of it. `unreadable` is ``(readable_end, reason)`` for a stream that cannot be
    read to its end: the chain is the blocks walked before it broke, and the samples up to
    `readable_end` were read."""
    start: int
    end_sample: int
    blocks: int
    stated_raw: Optional[int]
    stated_blocks: Optional[int]
    largest_run: int
    index: BlockIndex
    unreadable: Optional[Tuple[int, str]] = None

    def notes(self, label: str) -> List[str]:
        """The import warnings the headers alone give: a stated block count other than the
        blocks present, or one that is not a whole number of blocks."""
        if self.stated_raw is None:
            return []
        if self.stated_blocks is None:
            return [_named(label, f"the block-count field reads {self.stated_raw}, not a "
                                  f"whole number of blocks; the channel's length is not "
                                  f"checked")]
        if self.stated_blocks != self.blocks:
            return [_named(label, f"the header states {self.stated_blocks:,} blocks, "
                                  f"{self.blocks:,} are present; the channel may be cut short "
                                  f"or damaged")]
        return []


def _named(label: str, text: str) -> str:
    return f"{label}: {text}" if label else text


def ends_note(ends: List[Tuple[str, int]]) -> Optional[str]:
    """:func:`saleae_binary.ends_note` of chains' end samples; a chain ending at sample 0
    (a channel that never toggles) states no end."""
    return saleae_binary.ends_note([(label, e if e > 0 else None) for label, e in ends],
                                   lambda e: f"sample {int(e):,}")


def _check_head(head, label: str) -> None:
    if len(head) < 16 or bytes(head[:8]) != SALEAE_MAGIC:
        raise ValueError(f"{label or 'data'}: not a Saleae binary capture (bad identifier)")
    version, ctype = struct.unpack_from("<II", head, 8)
    if version not in V3_LIKE_VERSIONS:
        raise UnsupportedSaleaeVersion(version, label)
    if ctype != V3_TYPE_DIGITAL:
        raise ValueError(f"{label or 'data'}: not a digital channel (type={ctype})")


def _candidates(buf: bytes, lo: int, hi: int, base: int) -> Iterator[int]:
    """The offsets r in [lo, hi) of `buf` (blob bytes from offset `base`) a chain can start
    at, ascending: the eight bytes at r are zero (A_start 0) and the eight after them are not
    (B_end past sample 0), or the sixteen at r are zero and r is the first position the
    prefix allows a block, blob offset 16 or directly after a preamble stating one block (an
    empty first block). `buf` holds the ten bytes before each r and the block header at it."""
    first = 16 - base
    empty = -1                          # the next empty first block after a preamble
    pos = lo
    while pos < hi:
        found = []
        o = buf.find(_ZERO_QWORD, pos, hi + 7)
        if 0 <= o < hi:
            m = _NONZERO.search(buf, o)
            r = max(o, (len(buf) if m is None else m.start()) - 15)
            if r < hi:
                found.append(r)
        if pos <= first < hi and buf[first:first + 16] == bytes(16):
            found.append(first)
        if empty < pos:
            p = buf.find(_ONE_EMPTY_BLOCK, max(0, pos - _PREAMBLE), hi + 16)
            empty = p + _PREAMBLE if 0 <= p < hi - _PREAMBLE else hi
        if empty < hi:
            found.append(empty)
        if not found:
            return
        pos = min(found)
        yield pos
        pos += 1


def _stated(buf: bytes, r: int, offset: int) -> Optional[int]:
    """The block-count field of the preamble directly before blob offset `offset` (`buf`
    position `r`), None when no preamble stands there."""
    if offset - _PREAMBLE < 16 or buf[r - _PREAMBLE] != 0 or buf[r - 1] != 0:
        return None
    return int.from_bytes(buf[r - _PREAMBLE + 1:r - 1], "little")


class _Walk:
    """One candidate chain from blob offset `start`: its last block's A_start and B_end,
    blocks walked, largest delta run, the preamble's block-count field, its blocks'
    (B_end, byte count), held as `first` until `_FIRST_BLOCKS`, then as a BlockIndex, and
    the offset of the block header it expects next (`at`)."""
    __slots__ = ("start", "raw", "prev_a", "prev_b", "n", "big", "first", "index", "at",
                 "open")

    def __init__(self, start: int, raw: Optional[int]) -> None:
        self.start, self.raw, self.at, self.open = start, raw, start, True
        self.prev_a = self.prev_b = self.n = self.big = 0
        self.first: List[Tuple[int, int]] = []
        self.index: Optional[BlockIndex] = None

    def add(self, a: int, b: int, cnt: int) -> None:
        self.prev_a, self.prev_b, self.n, self.big = a, b, self.n + 1, max(self.big, cnt)
        if self.index is not None:
            self.index.add(b, cnt)
        elif len(self.first) < _FIRST_BLOCKS:
            self.first.append((b, cnt))
        else:
            self.index = BlockIndex()
            for b_end, nbytes in self.first + [(b, cnt)]:
                self.index.add(b_end, nbytes)
            self.first = []

    def chain(self) -> Chain:
        index = self.index if self.index is not None else BlockIndex()
        for b_end, nbytes in self.first:
            index.add(b_end, nbytes)
        raw = self.raw
        return Chain(self.start, int(self.prev_b), self.n, raw,
                     None if raw is None or raw % 256 else raw // 256, self.big, index.finish())


@dataclass
class _Ended:
    """A walk that did not tile: the offset it ended at and why, and whether the stream cut
    it (`readable`: the sample it was read to) rather than its headers breaking it."""
    walk: _Walk
    at: int
    why: str
    cut: bool
    readable: int = 0


class _Pass:
    """One forward read of a blob from its start, walking one group of candidates.

    The candidates (:func:`_candidates`) at consecutive offsets are one group, the readings
    of one header a byte apart; the pass walks the candidates of group `skip` (counted from
    0 in start order) together, walks that meet at one header going on as the one that
    started first, and notes whether a later group exists (`more`). It reads the blob to its
    end, so a stream that cannot be read to its end sets `exc` whatever the walks found,
    except that a pass before the last whose walks have all broken stops once the next group
    is found."""

    def __init__(self, source: Source, label: str, skip: int) -> None:
        self.label, self.size = label, source.size
        self.walks: List[_Walk] = []
        self.tiled: Optional[_Walk] = None                 # the first-starting walk that tiles
        self.ended: List[_Ended] = []
        self.more = False
        self.exc: Optional[BaseException] = None
        self.end = 0
        self._read(source, skip)

    def _end(self, w: _Walk, at: int, why: str) -> None:
        w.open = False
        if why and w.n:
            self.ended.append(_Ended(w, at, why, False))

    def _walk(self, w: _Walk, buf, base: int, stop: int) -> None:
        """Step `w` over the headers `buf` holds, up to offset `stop`."""
        unpack, hdr, size = BLOCK_HEADER.unpack_from, BLOCK_HEADER.size, self.size
        end = min(stop, base + len(buf) - hdr + 1)
        x = w.at
        while x < end:
            a, b, _lvl, cnt = unpack(buf, x - base)
            nxt = x + hdr + cnt
            if w.n == 0 and b == a and nxt != size:
                why = ""                        # a zero run in the metadata, not a block
            elif a != w.prev_b:
                why = "the block header there does not start where the chain's last block ends"
            elif b < a:
                why = "the block header there ends before it starts"
            elif nxt > size:
                why = "the block there runs past the blob's end"
            else:
                w.add(a, b, cnt)
                if nxt == size:
                    w.open = False
                    if self.tiled is None or w.start < self.tiled.start:
                        self.tiled = w
                    return
                if nxt + hdr > size:
                    self._end(w, nxt, "the blob ends inside the block header there")
                    return
                x = nxt
                continue
            self._end(w, x, why)
            return
        w.at = x

    def _advance(self, buf, base: int) -> None:
        """Step the open walks, lowest next header first, over the headers `buf` holds."""
        end = base + len(buf) - BLOCK_HEADER.size
        while True:
            walks = sorted((w for w in self.walks if w.open), key=lambda w: (w.at, w.start))
            if not walks or walks[0].at > end:
                return
            if len(walks) > 1 and walks[1].at == walks[0].at:
                walks[1].open = False           # joins the walk that started first
                continue
            self._walk(walks[0], buf, base, walks[1].at if len(walks) > 1 else self.size)

    def _read(self, source: Source, skip: int) -> None:
        size, hdr = self.size, BLOCK_HEADER.size
        buf, base, scanned = b"", 0, 16
        group, last = -1, -2
        source.seek(0)
        while True:
            if (self.more and skip < SEARCH_PASSES - 1 and self.tiled is None
                    and not any(w.open for w in self.walks)):
                return
            scanning = not self.more and self.tiled is None
            need = min([w.at for w in self.walks if w.open]
                       + ([scanned - _PREAMBLE] if scanning else []), default=size)
            try:
                chunk = source.read(SEARCH_READ)
            except STREAM_ERRORS as e:
                self.exc, chunk = e, b""
            if base == 0 and not buf:
                _check_head(chunk, self.label)
            if not len(chunk):
                break
            end, new_end = base + len(buf), base + len(buf) + len(chunk)
            need = max(need, base)
            if need >= new_end:
                buf, base = b"", new_end
            elif need >= end:
                buf, base = bytes(chunk[need - end:]), need
            else:
                buf, base = bytes(buf[need - base:]) + bytes(chunk), need
            del chunk
            lim = min(new_end, size) - hdr + 1
            if scanning and lim > scanned:
                for r in _candidates(buf, scanned - base, lim - base, base):
                    x = base + r
                    group += x != last + 1
                    last = x
                    if group > skip:
                        self.more = True
                        break
                    if group == skip:
                        self.walks.append(_Walk(x, _stated(buf, r, x)))
                scanned = lim
            self._advance(buf, base)
        self.end = end = base + len(buf)
        if self.exc is None and end < size:
            self.exc = EOFError(f"the stream ends at byte {end:,} of {size:,}")
        for w in self.walks:
            if w.open:
                w.open = False
                if w.n:
                    # A walk the stream cut is read to its last block's end when that block's
                    # run was read.
                    self.ended.append(_Ended(w, w.at, "the stream cannot be read there", True,
                                             int(w.prev_b if w.at <= end else w.prev_a)))


def _tried(starts: List[int]) -> str:
    n = len(starts)
    where = (f"offset {starts[0]:,}" if n == 1
             else f"offsets {starts[0]:,} to {starts[-1]:,}")
    return f"{n:,} candidate{'s' if n != 1 else ''} tried ({where})"


def walk_headers(source: Source, label: str = "") -> Chain:
    """Locate and walk the chain of `source` by its block headers, never decoding a run.

    The search walks the candidates in start order, one group (:class:`_Pass`) per forward
    read of the blob from its start, for at most `SEARCH_PASSES` reads. The chain is the
    first-starting walk whose blocks start at sample 0, chain, and tile the blob exactly; a
    pass that finds one ends the search. Every header is read before anything is decoded,
    so a stream that cannot be read to its end (a damaged deflate stream or checksum) sets
    the chain's `unreadable`, whether or not the chain tiles. A walk the stream cut is not a
    broken one, and the search goes on to the next group; with no walk tiling, the chain is
    the walk with the most blocks, of equals one the stream cut over one that broke, then
    the first-starting.

    Raises ValueError for a blob that is not a digital <SALEAE> one, UnsupportedSaleaeVersion
    for another version, and MalformedSaleaeV3 when no walk tiles the blob in the passes
    made, naming the candidates tried and the offset where the walk with the most blocks
    breaks (or that none was found, when no walk has a block). A refusal with candidates
    left after the last pass names the passes."""
    ended: List[_Ended] = []
    starts: List[int] = []
    exc: Optional[BaseException] = None
    more = False
    for skip in range(SEARCH_PASSES):
        p = _Pass(source, label, skip)
        starts += [w.start for w in p.walks]
        if p.tiled is not None:
            chain = p.tiled.chain()
            if p.exc is not None:
                chain.unreadable = (int(p.tiled.prev_a), stream_reason(p.exc))
            return chain
        ended += p.ended
        exc = exc or p.exc
        more = p.more
        if not more:
            break
    if not ended and more:
        raise MalformedSaleaeV3(label, f"no transition-block chain found in the search's "
                                       f"{SEARCH_PASSES} passes; none of the {_tried(starts)} "
                                       f"reads a block")
    if not ended:
        raise MalformedSaleaeV3(label, _NO_CHAIN)
    best = max(ended, key=lambda e: (e.walk.n, e.cut, -e.walk.start))
    if exc is None:
        bound = f" in the search's {SEARCH_PASSES} passes" if more else ""
        raise MalformedSaleaeV3(label, f"no block chain tiles the blob{bound}; of the "
                                       f"{_tried(starts)}, the longest, from offset "
                                       f"{best.walk.start:,}, breaks at offset {best.at:,}: "
                                       f"{best.why}")
    chain = best.walk.chain()
    chain.unreadable = (best.readable if best.cut else int(best.walk.prev_a),
                        stream_reason(exc))
    return chain


def blocks(source: Source, chain: Optional[Chain] = None) -> Iterator[Block]:
    """The blocks of `source`'s chain (`chain`, or :func:`walk_headers` of it) in order, from
    block 0. After each is yielded the source stands at its delta run, which the consumer
    reads (all of it, or seeks past it) before taking the next. A stream error propagates."""
    chain = walk_headers(source) if chain is None else chain
    source.seek(chain.start)
    for i in range(chain.blocks):
        h = source.read(BLOCK_HEADER.size)
        if len(h) < BLOCK_HEADER.size:
            raise EOFError("the stream ends inside a block header")
        a, b, lvl, cnt = BLOCK_HEADER.unpack(h)
        yield Block(i, a, b, lvl, cnt)


def decode_deltas(buf) -> np.ndarray:
    """The int64 deltas of a run of whole v3 codes; MalformedSaleaeV3 for a delta that does
    not fit int64."""
    try:
        return swi3score.decode_saleae_v3_deltas(buf, 0, len(buf))
    except ValueError as exc:
        raise MalformedSaleaeV3("", f"a delta code too long for int64 ({exc})") from None


def _last_code_end(bb: np.ndarray) -> int:
    """Bytes of `bb`, which starts at a code boundary, up to the end of its last complete
    code (0 when none ends in it). A byte >= 0x80 is inside a code, one below 0x40 ends one,
    and one of 0x40..0x7F starts a code at a boundary and ends it inside one."""
    n = bb.size
    high, low = bb >= 0x80, bb < 0x40
    idx = np.arange(n, dtype=np.int64)
    last = np.maximum.accumulate(np.where(high | low, idx, np.int64(-1)))
    inside_after = (high[np.clip(last, 0, None)] & (last >= 0)) ^ (((idx - last) & 1) != 0)
    inside_before = np.concatenate(([False], inside_after[:-1]))
    ends = np.flatnonzero(low | (~high & ~low & inside_before))
    return int(ends[-1]) + 1 if ends.size else 0


class _Run:
    """What one block's run gave: its transitions, those at or before the window start, and
    those inside the window."""
    __slots__ = ("n", "at_or_before", "kept")

    def __init__(self) -> None:
        self.n = self.at_or_before = self.kept = 0


def _decode_run(source: Source, blk: Block, s0: int, limit: int, le: int,
                sink: Optional[Callable[[np.ndarray], None]]) -> _Run:
    """Decode `blk`'s run from `source`, `STREAM_CHUNK` bytes at a time, cut at the last
    complete code, into absolute positions: ``A_start`` plus the int64 cumulative sum, every
    partial sum positive and none past ``B_end``, the last equal to it, else
    MalformedSaleaeV3. Positions in ``(s0, limit)`` are counted and go to `sink`."""
    out = _Run()
    if blk.b_end >= 1 << 63:
        raise MalformedSaleaeV3("", f"its end sample {blk.b_end:,} passes 2**63")
    base, left, carry = blk.a_start, blk.count, b""
    while left or carry:
        take = min(left, STREAM_CHUNK)
        got = source.read(take) if take else b""
        if len(got) < take:
            raise MalformedSaleaeV3("", "the delta run ends early")
        left -= take
        chunk = carry + bytes(got) if carry else got
        bb = np.frombuffer(chunk, np.uint8)
        used = bb.size
        if left:
            low = bb < 0x40
            used = bb.size - int(np.argmax(low[::-1])) if low.any() else _last_code_end(bb)
            if used == 0 and bb.size > _MAX_CODE_BYTES:
                raise MalformedSaleaeV3("", "a delta code too long for int64")
        carry = bytes(chunk[used:])
        if not used:
            continue
        p = decode_deltas(bb[:used])
        p[0] += base
        np.cumsum(p, out=p)
        if int(p.min()) <= 0:
            raise MalformedSaleaeV3("", "its deltas sum past 2**63 samples")
        base = int(p[-1])
        if base > blk.b_end:
            raise MalformedSaleaeV3("", f"it decodes past its header's end sample "
                                        f"{blk.b_end:,}")
        # Every delta is at least 1, so the positions strictly increase: a range of them is a
        # slice, found by bisection.
        out.n += p.size
        if le > 0:
            out.at_or_before += int(np.searchsorted(p, le, side="right"))
        if int(p[0]) < limit and base > s0:
            sel = p[int(np.searchsorted(p, s0, side="right")):
                    int(np.searchsorted(p, limit, side="left"))]
            out.kept += sel.size
            if sink is not None and sel.size:
                sink(sel)
    if base != blk.b_end:
        raise MalformedSaleaeV3("", f"it decodes to {base - blk.a_start:,} samples, its "
                                    f"header says {blk.b_end - blk.a_start:,}")
    return out


@dataclass
class BadBlock:
    index: int
    a_start: int
    b_end: int
    reason: str


@dataclass
class V3Read:
    """The outcome of :func:`decode`: the line level at sample 0 and at the window's start,
    the transitions passed to the sink, the blocks outside the window that failed, and every
    import warning (each prefixed with the label)."""
    chain: Chain
    initial: bool
    level_at_start: bool
    count: int
    bad: List[BadBlock] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


class _Segment:
    """The blocks from the chain's start, or from the block after a failed one: the level
    votes of their fields and the transitions counted so far."""
    __slots__ = ("start", "votes", "first", "n", "at_or_before", "level")

    def __init__(self, start: int) -> None:
        self.start = start
        self.votes = [0, 0]
        self.first: Optional[int] = None
        self.n = self.at_or_before = 0
        self.level = 0


def decode(source: Source, *, window: Optional[Tuple[int, int]] = None,
           sink: Optional[Callable[[np.ndarray], None]] = None,
           chain: Optional[Chain] = None, label: str = "") -> V3Read:
    """Check and decode every block of `source`'s chain (`chain`, or :func:`walk_headers` of
    it), passing the transitions strictly inside `window` ``(s0, s1)`` (default: all) to
    `sink` as int64 arrays, in order. The chain's last delta (the gap to the capture's end)
    is not a transition. A block that fails outside the window is a :class:`BadBlock` and
    named in a note; one that overlaps the window, or any in a read without one, raises
    MalformedSaleaeV3 naming `label` and the block."""
    chain = walk_headers(source, label) if chain is None else chain
    s0, s1 = (0, 1 << 63) if window is None else (int(window[0]), int(window[1]))
    limit = min(s1, chain.end_sample)
    le = min(s0, chain.end_sample - 1)
    segs = [_Segment(0)]
    fields: List[Tuple[int, int, int, Optional[int]]] = []   # block, A_start, seg, implied
    bad: List[BadBlock] = []
    count = 0
    run_end = chain.start
    failing = (0, 0)                   # (block, sample) a stream error is met at
    try:
        for blk in blocks(source, chain):
            failing = (blk.index, blk.a_start)
            run_end += BLOCK_HEADER.size + blk.count
            seg = segs[-1]
            implied = (blk.level_field ^ seg.n) & 1 if blk.level_field in (0, 1) else None
            if implied is not None:
                seg.votes[implied] += 1
                if seg.first is None:
                    seg.first = implied
            fields.append((blk.index, blk.a_start, len(segs) - 1, implied))
            inside = window is None or (blk.a_start < limit and blk.b_end > s0)
            try:
                run = _decode_run(source, blk, s0, limit, le, sink if inside else None)
            except MalformedSaleaeV3 as exc:
                if inside:
                    raise MalformedSaleaeV3(label, f"block {blk.index:,} at sample "
                                                   f"{blk.a_start:,}: {exc.detail}") from None
                bad.append(BadBlock(blk.index, blk.a_start, blk.b_end, exc.detail))
                segs.append(_Segment(blk.b_end))
                source.seek(run_end)
                continue
            seg.n += run.n
            seg.at_or_before += run.at_or_before
            count += run.kept if inside else 0
            failing = (blk.index + 1, blk.b_end)
    except STREAM_ERRORS as exc:
        reason = stream_reason(exc)
        if window is None or failing[1] < limit:
            raise MalformedSaleaeV3(label, f"block {failing[0]:,} at sample {failing[1]:,}: "
                                           f"{reason}") from None
        if chain.unreadable is None:
            bad.append(BadBlock(failing[0], failing[1], failing[1], reason))
    for seg in segs:
        v0, v1 = seg.votes
        seg.level = (seg.first or 0) if v0 == v1 else int(v1 > v0)
    wrong = [(i, a) for i, a, s, implied in fields if implied != segs[s].level]
    at = [s for s in segs if s.start <= s0][-1]
    notes: List[str] = []
    if wrong:
        notes.append(f"{len(wrong):,} of {len(fields):,} block levels are not 0 or 1 "
                     f"or contradict the transitions before them, the first at block "
                     f"{wrong[0][0]:,} (sample {wrong[0][1]:,}); the line is read at the "
                     f"level most blocks give")
    if chain.unreadable is not None:
        end, reason = chain.unreadable
        notes.append(f"the capture cannot be read past sample {end:,}, after the "
                     f"window: {reason}. The window decodes and is read")
    if bad:
        where = sorted({"before" if b.b_end <= s0 else "after" for b in bad})
        n = len(bad)
        notes.append(f"{n:,} block{'s' if n != 1 else ''} {' and '.join(where)} the "
                     f"window do{'' if n != 1 else 'es'} not decode"
                     f"{', the first' if n != 1 else ''} starting at sample "
                     f"{bad[0].a_start:,}: {bad[0].reason}. The window decodes and is read")
    return V3Read(chain, bool(segs[0].level), bool(at.level ^ (at.at_or_before & 1)), count,
                  bad, chain.notes(label) + [_named(label, t) for t in notes])


@dataclass
class V3Samples:
    """A read's transitions (uint64, on the capture's timeline) with its :class:`V3Read`."""
    samples: np.ndarray
    read: V3Read

    @property
    def level_at_start(self) -> bool:
        return self.read.level_at_start

    @property
    def notes(self) -> List[str]:
        return self.read.notes


def read_bytes(data, *, window: Optional[Tuple[int, int]] = None, label: str = "") -> V3Samples:
    """The transitions of a blob in memory, whole or strictly inside `window`. A whole read
    counts first and fills one array, so it holds the output and one chunk's decode."""
    src = BytesSource(data)
    chain = walk_headers(src, label)
    if window is not None:
        return read_stream(src, window=window, chain=chain, label=label)
    got = decode(src, chain=chain, label=label)
    out = np.empty(got.count, dtype=np.int64)
    filled = [0]

    def fill(p: np.ndarray) -> None:
        out[filled[0]:filled[0] + p.size] = p
        filled[0] += p.size
    decode(src, chain=chain, sink=fill, label=label)
    return V3Samples(out.view(np.uint64), got)


def read_stream(source: Source, *, window: Tuple[int, int], chain: Optional[Chain] = None,
                label: str = "") -> V3Samples:
    """The transitions strictly inside `window` of `source`, every block decoded and
    checked; what is held is the window's transitions and one chunk's decode."""
    kept: List[np.ndarray] = []
    got = decode(source, window=window, sink=kept.append, chain=chain, label=label)
    samples = (np.concatenate(kept) if len(kept) > 1
               else (kept[0] if kept else np.zeros(0, dtype=np.int64)))
    kept.clear()
    # Every kept position is > s0 >= 0, so the int64 bits are the uint64 value.
    return V3Samples(np.ascontiguousarray(samples).view(np.uint64), got)
