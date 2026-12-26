"""The rate oracle: generated captures whose true rate and sample positions are known, written
in every container that stores times, and the predicate a reading of one must meet.

A case is a true rate, an origin, a gap shape, a print format, a phase (a fraction of a
sample every time is moved by) and optional strays (times moved off the grid by a fraction of
a sample). `acceptable` is the one predicate. The reading
is one of:

- (a) the true rate, with the divisor note (`divisor_note`) and no other rate note;
- (b) a finer rate true*j with a note naming the true rate and the exact count of strays off
  the true grid beyond their print precision (`Case.off_count`);
- (c) the true rate with a note counting those strays as moved;
- (d) a rate true/j whose grid holds every true position (j divides every gap), with the
  divisor note and no other rate note;
- (e) a guess with the guess note, when the print precision cannot place a sample;
- (f) at a typed or declared rate, that rate, with every off time counted (asserted by the
  tests of declared rates themselves);
- (g) a guess whose note names candidate rates whose grids each hold every printed time
  (`holds`), two of which are not multiples of each other, names the rate read,
  names the true rate or states a range of rates that holds it (or, saying that the rate
  may be any whole multiple of a rate named, names true/j or a range holding it for a j
  dividing every gap), and points to the Open Capture dialog;
- (h) a rate true/j (j dividing every gap) with a note counting the strays off its grid as
  moved and the divisor note.

Every case meets the Nyquist criterion (`Case.nyquist`: no level is shorter than one sample
of the true rate). A reading at a rate under which the capture is aliased (`Case.aliased`) is
never acceptable, and a guess need not name such a rate. A guess, which says the times do not
decide the rate, is judged by what the times show: it never reads a rate whose sample is
longer than the level bound, the most the times allow the shortest level (`Case.shown_aliased`). No
other reading is acceptable: never another rate silently.

A rejected reading is one of three kinds (`kind`): the known class `ALIASED_DIVISOR`, a rate
true/j under which the capture is aliased that would otherwise be a (d) or (h) reading, with
the divisor note; `silent`, a reading with no guess note at a rate that is neither the true
rate nor a divisor of it, whose notes name neither; and named, every other rejection.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import List, Optional, Sequence, Tuple

import numpy as np

RATES_HZ = (12_288_000, 19_200_000, 24_576_000, 48_000_000, 96_000_000, 245_760_000,
            480_000_000, 491_520_000, 500_000_000, 600_000_000, 750_000_000, 800_000_000,
            1_000_000_000)
PRINTS = ("repr", "%.9f", "%g", "%.12g", "us3", "ms6")
GAPS = ("random", "dense", "even", "x3", "x100")
ORIGINS = ("t0", "zero", "lead")

# Each print: (header unit, seconds per unit as a Fraction, cell format).
_PRINT = {"repr": ("s", Fraction(1), lambda t: repr(float(t))),
          "%.9f": ("s", Fraction(1), "{:.9f}".format),
          "%g": ("s", Fraction(1), "{:g}".format),
          "%.12g": ("s", Fraction(1), "{:.12g}".format),
          "us3": ("us", Fraction(1, 10 ** 6), "{:.3f}".format),
          "ms6": ("ms", Fraction(1, 10 ** 3), "{:.6f}".format)}

_RATE_NOTE = re.compile(r"grid|guess|moved|sample rate|Open Capture", re.I)
# a rate or a count is a whole token: no digit, comma or point before it
_HZ = re.compile(r"(?<![\d,.])(\d[\d,]*) Hz")
_RANGE = re.compile(r"from (\d[\d,]*) to (\d[\d,]*) Hz")
# the range the shortest level allows bounds the rate from below only: it names no candidate
LEVEL_SPAN = re.compile(r" ?The shortest level of the times allows a rate from ([\d,]+) to "
                        r"([\d,]+) Hz\.")
WHOLE_MULTIPLE = "may also be any whole multiple of"
ALIASED_DIVISOR = "aliased divisor with the divisor note"


def _digits(cell: str) -> Tuple[int, int, bool]:
    """(the place of the last digit past the point, significant digits, whether it has an
    exponent) of a decimal cell."""
    mant, e, exp = cell.strip().lower().partition("e")
    frac = mant.split(".")[1] if "." in mant else ""
    sig = len(mant.lstrip("+-").replace(".", "").lstrip("0"))
    return len(frac) - int(exp or 0), sig, bool(e)


def column_eps(cells: Sequence[str], unit: Fraction) -> List[Tuple[Fraction, Fraction]]:
    """(the exact value in seconds, the half-width in seconds) of every cell of a Time column,
    as its print shows it: fixed decimals when every cell shows the same number and none an
    exponent (half the last decimal); else the wider of half a unit of the cell's own s-th
    significant digit (s the most of any cell; an exact zero has none) and half a unit of the
    finest place any cell shows."""
    parts = [_digits(c) for c in cells]
    values = [Fraction(c.strip()) * unit for c in cells]
    decs = {p[0] for p in parts}
    finest = Fraction(1, 2) * Fraction(10) ** -max(decs) * unit
    if len(decs) == 1 and not any(p[2] for p in parts):
        return [(v, finest) for v in values]
    s = max(p[1] for p in parts)
    out = []
    for v in values:
        if v == 0:
            out.append((v, finest))
            continue
        top = math.floor(math.log10(abs(v)))
        while Fraction(10) ** top > abs(v):
            top -= 1
        while Fraction(10) ** (top + 1) <= abs(v):
            top += 1
        out.append((v, max(finest, Fraction(10) ** (top - s + 1) / 2)))
    return out


@dataclass
class Case:
    rate: int
    origin: str = "zero"
    gaps: str = "random"
    print: str = "%.12g"
    n: int = 300
    strays: int = 0
    stray_at: float = 0.0          # of a sample, added to each stray's time
    late: bool = False             # strays among the last times, else the first
    seed: int = 1
    phase: float = 0.0             # of a sample, added to every time
    lines: List[np.ndarray] = field(default_factory=list)     # true positions per line
    stray_pos: List[Tuple[int, int]] = field(default_factory=list)  # (line, index)

    @property
    def t0(self) -> float:
        return -0.012345678 if self.origin == "t0" else 0.0

    def build(self) -> "Case":
        rng = np.random.default_rng(self.seed)
        lead = 0
        if self.origin == "lead":
            lead = int(rng.integers(1_000, 100_000))
        if self.gaps == "x100":
            clock = np.arange(self.n, dtype=np.int64) * 100
            data = np.array([37 + 100 * (self.n // 3), 37 + 100 * (2 * self.n // 3)])
        else:
            mult = {"x2": 2, "x3": 3}.get(self.gaps, 1)
            if self.gaps == "even":
                g = np.full(self.n, 10)
            elif self.gaps == "dense":
                g = rng.integers(1, 9, self.n)
            else:
                g = rng.integers(2, 40, self.n)
            clock = np.cumsum(g * mult)
            data = np.sort(rng.choice(clock, self.n // 4, replace=False))
        self.lines = [clock.astype(np.int64) + lead, data.astype(np.int64) + lead]
        if self.strays:
            line = self.lines[0]
            idx = (np.arange(line.size - self.strays - 2, line.size - 2) if self.late
                   else np.arange(2, 2 + self.strays))
            self.stray_pos = [(0, int(i)) for i in idx]
        return self

    def times(self, line: int) -> np.ndarray:
        """Each position of `line` in seconds, as a writer holding n/R computes it."""
        t = self.t0 + (self.lines[line] + self.phase) / float(self.rate)
        for ln, i in self.stray_pos:
            if ln == line:
                t[i] += self.stray_at / float(self.rate)
        return t

    # the printed times ----------------------------------------------------------------
    def cells(self, line: int) -> List[str]:
        _, unit, fmt = _PRINT[self.print]
        return [fmt(t / float(unit)) for t in self.times(line)]

    def intervals(self, line: int, container: str = "csv") -> List[Tuple[Fraction, Fraction]]:
        """(value, half-width) in seconds of every time of `line` as `container` holds it:
        a CSV cell at its print, else the float itself."""
        if container == "csv":
            unit = _PRINT[self.print][1]
            n0 = len(self.lines[0])
            both = column_eps(self.cells(0) + self.cells(1), unit)
            return both[:n0] if line == 0 else both[n0:]
        return [(Fraction(float(t)), Fraction(0)) for t in self.times(line)]

    @property
    def level(self) -> float:
        """The shortest level, in samples of the true rate: the least gap between two
        consecutive changes of a line, the strays' offsets included."""
        out = math.inf
        for ln, pos in enumerate(self.lines):
            p = pos.astype(np.float64)
            for line, i in self.stray_pos:
                if line == ln:
                    p[i] += self.stray_at
            if p.size > 1:
                out = min(out, float(np.diff(np.sort(p)).min()))
        return out

    @property
    def nyquist(self) -> bool:
        """Whether the capture meets the Nyquist criterion: no level is shorter than one sample
        of the true rate."""
        return self.level >= 1

    def aliased(self, rate: float) -> bool:
        """Whether the capture is aliased at `rate`: some level is shorter than one sample."""
        return self.level * rate < self.rate * (1 - 1e-12)

    def level_bound(self, container: str = "csv") -> Fraction:
        """The bound the shortest level is at most, in seconds, as the times show it: the
        least gap between two consecutive times of a line widened by both their half-widths.
        The true level is strictly under it unless both times sit at their print's far ends."""
        out: Optional[Fraction] = None
        for ln in (0, 1):
            iv = sorted(self.intervals(ln, container))
            for (a, ea), (b, eb) in zip(iv, iv[1:]):
                w = b - a + ea + eb
                out = w if out is None or w < out else out
        return out if out is not None else Fraction(10 ** 9)

    def shown_aliased(self, rate: int, container: str = "csv") -> bool:
        """Whether the times show the capture aliased at `rate`: one sample is longer than the
        level bound (`level_bound`)."""
        return Fraction(1, rate) > self.level_bound(container)

    def off_count(self, container: str = "csv", rate: Optional[int] = None) -> int:
        """How many strays are off the grid of `rate` (the true rate when None) beyond their
        precision at the phase that holds the most times (the times do not fix the phase
        within a sample): the times whose interval (one in a millionth of a sample of float
        slack) holds no sample of that rate at that phase."""
        if not self.stray_pos:
            return 0
        period = Fraction(1, rate or self.rate)
        slack = period / 10 ** 6
        iv = [(v, e + slack) for ln in (0, 1) for v, e in self.intervals(ln, container)]
        return len([1 for _, e in iv if 2 * e < period]) - _most_held(iv, period)

    @property
    def step(self) -> Optional[Fraction]:
        """The widest interval of a printed time, in seconds; None for floats."""
        widest = max(e for ln in (0, 1) for _, e in self.intervals(ln))
        return 2 * widest if widest else None

    @property
    def coarse(self) -> bool:
        """Whether the print can hardly place a sample: its step is half a period or more."""
        step = self.step
        return step is not None and 2 * step >= Fraction(1, self.rate)

    @property
    def gap_divisor(self) -> int:
        """The largest j that every position difference is a multiple of."""
        allpos = np.concatenate(self.lines)
        return int(np.gcd.reduce(allpos - allpos.min()))

    @property
    def evidenced(self) -> bool:
        """Whether the times can show the true grid: false when the asynchronous edges of
        `x100` are each held by chance at their print precision often enough."""
        step = self.step
        if self.gaps != "x100" or step is None:
            return True
        chance = min(1.0, float(2 * step * self.rate))
        return 100 * chance ** 2 < 1e-3

    # writers ------------------------------------------------------------------------
    def write_csv(self, path: str, order: str = "sorted") -> str:
        unit = _PRINT[self.print][0]
        rows: dict = {}
        for ln in (0, 1):
            for t, c in zip(self.times(ln), self.cells(ln)):
                rows.setdefault(t, [c, set()])[1].add(ln)
        level = [0, 0]
        body = []
        for k, t in enumerate(sorted(rows)):
            cell, which = rows[t]
            if k:
                for ln in which:
                    level[ln] ^= 1
            body.append(f"{cell},{level[0]},{level[1]}")
        if order == "reversed":
            body = body[::-1]
        elif order == "swap2":
            body[1], body[2] = body[2], body[1]
        with open(path, "w", newline="") as f:
            f.write("\n".join([f"Time [{unit}],Channel 0,Channel 1"] + body) + "\n")
        return path

    def write_bin(self, folder: str, names=("digital_0.bin", "digital_1.bin")
                  ) -> Tuple[str, str]:
        from swi3s_studio.ingest import saleae_binary
        paths = []
        for ln, name in zip((0, 1), names):
            p = os.path.join(folder, name)
            saleae_binary.write_channel(p, False, self.times(ln))
            paths.append(p)
        return paths[0], paths[1]

    def write_vcd(self, path: str, tick: Fraction) -> str:
        """The true positions as VCD changes on a `tick` time base (each rounded to a tick)."""
        names = {Fraction(1, 10 ** 12): "1 ps", Fraction(1, 10 ** 10): "100 ps",
                 Fraction(1, 10 ** 9): "1 ns", Fraction(1, 10 ** 8): "10 ns"}
        ev: dict = {}
        for ln, ident in ((0, "!"), (1, '"')):
            for p in self.lines[ln]:
                tk = int(round(Fraction(int(p), self.rate) / tick))
                ev.setdefault(tk, []).append(ident)
        level = {"!": 0, '"': 0}
        out = [f"$timescale {names[tick]} $end", "$scope module top $end",
               "$var wire 1 ! clk $end", '$var wire 1 " dat $end', "$upscope $end",
               "$enddefinitions $end", "#0", "0!", '0"']
        for tk in sorted(ev):
            out.append(f"#{tk}")
            for ident in ev[tk]:
                level[ident] ^= 1
                out.append(f"{level[ident]}{ident}")
        with open(path, "w") as f:
            f.write("\n".join(out) + "\n")
        return path


