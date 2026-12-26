"""The tools' failure paths, each driven by injecting the failure at the call that meets it:
a child's output or exit (`proctree.run`), or a process that is gone (`psutil`)."""
from __future__ import annotations

import os
import sys

import psutil
import pytest
from conftest import load_tool

sys.path.append(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "tools"))
import proctree  # noqa: E402


def _child(argv, code=0, out="", err=""):
    return proctree.Run(list(argv), code, out, err, False)


@pytest.mark.parametrize("out,err,says", [
    ("", "/venv/bin/python: No module named mypy\n", "mypy is not installed"),
    ("", "usage: mypy [-h]\n", "mypy is not installed"),
    ("/venv/lib/stubs/x.pyi:3: error: invalid syntax\n", "", "OUTSIDE swi3s_studio")],
    ids=["no-module", "usage", "an-error-outside-the-package"])
def test_mypy_that_is_missing_or_fails_outside_the_package_exits_two(monkeypatch, capsys, out,
                                                                     err, says):
    mg = load_tool("mypy_gate")
    monkeypatch.setattr(mg.proctree, "run", lambda argv, **kw: _child(argv, 1, out, err))
    with pytest.raises(SystemExit) as stop:
        mg._run_mypy_on("darwin")
    assert stop.value.code == 2 and says in capsys.readouterr().err


@pytest.mark.parametrize("probe", ["", "not json", "{\"a\": "], ids=["empty", "text", "cut"])
def test_package_smoke_names_a_lookup_probe_that_wrote_no_json(monkeypatch, capsys, probe):
    ps = load_tool("package_smoke")

    def run(argv, **kw):
        if "-o" in argv:                                  # the CLI writes its model file
            with open(argv[argv.index("-o") + 1], "w", encoding="utf-8") as f:
                f.write("{}")
        if argv[-1] == ps._PROBE:
            return _child(argv, 1, probe, "Traceback: boom")
        return _child(argv, 0, "/prefix\n")
    monkeypatch.setattr(ps.proctree, "run", run)
    monkeypatch.setattr(ps, "export_source", lambda dst: None)
    monkeypatch.setattr(ps, "model_problem", lambda path: None)
    monkeypatch.setattr(ps, "missing_data_files", lambda prefix: [])
    assert ps.main([]) == 1
    out = capsys.readouterr().out
    assert "lookup probe failed" in out and "boom" in out


@pytest.mark.parametrize("code", [1, 2, 5])
def test_the_test_report_stops_when_the_suite_fails(monkeypatch, tmp_path, code):
    tr = load_tool("test_report")
    monkeypatch.setattr(tr.proctree, "run", lambda argv, **kw: _child(argv, code))
    with pytest.raises(SystemExit) as stop:
        tr._run_suite(str(tmp_path / ".coverage"))
    assert stop.value.code == f"the suite failed (exit {code}); no report"


class _Gone:
    """A process psutil can no longer read."""
    pid = 999_999

    def __init__(self, error):
        self._error = error

    def status(self):
        raise self._error

    def is_running(self):
        return True


_GONE = [psutil.NoSuchProcess(999_999), psutil.AccessDenied(999_999),
         psutil.ZombieProcess(999_999)]


@pytest.mark.parametrize("error", _GONE, ids=lambda e: type(e).__name__)
def test_a_process_psutil_cannot_read_is_not_alive_and_a_held_child_has_exited(error):
    class Child:
        returncode = None

    assert proctree._alive(_Gone(error)) is False
    assert proctree._exited(Child(), _Gone(error)) is True
