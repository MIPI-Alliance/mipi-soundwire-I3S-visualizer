"""Filter & Gain's coupled fields: one gain value shown three ways (the gain box, its slider and
New Peak). A field typed key by key keeps its text as typed, the gain a typed New Peak derives
is rounded down to 0.1 dB, so the peak never ends above the value typed, and a click on Apply
that does not take focus applies what is typed. The oracle for "as typed" is an unconnected
spin box of the same configuration fed the same keys. Offscreen Qt."""
import math
import os
import random

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFocusEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDoubleSpinBox
from test_stream_processing import _store, _tone

from swi3s_studio.store.audio_store import StreamProcessing

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_EPS = 1e-6


def _floor10(x):
    return math.floor(x * 10 + _EPS) / 10


def _dialog(monkeypatch, peak):
    from swi3s_studio.ui.audio_process_dialog import StreamProcessingDialog
    store = _store([_tone()])
    monkeypatch.setattr(store, "peak_db", lambda *_a, **_k: peak)
    dlg = StreamProcessingDialog(store, 1, 2, preview=lambda _p: None)
    dlg._apply_btn.setFocusPolicy(Qt.TabFocus)          # a click leaves focus where it is
    return dlg


def _twin(box):
    """An unconnected spin box configured as `box`."""
    t = QDoubleSpinBox()
    t.setRange(box.minimum(), box.maximum())
    t.setDecimals(box.decimals())
    t.setSingleStep(box.singleStep())
    t.setValue(box.value())
    return t


def _type(box, text):
    box.setFocus()
    box.selectAll()
    QTest.keyClicks(box, text)


def _type_both(box, text):
    oracle = _twin(box)
    _type(oracle, text)
    _type(box, text)
    return oracle


_PEAKS = [round(random.Random(s).uniform(-60.0, -0.05), 3) for s in range(20)]
_PEAK_TEXTS = ["-3", "-12.25", "-0.5", "0", "-6.1", "-1.05", "-20", "-.3"]


@pytest.mark.parametrize("text", _PEAK_TEXTS)
@pytest.mark.parametrize("peak", _PEAKS)
def test_new_peak_key_by_key(monkeypatch, peak, text):
    dlg = _dialog(monkeypatch, peak)
    oracle = _type_both(dlg._new_peak, text)
    QTest.mouseClick(dlg._apply_btn, Qt.LeftButton)
    want = oracle.value()
    assert dlg._new_peak.text() == oracle.text()
    gain = dlg.chosen().gain_db
    assert gain == pytest.approx(_floor10(want - peak), abs=_EPS)
    assert peak + gain <= want + _EPS


_GAIN_TEXTS = ["1.5", "-2.5", "0.1", "-0.7", "3", "-12.3", "6.5", "-.5", "10.9", "-1", "0",
               "2.25"]


@pytest.mark.parametrize("text", _GAIN_TEXTS)
@pytest.mark.parametrize("peak", [-30.0, -12.34, -6.0])
def test_gain_key_by_key(monkeypatch, peak, text):
    dlg = _dialog(monkeypatch, peak)
    dlg._clip.setChecked(True)
    oracle = _type_both(dlg._gain, text)
    QTest.mouseClick(dlg._apply_btn, Qt.LeftButton)
    assert dlg._gain.text() == oracle.text()
    assert dlg.chosen().gain_db == pytest.approx(oracle.value(), abs=_EPS)


@pytest.mark.parametrize("commit", ["enter", "focus"])
@pytest.mark.parametrize(("peak", "text", "shown"), [
    (-80.0, "50", "20.0"), (-0.5, "-150", "-100.5"), (-4.958, "-0.5", "-0.6"),
    (-60.0, "-20", "-20.0")])
def test_committed_new_peak_shows_the_peak_in_effect(monkeypatch, peak, text, shown, commit):
    """A New Peak whose gain clamps at the gain limit, or is rounded down, shows the peak the
    gain in effect gives once committed by Enter or by focus leaving it."""
    dlg = _dialog(monkeypatch, peak)
    dlg.show()
    _type(dlg._new_peak, text)
    if commit == "enter":
        QTest.keyClick(dlg._new_peak, Qt.Key_Return)
    else:                                       # focus leaves it, as a click elsewhere does
        _app.sendEvent(dlg._new_peak, QFocusEvent(QEvent.FocusOut, Qt.MouseFocusReason))
    gain = dlg._gain.value()
    assert dlg._new_peak.text() == shown
    assert float(shown) == pytest.approx(round(peak + gain, 1), abs=_EPS)
    assert dlg._gain.text() == f"{gain:.1f}"


