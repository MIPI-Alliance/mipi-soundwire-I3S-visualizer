#!/usr/bin/env python3
"""THE gate — one implementation, every platform. Exit 0 is the gate.

    python3 tools/gate.py              # the commit gate: everything, in parallel
    python3 tools/gate.py --guest      # a test guest, per batch: the platform scope
    python3 tools/gate.py --release    # before a tag: also the single-process run
    python3 tools/gate.py --release --on-guest   # before a tag, on a test guest
    python3 tools/gate.py --quick      # the commit gate without the perf ceilings
    python3 tools/gate.py --only suite --verbose    # one or more named checks
    python3 tools/gate.py --only native,native-cpp  # (comma-separated; see _CHECKS)
    python3 tools/gate.py --only exception-paths --base REF   # the change since REF

The stages, their scope and their budgets are docs/TESTING.md §1.1. `tests/gate.sh` and
`tests/gate.ps1` are thin wrappers around this file so either shell has a natural entry point
without a second copy of the logic.

Python, so it runs on Windows too, where `bash` may not be on PATH,
`native/build_local.sh` is a Unix build path (Windows builds the core through pip/MSVC),
`python3` is not a reliable name, and venv-installed linters may not be on PATH. All four
are handled here.

Checks, in order (a failure never stops the rest — you get the whole picture):
  1. native core rebuilt, the imported module ASSERTED to be the one just built, and its
     score_abi ASSERTED against session.py's _REQUIRED_SCORE_ABI
  2. suite: every test file in its own process, several at once ($SWI3S_TEST_WORKERS, else one
     per CPU), which catches a teardown crash a pooled run can mask; --guest runs the platform
     scope, _GUEST_SCOPE. Each run writes its per-test durations to
     build/test-durations/<platform>.txt (<platform>-guest.txt for --guest)
  3. pytest -m perf, in one process          (skipped by --quick)
  4. diagram cover: the platform scope reaches every branch of the term diagram and the
     whole-inequality view the full sweep reaches (tools/diagram_cover.py; --release only, and
     not --on-guest)
  5. the single-process run: the `gui` tests, `-m "gui and not perf"`, in one process, under
     its own cap, _SINGLE_PROCESS_TIMEOUT (--release only, and not --on-guest) — catches state
     leaking from one file to the next, which is a property of the tests, not the platform
  6. exception paths: every `except` handler and `raise` in a function changed since the
     previous release tag, or `--base REF`, is executed by the test files the change selects,
     run under coverage (tools/exception_paths.py; --release only, and not --on-guest; a
     review runs it by name, `--only exception-paths --base REF`); an empty scope is NO RESULT
  7. ruff                                    (not on --guest: the same on every platform)
  8. mypy, non-regression vs tools/mypy_baseline.json   (not on --guest)
     and, beside it, mypy with the installed numpy and PySide6 types: ADVISORY, its count is
     printed in the summary and it never fails the gate
  9. leak scan
  10. screenshots: every mode in both themes, checked for theme, contrast and clipped-text
     faults (tools/screenshots.py); the contact sheet is the gate's visual review
  11. native coverage from an instrumented core (--release only, and not --on-guest;
     tools/native_coverage.py), reported in build/native-coverage/report.txt
  (native-cpp, an external C++ suite, runs only when named with --only and only when
   $SWI3S_NATIVE_CPP_SUITE names its runner script; otherwise it has no result)

Each check ends PASS, FAIL, NO RESULT or ERROR (tools/outcome.py); an exception in a check is
that check's named error, and the gate goes on. The run exits 0 only when every check that
decides it passed, 1 when any failed or erred, and 3 (NO RESULT) when none failed but one
compared nothing or none that decides ran; the advisory mypy run is a note. Each check's wall
time is printed in the summary, and a stage over its budget (_BUDGETS) is named there: a
warning, not a failure. An interrupted or timed-out gate ends every process it started and
their descendants (tools/proctree.py); a process a check runs that outlives _STAGE_TIMEOUT (the
single-process run: _SINGLE_PROCESS_TIMEOUT) is a named failure.

`--only` runs a subset and says so: its summary is never a bare PASS, because a partial
run is not the gate. `tests/run_all.sh` is a wrapper over `--only`.

A MISSING TOOL IS AN ERROR, never a silent skip.
"""
from __future__ import annotations

import ast
import glob
import importlib.util
import os
import pathlib
import re
import shutil
import site as _site
import sys
import sysconfig
import tempfile
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import outcome  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file
import proctree  # noqa: E402
from outcome import Child, Outcome, Result  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_WINDOWS = os.name == "nt"


