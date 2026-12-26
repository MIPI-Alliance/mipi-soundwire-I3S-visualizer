"""The Timing diagrams' label room and fit (`swi3s_studio/ui/timing_diagram.py`,
`inequality_diagram.py`), over the `diagram_style` keys that size what a band draws.

Pinned here, at every point of the tier, drawn whole and as a term, through the extents
harness (`diagram_extents.py`):
- every text box a panel paints lies within its plot and within the widget;
- every time axis draws its unit and at least one of its numbers;
- no paint raises;
- every numeric `diagram_style` key names a band whose height it sets (`_BAND_KEYS`), or is
  declared as setting none (`_NO_ROOM`);
- the diagram pane is at least as wide as the widest label the diagram draws, with its insets;
- no leader line crosses another, headed or not, and no layout reaches `_ROW_MAX`, in every
  crossing scan and in the page's reduced and maximized views, but at the points the running
  platform's `_CROSSING` names, where neither taller rows nor a further tier frees a leader;
- the batched search places every label where the per-spot search did, in every drawing
  whose leaders that search let cross none (`_FLOOR_CROSSED` names one whose floor search
  did), each drawn in a process of its own;
- a layout depends only on its inputs, not on the layouts made before it (`_RELAID`).

The default tier is the points the label-room class failed at, each band's keys at their
maxima together, and both specifications' Preferences at their maxima; the `slow` tier
(SWI3S_SLOW=1) sweeps every key at its maximum and at its minimum alone, every key high,
every key low and seeded random points, over every leg whole and the terms of seeded legs,
at 462 and 900 px.

Run: QT_QPA_PLATFORM=offscreen PYTHONPATH=.:tests python3 -m pytest tests/test_timing_family_layout.py
"""
import os
import random

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import diagram_extents as ext
import pytest
import timing_layout_platforms as tlp

pytestmark = [pytest.mark.gui]


@pytest.fixture(scope="module")
def _records():
    """The records of `timing_layout_platforms` hold for the configuration they were measured
    on, the platform's CPU architecture and default font (`record_mismatch`): elsewhere each
    test that compares a layout with them is skipped, naming the difference."""
    import platform

    import timing_layout_font as tlf
    mismatch = tlp.record_mismatch(tlf.running_family(), platform.machine())
    if mismatch:
        pytest.skip(mismatch)


NARROW = 462        # px: the pane's least width at the page's diagram font, 22 line heights
SPEC = "SWI3S_PHY2"

# Each band of a panel and the numeric `diagram_style` keys that size what it draws. Every
# line weight also sets the clearance kept around a text box (`_pad`), which every band holds.
_BAND_KEYS = {
    "time axis": ("font.axis.size", "axis.tick", "axis.weight"),
    "dimension lane": ("font.span.size", "span.head", "interval.head", "span.weight",
                       "interval.weight"),
    "flight": ("font.span.size", "flight.head", "flight.weight"),
    "chain lanes": ("font.span.size", "span.head", "margin.head", "margin.weight"),
    "signal row head": ("font.row.size", "font.level.size"),
    "panel heading": ("font.heading.size", "font.note.size"),
    "title": ("font.title.size",),
}
# The numeric keys that size no band: lines and marks drawn inside the signal rows, whose
# labels take another spot or taller rows (`_row_floor`), and the narrow column's label scale,
# which only shrinks labels.
_NO_ROOM = frozenset({
    "clock.weight", "data.weight", "vdd.weight", "gnd.weight", "gnd_offset.weight",
    "reference.weight", "valid.weight", "threshold.weight", "guide_dot.weight",
    "guide_dash.weight", "release.weight", "leader.weight", "threshold.head", "dot.radius",
    "release.length", "label.narrow"})
_NUMERIC = ("weight", "length", "font_size", "scale")


def _numeric_keys():
    from swi3s_studio.ui import diagram_style as ds
    return {k: v for k, v in ds.VALUES.items() if v[1] in _NUMERIC}


