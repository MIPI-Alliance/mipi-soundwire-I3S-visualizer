#!/usr/bin/env python3
"""Leak scan: does this tree carry anything that only makes sense where it was built?

    python3 tools/leak_scan.py              # working tree: the index's content of every
                                           # tracked path, its working copy where that
                                           # differs, and untracked files not ignored
    python3 tools/leak_scan.py <sha>        # a specific commit's tree
    python3 tools/leak_scan.py --tree=<dir> # a directory that is not a checkout: an
                                           # exported tree, walked whole (see _walk)
    python3 tools/leak_scan.py --text=<f>  # a file holding text: a release description, a
                                           # commit message — content that ships but is not
                                           # a FILE; one holding no text exits 2

WHAT IS READ. Every file in each of its readings (text_views): UTF-8, UTF-16 and UTF-32, by
byte-order mark or by structure; the members of a gzip or zip file; a binary's strings, named
"strings only" in the summary, and a member read so named after its container (a member that
is itself a gzip or zip is read as strings). Exit 0: nothing found; 1: a leak found; 2: not everything could
be scanned (a file or member it cannot read, a --text file holding no text, a usage error).

"Leak" is broader than secrets. A reader of a published repository cannot see the
environment the code was developed in, so anything that reveals or depends on that
environment is a leak — it is unverifiable to them at best and confusing at worst. The
categories are documented in docs/DEVELOPMENT.md ("Pre-flight before publishing a release").

WHAT SHIPS IS NOT ONLY FILES. A release description and the commit message on a publish
branch are usually the FIRST things an outside reader sees, and neither is in the tree;
`--text=` scans them. The patterns here are structural, so prose disclosures are a review
rule, not a pattern — see docs/DEVELOPMENT.md, "Write the RULE, not the story".

This scanner carries only STRUCTURAL patterns, which are safe to publish: private IP addresses;
home paths (each operating system's home root, in any spelling of its separators and letters,
with any user name that is not a placeholder; the hosted CI account `/home/runner` exempt as
itself); macOS volume, container and iCloud Drive paths; the scanned tree's and the checkout's
own path; key file names (OpenSSH's default names with any suffix) and a key file named to ssh,
scp or sftp; private-key armour of any type, and PuTTY key files. Text is matched as written
and as decoded (HTML references, %-escapes, backslash escapes, invisible characters removed),
with its separators normalised; text built by code is not read. Site-specific names —
host names, repository names, a lab machine's address, and the names of third parties whose
material the project was given (a vendor whose register file a dialect was written from, its
part numbers and codenames) — must NOT live here, because a published list of the strings you
are trying not to publish is itself the leak. Put those in a file named by
$SWI3S_LEAK_PATTERNS, one regex per line, kept outside the repository; the scan uses it when
present and says so when it is absent, so a missing file can never look like a clean result.
"""
from __future__ import annotations

import fnmatch
import gzip
import html.entities
import io
import os
import re
import sys
import tempfile
import unicodedata
import zipfile
import zlib
from typing import NamedTuple

# A scan never writes into the tree it scans: its siblings are imported without bytecode.
sys.dont_write_bytecode = True
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import outcome  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file
import proctree  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------- normalisation
# Every matcher reads the union of a line's `forms`: as written, decoded (`canonical`), and each
# of those with its path separators normalised (`path_form`). A rewrite that hides a word or a
# path in one form leaves it whole in another.
_NAMED_REFERENCES = {k[:-1]: v for k, v in html.entities.html5.items() if k.endswith(";")}
_REFERENCE = re.compile(r"&(?:#([0-9]{1,7})|#[xX]([0-9A-Fa-f]{1,6})|([A-Za-z][A-Za-z0-9]{1,31}));")
_PERCENT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
# A run of byte escapes: \xHH and \NNN, an octal escape no greater than \377 (one past it is
# text).
_BYTE_ESCAPE_RUN = re.compile(r"(?:\\(?:x[0-9A-Fa-f]{2}|[0-3][0-7]{2}))+")
_BACKSLASH = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})|N\{([A-Za-z0-9 -]+)\}|([\\/ ]))")
_ESCAPE_PASSES = 4


def _char(cp: int, whole: str) -> str:
    return chr(cp) if cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else whole


def _unescape_once(line: str) -> str:
    """One pass of every decoding `canonical` applies."""
    line = _REFERENCE.sub(lambda m: _char(int(m[1]), m[0]) if m[1] else
                          _char(int(m[2], 16), m[0]) if m[2] else
                          _NAMED_REFERENCES.get(m[3], m[0]), line)
    line = _PERCENT_RUN.sub(lambda m: _utf8(bytes.fromhex(m[0].replace("%", ""))), line)
    line = _BYTE_ESCAPE_RUN.sub(lambda m: _utf8(bytes(
        int(e[1:], 16) if e[0] == "x" else int(e, 8)
        for e in m[0].split("\\")[1:])), line)

    def backslash(m: re.Match) -> str:
        if m[1] or m[2]:
            return _char(int(m[1] or m[2], 16), m[0])
        if m[3]:
            try:
                return unicodedata.lookup(m[3])
            except KeyError:
                return m[0]
        return m[4]
    return _BACKSLASH.sub(backslash, line)


def _utf8(raw: bytes) -> str:
    """`raw` as UTF-8, each byte that is no part of a UTF-8 character read as Latin-1."""
    return "".join(chr(ord(c) - 0xDC00) if "\udc80" <= c <= "\udcff" else c
                   for c in raw.decode("utf-8", "surrogateescape"))


def _decodings(line: str) -> list[str]:
    """`line` after each pass of `canonical`'s decoding, the last first, each with every
    default-ignorable character removed; [line] for an ASCII line holding none of & % \\."""
    if line.isascii() and not any(c in line for c in "&%\\"):
        return [line]
    passes = [line]
    for _ in range(_ESCAPE_PASSES):
        decoded = _unescape_once(passes[-1])
        if decoded == passes[-1]:
            break
        passes.append(decoded)
    return [_IGNORABLE_RX.sub("", p) for p in reversed(passes)]


