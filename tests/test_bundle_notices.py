"""The bundle's contents rule (tools/bundle_notices.py through swi3s-studio.spec): every shipped
file has an owner, every owner was reviewed, and each reviewed owner's notices ship; the
macOS bundle's version is the package's.

Each test runs the real spec through tests/bundle_shapes.py over synthetic installed
distributions and a synthetic interpreter, so none needs PyInstaller or a built decode core.
"""
from __future__ import annotations

import ast
import itertools
import os
import posixpath
import shutil
import sys
import sysconfig
import tomllib
from pathlib import Path

import fault_fs
import path_forms
import pytest
from bundle_shapes import (
    ROOT,
    Shipped,
    Stop,
    bundle_notices,
    checkout,
    dist_info,
    fingerprint,
    interpreter_root,
    run_spec,
    write_review,
)

QT_LICENCE = "License: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only"
PYI_FILES = {"PyInstaller/__init__.py": b"", "PyInstaller/bootloader/run": b"\x7fELF",
             "PyInstaller/loader/pyimod01_archive.py": b"", "PyInstaller/hooks/rthooks/pyi_rth_x.py": b""}
NATIVE_VERSION = bundle_notices()._native_version(str(ROOT))


class World:
    """A site directory with PyInstaller installed in it, and an interpreter root."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp, self.mp = tmp, monkeypatch
        self.site = tmp / "site"
        dist_info(self.site, "pyinstaller", "6.0", PYI_FILES,
                  license_files={"COPYING.txt": b"PyInstaller bootloader exception\n"})
        self.interp = interpreter_root(tmp / "python")
        self.app = checkout(tmp)

    @property
    def purelib(self) -> Path:
        return Path(sysconfig.get_path("purelib", vars={"base": str(self.interp),
                                                         "platbase": str(self.interp)}))

    def interp_fp(self) -> str:
        return bundle_notices().installation_fingerprint(str(self.interp), [str(self.purelib)])

    def review(self, dists=(), *, interpreter=True, notices=("Python/LICENSE.txt",), **extra):
        """A record reviewing PyInstaller, the interpreter as it now is, and `dists` (names, or
        {name: entry} for entries with more fields)."""
        entries = {"pyinstaller": {"fingerprints": [fingerprint(self.site, "pyinstaller")]}}
        for d in dists:
            name, more = (d, {}) if isinstance(d, str) else next(iter(d.items()))
            entries[name] = {"fingerprints": [fingerprint(self.site, name)], **more}
        entries.update(extra.pop("distribution", {}))
        interp = ({bundle_notices().interpreter_name(): {"fingerprints": [self.interp_fp()],
                                                         "notices": list(notices)}}
                  if interpreter else {})
        return write_review(self.tmp / "review.toml", interpreter=interp, distribution=entries,
                            **extra)

    def run(self, tocs, review=None, sites=None):
        return run_spec(self.mp, self.tmp, tocs, sites=sites or [self.site],
                        interpreter=self.interp, review=review, app=self.app)

    def entry(self, rel, typecode="BINARY", site=None):
        return (rel, str((site or self.site) / rel), typecode)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _stop_naming(got, *words):
    assert isinstance(got, Stop), f"the build did not stop; it shipped {sorted(got.dests)[:20]}"
    missing = [w for w in words if w not in got.message]
    assert not missing, f"the stop does not name {missing}: {got.message}"


# ------------------------------------------------------------------ the interpreter

# A CPython-own component compiled into the running interpreter, with the title of its section
# in the release's "Licenses and Acknowledgements for Incorporated Software".
FAMILY_ROWS = [("dtoa", "strtod and dtoa"), ("cfuhash", "cfuhash"), ("SipHash", "SipHash24"),
               ("kqueue", "Select kqueue"), ("MT19937", "Mersenne Twister"),
               ("libmpdec", "libmpdec"), ("expat", "expat"), ("libffi", "libffi"),
               ("OpenSSL", "OpenSSL"), ("zlib", "zlib")]


@pytest.mark.parametrize("component,title", FAMILY_ROWS, ids=[r[0] for r in FAMILY_ROWS])
def test_interpreter_code_is_reviewed_or_stops(world, monkeypatch, component, title):
    """The running interpreter's libpython and extension modules, collected: the build stops
    naming the interpreter as unreviewed, or ships a notice holding the component's section."""
    real = Path(sys.base_prefix).resolve()
    natives = [p for p in real.rglob("*") if p.is_file() and "site-packages" not in p.parts
               and (p.suffix in (".so", ".dylib", ".dll", ".pyd") or ".so." in p.name)]
    tocs = {"binaries": [(p.relative_to(real).as_posix(), str(p), "BINARY") for p in natives]}
    got = run_spec(monkeypatch, world.tmp, tocs, sites=[world.site], interpreter=real,
                   review=world.review(interpreter=False), app=world.app)
    if isinstance(got, Stop):
        _stop_naming(got, bundle_notices().interpreter_name(), "not reviewed")
    else:
        assert title in got.notice_texts(), f"no shipped notice holds {title!r}"


@pytest.mark.parametrize("where", ["stdlib", "root", "none"])
def test_the_interpreter_licence_is_found_where_the_interpreter_keeps_it(world, where):
    """Under the standard library (POSIX), at the interpreter root (Windows), or nowhere: a
    stop naming where it was looked for."""
    interpreter_root(world.interp, {"lib/own.so": b"o"})
    stdlib = Path(sysconfig.get_path("stdlib", vars={"installed_base": str(world.interp)}))
    (stdlib / "LICENSE.txt").unlink()
    if where != "none":
        place = stdlib if where == "stdlib" else world.interp
        (place / "LICENSE.txt").write_text(f"PSF LICENSE at {where}\n", encoding="utf-8")
    got = world.run({"binaries": [("own.so", str(world.interp / "lib" / "own.so"), "BINARY")]},
                    world.review())
    if where == "none":
        _stop_naming(got, "interpreter licence not installed", "LICENSE.txt")
    else:
        assert isinstance(got, Shipped), got.message
        assert f"PSF LICENSE at {where}" in Path(got.notices["Python/LICENSE.txt"]).read_text()


def test_an_interpreter_notice_other_than_its_licence_ships_from_the_held_notices(world):
    interpreter_root(world.interp, {"lib/own.so": b"o"})
    review = world.review(notices=("Python/LICENSE.txt", "Python-extras/ncurses.txt"))
    got = world.run({"binaries": [("own.so", str(world.interp / "lib" / "own.so"), "BINARY")]},
                    review)
    assert isinstance(got, Shipped), got.message
    held = world.app / "data" / "licenses" / "Python-extras" / "ncurses.txt"
    assert Path(got.notices["Python-extras/ncurses.txt"]).read_bytes() == held.read_bytes()


INTERP_LAYOUTS = ["lib/libpython3.11.dylib", "lib/python3.11/lib-dynload/_ssl.so",
                  "DLLs/libcrypto-3.dll", "DLLs/_ssl.pyd"]


@pytest.mark.parametrize("changed", [False, True], ids=["reviewed", "changed"])
@pytest.mark.parametrize("layout", INTERP_LAYOUTS)
def test_an_interpreter_with_a_changed_native_file_is_not_the_reviewed_one(world, layout, changed):
    interpreter_root(world.interp, {layout: b"native code"})
    review = world.review()
    if changed:
        (world.interp / layout).write_bytes(b"other code")
    got = world.run({"binaries": [(layout, str(world.interp / layout), "BINARY")]}, review)
    if changed:
        _stop_naming(got, "installation fingerprint", "not reviewed")
    else:
        assert isinstance(got, Shipped), got.message
        assert layout in got.dests and "Python/LICENSE.txt" in got.notices


def _macho(install_name: bytes, body: bytes, signature: bytes) -> bytes:
    """A thin 64-bit Mach-O image: LC_ID_DYLIB naming `install_name` (padded to 8), a segment
    command, then `body` and the code signature `signature` at the end."""
    def cmd(kind, payload):
        size = (8 + len(payload) + 7) // 8 * 8
        return kind.to_bytes(4, "little") + size.to_bytes(4, "little") + payload.ljust(size - 8, b"\0")
    ident = cmd(0xD, (24).to_bytes(4, "little") + b"\0" * 12 + install_name + b"\0")
    seg = cmd(0x19, b"__TEXT".ljust(64, b"\0"))
    head_room = 4096
    sig_off = head_room + len(body)
    sig = cmd(0x1D, sig_off.to_bytes(4, "little") + len(signature).to_bytes(4, "little"))
    cmds = ident + seg + sig
    header = (b"\xcf\xfa\xed\xfe" + (0x0100000C).to_bytes(4, "little") + bytes(8)
              + (3).to_bytes(4, "little") + len(cmds).to_bytes(4, "little") + bytes(8))
    return (header + cmds).ljust(head_room, b"\0") + body + signature


