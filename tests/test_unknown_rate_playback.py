"""Audio playback and labels for a stream of any rate, known or not: the play head sweeps the
whole stream, at every Playback Decimation target, alone or mixed, and a stream of unknown rate
is labelled with the rate it plays and exports at, "(assumed)". The UI reads a playback rate
only through `AudioStore.output_rate`. Offscreen Qt with a fake sink clock."""
import ast
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from conftest import require_qt_multimedia
from PySide6.QtWidgets import QApplication
from test_audio_view_mixed_playback import _Sink, _store, _view

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_UI = Path(__file__).resolve().parent.parent / "swi3s_studio" / "ui"


@pytest.mark.parametrize("mixed", [False, True], ids=["single", "mixed"])
@pytest.mark.parametrize("target", [None, 48000, 24000, 16000, 8000])
@pytest.mark.parametrize("rate", [0.0, 8000.0, 44100.0, 96000.0])
def test_the_play_head_sweeps_the_whole_stream(monkeypatch, rate, target, mixed):
    """At the clip's last frame the play head has reached the swept stream's last sample,
    to within one frame."""
    from swi3s_studio.ui import audio_view
    require_qt_multimedia()
    store = _store()
    store._rates[(0, 3)] = rate
    av = _view(store)
    av.set_channel_selection({(0, 3, 0)} | ({(0, 2, 0)} if mixed else set()))
    for dp in (2, 3):
        av.set_play_rate_target(0, dp, target)
    monkeypatch.setattr(audio_view, "QAudioSink", _Sink)
    monkeypatch.setattr(av, "_selected_device",
                        lambda: type("D", (), {"isNull": lambda s: False})())
    av.play()
    try:
        assert av._sink is not None
        d, p, c = av._play_dev, av._play_dp, av._play_chan0
        remaining = store.samples(d, p, c)[av._play_start_idx:].size
        reach = (av._play_nframes - av._play_lead_frames) * av._play_idx_per_frame
        assert abs(reach - remaining) <= max(1.0, av._play_idx_per_frame), (reach, remaining)
    finally:
        av.hard_stop()


def test_a_stream_of_unknown_rate_is_labelled_at_its_assumed_rate():
    from swi3s_studio.store.audio_store import ASSUMED_RATE_HZ
    from swi3s_studio.ui.audio_export_dialog import AudioExportDialog
    store = _store()
    store._rates[(0, 3)] = 0.0
    want = f"{ASSUMED_RATE_HZ / 1000:.1f} kHz (assumed)"
    dlg = AudioExportDialog(store)
    try:
        assert want in dlg._checks[(0, 3)].text()
        assert "(assumed)" not in dlg._checks[(0, 2)].text()
    finally:
        dlg.deleteLater()
    av = _view(store)
    av.set_channel_selection({(0, 3, 0)})
    av._rebuild_plots()
    titles = [p.titleLabel.text for p, _c, d, dp, _ch, _n in av._plots if (d, dp) == (0, 3)]
    assert titles and all(want in t for t in titles), titles


# The UI's reads of a stream's stored rate, each where the raw rate is meant (the spectrogram's
# Nyquist, the filter check, the export ceiling, the lead conversion, the track's stored rate).
_RATE_READS = {"audio_view.py": 3, "audio_export_dialog.py": 1, "audio_process_dialog.py": 1}


def test_store_rate_sites():
    """`.rate(` is called on a store in ui/ only at the listed sites; every playback rate goes
    through output_rate."""
    found = {}
    for path in sorted(_UI.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "rate" and len(node.args) == 2):
                found[path.name] = found.get(path.name, 0) + 1
    assert found == _RATE_READS
