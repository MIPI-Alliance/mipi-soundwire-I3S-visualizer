# Packaging SWI3S Studio

Two artifacts: the **`swi3score`** native wheel (the C++ decode core) and the
**`swi3s-studio`** Python app on top of it. Build the core first.

## 1. Build / install the decode core

```bash
pip install ./native            # scikit-build-core + pybind11 -> swi3score wheel
# offline fallback (no PyPI), macOS and Linux: bash native/build_local.sh  (puts the .so at
# the repo root); on Windows use pip install ./native
```

## 2. Run from source

```bash
python3 -m pip install ./native # swi3score first
python3 -m pip install -e .     # installs deps + the console scripts
swi3s-studio                    # or:  python -m swi3s_studio.app --demo
```

`pyproject.toml` does not list `swi3score`, so the core is always installed first.
`swi3s-studio-cli` is the console script for headless use
(`-c config.csv -o model.json`). Its exit codes are 0 (done), 1 (an error) and 2 (the model
was written and contains a bus clash or a truncated DRQ). `swi3s-studio` is the GUI script,
which has no console on Windows.

`data/registers.json` is the single source of truth for the register map. The register map,
the example register maps (`data/regmaps/`), the demo workspaces File ▸ Open Demo Capture
applies (`data/demos/*.swi3s`) and the User Guide are read from the layout the running app came
from (`paths.data_file`): a bundle's own folder, the checkout, or the install's
`share/swi3s-studio/` under the data directory of the install scheme that holds the package
(system, user, `--prefix`, a virtual environment, a distribution's local scheme); for
`--target`, whatever the target's path, the `share/swi3s-studio/` below the target that its
install record names. A layout
that does not hold a file is reported as missing; no other location is tried. `$SWI3S_REGISTERS`, when set, names the register map
instead. The map is resolved when it is first used, not at import; `~` in `$SWI3S_REGISTERS` is
expanded. A `$SWI3S_REGISTERS` that does not name a readable register map (a file that is not a
regular file, is over 16 MiB or is not a JSON map) is listed in the Import warnings window at
start-up, and the bundled map is used; a damaged block, register or field of a map that reads is
listed and skipped.

A wheel (`pip install .`) carries only what `[tool.setuptools]` names: the packages, the
theme's icons (`package-data`, `ui/assets/*.svg`), and, as `data-files` installed under
`share/swi3s-studio/` in the checkout's own layout, the register data, every file of
`data/regmaps/` and `data/demos/`, and `docs/USER_GUIDE.md`. A data folder holds no subfolder.
Each data file is named in `data-files` (no wildcard, so a checkout path holding glob
characters builds the same wheel); `tests/test_release_gate.py` fails while a file of
`data/regmaps/` or `data/demos/` is not named.
A new file read from beside a module needs a `package-data` glob;
`tests/test_release_gate.py` fails until it has one.

## 3. Standalone desktop bundle (PyInstaller)

Build in a new virtual environment made from the reviewed interpreter, with every distribution
pinned by `tools/bundle_constraints.txt`. The reviewed interpreter is a python-build-standalone
build: each interpreter entry in `tools/bundle_review.toml` is its version, and the entry's
fingerprint comment names the release it was read from. First download that release's
`install_only_stripped` archive for the platform and extract it; `EXTRACTED` below is the
folder it was extracted into, which holds `python/`. uv makes the environment from that
interpreter and installs into it. The environment is driven by path, so no activation and no
particular shell is needed. macOS and Linux (any shell):

```sh
uv venv --python EXTRACTED/python/bin/python3.11 build-env
uv pip install --python build-env -c tools/bundle_constraints.txt -r requirements.txt ./native pyinstaller
build-env/bin/python -m PyInstaller swi3s-studio.spec
```

On Linux the extracted interpreter's build configuration names `clang` and `clang++` as its C
and C++ compilers. Where they are not installed, give the decode core's build the system's
compilers: `CC=gcc CXX=g++ uv pip install --python build-env …`, the same command as above.

Windows (Command Prompt or PowerShell):

```bat
uv venv --python EXTRACTED\python\python.exe build-env
uv pip install --python build-env -c tools/bundle_constraints.txt -r requirements.txt ./native pyinstaller
build-env\Scripts\python -m PyInstaller swi3s-studio.spec
```

macOS produces `dist/SWI3S Studio.app`; Windows and Linux produce `dist/SWI3S Studio/` with the
executable inside.

The bundle build stops on an interpreter whose installation fingerprint the review record does
not hold. An interpreter uv installs itself is not the extracted archive, and its fingerprint
differs even at the same version, so the environment is made from the extracted interpreter
only.

The spec is cross-platform: it wraps the build as a `.app` only on macOS (a plain
COLLECT folder on Windows/Linux) and is a GUI app (no console window on Windows).
It bundles the app, the `swi3score` extension (`.pyd`/`.so`/`.dylib`), and the data files a
wheel carries, read from the same `[tool.setuptools]` tables and kept at their checkout paths:
`data/registers.json`, `data/demos/`, the example register maps (`data/regmaps/`), the User
Guide (`docs/USER_GUIDE.md`) and the UI assets (`swi3s_studio/ui/assets/`).

The bundle ships `LICENSE.md` and a `licenses/` directory holding the notices of everything it
contains. `tools/bundle_notices.py` attributes each file the bundle ships to its owner: the
app, the interpreter, PyInstaller (whose loader is in every bundle), or the installed
distribution whose RECORD lists it. Each owner ships the notice set recorded for it in
`tools/bundle_review.toml`: a distribution's declared licence files (every file under its
`dist-info/licenses/` and every `License-File` it names), any notice file the review found
undeclared (`also`), and the notices held in `data/licenses/` for code its own files do not
name (`held`). For the interpreter, that is its licence and the notices the record names for
it. A Qt for Python wheel ships none of its own licence files (`declared = false`): its notices
are `data/licenses/Qt-for-Python/`, and the FFmpeg notice (`data/licenses/FFmpeg/`) ships when
a collected file belongs to the FFmpeg component of the record's `[qt]` table.

