"""Saved path forms: the shared oracle of the saved-path tests.

`NAMES` puts a ':' after one, two or three of each printable first character (the shapes a
Windows drive test mistakes for a drive); `CLASSES` gives each Windows form's class; `LAYOUTS`
and `lay_out` are the install layouts the app's data is found in; `folder_params` gives folder
names as test parameters, skipping a name the platform refuses.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import os
import string
import sys
import sysconfig
from pathlib import Path

import pytest

_FIRST = [c for c in string.printable if c not in "/\\\t\n\r\x0b\x0c "] + list("éßЖ中")
NAMES = sorted({(c * pos)[:pos] + ":clk.bin" for c in _FIRST for pos in (1, 2, 3)})

# (name, Windows class, POSIX class)
CLASSES = [
    ("D:\\caps\\clk.bin", "absolute", "relative"), ("D:/caps/clk.bin", "absolute", "relative"),
    ("\\\\?\\D:\\clk.bin", "absolute", "relative"),
    ("\\\\srv\\share\\clk.bin", "absolute", "relative"), ("\\\\srv\\share", "absolute", "relative"),
    ("C:clk.bin", "unresolvable", "relative"), ("c:", "unresolvable", "relative"),
    ("x::clk.bin", "unresolvable", "relative"), ("\\caps\\clk.bin", "unresolvable", "relative"),
    ("/data/x.bin", "unresolvable", "absolute"), ("\\\\x", "unresolvable", "relative"),
    ("\\\\srv\\", "unresolvable", "relative"), ("sub/clk.bin", "relative", "relative"),
    ("clk.bin", "relative", "relative"), ("~/clk.bin", "relative", "relative"),
    ("run\\A_clk.bin", "relative", "relative")]


def illegal_here(name: str, windows: bool | None = None) -> bool:
    """Whether the platform (Windows when `windows`, by default this one) refuses `name` as a
    file name: Windows refuses < > : " | ? * and control characters in a name."""
    if windows is None:
        windows = os.name == "nt"
    return windows and any(c in '<>:"|?*' or ord(c) < 32 for c in name)


def folder_params(*names: str, windows: bool | None = None) -> list:
    """`names` as test parameters, a name the platform refuses (`illegal_here`) skipped."""
    return [pytest.param(n, marks=pytest.mark.skipif(illegal_here(n, windows),
                                                     reason=f"{n!r} is not a legal name here"))
            for n in names]


# ------------------------------------------------------------------ install layouts

# Where data_file finds the app's data: every install scheme this interpreter knows, a
# distribution's local scheme (posix_local), `pip install --target`, a frozen bundle and a
# source tree.
LAYOUTS = sorted(sysconfig.get_scheme_names()) + ["posix_local", "target", "frozen", "source",
                                                   "source-lib-python", "source-site-packages"]
# A `--target` folder: at a plain path (in LAYOUTS), and at paths ending as an install scheme's
# purelib does, which `lay_out` also takes.
TARGET_TAILS = {"target": ("a", "b", "c", "T"), "target-lib-python": ("x", "lib", "python"),
                "target-site-packages": ("x", "lib", "python3.11", "site-packages"),
                "target-Lib-site-packages": ("x", "Lib", "site-packages")}
# A source tree whose path ends as an install scheme's purelib does.
_SOURCE_TAILS = {"source": (), "source-lib-python": ("lib", "python"),
                 "source-site-packages": ("lib", "python3.11", "site-packages")}
_BASES = ("base", "platbase", "userbase", "installed_base", "installed_platbase")
_POSIX_LOCAL = {"purelib": "{base}/local/lib/python{py_version_short}/dist-packages",
                "platlib": "{base}/local/lib/python{py_version_short}/dist-packages",
                "data": "{base}/local"}


def _digest(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def lay_out(monkeypatch, tmp: Path, layout: str, files: dict[str, bytes]) -> Path:
    """The running package moved into `layout` under `tmp`, with `files` (checkout-relative)
    where that layout keeps the app's data, an install record beside an installed package, and
    a decoy data/registers.json beside its site directory; returns the layout's data root. `--target` gets an install record whose
    registers.json row (written with `..` parts) names the copy under the target, and a stale
    copy where the row as written points."""
    from swi3s_studio import paths
    if layout == "posix_local":
        monkeypatch.setitem(sysconfig._INSTALL_SCHEMES, "posix_local", _POSIX_LOCAL)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    if layout == "frozen":
        site, root = tmp / "co", tmp / "meipass"
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(root), raising=False)
    elif layout in _SOURCE_TAILS:
        site = root = tmp.joinpath("co", *_SOURCE_TAILS[layout])
    elif layout in TARGET_TAILS:
        site = tmp.joinpath(*TARGET_TAILS[layout])
        root = site / "share" / "swi3s-studio"
    else:
        got = sysconfig.get_paths(layout, vars=dict.fromkeys(_BASES, str(tmp / "root")))
        site, root = Path(got["purelib"]), Path(got["data"], "share", "swi3s-studio")
    (site / "swi3s_studio").mkdir(parents=True, exist_ok=True)
    (site / "data").mkdir(exist_ok=True)
    if layout not in _SOURCE_TAILS:
        (site / "data" / "registers.json").write_bytes(b"decoy")
    if layout not in _SOURCE_TAILS and layout != "frozen":
        (site / "swi3s_studio-3.3.1.dist-info").mkdir()
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    if layout in TARGET_TAILS:
        info = site / "swi3s_studio-3.3.1.dist-info"
        stale = site / ".." / ".." / ".." / "share" / "swi3s-studio" / "data" / "registers.json"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"stale")
        mine = files.get("data/registers.json", b"")
        (info / "RECORD").write_text(
            f"../../../share/swi3s-studio/data/registers.json,{_digest(mine)},{len(mine)}\n"
            "swi3s_studio/__init__.py,,\n", encoding="utf-8")
    monkeypatch.setattr(paths, "_PACKAGE", str(site / "swi3s_studio"))
    monkeypatch.setattr(paths, "_data_root",
                        functools.lru_cache(maxsize=None)(paths._data_root.__wrapped__))
    return root
