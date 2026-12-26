"""tools/publish_tree.py: check 3b (the release tree keeps what upstream changed since the last
publish, tests/revert_shapes.py), the docs/releases/next.md rules of check 4, and check 7
(`--check-published`).

Publishing replaces the published tree wholesale, so anything merged upstream that the release
tree has not taken in is reverted. These run the check on a throwaway git repository standing
in for the upstream branch, and on assembled trees built by hand.
"""
import os
import subprocess
import sys
import types

import pytest
import revert_shapes
from conftest import commit_files, git_in, load_tool, publish_release_repo, symlink_or_skip

# The throwaway repositories, and the tool's git, read none of the machine's git settings.
pytestmark = [pytest.mark.platform, pytest.mark.usefixtures("isolated_git")]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


PT = load_tool("publish_tree")

OLD = "Record a deferred finding in the maintainers' register meanwhile.\n"
NEW = "Open an issue with the tech-debt label for a deferred finding.\n"
INTRO = "This project decodes captures of a two-wire audio bus for review.\n"
GUIDE = "Report a problem with the steps that show it and the file it needs.\n"



def _proctree_with(run):
    """The `proctree` module as the tool sees it, with `run` replaced: patched on the tool's
    own binding, so no other caller in the process sees the stub."""
    return types.SimpleNamespace(**{**vars(PT.proctree), "run": run})


def _tree(tmp_path, files, name="dest"):
    dest = tmp_path / name
    dest.mkdir()
    for rel, text in files.items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
    return str(dest)


# ---------------------------------------------------------------- check 3b (diff3 from the tag)
def _hist(tmp_path, files, name="h"):
    h = revert_shapes.History(str(tmp_path / name), PT)
    h.release(files)
    return h


def _check_3b(h: revert_shapes.History, dest: str, approve: str | None = None) -> list[str]:
    return PT.check_upstream_sync(dest, "up", h.root, approve=approve)


def _verdicts(h: revert_shapes.History, dest: str) -> dict[str, str]:
    """{path: LOST, REVERT or EDIT} of every problem path of check 3b."""
    base = PT._published_base(git_in(h.root, "rev-parse", "up"), h.root)
    assert not isinstance(base, str), base
    refused, conflicts = PT.lost_changes(dest, base, git_in(h.root, "rev-parse", "up"), h.root)
    return {**{p.path: p.kind for p in refused}, **{c.path: "EDIT" for c in conflicts}}


def test_check_3b_finds_every_revert_shape(tmp_path):
    """Every point of revert_shapes.sweep() in one history, one file per point: a tree that
    undoes the contribution in whole or in part is refused; every kept variant is kept, never
    listed as a conflict."""
    points = revert_shapes.sweep()
    h = _hist(tmp_path, {f"p{i:03d}.md": base for i, (_n, base, _c, _t, _e) in enumerate(points)})
    h.land("push")
    h.upstream({f"p{i:03d}.md": contrib for i, (_n, _b, contrib, _t, _e) in enumerate(points)})
    dest = h.tree(str(tmp_path / "dest"),
                  {f"p{i:03d}.md": tree for i, (_n, _b, _c, tree, _e) in enumerate(points)})
    problems = "\n".join(_check_3b(h, dest))
    wrong = [name for i, (name, _b, _c, _t, expect) in enumerate(points)
             if (f"p{i:03d}.md" in problems) != (expect == "refused")]
    assert wrong == [], f"{len(wrong)} of {len(points)} wrong: {wrong[:20]}"


_LINES = ["the first line of a paragraph about decoding", "a middle line that a contributor rewrote",
          "a line that the contributor deleted outright", "the closing line of the paragraph"]


def _words(*lines):
    return "\n".join(lines) + "\n"


# (name, base, contribution, tree, refused): the hunk shapes and their sound neighbours.
_HUNKS = [
    ("D: a rewrite and a deletion, tree holds the rewrite and the deleted line",
     _words(*_LINES), _words(_LINES[0], "a middle line rewritten by the contributor", _LINES[3]),
     _words(_LINES[0], "a middle line rewritten by the contributor", _LINES[2], _LINES[3]), True),
    ("G: a lengthened line put back, the added line kept",
     _words(_LINES[0], _LINES[3]), _words(_LINES[0] + " and its encoding", "an added line", _LINES[3]),
     _words(_LINES[0], "an added line", _LINES[3]), True),
    ("G': the lengthened line put back alone",
     _words(_LINES[0], _LINES[3]), _words(_LINES[0] + " and its encoding", _LINES[3]),
     _words(_LINES[0], _LINES[3]), True),
    ("E: the contribution kept and re-wrapped", _words(*_LINES),
     _words(_LINES[0], "a middle line rewritten by the contributor", _LINES[3]),
     _words(_LINES[0] + " a middle line", "rewritten by the contributor", _LINES[3]), False),
    ("F: the contribution kept beside an edit far from it", _words(*_LINES),
     _words(_LINES[0], "a middle line rewritten by the contributor", *_LINES[2:]),
     _words(_LINES[0], "a middle line rewritten by the contributor", _LINES[2],
            "the closing line of the paragraph, edited later"), False),
    ("a far edit after G", _words(_LINES[0], *_LINES[1:3], _LINES[3]),
     _words(_LINES[0] + " and its encoding", "an added line", *_LINES[1:]),
     _words(_LINES[0] + " and its encoding", "an added line", *_LINES[1:3],
            "the closing line, edited"), False),
]


@pytest.mark.parametrize("name, base, contrib, tree, refused", _HUNKS, ids=[c[0] for c in _HUNKS])
def test_check_3b_finds_the_hunk_shapes_with_a_deleted_or_lengthened_line(
        name, base, contrib, tree, refused, tmp_path):
    h = _hist(tmp_path, {"a.md": base})
    h.land("push")
    h.upstream({"a.md": contrib})
    assert bool(_check_3b(h, h.tree(str(tmp_path / "dest"), {"a.md": tree}))) is refused


_KINDS = {"rewrite": ({"k.md": _words(*_LINES)}, {"k.md": _words(_LINES[0], "rewritten", *_LINES[2:])}),
          "add": ({"k.md": _words(*_LINES)}, {"k.md": _words(*_LINES, "an added closing line")}),
          "delete a line": ({"k.md": _words(*_LINES)}, {"k.md": _words(*_LINES[1:])}),
          "new file": ({}, {"k.md": _words(*_LINES)}),
          "binary": ({"k.bin": b"\x00\x01old"}, {"k.bin": b"\x00\x01new"}),
          "delete the file": ({"k.md": _words(*_LINES)}, {"k.md": None}),
          "rewrite two": ({"k.md": _words(*_LINES)},
                          {"k.md": _words("one", "two", *_LINES[2:])})}
_LATER = ("git revert", "edit again", "delete the file", "rename the file")


@pytest.mark.parametrize("later", _LATER)
@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_a_tree_equal_to_the_upstream_head_passes_whatever_upstream_did_later(kind, later,
                                                                               tmp_path):
    before, contrib = _KINDS[kind]
    h = _hist(tmp_path, {"other.md": "x\n", **before})
    h.land("push")
    sha = h.upstream(contrib)
    rel = next(iter(contrib))
    if later == "git revert":
        revert_shapes.git(h.root, "revert", "--no-edit", sha)
    elif later == "edit again":
        h.upstream({rel: b"edited again\n"})
    elif later == "delete the file":
        h.upstream({rel: None})
    else:
        data = h.head_files().get(rel)
        h.upstream({rel: None, **({"moved/" + rel: data} if data is not None else {})})
    dest = h.tree(str(tmp_path / "dest"), base=h.head_files())
    assert _check_3b(h, dest) == []


