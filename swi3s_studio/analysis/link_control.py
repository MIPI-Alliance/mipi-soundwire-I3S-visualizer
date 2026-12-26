"""Cold/Warm Start Link-Control sequence decoder (spec §5.1.2).

Before audio mode the Manager drives the two link pins — DP (the forwarded
clock) and DN (data) — with single-ended Link-Control signaling to bring
Peripherals out of an inactive state. **PHY selection happens HERE, on the raw
wire** — it is *not* on the Control Data Stream, *not* in the command transport,
and *not* in any register (there is no ``ActivePHY`` field in the SLC map). So
the one place an analyzer can recover which PHY (PHY1/PHY2/PHY3) is active is by
decoding this pre-audio waveform from the two transition-edge lists; that is what
this module does. (The CDS decoder only starts once audio mode begins, locking on
the K.28.7 SPM — everything before that is what we recover here.)

The three Manager start sequences are told apart purely by the duration of the
initial DP=high pulse (spec §5.1.2.1):

    Bus Reset (Cold Start)   DP high ≳ 500 µs   (Man_tReset10 ≥ 1569 µs)
    Warm Start               DP high ~150–500µs (Man_tWarmStart10 436–482 µs)
    LC_Acknowledge / request DP high < ~150 µs

On a **Cold Start** the Manager then clocks a 4-bit PHY number on DN — sampled
**MSb-first on DP falling edges** — then drives a PhyStart falling edge that hands
off to the selected audio PHY. A **Warm Start** carries **no** PHY number: the
previously-selected PHY is reused (so a decoder must carry it over).

**Where a bring-up is.** A start pulse is a stretch of at least ACK_VS_WARM_US in which
neither line moves, DP is high and DN is low (LC:10, or a Warm Start; ``LC_TIMING_LIMITS``
"DP=1,DN=0"). DP enters it by rising out of a stretch of at least LC_EDGE_GAP_MIN_US in
which both lines are low and neither moves (Idle or LC:00, "DP=0,DN=0"); a stretch both
lines hold from sample 0 counts as long enough. DP is the line that is high in it. Every edge,
level and edge count below is read through one glitch rule (`_settled`): a cluster spanning less
than Man_tClock's minimum settles, whatever its edge count. A stop or a pause holds the levels audio mode
left, which it entered from no both-low stretch, so it is no start pulse at any level pair.

A start pulse that is high at sample 0 has an unknown entry and length. It is a candidate
when at least ACK_VS_WARM_US of it is visible with DN low and still, and it is classed by
what follows its fall, within the spec's bounds give or take a sample: a Cold Start when a
Man_tResetRecovery low, a PHY-number burst and a PhyStart low follow and audio mode then
starts within Man_tPhyStart; a Warm Start when audio mode starts within Man_tPhyStart of
its fall. Anything else is no candidate, and a rejected candidate hides no later one.

A start pulse is a bring-up when it is anchored: by the capture's start (at most
START_PULSE_MAX_EDGES edges, on the two lines together, before it); by a link-idle stretch
(at most that many edges after a stretch of at least LINK_IDLE_MIN_US in which neither line
moves); or by its own length (at least LINK_IDLE_MIN_US, a Bus Reset). The first bring-up is
one anchored at the capture's start; every other is a later bring-up.

All thresholds and the PHY-number→type map are sourced from the MIPI SWI3S
specification and kept as table-driven constants. The specification leaves the PHY-number encoding
(Table 9) as ``###TBD``, so ``PHY_NUMBER_MAP`` is a 1-based literal.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import List, Optional

import numpy as np

from ..nputil import searchsorted as _ss

# ---- thresholds (µs) ----
# From the "UFI Timing Parameters Related to Link Control Sequences" and "DFI Timing
# Parameters Related to Link Control Sequences" tables + §5.1.2.1 decision boundaries.
# Decision boundaries chosen inside the guaranteed Manager/Peripheral gaps:
ACK_VS_WARM_US = 150.0      # < this DP-high pulse = LC_Ack/Request (ignored here)
WARM_VS_COLD_US = 500.0     # [150,500) = Warm Start; ≥ 500 = Cold Start bus reset
# After PhyStart the Manager holds DP low (Man_tPhyStart 64–96 µs) with NO further
# rising edge, vs a normal inter-bit clock-low of ≤32 µs — so a DP-low longer than
# anything in (32, 64) µs that ends the clock burst marks PhyStart.
PHYSTART_LOW_MIN_US = 48.0
MAN_TPHYSTART_US = 80.0     # nominal DP-low after PhyStart before audio mode
# PHY-number clock pulse bound: Man_tClock1/0 are 5–32 µs. A pulse ≤ this is a
# clock-burst pulse; longer pulses are the Bus Reset (>500 µs), the inter-reset /
# recovery lows (≥70 µs), or the PhyStart low (64–96 µs). 50 µs sits in the gap
# above the 32 µs clock max and below the 64 µs recovery/PhyStart floor — so it
# cleanly separates the PHY-number burst from the reset structure around it.
CLOCK_PULSE_MAX_US = 50.0
# Edges each within this of the one before form one cluster under the glitch rule
# (`_settled`), so a glitch or a ring can't add a spurious PHY-number bit.
GLITCH_MAX_US = 0.5

PHY_NUMBER_BITS = 4         # normative 4-bit PHY number, MSb first
# The longest Cold Start after its start pulse's fall, in settled DP transitions: the rise that
# ends Man_tResetRecovery, PHY_NUMBER_BITS clock cycles (a fall sampling a PHY-number bit and a
# rise sampling an extension bit each), and PhyStart's fall. A walk past it is no Cold Start.
COLD_START_TRANSITIONS = 2 + 2 * PHY_NUMBER_BITS

# PHY number → (name, kind). The specification leaves the encoding undefined (Table 9 is
# ###TBD); the map is 1-based in the order #1 FBCSE-slow, #2 FBCSE-fast, #3 DLV.
PHY_NUMBER_MAP = {
    0b0001: ("PHY1", "FBCSE-slow"),
    0b0010: ("PHY2", "FBCSE-fast"),
    0b0011: ("PHY3", "DLV"),
}

# After PhyStart the bus enters audio mode in a Safe-Lock pattern whose column
# count is fixed BY THE SELECTED PHY (not decoded from framing): the FBCSE PHYs
# (PHY1/PHY2) start in Safe-Lock-2 (2 columns), DLV (PHY3) in Safe-Lock-4 (4
# columns). The bus then reconfigures to its operational geometry.
PHY_SAFE_LOCK_COLUMNS = {"PHY1": 2, "PHY2": 2, "PHY3": 4}

# Manager Link-Control timing limits — the "DFI Timing Parameters Related to Link Control
# Sequences" table, §5.2.3 (MIPI SWI3S).
# (param -> (min_us, max_us, description)); None = no bound on that side. The Link
# Control Timing pane measures each observable parameter and flags it against these.
LC_TIMING_LIMITS = {
    "Man_tReset00":        (212.0, 236.0, "Bus Reset part 1 — DP=0,DN=0"),
    "Man_tReset10":        (1569.0, None, "Bus Reset part 2 — DP=1,DN=0 (rec max 2000)"),
    "Man_tResetRecovery":  (72.5, 80.0,  "Idle DP=0,DN=0 after reset, before PHY clock"),
    "Man_tClock1":         (5.0, 32.0,   "PHY-number clock high (per cycle)"),
    "Man_tClock0":         (5.0, 32.0,   "PHY-number clock low (per cycle)"),
    "Man_tWarmStart10":    (436.0, 482.0, "Warm Start pulse — DP=1,DN=0"),
    "Man_tPhyStart":       (64.0, 96.0,  "Final DP falling edge → audio-mode PHY"),
}
MAN_TRESET10_REC_MAX_US = 2000.0     # recommended (not mandatory) upper bound


def _timing_row(param: str, measured_us: float) -> dict:
    """One Link-Control timing measurement vs its §5.2.3 [min,max] limit. `ok` is
    True/False against the bounds the parameter has (a one-sided limit tests that side
    only), or None when it has no bound at all (still shown, just not pass/failed)."""
    lo, hi, desc = LC_TIMING_LIMITS.get(param, (None, None, ""))
    ok: bool | None = True
    if lo is not None and measured_us < lo:
        ok = False
    if hi is not None and measured_us > hi:
        ok = False
    if lo is None and hi is None:
        ok = None
    return {"param": param, "measured_us": float(measured_us),
            "min_us": lo, "max_us": hi, "ok": ok, "desc": desc}


@dataclass
class LinkControlResult:
    """The decoded pre-audio link bring-up. ``sequence`` is 'cold' | 'warm' |
    'none' (no observable bring-up — e.g. a capture that starts mid-stream in
    audio mode). Sample fields are absolute capture sample numbers, or None.

    RULE: a field holds only what the capture shows, measured against its last edge on
    either line: every sample field lies at or before it; `phy_number` and `phy_name` are
    set only when all PHY_NUMBER_BITS bits were clocked; `phystart_sample` only when an
    edge lies at least PHYSTART_LOW_MIN_US after it with no DP rise between;
    `audio_start_sample` only when an edge lies at or after it; a length row
    (Man_tReset10, Man_tWarmStart10) and `bus_reset_sample` only when the start pulse's
    rise is in the capture. A sequence the capture ends inside is shown as far as it goes
    and starts no decode. A Warm Start names no PHY and runs no Safe-Lock rows, so it has
    no `safe_lock_columns`."""
    sequence: str = "none"
    phy_number: Optional[int] = None
    phy_name: Optional[str] = None          # 'PHY1' | 'PHY2' | 'PHY3'
    phy_kind: Optional[str] = None          # 'FBCSE-slow' | 'FBCSE-fast' | 'DLV'
    bus_reset_sample: Optional[int] = None
    phy_select_sample: Optional[int] = None  # first PHY-number bit (DP falling)
    phystart_sample: Optional[int] = None
    audio_start_sample: Optional[int] = None
    safe_lock_columns: Optional[int] = None  # initial column count, fixed by the PHY
    ext_bits: Optional[int] = None           # provisional draft extension (rising edges)
    lc_on_data_line: bool = False            # True ⇒ the LC clock (DP) is the capture's
    #                                          data line (audio clock = DN on the clock line)
    clock_stop_sample: Optional[int] = None  # a later bring-up: the last audio-mode clock
    #                                          edge before the Link went inactive
    note: str = ""
    # Named, timed sub-phases for the timeline band (Idle / Bus Reset / Cold Start /
    # Warm Start / LC_Request / PhyStart), each {"name", "start", "end"} in samples.
    sections: List[dict] = field(default_factory=list)
    # Measured LC timing parameters vs §5.2.3 (see _timing_row): {"param","measured_us",
    # "min_us","max_us","ok","desc"} — populated for the observable parameters.
    timing: List[dict] = field(default_factory=list)

    @property
    def phy_known(self) -> bool:
        return self.phy_name is not None

    def label(self) -> str:
        """Short human label for the status bar / grid overlay."""
        if self.sequence == "none":
            return "No PHY selected (no link bring-up in capture)"
        if self.sequence == "warm":
            return f"Warm Start — {self.phy_name or 'PHY'} reused"
        if self.phy_name:
            sl = f", Safe-Lock-{self.safe_lock_columns}" if self.safe_lock_columns else ""
            return f"{self.phy_name} selected ({self.phy_kind}{sl})"
        return "PHY selected (number unrecognized)"


def _level_at(edges: np.ndarray, initial: bool, sample: int) -> bool:
    """Logic level of a line at `sample`: `initial` XORed with the parity of the
    number of transitions at or before `sample` (each edge toggles the level)."""
    n = int(_ss(edges, sample, side="right"))
    return bool(initial) ^ bool(n & 1)


def _settled(edges: np.ndarray, gap: int, span: int) -> np.ndarray:
    """The edges a line settles to under the glitch rule. A cluster is a run of edges, each
    within `gap` samples of the one before. A cluster that spans less than `span` (a glitch or
    a ring on one edge) cancels when it holds an even number of edges and leaves its first
    edge when odd; a longer run is real edges (a clock) and is kept whole. The level after
    every cluster is unchanged, so the result keeps the line's levels between clusters."""
    e = np.asarray(edges, dtype=np.int64)
    if e.size < 2:
        return e
    cut = np.flatnonzero(np.diff(e) > gap) + 1
    starts = np.concatenate(([0], cut))
    ends = np.concatenate((cut, [e.size]))
    real = e[ends - 1] - e[starts] >= span
    keep = np.repeat(real, ends - starts)
    keep[starts[~real & ((ends - starts) % 2 == 1)]] = True
    return e[keep]


