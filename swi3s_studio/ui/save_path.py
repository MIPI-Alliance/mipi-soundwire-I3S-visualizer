"""The path a save dialog returns, completed and confirmed; the format an export's typed name
picks; the stem naming each Link in an export's file name; the folder each kind of file dialog
starts in."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox, QWidget

from . import plain


@dataclass(frozen=True)
class Format:
    """A file format an export writes: its extension (".png") and, for an image, its scale."""
    suffix: str
    scale: float = 1.0


def export_target(typed: str, formats: Sequence[Format], chosen: Format) -> Tuple[str, Format]:
    """(path, format) of an export a save dialog named `typed` with filter `chosen`. A typed
    extension naming one of `formats`, in any case, picks that format and the name is kept:
    `chosen` where it is that format, else that format's entry in `formats`. Any other name
    takes `chosen` and its suffix; a dot inside a name ("run 1.5") is not an extension."""
    ext = os.path.splitext(typed)[1].lower()
    if ext == chosen.suffix.lower():
        return typed, chosen
    named = next((f for f in formats if f.suffix.lower() == ext), None)
    return (typed, named) if named is not None else (typed + chosen.suffix, chosen)


# The longest name an export writes around a Link's stem: "bus_grid_settings<stem>.csv", and
# a .bin capture export's "capture<stem>-digital-<channel>.bin".
_EXPORT_AFFIX_BYTES = max(len("bus_grid_settings.csv"), len("capture-digital-1.bin"),
                          len("swi3s_dev11_dp14.wav"))
_NAME_BYTES = 255                 # the longest file name APFS, NTFS and ext4 all accept


MERGED_STEM = "_all_links"     # the file-name stem of an export of every Link


def export_stems(names: Sequence[str]) -> List[str]:
    """The file-name stem ("_Amp_bus") of each Link named in `names`, so that exports of
    every Link into one folder never share a name: all "" with fewer than two Links. Each
    name keeps its runs of letters and digits joined by "_" ("link<k>" when it has none),
    cut to the bytes that leave room for the longest export name around it and a "_<n>"
    count, then made distinct, ignoring case, from the stems before it and from
    `MERGED_STEM`, the stem of an export of every Link, by the first free "_2", "_3", …"""
    if len(names) < 2:
        return [""] * len(names)
    room = _NAME_BYTES - _EXPORT_AFFIX_BYTES - (2 + len(str(len(names))))
    taken: set = {MERGED_STEM.lstrip("_").casefold()}
    out = []
    for i, name in enumerate(names):
        slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or f"link{i + 1}"
        base = slug.encode("utf-8")[:room].decode("utf-8", "ignore")
        stem, n = base, 1
        while stem.casefold() in taken:
            n += 1
            stem = f"{base}_{n}"
        taken.add(stem.casefold())
        out.append(f"_{stem}")
    return out


def last_folder(kind: str) -> str:
    """The folder the last file of `kind` ("analyzer", "visualizer", "timing") was opened or
    saved in, kept across launches. Before any: Visualizer's ./visualizer_examples (from the
    working folder), Analyzer's the older shared key, otherwise ""."""
    settings = QSettings()
    stored = settings.value(f"capture/last_dir_{kind}", "", type=str)
    if stored:
        return stored
    if kind == "analyzer":
        return settings.value("capture/last_dir", "", type=str)
    if kind == "visualizer":
        return os.path.join(os.getcwd(), "visualizer_examples")
    return ""


def remember_folder(kind: str, path: str) -> None:
    """Keep the folder of `path` as `kind`'s last (`last_folder`): `path` itself where it is a
    folder (a folder picker's), else the folder holding it."""
    if path:
        d = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
        QSettings().setValue(f"capture/last_dir_{kind}", d)


def suffixed_save_path(parent: QWidget, path: str, suffix: str, title: str,
                       accepted: Iterable[str] = ()) -> Optional[str]:
    """`path` from a save dialog, with `suffix` added unless its extension is `suffix` or
    one of `accepted` (each compared without regard to case). A dot inside a name ("run
    1.5") is not an extension of the format. The dialog confirmed a replacement only for the
    name as typed, so a suffix added that names an existing file is confirmed here. None
    when the user declines the replacement."""
    kept = {suffix.lower(), *(s.lower() for s in accepted)}
    if os.path.splitext(path)[1].lower() in kept:
        return path
    path += suffix
    if os.path.exists(path) and plain.question(
            parent, title,
            f"{os.path.basename(path)} exists and will be replaced.\n\nReplace it?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
        return None
    return path
