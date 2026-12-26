"""The Capture invariant: every edge array is non-decreasing, below 2**63, C-contiguous uint64
and held by an owner that cannot be made writeable, checked when the Capture is built."""
from __future__ import annotations

import numpy as np
import pytest

from swi3s_studio.ingest.capture import Capture

_GOOD = np.array([1, 5, 5, 9], dtype=np.uint64)

# (name, clock edges, data edges): each breaks the invariant on one line.
_REFUSED = [
    ("descending clock", np.array([4, 3], np.uint64), _GOOD),
    ("descending data", _GOOD, np.array([2, 7, 6], np.uint64)),
    ("at 2**63", np.array([1, 2 ** 63], np.uint64), _GOOD),
    ("past 2**63", _GOOD, np.array([2 ** 64 - 1], np.uint64)),
    ("negative int64", np.array([-1, 3], np.int64), _GOOD),
    ("float times", np.array([1.0, 2.0]), _GOOD),
]


@pytest.mark.parametrize("name,clock,data", _REFUSED, ids=[r[0] for r in _REFUSED])
def test_capture_refuses_edges_off_the_invariant(name, clock, data):
    with pytest.raises((ValueError, TypeError), match="capture.bin"):
        Capture(clock, data, False, False, 1000, source="capture.bin")


@pytest.mark.parametrize("dtype", [np.uint64, np.int64, np.uint32])
def test_capture_edges_cannot_be_made_writeable(dtype):
    src = np.array([1, 2, 2, 8], dtype=dtype)
    cap = Capture(src, src[::-1].copy()[::-1], True, False, 1000, source="test")
    for arr in (cap.clock_edges, cap.data_edges):
        assert arr.dtype == np.uint64 and arr.flags.c_contiguous
        assert not arr.flags.writeable
        with pytest.raises(ValueError):
            arr.setflags(write=True)
        base = arr.base
        while isinstance(base, np.ndarray):
            with pytest.raises(ValueError):
                base.setflags(write=True)
            base = base.base
    src[0] = 7                      # the caller's array is not the capture's
    assert int(cap.clock_edges[0]) == 1


def test_capture_keeps_tied_edges():
    cap = Capture(_GOOD, _GOOD, False, True, 1000, source="test")
    assert cap.clock_edges.tolist() == [1, 5, 5, 9]