# Raw edges of the first read of a walk; each read takes twice the one before.
_CHUNK = 64
MAN_TCLOCK_MIN_US = LC_TIMING_LIMITS["Man_tClock1"][0]


def _cluster_start(raw: np.ndarray, i: int, gap: int, span: int) -> tuple:
    """(c, False): `c` is where the cluster holding raw edge `i` begins; or (i, True) when the
    edges before `i` within the glitch gap already span `span` (a run the rule keeps whole).
    Reads back from `i`, twice as far each time, to the cluster's start or `span` before it."""
    if i == 0 or i >= raw.size:
        return i, False
    top, c, size = int(raw[i]), i, _CHUNK
    while True:
        lo = max(0, c - size)
        w = np.asarray(raw[lo:c + 1], dtype=np.int64)
        brk = np.flatnonzero(np.diff(w) > gap)
        if brk.size:
            c = lo + int(brk[-1]) + 1
            return (i, True) if top - int(raw[c]) >= span else (c, False)
        if top - int(w[0]) >= span:
            return i, True
        if lo == 0:
            return 0, False
        c, size = lo, size * 2


class _Lines:
    """The capture's two lines as link control reads them: edges, levels, and the sample
    counts of the rule's durations. Every edge and level it gives is a settled one
    (`_settled`, over whole clusters)."""

    def __init__(self, capture) -> None:
        self.edges = {"clock": capture.edges("clock"), "data": capture.edges("data")}
        self.initial = {"clock": bool(capture.initial_clock), "data": bool(capture.initial_data)}
        self.spp = (float(capture.sample_rate_hz) or 1.0) / 1e6
        self.gap = max(1, int(GLITCH_MAX_US * self.spp))
        self.span = max(self.gap + 1, int(MAN_TCLOCK_MIN_US * self.spp))
        self.last = max((int(e[-1]) for e in self.edges.values() if e.size), default=-1)

    def us(self, x: float) -> int:
        return int(round(x * self.spp))

    def level(self, line: str, sample: int) -> bool:
        """The settled level of `line` after every settled edge at or before `sample`."""
        return _Walk(self, line, sample + 1).level()

    def first_after(self, line: str, sample: int) -> Optional[int]:
        """The first settled edge of `line` after `sample`, or None when the capture holds none."""
        return _Walk(self, line, sample + 1).get(0)

    def before(self, line: str, sample: int, n: int) -> np.ndarray:
        """The last `n` settled edges of `line` before `sample` (all of them when it has fewer),
        where no cluster holds both `sample` and an edge before it. Reads back from `sample`,
        twice as far each time, settling whole clusters only."""
        e = self.edges[line]
        b, size = int(_ss(e, sample, side="left")), _CHUNK
        while True:
            a = max(0, b - size)
            c, real = _cluster_start(e, a, self.gap, self.span)
            w = np.asarray(e[a if real else c:b], dtype=np.int64)
            head = w[:0]
            if real:                               # the leading run is kept whole
                brk = np.flatnonzero(np.diff(w) > self.gap)
                k = int(brk[0]) + 1 if brk.size else w.size
                head, w = w[:k], w[k:]
            s = np.concatenate((head, _settled(w, self.gap, self.span)))
            if s.size >= n or a == 0:
                return s[s.size - min(n, s.size):]
            size *= 2