def _env() -> dict[str, str]:
    e = dict(os.environ)
    e.update(PYTHONPATH=".", QT_QPA_PLATFORM="offscreen",
             PYQTGRAPH_QT_LIB="PySide6", PYTHONUTF8="1")
    # $PYTHON NAMES THE INTERPRETER THIS GATE IS RUNNING, so a child script compiles for the
    # right one. native/build_local.sh takes EXT_SUFFIX, the include path and pybind11's
    # headers from a Python it invokes itself; left to find `python3` on PATH it picks the
    # SYSTEM interpreter, not the venv's.
    e.update(PYTHON=sys.executable)
    return e


# Seconds a process a check runs (outside the suite's per-file limit) may take before it is
# killed with every process it started and its check is a named failure.
_STAGE_TIMEOUT = 7200
# The single-process run's scope: state that outlives a test file is a widget or a window, and
# tests/conftest.py fails a test that builds a widget without the `gui` mark.
_SINGLE_PROCESS_SCOPE = "gui and not perf"
# Seconds the single-process run may take: a measured run of its scope on a quiet development
# machine × 1.5, rounded up to a whole 10 minutes.
_SINGLE_PROCESS_TIMEOUT = 10200


def _run(cmd: list[str], env: dict[str, str] | None = None,
         capture: bool = False, timeout: float | None = None) -> proctree.Run:
    """`cmd` in the checkout with `env` (else `_env()`), through tools/proctree.py, its output
    captured when `capture` is set; past `timeout` seconds (else `_STAGE_TIMEOUT`) it is ended
    with every process it started and the Run says timed_out."""
    return proctree.run(cmd, cwd=_ROOT, env=_env() if env is None else env,
                        timeout=_STAGE_TIMEOUT if timeout is None else timeout,
                        capture=capture)


