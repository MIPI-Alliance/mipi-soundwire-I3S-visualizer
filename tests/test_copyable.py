"""Clipboard copy for the read-only data views (ui/copyable.enable_copy).

⌘/Ctrl+C copies the selected rows as TSV so decoded data can be pasted elsewhere; the
views stay read-only. The command table allows per-cell extended selection (the cursor
follows its current cell); the register map, CDS symbols and decoded samples allow multi-row
range copy.

Run: QT_QPA_PLATFORM=offscreen PYQTGRAPH_QT_LIB=PySide6 PYTHONPATH=. python3 -m pytest tests/test_copyable.py
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QAbstractItemView, QApplication

from swi3s_studio.ui.copyable import copy_selection

pytestmark = pytest.mark.gui


def _win():
    QApplication.instance() or QApplication([])
    from swi3s_studio.ui.main_window import MainWindow
    win = MainWindow()
    win.load_demo()
    return win


def test_command_table_copies_selected_row_as_tsv():
    win = _win()
    cv = win._cmd_view
    # Per-cell selection (the cursor follows the CURRENT cell, not selectedRows),
    # so cells are individually selectable/copyable and ranges drag out.
    assert cv.selectionMode() == QAbstractItemView.ExtendedSelection
    assert cv.selectionBehavior() == QAbstractItemView.SelectItems
    cv.selectRow(0)                                                  # whole-row select still works
    QGuiApplication.clipboard().clear()
    copy_selection(cv)
    text = QGuiApplication.clipboard().text()
    model = cv.model()
    want = [str(model.index(0, c).data() or "") for c in range(model.columnCount())
            if not cv.isColumnHidden(c)]
    assert len(want) > 1 and any(want)
    assert text.split("\n") == ["\t".join(want)], repr(text)        # row 0, every shown column


def test_command_current_cell_drives_cursor():
    """Selecting an individual CELL (not the whole row) moves the shared cursor to that
    command — the cursor follows the current cell, which is what makes per-cell
    selection safe. An external cursor move keeps the current cell on the matching row."""
    from PySide6.QtCore import QModelIndex
    win = _win()
    cv = win._cmd_view
    assert cv.model().rowCount() >= 2
    # A single non-first-column cell in row 1 (a cell, not a row selection).
    idx = cv.model().index(1, 1)
    cv.setCurrentIndex(idx)
    cmd = win._cmd_model.command_at(win._cmd_proxy.mapToSource(idx).row())
    assert cmd is not None
    assert win.cursor.sample == win._session.command_cursor_sample(cmd)
    # External cursor move to row 0's command -> current cell lands on that row.
    cmd0 = win._cmd_model.command_at(win._cmd_proxy.mapToSource(cv.model().index(0, 0)).row())
    win.cursor.set_sample(win._session.command_cursor_sample(cmd0))
    assert cv.currentIndex().row() == 0
    assert cv.selectionModel().isRowSelected(0, QModelIndex())


def test_multi_row_views_copy_ranges():
    win = _win()
    # Symbols / decoded samples / register map allow extended (range) selection + copy.
    assert win._symbol_view.selectionMode() == QAbstractItemView.ExtendedSelection
    assert win._sample_view._table.selectionMode() == QAbstractItemView.ExtendedSelection
    tree = win._reg_view._tree
    assert tree.selectionMode() == QAbstractItemView.ExtendedSelection
    assert tree.topLevelItemCount(), "demo populated no register blocks"
    tree.setCurrentItem(tree.topLevelItem(0))
    QGuiApplication.clipboard().clear()
    copy_selection(tree)
    assert QGuiApplication.clipboard().text().strip()


def test_copy_empty_selection_is_noop():
    win = _win()
    cv = win._cmd_view
    cv.clearSelection()
    QGuiApplication.clipboard().setText("sentinel")
    copy_selection(cv)                                               # nothing selected
    assert QGuiApplication.clipboard().text() == "sentinel"         # clipboard untouched


def test_cds_pane_copies_a_single_cell():
    """The CDS symbol pane supports per-cell copy, like the Command table: ⌘C on one
    cell copies just that Time or Raw value. Its cursor sync follows the CURRENT cell's
    row, the same way the Command table does.
    """
    win = _win()
    sv = win._symbol_view
    assert sv.selectionBehavior() == QAbstractItemView.SelectItems
    assert sv.rowCount() >= 3 and sv.columnCount() >= 2, "demo populated no CDS symbols"
    sv.clearSelection()
    sv.setCurrentCell(2, 1)
    sv.item(2, 1).setSelected(True)
    QGuiApplication.clipboard().clear()
    copy_selection(sv)
    got = QGuiApplication.clipboard().text()
    assert got == str(sv.item(2, 1).text()), got
    assert "\t" not in got and "\n" not in got, f"copied more than one cell: {got!r}"


def test_cds_pane_copies_a_cell_block_as_tsv():
    """Dragging out a rectangle copies a TSV grid — spreadsheet-ready.

    setSelected() bypasses SelectionBehavior (that policy governs MOUSE selection), so
    the selectionBehavior assert is what pins per-cell selection.
    """
    win = _win()
    sv = win._symbol_view
    assert sv.selectionBehavior() == QAbstractItemView.SelectItems
    assert sv.rowCount() >= 3 and sv.columnCount() >= 2, "demo populated no CDS symbols"
    sv.clearSelection()
    for r in (1, 2):
        for c in (0, 1):
            sv.item(r, c).setSelected(True)
    QGuiApplication.clipboard().clear()
    copy_selection(sv)
    lines = QGuiApplication.clipboard().text().split("\n")
    assert len(lines) == 2, lines
    assert all(len(l.split("\t")) == 2 for l in lines), lines
    assert lines[0] == f"{sv.item(1, 0).text()}\t{sv.item(1, 1).text()}"


def test_cds_cell_selection_still_drives_the_cursor():
    """Per-cell selection keeps the pane's cursor sync: clicking any cell emits the
    row's sample (selectedRows() is empty for a partial row, so the sync cannot use it)."""
    win = _win()
    sv = win._symbol_view
    assert sv.selectionBehavior() == QAbstractItemView.SelectItems
    assert sv.rowCount() >= 4, "demo populated no CDS symbols"
    seen = []
    sv.sampleSelected.connect(lambda s: seen.append(s))
    sv.setCurrentCell(3, 2)                      # a cell in the MIDDLE of the row
    assert seen, "selecting a cell did not move the shared cursor"
    assert seen[-1] == int(sv._symbols[3]["start_sample"])


