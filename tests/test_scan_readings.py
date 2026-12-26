"""The scanners read every byte form a tracked file can hold text in, and the bytes a commit
records (tests/escape_forms.py is the oracle).

The leak scan (a tree and `--text=`), the name review, publish_tree's check 2 and the tier test's
reader each find their target in every form of `escape_forms.encodings`, and in non-Latin UTF-32.
The working-tree scan reads the index's content of each tracked path, its working copy where that
differs, and untracked files not ignored. A file holding no text, or a member that cannot be read,
is never a pass: `--text=` exits 2 and the tree scan names it. A binary is named as read as strings
only. A revision is read with one git process, and the string readings stay linear and quiet.
"""
from __future__ import annotations

import gzip
import io
import os
import random
import shutil
import struct
import subprocess
import sys
import time
import zipfile
import zlib

import escape_forms
import pytest
from conftest import commit_files, git_in, load_tool

pytestmark = [pytest.mark.platform, pytest.mark.usefixtures("isolated_git")]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LS = load_tool("leak_scan")
NR = load_tool("name_review")
PT = load_tool("publish_tree")

# One leak of each kind, built from parts so this file does not hold them whole.
_LEAKS = {"address": "host 10.1." + "4.4 today",
          "home": "path /" + "Users/alice/run.sal",
          "windows home": "path C:" + "\\" + "Users" + "\\alice\\run.sal",
          "linux home": "path /" + "home/alice/run.sal",
          "key name": "key ~/.ssh/id_" + "rsa here",
          "key header": "-----BEGIN RSA " + "PRIVATE KEY-----",
          "icloud": "in Mobile " + "Documents/com~apple~" + "CloudDocs/x"}
_SURFACES = {**escape_forms.encodings("x"), "utf-32-le non-latin": b""}
_NAME = "zorbelium"
_TIER_REF = "see docs/" + "internal/notes.md here"


def _forms(text: str) -> dict[str, bytes]:
    return {**escape_forms.encodings(text),
            "utf-32-le non-latin": escape_forms.non_latin_utf32(text)}


def _scan(monkeypatch, capsys, *argv) -> tuple[int, str]:
    monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
    monkeypatch.setattr(sys, "argv", ["leak_scan.py", *argv])
    code = LS.main()
    got = capsys.readouterr()
    return code, got.out + got.err