_CONCURRENT = {"b.md": "a contribution that landed beside the publish\n"}


@pytest.mark.parametrize("takes_it_in", [True, False])
@pytest.mark.parametrize("how", revert_shapes.LANDINGS)
def test_check_3b_reads_the_base_from_the_release_tag_whatever_the_landing(how, takes_it_in,
                                                                           tmp_path, capsys):
    """A rebase or squash folds a concurrent contribution into the landed commit; a push or a
    merge lands without one, and the contribution comes after. Either way the base is the
    tagged tree, and a release tree lacking the contribution has lost it."""
    h = _hist(tmp_path, {"a.md": "ours\n"})
    if how in ("rebase", "squash"):
        h.land(how, concurrent=_CONCURRENT)
    else:
        h.land(how)
        h.upstream(_CONCURRENT)
    dest = h.tree(str(tmp_path / "dest"), _CONCURRENT if takes_it_in else {})
    problems = _check_3b(h, dest)
    assert bool(problems) is not takes_it_in, problems
    if not takes_it_in:
        assert "b.md" in problems[0]
        assert ("landed with" in problems[0]) is (how in ("rebase", "squash")), problems


def _five(*words):
    return " ".join(words) + "\n"


_W = [f"w{i:02d}" for i in range(40)]


# (name, base, upstream, tree, verdict): a place both sides changed, never a silent pass.
_CONFLICTS = [
    ("upstream deletes a file the tree edited", {"a.md": _five(*_W)}, {"a.md": None},
     {"a.md": _five(*_W[:20], "ours", *_W[21:])}, "EDIT"),
    ("upstream deletes a paragraph in which the tree changed a word", {"a.md": _five(*_W)},
     {"a.md": _five(*_W[:10], *_W[30:])}, {"a.md": _five(*_W[:20], "ours", *_W[21:])}, "EDIT"),
    ("taken in, then edited", {"a.md": _five(*_W[:5], "five", *_W[6:])},
     {"a.md": _five(*_W[:5], "ten", *_W[6:])}, {"a.md": _five(*_W[:5], "twelve", *_W[6:])}, "EDIT"),
    ("upstream edits a file the tree deleted", {"a.md": _five(*_W)},
     {"a.md": _five(*_W[:5], "theirs", *_W[6:])}, {"a.md": None}, "REVERT"),
    ("a binary both changed", {"a.bin": b"\x00base"}, {"a.bin": b"\x00theirs"},
     {"a.bin": b"\x00ours"}, "EDIT"),
    ("upstream changes a binary the tree deleted", {"a.bin": b"\x00base"},
     {"a.bin": b"\x00theirs"}, {"a.bin": None}, "REVERT"),
    ("S1: a lost region beside an edit", {"a.md": _five(*_W)},
     {"a.md": _five(*_W[:5], "u05", *_W[6:30], "u30", *_W[31:])},
     {"a.md": _five(*_W[:30], "r30", *_W[31:])}, "LOST"),
    ("S2: a revert region beside an edit", {"a.md": _five(*_W)},
     {"a.md": _five(*_W[:5], "u05", *_W[6:30], "u30", *_W[31:])},
     {"a.md": _five(*_W[:5], *_W[6:30], "r30", *_W[31:])}, "REVERT"),
]


@pytest.mark.parametrize("name, base, theirs, ours, verdict", _CONFLICTS,
                         ids=[c[0] for c in _CONFLICTS])
def test_both_sides_changing_one_place_is_a_conflict_never_a_pass(name, base, theirs, ours,
                                                                 verdict, tmp_path):
    h = _hist(tmp_path, {"other.md": "x\n", **base})
    h.land("push")
    h.upstream(theirs)
    dest = h.tree(str(tmp_path / "dest"), ours)
    assert _check_3b(h, dest)
    assert _verdicts(h, dest) == {next(iter(base)): verdict}


# Paths of the internal tier that upstream adds: the tier's own file as the release has it,
# another file in the tier, and an internal file outside it.
_UPSTREAM_TIER = {"the release's own note": PT._INTERNAL + "notes.md",
                  "a new note": PT._INTERNAL + "up.md", "an internal file": PT._INTERNAL_FILES[0]}


@pytest.mark.parametrize("name", sorted(_UPSTREAM_TIER))
def test_a_path_upstream_added_in_the_internal_tier_is_lost_not_skipped(name, tmp_path):
    """The publish deletes every path of the internal tier, so one upstream holds is refused,
    whatever the release's own tier holds at that path."""
    rel = _UPSTREAM_TIER[name]
    h = _hist(tmp_path, {"a.md": "ours\n"})
    h.land("push")
    h.upstream({rel: "A note.\n" if name == "the release's own note" else "theirs\n"})
    assert _verdicts(h, h.tree(str(tmp_path / "dest"))) == {rel: "LOST"}


@pytest.mark.parametrize("takes_it", [True, False])
def test_a_rename_that_changes_only_the_case_is_read_from_the_trees_own_listing(takes_it,
                                                                               tmp_path):
    """Upstream renames docs/foo.md to docs/Foo.md: a tree holding Foo.md has taken the
    rename, whatever the file system answers for foo.md; one still holding foo.md has not."""
    h = _hist(tmp_path, {"docs/foo.md": "alpha beta\n"})
    h.land("push")
    revert_shapes.git(h.root, "checkout", "-q", "up")
    revert_shapes.git(h.root, "mv", "docs/foo.md", "docs/Foo.md")
    revert_shapes.git(h.root, "commit", "-q", "-m", "rename")
    dest = h.tree(str(tmp_path / "dest"), {"docs/foo.md": None, **(
        {"docs/Foo.md": "alpha beta\n"} if takes_it else {"docs/foo.md": "alpha beta\n"})})
    if takes_it:
        assert _verdicts(h, dest) == {}
    else:
        assert _verdicts(h, dest).get("docs/Foo.md") in ("LOST", "REVERT")


def test_an_edit_conflict_passes_only_with_its_digest(tmp_path, capsys):
    """An EDIT is listed with the base's, upstream's and the tree's words and refused until
    --approve-conflicts names its digest; another conflict has another digest. A REVERT or
    LOST path is refused whatever is approved."""
    h = _hist(tmp_path, {"a.md": _five(*_W), "b.md": _five(*_W)})
    h.land("push")
    h.upstream({"a.md": _five(*_W[:5], "ten", *_W[6:])})
    dest = h.tree(str(tmp_path / "dest"), {"a.md": _five(*_W[:5], "twelve", *_W[6:])})
    problems = _check_3b(h, dest)
    digest = PT.conflicts_digest(PT.lost_changes(
        dest, PT._published_base(git_in(h.root, "rev-parse", "up"), h.root),
        git_in(h.root, "rev-parse", "up"), h.root)[1])
    assert len(problems) == 1 and f"--approve-conflicts={digest}" in problems[0]
    assert "base: w05" in problems[0] and "upstream: ten" in problems[0] and \
        "tree: twelve" in problems[0] and "w20" not in problems[0]
    assert _check_3b(h, dest, approve=digest) == []
    assert _check_3b(h, dest, approve="0" * 12)
    other = h.tree(str(tmp_path / "other"), {"a.md": _five(*_W[:5], "eleven", *_W[6:])})
    assert _check_3b(h, other, approve=digest)
    h.upstream({"b.md": _five(*_W[:9], "theirs", *_W[10:])})
    assert _check_3b(h, dest, approve=digest), "a LOST path is refused whatever is approved"


