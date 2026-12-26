"""A config CSV the user names is read as text and handed to the decode as text
(`DecoderSettings.config_text`): api.decode, api.decode_capture, a Session and a fork of it
write no copy of it, whatever its format, and a fork reads the text its Session read.

Run: python3 -m pytest tests/test_api_decode_temp.py
"""
import pytest
import swi3score

from swi3s_studio import api, decode, import_notes


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """The temp directory, empty."""
    d = tmp_path / "tmp"
    d.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(d))
    return d


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "legacy.csv"
    path.write_text("Columns per Row (2-32),8\nRow Rate [kHz],3072\n", encoding="utf-8")
    return str(path)


def _source():
    return swi3score.MemorySampleSource(swi3score.make_demo_levels(4), 98_304_000, 4)


def _capture():
    from swi3s_studio.session import Session
    return Session.from_demo(48, phy=2, cold_start=True).capture


def test_decode_writes_no_copy_of_the_config(scratch, legacy):
    with import_notes.collect():
        res = decode(_source(), starts_at_cold_start=True, config_csv=legacy)
    assert res.column_count > 0
    assert list(scratch.iterdir()) == []


def test_decode_capture_writes_no_copy_of_the_config(scratch, legacy):
    with import_notes.collect():
        res = api.decode_capture(_capture(), config_csv=legacy)
    assert res.column_count > 0
    assert list(scratch.iterdir()) == []


def test_a_session_and_its_fork_read_the_text_and_write_no_copy(scratch, legacy):
    from swi3s_studio.session import Session
    with import_notes.collect():
        s = Session(_capture(), config_csv=legacy)
    assert s._config_text.startswith("AppVersion") and "NumColumns_REG,7" in s._config_text
    fork = s.fork()
    assert fork._config_text == s._config_text
    fork.close()
    s.close()
    assert list(scratch.iterdir()) == []
