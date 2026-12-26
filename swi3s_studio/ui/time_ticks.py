"""Time-axis ticks and labels: the one rule the Timeline and Audio rulers draw by.

- A tick falls at k x step of labelled time (seconds after `offset_s`), step one of
  {1, 2, 5} x 10^n seconds; with no rate, k x step samples, step a whole number.
- The step is the smallest at which the widest label in view, plus `gap_px`, fits between
  neighbouring ticks; only ticks inside [lo, hi] are returned. Where the next step that fits
  has no tick in view, the middle tick of the last step that had one is the axis' one tick,
  so an axis with a rate, a span and at least 2.5 x `gap_px` pixels always has a tick (the
  first step that fits is then no longer than the span). With no rate, a span holding no
  whole sample has none. A span the labelled time cannot resolve (it rounds to 0) has none.
- A label shows its time in the caller's unit with exactly the decimals the step needs in that
  unit (none for a step of 1 or more), so neighbouring labels always differ.
- A label that would cross the axis' edge is moved inside when it then clears its neighbour,
  and dropped otherwise.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

Unit = Tuple[str, int]          # (suffix, power of ten of one unit in seconds: "ms" is -3)
_UNITS: List[Unit] = [("s", 0), ("ms", -3), ("µs", -6), ("ns", -9)]


@dataclass(frozen=True)
class Tick:
    pos: float                  # axis position (samples)
    text: str                   # its label; "" when the label is dropped at an edge
    left: float = 0.0           # the label's left edge, px from the axis' start


def by_duration(seconds: float) -> Unit:
    """The Timeline's unit: the largest of s, ms, µs, ns not longer than `seconds`."""
    return next((u for u in _UNITS if seconds >= 10.0 ** u[1]), _UNITS[-1])


def by_step(step_s: float) -> Unit:
    """The Audio axis' unit: s for a step of 1 s or more, else ms, else µs."""
    return next((u for u in _UNITS[:3] if step_s >= 10.0 ** u[1]), _UNITS[2])


def _decimal(q: int, power: int) -> str:
    """q x 10^power with exactly max(0, -power) decimals and thousands separated."""
    if power >= 0:
        return f"{q * 10 ** power:,}"
    sign, q = ("-" if q < 0 else ""), abs(q)
    ip, frac = divmod(q, 10 ** -power)
    return f"{sign}{ip:,}.{frac:0{-power}d}"


def time_label(t_s: float, step_s: float, unit: Optional[Unit] = None) -> str:
    """Time `t_s` (seconds) as a label: in `unit` (default `by_step(step_s)`), with exactly
    the decimals a step of `step_s` needs there, thousands separated."""
    suffix, upow = unit or by_step(step_s)
    dec = max(0, -math.floor(math.log10(step_s) - upow + 1e-9))
    return f"{_decimal(round(t_s * 10.0 ** (dec - upow)), -dec)} {suffix}"


def _steps(first_exp: int):
    """1, 2, 5 x 10^n from 10^first_exp up, as (mantissa, exponent)."""
    e = first_exp
    while True:
        for m in (1, 2, 5):
            yield m, e
        e += 1


def time_ticks(lo: float, hi: float, *, rate_hz: float, px: float,
               width: Callable[[str], float], unit: Optional[Callable[[float], Unit]] = None,
               offset_s: float = 0.0, gap_px: float = 8.0) -> List[Tick]:
    """The ticks of an axis showing samples lo..hi over `px` pixels (see the module's rule).
    `width(text)` is a label's width in px; `unit(step_s)` picks the unit (default
    `by_step`); with no rate the labels are sample numbers."""
    if not (hi > lo) or px <= 0 or not all(map(math.isfinite, (lo, hi, px))):
        return []
    unit = unit or by_step
    per_s = rate_hz if rate_hz else 1.0
    t_lo, t_hi = lo / per_s + (offset_s if rate_hz else 0.0), hi / per_s + (
        offset_s if rate_hz else 0.0)
    span = t_hi - t_lo
    if not span > 0:
        return []
    first = 0 if not rate_hz else math.floor(math.log10(span * gap_px / px))
    crowded = None                                    # (k, step, text) of the last step in view
    for m, e in _steps(first):
        step = m * 10.0 ** e
        if (span / step) * gap_px > px:
            continue                                  # denser than gap_px allows
        k0, k1 = math.ceil(t_lo / step - 1e-9), math.floor(t_hi / step + 1e-9)
        texts = [time_label(k * step, step, unit(step)) if rate_hz else f"{k * m * 10 ** e:,}"
                 for k in range(k0, k1 + 1)]
        widest = max((width(t) for t in texts), default=0.0)
        if texts and step / span * px < widest + gap_px and k1 > k0:
            mid = len(texts) // 2
            crowded = (k0 + mid, step, texts[mid])
            continue
        if not texts and crowded is not None:
            k0, step, texts = crowded[0], crowded[1], [crowded[2]]
        return _placed(k0, step, texts, lo, hi, px, per_s, offset_s if rate_hz else 0.0,
                       width, gap_px)
    return []                                         # pragma: no cover - the loop returns


def _placed(k0, step, texts, lo, hi, px, per_s, offset_s, width, gap_px) -> List[Tick]:
    """The ticks with their labels placed: centred on the tick, or moved inside the axis
    when that clears both neighbours, else dropped."""
    poss = [min(max(((k0 + i) * step - offset_s) * per_s, lo), hi) for i in range(len(texts))]
    centred = [(p - lo) / (hi - lo) * px - width(t) / 2 for p, t in zip(poss, texts)]
    out: List[Tick] = []
    for i, (pos, text) in enumerate(zip(poss, texts)):
        w, left = width(text), centred[i]
        inside = min(max(left, 0.0), px - w)
        if inside != left:
            prev_right = max((t.left + width(t.text) for t in out if t.text), default=-math.inf)
            next_left = centred[i + 1] if i + 1 < len(texts) else math.inf
            if inside < prev_right + gap_px or inside + w + gap_px > next_left:
                text = ""
        out.append(Tick(pos, text, inside))
    return out