def _at(which, keys=None):
    """Every numeric key, or those of `keys`, at its maximum ("high") or minimum ("low")."""
    i = 3 if which == "high" else 2
    return {k: v[i] for k, v in _numeric_keys().items() if keys is None or k in keys}


def test_every_numeric_style_key_sizes_a_band_or_is_declared_to_size_none():
    """Every font size, weight, length and scale of `diagram_style.VALUES` is in a band of
    `_BAND_KEYS` or in `_NO_ROOM`, and no key is in both or names a key that is not there."""
    numeric = set(_numeric_keys())
    banded = {k for keys in _BAND_KEYS.values() for k in keys}
    assert numeric == banded | _NO_ROOM, sorted(numeric ^ (banded | _NO_ROOM))
    assert not banded & _NO_ROOM, sorted(banded & _NO_ROOM)


_TERMS: dict = {}


def _terms(spec):
    """At `spec`: the (leg, key) of every term drawn as flights (a panel with no signal rows),
    the term with the most signal rows and the one with the fewest, each leg's keys in order."""
    if spec not in _TERMS:
        from swi3s_studio.ui.timing_diagram import panels
        from swi3s_studio.ui.timing_view import _term_key
        flights, rows = [], []
        for leg in ext.legs(spec):
            secs = ext.sections(spec, leg)
            for key in ext.term_keys(spec, leg):
                pns = [pn for pn in panels(secs, key, _term_key) if pn.timeline is not None]
                if any(not pn.rows for pn in pns):
                    flights.append((leg, key))
                elif pns:
                    rows.append((sum(len(pn.rows) for pn in pns), leg, key))
        rows.sort(key=lambda r: r[0])
        _TERMS[spec] = (flights, rows[-1][1:], rows[0][1:])
    return _TERMS[spec]


def _points():
    """The default tier: (id, spec, leg, key or None for whole, width, values)."""
    out = []

    def add(name, spec, width, values, whole=(), terms=()):
        for leg in whole:
            out.append((f"{name} {spec} {width} {leg}", spec, leg, None, width, values))
        for leg, key in terms:
            out.append((f"{name} {spec} {width} {leg} {key}", spec, leg, key, width, values))

    two = ("MP_setup", "PM_hold")
    flights, heavy, light = _terms(SPEC)
    term2 = [(leg, ext.term_keys(SPEC, leg)[0]) for leg in two]
    for size in (1.586, 2.5):
        add(f"axis numbers {size}", SPEC, 900, {"font.axis.size": size}, whole=two)
    add("axis numbers 2.0", SPEC, NARROW, {"font.axis.size": 2.0}, whole=two)
    add("axis numbers 1.031", SPEC, 900, {"font.axis.size": 1.031}, terms=term2)
    add("axis weight 0.328", SPEC, 900, {"axis.weight": 0.328}, whole=two[:1], terms=term2[:1])
    add("axis tick 0.452", SPEC, 900, {"axis.tick": 0.452}, terms=term2)
    add("axis numbers 2.5 weight 0.6", SPEC, 900,
        {"font.axis.size": 2.5, "axis.weight": 0.6}, whole=two)
    add("axis numbers 2.5 weight 0.6", SPEC, 2400,
        {"font.axis.size": 2.5, "axis.weight": 0.6}, whole=two[:1], terms=term2[:1])
    for spec in ext.SPECS:
        for size in (2.35, 2.5):
            for width in (NARROW, 900):
                add(f"span labels {size}", spec, width, {"font.span.size": size},
                    terms=_terms(spec)[0])
    add("span labels 2.5", SPEC, NARROW, {"font.span.size": 2.5},
        terms=[("PM_hold", k) for k in ext.term_keys(SPEC, "PM_hold")
               if ("PM_hold", k) not in _terms(SPEC)[0]])
    for spec in ext.SPECS:
        add("all high", spec, NARROW, _at("high"), whole=ext.legs(spec))
        add("all high", spec, NARROW, _at("high"), terms=[heavy, light, flights[0]])
    add("all high", SPEC, 900, _at("high"), terms=[heavy, light, flights[0]])
    for band, keys in _BAND_KEYS.items():
        add(f"band {band} at its maxima", SPEC, NARROW, _at("high", keys), whole=two,
            terms=[flights[0], heavy, light])
    return out


