"""A windowed mark query returns exactly the marks whose sample lies in its window [lo, hi):
none outside it (i), and every one inside it (ii), once each.

The oracle is independent of the queries' windowing (`edge_windows`): the Row Sync Points come
from the segments and the clock edges or the DLV row log, and the other queries' marks are the
whole capture's (one decode of every bit, every decoded value, every commit, every missing
RSP) masked to the window. Over the captures of `edge_windows` — PHY1/PHY2/PHY3 from a Cold
Start or cut mid-stream, PHY3 resampled, forwarded clocks with tied edges, a PHY3 wire jittered
or missing row-opening edges — the windows are
`edge_windows.windows`: ±inf and ±2^70 read as the capture's ends and NaN, which sorts last, as
its end. A query whose whole capture holds no mark is not run on it; those pairs are declared
(`_NO_MARKS`).

`port_sample_marks` returns the values whose span [start, end] overlaps the window
(start < hi and end >= lo, nothing for an empty window). A point a later step closes is listed
in `handoff_ledger`."""
import random

import numpy as np
import pytest
from edge_windows import DEMOS, DLV, TIED, WIRE, in_window, rsps, session, windows
from handoff_ledger import assert_matches

from swi3s_studio.session import Session

_BIG = 10 ** 9
_QUERIES = ("cds_column_samples", "commit_column_samples", "missing_rsp_samples",
            "port_bit_marks", "port_sample_marks")
_CAPTURES = DEMOS + DLV[::4] + TIED + WIRE
# The (capture, query) pairs whose whole capture holds no mark, so no window can test them:
# no missing Row Sync Point but on the damaged wire, and no commit or port on a capture cut
# after its configuration.
_NO_MARKS = {(n, "missing_rsp_samples") for n in DEMOS + DLV[::4] + TIED} | {
    (n, q) for n in ("phy2-cut", "phy3-cut")
    for q in ("commit_column_samples", "port_bit_marks", "port_sample_marks")}


def _marks(s: Session, query: str, lo, hi) -> np.ndarray:
    got = getattr(s, query)(lo, hi, _BIG) if query != "commit_column_samples" else \
        s.commit_column_samples(lo, hi)
    if query == "port_bit_marks":
        return np.asarray(got["sample"], dtype=np.int64)
    if query == "port_sample_marks":
        return np.stack([got["start"], got["end"]], axis=1) if got["start"].size else \
            np.zeros((0, 2), dtype=np.int64)
    return np.asarray(got, dtype=np.int64)


def _oracle(s: Session, query: str) -> np.ndarray:
    """Every mark of `query` in the whole capture, not read through a window."""
    if query == "cds_column_samples":
        return rsps(s)
    if query == "commit_column_samples":
        return np.asarray(s._commit_rsp_samples_all(), dtype=np.int64)
    if query == "missing_rsp_samples":
        return np.asarray(s._rsp_analysis()[1], dtype=np.int64)
    if query == "port_bit_marks":
        return np.asarray(s.decoder.bit_samples_window(0, 2 ** 63)["sample"], dtype=np.int64)
    m = s._port_marks_sorted()
    return np.stack([m["start"], m["end"]], axis=1)


def test_a_window_query_returns_exactly_the_marks_inside_it():
    seen: set = set()
    empty: set = set()
    for k, name in enumerate(_CAPTURES):
        _check(session(name), name, random.Random(k), seen, empty)
    assert_matches("test_a_window_query_returns_exactly_the_marks_inside_it", seen)
    assert empty == _NO_MARKS


def _check(s: Session, name: str, rng: random.Random, seen: set, empty: set) -> None:
    wins = windows(s, rsps(s), rng)
    assert len(wins) > 100
    for query in _QUERIES:
        full = _oracle(s, query)
        if full.size == 0:
            empty.add((name, query))
            continue
        for lo, hi in wins:
            got = _marks(s, query, lo, hi)
            want = in_window(full, lo, hi, spans=query == "port_sample_marks")
            if got.shape != want.shape or not np.array_equal(np.sort(got, axis=0),
                                                             np.sort(want, axis=0)):
                seen.add(f"{name}-{query}")
                break


@pytest.mark.parametrize("name", ["phy1-cold", "phy2-cold", "tied-phy2", "phy3-cold"])
def test_a_window_denser_than_its_limit_shows_no_row_syncs(name):
    """cds_column_samples returns a window's Row Sync Points while they number at most
    `max_marks`, and none once they number more."""
    s = session(name)
    marks = rsps(s)
    lo, hi = int(marks[marks.size // 3]), int(marks[marks.size // 3 + 40])
    assert np.asarray(s.cds_column_samples(lo, hi, 40)).tolist() == marks[
        marks.size // 3:marks.size // 3 + 40].tolist()
    assert s.cds_column_samples(lo, hi, 39).size == 0
