"""tools/outcome.py and its adopters: every check ends with one of four named outcomes, every
child exit becomes an outcome through one table, and a run's exit status is the verdict of
its outcomes (docs/TESTING.md §1.1)."""
from __future__ import annotations

import importlib
import itertools
import os
import re
import sys
import sysconfig

import pytest
from conftest import load_tool, write_junit_report

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(_ROOT, "tools"))
import outcome  # noqa: E402
import proctree  # noqa: E402
from outcome import Outcome, Result  # noqa: E402

_COMMIT_CHECKS = ["native", "suite", "perf", "ruff", "mypy", "mypy-typed", "leaks", "screenshots"]
_EXCEPTIONS = [ValueError, TypeError, KeyError, IndexError, AttributeError, OSError,
               FileNotFoundError, RuntimeError, ZeroDivisionError, AssertionError]
_FUNCTIONS = {"native": "check_native", "suite": "check_suite", "perf": "check_pytest",
              "ruff": "check_tool", "mypy": "check_mypy", "mypy-typed": "check_mypy_typed",
              "leaks": "check_leaks", "screenshots": "check_screenshots",
              "diagram-cover": "check_diagram_cover", "single-process": "check_pytest",
              "native-coverage": "check_native_coverage", "native-cpp": "check_native_cpp",
              "exception-paths": "check_exception_paths"}


def _gate(monkeypatch, argv, results: dict[str, object]):
    """gate.main() on `argv` with each check stubbed to return its Result in `results` (or
    raise it); the exit status and the names of the checks that ran."""
    g = load_tool("gate")
    ran: list[str] = []

    def stub(name):
        def fn(*_a, **_k):
            ran.append(name)
            r = results.get(name, Result(Outcome.PASS))
            if isinstance(r, BaseException):
                raise r
            return r
        return fn
    for name, func in _FUNCTIONS.items():
        if func != "check_pytest":
            monkeypatch.setattr(g, func, stub(name))
    monkeypatch.setattr(g, "check_pytest", lambda marker, label, **_k: stub(
        "perf" if marker == "perf" else "single-process")())
    monkeypatch.setattr(sys, "argv", ["gate.py", *argv])
    return g.main(), ran


@pytest.mark.parametrize("exc", _EXCEPTIONS, ids=[e.__name__ for e in _EXCEPTIONS])
@pytest.mark.parametrize("check", _COMMIT_CHECKS)
def test_a_check_that_raises_is_a_named_error_and_the_gate_goes_on(monkeypatch, capsys, check,
                                                                  exc):
    code, ran = _gate(monkeypatch, [], {check: exc("boom")})
    out = capsys.readouterr().out
    assert ran == _COMMIT_CHECKS and f"{check}: {exc.__name__}" in out
    assert code == (0 if check == "mypy-typed" else 1)


_RAISED_IN = {"a file's run": "_run_file", "reading its result": "_DURATION"}


@pytest.mark.parametrize("exc", [OSError, RuntimeError], ids=["OSError", "RuntimeError"])
@pytest.mark.parametrize("where", sorted(_RAISED_IN))
@pytest.mark.parametrize("entry", ["main", "tool_main"])
def test_a_raising_suite_leaves_the_next_checks_runs_free(monkeypatch, tmp_path, capsys, entry,
                                                          where, exc):
    """The real check_suite raising, called from main() or under tool_main's interruptible(),
    is the suite's named error, and the next check's real child runs."""
    g = load_tool("gate")
    monkeypatch.setattr(g, "_suite_files", lambda guest: [(f"tests/test_{i}.py", "not perf")
                                                         for i in range(4)])
    monkeypatch.setattr(g, "_durations_record", lambda guest: str(tmp_path / "d.txt"))
    if where == "a file's run":
        def run_file(rel, marker, basetemp):
            raise exc("boom")
        monkeypatch.setattr(g, "_run_file", run_file)
    else:
        monkeypatch.setattr(g, "_run_file", lambda rel, m, b: (rel, proctree.Run(
            [], 0, "1 passed", "", False), 0.1))

        class Raising:
            def match(self, _line):
                raise exc("boom")
        monkeypatch.setattr(g, "_DURATION", Raising())
    leaks: list[int] = []
    monkeypatch.setattr(g, "check_leaks", lambda: leaks.append(
        g._run([sys.executable, "-c", "pass"]).returncode) or Result(Outcome.PASS))
    argv = ["--only", "suite,leaks"]
    monkeypatch.setattr(sys, "argv", ["gate.py", *argv])
    try:
        code = _tool_main(monkeypatch, lambda a: g.main(), argv) if entry == "tool_main" else \
            g.main()
    except KeyboardInterrupt:
        code = "a refused run escaped as an interrupt"
    out = capsys.readouterr().out
    assert code == 1 and f"suite: {exc.__name__}: boom" in out and leaks == [0], out


