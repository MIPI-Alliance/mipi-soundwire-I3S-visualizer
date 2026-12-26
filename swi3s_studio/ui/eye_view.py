"""Timing view — where data transitions land relative to the forwarded clock.

A probe placed at a sub-optimal point on the bus (eroding setup/hold margin) shows
up as transitions creeping toward the sample point. Two histograms share the Y axis
and meet at the sample point: setup on the left (time before the sample point) and
hold on the right (time after). Each side scales and bins to its own margins, so a
long-UI region (a slow-clock section) keeps hold detail that a single symmetric axis
would crush. The wheel over a side zooms that side alone, 0 kept at the join, and
re-bins it over the shown span; Reset Zoom shows both whole. Each transition contributes one setup and one hold, split into the four
(clock-edge polarity × data-transition direction) types so a duty-skewed edge or an
asymmetric data slew (rise vs fall) stands out. Log Y so a single edge too close to
the sample point (count = 1) is still visible.

A multi-select filter narrows the transitions to any union of drivers (manager /
peripheral), data ports, or columns, so you can see whose edges are marginal. CDS (Column
0, the control stream) is included by default; "All excl. CDS" removes it. A "View Worst
UI" navigator jumps the shared cursor to the worst transitions so they can be inspected in
the Raw Capture pane.

Compute lives in `analysis.bus_timing`; this view only renders it. The plot aggregates
the region, so it has no time cursor; the region selector follows the playhead (set_cursor).
"""
from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..analysis.bus_timing import measure_bus_timing
from . import line_style
from .click_label import ClickLabel
from .port_names import menu_text, with_name
from .theme import VizTheme, analyzer_stylesheet

# Y is plotted as log10(count) in a LINEAR view: the counts are transformed here, and
# pyqtgraph's log mode is not used. This floor is the display baseline: the x-axis line and
# the level bars fill down to it. It sits below log10(1)=0 so a single-count bar still
# draws a visible sliver above the axis.
_LOG_FLOOR = -0.35

# Horizontal zoom: one wheel notch (120) scales a side's shown span by this factor; the
# narrowest span holds 4 sample periods or a thousandth of the side's full span.
_ZOOM_STEP = 1.25
_ZOOM_MIN_BINS = 4
_ZOOM_MAX = 1000.0


def _grid_alpha() -> float:
    """The histograms' gridlines: three quarters of the theme's plot-grid opacity, a
    shade lighter than a trace pane's behind the bars."""
    return 0.75 * VizTheme.PLOT_GRID_ALPHA


def _cat_specs():
    """The four transition categories — (clock rising?, data rising?, label, colour) —
    read live (line_style's `timing` kind: the user's choice, else the theme's) so a theme
    switch or a preference change recolours them. By default clock polarity picks the hue
    family (rising = cool, falling = warm); data direction picks the shade within it."""
    p = line_style.palette("timing")
    return [
        (True,  True,  "clk↑ dat↑", p[0]),   # blue
        (True,  False, "clk↑ dat↓", p[1]),   # cyan
        (False, True,  "clk↓ dat↑", p[2]),   # gold
        (False, False, "clk↓ dat↓", p[3]),   # red
    ]


class _MultiMenu(QMenu):
    """A menu that stays open when a checkable item is toggled (so several filter groups
    can be (un)checked in one visit); non-checkable items (the presets) close it."""

    def mouseReleaseEvent(self, event):  # noqa: N802 (Qt signature)
        act = self.activeAction()
        if act is not None and act.isCheckable() and act.isEnabled():
            act.trigger()                 # toggle in place, keep the menu up
            return
        super().mouseReleaseEvent(event)


class _XZoomBox(pg.ViewBox):
    """A ViewBox that hands its wheel to `on_wheel(delta)` and neither pans nor zooms by
    itself, so the pane sets each side's range with 0 kept at the join."""

    def __init__(self, on_wheel) -> None:
        super().__init__()
        self._on_wheel = on_wheel

    def wheelEvent(self, ev, axis=None):  # noqa: N802 (pyqtgraph signature)
        self._on_wheel(ev.delta())
        ev.accept()