@pytest.mark.parametrize("second", ["/r", "/a/much/longer/installation/root/for/one/more/user"])
def test_the_interpreter_fingerprint_does_not_depend_on_where_it_is_installed(tmp_path, second):
    """The same installation at two roots, with its install name, its configuration text and its
    code signature naming each root: equal fingerprints; a changed byte elsewhere: different."""
    bn = bundle_notices()
    fps = []
    for n, root in enumerate((tmp_path / "one" / "python", Path(str(tmp_path) + second))):
        root.mkdir(parents=True)
        mark = os.fsencode(os.path.realpath(root))
        (root / "lib").mkdir()
        (root / "lib" / "libpython3.11.dylib").write_bytes(
            _macho(mark + b"/lib/libpython3.11.dylib", b"CODE" * 64, bytes([n]) * 64))
        (root / "lib" / "_sysconfigdata.py").write_bytes(b"PREFIX = '" + mark + b"'\n")
        (root / "lib" / "python.so").write_bytes(b"\x7fELF" + mark + b"/lib\0\0\0\0rest")
        fps.append(bn.installation_fingerprint(str(root)))
    assert fps[0] == fps[1]
    other = tmp_path / "one" / "python" / "lib" / "libpython3.11.dylib"
    other.write_bytes(other.read_bytes().replace(b"CODECODE", b"CODEXODE", 1))
    assert bn.installation_fingerprint(str(tmp_path / "one" / "python")) != fps[0]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symbolic links")
def test_a_root_reached_through_a_link_has_the_fingerprint_of_one_reached_directly(tmp_path):
    """An installation whose files and links name its root as written, with the root reached
    through a symbolic link, against one whose files name its real root."""
    bn = bundle_notices()

    def install(root, named):
        (root / "lib").mkdir(parents=True)
        (root / "lib" / "_sysconfigdata.py").write_bytes(b"PREFIX = '" + os.fsencode(named) + b"'\n")
        (root / "lib" / "python.so").write_bytes(b"\x7fELF" + os.fsencode(named) + b"/lib\0\0\0rest")
        (root / "lib" / "link").symlink_to(os.path.join(named, "lib", "python.so"))
    direct = tmp_path / "direct" / "python"
    install(direct, os.path.realpath(direct))
    (tmp_path / "real").mkdir()
    (tmp_path / "via").symlink_to(tmp_path / "real", target_is_directory=True)
    install(tmp_path / "real" / "python", str(tmp_path / "via" / "python"))
    want = bn.installation_fingerprint(str(direct))
    assert bn.installation_fingerprint(str(tmp_path / "via" / "python")) == want
    real = str(tmp_path / "real" / "python")
    assert bn.installation_fingerprint(real, spelt=[str(tmp_path / "via" / "python")]) == want
    assert bn.installation_fingerprint(real, spelt=[str(direct)]) != want


def _interpreter_env(root, base_sites=()):
    """The environment of an interpreter installed at `root`, with `base_sites` its own."""
    bn = bundle_notices()
    return bn.Environment("", [], [bn._real(d) for d in base_sites], bn._real(root), str(root),
                          "cpython-test", {}, {})


@pytest.mark.skipif(os.name == "nt", reason="POSIX symbolic links")
def test_the_prefix_the_interpreters_configuration_names_is_a_spelling_of_its_root(
        tmp_path, monkeypatch):
    """An interpreter whose files name its root through a link, run from its real root, reads as
    one whose files name its real root, by the prefix its configuration names."""
    bn = bundle_notices()

    def install(root, named):
        (root / "lib").mkdir(parents=True)
        (root / "lib" / "_sysconfigdata.py").write_bytes(b"PREFIX = '" + os.fsencode(named) + b"'\n")
    direct = tmp_path / "direct" / "python"
    install(direct, os.path.realpath(direct))
    (tmp_path / "real").mkdir()
    (tmp_path / "via").symlink_to(tmp_path / "real", target_is_directory=True)
    real = tmp_path / "real" / "python"
    install(real, str(tmp_path / "via" / "python"))
    want = bn.installation_fingerprint(str(direct))
    monkeypatch.setattr(sysconfig, "get_config_var",
                        lambda name: str(tmp_path / "via" / "python") if name == "prefix" else None)
    assert bn.interpreter_fingerprint(_interpreter_env(os.path.realpath(real))) == want


def test_a_file_the_base_site_records_list_is_not_the_interpreters(tmp_path):
    """A file outside the base site directory that one of its RECORDs lists (an installer-written
    script) is left out of the interpreter's fingerprint."""
    bn = bundle_notices()
    root = interpreter_root(tmp_path / "python", {"bin/pip3": b"#!pip"})
    site = tmp_path / "python" / "lib" / "site"
    info = site / "pip-24.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 24.0\n\n",
                                   encoding="utf-8")
    (info / "RECORD").write_text("../../bin/pip3,,\npip-24.0.dist-info/RECORD,,\n", encoding="utf-8")
    env = _interpreter_env(root, [site])
    before = bn.interpreter_fingerprint(env)
    (root / "bin" / "pip3").write_bytes(b"#!pip, rewritten")
    assert bn.interpreter_fingerprint(env) == before
    (root / "bin" / "python3").write_bytes(b"another interpreter")
    assert bn.interpreter_fingerprint(env) != before


@pytest.mark.skipif(os.name == "nt", reason="POSIX symbolic links")
def test_a_re_pointed_link_in_the_interpreter_changes_its_fingerprint(tmp_path):
    """A link under the interpreter root re-pointed to another file of the same content."""
    bn = bundle_notices()
    root = interpreter_root(tmp_path / "python", {"lib/libx.1.dylib": b"x", "lib/libx.2.dylib": b"x"})
    (root / "lib" / "libx.dylib").symlink_to("libx.1.dylib")
    before = bn.installation_fingerprint(str(root))
    (root / "lib" / "libx.dylib").unlink()
    (root / "lib" / "libx.dylib").symlink_to("libx.2.dylib")
    assert bn.installation_fingerprint(str(root)) != before


@pytest.mark.parametrize("enabled", [True, False])
def test_the_user_site_is_a_site_directory_when_the_interpreter_enables_it(monkeypatch, tmp_path,
                                                                          enabled):
    import site
    monkeypatch.setattr(site, "getsitepackages", lambda prefixes=None: [])
    monkeypatch.setattr(site, "ENABLE_USER_SITE", enabled)
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(tmp_path))
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    assert bundle_notices().site_dirs() == ([str(tmp_path)] if enabled else [])


@pytest.mark.skipif(sys.platform != "darwin", reason="rewrites a Mach-O install name (macOS)")
def test_the_running_libpython_reads_the_same_at_two_install_names(tmp_path):
    """The running interpreter's libpython given two install names of different lengths and
    re-signed, as an installer does: equal located content."""
    import subprocess
    bn = bundle_notices()
    lib = next(Path(sys.base_prefix).resolve().glob("lib/libpython3*.dylib"), None)
    if lib is None or not shutil.which("install_name_tool") or not shutil.which("codesign"):
        pytest.skip("no libpython dylib, install_name_tool or codesign here")
    seen = []
    for root in (tmp_path / "a", tmp_path / "a-much-longer-root-for-the-second-installation"):
        (root / "lib").mkdir(parents=True)
        copy = root / "lib" / lib.name
        shutil.copy(lib, copy)
        for cmd in (["install_name_tool", "-id", str(copy), str(copy)],
                    ["codesign", "-f", "-s", "-", str(copy)]):
            subprocess.run(cmd, check=True, capture_output=True)
        seen.append(bn._located(copy.read_bytes(), os.fsencode(os.path.realpath(root))))
    assert seen[0] == seen[1]


# ------------------------------------------------------------- ownership and identity

HOST_NAMES = ["gdbm", "gdbm_compat", "db-5.3", "tcl8.6", "z", "sqlite3"]


def _spellings(stem):
    return {"mac": f"lib{stem}.dylib", "win": f"{stem}.dll", "linux": f"lib{stem}.so.6"}


@pytest.mark.parametrize("place", ["outside", "unreviewed-interpreter", "unreviewed-dist"])
@pytest.mark.parametrize("platform", ["mac", "win", "linux"])
@pytest.mark.parametrize("stem", HOST_NAMES)
def test_unowned_or_unreviewed_files_stop(world, stem, platform, place):
    name = _spellings(stem)[platform]
    if place == "outside":
        src = world.tmp / "elsewhere" / name
        src.parent.mkdir()
        src.write_bytes(b"code")
        review, word = world.review(), "no owner"
    elif place == "unreviewed-interpreter":
        interpreter_root(world.interp, {f"lib/{name}": b"code"})
        src, review, word = world.interp / "lib" / name, world.review(interpreter=False), "not reviewed"
    else:
        dist_info(world.site, "other-lib", "1.0", {f"other_lib/{name}": b"code"},
                  license_files={"LICENSE": b"MIT"})
        src, review, word = world.site / "other_lib" / name, world.review(), "not reviewed"
    got = world.run({"binaries": [(name, str(src), "BINARY")]}, review)
    _stop_naming(got, word)


@pytest.mark.parametrize("where", ["beside", "under the interpreter root"])
def test_a_host_library_is_left_to_the_host(world, tmp_path, where):
    """A collected file under a directory the operating system provides its libraries in is left out of
    the bundle and listed, not owned and not a stop, also where that directory lies under the
    interpreter's root (an interpreter rooted at /usr)."""
    bn = bundle_notices()
    host = (tmp_path / "usr" if where == "beside" else world.interp) / "lib" / "host"
    host.mkdir(parents=True)
    (host / "libxcb.so.1").write_bytes(b"code")
    env = _environment(world)
    got = bn.plan({"binaries": [("libxcb.so.1", str(host / "libxcb.so.1"), "BINARY")]}, env=env,
                  review=bn.load_review(world.review(), world.app), workpath=str(world.tmp / "w"),
                  app_files=[], unconditional=[str(world.site / "PyInstaller/__init__.py")],
                  host_dirs=[str(host)])
    assert not got.problems and got.keep["binaries"] == []
    assert got.host == [str(host / "libxcb.so.1")]


