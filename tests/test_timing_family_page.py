"""Family tests of the Timing page (`ui/timing_view.py`).

The draw commit: a diagram that cannot be drawn closes, says so in the advisory, and its error
is raised on; on every route that draws (a click on an inequality or on a term, stepping the
maximized diagram, an input edit applied by flush, by the event loop, or by a later recompute)
- (a) the pane is hidden, or shows the drawing `_drawn` names (or its pending title);
- (b) the status reads "Computing…" only while a recompute runs;
- (c) Export is enabled only while the pane holds a drawing;
- the next edit computes and shows its margins, and no paint raises.
A leg is made to fail by replacing the page's `leg_timeline` for it, so the test keeps its teeth
whatever the model draws. Real inputs that once failed (a 300 cm bus, α 19 %) are drawn whole
for every leg and per term on the legs that fail at each, with no injection.
"""
from __future__ import annotations

import sys

import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio.timing.calculator import INEQUALITIES

pytestmark = [pytest.mark.gui]

_BAD = "PP_setup"
_GOOD = "MP_setup"


def _tv():
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.timing_view import TimingView
    tv = TimingView()
    tv.resize(1400, 900)
    tv.flush_recompute()
    return tv


@pytest.fixture
def hooks(monkeypatch):
    """The exceptions raised to `sys.excepthook` (a slot's, a paint's)."""
    seen: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda t, e, tb: seen.append(e))
    return seen


def _break(monkeypatch, *legs):
    from swi3s_studio.ui import timing_view
    real = timing_view.leg_timeline

    def leg_timeline(inp, leg):
        if leg in legs:
            raise RuntimeError(f"cannot draw {leg}")
        return real(inp, leg)
    monkeypatch.setattr(timing_view, "leg_timeline", leg_timeline)


def _keys(tv, leg):
    from swi3s_studio.ui.timing_view import _term_key
    res = tv._worst["proposed"][leg]
    return sorted({_term_key(t.symbol) for t in res.breakdowns[leg].terms})


def _painted(tv, hooks):
    tv._diagram.grab()
    QApplication.processEvents()
    assert not hooks, hooks


def _settled(tv):
    """The invariants once a route has run."""
    from swi3s_studio.ui.timing_view import _COMPUTING
    shown = not tv._diagram_pane.isHidden()
    assert shown == (tv._drawn is not None)
    if shown:
        from swi3s_studio.ui.timing_view import _heading_title
        assert tv._diagram.leg_title == _heading_title(tv._drawn.leg)
        assert tv._diagram.whole == tv._drawn.whole
        assert tv._diagram.term == tv._drawn.term
    assert (tv._status.text() == _COMPUTING) == tv._job.busy
    assert tv._export_action.isEnabled() == (shown and tv._diagram.can_export())


def _failed(tv, leg):
    from swi3s_studio.ui.timing_view import _heading_title
    _settled(tv)
    assert tv._drawn is None and tv._diagram_pane.isHidden()
    assert f"{_heading_title(leg)} could not be drawn (RuntimeError: cannot draw {leg})" in (
        tv._ceiling_label.text())


def _computes_on(tv, hooks):
    tv._fclk.setValue(tv._fclk.value() + 0.1)
    tv.flush_recompute()
    assert tv._tree.topLevelItemCount() > 0
    _settled(tv)
    tv._draw_whole(_GOOD)
    _settled(tv)
    _painted(tv, hooks)


def _click_whole(tv):
    tv._on_inequality_clicked(_BAD)


def _click_term(tv):
    tv._on_term_clicked(_keys(tv, _BAD)[0], _BAD)


def _step(tv):
    from swi3s_studio.ui.timing_view import _INEQ_ORDER as order
    tv._draw_whole(order[order.index(_BAD) - 1])
    tv.set_diagram_maximized(True)
    assert tv._diagram_max
    tv.step_inequality(1)


@pytest.mark.parametrize("route", [_click_whole, _click_term, _step],
                         ids=["whole-click", "term-click", "step"])
