"""Saved file paths: which system's rules read a saved name, and the one way it reaches the
file system.

A saved name is read by the rules of the system that wrote it (`writer_flavour`), its class
decided by that system's drive and root alone (`path_class`, never `isabs`, whose answer for a
Windows root-only name changes with the Python version). Only a path fully qualified on the
running system is ever given to the file system.

The app's own data files are found by `data_file`, from the layout the running package came
from.
"""
from __future__ import annotations

import base64
import csv
import functools
import glob
import hashlib
import ntpath
import os
import sys
import sysconfig
from typing import Literal, Optional, Tuple

Flavour = Literal["posix", "windows"]
RUNNING: Flavour = "windows" if os.sep == "\\" else "posix"
_OTHER: Flavour = "posix" if RUNNING == "windows" else "windows"


def path_class(p: str, flavour: Flavour) -> str:
    """"relative", "absolute" or "unresolvable" by `flavour`'s rules. POSIX: absolute when `p`
    starts with "/". Windows: absolute with a drive and a root (`D:\\x`, `\\\\?\\D:\\x`) or a
    UNC drive naming a server and a share (`\\\\srv\\share\\x`); unresolvable with a drive and
    no root (`C:x`), a root and no drive (`\\x`), or a UNC drive missing its share (`\\\\x`);
    relative otherwise."""
    if flavour == "posix":
        return "absolute" if p.startswith("/") else "relative"
    drive, rest = ntpath.splitdrive(p)
    root = rest[:1] in ("\\", "/")
    if drive[:2] in ("\\\\", "//"):
        server_share = drive[2:].replace("/", "\\").split("\\")
        whole = len(server_share) >= 2 and all(server_share[:2])
        return "absolute" if whole else "unresolvable"
    if drive:
        return "absolute" if root else "unresolvable"
    return "unresolvable" if root else "relative"


def fully_qualified(p: str) -> bool:
    """Whether `p` names one file on the running system whatever the working directory."""
    return path_class(p, RUNNING) == "absolute"


def writer_flavour(saved_at: Optional[str], p: str) -> Flavour:
    """The system that wrote the name `p`: by its `saved_at` path when there is one (always an
    absolute path, which on POSIX alone starts with "/"); else the running system when `p` is
    absolute there, the other when it is absolute there, and the running system otherwise."""
    if saved_at:
        return "posix" if saved_at.startswith("/") else "windows"
    if path_class(p, RUNNING) == "absolute":
        return RUNNING
    return _OTHER if path_class(p, _OTHER) == "absolute" else RUNNING


def names(p: str, flavour: Flavour) -> Tuple[str, Tuple[str, ...]]:
    """(`p`'s root: "/", "D:\\", "\\\\srv\\share\\" or ""; the names after it), split by
    `flavour`'s separators."""
    if flavour == "posix":
        root, parts = ("/" if p.startswith("/") else ""), p.split("/")
    else:
        drive, rest = ntpath.splitdrive(p)
        root = drive + ("\\" if rest[:1] in ("\\", "/") or drive[:2] in ("\\\\", "//") else "")
        parts = rest.replace("/", "\\").split("\\")
    return root, tuple(n for n in parts if n not in ("", "."))


def _joined(root: str, parts: Tuple[str, ...]) -> str:
    return os.path.normpath(root + os.sep.join(parts))


def resolve_saved(p: str, base: str, flavour: Flavour) -> Optional[str]:
    """A saved name as a path: a relative name under `base` (joined name by name, so no name
    can replace `base`); an absolute name of the running system normalised, of the other as
    saved; an unresolvable name None."""
    kind = path_class(p, flavour)
    if kind == "relative":
        return _joined(base.rstrip("\\/") + os.sep, names(p, flavour)[1])
    if kind == "absolute":
        return os.path.normpath(p) if flavour == RUNNING else p
    return None


def resolve_typed(text: str, base: str) -> str:
    """A file name typed into a field as a path: `~` expanded; a name with no folder, or a
    relative one, under `base` (never the working folder); an absolute name normalised; a
    root-relative name (`\\x`) on `base`'s drive; a drive-relative name (`D:x`) under `base`
    when it names `base`'s drive, else at the root of the drive it names (`D:\\x`). Empty
    text stays empty."""
    if not text:
        return ""
    p = os.path.expanduser(text)
    if path_class(p, RUNNING) == "absolute":
        return os.path.normpath(p)
    joined = os.path.join(base, p)
    drive, rest = ntpath.splitdrive(joined)
    if RUNNING == "windows" and len(drive) == 2 and drive[1] == ":" and not rest.startswith(("\\", "/")):
        joined = drive + os.sep + rest
    return os.path.normpath(joined)


