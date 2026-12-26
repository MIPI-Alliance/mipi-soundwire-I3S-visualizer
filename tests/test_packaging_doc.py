"""docs/PACKAGING.md's bundle recipe: no activation and no shell-specific syntax, one block per
OS family driving the environment by path, every install pinned, and the interpreter the
review record names, made from its release's extracted archive; its by-path line runs in every
POSIX shell present; the spec's BUNDLE call sets the macOS bundle identifier section 3 names.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _blocks() -> dict[str, list[str]]:
    """The fenced blocks of section 3, by their info string."""
    text = (ROOT / "docs" / "PACKAGING.md").read_text(encoding="utf-8")
    section = text[text.index("## 3."):text.index("## 4.")]
    return {lang: body.strip().splitlines()
            for lang, body in re.findall(r"```(\w*)\n(.*?)```", section, re.S)}


def _record_versions() -> set[str]:
    data = tomllib.loads((ROOT / "tools" / "bundle_review.toml").read_text(encoding="utf-8"))
    return {name.split("-")[1] for name in data.get("interpreter", {})}


def test_the_bundle_recipe_runs_in_any_shell():
    blocks = _blocks()
    assert set(blocks) == {"sh", "bat"}, sorted(blocks)
    versions = _record_versions()
    assert versions, "the review record names no interpreter"
    for lang, layout in (("sh", "build-env/bin/python"), ("bat", "build-env\\Scripts\\python")):
        lines = blocks[lang]
        assert not [ln for ln in lines if "activate" in ln or ln.startswith((". ", "source "))]
        assert not [ln for ln in lines if "&&" in ln or ";" in ln]
        assert any(ln.startswith(layout + " -m PyInstaller swi3s-studio.spec") for ln in lines)
        installs = [ln for ln in lines if " install " in ln]
        assert installs and all("-c tools/bundle_constraints.txt" in ln for ln in installs)
        made = [re.search(r"--python (\S+) build-env$", ln) for ln in lines]
        assert {m.group(1) for m in made if m} == {_EXTRACTED[lang](v) for v in versions}


def _minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


_EXTRACTED = {"sh": lambda v: f"EXTRACTED/python/bin/python{_minor(v)}",
              "bat": lambda v: "EXTRACTED\\python\\python.exe"}


def test_the_bundle_recipe_uses_the_extracted_reviewed_release():
    """Section 3 makes the environment from the extracted install_only_stripped archive of
    the release the record's fingerprint comments name, and states no uv-installed route."""
    raw = (ROOT / "tools" / "bundle_review.toml").read_text(encoding="utf-8")
    interpreters = tomllib.loads(raw).get("interpreter", {})
    named = re.findall(r"^fingerprints = .*#\s*python-build-standalone \d+,", raw, re.M)
    assert interpreters and len(named) == len(interpreters), \
        "an interpreter entry's fingerprint comment names no release"
    text = (ROOT / "docs" / "PACKAGING.md").read_text(encoding="utf-8")
    section = " ".join(text[text.index("## 3."):text.index("## 4.")].split())
    assert "`install_only_stripped` archive" in section
    assert "`EXTRACTED` below is the folder it was extracted into" in section
    assert "UV_PYTHON_INSTALL_DIR" not in section
    assert not re.search(r"\buv python\b", section)
    assert "names `clang` and `clang++`" in section and "`CC=gcc CXX=g++ uv pip install" in section
    given = re.findall(r"--python (\S+)", section)
    assert given and all(a.strip("`").startswith(("EXTRACTED", "build-env")) for a in given), given


BUNDLE_ID = "io.github.mipi-alliance.swi3s-studio"


def test_the_spec_sets_the_bundle_identifier_the_doc_names():
    tree = ast.parse((ROOT / "swi3s-studio.spec").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "BUNDLE"]
    assert len(calls) == 1, len(calls)
    kwargs = {k.arg: k.value for k in calls[0].keywords}
    assert isinstance(kwargs.get("bundle_identifier"), ast.Constant)
    assert kwargs["bundle_identifier"].value == BUNDLE_ID
    text = (ROOT / "docs" / "PACKAGING.md").read_text(encoding="utf-8")
    section = " ".join(text[text.index("## 3."):text.index("## 4.")].split())
    assert f"macOS bundle identifier is `{BUNDLE_ID}`" in section


SHELLS = ["sh", "bash", "zsh", "dash", "csh", "tcsh"]


@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX block's shells")
@pytest.mark.parametrize("shell", SHELLS)
def test_the_posix_recipe_reaches_the_environment_by_path_in_each_shell(tmp_path, shell):
    """The POSIX block's PyInstaller line, with the spec replaced by a print of sys.prefix,
    runs the environment's interpreter in `shell`."""
    if shutil.which(shell) is None:
        pytest.skip(f"no {shell} here")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "build-env")],
                   check=True, capture_output=True)
    line = next(ln for ln in _blocks()["sh"] if "-m PyInstaller" in ln)
    probe = line.replace("-m PyInstaller swi3s-studio.spec",
                         "-c 'import sys; print(sys.prefix)'")
    got = subprocess.run([shell, "-c", probe], cwd=tmp_path, capture_output=True, text=True,
                         timeout=60, check=False)
    assert got.returncode == 0, got.stderr
    assert os.path.samefile(got.stdout.strip(), tmp_path / "build-env")