def test_a_diagram_that_cannot_be_drawn_closes_and_says_so(monkeypatch, hooks, route):
    tv = _tv()
    _break(monkeypatch, _BAD)
    with pytest.raises(RuntimeError, match=f"cannot draw {_BAD}"):
        route(tv)
    _failed(tv, _BAD)
    _computes_on(tv, hooks)


def _pump(tv):
    from PySide6.QtCore import QDeadlineTimer, QEventLoop
    deadline = QDeadlineTimer(30000)
    while tv._job.busy and not deadline.hasExpired():
        QApplication.processEvents(QEventLoop.AllEvents, 20)
    QApplication.processEvents()


@pytest.mark.parametrize("apply", ["flush", "event-loop", "next-recompute"])
@pytest.mark.parametrize("whole", [True, False], ids=["whole", "term"])
def test_a_redraw_that_cannot_be_drawn_closes_and_the_page_computes_on(monkeypatch, hooks,
                                                                        apply, whole):
    tv = _tv()
    if whole:
        tv._on_inequality_clicked(_BAD)
    else:
        tv._on_term_clicked(_keys(tv, _BAD)[0], _BAD)
    _break(monkeypatch, _BAD)
    tv._fclk.setValue(tv._fclk.value() + 0.2)
    if apply == "flush":
        with pytest.raises(RuntimeError, match=f"cannot draw {_BAD}"):
            tv.flush_recompute()
    elif apply == "event-loop":
        tv._recompute()
        _pump(tv)
        assert [str(e) for e in hooks] == [f"cannot draw {_BAD}"]
        hooks.clear()
    else:
        tv._recompute()
        tv._fclk.setValue(tv._fclk.value() + 0.2)      # supersedes the first
        with pytest.raises(RuntimeError, match=f"cannot draw {_BAD}"):
            tv.flush_recompute()
    _failed(tv, _BAD)
    _computes_on(tv, hooks)


def _set_row(tv, name, value):
    for side in ("spec", "proposed"):
        for box in (tv._min.get((side, name)), tv._max.get((side, name))):
            if box is not None and box.isEnabled():
                box.setValue(value)


@pytest.mark.parametrize("row,value", [("bus length (cm)", 300.0),
                                       ("α (V_noise / V_SEOS)", 19.0)],
                         ids=["bus-300cm", "alpha-19pc"])
def test_every_leg_draws_whole_at_inputs_that_once_failed(hooks, row, value):
    tv = _tv()
    _set_row(tv, row, value)
    tv.flush_recompute()
    for leg in INEQUALITIES:
        tv._draw_whole(leg)
        _settled(tv)
        assert tv._drawn is not None and tv._drawn.leg == leg, leg
        _painted(tv, hooks)


@pytest.mark.parametrize("row,value,legs", [
    ("bus length (cm)", 300.0, ("PP_setup", "MP_hold_ho", "PM_contention")),
    ("α (V_noise / V_SEOS)", 19.0, ("PP_setup", "keeper_Per"))],
    ids=["bus-300cm", "alpha-19pc"])
def test_every_term_draws_at_inputs_that_once_failed(hooks, row, value, legs):
    tv = _tv()
    _set_row(tv, row, value)
    tv.flush_recompute()
    for leg in legs:
        for key in _keys(tv, leg):
            tv._on_term_clicked(key, leg)
            _settled(tv)
            assert tv._drawn is not None and (tv._drawn.leg, tv._drawn.term) == (leg, key)
            _painted(tv, hooks)


# --- clocked launch placement -----------------------------------------------------------------
# A clocked Manager launch row is placed at a fraction u of the UI. The box shows where u falls
# at the selected rate, which is the value the model evaluates, and every path keeps u: a rate
# change and back, a reopen through a file or a workspace, Load Example.
_ROWS = {"Man_t_DD": "Man_t_DD_max_ns", "Man_t_ZD": "Man_t_ZD_ns", "Man_t_DZ": "Man_t_DZ_max_ns"}
_HOME = 12.288


def _ui(f):
    from swi3s_studio.ui.timing_view import _LAUNCH_DUTY
    return 1000.0 * _LAUNCH_DUTY / f