def canonical(line: str) -> str:
    """`line` decoded: HTML character references that end in `;` (named, decimal and
    hexadecimal), %-escapes that form UTF-8, backslash escapes (\\uXXXX, \\UXXXXXXXX, \\N{name},
    \\xHH and \\NNN bytes (up to \\377) read as UTF-8, \\\\, \\/ and a backslash before a blank), repeated
    until nothing changes or four times; then every default-ignorable character removed. An
    ASCII line holding none of & % \\ is returned as it is."""
    return _decodings(line)[0]


# Where a path starts: the line's start, or after a blank or one of these.
_PATH_START = " \t\"'=([<,|"
_SEPARATOR_RUN = re.compile(r"/{2,}")
# A run: the characters between two path starts, a path's components joined by `/`.
_PATH_RUNS = re.compile(r"([\s\"'=(\[<,|]+)")


def path_form(line: str) -> str:
    """`line` with `\\` as `/`; a run of separators at a path's start as `//` (a network path)
    and elsewhere as `/`; `/./` dropped and `seg/../` resolved, in one pass over each run with a
    stack: a `.` component with a separator on each side of it, as the run is resolved so far,
    is dropped, and a `..` component followed by a separator removes the component before it,
    when that one is a name (not empty, `.` or `..`)."""
    if "/" not in line and "\\" not in line:
        return line
    line = line.replace("\\", "/")
    line = _SEPARATOR_RUN.sub(lambda m: "//" if m.start() == 0 or
                              line[m.start() - 1] in _PATH_START else "/", line)
    if "/." not in line:
        return line
    return "".join(_resolved(run) if "/." in run else run for run in _PATH_RUNS.split(line))


def _resolved(run: str) -> str:
    """The run `run` with its dot segments resolved (path_form)."""
    parts = run.split("/")
    out: list[str] = []
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part == "." and out and not last:
            continue
        if part == ".." and not last and out and out[-1] not in ("", ".", ".."):
            out.pop()
            continue
        out.append(part)
    return "/".join(out)


def forms(line: str) -> set[str]:
    """The forms every matcher reads (see the normalisation note above): `line`, its decoding
    after each pass of `canonical`, and the path form of each. A pass's decoding is a form of
    its own because a decoded escape can join an escape after it (`%5C` then `\\u00d8`)."""
    every = {line, *_decodings(line)}
    return every | {path_form(f) for f in every}


# ---------------------------------------------------------------------- the matchers
# One row per concept. Each vocabulary is closed and comes from an operating system's or a
# format's definition, never from the spellings found so far. Built from parts so this file
# does not match its own patterns when it scans the tree.
_AT_PATH_START = r"(?<![\w.~/-])"
# The characters that end a path component besides a backslash: a separator, a blank, and
# "'`<>|*?:.
_NAME_END = r"/\s\"'`<>|*?:"
# A path component that names an account: none of _NAME_END nor a backslash, and not a
# placeholder ($USER, ${USER}, $(cmd), %USERNAME%, {user}).
_NAME = (r"(?!(?:\$\w+|\$\{[^}/]*\}|\$\([^)/]*\)|%\w+%|\{\w+\})(?:[/\s\"'`<>|]|$))"
         r"[^\\" + _NAME_END + "]+")
# The hosted CI account, exempt as the exact component under /home/ and nowhere else: followed
# by the line's end, a character of _NAME_END, prose punctuation, or a run of a string
# literal's \n, \r and \t escapes that no separator follows within the component.
_CI = (r"(?!(?-i:runner)(?:[" + _NAME_END + r",;)\]}]|\.(?:\s|$)|$|"
       r"(?:\\[nrt])+(?![^\\" + _NAME_END + r"]*[/\\])))")
# Each operating system's home root, after whatever mounts it: macOS's data volume, a Windows
# drive as a drive letter, as Git Bash, WSL and Cygwin mount it, as a network share, and a WSL
# distribution's root; the BSDs', Solaris' and image-based Linux systems' roots under /usr,
# /export and /var; a Linux desktop's removable-media root, which names the account; and any
# of Users, home and Documents and Settings as a component of an absolute path, after a drive
# letter, a network share or any run of components, at a path's start or in a file URL.
_HOME_ROOTS = ("(?:/System/Volumes/Data)?/" + "Users/", "/" + "home/" + _CI,
               "/(?:usr|var|export)/" + "home/",
               r"(?:(?:/mnt|/cygdrive)?/[A-Za-z]|/?[A-Za-z]:)"
               r"/(?:Users|home|Documents and Settings)/",
               r"//[^/\s]+/[A-Za-z]\$/Users/", r"//wsl(?:\$|\.localhost)/[^/\s]+/home/",
               "(?:/run)?/" + "media/")
_MOUNTED = (r"(?:(?<![\w.~/:-])|(?<=file:))(?:[A-Za-z]:|/)?(?:/[^\\" + _NAME_END + r"]+)+"
            "/(?:" + "Users|" + "home|" + "Documents and Settings)/")
_HOME = ("(?:" + _AT_PATH_START + "(?:" + "|".join(_HOME_ROOTS) + ")|" + _MOUNTED + ")" +
         _NAME)
_VOLUME = _AT_PATH_START + "/" + r"Volumes/[^/\r\n]"
_CONTAINER = (r"(?<![\w.-])(?:" + "Library/" + r"(?:Containers|Group Containers|Daemon Containers)/|"
              r"Mobile Documents" + "/)|com~apple~" + "CloudDocs")
_KEY_ARMOUR = (r"-{4,} ?BEGIN [A-Z0-9 ]*" + "PRIVATE KEY|(?-i:\\bBEGIN [A-Z0-9 ]*" +
               "PRIVATE KEY\\b)|PuTTY-User-" + r"Key-File-\d+:")
_KEY_NAME = r"(?<![\w-])id_(?:rsa|dsa|ecdsa|ed25519|xmss)[\w.-]*|\.ssh/" + r"identity\b"

# A dotted spec-section citation (§10.1.4.4.2) is no address: a section citation is introduced
# by §, and an IPv4 address has exactly four octets, so a fifth (a dot followed by a digit)
# on either side rejects it; a sentence-final period after an address still matches. An
# address is bounded by any character but a letter or digit, so `_` joins it to a word.
_IPV4_HEAD = r"(?<![^\W_])(?<!\d\.)"
_IPV4_TAIL = r"(?![^\W_])(?!\.\d)"


