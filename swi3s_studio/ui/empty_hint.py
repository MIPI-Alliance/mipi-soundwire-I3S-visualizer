"""A note centred over a pane with nothing to draw, saying why."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QLabel, QWidget

from .theme import VizTheme


class EmptyHint(QLabel):
    """A note centred over `target`. It lets the mouse through and follows the target's
    size. `say(reason)` shows the reason, `say(None)` hides the note."""

    def __init__(self, target: QWidget, text: str = "") -> None:
        super().__init__(text, target)
        self.setTextFormat(Qt.PlainText)
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.retheme()
        target.installEventFilter(self)
        self.setGeometry(target.rect())

    def retheme(self) -> None:
        self.setStyleSheet(f"color:{VizTheme.TEXT_DIM}; background:transparent; "
                           "font-size:13px;")

    def say(self, reason: Optional[str]) -> None:
        """Show `reason` over the target, or hide the note when it is None."""
        if reason is not None:
            self.setText(reason)
            self.raise_()
        self.setVisible(reason is not None)

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        if event.type() == QEvent.Resize:
            self.setGeometry(obj.rect())
        return False