def _floor(tv, name):
    from swi3s_studio.ui.timing_view import _ROW_BY_NAME
    return float(tv._seed_range("proposed", _ROW_BY_NAME[name],
                                tv._man_spec_combo.currentData(),
                                tv._per_spec_combo.currentData(),
                                tv._size_combo.currentData()).min)


def _placed(tv, mode, k):
    """The page at `_HOME` under `mode`, every launch box typed and committed at k UI; the
    placement each row takes, in UIs."""
    from swi3s_studio.timing.spec_source import snap_to_launch_grid
    from swi3s_studio.ui.timing_view import _LAUNCH_DUTY
    tv._fclk.setValue(_HOME)
    tv._launch_combo.setCurrentIndex(tv._launch_combo.findData(mode.value))
    u = {}
    for name in _ROWS:
        for boxes in (tv._min, tv._max):
            boxes[("proposed", name)].setValue(k * _ui(_HOME))
        tv._mark_range_edited(name)
        tv._on_range_edited(name)
        u[name] = snap_to_launch_grid(k * _ui(_HOME), mode, _HOME, _LAUNCH_DUTY,
                                      floor_ns=_floor(tv, name)) / _ui(_HOME)
    return u


def _faults(tv, mode, u, f) -> list[str]:
    """Each launch box against the placement `u` at rate `f`, and the model against it."""
    from swi3s_studio.timing.calculator import _man_clocked_grid_ns
    from swi3s_studio.timing.spec_source import snap_to_launch_grid
    from swi3s_studio.ui.timing_view import _LAUNCH_DUTY, _ROW_BY_NAME, _decimals_for
    out = []
    inp = tv._typ_baseline("proposed")[0]
    for name, field in _ROWS.items():
        half = 0.5 * 10 ** -_decimals_for(_ROW_BY_NAME[name]) + 1e-9
        want = snap_to_launch_grid(u[name] * _ui(f), mode, f, _LAUNCH_DUTY,
                                   floor_ns=_floor(tv, name))
        for end, boxes in (("min", tv._min), ("max", tv._max)):
            got = boxes[("proposed", name)].value()
            if abs(got - want) > half:
                out.append(f"{name} {end} shows {got:g}, its placement {want:g}")
        model = _man_clocked_grid_ns(inp, getattr(inp, field),
                                     getattr(inp, f"{name}_floor_ns"))[0]
        if abs(model - want) > half:
            out.append(f"{name}: the model evaluates {model:g}, the box shows {want:g}")
    return out


_MODES = ("CLK2", "CLK4")
_RATES = (0.01, 0.0225, 0.025, 0.03, 0.1, 1.0, 27.0)
_KS = (0.0, 0.25, 0.5, 0.75, 1.0, 2.0)


@pytest.fixture(scope="module")
def launch_page():
    return _tv()


def _notes_of(tv, d):
    from swi3s_studio import import_notes
    with import_notes.collect() as notes:
        tv.set_from_dict(d, source="t.json")
    return [n.message for n in notes]


@pytest.mark.parametrize("mode_name", _MODES)
@pytest.mark.parametrize("k", _KS)
def test_a_clocked_launch_row_keeps_its_placement_on_every_path(launch_page, mode_name, k):
    from swi3s_studio.timing.spec_source import LaunchMode
    tv = launch_page
    mode = LaunchMode[mode_name]
    bad: list[str] = []
    for f in _RATES:
        u = _placed(tv, mode, k)
        bad += [f"at {_HOME}: {x}" for x in _faults(tv, mode, u, _HOME)]
        tv._fclk.setValue(f)                                    # in session
        f = tv._fclk.value()                                    # the rate the box holds
        bad += [f"{_HOME} → {f}: {x}" for x in _faults(tv, mode, u, f)]
        saved = tv.to_dict()
        notes = _notes_of(tv, saved)                            # reopen at f
        bad += [f"reopened at {f}: {x}" for x in _faults(tv, mode, u, f)]
        bad += [f"reopened at {f}: noted {n}" for n in notes
                if "moved" in n or "grid" in n or "outside" in n]
        payload = tv._serialize_side("proposed")                # Load Example at f
        tv._deserialize_side("proposed", payload)
        bad += [f"Example loaded at {f}: {x}" for x in _faults(tv, mode, u, f)]
        tv._fclk.setValue(_HOME)                                # and back
        bad += [f"{f} → {_HOME}: {x}" for x in _faults(tv, mode, u, _HOME)]
    assert not bad, f"{len(bad)} faults, first: " + "; ".join(bad[:6])


