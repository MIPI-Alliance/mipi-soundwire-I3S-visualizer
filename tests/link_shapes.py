"""Generated captures around link bring-ups, at the spec's levels (§5.1.2).

Every part is a demo capture (`transitions.demo_capture`). Parts are joined with the lines
held still between them, so each part decodes as it does alone. During a stop before a start
sequence both lines are held low (Idle, DP=0 DN=0); DN stays low through a Warm Start pulse
and its PhyStart low and moves to the next part's level at the first audio-mode edge, as
`transitions.cold_start_edges` holds it through a Cold Start.

- `part(phy, kind)`: the part a restart opens: a Cold Start demo (`cold`), a Cold Start whose
  link control rides the capture's data line (`cold_dl`), or the plain demo after a Warm Start
  pulse (`warm`); `audio` is the plain demo with no bring-up.
- `lead_in(phy, lead, n)`: the plain demo's first `n` clock edges (`start`), or `n` clock edges
  from inside its last configuration region (`late`).
- `join(a, b, gap, hold=None)`: `a`, the lines held at `hold` (default: `b`'s opening levels)
  for `gap` samples, then `b`.
- `relinked(phy, kind, lead, n, gap_s)`: a lead-in, a stop of `gap_s` seconds, a restart part.
- `stop_then(phy, levels, length_s, then)`: a lead-in of audio, a stop at `levels` ("10" is
  DP high, DN low on the lines the part names DP and DN), then a part.
"""
from __future__ import annotations

import functools

import numpy as np

from swi3s_studio import import_notes
from swi3s_studio.ingest import transitions
from swi3s_studio.ingest.capture import Capture

AUDIO_SAMPLES = 300
LATE_INTO_REGION = 2000           # samples into the last configuration region a late lead-in starts


def us(cap: Capture, x: float) -> int:
    return int(round(x * cap.sample_rate_hz / 1e6))


def level_after(edges, initial) -> bool:
    return bool(initial) ^ bool(np.asarray(edges).size & 1)


def last_edge(cap: Capture) -> int:
    return int(max(cap.clock_edges[-1] if cap.clock_edges.size else 0,
                   cap.data_edges[-1] if cap.data_edges.size else 0))


def capture(clk, dat, ic, idt, rate) -> Capture:
    return Capture(np.asarray(clk, dtype=np.int64).astype(np.uint64),
                   np.asarray(dat, dtype=np.int64).astype(np.uint64),
                   bool(ic), bool(idt), int(rate), source="test")


@functools.lru_cache(maxsize=None)
def plain(phy: int) -> Capture:
    return transitions.demo_capture(AUDIO_SAMPLES, cold_start=False, phy=phy)


@functools.lru_cache(maxsize=None)
def cold(phy: int) -> Capture:
    return transitions.demo_capture(AUDIO_SAMPLES, cold_start=True, phy=phy)


def warm_prefixed(b: Capture) -> Capture:
    """`b` (no bring-up of its own, DP low at its start) after a Warm Start: both lines low for
    50 µs, a 460 µs DP-high pulse with DN low, then Man_tPhyStart's 80 µs low. DN moves to
    `b`'s opening level at `b`'s first edge."""
    assert not b.initial_clock
    rise = us(b, 50)
    fall = rise + us(b, 460)
    start = fall + us(b, 80)
    clk = [[rise, fall], b.clock_edges.astype(np.int64) + start]
    dat = [b.data_edges.astype(np.int64) + start]
    if b.initial_data:
        first = int(min(b.clock_edges[0], b.data_edges[0]))
        at = start + first - (1 if b.data_edges.size and int(b.data_edges[0]) == first else 0)
        dat.insert(0, [at])
    return capture(np.concatenate(clk), np.concatenate(dat), False, False, b.sample_rate_hz)


def warm_dn_high(b: Capture) -> Capture:
    """`b` after a Warm Start pulse during which DN is held at `b`'s opening level: out of
    spec when that level is high (both lines high is no start pulse)."""
    rise = us(b, 50)
    fall = rise + us(b, 460)
    start = fall + us(b, 80)
    clk = np.concatenate([[rise, fall], b.clock_edges.astype(np.int64) + start])
    dat = b.data_edges.astype(np.int64) + start
    return capture(clk, dat, False, b.initial_data, b.sample_rate_hz)


def lc_on_the_data_line(b: Capture, phy: int = 2) -> Capture:
    """`b` after a Cold Start whose link control rides the capture's DATA line, as an analyzer
    records FBCSE: its clock channel is DN, which carries the forwarded clock in audio mode and
    the PHY number during link control; its data channel is DP, the link-control clock."""
    dp, dn, end, dn_end = transitions.cold_start_edges(phy, b.sample_rate_hz)
    clk, dat = [dn.astype(np.int64)], [dp.astype(np.int64)]
    if dn_end != bool(b.initial_clock):
        clk.append(np.array([end]))
    if bool(b.initial_data):
        dat.append(np.array([end]))
    clk.append(b.clock_edges.astype(np.int64) + end)
    dat.append(b.data_edges.astype(np.int64) + end)
    return capture(np.concatenate(clk), np.concatenate(dat), False, False, b.sample_rate_hz)


@functools.lru_cache(maxsize=None)
def part(phy: int, kind: str) -> Capture:
    if kind == "cold":
        return cold(phy)
    if kind == "cold_dl":
        return lc_on_the_data_line(plain(phy), phy)
    if kind == "warm":
        return warm_prefixed(plain(phy))
    if kind == "warm_dn_high":
        return warm_dn_high(plain(phy))
    assert kind == "audio", kind
    return plain(phy)