def test_check_3b_refuses_an_upstream_ref_that_does_not_resolve_or_a_publish_without_a_version(
        tmp_path):
    h = _hist(tmp_path, {"a.md": "ours\n"})
    h.land("push")
    dest = h.tree(str(tmp_path / "dest"))
    assert "does not resolve" in PT.check_upstream_sync(dest, "no-such-ref", h.root)[0]
    h.upstream({"swi3s_studio/__init__.py": "VERSION = 1\n"}, "Drop the version\n\n" + PT._PUBLISH_MARK)
    assert "declares no __version__" in _check_3b(h, dest)[0]


def test_check_3b_refuses_with_no_tagged_base_or_two_newest_publishes(tmp_path):
    h = _hist(tmp_path, {"a.md": "ours\n"})
    dest = h.tree(str(tmp_path / "dest"))
    assert "no publish commit" in _check_3b(h, dest)[0]
    h.land("push")
    revert_shapes.git(h.root, "tag", "-d", "v1.0.0")
    assert "fetch the release tags" in _check_3b(h, dest)[0]
    revert_shapes.git(h.root, "tag", "v1.0.0", "main")
    side = revert_shapes.git(h.root, "rev-parse", "up~1")
    revert_shapes.git(h.root, "checkout", "-q", "-b", "side", side)
    h._commit(h.published(), "Release again\n\n" + PT._PUBLISH_MARK, replace=True)
    revert_shapes.git(h.root, "checkout", "-q", "up")
    revert_shapes.git(h.root, "merge", "-q", "--no-ff", "-m", "join", "side")
    assert "two publishes" in _check_3b(h, dest)[0]


def test_a_preview_is_no_base_and_its_text_is_upstreams_until_the_next_release(tmp_path):
    """A newer preview is skipped as a base: the base stays the last release's tag, and the
    preview's own text counts as upstream's, so a release tree that deletes it has lost it."""
    h = _hist(tmp_path, {"a.md": "ours\n"})
    h.land("push")
    h.release({"a.md": "ours\n", "p.md": "preview text\n"}, version="1.0.0", tag=False)
    h.land("push", preview=True)
    assert _check_3b(h, h.tree(str(tmp_path / "keeps"))) == []
    lost = _check_3b(h, h.tree(str(tmp_path / "drops"), {"p.md": None}))
    assert lost and "p.md" in lost[0]


def test_a_publish_that_lost_its_mark_leaves_an_older_base_whose_conflict_is_listed(tmp_path):
    """A publish whose message lost the mark is not seen; the base is the release before it.
    A word that publish wrote, rewritten by a later contribution and put back by the tree, is
    then an EDIT to approve rather than LOST, and never a pass."""
    h = _hist(tmp_path, {"a.md": _five(*_W)})
    h.land("push")
    h.release({"a.md": _five(*_W[:5], "ours2", *_W[6:])}, version="1.0.1")
    h.land("push", mark=False)
    h.upstream({"a.md": _five(*_W[:5], "theirs", *_W[6:])})
    dest = h.tree(str(tmp_path / "dest"))
    assert _check_3b(h, dest) and _verdicts(h, dest) == {"a.md": "EDIT"}


def test_check_3b_names_the_upstream_commits_behind_each_problem(tmp_path):
    h = _hist(tmp_path, {"a.md": "ours\n"})
    h.land("squash", concurrent={"c.md": "concurrent\n"})
    h.upstream({"a.md": "theirs\n"}, "Fix the wording of a.md")
    problems = "\n".join(_check_3b(h, h.tree(str(tmp_path / "dest"))))
    assert "Fix the wording of a.md" in problems and "landed with" in problems


# ---------------------------------------------------- the verdict's properties, by tokens
def _history(rng, vocab: int):
    """(base, upstream) token lists: upstream replaces, inserts and deletes words of a base
    drawn from `vocab` words, writing words from a disjoint vocabulary."""
    base = [f"b{rng.randrange(vocab)}" for _ in range(rng.randrange(20, 60))]
    up = list(base)
    for _ in range(rng.randrange(1, 4)):
        i = rng.randrange(len(up))
        op = rng.choice(("replace", "insert", "delete"))
        if op == "replace":
            up[i] = f"u{rng.randrange(vocab)}"
        elif op == "insert":
            up.insert(i, f"u{rng.randrange(vocab)}")
        else:
            del up[i]
    return base, up


def test_check_3b_properties(tmp_path):
    """Over seeded histories: I1 a tree equal to upstream is KEPT; I2 a tree equal to the base
    is LOST when upstream changed a word; I3 a tree that drops words upstream wrote is never
    KEPT; I5 upstream's text with an edit of a base word that has two untouched words or more
    between it and every upstream change is KEPT; I6 a word upstream wrote replaced by a new
    one is EDIT; and a path holding a LOST or REVERT region beside any EDIT regions is never
    EDIT or KEPT."""
    import difflib
    import random
    rng = random.Random(20261201)
    wrong = []
    for seed in range(150):
        base, up = _history(rng, 200)
        if base == up:
            continue
        v = lambda r: PT._merge(base, up, r)[0]   # noqa: E731
        if v(up) != "KEPT":
            wrong.append(("I1", seed))
        if v(base) != "LOST":
            wrong.append(("I2", seed))
        written = [i for i, t in enumerate(up) if t.startswith("u")]
        if written:
            drop = set(rng.sample(written, rng.randrange(1, len(written) + 1)))
            if v([t for i, t in enumerate(up) if i not in drop]) == "KEPT":
                wrong.append(("I3", seed))
            i = rng.choice(written)
            if v(up[:i] + ["ournew"] + up[i + 1:]) != "EDIT":
                wrong.append(("I6", seed))
        ops = difflib.SequenceMatcher(None, base, up, autojunk=False).get_opcodes()
        touched = {k for tag, i1, i2, _j1, _j2 in ops if tag != "equal"
                   for k in range(i1 - 3, max(i2, i1 + 1) + 3)}
        far = [(i, j1 + i - i1) for tag, i1, i2, j1, _j2 in ops if tag == "equal"
               for i in range(i1, i2) if i not in touched]
        if far:
            _i, j = rng.choice(far)
            merged = PT._merge(base, up, up[:j] + ["ourfar"] + up[j + 1:])[0]
            if merged != "KEPT":
                wrong.append(("I5", seed, merged))
    assert wrong == [], f"{len(wrong)}: {wrong[:20]}"
    w = _W
    up = w[:5] + ["u05"] + w[6:30] + ["u30"] + w[31:]
    for tree, want in ((w[:30] + ["r30"] + w[31:], "LOST"),
                       (w[:5] + w[6:30] + ["r30"] + w[31:], "REVERT"),
                       (w[:5] + ["r05"] + w[6:30] + ["r30"] + w[31:], "EDIT")):
        assert PT._merge(w, up, tree)[0] == want, tree


def _notes_tree(tmp_path, version, files):
    pkg = tmp_path / "swi3s_studio"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    rel = tmp_path / "docs" / "releases"
    rel.mkdir(parents=True)
    for name, text in files.items():
        (rel / name).write_text(text, encoding="utf-8")
    return str(tmp_path)


@pytest.mark.parametrize("notes", ["", "\n\n"])
def test_an_empty_release_notes_file_is_a_problem_not_a_crash(tmp_path, notes):
    dest = _notes_tree(tmp_path, "9.9.9", {"v9.9.9.md": notes})
    _text, problems = PT.check_release_notes(dest)
    assert problems == ["docs/releases/v9.9.9.md does not name 9.9.9 in its title line: ''"]


