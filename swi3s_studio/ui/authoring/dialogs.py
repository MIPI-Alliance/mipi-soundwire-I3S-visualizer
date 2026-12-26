"""Per-data-port editing dialogs, in the SWI3S Visualizer's style: green-selected /
grey-unselected buttons, a rounded OK / Cancel row. `exec()` returns Accepted on OK; the
result is in the dialog's named attributes.

- DeviceSelectorDialog      — Manager (M) or device 0-11 (radio)
- ChannelSelectorDialog     — toggle channels 0-15 (Clear / All)
- GuardSelectorDialog       — guard Enable + Polarity 0 / 1
- FlowModeSelectorDialog    — Normal / Tx / Rx / Async + Flow Control Port params
- PortModeSelectorDialog    — Normal (Off) / Test0 (all 0) / Test1 (all 1)
- DisplayOptionsDialog      — Draw DataPort + Sample / Channel / Bit label fields
- GridLabelFieldsDialog     — a decoded port's grid label fields
- DataPortIdentityDialog    — a data port's number and name
- CdsGuardDialog            — per-source (Manager + Device 0-11) guard Enable + Polarity 0 / 1
- CdsTailDialog             — per-source (Manager + Device 0-11) Tail Width 0-2
- CdsDriveTypeDialog        — per-source drive type
- CdsEndDriveEarlyDialog    — per-source end drive early
- CdsSettingsDialog         — every CDS setting behind one entry point
"""
from __future__ import annotations

from typing import List

from PySide6.QtCore import QLocale, QSize, Qt
from PySide6.QtGui import QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...model.bus_config import (
    CDS_DRIVE_NORMAL,
    CDS_DRIVE_SPECIAL,
    CDS_EDE_FULL_UI,
    CDS_EDE_HALF_EARLY,
    MAX_DEVICE_NUMBER,
    Device,
    DeviceRef,
    Manager,
    device_label,
)
from .. import plain
from ..theme import VizTheme

_SELECTED = "#4CAF50"                     # green
_UNSELECTED = "#808080"                   # grey
# One selected colour for every selector, "Off" included: green means "this is the chosen
# option in this group", not "this feature is on". The label carries the value and the
# colour the selection; a whole-bus summary is TEXT (CDS Settings shows "off" /
# "all Normal" / "all Full" beside each per-source row).
_BTN_BASE = "border:none; border-radius:8px; font-weight:500;"
_SEL_CSS = f"background:{_SELECTED}; color:white; {_BTN_BASE}"
_UNSEL_CSS = f"background:{_UNSELECTED}; color:white; {_BTN_BASE}"


def plain_validator(v):
    """`v` reading plain digits and a '.' decimal point in every locale, with no group
    separator: an entry's text is then always something `int()` / `float()` read."""
    loc = QLocale.c()
    loc.setNumberOptions(QLocale.RejectGroupSeparator)
    v.setLocale(loc)
    return v


class _ElidingLabel(QLabel):
    """A label that shortens its own text to fit, keeping the whole of it in the tooltip.

    For the per-source summaries, whose length is UNBOUNDED ("Manager tail 3; 12 devices
    tail 3" already needs more room than the dialog has). The summary neither widens the
    window nor truncates silently: the ellipsis says there is more, the tooltip has it, and
    the dialog behind the button has the detail.
    """

    def __init__(self, text: str = "") -> None:
        super().__init__()
        self._full = text
        self.setMinimumWidth(40)      # never collapse to nothing under layout pressure

    def setText(self, text: str) -> None:      # noqa: N802 (Qt signature)
        self._full = text
        self.setToolTip(text)
        self._apply_elide()

    def full_text(self) -> str:
        """The unelided string — what a test should assert on, not the displayed text."""
        return self._full

    def sizeHint(self):                        # noqa: N802 (Qt signature)
        """The MINIMUM, not the full text — a label that elides must not ask for room.

        QLabel's sizeHint is its whole string; inherited, it would make the summary drive the
        window's width with the values shown, and the dialog could not size itself to its
        FIXED content (the labels and buttons).
        """
        return QSize(self.minimumWidth(), super().sizeHint().height())

    def minimumSizeHint(self):                 # noqa: N802 (Qt signature)
        """The same, and BOTH are needed.

        A layout takes the larger of an item's sizeHint and its minimumSizeHint, and QLabel
        derives the minimum from its text too.
        """
        return QSize(self.minimumWidth(), super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:      # noqa: N802 (Qt signature)
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self) -> None:
        super().setText(self.fontMetrics().elidedText(
            self._full, Qt.ElideRight, max(0, self.width() - 2)))


def _action_btn(text: str) -> QPushButton:
    """A rounded push button for an action ("Per source…"), as opposed to `_toggle_btn`'s
    pick-one-of-N, styled to match the rounded toggles and OK/Cancel."""
    b = QPushButton(text)
    b.setFixedHeight(28)
    b.setStyleSheet(
        "QPushButton { border:none; border-radius:8px; padding:4px 12px;"
        " background:#6b6b6b; color:white; }"
        "QPushButton:hover { background:#7a7a7a; }")
    return b


def _toggle_btn(text: str) -> QPushButton:
    b = QPushButton(text)
    b.setFixedHeight(30)
    b.setStyleSheet(_UNSEL_CSS)          # rounded look even before a _refresh selects it
    return b


def _fit_title(dlg: QDialog) -> None:
    """Widen `dlg` so its window TITLE isn't truncated ('CDS Guard Sel…'). The title
    bar also holds the macOS traffic-light buttons, so allow for those plus margins on
    top of the measured title width. Only raises the minimum; never shrinks content."""
    fm = dlg.fontMetrics()
    dlg.setMinimumWidth(fm.horizontalAdvance(dlg.windowTitle()) + 150)


