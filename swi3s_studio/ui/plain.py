"""Text shown as typed: labels and message boxes whose text is never read as markup.

Text that is not a string literal reaches a QLabel or a QMessageBox, and a tooltip that names a
name reaches its widget, only through this module, or through one of the rich sites
`tests/test_ui_plain_text.py` names, which escape every value they interpolate."""
from __future__ import annotations

import html

from PySide6.QtGui import Qt
from PySide6.QtWidgets import QLabel, QMessageBox


def label(text: str = "", parent=None) -> QLabel:
    """A QLabel that shows `text`, and every text set on it later, as plain text."""
    w = QLabel(parent)
    w.setTextFormat(Qt.PlainText)
    w.setText(text)
    return w


def literal(text: str) -> str:
    """`text` as a QMessageBox shows it as typed: unchanged where Qt reads it as plain text,
    else escaped markup that draws it character for character."""
    if not Qt.mightBeRichText(text):
        return text
    return f'<p style="white-space:pre-wrap">{html.escape(text)}</p>'


def information(parent, title: str, text: str, *args, **kwargs):
    """QMessageBox.information with `text` shown as typed."""
    return QMessageBox.information(parent, title, literal(text), *args, **kwargs)


def warning(parent, title: str, text: str, *args, **kwargs):
    """QMessageBox.warning with `text` shown as typed."""
    return QMessageBox.warning(parent, title, literal(text), *args, **kwargs)


def critical(parent, title: str, text: str, *args, **kwargs):
    """QMessageBox.critical with `text` shown as typed."""
    return QMessageBox.critical(parent, title, literal(text), *args, **kwargs)


def question(parent, title: str, text: str, *args, **kwargs):
    """QMessageBox.question with `text` shown as typed."""
    return QMessageBox.question(parent, title, literal(text), *args, **kwargs)
