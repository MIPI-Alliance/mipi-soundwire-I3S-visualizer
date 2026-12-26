"""The text of a config CSV file as Studio reads it, for tests that hand a file's text to the
native core's text bindings (`read_config`, `grid_from_config`, `registers_from_config`,
`pattern_period`, `DecoderSettings.config_text`)."""
from typing import Optional

from swi3s_studio.model import config_csv


def text_of(path) -> Optional[str]:
    """`config_csv.read_config_file` of `path`: its text, the notes on reading it dropped;
    None (no config) for an empty path."""
    return config_csv.read_config_file(str(path), source="test")[0] if path else None