def _environment(world):
    world.mp.setattr("site.getsitepackages", lambda prefixes=None: [str(world.site)])
    world.mp.setattr("site.ENABLE_USER_SITE", False)
    world.mp.syspath_prepend(str(world.site))
    world.mp.setattr(sys, "base_prefix", str(world.interp))
    return bundle_notices().read_environment(world.app)


HOWS = ["edited-after-install", "rebuilt-from-source", "row-without-hash"]


@pytest.mark.parametrize("how", HOWS)
def test_a_changed_or_rebuilt_wheel_is_not_the_reviewed_one(world, how):
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"reviewed"},
              license_files={"LICENSE": b"MIT"})
    review = world.review(["lib-a"])
    if how == "edited-after-install":
        (world.site / "lib_a" / "core.so").write_bytes(b"edited!!")
        word = "changed since install"
    elif how == "rebuilt-from-source":
        dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"rebuilt"},
                  license_files={"LICENSE": b"MIT"})
        word = "not reviewed"
    else:
        dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"reviewed"},
                  license_files={"LICENSE": b"MIT"}, unhashed=("lib_a/core.so",))
        word = "has no hash"
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, review)
    _stop_naming(got, word)


def test_installer_written_rows_do_not_change_the_fingerprint(tmp_path):
    for n, shebang in enumerate((b"#!/venv/one/bin/python", b"#!/elsewhere/bin/python")):
        dist_info(tmp_path / str(n), "lib-a", "1.0",
                  {"lib_a/x.py": b"x = 1", "../../../bin/tool": shebang + b"\n"})
        (tmp_path / str(n) / "lib_a-1.0.dist-info" / "INSTALLER").write_text(f"installer{n}")
    assert fingerprint(tmp_path / "0", "lib-a") == fingerprint(tmp_path / "1", "lib-a")


def test_the_decode_core_ships_the_pybind11_notice(world):
    """A decode core declaring the pybind11 licence, built at native/pyproject.toml's version:
    its licence and pybind11's ship; the native project declares the file and holds it."""
    import tomllib
    dist_info(world.site, "swi3score", NATIVE_VERSION, {"swi3score.cpython-311-darwin.so": b"so"},
              license_files={"LICENSE.md": b"SWI3S", "licenses/pybind11/LICENSE":
                             b"Copyright (c) 2016 Wenzel Jakob <wenzel.jakob@epfl.ch>\n"})
    review = world.review(distribution={"swi3score": {"built_here": True}})
    got = world.run({"binaries": [world.entry("swi3score.cpython-311-darwin.so")]}, review)
    assert isinstance(got, Shipped), got.message
    assert "Wenzel Jakob" in got.notice_texts()
    native = tomllib.loads((ROOT / "native" / "pyproject.toml").read_text(encoding="utf-8"))
    assert "licenses/pybind11/LICENSE" in native["project"].get("license-files", [])
    assert "Wenzel Jakob" in (ROOT / "native" / "licenses" / "pybind11" / "LICENSE").read_text(
        encoding="utf-8")


# A grid of licence-file names, distinct where the file system folds case: each is declared, so
# each ships.
STEMS = ["LICENSE", "LICENCE", "LICENSES", "COPYING", "NOTICE", "AUTHORS", "eula", "LICENSE-MIT",
         "LICENSE_1_0", "NOTICES", "COPYRIGHT", "COPYING3", "COPYING.LESSER", "LICENSE2",
         "THIRD-PARTY-NOTICES", "ThirdPartyNotices", "dragon4_LICENSE", "MIT-license", "PATENTS",
         "CONTRIBUTORS", "UNLICENSE", "LicenseRef-X", "Apache-2.0", "BSD-3-Clause"]
SUFFIXES = ["", ".txt", ".md", ".rst", ".APACHE", ".BSD", ".MIT", ".PSF", ".html", ".rtf", ".LGPL",
            ".GPL", ".mpl2"]
GRID = [f"{where}{s}{x}" for where in ("", "vendor/") for s, x in itertools.product(STEMS, SUFFIXES)]


@pytest.mark.parametrize("metadata,storage", [("2.1", "licenses"), ("2.1", ""), ("2.4", "licenses"),
                                              ("2.4", "")])
def test_every_declared_notice_ships(world, metadata, storage):
    """Every file of the 624-point name grid, declared by License-File and stored under the
    dist-info's licenses/ or at its root, ships at its declared path."""
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"}, metadata=metadata,
              license_files={n: n.encode() for n in GRID}, declared_under=storage)
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, world.review(["lib-a"]))
    assert isinstance(got, Shipped), got.message
    shipped = {Path(d).name if "/" not in n else "/".join(Path(d).parts[-2:])
               for d in got.notices for n in [d.split("/", 1)[1]]}
    missing = [n for n in GRID if n not in shipped and n.split("/")[-1] not in shipped]
    assert not missing, f"{len(missing)} of {len(GRID)} declared files do not ship: {missing[:10]}"


def test_a_reviewed_also_notice_installed_nowhere_stops(world):
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"}, license_files={"LICENSE": b"MIT"})
    review = world.review([{"lib-a": {"also": ["lib_a/GONE.txt"]}}])
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, review)
    _stop_naming(got, "lib-a", "'lib_a/GONE.txt' is not installed")


@pytest.mark.parametrize("folded", [False, True], ids=["as-written", "case-folded"])
def test_a_forwarded_record_belongs_to_its_distribution(world, monkeypatch, folded):
    """A dist-info's RECORD, which its own RECORD lists without a hash, ships as its
    distribution's file, also where `os.path.normcase` folds case (Windows)."""
    if folded:
        _fold_case(monkeypatch, world.tmp)
    record = next(world.site.glob("pyinstaller-*.dist-info")) / "RECORD"
    rel = record.relative_to(world.site).as_posix()
    got = world.run({"datas": [world.entry(rel, "DATA")]}, world.review())
    assert isinstance(got, Shipped), got.message
    assert rel in got.dests


@pytest.mark.parametrize("changed", [False, True], ids=["as-installed", "changed"])
def test_a_package_file_named_record_is_checked_against_its_line(world, changed):
    """A package's data file named RECORD, outside the dist-info, ships as installed and stops
    the build when changed since install."""
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so", "lib_a/data/RECORD": b"orig"},
              license_files={"LICENSE": b"MIT"})
    if changed:
        (world.site / "lib_a" / "data" / "RECORD").write_bytes(b"changed")
    got = world.run({"binaries": [world.entry("lib_a/core.so")],
                     "datas": [world.entry("lib_a/data/RECORD", "DATA")]}, world.review(["lib-a"]))
    if changed:
        _stop_naming(got, "lib_a/data/RECORD", "changed since install")
    else:
        assert isinstance(got, Shipped), got.message
        assert "lib_a/data/RECORD" in got.dests


@pytest.mark.parametrize("which", ["declared", "also"])
def test_a_notice_changed_since_install_stops(world, which):
    """A declared or reviewed notice whose bytes no longer hash to its RECORD line."""
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so", "lib_a/NOTES.txt": b"notes"},
              license_files={"LICENSE": b"MIT"})
    review = world.review([{"lib-a": {"also": ["lib_a/NOTES.txt"]}}])
    changed = (next(world.site.glob("lib_a-*.dist-info")) / "licenses" / "LICENSE"
               if which == "declared" else world.site / "lib_a" / "NOTES.txt")
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, review)
    assert isinstance(got, Shipped), got.message
    changed.write_bytes(b"other text")
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, review)
    _stop_naming(got, "lib-a", "LICENSE" if which == "declared" else "NOTES.txt",
                 "does not hash to its RECORD line")


@pytest.mark.parametrize("how", ["absolute", "climbing"])
def test_a_declared_licence_file_outside_the_dist_info_stops(world, how):
    host = world.tmp / "host-file.txt"
    host.write_text("host\n", encoding="utf-8")
    entry = str(host) if how == "absolute" else "../../host-file.txt"
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"},
              license_files={"LICENSE": b"MIT"}, meta=(f"License-File: {entry}",))
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, world.review(["lib-a"]))
    _stop_naming(got, "lib-a", repr(entry), "outside its dist-info")


def test_a_declared_notice_installed_nowhere_stops(world):
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"},
              license_files={"LICENSE": b"MIT"}, meta=("License-File: GONE.txt",))
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, world.review(["lib-a"]))
    _stop_naming(got, "GONE.txt", "not installed")


@pytest.mark.parametrize("reason", [None, "public domain, no notice owed"])
def test_a_distribution_with_no_notice_stops_unless_reviewed(world, reason):
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"})
    review = world.review([{"lib-a": {"no_notice": reason}} if reason else "lib-a"])
    got = world.run({"binaries": [world.entry("lib_a/core.so")]}, review)
    if reason:
        assert isinstance(got, Shipped), got.message
    else:
        _stop_naming(got, "lib-a", "no notice")


@pytest.mark.parametrize("name,notice", [
    ("numpy", "numpy/_core/src/multiarray/dragon4_LICENSE.txt"),
    ("pyqtgraph", "pyqtgraph/colors/maps/CC-BY license - applies to CET color map data.txt")])
