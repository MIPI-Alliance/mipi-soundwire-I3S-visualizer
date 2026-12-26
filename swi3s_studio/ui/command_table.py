"""Command table: a virtual model over the decoded command stream.

Address is resolved to register + field names via the RegisterMap, so a
WriteA32 reads e.g. "SLC.NumColumns" with a "NumColumns=3" tooltip.
"""
from __future__ import annotations

import contextlib
import re
from typing import Callable, List, Optional

import numpy as np
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QMenu, QTableView, QWidget

from ..analysis import command_error, is_error
from ..analysis.responses import command_payload, response_summary
from ..model import RegisterMap
from .quiet_focus import QuietFocusMixin
from .row_origin import RowOriginMixin
from .theme import VizTheme, analyzer_stylesheet

_ERROR_BG = QColor(VizTheme.SEM_ERROR_BG)

# Row error shading + the "Errors only" filter both key off analysis.errors'
# is_error/command_error, one predicate for both. It also covers a decoder-flagged
# EnableCh_CURR write with Interval != 1 Row (native Decoder::feed / CommandRec::
# enablechCurrError; see analysis/errors.command_error).
_row_is_error = is_error
_row_error_tooltip = command_error


# Columns follow the on-wire command structure: PhaseID, Device Mask, Packet
# Length, then the Manager Packet (Opcode, Address, Register, Data, Group Mask),
# then CRC and the response. Row/Time lead for navigation.
_COLUMNS = ["Row", "ΔRows", "Time (µs)", "ΔTime (µs)", "PhaseID", "Devices", "Packet Length",
            "Opcode", "Address", "Register", "Data", "Group Mask", "CRC", "Response"]
_COL = {name: i for i, name in enumerate(_COLUMNS)}
COLUMN_NAMES = tuple(_COLUMNS)           # a per-Link table's columns, as headers name them

# The two delta columns count from the ROW ABOVE AS THE TABLE SHOWS IT, filtered and sorted,
# so filtering to SSPA reads SSPA spacing and a filter to one device reads its traffic's
# gaps. That makes them the proxy's to compute (CommandFilterProxy.data), not the model's: a
# source row has no "row above" until the filter and sort say which it is. A value counted
# from the row above as shown is not a sort key, so a click on either header leaves the sort
# as it was (UNSORTABLE).
_DELTA = {"ΔRows": "rows", "ΔTime (µs)": "time"}
UNSORTABLE = frozenset(_DELTA)
# The columns a workspace that does not record its column list ("columns") has no setting
# for: they take the table's default.
UNRECORDED_COLUMNS = frozenset(_DELTA)

# Every capture's table starts with these columns hidden (the header's right-click menu
# shows them) and these widths, in px, on the columns shown. A hidden column shown from
# the menu is fitted to its contents.
DEFAULT_HIDDEN = frozenset({"Row", "ΔRows", "ΔTime (µs)", "Devices", "Packet Length",
                            "Group Mask", "CRC"})
DEFAULT_WIDTHS = {"Time (µs)": 100, "PhaseID": 86, "Opcode": 98, "Address": 96,
                  "Register": 257, "Data": 209, "Response": 313}

# Two-line header labels for columns whose LABEL is wider than their (narrow) data —
# so the column shrinks to the wider word instead of the full label. The base name is
# still used for sorting / the column-picker menu.
_WRAP_HEADERS = {"Packet Length": "Packet\nLength", "Group Mask": "Group\nMask"}

# Sort key per column: numeric where it matters, else the display text. Used via a
# dedicated sort role so e.g. Row/Time/masks sort numerically, not lexically.
SORT_ROLE = Qt.UserRole + 7
ROW_COL = 0                              # the "Row" column index (0-based bus row)


def _collapse_ranges(nums) -> str:
    """Collapse a sorted list of ints into comma-separated runs, e.g.
    [1, 3, 4, 5] -> '1,3-5'."""
    out = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ",".join(out)


def _mask_list(mask: int) -> str:
    bits = [i for i in range(16) if mask & (1 << i)]
    return _collapse_ranges(bits) if bits else "—"


def _device_list(mask: int) -> str:
    devs = [i for i in range(12) if mask & (1 << i)]
    return _collapse_ranges(devs) if devs else "—"


# ---- the Filter Expression: and / or / parentheses over substring terms ----
MAX_FILTER_DEPTH = 32          # parentheses nested deeper are refused (FilterError)
MAX_FILTER_TERMS = 256         # an expression holding more terms is refused (FilterError)

# An operator is `and` or `or` (any case) delimited by white space, a parenthesis or the
# text's ends; the text between operators and parentheses is a term.
_TOK_RE = re.compile(r"(?<![^\s()])(and|or)(?![^\s()])|[()]", re.IGNORECASE)


