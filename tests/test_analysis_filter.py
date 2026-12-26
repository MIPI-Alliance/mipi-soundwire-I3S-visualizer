"""Error classification + command filter proxy tests.

Run: QT_QPA_PLATFORM=offscreen PYTHONPATH=. python3 -m pytest tests/test_analysis_filter.py
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from swi3s_studio import decode_capture
from swi3s_studio.analysis import command_error, count_errors, is_error
from swi3s_studio.ingest import transitions
from swi3s_studio.model import RegisterMap
from swi3s_studio.ui.command_table import CommandFilterProxy, CommandTableModel

pytestmark = pytest.mark.gui


def _cmd(**kw):
    base = dict(command="WriteA32", phase="Write", device_mask=0x001,
                has_manager_packet=True, opcode=0, has_address=True, address=0x1081,
                data=b"\x03", crc_valid=True, peripheral_response=-1, manager_response=-1,
                is_commit=False, commit_confirmed=False, has_ping_status=False,
                ping_status=None, has_read_data=False, read_data=b"", read_data_crc_valid=False,
                start_sample=0, end_sample=1)
    base.update(kw)
    return base


def test_error_classification():
    assert command_error(_cmd()) is None
    assert command_error(_cmd(crc_valid=False)) == "CRC error"
    # Write must select exactly one device (cardinality is a hard error).
    assert "expected 1" in command_error(_cmd(device_mask=0x003))
    assert "expected 1" in command_error(_cmd(device_mask=0x000))
    # A non-single-device command with no device selected is an error.
    assert "device mask" in command_error(_cmd(command="Ping", phase="GetStatus", device_mask=0))
    assert command_error(_cmd(command="Ping", phase="GetStatus", device_mask=0xFFF)) is None
    # A commit with no commit-group selected is an error.
    assert "group mask" in command_error(
        _cmd(command="SSCR", phase="Commit", is_commit=True, device_mask=0x001, group_mask=0))
    # Peripheral error-response token.
    assert command_error(_cmd(peripheral_response=13)) == "COMMAND_ERROR"


def test_demo_has_no_errors():
    res = decode_capture(transitions.demo_capture(8))
    assert count_errors(res.commands) == 0


def test_filter_proxy():
    _app = QApplication.instance() or QApplication([])
    rmap = RegisterMap.default()
    cmds = [_cmd(command="Ping", phase="GetStatus", device_mask=0xFFF, start_sample=0),
            _cmd(command="WriteA32", start_sample=10),
            _cmd(command="WriteA32", crc_valid=False, start_sample=20),   # error
            _cmd(command="SSCR", phase="Commit", is_commit=True, group_mask=0x1, start_sample=30)]
    model = CommandTableModel(cmds, rmap, 1_000_000)
    proxy = CommandFilterProxy()
    proxy.setSourceModel(model)
    assert proxy.rowCount() == 4

    proxy.set_kinds({"WriteA32"})
    assert proxy.rowCount() == 2
    proxy.set_kinds(set())

    proxy.set_errors_only(True)
    assert proxy.rowCount() == 1
    src = proxy.mapToSource(proxy.index(0, 0))
    assert is_error(model.command_at(src.row()))
    proxy.set_errors_only(False)

    # Multi-select kinds: WriteA32 OR Ping.
    proxy.set_kinds({"WriteA32", "Ping"})
    assert proxy.rowCount() == 3
    proxy.set_kinds(set())

    # Boolean free text: AND requires both terms; OR matches either.
    proxy.set_text("write and ping")
    assert proxy.rowCount() == 0          # no row mentions both
    proxy.set_text("write and bad")
    assert proxy.rowCount() == 1          # the CRC-bad WriteA32 (CRC col = "BAD")
    proxy.set_text("ping or sscr")
    assert proxy.rowCount() == 2
    # Parentheses + precedence: (ping or sscr) and getstatus -> only the Ping.
    proxy.set_text("(ping or sscr) and getstatus")
    assert proxy.rowCount() == 1
    # Without parens, AND binds tighter: ping or (sscr and commit) -> the Ping and the
    # SSCR; read left to right it would be (ping or sscr) and commit -> only the SSCR.
    proxy.set_text("(ping or sscr) and commit")
    assert proxy.rowCount() == 1
    proxy.set_text("ping or sscr and commit")
    assert proxy.rowCount() == 2
    proxy.set_text("")

    proxy.set_text("ping")
    assert proxy.rowCount() == 1


def test_cursor_selects_nearest_visible_command_under_filter():
    """Moving the timeline cursor must surface the nearest NON-filtered command at the
    top of the table. When the exact nearest command is filtered out,
    _select_command_for_sample falls back to the nearest visible one (preferring the
    closest at/before the cursor), rather than selecting nothing."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()
    starts = win._starts
    assert len(starts) >= 4, len(starts)

    # Filter to a single command kind so several source rows are hidden.
    win._cmd_proxy.set_kinds({"WriteA32"})
    try:
        visible_src = {win._cmd_proxy.mapToSource(win._cmd_proxy.index(r, 0)).row()
                       for r in range(win._cmd_proxy.rowCount())}
        assert visible_src and len(visible_src) < len(starts), "need some hidden rows"

        def selected_src_row():
            rows = win._cmd_view.selectionModel().selectedRows()
            assert rows, "nothing selected"
            return win._cmd_proxy.mapToSource(rows[0]).row()

        # Cursor exactly on a HIDDEN command -> selection falls back to the nearest
        # visible command at/before it (never nothing, never the raw hidden row).
        hidden = sorted(set(range(len(starts))) - visible_src)
        for h in hidden:
            win._select_command_for_sample(int(starts[h]))
            sel = selected_src_row()
            assert sel in visible_src, (h, sel)
            assert sel <= h or all(v > h for v in visible_src), (h, sel)

        # Cursor on a VISIBLE command still selects exactly that command.
        for v in sorted(visible_src):
            win._select_command_for_sample(int(starts[v]))
            assert selected_src_row() == v, v
    finally:
        win._cmd_proxy.set_kinds(set())


