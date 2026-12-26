#!/usr/bin/env python3
"""Install the app into a clean virtual environment and run it from outside the checkout.

    python3 tools/package_smoke.py             # build, install, run, check

The native core and the app are installed with pip into a new environment (as the README
says to), from a copy of the files a commit can carry (tracked, and untracked ones that are
not ignored) in a temporary directory: the copy omits build/, *.egg-info, ignored files and
files deleted from the working tree. What runs is the installed layout: the data files under
sys.prefix/share/swi3s-studio, the package from site-packages, and the console script. It then

  * runs `swi3s-studio-cli -c <config> -o <model.json>` and expects exit 0 and a bus model
    in the file: a JSON object with a positive row and column count and a non-empty bit map;
  * expects every data file the package names in [tool.setuptools.data-files] under
    share/swi3s-studio, and each entry to match a file in the checkout;
  * asks the installed interpreter where the register map, the demo workspaces and the
    register-map library resolve, and expects each under share/swi3s-studio, and expects
    every icon matched by [tool.setuptools.package-data] beside swi3s_studio/ui, and each
    icon glob to match an icon in the checkout.

Exit 0 is a pass; any problem is printed and exits 1. The environment is removed afterwards.
The tool takes no options: any argument is refused with exit 2 before anything is built.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import posixpath
import shutil
import sys
import tempfile
import tomllib

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import outcome  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file
import proctree  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG = os.path.join("visualizer_examples", "spec_figures",
                       "PDM_Streams_with_PHY_Tail_Bits_No_Sample_Grouping.csv")


def _matches(base: str, pattern: str) -> list[str]:
    """The files `pattern` ('/'-separated) matches below `base`, whatever characters `base`
    holds."""
    return [p for p in glob.glob(os.path.join(glob.escape(base), *pattern.split("/")))
            if os.path.isfile(p)]


def _data_table(root: str) -> dict[str, list[str]]:
    with open(os.path.join(root, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)["tool"]["setuptools"]["data-files"]


def data_files(root: str = _ROOT) -> list[str]:
    """The installed path, relative to sys.prefix, of every file the data-files table's globs
    match under `root`, in this platform's separators (the table writes '/')."""
    return sorted(os.path.join(*target.split("/"), os.path.basename(src))
                  for target, patterns in _data_table(root).items() for pattern in patterns
                  for src in _matches(root, pattern))


def unmatched_data_files(root: str = _ROOT) -> list[str]:
    """The data-files table's entries that match no file under `root`; each is a problem, so
    the data-file check never passes on an empty list."""
    return [pattern for patterns in _data_table(root).values() for pattern in patterns
            if not _matches(root, pattern)]


def missing_data_files(prefix: str, root: str = _ROOT) -> list[str]:
    """The data files of `root`'s pyproject.toml that are absent under `prefix`."""
    return [rel for rel in data_files(root) if not os.path.isfile(os.path.join(prefix, rel))]


# Run by the installed interpreter: where each data lookup resolves, and where the package is.
_PROBE = """
import json, os
from swi3s_studio import paths, workspace
from swi3s_studio.model import regmap_import
import swi3s_studio.ui
print(json.dumps({"registers": paths.data_file("data/registers.json"),
                  "demos": workspace.demo_dir(),
                  "regmaps": regmap_import.library_dir(),
                  "ui": os.path.dirname(swi3s_studio.ui.__file__)}))
"""


def icon_patterns(root: str = _ROOT) -> list[str]:
    """The [tool.setuptools.package-data] globs of swi3s_studio.ui."""
    with open(os.path.join(root, "pyproject.toml"), "rb") as f:
        return tomllib.load(f)["tool"]["setuptools"]["package-data"]["swi3s_studio.ui"]


def lookup_problems(found: dict[str, str], prefix: str, root: str = _ROOT) -> list[str]:
    """What the installed lookups got wrong. `found` is the probe's report: each data lookup
    must resolve under `prefix`/share/swi3s-studio, and every icon in the source package must
    be present beside the installed swi3s_studio.ui; an icon glob that matches nothing in the
    source package is a problem."""
    share = os.path.normcase(os.path.realpath(os.path.join(prefix, "share", "swi3s-studio")))
    problems = []
    for key in ("registers", "demos", "regmaps"):
        where = os.path.normcase(os.path.realpath(found.get(key) or ""))
        if not where.startswith(share + os.sep):
            problems.append(f"{key} resolves to {found.get(key)!r}, not under {share}")
    src_ui = os.path.join(root, "swi3s_studio", "ui")
    for pattern in icon_patterns(root):
        icons = _matches(src_ui, pattern)
        if not icons:
            problems.append(f"no icon in the source package matches {pattern}")
        for path in icons:
            rel = os.path.relpath(path, src_ui)
            if not os.path.isfile(os.path.join(found.get("ui", ""), rel)):
                problems.append(f"not installed beside swi3s_studio.ui: {rel}")
    return problems


