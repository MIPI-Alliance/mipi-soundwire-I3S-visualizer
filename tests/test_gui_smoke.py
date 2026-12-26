"""Headless GUI smoke test (Qt offscreen): construct the main window, load the demo
capture, and verify the command table, register map, 2D grid, audio/symbol panes,
navigation, filters, statistics, raw capture and register editing all behave.

Split into pytest test_* functions sharing ONE module-scoped MainWindow (building it
is ~1s; the walkthrough mutates that shared window in order, like a real session).
It asserts against the demo: a single device with four data ports (DP0/DP2 PCM/PDM
unscrambled, DP1/DP3 scrambled), 4 mono channels.

Run: QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 -m pytest tests/test_gui_smoke.py
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QInputDialog

from swi3s_studio.model import Provenance
from swi3s_studio.ui.command_table import _COL, _collapse_ranges
from swi3s_studio.ui.main_window import MainWindow

pytestmark = pytest.mark.gui

# The demo loads a single device with four data ports, all mono: DP0 (PCM) and DP2
# (PDM) run UNSCRAMBLED, DP1/DP3 scrambled. See native/swi3score/Demo.cpp.
_STREAMS = [(0, 0), (0, 1), (0, 2), (0, 3)]
_PLOTS = 4                                   # 1 device x 4 DPs x 1 channel

_app = QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def win():
    """One MainWindow with the demo loaded, shared across the walkthrough (ordered)."""
    w = MainWindow()
    w.load_demo()
    yield w
    w.join_worker_threads()
    w.close()
    w.deleteLater()


def test_command_table(win):
    # The decoded commands PLUS synthetic 'Commit Point' rows (one per confirmed
    # sync-point commit, at its SSP).
    model = win._cmd_model
    n_cp = len(win._session.commit_point_rows())
    assert model.rowCount() == len(win._session.commands) + n_cp > 0
    cmds = [model.data(model.index(r, _COL["Opcode"])) for r in range(model.rowCount())]
    assert "WriteA32" in cmds and "Ping" in cmds, cmds
    if n_cp:
        assert "Commit Point" in cmds, "commit-point rows should appear in the table"
    # A WriteA32 resolves its address to a register label.
    wrow = next(r for r in range(model.rowCount())
                if model.data(model.index(r, _COL["Opcode"])) == "WriteA32")
    label = model.data(model.index(wrow, _COL["Register"]))
    assert label and ("[NEXT]" in label or "DP" in label or "." in label), label

    # Response column decoded to symbolic names (not "P:0").
    responses = [model.data(model.index(r, _COL["Response"])) or "" for r in range(model.rowCount())]
    assert any("WRITE_OK" in x for x in responses), responses
    assert any("PING_ATTACHED" in x for x in responses), responses     # per-device ping
    assert not any("P:" in x for x in responses)


def test_register_view_scrambler(win):
    # The demo runs DP0/DP2 (PCM/PDM) UNSCRAMBLED — PortControl.ScramblerEn=0, explicitly
    # written — and leaves DP1/DP3 at the reset default (scrambling on). So DP0's
    # ScramblerEn (0x200B bit3) reads WRITTEN-0 and DP1's (0x210B bit3) reads DEFAULT-1.
    assert win._reg_view.device_count >= 1
    dev0 = win._session.register_files[0]
    assert not (dev0.value(0x200B) & 0x08) and dev0.provenance(0x200B) == Provenance.WRITTEN, \
        "DP0 should be written unscrambled (ScramblerEn=0)"
    assert (dev0.value(0x210B) & 0x08) and dev0.provenance(0x210B) == Provenance.DEFAULT, \
        "DP1 should keep the reset default (ScramblerEn=1)"
    assert dev0.provenance(0x1081) == Provenance.WRITTEN


def test_bus_grid(win):
    # At load the cursor sits at t=0, so the bus shows NO active data ports (only the
    # always-present CDS Column 0) — config hasn't happened yet.
    win.cursor.set_sample(0)
    assert not win._grid_view._stream_colors, "no data-port streams should be active at t=0"
    # Scrub PAST the SSP (the last command is the SSCR sync-point commit; its config
    # commits Row_Delay rows later) to where the config has actually committed.
    win.cursor.set_sample(win._session.audio_end_sample or win._session.commands[-1]["end_sample"])
    assert win._grid_view.item_count >= win._session.column_count
    # Visualizer-style colouring: each (device, dp) stream gets a distinct colour.
    sc = win._grid_view._stream_colors
    for key in _STREAMS:
        assert key in sc, (key, sorted(sc))
    assert len({c.name() for c in sc.values()}) == len(sc)   # all distinct
    assert win._grid_view.stream_color(0, 0).name() == sc[(0, 0)].name()
    win.cursor.set_sample(0)                              # back to start for later steps


def test_audio_viewer_channels(win):
    # One plot per channel across all streams; the demo has _PLOTS mono channels.
    assert win._audio_view.plot_count == _PLOTS, win._audio_view.plot_count
    assert win._export_action.isEnabled()
    # Curves carry the actual (non-flat) waveform, and Reset Zoom runs.
    _p, curve0, _a, _d, _k, _n = win._audio_view._plots[0]
    ys = curve0.getData()[1]
    assert ys is not None and len(ys) and (ys.max() - ys.min()) > 0, "audio curve is flat"
    win._audio_view.reset_zoom()
    # Channel show/hide: unchecking one stream drops its track; None/All work.
    first_key = next(iter(win._audio_view._checks))
    win._audio_view._checks[first_key].setChecked(False)
    assert win._audio_view.plot_count == _PLOTS - 1
    win._audio_view._set_all_channels(False)
    assert win._audio_view.plot_count == 0
    win._audio_view._set_all_channels(True)
    assert win._audio_view.plot_count == _PLOTS


def test_audio_vzoom_and_time_axis(win):
    # Vertical Zoom: fits each track's Y to the visible data (vs full-scale ±1).
    av = win._audio_view
    plot0, _c0, d0, p0, k0, n0 = av._plots[0]
    # The audio X axis is capture-sample space, so view the FULL capture extent.
    av._plots and plot0.setXRange(0, max(1, av._capture_extent), padding=0)
    ex, elo, ehi = win._audio_store.envelope(d0, p0, k0, 0, max(1, n0), max_points=2000)
    scale = float(1 << (win._audio_store.sample_bits(d0, p0, k0) - 1))
    data_max = float(max((ehi / scale).max(), abs((elo / scale).min())))
    av._vzoom_btn.setChecked(True)
    y0, y1 = plot0.getViewBox().viewRange()[1]
    assert av._vzoom and y1 <= 1.0 + 1e-6                     # fit within full scale
    assert abs(y1 - data_max) < 0.2 or data_max > 0.9        # fits the data (unless full-scale)
    av._vzoom_btn.setChecked(False)
    _y0b, y1b = plot0.getViewBox().viewRange()[1]
    assert y1b >= 0.9                                         # back to ~full-scale ±1
    # Time axis adapts unit + comma-separates when zoomed (µs / ms / s).
    from swi3s_studio.ui.audio_view import _TimeAxis
    tax = _TimeAxis(orientation="bottom"); tax.set_rate(48000)
    assert tax.tickStrings([297600], 1, 10)[0].endswith("µs")          # fine spacing → µs
    assert "," in tax.tickStrings([297600], 1, 10)[0]                  # thousands separated
    assert tax.tickStrings([48000, 96000], 1, 48000) == ["1 s", "2 s"]  # coarse → s


def test_raw_time_axis():
    # Raw Capture shares the same adaptive comma-separated time axis (x is in seconds).
    from swi3s_studio.ui.raw_view import _RawTimeAxis
    rax = _RawTimeAxis(orientation="bottom")
    zt = rax.tickStrings([4.3021955], 1, 0.5e-6)[0]      # zoomed to sub-µs spacing
    assert zt.endswith("µs") and "," in zt, zt           # → '4,302,195.50 µs'
    assert rax.tickStrings([1.0, 2.0], 1, 1.0) == ["1 s", "2 s"]


def test_audio_cursor_line(win):
    # Audio cursor line: one per plot, at the shared cursor's CAPTURE sample directly.
    assert len(win._audio_view._cursor_lines) == win._audio_view.plot_count
    late = win._session.commands[-1]["start_sample"]
    win.cursor.set_sample(late)
    _p, _c, dev, dp, ch, _n = win._audio_view._plots[0]
    assert win._audio_view._cursor_lines[0].value() == late
    i0, _i1 = win._audio_store.index_range_for_samples(dev, dp, ch, late, late)
    assert win._audio_store.sample_at_index(dev, dp, ch, i0) is not None
    win.cursor.set_sample(0)
    # Playback controls exist and are idle; stop() is safe with nothing playing.
    assert hasattr(win._audio_view, "play") and not win._audio_view.is_playing
    win._audio_view.stop()                    # no-op, must not raise


def test_symbol_viewer(win):
    assert win._symbol_view.symbol_count > 0
    # Follows the cursor via windowed (seeked) re-decode: the from-start decode holds the
    # first segment's `len(full)` symbols; a cursor inside the decoded window keeps it, and
    # a cursor past it re-decodes the window around the cursor.
    win._symbol_dock.show()
    win._symbol_dock.raise_()                      # the tick refreshes the tab on screen
    for _ in range(3):
        QApplication.instance().processEvents()
    sv = win._symbol_view
    sess = win._session
    full = sess.symbols()
    assert len(full) > 0
    win.cursor.set_sample(sess.commands[2]["start_sample"])
    assert sv.symbol_count == len(full)
    past = next(int(c["start_sample"]) for c in sess.commands
                if c["start_sample"] > full[-1]["start_sample"])
    win.cursor.set_sample(past)
    assert sv.symbol_count == len(sess.symbols_around(past)) > 0
    assert sv._symbols[0]["start_sample"] > full[0]["start_sample"]
    win.cursor.set_sample(0)                       # back to start -> the window opens on the first symbol
    assert sv._symbols[0]["start_sample"] == full[0]["start_sample"]

    # A late command re-windows the pane: it opens past everything the from-start decode held.
    win.cursor.set_sample(win._session.commands[-1]["start_sample"])
    assert sv._symbols[0]["start_sample"] > full[-1]["start_sample"]

    # Decode-on-scroll back-history: prepending earlier symbols grows the list above.
    n0 = sv.symbol_count
    assert n0 and sv._symbols, "the symbol list is empty at the last command"
    earlier = win._session.symbols_before(int(sv._symbols[0]["start_sample"]))
    sv.prepend_symbols(earlier)
    assert sv.symbol_count == n0 + len(earlier), (sv.symbol_count, n0, len(earlier))
    sv.prepend_symbols([])                 # nothing more above
    assert sv._at_start
    win.cursor.set_sample(0)


def test_synchronized_navigation(win):
    model = win._cmd_model
    # Selecting a row moves the cursor to that command's start (command_cursor_sample).
    last = model.rowCount() - 1
    win._cmd_view.selectRow(last)
    assert win.cursor.sample == win._session.command_cursor_sample(model.command_at(last))
    # As-of the cursor: just before device 0's first NumColumns (0x1081) write the register
    # is at its DEFAULT (a device with no register state yet counts as all-default), and
    # from the end of that write it is WRITTEN.
    nc = next(c for c in win._session.commands
              if c.get("command") == "WriteA32" and c.get("crc_valid")
              and c.get("address") == 0x1081 and int(c.get("device_mask", 0)) & 1)
    early = win._session.register_files_at(int(nc["start_sample"]) - 1)
    assert (early[0].provenance(0x1081) if 0 in early else Provenance.DEFAULT) \
        == Provenance.DEFAULT
    assert win._session.register_files_at(int(nc["end_sample"]))[0].provenance(0x1081) \
        == Provenance.WRITTEN

    # Selecting a command selects ITS beginning CDS symbol (the SPM comma).
    wcmd_row = next(r for r in range(model.rowCount())
                    if model.data(model.index(r, _COL["Opcode"])) == "WriteA32")
    win._cmd_view.selectRow(wcmd_row)
    wcmd = model.command_at(wcmd_row)
    sel = win._symbol_view.selectionModel().selectedRows()
    assert sel, "command selection did not select a CDS symbol"
    sel_sym = win._symbol_view._symbols[sel[0].row()]
    assert int(sel_sym["row"]) == int(wcmd["bus_row"]), (sel_sym["row"], wcmd["bus_row"])
    assert sel_sym["kind"] == 1, "selected CDS symbol should be the SPM comma"
    assert int(wcmd["start_sample"]) == int(sel_sym["start_sample"]), \
        (wcmd["start_sample"], sel_sym["start_sample"])

    # Selecting a CDS symbol row moves the shared cursor and the command table. The
    # cursor anchors on the symbol's row Row-Sync-Point (rising edge opening the row),
    # ~1 UI before the symbol's raw start_sample — the CDS/commit convention.
    sv = win._symbol_view
    if sv.rowCount() > 5:
        row = min(20, sv.rowCount() - 1)
        samp = sv.sample_at_row(row)
        sv.selectRow(row)
        assert win.cursor.sample == win._session.row_sync_sample(samp), \
            (win.cursor.sample, samp, win._session.row_sync_sample(samp))
        assert win._cmd_view.selectionModel().selectedRows(), "command table didn't follow symbol"

    # Timeline seek -> cursor -> nearest command selected (two-way sync).
    target = win._session.commands[2]["start_sample"]
    win._on_seek(target + 5)
    assert win.cursor.sample == target + 5
    sel = win._cmd_view.selectionModel().selectedRows()
    assert sel and sel[0].row() == 2, sel


def test_timeline_config_bands(win):
    assert win._timeline._segments, "timeline got no config segments"
    assert win._timeline._seg_band, "no band colours assigned"
    # Segment lookup: the last segment starting at/before a sample is that sample's
    # geometry. The demo reconfigures (2col → 8 → 16), so check against the geometry
    # AT that sample, not the final operational column count.
    smp = win._session.commands[2]["start_sample"]
    seg = next((s for s in reversed(win._timeline._segments)
                if int(s.get("start_sample", 0)) <= smp), None)
    assert seg is not None and seg["column_count"] == win._session.column_count_at(smp)


def test_dock_navigation(win):
    # View menu can re-show a closed dock (isHidden(), since the window isn't shown
    # under the offscreen platform).
    win._grid_dock.close()
    assert win._grid_dock.isHidden()
    win._show_dock(win._grid_dock)
    assert not win._grid_dock.isHidden()
    tabbed = win.tabifiedDockWidgets(win._grid_dock)
    assert win._audio_dock in tabbed or win._symbol_dock in tabbed, tabbed
    # A dock floated then closed (a macOS quirk path) must come back docked + re-tabified.
    ad = win._audio_dock
    ad.setFloating(True)
    ad.close()
    win._show_dock(ad)
    assert not ad.isHidden() and not ad.isFloating()
    assert win.dockWidgetArea(ad) == Qt.BottomDockWidgetArea
    tb = win.tabifiedDockWidgets(ad)
    assert win._grid_dock in tb or win._symbol_dock in tb, tb


def test_compare_overlay(win):
    # The expected register config shows in the CSV-Import colour, distinct from a bus
    # write/read; Clear removes it.
    rv = win._reg_view
    win._cmd_view.selectRow(win._cmd_model.rowCount() - 1)     # cursor -> end
    dev0_file = win._session.register_files.get(0)
    rv.set_expected([(0, 0x200B, 0x00)])
    assert rv.has_expected()
    _v, prov = rv._effective(0, 0x200B, dev0_file)
    assert prov == Provenance.CSV and _v == 0x00
    rv.clear_expected()
    assert not rv.has_expected()
    _v2, prov2 = rv._effective(0, 0x200B, dev0_file)
    assert prov2 != Provenance.CSV            # overlay gone -> back to decoded


def test_command_filters(win):
    # Kind filter narrows rows; errors-only hides everything (demo clean); clear restores.
    total_rows = win._cmd_proxy.rowCount()
    win._cmd_proxy.set_kinds({"WriteA32"})
    writes = win._cmd_proxy.rowCount()
    assert 0 < writes < total_rows, (writes, total_rows)
    win._cmd_proxy.set_kinds(set())
    win._cmd_proxy.set_text("writea32 or ping")          # boolean free text
    assert win._cmd_proxy.rowCount() > writes
    win._cmd_proxy.set_text("")
    win._errors_only_act.setChecked(True)
    assert win._cmd_proxy.rowCount() == 0                # demo is clean
    win._errors_only_act.setChecked(False)
    assert win._cmd_proxy.rowCount() == total_rows
    win._cmd_proxy.set_kinds({"WriteA32"})
    win._update_cmd_title()
    assert "of" in win._cmd_title.text() and "Cmd" in win._cmd_title.text()
    win._clear_all_filters()
    assert win._cmd_title.text() == "Commands"


def test_statistics_collapsible_sections(win):
    # Statistics populated, grouped into collapsible sections (header click folds rows).
    # Statistics builds lazily on first show (it's tabbed behind Registers at load), so
    # raise it the way the dock-visibility signal would.
    win._meas_dock.raise_()
    win._on_meas_dock_visible(True)
    assert win._meas_view.metric_count > 0
    mv = win._meas_view
    assert mv._sections, "Statistics has no collapsible section headers"
    hr = next(iter(mv._sections))
    kids = mv._sections[hr]
    if kids:
        assert not mv.isRowHidden(kids[0])
        mv._on_cell_clicked(hr, 0)
        assert mv.isRowHidden(kids[0]), "section did not collapse on header click"
        mv._on_cell_clicked(hr, 0)
        assert not mv.isRowHidden(kids[0]), "section did not re-expand"


def test_bookmarks(win):
    win.cursor.set_sample(win._session.commands[1]["start_sample"])
    win.toggle_bookmark()
    win.cursor.set_sample(win._session.commands[4]["start_sample"])
    win.toggle_bookmark()
    assert len(win._bookmarks) == 2
    win.cursor.set_sample(0)
    win.next_bookmark()
    assert win.cursor.sample == win._session.commands[1]["start_sample"]
    win.clear_bookmarks()
    assert not win._bookmarks


def test_64bit_sample_signals():
    # Large-capture sample numbers (> 2**31) must survive the cursor/timeline signals: a
    # 32-bit Signal(int) overflows and breaks slot dispatch.
    from swi3s_studio.ui.cursor import TimeCursor
    from swi3s_studio.ui.timeline import TimelineRibbon
    big = 2_400_000_000
    seen = []
    tc = TimeCursor(); tc.sampleChanged.connect(lambda s: seen.append(("cursor", s)))
    tc.set_sample(big)
    tr = TimelineRibbon(); tr.seeked.connect(lambda s: seen.append(("seek", s)))
    tr.seeked.emit(big)                   # 32-bit signal would raise "Slot not found"
    assert seen == [("cursor", big), ("seek", big)], seen


def test_raw_capture_zoom(win):
    # A re-decode of the SAME capture must PRESERVE the user's zoom + Sample Bits toggle.
    raw = win._raw_view
    raw.reset_zoom()
    fx0, fx1 = raw._plot.getViewBox().viewRange()[0]
    full_span = fx1 - fx0
    raw._plot.setXRange(fx0, fx0 + full_span * 0.05, padding=0)      # zoom way in
    zx0, zx1 = raw._plot.getViewBox().viewRange()[0]
    raw._samp_btn.blockSignals(True)                                 # simulate "Hide Samples" on
    raw._samp_btn.setChecked(True); raw._samp_btn.setText("Hide Samples")
    raw._show_ports = True; raw._samp_btn.blockSignals(False)
    raw.set_capture(win._session.capture,                            # same capture (a re-decode)
                    dp_is_data_line=win._session.link_control.lc_on_data_line)
    ax0, ax1 = raw._plot.getViewBox().viewRange()[0]
    assert abs(ax0 - zx0) < full_span * 1e-6 and abs(ax1 - zx1) < full_span * 1e-6, \
        ((zx0, zx1), (ax0, ax1))            # zoom preserved across the same-capture re-decode
    assert raw._samp_btn.isChecked() and raw._show_ports, "Sample Bits toggle reset by re-decode"

    # Zoom-to-row: with a cursor set, "1 Row" shrinks the X span to ~one bus row.
    mid = win._session.commands[len(win._session.commands) // 2]["start_sample"]
    raw.set_cursor(int(mid))
    raw.zoom_to_row()
    rx0, rx1 = raw._plot.getViewBox().viewRange()[0]
    assert 0 < (rx1 - rx0) < full_span, (rx1 - rx0, full_span)   # zoomed to a small window
    assert rx0 <= mid / win._session.sample_rate_hz <= rx1, "cursor not inside the one-row window"
    raw.reset_zoom()


def test_register_editing(win):
    # Right-click context-menu and double-click share _prompt_edit, which emits
    # registerEdited(device, address, value) for an editable row. Test in isolation so
    # the emit doesn't kick off the main window's async re-decode.
    from swi3s_studio.model.registers import FieldSpec
    from swi3s_studio.ui.register_view import RegisterView, _enum_covers, _field_value_max
    rv2 = RegisterView(win._rmap)
    rv2.set_files(win._session.register_files_at(win._session.commands[-1]["start_sample"]))
    assert rv2._tree.contextMenuPolicy() != Qt.CustomContextMenu
    assert hasattr(rv2._tree, "contextRequested")

    def _find_editable(item, want_label=None):
        for i in range(item.childCount()):
            c = item.child(i)
            if c.data(0, Qt.UserRole) and (want_label is None or want_label in c.text(0)):
                return c
            found = _find_editable(c, want_label)
            if found is not None:
                return found
        return None

    editable = _find_editable(rv2._tree.invisibleRootItem())
    assert editable is not None, "no editable register row found"
    curr_row = _find_editable(rv2._tree.invisibleRootItem(), "(CURR)")
    if curr_row is not None:
        assert curr_row.data(0, Qt.UserRole), "CURR row should be editable (redirects to NEXT-base)"
    menu = rv2._context_menu_for(editable)
    acts = {a.text(): a for a in menu.actions()}
    force = next(a for t, a in acts.items() if t.startswith("Force"))
    assert force.isEnabled()
    assert any("Clear" in t for t in acts)
    none_force = next(a for a in rv2._context_menu_for(None).actions() if a.text().startswith("Force"))
    assert not none_force.isEnabled()
    rv2._prompt_edit(None)                    # non-editable → safe no-op (no emit)
    emitted = []
    rv2.registerEdited.connect(lambda d, a, v: emitted.append((d, a, v)))
    _orig_text = QInputDialog.getText
    QInputDialog.getText = staticmethod(lambda *a, **k: ("0x00", True))
    try:
        force.trigger()                       # runs the raw-byte edit path (getText patched)
    finally:
        QInputDialog.getText = _orig_text
    assert emitted and emitted[0][2] == 0x00, emitted

    # Field-level editor: a register with sub-byte fields exposes them.
    def _find_fieldy(item):
        for i in range(item.childCount()):
            c = item.child(i)
            if rv2._editable_fields(c):
                return c
            found = _find_fieldy(c)
            if found is not None:
                return found
        return None
    frow = _find_fieldy(rv2._tree.invisibleRootItem())
    assert frow is not None, "no register with editable fields found"
    flds = rv2._editable_fields(frow)
    fmenu = {a.text(): a for a in rv2._context_menu_for(frow).actions()}
    edit_fields = next(a for t, a in fmenu.items() if t.startswith("Edit fields"))
    assert edit_fields.isEnabled()
    f0 = flds[0]
    assert RegisterView._compose_fields(0, [(f0, 1)]) == ((1 << f0.lo) & f0.mask)
    bw = FieldSpec(name="BitWidth", hi=1, lo=0, reset=0, enum={3: "Reserved"})
    assert not _enum_covers(bw)
    assert _field_value_max(bw, 0) == 2       # 0..2 (3 = Reserved excluded)
    assert _field_value_max(bw, 3) == 3       # a currently-set reserved value stays allowed
    assert _enum_covers(FieldSpec(name="En", hi=0, lo=0, reset=0, enum={0: "Off", 1: "On"}))


def test_command_table_headers(win):
    model = win._cmd_model
    assert _collapse_ranges([1, 3, 4, 5]) == "1,3-5"
    assert _collapse_ranges([0, 1, 2]) == "0-2"
    assert _collapse_ranges([2]) == "2"
    # Wide-label narrow columns get two-line headers so they shrink.
    assert model.headerData(_COL["Packet Length"], Qt.Horizontal, Qt.DisplayRole) == "Packet\nLength"
    assert model.headerData(_COL["Group Mask"], Qt.Horizontal, Qt.DisplayRole) == "Group\nMask"
    assert model.headerData(_COL["Devices"], Qt.Horizontal, Qt.DisplayRole) == "Devices"
    assert win._cmd_view.verticalHeader().isHidden()      # empty row-index column gone


def test_redecode_cursor_restore(win):
    # _restore_cursor re-syncs the panes at the given sample even when the cursor VALUE
    # is unchanged (load_session re-inits at t=0 and TimeCursor.set_sample no-ops equal).
    late = int(win._session.command_cursor_sample(win._session.commands[-1]))
    win.cursor.set_sample(late)
    files_late = win._session.register_files_at(late)
    rdev = sorted(files_late)[0]
    v_late = files_late[rdev].value(0x1081)
    win._reg_view.set_files(win._session.register_files_at(0))   # simulate load_session reset
    win._restore_cursor(late)                                     # value already == late
    assert rdev in win._reg_view._files and win._reg_view._files[rdev].value(0x1081) == v_late
    win.cursor.set_sample(0)


def test_studio_ui_batch(win):
    from swi3s_studio import __version__ as _ver
    assert "Demo" in win.windowTitle() and _ver in win.windowTitle(), win.windowTitle()
    assert win._reg_view._tree.indentation() <= 12
    # The Timing dock is titled Timing; per-section UI loaded.
    assert win._eye_dock.windowTitle() == "Timing"
    assert win._eye_view._sections, "timing view got no per-section UI stats"
    assert all("ui_ns" in s for s in win._eye_view._sections)
    # Raw capture: zoom-to-2-rows runs; a max-zoom (1-UI) floor is set.
    win.cursor.set_sample(win._session.commands[2]["start_sample"])
    win._raw_view.zoom_to_rows(2)
    rx0, rx1 = win._raw_view._plot.getViewBox().viewRange()[0]
    assert rx1 > rx0
    assert win._raw_view._ui_samples > 0
    # Decoded Samples: DP + channel filters are multi-select and return lists.
    from swi3s_studio.ui.decoded_sample_view import _MultiSelect
    sv = win._sample_view
    assert isinstance(sv._port_cb, _MultiSelect) and isinstance(sv._chan_cb, _MultiSelect)
    acts = sv._port_cb._menu.actions()
    if len(acts) >= 2:
        acts[0].setChecked(True); acts[1].setChecked(True)
        ports, _ch, _pred = sv.filters()
        assert ports is not None and len(ports) == 2, ports     # multi-select → list
    # Register no-op edit: forcing a register to the value it already has must NOT start
    # a re-decode or add an override.
    late = win._session.command_cursor_sample(win._session.commands[-1])
    win.cursor.set_sample(int(late))
    files_late = win._session.register_files_at(int(late))
    dev0 = sorted(files_late)[0]
    cur_v = files_late[dev0].value(0x2090)
    before = dict(win._session.register_overrides)
    win._on_register_edited(dev0, 0x2090, cur_v)
    assert win._session.register_overrides == before, "no-op edit changed overrides"
    assert getattr(win, "_load_thread", None) is None, "no-op edit started a re-decode"
    win.cursor.set_sample(0)


def test_the_analyzer_opens_empty_and_says_how_to_open_a_capture():
    """No capture is decoded unasked: not when the window is built, not on entering the
    Bus Analyzer. A demo is one menu item away (File ▸ Open Demo Capture). The empty panes
    say how to open a capture instead of showing blank tables and axes."""
    from swi3s_studio.ui.mode_controller import ANALYSIS, VISUALIZATION

    w = MainWindow()
    assert w._session is None, "MainWindow.__init__ decoded a capture"
    w.resize(1400, 900)
    w.show()
    w._mode_mgr.switch_to(ANALYSIS)
    QApplication.processEvents()
    assert w._session is None, "entering Bus Analyzer decoded a capture"
    shown = [h for h in w._empty_hints if h.isVisible()]
    assert len(shown) == len(w._empty_hints) >= 5
    assert "Open Capture" in w._empty_hints[0].text() and "Open Demo Capture" in w._empty_hints[0].text()
    w._mode_mgr.switch_to(VISUALIZATION)
    w._mode_mgr.switch_to(ANALYSIS)
    assert w._session is None
    w.close()


def test_opening_a_capture_clears_the_empty_notes():
    from swi3s_studio.session import Session

    w = MainWindow()
    w.resize(1400, 900)
    w.show()
    w.load_session(Session.from_demo(8))           # stands in for an opened capture
    QApplication.processEvents()
    assert w._session is not None
    assert not any(h.isVisible() for h in w._empty_hints)
    w.close()


def test_load_demo_async_when_event_loop_live():
    """When the event loop is running, load_demo goes through the async worker + progress
    dialog (same as an external capture), instead of blocking the GUI thread — the 1 s demo
    is seconds of synthesis + decode. Before the loop starts / in headless tests it stays
    synchronous, so a headless load_demo() returns with the session ready. Pumps events to
    completion. (conftest sets SWI3S_DEMO_SAMPLES=300, so the pumped decode is quick.)"""
    import time
    w = MainWindow()                                    # the constructor loads nothing
    assert w._session is None and getattr(w, "_load_thread", None) is None
    w.load_demo()                                       # loop not live yet => synchronous
    assert w._session is not None and getattr(w, "_load_thread", None) is None
    MainWindow._event_loop_live = True
    try:
        w.load_demo(phy=3)
        assert getattr(w, "_load_thread", None) is not None, "load_demo didn't start the async worker"
        assert getattr(w, "_load_dlg", None) is not None, "no progress dialog shown"
        # Wall-clock wait, not a fixed iteration count: processEvents() returns instantly
        # on an empty queue, so `for _ in range(N)` measures CPU spin, not elapsed time.
        deadline = time.time() + 60.0
        while getattr(w, "_load_thread", None) is not None:
            if time.time() > deadline:
                break
            _app.processEvents()
            time.sleep(0.005)
        assert getattr(w, "_load_thread", None) is None, "async demo load never finished"
        assert w._session.link_control.phy_name == "PHY3"
    finally:
        MainWindow._event_loop_live = False


def test_cursor_cascade_coalesces_when_event_loop_live():
    """Clicking around the timeline must not stack a full heavy pane rebuild (register
    replay + symbol/sample table + grid) per click on the main thread. When the event
    loop is live, the heavy half of the cursor cascade is deferred to a single-shot timer
    that coalesces rapid cursor changes into ONE rebuild at the resting cursor; the cheap
    cursor LINE still moves on every change. Headless / tests keep it synchronous."""
    import time
    w = MainWindow()
    w.load_demo()                                    # __init__ does not preload one
    s = w._session
    assert s is not None
    N = int(s.capture.clock_edges[-1])
    heavy = [0]
    orig = w._apply_cursor_heavy

    def counted():
        heavy[0] += 1
        orig()
    w._apply_cursor_heavy = counted
    w._cursor_heavy_timer.timeout.disconnect()
    w._cursor_heavy_timer.timeout.connect(counted)

    MainWindow._event_loop_live = True
    try:
        for i in range(15):                              # rapid, no idle between (fast clicking)
            w.cursor.set_sample(int(N * (0.2 + 0.04 * i)))
        assert heavy[0] == 0, "heavy cascade ran synchronously — not deferred/coalesced"
        assert w._timeline._cursor == int(N * (0.2 + 0.04 * 14)), "cursor line didn't track"
        for _ in range(200):                             # let the coalescing timer fire once
            if heavy[0]:
                break
            time.sleep(0.005)
            _app.processEvents()
        assert heavy[0] == 1, f"expected 1 coalesced rebuild, got {heavy[0]}"
    finally:
        MainWindow._event_loop_live = False


def test_teardown_is_idempotent_after_join_worker_threads():
    """The worker-completion handlers must survive join_worker_threads() clearing
    their state out from under them.

    QThread.wait() returns when the worker's run() returns — it does NOT mean the
    worker's queued done/failed signal has been DELIVERED. So closing the window (or
    the atexit hook) mid-load nulls _load_thread, the queued signal then lands, and
    _finish_load re-enters with everything already cleared. Both teardowns must return
    cleanly in that state.
    """
    w = MainWindow()
    for attrs, fn in (
        (("_load_thread", "_load_dlg", "_load_worker"), w._finish_load),
        (("_locate_thread", "_locate_dlg", "_locate_worker"), w._teardown_locate_thread),
    ):
        for a in attrs:
            setattr(w, a, None)
        fn()                      # must not raise
        for a in attrs:
            assert getattr(w, a) is None, f"{a} resurrected by a no-op teardown"
    w.join_worker_threads()
    w.join_worker_threads()       # idempotent


def test_no_worker_respawns_after_join_worker_threads():
    """Nothing may start a NEW worker thread once the window is closing.

    A worker's queued done/failed signal can still be delivered after
    join_worker_threads() has waited on it; a handler that ran the next queued request
    would spawn a QThread after the join (a destroyed-while-running SIGABRT). Both respawn
    paths (_run_pending_load and _start_tx_persist_worker) honour _closing.
    """
    w = MainWindow()
    w.join_worker_threads()
    assert w._load_pending is None, "join left pending work queued"
    # A request that lands in the queue after the join: (factory, after, kind, key, on_fail).
    w._load_pending = [(lambda **kw: w._session, None, "open", None, None)]
    w._run_pending_load()
    assert w._load_pending is None, "a request queued after the join was kept"
    assert getattr(w, "_load_thread", None) is None, \
        "a load thread was spawned after join_worker_threads()"
    w._start_tx_persist_worker(w._session, 0, object())
    assert not w._tx_persist_job.busy, \
        "a TX-persist scan was started after join_worker_threads()"


def test_locate_subcapture_refuses_a_second_search_while_one_runs(monkeypatch):
    """Re-invoking Locate Sub-Capture mid-search must not start a second worker.

    A second call must not overwrite _locate_thread / _locate_worker / _locate_dlg /
    _locate_path while the first worker runs (the same guard as _load_async and
    _start_tx_persist_worker).

    The refusal comes BEFORE the file dialog; the test asserts the dialog does not open.
    """
    import swi3s_studio.ui.main_window as mw
    w = MainWindow()
    try:
        opened, told = [], []
        monkeypatch.setattr(mw.QFileDialog, "getOpenFileNames",
                            lambda *a, **k: (opened.append(1), ([], ""))[1])
        monkeypatch.setattr(mw.QMessageBox, "information",
                            lambda *a, **k: told.append(a[1] if len(a) > 1 else ""))
        w._session = object()             # past the "no capture" check; unused on this path
        in_flight = object()
        w._locate_thread = in_flight      # a search is already running

        w.locate_subcapture()

        assert not opened, "the file dialog opened while a search was already running"
        assert told, "the second search was refused without telling the user why"
        assert w._locate_thread is in_flight, \
            "the running search's thread was overwritten by a second invocation"
    finally:
        w._locate_thread = None           # the sentinel is not a real QThread
        w._session = None
        w.join_worker_threads()


def test_locate_subcapture_does_not_start_while_closing(monkeypatch):
    """Once join_worker_threads() has run, a late menu action must not spawn a search —
    the same _closing rule _run_pending_load and _start_tx_persist_worker follow."""
    import swi3s_studio.ui.main_window as mw
    w = MainWindow()
    opened = []
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileNames",
                        lambda *a, **k: (opened.append(1), ([], ""))[1])
    w._session = object()
    w.join_worker_threads()               # sets _closing
    w.locate_subcapture()
    assert not opened, "a sub-capture search was started while the window was closing"
    assert getattr(w, "_locate_thread", None) is None, \
        "a locate thread was spawned after join_worker_threads()"
    w._session = None


def test_an_audio_view_with_no_decimation_restores_without_a_warning():
    """An empty decimation list is a valid saved entry; restoring the view's own state
    under a workspace file name reports nothing."""
    from swi3s_studio import import_notes
    from swi3s_studio.ui import view_state
    w = MainWindow()
    try:
        w.load_demo()
        view = w._audio_view
        entry = view_state.audio_state(view)
        assert entry["decimation"] == []
        with import_notes.collect() as notes:
            view_state.restore_audio(view, entry, source="ws.swi3s")
        assert [n.message for n in notes] == []
    finally:
        w.join_worker_threads()


def test_a_workspace_cursor_past_the_capture_opens_at_its_end_and_authoring_notes_name_the_file(
        tmp_path, monkeypatch):
    """The saved cursor is clamped into the active capture; a per-source authoring list of
    the wrong length is reported under the workspace file's name."""
    import json

    from conftest import pump_loads
    from PySide6.QtWidgets import QFileDialog

    w0 = MainWindow()
    w0.load_demo()
    src = dict(w0._session.source)
    last = int(w0._session.last_sample())
    w0.join_worker_threads()
    d = {"active_link": 0, "cursor": last + 10_000,
         "authoring": {"cds_tail": [1, 2, 3]},
         "links": [{"source": src, "name": "Link 1"}]}
    path = tmp_path / "far.swi3s"
    path.write_text(json.dumps(d), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    win = MainWindow()
    win.open_workspace()
    pump_loads(win)
    try:
        assert win.cursor.sample == last
        lines = [line for dlg in win.import_warning_dialogs() for line in dlg.lines()]
        assert any(line.startswith("far.swi3s: cds_tail has 3 values") for line in lines), lines
    finally:
        win.join_worker_threads()


def test_rebuilding_the_eye_filter_menu_does_not_accumulate_submenus():
    """Each rebuild deletes the previous Columns submenu and its actions."""
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QMenu

    from swi3s_studio.session import Session
    from swi3s_studio.ui.eye_view import EyeView
    ev = EyeView()
    s = Session.from_demo(64)
    ev.set_capture(s.capture)
    ev.set_analysis_context(s.segments, s.timing_regions(), s.timing_column_roles)
    ev._render()

    def counts():
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        return (len(ev._filter_menu.findChildren(QMenu)),
                len(ev._filter_menu.findChildren(QAction)))

    ev._rebuild_filter()
    base = counts()
    assert base[0] >= 1 and base[1] > 0, base         # the Columns submenu and its actions exist
    for _ in range(3):
        ev._rebuild_filter()
    assert counts() == base


def test_the_register_map_dialog_names_the_encoding_it_read_an_xml_file_as(tmp_path):
    """The dialog reads a file as the importer does: a non-UTF-8 XML file says which
    encoding it was read as, and a byte-order-marked file reads clean."""
    from swi3s_studio.ui.regmap_import_dialog import RegisterMapImportDialog
    xml = ('<register name="Gain \u00b5s" address="0x10000000"><bit position="0" name="x"/>'
           '<reset hex="01"/></register>')
    dlg = RegisterMapImportDialog()
    path = tmp_path / "amp.xml"
    path.write_bytes(xml.encode("cp1252"))
    dlg._path = str(path)
    dlg._reimport()
    assert dlg.report is not None
    assert dlg.report.warnings == ["the file is not UTF-8: read as cp1252"]
    path.write_bytes(xml.encode("utf-16"))
    dlg._reimport()
    assert dlg.report is not None and dlg.report.warnings == []
    assert dlg.pmap.registers[0].name == "Gain \u00b5s"


def test_an_excess_one_field_tooltip_says_whether_the_value_is_the_whole_stored_value():
    from swi3s_studio.model.registers import RegisterMap
    from swi3s_studio.ui.register_view import _field_tooltip
    rm = RegisterMap.default()
    lo = next(f for f in rm.resolve(0x2083).register.fields if f.name == "Interval[3:0]")
    assert lo.excess1
    assert "the whole assembled value is stored + 1" in _field_tooltip(lo, 15)
    whole = next(f for f in rm.resolve(0x1081).register.fields if f.name == "NumColumns")
    assert whole.excess1
    tip = _field_tooltip(whole, 31)
    assert "actual count = value + 1" in tip and "assembled" not in tip


def test_rebuilding_the_playback_menus_does_not_accumulate_action_groups():
    """QMenu.clear() destroys the actions, NOT the groups — those are children of the WINDOW.

    Rebinding self._play_device_group / _play_depth_group / _play_rate_groups only drops the
    last PYTHON reference to a C++ object Qt still owns, so each rebuild must delete the old
    groups. The decimation menu is rebuilt per capture load and per re-decode, one group per
    (device, dataport) audio stream.

    NOTE THE FLUSH: deleteLater() posts a DeferredDelete event, and QApplication.processEvents()
    does NOT run those; the test calls sendPostedEvents before counting.
    """
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QActionGroup

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    try:
        def count():
            return sum(isinstance(k, QActionGroup) for k in w.children())

        at_start = count()
        for _ in range(50):
            w._build_audio_playback_menu()
        app.sendPostedEvents(None, QEvent.DeferredDelete)
        assert count() == at_start, (
            f"{count() - at_start} QActionGroups survived 50 menu rebuilds "
            f"(started at {at_start})")
    finally:
        w.join_worker_threads()
        w.close()


def test_the_rows_to_draw_field_fits_its_widest_value_at_a_wider_font():
    """The Rows-to-draw field (a validator permitting five digits) is sized from font
    metrics, not a pixel constant, so "10240" fits under a wider platform font.

    THE STRESS FONT IS DERIVED FROM METRICS, not a point size, following the convention
    in test_authoring.py: grow the size until "10240" reaches a width a wider platform
    would plausibly produce. The font must be set on the APPLICATION before the window is
    built, since the minimum is computed from the field's font at construction.
    """
    from PySide6.QtGui import QFont, QFontMetrics

    app = QApplication.instance() or QApplication([])
    base = QFont(app.font())
    TARGET_PX = 90              # comfortably past the 63 px "10240" needs at 16pt monospace
    try:
        wide = QFont(base)
        for pt in range(base.pointSize() or 9, 72):
            wide.setPointSize(pt)
            if QFontMetrics(wide).horizontalAdvance("10240") >= TARGET_PX:
                break
        else:
            raise AssertionError("no point size up to 72 makes '10240' reach the stress width")
        app.setFont(wide)
        w = MainWindow()
        try:
            edit = w._grid_rows_edit
            need = edit.fontMetrics().horizontalAdvance("10240")
            assert edit.minimumWidth() >= need, (
                f"'10240' needs {need} px but the field's minimum is "
                f"{edit.minimumWidth()} px — it would clip")
            assert edit.maximumWidth() > need, \
                "the field has a maximum width at or below its content width"
        finally:
            w.join_worker_threads()
            w.close()
    finally:
        app.setFont(base)




def test_an_owned_one_shot_never_runs_on_a_destroyed_owner(monkeypatch):
    # timers.after: the context form cancels with its owner; where PySide lacks that
    # overload, the fallback checks the owner is alive before calling.
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer

    from swi3s_studio.ui import timers
    for patch_out_context in (False, True):
        if patch_out_context:
            real = QTimer.singleShot

            def no_context(ms, *args):
                if len(args) == 2:
                    raise TypeError("no (msec, context, functor) overload")
                return real(ms, *args)
            monkeypatch.setattr(QTimer, "singleShot", staticmethod(no_context))
        ran = []
        alive, gone = QObject(), QObject()
        timers.after(0, alive, lambda: ran.append("alive"))
        timers.after(0, gone, lambda: ran.append("gone"))
        gone.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        for _ in range(5):
            QApplication.processEvents()
        assert ran == ["alive"], (patch_out_context, ran)


def test_widget_code_schedules_no_unowned_one_shot():
    """Under swi3s_studio/ui every one-shot timer has an owner: `timers.after(ms, owner, fn)`
    or `QTimer.singleShot(ms, owner, fn)`, never the two-argument `QTimer.singleShot(ms, fn)`,
    which can call a widget deleted before it fires."""
    import ast
    import pathlib
    ui = pathlib.Path(__file__).resolve().parents[1] / "swi3s_studio" / "ui"
    unowned = []
    for path in sorted(ui.rglob("*.py")):
        if path.name == "timers.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "singleShot"
                    and len(node.args) + len(node.keywords) < 3):
                unowned.append(f"{path.relative_to(ui.parent.parent)}:{node.lineno}")
    assert not unowned, f"one-shot timers with no owner (use timers.after): {unowned}"