def test_cds_programmatic_select_highlights_the_whole_row():
    """select_bus_row() (a cursor move from another pane) highlights the entire row,
    not the single current cell — otherwise the match reads as a stray dot."""
    win = _win()
    sv = win._symbol_view
    assert sv._symbol_rows, "demo populated no CDS symbols"
    sv.select_bus_row(sv._symbol_rows[min(5, len(sv._symbol_rows) - 1)])
    rows = sv.selectionModel().selectedRows()
    assert rows, "programmatic select did not select a full row"
    assert sv.currentRow() == rows[0].row(), "current cell left on a different row"


def test_register_rows_of_two_blocks_copy_as_two_lines_in_tree_order():
    """Rows of different blocks can share their row number under their block; each is its
    own TSV line, in the order the tree shows them."""
    from swi3s_studio.model import RegisterMap
    from swi3s_studio.ui.register_view import RegisterView
    QApplication.instance() or QApplication([])
    view = RegisterView(RegisterMap.default())
    tree = view._tree
    slc, cds = tree.topLevelItem(0), tree.topLevelItem(1)
    assert slc.childCount() > 1 and cds.childCount() > 1
    tree.clearSelection()
    for item in (cds.child(1), slc.child(1), slc):
        item.setSelected(True)
    QGuiApplication.clipboard().clear()
    copy_selection(tree)
    lines = QGuiApplication.clipboard().text().split("\n")
    assert [ln.split("\t")[0] for ln in lines] == [
        slc.text(0), slc.child(1).text(0), cds.child(1).text(0)], lines
