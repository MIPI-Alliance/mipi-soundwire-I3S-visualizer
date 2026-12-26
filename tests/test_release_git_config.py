"""The release tools' verdicts depend only on the trees: every git configuration key that
changes what a git command prints or runs, set in the repository's configuration, a global
one, a system one or the environment, leaves every check's output as it is with none set
(leak_scan.git). A global and a system configuration are planted where git reads them with
no GIT_ variable naming them (_plant_global, _plant_system)."""
import os
import shlex
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "tools"))
import leak_scan as LS  # noqa: E402
import name_review as NR  # noqa: E402
import publish_tree as PT  # noqa: E402
import revert_shapes  # noqa: E402

pytestmark = pytest.mark.usefixtures("isolated_git")


def _direct(argv, *, cwd, env=None, timeout=None, capture=False, stdin=None):
    """proctree.run's result for `argv` from a plain child: the sweep tests what git is
    given (its command line, environment and directory), and test_proctree.py the ending of
    a run's processes."""
    got = subprocess.run(argv, cwd=cwd, env=env, stdin=stdin, capture_output=True,
                         timeout=timeout)
    return LS.proctree.Run(list(argv), got.returncode, got.stdout.decode("utf-8", "replace"),
                           got.stderr.decode("utf-8", "replace"), False, got.stdout)


@pytest.fixture
def direct(monkeypatch):
    monkeypatch.setattr(LS.proctree, "run", _direct)

_W = [f"w{i:02d}" for i in range(20)]
_BASE = "x = call(" + ", ".join(_W) + ")\n"
# path: (published, upstream's, the tree's); the verdict of each with no configuration is
# asserted by test_the_sweeps_history_holds_every_verdict.
_FILES = {
    # upstream respaces one gap, the tree holds the published spacing with words of its own
    # in two changes beside it: a REVERT that fused diff hunks would read as an EDIT
    "ws.py": (_BASE, _BASE.replace(", w05", ",  w05"),
              _BASE.replace("w05,", "w05, T,").replace("w02,", "w02, T0,")),
    "ws_edit.md": ("a  b c d\n", "a b c d\n", "a  X c d\n"),
    "lost.md": ("one two three\n", "one TWO three\n", "one two three\n"),
    "edit.md": ("one two three\n", "one TWO three\n", "one MINE three\n"),
    "kept.md": ("one two three\n", "one TWO three\n", "one TWO three\n"),
    "crlf.md": ("one\r\ntwo\r\n", "one\r\nTWO\r\n", "one\r\ntwo\r\n"),
    "dócs/ñ.md": ("uno dos\n", "uno DOS\n", "uno dos\n"),
}


def _sweep():
    """(key, value) pairs, each a value that changes some git command's output or what it
    runs; a path value is a file under the case's directory."""
    return [("diff.interHunkContext", "10"), ("diff.context", "9"), ("diff.algorithm", "minimal"),
            ("diff.algorithm", "patience"), ("diff.algorithm", "histogram"),
            ("diff.indentHeuristic", "false"), ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"), ("diff.relative", "true"),
            ("diff.suppressBlankEmpty", "true"), ("diff.colorMoved", "zebra"),
            ("diff.external", "false"), ("diff.renames", "copies"),
            ("core.quotePath", "false"), ("color.ui", "always"), ("color.diff", "always"),
            ("core.autocrlf", "true"), ("core.autocrlf", "input"), ("core.safecrlf", "true"),
            ("core.eol", "crlf"), ("core.whitespace", "cr-at-eol"),
            ("core.bigFileThreshold", "1"), ("core.attributesFile", "attributes"),
            ("core.excludesFile", "ignore"), ("merge.conflictStyle", "zdiff3"),
            ("log.showSignature", "true"), ("i18n.logOutputEncoding", "ISO-8859-1"),
            ("log.decorate", "full")]