def test_real_declared_and_recorded_notices_ship(world, name, notice):
    """Installed numpy's declared dragon4 licence, and pyqtgraph's CET licence through the
    review's `also`, ship."""
    from bundle_shapes import DEV_SITES
    site = Path(next(s for s in DEV_SITES if list(Path(s).glob(f"{name}-*.dist-info"))))
    module = next(p for p in (site / name).rglob("*.py"))
    entry = {name: {"also": [notice]}} if name == "pyqtgraph" else name
    review = world.review()
    fp = fingerprint(site, name)
    text = review.read_text(encoding="utf-8")
    more = f'\n[distribution.{name}]\nfingerprints = ["{fp}"]\n' + (
        f'also = ["{notice}"]\n' if isinstance(entry, dict) else "")
    review.write_text(text + more, encoding="utf-8")
    got = world.run({"pure": [(module.stem, str(module), "PYMODULE")]}, review, sites=[world.site])
    assert isinstance(got, Shipped), got.message
    assert any(d.endswith(notice.split("/")[-1]) for d in got.notices), sorted(got.notices)


# ----------------------------------------------------- FFmpeg follows the collected files

FFMPEG = ["avcodec", "avformat", "avutil", "swresample", "swscale"]


def _ffmpeg_spellings(stem):
    return {"mac": f"PySide6/Qt/lib/lib{stem}.61.dylib", "win": f"PySide6/{stem}-61.dll",
            "linux": f"PySide6/Qt/lib/lib{stem}.so.61"}


def _qt_world(world, files):
    dist_info(world.site, "pyside6-addons", "6.11.1", {**files, "PySide6/QtCore.abi3.so": b"q"},
              meta=(QT_LICENCE,))
    qt = {"QtCore": "ship", **{s: {"verdict": "ship", "component": "FFmpeg"} for s in FFMPEG},
          "plugins/multimedia/ffmpegmediaplugin": {"verdict": "ship", "component": "FFmpeg"}}
    return world.review(distribution={"pyside6-addons": {
        "fingerprints": [fingerprint(world.site, "pyside6-addons")], "declared": False,
        "held": ["Qt-for-Python/NOTICE.txt"], "qt": True}},
        qt=qt, component={"FFmpeg": {"notices": ["FFmpeg/NOTICE.txt", "FFmpeg/LGPL-2.1.txt"]}})


@pytest.mark.parametrize("present", [True, False], ids=["present", "absent"])
@pytest.mark.parametrize("path", [p for s in FFMPEG for p in _ffmpeg_spellings(s).values()]
                         + ["PySide6/Qt/plugins/multimedia/libffmpegmediaplugin.dylib",
                            "PySide6/plugins/multimedia/ffmpegmediaplugin.dll",
                            "PySide6/Qt/plugins/multimedia/libffmpegmediaplugin.so"])
def test_ffmpeg_notice_follows_the_collected_libraries(world, path, present):
    review = _qt_world(world, {path: b"ffmpeg"})
    tocs = {"binaries": [world.entry("PySide6/QtCore.abi3.so")]
            + ([world.entry(path)] if present else [])}
    got = world.run(tocs, review)
    assert isinstance(got, Shipped), got.message
    assert ("FFmpeg/NOTICE.txt" in got.notices) == present


def test_a_component_verdict_of_leave_out_ships_neither_the_file_nor_its_notice(world):
    review = _qt_world(world, {"PySide6/Qt/lib/libavcodec.61.dylib": b"ffmpeg"})
    text = review.read_text(encoding="utf-8")
    old = '"avcodec" = { "verdict" = "ship", "component" = "FFmpeg" }'
    assert old in text
    review.write_text(text.replace(old, old.replace("\"ship\"", "\"leave_out\"")), encoding="utf-8")
    got = world.run({"binaries": [world.entry("PySide6/QtCore.abi3.so"),
                                  world.entry("PySide6/Qt/lib/libavcodec.61.dylib")]}, review)
    assert isinstance(got, Shipped), got.message
    assert "PySide6/Qt/lib/libavcodec.61.dylib" not in got.dests
    assert "FFmpeg/NOTICE.txt" not in got.notices


APP_SOURCES = [
    "from PySide6.QtMultimedia import QMediaPlayer", "import PySide6.QtMultimedia",
    "from PySide6 import QtMultimedia", "from PySide6 import QtCore, QtMultimedia",
    "from PySide6 import (\n    QtMultimedia,\n)", "if True:\n    from PySide6.QtMultimedia import X",
    "try:\n    from PySide6.QtMultimedia import X\nexcept ImportError:\n    pass",
    "import PySide6.QtMultimedia as qm", "x = 1; import PySide6.QtMultimedia",
    "import importlib; importlib.import_module('PySide6.QtMultimedia')",
    "M = __import__('PySide6.QtMultimedia')", "from PySide6 import QtMultimediaWidgets",
    "import PySide6.QtMultimediaWidgets", "from PySide6.QtMultimediaWidgets import QVideoWidget",
    "# from PySide6.QtMultimedia import X", "s = '''\nfrom PySide6.QtMultimedia import X\n'''"]


@pytest.mark.parametrize("source", APP_SOURCES + ["latin-1"], ids=range(len(APP_SOURCES) + 1))
def test_the_build_reads_no_app_source(world, source):
    """Whatever the app's source says, with no FFmpeg file collected no FFmpeg notice ships and
    nothing is raised; one FFmpeg file collected with no such source ships it."""
    module = world.app / "swi3s_studio" / "m.py"
    if source == "latin-1":
        module.write_bytes(b"# -*- coding: latin-1 -*-\nx = '\xe9'\n")
    else:
        module.write_text(source + "\n", encoding="utf-8")
    review = _qt_world(world, {"PySide6/Qt/lib/libavcodec.61.dylib": b"ffmpeg"})
    got = world.run({"binaries": [world.entry("PySide6/QtCore.abi3.so")]}, review)
    assert isinstance(got, Shipped), got.message
    assert "FFmpeg/NOTICE.txt" not in got.notices
    module.unlink()
    got = world.run({"binaries": [world.entry("PySide6/Qt/lib/libavcodec.61.dylib")]}, review)
    assert isinstance(got, Shipped) and "FFmpeg/NOTICE.txt" in got.notices


# ------------------------------------------------------------- PyInstaller and entry shapes

@pytest.mark.parametrize("reviewed", [True, False])
def test_pyinstaller_is_always_an_owner(world, reviewed):
    """PyInstaller's loader is in every bundle: with none of its files in the TOCs, its declared
    licence ships when reviewed and the build stops when not. A run-time hook of another
    distribution in `a.scripts` makes that distribution an owner."""
    dist_info(world.site, "pyinstaller-hooks-contrib", "2026.1",
              {"_pyinstaller_hooks_contrib/rthooks/pyi_rth_y.py": b""},
              license_files={"LICENSE": b"Apache-2.0 hooks"})
    review = world.review(["pyinstaller-hooks-contrib"])
    if not reviewed:
        text = review.read_text(encoding="utf-8")
        assert '[distribution."pyinstaller"]\n' in text
        review.write_text(text.replace('[distribution."pyinstaller"]\n',
                                       '[distribution."pyinstaller-unreviewed"]\n'), encoding="utf-8")
    got = world.run({"scripts": [world.entry("_pyinstaller_hooks_contrib/rthooks/pyi_rth_y.py",
                                             "PYSOURCE")]}, review)
    if reviewed:
        assert isinstance(got, Shipped), got.message
        assert "PyInstaller bootloader exception" in got.notice_texts()
        assert "Apache-2.0 hooks" in got.notice_texts()
    else:
        _stop_naming(got, "pyinstaller", "not reviewed")


SHAPES = ["base-library", "other-generated", "link-to-owned", "dangling-link", "link-left-out",
          "framework-chain", "link-to-directory", "link-to-left-out-directory", "link-cycle",
          "script", "zipped-data"]
FW = "PySide6/Qt/lib/QtCore.framework"


