"""The native core reads no file: a config CSV reaches it as text only (`read_config`,
`grid_from_config`, `registers_from_config`, `pattern_period`, `DecoderSettings.config_text`),
which Studio reads from the file once (`model.config_csv.read_config_file`). No binding takes a
path, and a second run of a Decoder is refused before it reads its config."""
import inspect
import os
import re

import pytest
import swi3score
from config_text import text_of

GOOD = os.path.join(os.path.dirname(__file__), "fixtures", "flow_control_demo.csv")
# A parameter name that names a file in a binding's signature.
_PATH_ARG = re.compile(r"\b\w*(path|file|filename)\w*\s*:", re.I)


def _callables(obj):
    for name, member in inspect.getmembers(obj):
        if name.startswith("__"):
            continue
        if inspect.isclass(member) and member.__module__ == "swi3score":
            yield from ((f"{name}.{n}", m) for n, m in _callables(member))
        elif callable(member):
            yield name, member


def test_no_binding_takes_a_path():
    """No swi3score callable's signature names a path or file argument, and DecoderSettings
    holds no path."""
    takes = sorted(name for name, f in _callables(swi3score)
                   if _PATH_ARG.search((getattr(f, "__doc__", "") or "").split("\n\n")[0]))
    assert takes == []
    fields = [n for n in dir(swi3score.DecoderSettings()) if not n.startswith("_")]
    assert not [n for n in fields if re.search("path|file", n)]


def test_the_text_bindings_read_a_config_file_read_by_studio():
    text = text_of(GOOD)
    assert swi3score.read_config(text).fields
    assert swi3score.grid_from_config(text)
    assert swi3score.registers_from_config(text)
    assert swi3score.pattern_period(text, 64) >= 1


def test_a_second_run_is_refused_before_its_config_is_read():
    src = swi3score.MemorySampleSource(swi3score.make_demo_levels_flow_control(16), 98_304_000, 4)
    s = swi3score.DecoderSettings(starts_at_cold_start=True)
    s.config_text = text_of(GOOD)
    d = swi3score.Decoder(src, s)
    d.run()
    assert d.audio_count > 0
    with pytest.raises(RuntimeError, match="is not allowed in state 'done'"):
        d.run()