class _Walk:
    """The settled edges of one line at or after `start`, in order, read from the capture's
    array as far as a caller asks: get(j) is the j-th, or None past the last; level() is the
    line's settled level at `start`, before any edge at it. The walk begins at the start of
    the cluster that holds `start` (`_cluster_start`). Each read takes twice the raw edges of
    the one before and settles only the clusters it completes: the trailing cluster waits for
    the next read until it ends, or until it spans the rule's span, when it is a run kept
    whole and its edges are kept as they arrive. The cost is linear in the edges read."""

    def __init__(self, lines: _Lines, line: str, start: int) -> None:
        self.gap, self.span = lines.gap, lines.span
        self.raw, self.start = lines.edges[line], int(start)
        c, real = _cluster_start(self.raw, int(_ss(self.raw, start, side="left")),
                                 self.gap, self.span)
        self.n, self.size = c, _CHUNK
        self.level0 = lines.initial[line] ^ bool(c & 1)
        self.run_end = int(self.raw[c - 1]) if real else None   # the last edge of a kept run
        self.pend = np.zeros(0, dtype=np.int64)
        self.out: List[int] = []
        self.dropped = 0                           # settled edges before `start`

    def _keep(self, x: np.ndarray) -> None:
        if x.size and int(x[0]) < self.start:
            k = int(np.searchsorted(x, self.start, side="left"))
            self.dropped += k
            x = x[k:]
        self.out.extend(x.tolist())

    def _read(self) -> None:
        got = np.asarray(self.raw[self.n:self.n + self.size], dtype=np.int64)
        self.n += got.size
        self.size *= 2
        if self.run_end is not None:               # inside a run kept whole
            ends = np.flatnonzero(np.diff(np.concatenate(([self.run_end], got))) > self.gap)
            k = int(ends[0]) if ends.size else got.size
            self._keep(got[:k])
            if k == got.size:
                self.run_end = int(got[-1])
                return
            self.run_end, got = None, got[k:]
        arr = np.concatenate((self.pend, got))
        self.pend = arr[:0]
        if self.n >= self.raw.size:
            self._keep(_settled(arr, self.gap, self.span))
            return
        cut = np.flatnonzero(np.diff(arr) > self.gap)
        t = int(cut[-1]) + 1 if cut.size else 0
        self._keep(_settled(arr[:t], self.gap, self.span))
        tail = arr[t:]
        if int(tail[-1]) - int(tail[0]) >= self.span:
            self._keep(tail)
            self.run_end = int(tail[-1])
        else:
            self.pend = tail

    def get(self, j: int) -> Optional[int]:
        while j >= len(self.out) and self.n < self.raw.size:
            self._read()
        return self.out[j] if j < len(self.out) else None

    def level(self) -> bool:
        while self.n < self.raw.size and (self.n == 0 or int(self.raw[self.n - 1]) < self.start
                                          or (self.pend.size and int(self.pend[0]) < self.start)):
            self._read()                           # until every cluster before `start` is settled
        return self.level0 ^ bool(self.dropped & 1)


