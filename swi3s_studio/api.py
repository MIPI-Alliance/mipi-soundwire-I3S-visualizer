"""Decode API: run the swi3score core over a sample source / capture.

A program using Session or the register analyses reads what resolving the start-up register
map (`$SWI3S_REGISTERS`) found from `model.RegisterMap.default_notes()`; no capture's import
notes carry it."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

try:
    import swi3score
except ImportError as exc:       # the core is built from native/, not installed as a dependency
    raise ImportError(
        f"The swi3score native decode core is missing or failed to load ({exc}). Build and install it:\n"
        "    python3 -m pip install ./native\n"
        "(or, offline:  bash native/build_local.sh)") from exc

from .ingest.capture import Capture


@dataclass
class DecodeResult:
    commands: List[Dict[str, Any]] = field(default_factory=list)
    audio: List[Dict[str, Any]] = field(default_factory=list)
    column_count: int = 0
    row_rate_khz: float = 0.0
    ui_rate_hz: float = 0.0


def decode(source: "swi3score.ISampleSource", *, starts_at_cold_start: bool,
           forced_column_count: Optional[int] = None, decode_audio: bool = True,
           config_csv: str = "",
           scrambler_overrides=None) -> DecodeResult:
    """Decode a bare sample source. A source carries no link bring-up to read, so this
    decodes with neither a Safe-Lock seed nor restart points: for a Capture use
    decode_capture, which decodes as Session does. `starts_at_cold_start` (required) says
    whether the bus was at a Cold Start's reset at the source's first UI
    (DecoderSettings.starts_at_cold_start).

    A forced column count of None or 0 is detected; a whole count outside 2..32 and a
    scrambler override whose key is not
    (device -1..11, data port) are reported as import notes, as Session reports them; the
    count is then detected and the entry left out, and a count that is no whole number
    raises ValueError. A forced count outranks a config CSV.
    A native core built for another ABI raises RuntimeError naming the rebuild, as Session
    does."""
    from .session import (
        _require_score_abi,
        checked_forced_column_count,
        checked_scrambler_overrides,
    )
    _require_score_abi()
    settings = swi3score.DecoderSettings(starts_at_cold_start=starts_at_cold_start)
    settings.forced_column_count = checked_forced_column_count(forced_column_count, "decode")
    settings.decode_audio = bool(decode_audio)
    if config_csv:
        from .ingest import visualizer_csv
        settings.config_text = visualizer_csv.config_csv_text(config_csv)
    if scrambler_overrides:
        settings.scrambler_overrides = [
            (d, p, 1 if on else 0)
            for (d, p), on in checked_scrambler_overrides(scrambler_overrides,
                                                          "decode").items()]
    dec = swi3score.Decoder(source, settings)
    dec.run()
    return DecodeResult(
        commands=dec.commands(),
        audio=dec.audio(),
        column_count=dec.column_count,
        row_rate_khz=dec.row_rate_khz,
        ui_rate_hz=dec.measured_ui_rate_hz,
    )


def decode_capture(capture: Capture, *, forced_column_count: Optional[int] = None,
                   decode_audio: bool = True, config_csv: str = "",
                   scrambler_overrides=None) -> DecodeResult:
    """Decode a Capture exactly as Session does: the bring-ups read from its edges seed
    the Safe-Lock column count and restart the decode at each later one, and a detected
    bring-up the decode contradicts is dropped. A forced column count outranks the Safe-Lock
    seed and a config CSV, as it does in decode. The Session it decodes with is closed
    before it returns, so its on-disk results are removed."""
    from .session import Session
    s = Session(capture, forced_column_count=forced_column_count, decode_audio=decode_audio,
                config_csv=config_csv, scrambler_overrides=scrambler_overrides)
    try:
        return DecodeResult(commands=s.commands, audio=s.audio, column_count=s.column_count,
                            row_rate_khz=s.row_rate_khz, ui_rate_hz=s.ui_rate_hz)
    finally:
        s.close()