def test_a_release_tree_carrying_next_md_is_refused(tmp_path):
    dest = _notes_tree(tmp_path, "9.9.9", {
        "v9.9.9.md": "# SWI3S Studio v9.9.9\n\nBody.\n",
        "next.md": "# SWI3S Studio — next release (in development)\n\nMore.\n"})
    _text, problems = PT.check_release_notes(dest)
    assert any("next.md" in p and "--preview" in p for p in problems), problems


def test_a_preview_describes_itself_from_next_md(tmp_path):
    dest = _notes_tree(tmp_path, "9.9.9", {
        "v9.9.9.md": "# SWI3S Studio v9.9.9\n\nBody.\n",
        "next.md": "# SWI3S Studio — next release (in development)\n\nMore.\n"})
    assert PT.release_notes_rel(dest, preview=True) == "docs/releases/next.md"
    text, problems = PT.check_release_notes(dest, preview=True)
    assert not problems and text.startswith("# SWI3S Studio — next release")
    message = PT.branch_message(text, "9.9.9", [], [], "public/main", preview=True,
                                notes_rel="docs/releases/next.md")
    assert "PREVIEW of the release after 9.9.9" in message
    assert "`docs/releases/next.md`" in message


def test_the_next_release_notes_are_marked_in_development():
    """While a cycle is open its notes are docs/releases/next.md, marked (in development);
    the version sites keep the last release's number until the release commit."""
    path = os.path.join(_ROOT, "docs", "releases", "next.md")
    if not os.path.isfile(path):
        pytest.skip("no release in development")
    with open(path, encoding="utf-8") as f:
        title = f.readline()
    assert title.startswith("# ") and "(in development)" in title, title


# --------------------------------------------------------------- check 7: the pushed tree

def _pushed(tmp_path, files):
    """A repository whose HEAD holds `files`, standing in for the publish branch as pushed."""
    repo = tmp_path / "pushed"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    commit_files(repo, files, "publish")
    return repo


def test_the_pushed_branch_matches_the_assembled_tree(tmp_path):
    files = {"README.md": INTRO, "tests/test_a.py": "x = 1\n"}
    repo = _pushed(tmp_path, files)
    assert PT.check_published(_tree(tmp_path, files), "HEAD", git_dir=str(repo)) == []


def test_a_hand_edited_missing_or_extra_file_is_named(tmp_path):
    """A file of the pushed branch that is not the assembled tree's, byte for byte, fails
    the check by name, as does a file only one side holds."""
    repo = _pushed(tmp_path, {"README.md": INTRO, "tests/test_a.py": "x = 2\n",
                              "extra.md": GUIDE})
    dest = _tree(tmp_path, {"README.md": INTRO, "tests/test_a.py": "x = 1\n",
                            "kept.md": OLD})
    problems = PT.check_published(dest, "HEAD", git_dir=str(repo))
    assert problems == [
        "extra.md: in HEAD but not in the assembled tree",
        "kept.md: in the assembled tree but not in HEAD",
        "tests/test_a.py: HEAD holds different bytes from the assembled tree"]


def test_an_unresolved_published_ref_is_refused(tmp_path):
    repo = _pushed(tmp_path, {"README.md": INTRO})
    (problem,) = PT.check_published(_tree(tmp_path, {"README.md": INTRO}), "no/such",
                                    git_dir=str(repo))
    assert "does not resolve" in problem


def test_a_tree_built_where_git_converts_line_ends_holds_the_bytes_git_stores(tmp_path):
    """With core.autocrlf=true a plain `git archive` writes CRLF while the blobs hold LF; the
    tree the tool builds holds the blobs' bytes, so check 7 passes on it."""
    files = {"README.md": INTRO + GUIDE, "tests/test_a.py": "x = 1\ny = 2\n"}
    repo = _pushed(tmp_path, files)
    git_in(repo, "config", "core.autocrlf", "true")
    plain = subprocess.run(["git", "archive", "HEAD"], cwd=repo, capture_output=True,
                           check=True).stdout
    assert b"\r\n" in plain
    dest = tmp_path / "dest"
    dest.mkdir()
    PT._build("HEAD", str(dest), git_dir=str(repo))
    assert (dest / "README.md").read_bytes() == (INTRO + GUIDE).encode("utf-8")
    assert PT.check_published(str(dest), "HEAD", git_dir=str(repo)) == []


def test_a_symlink_is_compared_by_its_target(tmp_path):
    """A symlink on both sides passes when the targets are the same and is named when they
    differ, whatever the files they point to hold: COPY.md holds README.md's bytes."""
    repo = _pushed(tmp_path, {"README.md": INTRO, "GUIDE.md": GUIDE, "COPY.md": INTRO})
    symlink_or_skip("README.md", repo / "link.md")
    git_in(repo, "add", "link.md")
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "link")
    files = {"README.md": INTRO, "GUIDE.md": GUIDE, "COPY.md": INTRO}
    same = _tree(tmp_path, files, name="same")
    os.symlink("README.md", os.path.join(same, "link.md"))
    assert PT.check_published(same, "HEAD", git_dir=str(repo)) == []
    for target in ("GUIDE.md", "COPY.md"):
        other = _tree(tmp_path, files, name=f"other-{target}")
        os.symlink(target, os.path.join(other, "link.md"))
        assert PT.check_published(other, "HEAD", git_dir=str(repo)) == [
            "link.md: HEAD holds different bytes from the assembled tree"], target


def test_a_mode_the_pushed_branch_changed_is_named(tmp_path):
    """A file whose bytes match but whose mode differs fails the check by name, with the
    mode `modes` gives the assembled path or, for a path it does not name, the file's own."""
    repo = _pushed(tmp_path, {"run.sh": "echo\n", "README.md": INTRO})
    git_in(repo, "update-index", "--chmod=+x", "run.sh")
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "chmod")
    dest = _tree(tmp_path, {"run.sh": "echo\n", "README.md": INTRO})
    assert PT.check_published(dest, "HEAD", git_dir=str(repo),
                              modes={"run.sh": "100644"}) == [
        "run.sh: HEAD has mode 100755, the assembled tree 100644"]
    assert PT.check_published(dest, "HEAD", git_dir=str(repo),
                              modes={"run.sh": "100755"}) == []
    assert PT.check_published(dest, "HEAD", git_dir=str(repo),
                              modes={"run.sh": "100755", "README.md": "100755"}) == [
        "README.md: HEAD has mode 100644, the assembled tree 100755"]


@pytest.fixture
def release(tmp_path, monkeypatch):
    """A repository standing in for this one: `up` holds the upstream-owned files, `rel` the
    release tree (with a maintainers' tier to prune), and `pub` the publish branch as the tool
    builds it from them. The tool reads it as its own repository, and fails the test if any
    check other than 7 runs."""
    repo = tmp_path / "release"
    up, rel, pub = publish_release_repo(repo, PT, {"README.md": INTRO,
                                                   "tests/test_a.py": "x = 1\n"})
    monkeypatch.setattr(PT, "_ROOT", str(repo))

    def not_check_7(*args, **kwargs):
        raise AssertionError("--check-published ran a check other than 7")

    for name in ("check_dangling", "check_upstream_sync", "check_release_notes",
                 "check_leak_scan", "build_core"):
        monkeypatch.setattr(PT, name, not_check_7)
    run = PT.proctree.run

    def git_only(cmd, *args, **kwargs):
        # The name review, the suite and the core probe run in a Python of their own.
        if cmd[0] == PT.sys.executable:
            not_check_7()
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(PT, "proctree", _proctree_with(git_only))
    return repo, up, rel, pub


def _main(monkeypatch, *argv):
    return PT.main(list(argv))


