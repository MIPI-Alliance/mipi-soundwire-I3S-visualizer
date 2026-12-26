"""The shared oracle of the v3 chain tests: version-3 blobs built from first principles (not by
the product writers), their header walk, the mutations a family test sweeps, and one read of a
blob or a .sal through each reader the application has.

A blob holds `<SALEAE>`, version 3, type 100, then either nothing (`minimal`) or the 35-byte
metadata Logic writes ending in the preamble ``[u8 0, u64 blocks*256, u8 0]`` (`logic`), then the
block chain. Every block carries its true level, the line state at its first delta."""
from __future__ import annotations

import json
import struct
import zipfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

from swi3s_studio import import_notes
from swi3s_studio.ingest import saleae_sal, saleae_v3

RATE = 500_000_000
HEADER = struct.Struct("<QQHQ")         # A_start, B_end, level, byte count
LEVEL_OFF = 16
LOGIC_FIRST_BLOCK = 51
MINIMAL_FIRST_BLOCK = 16
# The level-field mutations of the level family: xor 1 contradicts the chain, the rest are not
# 0 or 1.
LEVEL_MUTATIONS = {"xor1": lambda v: v ^ 1, "0xFF": lambda v: 0xFF, "2": lambda v: 2,
                   "0x100": lambda v: v | 0x100}


def edges(seed: int, n: int, lo: int, hi: int) -> np.ndarray:
    """`n` increasing transition samples with gaps drawn from [lo, hi), seeded."""
    rng = np.random.default_rng(seed)
    return np.cumsum(rng.integers(lo, hi, n)).astype(np.uint64)


def code(delta: int) -> bytes:
    """The v3 code of one delta >= 1: base-128 digits of delta - 1, the MSB plus 0x40, the
    interior digits plus 0x80, the terminal digit raw; a value below 0x40 is one byte."""
    v = int(delta) - 1
    if v < 0x40:
        return bytes([v])
    digits = []
    while v:
        digits.append(v & 0x7F)
        v >>= 7
    digits.reverse()
    if len(digits) == 1:
        digits.insert(0, 0)
    out = [digits[0] + 0x40] + [d + 0x80 for d in digits[1:-1]] + [digits[-1]]
    return bytes(out)


def blob(initial: bool, samples, end: int, *, block: int = 32, logic: bool = True,
         stated: Optional[int] = None, deltas: Optional[Sequence[int]] = None) -> bytes:
    """A v3 blob of the transitions `samples` with the gap to `end` last, `block` deltas a
    block, each block's level the line state at its first delta. `stated` replaces the
    preamble's raw block-count field; `deltas` replaces the delta stream (and `end` then is
    the B_end of the single block written)."""
    s = [int(x) for x in samples]
    if deltas is None:
        ds = ([s[0]] + [b - a for a, b in zip(s, s[1:])] + [int(end) - s[-1]]) if s else []
    else:
        ds = [int(d) for d in deltas]
    groups = [ds[i:i + block] for i in range(0, len(ds), block)] or [[]]
    out = bytearray(b"<SALEAE>" + struct.pack("<II", 3, 100))
    if logic:
        out += struct.pack("<BdQd", 1, float(RATE), 1, 0.5)
        out += struct.pack("<BQB", 0, len(groups) * 256 if stated is None else stated, 0)
    a, before = 0, 0
    for g in groups:
        body = b"".join(code(d) for d in g)
        b = int(end) if deltas is not None else a + sum(g)
        out += HEADER.pack(a, b % (1 << 64), (int(initial) ^ before) & 1, len(body)) + body
        a, before = b, before + len(g)
    return bytes(out)


@dataclass(frozen=True)
class Hdr:
    offset: int
    a: int
    b: int
    level: int
    count: int


def headers(data: bytes) -> List[Hdr]:
    """The block headers of a blob this module built (or a product writer's), in order."""
    o = LOGIC_FIRST_BLOCK if len(data) > LOGIC_FIRST_BLOCK and data[16] == 1 else MINIMAL_FIRST_BLOCK
    out = []
    while o + HEADER.size <= len(data):
        a, b, lvl, n = HEADER.unpack_from(data, o)
        out.append(Hdr(o, a, b, lvl, n))
        o += HEADER.size + n
    return out


def with_level(data: bytes, k: int, mutation: str) -> bytes:
    h = headers(data)[k]
    out = bytearray(data)
    struct.pack_into("<H", out, h.offset + LEVEL_OFF, LEVEL_MUTATIONS[mutation](h.level) & 0xFFFF)
    return bytes(out)


def with_body_damage(data: bytes, k: int, kind: str, seed: int) -> bytes:
    """Block `k`'s run with one byte xor 0x01 or 0x80, or nine 0xFF bytes written into it."""
    h = headers(data)[k]
    r = np.random.default_rng(seed)
    out = bytearray(data)
    body = h.offset + HEADER.size
    if kind == "overlong":
        i = body + int(r.integers(0, max(1, h.count - 9)))
        out[i:i + 9] = b"\xff" * 9
    else:
        out[body + int(r.integers(0, h.count))] ^= 0x01 if kind == "^01" else 0x80
    return bytes(out)


def sal(tmp_path, members: Sequence[bytes], name: str = "c.sal") -> str:
    p = tmp_path / name
    meta = {"data": {"legacySettings": {"sampleRate": {"digital": RATE}}},
            "binData": [{"type": "Digital", "file": f"digital-{i}.bin", "deviceChannel": i}
                        for i in range(len(members))]}
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta.json", json.dumps(meta))
        for i, m in enumerate(members):
            z.writestr(f"digital-{i}.bin", m)
    return str(p)


Read = Tuple[object, ...]          # (clock edges, data edges, clock level, data level) or REFUSED


def load(path: str, window=None) -> Tuple[Read, List[str]]:
    """One .sal load of channels 0 and 1 (rebased to the window), as ``(answer, notes)``; the
    answer is ``("REFUSED", type)`` for a read that raises."""
    with import_notes.collect() as notes:
        try:
            c = saleae_sal.load_capture(path, 0, 1, window=window, max_bytes=0)
            res: Read = (c.clock_edges.tolist(), c.data_edges.tolist(), bool(c.initial_clock),
                         bool(c.initial_data))
        except Exception as e:  # noqa: BLE001 - the answer records the refusal
            res = ("REFUSED", type(e).__name__)
    return res, [n.message for n in notes]


def read_blob(data: bytes, window=None) -> Tuple[Read, List[str]]:
    """One in-memory read of a blob, whole or by window (not rebased), as ``(answer, notes)``."""
    try:
        got = saleae_v3.read_bytes(data, window=window)
        return (got.samples.tolist(), got.level_at_start), list(got.notes)
    except Exception as e:  # noqa: BLE001 - the answer records the refusal
        return ("REFUSED", type(e).__name__), []


def restrict(answer: Read, window) -> Read:
    """A whole load's answer restricted to `window` and rebased, as a windowed load gives it."""
    clk, dat, ci, di = answer
    s0, s1 = window

    def cut(e, lvl):
        e = np.asarray(e, dtype=np.uint64)
        lo = int(np.searchsorted(e, s0, side="right"))
        hi = int(np.searchsorted(e, s1, side="left"))
        return (e[lo:hi] - np.uint64(s0)).tolist(), bool(lvl) ^ bool(lo & 1)
    (c, cl), (d, dl) = cut(clk, ci), cut(dat, di)
    return c, d, cl, dl


def has(notes: Sequence[str], *words: str) -> bool:
    return any(all(w in n for w in words) for n in notes)
