"""The third-party code a native file holds, computed from its symbols, and the notice-name sweep.

An item is `c++:<namespace>`, the top-level namespace of a defined C++ symbol (a top-level name
with a vtable, a typeinfo or a constructor is a class, not a namespace), or `c:<token>`,
the leading token (up to its first `_`) of a defined C symbol the format marks as hidden: on
Mach-O "was a private external"; on ELF a `LOCAL` symbol in `.symtab` with `HIDDEN` visibility,
or one in the run after an empty-named `FILE` symbol, where a linker that localises hidden
symbols writes them with `DEFAULT` visibility. A file-local static (under a named `FILE`
symbol), a mapping symbol (`$x`, `$d`, `$t`, `$a`, alone or with a `.` suffix) and a `FILE` or
`SECTION` symbol never count. That is what a static library linked into a shared one leaves
behind. Imported (undefined) symbols never count. An item counts with at least `MIN_SYMBOLS`
symbols.

The inventory is "not computable" for a binary whose symbol table holds no local symbol (a
Mach-O non-external one, an ELF `LOCAL` one in `.symtab`), so only its exports remain: a
stripped Mach-O or ELF image, and every PE image. Its review rests on an upstream manifest,
which the owner's record entry names in `inventory_source`.

Used by the review tool and the tests; the build never reads binary content. Its child
processes (`nm`, `readelf`, `c++filt`) go through `proctree.run`.
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from collections import Counter

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import proctree  # noqa: E402 — tools/ is not a package; loaded from beside this file

MIN_SYMBOLS = 20
NOTICE_NAME = re.compile(r"(?i)licen[cs]e|copying|notice|copyright|authors|patents|third.?party")
_MAGIC = {b"\xcf\xfa\xed\xfe": "macho", b"\xce\xfa\xed\xfe": "macho", b"\xca\xfe\xba\xbe": "macho",
          b"\x7fELF": "elf", b"MZ\x90\x00": "pe"}
_CXX_PREFIXES = ("vtable for ", "typeinfo for ", "typeinfo name for ", "VTT for ",
                 "construction vtable for ", "non-virtual thunk to ", "virtual thunk to ",
                 "covariant return thunk to ", "guard variable for ", "reference temporary for ")
_NAMESPACE = re.compile(r"[A-Za-z_]\w*")
_MACHO_LINE = re.compile(r"\) (?:weak )?(non-external|external)( \(was a private external\))?"
                         r"(?: \[[^\]]*\])* (\S+)$")
_ELF_MAPPING = re.compile(r"\$[xdta](?:\..*)?")


def binary_format(path: str) -> str | None:
    """"macho", "elf" or "pe" by the file's first bytes, else None."""
    with open(path, "rb") as f:
        head = f.read(4)
    return _MAGIC.get(head) or ("pe" if head[:2] == b"MZ" else None)


def _symbols(path: str, kind: str) -> list[tuple[str, bool, bool]]:
    """(name, local, hidden) of each defined symbol of `path`'s symbol table."""
    out = []
    if kind == "macho":
        listed = proctree.run(["nm", "-m", "--defined-only", path], cwd="/", capture=True).out
        for line in listed.splitlines():
            m = _MACHO_LINE.search(line)
            if m:
                out.append((m.group(3)[1:] if m.group(3).startswith("_") else m.group(3),
                            m.group(1) == "non-external", bool(m.group(2))))
    elif kind == "elf":
        listed = proctree.run(["readelf", "-W", "--syms", path], cwd="/", capture=True).out
        table = ""
        localised = False
        for line in listed.splitlines():
            if line.startswith("Symbol table"):
                table = line.split("'")[1] if "'" in line else ""
                localised = False
                continue
            cols = line.split()
            if table != ".symtab" or len(cols) < 7 or not cols[0].endswith(":"):
                continue
            name = cols[7].split("@")[0] if len(cols) >= 8 else ""
            if cols[3] == "FILE":
                localised = not name
            if cols[6] == "UND" or not name:
                continue
            local = cols[4] == "LOCAL"
            symbol = cols[3] not in ("FILE", "SECTION") and not _ELF_MAPPING.fullmatch(name)
            out.append((name, local,
                        local and symbol and (cols[5] == "HIDDEN" or localised)))
    return out


def _demangled(names: list[str]) -> list[str]:
    if not names:
        return []
    with tempfile.TemporaryFile() as f:
        f.write("\n".join(names).encode())
        f.seek(0)
        got = proctree.run(["c++filt"], cwd="/", capture=True, stdin=f).out.splitlines()
    return got if len(got) == len(names) else names


def inventory(path: str) -> Counter | None:
    """{item: symbol count} of every item `path` holds with at least `MIN_SYMBOLS` symbols, or
    None when its inventory is not computable."""
    path = os.path.abspath(path)
    kind = binary_format(path)
    symbols = _symbols(path, kind) if kind in ("macho", "elf") else []
    if not any(local for _n, local, _h in symbols):
        return None
    mangled = [n for n, _l, _h in symbols if n.startswith("_Z")]
    counts: Counter = Counter()
    classes = set()
    for name in _demangled(mangled):
        for prefix in _CXX_PREFIXES:
            if name.startswith(prefix):
                classes.add(name[len(prefix):])
                name = name[len(prefix):]
        head, _sep, rest = name.partition("::")
        if rest.startswith((head + "(", "~" + head + "(")):
            classes.add(head)
        if rest and _NAMESPACE.fullmatch(head):
            counts[f"c++:{head}"] += 1
    for head in classes:
        counts.pop(f"c++:{head}", None)
    for name, _local, hidden in symbols:
        if hidden and not name.startswith("_Z"):
            counts[f"c:{name.split('_', 1)[0] or name}"] += 1
    return Counter({k: n for k, n in counts.items() if n >= MIN_SYMBOLS})


def native_files(root: str, files: list[str]) -> list[str]:
    """The entries of `files` (relative to `root`) that are Mach-O, ELF or PE images."""
    out = []
    for rel in files:
        path = os.path.join(root, rel)
        if os.path.isfile(path) and not os.path.islink(path) and binary_format(path):
            out.append(rel)
    return out