class _Matcher:
    """A matcher: `find(line)` is what it finds in a line, or None; `screen` is a regex
    (case-insensitive, no groups) that finds something in every line `find` finds something
    in, or None for a matcher that reads every line."""

    def __init__(self, find, screen: str | None):
        self.find, self.screen = find, screen


def _regex(pattern: str, *needles: str) -> _Matcher:
    """The matcher of the text `pattern` (compiled on its own, case-insensitive) finds in a
    line; its screen is `needles`, words one of which is in every line it matches, or None
    without them."""
    rx = re.compile(pattern, re.I)
    return _Matcher(lambda line: (m := rx.search(line)) and m.group(0),
                    "|".join(map(re.escape, needles)) or None)


# ssh, scp and sftp's options that take an argument (from each tool's getopt string).
_TAKES_ARGUMENT = {"ssh": set("BbcDEeFIiJLlmOoPpQRSWw"), "scp": set("cDFiJloPSX"),
                   "sftp": set("BbcDFiJloPRSsX")}
_WORD = re.compile(r"[^\s'\"\[\](),;|&`<>*]+|[;|`<>*]|&&")
# What ends a command: a shell's command ends, and the markup a command is written inside.
_ENDS = (";", "|", "&&", "`", "<", ">", "*")
_PLACEHOLDER = re.compile(r"^(?:\$\w+|\$\{[^}]*\}|%\w+%)$")


def identity_option(line: str) -> str | None:
    """The key file `line` names to ssh, scp or sftp, or None: the value of an `-i` option, of
    `-o IdentityFile=`, of an `IdentityFile` line, or the first operand of ssh-add; a variable
    or placeholder names none. Words are split at blanks, quotes and `[](),`; a command ends at
    `;`, `|`, `&&` and at the markup it is written inside (a backtick, `<`, `>`, `*`), so an
    option with no value before the end names none. An `IdentityFile` line takes its value
    after a blank or an `=`. Each tool's options are read by its own grammar: a
    bundle `-vi KEY`, an argument in the same word or the next. scp and sftp stop at their first
    operand; ssh reads options after its destination too, up to the next operand, unless `--`
    came first."""
    words = _WORD.findall(line)
    for i, word in enumerate(words):
        key, _eq, value = word.partition("=")
        if key.lower() == "identityfile":
            rest = [w for w in words[i + 1:i + 3] if w != "="] if not value else [value]
            if rest and not _PLACEHOLDER.match(rest[0]) and rest[0] not in _ENDS:
                return rest[0]
        tool = os.path.basename(word.replace("\\", "/")).lower().removesuffix(".exe")
        if tool == "ssh-add":
            rest = [w for w in words[i + 1:] if not w.startswith("-")]
            if rest and rest[0] not in _ENDS:
                return rest[0]
        if tool in _TAKES_ARGUMENT:
            found = _options(tool, words[i + 1:])
            if found:
                return found
    return None


def _options(tool: str, words: list[str]) -> str | None:
    """The key file the options in `words`, after `tool`, name (identity_option)."""
    takes, destination, it = _TAKES_ARGUMENT[tool], False, iter(words)
    for word in it:
        if word in _ENDS or word == "--":
            return None
        if not word.startswith("-") or word == "-":
            if tool != "ssh" or destination:
                return None
            destination = True
            continue
        for at, letter in enumerate(word[1:], 1):
            if letter in takes:
                value = word[at + 1:] or next(it, "")
                if letter == "o" and value.lower().startswith("identityfile"):
                    value = value.partition("=")[2] or next(it, "")
                elif letter != "i":
                    break
                return None if _PLACEHOLDER.match(value) or value in _ENDS or not value \
                    else value
    return None


_STRUCTURAL: list[tuple] = [
    (_regex(r"(?<!§)" + _IPV4_HEAD + r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}" + _IPV4_TAIL, "10."),
     "private IP address (10.0.0.0/8)"),
    (_regex(_IPV4_HEAD + r"192\.168\.\d{1,3}\.\d{1,3}" + _IPV4_TAIL, "192.168."),
     "private IP address (192.168.0.0/16)"),
    (_regex(_IPV4_HEAD + r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}" + _IPV4_TAIL, "172."),
     "private IP address (172.16.0.0/12)"),
    (_regex(_HOME, "users/", "home/", "documents and settings/", "media/"),
     "absolute home path (reveals a user name)"),
    (_regex(_VOLUME, "volumes/"), "absolute macOS volume path (names a disk)"),
    (_regex(_CONTAINER, "library/", "mobile " + "documents/", "clouddocs"),
     "macOS container or iCloud Drive path (names a process's or an account's storage)"),
    (_regex(_KEY_NAME, "id_", "identity"), "SSH key file name"),
    (_regex(_KEY_ARMOUR, "private key", "putty-user"), "PRIVATE KEY MATERIAL"),
    (_Matcher(identity_option, r"ssh|scp|sftp|identityfile"),
     "ssh, scp or sftp naming a key file"),
]

# Files that legitimately contain the STRUCTURAL patterns because they DEFINE or TEST them.
# The exemption is per-pattern-KIND, not per-file: these two are skipped for structural
# patterns only, and are scanned normally for site-specific ones.
#
# Site patterns cannot self-match by construction: they live outside the repository (see
# _site_patterns), so nothing here defines them.
_SELF = {"tools/leak_scan.py", "tests/test_leak_scan.py"}


def _own_path_patterns(root: str, why: str = "absolute path of the tree being scanned"
                       ) -> list[tuple]:
    """The matchers for the absolute path of the tree being scanned and for its real path (its
    symlinks resolved), in their path form (a Windows path with `/`), matched in every form of
    a line as a whole path: not preceded by a path character (a `/`, as in `file://`, may
    precede it), and ending at a separator or the end of a component. None for a path of fewer
    than two components, which would match ordinary relative paths."""
    found = []
    for path in dict.fromkeys(path_form(p) for p in (os.path.abspath(root),
                                                     os.path.realpath(root))):
        if len([p for p in os.path.splitdrive(path)[1].split("/") if p]) >= 2:
            found.append((_regex(r"(?<![\w.-])" + re.escape(path) + r"(?![\w.-])", path), why))
    return found