def _most_held(intervals: Sequence[Tuple[Fraction, Fraction]], period: Fraction) -> int:
    """The most of `intervals` ((value, half-width), closed, each under a period wide) one
    phase of a grid of `period` holds: the best phase sits at some arc's start, so the count
    is taken there, on the circle unrolled to two periods."""
    from bisect import bisect_left, bisect_right
    arcs = [((v - e) % period, 2 * e) for v, e in intervals if 2 * e < period]
    if not arcs:
        return 0
    starts = sorted([a for a, _ in arcs] + [a + period for a, _ in arcs])
    ends = sorted([a + w for a, w in arcs] + [a + w + period for a, w in arcs])
    return max(bisect_right(starts, s) - bisect_left(ends, s)
               for s in (a + period for a, _ in arcs))


def holds(rate: int, intervals: Sequence[Tuple[Fraction, Fraction]], spare: int = 0) -> bool:
    """Whether one phase of the grid of `rate` holds all but `spare` of `intervals` ((value,
    half-width) in seconds, closed): exact, over the arcs each interval cuts from a period.
    The best phase sits at some arc's start, so the count is taken there, on the circle
    unrolled to two periods."""
    period = Fraction(1, rate)
    placed = len([1 for _, e in intervals if 2 * e < period])
    return placed <= spare or _most_held(intervals, period) >= placed - spare


