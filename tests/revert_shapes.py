"""Throwaway histories for publish_tree's check 3b: the shared oracle of tests/test_publish_sync.py.

`History(root, tool)` is one repository standing in for this one: the release commit on `main`,
tagged `v<version>`, and the upstream branch `up`, which starts with the upstream-owned files.
`land(how)` publishes the release onto `up` one of four ways: a plain push, a merge commit, a
rebase over a concurrent contribution, or a squash over one (`concurrent` is that contribution's
files; a push or merge lands without one). `upstream(files)` adds a later upstream commit;
`tree(dest, files)` writes a release tree: the published files with `files` laid over them (None
deletes one). The generator's record is the oracle: what upstream changed and what the tree did.

`sweep()` gives the contribution shapes of a single file — a rewrite, one or two added lines, a
deleted line, a rewrite plus an added line, two adjacent rewrites — at line lengths 5, 12 and
30, with a copy of the old or new text elsewhere in the file or none, and for each the tree
variants that keep the contribution (whole, re-wrapped, beside an unrelated edit) and those that
undo it in whole or in part (also with the paragraph around it re-wrapped).
"""
from __future__ import annotations

import itertools
import os
import subprocess

_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@t")
_ENV.pop("GIT_DIR", None)
_ENV.pop("GIT_WORK_TREE", None)
LANDINGS = ("push", "merge", "rebase", "squash")


