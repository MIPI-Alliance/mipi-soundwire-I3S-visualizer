"""The Timing diagrams' extents harness: one diagram drawn at a style, recording every text
box each panel paints with that panel's plot, every line it paints, and any exception a
paint raises.

`draw(spec, leg, width, values, key)` lays out the leg's inequality drawn whole (`key` None)
or its term `key`, at Manager and Peripheral `spec`, `width` px wide or the diagram's
`min_width` where that is wider, at the `diagram_style` values `values` (a preview, the
stored settings untouched), in the page's diagram font at full scale, side by side from
1500 px; with `view` "reduced" or "maximized" as the page draws it beside the inequalities
(stacked, at the reduced scale) or maximized (side by side, at full scale). It returns a
`Drawn`. `outside(drawn)` lists the text boxes outside their plot or
the widget, `axes(drawn)` each axis's numbers and unit per panel.
"""
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SPECS = ("SWI3S_PHY2", "SW13_1V2")
SIDE_BY_SIDE_FROM = 1500      # px: a diagram this wide or wider is drawn side by side


@dataclass
class Painted:
    """One panel as painted: the panel, its plot (the plot's width, from the panel's top to
    where it ends), its text boxes with their text, its line segments and its labels' leader
    lines, each its points from its box to its end."""
    panel: object
    plot: object
    texts: list
    segs: list
    leaders: list = field(default_factory=list)


@dataclass
class Drawn:
    """A drawn diagram: the widget, its width and height, the panels painted and the
    exceptions its paints raised."""
    widget: object
    width: int
    height: int
    painted: list = field(default_factory=list)
    raised: list = field(default_factory=list)


_RESULTS: dict = {}


def _results(spec):
    from swi3s_studio.timing import CalcInputs, compute
    if spec not in _RESULTS:
        inp = CalcInputs(Man_spec=spec, Per_spec=spec)
        _RESULTS[spec] = (inp, compute(inp))
    return _RESULTS[spec]


def legs(spec):
    """The legs drawn whole at `spec`: every leg its breakdowns apply to."""
    from swi3s_studio.timing.timeline import WHOLE_LEGS
    _, res = _results(spec)
    return [leg for leg in WHOLE_LEGS if not res.breakdowns[leg].not_applicable]


def sections(spec, leg):
    """The leg's two sections at `spec`, "Specification" and "Example", each cornered."""
    from swi3s_studio.timing.timeline import leg_timeline
    from swi3s_studio.ui.timing_diagram import DiagramSection
    inp, res = _results(spec)
    tl = leg_timeline(inp, leg)
    terms = list(res.breakdowns[leg].terms)
    return [DiagramSection(label, tl, terms, corner="Corner")
            for label in ("Specification", "Example")]


def term_keys(spec, leg):
    """The highlight key of every term of `leg` at `spec`, sorted."""
    from swi3s_studio.ui.timing_view import _term_key
    return sorted({_term_key(t.symbol) for t in sections(spec, leg)[0].terms})


def _font():
    from swi3s_studio.ui import timing_view as tv
    f = tv._base_font()
    f.setPixelSize(tv._FONT_DIAGRAM)
    return f


@contextmanager
def _recording(drawn):
    """Record each panel the widget paints into `drawn`, with the leader each of its labels
    takes (`_search`, or a replayed layout's), and each exception a paint raises."""
    from PySide6.QtCore import QRectF
    from test_timing_diagram_layout import _Recorder, _widget_paint

    from swi3s_studio.ui.timing_diagram import TimingDiagram
    real_panel, real_paint = TimingDiagram._paint_panel, TimingDiagram.paint_diagram
    real_search, real_replayed = TimingDiagram._search, TimingDiagram._replayed
    leaders: list = []
    on = [False]

    def took(chosen):
        if on[0] and chosen is not None and chosen[1] is not None:
            leaders.append([(q.x(), q.y()) for q in chosen[1]])

    def search(self, *a, **k):
        got = real_search(self, *a, **k)
        took(got[0])
        return got

    def replayed(self, *a, **k):
        got = real_replayed(self, *a, **k)
        if got is not None:
            took(got[0])
        return got

    def panel(self, p, pn, y0, row_h):
        if not _widget_paint(p):
            return real_panel(self, p, pn, y0, row_h)
        texts, segs, dots = [], [], []
        leaders.clear()
        on[0] = True
        try:
            end = real_panel(self, _Recorder(p, texts, segs, dots), pn, y0, row_h)
        finally:
            on[0] = False
        left, right = self._plot_x()
        drawn.painted.append(Painted(pn, QRectF(left, y0, right - left, end - y0), texts, segs,
                                     list(leaders)))
        return end

    def paint(self, p):
        try:
            return real_paint(self, p)
        except Exception as exc:
            drawn.raised.append(exc)
            raise

    TimingDiagram._paint_panel, TimingDiagram.paint_diagram = panel, paint
    TimingDiagram._search, TimingDiagram._replayed = search, replayed
    try:
        yield
    finally:
        TimingDiagram._paint_panel, TimingDiagram.paint_diagram = real_panel, real_paint
        TimingDiagram._search, TimingDiagram._replayed = real_search, real_replayed