@pytest.mark.parametrize("mode_name", _MODES)
def test_an_inverted_launch_range_stays_exchanged_across_a_rate_change(launch_page, mode_name):
    from swi3s_studio.timing.spec_source import LaunchMode
    tv = launch_page
    mode = LaunchMode[mode_name]
    _placed(tv, mode, 0.5)
    name = "Man_t_ZD"
    tv._min[("proposed", name)].setValue(0.75 * _ui(_HOME))
    tv._max[("proposed", name)].setValue(0.25 * _ui(_HOME))
    tv._mark_range_edited(name)
    tv._on_range_edited(name)
    for f in (0.01, _HOME, 27.0, _HOME):
        tv._fclk.setValue(f)
        lo, hi = tv._min[("proposed", name)].value(), tv._max[("proposed", name)].value()
        assert lo <= hi, (f, lo, hi)
    saved = {k: v for k, v in tv.to_dict().items() if not k.startswith(f"proposed::{name}::")}
    notes = _notes_of(tv, {**saved, f"proposed::{name}::min": 0.75 * _ui(_HOME),
                           f"proposed::{name}::max": 0.25 * _ui(_HOME)})
    assert any("exchanged" in n for n in notes), notes
    for f in (0.01, _HOME):
        tv._fclk.setValue(f)
        assert tv._min[("proposed", name)].value() <= tv._max[("proposed", name)].value()


def test_a_file_from_an_earlier_version_holding_a_clamped_launch_row_reads_its_grid_point():
    """10000 ns at 4x and 0.025 MHz, which a box clamped there held, reads as the nearest grid
    point not below the floor, with one note naming both, and the margin is the one that
    version's model computed for the box."""
    from swi3s_studio.timing.spec_source import LaunchMode, snap_to_launch_grid
    from swi3s_studio.ui.timing_view import _LAUNCH_DUTY
    tv = _tv()
    tv._launch_combo.setCurrentIndex(tv._launch_combo.findData(LaunchMode.CLK4.value))
    tv._fclk.setValue(0.025)
    d = {k: v for k, v in tv.to_dict().items() if not k.endswith("::ui")}
    d["proposed::Man_t_ZD::min"] = d["proposed::Man_t_ZD::max"] = 10000.0
    notes = _notes_of(tv, d)
    want = snap_to_launch_grid(10000.0, LaunchMode.CLK4, 0.025, _LAUNCH_DUTY,
                               floor_ns=_floor(tv, "Man_t_ZD"))
    assert want == pytest.approx(9000.0)
    assert tv._min[("proposed", "Man_t_ZD")].value() == pytest.approx(want)
    moved = [n for n in notes if "10000" in n and "9000" in n]
    assert len(moved) == 1, notes


@pytest.mark.parametrize("mode_name", _MODES)
@pytest.mark.parametrize("f", (0.01, 0.025, 27.0))
def test_saving_and_reopening_a_clocked_page_is_the_identity(launch_page, mode_name, f):
    """A fresh page restores what a page saved: every key, the placements included, with no
    note."""
    from swi3s_studio.timing.spec_source import LaunchMode
    tv = launch_page
    for k in (0.0, 0.75, 2.0):
        _placed(tv, LaunchMode[mode_name], k)
        tv._fclk.setValue(f)
        saved = tv.to_dict()
        fresh = _tv()
        notes = _notes_of(fresh, saved)
        assert fresh.to_dict() == saved, (k, {key: (v, fresh.to_dict().get(key))
                                               for key, v in saved.items()
                                               if fresh.to_dict().get(key) != v})
        assert notes == [], notes