def _only_expected(selection, outcomes) -> int:
    required = [o for n, o in zip(selection, outcomes) if n != "mypy-typed"]
    if any(o in (Outcome.FAIL, Outcome.ERROR) for o in required):
        return 1
    return 0 if required and all(o is Outcome.PASS for o in required) else 3


_SELECTIONS = [list(s) for k in (1, 2) for s in itertools.combinations(_FUNCTIONS, k)]


@pytest.mark.parametrize("selection", _SELECTIONS, ids=[",".join(s) for s in _SELECTIONS])
def test_an_only_run_passes_only_when_every_selected_check_passed(monkeypatch, capsys,
                                                                  selection):
    for outcomes in itertools.product(Outcome, repeat=len(selection)):
        results = {n: Result(o, [f"{n}: {o.value}"]) for n, o in zip(selection, outcomes)}
        code, _ran = _gate(monkeypatch, ["--only", ",".join(selection)], results)
        out = capsys.readouterr().out
        assert code == _only_expected(selection, outcomes), outcomes
        assert ("  PASS" in out) == (code == 0), out


def test_a_whole_stage_holding_a_check_with_no_result_ends_with_no_result(monkeypatch, capsys):
    code, _ = _gate(monkeypatch, [], {"mypy": Result(Outcome.NO_RESULT, ["not comparable"])})
    assert code == 3 and "NO RESULT" in capsys.readouterr().out


def test_an_advisory_could_not_run_is_a_note_in_a_whole_stage(monkeypatch, capsys):
    code, _ = _gate(monkeypatch, [], {"mypy-typed": Result(Outcome.NO_RESULT, ["could not run"])})
    out = capsys.readouterr().out
    assert code == 0 and "ADVISORY" in out and "could not run" in out


def test_a_part_not_run_is_a_note_not_a_result(monkeypatch, capsys):
    code, _ = _gate(monkeypatch, ["--only", "leaks,screenshots"], {
        "leaks": Result(Outcome.PASS, ["site-specific patterns not run"]),
        "screenshots": Result(Outcome.PASS, ["the native style not run"])})
    out = capsys.readouterr().out
    assert code == 0 and "NOT RUN HERE (2)" in out


# ------------------------------------------------------------------ child exit -> outcome
# The table in tools/outcome.py, written out: per kind of child, the outcome of each exit.
# "crash": exit 1 with a traceback on stderr.
_EXITS = ["0", "1", "2", "3", "4", "5", "SIGKILL", "timeout", "crash"]
_ROW = {"tool":    "P F E N E E E F F",
        "pytest":  "P F E E E N E F F",
        "checker": "P F E E E E E F F",
        "command": "P E E E E E E F E"}
_LETTER = {"P": Outcome.PASS, "F": Outcome.FAIL, "E": Outcome.ERROR, "N": Outcome.NO_RESULT}
# The kind of child each check of the gate runs.
_CHILD = {"native": "command", "perf": "pytest", "single-process": "pytest", "ruff": "checker",
          "mypy": "tool", "leaks": "tool", "screenshots": "tool", "diagram-cover": "tool",
          "native-coverage": "tool", "native-cpp": "checker", "exception-paths": "tool"}
