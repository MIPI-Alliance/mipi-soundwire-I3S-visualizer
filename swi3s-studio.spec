# PyInstaller spec for SWI3S Studio — cross-platform.
#   macOS:         produces "SWI3S Studio.app"
#   Windows/Linux: produces a "SWI3S Studio" folder with the executable inside
# Build with the recipe of docs/PACKAGING.md, section 3.
#
# The bundle holds the app, the swi3score decode core (installed from ./native), the data
# files under data/ and docs/, and licenses/: the notices of everything it ships.
# tools/bundle_notices.py decides what ships and whose notices go with it: every file has an
# owner, every owner has a reviewed entry in tools/bundle_review.toml, and the build stops,
# naming each, on a file with no owner, an owner the record does not hold, a distribution
# file changed since install and a Qt file with no verdict.
import ast
import importlib.util
import os
import sys

import PyInstaller

block_cipher = None
HERE = os.path.abspath(SPECPATH)
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")

_loader = importlib.util.spec_from_file_location(
    "bundle_notices", os.path.join(HERE, "tools", "bundle_notices.py"))
bn = importlib.util.module_from_spec(_loader)
sys.modules["bundle_notices"] = bn
_loader.loader.exec_module(bn)

# The data files pyproject.toml's [tool.setuptools] tables name, as a wheel carries them.
datas = bn.data_files(HERE)

env = bn.read_environment(HERE)
_problems = bn.requirement_problems(os.path.join(HERE, "requirements.txt"), env)
if _problems:
    raise SystemExit("; ".join(_problems))
review = bn.load_review(os.path.join(HERE, "tools", "bundle_review.toml"), HERE)

# The bundle's version: the package's __version__, read from its source without importing the
# app. macOS shows it as the bundle's version (CFBundleShortVersionString and CFBundleVersion).
def _package_version(root):
    path = os.path.join(root, "swi3s_studio", "__init__.py")
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    for node in tree.body:
        if (isinstance(node, ast.Assign)
                and [getattr(t, "id", None) for t in node.targets] == ["__version__"]):
            return ast.literal_eval(node.value)
    raise SystemExit(f"{path} assigns no __version__")


VERSION = _package_version(HERE)

# Optional app icon, if an asset is present (none is required to build).
_icon = os.path.join(HERE, "data", "icon.ico" if IS_WIN else "icon.icns")
icon = _icon if os.path.exists(_icon) else None

a = Analysis(
    [os.path.join("swi3s_studio", "__main__.py")],
    pathex=[HERE],
    binaries=[],
    datas=datas,
    hiddenimports=["swi3score"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    cipher=block_cipher,
)
plan = bn.plan({toc: getattr(a, toc) for toc in bn.TOCS}, env=env, review=review,
               workpath=workpath, app_files=[src for src, _dest in datas],
               unconditional=[PyInstaller.__file__])
if plan.problems:
    raise SystemExit("; ".join(plan.problems))
if plan.host:
    print("left to the host (a run-time requirement of the bundle): " + ", ".join(plan.host))
a.pure, a.zipped_data, a.scripts, a.binaries, a.datas = (plan.keep[toc] for toc in bn.TOCS)
a.datas += [(dest, src, "DATA") for src, dest in plan.notices]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="SWI3S Studio",
          console=False, icon=icon)            # console=False → GUI app (no console on Windows)
coll = COLLECT(exe, a.binaries, a.datas, name="SWI3S Studio")

# Wrap the COLLECT as a macOS .app only on macOS; BUNDLE does nothing on other
# platforms, where the COLLECT folder (containing the "SWI3S Studio" executable) is
# itself the distributable.
if IS_MAC:
    app = BUNDLE(coll, name="SWI3S Studio.app", icon=icon,
                 bundle_identifier="io.github.mipi-alliance.swi3s-studio",
                 version=VERSION, info_plist={"CFBundleVersion": VERSION})