class FilterError(ValueError):
    """A Filter Expression past MAX_FILTER_DEPTH or MAX_FILTER_TERMS; the message names
    the limit."""


def _tokenize(text: str) -> list:
    """`text` as "(", ")", "AND", "OR" and ("TERM", term) tokens. A term is the text between
    operators and parentheses, stripped and lower-cased; an empty one is dropped."""
    toks: list = []
    pos = 0
    for m in _TOK_RE.finditer(text):
        term = text[pos:m.start()].strip().lower()
        if term:
            toks.append(("TERM", term))
        tok = m.group(0)
        toks.append(tok if tok in "()" else tok.upper())
        pos = m.end()
    term = text[pos:].strip().lower()
    if term:
        toks.append(("TERM", term))
    return toks


def _group(op: str, nodes: list):
    """`nodes` joined by `op`, a child of the same operator flattened into it; one node
    is itself, none is None."""
    flat: list = []
    for n in nodes:
        flat.extend(n[1] if n[0] == op else [n])
    return None if not flat else flat[0] if len(flat) == 1 else (op, flat)


def _limits(toks: list) -> None:
    """Raise FilterError when `toks` nest parentheses deeper than MAX_FILTER_DEPTH or hold
    more than MAX_FILTER_TERMS terms; an unmatched ")" does not count."""
    depth = deepest = terms = 0
    for t in toks:
        if t == "(":
            depth += 1
            deepest = max(deepest, depth)
        elif t == ")":
            depth = max(0, depth - 1)
        elif isinstance(t, tuple):
            terms += 1
    if deepest > MAX_FILTER_DEPTH:
        raise FilterError(f"The expression nests parentheses {deepest} deep; at most "
                          f"{MAX_FILTER_DEPTH} are read.")
    if terms > MAX_FILTER_TERMS:
        raise FilterError(f"The expression holds {terms} terms; at most "
                          f"{MAX_FILTER_TERMS} are read.")


def parse_filter(text: str):
    """Parse a Filter Expression into ("TERM", term), ("and", [nodes]) or ("or", [nodes]),
    or None for an expression with no term.

    - A term is the text between operators and parentheses, stripped and lower-cased, so a
      run of words is one phrase term.
    - `and`/`or` (any case) are operators only as whole words delimited by white space, a
      parenthesis or the text's ends.
    - Groups and terms with no operator between them meet as AND; AND binds tighter than OR.
    - An operator with a missing operand is ignored, an unmatched ")" is ignored, an
      unclosed "(" closes at the end, and an empty group is nothing.

    Raises FilterError past MAX_FILTER_DEPTH or MAX_FILTER_TERMS, and nothing else. The
    parse is iterative, so its result does not depend on the caller's stack."""
    toks = _tokenize(text or "")
    _limits(toks)
    stack: list = [([], [])]           # each open group: (its OR operands, the current AND run)

    def close(frame):
        alts, run = frame
        if run:
            alts.append(_group("and", run))
        return _group("or", alts)
    for t in toks:
        if t == "(":
            stack.append(([], []))
        elif t == ")":
            if len(stack) > 1:
                node = close(stack.pop())
                if node is not None:
                    stack[-1][1].append(node)
        elif t == "OR":
            alts, run = stack[-1]
            if run:
                alts.append(_group("and", run))
                run.clear()
        elif t != "AND":
            stack[-1][1].append(t)
    while len(stack) > 1:
        node = close(stack.pop())
        if node is not None:
            stack[-1][1].append(node)
    return close(stack[0])


def compile_filter(node) -> Callable[[str], bool]:
    """A predicate over a lower-cased haystack for a parse_filter node (None: every
    haystack). A node's terms are tested in one C-level all/any; each child group is one
    call, so a row costs 1 + the number of groups evaluated in Python calls."""
    if node is None:
        return lambda hay: True
    if node[0] == "TERM":
        term = node[1]
        return lambda hay: term in hay
    terms = [k[1] for k in node[1] if k[0] == "TERM"]
    subs = [compile_filter(k) for k in node[1] if k[0] != "TERM"]
    if node[0] == "and":
        if not subs:
            return lambda hay: all(map(hay.__contains__, terms))

        def every(hay):
            if not all(map(hay.__contains__, terms)):
                return False
            for sub in subs:
                if not sub(hay):
                    return False
            return True
        return every
    if not subs:
        return lambda hay: any(map(hay.__contains__, terms))

    def some(hay):
        if any(map(hay.__contains__, terms)):
            return True
        for sub in subs:
            if sub(hay):
                return True
        return False
    return some