def model_problem(path: str) -> str | None:
    """What is wrong with the bus model file at `path`, or None: it must be a JSON object with
    positive `num_rows` and `num_columns` and a non-empty `bits` map."""
    try:
        with open(path, encoding="utf-8") as f:
            model = json.load(f)
    except (OSError, ValueError) as e:
        return f"the model file does not read as JSON: {e}"
    if not isinstance(model, dict):
        return f"the model file holds a {type(model).__name__}, not a bus model object"
    for key in ("num_rows", "num_columns"):
        value = model.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return f"the model's {key} is {value!r}, not a positive count"
    if not isinstance(model.get("bits"), dict) or not model["bits"]:
        return "the model has no bits"
    return None


# What the copy without git leaves out: build output, at the copy root only, and never-source
# names at any depth.
COPY_ROOT_ONLY = ("build", "dist", "native/build")
COPY_NEVER = (".git", "__pycache__", "*.egg-info")


def copy_ignore(root: str):
    """A `shutil.copytree` ignore for a copy of `root` that leaves out `COPY_ROOT_ONLY` (paths
    relative to `root`) and any name matching `COPY_NEVER`."""
    def ignore(directory: str, names: list[str]) -> set[str]:
        rel = os.path.relpath(directory, root).replace(os.sep, "/")
        return {n for n in names
                if any(fnmatch.fnmatch(n, p) for p in COPY_NEVER)
                or posixpath.normpath(posixpath.join(rel, n)) in COPY_ROOT_ONLY}
    return ignore


def export_source(dest: str, root: str = _ROOT) -> None:
    """Copy `root`'s files a commit can carry (tracked, and untracked ones that are not
    ignored) to `dest`, at their working-tree content; a tracked file deleted from the working
    tree is left out. Outside a git checkout, the tree is copied without `COPY_ROOT_ONLY` at
    the root and `COPY_NEVER` at any depth."""
    try:
        listed = proctree.run(["git", "ls-files", "--cached", "--others",
                               "--exclude-standard", "-z"], cwd=root, capture=True)
    except FileNotFoundError:               # git is not installed
        listed = None
    if listed is None or listed.returncode != 0:
        shutil.copytree(root, dest, symlinks=True, ignore=copy_ignore(root))
        return
    for rel in sorted(set(listed.names())):
        src = os.path.join(root, rel)
        if not (os.path.isfile(src) or os.path.islink(src)):
            continue
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(src, target, follow_symlinks=False)


def _bin(venv: str, name: str) -> str:
    return os.path.join(venv, "Scripts" if os.name == "nt" else "bin", name)


def main(argv: list[str]) -> int:
    if argv:
        print("usage: python3 tools/package_smoke.py  (takes no options)", file=sys.stderr)
        return 2
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="swi3s-package-smoke-") as work:
        venv = os.path.join(work, "venv")
        source = os.path.join(work, "source")
        export_source(source)
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONUTF8"] = "1"       # the children write UTF-8, which is how their output is read
        steps = [[sys.executable, "-m", "venv", venv],
                 [_bin(venv, "python"), "-m", "pip", "install", os.path.join(source, "native")],
                 [_bin(venv, "python"), "-m", "pip", "install", source]]
        for cmd in steps:
            print("  " + " ".join(cmd))
            if proctree.run(cmd, cwd=work, env=env).returncode != 0:
                print("package-smoke: FAIL — an install step failed")
                return 1
        model = os.path.join(work, "model.json")
        run = proctree.run([_bin(venv, "swi3s-studio-cli"), "-c", os.path.join(_ROOT, _CONFIG),
                            "-o", model], cwd=work, env=env, capture=True)
        if run.returncode != 0 or not os.path.isfile(model):
            problems.append(f"swi3s-studio-cli exited {run.returncode}: "
                            f"{(run.out + run.err).strip()[-300:]}")
        elif model_problem(model):
            problems.append(f"swi3s-studio-cli: {model_problem(model)}")
        got = proctree.run([_bin(venv, "python"), "-c", "import sys; print(sys.prefix)"],
                           cwd=work, env=env, capture=True)
        prefix = got.out.strip()
        if got.returncode != 0 or not prefix:
            problems.append("the installed interpreter could not report sys.prefix: "
                            f"{(got.out + got.err).strip()[-300:]}")
        else:
            problems += [f"matches no file in the checkout: {pattern}"
                         for pattern in unmatched_data_files()]
            problems += [f"not installed under {prefix}: {rel}"
                         for rel in missing_data_files(prefix)]
            probe = proctree.run([_bin(venv, "python"), "-c", _PROBE], cwd=work, env=env,
                                 capture=True)
            try:
                problems += lookup_problems(json.loads(probe.out), prefix)
            except ValueError:
                problems.append(f"the installed interpreter's lookup probe failed: "
                                f"{(probe.out + probe.err).strip()[-300:]}")
    for p in problems:
        print(f"package-smoke: {p}")
    print("package-smoke: " + ("FAIL" if problems else "PASS"))
    return 1 if problems else 0


if __name__ == "__main__":
    outcome.tool_main(main)
