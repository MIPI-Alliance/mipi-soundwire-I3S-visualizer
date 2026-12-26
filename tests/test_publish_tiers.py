"""Three tiers of content, and the rules that keep them apart.

  T0  dev_docs/       local only, gitignored — session notes, transcripts, probe scripts
  T1  docs/internal/  engineering artefacts the maintainers need, not users
  T2  everything else what a user or an outside contributor needs

Only T2 is published. The prune is a PATH ("drop docs/internal/"), not a list of files.

Two rules, both DEFAULT-DENY:

  * nothing published may REFERENCE something unpublished, so pruning leaves no dangling
    links in shipping code and docs.
  * every tracked path must be CLASSIFIED, so a new top-level file forces a decision instead
    of defaulting to published.
"""
import functools
import gzip
import os
import re
import subprocess

import escape_forms
import pytest
from conftest import symlink_or_skip

pytestmark = pytest.mark.platform

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_INTERNAL = "docs/internal/"
# Maintainers'-tier files outside docs/internal/ (see tools/publish_tree.py): pruned too.
_INTERNAL_FILES = ("CLAUDE.md",)

# Top-level paths that are PUBLISHED. A new entry here is a conscious decision to publish.
_PUBLIC_ROOTS = (
    "README.md", "LICENSE.md", "GOVERNANCE.md", "CONTRIBUTING.md", "CODEOWNERS", ".gitignore",
    ".github/",
    ".mipi/",                                # upstream-owned; present only once published
    "pyproject.toml", "requirements.txt", "requirements-dev.txt", "run.sh", "run.ps1",
    "swi3s-studio.spec",
    "swi3s_studio/", "native/", "tests/", "tools/", "data/", "visualizer_examples/",
    "docs/",                                 # docs/internal/ is carved out below
)