def _step(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def _tool(name: str) -> list[str] | None:
    """A tool as a runnable command. The gate interpreter's own module (`-m`) comes first, so
    the version installed beside it, the one requirements-dev.txt pins, is the one that runs;
    an executable on PATH is the fallback."""
    if importlib.util.find_spec(name) is not None:
        probe = _run([sys.executable, "-m", name, "--version"], capture=True)
        if probe.returncode == 0:
            return [sys.executable, "-m", name]
    exe = shutil.which(name)
    return [exe] if exe else None


def _core_location_problem(path: str) -> str | None:
    """Why the swi3score at `path` is not the module check_native just built, or None.

    POSIX builds it beside the checkout as swi3score<EXT_SUFFIX>. Windows pip-installs it
    into this interpreter's site-packages, where a swi3score*.pyd in the checkout root (first
    on PYTHONPATH) would shadow it."""
    real = os.path.realpath(path)
    if _WINDOWS:
        site = {os.path.realpath(sysconfig.get_path(k)) for k in ("platlib", "purelib")}
        site.add(os.path.realpath(_site.getusersitepackages()))
        if not any(real.startswith(d + os.sep) for d in site):
            return f"imported {path}, not the build pip installed into {', '.join(sorted(site))}"
        return None
    want = os.path.join(_ROOT, "swi3score" + (sysconfig.get_config_var("EXT_SUFFIX") or ".so"))
    if real != os.path.realpath(want):
        return f"imported {path}, not the build at {want}"
    return None


def _load_build_overrides() -> tuple[str, ...]:
    """BUILD_OVERRIDES from tools/build_overrides.py, loaded by path (tools/ is not a package)."""
    spec = importlib.util.spec_from_file_location(
        "_build_overrides", os.path.join(_ROOT, "tools", "build_overrides.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.BUILD_OVERRIDES


# Variables native/build_local.sh honours that change the binary it builds.
_BUILD_OVERRIDES = _load_build_overrides()


def check_native() -> Result:
    _step("native core: rebuild + ABI assert")
    if _WINDOWS:
        # build_local.sh is a Unix compile path; on Windows the core builds via MSVC through
        # pip. --force-reinstall replaces the installed module even when pip would judge it
        # current; --no-deps skips re-resolving the app deps.
        build = [sys.executable, "-m", "pip", "install", "--force-reinstall", "--no-deps",
                 os.path.join(_ROOT, "native")]
    else:
        build = ["bash", os.path.join("native", "build_local.sh")]
    # The build output path and flags are the caller's to set for their own builds; the core
    # the suite and the perf gate run is the default build.
    env = {k: v for k, v in _env().items() if k not in _BUILD_OVERRIDES}
    built = _run(build, env=env, capture=True)
    result = outcome.from_exit(built, tool="native build", child=Child.COMMAND)
    if result.outcome is not Outcome.PASS:
        tail = (built.out + built.err).strip().splitlines()[-40:]
        if tail:
            print(textwrap.indent("\n".join(tail), "    "))
        print("  build FAILED")
        # The suite that follows runs against whatever core is already installed.
        result.notes.append("score_abi assert not run (the build failed; any tests below ran "
                            "against whatever core was already installed)")
        return result

    src = pathlib.Path(_ROOT, "swi3s_studio", "session.py").read_text(encoding="utf-8")
    want = int(ast.literal_eval(re.search(r"_REQUIRED_SCORE_ABI\s*=\s*(\S+)", src).group(1)))
    # One value per line: the module's path may contain spaces.
    probe = _run([sys.executable, "-c",
                  "import swi3score, swi3s_studio as s;"
                  "print(swi3score.score_abi, s.__version__, swi3score.__file__, sep='\\n')"],
                 capture=True)
    imported = outcome.from_exit(probe, tool="native import", child=Child.COMMAND)
    if imported.outcome is not Outcome.PASS:
        print(f"  import FAILED:\n{probe.err.strip()}")
        return imported
    abi, ver, core = probe.out.strip().splitlines()[-3:]
    print(f"  score_abi={abi}  __version__={ver}  (session.py requires {want})")
    print(f"  imported {core}")
    problems = []
    problem = _core_location_problem(core)
    if problem:
        print(f"  WRONG MODULE — {problem}")
        problems.append("native core imported is not the one just built")
    if int(abi) != want:
        print("  MISMATCH — the built core does not match what the app requires")
        problems.append("score_abi mismatch")
    return Result(Outcome.FAIL, problems) if problems else Result(Outcome.PASS)


def check_pytest(marker: str, label: str, timeout: float | None = None) -> Result:
    """pytest `-m marker` in one process, past `timeout` seconds (else `_STAGE_TIMEOUT`) a
    named failure."""
    _step(f"pytest -m {marker!r}")
    with tempfile.TemporaryDirectory(prefix="swi3s-gate-") as work:
        report = os.path.join(work, "report.xml")
        return outcome.from_exit(_run([sys.executable, "-m", "pytest", "-q", "--no-header",
                                       "--junitxml", report, "-m", marker], timeout=timeout),
                                 tool=label, child=Child.PYTEST, report=report)


# The platform scope: the `gui` and `platform` tests and the core smoke files
# (tests/conftest.py, CORE_SMOKE). The guest gate runs it, and so does every CI configuration
# but the one that runs the whole suite (tests/test_release_gate.py holds the two equal).
_GUEST_SCOPE = "(gui or platform or smoke) and not perf"
# The heaviest files, each spread over this many workers of its own (pytest-xdist, --dist
# load): the suite takes as long as its slowest file. Each file's tests are independent of
# order; tests/test_exit_teardown.py times the app's exit and stays whole.
_SPLIT = {"tests/test_links_gui.py": 6, "tests/test_maximize_pane.py": 4,
          "tests/test_bottom_all_links.py": 4, "tests/test_menus.py": 4,
          "tests/test_timing_cross_spec.py": 6, "tests/test_open_capture_dialog.py": 3,
          "tests/test_command_deltas.py": 3, "tests/test_load_queue_settles.py": 3,
          "tests/test_timing_view_page.py": 4, "tests/test_timing_view_settings.py": 3,
          "tests/test_timing_diagram_layout.py": 3, "tests/test_timing_view_columns.py": 3,
          "tests/test_inequality_diagram.py": 4, "tests/test_main_window_rules.py": 4,
          "tests/test_timing_timeline.py": 3, "tests/test_timing.py": 2,
          "tests/test_ingest_v3_dense_channels.py": 4, "tests/test_rate_sweep_class.py": 4,
          "tests/test_rate_engine.py": 5, "tests/test_rate_containers.py": 6}
_DURATION = re.compile(r"^\s*([0-9.]+)s (call|setup|teardown)\s+(\S.*?)\s*$")
DURATIONS_DIR = os.path.join("build", "test-durations")
# Seconds one test file may run before it is killed, with every process it started, and
# counted as failed, so a hung file (a deadlocked window, a teardown that never returns) ends
# the gate with a named failure. Windows runs the suite about three times slower than the
# development machine and gets twice the time.
_FILE_TIMEOUT = 3600 if _WINDOWS else 1800


def _workers() -> int:
    """$SWI3S_TEST_WORKERS (surrounding blanks ignored: `set VAR=4 && ...` in cmd.exe stores
    "4 "), else one per CPU."""
    env = os.environ.get("SWI3S_TEST_WORKERS", "").strip()
    return max(1, int(env)) if env.isascii() and env.isdigit() else (os.cpu_count() or 1)


def _durations_record(guest: bool) -> str:
    """The durations record of a stage's suite run: build/test-durations/<platform>.txt for the
    whole suite, <platform>-guest.txt for the guest scope, so a run of one scope never replaces
    the other's record."""
    return os.path.join(_ROOT, DURATIONS_DIR,
                        f"{sys.platform}{'-guest' if guest else ''}.txt")


def _suite_files(guest: bool) -> list[tuple[str, str]]:
    """(file, -m expression) for every test file the suite runs: the spread files first, then
    longest first by the last run's durations of the same scope here (else by size), so the
    slowest files do not start last. A record line that does not parse is skipped."""
    files = sorted(glob.glob(os.path.join(_ROOT, "tests", "test_*.py")))
    rels = [os.path.relpath(f, _ROOT).replace(os.sep, "/") for f in files]
    runs = [(r, _GUEST_SCOPE if guest else "not perf") for r in rels]
    last: dict[str, float] = {}
    record = _durations_record(guest)
    if os.path.isfile(record):
        with open(record, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 3 and parts[0] == "file":
                    try:
                        last[parts[2]] = float(parts[1])
                    except ValueError:
                        continue
    return sorted(runs, key=lambda fr: (fr[0] not in _SPLIT, -last.get(fr[0], os.path.getsize(
        os.path.join(_ROOT, fr[0])) / 1e4)))


def _run_file(rel: str, marker: str, basetemp: str) -> tuple[str, proctree.Run, float]:
    """One test file in its own pytest process, whose temporary directories live under
    `basetemp`, ended with every process it started past `_FILE_TIMEOUT`. Every file gets a
    directory of its own: pytest clears and prunes the root it uses, so processes sharing the
    default root can delete each other's entries."""
    start = time.monotonic()
    spread = ["-n", str(_SPLIT[rel]), "--dist", "load"] if rel in _SPLIT else []
    cmd = [sys.executable, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
           "--basetemp", basetemp, "-m", marker, "--durations=0", "--durations-min=0", *spread, rel]
    p = proctree.run(cmd, cwd=_ROOT, env=_env(), timeout=_FILE_TIMEOUT, capture=True)
    if p.timed_out:
        p.err = f"timed out after {_FILE_TIMEOUT} s"
    return rel, p, time.monotonic() - start


def check_suite() -> Result:
    """Every test file in its own process, `_workers()` at a time: the suite's result and a
    teardown crash a pooled run can mask, from one run. tests/run_all.sh is a wrapper over
    `--only suite`. A failing file shows its last lines, and `--verbose` lists every file
    with its count."""
    guest = _MODE == "guest"
    runs = _suite_files(guest)
    workers = _workers()
    _step(f"suite: each file in its own process, {workers} at a time"
          f"{' (guest scope: gui + platform + smoke)' if guest else ''}")
    bad, empty, per_test, per_file = [], [], {}, {}
    totals = {"passed": 0, "skipped": 0}
    temp_root = tempfile.mkdtemp(prefix="swi3s-gate-")   # removed below, whatever happens
    with ThreadPoolExecutor(max_workers=workers) as pool:
        try:
            for rel, p, took in pool.map(
                    lambda nfr: _run_file(*nfr[1], os.path.join(temp_root, str(nfr[0]))),
                    enumerate(runs)):
                per_file[rel] = took
                for key in totals:
                    m = re.search(rf"(\d+) {key}", p.out)
                    totals[key] += int(m.group(1)) if m else 0
                for line in p.out.splitlines():
                    d = _DURATION.match(line)
                    if d:
                        per_test[d.group(3)] = per_test.get(d.group(3), 0.0) + \
                            float(d.group(1))
                got = outcome.from_exit(p, tool=rel, child=Child.PYTEST)
                if got.outcome is Outcome.NO_RESULT:            # none in this scope
                    empty.append(rel)
                    if _VERBOSE:
                        print(f"  --   {rel} (no tests in scope)")
                elif got.outcome is not Outcome.PASS:
                    bad.append(rel)
                    print(f"  FAIL {rel} (exit {p.returncode})")
                    tail = [ln for ln in (p.out + p.err).strip().splitlines()
                            if not _DURATION.match(ln)]
                    for line in tail[-12:]:
                        print(f"         {line}")
                elif _VERBOSE:
                    n = re.search(r"(\d+) passed", p.out)
                    print(f"  ok   {rel:<46} {n.group(0) if n else '':>12}  {took:6.1f} s")
        except BaseException as e:
            # The files' runs end, and no queued file starts, before the pool waits.
            with proctree.closed(isinstance(e, KeyboardInterrupt)):
                pool.shutdown(cancel_futures=True)
            raise
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)
    print(f"  {len(runs) - len(bad) - len(empty)} files ok, {len(bad)} failed, "
          f"{len(empty)} with no tests in scope; {totals['passed']} passed, "
          f"{totals['skipped']} skipped")
    _write_durations(per_test, per_file, guest)
    if bad:
        return Result(Outcome.FAIL, [f"suite ({len(bad)} files)"])
    if totals["passed"] == 0:
        return Result(Outcome.FAIL, ["suite (no test ran: every file had no test in scope, or "
                                     "no file was found)"])
    return Result(Outcome.PASS)


def _write_durations(per_test: dict[str, float], per_file: dict[str, float],
                     guest: bool = False) -> None:
    """The scope's record (_durations_record): `file <seconds> <path>` per file (wall time, its
    own process) and `test <seconds> <id>` per test (setup + call + teardown), slowest first."""
    record = _durations_record(guest)
    os.makedirs(os.path.dirname(record), exist_ok=True)
    lines = [f"file {s:.3f} {f}" for f, s in sorted(per_file.items(), key=lambda x: -x[1])]
    lines += [f"test {s:.3f} {t}" for t, s in sorted(per_test.items(), key=lambda x: -x[1])]
    with open(record, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"  durations: {os.path.relpath(record, _ROOT)}")


def check_tool(name: str, args: list[str], label: str, hint: str) -> Result:
    _step(name)
    cmd = _tool(name)
    if cmd is None:
        print(f"  MISSING TOOL: {name} — {hint}")
        return Result(Outcome.ERROR, [f"{name}: could not run, not installed ({hint})"])
    return outcome.from_exit(_run(cmd + args), tool=label, child=Child.CHECKER)


def check_mypy() -> Result:
    _step("mypy (non-regression vs tools/mypy_baseline.json)")
    if _tool("mypy") is None:
        print("  MISSING TOOL: mypy — python -m pip install -r requirements-dev.txt")
        return Result(Outcome.ERROR, ["mypy: could not run, not installed"])
    result = outcome.from_exit(_run([sys.executable, os.path.join("tools", "mypy_gate.py")]),
                               tool="mypy ratchet", child=Child.TOOL)
    if result.outcome is Outcome.NO_RESULT:
        # mypy's count depends on the stub versions it reads, so the ratchet compares nothing.
        result.notes = ["mypy ratchet: not comparable (environment differs from the baseline)"]
    return result


# Seconds the advisory mypy run may take before it is given up (a note, not a failure).
_ADVISORY_TIMEOUT = 600
_MYPY_ERROR = re.compile(r"^(?P<file>[^:]+):\d+:(?:\d+:)? error:")


def _typed_mypy_note() -> str:
    """mypy over swi3s_studio on this platform WITH site-packages, so numpy's and PySide6's
    installed types apply, as one summary line: the error count, or why there is none.
    A raise is the advisory check's named error (outcome.check)."""
    cmd = _tool("mypy")
    if cmd is None:
        return "mypy with installed types: could not run (mypy is not installed)"
    proc = proctree.run(cmd + ["--no-incremental", "--no-color-output", "swi3s_studio"],
                        cwd=_ROOT, env=_env(), timeout=_ADVISORY_TIMEOUT, capture=True)
    if proc.timed_out:
        return f"mypy with installed types: could not run (timed out after {_ADVISORY_TIMEOUT} s)"
    out = proc.out
    if proc.returncode == 2 or "prevented further checking" in out:
        return (f"mypy with installed types: could not run (mypy exited {proc.returncode} "
                "before checking the whole tree)")
    files: dict[str, int] = {}
    for line in out.splitlines():
        m = _MYPY_ERROR.match(line)
        if m and m.group("file").replace("\\", "/").startswith("swi3s_studio/"):
            f = m.group("file").replace("\\", "/")
            files[f] = files.get(f, 0) + 1
    if proc.returncode != 0 and not files:
        return "mypy with installed types: could not run (no error line could be read)"
    return (f"mypy with installed types: {sum(files.values())} errors in {len(files)} files "
            f"({sys.platform} only; the ratchet's counts are unchanged)")


def check_mypy_typed() -> Result:
    """The advisory mypy run: its note goes to the summary, and it never decides the run."""
    _step("mypy with the installed types (advisory)")
    note = _typed_mypy_note()
    print(f"  {note}")
    return Result(Outcome.NO_RESULT if "could not run" in note else Outcome.PASS, [note])


_SCAN_COUNTS = re.compile(r"\((\d+) structural, (\d+) site-specific\)")


def check_leaks() -> Result:
    """Structural leak scan. Always runs: the built-in patterns need no configuration, and a
    check that only runs when someone remembers to configure it is not a check. Site-specific
    names come from $SWI3S_LEAK_PATTERNS (kept outside the repo).

    The site-specific half is a part not run, noted, when the variable is unset or the scan
    reports zero site patterns from it; a scan whose header names no pattern counts fails."""
    _step("leak scan (structural; site patterns via $SWI3S_LEAK_PATTERNS)")
    scan = _run([sys.executable, os.path.join("tools", "leak_scan.py")], capture=True)
    print(scan.out, end="")
    if scan.err:
        print(scan.err, end="", file=sys.stderr)
    result = outcome.from_exit(scan, tool="leak scan", child=Child.TOOL)
    counts = _SCAN_COUNTS.search(scan.out)
    if result.outcome is not Outcome.PASS:
        return result
    if counts is None:
        return Result(Outcome.FAIL, ["leak scan (its header names no pattern counts, so what it "
                                     "covered is unknown)"])
    if not os.environ.get("SWI3S_LEAK_PATTERNS"):
        result.notes.append("leak scan: site-specific patterns not run ($SWI3S_LEAK_PATTERNS "
                            "unset — structural checks only)")
    elif int(counts.group(2)) == 0:
        result.notes.append("leak scan: site-specific patterns not run ($SWI3S_LEAK_PATTERNS "
                            "names a file holding no patterns — structural checks only)")
    return result


SCREENSHOTS_DIR = os.path.join("build", "screenshots")


def check_screenshots() -> Result:
    """tools/screenshots.py: the three modes in light and dark, started in each theme and
    switched live, checked for faults and laid out on a contact sheet for review. It runs on
    the native windowing platform (the gate's offscreen setting is dropped), so the platform's
    own style is the one checked; with no display it falls back to offscreen, and the native
    style is a part not run, noted."""
    _step(f"screenshots (tools/screenshots.py, into {SCREENSHOTS_DIR})")
    env = _env()
    env.pop("QT_QPA_PLATFORM", None)
    shots = _run([sys.executable, os.path.join("tools", "screenshots.py"),
                  "--out", os.path.join(_ROOT, SCREENSHOTS_DIR)], env=env, capture=True)
    print(shots.out, end="")
    result = outcome.from_exit(shots, tool="screenshots (see build/screenshots/report.txt)",
                               child=Child.TOOL)
    if result.outcome is not Outcome.PASS and shots.err:
        print(shots.err[-4000:], end="", file=sys.stderr)
    elif "NOTE: no display" in shots.out:
        result.notes.append("screenshots: the native style not run (no display here; the "
                            "offscreen platform was checked)")
    return result


def check_native_coverage() -> Result:
    """tools/native_coverage.py: the native core's line and branch coverage from an
    instrumented build, measured and reported (build/native-coverage/report.txt), with no
    floor. No result where clang's coverage tools are missing (Windows builds through MSVC)."""
    _step("native coverage (tools/native_coverage.py, an instrumented core)")
    result = outcome.from_exit(_run([sys.executable, os.path.join("tools", "native_coverage.py")]),
                               tool="native coverage", child=Child.TOOL)
    if result.outcome is Outcome.NO_RESULT:
        result.notes = ["native coverage: not run (clang++, llvm-profdata or llvm-cov missing "
                        "here)"]
    return result


def check_exception_paths() -> Result:
    """tools/exception_paths.py: every `except` handler and `raise` in a function changed
    since the previous release tag, or `--base`, is executed by a test (docs/TESTING.md
    §1.1)."""
    _step("exception paths (tools/exception_paths.py, the changed functions' handlers and "
          "raises)")
    base = ["--base", _BASE] if _BASE else []
    return outcome.from_exit(_run([sys.executable, os.path.join("tools", "exception_paths.py"),
                                   "-n", str(_workers()), *base]),
                             tool="exception paths", child=Child.TOOL)


def check_diagram_cover() -> Result:
    """tools/diagram_cover.py: the platform scope reaches every branch of the term diagram
    and the whole-inequality view (swi3s_studio/ui/timing_diagram.py,
    swi3s_studio/ui/inequality_diagram.py) the full sweep reaches (docs/TESTING.md §1.1)."""
    _step("diagram cover (tools/diagram_cover.py, the platform scope's diagram branches)")
    return outcome.from_exit(_run([sys.executable, os.path.join("tools", "diagram_cover.py")]),
                             tool="diagram cover", child=Child.TOOL)


def check_native_cpp() -> Result:
    """An external native C++ suite, run through the shell script that $SWI3S_NATIVE_CPP_SUITE
    names. Opt-in (`--only native-cpp`): not part of the full gate, and an unset variable or a
    missing script is no result, not a silent skip."""
    _step("native C++ suite ($SWI3S_NATIVE_CPP_SUITE)")
    runner = os.environ.get("SWI3S_NATIVE_CPP_SUITE", "")
    if _WINDOWS or not runner or not os.path.isfile(runner):
        return Result(Outcome.NO_RESULT, ["native C++ suite: not run (set "
                                          "SWI3S_NATIVE_CPP_SUITE to the runner script; bash "
                                          "required)"])
    return outcome.from_exit(_run(["bash", runner]), tool="native C++ suite",
                             child=Child.CHECKER)


_VERBOSE = False
_MODE = "commit"             # commit | guest | release, from the command line
_ON_GUEST = False            # --on-guest: a test guest, which leaves _DEV_ONLY to the
                             # development machine
# Checks the development machine runs for every platform (docs/TESTING.md §1.1): what they
# find does not depend on where they run.
_DEV_ONLY = ("single-process", "exception-paths", "native-coverage", "diagram-cover")
# Checks whose result is a note in the summary and never decides the run.
_ADVISORY = frozenset({"mypy-typed"})

# Seconds a stage may take before the summary names it (docs/TESTING.md §1.1).
_BUDGETS = {"commit": 600, "guest": 1200}

# name -> (check, the stages it runs in, skipped by --quick). Order is run order. Each is
# looked up when it runs (the lambdas), so a test can stub a check by its module name.
_ALL = frozenset({"commit", "guest", "release"})
_CHECKS = {
    "native": (lambda: check_native(), _ALL, False),
    "suite": (lambda: check_suite(), _ALL, False),
    "perf": (lambda: check_pytest("perf", "pytest perf"), _ALL, True),
    "diagram-cover": (lambda: check_diagram_cover(), frozenset({"release"}), False),
    "single-process": (lambda: check_pytest(_SINGLE_PROCESS_SCOPE, "pytest single-process",
                                            timeout=_SINGLE_PROCESS_TIMEOUT),
                       frozenset({"release"}), False),
    "exception-paths": (lambda: check_exception_paths(), frozenset({"release"}), False),
    "ruff": (lambda: check_tool("ruff", ["check", "."], "ruff",
                                "python -m pip install -r requirements-dev.txt"),
             frozenset({"commit", "release"}), False),
    "mypy": (lambda: check_mypy(), frozenset({"commit", "release"}), False),
    "mypy-typed": (lambda: check_mypy_typed(), frozenset({"commit", "release"}), False),
    "leaks": (lambda: check_leaks(), _ALL, False),
    "screenshots": (lambda: check_screenshots(), _ALL, False),
    "native-coverage": (lambda: check_native_coverage(), frozenset({"release"}), False),
    "native-cpp": (lambda: check_native_cpp(), frozenset(), False),
}


def _only_names(argv: list[str]) -> list[str]:
    """The names in --only's comma-separated value: empty when there is no value."""
    i = argv.index("--only")
    return [n for n in (argv[i + 1] if i + 1 < len(argv) else "").split(",") if n]


def _only_problem(argv: list[str]) -> str | None:
    """Why --only's value is not a list of known checks, or None (also when there is no
    --only). An unknown name is an error, not a silently empty run."""
    if "--only" not in argv:
        return None
    names = _only_names(argv)
    unknown = [n for n in names if n not in _CHECKS]
    if not names or unknown:
        return (f"--only needs a comma-separated list of {', '.join(_CHECKS)}"
                + (f" (unknown: {', '.join(unknown)})" if unknown else ""))
    return None


def _selected(argv: list[str]) -> list[str] | None:
    """The checks named by --only (None = the stage's checks); the names are valid once
    `_bad_arguments` has passed."""
    return _only_names(argv) if "--only" in argv else None


_FLAGS = frozenset({"--guest", "--release", "--on-guest", "--quick", "--verbose", "--only",
                    "--base"})
_VALUED = ("--only", "--base")           # the options that take the next argument as a value
_BASE: str | None = None                 # --base: the exception-paths check's base


def _value(argv: list[str], flag: str) -> str | None:
    """The argument after `flag` in `argv`, or None when `flag` is absent or last."""
    if flag not in argv:
        return None
    i = argv.index(flag)
    return argv[i + 1] if i + 1 < len(argv) else None


def _bad_arguments(argv: list[str]) -> str | None:
    """Why `argv` is not a valid command line, or None. An unknown option, the two stages
    together, --quick with a stage (it trims the commit gate only) and --on-guest without a
    stage are errors: a mistyped or mismatched command line must not run a different gate and
    report PASS."""
    args = argv[1:]
    values = {args.index(f) + 1 for f in _VALUED if f in args}
    unknown = [a for i, a in enumerate(args) if i not in values and a not in _FLAGS]
    if unknown:
        return f"unknown argument(s): {' '.join(unknown)} (known: {' '.join(sorted(_FLAGS))})"
    if "--guest" in args and "--release" in args:
        return "--guest and --release name two stages; give one (--release --on-guest is the " \
               "release gate on a guest)"
    stage = next((a for a in ("--guest", "--release") if a in args), None)
    if "--quick" in args and stage:
        return f"--quick trims the commit gate only; {stage} runs its perf ceilings"
    if "--on-guest" in args and not stage:
        return "--on-guest goes with a stage: --release --on-guest or --guest --on-guest"
    problem = _only_problem(argv)
    if problem or "--base" not in args:
        return problem
    base = _value(args, "--base")
    if not base or base.startswith("-"):
        return "--base needs a git revision: the exception-paths check's base"
    only = _selected(argv)
    if not ("exception-paths" in only if only is not None else
            stage == "--release" and "--on-guest" not in args):
        return "--base sets the exception-paths check's base; run that check (--release, or " \
               "--only exception-paths)"
    return None


def _tolerant_output() -> None:
    """Make stdout and stderr write a character their encoding cannot hold as a '?' rather
    than raise: the tool echoes test and tool output, and a Windows console or redirected log
    is often cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def main() -> int:
    global _VERBOSE, _MODE, _ON_GUEST, _BASE
    problem = _bad_arguments(sys.argv)
    if problem:
        print(f"gate: {problem}", file=sys.stderr)
        return 2
    _tolerant_output()
    _BASE = _value(sys.argv, "--base")
    quick = "--quick" in sys.argv
    _ON_GUEST = "--on-guest" in sys.argv
    _VERBOSE = "--verbose" in sys.argv
    _MODE = "guest" if "--guest" in sys.argv else "release" if "--release" in sys.argv \
        else "commit"
    only = _selected(sys.argv)
    print(f"{_MODE} gate — {sys.platform}, python {sys.version.split()[0]}"
          f"{' (--quick)' if quick else ''}"
          f"{' (--only ' + ','.join(only) + ')' if only else ''}")

    took: dict[str, float] = {}
    results: dict[str, Result] = {}
    for name, (check, stages, quick_skip) in _CHECKS.items():
        if only is not None:
            run = name in only
        else:
            run = (_MODE in stages and not (quick and quick_skip)
                   and not (_ON_GUEST and name in _DEV_ONLY))
        if run:
            start = time.monotonic()
            results[name] = outcome.check(name, check)
            took[name] = time.monotonic() - start
    return _summary(results, took, only, quick)


def _summary(results: dict[str, Result], took: dict[str, float], only: list[str] | None,
             quick: bool) -> int:
    """Print the summary of `results` and return outcome.verdict's exit status."""
    print("\n=== gate summary ===")
    total = sum(took.values())
    print("  time: " + ", ".join(f"{n} {s:.0f} s" for n, s in took.items())
          + f"; total {total:.0f} s")
    budget = _BUDGETS.get(_MODE)
    if only is None and budget is not None and total > budget:
        print(f"  OVER BUDGET: the {_MODE} gate took {total:.0f} s against {budget} s "
              f"(docs/TESTING.md §1.1)")
    required = {n: r for n, r in results.items() if n not in _ADVISORY}
    parts = [note for r in required.values() if r.outcome is Outcome.PASS for note in r.notes]
    failed = [f"{n}: {'; '.join(r.notes) or r.outcome.value}" for n, r in required.items()
              if r.outcome in (Outcome.FAIL, Outcome.ERROR)]
    empty = [f"{n}: {'; '.join(r.notes)}" for n, r in required.items()
             if r.outcome is Outcome.NO_RESULT]
    for title, items in (("NOT RUN HERE", parts), ("NO RESULT", empty)):
        if items:
            print(f"  {title} ({len(items)}):")
            for n in items:
                print(f"    - {n}")
    advisory = [note for n, r in results.items() if n in _ADVISORY for note in r.notes]
    if advisory:
        print("  ADVISORY (not part of the result):")
        for n in advisory:
            print(f"    - {n}")
    code = outcome.verdict(results, advisory=_ADVISORY)
    scope = f"{', '.join(only)} only — a partial run, not the gate" if only is not None else \
        f"every applicable check of the {_MODE} gate"
    if code == 1:
        print(f"  FAIL ({len(failed)}):")
        for f in failed:
            print(f"    - {f}")
    elif code == 3:
        print(f"  NO RESULT ({scope}): no check failed, but "
              + ("no check that decides the result ran" if not empty else
                 "a check above compared nothing"))
    else:
        print(f"  PASS ({scope})" if only is not None else f"  PASS — {scope} is green")
        if only is None and quick:
            print("  (--quick SKIPPED the perf ceilings — not the commit gate)")
        if only is None and _MODE == "guest":
            print("  (the guest scope: not the release gate, which is --release)")
        if only is None and _MODE == "release" and _ON_GUEST:
            print(f"  (on a guest: {' and '.join(_DEV_ONLY)} are the development machine's)")
    return code


if __name__ == "__main__":
    outcome.tool_main(lambda _argv: main())