class EyeView(QWidget):
    """Combined setup/hold margin histogram, rendered from a Capture's raw edges."""

    sampleSelected = Signal('qlonglong')     # jump the shared cursor to a tight transition

    def __init__(self) -> None:
        super().__init__()
        self.setStyleSheet(analyzer_stylesheet())
        self._timing = None
        self._capture = None
        self._recovered_clock = None  # DLV (row_sync_samples, ui) — mid-UI sample-point model
        self._sections: list[dict] = []   # per-section UI stats (kept for callers; not drawn)
        self._segments: list[dict] = []   # decode segments (start_ui, column_count) for tr_column
        self._regions: list[dict] = []    # audio-mode regions (Session.timing_regions)
        self._roles_fn = None         # Session.timing_column_roles — column roles on demand
        self._roles_cache: dict[int, dict] = {}  # region index -> column-role map (lazy, cached)
        self._col_roles: dict[int, dict] = {}    # column -> driver role (from the current region)
        self._start_sample = 0        # current region's sample range (excludes link control)
        self._end_sample = None
        self._filter_items: list[dict] = []      # [{action, cols(frozenset), kind}] checkable filter items
        self._port_names: dict = {}              # the shown Link's data-port names (port_names)
        self._dirty = False
        self._cat_hidden: set[tuple] = set()     # hidden edge flavours: {(clk_rising, data_rising)} keys
        self._worst: list[tuple] = []            # tightest transitions (sample, setup_ns, hold_ns)
        self._worst_i = 0
        self._navigating = False
        self._rate = 1
        self._x_full: dict[str, float] = {}      # side -> its whole margin span (ns)
        self._x_span: dict[str, float] = {}      # side -> the zoomed span (ns); absent = whole
        self._sides: dict = {}                   # side -> (margins, clock polarity) shown

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(4)

        # One control row: region (only when the clock rate changes) · filter · colour
        # key · … · worst-UI readout + button. One row leaves the histogram max height.
        row = QHBoxLayout()
        self._region_label = QLabel("Region:")
        row.addWidget(self._region_label)
        self._region = QComboBox()
        self._region.setToolTip("A commit can change the bus clock rate mid-capture "
                                "(e.g. 2 col → 16 col); setup/hold is measured per region "
                                "since it only makes sense within one clock rate.")
        self._region.setMinimumWidth(150)       # widened to its names in set_analysis_context
        self._region.currentIndexChanged.connect(lambda _=0: self._on_region_changed())
        row.addWidget(self._region)
        row.addSpacing(16)
        row.addWidget(QLabel("Filter:"))
        self._filter = QToolButton()
        self._filter.setPopupMode(QToolButton.InstantPopup)
        self._filter.setToolTip("Restrict the margins to any combination of drivers "
                                "(manager / peripheral), data ports or columns. CDS "
                                "(Column 0), the control stream, is included by default; "
                                "'All excl. CDS' removes it.")
        self._filter.setMinimumWidth(210)
        self._filter_menu = _MultiMenu(self._filter)
        self._filter.setMenu(self._filter_menu)
        row.addWidget(self._filter)
        row.addSpacing(16)
        # Clickable colour key: click a flavour to hide/show it; hidden ones grey out.
        self._legend_labels = {}      # (ck, dk) -> ClickLabel
        for ck, dk, label, _color in _cat_specs():
            lab = ClickLabel()
            lab.setTextFormat(Qt.RichText)
            lab.setToolTip("Click to hide/show this clock/data edge flavour")
            lab.clicked.connect(lambda c=ck, d=dk: self._toggle_category(c, d))
            self._legend_labels[(ck, dk)] = lab
            row.addWidget(lab)
        self._update_legend()
        row.addStretch(1)
        self._zoom_reset = QPushButton("Reset Zoom")
        self._zoom_reset.setToolTip("Show each side's whole margin range. Scroll over the "
                                    "setup or the hold histogram to zoom that side; 0, the "
                                    "sample point, stays at the join.")
        self._zoom_reset.clicked.connect(self.reset_zoom)
        self._zoom_reset.setEnabled(False)
        row.addWidget(self._zoom_reset)

        # Worst-UI navigator: a single 'View Worst UI' button that becomes prev/next
        # once pressed, with no running readout.
        self._worst_view = QPushButton("View Worst UI")
        self._worst_view.setToolTip("Jump the playhead to the worst-margin UI and show it "
                                    "centered in the Raw Capture pane")
        self._worst_view.clicked.connect(self._view_worst)
        self._worst_prev = QPushButton("◀ View Previous UI")
        self._worst_prev.setToolTip("Step back toward the worst-margin UI")
        self._worst_prev.clicked.connect(lambda: self._jump_worst(-1))
        self._worst_next = QPushButton("View Next Worst UI ▶")
        self._worst_next.setToolTip("Step to the next-tightest UI (worst first)")
        self._worst_next.clicked.connect(lambda: self._jump_worst(+1))
        row.addWidget(self._worst_view)
        row.addWidget(self._worst_prev)
        row.addWidget(self._worst_next)
        root.addLayout(row)

        # Two plots sharing the Y axis: setup (left, 0 = sample point on the inner/right
        # edge) and hold (right, 0 on the inner/left edge), meeting at the sample point.
        # Each side scales + bins to its own margins, so a long-UI region (slow clock)
        # keeps hold detail that a single symmetric axis would crush into a sliver.
        plots = QHBoxLayout()
        plots.setSpacing(0)
        self._setup_plot = self._make_plot("← setup (ns)", "setup")
        self._setup_plot.getViewBox().invertX(True)     # 0 on the right, at the join
        self._setup_plot.setLabel("left", "transitions (log)")
        self._hold_plot = self._make_plot("hold (ns) →", "hold")
        self._hold_plot.setYLink(self._setup_plot)       # shared Y range
        # The hold plot has no left Y axis (the label lives on the left plot): hideAxis
        # gives up the axis's layout width, so the two 0-ns points meet.
        self._hold_plot.hideAxis("left")
        # The hold plot's Y grid is drawn by its right axis, whose ticks and values are
        # hidden. The axis keeps its default pen, the colour its grid lines are drawn in, so
        # the grid matches the setup plot's.
        self._hold_plot.showAxis("right")
        _right = self._hold_plot.getAxis("right")
        _right.setStyle(showValues=False, tickLength=0)
        _right.setGrid(round(_grid_alpha() * 255))       # same alpha as _make_plot's showGrid
        for p in (self._setup_plot, self._hold_plot):    # sample-point line at the join
            p.addItem(pg.InfiniteLine(pos=0.0, angle=90,
                      pen=pg.mkPen(VizTheme.CURSOR, width=1, style=Qt.DashLine)))
        plots.addWidget(self._setup_plot, 1)
        plots.addWidget(self._hold_plot, 1)
        root.addLayout(plots, 1)

        self._rebuild_filter()
        self._reset_worst_buttons()

    def _update_legend(self) -> None:
        """Refresh each clickable colour-key entry: full colour when the flavour is
        shown, greyed (swatch + label in the dim text colour) when it's hidden."""
        for (ck, dk), label, color in ((k, self._legend_labels[k], c)
                                       for k, c in self._cat_colors().items()):
            hidden = (ck, dk) in self._cat_hidden
            swatch = QColor(VizTheme.TEXT_DIM).name() if hidden else QColor(color).name()
            text = VizTheme.TEXT_DIM if hidden else VizTheme.TEXT
            label.setText(
                f'<span style="color:{swatch}; font-size:13px;">&#9632;</span>'
                f' <span style="color:{text};">{self._cat_label(ck, dk)}</span>')

    @staticmethod
    def _cat_colors() -> dict:
        return {(ck, dk): color for ck, dk, _label, color in _cat_specs()}

    @staticmethod
    def _cat_label(ck: bool, dk: bool) -> str:
        for c, d, label, _color in _cat_specs():
            if (c, d) == (ck, dk):
                return label
        return ""

    def _toggle_category(self, ck: bool, dk: bool) -> None:
        """Hide/show one clock/data edge flavour from the color-key click."""
        key = (ck, dk)
        if key in self._cat_hidden:
            self._cat_hidden.discard(key)
        else:
            self._cat_hidden.add(key)
        self._update_legend()
        self._redraw()

    def _make_plot(self, xlabel: str, side: str) -> pg.PlotWidget:
        p = pg.PlotWidget(background=VizTheme.PLOT_BG,
                          viewBox=_XZoomBox(lambda d, s=side: self._zoom_x(s, d)))
        p.showGrid(x=True, y=True, alpha=_grid_alpha())
        p.setMenuEnabled(False)
        p.getPlotItem().hideButtons()      # drop the corner auto-range "A" button
        # No drag pan or zoom: the wheel zooms the side's X span through _XZoomBox.
        p.setMouseEnabled(x=False, y=False)
        p.getViewBox().setMouseEnabled(x=False, y=False)
        p.setLabel("bottom", xlabel)
        p.setLabel("left", "transitions")
        # The labels name their unit, so no auto SI prefix.
        p.getAxis("bottom").enableAutoSIPrefix(False)
        p.getAxis("left").enableAutoSIPrefix(False)
        p.getAxis("left").setTextPen(VizTheme.AXIS)
        p.getAxis("bottom").setTextPen(VizTheme.AXIS)
        return p

    @staticmethod
    def _hist_curve(plot, edges, counts, color):
        """Filled step histogram in log10(count) space over the bin `edges` (one more than
        `counts`). Each contiguous run of non-zero bins is one explicit closed polyline
        that starts/ends on the floor, so the left/right end risers are drawn, the fill
        (down to the pinned floor) reaches the x-axis with no gap and never overshoots the
        pen. Empty regions stay blank."""
        pen = pg.mkPen(color, width=1.3)
        brush = pg.mkBrush(pg.mkColor(color).red(), pg.mkColor(color).green(),
                           pg.mkColor(color).blue(), 55)
        edges = np.asarray(edges, dtype=float)
        counts = np.asarray(counts)
        n = len(counts)
        i = 0
        while i < n:
            if counts[i] <= 0:
                i += 1
                continue
            j = i
            while j < n and counts[j] > 0:      # contiguous non-zero run [i, j)
                j += 1
            xs = [edges[i]]
            ys = [_LOG_FLOOR]                     # riser up from the floor at the run's left
            for k in range(i, j):
                h = float(np.log10(counts[k]))    # count -> log10 (count >= 1 in a run)
                xs += [edges[k], edges[k + 1]]
                ys += [h, h]
            xs.append(edges[j])
            ys.append(_LOG_FLOOR)                 # drop back to the floor at the run's right
            plot.plot(np.asarray(xs, dtype=float), np.asarray(ys, dtype=float),
                      fillLevel=_LOG_FLOOR, pen=pen, brush=brush)
            i = j

    @staticmethod
    def _x_ticks(hi: float):
        """Major x ticks from 0 up to `hi` (ns) at a 1/2/5·10ⁿ step (~4 divisions), so a
        '0' label always lands at the inner edge. pyqtgraph's auto-ticker drops the
        boundary value, so with 0 pinned flush at the join (padding=0) the tick set is
        forced to keep the sample-point '0'. Both plots pin 0 at the join, so
        their two '0' labels meet to read as one centred at the sample point."""
        if not (hi > 0):
            return [(0.0, "0")]
        import math
        target = hi / 4.0
        mag = 10 ** math.floor(math.log10(target))
        step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= target)
        ticks = []
        v = 0.0
        while v <= hi * 1.0001:
            ticks.append((v, f"{v:g}"))
            v += step
        return ticks

    @staticmethod
    def _decade_ticks(max_count: int):
        """Major y ticks at each decade (1, 10, 100, …) in log10 space, labelled in
        plain count units, up to the decade holding `max_count`."""
        top = max(1, int(np.ceil(np.log10(max(max_count, 1) + 0.5))))
        ticks = []
        for k in range(0, top + 1):
            v = 10 ** k
            lab = str(v) if v < 1000 else (f"{v // 1000}k" if v < 1_000_000
                                           else f"{v // 1_000_000}M")
            ticks.append((float(k), lab))
        return ticks

    def set_port_names(self, names) -> None:
        """The shown Link's data-port names, for the driver filter's port items. Relabels
        them in place, so what is checked stays checked. A saved workspace keeps the
        filter by these labels, which is why the window sets the names before the filter
        is built (set_analysis_context)."""
        self._port_names = dict(names or {})
        for item in self._filter_items:
            if item.get("port") is not None:
                d, p = item["port"]
                item["action"].setText(
                    menu_text(with_name(self._port_names, d, p, f"Device {d} DP{p}")))
        if self._filter_items:
            self._update_filter_text()

    def set_sections(self, sections) -> None:
        """Per config-section UI stats (from Session.section_ui_stats). Kept for callers;
        not displayed."""
        self._sections = list(sections or [])

    def set_analysis_context(self, segments, regions, roles_fn=None) -> None:
        """Decode context: `segments` (list of {start_ui, column_count}) tags each
        transition with its column; `regions` (Session.timing_regions) are the audio-mode
        regions to choose between (one per clock-rate/geometry change); `roles_fn`
        (Session.timing_column_roles) computes a region's column→driver map on demand, so
        the grid replay runs only for the region actually shown, not every region up
        front. Populates the region selector (shown only when >1) and defaults to the
        largest region. Does NOT render — set_capture (always called next on load) does
        the single render, so we don't measure the stale/previous capture here."""
        self._segments = list(segments or [])
        self._regions = list(regions or [])
        self._roles_fn = roles_fn
        self._roles_cache = {}
        self._region.blockSignals(True)
        self._region.clear()
        for r in self._regions:
            self._region.addItem(r.get("label", "region"))
        self._fit_region_names()
        if self._regions:
            default = max(range(len(self._regions)),
                          key=lambda i: self._regions[i].get("edges", 0))
            self._region.setCurrentIndex(default)
        self._region.blockSignals(False)
        multi = len(self._regions) > 1
        self._region.setVisible(multi)
        self._region_label.setVisible(multi)
        self._apply_region()
        self._dirty = True

    def set_region_labels(self, regions) -> None:
        """Rename the region selector's entries from `regions` (Session.timing_regions of
        the capture shown), keeping the selection and the analysis. A list of another
        length is ignored."""
        regions = list(regions or [])
        if len(regions) != len(self._regions):
            return
        for i, r in enumerate(regions):
            label = r.get("label", "region")
            self._regions[i] = {**self._regions[i], "label": label}
            self._region.setItemText(i, label)
        self._fit_region_names()

    def _fit_region_names(self) -> None:
        """Widen the region selector, and its list, to its longest name (150 px at least),
        so no name is clipped."""
        from PySide6.QtWidgets import QStyle, QStyleOptionComboBox
        fm = self._region.fontMetrics()
        text = max((fm.horizontalAdvance(self._region.itemText(i))
                    for i in range(self._region.count())), default=0)
        opt = QStyleOptionComboBox()
        self._region.initStyleOption(opt)
        size = self._region.style().sizeFromContents(
            QStyle.ContentsType.CT_ComboBox, opt, fm.size(Qt.TextSingleLine, "M"), self._region)
        frame = size.width() - fm.horizontalAdvance("M")        # arrow, margins and frame
        self._region.setMinimumWidth(max(150, text + frame + 4))
        self._region.view().setMinimumWidth(text + 24)

    def _apply_region(self) -> None:
        """Adopt the selected region's sample range + column roles (computed lazily via
        roles_fn and cached per region), and rebuild the filter for that geometry."""
        i = self._region.currentIndex()
        r = self._regions[i] if 0 <= i < len(self._regions) else {}
        self._start_sample = int(r.get("start_sample") or 0)
        self._end_sample = r.get("end_sample")
        if i not in self._roles_cache:
            self._roles_cache[i] = (dict(self._roles_fn(r.get("mid_sample")) or {})
                                    if self._roles_fn is not None and r else {})
        self._col_roles = self._roles_cache[i]
        self._rebuild_filter()

    def _on_region_changed(self) -> None:
        self._apply_region()
        self._dirty = True
        if self.isVisible():
            self._render()               # re-measure for the new region's rate/geometry

    def set_capture(self, capture, recovered_clock=None, cache=None) -> None:
        """Stash the capture and render lazily — the setup/hold measurement scans
        millions of edges, so we don't want it on the capture-load critical path.
        It runs when the Timing tab is first shown (or immediately if already visible).

        `recovered_clock` = (row_sync_samples, ui_samples) selects the PHY3 (DLV) model:
        setup/hold measured against the recovered mid-UI sample point, not a forwarded
        clock edge (None for FBCSE).

        `cache` is an optional dict owned by the caller for THIS capture's decode: the
        measurement is stored in it and reused from it, so showing the same capture again
        (a Link switch) does not re-scan it. The caller clears it when the decode changes."""
        self._capture = capture
        self._recovered_clock = recovered_clock
        self._cache = cache
        self._dirty = True
        if self.isVisible():
            self._render()

    def showEvent(self, event):  # noqa: N802 (Qt signature)
        super().showEvent(event)
        if self._dirty:
            self._render()

    def _render(self) -> None:
        """Measure the stashed capture (expensive) then draw. Filter changes call
        _redraw() only (no re-measure)."""
        self._dirty = False
        capture = self._capture
        cache = getattr(self, "_cache", None)
        # Keyed by the measured range: each region is its own measurement.
        key = ("timing", self._start_sample, self._end_sample)
        if cache is not None and key in cache:
            t = cache[key]
        else:
            t = (measure_bus_timing(capture, segments=self._segments,
                                    start_sample=self._start_sample,
                                    end_sample=self._end_sample,
                                    recovered_clock=self._recovered_clock)
                 if capture is not None else None)
            if cache is not None:
                cache[key] = t
        self._timing = t
        self._rate = int(t.sample_rate_hz) if t is not None else 1
        self._x_span = {}                    # a new measurement shows its whole range
        self._redraw()

    # ---- filter -----------------------------------------------------------------

    def _rebuild_filter(self) -> None:
        """(Re)build the multi-select menu from the column roles: checkable items for
        Manager, each peripheral port (Device N DPm), CDS, and each column, plus preset
        actions that set those checkboxes. Union of the checked items is the filter."""
        roles = self._col_roles
        for sub_menu in self._filter_menu.findChildren(
                QMenu, options=Qt.FindChildOption.FindDirectChildrenOnly):
            sub_menu.deleteLater()               # the Columns submenu and its actions
        self._filter_menu.clear()
        self._filter_items = []
        if not roles:
            self._filter.setText("All  ▾")
            self._filter.setEnabled(False)
            return
        self._filter.setEnabled(True)

        self._filter_menu.addAction("All", lambda: self._apply_preset("all"))
        self._filter_menu.addAction("All excl. CDS", lambda: self._apply_preset("data"))
        kinds = lambda k: frozenset(c for c, r in roles.items() if r.get("kind") == k)
        cds, mgr, per = kinds("cds"), kinds("manager"), kinds("peripheral")
        if mgr:
            self._filter_menu.addAction("Manager", lambda: self._apply_preset("manager"))
        if per:
            self._filter_menu.addAction("Peripherals", lambda: self._apply_preset("peripherals"))
        self._filter_menu.addSeparator()

        def add_check(label, cols, kind, port=None):
            act = self._filter_menu.addAction(label)
            act.setCheckable(True)
            act.toggled.connect(lambda _=False: self._on_filter_changed())
            self._filter_items.append({"action": act, "cols": frozenset(cols), "kind": kind,
                                       "port": port})

        if mgr:
            add_check("Manager", mgr, "manager")
        for d, p in sorted({(r["device"], r["dp"]) for r in roles.values()
                            if r.get("kind") == "peripheral"}):
            cs = frozenset(c for c, r in roles.items() if r.get("kind") == "peripheral"
                           and r["device"] == d and r["dp"] == p)
            add_check(menu_text(with_name(self._port_names, d, p, f"Device {d} DP{p}")), cs,
                      "peripheral", port=(d, p))
        if cds:
            add_check("CDS (Col 0)", cds, "cds")
        sub = self._filter_menu.addMenu("Columns")
        for c in sorted(x for x, r in roles.items() if r.get("kind") != "cds"):
            act = sub.addAction(f"Col {c}")
            act.setCheckable(True)
            act.toggled.connect(lambda _=False: self._on_filter_changed())
            self._filter_items.append({"action": act, "cols": frozenset({c}), "kind": "column"})

        self._apply_preset("all", redraw=False)        # default: everything (incl. CDS)

    def _apply_preset(self, which: str, redraw: bool = True) -> None:
        """Set the coarse (Manager / port / CDS) checkboxes for a preset. Per-column
        checkboxes are left alone — they're the fine control."""
        for item in self._filter_items:
            if item["kind"] == "column":
                continue
            want = (which == "all"
                    or (which == "data" and item["kind"] != "cds")
                    or (which == "manager" and item["kind"] == "manager")
                    or (which == "peripherals" and item["kind"] == "peripheral"))
            act = item["action"]
            act.blockSignals(True)
            act.setChecked(want)
            act.blockSignals(False)
        self._on_filter_changed(redraw)

    def _selected_cols(self):
        """Union of the columns of every checked filter item; None when there's no
        geometry (filter disabled → show everything)."""
        if not self._filter_items:
            return None
        sel = set()
        for item in self._filter_items:
            if item["action"].isChecked():
                sel |= item["cols"]
        return frozenset(sel)

    def _on_filter_changed(self, redraw: bool = True) -> None:
        self._update_filter_text()
        if redraw:
            self._redraw()

    def _update_filter_text(self) -> None:
        roles = self._col_roles
        sel = self._selected_cols()
        allc = frozenset(roles)
        datac = frozenset(c for c, r in roles.items() if r.get("kind") != "cds")
        perc = frozenset(c for c, r in roles.items() if r.get("kind") == "peripheral")
        checked = [it for it in self._filter_items if it["action"].isChecked()]
        if sel is None or sel == allc:
            text = "All"
        elif sel == datac:
            text = "All excl. CDS"
        elif perc and sel == perc:
            text = "Peripherals"
        elif not checked:
            text = "(none)"
        elif len(checked) == 1:
            text = checked[0]["action"].text()
        else:
            text = f"{len(checked)} selected"
        self._filter.setText(text + "  ▾")

    def _filter_mask(self, t) -> np.ndarray:
        sel = self._selected_cols()
        if sel is None:                                  # no geometry → everything
            return np.ones(t.tr_column.shape, dtype=bool)
        if not sel:                                      # nothing checked
            return np.zeros(t.tr_column.shape, dtype=bool)
        return np.isin(t.tr_column, np.fromiter(sel, dtype=np.int64, count=len(sel)))

    # ---- draw -------------------------------------------------------------------

    def _redraw(self) -> None:
        """Draw both histograms + recompute the worst list for the current filter, from
        the already-measured timing (cheap — no re-measure)."""
        t = self._timing
        if t is None:
            self._sides = {}
            self._draw_sides()
            self._worst = []
            self._reset_worst_buttons()
            return

        m = self._filter_mask(t)
        su, ho = t.tr_setup_ns[m], t.tr_hold_ns[m]
        dr = t.tr_data_rising[m]
        scr, hcr = t.tr_setup_clk_rising[m], t.tr_hold_clk_rising[m]
        samp = t.tr_sample[m]
        self._sides = {"setup": (su, scr), "hold": (ho, hcr), "data_rising": dr}
        self._draw_sides()

        # Worst-UI navigator excludes hidden flavours: a transition's setup is flavour
        # (setup-clk-pol, data-dir) and its hold (hold-clk-pol, data-dir), so mask each
        # side to +inf when its flavour is hidden, and drop transitions with both sides
        # hidden (they no longer contribute a visible margin).
        if self._cat_hidden:
            su_w, ho_w = su.astype(float).copy(), ho.astype(float).copy()
            for ck, dk in self._cat_hidden:
                su_w[(scr == ck) & (dr == dk)] = np.inf
                ho_w[(hcr == ck) & (dr == dk)] = np.inf
            keep = np.isfinite(np.minimum(su_w, ho_w))
            self._worst = self._compute_worst(samp[keep], su_w[keep], ho_w[keep])
        else:
            self._worst = self._compute_worst(samp, su, ho)
        self._reset_worst_buttons()

    def _draw_sides(self) -> None:
        """Histogram each side over its shown span: the whole margin range, or the span the
        wheel zoomed it to, binned anew. Values beyond a zoomed span are off the plot."""
        for p in (self._setup_plot, self._hold_plot):
            p.clear()
            p.addItem(pg.InfiniteLine(pos=0.0, angle=90,       # sample-point line at the join
                      pen=pg.mkPen(VizTheme.CURSOR, width=1, style=Qt.DashLine)))
        self._zoom_reset.setEnabled(bool(self._x_span))
        reason = self._empty_reason()
        if reason is not None:
            self._x_full = {}
            self._show_empty(reason)
            return
        dr = self._sides["data_rising"]
        res_ns = (1e9 / self._rate) if self._rate else 0.0

        def draw_side(side, plot):
            """Histogram the side's margins into `plot` over its shown span (independent
            per-side scale) and return (axis end, tallest-bar count). With a known rate a
            bar is m whole sample periods T, half-open, m = ceil(K/40) for the K periods
            the span needs (K = floor(span/T) + 1), so every margin, the largest included,
            falls in one bar and margins that occur equally often draw equal bars; the
            axis ends at the last bar's edge. With no rate, 40 equal half-open bars.
            Flavours hidden via the colour key are skipped."""
            vals, pol = self._sides[side]
            full = float(np.max(vals)) if vals.size else 1.0
            full = full if full > 0 else 1.0
            self._x_full[side] = full
            hi = min(full, self._x_span.get(side, full))
            m = 0                                  # periods per bar, with a rate
            if res_ns > 0:
                k = int(math.floor(hi / res_ns + 1e-6)) + 1
                m = max(1, math.ceil(k / 40))
                width = res_ns * m
                bars = math.ceil(k / m)
            else:
                width, bars = hi * (1 + 1e-9) / 40, 40
            edges = width * np.arange(bars + 1)
            mx = 1
            for ck, dk, _label, color in _cat_specs():
                if (ck, dk) in self._cat_hidden:
                    continue
                v = vals[(pol == ck) & (dr == dk)]
                v = v[v <= hi * (1 + 1e-9)]
                if m:                              # whole periods, binned in integers
                    j = np.floor(v / res_ns + 1e-6).astype(np.int64) // m
                else:
                    j = np.floor(v / width)
                j = np.minimum(j, bars - 1)
                hist = np.bincount(j.astype(np.int64), minlength=bars)
                self._hist_curve(plot, edges, hist, color)
                mx = max(mx, int(hist.max(initial=0)))
            return float(edges[-1]), mx

        su_hi, su_mx = draw_side("setup", self._setup_plot)
        ho_hi, ho_mx = draw_side("hold", self._hold_plot)
        mx = max(su_mx, ho_mx)
        # Shared log-Y range + decade ticks (on the left plot's visible axis); each side
        # keeps its own x scale so 0 (the sample point) meets at the join.
        y_top = float(np.log10(mx)) + 0.15
        self._setup_plot.setYRange(_LOG_FLOOR, y_top, padding=0)
        self._setup_plot.getAxis("left").setTicks([self._decade_ticks(mx)])
        # 0 (the sample point) must sit flush at the inner edge of EACH plot so the two
        # 0-ns points meet at the join with no gap; put the small headroom on the OUTER
        # edge only (range [0, hi*1.03] with padding=0), not symmetric padding (which
        # would push 0 inward on both plots).
        self._setup_plot.setXRange(0, su_hi * 1.03, padding=0)
        self._hold_plot.setXRange(0, ho_hi * 1.03, padding=0)
        # Pin explicit x ticks (incl. 0) on each side — auto-ticking drops the boundary
        # value, so the sample-point 0 at the join would otherwise be missing.
        self._setup_plot.getAxis("bottom").setTicks([self._x_ticks(su_hi)])
        self._hold_plot.getAxis("bottom").setTicks([self._x_ticks(ho_hi)])

    def _empty_reason(self):
        """Why the histograms have nothing to draw, or None: no timing measured, every
        edge flavour hidden, the filter leaving no transition, every flavour with data
        hidden, or every margin zero."""
        if not self._sides:
            return "No timing in this region: too few clock and data edges to measure."
        if all((ck, dk) in self._cat_hidden for ck, dk, _l, _c in _cat_specs()):
            return "Every edge flavour is hidden: show one in the colour key."
        vals = [self._sides[k][0] for k in ("setup", "hold")]
        if not any(v.size for v in vals):
            return "The filter leaves no transition to measure."
        dr = self._sides["data_rising"]
        if all((ck, dk) in self._cat_hidden for ck, dk, _l, _c in _cat_specs()
               if any(np.any((self._sides[k][1] == ck) & (dr == dk)) for k in ("setup", "hold"))):
            return "Every edge flavour with data is hidden: show one in the colour key."
        if not any(np.any(v > 0) for v in vals):
            return "Every margin is zero: no transition falls inside the clock period."
        return None

    def _show_empty(self, reason: str) -> None:
        """Both plots over [0, 1] with no ticks, and `reason` centred across them."""
        for p in (self._setup_plot, self._hold_plot):
            p.setXRange(0, 1, padding=0)
            p.setYRange(0, 1, padding=0)
            p.getAxis("bottom").setTicks([[]])
            p.getAxis("left").setTicks([[]])
        note = pg.TextItem(reason, color=VizTheme.TEXT_DIM, anchor=(0.5, 0.5))
        note.setPos(0.5, 0.5)
        self._setup_plot.addItem(note)
        self._empty_note = note

    def _zoom_x(self, side: str, delta: float) -> None:
        """Zoom `side` ("setup" or "hold") by a wheel `delta` (120 a notch; up zooms in),
        keeping 0 at the join, between its whole span and the narrowest _ZOOM_MIN_BINS
        sample periods (or 1/_ZOOM_MAX of the whole span, if wider)."""
        full = self._x_full.get(side)
        if not full or not delta:
            return
        res_ns = (1e9 / self._rate) if self._rate else 0.0
        floor = min(full, max(_ZOOM_MIN_BINS * res_ns, full / _ZOOM_MAX))
        span = self._x_span.get(side, full) * _ZOOM_STEP ** (-float(delta) / 120.0)
        span = min(full, max(floor, span))
        if span >= full:
            self._x_span.pop(side, None)
        else:
            self._x_span[side] = span
        self._draw_sides()

    def reset_zoom(self) -> None:
        """Show each side's whole margin range."""
        self._x_span = {}
        self._draw_sides()

    @staticmethod
    def _compute_worst(sample, setup, hold, take: int = 500):
        margin = np.minimum(setup, hold)
        if margin.size == 0:
            return []
        take = int(min(take, margin.size))
        part = np.argpartition(margin, take - 1)[:take]
        sel = part[np.lexsort((sample[part], margin[part]))]     # by margin, then time
        return [(int(sample[i]), float(setup[i]), float(hold[i])) for i in sel]

    # ---- worst-UI navigation ----------------------------------------------------

    def set_cursor(self, sample: int) -> None:
        """Select the region holding `sample`. A sample in no region (the link control
        before the audio start, a clock stop) keeps the region shown."""
        for i, r in enumerate(self._regions):
            if int(r.get("start_sample") or 0) <= sample < int(r.get("end_sample") or 0):
                if i != self._region.currentIndex():
                    self._region.setCurrentIndex(i)
                return

    def _reset_worst_buttons(self) -> None:
        """Back to the initial state: just the 'View Worst UI' button (called whenever
        the worst list changes — new capture or filter)."""
        self._navigating = False
        self._worst_i = 0
        has = bool(self._worst) and self._empty_reason() is None
        self._worst_view.setVisible(True)
        self._worst_view.setEnabled(has)
        self._worst_prev.setVisible(False)
        self._worst_next.setVisible(False)
        self._update_worst_buttons()

    def _view_worst(self) -> None:
        """'View Worst UI': jump to the single worst UI and switch to prev/next stepping."""
        if not self._worst:
            return
        self._navigating = True
        self._worst_i = 0
        self._worst_view.setVisible(False)
        self._worst_prev.setVisible(True)
        self._worst_next.setVisible(True)
        self._update_worst_buttons()
        self.sampleSelected.emit(int(self._worst[0][0]))

    def _jump_worst(self, direction: int) -> None:
        """Step to the previous / next-worst UI and move the shared cursor there."""
        if not self._worst:
            return
        self._worst_i = max(0, min(len(self._worst) - 1, self._worst_i + direction))
        self._update_worst_buttons()
        self.sampleSelected.emit(int(self._worst[self._worst_i][0]))

    def _update_worst_buttons(self) -> None:
        """Enable/disable prev/next at the ends of the worst list."""
        n = len(self._worst)
        self._worst_prev.setEnabled(n > 0 and self._worst_i > 0)
        self._worst_next.setEnabled(n > 0 and self._worst_i < n - 1)

    def retheme(self) -> None:
        """Re-apply the palette after a theme switch: refresh the legend + category
        colours (read live from the palette), the plot background + axis pens and the
        item-view stylesheet, then re-draw from the measurement already held, so the zoom
        stays; a capture waiting to be measured is measured when the pane is next shown."""
        self.setStyleSheet(analyzer_stylesheet())
        self._update_legend()
        for p in (self._setup_plot, self._hold_plot):
            p.setBackground(VizTheme.PLOT_BG)
            p.showGrid(x=True, y=True, alpha=_grid_alpha())
            p.getAxis("left").setTextPen(VizTheme.AXIS)
            p.getAxis("bottom").setTextPen(VizTheme.AXIS)
        if self._timing is not None and not self._dirty:
            self._redraw()
        else:
            self._dirty = True
            if self.isVisible():
                self._render()