@dataclass(frozen=True)
class Pulse:
    """A start pulse on line `dp` (the capture line DP is on): DP rises at `rise` (None when
    it is high from sample 0) and falls at `fall`; `before` is the DP edge before the rise.
    `at_start`, `by_idle` and `by_length` are the anchors it has (module header)."""
    rise: Optional[int]
    fall: int
    dp: str
    before: Optional[int]
    at_start: bool
    by_idle: bool
    by_length: bool


def _pulse_at(lines: _Lines, dp: str, i: int) -> Optional[tuple]:
    """(rise, fall, the DP edge before the rise) of the start pulse holding the stretch after
    raw DP edge `i` (from sample 0 when `i` is -1), in which DP is high, or None when the
    stretch is not in one: the rule's levels and stillness, read from settled edges."""
    dn = "data" if dp == "clock" else "clock"
    e = lines.edges[dp]
    fall = _Walk(lines, dp, int(e[i + 1])).get(0)
    if fall is None:
        return None                                # no fall in the capture
    back = lines.before(dp, int(e[i]) + 1, 2) if i >= 0 else e[:0]
    rise = int(back[-1]) if back.size else None
    before = int(back[-2]) if back.size >= 2 else None
    calm = 0 if rise is None else max(0, rise - lines.us(LC_EDGE_GAP_MIN_US))
    if before is not None and before > calm:
        return None                                # DP was not low and still before it
    w = _Walk(lines, dn, calm)
    nxt = w.get(0)
    if w.level() or (nxt is not None and nxt < fall):
        return None                                # DN is high, or moves
    if fall - (rise or 0) < lines.us(ACK_VS_WARM_US):
        return None
    return rise, fall, before


