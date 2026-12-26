"""Save Workspace while a workspace is opening is refused with a box and writes nothing; once
the open is over, by its apply, a newer open or its loads ending, Save works."""
from __future__ import annotations

import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from test_links_gui import _flow_control, _with_added_link

pytestmark = pytest.mark.gui


def _opening(tmp_path, monkeypatch, n_links: int, hold: str = "worker"):
    """A window opening an `n_links`-Link workspace whose second Link is held: on the load
    worker ("worker", so a load is running) or before it is asked for ("unasked"). Returns
    (window, the gate releasing the worker, the boxes shown, the path Save writes to)."""
    win, _a, _b = _with_added_link()
    for _ in range(n_links - 2):
        win.load_session(_flow_control(win), add_link=True)
    saved = str(tmp_path / "saved.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (saved, ""))
    win.save_workspace()
    gate, built = threading.Event(), []
    ctl = win._workspace_ctl
    real_build, real_load = ctl.build_link_session, win._load_async

    def build(spec, **kw):
        built.append(spec.name)
        if len(built) > 1:
            gate.wait(60)
        return real_build(spec, **kw)

    def unasked(*a, **k):
        return None if k.get("kind") == "add" else real_load(*a, **k)
    monkeypatch.setattr(ctl, "build_link_session", build)
    if hold == "unasked":
        monkeypatch.setattr(win, "_load_async", unasked)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (saved, ""))
    win.open_workspace()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (
            len(built) < 2 if hold == "worker" else win._load_thread is not None):
        QApplication.processEvents()
        time.sleep(0.01)
    boxes: list = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: boxes.append(a[1:3]))
    target = str(tmp_path / "during.swi3s")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (target, ""))
    return win, gate, boxes, target


def _links_in(path: str) -> int:
    with open(path, encoding="utf-8") as f:
        return len(json.load(f)["links"])


@pytest.mark.parametrize("n_links", [2, 3])
def test_save_refused_during_open(tmp_path, monkeypatch, n_links):
    win, gate, boxes, target = _opening(tmp_path, monkeypatch, n_links)
    win.save_workspace()
    assert boxes == [("Workspace opening", "Wait until the workspace has opened, then save.")]
    assert not os.path.exists(target)
    gate.set()
    pump_loads(win)
    win.save_workspace()
    assert _links_in(target) == n_links


def test_save_allowed_after_a_superseded_open(tmp_path, monkeypatch):
    win, gate, boxes, target = _opening(tmp_path, monkeypatch, 2)
    win._open_gen += 1                                   # a newer open was asked for
    try:
        win.save_workspace()
    finally:
        gate.set()
        pump_loads(win)
    assert boxes == [] and os.path.exists(target)


def test_a_landing_after_the_recorder_is_removed_records_nothing(tmp_path, monkeypatch):
    """Once a newer open is counted, the open's recorder removes itself at the next event;
    a Link of the open landing after that records no change and raises nothing."""
    from PySide6.QtCore import QEvent
    win, gate, _boxes, _target = _opening(tmp_path, monkeypatch, 2)
    ctl = win._workspace_ctl
    assert ctl._input is not None
    win._open_gen += 1                                   # a newer open was asked for
    QApplication.sendEvent(win, QEvent(QEvent.User))
    assert ctl._input is None
    ctl._watch_settle()
    assert ctl._kept == {}
    gate.set()
    pump_loads(win)
    assert ctl._kept == {}


def test_save_allowed_once_nothing_is_loading(tmp_path, monkeypatch):
    """An open whose remaining Links never load (cancelled: nothing loading, no apply) does
    not hold Save."""
    win, gate, boxes, target = _opening(tmp_path, monkeypatch, 2, hold="unasked")
    win.save_workspace()
    assert boxes == [] and os.path.exists(target)