@pytest.mark.parametrize("mode", ["tree", "text"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_every_leak_kind_is_found_in_every_encoding(surface, mode, tmp_path, monkeypatch,
                                                     capsys):
    tree = tmp_path / "tree"
    tree.mkdir()
    for i, text in enumerate(_LEAKS.values()):
        (tree / f"f{i}.bin").write_bytes(_forms(f"one {text} two\n")[surface])
    if mode == "tree":
        _code, out = _scan(monkeypatch, capsys, f"--tree={tree}")
        found = {kind for i, kind in enumerate(_LEAKS) if f"f{i}.bin:" in out}
    else:
        found = {kind for i, kind in enumerate(_LEAKS)
                 if _scan(monkeypatch, capsys, f"--text={tree / f'f{i}.bin'}")[0] == 1}
    assert sorted(set(_LEAKS) - found) == []


@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_a_name_is_read_in_every_encoding(surface, tmp_path):
    (tmp_path / "notes.bin").write_bytes(_forms(f"one {_NAME} two\n")[surface])
    assert _NAME in NR.vocabulary_of_dir(str(tmp_path))


def _tier_reader_text(path: str) -> str:
    """The text the tier test reads from the file at `path`."""
    sys.path.insert(0, os.path.join(_ROOT, "tests"))
    import test_publish_tiers
    return test_publish_tiers._decoded(path)


@pytest.mark.parametrize("reader", ["check 2", "tier test"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_check_2_reads_every_encoding(surface, reader, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.bin").write_bytes(_forms(f"one {_TIER_REF} two\n")[surface])
    if reader == "check 2":
        tier = PT.internal_tier(["docs/" + "internal/notes.md"])
        assert PT.check_dangling(str(tmp_path), tier) == ["docs/guide.bin"]
    else:
        assert "internal/notes.md" in _tier_reader_text(str(tmp_path / "docs" / "guide.bin"))


# --------------------------------------------------------------- what a commit records
_LEAK = "path /" + "Users/alice/captures/run1.sal\n"
_CLEAN = "path <capture>\n"


def _w(repo, rel, text):
    full = repo / rel
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text, encoding="utf-8")


def _staged_fixed(repo):
    _w(repo, "a.txt", _LEAK); git_in(repo, "add", "a.txt"); _w(repo, "a.txt", _CLEAN)


def _staged_deleted(repo):
    _w(repo, "a.txt", _LEAK); git_in(repo, "add", "a.txt"); (repo / "a.txt").unlink()


def _partial(repo):
    _w(repo, "a.txt", _CLEAN + _LEAK); git_in(repo, "add", "a.txt")
    _w(repo, "a.txt", _CLEAN + "more\n")


def _committed_then(flag):
    def case(repo):
        _w(repo, "a.txt", _LEAK); git_in(repo, "add", "a.txt"); git_in(repo, "commit", "-qm", "x")
        git_in(repo, "update-index", flag, "a.txt"); _w(repo, "a.txt", _CLEAN)
    return case


def _sparse(repo):
    _w(repo, "sub/a.txt", _LEAK); git_in(repo, "add", "sub/a.txt")
    git_in(repo, "commit", "-qm", "x")
    git_in(repo, "sparse-checkout", "set", "--no-cone", "/README.md", "/tools/")


def _symlink_retargeted(repo):
    os.symlink("/" + "Users/alice/captures", repo / "cap"); git_in(repo, "add", "cap")
    (repo / "cap").unlink(); os.symlink("captures", repo / "cap")


def _clean_filter(repo):
    _w(repo, ".gitattributes", "*.cfg filter=addpath\n")
    git_in(repo, "config", "filter.addpath.clean",
           "sed 's#<capture>#/" + "Users/alice/captures/run1.sal#'")
    git_in(repo, "config", "filter.addpath.smudge", "cat")
    _w(repo, "a.cfg", _CLEAN); git_in(repo, "add", ".gitattributes", "a.cfg")


_INDEX_CASES = {
    "staged, working copy unchanged": lambda r: (_w(r, "a.txt", _LEAK), git_in(r, "add", "a.txt")),
    "staged, working copy fixed": _staged_fixed,
    "staged, working copy deleted": _staged_deleted,
    "partially staged": _partial,
    "assume-unchanged": _committed_then("--assume-unchanged"),
    "skip-worktree": _committed_then("--skip-worktree"),
    "outside the sparse checkout": _sparse,
    "staged symlink retargeted": _symlink_retargeted,
    "clean filter adds it": _clean_filter,
    "staged clean, working copy leaks": lambda r: (_w(r, "a.txt", _CLEAN),
                                                   git_in(r, "add", "a.txt"),
                                                   _w(r, "a.txt", _LEAK)),
    "added with -N": lambda r: (_w(r, "a.txt", _LEAK), git_in(r, "add", "-N", "a.txt")),
    "untracked": lambda r: _w(r, "a.txt", _LEAK),
}


@pytest.mark.skipif(os.name == "nt", reason="symlinks, sed and sparse checkout as POSIX has them")
@pytest.mark.parametrize("case", sorted(_INDEX_CASES))
def test_the_working_tree_scan_reads_what_a_commit_records(case, tmp_path):
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    git_in(repo, "init", "-q")
    for tool in ("leak_scan.py", "outcome.py", "proctree.py"):
        shutil.copy(os.path.join(_ROOT, "tools", tool), repo / "tools")
    _w(repo, "README.md", "readme\n")
    git_in(repo, "add", ".")
    git_in(repo, "commit", "-qm", "base")
    _INDEX_CASES[case](repo)
    env = {k: v for k, v in os.environ.items() if k != "SWI3S_LEAK_PATTERNS"}
    got = subprocess.run([sys.executable, "tools/leak_scan.py"], cwd=repo, capture_output=True,
                         encoding="utf-8", errors="replace", env=dict(env, PYTHONUTF8="1"))
    assert got.returncode == 1 and "alice" in got.stdout, got.stdout + got.stderr


# --------------------------------------------------------------- nothing scanned is no pass
_NO_TEXT = {"empty": b"", "one newline": b"\n", "blanks": b"  \n\t\n\r\n",
            "utf-8 bom only": b"\xef\xbb\xbf", "utf-16 bom only": b"\xff\xfe",
            "nuls only": b"\0" * 64, "binary without a run": bytes(range(32)) * 4,
            "utf-32 bom only": b"\xff\xfe\0\0", "utf-32 bom and nuls": b"\xff\xfe\0\0" + b"\0" * 16,
            "gzip of nothing": gzip.compress(b"", mtime=0)}


@pytest.mark.parametrize("name", sorted(_NO_TEXT) + ["control: one word"])
def test_text_with_nothing_to_scan_exits_2(name, tmp_path, monkeypatch, capsys):
    (tmp_path / "d.txt").write_bytes(_NO_TEXT.get(name, b"hello\n"))
    code, out = _scan(monkeypatch, capsys, f"--text={tmp_path / 'd.txt'}")
    assert code == (0 if name.startswith("control") else 2), out


def _encrypted_zip() -> bytes:
    raw = bytearray(escape_forms.encodings("secret")["zip"])
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):     # the general-purpose flags
        i = raw.index(sig)
        raw[i + at] |= 1
    return bytes(raw)


def _big_member(size: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big.txt", b"a" * size)
    return out.getvalue()


@pytest.mark.parametrize("mode", ["tree", "text"])
@pytest.mark.parametrize("case", ["member past the limit", "member at the limit", "encrypted",
                                  "corrupt gzip"])
def test_a_member_it_cannot_read_is_named_not_passed(case, mode, tmp_path, monkeypatch, capsys):
    """The size limit is LS._LIMIT, set small here: a member of exactly the limit is read,
    one byte more is not."""
    monkeypatch.setattr(LS, "_LIMIT", 4096)
    data = {"member past the limit": _big_member(4097), "member at the limit": _big_member(4096),
            "encrypted": _encrypted_zip(),
            "corrupt gzip": gzip.compress(b"hello world\n" * 50, mtime=0)[:-6]}[case]
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "a.bin").write_bytes(data)
    arg = f"--tree={tmp_path / 't'}" if mode == "tree" else f"--text={tmp_path / 't' / 'a.bin'}"
    code, out = _scan(monkeypatch, capsys, arg)
    if case == "member at the limit":
        assert code == 0, out
    else:
        assert code == 2 and "a.bin" in out and "not scanned" in out.lower(), out


def _png_with_ztxt(text: str) -> bytes:
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + \
            struct.pack(">I", zlib.crc32(kind + body))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"zTXt", b"Comment\0\0" + zlib.compress(text.encode()))
            + chunk(b"IDAT", zlib.compress(b"\0\0")) + chunk(b"IEND", b""))


def test_a_binary_is_named_strings_only(tmp_path, monkeypatch, capsys):
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "logo.png").write_bytes(_png_with_ztxt("hidden words"))
    (tmp_path / "t" / "a.txt").write_text("plain\n", encoding="utf-8")
    code, out = _scan(monkeypatch, capsys, f"--tree={tmp_path / 't'}")
    assert code == 0 and "strings only" in out and "logo.png" in out.split("strings only")[1], out


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("before", [bytes(range(256)) * 4, b"\x00\x10\x20\x30" * 16],
                         ids=["every byte", "a repeated quad"])