def _anchors(lines: _Lines, rise: Optional[int], fall: int) -> tuple:
    """(at_start, by_idle, by_length) of a start pulse (module header), counted in settled
    edges."""
    if rise is None:
        return True, False, False
    k = START_PULSE_MAX_EDGES + 1
    m = np.sort(np.concatenate([lines.before("clock", rise, k), lines.before("data", rise, k),
                                [rise]]))
    after = m.size - 2 - np.arange(m.size - 1)
    by_idle = bool(np.any((np.diff(m) >= lines.us(LINK_IDLE_MIN_US))
                          & (after <= START_PULSE_MAX_EDGES)))
    return m.size - 1 <= START_PULSE_MAX_EDGES, by_idle, fall - rise >= lines.us(LINK_IDLE_MIN_US)


def _start_pulses(capture) -> List[Pulse]:
    """Every start pulse in the capture, in order. Found once per capture and kept on it,
    keyed by its edge arrays: they depend on its edges alone, which do not change."""
    cached = capture.__dict__.get("_lc_pulses")
    if cached is not None and cached[0] is capture.clock_edges and cached[1] is capture.data_edges:
        return cached[2]
    lines = _Lines(capture)
    half = lines.us(ACK_VS_WARM_US / 2)
    found = {}
    for dp in ("clock", "data"):
        e = lines.edges[dp]
        if not e.size:
            continue
        idx = _clock_stops(e, half)
        if int(e[0]) > half:
            idx = np.concatenate(([-1], idx))
        high = lines.initial[dp] ^ ((idx + 1) & 1 == 1)
        for i in idx[high]:
            got = _pulse_at(lines, dp, int(i))
            if got is not None:
                found[(dp, got[0], got[1])] = got
    pulses = [Pulse(rise, fall, dp, before, *_anchors(lines, rise, fall))
              for (dp, rise, fall), (_r, _f, before) in found.items()]
    pulses.sort(key=lambda p: (p.rise or 0, p.fall))
    capture._lc_pulses = (capture.clock_edges, capture.data_edges, pulses)
    return pulses


def _within(us: float, limit: str, lines: _Lines) -> bool:
    """Whether a duration of `us` µs is within `limit`'s LC_TIMING_LIMITS bounds, give or
    take one sample."""
    lo, hi, _desc = LC_TIMING_LIMITS[limit]
    slack = 1.0 / lines.spp
    return (lo is None or us >= lo - slack) and (hi is None or us <= hi + slack)


def _decode_from_pulse(lines: _Lines, p: Pulse, idle_from: int
                       ) -> Optional[LinkControlResult]:
    """The start sequence from start pulse `p`, read from DP's settled edges after its fall,
    or None when the edges after it are no start sequence (malformed). A walk that reaches
    the capture's last edge first returns what it read: a cut sequence (`LinkControlResult`).
    Before PhyStart, a gap shorter than Man_tClock's minimum is audio mode, so no start
    sequence, and a Cold Start ends within COLD_START_TRANSITIONS: the walk reads the
    link-control edges only."""
    dn = "data" if p.dp == "clock" else "clock"
    w = _Walk(lines, p.dp, p.fall)
    spp = lines.spp
    audio_gap = lines.us(MAN_TCLOCK_MIN_US) - 1
    low_min = PHYSTART_LOW_MIN_US * spp
    rise = p.rise if p.rise is not None else 0
    kind = "cold" if p.fall - rise >= lines.us(WARM_VS_COLD_US) else "warm"
    nxt = w.get(1)
    if p.rise is None:                             # opened inside the pulse: what follows
        first = min((x for x in (nxt, lines.first_after(dn, p.fall)) if x is not None),
                    default=None)
        burst = w.get(2)
        if nxt is not None and burst is not None and burst - nxt >= audio_gap \
                and _within((nxt - p.fall) / spp, "Man_tResetRecovery", lines):
            kind = "cold"
        elif first is not None and _audio_follows(lines, first, audio_gap) \
                and _within((first - p.fall) / spp, "Man_tPhyStart", lines):
            kind = "warm"
        else:
            return None
    if kind == "warm":
        if nxt is not None and nxt - p.fall <= low_min:
            return None
        return _warm_result(lines, p, idle_from, dn)
    return _cold_result(lines, p, w, idle_from, dn, audio_gap, low_min)


def _audio_follows(lines: _Lines, t: int, audio_gap: int) -> bool:
    """Whether an edge on either line follows the edge at `t` within an audio-mode gap."""
    nxt = [x for x in (lines.first_after(line, t) for line in ("clock", "data"))
           if x is not None and x > t]
    return bool(nxt) and min(nxt) - t < audio_gap


def _audio_after(lines: _Lines, phystart: Optional[int]) -> Optional[int]:
    """The audio start after PhyStart (Man_tPhyStart's nominal low), when the capture holds an
    edge at or after it."""
    if phystart is None:
        return None
    audio = phystart + lines.us(MAN_TPHYSTART_US)
    return audio if lines.last >= audio else None


def _phystart_rows(lines: _Lines, phystart: Optional[int]) -> List[dict]:
    """The Man_tPhyStart row: PhyStart's falling edge to the first settled edge on either line
    after it (the audio clock is on one line or the other, by how the capture is stored). No
    row when no edge follows, as the capture ends first."""
    if phystart is None:
        return []
    firsts = [x for x in (lines.first_after(line, phystart) for line in ("clock", "data"))
              if x is not None and x > phystart]
    return [_timing_row("Man_tPhyStart", (min(firsts) - phystart) / lines.spp)] if firsts else []