def _slow_points():
    """The slow tier: style points × {462, 900} × every leg whole and the terms of 9 seeded
    legs, at the first specification."""
    rng = random.Random(1010)
    numeric = _numeric_keys()
    styles = {"defaults": {}, "all high": _at("high"), "all low": _at("low")}
    for k, (_d, _kind, lo, hi) in numeric.items():
        styles[f"{k} high"], styles[f"{k} low"] = {k: hi}, {k: lo}
    for i in range(12):
        styles[f"random {i}"] = {k: round(rng.uniform(lo, hi), 3)
                                 for k, (_d, _kind, lo, hi) in numeric.items()}
    legs = ext.legs(SPEC)
    sampled = rng.sample(legs, 9)
    out = []
    for name, values in styles.items():
        for width in (NARROW, 900):
            out += [(f"{name} {width} {leg}", SPEC, leg, None, width, values) for leg in legs]
            out += [(f"{name} {width} {leg} {key}", SPEC, leg, key, width, values)
                    for leg in sampled for key in ext.term_keys(SPEC, leg)]
    return out


def _check(spec, leg, key, width, values):
    drawn = ext.draw(spec, leg, width, values, key)
    try:
        bad = [f"outside: {o}" for o in ext.outside(drawn)]
        bad += [f"axis without numbers or unit: {a}" for a in ext.axes(drawn)
                if a[1] < 1 or a[2] != 1]
        bad += [f"paint raised: {e!r}" for e in drawn.raised]
        assert drawn.painted, "nothing painted"
        assert not bad, bad[:6]
    finally:
        ext.close(drawn)


_DEFAULT = _points()
# The running platform's default-tier points where a label lies outside its panel
# (`timing_layout_platforms.CLIPPED`), each a strict expected failure.
_CLIPPED = tlp.CLIPPED[tlp.platform()]


@pytest.mark.parametrize("spec,leg,key,width,values", [
    pytest.param(*p[1:], id=p[0], marks=[pytest.mark.xfail(
        strict=True, reason="a label lies outside its panel")]
        if p[0] in _CLIPPED else []) for p in _DEFAULT])
@pytest.mark.usefixtures("_records")
def test_every_label_lies_in_its_panel_and_every_axis_draws_its_numbers(
        spec, leg, key, width, values):
    """At each point of the default tier, drawn at its width or the diagram's least width:
    every text box in its panel's plot and in the widget, every axis with its unit and a
    number, and no paint raising; at the points of the running platform's `_CLIPPED`, a label
    lies outside its panel."""
    _check(spec, leg, key, width, values)


@pytest.mark.slow
@pytest.mark.usefixtures("_records")
def test_every_label_lies_in_its_panel_over_the_full_style_grid():
    """`test_every_label_lies_in_its_panel_and_every_axis_draws_its_numbers` over the slow
    tier's points."""
    failed = []
    for name, spec, leg, key, width, values in _slow_points():
        try:
            _check(spec, leg, key, width, values)
        except AssertionError as exc:
            failed.append((name, str(exc)[:200]))
    assert not failed, (len(failed), failed[:10])


