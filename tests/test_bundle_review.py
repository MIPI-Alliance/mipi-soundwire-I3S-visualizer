"""The review record and the tools that read binaries for it: tools/bundle_review.toml is
consistent with the constraints and the installed files, every computed inventory item of a
reviewed owner installed here is covered, the inventory counts defined symbols only, and
tools/bundle_review.py prints what a review reads.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from bundle_shapes import DEV_SITES, ROOT, bundle_notices, dist_info
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

sys.path.insert(0, str(ROOT / "tools"))
import bundle_inventory as bi  # noqa: E402
import bundle_review as br  # noqa: E402

RECORD = ROOT / "tools" / "bundle_review.toml"


def _review():
    return bundle_notices().load_review(RECORD, ROOT)


def _pins() -> dict[str, str]:
    out = {}
    for line in (ROOT / "tools" / "bundle_constraints.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            req = Requirement(line)
            out[canonicalize_name(req.name)] = next(iter(req.specifier)).version
    return out


def _installed(name: str, entry: dict):
    """The distribution `name` installed here at a reviewed identity, else None."""
    bn = bundle_notices()
    for site in DEV_SITES:
        for info in Path(site).glob("*.dist-info"):
            dist = bn._read_dist(site, str(info))
            if dist.name == name and bn.payload_fingerprint(dist) in entry.get("fingerprints", []):
                return dist
    return None


def test_the_review_record_is_consistent():
    """Every reviewed distribution is pinned at one version and every pin is reviewed (a
    distribution built here is not pinned); every inventory target is a notice the owner ships
    or "-"; the decode core's pybind11 licence equals the installed pybind11's."""
    review, pins = _review(), _pins()
    reviewed = {n for n, e in review.distribution.items() if not e.get("built_here")}
    assert reviewed == set(pins), (sorted(reviewed - set(pins)), sorted(set(pins) - reviewed))
    bn = bundle_notices()
    for name, entry in review.distribution.items():
        dist = _installed(name, entry)
        ships = set(entry.get("held", [])) | {f"{name}/{p}" for p in entry.get("also", [])} | {"-"}
        if dist is not None and entry.get("declared", True):
            ships |= set(bn.declared_notices(dist)[0])
            assert dist.version == pins[name], (name, dist.version, pins[name])
        if entry.get("built_here"):
            ships |= {f"{name}/{p}" for p in ("LICENSE.md", "licenses/pybind11/LICENSE")}
        if dist is not None or entry.get("built_here"):
            unknown = sorted(set(entry.get("inventory", {})) - ships)
            assert not unknown, f"{name}: inventory targets it does not ship: {unknown}"
    held = (ROOT / "native" / "licenses" / "pybind11" / "LICENSE").read_text(encoding="utf-8")
    import pybind11
    installed = next(Path(pybind11.__file__).parent.parent.glob("pybind11-*.dist-info/licenses/LICENSE"))
    assert held.replace("\r\n", "\n") == installed.read_text(encoding="utf-8").replace("\r\n", "\n")


def _shipping_natives(dist, entry: dict, review) -> list[str]:
    files = [p for p, _h in dist.rows]
    if entry.get("qt"):
        bn = bundle_notices()

        def ships(p):
            v = review.qt.get(bn.qt_key(p))
            return (v.get("verdict") if isinstance(v, dict) else v) == "ship"
        files = [p for p in files if ships(p)]
    return bi.native_files(dist.site, files)


@pytest.mark.parametrize("name", sorted(_review().distribution))
def test_every_inventory_item_is_covered(name):
    """Each native file a reviewed distribution installed here would ship: every item of its
    computed inventory is in the entry's inventory, and a file whose inventory is not computable
    is covered by the entry's `inventory_source`. A reviewed owner not installed here at a
    reviewed identity is named as not checked."""
    review = _review()
    entry = review.distribution[name]
    dist = _installed(name, entry)
    if dist is None:
        pytest.skip(f"not checked here: {name} is not installed at a reviewed identity")
    covered = {i for items in entry.get("inventory", {}).values() for i in items}
    faults = []
    for rel in _shipping_natives(dist, entry, review):
        inv = bi.inventory(str(Path(dist.site) / rel))
        if inv is None:
            if not entry.get("inventory_source"):
                faults.append(f"{rel}: inventory not computable and no inventory_source")
            continue
        faults += [f"{rel}: {item} ({n} symbols) is not covered" for item, n in sorted(inv.items())
                   if item not in covered]
    assert not faults, faults


@pytest.mark.parametrize("name", sorted(_review().distribution))
def test_no_undeclared_notice_is_unaccounted_for(name):
    """The notice-name sweep's hits in a reviewed distribution installed here are each declared,
    in `also` or in `not_notices`."""
    entry = _review().distribution[name]
    dist = _installed(name, entry)
    if dist is None:
        pytest.skip(f"not checked here: {name} is not installed at a reviewed identity")
    assert br.sweep_hits(dist, entry) == []


_HIDDEN = "\n".join(f"__attribute__((visibility(\"hidden\"))) int SSL_f{i}(void) {{ return {i}; }}"
                    for i in range(bi.MIN_SYMBOLS + 5))


def test_the_inventory_counts_defined_symbols_only(tmp_path):
    """A shared library defining hidden SSL_* functions and importing initscr: c:SSL, and
    nothing for the import."""
    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if cc is None or sys.platform == "win32":
        pytest.skip("no C compiler for a shared library here")
    if sys.platform != "darwin" and not shutil.which("readelf"):
        pytest.skip("no readelf here")
    src = tmp_path / "x.c"
    src.write_text(_HIDDEN + "\nextern int initscr(void);\nint entry(void) { return initscr() + "
                   + " + ".join(f"SSL_f{i}()" for i in range(bi.MIN_SYMBOLS + 5)) + "; }\n")
    lib = tmp_path / "libx.so"
    flags = ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []
    subprocess.run([cc, "-shared", "-fPIC", "-O0", *flags, str(src), "-o", str(lib)], check=True,
                   capture_output=True)
    inv = bi.inventory(str(lib))
    assert inv is not None and inv["c:SSL"] >= bi.MIN_SYMBOLS
    assert not any("initscr" in item for item in inv)


_LOCALISED = (Path(__file__).parent / "fixtures" / "readelf_localised_hidden.txt").read_text()
_LINKER_LOCALS = ("_DYNAMIC", "_init", "_fini", "__dso_handle", "_GLOBAL_OFFSET_TABLE_",
                  "__TMC_END__", "__GNU_EH_FRAME_HDR")


def _readelf_stub(monkeypatch, listing: str):
    """`proctree.run` answering readelf with `listing`; any other child fails the test."""
    def run(argv, **_kw):
        assert argv[0] == "readelf", argv
        return SimpleNamespace(out=listing)
    monkeypatch.setattr(bi.proctree, "run", run)


def test_elf_symbols_localised_after_an_empty_file_symbol_are_hidden(monkeypatch):
    """A linker that localises hidden symbols writes them DEFAULT after an empty-named FILE
    symbol: those are hidden; a file-local static under a named FILE symbol, mapping symbols and
    FILE or SECTION symbols are not."""
    _readelf_stub(monkeypatch, _LOCALISED)
    hidden = {n for n, _l, h in bi._symbols("libx.so", "elf") if h}
    assert {f"SSL_f{i}" for i in range(bi.MIN_SYMBOLS + 5)} <= hidden
    assert not {"own_static", "call_weak_fn", "frame_dummy", "$x", "$d", ".text", "entry"} & hidden


def test_elf_symbols_local_with_hidden_visibility_are_hidden(monkeypatch):
    """A LOCAL HIDDEN symbol under a named FILE symbol is hidden; a LOCAL DEFAULT one beside it
    and a mapping symbol, also when HIDDEN, are not."""
    rows = [f"     {i + 3}: 00000000000005a8     8 FUNC    LOCAL  HIDDEN     9 SSL_f{i}"
            for i in range(3)]
    _readelf_stub(monkeypatch, "\n".join([
        "Symbol table '.symtab' contains 8 entries:",
        "   Num:    Value          Size Type    Bind   Vis      Ndx Name",
        "     1: 0000000000000000     0 FILE    LOCAL  DEFAULT  ABS x.c",
        "     2: 0000000000000670     8 FUNC    LOCAL  DEFAULT    9 own_static",
        *rows,
        "     6: 00000000000005a8     0 NOTYPE  LOCAL  HIDDEN     9 $d.1",
        "     7: 0000000000000678   240 FUNC    GLOBAL DEFAULT    9 entry"]))
    symbols = bi._symbols("libx.so", "elf")
    assert {n for n, _l, h in symbols if h} == {"SSL_f0", "SSL_f1", "SSL_f2"}
    assert ("own_static", True, False) in symbols


def test_the_elf_inventory_counts_localised_hidden_symbols(tmp_path, monkeypatch):
    """The localised-hidden listing inventories as c:SSL and nothing for the file-local static
    or the linker-made locals; its .dynsym alone (a stripped image) is not computable."""
    lib = tmp_path / "libx.so"
    lib.write_bytes(b"\x7fELF" + bytes(60))
    _readelf_stub(monkeypatch, _LOCALISED)
    inv = bi.inventory(str(lib))
    assert inv is not None and inv["c:SSL"] >= bi.MIN_SYMBOLS
    assert not any(n in item for item in inv for n in ("own_static", *_LINKER_LOCALS)), inv
    _readelf_stub(monkeypatch, _LOCALISED.split("Symbol table '.symtab'")[0])
    assert bi.inventory(str(lib)) is None


def test_a_binary_with_only_exports_is_not_computable(tmp_path):
    (tmp_path / "x.dll").write_bytes(b"MZ\x90\x00" + bytes(60))
    (tmp_path / "data.bin").write_bytes(b"text")
    assert bi.inventory(str(tmp_path / "x.dll")) is None
    assert bi.native_files(str(tmp_path), ["x.dll", "data.bin", "gone"]) == ["x.dll"]


def test_the_review_tool_prints_identities_coverage_and_sweep(tmp_path, monkeypatch, capsys):
    """For a synthetic installed closure: each owner's fingerprint, its declared files, its
    uncovered inventory items under "?", a sweep hit it does not account for, and the manifest's
    licences."""
    bn = bundle_notices()
    site = tmp_path / "site"
    import swi3score
    payload = Path(swi3score.__file__).read_bytes()       # the build this interpreter loads
    dist_info(site, "lib-a", "1.0", {"lib_a/core.so": payload, "lib_a/NOTICE-extra.txt": b"n"},
              license_files={"LICENSE": b"MIT"})
    (tmp_path / "requirements.txt").write_text("lib-a\n# comment\n", encoding="utf-8")
    record = tmp_path / "r.toml"
    record.write_text('[distribution.lib-a]\nfingerprints = []\n[distribution.lib-a.inventory]\n'
                      '"lib-a/LICENSE" = ["c++:swi3score"]\n', encoding="utf-8")
    manifest = tmp_path / "PYTHON.json"
    manifest.write_text(json.dumps({"build_info": {"extensions": {"_ssl": [
        {"licenses": ["OpenSSL"]}]}}}), encoding="utf-8")
    monkeypatch.setattr("site.getsitepackages", lambda prefixes=None: [str(site)])
    monkeypatch.setattr("site.ENABLE_USER_SITE", False)
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(br, "ROOT", str(tmp_path))
    (tmp_path / "data" / "licenses").mkdir(parents=True)
    monkeypatch.setattr(br.bn, "interpreter_fingerprint", lambda env: "f" * 64)
    assert br.main(["--record", str(record), "--manifest", str(manifest), "--platform-tag", "t"]) == 0
    out = capsys.readouterr().out
    assert f'fingerprints = ["{bn.payload_fingerprint(bn._read_dist(str(site), str(next(site.glob("*.dist-info")))))}"]' in out
    assert "# declared: lib-a/LICENSE" in out
    assert "# sweep, not accounted for: lib_a/NOTICE-extra.txt" in out
    assert "# manifest licences: OpenSSL" in out
    if sys.platform == "darwin":
        assert "lib_a/core.so: lib-a/LICENSE = ['c++:swi3score']" in out
        assert "lib_a/core.so: ? = ['c++:pybind11', 'c++:std']" in out


def test_the_packaging_files_carry_no_plan_ids():
    """The bundle's tools, their tests and PACKAGING.md say what and how: no plan or finding
    ids (a P and a digit in parentheses, or a p and three digits)."""
    import re
    files = [*ROOT.glob("tools/bundle_*.py"), *ROOT.glob("tests/test_bundle_*.py"),
             ROOT / "tests" / "bundle_shapes.py", ROOT / "tests" / "test_release_gate.py",
             ROOT / "docs" / "PACKAGING.md", ROOT / "swi3s-studio.spec"]
    found = [(f.name, m.group()) for f in files
             for m in re.finditer(r"\(P\d\)|\bp\d{3}\b", f.read_text(encoding="utf-8"))]
    assert not found, found
