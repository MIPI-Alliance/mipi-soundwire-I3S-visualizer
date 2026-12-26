"""A config CSV as Studio reads it: its bytes become text here, once, and that text is read by
the native core's one config reader (`swi3score.read_config`).

- `read_config_file`: a file's text, read as any file Studio imports is read
  (`untrusted.read_text_file`: a regular file of at most `MAX_CONFIG_BYTES`, its bytes read by
  `untrusted.decode_text`, a byte-order mark or UTF-8, else Windows-1252, else Latin-1, with
  a note naming the encoding).
- `read_config`: the only Python caller of `swi3score.read_config`. A lone surrogate (text
  that cannot be UTF-8) is read as U+FFFD, with one note.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from .. import untrusted

MAX_CONFIG_BYTES = 8 << 20          # the largest config CSV read; a capture is larger
_SURROGATE = re.compile("[\ud800-\udfff]")


def read_config_file(path, *, source: str) -> Tuple[str, List[str]]:
    """(the text of the config CSV at `path`, the notes on reading it):
    `untrusted.read_text_file` with MAX_CONFIG_BYTES, ValueError naming `source`."""
    return untrusted.read_text_file(path, MAX_CONFIG_BYTES, source=source, what="a config CSV")


def read_config(text: str, *, source: str):
    """`swi3score.read_config(text)`; a lone surrogate in `text` is read as U+FFFD, reported
    through import_notes under `source`."""
    import swi3score

    from .. import import_notes
    clean = _SURROGATE.sub("\ufffd", text)
    if clean != text:
        import_notes.warn(source, "the text holds characters that are not Unicode text "
                                  "(lone surrogates); each is read as U+FFFD.")
    return swi3score.read_config(clean)