def test_filter_change_repops_nearest_command():
    """Changing a command filter must re-pop the nearest still-visible command to the
    top of the table at the current cursor — the previously-selected command may now
    be hidden. _on_command_filter_changed re-runs the cursor->command selection."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()
    starts = win._starts
    assert len(starts) >= 4

    def selected_src_row():
        rows = win._cmd_view.selectionModel().selectedRows()
        return win._cmd_proxy.mapToSource(rows[0]).row() if rows else None

    # Park the cursor on a command a WriteA32 filter will HIDE (pick a non-write).
    hidden = next((i for i, c in enumerate(win._session.commands)
                   if c.get("command") != "WriteA32"), None)
    assert hidden is not None, "demo should have a non-WriteA32 command"
    win.cursor.set_sample(int(starts[hidden]))

    # Apply the filter via the real slot; selection must land on a VISIBLE command.
    win._cmd_proxy.set_kinds({"WriteA32"})
    win._on_command_filter_changed()
    visible_src = {win._cmd_proxy.mapToSource(win._cmd_proxy.index(r, 0)).row()
                   for r in range(win._cmd_proxy.rowCount())}
    sel = selected_src_row()
    assert sel in visible_src, (sel, visible_src)
    win._cmd_proxy.set_kinds(set())


def test_command_row_is_zero_based():
    """The Row column displays 0-based bus rows: a mid-row-start capture anchors
    internally at row_base > 0, so the model subtracts row_origin so the first row
    reads as 0 (Session.row_origin)."""
    from PySide6.QtCore import Qt
    QApplication.instance() or QApplication([])
    rmap = RegisterMap.default()
    cmds = [_cmd(bus_row=1, start_sample=0), _cmd(bus_row=82, start_sample=10)]
    # row_origin = 1 (capture's first complete row is internal row 1).
    model = CommandTableModel(cmds, rmap, 1_000_000, row_origin=1)
    assert model.data(model.index(0, 0), Qt.DisplayRole) == "0"     # 1 - 1
    assert model.data(model.index(1, 0), Qt.DisplayRole) == "81"    # 82 - 1
    # Default origin 0 leaves rows unchanged.
    m0 = CommandTableModel(cmds, rmap, 1_000_000)
    assert m0.data(m0.index(0, 0), Qt.DisplayRole) == "1"


def test_command_filter_survives_a_redecode():
    """A re-decode of the SAME capture (SSP step, register/scrambler override, or a
    Port-Samples collect) reloads the same session in place and must KEEP the command
    filter — only a genuinely new capture clears it."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.session import Session
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()                                # the demo is not preloaded in __init__
    win._cmd_proxy.set_kinds({"WriteA32"})
    assert win._cmd_proxy._kinds == {"WriteA32"}
    win.load_session(win._session)                 # re-decode: same session object
    assert win._cmd_proxy._kinds == {"WriteA32"}, "re-decode must keep the command filter"
    win.load_session(Session.from_demo(8))         # fresh capture: a new session
    assert win._cmd_proxy._kinds == set(), "a new capture clears the filter"
    win.close()