def test_the_diagram_pane_holds_the_widest_label_it_draws():
    """With span labels at their largest, a term drawn as flights and maximized (at full
    scale, its columns side by side) sets the diagram pane's least width to at least each
    column's widest label and the plot's insets, which is wider than 22 line heights."""
    from PySide6.QtWidgets import QApplication

    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.timing_view import TimingView
    QApplication.instance() or QApplication([])
    leg, key = _terms(SPEC)[0][0]
    ds.set_preview({"colors": {}, "values": {"font.span.size": 2.5}})
    try:
        tv = TimingView()
        tv.flush_recompute()
        tv._on_term_clicked(key, leg)
        tv.set_diagram_maximized(True)
        d = tv._diagram
        drawn = ext.Drawn(d, d.width(), d.height())
        with ext._recording(drawn):
            d.grab()
        widest = max(b.width() for pt in drawn.painted for b, _ in pt.texts)
        assert tv._diagram_pane.minimumWidth() == tv._diagram_min_width()
        assert tv._diagram_min_width() >= len(d.columns()) * (widest + 1.2 * d._lh())
        assert tv._diagram_min_width() > 22 * d.fontMetrics().height()
        tv.close()
    finally:
        ds.set_preview(None)


# Every default-tier point's placements, as `diagram_extents.placements` records them, laid
# out by the per-spot search the batched search (`_Ink.boxes_free`, `_Ink.lead_faults`) replaces,
# on the running platform (`timing_layout_platforms.PLACEMENTS`).
_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _recorded(key=None):
    """The placement record of the platform `key`, the running platform's by default."""
    import json
    name = tlp.PLACEMENTS[key or tlp.platform()]
    with open(os.path.join(_FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


# The running platform's points whose drawing differs from their record with no leaders of the
# record crossing (`timing_layout_platforms.FLOOR_CROSSED`), and its touching points whose
# drawing crosses more pairs than their record (`timing_layout_platforms.MORE_PAIRS`).
_FLOOR_CROSSED = tlp.FLOOR_CROSSED[tlp.platform()]
_MORE_PAIRS = tlp.MORE_PAIRS[tlp.platform()]


def _touching(recorded) -> bool:
    """Whether two leader lines of a recorded panel meet, ends included (`_segs_cross`)."""
    from PySide6.QtCore import QPointF

    from swi3s_studio.ui.timing_diagram import _segs_cross
    for panel in recorded["panels"]:
        ls = [[(QPointF(*a), QPointF(*b)) for a, b in zip(lead, lead[1:])]
              for lead in panel["leaders"]]
        if any(_segs_cross(*a, *b) for i, x in enumerate(ls) for y in ls[i + 1:]
               for a in x for b in y):
            return True
    return False


_DRAW_ALONE = """
import json, sys
sys.path[:0] = sys.argv[2:]
import conftest  # noqa: F401  offscreen, throwaway settings
import diagram_extents as ext
spec, leg, key, width, values, first = json.loads(sys.argv[1])
if first is not None:
    from PySide6.QtGui import QFont, QFontMetricsF
    from PySide6.QtWidgets import QApplication
    from swi3s_studio.ui.timing_diagram import _design
    QApplication.instance() or QApplication([])
    font = QFont(ext._font())
    font.setPointSizeF(first)
    QFontMetricsF(_design(font)).horizontalAdvance("0")
print(json.dumps(ext.placements(ext.draw(spec, leg, width, values, key))))
"""


def _placed_alone(spec, leg, key, width, values, first=None) -> dict:
    """`ext.placements` of a point drawn in a process of its own, after the `_design` copy of
    a font at the point size `first` measured its text where given: fonts whose pixel sizes
    round alike share one font engine, the first made setting their text's widths, so a
    drawing in a process that drew others before can measure its text otherwise."""
    import json
    import subprocess
    import sys
    tests = os.path.dirname(os.path.abspath(__file__))
    out = subprocess.run(
        [sys.executable, "-c", _DRAW_ALONE,
         json.dumps([spec, leg, key, width, values, first]), tests, os.path.dirname(tests)],
        capture_output=True, text=True, check=True, timeout=600)
    return json.loads(out.stdout.strip().splitlines()[-1])


def _crossed_pairs(placed) -> int:
    """The pairs of a recorded drawing's leader lines, panel by panel, that cross at a point
    inside a piece of each (`ext.crossings`)."""
    n = 0
    for panel in placed["panels"]:
        ls = [list(zip(lead, lead[1:])) for lead in panel["leaders"]]
        n += sum(any(ext._proper_cross(a, b, c, e) for (a, b) in x for (c, e) in y)
                 for i, x in enumerate(ls) for y in ls[i + 1:])
    return n


def _check_placed(name, spec, leg, key, width, values):
    want = _recorded()[name]
    got = _placed_alone(spec, leg, key, width, values)
    if name in _MORE_PAIRS:
        assert _crossed_pairs(got) > _crossed_pairs(want), (
            "crosses no more pairs of leaders than its record: drop it from MORE_PAIRS")
        pytest.xfail("its leaders cross at every row height and tier, more pairs than its "
                     "record's")
    if _touching(want) or name in _FLOOR_CROSSED:
        assert _crossed_pairs(got) <= _crossed_pairs(want)
        pytest.skip("its recorded leaders cross or touch: the leader rule moves them, "
                    "crossing no more pairs")
    assert got["size"] == want["size"]
    assert len(got["panels"]) == len(want["panels"])
    for g, w in zip(got["panels"], want["panels"]):
        assert [list(t) for t in g["texts"]] == w["texts"]
        assert g["leaders"] == w["leaders"]


def _pinned(name, recorded) -> bool:
    """Whether the pin compares the point `name` with its record to the bit: its recorded
    leaders touch none and it is not one of `_FLOOR_CROSSED` or `_MORE_PAIRS`."""
    return not (_touching(recorded[name]) or name in _FLOOR_CROSSED or name in _MORE_PAIRS)


@pytest.mark.parametrize("key", sorted(tlp.PLACEMENTS))
def test_every_platforms_placement_record_covers_the_default_tier(key):
    """Each platform's placement record holds every default-tier point and no other; each
    point of its `MORE_PAIRS` is in its crossing set and its record shows leaders touching,
    and no point of its `FLOOR_CROSSED` does."""
    recorded = _recorded(key)
    assert sorted(recorded) == sorted(p[0] for p in _DEFAULT)
    more = tlp.MORE_PAIRS[key]
    assert more <= tlp.CROSSING[key], sorted(more - tlp.CROSSING[key])
    assert [n for n in sorted(more) if not _touching(recorded[n])] == []
    assert [n for n in sorted(tlp.FLOOR_CROSSED[key]) if _touching(recorded[n])] == []


@pytest.mark.parametrize("spec,leg,key,width,values", [
    pytest.param(*p[1:], id=p[0]) for p in _DEFAULT])
@pytest.mark.usefixtures("_records")
def test_the_batched_search_places_every_label_where_the_per_spot_search_did(
        request, spec, leg, key, width, values):
    """At each point of the default tier whose recorded leaders cross or touch none, the
    drawing's size and every panel's text boxes and leader lines, drawn in a process of its
    own (`_placed_alone`), equal those recorded from the per-spot search, to the bit."""
    _check_placed(request.node.callspec.id, spec, leg, key, width, values)


@pytest.mark.parametrize("first", [10.08, 9.45])
@pytest.mark.usefixtures("_records")
def test_a_placement_pin_row_holds_whatever_fonts_were_made_before_it(first):
    """A pin row's drawing, in a process whose first text was measured in the `_design` copy
    of a point-size font (`first` pt, at a pixel size that rounds as the drawing's text
    does), equals the same drawing made first, and the row holds. The row is the first
    default-tier point at a 2.0 axis font that the running platform's record pins."""
    recorded = _recorded()
    p = next(p for p in _DEFAULT if p[5].get("font.axis.size") == 2.0
             and _pinned(p[0], recorded))
    assert _placed_alone(*p[1:], first=first) == _placed_alone(*p[1:])
    _check_placed(*p)


def _whole_cases():
    """The whole-inequality cases the crossing scan draws: `test_inequality_diagram`'s."""
    import test_inequality_diagram as tid
    return list(tid._LABEL_CASES) + list(tid._CASES)


def _scan_points(slow):
    """(id, sections, leg, key or None, width): the default inputs' every leg whole and every
    term at the first specification, at 380 and 462 px; in the slow tier every case of
    `_whole_cases` × every leg × 7 widths, and the terms at 380, 462 and 900 px."""
    import test_inequality_diagram as tid
    out = []
    cases = _whole_cases() if slow else [c for c in _whole_cases() if c[0] == "default"]
    widths = (380, 462, 600, 900, 1200, 1580, 2400) if slow else (380, 462)
    for name, spec, example in cases:
        for leg in tid._legs(spec, example):
            for width in widths:
                out.append((f"{name} {leg} {width}", (spec, example), leg, None, width))
    for width in ((380, 462, 900) if slow else (380,)):
        for leg in ext.legs(SPEC):
            out += [(f"{SPEC} {leg} {key} {width}", SPEC, leg, key, width)
                    for key in ext.term_keys(SPEC, leg)]
    return out


def _draw_point(source, leg, key, width, values=None, view=None):
    """A scan point drawn (`_scan_points`), at the style `values` and in the page's `view`
    (`ext.VIEWS`) where given."""
    if isinstance(source, str):
        return ext.draw(source, leg, width, values, key, view)
    import test_inequality_diagram as tid
    return ext.draw_sections(tid._sections(*source, leg), leg, width, values, key, view)


def _view_points():
    """(id, specification, leg, key or None, width, view): every leg whole and every term at
    the first specification as the page draws them, reduced beside the inequalities at 380,
    420 and 462 px and maximized at 900, 966, 1200 and 1499 px."""
    return [(f"{view} {leg} {key or 'whole'} {width}", SPEC, leg, key, width, view)
            for view, widths in (("reduced", (380, 420, 462)),
                                 ("maximized", (900, 966, 1200, 1499)))
            for leg in ext.legs(SPEC) for key in (None, *ext.term_keys(SPEC, leg))
            for width in widths]


def _check_crossings(source, leg, key, width, values=None, view=None, rows=True):
    """No two leader lines of a panel cross, and with `rows` the rows stay under `_ROW_MAX`."""
    from swi3s_studio.ui import timing_diagram as td
    drawn = _draw_point(source, leg, key, width, values, view)
    try:
        d = drawn.widget
        assert not rows or d._row_floor() < td._ROW_MAX * d._lh()
        assert not ext.crossings(drawn)
    finally:
        ext.close(drawn)


# The slow scan's points where a chain lane takes a further tier, or the rows grow, so that
# no leader crosses another; checked in the default tier.
_TIERED = frozenset({"keeper slow PM_hold 2400", "turn-on late PM_hold_ho 2400",
                     "EDE MP_contention 1580"})
_SCAN = _scan_points(slow=False) + [p for p in _scan_points(slow=True) if p[0] in _TIERED]
# The running platform's points where a leader crosses another at every row height and tier
# (`timing_layout_platforms.CROSSING`), each a strict expected failure.
_CROSSING = tlp.CROSSING[tlp.platform()]


def _crossing(points):
    """`points` as parameters, each one `_CROSSING` names a strict expected failure."""
    return [pytest.param(*p[1:], id=p[0], marks=[pytest.mark.xfail(
        strict=True, reason="a leader crosses another at every row height and tier")]
        if p[0] in _CROSSING else []) for p in points]


@pytest.mark.parametrize("source,leg,key,width", _crossing(_SCAN))
@pytest.mark.usefixtures("_records")
def test_no_leader_crosses_another(source, leg, key, width):
    """Every leg of the default inputs drawn whole, and every term at the first
    specification, at the pane's narrowest widths: no two leader lines of a panel cross at a
    point inside both, headed or not, and the rows stay under `_ROW_MAX`."""
    _check_crossings(source, leg, key, width)


@pytest.mark.parametrize("source,leg,key,width,view", _crossing(_view_points()))
@pytest.mark.usefixtures("_records")
def test_no_leader_crosses_another_in_the_pages_views(source, leg, key, width, view):
    """`test_no_leader_crosses_another` over `_view_points`: the page's reduced and maximized
    views."""
    _check_crossings(source, leg, key, width, view=view)


@pytest.mark.parametrize("spec,leg,key,width,values", _crossing(_DEFAULT))
@pytest.mark.usefixtures("_records")
def test_no_leader_crosses_another_at_every_style_point(spec, leg, key, width, values):
    """No two leader lines of a panel cross at every point of the default tier's styles, where
    the rows may reach `_ROW_MAX` to hold labels the styles make large."""
    _check_crossings(spec, leg, key, width, values, rows=False)


@pytest.mark.slow
@pytest.mark.usefixtures("_records")
def test_no_leader_crosses_another_over_every_case_and_width():
    """`test_no_leader_crosses_another` over the slow tier's points: the points that cross
    are those `_CROSSING` names."""
    failed, points = [], _scan_points(slow=True)
    for name, source, leg, key, width in points:
        try:
            _check_crossings(source, leg, key, width)
        except AssertionError:
            failed.append(name)
    assert sorted(failed) == sorted(_CROSSING & {p[0] for p in points})


def test_every_platforms_sets_name_only_points_their_tests_draw():
    """Each platform's crossing set names points of the crossing scans, the page's views or
    the default tier's styles, and its clipped set points of the default tier, so each of
    their names is a strict expected failure of a test."""
    names = {p[0] for p in _SCAN + _view_points() + _DEFAULT + _scan_points(slow=True)}
    assert {k: sorted(v - names) for k, v in tlp.CROSSING.items()} == {
        k: [] for k in tlp.CROSSING}
    default = {p[0] for p in _DEFAULT}
    assert {k: sorted(v - default) for k, v in tlp.CLIPPED.items()} == {
        k: [] for k in tlp.CROSSING}


def test_a_platform_with_no_record_of_its_own_fails(monkeypatch):
    """`timing_layout_platforms.platform` gives the running platform's key, and raises on a
    platform no record holds rather than reading another platform's."""
    import sys
    monkeypatch.setattr(sys, "platform", "darwin")
    assert tlp.platform() == "darwin"
    monkeypatch.setattr(sys, "platform", "sunos5")
    with pytest.raises(LookupError, match="sunos5"):
        tlp.platform()


def _repainted(d, width):
    """`d` laid out at `width` once the width settles (`_refloor`) and at its minimum height,
    painted, its paint recorded."""
    d.resize(width, 600)
    d._refloor()
    d.resize(width, d.minimumHeight())
    drawn = ext.Drawn(d, d.width(), d.height())
    with ext._recording(drawn):
        d.grab()
    return drawn


def _lines_through_text(drawn) -> list:
    """(panel title, text) for each text box a painted line runs through, half a pixel in."""
    from swi3s_studio.ui.timing_diagram import _seg_hits
    return [(pt.panel.title, text) for pt in drawn.painted for r, text in pt.texts
            if any(_seg_hits(*s, r.adjusted(0.5, 0.5, -0.5, -0.5)) for s in pt.segs)]


# Scan points whose chain lanes take further tiers, laid out where a layout made under other
# tiers could be painted in their place.
_RELAID = ("default PM_hold 380", "default PM_hold 462", "keeper slow PP_hold_ho 2400",
           "keeper slow PM_hold 2400", "EDE MP_contention 1580")


# A point whose chain lanes' further tiers move the row floor: a search that started from
# another layout's tiers settles on another floor. A line runs through one of its text boxes.
_RELAID_FLOOR = ("default PM_hold 462", {"font.span.size": 2.5})


def _relaid_points():
    """(id, sections, leg, key or None, width, style values or None, lines clear of text)."""
    out = [pytest.param(*p[1:], None, True, id=p[0])
           for p in _scan_points(slow=True) if p[0] in _RELAID]
    name, values = _RELAID_FLOOR
    p = next(p for p in _scan_points(slow=False) if p[0] == name)
    return out + [pytest.param(*p[1:], values, False, id=f"span 2.5 {name}")]


@pytest.mark.parametrize("source,leg,key,width,values,clear", _relaid_points())
def test_a_layout_depends_only_on_its_inputs(source, leg, key, width, values, clear,
                                             monkeypatch):
    """A diagram laid out at another width and back, shown again with the same sections, and
    painted again with no layout kept (`_spots`), places every label where the same diagram
    laid out fresh does, and where one that keeps no layout at all does, at the same height,
    all at the style `values`; with `clear` no line it paints runs through a text box."""
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui import timing_diagram as td
    with monkeypatch.context() as m:
        m.setattr(td, "_SPOTS_MAX", 0)
        kept_none = _draw_point(source, leg, key, width, values)
        searched = ext.placements(kept_none)
        ext.close(kept_none)
    fresh = _draw_point(source, leg, key, width, values)
    ds.set_preview({"colors": {}, "values": dict(values or {})})
    try:
        d, want = fresh.widget, ext.placements(fresh)
        assert want == searched
        assert not clear or not _lines_through_text(fresh)
        _repainted(d, fresh.width + 300)
        back = _repainted(d, fresh.width)
        assert (back.height, ext.placements(back)) == (fresh.height, want)
        d.show_inequality(d.leg_title, list(d._sections))
        assert ext.placements(_repainted(d, fresh.width)) == want
        d._spots.clear()
        again = _repainted(d, fresh.width)
        assert (again.height, ext.placements(again)) == (fresh.height, want)
        assert not clear or not _lines_through_text(again)
    finally:
        ds.set_preview(None)
        ext.close(fresh)


@pytest.mark.usefixtures("_records")
def test_a_chain_lane_at_its_last_tier_does_not_grow_the_rows():
    """A chain label whose leader crosses another with its lane at its last further tier
    (`inequality_diagram._TIER_MORE`) counts no label without a free spot, so the rows are
    not grown for it, and its crossing stays one the scan sees. The label is that of the
    first scan point of the running platform's crossing set with a lane at its last tier."""
    from swi3s_studio.ui import inequality_diagram as idg
    drawn = None
    for p in _SCAN:
        if p[0] not in _CROSSING:
            continue
        drawn = _draw_point(*p[1:])
        if max((max(v) for v in drawn.widget._tier_more.values()), default=0) == idg._TIER_MORE:
            break
        ext.close(drawn)
        drawn = None
    assert drawn is not None, "no scan point of the crossing set has a lane at its last tier"
    try:
        d = drawn.widget
        assert ext.crossings(drawn)
        d._lay_out_unseen(d._row_floor())
        assert d._misses == 0
    finally:
        ext.close(drawn)


def test_box_edges_are_kept_only_for_the_held_lists(monkeypatch):
    """`_Ink._edges_of` keeps the edges of the lists a panel holds (its boxes, heads and dots),
    keyed by list and length, and is asked for no other list."""
    from swi3s_studio.ui import timing_diagram as td
    real, seen = td._Ink._edges_of, []

    def spy(self, rects):
        seen.append(any(rects is held for held in (self.boxes, self.heads, self.dots)))
        return real(self, rects)

    monkeypatch.setattr(td._Ink, "_edges_of", spy)
    ext.close(ext.draw(SPEC, "PP_hold", 380))
    assert seen and all(seen)