# Files the UPSTREAM project owns, declared in tools/publish_tree.py and grafted in at
# publish time. They must be ABSENT here and PRESENT once published — see the test below.
def _upstream_owned() -> tuple[str, ...]:
    """Read the list from the publish tool, imported by path, so there is one definition."""
    import importlib.util
    path = os.path.join(_ROOT, "tools", "publish_tree.py")
    spec = importlib.util.spec_from_file_location("publish_tree", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._UPSTREAM_OWNED


_UPSTREAM_OWNED = _upstream_owned()


# Files that must NAME the tier boundary to do their job, excluded from the reference check:
# this test, the tool that prunes the tier, and the leak scanner (which exempts the internal
# tier from published-only patterns).
_SELF = {"tests/test_publish_tiers.py", "tools/publish_tree.py", "tools/leak_scan.py",
         "tests/escape_forms.py"}

# The three patterns .gitignore uses for the compiled core, so the walk in _files() agrees
# with the git listing about what is a build product rather than a tracked path.
_BUILD_PRODUCT = re.compile(r"^swi3score.*\.(so|pyd|dylib)$")


def _files(root: str = _ROOT) -> list[str]:
    """Tracked paths in a source tree; a filesystem walk in a tree without .git (a published
    tree). The listing is NUL-separated, so a non-ASCII name arrives as written rather than
    C-quoted."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True)
    if out.returncode == 0 and out.stdout.strip(b"\0"):
        return [os.fsdecode(p) for p in out.stdout.split(b"\0") if p]
    skip = {".git", "__pycache__", ".venv", "build", "dist", ".mypy_cache", ".ruff_cache",
            ".pytest_cache", "scratch", "node_modules", "dev_docs"}
    found = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip]
        # Skip what git never lists: macOS AppleDouble sidecars, and the built native core
        # (matched by the .gitignore patterns, not the bare suffix, so a committed binary
        # still has to be classified).
        names = [n for n in names
                 if not n.startswith('._') and not _BUILD_PRODUCT.match(n)]
        # POSIX separators: every rule below matches a "docs/…" style prefix.
        found += [os.path.relpath(os.path.join(base, n), root).replace(os.sep, "/")
                  for n in names]
    return sorted(found)


def _is_published_tree() -> bool:
    """A published tree is one the internal tier has been pruned from. Keyed on that rather
    than on the presence of .git, because the public repository IS a git repository."""
    return not os.path.isdir(os.path.join(_ROOT, "docs", "internal"))


def _read(rel: str) -> str:
    with open(os.path.join(_ROOT, rel), encoding="utf-8", errors="replace") as f:
        return f.read()


@functools.lru_cache(maxsize=None)
def _load(name: str, rel: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _decoded(rel: str) -> str:
    """A file's text in every reading tools/leak_scan.py makes of it (text_views), one after
    another."""
    with open(os.path.join(_ROOT, rel), "rb") as f:
        views = _load("_tiers_leak_scan", "tools/leak_scan.py").text_views(f.read())
    return "\n".join(v.text for v in views)


def test_nothing_published_references_something_internal():
    """No public file references the internal tier (publish_tree.references_internal, the
    function check 2 runs, over every reading of the file): the reference would be dead once
    the tree is published. Every file is read, whatever its extension; a symlink is checked by
    its target."""
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    files = _files()
    tier = pt.internal_tier(files)
    assert not [t for t in tier if any(c.isspace() for c in t)], "a pruned name holds a blank"
    offenders = []
    for rel in files:
        if rel.startswith(_INTERNAL) or rel in _SELF or rel in _INTERNAL_FILES:
            continue
        full = os.path.join(_ROOT, rel)
        if os.path.islink(full):
            target = os.readlink(full)
            offenders += [f"{rel} -> {target}"] if pt.references_internal(rel, target, tier) \
                else []
            continue
        if not os.path.isfile(full):
            continue
        offenders += [f"{rel}: {ref}" for ref in pt.references_internal(rel, _decoded(rel), tier)]
    assert not offenders, (
        "published files reference docs/internal/, which will not exist in the published "
        "tree:\n  " + "\n  ".join(offenders)
        + "\n\nEither describe the content inline, or move the doc back out of "
          "docs/internal/ if a public reader genuinely needs it.")


def test_every_tracked_path_is_classified():
    """Default-deny: an unclassified path fails rather than silently shipping."""
    unclassified = [p for p in _files() if p not in _INTERNAL_FILES
                    and not any(p == r or p.startswith(r) for r in _PUBLIC_ROOTS)]
    assert not unclassified, (
        "tracked path(s) belong to no declared tier:\n  " + "\n  ".join(unclassified)
        + "\n\nAdd to _PUBLIC_ROOTS to publish it, or put it under docs/internal/ to keep it "
          "in-house. Do not leave it unclassified — that is how a tree bloats by default.")


# Document formats the application neither reads nor ships: analysis and review write-ups,
# typeset papers and notebooks belong in the maintainer's notes, not in the tree
# (docs/DEVELOPMENT.md, "What the repository holds").
_DOCUMENT_SUFFIXES = (".pdf", ".tex", ".doc", ".docx", ".ppt", ".pptx", ".key", ".pages",
                      ".numbers", ".xls", ".xlsx", ".xlsm", ".odt", ".rtf", ".ipynb")


def test_the_tree_holds_no_analysis_documents():
    """Push only the files the application needs: no tracked document formats."""
    documents = [p for p in _files() if p.lower().endswith(_DOCUMENT_SUFFIXES)]
    assert not documents, (
        "tracked document(s) the application does not need:\n  " + "\n  ".join(documents)
        + "\n\nKeep analysis and review documents in the maintainer's notes; a tracked file "
          "states the result or names the code that computes it.")


def test_the_split_is_intact():
    """Asserts in BOTH contexts rather than skipping in one.

    Source tree: the internal tier is populated and the user-facing docs are public.
    Published tree: the internal tier is GONE and the user-facing docs are still there."""
    files = _files()
    internal = [p for p in files if p.startswith(_INTERNAL)]
    public_docs = [p for p in files
                   if p.startswith("docs/") and not p.startswith(_INTERNAL)]
    if _is_published_tree():
        assert not internal, f"published tree still carries the internal tier: {internal}"
        assert not [f for f in _INTERNAL_FILES if f in files], \
            f"published tree still carries {_INTERNAL_FILES}"
    else:
        assert internal, "docs/internal/ is empty — the tier exists for a reason"
    for needed in ("docs/USER_GUIDE.md", "docs/architecture.md", "docs/DEVELOPMENT.md"):
        assert needed in public_docs, f"{needed} must be present — users and contributors read it"


def test_dev_docs_never_reaches_a_tree():
    """T0 is local-only in both contexts: gitignored in the source tree, absent from a
    published one."""
    assert "dev_docs/" in _read(".gitignore"), "dev_docs/ must be gitignored"
    assert not [p for p in _files() if p.startswith("dev_docs/")], \
        "dev_docs/ is present in the tree — it is local-only by definition"


def test_the_governance_files_upstream_owns_are_actually_declared():
    """The governance paths whose content the upstream project decides are declared in
    `_UPSTREAM_OWNED`, named independently here so a path deleted from the tool still fails.

    GOVERNANCE.md, CONTRIBUTING.md, LICENSE.md and the CLA files are not in the list: they
    are identical in both trees.
    """
    for path in ("CODEOWNERS", ".mipi/project.yml",
                 ".github/workflows/config-check.yml"):
        assert path in _UPSTREAM_OWNED, (
            f"{path} is owned by the upstream project but is not declared in "
            f"tools/publish_tree.py::_UPSTREAM_OWNED. Publishing would either "
            f"overwrite their copy with ours or drop it entirely.")


def test_upstream_owned_files_are_absent_here_and_present_once_published():
    """Upstream-owned files are absent from this tree and present in a published one.

    Publishing REPLACES the tree on a repository with its own history; the publish tool
    grafts these files in from upstream, and a copy carried here would overwrite theirs.
    Asserted in both contexts."""
    files = set(_files())
    if _is_published_tree():
        missing = [p for p in _UPSTREAM_OWNED if p not in files]
        assert not missing, (
            f"published tree is missing upstream-owned file(s): {missing}\n"
            "Build it with tools/publish_tree.py, which grafts them in — do not hand-assemble.")
    else:
        ours = [p for p in _UPSTREAM_OWNED if p in files]
        assert not ours, (
            f"this tree carries upstream-owned file(s): {ours}\n"
            "Ours would overwrite theirs on publish. Delete them here; tools/publish_tree.py "
            "takes them from the upstream ref.")


# "name 2.ext" / "name (2).ext" beside "name.ext" — how a file-syncing service records a
# conflict. Matched only when the un-suffixed sibling also exists, so a file legitimately
# named with a trailing number is not a false positive.
_CONFLICT_DUP = re.compile(r"^(?P<stem>.+?) (?:\(\d+\)|\d+)(?P<ext>\.[^.]*)?$")


def test_no_sync_conflict_duplicates_are_tracked():
    """No tracked path is a file-sync conflict copy. The tier rules above cannot catch one:
    each duplicate sits INSIDE an already-classified prefix."""
    files = set(_files())
    dups = []
    for p in sorted(files):
        base = p.rsplit("/", 1)[-1]
        m = _CONFLICT_DUP.match(base)
        if m and p[:len(p) - len(base)] + m.group("stem") + (m.group("ext") or "") in files:
            dups.append(p)
    assert not dups, (
        "tracked path(s) look like file-sync conflict copies:\n  " + "\n  ".join(dups)
        + "\n\nDelete them and stage explicitly rather than with `git add -A`. If a name like "
          "this is deliberate, rename it — the pattern is indistinguishable from a conflict.")


# A tracked text file names no future SWI3S specification version or draft revision. A citation
# keeps its table, section or rule id and says "the SWI3S specification". The one exception is
# the Version register's decode, which spells out what a device reports. Written so that none
# of its own spellings matches.
_SPEC_REVISION = re.compile(
    r"\bv\d+\.\d+\s?r\d{2}\b|\bSWI3S\s+v\d+\.\d+|\bspec(?:ification)?\s+v\d+\.\d+"
    r"|\bv1" + r"\.1\b|\brevision\s+\d{2}\b|\bspec(?:ification)?\s+revisions?\s+r\d{2}\b"
    r"|\br\d{2}\s*(?:\u2192|->)\s*r\d{2}\b|\bdraft\s+r\d{2}\b|\br\d{2}\s+\{ASW\d+\}",
    re.IGNORECASE)
_SPEC_REVISION_ALLOWED = {
    "data/registers.json": "\"valid\":\"b1001=v1" + ".1,b1000=v1.0\"",
}


def test_no_tracked_file_names_a_spec_version_or_revision():
    hits = []
    for rel in _files():
        if rel.startswith(("data/licenses/", "tests/data/")):
            continue
        with open(os.path.join(_ROOT, rel), "rb") as f:
            raw = f.read()
        if b"\0" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        allowed = _SPEC_REVISION_ALLOWED.get(rel)
        if allowed is not None:
            assert allowed in text, f"{rel} no longer holds the allowed decode: {allowed}"
            text = text.replace(allowed, "")
        for n, line in enumerate(text.splitlines(), 1):
            if _SPEC_REVISION.search(line):
                hits.append(f"{rel}:{n}: {line.strip()[:100]}")
    assert not hits, (
        "tracked text names a spec version or revision:\n  " + "\n  ".join(hits)
        + "\n\nCite the table, section or rule id and say 'the SWI3S specification'.")


def test_the_tier_boundary_has_one_definition():
    """`publish_tree` prunes the internal tier and `leak_scan` exempts it — from the same path.

    Both name it (they are in _SELF for that reason); this test keeps the two strings, and
    this file's, equal.
    """
    import importlib.util

    def load(name, rel):
        spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    pruner = load("_pt", "tools/publish_tree.py")
    scanner = load("_ls", "tools/leak_scan.py")
    assert scanner._INTERNAL_TIER == pruner._INTERNAL == _INTERNAL, (
        f"tier boundary disagrees: leak_scan={scanner._INTERNAL_TIER!r} "
        f"publish_tree={pruner._INTERNAL!r} test={_INTERNAL!r}")


def test_the_publish_tool_prunes_the_same_internal_files():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "publish_tree", os.path.join(_ROOT, "tools", "publish_tree.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert tuple(mod._INTERNAL_FILES) == _INTERNAL_FILES


def test_the_publish_reference_check_reads_every_file_type(tmp_path):
    """publish_tree's check 2 reads a build spec, a requirements or CMake text file, JSON,
    CSV, SVG and .gitignore as well as source and docs; the files that define the boundary
    are exempt."""
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    assert pt._BOUNDARY_FILES == _SELF
    citing = {"swi3s-studio.spec": "datas=[('docs/internal/x.md', '.')]\n",
              "native/CMakeLists.txt": "# see CLAUDE.md\n",
              "data/fixture.json": '{"doc": "docs/internal/notes.md"}\n',
              "data/table.csv": "a,docs/internal/t.md\n",
              "docs/figure.svg": "<svg><!-- docs/internal/fig.md --></svg>\n",
              ".gitignore": "# CLAUDE.md is local\n",
              "data/utf16.txt": "docs/internal/u.md\n"}
    clean = {"README.md": "A bus analyzer.\n",
             "tools/publish_tree.py": "_INTERNAL = 'docs/internal/'\n"}
    for rel, text in {**citing, **clean}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if rel == "data/utf16.txt":
            path.write_bytes(text.encode("utf-16"))
        else:
            path.write_text(text, encoding="utf-8")
    tier = pt.internal_tier(["docs/internal/notes.md", "docs/internal/t.md",
                             "docs/internal/fig.md", "docs/internal/u.md", "CLAUDE.md"])
    assert pt.check_dangling(str(tmp_path), tier) == sorted(citing)


def test_a_relative_link_into_the_internal_tier_is_dangling(tmp_path):
    """A link resolved from the citing file's directory, in Markdown, a Markdown reference
    definition, HTML, or a symlink target, is dangling when it lands in docs/internal/; a
    link elsewhere, a URL and an anchor are not."""
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    citing = {"docs/DEVELOPMENT.md": "see [the perf notes](internal/PERFORMANCE.md)\n",
              "docs/USER_GUIDE.md": "see [x](./internal/x.md#part)\n",
              "docs/sub/page.md": "[ref]: ../internal/y.md\n",
              "docs/page.html": '<a href="internal/z.html">z</a>\n',
              "tools/notes.md": "[d](../docs/internal/)\n"}
    clean = {"README.md": "[guide](docs/USER_GUIDE.md) "
                          "[web](https://example.invalid/internal/x)\n",
             "docs/TESTING.md": "[a](#internal) [b](../tools/internal/x.md) internal prose\n"}
    for rel, text in {**citing, **clean}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    symlink_or_skip("internal/TECH_DEBT.md", tmp_path / "docs" / "debt.md")
    symlink_or_skip("../docs/USER_GUIDE.md", tmp_path / "tools" / "guide.md")
    tier = pt.internal_tier([f"docs/internal/{n}" for n in (
        "PERFORMANCE.md", "x.md", "y.md", "z.html", "TECH_DEBT.md")] + ["tools/internal/x.md"])
    assert pt.check_dangling(str(tmp_path), tier) == sorted([*citing, "docs/debt.md"])


def test_a_file_or_directory_the_dangling_check_cannot_read_is_reported(tmp_path):
    """Check 2 reads every file; one it cannot read, or a directory it cannot list, has not
    been checked and is named rather than passed over."""
    import sys
    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("permissions do not hide a file here")
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    (tmp_path / "README.md").write_text("A bus analyzer.\n", encoding="utf-8")
    (tmp_path / "locked.md").write_text("docs/internal/x.md\n", encoding="utf-8")
    (tmp_path / "sealed").mkdir()
    (tmp_path / "sealed" / "page.md").write_text("docs/internal/y.md\n", encoding="utf-8")
    (tmp_path / "locked.md").chmod(0)
    (tmp_path / "sealed").chmod(0)
    unreadable = []
    try:
        dangling = pt.check_dangling(str(tmp_path), frozenset({"docs/internal"}), unreadable)
    finally:
        (tmp_path / "locked.md").chmod(0o600)
        (tmp_path / "sealed").chmod(0o700)
    assert dangling == [] and sorted(unreadable) == ["locked.md", "sealed/"]



def test_check_2_refuses_a_file_over_its_size_limit(tmp_path, monkeypatch):
    """A file over check 2's limit is not read but named, with its size and the limit; one at
    the limit is read. The limit is at least four times the largest tracked file."""
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    largest = max(os.path.getsize(os.path.join(_ROOT, p)) for p in _files()
                  if os.path.isfile(os.path.join(_ROOT, p)))
    assert pt.CHECK_2_LIMIT >= 4 * largest, (pt.CHECK_2_LIMIT, largest)
    monkeypatch.setattr(pt, "CHECK_2_LIMIT", 64)
    line = (pt._INTERNAL + "x.md\n").encode()
    (tmp_path / "at.md").write_bytes(line + b"a" * (64 - len(line)))
    (tmp_path / "over.md").write_bytes(b"a" * 65)
    unreadable: list[str] = []
    dangling = pt.check_dangling(str(tmp_path), frozenset({pt._INTERNAL.rstrip("/")}), unreadable)
    assert dangling == ["at.md"] and unreadable == ["over.md (65 bytes, over the 64-byte limit)"]


def test_check_2_bounds_a_compressed_file_s_decoded_size_by_its_limit(tmp_path, monkeypatch):
    """A gzip file whose content decodes to more than check 2's limit is not read but named,
    with the reason; one that decodes to the limit is read."""
    pt = _load("_tiers_publish_tree", "tools/publish_tree.py")
    monkeypatch.setattr(pt, "CHECK_2_LIMIT", 64)
    line = (pt._INTERNAL + "x.md\n").encode()
    (tmp_path / "at.gz").write_bytes(gzip.compress(line + b"a" * (64 - len(line))))
    (tmp_path / "over.gz").write_bytes(gzip.compress(line + b"a" * (65 - len(line))))
    unreadable: list[str] = []
    dangling = pt.check_dangling(str(tmp_path), frozenset({pt._INTERNAL.rstrip("/")}), unreadable)
    assert dangling == ["at.gz"] and unreadable == ["over.gz (gzip: over the 64-byte limit)"]


def test_the_listing_reads_a_non_ascii_tracked_name_as_written(tmp_path):
    """git C-quotes a non-ASCII path in a line listing; the listing here is NUL-separated,
    so the name arrives as written and can be opened, classified and scanned."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    (tmp_path / "docs").mkdir()
    name = "docs/café.md"
    (tmp_path / name).write_text("x\n", encoding="utf-8")
    git("add", "--", name)
    assert _files(str(tmp_path)) == [name]


# --------------------------------------------- check 2 recognises a path, not a syntax
_TIER = frozenset({"docs/internal", "docs/internal/vm_gate.md", "docs/internal/x.md",
                   "docs/internal/TECH_DEBT.md", "CLAUDE.md"})


def _check_2():
    return _load("_tiers_publish_tree", "tools/publish_tree.py")


def test_check_2_finds_every_reference_into_the_tier():
    """Every syntax with every spelling of a target in the tier, from a document beside it and
    from the root, is a reference; the controls are not (escape_forms.references)."""
    pt = _check_2()
    wrong = [(rel, name) for rel, name, text, expect in escape_forms.references()
             if bool(pt.references_internal(rel, text, _TIER)) != (expect == "E")]
    assert wrong == [], f"{len(wrong)} of {len(escape_forms.references())} wrong: {wrong[:30]}"


def test_a_path_split_over_lines_in_prose_is_read_joined():
    """Check 2 reads the whole file joined as well as each line: a tier path split over lines
    in prose is a reference, a bare name in prose is not, and two lines whose join holds no
    reference stay quiet."""
    pt = _check_2()
    assert pt.references_internal("docs/GUIDE.md", "see inter\nnal/vm_gate.md now", _TIER)
    assert pt.references_internal("README.md", "the notes in docs/\n  internal/ are", _TIER)
    assert pt.references_internal("docs/GUIDE.md", "the inter\nnal notes", _TIER) == []
    quiet = ["[a](x)\ninternal", "[a]: x\ninternal notes", '<a href="x">\ninternal</a>',
             "[a](\n)\ninternal", "[a](https://x.invalid/\ninternal)", "`a <x>`_\ninternal",
             "[a]: x\n\ninternal", "- [a]: x\n  internal", "see [the notes]: internal is"]
    assert [t for t in quiet if pt.references_internal("docs/GUIDE.md", t, _TIER)] == []


def test_an_attribute_name_inside_a_longer_word_is_not_read():
    """An attribute's name (href, src, action, data, poster) is read where it starts a word or
    follows a tag's name, as a tag split from its attribute reads joined; inside a longer word
    it is not an attribute."""
    pt = _check_2()
    quiet = ["transaction = internal", 'metadata = "internal"', "the subsrc=internal value"]
    assert [t for t in quiet if pt.references_internal("docs/GUIDE.md", t, _TIER)] == []
    found = ["action = internal", '<a\nhref="internal">a</a>', "<form\naction=internal>",
             '<A\nHREF\n=\n"inter\nnal">a</A>', '<a class="x"\nhref="internal">a</a>']
    assert [t for t in found if not pt.references_internal("docs/GUIDE.md", t, _TIER)] == []


def test_a_definition_s_bare_target_ends_at_a_bracket():
    """A definition's bare target ends at a `[`, where a definition or a link may start, so a
    definition right after another's target, on its line or the next, is read."""
    pt = _check_2()
    found = ["[z]: x\n[a]:inter\nnal", "[z]: x[a]:internal", "[z]:x\n[a]:CLAUDE\n.md"]
    assert [t for t in found if not pt.references_internal("docs/GUIDE.md", t, _TIER)] == []


# A tag and attribute that end in a word character, on the line before an attribute's name;
# each attribute's name, in each spelling; and the bare targets in the tier.
_BEFORE_THE_NAME = {"an unquoted value": "<a class=x\n", "a boolean attribute": "<a download\n",
                    "img loading=lazy": "<img loading=lazy\n", "a hyphenated tag": "<my-el\n",
                    "a namespaced tag": "<svg:a\n", "a tag and a blank line": "<video controls\n\n"}
_NAMED_BY = ('href="{t}">a</a>', "href={t}>a</a>", "src='{t}'>", 'action="{t}">', 'data="{t}">',
             'poster="{t}">', 'data-href="{t}">', 'xlink:href="{t}">', 'HREF="{t}">',
             'href\n=\n"{t}">')
_BARE_TARGETS = ("internal", "Internal", "internal#top", "file:internal")


def test_an_attribute_after_a_word_character_on_the_line_before_is_read():
    """A bare target split over lines, in an attribute whose name opens a line after a tag or
    attribute that ends in a word character, is read joined: each text of _BEFORE_THE_NAME ×
    each attribute of _NAMED_BY × each of _BARE_TARGETS split at every position."""
    pt = _check_2()
    cases = [before + named.format(t=t[:at] + "\n" + t[at:])
             for before in _BEFORE_THE_NAME.values() for named in _NAMED_BY
             for t in _BARE_TARGETS for at in range(1, len(t))]
    missed = [c for c in cases if not pt.references_internal("docs/GUIDE.md", c, _TIER)]
    assert missed == [], f"{len(missed)} of {len(cases)} missed: {missed[:10]}"


def test_check_2_joins_a_file_in_linear_time():
    """The joined forms check 2 reads: each line break str.splitlines splits at, with the
    blanks around it, removed; replaced by one space; and removed except before a line an
    attribute's name opens, where it is one space."""
    pt = _check_2()
    text = "a \t\r\n  b\u2028c\x85\x0bd\n\n e  "
    assert pt._joined(text) == ("abcde", "a b c  d  e", "abcde")
    assert pt._joined("<a x\n HREF\n=\nsrc.md\ndata=y") == (
        "<a xHREF=src.mddata=y", "<a x HREF = src.md data=y", "<a x HREF=src.md data=y")
    assert pt._joined("") == ("", "", "")


# Text a split target follows mid-file, none a reference: a definition, a definition split over
# lines, and a paragraph; and the markups so read, a split definition with and without a title.
_PRECEDING = {"a definition": "[z]: https://x.invalid/\n",
              "a split definition": "[y]: https://x.inv\nalid/z\n",
              "a paragraph": "Intro text.\n\n"}
_MID_FILE_SYNTAXES = ("md inline", "md image", "html href dq", "html href split over lines",
                      "rst :doc:", "myst {doc}", "md ref def")


def test_a_split_target_after_a_definition_or_a_paragraph_is_read_joined():
    """Every target in the tier of escape_forms.SPLITTABLE_TARGETS, `file:` URLs included, split
    by a newline at every position, in each markup of _MID_FILE_SYNTAXES and a definition with
    its title on the next line, is a reference after each text of _PRECEDING; that text alone
    is not."""
    pt = _check_2()
    assert [k for k, before in _PRECEDING.items()
            if pt.references_internal("docs/GUIDE.md", before, _TIER)] == []
    markups = [escape_forms.SYNTAXES[sk] for sk in _MID_FILE_SYNTAXES]
    markups.append(escape_forms.TITLE_ON_THE_NEXT_LINE["md ref def, title on the next line"])
    missed = [(rel, before + markup.format(t=split, tn=split))
              for rel, t, expect in escape_forms.SPLITTABLE_TARGETS if expect == "E"
              for before in _PRECEDING.values() for markup in markups
              for split in (t[:at] + "\n" + t[at:] for at in range(1, len(t)))
              if not pt.references_internal(rel, before + markup.format(t=split, tn=split), _TIER)]
    assert missed == [], f"{len(missed)} missed: {missed[:20]}"


def test_the_tier_test_is_check_2():
    """A reference split over lines is found through the tier test's reader, which is check 2's
    function: this file imports references_internal and holds no reference pattern of its
    own."""
    pt = _check_2()
    multi = [(rel, text) for rel, _n, text, e in escape_forms.references()
             if e == "E" and "\n" in text]
    assert multi
    assert [t for rel, t in multi if not pt.references_internal(rel, t, _TIER)] == []
    with open(__file__, encoding="utf-8") as f:
        source = f.read()
    assert "references_internal(" in source and "cites_" + "internal" not in source


def test_a_link_target_split_over_lines_anywhere_is_read_joined():
    """Every target form (a bare name, a path, a file: URL) split by any line break at any
    position, in every markup whose target may hold one, and a target opening on the line
    after its link, has the verdict of the target unsplit; the controls stay quiet
    (escape_forms.split_references)."""
    pt = _check_2()
    rows = escape_forms.split_references()
    unsplit = {(rel, whole, expect) for rel, _n, _t, whole, expect in rows}
    assert [w for rel, w, e in unsplit
            if bool(pt.references_internal(rel, w, _TIER)) != (e == "E")] == []
    wrong = [name for rel, name, text, _w, expect in rows
             if bool(pt.references_internal(rel, text, _TIER)) != (expect == "E")]
    assert wrong == [], f"{len(wrong)} of {len(rows)} wrong: {wrong[:30]}"
