"""The limit tables of the capture headers, through the boundary harness (`boundary.inside`,
`boundary.outside`): every value inside a field's domain is read as itself with no note, and
every value outside it is noted and not read as itself.

| field | domain | reader |
|---|---|---|
| meta.json `sampleRate.digital` | 0 (none) .. `MAX_RATE_HZ` | `saleae_sal.read_info` |
| v3 header sample rate (f64 at 17) | 1 .. `MAX_RATE_HZ` | `saleae_sal._header_rate` |
| v0 header initial state (u32) | 0 .. 1 | `saleae_binary.read_header` |
| v3 block level (u16) | 0 .. 1 | `saleae_v3.read_bytes` |
"""
import json
import struct
import zipfile

import boundary
import numpy as np
import pytest

from swi3s_studio.ingest import saleae_binary, saleae_sal, saleae_v3
from swi3s_studio.ingest.timebase import MAX_RATE_HZ

MAX_RATE = int(MAX_RATE_HZ)


def _meta_rate(tmp_path, value):
    path = tmp_path / "m.sal"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("meta.json", json.dumps(
            {"data": {"legacySettings": {"sampleRate": {"digital": value}}}}))
        z.writestr("digital-0.bin", b"<SALEAE>" + bytes(40))
    info = saleae_sal.read_info(str(path))
    return info.meta_rate_hz, [n for n in info.rate_notes if "sampleRate" in n]


def _header_rate(_tmp_path, value):
    prefix = bytearray(saleae_binary.build_logic2_channel_v3(
        False, np.array([5], dtype=np.uint64), sample_rate_hz=1e6, unix_ms=1, frac_ms=0.5,
        capture_end=10)[:saleae_sal._RATE_PREFIX.size])
    struct.pack_into("<d", prefix, 17, float(value))
    rate, note = saleae_sal._header_rate(bytes(prefix))
    return rate, [note] if note else []


def _v0_initial(_tmp_path, value):
    head = saleae_binary.V0_HEADER.pack(b"<SALEAE>", 0, 0, value, 0.0, 1.0, 0)
    header, notes = saleae_binary.read_header(head)
    return int(header.initial) if not notes else None, notes


def _v3_level(_tmp_path, value):
    edges = np.array([5, 9], dtype=np.uint64)
    blob = bytearray(saleae_binary.build_channel_v3(False, edges, capture_end=20))
    struct.pack_into("<H", blob, 16 + 16, value)            # block 0's level field
    got = saleae_v3.read_bytes(bytes(blob))
    return int(got.level_at_start) if not got.notes else None, got.notes


FIELDS = {
    "meta sampleRate": (0, MAX_RATE, _meta_rate, lambda v: True),
    "v3 header rate": (1, MAX_RATE, _header_rate, lambda v: abs(v) < 1e308),
    "v0 initial state": (0, 1, _v0_initial, lambda v: 0 <= v < 1 << 32),
    "v3 block level": (0, 1, _v3_level, lambda v: 0 <= v < 1 << 16),
}
CASES = [(f, v, True) for f, (lo, hi, _r, _ok) in FIELDS.items() for v in boundary.inside(lo, hi)]
CASES += [(f, v, False) for f, (lo, hi, _r, fits) in FIELDS.items()
          for v in boundary.outside(lo, hi) if fits(v)]


@pytest.mark.parametrize("field, value, inside", CASES,
                         ids=[f"{f}-{v}" for f, v, _i in CASES])
def test_a_header_field_reads_its_domain_and_notes_the_rest(tmp_path, field, value, inside):
    got, notes = FIELDS[field][2](tmp_path, value)
    if inside:
        assert got == value and notes == [], (got, notes)
    else:
        assert got != value and notes, (got, notes)