def test_row_sync_cursor_paths_land_on_rsp():
    """Selecting a CDS symbol, jumping to an SSCR, and the cursor<->command `_starts`
    index all anchor on the Row Sync Point (the
    RSP rising edge / CDS marker), not the Column-0 closing edge one UI later."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()
    s = win._session
    spu = int(max(1, s.sample_rate_hz / s.ui_rate_hz))
    # `_starts` is RSP-space: a cursor parked on a command's own anchor resolves back to
    # that command (robust to any two sharing a row -> equal anchor). The bisect in
    # _select_command_for_sample REQUIRES these anchors ascending — synthetic Commit-Point
    # rows (anchor == RSP) interleave with real commands (anchor == RSP one UI before the
    # closing edge), and the stable sort must keep the merged list monotonic.
    assert win._starts == sorted(win._starts), \
        "cursor<->command bisect requires ascending RSP anchors across commands + commit points"
    for i in (0, 2, 3):
        win._select_command_for_sample(int(win._starts[i]))
        sel = win._cmd_proxy.mapToSource(win._cmd_view.selectionModel().selectedRows()[0]).row()
        assert win._starts[sel] == win._starts[i], (i, sel)
    # Symbol selection lands the cursor on a CDS RSP edge, at/before the symbol's Column-0
    # closing edge.
    sym = next(y for y in s.symbols(64) if y.get("kind") == 1)   # a comma at Column 0
    win._on_symbol_selected(int(sym["start_sample"]))
    cur = win.cursor.sample
    cds = {int(m) for m in s.cds_column_samples(cur - 2 * spu, cur + 2 * spu)}
    assert cur in cds and cur <= int(sym["start_sample"]), (cur, int(sym["start_sample"]))
    # SSCR/DSCR jump targets are all RSPs (idempotent under row_sync_sample).
    pts = win._sscr_samples()
    assert pts and all(p == s.row_sync_sample(p) for p in pts), pts
    win.close()


def test_search_text_matches_what_the_cells_display():
    """The free-text filter must match what the user can SEE.

    search_text() builds a row's searchable string from _display_text(cmd, column) rather than
    self.data(self.index(row, col)); both go through the one formatter, and this asserts they
    agree for every row and every column of a real decode.
    """
    _app = QApplication.instance() or QApplication([])
    from swi3s_studio.session import Session
    s = Session.from_demo(4000)
    model = CommandTableModel(list(s.commands), RegisterMap.default(), 1_000_000)
    assert model.rowCount() > 0, "the demo produced no commands"
    for row in range(model.rowCount()):
        via_cells = " ".join(str(model.data(model.index(row, c)) or "")
                             for c in range(model.columnCount())).lower()
        assert model.search_text(row) == via_cells, f"row {row} searches differently than it reads"


def test_the_expression_filter_is_debounced_and_applies_on_demand():
    """Typing must not queue one whole-table sweep per character.

    Each set_text invalidates the proxy filter, which re-tests every source row; the first
    sweep after a model reset also fills the row-text cache. textChanged therefore only
    RESTARTS a short timer, and the apply happens once when typing pauses — while Enter and
    Clear All Filters apply immediately.
    """
    _app = QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    try:
        win.load_demo(2000)
        win._filter_expression_dialog()               # builds the box, the timer and the wiring
        assert win._expr_timer is not None and win._expr_timer.isSingleShot()

        win._expr_edit.setText("wri")                 # three chars in one burst
        assert win._expr_timer.isActive(), "textChanged must debounce, not apply"
        assert "expr" not in win._cmd_proxy.describe_active(), \
            "the filter applied before the debounce elapsed"

        win._apply_expr_filter()                      # what the timer (or Enter) does
        assert not win._expr_timer.isActive(), "an immediate apply must cancel the pending tick"
        assert "expr" in win._cmd_proxy.describe_active(), "the immediate apply did not filter"
        assert win._cmd_proxy.rowCount() < win._cmd_model.rowCount()

        win._clear_all_filters()                      # must take effect at once, not in 200 ms
        assert not win._expr_timer.isActive()
        assert win._expr_edit.text() == ""
        assert win._cmd_proxy.rowCount() == win._cmd_model.rowCount(), \
            "Clear All Filters left the expression applied"
    finally:
        win.join_worker_threads()
        win.close()


@pytest.mark.parametrize("row_column_shown", [False, True])
def test_the_playhead_command_is_the_top_row_whichever_way_the_playhead_moves(row_column_shown):
    """Moving the playhead down and then up through the commands puts the selected command
    at the top of the table each time, with the Row column hidden (the default) or shown."""
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.resize(1200, 800)
    win.show()
    win.load_demo(2000)
    view = win._cmd_view
    view.setColumnHidden(0, not row_column_shown)
    view.setFixedHeight(160)
    QApplication.processEvents()
    starts = list(win._starts)
    rows = len(starts)
    picks = [rows // 4, rows // 2, rows // 3, rows // 6, rows // 2 + 3]
    assert rows > 30 and all(p < rows - 10 for p in picks), rows
    for p in picks:
        win._select_command_for_sample(int(starts[p]))
        QApplication.processEvents()
        sel = view.selectionModel().selectedRows()[0].row()
        assert view.indexAt(view.viewport().rect().topLeft()).row() == sel, (p, sel)
    win.close()