def divisor_note(found: Sequence[str], rate: int) -> bool:
    """Whether the rate notes `found` are only the note of a reading at the coarsest grid
    holding every time: it names `rate`, says the rate may be any whole multiple of it, and
    points to the Open Capture dialog."""
    return (len(found) == 1 and WHOLE_MULTIPLE in found[0] and rate in named_rates(found[0])
            and "Open Capture" in found[0] and "guess" not in found[0])


def rate_notes(notes: Sequence[object]) -> List[str]:
    return [str(n) for n in notes if _RATE_NOTE.search(str(n))]


def named_rates(text: str) -> List[int]:
    return [int(m.replace(",", "")) for m in _HZ.findall(text)]


def level_span(text: str) -> Optional[Tuple[int, int]]:
    """The range of rates the shortest level allows, as `text` states it (`LEVEL_SPAN`)."""
    m = LEVEL_SPAN.search(text)
    return None if m is None else (int(m.group(1).replace(",", "")),
                                   int(m.group(2).replace(",", "")))


def names(notes: Sequence[object], rate: int) -> bool:
    """Whether the rate notes of `notes` name `rate` outside the range the shortest level
    allows (`LEVEL_SPAN`)."""
    return rate in named_rates(LEVEL_SPAN.sub("", " ".join(rate_notes(notes))))