_STATUS = {"0": (0, False), "1": (1, False), "2": (2, False), "3": (3, False), "4": (4, False),
           "5": (5, False), "SIGKILL": (-9, False), "timeout": (-15, True), "crash": (1, False)}
_TRACEBACK = "Traceback (most recent call last):\n  File \"x.py\", line 1\nValueError: x\n"


def _err(child_exit: str) -> str:
    return _TRACEBACK if child_exit == "crash" else ""
# How the interpreter and an installed checker are spelled where the gate runs.
_SPELLINGS = {"posix": ("/venv/bin/python3", "/usr/bin/{}"),
              "windows": ("C:\\venv\\Scripts\\python.exe", "C:/venv/Scripts/{}.exe"),
              "windows-upper": ("C:\\VENV\\PYTHON.EXE", "C:\\TOOLS\\{}.EXE")}


def _want(check: str, child_exit: str) -> Outcome:
    return _LETTER[_ROW[_CHILD[check]].split()[_EXITS.index(child_exit)]]


def _fake_core(g) -> str:
    """Where check_native takes the core it just built to be (`_core_location_problem`): this
    interpreter's site-packages on Windows, the checkout's root elsewhere."""
    name = "swi3score" + (sysconfig.get_config_var("EXT_SUFFIX") or ".so")
    return os.path.join(sysconfig.get_path("platlib") if g._WINDOWS else g._ROOT, name)


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
def test_the_fake_core_is_where_the_gate_takes_the_build_to_be(monkeypatch, windows):
    g = load_tool("gate")
    monkeypatch.setattr(g, "_WINDOWS", windows)
    assert g._core_location_problem(_fake_core(g)) is None


def test_the_native_cpp_suite_is_no_result_on_windows(monkeypatch, tmp_path):
    """On Windows the native C++ suite runs no child and is no result, stating bash."""
    g = load_tool("gate")
    monkeypatch.setattr(g, "_WINDOWS", True)
    runner = tmp_path / "runner.sh"
    runner.write_text("", encoding="utf-8")
    monkeypatch.setenv("SWI3S_NATIVE_CPP_SUITE", str(runner))
    monkeypatch.setattr(g.proctree, "run", lambda *a, **k: pytest.fail("ran a child"))
    got = g.check_native_cpp()
    assert got.outcome is Outcome.NO_RESULT and "bash" in got.notes[0], got


@pytest.mark.parametrize("spelling", sorted(_SPELLINGS))
@pytest.mark.parametrize("child_exit", _EXITS)
@pytest.mark.parametrize("check", sorted(_CHILD))
def test_each_check_maps_each_child_exit(monkeypatch, tmp_path, check, child_exit, spelling):
    """The real check function's outcome is the written-out row of the child it runs, however
    the interpreter and the checker are spelled."""
    g = load_tool("gate")
    if check == "native-cpp":                   # the C++ suite runs where bash does, not Windows
        monkeypatch.setattr(g, "_WINDOWS", False)
    code, timed_out = _STATUS[child_exit]
    python, installed = _SPELLINGS[spelling]

    with open(os.path.join(_ROOT, "swi3s_studio", "session.py"), encoding="utf-8") as f:
        abi = re.search(r"_REQUIRED_SCORE_ABI\s*=\s*(\d+)", f.read()).group(1)
    core = _fake_core(g)

    def run(argv, **_kw):
        if argv[1:2] == ["-c"]:                 # check_native's import probe, after the build
            return proctree.Run(list(argv), 0, f"{abi}\n0\n{core}\n", "", False)
        out = "x (13 structural, 2 site-specific)\n" if code == 0 else ""
        write_junit_report(argv)
        return proctree.Run(list(argv), code, out, _err(child_exit), timed_out)
    monkeypatch.setattr(g.proctree, "run", run)
    monkeypatch.setattr(g.sys, "executable", python)
    monkeypatch.setattr(g, "_tool", lambda name: [installed.format(name)])
    monkeypatch.setenv("SWI3S_LEAK_PATTERNS", "set")
    runner = tmp_path / "runner.sh"
    runner.write_text("", encoding="utf-8")
    monkeypatch.setenv("SWI3S_NATIVE_CPP_SUITE", str(runner))
    fn = {"perf": lambda: g.check_pytest("perf", "pytest perf"),
          "single-process": lambda: g._CHECKS["single-process"][0](),
          "ruff": lambda: g.check_tool("ruff", ["check", "."], "ruff", "hint")}.get(
        check, getattr(g, _FUNCTIONS[check]))
    got = fn()
    assert got.outcome is _want(check, child_exit), got


