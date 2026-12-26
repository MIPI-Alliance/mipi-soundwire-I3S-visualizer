#!/usr/bin/env python3
"""Build and VERIFY the tree that gets published.

    python3 tools/publish_tree.py              # from HEAD: uncommitted changes are NOT included
    python3 tools/publish_tree.py <sha>        # from a specific commit
    python3 tools/publish_tree.py --keep       # leave the built tree on disk to inspect
    python3 tools/publish_tree.py --upstream=<ref>   # default public/main
    python3 tools/publish_tree.py <sha> --message-out=<f>   # write the branch commit message
    python3 tools/publish_tree.py <sha> --preview           # an unfinished cycle, for preview
    python3 tools/publish_tree.py <sha> --approve-names=<digest>   # a person read the new names
    python3 tools/publish_tree.py <sha> --approve-conflicts=<digest>  # a person read 3b's edits
    python3 tools/publish_tree.py <sha> --check-published=<ref>   # check 7 alone: <ref> is the tree

The published tree is this repository MINUS the internal tier (docs/internal/), PLUS the
handful of files the upstream project owns rather than us (see _UPSTREAM_OWNED). Both halves
are derivable relationships, not a curated copy: re-running this reproduces the tree exactly,
so the release tag can state what it is rather than asking anyone to trust a hand-pruned
snapshot.

The upstream half exists because publishing is a tree REPLACEMENT onto a repository that has
its own history: files added there by its maintainers are not in this tree, and a naive
replacement deletes them.

The checks run AFTER assembling, each against one way a published tree can be broken:

  1. nothing from the internal tier survived                (the prune actually happened)
  2. no file of this tree's own (the grafted upstream-      (no dangling links)
     owned files excepted), in any reading leak_scan makes
     of it, REFERENCES the internal tier: names its path or
     an internal file, holds a path that resolves into it or
     names a pruned file under internal/ (any syntax, any
     escaping, any case), or is a symlink into it; a file or
     directory that cannot be read fails the check
  3. every upstream-owned file is present, and none of      (a tree replacement cannot
     them was shadowed by a copy of ours                     silently revert upstream)
 3b. the release tree loses nothing the upstream branch     (a tree replacement cannot
     changed since the last release published there: a       silently revert what was
     three-way merge, word by word and then of the            merged upstream)
     whitespace upstream changed between words it kept, of
     the upstream head into the release tree, with the
     published tree (the release tag's, less the internal
     tier) as the base, changes nothing, and a place both
     changed holds words of the tree's own (an edit, listed
     and passed only with --approve-conflicts=<digest>); a
     binary, symlink or executable bit that is the
     published one again is lost, and every path of the
     internal tier upstream holds is lost. The base is the
     newest publish commit reachable
     from the upstream head that is no preview; its tag
     must be in the checkout
  4. the tree carries docs/releases/v<its own version>.md,  (a description cannot claim work
     and no docs/releases/next.md; the branch message is     the tag does not contain)
     DERIVED from it. A --preview describes itself from
     next.md when the tree has one
  5. this checkout's leak scan passes on the ASSEMBLED      (what ships is what is scanned)
     tree, with the site patterns of $SWI3S_LEAK_PATTERNS
 5b. every NAME new since the published tree is approved    (the denylist's blind spot: a
     by a person (tools/name_review.py)                      name nobody listed)
  6. the test suite passes on the ASSEMBLED tree, against   (nothing load-bearing was pruned)
     a native core compiled from that tree's own native/

--check-published=<ref> runs one check on its own, against the branch as pushed: it builds
the tree (prune and graft), runs check 7 and none of the others, and exits 0 only when it
passes. It takes a commit, --upstream and --keep, and refuses the options of the other checks.

  7. every file of <ref>'s tree is the assembled tree's,     (what was pushed is what the
     byte for byte and mode for mode, and neither has a       tool built, not a hand edit)
     file the other lacks

A change the assembled tree needs is a commit on the release branch, published from that
commit; the assembled tree is never edited.

Check 6 is the one that cannot be replaced by reading a manifest: docs are safe to drop,
but a fixture or module is not, and only running the suite proves which is which.

Check 4 is not about a broken tree but about a description that disagrees with one. One
reviewed file in the tree, referenced by every consumer, cannot drift from itself.
"""
from __future__ import annotations

import glob
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shutil
import stat
import sys
import tempfile
import textwrap
from collections.abc import Iterator
from typing import NamedTuple

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import leak_scan  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file
import outcome  # noqa: E402
import proctree  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WINDOWS = os.name == "nt"
_INTERNAL = "docs/internal/"
# Maintainers'-tier files that live outside docs/internal/ because a tool expects them where
# they are: CLAUDE.md is the coding agent's instructions for this checkout, and it names
# places outside the tree. Pruned with the tier; nothing published may refer to them.
_INTERNAL_FILES = ("CLAUDE.md",)

# Files the UPSTREAM repository owns. We must not carry our own copy of these (ours would
# clobber theirs on publish) and must not drop them (that reverts their maintainers' work),
# so they are taken from the upstream ref at assembly time. Keep this list SHORT: it is for
# files that are meaningless or actively broken here — a workflow calling an org-level
# reusable workflow errors on every push in a repository that cannot resolve it.
_UPSTREAM_OWNED = (
    ".mipi/project.yml",
    ".github/workflows/config-check.yml",
    # CODEOWNERS names PEOPLE, so it changes upstream without anything here
    # moving, and a stale copy would silently un-name a maintainer. Who maintains
    # that repository is decided upstream.
    "CODEOWNERS",
)