def counts(text: str, k: int, after: str = "of the|time") -> bool:
    """Whether `text` gives the count `k` as a whole token followed by one of `after`."""
    return re.search(rf"(?<![\d,.]){k:,} (?:{after})", text) is not None


def _candidates_ok(rate: int, text: str, case: Case, container: str) -> Optional[str]:
    """None when the (g) note in `text` is honest, else why not. The level's range
    (`LEVEL_SPAN`) is no candidate range and is dropped first."""
    text = LEVEL_SPAN.sub("", text)
    rates = sorted(set(named_rates(text)))
    if rate not in rates:
        return f"the guess {rate:,} Hz is not among the rates its note names"
    if "Open Capture" not in text:
        return "the guess note does not point to the Open Capture dialog"
    ranges = [(int(a.replace(",", "")), int(b.replace(",", ""))) for a, b in _RANGE.findall(text)]
    ends = {r for pair in ranges for r in pair}
    cands = [r for r in rates if r not in ends]
    # times on every j-th sample hold the grid of R/j: a note saying the rate may be any
    # whole multiple of a rate named names R when R/j is named, or a range holding it, for a
    # j dividing the gaps
    # a range of rates holding R/j names that grid when R/j is no whole rate
    divisor = WHOLE_MULTIPLE in text and any(
        any(r == Fraction(case.rate, j) for r in cands)
        or any(lo <= Fraction(case.rate, j) <= hi for lo, hi in ranges)
        for j in range(2, case.gap_divisor + 1)
        if case.gap_divisor % j == 0 and not case.aliased(case.rate / j))
    if case.rate not in rates and not divisor and not any(
            lo <= case.rate <= hi for lo, hi in ranges):
        return f"the guess note names neither {case.rate:,} Hz nor a range holding it"
    iv = [x for ln in (0, 1) for x in case.intervals(ln, container)]
    spare = case.off_count(container)
    held = [r for r in cands if holds(r, iv, spare) and not case.shown_aliased(r, container)]
    if not held or rate not in held:
        return f"the guess {rate:,} Hz does not hold every time"
    if not any(b % a for i, a in enumerate(held) for b in held[i + 1:]):
        return f"the guess note names one consistent candidate ({held}): nothing is ambiguous"
    return None


