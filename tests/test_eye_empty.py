"""A Timing pane with nothing to draw says why, over a [0, 1] frame with no ticks left from
an earlier drawing, and offers no worst UI: no timing, every edge flavour hidden, a filter
leaving no transition, every flavour with data hidden, every margin zero. Offscreen Qt."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pyqtgraph as pg
import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.session import Session
from swi3s_studio.ui.eye_view import EyeView, _cat_specs

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])


def _view():
    ev = EyeView()
    s = Session.from_demo(64)
    ev.set_capture(s.capture)
    ev.set_analysis_context(s.segments, s.timing_regions(), s.timing_column_roles)
    ev._render()
    return ev


def _no_timing(ev):
    ev._timing = None


def _all_hidden(ev):
    ev._cat_hidden = {(ck, dk) for ck, dk, _l, _c in _cat_specs()}


def _filter_empty(ev):
    for it in ev._filter_items:
        it["action"].setChecked(False)


def _data_flavours_hidden(ev):
    """One clock edge only, as a DLV capture measures: the flavours of that edge hidden, the
    other edge's flavours, which have no data, shown."""
    t = ev._timing
    t.tr_setup_clk_rising[:] = False
    t.tr_hold_clk_rising[:] = False
    ev._cat_hidden = {(ck, dk) for ck, dk, _l, _c in _cat_specs() if not ck}


def _all_zero(ev):
    t = ev._timing
    t.tr_setup_ns[:] = 0.0
    t.tr_hold_ns[:] = 0.0


_REASONS = {"no_timing": (_no_timing, "No timing"), "all_hidden": (_all_hidden, "hidden"),
            "filter": (_filter_empty, "filter"), "all_zero": (_all_zero, "zero"),
            "data_flavours_hidden": (_data_flavours_hidden, "with data is hidden")}


@pytest.mark.parametrize("reason", sorted(_REASONS))
def test_an_empty_pane_says_why(reason):
    ev = _view()
    assert ev._setup_plot.getAxis("bottom")._tickLevels      # a drawing with ticks first
    change, word = _REASONS[reason]
    change(ev)
    ev._redraw()
    notes = [i for i in ev._setup_plot.items() if isinstance(i, pg.TextItem)]
    assert notes and word in notes[0].toPlainText()
    for p in (ev._setup_plot, ev._hold_plot):
        assert np.allclose(p.viewRange()[0], [0, 1])
        assert p.getAxis("bottom")._tickLevels in ([[]], [])
    assert not ev._worst_view.isEnabled()
    ev.deleteLater()