def test_check_published_runs_check_7_alone_and_exits_with_its_status(release, monkeypatch,
                                                                       capsys):
    repo, up, rel, pub = release
    assert _main(monkeypatch, rel, f"--upstream={up}", f"--check-published={pub}") == 0
    assert "PASS" in capsys.readouterr().out
    edited = commit_files(repo, {"README.md": INTRO + GUIDE}, "a hand edit")
    assert _main(monkeypatch, rel, f"--upstream={up}", f"--check-published={edited}") == 1
    out = capsys.readouterr().out
    assert f"{edited} is not the assembled tree: README.md: {edited} holds different bytes" \
        in out


def test_check_published_compares_the_modes_git_records(release, monkeypatch, capsys):
    """The assembled tree's modes are the release commit's and the upstream ref's, whatever
    the files on disk carry: a pushed branch that made a file executable fails."""
    repo, up, rel, pub = release
    git_in(repo, "update-index", "--chmod=+x", "README.md")
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "chmod")
    chmod = git_in(repo, "rev-parse", "HEAD")
    assert _main(monkeypatch, rel, f"--upstream={up}", f"--check-published={chmod}") == 1
    out = capsys.readouterr().out
    assert f"README.md: {chmod} has mode 100755, the assembled tree 100644" in out
    assert "holds different bytes" not in out


def test_a_grafted_file_takes_the_mode_the_upstream_ref_records(release, monkeypatch, capsys):
    repo, up, rel, pub = release
    owned = PT._UPSTREAM_OWNED[0]
    git_in(repo, "update-index", "--chmod=+x", owned)
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "chmod")
    up_x = git_in(repo, "rev-parse", "HEAD")
    assert _main(monkeypatch, rel, f"--upstream={up_x}", f"--check-published={up_x}") == 0
    assert _main(monkeypatch, rel, f"--upstream={up_x}", f"--check-published={pub}") == 1
    assert f"{owned}: {pub} has mode 100644, the assembled tree 100755" \
        in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32",
                    reason="Windows files carry no execute bit, so no file's mode on disk "
                           "can disagree with git's there")
def test_the_assembled_modes_come_from_git_not_from_the_disk(release, monkeypatch, capsys):
    """Files whose mode on disk disagrees with the one git records are compared by git's."""
    repo, up, rel, pub = release
    build = PT._build

    def build_executable(rev, dest):
        pruned = build(rev, dest)
        os.chmod(os.path.join(dest, "README.md"), 0o755)
        return pruned

    monkeypatch.setattr(PT, "_build", build_executable)
    assert _main(monkeypatch, rel, f"--upstream={up}", f"--check-published={pub}") == 0
    assert "PASS" in capsys.readouterr().out


def test_a_grafted_file_is_executable_on_disk_when_the_upstream_ref_says_so(release, tmp_path):
    repo, up, rel, pub = release
    owned = PT._UPSTREAM_OWNED[0]
    git_in(repo, "update-index", "--chmod=+x", owned)
    git_in(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "chmod")
    up_x = git_in(repo, "rev-parse", "HEAD")
    dest = str(tmp_path / "graft-dest")
    os.makedirs(dest)
    grafted, problems = PT._graft_upstream(up_x, dest, git_dir=str(repo))
    assert problems == [] and owned in grafted
    other = next(r for r in PT._UPSTREAM_OWNED if r != owned)
    # What the assembled tree records is the upstream ref's mode, on every platform.
    modes = PT.assembled_modes(None, up_x, grafted, git_dir=str(repo))
    assert modes[owned] == "100755" and modes[other] == "100644"
    if sys.platform != "win32":                 # Windows files carry no execute bit
        assert os.stat(os.path.join(dest, owned)).st_mode & 0o111 == 0o111
        assert os.stat(os.path.join(dest, other)).st_mode & 0o111 == 0


def test_a_graft_that_fails_fails_check_published(release, monkeypatch, capsys):
    repo, up, rel, pub = release
    assert _main(monkeypatch, rel, "--upstream=no-such-ref", f"--check-published={pub}") == 1
    assert "does not resolve" in capsys.readouterr().out
    # a ref that resolves but lacks the owned files
    assert _main(monkeypatch, rel, f"--upstream={rel}", f"--check-published={pub}") == 1
    assert "declared upstream-owned but absent" in capsys.readouterr().out


@pytest.mark.parametrize("ours_cites", [False, True])
def test_dangling_references_in_grafted_files_are_not_ours_to_fix(
        tmp_path, monkeypatch, capsys, ours_cites):
    """Check 2 reads this tree's own files: an upstream-owned file that cites the pruned tier
    is not a failure, one of ours is."""
    repo = tmp_path / "dangling"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    cites = f"See {PT._INTERNAL}notes.md for more.\n"
    owned = {r: cites for r in PT._UPSTREAM_OWNED}
    up = commit_files(repo, owned, "upstream")
    tier = {PT._INTERNAL + "notes.md": OLD, **{r: GUIDE for r in PT._INTERNAL_FILES}}
    with open(os.path.join(_ROOT, "tools", "leak_scan.py"), encoding="utf-8") as f:
        scanner = f.read()
    app = {"README.md": INTRO + (cites if ours_cites else ""), "tests/test_a.py": "x = 1\n",
           "tools/leak_scan.py": scanner}
    rel = commit_files(repo, {**app, **tier, **{r: None for r in owned}}, "release")
    monkeypatch.setattr(PT, "_ROOT", str(repo))
    quiet = {"check_upstream_sync": lambda *a, **k: [],
             "check_release_notes": lambda *a, **k: ("", []),
             "check_leak_scan": lambda dest: [],
             "build_core": lambda dest, work: (None, "stubbed")}
    for name, fn in quiet.items():
        monkeypatch.setattr(PT, name, fn)
    run = PT.proctree.run

    def run_git_only(cmd, *args, **kwargs):
        if cmd[0] == PT.sys.executable:
            return PT.proctree.Run(cmd, 0, "stub\n", "", False)
        return run(cmd, *args, **kwargs)

    monkeypatch.setattr(PT, "proctree", _proctree_with(run_git_only))
    _main(monkeypatch, rel, f"--upstream={up}")      # exits 1: the stubbed core build
    out = capsys.readouterr().out
    if ours_cites:
        assert "dangling references" in out and "README.md" in out
        line = out.split("dangling references", 1)[1].splitlines()[0]
        assert not [r for r in PT._UPSTREAM_OWNED if r in line], line
    else:
        assert "dangling references" not in out


@pytest.mark.parametrize("check_published", [False, True])
def test_a_blob_git_cannot_return_exits_2_naming_it(release, check_published, capsys):
    """A read the tool needs that git refuses means it could not run: exit 2, the read named."""
    repo, up, rel, pub = release
    gone = commit_files(repo, {"docs/gone.md": "a file whose blob goes missing\n"}, "gone")
    blob = git_in(repo, "rev-parse", f"{gone}:docs/gone.md")
    loose = os.path.join(repo, ".git", "objects", blob[:2], blob[2:])
    os.chmod(loose, 0o600)
    os.remove(loose)
    extra = [f"--check-published={gone}"] if check_published else []
    assert PT._main([gone, f"--upstream={up}", *extra]) == 2
    assert "docs/gone.md" in capsys.readouterr().err