def _warm_result(lines: _Lines, p: Pulse, idle_from: int, dn: str) -> LinkControlResult:
    fall = p.fall
    phystart = fall if lines.last >= fall + PHYSTART_LOW_MIN_US * lines.spp else None
    audio = _audio_after(lines, phystart)
    rise = p.rise if p.rise is not None else 0
    sections = []
    if rise > idle_from:
        sections.append({"name": "Idle", "start": idle_from, "end": rise})
    sections.append({"name": "Warm Start", "start": rise, "end": fall})
    if audio is not None:
        sections.append({"name": "PhyStart", "start": fall, "end": audio})
    timing = ([] if p.rise is None else
              [_timing_row("Man_tWarmStart10", (fall - p.rise) / lines.spp)])
    return LinkControlResult(
        sequence="warm", phystart_sample=phystart, audio_start_sample=audio,
        lc_on_data_line=p.dp == "data",
        note="Warm Start: PHY reused from the prior Cold Start (not in this capture).",
        sections=sections, timing=timing + _phystart_rows(lines, phystart))


def _cold_result(lines: _Lines, p: Pulse, w: _Walk, idle_from: int, dn: str, audio_gap: int,
                 low_min: float) -> Optional[LinkControlResult]:
    spp = lines.spp
    clock_pulse_max = CLOCK_PULSE_MAX_US * spp
    j = 0
    while j < COLD_START_TRANSITIONS:              # past the Bus Reset and recovery pulses
        a, b = w.get(j), w.get(j + 1)
        if a is None or b is None:
            break
        if b - a < audio_gap:
            return None
        if b - a <= clock_pulse_max:
            break
        j += 1
    burst_start = j
    bits: List[int] = []
    ext_bits: List[int] = []
    phystart = phy_select = None
    clock_highs: List[float] = []
    clock_lows: List[float] = []
    walked = p.fall
    while (e := w.get(j)) is not None:
        if j > COLD_START_TRANSITIONS:
            return None                            # longer than any Cold Start
        walked = e
        n = w.get(j + 1)
        if j % 2 == 0:                             # a falling edge (the pulse's fall is j = 0)
            if n is None:
                if lines.last - e >= low_min:
                    phystart = e                   # DP stays low to the end, past the PhyStart low
                break
            if n - e > low_min:
                phystart = e
                break
            if n - e < audio_gap:
                return None
            clock_lows.append((n - e) / spp)
            if len(bits) < PHY_NUMBER_BITS:
                phy_select = e if phy_select is None else phy_select
                bits.append(int(lines.level(dn, e)))
        else:
            if n is None:
                break
            if n - e < audio_gap:
                return None
            clock_highs.append((n - e) / spp)
            ext_bits.append(int(lines.level(dn, e)))
        j += 1
    if p.rise is None and not (phystart is not None and burst_start == 1
                               and _audio_after(lines, phystart) is not None
                               and all(_within(t["measured_us"], "Man_tPhyStart", lines)
                                       for t in _phystart_rows(lines, phystart))):
        return None                                # opened inside a pulse: no Cold Start shape
    phy_number = None
    if len(bits) == PHY_NUMBER_BITS:
        phy_number = 0
        for bit in bits:
            phy_number = (phy_number << 1) | bit   # MSb first
    name_kind = PHY_NUMBER_MAP.get(phy_number) if phy_number is not None else None
    phy_name, phy_kind = name_kind if name_kind else (None, None)
    ext_val = None
    if ext_bits:
        ext_val = 0
        for bit in ext_bits:
            ext_val = (ext_val << 1) | bit
    audio = _audio_after(lines, phystart)
    note = ""
    if phy_number is not None and name_kind is None:
        note = (f"PHY number 0x{phy_number:X} not in the (draft/TBD) PHY-number map "
                f"— encoding is ###TBD in the spec.")
    rise = p.rise if p.rise is not None else 0
    lc00_start = p.before if p.before is not None else rise
    cold_end = phystart if phystart is not None else walked
    sections = []
    if lc00_start > idle_from:
        sections.append({"name": "Idle", "start": idle_from, "end": lc00_start})
    sections.append({"name": "Bus Reset", "start": lc00_start, "end": p.fall})
    if cold_end > p.fall:
        sections.append({"name": "Cold Start", "start": p.fall, "end": cold_end})
    if audio is not None:
        sections.append({"name": "PhyStart", "start": phystart, "end": audio})
    timing = []
    if p.rise is not None:
        if p.before is not None:                   # the LC:00 low before the reset high
            timing.append(_timing_row("Man_tReset00", (p.rise - p.before) / spp))
        timing.append(_timing_row("Man_tReset10", (p.fall - p.rise) / spp))
    low_from, low_to = (w.get(burst_start - 1), w.get(burst_start)) if burst_start % 2 else (None, None)
    if low_from is not None and low_to is not None:
        timing.append(_timing_row("Man_tResetRecovery", (low_to - low_from) / spp))
    timing += _clock_timing_rows(clock_highs, clock_lows)
    # On PHY3 (DLV) the first edge after PhyStart is a Row Sync, not the start of a clock, so
    # the span is not Man_tPhyStart there.
    if phy_name != "PHY3":
        timing += _phystart_rows(lines, phystart)
    return LinkControlResult(
        sequence="cold", phy_number=phy_number, phy_name=phy_name, phy_kind=phy_kind,
        safe_lock_columns=PHY_SAFE_LOCK_COLUMNS.get(phy_name) if phy_name else None,
        bus_reset_sample=p.rise, phy_select_sample=phy_select,
        phystart_sample=phystart, audio_start_sample=audio, ext_bits=ext_val,
        lc_on_data_line=p.dp == "data", note=note, sections=sections, timing=timing)


