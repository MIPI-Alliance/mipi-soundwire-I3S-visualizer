"""A bundle build without PyInstaller: `run_spec` executes the real swi3s-studio.spec with stub
`Analysis`, `PYZ`, `EXE`, `COLLECT` and `BUNDLE`, over synthetic installed distributions
(`dist_info`), a synthetic interpreter root (`interpreter_root`) and a review record
(`write_review`), and returns what would ship or the build's stop.

`Analysis` returns the TOCs a test gives, with the spec's `datas` pairs expanded as PyInstaller
expands them; `COLLECT`, `PYZ`, `EXE` and `BUNDLE` capture what they are given. The environment is the
given site directories laid over the running interpreter's own (which holds the runtime
requirements); `site.getsitepackages()`, `sys.path` and `sys.base_prefix` are patched to match.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import os
import shutil
import site
import sys
import sysconfig
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "swi3s-studio.spec"
TOOLS = ROOT / "tools"
DEV_SITES = [p for p in site.getsitepackages() if os.path.isdir(p)]


def bundle_notices():
    """tools/bundle_notices.py, imported by path once."""
    if "bundle_notices" not in sys.modules:
        spec = importlib.util.spec_from_file_location("bundle_notices", TOOLS / "bundle_notices.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["bundle_notices"] = mod
        spec.loader.exec_module(mod)
    return sys.modules["bundle_notices"]


def _hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def dist_info(site_dir: Path, name: str, version: str, files: dict[str, bytes], *,
              metadata: str = "2.4", license_files: dict[str, bytes] | None = None,
              declared_under: str = "licenses", declare: bool = True,
              unhashed: tuple[str, ...] = (), meta: tuple[str, ...] = ()) -> Path:
    """An installed distribution in `site_dir`: its payload `files` (paths relative to the
    site directory), its licence files stored under the dist-info's `declared_under` folder
    ("licenses" or "" for the root) and named by `License-File` entries when `declare`, and a
    csv RECORD with real hashes (none for the paths in `unhashed`). `meta` adds METADATA
    lines."""
    info = site_dir / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    rows = []
    for rel, data in files.items():
        (site_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (site_dir / rel).write_bytes(data)
        rows.append([rel, "" if rel in unhashed else _hash(data), str(len(data))])
    lines = [f"Metadata-Version: {metadata}", f"Name: {name}", f"Version: {version}", *meta]
    for rel, data in (license_files or {}).items():
        where = info / declared_under / rel if declared_under else info / rel
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_bytes(data)
        rows.append([where.relative_to(site_dir).as_posix(), _hash(data), str(len(data))])
        if declare:
            lines.append(f"License-File: {rel}")
    (info / "METADATA").write_text("\n".join(lines) + "\n\n", encoding="utf-8")
    rows.append([(info / "METADATA").relative_to(site_dir).as_posix(),
                 _hash((info / "METADATA").read_bytes()), ""])
    rows.append([(info / "RECORD").relative_to(site_dir).as_posix(), "", ""])
    with open(info / "RECORD", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)
    return info


def interpreter_root(root: Path, files: dict[str, bytes] | None = None) -> Path:
    """A synthetic installed interpreter at `root`, laid out by this platform's install scheme:
    its standard library with LICENSE.txt and `files` (relative to `root`)."""
    paths = sysconfig.get_paths(vars={"base": str(root), "platbase": str(root),
                                      "installed_base": str(root), "installed_platbase": str(root)})
    Path(paths["stdlib"]).mkdir(parents=True, exist_ok=True)
    Path(paths["purelib"]).mkdir(parents=True, exist_ok=True)
    (Path(paths["stdlib"]) / "LICENSE.txt").write_text("PSF LICENSE AGREEMENT\n", encoding="utf-8")
    for rel, data in (files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_value(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    return "[" + ", ".join(_toml_value(x) for x in v) + "]"


def write_review(path: Path, **tables: dict) -> Path:
    """A review record: `interpreter`, `distribution` and `component` map names to entries,
    `qt` maps keys to verdicts."""
    lines = []
    for kind in ("interpreter", "distribution", "component"):
        for name, entry in tables.get(kind, {}).items():
            lines.append(f"[{kind}.{_toml_value(name)}]")
            lines += [f"{k} = {_toml_value(v)}" for k, v in entry.items()]
    if tables.get("qt"):
        lines.append("[qt]")
        lines += [f"{_toml_value(k)} = {_toml_value(v)}" for k, v in tables["qt"].items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def fingerprint(site_dir: Path, name: str) -> str:
    """The payload fingerprint of the distribution `name` installed in `site_dir`."""
    bn = bundle_notices()
    info = next(p for p in site_dir.glob("*.dist-info")
                if bn._read_dist(str(site_dir), str(p)).name == bn.canonicalize_name(name))
    return bn.payload_fingerprint(bn._read_dist(str(site_dir), str(info)))


def checkout(work: Path) -> Path:
    """A checkout holding the spec, its tools, its data and a placeholder app."""
    co = work / "checkout"
    (co / "tools").mkdir(parents=True)
    (co / "native").mkdir()
    for rel in ("swi3s-studio.spec", "requirements.txt", "pyproject.toml", "LICENSE.md",
                "native/pyproject.toml"):
        shutil.copy(ROOT / rel, co / rel)
    for tool in [*TOOLS.glob("bundle_*.py"), TOOLS / "proctree.py"]:   # proctree: their import
        shutil.copy(tool, co / "tools" / tool.name)
    shutil.copytree(ROOT / "data" / "licenses", co / "data" / "licenses")
    for rel in ("data/registers.json", "data/demos", "data/regmaps", "docs/USER_GUIDE.md",
                "swi3s_studio/ui/assets"):
        (co / rel).parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / rel).is_dir():
            shutil.copytree(ROOT / rel, co / rel)
        else:
            shutil.copy(ROOT / rel, co / rel)
    shutil.copy(ROOT / "swi3s_studio" / "__init__.py", co / "swi3s_studio" / "__init__.py")
    (co / "swi3s_studio" / "__main__.py").write_text("", encoding="utf-8")
    return co


@dataclass
class Shipped:
    """What the build would ship: each TOC's (dest, src, typecode) entries, as COLLECT, PYZ and
    EXE received them; BUNDLE's keyword arguments if the spec called it (macOS); the spec's
    global names after it ran."""
    tocs: dict[str, list[tuple[str, str, str]]]
    printed: str = ""
    bundle: dict | None = None
    names: dict = field(default_factory=dict)

    @property
    def dests(self) -> set[str]:
        return {e[0].replace("\\", "/") for toc in self.tocs.values() for e in toc}

    @property
    def notices(self) -> dict[str, str]:
        """{destination under licenses/: source} of every notice shipped."""
        return {e[0].replace("\\", "/")[len("licenses/"):]: e[1] for e in self.tocs["datas"]
                if e[0].replace("\\", "/").startswith("licenses/")}

    def notice_texts(self) -> str:
        return "\n".join(Path(s).read_text(encoding="utf-8", errors="replace")
                         for s in self.notices.values())


@dataclass
class Stop:
    """The build stopped with `message`."""
    message: str
    tocs: dict = field(default_factory=dict)


def _expand(datas) -> list[tuple[str, str, str]]:
    out = []
    for src, dest in datas:
        if os.path.isdir(src):
            for base, _dirs, files in os.walk(src):
                for name in files:
                    rel = os.path.relpath(os.path.join(base, name), src)
                    out.append((os.path.join(dest, rel), os.path.join(base, name), "DATA"))
        else:
            out.append((os.path.join(dest, os.path.basename(src)), src, "DATA"))
    return out


def run_spec(monkeypatch, work: Path, tocs: dict[str, list], *, sites: list[Path],
             interpreter: Path, review: Path | None = None, app: Path | None = None,
             capsys=None) -> Shipped | Stop:
    """Execute the spec in `app` (default: a fresh `checkout(work)`) with `tocs` as Analysis'
    result. `review` replaces the checkout's tools/bundle_review.toml."""
    co = app or checkout(work)
    if review is not None:
        shutil.copy(review, co / "tools" / "bundle_review.toml")
    workpath = work / "build"
    workpath.mkdir(exist_ok=True)
    every = [str(s) for s in sites] + DEV_SITES
    monkeypatch.setattr(site, "getsitepackages", lambda prefixes=None: list(every))
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setattr(sys, "base_prefix", str(interpreter))
    monkeypatch.setattr(sys, "path", [str(s) for s in sites] + list(sys.path))
    monkeypatch.delitem(sys.modules, "PyInstaller", raising=False)
    monkeypatch.delitem(sys.modules, "bundle_notices", raising=False)
    importlib.invalidate_caches()
    monkeypatch.chdir(co)
    got: dict[str, list] = {}

    class _A:
        def __init__(self, scripts, pathex=(), binaries=(), datas=(), **_kw):
            given = {k: [tuple(e) for e in tocs.get(k, [])] for k in
                     ("pure", "zipped_data", "scripts", "binaries", "datas")}
            self.pure, self.zipped_data, self.scripts = (given["pure"], given["zipped_data"],
                                                         given["scripts"])
            self.binaries = given["binaries"]
            self.datas = given["datas"] + _expand(datas)

    def _pyz(pure, zipped, **_kw):
        got["pure"], got["zipped_data"] = list(pure), list(zipped)
        return "pyz"

    def _exe(pyz, scripts, *_a, **_kw):
        got["scripts"] = list(scripts)
        return "exe"

    def _collect(exe, binaries, datas, **_kw):
        got["binaries"], got["datas"] = list(binaries), list(datas)
        return "coll"

    bundle: dict = {}

    def _bundle(coll, **kw):
        bundle.update(kw)

    ns = {"Analysis": _A, "PYZ": _pyz, "EXE": _exe, "COLLECT": _collect,
          "BUNDLE": _bundle, "SPECPATH": str(co), "SPEC": str(co / SPEC.name),
          "workpath": str(workpath), "DISTPATH": str(work / "dist"), "__file__": str(co / SPEC.name)}
    try:
        exec(compile((co / SPEC.name).read_text(encoding="utf-8"), str(co / SPEC.name), "exec"), ns)
    except SystemExit as e:
        return Stop(str(e.code), got)
    return Shipped(got, capsys.readouterr().out if capsys else "", bundle or None, ns)