def _build(rev: str | None, dest: str, git_dir: str | None = None
           ) -> tuple[list[str], frozenset[str]]:
    """Export the tree at `rev` (or the working tree's HEAD content) into dest, minus the
    internal tier. Only TRACKED files land — an untracked local file cannot leak into a
    published tree by accident. Each file is written from its blob, so it holds exactly the
    bytes git stores for it whatever the checkout's core.autocrlf and core.eol and whatever
    .gitattributes says (eol, text, ident, filter, export-subst). A file is executable when
    git records 100755 and a symlink is a symlink; a submodule entry is not exported.
    Returns (the pruned top-level entries, internal_tier of the tracked paths)."""
    cwd = git_dir or _ROOT
    listing = _git(["ls-tree", "-r", "-z", "--full-tree", rev or "HEAD"], cwd)
    if listing.returncode != 0:
        raise SystemExit(f"publish_tree: git cannot list {rev or 'HEAD'}: {listing.err.strip()}")
    entries = []
    for entry in listing.raw.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, kind, blob = meta.decode().split()
        if kind == "blob":
            entries.append((mode, blob, path.decode("utf-8")))
    try:
        blobs = leak_scan.git_blobs([blob for _mode, blob, _rel in entries], cwd,
                                    [rel for _mode, _blob, rel in entries])
    except leak_scan.Unreadable as e:
        raise SystemExit(f"publish_tree: exporting {rev or 'HEAD'}: {e}")
    for (mode, _blob, rel), data in zip(entries, blobs):
        full = os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        if mode == "120000":
            os.symlink(data.decode("utf-8"), full)
            continue
        with open(full, "wb") as f:
            f.write(data)
        if mode == "100755":
            os.chmod(full, os.stat(full).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    pruned = []
    internal_dir = os.path.join(dest, _INTERNAL.rstrip("/"))
    if os.path.isdir(internal_dir):
        for name in sorted(os.listdir(internal_dir)):
            pruned.append(_INTERNAL + name)
        shutil.rmtree(internal_dir)
    for rel in _INTERNAL_FILES:
        full = os.path.join(dest, rel)
        if os.path.isfile(full):
            os.remove(full)
            pruned.append(rel)
    return pruned, internal_tier(rel for _mode, _blob, rel in entries)


def _graft_upstream(ref: str, dest: str,
                    git_dir: str | None = None) -> tuple[list[str], list[str]]:
    """Copy the upstream-owned files in from `ref`, each executable when `ref` records it
    as 100755. Returns (grafted, problems)."""
    git_dir = git_dir or _ROOT
    if _git(["rev-parse", "--verify", "--quiet", ref], git_dir).returncode != 0:
        return [], [f"upstream ref {ref!r} does not resolve — run `git fetch` for the "
                    f"publish remote. A tree built without it would DELETE "
                    f"{len(_UPSTREAM_OWNED)} file(s) the upstream project owns."]
    modes = _ls_tree(ref, git_dir, list(_UPSTREAM_OWNED))
    if modes is None:
        return [], [f"git cannot list {ref!r}, so the upstream-owned files and their modes "
                    f"cannot be read"]
    grafted, problems = [], []
    for rel in _UPSTREAM_OWNED:
        # Ours shadowing theirs is a defect wherever it comes from, so say so rather than
        # silently overwriting: the development tree is not supposed to carry these at all.
        if os.path.exists(os.path.join(dest, rel)):
            problems.append(f"this tree carries {rel}, which upstream owns — publishing it "
                            f"would overwrite theirs")
        blob = _git(["show", f"{ref}:{rel}"], git_dir)
        if blob.returncode != 0:
            problems.append(f"{rel} is declared upstream-owned but absent from {ref}")
            continue
        full = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(blob.raw)
        if modes.get(rel, ("",))[0] == "100755":
            os.chmod(full, os.stat(full).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        grafted.append(rel)
    return grafted, problems


# Every publish commit's message carries this sentence (branch_message), and a preview's subject
# ends with _PREVIEW_SUBJECT. Check 3b's base is the newest publish that is no preview.
_PUBLISH_MARK = "This branch replaces the tree wholesale."
_PREVIEW_SUBJECT = " — PREVIEW, not a release"


def _git(args: list[str], git_dir: str) -> proctree.Run:
    """`git <args>` run in `git_dir`, its output captured (leak_scan.git)."""
    return leak_scan.git(args, git_dir)


def _git_read(args: list[str], git_dir: str, what: str) -> proctree.Run:
    """`git <args>` (_git); raises leak_scan.Unreadable naming `what` when git exits non-zero."""
    run = _git(args, git_dir)
    if run.returncode != 0:
        raise leak_scan.Unreadable(f"git cannot read {what} (exit {run.returncode}): "
                                   f"{run.err.strip()}")
    return run


class Base(NamedTuple):
    """Check 3b's base: the publish commit that landed upstream, and the release it published,
    named by its tag v<version>, whose tree, less the internal tier, is the published tree."""
    landed: str
    version: str


class Lost(NamedTuple):
    """A path whose upstream change the release tree undoes: LOST (a place upstream changed
    that the tree left as published) or REVERT (a place both changed where the tree writes no
    word of its own)."""
    path: str
    kind: str
    message: str


class Place(NamedTuple):
    """The base's, upstream's and the tree's tokens at one place of a path: words, or a
    binary's or symlink's digest, or an executable bit."""
    base: list[str]
    upstream: list[str]
    tree: list[str]


class Conflict(NamedTuple):
    """A path both changed where the tree writes words of its own (an EDIT): `places` are the
    sides' whole tokens at each place, and `listing` shows them to a person (_places)."""
    path: str
    listing: str
    places: tuple[Place, ...]


def _published(path: str) -> bool:
    """Whether `path` of a release's tree is published: not in the internal tier."""
    return not path.startswith(_INTERNAL) and path not in _INTERNAL_FILES


def _published_base(head: str, git_dir: str) -> Base | str:
    """Check 3b's base for the upstream commit `head`, or why there is none: the newest
    publish commit reachable from `head` (one `git merge-base --independent` leaves; a
    preview, which has no tag, is skipped), the version its tree declares, and the tag
    v<version>, which must be in this checkout."""
    log = _git_read(["log", "-z", "--fixed-strings", f"--grep={_PUBLISH_MARK}",
                     "--format=%H%x00%s", head], git_dir, f"the history of {head[:12]}"
                    ).raw.decode("utf-8", "replace").split("\0")
    publishes = [sha for sha, subject in zip(log[0::2], log[1::2])
                 if sha and not subject.endswith(_PREVIEW_SUBJECT)]
    if not publishes:
        return (f"{head[:12]} has no publish commit in its history (one whose message holds "
                f"{_PUBLISH_MARK!r}), so check 3b has no base")
    newest = _git_read(["merge-base", "--independent", *publishes], git_dir,
                       "which publish is the newest").out.split()
    if len(newest) != 1:
        return (f"two publishes not in one line of ancestry are the newest: "
                f"{', '.join(s[:12] for s in newest)}; check 3b cannot tell which was published")
    version = _version_in(_git(["show", f"{newest[0]}:swi3s_studio/__init__.py"], git_dir).out)
    if not version:
        return f"the publish {newest[0][:12]} declares no __version__, so it names no release tag"
    if _git(["rev-parse", "--verify", "--quiet", f"refs/tags/v{version}^{{commit}}"],
            git_dir).returncode != 0:
        return (f"the base of check 3b is the tree published at {newest[0][:12]} (v{version}), "
                f"named by tag v{version}, which this checkout does not have: fetch the "
                f"release tags")
    return Base(newest[0], version)


def _side(full: str) -> tuple[bytes, str] | None:
    """(content, git mode) of the release tree's entry at `full`, or None when absent. A
    symlink's content is its target; on Windows a file's mode is 100644. Raises
    leak_scan.Unreadable naming `full` when it cannot be read."""
    try:
        if os.path.islink(full):
            return os.readlink(full).encode("utf-8"), "120000"
        if not os.path.isfile(full):
            return None
        with open(full, "rb") as f:
            return f.read(), "100644" if _WINDOWS else _file_mode(full)
    except OSError as e:
        raise leak_scan.Unreadable(f"{full}: the release tree's file cannot be read "
                                   f"({e.strerror or e})") from None


# The token that opens a text file's tokens: a present empty file is not an absent one.
_PRESENT = "<file present>"


def _text(side: tuple[bytes, str] | None) -> list[str] | None:
    """The tokens of a text file: a mark of its presence, then its words (whitespace-split, so
    re-wrapping and line ends do not count); [] when absent; None for a symlink or a file that
    is not strict UTF-8 without NUL."""
    if side is None:
        return []
    data, mode = side
    if mode == "120000" or b"\0" in data:
        return None
    try:
        return [_PRESENT] + data.decode("utf-8").split()
    except UnicodeDecodeError:
        return None


def _merge(base: list[str], upstream: list[str], tree: list[str]) -> tuple[str, list[Place]]:
    """(verdict, places) of a three-way merge of `upstream` into `tree` from `base`, one token
    per line, by `git merge-file --diff3`. The verdict: KEPT when the merge changes nothing and
    does not conflict; LOST when a clean region would change the tree (the merge with every
    conflict resolved to the tree's side differs from it); else REVERT when, at some conflict,
    every word of the tree's is the base's or upstream's there; else EDIT. `places` are the
    (base, upstream, tree) tokens of each conflict, or, for LOST, of the region from the first
    to the last token the merge changes, with two tokens either side."""
    size = max(map(len, base + upstream + tree), default=1) + 1
    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for name, tokens in (("tree", tree), ("base", base), ("upstream", upstream)):
            names.append(os.path.join(tmp, name))
            with open(names[-1], "w", encoding="utf-8", newline="\n") as f:
                f.write("".join(t + "\n" for t in tokens))
        got = leak_scan.git(["merge-file", "-p", "--diff3", f"--marker-size={size}",
                             "-L", "tree", "-L", "base", "-L", "upstream", *names], tmp, apart=True)
    if not 0 <= got.returncode <= 127:
        raise leak_scan.Unreadable(f"git merge-file exited {got.returncode}: {got.err.strip()}")
    resolved, places, block = [], [], None
    for line in got.raw.decode("utf-8").split("\n")[:-1]:
        if line.startswith("<" * size + " "):
            block = ([], [], [])
            part = 2
        elif block is not None and line.startswith("|" * size + " "):
            part = 0
        elif block is not None and line == "=" * size:
            part = 1
        elif block is not None and line.startswith(">" * size + " "):
            resolved += block[2]
            places.append(Place(*block))
            block = None
        elif block is not None:
            block[part].append(line)
        else:
            resolved.append(line)
    if resolved != tree:
        i, j = _common(resolved, tree)
        b_i, b_j = (min(n, m) for n, m in zip((i, j), _common(base, tree)))
        return "LOST", [Place(*(side[max(at - 2, 0):len(side) - max(end - 2, 0)] for side, at, end
                                in ((base, b_i, b_j), (resolved, i, j), (tree, i, j))))]
    if not places:
        return "KEPT", []
    reverted = any(set(t) <= set(b) | set(u) for b, u, t in places)
    return ("REVERT" if reverted else "EDIT"), places


def _common(a: list[str], b: list[str]) -> tuple[int, int]:
    """(common prefix, common suffix) of `a` and `b`, in tokens, not overlapping."""
    i = next((k for k, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    j = next((k for k, (x, y) in enumerate(zip(reversed(a[i:]), reversed(b[i:]))) if x != y),
             min(len(a), len(b)) - i)
    return i, j


# Characters of each side of a place printed; the digest covers every token.
_SHOWN = 160


def _shown(tokens: list[str]) -> str:
    """`tokens` for a person to read (a token carrying whitespace shows it escaped before its
    word), cut after _SHOWN characters with the cut said."""
    text = " ".join(t.replace("\t", "") for t in tokens if t != _PRESENT) or "(nothing)"
    if len(text) <= _SHOWN:
        return text
    return f"{text[:_SHOWN]} [... cut here on screen: {len(text) - _SHOWN} more characters]"


def lost_changes(tree: str, base: Base, head: str, git_dir: str
                 ) -> tuple[list[Lost], list[Conflict]]:
    """What the release tree at `tree` does to each path whose blob or mode differs between
    the published tree (the tag v<version> less the internal tier) and `head`, whose every
    path counts, the internal tier's included, the upstream-owned files aside (a path is in
    the release tree when the tree's own listing names it, letter for letter). Its content
    and its executable bit are judged apart, and each loss is listed:
      - the content (`_content`): kept, LOST or REVERT (refused), or an EDIT (a Conflict); a
        path upstream changed in any way, its executable bit alone included, that the tree
        deleted is a REVERT;
      - the executable bit (`_mode_lost`, not on Windows): LOST when upstream set or cleared
        it, or added the file with it set, and the tree holds the published bit again."""
    published = {p: e for p, e in _blob_entries(f"v{base.version}", git_dir).items()
                 if _published(p)}
    upstream = _blob_entries(head, git_dir)
    paths = sorted(p for p in published.keys() | upstream.keys()
                   if p not in _UPSTREAM_OWNED and published.get(p) != upstream.get(p))
    where = {e[1]: p for p in paths for e in (published.get(p), upstream.get(p)) if e}
    ids = sorted(where)
    content = dict(zip(ids, leak_scan.git_blobs(ids, git_dir, [where[i] for i in ids])))
    unlisted: list[str] = []
    present = {rel for rel, _full in _entries(tree, unlisted)}
    if unlisted:
        raise leak_scan.Unreadable(f"the release tree cannot be listed at {', '.join(unlisted)}")
    lost: list[Lost] = []
    conflicts: list[Conflict] = []
    for path in paths:
        was, now = [(content[e[1]], e[0]) if e else None
                    for e in (published.get(path), upstream.get(path))]
        ours = _side(os.path.join(tree, *path.split("/"))) if path in present else None
        found = [_content(was, now, ours)]
        if found[0][0] == "KEPT" and ours is None and now is not None:
            found[0] = ("REVERT", [Place(*([_bit(s), _digest(s)] for s in (was, now, ours)))])
        if _mode_lost(was, now, ours):
            found.append(("LOST", [Place(*([_bit(s)] for s in (was, now, ours)))]))
        for kind, places in found:
            if kind == "KEPT":
                continue
            why = _behind(path, base, head, git_dir)
            if kind == "EDIT":
                conflicts.append(Conflict(path, f"{path} ({why}):\n" + _places(places),
                                          tuple(places)))
            else:
                lost.append(Lost(path, kind, f"{path} {_WHAT[kind]} ({why}):\n"
                                 + _places(places)))
    return lost, conflicts


def _content(was, now, ours) -> tuple[str, list[Place]]:
    """(verdict, places) of what the release tree holds at a path, `was` the published side,
    `now` upstream's, `ours` the tree's, each (bytes, git mode) or None: KEPT when it holds
    upstream's content (bytes, and whether it is a symlink); text on every side is merged
    word by word (`_merge`), and, where that undoes nothing, the whitespace upstream changed
    is judged (`_whitespace`); a binary or a symlink on any side is LOST when the tree holds
    the published content, REVERT when the tree deleted it, and an EDIT when it holds content
    of its own."""
    if _what(ours) == _what(now):
        return "KEPT", []
    tokens = [_text(s) for s in (was, now, ours)]
    if None not in tokens:
        kind, places = _merge(tokens[0], tokens[1], tokens[2])
        if kind in ("LOST", "REVERT"):
            return kind, places
        spacing, spaced = _whitespace(*(_spaced(s) for s in (was, now, ours)))
        if spacing in ("LOST", "REVERT"):
            return spacing, places + spaced
        return ("EDIT", places + spaced) if "EDIT" in (kind, spacing) else ("KEPT", [])
    kind = "LOST" if _what(ours) == _what(was) else "REVERT" if ours is None else "EDIT"
    return kind, [Place(*([_digest(s)] for s in (was, now, ours)))]


def _spaced(side: tuple[bytes, str] | None) -> list[str]:
    """The tokens of a text file that carry its whitespace: a mark of its presence, then each
    word with the whitespace before it, then the whitespace that ends the file, each token its
    whitespace escaped (a space as `·`), a tab, and its word; [] when absent."""
    if side is None:
        return []
    text = side[0].decode("utf-8")
    words = re.findall(r"(\s*)(\S+)", text)
    end = text[len(text.rstrip()):] if words else text
    return [_PRESENT] + [f"{_escaped(ws)}\t{w}" for ws, w in words] + [f"{_escaped(end)}\t"]


def _escaped(ws: str) -> str:
    return ws.encode("unicode_escape").decode("ascii").replace(" ", "·")


def _whitespace(base: list[str], upstream: list[str], tree: list[str]
                ) -> tuple[str, list[Place]]:
    """(verdict, places) of the whitespace upstream changed, from the merge of the tokens that
    carry it (`_spaced`): LOST when a clean region would change the tree; else, where the
    merge conflicts, each gap whose whitespace upstream changed between two words the base
    and upstream share, side by side (`_gaps`), whatever else the path holds: REVERT when
    the tree holds the published whitespace again in such a gap with the same two words
    beside it, EDIT when it holds whitespace of its own there, or changed a word beside the
    gap without holding upstream's whitespace in it; else KEPT. Whitespace beside a word
    upstream wrote is that text's own. A REVERT's places are each such gap's two words on each
    side; an EDIT's are the merge's conflicts, whole, so its digest covers every token of
    each."""
    kind, places = _merge(base, upstream, tree)
    if kind == "LOST" or not places:
        return kind, places
    sides = [[t.split("\t", 1) for t in side if t != _PRESENT] for side in (base, upstream, tree)]
    words = [[w for _s, w in side] for side in sides]
    gaps = list(_gaps(*sides, _aligned(words[1], words[0]), _aligned(words[1], words[2])))
    verdicts = {v for *_at, v in gaps}
    if "REVERT" in verdicts:
        return "REVERT", [Place(*(side[max(at - 1, 0):at + 1] for side, at in
                                  zip((base, upstream, tree), (i + 1, k + 1, j + 1))))
                          for v in ("REVERT", "EDIT") for k, i, j, w in gaps if w == v]
    return ("EDIT", places) if "EDIT" in verdicts else ("KEPT", [])


def _gaps(base: list[list[str]], upstream: list[list[str]], tree: list[list[str]],
          at_base: dict[int, int], at_tree: dict[int, int]
          ) -> Iterator[tuple[int, int, int, str]]:
    """(upstream's index, the base's, the tree's, verdict) of each gap whose whitespace
    upstream changed, each side a list of [whitespace before, word] and `at_base`/`at_tree`
    upstream's word indexes aligned to the base's and the tree's (`_aligned`): a gap is the
    whitespace before a word whose predecessor the base and upstream share, adjacent, with it
    (or, for the first word, the start of the file on both). The tree's whitespace there is
    the one before upstream's right word when the tree holds both words adjacent (REVERT when
    it is the base's, EDIT when it is neither side's); else the gap holds a word of the tree's
    own, and it is an EDIT unless the whitespace after the tree's left word or before its right
    one is upstream's."""
    def adjacent(at: dict[int, int], k: int, i: int | None) -> bool:
        return i is not None and (at.get(k - 1) == i - 1 if k else i == 0)

    for k, (ws, _word) in enumerate(upstream):
        i, j = at_base.get(k), at_tree.get(k)
        if i is None or base[i][0] == ws or not adjacent(at_base, k, i):
            continue
        if j is not None and adjacent(at_tree, k, j):
            mine = tree[j][0]
            yield k, i, j, "REVERT" if mine == base[i][0] else "EDIT" if mine != ws else "KEPT"
            continue
        left = at_tree.get(k - 1) if k else -1
        beside = [n for n in (None if left is None else left + 1, j)
                  if n is not None and n < len(tree)]
        held = any(tree[n][0] == ws for n in beside)
        yield k, i, beside[0] if beside else -1, "KEPT" if held else "EDIT"


def _aligned(a: list[str], b: list[str]) -> dict[int, int]:
    """{index in `a`: index in `b`} of the words `a` and `b` share in order, from git's
    histogram diff of one word per line; raises leak_scan.Unreadable when git fails or its
    alignment pairs words that differ or does not span both. Its time is quadratic in the
    words where `a` and `b` differ densely (tests/test_perf.py pins the bound)."""
    with tempfile.TemporaryDirectory() as tmp:
        names = [os.path.join(tmp, name) for name in ("a", "b")]
        for name, words in zip(names, (a, b)):
            with open(name, "w", encoding="utf-8", newline="\n") as f:
                f.write("".join(w + "\n" for w in words))
        got = leak_scan.git(["diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color",
                             "--histogram", "-U0", "--inter-hunk-context=0", "--indent-heuristic",
                             "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", *names],
                            tmp, apart=True)
    if got.returncode not in (0, 1):
        raise leak_scan.Unreadable(f"git diff exited {got.returncode}: {got.err.strip()}")
    pairs, i, j = {}, 0, 0
    for m in _HUNK.finditer(got.raw.decode("utf-8")):
        old, new = (int(m[n + 1] or 1) for n in (1, 3))
        at, to = (int(m[n]) - (count > 0) for n, count in ((1, old), (3, new)))
        pairs.update({i + n: j + n for n in range(at - i)})
        i, j = at + old, to + new
    pairs.update({i + n: j + n for n in range(len(a) - i)})
    if len(a) - i != len(b) - j or any(n >= len(b) or a[k] != b[n] for k, n in pairs.items()):
        raise leak_scan.Unreadable("git diff gave no alignment of the words of a whitespace place")
    return pairs


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _what(side: tuple[bytes, str] | None) -> tuple[bytes, bool] | None:
    """The content of a side: its bytes, and whether it is a symlink."""
    return None if side is None else (side[0], side[1] == "120000")


def _executable(side: tuple[bytes, str] | None) -> bool:
    return side is not None and side[1] == "100755"


def _bit(side: tuple[bytes, str] | None) -> str:
    return "absent" if side is None else "executable" if _executable(side) else "not executable"


def _mode_lost(was, now, ours) -> bool:
    """Whether the release tree holds the published executable bit again where upstream
    changed it: both upstream's and the tree's sides are files, upstream's bit differs from
    the published one (an absent published side has none), and the tree's is the published
    one. Windows records no bit."""
    files = all(s is not None and s[1] != "120000" for s in (now, ours))
    return not _WINDOWS and files and _executable(was) != _executable(now) and \
        _executable(ours) == _executable(was)


def _blob_entries(rev: str, git_dir: str) -> dict[str, tuple[str, str]]:
    """{path: (mode, blob id)} of every file and symlink of `rev`'s tree (a submodule is not
    exported); raises leak_scan.Unreadable when git cannot list it."""
    listed = _ls_tree(rev, git_dir)
    if listed is None:
        raise leak_scan.Unreadable(f"git cannot list {rev}")
    return {p: e for p, e in listed.items() if e[0] != "160000"}


_WHAT = {"LOST": "undoes an upstream change the release tree left as published",
         "REVERT": "undoes an upstream change where both changed it and the tree adds nothing"}


def _digest(side: tuple[bytes, str] | None) -> str:
    return "absent" if side is None else f"sha256 {hashlib.sha256(side[0]).hexdigest()}"


def _places(places: list[Place]) -> str:
    """The three sides' tokens at each place for a person to read (_shown), and, in full,
    upstream's tokens there that the tree does not hold."""
    out = []
    for p in places:
        out.append(f"      base: {_shown(p.base)}\n      upstream: {_shown(p.upstream)}\n"
                   f"      tree: {_shown(p.tree)}\n")
        held = set(p.tree)
        dropped = [t for t in p.upstream if t not in held and t != _PRESENT]
        if dropped:
            out.append(f"      upstream's, not the tree's: {' '.join(dropped)}\n")
    return "".join(out)


def _behind(path: str, base: Base, head: str, git_dir: str) -> str:
    """The upstream commits that changed `path` since the publish landed, or "landed with"
    the publish when none did."""
    commits = _git_read(["log", "--format=%h %s", f"{base.landed}..{head}", "--", path],
                        git_dir, f"the upstream commits that changed {path}"
                        ).out.strip().splitlines()
    return "; ".join(commits) if commits else f"landed with {base.landed[:12]}"


def conflicts_digest(conflicts: list[Conflict]) -> str:
    """Stands for exactly these conflicts: each path and every token of every side of each of
    its places, whatever the listing prints."""
    whole = sorted((c.path, [list(p) for p in c.places]) for c in conflicts)
    return hashlib.sha256(json.dumps(whole).encode()).hexdigest()[:12]


def check_upstream_sync(dest: str, upstream: str, git_dir: str = _ROOT,
                        approve: str | None = None) -> list[str]:
    """Check 3b: the release tree at `dest` loses nothing the upstream branch changed since
    the last release published there (lost_changes, from `_published_base`). A LOST or REVERT
    path is refused; the EDIT conflicts are listed, with their digest, and refused unless
    `approve` is that digest. A git that cannot read the check's input is a refusal naming
    it."""
    resolved = _git(["rev-parse", "--verify", "--quiet", f"{upstream}^{{commit}}"], git_dir)
    if resolved.returncode != 0:
        return [f"upstream ref {upstream!r} does not resolve — run `git fetch` for the publish "
                f"remote"]
    head = resolved.out.strip()
    try:
        base = _published_base(head, git_dir)
        if isinstance(base, str):
            return [base]
        lost, conflicts = lost_changes(dest, base, head, git_dir)
    except leak_scan.Unreadable as e:
        return [f"check 3b could not read its input, so it did not run: {e}"]
    problems = [p.message for p in lost]
    if conflicts and approve != conflicts_digest(conflicts):
        problems.append(
            f"{len(conflicts)} place(s) upstream changed since v{base.version} that the release "
            f"tree also changed, with words of its own; read each, then re-run with "
            f"--approve-conflicts={conflicts_digest(conflicts)}:\n"
            + "".join(f"    {c.listing}" for c in conflicts))
    return problems


_RELEASES = "docs/releases/"
# The next release's notes, collected during the cycle and renamed to v<version>.md by the
# release commit (docs/DEVELOPMENT.md, release checklist).
_NEXT_NOTES = f"{_RELEASES}next.md"


def tree_version(dest: str) -> str | None:
    """`__version__` as the ASSEMBLED tree declares it — read from the file, not from this
    checkout, because the tree being published is usually not the one you are standing in."""
    try:
        with open(os.path.join(dest, "swi3s_studio", "__init__.py"), encoding="utf-8") as f:
            return _version_in(f.read())
    except OSError:
        return None


def _version_in(text: str) -> str | None:
    """The `__version__` the text of a swi3s_studio/__init__.py declares, or None."""
    for line in text.splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip('"\'')
    return None


def notes_path_for(version: str) -> str:
    return f"{_RELEASES}v{version}.md"


def release_notes_rel(dest: str, preview: bool = False) -> str | None:
    """The notes file a build describes itself from: docs/releases/next.md for a preview of a
    tree that has one (the version there is still the last release's), else the notes of the
    tree's own version."""
    if preview and os.path.isfile(os.path.join(dest, _NEXT_NOTES)):
        return _NEXT_NOTES
    version = tree_version(dest)
    return notes_path_for(version) if version else None


def check_release_notes(dest: str, preview: bool = False) -> tuple[str | None, list[str]]:
    """(notes text, problems). The published tree must carry the notes for its OWN version.

    This is check 4: not a broken tree, but a description that disagrees with it. A file in
    the tree cannot describe work the tag does not contain, and it is reviewable in the
    release diff like any other change.

    A release tree carries no docs/releases/next.md: the release commit renames it to the
    version's notes. A preview describes itself from next.md when the tree has one.
    """
    problems: list[str] = []
    version = tree_version(dest)
    if not version:
        return None, ["cannot read __version__ from the assembled tree"]
    if release_notes_rel(dest, preview) == _NEXT_NOTES:
        with open(os.path.join(dest, _NEXT_NOTES), encoding="utf-8") as f:
            return f.read(), []
    if os.path.isfile(os.path.join(dest, _NEXT_NOTES)):
        problems.append(f"the assembled tree carries {_NEXT_NOTES}, the notes of a release not "
                        f"yet made: the release commit renames it to "
                        f"{notes_path_for(version)}. If this is a PREVIEW of an unfinished "
                        f"cycle, pass --preview")
    rel = notes_path_for(version)
    full = os.path.join(dest, rel)
    if not os.path.isfile(full):
        return None, [f"the assembled tree declares {version} but carries no {rel} — "
                      f"a release description must come from a reviewed file in the tree, "
                      f"not be written at push time (see docs/DEVELOPMENT.md)"]
    with open(full, encoding="utf-8") as f:
        text = f.read()
    title = (text.splitlines() or [""])[0]           # an empty file has an empty title
    if version not in title:
        problems.append(f"{rel} does not name {version} in its title line: {title!r}")
    if "(in development)" in text and not preview:
        problems.append(f"{rel} is still marked '(in development)' — finalise it before "
                        f"publishing. If this is "
                        f"a PREVIEW of an unfinished cycle, pass --preview, which says so in the "
                        f"branch message instead of pretending the notes are done")
    return text, problems


def branch_message(notes: str, version: str, pruned: list[str], grafted: list[str],
                   upstream: str, preview: bool = False, notes_rel: str | None = None) -> str:
    """The publish branch's commit message: a DERIVED preamble plus the notes verbatim.

    Everything the preamble states, this tool knows for a fact — what was pruned, what was
    grafted and from where. Nothing in it is retyped from the release, so the message cannot
    drift from the notes the release body also uses.
    """
    title, _, body = notes.partition("\n")
    # A PREVIEW says so first, in its own paragraph, because the one thing a reader must not
    # conclude from a branch that looks exactly like a release branch is that it is one.
    # From next.md the release has no number yet; the tree's version is the last release's.
    label = f"the release after {version}" if notes_rel == _NEXT_NOTES else version
    lead = "" if not preview else (textwrap.fill(
        f"PREVIEW of {label}, NOT A RELEASE. This cycle is unfinished: the notes below are the "
        f"work-in-progress entry, the version is not tagged, and nothing here has been through "
        f"the multi-platform release gate. Published for evaluation only — expect the final "
        f"release to differ.", width=95) + "\n\n")
    n_pruned = f"{len(pruned)} file" + ("" if len(pruned) == 1 else "s")
    n_grafted = f"{len(grafted)} file" + ("" if len(grafted) == 1 else "s")
    # A preview has no tag, so naming one as the thing this tree is not identical to would be
    # nonsense — the honest comparison is the source commit it was assembled from.
    reference = "source commit it was built from" if preview else "release tag"
    paragraphs = [
        f"This branch replaces the tree wholesale. It is the release tree minus the "
        f"maintainers' internal documentation tier ({n_pruned}) and plus the {n_grafted} this "
        f"repository owns, taken from `{upstream}` at assembly time so that a tree replacement "
        f"cannot revert work done here. Both relationships are derivable: the same tool "
        f"rebuilds this tree from one recorded source commit and re-runs the leak scan and the "
        f"full suite on the result. It is therefore not byte-identical to the {reference}.",
        f"What follows is `{notes_rel or notes_path_for(version)}` from this tree, unmodified "
        f"— the same "
        f"file the release body uses, so the two cannot disagree.",
    ]
    # Wrapped to the width the notes themselves use. An unwrapped paragraph in a commit
    # message renders as one very long line in every git UI.
    preamble = "\n\n".join(textwrap.fill(p, width=95) for p in paragraphs)
    subject = title.lstrip("# ").strip()
    if preview:
        subject += _PREVIEW_SUBJECT
    return f"{subject}\n\n{lead}{preamble}\n{body.rstrip()}\n"


# The files that ENFORCE the tier boundary necessarily contain its path: self-exclusion, not
# an allowlist for real violations. tools/leak_scan.py holds it as `_INTERNAL_TIER`, to skip
# published-only site patterns inside the maintainers' tier, which is not a LINK to a
# document; tests/test_publish_tiers.py asserts the scanner and the pruner agree on it.
_BOUNDARY_FILES = {"tests/test_publish_tiers.py", "tools/publish_tree.py", "tools/leak_scan.py",
                   "tests/escape_forms.py"}


def _entries(dest: str, unreadable: list[str] | None = None):
    """(relative POSIX path, full path) of every entry under `dest` that is not a directory:
    each file, and each symlink, including one to a directory, which is not descended into.
    A directory that cannot be listed is appended to `unreadable` (as `dir/`) when given."""
    def note(err: OSError) -> None:
        if unreadable is not None:
            unreadable.append(os.path.relpath(str(err.filename), dest).replace(os.sep, "/") + "/")

    for base, dirs, names in os.walk(dest, onerror=note):
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        for n in sorted(names + links):
            full = os.path.join(base, n)
            yield os.path.relpath(full, dest).replace(os.sep, "/"), full


def internal_tier(paths) -> frozenset[str]:
    """Every path the prune removes, among the tracked `paths`: each under docs/internal/ and
    each of _INTERNAL_FILES, with every directory above it inside the tier."""
    tier = set()
    for path in paths:
        if path.startswith(_INTERNAL) or path in _INTERNAL_FILES:
            tier.add(path)
            parent = posixpath.dirname(path)
            while (parent + "/").startswith(_INTERNAL):
                tier.add(parent)
                parent = posixpath.dirname(parent)
    return frozenset(tier)


# A run: a path-shaped piece of a line, delimited by these.
_RUN_DELIMITERS = re.compile(r"[\s\"'()<>\[\]{},|=;`]+")
_SCHEME = re.compile(r"^[A-Za-z][\w+.-]*:")
_TIER_PATH = re.compile(r"(?<![\w.-])" + re.escape(_INTERNAL.rstrip("/")) + r"(?![\w-]|\.[\w-])|"
                        + "|".join(r"(?<![\w.-])" + re.escape(f) + r"(?![\w-])"
                                   for f in _INTERNAL_FILES), re.I)
# Emphasis that may enclose a path: `*`, `~` and a `_` at a word's edge.
_EMPHASIS = re.compile(r"[*~]+|(?<!\w)_+|(?<!_)_+(?!\w)")
# Prose punctuation that may follow a path.
_TRAILING = ".:!?"
# A link's whole target, in one line: a Markdown inline link (before its `)` or title), an
# HTML attribute that names a URL, a reST hyperlink, and a document role. A bare target ends
# at a quote or `(`, where a title may start. An attribute's name starts a word or follows a
# tag's name directly, as it does in the joined line; inside a longer word it is not read.
_ATTRIBUTE_NAME = r"(?:href|src|action|data|poster)"
_LINK_TARGET = re.compile(
    r"\]\(\s*+(?:<([^<>]*)>|([^\s()<>\"']++))\s*(?=[)\"'(])|"
    r"(?:<\w+?|\b)" + _ATTRIBUTE_NAME + r"\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'<>]+))|"
    r"<([^<>]+)>`_|(?::doc:|\{doc\})`([^`<>]+)`", re.I)
# A Markdown reference definition, anywhere in a line, read apart from _LINK_TARGET so that
# neither consumes the other's target. Its label holds no bracket and no escaped `[`, so the
# attempt from one `[` ends at the next; its bare target ends at a `[`, where a link may start.
_DEFINITION = re.compile(
    r"\[(?:[^\[\]\\]|\\[^\[])*\]:\s*+(?:<([^<>]*)>|([^\s\"'(\[]++))\s*?(?=$|[\"'(\[])")


# A line that an attribute's name opens: the name, then `=` or the line's end.
_OPENS_WITH_ATTRIBUTE = re.compile(_ATTRIBUTE_NAME + r"\s*(?:=|$)", re.I)


def _joined(text: str) -> tuple[str, str, str]:
    """`text` as one line, three times: with each line break (each one str.splitlines splits
    at) and the blanks around it removed; with each such break replaced by one space; and with
    each removed except one before a line an attribute's name opens, which is replaced by one
    space, so the name starts a word where the break was. Linear in the length of `text`."""
    lines = [line.strip() for line in text.splitlines()]
    return "".join(lines), " ".join(lines), "".join(
        " " + line if _OPENS_WITH_ATTRIBUTE.match(line) else line for line in lines)


def references_internal(rel: str, text: str, tier: frozenset[str]) -> list[str]:
    """The references to the internal tier in `text`, the content of the published file
    `rel`; `tier` is every path the prune removes (internal_tier). Each line, and the file
    joined, is read in every form tools/leak_scan.py reads (`forms`), its tier components and file names in any case.
    A reference, in any syntax, is:
      1. the tier's path (docs/internal) or an internal file's name, anywhere, URLs included;
      2. a run starting with /, ./ or ../ that resolves, from the root or from `rel`'s
         directory, to the tier, below it, or to an internal file;
      3. any other run holding a separator that resolves from `rel`'s directory to the tier or
         to a path in it, or that is internal/<a path in it below docs/internal/>, wherever
         the file is; the extension may be left out, as Sphinx writes a document name.
      4. a link's whole target (Markdown, HTML, reST, a document role) that is a bare name,
         holding no separator, naming from `rel`'s directory the tier or an internal file.
    A run is delimited by blanks, quotes, ()<>[]{},|=; and a backtick; one with a scheme
    (`https:`) is not resolved, but a `file:` URL is, by its path; a run's query and fragment
    are dropped. The whole file is also read as one line, three times (_joined): with each
    line break and the blanks around it removed, with each replaced by one space, and with each
    removed but the one before an attribute's name, which is a space. A path or
    link target split over lines, in a link or in prose, is so read joined, a target that opens
    on the line after its link or has its title on the next line included. The joined line
    also holds the text around a target split so: one that starts or ends a line (a
    definition's, a reST directive's) is read joined to the text before or after it. Each form is read as written and with its emphasis (`*`, `~`, a `_` at a word's edge) removed,
    and a run or target is read as written and without the prose punctuation (.:!?) that ends
    it."""
    lowered = {t.lower() for t in tier}
    found = []
    for line in dict.fromkeys([*text.splitlines(), *_joined(text)]):
        for form in leak_scan.forms(line):
            for read in dict.fromkeys((form, _EMPHASIS.sub(" ", form))):
                hit = _TIER_PATH.search(read)
                if hit:
                    found.append(hit.group(0))
                    break
                found += [run for run in dict.fromkeys(_RUN_DELIMITERS.split(read))
                          if _run_into_tier(rel, run, lowered)]
                found += [t for p in (_LINK_TARGET, _DEFINITION) for m in p.finditer(read)
                          for t in m.groups()
                          if t and _target_into_tier(rel, t, lowered)]
    return list(dict.fromkeys(found))


def _target_into_tier(rel: str, target: str, tier: set[str]) -> bool:
    """Whether a link's whole target is a reference (references_internal): a run into the tier
    (rules 2 and 3), or a bare name, holding no separator and no scheme, naming the tier or an
    internal file (rule 4)."""
    path = _unschemed(target)
    if "/" in path:
        return _run_into_tier(rel, path, tier)
    return not _SCHEME.match(path) and _run_into_tier(rel, "./" + path, tier)


# A file URL's scheme and authority, which leave its path.
_FILE_URL = re.compile(r"^file:(?://[^/]*)?", re.I)


def _unschemed(target: str) -> str:
    """`target` stripped of blanks, and of a file URL's scheme and authority."""
    return _FILE_URL.sub("", target.strip())


def _run_into_tier(rel: str, run: str, tier: set[str]) -> bool:
    """Whether the run `run` in the file `rel` is a reference (references_internal, rules 2
    and 3), as written or without the prose punctuation that ends it; `tier` is lower case."""
    path = _unschemed(run).split("#", 1)[0].split("?", 1)[0]
    stripped = path.rstrip(_TRAILING)
    return _path_into_tier(rel, path, tier) or \
        stripped != path and _path_into_tier(rel, stripped, tier)


def _path_into_tier(rel: str, path: str, tier: set[str]) -> bool:
    """_run_into_tier for a run's path, its query and fragment dropped."""
    if not path or "/" not in path or _SCHEME.match(path):
        return False
    here = posixpath.dirname(rel)
    if path.startswith(("/", "./", "../")):
        resolved = posixpath.normpath(path.lstrip("/") if path.startswith("/")
                                      else posixpath.join(here, path)).lower()
        return resolved + "/" == _INTERNAL or resolved.startswith(_INTERNAL) or \
            resolved in {f.lower() for f in _INTERNAL_FILES}
    named = {posixpath.normpath(posixpath.join(here, path)).lower(),
             posixpath.normpath(_INTERNAL + path.lower().removeprefix("internal/"))
             if path.lower().startswith("internal/") else ""}
    return any(n and (n in tier or any(t.startswith(n + ".") for t in tier)) for n in named)


# The largest file check 2 reads, in bytes: at least four times the largest file tracked
# (test_check_2_refuses_a_file_over_its_size_limit).
CHECK_2_LIMIT = 4 << 20


def check_dangling(dest: str, tier: frozenset[str],
                   unreadable: list[str] | None = None) -> list[str]:
    """Check 2: the entries under `dest` that reference the internal tier `tier` (see
    references_internal), sorted. Every file is read, whatever its extension, in every reading
    tools/leak_scan.py makes of it (text_views); a symlink by its target path, which is also a
    reference when it resolves from the link's directory into the tier. _BOUNDARY_FILES
    are exempt. A file or directory that cannot be read has not been checked: it is appended
    to `unreadable` when given, and so is a file over CHECK_2_LIMIT bytes, named with its size
    and the limit, and a container with a member that decodes to more than CHECK_2_LIMIT bytes
    or cannot be read, named with the reason (leak_scan.NotScanned)."""
    dangling = []
    for rel, full in _entries(dest, unreadable):
        if rel in _BOUNDARY_FILES:
            continue
        if os.path.islink(full):
            target = os.readlink(full)
            texts = [target]
            if _run_into_tier(rel, target if target.startswith(("/", "./", "../"))
                              else "./" + target, {t.lower() for t in tier}):
                dangling.append(rel)
                continue
        else:
            try:
                with open(full, "rb") as f:
                    raw, size = f.read(CHECK_2_LIMIT + 1), os.fstat(f.fileno()).st_size
                if len(raw) > CHECK_2_LIMIT:
                    if unreadable is not None:
                        unreadable.append(f"{rel} ({max(size, len(raw))} bytes, over the "
                                          f"{CHECK_2_LIMIT}-byte limit)")
                    continue
                texts = [v.text for v in leak_scan.text_views(raw, limit=CHECK_2_LIMIT)]
            except OSError:
                if unreadable is not None:
                    unreadable.append(rel)
                continue
            except leak_scan.NotScanned as e:
                if unreadable is not None:
                    unreadable.append(f"{rel} ({e})")
                continue
        if any(references_internal(rel, text, tier) for text in texts):
            dangling.append(rel)
    return sorted(dangling)


_SCAN_COUNTS = re.compile(r"\((\d+) structural, (\d+) site-specific\)")
_SCAN_FILES = re.compile(r"^leak scan — [^\n]*?: (\d+) files", re.M)


def _file_count(dest: str) -> int:
    """Entries the assembled tree ships: files and symlinks, as _entries lists them."""
    return sum(1 for _ in _entries(dest))


def check_leak_scan(dest: str) -> list[str]:
    """Check 5: this checkout's tools/leak_scan.py on the assembled tree (`--tree=dest`),
    WITH site-specific patterns, so a tree from an older commit is scanned with the current
    patterns, and with this checkout's absolute path among them. Returns the problems. The
    scan's header lines are always printed.

    The structural patterns alone cover addresses, home paths and keys; the host, repository
    and third-party names a publish must not carry are only in $SWI3S_LEAK_PATTERNS, so a
    scan that ran none of them is a failure here, not a pass. So is a scan that read fewer
    files than the assembled tree holds: every file in it ships."""
    scan = proctree.run([sys.executable, os.path.join(_ROOT, "tools", "leak_scan.py"),
                         f"--tree={dest}"], cwd=_ROOT, capture=True,
                        env=dict(os.environ, PYTHONUTF8="1"))
    lines = scan.out.splitlines()
    header = lines[:next((i for i, ln in enumerate(lines) if not ln.strip()), len(lines))]
    print(textwrap.indent("\n".join(header), "    "))
    problems = []
    if scan.returncode != 0:
        problems.append("leak scan failed on the assembled tree")
        print(scan.out[-2000:])
        if scan.err.strip():
            print(scan.err.strip()[-500:])
    counts = _SCAN_COUNTS.search(scan.out)
    if counts is None:
        problems.append("the leak scan's header names no pattern counts, so what it covered "
                        "is unknown")
    elif int(counts.group(2)) == 0:
        problems.append("the leak scan ran no site-specific patterns: set "
                        "$SWI3S_LEAK_PATTERNS to the pattern file, or host, repository and "
                        "third-party names in the tree are not checked")
    scanned, present = _SCAN_FILES.search(scan.out), _file_count(dest)
    if scanned is None:
        problems.append("the leak scan's header names no file count, so what it read is "
                        "unknown")
    elif int(scanned.group(1)) != present:
        problems.append(f"the leak scan read {scanned.group(1)} of the {present} files in the "
                        f"assembled tree; every file in it ships")
    return problems


def check_names(dest: str, upstream: str, approve: str | None) -> list[str]:
    """Check 5b: tools/name_review.py on the assembled tree against `upstream`, with the
    `approve` digest when given. Prints the review; returns the problems. Names new since the
    published tree wait for a person: the digest the review prints approves exactly that list,
    and an agent preparing a publish asks the maintainer for it."""
    print(f"  name review against {upstream} ...")
    review = proctree.run(
        [sys.executable, os.path.join(_ROOT, "tools", "name_review.py"), f"--tree={dest}",
         f"--baseline={upstream}"] + ([f"--approve-names={approve}"] if approve else []),
        cwd=_ROOT, capture=True, env=dict(os.environ, PYTHONUTF8="1"))
    print(textwrap.indent(review.out.rstrip(), "    "))
    if review.returncode == 1:
        return [f"names new since {upstream} await a person's approval: read the list above, "
                f"then re-run with the --approve-names it prints"]
    if review.returncode != 0:
        return [f"name review could not run: {review.err.strip()[-300:]}"]
    return []


def uncommitted_changes() -> list[str] | None:
    """`git status --porcelain` lines for tracked files that differ from HEAD; None when git
    cannot tell."""
    out = _git(["status", "--porcelain", "--untracked-files=no"], _ROOT)
    if out.returncode != 0:
        return None
    return [ln for ln in out.out.splitlines() if ln.strip()]


def _load_build_overrides() -> tuple[str, ...]:
    """BUILD_OVERRIDES from tools/build_overrides.py, loaded by path (tools/ is not a package)."""
    spec = importlib.util.spec_from_file_location(
        "_build_overrides", os.path.join(_ROOT, "tools", "build_overrides.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.BUILD_OVERRIDES


# Variables of native/build_local.sh that move its output or replace its optimisation flags.
# The publish build removes them, so the core lands beside its sources, built as released.
_BUILD_OVERRIDES = _load_build_overrides()


def build_core(dest: str, work: str) -> tuple[str | None, str | None]:
    """(directory holding swi3score compiled from `dest`'s own native/, problem or None).

    The sources are copied to `work`/src and built there, so nothing is written into the
    assembled tree: native/build_local.sh writes the module beside its native/ directory,
    and the scikit-build-core build directory is relative to native/. POSIX runs
    build_local.sh with $PYTHON set to this interpreter and `_BUILD_OVERRIDES` removed from
    its environment; Windows pip-installs the copy into `work`/lib. The module lands in
    `work`/lib either way."""
    src = os.path.join(dest, "native")
    if not os.path.isdir(src):
        return None, "the assembled tree has no native/ to build the core from"
    copy = os.path.join(work, "src", "native")
    lib = os.path.join(work, "lib")
    shutil.copytree(src, copy, symlinks=True)
    os.makedirs(lib, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in _BUILD_OVERRIDES}
    env.update(PYTHON=sys.executable, PYTHONUTF8="1")
    if _WINDOWS:
        cmd = [sys.executable, "-m", "pip", "install", "--no-deps", "--target", lib, copy]
    else:
        cmd = ["bash", os.path.join(copy, "build_local.sh")]
    build = proctree.run(cmd, cwd=work, env=env, capture=True)
    if build.returncode != 0:
        tail = (build.err or build.out).strip().splitlines()[-3:]
        return None, (f"the native core did not build from the assembled tree's native/ "
                      f"(exit {build.returncode}): {' | '.join(tail) or '?'}")
    for built in (glob.glob(os.path.join(work, "src", "swi3score*.so"))
                  + glob.glob(os.path.join(work, "src", "swi3score*.pyd"))):
        shutil.move(built, lib)
    if not (glob.glob(os.path.join(lib, "swi3score*.so"))
            or glob.glob(os.path.join(lib, "swi3score*.pyd"))):
        return None, "the native core build reported success but produced no swi3score module"
    return lib, None


def _object_format(git_dir: str | None = None) -> str | None:
    """The hash the repository at `git_dir` names its objects by: sha1 or sha256 (sha1 for a
    git that does not know the option); None when git refuses."""
    shown = _git(["rev-parse", "--show-object-format"], git_dir or _ROOT)
    if shown.returncode != 0:
        return None
    return shown.out.strip() if shown.out.strip() in ("sha1", "sha256") else "sha1"


def _blob_id(data: bytes, algorithm: str = "sha1") -> str:
    """The id git gives a blob holding `data` in a repository of object format `algorithm`."""
    return hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest()


def _ls_tree(ref: str, git_dir: str | None = None,
             paths: list[str] | None = None) -> dict[str, tuple[str, str]] | None:
    """{path: (mode, blob id)} of every entry of `ref`'s tree, or of `paths` only when
    given, each path from the repository's root whatever the directory git runs in; None
    when `ref` does not resolve."""
    listing = _git(["ls-tree", "-r", "-z", "--full-tree", ref, "--", *(paths or [])],
                   git_dir or _ROOT)
    if listing.returncode != 0:
        return None
    out: dict[str, tuple[str, str]] = {}
    for entry in listing.raw.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        mode, _kind, blob = meta.decode().split()
        out[path.decode("utf-8")] = (mode, blob)
    return out


def _file_mode(full: str) -> str:
    """The mode git records for the entry at `full`: 120000 for a symlink, 100755 for a file
    its owner can execute, 100644 otherwise."""
    if os.path.islink(full):
        return "120000"
    return "100755" if os.stat(full).st_mode & stat.S_IXUSR else "100644"


def check_published(dest: str, ref: str, git_dir: str | None = None,
                    modes: dict[str, str] | None = None) -> list[str]:
    """Check 7: `ref`'s tree, the branch as pushed, is the assembled tree at `dest`. Returns
    one problem per path missing from either side, holding different bytes (a symlink is
    compared by its target, as git stores it), or carrying a different mode. `modes` gives
    the git mode of each assembled path it names; any other path takes its mode from the
    file (_file_mode). An assembled file or directory that cannot be read is a problem of
    its own, and the paths under it are not reported missing."""
    pushed = _ls_tree(ref, git_dir)
    if pushed is None:
        return [f"{ref!r} does not resolve — fetch the publish remote first"]
    algorithm = _object_format(git_dir)
    if algorithm is None:
        return [f"git cannot tell how {ref!r} names its objects, so no file can be compared"]
    built: dict[str, tuple[str, str]] = {}
    unreadable: list[str] = []
    for rel, full in _entries(dest, unreadable):
        try:
            if os.path.islink(full):
                data = os.readlink(full).encode("utf-8")
            else:
                with open(full, "rb") as f:
                    data = f.read()
            mode = (modes or {}).get(rel) or _file_mode(full)
        except OSError:
            unreadable.append(rel)
            continue
        built[rel] = (mode, _blob_id(data, algorithm))

    def unread(rel: str) -> bool:
        return any(rel == u or (u.endswith("/") and rel.startswith(u)) for u in unreadable)

    both = sorted(pushed.keys() & built.keys())
    problems = [f"{rel}: could not be read in the assembled tree" for rel in sorted(unreadable)]
    problems += [f"{rel}: in {ref} but not in the assembled tree"
                 for rel in sorted(pushed.keys() - built.keys()) if not unread(rel)]
    problems += [f"{rel}: in the assembled tree but not in {ref}"
                 for rel in sorted(built.keys() - pushed.keys())]
    problems += [f"{rel}: {ref} holds different bytes from the assembled tree"
                 for rel in both if pushed[rel][1] != built[rel][1]]
    problems += [f"{rel}: {ref} has mode {pushed[rel][0]}, the assembled tree "
                 f"{built[rel][0]}" for rel in both if pushed[rel][0] != built[rel][0]]
    return problems


def assembled_modes(rev: str | None, upstream: str, grafted: list[str],
                    git_dir: str | None = None) -> dict[str, str]:
    """{path: git mode} of the tree _assemble builds: each path as `rev` records it, and
    each grafted path as `upstream` records it."""
    listed = [_ls_tree(rev or "HEAD", git_dir)] + ([_ls_tree(upstream, git_dir, grafted)]
                                                    if grafted else [])
    if None in listed:
        raise SystemExit(f"publish_tree: git cannot list {rev or 'HEAD'} or {upstream}, so "
                         f"the modes git records are unknown")
    return {rel: mode for tree in listed for rel, (mode, _blob) in (tree or {}).items()}


# Options that take a value, written --name=<value>. One given bare is refused, so a value
# written after a space is not read as the commit to build.
_VALUE_OPTIONS = ("--upstream", "--message-out", "--approve-names", "--approve-conflicts",
                  "--check-published")
# Options that take no value. An option in neither tuple is refused.
_FLAGS = ("--keep", "--preview")
# At most this many differences of check 7 are listed; the rest are counted.
_MAX_LISTED = 20


def _usage_problems(argv: list[str]) -> list[str]:
    """What is wrong with the command line `argv` (without the program name)."""
    problems = []
    for a in argv:
        if not a.startswith("-"):
            continue
        name, eq, value = a.partition("=")
        if name in _VALUE_OPTIONS:
            if not (eq and value):
                problems.append(f"{name} takes a value: write {name}=<value>")
        elif name in _FLAGS:
            if eq:
                problems.append(f"{name} takes no value")
        else:
            problems.append(f"unknown option {name}: the options are "
                            f"{', '.join(_FLAGS + _VALUE_OPTIONS)}")
    names = [a.partition("=")[0] for a in argv if a.startswith("-")]
    for name in _VALUE_OPTIONS:
        if names.count(name) > 1:
            problems.append(f"{name} given more than once: name it once")
    positional = [a for a in argv if not a.startswith("-")]
    if len(positional) > 1:
        problems.append(f"one commit to build, at most; got {' '.join(positional)}")
    given = {a.partition("=")[0] for a in argv if a.startswith("-")}
    if "--check-published" in given:
        unread = sorted(given & {"--message-out", "--approve-names", "--approve-conflicts",
                                 "--preview"})
        if unread:
            problems.append(f"--check-published runs check 7 alone, which reads no "
                            f"{', '.join(unread)}")
    return problems


def _assemble(rev: str | None, upstream: str, dest: str
              ) -> tuple[list[str], list[str], list[str], frozenset[str]]:
    """Build the published tree from `rev` into `dest`: export and prune (_build), then
    graft the upstream-owned files from `upstream`. Prints each step. Returns (pruned,
    grafted, the graft's problems, the internal tier)."""
    print(f"building published tree from {rev or 'HEAD'} -> {dest}")
    changes = uncommitted_changes() if rev is None else []
    if changes is None:
        print("  WARNING: git cannot tell whether the working tree has uncommitted changes; "
              "any are NOT in this tree, which is built from HEAD")
    elif changes:
        print("  WARNING: the working tree has uncommitted changes to tracked files; they are "
              "NOT in this tree, which is built from HEAD")
    pruned, tier = _build(rev, dest)
    print(f"  pruned {len(pruned)} internal file(s)")
    grafted, problems = _graft_upstream(upstream, dest)
    print(f"  grafted {len(grafted)} upstream-owned file(s) from {upstream}")
    return pruned, grafted, problems, tier


def run_check_published(rev: str | None, ref: str, upstream: str, keep: bool = False) -> int:
    """Check 7 alone: build the tree from `rev` (_assemble), compare it with `ref`, modes as
    git records them (assembled_modes), print the result, and return 0 when they are
    identical, 1 otherwise. A graft that fails is a failure, since the tree it compares is
    then incomplete. `keep` leaves the built tree on disk."""
    dest = tempfile.mkdtemp(prefix="swi3s-publish-")
    try:
        _pruned, grafted, failures, _tier = _assemble(rev, upstream, dest)
        diffs = check_published(dest, ref,
                                modes=assembled_modes(rev, upstream, grafted))
        print(f"  {ref} against the assembled tree: "
              f"{'identical' if not diffs else f'{len(diffs)} difference(s)'}")
        failures += [f"{ref} is not the assembled tree: {d}" for d in diffs[:_MAX_LISTED]]
        if len(diffs) > _MAX_LISTED:
            failures.append(f"... and {len(diffs) - _MAX_LISTED} more difference(s)")
    finally:
        if keep:
            print(f"  tree kept at {dest}")
        else:
            shutil.rmtree(dest, ignore_errors=True)
    print("\n=== check-published summary ===")
    if failures:
        print(f"  FAIL ({len(failures)}):")
        for f in failures:
            print(f"    - {f}")
        return 1
    print(f"  PASS — {ref} is the assembled tree")
    return 0


def _tolerant_output() -> None:
    """Make stdout and stderr write a character their encoding cannot hold as a '?' rather
    than raise: the tool echoes test and tool output, and a Windows console or redirected log
    is often cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    """The tool on the command line `argv` (without the program name; sys.argv's when None);
    its exit status."""
    argv = sys.argv[1:] if argv is None else argv
    usage = _usage_problems(argv)
    if usage:
        for line in usage:
            print(f"publish_tree: {line}", file=sys.stderr)
        return 2
    _tolerant_output()
    args = [a for a in argv if not a.startswith("-")]
    rev = args[0] if args else None
    if rev is not None and _git(["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
                                _ROOT).returncode != 0:
        print(f"publish_tree: {rev!r} is not a commit in this repository", file=sys.stderr)
        return 2

    def value(name: str) -> str | None:
        return next((a.split("=", 1)[1] for a in argv if a.startswith(f"{name}=")), None)

    keep = "--keep" in argv
    message_out = value("--message-out")
    preview = "--preview" in argv
    upstream = value("--upstream") or "public/main"
    published = value("--check-published")
    if published:
        return run_check_published(rev, published, upstream, keep=keep)
    # Both working directories are removed whatever ends the checks (`dest` is kept with
    # --keep), an exception or a SystemExit from a helper included.
    dest = tempfile.mkdtemp(prefix="swi3s-publish-")
    work = tempfile.mkdtemp(prefix="swi3s-native-core-")
    try:
        failures = _check_assembled(rev, upstream, dest, work, preview, message_out,
                                    value("--approve-names"), value("--approve-conflicts"))
        print("\n=== publish-tree summary ===")
        if failures:
            print(f"  FAIL ({len(failures)}):")
            for failure in failures:
                print(f"    - {failure}")
        else:
            print("  PASS — the assembled tree is complete, self-contained, and clean")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if keep:
            print(f"\n  tree kept at {dest}")
        else:
            shutil.rmtree(dest, ignore_errors=True)
    return 1 if failures else 0


# Seconds the suite on the assembled tree may take before it is a named failure.
_SUITE_TIMEOUT = 7200


# Variables that make a child colour its output; the suite's FAILED lines are matched as text.
_COLOUR_FORCING = ("FORCE_COLOR", "MYPY_FORCE_COLOR", "CLICOLOR_FORCE")


def run_assembled_suite(dest: str, env: dict[str, str],
                        timeout: float = _SUITE_TIMEOUT) -> list[str]:
    """Run the test suite in `dest` with `env`; the failures, empty when it passes. The summary
    line is printed. A failing run prints each FAILED and ERROR line pytest reports (or the
    end of its output when it reports none), so the tests and the file they need are named;
    a run past `timeout` seconds is a failure, and so is an exit 0 without pytest's summary
    line (`outcome.pytest_reported`)."""
    cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", "--color=no", "-rfE",
           "-m", "not perf"]
    suite = proctree.run(cmd, cwd=dest, env=env, timeout=timeout, capture=True)
    if suite.timed_out:
        return [f"test suite did not finish within {timeout:g} s on the assembled tree"]
    lines = [ln for ln in suite.out.strip().splitlines() if ln]
    print(f"    {lines[-1] if lines else '(no output)'}")
    reported = outcome.pytest_reported(suite)
    if suite.returncode == 0 and reported:
        return []
    named = [ln for ln in lines if ln.startswith(("FAILED ", "ERROR "))]
    shown = named or (lines + suite.err.strip().splitlines())[-40:]
    print(textwrap.indent("\n".join(shown), "    "))
    if suite.returncode == 0:
        return ["test suite exited 0 on the assembled tree without reporting its tests"]
    return ["test suite FAILED on the assembled tree — something load-bearing was pruned, "
            "or a test reads a pruned file"]


def _check_assembled(rev: str | None, upstream: str, dest: str, work: str, preview: bool,
                     message_out: str | None, approve: str | None = None,
                     approve_conflicts: str | None = None) -> list[str]:
    """Assemble the tree from `rev` into `dest` and run checks 1 to 6 on it, compiling the
    native core in `work`; the failures, in order. `approve` is the --approve-names digest,
    `approve_conflicts` the --approve-conflicts one."""
    failures: list[str] = []

    # The tree that ships: grafted BEFORE the scan and the suite so both see it.
    pruned, grafted, problems, tier = _assemble(rev, upstream, dest)

    # 1. the prune happened
    if os.path.isdir(os.path.join(dest, _INTERNAL.rstrip("/"))):
        failures.append("internal tier still present after pruning")
    for rel in _INTERNAL_FILES:
        if os.path.exists(os.path.join(dest, rel)):
            failures.append(f"{rel} still present after pruning")
    if not pruned:
        failures.append("nothing was pruned — is docs/internal/ populated?")

    # 2. no dangling references to the pruned tier, in this tree's own files
    unreadable: list[str] = []
    dangling = [rel for rel in check_dangling(dest, tier, unreadable) if rel not in grafted]
    if unreadable:
        failures.append(f"could not read, so not checked for references to {_INTERNAL}: "
                        f"{', '.join(sorted(unreadable))}")
    if dangling:
        failures.append(f"dangling references to {_INTERNAL} or {', '.join(_INTERNAL_FILES)} in: "
                        f"{', '.join(dangling)}")

    # 3. the upstream-owned layer is complete and unshadowed
    failures += problems

    # 3b. the release tree loses nothing upstream changed since the last release published there.
    # The check reads the local upstream ref and does not fetch: it says which commit it was, so
    # a ref older than the remote's branch shows.
    sync_problems = check_upstream_sync(dest, upstream, approve=approve_conflicts)
    at = _git(["log", "-1", "--format=%h, committed %cs", upstream], _ROOT).out
    print(f"  check 3b: against {upstream} at {at.strip() or 'an unknown commit'} (as last "
          f"fetched); {'OK' if not sync_problems else f'{len(sync_problems)} problem(s)'}")
    failures += sync_problems

    # 4. the tree carries the release notes for its OWN version, and the branch message is
    # DERIVED from them rather than written at push time.
    notes, note_problems = check_release_notes(dest, preview=preview)
    failures += note_problems
    version = tree_version(dest)
    notes_rel = release_notes_rel(dest, preview)
    if notes and version:
        kind = "PREVIEW" if preview else "release"
        print(f"  {kind} notes: {notes_rel} ({len(notes.splitlines())} lines)")
        if preview and "(in development)" in notes:
            print("  note: the notes are still marked '(in development)' — allowed for a "
                  "preview, and the branch message says so")
        if message_out:
            try:
                with open(message_out, "w", encoding="utf-8") as f:
                    f.write(branch_message(notes, version, pruned, grafted, upstream,
                                           preview=preview, notes_rel=notes_rel))
                print(f"  branch message written to {message_out}")
            except OSError as e:
                failures.append(f"--message-out={message_out}: the branch message could not be "
                                f"written ({e.strerror or e})")
    elif message_out:
        failures.append(f"--message-out={message_out} was asked for but the notes are missing")

    # 5. leak scan on what actually ships
    print("  leak scan on the assembled tree ...")
    failures += check_leak_scan(dest)

    # 5b. names new since the published tree, read and approved by a person: the leak scan
    # refuses only what someone listed
    failures += check_names(dest, upstream, approve)

    # 6. the suite passes on what actually ships — the check a manifest cannot give you
    env = {k: v for k, v in os.environ.items() if k not in _COLOUR_FORCING}
    env.update(PYTHONPATH=".", QT_QPA_PLATFORM="offscreen", PYQTGRAPH_QT_LIB="PySide6",
               PYTHONUTF8="1")

    # The assembled tree has NO built native core: the module is gitignored, so the export
    # cannot carry it. It is compiled here from the assembled tree's own native/, outside
    # `dest` (any path inside it is walked by test_every_tracked_path_is_classified), put on
    # PYTHONPATH, and ASSERTED to be the module the suite imports.
    print("  native core from the assembled tree's native/ ...")
    corelib, problem = build_core(dest, work)
    if problem:
        failures.append(f"{problem} — the suite below does not test this tree's native "
                        f"code")
    else:
        assert corelib is not None
        env["PYTHONPATH"] = os.pathsep.join([".", corelib])
        probe = proctree.run(
            [sys.executable, "-c",
             "import swi3score, swi3s_studio.session as s;"
             "print(swi3score.score_abi, s._REQUIRED_SCORE_ABI, swi3score.__file__, "
             "sep='\\n')"],
            cwd=dest, env=env, capture=True)
        if probe.returncode != 0:
            failures.append(f"native core will not import on the assembled tree: "
                            f"{(probe.err.strip().splitlines() or ['?'])[-1]}")
        else:
            abi, want, path = probe.out.strip().splitlines()[-3:]
            # Must be the module just built, NOT a stray site-packages build.
            if not os.path.realpath(path).startswith(os.path.realpath(corelib) + os.sep):
                failures.append(f"the suite would import swi3score from {path}, not the "
                                f"core built from the assembled tree")
            elif abi != want:
                failures.append(f"score_abi {abi} != session.py's required {want} in the "
                                f"assembled tree")
            else:
                print(f"    native core score_abi={abi}, compiled from the assembled tree's "
                      f"native/")

    print("  test suite on the assembled tree (this is the slow one) ...")
    failures += run_assembled_suite(dest, env)
    return failures


def _main(argv: list[str]) -> int:
    """main, run as the tool: a SystemExit carrying a message, a read the tool needs that git
    refuses, prints it and exits 2 (could not run)."""
    try:
        return main(argv)
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        print(e.code, file=sys.stderr)
        return 2


if __name__ == "__main__":
    outcome.tool_main(_main)
