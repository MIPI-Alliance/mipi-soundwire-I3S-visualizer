"""The outcome of each check a tool runs, and the exit status a run of checks ends with.

    result = outcome.check("ruff", lambda: outcome.from_exit(proctree.run(...), tool="ruff",
                                                             child=Child.CHECKER))
    code = outcome.verdict({"ruff": result, ...}, advisory={"mypy-typed"})

A check ends with one of four outcomes: PASS; FAIL, it found a problem; NO_RESULT, it compared
nothing (its note says why: not comparable here, not run here); ERROR, it could not run or
crashed. Every child process's exit becomes an outcome through `from_exit` alone, by the row
of the kind of child the caller says it ran, whatever the command's spelling:

| child                                      | 0    | 1     | 2     | 3         | 4     | 5         |
|--------------------------------------------|------|-------|-------|-----------|-------|-----------|
| TOOL, a tools/ script                      | PASS | FAIL  | ERROR | NO_RESULT | ERROR | ERROR     |
| PYTEST                                     | PASS | FAIL  | ERROR | ERROR     | ERROR | NO_RESULT |
| CHECKER: ruff, mypy, the native C++ suite  | PASS | FAIL  | ERROR | ERROR     | ERROR | ERROR     |
| COMMAND, any other                         | PASS | ERROR "<command> exited N" for any other status    |

A status the table does not name is ERROR. A child killed by a signal is ERROR; one that timed
out is FAIL. pytest's 5 is "no tests collected", under a -m expression or not. pytest's 0 is
PASS only when pytest reported its tests: the JUnit XML file named by `report` counts at least
one, or, with no `report`, the captured output's last line is pytest's summary of counts. A 0
without that report is ERROR "exited 0 without reporting its tests" (`pytest_reported`).

`verdict`: among the checks that are not advisory, `error_status` (1 unless the caller says)
when one is ERROR; else 1 when one is FAIL; else 3 when one has no result or no such check
ran; else 0. An advisory check's result is a note and never decides.

`tool_main(fn)` runs `fn(sys.argv[1:])` under proctree.interruptible() and exits with its
status; an exception it raises is one line on stderr and exit 2. The exit statuses of every
tool under it: 0 pass, 1 found a problem, 2 could not run (a crash included), 3 no result.
"""
from __future__ import annotations

import enum
import os
import re
import signal
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NoReturn

import proctree


class Outcome(enum.Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    NO_RESULT = "NO RESULT"
    ERROR = "ERROR"


@dataclass
class Result:
    outcome: Outcome
    notes: list[str] = field(default_factory=list)


def check(name: str, fn: Callable[[], Result]) -> Result:
    """`fn()`'s Result; an exception it raises is ERROR naming the check, the type and the
    message."""
    try:
        return fn()
    except Exception as e:                  # noqa: BLE001 — a check's crash is its result
        return Result(Outcome.ERROR, [f"{name}: {type(e).__name__}: {e}"])


class Child(enum.Enum):
    TOOL = "a tools/ script"
    PYTEST = "pytest"
    CHECKER = "a checker"
    COMMAND = "a command"


_TABLE = {Child.TOOL: {0: Outcome.PASS, 1: Outcome.FAIL, 3: Outcome.NO_RESULT},
          Child.PYTEST: {0: Outcome.PASS, 1: Outcome.FAIL, 5: Outcome.NO_RESULT},
          Child.CHECKER: {0: Outcome.PASS, 1: Outcome.FAIL},
          Child.COMMAND: {0: Outcome.PASS}}
_WORDS: dict[object, str] = {(Child.PYTEST, Outcome.FAIL): "tests failed",
          (Child.PYTEST, Outcome.NO_RESULT): "no tests collected",
          (Child.PYTEST, 2): "interrupted", (Child.PYTEST, 3): "internal error",
          (Child.PYTEST, 4): "usage error",
          Outcome.FAIL: "found a problem", Outcome.NO_RESULT: "no result",
          Outcome.ERROR: "could not run"}


# pytest's last line at the end of a session: its counts, "=" framed above -q.
_SUMMARY = re.compile(r"=*\s*\d+ (passed|failed|skipped|deselected|xfailed|xpassed|errors?"
                      r"|warnings?)\b")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def pytest_reported(run: proctree.Run, report: str | None = None) -> bool:
    """True when pytest reported the tests it ran (module docstring): the JUnit XML file
    `report` counts at least one test, or, with no `report`, the last non-blank line of
    `run.out` is pytest's summary of counts."""
    if report is not None:
        try:
            root = ET.parse(report).getroot()
        except (OSError, ET.ParseError):
            return False
        suites = [root] if root.tag == "testsuite" else root.iter("testsuite")
        return sum(int(s.get("tests", "0") or 0) for s in suites) > 0
    lines = [ln for ln in _ANSI.sub("", run.out).splitlines() if ln.strip()]
    return bool(lines) and _SUMMARY.match(lines[-1].strip()) is not None


def from_exit(run: proctree.Run, *, tool: str, child: Child,
              report: str | None = None) -> Result:
    """The outcome of `run`, a child of kind `child`, by the table in the module docstring;
    `tool` names it in the note. `report` is the JUnit XML file a PYTEST child was asked to
    write (`pytest_reported`)."""
    code = run.returncode
    if run.timed_out:
        return Result(Outcome.FAIL, [f"{tool}: timed out"])
    if code < 0:
        name = signal.Signals(-code).name if -code in signal.Signals._value2member_map_ else -code
        return Result(Outcome.ERROR, [f"{tool}: killed by {name}"])
    got = _TABLE[child].get(code, Outcome.ERROR)
    if got is Outcome.PASS and child is Child.PYTEST and not pytest_reported(run, report):
        return Result(Outcome.ERROR, [f"{tool}: exited 0 without reporting its tests"])
    if got is Outcome.PASS:
        return Result(got)
    if child is Child.COMMAND:
        return Result(got, [f"{tool}: {os.path.basename(run.argv[0])} exited {code}"])
    word = _WORDS.get((child, got if got is not Outcome.ERROR else code)) or _WORDS[got]
    return Result(got, [f"{tool}: {word} (exit {code})"])


def verdict(results: dict[str, Result], *, advisory: frozenset[str] = frozenset(),
            error_status: int = 1) -> int:
    """The exit status of a run whose checks ended with `results` (module docstring)."""
    required = [r for n, r in results.items() if n not in advisory]
    if any(r.outcome is Outcome.ERROR for r in required):
        return error_status
    if any(r.outcome is Outcome.FAIL for r in required):
        return 1
    if not required or any(r.outcome is Outcome.NO_RESULT for r in required):
        return 3
    return 0


def tool_main(fn: Callable[[list[str]], int]) -> NoReturn:
    """Run a tool's `fn` (module docstring) and exit with its status."""
    with proctree.interruptible():
        try:
            code = fn(sys.argv[1:])
        except Exception as e:              # noqa: BLE001 — a crash is "could not run"
            print(f"{os.path.basename(sys.argv[0])}: could not run: {type(e).__name__}: {e}",
                  file=sys.stderr)
            code = 2
    raise SystemExit(code)
