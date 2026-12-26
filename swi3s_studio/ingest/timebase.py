"""The sample rate of a capture that stores transition TIMES but no rate.

`infer_rate` is the rate engine: it decides the sample rate from the times of a capture's
lines, each time at the precision it is written to (`Precision`, `TimeCells`), or reads a
typed or declared rate against them. Its rules, named where the code applies them:

- R1: a reading is a function of the set of times of each line; their order, chunking and
  container do not change it.
- R2: a time is an interval, its value plus or minus its eps; a grid holds it when a sample
  lies in the interval. A time whose interval is a period wide or more is not placed: it
  counts neither for nor against that grid.
- R3: of the grids that hold every time, the coarsest is read: the fit's period times the
  greatest common divisor of the times' sample steps.
- R4: M is the grid most times sit on; H is a grid M/j that also holds every time M misses.
  With an H the capture is read at H, and the note names M and counts the times off it.
- R5: a grid is decided only on evidence: the chance that it holds the times that decide it
  by coincidence, times the number of grids tried, is below `EVIDENCE`.
- R6: when M holds all but at most `DAMAGE_SHARE` of the placed times and no H exists, the
  others are moved to their nearest sample, and the note counts and locates them.
- R7: when the times do not decide (no grid on evidence, or grids no one of which is a
  multiple of the others), the reading is a guess whose note names the rates the times
  allow and the Open Capture dialog.
- R8: a typed or declared rate is read as given, and every time off its grid is counted.

M0 is the first grid the ladder finds over the prefix (`PREFIX_TIMES`), before it is carried
over every time (`_extend`). A reading at the coarsest grid says that the rate may be any whole
multiple of it, since the times sit on every multiple's grid too.

`to_samples` is the one conversion of times to sample indices: a time that is not a
sample index at the rate raises `TimeRangeError`, and `drop_nonfinite` and
`require_finite` are the rules for a time or a header start time that is not a number.
`require_distinct` is the one refusal of a clock and a data selection that name the same
line. `rate_problem` and `check_rate` are the one range rule for a sample rate: from 1 Hz to
`MAX_RATE_HZ`. `MAX_LINE_CHARS` is the one limit on a CSV line the digital reader, the
probe's first-line and head reads and the analog-CSV detection read as a row (the probe's
analog data-row scan and the analog reader read rows through `csv` unbounded); `untrusted.quoted` is the one form of a file's cell in an import warning. `text_csv` is
the one wrapper that turns bytes that are not text into a ValueError naming the file.
"""
from __future__ import annotations

import csv
import dataclasses
import functools
import itertools
import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Collection, Dict, Iterator, List, Literal, Mapping, Optional, Sequence, Tuple

import numpy as np

_MAX_SAMPLE = float(2 ** 63)       # a sample index must stay below this

# Largest sample rate (Hz) any reader accepts: a femtosecond sample, the finest time unit
# a capture format names. A larger rate does not fit the native sample sources.
MAX_RATE_HZ = 1e15
# Where the user types a rate: every note that sends the user there names it, and a reading
# with such a note offers the rate box (`RateReading.asks_rate`).
OPEN_CAPTURE = "the Open Capture dialog"

# The longest line, in characters, the digital CSV reader, the probe's first-line and head
# reads and the analog-CSV detection read as one row, its line ending not counted.
MAX_LINE_CHARS = 1 << 16
_CHUNK = 1 << 20

def text_csv(fn):
    """Decorate a reader of a CSV (digital or analog) so that bytes that are not UTF-8 text, or text
    the csv module rejects, raise ValueError naming the file (the first argument)."""
    @functools.wraps(fn)
    def wrapper(path, *args, **kwargs):
        try:
            return fn(path, *args, **kwargs)
        except (UnicodeDecodeError, csv.Error) as e:
            raise ValueError(f"{path}: not a text CSV ({e})") from None
    return wrapper


class TimeRangeError(ValueError):
    """A time too far from the capture start to be a sample index at the rate."""


def to_samples(t: np.ndarray, origin: float, rate: float) -> np.ndarray:
    """round((t - origin) * rate) as uint64 sample indices. Raises `TimeRangeError` for
    a value outside [0, 2**63) (a negative, huge or non-finite one), which the cast would
    wrap or saturate. `t` is not modified."""
    with np.errstate(over="ignore", invalid="ignore"):   # an overflow is the range error below
        x = np.asarray(t, dtype=np.float64) - origin
        x *= rate
        np.rint(x, out=x)
        ok = (x >= 0) & (x < _MAX_SAMPLE)
    if not bool(ok.all()):
        far = float(np.asarray(t)[int(np.flatnonzero(~ok)[0])])
        raise TimeRangeError(f"the time {far:g} s is too far from the capture start "
                             f"({origin:g} s) to be a sample at {rate:,.0f} Hz")
    return x.astype(np.uint64)


def rate_problem(rate) -> str:
    """Why `rate` (Hz) is not a usable sample rate: "is not a number", "is below 1 Hz" or
    "is above 1e+15 Hz"; "" when it is one."""
    try:
        r = float(rate)
    except OverflowError:                    # an integer beyond float64
        return f"is above {MAX_RATE_HZ:g} Hz"
    except (TypeError, ValueError):
        return "is not a number"
    if r != r:
        return "is not a number"
    if r < 1:
        return "is below 1 Hz"
    if r > MAX_RATE_HZ:
        return f"is above {MAX_RATE_HZ:g} Hz"
    return ""


def require_distinct(source: str, clock, data, what: str) -> None:
    """Raise ValueError naming `source` when the clock and the data selection are the same
    `what` ("column", "channel", "signal" or "file"): one line cannot be both."""
    if clock == data:
        raise ValueError(f"{source}: the clock and the data are the same {what} "
                         f"({clock!r}); choose two different ones")


def check_rate(rate, source: str) -> None:
    """Raise ValueError naming `source` unless `rate` (Hz) is from 1 Hz to `MAX_RATE_HZ`."""
    if rate_problem(rate):
        raise ValueError(f"{source}: the sample rate must be at least 1 Hz and at most "
                         f"{MAX_RATE_HZ:,.0f} Hz (got {rate!r}); set it in "
                         f"{OPEN_CAPTURE}")


def repeats(edges: np.ndarray) -> int:
    """How many edges of ascending `edges` sit on the same sample as the edge before,
    counted `_CHUNK` at a time."""
    n = 0
    for i in range(0, max(0, edges.size - 1), _CHUNK):
        j = min(i + _CHUNK, edges.size - 1)
        n += int(np.count_nonzero(edges[i + 1:j + 1] == edges[i:j]))
    return n


def same_sample_note(count: int, rate) -> str:
    """The import warning for `count` transitions that `repeats` found at `rate` Hz."""
    one = count == 1
    return (f"{count:,} transition{'' if one else 's'} land{'s' if one else ''} on the same "
            f"sample as the one before at {int(rate):,} Hz (the rate is coarser than the "
            f"transitions)")


def drop_nonfinite(times: np.ndarray) -> Tuple[np.ndarray, int, int]:
    """(`times` without its nan and +-inf entries, how many were dropped, the position
    of the first one or -1). The array is returned as given when every entry is finite;
    the check runs `_CHUNK` entries at a time."""
    for i in range(0, times.size, _CHUNK):
        if not bool(np.isfinite(times[i:i + _CHUNK]).all()):
            ok = np.isfinite(times)
            return times[ok], int(times.size - np.count_nonzero(ok)), int(np.flatnonzero(~ok)[0])
    return times, 0, -1


def require_finite(value: float, source: str, field: str) -> float:
    """`value` as a float; ValueError naming `source` and `field` if it is nan or inf."""
    v = float(value)
    if not np.isfinite(v):
        raise ValueError(f"{source}: {field} is {v:g}, not a time")
    return v


# ---------------------------------------------------------------------------------------
# The rate engine: `infer_rate`, the one function that decides the sample rate of times.
# ---------------------------------------------------------------------------------------

# The round divisors of 500 MHz down to 1 MHz (Hz), highest first: a digital analyzer's rate menu.
ROUND_DIVISOR_RATES_HZ: Tuple[int, ...] = (
    500_000_000, 250_000_000, 125_000_000, 100_000_000, 50_000_000, 25_000_000, 20_000_000,
    12_500_000, 10_000_000, 6_250_000, 5_000_000, 4_000_000, 2_500_000, 2_000_000, 1_000_000)
# The standard rates every reading is checked against (`_named_rates`, `_fewer_moves`,
# `_fewest_off`): the menu and the rates the app writes. A rate added here is tried against
# every capture and widens the count of rates each grid's evidence is weighed over.
CHECKED_RATES_HZ: Tuple[int, ...] = tuple(sorted({*ROUND_DIVISOR_RATES_HZ, 245_760_000,
                                                  491_520_000}))
# The rates a reading prefers when a grid holds them: the checked rates, the other rates an
# analyzer offers and the bus clock rates. `pick`, the order a guess names its rates in
# (`_domain`) and the grids it lists all read this one set.
STANDARD_RATES_HZ: Tuple[int, ...] = tuple(sorted({*CHECKED_RATES_HZ, 1_000_000_000,
                                                   480_000_000, 48_000_000, 3_072_000,
                                                   12_288_000, 24_576_000, 98_304_000}))
DAMAGE_SHARE = Fraction(1, 100)   # the share of placed times that may be moved onto M
EVIDENCE = 1e-3                   # the chance below which a grid is not a coincidence
ROUND_CHANCE = Fraction(1, 2)     # a round rate is read when its interval is this much
#                                   narrower than its roundness
FLOOR = 2                         # placed times a line needs to decide a grid
LADDER = 1 << 14                  # the largest m (seed / m) and j (M / j) tried
NAMED = 8                         # the most rates past the standard ones a guess note names
_NICE = 12                        # the most nice rates a moved outcome tries (`_nice_near`)
_NICE_K = 64                      # the largest k of a nice rate's r/k or k-window
_NICE_SPAN = 1e-4                 # the share of M's rate a nice rate may sit from it
_COARSER = 64                     # the largest j of a grid read/j a clean reading names
PREFIX_TIMES = 1 << 16                 # the smallest times that seed and fit the candidates
_RCHUNK = 1 << 13                 # times tested against a grid at once
_SAMPLE_CHUNK = 1 << 16           # values `RateReading.samples` converts at once
_CELL_CHARS = 1 << 18             # characters of Time cells `TimeCells` classifies at once
_CELL_ROWS = 1 << 15              # cells `TimeCells` classifies at once
_RCHECK = 1 << 12                 # missed times a refinement must hold before all are tried
_STAGE = 8                        # placed times of a line after which a fit may be rejected
_ROUNDS = 8                       # rounds of a feed that clip the most violating times
_BRANCHES = 16                    # copies of a stuck fit tried (`_branch`)
_BRANCH_TIMES = 256               # deferred times that decide between the copies
_FITS = 512                       # ladder fits one search tries, over every seed group
_BACKTRACK = 128                  # ladder fits tried after the first grid found (`_ladder`)
_SEED_TIMES = 1024                # the first times whose spacings seed one each (`_seeds`)
_SAMPLE = 64                      # times each side of an anchor that screen the ladder
_LOG_EVIDENCE = math.log(EVIDENCE)
# The working set of `infer_rate`: a fixed part (its seeds, screens and polygons), and bytes
# per time of the first `PREFIX_TIMES` times (the prefix's sorted copy, line tags and eps,
# the fits' chunk arrays), which stop growing past the prefix; upper bounds, enforced by the
# peak tests of the readers that price it (tests/test_ingest_memory_guards.py).
_RATE_FIXED_BYTES = 12 << 20
_RATE_BYTES_PER_TIME = 256
_B64 = np.arange(1, 65, dtype=np.float64)   # the denominators b `Precision.share` tries

How = Literal["typed", "declared", "inferred", "guessed"]


@dataclass(frozen=True)
class Precision:
    """How exactly a line's times are written, in their unit.

    `float`: each value is the float the writer held (a binary file): eps = 16 ulp of the
    value + 16 ulp of `origin`. `fixed`: `digits` decimals: eps = half of 10**-digits.
    `significant`: a print whose decimals vary: eps is the widest of half a unit of the
    value's own `digits`-th significant digit (0 for an exact zero), half of 10**-`decimals`
    (the finest place any value shows), and, with `floats` (a shortest round trip), the
    `float` eps. `tick`: whole ticks: eps = 1/2. Text read into floats (`parsed`) adds one ulp
    of the value."""

    kind: Literal["float", "fixed", "significant", "tick"]
    digits: int = 0
    origin: float = 0.0
    parsed: bool = False
    decimals: Optional[int] = None
    floats: bool = False

    def nominal(self, v: np.ndarray) -> np.ndarray:
        a = np.abs(np.asarray(v, dtype=np.float64))
        if self.kind == "tick":
            return np.full(a.shape, 0.5)
        if self.kind == "fixed":
            return np.full(a.shape, 0.5 * 10.0 ** -self.digits)
        flt = 16 * np.spacing(a) + 16 * np.spacing(abs(self.origin))
        if self.kind == "float":
            return flt
        with np.errstate(divide="ignore"):
            e = np.floor(np.log10(np.where(a > 0, a, 1.0)))
        out = np.where(a > 0, 0.5 * 10.0 ** (e - max(1, self.digits) + 1), 0.0)
        if self.decimals is not None:
            out = np.maximum(out, 0.5 * 10.0 ** -self.decimals)
        return np.maximum(out, flt) if self.floats else out

    def eps(self, v: np.ndarray) -> np.ndarray:
        e = self.nominal(v)
        return e + np.spacing(np.abs(np.asarray(v, dtype=np.float64))) if self.parsed else e

    @property
    def step(self) -> Optional[Fraction]:
        """The grid every value is written on (the print step: its finest decimal place;
        the tick), or None."""
        places = self.digits if self.kind == "fixed" else self.decimals
        if self.kind in ("fixed", "significant") and places is not None:
            return Fraction(1, 10 ** places) if places >= 0 else Fraction(10 ** -places)
        return Fraction(1) if self.kind == "tick" else None

    def share(self, w: np.ndarray, p_lo: float, p_hi: float, ties: bool = True
              ) -> np.ndarray:
        """The chance that a grid of period in [p_lo, p_hi] holds a time whose interval is
        `w` wide by coincidence: the interval's share of a period, raised for written values
        when the period is a/b of their step w with b <= 64 (the values then fall on a
        residues, b + 1 of which a closed interval one step wide holds, one of them only at
        its end). With `ties` False the grid holds no time at the end of its interval, and the
        share is not raised."""
        w = np.asarray(w, dtype=np.float64)
        share = w / p_lo
        if ties and self.kind != "float" and w.size:
            u, inv = np.unique(w, return_inverse=True)      # a print has few widths
            safe = np.where(u > 0, u, 1.0)
            b = _B64[:, None]
            hit = np.ceil(p_lo * b / safe * (1 - 1e-9)) * safe / b <= p_hi * (1 + 1e-9)
            rows = np.flatnonzero(hit.any(axis=1))
            if rows.size:                   # the smallest b any value hits, for those it hits
                k = int(rows[0])
                share = np.where((hit[k] & (u > 0))[inv.reshape(w.shape)],
                                 share * (1 + 1 / (k + 1)), share)
        return np.minimum(1.0, share)


class TimeCells:
    """What the Time cells of a column show about their print, batch by batch: whether any
    has an exponent, the fewest and most decimals any cell shows (the place of its last
    digit: the mantissa's decimals less its exponent), and the most significant digits of any
    cell. Cells are classified from their text a chunk at a time, each chunk at most
    `_CELL_CHARS` characters as wide as its widest cell (`_CELL_ROWS` cells at most)."""

    def __init__(self) -> None:
        self.exponent = False
        self.decimals: Optional[Tuple[int, int]] = None
        self.digits = 0

    def add(self, cells) -> None:
        cells = list(cells)
        lens = np.fromiter(map(len, cells), dtype=np.int64, count=len(cells))
        i = 0
        while i < lens.size:
            wide = np.maximum.accumulate(lens[i:i + _CELL_ROWS])
            wide *= np.arange(1, wide.size + 1)
            j = i + max(1, int(np.searchsorted(wide, _CELL_CHARS, side="right")))
            self._chunk(np.asarray(cells[i:j], dtype=str))
            i = j

    def _chunk(self, a: np.ndarray) -> None:
        low = np.char.lower(np.char.strip(a))
        has_e = np.char.find(low, "e") >= 0
        exp = np.zeros(low.size, dtype=np.int64)
        mant = low
        if has_e.any():
            self.exponent = True
            parts = np.char.partition(low, "e")
            mant = np.where(has_e, parts[:, 0], low)
            exp[has_e] = parts[has_e, 2].astype(np.int64)
        dot = np.char.find(mant, ".")
        dec = np.where(dot >= 0, np.char.str_len(mant) - dot - 1, 0) - exp
        lo, hi = int(dec.min()), int(dec.max())
        self.decimals = (lo, hi) if self.decimals is None else (min(lo, self.decimals[0]),
                                                                 max(hi, self.decimals[1]))
        sig = np.char.lstrip(np.char.lstrip(mant, "+-"), "0.")
        n = np.char.str_len(sig) - (np.char.find(sig, ".") >= 0)
        self.digits = max(self.digits, int(n.max()))

    def precision(self, origin: float) -> Precision:
        """The column's `Precision`: fixed decimals when every cell shows the same number and
        none an exponent, whatever its digit count; else `significant` at the most digits
        and the finest place of any cell, read as a shortest round trip when a cell has 16
        or more significant digits."""
        lo, hi = self.decimals if self.decimals is not None else (0, 0)
        if not self.exponent and lo == hi:
            return Precision("fixed", hi, parsed=True)
        return Precision("significant", max(1, self.digits), origin=origin, parsed=True,
                         decimals=hi, floats=self.digits >= 16)


