"""Edge arrays are read by window, never copied whole: a query that needs a window, a prefix or
one scalar of a capture's edges reads a view (`Capture.edges`, `Capture.window`), so what it
allocates follows the window, not the capture's length. The per-section UI statistics are
computed once per decode, and the recovered clock is one read-only array per decode.

- `tx_raster` on PHY3 over a fixed row window allocates the same at every capture length;
- `section_ui_stats` allocates at most 8 bytes per clock edge of the capture and 1 MB, once
  per decode: a second call returns the same object, a re-decode makes a new one, and the
  values equal a direct computation over the edges;
- `recovered_clock` returns the same read-only array on every call;
- session.py and dlv_clock.py read no `clock_edges` / `data_edges` attribute except through
  `Capture.edges` / `Capture.window` (an alias-proof AST scan), apart from the listed sites;
- after a decode and window queries, no array the Session or its recovered clock keeps shares
  memory with the capture's edges or is as long.
"""
import ast
import pathlib
import sys
import tracemalloc
from collections import Counter

import numpy as np
import pytest
from handoff_ledger import assert_ratchet

import swi3s_studio.dlv_clock as D
import swi3s_studio.session as S
from swi3s_studio.session import Session

sys.path.append(str(pathlib.Path(__file__).resolve().parent.parent / "tools"))
import pydefs  # noqa: E402

_MB = 1 << 20


def _peak(call) -> int:
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.fixture(scope="module")
def dlv_sessions():
    return {n: Session.from_demo(n, phy=3, cold_start=True) for n in (3000, 12000)}


def test_the_phy3_tx_map_allocates_by_its_window_not_the_capture(dlv_sessions):
    peaks = {}
    for n, s in dlv_sessions.items():
        assert s.is_dlv
        s.tx_raster(10, 64)                              # caches warmed
        peaks[n] = _peak(lambda s=s: s.tx_raster(10, 64))
    edges = {n: s.capture.clock_edges.size for n, s in dlv_sessions.items()}
    assert edges[12000] > 3 * edges[3000]
    assert abs(peaks[12000] - peaks[3000]) < 256 * 1024, (peaks, edges)


def _stats_by_hand(s: Session):
    """section_ui_stats' FBCSE rule computed directly over the edges: a section's UIs run
    from its first row's Row Sync Point, the edge before its first UI, to the next section's,
    on which its last UI closes."""
    ce = np.asarray(s.capture.clock_edges, dtype=np.int64)
    to_ns = 1e9 / s.sample_rate_hz
    segs = s.segments
    starts = [int(ce[int(g["start_ui"]) - 1]) for g in segs]
    out = []
    for i, g in enumerate(segs):
        hi = starts[i + 1] if i + 1 < len(starts) else int(ce[-1]) + 1
        a = ce[(ce >= starts[i]) & (ce <= hi)]
        gaps = np.diff(a) * to_ns
        if gaps.size == 0:
            continue
        med = float(np.median(gaps))
        band = gaps[(gaps > 0) & (gaps < 4 * med)] if med > 0 else gaps
        band = band if band.size else gaps
        out.append((i, int(g["column_count"]), float(band.mean()), float(band.min()),
                    float(band.max())))
    return out


@pytest.mark.parametrize("phy", [1, 2])
def test_the_section_ui_statistics_are_computed_once_per_decode(phy):
    s = Session.from_demo(12000, phy=phy, cold_start=True)
    edges = int(s.capture.clock_edges.size)
    peak = _peak(s.section_ui_stats)
    assert peak <= 8 * edges + _MB, (peak, edges)
    first = s.section_ui_stats()
    assert s.section_ui_stats() is first
    got = [(d["section"], d["column_count"], d["ui_ns"], d["ui_min_ns"], d["ui_max_ns"])
           for d in first]
    want = _stats_by_hand(s)
    assert [g[:2] for g in got] == [w[:2] for w in want]
    assert np.allclose([g[2:] for g in got], [w[2:] for w in want], rtol=1e-12)
    s.set_hub_depths({1: 1})
    assert s.section_ui_stats() is not first


def test_the_recovered_clock_is_one_read_only_array_per_decode(dlv_sessions):
    s = dlv_sessions[3000]
    rsp, ui = s.recovered_clock()
    again, _ui = s.recovered_clock()
    assert again is rsp and not rsp.flags.writeable and rsp.dtype == np.uint64 and ui > 0


@pytest.mark.parametrize("line", ["clock", "data"])
def test_a_capture_window_is_a_view_of_its_edges(line):
    cap = Session.from_demo(300, phy=2).capture
    held = getattr(cap, f"{line}_edges")
    whole = cap.edges(line)
    assert whole.dtype == np.int64 and np.shares_memory(whole, held)
    assert np.array_equal(whole, held.astype(np.int64))
    lo, hi = int(held[10]), int(held[50])
    win = cap.window(line, lo, hi)
    assert np.shares_memory(win, held) and not win.flags.writeable
    assert np.array_equal(win, held[(held >= lo) & (held < hi)].astype(np.int64))
    assert cap.window(line, hi, lo).size == 0


# site -> (owner step, accesses there).
_EDGE_ATTRIBUTE_SITES: dict = {}


def _edge_attribute_sites() -> Counter:
    found: Counter = Counter()
    for mod in (S, D):
        path = pathlib.Path(mod.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner = pydefs.owners(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("clock_edges", "data_edges"):
                found[f"{path.name}::{owner[id(node)]}"] += 1
    return found


def test_no_edge_array_is_read_outside_the_capture_api():
    assert_ratchet("edge attribute reads", _edge_attribute_sites(), _EDGE_ATTRIBUTE_SITES)


def _arrays(obj):
    """Every numpy array `obj`'s attributes hold, also inside a dict, list or tuple."""
    stack = list(vars(obj).values())
    while stack:
        v = stack.pop()
        if isinstance(v, np.ndarray):
            yield v
        elif isinstance(v, dict):
            stack += v.values()
        elif isinstance(v, (list, tuple)):
            stack += v


@pytest.mark.parametrize("phy", [1, 2, 3])
def test_capture_is_the_only_holder_of_the_edges(phy):
    """After a decode and a window query, neither the Session nor its recovered clock holds an
    edge array: no array it keeps shares memory with the capture's edges or is as long."""
    s = Session.from_demo(600, phy=phy, cold_start=True)
    s.cds_column_samples(0, s.last_sample() + 1, 10 ** 9)
    s.section_ui_stats()
    cap = s.capture
    for owner in (s, s._dlv_clock):
        for a in _arrays(owner):
            for held in (cap.clock_edges, cap.data_edges):
                assert not np.shares_memory(a, held) and a.size != held.size, (owner, a.size)
