"""Save then load is the identity for text: a Name, a Description and a device that is not a
number read back exactly, white space, tabs and line breaks included, from a workspace's saved
form, from a config CSV's text and from its file. A lone surrogate, which no file can hold,
reads as U+FFFD with one note.
"""
import json

import pytest

from swi3s_studio import import_notes
from swi3s_studio.model.bus_config import BusConfig, Unset

TEXTS = [" x ", "x ", " x", "\t", "\tx\t", "trail\n", "a\nb", "a\r\nb", "a\rb", "\r", " ",
         "DP0 ", " DP1", "a,b", '"q"', ' "q" ', "é ü", " x "]


def _config(text: str) -> BusConfig:
    cfg = BusConfig(description=text)
    cfg.dataports[0].name = text
    cfg.dataports[1].device = Unset(text) if text.strip() else Unset("abc")
    return cfg


def _workspace(cfg):
    return BusConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))


def _text(cfg):
    return BusConfig.from_csv_text(cfg.to_csv())


def _file(cfg, tmp_path):
    return BusConfig.from_csv(cfg.to_csv_file(str(tmp_path / "cfg.csv")))


ROUTES = {"workspace": _workspace, "csv_text": _text, "csv_file": _file}


def _texts(cfg):
    return cfg.description, cfg.dataports[0].name, cfg.dataports[1].device


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("text", TEXTS, ids=[repr(t) for t in TEXTS])
def test_saved_text_reads_back_as_written(tmp_path, route, text):
    cfg = _config(text)
    with import_notes.collect():
        got = ROUTES[route](cfg, tmp_path) if route == "csv_file" else ROUTES[route](cfg)
    assert _texts(got) == _texts(cfg)


@pytest.mark.parametrize("route", ["workspace", "csv_text"])
def test_a_lone_surrogate_reads_as_a_replacement_character_with_one_note(route):
    cfg = _config("a\ud800b")
    with import_notes.collect() as notes:
        got = ROUTES[route](cfg)
    assert _texts(got) == ("a�b", "a�b", Unset("a�b"))
    assert [n.message for n in notes if "surrogate" in n.message] == [
        "the text holds characters that are not Unicode text (lone surrogates); each is read "
        "as U+FFFD."]
