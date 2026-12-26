"""Register-map view: per-device register tree with provenance colouring.

For the chosen device it shows SLC + every data-port block that has activity,
each register's current value (as-of the time cursor) and a field breakdown,
colour-coded by provenance: Cold Reset / Bus Write / Bus Read / CSV Import. An
optional CSV "expected config" overlay (Compare) shows the expected value of each register
the CSV names, in the CSV-Import colour, in place of its staged value; the row's tooltip
says what the register held without the overlay and where that came from (a bus write or
read, its reset value, a CSV import or a manual edit).
"""
from __future__ import annotations

import contextlib
import re
import weakref
from typing import Any, Dict, List

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QMenu,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QTreeWidgetItemIterator,
    QVBoxLayout,
    QWidget,
)

from ..model import DeviceRegisterFile, Provenance, RegisterMap
from ..model.registers import (
    BLOCK_SIZE,
    CDS_BASE,
    CURR_RANK_OFFSET,
    DP_BASE,
    DP_STRIDE,
    PHY1_BASE,
    PHY2_BASE,
    PHY3_BASE,
    SLC_BASE,
)
from . import plain
from .click_label import KeyToggle
from .theme import VizTheme, analyzer_stylesheet
from .view_state import saved_width

# The three selectable PHYs (the spec's "Properties Associated With PHY Number" table):
# block name, region base, and the short kind. The active one is set from the §5.1.2
# link-control decode (set_phy); PHY selection is NOT register-visible, so this is the
# only way the view knows it.
_PHYS = [("PHY1", PHY1_BASE, "FBCSE-slow"),
         ("PHY2", PHY2_BASE, "FBCSE-fast"),
         ("PHY3", PHY3_BASE, "DLV")]
_BLOCKS = [("SLC", SLC_BASE), ("CDS", CDS_BASE), ("DP", DP_BASE),
           *((name, base) for name, base, _kind in _PHYS)]


def _resolved(rmap: RegisterMap, block: str, base: int) -> list:
    """The registers of `block`, whose first address is `base`, that one of its addresses
    resolves to, in the map's order: a block's rows are one register per address, at most
    BLOCK_SIZE, however many registers the map lists at the same address."""
    held = {id(r.register) for a in range(base, base + BLOCK_SIZE)
            if (r := rmap.resolve(a)) is not None}
    return [spec for spec in rmap.blocks.get(block, []) if id(spec) in held]

# Provenance → value-column colour. Bus Read reuses the timeline's read colour so a
# read-revealed value reads the same across the analyzer.
_PROV_COLOR = {
    Provenance.DEFAULT: QColor(VizTheme.PROV_DEFAULT),
    Provenance.WRITTEN: QColor(VizTheme.PROV_WRITTEN),
    Provenance.READ:    QColor(VizTheme.SEM_READ),
    Provenance.CSV:     QColor(VizTheme.PROV_CSV),
    Provenance.UI:      QColor(VizTheme.PROV_UI),
}

# Legend labels for each provenance — what its colour means in the value column.
_PROV_LABEL = {
    Provenance.DEFAULT: "Cold Reset",
    Provenance.WRITTEN: "Bus Write",
    Provenance.READ:    "Bus Read",
    Provenance.CSV:     "CSV Import",
    Provenance.UI:      "Manual Edit",
}
# The legend's order, which is also its filter's.
_PROV_ORDER = (Provenance.DEFAULT, Provenance.WRITTEN, Provenance.READ, Provenance.CSV,
               Provenance.UI)
# Where a register row keeps its value's provenance (UserRole holds its edit key).
_PROV_ROLE = Qt.UserRole + 1
# Where a block keeps its id ("SLC", "CDS", "DP3", "PHY2", "PERIPH"): its title changes
# with the device and the PHY, its id does not, so its open state is kept by id.
_BLOCK_ROLE = Qt.UserRole + 2


def _underlying_text(dev_file: DeviceRegisterFile, abs_addr: int) -> str:
    """What the register held before an expected-config overlay, by its provenance: the bus
    is named as its source only for a value the bus wrote or read back."""
    value = f"0x{dev_file.value(abs_addr):02X}"
    return {Provenance.DEFAULT: f"never written on the bus (reset {value})",
            Provenance.WRITTEN: f"the bus wrote {value}",
            Provenance.READ: f"the bus read back {value}",
            Provenance.CSV: f"a config CSV import set {value}",
            Provenance.UI: f"a manual edit forced {value}"}[dev_file.provenance(abs_addr)]


def _is_reserved(name) -> bool:
    n = str(name).strip().lower()
    return n.startswith(("reserved", "rsv", "rsvd")) or "reserv" in n


def _register_byte(text: str):
    """`text` as a register value 0..0xFF, or None when it does not read as a whole number
    or is outside that range. Decimal digits read as decimal, leading zeros included; a 0x,
    0o or 0b prefix reads hex, octal or binary. Only ASCII digits read, with no `_`."""
    t = (text or "").strip()
    if not t.isascii() or "_" in t:
        return None
    try:
        val = int(t, 10) if t.lstrip("+-").isdigit() else int(t, 0)
    except ValueError:
        return None
    return val if 0 <= val <= 0xFF else None