@functools.lru_cache(maxsize=None)
def plain_segments(phy: int) -> tuple:
    """The start samples of the plain demo's decode segments (the first at 0)."""
    from swi3s_studio.session import Session
    with import_notes.collect():
        s = Session(plain(phy), source={"type": "test"})
        starts = tuple([0] + [int(g["start_sample"]) for g in s.segments[1:]])
        s.close()
    return starts


@functools.lru_cache(maxsize=None)
def late_index(phy: int) -> int:
    """The index of the plain demo's first clock edge LATE_INTO_REGION samples into its last
    configuration region."""
    at = plain_segments(phy)[-1] + LATE_INTO_REGION
    return int(np.searchsorted(plain(phy).clock_edges, at, side="left"))


def lead_in(phy: int, lead: str, n: int) -> Capture:
    p = plain(phy)
    i0 = 0 if lead == "start" else late_index(phy)
    assert i0 + n < p.clock_edges.size, (phy, lead, n)
    lo = int(p.clock_edges[i0]) - 1 if i0 else 0
    return p.subcapture(lo, int(p.clock_edges[i0 + n]))


def join(a: Capture, b: Capture, gap: int, hold=None):
    """`a`; 10 samples after its last edge the lines go to `hold` (clock, data) levels, held
    for `gap` samples; then `b`, whose opening levels the lines take 10 samples before it.
    Returns (capture, the sample `b` starts at)."""
    hold = (bool(b.initial_clock), bool(b.initial_data)) if hold is None else hold
    clk, dat = [a.clock_edges.astype(np.int64)], [a.data_edges.astype(np.int64)]
    end = last_edge(a)
    shift = end + 20 + int(gap)
    for edges, lines, now, held, opening in (
            (a.clock_edges, clk, level_after(a.clock_edges, a.initial_clock), hold[0],
             b.initial_clock),
            (a.data_edges, dat, level_after(a.data_edges, a.initial_data), hold[1],
             b.initial_data)):
        if now != held:
            lines.append(np.array([end + 10]))
        if held != bool(opening):
            lines.append(np.array([shift - 10]))
    clk.append(b.clock_edges.astype(np.int64) + shift)
    dat.append(b.data_edges.astype(np.int64) + shift)
    return capture(np.concatenate(clk), np.concatenate(dat), a.initial_clock, a.initial_data,
                   a.sample_rate_hz), shift


def wakes_in_spec(phy: int, lead: str, n: int) -> bool:
    """Whether the Warm Start part (the plain demo from its Safe-Lock rows) wakes at the
    column count in force where the lead-in ends, as a Warm Start does (it runs no Safe-Lock
    rows and frames at the count committed before the stop): the lead-in ends in the plain
    demo's first segment."""
    p = plain(phy)
    i0 = 0 if lead == "start" else late_index(phy)
    return len(plain_segments(phy)) == 1 or int(p.clock_edges[i0 + n]) < plain_segments(phy)[1]


def relinked(phy: int, kind: str, lead: str, n: int, gap_s: float):
    """(capture, the lead-in alone, the restart part alone, the sample the part starts at).
    A DLV pair is one pair of wires throughout, so PHY3's link control on the data line is
    the whole capture with its channels exchanged."""
    if phy == 3 and kind == "cold_dl":
        cap, a, b, shift = relinked(3, "cold", lead, n, gap_s)
        return cap.exchanged(), a, b.exchanged(), shift
    a, b = lead_in(phy, lead, n), part(phy, kind)
    cap, shift = join(a, b, int(gap_s * a.sample_rate_hz))
    return cap, a, b, shift


STOP_LEVELS = {"00": (False, False), "10": (True, False), "01": (False, True),
               "11": (True, True)}


def stop_then(phy: int, levels: str, length_s: float, then: str, n: int = 20000):
    """`n` clock edges of the plain demo's late audio, a stop that holds DP and DN at `levels`
    for `length_s`, then the part `then` (`cold`, `audio`, `warm`). DP is the capture's clock
    line. Returns (capture, the part, the sample the part starts at)."""
    a = lead_in(phy, "late", n)
    b = part(phy, then)
    if then == "audio":
        p = plain(phy)
        b = p.subcapture(int(p.clock_edges[late_index(phy)]) - 1, last_edge(p) + 1)
    cap, shift = join(a, b, int(length_s * a.sample_rate_hz), hold=STOP_LEVELS[levels])
    return cap, b, shift


def opening_inside(cap: Capture, at: int) -> Capture:
    """`cap` from sample `at` on."""
    return cap.subcapture(int(at), last_edge(cap) + 1)


def ending_at(cap: Capture, at: int) -> Capture:
    """`cap` up to sample `at`, its last edge before it."""
    return cap.subcapture(0, int(at))


def session(cap: Capture):
    """(a Session over `cap`, the import notes its construction raised)."""
    from swi3s_studio.session import Session
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "test"})
    return s, [n.message for n in notes]


def valid(commands, lo: int = 0, hi: int = 1 << 62, shift: int = 0) -> list:
    """The CRC-valid commands starting in [lo, hi), each as its text and its start less
    `shift`."""
    return [(c["command"], int(c["start_sample"]) - shift) for c in commands
            if c.get("crc_valid") and lo <= int(c["start_sample"]) < hi]


def texts(commands) -> list:
    return [t for t, _start in commands]