# --- the commit keyed on the edit -------------------------------------------------------------
# A value typed into an Example box is checked once focus leaves its row, or when the settings
# are saved, even where another control recomputed meanwhile: the boxes and every saved file
# equal those of the same typing with nothing in between.
def _toggle(box):
    def run(tv):
        b = getattr(tv, box)
        b.setChecked(not b.isChecked())
        b.setChecked(not b.isChecked())
    return run


def _flip(combo):
    def run(tv):
        c = getattr(tv, combo)
        i = c.currentIndex()
        c.setCurrentIndex((i + 1) % c.count())
        c.setCurrentIndex(i)
    return run


def _fclk_commit(tv):
    tv._fclk.setValue(tv._fclk.value() + 0.1)
    tv._on_fclk_committed()
    tv._fclk.setValue(tv._fclk.value() - 0.1)
    tv._on_fclk_committed()


_INTERRUPTS = {"none": lambda tv: None, "placement": _flip("_pp_combo"),
               "man-shape": _flip("_man_shape"), "per-shape": _flip("_per_shape"),
               "handover": _toggle("_ho_ui_check"), "keeper": _toggle("_keeper_forced_check"),
               "fclk": _fclk_commit}


def _typed(tv, row, kind):
    from swi3s_studio.timing.spec_source import LaunchMode
    tv._reset_to_defaults()
    if row == "Man_t_ZD":
        tv._launch_combo.setCurrentIndex(tv._launch_combo.findData(LaunchMode.CLK4.value))
    tv.flush_recompute()
    lo, hi = tv._min[("proposed", row)], tv._max[("proposed", row)]
    if kind == "inverted":
        lo.setValue(hi.value() + 2.0 * (1.0 + hi.value() * 0.1))
    else:
        hi.setValue(round(2.4 * 0.25 * _ui(tv._fclk.value()), 1))


def _workspace_timing(tv):
    """The Timing settings `WorkspaceController.snapshot` writes for a window showing `tv`."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from swi3s_studio.ui.workspace_controller import WorkspaceController
    win = MagicMock()
    win._timing_page = tv
    ctl = SimpleNamespace(_win=win, _shown_views=dict, _link_view_prefs=dict,
                          _window_view_state=dict, link_spec=lambda link: None)
    return WorkspaceController.snapshot(ctl).timing


def _ending(tv, row, end, tmp_path, monkeypatch):
    import json as _json

    from PySide6.QtWidgets import QFileDialog
    keys = [f"proposed::{row}::{e}{u}" for e in ("min", "max") for u in ("", "::ui")]
    if end == "focus-left":
        tv._on_range_edited(row)
        d = tv.to_dict()
    elif end == "save-example":
        path = tmp_path / "example.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
        tv._save_proposed()
        saved = _json.loads(path.read_text(encoding="utf-8"))[row]
        return {k: saved[k] for k in ("min", "max")}
    else:                                   # a workspace save's snapshot
        d = _workspace_timing(tv)
    return {k: d.get(k) for k in keys}


@pytest.mark.parametrize("end", ["focus-left", "save-example", "workspace"])
@pytest.mark.parametrize("row,kind", [("Per_t_IS", "inverted"), ("Man_t_ZD", "inverted"),
                                      ("Man_t_ZD", "off-grid")],
                         ids=["range-inverted", "launch-inverted", "launch-off-grid"])
def test_a_typed_value_is_checked_whatever_was_used_before_its_commit(
        launch_page, tmp_path, monkeypatch, row, kind, end):
    tv = launch_page
    results = {}
    for name, interrupt in _INTERRUPTS.items():
        _typed(tv, row, kind)
        interrupt(tv)
        results[name] = _ending(tv, row, end, tmp_path, monkeypatch)
    differ = {k: v for k, v in results.items() if v != results["none"]}
    assert not differ, (results["none"], differ)
    lo, hi = results["none"][f"proposed::{row}::min" if end != "save-example" else "min"], \
        results["none"][f"proposed::{row}::max" if end != "save-example" else "max"]
    assert lo <= hi


def test_a_snapshot_changes_nothing_on_the_page(launch_page):
    """An inverted minimum typed, focus not left: the snapshot holds the pair exchanged, and
    the boxes, the pending rows and the advisory are as they were."""
    tv = launch_page
    _typed(tv, "Per_t_IS", "inverted")
    before = (tv._min[("proposed", "Per_t_IS")].value(), tv._max[("proposed", "Per_t_IS")].value())
    pending = (set(tv._range_edited), set(tv._range_unchecked), tv._exchange_note)
    d = tv.committed_dict()
    assert d["proposed::Per_t_IS::min"] == before[1] and d["proposed::Per_t_IS::max"] == before[0]
    assert (tv._min[("proposed", "Per_t_IS")].value(),
            tv._max[("proposed", "Per_t_IS")].value()) == before
    assert (set(tv._range_edited), set(tv._range_unchecked), tv._exchange_note) == pending


def _on_grid_typed(tv, name):
    """The page at 4x CLK, Example launch row `name`'s maximum typed one quarter UI past its
    placement (a grid point), focus not left. Returns the value typed."""
    from swi3s_studio.timing.spec_source import LaunchMode
    tv._reset_to_defaults()
    tv._launch_combo.setCurrentIndex(tv._launch_combo.findData(LaunchMode.CLK4.value))
    tv.flush_recompute()
    box = tv._max[("proposed", name)]
    typed = round(tv._shown_ns(name, tv._placement[(name, "max")] + 0.25), box.decimals())
    box.setValue(typed)
    return typed


def _shown_margins(tv):
    """The Example column's margins the page shows once the running recompute is in."""
    tv._job.wait()
    QApplication.processEvents()
    return {ineq: b.margin_ns for ineq, b in tv._rendered[1].items()}


