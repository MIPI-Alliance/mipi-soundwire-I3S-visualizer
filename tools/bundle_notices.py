"""What a bundle ships, and whose notices go with it.

Every file the bundle ships has an owner, every owner's identity has an entry in the review
record (`tools/bundle_review.toml`), and each reviewed owner's notice set ships under
`licenses/`. A file with no owner, an owner the record does not hold and a distribution file
changed since it was installed each stop the build, named in `Plan.problems`.

An entry `(dest, src, typecode)` of a forwarded TOC is owned by the first rule that applies:

1. a `SYMLINK`: the owner of the entry its target names (`src` is relative to `dest`), read
   through the other links of the TOCs to a file entry, or to a directory under which a shipped
   entry lies; a chain of more than `LINK_HOPS` links is a cycle and a problem;
2. `src` under the build's `workpath`: the interpreter for `base_library.zip`, else a problem;
3. `src` under `<checkout>/swi3s_studio/`, or one of the app's own data files: the app;
4. `src` listed in the RECORD of a `*.dist-info` in a site directory: that distribution, whose
   file must hash to its RECORD line;
5. `src` under the interpreter root, outside its own site directories: the interpreter;
6. `src` under a directory the operating system provides its libraries in
   (`system_library_dirs`): a host library, left out of the bundle and listed in `Plan.host`;
   anything else is a problem.

An owner's identity: a distribution's payload fingerprint (its RECORD rows), the version of a
distribution built here, and an interpreter's installation fingerprint (every file under its
root, read independently of where the root lies). The environment is the interpreter's site
directories, never `sys.path`. Loaded by swi3s-studio.spec by path; imports no PyInstaller.
"""
from __future__ import annotations

import base64
import csv
import glob
import hashlib
import os
import re
import site
import sys
import sysconfig
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.parser import BytesHeaderParser
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

Entry = tuple[str, str, str]
TOCS = ("pure", "zipped_data", "scripts", "binaries", "datas")
HELD = Path("data", "licenses")
INSTALLATION_LICENCE = "Python/LICENSE.txt"
ROOT_MARK = b"{root}"
LINK_HOPS = 40


def _real(p: str | os.PathLike) -> str:
    return os.path.normcase(os.path.realpath(p))