class Unreadable(Exception):
    """The input to scan cannot be read: a revision git cannot resolve, or git itself missing
    where one was asked for."""


# Every git call of the release tools (this scan, tools/publish_tree.py, tools/name_review.py)
# goes through `git`, so what git prints depends only on its command line and the objects of
# the repository it reads: no GIT_* variable but GIT_CEILING_DIRECTORIES reaches it, the user's
# and the system's configuration files are the null device, so are the graft file and the
# shallow file, replace refs are not read, and each key below, which changes what a command
# prints or runs, is pinned over the repository's own configuration.
# tests/test_release_git_config.py sweeps these keys through every check.
_GIT_PINNED = {
    "color.ui": "false", "color.diff": "false", "core.autocrlf": "false",
    "core.safecrlf": "false", "core.quotePath": "true", "core.bigFileThreshold": "512m",
    "core.attributesFile": os.devnull, "core.excludesFile": os.devnull, "core.fsmonitor": "false",
    "diff.algorithm": "default", "diff.context": "3", "diff.interHunkContext": "0",
    "diff.indentHeuristic": "true", "diff.noprefix": "false", "diff.mnemonicPrefix": "false",
    "diff.relative": "false", "diff.suppressBlankEmpty": "false",
    "merge.conflictStyle": "merge", "log.showSignature": "false",
    "i18n.logOutputEncoding": "UTF-8"}