def _field_value_max(field, current: int) -> int:
    """Highest value the user should be able to enter for `field`: the field's full
    range (2^width - 1) minus any TRAILING reserved values (so a 2-bit BitWidth whose
    value 3 is Reserved offers 0..2). The current value is always allowed, so a register
    that already holds a reserved value isn't silently rewritten."""
    top = (1 << (field.hi - field.lo + 1)) - 1
    while top > 0 and top in field.enum and _is_reserved(field.enum[top]):
        top -= 1
    return max(top, int(current))


def _field_tooltip(field, vmax: int) -> str:
    """The tooltip of a numeric field's editor. An excess-1 field stored whole counts its
    value + 1; one split over registers (a name ending in `[hi:lo]`) carries the flag on
    its least-significant part, and it is the whole assembled value that is stored + 1."""
    width = field.hi - field.lo + 1
    tip = f"bits [{field.hi}:{field.lo}], {width}-bit — enter 0..{vmax}"
    if field.excess1:
        if re.search(r"\[\d+:\d+\]$", field.name):
            tip += " · excess-1: the whole assembled value is stored + 1"
        else:
            tip += " · excess-1: actual count = value + 1"
    if field.enum:
        tip += " · named: " + ", ".join(f"{v}={field.enum[v]}" for v in sorted(field.enum))
    return tip


def _enum_covers(field) -> bool:
    """True when the field's enum names EVERY value in its range — a true enumerated
    field (edited via a dropdown). A partial enum (e.g. only a reserved marker) is not
    covered, so it's edited as a bounded number instead."""
    return bool(field.enum) and all(v in field.enum
                                    for v in range(1 << (field.hi - field.lo + 1)))


class _RegisterTree(QTreeWidget):
    """QTreeWidget that reports body right-clicks via a signal, from a contextMenuEvent
    override: an item view delivers context-menu events to its viewport, where the
    CustomContextMenu policy's signal does not reliably fire on macOS. The position is
    emitted in GLOBAL coordinates."""

    contextRequested = Signal(QPoint)   # global position of the right-click

    def contextMenuEvent(self, ev) -> None:  # noqa: N802 (Qt override)
        self.contextRequested.emit(ev.globalPos())
        ev.accept()