The build stops, naming each, on a file with no owner, on an owner whose identity the record
does not hold, on a distribution file changed since it was installed, on a RECORD line without
a hash, on a declared or reviewed notice that is not installed or does not hash to its RECORD
line, on a `License-File` entry that is absolute or has a `..` part, and on an owner whose
notice set is empty without a reviewed reason (`no_notice`). An owner's identity is its content: a
distribution's RECORD rows (`payload fingerprint`), and an interpreter's every file, read
independently of where it is installed (`installation fingerprint`); a decode core built here
is identified by `native/pyproject.toml`'s version. A distribution or interpreter the record
does not hold stops the build, whatever else the environment holds: a platform is buildable
once its interpreter and wheels are reviewed there.

A build reads its distributions from the site directories the build interpreter imports from
(a virtual environment's base interpreter's are not among them unless the environment includes
them), never from the checkout or `PYTHONPATH`: a decode core built at the checkout root (`native/build_local.sh`)
stops the build, naming it. Each line of `requirements.txt` is read with the requirement
grammar; a line it rejects, or a requirement that is not installed, stops the build.

Each Qt file the bundle collects is shipped or left out by the verdict the record's `[qt]`
table gives its module, plugin, QML folder or translation catalogue (`qt_key`), named the same
way on every platform from the path the wheel's RECORD writes; a Qt wheel's dist-info files are
reviewed as one, `files/dist-info`, except its licence files (`<dist-info>/licenses/`), which
are `files/dist-info-licenses` and left out. A Qt file with no verdict stops the build.

A collected library under a directory the operating system provides its libraries in (the
system and Windows directories on Windows; `/usr/lib` and `/System/Library` on macOS; on Linux
the loader's trusted directories and the directories of its cache, except those under
`/usr/local` or `/opt`) is left to the host: it is not shipped, and the build prints it as a
run-time requirement of the bundle. This holds also where that directory lies under the
interpreter's root (an interpreter rooted at `/usr`). A directory for locally or separately installed software
(`/usr/local`, anything under `/opt`) is not a system location, whatever the loader's cache
lists: a library collected from there needs an owner like any other file.

`python3 tools/bundle_review.py` lists what a review must read for the running interpreter,
the installed closure and PyInstaller: each identity, its declared files, the third-party code
each native file holds (its inventory) and how the record covers it. A person reads it and
commits the record entries and the held texts. The `PySide6>=6.6` floor in `requirements.txt`
governs source installs, which redistribute no Qt.

The macOS bundle identifier is `io.github.mipi-alliance.swi3s-studio`, set by the
`bundle_identifier` argument of the spec's `BUNDLE` call. The bundle's version
(`CFBundleShortVersionString` and `CFBundleVersion`) is the package's `__version__`, which the
spec reads from `swi3s_studio/__init__.py` without importing the app.

Drop a `data/icon.ico` (Windows) or `data/icon.icns` (macOS) to give the bundle an icon —
the spec picks it up if present. (`briefcase` is an alternative if you prefer per-OS
installers.)

## 4. Cross-platform CI

`.github/workflows/ci.yml` builds the native core per OS and runs the headless suite;
`docs/DEVELOPMENT.md`, "CI", says what it runs and what it leaves to the local gate. It
builds no PyInstaller bundle: build one by hand (section 3).

The decode core is plain C++17 + pybind11, so it cross-compiles cleanly.
