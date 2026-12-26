"""The names a tool reads from a child's NUL-separated listing (`git ... -z`) through
tools/proctree.py's `Run.names()`, on every platform (docs/TESTING.md §1.1)."""
from __future__ import annotations

import itertools
import os
import random
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_ROOT, "tools"))
import proctree  # noqa: E402

# The decoding differs by platform, so the platform scope runs it on each one.
pytestmark = pytest.mark.platform

_NAME_BYTES = {"ascii": b"dir/plain.py", "utf8": "dir/café.py".encode(),
               "not utf8": b"dir/caf\xe9.py", "blank": b"dir/a b.py"}
# Pieces of a listed name: ASCII, a separator, a blank, UTF-8 sequences, and bytes that are
# not UTF-8 (a lone continuation byte, a lead byte cut short, 0xff, an encoded surrogate).
_PIECES = [b"a", b"/", b" ", "é".encode(), "€".encode(), b"\x80", b"\xc3", b"\xff",
           b"\xed\xb3\xa9"]


def _encoded(name: str) -> bytes:
    """`name` back to the bytes it was read from."""
    return name.encode(sys.getfilesystemencoding(), "surrogateescape")


def _generated(seed: int) -> list[bytes]:
    rnd = random.Random(seed)
    return [b"".join(rnd.choice(_PIECES) for _ in range(rnd.randint(1, 6))) for _ in range(8)]


_EXHAUSTIVE = [a + b for a, b in itertools.product(_PIECES, repeat=2)]


@pytest.mark.parametrize("names", [_EXHAUSTIVE, *(_generated(s) for s in range(20))],
                         ids=["pairs", *(f"seed{s}" for s in range(20))])
def test_every_listed_name_is_read_back_to_its_bytes(names):
    """`names()` reads every name, whatever its bytes, and gives back the bytes it was read
    from: on POSIX as os.fsdecode reads it, on Windows a byte that is not UTF-8 kept as a
    surrogate escape."""
    raw = b"\0".join(names) + b"\0"
    got = proctree.Run(["git"], 0, "", "", False, raw).names()
    assert [_encoded(n) for n in got] == names
    if os.name != "nt":
        assert got == [os.fsdecode(n) for n in names]


def test_a_childs_listed_names_are_read_back_to_their_bytes():
    """`names()` gives each NUL-separated name a real child writes back as its bytes, a byte
    that is not UTF-8 included."""
    script = ("import sys; sys.stdout.buffer.write(b'\\0'.join(" +
              repr(list(_NAME_BYTES.values())) + ") + b'\\0')")
    got = proctree.run([sys.executable, "-c", script], cwd=_ROOT, capture=True)
    assert [_encoded(n) for n in got.names()] == list(_NAME_BYTES.values())


def _listing_reader(tool: str, tmp_path, monkeypatch, raw: bytes) -> list[str]:
    """The names `tool` takes from a git listing holding `raw`."""
    sys.path.insert(0, os.path.join(_ROOT, "tests"))
    from conftest import load_tool
    mod = load_tool("package_smoke" if tool == "package_smoke" else "changed_tests")
    listing = proctree.Run(["git"], 0, raw.decode("utf-8", "replace"), "", False, raw + b"\0")
    monkeypatch.setattr(mod.proctree, "run", lambda argv, **kw: listing)
    seen: list[str] = []
    monkeypatch.setattr(mod.os.path, "isfile", lambda p: seen.append(p) or True)
    if tool == "package_smoke":
        monkeypatch.setattr(mod.shutil, "copy2", lambda src, *a, **k: None)
        monkeypatch.setattr(mod.os, "makedirs", lambda *a, **k: None)
        mod.export_source(str(tmp_path / "dest"), root=str(tmp_path))
        return [os.path.relpath(p, str(tmp_path)) for p in seen]
    if tool == "changed_files":
        return mod.changed_files("HEAD")
    monkeypatch.setattr(mod, "_ROOT", str(tmp_path))
    mod._files()
    return [os.path.relpath(p, str(tmp_path)) for p in seen]


@pytest.mark.parametrize("name", sorted(_NAME_BYTES))
@pytest.mark.parametrize("tool", ["changed_files", "files", "package_smoke"])
def test_each_listing_reader_reads_a_name_back_to_its_bytes(tmp_path, monkeypatch, tool, name):
    """changed_tests' two git listings and package_smoke's read a listed name through
    `Run.names()`."""
    raw = _NAME_BYTES[name]
    got = _listing_reader(tool, tmp_path, monkeypatch, raw)
    assert [_encoded(n.replace(os.sep, "/")) for n in got] == [raw]