@pytest.mark.parametrize("child", sorted(_ROW))
@pytest.mark.parametrize("child_exit", _EXITS)
@pytest.mark.parametrize("argv", [["python", "tools/x.py"], ["python", "-m", "pytest", "-m", "x"],
                                  ["ruff.exe", "check"], ["bash", "build.sh"]],
                         ids=["tool-argv", "pytest-argv", "exe-argv", "bash-argv"])
def test_the_one_exit_table(child, child_exit, argv):
    """`from_exit` follows the row of the child the caller names, whatever argv says."""
    code, timed_out = _STATUS[child_exit]
    got = outcome.from_exit(proctree.Run(argv, code, "1 passed in 0.01s\n", _err(child_exit),
                                         timed_out), tool="t", child=outcome.Child[child.upper()])
    assert got.outcome is _LETTER[_ROW[child].split()[_EXITS.index(child_exit)]], got


def test_a_leak_scan_crash_is_an_error(monkeypatch, tmp_path):
    """leak_scan exits 2 for an exception it does not catch; the gate reads the crash, here a
    pattern file that is not UTF-8, as ERROR."""
    g = load_tool("gate")
    patterns = tmp_path / "patterns.txt"
    patterns.write_bytes(b"\xff\xfe\x00x\n")
    monkeypatch.setenv("SWI3S_LEAK_PATTERNS", str(patterns))
    monkeypatch.chdir(_ROOT)
    got = g.check_leaks()
    assert got.outcome is Outcome.ERROR and got.notes == ["leak scan: could not run (exit 2)"], got


_VERDICTS = [(o, e) for o in itertools.product(Outcome, repeat=2) for e in (1, 2)]


@pytest.mark.parametrize("outcomes, error_status", _VERDICTS,
                         ids=[f"{a.name}-{b.name}-e{e}" for (a, b), e in _VERDICTS])
def test_verdict_ranks_error_then_fail_then_no_result(outcomes, error_status):
    results = {f"c{i}": Result(o) for i, o in enumerate(outcomes)}
    want = error_status if Outcome.ERROR in outcomes else 1 if Outcome.FAIL in outcomes else \
        3 if Outcome.NO_RESULT in outcomes else 0
    assert outcome.verdict(results, error_status=error_status) == want


# --------------------------------------------------------------- real triggers in the gate
def _failing_run(trigger):
    def run(argv, **_kw):
        if trigger in ("no-bash-native", "no-bash-cpp") and argv[0] == "bash":
            raise FileNotFoundError(2, "No such file or directory", "bash")
        if trigger == "ruff-not-executable" and argv[0].endswith("ruff"):
            raise PermissionError(13, "Permission denied", argv[0])
        out = {"probe-two-lines": "1\n2\n", "probe-not-int": "x\n1.0\n/p\n"}.get(trigger, "")
        return proctree.Run(list(argv), 0, out, "", False)
    return run


@pytest.mark.parametrize("trigger, check", [
    ("no-bash-native", "native"), ("no-bash-cpp", "native-cpp"), ("abi-not-literal", "native"),
    ("probe-two-lines", "native"), ("probe-not-int", "native"),
    ("durations-path-a-file", "suite"), ("ruff-not-executable", "ruff")])