def git(args: list[str], cwd: str, stdin=None, apart: bool = False) -> proctree.Run:
    """`git <args>` run in `cwd`, isolated as above, its output captured. `apart`: `cwd` is a
    directory of the caller's own files, read as no repository's even inside one."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("GIT_") or k.upper() == "GIT_CEILING_DIRECTORIES"}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_GRAFT_FILE=os.devnull)
    if apart:
        env["GIT_CEILING_DIRECTORIES"] = os.path.dirname(os.path.abspath(cwd))
    pinned = [arg for key, value in _GIT_PINNED.items() for arg in ("-c", f"{key}={value}")]
    return proctree.run(["git", "--shallow-file", os.devnull, *pinned, *args], cwd=cwd, env=env,
                        stdin=stdin, capture=True)


def git_blobs(ids: list[str], cwd: str, names: list[str] | None = None) -> list[bytes]:
    """The content of each blob in `ids`, in order, read by one `git cat-file --batch` in the
    repository at `cwd`. The ids go to git in a temporary file and its output is read once it
    has ended, so the whole content is held in memory. Raises Unreadable when git is missing,
    exits non-zero or does not return each blob whole (a header "<id> blob <size>" for the id
    asked for, that many bytes and a newline, and nothing after the last), naming that blob
    by its entry of `names` (the paths of `ids`, in order) when given."""
    with tempfile.TemporaryFile() as request:
        request.write("".join(f"{i}\n" for i in ids).encode())
        request.seek(0)
        try:
            got = git(["cat-file", "--batch"], cwd, stdin=request)
        except FileNotFoundError:
            raise Unreadable("git is not installed, so no blob can be read") from None
    if got.returncode != 0:
        raise Unreadable(f"git cat-file exited {got.returncode}: {got.err.strip()}")
    out, at, blobs = got.raw, 0, []
    for k, blob in enumerate(ids):
        end = out.find(b"\n", at)
        header = _BLOB_HEADER.fullmatch(out[at:end]) if end >= 0 else None
        size = int(header[2]) if header and header[1] == blob.encode() else -1
        at = end + 2 + size                               # past the newline after the content
        trailing = k == len(ids) - 1 and at != len(out)
        if size < 0 or at > len(out) or out[at - 1:at] != b"\n" or trailing:
            raise Unreadable(f"{names[k] + ': ' if names else ''}git cat-file did not return "
                             f"blob {blob} whole")
        blobs.append(out[end + 1:end + 1 + size])
    return blobs


# A record's header as git cat-file --batch writes it: the id asked for, "blob", the size.
_BLOB_HEADER = re.compile(rb"(\S+) blob (0|[1-9][0-9]*)")


def _files(rev: str | None, tree: str | None = None) -> list[str]:
    """Paths to scan, relative to `tree` when one is given and to _ROOT otherwise. For a
    revision and for the index, the blobs of each path are read into _BLOBS.

    A `tree` is walked (see _walk for what the walk skips). So is _ROOT when it is not a git
    repository: the most important thing to scan is an EXPORTED tree, and
    `tools/publish_tree.py` builds one from blobs, with no .git.
    """
    _BLOBS.clear()
    if tree is not None:
        found, _SKIPPED[:] = _walk(tree)
        return found
    if rev:
        listed = _git_listing(["ls-tree", "-r", "-z", rev], f"{rev}: ")
        if listed is None:
            raise Unreadable(f"{rev}: git is not installed, so a revision cannot be read")
        entries = [(meta.split()[2], path) for meta, path in listed if meta.split()[1] == "blob"]
        _read_blobs(entries)
        return sorted({path for _blob, path in entries})

    # What the next commit can carry: the index's content of every tracked path (each stage
    # of an unmerged one), its working copy where that differs, and untracked files that are
    # not ignored. A gitlink has no content. Without git, or outside a repository, the tree
    # is walked.
    # Inside a checkout (_ROOT holds .git) a git that refuses is a refusal of the scan.
    try:
        listed = _git_listing(["ls-files", "-s", "-z"], "")
    except Unreadable:
        if os.path.lexists(os.path.join(_ROOT, ".git")):
            raise
        listed = None
    if listed:
        others = git(["ls-files", "--others", "--exclude-standard", "-z"], _ROOT)
        if others.returncode != 0:
            raise Unreadable(f"git cannot list the untracked files: {others.err.strip()}")
        untracked = others.names()
        _read_blobs([(meta.split()[1], path) for meta, path in listed
                     if meta.split()[0] != "160000"])
        return sorted({path for _meta, path in listed} | set(untracked))
    found, _SKIPPED[:] = _walk(_ROOT)
    return found


def _git_listing(args: list[str], what: str) -> list[tuple[str, str]] | None:
    """(metadata, path) of each entry of a NUL-separated git listing run in _ROOT; None when
    git is not installed. Raises Unreadable, prefixed by `what`, when git refuses."""
    try:
        out = git(args, _ROOT)
    except FileNotFoundError:
        return None
    if out.returncode != 0:
        detail = out.err.strip().splitlines()
        raise Unreadable(f"{what}git cannot read that revision"
                         f"{': ' + detail[-1] if detail else ''}")
    return [tuple(entry.split("\t", 1)) for entry in out.names()]       # type: ignore[misc]


def _read_blobs(entries: list[tuple[str, str]]) -> None:
    """_BLOBS[path] = the content of each (blob id, path), read by one git process."""
    for (_blob, path), data in zip(entries, git_blobs([b for b, _p in entries], _ROOT,
                                                      [p for _b, p in entries])):
        _BLOBS.setdefault(path, []).append(data)


# Listed paths whose content could not be read; a file that cannot be read has not been scanned.
_UNREADABLE: list[str] = []
# The blobs of each path of the revision or index being scanned.
_BLOBS: dict[str, list[bytes]] = {}

# Paths the last filesystem walk left out because the tree's .gitignore excludes them.
_SKIPPED: list[str] = []
# The native core a gate builds beside the tree (gitignored as /swi3score*.so etc.) is a
# build artefact, never part of a published tree, and its name carries the platform, which
# a published-tier pattern can rightly forbid in the files that are published.
_CORE = re.compile(r"swi3score[^/]*\.(so|pyd|dylib)$")


def _gitignore_rules(root: str) -> list[tuple[list[str], bool, bool]]:
    """(pattern components, directory only, anchored) for each rule of `root`/.gitignore.

    Git's rules for one top-level file: `#` starts a comment only in column 0, trailing
    spaces are dropped, a trailing `/` matches directories only, and a pattern holding a `/`
    elsewhere is anchored to the root and matched component by component. A file using
    `!` (re-include) or `**` yields no rules, so nothing is skipped rather than too much."""
    try:
        with open(os.path.join(root, ".gitignore"), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    rules = []
    for line in lines:
        line = line.rstrip(" ")
        if not line or line.startswith("#"):
            continue
        if line.startswith("!") or "**" in line:
            return []
        dir_only = line.endswith("/")
        pat = line.rstrip("/")
        anchored = "/" in pat
        rules.append(([c for c in pat.split("/") if c], dir_only, anchored))
    return rules


def _ignored(rel: str, is_dir: bool, rules: list[tuple[list[str], bool, bool]]) -> bool:
    parts = rel.split("/")
    for pat, dir_only, anchored in rules:
        if dir_only and not is_dir:
            continue
        if anchored:
            if len(pat) == len(parts) and all(
                    fnmatch.fnmatchcase(p, q) for p, q in zip(parts, pat)):
                return True
        elif pat and fnmatch.fnmatchcase(parts[-1], pat[0]):
            return True
    return False


def _walk(root: str) -> tuple[list[str], list[str]]:
    """(files to scan, paths skipped) for a tree that is not a git checkout.

    Skipped: `.git`, whatever the tree's own .gitignore excludes (what a git listing would
    leave out), the top-level native core, and an AppleDouble `._name` beside its `name`.
    A directory that cannot be listed is added to _UNREADABLE (its files are not scanned).
    A symlink is a file, as git stores it, whatever it points at: a link to a directory is
    listed and not descended into, and _content reads its target path.
    POSIX separators always: _SELF and every caller compare against "a/b.py"."""
    rules = _gitignore_rules(root)
    found: list[str] = []
    skipped: list[str] = []
    def unlistable(err: OSError) -> None:
        _UNREADABLE.append(os.path.relpath(str(err.filename), root).replace(os.sep, "/") + "/")

    for base, dirs, names in os.walk(root, onerror=unlistable):
        rel_base = os.path.relpath(base, root).replace(os.sep, "/")
        rel_base = "" if rel_base == "." else rel_base + "/"
        keep = []
        for d in sorted(dirs):
            if os.path.islink(os.path.join(base, d)):
                (skipped if _ignored(rel_base + d, False, rules) else found).append(
                    rel_base + d)
            elif d == ".git" or _ignored(rel_base + d, True, rules):
                skipped.append(rel_base + d + "/")
            else:
                keep.append(d)
        dirs[:] = keep
        for n in names:
            rel = rel_base + n
            if (_CORE.fullmatch(rel)                    # top level only, as .gitignore has it
                    or (n.startswith("._") and n[2:] in names)
                    or _ignored(rel, False, rules)):
                skipped.append(rel)
            else:
                found.append(rel)
    return sorted(found), sorted(skipped)


def _contents(path: str, rev: str | None, tree: str | None = None) -> list[tuple[str, bytes]]:
    """(label, bytes) of each content of `path` to scan: its blobs (_BLOBS), and, but for a
    revision, the file on disk when it has no blob or its bytes are none of them, labelled
    "(working copy)" beside a blob. A symlink's content is its target path, as git stores it;
    Windows' long-path prefix is not part of the path a reader sees. A file that cannot be
    read is added to _UNREADABLE; a listed file deleted from the working tree has its blob
    only."""
    blobs = _BLOBS.get(path, [])
    out = [(path, b) for b in blobs]
    if rev:
        return out
    full = os.path.join(_ROOT if tree is None else tree, path)
    try:
        if os.path.islink(full):
            target = os.readlink(full)
            raw = os.fsencode(target[4:] if target.startswith("\\\\?\\") else target)
        else:
            with open(full, "rb") as f:
                raw = f.read()
    except FileNotFoundError:
        return out
    except OSError:
        _UNREADABLE.append(path)
        return out
    if raw not in blobs:
        out.append((f"{path} (working copy)" if blobs else path, raw))
    return out


def _utf16_codec(sample: bytes) -> str | None:
    """The UTF-16 codec `sample` is written in, or None when it is not UTF-16.

    Without a byte-order mark (text_views reads one first), UTF-16 is accepted only when its
    NULs fall the way ASCII-range UTF-16 puts them: in at least 40% of the pairs, all on the
    same side of the pair. A stray NUL in an 8-bit text file does not make it UTF-16."""
    pairs = len(sample) // 2
    if not pairs:
        return None
    even, odd = sample[0:2 * pairs:2].count(0), sample[1:2 * pairs:2].count(0)
    if odd >= 0.4 * pairs and even <= 0.05 * pairs:
        return "utf-16-le"
    if even >= 0.4 * pairs and odd <= 0.05 * pairs:
        return "utf-16-be"
    return None


# Decompressed bytes read from one member of a container, at most.
_LIMIT = 64 << 20
# Default_Ignorable_Code_Point (Unicode's derived property; its ranges are stable).
_IGNORABLE = ("\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
              "\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufff8"
              "\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff")
_TEXT_CHAR = re.compile(r"[^\s\x00-\x1f\x7f-\x9f" + _IGNORABLE + "]")
_IGNORABLE_RX = re.compile("[" + _IGNORABLE + "]")
# Strings in a binary: runs of 4+ printable ASCII bytes, and runs of 4+ UTF-16 characters that
# are no control and no replacement character, three quarters of them printable ASCII.
_ASCII_RUN = re.compile(rb"[\x20-\x7e]{4,}")
_STRING = re.compile("[^\\x00-\\x1f\\x7f-\\x9f\\ufffd]{4,}")
_ASCII_PRINTABLE = re.compile(r"[\x20-\x7e]")
_OUTSIDE_ASCII_RUN = re.compile(r"[^\x20-\x7e]{3,}")
_OUTSIDE_ASCII_ENDS = re.compile(r"^[^\x20-\x7e]+|[^\x20-\x7e]+$")
_BOMS = ((b"\x00\x00\xfe\xff", "utf-32-be"), (b"\xff\xfe\x00\x00", "utf-32-le"),
         (b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))
STRINGS = "strings"


class View(NamedTuple):
    """One reading of a file's bytes: its text, and how it was read ("utf-8", "utf-32-le",
    "zip > notes.txt > utf-8", STRINGS)."""
    text: str
    how: str


class NotScanned(Exception):
    """A part of a file that cannot be read: a member over the size limit, encrypted or
    corrupt. The message names it."""


def text_views(raw: bytes, *, limit: int | None = None) -> list[View]:
    """Every reading of `raw` the matchers scan; [] when no reading holds text (only
    whitespace, controls and default-ignorable characters). In order:

    1. a byte-order mark decides UTF-8, UTF-16 or UTF-32 (LE or BE): one whole-file view;
    2. without one: UTF-32 LE or BE when every aligned quad is a code point that is no
       surrogate (strict decoding); UTF-16 by _utf16_codec, kept when over 90% of it is
       printable; UTF-8 when the first 8 KB hold no NUL (with the strings, rule 4, of the
       rest from the byte before the first NUL, when one follows), or the whole file is strict
       UTF-8 with NULs in under 1% of them;
    3. gzip and zip (by their magic bytes): each member read by rules 1, 2 and 4, its view
       named after it, beside the container's own strings; a member that is itself a gzip or
       zip is not opened, and is read as strings (rule 4); a member over `limit` bytes
       (_LIMIT when None), encrypted or corrupt raises NotScanned naming it;
    4. anything else is a binary, read as strings (STRINGS): its runs of 4+ printable ASCII
       bytes, and the runs of 4+ characters, three quarters of them printable ASCII, of its
       UTF-16 decodings, LE and BE, at offsets 0 and 1; a run that is not is split at its runs of
       three or more characters outside printable ASCII. Compressed data inside another format
       is not opened. A name in a script other than Latin's ASCII inside a binary's UTF-8, or
       holding over a quarter of a UTF-16 string, is not read whole."""
    limit = _LIMIT if limit is None else limit
    views = _container_views(raw, limit) or _views(raw)
    return views if any(_TEXT_CHAR.search(v.text) for v in views) else []


_GZIP, _ZIP = b"\x1f\x8b", (b"PK\x03\x04", b"PK\x05\x06")


def _container_views(raw: bytes, limit: int) -> list[View]:
    """The views of a gzip stream's content or of each zip member, plus the container's
    strings; [] for anything else (text_views rule 3)."""
    if raw.startswith(_GZIP):
        members = [("gzip", _bounded(lambda: gzip.GzipFile(fileobj=io.BytesIO(raw)), "gzip",
                                     limit))]
    elif raw.startswith(_ZIP):
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw))
        except (zipfile.BadZipFile, OSError, ValueError) as e:
            raise NotScanned(f"zip: {e}") from None
        with archive:
            members = []
            for info in archive.infolist():
                if info.flag_bits & 1:
                    raise NotScanned(f"zip member {info.filename}: encrypted")
                members.append((f"zip > {info.filename}",
                                _bounded(lambda i=info: archive.open(i),
                                         f"zip member {info.filename}", limit)))
    else:
        return []
    return [View(v.text, f"{name} > {v.how}") for name, data in members
            for v in (_strings(data) if data.startswith((_GZIP, *_ZIP)) else _views(data))
            ] + _strings(raw)


def _bounded(opener, name: str, limit: int) -> bytes:
    """At most `limit` bytes from the stream `opener()` gives; NotScanned naming `name`
    when it holds more or cannot be read."""
    try:
        with opener() as stream:
            data = stream.read(limit + 1)
            stream.read(1)                 # at the end: a truncated or corrupt stream raises
    except (OSError, EOFError, zlib.error, zipfile.BadZipFile, RuntimeError,
            NotImplementedError) as e:
        raise NotScanned(f"{name}: cannot be read ({e})") from None
    if len(data) > limit:
        raise NotScanned(f"{name}: over the {limit}-byte limit")
    return data


def _views(raw: bytes) -> list[View]:
    """text_views rules 1, 2 and 4 for bytes that are not opened as a container."""
    for bom, codec in _BOMS:
        if raw.startswith(bom):
            return [View(raw[len(bom):].decode(codec, "replace"), codec)]
    sample = raw[:8192]
    if b"\0" not in sample:
        first = raw.find(b"\0")
        return [View(raw.decode("utf-8", "replace"), "utf-8")] + \
            (_strings(raw[first - 1:]) if first > 0 else [])
    if len(raw) % 4 == 0:
        for codec in ("utf-32-le", "utf-32-be"):
            try:
                return [View(raw.decode(codec), codec)]
            except UnicodeDecodeError:
                pass
    codec = _utf16_codec(sample)
    if codec:
        text = raw.decode(codec, "replace")
        printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in text)
        if text and printable / len(text) > 0.9:
            return [View(text, codec)]
    if sample.count(0) < 0.01 * len(sample):
        try:
            return [View(raw.decode("utf-8"), "utf-8")]
        except UnicodeDecodeError:
            pass
    return _strings(raw)


def _strings(raw: bytes) -> list[View]:
    """The STRINGS view of a binary (text_views rule 4), one line per string."""
    runs = [m.group().decode("ascii") for m in _ASCII_RUN.finditer(raw)]
    runs += [s for codec in ("utf-16-le", "utf-16-be") for offset in (0, 1)
             for m in _STRING.finditer(raw[offset:].decode(codec, "replace"))
             for s in _utf16_strings(m.group())]
    return [View("\n".join(runs), STRINGS)]


def _mostly_ascii(run: str) -> bool:
    return len(run) >= 4 and 4 * len(_ASCII_PRINTABLE.findall(run)) >= 3 * len(run)


def _utf16_strings(run: str) -> list[str]:
    """The strings of a run of a UTF-16 decoding (text_views rule 4): the run when three
    quarters of it is printable ASCII; otherwise each part of it between runs of three or more
    characters outside printable ASCII, less those it starts or ends with, that is."""
    if _mostly_ascii(run):
        return [run]
    parts = (_OUTSIDE_ASCII_ENDS.sub("", p) for p in _OUTSIDE_ASCII_RUN.split(run))
    return [p for p in parts if _mostly_ascii(p)]


# Prefix marking a site pattern as PUBLISHED-TIER ONLY. Two different rules hide behind
# "leak", and conflating them makes one of them unusable:
#
#   * a private key or a lab address must not appear ANYWHERE, internal notes included;
#   * a third-party capture filename or a partner's name must not appear in what SHIPS —
#     but naming it in docs/internal/ is the whole point of an internal record, and the
#     format notes legitimately cite the captures a decode was verified against.
#
# With this prefix, a capture name can be scanned for without failing on the internal
# format notes that are pruned before publishing.
_PUBLISHED_ONLY_PREFIX = "published-only:"
# The tier tools/publish_tree.py prunes. Kept in sync with its _INTERNAL by the release-gate
# test, so the two cannot drift into disagreeing about what "published" means.
_INTERNAL_TIER = "docs/internal/"


def _site_patterns() -> tuple[list[tuple[str, str, bool]], str | None]:
    """(regex, why, published_only) for each site pattern, and the file they came from."""
    path = os.environ.get("SWI3S_LEAK_PATTERNS")
    if not path:
        return [], None
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except OSError as e:
        print(f"SWI3S_LEAK_PATTERNS points at {path!r}, which cannot be read: {e.strerror}",
              file=sys.stderr)
        raise SystemExit(2) from None
    pats = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(_PUBLISHED_ONLY_PREFIX):
            pats.append((line[len(_PUBLISHED_ONLY_PREFIX):].strip(),
                         "site-specific pattern (published tier)", True))
        else:
            pats.append((line, "site-specific pattern", False))
    return pats, path


def _scan_text(path: str, patterns) -> int:
    """Scan ONE text file that is not part of the tree — a release description or a commit
    message. Same patterns, same exit code, so it can gate a publish step: a file whose
    readings hold no text, or that cannot be read whole, exits 2."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        print(f"cannot read {path!r}: {exc}", file=sys.stderr)
        return 2
    try:
        views = text_views(raw)
    except NotScanned as exc:
        print(f"leak scan — text {path}: not scanned: {exc}", file=sys.stderr)
        return 2
    if not views:
        print(f"leak scan — text {path}: it holds no text, so nothing was scanned",
              file=sys.stderr)
        return 2
    hits = [(i, *hit) for v in views for i, line in _lines(v.text)
            for hit in _line_hits(line, v.how, patterns, internal=False, defines_them=False)]
    lines = sum(len(v.text.splitlines()) for v in views)
    print(f"leak scan — text {path}: {lines} lines, {len(patterns)} patterns")
    if not hits:
        print("\nno leaks found")
        return 0
    print(f"\n{len(hits)} POSSIBLE LEAK(S):")
    for line, text_, why in hits:
        print(f"  {path}:{line}: {why}\n    {text_}")
    return 1