_READERS = {"copy": lambda tv: tv.summary_text(), "export": lambda tv: tv.results_rows(),
            "show": lambda tv: (_toggle("_ho_ui_check")(tv), _shown_margins(tv))[1]}


@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("name", list(_ROWS))
def test_a_launch_value_typed_on_the_grid_is_computed_before_focus_leaves(
        launch_page, name, reader):
    """A clocked launch value typed on a grid point, then a reader or a control that takes no
    focus: the summary, the exported rows and the page's margins are those of the row once
    committed; once focus leaves, the page is up to date and its margins are unchanged."""
    tv = launch_page
    read = _READERS[reader]
    _on_grid_typed(tv, name)
    got = read(tv)
    tv._on_range_edited(name)
    assert not tv._results_out_of_date()
    after = _shown_margins(tv)
    _on_grid_typed(tv, name)
    tv._on_range_edited(name)
    tv.flush_recompute()
    want = _shown_margins(tv) if reader == "show" else read(tv)
    assert got == want
    assert after == _shown_margins(tv)
    tv._reset_to_defaults()
    tv._launch_combo.setCurrentIndex(tv._launch_combo.findData("4x"))
    tv.flush_recompute()
    assert (_shown_margins(tv) if reader == "show" else read(tv)) != want


def test_save_timing_settings_writes_the_checked_row(tmp_path, monkeypatch):
    import json as _json

    from PySide6.QtWidgets import QFileDialog
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    tv = win._timing_page
    _typed(tv, "Per_t_IS", "inverted")
    _flip("_pp_combo")(tv)
    path = tmp_path / "t.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(path), ""))
    win.save_timing_settings()
    d = _json.loads(path.read_text(encoding="utf-8"))
    assert d["proposed::Per_t_IS::min"] <= d["proposed::Per_t_IS::max"]
    assert tv._min[("proposed", "Per_t_IS")].value() <= tv._max[("proposed", "Per_t_IS")].value()


# --- ink at paint -----------------------------------------------------------------------------
# A panel holds data, never ink: every colour is read at paint, so a light export from the dark
# appearance, an appearance switch either way and a margin-colour change colour the whole
# inequality's margin as a fresh drawing does.
_HEX = __import__("re").compile(r"#[0-9a-fA-F]{6}\b|color\s*:")


