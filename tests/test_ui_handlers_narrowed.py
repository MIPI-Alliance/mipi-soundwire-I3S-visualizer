"""The UI's handlers catch only what they name: a missing PyObjC, a wheel event without an
orientation, a sample that is no number. Anything else propagates, and the two teardown
paths (window close, interpreter exit) report a failure and go on with the rest."""
from __future__ import annotations

import logging
import math
import os
import sys
import types

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtWidgets import QApplication, QWidget
from test_plot_widgets import _box, _wheel

from swi3s_studio import app as _app
from swi3s_studio.ui import main_window as _mw
from swi3s_studio.ui.audio_view import AudioView
from swi3s_studio.ui.raw_view import RawCaptureView
from swi3s_studio.ui.timeline import TimelineRibbon

pytestmark = pytest.mark.gui


def _qapp():
    return QApplication.instance() or QApplication([])


class _Fails:
    """Every attribute and every call raises: a PyObjC whose AppKit differs."""

    def __getattr__(self, name):
        raise RuntimeError(f"AppKit has no {name}")

    def __call__(self, *_a, **_k):
        raise RuntimeError("AppKit call failed")


class _Win:
    def raise_(self):
        pass

    def activateWindow(self):  # noqa: N802 - the Qt name
        pass


_COCOA = {
    "set_regular_activation_policy": ("AppKit", lambda: _app._set_regular_activation_policy()),
    "activate": ("AppKit", lambda: _app._activate(_Win())),
    "name_macos_app_menu": ("Foundation", lambda: _app._name_macos_app_menu()),
    "strip_fullscreen_menu_item":
        ("AppKit", lambda: _mw.MainWindow._strip_macos_fullscreen_menu_item(None)),
}


@pytest.mark.parametrize("case", sorted(_COCOA))
def test_a_cocoa_call_that_fails_is_not_swallowed(case, monkeypatch):
    module, call = _COCOA[case]
    fake = types.ModuleType(module)
    fake.__getattr__ = lambda name: _Fails()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, module, fake)
    with pytest.raises(RuntimeError):
        call()


@pytest.mark.parametrize("case", sorted(_COCOA))
def test_without_pyobjc_each_cocoa_step_is_skipped(case, monkeypatch):
    """Guard: no PyObjC is the one condition each Cocoa step absorbs."""
    module, call = _COCOA[case]
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, module, None)          # import raises ImportError
    assert call() is None


class _Joins(QWidget):
    def __init__(self, fails: bool):
        super().__init__()
        self.fails, self.joined = fails, False

    def join_worker_threads(self):
        self.joined = True
        if self.fails:
            raise RuntimeError("join failed")


def test_a_window_that_cannot_join_at_exit_is_reported_and_the_rest_are_joined(caplog):
    _qapp()
    bad, good = _Joins(True), _Joins(False)
    try:
        with caplog.at_level(logging.ERROR, logger=_mw.__name__):
            _mw._join_main_window_threads_at_exit()
        assert good.joined and bad.joined
        assert any("did not join" in r.getMessage() and r.exc_info for r in caplog.records)
    finally:
        bad.deleteLater()
        good.deleteLater()


class _Stops:
    def __init__(self, fails: bool):
        self.fails, self.stopped = fails, False

    def hard_stop(self):
        self.stopped = True
        if self.fails:
            raise RuntimeError("sink failed")


def test_a_view_that_cannot_stop_at_close_is_reported_and_the_window_closes(caplog,
                                                                            monkeypatch):
    _qapp()
    w = _mw.MainWindow()
    views = [_Stops(True), _Stops(False)]
    monkeypatch.setattr(type(w._audio_lanes), "views", property(lambda _self: views))
    closed = []
    w.closed.connect(lambda: closed.append(True))
    with caplog.at_level(logging.ERROR, logger=_mw.__name__):
        w.close()
    assert all(v.stopped for v in views) and closed == [True]
    assert any("did not stop" in r.getMessage() and r.exc_info for r in caplog.records)


class _NoOrientation:
    """A wheel event with every method of `ev` but orientation(), as a QWheelEvent."""

    def __init__(self, ev):
        self._ev = ev

    def __getattr__(self, name):
        if name == "orientation":
            raise AttributeError(name)
        return getattr(self._ev, name)


def test_a_wheel_event_without_an_orientation_zooms_as_a_vertical_one():
    """Guard: the one absence the wheel handler absorbs."""
    vertical, bare = _box(), _box()
    vertical.wheelEvent(_wheel(120, Qt.Vertical))
    bare.wheelEvent(_NoOrientation(_wheel(120, Qt.Vertical)))
    assert bare.viewRange()[0] == pytest.approx(vertical.viewRange()[0])


def test_a_wheel_event_whose_orientation_fails_is_not_swallowed():
    class _Broken(_NoOrientation):
        def orientation(self):
            raise RuntimeError("no orientation")

    with pytest.raises(RuntimeError):
        _box().wheelEvent(_Broken(_wheel(120, Qt.Vertical)))


def _fails(_sample):
    raise RuntimeError("row label failed")


def test_the_timeline_hover_does_not_swallow_a_failing_row_label():
    _qapp()
    r = TimelineRibbon()
    r.resize(1000, TimelineRibbon.BAND_HEIGHT)
    r.set_events([], 1_000_000)
    r.set_sample_rate(1_000_000)
    r.set_commit_points([800_000])
    r.set_row_label(_fails)
    with pytest.raises(RuntimeError):
        r._hover_text(r._x_for(800_000))


class _Rect:
    def contains(self, _pos):
        return True


def _plot(x):
    vb = types.SimpleNamespace(mapSceneToView=lambda _p: QPointF(x, 0.0),
                               viewRange=lambda: [[0.0, 1.0], [0.0, 1.0]])
    return types.SimpleNamespace(sceneBoundingRect=_Rect, vb=vb, getViewBox=lambda: vb)


def _audio_hover(x, label, monkeypatch):
    shown = []
    monkeypatch.setattr("swi3s_studio.ui.audio_view.QToolTip.showText",
                        lambda *a: shown.append(a[1]))
    view = types.SimpleNamespace(_row_label=label, _store=object(), _plots=[])
    AudioView._on_plot_hover(view, QPointF(), _plot(x))
    return shown


@pytest.mark.parametrize("x", [math.nan, math.inf, -1.0])
def test_the_audio_hover_shows_no_row_where_there_is_no_sample(x, monkeypatch):
    called = []
    assert _audio_hover(x, called.append, monkeypatch) == [] and called == []


def test_the_audio_hover_shows_the_row_and_does_not_swallow_a_failing_label(monkeypatch):
    assert _audio_hover(1234.4, lambda s: s // 10, monkeypatch) == ["Row 123"]
    with pytest.raises(RuntimeError):
        _audio_hover(1234.0, _fails, monkeypatch)


def test_the_raw_hover_does_not_swallow_a_failing_row_label(monkeypatch):
    monkeypatch.setattr("swi3s_studio.ui.raw_view.QToolTip.hideText", lambda: None)
    view = types.SimpleNamespace(
        _row_label=_fails, _show_cds=True, _total=1000, _plot=_plot(0.5), _rate=1000.0,
        _row_samples=10.0, _commit_samples=np.array([500]), _cds_samples=np.array([], int))
    with pytest.raises(RuntimeError):
        RawCaptureView._on_hover(view, QPointF())