@pytest.mark.parametrize("target", [0.0, -0.1, -0.5, -3.0, -6.0, -20.0])
def test_derived_gain_floored(monkeypatch, target):
    """300 seeded peaks: the peak a New Peak derives is never above it, and at target 0
    Apply is enabled without Allow clipping."""
    rng = random.Random(118)
    above = []
    for _ in range(300):
        peak = round(rng.uniform(-60.0, -0.01), 4)
        dlg = _dialog(monkeypatch, peak)
        dlg._new_peak.setValue(target - 1.0)       # as typing does, the value changes
        dlg._new_peak.setValue(target)
        if peak + dlg._gain.value() > target + _EPS or not dlg._apply_btn.isEnabled():
            above.append(peak)
        dlg.deleteLater()
    assert above == []


@pytest.mark.parametrize("field", ["gain", "new_peak"])
def test_apply_after_typing_tabfocus(monkeypatch, field):
    """A value typed, then Apply clicked without taking focus: the applied gain is the
    typed one, and the clipping guard judges it."""
    dlg = _dialog(monkeypatch, -10.0)
    box = dlg._gain if field == "gain" else dlg._new_peak
    _type(box, "12.5" if field == "gain" else "2.5")         # both above 0 dB
    QTest.mouseClick(dlg._apply_btn, Qt.LeftButton)
    assert not dlg._apply_btn.isEnabled() and dlg.result() == 0
    dlg._clip.setChecked(True)
    QTest.mouseClick(dlg._apply_btn, Qt.LeftButton)
    assert dlg.chosen().gain_db == pytest.approx(12.5)


def test_corner_frequency_control(monkeypatch):
    """Control: the corner box and its slider stay coupled."""
    dlg = _dialog(monkeypatch, -10.0)
    dlg._hp_on.setChecked(True)
    _type(dlg._corner, "100")
    pos = dlg._corner_slider.value()
    dlg._corner_slider.setValue(pos + 10)
    assert dlg._corner.value() > 100
    assert isinstance(dlg.processing(), StreamProcessing)


@pytest.mark.parametrize("change", ["dc", "highpass", "corner"])
@pytest.mark.parametrize("text", ["-3", "-0.5", "-12.3"])
def test_new_peak_typed_while_a_remeasure_waits_is_against_the_fields_peak(monkeypatch,
                                                                             change, text):
    """A filter change re-measures after a pause; a New Peak typed before it is taken against
    the peak of the fields as set, and its text stays as typed."""
    from swi3s_studio.ui.audio_process_dialog import StreamProcessingDialog
    store = _store([_tone()])

    def peak_db(_d, _p, highpass_hz=None, dc_block=False):
        return (-10.0 + 4.0 * bool(dc_block) + 3.0 * (highpass_hz is not None)
                + 0.5 * (highpass_hz or 0) / 1000)
    monkeypatch.setattr(store, "peak_db", peak_db)
    dlg = StreamProcessingDialog(store, 1, 2, preview=lambda _p: None)
    dlg._apply_btn.setFocusPolicy(Qt.TabFocus)
    dlg._clip.setChecked(True)
    {"dc": lambda: dlg._dc.setChecked(not dlg._dc.isChecked()),
     "highpass": lambda: dlg._hp_on.setChecked(not dlg._hp_on.isChecked()),
     "corner": lambda: dlg._corner.setValue(dlg._corner.value() + 1000.0)}[change]()
    assert dlg._remeasure.isActive()
    oracle = _type_both(dlg._new_peak, text)
    QTest.mouseClick(dlg._apply_btn, Qt.LeftButton)
    applied = dlg.chosen()
    peak = peak_db(1, 2, dlg._corner.value() if dlg._hp_on.isChecked() else None,
                   dlg._dc.isChecked())
    assert dlg.peak_db() == peak
    assert applied.gain_db == _floor10(float(text) - peak)
    assert dlg._new_peak.text() == oracle.text()
