"""A Capture holds one copy of its edges and every sample source views it: the first source
makes at most one read-only copy of the edges, later sources allocate nothing, by whichever
route the capture was built and at every size, and no caller can make a Capture's edge array
writeable once a source was built over it."""
import tracemalloc

import numpy as np
import pytest
import swi3score

from swi3s_studio import dlv_clock
from swi3s_studio.analysis import dlv_detect  # noqa: F401  (imported by the first PHY3 source)
from swi3s_studio.ingest.capture import Capture
from swi3s_studio.ingest.transitions import delay_capture, demo_capture

SOURCES = 4
SLACK = 64 << 10          # bytes a source may allocate besides the edges


def _edges(n):
    clk = np.arange(1, n + 1, dtype=np.uint64) * np.uint64(8)
    return clk, clk[::4] + np.uint64(4)


def _route(route, n):
    clk, dat = _edges(n)
    if route == "writeable_uint64":
        return Capture(clk, dat, False, False, 100_000_000, source="test")
    if route == "int64":
        return Capture(clk.astype(np.int64), dat.astype(np.int64), False, False, 100_000_000, source="test")
    if route == "list":
        return Capture(clk.tolist(), dat.tolist(), False, False, 100_000_000, source="test")
    if route == "bytes_owned":
        return Capture(np.frombuffer(clk.tobytes(), np.uint64),
                       np.frombuffer(dat.tobytes(), np.uint64), False, False, 100_000_000, source="test")
    if route == "strided":
        both = np.empty(2 * n, np.uint64)
        both[::2] = clk
        return Capture(both[::2], dat, False, False, 100_000_000, source="test")
    whole = Capture(clk, dat, False, False, 100_000_000, source="test")
    if route == "subcapture":
        return whole.subcapture(16, int(clk[-1]))
    if route == "delayed":
        return delay_capture(whole, 3)
    raise ValueError(route)


ROUTES = ["writeable_uint64", "int64", "list", "bytes_owned", "strided", "subcapture", "delayed"]
# The sources a capture builds: the forwarded-clock one, and the PHY3 recovered-clock one from
# an audio start at the first edge, on an edge, between two edges and past the last.
SOURCE_KINDS = ["forwarded", "dlv-first", "dlv-on-edge", "dlv-between", "dlv-past-end"]


def _source(cap, kind):
    if kind == "forwarded":
        return cap.sample_source()
    ce = np.asarray(cap.clock_edges)
    start = {"dlv-first": int(ce[0]), "dlv-on-edge": int(ce[ce.size // 2]),
             "dlv-between": int(ce[ce.size // 3]) + 1, "dlv-past-end": int(ce[-1]) + 1}[kind]
    return dlv_clock.make_dlv_source(cap, start, 4)


def _traced(fn):
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        held = fn()
        return held, tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("kind", SOURCE_KINDS)
@pytest.mark.parametrize("n", [1_000, 100_000, 1_000_000])
@pytest.mark.parametrize("route", ROUTES)
def test_sources_over_a_capture_share_one_copy_of_its_edges(route, n, kind):
    cap = _route(route, n)
    edge_bytes = cap.clock_edges.nbytes + cap.data_edges.nbytes
    first, grown = _traced(lambda: [_source(cap, kind)])
    assert grown < edge_bytes + SLACK, f"the first source allocated {grown} bytes"
    later, grown = _traced(lambda: [_source(cap, kind) for _ in range(SOURCES)])
    assert grown < SLACK, f"{SOURCES} more sources allocated {grown} bytes over {n} edges"
    assert len(first) + len(later) == SOURCES + 1


@pytest.mark.parametrize("route", ROUTES)
def test_a_capture_edge_array_cannot_be_made_writeable(route):
    cap = _route(route, 1_000)
    cap.sample_source()
    for edges in (cap.clock_edges, cap.data_edges):
        assert swi3score.edge_array_is_viewed(edges)
        assert not edges.flags.writeable
        with pytest.raises(ValueError):
            edges.setflags(write=True)
        with pytest.raises(ValueError):
            edges[0] = 0


@pytest.mark.parametrize("kind", SOURCE_KINDS)
@pytest.mark.parametrize("n", [1_000, 100_000, 1_000_000])
@pytest.mark.parametrize("route", ROUTES)
def test_a_capture_s_edges_are_checked_once(route, n, kind):
    """Building the capture checks each edge; its sources, forwarded-clock or PHY3, of
    either kind, and sources over a run of the checked edges, check none."""
    before = swi3score._edges_checked()
    cap = _route(route, n)
    edges = cap.clock_edges.size + cap.data_edges.size
    assert swi3score._edges_checked() - before >= edges
    before = swi3score._edges_checked()
    _source(cap, kind)
    for other in SOURCE_KINDS:
        _source(cap, other)
    swi3score.TransitionSampleSource(cap.clock_edges[3:], cap.data_edges[:-1], False, False,
                                     100_000_000)
    assert swi3score._edges_checked() - before == 0


def test_a_checked_array_is_held_as_it_is():
    clk, dat = _edges(1_000)
    clk, dat = swi3score.checked_edges(clk), swi3score.checked_edges(dat)
    cap = Capture(clk, dat, False, False, 100_000_000, source="test")
    cap.sample_source()
    assert cap.clock_edges is clk and cap.data_edges is dat


@pytest.mark.parametrize("run", ["strided", "reversed", "misaligned", "int64_view"])
def test_only_a_run_of_whole_checked_elements_is_viewed_unchecked(run):
    """A view of checked edges that is not a C-contiguous run of their uint64 elements is
    checked as any other array is."""
    clk = swi3score.checked_edges(_edges(1_000)[0])
    view = {"strided": lambda: clk[::2], "reversed": lambda: clk[::-1],
            "misaligned": lambda: clk.view(np.uint8)[1:-7].view(np.uint64),
            "int64_view": lambda: clk.view(np.int64)}[run]()
    assert not swi3score.edge_array_is_checked(view)
    before = swi3score._edges_checked()
    try:
        swi3score.TransitionSampleSource(view, clk, False, False, 100_000_000)
    except ValueError:
        pass                                     # a reversed or misaligned run descends
    assert swi3score._edges_checked() - before >= 1


def test_the_demo_capture_is_viewed():
    cap = demo_capture(8)
    cap.sample_source()
    assert swi3score.edge_array_is_viewed(cap.clock_edges)
    assert swi3score.edge_array_is_viewed(cap.data_edges)


@pytest.mark.parametrize("name", ["\x00edges", "clock\x00edges", "edges\x00", "\x00"])
@pytest.mark.parametrize("bad", ["descends", "negative", "dtype", "not an array"])
def test_an_edge_argument_s_error_names_it_in_full(name, bad):
    """A name holding a NUL character is reported whole, wherever the NUL is, by every raise
    of the edge argument check."""
    arg = {"descends": np.array([2, 1], np.uint64), "negative": np.array([1, -1], np.int64),
           "dtype": np.array([1.0, 2.0]), "not an array": object()}[bad]
    with pytest.raises((ValueError, TypeError)) as err:
        swi3score.checked_edges(arg, name)
    assert str(err.value).startswith(name + " ")


@pytest.mark.parametrize("point", ["run\x00", "run\x00feed", "\x00run"])
def test_a_pause_point_name_holding_a_nul_names_no_point(point):
    with pytest.raises(ValueError) as err:
        swi3score._pause_test(point)
    assert str(err.value) == f"no pause point named '{point}'"