class CommandTableModel(RowOriginMixin, QAbstractTableModel):
    def __init__(self, commands: List[dict], rmap: RegisterMap,
                 sample_rate_hz: int, peripheral_maps=None, row_origin: int = 0) -> None:
        super().__init__()
        self._cmds = commands
        self._rmap = rmap
        # Per-device peripheral (vendor) register maps {device: PeripheralRegisterMap},
        # used to name addresses in device-defined space for that device's commands.
        self._peripheral_maps = dict(peripheral_maps or {})
        self._rate = sample_rate_hz or 1
        # Displayed bus rows are 0-based (RowOriginMixin.display_row): subtract the
        # capture's first-row origin (a mid-row-start capture anchors internally at
        # row_base > 0) so the first row reads as 0. See Session.row_origin.
        self._row_origin = int(row_origin)
        self._search_cache: dict = {}        # row -> lowercased display haystack

    def _display_row(self, cmd: dict) -> int:
        """0-based bus row for a command's display cell."""
        return self.display_row(cmd.get("bus_row", 0))

    def set_commands(self, commands: List[dict]) -> None:
        self.beginResetModel()
        self._cmds = commands
        self._search_cache = {}
        self.endResetModel()

    def set_peripheral_maps(self, maps) -> None:
        """Rebind per-device peripheral register maps and refresh, so device-defined
        addresses show their vendor register names + field decode in the table."""
        self.beginResetModel()
        self._peripheral_maps = dict(maps or {})
        self._search_cache = {}
        self.endResetModel()

    def search_text(self, row: int) -> str:
        """Lowercased, space-joined display text of a row, cached — so the free-text
        filter compares a prebuilt string instead of re-rendering every cell (register
        labels, response decode, …) of every row on each keystroke.

        THE CACHE IS COLD AFTER EVERY MODEL RESET (set_commands / set_peripheral_maps), and
        the first keystroke after one fills it: QSortFilterProxyModel sweeps EVERY source row
        on the first invalidateFilter, so the whole table is rendered on the GUI thread once.

        Built via haystack() (_display_text per column) rather than
        self.data(self.index(row, c)), which avoids a QModelIndex construction and a role
        dispatch per cell. The filter's own debounce (see main_window's expression dialog)
        keeps the sweep to one per typing pause rather than one per character.
        """
        s = self._search_cache.get(row)
        if s is None:
            s = self.haystack(self._cmds[row])
            self._search_cache[row] = s
        return s

    def haystack(self, cmd: dict, time_text: Optional[str] = None) -> str:
        """The lowercased, space-joined display text of one command. `time_text`
        replaces the Time cell's text, for a view that shows a different time."""
        return " ".join(
            str((time_text if time_text is not None and n == "Time (µs)"
                 else self._display_text(cmd, n)) or "")
            for n in _COLUMNS).lower()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._cmds)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            name = _COLUMNS[section]
            return _WRAP_HEADERS.get(name, name)     # two-line label for wide-label columns
        return None

    def command_at(self, row: int) -> Optional[dict]:
        return self._cmds[row] if 0 <= row < len(self._cmds) else None

    # ---- the delta columns' inputs (computed by CommandFilterProxy) ----
    @staticmethod
    def delta_kind(column: int) -> Optional[str]:
        return _DELTA.get(_COLUMNS[column]) if 0 <= column < len(_COLUMNS) else None

    def delta_value(self, row: int, kind: str) -> float:
        cmd = self._cmds[row]
        if kind == "rows":
            return self._display_row(cmd)
        return int(cmd.get("start_sample", 0)) / self._rate * 1e6

    @staticmethod
    def delta_link(row: int) -> int:
        return 0

    @staticmethod
    def _cmd_device(cmd: dict) -> Optional[int]:
        """The command's single target device (first set bit of the mask), or None."""
        mask = int(cmd.get("device_mask", 0))
        if mask:
            for i in range(12):
                if mask & (1 << i):
                    return i
        return None

    def _peripheral_reg(self, cmd: dict, addr: int):
        """The peripheral RegisterSpec at `addr` for this command's device, or None."""
        dev = self._cmd_device(cmd)
        pmap = self._peripheral_maps.get(dev) if dev is not None else None
        return pmap.resolve(addr) if pmap is not None else None

    @staticmethod
    def _peripheral_field_summary(preg, byte: int) -> str:
        parts = [f"{n}={f.value_label(v)}" for n, v, f in preg.decode(byte)
                 if not n.lower().startswith("reserved")]
        return f"{preg.name}: " + ", ".join(parts) if parts else preg.name

    def _register_label(self, cmd: dict) -> str:
        if not cmd.get("has_address"):
            return ""
        res = self._rmap.resolve(cmd["address"])
        if not res:
            # Not a SWI3S register: try this device's peripheral (vendor) map, then
            # fall back to the address-region label (`registers.region_name`).
            preg = self._peripheral_reg(cmd, cmd["address"])
            if preg is not None:
                return preg.name
            from ..model.registers import region_name
            return region_name(cmd['address'])
        name = res.register.name
        if res.dp_index is not None:
            name = f"DP{res.dp_index}.{name}"
        if res.rank in ("NEXT", "CURR"):
            name += f"[{res.rank}]"
        # Drop the redundant SLC./DP. block prefixes (a DP register already reads
        # "DP{n}.…"); keep the block name for CDS / PHY1-3 where it disambiguates.
        if res.block in ("SLC", "DP"):
            return name
        return f"{res.block}.{name}"

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        cmd = self._cmds[index.row()]
        name = _COLUMNS[index.column()]
        if role == Qt.BackgroundRole:
            return _ERROR_BG if _row_is_error(cmd) else None
        if role == SORT_ROLE:                              # numeric where it helps
            if name == "Row":
                return self._display_row(cmd)
            if name == "Time (µs)":
                return int(cmd.get("start_sample", 0))
            if name == "Devices":
                return int(cmd.get("device_mask", 0))
            if name == "Packet Length":
                return int(cmd.get("packet_length", 0)) if cmd.get("has_manager_packet") else -1
            if name == "Group Mask":
                return int(cmd.get("group_mask", 0)) if cmd.get("is_commit") else -1
            return self.data(index, Qt.DisplayRole) or ""
        if role == Qt.ToolTipRole:
            err = _row_error_tooltip(cmd)
            if err:
                return f"⚠ {err}"
            payload = command_payload(cmd)
            if name in ("Address", "Register", "Data") and cmd.get("has_address") and payload:
                lines = []
                for i, b in enumerate(payload):
                    s = self._rmap.field_summary(cmd["address"] + i, b)
                    if not s:
                        preg = self._peripheral_reg(cmd, cmd["address"] + i)
                        if preg is not None:
                            s = self._peripheral_field_summary(preg, b)
                    lines.append(s or f"0x{cmd['address']+i:08X} = 0x{b:02X}")
                return "\n".join(lines)
            if name == "Response":                         # full text — the cell is capped/elided
                return response_summary(cmd) or None
            return None
        if role != Qt.DisplayRole:
            return None
        return self._display_text(cmd, name)

    def _display_text(self, cmd: dict, name: str):
        """The DisplayRole text for one column of one command.

        ONE DEFINITION, called by data() and by haystack(), which search_text() here and
        AllLinksCommandModel.search_text() build a row's text with, so the free-text filter
        matches what the user can SEE.

        TAKES (cmd, name) RATHER THAN A QModelIndex, so haystack() can build a row's text
        without constructing a QModelIndex per cell and re-entering data()'s role dispatch.
        """
        data = command_payload(cmd)
        if name == "Row":                                  # SWI3S bus row (0-based, Column-0 index)
            return f"{self._display_row(cmd):,}"
        if name == "Time (µs)":
            return f"{cmd.get('start_sample', 0) / self._rate * 1e6:,.2f}"
        if name in _DELTA:                                 # the proxy's (see _DELTA)
            return ""
        if name == "PhaseID":
            return cmd.get("phase", "")
        if name == "Devices":
            return _device_list(cmd.get("device_mask", 0))
        if name == "Packet Length":
            return str(int(cmd.get("packet_length", 0))) if cmd.get("has_manager_packet") else ""
        if name == "Opcode":
            return cmd.get("command", "")
        if name == "Address":
            return f"0x{cmd['address']:08X}" if cmd.get("has_address") else ""
        if name == "Register":
            return self._register_label(cmd)
        if name == "Data":
            return " ".join(f"0x{b:02X}" for b in data) if data else ""
        if name == "Group Mask":                           # commit-group mask (commits only)
            if not cmd.get("is_commit"):
                return ""
            m = int(cmd.get("group_mask", 0))
            return f"0x{m:02X} ({_mask_list(m)})"
        if name == "CRC":
            if not cmd.get("has_manager_packet"):
                return ""
            return "OK" if cmd.get("crc_valid") else "BAD"
        if name == "Response":
            return response_summary(cmd)
        return None


