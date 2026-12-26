"""Devices dialog — per-device name, register map, and hub depth.

One row per device (0–11). Lets the user name each device, assign/import/clear
its peripheral register map, and set its hub depth (0 to session.MAX_HUB_DEPTH). Hub
depth feeds the decoder: a peripheral N hub levels deep has its response delayed 2·N
frame rows.
This is the single place these per-device settings live. They are one Link's: the title
names that Link when the window holds several, and an On Bus mark shows each device that
answers the Link's Pings.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import import_notes
from ..session import MAX_HUB_DEPTH
from . import plain
from .theme import VizTheme, analyzer_stylesheet

# The per-device aspects this dialog can edit. Each Devices menu item opens it
# focused on ONE aspect (Names / Register Maps / Hub Depth); the full set is used
# when everything is edited together.
ALL_SECTIONS = ("names", "maps", "depths")
_SECTION_TITLE = {"names": "Name", "maps": "Register Map", "depths": "Hub Depth"}


class DevicesDialog(QDialog):
    """Edit per-device name / register map / hub depth.

    `sections` selects which aspects to show (a subset of ALL_SECTIONS); the
    hidden aspects keep the values passed in. On accept, read results from
    `.names` ({dev: str}), `.hub_depths` ({dev: int}), and `.regmaps`
    ({dev: PeripheralRegisterMap}); `.map_notes` holds, per device, the import warnings
    (import_notes.ImportNote) of the map imported for it here."""

    def __init__(self, parent, devices, names: Dict[int, str],
                 hub_depths: Dict[int, int], regmaps: Dict[int, Any],
                 sections=ALL_SECTIONS, link: str = "",
                 seen: Iterable[int] = ()) -> None:
        super().__init__(parent)
        self.setStyleSheet(analyzer_stylesheet())
        self._sections = tuple(s for s in ALL_SECTIONS if s in sections) or ALL_SECTIONS
        # Title the dialog by what it edits: the single-aspect openers read as
        # "Device Names" / "Device Register Maps" / "Device Hub Depths", then the Link
        # (`link`, given when the window holds several).
        what = ("Devices" if len(self._sections) > 1
                else f"Device {_SECTION_TITLE[self._sections[0]]}s")
        self.setWindowTitle(f"{what} — {link}" if link else what)
        self._seen = {int(d) for d in seen}
        self.setMinimumWidth(560 if "maps" in self._sections else 360)
        self._devices = list(devices)
        self.names: Dict[int, str] = dict(names)
        self.hub_depths: Dict[int, int] = dict(hub_depths)
        self.regmaps: Dict[int, Any] = dict(regmaps)
        self.map_notes: Dict[int, list] = {}

        self._name_edits: Dict[int, QLineEdit] = {}
        self._depth_spins: Dict[int, QSpinBox] = {}
        self._map_labels: Dict[int, QLabel] = {}
        self._on_bus: Dict[int, QLabel] = {}

        root = QVBoxLayout(self)
        # A one-line blurb only where it adds something: the Names / Register Map
        # dialogs are self-explanatory in context, so they get none; Hub Depth explains
        # what the number does; the combined dialog keeps a short header.
        blurb = ""
        if self._sections == ("depths",):
            blurb = "Expected device responses delayed by 2 rows per hub."
        elif len(self._sections) > 1:
            blurb = "Per-device settings (re-decodes on apply)."
        if link:
            blurb = (f"{link}'s devices; each Link has its own. The Registers pane's Link "
                     "picker chooses the Link." + (f"\n{blurb}" if blurb else ""))
        if blurb:
            root.addWidget(plain.label(blurb))

        # Scrollable grid (up to 12 device rows). Use the app's grey border +
        # rounded corners (not Qt's default dark engraved frame).
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(
            f"QScrollArea {{ border: {VizTheme.BORDER_WIDTH}px solid {VizTheme.BORDER}; "
            f"border-radius: {VizTheme.CORNER_RADIUS}px; }}")
        host = QWidget()
        grid = QGridLayout(host)
        # Column layout is dynamic: "Device" then one column per shown section.
        headers = ["Device", "On Bus"] + [_SECTION_TITLE[s] for s in self._sections]
        col_of = {s: 2 + i for i, s in enumerate(self._sections)}
        if "names" in col_of:
            grid.setColumnStretch(col_of["names"], 1)
        if "maps" in col_of:
            grid.setColumnStretch(col_of["maps"], 2)
        for c, title in enumerate(headers):
            lab = plain.label(title)
            lab.setStyleSheet("font-weight: bold;")
            lab.setAlignment(Qt.AlignCenter)             # centred over its section
            grid.addWidget(lab, 0, c)

        for r, dev in enumerate(self._devices, start=1):
            dev_lbl = plain.label(f"Device {dev}")
            dev_lbl.setAlignment(Qt.AlignCenter)
            grid.addWidget(dev_lbl, r, 0)
            on_bus = plain.label("✓" if dev in self._seen else "")
            on_bus.setAlignment(Qt.AlignCenter)
            on_bus.setToolTip("Answers this Link's Pings" if dev in self._seen
                              else "Never answers this Link's Pings")
            self._on_bus[dev] = on_bus
            grid.addWidget(on_bus, r, 1)

            if "names" in col_of:
                name = QLineEdit(self.names.get(dev, ""))
                name.setPlaceholderText(f"Device {dev}")
                self._name_edits[dev] = name
                grid.addWidget(name, r, col_of["names"])

            if "maps" in col_of:
                # Register map controls grouped in a grey, slightly-rounded box (a small
                # radius suits this short row) so the label + Set…/Clear read as one
                # "Register Map" control — matching the app's border colour, not black.
                cell = QFrame()
                cell.setStyleSheet(
                    f"QFrame {{ border: {VizTheme.BORDER_WIDTH}px solid {VizTheme.BORDER}; "
                    f"border-radius: {VizTheme.SMALL_RADIUS}px; }}")
                cl = QHBoxLayout(cell)
                cl.setContentsMargins(6, 2, 6, 2)
                map_lbl = plain.label(self._map_text(dev))
                map_lbl.setStyleSheet("border: none;")          # children inherit no border
                self._map_labels[dev] = map_lbl
                set_btn = QPushButton("Set…")
                clr_btn = QPushButton("Clear")
                set_btn.clicked.connect(lambda _=False, d=dev: self._set_map(d))
                clr_btn.clicked.connect(lambda _=False, d=dev: self._clear_map(d))
                cl.addWidget(map_lbl, 1)
                cl.addWidget(set_btn)
                cl.addWidget(clr_btn)
                grid.addWidget(cell, r, col_of["maps"])

            if "depths" in col_of:
                spin = QSpinBox()
                spin.setRange(0, MAX_HUB_DEPTH)
                spin.setAlignment(Qt.AlignCenter)
                spin.setValue(int(self.hub_depths.get(dev, 0)))
                self._depth_spins[dev] = spin
                grid.addWidget(spin, r, col_of["depths"], alignment=Qt.AlignCenter)

        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _map_text(self, dev: int) -> str:
        pm = self.regmaps.get(dev)
        if pm is None:
            return "(none)"
        return f"{pm.name} ({len(pm.registers)})"

    def _set_map(self, dev: int) -> None:
        from .regmap_import_dialog import RegisterMapImportDialog
        dlg = RegisterMapImportDialog(self, device=dev, devices=[dev])
        with import_notes.collect() as notes:
            ok = dlg.exec()
        if ok and dlg.pmap is not None:
            self.regmaps[dev] = dlg.pmap
            self.map_notes[dev] = list(notes)
            self._map_labels[dev].setText(self._map_text(dev))

    def _clear_map(self, dev: int) -> None:
        self.regmaps.pop(dev, None)
        self.map_notes.pop(dev, None)
        self._map_labels[dev].setText(self._map_text(dev))

    def accept(self) -> None:
        # Only the shown sections have widgets; hidden sections keep their passed-in
        # values (the focused openers edit one aspect at a time).
        for dev in self._devices:
            if dev in self._name_edits:
                name = self._name_edits[dev].text().strip()
                if name:
                    self.names[dev] = name
                else:
                    self.names.pop(dev, None)
            if dev in self._depth_spins:
                self.hub_depths[dev] = self._depth_spins[dev].value()
        super().accept()