@pytest.mark.parametrize("shape", SHAPES)
def test_every_forwarded_entry_shape_has_an_owner(world, shape):
    work = world.tmp / "build"
    work.mkdir(exist_ok=True)
    dist_info(world.site, "pyside6-essentials", "6.11.1",
              {"PySide6/Qt/lib/QtQuick.framework/Versions/A/QtQuick": b"q",
               f"{FW}/Versions/A/QtCore": b"c", f"{FW}/Versions/A/Resources/Info.plist": b"p"},
              meta=(QT_LICENCE,))
    review = world.review(distribution={"pyside6-essentials": {
        "fingerprints": [fingerprint(world.site, "pyside6-essentials")], "declared": False,
        "held": ["Qt-for-Python/NOTICE.txt"], "qt": True}}, qt={"QtCore": "ship",
                                                                 "QtQuick": "leave_out"})
    core = "PySide6/Qt/lib/QtCore.framework/Versions/A/QtCore"
    quick = "PySide6/Qt/lib/QtQuick.framework/Versions/A/QtQuick"
    tocs = {"binaries": [world.entry(core)]}
    if shape in ("base-library", "other-generated"):
        name = "base_library.zip" if shape == "base-library" else "generated.bin"
        (work / name).write_bytes(b"zip")
        tocs["datas"] = [(name, str(work / name), "DATA")]
    elif shape == "link-to-owned":
        tocs["binaries"].append(("PySide6/Qt/lib/QtCore.framework/QtCore", "Versions/A/QtCore",
                                 "SYMLINK"))
    elif shape == "dangling-link":
        tocs["binaries"].append(("PySide6/Qt/lib/QtGui.framework/QtGui", "Versions/A/QtGui",
                                 "SYMLINK"))
    elif shape == "link-left-out":
        tocs["binaries"] += [world.entry(quick), ("PySide6/Qt/lib/QtQuick.framework/QtQuick",
                                                  "Versions/A/QtQuick", "SYMLINK")]
    elif shape == "framework-chain":
        tocs["datas"] = [world.entry(f"{FW}/Versions/A/Resources/Info.plist", "DATA")]
        tocs["binaries"] += [(f"{FW}/Versions/Current", "A", "SYMLINK"),
                             (f"{FW}/QtCore", "Versions/Current/QtCore", "SYMLINK"),
                             (f"{FW}/Resources", "Versions/Current/Resources", "SYMLINK")]
    elif shape == "link-to-directory":
        tocs["binaries"].append((f"{FW}/Versions/Current", "A", "SYMLINK"))
    elif shape == "link-to-left-out-directory":
        tocs["binaries"] += [world.entry(quick), ("PySide6/Qt/lib/QtQuick.framework/Versions/Current",
                                                  "A", "SYMLINK")]
    elif shape == "link-cycle":
        tocs["binaries"] += [(f"{FW}/One", "Two/QtCore", "SYMLINK"), (f"{FW}/Two", "One", "SYMLINK")]
    elif shape == "script":
        tocs["scripts"] = [world.entry("PyInstaller/loader/pyimod01_archive.py", "PYSOURCE")]
    else:
        tocs["zipped_data"] = [world.entry("PyInstaller/bootloader/run", "ZIPFILE")]
    got = world.run(tocs, review)
    stops = {"other-generated": "generated.bin", "dangling-link": "unshipped file",
             "link-cycle": "a link cycle"}
    if shape in stops:
        _stop_naming(got, stops[shape])
        return
    assert isinstance(got, Shipped), got.message
    links = {e[0] for e in tocs["binaries"] if e[2] == "SYMLINK"}
    if shape in ("link-left-out", "link-to-left-out-directory"):
        assert not any("QtQuick" in d for d in got.dests), sorted(got.dests)
    elif links:
        assert links <= got.dests, sorted(links - got.dests)
    if shape == "base-library":
        assert "Python/LICENSE.txt" in got.notices


# --------------------------------------------------------------- the environment

@pytest.mark.parametrize("extra", [0, 1], ids=["LINK_HOPS-links", "one-more"])
def test_a_chain_of_link_hops_links_resolves_and_a_longer_one_stops(world, extra):
    n = bundle_notices().LINK_HOPS + extra
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"}, license_files={"LICENSE": b"MIT"})
    links = [(f"lib_a/L{i}", f"L{i + 1}", "SYMLINK") for i in range(n - 1)]
    links.append((f"lib_a/L{n - 1}", "core.so", "SYMLINK"))
    got = world.run({"binaries": [world.entry("lib_a/core.so"), *links]}, world.review(["lib-a"]))
    if extra:
        _stop_naming(got, "lib_a/L0: a link cycle")
    else:
        assert isinstance(got, Shipped), got.message
        assert {e[0] for e in links} <= got.dests


@pytest.mark.parametrize("env_inside", [False, True], ids=["env-outside", "env-inside"])
@pytest.mark.parametrize("root_core", [False, True], ids=["no-root-core", "root-core"])
@pytest.mark.parametrize("egg_info", [False, True], ids=["no-egg-info", "egg-info"])
def test_checkout_artefacts_are_not_the_environment(world, monkeypatch, egg_info, root_core,
                                                    env_inside):
    """An egg-info the checkout's own build left, and the checkout on sys.path, are never the
    environment; a decode core built at the checkout root stops the build, naming it; a build
    environment inside the checkout is the environment."""
    co = world.app
    monkeypatch.syspath_prepend(str(co))
    if egg_info:
        (co / "swi3s_studio.egg-info").mkdir()
        (co / "swi3s_studio.egg-info" / "PKG-INFO").write_text(
            "Metadata-Version: 2.1\nName: swi3s-studio\nVersion: 3.3.1\n")
    site = co / "build-env" / "site-packages" if env_inside else world.tmp / "env"
    dist_info(site, "lib-a", "1.0", {"lib_a/core.so": b"so"}, license_files={"LICENSE": b"MIT"})
    sites = [world.site, site]
    tocs = {"binaries": [("lib_a/core.so", str(site / "lib_a" / "core.so"), "BINARY")]}
    if root_core:
        (co / "swi3score.cpython-311-darwin.so").write_bytes(b"core")
        tocs["binaries"].append(("swi3score.cpython-311-darwin.so",
                                 str(co / "swi3score.cpython-311-darwin.so"), "BINARY"))
    review = world.review()
    review.write_text(review.read_text() + "\n[distribution.lib-a]\nfingerprints = [\""
                      + fingerprint(site, "lib-a") + "\"]\n")
    got = world.run(tocs, review, sites=sites)
    if root_core:
        _stop_naming(got, "swi3score.cpython-311-darwin.so", "checkout's own build")
        assert "swi3s-studio" not in got.message
    else:
        assert isinstance(got, Shipped), got.message
        assert "lib-a/LICENSE" in got.notices


REQUIREMENT_LINES = {
    "-r other.txt": False, "-c constraints.txt": False, "-e .": False,
    "https://example.invalid/x.whl": False,
    "numpy @ https://example.invalid/numpy-2.0-py3-none-any.whl": True,
    'numpy [extra] >= 1 ; python_version >= "3"': True, "# a comment": True, "": True,
    'notinstalled ; python_version < "3"': True, "notinstalled": False,
    'notinstalled ; python_version >= "3"': False}


@pytest.mark.parametrize("line", REQUIREMENT_LINES, ids=range(len(REQUIREMENT_LINES)))
def test_runtime_requirements_use_the_requirement_grammar(world, line):
    (world.app / "requirements.txt").write_text(f"numpy>=1\n{line}\n", encoding="utf-8")
    got = world.run({}, world.review(interpreter=False))
    if REQUIREMENT_LINES[line]:
        assert isinstance(got, Shipped), got.message
    elif line.startswith("notinstalled"):
        _stop_naming(got, "runtime requirement not installed: notinstalled")
    else:
        _stop_naming(got, line)


@pytest.mark.parametrize("marker", ["extra == 't'", "extra=='t'",
                                    "extra == 't' and python_version >= '3'"])
def test_no_requires_dist_is_parsed_by_hand(world, marker):
    """An optional dependency of a requirement, installed and not collected, has no effect."""
    dist_info(world.site, "lib-a", "1.0", {"lib_a/x.py": b""}, license_files={"LICENSE": b"MIT"},
              meta=(f"Requires-Dist: lib-b ; {marker}",))
    dist_info(world.site, "lib-b", "1.0", {"lib_b/x.py": b""})
    (world.app / "requirements.txt").write_text("lib-a\n", encoding="utf-8")
    got = world.run({}, world.review(interpreter=False))
    assert isinstance(got, Shipped), got.message


def test_a_requirement_installed_only_in_the_base_interpreter_stops(world):
    """The base interpreter's site directory, which the build interpreter does not import from,
    is not the environment: a requirement installed there alone is not installed."""
    dist_info(world.purelib, "basereq", "1.0", {"basereq/__init__.py": b""})
    (world.app / "requirements.txt").write_text("numpy>=1\nbasereq>=1\n", encoding="utf-8")
    got = world.run({}, world.review())
    _stop_naming(got, "runtime requirement not installed: basereq")


@pytest.mark.parametrize("imported", [True, False])
def test_a_site_directory_is_one_the_interpreter_imports_from(monkeypatch, tmp_path, imported):
    import site
    monkeypatch.setattr(site, "getsitepackages", lambda prefixes=None: [str(tmp_path)])
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setattr(sys, "path", [str(tmp_path)] if imported else [])
    assert bundle_notices().site_dirs() == ([str(tmp_path)] if imported else [])


def test_a_base_site_file_without_record_is_not_the_interpreters(world):
    (world.purelib / "stray").mkdir()
    (world.purelib / "stray" / "x.so").write_bytes(b"x")
    got = world.run({"binaries": [("stray/x.so", str(world.purelib / "stray" / "x.so"),
                                   "BINARY")]}, world.review())
    _stop_naming(got, "no owner", "x.so")


# ---------------------------------------------------------------- Qt verdicts