def test_the_real_check_failures_are_named(monkeypatch, tmp_path, capsys, trigger, check):
    g = load_tool("gate")
    monkeypatch.setattr(g.proctree, "run", _failing_run(trigger))
    monkeypatch.setattr(g, "_WINDOWS", False)
    monkeypatch.setattr(g, "_tool", lambda name: [str(tmp_path / name)])
    runner = tmp_path / "runner.sh"
    runner.write_text("", encoding="utf-8")
    monkeypatch.setenv("SWI3S_NATIVE_CPP_SUITE", str(runner))
    if trigger == "abi-not-literal":
        real = g.pathlib.Path.read_text
        monkeypatch.setattr(g.pathlib.Path, "read_text", lambda self, **kw: "_REQUIRED_SCORE_ABI = A"
                            if self.name == "session.py" else real(self, **kw))
    if trigger == "durations-path-a-file":
        (tmp_path / "file").write_text("", encoding="utf-8")
        monkeypatch.setattr(g, "_durations_record", lambda guest: str(tmp_path / "file" / "x.txt"))
        monkeypatch.setattr(g, "_suite_files", lambda guest: [("tests/test_a.py", "not perf")])
        monkeypatch.setattr(g, "_run_file", lambda rel, m, b: (rel, proctree.Run(
            [], 0, "1 passed", "", False), 0.1))
    ran = []
    monkeypatch.setattr(g, "check_leaks", lambda: ran.append("leaks") or Result(Outcome.PASS))
    monkeypatch.setattr(sys, "argv", ["gate.py", "--only", f"{check},leaks"])
    code = g.main()
    out = capsys.readouterr().out
    assert code == 1 and ran == ["leaks"] and f"{check}: " in out, out


# ------------------------------------------------------------------- mypy_gate and changed_tests
def _tool_main(monkeypatch, fn, argv):
    monkeypatch.setattr(sys, "argv", ["tool.py", *argv])
    with pytest.raises(SystemExit) as stop:
        outcome.tool_main(fn)
    return stop.value.code


@pytest.mark.parametrize("baseline", ["missing", "truncated", "no-per-file"])
def test_mypy_gate_exits_2_on_a_damaged_baseline(monkeypatch, tmp_path, capsys, baseline):
    mg = load_tool("mypy_gate")
    path = tmp_path / "baseline.json"
    if baseline != "missing":
        path.write_text({"truncated": '{"per_file": {', "no-per-file": '{"env": {}}'}[baseline],
                        encoding="utf-8")
    monkeypatch.setattr(mg, "_BASELINE", str(path))
    monkeypatch.setattr(mg.proctree, "run", lambda argv, **kw: proctree.Run(
        list(argv), 0, "mypy 1.0 (compiled: yes)\nSuccess: no issues found\n", "", False))
    assert _tool_main(monkeypatch, mg.main, []) == 2
    assert "could not run" in capsys.readouterr().err


def _changed_tests(tmp_path, monkeypatch, files):
    ct = load_tool("changed_tests")
    for rel, data in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(data)
    monkeypatch.setattr(ct, "_ROOT", str(tmp_path))
    monkeypatch.setattr(ct, "_files", lambda: sorted(files))
    monkeypatch.setattr(ct, "changed_files", lambda base: ["tests/test_a.py"])
    return ct


@pytest.mark.parametrize("bad", ["tests/test_b.py", "tests/helper.py", "tools/wip.py"])
def test_changed_tests_names_an_unreadable_source_and_goes_on(monkeypatch, tmp_path, capsys, bad):
    ct = _changed_tests(tmp_path, monkeypatch, {"tests/test_a.py": b"x = 1\n",
                                                bad: b"x = '\xe9'\n"})
    assert _tool_main(monkeypatch, ct.main, []) == 0
    out = capsys.readouterr().out
    assert "not read, so it reaches every file" in out and bad in out and "tests/test_a.py" in out


def test_changed_tests_reads_a_source_with_an_encoding_declaration(monkeypatch, tmp_path):
    ct = _changed_tests(tmp_path, monkeypatch, {
        "tests/test_a.py": b"# -*- coding: latin-1 -*-\nx = '\xe9'\n"})
    assert _tool_main(monkeypatch, ct.main, []) == 0
    assert ct.tests_for(["tests/test_a.py"]) == ["tests/test_a.py"]


_PYTEST_EXITS = [0, 1, 2, 3, 4, 5]