# A forwarded clock that stops for this long has left audio mode, which never pauses it, so
# the link went inactive and any later audio follows a new start sequence. Far longer than
# the clock stutter inside a bring-up (~130 µs) and shorter than Man_tReset10 (≥ 1569 µs).
LINK_IDLE_MIN_US = 1000.0
# A start pulse rises during a link-idle stretch or after at most this many edges, on the two
# lines together, once one moves again: room for a few LC_Ack / LC_Request pulses (two edges
# each) and the LC:00 low before it. Audio mode clocks thousands of edges a millisecond.
START_PULSE_MAX_EDGES = 16
# Audio mode follows a bring-up, and its forwarded clock toggles every UI: millions of edges
# a second at any PHY rate. A "bring-up" with fewer clock edges than this in its first
# millisecond of audio is a line that bursts and pauses, not a Link coming back up.
AUDIO_MIN_EDGES_PER_MS = 1000
# An edge this long after the one before it is link control, not audio mode: audio mode's
# clock toggles every UI, well under a µs at any PHY rate, and link control's shortest
# pulses (LC_Ack, LC_Request) last tens of µs.
LC_EDGE_GAP_MIN_US = 10.0
# Clock edges differenced at a time when looking for the stops (bounded scratch memory).
_GAP_CHUNK = 1 << 22


def _clock_stops(edges: np.ndarray, min_gap: int) -> np.ndarray:
    """Indices i where the line held its level for more than `min_gap` samples after edge
    i. Differences the edge array in place, chunk by chunk: the edges are sorted, so the
    unsigned differences cannot wrap, and no full-size copy is made."""
    out = [np.flatnonzero(np.diff(edges[lo:lo + _GAP_CHUNK + 1]) > min_gap) + lo
           for lo in range(0, max(int(edges.size) - 1, 0), _GAP_CHUNK)]
    return np.concatenate(out) if out else np.zeros(0, dtype=np.int64)


def _link_idle_stops(capture, ce: np.ndarray) -> np.ndarray:
    """`_clock_stops` of the capture's clock edges `ce` longer than LINK_IDLE_MIN_US, found
    once per capture and kept on it: they depend on its edges alone, which do not change."""
    min_gap = int(LINK_IDLE_MIN_US * float(capture.sample_rate_hz) / 1e6)
    cached = capture.__dict__.get("_link_idle_stops")
    if cached is not None and cached[0] is ce and cached[1] == min_gap:
        return cached[2]
    stops = _clock_stops(ce, min_gap)
    capture._link_idle_stops = (ce, min_gap, stops)
    return stops


def _edges_in(edges: np.ndarray, lo: int, hi: int) -> int:
    """Edges in [lo, hi)."""
    return int(_ss(edges, hi, side="left")) - int(_ss(edges, lo, side="left"))


def _start_pulse(r: LinkControlResult) -> Optional[int]:
    """Where `r`'s start pulse rises: the Bus Reset's LC:10 for a Cold Start, the Warm Start
    pulse for a warm one."""
    if r.sequence == "cold":
        return r.bus_reset_sample
    return next((int(sec["start"]) for sec in r.sections if sec["name"] == "Warm Start"), None)


def decode_link_controls(capture, first: Optional[LinkControlResult] = None
                         ) -> List[LinkControlResult]:
    """Every link bring-up in the capture, in order (module header): the first, the one
    anchored at the capture's start ('none' when there is none), then each later one, anchored
    by a link-idle stretch or by its own length. A later start sequence the capture ends
    inside is listed last, cut (`LinkControlResult`).

    `first`, when given, is the first bring-up as the caller has validated it, and is used
    in place of decoding it again: the later ones are looked for after its audio start, from
    the start of the capture when it has none.

    A later one counts when it is complete and the clock then runs as audio mode does
    (AUDIO_MIN_EDGES_PER_MS). Its Idle section runs from the last audio-mode clock edge
    before it (`clock_stop_sample`). A Warm Start names no PHY and runs no Safe-Lock rows:
    it carries the PHY of the bring-up before it."""
    pulses = _start_pulses(capture)
    lines = _Lines(capture)
    if first is None:
        first = _first_bringup(lines, pulses)
    found = [first]
    ce = lines.edges["clock"]
    one_ms = lines.us(1000.0)
    after = int(first.audio_start_sample or 0)
    for p in pulses:
        if p.rise is None or p.at_start or not (p.by_idle or p.by_length) or p.rise < after:
            continue
        back = lines.before("clock", p.rise, START_PULSE_MAX_EDGES + 1)
        stop = _last_audio_edge(back, lines.us(LC_EDGE_GAP_MIN_US)) if back.size else 0
        r = _decode_from_pulse(lines, p, stop)
        if r is None:
            continue
        r = replace(r, clock_stop_sample=stop if back.size else None)
        if r.audio_start_sample is None:
            found.append(r)                        # the capture ends inside it
            break
        audio = int(r.audio_start_sample)
        if _edges_in(ce, audio, audio + one_ms) < AUDIO_MIN_EDGES_PER_MS:
            continue
        if r.sequence == "warm":
            prev = found[-1]
            # On PHY3 (DLV) the first edge after PhyStart is a Row Sync (see the Cold Start).
            timing = ([t for t in r.timing if t["param"] != "Man_tPhyStart"]
                      if prev.phy_name == "PHY3" else r.timing)
            r = replace(r, phy_number=prev.phy_number, phy_name=prev.phy_name,
                        phy_kind=prev.phy_kind, timing=timing,
                        note=(f"Warm Start: {prev.phy_name} reused from the bring-up before it."
                              if prev.phy_name else
                              "Warm Start: the PHY of the bring-up before it is reused, and "
                              "that bring-up names none."))
        found.append(r)
        after = audio
    return found


