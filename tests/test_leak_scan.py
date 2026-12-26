"""The structural leak patterns must catch real leaks and not fire on prose.

`tools/leak_scan.py` is a release gate, so both of its failure modes are
expensive and neither is visible from a green run:

* a **false negative** publishes the thing the scanner exists to stop;
* a **false positive** fails the gate on a legitimate file, and the tempting
  fix — an allowlist entry — is exactly what `docs/DEVELOPMENT.md` forbids,
  because it silences the pattern for that file permanently.

This file pins the discrimination itself, in both directions: a spec-section
citation (`§10.1.4.4.2`) must not match the private-IPv4 pattern, and a genuine
address at the end of a sentence ("the host is 10.1.4.4.") must.

Only STRUCTURAL patterns are tested here. The site-specific list lives outside
the repository on purpose (see docs/DEVELOPMENT.md); a test that asserted
against its contents would republish exactly what it is meant to hide.
"""
from __future__ import annotations

import importlib.util
import itertools
import ntpath
import os
import posixpath
import re
import subprocess
import sys
import types

import escape_forms
import pytest
from conftest import commit_files, git_in, symlink_or_skip

# Every git the scanner runs on a throwaway tree works on that tree, whatever repository
# the environment points at.
pytestmark = [pytest.mark.platform, pytest.mark.usefixtures("isolated_git")]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    spec = importlib.util.spec_from_file_location(
        "leak_scan", os.path.join(_ROOT, "tools", "leak_scan.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _patterns():
    return _load()._STRUCTURAL


def _read(raw: bytes) -> tuple[str, bool]:
    """(every view's text, whether the file was read as strings only) from text_views."""
    views = _load().text_views(raw)
    return ("\n".join(v.text for v in views),
            bool(views) and all(v.how == _load().STRINGS for v in views))


def _hits(text: str) -> bool:
    """Whether a structural matcher finds something in some form of `text`."""
    mod = _load()
    return any(match.find(form) for form in mod.forms(text) for match, _ in mod._STRUCTURAL)


# Real leakage, in the shapes it actually appears in: bare, in a URL, followed
# by a port, and ending a sentence.
@pytest.mark.parametrize("text", [
    "ssh user@10.0.1.42",
    "the host is 10.1.4.4 today",
    "10.20.30.40",
    "192.168.1.1",
    "172.16.5.9",
    "connect to 10.1.4.4:8080",
    "IP=10.1.4.4.",
    "reachable at 10.1.4.4, then",
    "(10.1.4.4)",
    "/Users/somebody/secrets",
    r"C:\Users\somebody\cap.sal",
    r'{"path": "C:\\Users\\somebody\\cap.sal"}',
    r"d:\\users\\somebody",
    "/home/somebody/gate-run/log.txt",
    "id_ed25519",
    "ssh -i ~/.ssh/somekey host",
    "/Volumes/Scratch Disk/work/capture.sal",
    "/Volumes/0A1B2C3D-0000-4000-8000-00000000AAAA/Library/x",
    "~/Library/Mobile Documents/com~apple~CloudDocs/project",
    r"C:\Users\x\iCloudDrive\Mobile Documents\y",
    "com~apple~CloudDocs",
    "/private/var/Library/Daemon Containers/0000/Data",
    "~/Library/Containers/some.app/Data",
])
def test_a_real_leak_is_caught(text):
    assert _hits(text), f"structural scan MISSED a real leak: {text!r}"


# Spec citations. The repository cites SWI3S sections constantly, and §10.x is
# the family that collides with 10.0.0.0/8. A four-part §10 citation is still
# rejected by the § prefix; a five-part one by the octet count.
@pytest.mark.parametrize("text", [
    "the bus keeper holds the level (§10.1.4.4.2)",
    "§10.1.4.4",
    "spec §10.1.2.3.4",
    "Safe-Lock CDS position (§12.1.10.1)",
    "handover duration (§11.1.1.1)",
    "descrambler against spec §14.1.3.2",
    "version 10.1.4.4.2",
    "/home/runner/work/swi3s-studio",
    "the volumes of data each capture holds",
    "https://example.invalid/volumes/3/",
    "mobile documents and desktop documents",
])
def test_a_spec_citation_is_not_a_leak(text):
    assert not _hits(text), f"structural scan FALSE-POSITIVED on: {text!r}"


def test_the_octet_guard_rejects_five_parts_not_a_trailing_period():
    """Five parts is a citation; a trailing period is not, pinned on its own.

    A dot means "not an address" only when a DIGIT follows it. A sentence-final
    period after a valid four-octet address is still a leak.
    """
    assert _hits("the host is 10.1.4.4.")          # sentence end — still a leak
    assert not _hits("§10.1.4.4.2")                # five parts — a citation


_JOINED_ADDRESSES = {"dut_10.0.0.5": "E", "10.0.0.6_dut": "E", "capture_192.168.1.20.csv": "E",
                     "a_172.16.0.1_b": "E", "host.10.0.0.1": "E", "v10.0.0.1": "N",
                     "10.0.0.1x": "N", "1.10.0.0.5": "N", "1.192.168.1.20": "N",
                     "1234.172.16.0.1": "N", "10.0.0.1234": "N", "release 3.10.0.0": "N",
                     "192.168.1.20.5": "N"}


def test_an_address_joined_by_an_underscore_is_found_and_a_longer_dotted_number_is_not():
    """An address is bounded by any character but a letter or a digit, and a fifth part on
    either side makes a longer dotted number."""
    wrong = sorted(t for t, e in _JOINED_ADDRESSES.items() if bool(_hits(t)) != (e == "E"))
    assert wrong == []


def test_an_address_joined_by_an_underscore_is_found_in_a_file_name(tmp_path, monkeypatch,
                                                                    capsys):
    _assert_points({t: (t, e) for t, e in _JOINED_ADDRESSES.items()}, tmp_path, monkeypatch,
                   capsys, names=True)


# --------------------------------------------------------------- the CLI's own contract
# Everything above tests the patterns. These test the two ways the tool could report a pass
# about something it did not actually check.

def _run(*args, cwd=_ROOT):
    return subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"), *args],
                          cwd=cwd, capture_output=True, text=True)


def test_an_unrecognised_option_is_refused_not_ignored():
    """An unrecognised option (e.g. a mistyped `--text=<f>`) exits 2 instead of falling
    back to scanning the working tree and printing "no leaks found" about input the caller
    never named."""
    for bad in ("--tex=/etc/hosts", "--txt=/etc/hosts", "--verbose"):
        r = _run(bad)
        assert r.returncode == 2, f"{bad} exited {r.returncode}, not 2:\n{r.stdout}"
        assert "no leaks found" not in r.stdout, f"{bad} reported a PASS: {r.stdout!r}"


def test_a_missing_text_file_is_refused_not_read_as_empty():
    r = _run("--text=/nonexistent/description.md")
    assert r.returncode == 2
    assert "no leaks found" not in r.stdout


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_a_text_file_holding_a_home_path_is_reported_with_its_line(tmp_path, encoding):
    """`--text=` reads a file the way a tree scan does, so UTF-16 text (a PowerShell
    redirect) is searched as text, not as NUL-interleaved characters."""
    f = tmp_path / "description.txt"
    f.write_bytes("release notes\nbuilt in /Users/alice/work\n".encode(encoding))
    r = _run(f"--text={f}")
    assert r.returncode == 1, r.stdout + r.stderr
    assert f"{f}:2:" in r.stdout and "/Users/alice" in r.stdout, r.stdout


def test_a_clean_text_file_passes(tmp_path):
    f = tmp_path / "description.txt"
    f.write_bytes("release notes\nnothing private here\n".encode("utf-16"))
    r = _run(f"--text={f}")
    assert r.returncode == 0 and "no leaks found" in r.stdout, r.stdout + r.stderr


def test_the_scanner_scans_its_own_prose_for_site_patterns():
    """The self-exemption is per pattern KIND, not per file.

    tools/leak_scan.py and this file must skip the STRUCTURAL patterns — they contain them
    as literal source. They must NOT skip the site-specific ones, which cannot self-match
    because they live outside the repository, so both files stay in the scanned list.
    """
    mod = _load()

    assert "tools/leak_scan.py" in mod._SELF and "tests/test_leak_scan.py" in mod._SELF
    # Both are in the scanned file list; exemption happens per pattern, not by omission.
    files = mod._files(None)
    for name in mod._SELF:
        assert name in files, (
            f"{name} is excluded from the file list, so NO pattern reaches it — the "
            "exemption must be per pattern kind (see _SELF)")


def test_a_tree_that_is_not_a_checkout_skips_the_core_its_gate_built(tmp_path, monkeypatch):
    """A gate guest scans an exported tree with the native core built into its top level;
    that file is gitignored, never published, and named for its platform, so the walk leaves
    it out (top level only, as .gitignore has it) and keeps everything else."""
    mod = _load()
    for name in ("swi3score.cpython-312-someplatform.so", "swi3score.cp312-win_amd64.pyd",
                 "README.md", "native/swi3score_notes.so", "docs/swi3score.so.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    monkeypatch.setattr(mod, "_ROOT", str(tmp_path))
    assert mod._files(None) == ["README.md", "docs/swi3score.so.md", "native/swi3score_notes.so"]


def test_the_working_tree_scan_includes_untracked_files_and_skips_ignored_ones(
        tmp_path, monkeypatch, isolated_git):
    """The gate runs before committing, so a file not yet added is part of what it scans;
    a file .gitignore excludes is not."""
    mod = _load()
    git_in(tmp_path, "init", "-q")
    commit_files(tmp_path, {".gitignore": "*.log\n", "tracked.txt": "x"}, "b")
    (tmp_path / "new_fixture.json").write_text("{}", encoding="utf-8")
    (tmp_path / "run.log").write_text("x", encoding="utf-8")
    monkeypatch.setattr(mod, "_ROOT", str(tmp_path))
    assert mod._files(None) == [".gitignore", "new_fixture.json", "tracked.txt"]


@pytest.mark.parametrize("pad", [0, 1])
def test_a_stray_nul_does_not_turn_a_text_file_into_utf16(pad):
    """One NUL in an 8-bit text file, at even and odd length: the text is read as text, so
    an address and a home path in it are still seen."""
    body = b"time,value\n# captured on 192.168.1.20 by /Users/alice\n" + b"0,1\n" * 40
    body += b"x" * pad + b"\0"
    text, is_binary = _read(body)
    assert "192.168.1.20" in text and "/Users/alice" in text, text[:80]
    assert not is_binary


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-16-be"])
def test_utf16_is_read_with_or_without_a_byte_order_mark(codec):
    text, is_binary = _read("host 10.1.4.4 in /Users/alice\n".encode(codec))
    assert "10.1.4.4" in text and "/Users/alice" in text and not is_binary


def test_a_binary_is_still_read_by_its_printable_runs():
    raw = bytes(range(32)) * 8 + b"/Users/alice" + bytes(64)
    text, is_binary = _read(raw)
    assert is_binary and "/Users/alice" in text


def _tree_with_scanner(tmp_path):
    """An exported tree (no .git) holding a copy of the scanner."""
    import shutil
    dest = tmp_path / "tree"
    (dest / "tools").mkdir(parents=True)
    for tool in ("leak_scan.py", "outcome.py", "proctree.py"):
        shutil.copy2(os.path.join(_ROOT, "tools", tool), dest / "tools")
    return dest


def test_the_scan_catches_the_absolute_path_of_the_tree_it_scans(tmp_path):
    """Wherever the tree lives, a file recording its absolute path is a hit; a relative path
    to the same file is not."""
    dest = _tree_with_scanner(tmp_path)
    (dest / "README.md").write_text("See tools/leak_scan.py.\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "SWI3S_LEAK_PATTERNS"}
    run = [sys.executable, str(dest / "tools" / "leak_scan.py")]
    r = subprocess.run(run, cwd=dest, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout
    (dest / "golden.json").write_text(
        '{"source": "%s/data/x.csv"}\n' % os.path.realpath(dest), encoding="utf-8")
    r = subprocess.run(run, cwd=dest, capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "absolute path of the tree being scanned" in r.stdout, r.stdout
    assert "golden.json:1" in r.stdout


def test_the_scan_writes_nothing_into_the_tree_it_scans(tmp_path):
    """Scanned twice with bytecode writing on, an exported tree is clean both times and holds
    the same files afterwards: the scanner's own imports leave no bytecode in it."""
    dest = _tree_with_scanner(tmp_path)
    (dest / "README.md").write_text("See tools/leak_scan.py.\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("SWI3S_LEAK_PATTERNS", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    before = sorted(p.relative_to(dest) for p in dest.rglob("*"))
    for _ in range(2):
        r = subprocess.run([sys.executable, str(dest / "tools" / "leak_scan.py"),
                            f"--tree={dest}"], cwd=dest, capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(p.relative_to(dest) for p in dest.rglob("*")) == before


def test_the_walk_skips_what_the_trees_gitignore_excludes_and_nothing_by_name(
        tmp_path, monkeypatch):
    """An exported tree is walked whole: a directory named build, dist, env or scratch is
    read unless the tree's own .gitignore excludes it, and so is a `._name` file with no
    `name` beside it. What .gitignore excludes is counted, not silently dropped."""
    mod = _load()
    files = {
        ".gitignore": "__pycache__/\n*.py[cod]\n/out/\nnative/build/\n"
                      "/frame.json          # trailing text makes this pattern literal\n",
        "examples/env/notes.md": "x", "packaging/dist/readme.md": "x",
        "scratch/keep.md": "x", "native/dev_docs/a.md": "x", "._lonely.md": "x",
        "frame.json": "{}", "notes.md": "x", "._notes.md": "x",
        "pkg/__pycache__/m.cpython-312.pyc": "x", "pkg/m.pyc": "x", "out/a.txt": "x",
        "sub/out/b.txt": "x", "native/build/c.o": "x", "build/native/build/d.o": "x",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(mod, "_ROOT", str(tmp_path))
    assert mod._files(None) == sorted([
        ".gitignore", "._lonely.md", "build/native/build/d.o", "examples/env/notes.md",
        "frame.json", "native/dev_docs/a.md", "notes.md", "packaging/dist/readme.md",
        "scratch/keep.md", "sub/out/b.txt"])
    assert mod._SKIPPED == sorted(["._notes.md", "native/build/", "out/", "pkg/__pycache__/",
                                   "pkg/m.pyc"])


def test_a_gitignore_with_a_re_include_skips_nothing(tmp_path, monkeypatch):
    """`!` re-includes are not evaluated, so a .gitignore using one excludes nothing rather
    than too much."""
    mod = _load()
    (tmp_path / ".gitignore").write_text("build/\n!build/keep.md\n", encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "keep.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(mod, "_ROOT", str(tmp_path))
    assert mod._files(None) == [".gitignore", "build/keep.md"]


def test_an_empty_pattern_file_is_reported_as_covering_nothing(tmp_path):
    pats = tmp_path / "patterns.txt"
    pats.write_text("# comments only\n\n", encoding="utf-8")
    dest = _tree_with_scanner(tmp_path)
    env = dict(os.environ, SWI3S_LEAK_PATTERNS=str(pats))
    r = subprocess.run([sys.executable, str(dest / "tools" / "leak_scan.py")], cwd=dest,
                       capture_output=True, text=True, env=env)
    assert "0 site-specific" in r.stdout and "holds NO patterns" in r.stdout, r.stdout


def _scan_tree_with_patterns(tmp_path, patterns: bytes, files: dict[str, str]):
    """Run the scanner over a tree of `files` with a site-pattern file holding `patterns`."""
    import shutil
    tree = tmp_path / "scanned"
    shutil.rmtree(tree, ignore_errors=True)
    for rel, body in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(body, encoding="utf-8")
    pats = tmp_path / "patterns.txt"
    pats.write_bytes(patterns)
    env = dict(os.environ, SWI3S_LEAK_PATTERNS=str(pats))
    return subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                           f"--tree={tree}"], capture_output=True, text=True, env=env)


def test_a_byte_order_mark_in_the_pattern_file_does_not_disable_its_first_line(tmp_path):
    """An editor's UTF-8 byte-order mark is not part of the first pattern: a leading comment
    is still a comment, a leading `published-only:` line still takes its prefix, and a leading
    pattern still matches."""
    mark, tier = b"\xef\xbb\xbf", _load()._INTERNAL_TIER
    commented = _scan_tree_with_patterns(tmp_path, mark + b"# a comment\n",
                                         {"a.md": "the zzqq-host machine\n"})
    assert "0 site-specific" in commented.stdout and "holds NO patterns" in commented.stdout
    leading = _scan_tree_with_patterns(tmp_path, mark + b"zzqq-host\n",
                                       {"a.md": "the zzqq-host machine\n"})
    assert leading.returncode == 1 and "zzqq-host" in leading.stdout, leading.stdout
    prefixed = _scan_tree_with_patterns(tmp_path, mark + b"published-only:zzqq-host\n",
                                        {tier + "n.md": "the zzqq-host machine\n"})
    assert prefixed.returncode == 0 and "no leaks found" in prefixed.stdout, prefixed.stdout


def test_a_site_pattern_reaches_the_scanners_own_files(tmp_path):
    """The scanner and its test hold the structural patterns as source and are exempt from
    those only: a site pattern written in either is a hit."""
    got = _scan_tree_with_patterns(tmp_path, b"zzqq-host\n", {
        "tools/leak_scan.py": "# the zzqq-host machine\n",
        "tests/test_leak_scan.py": "# the zzqq-host machine\n"})
    assert got.returncode == 1, got.stdout
    assert "tools/leak_scan.py:1" in got.stdout and "tests/test_leak_scan.py:1" in got.stdout


def test_a_published_only_pattern_holds_in_published_paths_and_not_in_the_internal_tier(tmp_path):
    """A `published-only:` pattern matches the content and the name of a file that is
    published, and neither in the internal tier, which is pruned before publishing; every
    other pattern applies there too."""
    pats = b"published-only:zzqq-vendor\n"
    tier = _load()._INTERNAL_TIER
    internal = _scan_tree_with_patterns(tmp_path, pats, {
        tier + "note.md": "a zzqq-vendor capture\n",
        tier + "zzqq-vendor.md": "text\n", "a.md": "text\n"})
    assert internal.returncode == 0 and "no leaks found" in internal.stdout, internal.stdout
    other = _scan_tree_with_patterns(tmp_path, pats + b"zzqq-host\n",
                                     {tier + "note.md": "the zzqq-host machine\n"})
    assert other.returncode == 1, "an ordinary site pattern still applies in the internal tier"
    in_content = _scan_tree_with_patterns(tmp_path, pats, {"docs/a.md": "a zzqq-vendor capture\n"})
    assert in_content.returncode == 1 and "docs/a.md:1" in in_content.stdout, in_content.stdout
    in_name = _scan_tree_with_patterns(tmp_path, pats, {"docs/zzqq-vendor.md": "text\n"})
    assert in_name.returncode == 1 and "IN THE FILE NAME" in in_name.stdout, in_name.stdout


# --------------------------------------------------------------- symlinks and --tree=DIR

def test_a_symlink_to_a_directory_is_listed_and_scanned_by_its_target(tmp_path, monkeypatch):
    """git stores a symlink as its target path, whatever it points at, so the walk lists a
    link to a directory as a file, does not descend into it, and scans the target path."""
    mod = _load()
    dest = _tree_with_scanner(tmp_path)
    (dest / "data").mkdir()
    (dest / "data" / "a.txt").write_text("x\n", encoding="utf-8")
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "b.txt").write_text("x\n", encoding="utf-8")
    (dest / "elsewhere").mkdir()
    symlink_or_skip(str(dest / "elsewhere"), dest / "data" / "captures")
    symlink_or_skip(str(outside), dest / "data" / "linked")
    monkeypatch.setattr(mod, "_ROOT", str(dest))
    files = mod._files(None)
    assert files == ["data/a.txt", "data/captures", "data/linked", "tools/leak_scan.py",
                     "tools/outcome.py", "tools/proctree.py"]
    assert mod._contents("data/captures", None) == [
        ("data/captures", os.fsencode(str(dest / "elsewhere")))]
    env = {k: v for k, v in os.environ.items() if k != "SWI3S_LEAK_PATTERNS"}
    r = subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                        f"--tree={dest}"], cwd=_ROOT, capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "data/captures:1: absolute path of the tree" in r.stdout, \
        r.stdout
    assert ": 6 files" in r.stdout, r.stdout


def test_tree_scans_a_directory_with_this_checkouts_patterns(tmp_path):
    """--tree=DIR walks DIR with the scanner's own patterns, including the absolute path of
    the checkout the scanner is in, whatever scanner copy DIR holds."""
    dest = tmp_path / "tree"
    dest.mkdir()
    (dest / "README.md").write_text("A bus analyzer.\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "SWI3S_LEAK_PATTERNS"}
    run = [sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"), f"--tree={dest}"]
    r = subprocess.run(run, cwd=str(tmp_path), capture_output=True, text=True, env=env)
    assert r.returncode == 0 and f"the tree at {dest}: 1 files" in r.stdout, r.stdout
    (dest / "golden.json").write_text('{"source": "%s/data/x.csv"}\n' % _ROOT,
                                      encoding="utf-8")
    r = subprocess.run(run, cwd=str(tmp_path), capture_output=True, text=True, env=env)
    assert r.returncode == 1 and "absolute path of the scanner's checkout" in r.stdout, r.stdout


@pytest.mark.parametrize("args", [("--tree=/nonexistent/tree/dir",),
                                  ("--tree=.", "HEAD"),
                                  ("--tree=.", "--text=README.md"),
                                  ("HEAD", "other"), ("HEAD", "--text=README.md")])
def test_a_tree_option_that_cannot_be_honoured_is_refused(args):
    r = _run(*args)
    assert r.returncode == 2 and "no leaks found" not in r.stdout, r.stdout


def test_a_tree_with_no_files_is_not_a_clean_scan(tmp_path):
    r = _run(f"--tree={tmp_path}")
    assert r.returncode == 2 and "no leaks found" not in r.stdout, r.stdout


def test_a_directory_the_scan_cannot_list_is_a_failure(tmp_path):
    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("permissions do not hide a directory here")
    (tmp_path / "ok.md").write_text("clean\n", encoding="utf-8")
    (tmp_path / "sealed").mkdir()
    (tmp_path / "sealed" / "inside.md").write_text("clean\n", encoding="utf-8")
    (tmp_path / "sealed").chmod(0)
    try:
        r = _run(f"--tree={tmp_path}")
    finally:
        (tmp_path / "sealed").chmod(0o700)
    assert r.returncode == 2 and "COULD NOT BE READ" in r.stdout and "sealed/" in r.stdout, r.stdout
    assert "no leaks found" not in r.stdout


# UTF-16 without a byte-order mark is accepted only when the NULs of ASCII-range text fall
# on one side of the pairs, in at least 40% of them (and few on the other side).
def _pairs(n, nul_odd=0, nul_even=0):
    """`n` byte pairs: the first `nul_odd` end in a NUL, the next `nul_even` start with one,
    the rest hold two printable bytes."""
    return b"".join(b"A\0" if i < nul_odd else b"\0A" if i < nul_odd + nul_even else b"AB"
                    for i in range(n))


@pytest.mark.parametrize("sample, codec", [
    (_pairs(100, nul_odd=40), "utf-16-le"), (_pairs(100, nul_odd=39), None),
    (_pairs(100, nul_even=40), "utf-16-be"), (_pairs(100, nul_even=39), None),
    (_pairs(100, nul_odd=45, nul_even=5), "utf-16-le"),
    (_pairs(100, nul_odd=45, nul_even=6), None),
    (_pairs(100, nul_even=45, nul_odd=5), "utf-16-be"),
    (_pairs(100, nul_even=45, nul_odd=6), None),
    (b"", None)])
def test_the_utf16_detection_thresholds(sample, codec):
    assert _load()._utf16_codec(sample) == codec


@pytest.mark.parametrize("printable, text", [(95, True), (91, True), (90, False), (85, False),
                                             (50, False)])
def test_utf16_is_text_only_when_nearly_all_of_it_is_printable(printable, text):
    chars = "A" * printable + "\x01" * (100 - printable)
    decoded, is_binary = _read(chars.encode("utf-16-le"))
    assert is_binary is (not text)
    assert (decoded == chars) is text       # text is the decoded characters, not byte runs


def test_a_binary_yields_its_printable_runs_of_four_or_more_bytes_only():
    raw = (b"\x01abc\x02" + b"\x01abcd\x02") * 20 + b"\0" * 4
    decoded, is_binary = _read(raw)
    assert is_binary
    assert "abcd" in decoded and "abc\n" not in decoded.replace("abcd", "")


# ------------------------------------------------- the matchers do not depend on spelling
# Each point is a line the scan reports (E) or must not report (N). The points are scanned
# as files of one tree, so one scan answers them all.
_U, _H = "Users", "home"


def _reported(points: dict[str, str], tmp_path, monkeypatch, capsys,
              names: bool = False, why: str = "") -> set[str]:
    """The keys of `points` whose text the tree scan reports: in a file's content, or with
    `names` as a file's name; with `why`, only a report giving that reason counts."""
    tree = tmp_path / "points"
    tree.mkdir()
    keys = sorted(points)
    for i, key in enumerate(keys):
        if names:
            (tree / f"{i:04d} {points[key]}").write_text("x\n", encoding="utf-8")
        else:
            (tree / f"f{i:04d}.txt").write_text(points[key] + "\n", encoding="utf-8")
    monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
    monkeypatch.setattr(sys, "argv", ["leak_scan.py", f"--tree={tree}"])
    _load().main()
    out = capsys.readouterr().out
    marks = [f"  {i:04d} " if names else f"  f{i:04d}.txt:" for i in range(len(keys))]
    lines = [line for line in out.splitlines() if why in line]
    return {key for key, mark in zip(keys, marks) if any(mark in line for line in lines)}


_OWN = "absolute path of the tree being scanned"


def _assert_points(expected: dict[str, tuple[str, str]], tmp_path, monkeypatch, capsys,
                   names: bool = False, why: str = "") -> None:
    """Every E point reported and no N point: `expected` maps a key to (text, "E" or "N");
    with `why`, only a report giving that reason counts."""
    got = _reported({k: t for k, (t, _e) in expected.items()}, tmp_path, monkeypatch, capsys,
                    names, why)
    wrong = sorted(k for k, (_t, e) in expected.items() if (k in got) != (e == "E"))
    assert wrong == [], f"{len(wrong)} of {len(expected)} wrong: {wrong[:30]}"


_HEADERS = {"RSA": "RSA PRIVATE KEY-----", "DSA": "DSA PRIVATE KEY-----",
            "EC": "EC PRIVATE KEY-----", "OPENSSH": "OPENSSH PRIVATE KEY-----",
            "PGP": "PGP PRIVATE KEY BLOCK-----", "PKCS8": "PRIVATE KEY-----",
            "PKCS8-ENC": "ENCRYPTED PRIVATE KEY-----", "DH": "DH PRIVATE KEY-----",
            "ECDSA": "ECDSA PRIVATE KEY-----"}
_CARRIERS = {"bare line": "{h}", "json string": '{{"key": "{h}\\nMIIEvQIBADAN\\n"}}',
             "python literal": 'KEY = """{h}', "lower case": "{hl}"}


def _key_points() -> dict[str, tuple[str, str]]:
    heads = {k: "-----BEGIN " + v for k, v in _HEADERS.items()}
    heads["SSH2-ENC"] = "---- BEGIN SSH2 ENCRYPTED " + "PRIVATE KEY ----"
    heads["PUTTY2"] = "PuTTY-User-Key-" + "File-2: ssh-rsa"
    heads["PUTTY3"] = "PuTTY-User-Key-" + "File-3: ssh-ed25519"
    points = {f"{k} / {c}": (t.format(h=h, hl=h.lower()), "E")
              for k, h in heads.items() for c, t in _CARRIERS.items()}
    points["dashless upper case"] = ("BEGIN RSA " + "PRIVATE KEY", "E")
    points["control: public armour"] = ("-----BEGIN PGP PUBLIC KEY BLOCK-----", "N")
    points["control: prose"] = ("Keys begin with the private key's header.", "N")
    points["control: prose upper"] = ("begin with the " + "PRIVATE KEY", "N")
    return points


def test_every_private_key_header_is_found(tmp_path, monkeypatch, capsys):
    _assert_points(_key_points(), tmp_path, monkeypatch, capsys)


def _windows_file_name(text: str) -> str | None:
    """`text` as a file name every platform can hold: `/` as `-` and a trailing dot or space
    dropped, or None when it holds a character Windows forbids in a name."""
    text = text.replace("/", "-").rstrip(". ")
    return None if any(c in '<>:"\\|?*' or ord(c) < 32 for c in text) else text


def test_every_private_key_header_is_found_in_a_file_name(tmp_path, monkeypatch, capsys):
    """Each header that a file name can hold on every platform, as one: a header with a
    character Windows forbids in a name (the PuTTY headers' `:`) is skipped here, and is
    pinned in a file's content by the test above."""
    points = {k: (n, e) for k, (t, e) in _key_points().items()
              if (k.endswith("bare line") or k.startswith("control"))
              and (n := _windows_file_name(t)) is not None}
    assert {"PUTTY2 / bare line", "PUTTY3 / bare line"}.isdisjoint(points)
    assert "RSA / bare line" in points and "control: prose" in points
    _assert_points(points, tmp_path, monkeypatch, capsys, names=True)


def test_a_file_name_windows_cannot_hold_is_not_written():
    assert _windows_file_name("PuTTY-User-Key-File-2: ssh-rsa") is None
    assert _windows_file_name("a <b>") is None and _windows_file_name("a\\b") is None
    assert _windows_file_name("Keys end with a dot. ") == "Keys end with a dot"
    assert _windows_file_name("-----BEGIN RSA KEY-----/x") == "-----BEGIN RSA KEY------x"


def test_every_home_path_spelling_is_found(tmp_path, monkeypatch, capsys):
    points = {}
    for (sk, s), (nk, n) in itertools.product(escape_forms.SEPARATORS.items(),
                                              escape_forms.NAMES.items()):
        points[f"/Users {sk} {nk}"] = (f"open {s}{_U}{s}{n}{s}notes.md", "E")
        points[f"/home {sk} {nk}"] = (f"open {s}{_H}{s}{n}{s}notes.md", "E")
    windows = {"C:\\": "C:\\{u}\\{n}\\x", "C:\\\\ (json)": "C:\\\\{u}\\\\{n}\\\\x",
               "C:/": "C:/{u}/{n}/x", "c:\\ lower drive": "c:\\{ul}\\{n}\\x",
               "UNC": "\\\\host\\c$\\{u}\\{n}\\x", "%5C": "C:%5C{u}%5C{n}%5Cx",
               "Documents and Settings": "C:\\Documents and Settings\\{n}\\x",
               "WSL": "\\\\wsl$\\Ubuntu\\{h}\\{n}\\x", "WSL localhost": "//wsl.localhost/Ubuntu/{h}/{n}/x"}
    for (wk, w), (nk, n) in itertools.product(windows.items(), escape_forms.NAMES.items()):
        points[f"{wk} {nk}"] = ("at " + w.format(u=_U, ul=_U.lower(), h=_H, n=n), "E")
    _assert_points(points, tmp_path, monkeypatch, capsys)


# Each operating system's home root after whatever mounts it, by its first component.
_MOUNTED_ROOTS = {"macOS data volume": "/System/Volumes/Data/{u}", "WSL drive": "/mnt/c/{u}",
                  "Git Bash drive": "/c/{u}", "Cygwin drive": "/cygdrive/c/{u}",
                  "WSL drive D&S": "/mnt/d/Documents and Settings",
                  "Git Bash drive home": "/c/{h}", "file URL drive": "file:///C:/{u}",
                  "file URL D&S": "file:///C:/Documents and Settings",
                  "long-path drive": "\\\\?\\C:\\Documents and Settings",
                  "BSD": "/usr/{h}", "image-based Linux": "/var/{h}", "Solaris": "/export/{h}",
                  "automount": "/net/fileserver/{h}", "NAS mount": "/mnt/nas/{h}",
                  "NFS export": "/srv/nfs/{h}", "backup mount": "/mnt/backup/{u}",
                  "drive folder": "D:/backup/{u}", "drive folder D&S": "D:/old/Documents and Settings",
                  "network share": "\\\\nas\\share\\{u}", "file URL mount": "file:///mnt/nas/{h}",
                  "removable media": "/media", "removable media under run": "/run/media"}


def test_a_home_root_after_any_mount_is_found(tmp_path, monkeypatch, capsys):
    """Every mounted root × every separator spelling × a name, and the controls: the same
    components inside a relative path or a URL's path."""
    points = {}
    for (rk, r), (sk, s) in itertools.product(_MOUNTED_ROOTS.items(),
                                              escape_forms.SEPARATORS.items()):
        root = r.format(u=_U, h=_H)
        if not root.startswith(("file:", "\\")):
            root = root.replace("/", s)
        points[f"{rk} {sk}"] = (f"open {root}{s}jdoe{s}notes.md", "E")
    for i, control in enumerate(["docs/{h}/x", "docs/usr/{h}/x", "src/c/{u}/x",
                                 "src/mnt/c/{u}/x", "https://example.invalid/{u}/x",
                                 "https://example.invalid/var/{h}/x", "a/System/Volumes/Data/x",
                                 "docs/mnt/nas/{h}/x", "https://example.invalid/srv/{h}/x",
                                 "src/media/x", "https://example.invalid/media/x"]):
        points[f"control {i}"] = (control.format(u=_U, h=_H), "N")
    _assert_points(points, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("text", ["/{h}/$USER/x", "C:\\{u}\\%USERNAME%\\x", "/{u}/{{user}}/x",
                                  "/{u}/<name>", "/{h}/${{USER}}", "/{h}/$(whoami)/x"])
def test_a_placeholder_is_not_a_home(text, tmp_path, monkeypatch, capsys):
    _assert_points({"p": (text.format(h=_H, u=_U), "N")}, tmp_path, monkeypatch, capsys)


def test_the_ci_account_is_exempt_only_as_itself(tmp_path, monkeypatch, capsys):
    home = "/" + _H + "/"
    points = {t: (home + t, e) for t, e in [
        ("runner/work/x", "N"), ("runner", "N"), ("runner.", "N"), ("Runner/x", "E"),
        ("RUNNER/x", "E"), ("runner-ops/x", "E"), ("runner.bak/x", "E"), ("runner+jdoe/x", "E"),
        ("runner/../jdoe/x", "E"), ("runner@example/x", "E"), ("runner%2Fjdoe", "E"),
        ("runner\\jdoe", "E"), ("runner\\nancy/x", "E"), ("runner:", "N"), ("runner,", "N"),
        ("runner;", "N"), ("runner]", "N"), ("runner}", "N"), ("runner\\n\"", "N"),
        ("runner\\t", "N"), ("runner:/bin/sh", "N"), ("runner?", "N"), ("runner*", "N"),
        ("runner|x", "N"), ("runner\\nancy\\x", "E"), ("runner\\t.bak/x", "E")]}
    points["drive"] = ("C:" + home + "runner/x", "E")
    points["in parentheses"] = ("(" + home + "runner)", "N")
    points["in a literal"] = ('print("' + home + 'runner\\n")', "N")
    points["a literal's line break before a word"] = ('"' + home + 'runner\\nfoo"', "N")
    # every run of one to three literal escapes of a blank or a line end: the account itself
    # before the end, a quote or a blank, and a path where a separator follows in the component
    for run in itertools.chain.from_iterable(
            itertools.product(("\\n", "\\r", "\\t"), repeat=n) for n in (1, 2, 3)):
        escapes = "".join(run)
        for after, e in (("", "N"), ('"', "N"), (" x", "N"), ("foo/x", "E"), ("foo\\x", "E")):
            points[f"escapes {escapes} then {after!r}"] = (home + "runner" + escapes + after, e)
    _assert_points(points, tmp_path, monkeypatch, capsys)


def test_volume_icloud_and_container_paths_in_every_spelling(tmp_path, monkeypatch, capsys):
    v, lib = "/Vol" + "umes/", "Library/"
    points = {k: (t, "E") for t, k in [
        (v + "Backup/x", "volume raw"), ("cd " + v + "Backup", "volume, no trailing /"),
        (v + "My Disk/x", "volume with blank"), (v.lower() + "backup/x", "volume lower case"),
        (v.replace("/", "\\/") + "Backup\\/x", "volume json"),
        (v.replace("/", "%2F") + "Backup%2Fx", "volume %2F"),
        (v + "My\\ Disk/x", "volume shell-escaped blank"),
        (lib + "Mobile Documents/com~apple~" + "CloudDocs/x", "icloud raw"),
        (lib + "Mobile%20Documents/x", "icloud %20"),
        (lib + "Mobile\\ Documents/x", "icloud shell-escaped blank"),
        (lib + "Mobile&#32;Documents/x", "icloud &#32;"),
        ("com%7Eapple%7E" + "CloudDocs", "icloud %7E"),
        ("/" + lib + "Containers/com.x/Data", "container raw"),
        ("/" + lib + "Group Containers/group.com.x/", "group container"),
        ("/" + lib + "Group\\ Containers/group.com.x/", "group container shell-escaped"),
        ("/" + lib + "Daemon Containers/x/", "daemon container"),
        ("\\/" + lib.replace("/", "\\/") + "Containers\\/x", "container json"),
        ("%2F" + lib.replace("/", "%2F") + "Containers%2Fx", "container %2F"),
        ("Mobile Documents/iCloud~com~app/x", "icloud without Library/"),
        ("cd 'Mobile Documents/'", "icloud quoted, without Library/"),
        ("C:\\x\\Mobile Documents\\y", "icloud with backslashes, without Library/")]}
    points.update({t: (t, "N") for t in [
        "https://example.invalid/volumes/3/", "the volumes of data",
        "mobile documents and desktop documents", "users/ and home/ are ordinary words",
        "the /" + _U + "/ directory"]})
    _assert_points(points, tmp_path, monkeypatch, capsys)


def test_every_escape_form_decodes_in_range_and_stays_text_out_of_it():
    """Every escape `canonical` reads, at and past its range's edges, alone, in a run and
    inside a line: an octal escape from \\000 to \\777, every \\xHH, \\u and \\U around the
    surrogates and past U+10FFFF, decimal and hexadecimal references past U+10FFFF and at the
    surrogates, a name no character has, and %-escapes that form no UTF-8. Each decodes in
    range and is left as text out of it; none raises."""
    ls = _load()
    forms = [f"\\{n:03o}" for n in range(0o1000)] + [f"\\x{n:02X}" for n in range(256)]
    forms += [f"\\u{n:04X}" for n in (0, 0x41, 0xD7FF, 0xD800, 0xDFFF, 0xE000, 0xFFFF)]
    forms += [f"\\U{n:08X}" for n in (0x41, 0xD800, 0x10FFFF, 0x110000, 0xFFFFFFFF)]
    forms += [f"&#{n};" for n in (0, 65, 0xD800, 0x10FFFF, 0x110000, 9999999)]
    forms += [f"&#x{n:X};" for n in (0, 0x41, 0xDFFF, 0x10FFFF, 0x110000, 0xFFFFFF)]
    forms += ["\\N{LATIN SMALL LETTER A}", "\\N{NO SUCH CHARACTER}", "%FF", "%C3%A9", "%C3",
              "&amp;", "&nosuch;"]
    wrong = []
    for form in forms:
        for line in (form, form * 3, f"see {form}/home x", form + "\\101"):
            try:
                ls.forms(line)
                decoded = ls.canonical(form)
            except Exception as e:      # noqa: BLE001 — any exception is the finding
                wrong.append(f"{line!r}: {type(e).__name__}")
                continue
        octal = re.fullmatch(r"\\([0-7]{3})", form)
        if octal and int(octal[1], 8) > 0o377 and decoded != form:
            wrong.append(f"{form!r} decoded to {decoded!r}")
    assert ls.canonical("\\101") == "A" and ls.canonical("\\x41") == "A"
    assert wrong == [], f"{len(wrong)} of {len(forms)} wrong: {wrong[:20]}"


def _own_path_spellings(root: str, flavour) -> dict:
    """point -> (text, "E" or "N"): the tree's own path `root`, a `flavour` path (posixpath or
    ntpath), in every spelling, each built from the root's own separators and, for a Windows
    root, from `/` too: as written, quoted, a file URL, its separators escaped, doubled and
    %-encoded, a `.` segment after the anchor and inside it, ending at a separator, a quote,
    whitespace or the end; a sibling whose name only begins with the tree's is not the tree."""
    seps = [flavour.sep] + (["/"] if flavour.sep != "/" else [])
    points = {}
    for sep in seps:
        drive, rest = flavour.splitdrive(root)
        parts = [p for p in rest.replace(flavour.sep, "/").split("/") if p]
        anchor = drive + sep
        spelled = anchor + sep.join(parts)
        doubled = anchor + (sep * 2).join(parts)
        dotted = anchor + "." + sep + sep.join(parts)
        inner = anchor + sep.join(parts[:1] + ["."] + parts[1:])
        escaped = {"/": "\\/", "\\": "\\\\"}[sep]
        url = "file://" + ("/" if drive else "") + spelled.replace("\\", "/")
        for name, text in (("plain", f"see {spelled}{sep}a.md"), ("quoted", f'see "{spelled}" here'),
                           ("space", f"see {spelled} here"), ("end", f"see {spelled}"),
                           ("file URL", f"see {url}/a.md"),
                           ("escaped", "see " + spelled.replace(sep, escaped) + escaped + "a.md"),
                           ("doubled", f"see {doubled}{sep}{sep}a.md"),
                           ("%-encoded", "see " + spelled.replace(sep, "%2F" if sep == "/" else "%5C")
                            + "%2Fa.md"),
                           ("dot after the anchor", f"see {dotted}{sep}a.md"),
                           ("dot inside", f"see {inner}{sep}a.md")):
            points[f"{name} {sep}"] = (text, "E")
        points[f"control: sibling - {sep}"] = (f"see {spelled}-old{sep}a.md", "N")
        points[f"control: sibling word {sep}"] = (f"see {spelled}2{sep}a.md", "N")
    return points


def test_the_scanned_trees_own_path_in_every_spelling(tmp_path, monkeypatch, capsys):
    """This platform's own tree path, through the whole scan."""
    root = str(tmp_path / "points")
    _assert_points(_own_path_spellings(root, os.path), tmp_path, monkeypatch, capsys, why=_OWN)


@pytest.mark.parametrize("flavour,root", [
    (posixpath, "/home/someone/tmp/pytest-1/points"),
    (ntpath, "C:\\Users\\someone\\AppData\\Local\\Temp\\pytest-1\\points")])
def test_a_trees_own_path_of_either_flavour_in_every_spelling(monkeypatch, flavour, root):
    """The own-path rule for a POSIX and a Windows root under a home folder, on every
    platform, in every spelling of `_own_path_spellings`. The line's home path is another
    finding; only the own-path reason counts here."""
    ls = _load()
    monkeypatch.setattr(ls, "os", types.SimpleNamespace(path=flavour))
    points = _own_path_spellings(root, flavour)
    points["control: sibling ."] = (f"see {root}.old{flavour.sep}a.md", "N")
    patterns = [(m, w, False, True) for m, w in ls._STRUCTURAL + ls._own_path_patterns(root)]
    got = {k for k, (text, _e) in points.items()
           if any(why == _OWN for _t, why in ls._line_hits(text, "utf-8", patterns,
                                                            internal=False, defines_them=False))}
    wrong = sorted(k for k, (_t, e) in points.items() if (k in got) != (e == "E"))
    assert wrong == [], f"{len(wrong)} of {len(points)} wrong: {wrong}"


_KEY_NAMES = ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "id_rsa.pub", "id_ed25519_sk",
              "id_ecdsa_sk", "id_rsa_work", "id_rsa-github", "id_ed25519.old", "id_rsa2",
              "id_xmss", "identity"]
_COMMANDS = ["ssh -i ~/.ssh/work host", "ssh  -i  ~/.ssh/work host",
             "ssh -p 2222 -i ~/.ssh/work host", "ssh -o IdentitiesOnly=yes -i ~/.ssh/work host",
             "ssh -i~/.ssh/work host", "ssh -vi ~/.ssh/work host", "ssh -Ai ~/.ssh/work host",
             "ssh -4i ~/.ssh/work host", "scp -i ~/.ssh/work f host:", "sftp -i ~/.ssh/work host",
             "ssh.exe -i C:\\keys\\work host", "rsync -e 'ssh -i ~/.ssh/work' a b",
             "GIT_SSH_COMMAND='ssh -o X=Y -i ~/.ssh/work'",
             "['ssh', '-i', '~/.ssh/work', 'host']", '["ssh","-i","/keys/work"]',
             "IdentityFile ~/.ssh/work", "ssh-add ~/.ssh/work", "ssh host -i ~/.ssh/work",
             "ssh -p 2222 \\\n  -i ~/.ssh/work host", "ssh -o IdentityFile=/keys/work host"]


# Markup a command is written in: (opening, closing).
_MARKUP = {"backticks": ("`", "`"), "code element": ("<code>", "</code>"),
           "table cell": ("<td>", "</td>"), "emphasis": ("*", "*"), "strong": ("**", "**"),
           "quote": ("> ", ""), "html quote": ("<blockquote>", "</blockquote>")}
_SSH_CONFIG = ["IdentityFile ~/.ssh/work", "IdentityFile=~/.ssh/work", "IdentityFile = ~/.ssh/work",
               "  identityfile=/keys/work", "Host x\n  IdentityFile= ~/.ssh/work"]


def test_every_key_file_name_and_identity_option_is_found(tmp_path, monkeypatch, capsys):
    points = {f"name {n}": (f"cp ~/.ssh/{n} .", "E") for n in _KEY_NAMES}
    points.update({f"command {c}": (c, "E") for c in _COMMANDS + _SSH_CONFIG})
    points.update({f"{m} {c}": (f"run {o}{c}{e} now", "E") for (m, (o, e)), c in
                   itertools.product(_MARKUP.items(), _COMMANDS[:10] + _SSH_CONFIG[:3])})
    points.update({f"control {m}": (f"run {o}ssh -i $KEY host{e}", "N")
                   for m, (o, e) in _MARKUP.items()})
    points["control IdentityFile placeholder"] = ("IdentityFile=$KEY", "N")
    points.update({f"control prose {i}": (t, "N") for i, t in enumerate([
        "a `$`-prefixed `ssh -i` argument", "an ssh_config `IdentityFile` line",
        "the <code>ssh -i</code> option", "*ssh -i* takes a key", "`ssh-add` loads a key",
        "ssh -i <key> host"])})
    points.update({f"control {c}": (c, "N") for c in [
        'ssh -i "$KEY" host', "ssh host grep -i pat", "ssh -- host -i k",
        "the identity of the user", "scp f host: -i k", "ssh -i ${KEY} host"]})
    _assert_points(points, tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("text", ["docs/{h}/x", "src/{u}/x", "src//{h}/x", "the {h}/ page",
                                  "see docs/{h}/x and src\\{u}\\x"])
def test_a_relative_path_holding_home_or_users_is_not_a_home(text, tmp_path, monkeypatch, capsys):
    _assert_points({"p": (text.format(h=_H, u=_U), "N")}, tmp_path, monkeypatch, capsys)


def _site_forms(word: str) -> dict[str, str]:
    """`word` hidden by an invisible character or an escape of one of its letters."""
    mid = len(word) // 2
    return {"raw": word, "zero width space": word[:mid] + "\u200b" + word[mid:],
            "soft hyphen": word[:mid] + "\u00ad" + word[mid:],
            "&#dec;": word[:mid] + f"&#{ord(word[mid])};" + word[mid + 1:],
            "%XX": word[:mid] + f"%{ord(word[mid]):02X}" + word[mid + 1:],
            "\\u": word[:mid] + f"\\u{ord(word[mid]):04x}" + word[mid + 1:],
            "\\x": word[:mid] + f"\\x{ord(word[mid]):02x}" + word[mid + 1:]}


@pytest.mark.parametrize("published_only", [False, True])
def test_a_site_pattern_matches_through_invisibles_and_escapes(published_only, tmp_path):
    word = "contoso" + "ware"
    pats = tmp_path / "patterns.txt"
    pats.write_text(("published-only:" if published_only else "") + word + "\n",
                    encoding="utf-8")
    tree = tmp_path / "tree"
    tree.mkdir()
    forms = _site_forms(word)
    for i, text in enumerate(forms.values()):
        (tree / f"f{i}.txt").write_text(f"by {text} here\n", encoding="utf-8")
    env = dict(os.environ, SWI3S_LEAK_PATTERNS=str(pats))
    r = subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                        f"--tree={tree}"], capture_output=True, text=True, env=env)
    missed = [k for i, k in enumerate(forms) if f"f{i}.txt:" not in r.stdout]
    assert missed == [], r.stdout


def test_canonical_is_bounded_and_quick():
    """An ASCII line holding none of & % \\ is returned as it is, and decoding stops after four
    layers of escapes."""
    mod = _load()
    line = "plain words, numbers 12 and paths a/b/c " * 100
    assert mod.canonical(line) is line
    layered = "x"
    for _ in range(5):
        layered = "".join(f"%{b:02X}" for b in layered.encode())
    assert mod.canonical(layered) != "x"
    four = "x"
    for _ in range(4):
        four = "".join(f"%{b:02X}" for b in four.encode())
    assert mod.canonical(four) == "x"


# (site pattern, a line it finds): each compiles and runs on its own, whatever its neighbours hold.
_SELF_CONTAINED = [("(qq)rr", "qqrr"), ("(zebra)\\1", "a zebrazebra here"),
                   ("(?i)giraffe", "GIRAFFE"), ("(?P<n>okapi)", "okapi"), ("(?P<n>tapir)", "tapir"),
                   ("(?x) gnu \\s+ yak  # a verbose pattern", "gnu yak"), ("(?s)emu.", "emu!"),
                   ("(?P<m>lynx)(?P=m)", "lynxlynx")]


def test_each_site_pattern_compiles_and_runs_on_its_own(tmp_path):
    """Backreferences, inline global flags and a group name two patterns share: every pattern
    finds its line and none stops the scan."""
    pats = tmp_path / "patterns.txt"
    pats.write_text("".join(p + "\n" for p, _line in _SELF_CONTAINED), encoding="utf-8")
    tree = tmp_path / "tree"
    tree.mkdir()
    for i, (_p, line) in enumerate(_SELF_CONTAINED):
        (tree / f"f{i}.txt").write_text(line + "\n", encoding="utf-8")
    (tree / "clean.txt").write_text("nothing\n", encoding="utf-8")
    env = dict(os.environ, SWI3S_LEAK_PATTERNS=str(pats))
    r = subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                        f"--tree={tree}"], capture_output=True, text=True, env=env)
    missed = [p for i, (p, _line) in enumerate(_SELF_CONTAINED) if f"f{i}.txt:1:" not in r.stdout]
    assert r.returncode == 1 and missed == [] and "clean.txt" not in r.stdout, r.stdout + r.stderr


# (line, its path form): dot segments resolved component by component, at any depth.
_PATH_FORMS = [("a/./b", "a/b"), ("/./x", "/x"), ("./x", "./x"), ("a/.", "a/."), ("a/./", "a/"),
               ("a/b/../c", "a/c"), ("a/b/../../c", "c"), ("../a/../b", "../b"),
               ("a/../../b", "../b"), ("/../x", "/../x"), ("a/..", "a/.."), ("a/./../b", "b"),
               ("x/.././a/", "./a/"), ("see a/../b and c/./d", "see b and c/d"),
               ("docs\\..\\" + _U + "\\x", _U + "/x"), ("//host/../x", "//x"),
               ("a/" * 3000 + "../" * 3000 + "z", "z"),
               ("/" + "a/./" * 3000 + "z", "/" + "a/" * 3000 + "z")]


@pytest.mark.parametrize("line, form", _PATH_FORMS, ids=[f"{i}" for i in range(len(_PATH_FORMS))])
def test_path_form_resolves_dot_segments_at_any_depth(line, form):
    assert _load().path_form(line) == form


_NOISE = bytes([0, 1, 2, 3, 0xFF, 0xFE, 0x80, 0x90, 7, 0]) * 3
# (name, the bytes of a file): a home path in a reading or an escape of its own.
_SPELLINGS = {
    "utf-16 after a NUL-free 8 KB head": b"plain text line\n" * 600
    + ("C:\\" + _U + "\\jdoe\\x").encode("utf-16-le") + _NOISE,
    "%-encoded Latin-1 byte": ("see %2F" + _U + "%2F%E9lodie%2Fx\n").encode(),
    "byte escape Latin-1": ("see \\x2f" + _U + "\\x2f\\xe9lodie\n").encode()}


@pytest.mark.parametrize("name", sorted(_SPELLINGS))
def test_a_home_path_after_a_text_head_or_escaped_as_latin_1_is_found(name):
    mod = _load()
    lines = [ln for v in mod.text_views(_SPELLINGS[name]) for ln in v.text.splitlines()]
    assert any(_hits(ln) for ln in lines), lines[-5:]


def test_the_scan_catches_the_real_path_of_a_tree_named_through_a_symlink(tmp_path):
    real = tmp_path / "real-tree"
    real.mkdir()
    symlink_or_skip(str(real), tmp_path / "linked")
    (real / "a.md").write_text(f"built in {os.path.realpath(real)}/out\n", encoding="utf-8")
    r = subprocess.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                        f"--tree={tmp_path / 'linked'}"], capture_output=True, text=True,
                       env={k: v for k, v in os.environ.items() if k != "SWI3S_LEAK_PATTERNS"})
    assert r.returncode == 1 and "a.md:1" in r.stdout, r.stdout
