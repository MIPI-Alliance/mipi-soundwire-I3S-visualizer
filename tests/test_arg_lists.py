"""A child takes a list of any length. `tools/proctree.arg_file` hands it the list in a file,
and each tool that passes a child a list growing with the checkout or the run (changed_tests'
test files, exception_paths' and diagram_cover's tests, native_coverage's process profiles)
passes it so: its command line holds the file's name, not the list.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_ROOT, "tools"))
import changed_tests  # noqa: E402
import diagram_cover  # noqa: E402
import exception_paths  # noqa: E402
import native_coverage  # noqa: E402
import proctree  # noqa: E402

# Windows' cap on a command line, in characters.
_WINDOWS_LIMIT = 32767

_DUMP = """import json, os, pytest
def pytest_configure(config):
    with open(os.environ["ARGS_OUT"], "w", encoding="utf-8") as f:
        json.dump(config.args, f)
    pytest.exit("listed", returncode=0)
"""


def test_pytest_reads_a_list_past_every_command_lines_limit_whole(tmp_path):
    """8 MB of arguments, past a command line's limit on each platform (Windows' 32,767
    characters, macOS's 1 MiB, Linux's at most 6 MiB), reach pytest whole through `@path`."""
    listed = [f"item{i:05d}-{'é' * 1000}" for i in range(4000)]
    assert sum(len(a.encode()) + 1 for a in listed) > 8 * 10 ** 6
    (tmp_path / "argsdump.py").write_text(_DUMP, encoding="utf-8")
    out = tmp_path / "args.json"
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env.update(PYTHONPATH=str(tmp_path), PYTHONUTF8="1", ARGS_OUT=str(out))
    with proctree.arg_file(listed) as path:
        r = subprocess.run([sys.executable, "-m", "pytest", "-p", "argsdump", "-p",
                            "no:cacheprovider", f"@{path}"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    assert json.loads(out.read_text(encoding="utf-8")) == listed
    assert not os.path.exists(path)


def test_pytest_refuses_a_version_that_cannot_read_a_list_file():
    """pyproject's pytest `minversion` is requirements-dev's pytest floor, the first version
    that reads `@path`."""
    import tomllib
    with open(os.path.join(_ROOT, "pyproject.toml"), "rb") as f:
        settings = tomllib.load(f)["tool"]["pytest"]["ini_options"]
    with open(os.path.join(_ROOT, "requirements-dev.txt"), encoding="utf-8") as f:
        floor = re.search(r"^pytest>=([0-9.]+)", f.read(), re.MULTILINE)
    assert floor is not None and settings.get("minversion") == floor.group(1) == "8.2"


@pytest.mark.parametrize("arg", ["a\nb", "a\rb"])
def test_an_argument_holding_a_line_break_is_refused(arg):
    with pytest.raises(ValueError, match="line break"), proctree.arg_file(["ok", arg]):
        pass


def _profdata_lists(path: str) -> list[str]:
    """The files llvm-profdata reads from the `--input-files` list at `path`, by its rules:
    each line trimmed of surrounding whitespace, a line starting with `#` skipped, a line
    holding a comma read as `<weight>,<file>` split at the first comma, where the weight is a
    positive integer."""
    with open(path, encoding="utf-8") as f:
        lines = [line for line in f.read().split("\n") if line]
    files = []
    for line in lines:
        entry = line.strip(" \t\v\f\r")
        if entry.startswith("#"):
            continue
        weight, comma, name = entry.partition(",")
        if comma and not (re.fullmatch("[0-9]+", weight) and int(weight) >= 1):
            raise ValueError("input weight must be a positive integer")
        files.append(name if comma else entry)
    return files


def _listed(argv: list[str]) -> list[str] | None:
    """The list the argument file `argv` names holds, as the child reads it, or None when it
    names none."""
    for a in argv:
        if a.startswith("@") and os.path.isfile(a[1:]):
            with open(a[1:], encoding="utf-8") as f:
                return f.read().splitlines()
        path = a.partition("--input-files=")[2]
        if path and os.path.isfile(path):
            return _profdata_lists(path)
    return None


@pytest.fixture
def runs(monkeypatch):
    """Each command line a tool starts, with the list its argument file holds."""
    seen: list[tuple[list[str], list[str] | None]] = []

    def run(argv, **_kw):
        seen.append((list(argv), _listed(argv)))
        return proctree.Run(list(argv), 0, "", "", False)
    monkeypatch.setattr(proctree, "run", run)
    return seen


def _long(n: int = 60) -> list[str]:
    return [f"tests/test_{i:03d}_{'x' * 600}.py" for i in range(n)]


def _changed_tests(tmp_path, monkeypatch, listed):
    monkeypatch.setattr(changed_tests, "changed_files", lambda base: ["swi3s_studio/x.py"])
    monkeypatch.setattr(changed_tests, "_selection",
                        lambda paths: ({"swi3s_studio/x.py": set(listed)}, {}))
    changed_tests.main(["--run", "-n", "1"])


def _exception_paths(tmp_path, monkeypatch, listed):
    exception_paths.measure(listed, str(tmp_path / "rc"), str(tmp_path / "data"), "1")


def _diagram_cover(tmp_path, monkeypatch, listed):
    diagram_cover._run(str(tmp_path), "rest", "not perf", listed)


def _native_coverage(tmp_path, monkeypatch, listed):
    work = tmp_path / "work"
    work.mkdir()
    for name in listed:
        (work / name).write_bytes(b"")
    listed[:] = [str(work / n) for n in listed]
    native_coverage._measure(str(tmp_path / "out"), str(work), "clang++", ["llvm-profdata"],
                             ["llvm-cov"])


# Each file's path within Windows' 260 characters.
_PROFILES = [f"prof-{i:03d}-{'x' * 30}.profraw" for i in range(500)]


@pytest.mark.parametrize("tool, listed", [
    (_changed_tests, _long()), (_exception_paths, _long()), (_diagram_cover, _long()),
    (_native_coverage, _PROFILES)],
    ids=["changed_tests", "exception_paths", "diagram_cover", "native_coverage"])
def test_a_tool_passes_its_list_in_a_file(tmp_path, monkeypatch, runs, tool, listed):
    """The list, past Windows' limit, reaches the child whole in the file; no command line the
    tool starts comes near the limit."""
    listed = list(listed)
    tool(tmp_path, monkeypatch, listed)
    assert sum(len(a) + 1 for a in listed) > _WINDOWS_LIMIT
    assert [sorted(got) for _argv, got in runs if got is not None] == [sorted(listed)]
    assert all(sum(len(a) + 1 for a in argv) < _WINDOWS_LIMIT // 8 for argv, _got in runs)


def _function_names_by_profdata(profdata: list[str]):
    """A reader of an `--input-files` list: the functions llvm-profdata merges from it."""
    def read(listed: str, cwd: str) -> set[str]:
        merged = os.path.join(cwd, "merged.profdata")
        merge = subprocess.run(profdata + ["merge", "-sparse", f"--input-files={listed}", "-o",
                                           merged], cwd=cwd, capture_output=True, text=True)
        assert merge.returncode == 0, merge.stderr
        show = subprocess.run(profdata + ["show", "--all-functions", merged], cwd=cwd,
                              capture_output=True, text=True, check=True)
        return set(re.findall(r"^  (f\d+):$", show.stdout, re.MULTILINE))
    return read


def _function_names_by_stand_in(listed: str, cwd: str) -> set[str]:
    """A reader of an `--input-files` list: the function each listed text profile names, the
    files found by llvm-profdata's rules (`_profdata_lists`)."""
    names = set()
    for name in _profdata_lists(listed):
        with open(os.path.join(cwd, name), encoding="utf-8") as f:
            names.add(f.readline().strip())
    return names