class RegisterView(QWidget):
    # Debug what-if: user double-clicked a register and set a byte (device, addr, value).
    registerEdited = Signal(int, int, int)
    overridesCleared = Signal()
    comparisonCleared = Signal()        # "Clear Compare": drop the CSV/expected overlay
    historyRequested = Signal(int, int, str)   # (device, address, label): right-click ▸ History…

    def __init__(self, rmap: RegisterMap) -> None:
        super().__init__()
        self.setStyleSheet(analyzer_stylesheet())
        self._rmap = rmap
        # Each block's rows, read once per map.
        self._shown = {name: _resolved(rmap, name, base) for name, base in _BLOCKS}
        self._files: Dict[int, DeviceRegisterFile] = {}
        self._peripheral_maps: Dict[int, Any] = {}   # device -> PeripheralRegisterMap
        self._peripheral_shown: Dict[int, list] = {}  # device -> its block's registers
        self._device_names: Dict[int, str] = {}          # device -> display name
        self._csv_expected: Dict[tuple, int] = {}  # (device, address) -> CSV expected value
        self._active_phy: str | None = None      # 'PHY1'|'PHY2'|'PHY3' from §5.1.2 decode
        # Widths by column title that set_column_widths (a workspace's) puts over
        # DEFAULT_WIDTHS. Empty: the columns take DEFAULT_WIDTHS. A rebuild keeps the
        # widths the columns have, a user's drag included.
        self._kept_widths: Dict[str, int] = {}
        # The value provenances whose rows are hidden (the legend's toggles), and while any
        # are, the blocks (by id) the user has open: those open when filtering began, with
        # the user's own opens and closes since, given back when every one is shown.
        self._prov_hidden: set = set()
        self._user_open: "set | None" = None
        self._arranging = False           # the view, not the user, is opening blocks

        self._device = QComboBox()
        self._chosen_device: "int | None" = None   # the user's pick, kept while it has no file
        self._bound_link: "weakref.ref | None" = None   # the Session the picks belong to
        self._device.currentIndexChanged.connect(self._on_device_changed)
        self._device.setMinimumWidth(165)     # ~50% wider than its default share of the row
        # Clear the CSV/expected comparison overlay (blue expected values in the map).
        self._clear_compare = QPushButton("Clear Compare")
        self._clear_compare.setToolTip("Remove the imported/expected config comparison overlay")
        self._clear_compare.clicked.connect(lambda: self.comparisonCleared.emit())
        # Debug: clear all manual (what-if) register edits.
        self._clear_edits = QPushButton("Clear Edits")
        self._clear_edits.setToolTip("Remove all manual register overrides (what-if debug)")
        self._clear_edits.clicked.connect(lambda: self.overridesCleared.emit())
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 6, 0)   # small right gap so the buttons clear the pane edge
        top.setSpacing(8)
        top.addWidget(self._device, 1)        # picker shrinks to make room for the two buttons
        top.addStretch(1)
        top.addWidget(self._clear_compare)
        top.addWidget(self._clear_edits)

        self._tree = _RegisterTree()
        self._tree.setColumnCount(4)
        self._tree.setHeaderLabels(["Register", "Addr", "Value", "Fields"])
        self._size_columns()
        self._tree.setAlternatingRowColors(True)
        self._tree.setIndentation(10)      # horizontal space is precious here (default ~20)
        from .copyable import enable_copy
        enable_copy(self._tree, multi=True)   # ⌘/Ctrl+C copies selected register rows (TSV)
        # Force a register's value (what-if debug) either by double-clicking its row
        # or from its right-click context menu, which _RegisterTree delivers.
        self._tree.itemDoubleClicked.connect(self._on_double_click)
        self._tree.itemExpanded.connect(lambda it: self._on_block_toggled(it, True))
        self._tree.itemCollapsed.connect(lambda it: self._on_block_toggled(it, False))
        self._tree.contextRequested.connect(self._on_context_menu)
        # The Fields column keeps its width (DEFAULT_WIDTHS, or the workspace's); a field
        # list wider than it is elided and shown in full in the cell's tooltip.
        self._tree.setTextElideMode(Qt.ElideRight)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._tree.header().setStretchLastSection(False)
        # Blank the scroll-area corner (where the H/V scrollbars meet) so it doesn't
        # draw a bordered/white square; the plain QWidget inherits FRAME_BG from the sheet.
        self._tree.setCornerWidget(QWidget())

        # Provenance colour key, so a coloured value is self-explanatory, and the filter: click
        # an entry (or Tab to it and press Space) to hide or show the registers whose value
        # came from it (turning Cold Reset off leaves the registers something has set).
        # Hidden entries grey out, and a filter that leaves nothing says so in words.
        legend = QHBoxLayout()
        legend.setContentsMargins(2, 0, 2, 2)
        legend.setSpacing(8)
        self._legend_labels: Dict[Provenance, KeyToggle] = {}
        for prov in _PROV_ORDER:
            key = KeyToggle(_PROV_LABEL[prov])
            key.toggled.connect(lambda on, p=prov: self._show_provenance(p, on))
            self._legend_labels[prov] = key
            legend.addWidget(key)
        legend.addStretch(1)
        self._empty_note = plain.label()
        self._empty_note.setAlignment(Qt.AlignCenter)
        self._empty_note.setWordWrap(True)
        self._empty_note.hide()
        self._update_legend()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.addLayout(top)
        lay.addLayout(legend)
        lay.addWidget(self._empty_note)
        lay.addWidget(self._tree)

        # Seed a default device (0) at construction so the pane shows the cold-reset
        # register map at app load — before any capture is decoded — instead of an
        # empty tree. _rebuild falls back to a default DeviceRegisterFile when no
        # decoded file exists, so this renders the spec's reset values.
        self.set_files({})

    def _update_legend(self) -> None:
        """Each colour-key entry checked and in its colour while its registers are shown,
        unchecked and greyed (swatch and name in the dim text colour) while they are hidden,
        its tooltip saying which. Rebuilt on retheme."""
        for prov, key in self._legend_labels.items():
            hidden = prov in self._prov_hidden
            key.blockSignals(True)
            key.setChecked(not hidden)
            key.blockSignals(False)
            key.set_colors(VizTheme.TEXT_DIM if hidden else _PROV_COLOR[prov].name(),
                           VizTheme.TEXT_DIM if hidden else VizTheme.TEXT)
            name = _PROV_LABEL[prov]
            key.setToolTip(plain.literal(
                f"{name}: {'hidden' if hidden else 'shown'}. Click, or press Space, "
                f"to {'show' if hidden else 'hide'} the registers whose value is from {name}."))
        self._empty_note.setStyleSheet(f"color: {VizTheme.TEXT_DIM}; padding: 8px;")

    # ---- the provenance filter ----
    def hidden_provenances(self) -> set:
        """The provenances whose registers are hidden."""
        return set(self._prov_hidden)

    def set_hidden_provenances(self, provs) -> None:
        """Hide the registers whose value is from any of `provs` (a restored view)."""
        self._set_hidden(set(provs or ()))

    def _show_provenance(self, prov: Provenance, shown: bool) -> None:
        self._set_hidden(self._prov_hidden - {prov} if shown else self._prov_hidden | {prov})

    def _set_hidden(self, hidden: set) -> None:
        """Filter by `hidden`. Starting or changing the filter opens every block left with
        rows to show; rebuilds while it is on keep the blocks as the user leaves them."""
        if hidden == self._prov_hidden:
            return
        if hidden and not self._prov_hidden:          # filtering starts: keep the user's
            self._user_open = self._open_blocks()
        self._prov_hidden = hidden
        self._update_legend()
        if not hidden and self._user_open is not None:
            mine, self._user_open = self._user_open, None
            self._open_only(mine)
        self._apply_filter(open_shown=bool(hidden))

    def expanded_blocks(self) -> set:
        """The ids of the blocks the user has open; while filtering, those the filter will
        give back, since it opens every block with a register to show."""
        if self._user_open is not None:
            return set(self._user_open)
        return self._open_blocks()

    def set_expanded_blocks(self, blocks) -> None:
        """Open exactly the blocks named in `blocks`, by id or by title (as a workspace
        saved them). An entry that is not text names no block."""
        wanted = {b for b in blocks if isinstance(b, str)}
        root = self._tree.invisibleRootItem()
        self._open_only({b.data(0, _BLOCK_ROLE) for b in map(root.child, range(root.childCount()))
                         if b.data(0, _BLOCK_ROLE) in wanted or b.text(0) in wanted})
        if self._user_open is not None:
            self._user_open = self._open_blocks()

    def _open_blocks(self) -> set:
        root = self._tree.invisibleRootItem()
        return {root.child(i).data(0, _BLOCK_ROLE) for i in range(root.childCount())
                if root.child(i).isExpanded()}

    def _open_only(self, opened) -> None:
        """Open the blocks whose ids are in `opened` and close the rest."""
        root = self._tree.invisibleRootItem()
        with self._arranged():
            for i in range(root.childCount()):
                block = root.child(i)
                block.setExpanded(block.data(0, _BLOCK_ROLE) in opened)

    @contextlib.contextmanager
    def _arranged(self):
        """Opens and closes made inside are the view's, not the user's."""
        was, self._arranging = self._arranging, True
        try:
            yield
        finally:
            self._arranging = was

    def _on_block_toggled(self, item: QTreeWidgetItem, opened: bool) -> None:
        """While filtering, a block the user opens or closes is theirs to keep after it."""
        if self._arranging or self._user_open is None or item.parent() is not None:
            return
        block = item.data(0, _BLOCK_ROLE)
        if opened:
            self._user_open.add(block)
        else:
            self._user_open.discard(block)

    def _apply_filter(self, open_shown: bool = False) -> None:
        """Hide each register row whose provenance is hidden, and each block left with
        none to show. `open_shown` opens each block with rows to show, so what a new filter
        leaves can be read without opening every block in turn; the Peripheral Registers
        block, which can hold hundreds, stays as it is."""
        root = self._tree.invisibleRootItem()
        hidden = self._prov_hidden
        total = 0
        with self._arranged():
            for i in range(root.childCount()):
                block = root.child(i)
                shown = 0
                for j in range(block.childCount()):
                    row = block.child(j)
                    off = row.data(0, _PROV_ROLE) in hidden
                    row.setHidden(off)
                    shown += not off
                block.setHidden(bool(hidden) and shown == 0)
                if open_shown and shown and block.data(0, _BLOCK_ROLE) != "PERIPH":
                    block.setExpanded(True)
                total += shown
        self._show_empty_note(bool(hidden) and total == 0 and root.childCount() > 0)

    def _show_empty_note(self, empty: bool) -> None:
        """Say in words why a filtered tree is empty, which the greyed keys alone do not."""
        if empty:
            shown = [_PROV_LABEL[p] for p in _PROV_ORDER if p not in self._prov_hidden]
            self._empty_note.setText(
                "Every category in the colour key is hidden: click one to show its registers."
                if not shown else
                f"No register's value is from {' or '.join(shown)} here.")
        self._empty_note.setVisible(empty)

    def retheme(self) -> None:
        """Re-apply the palette after a theme switch: refresh the provenance value
        colours, the item-view stylesheet and the colour-key legend, then rebuild
        the tree so each row's foreground picks up the new theme."""
        global _PROV_COLOR
        _PROV_COLOR = {
            Provenance.DEFAULT: QColor(VizTheme.PROV_DEFAULT),
            Provenance.WRITTEN: QColor(VizTheme.PROV_WRITTEN),
            Provenance.READ:    QColor(VizTheme.SEM_READ),
            Provenance.CSV:     QColor(VizTheme.PROV_CSV),
            Provenance.UI:      QColor(VizTheme.PROV_UI),
        }
        self.setStyleSheet(analyzer_stylesheet())
        self._update_legend()
        self._rebuild()

    def set_files(self, files: Dict[int, DeviceRegisterFile]) -> None:
        self._files = files
        self._rebuild_device_combo()
        self._rebuild()

    def _rebuild_device_combo(self) -> None:
        """Repopulate the device dropdown from the tracked files UNION the devices a
        compare CSV references, keeping the current selection when it survives. Shared
        by set_files and set_expected so a CSV-only device (compare against a device
        not configured at the cursor) shows up immediately, not only after a cursor
        move happens to call set_files."""
        cur = self._device.currentData()
        self._device.blockSignals(True)
        self._device.clear()
        devices = set(self._files) | {d for d, _ in self._csv_expected}
        if self._chosen_device is not None:
            devices.add(self._chosen_device)    # no file at this instant is not gone
        for d in sorted(devices) or [0]:
            self._device.addItem(self._device_label(d), d)
        idx = max(0, self._device.findData(cur))
        self._device.setCurrentIndex(idx)
        self._device.blockSignals(False)

    def choose_device(self, dev: int) -> None:
        """Select device `dev` as the user's pick, listing it even while it has no file
        at the cursor (the pick is kept until its file returns, as a dropdown choice is)."""
        self._chosen_device = int(dev)
        self._rebuild_device_combo()
        i = self._device.findData(self._chosen_device)
        if i != self._device.currentIndex():
            self._device.setCurrentIndex(i)     # its change handler rebuilds the tree
        else:
            self._rebuild()

    def _on_device_changed(self, _index: int) -> None:
        self._chosen_device = self._device.currentData()
        self._rebuild()

    def bind_link(self, session) -> None:
        """Note which Link's Session the registers show: a pick of a device belongs to one
        Link, so a different Session forgets it."""
        bound = self._bound_link() if self._bound_link is not None else None
        if bound is not session:
            self._chosen_device = None
            self._bound_link = weakref.ref(session)

    def set_peripheral_maps(self, maps: Dict[int, Any]) -> None:
        """Bind per-device vendor register maps (device -> PeripheralRegisterMap),
        rendered as a 'Peripheral Registers' block under their device: one row per address,
        the register `resolve` gives for it, in the map's order."""
        self._peripheral_maps = maps or {}
        self._peripheral_shown = {
            dev: [spec for spec in getattr(pmap, "registers", None) or []
                  if pmap.resolve(spec.abs_address) is spec]
            for dev, pmap in self._peripheral_maps.items()}
        self._rebuild()

    def set_device_names(self, names: Dict[int, str]) -> None:
        """Per-device display names, shown in the device dropdown."""
        self._device_names = names or {}
        for i in range(self._device.count()):
            self._device.setItemText(i, self._device_label(self._device.itemData(i)))

    def _device_label(self, dev: int) -> str:
        name = self._device_names.get(dev)
        return f"Device {dev} — {name}" if name else f"Device {dev}"

    def set_phy(self, phy_name: "str | None") -> None:
        """Mark which PHY (PHY1/2/3) the §5.1.2 link-control decode found active,
        so the register view highlights that block and greys the others. None when
        no bring-up was captured (then all three PHY blocks render neutrally). Unchanged,
        nothing is rebuilt: the cursor sets it on every move."""
        if phy_name == self._active_phy:
            return
        self._active_phy = phy_name
        self._rebuild()

    def _on_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        """Double-click an editable register row → the field editor when the register
        has decodable fields, else a raw-byte prompt."""
        if self._editable_fields(item):
            self._edit_fields(item)
        else:
            self._prompt_edit(item)

    def _on_context_menu(self, global_pos) -> None:
        """Right-click a register row → a context menu to edit fields / force the raw
        value / clear all manual edits. `global_pos` is the right-click in global
        coordinates (from _RegisterTree.contextMenuEvent); map it back to the viewport
        to find the row under the cursor."""
        item = self._tree.itemAt(self._tree.viewport().mapFromGlobal(global_pos))
        self._context_menu_for(item).exec(global_pos)

    def _context_menu_for(self, item: "QTreeWidgetItem | None") -> QMenu:
        """Build (but don't show) the register context menu for `item`: 'History…' (every
        bus access to it), 'Edit fields…' (when the register has fields), 'Force value…'
        (raw byte), and 'Clear all manual edits'. Split out from _on_context_menu so it's
        testable without popping a modal menu."""
        menu = QMenu(self._tree)
        key = item.data(0, Qt.UserRole) if item is not None else None
        editable = bool(key)
        # A rebuild while the menu is open deletes the row, so an action finds its row again
        # by its (device, address) key when chosen.
        act_history = QAction("History…", menu)
        act_history.setEnabled(editable)
        act_history.triggered.connect(lambda: self._request_history(self._row_for(key)))
        menu.addAction(act_history)
        menu.addSeparator()
        act_fields = QAction("Edit fields…", menu)
        act_fields.setEnabled(bool(self._editable_fields(item)))
        act_fields.triggered.connect(lambda: self._edit_fields(self._row_for(key)))
        menu.addAction(act_fields)
        act_force = QAction("Force value…", menu)
        act_force.setEnabled(editable)
        act_force.triggered.connect(lambda: self._prompt_edit(self._row_for(key)))
        menu.addAction(act_force)
        act_clear = QAction("Clear all manual edits", menu)
        act_clear.triggered.connect(lambda: self.overridesCleared.emit())
        menu.addAction(act_clear)
        return menu

    def _row_for(self, key) -> "QTreeWidgetItem | None":
        """The register row keyed (device, address) `key` in the tree, or None."""
        if not key:
            return None
        it = QTreeWidgetItemIterator(self._tree)
        while it.value():
            row = it.value()
            if tuple(row.data(0, Qt.UserRole) or ()) == tuple(key):
                return row
            it += 1
        return None

    def _request_history(self, item) -> None:
        key = item.data(0, Qt.UserRole) if item is not None else None
        if not key:
            return
        dev, addr = int(key[0]), int(key[1])
        spec_name = getattr(self._spec_for(dev, addr), "name", None)
        name = f" {spec_name}" if spec_name else ""
        res = self._rmap.resolve(addr)
        if name and res is not None and res.register.dual_ranked:
            name += f" ({res.rank})"
        self.historyRequested.emit(dev, addr, f"Device {dev} · 0x{addr:08X}{name}")

    def _spec_for(self, dev: int, addr: int):
        """The RegisterSpec at `addr` for `dev` — a SWI3S register, else this device's
        peripheral (vendor) register — or None."""
        res = self._rmap.resolve(addr)
        if res:
            return res.register
        pmap = self._peripheral_maps.get(dev)
        if pmap is not None:
            return pmap.resolve(addr)
        return None

    def _editable_fields(self, item: "QTreeWidgetItem | None"):
        """The non-reserved decodable fields of the register on `item`, if it's an
        editable row whose register has fields worth editing individually (more than
        one field, or one that doesn't span the whole byte). Else None."""
        key = item.data(0, Qt.UserRole) if item is not None else None
        if not key:
            return None
        spec = self._spec_for(int(key[0]), int(key[1]))
        if spec is None:
            return None
        fields = [f for f in spec.fields if not f.name.lower().startswith("reserved")]
        if not fields:
            return None
        if len(fields) == 1 and (fields[0].hi - fields[0].lo + 1) >= 8:
            return None            # a single full-byte field == the raw byte; no gain
        return fields

    @staticmethod
    def _compose_fields(current: int, field_values) -> int:
        """Compose a byte from `current` by overlaying (FieldSpec, raw_value) pairs
        into their bit positions. Values are masked to the field width."""
        out = int(current) & 0xFF
        for f, raw in field_values:
            width = f.hi - f.lo + 1
            raw = int(raw) & ((1 << width) - 1)
            out = (out & ~f.mask) | ((raw << f.lo) & f.mask)
        return out & 0xFF

    def _edit_fields(self, item: "QTreeWidgetItem | None") -> None:
        """Field-level what-if editor: one input per field (enum → dropdown, else a
        numeric raw-value box), prefilled from the current byte. On OK, composes the
        byte and emits registerEdited. Falls back to the raw-byte prompt if the
        register has no editable fields."""
        fields = self._editable_fields(item)
        if item is None or not fields:
            self._prompt_edit(item)
            return
        key = item.data(0, Qt.UserRole)
        dev, addr = int(key[0]), int(key[1])
        try:
            current = int(item.text(2), 0) & 0xFF
        except ValueError:
            current = 0
        spec = self._spec_for(dev, addr)
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Edit fields — {spec.name} @ 0x{addr:04X}")
        form = QFormLayout(dlg)
        editors = []                       # (FieldSpec, widget, kind)
        for f in fields:
            raw = f.extract(current)
            if _enum_covers(f):
                # Every value is named → a true enumerated field: pick from a dropdown.
                cb = QComboBox()
                for v in sorted(f.enum):
                    cb.addItem(f"{v} — {f.enum[v]}", v)
                cb.setCurrentIndex(max(0, cb.findData(raw)))
                editors.append((f, cb, "enum"))
                form.addRow(f.name, cb)
            else:
                # Numeric (or partial-enum, e.g. a reserved marker): a bounded spinbox
                # so every VALID value is enterable and reserved/out-of-range ones can't
                # be. Any named values are shown in the tooltip.
                sb = QSpinBox()
                vmax = _field_value_max(f, raw)
                sb.setRange(0, vmax)
                sb.setValue(min(raw, vmax))
                tip = _field_tooltip(f, vmax)
                sb.setToolTip(tip)
                editors.append((f, sb, "int"))
                form.addRow(f"{f.name}  [{f.hi}:{f.lo}]", sb)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        form.addRow(buttons)
        if dlg.exec() != QDialog.Accepted:
            return
        pairs = []
        for f, w, kind in editors:
            pairs.append((f, int(w.currentData()) if kind == "enum" else int(w.value())))
        self.registerEdited.emit(dev, addr, self._compose_fields(current, pairs))

    def _prompt_edit(self, item: "QTreeWidgetItem | None") -> None:
        """Prompt for a raw byte and emit a what-if override (device, address, value)
        for the given editable register row. No-op for a row that carries no key (a block
        header). A value that does not read as a whole number, or is outside the register's
        0..0xFF, is refused with a message naming that range and the prompt opens again
        with the text typed; nothing is emitted until a value reads or the prompt is
        cancelled. The row is read once, before the first prompt: a rebuild while a prompt
        is open deletes it."""
        key = item.data(0, Qt.UserRole) if item is not None else None
        if item is None or not key:
            return
        dev, addr = int(key[0]), int(key[1])
        name, text = item.text(0), item.text(2)
        while True:
            text, ok = QInputDialog.getText(
                self, "Manual register edit",
                f"{name}  @ 0x{addr:04X}\nForce value (decimal, or a 0x, 0o or 0b prefix):",
                text=text)
            if not ok:
                return
            val = _register_byte(text)
            if val is not None:
                break
            plain.warning(
                self, "Manual register edit",
                f"“{text.strip()}” does not read as a byte: use decimal (255) or a "
                f"0x (0xFF), 0o (0o377) or 0b (0b11111111) prefix; the register holds 0..255.")
        self.registerEdited.emit(dev, addr, val)

    def _effective(self, dev: int, addr: int, dev_file: DeviceRegisterFile):
        key = (dev, addr)
        if key in self._csv_expected:
            # Compare mode: the expected (CSV) config value, in the CSV-Import colour.
            return self._csv_expected[key], Provenance.CSV
        return dev_file.value(addr), dev_file.provenance(addr)

    # ---- compare: expected config from a CSV ----
    def set_expected(self, expected_writes) -> None:
        """Overlay an expected register config, given as (device, address, value) triples
        from a CSV: each register it names shows the expected value in the CSV-Import colour
        in place of its staged value, and its tooltip gives what the register held without
        the overlay and where that came from (a bus write or read, the reset value, a CSV
        import or a manual edit). The overlay persists across cursor moves until cleared."""
        self._csv_expected = {(int(d), int(a)): int(v) for d, a, v in expected_writes}
        self._rebuild_device_combo()          # a CSV-only device must appear in the picker
        self._rebuild()

    def clear_expected(self) -> None:
        self._csv_expected = {}
        self._rebuild_device_combo()          # drop any CSV-only device from the picker
        self._rebuild()

    def has_expected(self) -> bool:
        return bool(self._csv_expected)

    def _active_dps(self, dev: int, dev_file: DeviceRegisterFile) -> List[int]:
        addrs = {a for a, _ in dev_file.items()}
        addrs |= {a for (d, a) in self._csv_expected if d == dev}
        dps = {(a - DP_BASE) // DP_STRIDE
               for a in addrs if DP_BASE <= a < DP_BASE + DP_STRIDE * 32}
        return sorted(dps) or [0]

    def _make_row(self, parent: QTreeWidgetItem, name: str, spec, addr: int,
                  value: int, prov: Provenance, *, tip: str,
                  edit_key: "tuple | None" = None) -> QTreeWidgetItem:
        """One register row: name / 0xADDR / 0xVV / decoded fields, coloured by
        provenance. `edit_key` (device, address) marks the row as double-click
        editable for a what-if override. The Addr and Fields cells carry their full text as
        a tooltip, since their columns elide a long address, a range or a long list."""
        fields = ", ".join(f"{n}={f.value_label(v)}" for n, v, f in spec.decode(value)
                           if not n.lower().startswith("reserved"))
        # A spec spanning several addresses is a Reserved / ImpDef filler run, shown as the
        # one row the spec table shows. Give it its address RANGE and no value: the byte at
        # its first address is not the range's value, and claiming otherwise would hide a
        # stray write further into it. Such a write still decodes in the command table.
        span = getattr(spec, "span", 1)
        if span > 1:
            item = QTreeWidgetItem(parent, [name, f"0x{addr:04X}-0x{addr + span - 1:04X}",
                                            "", ""])
            for c in range(4):
                item.setForeground(c, QBrush(_PROV_COLOR[Provenance.DEFAULT]))
            item.setData(0, _PROV_ROLE, Provenance.DEFAULT)   # reset-coloured: Cold Reset
            item.setToolTip(0, f"{tip}; {span} bytes")
            item.setToolTip(1, item.text(1))
            return item
        item = QTreeWidgetItem(parent, [name, f"0x{addr:04X}", f"0x{value:02X}", fields])
        item.setToolTip(1, item.text(1))
        if fields:
            item.setToolTip(3, fields)                # the column elides a long list
        item.setData(0, _PROV_ROLE, prov)             # the legend's filter reads it
        brush = QBrush(_PROV_COLOR[prov])
        for c in range(4):
            item.setForeground(c, brush)
        if edit_key is not None:
            item.setData(0, Qt.UserRole, edit_key)     # (device, address) → editable
            tip += "  ·  right-click (or double-click) to edit fields / force a value"
        item.setToolTip(0, tip)
        return item

    def _add_register(self, parent: QTreeWidgetItem, block: str, spec, abs_addr: int,
                      dev: int, dev_file: DeviceRegisterFile) -> None:
        # Main row = the _NEXT (staged) value for dual-ranked registers, or the
        # single live value otherwise.
        value, prov = self._effective(dev, abs_addr, dev_file)
        name = f"{spec.name} (NEXT)" if spec.dual_ranked else spec.name
        tip = f"{block} {spec.name} — provenance: {prov.value}"
        if spec.dual_ranked:
            tip += "; staged _NEXT value (reaches _CURR on a matching Commit)"
        if (dev, abs_addr) in self._csv_expected:    # Compare overlay (expected config)
            tip += (f"; from the expected config CSV "
                    f"({_underlying_text(dev_file, abs_addr)})")
        # The main (NEXT / single) row is the double-click editable one; the override
        # targets its NEXT-base address, so a what-if edit here forces the _NEXT rank
        # only (edit the CURR peer below to force the committed value / the decode).
        self._make_row(parent, name, spec, abs_addr, value, prov, tip=tip,
                       edit_key=(dev, abs_addr))

        if not spec.dual_ranked:
            return
        # Committed _CURR copy: a PEER row (same level as _NEXT under the block), at
        # the _CURR alias address. The CSV-expected overlay applies only to the staged
        # _NEXT value, so _CURR comes straight from the device file's committed bank.
        # It's editable too, at its _CURR alias (edit_key = curr_addr): a what-if edit
        # here forces ONLY _CURR — the committed value the bus grid / audio decode read
        # (BuildConfig reads _CURR) — without disturbing the staged _NEXT.
        curr_delta = (spec.curr_offset - spec.offset
                      if spec.curr_offset is not None else CURR_RANK_OFFSET)
        curr_addr = abs_addr + curr_delta
        curr_val = dev_file.curr_value(abs_addr)
        curr_prov = dev_file.curr_provenance(abs_addr)
        self._make_row(parent, f"{spec.name} (CURR)", spec, curr_addr, curr_val, curr_prov,
                       tip=f"{block} {spec.name} — committed _CURR (live) value; "
                           f"provenance: {curr_prov.value}",
                       edit_key=(dev, curr_addr))

    def _rebuild(self) -> None:
        # Preserve which top-level blocks the user had expanded, so a cursor move
        # (which re-runs this on the as-of-cursor register files) doesn't collapse
        # the tree the user just opened. Blocks are matched by id, which a rebuild keeps.
        # A first build (no tree yet) opens the per-block defaults instead.
        root = self._tree.invisibleRootItem()
        prev_expanded = self._open_blocks() if root.childCount() else None
        # Bulk clear+repopulate a visible tree without a per-item relayout/repaint; this
        # runs on every settled cursor move while the Registers dock is visible.
        self._tree.setUpdatesEnabled(False)
        try:
            with self._arranged():
                self._rebuild_body(prev_expanded)
        finally:
            self._tree.setUpdatesEnabled(True)

    def _rebuild_body(self, prev_expanded) -> None:
        self._tree.clear()
        dev = self._device.currentData()
        if dev is None:
            return
        dev_file = self._files.get(dev) or DeviceRegisterFile(self._rmap, dev)

        slc = QTreeWidgetItem(self._tree, ["System & Link Control (SLC)", "", "", ""])
        slc.setData(0, _BLOCK_ROLE, "SLC")
        for spec in self._shown["SLC"]:
            self._add_register(slc, "SLC", spec, SLC_BASE + spec.offset, dev, dev_file)
        slc.setExpanded(True)

        # Control Data Stream Transport (CDS) registers (spec §15.2.1 region).
        cds_specs = self._shown["CDS"]
        if cds_specs:
            cds = QTreeWidgetItem(self._tree, ["Control Data Stream Transport (CDS)", "", "", ""])
            cds.setData(0, _BLOCK_ROLE, "CDS")
            for spec in cds_specs:
                self._add_register(cds, "CDS", spec, CDS_BASE + spec.offset, dev, dev_file)

        active = self._active_dps(dev, dev_file)
        for dp in active:
            base = DP_BASE + dp * DP_STRIDE
            node = QTreeWidgetItem(self._tree, [f"Data Port Registers — DP{dp}", "", "", ""])
            node.setData(0, _BLOCK_ROLE, f"DP{dp}")
            for spec in self._shown["DP"]:
                self._add_register(node, f"DP{dp}", spec, base + spec.offset, dev, dev_file)
            node.setExpanded(dp == active[0])

        # PHY1/2/3 electrical-control blocks. PHY selection is set by the Cold Start
        # LC sequence (§5.1.2), NOT by any register — so the active PHY (from the
        # link-control decode) is shown in bold and the others greyed, making "which PHY
        # is live" visible even though it's reg-invisible. Whether a PHY block is open is
        # the user's: a rebuild keeps the blocks as they were left.
        for name, base, kind in _PHYS:
            specs = self._shown[name]
            if not specs:
                continue
            active_phy = (self._active_phy == name)
            unknown = self._active_phy is None
            tag = " — ACTIVE" if active_phy else ("" if unknown else " — inactive")
            node = QTreeWidgetItem(self._tree, [f"{name} ({kind}){tag}", "", "", ""])
            node.setData(0, _BLOCK_ROLE, name)
            if active_phy:
                bold = QFont(); bold.setBold(True)
                node.setFont(0, bold)
            elif not unknown:
                node.setForeground(0, QBrush(QColor(VizTheme.AXIS)))   # greyed
            for spec in specs:
                self._add_register(node, name, spec, base + spec.offset, dev, dev_file)

        # Per-device peripheral (vendor) register map, in device-defined space.
        # Imported via the register-map assistant; decoded from the same writes.
        shown = self._peripheral_shown.get(dev)
        if shown:
            label = f"Peripheral Registers — {self._peripheral_maps[dev].name} ({len(shown)})"
            node = QTreeWidgetItem(self._tree, [label, "", "", ""])
            node.setData(0, _BLOCK_ROLE, "PERIPH")
            for spec in shown:
                self._add_register(node, "PERIPH", spec, spec.abs_address, dev, dev_file)
            node.setExpanded(False)            # large block — user expands

        # Re-apply the user's prior expansion (overrides the per-block defaults
        # above), so expansion survives a rebuild, a block closed by the user included.
        if prev_expanded is not None:
            self._open_only(prev_expanded)

        if self._prov_hidden:
            self._apply_filter()

    # The column widths in px, by column title: every column is named.
    DEFAULT_WIDTHS = {"Register": 258, "Addr": 63, "Value": 52, "Fields": 407}

    def _size_columns(self) -> None:
        """Give each column its DEFAULT_WIDTHS width, or the _kept_widths one where that
        names it."""
        widths = {**self.DEFAULT_WIDTHS, **self._kept_widths}
        for c, title in enumerate(self.column_titles()):
            self._tree.setColumnWidth(c, widths[title])

    def column_titles(self) -> List[str]:
        head = self._tree.headerItem()
        return [head.text(c) for c in range(self._tree.columnCount())]

    def column_widths(self) -> Dict[str, int]:
        """Each column's width, by column title."""
        return {t: int(self._tree.columnWidth(c)) for c, t in enumerate(self.column_titles())}

    def set_column_widths(self, widths) -> None:
        """Give the columns `widths` names ({column title: px}) those widths, kept over the
        default widths from now on; {} goes back to the default widths. A
        title that is not a column, or a width that is not a view_state.saved_width, is left
        out."""
        titles = set(self.column_titles())
        kept = {str(t): saved_width(w) for t, w in dict(widths or {}).items()}
        self._kept_widths = {t: w for t, w in kept.items() if t in titles and w is not None}
        self._size_columns()

    @property
    def device_count(self) -> int:
        return self._device.count()

    def current_device(self) -> "int | None":
        """The device number currently selected in the dropdown, or None."""
        return self._device.currentData()