def test_an_exit_with_a_status_passes_through_as_it_is(monkeypatch, capsys):
    """An exit carrying a status rather than a message is raised on unchanged, printing
    nothing."""
    def main(_argv):
        raise SystemExit(3)
    monkeypatch.setattr(PT, "main", main)
    with pytest.raises(SystemExit) as exc:
        PT._main([])
    assert exc.value.code == 3
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("keep", [False, True])
def test_a_publish_build_that_stops_removes_its_working_directories(release, monkeypatch,
                                                                    tmp_path, keep):
    """A helper that exits midway (here the export) leaves neither the assembled tree nor the
    native core's work directory behind; --keep keeps the tree only."""
    repo, up, rel, pub = release
    made = []

    def mkdtemp(prefix):
        made.append(tmp_path / f"{prefix}{len(made)}")
        made[-1].mkdir()
        return str(made[-1])

    def stop(*_a, **_k):
        raise SystemExit("git cat-file did not return blob x")

    monkeypatch.setattr(PT, "tempfile", types.SimpleNamespace(mkdtemp=mkdtemp))
    monkeypatch.setattr(PT, "_assemble", stop)
    with pytest.raises(SystemExit, match="did not return blob"):
        _main(monkeypatch, rel, f"--upstream={up}", *(["--keep"] if keep else []))
    assert len(made) == 2
    assert [d.exists() for d in made] == [keep, False]


def test_check_published_lists_twenty_differences_and_counts_the_rest(release, monkeypatch,
                                                                      capsys):
    repo, up, rel, pub = release
    extra = commit_files(repo, {f"extra/{i:02d}.md": GUIDE for i in range(25)}, "extras")
    assert _main(monkeypatch, rel, f"--upstream={up}", f"--check-published={extra}") == 1
    out = capsys.readouterr().out
    assert out.count(f"{extra} is not the assembled tree: ") == 20
    assert "extra/19.md: in" in out and "extra/20.md" not in out
    assert "... and 5 more difference(s)" in out


@pytest.mark.parametrize("argv", [["--check-published"], ["--check-published", "pub"],
                                  ["--check-published="]])
def test_check_published_without_its_ref_after_an_equals_sign_is_refused(release, monkeypatch,
                                                                         capsys, argv):
    repo, up, rel, pub = release
    monkeypatch.setattr(PT, "_build", lambda *a, **k: pytest.fail("a tree was built"))
    assert _main(monkeypatch, rel, *argv) == 2
    assert "--check-published takes a value" in capsys.readouterr().err


@pytest.mark.parametrize("arg, message", [
    ("--check-publish=pub", "unknown option --check-publish"),
    ("--check_published=pub", "unknown option --check_published"),
    ("--kep", "unknown option --kep"),
    ("--keep=yes", "--keep takes no value")])
def test_an_unknown_option_or_a_flag_given_a_value_is_refused(release, monkeypatch, capsys,
                                                              arg, message):
    repo, up, rel, pub = release
    monkeypatch.setattr(PT, "_build", lambda *a, **k: pytest.fail("a tree was built"))
    assert _main(monkeypatch, rel, arg) == 2
    assert message in capsys.readouterr().err


def test_a_deleted_file_upstream_changed_only_the_executable_bit_of_is_a_revert(tmp_path):
    """A path the tree deleted that upstream changed in any way, its bit alone included, is
    refused as REVERT; a path upstream left alone that the tree deleted passes."""
    h = _hist(tmp_path, {"tools/run.sh": "#!/bin/sh\necho a tool\n", "README.md": "Words.\n"})
    h.land("push")
    revert_shapes.git(h.root, "checkout", "-q", "up")
    revert_shapes.git(h.root, "update-index", "--chmod=+x", "tools/run.sh")
    revert_shapes.git(h.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                      "-m", "mode")
    assert _verdicts(h, h.tree(str(tmp_path / "dest"), {"tools/run.sh": None})) == \
        {"tools/run.sh": "REVERT"}
    assert "README.md" not in _verdicts(h, h.tree(str(tmp_path / "dest2"), {"README.md": None}))


# ------------------------------------------- the executable bit, apart from the content verdict
_TXT = [f"m{i:02d}" for i in range(40)]


def _txt(*swap):
    """The text of _TXT with each (index, word) of `swap` written in (a None word deletes)."""
    words = list(_TXT)
    for i, w in swap:
        words[i] = w
    return ("\n".join(" ".join(w for w in words[k:k + 10] if w) for k in range(0, 40, 10))
            + "\n").encode()


# (kind, content verdict, absent side) -> (published, upstream, tree) contents; None is absent.
_CONTENTS = {
    "text": {("KEPT", "none"): (_txt(), _txt((5, "u5")), _txt((5, "u5"))),
             ("EDIT", "none"): (_txt(), _txt((5, "u5")), _txt((5, "r5"))),
             ("LOST", "none"): (_txt(), _txt((5, "u5")), _txt()),
             ("REVERT", "none"): (_txt(), _txt((5, "u5")), _txt((5, None))),
             ("KEPT", "published"): (None, _txt(), _txt()),
             ("EDIT", "published"): (None, _txt(), _txt((5, "r5"), (6, None), (7, "r7"))),
             ("LOST", "published"): (None, _txt(), None),
             ("KEPT", "upstream"): (_txt(), None, None),
             ("EDIT", "upstream"): (_txt(), None, _txt((5, "r5"))),
             ("LOST", "upstream"): (_txt(), None, _txt()),
             ("REVERT", "upstream"): (_txt(), None, _txt((5, None))),
             ("REVERT", "tree"): (_txt(), _txt((5, "u5")), None)},
    "binary": {("KEPT", "none"): (b"\0b0", b"\0b1", b"\0b1"), ("EDIT", "none"): (b"\0b0", b"\0b1", b"\0b2"),
               ("LOST", "none"): (b"\0b0", b"\0b1", b"\0b0"), ("KEPT", "published"): (None, b"\0b1", b"\0b1"),
               ("EDIT", "published"): (None, b"\0b1", b"\0b2"), ("LOST", "published"): (None, b"\0b1", None),
               ("KEPT", "upstream"): (b"\0b0", None, None), ("EDIT", "upstream"): (b"\0b0", None, b"\0b2"),
               ("LOST", "upstream"): (b"\0b0", None, b"\0b0"), ("REVERT", "tree"): (b"\0b0", b"\0b1", None)}}
_CONTENTS["symlink"] = {k: tuple(None if v is None else ("link", v.strip(b"\0").decode()[:2] or "t")
                                 for v in sides) for k, sides in _CONTENTS["binary"].items()}
# (published, upstream, tree) executable bits: none changed, upstream sets or clears the bit,
# and the tree keeps upstream's or holds the published one.
_BITS = {"no change": (False, False, False), "set, kept": (False, True, True),
         "set, lost": (False, True, False), "cleared, kept": (True, False, False),
         "cleared, lost": (True, False, True)}


def _put(root, rel, side, executable=False):
    """Write `side` (bytes, ("link", target) or None) at `rel` under `root`."""
    full = os.path.join(root, rel)
    if os.path.lexists(full):
        os.remove(full)
    if side is None:
        return
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if isinstance(side, tuple):
        os.symlink(side[1], full)
        return
    with open(full, "wb") as f:
        f.write(side)
    os.chmod(full, 0o755 if executable else 0o644)


def _mode_points():
    """(path, kind, content verdict, absent side, bits name, its sides) of every point."""
    points = []
    for kind, table in _CONTENTS.items():
        for (verdict, absent), sides in table.items():
            for bits in _BITS if kind != "symlink" else ["no change"]:
                if bits != "no change" and (sides[1] is None or sides[2] is None) or \
                        sides[0] is None and _BITS[bits][0]:
                    continue                 # a bit only a file has, and none for an absent one
                points.append((f"{kind}/{verdict}/{absent}/{bits}.x".replace(" ", "_").replace(",", ""),
                               kind, verdict, absent, bits, sides))
    return points


