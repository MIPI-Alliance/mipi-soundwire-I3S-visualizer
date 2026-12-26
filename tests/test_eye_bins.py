"""Timing histogram bars: with a known rate each bar is m whole sample periods, half-open, so
every margin lands in one bar (the largest inside the last), margins that occur equally often
draw equal bars whatever their phase, and every edge is a multiple of m x T. The real
`_draw_sides`, its bars read at `_hist_curve`. Offscreen Qt."""
import math
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.ui.eye_view import EyeView, _cat_specs

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_RATES = [500e6, 98.304e6, 24.576e6]
_KS = [5, 30, 39, 40, 41, 50, 99, 100, 150]
_PHASES = {"0": (0.0,), "half": (0.5,), "quarter": (0.25,), "0+half": (0.0, 0.5),
           "phy3": (1 / 3, 2 / 3)}


def _bars(monkeypatch, rate, k, phases, zoom=None):
    ev = EyeView()
    ev._rate = rate
    t = 1e9 / rate
    q = np.repeat(np.arange(k), len(phases))
    v = t * (q + np.tile(phases, k))
    ck, dk = _cat_specs()[0][:2]
    ev._sides = {"setup": (v, np.full(v.size, ck)), "hold": (v, np.full(v.size, ck)),
                 "data_rising": np.full(v.size, dk)}
    if zoom is not None:
        ev._x_span = {"setup": float(v.max()) * zoom}
    seen = []
    monkeypatch.setattr(EyeView, "_hist_curve",
                        staticmethod(lambda _p, e, c, _col: seen.append((np.asarray(e),
                                                                         np.asarray(c)))))
    ev._draw_sides()
    ev.deleteLater()
    return t, v, seen[0]


@pytest.mark.parametrize("zoom", [None, 0.62], ids=["whole", "zoomed"])
@pytest.mark.parametrize("phase", sorted(_PHASES))
@pytest.mark.parametrize("k", _KS)
@pytest.mark.parametrize("rate", _RATES)
def test_bars_are_whole_sample_periods(monkeypatch, rate, k, phase, zoom):
    t, v, (edges, counts) = _bars(monkeypatch, rate, k, _PHASES[phase], zoom)
    hi = float(v.max()) * (zoom or 1.0)               # the span shown
    shown = v[v <= hi * (1 + 1e-9)]
    m = max(1, math.ceil((math.floor(hi / t + 1e-6) + 1) / 40))
    # (i) every value in one bar, the span's end inside the last
    assert int(counts.sum()) == shown.size
    assert edges[-2] <= hi * (1 + 1e-9) and shown.max() < edges[-1]
    # (iii) every edge a multiple of m x T
    assert np.allclose(edges / (m * t), np.round(edges / (m * t)), atol=1e-6)
    # (ii) equal frequencies give equal bars; the last bar may hold fewer quanta
    whole = counts[:-1] if len(counts) > 1 else counts
    assert len(set(whole.tolist())) <= 1, counts.tolist()


@pytest.mark.parametrize("rate,k", [(625e6, 81), (625e6, 200), (98.304e6, 2481),
                                    (3e6, 2485)])
def test_a_margin_on_a_bar_boundary_lands_in_its_own_bar(monkeypatch, rate, k):
    """A margin of q whole periods is in bar q // m, also where m x T in floating point
    does not divide q x T exactly."""
    _t, _v, (_edges, counts) = _bars(monkeypatch, rate, k, (0.0,))
    m = max(1, math.ceil(k / 40))
    assert counts.tolist() == np.bincount(np.arange(k) // m).tolist()
