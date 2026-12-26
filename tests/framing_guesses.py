"""Readers of Decoder.guesses() for the framing sites.

`framing_samples(d)`: the sample of each window framed at a known column count with no
CRC-valid command to place Column 0 (sites leading-detect, resume, restart, resync).
`width_changes(d)`: each column count the watchdog's detector adopted with no commit, as
(sample, from_columns, to_columns).
`kept_framings(d)`: each `resync` guess at a count and phase no CRC-valid command places,
as (sample, columns)."""
NO_PHASE = "no CRC-valid command places Column 0"


def framing_samples(d):
    return [int(g["sample"]) for g in d.guesses() if g["basis"] == NO_PHASE]


def width_changes(d):
    return [(int(g["sample"]), int(g["values"]["before"]), int(g["what"]))
            for g in d.guesses() if g["site"] == "resync" and "before" in g["values"]]


def kept_framings(d):
    return [(int(g["sample"]), int(g["what"])) for g in d.guesses()
            if g["site"] == "resync" and g["basis"] == NO_PHASE]
