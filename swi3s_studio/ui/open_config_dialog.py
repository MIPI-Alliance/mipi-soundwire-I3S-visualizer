"""Decode ▸ Import Visualizer CSV dialog.

Picks a Visualizer data-port config and what to do with it against the open
capture. The config comes from either a CSV file or the current Visualizer
authoring (in-memory), and the action is one of:

  * Update grid & registers — impose the config on the decode from row 0
    (Provenance.CSV), so a post-commit capture matches the config.
  * Compare against decoded — overlay the config's expected registers in the
    Register Map (blue) in place of the staged values; a row's tooltip says what the
    register held without the overlay and where that came from. The diff is reported.

With several Links open the dialog also asks which Link the config is for: the update
is imposed on that Link and the compare made against it.

The caller is MainWindow.open_visualizer_config.
"""
from __future__ import annotations

import os
from typing import Sequence

from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from ..paths import resolve_typed
from .theme import analyzer_stylesheet


class OpenVisualizerConfigDialog(QDialog):
    """Result attributes (valid after exec() returns Accepted):
        use_authoring : bool  — True → use the current Visualizer authoring, else the file
        path          : str   — chosen CSV path (empty when use_authoring)
        do_update     : bool  — impose the config on the decode
        do_compare    : bool  — compare the config against the decode
        link          : int   — the index into `links` of the Link the config is for
    """

    def __init__(self, parent, *, has_authoring: bool, start_dir: str = "",
                 links: Sequence[str] = (), link: int = 0) -> None:
        super().__init__(parent)
        self.setWindowTitle("Import Visualizer CSV")
        self.setMinimumWidth(460)
        self.setStyleSheet(analyzer_stylesheet())
        self.use_authoring = False
        self.path = ""
        self.do_update = True
        self.do_compare = False
        self.link = int(link)

        root = QVBoxLayout(self)

        # -- which Link, when there are several ------------------------------
        self._link = QComboBox()
        self._link.addItems([str(n) for n in links])
        if 0 <= self.link < self._link.count():
            self._link.setCurrentIndex(self.link)
        if len(links) > 1:
            lr = QHBoxLayout()
            lr.addWidget(QLabel("Link:"))
            lr.addWidget(self._link, 1)
            root.addLayout(lr)

        # -- source: a CSV file, or the current authoring --------------------
        src = QGroupBox("Config source")
        sl = QVBoxLayout(src)
        self._from_file = QRadioButton("From CSV file:")
        self._from_auth = QRadioButton("From Visualizer")
        self._from_file.setChecked(True)
        self._from_auth.setEnabled(has_authoring)
        if not has_authoring:
            self._from_auth.setToolTip("Author a config in Bus Visualizer first.")
        srcgrp = QButtonGroup(self)
        srcgrp.addButton(self._from_file)
        srcgrp.addButton(self._from_auth)
        sl.addWidget(self._from_file)
        row = QHBoxLayout()
        self._path_edit = QLineEdit()
        self._path_edit.setPlaceholderText("Visualizer config CSV…")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        row.addWidget(self._path_edit, 1)
        row.addWidget(browse)
        sl.addLayout(row)
        sl.addWidget(self._from_auth)
        root.addWidget(src)

        # -- action: update the decode, or compare against it ----------------
        act = QGroupBox("Action")
        al = QVBoxLayout(act)
        self._act_update = QRadioButton("Update grid && registers from config")
        self._act_compare = QRadioButton("Compare against decoded (Register Map overlay)")
        self._act_update.setChecked(True)
        actgrp = QButtonGroup(self)
        actgrp.addButton(self._act_update)
        actgrp.addButton(self._act_compare)
        al.addWidget(self._act_update)
        al.addWidget(self._act_compare)
        root.addWidget(act)

        # Typing/browsing a path selects the file source; picking authoring is explicit.
        self._path_edit.textEdited.connect(lambda _t: self._from_file.setChecked(True))
        # "Update" writes a persistent config path into the session/workspace, so it's
        # only offered for a real file. In-memory authoring is transient → Compare only.
        # Toggling the source enforces that.
        self._from_auth.toggled.connect(self._sync_action_enabled)
        self._sync_action_enabled()
        self._start_dir = start_dir

        self._buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._buttons.accepted.connect(self._accept)
        self._buttons.rejected.connect(self.reject)
        root.addWidget(self._buttons)

    def _sync_action_enabled(self) -> None:
        authoring = self._from_auth.isChecked()
        self._act_update.setEnabled(not authoring)
        if authoring:
            self._act_compare.setChecked(True)       # authoring can only be compared
            self._act_update.setToolTip("Update needs a CSV file (authoring is in-memory).")
        else:
            self._act_update.setToolTip("")

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Visualizer config CSV", self._start_dir,
            "Visualizer CSV (*.csv);;All files (*)")
        if path:
            self._path_edit.setText(path)
            self._from_file.setChecked(True)

    def _accept(self) -> None:
        self.use_authoring = self._from_auth.isChecked()
        # A typed name with no folder, or a relative one, is in the folder Browse starts in,
        # else the home folder (`paths.resolve_typed`).
        self.path = "" if self.use_authoring else resolve_typed(
            self._path_edit.text().strip(), self._start_dir or os.path.expanduser("~"))
        self.do_update = self._act_update.isChecked()
        self.do_compare = self._act_compare.isChecked()
        if self._link.count():
            self.link = self._link.currentIndex()
        if not self.use_authoring and not self.path:
            self._path_edit.setPlaceholderText("Choose a CSV file or pick authoring…")
            return                                   # keep the dialog open — no source
        self.accept()
