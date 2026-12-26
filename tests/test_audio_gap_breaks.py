"""The Audio line breaks exactly at the store's transport gaps: a clumped stream the store
reports gap-free (samples in clumps of g, then a pause) draws one line at every zoom, and a
stream with gaps breaks between the bins that straddle each one, and nowhere else.
Offscreen Qt."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.ui.audio_view import AudioView

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])


class _Store:
    def __init__(self, gaps):
        self._gaps = np.asarray(gaps, dtype=np.int64)

    def transport_gaps(self, _d, _p, _c):
        return self._gaps


def _clumped(n, g, pause):
    """Capture positions of n samples arriving in clumps of g, `pause` rows between."""
    i = np.arange(n)
    return (i // g) * (g + pause) + i % g


def _breaks(av, xi, x):
    conn = av._connect_mask(0, 1, 0, xi, x)
    if isinstance(conn, str):
        return set()
    return {k for k in range(len(x) - 1) if conn[2 * k + 1] == 0}


def _view(n, zoom):
    """The envelope's bin indices for the first `zoom` of n samples: up to 1800 bins, one
    per sample when zoomed in that far."""
    shown = max(2, int(n * zoom))
    return np.unique(np.linspace(0, shown - 1, min(1800, shown)).astype(np.int64))


@pytest.mark.parametrize("zoom", [1.0, 0.1, 0.01], ids=["whole", "0.1", "0.01"])
@pytest.mark.parametrize("g", [2, 4])
def test_a_gap_free_clumped_stream_draws_one_line(g, zoom):
    av = AudioView()
    av._store = _Store([])
    pos = _clumped(20_000, g, 37)
    xi = _view(pos.size, zoom)
    assert _breaks(av, xi, pos[xi].astype(float)) == set()
    av.deleteLater()


@pytest.mark.parametrize("zoom", [1.0, 0.7])
@pytest.mark.parametrize("g", [1, 2, 4])
def test_a_stream_with_gaps_breaks_at_them_only(g, zoom):
    gaps = [4_999, 12_345]
    av = AudioView()
    av._store = _Store(gaps)
    pos = _clumped(20_000, g, 37).astype(float)
    pos[5_000:] += 1e6                                 # a long stop after each gap
    pos[12_346:] += 1e6
    xi = _view(pos.size, zoom)
    want = {k for k in range(xi.size - 1) for gi in gaps if xi[k] <= gi < xi[k + 1]}
    assert _breaks(av, xi, pos[xi]) == want
    av.deleteLater()