def _line_hits(line: str, how: str, patterns, *, internal: bool,
               defines_them: bool) -> list[tuple[str, str]]:
    """(matched text, why) of each matcher that matches some form of `line` (`forms`), read
    as `how`. A published-only pattern does not apply in the internal tier, nor a structural
    one in a file that defines them (_SELF)."""
    every = forms(line)
    screened = any(map(_screen(patterns).search, every))
    out = []
    for match, why, published_only, structural in patterns:
        if published_only and internal or structural and defines_them or \
                match.screen is not None and not screened:
            continue
        found = next((m for m in map(match.find, every) if m), None)
        if found:
            out.append((found, why + ("" if how == "utf-8" else f" (read as {how})")))
    return out


_SCREENS: dict[tuple[str, ...], re.Pattern] = {}


def _screen(patterns) -> re.Pattern:
    """One regex that finds something in every line some screened matcher of `patterns` does:
    their screens, each a group-free regex, joined; it matches nothing when none is screened."""
    key = tuple(m.screen for m, *_rest in patterns if m.screen is not None)
    if key not in _SCREENS:
        _SCREENS[key] = re.compile("|".join(f"(?:{screen})" for screen in key) or "(?!)", re.I)
    return _SCREENS[key]


def _lines(text: str) -> list[tuple[int, str]]:
    """(number, line) of each logical line of `text`: a line ending in a backslash is joined
    with the next, numbered by its first."""
    out: list[tuple[int, str]] = []
    joined = None
    for i, line in enumerate(text.splitlines(), 1):
        if joined is not None:
            out[-1] = (out[-1][0], out[-1][1][:-1] + " " + line)
        else:
            out.append((i, line))
        joined = out[-1][1] if out[-1][1].endswith("\\") else None
    return out


