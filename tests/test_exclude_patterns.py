"""No exclude or ignore pattern drops a source path.

Every pattern a tool reads to leave paths out (git's .gitignore, ruff's and mypy's excludes,
coverage's omit, pytest's norecursedirs, package_smoke's copy without git) is anchored at the
location of the output it names, or matches only a never-source name: a dot-name, or one of
`_NEVER_SOURCE`. The patterns are read from each tool's own configuration, each one is
instantiated inside every source tree, and the tool's own matcher must keep the instance, so a
new pattern, or a new consumer added to `_CONSUMERS`, is swept with no other change here.
"""
import fnmatch
import functools
import os
import re
import shutil
import subprocess
import sys
import tomllib
import warnings

import pytest
from conftest import isolated_git_env, load_tool, needs_checkout

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Names no source tree holds at any depth, besides any dot-name.
_NEVER_SOURCE = ("__pycache__", "__pypackages__", "site-packages", "node_modules", "buck-out",
                 "*.egg-info", "*.py[cod]", "dev_docs")
_TREES = ("swi3s_studio", "tests", "tools", "data", "native", "docs", "visualizer_examples")
# Where a pattern's instance is planted inside a source tree: {t} the tree, {i} the instance.
_DIR_SHAPES = ("{t}/{i}/m.py", "{t}/fixtures/{i}/m.py")
_FILE_SHAPES = ("{t}/{i}", "{t}/fixtures/{i}")
# The package-module shapes for a word a build output is named after.
_WORDS = ("build", "dist", "scratch")
_MODULE_SHAPES = {
    "file": "swi3s_studio/model/{w}.py",
    "prefix": "swi3s_studio/{w}er.py",
    "infix": "swi3s_studio/re{w}_cache.py",
    "suffix": "swi3s_studio/ui/re{w}.py",
    "in-dir-name": "swi3s_studio/{w}ing/mod.py",
    "dir": "swi3s_studio/{w}/mod.py",
    "later-dir": "swi3s_studio/ui/{w}/mod.py",
    "upper-case": "swi3s_studio/{W}_x.py",
}
_MODULES = {f"{shape}-{w}": p.format(w=w, W=w.upper())
            for shape, p in _MODULE_SHAPES.items() for w in _WORDS}