# One module, plugin, QML folder or translation in its macOS, Windows and Linux wheel spellings.
QT_FORMS = {
    "plugin platforms-cocoa": ("PySide6/Qt/plugins/platforms/libqcocoa.dylib",) * 3,
    "plugin lottie": ("PySide6/Qt/plugins/vectorimageformats/libqlottievectorimage.dylib",
                      "PySide6\\plugins\\vectorimageformats\\qlottievectorimage.dll",
                      "PySide6/Qt/plugins/vectorimageformats/libqlottievectorimage.so"),
    "plugin vkb": ("PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.dylib",
                   "PySide6\\plugins\\platforminputcontexts\\qtvirtualkeyboardplugin.dll",
                   "PySide6/Qt/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so"),
    "qml QtQuick": ("PySide6/Qt/qml/QtQuick/Controls/qmldir", "PySide6\\qml\\QtQuick\\Controls\\qmldir",
                    "PySide6/Qt/qml/QtQuick/Controls/qmldir"),
    "translation": ("PySide6/Qt/translations/qtvirtualkeyboard_de.qm",
                    "PySide6\\translations\\qtvirtualkeyboard_de.qm",
                    "PySide6/Qt/translations/qtvirtualkeyboard_de.qm"),
    "module VirtualKeyboard": ("PySide6/Qt/lib/QtVirtualKeyboard.framework/Versions/A/QtVirtualKeyboard",
                               "PySide6\\Qt6VirtualKeyboard.dll",
                               "PySide6/Qt/lib/libQt6VirtualKeyboard.so.6"),
    "module VirtualKeyboardSettings": (
        "PySide6/Qt/lib/QtVirtualKeyboardSettings.framework/Versions/A/QtVirtualKeyboardSettings",
        "PySide6\\Qt6VirtualKeyboardSettings.dll", "PySide6/Qt/lib/libQt6VirtualKeyboardSettings.so.6"),
    "binding": ("PySide6/QtCore.abi3.so", "PySide6\\QtCore.pyd", "PySide6/QtCore.abi3.so"),
    "ffmpeg": ("PySide6/Qt/lib/libavcodec.61.dylib", "PySide6\\avcodec-61.dll",
               "PySide6/Qt/lib/libavcodec.so.61"),
    "versioned libpyside6": ("PySide6/libpyside6.abi3.6.11.dylib", "PySide6\\pyside6.abi3.dll",
                             "PySide6/libpyside6.abi3.so.6.11"),
    "versioned libpyside6qml": ("PySide6/libpyside6qml.abi3.6.11.dylib",
                                "PySide6\\pyside6qml.abi3.dll", "PySide6/libpyside6qml.abi3.so.6.11"),
    "tool Designer": ("PySide6/Designer.app/Contents/MacOS/Designer", "PySide6\\designer.exe",
                      "PySide6/designer"),
    "tool Designer resource": ("PySide6/Designer.app/Contents/Resources/designer.icns",
                               "PySide6\\designer.exe", "PySide6/designer"),
    "tool Assistant": ("PySide6/Assistant.app/Contents/MacOS/Assistant", "PySide6\\assistant.exe",
                       "PySide6/assistant"),
    "tool lupdate": ("PySide6/lupdate", "PySide6\\lupdate.exe", "PySide6/lupdate"),
    "tool WebEngineProcess": (
        "PySide6/Qt/lib/QtWebEngineCore.framework/Versions/A/Helpers/QtWebEngineProcess.app/Contents/"
        "MacOS/QtWebEngineProcess", "PySide6\\QtWebEngineProcess.exe",
        "PySide6/Qt/libexec/QtWebEngineProcess"),
    "tool rcc": ("PySide6/Qt/libexec/rcc", "PySide6\\rcc.exe", "PySide6/Qt/libexec/rcc"),
    "top-level file": ("PySide6/__init__.py", "PySide6\\__init__.py", "PySide6/__init__.py"),
}


def _respelled(path):
    """A macOS PySide6 wheel path in its Windows and Linux spellings: modules, plugins, QML,
    translations, versioned libraries at the top or under Qt/lib, and tools (app bundles,
    executables at the top and under Qt/libexec)."""
    parts = path.split("/")
    name = parts[-1]
    for p in parts[1:-1]:
        if p.endswith(".app"):
            tool = p[:-len(".app")]
            return f"PySide6/{tool.lower()}.exe", f"PySide6/Qt/libexec/{tool}"
    for p in parts:
        if p.endswith(".framework"):
            mod = p[:-len(".framework")].replace("Qt", "Qt6", 1)
            return f"PySide6/{mod}.dll", f"PySide6/Qt/lib/lib{mod}.so.6"
    if (len(parts) == 2 or parts[1:3] == ["Qt", "libexec"]) and "." not in name:
        return f"PySide6/{name}.exe", path
    if len(parts) == 2 and name.startswith("lib") and name.endswith(".dylib"):
        stem, _, version = name[3:-len(".dylib")].partition(".abi3.")
        return f"PySide6/{stem}.abi3.dll", f"PySide6/lib{stem}.abi3.so.{version}"
    if parts[1:2] == ["Qt"] and parts[2:3] in (["plugins"], ["qml"], ["translations"]):
        win = "/".join(["PySide6"] + parts[2:])
        if name.endswith(".dylib"):
            stem = name[3:-len(".dylib")] if name.startswith("lib") else name[:-len(".dylib")]
            return win[:-len(name)] + stem + ".dll", path[:-len(".dylib")] + ".so"
        return win, path
    if parts[1:3] == ["Qt", "lib"] and name.startswith("lib") and name.endswith(".dylib"):
        stem, _, version = name[3:-len(".dylib")].partition(".")
        return (f"PySide6/{stem}-{version}.dll" if version else f"PySide6/{stem}.dll",
                f"PySide6/Qt/lib/lib{stem}.so" + (f".{version}" if version else ""))
    return path, path


def _installed_qt_paths():
    from bundle_shapes import DEV_SITES
    out = []
    for s in DEV_SITES:
        for info in Path(s).glob("pyside6*.dist-info"):
            dist = bundle_notices()._read_dist(s, str(info))
            out += [p for p, _h in dist.rows if p.startswith("PySide6/")]
    return sorted(set(out))


def _fold_case(monkeypatch, where):
    """`os.path.normcase` folding case, as it does on Windows. The build opens the folded path,
    so this holds only where the filesystem under `where` folds case too, as Windows' does;
    elsewhere the test skips."""
    (where / "Case-Probe").touch()
    if not (where / "case-probe").exists():
        pytest.skip("folding case needs a case-insensitive filesystem")
    monkeypatch.setattr(os.path, "normcase", lambda s: os.fspath(s).lower())


def test_qt_keys_are_the_same_on_every_platform(world, monkeypatch):
    """Every file of the installed Qt wheels gets a key, and its Windows and Linux spellings get
    the same one; so does each of the named forms, whichever wheels are installed. The build
    keys each spelling of a named form as written, also where `os.path.normcase` folds case."""
    qt_key = bundle_notices().qt_key
    differ = [(what, [qt_key(f) for f in forms]) for what, forms in QT_FORMS.items()
              if len({qt_key(f) for f in forms}) != 1]
    for path in _installed_qt_paths():
        keys = [qt_key(path), *(qt_key(f) for f in _respelled(path))]
        if len(set(keys)) != 1:
            differ.append((path, keys))
    assert not differ, f"{len(differ)} differ by platform: {differ[:10]}"
    _fold_case(monkeypatch, world.tmp)
    paths = sorted({f.replace("\\", "/") for forms in QT_FORMS.values() for f in forms})
    dist_info(world.site, "pyside6-essentials", "6.11.1", {p: b"q" for p in paths},
              meta=(QT_LICENCE,))
    review = world.review(distribution={"pyside6-essentials": {
        "fingerprints": [fingerprint(world.site, "pyside6-essentials")], "declared": False,
        "held": ["Qt-for-Python/NOTICE.txt"], "qt": True}},
        qt={qt_key(forms[0]): "ship" for forms in QT_FORMS.values()})
    got = world.run({"binaries": [world.entry(p) for p in paths]}, review)
    assert isinstance(got, Shipped), got.message
    assert set(paths) <= got.dests


QT_KEYS = {  # one path per rule of qt_key's docstring, in its order
    "PySide6_Essentials-6.11.1.dist-info/licenses/LicenseRef-Qt-Commercial.txt":
        "files/dist-info-licenses",
    "PySide6_Addons-6.11.1.dist-info\\licenses\\LICENSE": "files/dist-info-licenses",
    "PySide6_Essentials-6.11.1.dist-info/METADATA": "files/dist-info",
    "PySide6_Addons-6.11.1.dist-info\\RECORD": "files/dist-info",
    "PySide6/Designer.app/Contents/MacOS/Designer": "tools/designer",
    "PySide6/Qt/lib/QtCore.framework/Versions/A/QtCore": "QtCore",
    "PySide6/Qt/plugins/platforms/libqcocoa.dylib": "plugins/platforms/qcocoa",
    "PySide6/plugins/styles/README": "plugins/styles/README",
    "PySide6/Qt/qml/QtQuick/Controls/qmldir": "qml/QtQuick",
    "PySide6/translations/qtbase_pt_BR.qm": "translations/qtbase",
    "PySide6/Qt/lib/libQt6Core.so.6": "QtCore",
    "PySide6/designer.exe": "tools/designer",
    "PySide6/Qt/libexec/rcc": "tools/rcc",
    "PySide6/Qt": "tools/qt",
    "PySide6/QtCore.pyi": "QtCore",
    "PySide6/Qt/resources/icudtl.dat": "files/resources",
    "PySide6/__init__.py": "files/PySide6",
    "PySide6/Qt/qt.conf": "files/PySide6",
}


def test_qt_key_gives_each_rule_its_key():
    """Each rule of `qt_key`, and the review record ships a Qt wheel's dist-info files but none
    of its licence files."""
    import tomllib
    qt_key = bundle_notices().qt_key
    assert {p: qt_key(p) for p in QT_KEYS} == QT_KEYS
    with open(ROOT / "tools" / "bundle_review.toml", "rb") as f:
        qt = tomllib.load(f)["qt"]
    assert qt["files/dist-info"] == "ship"
    assert qt["files/dist-info-licenses"] == "leave_out"


LEFT_OUT = ["module VirtualKeyboard", "module VirtualKeyboardSettings", "plugin vkb", "qml QtQuick",
            "tool Designer"]


