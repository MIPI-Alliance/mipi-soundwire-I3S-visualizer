"""A bookmark's hit tolerance and drag snap read the active Link's decode without a guard:
the tolerance is half the samples per UI, 1 where the UI rate gives none, and a dragged
bookmark lands on the nearest UI boundary (a sample a UI opens at, or where the last UI
closes, at most the capture's last sample), on a forwarded and a recovered clock alike."""
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pytest
from edge_windows import row_log, rsps, session

from swi3s_studio.ui.bookmarks_controller import BookmarksController


def _ctl(sess):
    return BookmarksController(SimpleNamespace(_session=sess))


@pytest.mark.parametrize("ui_rate", [0, None, float("nan"), float("inf"), -5.0])
def test_the_tolerance_is_one_sample_where_the_ui_rate_gives_none(ui_rate):
    assert _ctl(SimpleNamespace(sample_rate_hz=1_000_000, ui_rate_hz=ui_rate))._tolerance() == 1


def test_the_tolerance_is_half_the_samples_per_ui():
    assert _ctl(SimpleNamespace(sample_rate_hz=1_000_000, ui_rate_hz=50_000.0))._tolerance() == 10
    assert _ctl(SimpleNamespace(sample_rate_hz=10, ui_rate_hz=10.0))._tolerance() == 1
    assert _ctl(None)._tolerance() == 1


def _ceil(q: Fraction) -> int:
    return -((-q.numerator) // q.denominator)


def _boundaries_near(s, x: int) -> np.ndarray:
    """The UI boundaries around sample `x`, from the capture's own records: sample 0 and every
    clock edge on a forwarded clock. On DLV, by the recovered clock's rule (UI c of row n spans
    [row_sync + c * width, row_sync + (c + 1) * width), its last UI reaching to the next row's
    sync), read in exact rationals: sample 0 and, of the rows around `x`, each row's sync (but
    UI 0's), the least integer at or past row_sync + c * width for each later UI c that opens
    below the next row's sync, and the same for where the last row's last UI closes. Each is
    at most the capture's last sample."""
    last = s.last_sample()
    if not s.is_dlv:
        ce = np.asarray(s.capture.edges("clock"), dtype=np.int64)
        return np.unique(np.minimum(np.append(ce, 0), last))
    rs, fu, w, total = row_log(s)
    n = int(np.searchsorted(rs, x, side="right")) - 1
    out = [0]
    for k in range(max(0, n - 1), min(rs.size, n + 3)):
        last_row = k + 1 == rs.size
        count = (total if last_row else int(fu[k + 1])) - int(fu[k])
        width = Fraction(float(w[k]))
        opens = [_ceil(int(rs[k]) + c * width) for c in range(1, count + last_row)]
        if not last_row:
            opens = [b for b in opens if b < int(rs[k + 1])]
        out += ([int(rs[k])] if fu[k] > 0 else []) + opens   # UI 0 opens at 0
    return np.unique(np.minimum(np.asarray(out, dtype=np.int64), last))


@pytest.mark.parametrize("name", ["phy2-cold", "phy1-cut", "tied-phy1", "tied-phy2", "phy3-cold",
                                  "dlv-join-245.76--100", "dlv-join-245.76-+100",
                                  "dlv-cold-245.76-+100", "dlv-join-491.52--100",
                                  "over-cold-100-+0-4"])
def test_a_dragged_bookmark_snaps_to_the_nearer_ui_boundary(name):
    """A dragged bookmark lands on the nearest UI boundary, the earlier of two as near, the
    last UI's closing edge included, and never past the capture's last sample (the last UI
    of a recovered clock can close one sample past it)."""
    s = session(name)
    ctl = _ctl(s)
    marks = rsps(s)
    end = int(s.row_clock.first_sample_of_ui(s.total_uis()))
    probes = [0, 1] + [int(m) + d for m in marks[:: max(1, marks.size // 25)] for d in (-3, 0, 7)]
    probes += [end + d for d in (-40, -3, -2, -1, 0, 1, 5, 1000)]
    bad = []
    for x in probes:
        b = _boundaries_near(s, x)
        i = int(np.searchsorted(b, x, side="right"))
        want = min(b[max(0, i - 1):i + 1].tolist(), key=lambda e: abs(e - x))
        if ctl._snap_to_edge(x) != want:
            bad.append((x, ctl._snap_to_edge(x), want))
    assert not bad, bad[:5]
    assert max(ctl._snap_to_edge(x) for x in probes) <= s.last_sample()
    assert ctl._snap_to_edge(17, session=SimpleNamespace(row_clock=SimpleNamespace(total_uis=0))) == 17


@pytest.mark.parametrize("name", ["phy2-cold", "phy3-cold"])
def test_a_bookmark_midway_between_two_boundaries_snaps_to_the_earlier(name):
    """A bookmark dragged to the sample midway between two UI boundaries lands on the earlier,
    on a forwarded and a recovered clock."""
    s = session(name)
    ctl = _ctl(s)
    clock = s.row_clock
    opens = np.asarray(clock.first_sample_of_ui(np.arange(1, min(clock.total_uis, 4000))))
    a, b = opens[:-1], opens[1:]
    even = np.flatnonzero((b - a >= 2) & ((b - a) % 2 == 0))[:50]
    assert even.size, "no pair of boundaries an even number of samples apart"
    bad = [(int(a[k]), int(b[k])) for k in even
           if ctl._snap_to_edge(int((a[k] + b[k]) // 2)) != int(a[k])]
    assert not bad, bad[:5]