class _OkCancel(QDialogButtonBox):
    def __init__(self, dlg: QDialog) -> None:
        super().__init__(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.accepted.connect(dlg.accept)
        self.rejected.connect(dlg.reject)
        # Rounded buttons; the default (OK) gets the accent blue, like the original.
        self.setStyleSheet(
            "QPushButton { border:none; border-radius:8px; padding:6px 18px;"
            " background:#6b6b6b; color:white; }"
            "QPushButton:default { background:#2f6fd8; }"
            "QPushButton:hover { background:#7a7a7a; }"
            "QPushButton:default:hover { background:#3a7ee6; }")


class DeviceSelectorDialog(QDialog):
    """Pick the Manager or Device 0..MAX_DEVICE_NUMBER for a data port. `device` is the
    selection; a port whose device names no device on the bus opens with no button selected
    and keeps that device unless one is picked."""

    def __init__(self, parent, initial_device: DeviceRef = Device(0),
                 dp_index: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"DP{dp_index} Device Selection")
        self.device: DeviceRef = initial_device
        self._btns: dict[DeviceRef, QPushButton] = {}

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Select Device:"))
        grid = QGridLayout()
        order: List[DeviceRef] = [Manager()]
        order += [Device(i) for i in range(MAX_DEVICE_NUMBER + 1)]
        for ref in order:
            b = _toggle_btn(str(ref.number) if isinstance(ref, Device) else "M")
            b.setFixedWidth(38)
            b.clicked.connect(lambda _c=False, d=ref: self._select(d))
            self._btns[ref] = b
        # Row 0: M + 0..6 ; Row 1: 7..11
        for k, ref in enumerate(order):
            grid.addWidget(self._btns[ref], k // 8, k % 8)
        root.addLayout(grid)
        self._sel_label = plain.label()
        root.addWidget(self._sel_label)
        root.addWidget(_OkCancel(self))
        self._select(initial_device)

    def _select(self, d: DeviceRef) -> None:
        self.device = d
        for n, b in self._btns.items():
            b.setStyleSheet(_SEL_CSS if n == d else _UNSEL_CSS)
        self._sel_label.setText(f"Selected: {device_label(d)}" if d in self._btns
                                else f"Selected: {device_label(d)} (names no device)")


class ChannelSelectorDialog(QDialog):
    def __init__(self, parent, initial_bitmask: int = 0, dp_index: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"DP{dp_index} Channel Selection")
        self.result_mask = initial_bitmask
        self._btns: List[QPushButton] = []
        self._state = [bool(initial_bitmask & (1 << i)) for i in range(16)]

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Channels 0-15:"))
        row = QHBoxLayout()
        for i in range(16):
            b = _toggle_btn(str(i)); b.setFixedWidth(28)
            b.clicked.connect(lambda _c=False, idx=i: self._toggle(idx))
            self._btns.append(b)
            row.addWidget(b)
        root.addLayout(row)
        self._count = plain.label()
        root.addWidget(self._count)
        actions = QHBoxLayout()
        clear = QPushButton("Clear"); clear.clicked.connect(self._clear)
        allb = QPushButton("All"); allb.clicked.connect(self._all)
        actions.addWidget(clear); actions.addWidget(allb)
        root.addLayout(actions)
        root.addWidget(_OkCancel(self))
        self._refresh()

    def _toggle(self, i: int) -> None:
        self._state[i] = not self._state[i]; self._refresh()

    def _clear(self) -> None:
        self._state = [False] * 16; self._refresh()

    def _all(self) -> None:
        self._state = [True] * 16; self._refresh()

    def _refresh(self) -> None:
        for i, b in enumerate(self._btns):
            b.setStyleSheet(_SEL_CSS if self._state[i] else _UNSEL_CSS)
        self._count.setText(f"Enabled: {sum(self._state)} channels")

    def accept(self) -> None:
        self.result_mask = sum((1 << i) for i, on in enumerate(self._state) if on)
        super().accept()


def _left_checkbox(checked: bool) -> QCheckBox:
    """A text-less checkbox whose indicator sits at the left edge of its cell, for a value
    column of left-packed controls (the panel's stylesheet centres the indicator)."""
    cb = QCheckBox()
    cb.setChecked(bool(checked))
    cb.setStyleSheet("QCheckBox::indicator { subcontrol-position: left center; }")
    return cb


def _polarity_strip(on_pick, store: dict) -> QWidget:
    """The guard Polarity choice: toggles 0 and 1, registered in `store` by value."""
    return _toggle_strip(range(2), str, on_pick, store, 34)


class GuardSelectorDialog(QDialog):
    """A data port's guard: an Enable checkbox and a Polarity choice (0 / 1), the
    GuardEnable_REG and GuardPolarity_REG fields. The polarity stays editable, and is kept,
    with Enable off. `guard_enabled` and `guard_polarity` change only on OK."""

    def __init__(self, parent, guard_enabled: bool = False, guard_polarity: int = 0,
                 dp_index: int = 0, title: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title or f"DP{dp_index} Guard Selection")
        self.guard_enabled = bool(guard_enabled)
        self.guard_polarity = 1 if guard_polarity else 0
        self._pol = self.guard_polarity

        root = QVBoxLayout(self)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        for row, text in enumerate(("Enable", "Polarity")):
            lab = plain.label(text)
            lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(lab, row, 0)
        root.addWidget(QLabel("Select Guard:"))
        self._enable = _left_checkbox(self.guard_enabled)
        grid.addWidget(self._enable, 0, 1, alignment=Qt.AlignLeft)
        self._pol_btns: dict = {}
        grid.addWidget(_polarity_strip(self._pick, self._pol_btns), 1, 1)
        root.addLayout(grid)
        root.addWidget(_OkCancel(self))
        self._refresh()
        _fit_title(self)

    def _pick(self, polarity: int) -> None:
        self._pol = int(polarity)
        self._refresh()

    def _refresh(self) -> None:
        for value, b in self._pol_btns.items():
            b.setStyleSheet(_SEL_CSS if value == self._pol else _UNSEL_CSS)

    def accept(self) -> None:
        self.guard_enabled = self._enable.isChecked()
        self.guard_polarity = self._pol
        super().accept()


class FlowModeSelectorDialog(QDialog):
    _MODES = [(0, "Normal"), (1, "Tx Synchronous"), (2, "Rx Synchronous"),
              (3, "Asynchronous")]

    def __init__(self, parent, flow_mode: int = 0, dp_index: int = 0,
                 fcp_h_start: int = 4, fcp_bit_width: int = 0, fcp_tail_width: int = 0,
                 fcp_offset: int = 0, fcp_guard_enable: bool = False,
                 fcp_guard_polarity: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"DP{dp_index} Flow Control")
        self.flow_mode = flow_mode
        self.fcp_h_start = fcp_h_start
        self.fcp_bit_width = fcp_bit_width
        self.fcp_tail_width = fcp_tail_width
        self.fcp_offset = fcp_offset
        self.fcp_guard_enable = fcp_guard_enable
        self.fcp_guard_polarity = fcp_guard_polarity

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Flow Control Mode"))
        grid = QGridLayout()
        self._mode_btns: dict[int, QPushButton] = {}
        for i, (m, text) in enumerate(self._MODES):
            b = _toggle_btn(text); b.setFixedWidth(150)   # fit "Tx Synchronous" etc.
            b.clicked.connect(lambda _c=False, mm=m: self._select(mm))
            self._mode_btns[m] = b
            grid.addWidget(b, i // 2, i % 2)
        root.addLayout(grid)

        self._fcp_box = QGroupBox("Flow Control Port Parameters")
        form = QFormLayout(self._fcp_box)
        self._hs = self._int_entry(0, 31, fcp_h_start)
        self._bw = self._int_entry(0, 2, fcp_bit_width)
        self._tw = self._int_entry(0, 2, fcp_tail_width)
        self._off = self._int_entry(0, 4095, fcp_offset)
        self._ge = _left_checkbox(fcp_guard_enable)
        self._gpol = 1 if fcp_guard_polarity else 0
        self._gp: dict = {}
        gp_strip = _polarity_strip(self._pick_polarity, self._gp)
        form.addRow("Horizontal Start (0-31)", self._hs)
        form.addRow("Bit Width (0-2)", self._bw)
        form.addRow("Tail Width (0-2)", self._tw)
        form.addRow("Offset (0-4095)", self._off)
        form.addRow("Guard Enable", self._ge)
        form.addRow("Guard Polarity", gp_strip)
        root.addWidget(self._fcp_box)
        root.addWidget(_OkCancel(self))
        self._select(flow_mode)
        self._pick_polarity(self._gpol)
        _fit_title(self)

    @staticmethod
    def _int_entry(lo: int, hi: int, val: int) -> QLineEdit:
        e = QLineEdit(str(val)); e.setFixedWidth(56); e.setAlignment(Qt.AlignCenter)
        e.setValidator(plain_validator(QIntValidator(lo, hi)))
        e.textChanged.connect(lambda _t, w=e: w.setStyleSheet(""))
        return e

    def _select(self, m: int) -> None:
        self.flow_mode = m
        for mm, b in self._mode_btns.items():
            b.setStyleSheet(_SEL_CSS if mm == m else _UNSEL_CSS)
        # FCP params apply only to Rx (2) and Async (3).
        self._fcp_box.setEnabled(m in (2, 3))

    def _pick_polarity(self, polarity: int) -> None:
        """The FCP guard polarity, independent of Guard Enable."""
        self._gpol = int(polarity)
        for value, b in self._gp.items():
            b.setStyleSheet(_SEL_CSS if value == self._gpol else _UNSEL_CSS)

    def accept(self) -> None:
        """Commit the entries; an empty entry is 0. An entry outside its range keeps the
        dialog open with the entry marked, while the parameters apply (Rx or Async), and is
        left uncommitted otherwise."""
        entries = (self._hs, self._bw, self._tw, self._off)
        values = {}
        for e in entries:
            if not e.text():
                values[e] = 0
            elif e.hasAcceptableInput():
                values[e] = int(e.text())
        bad = [e for e in entries if e not in values]
        if bad and self._fcp_box.isEnabled():
            for e in bad:
                e.setStyleSheet(f"border: 1px solid {VizTheme.SEM_ERROR};")
            bad[0].setFocus()
            return
        self.fcp_h_start = values.get(self._hs, self.fcp_h_start)
        self.fcp_bit_width = values.get(self._bw, self.fcp_bit_width)
        self.fcp_tail_width = values.get(self._tw, self.fcp_tail_width)
        self.fcp_offset = values.get(self._off, self.fcp_offset)
        self.fcp_guard_enable = self._ge.isChecked()
        self.fcp_guard_polarity = self._gpol
        super().accept()


class PortModeSelectorDialog(QDialog):
    _MODES = [(0, "Normal (Off)"), (2, "Test0 (0s)"), (3, "Test1 (1s)")]

    def __init__(self, parent, port_mode: int = 0, dp_index: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"DP{dp_index} Port Test Mode")
        self.port_mode = port_mode if port_mode != 1 else 0
        self._btns: dict[int, QPushButton] = {}

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Port Test Mode"))
        row = QHBoxLayout()
        for m, text in self._MODES:
            b = _toggle_btn(text); b.setFixedWidth(110)
            b.clicked.connect(lambda _c=False, mm=m: self._select(mm))
            self._btns[m] = b
            row.addWidget(b)
        root.addLayout(row)
        root.addWidget(_OkCancel(self))
        self._select(self.port_mode)
        _fit_title(self)

    def _select(self, m: int) -> None:
        self.port_mode = m
        for mm, b in self._btns.items():
            b.setStyleSheet(_SEL_CSS if mm == m else _UNSEL_CSS)


class DisplayOptionsDialog(QDialog):
    SAMPLE, CHANNEL, BIT = 1, 2, 4

    def __init__(self, parent, enabled: bool = False, display_fields: int = 6,
                 dp_index: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"DP{dp_index} Display Options")
        self.enabled = enabled
        self.display_fields = display_fields

        root = QVBoxLayout(self)
        self._draw = QCheckBox("Draw DataPort"); self._draw.setChecked(enabled)
        root.addWidget(self._draw)
        root.addWidget(QLabel("Show Fields:"))
        row = QHBoxLayout()
        self._s = _toggle_btn("Sample (s)"); self._s.clicked.connect(lambda: self._toggle(self.SAMPLE))
        self._c = _toggle_btn("Channel (c)"); self._c.clicked.connect(lambda: self._toggle(self.CHANNEL))
        self._b = _toggle_btn("Bit (b)"); self._b.clicked.connect(lambda: self._toggle(self.BIT))
        for w in (self._s, self._c, self._b):
            row.addWidget(w)
        root.addLayout(row)
        self._preview = plain.label()
        root.addWidget(self._preview)
        root.addWidget(_OkCancel(self))
        self._refresh()

    def _toggle(self, bit: int) -> None:
        self.display_fields ^= bit
        self._refresh()

    def _refresh(self) -> None:
        self._s.setStyleSheet(_SEL_CSS if self.display_fields & self.SAMPLE else _UNSEL_CSS)
        self._c.setStyleSheet(_SEL_CSS if self.display_fields & self.CHANNEL else _UNSEL_CSS)
        self._b.setStyleSheet(_SEL_CSS if self.display_fields & self.BIT else _UNSEL_CSS)
        parts = []
        if self.display_fields & self.SAMPLE: parts.append("S0")
        if self.display_fields & self.CHANNEL: parts.append("C0")
        if self.display_fields & self.BIT: parts.append("B0")
        self._preview.setText(f"Preview: {''.join(parts) or '(no label)'}")

    def accept(self) -> None:
        self.enabled = self._draw.isChecked()
        super().accept()


class GridLabelFieldsDialog(QDialog):
    """Pick which fields a decoded Bus Grid cell's label shows, for ONE data port.

    The Analyzer sibling of DisplayOptionsDialog: same Sample/Channel/Bit toggles
    and the same flag values, minus "Draw DataPort" — a decoded port is drawn
    because it's on the wire, not because a config says to. Opened by clicking the
    port's swatch in the grid's colour key.

    The preview shows the port's ACTUAL first cell where the caller can supply one,
    so "S0C0B15" is the real label rather than a generic sample.
    """
    SAMPLE, CHANNEL, BIT = 1, 2, 4

    def __init__(self, parent, title: str, fields: int = 6,
                 sample: int = 0, channel: int = 0, bit: int = 0,
                 apply_all: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.fields = int(fields) & 7
        self.apply_to_all = False
        self._vals = (int(sample), int(channel), int(bit))

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Show Fields:"))
        row = QHBoxLayout()
        self._s = _toggle_btn("Sample (s)")
        self._s.clicked.connect(lambda: self._toggle(self.SAMPLE))
        self._c = _toggle_btn("Channel (c)")
        self._c.clicked.connect(lambda: self._toggle(self.CHANNEL))
        self._b = _toggle_btn("Bit (b)")
        self._b.clicked.connect(lambda: self._toggle(self.BIT))
        for w in (self._s, self._c, self._b):
            row.addWidget(w)
        root.addLayout(row)
        self._preview = plain.label()
        root.addWidget(self._preview)
        self._all = None
        if apply_all:
            self._all = QCheckBox("Apply to every data port")
            root.addWidget(self._all)
        root.addWidget(_OkCancel(self))
        self._refresh()

    def _toggle(self, bit: int) -> None:
        self.fields ^= bit
        self._refresh()

    def _refresh(self) -> None:
        self._s.setStyleSheet(_SEL_CSS if self.fields & self.SAMPLE else _UNSEL_CSS)
        self._c.setStyleSheet(_SEL_CSS if self.fields & self.CHANNEL else _UNSEL_CSS)
        self._b.setStyleSheet(_SEL_CSS if self.fields & self.BIT else _UNSEL_CSS)
        smp, ch, bit = self._vals
        parts = []
        if self.fields & self.SAMPLE:
            parts.append(f"S{smp}")
        if self.fields & self.CHANNEL:
            parts.append(f"C{ch}")
        if self.fields & self.BIT:
            parts.append(f"B{bit}")
        self._preview.setText(f"Preview: {''.join(parts) or '(no label)'}")

    def accept(self) -> None:
        self.apply_to_all = bool(self._all and self._all.isChecked())
        super().accept()


class DataPortIdentityDialog(QDialog):
    """Edit a data port's logical number (0-31) and display name. Opened from the
    DP name chip in the authoring table. The (device, number) uniqueness rule is
    enforced by the caller (a device may not reuse a number; the same number is
    fine across devices). A number outside 0-31 opens clamped into the spin box and is
    kept as it was unless the spin box is changed; a name left as it opened is kept too."""

    def __init__(self, parent, dp_number: int = 0, name: str = "",
                 dp_index: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle("Data Port Number & Name")
        self.dp_number = dp_number
        self.name = name

        root = QVBoxLayout(self)
        form = QFormLayout()
        self._num = QSpinBox()
        self._num.setRange(0, 31)
        self._num.setValue(max(0, min(31, dp_number)))
        form.addRow("Data port number (0-31):", self._num)
        # Show the resolved default name (e.g. "DP0") as normal editable text rather
        # than a greyed-out placeholder, so the field always reads as a real value.
        self._name = QLineEdit(name or f"DP{dp_number}")
        form.addRow("Name:", self._name)
        root.addLayout(form)
        root.addWidget(_OkCancel(self))
        self._opened = (self._num.value(), self._name.text().strip())

    def accept(self) -> None:
        if self._num.value() != self._opened[0]:
            self.dp_number = self._num.value()
        name = self._name.text().strip()
        if name != self._opened[1]:              # a name left as it opened is kept
            # If left at the resolved default ("DP{number}"), store empty so the name
            # keeps auto-following the number rather than pinning a literal default.
            self.name = "" if name == f"DP{self.dp_number}" else name
        super().accept()


# Source labels shared by the two per-source CDS dialogs below: index 0 = Manager,
# index i = Device (i-1), matching BusConfig's per-source CDS lists.
_CDS_SOURCE_LABELS = ["Manager"] + [f"Device {i}" for i in range(12)]


class _CdsPerSourceDialog(QDialog):
    """One pick-one-of-N row per CDS source (Manager + Device 0-11).

    The shared base of the per-source guard, tail width, drive type and end-drive-early
    dialogs: thirteen rows of toggles, differing only in the option list. An "All sources"
    strip at the top sets every row at once; the per-row grid is for the exceptions.

    Subclasses declare `TITLE`, `PROMPT`, `OPTIONS` ((value, label) pairs) and `BTN_W`;
    the accepted result is `self.values`.
    """

    TITLE = ""
    PROMPT = ""
    OPTIONS: tuple = ()
    BTN_W = 76
    # Optional per-value tooltip, for a field whose LABEL deliberately omits the detail
    # (see CdsEndDriveEarlyDialog, whose values name a behaviour and not a duration).
    TOOLTIPS: dict = {}

    def __init__(self, parent, values: List[int]) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.TITLE)
        self.values = list(values)
        self._rows: List[dict] = []

        root = QVBoxLayout(self)
        root.addWidget(plain.label(self.PROMPT))

        # One grid, no scroll area: thirteen rows at ~34 px is a ~560 px dialog, and the
        # "All sources" strip shares the rows' columns.
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        # "All sources" first, for the common uniform config. Action buttons, not toggles:
        # each sets every row to its value and none stays selected.
        all_lab = QLabel("All sources")
        all_lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(all_lab, 0, 0)
        every_label = [all_lab]
        every_btn = []
        for col, (value, text) in enumerate(self.OPTIONS, start=1):
            b = _action_btn(text)
            b.setToolTip(self.TOOLTIPS.get(value, ""))
            b.clicked.connect(lambda _c=False, v=value: self._set_all(v))
            grid.addWidget(b, 0, col)
            every_btn.append(b)
        grid.addWidget(_hline(), 1, 0, 1, len(self.OPTIONS) + 1)

        for i, label in enumerate(_CDS_SOURCE_LABELS):
            lab = plain.label(label)
            lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(lab, i + 2, 0)
            every_label.append(lab)
            btns = {}
            for col, (value, text) in enumerate(self.OPTIONS, start=1):
                b = _toggle_btn(text)
                b.setToolTip(self.TOOLTIPS.get(value, ""))
                b.clicked.connect(lambda _c=False, r=i, v=value: self._pick(r, v))
                grid.addWidget(b, i + 2, col)
                btns[value] = b
                every_btn.append(b)
            self._rows.append(btns)

        root.addLayout(grid)
        root.addStretch(1)
        root.addWidget(_OkCancel(self))
        self._refresh()
        self.adjustSize()
        _fit_uniform(every_btn, self.BTN_W)
        # The label column is sized from the labels it holds ("All sources" is wider than
        # "Device 11"), since widening the buttons hands the spare width to their columns.
        grid.setColumnMinimumWidth(0, max(lab.sizeHint().width() for lab in every_label))
        self.setFixedWidth(max(self.sizeHint().width(), _title_width(self)))

    def _pick(self, row: int, value: int) -> None:
        self.values[row] = value
        self._refresh()

    def _set_all(self, value: int) -> None:
        self.values = [value] * len(self.values)
        self._refresh()

    def _refresh(self) -> None:
        for row, btns in enumerate(self._rows):
            current = self.values[row]
            for value, b in btns.items():
                b.setStyleSheet(_SEL_CSS if value == current else _UNSEL_CSS)


class CdsGuardDialog(QDialog):
    """Per-source CDS guard: for the Manager and each of devices 0-11, an Enable checkbox
    and a Polarity choice (0 / 1), the source's CDS_GuardEnable and CDS_GuardPolarity
    register fields. The CDS is time-multiplexed, so each source drives its own guard
    without a bus clash. A polarity stays editable, and is kept, with its Enable off.

    An "All sources" row sets every Enable (its On / Off buttons) or every Polarity (its
    0 / 1 buttons) at once. `enable` and `polarity` change only on OK."""

    TITLE = "CDS Guard Selection"
    PROMPT = "Select Guard per source:"
    BTN_W = 34

    def __init__(self, parent, enable: List[bool], polarity: List[int]) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.TITLE)
        self.enable = [bool(e) for e in enable]
        self.polarity = [1 if p else 0 for p in polarity]
        self._pol = list(self.polarity)
        self._checks: List[QCheckBox] = []
        self._rows: List[dict] = []

        root = QVBoxLayout(self)
        root.addWidget(plain.label(self.PROMPT))
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        for col, text in ((1, "Enable"), (2, "Polarity")):
            head = plain.label(text)
            head.setStyleSheet(f"color:{VizTheme.TEXT_DIM};")
            grid.addWidget(head, 0, col, 1, 1 if col == 1 else 2, alignment=Qt.AlignLeft)

        all_lab = QLabel("All sources")
        all_lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(all_lab, 1, 0)
        every_label = [all_lab]
        all_enable = QHBoxLayout()
        all_enable.setContentsMargins(0, 0, 0, 0)
        all_enable.setSpacing(4)
        self._all_on_off = {}
        for on, text in ((True, "On"), (False, "Off")):
            b = _action_btn(text)
            b.setToolTip(f"{'Enable' if on else 'Disable'} every source's guard")
            b.clicked.connect(lambda _c=False, v=on: self._enable_all(v))
            all_enable.addWidget(b)
            self._all_on_off[on] = b
        all_enable.addStretch(1)
        host = QWidget()
        host.setLayout(all_enable)
        grid.addWidget(host, 1, 1)
        every_btn = []
        for value in (0, 1):
            b = _action_btn(str(value))
            b.setToolTip(f"Polarity {value} for every source")
            b.clicked.connect(lambda _c=False, v=value: self._set_all_polarity(v))
            grid.addWidget(b, 1, 2 + value)
            every_btn.append(b)
        grid.addWidget(_hline(), 2, 0, 1, 4)

        for i, label in enumerate(_CDS_SOURCE_LABELS):
            lab = plain.label(label)
            lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(lab, i + 3, 0)
            every_label.append(lab)
            cb = _left_checkbox(self.enable[i])
            cb.setToolTip(f"{label}: guard enable")
            grid.addWidget(cb, i + 3, 1, alignment=Qt.AlignLeft)
            self._checks.append(cb)
            btns = {}
            for value in (0, 1):
                b = _toggle_btn(str(value))
                b.setToolTip(f"{label}: guard polarity {value}")
                b.clicked.connect(lambda _c=False, r=i, v=value: self._pick(r, v))
                grid.addWidget(b, i + 3, 2 + value)
                btns[value] = b
                every_btn.append(b)
            self._rows.append(btns)

        root.addLayout(grid)
        root.addStretch(1)
        root.addWidget(_OkCancel(self))
        self._refresh()
        self.adjustSize()
        _fit_uniform(every_btn, self.BTN_W)
        grid.setColumnMinimumWidth(0, max(lab.sizeHint().width() for lab in every_label))
        self.setFixedWidth(max(self.sizeHint().width(), _title_width(self)))

    def _pick(self, row: int, polarity: int) -> None:
        self._pol[row] = int(polarity)
        self._refresh()

    def _set_all_polarity(self, polarity: int) -> None:
        self._pol = [int(polarity)] * len(self._pol)
        self._refresh()

    def _enable_all(self, on: bool) -> None:
        for cb in self._checks:
            cb.setChecked(bool(on))

    def _refresh(self, *_a) -> None:
        for row, btns in enumerate(self._rows):
            for value, b in btns.items():
                b.setStyleSheet(_SEL_CSS if value == self._pol[row] else _UNSEL_CSS)

    def accept(self) -> None:
        self.enable = [cb.isChecked() for cb in self._checks]
        self.polarity = list(self._pol)
        super().accept()


class CdsTailDialog(_CdsPerSourceDialog):
    """Per-source CDS tail width (0-2 UI; CDS_TailWidth 3 is Reserved). `self.tail` aliases
    `self.values`."""

    TITLE = "CDS Tail Width"
    PROMPT = "Select Tail Width per source:"
    OPTIONS = ((0, "0"), (1, "1"), (2, "2"))
    BTN_W = 34

    @property
    def tail(self) -> List[int]:
        return self.values

    @tail.setter
    def tail(self, v: List[int]) -> None:
        self.values = list(v)


class CdsDriveTypeDialog(_CdsPerSourceDialog):
    """Per-source CDS_DriveType (registers.json CDS 0x86 bit 7).

    Per source because the register is in each device's own CDS block — the CDS is
    time-multiplexed and each source drives it under its own configuration, so one device
    may hold a passive 1 while another drives both levels.

    Normal and Special are two ways of driving, not a feature being on or off. The button
    text leads with the register value, since that is what a reader programs."""

    TITLE = "CDS Drive Type"
    PROMPT = "Select Drive Type per source:"
    OPTIONS = ((CDS_DRIVE_NORMAL, "1 · Normal"), (CDS_DRIVE_SPECIAL, "0 · Special"))
    BTN_W = 96

    @property
    def drive_type(self) -> List[int]:
        return self.values

    @drive_type.setter
    def drive_type(self, v: List[int]) -> None:
        self.values = list(v)


class CdsEndDriveEarlyDialog(_CdsPerSourceDialog):
    """Per-source CDS_EndDriveEarly (CDS block 0x87 bit 4 _NEXT / 0xC7 _CURR).

    The spec's "Control Data Stream Transport Register Fields (CDS_*)" table, verbatim:

        0: Drive to the end of the UI.
        1: Stop driving before the end of the last UI.

    Per source because the register is in each device's own CDS block. PHY3 mandatory,
    PHY2 optional, PHY1 read-only 0 — PHY1 needs no handover UIs at all, its own output
    timing already satisfying t_ZD,min >= t_DZ,max.

    The labels name no duration: the granularity is BITS (Sec. 10.1.14, "Scope of
    EndDriveEarly"), and the amount is ImpDef inside a PHY-specific bound (PHY2: from
    Per_tZD_Actual + Per_tRampTime_Actual + 3.0 ns to UI - 2.0 ns, the "PHY2 Output Timing:
    Effect of EndDriveEarly" table).

    Full is the ordinary behaviour and Early is the feature being turned on, but both are
    just the chosen option here — the summary in CDS Settings ("All Full" / "All Early" /
    "2 devices Early") is where the bus-wide state is stated, not the button colour."""

    TITLE = "CDS End Drive Early"
    PROMPT = "Select End Drive Early per source:"
    # "Full" / "Early" — the behaviour, not a duration. See the class docstring.
    OPTIONS = ((CDS_EDE_FULL_UI, "Full"), (CDS_EDE_HALF_EARLY, "Early"))
    BTN_W = 76
    # The spec's own encoding, on each button's tooltip — the labels say nothing about WHEN
    # the drive stops, so this is where a reader finds out.
    TOOLTIPS = {
        CDS_EDE_FULL_UI: "0: Drive to the end of the UI",
        CDS_EDE_HALF_EARLY: "1: Stop driving before the end of the last UI\n"
                            "(exact point is PHY-specific and ImpDef)",
    }


# CDS Settings' per-source rows: summary key -> the attribute holding the list, and ->
# the dialog that edits it. Adding a per-source field means one line in each.
_CDS_SETTINGS_KINDS = {
    "drive": "drive_type",
    "ede": "end_drive_early",
    "tail": "tail",
}
_CDS_SETTINGS_DIALOGS = {
    "drive": CdsDriveTypeDialog,
    "ede": CdsEndDriveEarlyDialog,
    "tail": CdsTailDialog,
}


class CdsSettingsDialog(QDialog):
    """Every CDS setting behind one entry point: the panel's "CDS Settings" row opens this,
    and the per-source dialogs open FROM here.

    TWO SCALARS AND THE PER-SOURCE LISTS, laid out in that order and separated. Bit width
    and handover are bus-wide; drive type, end drive early, guard and tail each live in a
    device's own CDS block, so they get a "Per source…" button and a summary of the current
    state.

    NOTHING IS COMMITTED UNTIL OK, including a change made two dialogs deep: the per-source
    dialogs edit copies handed back through `guard_enable` / `guard_polarity` / `tail` /
    `drive_type` / `end_drive_early`, so cancelling the outer dialog discards them.

    ONE GRID, TWO COLUMNS, FIXED WIDTH: every label is right-aligned in column 0, every
    control sits in column 1, dividers SPAN both, and no selection changes the width.

    On accept: `bit_width`, `enforce_handover`, `guard_enable`, `guard_polarity`, `tail`,
    `drive_type`, `end_drive_early`.
    """

    # The minimum width; no selection resizes the window.
    # tests/test_authoring.py::test_cds_dialogs_are_laid_out_within_their_own_bounds measures
    # the real content against it.
    _WIDTH = 470

    def __init__(self, parent, *, bit_width: int, drive_type: List[int],
                 enforce_handover: bool, guard_enable: List[bool],
                 guard_polarity: List[int], tail: List[int],
                 end_drive_early: List[int]) -> None:
        super().__init__(parent)
        self.setWindowTitle("CDS Settings")
        self.bit_width = int(bit_width)
        self.enforce_handover = bool(enforce_handover)
        self.guard_enable = [bool(e) for e in guard_enable]
        self.guard_polarity = [1 if p else 0 for p in guard_polarity]
        self.tail = list(tail)
        self.drive_type = list(drive_type)
        self.end_drive_early = list(end_drive_early)

        root = QVBoxLayout(self)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        self._grid = grid
        self._row = 0

        # ---- bus-wide ----
        self._add_label("Bit Width")
        self._bit: dict = {}
        grid.addWidget(_toggle_strip(range(8), str, self._pick_bit, self._bit, 30),
                       self._row, 1)
        self._row += 1

        # "Enforce Handover", without the CDS prefix, like every other row in this window.
        self._add_label("Enforce Handover")
        self._handover = QCheckBox()
        self._handover.setChecked(self.enforce_handover)
        # LEFT-ALIGNED, AND THE INDICATOR TOO. `alignment=Qt.AlignLeft` places the WIDGET,
        # because column 1 carries the stretch and a small widget centres itself in it. The
        # stylesheet places the INDICATOR inside that widget, overriding the centred
        # `subcontrol-position` this dialog inherits from the authoring panel, so the square
        # sits on the column edge at any font width.
        self._handover.setStyleSheet(
            "QCheckBox::indicator { subcontrol-position: left center; }")
        grid.addWidget(self._handover, self._row, 1, alignment=Qt.AlignLeft)
        self._row += 1

        self._span(_hline())

        # ---- per source (Manager + Device 0-11) ----
        self._summaries: dict = {}
        per_source_btns: list = []
        for label, kind in (("Drive Type", "drive"), ("End Drive Early", "ede"),
                            ("Guard", "guard"), ("Tail Width", "tail")):
            self._add_label(label)
            cell = QHBoxLayout()
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(10)
            btn = _action_btn("Per source…")
            per_source_btns.append(btn)
            btn.clicked.connect(lambda _c=False, k=kind: self._open_per_source(k))
            summary = _ElidingLabel()
            summary.setStyleSheet(f"color:{VizTheme.TEXT_DIM};")
            cell.addWidget(btn)
            cell.addWidget(summary, 1)
            host = QWidget()
            host.setLayout(cell)
            grid.addWidget(host, self._row, 1)
            self._summaries[kind] = summary
            self._row += 1

        root.addLayout(grid)
        root.addStretch(1)
        root.addWidget(_OkCancel(self))
        self._refresh()
        # Every button reads "Per source…"; sizing them as a GROUP keeps the value column
        # aligned if one ever says something else.
        _fit_uniform(per_source_btns, 110)
        # _WIDTH is a FLOOR, NOT A CAP: on a wider font the labels and buttons need more.
        # Taking sizeHint is safe because `_ElidingLabel` reports its minimum, so the
        # summaries do not resize the window with the values.
        self.setFixedWidth(max(self._WIDTH, self.sizeHint().width(), _title_width(self)))

    def _add_label(self, text: str) -> None:
        lab = plain.label(text)
        lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._grid.addWidget(lab, self._row, 0)

    def _span(self, w: QWidget) -> None:
        """Add a widget across both columns — a divider, which has no label and must not
        be squeezed into the value column."""
        self._grid.addWidget(w, self._row, 0, 1, 2)
        self._row += 1

    def _pick_bit(self, value: int) -> None:
        self.bit_width = int(value)
        self._refresh()

    def _open_per_source(self, kind: str) -> None:
        if kind == "guard":
            g = CdsGuardDialog(self, list(self.guard_enable), list(self.guard_polarity))
            if g.exec():
                self.guard_enable = list(g.enable)
                self.guard_polarity = list(g.polarity)
            self._refresh()
            return
        attr = _CDS_SETTINGS_KINDS[kind]
        d = _CDS_SETTINGS_DIALOGS[kind](self, list(getattr(self, attr)))
        if d.exec():
            setattr(self, attr, list(d.values))
        self._refresh()

    def _refresh(self) -> None:
        for value, btn in self._bit.items():
            btn.setStyleSheet(_SEL_CSS if value == self.bit_width else _UNSEL_CSS)
        if self.bit_width in self._bit:      # a value outside 0-7 leaves every button unselected
            self._bit[self.bit_width].setToolTip(
                f"Register value {self.bit_width} — excess-1, so "
                f"{self.bit_width + 1} UI per CDS bit")
        for kind, attr in _CDS_SETTINGS_KINDS.items():
            self._summaries[kind].setText(cds_summary(getattr(self, attr), kind))
        self._summaries["guard"].setText(
            cds_guard_summary(self.guard_enable, self.guard_polarity))

    def accept(self) -> None:
        self.enforce_handover = bool(self._handover.isChecked())
        super().accept()


def _fit_uniform(buttons, floor: int = 0) -> int:
    """Give every button in `buttons` one width: the widest sizeHint in the group.

    The width comes from the font, not a constant (`BTN_W` is only the floor), since
    platform fonts differ. Sizing to the group's widest sizeHint keeps the three
    properties the dialog geometry test pins:
    every button is at least as wide as its content (nothing clips), they are all EQUAL
    (the value column stays aligned), and the width does not depend on which value is
    selected — the selected and unselected stylesheets differ in colour only, so sizeHint
    is unaffected. `floor` keeps the familiar proportions where the text is narrow.
    """
    width = max([floor] + [b.sizeHint().width() for b in buttons])
    for b in buttons:
        b.setFixedWidth(width)
    return width


def _toggle_strip(values, text_of, on_pick, store: dict, width: int) -> QWidget:
    """A left-packed row of pick-one-of-N toggles, registered in `store` by value."""
    box = QHBoxLayout()
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(4)
    for value in values:
        b = _toggle_btn(text_of(value))
        b.setFixedWidth(width)
        b.clicked.connect(lambda _c=False, v=value: on_pick(v))
        box.addWidget(b)
        store[value] = b
    box.addStretch(1)
    host = QWidget()
    host.setLayout(box)
    return host


def _title_width(dlg: QDialog) -> int:
    """Never narrower than the window title, whose bar also holds the traffic lights."""
    return dlg.fontMetrics().horizontalAdvance(dlg.windowTitle()) + 150


def _hline() -> QFrame:
    """A divider in the THEME's border colour, so it follows a theme switch."""
    line = QFrame()
    line.setFrameShape(QFrame.HLine)
    line.setStyleSheet(f"color:{VizTheme.BORDER};")
    return line


# kind -> (the value worth naming, all-default text, all-odd text, per-source suffix).
# For fields whose two values are "ordinary" and "notable"; see `cds_summary`.
_EXCEPTION_SUMMARY = {
    "drive": (CDS_DRIVE_SPECIAL, "all Normal", "all Special", " Special"),
    "ede": (CDS_EDE_HALF_EARLY, "All Full", "All Early", " Early"),
}


def cds_guard_summary(enable: List[bool], polarity: List[int]) -> str:
    """One-line summary of the per-source CDS guard, e.g. 'Manager G0; 2 devices G1;
    1 device off, polarity 1'. An enabled guard reads G<polarity>; a disabled one is named
    only when its polarity is 1, and 'off' alone means every guard is off at polarity 0.

    Shared by the panel's row tooltip and the settings dialog's inline summary."""
    def state(i: int) -> str:
        pol = 1 if polarity[i] else 0
        return f"G{pol}" if enable[i] else ("off, polarity 1" if pol else "")
    parts = []
    if state(0):
        parts.append(f"Manager {state(0)}")
    groups: dict[str, List[int]] = {}
    for i in range(1, len(enable)):
        if state(i):
            groups.setdefault(state(i), []).append(i - 1)
    for text in ("G0", "G1", "off, polarity 1"):
        devs = groups.get(text, [])
        if devs:
            noun = "device" if len(devs) == 1 else "devices"
            parts.append(f"{len(devs)} {noun} {text}")
    return "; ".join(parts) if parts else "off"


def cds_summary(values: List[int], kind: str) -> str:
    """One-line summary of a per-source CDS tail, drive type or end-drive-early list, e.g.
    'Manager tail 1; 2 devices tail 2'. The guard has its own, `cds_guard_summary`.

    Shared by the panel's row tooltip and the settings dialog's inline summaries.

    The tail encodes "not set" as 0, so an all-zero list means off. Drive type (SPECIAL
    is 0) and end drive early (0 is its ordinary value) do not use that any() test; both
    report against a declared table, `_EXCEPTION_SUMMARY`.
    """
    # TWO-VALUED FIELDS REPORT THE EXCEPTION against their ordinary value, rather than
    # listing thirteen sources. Both of them read the "interesting" state as the one worth
    # naming — Special for the drive type, stopping early for end-drive-early.
    if kind in _EXCEPTION_SUMMARY:
        odd_value, all_default, all_odd, suffix = _EXCEPTION_SUMMARY[kind]
        odd = [i for i, v in enumerate(values) if int(v) == odd_value]
        if not odd:
            return all_default
        if len(odd) == len(values):
            return all_odd
        parts = []
        if 0 in odd:
            parts.append("Manager")
        devs = [i - 1 for i in odd if i > 0]
        if devs:
            parts.append(f"{len(devs)} device" + ("s" if len(devs) > 1 else ""))
        return " + ".join(parts) + suffix

    if not any(values):
        return "off"

    def fmt(v):
        return f"tail {v}"
    groups: dict[int, List[int]] = {}
    parts = []
    if values[0]:
        parts.append(f"Manager {fmt(values[0])}")
    for i, v in enumerate(values[1:], start=1):
        if v:
            groups.setdefault(v, []).append(i - 1)
    for v, devs in groups.items():
        noun = "device" if len(devs) == 1 else "devices"
        parts.append(f"{len(devs)} {noun} {fmt(v)}")
    return "; ".join(parts) if parts else "off"
