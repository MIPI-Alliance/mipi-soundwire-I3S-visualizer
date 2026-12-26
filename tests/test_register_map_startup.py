"""The start-up register map: `$SWI3S_REGISTERS` is resolved at first use, in each front end,
and whatever it names, the app starts. A value that does not name a readable register map
gives one note naming the variable, the bundled map is used, and the note reaches the Main
Window's Import warnings once, whoever resolved the map first; nothing goes to Python's
warnings. Each case runs in a child process, where nothing has resolved the map yet.
"""
import json
import ntpath
import os
import posixpath
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BUNDLED = json.loads((ROOT / "data" / "registers.json").read_text(encoding="utf-8"))
BUNDLED_BLOCKS = len(BUNDLED["blocks"])


def _array(first) -> str:
    """The bundled map with the first array register's `first` replaced by the literal."""
    text = (ROOT / "data" / "registers.json").read_text(encoding="utf-8")
    return text.replace('"first":0', f'"first":{first}', 1)


# kind -> (what to write at the path, or None for no file / a directory, readable?)
KINDS = {
    "missing": (None, False),
    "directory": ("<dir>", False),
    "empty": ("", False),
    "not-json": ("{not json", False),
    "json-list": ("[1, 2]", False),
    "json-string": ('"abc"', False),
    "empty-object": ("{}", False),
    "blocks-not-a-list": ('{"blocks": 5}', False),
    "block-without-name": ('{"blocks": [{"registers": []}]}', False),
    "array-first-infinity": (_array("Infinity"), True),
    "array-first-1e400": (_array("1e400"), True),
    "array-first-4301-digits": (_array("9" * 4301), True),
    "valid-copy": ((ROOT / "data" / "registers.json").read_text(encoding="utf-8"), True),
}

_CHILD = r"""
import json, sys, warnings
warnings.simplefilter("always")
caught = []
warnings.showwarning = lambda m, *a, **k: caught.append(str(m))
entry = sys.argv[1]
out = {"exc": None}
try:
    if entry == "default":
        from swi3s_studio.model.registers import RegisterMap
        out["blocks"] = len(RegisterMap.default().blocks)
    elif entry == "session-first":
        from swi3s_studio import import_notes
        from swi3s_studio.analysis import port_status
        with import_notes.collect() as notes:
            port_status._register_map()
        out["capture_notes"] = [n.message for n in notes]
    if entry in ("mainwindow", "session-first"):
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        from swi3s_studio.ui.main_window import MainWindow
        win = MainWindow()
        out["shown"] = [n.message for d in win.import_warning_dialogs() for n in d.warnings]
        out["blocks"] = len(win._rmap.blocks)
    from swi3s_studio.model.registers import RegisterMap
    out["notes"] = list(RegisterMap.default_notes())
except BaseException as e:
    out["exc"] = f"{type(e).__name__}: {e}"
out["python_warnings"] = [w for w in caught if "SWI3S_REGISTERS" in w]
print("RESULT" + json.dumps(out))
"""


def _home(folder) -> dict[str, str]:
    """The environment that makes `folder` the home `~` expands to: HOME on POSIX, USERPROFILE
    on Windows."""
    return {"HOME": str(folder), "USERPROFILE": str(folder)}


def _run(tmp_path, kind, entry, home=False):
    body, _readable = KINDS[kind]
    path = tmp_path / "regs.json"
    if body == "<dir>":
        path.mkdir()
    elif body is not None:
        path.write_text(body, encoding="utf-8")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", **_home(tmp_path),
               SWI3S_REGISTERS="~/regs.json" if home else str(path),
               XDG_CONFIG_HOME=str(tmp_path / "cfg"))
    proc = subprocess.run([sys.executable, "-c", _CHILD, entry], cwd=str(ROOT), env=env,
                          capture_output=True, text=True, timeout=120)
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, proc.stderr[-2000:]
    return json.loads(line[len("RESULT"):])


@pytest.mark.parametrize("entry", ["default", "mainwindow"])
@pytest.mark.parametrize("kind", sorted(KINDS))
def test_override_kinds(tmp_path, kind, entry):
    out = _run(tmp_path, kind, entry)
    assert out["exc"] is None
    assert out["python_warnings"] == []
    readable = KINDS[kind][1]
    if kind == "valid-copy":
        assert out["notes"] == []
    else:
        assert len(out["notes"]) == 1 and "SWI3S_REGISTERS" in out["notes"][0], out["notes"]
    if not readable:
        assert out["blocks"] == BUNDLED_BLOCKS
    if entry == "mainwindow":
        assert out["shown"].count(out["notes"][0]) == 1 if out["notes"] else True


def test_a_home_relative_override_is_expanded(tmp_path):
    out = _run(tmp_path, "valid-copy", "default", home=True)
    assert out["exc"] is None and out["notes"] == [] and out["blocks"] == BUNDLED_BLOCKS


def test_the_home_a_child_gets_is_home_under_both_path_rules(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(name, raising=False)
    for name, value in _home(tmp_path).items():
        monkeypatch.setenv(name, value)
    assert posixpath.expanduser("~/regs.json") == ntpath.expanduser("~/regs.json") == \
        str(tmp_path) + "/regs.json"


def test_notes_reach_mainwindow_whoever_resolves_first(tmp_path):
    """A capture's decode resolving the map first keeps the note out of its own import notes;
    the Main Window still shows it once."""
    out = _run(tmp_path, "not-json", "session-first")
    assert out["exc"] is None
    assert not [n for n in out["capture_notes"] if "SWI3S_REGISTERS" in n]
    assert len(out["notes"]) == 1 and out["shown"].count(out["notes"][0]) == 1
