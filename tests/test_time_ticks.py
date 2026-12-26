"""Time-axis ticks (`ui/time_ticks.py`) and the two rulers drawn by it, the Timeline and the
Audio axis: every tick in view, labels inside the axis that never overlap, neighbouring labels
that differ, and each label reading back as its tick's time exactly. Offscreen Qt."""
import math
import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QApplication

from swi3s_studio.ui.time_ticks import by_duration, by_step, time_ticks

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_FM = QFontMetrics(QFont())
_POW = {"s": 0, "ms": -3, "µs": -6, "ns": -9, "": 0}


def _value(text):
    """A label's number and unit power."""
    m = re.fullmatch(r"(-?[\d,]+(?:\.\d+)?)(?: (\S+))?", text)
    assert m, text
    return float(m.group(1).replace(",", "")), _POW[m.group(2) or ""]


def _check(ticks, lo, hi, px, rate, offset, gap=8.0):
    shown = [t for t in ticks if t.text]
    assert all(lo <= t.pos <= hi for t in ticks)
    for a, b in zip(shown, shown[1:]):
        assert a.left + _FM.horizontalAdvance(a.text) + gap <= b.left + 1e-6, (a, b)
        assert a.text != b.text
    for t in shown:
        assert -1e-6 <= t.left and t.left + _FM.horizontalAdvance(t.text) <= px + 1e-6
        v, p = _value(t.text)
        want = t.pos / rate + offset if rate else t.pos
        assert math.isclose(v * 10.0 ** p, want, rel_tol=1e-9, abs_tol=1e-15), (t, want)


_RATES = [0, 1e3, 44_100, 48_000, 1e6, 12.288e6, 24.576e6, 96e6, 125e6, 500e6, 1e9]
_DURATIONS = [1e-6, 3e-3, 0.5, 1.0, 10.0, 600.0]
_SPANS = [1.0, 0.5, 0.1, 0.03, 1e-2, 3e-3, 1e-3, 3e-4, 1e-4, 1e-5, 1e-6, 1e-7, 1e-8]


@pytest.mark.parametrize("px", [300, 900])
@pytest.mark.parametrize("offset", [0.0, 0.37])
@pytest.mark.parametrize("duration", _DURATIONS)
@pytest.mark.parametrize("rate", _RATES)
def test_the_rule(rate, duration, offset, px):
    """Every placement (start, middle, end) and span of the capture."""
    total = duration * (rate or 1e6)
    for span in _SPANS:
        width = max(2.0, total * span)
        for where in (0.0, 0.5, 1.0):
            lo = (total - width) * where
            unit = (lambda _s, u=by_duration(duration): u) if where == 0.5 else None
            ticks = time_ticks(lo, lo + width, rate_hz=rate, px=px,
                               width=_FM.horizontalAdvance, offset_s=offset, unit=unit)
            assert ticks, (rate, duration, span, where)
            _check(ticks, lo, lo + width, px, rate, offset)


class _Painter:
    """Records what the Timeline ruler draws."""

    def __init__(self):
        self.texts = []

    def fontMetrics(self):  # noqa: N802 - QPainter's name
        return _FM

    def setPen(self, _p):  # noqa: N802
        pass

    def drawLine(self, *_a):  # noqa: N802
        pass

    def drawText(self, rect, _align, text):  # noqa: N802
        self.texts.append((rect.left(), rect.left() + _FM.horizontalAdvance(text), text))


@pytest.mark.parametrize("rate", [0, 44_100, 24.576e6, 96e6])
@pytest.mark.parametrize("duration", [3e-3, 0.5, 10.0])
def test_the_timeline_ruler(rate, duration):
    """25 spans at each placement: every label inside the ribbon, none overlapping, none
    repeating its neighbour."""
    from swi3s_studio.ui.timeline import TimelineRibbon
    tl = TimelineRibbon()
    tl.resize(900, tl.height())
    total = int(duration * (rate or 1e6))
    tl.set_sample_rate(rate)
    tl.set_events([], total)
    tr = tl._track_rect()
    try:
        for i in range(25):
            span = max(4, int(total * 0.6 ** i))
            for where in (0.0, 0.5, 1.0):
                lo = int((total - span) * where)
                tl.set_view(lo, lo + span)
                p = _Painter()
                tl._draw_axis(p, tr)
                for (a0, a1, at), (b0, _b1, bt) in zip(p.texts, p.texts[1:]):
                    assert a1 <= b0 and at != bt, (at, bt)
                assert all(tr.left() - 1 <= a0 and a1 <= tr.right() + 3 for a0, a1, _t in p.texts)
    finally:
        tl.deleteLater()