def _divisor_reading(rate: int, found: Sequence[str], case: Case, container: str) -> bool:
    """Whether (`rate`, `found`), a rate true/j, is a (d) or (h) reading of `case`."""
    text = " ".join(found)
    if not case.off_count(container):
        return divisor_note(found, rate)
    return "moved" in text and counts(text, case.off_count(container, rate), "of the")


def kind(why: Optional[str], rate: int, notes: Sequence[object], case: Case) -> str:
    """"pass" when `why` (`acceptable`'s verdict) is None, else the kind of the rejected
    reading (`rate`, `notes`): "known" (`ALIASED_DIVISOR`), "silent" or "named"."""
    if why is None:
        return "pass"
    if why.startswith(ALIASED_DIVISOR):
        return "known"
    text = " ".join(rate_notes(notes))
    if "guess" in text:
        return "named"
    named = set(named_rates(text)) | {rate}
    if any(r and case.rate % r == 0 for r in named):
        return "named"
    return "silent"


def acceptable(rate: int, notes: Sequence[object], case: Case,
               edges: Optional[Sequence[np.ndarray]] = None,
               container: str = "csv") -> Optional[str]:
    """None when (`rate`, `notes`) is an acceptable reading of `case`, else why not. `edges`
    (clock, data), when given, must be the true positions at the reading's rate.
    `container` is "csv" (times at their print) or "float" (a `.bin`)."""
    found = rate_notes(notes)
    true = case.rate
    k = case.off_count(container)
    text = " ".join(found)
    divides = true % rate == 0 and case.gap_divisor % (true // rate) == 0
    if "guess" in text:
        if case.shown_aliased(rate, container):
            return f"guessed {rate:,} Hz for {true:,} Hz, under which the times show the capture aliased"
    elif case.aliased(rate):
        if (divides and rate != true and WHOLE_MULTIPLE in text and "guess" not in text
                and _divisor_reading(rate, found, case, container)):
            return f"{ALIASED_DIVISOR}: read {rate:,} Hz for {true:,} Hz"
        return f"read {rate:,} Hz for {true:,} Hz, under which the capture is aliased"
    if rate == true and not k and divisor_note(found, rate):
        why = None                                                  # (a)
    elif k and rate == true and "moved" in text and counts(text, k):
        why = None                                                  # (c)
    elif (k and rate % true == 0 and rate > true and true in named_rates(text)
          and counts(text, k)):
        why = None                                                  # (b)
    elif not k and divisor_note(found, rate) and rate != true and divides:
        why = None                                                  # (d)
    elif (k and divides and rate != true and "moved" in text and WHOLE_MULTIPLE in text
          and counts(text, case.off_count(container, rate), "of the")):
        why = None                                                  # (h)
    elif "guess" in text and (case.coarse or not case.evidenced):
        return None                                                 # (e)
    elif "guess" in text:
        return _candidates_ok(rate, text, case, container)          # (g)
    else:
        return f"read {rate:,} Hz for {true:,} Hz with notes {found}"
    if edges is not None and not case.stray_pos:
        q = Fraction(rate, true)
        lasts = []
        for got, want in zip(edges, case.lines):
            exp = [int(Fraction(int(p)) * q) for p in want]
            got = np.asarray(got, dtype=np.int64).tolist()
            n = min(len(got), len(exp))
            if np.diff(got[-n:]).tolist() != np.diff(exp[-n:]).tolist():
                return f"edges off the true positions at {rate:,} Hz"
            if n:
                lasts.append(got[-1] - exp[-1])
        if len(set(lasts)) > 1:                 # one shift for both lines
            return f"the lines are shifted against each other at {rate:,} Hz"
    return why