@pytest.mark.skipif(sys.platform == "win32", reason="Windows files have no executable bit")
def test_the_executable_bit_is_judged_on_every_path_whatever_the_content_verdict(tmp_path):
    """Every content verdict (KEPT, EDIT, LOST, REVERT) with each side absent in turn, for text,
    a binary and a symlink, times every change of the executable bit: a path's problems are its
    content verdict (but KEPT) plus LOST when upstream set or cleared the bit, or added the file
    with it set, and the tree holds the published bit again."""
    points = _mode_points()
    h = revert_shapes.History(str(tmp_path / "h"), PT)
    root = h.root
    revert_shapes.git(root, "checkout", "-q", "main")
    for path, _k, _v, _a, bits, sides in points:
        _put(root, path, sides[0], _BITS[bits][0])
    _put(root, "swi3s_studio/__init__.py", b'__version__ = "1.0.0"\n')
    revert_shapes.git(root, "add", "-A")
    revert_shapes.git(root, "commit", "-q", "-m", "release")
    revert_shapes.git(root, "tag", "v1.0.0")
    revert_shapes.git(root, "checkout", "-q", "up")
    revert_shapes.git(root, "merge", "-q", "--no-ff", "-m", "Release\n\n" + PT._PUBLISH_MARK, "main")
    for path, _k, _v, _a, bits, sides in points:
        _put(root, path, sides[1], _BITS[bits][1])
    revert_shapes.git(root, "add", "-A")
    revert_shapes.git(root, "commit", "-q", "--allow-empty", "-m", "a contribution")
    dest = str(tmp_path / "dest")
    os.makedirs(dest)
    for path, _k, _v, _a, bits, sides in points:
        _put(dest, path, sides[2], _BITS[bits][2])
    base = PT._published_base(git_in(root, "rev-parse", "up"), root)
    refused, conflicts = PT.lost_changes(dest, base, git_in(root, "rev-parse", "up"), root)
    got: dict[str, list[str]] = {}
    for p in refused:
        got.setdefault(p.path, []).append(p.kind)
    for c in conflicts:
        got.setdefault(c.path, []).append("EDIT")
    wrong = []
    for path, _k, verdict, absent, bits, _sides in points:
        expect = ([] if verdict == "KEPT" else [verdict]) + (["LOST"] if bits.endswith("lost") else [])
        if sorted(got.get(path, [])) != sorted(expect):
            wrong.append((path, sorted(got.get(path, [])), expect))
    assert wrong == [], f"{len(wrong)} of {len(points)} wrong: {wrong[:20]}"


@pytest.mark.parametrize("windows", [False, True], ids=["bit recorded", "windows"])
def test_a_binary_at_upstreams_bytes_with_the_published_bit_is_lost_not_an_edit(monkeypatch, windows):
    """A binary at upstream's bytes with the published bit is KEPT, and the bit is LOST where
    the platform records one; Windows records no bit, so nothing is lost there."""
    monkeypatch.setattr(PT, "_WINDOWS", windows)
    assert PT._content((b"\0a", "100644"), (b"\0b", "100755"), (b"\0b", "100644"))[0] == "KEPT"
    assert PT._mode_lost((b"\0a", "100644"), (b"\0b", "100755"), (b"\0b", "100644")) is not windows


# ------------------------------------------------ what an approval stands for and what it shows
def _ten(*words):
    words = list(words)
    return "".join(" ".join(words[i:i + 10]) + "\n" for i in range(0, len(words), 10))


def test_two_trees_differing_anywhere_in_a_whitespace_conflict_have_different_digests():
    """Upstream respaces one gap between words it kept; every tree writing one to three words
    of its own into the gap, with its own spacing, or deleting the gap's right word, is an
    EDIT, and no two such trees share a digest: an EDIT's places are its whole conflicts."""
    import itertools
    w = [f"w{i:02d}" for i in range(12)]
    left, right = " ".join(w[:5]), " ".join(w[5:]) + "\n"
    trees = {left + sp + sp.join(own) + sp + right
             for n in (1, 2, 3) for own in itertools.product(("T1", "T2"), repeat=n)
             for sp in ("  ", "\t")}
    trees |= {left + "  " + " ".join(w[6:]) + "\n", left + "  " + " ".join(w[7:]) + "\n",
              left + "  T1 " + " ".join(w[6:]) + "\n"}
    by_digest: dict[str, set[str]] = {}
    for tree in trees:
        kind, places = PT._content(*((t.encode(), "100644") for t in
                                     (left + "  " + right, left + " " + right, tree)))
        assert kind == "EDIT", (tree, kind)
        by_digest.setdefault(PT.conflicts_digest([PT.Conflict("a.md", "", tuple(places))]),
                             set()).add(tree)
    assert [t for t in by_digest.values() if len(t) > 1] == []


def test_the_whitespace_judgement_aligns_each_pair_of_sides_once(monkeypatch):
    calls = []
    aligned = PT._aligned
    monkeypatch.setattr(PT, "_aligned", lambda a, b: calls.append(1) or aligned(a, b))
    sides = [(t.encode(), "100644") for t in ("a  b c d\n", "a b c d\n", "a  X c d\n")]
    assert PT._content(*sides)[0] == "EDIT" and len(calls) == 2


def test_two_trees_differing_anywhere_in_a_conflict_have_different_digests(tmp_path):
    """Over seeded conflicts of 1 to 60 words in 12 files: trees that differ only at one word,
    anywhere in a conflict, past what is printed included, never share a digest."""
    import random
    rng = random.Random(20261202)
    w = [f"x{i:02d}" for i in range(80)]
    files, spans = {}, {}
    for k in range(12):
        start, size = rng.randrange(0, 15), rng.choice((1, 2, 7, 30, 60))
        spans[f"c{k:02d}.md"] = (start, size)
        files[f"c{k:02d}.md"] = _ten(*w)
    h = _hist(tmp_path, files)
    h.land("push")
    h.upstream({rel: _ten(*w[:a], *[f"up{i}" for i in range(n)], *w[a + n:])
                for rel, (a, n) in spans.items()})
    ours = {rel: [f"own{i}" for i in range(n)] for rel, (_a, n) in spans.items()}

    def digest(name, changed=None):
        tree = {rel: _ten(*w[:a], *(ours[rel] if rel != changed[0] else
                                    ours[rel][:changed[1]] + ["SNEAKY"] + ours[rel][changed[1] + 1:]),
                          *w[a + n:]) if changed else
                _ten(*w[:a], *ours[rel], *w[a + n:]) for rel, (a, n) in spans.items()}
        dest = h.tree(str(tmp_path / name), tree)
        head = git_in(h.root, "rev-parse", "up")
        _lost, conflicts = PT.lost_changes(dest, PT._published_base(head, h.root), head, h.root)
        assert len(conflicts) == len(spans), conflicts
        return PT.conflicts_digest(conflicts)

    seen = {digest("t-base")}
    for k, (rel, (_a, n)) in enumerate(spans.items()):
        seen.add(digest(f"t{k}", (rel, rng.randrange(n))))
    assert len(seen) == len(spans) + 1


def test_a_long_side_is_cut_on_screen_and_the_cut_is_said(tmp_path):
    h = _hist(tmp_path, {"a.md": _ten(*_W)})
    h.land("push")
    h.upstream({"a.md": _ten(*[f"up{i:02d}" for i in range(40)])})
    dest = h.tree(str(tmp_path / "dest"), {"a.md": _ten(*[f"own{i:02d}" for i in range(40)])})
    listing = "\n".join(_check_3b(h, dest))
    assert "cut here on screen" in listing and "up39" in listing, listing