def _pyproject():
    with open(os.path.join(_ROOT, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)


def _never_source(pattern: str) -> bool:
    name = pattern.strip("/")
    return "/" not in name and (name.startswith(".") or name in _NEVER_SOURCE)


def _instance(pattern: str) -> str:
    """A path the pattern matches, relative to where the pattern is read."""
    inst = re.sub(r"^(\^|\./|/)", "", pattern).rstrip("/$")
    inst = re.sub(r"\[([^\]])[^\]]*\]", r"\1", inst.replace("\\.", "."))
    return inst.replace("*", "x").replace("?", "x")


# --- each consumer: its patterns, which of them are anchored, and its own matcher ------------

def _git_patterns():
    with open(os.path.join(_ROOT, ".gitignore"), encoding="utf-8") as f:
        lines = [ln.strip() for ln in f]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def _check_ignore(paths, repo: str) -> frozenset:
    """The names of `paths` that git ignores in `repo` (`git check-ignore --no-index`). Each
    name goes to git and comes back as UTF-8 bytes ended by a NUL, so no newline translation
    or quoting touches it, and git reports every name (`--verbose --non-matching`): a name
    that does not come back as it went fails."""
    out = subprocess.run(["git", "check-ignore", "--no-index", "--stdin", "-z", "-v", "-n"],
                         cwd=repo, env=isolated_git_env(), capture_output=True,
                         input=b"".join(p.encode("utf-8") + b"\0" for p in paths))
    assert out.returncode in (0, 1), out.stderr.decode("utf-8", "replace")
    fields = out.stdout.split(b"\0")[:-1]
    records = [fields[i:i + 4] for i in range(0, len(fields), 4)]   # source, line, pattern, name
    names = [r[3].decode("utf-8") for r in records]
    assert sorted(names) == sorted(paths), sorted(set(names) ^ set(paths))
    return frozenset(r[3].decode("utf-8") for r in records
                     if r[2] and not r[2].startswith(b"!"))


@functools.lru_cache(maxsize=None)
def _git_ignored(paths: tuple, scratch: str) -> frozenset:
    repo = os.path.join(scratch, "git")
    os.makedirs(repo, exist_ok=True)
    shutil.copy(os.path.join(_ROOT, ".gitignore"), repo)
    subprocess.run(["git", "init", "-q"], cwd=repo, env=isolated_git_env(), check=True)
    return _check_ignore(paths, repo)


def test_every_name_reaches_git_as_written(tmp_path):
    """The names `_check_ignore` gives git come back to it unchanged, a newline, a space, a
    non-ASCII letter and a negated pattern included."""
    (tmp_path / ".gitignore").write_text("*.tmp\ndist/\n!keep.tmp\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=isolated_git_env(), check=True)
    names = ("dist/m.py", "src/m.py", "a.tmp", "sp ace/x.tmp", "\u00fc/m.py", "nl\nname.tmp",
             "keep.tmp")
    assert _check_ignore(names, str(tmp_path)) == {"dist/m.py", "a.tmp", "sp ace/x.tmp",
                                                    "nl\nname.tmp"}


def _ruff_settings(*args) -> dict:
    out = subprocess.run([sys.executable, "-m", "ruff", "check", "--show-settings", *args,
                          "pyproject.toml"], cwd=_ROOT, capture_output=True, text=True)
    lists = {}
    for m in re.finditer(r"^file_resolver\.(\w+) = \[\n(.*?)^\]", out.stdout, re.M | re.S):
        lists[m.group(1)] = re.findall(r'^\t"(.*)",$', m.group(2), re.M)
    assert "exclude" in lists, out.stdout + out.stderr
    return lists


def _ruff_patterns():
    lists = _ruff_settings()
    return lists["exclude"] + lists.get("extend_exclude", [])


@functools.lru_cache(maxsize=None)
def _ruff_listed(paths: tuple, scratch: str) -> frozenset:
    tree = os.path.join(scratch, "ruff")
    for rel in paths:
        os.makedirs(os.path.dirname(os.path.join(tree, rel)), exist_ok=True)
        with open(os.path.join(tree, rel), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
    shutil.copy(os.path.join(_ROOT, "pyproject.toml"), tree)
    out = subprocess.run([sys.executable, "-m", "ruff", "check", "--show-files", "."], cwd=tree,
                         capture_output=True, text=True)
    return frozenset(os.path.relpath(ln.strip(), tree).replace(os.sep, "/")
                     for ln in out.stdout.splitlines() if ln.strip().endswith(".py"))


def _mypy_patterns():
    exclude = _pyproject()["tool"]["mypy"].get("exclude", [])
    return [exclude] if isinstance(exclude, str) else list(exclude)


def _mypy_matches(rel: str) -> bool:
    from mypy.fscache import FileSystemCache
    from mypy.modulefinder import matches_exclude
    return matches_exclude(rel, _mypy_patterns(), FileSystemCache(), False)


def _coverage_patterns():
    return list(_pyproject()["tool"]["coverage"]["run"].get("omit", []))


def _coverage_matches(rel: str) -> bool:
    from coverage.files import GlobMatcher, prep_patterns
    here = os.getcwd()
    os.chdir(_ROOT)                 # coverage makes a pattern without a leading * absolute here
    try:
        matcher = GlobMatcher(prep_patterns(_coverage_patterns()))
    finally:
        os.chdir(here)
    return matcher.match(os.path.join(_ROOT, rel))


def _pytest_patterns():
    configured = _pyproject()["tool"]["pytest"]["ini_options"].get("norecursedirs")
    if configured is not None:
        return list(configured)
    import _pytest.main
    from _pytest.config.argparsing import Parser
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        parser = Parser()
    _pytest.main.pytest_addoption(parser)
    return list(parser._inidict["norecursedirs"][2])


def _pytest_matches(rel: str) -> bool:
    from pathlib import Path

    from _pytest.pathlib import fnmatch_ex
    parts = rel.split("/")
    dirs = [Path(_ROOT, *parts[:i]) for i in range(1, len(parts))]
    return any(fnmatch_ex(p, d) for p in _pytest_patterns() for d in dirs)


def _smoke():
    return load_tool("package_smoke")


def _smoke_patterns():
    tool = _smoke()
    return list(getattr(tool, "COPY_ROOT_ONLY", ())) + list(getattr(tool, "COPY_NEVER", ()))


def _smoke_matches(rel: str) -> bool:
    tool = _smoke()
    ignore = tool.copy_ignore(_ROOT)
    parts = rel.split("/")
    return any(ignore(os.path.join(_ROOT, *parts[:i]), [parts[i]]) for i in range(len(parts)))


_CONSUMERS = {
    # name: (patterns, anchored(pattern), matcher kind)
    "git": (_git_patterns, lambda p: "/" in p.rstrip("/"), "git"),
    "ruff": (_ruff_patterns, lambda p: "/" in p, "ruff"),
    "mypy": (_mypy_patterns, lambda p: p.startswith("^"), _mypy_matches),
    "coverage": (_coverage_patterns, lambda p: not p.startswith("*"), _coverage_matches),
    "pytest": (_pytest_patterns, lambda p: False, _pytest_matches),
    "package_smoke": (_smoke_patterns, lambda p: p in _smoke().COPY_ROOT_ONLY, _smoke_matches),
}


def _shapes(consumer: str, pattern: str):
    shapes = list(_DIR_SHAPES)
    if not pattern.endswith("/"):
        shapes += _FILE_SHAPES
    for shape in shapes:
        for tree in _TREES:
            rel = shape.format(t=tree, i=_instance(pattern))
            if consumer != "ruff" or rel.endswith(".py"):
                yield rel


def _holds_a_never_source_name(rel: str) -> bool:
    return any(_never_source(part) or any(fnmatch.fnmatch(part, n) for n in _NEVER_SOURCE)
               for part in rel.split("/"))


def _grid():
    for consumer, (patterns, anchored, _matcher) in _CONSUMERS.items():
        outputs = [_instance(p) for p in patterns() if anchored(p)]
        for pattern in patterns():
            if not _never_source(pattern):
                for rel in _shapes(consumer, pattern):
                    if _holds_a_never_source_name(rel) or any(
                            rel == o or rel.startswith(o + "/") for o in outputs):
                        continue        # a never-source name, or the output a pattern names
                    yield pytest.param(consumer, pattern, rel, id=f"{consumer}:{pattern}:{rel}")


def _anchored():
    for consumer, (patterns, anchored, _matcher) in _CONSUMERS.items():
        for pattern in patterns():
            if anchored(pattern):
                yield pytest.param(consumer, pattern, id=f"{consumer}:{pattern}")


_GRID = list(_grid())
_ANCHORED = list(_anchored())


@pytest.fixture(scope="module")
def excluded(tmp_path_factory):
    """excluded(consumer, rel): whether the consumer's own matcher leaves `rel` out."""
    scratch = str(tmp_path_factory.mktemp("exclude"))
    rels = {c: tuple(sorted({p.values[2] for p in _GRID if p.values[0] == c}
                            | {_instance(p.values[1]) + "/m.py"
                               for p in _ANCHORED if p.values[0] == c}))
            for c in _CONSUMERS}

    def check(consumer, rel):
        matcher = _CONSUMERS[consumer][2]
        if matcher == "git":
            return rel in _git_ignored(rels["git"], scratch)
        if matcher == "ruff":
            return rel not in _ruff_listed(rels["ruff"], scratch)
        return matcher(rel)
    return check


@pytest.mark.parametrize("consumer, pattern, rel", _GRID)
def test_no_exclude_pattern_drops_a_source_path(excluded, consumer, pattern, rel):
    """A pattern that is not a never-source name keeps its instance inside a source tree."""
    assert not excluded(consumer, rel), (
        f"{consumer}'s {pattern!r} leaves out {rel}: anchor it at the output it names, or "
        f"name only a never-source name")


@pytest.mark.parametrize("consumer, pattern", _ANCHORED)
def test_every_anchored_pattern_excludes_its_own_location(excluded, consumer, pattern):
    rel = _instance(pattern) + "/m.py"
    assert excluded(consumer, rel), f"{consumer}'s {pattern!r} does not leave out {rel}"


def test_every_consumer_with_a_pattern_file_is_swept():
    """The consumers that must hold patterns do: git, ruff and the copy without git."""
    for consumer in ("git", "ruff", "package_smoke"):
        assert _CONSUMERS[consumer][0](), f"no patterns read for {consumer}"


@pytest.fixture(scope="module")
def planted(tmp_path_factory):
    tree = tmp_path_factory.mktemp("modules")
    shutil.copy(os.path.join(_ROOT, "pyproject.toml"), tree)
    for rel in list(_MODULES.values()) + ["swi3s_studio/session.py"]:
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
        d = path.parent
        while d != tree:
            (d / "__init__.py").touch()
            d = d.parent
    return tree


@pytest.fixture(scope="module")
def type_checked(planted):
    from mypy.config_parser import parse_config_file
    from mypy.find_sources import create_source_list
    from mypy.fscache import FileSystemCache
    from mypy.options import Options
    here = os.getcwd()
    os.chdir(planted)               # mypy_gate runs mypy on the package from the root
    try:
        options = Options()
        parse_config_file(options, lambda: None, str(planted / "pyproject.toml"))
        sources = create_source_list([str(planted / "swi3s_studio")], options, FileSystemCache())
    finally:
        os.chdir(here)
    return {os.path.relpath(s.path, planted).replace(os.sep, "/") for s in sources if s.path}


@pytest.mark.parametrize("rel", _MODULES.values(), ids=_MODULES.keys())
def test_every_package_module_is_type_checked(type_checked, rel):
    assert "swi3s_studio/session.py" in type_checked
    assert rel in type_checked


@pytest.fixture(scope="module")
def ruff_linted(planted):
    out = subprocess.run([sys.executable, "-m", "ruff", "check", "--show-files", "."],
                         cwd=planted, capture_output=True, text=True)
    return {os.path.relpath(ln.strip(), planted).replace(os.sep, "/")
            for ln in out.stdout.splitlines() if ln.strip().endswith(".py")}


@pytest.mark.parametrize("rel", _MODULES.values(), ids=_MODULES.keys())
def test_ruff_lints_every_package_file(ruff_linted, rel):
    assert "swi3s_studio/session.py" in ruff_linted
    assert rel in ruff_linted


def test_ruffs_copied_defaults_match_its_own():
    """pyproject's ruff `exclude` replaces ruff's default list, so it holds every default; an
    entry `./X` stands for the default `X`, anchored at the root."""
    defaults = _ruff_settings("--isolated")["exclude"]
    ours = _pyproject()["tool"]["ruff"].get("exclude", [])
    named = {e[2:] if e.startswith("./") else e for e in ours}
    assert not [d for d in defaults if d not in named], (
        f"ruff's default exclude holds {sorted(set(defaults) - named)}, missing from pyproject's")


@needs_checkout
def test_every_test_file_is_at_the_top_of_tests():
    """The gate and changed_tests run tests/test_*.py, so a test file below the top of tests/
    would run under a bare pytest only."""
    listed = subprocess.run(["git", "ls-files", "tests"], cwd=_ROOT, capture_output=True,
                            text=True, check=True).stdout.splitlines()
    nested = [p for p in listed
              if p.count("/") > 1 and fnmatch.fnmatch(p.rsplit("/", 1)[1], "test_*.py")]
    assert not nested, nested