def _tolerant_output() -> None:
    """Make stdout and stderr write a character their encoding cannot hold as a '?' rather
    than raise: the tool echoes repository text, and a Windows console or redirected log is
    often cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    """The scan on the command line `argv` (without the program name; sys.argv's when None);
    its exit status."""
    _tolerant_output()
    argv = sys.argv[1:] if argv is None else argv
    # REFUSE AN ARGUMENT THIS DOES NOT UNDERSTAND, rather than falling through to the default
    # scan: a mistyped `--text=` must not report a pass about input the caller never named.
    known = [a for a in argv if a.startswith("-")]
    bad = [a for a in known if not a.startswith(("--text=", "--tree="))]
    if bad:
        print(f"unknown option(s): {' '.join(bad)}\n{__doc__}", file=sys.stderr)
        return 2
    repeated = sorted(o for o in ("--text=", "--tree=")
                      if sum(a.startswith(o) for a in argv) > 1)
    if repeated:
        print(f"{' '.join(o[:-1] for o in repeated)} given more than once: name each "
              f"option once\n{__doc__}", file=sys.stderr)
        return 2
    text_arg = next((a.split("=", 1)[1] for a in argv
                     if a.startswith("--text=")), None)
    tree = next((a.split("=", 1)[1] for a in argv if a.startswith("--tree=")), None)
    positional = [a for a in argv if not a.startswith("-")]
    if len(positional) > 1:
        print(f"one <sha> at most, not: {' '.join(positional)}\n{__doc__}", file=sys.stderr)
        return 2
    rev = positional[0] if positional else None
    if rev and text_arg is not None:
        print("--text= scans a file; it takes no <sha>", file=sys.stderr)
        return 2
    if tree is not None:
        if rev or text_arg is not None:
            print("--tree= scans a directory; it takes no <sha> and no --text=",
                  file=sys.stderr)
            return 2
        if not os.path.isdir(tree):
            print(f"--tree={tree}: no such directory", file=sys.stderr)
            return 2
    site, site_path = _site_patterns()
    # This checkout's path, and the scanned tree's when that is another directory.
    if tree is None:
        own = _own_path_patterns(_ROOT)
    else:
        own = _own_path_patterns(tree)
        if path_form(os.path.abspath(tree)) != path_form(os.path.abspath(_ROOT)):
            own += _own_path_patterns(_ROOT, "absolute path of the scanner's checkout")
    struct_pats = _STRUCTURAL + own
    patterns = [(match, why, False, True) for match, why in struct_pats]
    patterns += [(_regex(p), why, only, False) for p, why, only in site]
    if text_arg is not None:
        if not os.path.isfile(text_arg):
            print(f"--text={text_arg}: no such file", file=sys.stderr)
            return 2
        if not site_path:
            print("  no $SWI3S_LEAK_PATTERNS set — structural checks only.")
        return _scan_text(text_arg, patterns)

    hits: list[tuple[str, int, str, str]] = []
    _UNREADABLE.clear()
    try:
        files = _files(rev, tree)
    except Unreadable as e:
        print(f"leak scan: {e}", file=sys.stderr)
        return 2
    if not files:
        print("leak scan: no files to scan, so nothing was scanned", file=sys.stderr)
        for path in _UNREADABLE:
            print(f"  could not be read: {path}", file=sys.stderr)
        return 2
    strings_only: list[str] = []
    not_scanned: list[str] = []
    for path in files:
        # The PATH itself can leak — a fixture named after a device discloses it without the
        # name appearing in any file's contents. Scanned as line 0.
        internal = path.startswith(_INTERNAL_TIER)
        defines_them = path in _SELF
        hits += [(path, 0, text, why + " — IN THE FILE NAME") for text, why in
                 _line_hits(path, "utf-8", patterns, internal=internal,
                            defines_them=defines_them)]
        for label, raw in _contents(path, rev, tree):
            try:
                views = text_views(raw)
            except NotScanned as e:
                not_scanned.append(f"{label}: {e}")
                continue
            members = [v.how.removesuffix(" > " + STRINGS) for v in views
                       if v.how.endswith(" > " + STRINGS)]
            if views and all(v.how == STRINGS for v in views):
                strings_only.append(label)
            elif members:
                strings_only.append(f"{label} ({', '.join(members)})")
            hits += [(label, i, text, why) for v in views
                     for i, line in _lines(v.text)
                     for text, why in _line_hits(line, v.how, patterns, internal=internal,
                                                 defines_them=defines_them)]
    hits = list(dict.fromkeys(hits))

    where = (f"commit {rev}" if rev else f"the tree at {tree}" if tree is not None
             else "the working tree (tracked + untracked, not ignored)")
    print(f"leak scan — {where}: {len(files)} files "
          f"({len(files) - len(strings_only)} text, {len(strings_only)} binary), "
          f"{len(patterns)} patterns "
          f"({len(struct_pats)} structural, {len(site)} site-specific)")
    if _SKIPPED and not rev:
        print(f"  {len(_SKIPPED)} path(s) not scanned: .git, or excluded by the tree's "
              f".gitignore")
    if site_path:
        print(f"  site patterns from {site_path}")
        if not site:
            print(f"  {site_path} holds NO patterns — host names, repository names and lab"
                  "\n  addresses are NOT covered by this run.")
    else:
        # Loud, because a missing site list means the scan covered LESS than it looks like.
        print("  no $SWI3S_LEAK_PATTERNS set — structural checks only. Host names, repository"
              "\n  names and lab addresses are NOT covered by this run.")

    if strings_only:
        print(f"  {len(strings_only)} binary file(s) read as strings only (runs of printable "
              f"text; compressed data inside them is not opened): {', '.join(strings_only)}")
    if _UNREADABLE or not_scanned:
        print(f"\n{len(_UNREADABLE) + len(not_scanned)} LISTED FILE(S) OR PART(S) COULD NOT "
              f"BE READ, so they were NOT scanned:")
        for what in _UNREADABLE + not_scanned:
            print(f"  {what}")
    if not hits:
        if _UNREADABLE or not_scanned:
            return 2
        print("\nno leaks found")
        return 0
    print(f"\n{len(hits)} POSSIBLE LEAK(S):")
    for path, line, text, why in hits:
        print(f"  {path}:{line}: {why}\n    {text}")
    print("\nSee docs/DEVELOPMENT.md 'Pre-flight before publishing a release'. If a hit is a"
          "\nfalse positive, narrow the pattern — do not add the real string to an allowlist"
          "\nin a published file.")
    return 1


if __name__ == "__main__":
    outcome.tool_main(main)
