"""The scalar v3 delta decoder, the oracle the native decoder is tested against."""
from __future__ import annotations


def decode_v3_deltas(buf: bytes, off: int, nbytes: int):
    """Decode ``nbytes`` of the v3 delta codec starting at ``off`` into a list of deltas (each
    >= 1). A byte < 0x40 is a single-byte code; otherwise the first byte is the MSB (digit =
    byte - 0x40), bytes >= 0x80 are interior digits (byte - 0x80), and the first byte < 0x80
    terminates (raw low digit)."""
    out = []
    end = off + nbytes
    i = off
    while i < end:
        b = buf[i]
        i += 1
        if b < 0x40:                               # single-byte code
            out.append(b + 1)
            continue
        val = b - 0x40                             # most-significant digit
        while i < end:
            b = buf[i]
            i += 1
            if b >= 0x80:                          # interior digit
                val = val * 128 + (b - 0x80)
            else:                                  # terminal digit
                val = val * 128 + b
                break
        out.append(val + 1)
    return out
