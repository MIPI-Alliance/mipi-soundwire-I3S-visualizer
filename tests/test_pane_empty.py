"""A pane with nothing to draw says why: with no capture open, over a capture with nothing
decoded, with every Audio channel hidden, and over Timing results with no margins. The Capture
pane draws the wire of any capture. Offscreen Qt."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication, QLabel

from swi3s_studio.ingest.capture import Capture
from swi3s_studio.session import Session

pytestmark = pytest.mark.gui

_PANES = {
    "raw": lambda w: w._raw_view,
    "symbol": lambda w: w._symbol_view,
    "audio": lambda w: w._audio_view,
    "pair": lambda w: w._pair_view,
}


def _window():
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    w = MainWindow()
    w.resize(1400, 900)
    w.show()
    QApplication.processEvents()
    return w


def _notes(pane) -> list:
    """The texts of the notes shown over `pane`."""
    return [lbl.text() for lbl in pane.findChildren(QLabel)
            if type(lbl).__name__.endswith("EmptyHint") and not lbl.isHidden()]


def _undecodable() -> Session:
    """A free-running clock over a data line that never moves: nothing decodes."""
    clock = np.arange(1, 20_000, 2, dtype=np.uint64) * 5
    return Session(Capture(clock_edges=clock, data_edges=np.zeros(0, np.uint64),
                           initial_clock=False, initial_data=False,
                           sample_rate_hz=100_000_000, source="idle"))


@pytest.mark.parametrize("pane", sorted(_PANES))
def test_a_pane_with_no_capture_says_so(pane):
    w = _window()
    assert _notes(_PANES[pane](w)) == ["No capture open"]


@pytest.mark.parametrize("pane, reason", [
    ("symbol", "No CDS symbols decoded in this capture."),
    ("audio", "No audio decoded in this capture."),
])
def test_a_capture_with_nothing_decoded_says_why(pane, reason):
    w = _window()
    w.load_demo()
    pump_loads(w)
    w.load_session(_undecodable())
    pump_loads(w)
    assert _notes(_PANES[pane](w)) == [reason]
    assert w._audio_view.plot_count == 0 and w._symbol_view.rowCount() == 0


def test_the_capture_pane_draws_the_wire_of_a_capture_with_nothing_decoded():
    """Guard: the Capture pane has content for any capture, so it has no note."""
    w = _window()
    w.load_session(_undecodable())
    pump_loads(w)
    x, _y = w._raw_view._dp_curve.getData()
    assert x is not None and len(x) > 0
    assert _notes(w._raw_view) == []


def test_audio_with_every_channel_hidden_says_why_until_one_is_shown():
    w = _window()
    w.load_demo()
    pump_loads(w)
    av = w._audio_view
    shown = av.channel_selection()
    assert _notes(av) == []
    av.set_channel_selection(set())
    assert av.plot_count == 0
    assert _notes(av) == ["Every channel is hidden: tick one in the channel list."]
    av.set_channel_selection({sorted(shown)[0]})
    assert av.plot_count == 1 and _notes(av) == []


def test_timing_results_with_no_margins_say_why_until_a_recompute_succeeds():
    """A Timing input the model cannot evaluate (a 100 % slew tolerance) clears the results;
    the note over them gives the reason, and goes once a recompute succeeds."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv.resize(1200, 800)
    tv.show()
    tv.flush_recompute()
    assert _notes(tv._tree) == []
    box = tv._max[("proposed", "τ (per-edge slew)")]
    box.setValue(100.0)
    tv.flush_recompute()
    notes = _notes(tv._tree)
    assert tv._tree.topLevelItemCount() == 0 and len(notes) == 1
    assert notes[0] == "No margins. " + tv._compute_error
    box.setValue(5.0)
    tv.flush_recompute()
    assert _notes(tv._tree) == [] and tv._tree.topLevelItemCount() > 0
    tv.close()