@pytest.mark.parametrize("reader", ["llvm-profdata", "stand-in"])
@pytest.mark.parametrize("work", ["a,b", "#x"], ids=["comma", "hash"])
def test_llvm_profdata_reads_every_profile_native_coverage_lists(tmp_path, monkeypatch, reader,
                                                                   work):
    """Every process profile native_coverage lists is read, from a directory whose path holds
    a comma (an absolute path) or starts with `#` (a relative one)."""
    if reader == "llvm-profdata":
        profdata = native_coverage._llvm("llvm-profdata")
        if profdata is None:
            pytest.skip("llvm-profdata is not installed here; the stand-in reads the list")
        read = _function_names_by_profdata(profdata)
    else:
        read = _function_names_by_stand_in
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(native_coverage, "_ROOT", str(tmp_path))
    directory = str(tmp_path / work) if work == "a,b" else work
    os.mkdir(directory)
    expected = {f"f{i}" for i in range(3)}
    for i in range(3):
        with open(os.path.join(directory, f"prof-{i}.profraw"), "w", encoding="utf-8") as f:
            f.write(f"f{i}\n{i + 1}\n1\n{i + 5}\n")
    got: list[set[str]] = []

    def run(argv, cwd, **_kw):
        if "merge" in argv:
            got.append(read(next(a for a in argv if a.startswith("--input-files="))
                            .partition("=")[2], cwd))
        return proctree.Run(list(argv), 0, "", "", False)
    monkeypatch.setattr(proctree, "run", run)
    native_coverage._measure(str(tmp_path / "out"), directory, "clang++", ["llvm-profdata"],
                             ["llvm-cov"])
    assert got == [expected]