def relocate(missing: str, looked_for: str, found: str) -> Optional[str]:
    """Where `missing` is now, given that `looked_for` was found at `found`: the folders the
    two share at their ends are taken to have moved together, so a file whose path starts with
    `looked_for`'s old folder is taken from the same place under the new one, if it is there."""
    lroot, lnames = names(looked_for, writer_flavour(None, looked_for))
    froot, fnames = names(found, writer_flavour(None, found))
    ldirs, fdirs = lnames[:-1], fnames[:-1]
    k = 0
    while k < min(len(ldirs), len(fdirs)) and ldirs[-1 - k] == fdirs[-1 - k]:
        k += 1
    old, new = ldirs[:len(ldirs) - k], fdirs[:len(fdirs) - k]
    mroot, mnames = names(missing, writer_flavour(None, missing))
    if mroot != lroot or mnames[:len(old)] != old or len(mnames) <= len(old):
        return None
    candidate = _joined(froot, new + mnames[len(old):])
    return candidate if os.path.isfile(candidate) else None


def display_name(p: str, flavour: Optional[Flavour] = None) -> str:
    """The last name of `p` by `flavour`'s rules (None: `writer_flavour(None, p)`)."""
    parts = names(p, flavour or writer_flavour(None, p))[1]
    return parts[-1] if parts else p


_PACKAGE = os.path.dirname(os.path.abspath(__file__))
# Where an install puts the app's data files under a scheme's data directory, mirroring the
# checkout (`<root>/data/registers.json`, `<root>/docs/USER_GUIDE.md`).
INSTALLED_DATA = ("share", "swi3s-studio")
# The checkout's folders an install carries; `data_file` reads nothing outside them.
DATA_FOLDERS = ("data", "docs")
_BASES = ("base", "platbase", "userbase", "installed_base", "installed_platbase")


def _scheme_data(site: str) -> Optional[str]:
    """The data directory of the first install scheme whose purelib or platlib, with its base
    solved from `site` by the template's tail, is `site`."""
    mark = "\x00base"
    for scheme in sysconfig.get_scheme_names():
        marked = sysconfig.get_paths(scheme, vars=dict.fromkeys(_BASES, mark))
        for key in ("purelib", "platlib"):
            tail = os.path.normcase(os.path.normpath(marked[key]))[len(os.path.normcase(mark)):]
            here = os.path.normcase(os.path.normpath(site))
            if marked[key].startswith(mark) and here.endswith(tail) and len(here) > len(tail):
                base = site[:len(site) - len(tail)]
                return sysconfig.get_paths(scheme, vars=dict.fromkeys(_BASES, base))["data"]
    return None


def _recorded_root(site: str) -> Optional[str]:
    """The data root of a `pip install --target` package: `share/swi3s-studio/` below `site`, when the package's install record has a row naming the installed register map
    (written with leading `..` parts) whose sha256 the copy there has. Nothing above `site` is
    read; a record that cannot be read names none."""
    root = os.path.join(site, *INSTALLED_DATA)
    copy = os.path.join(root, "data", "registers.json")
    for record in glob.glob(os.path.join(glob.escape(site), "swi3s_studio-*.dist-info", "RECORD")):
        try:
            with open(record, encoding="utf-8", newline="") as f:
                rows = [r for r in csv.reader(f) if len(r) >= 2]
        except (OSError, UnicodeDecodeError):     # an unreadable record names no copy
            continue
        if os.path.isfile(copy) and any(
                _names_register_map(row[0]) and row[1] == _digest(copy) for row in rows):
            return root
    return None


_REGISTER_MAP = "/".join((*INSTALLED_DATA, "data", "registers.json"))


def _names_register_map(row: str) -> bool:
    """Whether the record row, its leading `..` parts dropped, names the installed register
    map."""
    row = row.replace("\\", "/")
    while row.startswith("../"):
        row = row[3:]
    return row == _REGISTER_MAP


def _digest(path: str) -> str:
    with open(path, "rb") as f:
        raw = hashlib.sha256(f.read()).digest()
    return "sha256=" + base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@functools.lru_cache(maxsize=None)
def _data_root() -> Optional[str]:
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return str(meipass)
    site = os.path.dirname(_PACKAGE)
    if not glob.glob(os.path.join(glob.escape(site), "swi3s_studio-*.dist-info")):
        return site                         # no install record: the source tree
    if os.path.isdir(os.path.join(site, *INSTALLED_DATA)):
        return _recorded_root(site)         # --target: the data below the target, whatever its path
    data = _scheme_data(site)
    return os.path.join(data, *INSTALLED_DATA) if data is not None else None


def data_file(rel: str) -> Optional[str]:
    """The app's data file or folder `rel` (checkout-relative, "data/registers.json"), from the
    layout the running package came from, or None when that layout does not hold it: a frozen
    bundle's folder; for a package with no install record beside it, the source tree it sits
    in; for an installed package with `share/swi3s-studio/` below its site directory
    (`pip install --target`, whatever the target's path), that folder when its install record
    names the copy there; for any other installed package, `share/swi3s-studio/` under the data
    directory of the install scheme that holds it (every scheme `sysconfig` knows). `rel` is a
    forward-slash path under one of `DATA_FOLDERS`; on every platform a name holding a backslash,
    a part with a drive (`C:`) or a `..` part is refused. Resolved once per process."""
    root = _data_root()
    top, _sep, rest = rel.partition("/")
    parts = rest.split("/")
    if (root is None or top not in DATA_FOLDERS or "\\" in rel or ".." in parts
            or any(ntpath.splitdrive(p)[0] for p in parts)):
        return None
    path = os.path.join(root, top, *parts)
    return path if os.path.exists(path) else None