@pytest.mark.parametrize("platform", [0, 1, 2], ids=["mac", "win", "linux"])
@pytest.mark.parametrize("what", LEFT_OUT)
def test_left_out_qt_components_are_removed_on_every_platform(world, monkeypatch, what, platform):
    """Each spelling of a left-out file is removed; the Windows one also where
    `os.path.normcase` folds case."""
    if platform == 1:
        _fold_case(monkeypatch, world.tmp)
    path = QT_FORMS[what][platform].replace("\\", "/")
    dist_info(world.site, "pyside6-essentials", "6.11.1", {path: b"q", "PySide6/QtCore.abi3.so": b"c"},
              meta=(QT_LICENCE,))
    key = bundle_notices().qt_key(path)
    review = world.review(distribution={"pyside6-essentials": {
        "fingerprints": [fingerprint(world.site, "pyside6-essentials")], "declared": False,
        "held": ["Qt-for-Python/NOTICE.txt"], "qt": True}}, qt={"QtCore": "ship", key: "leave_out"})
    got = world.run({"binaries": [world.entry(path), world.entry("PySide6/QtCore.abi3.so")]}, review)
    assert isinstance(got, Shipped), got.message
    assert path not in got.dests and "PySide6/QtCore.abi3.so" in got.dests


UNCLASSIFIED = {"framework": "PySide6/Qt/lib/QtLottie.framework/Versions/A/QtLottie",
                "plugin": "PySide6/Qt/plugins/vectorimageformats/libqlottievectorimage.dylib",
                "qml": "PySide6/Qt/qml/QtLottie/qmldir",
                "translation": "PySide6/Qt/translations/qtnewcatalogue_fr.qm",
                "library": "PySide6/Qt/lib/libQt6Lottie.so.6",
                "binding-stub": "PySide6/QtLottie.pyi", "files": "PySide6/newfolder/data.bin"}


@pytest.mark.parametrize("kind", UNCLASSIFIED)
def test_an_unclassified_qt_file_stops_the_build(world, kind):
    path = UNCLASSIFIED[kind]
    dist_info(world.site, "pyside6-addons", "6.11.1", {path: b"q"}, meta=(QT_LICENCE,))
    review = world.review(distribution={"pyside6-addons": {
        "fingerprints": [fingerprint(world.site, "pyside6-addons")], "declared": False,
        "held": ["Qt-for-Python/NOTICE.txt"], "qt": True}}, qt={"QtCore": "ship"})
    got = world.run({"binaries": [world.entry(path)]}, review)
    _stop_naming(got, "no verdict", repr(bundle_notices().qt_key(path)))


# ------------------------------------------------------------ the record and the readers

RECORD_FAULTS = {
    "unknown table": ("[distributions.x]\nfingerprints = []\n", "unknown table"),
    "unknown field": ("[distribution.x]\nfingerprint = []\n", "unknown field 'fingerprint'"),
    "not a table": ("[distribution]\nx = 1\n", "is not a table"),
    "held missing": ('[distribution.x]\nheld = ["x/NONE.txt"]\n', "no held notice 'x/NONE.txt'"),
    "component field": ('[interpreter.i.component.c]\nfile = []\n', "unknown field 'file'"),
    "verdict": ('[qt]\nQtCore = "keep"\n', "verdict 'keep'"),
    "component missing": ('[qt]\nQtCore = { verdict = "ship", component = "X" }\n',
                          "component 'X' has no table"),
}


@pytest.mark.parametrize("fault", RECORD_FAULTS)
def test_a_faulty_review_record_is_refused_naming_the_fault(tmp_path, fault):
    text, words = RECORD_FAULTS[fault]
    (tmp_path / "r.toml").write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit, match=words.replace("(", r"\(")):
        bundle_notices().load_review(tmp_path / "r.toml", ROOT)


def test_a_notice_destination_outside_licenses_or_shipped_twice_stops(world):
    """A held name climbing out of licenses/, and two owners' notices at one destination."""
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"},
              license_files={"LICENSE": b"MIT"})
    dist_info(world.site, "lib-b", "1.0", {"lib_b/core.so": b"so"})
    review = world.review([{"lib-a": {"held": ["../registers.json"]}},
                           {"lib-b": {"held": ["FFmpeg/NOTICE.txt"]}}],
                          component={"F": {"notices": ["FFmpeg/NOTICE.txt"]}},
                          qt={"QtCore": {"verdict": "ship", "component": "F"}})
    (world.app / "data" / "registers.json").write_text("{}", encoding="utf-8")
    got = world.run({"binaries": [world.entry("lib_a/core.so"), world.entry("lib_b/core.so")]},
                    review)
    _stop_naming(got, "leaves licenses/")
    assert "two notices ship to licenses/FFmpeg/NOTICE.txt" not in got.message
    bn = bundle_notices()
    problems: list[str] = []
    notices = {"x/N.txt": "/one"}
    bn._merge(notices, {"x/N.txt": "/two"}, problems)
    assert problems == ["two notices ship to licenses/x/N.txt"]


def test_a_decode_core_of_another_version_stops(world):
    dist_info(world.site, "swi3score", "0.0.1", {"swi3score.so": b"so"},
              license_files={"LICENSE.md": b"SWI3S"})
    review = world.review(distribution={"swi3score": {"built_here": True}})
    _stop_naming(world.run({"binaries": [world.entry("swi3score.so")]}, review),
                 "0.0.1", NATIVE_VERSION)


def test_pyinstaller_not_installed_from_a_distribution_stops(world, tmp_path):
    loose = tmp_path / "loose" / "PyInstaller"
    loose.mkdir(parents=True)
    (loose / "__init__.py").write_text("", encoding="utf-8")
    review = world.review(interpreter=False)
    for gone in [*world.site.glob("pyinstaller-*.dist-info"), world.site / "PyInstaller"]:
        shutil.rmtree(gone)
    got = world.run({}, review, sites=[world.site, tmp_path / "loose"])
    _stop_naming(got, "listed by no installed distribution's RECORD")


def test_a_mach_o_whose_load_commands_overrun_is_refused():
    image = bytearray(_macho(b"/r/lib/x.dylib", b"code", b"sig"))
    image[20:24] = (8).to_bytes(4, "little")             # sizeofcmds shorter than the commands
    with pytest.raises(ValueError, match="past the load-command area"):
        bundle_notices()._located(bytes(image), b"/r")


@pytest.mark.parametrize("wide", [False, True], ids=["fat", "fat64"])
def test_a_universal_mach_o_reads_the_same_at_two_roots(wide):
    def fat(root):
        thin = _macho(root + b"/lib/x.dylib", b"CODE" * 16, root[-1:] * 8)
        step = 32 if wide else 20
        off = 8 + step
        arch = (bytes(8) + (off.to_bytes(8, "big") + len(thin).to_bytes(8, "big") + bytes(8)
                            if wide else off.to_bytes(4, "big") + len(thin).to_bytes(4, "big")
                            + bytes(4)))
        return (b"\xca\xfe\xba\xbf" if wide else b"\xca\xfe\xba\xbe") + (1).to_bytes(4, "big") \
            + arch + thin
    located = bundle_notices()._located
    assert located(fat(b"/one"), b"/one") == located(fat(b"/a/longer/two"), b"/a/longer/two")


def test_the_host_library_directories_are_the_loaders(monkeypatch):
    """The running platform's directories exist; on Linux they are the loader's trusted
    directories and those of its cache outside `/usr/local` and `/opt`, and the trusted ones
    alone without ldconfig. The faked Linux reads Linux paths, so it runs where paths are POSIX."""
    bn = bundle_notices()
    assert any(os.path.isdir(d) for d in bn.system_library_dirs())
    if os.path is not posixpath:
        return
    sys.path.insert(0, str(ROOT / "tools"))
    import proctree
    monkeypatch.setattr(sys, "platform", "linux")
    ran = proctree.Run(["ldconfig", "-p"], 0,
                       "\tlibxcb.so.1 (libc6) => /usr/lib/host-gnu/libxcb.so.1\n"
                       "\tlibfoo.so.1 (libc6) => /usr/local/lib/x86_64/libfoo.so.1\n"
                       "\tlibbar.so.1 (libc6) => /opt/vendor/lib/libbar.so.1\n", "", False, b"")
    monkeypatch.setattr(proctree, "run", lambda *a, **k: ran)
    got = bn.system_library_dirs()
    assert os.path.normcase(os.path.realpath("/usr/lib/host-gnu")) in got
    assert not [d for d in got if "local" in d or "opt" in d], got

    def missing(*a, **k):
        raise FileNotFoundError("ldconfig")
    monkeypatch.setattr(proctree, "run", missing)
    got = bn.system_library_dirs()
    assert os.path.normcase(os.path.realpath("/usr/lib")) in got and len(got) == 4