def clock_resumes(capture, bringups: List[LinkControlResult]) -> List[int]:
    """The first clock edge after each clock stop longer than LINK_IDLE_MIN_US that none of
    `bringups` (decode_link_controls' list, the first included) accounts for, where audio
    mode's clock runs again: a pause, not the Link going inactive. Audio mode never pauses
    its clock, so the analyzer lost samples or the capture was joined there, and the decode
    checks the bus's phase there (DecoderSettings.resume_points). Stops before the first
    bring-up's audio start, or from a later one's clock stop to its audio start, are part of
    a start sequence."""
    ce = np.asarray(capture.clock_edges)
    if ce.size < 2:
        return []
    spp = float(capture.sample_rate_hz) / 1e6
    one_ms = int(1000.0 * spp)
    first = bringups[0] if bringups else None
    after = int(first.audio_start_sample or 0) if first is not None else 0
    spans = [(int(r.clock_stop_sample if r.clock_stop_sample is not None
                  else r.audio_start_sample), int(r.audio_start_sample))
             for r in bringups[1:] if r.audio_start_sample is not None]
    out = []
    for g in _link_idle_stops(capture, ce):
        stop, resume = int(ce[g]), int(ce[g + 1])
        if stop < after or any(lo <= resume and stop <= hi for lo, hi in spans):
            continue
        if _edges_in(ce, resume, resume + one_ms) >= AUDIO_MIN_EDGES_PER_MS:
            out.append(resume)
    return out


def _last_audio_edge(back: np.ndarray, min_gap: int) -> int:
    """The last audio-mode clock edge in `back` (the settled clock edges before a start pulse,
    at most START_PULSE_MAX_EDGES + 1), where the Link went inactive: back over the
    link-control edges before the pulse (each more than `min_gap` after the one before)."""
    k = back.size - 1
    while k > 0 and int(back[k]) - int(back[k - 1]) > min_gap:
        k -= 1
    return int(back[k])


def _first_bringup(lines: _Lines, pulses: List[Pulse]) -> LinkControlResult:
    """The start sequence of the first start pulse anchored at the capture's start that reads
    as one, or 'none'."""
    return next((r for r in (_decode_from_pulse(lines, p, 0) for p in pulses if p.at_start)
                 if r is not None), LinkControlResult())


def decode_link_control(capture) -> LinkControlResult:
    """The bring-up anchored at the capture's start, or 'none': the start sequence of the
    first start pulse at most START_PULSE_MAX_EDGES edges into the capture. The line high
    during its start pulse is DP (`lc_on_data_line` when that is the capture's data line).
    The later bring-ups are not decoded."""
    return _first_bringup(_Lines(capture), _start_pulses(capture))


def _clock_timing_rows(highs: List[float], lows: List[float]) -> List[dict]:
    """Man_tClock1/Man_tClock0 rows from the per-cycle high/low durations (µs). Each
    reports the cycle NEAREST a limit as the measured value (the shortest distance to
    its bound, a broken bound counting as negative; the longest on a tie), passes only if EVERY
    cycle is within [5, 32] µs, and carries the observed range + cycle count in its
    description."""
    rows = []
    for param, vals in (("Man_tClock1", highs), ("Man_tClock0", lows)):
        if not vals:
            continue
        lo, hi = min(vals), max(vals)
        b_lo, b_hi, _desc = LC_TIMING_LIMITS[param]
        # Representative value = the extreme with the least room to its bound.
        room_lo = lo - b_lo if b_lo is not None else float("inf")
        room_hi = b_hi - hi if b_hi is not None else float("inf")
        worst = lo if room_lo < room_hi else hi
        row = _timing_row(param, worst)
        row["ok"] = all((b_lo is None or v >= b_lo) and (b_hi is None or v <= b_hi)
                        for v in vals)
        row["desc"] = f"{row['desc']} — {len(vals)} cycles, {lo:.1f}–{hi:.1f} µs"
        rows.append(row)
    return rows