def test_a_utf16_string_after_binary_bytes_is_read(before, codec, tmp_path, monkeypatch,
                                                    capsys):
    """Binary bytes that decode to characters outside printable ASCII do not join the UTF-16
    string after them."""
    (tmp_path / "t").mkdir()
    for name, path in (("posix.bin", "/" + "Users/jdoe/work/notes.txt"),
                       ("windows.bin", "C:\\" + "Users\\jdoe\\work\\notes.txt")):
        (tmp_path / "t" / name).write_bytes(before + path.encode(codec) + b"\0\0" + before)
    code, out = _scan(monkeypatch, capsys, f"--tree={tmp_path / 't'}")
    assert code == 1 and "posix.bin:" in out and "windows.bin:" in out, out


def _zip_of(**members: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_a_member_read_as_strings_only_is_named_with_its_container(tmp_path, monkeypatch,
                                                                    capsys):
    """A gzip or zip member that is itself a gzip or zip, and a member that is a binary, is
    read as strings and named after its container in the summary; the scan exits as for any
    binary read as strings only. A container whose members are text is not named."""
    text = b"plain words\n"
    files = {"gz_in_zip.zip": _zip_of(**{"log.txt.gz": gzip.compress(text * 3), "r.txt": text}),
             "zip_in_zip.zip": _zip_of(**{"inner.zip": _zip_of(**{"a.txt": text})}),
             "magic_in_zip.zip": _zip_of(**{"x.gz": b"\x1f\x8b" + b"words " * 20}),
             "bin_in_gzip.gz": gzip.compress(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + bytes(64)),
             "text_zip.zip": _zip_of(**{"a.txt": text}), "text.gz": gzip.compress(text)}
    (tmp_path / "t").mkdir()
    for name, data in files.items():
        (tmp_path / "t" / name).write_bytes(data)
    code, out = _scan(monkeypatch, capsys, f"--tree={tmp_path / 't'}")
    named = out.split("strings only")[1].splitlines()[0] if "strings only" in out else ""
    assert code == 0, out
    for listed in ("gz_in_zip.zip (zip > log.txt.gz)", "zip_in_zip.zip (zip > inner.zip)",
                   "magic_in_zip.zip (zip > x.gz)", "bin_in_gzip.gz (gzip)"):
        assert listed in named, out
    assert "text_zip.zip" not in named and "text.gz" not in named, out
    views = LS.text_views(files["magic_in_zip.zip"])
    assert any(v.how == "zip > x.gz > " + LS.STRINGS for v in views), views


def test_a_binarys_utf8_strings_hold_a_name_up_to_its_first_letter_outside_ascii(
        tmp_path, monkeypatch, capsys):
    """The limit the docs state: inside a binary's UTF-8 strings a home path is seen up to its
    name's first letter outside ASCII, so a name starting with one is not seen at all."""
    (tmp_path / "t").mkdir()
    for name, user in (("late.bin", "jo\u0308hn"), ("first.bin", "\u00c9mile")):
        path = "/" + "Users/" + user + "/x"
        (tmp_path / "t" / name).write_bytes(b"\0" * 10 + path.encode() + b"\0")
    code, out = _scan(monkeypatch, capsys, f"--tree={tmp_path / 't'}")
    assert code == 1 and "late.bin:1:" in out and "first.bin:1:" not in out, out


def test_string_views_are_linear_and_quiet(tmp_path):
    rng = random.Random(7)
    small, large = rng.randbytes(1 << 20), rng.randbytes(8 << 20)
    took = []
    for raw in (small, large):
        start = time.perf_counter()
        LS.text_views(raw)
        took.append(time.perf_counter() - start)
    assert took[1] / max(took[0], 1e-3) < 12, took
    ints = b"".join(struct.pack("<I", rng.randrange(0x110000)) for _ in range(1 << 18))
    for raw in (small, ints):
        words = {w for v in LS.text_views(raw) for w in NR.words_in(v.text)}
        import re
        ascii_runs = {w for run in re.findall(rb"[\x20-\x7e]{4,}", raw)
                      for w in NR.words_in(run.decode())}
        assert len(words) <= len(ascii_runs) * 1.05 + 5, (len(words), len(ascii_runs))


def test_a_revision_is_read_with_one_git_process(tmp_path, monkeypatch, capsys):
    """leak_scan <sha> starts two git processes (the listing and one blob reader) and the name
    review's baseline read the same, whatever the number of files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    commit_files(repo, {f"f{i}.md": f"clean {i}\n" for i in range(30)}, "x")
    started = []
    real = subprocess.Popen

    class Counting(real):
        def __init__(self, args, *a, **k):
            started.append(args)
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", Counting)
    monkeypatch.setattr(LS, "_ROOT", str(repo))
    _scan(monkeypatch, capsys, "HEAD")
    scan_runs = len(started)
    started.clear()
    NR.vocabulary_of_rev("HEAD", cwd=str(repo))
    assert (scan_runs, len(started)) == (2, 2), started