def test_a_library_installed_locally_is_not_a_system_library(world, monkeypatch):
    """`/usr/local` and `/opt` hold locally or separately installed software: a library
    collected from there is not left to the host but needs an owner, on macOS and Linux alike,
    whatever the loader's cache lists. The faked Linux reads Linux paths, so it runs where
    paths are POSIX."""
    bn = bundle_notices()
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    import proctree  # imported, with its platform's process library, before the platform is faked
    ran = proctree.Run(["ldconfig", "-p"], 0, "\tlibfoo.so.1 (libc6) => /usr/local/lib/libfoo.so.1\n"
                       "\tlibbar.so.1 (libc6) => /opt/vendor/lib/libbar.so.1\n"
                       "\tlibbaz.so.1 (libc6) => /opt/homebrew/lib/libbaz.so.1\n", "", False, b"")
    monkeypatch.setattr(proctree, "run", lambda *a, **k: ran)
    for platform in ("darwin", "linux") if os.path is posixpath else ("darwin",):
        with monkeypatch.context() as m:
            m.setattr(sys, "platform", platform)
            got = bn.system_library_dirs()
        assert not [d for d in got if "local" in d or "opt" in d], (platform, got)
        assert os.path.normcase(os.path.realpath("/usr/lib")) in got
    for src in ("/usr/local/lib/libfoo.1.dylib", "/opt/homebrew/lib/libfoo.1.dylib",
                "/opt/vendor/lib/libbar.so.1"):
        got = world.run({"binaries": [("libfoo.1.dylib", src, "BINARY")]}, world.review())
        _stop_naming(got, "no owner", src)


@pytest.mark.parametrize("where", path_forms.folder_params("plain", "co[1]", "co*", "co?x"))
def test_the_wheel_and_the_bundle_carry_the_same_data(world, where):
    """The bundle's app data is exactly what a wheel's [tool.setuptools] tables carry, at the
    checkout's paths, plus LICENSE.md, from a checkout whose path is plain or holds glob
    characters; both sets are read at that path."""
    from test_release_gate import wheel_files
    moved = world.tmp / where / "checkout"
    moved.parent.mkdir()
    shutil.move(str(world.app), str(moved))
    world.app = moved
    wheel = wheel_files(world.app)
    got = world.run({}, world.review(interpreter=False))
    assert isinstance(got, Shipped), got.message
    bundle = {d for d in got.dests if not d.startswith("licenses/")}
    assert bundle == wheel | {"./LICENSE.md"}, sorted(bundle ^ wheel)


@pytest.mark.parametrize("reader", ["requirements", "review"])
@pytest.mark.parametrize("kind", fault_fs.READ_FAULTS)
def test_an_unreadable_build_input_stops_with_its_os_error(tmp_path, monkeypatch, kind, reader):
    """The requirements file and the review record, unreadable: the reader raises the OS error
    that names the file, so the build stops."""
    if kind in ("no_permission", "dangling_link", "link_loop") and (
            os.name == "nt" or os.geteuid() == 0):
        pytest.skip("POSIX file modes and links, not as root")
    path, error, number = fault_fs.unreadable(kind, tmp_path)
    bn = bundle_notices()
    with pytest.raises(error) as got:
        if reader == "requirements":
            bn.requirement_problems(path, None)
        else:
            bn.load_review(path, ROOT)
    assert got.value.errno == number and got.value.filename == path


@pytest.mark.parametrize("fault", ["dist-info", "interpreter-folder", "record-not-utf8",
                                   "no-record"])
def test_an_unreadable_environment_input_stops_naming_it(world, fault):
    """A dist-info or an interpreter folder that cannot be read raises the OS error naming it, a
    RECORD that is not UTF-8 stops the build naming it, and a dist-info without a RECORD is no
    distribution."""
    if fault in ("dist-info", "interpreter-folder") and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("POSIX file modes, not as root")
    dist_info(world.site, "lib-a", "1.0", {"lib_a/core.so": b"so"}, license_files={"LICENSE": b"MIT"})
    interpreter_root(world.interp, {"lib/extra/x.txt": b"x", "lib/own.so": b"o"})
    review = world.review(["lib-a"])
    info = next(world.site.glob("lib_a-*.dist-info"))
    victim = {"dist-info": info, "interpreter-folder": world.interp / "lib" / "extra"}.get(fault)
    if fault == "record-not-utf8":
        (info / "RECORD").write_bytes(b"\xff" + (info / "RECORD").read_bytes())
    elif fault == "no-record":
        (info / "RECORD").unlink()
    tocs = {"binaries": [world.entry("lib_a/core.so"),
                         ("own.so", str(world.interp / "lib" / "own.so"), "BINARY")]}
    if victim is not None:
        victim.chmod(0)
    try:
        if victim is not None:
            with pytest.raises(PermissionError) as got:
                world.run(tocs, review)
            assert os.path.realpath(got.value.filename).startswith(os.path.realpath(victim))
        elif fault == "record-not-utf8":
            _stop_naming(world.run(tocs, review), str(info.name), "RECORD", "not UTF-8")
        else:
            _stop_naming(world.run(tocs, review), "no owner", "core.so")
    finally:
        if victim is not None:
            victim.chmod(0o755)


@pytest.mark.parametrize("shipped", [True, False])
def test_an_interpreter_components_notices_ship_with_its_files(world, shipped):
    """A component of the interpreter (a folder or a file under its root) ships its notices
    exactly when one of its files ships."""
    interpreter_root(world.interp, {"lib/tk/libtk.dylib": b"tk", "lib/libother.dylib": b"o"})
    review = world.review(interpreter=False)
    name = bundle_notices().interpreter_name()
    review.write_text(review.read_text(encoding="utf-8") + (
        f'[interpreter."{name}"]\nfingerprints = ["{world.interp_fp()}"]\n'
        'notices = ["Python/LICENSE.txt"]\n'
        f'[interpreter."{name}".component.Tk]\nfiles = ["lib/tk/"]\n'
        'notices = ["FFmpeg/LGPL-2.1.txt"]\n'), encoding="utf-8")
    rel = "lib/tk/libtk.dylib" if shipped else "lib/libother.dylib"
    got = world.run({"binaries": [(rel, str(world.interp / rel), "BINARY")]}, review)
    assert isinstance(got, Shipped), got.message
    assert ("FFmpeg/LGPL-2.1.txt" in got.notices) == shipped


# ------------------------------------------------------------------ reading the environment

def test_a_record_that_is_not_utf8_stops_the_build_naming_it(tmp_path, monkeypatch):
    bn = bundle_notices()
    site = tmp_path / "site"
    info = dist_info(site, "broken", "1.0", {"broken/__init__.py": b""})
    (info / "RECORD").write_bytes(b"broken/__init__.py,sha256=\xff\xfe,0\n")
    monkeypatch.setattr(bn, "site_dirs", lambda: [str(site)])
    with pytest.raises(SystemExit) as exc:
        bn.read_environment(str(tmp_path))
    record = os.path.join(bn._real(site), info.name, "RECORD")   # the site dir in its real form
    assert str(exc.value.code).startswith(f"{record}: not UTF-8 (")


def test_a_dist_info_without_a_record_lists_no_file(tmp_path, monkeypatch):
    bn = bundle_notices()
    site = tmp_path / "site"
    dist_info(site, "kept", "1.0", {"kept/__init__.py": b""})
    bare = dist_info(site, "bare", "1.0", {"bare/__init__.py": b""})
    (bare / "RECORD").unlink()
    monkeypatch.setattr(bn, "site_dirs", lambda: [str(site)])
    env = bn.read_environment(str(tmp_path))
    assert sorted(env.dists) == ["kept"]
    assert not any(k.startswith("bare/") for k in env.by_file)


def test_a_requirements_line_that_is_no_requirement_is_a_problem(tmp_path):
    from types import SimpleNamespace
    req = tmp_path / "requirements.txt"
    req.write_text("numpy\n!! not one\n", encoding="utf-8")
    env = SimpleNamespace(dists={"numpy": object()})
    assert bundle_notices().requirement_problems(req, env) == [
        "requirements.txt:2: '!! not one' is not a requirement"]


def test_the_fingerprint_of_a_root_that_cannot_be_listed_raises_naming_it(tmp_path):
    gone = tmp_path / "gone"
    with pytest.raises(FileNotFoundError) as exc:
        bundle_notices().installation_fingerprint(str(gone))
    assert exc.value.filename == str(gone)


# ------------------------------------------------------------------ the bundle's version

def _bundle_arguments() -> dict[str, ast.expr]:
    """The keyword arguments of the spec's one BUNDLE call, as written."""
    tree = ast.parse((ROOT / "swi3s-studio.spec").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "BUNDLE"]
    assert len(calls) == 1, len(calls)
    return {k.arg: k.value for k in calls[0].keywords}


def test_the_bundle_version_is_the_packages_version(world):
    """BUNDLE's version (CFBundleShortVersionString) and its info_plist CFBundleVersion,
    evaluated in the spec as it ran, are the package's version on every platform; on macOS,
    BUNDLE received them."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"]["version"]
    got = world.run({}, world.review())
    assert isinstance(got, Shipped), got.message
    written = _bundle_arguments()
    assert {"version", "info_plist"} <= written.keys(), sorted(written)
    assert not isinstance(written["version"], ast.Constant), "a literal is a second version site"
    given = {k: eval(compile(ast.Expression(written[k]), "swi3s-studio.spec", "eval"), got.names)
             for k in ("version", "info_plist")}
    assert given["version"] == version
    assert given["info_plist"].get("CFBundleVersion") == version
    if sys.platform == "darwin":
        assert got.bundle is not None
        assert got.bundle["version"] == version
        assert got.bundle["info_plist"]["CFBundleVersion"] == version


def test_a_package_without_a_version_stops_the_build_naming_its_source(world):
    (world.app / "swi3s_studio" / "__init__.py").write_text('"""No version."""\n',
                                                           encoding="utf-8")
    _stop_naming(world.run({}, world.review()), "__init__.py", "assigns no __version__")