class CommandTableView(QuietFocusMixin, QTableView):
    def __init__(self) -> None:
        super().__init__()
        self.setStyleSheet(analyzer_stylesheet())
        # Per-cell selection (spreadsheet-style): an obvious cell copy, plus drag-out
        # range copy. Safe even though this table drives the shared cursor, because the
        # cursor follows the CURRENT cell's row (main_window: currentChanged ->
        # _on_command_selected), not selectedRows() — so a partial-row cell selection
        # doesn't break the sync. A cursor move from another pane selects the whole row.
        from .copyable import enable_copy
        enable_copy(self, cells=True)
        self.setAlternatingRowColors(True)
        self.verticalHeader().setVisible(False)      # drop the empty row-index column (Row column carries the bus row)
        # No sort to start with, and the header says so: the rows are in capture order.
        # Qt's default indicator (Row ▼) would claim a sort, and code that reads the sort
        # from the header (scope switches, saved workspaces) would apply it.
        self.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
        self.setSortingEnabled(True)                 # click a header to sort
        # Columns are hidden BY NAME and re-applied whenever the model resets: the All Links
        # model leads with a Link column, so an index would hide the wrong column after a
        # scope switch, and a reset re-creates the header's sections.
        self._hidden_names: set = set(DEFAULT_HIDDEN)
        # Don't stretch the last column: each keeps its own width (fit_columns), and the
        # table scrolls horizontally (per-pixel). A Response wider than its column (a
        # 12-device ping status) is elided, with its full text in the cell's tooltip.
        self.horizontalHeader().setStretchLastSection(False)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setTextElideMode(Qt.ElideRight)
        # Blank the scroll-area corner (where the H/V scrollbars meet) so it doesn't
        # draw a bordered square; the plain QWidget inherits FRAME_BG from the sheet.
        self.setCornerWidget(QWidget())
        # Column picker: right-click the header to show/hide columns.
        hdr = self.horizontalHeader()
        hdr.setDefaultAlignment(Qt.AlignCenter)      # centres single- and two-line labels
        hdr.setContextMenuPolicy(Qt.CustomContextMenu)
        hdr.customContextMenuRequested.connect(self._column_menu)
        hdr.sortIndicatorChanged.connect(self._refuse_unsortable)

    def scroll_row_to_top(self, row: int) -> None:
        """Scroll so `row` is the top row of the viewport (as far as the scroll range
        allows). Qt ignores a scroll to an index in a hidden column, so the index is taken
        in the first visible one."""
        model, header = self.model(), self.horizontalHeader()
        if model is None or not 0 <= row < model.rowCount():
            return
        col = next((c for c in range(model.columnCount()) if not header.isSectionHidden(c)),
                   None)
        if col is not None:
            self.scrollTo(model.index(row, col), QAbstractItemView.ScrollHint.PositionAtTop)

    def _refuse_unsortable(self, section: int, _order) -> None:
        """A header click or sortByColumn on an UNSORTABLE column: the indicator goes back
        to the sort the proxy holds (CommandFilterProxy.sort ignores those columns), with
        signals blocked so nothing re-sorts."""
        model = self.model()
        if model is None or not 0 <= section < model.columnCount() \
                or self._column_name(model, section) not in UNSORTABLE:
            return
        if isinstance(model, QSortFilterProxyModel):
            column, order = model.sortColumn(), model.sortOrder()
        else:
            column, order = -1, Qt.AscendingOrder
        hdr = self.horizontalHeader()
        blocked = hdr.blockSignals(True)
        try:
            hdr.setSortIndicator(column, order)
        finally:
            hdr.blockSignals(blocked)

    def retheme(self) -> None:
        """Re-apply the palette after a theme switch: refresh the error-row
        background colour and the item-view stylesheet, then repaint (the model's
        BackgroundRole reads the now-updated module colour)."""
        global _ERROR_BG
        _ERROR_BG = QColor(VizTheme.SEM_ERROR_BG)
        self.setStyleSheet(analyzer_stylesheet())
        self.viewport().update()

    def fit_columns(self) -> None:
        """Size every column to its content, then give the columns DEFAULT_WIDTHS names
        those widths. A hidden column is fitted too (resizeColumnsToContents passes it
        over), shown for the measure since a hidden section has no header size hint, so it
        has its contents' and its header's width when shown. Row is widened toward its widest text
        (resizeColumnsToContents only samples ~1000 rows, so the large bus-row number deep
        in a big capture would otherwise be elided) — but only across a BOUNDED head+tail
        sample, not all rows, so the cost does not grow with the capture. The Row number is
        ~monotonic (its max is at the tail), and resizeColumnsToContents already measured
        the head, so the extremes are covered."""
        self.resizeColumnsToContents()
        model = self.model()
        if model is None:
            return
        for c in range(model.columnCount()):
            if self.isColumnHidden(c):
                self.setColumnHidden(c, False)
                self.resizeColumnToContents(c)
                self.setColumnHidden(c, True)
        fm = self.fontMetrics()
        n = model.rowCount()
        _SAMPLE = 2000                                     # head + tail rows measured per column
        rows = (range(n) if n <= 2 * _SAMPLE
                else [*range(_SAMPLE), *range(n - _SAMPLE, n)])

        def widen_to_true_max(col: int) -> None:
            hidden = self.isColumnHidden(col)
            if hidden:                     # a hidden section reads 0 wide with no header hint
                self.setColumnHidden(col, False)
            widest = max(self.columnWidth(col), self.sizeHintForColumn(col),
                         self.horizontalHeader().sectionSizeHint(col))
            for r in rows:
                text = model.data(model.index(r, col), Qt.DisplayRole)
                if text:
                    widest = max(widest, fm.horizontalAdvance(str(text)) + 24)   # + cell padding
            self.setColumnWidth(col, widest)
            if hidden:
                self.setColumnHidden(col, True)

        # By header, not _COL index: the All Links view leads with a Link column.
        headers = [model.headerData(c, Qt.Horizontal, Qt.DisplayRole)
                   for c in range(model.columnCount())]
        if "Row" in headers:
            widen_to_true_max(headers.index("Row"))
        for c, name in enumerate(headers):
            if name in DEFAULT_WIDTHS:
                self.setColumnWidth(c, DEFAULT_WIDTHS[name])

    def setModel(self, model) -> None:  # noqa: N802 (Qt override)
        old = self.model()
        if old is not None:
            try:
                old.modelReset.disconnect(self.apply_hidden_names)
                old.layoutChanged.disconnect(self.apply_hidden_names)
            except (RuntimeError, TypeError):
                pass
        super().setModel(model)
        if model is not None:
            model.modelReset.connect(self.apply_hidden_names)
            model.layoutChanged.connect(self.apply_hidden_names)
        self.apply_hidden_names()

    @staticmethod
    def _column_name(model, column: int) -> str:
        return str(model.headerData(column, Qt.Horizontal, Qt.DisplayRole)).replace("\n", " ")

    def apply_hidden_names(self, *_a) -> None:
        model = self.model()
        if model is None:
            return
        for c in range(model.columnCount()):
            hide = self._column_name(model, c) in self._hidden_names
            was_hidden = self.isColumnHidden(c)
            self.setColumnHidden(c, hide)
            if was_hidden and not hide and self.columnWidth(c) <= 0:
                self.resizeColumnToContents(c)      # shown with no width: fit it

    def hidden_names(self) -> set:
        return set(self._hidden_names)

    def set_hidden_names(self, names) -> None:
        self._hidden_names = set(names)
        self.apply_hidden_names()

    def set_column_shown(self, name: str, on: bool) -> None:
        (self._hidden_names.discard if on else self._hidden_names.add)(name)
        self.apply_hidden_names()

    def _column_menu(self, pos) -> None:
        if self.model() is None:
            return
        menu = QMenu(self)
        menu.addAction("Show / hide columns").setEnabled(False)
        menu.addSeparator()
        hdr = self.horizontalHeader()
        for c in range(self.model().columnCount()):
            name = self._column_name(self.model(), c)            # wrapped labels flattened
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(not self.isColumnHidden(c))
            act.toggled.connect(lambda on, n=name: self.set_column_shown(n, on))
        menu.exec(hdr.mapToGlobal(pos))


