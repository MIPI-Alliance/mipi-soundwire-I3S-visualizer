"""The Import warnings window: a load, or any import a window runs, that raised import
warnings shows them in one non-modal window per import, with a count in the status bar."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import pump_loads
from PySide6.QtWidgets import QApplication

from swi3s_studio import import_notes

pytestmark = pytest.mark.gui


def _window():
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    return MainWindow()


def _demo(win):
    from swi3s_studio.session import Session
    return Session.from_demo(300, cold_start=True, phy=2, register_map=win._rmap)


def test_a_load_with_warnings_opens_one_non_modal_window_listing_them():
    win = _window()

    def factory():
        import_notes.warn("cap.vcd", "12 lines were not read (first at line 40)")
        import_notes.warn("cap.vcd", "timestamps go backwards at 2 places; reordered")
        return _demo(win)

    win._load_async(factory)
    pump_loads(win)
    dlgs = win.import_warning_dialogs()
    assert len(dlgs) == 1
    dlg = dlgs[0]
    assert dlg.isVisible() and not dlg.isModal()
    assert dlg.windowTitle() == "Import warnings — cap.vcd"
    assert dlg.lines() == ["cap.vcd: 12 lines were not read (first at line 40)",
                           "cap.vcd: timestamps go backwards at 2 places; reordered"]
    assert "2 import warnings in cap.vcd" in win._status.text()
    assert [n.source for n in win._session.import_warnings] == ["cap.vcd", "cap.vcd"]


def test_a_clean_load_opens_no_window():
    win = _window()
    win._load_async(lambda: _demo(win))
    pump_loads(win)
    assert win.import_warning_dialogs() == []
    assert win._session.import_warnings == []
    assert "import warning" not in win._status.text()


def test_each_import_gets_its_own_window_and_closing_one_deletes_it():
    win = _window()
    with win.reporting_import():
        import_notes.warn("one.csv", "a")
    with win.reporting_import():
        import_notes.warn("two.json", "b")
    dlgs = win.import_warning_dialogs()
    assert [d.windowTitle() for d in dlgs] == ["Import warnings — one.csv",
                                               "Import warnings — two.json"]
    dlgs[0].close()
    QApplication.processEvents()
    QApplication.sendPostedEvents(None, 0)      # the deferred delete of WA_DeleteOnClose
    assert [d.windowTitle() for d in win.import_warning_dialogs()] == [
        "Import warnings — two.json"]


def test_a_failed_import_shows_its_error_not_a_warnings_window():
    win = _window()
    with pytest.raises(ValueError, match="unreadable"):
        with win.reporting_import():
            import_notes.warn("bad.csv", "x")
            raise ValueError("unreadable")
    assert win.import_warning_dialogs() == []


@pytest.mark.parametrize("thread", ["gui", "worker"])
def test_a_move_to_memory_after_the_load_opens_a_warnings_window(monkeypatch, thread):
    """A large capture's audio that moves to memory after the load, its temporary folder
    refusing a file, opens an Import warnings window naming the capture and the reason and
    counts it in the status bar, whether the move ran on the window's thread or another."""
    import errno
    import threading

    import fault_fs
    from PySide6.QtCore import QCoreApplication

    from swi3s_studio.session import Session
    from swi3s_studio.store.audio_store import StreamProcessing
    monkeypatch.setattr(Session, "LARGE_CAPTURE_AUDIO_BYTES", -1)
    win = _window()
    win._load_async(lambda: _demo(win))
    pump_loads(win)
    assert win.import_warning_dialogs() == []
    store = win._audio_store
    dev, dp = store.streams()[0]
    fault_fs.refuse_scratch(monkeypatch, "first file", errno.ENOSPC)

    def move():
        store.set_processing(dev, dp, StreamProcessing(gain_db=3.0))
    if thread == "gui":
        move()
    else:
        t = threading.Thread(target=move)
        t.start()
        t.join()
    QCoreApplication.processEvents()
    dlgs = win.import_warning_dialogs()
    label = win._session.source_label()
    assert len(dlgs) == 1 and len(dlgs[0].lines()) == 1
    assert dlgs[0].lines()[0].startswith(f"{label}: the audio is held in memory")
    assert "1 import warning in" in win._status.text()