def git(root, *args) -> str:
    return subprocess.run(["git", *args], cwd=root, env=_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


class History:
    def __init__(self, root, tool, version: str = "1.0.0"):
        self.root, self.tool, self.version = root, tool, version
        os.makedirs(root)
        git(root, "init", "-q", "-b", "main")
        self.owned = {rel: f"owned: {rel}\n" for rel in tool._UPSTREAM_OWNED}
        self.up0 = self._commit(self.owned, "upstream", replace=True)
        git(root, "branch", "up")
        self.released: dict[str, str | bytes] = {}

    def _write(self, files, replace: bool) -> None:
        if replace:
            for rel in git(self.root, "ls-files").splitlines():
                os.remove(os.path.join(self.root, rel))
        for rel, data in files.items():
            full = os.path.join(self.root, rel)
            if data is None:
                if os.path.lexists(full):
                    os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(data if isinstance(data, bytes) else data.encode("utf-8"))

    def _commit(self, files, message: str, replace: bool = False) -> str:
        self._write(files, replace)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def release(self, files: dict, version: str | None = None, tag: bool = True) -> str:
        """The release commit on main: `files` beside the version file and the maintainers'
        tier; tagged v<version> unless `tag` is false."""
        self.version = version or self.version
        git(self.root, "checkout", "-q", "main")
        tier = {self.tool._INTERNAL + "notes.md": "A note.\n",
                **{rel: "Maintainers.\n" for rel in self.tool._INTERNAL_FILES}}
        self.released = {**files, "swi3s_studio/__init__.py": f'__version__ = "{self.version}"\n'}
        sha = self._commit({**self.released, **tier}, f"Release {self.version}", replace=True)
        if tag:
            git(self.root, "tag", f"v{self.version}", sha)
        return sha

    def published(self) -> dict:
        return {**self.released, **self.owned}

    def land(self, how: str = "push", concurrent: dict | None = None,
             mark: bool = True, preview: bool = False) -> str:
        """Publish the release onto `up` (module docstring); the landed commit."""
        git(self.root, "checkout", "-q", "up")
        subject = f"Release {self.version}" + (" — PREVIEW, not a release" if preview else "")
        message = subject + ("\n\n" + self.tool._PUBLISH_MARK + " It is the tree." if mark else "")
        if how in ("rebase", "squash"):
            self._commit(concurrent or {}, "a concurrent contribution")
            return self._commit({**self.published(), **(concurrent or {})}, message, replace=True)
        if how == "merge":
            base = git(self.root, "rev-parse", "HEAD")
            git(self.root, "checkout", "-q", "-b", f"pub-{base[:7]}", base)
            pub = self._commit(self.published(), message, replace=True)
            git(self.root, "checkout", "-q", "up")
            git(self.root, "merge", "-q", "--no-ff", "-m", "Merge the publish branch", pub)
            return git(self.root, "rev-parse", "HEAD")
        return self._commit(self.published(), message, replace=True)

    def upstream(self, files: dict, message: str = "a contribution") -> str:
        git(self.root, "checkout", "-q", "up")
        return self._commit(files, message)

    def head_files(self) -> dict:
        """The upstream head's files, less the upstream-owned ones."""
        git(self.root, "checkout", "-q", "up")
        out = {}
        for rel in git(self.root, "ls-files").splitlines():
            if rel not in self.owned:
                full = os.path.join(self.root, rel)
                if os.path.islink(full):
                    out[rel] = os.readlink(full).encode()
                    continue
                with open(full, "rb") as f:
                    out[rel] = f.read()
        return out

    def tree(self, dest, files: dict | None = None, base: dict | None = None) -> str:
        """A release tree at `dest`: `base` (the released files when None) with `files` laid
        over it."""
        os.makedirs(dest)
        for rel, data in {**(self.released if base is None else base), **(files or {})}.items():
            if data is None:
                continue
            full = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return str(dest)


# ------------------------------------------------------------------------------ the sweep
FILL = [f"filler line {i:02d} of the body text, long enough to count" for i in range(8)]
SHAPES = ("rewrite", "add 1", "add 2", "delete 1", "rewrite+add", "rewrite 2 adjacent")
COPIES = ("none", "old elsewhere", "new elsewhere")


def _line(tag: str, n: int) -> str:
    return (tag + "_" + tag[0] * 40)[:n]


def _shape(length: int, shape: str, copy: str):
    old1, old2 = _line("oldA", length), _line("oldB", length)
    new1, new2 = _line("newA", length), _line("newB", length)
    add1, add2 = _line("addA", length), _line("addB", length)
    head, tail = FILL[:4], FILL[4:]
    before, after, parts = {
        "rewrite": ([old1], [new1], {"rewrite undone": [old1]}),
        "add 1": ([], [add1], {"add dropped": []}),
        "add 2": ([], [add1, add2], {"both adds dropped": [], "one add dropped": [add1]}),
        "delete 1": ([old1], [], {"deleted line back": [old1]}),
        "rewrite+add": ([old1], [new1, add1], {"rewrite undone, add kept": [old1, add1],
                                               "rewrite kept, add dropped": [new1]}),
        "rewrite 2 adjacent": ([old1, old2], [new1, new2],
                               {"first line undone": [old1, new2],
                                "second line undone": [new1, old2]})}[shape]
    extra = {"none": [], "old elsewhere": [old1],
             "new elsewhere": [new1 if "rewrite" in shape else add1]}[copy]
    base, contrib = extra + head + before + tail, extra + head + after + tail
    variants = {"kept": (contrib, "kept"),
                "kept re-wrapped": (extra + [" ".join(head[:2])] + head[2:] + after + tail, "kept"),
                "kept + unrelated edit": (contrib[:-1] + ["a different last line of the body"],
                                          "kept"),
                "full revert": (base, "refused")}
    for name, mid in parts.items():
        variants[name] = (extra + head + mid + tail, "refused")
        variants[name + ", neighbours re-wrapped"] = (
            extra + [" ".join(head[:2]), " ".join(head[2:])] + mid + [" ".join(tail)], "refused")
    return base, contrib, variants


def sweep() -> list[tuple[str, str, str, str, str]]:
    """(point name, base text, contributed text, tree text, "kept" or "refused") for every
    point of the sweep (module docstring); a shape that only adds has no old text to copy."""
    points = []
    for length, shape, copy in itertools.product((5, 12, 30), SHAPES, COPIES):
        if copy == "old elsewhere" and shape.startswith("add"):
            continue
        base, contrib, variants = _shape(length, shape, copy)
        for vname, (tree, expect) in variants.items():
            points.append((f"len {length} / {shape} / copy {copy} / {vname}",
                           "\n".join(base) + "\n", "\n".join(contrib) + "\n",
                           "\n".join(tree) + "\n", expect))
    return points