# begin/endFilterChange() arrived in Qt 6.10, which deprecates invalidateFilter().
_HAS_FILTER_CHANGE = hasattr(QSortFilterProxyModel, "beginFilterChange")


class CommandFilterProxy(QSortFilterProxyModel):
    """Row filter over the command model: boolean free-text, multi-select command
    kind / addressed device / commit group, and an errors-only toggle. Sorts via a
    numeric sort role so Row/Time/masks order correctly.

    Free text supports `and` / `or` and parentheses over substring terms, e.g.
    `(write or read) and dp0`. AND binds tighter than OR; a multi-word run with no
    operator is a literal substring; adjacency implies AND."""

    def __init__(self) -> None:
        super().__init__()
        self._text_match = None        # compiled Filter Expression (None = match all)
        self._text_src = ""            # the Filter Expression applied
        self.refused_text = ""         # a saved expression refused by its limits, kept as it was
        self.refusal = ""              # why refused_text was refused
        self._kinds: set = set()       # empty = all command kinds
        self._kinds_none = False       # Commands ▸ None: no kind at all (not "empty = all")
        self._errors_only = False
        self._devices: set = set()     # empty = all; else device numbers to match
        self._groups: set = set()      # empty = all; else commit-group numbers
        self._batch_depth = 0
        self._batch_dirty = False
        self._batch_before: Optional[tuple] = None
        # True while the rows are re-tested. A filter that hides the current row makes
        # the view pick another current row; that is not a selection, and the shared
        # cursor ignores it (main_window._on_command_selected).
        self.refiltering = False
        self.setSortRole(SORT_ROLE)

    def _criteria(self) -> tuple:
        """Every filter criterion, comparable: two equal tuples accept the same rows."""
        return (self.filter_text(), frozenset(self._kinds), self._kinds_none,
                self._errors_only, frozenset(self._devices), frozenset(self._groups))

    @contextlib.contextmanager
    def batch(self):
        """Group filter changes: each criterion takes effect at once, and the rows are
        re-tested once, when the outermost batch ends and only if the criteria then differ
        from those it started with. A re-test visits every source row, so a batch of N
        changes costs one visit, not N."""
        if self._batch_depth == 0:
            self._batch_before = self._criteria()
        self._batch_depth += 1
        try:
            yield
        finally:
            self._batch_depth -= 1
            if self._batch_depth == 0:
                dirty = self._batch_dirty and self._criteria() != self._batch_before
                self._batch_dirty = False
                self._batch_before = None
                if dirty:
                    self._refilter(lambda: None)

    def _refilter(self, apply) -> None:
        """Run `apply()` (which changes a criterion) as one filter change. Qt 6.10
        deprecates invalidateFilter() for begin/endFilterChange() bracketing the change;
        the project supports PySide6 from 6.6, which has only the former. Inside `batch()`
        the criterion changes and the re-test waits."""
        if self._batch_depth:
            apply()
            self._batch_dirty = True
            return
        prev = self.refiltering
        self.refiltering = True
        try:
            if _HAS_FILTER_CHANGE:
                self.beginFilterChange()
                apply()
                self.endFilterChange()
            else:
                apply()
                self.invalidateFilter()
        finally:
            self.refiltering = prev

    def set_text(self, text: str) -> None:
        """Filter by Filter Expression `text`. Raises FilterError past its limits before
        anything changes; a text applied clears a refused one."""
        node = parse_filter(text)
        self._text_src, self.refused_text, self.refusal = str(text), "", ""
        self._refilter(lambda: setattr(self, "_text_match",
                                       None if node is None else compile_filter(node)))

    def refuse_text(self, text: str, reason: str) -> None:
        """Apply no text filter, and hold `text` as the refused expression, with `reason`,
        until a text is applied: a saved expression past the limits is shown and saved back
        as it was."""
        self.set_text("")
        self.refused_text, self.refusal = str(text), reason

    def filter_text(self) -> str:
        """The text filter as applied (the parsed form is what filters)."""
        return self._text_src

    def set_kinds(self, kinds, none: bool = False) -> None:
        """Show only these command kinds (empty set = all), or with `none`, no command."""
        def apply():
            self._kinds = set(kinds or ())
            self._kinds_none = bool(none)
        self._refilter(apply)

    def set_errors_only(self, on: bool) -> None:
        self._refilter(lambda: setattr(self, "_errors_only", bool(on)))

    def set_devices(self, devices) -> None:
        """Show only commands addressing any of these device numbers (empty = all)."""
        wanted = {int(d) for d in (devices or ())}
        self._refilter(lambda: setattr(self, "_devices", wanted))

    def set_groups(self, groups) -> None:
        """Show only commits in any of these commit groups (empty = all). Selecting
        groups hides non-commit commands, which have no group."""
        wanted = {int(g) for g in (groups or ())}
        self._refilter(lambda: setattr(self, "_groups", wanted))

    def describe_active(self) -> list:
        """Short labels for the currently-active filters (for the title indicator)."""
        bits = []
        if self._kinds_none:
            bits.append("Cmd: none")
        elif self._kinds:
            bits.append("Cmd: " + ", ".join(sorted(self._kinds)))
        if self._devices:
            bits.append("Dev " + ", ".join(str(d) for d in sorted(self._devices)))
        if self._groups:
            bits.append("Grp " + ", ".join(str(g) for g in sorted(self._groups)))
        if self._errors_only:
            bits.append("Errors")
        if self._text_match is not None:
            bits.append("expr")
        return bits

    def sort(self, column: int, order=Qt.AscendingOrder) -> None:
        """Sort by `column`, except an UNSORTABLE one, which leaves the sort unchanged."""
        src = self.sourceModel()
        if column >= 0 and hasattr(src, "delta_kind") and src.delta_kind(column) is not None:
            return
        super().sort(column, order)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        """The delta columns, from the row above as shown; every other cell is the model's.
        A delta cell's tooltip is the model's for the row when it has one (an error row's
        reason), else the column's help."""
        src = self.sourceModel()
        kind = src.delta_kind(index.column()) if hasattr(src, "delta_kind") else None
        if kind is None or role not in (Qt.DisplayRole, Qt.ToolTipRole):
            return super().data(index, role)
        if role == Qt.ToolTipRole:
            tip = super().data(index, role)
            if tip:
                return tip
        r = index.row()
        if r <= 0:
            return "" if role == Qt.DisplayRole else None
        if role == Qt.ToolTipRole:
            return ("Rows since the row above, as the table shows it (filtered and sorted)"
                    if kind == "rows" else
                    "µs since the row above, as the table shows it (filtered and sorted)")
        a = self.mapToSource(self.index(r - 1, 0)).row()
        b = self.mapToSource(self.index(r, 0)).row()
        if kind == "rows" and src.delta_link(a) != src.delta_link(b):
            return ""                       # rows of two Links are not on one count
        d = src.delta_value(b, kind) - src.delta_value(a, kind)
        return f"{int(d):,}" if kind == "rows" else f"{d:,.2f}"

    def filterAcceptsRow(self, row: int, parent: QModelIndex) -> bool:
        model = self.sourceModel()
        cmd = model.command_at(row)
        if cmd is None:
            return True
        if self._kinds_none or (self._kinds and cmd.get("command") not in self._kinds):
            return False
        if self._errors_only and not _row_is_error(cmd):
            return False
        if self._devices:
            dm = int(cmd.get("device_mask", 0))
            if not any(dm & (1 << d) for d in self._devices):
                return False
        if self._groups:
            if not cmd.get("is_commit"):
                return False
            gm = int(cmd.get("group_mask", 0))
            if not any(gm & (1 << g) for g in self._groups):
                return False
        if self._text_match is not None and not self._text_match(model.search_text(row)):
            return False
        return True


