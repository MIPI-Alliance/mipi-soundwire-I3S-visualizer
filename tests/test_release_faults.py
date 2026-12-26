"""The release tools on every path a named file cannot be read or written by
(tests/fault_fs.py's READ_FAULTS), and at the size limits they declare (tests/boundary.py).

leak_scan's `--text=` file and its $SWI3S_LEAK_PATTERNS file, unreadable for each fault, exit 2
naming the file, with no traceback; publish_tree's `--message-out` file that cannot be written is
a named failure of the run. A gzip or zip member is read up to leak_scan's member limit and not a
byte past it; the name review reads a file up to its size limit and lists a larger one by name.
"""
from __future__ import annotations

import io
import os
import shutil
import zipfile

import boundary
import fault_fs
import pytest
from conftest import load_tool, symlink_or_skip

pytestmark = pytest.mark.platform

LS = load_tool("leak_scan")
NR = load_tool("name_review")
PT = load_tool("publish_tree")
_POSIX_ONLY = {"no_permission", "dangling_link", "link_loop"}


def _fault(kind, tmp_path):
    if kind in _POSIX_ONLY and (os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("file modes and symlinks as POSIX has them")
    if kind in ("dangling_link", "link_loop"):
        symlink_or_skip(str(tmp_path / "probe-target"), tmp_path / "probe-link")
        os.remove(tmp_path / "probe-link")
    return fault_fs.unreadable(kind, tmp_path)[0]


@pytest.mark.parametrize("what", ["--text", "patterns"])
@pytest.mark.parametrize("kind", fault_fs.READ_FAULTS)
def test_a_file_the_leak_scan_cannot_read_exits_2_naming_it(kind, what, tmp_path, monkeypatch,
                                                            capsys):
    path = _fault(kind, tmp_path)
    (tmp_path / "t").mkdir(exist_ok=True)
    (tmp_path / "t" / "a.md").write_text("clean\n", encoding="utf-8")
    if what == "patterns":
        monkeypatch.setenv("SWI3S_LEAK_PATTERNS", path)
        argv = [f"--tree={tmp_path / 't'}"]
    else:
        monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
        argv = [f"--text={path}"]
    try:
        code = LS.main(argv)
    except SystemExit as e:
        code = e.code
    err = capsys.readouterr().err
    assert code == 2 and os.path.basename(path)[:40] in err and "Traceback" not in err, err


@pytest.mark.parametrize("kind", ["directory", "through_a_file", "name_too_long"] +
                         ([] if os.name == "nt" else ["no_permission"]))
def test_a_branch_message_that_cannot_be_written_is_a_named_failure(kind, tmp_path, monkeypatch):
    if kind == "no_permission":
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("permissions do not stop root")
        (tmp_path / "ro").mkdir()
        (tmp_path / "ro").chmod(0o500)
        target = str(tmp_path / "ro" / "message.txt")
    else:
        target = fault_fs.unreadable(kind, tmp_path)[0]
    dest = tmp_path / "dest"
    (dest / "swi3s_studio").mkdir(parents=True)
    (dest / "swi3s_studio" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (dest / "docs" / "releases").mkdir(parents=True)
    (dest / "docs" / "releases" / "v1.0.0.md").write_text("# 1.0.0\n\nNotes.\n", encoding="utf-8")
    stubs = {"_assemble": lambda rev, up, d: ([PT._INTERNAL + "n.md"], [], [], frozenset()),
             "check_dangling": lambda *a, **k: [], "check_upstream_sync": lambda *a, **k: [],
             "check_leak_scan": lambda d: [], "check_names": lambda *a: [],
             "build_core": lambda d, w: (None, "stubbed"),
             "run_assembled_suite": lambda d, env: []}
    for name, fn in stubs.items():
        monkeypatch.setattr(PT, name, fn)
    try:
        failures = PT._check_assembled(None, "up", str(dest), str(tmp_path), False, target)
    finally:
        if kind == "no_permission":
            (tmp_path / "ro").chmod(0o700)
    assert [f for f in failures if "could not be written" in f and target in f], failures


def _zip(size: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("m.txt", b"a" * size)
    return out.getvalue()


@pytest.mark.parametrize("limit", [1, 4096])
def test_a_member_is_read_up_to_the_limit_and_not_a_byte_past_it(limit):
    for size in boundary.inside(1, limit):
        assert LS.text_views(_zip(size), limit=limit), size
    for size in [v for v in boundary.outside(1, limit) if 0 < v < 1 << 20]:
        with pytest.raises(LS.NotScanned, match="limit"):
            LS.text_views(_zip(size), limit=limit)


def test_the_name_review_reads_up_to_its_real_size_limit():
    limit = NR._MAX_BYTES
    for size in boundary.inside(1, limit):
        assert NR._text_of(b"a" * size) == "a" * size
    for size in [v for v in boundary.outside(1, limit) if 0 < v <= limit + 1]:
        assert NR._text_of(b"a" * size) is None


def test_a_member_at_the_real_limit_is_read_and_one_byte_past_it_is_not():
    limit = LS._LIMIT
    assert LS.text_views(_zip(limit))
    with pytest.raises(LS.NotScanned, match="limit"):
        LS.text_views(_zip(limit + 1))


def test_a_side_is_printed_whole_up_to_the_cut_and_cut_one_character_past_it():
    for size in boundary.inside(1, PT._SHOWN):
        assert "cut here" not in PT._shown(["a" * size])
    for size in [v for v in boundary.outside(1, PT._SHOWN) if 0 < v <= PT._SHOWN + 1]:
        assert "cut here on screen: 1 more characters" in PT._shown(["a" * size])


def test_a_nul_inside_the_8_kb_head_and_one_past_it_choose_the_reading():
    """A file that is not strict UTF-8 is read as UTF-8 when its first 8 KB hold no NUL, with
    the strings of the rest; a NUL inside them makes it a binary read as strings only."""
    head = 8192
    for size in boundary.inside(1, head):
        views = LS._views(b"a" * (size - 1) + b"\0\xff" + b"bcde" * 4)
        assert [v.how for v in views] == [LS.STRINGS], size
    for size in [v for v in boundary.outside(1, head) if 0 < v <= head + 1]:
        views = LS._views(b"a" * (size - 1) + b"\0\xff" + b"bcde" * 4)
        assert [v.how for v in views] == ["utf-8", LS.STRINGS], size


def test_the_name_review_reads_up_to_its_size_limit(monkeypatch):
    monkeypatch.setattr(NR, "_MAX_BYTES", 64)
    for size in boundary.inside(1, 64):
        assert NR._text_of(b"a" * size) == "a" * size
    for size in [v for v in boundary.outside(1, 64) if 0 < v < 1 << 20]:
        assert NR._text_of(b"a" * size) is None



# ------------------------------------------------- every refusal a child or a reading can raise
def _run_returning(code: int, raises: type | None = None):
    def run(argv, **kw):
        if raises:
            raise raises(argv[0])
        return LS.proctree.Run(list(argv), code, "", "fatal: refused\n", False)
    return run


@pytest.mark.parametrize("code, raises", [(128, None), (0, FileNotFoundError)])
def test_a_blob_reader_that_cannot_run_or_is_refused_is_unreadable(code, raises, monkeypatch):
    monkeypatch.setattr(LS.proctree, "run", _run_returning(code, raises))
    with pytest.raises(LS.Unreadable, match="not installed" if raises else "exited 128"):
        LS.git_blobs(["0" * 40], ".")


_ID = "a" * 40
# git cat-file --batch output for two blobs ("ab" and "c"), cut or bent at each point.
_CAT_FILE = {"whole": f"{_ID} blob 2\nab\n{_ID} blob 1\nc\n",
             "no header": "", "a header without its newline": f"{_ID} blob 2",
             "missing": f"{_ID} missing\n", "a size that is no number": f"{_ID} blob x\nab\n",
             "content cut short": f"{_ID} blob 2\na", "no newline after the content":
             f"{_ID} blob 2\nab", "not a blob": f"{_ID} tree 2\nab\n",
             "the second record cut": f"{_ID} blob 2\nab\n{_ID} blob 1\n"}


@pytest.mark.parametrize("case", sorted(_CAT_FILE))
def test_a_blob_read_cut_or_bent_anywhere_is_unreadable_naming_the_path(case, monkeypatch):
    def run(argv, **kw):
        return LS.proctree.Run(list(argv), 0, "", "", False, _CAT_FILE[case].encode())
    monkeypatch.setattr(LS.proctree, "run", run)
    if case == "whole":
        assert LS.git_blobs([_ID, _ID], ".", ["a.md", "b.md"]) == [b"ab", b"c"]
        return
    with pytest.raises(LS.Unreadable, match=r"^[ab]\.md: git cat-file did not return blob"):
        LS.git_blobs([_ID, _ID], ".", ["a.md", "b.md"])


def test_a_blob_read_one_byte_off_anywhere_is_unreadable_naming_a_path(monkeypatch):
    """Over three records (one empty, one without a final newline), a byte deleted, or a
    newline, a letter or a digit inserted, at every position, each record's size off by one
    or two, a header bent (a doubled blank, a leading zero, a sign, another id) and trailing
    bytes are each unreadable, naming a path; the whole output reads back."""
    ids = ["1" * 40, "2" * 40, "3" * 40]
    contents = [b"a\nb\n", b"", b"last"]
    records = [b"%s blob %d\n%s\n" % (i.encode(), len(c), c) for i, c in zip(ids, contents)]
    whole = b"".join(records)
    bent = {f"delete {n}": whole[:n] + whole[n + 1:] for n in range(len(whole))}
    bent.update({f"insert {b!r} at {n}": whole[:n] + b + whole[n:]
                 for n in range(len(whole) + 1) for b in (b"\n", b"x", b"0")})
    for k, (i, c) in enumerate(zip(ids, contents)):
        for d in (-2, -1, 1, 2):
            if len(c) + d >= 0:
                head = b"%s blob %d\n" % (i.encode(), len(c) + d)
                bent[f"size {k} {d:+}"] = whole.replace(records[k], head + records[k].split(
                    b"\n", 1)[1], 1)
        for name, head in (("doubled blank", b"%s blob  %d"), ("leading zero", b"%s blob 0%d"),
                           ("sign", b"%s blob +%d"), ("blank after", b"%s blob %d ")):
            bent[f"{name} {k}"] = whole.replace(records[k], head % (i.encode(), len(c))
                                                + b"\n" + c + b"\n", 1)
        bent[f"another id {k}"] = whole.replace(i.encode(), b"4" * 40, 1)
    bent.update({"trailing newline": whole + b"\n", "trailing record": whole + records[0]})
    reply = {}
    monkeypatch.setattr(LS.proctree, "run", lambda argv, **kw: LS.proctree.Run(
        list(argv), 0, "", "", False, reply["out"]))
    reply["out"] = whole
    assert LS.git_blobs(ids, ".", ["a.md", "b.md", "c.md"]) == contents
    read = []
    for name, out in bent.items():
        reply["out"] = out
        try:
            LS.git_blobs(ids, ".", ["a.md", "b.md", "c.md"])
            read.append(name)
        except LS.Unreadable as e:
            if not str(e).startswith(("a.md: ", "b.md: ", "c.md: ")):
                read.append(f"{name}: unnamed")
    assert read == [], f"{len(read)} of {len(bent)} read: {read[:20]}"


def test_every_reader_of_blobs_names_a_refused_read(tmp_path, monkeypatch, isolated_git):
    """The export stops naming the revision, and the name review's baseline is unreadable,
    when the blob reader is refused; an export of a revision git cannot list stops too."""
    from conftest import commit_files, git_in
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    commit_files(repo, {"a.md": "x\n"}, "x")
    with pytest.raises(SystemExit, match="cannot list"):
        PT._build("no-such-rev", str(tmp_path / "d0"), git_dir=str(repo))

    def refused(ids, cwd, names=None):
        raise PT.leak_scan.Unreadable("git cat-file exited 128")
    monkeypatch.setattr(PT.leak_scan, "git_blobs", refused)
    with pytest.raises(SystemExit, match="exited 128"):
        PT._build("HEAD", str(tmp_path / "d1"), git_dir=str(repo))
    with pytest.raises(RuntimeError, match="exited 128"):
        NR._read_rev("HEAD", cwd=str(repo))


def test_a_zip_that_is_no_zip_and_an_encrypted_member_are_not_read():
    with pytest.raises(LS.NotScanned, match="zip"):
        LS.text_views(b"PK\x03\x04" + b"\x00garbage" * 4)
    raw = bytearray(_zip(8))
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        raw[raw.index(sig) + at] |= 1
    assert NR._text_of(bytes(raw)) is None


@pytest.mark.skipif(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="file modes as POSIX has them")
def test_a_working_copy_deleted_or_unreadable_beside_its_blob(tmp_path, monkeypatch, isolated_git):
    """A tracked file deleted from the working tree is scanned by its blob; one that cannot be
    read is named and the scan exits 2."""
    from conftest import commit_files, git_in
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    commit_files(repo, {"gone.md": "clean\n", "locked.md": "clean\n"}, "x")
    (repo / "gone.md").unlink()
    (repo / "locked.md").write_text("changed\n", encoding="utf-8")
    (repo / "locked.md").chmod(0)
    monkeypatch.setattr(LS, "_ROOT", str(repo))
    monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
    try:
        assert "gone.md" in LS._files(None) and LS._contents("gone.md", None)
        LS._UNREADABLE.clear()
        assert LS.main([]) == 2 and LS._UNREADABLE == ["locked.md"]
    finally:
        (repo / "locked.md").chmod(0o600)


def test_a_text_side_that_is_not_utf8_is_compared_as_bytes():
    assert PT._text((b"caf\xe9 au lait\n", "100644")) is None
    assert PT._text((b"cafe au lait\n", "100644")) == ["<file present>", "cafe", "au", "lait"]


def test_a_merge_that_fails_is_an_error_not_a_verdict(monkeypatch, tmp_path):
    monkeypatch.setattr(PT.proctree, "run", _run_returning(255))
    with pytest.raises(PT.leak_scan.Unreadable, match="merge-file exited 255"):
        PT._merge(["a"], ["b"], ["c"])


def test_a_word_alignment_that_fails_or_does_not_pair_the_words_is_an_error(monkeypatch,
                                                                             tmp_path):
    """The whitespace judgement's alignment refuses a git diff that fails, and one whose
    output pairs words that differ or leaves them unpaired."""
    assert PT._aligned(["a", "b", "c"], ["a", "x", "c"]) == {0: 0, 2: 2}
    monkeypatch.setattr(PT.proctree, "run", _run_returning(128))
    with pytest.raises(PT.leak_scan.Unreadable, match="git diff exited 128"):
        PT._aligned(["a"], ["b"])
    monkeypatch.setattr(PT.proctree, "run", _run_returning(0))
    for a, b in ((["a"], ["b"]), (["a"], ["a", "b"])):
        with pytest.raises(PT.leak_scan.Unreadable, match="no alignment"):
            PT._aligned(a, b)


@pytest.mark.usefixtures("isolated_git")
def test_the_whitespace_judgement_refuses_when_git_diff_fails(tmp_path, failing_git):
    spaced = [(text.encode(), "100644") for text in ("a  b c d\n", "a b c d\n", "a  X c d\n")]
    assert PT._content(*spaced)[0] == "EDIT"
    failing_git("diff --no-index *")
    with pytest.raises(PT.leak_scan.Unreadable, match="git diff exited 128"):
        PT._content(*spaced)


# ------------------------------------------------------------- a git that refuses, call by call
# A git on PATH that exits 128 when its command line, less the leading `-c key=value` and
# `--shallow-file <file>` pairs, matches the glob $SWI3S_FAIL_GIT and runs the real git
# otherwise.
_STUB_GIT = ('#!/bin/sh\nline="$*"\nwhile :; do case "$line" in "-c "*|"--shallow-file "*) '
             'line=${line#* }; line=${line#* };; *) break;; esac; done\n'
             'case "$line" in $SWI3S_FAIL_GIT) echo "stub git: refused" >&2; exit 128;; '
             'esac\nexec "$SWI3S_REAL_GIT" "$@"\n')


@pytest.fixture
def failing_git(tmp_path, monkeypatch):
    """A function making the git calls whose command line matches a glob fail (_STUB_GIT)."""
    if os.name == "nt":
        pytest.skip("a POSIX shell script stands in for git")
    stub = tmp_path / "stub-bin"
    stub.mkdir()
    (stub / "git").write_text(_STUB_GIT, encoding="utf-8")
    (stub / "git").chmod(0o755)
    monkeypatch.setenv("SWI3S_REAL_GIT", shutil.which("git"))
    monkeypatch.setenv("SWI3S_FAIL_GIT", "no-command-line-matches-this")
    monkeypatch.setenv("PATH", f"{stub}{os.pathsep}{os.environ['PATH']}")
    return lambda glob: monkeypatch.setenv("SWI3S_FAIL_GIT", glob)


def _check_3b_history(tmp_path, keeps: bool):
    """(history, release tree) where upstream changed a.md since the release: the tree keeps
    the change, or leaves a.md as published."""
    import revert_shapes
    h = revert_shapes.History(str(tmp_path / "h"), PT)
    h.release({"a.md": "one two three\n", "b.bin": b"\x00old"})
    h.land("push")
    h.upstream({"a.md": "one TWO three\n", "b.bin": b"\x00new"})
    tree = {"a.md": "one TWO three\n", "b.bin": b"\x00new"} if keeps else {}
    return h, h.tree(str(tmp_path / "dest"), tree)


# Each git call of check 3b, by a glob of its command line; the tree passes with a working git,
# but for the last two, whose call only a refused tree reaches.
_CHECK_3B_CALLS = {"the upstream ref": ("rev-parse --verify --quiet up^{commit}", True),
                   "the publishes": ("log -z *", True), "the newest": ("merge-base *", True),
                   "the release tag": ("rev-parse --verify --quiet refs/tags/*", True),
                   "the published version": ("show *", True),
                   "the listings": ("ls-tree *", True), "the blobs": ("cat-file *", True),
                   "the merge": ("merge-file *", False),
                   "the commits behind": ("log --format=*", False)}


@pytest.mark.usefixtures("isolated_git")
@pytest.mark.parametrize("call", sorted(_CHECK_3B_CALLS))
def test_check_3b_refuses_when_any_git_call_fails(call, tmp_path, failing_git):
    glob, keeps = _CHECK_3B_CALLS[call]
    h, dest = _check_3b_history(tmp_path, keeps)
    assert bool(PT.check_upstream_sync(dest, "up", h.root)) is not keeps
    failing_git(glob)
    problems = PT.check_upstream_sync(dest, "up", h.root)
    assert problems and ("refused" in problems[0] or "cannot" in problems[0]
                         or "resolve" in problems[0]
                         or "declares no" in problems[0] or "tag" in problems[0]), problems


def _repo(tmp_path):
    from conftest import commit_files, git_in
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q")
    commit_files(repo, {"a.md": "clean\n", **{rel: "owned\n" for rel in PT._UPSTREAM_OWNED}}, "x")
    git_in(repo, "branch", "up")
    (repo / "untracked.md").write_text("clean\n", encoding="utf-8")
    return str(repo)


@pytest.mark.usefixtures("isolated_git")
@pytest.mark.parametrize("glob", ["ls-files -s *", "ls-files --others *", "cat-file *",
                                  "ls-tree *"])
def test_the_leak_scan_exits_2_when_any_git_call_fails(glob, tmp_path, failing_git,
                                                       monkeypatch, capsys):
    repo = _repo(tmp_path)
    monkeypatch.setattr(LS, "_ROOT", repo)
    monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
    argv = ["HEAD"] if glob.startswith("ls-tree") else []
    assert LS.main(argv) == 0
    failing_git(glob)
    assert LS.main(argv) == 2 and "refused" in capsys.readouterr().err


@pytest.mark.usefixtures("isolated_git")
@pytest.mark.parametrize("glob", ["ls-tree *", "cat-file *"])
def test_the_name_review_refuses_a_baseline_when_any_git_call_fails(glob, tmp_path, failing_git):
    repo = _repo(tmp_path)
    assert NR._read_rev("HEAD", cwd=repo)[0]
    failing_git(glob)
    with pytest.raises(RuntimeError, match="refused"):
        NR._read_rev("HEAD", cwd=repo)


# Each other git call of publish_tree: (glob, the call, whether it raises SystemExit).
_PUBLISH_CALLS = {
    "export listing": ("ls-tree *", lambda r, d: PT._build("HEAD", d, git_dir=r), True),
    "export blobs": ("cat-file *", lambda r, d: PT._build("HEAD", d, git_dir=r), True),
    "graft ref": ("rev-parse *", lambda r, d: PT._graft_upstream("up", d, r)[1], False),
    "graft modes": ("ls-tree *", lambda r, d: PT._graft_upstream("up", d, r)[1], False),
    "graft blob": ("show *", lambda r, d: PT._graft_upstream("up", d, r)[1], False),
    "check 7 listing": ("ls-tree *", lambda r, d: PT.check_published(d, "up", r), False),
    "check 7 object format": ("rev-parse --show-object-format",
                              lambda r, d: PT.check_published(d, "up", r), False),
    "assembled modes": ("ls-tree *", lambda r, d: PT.assembled_modes("HEAD", "up", [], r), True)}


@pytest.mark.usefixtures("isolated_git")
@pytest.mark.parametrize("call", sorted(_PUBLISH_CALLS))
def test_publish_tree_refuses_when_any_other_git_call_fails(call, tmp_path, failing_git):
    glob, run, raises = _PUBLISH_CALLS[call]
    repo = _repo(tmp_path)
    dest = str(tmp_path / "dest")
    os.makedirs(dest)
    if call.startswith("check 7"):
        PT._build("up", dest, git_dir=repo)
    if not raises:
        assert run(repo, dest) == []
        shutil.rmtree(dest)
        os.makedirs(dest)
        if call.startswith("check 7"):
            PT._build("up", dest, git_dir=repo)
    failing_git(glob)
    if raises:
        with pytest.raises(SystemExit, match="cannot|refused"):
            run(repo, dest)
    else:
        assert run(repo, dest)


@pytest.mark.usefixtures("isolated_git")
def test_a_git_status_that_fails_warns_that_changes_are_not_ruled_out(tmp_path, failing_git,
                                                                      monkeypatch, capsys):
    monkeypatch.setattr(PT, "_ROOT", _repo(tmp_path))
    failing_git("status *")
    assert PT.uncommitted_changes() is None
    monkeypatch.setattr(PT, "_build", lambda rev, dest: ([], frozenset()))
    monkeypatch.setattr(PT, "_graft_upstream", lambda ref, dest: ([], []))
    PT._assemble(None, "up", str(tmp_path / "d"))
    assert "cannot tell whether the working tree has uncommitted changes" in capsys.readouterr().out


# ------------------------------------------------- a tree file every reader of the tree reads
def _tree_readers(tmp_path):
    """{reader: a function of an assembled tree giving (failed closed, its report)}, with the
    repository check 3b and check 7 read: upstream changed a.md since the release."""
    import revert_shapes
    h = revert_shapes.History(str(tmp_path / "h"), PT)
    h.release({"a.md": "one two\n", "sub/b.md": "three\n"})
    h.land("push")
    h.upstream({"a.md": "one TWO\n"})

    def leak(dest):
        r = LS.main([f"--tree={dest}"])
        return r == 2, ""

    def names(dest):
        import subprocess
        import sys
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(PT.__file__),
                                                         "name_review.py"), f"--tree={dest}",
                            "--baseline=up"], cwd=h.root, capture_output=True, text=True)
        return r.returncode == 2, r.stderr

    def dangling(dest):
        unread: list[str] = []
        PT.check_dangling(dest, frozenset(), unread)
        return bool(unread), " ".join(unread)

    def published(dest):
        found = PT.check_published(dest, "up", h.root)
        return any("could not be read" in p for p in found), " ".join(found)

    def check_3b(dest):
        found = PT.check_upstream_sync(dest, "up", h.root)
        return bool(found) and "cannot be" in found[0], " ".join(found)

    return h, {"leak scan": leak, "name review": names, "check 2": dangling,
               "check 7": published, "check 3b": check_3b}


@pytest.mark.usefixtures("isolated_git")
@pytest.mark.skipif(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="file modes as POSIX has them")
@pytest.mark.parametrize("fault", ["a file without permission", "a folder without permission"])
@pytest.mark.parametrize("reader", ["leak scan", "name review", "check 2", "check 7", "check 3b"])
def test_every_reader_of_a_tree_fails_closed_on_a_path_it_cannot_read(reader, fault, tmp_path,
                                                                     monkeypatch):
    h, readers = _tree_readers(tmp_path)
    monkeypatch.delenv("SWI3S_LEAK_PATTERNS", raising=False)
    dest = str(tmp_path / "dest")
    PT._build("up", dest, git_dir=h.root)
    target = os.path.join(dest, "a.md" if fault.startswith("a file") else "sub")
    os.chmod(target, 0)
    try:
        failed, report = readers[reader](dest)
    finally:
        os.chmod(target, 0o755)
    assert failed, report