@pytest.mark.parametrize("unmapped", [False, True])
@pytest.mark.parametrize("code", _PYTEST_EXITS)
def test_changed_tests_run_maps_pytests_exit(monkeypatch, tmp_path, code, unmapped):
    files = {"tests/test_a.py": b"x = 1\n", "swi3s_studio/__init__.py": b"",
             "swi3s_studio/alone.py": b"y = 1\n"}
    ct = _changed_tests(tmp_path, monkeypatch, files)
    changed = ["tests/test_a.py"] + (["swi3s_studio/alone.py"] if unmapped else [])
    monkeypatch.setattr(ct, "changed_files", lambda base: changed)
    monkeypatch.setattr(ct.proctree, "run", lambda argv, **kw: write_junit_report(argv) or
                        proctree.Run(list(argv), code, "", "", False))
    want = {False: [0, 1, 2, 2, 2, 3], True: [3, 1, 2, 2, 2, 3]}[unmapped][code]
    assert ct.main(["--run"]) == want


_EXITS_EARLY = ("import os\n\ndef test_a():\n    pass\n\ndef test_b_ends_the_process():\n"
                "    os._exit(0)\n\ndef test_c_fails():\n    assert False\n")


def test_a_file_whose_pytest_exits_0_before_its_tests_ran_fails_the_suite(monkeypatch, tmp_path,
                                                                         capsys):
    """A test file whose process exits 0 before pytest reports its tests fails the suite
    check, and the failing file is named."""
    g = load_tool("gate")
    probe = tmp_path / "test_exits_early.py"
    probe.write_text(_EXITS_EARLY, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    monkeypatch.setattr(g, "_suite_files", lambda guest: [(str(probe), "not perf")])
    monkeypatch.setattr(g, "_durations_record", lambda guest: str(tmp_path / "d" / "d.txt"))
    monkeypatch.setattr(g, "_workers", lambda: 1)
    runs, run_file = [], g._run_file
    monkeypatch.setattr(g, "_run_file", lambda *a: runs.append(run_file(*a)) or runs[-1])
    got = g.check_suite()
    out = capsys.readouterr().out
    inner = "".join(f"\n--- {rel}: exit {p.returncode}, timed out {p.timed_out}\n"
                    f"--- stdout\n{p.out}\n--- stderr\n{p.err}" for rel, p, _ in runs)
    assert got.outcome is Outcome.FAIL, f"{got}{inner}"
    assert f"FAIL {probe} (exit 0)" in out, f"{out}{inner}"


def test_the_assembled_suite_exiting_0_before_its_tests_ran_is_a_failure(tmp_path, capsys):
    """Check 6 fails an assembled tree whose suite exits 0 without pytest's summary."""
    pt = load_tool("publish_tree")
    (tmp_path / "test_exits_early.py").write_text(_EXITS_EARLY, encoding="utf-8")
    got = pt.run_assembled_suite(str(tmp_path), dict(os.environ), timeout=60)
    assert got == ["test suite exited 0 on the assembled tree without reporting its tests"]


_REPORTS = {"missing": None, "not xml": "<testsuites",
            "no test": '<testsuites><testsuite tests="0"/></testsuites>',
            "a test": '<testsuites><testsuite tests="1"/></testsuites>',
            "one suite": '<testsuite tests="3"/>'}


@pytest.mark.parametrize("report", sorted(_REPORTS))
@pytest.mark.parametrize("out", ["", "1 passed in 0.10s\n"], ids=["no-summary", "summary"])
def test_a_pytest_exit_0_passes_only_when_pytest_reported_its_tests(tmp_path, report, out):
    """With a JUnit XML report named, exit 0 is PASS only when the report counts a test,
    whatever the output; with none, only when the output ends with pytest's summary."""
    path = tmp_path / "report.xml"
    if _REPORTS[report] is not None:
        path.write_text(_REPORTS[report], encoding="utf-8")
    run = proctree.Run(["pytest"], 0, out, "", False)
    named = outcome.from_exit(run, tool="t", child=outcome.Child.PYTEST, report=str(path))
    assert named.outcome is (Outcome.PASS if report in ("a test", "one suite") else
                             Outcome.ERROR), named
    assert outcome.from_exit(run, tool="t", child=outcome.Child.PYTEST).outcome is \
        (Outcome.PASS if out else Outcome.ERROR)
    if named.outcome is Outcome.ERROR:
        assert named.notes == ["t: exited 0 without reporting its tests"]


@pytest.mark.parametrize("wrote", [False, True], ids=["no-report", "report"])
@pytest.mark.parametrize("tool", ["changed_tests", "exception_paths"])
def test_a_streamed_pytest_run_passes_by_the_report_it_asked_for(monkeypatch, tmp_path, tool,
                                                                 wrote):
    """A tool that lets pytest's output through passes an exit 0 only when the JUnit XML
    report it asked pytest to write counts a test; without it the run could not run."""
    t = importlib.import_module(tool)
    if tool == "exception_paths":
        monkeypatch.setattr(t, "_measured", lambda data: True)

    def run(argv, **_kw):
        if wrote and "--junitxml" in argv:
            with open(argv[argv.index("--junitxml") + 1], "w", encoding="utf-8") as f:
                f.write('<testsuites><testsuite tests="1"/></testsuites>')
        return proctree.Run(list(argv), 0, "", "", False)
    monkeypatch.setattr(t.proctree, "run", run)
    if tool == "changed_tests":
        monkeypatch.setattr(t, "changed_files", lambda base: ["tests/test_x.py"])
        monkeypatch.setattr(t, "_selection",
                            lambda paths: ({"tests/test_x.py": {"tests/test_x.py"}}, {}))
        assert t.main(["--run", "-n", "1"]) == (0 if wrote else 2)
    else:
        got = t.measure(["tests/test_x.py"], str(tmp_path / "rc"), str(tmp_path / "data"), "1")
        assert got.outcome is (Outcome.PASS if wrote else Outcome.ERROR), got


_SIX_TOOLS = ["leak_scan", "name_review", "mypy_gate", "changed_tests", "gate", "publish_tree"]


@pytest.mark.parametrize("tool", _SIX_TOOLS)
def test_a_tool_run_without_psutil_could_not_run_and_names_it(tool):
    """Run by an interpreter that cannot import psutil, each tool exits 2, could not run,
    naming psutil, before doing any work."""
    import subprocess
    script = os.path.join("tools", f"{tool}.py")
    hide = ("import runpy, sys; sys.modules['psutil'] = None; "
            f"sys.argv = [{script!r}]; runpy.run_path({script!r}, run_name='__main__')")
    done = subprocess.run([sys.executable, "-c", hide], cwd=_ROOT, capture_output=True,
                          timeout=120)
    err = done.stderr.decode("utf-8", "replace")
    assert done.returncode == 2, err
    assert f"{tool}.py: could not run: psutil is not installed" in err, err


@pytest.mark.parametrize("argv", [[], ["--update"]], ids=["check", "update"])
@pytest.mark.parametrize("where", ["top", "subpackage"])
def test_mypy_gate_refuses_a_stub_beside_a_module(monkeypatch, tmp_path, capsys, argv, where):
    """A `.pyi` beside a `.py` of the same name under the package makes the ratchet exit 1
    naming it, before mypy runs; a stub with no module beside it is not refused."""
    mg = load_tool("mypy_gate")
    pkg = tmp_path / "swi3s_studio" / ("" if where == "top" else "sub")
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text('x: int = "no"\n', encoding="utf-8")
    (pkg / "mod.pyi").write_text("x: int\n", encoding="utf-8")
    (pkg / "native.pyi").write_text("y: int\n", encoding="utf-8")
    monkeypatch.setattr(mg, "_ROOT", str(tmp_path))
    monkeypatch.setattr(mg, "_run_mypy", lambda: pytest.fail("ran mypy"))
    assert mg.main(argv) == 1
    rel = "swi3s_studio/" + ("" if where == "top" else "sub/") + "mod.pyi"
    out = capsys.readouterr().out
    assert f"  {rel}\n" in out and "native.pyi" not in out, out
    (pkg / "mod.pyi").unlink()
    assert mg._stubs_beside_modules() == []