def _settle_pane(tv) -> None:
    """The pane drawn once in each appearance: its first layout in one is at the size the pane
    opened at."""
    from swi3s_studio.ui.theme import apply_palette
    for mode in ("light", "dark"):
        apply_palette(mode)
        tv.retheme()
        tv._diagram.clear()
        tv._draw_whole("MP_setup")
        tv._diagram.export("svg", 1.0, False)


def _svg_colours(tv) -> list[str]:
    import re
    svg = tv._diagram.export("svg", 1.0, False).decode("utf-8", "replace")
    return sorted(c.lower() for c in re.findall(r"#[0-9a-fA-F]{6}", svg))


def _restyled(tv, leg, route):
    """`leg` drawn whole in the appearance `route` starts from, then the route taken: an
    appearance switch either way, or a margin-colour change as Diagram Settings makes it."""
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.theme import apply_palette
    apply_palette("light" if route == "light-to-dark" else "dark")
    tv.retheme()
    tv._draw_whole(leg)
    if route == "margin-colour":
        ds.set_preview({"colors": {"dark": {"margin_ok": "#ff00ff", "margin_bad": "#00ffff"}},
                        "values": {}})
        tv.restyle_diagram()
    else:
        apply_palette("light" if route == "dark-to-light" else "dark")
        tv.retheme()


@pytest.mark.parametrize("route", ["dark-to-light", "light-to-dark", "margin-colour"])
@pytest.mark.parametrize("fclk", [12.288, 40.0], ids=["passing", "failing"])
def test_a_whole_inequality_is_coloured_as_a_fresh_drawing_after_a_restyle(route, fclk):
    from swi3s_studio.ui import diagram_style as ds
    from swi3s_studio.ui.theme import apply_palette
    from swi3s_studio.ui.timing_view import _INEQ_ORDER
    bad = []
    try:
        tv = _tv()
        tv._fclk.setValue(fclk)
        tv.flush_recompute()
        _settle_pane(tv)
        for leg in _INEQ_ORDER:
            _restyled(tv, leg, route)
            after = _svg_colours(tv)
            tv._diagram.clear()
            tv._draw_whole(leg)
            if after != _svg_colours(tv):
                bad.append(leg)
            ds.set_preview(None)
    finally:
        ds.set_preview(None)
        apply_palette("dark")
    assert not bad, bad


@pytest.mark.parametrize("fclk", [12.288, 40.0], ids=["passing", "failing"])
def test_a_light_export_from_the_dark_appearance_is_coloured_as_a_light_drawing(fclk):
    import re

    from swi3s_studio.ui.theme import apply_palette
    from swi3s_studio.ui.timing_view import _INEQ_ORDER
    bad = []
    try:
        apply_palette("dark")
        tv = _tv()
        tv._fclk.setValue(fclk)
        tv.flush_recompute()
        _settle_pane(tv)
        for leg in _INEQ_ORDER:
            tv._draw_whole(leg)
            light = sorted(c.lower() for c in re.findall(
                r"#[0-9a-fA-F]{6}", tv._diagram.export("svg", 1.0, True).decode()))
            apply_palette("light")
            tv.retheme()
            tv._diagram.clear()
            tv._draw_whole(leg)
            fresh = _svg_colours(tv)
            apply_palette("dark")
            tv.retheme()
            if light != fresh:
                bad.append(leg)
    finally:
        apply_palette("dark")
    assert not bad, bad


def test_no_panel_holds_a_colour():
    """Every field of every panel built for every leg, whole and per term, is data: no text
    in it names a colour."""
    import dataclasses
    tv = _tv()
    bad = []
    for leg in INEQUALITIES:
        tv._draw_whole(leg)
        for pn in tv._diagram.panels:
            for f in dataclasses.fields(pn):
                v = getattr(pn, f.name)
                if isinstance(v, str) and _HEX.search(v):
                    bad.append((leg, f.name))
    assert not bad, bad