def _under(path: str, roots: Iterable[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return "sha256=" + base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode()


@dataclass
class Dist:
    """An installed distribution: its canonical name, its version, where it is installed and
    its RECORD rows (path as written, hash or "")."""
    name: str
    version: str
    site: str
    dist_info: str
    rows: list[tuple[str, str]]
    licence_files: list[str]


@dataclass
class Environment:
    """The build environment; `by_file` maps each listed file's normalised real-form path to
    (distribution, RECORD hash, the path as that RECORD writes it) for each RECORD listing it."""
    checkout: str
    site_dirs: list[str]
    base_site_dirs: list[str]
    interpreter_root: str
    interpreter_prefix: str
    interpreter_name: str
    dists: dict[str, Dist]
    by_file: dict[str, list[tuple[Dist, str, str]]]


def _read_dist(site_dir: str, dist_info: str) -> Dist:
    """The distribution installed at `dist_info`; an unreadable METADATA or RECORD raises the
    OS error naming it, and a RECORD that is not UTF-8 stops the build naming it."""
    with open(os.path.join(dist_info, "METADATA"), "rb") as f:
        meta = BytesHeaderParser().parse(f)
    record = os.path.join(dist_info, "RECORD")
    try:
        with open(record, encoding="utf-8", newline="") as f:
            rows = [(r[0], r[1] if len(r) > 1 else "") for r in csv.reader(f) if r]
    except UnicodeDecodeError as e:
        raise SystemExit(f"{record}: not UTF-8 ({e})") from e
    return Dist(canonicalize_name(meta["Name"] or ""), meta["Version"] or "", site_dir,
                dist_info, rows, meta.get_all("License-File") or [])


def data_files(checkout: str | os.PathLike) -> list[tuple[str, str]]:
    """The app's data files a bundle carries, as (source, bundle folder): each file the globs of
    pyproject.toml's `[tool.setuptools]` `data-files` and `package-data` tables match below the
    checkout, whatever characters its path holds (the bundle keeps the checkout's layout), and
    LICENSE.md at the top."""
    with open(os.path.join(checkout, "pyproject.toml"), "rb") as f:
        tables = tomllib.load(f)["tool"]["setuptools"]
    patterns = [p for ps in tables.get("data-files", {}).values() for p in ps]
    patterns += [f"{package.replace('.', '/')}/{p}"
                 for package, ps in tables.get("package-data", {}).items() for p in ps]
    found = {os.path.relpath(src, checkout) for p in patterns
             for src in glob.glob(os.path.join(glob.escape(os.fspath(checkout)), *p.split("/")))
             if os.path.isfile(src)}
    return [(os.path.join(checkout, rel), os.path.dirname(rel) or ".")
            for rel in sorted(found | {"LICENSE.md"})]


def interpreter_name() -> str:
    """`cpython-X.Y.Z-<platform>`: the review record's key for the running interpreter."""
    v = sys.version_info
    return f"{sys.implementation.name}-{v.major}.{v.minor}.{v.micro}-{sysconfig.get_platform()}"


def site_dirs() -> list[str]:
    """The site directories the interpreter imports from: `site.getsitepackages()` and the user
    site when the interpreter enables it, each only where `sys.path` holds it."""
    dirs = list(site.getsitepackages())
    if site.ENABLE_USER_SITE:
        dirs.append(site.getusersitepackages())
    imported = {_real(p) for p in sys.path if p}
    return [d for d in dirs if _real(d) in imported]


def _dists_in(site_dir: str) -> list[Dist]:
    """The distributions installed in `site_dir`: each `*.dist-info` holding a RECORD. A
    dist-info that cannot be read raises the OS error naming it."""
    if not os.path.isdir(site_dir):
        return []
    out = []
    for name in sorted(os.listdir(site_dir)):
        if not name.endswith(".dist-info"):
            continue
        try:
            os.stat(os.path.join(site_dir, name, "RECORD"))
        except FileNotFoundError:          # a dist-info without a RECORD lists no file
            continue
        out.append(_read_dist(site_dir, os.path.join(site_dir, name)))
    return out


def _listed(dist: Dist) -> list[tuple[str, str]]:
    """(normalised real-form path, hash) of each file `dist`'s RECORD lists."""
    return [(os.path.normcase(os.path.normpath(os.path.join(dist.site, path))), digest)
            for path, digest in dist.rows]


def read_environment(checkout: str | os.PathLike) -> Environment:
    """The distributions of the site directories, indexed by the files their RECORDs list. The
    base interpreter's site directories are its own unless `sys.path` holds them."""
    root = _real(sys.base_prefix)
    base = {"base": sys.base_prefix, "platbase": sys.base_prefix}
    base_sites = sorted({_real(sysconfig.get_path(k, vars=base)) for k in ("purelib", "platlib")})
    env = Environment(_real(checkout), [_real(d) for d in site_dirs()], base_sites, root,
                      sys.base_prefix, interpreter_name(), {}, {})
    for site_dir in dict.fromkeys(env.site_dirs):
        for dist in _dists_in(site_dir):
            env.dists.setdefault(dist.name, dist)
            for (key, digest), (written, _d) in zip(_listed(dist), dist.rows):
                env.by_file.setdefault(key, []).append((dist, digest, written))
    return env


def requirement_problems(path: str | os.PathLike, env: Environment) -> list[str]:
    """Each line of the requirements file read with the requirement grammar: a line it rejects,
    or a requirement whose marker holds and which no site directory holds, is a problem."""
    problems = []
    with open(path, encoding="utf-8") as f:
        for n, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            try:
                req = Requirement(line)
            except InvalidRequirement:
                problems.append(f"{os.path.basename(path)}:{n}: {line!r} is not a requirement")
                continue
            if (req.marker is None or req.marker.evaluate()) and (
                    canonicalize_name(req.name) not in env.dists):
                problems.append(f"runtime requirement not installed: {req.name}")
    return problems


def payload_fingerprint(dist: Dist) -> str:
    """sha256 over the sorted (path, hash) RECORD rows, leaving out the dist-info's own files,
    `__pycache__` and every row with a `..` part (installer-written scripts)."""
    rows = sorted(f"{p}\0{h}" for p, h in dist.rows
                  if ".." not in (parts := p.replace("\\", "/").split("/"))
                  and "__pycache__" not in parts and not parts[0].endswith(".dist-info"))
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


# Mach-O load commands that hold where a file is installed: its install name and its code
# signature, which an installer rewrites and re-signs.
_LC_ID_DYLIB, _LC_CODE_SIGNATURE = 0xD, 0x1D
_MACHO_THIN = {b"\xcf\xfa\xed\xfe": 32, b"\xce\xfa\xed\xfe": 28}
_MACHO_FAT = {b"\xca\xfe\xba\xbe": 20, b"\xca\xfe\xba\xbf": 32}


def _macho_slice(data: bytes) -> bytes:
    """A thin Mach-O image without its install name and code signature, and with the padding
    after its load commands dropped, so that rewriting either leaves the rest unchanged."""
    hsize = _MACHO_THIN[data[:4]]
    ncmds = int.from_bytes(data[16:20], "little")
    sizeofcmds = int.from_bytes(data[20:24], "little")
    kept, sig, at = [], (0, 0), hsize
    for _ in range(ncmds):
        cmd, size = (int.from_bytes(data[at + i:at + i + 4], "little") for i in (0, 4))
        if size < 8 or at + size > hsize + sizeofcmds:
            raise ValueError("a Mach-O load command runs past the load-command area")
        if cmd == _LC_CODE_SIGNATURE:
            sig = (int.from_bytes(data[at + 8:at + 12], "little"),
                   int.from_bytes(data[at + 12:at + 16], "little"))
        elif cmd != _LC_ID_DYLIB:
            kept.append(data[at:at + size])
        at += size
    body = data[hsize + sizeofcmds:sig[0]] + data[sig[0] + sig[1]:] if sig[1] else \
        data[hsize + sizeofcmds:]
    return data[:16] + data[24:hsize] + b"".join(kept) + body.lstrip(b"\0")


def _located(data: bytes, *roots: bytes) -> bytes:
    """`data` read independently of the installation root, spelt as each of `roots`: a Mach-O
    image without the commands an installer rewrites, each spelling replaced by a mark (the
    longest first), and in binary data the NUL padding after a string naming the root reduced
    to one NUL."""
    if data[:4] in _MACHO_THIN:
        data = _macho_slice(data)
    elif data[:4] in _MACHO_FAT and 0 < int.from_bytes(data[4:8], "big") <= 32:
        wide = _MACHO_FAT[data[:4]] == 32
        step, out = (32 if wide else 20), [data[:8]]
        for i in range(int.from_bytes(data[4:8], "big")):
            arch = data[8 + i * step:8 + (i + 1) * step]
            off, size = ((int.from_bytes(arch[8:16], "big"), int.from_bytes(arch[16:24], "big"))
                         if wide else (int.from_bytes(arch[8:12], "big"),
                                       int.from_bytes(arch[12:16], "big")))
            out.append(arch[:8] + _macho_slice(data[off:off + size]))
        data = b"".join(out)
    for root in sorted(set(roots), key=len, reverse=True):
        data = data.replace(root, ROOT_MARK)
    if b"\0" in data:
        data = re.sub(re.escape(ROOT_MARK) + rb"([^\0]*)\0+", ROOT_MARK + rb"\1" + b"\0", data)
    return data


def installation_fingerprint(root: str, excluded_dirs: Iterable[str] = (),
                             excluded_files: Iterable[str] = (), spelt: Iterable[str] = ()) -> str:
    """sha256 over the sorted (relative path, content hash) of every regular file under `root`,
    leaving out `__pycache__`, `excluded_dirs` and `excluded_files` (real paths). Each file is
    read by `_located` with `root` as written, as its real path and as each path of `spelt`
    that leads to the same real path, so the same installation at another root, or reached
    through a symbolic link, has the same fingerprint; a symbolic link contributes its target's
    text, read the same way. A copy whose files still name the root it was copied from has
    other contents, and so another fingerprint."""
    spellings = sorted({os.path.abspath(root), os.path.realpath(root)}
                       | {os.path.abspath(s) for s in spelt
                          if os.path.realpath(s) == os.path.realpath(root)}, key=len, reverse=True)
    root = os.path.realpath(root)
    marks = [os.fsencode(s) for s in spellings]
    skip_dirs, skip_files = {_real(d) for d in excluded_dirs}, {_real(f) for f in excluded_files}
    rows = []
    for base, dirs, files in os.walk(root, onerror=_raise):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__"
                         and _real(os.path.join(base, d)) not in skip_dirs)
        for name in files:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if os.path.islink(path):
                target = os.readlink(path)
                for spelling in spellings:
                    target = target.replace(spelling, ROOT_MARK.decode())
                rows.append(f"{rel}\0->{target}")
            elif _real(path) not in skip_files and os.path.isfile(path):
                with open(path, "rb") as f:
                    rows.append(f"{rel}\0{hashlib.sha256(_located(f.read(), *marks)).hexdigest()}")
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()


def _raise(error: OSError) -> None:
    """`os.walk`'s onerror: a folder that cannot be listed raises the OS error naming it."""
    raise error


def interpreter_fingerprint(env: Environment) -> str:
    """The running interpreter's installation fingerprint: its base site directories and the
    files their RECORDs list are left out, and the prefix its configuration names is a
    spelling of its root."""
    listed = [f for d in env.base_site_dirs for dist in _dists_in(d) for f, _h in _listed(dist)]
    return installation_fingerprint(env.interpreter_prefix, env.base_site_dirs, listed,
                                    [sysconfig.get_config_var("prefix") or ""])


_QT_LIB = re.compile(r"^(?:lib)?(.+?)(?:[-.]\d+)*(?:\.abi3(?:[-.]\d+)*)?(?:\.cpython-[^.]+)?"
                     r"\.(?:dylib|so|dll|pyd)(?:\.\d+)*$")
_LANGUAGE = re.compile(r"_[a-z]{2,3}(?:_[A-Z]{2}|_[A-Z][a-z]{3})?$")


def qt_key(path: str) -> str:
    """The platform-neutral name a Qt-wheel file is reviewed under, from its RECORD path; the
    first rule that applies gives it:

    1. a licence file, under the wheel's `*.dist-info/licenses/`: `files/dist-info-licenses`;
    2. any other file under the wheel's `*.dist-info/` (its METADATA, RECORD and WHEEL):
       `files/dist-info`;
    3. a file inside an app bundle `<Name>.app/` anywhere below the top folder:
       `tools/<name>` in lower case;
    4. a file inside `<Name>.framework/`: `<Name>`, with `Qt6` read as `Qt`.

    The rest are read below the Qt root, `PySide6/Qt/` for a path below that folder and
    `PySide6/` otherwise, so the macOS, Windows and Linux spellings of one module give one key:

    5. `plugins/<type>/.../<file>`: `plugins/<type>/<library name>`, or the file name if it
       is not a library;
    6. `qml/<Module>/.../<file>`: `qml/<Module>`;
    7. `translations/<catalogue>[_<language>].qm`: `translations/<catalogue>`;
    8. a shared library anywhere: its library name (no `lib` prefix, version, `abi3` or
       `cpython` tag, or suffix), with `Qt6` read as `Qt`;
    9. a file directly under the root or under `libexec/` named `<name>.exe` or with no dot:
       `tools/<name>` in lower case;
    10. a file directly under the top folder named `Qt*`: its name up to the first dot;
    11. any other file: `files/<its first folder below the root>`, or `files/<top folder>`
        for a file directly under the root."""
    parts = path.replace("\\", "/").split("/")
    if parts[0].endswith(".dist-info"):
        return "files/dist-info-licenses" if parts[1:2] == ["licenses"] else "files/dist-info"
    for p in parts[1:-1]:
        if p.endswith(".app"):
            return "tools/" + p[:-len(".app")].lower()
    for p in parts:
        if p.endswith(".framework"):
            return p[:-len(".framework")].replace("Qt6", "Qt")
    inner = parts[2:] if parts[1:2] == ["Qt"] and len(parts) > 2 else parts[1:]
    if len(inner) >= 3 and inner[0] == "plugins":
        lib = _QT_LIB.match(inner[-1])
        return f"plugins/{inner[1]}/{lib.group(1) if lib else inner[-1]}"
    if len(inner) >= 3 and inner[0] == "qml":
        return f"qml/{inner[1]}"
    if len(inner) == 2 and inner[0] == "translations" and inner[1].endswith(".qm"):
        return "translations/" + _LANGUAGE.sub("", inner[1][:-len(".qm")])
    lib = _QT_LIB.match(parts[-1])
    if lib:
        return lib.group(1).replace("Qt6", "Qt")
    if inner[:-1] in ([], ["libexec"]) and (inner[-1].endswith(".exe") or "." not in inner[-1]):
        return "tools/" + inner[-1].removesuffix(".exe").lower()
    if len(parts) == 2 and parts[1].startswith("Qt"):
        return parts[1].split(".")[0]
    return f"files/{inner[0] if len(inner) > 1 else parts[0]}"


def system_library_dirs() -> list[str]:
    """The directories the operating system provides its libraries in, never one for locally
    or separately installed software (`/usr/local`, anything under `/opt`): the system and
    Windows directories on Windows; `/usr/lib` and `/System/Library` on macOS (the shared
    cache's libraries are named under them); on Linux the loader's trusted directories and the
    directories of its cache (`/etc/ld.so.cache`, through `ldconfig -p`), leaving out every one
    under `/usr/local` or `/opt`."""
    if sys.platform == "win32":
        import ctypes
        out = []
        for get in (ctypes.windll.kernel32.GetSystemDirectoryW,      # type: ignore[attr-defined]
                    ctypes.windll.kernel32.GetWindowsDirectoryW):    # type: ignore[attr-defined]
            buf = ctypes.create_unicode_buffer(32768)
            if get(buf, len(buf)):
                out.append(buf.value)
        return [_real(d) for d in out]
    if sys.platform == "darwin":
        return [_real(d) for d in ("/usr/lib", "/System/Library")]
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import proctree  # tools/ is not a package; loaded from beside this file
    dirs = {"/lib", "/usr/lib", "/lib64", "/usr/lib64"}
    try:
        cache = proctree.run(["ldconfig", "-p"], cwd="/", timeout=30, capture=True).out
    except OSError:       # no ldconfig on PATH: the trusted directories alone
        cache = ""
    dirs.update(os.path.dirname(line.rsplit(" => ", 1)[1]) for line in cache.splitlines()
                if " => " in line)
    return sorted(_real(d) for d in dirs
                  if not _under(os.path.normpath(d), ["/usr/local", "/opt"]))


_FIELDS = {
    "interpreter": {"fingerprints", "notices", "inventory", "inventory_source", "component"},
    "interpreter component": {"files", "notices", "inventory", "inventory_source"},
    "distribution": {"fingerprints", "built_here", "declared", "also", "held", "no_notice",
                     "not_notices", "inventory", "inventory_source", "qt"},
    "component": {"notices"},
}
_TOP = {"interpreter", "distribution", "qt", "component"}
_VERDICTS = ("ship", "leave_out")


@dataclass
class Review:
    """The review record: what each reviewed owner is and what notices it ships."""
    path: str
    interpreter: dict
    distribution: dict
    qt: dict
    component: dict


def load_review(path: str | os.PathLike, checkout: str | os.PathLike) -> Review:
    """The record at `path`, refused (SystemExit naming each fault) on an unknown field, a held
    notice that `<checkout>/data/licenses/` does not hold, an unknown Qt verdict or a Qt
    verdict naming an unknown component."""
    with open(path, "rb") as f:
        data = tomllib.load(f)
    faults = [f"unknown table [{k}]" for k in data if k not in _TOP]
    held_root = os.path.join(checkout, HELD)

    def check(where: str, kind: str, entry: object) -> None:
        if not isinstance(entry, dict):
            faults.append(f"{where} is not a table")
            return
        faults.extend(f"{where}: unknown field {k!r}" for k in entry if k not in _FIELDS[kind])
        names = list(entry.get("notices", [])) + list(entry.get("held", []))
        faults.extend(f"{where}: no held notice {n!r} under {HELD.as_posix()}/" for n in names
                      if n != INSTALLATION_LICENCE
                      and not os.path.isfile(os.path.join(held_root, n)))
        for name, sub in (entry.get("component", {}) or {}).items():
            check(f"{where}.component.{name}", "interpreter component", sub)

    for kind in ("interpreter", "distribution", "component"):
        for name, entry in data.get(kind, {}).items():
            check(f"[{kind}.{name}]", kind, entry)
    for key, verdict in data.get("qt", {}).items():
        value = verdict.get("verdict") if isinstance(verdict, dict) else verdict
        if value not in _VERDICTS:
            faults.append(f"[qt] {key!r}: verdict {value!r} is not one of {_VERDICTS}")
        if isinstance(verdict, dict) and verdict.get("component") not in data.get("component", {}):
            faults.append(f"[qt] {key!r}: component {verdict.get('component')!r} has no table")
    if faults:
        raise SystemExit(f"{path}: " + "; ".join(faults))
    return Review(str(path), data.get("interpreter", {}), data.get("distribution", {}),
                  data.get("qt", {}), data.get("component", {}))


@dataclass(frozen=True)
class Owner:
    kind: str                       # "app", "interpreter" or "distribution"
    name: str


@dataclass
class Plan:
    keep: dict[str, list[Entry]]
    notices: list[tuple[str, str]]  # (source, destination under the bundle)
    host: list[str]
    problems: list[str]


def declared_notices(dist: Dist) -> tuple[dict[str, str], list[str]]:
    """A distribution's declared licence files as {destination under licenses/: source}: every
    file under its dist-info's `licenses/` and every `License-File` entry, found under
    `licenses/` or else at the dist-info root. An entry found in neither, and an entry that is
    absolute or has a `..` part, is a problem."""
    out, problems = {}, []
    info = os.path.relpath(dist.dist_info, dist.site).replace(os.sep, "/")
    for p, _h in dist.rows:
        if p.replace("\\", "/").startswith(info + "/licenses/"):
            out[f"{dist.name}/{p.replace(os.sep, '/')[len(info) + 10:]}"] = os.path.join(dist.site, p)
    for entry in dist.licence_files:
        posix = entry.replace("\\", "/")
        if os.path.isabs(entry) or posix.startswith("/") or ".." in posix.split("/"):
            problems.append(f"{dist.name}: declared licence file {entry!r} lies outside its "
                            "dist-info")
            continue
        for where in (os.path.join(dist.dist_info, "licenses", entry),
                      os.path.join(dist.dist_info, entry)):
            if os.path.isfile(where):
                out.setdefault(f"{dist.name}/{entry}", where)
                break
        else:
            problems.append(f"{dist.name}: declared licence file {entry!r} is not installed")
    return out, problems


def notice_set(owner: Owner, entry: dict, env: Environment, checkout: str
               ) -> tuple[dict[str, str], list[str]]:
    """A reviewed owner's notices as {destination under licenses/: source}, with problems. The
    interpreter's licence is the standard library's LICENSE.txt, else the one at the
    interpreter root (Windows)."""
    held_root = os.path.join(checkout, HELD)
    out, problems = {}, []
    if owner.kind == "distribution":
        dist = env.dists[owner.name]
        if entry.get("declared", True):
            out, problems = declared_notices(dist)
        for p in entry.get("also", []):
            src = os.path.join(dist.site, p)
            if os.path.isfile(src):
                out[f"{dist.name}/{p}"] = src
            else:
                problems.append(f"{dist.name}: reviewed notice {p!r} is not installed")
        hashes = dict(_listed(dist))
        problems += [f"{dist.name}: notice {dest} does not hash to its RECORD line"
                     for dest, src in out.items()
                     if not hashes.get(key := os.path.normcase(os.path.normpath(src)))
                     or _sha256(key) != hashes[key]]
        out.update({n: os.path.join(held_root, n) for n in entry.get("held", [])})
        if not out and not entry.get("no_notice"):
            problems.append(f"{dist.name} ships no notice and its review gives no reason")
    elif owner.kind == "interpreter":
        stdlib = sysconfig.get_path("stdlib", vars={"installed_base": env.interpreter_prefix})
        places = [os.path.join(stdlib, "LICENSE.txt"),
                  os.path.join(env.interpreter_prefix, "LICENSE.txt")]
        for n in entry.get("notices", []):
            if n != INSTALLATION_LICENCE:
                out[n] = os.path.join(held_root, n)
            elif found := next((p for p in places if os.path.isfile(p)), None):
                out[n] = found
            else:
                problems.append(f"interpreter licence not installed at {' or '.join(places)}")
    return out, problems


def plan(tocs: Mapping[str, list[Entry]], *, env: Environment, review: Review, workpath: str,
         app_files: Iterable[str], unconditional: Iterable[str],
         host_dirs: Iterable[str] | None = None) -> Plan:
    """Every forwarded entry's owner, each reviewed owner's notices, and every problem.
    `unconditional` names files whose owners own part of every bundle (PyInstaller's
    `__init__.py`); `app_files` are the app's own data files; `host_dirs` are the host's
    library directories (default `system_library_dirs()`)."""
    problems: list[str] = []
    work, app_dir = _real(workpath), _real(os.path.join(env.checkout, "swi3s_studio"))
    apps = {_real(f) for f in app_files}
    host_dirs = [_real(d) for d in host_dirs] if host_dirs is not None else system_library_dirs()
    shipped: dict[Owner, list[str]] = {Owner("app", "app"): []}
    for f in unconditional:
        hits = env.by_file.get(_real(f))
        if not hits:
            problems.append(f"{f} is listed by no installed distribution's RECORD")
        for dist, _h, _w in hits or []:
            shipped.setdefault(Owner("distribution", dist.name), [])
    owner_at: dict[str, bool] = {}
    left_out: set[str] = set()
    qt_components: set[str] = set()
    keep: dict[str, list[Entry]] = {k: [] for k in tocs}
    host: list[str] = []
    links: list[tuple[str, Entry]] = []

    def attribute(dest: str, src: str, real: str) -> list[Owner]:
        if _under(real, [work]):
            if os.path.basename(real) == "base_library.zip":
                return [Owner("interpreter", env.interpreter_name)]
            problems.append(f"{dest}: a generated file the build does not know ({src})")
            return []
        if _under(real, [app_dir]) or real in apps:
            return [Owner("app", "app")]
        hits = env.by_file.get(real)
        if hits:
            # The RECORD of a distribution's own dist-info, which lists itself without a hash,
            # is that distribution's; any other file, whatever its name, belongs to each RECORD
            # whose line it matches.
            own = [d for d, _h, _w in hits
                   if real == os.path.normcase(os.path.join(d.dist_info, "RECORD"))]
            if own:
                return [Owner("distribution", d.name) for d in own]
            unhashed = [d.name for d, h, _w in hits if not h]
            if unhashed:
                problems.append(f"{dest}: its RECORD line in {', '.join(unhashed)} has no hash")
                return []
            actual = _sha256(real)
            owners = [Owner("distribution", d.name) for d, h, _w in hits if h == actual]
            if not owners:
                problems.append(f"{dest}: {hits[0][0].name}'s file was changed since install")
            return owners
        if _under(real, host_dirs):
            host.append(src)
            return []
        if _under(real, [env.interpreter_root]) and not _under(real, env.base_site_dirs):
            return [Owner("interpreter", env.interpreter_name)]
        hint = (" (the checkout's own build of swi3score)" if _under(real, [env.checkout])
                else "")
        problems.append(f"{dest}: no owner for {src}{hint}")
        return []

    def verdict(dest: str, real: str, owners: list[Owner]) -> str:
        """"ship" or "leave_out" for a file of a Qt wheel by the `qt_key` of its path as the
        wheel's RECORD writes it, else "ship"."""
        qt = [o for o in owners if review.distribution.get(o.name, {}).get("qt")]
        if not qt:
            return "ship"
        key = qt_key(next(w for d, _h, w in env.by_file[real] if d.name == qt[0].name))
        found = review.qt.get(key)
        if found is None:
            problems.append(f"{dest}: Qt file with no verdict for {key!r} in [qt]")
            return "leave_out"
        if isinstance(found, dict):
            if found["verdict"] == "ship":
                qt_components.add(found["component"])
            return found["verdict"]
        return found

    for toc, entries in tocs.items():
        for entry in entries:
            if entry[2] == "SYMLINK":
                links.append((toc, entry))
                continue
            real = _real(entry[1])
            owners = attribute(entry[0], entry[1], real)
            owner_at[os.path.normpath(entry[0])] = bool(owners)
            if not owners:
                continue
            if verdict(entry[0], real, owners) != "ship":
                left_out.add(os.path.normpath(entry[0]))
                continue
            for owner in owners:
                shipped.setdefault(owner, []).append(real)
            keep[toc].append(entry)
    targets = {os.path.normpath(e[0]): os.path.normpath(os.path.join(os.path.dirname(e[0]), e[1]))
               for _toc, e in links}
    for toc, entry in links:
        target = _through_links(os.path.normpath(entry[0]), targets)
        if target is None:
            problems.append(f"{entry[0]}: a link cycle ({entry[1]})")
            continue
        named = [d for d in owner_at if d == target or d.startswith(target + os.sep)]
        if any(owner_at[d] and d not in left_out for d in named):
            keep[toc].append(entry)
        elif not any(d in left_out for d in named):
            problems.append(f"{entry[0]}: a link to an unshipped file ({entry[1]})")

    notices: dict[str, str] = {}
    for owner, files in shipped.items():
        if owner.kind == "app":
            continue
        table = review.interpreter if owner.kind == "interpreter" else review.distribution
        entry = table.get(owner.name)
        identity = _identity_problem(owner, entry, env)
        if identity:
            problems.append(identity)
            continue
        assert entry is not None
        found, faults = notice_set(owner, entry, env, env.checkout)
        problems += faults
        for name, comp in (entry.get("component", {}) or {}).items():
            if any(_under(f, [_real(os.path.join(env.interpreter_root, p))
                              for p in comp.get("files", [])]) for f in files):
                found.update({n: os.path.join(env.checkout, HELD, n) for n in comp["notices"]})
        _merge(notices, found, problems)
    for name in sorted(qt_components):
        _merge(notices, {n: os.path.join(env.checkout, HELD, n)
                         for n in review.component[name]["notices"]}, problems)
    return Plan(keep, [(src, f"licenses/{dest}") for dest, src in sorted(notices.items())],
                host, problems)


def _through_links(path: str, targets: Mapping[str, str]) -> str | None:
    """`path` with each leading part that is a link replaced by its target, until no part is a
    link; None when that takes more than `LINK_HOPS` replacements."""
    for _ in range(LINK_HOPS + 1):
        parts = path.split(os.sep)
        for i in range(len(parts), 0, -1):
            head = os.sep.join(parts[:i])
            if head in targets:
                path = os.path.normpath(os.path.join(targets[head], *parts[i:]))
                break
        else:
            return path
    return None


def _merge(notices: dict[str, str], found: Mapping[str, str], problems: list[str]) -> None:
    for dest, src in found.items():
        if ".." in dest.split("/") or dest.startswith("/"):
            problems.append(f"notice destination {dest!r} leaves licenses/")
        elif notices.setdefault(dest, src) != src:
            problems.append(f"two notices ship to licenses/{dest}")


def _identity_problem(owner: Owner, entry: dict | None, env: Environment) -> str | None:
    if owner.kind == "interpreter":
        if entry is None:
            return (f"interpreter {owner.name} is not reviewed: no [interpreter.{owner.name!r}] "
                    "in tools/bundle_review.toml (python3 tools/bundle_review.py)")
        fp = interpreter_fingerprint(env)
        return None if fp in entry.get("fingerprints", []) else (
            f"interpreter {owner.name} at installation fingerprint {fp} is not reviewed")
    dist = env.dists[owner.name]
    if entry is None:
        return (f"{dist.name} {dist.version} is not reviewed: no [distribution.{dist.name}] in "
                f"tools/bundle_review.toml (payload fingerprint {payload_fingerprint(dist)})")
    if entry.get("built_here"):
        want = _native_version(env.checkout)
        return None if dist.version == want else (
            f"{dist.name} {dist.version} is not the version native/pyproject.toml builds ({want})")
    fp = payload_fingerprint(dist)
    return None if fp in entry.get("fingerprints", []) else (
        f"{dist.name} {dist.version} at payload fingerprint {fp} is not reviewed")


def _native_version(checkout: str) -> str:
    with open(os.path.join(checkout, "native", "pyproject.toml"), "rb") as f:
        return str(tomllib.load(f)["project"]["version"])