_WHERE = ("repository", "global", "system", "environment")


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    """(history, release tree) over _FILES, built under isolated git."""
    with pytest.MonkeyPatch.context() as mp:
        import conftest
        for key, value in conftest.ISOLATED_GIT_ENV.items():
            mp.setenv(key, value)
        mp.delenv("GIT_DIR", raising=False)
        tmp = tmp_path_factory.mktemp("history")
        h = revert_shapes.History(str(tmp / "h"), PT)
        h.release({path: sides[0] for path, sides in _FILES.items()})
        h.land("push")
        h.upstream({path: sides[1] for path, sides in _FILES.items()}, "Ändern: a contribution")
        with open(os.path.join(h.root, "untracked.txt"), "w", encoding="utf-8") as f:
            f.write("not added\n")
        dest = h.tree(str(tmp / "dest"), {path: sides[2] for path, sides in _FILES.items()})
        yield h, dest


def _observe(h, dest, monkeypatch) -> dict:
    """Every check's output on the history: check 3b's problems (their digest included), the
    listings check 1 and the name review read, and the leak scan's working-tree files
    and blobs."""
    monkeypatch.setattr(LS, "_ROOT", h.root)
    files = LS._files(None)
    return {"problems": PT.check_upstream_sync(dest, "up", h.root),
            "listing": PT._ls_tree("up", h.root), "entries": PT._blob_entries("up", h.root),
            "words": NR._read_rev("up", h.root), "files": files, "blobs": dict(LS._BLOBS)}


@pytest.fixture(scope="module")
def default(history):
    with pytest.MonkeyPatch.context() as mp:
        import conftest
        for key, value in conftest.ISOLATED_GIT_ENV.items():
            mp.setenv(key, value)
        mp.setattr(LS.proctree, "run", _direct)
        yield _observe(*history, mp)


def test_the_sweeps_history_holds_every_verdict(default):
    """The default observation the sweep compares against holds each verdict, so a key that
    changes one cannot pass unseen."""
    shown = "\n".join(default["problems"])
    assert "ws.py undoes an upstream change" in shown
    assert "lost.md" in shown and "crlf.md" in shown and "dócs/ñ.md" in shown
    assert "ws_edit.md" in shown and "edit.md (" in shown and "kept.md" not in shown
    assert "Ändern" in shown
    assert "approve-conflicts=" in shown
    assert "untracked.txt" in default["files"]
    assert "dócs/ñ.md" in default["entries"]


def _configure(where: str, key: str, value: str, h, tmp_path, monkeypatch) -> None:
    if where == "repository":
        revert_shapes.git(h.root, "config", key, value)
        return
    if where == "environment":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", key)
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", value)
        return
    config = tmp_path / "gitconfig"
    section, name = key.split(".")
    quoted = value.replace("\\", "\\\\").replace('"', '\\"')
    config.write_text(f'[{section}]\n\t{name} = "{quoted}"\n', encoding="utf-8")
    for variable in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.delenv(variable, raising=False)
    if where == "global":
        _plant_global(config, tmp_path, monkeypatch)
    else:
        _plant_system(config, tmp_path, monkeypatch)


def _plant_global(config, tmp_path, monkeypatch) -> None:
    """`config` where git reads a global configuration with no variable naming one: as
    $HOME/.gitconfig and as $XDG_CONFIG_HOME/git/config."""
    home, xdg = tmp_path / "home", tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    home.mkdir()
    shutil.copyfile(config, home / ".gitconfig")
    shutil.copyfile(config, xdg / "git" / "config")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))


def _plant_system(config, tmp_path, monkeypatch) -> None:
    """`config` where git reads a system configuration through variables the wrapper keeps:
    on Windows %PROGRAMDATA%\\Git\\config; elsewhere a git on PATH that runs the real one with
    `config` as its system configuration unless the caller names one, as a git built with
    that file as its system configuration reads it."""
    if sys.platform == "win32":
        (tmp_path / "Git").mkdir()
        shutil.copyfile(config, tmp_path / "Git" / "config")
        monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
        return
    real = shutil.which("git")
    assert real
    shim = tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\n[ -n "${{GIT_CONFIG_SYSTEM+x}}" ] || '
                    f"GIT_CONFIG_SYSTEM={shlex.quote(str(config))}\n"
                    f'export GIT_CONFIG_SYSTEM\nexec {shlex.quote(real)} "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.usefixtures("direct")
