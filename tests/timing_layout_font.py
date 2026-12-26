"""The default font family of the running process, as the Timing diagrams' layout tests lay
out their labels (`timing_layout_platforms.FONT`)."""

_APPS: list = []        # the application made here, kept for the process


def running_family() -> str:
    """The family `QFontInfo(QFont())` resolves to under the process's application, made
    (and kept) when there is none yet."""
    from PySide6.QtGui import QFont, QFontInfo
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        _APPS.append(QApplication([]))
    return QFontInfo(QFont()).family()
