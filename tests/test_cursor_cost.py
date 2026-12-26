"""What a cursor move is ALLOWED TO DO — asserted as counts, not as wall-clock times.

A ceiling on a function cannot express "and not on the GUI thread", and wall clocks have
to be generous enough to survive a loaded runner. So the assertions here are COUNTS: rows
built, calls made, thread used. They are deterministic, they are the same on a busy CI
runner as on a workstation, and they fail on drift rather than only on a cliff.
`tests/test_perf.py` keeps the wall-clock budget for the whole cascade; this file pins the
shape that budget depends on.

The model is test_gui_smoke.test_cursor_cascade_coalesces_when_event_loop_live, which
counts heavy rebuilds rather than timing them.
"""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.session import Session
from swi3s_studio.ui.main_window import _SAMPLE_HALF_WINDOW, _TX_PERSIST_SYNC_MAX_UIS, MainWindow

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])


def _win(rows=600):
    w = MainWindow()
    w.load_session(Session.from_demo(rows, cold_start=True, register_map=w._rmap))
    return w


# --------------------------------------------------------------- the Samples pane

def _marks_session(n):
    """A Session holding only `n` decoded samples, two per bus row, alternately on DP1 and
    DP2, the starts sorted with each repeated once (the Samples pane's inputs alone)."""
    class _Rows:
        def row_of(self, s, closing=False):
            return np.asarray(s) // 1000

    class _Marks(Session):
        row_clock = _Rows()
    s = Session.__new__(_Marks)
    i = np.arange(n, dtype=np.int64)
    s._audio_cols = {"start_sample": (i // 2) * 500, "end_sample": (i // 2) * 500 + 400,
                     "device": np.zeros(n, np.int32), "dp": (i % 2 + 1).astype(np.int32),
                     "channel": np.zeros(n, np.int32), "value": (i & 0xFFFF).astype(np.uint32),
                     "sample_size": np.full(n, 16, np.int32), "index": i.astype(np.uint64)}
    s._mark_cache = None
    s._filtered_cache = None
    return s


def test_a_filtered_cursor_move_lands_where_a_search_of_the_filtered_starts_does():
    s = _marks_session(4000)
    ports = [(0, 1)]
    m, base = s._filtered_positions(ports, None, None)
    filtered = m["start"][base]
    for sample in range(-1, int(m["start"][-1]) + 2, 125):
        c = int(np.searchsorted(filtered, sample))
        assert s.sample_position_of(sample, ports=ports) == c
        got = [d["start_sample"] for d in s.samples_around(sample, 7, ports=ports)]
        assert got == filtered[max(0, c - 7):c + 7].tolist()


def test_a_filtered_cursor_move_copies_no_filtered_starts():
    """With a port filter keeping half a million samples, a cursor move allocates a fixed
    amount, not 8 bytes per filtered sample."""
    import tracemalloc
    s = _marks_session(1_000_000)
    ports = [(0, 1)]
    s.samples_around(0, 400, ports=ports)                   # the memoised filter is built
    tracemalloc.start()
    try:
        s.sample_position_of(125_000_000, ports=ports)
        s.samples_around(125_000_000, 400, ports=ports)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 ** 20, peak


def test_a_cursor_move_inside_the_loaded_window_builds_no_rows():
    """Moving the cursor within the Samples pane's loaded window must be a SELECTION
    change and nothing more.

    The pane is a QTableWidget refilled wholesale, so a rebuild costs
    2 * _SAMPLE_HALF_WINDOW * len(_COLS) fresh QTableWidgetItems; an in-window move takes
    _refresh_samples_around's cheap path instead. Counting _fill_row is exact: it is the
    only place the pane builds a row, and it builds len(_COLS) items each time.
    """
    w = _win()
    sv = w._sample_view
    w._sample_dock.show()
    mid = int(w._session.capture.clock_edges[len(w._session.capture.clock_edges) // 2])
    w._refresh_samples_around(mid, force=True)

    span = sv.shown_span()
    assert span is not None and span[1] > span[0], "pane loaded nothing — nothing to prove"

    built = [0]
    orig = sv._fill_row

    def counted(r, s):
        built[0] += 1
        orig(r, s)

    sv._fill_row = counted
    # Several moves that all land INSIDE the loaded window.
    lo, hi = span
    for f in (0.25, 0.5, 0.75, 0.4):
        w._refresh_samples_around(int(lo + (hi - lo) * f))
    assert built[0] == 0, (
        f"{built[0]} rows rebuilt for cursor moves inside the loaded window — the cheap "
        "path in _refresh_samples_around is not being taken, so every move now pays a "
        "full wholesale refill")


def test_a_cursor_move_outside_the_window_builds_at_most_one_window():
    """Leaving the window costs ONE re-centre, bounded by the window size.

    The rebuild is O(window), so the bound is stated in terms of _SAMPLE_HALF_WINDOW
    rather than the capture. Rebuilding per pane, or loading the whole capture, shows up
    here as a multiple.
    """
    w = _win()
    sv = w._sample_view
    w._sample_dock.show()
    ce = w._session.capture.clock_edges
    w._refresh_samples_around(int(ce[len(ce) // 2]), force=True)

    built = [0]
    orig = sv._fill_row

    def counted(r, s):
        built[0] += 1
        orig(r, s)

    sv._fill_row = counted
    w._refresh_samples_around(int(ce[1]))          # far outside: forces a re-centre
    assert built[0] > 0, "no rows built at all — the move did not leave the window"
    assert built[0] <= 2 * _SAMPLE_HALF_WINDOW, (
        f"{built[0]} rows built for ONE cursor move, but the window holds at most "
        f"{2 * _SAMPLE_HALF_WINDOW} — the pane is rebuilding more than once, or the "
        "window is no longer bounded")


# ------------------------------------------------- what runs on the GUI thread

def _big_region_session(w, ui_count):
    """A demo session re-pointed at a capture with ONE config region of `ui_count` UIs.

    Same swap the perf suite uses (tx_persist_columns reads only `capture` and `segments`),
    so the region-size routing is tested without decoding a multi-second capture.

    `_link_control` is reset because it is cached from the ORIGINAL capture: left in place,
    the demo's cold-start bring-up keeps _apply_grid_for_sample on its "No PHY Selected"
    branch and the TX-map code below never runs, so the routing assertions would pass
    without testing anything. The synthetic capture has no bring-up, which is what a
    mid-stream capture looks like.
    """
    s = w._session
    ce = (np.arange(1, ui_count + 1, dtype=np.int64) * 4).astype(np.uint64)
    de = (np.arange(0, ui_count, 500, dtype=np.int64) * 4 + 2).astype(np.uint64)
    s.capture = type(s.capture)(clock_edges=ce, data_edges=de, initial_clock=False,
                                initial_data=False, sample_rate_hz=500_000_000,
                                source="test")
    s.segments = [{"start_ui": 1, "column_count": 8, "start_sample": int(ce[2]),
                   "end_sample": int(ce[-1]), "row_base": 0}]
    s._tx_persist_cache = {}
    s._link_control = None
    assert s.link_control.sequence != "cold" or s.audio_start_sample == 0, (
        "the swapped capture still looks like a cold-start bring-up, so the TX-map branch "
        "is unreachable and these tests would be hollow")
    return s


def _record_tx_routing(w, s, monkeypatch):
    """(inline_calls, worker_calls) recorders for the persistence routing decision."""
    inline: list = []
    worker: list = []
    monkeypatch.setattr(s, "tx_persist_columns",
                        lambda sample=None: inline.append(threading.current_thread())
                        or (np.zeros(8, dtype=bool), 8))
    monkeypatch.setattr(w, "_start_tx_persist_worker",
                        lambda *a, **k: worker.append(True))
    return inline, worker


def test_a_big_region_persistence_scan_never_runs_on_the_gui_thread(monkeypatch):
    """A config region above _TX_PERSIST_SYNC_MAX_UIS must be routed to the worker.

    The scan runs at ~32 ns/UI, so the constant IS the freeze a cursor move may cause.

    Asserting on the ROUTING rather than on elapsed time makes this deterministic: no
    threads have to be scheduled and no clock has to be read.
    """
    w = _win()
    w._tx_map = True
    w._tx_persist = True
    s = _big_region_session(w, _TX_PERSIST_SYNC_MAX_UIS + 100_000)
    inline, worker = _record_tx_routing(w, s, monkeypatch)

    w._apply_grid_for_sample(int(s.capture.clock_edges[100]))

    assert not inline, (
        f"a region of {_TX_PERSIST_SYNC_MAX_UIS + 100_000:,} UIs was scanned INLINE on the "
        f"GUI thread ({inline}) — at ~32 ns/UI that is the cursor-move freeze users report. "
        "It belongs on _start_tx_persist_worker.")
    assert worker, "the big region went to neither the inline path nor the worker"


def test_a_small_region_persistence_scan_still_runs_inline(monkeypatch):
    """The other half of the routing rule: a small region is scanned inline.

    For a small region the thread hand-off and the async round-trip cost more than the
    scan, so keeping it synchronous makes the demo and short captures respond immediately.
    """
    w = _win()
    w._tx_map = True
    w._tx_persist = True
    s = _big_region_session(w, max(1000, _TX_PERSIST_SYNC_MAX_UIS // 10))
    inline, worker = _record_tx_routing(w, s, monkeypatch)

    w._apply_grid_for_sample(int(s.capture.clock_edges[100]))

    assert inline, "a small region was pushed to a worker thread — the inline path is gone"
    assert not worker, f"a small region also started a worker ({worker})"
    assert inline[0] is threading.main_thread(), (
        "the inline path ran off the main thread, so 'inline' no longer means what the "
        "routing decision assumes")


def test_the_inline_threshold_is_stated_as_a_gui_budget(monkeypatch):
    """The routing constant must stay small enough to BE an inline budget.

    Paired with test_perf.test_tx_persist_inline_threshold_stays_inline, which measures the
    scan at exactly this size. This half needs no clock: it fails if the constant is raised
    past what a cursor move can absorb. 4 M UIs is ~130 ms at the measured rate.
    """
    assert _TX_PERSIST_SYNC_MAX_UIS <= 4_000_000, (
        f"_TX_PERSIST_SYNC_MAX_UIS is {_TX_PERSIST_SYNC_MAX_UIS:,}. The scan measures "
        "~32 ns/UI, so this is a GUI-thread freeze of "
        f"~{_TX_PERSIST_SYNC_MAX_UIS * 32e-9 * 1000:.0f} ms on every first cursor move into "
        "a region. Route bigger regions to _start_tx_persist_worker instead of raising it.")


def test_the_cursor_cascade_skips_hidden_docks(monkeypatch):
    """A hidden pane must cost NOTHING on a cursor move.

    _apply_cursor_heavy guards each pane on its dock's visibility, so a hidden Samples,
    CDS symbol or Registers pane is not refreshed. The guards are a performance contract.
    """
    w = _win()
    w.show()                                  # the guards read each dock's visible region
    for _ in range(3):
        _app.processEvents()                  # …which exists once the dock layout has run
    s = w._session
    ce = s.capture.clock_edges
    docks = {"samples": w._sample_dock, "symbols": w._symbol_dock,
             "registers": w._reg_dock}
    touched: list = []
    monkeypatch.setattr(w, "_refresh_samples_around",
                        lambda *a, **k: touched.append("samples"))
    monkeypatch.setattr(w, "_refresh_symbols_around",
                        lambda *a, **k: touched.append("symbols"))
    monkeypatch.setattr(s, "register_files_at",
                        lambda *a, **k: touched.append("registers") or {})

    def move():
        touched.clear()
        w._pending_cursor = (int(ce[len(ce) // 2]), False, False, False, -1)   # -1: no lane
        w._apply_cursor_heavy()
        return list(touched)

    # Positive control: each pane, shown and raised, is refreshed by the same move.
    for tag, dock in docks.items():
        w._show_dock(dock)
        dock.raise_()
        _app.processEvents()
        assert tag in move(), (
            f"the {tag} pane was shown and the cursor move did not refresh it: the "
            "hidden-dock check below would pass whatever the guards do")

    for dock in docks.values():
        dock.hide()
    _app.processEvents()
    move()

    assert not touched, (
        f"a cursor move rebuilt {touched} while those docks were hidden — the per-dock "
        "guards in _apply_cursor_heavy are the reason closing a tab restores "
        "responsiveness")