# Upstream's change at distance 0 from an edit of the tree's own: one conflict, an EDIT.
_W50 = [f"w{i:02d}" for i in range(50)]
_DISTANCE_0 = {
    "adjacent words across a line break": (_ten(*_W50[:19], "u19", *_W50[20:]),
                                           _ten(*_W50[:20], "r20", *_W50[21:]), ["u19"]),
    "adjacent words in a line": (_ten(*_W50[:14], "u14", *_W50[15:]),
                                 _ten(*_W50[:15], "r15", *_W50[16:]), ["u14"]),
    "adjacent whole lines": (_ten(*_W50[:10], *[f"u{i}" for i in range(10, 20)], *_W50[20:]),
                             _ten(*_W50[:20], *[f"r{i}" for i in range(20, 30)], *_W50[30:]),
                             [f"u{i}" for i in range(10, 20)]),
    "upstream at k and k+2, the tree at k+1": (_ten(*_W50[:14], "u14", _W50[15], "u16", *_W50[17:]),
                                               _ten(*_W50[:15], "r15", *_W50[16:]), ["u14", "u16"]),
    "upstream inserts before the tree's edit": (_ten(*_W50[:15], "uins", *_W50[15:]),
                                                _ten(*_W50[:15], "r15", *_W50[16:]), ["uins"])}


@pytest.mark.parametrize("name", sorted(_DISTANCE_0))
def test_an_edit_at_distance_0_lists_upstreams_words_the_tree_drops(name, tmp_path):
    """An edit (or, where the whitespace between the words shows upstream's change a place of
    its own, a loss), never a pass without the digest, whose listing names upstream's words
    the tree drops."""
    theirs, ours, dropped = _DISTANCE_0[name]
    h = _hist(tmp_path, {"a.md": _ten(*_W50)})
    h.land("push")
    h.upstream({"a.md": theirs})
    dest = h.tree(str(tmp_path / "dest"), {"a.md": ours})
    assert _verdicts(h, dest)["a.md"] in ("EDIT", "LOST")
    shown = [ln for ln in "\n".join(_check_3b(h, dest)).splitlines()
             if "upstream's, not the tree's:" in ln]
    assert shown and all(w in " ".join(shown) for w in dropped), shown


# (name, published, upstream): whitespace upstream changed between words it kept.
_SPACING = {"indentation": ("def f(x):\n    if x:\n        y = 1\n    return y\n",
                            "def f(x):\n    if x:\n        y = 1\n        return y\n"),
            "spacing in a literal": ('S = "a  b"\nT = 1\n', 'S = "a b"\nT = 1\n'),
            "a paragraph split": ("one two three\nfour five six\n",
                                  "one two three\n\nfour five six\n"),
            "a tab": ("a\tb c\n", "a b c\n"), "line ends": ("a b\r\nc d\r\n", "a b\nc d\n"),
            "the end of the file": ("a b c\n", "a b c\n\n")}


def _spacing_tree(name, tree):
    published, theirs = _SPACING[name]
    return {"kept": theirs, "published": published,
            "kept, own edit far": "far words of the tree's own, added\n" + theirs}[tree]


@pytest.mark.parametrize("tree", ["kept", "kept, own edit far", "published"])
@pytest.mark.parametrize("name", sorted(_SPACING))
def test_whitespace_upstream_changed_between_words_it_kept_is_held(name, tree, tmp_path):
    """Upstream's indentation, spacing, paragraph split, tab, line ends and end of file: a tree
    holding them (or holding them beside an edit of its own far away) passes; one holding the
    published whitespace again is refused."""
    published, theirs = _SPACING[name]
    h = _hist(tmp_path, {"a.txt": published})
    h.land("push")
    h.upstream({"a.txt": theirs})
    dest = h.tree(str(tmp_path / "dest"), {"a.txt": _spacing_tree(name, tree)})
    want = {"kept": {}, "kept, own edit far": {}, "published": {"a.txt": "LOST"}}[tree]
    assert _verdicts(h, dest) == want


def test_a_tree_rewrapping_text_upstream_wrote_keeps_it_and_one_reverting_spacing_is_refused(
        tmp_path):
    """Re-wrapping upstream's new text is the tree's own formatting; holding the same words
    as upstream with the published whitespace back where upstream changed it, beside
    whitespace of the tree's own, is a revert; whitespace of its own where upstream changed
    it is an edit."""
    base = "aa bb cc\ndd ee ff\n"
    theirs = "aa  bb cc\ndd ee ff\nnew words here\n"
    for tree, want in (("aa  bb cc\ndd ee ff\nnew\nwords here\n", {}),
                       ("aa bb  cc\ndd ee ff\nnew words here\n", {"a.txt": "REVERT"}),
                       ("aa\tbb  cc\ndd ee ff\nnew words here\n", {"a.txt": "EDIT"})):
        h = _hist(tmp_path, {"a.txt": base}, name=f"h{len(want)}{tree.count(chr(9))}")
        h.land("push")
        h.upstream({"a.txt": theirs})
        dest = h.tree(str(tmp_path / f"d{len(want)}{tree.count(chr(9))}"), {"a.txt": tree})
        assert _verdicts(h, dest) == want, tree


# (published, upstream) whitespace of one gap: the gap before word 5 of ten words, or, for the
# end of the file, the whitespace after the last word.
_GAP = {"indentation": ("\n      ", "\n    "), "spacing": ("  ", " "), "a tab": ("\t", " "),
        "a paragraph split": ("\n", "\n\n"), "line ends": ("\r\n", "\n"),
        "the end of the file": ("\n", "\n\n")}
# The word changed, by how many untouched words lie between it and the gap.
_DISTANCE = {"0": 0, "1": 1, "far": 4}


def _gap_text(name: str, gap: str, changed: int | None) -> bytes:
    """Ten words with `gap` in _GAP[name]'s place and word `changed` rewritten."""
    words = [f"w{i}" if i != changed else f"X{i}" for i in range(10)]
    if name == "the end of the file":
        return (" ".join(words) + gap).encode()
    return (" ".join(words[:5]) + gap + " ".join(words[5:]) + "\n").encode()


@pytest.mark.parametrize("held", ["published", "upstream's"])
@pytest.mark.parametrize("side", ["tree", "upstream"])
@pytest.mark.parametrize("distance", sorted(_DISTANCE))
@pytest.mark.parametrize("name", sorted(_GAP))
def test_whitespace_beside_a_word_change_is_judged_by_the_words_all_sides_share(
        name, distance, side, held, tmp_path):
    """Upstream changes one gap's whitespace; the tree or upstream rewrites a word at a
    distance from it, the tree holding the other's word, and the tree holds the published or
    upstream's whitespace in the gap. With one untouched word or more between, the published
    whitespace is refused; at distance 0 it is an edit (listed) where the tree wrote the word,
    and the whitespace of upstream's own text where upstream wrote it. Upstream's whitespace
    is kept."""
    published, theirs = _GAP[name]
    at = 9 - _DISTANCE[distance] if name == "the end of the file" else 5 + _DISTANCE[distance]
    upstream_word, tree_word = (None, at) if side == "tree" else (at, at)
    was = (_gap_text(name, published, None), "100644")
    now = (_gap_text(name, theirs, upstream_word), "100644")
    ours = (_gap_text(name, published if held == "published" else theirs, tree_word), "100644")
    kind, places = PT._content(was, now, ours)
    if held == "upstream's":
        want = {"KEPT"}
    elif distance != "0":
        want = {"LOST", "REVERT"}
    else:
        want = {"EDIT"} if side == "tree" else {"KEPT"}
    assert kind in want, (kind, places)