@pytest.mark.parametrize("spacing", [1, 3, 10, 40, 100, 480, 4800, 48_000])
@pytest.mark.parametrize("rate", [44_100, 48_000, 125e6])
def test_the_audio_axis(rate, spacing):
    """Labels read back as their tick's time exactly, at equal differences."""
    from swi3s_studio.ui.audio_view import _TimeAxis
    ax = _TimeAxis(orientation="bottom")
    ax.set_rate(rate)
    hi = spacing * 30.0
    (step, values), = ax.tickValues(0.0, hi, 600)
    texts = ax.tickStrings(values, 1.0, step)
    nums = [_value(t) for t in texts if t]
    secs = [v * 10.0 ** p for v, p in nums]
    for t, v in zip(texts, values):
        if t:
            n, p = _value(t)
            assert math.isclose(n * 10.0 ** p, v / rate, rel_tol=1e-9, abs_tol=1e-15)
    diffs = {round(b - a, 15) for a, b in zip(secs, secs[1:])}
    assert len(diffs) <= 1
    assert len(set(texts) - {""}) == len([t for t in texts if t])


def test_the_units():
    assert by_duration(10.0)[0] == "s" and by_duration(0.5)[0] == "ms"
    assert by_duration(3e-6)[0] == "µs" and by_duration(1e-12)[0] == "ns"
    assert by_step(2.0)[0] == "s" and by_step(5e-3)[0] == "ms" and by_step(1e-9)[0] == "µs"


def test_an_axis_with_a_span_always_has_a_labelled_tick():
    """6000 seeded Audio and Timeline views at audio and capture rates, 200 to 1500 px: each
    shows at least one labelled tick, by the rule's checks."""
    import random
    rng = random.Random(2)
    empty = []
    for _ in range(6000):
        rate = rng.choice([0, 8000, 44_100, 48_000, 96_000, 384_000, 3.072e6, 24.576e6, 96e6])
        px = rng.choice([200, 250, 300, 400, 600, 900, 1500])
        offset = rng.choice([0.0, 0.37, -2.5, 3600.0, 86400.0]) if rate else 0.0
        total = (rate or 24.576e6) * rng.choice([0.01, 1, 10, 600])
        span = max(2.0, total * 10 ** rng.uniform(-7, 0))
        lo = rng.uniform(0, max(0.0, total - span))
        ticks = time_ticks(lo, lo + span, rate_hz=rate, px=px, width=_FM.horizontalAdvance,
                           offset_s=offset)
        _check(ticks, lo, lo + span, px, rate, offset)
        if not any(t.text for t in ticks):
            empty.append((rate, px, lo, span, offset))
    assert empty == []


def test_a_span_the_labelled_time_cannot_resolve_has_no_ticks():
    """A millisecond three days after the labelled zero, at 96 MHz: it rounds to no span."""
    assert time_ticks(5e8, 5e8 + 1e-3, rate_hz=96e6, px=300, width=_FM.horizontalAdvance,
                      offset_s=86400 * 3) == []


def test_the_docstring_limits_of_a_tick():
    """Seeded axes over varied `gap_px`, from 2.5 x `gap_px` pixels up: with a rate and a
    span the labelled time resolves, each has a labelled tick; with no rate, a span holding no whole
    sample has none."""
    import random
    rng = random.Random(5)
    missing, extra = [], []
    for _ in range(20000):
        rate = rng.choice([0, 0, 8000, 44_100, 48_000, 1e6, 24.576e6, 96e6, 3.2e9])
        gap = rng.choice([2.0, 4.0, 8.0, 16.0, 40.0])
        px = rng.choice([2.5 * gap, 2.5 * gap + 0.01, 3 * gap, 30, 120, 800, 4000])
        lo = rng.choice([0.0, rng.uniform(0, 1e9), rng.uniform(-1e6, 1e6),
                         float(rng.randint(-50, 50))])
        span = 10 ** rng.uniform(-2, 10)
        offset = rng.choice([0.0, 1e-3, 123.456]) if rate else 0.0
        ticks = time_ticks(lo, lo + span, rate_hz=rate, px=px, width=_FM.horizontalAdvance,
                           offset_s=offset, gap_px=gap)
        if rate:
            resolves = ((lo + span) / rate + offset) - (lo / rate + offset) > 0
            if resolves and px >= 2.5 * gap and not any(t.text for t in ticks):
                missing.append((rate, gap, px, lo, span, offset))
        elif math.floor(lo + span) < math.ceil(lo) and ticks:
            extra.append((gap, px, lo, span))
    assert missing == [] and extra == []