class AllLinksCommandModel(QAbstractTableModel):
    """Every Link's commands in one table, in GLOBAL time order, led by a Link column.

    Each cell is drawn by its own Link's CommandTableModel, so this view and the per-Link
    view cannot disagree. The one exception is Time, which shows GLOBAL time (the Link's
    offset applied): two Links' local times share no origin once an offset is set.

    `parts` is one (name, model, positions_ps, time_offset_ps) per Link. positions_ps are
    the row-aligned global times of each command's cursor position, which is also what
    rows are ordered by (ties keep Link order), so a cursor instant bisects to a row.
    """

    TIME_COLUMN = 1 + _COL["Time (µs)"]        # after the leading Link column

    def __init__(self, parts) -> None:
        super().__init__()
        self._names = [p[0] for p in parts]
        self._models = [p[1] for p in parts]
        self._offsets = [float(p[3]) for p in parts]
        pos = [np.asarray(p[2], dtype=np.float64) for p in parts]
        link = np.concatenate([np.full(len(a), i, dtype=np.int64)
                               for i, a in enumerate(pos)]) if pos else np.zeros(0, np.int64)
        row = np.concatenate([np.arange(len(a), dtype=np.int64)
                              for a in pos]) if pos else np.zeros(0, np.int64)
        ps = np.concatenate(pos) if pos else np.zeros(0)
        order = np.lexsort((row, link, ps))            # by time, then Link, then row
        self._link = link[order]
        self._row = row[order]
        self.positions_ps = ps[order]                  # ascending: bisect a cursor instant
        self._search_cache: dict = {}

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._row)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 1 + len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            if section == 0:
                return "Link"
            name = _COLUMNS[section - 1]
            return _WRAP_HEADERS.get(name, name)
        return None

    def link_at(self, row: int) -> int:
        return int(self._link[row])

    def source_row_at(self, row: int) -> int:
        """The row in its own Link's command model."""
        return int(self._row[row])

    def command_at(self, row: int) -> Optional[dict]:
        if not 0 <= row < len(self._row):
            return None
        return self._models[int(self._link[row])].command_at(int(self._row[row]))

    def search_text(self, row: int) -> str:
        s = self._search_cache.get(row)
        if s is None:
            li, r = int(self._link[row]), int(self._row[row])
            cmd = self._models[li].command_at(r)
            # The Time cell reads in global time here, so the filter matches that text.
            s = (f"{self._names[li].lower()} "
                 f"{self._models[li].haystack(cmd, f'{self._global_us(li, cmd):,.2f}')}")
            self._search_cache[row] = s
        return s

    def delta_kind(self, column: int) -> Optional[str]:
        return CommandTableModel.delta_kind(column - 1) if column > 0 else None

    def delta_value(self, row: int, kind: str) -> float:
        li, r = int(self._link[row]), int(self._row[row])
        if kind == "rows":
            return self._models[li].delta_value(r, "rows")
        return self._global_us(li, self._models[li].command_at(r))   # one shared time

    def delta_link(self, row: int) -> int:
        return int(self._link[row])

    def _global_us(self, li: int, cmd: dict) -> float:
        model = self._models[li]
        return (int(cmd.get("start_sample", 0)) / model._rate * 1e6
                + self._offsets[li] / 1e6)

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        li, r = int(self._link[index.row()]), int(self._row[index.row()])
        if index.column() == 0:
            if role == Qt.DisplayRole:
                return self._names[li]
            if role == SORT_ROLE:
                return li
            return None
        name = _COLUMNS[index.column() - 1]
        model = self._models[li]
        if name == "Time (µs)" and role in (Qt.DisplayRole, SORT_ROLE):
            us = self._global_us(li, model.command_at(r))
            return f"{us:,.2f}" if role == Qt.DisplayRole else us
        return model.data(model.index(r, index.column() - 1), role)