@dataclass(frozen=True)
class Declared:
    rate_hz: Fraction
    source: str                    # "typed", "meta.json", "digital ch3's header", ...


@dataclass(frozen=True)
class RateReading:
    """The rate of a capture and how it was decided. `origin` is a sample of the read grid
    (in the times' unit); `samples` places values on that grid. With `lattice` k > 1 every
    time sits on the grid of the read rate / k, `origin` is one of its samples, and a value is
    placed at k times its nearest sample of that grid."""

    rate_hz: int
    how: How
    grid_hz: Optional[int]                              # M's rate when it is not the read one
    feasible_hz: Optional[Tuple[Fraction, Fraction]]    # the read grid's exact interval
    off_grid: int                                       # times off M, or off the given rate
    moved: int                                          # times placed outside their interval
    unplaced: int                                       # times the read grid cannot place
    notes: Tuple[str, ...]
    origin: Fraction = Fraction(0)
    unit: Fraction = Fraction(1)
    candidates: Tuple[int, ...] = ()                    # the rates a guess note names
    lattice: int = 1                                    # read samples per sample of H

    @property
    def asks_rate(self) -> bool:
        """Whether a note sends the user to `OPEN_CAPTURE` to type the rate."""
        return any(OPEN_CAPTURE in n for n in self.notes)

    def at(self, start: float) -> "RateReading":
        """This reading with its origin moved by whole samples of its lattice (`lattice`
        samples) to the one nearest `start`."""
        period = self.lattice / (self.unit * self.rate_hz)
        k = round((Fraction(start) - self.origin) / period)
        return dataclasses.replace(self, origin=self.origin + k * period)

    def samples(self, values: np.ndarray) -> np.ndarray:
        """Each value's nearest sample counted from `origin`, as uint64, converted
        `_SAMPLE_CHUNK` values at a time; whole ticks convert exactly. TimeRangeError for a sample outside
        [0, 2**63)."""
        v = np.asarray(values)
        out = np.empty(v.size, dtype=np.uint64)
        for i in range(0, v.size, _SAMPLE_CHUNK):
            out[i:i + _SAMPLE_CHUNK] = self._samples(v[i:i + _SAMPLE_CHUNK])
        return out

    def _samples(self, v: np.ndarray) -> np.ndarray:
        k = self.lattice
        if v.dtype.kind in "iu":
            ratio = self.unit * self.rate_hz / k        # lattice samples per tick, reduced
            a, b = ratio.numerator, ratio.denominator
            d = v.astype(np.int64) - int(round(self.origin))
            q, r = np.divmod(d, b)
            with np.errstate(over="ignore"):
                x = (q * a + (2 * r * a + b) // (2 * b)) * k
            ok = (d >= 0) & (q <= (np.iinfo(np.int64).max - a) // a // k)
        else:
            with np.errstate(over="ignore", invalid="ignore"):
                x = ((v.astype(np.float64) - float(self.origin))
                     * float(self.unit * self.rate_hz / k))
                np.rint(x, out=x)
                x[(x < 0) & (x >= -1)] = 0      # the origin is the sample nearest the start
                x *= k
                ok = (x >= 0) & (x < _MAX_SAMPLE)
        if not bool(ok.all()):
            far = float(v[int(np.flatnonzero(~ok)[0])])
            raise TimeRangeError(f"the time {far * float(self.unit):g} s is too far from the "
                                 f"capture start ({float(self.origin * self.unit):g} s) to be a "
                                 f"sample at {self.rate_hz:,} Hz")
        return x.astype(np.uint64)


# -- the feasible polygon -------------------------------------------------------------------

Vert = Tuple[Fraction, Fraction]


def _two_sum(a, b):
    """(a + b rounded, its rounding error): exact for floats."""
    s = a + b
    bb = s - a
    return s, (a - (s - bb)) + (b - bb)


def _split(a):
    c = 134217729.0 * a
    hi = c - (c - a)
    return hi, a - hi


def _two_prod(a, b):
    """(a * b rounded, its rounding error): exact for floats whose product does not overflow."""
    p = a * b
    ah, al = _split(a)
    bh, bl = _split(b)
    return p, ((ah * bh - p) + ah * bl + al * bh) + al * bl


def _dd_bound(scale: np.ndarray) -> np.ndarray:
    """The largest error of `_Poly.margins` for values of magnitude `scale`."""
    return 1e-28 * scale


class _Poly:
    """The (P, phi) region where one period and phase hold the times fed: an exact convex
    polygon."""

    def __init__(self, verts: List[Vert]):
        self.verts = verts
        self.cuts = 0                   # how many clips have changed the region
        self.state = next(_STATES)      # one number per region, new at each change
        self._f: Optional[Tuple[np.ndarray, np.ndarray]] = None
        self._dd: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = None
        self._i: Optional[Tuple[List[Tuple[int, int]], int]] = None

    @classmethod
    def box(cls, p_lo, p_hi, f_lo, f_hi) -> "_Poly":
        p_lo, p_hi, f_lo, f_hi = map(Fraction, (p_lo, p_hi, f_lo, f_hi))
        return cls([(p_lo, f_lo), (p_hi, f_lo), (p_hi, f_hi), (p_lo, f_hi)])

    def floats(self) -> Tuple[np.ndarray, np.ndarray]:
        if self._f is None:
            self._f = (np.array([float(p) for p, _ in self.verts]),
                       np.array([float(f) for _, f in self.verts]))
            self._dd = None
        return self._f

    def doubles(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Each vertex's P and phi as two floats whose sum is it to about 106 bits."""
        if self._f is None or self._dd is None:
            pv, fv = self.floats()
            self._dd = (pv, np.array([float(p - Fraction(float(p))) for p, _ in self.verts]),
                        fv, np.array([float(f - Fraction(float(f))) for _, f in self.verts]))
        return self._dd

    def margins(self, n: np.ndarray, a: np.ndarray, b: np.ndarray) -> Tuple[np.ndarray,
                                                                             np.ndarray]:
        """(min over vertices of phi + n*P - a, min of b - (phi + n*P)) for each n, in
        double-double arithmetic: the sign is exact when the value is beyond
        `_dd_bound`."""
        ph, pl, fh, fl = self.doubles()
        nn = n[:, None]
        prod, pe = _two_prod(nn, ph[None, :])
        s1, e1 = _two_sum(fh[None, :], prod)
        tail = e1 + pe + fl[None, :] + nn * pl[None, :]
        out = []
        for c, sign in ((a, 1.0), (b, -1.0)):
            s2, e2 = _two_sum(s1, -c[:, None])
            out.append(((s2 + (e2 + tail)) * sign).min(1))
        return out[0], out[1]

    def centre(self) -> Tuple[float, float]:
        p, f = self.floats()
        return float(p.mean()), float(f.mean())

    def p_range(self) -> Tuple[Fraction, Fraction]:
        ps = [p for p, _ in self.verts]
        return min(ps), max(ps)

    def scaled(self, j: int) -> "_Poly":
        return _Poly([(p / j, f) for p, f in self.verts])

    def _cut(self, c0: Fraction, c1: int, sign: int) -> List[Vert]:
        """The vertices with sign * (phi + c1*P - c0) >= 0, in whole-number arithmetic over
        the vertices' common denominator (`_ints`)."""
        out: List[Vert] = []
        vs = self.verts
        ints, d = self._ints()
        cn, cd = c0.numerator, c0.denominator
        # sign * (phi + c1*P - c0) * d * cd, at each vertex
        side = [((f + c1 * p) * cd - cn * d) * sign for p, f in ints]
        for i, (p, f) in enumerate(vs):
            j = (i + 1) % len(vs)
            s0, s1 = side[i], side[j]
            if s0 >= 0:
                out.append((p, f))
            if (s0 > 0 > s1) or (s0 < 0 < s1):
                (pi, fi), (pj, fj) = ints[i], ints[j]
                den = d * (s0 - s1)
                out.append((Fraction(pi * (s0 - s1) + s0 * (pj - pi), den),
                            Fraction(fi * (s0 - s1) + s0 * (fj - fi), den)))
        dedup: List[Vert] = []
        for v in out:
            if not dedup or dedup[-1] != v:
                dedup.append(v)
        if len(dedup) > 1 and dedup[0] == dedup[-1]:
            dedup.pop()
        return dedup

    def _ints(self) -> Tuple[List[Tuple[int, int]], int]:
        """The vertices as whole numbers over one common denominator, and that denominator."""
        if self._i is None:
            d = 1
            for p, f in self.verts:
                d = math.lcm(d, p.denominator, f.denominator)
            self._i = ([(p.numerator * (d // p.denominator), f.numerator * (d // f.denominator))
                        for p, f in self.verts], d)
        return self._i

    def holds(self, n: int, a: Fraction, b: Fraction) -> bool:
        """Whether a <= phi + n*P <= b at every vertex (the clip would leave it whole), in
        whole-number arithmetic."""
        vs, d = self._ints()
        an, ad, bn, bd = a.numerator, a.denominator, b.numerator, b.denominator
        for p, f in vs:
            v = f + n * p
            if an * d > v * ad or v * bd > bn * d:
                return False
        return True

    def clip(self, n: int, a: Fraction, b: Fraction) -> bool:
        """Keep the (P, phi) with a <= phi + n*P <= b. False, unchanged, when none is left."""
        if self.holds(n, a, b):
            return True
        saved = self.verts
        self.verts = self._cut(a, n, 1)
        self._i = None
        if self.verts:
            self.verts = self._cut(b, n, -1)
        if not self.verts:
            self.verts = saved
            return False
        self.cuts += 1
        self.state = next(_STATES)
        self._f = None
        self._i = None
        return True

    def phi_at(self, p: Fraction) -> Fraction:
        """A phase the region holds at period `p` (inside its P range): its slice's middle."""
        fs: List[Fraction] = []
        vs = self.verts
        for i, (p0, f0) in enumerate(vs):
            p1, f1 = vs[(i + 1) % len(vs)]
            if p0 == p == p1:
                fs += [f0, f1]
            elif p0 != p1 and min(p0, p1) <= p <= max(p0, p1):
                fs.append(f0 + (f1 - f0) * (p - p0) / (p1 - p0))
        return (min(fs) + max(fs)) / 2 if fs else self.verts[0][1]


# -- the lines and their times ----------------------------------------------------------------

_STATES = itertools.count()


@dataclass
class _Pts:
    """Times with their line, as parallel arrays, and each time's nominal interval and eps
    once `_Lines.nominal` and `_Lines.eps` have computed them, and the region state that last
    deferred it (`_Poly.state`, -1 for none; `_feed`); carried by `take` and `join`, so a
    time's are computed once however often it is fed."""
    t: np.ndarray
    line: np.ndarray
    nom: Optional[np.ndarray] = None
    e: Optional[np.ndarray] = None
    deferred_at: Optional[np.ndarray] = None

    @staticmethod
    def empty() -> "_Pts":
        return _Pts(np.zeros(0), np.zeros(0, dtype=np.int16), np.zeros(0), np.zeros(0))

    def take(self, keep) -> "_Pts":
        return _Pts(self.t[keep], self.line[keep],
                    None if self.nom is None else self.nom[keep],
                    None if self.e is None else self.e[keep],
                    None if self.deferred_at is None else self.deferred_at[keep])

    def states(self) -> np.ndarray:
        """The region state that last deferred each time, -1 for none."""
        if self.deferred_at is None:
            return np.full(self.t.size, -1, dtype=np.int64)
        return self.deferred_at

    def join(self, other: "_Pts") -> "_Pts":
        if not other.t.size:
            return self
        if not self.t.size:
            return other
        both = self.nom is not None and other.nom is not None
        either = self.deferred_at is not None or other.deferred_at is not None
        return _Pts(np.concatenate([self.t, other.t]), np.concatenate([self.line, other.line]),
                    np.concatenate([self.nom, other.nom]) if both else None,
                    np.concatenate([self.e, other.e]) if both else None,
                    np.concatenate([self.states(), other.states()]) if either else None)


class _Lines:
    """The sorted times of each line, with their precisions."""

    def __init__(self, times: Mapping[str, np.ndarray], precision: Mapping[str, Precision],
                 levels: Optional[Collection[str]] = None):
        self.names = [k for k, v in times.items() if np.asarray(v).size]
        self.levels = set(self.names if levels is None else levels)
        self.values: List[np.ndarray] = []
        for k in self.names:
            v = np.asarray(times[k])
            if v.size > 1 and bool(np.any(v[1:] < v[:-1])):
                v = np.sort(v)
            self.values.append(v)
        self.prec = [precision[k] for k in self.names]
        self._widths: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        self._distinct: Dict[float, int] = {}
        self._level: Optional[float] = None
        # each line's first `PREFIX_TIMES` times' nominal intervals and eps, once gathered
        self._prefix_ne: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}

    def total(self) -> int:
        return sum(int(v.size) for v in self.values)


    def first(self) -> float:
        return min(float(v[0]) for v in self.values)

    def level_bound(self) -> float:
        """The bound the shortest level is at most: over the lines whose consecutive times
        are changes of one level (`levels`), the least gap between two of them widened by both
        their print's half-widths (`Precision.nominal`) and by four ulps of the larger time for
        the rounding of the values read and of the sum; inf without two such times. The true
        level is under it, or on it when both times sit at the far ends of their intervals; a
        line with two changes at one printed time puts it at one print step."""
        if self._level is None:
            out = math.inf
            for k, v in enumerate(self.values):
                if self.names[k] not in self.levels:
                    continue
                for i in range(0, max(0, v.size - 1), _RCHUNK):
                    c = v[i:i + _RCHUNK + 1].astype(np.float64)
                    e = self.prec[k].nominal(c)
                    a = np.abs(c)
                    wide = (np.diff(c) + e[1:] + e[:-1]
                            + 4 * np.spacing(np.maximum(a[1:], a[:-1])))
                    if wide.size:
                        out = min(out, float(wide.min()))
            self._level = out
        return self._level

    def shown_aliased(self, period: float) -> bool:
        """Whether the times show a grid of `period` aliased: its sample is longer than the
        level bound (`level_bound`)."""
        return period > self.level_bound()

    def distinct(self, period: Optional[float] = None) -> int:
        """How many distinct times the lines hold (a time on several lines counts once), of
        those placed at `period` (each one's interval under it) when given."""
        key = -1.0 if period is None else period
        if key not in self._distinct:
            n = 0
            for chunk in self.after(-math.inf):
                t = chunk.t if period is None else chunk.t[2 * self.nominal(chunk) < period]
                n += int(np.unique(t).size)
            self._distinct[key] = n
        return self._distinct[key]

    def widths(self, k: int) -> Tuple[np.ndarray, np.ndarray]:
        """(the sorted distinct 2*eps of line k's times, how many times have each)."""
        if k not in self._widths:
            acc: Dict[float, int] = {}
            v = self.values[k]
            for i in range(0, v.size, _RCHUNK):
                u, c = np.unique(2 * self.prec[k].nominal(v[i:i + _RCHUNK]), return_counts=True)
                for x, y in zip(u.tolist(), c.tolist()):
                    acc[x] = acc.get(x, 0) + y
            keys = sorted(acc)
            self._widths[k] = (np.array(keys), np.array([acc[x] for x in keys], dtype=np.int64))
        return self._widths[k]

    def placed(self, k: int, period: float) -> int:
        keys, counts = self.widths(k)
        return int(counts[keys < period].sum())

    def log_chance(self, period: float, ties: bool = True) -> float:
        """The log of the chance that a grid of `period` holds every time it places by
        coincidence (`Precision.share` of each, from the table of their widths, with `ties`)."""
        out = 0.0
        for k in range(len(self.names)):
            keys, counts = self.widths(k)
            sel = keys < period
            if sel.any():
                ch = self.prec[k].share(keys[sel], period, period, ties)
                out += float((counts[sel] * np.log(np.maximum(ch, 1e-300))).sum())
        return out

    def chance(self, period: float, period_hi: Optional[float] = None,
               ties: bool = True) -> float:
        """The mean chance that a grid of `period` (or of any period up to `period_hi`) holds
        one of the times it places by coincidence (`Precision.share`, with `ties`)."""
        hi = period if period_hi is None else period_hi
        n = w = 0.0
        for k in range(len(self.names)):
            keys, counts = self.widths(k)
            sel = keys < period
            n += float(counts[sel].sum())
            w += float((counts[sel] * self.prec[k].share(keys[sel], period, hi, ties)).sum())
        return w / n if n else 0.0

    def finest(self) -> float:
        """The narrowest interval width at which some line has `FLOOR` times (a grid needs
        that many placed times on a line to decide it): the bound below which no grid is
        decided. With no such line, the narrowest width of any time."""
        out = []
        for k in range(len(self.names)):
            keys, counts = self.widths(k)
            at = int(np.searchsorted(np.cumsum(counts), FLOOR))
            if at < keys.size:
                out.append(float(keys[at]))
        return min(out) if out else min(float(self.widths(k)[0][0])
                                        for k in range(len(self.names)))

    def widest(self) -> float:
        return max(float(self.widths(k)[0][-1]) for k in range(len(self.names)))

    def gather(self, lo: float, hi: float, lo_open: bool = False) -> _Pts:
        ts, ls, noms, es = [], [], [], []
        for k, v in enumerate(self.values):
            i = int(np.searchsorted(v, lo, side="right" if lo_open else "left"))
            j = int(np.searchsorted(v, hi, side="right"))
            if j > i:
                t = v[i:j].astype(np.float64)
                ts.append(t)
                ls.append(np.full(j - i, k, dtype=np.int16))
                if j <= PREFIX_TIMES:
                    if k not in self._prefix_ne:
                        head = v[:PREFIX_TIMES].astype(np.float64)
                        self._prefix_ne[k] = (self.prec[k].nominal(head),
                                              self.prec[k].eps(head))
                    nom, e = self._prefix_ne[k]
                    noms.append(nom[i:j])
                    es.append(e[i:j])
                else:
                    noms.append(self.prec[k].nominal(t))
                    es.append(self.prec[k].eps(t))
        if not ts:
            return _Pts.empty()
        return _Pts(np.concatenate(ts), np.concatenate(ls), np.concatenate(noms),
                    np.concatenate(es))

    def after(self, cut: float) -> Iterator[_Pts]:
        """The times after `cut`, in time order, about `_RCHUNK` at a time over all the
        lines (each line's next `_RCHUNK` / lines bound a chunk), every line's copy of a time
        in one chunk."""
        at = [int(np.searchsorted(v, cut, side="right")) for v in self.values]
        step = max(1, _RCHUNK // max(1, len(self.values)))
        while True:
            heads = [float(v[min(i + step, v.size) - 1]) for v, i in zip(self.values, at)
                     if i < v.size]
            if not heads:
                return
            hi = min(heads)
            ts, ls = [], []
            for k, v in enumerate(self.values):
                j = int(np.searchsorted(v, hi, side="right"))
                if j > at[k]:
                    ts.append(v[at[k]:j].astype(np.float64))
                    ls.append(np.full(j - at[k], k, dtype=np.int16))
                    at[k] = j
            yield _Pts(np.concatenate(ts), np.concatenate(ls))

    def per_line(self, pts: _Pts, fn) -> np.ndarray:
        out = np.empty(pts.t.size)
        for k in np.unique(pts.line).tolist():
            sel = pts.line == k
            out[sel] = fn(self.prec[k], pts.t[sel])
        return out

    def _intervals(self, pts: _Pts) -> None:
        """Compute and keep each time's nominal interval and eps on `pts`."""
        if pts.nom is None or pts.e is None:
            pts.nom = self.per_line(pts, lambda p, t: p.nominal(t))
            pts.e = self.per_line(pts, lambda p, t: p.eps(t))

    def eps(self, pts: _Pts) -> np.ndarray:
        self._intervals(pts)
        assert pts.e is not None
        return pts.e

    def nominal(self, pts: _Pts) -> np.ndarray:
        self._intervals(pts)
        assert pts.nom is not None
        return pts.nom

    def chances(self, pts: _Pts, p_lo: float, p_hi: float) -> np.ndarray:
        """The chance that a grid of period in [p_lo, p_hi] holds each time by coincidence
        (`Precision.share` of its nominal interval)."""
        w = 2 * self.nominal(pts)
        out = np.empty(pts.t.size)
        for k in np.unique(pts.line).tolist():
            sel = pts.line == k
            out[sel] = self.prec[k].share(w[sel], p_lo, p_hi)
        return out


# -- testing times against a fit ---------------------------------------------------------------

@dataclass
class _Fit:
    poly: _Poly
    held: np.ndarray                    # per line
    missed: _Pts
    m: int = 1                          # the ladder index (seed / m), or M's index times j
    off_seed: int = 0                   # held times on no sample of the seed grid
    off_chance: float = 0.0             # log of the product of their chances

    def p_mid(self) -> float:
        lo, hi = self.poly.p_range()
        return float((lo + hi) / 2)

    def missed_per_line(self) -> np.ndarray:
        return np.bincount(self.missed.line, minlength=self.held.size)


def _feed(fit: _Fit, lines: _Lines, pts: _Pts, seed_m: int = 0) -> _Pts:
    """Test `pts` against the fit's polygon and return the times it cannot yet assign. A
    time is assigned the one n whose range of phi + n*P over the polygon reaches its
    interval: with none it is missed, with two or more it is deferred. A time whose interval
    holds that range is held: by more than the float test's 4 ulp, else by more than the
    double-double error (`_Poly.margins`), else exactly (`_Poly.holds`). The rest narrow the
    polygon, the most violating first (`_ROUNDS` rounds of the most violating per vertex,
    then one by one), and a time that would empty it is missed. Times the grid cannot place are left out.
    With `seed_m`, held times on no multiple of `seed_m` samples (every held time for 1) are
    counted as off the seed grid, with their chances: the times that decide the grid."""
    if not pts.t.size:
        return pts
    period = fit.p_mid()
    eps = lines.eps(pts)
    placed = 2 * lines.nominal(pts) < period
    pts, eps = pts.take(placed), eps[placed]
    # a time the region deferred in its present state is deferred again, untested
    states = pts.states().copy()
    again = states == fit.poly.state
    todo = np.flatnonzero(~again)
    deferred = np.flatnonzero(again)
    rounds = 0
    while todo.size:
        state = fit.poly.state
        pv, fv = fit.poly.floats()
        pc, fc = fit.poly.centre()
        t = pts.t[todo]
        e = eps[todo]
        a, b = t - e, t + e
        n0 = np.rint((t - fc) / pc)
        slack = 4 * np.spacing(np.abs(t) + np.abs(fv).max() + np.abs(n0) * pv.max())
        touch = []
        for d in (-1, 0, 1):
            v = fv[None, :] + (n0 + d)[:, None] * pv[None, :]
            touch.append((v.min(1) <= b + slack) & (v.max(1) >= a - slack))
        count = touch[0].astype(int) + touch[1] + touch[2]
        n = n0 + np.where(touch[1], 0, np.where(touch[0], -1, 1))
        vals = fv[None, :] + n[:, None] * pv[None, :]
        lo, hi = vals.min(1), vals.max(1)
        wide = count > 1
        miss = count == 0
        inside = ~wide & ~miss & (lo >= a + slack) & (hi <= b - slack)
        near = ~wide & ~miss & ~inside & (lo >= a - slack) & (hi <= b + slack)
        if near.any():
            # within the float test's slack: decided in double-double, a clip only when
            # the time's interval may cut the polygon
            m_lo, m_hi = fit.poly.margins(n[near], a[near], b[near])
            bound = _dd_bound(np.abs(t[near]) + float(np.abs(fv).max())
                              + np.abs(n[near]) * float(pv.max()))
            ok = (m_lo > bound) & (m_hi > bound)
            idx = np.flatnonzero(near)
            inside[idx[ok]] = True
            for j in idx[~ok & (m_lo > -bound) & (m_hi > -bound)].tolist():
                # on the boundary to double-double precision: decided exactly
                tj, ej = Fraction(float(t[j])), Fraction(float(e[j]))
                if fit.poly.holds(int(n[j]), tj - ej, tj + ej):
                    inside[j] = True
        deferred = np.concatenate([deferred, todo[wide]])
        states[todo[wide]] = state
        np.add.at(fit.held, pts.line[todo[inside]], 1)
        if seed_m and inside.any():
            off = (np.mod(n[inside], seed_m) != 0) if seed_m > 1 else np.ones(
                int(inside.sum()), dtype=bool)
            if off.any():
                fit.off_seed += int(off.sum())
                sub = pts.take(todo[inside][off])
                fit.off_chance += float(np.log(np.maximum(lines.chances(
                    sub, float(pv.min()), float(pv.max())), 1e-300)).sum())
        if miss.any():
            fit.missed = fit.missed.join(pts.take(todo[miss]))
        r = ~(miss | inside | wide)
        rest = todo[r]
        if not rest.size:
            break
        viol = np.maximum(a[r][:, None] - vals[r], vals[r] - b[r][:, None])
        rounds += 1
        if rounds <= _ROUNDS:
            pick = np.unique(np.argmax(viol, axis=0))
            order = sorted(rest[pick].tolist(), key=lambda x: pts.t[x])
        else:                       # the rest one by one, the most violating first
            pick = np.arange(rest.size)
            order = rest[np.argsort(-viol.max(1), kind="stable")].tolist()
        off_seed, missed = [], []
        for i in order:
            k = int(np.searchsorted(todo, i))
            ni = int(n[k])
            ti, ei = Fraction(float(pts.t[i])), Fraction(float(e[k]))
            if fit.poly.clip(ni, ti - ei, ti + ei):
                fit.held[pts.line[i]] += 1
                if seed_m and (ni % seed_m or seed_m == 1):
                    off_seed.append(i)
            else:
                missed.append(i)
        if off_seed:
            p0, p1 = fit.poly.p_range()
            fit.off_seed += len(off_seed)
            fit.off_chance += float(np.log(np.maximum(lines.chances(
                pts.take(np.array(off_seed)), float(p0), float(p1)), 1e-300)).sum())
        if missed:
            fit.missed = fit.missed.join(pts.take(np.array(missed)))
        todo = np.setdiff1d(rest, rest[pick], assume_unique=True)
    pts.deferred_at = states
    return pts.take(np.sort(deferred))


def _spread(fit: _Fit) -> Tuple[float, float]:
    """The widths of the fit's polygon in period and in phase."""
    pv, fv = fit.poly.floats()
    return float(pv.max() - pv.min()), float(fv.max() - fv.min())


def _narrowed(was: Tuple[float, float], now: Tuple[float, float]) -> bool:
    """Whether the polygon is at most half as wide, in period or in phase, as it was."""
    return 2 * now[0] <= was[0] or 2 * now[1] <= was[1]


def _feed_batches(fit: _Fit, lines: _Lines, pts: _Pts, m: int) -> _Pts:
    """`_feed` `pts` in their order, in batches that double up to `_RCHUNK`; the deferred
    ones are fed again with a batch once the polygon is half as wide as when they were last
    fed (`_narrowed`). Return those still deferred."""
    pending, i, size = _Pts.empty(), 0, 1
    fed = _spread(fit)
    while i < pts.t.size:
        batch = pts.take(slice(i, i + size))
        if pending.t.size and _narrowed(fed, _spread(fit)):
            fed = _spread(fit)
            pending = _feed(fit, lines, pending.join(batch), m)
        else:
            pending = pending.join(_feed(fit, lines, batch, m))
        i += size
        size = min(2 * size, _RCHUNK)
    return pending


def _feed_near(fit: _Fit, lines: _Lines, pts: _Pts, anchor: float, m: int) -> _Pts:
    """`_feed_batches` the times nearest `anchor` first, then the deferred ones again, nearest
    first, while that assigns any and the region changed while they were fed (a time is
    deferred again by the region that deferred it); return those still deferred."""
    near = np.argsort(np.abs(pts.t - anchor), kind="stable")
    cuts = fit.poly.cuts
    pending = _feed_batches(fit, lines, pts.take(near), m)
    while pending.t.size and fit.poly.cuts != cuts:
        cuts = fit.poly.cuts
        near = np.argsort(np.abs(pending.t - anchor), kind="stable")
        left = _feed_batches(fit, lines, pending.take(near), m)
        if left.t.size == pending.t.size:
            break
        pending = left
    return pending


def _fit_from(lines: _Lines, anchor: float, a_eps: float, g_lo: float, g_hi: float, m: int,
              hi_t: float, early: bool = True, strict: bool = False) -> _Fit:
    """The fit of period [g_lo, g_hi] / m anchored at `anchor`, over the times up to `hi_t`,
    fed outward from the anchor in doubling windows, nearest first, so the polygon narrows
    before far times; a time still deferred at the end is missed (the grid does not place
    it on one sample). With `early`, the fit stops at the first window after which it misses
    most of a line with `_STAGE` placed times; with `strict`, when it misses or defers more
    than `DAMAGE_SHARE` of the times it has placed and more than `FLOOR`, and a stuck fit is not
    branched (`_branch`). A fit that misses times is fitted again with
    those fed first, after the anchor (an off time fed early narrows the polygon away from the
    times after it); the fit missing fewer is kept."""
    fit, done = _fit_pass(lines, anchor, a_eps, g_lo, g_hi, m, hi_t, early, strict,
                          _Pts.empty())
    if done and fit.missed.t.size:
        again, done = _fit_pass(lines, anchor, a_eps, g_lo, g_hi, m, hi_t, early, strict,
                                fit.missed)
        if done and again.missed.t.size < fit.missed.t.size:
            return again
    return fit


def _drop(pts: _Pts, gone: _Pts) -> _Pts:
    """`pts` without the times of `gone` (the same value on the same line)."""
    if not gone.t.size or not pts.t.size:
        return pts
    keep = np.ones(pts.t.size, dtype=bool)
    for k in np.unique(gone.line).tolist():
        sel = pts.line == k
        keep[sel] = ~np.isin(pts.t[sel], gone.t[gone.line == k])
    return pts.take(keep)


def _fit_pass(lines: _Lines, anchor: float, a_eps: float, g_lo: float, g_hi: float, m: int,
              hi_t: float, early: bool, strict: bool, lead: _Pts) -> Tuple[_Fit, bool]:
    """One pass of `_fit_from`, feeding the times of `lead` right after the anchor's; with
    whether it ran to the end (not rejected early)."""
    fit = _Fit(_Poly.box(Fraction(g_lo) / m, Fraction(g_hi) / m,
                         Fraction(anchor) - Fraction(a_eps), Fraction(anchor) + Fraction(a_eps)),
               np.zeros(len(lines.names), dtype=np.int64), _Pts.empty(), m)
    first = lines.first()
    reach = 4 * g_hi
    done_lo = done_hi = anchor
    at = lines.gather(anchor, anchor)
    lead = _drop(lead, at)
    pending = _feed(fit, lines, at, m)
    if lead.t.size:
        pending = _feed_near(fit, lines, pending.join(lead), anchor, m)
    done = True
    while done_lo > first or done_hi < hi_t:
        lo, hi = max(first, anchor - reach), min(hi_t, anchor + reach)
        left = lines.gather(lo, done_lo) if lo < done_lo else _Pts.empty()
        if left.t.size:
            left = left.take(left.t < done_lo)
        right = lines.gather(done_hi, hi, lo_open=True) if hi > done_hi else _Pts.empty()
        pending = _feed_near(fit, lines, pending.join(_drop(left.join(right), lead)), anchor, m)
        done_lo, done_hi = lo, hi
        reach *= 2
        seen = fit.held + fit.missed_per_line()
        missed = int(fit.missed.t.size) + int(pending.t.size)
        if early and (bool(np.any((seen >= _STAGE) & (2 * fit.held <= seen))) or strict and (
                missed > FLOOR and missed > DAMAGE_SHARE * (int(seen.sum()) + pending.t.size))):
            done = False            # it misses most of a line: rejected
            break
    else:
        if pending.t.size and not strict and int(fit.held.sum()) <= 2 * len(lines.names):
            fit, pending = _branch(fit, lines, pending, anchor, m, [_BRANCHES])
    fit.missed = fit.missed.join(pending)
    return fit, done


def _touching(fit: _Fit, lines: _Lines, one: _Pts) -> List[int]:
    """The n whose range of phi + n*P over the fit's polygon reaches the interval of the one
    time in `one`."""
    pv, fv = fit.poly.floats()
    t, e = float(one.t[0]), float(lines.eps(one)[0])
    slack = 4 * np.spacing(abs(t) + float(np.abs(fv).max()))
    lo = math.floor((t - e - float(fv.max()) - slack) / float(pv.max())) - 1
    hi = math.ceil((t + e - float(fv.min()) + slack) / float(pv.min())) + 1
    out = []
    for n in range(min(lo, hi), max(lo, hi) + 1):
        v = fv + n * pv
        if float(v.min()) <= t + e + slack and float(v.max()) >= t - e - slack:
            out.append(n)
    return out


def _branch(fit: _Fit, lines: _Lines, pending: _Pts, anchor: float, m: int,
            budget: List[int]) -> Tuple[_Fit, _Pts]:
    """The fit when every time but its anchor's is left deferred (`pending`, each reaching two
    or more n: the seed's period is too loose for the times' intervals): for the deferred time
    nearest `anchor`, each n it reaches is tried in
    a copy of the fit, the `_BRANCH_TIMES` deferred times nearest `anchor` are fed again, and a
    copy still stuck (they outnumber the times it holds) branches again; the copy holding the
    most times (then missing the fewest) is kept, fed the other deferred times, with the times
    it still defers. `budget` counts the copies tried, shared over the branches."""
    if not pending.t.size or budget[0] <= 0:
        return fit, pending
    order = np.argsort(np.abs(pending.t - anchor), kind="stable")
    one = pending.take(order[:1])
    rest = pending.take(order[1:1 + _BRANCH_TIMES])
    far = pending.take(order[1 + _BRANCH_TIMES:])
    ti, ei = Fraction(float(one.t[0])), Fraction(float(lines.eps(one)[0]))
    best: Optional[Tuple[Tuple[int, int], _Fit, _Pts]] = None
    for n in _touching(fit, lines, one):
        if budget[0] <= 0:
            break
        budget[0] -= 1
        sub = _Fit(_Poly(list(fit.poly.verts)), fit.held.copy(), fit.missed, fit.m,
                   fit.off_seed, fit.off_chance)
        if not sub.poly.clip(n, ti - ei, ti + ei):
            continue
        sub.held[int(one.line[0])] += 1
        if m and (n % m or m == 1):
            p0, p1 = sub.poly.p_range()
            sub.off_seed += 1
            sub.off_chance += float(np.log(max(1e-300, float(lines.chances(
                one, float(p0), float(p1))[0]))))
        left = _feed_near(sub, lines, rest, anchor, m)
        if left.t.size > int(sub.held.sum()):
            sub, left = _branch(sub, lines, left, anchor, m, budget)   # still stuck
        score = (int(sub.held.sum()), -int(sub.missed.t.size) - int(left.t.size))
        if best is None or score > best[0]:
            best = (score, sub, left)
    if best is None:
        return fit, pending
    sub, left = best[1], best[2]
    if far.t.size:
        left = _feed_near(sub, lines, left.join(far), anchor, m)
    return sub, left


def _tail(hits: int, n: int, p: float) -> float:
    """log of the Chernoff bound on P(Binomial(n, p) >= hits); 0 when hits <= n*p."""
    if n <= 0 or hits <= n * p:
        return 0.0
    if p <= 0:
        return -math.inf
    q = hits / n
    kl = q * math.log(q / p) + ((1 - q) * math.log((1 - q) / (1 - p)) if q < 1 else 0.0)
    return -n * kl


def _binom_tail(hits: int, n: int, p: float) -> float:
    """log P(Binomial(n, p) >= hits), exact: 0 when hits <= n*p, else the sum of the terms
    from `hits` up, which fall from there on."""
    if hits <= n * p:
        return 0.0
    if hits > n:
        return -math.inf
    lp, lq = math.log(p), math.log1p(-p)
    log_c = math.lgamma(n + 1) - math.lgamma(hits + 1) - math.lgamma(n - hits + 1)
    first = log_c + hits * lp + (n - hits) * lq
    total, term = 1.0, 1.0
    for k in range(hits, n):
        term *= (n - k) * p / ((k + 1) * (1 - p))
        total += term
        if term < 1e-17 * total:
            break
    return first + math.log(total)


def _holds_most(held: np.ndarray, missed: np.ndarray, chance: float) -> bool:
    """Whether a grid holds more than half the placed times of every line with `FLOOR` of
    them, and more of them all than either half (a grid half as fine holds about half the
    times of a finer one) or its own `chance` of holding a time would give (`EVIDENCE`)."""
    seen = held + missed
    deciding = seen >= FLOOR
    if not deciding.any() or not bool(np.all(~deciding | (2 * held > seen))):
        return False
    return _tail(int(held[deciding].sum()), int(seen[deciding].sum()),
                 max(0.5, chance)) < _LOG_EVIDENCE


def _evidenced(fit: _Fit) -> bool:
    """R5 for a ladder grid: m times the chance that the times the seed grid misses are held
    is below `EVIDENCE` (m = 1: every held time decides)."""
    if fit.off_seed == 0 and fit.m > 1:
        return True
    return math.log(fit.m) + fit.off_chance < _LOG_EVIDENCE


def _refine(fit: _Fit, lines: _Lines, every: bool, evidence: bool = True) -> List[_Fit]:
    """The fits of the grids M/j (j from 2 to `LADDER`) that hold the fit's missed times:
    every one of them (`every`), else enough that it holds most of every line
    (`_holds_most`); in both, `j` times the chance that it holds the times it newly holds is
    below `EVIDENCE` (unless not `evidence`: then each place of every missed time). Without `every`, the coarsest such grid; with it, the coarsest and each
    later one no earlier j divides (they are alternatives), at most `NAMED` + 1 of them. The
    j are screened on the first misses, with `every` on one miss of each distinct place of
    them all (found once), then checked on all; the distinct places of the placed misses are
    found once for each set of them."""
    m = fit.missed
    found: List[_Fit] = []
    if not m.t.size:
        return found
    eps = lines.eps(m)
    nom = lines.nominal(m)
    pv, fv = fit.poly.floats()
    pc, fc = fit.poly.centre()
    width = float(np.ptp(fv)) + float(np.ptp(pv)) * float(np.abs((m.t - fc) / pc).max())
    frac = (m.t - fc) / pc
    finest = lines.finest()
    screen = np.arange(min(m.t.size, _SAMPLE))
    shift = lines.widest() if every else 0.0
    js: List[int] = []
    places: Dict[int, _Pts] = {}         # `_distinct` of the placed misses, by their count
    reps: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]] = None   # of every miss

    def distinct(held: np.ndarray) -> _Pts:
        if not bool((held == placed).all()):
            return _distinct(lines, m.take(held), fit)
        n = int(placed.sum())        # the placed misses shrink as j grows: their count is them
        if n not in places:
            places[n] = _distinct(lines, m.take(placed), fit)
        return places[n]

    def evidenced(held: np.ndarray, j: int) -> bool:
        return _chance_of(lines, distinct(held), fit, j)

    for j in range(2, LADDER + 1):
        if every and len(found) > NAMED:
            break                        # past the alternatives a guess note names
        period = pc / j
        if period <= finest:
            break                        # no finer grid places a time
        if any(j % i == 0 for i in js):
            continue
        xs = frac[screen] * j
        s_dist = np.abs(xs - np.rint(xs)) * period
        s_placed = 2 * nom[screen] < period
        s_held = s_placed & (s_dist <= eps[screen] + width + shift)
        if not s_held.any() or (every and not bool(s_held[s_placed].all())):
            continue
        if every and m.t.size > _RCHECK:
            # every time must be held, at M's phase or another: decided on the first
            # `_RCHECK` misses before all of them
            sp = 2 * nom[:_RCHECK] < period
            xc = frac[:_RCHECK] * j
            dc = np.abs(xc - np.rint(xc)) * period
            if not bool((dc <= eps[:_RCHECK] + width)[sp].all()) and not (
                    2 * shift > period / 2
                    and bool((dc <= eps[:_RCHECK] + width + shift)[sp].all())):
                continue
            # and on one miss of each distinct place of theirs: a grid that cannot hold one
            # cannot hold them all
            if reps is None:
                one = _distinct(lines, m, fit)
                reps = ((one.t - fc) / pc, lines.eps(one), lines.nominal(one))
            rf, re_, rn = reps
            rp = 2 * rn < period
            xr = rf * j
            dr = np.abs(xr - np.rint(xr)) * period
            if not bool((dr <= re_ + width)[rp].all()) and not (
                    2 * shift > period / 2 and bool((dr <= re_ + width + shift)[rp].all())):
                continue
        placed = 2 * nom < period
        x = frac * j
        dist = np.abs(x - np.rint(x)) * period
        held = placed & (dist <= eps + width)
        if every and not bool(held[placed].all()):
            # the grid M/j at another phase: M's times allow one only when their intervals
            # wrap a quarter of its period
            wide = placed & (dist <= eps + width + shift)
            if 2 * shift > period / 2 and bool(wide[placed].all()) and placed.any() and \
                    (not evidence or evidenced(placed, j)):
                new = _refit(fit, lines, j, shift)
                if not new.missed.t.size:
                    found.append(new)
                    js.append(j)
            continue
        hits = fit.held + np.bincount(m.line[held], minlength=fit.held.size)
        rest = np.bincount(m.line[placed & ~held], minlength=hits.size)
        if not every and not _holds_most(hits, rest, lines.chance(period)):
            continue
        if not (evidenced(held, j) if evidence else bool(placed.all())):
            continue
        if every and held.sum() > _RCHECK:
            # every time must be held: a grid that cannot hold one miss of each distinct
            # place of theirs cannot hold them all
            trial = _Fit(fit.poly.scaled(j), fit.held.copy(), _Pts.empty(), fit.m * j)
            if _feed(trial, lines, distinct(held)).t.size or (
                    trial.missed.t.size):
                continue
        new = _Fit(fit.poly.scaled(j), fit.held.copy(), _Pts.empty(), fit.m * j)
        left = _feed(new, lines, m.take(held))
        new.missed = new.missed.join(m.take(~held & placed)).join(left)
        if every and new.missed.t.size:
            continue
        if not every and not _holds_most(new.held, new.missed_per_line(), lines.chance(period)):
            continue
        found.append(new)
        js.append(j)
        if not every:
            break
    return found


def _chance_of(lines: _Lines, pts: _Pts, fit: _Fit, j: int) -> bool:
    """R5 for M/j: j times the chance that it holds the missed times it holds, one chance for
    each distinct place of theirs between two samples of M (`pts`: times at one place are one
    coincidence, `_distinct`), is below `EVIDENCE`."""
    p0, p1 = fit.poly.p_range()
    ch = lines.chances(pts, float(p0) / j, float(p1) / j)
    return math.log(j) + float(np.log(np.maximum(ch, 1e-300)).sum()) < _LOG_EVIDENCE


def _distinct(lines: _Lines, pts: _Pts, fit: _Fit) -> _Pts:
    """One time of `pts` for each distinct place between two samples of the fit's grid
    (`_places`)."""
    pc, fc = fit.poly.centre()
    return _places(lines, pts, pc, fc, float(np.ptp(fit.poly.floats()[1])))


def _places(lines: _Lines, pts: _Pts, period: float, phase: float, spread: float = 0.0
            ) -> _Pts:
    """One time of `pts` for each distinct place between two samples of the grid of `period`
    and `phase`: the times sorted by their place (a fraction of the period), a new place
    starting where the gap to the one before is wider than both their intervals (each its
    eps and `spread`)."""
    if pts.t.size < 2:
        return pts
    r = np.mod((pts.t - phase) / period, 1.0)
    w = (lines.eps(pts) + spread) / period
    order = np.argsort(r, kind="stable")
    rs, ws = r[order], w[order]
    new = np.ones(rs.size, dtype=bool)
    new[1:] = np.diff(rs) > ws[1:] + ws[:-1]
    if 1.0 - rs[-1] + rs[0] <= ws[-1] + ws[0]:
        new[0] = False                  # the last place wraps round to the first
    return pts.take(order[new]) if new.any() else pts.take(order[:1])


def _given_log_chance(lines: _Lines, unit: Fraction, x: int, y: int) -> float:
    """The log of the chance that the grid of rate `x` holds the times by coincidence when
    they are samples of the grid of rate `y`: the samples n of y fall on y' = y / gcd(x, y)
    places of x (n * x / y modulo 1 takes the value of n modulo y'), of which x holds h, at
    least the places the times take and the share of y' its mean chance of holding a time
    gives (`_Lines.chance`, which counts a time held at the end of its interval only when x
    holds one so, `_ties`); each placed time lands on one of those h by chance h / y'."""
    py = float(1 / (y * unit))
    fy = _fixed_phase(lines, py)
    yp = y // math.gcd(x, y)
    seen: set = set()
    for chunk in lines.after(-math.inf):
        n = np.rint((chunk.t - fy) / py).astype(np.int64)
        seen.update(np.unique(np.mod(n, yp)).tolist())
        if len(seen) >= yp:
            return 0.0
    px = float(1 / (x * unit))
    ties = _ties(lines, Fraction(x), unit) > 0
    h = min(yp, max(len(seen), math.ceil(yp * lines.chance(px, ties=ties))))
    placed = sum(lines.placed(k, px) for k in range(len(lines.names)))
    return placed * math.log(h / yp)


def _prefers(lines: _Lines, unit: Fraction, read: int, other: int) -> bool:
    """Whether the times decide for the grid of `read` over that of `other`, both holding
    every time: `read` holds them on evidence when they are samples of `other`
    (`_given_log_chance`), and `other` does not when they are samples of `read`."""
    return (_given_log_chance(lines, unit, read, other) < _LOG_EVIDENCE
            and _given_log_chance(lines, unit, other, read) >= _LOG_EVIDENCE)


def _refit(fit: _Fit, lines: _Lines, j: int, shift: float) -> _Fit:
    """The fit of M/j over every time at another phase: the one most of the first times'
    intervals hold at its period (`_fixed_phase`), free to move half of `shift`."""
    p0, p1 = fit.poly.p_range()
    fc = Fraction(_fixed_phase(lines, float((p0 + p1) / (2 * j))))
    half = Fraction(shift) / 2
    new = _Fit(_Poly.box(p0 / j, p1 / j, fc - half, fc + half),
               np.zeros(fit.held.size, dtype=np.int64), _Pts.empty(), fit.m * j)
    lo, hi = float(fc - 8 * p1), float(fc + 8 * p1)
    pending = _feed_near(new, lines, lines.gather(lo, hi), float(fc), 0)
    for chunk in lines.after(-math.inf):
        chunk = chunk.take((chunk.t < lo) | (chunk.t > hi))
        pending = _feed(new, lines, pending.join(chunk))
    new.missed = new.missed.join(_feed(new, lines, pending))
    return new


# -- seeds and the ladder ---------------------------------------------------------------------

Seed = Tuple[float, float, float, float]          # (g_lo, g_hi, anchor, anchor eps)


def _prefix(lines: _Lines) -> Tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """(the `PREFIX_TIMES` smallest times of every line, with every time equal to the cutoff, in
    time order; each one's line; its eps; the cutoff)."""
    heads = [v[:PREFIX_TIMES].astype(np.float64) for v in lines.values]
    allt = np.sort(np.concatenate(heads))
    cut = float(allt[min(allt.size, PREFIX_TIMES) - 1])
    ts, ls, es = [], [], []
    for k, v in enumerate(heads):
        v = v[v <= cut]
        ts.append(v)
        ls.append(np.full(v.size, k, dtype=np.int16))
        es.append(lines.prec[k].eps(v))
    t = np.concatenate(ts)
    order = np.argsort(t, kind="stable")
    return t[order], np.concatenate(ls)[order], np.concatenate(es)[order], cut


def _seeds(t: np.ndarray, ln: np.ndarray, e: np.ndarray) -> List[List[Seed]]:
    """Groups of seeds from the spacings within each line (so a run of a line's strays,
    which move together, keeps its spacings): first the modal spacing (spacings above 2*eps,
    in bins 2*eps wide, a tie going to the smaller), anchored at five of its occurrences
    spread over the prefix so a run of strays cannot set the phase of every one; then each
    spacing in time order, at most 2*floor(`DAMAGE_SHARE` * min(n, `_SEED_TIMES`)) + 1 of
    them (k off times touch at most 2k spacings)."""
    ss, ses, ats, aes = [], [], [], []
    for k in np.unique(ln).tolist():
        tk, ek = t[ln == k], e[ln == k]
        if tk.size < 2:
            continue
        ss.append(np.diff(tk))
        ses.append(2 * np.maximum(ek[1:], ek[:-1]))
        ats.append(tk[:-1])
        aes.append(ek[:-1])
    if not ss:
        return []
    order = np.argsort(np.concatenate(ats), kind="stable")
    s, se = np.concatenate(ss)[order], np.concatenate(ses)[order]
    at, ae = np.concatenate(ats)[order], np.concatenate(aes)[order]
    ok = s > se
    out: List[List[Seed]] = []
    if ok.any():
        w = float(se[ok].max()) or float(np.spacing(s[ok].max()))
        q = np.rint(s[ok] / w).astype(np.int64)
        vals, counts = np.unique(q, return_counts=True)
        if counts.max() > 1:
            mode = int(vals[np.argmax(counts)])
            idx = np.flatnonzero(ok)[q == mode]
            g_lo = float((s[idx] - se[idx]).min())
            g_hi = float((s[idx] + se[idx]).max())
            pick = sorted({int(idx[int(f * (idx.size - 1))]) for f in (0, .25, .5, .75, 1)})
            out.append([(g_lo, g_hi, float(at[i]), float(ae[i])) for i in pick])
    tries = 2 * int(DAMAGE_SHARE * min(t.size, _SEED_TIMES)) + 1
    for i in np.flatnonzero(ok)[:tries].tolist():
        out.append([(float(s[i] - se[i]), float(s[i] + se[i]), float(at[i]), float(ae[i]))])
    return out


def _screen(t: np.ndarray, ln: np.ndarray, e: np.ndarray, seed: Seed, m_max: int
            ) -> np.ndarray:
    """The m (1..`m_max`) whose grid seed/m holds more than half of the screening times it
    decides (placed, and within a quarter period at the seed's spread), and more than
    halfway from its chance of holding them (their tolerance's share of a period) to all, on every line that has 8 of them: a vectorised screen before the exact fit. The screening times are the nearest to
    the anchor and the nearest the seed grid itself misses, which decide every m > 1."""
    g_lo, g_hi, anchor, a_eps = seed
    gc, dg = (g_lo + g_hi) / 2, (g_hi - g_lo) / 2
    d_all = t - anchor
    n1 = np.rint(d_all / gc)
    tol1 = e + a_eps + np.abs(n1) * dg
    off = np.flatnonzero((np.abs(d_all - n1 * gc) > tol1) & (tol1 < gc / 2))
    off = off[np.argsort(np.abs(d_all[off]), kind="stable")[:_SAMPLE]]
    i = int(np.searchsorted(t, anchor))
    near = np.arange(max(0, i - _SAMPLE), min(t.size, i + _SAMPLE + 1))
    pick = np.union1d(near, off)
    d, es, lp = d_all[pick], e[pick], ln[pick]
    keep = []
    for m0 in range(1, m_max + 1, 1024):
        ms = np.arange(m0, min(m_max, m0 + 1023) + 1, dtype=np.float64)[:, None]
        period = gc / ms
        n = np.rint(d[None, :] / period)
        resid = np.abs(d[None, :] - n * period)
        tol = es[None, :] + a_eps + np.abs(n) * dg / ms
        decisive = (2 * es[None, :] < period) & (tol < period / 4)
        held = decisive & (resid <= tol * (1 + 1e-9))
        chance = 2 * tol / period
        ok = np.ones(ms.shape[0], dtype=bool)
        for k in np.unique(lp).tolist():
            sel = lp == k
            nd, nh = decisive[:, sel].sum(1), held[:, sel].sum(1)
            mean = np.where(decisive[:, sel], chance[:, sel], 0).sum(1) / np.maximum(nd, 1)
            ok &= (nd < min(8, max(FLOOR, int(sel.sum())))) | (
                (2 * nh > nd) & (2 * nh > nd * (1 + mean)))
        keep.append(ms[:, 0][ok].astype(np.int64))
    return np.concatenate(keep) if keep else np.zeros(0, dtype=np.int64)


def _tied(t: np.ndarray, e: np.ndarray, fit: _Fit) -> bool:
    """Whether the fit's grid holds most of the times `t` (with their eps `e`) it places only
    at the end of their interval (within 4 ulp of it): by a tie."""
    pc, fc = fit.poly.centre()
    r = (t - fc) / pc
    d = np.abs(r - np.rint(r)) * pc
    slack = 4 * np.spacing(np.abs(t) + pc)
    placed = 2 * e < pc
    tie = placed & (d <= e + slack) & (d >= e - 2 * slack)
    return 2 * int(tie.sum()) > int(placed.sum())


def _could_decide(lines: _Lines, miss: _Pts, period: float, m: int) -> bool:
    """Whether a grid of `period`, the seed's m-th, could pass R5 if it held every time the
    seed grid misses (`miss`, the times that decide it)."""
    placed = miss.take(2 * lines.nominal(miss) < period)
    if not placed.t.size:
        return False
    ch = lines.chances(placed, period, period)
    return math.log(m) + float(np.log(np.maximum(ch, 1e-300)).sum()) < _LOG_EVIDENCE


def _ladder(lines: _Lines, group: List[Seed], t: np.ndarray, ln: np.ndarray, e: np.ndarray,
            cut: float, budget: List[int]) -> Iterator[_Fit]:
    """The fits, over the prefix, of the grids seed/m that hold most of the times
    (`_holds_most`) on evidence (`_evidenced`), coarsest first: the first is M0, and each later
    one is no multiple of an earlier m (a finer grid is a refinement, `_refine`). The caller
    takes the first whose carried fit has an outcome; a fit after the first is `strict` (it
    must hold all but the damage share to give one). An m is tried only
    while some time's interval is under half the period (a grid holding every time by chance
    half the time or more is no M; a time it cannot place is neither for nor against it) and
    while it could pass R5 (`_could_decide`), and is fitted at each anchor of the group until
    one holds, an anchor the grid
    cannot place (its interval half a period or more, fixing no phase) only when the group
    has no anchor it places. The fits are bounded: `budget` counts
    those left to the search, shared over the seed groups, and after the first grid found at
    most `_BACKTRACK` more are tried. A fit on a period whose grid holds every placed time by
    chance (`_Lines.chance` 1, such as a period of b + 1 print steps over b) and holds most of
    them only by a tie (`_tied`) decides nothing, and the periods longer than it are fitted
    again (the shorter side holds such a period for every larger b, up to one print step): a
    fit there that narrows clear of both ends, not by ties, is a grid of its own."""
    finest = lines.finest()
    g_hi = max(s[1] for s in group)
    m_max = int(min(LADDER, g_hi / (2 * finest))) if finest > 0 else LADDER
    found: List[int] = []
    group = [s for s in group if s[0] > 0]
    # each anchor's seed grid: the times it misses decide every m > 1, and when it holds
    # most of the times its fitted period screens the ladder
    off, screens = [], []
    for g_lo, g_hi_s, anchor, a_eps in group:
        f1 = _fit_from(lines, anchor, a_eps, g_lo, g_hi_s, 1, cut, early=False)
        off.append(f1.missed)
        seed = (g_lo, g_hi_s, anchor, a_eps)
        if int(f1.held.sum()) > f1.missed.t.size:
            p0, p1 = f1.poly.p_range()
            seed = (float(p0), float(p1), anchor, a_eps)
        screens.append(_screen(t, ln, e, seed, m_max))
    cands = sorted(set(np.concatenate(screens).tolist()) if screens else [])
    after = _BACKTRACK
    i = 0
    while i < len(cands):
        m = cands[i]
        i += 1
        if any(m % f == 0 for f in found):
            continue                # a refinement of a grid found: `_refine` decides it
        placed = [2 * s[3] < s[0] / m for s in group]
        for (g_lo, g_hi_s, anchor, a_eps), miss, at in zip(group, off, placed):
            if not at and any(placed):
                continue
            if m > 1 and not _could_decide(lines, miss, (g_lo + g_hi_s) / 2 / m, m):
                continue
            if budget[0] <= 0 or after <= 0:
                return
            budget[0] -= 1
            if found:
                after -= 1
            fit = _fit_from(lines, anchor, a_eps, g_lo, g_hi_s, m, cut, strict=bool(found))
            fits = [fit]
            p_c = fit.p_mid()
            if lines.chance(p_c) >= 1 and g_lo < p_c * m < g_hi_s and _tied(t, e, fit):
                # the fit sits on a period whose grid holds every printed time by chance, and
                # holds most at the end of their interval: it decides nothing, so fit the
                # longer periods beside it
                for lo, hi in ((p_c * m * (1 + 1e-9), g_hi_s),):
                    if budget[0] > 0:
                        budget[0] -= 1
                        side = _fit_from(lines, anchor, a_eps, lo, hi, m, cut,
                                         strict=bool(found))
                        p0, p1 = side.poly.p_range()
                        if Fraction(lo) / m < p0 and p1 < Fraction(hi) / m and not _tied(
                                t, e, side):
                            fits.append(side)   # clear of that period, not by ties: a grid
            got = [f for f in fits if _holds_most(f.held, f.missed_per_line(),
                                                  lines.chance(f.p_mid())) and _evidenced(f)]
            if got:
                found.append(m)
                yield got[0]
                break


def _extend(fit: _Fit, lines: _Lines, cut: float) -> Optional[_Fit]:
    """The fit carried over every time after the prefix, revised to M/j when it comes to
    miss most of a line (`_refine`); None when no revision holds most of every line."""
    pending = _Pts.empty()
    for chunk in lines.after(cut):
        pending = _feed(fit, lines, pending.join(chunk))
        if fit.missed.t.size and not _holds_most(fit.held, fit.missed_per_line(),
                                                  lines.chance(fit.p_mid())):
            got = _refine(fit, lines, every=False)
            if not got:
                return None
            fit = got[0]
    fit.missed = fit.missed.join(_feed(fit, lines, pending))
    return fit


# -- the pick ------------------------------------------------------------------------------

def _zeros(x: int) -> int:
    z = 0
    while x and x % 10 == 0:
        x //= 10
        z += 1
    return z


def _digits(x: int) -> int:
    """The significant digits of the whole rate `x`: its digits without the trailing zeros."""
    return len(str(x).rstrip("0"))


def _roundest(a: Fraction, b: Fraction) -> Optional[int]:
    """The whole number in [a, b] with the most trailing zeros, a tie nearest the middle."""
    lo, hi = math.ceil(a), math.floor(b)
    if lo > hi:
        return None
    mid = (a + b) / 2
    for z in range(16, -1, -1):
        step = 10 ** z
        c0, c1 = -(-lo // step), hi // step
        if c0 <= c1:
            near = int(mid // step)
            return min((c * step for c in {c0, c1, max(c0, min(c1, near)),
                                            max(c0, min(c1, near + 1))}),
                       key=lambda r: (abs(r - mid), r))
    return None


def _significant(lo: Fraction, hi: Fraction) -> Optional[int]:
    """The roundest whole rate in [lo, hi] when its roundness is no coincidence: the
    interval is narrower than `ROUND_CHANCE` of its power of ten."""
    w = _roundest(lo, hi)
    return w if w is not None and hi - lo < ROUND_CHANCE * 10 ** _zeros(w) else None


def pick(lo_hz: Fraction, hi_hz: Fraction
         ) -> Tuple[Optional[int], int, Tuple[int, ...], bool]:
    """(rate, k, candidates, sure) for a grid whose exact rates are [lo_hz, hi_hz]: for the
    first k from 1 (k*hi_hz <= `MAX_RATE_HZ`, k <= `LADDER`) whose k*[lo, hi] holds a standard
    rate or a significant round one (`_significant`), the coarsest standard rate there, else
    the round one; else the k = 1 interval's roundest whole rate; else None (no whole rate).
    `candidates` are every standard and significant round rate of the chosen interval, with
    each standard rate a finer k reaches: at the chosen k when it is a whole rate there, else
    the standard rate itself. A rate read at k > 1 by its roundness alone is not `sure` when it
    has no trailing zero (no round rate), or when the k = 1 interval's roundest whole rate is
    about as round (at most one significant digit more, `_digits`): that rate is a candidate
    too, and the times do not tell the two apart."""
    k_max = int(min(LADDER, MAX_RATE_HZ // float(max(hi_hz, Fraction(1)))))
    std_k = None
    for r in STANDARD_RATES_HZ:
        k = math.ceil(r / hi_hz)
        if 1 <= k <= k_max and k * lo_hz <= r and (std_k is None or k < std_k):
            std_k = k
    k_end = std_k or k_max
    width = hi_hz - lo_hz
    k = 1
    while k <= k_end:
        z = max(0, math.floor(math.log10(max(float(2 * k * width), 1e-300))) + 1)
        a, b = k * lo_hz, k * hi_hz
        if z <= 16 and math.floor(b / 10 ** z) * 10 ** z >= a and k < k_end:
            w = _significant(a, b)
            if w is not None:
                # a standard rate a finer k reaches is also a rate of this grid: at this k
                # when it is whole there, else itself, at its own k
                std = ({r * k // std_k if r * k % std_k == 0 else r for r in STANDARD_RATES_HZ
                        if std_k * lo_hz <= r <= std_k * hi_hz}
                       if std_k is not None else set())
                w1 = _roundest(lo_hz, hi_hz) if k > 1 else None
                alike = {w1} if w1 is not None and _digits(w1) <= _digits(w) + 1 else set()
                sure = k == 1 or not alike and _zeros(w) > 0
                return w, k, tuple(sorted({w} | std | alike, reverse=True)), sure
        elif z > 16:
            break
        k += 1 if k < 64 else max(1, k // 64)
    if std_k is not None:
        a, b = std_k * lo_hz, std_k * hi_hz
        stds = [r for r in STANDARD_RATES_HZ if a <= r <= b]
        whole = [r // std_k for r in stds if r % std_k == 0]
        if whole:
            # the grid's own rate is a whole divisor of a standard rate: the coarsest grid
            # holding every time is read at it
            return max(whole), 1, tuple(sorted(set(whole), reverse=True)), True
        w = _significant(a, b)
        cands = tuple(sorted(set(stds) | ({w} if w is not None else set()), reverse=True))
        return max(stds), std_k, cands, True
    w = _roundest(lo_hz, hi_hz)
    return w, 1, ((w,) if w is not None else ()), True


def _name(lo_hz: Fraction, hi_hz: Fraction) -> int:
    """The rate a note names for a grid whose exact rates are [lo_hz, hi_hz]: the rate `pick`
    reads for it (a standard or significant round rate of the grid or of a finer one whose
    samples it falls on), else the nearest whole rate."""
    rate = pick(lo_hz, hi_hz)[0]
    return rate if rate is not None else round(lo_hz)


def _of_standard(rate: int) -> bool:
    """Whether a standard rate is a whole multiple of `rate`: a note naming `rate` names that
    standard rate as one of its whole multiples."""
    return any(s % rate == 0 for s in STANDARD_RATES_HZ)


def _outside(rate: int) -> bool:
    """Whether `rate` is outside the rate domain: no standard rate is a whole multiple of it
    (`_of_standard`), and it has more than three significant digits."""
    return not _of_standard(rate) and _digits(rate) > 3


def _domain(rate: int) -> Tuple[bool, int, int]:
    """A rate's place in the rate domain, first first: a rate a standard rate is a whole
    multiple of (`_of_standard`), then the rate of fewer significant digits, then the higher
    rate."""
    return not _of_standard(rate), _digits(rate), -rate


def _ambiguous(rates) -> bool:
    """Whether two of `rates` are such that neither is a multiple of the other."""
    rs = sorted(set(rates))
    return any(b % a for i, a in enumerate(rs) for b in rs[i + 1:])


# -- notes ------------------------------------------------------------------------------------

def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def _at(t: float, unit: Fraction) -> str:
    return f"{t * float(unit):.9g} s"


def _rates(rates) -> str:
    rs = [f"{r:,} Hz" for r in rates]
    return rs[0] if len(rs) == 1 else ", ".join(rs[:-1]) + " and " + rs[-1]


def _listed(rates: Sequence[int]) -> str:
    """`rates` as a note lists them: each standard rate among them wherever it falls, and up
    to `NAMED` more, in their order, with the count of the rest."""
    shown, others = [], 0
    for r in rates:
        if r in STANDARD_RATES_HZ or others < NAMED:
            shown.append(r)
            others += r not in STANDARD_RATES_HZ
    rest = len(rates) - len(shown)
    if rest <= 0:
        return _rates(rates)
    return (", ".join(f"{r:,} Hz" for r in shown)
            + f" and {rest:,} more {_plural(rest, 'rate', 'rates')}")


def _guess_note(rate: int, basis: str, others: Sequence[int],
                span: Optional[Tuple[int, int]] = None) -> str:
    """The note of a guess at `rate`: `others` (the other candidates, most evidenced first),
    each standard rate among them and up to `NAMED` more, with the count of the rest, the
    rates the shortest level allows (`span`, `_level_range`), and that a whole multiple of a
    rate named is also allowed (times on every few samples hold only a coarser grid)."""
    also = [r for r in others if r != rate]
    allow = f" The times also allow {_listed(also)}." if also else ""
    if span is not None:
        allow += (f" The shortest level of the times allows a rate from {span[0]:,} to "
                  f"{span[1]:,} Hz.")
    which = "that rate" if not also else "a rate named here"
    return (f"the times do not tell the sample rate; it is guessed as {rate:,} Hz "
            f"({basis}).{allow} The rate may also be any whole multiple of {which}, when "
            f"the times fall only on every few samples. Set the rate in "
            f"{OPEN_CAPTURE} if it is another")


def _by_evidence(lines: "_Lines", unit: Fraction, rates: Sequence[int],
                 named: Sequence[int]) -> List[int]:
    """`rates` most evidenced first: the rates a standard rate is a whole multiple of
    (`_of_standard`), then the `named` rates (`_named_rates`), then the rest; within each,
    the fewest times off the rate's grid at its best phase (counted only when more than
    `NAMED` are to be named), then by the rate domain (`_domain`)."""
    rs, held = sorted(set(rates)), set(named)
    off = ({r: _off_fixed(lines, Fraction(r), unit)[0].n for r in rs}
           if len(rs) > NAMED else {})
    return sorted(rs, key=lambda r: (not _of_standard(r), r not in held,
                                     off.get(r, 0), _domain(r)))


# -- readings ---------------------------------------------------------------------------------

def _hz(poly: _Poly, unit: Fraction) -> Tuple[Fraction, Fraction]:
    p_lo, p_hi = poly.p_range()
    return 1 / (p_hi * unit), 1 / (p_lo * unit)


def _origin(lines: _Lines, phase: Fraction, period: Fraction) -> Fraction:
    first = Fraction(lines.first())
    return phase + round((first - phase) / period) * period


def _once(pts: _Pts) -> int:
    """How many distinct times `pts` holds (a time on several lines counts once)."""
    return int(np.unique(pts.t).size)


def _offsets(lines: _Lines, pts: _Pts, phase: float, period: float) -> Tuple[np.ndarray,
                                                                              np.ndarray]:
    """(each time's distance from the grid in samples, whether it is outside its interval)."""
    r = (pts.t - phase) / period
    d = np.abs(r - np.rint(r))
    return d, d * period > lines.eps(pts) + 4 * np.spacing(np.abs(pts.t) + period)


@dataclass
class _Outcome:
    read: _Fit                 # the grid read (H, or M when its off times are moved)
    grid: _Fit                 # M
    moved: bool
    others: List[_Fit] = dataclasses.field(default_factory=list)   # incomparable Hs


def _coarsest(fit: _Fit, lines: _Lines) -> Tuple[_Fit, int]:
    """The coarsest grid of the fit's (which holds every time) that still holds every time
    (R3): its period times g, g the greatest common divisor of the sample steps between the
    times it places, at the phase of the first; with g. The fit itself when g is 1."""
    pc, fc = fit.poly.centre()
    g, first = 0, None
    for chunk in lines.after(-math.inf):
        chunk = chunk.take(2 * lines.nominal(chunk) < pc)
        if not chunk.t.size:
            continue
        n = np.rint((chunk.t - fc) / pc).astype(np.int64)
        if first is None:
            first = int(n[0])
        g = math.gcd(g, int(np.gcd.reduce(np.abs(n - first))))
        if g == 1:
            return fit, 1
    if g <= 1 or first is None:
        return fit, 1
    r = first % g
    poly = _Poly([(p * g, f + r * p) for p, f in fit.poly.verts])
    return _Fit(poly, fit.held, fit.missed, fit.m // g if fit.m % g == 0 else fit.m), g


def _outcome(m: _Fit, lines: _Lines) -> Optional[_Outcome]:
    """H with M (R3, R4), with the other grids that hold every time M misses; else M with its
    off times moved, when they are the damage shape (R6: at most `DAMAGE_SHARE` of the placed
    times); else None."""
    if not m.missed.t.size:
        return _Outcome(m, m, False)
    hs = _refine(m, lines, every=True)
    if hs:
        h, g = _coarsest(hs[0], lines)
        j = hs[0].m // m.m
        if j % g:
            # a grid coarser than M's refinement holds every time and is no refinement of M:
            # M is a coincidence, and that grid is the reading's M
            return _Outcome(h, h, False, hs[1:])
        return _Outcome(h, m, False, hs[1:])
    placed = int(m.held.sum()) + int(m.missed.t.size)
    if m.missed.t.size <= DAMAGE_SHARE * placed:
        return _Outcome(m, m, True)
    return None


Beat = Tuple[Tuple[int, ...], int]   # rates the times allow, the times each one's grid moves


def _divisor_note(rate: int, beat: Optional[Beat] = None) -> str:
    """The note of a reading at the coarsest grid holding every time: the times are also on
    the grid of every whole multiple of its rate, which they cannot tell from it. `beat`, when
    given, names other rates the times allow (`_also`)."""
    return (f"the times sit on the {rate:,} Hz grid, read as the sample rate; the rate may "
            f"also be any whole multiple of {rate:,} Hz, when the times fall only on every "
            f"few samples.{_also(beat)} Set the rate in {OPEN_CAPTURE} if it is another")


def _also(beat: Optional[Beat]) -> str:
    """The sentence naming the rates of `beat` with the times each one's grid moves, or ""
    without one."""
    if beat is None:
        return ""
    rates, n = beat
    one = len(rates) == 1
    return (f" The times also allow {_listed(rates)}, whose {'grid' if one else 'grids'} "
            + (f"{'moves' if one else 'each move'} {n:,} {_plural(n, 'time', 'times')}."
               if n else f"{'holds' if one else 'each hold'} every time."))


def _moved_note(rate: int, moved: int, placed: int, dmax: float, first: str,
                beat: Optional[Beat] = None) -> str:
    """The note of a reading that moves `moved` of its `placed` times to the grid of `rate`,
    which the rest sit on: the rate may also be any whole multiple of it. `beat`, when given,
    names rates whose grids move fewer times, with the count (`_also`)."""
    also = _also(beat)
    return (f"{moved:,} of the {placed:,} times {_plural(moved, 'is', 'are')} off the "
            f"{rate:,} Hz grid the rest sit on: {_plural(moved, 'it is', 'each is')} moved "
            f"to its nearest sample (the largest move {dmax:.3f} of a sample, "
            f"the first at {first}).{also} The rate may also be any whole multiple of "
            f"{rate:,} Hz, when the times fall only on every few samples. Set the rate in "
            f"{OPEN_CAPTURE} to read {_plural(moved, 'it', 'them')} at another")


def _fewer_moves(lines: _Lines, unit: Fraction, read: RateReading, own: RateReading
                 ) -> RateReading:
    """A reading that moves times (R6) at the read rate at its best phase, or the checked or
    named rate (`CHECKED_RATES_HZ`, `_named_rates`), no multiple of the read one (`_refine`
    decides those), that holds the times on evidence, is not decided against by them
    (`_prefers`), and moves the fewest of them, fewer than `read` moves (a time off the grid
    by about its interval can narrow the read grid's polygon away from the rate); a checked
    rate first on a tie. `read` itself when there is none. When the
    pick's reading (`own`) moves fewer times than the reading returned, its note names it."""
    placed = lines.distinct(float(1 / (read.rate_hz * unit)))
    rates = sorted({r for r in set(CHECKED_RATES_HZ)
                    | set(_named_rates(lines, unit, [read.rate_hz])) if r % read.rate_hz}
                   | {read.rate_hz},
                   key=lambda r: (r != read.rate_hz, r not in CHECKED_RATES_HZ, -r))
    best: Optional[Tuple[int, int, _Off, float]] = None
    for r in rates:
        period = float(1 / (r * unit))
        if math.log(len(rates)) + lines.log_chance(period) >= _LOG_EVIDENCE:
            continue
        off, phase, most = _off_fixed(lines, Fraction(r), unit)
        n = off.n
        if most or n >= read.moved or n > DAMAGE_SHARE * placed:
            continue
        if r != read.rate_hz and _prefers(lines, unit, read.rate_hz, r):
            continue
        if best is None or n < best[1]:
            best = (r, n, off, phase)
    if best is None:
        return read
    r, n, off, phase = best
    p = Fraction(1) / (r * unit)
    if not n:
        return _coarsest_clean(lines, unit, r, _origin(lines, Fraction(phase), p),
                               read.unplaced)
    note = _moved_note(r, n, placed, off.dmax, _at(off.first, unit), _beat(own, n))
    return RateReading(r, "inferred", None, None, n, n, read.unplaced, (note,),
                       _origin(lines, Fraction(phase), p), unit)


def _coarser(lines: _Lines, unit: Fraction, rate: int, origin: Fraction, unplaced: int = 0,
             exact: Optional[Tuple[Fraction, Fraction]] = None, lattice: int = 1
             ) -> RateReading:
    """The reading at `rate`, the coarsest grid holding every time, its grid at `origin`: no
    time off it or moved, `unplaced` times it cannot place, `exact` its grid's interval, and
    the note naming the rates its grid's coarser grids allow (`_coarser_beat`). Each reading
    at such a grid is built here."""
    beat = _coarser_beat(lines, unit, rate, origin)
    return RateReading(rate, "inferred", None, exact, 0, 0, unplaced,
                       (_divisor_note(rate, beat),), origin, unit, lattice=lattice)


def _coarsest_clean(lines: _Lines, unit: Fraction, rate: int, origin: Fraction,
                    unplaced: int = 0) -> RateReading:
    """The clean reading at the coarsest grid holding every time (`_coarsest_of`) of the grid
    of `rate` at `origin`, a grid holding them, its grid at its best phase, built by
    `_coarser`."""
    r = _coarsest_of(lines, unit, rate, origin)
    if r != rate:
        p = Fraction(1) / (r * unit)
        origin = _origin(lines, Fraction(_off_fixed(lines, Fraction(r), unit)[1]), p)
    return _coarser(lines, unit, r, origin, unplaced)


def _coarser_beat(lines: _Lines, unit: Fraction, rate: int, origin: Fraction
                  ) -> Optional[Beat]:
    """(the rates, the times each one's grid moves) that the coarser grids of the grid of
    `rate` at `origin`, a grid holding every time, allow, else None: each whole rate rate/j (j
    from 2 to `_COARSER`, its sample no longer than the level bound) whose grid at its best
    phase is off for no line's most (more than half the times of a line with `FLOOR` of them),
    moves at least one time and the fewest, every rate moving that fewest named (in the rate
    domain's order, `_domain`), and moves no more than times on it
    with each off by the chance `DAMAGE_SHARE`, or by one in the times it places when that is
    more, show by a chance of `EVIDENCE` (`_binom_tail` over the times it places): the times
    are then as much samples of that rate with those times off its grid. The j are screened
    on the prefix: the most times one residue of their samples modulo j holds is more than
    half of them."""
    p = 1 / (Fraction(rate) * unit)
    fewest = 0
    rates: List[int] = []
    for j, held, size in _coarser_js(lines, unit, rate, origin):
        if 2 * held <= size:
            continue
        off, _, most = _off_fixed(lines, Fraction(rate // j), unit)
        if not off.n or most or (rates and off.n > fewest):
            continue
        placed = lines.distinct(float(j * p))
        share = max(float(DAMAGE_SHARE), 1 / max(placed, 1))
        if _binom_tail(off.n, placed, share) >= _LOG_EVIDENCE:
            if not rates or off.n < fewest:
                fewest, rates = off.n, []
            rates.append(rate // j)
    return (tuple(sorted(rates, key=_domain)), fewest) if rates else None


def _coarsest_of(lines: _Lines, unit: Fraction, rate: int, origin: Fraction) -> int:
    """The coarsest whole rate rate/j (j from 1 to `_COARSER`, its sample no longer than the
    level bound) whose grid holds every time, the grid of `rate` at `origin` holding them: the
    j are screened on the prefix, whose samples of `rate` must share one residue modulo j."""
    best = rate
    for j, held, size in _coarser_js(lines, unit, rate, origin):
        if held == size and not _off_fixed(lines, Fraction(rate // j), unit)[0].n:
            best = rate // j
    return best


def _coarser_js(lines: _Lines, unit: Fraction, rate: int, origin: Fraction
                ) -> Iterator[Tuple[int, int, int]]:
    """(j, the most of the prefix's samples of `rate` from `origin` that one residue modulo j
    holds, how many samples there are) for each j from 2 to `_COARSER` that divides `rate`,
    while the sample of rate/j is no longer than the level bound."""
    bound = lines.level_bound()
    p = 1 / (Fraction(rate) * unit)
    n = np.unique(np.rint((_prefix(lines)[0] - float(origin)) / float(p)).astype(np.int64))
    for j in range(2, _COARSER + 1):
        if float(j * p) > bound:
            break
        if not rate % j:
            yield j, int(np.bincount(np.mod(n, j)).max()), int(n.size)


def _beat(own: RateReading, moved: int) -> Optional[Beat]:
    """((the rate of `own`,), the times it moves) when it moves fewer than `moved`, else None:
    a reading that moves more times than the pick's names the pick's rate."""
    return ((own.rate_hz,), own.moved) if own.moved < moved else None


def _nice_near(hz: float) -> List[Fraction]:
    """The grids within `_NICE_SPAN` of the rate `hz`, nicest first, at most `_NICE`: each
    standard rate r over k (k from 1, the smallest k first), then the roundest whole w
    (`_roundest`) of each window k*[hz*(1 - span), hz*(1 + span)] over k (k from 1), the
    most trailing zeros first, then the smallest k; a grid need not be a whole rate."""
    out: List[Fraction] = []
    lo, hi = hz * (1 - _NICE_SPAN), hz * (1 + _NICE_SPAN)
    for k in range(1, _NICE_K + 1):
        for r in STANDARD_RATES_HZ:
            g = Fraction(r, k)
            if lo <= g <= hi and g not in out:
                out.append(g)
    windows = []
    for k in range(1, _NICE_K + 1):
        w = _roundest(Fraction(k * lo), Fraction(k * hi))
        if w is not None:
            windows.append((-_zeros(w), k, Fraction(w, k)))
    for _z, _k, g in sorted(windows):
        if g not in out:
            out.append(g)
    return out[:_NICE]


def _nicest_moved(lines: _Lines, unit: Fraction, o: _Outcome, rate: int, k: int,
                  own: RateReading) -> Optional[RateReading]:
    """The reading of a moved outcome (R6) at the nicest grid near M's (`_nice_near`) whose
    grid, at its best phase, moves at most the larger of M's misses and `DAMAGE_SHARE` of
    its placed times and is off for no line's most, the grids before it being whole rates;
    None when there is none, when a grid tried first is no whole rate, or when the grid is
    the pick's (`rate` at `k` = 1): the pick reads those. When the pick's reading (`own`)
    moves fewer times, the note names its rate with its count."""
    pc = float(o.grid.poly.centre()[0])
    placed = lines.distinct(pc)
    allow = max(_once(o.grid.missed), math.floor(DAMAGE_SHARE * placed))
    for g in _nice_near(float(1 / (Fraction(pc) * unit))):
        if g.denominator != 1 or (k == 1 and g == rate):
            return None
        off, phase, most = _off_fixed(lines, g, unit)
        if most or off.n > allow:
            continue
        r = int(g)
        p = Fraction(1) / (r * unit)
        origin = _origin(lines, Fraction(phase), p)
        if not off.n:
            return _coarsest_clean(lines, unit, r, origin)
        n_placed = lines.distinct(float(p))
        note = _moved_note(r, off.n, n_placed, off.dmax, _at(off.first, unit),
                           _beat(own, off.n))
        return RateReading(r, "inferred", None, None, off.n, off.n, 0, (note,), origin, unit)
    return None


def _reading(lines: _Lines, o: _Outcome, unit: Fraction, rate: int, k: int) -> RateReading:
    lo, hi = _hz(o.read.poly, unit)
    period = Fraction(k) / (rate * unit)
    phase = o.read.poly.phi_at(period)
    p = Fraction(1) / (rate * unit)
    off = _once(o.grid.missed)
    placed = lines.distinct(float(o.grid.poly.centre()[0]))
    first = _at(float(o.grid.missed.t.min()), unit) if off else ""
    unplaced = sum(lines.values[i].size - lines.placed(i, float(p))
                   for i in range(len(lines.names)))
    moved = 0
    if o.moved:
        d, out = _offsets(lines, o.grid.missed, float(phase), float(p))
        moved = int(np.unique(o.grid.missed.t[out]).size)
    if moved:
        note = _moved_note(rate, moved, placed, float(d.max()), first)
        return RateReading(rate, "inferred", None, (lo, hi), moved, moved, unplaced, (note,),
                           _origin(lines, phase, p), unit)
    # every time sits on H's grid: each is placed through it, at k times its sample there
    origin = _origin(lines, phase, period)
    if o.read is o.grid:              # every time on the grid, none moved
        return _coarser(lines, unit, rate, origin, unplaced, (lo, hi), lattice=k)
    grid = _name(*_hz(o.grid.poly, unit))
    note = (f"{off:,} of the {placed:,} times read for the rate "
            f"{_plural(off, 'is', 'are')} off the {grid:,} Hz grid the rest sit on (the first "
            f"at {first}); the capture is read at {rate:,} Hz, the grid that holds them all. "
            f"Set the rate in {OPEN_CAPTURE} to read it at another")
    return RateReading(rate, "inferred", grid, (lo, hi), off, 0, unplaced, (note,),
                       origin, unit, lattice=k)


def _at_base(lines: _Lines, unit: Fraction, base: Fraction) -> RateReading:
    rate = 1 / (base * unit)
    return RateReading(int(rate), "inferred", None, None, 0, 0, 0, (),
                       Fraction(lines.first()), unit)


def _fixed_phase(lines: _Lines, period: float) -> float:
    """The phase of a grid of `period` that most of the prefix's placed intervals hold (those
    under a period wide): the start of the deepest overlap of their arcs on the circle,
    moved to its middle; the first time when none is placed."""
    t, _, e, _ = _prefix(lines)
    ref = float(t[0])
    once = np.ones(t.size, dtype=bool)          # a time on several lines counts once
    once[1:] = t[1:] != t[:-1]
    placed = once & (2 * e < period)
    if not placed.any():
        return ref                      # no time is placed: the grid of the first one
    t, e = t[placed], e[placed]
    r = np.mod(t - ref, period)
    w = np.minimum(2 * e, period)
    s = np.mod(r - e, period)
    starts = np.sort(np.concatenate([s, s + period]))
    ends = np.sort(np.concatenate([s + w, s + w + period]))
    q = s + period
    depth = np.searchsorted(starts, q, side="right") - np.searchsorted(ends, q, side="left")
    i = int(np.argmax(depth))
    cover = (starts <= q[i])
    arc_end = np.concatenate([s + w, s + w + period])[np.argsort(np.concatenate(
        [s, s + period]), kind="stable")]
    top = arc_end[cover & (arc_end >= q[i])]
    mid = (q[i] + (float(top.min()) if top.size else q[i])) / 2
    return ref + mid


@dataclass
class _Off:
    """The times off a grid, summed up: how many distinct times (a time on several lines
    counts once), how many on each line, the first of them, and the farthest from the grid
    in samples."""
    n: int
    per_line: np.ndarray
    first: float = 0.0
    dmax: float = 0.0


def _off_fixed(lines: _Lines, rate: Fraction, unit: Fraction) -> Tuple[_Off, float, int]:
    """(the times off the grid of `rate` at its best phase (`_Off`), the phase, the largest
    count off any one line beyond half its times: > 0 when most of a line is off), counted
    `_RCHUNK` times at a time."""
    period = float(1 / (rate * unit))
    phase = _fixed_phase(lines, period)
    off = _Off(0, np.zeros(len(lines.names), dtype=np.int64), math.inf)
    for pts in lines.after(-math.inf):          # a time's every line is in one chunk
        d, out = _offsets(lines, pts, phase, period)
        if out.any():
            off.per_line += np.bincount(pts.line[out], minlength=len(lines.names))
            off.n += int(np.unique(pts.t[out]).size)
            off.first = min(off.first, float(pts.t[out].min()))
            off.dmax = max(off.dmax, float(d[out].max()))
    most = max([int(c) for c, v in zip(off.per_line, lines.values)
                if v.size >= FLOOR and 2 * c > v.size], default=0)
    return off, phase, most


def _holds_every(lines: _Lines, rate: Fraction, unit: Fraction) -> bool:
    """Whether the grid of `rate` at its best phase (`_fixed_phase`) holds every time, as
    `_off_fixed` counts none off it; the count ends at the first chunk of `_RCHUNK` times
    with a time off."""
    period = float(1 / (rate * unit))
    phase = _fixed_phase(lines, period)
    return not any(_offsets(lines, pts, phase, period)[1].any()
                   for pts in lines.after(-math.inf))


def _exact_of(rate: int, fit: _Fit, unit: Fraction) -> Tuple[int, str]:
    """(`rate`, the whole-hertz range holding the exact rates of `fit`'s grid when `rate` is
    only its name, else nothing): " (a grid from lo to hi Hz)"."""
    lo, hi = _hz(fit.poly, unit)
    if lo <= rate <= hi and hi - lo < 1:
        return rate, ""
    return rate, f" (a grid from {math.floor(lo):,} to {math.ceil(hi):,} Hz)"


def _ties(lines: _Lines, rate: Fraction, unit: Fraction) -> int:
    """How many placed times the grid of `rate` at its best phase (`_fixed_phase`) holds only
    at the end of their interval (within 4 ulp of it): held by a tie, which any grid whose
    samples fall on the ends of the printed intervals gives."""
    period = float(1 / (rate * unit))
    phase = _fixed_phase(lines, period)
    n = 0
    for chunk in lines.after(-math.inf):
        nom = lines.nominal(chunk)
        d, out = _offsets(lines, chunk, phase, period)
        slack = 4 * np.spacing(np.abs(chunk.t) + period)
        n += int(np.count_nonzero(~out & (2 * nom < period) & (d * period >= nom - slack)))
    return n


def _held_by_ties(lines: _Lines, rate: Fraction, unit: Fraction) -> bool:
    """Whether the grid of `rate` holds more than half the times it places only by a tie
    (`_ties`): such a grid is held by the print, not evidenced by the times."""
    placed = sum(lines.placed(i, float(1 / (rate * unit))) for i in range(len(lines.names)))
    return 2 * _ties(lines, rate, unit) > placed


def _guess(lines: _Lines, unit: Fraction, source: str, cands: Sequence[int] = (),
           exact: Optional[Tuple[Fraction, Fraction]] = None,
           rate: Optional[int] = None, grids: Sequence[Tuple[int, _Fit]] = (),
           also: Sequence[int] = ()) -> RateReading:
    """The reading when the times do not tell the rate (R7): `rate` when given (a candidate
    of an ambiguous reading, a rate holding every time on evidence, or the grid most times sit
    on), else the grid most times sit on with the fewest off when they are at most
    `DAMAGE_SHARE` of its times, else the finest standard rate that holds every time it
    places, places most of them and holds most inside their intervals (`_ties`), else the
    print step when every line has one (it holds every time), else the finest standard rate
    whose period is wider than every time's interval; each time at its nearest sample, the
    moves counted. The note names the candidates (or the `_named_rates` that hold every time)
    with `also`; when the guess moves no time, each rate named that holds every time adds the
    coarsest grid holding them (`_coarsest_of`) and the rates that grid's coarser grids allow
    (`_coarser_beat`), each weighed in turn; and the note names the grids most times sit on
    on evidence (`grids`, and of the `_named_rates` that `_holds_most` the `NAMED` with the
    fewest off, a tie by the rate domain, `_domain`) with the count off each."""
    most = [(g_rate, _once(g.missed), lines.distinct(float(g.poly.centre()[0])))
            for g_rate, g in grids]
    ranges = dict(_exact_of(g_rate, g, unit) for g_rate, g in grids)
    named = _named_rates(lines, unit, [*(g_rate for g_rate, _ in grids),
                                       *([rate] if rate is not None else [])])
    holding = []
    # every standard rate a time can be placed at is weighed, as the moved readings do
    for r in sorted(set(named) | {x for x in STANDARD_RATES_HZ
                                  if float(1 / (x * unit)) > lines.widest()}, reverse=True):
        off, _, _ = _off_fixed(lines, Fraction(r), unit)
        if not off.n:
            holding.append(r)
            continue
        period = float(1 / (r * unit))
        placed = np.array([lines.placed(i, period) for i in range(len(lines.names))])
        missed = off.per_line
        if r not in {g[0] for g in most} and _holds_most(placed - missed, missed,
                                                         lines.chance(period)):
            most.append((r, off.n, lines.distinct(period)))
    damaged = [g for g in most if g[1] <= DAMAGE_SHARE * g[2]]
    if rate is None and damaged:
        rate = min(damaged, key=lambda g: g[1])[0]
    if rate is None:
        # a standard rate holding every time it places, placing most of them, and holding
        # most inside their intervals rather than at their ends (`_ties`)
        total = lines.total()
        std = []
        for r in holding:
            if r in STANDARD_RATES_HZ:
                placed_r = sum(lines.placed(i, float(1 / (r * unit)))
                               for i in range(len(lines.names)))
                if 2 * placed_r > total and not _held_by_ties(lines, Fraction(r), unit):
                    std.append(r)
        rate = max(std) if std else None
    if rate is None:
        rate = _step_rate(lines, unit)
    if rate is None:
        widest = lines.widest()
        fits = [r for r in STANDARD_RATES_HZ if float(1 / (r * unit)) > widest]
        rate = max(fits) if fits else min(STANDARD_RATES_HZ)
    span = _level_range(lines, unit)
    if span is not None and lines.shown_aliased(float(1 / (rate * unit))):
        # the levels show the rate aliased: it stays named, and the most evidenced rate
        # named whose sample is shorter than the level bound is read, else the least
        # standard or round rate the level allows
        named_too = [r for r in [*cands, *holding, *also, *(g[0] for g in most)]
                     if r != rate and not lines.shown_aliased(float(1 / (r * unit)))]
        also = [*also, rate]
        rate = (_by_evidence(lines, unit, named_too, named)[0] if named_too
                else _level_rate(span))
    off, phase, _ = _off_fixed(lines, Fraction(rate), unit)
    period = float(1 / (rate * unit))
    moved = off.n
    p = Fraction(1) / (rate * unit)
    origin = _origin(lines, Fraction(phase), p)
    # a guess holding every time names the rates its coarser grids allow, as a reading does
    beat = None if moved else _coarser_beat(lines, unit, rate, origin)
    found = len(grids)                  # the grids found, then the rate the coarser allow
    b_rates, b_moved = beat if beat is not None else ((), 0)
    for b_rate in b_rates:
        if b_rate not in {g[0] for g in most}:
            most.insert(found, (b_rate, b_moved, lines.distinct(float(1 / (b_rate * unit)))))
            found += 1
            also = [*also, b_rate]
    basis = (f"{moved:,} {_plural(moved, 'time is', 'times are')} moved to the nearest "
             f"sample, the largest by {off.dmax:.3f} of a sample" if moved
             else "it holds every time")
    if exact is not None:
        whole = "" if math.ceil(exact[0]) <= math.floor(exact[1]) else ", which no whole rate holds"
        basis = (f"the times sit on a grid from {float(exact[0]):,.3f} to "
                 f"{float(exact[1]):,.3f} Hz{whole}; {basis}")
    cands = list(cands or holding) + [r for r in also if r not in cands]
    if not moved:
        # each rate named holding every time names the coarsest grid holding them too, and
        # the rates that grid's coarser grids allow (`_coarser_beat`), each rate it adds
        # weighed in turn
        todo, seen = [rate, *cands], set()
        while todo:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            off_c, phase_c, _ = _off_fixed(lines, Fraction(c), unit)
            if off_c.n:
                continue
            o_c = _origin(lines, Fraction(phase_c), 1 / (c * unit))
            x = _coarsest_of(lines, unit, c, o_c)
            b = _coarser_beat(lines, unit, c, o_c) if x == c else None
            for y in [x, *(b[0] if b is not None else ())]:
                if y not in cands and y != rate:
                    cands.append(y)
                todo.append(y)
    for g_rate, n_off, total in [*most[:found],
                                 *sorted(most[found:], key=lambda g: (g[1], _domain(g[0])))[:NAMED]]:
        if g_rate == rate:
            continue
        basis += (f"; {n_off:,} of the {total:,} times {_plural(n_off, 'is', 'are')} off the "
                  f"{g_rate:,} Hz grid the rest sit on{ranges.get(g_rate, '')}")
    note = _guess_note(rate, basis,
                       _by_evidence(lines, unit, [r for r in cands if r != rate], named), span)
    return RateReading(rate, "guessed", None, exact, 0, moved, 0, (note,), origin, unit,
                       tuple(sorted({rate, *cands}, reverse=True)))


def _level_range(lines: _Lines, unit: Fraction) -> Optional[Tuple[int, int]]:
    """The whole rates the shortest level allows, (lowest, `MAX_RATE_HZ`): every rate whose
    sample is at most the level bound (`_Lines.level_bound`); None without a bound or when it
    allows no rate."""
    bound = lines.level_bound()
    if not math.isfinite(bound) or bound <= 0:
        return None
    lo = math.ceil(1 / (Fraction(bound) * unit))
    return (lo, int(MAX_RATE_HZ)) if lo <= MAX_RATE_HZ else None


def _level_rate(span: Tuple[int, int]) -> int:
    """The rate a guess reads in `span` (`_level_range`) when no rate named is in it: the
    least standard rate in it, else the least c * 10**k (c in 1..9) in it."""
    lo, hi = span
    std = [r for r in STANDARD_RATES_HZ if lo <= r <= hi]
    if std:
        return min(std)
    z = len(str(lo)) - 1
    return min((c * 10 ** y for y in (z, z + 1) for c in range(1, 10) if c * 10 ** y >= lo),
               default=hi)


def _step_rate(lines: _Lines, unit: Fraction) -> Optional[int]:
    """The rate of the print step every line shares (`Precision.step`), when it is a whole
    rate up to `MAX_RATE_HZ`: its grid holds every time."""
    steps = {p.step for p in lines.prec}
    step = steps.pop() if len(steps) == 1 else None
    if step is None:
        return None
    hz = 1 / (step * unit)
    return int(hz) if hz.denominator == 1 and hz <= MAX_RATE_HZ else None


def _coarse(lines: _Lines, unit: Fraction, read: Sequence[int]) -> bool:
    """Whether the print is coarse against the grids of `read`: the sample of one of them is
    at most two of the widest intervals of the times. Such a grid is held by the times of
    rates they cannot evidence as well."""
    return any(2 * lines.widest() >= float(1 / (x * unit)) for x in read)


def _named_rates(lines: _Lines, unit: Fraction, read: Sequence[int] = ()) -> List[int]:
    """The rates a reading is checked against, one set for the lines and the rates of the
    grids read (`read`): the checked rates (`CHECKED_RATES_HZ`) and the rates of one
    significant digit, of two when the print is coarse against a grid of `read` (`_coarse`),
    whose leading digit is in the place of one of the two largest powers of ten under the
    finest rate every time can be placed at (each time's interval under its period), among
    those whose period is at most 8 intervals wide; and the print step's rate
    (`_step_rate`)."""
    widest = Fraction(lines.widest()) * unit
    if widest <= 0:
        return []
    top = 1 / widest
    digits = 2 if _coarse(lines, unit, read) else 1
    z = max(0, len(str(math.floor(top))) - 1)
    round_ = [c * 10 ** (y - digits + 1) for y in range(max(digits - 1, z - 1), z + 1)
              for c in range(10 ** (digits - 1), 10 ** digits)
              if top / 8 <= c * 10 ** (y - digits + 1) < top]
    step = _step_rate(lines, unit)
    return sorted({r for r in (*CHECKED_RATES_HZ, *round_)
                   if top / 8 <= r < top and r <= MAX_RATE_HZ} | ({step} if step else set()),
                  reverse=True)


def _alternatives(lines: _Lines, unit: Fraction, read: Sequence[int], clean: bool = False
                  ) -> List[int]:
    """The `_named_rates` that hold every time on evidence and are no multiple of a rate of
    `read` (the rates of the grids found to hold every time): the reading is ambiguous when
    such a rate is no divisor of one either (`_ambiguous`), unless the times decide for each
    read grid over it (`_prefers`). Evidence: the chance that a grid holds each placed time,
    over them all and times the rates tried, is below `EVIDENCE`, a grid that holds no time
    at the end of its interval (`_ties`) weighed as holding none so; with `clean` (the read
    grids hold every time) and a read grid the print is coarse against (`_coarse`) or that
    holds them by ties (`_held_by_ties`), a rate holding every time needs no evidence.

    With `clean` and every read rate outside the rate domain (`_outside`), the times decide
    against no rate a standard rate is a whole multiple of (`_of_standard`) that holds every
    time; when none holds every time on evidence, those that hold every time with no tie are
    the alternatives such a rate gives."""
    # a read grid holding every time (`clean`) the print is coarse against, or holds by
    # ties, is held by the times of a rate they cannot evidence as well: every rate holding
    # them is weighed against it
    coarse = clean and (_coarse(lines, unit, read)
                        or any(_held_by_ties(lines, Fraction(x), unit) for x in read))
    cands = [r for r in _named_rates(lines, unit, read) if all(r % x for x in read)]
    outside = clean and bool(read) and all(_outside(x) for x in read)
    out, unweighed = [], []
    for r in cands:
        period = float(1 / (r * unit))
        rate = Fraction(r)
        if (not coarse and math.log(len(cands)) + lines.log_chance(period) >= _LOG_EVIDENCE
                and (math.log(len(cands)) + lines.log_chance(period, ties=False)
                     >= _LOG_EVIDENCE or _ties(lines, rate, unit))):
            if (outside and _of_standard(r) and not _ties(lines, rate, unit)
                    and _holds_every(lines, rate, unit)):
                unweighed.append(r)
            continue
        if not _holds_every(lines, rate, unit):
            continue
        if (not read or outside and _of_standard(r)
                or not all(_prefers(lines, unit, x, r) for x in read)):
            out.append(r)
    if not any(_of_standard(r) for r in out):
        out += unweighed
    return out


def _fewest_off(lines: _Lines, unit: Fraction, grid: Tuple[int, _Fit]) -> int:
    """The rate a guess reads when the grid most times sit on (`grid`, its named rate and
    fit) has no outcome: that rate, or a checked or named rate (`_named_rates`) that holds
    most times on evidence (`_holds_most`) with fewer off it."""
    rate, fit = grid
    best, fewest = rate, int(fit.missed.t.size)
    for r in sorted(set(CHECKED_RATES_HZ) | set(_named_rates(lines, unit, [rate])),
                    reverse=True):
        period = float(1 / (r * unit))
        if r == rate or 2 * lines.widest() >= period and 2 * lines.finest() >= period:
            continue
        off, _, _ = _off_fixed(lines, Fraction(r), unit)
        if off.n >= fewest:
            continue
        placed = np.array([lines.placed(i, period) for i in range(len(lines.names))])
        missed = off.per_line
        if _holds_most(placed - missed, missed, lines.chance(period)):
            best, fewest = r, off.n
    return best


def _search(lines: _Lines, unit: Fraction, source: str,
            base: Optional[Fraction]) -> RateReading:
    """The inferred reading (R1-R7): every grid the seeds give, carried over every time; one
    reading when they agree (when they move no time, at the coarsest of their rates that
    divides the rate read and holds every time, R3), a guess naming them when they do not."""
    t, ln, e, cut = _prefix(lines)
    outs: List[_Outcome] = []
    most: List[_Fit] = []                # the grids most times sit on, with no outcome
    budget = [_FITS]
    for group in _seeds(t, ln, e):
        for fit in _ladder(lines, group, t, ln, e, cut, budget):
            m = _extend(fit, lines, cut)
            o = _outcome(m, lines) if m is not None else None
            if o is not None:
                outs.append(o)
                break
            if m is not None and not most:
                most.append(m)
        if outs or most:
            break                       # the first seed group with a grid decides
    clean = [o for o in outs if not o.moved]
    if clean or base is None:
        outs = clean or outs
    else:
        return _at_base(lines, unit, base)
    if not outs:
        if base is not None:
            return _at_base(lines, unit, base)
        grids = [(_name(*_hz(g.poly, unit)), g) for g in most]
        # the coarsest refinement of the grid most times sit on that holds and places every
        # time, though not on evidence: a rate the times allow, and the guess
        whole = [_name(*_hz(_coarsest(hs[0], lines)[0].poly, unit)) for hs in
                 [_refine(most[0], lines, every=True, evidence=False)] if hs] if most else []
        alts = _alternatives(lines, unit, []) if grids else []
        rate = (whole[0] if whole else
                min(alts, key=lambda r: lines.log_chance(float(1 / (r * unit)))) if alts
                else _fewest_off(lines, unit, grids[0]) if grids else None)
        return _guess(lines, unit, source, rate=rate, grids=grids, also=whole)
    picks = []
    for o in outs:
        for h in [o.read] + o.others:
            lo, hi = _hz(h.poly, unit)
            rate, k, cands, sure = pick(lo, hi)
            if rate is None:
                return _guess(lines, unit, source, exact=(lo, hi))
            picks.append((rate, k, cands, o, None if sure else (lo, hi)))
    rate, k, cands, o, _ = picks[0]
    every = [r for p in picks for r in p[2]] or [p[0] for p in picks]
    every += _alternatives(lines, unit, [p[0] for p in picks],
                           clean=not any(o.moved for o in outs))
    unsure = [p[4] for p in picks if p[4] is not None]
    if _ambiguous(every) or unsure:
        grids = []
        for x in outs:
            if x.read is not x.grid:
                grids.append((_name(*_hz(x.grid.poly, unit)), x.grid))
        return _guess(lines, unit, source, cands=sorted(set(every), reverse=True),
                      rate=rate, grids=grids, exact=unsure[0] if unsure else None)
    if not any(x.moved for x in outs):
        # a rate holding every time that divides the rate read is a coarser grid holding
        # them, whether a grid gives it or not: the reading is at the coarsest such
        starts = [rate] + [r for r in set(every) if r < rate and rate % r == 0
                           and _holds_every(lines, Fraction(r), unit)]
        div = []
        for s in starts:
            off, ph, _ = _off_fixed(lines, Fraction(s), unit)
            if not off.n:
                div.append(_coarsest_of(lines, unit, s,
                                        _origin(lines, Fraction(ph), 1 / (s * unit))))
        r = min(div, default=rate)
        if r != rate:
            p = Fraction(1) / (r * unit)
            phase = _off_fixed(lines, Fraction(r), unit)[1]
            unplaced = sum(lines.values[i].size - lines.placed(i, float(p))
                           for i in range(len(lines.names)))
            return _coarser(lines, unit, r, _origin(lines, Fraction(phase), p), unplaced)
    own = _reading(lines, o, unit, rate, k)
    got = (_nicest_moved(lines, unit, o, rate, k, own) if o.moved else None) or own
    got = _fewer_moves(lines, unit, got, own) if got.moved else got
    rivals = _moved_rivals(lines, unit, got) if got.moved else []
    if rivals:
        return _guess(lines, unit, source, cands=sorted({got.rate_hz, *rivals}, reverse=True),
                      rate=got.rate_hz)
    return got


def _moved_rivals(lines: _Lines, unit: Fraction, read: RateReading) -> List[int]:
    """The standard rates (`STANDARD_RATES_HZ`) that rival a reading moving times when the
    print is coarse against its grid for every time (its sample at most two of the finest
    intervals of the times): each no multiple or divisor of the read rate, its sample no
    longer than the level bound, whose grid at its best phase is off for no line's most and
    moves at most `DAMAGE_SHARE` of the times it places. Such a print holds the times of
    either rate on both grids, so the times do not tell them apart."""
    if read.how != "inferred" or 2 * lines.finest() < float(1 / (read.rate_hz * unit)):
        return []
    out = []
    for r in STANDARD_RATES_HZ:
        period = float(1 / (r * unit))
        if not (r % read.rate_hz and read.rate_hz % r) or lines.shown_aliased(period):
            continue
        off, _, most = _off_fixed(lines, Fraction(r), unit)
        if not most and off.n <= DAMAGE_SHARE * lines.distinct(period):
            out.append(r)
    return out


def _declared(lines: _Lines, d: Declared, unit: Fraction, source: str) -> RateReading:
    """The reading at a typed or declared rate (R8): that rate, with every time off its grid
    counted and named, and the rate the times give when most of a line is off it."""
    how: How = "typed" if d.source == "typed" else "declared"
    rate = d.rate_hz
    if rate.denominator != 1 or rate_problem(rate):
        raise ValueError(f"{source}: the sample rate {float(rate):,} Hz from {d.source} is not "
                         f"a whole number of hertz from 1 to {MAX_RATE_HZ:,.0f}; set the "
                         f"sample rate in {OPEN_CAPTURE}")
    if not lines.total():
        return RateReading(int(rate), how, None, None, 0, 0, 0, (), Fraction(0), unit)
    off, phase, most = _off_fixed(lines, rate, unit)
    period = Fraction(1) / (rate * unit)
    notes: List[str] = []
    n = off.n
    if n:
        whose = "given" if how == "typed" else f"{d.source} gives"
        notes.append(f"{n:,} of the {lines.distinct():,} times {_plural(n, 'is', 'are')} off the "
                     f"{int(rate):,} Hz grid of the rate {whose} (the first at "
                     f"{_at(off.first, unit)}, the farthest {off.dmax:.3f} "
                     f"of a sample from it); {_plural(n, 'it is', 'each is')} read at its "
                     f"nearest sample")
        if most and _no_rate(lines, unit, source) is None:
            inferred = _search(lines, unit, source, None)
            name = next(nm for nm, c, v in zip(lines.names, off.per_line, lines.values)
                        if c == most and v.size >= FLOOR and 2 * c > v.size)
            notes.append(f"most times of {name} are off the {int(rate):,} Hz grid; the times "
                         f"give {inferred.rate_hz:,} Hz")
    return RateReading(int(rate), how, None, None, n, n, 0, tuple(notes),
                       _origin(lines, Fraction(phase), period), unit)


def declared_rate(meta_rate: int, header_rates: Mapping[int, int],
                  times: Optional[Mapping[str, np.ndarray]] = None,
                  precision: Optional[Mapping[str, Precision]] = None,
                  unit: Fraction = Fraction(1)) -> Tuple[int, List[str]]:
    """``(rate, notes)``: the one sample rate a file declares, from its own rate
    (`meta_rate`, meta.json's, 0 for none) and each channel's header rate (`header_rates`),
    and, given `times` (version-0 members' times, at `precision`, in `unit`), the declared
    rates whose grid holds every one of them at its best phase. Headers that agree
    with each other give their rate, noted when the file gives none and with a warning
    naming both when it differs, unless one header alone differs and the times sit on the
    file's rate only, which is then used; headers that disagree give the one declared rate
    the times sit on, else the file's rate, with a warning naming each; no header rate gives
    the file's. A rate of 0 is none, which the reader refuses. A channel without times weighs
    no rate, and with no times at all the rate is decided as with no `times`."""
    times = {k: v for k, v in (times or {}).items() if np.size(v)}
    rates = sorted(set(header_rates.values()))
    if not rates:
        return meta_rate, []
    named = ", ".join(f"digital ch{ch} {r:,} Hz" for ch, r in sorted(header_rates.items()))
    held: List[int] = []
    if times:
        lines = _Lines(times, precision or {}, None)
        held = [r for r in sorted({*rates, *([meta_rate] if meta_rate else [])})
                if not _off_fixed(lines, Fraction(r), unit)[0].n]
    if len(rates) > 1:
        if len(held) == 1:
            return held[0], [f"the channels' headers disagree on the sample rate ({named}); "
                             f"the version-0 times sit on the {held[0]:,} Hz grid only, which "
                             f"is used"]
        taken = (f"meta.json's {meta_rate:,} Hz is used" if meta_rate
                 else "meta.json gives none, so the file gives no sample rate")
        return meta_rate, [f"the channels' headers disagree on the sample rate ({named}); "
                           f"{taken}"]
    rate = rates[0]
    if rate == meta_rate:
        return rate, []
    if not meta_rate:
        return rate, [f"meta.json gives no sample rate; the channels' headers give "
                      f"{rate:,} Hz ({named}), which is used"]
    if len(header_rates) == 1 and held == [meta_rate]:
        return meta_rate, [f"meta.json gives {meta_rate:,} Hz and the channels' headers give "
                           f"{rate:,} Hz ({named}); the version-0 times sit on the "
                           f"{meta_rate:,} Hz grid only, which is used"]
    return rate, [f"meta.json gives {meta_rate:,} Hz and the channels' headers give "
                  f"{rate:,} Hz ({named}); the headers' rate is used"]


def rate_bytes(times: int) -> int:
    """The bytes `infer_rate` holds beyond its input over `times` times."""
    return _RATE_FIXED_BYTES + min(int(times), PREFIX_TIMES) * _RATE_BYTES_PER_TIME


def infer_rate(times: Mapping[str, np.ndarray], *, precision: Mapping[str, Precision],
               unit: Fraction, source: str, declared: Sequence[Declared] = (),
               base: Optional[Fraction] = None,
               levels: Optional[Collection[str]] = None) -> RateReading:
    """The sample rate of `times` (per line, in `unit` seconds, any order) and how it was
    decided.

    With `declared`, the first is read (a typed rate, or the rate the file states, as the
    reader decides it) and every time off its grid is counted. Otherwise the rate is
    inferred from the times at their `precision`; `base` is a format's own time base (a
    VCD's tick, in the unit), read when no evidenced grid holds every time and never read
    below. `levels` names the lines whose consecutive times are changes of one level (every
    line when None), which bound the shortest level (`_Lines.level_bound`): a guess reads a
    rate whose sample is shorter than that bound and states the rates it allows
    (`_level_range`). ValueError naming `source` and the Open Capture dialog when there are
    fewer than two distinct times, or when two times of a line give a rate above
    `MAX_RATE_HZ` (`_no_rate`)."""
    lines = _Lines(times, precision, levels)
    with np.errstate(over="ignore", invalid="ignore"):   # a time too far is `samples`' error
        if declared:
            return _declared(lines, declared[0], unit, source)
        problem = _no_rate(lines, unit, source)
        if problem is not None:
            raise ValueError(problem)
        return _search(lines, unit, source, base)


def _no_rate(lines: _Lines, unit: Fraction, source: str) -> Optional[str]:
    """Why the times give no rate, naming `source` and the Open Capture dialog, or None:
    fewer than two distinct times, or two distinct times so close that no rate up to
    `MAX_RATE_HZ` places them on two samples (their gap widened by both their intervals is
    under the limit's period): two of one line first, then two of any lines, the times of
    every line merged in time order."""
    if lines.total() < 2 or all(v[0] == v[-1] for v in lines.values) and len(
            {float(v[0]) for v in lines.values}) < 2:
        return (f"{source}: too few distinct times to give a sample rate; set the sample "
                f"rate in {OPEN_CAPTURE}")
    floor = 1 / (MAX_RATE_HZ * float(unit))
    for k, v in enumerate(lines.values):
        for i in range(0, max(0, v.size - 1), _RCHUNK):
            c = v[i:i + _RCHUNK + 1].astype(np.float64)
            gap = np.diff(c)
            e = lines.prec[k].eps(c)
            wide = gap + e[1:] + e[:-1]
            close = (gap > 0) & (wide < floor)
            if close.any():
                j = int(np.flatnonzero(close)[0])
                g = float(wide[j]) * float(unit)
                low = f"{1 / g:.4g} Hz" if g > 0 else "an unbounded rate"
                return (f"{source}: the timestamps give a sample rate of at least {low}, above "
                        f"the {MAX_RATE_HZ:,.0f} Hz limit (two times of one line "
                        f"{float(gap[j]) * float(unit):.3g} s apart at "
                        f"{float(c[j]) * float(unit):.9g} s); set the sample rate in "
                        f"{OPEN_CAPTURE}")
    last: Optional[_Pts] = None
    for pts in lines.after(-math.inf):
        if last is not None:
            pts = last.join(pts)
        order = np.argsort(pts.t, kind="stable")
        c = pts.t[order]
        last = _Pts(c[-1:], pts.line[order[-1:]])
        gap = np.diff(c)
        if not ((gap > 0) & (gap < floor)).any():    # a gap widened is no narrower
            continue
        e = lines.eps(pts)[order]
        wide = gap + e[1:] + e[:-1]
        close = (gap > 0) & (wide < floor)
        if close.any():
            j = int(np.flatnonzero(close)[0])
            g = float(wide[j]) * float(unit)
            low = f"{1 / g:.4g} Hz" if g > 0 else "an unbounded rate"
            return (f"{source}: the timestamps give a sample rate of at least {low}, above "
                    f"the {MAX_RATE_HZ:,.0f} Hz limit (two times of two lines "
                    f"{float(gap[j]) * float(unit):.3g} s apart at "
                    f"{float(c[j]) * float(unit):.9g} s); set the sample rate in "
                    f"{OPEN_CAPTURE}")
    return None