VIEWS = {"reduced": (False, True), "maximized": (True, False)}   # side by side, reduced


def draw(spec: str, leg: str, width: int, values: Optional[dict] = None,
         key: Optional[str] = None, view: Optional[str] = None) -> Drawn:
    """`leg` at `spec` drawn whole (`key` None) or its term `key`, at `values`, laid out at
    `width` or the diagram's `min_width` where that is wider, at its minimum height, in the
    page's `view` where given (`VIEWS`)."""
    return draw_sections(sections(spec, leg), leg, width, values, key, view)


def draw_sections(secs: list, leg: str, width: int, values: Optional[dict] = None,
                  key: Optional[str] = None, view: Optional[str] = None) -> Drawn:
    """`draw` of the sections `secs` of `leg`."""
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui import timing_view as tv
    from swi3s_studio.ui.inequality_diagram import InequalityDiagram
    ds.set_preview({"colors": {}, "values": dict(values or {})})
    try:
        d = InequalityDiagram(tv._subscript, tv._term_key)
        d.setFont(_font())
        d.resize(width, 600)
        if view is None:
            d.set_side_by_side(width >= SIDE_BY_SIDE_FROM)
        else:
            d.set_side_by_side(VIEWS[view][0], reduced=VIEWS[view][1])
        if key is None:
            d.show_inequality(tv._heading_title(leg), secs)
        else:
            d.show_term(leg, key, secs)
        w = max(width, d.min_width())
        d.resize(w, d.minimumHeight())
        drawn = Drawn(d, d.width(), d.height())
        with _recording(drawn):
            d.grab()
        return drawn
    finally:
        ds.set_preview(None)


def outside(drawn: Drawn) -> list:
    """(panel title, text, px past) for each text box outside its plot or the widget, half a
    pixel allowed."""
    from PySide6.QtCore import QRectF
    widget = QRectF(0, 0, drawn.width, drawn.height).adjusted(-0.5, -0.5, 0.5, 0.5)
    out = []
    for pt in drawn.painted:
        plot = pt.plot.adjusted(-0.5, -0.5, 0.5, 0.5)
        for box, text in pt.texts:
            if not (plot.contains(box) and widget.contains(box)):
                past = max(pt.plot.left() - box.left(), box.right() - pt.plot.right(),
                           pt.plot.top() - box.top(), box.bottom() - pt.plot.bottom())
                out.append((pt.panel.title, text, round(past, 1)))
    return out


def is_number(text: str) -> bool:
    return text.lstrip("-").replace(".", "", 1).isdigit()


def axes(drawn: Drawn) -> list:
    """(panel title, numbers drawn, unit drawn) for each painted panel that draws a time
    axis: one with a timeline that has signal rows or is drawn whole."""
    out = []
    for pt in drawn.painted:
        pn = pt.panel
        if pn.timeline is None or not (pn.rows or getattr(pn, "whole", None) is not None):
            continue
        texts = [t for _, t in pt.texts]
        out.append((pn.title, sum(map(is_number, texts)), texts.count("ns")))
    return out


def placements(drawn: Drawn) -> dict:
    """The drawing's size, and panel by panel every text box painted ([text, x, y, width,
    height]) and every leader line ([[x, y], …] from its box to its end)."""
    return {"size": [drawn.width, drawn.height],
            "panels": [{"texts": [[t, b.x(), b.y(), b.width(), b.height()] for b, t in pt.texts],
                        "leaders": [[list(q) for q in lead] for lead in pt.leaders]}
                       for pt in drawn.painted]}


def _proper_cross(p, q, r, t) -> bool:
    """Whether the segments p–q and r–t cross at a point inside both (a touch is not one)."""
    def side(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    e = 1e-9
    d1, d2, d3, d4 = side(r, t, p), side(r, t, q), side(p, q, r), side(p, q, t)
    return ((d1 > e and d2 < -e) or (d1 < -e and d2 > e)) and \
        ((d3 > e and d4 < -e) or (d3 < -e and d4 > e))


def crossings(drawn: Drawn) -> list:
    """(panel title, i, j) for each pair of a panel's leader lines, the i-th and j-th, that
    cross at a point inside a piece of each."""
    out = []
    for pt in drawn.painted:
        ls = [list(zip(lead, lead[1:])) for lead in pt.leaders]
        out += [(pt.panel.title, i, j) for i in range(len(ls)) for j in range(i + 1, len(ls))
                if any(_proper_cross(*a, *b) for a in ls[i] for b in ls[j])]
    return out


def close(drawn: Drawn) -> None:
    from PySide6.QtWidgets import QApplication
    drawn.widget.close()
    drawn.widget.deleteLater()
    QApplication.processEvents()