@pytest.mark.parametrize("where", _WHERE)
@pytest.mark.parametrize("key,value", _sweep())
def test_a_git_configuration_key_changes_no_verdict(history, default, where, key, value,
                                                    tmp_path, monkeypatch):
    _configured_observation_is_default(history, default, where, key, value, tmp_path,
                                       monkeypatch)


@pytest.mark.parametrize("where", ("repository", "global"))
def test_check_3b_reads_no_configuration_through_its_own_runs(history, default, where,
                                                              tmp_path, monkeypatch):
    """The sweep's case of fused diff hunks, through proctree.run itself."""
    _configured_observation_is_default(history, default, where, "diff.interHunkContext", "10",
                                       tmp_path, monkeypatch)


def _configured_observation_is_default(history, default, where, key, value, tmp_path,
                                       monkeypatch):
    h, dest = history
    (tmp_path / "attributes").write_text("* binary -diff -merge\n", encoding="utf-8")
    (tmp_path / "ignore").write_text("*\n", encoding="utf-8")
    if value in ("attributes", "ignore"):
        value = str(tmp_path / value)
    _configure(where, key, value, h, tmp_path, monkeypatch)
    try:
        assert _observe(h, dest, monkeypatch) == default
    finally:
        if where == "repository":
            revert_shapes.git(h.root, "config", "--unset-all", key)


@pytest.mark.usefixtures("direct")
@pytest.mark.parametrize("variable,value", [("GIT_DIFF_OPTS", "--unified=5"),
                                            ("GIT_EXTERNAL_DIFF", "false"),
                                            ("GIT_CONFIG_PARAMETERS", "'diff.interhunkcontext=10'")])
def test_a_git_environment_variable_changes_no_verdict(history, default, variable, value,
                                                       monkeypatch):
    monkeypatch.setenv(variable, value)
    assert _observe(*history, monkeypatch) == default


def test_every_git_call_of_the_release_tools_is_isolated():
    """No release tool starts git but through leak_scan.git."""
    tools = os.path.dirname(os.path.abspath(LS.__file__))
    for name in ("leak_scan.py", "publish_tree.py", "name_review.py"):
        with open(os.path.join(tools, name), encoding="utf-8") as f:
            source = f.read()
        calls = source.count('proctree.run(["git"')
        assert calls == (1 if name == "leak_scan.py" else 0), name


@pytest.mark.parametrize("where", ("global", "system"))
def test_the_wrapper_reads_no_global_or_system_configuration(history, where, tmp_path,
                                                             monkeypatch):
    """A key planted where git reads a global or system configuration unaided is read by a
    plain git and not by leak_scan.git, which names the null device for both."""
    h, _dest = history
    _configure(where, "planted.key", "seen", h, tmp_path, monkeypatch)
    plain = subprocess.run(["git", "config", "--get", "planted.key"], cwd=h.root,
                           capture_output=True, text=True)
    if plain.stdout.strip() != "seen" and sys.platform == "win32":
        pytest.skip("this git reads no configuration from %PROGRAMDATA%")
    assert plain.stdout.strip() == "seen"
    got = LS.git(["config", "--get", "planted.key"], h.root)
    assert (got.returncode, got.out) == (1, "")


@pytest.mark.usefixtures("direct")
@pytest.mark.parametrize("how", ("grafts", "shallow", "replace"))
def test_a_graft_or_a_replace_ref_changes_no_verdict(history, default, how, monkeypatch):
    """A graft in info/grafts, a shallow file or a replace ref that makes upstream's head a
    root commit leaves every check's output as it is: git reads the trees as committed."""
    h, dest = history
    head = revert_shapes.git(h.root, "rev-parse", "up").strip()
    planted = {"grafts": os.path.join(h.root, ".git", "info", "grafts"),
               "shallow": os.path.join(h.root, ".git", "shallow")}.get(how)
    if planted:
        os.makedirs(os.path.dirname(planted), exist_ok=True)
        with open(planted, "w", encoding="utf-8") as f:
            f.write(f"{head}\n")
    else:
        revert_shapes.git(h.root, "replace", "--graft", head)
    try:
        assert _observe(h, dest, monkeypatch) == default
    finally:
        if planted:
            os.remove(planted)
        else:
            revert_shapes.git(h.root, "replace", "-d", head)
