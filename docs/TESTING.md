# SWI3S Studio — Testing Approach

> Status: living document. Update it whenever the test strategy changes — it is the
> reference for **auditing** test coverage as the app grows. Every `tests/test_*.py` is named
> here: `tests/test_testing_doc.py` fails the build on a suite this document does not mention,
> or on one it names that no longer exists.

## 1. Scope

SWI3S Studio decodes a non-trivial wire protocol (NRZS → 8b/10b → command transport
→ register snoop → SSP-anchored audio placement → descramble) and renders it through
a stateful Qt UI bound by one shared cursor. This document describes how it is tested,
so that coverage can be **audited** rather than assumed.

The guiding rule: **every behaviour a user could rely on should be pinned by a test,
and every fixed bug should leave a regression test behind.** When in doubt, prefer a
small deterministic test over a manual check.

### 1.1 Strategy: what runs where, and when

A test is run where it can fail. Behaviour that is the same on every platform is checked
once per change on the development machine; behaviour that depends on the platform is
checked on each platform; everything runs everywhere before a tag.

**Every test carries a marker for what it protects** (`pyproject.toml`, `markers`):

| marker | the test depends on | examples |
|---|---|---|
| `core` | nothing platform-specific: decode, timing arithmetic, parsers, goldens, tools | the decode round trips, `test_timing_timeline.py`, `test_timing_fmax_rate.py` |
| `gui` | widgets: it builds a view, a dialog or the main window | `test_links_gui.py`, `test_menus.py` |
| `platform` | the OS, the filesystem, text encodings and line ends, subprocesses, the Qt style or DPI, the Python version | `test_leak_scan.py`, `test_platform_metrics.py`, `test_exit_teardown.py`, `test_publish_sync.py` |
| `perf` | wall-clock ceilings, run alone in their own process | `test_perf.py` |
| `smoke` | not written in a test file: `tests/conftest.py` adds it to every test of a `CORE_SMOKE` file, the core files the platform scope runs whole, one per area | `test_swi3score.py`, `test_register_model.py` |

A test file marks itself with a module-level `pytestmark`, or marks each of its tests that
builds widgets with `@pytest.mark.gui` and leaves the rest `core`; a test may carry `gui` and
`platform` both. One with none of `gui`, `platform` or `perf` is `core` (`tests/conftest.py`
adds the marker, so `-m core` selects it, and adds `smoke` to every test of a `CORE_SMOKE`
file), and `--strict-markers` (`pyproject.toml`) refuses a
marker not in this table.

**The gui mark is observed, not read** (`tests/conftest.py`). A test with neither `gui` nor
`perf` fails with "builds widgets but is not marked gui" when a widget is built in its call or
by the setup of any fixture it uses, named as an argument or requested with
`request.getfixturevalue`, a wider-scoped fixture whose setup ran for an earlier test
included, whatever way it builds the widget, whatever container the test sits in (a function,
a method, an async test, a `unittest.TestCase`) and however the mark is spelled (`test_an_unmarked_widget_test_fails_and_a_marked_one_passes`,
`test_a_widget_a_broader_fixture_built_flags_every_unmarked_user`,
`test_a_temporary_widget_is_seen`). A widget built by the teardown of a fixture an unmarked
test used fails the test in whose teardown it ran, whatever the fixture's scope; one used only
by marked tests flags nothing
(`test_a_widget_built_in_a_fixtures_teardown_fails_its_unmarked_user`). A widget is seen by
the `QEvent.Create` its constructor sends. A test that builds nothing or makes only a QCoreApplication passes
(`test_a_test_that_builds_nothing_and_a_qcoreapplication_test_pass`). The limit: making the
QApplication is not observed, so a test that makes it and builds no widget is not flagged
(`test_a_test_that_only_makes_the_qapplication_is_not_flagged`); nor is a widget built only
on a platform where the test is skipped, which the platforms that run it see.

**The stages, their scope and their budgets.** The gate prints each check's wall time and
warns when the commit gate or the guest gate runs over its budget, so growth is seen when it
happens:

| stage | where | runs | budget |
|---|---|---|---|
| dev loop: `tools/changed_tests.py --run` (`-n N` caps the processes) | development machine | the test files the change touches, in parallel | a 2 min target, not timed |
| commit gate: `tools/gate.py` | development machine | everything, each file in its own process, several at once | 10 min |
| guest gate: `tools/gate.py --guest` | each test guest, per batch | the platform scope (`gui`, `platform` and `smoke`) with the diagram sweeps trimmed (below), perf, the leak scan and the screenshots | 20 min |
| release gate: `tools/gate.py --release` | every platform, before a tag | the commit gate everywhere, the diagrams' whole sweeps included; on the development machine also the single-process run of the `gui` tests, the exception-paths check, the native core's coverage and the diagram cover check; `tools/test_report.py` is run separately by hand before a tag (`python3 tools/test_report.py`) (a guest runs `--release --on-guest`) | none |
| CI | every push to `main` or a `vX.Y` branch, and every pull request | the whole suite once on ubuntu 3.14, under coverage; the platform scope on every other configuration; perf, lint and the installed package | — |

The guest gate leaves out ruff and mypy, which read the same source on every platform.

A test guest gates the tree exported without git. Whether the tree is a git checkout is
decided once, by `conftest.in_checkout`: `git rev-parse --show-toplevel` run in the tree
succeeds and names it, so neither an exported tree nor a dangling worktree link is one. A test
whose own code runs git in this tree carries `needs_checkout`, calls `skip_outside_checkout()`
(itself or through a fixture) or reads `IN_CHECKOUT`, and skips outside a checkout stating
the rule; no other module decides it. `tests/test_checkout_rule.py` scans for both, within
the limits its docstring declares; the authority is this git-less run on the guest, where a
test that needs a checkout and does not skip fails. Any other test that needs git makes its
own temporary repository.

On each guest the suite check runs every test file, and a file pytest cannot collect fails;
`test_every_module_imports_on_this_system` imports every module of tests/ and tools/ there and
fails on an import error. This decides what collects on Windows; the simulated Windows import
of `tests/test_platform_names.py` is a quick check with declared limits.

**The advisory mypy run.** Beside the ratchet (`--no-site-packages`, so numpy and PySide6 resolve
to `Any`), the commit and release gates run mypy once over `swi3s_studio` with site-packages, so
the installed numpy and PySide6 types apply (`mypy-typed`, `check_mypy_typed` in `tools/gate.py`;
this platform only). Its count is printed in the gate summary under `ADVISORY`; it never fails the
gate and is never listed as not run. A run that cannot complete (mypy missing, a blocking error,
output it cannot read, over ten minutes) is stated in the same place as `could not run`. The
ratchet's baseline and counts are not affected by it.

**The diagram sweeps on the platform scope.** A run whose `-m` expression is the
platform scope's (`tests/conftest.py`, `platform_scope`: the guest gate and CI's platform
jobs) trims six sweeps of the term diagram's two test files (`test_timing_diagram_layout.py`,
`test_timing_diagram.py`) and the case sweeps of the whole-inequality view's
(`test_inequality_diagram.py`), skipping each case it leaves out with a reason naming the
platform scope (`timing_diagram_support.left_to_the_full_suite`). A sweep over every leg and term at one input set
is split into parts (`tests/timing_diagram_support.py`, `PARTS`): `whole`, every (leg, term)
pair; `cover`, a subset holding every leg and every term key at least once (18 or 19 of
about 90 pairs); `rest`, the other pairs. The platform scope runs, and leaves out:

| sweep | runs | leaves out |
|---|---|---|
| no-overlap (`test_no_text_overlaps_another_or_a_line_and_all_stays_in_its_plot`) | the default inputs (`inputs 0`) at stacked 380, stacked 900 and side by side 1580; `inputs 1` to `inputs 4`, the EDE pairing and the SoundWire Manager at stacked 380; the cases `_COVER` lists | the stacked 900 and side by side 1580 cases of every input set but the default: 12 tests |
| wide-glyph (`test_no_text_overlaps_another_or_a_line_with_wide_glyphs`) | stacked 380 | stacked 900 and side by side 1580: 2 tests |
| same-spots (`test_a_panels_labels_take_the_same_spots_wherever_the_panel_sits`) | the default inputs' `cover` at stacked 380, every panel top | the `rest` at stacked 380, and stacked 900 and side by side 1580 whole: 3 tests |
| reference-label (`test_a_reference_label_sits_away_from_the_resting_edge`) | the default inputs `whole`; two UIs of handover and SW13 at 1.2 V, `cover` | those two input sets' `rest`: 2 tests |
| panel-height (`test_a_panel_paints_within_the_height_reserved_for_it`) | the default inputs `whole`; SW13 at 1.2 V, `cover` | SW13's `rest`: 1 test |
| every-term (`test_timing_diagram.py`, `test_every_term_of_every_leg_paints`) | the default inputs `whole`; the other four input sets, `cover` | those four input sets' `rest`: 4 tests |

The reference-label, panel-height and every-term sweeps paint at 900 px, their one width.
A test of the whole-inequality view that sweeps its column pairs (`_CASES`) runs, on the
platform scope, only the cases `_PLATFORM` lists. Every other test of the three files runs
whole. The whole suite (the commit gate, the release gate on every platform, CI's `core` job)
runs every case of every sweep, and the `_COVER` cases are skipped there, as its sweep holds
them.
`tools/diagram_cover.py`, the release gate's `diagram-cover` check on the development machine,
runs the three diagram test files (`FILES`) under branch coverage of `ui/timing_diagram.py`
and `ui/inequality_diagram.py` (`TARGETS`), the platform scope and then the tests it
skipped, and fails naming each arc only the skipped tests reach and the tests that reach it;
a case reaching it then goes into `_COVER` (term diagram) or `_PLATFORM` (whole-inequality
view). It takes no options
(exit 2 for any), exits 1 when a run fails or the platform scope skips nothing, and runs on
the development machine's fonts: a guest's platform fonts can lay a label out on another
branch.
`tools/exception_paths.py`, the release gate's `exception-paths` check on the development
machine and the one a review runs by name (`tools/gate.py --only exception-paths --base REF`), finds the
functions the change touches (the diff against the previous release tag, or `--base REF`, with
the untracked files, under `swi3s_studio/` and `tools/`), runs the test files
`tools/changed_tests.py` selects for the files holding their `except` handlers and `raise`
statements once under coverage of those files, child Python processes included, and
fails naming each handler whose body or `raise` whose line no test executed. A target coverage
cannot see (no statement it counts, as under `# pragma: no cover`) is reported excluded and is
no finding. It has no result when its scope is empty (no change, no handler or raise in the
changed functions, or every one excluded), when
there is no previous release tag and no `--base`, when coverage cannot run, pytest collects
nothing, or it is started inside its own test run (`NESTED`). Its scope and limits are its module docstring. For a change to any package module
the selection reaches most of the suite, so the check costs a run of the suite under coverage;
it runs in the release gate, not the commit gate.

`tools/gate.py` refuses, with exit 2, an unknown option, `--guest` together with `--release`,
`--quick` with either stage (it trims the commit gate only), an `--only` with no value or an unknown check name, and `--on-guest` without a stage
(`--release --on-guest` is the release gate on a guest, `--guest --on-guest` the guest scope
there). A test file that runs
longer than 30 minutes (60 on Windows) is killed with every process it started and counted as a failure.
Any other process a check runs that outlives two hours (`_STAGE_TIMEOUT`; the single-process run, its own cap `_SINGLE_PROCESS_TIMEOUT`) is ended with every process it started, and its check is a named failure; the gate goes on to the next check. An exception in a check is that check's named error, and the gate goes on, the next check's children included, whether the gate runs from `main()` or under `tool_main` (`test_a_check_that_raises_is_a_named_error_and_the_gate_goes_on`, `test_the_real_check_failures_are_named`, `test_a_raising_suite_leaves_the_next_checks_runs_free`). An exception a caller handles, whatever `interruptible()` levels it left, leaves the next run free to start in any thread; runs are refused only inside `proctree.closed()` (`test_a_run_starts_after_a_handled_exception_left_interruptible_levels`, `test_closed_refuses_runs_from_every_thread_until_its_block_is_left`). Every child exit becomes PASS, FAIL, NO RESULT or ERROR through the one table in `tools/outcome.py`, by the kind of child the caller names (a tools/ script, pytest, a checker, any other command), whatever the command's spelling; pytest collecting no test is NO RESULT, under the gate's own `-m` too, a failing native C++ suite is FAIL, and a leak scan that crashes exits 2 and is ERROR (`test_each_check_maps_each_child_exit`, against the table written out in the test, `test_the_one_exit_table`, `test_verdict_ranks_error_then_fail_then_no_result`, `test_a_leak_scan_crash_is_an_error`). pytest's exit 0 passes only when pytest reported its tests: the JUnit XML report the caller asked for counts one, or, with none asked for, the captured output ends with pytest's summary of counts; a file whose process exits 0 before its tests ran is a named failure of the suite, of check 6 and of changed_tests' and exception_paths' runs (`test_a_pytest_exit_0_passes_only_when_pytest_reported_its_tests`, `test_a_file_whose_pytest_exits_0_before_its_tests_ran_fails_the_suite`, `test_the_assembled_suite_exiting_0_before_its_tests_ran_is_a_failure`, `test_a_streamed_pytest_run_passes_by_the_report_it_asked_for`). Run by an interpreter without psutil, leak_scan, name_review, mypy_gate, changed_tests, the gate and publish_tree each exit 2 naming psutil (`test_a_tool_run_without_psutil_could_not_run_and_names_it`). An interrupted, timed-out or finished tool ends every process it started and their descendants, in any process group or session, one whose parent has ended included; every descendant of a process found, by its token, by the child's group or by ancestry, is found in turn, so a process whose environment cannot be read (cleared, or a platform binary's that macOS hides) is missed only when it has left the group and it, or an ancestor of it, had lost its parent, every process from it up to that one outside the group and unreadable (`tools/proctree.py`; `test_an_interrupted_tool_leaves_no_descendant`, over changed_tests and the gate, SIGINT to the tool or its group, SIGTERM and SIGHUP, a descendant in the group, in its own session, orphaned and under a nested run, as the interpreter or as /bin/sleep; `test_a_descendant_is_ended_after_a_normal_exit_or_a_timeout`, over the same shapes and leaves and a leaf under a living intermediate, each in the child's group or a session of its own; `test_a_descendant_that_clears_its_environment_is_the_stated_limit`); the child is reaped only after the last signal to its group, whether the run ends by its child's exit, a timeout or `closed()`, and a run with nothing left to end takes no grace (`test_every_signal_to_the_childs_group_is_sent_while_its_pid_is_held`, `test_a_run_whose_child_leaves_nothing_takes_no_grace`), and every tool starts its children through it (`test_every_tool_starts_its_children_through_proctree`); an interrupted release tool (publish_tree's native core build, its suite on the assembled tree, its leak scan and name review steps, and leak_scan and name_review run whole) leaves no descendant and no unreaped child, under SIGTERM, SIGHUP, SIGINT to the tool and SIGINT to its group (`tests/test_release_interrupt.py`). `changed_tests --run` forwards an interrupt to pytest as SIGINT (`test_changed_tests_forwards_the_interrupt_to_pytest`) and exits 0 when the picked tests pass, 1 when one fails, 2 when pytest could not run and 3 when nothing was compared: pytest collected no test, or a package or native file is unmapped and no test failed (`test_changed_tests_run_maps_pytests_exit`); mypy_gate exits 2 on a damaged baseline (`test_mypy_gate_exits_2_on_a_damaged_baseline`) and 1, naming it, for a `.pyi` stub beside a module of the package, which would hide the module from mypy, before mypy runs (`test_mypy_gate_refuses_a_stub_beside_a_module`); changed_tests names a source or script it cannot read for any reason (a syntax error, an undecodable byte, a null byte, no permission, nesting too deep to parse or to walk), in any role, conftest and a shell script included, and goes on with it reaching every file, so its selection holds every test the intact checkout selects (`test_changed_tests_names_an_unreadable_source_and_goes_on`, `test_an_unreadable_source_is_named_and_reaches_every_file`).
`native-coverage` reports only the sources under `native/` and fails when the report lists
none. The exit codes of `tools/leak_scan.py` and `tools/name_review.py` are in
`docs/DEVELOPMENT.md`, "Pre-flight before publishing a release".
`tools/changed_tests.py` runs, for a changed file, every test file that reaches it along the references `tools/pysource.py` reads from each source's syntax tree: an import in each spelling and context `tests/import_spellings.py` generates, code or script string (`test_a_module_selects_the_test_importing_it_in_each_generated_spelling`), which also runs the package `__init__` files the import runs; a load by `import_module` or `monkeypatch.setattr`, its module given, through a name or as a branch of a conditional expression, or by `-m`, given or through a name; a path in each spelling `tests/path_spellings.py` generates (a join or pathlib chain holding `..`, a join or pathlib chain whose later part is absolute and starts it again, a part pysource cannot read holding `/`, a whole stem or the rest of a name, an f-string or `+` on the root, a word of a command string, a constant imported from a helper, a function that builds paths called from a loop, under `parametrize` or with an argument pysource cannot read, which stands as an unknown part, so no call in tests/ or tools/ of a builder whose body builds a path from the root names nothing (`test_no_builder_call_in_tests_or_tools_reads_as_unknown`), the call resolved to the function the file defines or imports by that name, never to another file's: a path given to a local function or a method that shares a builder's name is a path of its own, as is one given, one or two functions deep, to a name the calling function binds itself over an imported builder's, by a def, a parameter, an assignment, a `for` or `with` target or a lambda parameter, in `test_the_selection_equals_reachability_over_generated_source`), anchored at the root through `__file__`, a part pysource cannot read standing for any string, `/` included, so a variable stem or the rest of a name selects for a file in any directory below (`test_a_path_selects_the_test_building_it_in_each_generated_spelling`, each spelling checked against the path Python builds); a directory listed with `glob.glob` with or without `recursive=True`, pathlib's `glob`, `rglob` or `iterdir`, `os.listdir`, `os.walk` or `git ls-files`, the root included, which selects exactly the files the call lists when run (`test_a_listing_selects_exactly_the_files_the_call_lists`, over each form, the root, a directory and one below it, and patterns with and without `**`; `test_a_file_a_test_names_or_lists_selects_it`); and any chain of these through test files, helpers, tools and package modules (`test_the_selection_equals_reachability_over_generated_source`, 200 generated checkouts compared by equality, `test_a_test_files_reach_counts_for_the_test_files_importing_it`, `test_a_data_file_selects_every_test_reaching_a_module_naming_it`, `test_a_tool_change_selects_the_tests_loading_it`). A test that imports a package also runs for the package's modules. `tests/conftest.py` and the files it imports directly run every test file (`test_a_helper_conftest_imports_selects_every_test`); what those files import in turn runs the tests that reach it themselves, and a conftest function's paths run the tests that import and call it, a fixture's the tests that request it (`test_a_path_a_conftest_helper_names_selects_its_callers_and_no_more`); nothing else selects every test file (`test_only_conftest_reach_selects_every_test_file`). A change under `native/` runs every test reaching `swi3score` (`test_a_native_change_selects_every_test_reaching_the_core`); a change to `tests/conftest.py`, `pyproject.toml` or a requirements file runs everything. A source or script that cannot be read, for any reason, is named and reaches every file (`test_an_unreadable_source_is_named_and_reaches_every_file`, over the test, helper, tool, package, conftest and script roles and each reason); a valid source nested 1000 deep, a string built by `+` that pysource reads by Python recursion, is read, reaching only its real dependents, under a recursion limit its reading fits in, and named and selected by every change under one it does not, each case setting its limit so both run on every interpreter (`test_a_deep_source_is_read_where_it_parses_and_named_where_it_does_not`); and a PEP 263 encoding declaration is honoured (`test_a_source_with_an_encoding_declaration_is_read`). Not mapped: a path whose every part is a non-constant, a directory listed only through a variable root, a file the native core opens itself, a word in a comment or docstring, and the spellings `tools/pysource.py`'s docstring names as not read (among them a constant reached by a dotted module path or re-exported through more than one module, a path bound as a class attribute, a directory given to a call that is no listing, a listing's directory given by keyword, `os.scandir` and `glob.iglob`, loads other than `import_module`, `setattr` and `-m`, `str.format` and `%`, `joinpath`, `os.pardir`, `with_suffix`, and glob classes; `test_a_spelling_pysource_does_not_read_selects_nothing`); the commit gate's whole suite is the backstop. A path no test file reaches is printed as `not mapped`. With `--run`, a changed `swi3s_studio/` or `native/` file that no test file covers exits 3 when the picked tests pass and 1 when one fails, naming it and the gate (`test_run_fails_when_a_changed_package_or_native_file_has_no_test`, `test_an_uncovered_package_file_exits_3_unless_a_picked_test_fails`).
`tools/package_smoke.py` takes no options and `tools/mypy_gate.py` only `--update` and `--allow-incomparable`; anything else is refused with exit 2 before any work.

The release commit's own exception stands (DEVELOPMENT.md, release checklist step 3).

**Running in parallel.** The gate's suite check runs each test file in a process of its own,
one per CPU at a time (`SWI3S_TEST_WORKERS` overrides the count; blanks around the number are ignored), which catches a teardown
crash and gives the suite's result in one run. The heaviest files (`_SPLIT` in
`tools/gate.py`) are each spread over several workers of their own (pytest-xdist,
`--dist load`): the run takes as long as its slowest file. A file in `_SPLIT` keeps its tests
independent of order (`test_the_files_that_would_serialize_the_run_are_spread_over_workers`). Run directly, `pytest -n auto --dist loadfile` keeps each file in one
worker. Every test gets its own settings file (`conftest.py`), which is what parallel
workers need. `perf` never runs in parallel. The single-process run, which catches state
leaking from one file to the next, runs the `gui` tests (`-m "gui and not perf"`) in one
process: state that outlives a file is a widget or a window, and `conftest.py` fails a test
that builds a widget without the `gui` mark. It runs only in the release gate, on the
development machine: a leak between files is a property of the tests, not of the platform. It
has its own cap, 10200 s (`_SINGLE_PROCESS_TIMEOUT` in `tools/gate.py`, a measured run of the
scope on a quiet development machine × 1.5), in place of `_STAGE_TIMEOUT`; a run past it is a
named failure.

**What a test costs.** Building the main window is the largest single cost in the suite.
A test builds it only when the behaviour crosses panes; otherwise it builds the view under
test alone. Building the window must stay cheap: nothing it builds recomputes what it
already has (a theme switch redraws the Timing Calculator's results rather than recomputing
them).

**What is measured.**
- **Time:** the gate prints each check's wall time, and each suite run writes every file's
  wall time and every test's setup + call + teardown (the test id whole, spaces in a
  parametrized id included) to
  `build/test-durations/<platform>.txt`, or `<platform>-guest.txt` for `--guest`, so one scope's
  run never replaces the other's record; the gate orders the next run of the same scope by it,
  and skips a line that does not parse.
- **Coverage** (`pyproject.toml`, `[tool.coverage.run]`): lines and branches of
  `swi3s_studio` and `tools/`, and of the subprocesses a test starts (`patch = subprocess`).
  CI's floor is the measured figure less a margin. The release gate measures the native core
  from an instrumented build (`tools/native_coverage.py`, clang's `llvm-cov`), where those
  tools exist, and reports it in `build/native-coverage/report.txt` with no floor.
- **The test report** (`tools/test_report.py`, before a tag): the suite with one coverage
  context per test, written to `build/test-report/report.md` — coverage per subsystem, the
  files with the most lines unrun, each test's lines no other test runs, the tests one other
  test covers entirely, the lines only one test reaches, and the slowest files and tests.
  Line coverage cannot see test data, so a sweep over spec values reads as covering nothing
  new; read the redundancy beside the durations, not alone.

## 2. The two-layer system under test

```
   ┌────────────────────────────────────────────┐
   │  PySide6 UI  (swi3s_studio/ui/*)             │  ← headless GUI smoke test
   ├────────────────────────────────────────────┤
   │  Python app  (session, ingest, store,        │  ← Python unit/integration suites
   │  analysis, model, export)                     │
   ├────────────────────────────────────────────┤
   │  swi3score  (pybind11 module)                 │  ← Python end-to-end + C++ suite
   │  = the verified C++ decode core               │
   └────────────────────────────────────────────┘
```

The **C++ decode core is authoritative**. The decode classes live in
`native/swi3score/core/` and are maintained in this repository (so Studio builds
standalone), driven behind an `ISampleSource`/`Decoder` shim and exposed to Python via
pybind11 (`native/swi3score`).
Two consequences for testing:

1. Protocol correctness (8b/10b, CRC16, descrambler, placement, register packing) is
   tested **at the C++ layer** with spec vectors, and **again from Python** through the
   binding so we know the binding faithfully exposes it.
2. The Python app layer is tested against the core's output, not against a re-implemented
   oracle — so the app can't silently disagree with the decode.

> **Hard rule:** after editing anything under `native/` (including
> `native/swi3score/core/*`), you MUST rebuild the module before the Python
> tests mean anything:
> ```
> cd native && \
>   PYBIND11_INCLUDE="$(python3 -c 'import pybind11; print(pybind11.get_include())')" \
>   bash build_local.sh
> ```
> A stale `.so` tests the previous build.

## 3. Test layers

### 3.1 Native C++ primitive + round-trip suite
The primitive and round-trip tests of the C++ core (8b/10b, CRC16, descrambler, command
encode and parse, register snoop, column detection, per-port sample rate, WAV writer) belong
to a separate project that keeps its own copy of the decode classes. They are an external suite
and are not part of this tree. `tools/gate.py --only native-cpp` runs an external suite: set
`SWI3S_NATIVE_CPP_SUITE` to the suite's runner script (a bash script); without the variable
the check reports NOT RUN. In this tree the same rules are pinned through the binding
(`test_swi3score.py`, `test_symbols.py`, `test_native_*.py`), against spec-published vectors
where they exist (descrambler, 8b/10b), so they are not self-referential.

### 3.2 Python suites
Location: `tests/` in the checkout root, one concern per file, run by **pytest** (the only supported
entry point: see §6). Shared setup is `tests/conftest.py`: a short demo, the Qt
offscreen platform (on Windows reading the system's fonts, with Segoe UI as its default family), the two-Link fixture, the guards against an unpatched modal and an
exception in a Qt slot, a throwaway settings file, and closing each test's windows (§8).
The Timing test modules request `shared_compute` (`pytestmark`): within the module the
calculator's `compute` and the corner search's `_leg_margins` each read back an input they
evaluated before (`SharedCompute`, at most 4096 inputs held, least recently used dropped), so a
corner search a test repeats, or one another test of the module ran, is not evaluated again. A test whose function takes `monkeypatch`, or
that uses `no_toggle_ceiling`, runs with it off and computes every input afresh, and a result
read back is shared, so no test changes one. `SWI3S_SHARED_COMPUTE_AUDIT=1` evaluates every
read again and fails a test where the two differ.
`tone_snr(a)` and `worst_snr(a, window)` (single-tone SNR of a decoded PCM stream, whole or per
window) live in `tests/conftest.py` and are imported with `from conftest import ...`.
For tests of the tools, `load_tool(name)` imports `tools/<name>.py` by path. A test that builds a
git repository, or runs git in a directory that is not one, requests the `isolated_git` fixture and builds the repository with `git_in` and
`commit_files`. Under `isolated_git` git reads none of the machine's configuration, and GIT_DIR,
GIT_WORK_TREE, GIT_INDEX_FILE and the other repository-locating variables are removed, and git looks for a repository no higher than pytest's base temporary directory (GIT_CEILING_DIRECTORIES). `git_in`
always runs under `isolated_git_env()`. `publish_release_repo(repo, tool, app)` builds the
up/rel/pub repository that the `tools/publish_tree.py` tests read.

They split into three bands:

**Core-through-binding (does the C++ reach Python intact?)**
- `test_swi3score.py` — decode the synthetic demo (config + commit + scrambled stereo)
  and assert the control phases, snooped geometry, and reconstructed audio sine. The demo's
  PCM is the TPDF-dithered sine `tests/demo_samples.py` regenerates bit for bit (the shared
  mirror of Demo.cpp's sineSample and sineAt every demo-audio test compares against); each
  sample is within 1 LSB of the plainly rounded sine, about a third differ from it, and the
  error averages out (`test_the_demo_pcm_is_dithered_within_one_lsb`). A DSCR that disables a port drops it; one
  that enables a port (`make_dscr_enable_levels`) decodes it from its first sample while the
  running port keeps its phase, and the windowed re-decode across the commit agrees; one that
  enables a channel on a running port keeps the port's phase, flags no unexpected SSP, and the
  channel sends its first sample in the interval that starts at the commit point. A core whose score_abi is older or newer than the app's fails with a rebuild message (`test_native_abi_guard`).
- `test_symbols.py` — 8b/10b symbol framing (comma → robust-token header → D-code packet;
  `max_symbols` honoured; monotonic samples).
- `test_seek_window.py` — windowed re-decode equals the full decode from the first
  re-acquired comma; symbol rows match command bus-rows on one continuous scale with a
  clean 10-row cadence.
- `test_cds_meaning.py` — per-symbol Command Transport role labels (PhaseID / Device Mask / Opcode / Address / CRC / responses) for Ping / WriteA32 / Commit. Both phases of the alternating idle pattern, 0x155 and 0x2AA, read "Idle Pattern" (`test_both_phases_of_the_alternating_idle_pattern_are_labelled_idle`). The phase names and the response phases are one table; a read setup and its data are labelled field by field; a deferred read is delivered by a zero-length read-data phase, with its own device's byte count when another device's read comes between, and one byte when none is pending (`test_a_deferred_read_is_delivered_with_its_own_devices_byte_count`); a read setup answered with no data ends after the response; a ping labels twelve statuses and then idles. A Phase Header garbled in one token reads alike in the symbol pane and the core: the core reports a bad header with no packet, and the annotator labels the six header tokens, marks the last "(Bad header)" and labels no packet or response (`test_a_bad_header_reads_alike_in_the_symbol_pane_and_the_commands_table`). A hub-delayed Commit labels each device's response as the Commands table reads it when decode_symbols is given the hub depths (`test_a_hub_delayed_commit_reads_as_the_commands_table_reads_it`). Session.symbols / symbols_around / symbols_before pass the session's hub depths (`test_every_symbol_window_passes_the_session_hub_depths`). A Commit's packet reads Opcode, Group Mask, Row Delay, CRC_H, CRC_L in order with the parser's byte values, also for a byte whose codeword is also a Robust Token (`test_commit_fields_and_responses`); WriteA32 address and data bytes are the parser's (`test_write_packet_bytes_are_the_parsers`); the load-time symbols() window ends at the next segment (`test_the_load_time_symbol_window_ends_at_the_next_segment`). Each of the three symbol windows makes exactly one decode with the hub depths.
- `test_8b10b_disparity.py` — the 8b/10b symbol decoder over both running-disparity forms
  (RD−/RD+ coverage), the rejection of same-sign sub-blocks, and the encoder (all 256 bytes
  legal and round-tripping).

**App data path (ingest → store → analysis → export)**
- `test_capture_pipeline.py` — demo levels → `Capture` → write Saleae binary → read back →
  `TransitionSampleSource` → `Decoder`; asserts the capture-backed source decodes
  **identically** to the in-memory source, and the binary reader/writer round-trips.
- `test_ingest_formats.py` — synthesises a v0 `.sal`, a v3 `.sal`, and a digital CSV from
  the demo and checks each decodes to the same commands/columns; the real `.sal` test runs only when `SWI3S_REAL_SAL_DIR` names a directory of `.sal` files,
  otherwise it skips, and checks that such a file is handled rather than producing garbage; single- and multi-chunk v3
  both round-trip. Also pins **v4** (the v3 format under a new blob version): the v4 tests
  are parametrised over BOTH versions and assert they decode to the *same* transitions. The
  accepted set is exactly `{3, 4}`, and a v5 blob is refused. A v3 delta code too long for int64 is REFUSED: 128⁹ is exactly 2⁶³, so an
  11-digit code wraps to 1 and can satisfy the block chain's own sum check against a crafted
  `B_end`; the native decoder raises on every delta past int64.
- `test_digital_csv_bounded.py` — digital-CSV ingest is BOUNDED and BATCH-INVARIANT: read in
  batches, each batch's edges kept and its rows released, with the shared `memory_budget()`
  refusing, before reading, a file whose predicted peak (`digital_csv.predict_peak_bytes`, an
  upper bound) would not fit, and a batch size forcing many boundaries gives byte-identical output to one forcing
  none.
  Limits at their boundary (a header line and a data line of 65,536 characters, the line ending not counted, LF or CRLF, 1024 header cells, 1 Hz, 1e15 Hz) and the same-sample warning for a data line that alone merged and in the singular (the both-channels count is in `test_import_warnings_captures.py`). The row estimate and the memory guard count LF, CRLF and lone-CR line ends (`test_the_row_estimate_counts_every_line_end_form_the_reader_accepts`, `test_a_lone_cr_file_over_budget_is_refused_before_it_is_read`); times off the grid of a typed rate are counted as rows in a warning naming the first and the farthest, at the phase holding the most times, with a line most of whose times are off named, a moved note counts rows too (`test_times_moved_to_the_grid_are_counted_as_rows`), and times on it give no warning (`test_times_off_the_grid_of_a_typed_rate_are_counted_and_located`, `test_times_on_the_sample_grid_raise_no_grid_warning`); timestamps 1e-17 s apart are refused naming the limit and Open Capture, and 1e-15 s apart read (`test_timestamps_that_give_a_rate_beyond_the_maximum_are_refused_by_name`). Two times of two lines (a clock change and a data change, or the first row and a change) closer than the limit allows are refused the same way, the lines' times merged in time order (`test_two_times_of_two_lines_closer_than_the_limit_are_refused_by_name`). A clock column that is also the data column is refused by file (`test_a_clock_column_that_is_also_the_data_column_is_refused_by_file`). A data line is read no further than MAX_LINE_CHARS, so a line past it is refused without being held (`test_a_data_line_is_read_no_further_than_the_longest_line`). The bad-time-cell test compares with the same file without the bad row, and also asserts its import note for every batch size.
- `test_bus_model_compaction.py` — bit removal is deferred but exact.
  `remove_bits_matching` updates the position bucket at once and defers the rest to one
  `compact()`, which the builder calls when placement finishes. Pins that the bucket the
  clash logic reads is exact immediately, `bits` is exact after compaction, and a row read
  compacts for itself.
- `test_register_map_startup.py` — the start-up register map, each case in a fresh child
  process: whatever `$SWI3S_REGISTERS` names (no file, a directory, an empty file, text that is
  not JSON, a JSON list or string, `{}`, `blocks` not a list, a block without a name, an array
  index of Infinity, 1e400 or 4301 digits, a valid copy), `RegisterMap.default()` and the Main
  Window start; a value that is not a readable register map gives exactly one note naming the
  variable and the bundled map is used, none goes to Python's warnings, and the Main Window's
  Import warnings show it once (`test_override_kinds[kind×entry]`); `~` is expanded
  (`test_a_home_relative_override_is_expanded`); a capture's decode resolving the map first
  keeps the note out of the capture's notes, and the Main Window still shows it
  (`test_notes_reach_mainwindow_whoever_resolves_first`).
- `test_register_model.py` — spec load, address → register/field resolution, provenance,
  and a write → Commit → read stream whose Commit promotes NumColumns_NEXT into _CURR,
  checked against the apply_commands oracle; the core's read-only and RW1C tables equal `RegisterMap`'s, and the C++ and Python engines agree on a write to a read-only byte and an RW1C bit.
  A read of a _CURR alias updates _CURR only and a _NEXT read leaves _CURR alone; after a commit the _NEXT row keeps the value written there, so a _CURR-alias read or a _CURR what-if override moves the _CURR row alone, and a _CURR-alias read of a register never written leaves _NEXT at reset, each checked against the oracle (`test_a_curr_alias_read_after_a_commit_leaves_the_next_row_alone`, `test_a_curr_alias_read_of_a_register_never_written_leaves_the_next_row_at_reset`, `test_a_commit_leaves_the_next_register_holding_its_value`, `test_register_override_unifies_grid_registers_audio`); a data port with no commit-group write is in commit group zero. The replay's rules: an unconfirmed Commit promotes nothing, a read with a bad CRC changes nothing, and the `up_to_sample` boundary. A one-address range is a one-address span (`test_a_one_address_range_is_a_one_address_span`); an enum keeps single values in hex or b tokens and drops ranges (`test_an_enum_keeps_single_values_in_hex_or_b_tokens_and_drops_ranges`); a negative address is labelled by its 32-bit region (`test_a_negative_address_is_labelled_by_its_32_bit_region`); a register reset byte keeps its low eight bits (`test_a_register_reset_byte_keeps_its_low_eight_bits`); a bit range is high bit first within a byte (`test_a_bit_range_must_be_high_bit_first_within_a_byte`).
- `test_replay_checkpoint.py` — the register-model checkpoint the as-of-cursor Bus Grid
  continues from: `grid_from_commands(cmds[k:], base=ReplayCheckpoint(cmds[:k]))` equals
  `grid_from_commands(cmds)` at every split point, with a forced width, overrides and the
  DLV framing; `grid_cells_at` and `grid_cells` under a config CSV equal replaying the CSV's
  write+commit prefix on every call, at every probed cursor of every demo (PHY1/2/3, cold
  start, flow control, a delayed second Link), with a region CSV, after a re-decode and
  after another CSV is applied.
- `test_responses.py` — response token → name by phase; labelled `response_summary`,
  including the per-device **Ping** breakdown collapsed into device ranges
  (`0: PING_ATTACHED, 1-11: NO_RESPONSE`); token 6 is named per phase, and a read's returned bytes fill the Data column.
- `test_bringup_detection.py` — where a bring-up is (`analysis/link_control`), on captures
  generated at the spec's levels (`tests/link_shapes.py`): a restart after a lead-in of audio
  mode is followed on every PHY, for Cold Starts on either channel and Warm Starts, lead-ins of
  10 to 30000 clock edges from the demo's start or its last region, and stops of 0.2 and 5 ms
  (`test_a_restart_after_audio_mode_is_followed`; a Warm Start after 0.2 ms is no bring-up, and
  one waking at another count than the lead-in's is checked for its framing only); a stop at
  any level pair, 0.46 to 5 ms, is no start pulse (`test_a_stop_is_never_a_start_pulse`); an
  audio pause is no bring-up; DP is read from the pulse levels; a glitch cluster or a ring on a
  link-control edge settles (`test_one_glitch_rule` against a walk of the rule, including rings
  wider than the glitch gap and a fast clock); a cluster spanning under the rule's span settles
  whatever its edge count, from 2 to 1000 edges: in a link-idle stretch before a Warm Start, on
  either line, the Warm Start and its `warm-start` note stay
  (`test_a_glitch_in_a_link_idle_stretch_keeps_the_bring_up_after_it`), a DN cluster on a
  PHY-number edge leaves the PHY number, and a DP ring on the LC:10 rise or a DN cluster inside
  LC:10 keeps the first or a later bring-up; the walk reads only link-control edges, and a
  train after a Bus Reset longer than COLD_START_TRANSITIONS is no bring-up
  (`test_a_walk_past_the_longest_cold_start_is_no_bring_up`); a walk of a line from any sample
  gives the whole line's settled edges from it and its settled level before it
  (`test_a_walk_from_any_sample_reads_the_settled_edges_from_it`); a DP high whose fall
  settles away is no start pulse; a Warm Start needs more than 48 µs of low after its pulse; a
  burst high or low under 5 µs is no Cold Start; a Bus Reset followed only by long pulses is a
  Cold Start naming no PHY, its PhyStart the tenth edge after the fall; a capture opened with
  DP high is a Cold Start only with its whole shape after it; a rejected start pulse in the
  link-idle stretch before a Warm Start hides no later bring-up, on every PHY
  (`test_a_rejected_later_start_pulse_hides_no_later_bring_up`); and the
  Cold Start demos decode as frozen (`test_bring_up_demos_decode_as_before`).
- `test_bringup_truncation.py` — a capture cut inside a start sequence claims nothing it does
  not show: every edge of the sequence ± a sample and every mid-gap, at 2, 10, 100 and
  500 MHz, both orientations, every PHY number 0..15; a Warm Start cut before 80 µs of its
  PhyStart low; a capture opening inside the sequence (a Cold Start with its PHY when at least
  150 µs of LC:10 is left); a later sequence the capture ends inside restarts nothing.
- `test_dlv_family.py` — each capture's PHY family (`dlv_detect.capture_family`): a PHY3 pair
  with an odd edge anywhere or link control before its first stretch is DLV and Locate refuses
  it; no cut of an FBCSE demo is a pair; one signal on both channels is no pair; the column
  pick's rule against `tests/column_pick_cases.py`; a PHY3 capture joined at any bring-up edge,
  every 100 µs through its Safe-Lock-4 stretch or at 20 seeded points, at five rates, either
  orientation, keeps every command after the join or notes its framing as a guess
  (`test_a_phy3_pair_joined_anywhere_keeps_its_commands`, on a demo built from its levels
  whose whole decode reads commands at every rate); PhyStart lows of
  64 to 96 µs; a later Warm Start frames at the count before the stop with native's one note;
  a swapped PHY3 pair with a bring-up; one note per decision; a join before a NumColumns
  commit the decode does not follow says no commit the decode follows confirms the count
  (`test_the_pick_note_names_the_commits_the_decode_follows`); a bring-up of the other family
  is named; a bring-up, 30 audio edges, a stop and a Cold Start of the other family decode
  as the family the second names, with the first listed first among the bring-ups and noted
  once (`test_the_session_decodes_the_family_the_capture_has`).
- `test_link_control.py` — §5.1.2 link bring-up detection from the raw edges
  (cold/warm start, the PHY-number clock burst, PhyStart), self-orienting when the
  bring-up rides the data line. And the Session overruling a detection the decode
  contradicts (CRC-valid commands inside it): every capture without a bring-up (the PHY1,
  PHY2 and flow-control demos without a cold start, a cold-start demo joined after audio
  began) has none: the edges alone read a bring-up into the PHY1 and PHY2 demos and the
  Session drops it with a note saying why, while the flow-control demo has none even from the
  edges; every genuine bring-up is
  kept; a phantom that named a PHY does not steer the decode, including one that steered it
  into no valid command at all; traffic before a Bus Reset does not count; a detection that
  never reaches an audio start is judged over its phases (the joined cold-start demo's
  phantom Cold Start). The cold-start demo joined at 1.5, 1.8 and 2.0 M holds no start pulse
  (`test_a_capture_joined_after_audio_began_has_no_bringup`).
  Man_tPhyStart is the span from PhyStart to the first edge on either line after it, judged against 64–96 µs on a Cold and a Warm Start, and absent when no edge follows (`test_man_tphystart_is_measured_to_the_first_audio_edge_and_judged_against_64_to_96_us`, `test_man_tphystart_on_a_warm_start_and_when_no_edge_follows`, `test_a_synthetic_cold_start_spliced_before_audio_is_in_spec_on_man_tphystart`). The rest of a ring at PhyStart and a glitch pair on the data line are skipped, and a single data-line edge still counts (`test_man_tphystart_skips_a_ring_at_phystart_and_a_glitch_on_either_line`).
  A parameter with no bound is shown and not judged; every `LC_TIMING_LIMITS` entry includes both of its bounds; a clock-cycle count exactly on a limit passes; a limit with no maximum passes however long (`test_a_limit_with_no_maximum_has_none_to_exceed`); a clock row reports the cycle nearest a limit, the longer one on a tie (`test_a_clock_row_reports_the_cycle_nearest_a_limit`); the seven (min, max) pairs of `LC_TIMING_LIMITS` are the specified numbers (`test_the_manager_timing_limits_are_the_specified_numbers`). One out-of-range cycle fails its Man_tClock1 (high) or Man_tClock0 (low) row; the Warm Start limit is 482/483 us; the 150 and 500 us pulse boundaries. A capture ending right after the start pulse names no PhyStart, one ending on the next rising edge has none, and a lone edge is 'none' (`test_a_capture_that_ends_on_or_just_after_the_start_pulse_decodes_without_error`); a DP-low longer than 48 us after a falling edge is PhyStart and exactly 48 us still clocks a PHY-number bit (`test_a_dp_low_longer_than_48_us_after_a_falling_edge_is_phystart_and_exactly_48_is_not`).
- `test_bus_timing.py` (regions) — a region of a 1M- or 4M-UI capture is measured exactly as
  its cut-out (`test_a_region_is_measured_as_if_cut_out`), and one that starts on a clock edge
  counts neither it nor the transition after it, as `Capture.subcapture` folds it
  (`test_a_region_that_starts_on_a_clock_edge_is_measured_as_cut_out`); the edge-count gate counts the
  region's 99/100/101 clock edges, 15/16/17 data edges and 15/16/17 DLV DP edges; and a
  region's memory is at most four times its cut-out's plus 1 MB
  (`test_a_regions_memory_follows_the_region`); a DLV region reads the Session's read-only
  uint64 row syncs in place, its peak under half of one copy of a 2e7-UI capture's
  (`test_a_dlv_region_reads_the_row_syncs_in_place`).
- `test_bus_timing.py` — measured setup/hold/eye (`analysis/bus_timing`) on synthetic
  captures of known geometry: the margins match the offset, gating drops the
  no-transition (1-UI) pileup, and a tight margin flags as such. The eye arrays are asymmetric by clock polarity, data direction, FBCSE column and high/low duty; the 99/100 clock-edge and 15/16 data-edge floors; DLV columns and the end_sample boundary; the DLV UI estimate uses at most max_edges rows; `n_clock_edges` counts the clock edges of the region measured, not of the capture (`test_n_clock_edges_counts_the_region_not_the_capture`); DLV margins fall on the mid-UI grid and its columns (`test_dlv_margins_match_the_mid_ui_grid_and_columns`). A clock paused for 1000 UIs inside a region is not measured: its transition is dropped and no margin exceeds one UI plus one sample (`test_a_clock_pause_inside_a_region_is_not_measured`). A data edge on a clock edge's own sample belongs to the next edge: hold 0, setup one UI, the next column (`test_a_transition_on_a_clock_edge_sample_belongs_to_the_next_edge`).
- `test_pdm.py` — PDM decode (`dsp.pdm_to_pcm` + `store.decode_pdm`): a sigma-delta
  tone recovers the right pitch, the 1-bit code is **bipolar** (`{0,1}→±1`, not 2's
  complement), and a DC-biased mic stream is DC-blocked yet keeps its tone; a channel whose sample_size changes mid-capture decodes each run at its own size (16-to-24-bit PCM, PDM then 24-bit PCM) and is MSB-aligned to the widest width. The minimum decimation is 2; a 2-bit stream is two's complement and plays back at its own scale; a native rate equal to the target is not decimated (`test_a_native_rate_equal_to_the_target_is_not_decimated`); a PCM channel with a PDM run plays at the decimated rate (`test_a_pcm_channel_with_a_pdm_run_plays_at_the_decimated_rate`).
- `test_measurements.py` — the Statistics table's Devices and Data Ports sections read the audio store given, a store holding one stream of the Session's included, and the Session's when none is given (`test_capture_measurements_reads_the_store_given_else_the_sessions`); a CRC-failed SSPA and a cancelled or Row_Delay-rejected SSCR are not counted as SSPs (`test_an_ssp_the_bus_does_not_act_on_is_not_counted`); a port whose sample size changes between runs shows its size range and no bandwidth, and the store records a mixed channel's range (`test_a_port_whose_sample_size_changes_shows_its_size_range_and_no_bandwidth`, `test_a_mixed_size_store_records_its_channel_size_range`). Derived metrics (columns, SSP count, per-DP sample rate &
  bandwidth); each region's clock is the mean edge spacing, checked region by region.
  A Manager data port's Data Ports rows read `Manager DP<n>`, as Devices names it (`test_a_manager_data_port_is_tagged_manager_as_the_devices_section_names_it`).
  A ReadData that carries no data does not consume a deferred setup, and the delivery that follows folds into it (`test_a_dataless_read_data_does_not_consume_the_deferred_setup`); a deferred read whose delivery fails its CRC counts under the Device's reply CRC failures (`test_a_deferred_read_with_a_bad_reply_crc_counts_as_a_reply_crc_failure`).
  Bring-ups are numbered from one when the first lists nothing; PM actions list the first eight and count them all; regions list reconfigurations from two bus configs; link-control rows for every bring-up, and a single Ping reports no period. Exact Statistics rows: bandwidth, the SSP interval, counter versus flag fault text, a ping period that ignores same-row pings, the region row rate, and the limit order and fail colour. A DLV capture's Regions list its recovered clock at the full UI rate and FBCSE its clock at half, single-region and per region; a region with no measured UI lists 0 MHz and 0 kHz (`test_a_dlv_capture_lists_its_recovered_clock_at_the_ui_rate_and_fbcse_at_half`, `test_a_region_with_no_measured_ui_lists_zero_rates_rather_than_dividing`); the Safe-Lock row is in `test_link_control_lists_every_bring_up`. The per-device Read/Write breakdown covers device 11 and shows an error row only for a device that has errors (`test_the_per_device_write_breakdown_covers_device_11_and_counts_errors_per_device`).
- `test_analysis_filter.py` — error classification + command filter proxy. The playhead's command is the top row of the table whichever way the playhead moves, with the Row column hidden or shown (`test_the_playhead_command_is_the_top_row_whichever_way_the_playhead_moves`).
- `test_compare.py` — the **`registers_from_config` round-trip** (encode a CSV config to register writes, feed through
  `grid_from_registers`, assert the grid equals `grid_from_config`); `_NEXT` staging in `grid_from_commands` (a write places only after a confirmed commit of its group); `force_columns`; `register_diff`; `register_diff_report` (the Compare dialog's text: the match sentence, the count summary, per-device grouping, and a `(+N more)` line only when registers are left past the cap, never `(+0 more)`; the report is capped at max_lines lines with one extra '(+N more)' line, and never ends on a device header with nothing under it, `test_register_diff_report_never_ends_on_a_device_header_with_nothing_under_it`); the bundled directed-test CSV places data ports (`test_grid_from_config_places_data_ports_for_a_directed_example`); legacy
  visualizer-CSV (v1.73 / v1.74) → v2.0 conversion + placement equivalence, and the v2.0 → current upgrade.
- `test_audio_export.py` — `AudioStore` → per-(device,DP) WAV → read back → compare to the
  generated sine. The WAV is WAVE_FORMAT_EXTENSIBLE integer PCM, wValidBitsPerSample the
  port's sample size, samples left-justified, header fields and values read back through
  `tests/wav_reader.py` (shared helper).
  A heavy decimation keeps its ratio in bounded memory (24.576 MHz to 48 kHz is exactly 1/512 and peaks under 200 MB on 4M samples) and resampling in blocks does not change the samples; the header names no speaker positions (dwChannelMask 0); a WAV at the size limit is written and one byte over is refused; a sample rate above 2**32-1 Hz, or one whose byte rate (rate x channels x container bytes) overflows 32 bits, is refused by `export_wav` with a ValueError naming the stream and writes no file, in six cases including 2**31 mono 16-bit and 2**30 stereo 16-bit, while 2**31-1 mono 16-bit is written (`wav_header` raises the same); a PCM channel with no core rate measures it from the sample spacing, and a mixed 1-bit / PCM channel does not; a port of no verified rate whose one channel changes from 16 to 24 bits reads the rate its one-size twin reads, at 48 and 44.1 kHz, normal and flow-controlled (`test_a_port_of_no_verified_rate_whose_one_channel_changes_size_is_measured`); a stream of unknown rate (0) is written and played at ASSUMED_RATE_HZ, and `rate_known` says it is unknown (`test_a_stream_of_unknown_rate_exports_and_plays_at_the_assumed_rate`); in a mixed 16/24-bit export read back with wav_reader each channel is scaled by its own size, equal in level to playback, and clips to its own range (`test_a_narrower_channel_is_left_justified_by_its_own_size_in_a_mixed_export`). An export builds the whole file before it replaces the destination, so a failed export (before the header, after the header with the samples unwritten, at the final replace) leaves an existing WAV byte for byte and no temporary file (`test_a_failed_export_leaves_an_existing_wav_untouched_and_no_temporary_file`, marked `platform` with `test_an_export_keeps_the_mode_of_the_file_it_replaces` and `test_write_whole_writes_text_or_bytes_and_falls_back_when_the_folder_refuses`), and the replacement keeps the old file's mode; the shared writer `swi3s_studio/fsutil.write_whole` writes text or bytes and writes in place, with the previous content put back on failure, when the folder refuses a new file (`test_write_whole_faults.py`); a failed close of the target or of its temporary file raises naming the target, and written in place puts the previous content back or removes a new target (`test_old_or_new_whole[*-close_fails-*]`, `test_a_failed_close_of_the_target_written_in_place_keeps_the_old`); `pcm_play` interleaves channels by value with a zero-filled tail (`test_pcm_play_interleaves_each_channel_by_value_and_zero_fills_the_tail`); playback's `pcm_stream` read a block at a time, native or resampled, equals `pcm_play` (`test_a_pcm_stream_read_in_blocks_is_pcm_play`); the PDM decimation factor is the rounded ratio (`test_a_pdm_decimation_factor_is_the_rounded_ratio_of_the_bit_rate_to_the_pcm_rate`); Evenly Spaced positions round to the nearest capture sample (`test_evenly_spaced_runs_round_positions_to_the_nearest_capture_sample`); a PDM overshoot in a 32-bit mixed channel is held at full scale in a memmap-backed store (`test_a_pdm_overshoot_in_a_wide_mixed_channel_is_held_at_full_scale_in_a_memmap`); playback keeps a 16-bit stream bit-exact and left-justifies a 24-bit one as export_wav does (`test_playback_keeps_a_sixteen_bit_stream_bit_exact_and_left_justifies_the_rest`); `tests/wav_reader.py` refuses a data chunk that runs past the file, a data size that is not a whole number of frames, a missing pad or trailing bytes (`test_the_wav_reader_checks_the_data_chunk_against_what_the_file_holds`). `write_whole` refuses a read-only target, and writes a target that is not a regular file, `os.devnull` included, directly (`test_write_whole_writes_the_null_device_directly`, marked `platform`). `write_whole` refuses a read-only target without touching it (`test_write_whole_refuses_a_target_the_user_cannot_write_and_leaves_it_alone`), and writes a name of up to 255 bytes through its temporary file (`test_a_long_name_uses_a_temp`).
- `test_audio_export_visible_range.py` — exporting the Audio pane's visible range writes the
  same capture span for every stream: the store maps a capture-sample window to each
  stream's own sample indices (`AudioStore.stream_index_range`), the export dialog maps its
  visible window per stream (`index_range(dev, dp)`), refuses to map it without a stream, refuses a ticked stream with no audio in the window,
  and `AudioView.visible_sample_range` reports the shared
  X range in capture samples.
- `test_audio_pyramid.py` — render-pyramid envelope equals raw samples when zoomed in; each decimated bin is the min and max of its own samples over unaligned windows and a padded last bin (`test_each_decimated_bin_is_the_min_and_max_of_its_samples`);
  memmap-backed channel.
- `test_results_store.py` — the register checkpoint log. Register state from a checkpoint equals the whole replay's at every command
  and either side of it, across a later Cold Start's Bus Reset and with a what-if, at
  intervals of 1, 3 and 512; a cursor replays at most one interval; the core's
  `registers_from_commands(start=...)` continues a replay across writes, commits, reads and
  a write-1-to-clear.
- `test_audio_store_memory.py` — on a disk-backed store, each operation's peak traced RAM,
  less the value it returns, grows by at most 2 MiB from 2M to 6M samples: Filter & Gain
  (gain, high-pass, DC blocker, all), the peak ± filters, gaps, the first envelope, the
  irregularity and step, a playback window ± resampling, playback of the whole stream from
  its start read a sink's block at a time (16-bit, 24-bit resampled, and a two-port mix),
  a whole-stream WAV export ±
  resampling, and the build by at most its lexsort permutation
  (`test_peak_independent_of_length`, each length in a child); the zero-phase filter run a
  block at a time equals one pass, sample for sample, at blocks of 7, 4096 and 2**20
  (`test_block_equals_whole`); a signal of fewer than two samples comes back unchanged, and
  one with no extension, or too short for its own, is filtered both ways from the steady
  state (`test_a_signal_of_fewer_than_two_samples_comes_back_unchanged`,
  `test_a_short_or_unextended_signal_is_filtered_both_ways`); resampling a read-only int32 input through a sink equals
  resampling the float64 array (`test_resample_reader_matches_array`).
- `test_audio_store_storage.py` — where a store's arrays live: a large capture's store keeps
  every per-sample array (samples, positions, gaps, render pyramid, Filter & Gain results) as a
  read-only map of a scratch file (`test_disk_store_keeps_no_per_sample_array_in_ram`); a
  temporary folder refusing a file at the folder, the first or a later file or the map, with
  each of ENOSPC, EDQUOT, EACCES, EROFS, EMFILE and EIO, opens the capture with its audio in
  RAM, equal to the RAM build, and an import warning naming the reason
  (`test_refused_write_falls_back_to_memory`, `tests/fault_fs.refuse_scratch`); a write
  refused at the k-th block keeps every block (`test_fallback_mid_array_keeps_every_block`),
  and a failed read-back raises naming the temporary folder; an error other than OSError
  inside a write removes the file and is raised
  (`test_an_error_other_than_oserror_removes_the_file_and_is_raised`); an OSError from the
  blocks' source is raised as its own, the file removed, with no note and no move to RAM
  (`test_an_oserror_from_the_source_is_raised_as_its_own_with_no_move_to_ram`); a write that comes up short is
  written on until the file is whole, and one that then fails or writes nothing moves to RAM
  with its import warning, every array equal to the RAM build
  (`test_a_short_write_is_completed_or_moves_to_memory`, `test_a_short_write_keeps_every_block`,
  `fault_fs.SCRATCH_SHORT`); a refusal after the build, by Filter & Gain, Evenly Spaced or an
  export's resampling, puts its note in `AudioStore.notes` once
  (`test_a_refusal_after_the_build_reaches_the_stores_notes_once`), gives it to the store's
  listener once, when the move has taken effect
  (`test_a_refusal_after_the_build_is_given_to_the_listener_once_when_the_move_takes_effect`),
  and a session's gives it as an import warning of the capture when the move happens
  (`test_a_refusal_after_the_open_is_an_import_warning_of_the_capture`); int32 arrays saturate alike in
  RAM and on disk (`test_int32_saturation_rule`); each file is released once, after its last
  view (`test_handle_released_once`); no module maps a file writable or unmaps one
  (`test_no_unmap_no_writable_map`); a killed run's scratch folder, and an ownerless one past
  an hour, is swept at the next start and a live run's kept
  (`test_a_killed_runs_scratch_folder_is_swept_and_a_live_ones_kept`); a run's first scratch
  folder sweeps a gone run's, and its normal exit leaves none of its own, a view still live
  (`test_a_normal_exit_removes_the_scratch_folder_and_the_first_use_sweeps`); a file that
  cannot go at exit stays with the owner file, unheld, and the next sweep removes the folder,
  while a young owner file and this process's folder are kept
  (`test_a_file_that_cannot_go_at_exit_leaves_the_folder_to_the_next_sweep`); exit removes a
  file beside the subfolders and passes over a folder already gone. A `Handle` removes its
  file, then its folder once empty, and a second release does nothing; a scratch folder whose
  owner file cannot be made is removed; the sweep skips a temporary folder it cannot list and
  a scratch folder that goes while it runs; a stream with no channels is refused for export.
- `test_audio_envelope.py` — the Audio envelope's contract over gap layouts of none, 999,
  62 499 and 249 999 gaps in 500 000 samples: at most `max_points` points with no gaps and
  3 x `max_points` with them (`test_points_bounded`); each point's min/max exact over the
  samples it covers, coverage contiguous, in order and over the whole window, consecutive points connected iff their
  coverage lies in one run, and a point covering a gap disconnected on both sides
  (`test_envelope_contract_against_brute_force`). Its time is pinned by the perf case
  `test_envelope_time_independent_of_gaps`, Evenly Spaced's by `test_even_runs_vectorised`, and the
  transport reading's with a stretch start at every other interval (1M intervals, a clock stop or a ratio
  2.5 times the one before; at most three times the plain reading plus 0.1 s), and with clock
  stops in two of every three intervals (at most four times plus 0.1 s), by
  `test_a_transport_reading_with_many_stretch_starts_takes_a_plain_readings_time`.
- `test_audio_store_lifetime.py` — an array an audio store handed out reads its values after
  the store, its Session or a replaced decode is let go of, in each of nine ways, on the RAM
  and the disk backend, each in a child (`test_view_outlives_every_release`); every public
  method of a closed store raises RuntimeError naming the store and the call, a method with no
  declared arguments failing the test (`test_closed_store_raises_from_every_public_method`);
  every array handed out is read-only; `Session.audio_store()` builds one store per decode,
  shared by `capture_measurements` (`test_one_store_per_decode`); a fork never closes its
  parent's store, and adopting a fork that built a store replaces the parent's, closed at
  `release_replaced()`; a failed re-decode keeps the store. On the disk backend a closed
  store's files go with the last view of each, the store object still held
  (`test_a_closed_store_releases_its_files_once_its_last_view_goes`), and the stores a fork
  replaced are closed by the parent's `release_replaced()`, leaving only the adopted store's
  files (`test_adopting_a_fork_closes_the_stores_it_replaced_at_release`).
- `test_results_store_window.py` — the window closes a Session no Link holds any more, so a
  large capture's audio files go as soon as another capture (synchronous or through the
  load queue) or a workspace replaces the analysis, or its Link is removed, the other Links'
  staying, also while another Link re-decodes; an adopted re-decode removes the results it
  replaced, and closing the window removes every Link's. Each Session is held by the test and
  garbage collection is off, so the window does it, and no pane or Link holds an audio store
  when it is closed. A capture opened asynchronously
  closes the Session it replaces when its load ends, and a Link removed during a sub-capture
  search is closed when the search ends
  (`test_a_capture_opened_asynchronously_removes_the_replaced_results_at_once`,
  `test_a_link_removed_while_a_search_runs_is_closed_when_it_ends`).
- `test_resample.py` — a stretch shorter than one output block transforms no full-block filter (`test_a_stretch_shorter_than_one_block_transforms_no_full_block_filter`); 96 kHz and 192 kHz to 44.1 kHz resample at the exact ratio (`test_a_ratio_with_a_denominator_up_to_1024_is_exact`). Arbitrary-rate band-limited resampler (`dsp/resample`): identity,
  predicted output length, in-band tone preserved, out-of-band rejected, up/down-sample,
  unity DC gain, PDM→PCM decimation; a decimation past a denominator of 256 (24.576 MHz to 48 kHz is 512:1, 14.4 MHz to 48 kHz is 300:1) keeps its ratio (`test_a_decimation_beyond_the_denominator_bound_keeps_its_ratio`).
- `test_filters.py` — the audio high-pass (`dsp/filters`) against SciPy: the Butterworth
  design, the steady-state initial conditions, `sosfiltfilt` with its default padding and with
  the longer padding `highpass` uses, over corners from 1 Hz to just under Nyquist
  (references in `tests/fixtures/highpass_reference.json`, regenerated with SciPy by
  `python3 tests/test_filters.py --regenerate`); the -6 dB corner and 48 dB/octave stopband; a click
  left in place; clean stream ends; short streams; and the native `sosfilt` against the
  textbook recursion.
- `test_stream_processing.py` — per-stream DC blocker, high-pass and gain in `AudioStore`: the
  samples are the DC blocker, the filter then the gain, rounded and saturated at full scale;
  the DC blocker removes a drifting bias, leaves a 1 kHz tone untouched and is −6 dB at its
  1 Hz corner; every channel of the stream and no other; Revert returns the decoded samples
  exactly; the waveform, playback and export follow; the peak is measured after the DC
  blocker and the high-pass; memory-mapped stores; the saved form, an older one included.
  A stream whose rate cannot be filtered (0 or 2 Hz) takes no high-pass and keeps its gain
  (`test_a_stream_with_no_rate_is_not_high_passed_and_keeps_its_gain`).
  A saved setting with a non-finite gain or corner, a gain or corner that is a boolean or a
  string, or an on/off flag that is not true, false, 0 or 1, is refused (`test_the_setting_round_trips_and_a_bad_one_is_refused`).
  A setting that only allows clipping leaves the samples and is kept (`test_a_setting_that_only_allows_clipping_is_kept_and_leaves_the_samples`).
  The setting's domain is the type's: a gain outside ±100 dB or a corner that is not a finite
  number of at least 1 Hz cannot be constructed (`test_constructor_refuses_outside_domain`);
  every hostile number literal in every saved field reads as a setting inside the domain or
  None, never an exception (`test_from_json_never_raises`); and every admitted setting, the
  domain's ends included, describes, round-trips, applies and measures
  (`test_every_stage_safe_for_every_admitted_setting`). The boundary harness
  (`tests/boundary.py`) over the setting's limit table reads and constructs each point inside,
  and refuses each point outside and each value of another type
  (`test_the_setting_reads_and_constructs_its_limit_table`).
- `test_stream_processing_gui.py` — the Filter & Gain dialog (opens normalised after a
  20 Hz high-pass, the DC blocker's checkbox and corner, amplification and new peak linked,
  the logarithmic corner slider, Allow clipping, Preview / Cancel / Apply) and the window:
  the stream menu and Revert, the marker and title, a re-decode, two Links, and a saved
  workspace. A setting that only allows clipping marks no channel, is saved, and reopens the
  dialog with the box ticked (`test_a_setting_that_only_allows_clipping_is_saved_and_reopens_the_dialog_with_it`).
  Apply or Preview pressed before a filter edit's peak is remeasured measures first and refuses a
  gain that now clips (`test_apply_or_preview_before_the_peak_is_remeasured_still_guards_clipping`).
  Apply and Preview measure an edit still waiting for its pause first, so an untouched gain
  follows the fields as they stand and a gain that then clips is refused
  (`test_apply_measures_an_edit_still_waiting_for_its_pause`,
  `test_apply_and_preview_refuse_a_gain_that_clips_after_an_edit_still_waiting`).
- `test_audio_even_timing.py` — Evenly Spaced: offered only for an unevenly transported
  stream, respaced to its average rate within each run between gaps, As Transported restores
  the positions exactly; the Link keeps it through a re-decode and a saved workspace. A
  spectrogram lane follows it: the held (as-transported) spectrum shows the skip spurs, the
  evenly spaced one does not.
- `test_command_deltas.py` — the Commands ΔRows / ΔTime columns: hidden by default, counted
  from the row above as shown (a filter to Ping, which hides the writes between, changes
  them; a descending Time sort makes them negative), blank ΔRows between Links in All
  Links, kept by name across a scope switch, an older workspace leaves them hidden, and each
  sits after the column it counts. Also: All Links with a second decoded Link 3 µs later
  (ΔRows blank exactly at Link crossings, ΔTime on the shared timeline with offsets); the Δ
  columns are unsortable (header click, sortByColumn and a saved sort leave the sort
  unchanged); a restored view in capture order, or with a sort the table cannot apply, clears
  a sort made before it; a Δ cell on an error row has the row's error tooltip; a Δ column
  shown after a width restore, a Link switch or an All Links round trip has a width; widths
  are kept by column name; a hidden column shown is as wide as its header where the header is
  the wider, Row included (a header font three times the size makes it so on any platform).
- `test_spectrogram.py` — the spectrogram lane's spectrum (a tone at its frequency and
  level, within the window's scalloping between bins; an off-bin tone's leakage under
  −90 dB beyond 5 bins and no DC term in the bottom bins; the worst case, a tone half a bin
  off a bin centre, under −90 dB beyond 5 bins and −98 dB beyond 10; a full-scale tone's
  window skirt stays above the −120 dB colour floor out to about 70 bins and is below it
  beyond 80, for the tone the test uses, a third of a bin off a bin centre; a
  click lit from half a frame before it and no earlier, at every frame size; short, empty and silent streams) and the Audio
  pane: each channel waveform or spectrogram, its own frame size, the shared zoom, the menu,
  Vertical Zoom leaving a spectrogram alone. A rebuild analyses each spectrogram lane once and a burst of range changes analyses a lane once (`test_a_rebuild_analyses_each_spectrogram_lane_once`, `test_a_burst_of_range_changes_analyses_a_spectrogram_lane_once`).
- `test_maximize_pane.py` — View ▸ Maximize Pane (⌘⇧M), the key itself (no auto-repeat), the
  title-bar button and a double-click: the focused pane alone in the window (a tab behind
  another, the Commands table, a floating pane), and the arrangement restored exactly but for
  that pane staying in front of its tab group; in the Timing Calculator, the ⤢, the key and
  a double-click on the title hide the top bar (the inequalities or the term diagram take the page and the key restores them), the parameter sections still scrolled to; in
  the Bus Visualizer, the grid's ⤢ at its top right, the key and Maximize Frame collapse the
  parameters and put them back, the maximized grid drawing the data port colour key with the
  entries Save Output (SVG) draws unmaximized, a renamed port by its whole name, and the key
  gone once restored (`test_the_maximized_visualizer_grid_shows_the_key_the_export_draws`), and keyed by the Analyzer's names after View Bus Grid in Visualizer (`test_the_maximized_visualizer_grid_keys_the_ports_by_the_analyzers_names`);
  Commands, Registers, Bus Grid, CDS and Samples keep the Timeline at its height through a resize of the window (a side-area pane is moved
  below it meanwhile), the others take the whole window, a closed Timeline stays closed, and
  no cap is left behind; the key pressed again and again keeps to the same pane, for every
  pane, and a title-bar button moves the focus to its pane's view, not a toolbar control; the
  Commands header's button and a double-click on its title; the Timeline is never maximized
  nor floated by a double-click; with nothing selected nothing changes; another pane shown,
  hidden from the View menu or closed by its ✕, a Link added or removed, Timing's jump to
  Capture, the Bus Analyzer left, All Links turned off or a workspace saved meanwhile all keep
  the arrangement to return to (a workspace saved after All Links was turned off reopens
  with the one-Link height); View ▸ Maximize Pane is shown in every mode; the Bus Visualizer's grid is also maximized by a
  splitter drag; both modes' maximized pages stay maximized across a mode switch; the key is in
  the shortcuts help. Maximizing and restoring any pane (every dock and the Commands table), floating and docking the CDS pane, and removing a Link while a pane is maximized leave the shared cursor at its sample, and Qt prints no message. A focus-in on a CDS or Commands table with no current row makes Qt pick a current row, and neither table reports it as a selection (`ui/quiet_focus.py`). The right-click menu on the menu bar or a title bar (createPopupMenu) lists only the View menu's pane items, not the docks' own toggles, and none outside the Bus Analyzer. Hiding the maximized pane there, or showing a hidden one, puts the panes back first. A focus-in on the Commands table with no current row leaves the shared cursor. The maximized pane cannot be dragged out (its floatable feature is off until the restore), and made floating it puts the panes back exactly (`test_the_maximized_pane_cannot_be_dragged_out_and_floated_it_puts_the_panes_back`). The deferred restore after a maximized pane is floated is a timer owned by that pane (`test_the_restore_after_a_floated_maximized_pane_belongs_to_the_pane`). The dock-layout timers belong to the window and the pane (`test_the_dock_layout_timers_belong_to_the_window_and_the_pane`). The Bus Visualizer's ⤢ restore gives back the split the maximize saved, cycle after cycle, also with a mode switch while maximized (`test_the_bus_visualizer_restore_gives_back_the_split_it_saved`).
- `test_audio_stems.py` — zoomed in to a few pixels a sample, every Audio waveform track is
  drawn as its samples (a stem from zero at each sample's capture position, a dot on its
  value), and zoomed out the line through them again; the switch follows the Audio pane's width (narrowed to 300 px) at
  one zoom; Vertical Zoom fits Y to the samples shown.
- `test_audio_zoom_kept.py` — every change that redraws the Audio pane's tracks (a spectrogram
  on or off, a frame size, a channel shown or hidden, colours, names, Filter & Gain) leaves
  the zoom where it was with the cursor outside the window, a cursor that moves out of it is
  still followed, in a narrow pane a long title neither widens its track nor puts the
  tracks on different stretches, and a window of no samples is kept as the wider range the
  tracks show (`test_the_window_kept_is_the_range_the_tracks_show`).
- `test_dp_names.py` — a data port's name: kept in the source and reopened, and shown by the
  Audio, Samples and Capture panes, the Bus Grid key (widened to fit), the Audio menus, the
  Filter & Gain and Audio ▸ Export… dialogs and the Timing filter, whose checked items survive a
  rename; cancel and an empty name; a re-decode; a saved name that is not text (a null, a
  number, a list) is dropped with one import note. A name with '&' reads literally in the
  Audio menus, the Timing filter and the Audio channel checkboxes, as a Link's name does in
  View ▸ Links and a CSV's file name in Remove … from This Region. View Bus Grid in
  Visualizer carries the names into the Visualizer's config: by device and port number, the
  chips show them and an unnamed port its default, and Save Settings (CSV) holds them in the
  Name row alone and a load gives them back; a decoder port whose number is unset takes no
  name (`test_a_decoder_port_with_an_unset_number_takes_no_name`). Export Visualizer CSV
  writes the same Name row: the names, an unnamed port at its default, and equal to the row Save
  Settings (CSV) writes after View Bus Grid in Visualizer.
- `test_region_names.py` — a config region's name: kept in the source and the workspace,
  drawn on its timeline band, right-click on a band opening its menu rather than seeking,
  the zoom kept, a re-decode; a saved name that is not text is dropped with one import note.
  A rename shows at once in Statistics and the Timing pane's region selector, its selection
  kept.
- `test_window_workspace.py` — workspaces through the window: Save with no capture asks for
  one; a save opened in a new window restores the cursors, the cursor, the Link's name, the
  mode, the Bus Visualizer and Timing settings and the Bus Grid's rows, with no warning; a
  file that is not a workspace is reported; a capture the workspace cannot find is asked
  about by name, and Cancel or Skip opens nothing while Locate opens the file picked; a saved
  cursor whose Link did not load is dropped with a note; an unknown saved mode is named and
  the mode left; the workspace's name is held for its warnings only while it is applied,
  also when the apply raises.
- `test_workspace_view.py` — the whole Analysis view comes back: each Link's Audio and Capture
  view survives a Link switch and a re-decode, and a new capture starts from the defaults;
  a two-Link window with everything changed (Commands filter, widths, hidden column and
  sort; both Links' Audio and Capture, a spectrogram channel included; Filter & Gain;
  bookmarks; the timeline's zoom;
  Samples, Registers, Statistics and Timing; the dock layout) is saved and reopened, and a
  snapshot of all of it must match (the Registers part covers the hidden-provenance filter, the expanded blocks and the column
  widths; the Registers device is covered by its own round trip on a multi-device capture); All Links'
  shared filter and lanes; and the window geometry handed back to Qt unchanged (Qt fits it
  to the screen, so the offscreen screen cannot hold a size). Also: a hidden column shown
  after reopening a workspace has a width (widths saved by name, shown columns only); a
  positional col_widths list is applied only when it has one entry per column, and a
  12-column list from an older layout is dropped.
- `test_workspace_paths.py` — on macOS and Linux a file name holding a backslash is the Link's label and the partner Locate looks for, while a Windows path is named by its file (`test_a_posix_file_name_holding_a_backslash_is_named_and_located_by_it`). Captures named relative to the workspace (and where they
  were saved): a moved folder opens, a workspace moved alone finds them, an older
  absolute workspace opens, an analog CSV's channel names stay names, a lost `.bin` pair
  is found from one file (a Windows `D:\` pair too), a lost relative capture is not taken
  from the working directory; a capture with no relative path (another drive on Windows) is
  saved absolute and opens after the workspace is moved
  (`test_a_capture_with_no_relative_path_is_saved_absolute_and_opens`), and a folder and
  capture named outside ASCII are saved relative and open after a move
  (`test_a_capture_under_a_non_ascii_name_is_saved_relative_and_opens`);
  the window's Locate / Skip This Link / Cancel (skipping the first
  Link opens the others with their saved names; skipping every Link opens nothing and shows
  no error) and the `.swi3s` extension.
- `test_audio_source.py` — the playback `QIODevice` (`_PcmSource`): never short-reads
  (PCM then silence), the software fade-out ramp, and frame/byte math.
- `test_export.py` — command CSV (headless) with its read-data column and bus-grid SVG/PNG (offscreen Qt). Every leading formula character (= + - @ tab CR) in a name is quoted, a register name from an imported peripheral map included (`test_a_vendor_register_name_with_a_formula_character_is_quoted`), and a name without one is left alone; the commands CSV and the table show the same payload (the Data column rule is `analysis.responses.command_payload`); the commands CSV has device, CRC and register-rank columns; it labels a data-port register `DP.DP<n>.<name>` (`test_a_data_port_register_label_names_its_port`). A commands export that fails keeps the previous file (`test_a_failed_commands_export_keeps_the_previous_file`).
- `test_untrusted.py` — `swi3s_studio.untrusted`, with `tests/hostile_values.py` (the shared oracle: `NUMBERS` from 0 to 5000-digit integers both signs and ±inf/NaN, `TEXTS`, `NESTING`, `splice`, `run_under_digit_limits`). Every `NUMBERS` literal reads under `PYTHONINTMAXSTRDIGITS` unset, 640 and 0: an integer inside float range as that int, every other as ±inf (`test_loads_reads_every_number`); nesting to `MAX_DEPTH` reads and deeper raises ValueError naming the source, never RecursionError (`test_depth_is_one_rule`); a generated valid document (integers of 1 to 5,000 digits, fractions, exponents, NaN and ±Infinity, texts over the characters JSON is made of, repeated keys, nesting to `MAX_DEPTH` ± 1 and 5,000 levels, a dropped value counting) reads as its value with every repeated key reported, or is refused for its depth naming the source (`test_loads_reads_a_valid_document_as_its_value`); in such a document an object that names a key twice reads as a `Parsed` and every other object as a plain dict (`test_loads_builds_a_parsed_only_for_an_object_that_repeats_a_key`); automatic garbage collection is off while `loads` parses and checks the depth and is as it was after, on or off before, for a value read and for each refusal (`test_loads_reads_with_the_collector_off_and_leaves_it_as_it_was`); complete JSON nested far past `MAX_DEPTH` is refused as nesting however deep the parser reaches, in a thread whose stack lets it read every level (`test_nesting_past_the_parser_is_refused_as_nesting_however_deep_the_parser_reaches`); `MAX_DEPTH` levels read with 500 calls already on the stack (`test_max_depth_reads_from_a_deep_stack`); `shown` returns at most `NOTE_CHARS` + 30 characters for any value (`test_shown_never_raises`); an int of up to `NOTE_CHARS` digits shows whole and a wider one as its exact digit count, at both ends of each width from 1 to 600 digits, either sign (`test_shown_prints_an_int_whole_or_by_its_exact_digit_count`); `whole` (`test_whole_reads_a_whole_number_in_its_range`); `whole_text` reads only plain ASCII decimal digits with no leading zero, an integer past float range none (`test_whole_text_reads_plain_decimal_digits_in_range`), by the rule `loads` reads the same literal by (`test_whole_text_reads_a_number_as_whole_reads_the_same_json_literal`); `finite` reads an int or float inside the float range as a float and anything else, ±inf, NaN, a flag and an integer past the float range included, as None (`test_finite_reads_a_finite_real_and_nothing_else`). No module but `untrusted` cuts text to a length and appends an ellipsis; the copies left are on the hand-off ledger (`test_one_clip_rule`).
- `test_settings_readers.py` (gui) — every reader of a settings file the user hands over (Import Register Map, the Bus Visualizer's model JSON, Import Diagram Settings, Open Timing Settings, Load Example Settings), given an integer of 4,301 or 5,000 digits of either sign at its first numeric leaf, opens the file; the readers that refuse it are on the hand-off ledger (`test_every_settings_reader_opens_a_long_integer`).
- `test_perf.py::test_reading_a_workspace_at_its_size_limit_budget` (perf) — `untrusted.loads` over `MAX_WORKSPACE_CHARS` characters, with automatic garbage collection on, of each shape `_hostile_texts` names (settings-like text, arrays of `{}`, of `{"a":0}` and of `{"a":0,"a":0}`, integers of 1 and 308 digits, one integer, fraction or exponent filling the text, openers only, 200 levels then integers, brackets, quotes, escaped quotes closed, never closed and ending in a lone backslash, escaped backslashes, brackets inside a string, digits and letters) and of random sequences over `" \ [ ] { } 0-9 , :` and space, alone, after an opened string and after 150 opened arrays, stays under its ceilings.
- `test_perf.py::test_the_link_control_walk_stays_linear_in_the_edges_it_reads` (perf, compute) — `decode_link_controls` after a 1.6 ms Bus Reset followed by 80k, 160k and 320k edges, a DP pulse train or DN glitch pairs the glitch rule cancels: each doubling costs at most 2.5 times the time (best of three), under its ceiling.
- `test_perf.py::test_the_rate_engine_ends_on_rows_whose_grids_no_seed_extends` (perf, compute) — `timebase.infer_rate` over the `%.15g` rows of a cold-start 500 MHz demo (about 197,000 rows, half-sample intervals before 10 ms, an exact 0 first) ends under its ceiling: the ladder's fits are bounded.
- `test_perf.py::test_the_rate_engine_stays_linear_at_its_size_limit` (perf, compute) — `timebase.infer_rate` over 2**21 float times at 48 MHz of each shape (random gaps, all-distinct gaps, one time in 200 moved 0.37 of a sample, the last 1 % half a sample late, and no grid) stays under its ceiling, and past its fixed cost (the time at 2**14) four times the times take under five times as long.
- `test_perf.py::test_the_registers_rebuild_at_a_register_maps_size_limit_budget` (perf, compute) — the Registers pane's rebuild at 32 active data ports, for the bundled map whose DP block lists as many registers as `MAX_REGISTER_MAP_BYTES` admits, each address many times, stays under a 0.4 s median and 0.8 s worst ceiling: a block shows one register per address.
- `test_perf.py::test_a_register_map_that_builds_past_its_limit_stops_within_budget` (perf, allocation) — `RegisterMap.load` of maps that build far more than their text (1, 100, 10,000 and 19,000 full-block array rows of either kind with 65,536-digit names, 20,000 blocks of a dual-ranked register over every address) and of maps holding about their limit stays under a 0.5 s median and 1.0 s worst ceiling and under four times `MAX_REGISTER_MAP_BYTES` of traced memory, read or refused.
- `test_workspace_codec.py` — Save Workspace and Open Workspace share one set of limits, with `tests/roundtrip.py` (the shared oracle: seeded in-domain workspaces of 0 to 100 Links, long and non-ASCII names, every row list drawn from `DECODE_INPUT_DOMAINS`, register maps of up to 7,000 registers, nesting up to `MAX_DEPTH` ± 2). Save refuses a workspace iff Open would refuse its text or cut its Links, and what it writes reopens equal with no note (`test_save_refuses_exactly_what_open_refuses`); a refused save names the limit and keeps the file already there (`test_a_refused_save_keeps_the_previous_file`); a save over the size limit names its largest part, whichever of seven parts (a Link's register maps, device names, name or view; the Bus Visualizer, Timing or window settings) fills it with ASCII, BMP or astral characters or lone surrogates (`test_a_save_over_the_size_limit_names_its_largest_part`), and among two to four parts at the workspace's and a Link's level, each one long line or many short ones, it names the part that takes the most of the file and the characters it takes there (`test_a_refused_save_names_the_part_that_takes_most_of_its_file`); text of ASCII, two-, three- and four-byte characters and high and low surrogates filling a workspace to just under the limit saves, each character as itself and a lone surrogate as its `\u` escape, and reopens equal, except that a high surrogate directly before a low one reopens as the character they spell (`test_a_workspace_saves_each_character_as_one`) and shows Save failed (`test_a_save_that_is_refused_shows_save_failed`); moving a limit moves both sides (`test_the_limits_are_one_table`); `WorkspaceController.snapshot` changes nothing and equals what keeping the shown views then building the workspace gives (`test_snapshot_is_pure`).
- `test_workspace_hostile_leaves.py` — every numeric leaf of a two-Link workspace × every `NUMBERS` literal × three digit limits, and every text leaf × `TEXTS`: the workspace reads, every other leaf as saved (a row list or the cursors may lose the entry holding the leaf), and no note is over 600 characters (`test_a_hostile_leaf_opens_the_rest`, `test_a_hostile_text_leaf_opens_the_rest`). A device key of 3 or more digits is a dropped key (`test_a_long_device_key_is_a_dropped_key`); a stream colour or Filter & Gain row whose device or data port does not read is dropped with one note (`test_a_stream_row_whose_key_does_not_read_is_dropped_with_a_note`). Every field a note in `workspace.py` and `ui/workspace_controller.py` interpolates goes through the clip rule or is a count or a constant (`test_notes_interpolate_through_the_clip_rule`).
- `test_workspace_apply_hostile.py` — applying a workspace whose every numeric leaf holds 0, -0, -1, ±1.5, true, "1", null, [], {}, 2^31, 2^32, 2^63, 10^308, a 640-digit literal of either sign, ±inf, NaN or 1e-400, or whose every text leaf holds 2,000 or 10^5 characters or a 10^5-entry list, returns with no note over 600 characters; the points that fail are the hand-off ledger's (`test_apply_survives_every_leaf`). A stream row whose device does not read is counted and the settings after it are applied (`test_apply_survives_a_hostile_row`). Apply reads every value before it sets any: a reader that fails leaves the window unchanged (`test_a_reader_that_raises_leaves_the_window_unchanged`), the read changes nothing (`test_read_changes_nothing`), and with every numeric or every text leaf hostile at once, applying gives exactly the notes the read gives, the panes' own state and the Timing settings aside (`test_every_note_comes_from_the_read`). Every true/false leaf of a saved workspace and the five window flags (`commands_all`, `bottom_all`, `show_clock`, `tx_map`, `tx_persist`), given "false", "true", 0, 1, 0.5, [0], [], {} or null, gets a note naming its key, and a window flag reads as its default; the bus model's flags also read 0 and 1; the points that fail are the hand-off ledger's (`test_a_saved_flag_reads_as_true_false_or_its_default`); Open Workspace calls `untrusted.loads` on the main thread (`test_open_reads_the_workspace_on_the_main_thread`). A pane's saved X range of 0, false, "", [] or {} is noted for its pane (`test_a_saved_range_that_reads_false_is_noted`).
- `test_workspace_open_guard.py` — Save Workspace while a 2- or 3-Link workspace is opening, with a Link held on the load worker, shows "Wait until the workspace has opened, then save." and writes nothing; once the Links have loaded it writes every Link (`test_save_refused_during_open`). A newer open, or an open whose Links are no longer loading, does not hold Save (`test_save_allowed_after_a_superseded_open`, `test_save_allowed_once_nothing_is_loading`). Once a newer open is counted, the open's input recorder removes itself at the next event, and a Link landing after that records no change (`test_a_landing_after_the_recorder_is_removed_records_nothing`).
- `test_workspace_saved_paths.py` — saved capture paths, with `tests/path_forms.py` (the shared oracle). Each Windows and POSIX form's class through its drive and root, the same on every Python CI runs (`test_path_classes`); a name with a ':' after its first one, two or three characters, for every printable first character, on every file key, is found under its moved folder (`test_a_moved_folder_finds_every_name`); a relative name found nowhere is listed under the workspace's folder and a file of its name in the working directory is never taken (`test_the_working_directory_is_never_read`); a Windows name with a drive and no root, a root and no drive or no share is listed as saved when a Windows save wrote it, and no path given to the file system is relative (`test_an_unresolvable_name_is_listed_never_looked_up`); another system's absolute path is listed as saved (`test_a_foreign_path_is_listed_as_saved`). Locate maps the folder the file was looked for in onto the folder picked, a moved tree bringing its sibling folders along (`test_locate_maps_one_folder_onto_another`), and never takes a same-named file of another folder (`test_locate_never_takes_a_same_named_file_of_another_folder`). A path is named by its last name under its writer's rules (`test_display_name_follows_the_writer`).
- `test_write_whole_faults.py` — `fsutil.write_whole` under faults, with `tests/fault_fs.py` (the shared oracle: injected faults, a file-size limit standing in for a full disk, a child killed mid-write, a child holding a temporary file's lock, Windows' rule for open files on any system). Over folder {normal, refusing a new file, temporary path too long} × target {exists, absent} × fault {builder raises, EFBIG on the file, KeyboardInterrupt, sync EIO/ENOSPC/EDQUOT, replace fails, staging ENOSPC, the temporary file's close fails} × fsync × file rules {this system's, Windows' that a file still open is neither removed nor replaced, with `fsutil` on its Windows path by its `_WINDOWS` switch}, the target holds its previous content or the new content whole and no temporary file is left; a failed close raises naming the target, and where it comes before the replace (Windows) the previous content stays (`test_old_or_new_whole`). A failed sync raises naming the target and keeps the previous content, and a file system with no sync (EINVAL, ENOTSUP, ENOSYS) writes unsynced (`test_a_failed_sync_raises_and_keeps_the_old`, `test_a_file_system_with_no_sync_saves_unsynced`); the temporary, in-place and new-file-in-place paths each sync (`test_every_path_syncs`), and on macOS with F_FULLFSYNC (`test_a_workspace_save_is_a_full_sync`). A name of the file system's longest length goes through a temporary file (`test_a_long_name_uses_a_temp`). A writer killed inside its builder leaves the old file, through a temporary file or while staging in place (`test_a_kill_leaves_the_old_whole`). The next write in a folder removes a dead writer's temporary file, of any target, older than a minute, and a target-named temporary file of its own target older than an hour; it keeps a live writer's, a young one, an unreadable one, a symbolic link, other files, and every one on a file system with no `flock` (`test_the_next_write_sweeps_dead_temps`, `test_a_file_system_without_locks_keeps_every_temp`, `test_remove_unheld_keeps_a_live_writers_file`). A 0o555 folder is written in place (`test_a_folder_that_refuses_a_new_file_is_written_in_place`). The write's own errors name the target (the system temporary folder for staging), a builder's errors pass unchanged (`test_errors_name_what_failed`), and a restore that fails says so (`test_a_failed_restore_says_so`). That no module but fsutil opens or creates a file for writing, but the sites it lists, is `test_paved_roads.py`'s. Each failure path is also driven by injection: a builder's write that fails in the file object write_whole hands it (past the size limit, binary or text) raised naming the target, or the system temporary folder when staging in place, from the original (`test_a_builders_write_error_names_the_file_it_writes`); `remove_unheld` on Windows (`test_remove_unheld_on_windows_is_a_remove_that_may_be_refused`); a temporary file gone between the sweep's listing and its stat (`test_a_temp_file_that_cannot_be_read_is_skipped_and_the_sweep_goes_on`); a temporary name already taken (`test_a_temporary_name_already_taken_is_drawn_again`). When the builder fails with bytes still buffered and the close that writes them fails too, the builder's error is raised with the close's error as a note, binary or text, through a temporary file or in place (`test_a_close_that_fails_after_the_builder_failed_is_a_note_on_its_error`).
- `test_paved_roads.py` — the paved roads, read from the package's syntax trees, each with a named exemption list of today's sites and the owner step that removes each; a site not listed fails as new and a listed site that is gone fails as stale. No module but `untrusted` parses file text with `json.load`/`json.loads` (a copy through `json.dumps` aside) or reads a saved value with `int()`, `float()`, `bool()` or its truthiness (`test_every_saved_value_is_read_through_untrusted`); no module but `paths` applies `os.path`, `ntpath`, `posixpath` or a `pathlib` class to a saved value, a file-system query such as `os.path.isfile` aside (`test_every_saved_path_is_read_through_paths`); no module but fsutil makes a call that opens or creates a file for writing, classified by what it does (`open`, `fdopen` or a method `open` in a writing mode, `os.open` with a writing flag, `FileIO`, `ZipFile`, `TarFile`, a writing `memmap`, `write_text`/`write_bytes`/`write_table`/`tofile`, numpy's `save`, a `to_*` table writer given a file, `shutil.copy*`, a move or rename, a temporary file), but the sites `_RAW_WRITES` (a user-visible file) and `_SCRATCH_WRITES` (a scratch or temporary file) name (`test_every_file_is_written_through_write_whole`). What workspace.py hands over unread is declared in `_HANDED_OFF`, and each attribute it names is a field (`test_the_handed_off_attributes_are_fields`). The checkers are tested on generated modules: each raw read from each kind of source (a parse, `untrusted.loads`, a handed-off attribute, a list entry, a parameter, a method, a nested function) is found as its kind: a number read (`int`, `float`, `round`, `math.floor`, `operator.index`, of the value, of its `strip()`, `str()`, `split(...)[0]` or `partition` part, or after `isinstance(v, str)`), a truth read (a test, `any(v)`, an assignment expression in a test, a `match` guard), a path rule (an `os.path` call, a pathlib class, a path's `/` or `/=`, a path's `joinpath` or `with_name`), and a read of a `match` capture (`test_the_reader_finds_each_raw_read`); each safe spelling (a reader, a narrowing `isinstance`, the truth or length of text, a capture narrowed by `case int(w)`, a comparison, a file-system query) is not (`test_the_reader_passes_each_safe_read`), and each write spelling is found or passed, an in-memory file (`QBuffer`) and a name that only ends in `open` passed (`test_the_write_check_classifies_each_call_by_what_it_does`), each copy, move, replace, rename and open the DEVELOPMENT.md row names is found in every import spelling (`import m`, `import m as a`, `from m import n`, `from m import n as a`), its callee resolved through the module's imports to one qualified name (`test_the_write_check_finds_each_form_the_row_names_in_every_import_spelling`), as is a call on the file object `write_whole` hands its builder (`test_a_builders_own_file_object_is_no_raw_write`).
- `test_broad_handlers.py` — no silent broad handler: a bare `except`, or one catching `Exception` or `BaseException`, in the package or tools/, raises, passes on the exception it binds (a call argument outside an inspecting call such as `isinstance`, a returned value, a value stored on an attribute, an entry or a global or top-level name), or calls a reporter's emitting method (`import_notes.warn`, a logger's `warning`, `warnings.warn`, `traceback.print_exc`, `QMessageBox.critical` or `plain.critical`, `print`); a `contextlib.suppress` of a broad class is one; `_SILENT` names today's remaining handlers by function and count, each with the owner step that settles it, and a handler not listed fails as new, a listed one that is gone as stale (`test_no_new_silent_broad_handler`). The paved roads' modules (workspace, untrusted, fsutil, paths, the workspace controller) have none listed (`test_the_paved_road_modules_have_no_silent_broad_handler_listed`). The check is tested on generated handlers: each broad clause (`except*` included) with each silent or speaking body, a reporter's non-emitting call (`getLogger`, `isEnabledFor`, `simplefilter`, `format_exc`) and a def or lambda the body only defines silent (`test_the_check_finds_each_silent_body`); the bound name passed on (a call argument, a returned or yielded value, a store on or addition to an attribute or entry, through `str`, `repr`, `format` or an f-string as itself) or only deleted, rebound, inspected or converted into a local, a raise a `try` inside the handler catches silent and one it does not catch speaking, and narrow clauses (`test_the_check_reads_the_bound_name_and_narrow_clauses`); a top-level or global name kept, and a local the function reads outside the handler, a local read nowhere else not (`test_a_name_kept_past_the_handler_records_the_exception`); a broad `suppress` found and a narrow one not (`test_a_broad_suppress_is_a_silent_broad_handler`).
- `tests/saved_values.py` (helper) — follows the values a saved document holds through the package's syntax trees and lists the sites that read one by a rule `untrusted` or `paths` owns; its docstring states what a saved value is, how a call resolves, and its limits.
- `tests/handoff_ledger.py` (helper) — the points a family test sees fail that a later step fixes, each with its owner step. A family test's observed failing set must equal the ledger's for that test: an unlisted point fails as a new defect, a listed point that passes fails as stale. An owner landing a fix deletes its own entries. `assert_ratchet` is the same rule over counted sites, for the structural tests' exemption lists, each entry naming its owner step.
- `test_pydefs.py` — one copy of each structural-test rule: `tools/pydefs.py` names the definition owning each node (a decorator, a default, a nested def, a lambda's body, a def inside an `if`, a class inside a method; `test_each_node_is_owned_by_its_innermost_definition`, `test_defs_are_outer_before_inner_with_their_parent`), and two definitions sharing a dotted name are two owners (`test_two_definitions_sharing_a_dotted_name_are_two_owners`); `assert_ratchet` fails on a site over or under its count and on an entry naming no owner step (`test_the_ratchet_fails_on_a_new_site_and_on_a_stale_entry`, `test_an_entry_without_an_owner_step_fails`), and the hand-off ledger is that ratchet (`test_the_ledger_is_the_ratchet_over_points`). Over tests/ and tools/, no module but pydefs.py matches a node against a function and a class definition in one `isinstance`, and every module-level exemption list is checked by `assert_ratchet` (`test_one_definition_walk_and_one_ratchet`, its reader tested by `test_the_structure_check_reads_each_form`). `pydefs.inline` gives a body's nodes with each def, class and lambda left out (`test_inline_leaves_out_each_def_class_and_lambda`). pydefs and the walks over what it gives, exception_paths' targets and the broad-handler check, read the deepest source `ast.parse` accepts on the running interpreter, a call argument or an `except` type an attribute chain that long, without a RecursionError (`test_every_walk_pydefs_feeds_reads_the_deepest_source_ast_parse_accepts`).
- `test_workspace.py` — workspace JSON round-trip + full GUI save → open restores
  bookmarks and cursor; the v3 → v4 migration (a v3 file loads as one Link at offset 0
  and re-saves as a true v4); a broken Link list is rejected; a file that is not UTF-8, not JSON or nested deeper than `untrusted.MAX_DEPTH`
  raises a ValueError naming it. A saved what-if register
  overlay is re-applied on open, and each Link's device register maps reach its session,
  its Commands table and the Registers pane's Peripheral block. A grid_rows that is not a number is one import note and DEFAULT_GRID_ROWS, and the workspace's mode switch after it still runs (Timing to Analysis) (`test_view_prefs_no_stale_state_in_reused_window`). The file tests round-trip the scrambler overrides and the view preferences, and a reopened Link's decode carries its saved hub depths and scrambler overrides with no register what-if (`test_a_reopened_links_decode_applies_its_saved_decode_inputs`). A missing workspace file raises ValueError naming its path, and one over `MAX_WORKSPACE_CHARS` is refused the same way while a file at the limit loads (`test_load_reads_no_more_than_the_workspace_limit`). An endless stream is read once for at most the limit plus one character (`test_load_reads_an_endless_stream_no_further_than_the_limit`), and /dev/zero raises 'too large' (`test_load_of_a_device_that_never_ends_raises`).
- `test_demo_workspaces.py` — each File ▸ Open Demo Capture entry opens its capture with its
  bundled workspace (`data/demos/*.swi3s`): data-port names such as 0.0 "AMP1" on PHY1, PHY2
  and PHY3; two Links on PHY2, Link 2's data ports named as in the flow-control demo; and the
  shipped files carrying no window geometry, no Commands sort and no paths.
- `test_links.py` — `LinkSet` (headless): ordering, the active Link across add/remove,
  default "Link n" names, rename; the time mapping — sample → ps → sample is the identity
  at every rate (the single-Link invariant), signed offsets, two rates meeting at one
  instant; a name that only looks like a default number (superscript, Arabic-Indic or full-width digit, underscore, a 5000-digit tail) is a user-chosen name and never breaks the next default name (`test_a_name_that_only_looks_like_a_default_number_does_not_break_naming`). Every by-index method (`[]`, `set_active`, `remove`, `rename`, `convert` at either end) equals a list with a checked index, or refuses a negative, bool, float, text or past-the-end index naming the Link and leaves the set unchanged (`test_every_by_index_method_checks_the_index`).

**Headless GUI**
- `test_gui_smoke.py` — constructs the real `MainWindow` under the Qt **offscreen**
  platform, loads the demo, and exercises: every pane populates; the shared cursor drives
  the register view; two-way command ↔ timeline ↔ CDS-symbol ↔ audio sync (a command's
  start_sample equals its SPM-comma Row Sync Point); the **Filter menu** (multi-select
  kinds, boolean and/or text, errors-only) and the title's filter indicator;
  bookmarks; **64-bit sample signals** (>2³¹); the Compare expected-config (CSV-Import)
  overlay; the audio cursor line + click-to-seek mapping. An audio view with an empty decimation list restores without a warning under a workspace file name (`test_an_audio_view_with_no_decimation_restores_without_a_warning`). A workspace's saved cursor past the capture opens at its end, and a per-source authoring list of the wrong length is reported under the workspace file's name (`test_a_workspace_cursor_past_the_capture_opens_at_its_end_and_authoring_notes_name_the_file`). Rebuilding the eye filter menu deletes the previous Columns submenu and its actions (`test_rebuilding_the_eye_filter_menu_does_not_accumulate_submenus`). The register-map dialog names the encoding it read a non-UTF-8 XML file as, and a byte-order-marked file reads clean (`test_the_register_map_dialog_names_the_encoding_it_read_an_xml_file_as`). A field's tooltip says whether an excess-1 value is the whole stored value or one assembled from parts (`test_an_excess_one_field_tooltip_says_whether_the_value_is_the_whole_stored_value`). An owned one-shot (`ui/timers.after`) never runs on a destroyed owner (`test_an_owned_one_shot_never_runs_on_a_destroyed_owner`), and no code under `swi3s_studio/ui` schedules a two-argument `QTimer.singleShot(ms, fn)`, which can call a widget deleted before it fires (`test_widget_code_schedules_no_unowned_one_shot`).
- `test_links_gui.py` — multi-Link analysis in the real `MainWindow` (offscreen): each Cursors row seeks its own cursor and the A1-A2 row seeks A1 (`test_each_cursor_row_seeks_its_own_cursor_and_the_delta_row_seeks_a1`),
  per-Link state follows the active Link; add / switch / remove / rename; each Link keeps
  its command filter and column widths; background re-decodes; the load queue's kinds;
  cross-Link bookmarks, offsets and Align; the stacked timeline; All Links; the three
  independent pane groups, each at the same instant on its own Link; a pane's menu acting
  on its group's Link; the saved multi-Link layout; and regressions for a removed Link's
  re-decode, a workspace Link that fails, a Link added while a workspace loads (each saved
  Link's state lands on its own capture, matched by Session), floating docks, Locate
  Sub-Capture results landing on the searched capture's Link or dropped when it is gone, a
  background Bus Grid persistence result keeping its Link's CDS column, measured rates
  within a tolerance. A switch's caches are pinned by COUNTS (no re-measure, no refit),
  since a CI-safe wall clock cannot see them. Picking a Link in the Commands picker, when the clamp moves the cursor's instant, moves every playhead to the new instant. A Commands filter change never moves the cursor: the table re-selects the nearest visible command (asserted after every change, at least one of which hides the current row), and a workspace saved with a filter reopens at its cursor. A reopened workspace shows its active Link and cursor on every band, also when the saved cursor equals the live one, and a lane's filter restore does not make that lane's Link active. Removing the Link that reached furthest fits the timeline to the Links left. A reopened workspace restores a saved cursor of 5000 in both bottom-scope arms. A row picked in the Commands table while another pane group made a different Link active is read from the Link the table shows: the cursor moves to that Link's command, on that Link. A real click on each All Links row leaves that row current and alone selected, its Link active and the cursor on its command (`test_a_click_on_any_all_links_row_leaves_that_row_highlighted`). PageDown after a click on another Link's band highlights the row at the cursor (`test_page_down_after_a_click_on_another_links_band_highlights_the_row_at_the_cursor`). A Link added while All Links is on keeps the row at the cursor current (`test_a_link_added_while_all_links_is_on_keeps_the_row_at_the_cursor_current`). A Commands filter in All Links reaches every Link's band, its drawn ticks and its Left/Right stops, and a band whose Link the single-Link table does not show draws every command (`test_a_commands_filter_in_all_links_reaches_every_links_band`). A capture that replaces the Links while Commands shows All Links leaves the table, the Devices filter title and the sort as one Link has them (`test_a_capture_replacing_the_links_leaves_all_links_in_the_commands_table`). A dialog that changes the active Link while open still acts on the Link it was opened on: Export Audio writes that Link's streams under its name, Scramblers and Devices apply to its Session, Commands ▸ Export as CSV writes the Link its file is named for, Export Audio's summary lists under Resampled only the streams written at another rate than their own, Force Column Count and a CSV import confirmed in its prompt re-decode the Link they asked about, and a re-decode asked for a Session re-decodes that one (`test_export_audio_writes_the_link_the_dialog_was_opened_on`, `test_scrambler_overrides_apply_to_the_link_the_dialog_was_opened_on`, `test_devices_apply_to_the_link_the_dialog_was_opened_on`, `test_export_commands_writes_the_link_its_file_is_named_for`, `test_export_audio_notes_only_the_streams_it_resampled`, `test_force_column_count_pins_the_link_the_prompt_was_opened_on`, `test_a_csv_import_confirmed_in_its_prompt_imposes_on_the_link_it_was_asked_for`, `test_a_re_decode_asked_for_a_session_re_decodes_that_session_not_the_active_one`). The focus a pane gets back as the window is activated or a menu closes leaves the active Link as it is, and focus moved into it by Tab or a click makes its Link active (`test_focus_given_back_by_the_windows_activation_or_a_popup_leaves_the_active_link`). The window's Samples and CDS windows are the active Link's panel state, read from a Link made active before its tables are bound (`test_the_samples_and_cds_windows_are_read_from_the_active_links_panel_state`).
- `test_link_sequences.py` — seeded random sequences of Link operations (offsets,
  activations, cursor moves, Align, removals and additions, All Links scopes) on three
  Links, with `window_checks.check_window` after every step, a cursor round-trip property,
  and a save and reopen that must bring back what was displayed, band ranges included. A
  failure names its seed and step. `tests/window_checks.py` is the shared helper: it
  recomputes the derived state (band ranges, the remembered cursor instant, every index
  that names a Link) from the Links' sessions and offsets and compares it with what is shown.
- `test_redecode_fork_gui.py` — a re-decode runs on a fork of the Link's Session and is adopted on the GUI thread. The load worker is paused on an Event inside the decode (before its decoder runs, and while it copies its audio out), and the GUI thread reads the live Session meanwhile: it still holds its decoder, source and results, a cursor move and the Capture pane's bit marks read them, the caches that cursor move fills are not kept over the adopted decode, and a data-port or region name set meanwhile is kept with its `source` entry. The views are rebuilt once; a re-decode queued behind another forks what the first left; a factory that returns anything but its fork fails the load and leaves the Link. A large capture's re-decode writes its audio files in a scratch folder of its own, the GUI reading the live Session's store unchanged while it runs, and one that is cancelled or fails leaves the live Session's as it was.
- `test_session_fork.py` — core. `Session.fork` shares no dict, list or set with its Session and leaves it whole while the fork re-decodes; `Session.adopt` takes what the fork assigned (even a reset to the value it had) and the decode inputs, merges `source` per key (a region CSV and a column pin the fork removed are gone, `test_adopt_removes_a_source_key_the_fork_removed`), keeps names set on the Session meanwhile, rebuilds the register files over a register map bound meanwhile, and refuses a Session that is not a fork.
- `test_load_queue_settles.py` — every load settles exactly once (its `after` or its
  `on_fail`) whichever stage fails: the decode, building the views before or after the
  session became a Link, or the caller's follow-on, for an open, an added Link and a
  re-decode; a failure does not stall the requests queued behind it; a re-decode
  discarded because its Link was removed, queued or running, or queued behind an open that
  replaces its Link, settles as failed without decoding; and
  re-decodes of one Link queued behind a running decode that set different things all
  land, a later one replacing only a queued one that sets the same thing; an open
  cancels the running decode and drops the queued Links, and those settle with neither callback
  (`test_an_open_settles_the_running_and_the_queued_loads_it_replaces_with_neither`), also an added Link whose decode finished before the open was asked for, whose session is closed unloaded (`test_an_open_discards_an_added_link_whose_decode_finished_before_the_open`). A re-decode that lands after the user moved to the Timing Calculator or the Bus Visualizer leaves that mode; an added Link lands in Analysis.
- `test_two_links.py` — two Links end to end on the `conftest.two_link_captures` fixture:
  one `.sal` carrying both, each Link decoding exactly as it does alone, one file-wide
  timeline, File ▸ Open taking both through the dialog and the real load queue, one row
  opening one Link, adding a Link from a second file, and Align recovering a known offset
  between two files to within one sample. Also the in-app **two-Link demo** (Open Demo Capture ▸
  PHY2): it IS the fixture, edge for edge; it loads synchronously and through the async
  queue; and a saved workspace rebuilds its delayed second Link. Next / Previous SSCR/DSCR
  Commit step through every Link's commits in All Links, and with no commit beyond the
  playhead, on one Link or all, leave it where it is. Set Time Offset and Switch Link refuse
  an index the LinkSet refuses and move no Link
  (`test_the_window_reaches_a_link_by_index_only_through_the_link_set`).
- `test_cursor_cost.py` — what a cursor move is ALLOWED TO DO, asserted as **counts, not
  wall-clock times**: a move inside the Decoded-Samples window builds zero rows, a move
  outside builds at most one window's worth, a config region above
  `_TX_PERSIST_SYNC_MAX_UIS` goes to the worker thread while one below it stays inline, and
  a hidden dock costs nothing; a filtered move lands where a search of the filtered starts
  does and allocates a fixed amount, with no copy of them
  (`test_a_filtered_cursor_move_copies_no_filtered_starts`). Counts are deterministic and identical on a loaded runner, so
  they fail on drift where a ceiling only fails on a cliff, and they can say "and not on the
  GUI thread", which a ceiling on a *function* cannot.
- `test_phy_bringup_gui.py` — a capture with a §5.1.2 bring-up loads into Analysis with
  the timeline bring-up band + PHY label, with the grid gated at t=0; a capture joined mid-stream draws no bring-up
  band and keeps the Capture pane's DP/DN line names.
- `test_timeline.py` — the timeline ribbon's tick paint order (significant marks win a
  colliding pixel over Pings) and distinct per-kind colours, and that no legend entry whose
  colour flips between near-white and near-black across the palettes names a shade. A commit
  whose Row_Delay the decode rejected is labelled, coloured and ranked a Commit, not a Commit
  + SSP (`test_a_commit_whose_row_delay_the_decode_rejected_is_a_commit_with_no_ssp`).
- `test_timeline_interaction.py` — the ribbon driven by **real Qt input events**
  (`QApplication.sendEvent`): wheel zoom about the pointer, the zoom limits (the whole
  capture; 16 samples), horizontal and Shift-wheel pan, a middle-drag keeping the grabbed
  sample under the pointer, click-to-seek, a left drag that coalesces its seeks and ends
  where the button was released, bookmark drag, double-click reset, and that a TOLD view
  (`set_view`) does not re-announce itself; Left/Right through the commands (the ends, a tie
  at the cursor, the command-table filter, Ctrl through the commits, the zoomed view
  recentred); the hover for a command, a commit point and a config band, and none for a command
  the draw filter hides. In a stack of Links: zooming or panning one band
  shows the same instants on the other at any offset, a band click makes its Link active at
  the clicked sample, and a zoom or pan moves no cursor and rebuilds no pane (counted).
- `test_bookmark_deltas.py` — bookmark ΔRows / ΔUI: on one Link exact COUNTS (a DLV pair
  across the Safe-Lock-4 to 16-column commit);
  across two Links shown only where they SHARE that timing over the interval, judged per
  geometry region: rows withheld for an 8- vs 16-column pair whose capture-wide rates agree,
  withheld across a column change, nothing claimed where a Link was not recording or is in
  its bring-up, both shown where both Links share both rates.
- `test_timeline_decimation.py` — the ribbon's tick and commit-point decimation (one mark
  per pixel column, the most significant) equals a per-command loop exactly, kept in the
  test as the oracle: every column's winner and the list's order, over
  random commands of every rank listed out of time order, colliding and missing starts, a
  filter, many zooms, several widths, and a negative domain (a stacked Link), and every
  set_draw_filter, set_events and set_commit_points call is drawn even when several land
  between two paints (the caches are keyed by generation, not by object identity).
- `test_dialogs_gui.py` — the dialogs driven as a user would, through `_drive` (§8): Export
  Audio (per-stream selection, the playback rate seeding the export rate, a typed rate, the
  WAV written at that rate, a stream of unknown rate named with the rate assumed and a
  Play of one named in the status bar, nothing ticked, cancel), Import Visualizer CSV (a source required, authoring compare-only, a
  capture CSV refused, a legacy config reaching its upgrade: `test_importing_a_legacy_config_csv_reaches_its_upgrade`), Import Peripheral Register Map (preview, coalesce toggle, normalized
  JSON, a broken file), Set Time Offset (unit conversion to the picosecond, cancel, OK with nothing typed keeping an
  offset past ±1000 s: `test_ok_on_set_offset_with_nothing_typed_keeps_the_offset`), and the
  modal dialogs' theme (each takes `analyzer_stylesheet()`, its dim text and small radius from
  `VizTheme`).
- `test_modal_guard.py` — the conftest guard itself: an unpatched modal answers "cancel" and
  is recorded, a test's own patch wins, every guarded name exists, and every static dialog
  helper the app calls is guarded (read from the source: every static helper called on a Q...Dialog class or QMessageBox is checked).
  A static helper with a parent is recorded under its caption; a menu opened on an instance is cancelled.
- `test_modes_gui.py` — the **three-mode shell**: the mode controller (`_mode_mgr.switch_to`, which the Mode menu drives) swaps the central page
  and the visible dock set per mode (Visualization | Timing | Analysis); Analysis-only menus
  gate by mode; returning to a mode restores its layout; the active mode round-trips through
  the workspace. Also: Visualization authoring places the grid + flags a seeded bus clash,
  the authored config can be compared in the Analyzer (Decode ▸ Import Visualizer CSV), and
  the workspace persists the authored
  config + timing inputs; the Keyboard Shortcuts help opens and names the pane-maximize and cursor keys; the arrow keys step through the authoring cells.

**Visualization-mode authoring + Timing-mode (mostly Qt-free)**
- `test_authoring.py` (includes `test_a_group_separator_cannot_be_typed_into_a_numeric_cell_and_never_breaks_commit`) — `BusConfig` ↔ the v2.0 CSV (the engine + C++ core read it) + dict
  round-trips; an authored config is placed by the `grid_from_config` cascade (and yields register
  writes), including wide-bit held-column identity; every data port gets a name in the CSV;
  a port whose skipping numerator is at least the denominator reports that every interval is
  skipped, not an interval overflow.
- `test_authoring_readouts.py` — the authoring panel's System SSP interval is the model's
  `Interface.pattern_lcm` over the drawn ports (a skipping port's period is Interval x
  SkippingDenominator) and each port's rate is the core's, TX_PRESENT counted in every flow
  mode that has one. A port that carries a channel but is not enabled is left out by the
  panel, `pattern_lcm` and the core, while `Interface.interval_lcm` counts every port with a
  channel (`test_a_disabled_port_with_channels_is_left_out_of_the_ssp_interval`).
- `test_authoring_dp_columns.py` — a Bus Visualizer data port column follows its name chip:
  every default chip shows its label at the default width; a long rename widens the column
  (chip and entries one width) so the chip draws the whole name, a shorter rename or an
  empty name narrows it again, a loaded config's names size its columns, and a name past
  the maximum width is elided with the whole name in the tooltip. A chip opens its Number &
  Name dialog on the release of a click on it, never on the press alone or for a press
  released off it (`test_a_chip_opens_its_dialog_on_the_release_of_a_click_on_it`), and a
  rename through it, its dialog running a modal loop of its own, leaves a checkbox ticking and
  Maximize Frame emitting
  (`test_after_a_rename_through_the_chip_the_checkboxes_and_buttons_take_clicks`).
- `test_timing.py` — `TimingView` renders the
  inequality headings + the summary table and round-trips its inputs. A Manager that forces its
  keeper leaves keeper_Man not applicable (no terms, infinite margin and F_max) and moves no
  other leg, and at the default, EDE, SoundWire and 4x inputs, where keeper_Man does not bind, nor the binding rate
  (`test_a_forced_keeper_leaves_keeper_man_not_applicable_and_moves_no_other_leg`); where keeper_Man binds (about 15.55 MHz) a forced keeper moves the binding to MP_setup at about 16.09 MHz, and a leg that does not apply never bounds F_max_binding_MHz or names binding_inequality, whatever its rate bound reads (`test_a_forced_keeper_moves_the_binding_rate_off_keeper_man_where_it_binds`). `binding_at_own_corners` reads each leg from its own result over the same bounding set: one result for every leg gives that result's binding rate and leg, a leg given a result where it binds lower binds, and a P→P data leg never does (`test_the_binding_rate_at_own_corners_reads_each_leg_from_its_own_result`).
  F_max stops at the toggle ceiling, 1000 × duty_min / t_RF,max, one slowest edge per shortest half period (`test_the_toggle_ceiling_is_one_slowest_edge_per_shortest_half_period`, with the SoundWire 5.0 and 6.0 ns cases); a leg at the ceiling names it in its F_max note with the numbers of its formula, 1000 × duty_min / t_RF,max (`test_no_ui_scaled_leg_reports_an_fmax_past_the_toggle_ceiling`); t_RF,max includes the top of every slew row's range, so every leg's worst corner of one set of rows has one ceiling (`test_every_corner_of_a_set_of_slew_rows_has_the_ceiling_of_their_slowest_edge`); a RowPoint copies, deep-copies and pickles as a RowPoint with its text and position (`test_a_row_point_survives_copy_deepcopy_and_pickle`). Each keeper leg's timeline draws the keeper's threshold at the corner `_keeper_case` returns, the one the leg prices, on a conventional and an EndDriveEarly release (`test_a_keeper_timeline_draws_the_corner_its_leg_is_priced_on`). No leg's margin moves
  with a t_RF lane outside its declared `_LEGAL_LANES` set (a releasing EDE side's contention legs also read its DATA lane, through the release's ramp term; the sweeps include SoundWire sides, `_LEGAL_LANES_SW_MAN` / `_LEGAL_LANES_SW_PER`); no leg shows a structurally zero
  term (checklist rule 5), and every zero-valued term is a parameter whose row can reach
  zero; the calculator's module docstring states the number of legs in `INEQUALITIES`.
  Also the conventions that carry no number and so would fail silently: every leg's terms read in **physical
  time order** (receiver window last, clock lane before data, a peripheral launcher's
  launch between its two crossings; a keeper leg's launch, its crossing of the keeper's threshold, closing edge (on keeper_Per then the spacing of the Peripheral's two detections), release, then the keeper's response; a contention leg's releaser (an EndDriveEarly release as its t_DD, ramp, EDE Delay and the UI back to the closing edge), handover UIs, then acquirer; on P→P the two detections stay gathered ahead of the release), **A drives and B samples** on all four P→P legs (also on buses with SoundWire Peripherals, whose `,anchor` term follows A's launch row and reads no row), the
  1)–17) numbering matches the display order, every printed symbol **resolves to an input
  row** (or a declared row-less key), and the term highlight's **click regions agree with
  the painted glyphs** at every sample point on every row — the invariant that catches a
  hit-test laying out at a different font from the paint path; a click on an input row's
  name toggles its highlight as a term's does; the naming-scheme test reads each crossing as `X_<pair>[,<device>],<edge>[,slow|fast],<role>` and also asserts the sweep yields every qualifier it names (X_MP/X_PM/X_PP/X_K, A/B, rise/fall, rr/rf/fr/ff, slow/fast, late/early) and the ramp to V_OH / V_OL as `<dev>_t_RF,DATA,rise` and `,fall`, then `,fast`, each of which keys on its lane's row, and an anchor correction as a Peripheral's `,anchor,rise` / `,fall` and a Manager's `,anchor,rr` / `,rf` / `,fr` / `,ff`, then `,fast` on the fast data edge, each keyed on its launch row; every crossing names its edge, `rise` / `fall` or a Sigma_cross,PM sum's case letters, every ramp to V_OH / V_OL ends `,rise` / `,fall` and every anchor term names its edges, and no clock detection is `X_PP`, over every pairing of the spec sources with EndDriveEarly and zero to two handover UIs, both ramp shapes at asymmetric V_OH / V_OL, each P→P placement, zero noise, every supply assignment on both data-edge sets and the view's two columns (`test_every_crossing_and_ramp_symbol_names_its_edge`); the click test pins which leg and term the diagram draws, and the time-order rules 1-4 also run under EDE and SoundWire sides. One device has one supply: each crossing's
  rail and threshold come from its two devices, and each leg reports its worst assignment, and no supply inside the tolerance (each device's nominal, ends and halfway points) leaves less.
  The summary's F_max columns and the F_max after each substitution row's margin print the
  column's worst-corner F_max only where its inequality holds a UI term with a nonzero
  coefficient (UI, or N·UI with N > 0), the summary '—' and the row nothing where it holds
  none: on the default PHY2 page, its Handover UI box ticked, every inequality but MP_hold,
  PM_hold and PP_hold shows one, MP_hold_ho's 1·UI among them, and with the box cleared the
  three handover holds show none either
  (`test_f_max_shows_only_where_the_inequality_holds_a_ui_term`). A Manager t_DD, t_ZD or
  t_DZ that a clocked launch places counts as a UI term: on the Example column under 4x CLK at
  12.288 MHz MP_hold shows 12.167 MHz with its note as the tooltip, PM_hold and PP_hold none,
  and with the box cleared MP_hold_ho and PM_contention show theirs and PP_contention none, in
  the row and the summary alike, the Specification column's plain holds still none
  (`test_f_max_shows_where_a_clocked_manager_timing_makes_the_margin_rate_dependent`). `compute` refuses with a ValueError naming the input any number that is not finite, a per-edge slew
  tolerance or supply tolerance δ outside [0, 1), a clock rate, trace velocity or nominal supply
  that is not positive, a duty floor outside (0, 0.5], a handover UI count that is negative or not a whole number (`test_a_handover_count_is_a_whole_number_of_uis`) and a negative slew, bus length, trace mismatch fraction, noise fraction α or keeper response (zero values of these are evaluated)
  (`test_an_input_no_leg_can_be_evaluated_at_is_refused_with_a_value_error`). A clocked Manager launch placed off its row's value carries its placement note on every leg that shows it (`test_a_clocked_manager_launch_carries_its_placement_note_on_every_leg`); a crossing term shows its coefficient positive under its operator, which is `-` exactly where the value subtracts (`test_a_crossing_term_shows_a_positive_coefficient_under_its_operator`); the lane-decomposition check is relative to the values, so a slew far past the spin boxes' range is evaluated (`test_the_lane_decomposition_check_scales_with_the_slews`). A tie between supply
  assignments is one to 1e-12 ns and keeps a leg's first case (`_worse_case`) where there is one
  (`test_a_tie_between_supply_assignments_is_one_to_the_rounding_of_its_sums`). The
  contention-order rule also runs at two handover UIs. PHY1 is chosen per side by the spec selector, reseeds the page with PHY1's rows and persists through `to_dict` (`test_phy1_selector_reseeds_spec_and_persists`). No P→P leg reads one `Per` row for both devices, also on buses with SoundWire Peripherals, whose `,anchor` term follows A's launch row and reads no row (`test_no_pp_leg_reads_one_per_row_for_both_devices`). A gathered crossing's symbol, factors and note state one sum: the factors add to the value in force, the bracketed symbol carries one crossing name per coefficient, and the note says the same sum (`test_a_gathered_crossing_states_arithmetic_that_actually_adds_up`). Rise/Fall Times holds the t_RF rows and the per-edge slew, System Properties holds the V_SEOS tolerance, noise fraction, bus length and length mismatch, each card carries its title in its own top-left cell, and the two ramp-model pickers sit in the top bar (`test_the_parameter_sections_and_where_the_ramp_models_live`). The highlight's wash is a class the document carries on exactly the active keys (`test_the_wash_is_applied_by_class_to_exactly_the_active_keys`), an anchored term keeps its palette ink in both modes, compared by render, and that test skips where no glyph rasterises (`test_anchored_terms_keep_the_palette_ink_in_both_modes`), a click on an operator between terms is inert and only empty space clears the highlight (`test_a_click_between_terms_is_inert_and_only_empty_space_clears`), and a toggle, or a click on a parameter row's name, is a repaint that runs neither the corner search nor `compute` and does not change the item text (`test_a_highlight_is_a_repaint_and_not_a_recompute`).
- `test_timing_search_margins.py` — the margins the corner search reads: at corners of every pair and column the page offers, with and without a handover UI and on a few pairs at each placement, an exponential ramp and a forced keeper, each leg's margin from `_margins_at` and its tie case equal `_compute_at`'s on every run `compute` evaluates, bit for bit, and `_leg_margins` equals the margin `compute` reports (`test_the_margins_the_corner_search_reads_are_the_ones_compute_reports`); a leg outside `_LEGS_READING_PERIPHERAL_B` has one margin and tie case at assignments that differ in Peripheral B's supply alone (`test_only_the_pp_legs_read_peripheral_bs_supply`), every listed leg reads it on the SWI3S PHY2 page (`test_every_leg_listed_as_reading_peripheral_bs_supply_reads_it`), and a leg `_LEGS_READING_SLOW_EDGE` does not list for a DATA lane has one margin and tie case with that lane's slow-edge role on either edge (`test_only_the_listed_legs_read_a_data_lanes_slow_edge`).
- `test_timing_corner_refine.py` — the corner search's refinement of τ, α and δ inside their
  ranges (`_refine_fraction_row`): on SWI3S PHY2 with fixed slews and wide τ, α and δ
  ranges, MP_setup's V-shaped minimum along τ between the samples at three quarters and at
  max, below every sample by more than 5 ps, is the search's τ pick, and no point of a sweep
  in steps of 1/500 of the range leaves less margin by more than the refinement's tolerance
  (`test_the_corner_search_finds_a_tau_minimum_between_two_samples`); a V-shaped minimum
  inside one interval is found from an end sample or an interior one, a deeper minimum by a
  sample other than the least is found, and a margin the row does not move takes no
  evaluation beyond the samples.
- `test_timing_cross_spec.py` — mixed SWI3S ↔ SoundWire 1.3 timing, by section of the file:
  - **Non-regression.** With both sides SWI3S the calculator is identical to single-spec;
    every leg's displayed terms sum to its margin, also with Man CLK, Man DATA and Per DATA at
    three different t_RF values; PP_setup / PP_setup_ho follow the Per DATA lane and never Man
    DATA; the P→P data crossing takes the Peripheral's ramp shape and the clock lane the
    Manager's.
  - **Anchor placement.** A launch sits at its anchor at every slew and each crossing is
    charged from it; the Manager's times are measured from its clock reference; no edge's slew
    leaves its spec's range under the per-edge slew tolerance, which scales the anchor and the
    reference with the edge they are on, and no edge of any lane, Manager lanes included, leaves its spec's t_RF range; on a linear ramp a keeper leg waits for t_DD and the data's
    crossing of the Manager's V_IH,max / V_IL,min at the Manager, a Peripheral's offset by the
    ground shift
    (`test_the_keeper_leg_charges_the_launch_at_its_anchor_and_its_crossing_at_the_manager`), and an
    EndDriveEarly release is t_DD + t_RF + EDE Delay − UI, on either side; on an exponential ramp an
    EDE release's ramp to V_OH / V_OL is the ramp's closed-form crossing time, on the slower
    data edge on a contention leg, so its margin drops by (c − 1)·t_RF on a late edge at
    0.10 / 0.90 and at asymmetric pairs and by nothing at 0.20 / 0.80, and on the edge its
    keeper crossing is priced on as the EDE keeper leg's credit
    (`test_an_exponential_ramp_to_v_oh_is_its_true_crossing_on_keeper_and_ede_legs`), the Manager's
    EDE release on MP_contention charges c·t_RF on a late edge, read from its own term
    (`test_a_manager_ede_release_charges_its_exponential_ramp_to_v_oh`), and where the two
    polarities' keeper crossings tie a keeper leg takes the rising edge, and where the two
    ramps tie an EDE release the falling one, while values a few parts in a million apart are
    not a tie (`test_the_edge_tie_goes_rising_on_a_keeper_and_falling_on_an_ede_release`), and
    the EDE keeper leg takes its keeper crossing and its ramp on one data edge, against a SWI3S
    or a SoundWire Manager
    (`test_a_keepers_ede_leg_takes_its_crossing_and_ramp_on_one_data_edge`); the
    corner search stays exact there
    (`test_the_corner_search_is_exact_where_the_ramp_to_v_oh_is_not_one_t_rf`). The term names
    the edge it is priced on, `<dev>_t_RF,DATA,rise` / `,fall`, and one
    ramp symbol carries one value on every leg at every supply assignment, its coefficient the
    closed form of that edge, at four V_OH / V_OL pairs over SoundWire and SWI3S sides,
    EndDriveEarly and handover UIs
    (`test_one_ramp_symbol_has_one_value_on_every_leg_at_every_supply_assignment`). A ramp to
    V_OH / V_OL priced on the fast data edge carries `,fast` and its note names the fast edge,
    so one ramp symbol has one value across every leg of a result
    (`test_a_ramp_priced_on_the_fast_edge_names_it`). An EndDriveEarly
    release is shown on each contention leg as its parts in time order from the edge that opens the driven UI and summing to the
    release at 0, 1 and 2 handover UIs, SoundWire on either side and both ramp shapes.
  - **The SoundWire equivalents.** A SoundWire side's presets are its SWI3S equivalents
    (`sw13_equivalents`, Peripheral and Manager, small and large), each the derivation
    rounded outward to 0.1 ns; a SoundWire side evaluates exactly as a SWI3S side with the same
    rows but for its data-input window, its anchor corrections and a SoundWire Manager's keeper
    threshold; a SoundWire Peripheral takes no clock-side offset at the late end (V_IH,max,
    SoundWire's 65 %) and at the early end the clock's lead from V_IH,min / V_IL,max to 50 %,
    taken off its t_IS and added to its t_DD / t_ZD minima, on both clock polarities and at
    an edited window; a SoundWire receive row's correction to the clock slew is zero at its
    derivation slew and exact at the ends of the range, shown on every setup and hold leg as
    `<dev>_t_<IS|IH>,ref,<edge>` at both clock polarities
    (`test_a_soundwire_receive_row_follows_the_clock_slew_exactly`,
    `test_a_soundwire_receive_row_carries_its_correction_on_its_legs`); an anchor correction is zero
    at the equivalents' own slews for both system sizes and its note states the slews that
    reproduce its move; a SoundWire anchor takes its side's ramp shape and follows the V_OH /
    V_OL in force (`test_a_soundwire_anchor_follows_the_v_oh_and_v_ol_the_calculator_reads`),
    an exponential ramp's 80 % point being (ln(1−V_OL) − ln 0.2)/ln 4 of a slew after its anchor;
    every `,anchor` term is its launch's closed-form placement on the data edge and the Manager
    clock edge the leg's timeline draws it on, a falling launch on the falling ramp, at
    0.20 / 0.80 and three pairs with V_OH + V_OL ≠ 1, on both shapes, with EndDriveEarly and
    handover UIs, and the correction matches the closed form at every pair of polarities
    (`test_every_soundwire_anchor_is_its_launchs_placement_at_the_edges_it_is_drawn_on`);
    an `,anchor` term names its edges, a Peripheral's data edge
    `,anchor,rise` / `,anchor,fall` and a Manager's clock then data edge `,anchor,rr` / `,rf` /
    `,fr` / `,ff`, then `,fast` on the max corner where the side's DATA lane is in the leg's
    fast data-edge set, its value is `sw_anchor_ns` on those edges at its row's corner, and one
    symbol has one value on every leg of both data-edge sets at each supply assignment and
    corner (`test_one_anchor_symbol_has_one_value_on_every_leg_at_every_supply_assignment`);
    a SoundWire t_OV launch and an EndDriveEarly keeper leg are reported at the worse of
    the slow and fast data edge; a SoundWire Manager's margins do not depend on the launch mode; the SoundWire hold bound is t_ZD_Data,Min, not t_OH_Data (`test_soundwire_hold_bound_is_t_ZD_not_t_OH`); an edge anchored at its 80 % point is also evaluated on its fast factor where its anchor and a crossing of it both enter, and the leg reports the worse (`test_an_eighty_percent_anchored_edge_is_evaluated_on_its_fast_factor_too`).
  - **Advisories and sources.** SoundWire caps the clock below the SWI3S rate, and the ceiling is
    the lower side's maximum, PHY1's 6.6 MHz against SoundWire; a SoundWire data
    input's crossings take a 35–65 % window on both edges while every clock input keeps the
    V_IH / V_IL rows; a SoundWire Manager seeds its 2.5 ns keeper response and a negative
    t_IS; the keeper legs count the response from the Manager's threshold at its supply, a
    SWI3S Manager's V_IH,max / V_IL,min and a SoundWire Manager's V_TH_Keeper,max /
    V_TL_Keeper,min, a Peripheral's data offset by the ground shift, and each term's note names
    the source, the threshold and the ground shift
    (`test_a_keeper_counts_its_response_from_the_managers_threshold`); a conventional release's
    keeper crossing is its closed form on both ramp shapes at asymmetric V_OH / V_OL, on the
    edge whose crossing is the later after the clock reference with a SoundWire launch's
    anchor placed on that edge, with either Manager and a SWI3S or a SoundWire Peripheral
    (`test_a_keepers_crossing_is_its_closed_form_on_either_shape`), keeper_Man opens on the clock edge that places a SoundWire Manager's launch the later; at V_OL 0.30 that is the falling edge, which leaves the keeper 1.0 ns less than the rising one (`test_keeper_man_opens_on_the_clock_edge_that_places_its_launch_later`), and the keeper term's note names the Manager's source; an EndDriveEarly release
    counts its keeper leg from the keeper's threshold crossing, against either Manager
    (`test_a_keeper_counts_an_ede_release_from_its_threshold_crossing`);
    converted terms carry provenance; every unratified source (the proposed revision and EDE)
    carries PROPOSAL_NOTE first in the result caveats; a SoundWire pair's caveats end with
    `HANDOVER_SW_PAIR_NOTE`, the handover-UI count taken as given, and a mixed bus's end with
    `HANDOVER_CROSS_SPEC_NOTE` (`test_a_soundwire_side_flags_the_handover_assumption`); the EDE column's PVT spreads are not
    tighter than 2:1, t_DZ having a minimum of 0.
  - **The page.** A spec change on either side reseeds the whole page from the selected pair, Manager rows and F_CLK included (`test_a_spec_change_reseeds_the_page_from_the_selected_pair`); spec selection round-trips
    and a legacy dict defaults to SWI3S; a legacy PHY1 workspace restores as a PHY1 bus; the
    PHY1 / PHY2 Example columns follow the table structure; the two SWI3S PHYs are
    independently selectable per side; the size row hides and returns with the SoundWire
    selection; the launch hint names the right-hand column by its heading as the one the selector
    drives (`test_the_launch_hint_names_only_the_column_the_selector_drives`).
  - **The proposed revision** closes every failing inequality at the reference corner, leaves
    a sub-ns deficit at the design target, carries its unratified flag, and reaches only one of
    two hold terms on a mixed bus. The proposed and EDE presets hold the Example column's
    values (`test_the_proposed_presets_hold_the_example_columns_values`).
  - **Manager launch mode** (analog, 2x, 4x): clock launch beats analog on both MP legs at the
    design rate, the two clock modes are bounded from opposite ends, the mode governs every
    Manager output including the EDE t_DZ, all three Manager timings are clocked or all analog
    and a 4x clock places them independently, the selector preserves the user's rate and its
    hint tracks the rate and flags the ceiling, a clocked launch never snaps below the tabulated
    minimum and never governs the Specification column, the launch hint names only the column the selector drives (`test_the_launch_hint_names_only_the_column_the_selector_drives`), and the mode round-trips with legacy
    dicts defaulting to analog; clocking the Manager's release costs MP contention exactly its
    grid-snapped excess over the tabulated t_DZ.
  - **Handover.** Non-contention (the level is owned by the hold_ho legs, contention is an
    overlap bounded by one flight, the out-of-scope split matches the legs' own terms), the
    P→P placement selector and its 2x2 launch methods, PHY1 handing over in zero UIs, PHY2
    needing its UI, a mixed PHY pair taking the larger allocation, every spec source having its own
    allocation, EDE 0 UIs, with an unknown source refused
    (`test_every_spec_source_has_a_handover_allocation`), and a fractional count refused.
  - **Peripheral placement.** Worst Per Inequality gives both default columns their pinned
    margins on every leg (`test_worst_per_inequality_gives_each_default_column_its_margins`);
    All near the Manager reads t_PD and t_PD,mis as 0 on every M→P, P→M and MP_contention leg
    at any bus length, with no flight on the P→P, P→M and P→P contention and keeper legs, and
    Worst Per Inequality at 30 cm charges t_PD,mis on every M→P and P→M setup and hold leg
    (`test_all_near_the_manager_puts_every_peripheral_at_0_cm_on_every_leg`); a term a
    placement sets to zero is shown at 0.00 and drawn as a span of no length: under All near
    the Manager t_PD, t_PD,mis and t_PD,mis,AB on every leg that carries them, each leg
    printing Worst Per Inequality's terms but the P→P flights the placement does not levy,
    and under All at the far end t_PD,mis,AB
    (`test_a_term_a_placement_sets_to_zero_is_shown_and_drawn`); a keeper response of 0 ns is
    shown at 0.00 as the last term of both keeper legs, conventional and EndDriveEarly, with
    the terms they print at its default, and drawn as a span of no length
    (`test_a_zero_keeper_response_is_shown_and_drawn`); All at the far
    end pins the bus-length row at its max on every leg, so P→M hold and MP_contention bank
    the 30 cm flights and every M→P and P→M setup and hold leg charges t_PD,mis over them
    (`test_all_at_the_far_end_pins_every_peripheral_at_the_bus_rows_max`);
    every P→M setup and hold leg carries one t_PD,mis, a cost, after the data's flight back
    and before the Manager's crossing, 0 under All near the Manager and vPCB_err_frac · t_PD
    under every other placement, moving the margin by exactly its value; under Worst Per
    Inequality setup reads the bus length and mismatch rows at their max and hold the bus at
    its min, where the term reads 0
    (`test_every_pm_setup_and_hold_leg_charges_the_trace_mismatch_after_the_data_s_flight_back`);
    the two driver placements pin it at its max on the four P→P setup and hold legs and leave
    every other leg at Worst Per Inequality's picks, so Driver far, sampler near banks the two
    30 cm flights on P→P hold
    (`test_a_driver_placement_is_one_layout_with_the_far_device_at_the_bus_rows_max`);
    every P→P setup and hold leg, and no other, carries the CLK-vs-DATA trace mismatch over
    A and B's separation as one cost term after A's data's flight, one t_PD,mis with the two
    at opposite ends and 0 with both at one end, read at the bus length and mismatch rows'
    max under Worst Per Inequality, whose margin on each P→P leg is the least any placement
    gives it (`test_every_pp_setup_and_hold_leg_charges_the_trace_mismatch_over_the_separation`);
    every contention leg pays the trace mismatch as its last term, a cost, t_PD,mis on M→P and
    P→M and t_PD,mis,AB on P→P, 0 with both peripherals at one end, at every placement, P→M
    and P→P reading the bus length and mismatch rows at their max and M→P the bus at its min
    (`test_every_contention_leg_charges_the_trace_mismatch_last`);
    under each the search finds the least margin a brute force over a row subset finds, the
    bus row held where pinned and every other row at the search's pick
    (`test_a_pinned_placement_fixes_the_distance_and_the_search_stays_exact`);
    and at both default columns every placement leaves each leg at least Worst Per
    Inequality's margin, the driver placements moving only the P→P legs
    (`test_each_placement_bounds_worst_per_inequality_from_above`).
    The page's Handover UI box starts on the selected pair's allocation on a fresh page, after
    Reset and after a spec change (ticked for PHY2, SoundWire and a mixed pair with either,
    cleared for PHY1 and EDE), on both columns; cleared, PHY2's contention legs fail at every
    rate and PHY1's pass, and ticking it on PHY1 only adds margin
    (`test_handover_ui_checkbox_starts_on_the_pairs_allocation_and_selects_the_ui_term`).
    Cleared, no handover leg of either column carries an N_HO·UI term; ticked, each of the six
    carries exactly one 1·UI term worth its column's UI, and no other leg's margin moves, on a
    PHY2 and an EDE bus (`test_the_handover_ui_box_adds_one_ui_term_to_each_handover_leg_on_both_columns`);
    in the model one UI moves each handover leg's margin by that UI plus the shift of the
    crossings it moves and moves no other leg (`test_no_handover_ui_means_no_ui_term`).
    Each allocated handover UI adds exactly one UI
    to MP_hold_ho, at two clock rates; under a clocked launch MP_hold_ho is at least the same
    column's analog margin and PM_hold_ho is unchanged; one allocated UI clears PP_hold_ho at
    its own worst corner.
  - **Crossing symbols.** One crossing symbol carries one coefficient on every leg it appears
    on, swept over unequal t_RF in both directions, independent Manager/Peripheral ramp shapes
    and noise / supply / slew tolerance, and checked at every supply assignment. A single
    crossing is named for its direction and its edge, so every Peripheral's lone detection of
    the Manager's clock is `X_MP`: a releasing peripheral's on the contention legs is
    `X_MP,rise,late` (`X_MP,fall,late` on a falling edge), an acquiring one's `X_MP,rise,early`
    (`X_MP,fall,early` falling), the names of MP_setup's early clock crossings, which
    Sigma_cross,PM,hold's rf and fr clock lanes and keeper_Per's closing detection carry too,
    and on a P→P leg Peripheral A's `X_MP,A,…` and B's `X_MP,B,…`, B's early detection on
    PP_setup sharing its symbol with P→P contention's acquirer; `X_PM` on the clock lane is
    only a Sigma_cross,PM sum's clock addend beside its data addend, with the sum's case
    letters, PM_setup's `X_PM,rr,late` / `,rf` / `,fr` and Sigma_cross,PM,hold's rr case
    `X_PM,rr,early` and ff case `X_PM,ff,early`, over both spec
    families, EndDriveEarly, zero to two handover UIs, exponential ramps and a pinned P→P
    placement, with each `X_MP` clock symbol at one value per supply assignment
    (`test_every_lone_clock_detection_is_an_x_mp_crossing`). Each crossing term's factors are its
    coefficients and its named lane's t_RF, and its value scales with the slews
    (`test_crossing_terms_are_dimensionless_coefficients_times_a_named_lane_trf`).
  - **Shared edges and polarities.** Where a P→P leg's two clock detections are of one Manager
    edge (PP_hold; PP_hold_ho and a conventional PP_contention at zero handover UIs), both take
    that edge's one slew factor, the worse for the leg, each with its own coefficient, and
    detections of two edges take their corners' own, at every supply assignment and inside the
    slew range. PP_hold_ho at one, two and three handover UIs equals a hand derivation (A's
    early detection is at V_IH, `X_MP,A,rise,early`, on the rising edge an even count gives and
    at V_IL, `X_MP,A,fall,early`, on the falling edge an odd count gives); at an odd count the
    acquirer's turn-on and PM_hold_ho's launch after a rising sampling edge follow a falling
    edge. Every setup and hold leg is the worse of its sampling edge rising and falling, each
    by hand in a window below mid-rail where the other polarity binds, and the two tie in the
    default window at equal supplies. Every contention leg is the worse of its closing edge
    rising and falling, the same way. Sigma_cross,PM,setup is the worst of its same-polarity
    and cross cases, by hand in both windows (the independent recomputation is in
    `test_delta_tpd_ground_shift.py`).
  - **EndDriveEarly.** The EDE release replaces the conventional one on the side that has it;
    the EDE pair is proposal versus EDE; EDE helps every contention leg it owns, and the keeper
    legs read the EDE Delay,min and the ramp to V_OH less the crossing of the keeper's
    threshold and the keeper demand (`test_ede_helps_every_contention_leg_it_owns`);
    one Man_t_DZ is read by the keeper and the contention legs; every EDE value is absolute, so no
    EDE row moves with the rate (`test_no_ede_row_moves_with_the_rate`).
  - **The value on screen is the value in force.** Every governed row agrees with the term it
    feeds; the keeper legs are split so the corner search stays exact; the clock-reference
    test also pins each clock term's sign.
  - **The corner search.** The slews, τ, α and δ are searched jointly on every bus: τ, α and δ over every
    combination of their min, typ and max, and each slew row over its whole range. The corner
    search leaves no leg more margin than brute force over the min/typ/max grid. That holds with a SoundWire side, over the slews,
    τ, α, δ and the bus length in both system sizes, and over the slews, τ, α and δ with the
    Manager's lanes unlinked. It also holds on a SWI3S-only bus, with a linked Man CLK or Man
    DATA t_RF row whose range is not its master's and with α up to 20 %
    (`test_the_corner_search_is_exact_on_a_swi3s_bus_whatever_the_slew_and_noise_ranges`). The
    Timing view's Specification column with SoundWire on both sides at 12.288 MHz shows
    MP_hold, PM_setup and keeper_Per no better than that worst, its inputs taken from the
    page's seed tables (`timing_page_inputs.column`). The search is exact at V_OH / V_OL pairs
    with V_OH + V_OL ≠ 1 (0.80 / 0.15, 0.85 / 0.25, 0.90 / 0.30) with a SoundWire side, on
    both shapes, with EndDriveEarly and handover UIs
    (`test_the_corner_search_is_exact_at_asymmetric_soundwire_levels`). It holds with the
    V_IH / V_IL windows set low, where the direction α and δ move a P->M margin depends on the
    slews: PHY2/PHY2 linear, PHY1 / PHY2 EDE under 4x and 2x, V_OH / V_OL 0.80 / 0.30, and
    exponential ramps (`test_the_corner_search_is_exact_with_the_input_windows_set_low`). It
    also holds where δ leaves P->M hold least inside its range, below both ends and no worse
    than typ, a positive control on the Specification column with a SWI3S PHY2 Manager on an
    exponential ramp and a SoundWire Peripheral
    (`test_the_corner_search_is_exact_where_delta_binds_at_typ`). Where a margin turns inside
    δ's range and rises to another supply assignment's plateau, the search's δ pick is a point
    inside the range below the min/typ/max grid's margin, within 0.2 ps of a fine sweep, and
    the search without the sampling misses it
    (`test_the_corner_search_finds_an_interior_delta_minimum_past_a_supply_case_boundary`). Every leg's least combination is refined along each of τ, α and δ once, and a point found for one is reported for that row and no other (`test_the_corner_search_refines_each_fraction_row_and_reports_its_inside_point`); the refinement reports an interior minimum of any of the three as a RowPoint there and leaves a combination least at an end as it was (`test_the_refinement_keeps_an_inside_point_only_where_its_margin_is_smaller`). With a SoundWire side or
    without, and at those pairs on exponential ramps, every other row moves each margin by the
    same amount at every corner of the slews, τ, α and δ
    (`test_the_other_rows_move_a_margin_independently_of_the_coupled_rows`). A tie in the joint search goes to the combination with the most rows at typ, so a joint row a leg does not read is reported at typ (`test_a_joint_row_a_leg_does_not_read_is_reported_at_typ`). keeper_Per's search leaves no more margin than the worst of
    the rows its two detections read
    (`test_the_keeper_per_corner_search_is_exact_over_the_rows_its_detections_read`), and on
    both keeper legs, against a SWI3S and a SoundWire Manager, with a conventional and an
    EndDriveEarly release, on both shapes and at the default and a low asymmetric input
    window, the search leaves no more margin than the worst of the slews, τ, α and δ, nor
    than any point of a slew row's range
    (`test_the_corner_search_is_exact_on_both_keeper_legs`).
    Each edge's t_RF is affine in its row between two consecutive kinks of `edge_kinks_ns`, and turns
    at each one, at every τ on SWI3S and SoundWire lanes
    (`test_each_edge_is_affine_in_its_row_between_two_kinks`). No point of a slew row's range leaves
    any leg less margin than the search's corner. Each slew row is scanned at 25 positions, every
    other row at the leg's picks, in four configurations: a Man DATA row linked to a Man CLK row of
    another range, whose kink falls with CLK mid-range and puts MP_setup's corner inside the range; a
    SoundWire Manager (MP_hold); a SoundWire Peripheral on exponential ramps (MP_setup); and the
    Manager's lanes unlinked with τ up to 10 %
    (`test_the_corner_search_is_exact_over_each_slew_rows_whole_range`).
- `test_perf.py` — wall-clock ceilings on the hot paths (marked `perf`, run on their own with
  `pytest -m perf`): decode, engine build, CSV import, `.sal` v3 encode, VCD import (the
  transition counts and the load of a 10M-change dump, `test_vcd_import_ceiling`), a version-0 `.bin` pair's load and a version-0 `.sal`'s, 8M edges each, against the rate reading of the same times in aligned arrays (`test_a_bin_pair_loads_in_the_time_its_rate_reading_takes`, `test_a_version_0_sal_loads_in_the_time_its_rate_reading_takes`), the `.bin` probe of a pair of 20M transitions a file (`test_the_probe_of_a_20m_edge_bin_pair_is_bounded`), cursor move,
  zoom/pan, Link-switch and Timing-recompute budgets, `grid_cells_at` under a 275-register
  config CSV (less than a quarter of the way from the grid built on the CSV's register model
  to the grid built by replaying the CSV first, both through the same native call in the same
  process, and an absolute ceiling), a `.sal`
  load's peak memory against its prediction, a `.sal` meta.json read at its 8 MiB limit over
  hostile JSON shapes (`test_reading_a_sal_meta_json_at_its_size_limit_budget`), and the v3
  chain search over 16 MiB blobs shaped to make it do the most work (among them four
  decoys whose walks each run the whole blob, the search's four passes), and a channel of a
  clock just above twice its rate, which must read, in memory and as
  deflated zip members read through their stream
  (`test_the_v3_chain_search_over_hostile_blobs_budget`,
  `test_the_v3_chain_search_over_hostile_zip_members_budget`), and the leak scan's path forms,
  through which the name review reads a file, over one line at the name review's 4 MB limit
  nested as deep as it goes (`test_the_path_forms_of_a_line_at_the_name_reviews_limit_budget`), and check 3b's whitespace judgement of one 64k-word path of dense conflicts, whose word alignment is quadratic in the words where they differ densely, the stated bound: under its ceiling, and at most five times its time at 32k words (`test_the_whitespace_judgement_of_a_long_path_budget`). Check 2 over a file holding a run of one hostile piece (blanks, `[`, line breaks, blank-and-break pairs, `](`, `<`, backticks, `_` between words, `![`, `[\`) in prose and in each link target, on one line and split over lines, at 8k to 64k characters a run (to 32k for `](` and `[\`): each doubling at most triples the time, and every size stays under a ceiling (`test_check_2_is_linear_in_each_hostile_family_budget`).
  Cliff detectors, not
  micro-benchmarks: the Timing-recompute ceilings, as written, are about three times the
  reference machine's median, and a session whose factor is above 1 widens that. The cursor-move,
  Link-switch and Timing-recompute budgets print their median and worst as a fraction of each
  ceiling at the end of the run (`perf margins`), pass or fail, so a runner creeping up on one
  shows before it goes red.
  A ceiling, median, worst or single run, is written for the reference machine, names its
  workload kind (`compute`, or `allocation` for the workspace read) and is scaled by this
  machine's speed factor for that kind (`tests/perf_scale.py`, below); the Timing-recompute and
  Link-switch budgets and the Timing diagrams' layout ceilings (`_DIAGRAM_CEILINGS`) have ceilings of their own on a shared runner, and checks that the SoundWire Peripheral page is selected before timing it; each recompute is timed from its start to its result applied (the corner search runs on the page's worker) and asserted to have computed margins (no compute error, a rendered result); the cursor-move and Link-switch budgets assert that every dock is visible; the low-entropy locate asserts that the exact-match path returns hits and the no-match path returns none.
- `test_release_gate.py` also pins the advisory mypy run: its summary line counts the package's
  errors only, from a run that reads site-packages while the ratchet keeps `--no-site-packages`
  (`test_the_advisory_mypy_run_reports_its_count_with_the_installed_types`); whatever the run does
  (exit 2, a blocking error, unreadable output, a timeout, a crash, no mypy) the gate exits 0 with
  nothing failed or not run and the summary says `could not run`
  (`test_the_advisory_mypy_run_cannot_fail_the_gate_and_says_when_it_could_not_run`); it runs in the
  commit and release gates, not the guest's
  (`test_the_advisory_mypy_run_is_in_the_commit_and_release_gates_and_not_the_guests`).
- `test_perf_scale.py` — the perf ceilings per machine and per workload kind
  (`tests/perf_scale.py`): a ceiling is the reference machine's ceiling times its kind's
  factor, over generated pairs of factors
  (`test_a_ceiling_is_the_reference_ceiling_times_its_kinds_factor`), and one kind's factor
  does not move another kind's ceiling; a factor below 1 is clamped to 1, kind by kind
  (`test_a_factor_below_one_is_clamped_to_one`); a ceiling with no kind or an unknown one is
  refused, on a shared runner too (`test_a_ceiling_with_no_kind_is_refused`); a shared
  runner's own ceiling is taken unscaled; `perf margins` prints one factor line per kind
  before the budgets (`test_the_margins_table_shows_each_kinds_factor`); a reference recorded
  under another interpreter series is reported as a warning and a `REFERENCE MISMATCH` line
  and still used, and one lacking a field or a kind, naming an unknown kind or another
  workload version is refused; the tree's reference records every kind under 0.5 s; a
  measurement is the median of five timed runs after one untimed run
  (`test_a_measurement_is_the_median_of_five_timed_runs_after_one_untimed_run`); each
  calibration workload is deterministic, and perf_scale.py imports no application module, no
  `importlib` and calls no `__import__`, the scan stating the forms it does not see
  (`test_the_calibration_imports_no_application_code`,
  `test_the_import_scan_sees_the_application_importlib_and_dunder_import`);
  `--record` keeps the recorded reference machine unless given `--new-machine`, and tells
  machines apart by operating system and architecture alone, a stated limit
  (`test_record_tells_machines_apart_by_operating_system_and_architecture_alone`);
  `test_perf.py` has no `assert` holding `<expr> < <number>` but a growth ratio, and each call
  of `ceiling` by that name gives a defined kind as a literal
  (`test_test_perf_has_no_literal_ceiling_and_each_ceiling_call_names_a_defined_kind`,
  the scan over samples in `test_the_literal_ceiling_scan_sees_an_assert_less_than_a_number`),
  its docstring lists each case under the kind the code gives it
  (`test_the_contract_lists_each_cases_kind_as_the_code_assigns_it`), and neither file holds,
  outside a docstring, a string naming a platform in a listed spelling or a listed probe
  outside `machine_id()` (`test_neither_file_names_a_platform_the_scan_sees`, the scan over
  each spelling in `test_the_platform_scan_sees_each_listed_spelling`). Each scan's docstring
  states the forms it does not see; the guest gate's perf stage, which runs each ceiling on
  Windows and Linux, is the authority. No wall clock is asserted.
- `test_perf_retry.py` — a test marked `perf` whose call fails an assertion (a ceiling crossed) is
  called once more, locally and on CI, and fails only if the second call fails too
  (`tests/perf_retry.py`, the hook `tests/conftest.py` imports); an error that is not an assertion,
  and a test not marked `perf`, is not retried; the retried tests are listed at the end of the run
  under `perf re-measured`, whether they then passed or not
  (`test_a_perf_test_over_its_ceiling_passes_when_the_second_measurement_is_under`,
  `test_a_perf_test_over_its_ceiling_twice_fails_and_is_called_exactly_twice`,
  `test_only_a_perf_test_that_fails_an_assertion_is_called_again`, in a synthetic project).
  The CI ceilings (`_SHARED_RUNNER` in `test_perf.py`) follow one rule: about twice the median
  that a CI run prints under `perf margins`, taken over several runs.
- `test_delta_tpd_swing.py` — the crossing envelope's TX swing is a PARAMETER (the crossing envelope takes
  `V_OH_frac` / `V_OL_frac`, which `CalcInputs.envelope()` threads in from `V_OH_min_frac` /
  `V_OL_max_frac`). The ramp from an anchor to V_OH / V_OL (`ramp_to_valid_frac`) is 1 on a
  linear ramp and the closed-form exponential crossing at six level pairs, both polarities, where
  `ramp_level` reads V_OH / V_OL. Unanchored (counted from
  the start of the ramp) a linear crossing scales as 1/swing and an exponential ramp is
  independent of it; anchored (counted from the 20 % point, as `CalcInputs.envelope()` reads
  it) a linear crossing is the unanchored one less V_OL/swing on the crossing's own edge, (1 + τ) on a slow
  one, and an exponential crossing moves with V_OL. Every linear coefficient moves with the pair, the default gives the
  tabulated 0.60 swing (`0.80 − 0.20`), every unanchored linear coefficient scales as 1/swing, an
  inverted swing raises instead of dividing in the envelope and in the anchor and ramp-to-valid
  fractions, and on an exponential ramp those fractions also refuse V_OL ≤ 0 and V_OH ≥ 1 by name;
  a ramp sampled before its start is at its start rail
  (`test_a_ramp_sampled_before_it_starts_is_at_its_start_rail`). A falling edge's 20 % point is its V_OH crossing on both shapes, and a linear falling crossing counts from it, differing from the rising fraction where V_OH + V_OL ≠ 1 (`test_a_falling_edge_counts_from_its_v_oh_level`). The
  calculator path is tested through `CalcInputs.envelope()`. The `rising_*` / `falling_*` deviations carry no per-edge slew tolerance and no anchor, and
  `uncorrelated_diff` is `rising_max − falling_min`.
- `test_timing_vs_reference.py` — **the divergence log, executable.** The same timing model
  exists twice: here, and in a reference analysis vendored as
  `tests/fixtures/timing_reference.json`, which holds every value the file reads from it and
  names the module and revision it came from. Every reference leg except those `_UNCOMPARED_LEGS`
  declares with their reasons (keeper_per_ede, keeper_response_man,
  keeper_man_retired_launch, keeper_window_opens) is evaluated against its counterpart under
  one matched configuration, each delta DECLARED. This model's slew-range limit is lifted for
  the comparison, since the reference applies a plain ±τ.
  `test_every_reference_leg_is_compared_or_declared` fails for a reference leg that is neither
  compared nor declared. `docs/anchors.md` ("The cross-check against the reference") is
  the table of record for what each delta is, its size and the legs it applies to; this file
  holds the same constants. A placement delta takes its edge's slew factor, (1 ± τ). The
  deltas that are a number rather than a formula (the shared-edge slew factor, the supply
  split, the polarity case, the keeper_Per detection spacing and the P→P slew split) are
  pinned per leg and also checked against what the model computes. The P→P contention test also
  pins the three margins the slew-split note quotes: −18.68 in the reference, −15.16 with the
  slew-range limit lifted and −14.83 with it in force.

  A delta that MOVES fails. The deltas are deliberate. The fixture
  is read always; `test_the_fixture_covers_every_read_and_nothing_else` ties it to the reads
  in the file, and a constant missing from the fixture raises KeyError naming the regeneration
  (`test_a_constant_missing_from_the_fixture_fails_naming_the_regeneration`), and, when the reference checkout is present (`SWI3S_TIMING_ANALYSIS` names it),
  `test_the_fixture_matches_the_live_reference` fails naming each value that differs, and each public function the reference has gained or dropped against the fixture (it skips
  only where the checkout has no swtiming directory, and is the only test in the file that skips; a checkout whose `swtiming.emit_ede` does not import fails it, `test_a_reference_checkout_that_does_not_import_fails_rather_than_skips`, whose ImportError names the checkout's path and the import's own error). The fixture is rewritten
  only by hand, with `PYTHONPATH=. python3 tests/test_timing_vs_reference.py --regenerate`,
  which refuses a reference checkout with uncommitted changes under `swtiming` unless
  `--allow-dirty` is given, and a fixture may record as uncommitted only files the module does not load (`_UNLOADED_DIRTY`), after its difference has been read. Three traps: the two models
  name their setup and hold legs by OPPOSITE conventions (the reference's `setup_mp` is this
  project's `PM_setup_ho`), while the contention and keeper legs share their names (`nc_mp` is
  `MP_contention`); each reference leg carries its own corner in its default arguments rather
  than a global one; and where the reference HARDCODES a worst corner by omitting a term, this
  project shows the term and lets the search find it, so comparing at the nominal invents a
  divergence.
- `test_timing_timeline.py` — per-leg timelines (also the linear ramp's rail clamp): every leg's whole view closes on its margin, its two chains end to end from one instant to one instant, each term's spans lasting its value on the first and its negative on the second, every leg with margins of both signs, over every input set, the proposed sources, every P→P placement, handover UIs 0/1/2, late turn-ons and releases, a slow keeper and a negative setup time (`test_a_whole_legs_chains_close_on_its_margin`), and at both columns' worst corners of every leg for a SWI3S PHY2, SWI3S PHY2 EDE or SoundWire Manager with each offered Peripheral, at handover UIs 0/1/2 and a P→P placement each (`test_a_whole_legs_chains_close_on_both_columns_of_each_pairing`, the EDE Manager's on the platform scope); each chain span is measured at a pin the view draws, each leg drawing its own pins with the pin it is checked at last, a contention leg's the releaser's, a gathered term's detections each at its own peripheral or on keeper_Per on its own edge, M→P drawn at the Peripheral alone, the handover variants too, PP_contention drawn at A alone, its two detections both measured there, and a handover's UIs counted at the launcher's pin, or on MP_hold_ho and PM_contention on the Peripheral's edges and on PP_contention on A's (`test_a_whole_legs_spans_are_measured_at_the_pins_it_draws`); every leg has a whole view, and a negative setup or hold time or turn-on is named as running against its way (`test_every_leg_has_a_whole_view_and_a_term_of_the_wrong_sign_runs_back`); every span of a whole view but the margin is one printed term, labelled with its symbol and lasting its value, every term on exactly one span (a gathered term on its detections), over every input set and both columns' worst corners of the EDE Manager's pairings at Worst Per Inequality, All near the Manager and All at the far end, with no exemption, so no flight is a chain span (`test_every_span_of_a_whole_view_is_one_printed_term`); keeper_Per's whole view is drawn at the Peripheral alone, every chain end on a ramp there or a mark, the keeper's crossing and response on the Peripheral's data a flight before the Manager's with the keeper's threshold read on it, the margin ending at the Peripheral's release, its two detections each on its own clock edge, and its note saying so and that the keeper acts at the Manager a flight later, with no flight only where it is drawn (`test_keeper_per_is_drawn_whole_at_the_peripheral_alone`); PM_contention's whole view is drawn at the Peripheral alone with no flight, every chain end on a Peripheral ramp or a mark, its note in place of the leg's, the flight's sentences left out with no flight, and at the Manager's pin the release arrives margin − 2·(t_PD − t_PD,mis) before the Manager's turn-on (`test_pm_contention_is_drawn_whole_at_the_peripheral_alone`); PP_contention's whole view is drawn at A alone with no flight, every chain end on a ramp at A or a mark, its note in place of the leg's, naming where the handover UIs are counted where there are UIs and a flight, the flight's sentences left out with no flight, and at B's pin the release arrives margin − 2·(t_PD − t_PD,mis,AB) before B's turn-on (`test_pp_contention_is_drawn_whole_at_peripheral_a_alone`); a contention leg's margin runs from the release to the acquirer's 20 % point at the releaser's pin, reached the trace mismatch sooner than a t_PD after the acquirer's own, the mismatch a span back from a mark one t_PD on, P→M and P→P with the acquirer a t_PD from the releaser and the note saying the flights net to zero where there is a flight and no note where there is none, and P→P with no flight between them under All near the Manager and All at the far end (`test_a_contention_leg_is_drawn_at_the_releasers_pin`); every term of every leg has one span
  as long as its value and the margin span is the margin, over specs, shapes, slews, handover
  UIs, placements and launch modes; every crossing and detection lies on its ramp at its
  threshold and every anchor and clock reference at its ramp's 20 % point; each threshold is
  the receiver's level plus the ground offset, P→M setup's two offsets opposite; the crossing
  corners reproduce the envelope's coefficients; each term names the ramps it is drawn with, and an end on a ramp is on one of them,
  and a launch is drawn at its launcher's pin, from its clock reference to its data's anchor;
  a flight mismatch is the clock's and the data's flights from the launch, on M→P and on P→M
  (where the data's flight back is t_PD plus the mismatch on setup and less it on hold), a
  window both signals at the receiver beside the margin; a P→P trace mismatch, t_PD,mis,AB, runs on B's
  data from where the clock's flight puts A's data to A's data's 20 % point at B, later on
  setup and earlier on hold, under every placement
  (`test_a_pp_trace_mismatch_moves_as_data_at_b_off_the_clocks_flight`); one device has one supply in a leg; at every pin
  the leg places a clock edge at, the clock has each edge from the leg's first to its last, one
  UI apart and alternating, every pin the same edges with one polarity and t_RF each, the same
  flight apart (`test_the_clock_has_each_of_its_edges_one_ui_apart_at_each_pin`); a clock edge
  Peripherals A and B both detect has one t_RF at both, the calculator's edge factor, and
  detections of two edges take their corners' own; a handover's launching edge is of the
  polarity its count gives, and on P→P hold A's clock ramp and threshold are that polarity's
  early corner, V_IH rising and V_IL falling; every leg has a timeline, over EDE on either side, handover UIs 0/1/2, SoundWire on either side and both shapes; a leg that does not apply (a forced keeper's keeper_Man) is refused with a ValueError naming the reason (`test_a_leg_that_does_not_apply_has_no_timeline`); a release is at its ramp's off_ns and an EDE Delay starts at its ramp's 80 % point, where the drawn ramp reaches V_OH / V_OL on either shape; the to-V_OH span of an EDE release, on a contention or a keeper leg, is as long as its term, the closed-form crossing on an exponential ramp at 0.10 / 0.90 and asymmetric pairs, on the polarity the term is priced at, which its symbol names (`,rise` / `,fall`) where the two polarities' crossings differ; a t_ZD launch leaves high-Z at the launcher's pin and a t_DD launch does not; past a release the wire holds the level the driver left (`test_the_wire_past_a_release_holds_the_level_the_driver_left`); on a setup or hold leg the data the receiver crosses on leaves high-Z at the far end too where the launch is a turn-on (`test_a_turn_ons_far_end_is_undriven_until_its_drive_arrives`); a contention leg is drawn at the releaser's pin, at the closing polarity it reports; MP_contention's two flights are drawn, the second from the acquirer's 20 % point to the Manager, and P→M / P→P contention have no flight term, the acquirer a t_PD from the releaser; a keeper's response starts at the data's crossing of the keeper's threshold at the Manager, V_IH,max / V_IL,min on a SWI3S Manager and V_TH_Keeper,max / V_TL_Keeper,min on a SoundWire one; every setup and hold leg is drawn at the
  sampling, launching and data polarities of the case it reports, P→M hold's data from its Sigma_cross,PM,hold case; a P→P data leg's clock ramps take the slew factors its gathered clock symbol names (`test_the_pp_clock_ramps_are_drawn_at_the_slew_factors_the_symbols_name`).
  A missing event or ramp key raises KeyError naming the leg and the key; the mismatch/window test asserts t_PD,mis on
  every MP setup/hold leg and a window on every setup/hold leg. On an edge of zero t_RF (an ideal step) every such event lies at the step, the ramp at its first rail before it and its far rail from it. A conventional contention releaser's last bit is held at the other level to the acquirer's first edge (high where that edge falls, as on a SoundWire side whose V_OH + V_OL is not 1). `LegTimeline.event` and `.ramp` raise a KeyError naming the leg and the key for a key the timeline does not hold.
- `test_timing_diagram.py` — the term diagram: a click on a term opens the pane and draws only
  that term from each column, and clearing its highlight clears it; a launch shows its
  launcher's clock and data and a crossing only its crossing ramp; a clock row holds each edge
  the clock makes at its pin within the panel's window, so a launch whose window reaches the
  next edge draws the clock falling there
  (`test_a_clock_row_draws_each_edge_its_pin_makes_in_the_window`); a ramp named for its
  edge (`<dev>_t_RF,DATA,rise` / `,fall`) is drawn from its lane's row with the data ramp of
  that polarity; a repeated term
  gets a panel each and a SoundWire launch and its anchor correction share one; a flight
  mismatch on M→P and P→M is the two flights with no signal rows, and a row is named Clk or Data @ its pin;
  a column without the term says so; the ⤢ puts the columns side by side, and a choice draws
  either column alone or both, maximized and beside the inequalities alike; a wide column's labels are the level labels' size of the diagram's font in their weight, a
  narrow one's smaller, and a pen's width scales with the line height; every term of
  every leg paints at five input sets (`test_every_term_of_every_leg_paints`, one case per input set and part, §1.1), and, with a SoundWire Manager and an EDE Peripheral, a click on every term of every leg draws the term in each column holding it and says 'not in this column' in each that does not (`test_a_click_on_every_term_of_every_leg_draws_a_panel`); that test also asserts that each spec selector took its value, and that Man_t_EDE and Per_t_EDE appear exactly where the pairing has them. The same panels for the default pairing and EDE on both sides are checked at the calculator in `test_timing_view_columns.py`. A compute error closes the diagram and clears the highlight of the term it drew (`test_a_compute_error_clears_the_drawn_term_with_its_highlight`). Also pinned: a recompute with no term
  drawn builds no timeline, a click in another inequality redraws there, a contention or
  keeper term is drawn in every column, a high-Z stretch is dotted, and a short margin is red and named margin, as a margin with room is, on contention and keeper legs too, a percentage reads to a tenth, the rail label
  sits away from the resting edge, chained spans sit on separate dimension lines, labels are
  subscripted, and a shown diagram follows an input change. A chained panel's heading total equals the spans' unsigned lengths combined with the operators shown, and is negative (U+2212) where the span against the lead is longer; the click-on-every-term test clicks each term of every equation row, a column's own row where the columns differ, and draws it in each column that holds it. A chained heading with a zero lead span takes its direction from the first non-zero span (`test_a_heading_with_a_zero_lead_span_reads_along_the_first_non_zero_span`), and a margin guide's value uses the true minus and no sign at zero (`test_a_margin_guide_value_uses_the_true_minus_and_no_sign_at_zero`). Maximized, the column buttons draw either column or both side by side, and the choice is kept through a restore, where the chosen column is drawn stacked, and a second maximize (`test_maximized_the_diagram_draws_either_column_or_both`). Beside the inequalities the buttons show, Both by default stacking the two columns; either column alone takes the pane's whole width and leaves the other out of the drawing, the footnote and an SVG export; a term drawn follows the choice; the choice is kept in QSettings for a new page, and a kept value the picker does not offer opens on Both (`test_beside_the_inequalities_the_picker_draws_either_column_or_both_and_is_kept`). With an EDE pairing the title sits beside the column choice at 1800 px and below it at the full width at 1100 px, on one line either way (`test_the_title_goes_below_the_column_choice_where_beside_it_it_would_wrap`).
- `test_timing_view_settings.py` — the Example column's Manager launch rows (Man_t_DD/ZD/DZ) keep edited values across an
  F_CLK change, a to_dict/set_from_dict round trip and Load Example Settings, analog and 4x; an off-grid clocked value that is
  restored is snapped and reported; a saved selector choice that is not a string is reported, not passed to Qt, a spec selector keeps what it held, a ramp model takes linear, and the file's other keys are still applied; a file that names a pair and leaves out F_CLK, the ramp models and the rows loads that pair's defaults under the values it holds; the Specification column keeps the pair's tables on a restore and a saved number that differs from them is reported; a launch-mode change reseeds. The view-level F_max: a clocked F_max is where the
  shown margin reaches zero, at a placement step it passes just below the rate and fails just above it, and a hold failing at the target reads its
  first failure. Each column's binding F_max, every leg at its own worst corner, and the inequality setting it show beside the
  Timing Inequalities title, red below the target and empty while a recompute runs, and in the summary after the margin table:
  MP_hold at 12.167 MHz on the 4x Example column (`test_each_columns_binding_fmax_shows_beside_the_title_and_in_the_summary`). A clocked launch box capped at 10000 ns at a very low F_CLK returns to its placement when the rate
  returns (`test_a_launch_row_keeps_its_ui_fraction_through_a_very_low_rate`). Save Example Settings then Load Example Settings at the same rate gives back every clocked launch box, past 10000 ns at 0.01 and 0.03 MHz under 2x and 4x, with no note, the page's own rate the control (`test_save_then_load_example_keeps_a_placement_past_10000_ns`). A row's commit checks and `committed_dict` read one rule, `_committed_row`: a stand-in result shows in the dict without a box changing and in the boxes after the commit (`test_a_row_check_and_the_committed_dict_apply_one_commit_rule`). A saved `::ui` placement off the launch mode's grid (0.3 and 0.6 under 4x, 0.3 under 2x) is read as the nearest grid point, which its box shows, and reported as moved onto the grid; one on the grid, the least above zero and the greatest below `U_MAX` are read as they are, with no note (`test_a_saved_placement_off_the_grid_is_read_as_the_grid_point_it_shows_and_reported`). `U_MAX` is 10000 ns in UIs at the F_CLK box's own maximum (`test_the_most_a_saved_placement_reads_is_launch_max_at_the_rate_boxs_top`). The settings and an Example file the
  page writes name no printed symbol, and load into a new page with no warning, the same summary, and the short symbols
  (`test_saved_settings_and_example_files_load_as_before_and_show_the_short_symbols`). Focus leaving an unedited launch row changes
  neither the rows nor MP_hold and runs no recompute (`test_focus_leaving_an_unedited_launch_row_changes_nothing`), and an
  edit of one launch row keeps the other rows' placement across a rate round trip
  (`test_an_edit_of_one_launch_row_keeps_the_others_rate_placement`). Load Example Settings refuses a JSON list with a
  message naming the expected mapping and leaves the margins unchanged, reads a file with a byte-order mark and a plain YAML mapping (`test_load_example_reads_a_plain_yaml_mapping`), and refuses a YAML alias and a file over 1 MiB (`test_load_example_refuses_yaml_that_expands_or_is_oversized`). A rate step that raises a clocked launch row to its floor is undone by the step back to the earlier rate (`test_a_rate_step_that_raises_a_launch_row_to_its_floor_is_undone_by_the_step_back`). An
  F_max typed at the rate box's 3-decimal precision leaves a margin within 0.005 ns of zero. A typed number recomputes on its
  commit only: digits typed into an Example cell or the rate box, with a pause, start no recompute, Enter starts one, and Enter
  again, a value typed back to the one last read and an uncommitted arrow-key step start none, while focus leaving the box after
  an edit starts one (`test_typing_into_a_cell_recomputes_only_when_the_edit_is_committed`); every selector, both checkboxes,
  Reset, Load Example Settings and a settings restore start exactly one, leaving nothing for a read
  (`test_each_discrete_control_recomputes_once_at_once`); each Peripheral Placement token
  round-trips through the settings under its label, with no import warning, into both columns
  (`test_every_placement_token_round_trips_through_the_settings`); a value set from code starts none and the next `flush_recompute`
  (and so `summary_text`) recomputes it once and shows its margins; and a value set while the view was closed is recomputed
  when it is shown.
- `test_timing_fmax_rate.py` — F_max on legs whose terms scale with the UI. A clocked Manager
  t_DD / t_ZD sits at a fixed fraction of the UI, so the MP setup legs' F_max, evaluated at
  that rate with the placement held, gives a zero margin; under 2x it agrees with
  `launch_mode_max_fclk_MHz`. With the Timing Calculator's floors (`CalcInputs.Man_t_DD_floor_ns` and its siblings) each clocked row is re-placed at every rate, raised to a further grid point where its fraction falls below its tabulated minimum. F_max is the first failure as the rate rises: each leg passes just below its F_max and fails just above it, with a zero margin there unless a placement step takes it through zero, and a leg that fails, passes again and fails again across placement steps names its later passing windows in its F_max note (4x MP_hold on the Example column at 12.288 MHz, with one handover UI allocated, is the binding rate and passes again at a higher one; that note, the example `_fmax_from_windows` quotes, is pinned in `test_timing_view_settings.py`, with the launch hint naming that rate and MP_hold's row, its clocked Man_t_DD at a fraction of the UI, showing it with the note as its tooltip). This is checked by hand in `test_timing_fmax_rate.py` and through the view's own recompute in `test_timing_view_settings.py`. `test_timing_fmax_rate.py` pins the note's forms on synthetic windows: up to three later windows each named, more counted and spanned, an open last window reading "MHz up" in the span, and the "passes in N windows" form after an F_max of 0.0. Every test in the file solves without the toggle ceiling, through the `no_toggle_ceiling` fixture of `tests/conftest.py` (which `test_timing_cross_spec.py` also requests where it needs the solver's own answer); a test of the F_max solver requests it, or the window clips at the ceiling. It also covers the zero rate bound of a failing rate-growing leg and the rate independence of EDE keeper legs. An EDE release (referenced to the closing edge, on either side,
  its launch scaling with the UI under a clocked Manager launch) and a clocked Manager t_DZ /
  t_ZD enter the contention legs' F_max, so a zero-UI EDE deficit of a Peripheral release is closed by a slower clock and reads the
  first failure below the target (`test_a_zero_ui_ede_deficit_is_closed_by_a_slower_clock`); only a
  leg that also fails at every lower rate reads 0.0, with a note naming the rate from which it passes. Also pins that the MP_setup / MP_hold Man_t_DD terms, under a clocked launch, carry the
  snapped value and the grid note, and that a SoundWire Peripheral's min corner starts its ramp
  at SoundWire's own low-impedance instant at every data slew. Hold, handover-hold and keeper legs with a UI-scaled part (a clocked
  Man_t_DD / t_ZD / t_DZ, N_HO·UI, a conventional release's closing UI) report the rate where
  the margin reaches zero, just above it the leg fails, just below it passes; 4x MP_hold
  agrees with `launch_mode_max_fclk_MHz`. `F_max_binding_MHz` reads every bounding leg: at
  0.999 of it every bounding leg passes (cases bound by PM_contention under a peripheral EDE
  release, MP_hold under 4x, and keeper_Man), and a leg failing where its margin grows with
  the rate pins it to 0.0. A clocked Manager row whose nearest grid point is below its floor is placed at the lowest grid point at or above
  the floor at the target rate as well, with a 'raised to' note, and the target lies inside its passing rates
  (`test_a_clocked_row_below_its_floor_is_placed_at_the_target_as_at_every_rate`, t_DD, t_ZD and t_DZ). The floored
  parametrisation holds every setup, contention and keeper leg in both modes
  (`test_the_floored_cases_hold_every_rate_bounded_leg_in_both_modes`). The 2x setup and 4x hold hints give a zero margin at
  their own rate. A leg failing where its margin grows with the rate binds at zero, clocked and EDE releases
  (`test_a_leg_failing_where_its_margin_grows_with_the_rate_binds_at_zero`). The window helpers are pinned directly: the
  note names up to three later windows and counts more; a piece with B = 0 passes by its slope's sign; a zero-UI margin
  passes by its sign; a floored leg failing at about 3.6 GHz or 9 GHz reports that rate under the 10 GHz search cap (`_FLOORED_FMAX_CAP_MHZ`); and a floored leg passing at the cap, whether its first failure lies above it or its floor exceeds its deficit, reads F_max = inf (`test_a_floored_leg_passing_up_to_the_search_cap_reads_inf`). A floored leg passes at every rate below its F_max, checked at both ends of each span between the floored rows' placement steps, where the margin is A·UI + B (`test_a_floored_clocked_fmax_is_the_first_rate_the_re_placed_leg_fails`).
- `test_visualizer_engine.py` — **the authoritative Bus-Visualizer parity test.** Bus-Visualizer
  mode is driven by the *Visualizer engine* (`swi3s_studio/swviz/`, via
  `model/viz_engine.py`). For all **96** example configs this builds the merged `BusModel`
  through that engine and asserts the serialized model equals the Visualizer's golden JSON
  (`tests/visualizer/golden_json/`) — **bits + bus_clashes + device_clashes + read_overlaps +
  warnings**. This is the Visualizer's own testsuite, ported, and is the source of truth for
  placement/clash/validation parity.
  A build masks EnableCh_REG to 16 bits for placement only: the caller's value is restored and the width error is reported on every build (and the placed channels are asserted); a build leaves every register, setting and port enable as given; a port on device 11 is drawn and not reported unplaced; the PHY3 slot-layout error starts below the columns the slots need; a TX-controlled port expects its TxP bit in every channel sample; a wide DRQ past the row end is reported only for a drawn port. The PHY3 slot-layout error starts one column below the literal column count each of five explicit configurations needs (`test_the_phy3_slot_layout_error_starts_below_the_columns_the_slots_need`).
  A wide DRQ past the row end is reported only for a port the build draws: one not drawn,
  or on a device number the build places nowhere, gives no DRQ truncation
  (`test_a_wide_drq_past_the_row_end_is_reported_only_for_a_drawn_port`).
- `test_visualizer_placement.py` — a fast first-line placement check: for all 90 configs it
  solo-places each data port through `grid_from_config` and asserts `(dp,row,col,slot)` matches the
  Visualizer's per-DP golden (excluding the reserved CDS column). Separately, the swviz engine
  alone (no C++ core, no golden) places a Source port's TailWidth_REG 1..3 Tail cells per data
  row, with and without a guard (`test_a_source_port_places_its_tail_width_of_tail_cells_per_row`).
- `test_grid_cross_engine.py` — asserts the two LIVE placement engines agree DIRECTLY:
  each solo data port placed through both the C++ core and the swviz authoring engine
  yields the same DP-owned cells. Runs the demo AND the **whole example corpus** (all
  flow modes) on DATA + TX_PRESENT — the sweep that catches a placement rule landing in
  one engine but not the other. Every enabled demo port as a solo Sink at BitWidth_REG 1 and 2, in every flow mode,
  gets the same DATA and TX_PRESENT cells from both engines on each configuration swviz does
  not flag, each wide bit on its sample UI alone (`test_sink_wide_bit_follows_swviz`). A Sink port with every second interval skipped and its DRQ in the
  interval's last UI gets the same DATA, TX_PRESENT and DRQ cells from both engines, the DRQ
  in the transported intervals only
  (`test_a_drq_in_the_last_ui_of_an_interval_follows_that_intervals_skip`). In the spec's "PCM & PDM Streams with
  PHY Tail Bits" figure the swviz engine suppresses the Manager's DP8 Tail under its 2-UI
  Sync0 and places the Row 3 Tails (`test_a_managers_tail_into_its_own_two_ui_sync0_is_suppressed`),
  and the core lays the figure out as swviz does, Sync0 in its S0Width columns with no Tail
  in them (`test_the_core_places_the_figures_cells_as_the_swviz_engine_does`); at S0Width 1
  both engines place that Tail in Column 18 (`test_a_one_ui_sync0_leaves_the_managers_tail_before_it`). Plus
  a per-FlowMode spec check that TX_PRESENT is placed iff flow-controlled, in both engines
  (catches a bug identical in both, which equivalence can't). (The two are otherwise
  pinned only transitively via the shared goldens above.)
- `test_visualizer_roundtrip.py` — whole-corpus CSV round-trip: every example config,
  loaded → re-saved via `CSVHandler` → reloaded, must build a byte-identical model, with the same description, the same Interface scalars and per-source lists, the same data port and Flow Control Port registers (the port mode, scrambler and CDS drive type included) and each data port's drawing fields; a second test checks every
  example is well-formed CSV.
- `test_authoring_render_golden.py` — characterization golden over all 96 example configs:
  pins `viz_engine.render_payload`'s issue list + clash cells + grid dims (the part the
  placement/model goldens don't cover), so a future placement-engine change can't silently
  shift the authoring warnings.
- `test_txp_pairing.py` — TxPresent pairing in the Visualizer engine: a Tx Controlled source
  and sink at the same slots have no TxP mismatch at BitWidth_REG 0, 1 and 2
  (`test_a_paired_tx_controlled_port_has_no_txp_mismatch`), and a source with no sink is
  reported once per TxPresent bit, on its last UI
  (`test_an_unpaired_wide_txp_is_reported_once_per_bit_on_its_last_ui`).
- `test_drq_clash.py` — the DRQ clash verdict, hand-built because **no vendored golden carries
  a DRQ collision**. A DRQ's direction is the inverse of its parent port's, so the engine's
  clash branch reads the bit's own direction, not `PortDirection_REG`. Two Sink ports
  driving one DRQ column must be a bus clash; two Source ports sampling it must be a read
  overlap. A DRQ in the last UI of an interval follows that interval's skip
  (`test_a_drq_in_the_last_ui_of_an_interval_follows_that_intervals_skip`).
- `test_grid_slots.py` — pins the shared `GridSlot` enum (model/grid_slots.py) to the C++
  `SLOT_NAMES` ordinals, so a C++ slot-enum reorder fails a test instead of mis-colouring
  the grid, and pins `viz_engine._SLOT_TO_GRID`: every swviz `SlotType` that can appear as a placed data or system cell maps to a `GridSlot`, and the non-cell kinds (EMPTY, CLASH) and CDS are absent (`test_slot_to_grid_covers_placement_slot_types`), and that each mapped kind lands on the GridSlot of its own name (the shared 1-6 are the C++ ordinals, S0/S1/HANDOVER are 7-9).

**The rest, by area** (each file's docstring has the detail)

*Decode and PHYs*
- `test_phy1_demo.py`, `test_phy3_demo.py` — the PHY1 (slow FBCSE, ports repositioned
  mid-capture) and PHY3 (DLV, recovered clock) demos round-trip. The Raw view's recovered
  clock draws one cycle per column, each row's period over its columns, falling half a cycle
  after it rises; on the PHY3 demo, cold start and join, the falling edge lies within 1.5
  samples of the decoder's sample point on every UI of the rows it probes, within half a
  sample on Column 0, a bound of these captures and not of the drawing
  (`test_the_drawn_dlv_clock_falls_near_the_decoders_sample_point_on_the_demo`).
- `test_phy_invariants.py` — what must hold for EVERY audio-mode PHY.
- `test_dlv_partial.py` — a mid-stream DLV capture with no bring-up is recognised, loaded at
  the true rate and its column count blind-detected: the width the capture starts at (a
  Safe-Lock-4 start is 4, though a decode forced to 16 is clean after the commit), so every
  command is read and the decode follows the commit; an operational-only slice is 16; a pair sampled too slowly for one sample per DLV UI is not decoded as DLV and is
  reported; a DLV TX-map region ends at the last recovered Row Sync Point. The DLV CDS column and the fewest samples per UI are the core's (`swi3score.dlv_cds_column`, `swi3score.dlv_min_ui_samples`) (`test_dlv_detect_repeats_the_cores_dlv_constants`); a tie between widths goes to the narrowest (`test_a_tie_between_widths_goes_to_the_narrowest`); edge counts differing past 0.5 % of the larger are not a pair (`test_a_pair_whose_edge_counts_differ_past_the_tolerance_is_not_a_pair`); edges that sit on another sample past 0.5 % are not a pair (`test_a_pair_whose_edges_differ_in_place_past_the_tolerance_is_not_a_pair`); the blind detection is not written into the source descriptor. Detection needs both min_valid CRC-valid commands and the valid ratio (`test_a_pick_needs_two_valid_commands`). A caller's forced column count wins over the detected one, which then seeds nothing (`test_a_callers_forced_count_wins_over_the_detected_one`). A Force Column Count pin on the first section, whole-capture or by region, decodes the row syncs and CRC-valid commands the same forced count does, with no column-count guess, and frames at the pick again once removed (`test_a_pinned_count_frames_as_the_forced_count_does`); a pin at the detected count changes nothing (`test_a_pin_at_the_detected_count_changes_nothing`). The DLV row rate has one definition, shared by the detector and the ingest (`test_the_dlv_row_rate_has_one_definition`).
- `test_flow_control_demo.py` — the four-mode flow-control demo round-trips bit-exact, a wide DRQ bit and one cut short by the row edge are read on their last UI, the mid-phase SPM framing lock, and FCP_ScramblerEn: 0x0E bit 3 decodes into the config, a config CSV keeps its reset value (1) and checks no handshake of a DRQ port, whose FCP descrambling it does not know (`test_a_config_csv_leaves_fcp_scrambler_en_unknown_and_its_handshakes_unchecked`), and the `fcp_scrambled` demo's DRQ bits descramble with a per-port LFSR that persists across intervals and SSPAs. Each flow-controlled sample carries the position of the DRQ that permitted it; the exact unset set is the first sample of device 2 channels 7 and 8, and none on the ASYNC port (`test_flow_drq_sample_annotated_on_samples`).
- `test_payload_skipping.py`, `test_demo_skipping.py` — Section 14.1.10 interval skipping
  through the decode (44.1 kHz on 48 kHz intervals). An SSP part-way through a skip pattern
  is flagged on its command, also where the commit rebuilds the ports
  (`test_a_commit_that_rebuilds_the_ports_part_way_through_the_skip_pattern_is_reported`);
  a single-ranked SkippingDenominator write reaches a running port whose own config is
  unchanged, which skips by the new ratio from that interval
  (`test_an_immediate_skipping_denominator_write_reaches_a_running_port`,
  `make_immediate_skipping_denominator_levels`); every demo decodes with no unexpected SSP.
- `test_sspa_demo.py`, `test_sspa_ssp_lock.py`, `test_ssp.py` — periodic SSPAs (every audio region holds an SSPA, compared with the audio regions), the SSPA-derived SSP lock applied backwards for partial captures (every 512-sample window of each half checked: the decoder is locked by sample 160, so a window from there is clean, and the first half is checked from sample 192), and the manual SSP row; a rejected-Row_Delay SSPA is not drawn as an SSP on the timeline. The GUI's set/step/clear SSP controls are exercised from a mid-capture cursor row (>= 3), not the capture start. Steps pressed while a re-decode runs each count: they step from the row the latest request sets.
- `test_config_csv.py` — a decode-driving config CSV: the data-port config it supplies is
  applied from row 0, persisted in the workspace `source` and reloaded, and threaded through
  Open Capture and Decode ▸ Import Visualizer CSV. A CSV that does not read (OSError,
  ValueError) raises no width prompt and goes on to the Session import, which refuses it;
  any other error is not caught by the width check
  (`test_imposing_a_csv_that_does_not_read_goes_to_the_session_import`).
- `test_csv_handler_missing_fields.py` — a Visualizer CSV the app saved loads with no
  missing fields. Each per-source CDS row (guard enable, guard polarity, tail width, drive
  type, end drive early), dropped alone or all together, is reported missing by its
  per-source name, and its legacy scalar row, where it has one, stands in for it.
- `test_partial_capture_csv.py` — join-late captures whose geometry comes from a CSV. A
  capture cut 3, 7 or 11 UIs into a row of the 16-column demo and opened with the CSV decodes
  all four streams as the capture cut at that row's start does
  (`test_a_cut_part_way_into_a_row_decodes_the_audio_of_the_cut_at_its_start`). A PHY2 cut
  at 61, 1000 and 3500 rows (0, 5 and 9 UIs into the row) and a PHY3 cut at 976, 8000, 48007
  and 56009 transitions, locked to their SSPA, decode every port, the skipping DP0 included,
  as a run of the full capture's samples from each stream's first; the scrambled DP1 and DP3
  keep the 1 and 9 samples recovered while their descramblers settle, counted in a `settling`
  guess and named in an import warning
  (`test_a_cut_is_the_full_captures_audio_from_its_first_sample`,
  `test_a_phy3_cut_is_the_full_captures_audio_from_its_first_sample`). A PHY3 cut's Row Sync
  Points are the full decode's from the cut, and every full-capture sample from its first Row
  Sync to a stream's first settled one is a descrambler-settling sample the decoder keeps,
  counts and the import warning names: at 0 to 24000 rows into the 16-column region and 0.25 to 15.6
  UIs into the row (`test_a_phy3_cut_anywhere_in_a_row_is_the_full_decode_from_the_cut`),
  with the analyzer's clock 3% off nominal, sample starts within 2 samples
  (`test_a_phy3_cut_off_nominal_rate_is_the_full_decode_from_the_cut`), and in a cut whose
  Link stops and is brought up again by a Cold Start, which is detected as a DLV pair up to
  the stop, phased by its own SSPA, and decodes after the restart as the demo alone does
  (`test_a_phy3_cut_then_a_restart_decodes_both_link_sessions`).
- `test_forced_columns.py` — region-scoped forced column counts, and the stale Safe-Lock seed. A config CSV import frames a capture whose first rows hold no CRC-valid command at the CSV's width, keeps the frames of one whose commands frame it at another count and names both counts in a `csv-geometry` guess (`test_a_capture_framed_at_another_count_keeps_its_frames_and_names_both`), which a decode with `decode_audio` off does not record (`test_csv_geometry_is_recorded_only_by_a_decode_of_the_ports`), draws the grid of the section at its width at the CSV's columns, keeps every command at that width decodable, and keeps the Safe-Lock seed, while a cold start without a CSV still seeds it and a DLV decode forces its own recovered width. Force Column Count pins only the cursor's region, reports the pin back, removes it at 0, rejects a width outside 2..32, and is a no-op when repinned to the same width; Clear Forced Column Sections restores the wire geometry. A pin survives a workspace round trip, applies to an imported CSV region, labels its timeline band '(forced)' with an outline confined to the pinned region, and is reached through the Analyzer menu action. A column count the caller forces (`Session(forced_column_count=N)`, `api.decode_capture`) outranks the Safe-Lock seed and a config CSV, as in `api.decode` (`test_a_callers_forced_count_outranks_the_safe_lock_seed_and_a_config_csv`).
- `test_decode_memory_watchdog.py` — a decode stopped when free memory falls below the floor
  (early, with a message saying what to do), the audio copy sized before it is made, a
  stopped re-decode keeping the previous decode, and no watchdog when memory is unreadable.
- `test_region_csv_import.py` — a config CSV imported into one region of the 2 → 8 → 16 column
  demo changes that region's ports and nothing else (other regions, every command), draws
  its grid and Register Map from the CSV under any what-if, reopens from the source and the
  workspace (relative, and Locate-able), reaches a first region with no config on the wire,
  and is the route the window takes for a multi-region capture. Updating the capture items (a mode or Link switch) leaves Remove … from This Region off until the cursor's region has an imported CSV (`test_remove_region_csv_waits_for_a_region_csv_after_every_capture_update`). A region's CSV is read again by every re-decode: an edit of the first file is decoded as it now is when another region's is imposed, with one note naming it (`test_a_regions_csv_is_read_again_by_every_redecode_and_an_edit_noted_once`).
- `test_spacing_row_boundary.py`, `test_transport_slot_budget.py` — channel-group spacing
  does not cross a row; every interval carries channels x samples x bits slots.
- `test_devices.py` — hub-depth response delay and per-device names / register maps / depths; a hub depth outside 0..MAX_HUB_DEPTH is clamped to it and reported, naming the device and the value. A saved workspace reads only hub depths in 0..5 for devices 0..11 and reports how many it dropped, with the two rules ('3 hub depths not read: the device is not 0..11 or the value is not 0..5').
- `test_dp_number.py` — the per-slot logical data-port number through model, CSV and core.
- `test_errors.py` — per-command error classification, and the running-port write message in its three forms (a de-duplicated SkippingNumerator, the fallback text, below DP_BASE, a two-port list), and the device-mask cardinality by phase, CalibratePhy included. A running-port write covering several control registers names all of them (the multi-register `one of ...` message), and a write to a read-only register is a programming error (`read_only_write_error` gives 'Programming error: write to a read-only register'). A command with `header_valid` false is labelled 'header unreadable', not an empty device mask. The device mask counts devices 0..11 (0x800 is device 11, 0xFFF is twelve, 0x1000 is none) (`test_the_device_mask_counts_every_device_from_0_to_11`).
- `test_port_status.py` — peripheral-reported status registers and error counters: a calibration request is a lifecycle event, COUNT_ counters decode, the highest counter value is kept, and the label folds state beyond 4 fields.

*Ingest and export*
- `test_analog_import.py` — `.wfm` and analog-CSV import, sub-capture locate, `.sal` export
  and the progress hook, all on synthetic files. `capture_from_analog` takes time, clock and data arrays of one length and refuses any other combination. An analog CSV with a byte-order mark reads as one without (marked `platform`), a first line over the line limit is not an analog CSV, and a preamble cell over the csv field limit is no header row. A given threshold pair that is not two finite numbers with high at least low is refused by field name (`test_a_threshold_pair_that_is_not_two_finite_numbers_high_over_low_is_refused`); a pair no sample reaches is reported (`test_a_threshold_pair_that_no_sample_reaches_is_reported`); a flat channel is not reported as never crossing (`test_a_flat_channel_is_not_reported_as_never_crossing`); a channel holding only noise (a swing under 1 microvolt) is flat and takes the fallback thresholds, not its own band (`test_a_channel_that_holds_only_noise_is_flat_not_thresholded_on_its_own_band`). The `Sample Interval` of its fixtures equals the TIME spacing. A repeated header name is numbered ('CH1 (2)') and a blank one reads 'Column N', with two import notes and channel_names in agreement (`test_duplicate_and_blank_header_names_keep_every_column_under_unique_names`); a header of unique names makes no header note (`test_a_header_of_unique_names_makes_no_header_note`); `from_analog_csv` selects a repeated name by position (`test_from_analog_csv_selects_a_repeated_name_by_position`); a threshold pair with high equal to low is accepted (`test_a_threshold_pair_with_high_equal_to_low_is_accepted`). The csv-field-limit test sets and restores `csv.field_size_limit` itself, and its over-long first-line case is a numeric analog row. A CSV with no header names the file in its error. A .wfm pair that does not share a record length, sample rate and start time is refused by `read_wfm_pair`, which every caller uses (`test_read_wfm_pair_rejects_a_pair_that_does_not_share_a_time_base`).
- `test_vcd.py` — VCD import: the decode matches the demo, `$timescale` sets the rate, only
  1-bit signals are offered, the auto-clock choice, `$dumpoff`, `$comment` and truncated
  time stamps, several changes at one time stamp, a malformed time stamp, an unterminated
  comment, workspace round trip and the bounded edge counts. The value changes are read by
  the native scanner. A time stamp token that is not UTF-8 is refused by name
  (`test_a_time_stamp_that_is_not_utf8_is_refused_by_name`), and a long bad `$timescale` is
  shown clipped by `untrusted.quoted`
  (`test_a_long_bad_timescale_is_shown_clipped_by_the_one_clip_rule`).
  A dump on one line is read in steps (each read, of the header and of the value changes, at most the step), a token across a read step, an over-long token, a timescale's rate is its reciprocal rounded to a whole hertz (1500 ms gives 1 Hz, 1 fs gives 1e15 Hz) (`test_a_timescale_gives_its_reciprocal_rounded_to_a_whole_hertz`), a timescale whose rate rounds to under 1 Hz (2 s, 3 s, 10 s, 100 s) refused, long and non-ASCII time stamps, the 2**63 time stamp boundary (2**63-1 read, 2**63 and above refused: `test_a_time_stamp_of_2_pow_63_minus_1_is_read`, `test_a_time_stamp_of_2_pow_63_or_more_is_refused`), data-signal same-time collapse. Three changes in one time step keep the edge before it (`test_three_changes_in_one_time_step_keep_the_edge_before_it`); the busier signal takes its initial level with it as the clock, and equal counts keep the clock as given (`test_the_busier_signal_takes_its_initial_level_with_it_as_the_clock`, `test_equal_counts_keep_the_clock_as_given`); a real change whose ident starts with a level digit is not a scalar change (`test_a_real_change_whose_ident_starts_with_a_level_digit_is_not_a_scalar_change`); an ident declared twice keeps its first name (`test_an_ident_declared_twice_keeps_its_first_name`); a signal has the name and bit select without its scope (`test_a_signal_has_the_name_and_bit_select_without_its_scope`); x values after a $dumpoff block are reported again (`test_x_values_after_a_dumpoff_block_are_reported_again`); a bounded count stops after the given number of changes, and the edge budget is checked every so many edges and once more when the scan ends, refusing only when exceeded, by the time of the last edge (`test_a_bounded_count_stops_after_the_given_number_of_changes`, `test_the_edge_budget_is_checked_every_so_many_edges_and_when_the_scan_ends`); a clock signal that is also the data signal is refused by file (`test_a_clock_signal_that_is_also_the_data_signal_is_refused_by_file`). Every fixture is written as UTF-8. A one-bit signal dumped as a binary vector (`b1 !`) is read as that level (`test_a_one_bit_vector_value_change_is_read_as_that_level`), an unknown vector value is reported as x/z (`test_a_one_bit_vector_unknown_value_is_reported_as_x_z`), and a vector or real change of a chosen signal that cannot be read is reported, not dropped (`test_a_vector_or_real_change_of_a_watched_signal_is_reported_not_dropped`). The one-line dump test spies on the read calls: many, each at most `_READ_CHARS`. The bounded-count tests call `transition_counts_until`. A `$timescale` with no `$end` reads a few words and names the missing `$end` (`test_a_timescale_with_no_end_reads_a_few_words_and_names_the_missing_end`); a long unterminated one is refused with a short message (`test_a_long_unterminated_timescale_is_refused_with_a_short_message`), and a long timescale text is cut in the error (`test_a_long_timescale_text_is_cut_in_the_error`). A `$var` with no `$end` holds a bounded declaration (`test_a_var_with_no_end_holds_a_bounded_declaration`), and a bit-select `$var` is still a declaration (`test_a_bit_select_var_is_still_a_declaration`). A dump with no `$enddefinitions` says the header is unterminated (`test_a_dump_with_no_enddefinitions_says_the_header_is_unterminated`), and one with it makes no header note (`test_a_dump_with_its_enddefinitions_makes_no_header_note`). `test_truncated_time_token_survives` asserts its import note. Identifier codes that are not UTF-8 text (two, one, or two differing in such a
  byte) are refused naming their bytes by `read_info`, the probe and the load, and UTF-8
  codes stay two signals (`test_identifier_codes_that_are_not_text_are_refused_naming_them`).
- `test_vcd_reference.py` — the VCD value-change reader, the native scanner, against the
  per-token reader kept in the test as
  the reference: edges, initial levels, rate, import warnings and errors (type, message, budget
  figures) agree for `load_capture` (with and without auto-clock and an edge budget) and
  `transition_counts_until` (every ident, the scalar idents, a change limit) at read steps
  from 1 byte up. The corpus: hand-written cases for scalar, one-bit and wider vectors, reals,
  x/z, `$dumpvars`/`$dumpoff`, comments, value tokens whose ident is a keyword, time stamps
  (leading zeros, backwards, bare, malformed, 2**63 - 1), scopes, odd and long idents,
  whitespace variants, bytes that are not UTF-8, an unterminated header, over-long tokens;
  every cut of several cases; random dumps (some cut, some with bad bytes); and two large
  dumps. The non-ASCII whitespace table matches `str.isspace()`; every non-ASCII space, and
  the characters beside them that are not spaces, separate tokens as the reference reads them
  (`test_every_non_ascii_space_separates_tokens_as_the_reference_reads_it`); an ident holding a
  lone surrogate matches nothing (`test_an_ident_with_a_lone_surrogate_matches_nothing_as_in_the_reference`).
  The native scanner fed a case in two pieces reads it as the reference does wherever the cut
  falls: at every byte of thirteen cases, and around and inside the over-long tokens of four
  (`test_the_native_reader_fed_two_pieces_split_anywhere_reads_as_the_reference`).
- `test_sal_export.py`, `test_raw_export.py` — `.sal`, per-channel `.bin` and digital-CSV
  exports reconstruct the same Capture; a digital-CSV export refuses two edges of one line at one sample, writes no file, and writes the data alone cleanly (`test_csv_export_refuses_two_edges_of_one_line_at_one_sample`). A digital-CSV export writes each time with three decimals past the sample period (`test_exported_times_have_three_decimals_past_the_sample_period`), and reopens at its own rate untyped with only the note that the rate may be a whole multiple of it (`test_a_csv_export_shows_its_precision_and_reopens_at_its_rate_untyped`). An export of a capture whose first edge is past sample 0 (25 lead-ins up to 50 ms at each of 100 MHz, 500 MHz and 1 GHz) reopens untyped at its rate or its edges' coarsest grid, every edge at its sample (`test_a_csv_export_with_an_idle_lead_in_reopens_at_its_rate_or_its_edges_coarsest_grid`). The same-channel .bin export raises ValueError naming the channel. A raw capture export that fails keeps the previous files (`test_a_failed_raw_export_keeps_the_previous_files`).
- `test_sal_large_capture.py` — cost estimation, refuse-before-OOM and the windowed load, and
  that a whole-channel v3 decode allocates the output plus one chunk's decode (tracemalloc), which
  is what the estimate's whole-file transient of 2 assumes, and that a whole load holds one
  line's copy at a time, so it peaks within `est_peak_bytes` (tracemalloc). The capture span comes from the
  block headers alone: no delta decoder runs, and the walk of both channels peaks below half
  of one channel's blob (tracemalloc). A window is priced by
  `saleae_sal.SalWindowModel` (the edges the blocks the window overlaps can hold, at most one
  per delta-run byte and one per sample, × 2, plus one chunk's decode and a fixed reader
  allowance), which is why the window-budget test uses a 400k-edge fixture.
- `test_ingest_rate_inference.py` — a digital CSV or v0 `.bin` stores times, not a rate: the
  rate is the grid every timestamp sits on (`ingest/timebase.py`), so an export at 500 MHz
  reopens at 500 MHz edge for edge, timestamps printed to the ns keep their rate, and the
  probe, the scan and the loader agree. The probe and the loader read the rate from every row: rows half a sample off the first ones read as one guess, 200 MHz, naming the 100 MHz grid (`test_the_probe_and_the_loader_read_the_rate_from_every_row`); one time 0.3 of a sample off a 1 MHz grid reads 1 MHz with the move counted and located (`test_a_csv_with_one_time_off_the_grid_reads_the_grid_and_moves_the_time`); a 500 MHz pre-trigger export at 1 ns is a guess at 500 MHz, the standard rate that holds every time, with its edges (`test_a_pretrigger_csv_printed_to_the_nanosecond_keeps_its_rate`); the memory prediction is the larger of the join and the conversion to samples when the rows outweigh a batch (`test_the_memory_prediction_prices_the_join_when_the_rows_outweigh_a_batch`); the row estimate counts each row's newline (`test_the_row_estimate_counts_each_rows_newline`); a time out of range names the first one that is (`test_a_time_out_of_range_names_the_first_one_that_is`). A subnormal spacing gives no rate in the probe and the scan (0) and is refused by the loader naming the limit and Open Capture, with no overflow (`test_a_subnormal_spacing_is_refused_as_a_rate_above_the_limit_not_an_overflow`); a time whose product with the rate overflows raises the range error quietly (`test_a_time_whose_product_with_the_rate_overflows_raises_the_range_error_quietly`).
- `test_rate_engine.py` — the rate engine, `timebase.infer_rate`, fed directly, with
  `tests/rate_cases.py` as its oracle: every reading of a case is acceptable (`acceptable`:
  (a) the true rate whose only note says the rate may be any whole multiple of it (`divisor_note`);
  (b) a multiple of it whose note names the true grid and the off count; (c) the true rate
  with the moved times counted; (d) a divisor true/j of it the gaps allow, with that note only; (e) a guess where the print or the times cannot show the grid; (g) a guess
  whose note names every candidate rate, the true one among them, or, for times on every j-th
  sample, says the rate may be any whole multiple of a rate named, true/j or a range holding it
  named; (h) a divisor true/j with the strays off its grid counted as moved and that note).
  Every case meets the Nyquist criterion (`Case.nyquist`). A rate under which a case is
  aliased (`Case.aliased`: a level shorter than one of its samples) is rejected; a guess is
  rejected at a rate whose sample is longer than the level bound the times show
  (`Case.shown_aliased`). A rejection is of a kind (`kind`): the known class of an aliased
  divisor read with the divisor note (`ALIASED_DIVISOR`), silent (no note names the true
  rate, nor a divisor of it with the whole-multiple note), or named. A cell's interval is the widest its print allows (`column_eps`). The families are
  printed times (13 rates, three origins, five gap shapes, six prints), float times, and strays
  (1, 3 or 70 at 0.03, 0.25 or 0.37 of a sample, early or late, at 300 or 20,000 times). The rules,
  each with a test that fails when its path is reverted: a guess names the true rate past its
  cap of `NAMED` and counts the rest (`test_a_guess_names_the_true_rate_past_its_cap`),
  candidates ordered standard, named, then the rest
  (`test_guess_candidates_by_evidence`); the gap-divisor guess says any whole multiple, 24.576
  MHz even `%g` (`test_gap_divisor_guess_says_any_whole_multiple`); 70 late strays at one
  place count once (`test_late_near_strays_read_the_true_rate`,
  `test_times_at_one_place_count_once`); a loose seed branches
  (`test_a_loose_seed_branches_on_a_deferred_time`); the second pass feeds the missed times
  first (`test_a_refit_feeds_the_missed_times_first`); a fit reduces to the coarsest grid holding every time (R3 in `timebase`)
  (`test_the_coarsest_grid_holding_every_time`); `_Poly.holds` decides an exact tie and
  `_Poly.margins` is exact beyond its bound (`test_poly_holds_an_exact_tie`,
  `test_poly_margins_are_exact_beyond_their_bound`); the times decide 4.8 MHz over 400 MHz
  (`test_the_times_decide_a_coarse_grid_over_a_fine_one`) and leave 400/600 MHz a guess
  (`test_incomparable_grids_are_a_guess_naming_both`); a guess reads a rate whose sample is
  under the bound the times put the shortest level under and states the rates that level
  allows, the true rate among them
  (`test_a_guess_reads_a_rate_whose_sample_is_under_the_level_bound`), still names the rate
  the bound rules out (`test_a_guess_still_names_a_rate_the_level_bound_shows_aliased`), and
  only the level lines bound it (`test_only_the_level_lines_bound_the_level`), and a level at a
  print tie allows the rate that printed it
  (`test_a_level_at_a_print_tie_allows_the_rate_that_printed_it`); a moved outcome reads
  the nicest rate near its grid whose grid moves no more than it may, the true rate's divisor
  for times on every second or third sample with strays
  (`test_a_moved_reading_reads_the_nicest_rate_near_its_grid`), and names, at 48 and 480 MHz, the
  rate whose grid
  moves fewer times, with its count (`test_a_moved_reading_names_the_rate_whose_grid_moves_fewer`);
  a reading at k times the grid every
  time sits on places each time through that grid, 12.5 MHz on every third sample at `%g`
  (`test_a_reading_at_a_finer_rate_places_each_time_through_the_grid_they_sit_on`); a note
  names the grid the rest sit on by its standard multiple
  (`test_a_grid_a_note_names_is_named_by_its_standard_multiple`); a grid at a whole divisor of a
  standard rate, 98.304 MHz at a phase of a sample, is read at it
  (`test_a_grid_at_a_whole_divisor_of_a_standard_rate_is_read_at_it`); a read grid whose sample is two
  print steps or less is weighed against every rate holding the times, so 800 MHz printed to the
  ns is a guess naming it, not 600 MHz read
  (`test_a_grid_whose_sample_is_two_print_steps_or_less_weighs_every_rate_holding_the_times`),
  and so are the rates of two significant digits, so 480, 600 and 750 MHz printed to the ns
  at a phase k/6 of a sample from 0, 1 or 1234 s read the true rate or a guess with it among
  its candidates and named in its note
  (`test_times_printed_to_the_ns_read_the_true_rate_or_a_guess_naming_it`), those rates
  running from an eighth of the finest rate the print places up to it, 125 MHz to 1 GHz at
  the ns (`test_times_printed_to_the_ns_weigh_the_two_digit_rates_from_an_eighth_of_a_ghz`);
  480 MHz printed to the ns with one or three strays is never another rate silently
  (`test_times_printed_to_the_ns_with_strays_are_never_another_rate_silently`); through the
  CSV loader such a guess names 480 MHz and its export reopens at the guessed rate
  (`test_a_guess_through_the_loader_names_the_true_rate_and_its_export_reopens_at_the_guess`,
  in `test_rate_containers.py`); 1 GHz on every third sample printed to the ns, its sample the
  print step, is a guess naming it
  (`test_a_grid_whose_sample_is_the_print_step_is_a_guess_naming_it`); a guess whose grids are
  ambiguous names the rates holding every time beside them, so 200 MHz on every 11th sample
  is named (`test_a_guess_keeps_the_rates_the_times_allow_beside_its_grids`); 10 or 30
  times with one to three strays half a sample off name both R and 2R, and 30 times with strays 0.3 of
  a sample off are never another rate silently
  (`test_a_short_capture_with_strays_names_both_rates`), and six times on
  every third sample with two such strays make a guess naming 2R and R, the coarsest grid and
  coarser rate of a rate it names holding every time
  (`test_a_guess_names_the_coarser_rate_of_each_rate_holding_every_time`); a coarser rate is
  named with the times its grid moves only when strays off one time in a hundred leave that
  many on evidence, so 48 MHz at random gaps over sixty seeds at 300 and 3,000 times names
  none (`test_a_clean_capture_at_random_gaps_names_no_coarser_rate`,
  `test_a_coarser_rate_is_named_only_when_its_moves_are_strays`); short captures on every
  seventh sample of a standard rate read it or name it, a guess among its candidates, a print
  too coarse to place a sample being a guess
  (`test_a_short_capture_on_every_seventh_sample_names_the_standard_rate`); a reading at 10R
  or 20R names every coarser rate whose grid moves the fewest times, so ten times with three
  strays 0.3 of a sample off, or about ten with one late stray 0.55 off, name R
  (`test_a_reading_names_every_coarser_rate_whose_grid_moves_the_fewest`,
  `test_a_short_capture_with_a_stray_at_eleven_twentieths_names_the_true_rate`); a grid that
  holds most of its times only at the ends of their printed intervals is weighed against every
  rate holding them, so 600 MHz printed to the ns is read or named beside 400 MHz
  (`test_a_grid_holding_the_times_by_print_ties_is_weighed_against_every_rate_holding_them`);
  a short capture on every seventh or eleventh sample of a round rate, read by roundness
  alone where the grid's own interval holds a rate about as round, is a guess, never another
  rate silently (`test_a_short_capture_read_by_roundness_alone_is_never_another_rate_silently`); the one short capture the rule leaves a disclosed guess, 3.072 MHz on even gaps printed `%g` read as a guess at 1.536 MHz naming 307.2 kHz, the grid's range and the whole-multiple note (`test_the_one_short_capture_the_roundness_rule_makes_a_disclosed_guess`);
  the oracle takes no
  candidate from the range the shortest level allows
  (`test_the_oracle_takes_no_candidate_from_the_level_range`) and matches a rate or a count
  only as a whole token
  (`test_the_oracle_matches_a_rate_or_a_count_only_as_a_whole_token`); a guess among many rates
  holding the times names a standard or round true rate inside its first eight, the standard
  rates first, then the rounder, the higher first
  (`test_a_guess_names_an_in_domain_true_rate_inside_its_cap`); a rate a standard rate is a whole multiple of ranks with the standard rates
  (`test_a_guess_names_a_rate_a_standard_rate_is_a_multiple_of_inside_its_cap`); a guess weighs every standard rate a
  time can be placed at beside the named rates
  (`test_a_guess_weighs_every_standard_rate_a_time_can_be_placed_at`); a guess with no outcome reads the rate
  with the fewest off (`test_a_guess_without_an_outcome_reads_the_rate_with_fewest_off`).
  A note lists the rates it names by one rule, each standard rate and up to `NAMED` more with
  the count of the rest, in a reading's and a guess's note alike
  (`test_a_note_lists_its_rates_by_one_rule_the_cap_and_the_count_of_the_rest`); it names each
  standard rate wherever the order puts it and caps and counts only the others; 12.288 MHz on every third sample with one late stray is read at
  12.288 MHz or at a rate whose note names 12,288,000 Hz
  (`test_a_note_shows_every_standard_rate_it_names_wherever_it_falls_in_the_order`).
  Every reading at the coarsest grid holding every time is built by `_coarser`, the one
  caller of its note (`test_a_clean_reading_at_a_coarser_grid_is_built_in_one_place`).
  A clean reading is at the coarsest grid holding every time, whether or not a grid gives its
  rate, with a note naming its whole multiples: 24.576 MHz on gaps of 9 to 27 samples reads
  8.192 MHz, and 12.5 MHz on gaps of 12 to 36 reads 3.125 MHz, each passing for both rates
  (`test_a_clean_reading_is_at_the_coarsest_grid_holding_every_time`). A moved outcome whose
  nicest near grid holds every time reads the coarsest grid holding them, 16 MHz for a fit
  near 47.999 MHz on 48 MHz times on every third sample
  (`test_a_nice_grid_holding_every_time_reads_its_coarsest_grid`), and so does a moved
  reading where a checked or named rate holds every time
  (`test_a_checked_or_named_rate_holding_every_time_reads_its_coarsest_grid`).
  However few ladder fits a search may try, a stopped search names the true rate
  (`test_a_stopped_search_still_names_the_true_rate`, on `%.15g` rows of a cold-start demo);
  strays at a gap divisor name the coarsest grid the rest sit on with its whole-hertz range
  (`test_strays_at_a_gap_divisor_name_the_coarsest_grid_holding_the_rest`); a guess at the
  print step names it and moves no row (`test_a_guess_at_the_print_step_names_it_and_moves_no_time`);
  whole-ns prints (`%.9f`, `%.15g`, integer ns, three origins) read 1 GHz and 500 MHz each
  at its own rate (`test_whole_ns_prints_keep_their_rate`); a fixed print with trailing
  zeros stripped reads its rate or names it
  (`test_a_fixed_print_with_its_trailing_zeros_stripped_reads_its_rate`); one decimal count
  is fixed at any digit count (`test_a_column_of_one_decimal_count_is_fixed_whatever_its_digits`);
  `TimeCells` classifies a line-long cell in bounded chunks
  (`test_time_cells_classify_any_width_in_bounded_chunks`); a fit on a coincidence period
  does not hide the 480 MHz grid beside it (`test_a_coincidence_period_does_not_hide_the_grid_beside_it`);
  a far first row moves nothing and says so (`test_a_time_far_before_the_rest_moves_nothing_and_says_so`);
  a typed rate on times that give none names no inferred rate, and one that is no whole rate
  is refused (`test_a_declared_rate_far_off_names_no_rate_when_the_times_give_none`,
  `test_a_declared_rate_that_is_no_whole_rate_is_refused`);
  an exact 0 does not bound the finest grid (`test_one_exact_time_does_not_bound_the_finest_grid`);
  two times of a line closer than `MAX_RATE_HZ` allows are refused
  (`test_times_closer_than_the_limit_allows_are_refused`). Order, splitting and reversal give
  one reading; `feasible_hz` is exact against a brute force; typed and declared rates count
  every off time.
- `test_rate_sweep.py` — a gate sweep under the oracle: every 11th case of rate (17: 15, then
  400 and 800 MHz) × gap shape (6) × print (6) × origin (3) × strays (4, on every gap shape), less the cases outside
  the Nyquist criterion, one test per rate (`test_a_generated_capture_reads_acceptably`): no
  reading is silent, every case of `rate_sweep_passing.PASSING` (the sampled cases an earlier
  engine read acceptably) passes or reads in the known class, the known class holds at
  most five of a rate's cases, and a silent reading is one of the known-open class
  `X100_STRAYS_OPEN` (`x100` cases with strays, at most 26, which may shrink and never grows). The phase families (`test_a_capture_at_a_phase_of_a_sample_reads_acceptably`):
  every 11th case of rate (the 15 and 750 and 800 MHz) × phase (1/6 to 5/6 of a sample) ×
  print × origin × gap shape (random, dense, even, x3), no strays: every sampled case passes. At 400 MHz, times printed to the ns or coarser with three late strays at half a sample read acceptably for every print and origin, a guess naming both 400 and 600 MHz (`test_400_mhz_printed_to_the_ns_with_three_half_sample_strays_reads_acceptably`).
- `test_rate_sweep_class.py` — the known-open class is the class: every `x100` case with
  strays of the sweep product (54 a rate, 810 in all), sampled or not, is read, one test per
  rate (`test_the_known_open_class_is_the_x100_cases_with_strays_that_read_silent`), and a case
  reads silent exactly when it is in `X100_STRAYS_OPEN`; the class's 15 cases each meet the
  Nyquist criterion. The gate spreads the file over four workers; a rate's test takes a few
  minutes at most.
- `test_rate_containers.py` — the digital CSV and the `.bin` pair over the oracle's cases: a
  `.bin` pair read with no rate typed is acceptable and its probe reads the load's rate and
  guess flag (`test_a_bin_pair_reads_acceptably_and_its_probe_reads_what_it_loads`), and so
  are its stray cases (`test_strays[bin-…]`); every printed case
  and every stray case written as a CSV and loaded is acceptable to `rate_cases.acceptable`,
  its edges the true positions unless the reading is a guess, and the probe's rate and guess
  flag equal the load's (one builder of the reading's lines, `digital_csv._Rows`); our own
  export (17 standard rates, a last edge from 1 ms to 200,000 s, edges on every sample, on
  even samples or at coprime gaps) reopens at its rate or at the coarsest grid with the
  divisor note (`test_an_export_reopens_at_its_rate_or_its_coarsest_grid`); 80,000 rows with three strays
  first or last; 1 GHz on every third sample reads 1 GHz; reversed, swapped and burst-shuffled
  rows read as the sorted file, the probe reading the loader's rate; a line skewed one sample
  is not called damage.
- `test_ingest_memory_guards.py` — the `.bin` probe reads the rate from at most `probe.PROBE_TIMES` times of each file, its peak that bound's (`test_the_bin_probe_reads_at_most_its_bound_of_each_file`), and refuses a pair over the budget before either file is read, as the load does (`test_a_bin_pair_over_budget_is_refused_by_the_probe_before_it_is_read`); a digital CSV time cell of 16 characters up to the line limit, at 1, 50,000 or 200,000 rows per batch, in the probe and the load, peaks under the loader's prediction (`test_a_long_time_cell_sizes_no_allocation`); 3,000,000 rows changing both channels, sorted or not, 6,000,000 sorted, and 3,000,000 changing four channels at a small batch, peak under it (`test_a_csv_changing_both_lines_on_every_row_peaks_within_its_prediction`); a `.wfm` cut short, or whose header puts the curve end past the file, is refused as truncated before it is priced, and the probe prices the points it holds (`test_a_truncated_wfm_is_refused_as_truncated_not_as_too_large`, `test_a_wfm_header_with_a_damaged_curve_end_is_refused_as_truncated`). A window of a one-block `.sal` channel peaks within the guard, from a stored and a deflated member (`test_a_window_of_a_one_block_channel_peaks_within_the_guard`). Each loader's guard figure, measured with tracemalloc
  against the peak it reaches (digital CSV ascending and unsorted, analog CSV ascending and
  with rows out of time order (`test_an_analog_csv_peaks_within_its_prediction`), `.wfm` pair,
  `.bin` pair (a non-v0 file charged its size), VCD (also stopped past its budget), a window of a one-block `.sal` channel),
  the probe showing the same figure, refusal before reading over budget, and a `.sal` window
  the probe calls fitting being one the loader admits, a `.wfm` pair priced once before
  either curve is read, a busy window of a mostly idle `.sal` priced by its blocks with the
  probe agreeing, and the `.sal` block index never charging fewer bytes than the blocks a
  window overlaps; an analog time axis's NaN steps are not counted as positive.
- `test_sal_v3_encoder.py` — the v3 delta encoder (`encode_v3_deltas`) writes the same bytes
  as a scalar reference encoder kept in the test, for every code length's first and last
  value, the int64 and uint64 limits, random deltas of every code length and a run longer
  than one encode pass, and the native decoder and the scalar oracle read the run back; the block writer matches a
  reference block writer for every block size and level stamping; an empty array encodes to
  nothing, a delta below 1 is refused, one transition and a large capture round-trip.
- `test_ingest_v3_window_checks.py` — a windowed v3 decode, in memory or streamed from the
  ZIP, refuses a block whose delta code is too long for int64 or whose deltas do not sum to
  its header's span, as the whole-file decode does; the streamed decode reads big blocks in
  chunks and its output does not depend on the chunk size. A block overlapping the window's
  end is checked whole; a bad block after the window is an import warning and the window is
  read. A ZIP member whose deflate stream or CRC-32 fails past the window is known to the header
  walk, which reads every header first and sets the chain's readable end whether or not the
  chain tiles (`test_a_bad_crc_met_only_after_the_window_is_an_import_warning`), and is an
  import warning and the window is read;
  one that fails inside the window is refused naming the sample it reads to. An error inside the streamed read propagates; the member is never read whole instead
  (`test_saleae_sal_checks.py::test_an_error_in_the_streamed_read_is_not_retried_whole`).
- `test_v3_chain.py` — the v3 chain family, over blobs built from first principles by
  `tests/format_readers.py`: a block level xor 1, 0xFF, 2 or 0x100 at blocks 0..12 reads at
  the level most blocks give with one note, a tie going to block 0's; a cut at every block
  boundary, and a stated block count below, above or not a multiple of 256, is a note, an
  intact chain and a never-toggling channel none; body damage before, after or on both sides
  of a window is named and the window read, inside it refused; deltas summing past 2**63 are
  refused by every read; the whole read, the in-memory window and the streamed window give
  one answer and the same notes, and the probe names what the loader names about a cut
  chain; the native decoder equals the scalar oracle (`tests/v3_oracle.py`) on 2,160 codes
  and raises on every delta past int64 (`test_v3_decoder_against_oracle`).
- `test_ingest_limits.py` — the capture headers' limit tables through the boundary harness
  (`tests/boundary.py`): meta.json's `sampleRate.digital` (0 for none to the maximum rate), the
  v3 header rate (1 Hz to the maximum), the v0 initial state and the v3 block level (0..1) read
  every value inside their domain as itself with no note, and note every value outside it.
- `test_ingest_relations.py` — a `.sal` window, of v3 members streamed and of v0 members
  clipped, is the whole read cut by `Capture.subcapture`, over random windows and windows
  starting or ending on an edge; a Session window of a `.bin` pair, a digital CSV or a `.sal`
  is the whole read cut; a capture exported to `.sal`, a `.bin` pair or a digital CSV and
  imported (at its rate, 500 MHz, 12.5 MHz or 1 kHz) is the capture, with no import warning.
- `test_ingest_error_paths.py` — every refusal and handler of the `.sal`, `.bin`, `.wfm` and
  VCD readers and writers is reached by a generated input: a v3 blob that is not a digital
  one, a stream that fails inside its first kilobytes (the chain it read is kept, unreadable),
  a stream that fails in the last run of a chain that tiles (the walk names the last block's
  start as the readable end),
  a stream that ends inside a header or a run, a block past 2**63 or past its header's end, a
  chunk holding no whole code, a stream that fails inside a whole read; the v3 builders' edge
  checks; a v0 header of another type or a begin time that is not finite; a `.sal` member of
  another version; a native allocation failure in the VCD scanner; each `.wfm` header refusal
  and a curve shorter on reading than on stat; the `.sal` and `.bin` probes naming what they
  cannot estimate or read (`test_the_sal_probe_names_what_it_cannot_estimate`); a capture with
  no rate refused by the `.sal` export. A subcapture whose end is not past its start, an
  unsorted digital CSV over the budget of its second read, and a digital CSV with one
  numeric row are refused; an edge array that is not one-dimensional is refused naming
  the source
  (`test_an_edge_array_that_is_not_one_dimensional_is_refused_naming_the_source`).
- `test_ingest_file_faults.py` — the `.bin`, `.sal`, `.wfm` and VCD readers on a path they
  cannot open (`fault_fs.READ_FAULTS`: missing, a directory, no permission, a dangling link,
  a link loop, a path through a file, a name too long) raise the OSError the system gives,
  naming the path; `export_sal` and `write_channel` under a full disk, a failed replace, no
  staging space or a failed close leave the file they replace whole (its old content, or the
  new one complete) and no temporary file.
- `test_ingest_v3_chain_search.py` — the version-3 chain search. A member kept up to its
  end, 30 % or 70 % in, then 0, 1, 25, 26, 35, 40 or 4,096 bytes of zeros, 0xFF or random
  bytes (or as many as it held past that point), is refused by a whole read and by a
  windowed one, in memory or streamed; damage
  after a complete chain is refused naming the offset of the chain's end
  (`test_a_damaged_tail_is_never_a_silent_or_empty_channel`); as a `.sal`'s channel, the
  same damage is refused by the load, whole and by window, and noted by the probe
  (`test_a_damaged_tail_in_a_sal_is_refused_by_the_load_and_noted_by_the_probe`). An empty first block is a chain
  only at offset 16 or directly after a preamble stating one block
  (`test_an_empty_first_block_is_a_chain_only_where_the_prefix_allows_a_block`). The search
  reads the source in order from its start, at most four times, once for a blob whose first
  candidate tiles
  (`test_the_chain_search_reads_the_source_in_order_at_most_four_times`); a pass walks one
  group of candidates, walks meeting at one header going on as one, so the headers read grow
  with the blob, not its square (`test_walks_meeting_at_one_header_go_on_as_one`). A chain
  behind zero to three decoys, each covering the chain's start, is read whole, by window, in
  memory, as a .sal's deflated channel and by the probe, and one behind four to six is refused
  naming the passes, the candidates tried and where the longest breaks
  (`test_a_chain_behind_up_to_three_decoys_is_read_and_behind_four_is_refused`); one behind
  four to six decoys whose readings break at their first header is refused naming the passes,
  in memory and on a stream
  (`test_a_chain_behind_decoys_that_break_at_their_first_header_is_refused_naming_the_passes`); with a .sal
  channel's stream failing before, inside or after the window, behind zero to three decoys,
  the window is read with a note only when the failure is after it
  (`test_a_stream_error_behind_decoys_reads_the_window_with_a_note_only_after_it`). Each
  refusal names the channel and why: the candidates tried and the offset where the longest
  chain breaks, that no chain starts, or that the search made its four passes
  (`test_each_refusal_names_the_channel_and_why`), and the user guide lists each refusal and
  the four-pass rule (`test_the_user_guide_lists_each_refusal_and_the_four_pass_rule`). A cut chain is noted with its preamble and first
  header across a read boundary in every way, and near 64 KiB and 4 MiB past it
  (`test_a_cut_chain_is_noted_wherever_its_preamble_falls_against_the_reads`).
- `test_ingest_v3_dense_channels.py` — dense version-3 channels, whose zero delta codes put
  a candidate chain start throughout every delta run. A clock at fs / 2f from 1.000 to 1.200
  in steps of 0.005, and five other shapes of one-sample deltas, each as one channel of 10, 20
  and 40 MB built by `build_logic2_channel_v3`, read whole and by window with no warning, the
  chain found in one pass of the source
  (`test_a_clock_just_above_twice_its_rate_reads_whole_and_by_window_in_one_pass`,
  `test_a_dense_channel_reads_whole_and_by_window_in_one_pass`); written by `export_sal`, the
  probe notes nothing and gives the capture's span, and whole and windowed loads give the
  clock back
  (`test_an_exported_dense_clock_is_read_back_whole_by_window_and_by_the_probe`).
- `test_ingest_damaged_files.py` — truncated, partly written or damaged files: a `.sal`
  channel whose block chain does not walk is noted by the probe and refused by a windowed
  load before the guard and before it is inflated, and by a whole load
  (`test_a_damaged_v3_channel_is_noted_by_the_probe_and_refused_before_it_is_inflated`); a
  version-0 channel's walk is no refusal (`test_a_v0_channel_walks_to_no_refusal`); every v3 reader finds the
  chain start behind 70 KiB of metadata (three zero runs in it included, while zero runs
  throughout it are refused naming the four passes) and on either side of a read boundary,
  and a chain that does not tile is refused naming the offset where it breaks
  (`test_every_v3_reader_finds_the_chain_start_wherever_it_lies`,
  `test_zero_runs_in_70_kib_of_metadata_do_not_hide_the_chain_within_four_passes`,
  `test_a_chain_that_does_not_tile_is_refused_naming_where_it_breaks`); a v0 `.bin` (or `.sal` v0 channel)
  that lost its tail, or whose count field is damaged, is refused as truncated, not as too
  large; an analog CSV's partly written last row is dropped, and any other unreadable row is
  refused by number and text; a multi-channel scope preamble is keyed per channel block.
  A time beyond the sample range, in a digital CSV, a bin, a v0 .sal or an analog source, is refused by file; a bin or v0 .sal begin time that is not finite is refused; a wfm curve offset below zero, a config CSV cell over the csv field limit and an analog CSV with a non-UTF-8 byte or an over-long cell are refused by file; a byte flip anywhere in an analog CSV loads or raises a ValueError; a long absolute time axis takes the preamble's interval and says so; a wfm with a bad byte-order or version tag is refused by file (`test_a_wfm_with_a_bad_byte_order_or_version_tag_is_refused_by_file`); a .sal channel that is not a Saleae binary is refused by channel (`test_a_sal_channel_that_is_not_a_saleae_binary_is_refused_by_channel`); a time axis that resolves its interval keeps the time column's rate (`test_a_time_axis_that_resolves_its_interval_keeps_the_time_columns_rate`). The `_v0_sal` helper takes a `name`. Digital CSV: a stray double quote costs its own row, not the rows after it (`test_a_stray_double_quote_costs_its_own_row_not_the_rows_after_it`); every line with an unmatched quote is counted and the first named (`test_every_line_with_an_unmatched_quote_is_counted_and_the_first_named`); a fully quoted row is still read (`test_a_fully_quoted_row_is_still_read`); a file without a header row is refused by name (`test_a_digital_csv_without_a_header_row_is_refused_by_name`); a bracketed unit in the Time header scales the times to seconds, and an unrecognised unit is read as seconds and reported (`test_the_time_header_unit_scales_the_time_column_to_seconds`, `test_a_time_header_unit_that_is_not_recognised_is_reported_and_read_as_seconds`); a nameless trailing header column is not one to choose (`test_a_nameless_trailing_column_is_not_a_column_to_choose`); the Open Capture probe reads a row shorter than the header as the loader does (`test_the_probe_reads_a_row_shorter_than_the_header_as_the_loader_does`); a row with cells past the header is reported (`test_a_digital_csv_row_with_cells_past_the_header_is_reported`); a file whose rows are all too short says so (`test_a_digital_csv_whose_rows_are_all_too_short_says_so`); an empty file is refused as empty, not as a column out of range (`test_an_empty_digital_csv_is_refused_as_empty_not_as_a_column_out_of_range`); and a byte-order mark reads as a file without one (`test_a_digital_csv_with_a_byte_order_mark_reads_as_one_without`). A line with an even number of quotes cannot swallow the lines after it (`test_a_line_with_an_even_number_of_quotes_cannot_swallow_the_lines_after_it`).
- `test_ingest_analog_classify.py` — telling an analog CSV from a digital one parses a
  bounded number of lines: the first rows in full, then lines sampled at spread byte
  offsets. A scope CSV with LF, CRLF or lone-CR line ends classifies, scans its header,
  estimates its rows and reads alike (`test_a_lone_cr_scope_csv_reads_as_one_with_lf_line_ends`).
- `test_capture_export.py` — Export Capture: sub-range slicing, signal subsets, the dialog. Every format (`.sal`, `.bin`, CSV) creates the folders of its path that do not exist (`test_export_capture_into_a_folder_that_does_not_exist_creates_it`).
- `test_subcapture.py` (clock timing) — a match agrees on the clock's gaps within one sample
  of each capture plus one sample of jitter of the coarser per edge, and on each gap's data
  activity: a clock stop of 1 to 100000 UI in either capture, a UI change of 1.5 to 10, a
  duty of 0.25 or 0.1 and a data glitch mid-gap are no match on both paths
  (`test_a_clock_difference_is_no_match`); a data glitch only in the reference whose nearer
  edge is 3 samples from the clock edge closing or opening its gap (inside the 4-sample
  tolerance) matches on both paths, and one 9 samples from it (past twice the tolerance) does
  not (`test_a_data_glitch_near_a_clock_edge_matches_within_the_tolerance`); a UI change of (f − 1)·S ≤ 2 samples matches and
  one > 6 does not; a ramp is no match; independent phases with ±1 sample of jitter match;
  the same waveform at ½, 3, 4 and 7.3 times the rate matches; a data edge 0.5 ns before a
  clock edge, which one capture reads before the edge and the other on it, matches at 500/100,
  500/250 and 100/500 MHz and independent phases, and the same sub with one gap a whole gap
  longer does not (`test_a_data_edge_near_a_clock_edge_may_fall_on_either_side`); the debug
  timing names each stage.
- `test_subcapture.py` — the sub-capture locator, sample-rate independent: the data edge on a clock-edge sample is read before it (the decoder's rule) and agrees with the same signal at 4x rate; hits exactly m apart collapse (tie, order); the exact-search cap and overlap; the exact search finds separated occurrences (`test_the_exact_search_path_finds_separated_occurrences`) and collapses overlapping hits to one match (`test_the_exact_search_path_collapses_overlapping_hits_to_one_match`); each diagnostics test forces its search path with `_CONVOLVE_BUDGET`: on the convolve path a damaged-tail sub reports the offset with the most agreeing symbols (0.92 at the slice origin) and a no-match sub reports its count peak (`test_diagnostics_locates_the_offset_with_the_most_agreeing_symbols`, `test_diagnostics_on_no_match_in_a_convolved_search_reports_the_count_peak`); on the exact path the best location is the longest intact head among the offsets sharing the sub's first 32 symbols (240 of 400), and a sub sharing no seed has none (`test_diagnostics_locates_the_longest_intact_head_on_the_exact_path`, `test_diagnostics_on_no_match_without_a_shared_seed_has_no_best_location`); the exact search stops at its hit limit and says it was cut, and the convolve path's hit list is capped the same way (`test_the_exact_search_stops_at_its_hit_limit_and_says_it_was_cut`, `test_a_constant_sub_in_a_convolved_search_is_capped_to_its_first_hits`); the low-entropy sub matches exactly (score 1.0) at a capped number of occurrences; a PHY3 (DLV) main or sub capture is refused with a ValueError, since its data line only alternates: a DLV main with a DLV sub, a normal main with a DLV sub ('sub capture is a PHY3') and a DLV main with a normal sub ('main capture is a PHY3') (`test_a_dlv_capture_is_refused_not_matched_everywhere`); a sub as long as the main; back-to-back occurrences and end_sample; max_matches keeps the best-scoring and reports them in start_sample order (`test_a_capped_result_is_reported_in_time_order_not_score_order`); the score threshold is inclusive; the exact-search path. The search reports the matches cut by `max_matches` and a hit list cut at the hit limit in its diagnostics (`test_diagnostics_report_the_matches_cut_by_max_matches`, `test_diagnostics_report_a_hit_list_cut_at_the_hit_limit`).
- `test_regmap_import_family.py` — a vendor register map is recognised on its parsed document
  and admitted through its stored form: for every field width 1..16 at every low bit 0..12,
  with value labels at the field's edges, past it and repeated, the imported map equals
  `from_json(to_json(...))` and a label not kept is reported (`test_import_equals_reopen`);
  both importers' tag spellings (attributes, white space, a `<position>` element, no or empty
  `<Fields>`) under no, a default and a prefixed namespace import, a map with no fields saying
  so (`test_recognised_by_structure`); a comment of up to 10⁶ characters before the map does not
  hide it (`test_late_header`).
- `test_regmap_import.py` — vendor register-map import and per-device decode: both XML
  shapes (bit lists; wide registers with a separate field list, split into bytes), from
  synthetic maps only; defaults shorter than their width (zeros above the written digits;
  unknown above a leading X); an inferred register width rounded up to a power of two (a
  short default or a top field below bit 24 gives a 32-bit register, with no alignment
  warning). A field with a huge bit index is skipped and reported, not allocated (`test_a_field_with_a_huge_bit_index_is_skipped_and_reported_not_allocated`); a lone bit and a later run of a base name keep their index in the name (`test_runs_of_one_bit_and_later_runs_of_a_base_keep_their_index_in_the_name`); a byte-order mark is stripped and the importer source holds none (`test_a_byte_order_mark_is_stripped_and_the_importer_source_holds_none`). A default of a million hex or binary digits imports, masked to the register, and a sign, a non-ASCII digit or a non-hex character reads as nothing known while X digits stay unknown (`test_a_very_long_default_imports_in_linear_time_masked_to_the_register`, `test_x_digits_are_unknown_and_other_non_digits_read_as_nothing_known`); a register-map file over 64 MiB is refused naming the file (`test_a_register_map_file_over_the_size_limit_is_refused_naming_it`). Registers sharing a name do not each take the fields of that name: the fields go to the first, and the repeat is reported (`test_registers_sharing_a_name_do_not_each_take_all_the_fields_of_that_name`); a name or access in a stored map that is not text is reported and read as `?` or blank (`test_a_name_or_access_that_is_not_text_in_a_stored_map_is_reported_not_kept`); a file of thousands of distinct oddities gives a few short warnings (`test_register_map_warnings_stay_short_for_a_file_of_distinct_oddities`). A partly-known field default takes each `X` bit from its register's default, its own known bits winning, and a byte piece with a bit neither knows has no reset (`test_a_partly_known_field_default_takes_its_x_bits_from_the_register_default`). An empty field default (`<DefaultValue/>`, blank) is no default, so the register's default supplies the field's bits (`test_an_empty_field_default_is_no_default_so_the_register_default_supplies_its_bits`).
- `test_register_history.py` — a register's history (Registers ▸ History…): each write and
  read of the byte, in order, and the attempts that did not land, each saying why; a deferred
  read's address-less ReadData (READ_FAILED, no answer) listed at the setup's address; a
  _CURR alias listing its _NEXT accesses and the Commits whose group (a data port's
  CommitGroupMemb as written) promotes them; a write to a read-only (Dual-CURR-RO) _CURR
  alias listed unapplied in both histories, with nothing for the Commit to promote.
  A write spanning a writable and a read-only byte marks only the read-only one. A write to a read-only register is listed unapplied, and a write to an RW1C register reads 'Write (cleared by write)'. A multi-device write is listed and not staged; a command starting on a bus-reset sample sees the reset state; a data port with CommitGroupMemb unwritten commits with group 0 only; a _CURR read is not in the _NEXT alias's history while a _CURR write is (`test_a_write_selecting_several_devices_is_listed_and_not_staged`, `test_a_command_starting_on_a_bus_reset_sample_sees_only_what_followed_the_reset`, `test_a_data_port_not_written_to_commits_with_group_0_only`, `test_a_curr_read_is_not_in_the_next_aliases_history_but_a_curr_write_is`).
- `test_registers_commit_scope.py` — which devices a Commit promotes and what a bus reset
  clears, compared across the Registers pane (Session over the C++ register model), Register
  History and `model.registers.apply_commands`. Covers a Commit whose device mask leaves a
  device out, a mask-0 Commit, the per-device build keeping the C++ write and read rules and
  what-ifs on their device, a bus reset restoring CommitGroupMemb, dropping staged values and
  dropping a pending deferred read, a multicast WriteA32 ignored by all three, a _CURR-alias
  write setting _NEXT too in all three (and listed on the _NEXT row's History as "Write
  (CURR)"), and, on two Cold Start demos joined with the clock stopped, the Session listing
  the later Bus Reset and the Registers ▸ History… window (opened, and re-read after a
  re-decode) starting again at it.
  A command starting exactly at a bus reset sees the bus since it, and the grid replay since a bus reset keeps a write starting at the reset.
- `test_register_history_dialog.py` — the Registers ▸ History… window: the Failed attempts
  only filter and its shown-row to event mapping (synthetic RegisterEvents); in the window,
  the jump to the Row Sync Point, the jump following its Link by Session after a removal
  renumbers the Links, closing with its Link and on a new capture, a no-op jump from a
  removed Link, re-reading its accesses after a re-decode of its Link and not of another
  Link, set_events updating the summary and the filter, and following a theme switch.
  Offscreen Qt.
- `test_json_handler.py` — BusModel JSON round-trip keeps non-payload slots' None, the clash lists and which ports carry a
  truncation or validation warning; batch mode makes the directories; a file missing a field, one that is not JSON, and an
  unreadable path each raise; a structurally wrong bus model is a ValueError naming the field (bit-index range, slots shape, slot field types for device/dp/channel/sample/bit, slot/direction/clash names, the warnings object and its port lists, clash-list shape and row_rate, each with its message pinned); loading adds bits with clash tracking off because the clash lists come from the file (`test_loading_places_bits_without_the_per_bit_clash_scan`); an integer row_rate of 400 digits and a file of 100,000 opening brackets each raise ValueError, not OverflowError or RecursionError (`test_a_number_beyond_float_range_or_a_deeply_nested_file_is_a_value_error`); `save_bus_model` of a model with no rows or no columns raises ValueError and writes no file, so every saved model reloads (`test_a_model_the_loader_would_refuse_is_not_saved`). A save that fails, in serialization or in moving the file into place, leaves an existing file as it was with no temporary file beside it (`test_a_failed_save_leaves_the_existing_file_and_no_temporary_file`), and a save keeps the replaced file's mode (`test_a_save_keeps_the_mode_of_the_file_it_replaces`). The JSON export applies deferred bit removals, so a model with a deferred removal is saved without the removed bit (`test_saving_a_model_with_a_deferred_removal_omits_the_removed_bit`). The filesystem save tests (`test_a_failed_save_leaves_the_existing_file_and_no_temporary_file`, `test_a_save_replaces_an_existing_file`, `test_a_save_keeps_the_mode_of_the_file_it_replaces`) are marked `platform` (the mode test is skipped on Windows). A clash list the file omits is derived from the slots' clash flags, and a list it holds is read as written (`test_a_clash_list_the_file_omits_is_derived_from_the_slots_clash_flags`, `test_a_clash_list_the_file_holds_is_read_as_written`).

*Import warnings* (`swi3s_studio.import_notes`; each malformed or edge-case input gives the
expected warning naming the file, and a well-formed input gives none)
- `test_import_warnings_notes.py` — the collector: warnings in the order raised, an exact
  repeat dropped, nested collectors keeping their own, a collector belonging to the thread
  that opened it, and `ImportIssueWarning` through `warnings` with no collector open. An item replaced or removed in the middle of the list is re-indexed (`test_an_item_replaced_or_removed_in_the_middle_is_re_indexed`). `names_listed` lists three names, counts the rest, and cuts each name to the quote limit (`test_names_are_listed_a_few_at_a_time_and_cut_to_the_quote_limit`).
- `test_import_warnings_gui.py` — the Import warnings window: a load whose worker raised
  warnings opens one non-modal window titled with the file and listing each, with the count
  in the status bar and the list on the Session; a clean load opens none; each import gets
  its own window, deleted on close; a failed import propagates its exception and opens no warnings window.
  A large capture's audio that moves to memory after the load, its temporary folder refusing
  a file on the window's thread or another, opens a window naming the capture and the reason,
  counted in the status bar (`test_a_move_to_memory_after_the_load_opens_a_warnings_window`).
- `test_import_warnings_captures.py` — a `.sal` opened as two Links shows its skipped-entry
  warning once (`test_a_sal_opened_as_two_links_shows_its_skipped_entry_warning_once`); the capture readers (`.vcd`, digital CSV, analog CSV, the analog front end, a `.wfm` pair, a `.bin` pair, a `.sal`
  archive, a window cut before the capture): skipped rows and cells, times sorted, rounded
  or rebased, a rate assumed, thresholds defaulted, a window clamped; opening a
  malformed digital CSV through the window opens the Import warnings window. A `.vcd` whose time goes back is refused naming the line of the first time stamp earlier than the one before and both times, a `$comment` block and a vector value's identifier read as no time stamp (`test_a_vcd_whose_time_goes_back_is_refused_naming_the_line_and_the_two_times`). Times that are not finite are skipped and reported in a digital CSV, a `.bin` pair, a v0 `.sal` and an analog capture; a digital CSV rate coarser than its transitions reports the merged edges; a rate below 1 Hz is refused by file. A version-0 channel inside a .sal gets the order, grid, same-sample and begin-time checks of a .bin pair read at the same typed rate (`test_a_sal_v0_channel_reports_what_the_bin_loader_reports_for_the_same_times`, `test_a_sal_v0_window_cuts_a_channel_whose_times_were_out_of_order`, `test_a_sal_v0_reports_transitions_on_one_sample`), and the bytes past a header count damaged low, in the `.bin` pair's words (`test_a_sal_v0_channel_with_a_low_count_reports_the_bytes_past_it_as_a_bin_does`). The v0 `.sal` test compares its notes with the `.bin` loader's, and the window-after-sort test swaps two times inside the window. A digital or analog CSV cell a note quotes is quoted whole up to 60 characters and as its first 59 and an ellipsis past that, as the native config CSV loader quotes one (`test_a_csv_cell_in_a_note_is_quoted_to_sixty_characters`).
- `test_import_warnings_config_csv.py` — a legacy config CSV that lacks a row every v1.73 and v1.74 export writes names it, the per-port ones only when the file has a per-port row (`test_a_legacy_file_cut_off_in_its_per_port_rows_names_the_rows_it_lacks`, `test_a_legacy_file_without_its_interface_rows_names_them`, `test_a_complete_legacy_v1_73_file_names_no_missing_row`). A Visualizer config CSV: the native loader
  (`swi3score.read_config(text).warnings`: a port disabled for its DeviceNumber_REG, a file with no
  DeviceNumber_REG row reading its ports as Device 0 as BusConfig does
  (`test_a_file_with_no_device_number_row_reads_its_ports_as_device_0`), an unreadable cell,
  hex and binary cells read as their values, a row rate with trailing text, a value past the
  last column), the legacy and v2.0 upgrade (the v2.0 upgrade names each non-zero FCP register
  it writes as 0 on a port in FlowMode 0 or 1,
  `test_a_v2_upgrade_reports_the_fcp_registers_it_clears`, and writes a port whose bare
  DeviceNumber_REG is -1 disabled, not as a Manager port,
  `test_a_v2_upgrade_keeps_a_bare_minus_one_off_the_manager`), the CSV handler disabling and
  reporting a port whose DeviceNumber_REG names no device, -1 included, in the native loader's
  words (`test_the_csv_handler_disables_a_port_whose_device_number_names_no_device`) and
  reading a DataPortNumber in 0..31 silently, `BusConfig`, the CSV handler through `viz_engine`
  and the CLI, the Session's construction, whole-capture and region imports (a plain re-decode
  reports nothing), and
  the Import warnings window; a config the app writes has no native warnings (`test_a_config_the_app_writes_has_no_native_warnings`); the native loader names the rows a file lacks on a synthetic CSV (`test_the_native_loader_names_the_rows_a_file_lacks`); text with no config
  field (empty, blank, or only AppVersion and Description) gives one note that every setting
  defaults, from `BusConfig` as from the upgrade. A CDS_TailWidth of 3 (Reserved) is
  kept and reported once, naming the source, by each reader of the per-source tail row —
  `BusConfig.from_csv`, the CSV handler (per-source and scalar `CDS_TailWidth_REG` rows) and
  the native loader (`swi3score.read_config(text).warnings`, per-source and scalar rows), which words it
  character for character as `BusConfig` so one file reports it once — and a legacy `CDS Tail
  Width` of 3 carries to every source and, read through the native route and `BusConfig`, is
  reported once; widths 0..2 report nothing and 4 and above (or below 0) report only the
  register-width note (`test_bus_config_keeps_a_reserved_tail_width_and_reports_it_once`,
  `test_the_csv_handler_keeps_a_reserved_tail_width_and_reports_it_once`,
  `test_the_engine_side_report_names_a_reserved_tail_width_as_bus_config_words_it`,
  `test_the_native_loader_words_a_reserved_tail_width_as_bus_config_does`,

  `test_a_legacy_reserved_tail_width_read_by_the_native_route_is_reported_once`). A port's
  Reserved TailWidth, BitWidth, FCP_BitWidth or FCP_TailWidth 3, or PortMode 1, is kept and
  reported once per field by `BusConfig.from_csv`, the native loader (worded character for
  character as `bus_config.reserved_dp_note`, listing three ports and counting the rest, so a
  file read by both reports it once) and the CSV handler (line-numbered, naming the row a
  repeated field uses); a disabled port, a defined value and a value past the register
  report no Reserved note, and the three readers' tables agree
  (`test_bus_config_keeps_a_reserved_port_value_and_reports_it_once`,
  `test_the_native_loader_words_a_reserved_port_value_as_bus_config_does`,
  `test_the_csv_handler_keeps_a_reserved_port_value_and_reports_it_once`,
  `test_the_csv_handler_names_the_row_it_uses_for_a_repeated_reserved_row`,
  `test_no_reader_reports_a_defined_port_value`,
  `test_a_disabled_port_s_reserved_value_is_reported_by_no_reader`,

  `test_the_reserved_port_values_are_the_same_in_every_engine`). A legacy
  `CDS Guard Enabled` and `CDS Guard Polarity` reach every source in the upgraded rows,
  `BusConfig`, the CSV handler and the native expected registers; a polarity on a disabled
  guard is kept and not reported; a legacy file without guard rows upgrades with every
  source off, and the guard rows change nothing else in the upgraded file; a legacy `CDS/S0
  Handover Width` outside 0..3 is reported (`test_a_legacy_guard_and_polarity_are_carried_to_every_source`,
  `test_a_legacy_guard_reaches_the_native_expected_registers`,
  `test_a_legacy_file_without_guard_rows_upgrades_as_before`,
  `test_a_legacy_handover_width_outside_0_to_3_is_reported`).
- `test_import_warnings_regmap.py` — register maps: both XML importers' reports, a stored map
  read from JSON and the spec map JSON, the bundled maps reading clean, and binding a map in
  the Devices dialog opening the window titled with the file (a cancelled dialog, none). The damaged spec map case also covers an inverted `[3:7]` and an out-of-byte `[9:8]` bit range (3 fields reported). An unrecognised Access is warned about and kept as written; access spellings and a blank access; a DOCTYPE is tolerated and malformed XML raises ValueError naming file and line. A DOCTYPE strip reads a hundred-thousand-declaration input of unterminated DOCTYPEs and has no time bound (`test_a_file_full_of_unterminated_doctypes_is_read_in_linear_time`). A register beyond 32 bits is skipped with a warning in both XML importers. A bit-list `<reset hex>` over a byte or negative is reported and read as no reset, and survives the JSON round trip. A field default wider than its field is reported. A field default that disagrees with its register's default on a bit both know is reported naming the register, the field and both defaults, and the field's default is used, in the field's reset and in its register byte's reset; agreeing defaults and bits either leaves unknown are not reported (`test_a_field_default_disagreeing_with_its_register_default_is_reported_and_used`). A stored map's huge bit index, reset or enum key is reported, not raised, and a huge `name[index]` is a plain name. Per-item warnings list three per kind and count the rest (`test_importers_list_a_few_warnings_of_a_kind_and_count_the_rest`). import_notes de-duplicates per nested collector (`test_a_note_raised_twice_is_collected_once_in_constant_time`). A mixed-access warning clips the access text it echoes (`test_a_mixed_access_warning_clips_the_access_text_it_echoes`).
- `test_import_warnings_workspace.py` — workspaces: keys, types and rows dropped and
  reported, a clean save and reopen and a format-3 file reporting nothing, a cursor that is
  not a sample opening at 0 and a mode that is not text opening in Analysis, each with one
  note, an active Link index outside the Links saved (-1, 2 of 2, 10**6) opening on the first
  with one note (`test_an_active_link_outside_the_links_saved_is_the_first_with_one_note`), and reopening a workspace with invalid values opening one non-modal window titled
  with the workspace file. A saved authoring config's CDS tail width of 3 (Reserved) is kept
  and reported once, naming the source, for a per-source list and for the scalar key; 0..2
  report nothing and 4 and above report only the register-width note
  (`test_a_workspace_authoring_config_keeps_a_reserved_cds_tail_width_and_reports_it_once`),
  and so is an enabled port's Reserved TailWidth, BitWidth, FCP_BitWidth or FCP_TailWidth 3
  or PortMode 1, a disabled port's not reported
  (`test_a_workspace_authoring_config_keeps_a_reserved_port_value_and_reports_it_once`).
  Bookmarks are read by their own form and range-checked (sample 0..2**63-1, index, Link < the Links present; a group or label that is not text does not read, `test_a_bookmark_with_an_unreadable_sample_or_index_is_dropped_and_reported`); scrambler rows are bounded to device -1..11 (-1 the Manager) and a 32-bit port, and so are Evenly Spaced rows, a Manager data port's row saved and read back with no note (`test_a_manager_data_ports_evenly_spaced_stream_is_read_back`); the inclusive limits of the sample, register-override and scrambler rows and of a register map's field bits (7:0) and 32-bit address; a workspace full of Infinity / huge view values opens with each bad entry skipped. Each window-wide entry is noted once: grid rows, TX start row, timeline height and range, the pane Links, Samples, Registers, Statistics, Timing and Audio. A Link's own Commands column widths are noted once per Link. Inclusive limits for the bookmark index (2**31-1), device 11 and the three-entry scrambler row. Row entries that are text or a fraction are dropped, and the rows kept are integers. A time offset outside the signed 64-bit range is 0, with a note, and one at the limit is kept. A format version that is not a whole number is reported. Notes about dropped cursors are full sentences. A saved show_clock, tx_map or tx_persist that is not true or false takes its default, with one note each (`test_saved_window_on_off_settings_read_only_as_true_or_false`). A device key that is not plain decimal text ('01', '+3', '1_0', ' 3', a non-ASCII digit, '-1', '1.0') is dropped with a note, and a device named twice in a file's map, or as a number and as text in memory, keeps the last with a note (`test_a_device_named_twice_keeps_the_last_with_a_note`, `test_a_device_named_as_a_number_and_as_text_keeps_the_last_with_a_note`). Any other setting named twice keeps the last with one note (`test_any_other_setting_named_twice_keeps_the_last_with_one_note`). A scrambler flag reads only as true or false. A nameless Link is named by its position ('Link 2'), and a note names a Link by position alone when its name is that position's default. The rows kept are integers and the scrambler flag a bool, whole-valued fractions included. A save through a symbolic link writes the linked file, keeps its permission bits and leaves a same-named .tmp file alone. An integer outside the range of a floating-point number anywhere in a workspace reads as a number too large and is left out with a note; the rest opens, under any `PYTHONINTMAXSTRDIGITS` (`test_a_hostile_leaf_opens_the_rest`, `test_a_long_integer_opens_from_a_file`). No import warning prints a saved value whole (`test_notes_interpolate_through_the_clip_rule`, `test_apply_survives_every_leaf`). A save refuses a workspace file that is not writable and leaves it (`test_a_save_refuses_a_read_only_workspace_and_leaves_it`). A new file gets the mode the umask gives and the umask is never changed (`test_a_new_workspace_gets_the_mode_the_umask_gives_and_the_umask_is_untouched`). A writable file in a read-only folder is written in place (`test_a_writable_workspace_in_a_read_only_folder_is_written_in_place`). These three are POSIX-only. A Link name that is not text or is blank reads as the position's default with one note (`test_a_link_name_that_is_not_text_or_is_blank_reads_as_the_default_with_a_note`). Links past MAX_WORKSPACE_LINKS (64) are not opened, with a note, and a saved active Link among them falls back to the first (`test_links_past_the_workspace_limit_are_not_opened_and_noted`, `test_the_workspace_link_limit_is_beyond_any_capture`). A save that fails while serializing leaves the previous workspace and no temporary file (`test_a_failed_save_leaves_the_previous_workspace`). A save that fails after its temporary file exists (chmod or replace) leaves the old file and no .tmp (`test_a_save_that_fails_after_its_temporary_file_exists_removes_it`). A save fsyncs before it replaces (`test_a_save_syncs_the_new_file_before_it_replaces_the_old`), and a file system with no sync saves unsynced (`test_a_file_system_with_no_sync_saves_unsynced`). A new workspace in a read-only folder is refused and leaves nothing; POSIX-only (`test_a_new_workspace_in_a_read_only_folder_is_refused_and_leaves_nothing`). A workspace with a UTF-8 byte-order mark opens (`test_a_workspace_with_a_byte_order_mark_opens`). Unread workspace keys are listed three at a time and cut to the quote limit (`test_unread_keys_are_listed_three_at_a_time_and_cut_to_the_quote_limit`).
- `test_import_warnings_timing_settings.py` — Timing Calculator settings and Load Example Settings:
  unknown keys, unknown choices and out-of-range numbers reported; a save and reload of
  a Manager and Peripheral pair of every spec choice into a page set to another pair, reporting no note and restoring both selectors and every value (`test_saved_settings_read_back_unchanged_on_a_pair_of_every_bus_choice`), and a saved Example, reporting none; settings the model cannot evaluate (a threshold beyond the rail) show no margins and the reason, and warn; a clocked launch_mode saved with a SoundWire Manager warns that the analog launch is used. An Example entry with neither a min nor a max is reported with the rows it cannot read, and a key other than min, max and pick in its own note (`test_load_example_reports_entries_with_no_range_and_keys_it_does_not_read`). File ▸ Open Timing Settings reads a file with a UTF-8 byte-order mark, and reports one nested too deep to parse or over 1 MiB in its box (`test_open_timing_settings_reads_a_bom_and_reports_an_unreadable_file`).

*Analysis panes*
- `test_command_statistics.py` — the Statistics pane's expandable per-command groups.
- `test_demo_configs.py` — the demo layouts, and a cursor-aware config export.
- `test_tx_map.py` — the data-line transition raster and its Bus-Grid toggle; on a PHY3 (DLV) capture the raster and the
  persistence summary count rows by the recovered Row Sync Points in each region and light the columns the decoded grid
  occupies plus the CDS column, and a region whose next segment starts past the last clock edge is scanned to the capture end; an FBCSE region's raster lights no cell from the next region's first UI on (`test_tx_raster_stops_at_its_regions_end`).
- `test_grid_dp_colors.py`, `test_grid_label_fields.py` — grid colours key on the config slot;
  per-port cell-label fields, the same labels as the Visualizer's own for every field
  combination, and swatch clicks: a swatch emits its port on the release of a click on it,
  not on the press, and not for a press released off it
  (`test_a_swatch_press_released_elsewhere_emits_nothing`).
- `test_grid_scrambler.py` — the scrambler square: one per scrambled bit column, flush in its own top-left corner and uncovered, for single and wide bits; only the square's interior is sampled, at an exact 3x scale; the source, wide-bit and sink cases.
- `test_port_mode_encoding.py` — DPn_PortMode 0 Normal, 1 Reserved, 2 Test0 (every Channel, TxPresentCh and FCP DRQ bit raw 0), 3 Test1 (raw 1): the register map, the example configs `test_mode_zeros.csv` and `test_mode_ones.csv` carrying PortMode_REG 2 and 3, the swviz `PortMode` enum and `port_mode_bit`, and the native core carrying the mode on every DATA cell. The Test Mode notification compares the bit each mode forces, so Reserved matches Normal (`test_test_mode_mismatch_compares_the_forced_bit`).
- `test_port_mode_encoding_gui.py` — DPn_PortMode in the widgets. The Bus Grid draws every channel bit of a PortMode 2 port as `T0` and of a PortMode 3 port as `T1`, for native and swviz cells (`test_grid_draws_every_channel_bit_at_the_test_mode_level`), and a Normal port's bits by weight (`test_grid_draws_normal_mode_bits_by_weight`). The Port Test Mode dialog writes 2 for Test0 and 3 for Test1; it opens on a different mode so the click must change the value (`test_authoring_dialog_writes_the_spec_value`). `test_authoring_dialog_reopens_with_the_stored_mode_highlighted` asserts the highlighted button per stored mode, with Reserved (1) shown as Normal.
- `test_grid_view_merge.py` — the Bus Grid merge rule and cell labels. Two adjacent cells merge only with the same slot, data port and device. Past those, a guard, tail, S0/S1 or handover ignores channel, sample and bit (`test_system_slots_ignore_channel_sample_and_bit_but_need_the_same_slot_port_and_device`, which also refuses another data port); a data-ish cell also needs the same channel and sample, and the same bit when the Bit field is shown. A data label shows its Sample/Channel/Bit fields, with T0 for a port in PortMode 2 (Test0) and T1 in PortMode 3 (Test1), and ' xN' for a merged run only when the Bit field is shown. TxP and DRQ labels are fixed, and a merged S0/S1 run reads 'S0 xN' / 'S1 xN'. The channel/sample and bit rules hold for data, TxPresent and DRQ cells alike. A clash X over a CDS column widened for its flags line spans that column's width (`test_a_clash_over_a_widened_cds_column_spans_the_columns_width`). A Manager-owned data port (device -1) on the decoded grid is coloured, keyed with a swatch labelled `Mgr·DP<n>`, and counted for channels (`test_a_manager_data_port_is_coloured_and_keyed_on_the_decoded_grid`). The Manager's and the all-devices sentinel's data ports take colours of their own, not Device 0's (`test_a_manager_port_has_a_colour_of_its_own_beside_the_same_number_on_device_0`).
- `test_raw_view.py` — Raw Capture pane regressions, including a stopped line drawing its
  true level at every zoom and scroll (the zoomed-out edge reduction, on uint64 edges) and
  that reduction allocating by its slots, never a float64 copy of the window (tracemalloc). A lane with no sampled bits in the window shows no `CHn` labels while another lane still draws (`test_a_lane_with_no_marks_in_the_window_shows_no_channel_labels`). A theme switch recolours the DLV recovered-clock trace (`test_retheme_recolours_the_recovered_clock_trace`). A click in the pad past the capture end seeks to its last sample, and a click on an axis seeks nowhere (`test_a_click_in_the_pad_past_the_end_seeks_to_the_last_sample`, `test_a_click_on_an_axis_seeks_nowhere`).
- `test_sample_view_gui.py` — the Decoded-Samples window: bounded, extends at either end,
  drives the cursor. The selected sample is the top row of the table (`test_the_selected_sample_is_the_top_row`).
- `test_eye_view.py` — the Timing (eye) view's colour-key toggles and its per-Link cache. The View Worst UI list ranks by the smaller of setup and hold, then by time, keeping the 500 smallest. The x ticks step by 1/2/5·10ⁿ from 0 to the end, and the count ticks are decades up to the one above the count (k/M labels). A theme switch keeps a side's wheel zoom, shown or hidden (`test_a_theme_switch_keeps_the_zoom_of_a_side`).
- `test_wake_resync_guess.py` — a wake the decode runs through, over a generated family
  (PHY1/2/3, a Warm or a Cold Start part after a stop of 0.2 or 1.1 ms, lead-ins from the
  demo's start or late in its last configuration region, wake counts in and out of spec):
  where no command of the part is lost, no `resync` guess kept a framing; on a PHY1 or PHY2
  Warm Start after a stop under 1 ms, or a PHY3 Warm Start, that loses commands, a `resync`
  (or the commit's `re-detect`) guess says so
  (`test_a_wake_records_a_resync_guess_only_where_its_commands_are_lost`). A Warm Start
  after a 1.1 ms stop that wakes at a count its part does not run, on PHY3 or as a PHY2
  second Warm Start, with no command of its part beginning within 4096 rows, records its
  framing once, before the restart's first row; the PHY1 and lone PHY2 shapes decode a
  command inside the interval and are a stated limit
  (`test_a_restart_whose_commands_fail_to_decode_records_its_framing`). The same holds for
  a Warm Start part longer than the leading window, after a stop of 0.2, 0.9 or 1.1 ms, whose
  losses the watchdog's resyncs meet
  (`test_a_long_wake_records_a_resync_guess_only_where_its_commands_are_lost`). A lossy PHY1 or
  PHY2 Warm Start followed 3 ms later by a Cold Start, a Warm Start or a clock resume keeps the
  guess the Warm Start alone records
  (`test_a_later_bring_up_keeps_the_guess_of_a_lossy_wake_before_it`).
- `test_link_restart.py` — a Link brought up again after its clock stopped (synthetic
  captures: demos joined with a stop between, the first shorter than the decoder's leading
  window). Finding them: every bring-up, three in a row, after a short idle (the stop being
  the Bus Reset itself), with the link control on the data line, in a capture that starts in
  audio mode, none anywhere; the later search taking the caller's validated first bring-up
  (searching from its audio start, or the capture's start when it has none), as the Session
  does; a first bring-up rejected as a phantom reopens the later search from the capture's start (`test_a_rejected_first_bring_up_reopens_the_later_search`); audio after a stop, and a bursty line, read as none; the gap
  search chunked, and run once per capture however many decodes ask for the clock resumes
  (`test_the_clock_stops_are_found_once_per_capture`); the count of CRC-valid commands in a
  range equal to a scan and built once per decode
  (`test_the_valid_command_count_matches_a_scan_and_is_built_once_per_decode`); a Warm Start
  framed at the NumColumns the capture committed before the stop, not at the bring-up's
  Safe-Lock count (`test_a_warm_start_frames_at_the_count_the_capture_committed`), and, with
  none committed, at the count before the stop with a `warm-start` guess
  (`test_a_warm_start_with_no_committed_count_keeps_the_count_before_the_stop`); a Warm Start
  after an SSCR whose SSP the stop pre-empted (`test_warm_start_commit.py`); the four tests
  whose second part wakes at its Safe-Lock count after a Warm Start are strict xfails until
  their fixtures wake at the committed count; a detected Warm Start inheriting the PHY, a later Cold Start with an
  unrecognised PHY naming none. A Warm Start after a PHY3 Cold Start lists no Man_tPhyStart, as
  that Cold Start lists none, and one after PHY2 lists it (`test_a_warm_start_after_a_phy3_cold_start_lists_no_man_tphystart`). The decode: restarting at the second Cold Start as the
  second demo alone decodes, at the first audio edge after PhyStart; nothing (audio,
  commands, bit samples, the windowed bit-sample replay) decoded while the Link is inactive;
  a Warm Start putting unchanged ports on the new Column-0 phase; restart points merged,
  sorted and range-checked; a restart in the first UIs; a pin on the section an
  out-of-phase resume opens outranking the count it detects, with a config CSV as without one (`test_a_pin_on_the_section_a_resume_opens_outranks_a_config_csv`); a DLV
  clock pause opening no region and decoding as the capture without it (`test_a_dlv_clock_pause_is_not_a_resume`); a clean pause near the end of the
  capture leaving the UI and row rates (`test_a_clean_pause_leaves_the_measured_clock_rate`); an FBCSE stop mid-row keeping that
  row's number and the restart's first row opening the next (`test_an_fbcse_restart_opens_the_row_after_the_one_the_stop_cut_short`); on PHY1, PHY2 and
  PHY3, the samples from the stop to the restart's first Row Sync Point in the old section, its
  index and column count, with a what-if on the restart's section applying from that Row Sync
  Point only (`test_a_restart_bring_up_stays_in_the_old_section`). DLV: the recovered clock locking
  again so the second part decodes as the demo alone (commands, segments, audio), rows
  numbered by their Row Syncs across the restart, nothing decoded while inactive, the
  stretch skipped and its samples mapping to the restart's UI, the windowed bit-sample
  replay following the restart (exact from the row the stop cut short on and from further back, on an analyzer
  clock 3% off nominal), every Column-0 sample of the restarted Link on a clock 3% off nominal
  the demo alone's, its first rows included
  (`test_a_dlv_restart_off_nominal_rate_samples_as_the_demo_alone`), the CDS symbols after
  it, a Warm Start keeping the registers, the
  Safe-Lock count under a config CSV; a bring-up of the other PHY family (FBCSE to DLV and
  back) followed by no restart. A paused clock's phantom Warm Start dropped by the decode.
  The registers reset at the Bus Reset (the restart row's section agreeing), a config CSV
  keeping its ports through a Cold Start, a whole CSV's register state reseeded at a Cold
  Start so a port the link before it enabled and the CSV leaves off does not run after it,
  on PHY1 and PHY2, a device-0 port or other devices' ports surviving, cut after the later
  link's first commit and at its end, the decode equal to the later link alone under the CSV
  and to the exported config (`test_a_cold_start_reseeds_a_whole_csv_s_register_state`),
  decode_capture decoding as Session does, and the
  window: Timeline labels and Bus Grid overlays for Cold and Warm restarts and a mid-stream
  capture's, and the Registers PHY block following the cursor. After a short idle the Link
  is inactive from its last audio-mode edge. A clock pause with no bring-up: in phase,
  decoded on as without it (every command, segment and audio sample); a pause with no CRC-valid command after it keeps the phase on any column of the row, at column steps 0, 2 and 4 (`test_a_clean_pause_with_no_command_after_it_keeps_the_phase`); out of phase, framed
  afresh and decoded as the joined demo alone; none found inside a start sequence. No Timing region holds the later bring-up's clock stop to audio start, and no margin in any region exceeds its UI plus one sample (`test_no_timing_region_holds_a_later_bring_up_and_every_margin_is_within_a_ui`).
- `test_register_filter.py` — the Registers pane's colour key as a filter by provenance
  (Cold Reset, Bus Write, Bus Read, CSV Import, Manual Edit): each category alone, Cold
  Reset off leaving only what something set, NEXT and CURR on their own provenance, a CSV
  compare as its own category, empty blocks hidden, the filter outliving a cursor-move
  rebuild, a block closed while filtering staying closed through one, opens and closes
  made while filtering given back, blocks kept by id across a title change, Peripheral
  Registers left closed, a filter that leaves nothing saying so, the entries as keyboard
  and accessible toggles (Space / Enter / Return, name, checked state, tooltip), and the
  workspace keeping the filter and the open blocks by id (titles still read). The Registers column widths are saved by title, put back over the defaults, kept through a rebuild, and bad entries are ignored (`test_a_workspace_keeps_the_column_widths_by_title`); with none saved they are `RegisterView.DEFAULT_WIDTHS`, 258/63/52/407 (`test_the_default_column_widths`).
- `test_audio_gap_render.py`, `test_audio_playhead.py` — no waveform drawn across undecoded
  gaps; the play-head sweep over streams of different lengths. A click on an Audio track's amplitude axis seeks nowhere, and a click in the data area seeks inside the capture (`test_a_click_on_the_amplitude_axis_seeks_nowhere_and_one_in_the_data_area_stays_in_the_capture`), and in a view widened past the capture (All Links) a click beyond either end seeks to the first or last sample (`test_a_click_past_the_capture_in_a_widened_view_seeks_to_its_first_and_last_sample`).
- `test_transport_reference.py` — over the transport family (`tests/transport_cases.py`:
  the generated families of `test_audio_transport.py`, the packet-fed and random-delivery
  flow sources, the flow-control demo's flow ports, and the wider flow-controlled field of
  `tests/flow_schedules.py`: packet-fed, per-sample, random-delivery, long-packet and
  declining sources with losses, clock stops and changes of the row period), every
  case that `tests/fixtures/transport_reference_outcomes.json` marks as read right (gaps and
  rate, by the oracle) by a reference build reads right here
  (`test_a_case_the_reference_reads_right_reads_right`), every flow-controlled case reads
  the gaps that build read (`tests/fixtures/transport_reference_gaps.json`,
  `test_a_flow_controlled_case_reads_the_reference_gaps`), and the fixtures name every case
  (`test_the_fixtures_name_every_case`).
- `test_audio_transport.py` — a port channel's transport reading (`store.transport`, through
  `AudioStore`), over streams generated by `tests/audio_streams.py`, whose in-interval layouts
  include the core's reference slot grid (`grid_from_config`): in-row, multi-row and reference
  layouts × Interval × skips none, 147/160, 1/2, 3/4, 13/160 and 1/4. A dropout-free stream
  has no gap and its step is within the bound of the schedule's
  (`test_dropout_free_stream_has_no_gaps`); whole-interval dropouts of 1–1000 intervals are
  gaps exactly when they skip more than twice the unit (`test_gaps_are_exactly_the_dropouts`);
  a clock stop is a gap iff it adds more than 2U rows of time (`test_clock_stop_is_a_gap`); frozen rows give no false gap inside them and a dropout inside
  is found (`test_frozen_rows_dropout_is_a_gap`); idle bursts are gaps
  (`test_idle_bursts_are_gaps`); a per-sample flow source's dropouts of 40 or 400 transports
  are gaps and out of its rate, none of 5–20 is read, and no gap is false
  (`test_flow_dropouts_are_gaps_and_out_of_rate`); on a flow port a step is a gap and a
  dropout iff it exceeds 32 times the average step (the median of the block averages, over
  consecutive blocks of b = (n − 1) // 16 steps held to 1..64, the last partial block
  dropped), over steady, clock-stopped,
  frozen, packet-fed, random-delivery and 2- to 1025-sample streams with losses in the first
  and last block, a loss of 30 not read and one of 32 read, a step of exactly 32 average
  steps not read, and a 96-sample packet-fed stream whose loss reads by blocks of 5 steps,
  not 6 (`test_a_flow_port_reads_a_gap_iff_a_step_exceeds_32_average_steps`), and one whose average
  step is 0 has none (`test_a_flow_port_whose_steps_take_no_time_has_no_gap`); a loss recurring with the
  source's delivery reads as a slower source
  (`test_a_loss_after_every_eight_samples_reads_as_a_slower_source`); an unmeasurable
  step leaves the rate unknown (`test_unmeasurable_rate_is_unknown`); a verified rate is
  kept and a measured one is the capture rate over the step, with its one note
  (`test_a_measured_rate_and_its_note`,
  `test_one_interval_drop_reads_as_skip_and_is_reported`); a port's rate pools its channels;
  Evenly Spaced respaces a grouped stream and draws no sample inside a gap; on the PHY1, PHY2
  and flow-control demos every verified port measures within the bound from the decoder's
  own transport rows, and the flow-control demo reads no dropout on any port and no note
  names one (`test_the_flow_demo_reads_no_dropouts`); a flow source fed in 10 ms packets at
  44.1 kHz reads its pauses and a loss as dropouts and the note counts each one
  (`test_every_flow_dropout_is_counted_in_the_note`); a two-channel flow port with one loss
  says 1 dropout over 2 runs, counted once for the port
  (`test_a_flow_ports_note_counts_its_dropouts_and_runs_once_for_all_its_channels`); an 8 kHz
  source in 10 ms packets on a 96 kHz port reads its pauses as dropouts and its burst rate,
  about 96 kHz (`test_a_source_in_packets_reads_its_burst_rate`); a flow port with dropouts and no
  measurable rate (16 packets, each at one capture position; one dropout on a capture of
  unknown rate) says both in its note, in the plural or singular
  (`test_a_flow_port_with_dropouts_and_no_measurable_step_says_both`); a flow port where no
  run holds two interval starts (rows frozen throughout, two samples, four with a gap in the
  middle; 31 cases) measures its rate over its samples' spans
  (`test_a_flow_port_with_no_two_interval_starts_in_a_run_measures_its_sample_span`), and one
  of one sample, or of samples that take no time, measures none
  (`test_a_flow_port_with_no_sample_span_has_no_rate`). The rule's edges: an
  interval that shortens mid-channel reads no gap (`test_a_unit_that_falls_reads_no_gap`); two
  clock stops one or two steps apart are two gaps (`test_clock_stops_close_together_are_each_a_gap`);
  a stop in the channel's first interval is a gap (`test_a_clock_stop_in_the_first_interval_is_a_gap`);
  a step inside an interval is a gap iff its time exceeds 3U rows plus the ends' jitter
  (`test_an_advance_0_step_is_a_gap_past_3_units`); a row period that grows to 3, 4 or 8
  times or shrinks to a quarter or an eighth mid-channel reads no gap
  (`test_a_row_period_change_reads_no_gap`); three clock stops at interval starts +0/+1/+2,
  +0/+1/+3, +0/+2/+4 or +0/+3/+5 are three gaps (`test_three_clock_stops_close_together_are_each_a_gap`);
  4, 5, 8 or 16 clock stops in consecutive intervals are each a gap at any block size, with
  the schedule's step exactly (`test_clock_stops_in_consecutive_intervals_are_each_a_gap`), and
  seventeen intervals at four times the row period read as a change of period, no gap
  (`test_a_longer_stretch_at_a_longer_row_period_is_a_change_of_period`);
  17, 20 or 40 consecutive clock stops on a port that is not flow-controlled are one stretch
  read at a longer period and back, named once in the import warning, with no gap and every
  interval start counted (`test_a_stretch_read_at_a_longer_period_and_back_is_noted_once`), while
  up to sixteen stops, read as stops (`test_clock_stops_read_as_stops_are_not_noted`), a lasting
  change to four times or a quarter of the period
  (`test_a_lasting_change_of_period_is_not_noted`), four times the period followed by a lasting
  change to twice, 1.5 or 0.6 times it, never back to the old period
  (`test_a_change_of_period_that_never_returns_to_the_old_one_is_not_noted`), and a
  flow-controlled port with forty stops
  (`test_a_flow_port_with_a_long_stretch_of_stops_is_not_noted`) give none; a change to 2.01 to
  four times the period for 17, 40 or 1000 intervals and back is one stretch, at one or 64 rows
  per interval (`test_a_change_of_period_that_returns_to_the_old_one_is_noted`);
  with clock stops in seventeen of every 32 intervals, or at random in 55 % of 200 (two seeds),
  every stop read as schedule lies in a stretch of `crowded`, each stretch holds stops and the
  capture has at most two notes
  (`test_every_crowded_stop_read_as_schedule_lies_in_a_named_stretch`); 17, 20 or 40
  consecutive stops followed by stops in two of every three or three of every four intervals
  leave every stop read as schedule in a stretch of `returns` or `crowded`, no stretch of
  `crowded` overlapping one of `returns`, one of each and two notes
  (`test_a_stretch_read_at_a_longer_period_then_crowded_stops_names_every_misread_stop`);
  the reading is the same at blocks of 1 to 1023 samples (`test_the_reading_does_not_depend_on_the_block`).
  The same transport captured 2, 3 or 10 times faster reads the same gaps, a step scaled
  alike and the same rate (`test_scaling_the_capture_rate_scales_the_times`).
- `test_bookmark_snap.py` — a bookmark's hit tolerance is half the samples per UI and 1
  where the UI rate is 0, missing, NaN, infinite or negative
  (`test_the_tolerance_is_one_sample_where_the_ui_rate_gives_none`); a dragged bookmark lands
  on the nearest UI boundary, the earlier of two as near, the boundaries read from the clock
  edges or, in exact rationals by the recovered clock's UI rule, the DLV row log, the last
  UI's closing edge among them, each at most the capture's last sample, at, near and past the
  last edge, on PHY2, a cut PHY1, tied-edge PHY1 and PHY2, PHY3, four resampled PHY3 captures
  (cold start and join, 245.76 and 491.52 MHz, ±100 ppm) and a DLV capture whose last UI
  closes past its last sample
  (`test_a_dragged_bookmark_snaps_to_the_nearer_ui_boundary`); a bookmark dragged midway
  between two UI boundaries lands on the earlier, on PHY2 and PHY3
  (`test_a_bookmark_midway_between_two_boundaries_snaps_to_the_earlier`).
- `test_bookmarks.py`, `test_bookmarks_gui.py` — A1/A2 pairing and deltas; Ctrl+B, the
  Cursors pane, propagation and drag with edge snapping; the earliest incomplete group is the one paired, the `remove_at` tolerance boundary, a tolerance of 0 removing only a bookmark at the sample itself, and a JSON boolean is not a sample; each bookmark item is read by its own form, numeric fields with int() and other item forms skipped (`test_bookmarks_read_each_item_by_its_own_form`); a pair lists its members left to right whichever was placed first, and after a drag (`test_a_pair_lists_its_members_left_to_right_whichever_was_placed_first`). Removing a pair's first member and adding again places that member, not a second A2 (`test_removing_the_first_member_reopens_its_index_for_the_next_add`).
- `test_window_authoring.py` — the Bus Visualizer authoring through the window: a burst of
  edits redraws the authored grid once after the debounce; an activated notification redraws
  at once; Reset puts the default config in the panel; the init config loads from
  `$SWI3S_INIT_CSV` and falls back to the demo config when it cannot be read; Open
  Visualizer CSV switches to the Bus Visualizer and loads the file, and one that cannot be
  read is reported with the panel kept; Save writes the panel's config; the panel's Load,
  Save and Export JSON requests open the window's file dialogs; Compare with Visualizer asks
  for a capture, and compares the panel's config, as a CSV, in the Bus Analyzer.
- `test_window_bookmarks.py` — the window's cursors through the window: the Cursors menu's
  four items and keys; a toggle with no capture does nothing; each toggle's status names the
  cursor dropped or the count left; a toggle within half a UI removes and one beyond adds;
  Next and Previous wrap in sample order and leave the playhead with no cursor; Clear empties
  every pane; the Cursors pane's rows for a lone cursor and a pair, with its deltas; a drag
  moves live, snaps to a clock edge on release with the playhead following, and an unknown
  label moves nothing; a drag in the Capture pane moves the cursor.
- `test_window_locate.py` — Locate Sub-Capture through the window (a result cut by the match limit says how many were found and how many are marked, `test_a_result_cut_by_the_match_limit_says_so_in_the_box_and_the_status`): a slice of the open
  capture is found and each match marked with a "Sub i/N  score=…" cursor on the Link
  searched, the status naming the count and file and the box having no icon, the search's
  state cleared after; no match marks the best candidate and says how close it was, or
  places nothing when there is no candidate; results for a capture no longer open are
  discarded and a result already handled is not handled again; with no capture it asks for
  one, and a cancelled file picker or reference dialog, or a file that is not a capture,
  starts no search; a result delivered while the window closes places nothing.
- `test_locate_gui.py` — Locate Sub-Capture progress and teardown (a dialog torn down under
  nested progress ticks deleted only after the outermost one returns), the reference read off
  the GUI thread, an unreadable reference reported, and a CSV reference read at the rate
  typed in Locate's dialog (`test_locate_reads_a_csv_reference_at_the_rate_typed`).
- `test_copyable.py` — ⌘/Ctrl+C copies the read-only views as TSV; rows of two tree blocks
  sharing a row number are a line each, in tree order.
- `test_theme.py` — the dark/light palette and a live theme switch; the Filter Expression
  dialog is drawn on the frame background of the theme it opens in and of each theme
  switched to (`test_the_filter_expression_dialog_follows_a_live_switch`); after a live switch
  the Timing page's negative margins are the new palette's red and its positive ones its
  diagram margin green (`test_the_timing_page_follows_a_live_switch`); `legible_text_color`
  gives every trace, data-port and capture colour of both palettes at least
  `TEXT_ON_DATA_CONTRAST` (3.2):1 on each theme background, in its hue within 3 degrees,
  darker on a light background and lighter on a dark one and no further than the floor needs
  (`test_text_in_a_data_colour_reads_on_each_background_in_the_same_hue`), and returns a
  colour that already has it as it is (`test_a_colour_with_enough_contrast_is_returned_unchanged`).
- `test_plot_widgets.py` — `XWheelViewBox`: a horizontal wheel pans X by 15 % of the view per
  notch, either way, with Y left alone and the event accepted; a vertical one zooms X about
  the pointer; an event with no orientation zooms as a vertical one; every Audio and Capture
  plot of a loaded capture draws in one and pans with a horizontal wheel.
- `test_window_theme.py` — the window's appearance through the window: View ▸ Appearance's
  three exclusive items with the saved one checked; a switch saves the choice and re-applies
  the chrome's stylesheets, rethemes every colour-caching view and dock title bar and redraws
  the authored and decoded grids, keeping the cursor and capture; an OS scheme change is
  followed only under Follow System and never by a closed window, while an open one beside
  it still follows; Preferences re-styles only on OK.
- `test_line_palette.py` — every line colour clears 3:1 on its theme's plot background;
  the line palette keeps the grid fills' hues and stays as distinct; panes read the palette
  at use, so a light launch and a live switch recolour waveforms and bookmark lines; the
  audio channel labels clear 3:1 on the rendered channel list, read right of their
  indicators, started in either theme and after a live switch, in the legible shade of their
  trace's colour while the trace's pen keeps the colour
  (`test_the_audio_channel_labels_read_at_3_to_1_and_the_traces_keep_their_colour`); the
  light theme's plot gridlines are at least as visible as the dark theme's; the authoring
  panel's DP name chips take the grid's palette, which is defined once.
- `test_bottom_all_links.py` — All Links in the bottom group: Capture, Audio, CDS and
  Samples lanes each bound to their own Link (capture, audio, symbol and sample windows,
  bookmarks, stream colours); one global time across the lanes (ranges, axis labels and
  Time columns moved by each Link's offset); seeks, drags, picks and touches in a lane act
  on its Link, and a pick does not re-window its own lane; one lane plays at a time; the
  Timing lanes (each its own Link's, in flavour colours, the single pane's measurement, a
  worst-UI jump to its Link); lanes of different lengths share one window and its ticks;
  the picker and menu entry; leaving, one Link left, and a middle Link's removal. A row clicked in Link 1's CDS or Samples lane while Commands shows Link 2 selects Link 2's command in effect at that instant through Commands' own model, with no Qt 'wrong model' warning (`test_a_lane_click_selects_the_command_in_effect_on_the_commands_link`). A lane made after Audio ▸ Playback Output Device or Bit Depth was chosen plays with that device and depth (`test_a_new_audio_lane_plays_with_the_panes_device_and_depth`). A Link added while All Links is on gets a lane bound to it, its Capture and Audio showing that Link (`test_a_link_added_in_all_links_gets_a_bound_lane`).
- `test_probe.py` — a v0 `.sal` probe names its pair's end times in the order a load names
  them (`test_a_sal_probe_names_the_v0_end_times_in_the_order_its_load_names_them`), and a
  digital CSV probe notes a scan or a length it cannot read
  (`test_a_csv_probe_says_what_it_cannot_read`); what Open Capture's probe reports for each format before decoding
  (channels and edge counts, the rate the loader will use, the length, windowed or read
  whole, the cost), what it refuses (one `.wfm`, two captures, a config CSV, a legacy v1.73/v1.74
  config CSV: `test_a_legacy_visualizer_config_csv_is_not_a_capture`, `test_looks_like_config_reads_the_first_field_of_each_row`), each Link of a `.sal`
  priced by the loader's model of its own two channels and the dialog summing the Links
  (`test_each_link_of_a_sal_is_priced_by_its_own_two_channels`), an analog CSV
  with no TIME header refused within its preamble's bounds, a digital CSV header ending in a
  comma counted as the loader reads it, and that every
  format decodes a window, records it, and reopens it from the workspace source.
  A VCD signal with no change counts 0 edges; a csv that is not a capture is refused with a ValueError naming the file. A digital CSV's duration is in seconds whatever its time unit: Time [s], [ms], [us], [ns] and [ps] each give the loaded capture's (`test_a_digital_csv_duration_is_in_seconds_whatever_its_time_unit`), and a byte-order mark probes as a file without one (`test_a_digital_csv_with_a_byte_order_mark_probes_as_one_without`).
- `test_open_capture_dialog.py` — the Open Capture dialog: a digital CSV whose times give no rate opens at the rate typed in its rate box (`test_a_csv_whose_times_give_no_rate_opens_at_a_typed_rate`); a guessed CSV shows *(a guess)*, opens at the guess with its note when the box is left at *read from the times*, and at a typed rate otherwise, and the source saves how its rate was decided, typed or guessed (`test_a_guessed_csv_opens_at_its_guess_or_a_typed_rate`); a CSV read at a coarser grid with the divisor note offers the box too, and opens at the rate read or at a typed 12.288 MHz (`test_a_csv_read_at_a_coarser_grid_offers_the_rate_box`); a typed 6.25 GHz or 20 GHz reaches the loader exactly (`test_the_rate_box_takes_a_rate_above_2_ghz_exactly`), and a digit past the readers' limit is refused with the limit in the tooltip (`test_the_rate_box_refuses_a_rate_past_the_readers_limit_and_names_it`); a `.sal` whose headers disagree with no rate in meta.json asks for the rate, opens at the rate typed, and is refused naming each header's rate when opened with none (`test_a_sal_whose_headers_disagree_with_no_meta_rate_asks_for_the_rate`); a box that requires a rate shows its minimum as 1, not *read from the times*; defaults (busiest clock with a
  quiet data line, Link names continuing the open ones when adding), rows, what keeps Open
  greyed out, the window's live length and cost and the fitting default, the request it
  returns (names, pairs, window, offset, thresholds, auto-orientation), a `.bin` without a
  rate; Open Capture loading what it asked for (a named window, an added Link at its offset,
  analog channels and thresholds, cancel, a non-capture); Locate Sub-Capture's reference
  form and its search. Locate's reference loader refuses a .wfm pair that is not one acquisition (`test_locate_refuses_a_wfm_reference_whose_files_do_not_share_a_time_base`). An analog threshold that is not a number is refused with "give each as a number of volts" (`test_an_analog_threshold_that_is_not_a_number_asks_for_volts`).
- `test_menus.py` — Mode first; each mode's menu bar and File items exactly; File survives
  mode switches (QMenu.clear() deletes borrowed actions); a mode switch names the mode in the
  status bar as the Mode menu does; the shortcuts help lists ← / → and ⌘← / ⌘→ under the
  focused Timeline, where they act, and the Timing Calculator's group in Timing mode only; ⌘O / ⌘S on the current mode's
  pair and no key, an alternate spelling included, on two live actions with two Links loaded (`test_no_key_names_two_live_actions`); the Analyzer's menus hidden and disabled elsewhere;
  capture items wait for a capture, submenus and their items included, at the start and
  after a mode switch (enabling a menu re-enables its submenus), and with no capture only
  what opens files, sets preferences or arranges the window is offered; with one, every
  capture item is, but those with a rule of their own; Decode / Devices / Audio contents; Help's guide and
  About; no Add Link item in any menu of any mode, no Links menu, with its items where they went (View ▸ Links with its shortcuts,
  Align in Cursors, a Link's label menu acting on that Link).
  The User Guide is found in an installed layout and closes with the window; every menu is walked in every mode. In each mode, the Keyboard Shortcuts help lists every shortcut that works there: each reachable menu item's key, and each enabled pane key on a shown pane. The all-menu walk fails if it reaches no Quit item or fewer than 100 items, and leaves the window in the mode it was in.
- `test_pane_chrome.py` — no Capture/Audio axis titles; Audio's -1/0/+1 and zoomed-extreme
  Y labels survive pyqtgraph's culling with the grid on; every Link picker's chevron (and
  that the spec ships it); a tree section's arrow in its heading's colour, on the selection
  fill when selected; the Link-name column's width; View's way to the waveform
  preferences; no stale channel checkboxes after a rebind.
- `test_pane_tabs.py` — tabbed panes show their group's tabs in the title row, in the dock
  area's order with the front pane selected; the dock area's own tab bars take no height; a
  click on a tab brings its pane forward; a closed pane leaves the tabs, and a pane alone
  shows its title.
- `test_platform_metrics.py` — widgets sized from the platform's own metrics: a buttonless
  spin box keeps an edit field wide enough for its value under the Timing stylesheet, the Bus
  Visualizer's buttons are as wide as their labels (one width for the column), and bus grid
  text is centred vertically on its capitals.
- `test_screenshot_checks.py` — `tools/screenshots.py`'s fault checks on synthetic cases: a
  pane in the wrong theme's background, faint text and text not drawn at all, a button or line
  edit narrower than its text, a widget whose tone after a switch is not a started window's;
  a glyph button and a word-wrapped label are not clipped; a check box or radio button's label is read to the right of its indicator, so a faint label is flagged beside a strong indicator (`test_a_faint_label_beside_a_strong_indicator_is_flagged`); a disabled, hidden, empty or partly shown widget is not read (`test_a_widget_that_is_disabled_hidden_or_partly_shown_is_not_read`), and `check_window` reports faint and clipped text and passes a legible, fitting button (`test_check_window_flags_faint_text_and_a_clipped_button`); render() renders every mode and
  every dialog in `DIALOGS` (Filter Expression, Open Capture, Export Capture, Export Audio, Preferences, Devices) in each state, and removes its temporary settings directory and names an explicit QT_QPA_PLATFORM it does not use (the render test is parametrized over forced and native platforms, each with a differing, equal or unset QT_QPA_PLATFORM, asserting the note, the clearing, or no note). The contact sheet orders each state by its place in `_STATES` (`test_the_contact_sheet_orders_every_state`); an image the sheet cannot read and a sheet that cannot be written are findings (`test_a_contact_sheet_that_cannot_be_written_or_an_image_it_cannot_read_is_a_finding`); the render test restores the theme, application palette and stylesheet it changed.
- `test_grid_group.py` — the Bus Grid's own pane group: every way in to the grid (cursor,
  toolbar, TX map, scroll, raise, theme, compare, its menu actions) draws the grid's Link
  while another is active, and a layout saved before the split puts it on the bottom's.
- `test_diagram_style.py` — the Timing Diagrams drawing settings (`ui/diagram_style.py`) and
  their Preferences tab (`ui/diagram_style_page.py`): every default is the value of record
  (`_RECORD_VALUES`, `_RECORD_COLORS`, held by hand: most weights and sizes whole px at the page's
  18 px diagram font) and the defaults draw only the pens of
  record over diagrams that draw every element (`_DRAWS_ALL`); every colour, weight, dash,
  size and font setting changes the rendered image of one of them; a colour is per
  theme (a dark choice is not on a light export); each data edge, in the term diagram of
  every term and the whole view of the contention legs, PM_setup_ho, MP_setup_ho and
  keeper_Per, is drawn in its driving device's colour at every pin, a contention leg's two
  devices in two colours and a released level dotted in the releaser's
  (`test_a_data_edge_is_drawn_in_its_driving_devices_colour`); every turn-on names the device that last drove the wire, the other device on a handover leg and the releaser on contention, and the undriven stretch before it is dotted in that device's colour in every term diagram and the whole view (`test_a_turn_ons_undriven_stretch_is_in_the_last_drivers_colour`); the three driver colours have
  swatches in both themes, are stored and read back, and survive an export and import, their
  six defaults distinct (`test_the_driver_colours_have_swatches_in_both_themes_and_round_trip`);
  settings persist, a default is stored as
  unset and a malformed stored value falls back; View ▸ Diagram Colors, Lines and Fonts… is the
  Timing Calculator's and opens the tab; an edit redraws the open diagram at once, OK stores it
  and Cancel restores the stored settings; Reset to Defaults resets the tab shown; a colour
  below 3:1 is flagged and no default is; a spin box shows px and stores a fraction of the line
  height; Export / Import Settings round-trip every setting, a malformed file's entries are
  import warnings in an Import warnings window and a file that is not settings is refused; the
  margin band's opacity, the not-maximized scale and the flight connector's colour, weight and
  dash are no settings and have no row on the tab, and a stored or imported `margin.band`,
  `unmax_scale` or `connector` colour, weight or dash is dropped with no warning, the rest
  read as before (`test_a_retired_setting_is_dropped_without_a_warning`); the fixed
  not-maximized scale, `REDUCED_SCALE` 0.7, applies only while the diagram is not maximized; with larger fonts and
  heavier lines no text overlaps another or a line, over the sweep's `cover` pairs stacked at
  380 and 900 px and over every leg drawn whole at 380 px.
- `test_waveform_prefs.py` — line colours resolve override → preference → default, per
  theme; settings persist and a malformed one falls back; the Preferences dialog (low-
  contrast flag, reset, swatch pick, cancel); the Audio pane's per-stream Color… reaching
  Audio, Capture and Samples for one Link and one theme, and its workspace round trip.

*Authoring model (swviz)*
- `test_validators.py` — the DataPort validator's flow-control-port row fit (direction-aware),
  wide-bit straddle (partial trailing group), range checks and TxPresent drive length, and
  `BusModelBuilder` building partial and oversized channel groups. Outside SRI a spaced
  pattern shorter than its window is checked for its tail after its last channel group, as
  the engine places it
  (`test_a_spaced_pattern_shorter_than_its_window_ends_where_its_last_group_does`), its
  length counting the gaps and the trailing group. A port with a guard and a tail needs
  1 + TailWidth columns after its data, the guard placed first
  (`test_a_guard_and_a_tail_together_must_fit_after_the_data`).
  A TxP UI counts in the wide-bit straddle check; an odd column count is an interface error unless PHY3 is enabled. The range checks also assert the lowest and highest valid value of EnableCh, BitWidth, TailWidth, FlowMode and PortMode give no error. A drawn port on a device number outside -1..11 gets only the DeviceNumber validation error; no interval-overflow, display-truncation, no-channels or sink-handover entry (`test_a_port_on_a_device_number_that_names_no_device_gets_only_the_device_error`).
- `test_clash_rules.py` — the clash detector's rules, slot by slot: a guard, tail, read or
  handover against each occupant already there, same device and different, in and outside
  the CDS; the clash record (where, between whom, same or different device), the summary and
  clear.
  A handover and a read agree in either order, and a read is never an overlap with a handover; a write by the same device removes its guard or tail from the slot.
- `test_swviz_interface.py` — the Interface model: an out-of-range or wrongly typed value is
  refused and the field keeps its value, boolean fields read ints and their spellings, a port
  moved between devices, an unknown port index refused, and the PHY3 CDS start after S1, its
  tail and its handover.
  An integer too large for a float is a ValueError; a bool is refused where a number is expected; the VizConfig holds one slot per interface port; a moved port's `_device` is the target device object; a NaN or infinite row rate is a ValueError naming the finite requirement; a Visualizer config saved with RowRate at `InterfaceRanges.MIN_ROW_RATE` / `MAX_ROW_RATE` loads in `swi3score.read_config(text).warnings` without a RowRate warning, and one just below the minimum or just above the maximum is reported as outside 1..48000 kHz (`test_the_row_rate_limits_are_the_config_csv_readers`).
- `test_reference_model_clean.py` — the vendored reference model (`dataport.py`,
  `flow_control_port.py`) carries no `#` comments and keeps its docstrings.
- `test_delta_tpd_ground_shift.py` — ground-shift handling in the crossing envelope. The
  cancellation, exponential residue, unequal-t_RF, independent-oracle and rr-dominance checks
  run counted from the ramp's start and from the 20 % point; the independent oracle covers both
  launching-edge polarities and the default and below-mid-rail windows; ∂margin/∂α ≤ 0 holds over
  SWI3S and SoundWire on either side, both shapes, 0 and 2 handover UIs and δ 0 and 5 %; the worked cross case is
  14.0197 ns from the start and 10.5197 ns from the 20 % point. A threshold at or beyond the
  transmitter's rail is refused on both ramp shapes. The reported-PM_hold sweep detects rr and
  ff, covers a window below mid-rail, and must see the same-polarity case at α = 0. Which polarity pairing binds depends on the window (`test_which_polarity_pairing_binds_depends_on_the_window`); in a window symmetric about mid-rail each falling case mirrors its rising one (`test_each_falling_case_mirrors_its_rising_one_in_a_symmetric_window`); each default corner puts its supplies and bound at the end it names (`test_each_default_corner_puts_its_supplies_and_bound_at_the_end_it_names`). Σ_hold selects its case with each data edge's own offset: an offset on the selected case's data edge large enough to reverse the order flips the selection, and on the other edge it does not; `sigma_pm_hold_ns` returns the selected case's sum (`test_sigma_pm_hold_selects_its_case_with_each_data_edges_offset`).

*The app, the tree and the gate*
- `test_app_launch.py` — window activation on startup (the macOS no-menu-bar case), and the Qt logging rules the app sets before QApplication: Qt's FFmpeg multimedia banner (`qt.multimedia.ffmpeg` info) is hidden, its warnings are kept, and QT_LOGGING_RULES turns the banner back on (`test_the_ffmpeg_backend_banner_is_hidden_and_its_warnings_are_not`).
- `test_app_entry.py` — the PyInstaller spec's entry script starts when run by path as `__main__` with no parent package (`--help` exits 0 before any Qt is built); marked `platform` (it starts a subprocess, as each OS's frozen app does).
- `test_singleton_pin.py` — on Python 3.11, None, True and False survive far more
  over-released references than their own counts (100000 empty item and index reads; 100000
  emits of a Python signal), as PySide's Linux builds release them, and they are pinned once
  and only below 3.12. Each case runs in its own interpreter, through the app's ui package. The module documents that it pins on every platform (`test_the_module_says_it_pins_on_every_platform_not_only_linux`).
- `test_exit_teardown.py` — quitting the app leaves no Python-owned QObject for PySide's
  sweep at interpreter exit, a tree reparented through a
  layout is deleted from its root, a running QThread is left alone, and Ctrl+C: from the
  terminal it quits the idle app (POSIX: Popen cannot send SIGINT on Windows); pressed
  before the event loop it quits once the loop runs; the close runs from the loop, never
  inside the callback it interrupted; a refused close leaves Ctrl+C asking again; and a
  second press ends a quit that hangs, as one after the loop does (POSIX: the default
  action). Closing the window quits the app with a parentless top-level window still
  open. Each case runs in its own interpreter.
- `test_cli.py` — an `-o` that is the `-c` file, by its path, another spelling of it or a hard link, exits 1 and leaves the config as it was (`test_an_output_that_is_the_config_is_refused_and_the_config_kept`), and on a volume that reports no file index two different files are told apart by their resolved paths (`test_an_output_is_not_the_config_on_a_volume_that_reports_no_file_index`); `-c ""`, and `--demo` or `--demo-bringup` with `-c` or `-o`, are usage errors (`test_an_empty_config_and_a_demo_with_a_config_or_output_are_usage_errors`). CLI dispatch and the headless model dump (no Qt imported, exit codes, the
  batch JSON equal to the UI export); the launcher scripts forward their arguments; run.ps1's headless test uses only case-sensitive operators and, evaluated from its text, agrees with run.sh's launch notice for every headless spelling and for -O, -H and other case variants, which neither launcher counts as headless (`test_run_ps1_compares_the_headless_flags_case_sensitively`, `test_both_launchers_agree_on_which_arguments_are_headless`); a config
  CSV that does not load exits 1 and writes no model; a wide DRQ truncated past the row end, with no bus clash, exits 2 and still writes the model (`test_a_truncated_drq_without_a_bus_clash_exits_two`). A report line stdout's encoding cannot hold (a non-ASCII output path under cp1252) is printed with backslash escapes and the exit code is unchanged (`test_a_report_the_stdout_encoding_cannot_hold_is_escaped_not_raised`).
  With argv[0] = .../__main__.py, program_name() is '<python> -m swi3s_studio'; `python -m swi3s_studio -o` exits 1 and prints a usage line that names the command, not __main__.py; RowsToDraw 5000 builds the ceiling's rows (1024) and says so on stderr; a RowsToDraw of 0 or below builds one row (`test_headless_builds_at_least_one_row_as_the_ui_export_does`); the UI's `_authored_rows` and the headless build give the same row count for RowsToDraw -5, 0, 1, 1024 and 5000 (`test_the_headless_and_ui_row_clamps_agree`); importing the package with swi3score blocked fails with the `pip install ./native` / `build_local.sh` message (`test_a_missing_decode_core_names_how_to_install_it`). run.sh stops before any build or launch, naming the file and its removal command, when a decode core at the checkout root cannot load, and launches when none exists, with the interpreter at a path holding a space (`test_run_sh_stops_on_a_root_core_that_cannot_load`). Every subprocess is bounded by a timeout; --help names what each flag opens. The usage block names the demo menu item the window has (`test_the_usage_block_names_the_demo_menu_item_the_window_has`). An empty -o value exits 1 as a usage error (`test_an_empty_output_name_is_a_usage_error_not_a_window`).
- `test_nputil.py` — dtype-safe `searchsorted` (the uint64 → float64 promotion stall), and
  `searchsorted_many` equal to numpy's and exact above float64 precision.
  A key below or above the dtype range gives 0 / arr.size on both sides even when the array holds 0 or the dtype maximum (uint64 and int64), for negative, +-inf, NaN and huge keys; a fractional key gives numpy's answer on both sides. A float key equal to the dtype maximum, one above it, the minimum and one below it find their exact count in the narrow integer dtypes (uint8/16/32, int8/16/32; `test_a_float_key_equal_to_the_dtype_maximum_finds_it_in_narrow_integer_arrays`); `searchsorted_many` with Python-int (object) keys beyond uint64 gives the size above and 0 below (`test_a_python_int_key_beyond_uint64_gives_the_size_in_searchsorted_many`). `in_window` selects what `window_bound` selects for Fraction, Decimal (NaN and ±Infinity included), float and integer bounds on int64 and uint64 marks, a Fraction or Decimal read as its exact ceiling (`test_in_window_selects_what_window_bound_selects`).
- `test_native_build_config.py` — the native build finds Python's headers; native/pyproject.toml's minor version equals
  score_abi in bindings.cpp and session._REQUIRED_SCORE_ABI; native/ carries LICENSE.md byte for byte and names it
  (license, license-files). CMakeLists sets CMake 3.18 as its floor, stops on a missing interpreter with a message, and passes -O3 to every compiler but MSVC (`test_cmake_sets_its_floor_and_guards`); CMakeLists and build_local.sh compile the same sources, every .cpp of the core (`test_both_builds_compile_the_same_sources`). bindings.cpp converts a replay command dict in one function, so the grid, config and register replays read the same keys (`test_the_bindings_convert_a_replay_command_in_one_place`). build_local.sh leaves no file at the output path, and no temporary file beside it, when the compiler fails (`test_build_local_writes_its_output_only_on_success`).
- `test_native_int_widths.py` — no source under native/ declares a bare `long` (a C `long` is
  32 bits on Windows), outside Demo.cpp and the headers under native/swi3score/compat/ that
  mirror an external interface (`test_no_native_source_declares_a_bare_long`); bindings.cpp
  asserts at compile time that ssp_row and the bus rows are signed 64-bit; an ssp_row past
  2**31 survives its setter and a row_base past 2**31 shifts every decode_symbols row by itself.
- `test_native_input_hardening.py` — the decode core on inputs the app itself does not
  build. TransitionSampleSource edge arrays that are converted (uint32, a strided view, a
  list) decode like the contiguous uint64 original after the caller's objects are freed. No audio capacity is
  reserved when audio is not decoded, and the up-front reservation is capped at 64 MiB of
  records. A config CSV SampleSize_REG above 31 or negative decodes at (value & 0x1F) + 1
  bits, with audio() and audio_columns() agreeing. forced_column_count outside 2..32
  auto-detects. A PHY3 (DLV) decode reports total_uis and a progress in [0.95, 1]. A config
  CSV DeviceNumber_REG outside 0..11 drops that port from the audio decode, the grid and the
  register map alike; grid_from_registers ignores a write to a device outside 0..11; the
  forced_column_count bounds test runs on a mid-capture slice whose auto-detected count is
  neither 2 nor 32, so a clamp to either bound fails it.
  DlvSampleSource edge arrays are converted the same way. A port on a device outside 0..11 is dropped, not masked into another device: the grid and the audio lose exactly that port's stream and gain nothing. Edge arrays of a signed dtype are accepted when no value is negative; a negative edge raises ValueError (`test_a_negative_edge_is_refused`) and a floating-point dtype TypeError (`test_float_edge_arrays_are_refused`). The recovered clock ends where a UI spans under one sample, takes the cold-start count for an initial column count outside 2..32 (-1, 0, 1, 33 and the largest int are tried), relocks across a 2e10-sample stretch with no edge to the same decode, and ends when no rising edge remains; these run in a child process with a 60 s limit. total_uis read while a PHY3 run is in flight is the estimate after its 4 -> 16 column commit. A DLV UI of exactly one sample locks and one under it ends, seeded or guessed (`test_a_dlv_ui_of_one_sample_locks_and_one_under_it_ends`); a gap of up to 64 row periods past the predicted Sync1 is coasted row by row and a longer one relocked (`test_a_dlv_gap_of_up_to_64_row_periods_coasts_and_a_longer_one_relocks`); these two limit tests also run in the 60 s child process; the total_uis docstring is checked on its own (`test_total_uis_is_documented_as_a_refreshed_estimate`). Grid layouts hold rows to `max_grid_rows` and columns to 2..32: a force_columns or fallback_columns of 1, 0 or negative lays out the cold-start 2 columns (checked on the DLV layout) (`test_a_grid_layout_holds_its_rows_and_columns`). A bit-sample window that starts past the capture's last UI is empty, read in the bounded child process (`test_a_bit_sample_window_past_the_capture_is_empty`). The DLV child processes import the core under test, and the five child-process DLV tests (`test_a_dlv_clock_under_one_sample_per_ui_ends`, `test_a_dlv_gap_with_no_rising_edge_is_relocked_and_a_trailing_one_ends`, `test_a_dlv_ui_of_one_sample_locks_and_one_under_it_ends`, `test_a_dlv_gap_of_up_to_64_row_periods_coasts_and_a_longer_one_relocks`, `test_a_bit_sample_window_past_the_capture_is_empty`) are marked `platform`. A skipping ratio that needs more than the interval bound raises, make_skipping_levels being bounded to 4 * max_demo_samples intervals (`test_a_skipping_ratio_that_needs_more_than_the_interval_bound_raises`). `make_skipping_levels` refuses a numerator or denominator above 4095, the width of their 12-bit registers, by their declared domain (`test_a_skipping_ratio_wider_than_its_registers_raises`). `make_enablech_curr_write_levels` refuses an interval above 4095, the width of the Interval register (`test_an_enablech_curr_interval_wider_than_its_register_raises`). `make_enablech_curr_write_levels` refuses a samples_per_channel x (interval + 1) above 3,072,000 Rows per phase, 48000 samples at a 64-row Interval (`test_an_enablech_curr_stream_longer_than_its_bound_raises`).
- `test_skipping_ratio_family.py` — `make_skipping_levels` decodes the ramp it generates (at
  least `samples_per_channel` samples, sample n is n, the first segment at the Safe-Lock-2
  count) over skipping ratios from 0/1 to 4094/4095 and stream lengths to 1,600 samples at
  1/101: a long operational stretch after a short Safe-Lock setup frames at the setup's column
  count (`test_the_skipping_fixture_decodes_its_ramp`).
- `test_native_states.py` — the state contract of every object the bindings hand to Python
  (Decoder, the three sample sources, VcdScanner; oracle `tests/native_states.py`): every bound
  call is in the state table `swi3score._call_states()` (`test_every_bound_call_is_in_the_state_table`);
  a call made in a state the table forbids raises RuntimeError and changes nothing, before a run,
  during one (parked at a `_pause_test` point, so the race is deterministic) and after
  `release_audio`; a source is decoded once, and a window read on a fresh source leaves it
  undecodable (`test_used_source_cannot_be_run_again`); window reads are one at a time and leave
  the recovered DLV values and row log unchanged (`test_window_reads_freeze_recovered_values`);
  a DLV source's row log holds its recovered row syncs, an ascending Column-0 UI per row and the
  decoder's UI count, each array a read-only copy that owns its memory
  (`test_the_row_log_is_the_decodes_own_record`); a DLV source's recovered values are read in the `decoded` state only, the one a finished run leaves
  and a later window read keeps, and a refusal names the call and the state the source is in,
  `idle` when new and `consumed` after a window read alone
  (`test_recovered_values_are_read_in_the_decoded_state_only`); a scanner's
  results are read once it stops, each mode through its own accessor. Each point runs in a child
  process that imports the core this process imported, with a 120 s limit.
- `test_native_buffers.py` — a native call reads a caller's edge array only through a `bytes`
  owner or its own copy: a writeable, flipped, file-backed or memoryview-backed array is copied
  and a rewrite after the call changes no result (`test_writeable_edge_array_is_copied`,
  `test_file_backed_array_is_copied`); a `bytes`-owned uint64 array is viewed
  (`test_bytes_owned_array_is_viewed`); a descending or negative edge raises ValueError naming
  the index, and a ragged list as any edge argument raises TypeError naming it
  (`test_an_edge_argument_that_is_no_array_raises_type_error`), and a float, complex, object or
  text array raises TypeError naming its dtype, through `checked_edges` as well
  (`test_an_edge_array_of_another_dtype_raises_type_error`); an edge array that is not
  one-dimensional, a view of checked edges included, and an edge of 2**63 or more raise
  ValueError naming the argument, through every source and `checked_edges`, as `hold_edges`
  refuses them (`test_an_edge_array_that_is_not_one_dimensional_is_refused`,
  `test_an_edge_at_or_past_2_63_is_refused`); `decode_saleae_v3_deltas`
  returns one snapshot of its input and raises on a range past the end or an overflow, and
  TypeError for a ragged list, an object or text as its buffer
  (`test_a_v3_buffer_that_is_no_byte_array_raises_type_error`); bytes, a bytearray, a
  memoryview (of bytes or of chars), an mmap, a uint8, int8, 2-D or strided uint8 array, a
  uint16 or int64 array and a list of the same bytes decode to the same deltas
  (`test_a_v3_buffer_of_every_named_kind_decodes_alike`); an element of -1, 256 or 2**40 at
  index 0, 2 or 3 of a list, an int64 or a uint16 array raises ValueError naming its index and
  value (`test_a_v3_element_outside_a_byte_raises_value_error_naming_it`); a float list, a bool
  array, list or memoryview, a float32 array or text raises TypeError naming the element type
  (`test_a_v3_buffer_of_non_integers_raises_type_error`), a strided memoryview raises TypeError
  (`test_a_v3_buffer_that_is_not_contiguous_raises_type_error`), and a buffer of 4-byte items
  names their width (`test_a_v3_buffer_of_wide_items_raises_type_error`). Both read a buffer by one rule: a `bytes`-owned buffer in place,
  and a copy of only the requested range of any other, whole, half or one code
  (`test_v3_deltas_copy_only_what_a_caller_can_change`).
- `test_capture_invariant.py` — a `Capture` refuses, naming its source, edges that descend, reach
  2**63, are negative or are not whole numbers; its edge arrays, and every array they view,
  cannot be made writeable; tied edges are kept.
- `test_capture_edges_shared.py` — a `Capture` holds one copy of its edges and every sample
  source views it: over a capture built from a writeable, signed, list, `bytes`-owned or strided
  array, a sub-capture or a delayed capture, at 1,000 to 1,000,000 edges, and for the
  forwarded-clock source and the PHY3 source (`dlv_clock.make_dlv_source`) from an audio start
  at the first edge, on an edge, between two and past the last, the first source allocates at
  most one copy of the edges and four more allocate under 64 KiB
  (`test_sources_over_a_capture_share_one_copy_of_its_edges`); once a source was built, a
  Capture's edge array is checked edges (`swi3score.checked_edges`) and cannot be made writeable
  (`test_a_capture_edge_array_cannot_be_made_writeable`); on every route, size and source kind
  the first source checks each edge once, and a source of every kind after it, and a source
  over a run of the checked edges, check none (`test_a_capture_s_edges_are_checked_once`,
  counted by `swi3score._edges_checked`);
  a strided, reversed, misaligned or int64 view of checked edges is checked as any array is
  (`test_only_a_run_of_whole_checked_elements_is_viewed_unchecked`); an edge argument whose
  name holds a NUL character at its start, middle or end is named whole by each of the four
  raises of the check (`test_an_edge_argument_s_error_names_it_in_full`), and a pause point
  name holding one names no point and is reported whole
  (`test_a_pause_point_name_holding_a_nul_names_no_point`).
- `test_native_args.py` — every integer argument of a demo generator has one declared range
  (`swi3score.demo_arg_domains`, quoted in its docstring): outside it, at `lo - 1`, `hi + 1` and
  `hostile_values.ARGS`, it raises ValueError naming the argument and the value; a bool or a
  non-integer raises TypeError; NumPy integers read as their value
  (`test_arguments_outside_their_domain_raise`, `test_bool_is_refused`,
  `test_numpy_integers_are_accepted`). Each end of a range is accepted, with the other
  arguments at their defaults or as `END_WITNESSES` names them
  (`test_each_end_of_a_domain_is_accepted`). An argument outside its range raises rather than being
  masked or clamped to it (`test_masked_or_clamped_arguments_raise`); the other bindings'
  integers are checked against their C type's range the same way (`test_non_demo_int_arguments`,
  `test_decoder_settings_integers`, and `test_native_int_args.py`). A generator's call shape (too many arguments, an unknown or
  repeated keyword, a missing required one, a non-bool flag, a non-str seed) raises TypeError
  (`test_call_shape_errors`). Every `make_enablech_curr_write_levels` interval decodes audio.
  The domain oracle compares a value with `lo..hi` and never enumerates the range. Each length
  argument at its bound + 1 and at the largest int is refused before the generator runs, in a
  child killed above 1 GB that stays under 300 MB
  (`test_a_length_past_its_domain_is_refused_before_anything_is_built`).
- `test_native_int_args.py` — every integer a binding takes, alone or inside a list or tuple
  argument, goes through one conversion: no bound callable's signature takes an integer
  through pybind11's own caster (`test_no_binding_takes_an_integer_through_the_default_caster`);
  for 38 integer positions over the sample sources, the `DecoderSettings` list fields,
  `bit_samples_window`, `decode_symbols`, the grid, config and register replays and their
  command dicts, `decode_saleae_v3_deltas`, `VcdScanner` and the test hooks, a value outside
  the C type's range raises ValueError naming the argument (`name[i][j]` inside a list) and a
  bool, float or str raises TypeError (`test_an_integer_argument_is_checked_against_its_type`);
  a list item of the wrong shape raises TypeError
  (`test_a_list_argument_of_the_wrong_shape_raises`).
- `test_demo_samples.py` — the demo generator's PCM samples (oracle `tests/demo_samples.py`) stay
  in their two's-complement range and follow the dithered sine at every width 1..32, and every
  width carries both signs; the shipped demo streams are unchanged (`test_shipped_demos_unchanged`).
- `test_bit_window.py` — `Decoder.bit_samples_window(start_ui, end_ui)` returns exactly the full
  decode's `collect_bit_samples` bits whose UI lies in the inclusive window, for windows starting
  from 3000 UI before the first bit (`test_window_equals_full_decode_around_the_first_bit`), inside
  a stretch where every port or one channel is disabled, the replay then starting from a
  checkpoint inside it (`test_window_inside_a_gap_equals_full_decode`), and over the whole capture.
- `test_native_config_text.py` — the native core reads no file: no `swi3score` callable's
  signature names a path or file argument and `DecoderSettings` holds no path
  (`test_no_binding_takes_a_path`); the text bindings read the text Studio's reader makes of a
  config file; a second run of a Decoder is refused before its config is read.
- `test_config_cell_grammar.py` — the config CSV cell grammar (oracle `tests/csv_cells.py`):
  for twelve fields covering every out-of-domain policy, the two clamped fields
  (SkippingDenominator_REG and the finite S0Width, 1..8) among them, each of the sound,
  malformed, blank and 64-bit-plus cell forms (for RowRate, subnormal ones and one that
  rounds to 0 among them) reads the oracle's value, a clamped value at the
  nearest end of its domain, and a cell not read as written is reported, apart from the
  Visualizer's S0Width, which is never reported (`test_cell_reads_by_its_field_policy`);
  `read_config(text)` gives the fields and warnings and each cell's status and
  value (`test_read_config_is_the_path_reading`); a cell is
  trimmed of exactly the characters `str.isspace()` accepts
  (`test_the_trimmed_characters_are_pythons_white_space`); a row with no field name is silent
  when blank and reported once when it holds values (`test_a_row_with_no_field_name`), and 1 to
  20,000 such rows give one warning naming the first three lines and counting the rest
  (`test_rows_with_no_field_name_are_one_warning_listing_three`). A key reads as Python's csv
  reader splits the row, trimmed: over 32 forms of white space before and after a quoted, a
  half-quoted and a bare key, a quote after white space is a character of the key, which is
  then reported as no config field (`test_a_key_reads_as_pythons_csv_reader_reads_it`). Rows of
  `test_bus_config_reading.py` and `test_native_config_csv_rules.py` that compare BusConfig's
  reading of a trailing-character cell with the core's are strict xfails while BusConfig keeps
  its own grammar. Each whole-number field is also read at its domain's boundary points
  (`tests/boundary.py`: min, max, 0, one past each end, the 64-bit-plus integers), the
  harness `test_native_args.py` drives with `demo_arg_domains`.
- `test_blind_framing.py` — a capture with no bring-up across a column-count change
  (`make_column_change_levels`), over 13 count pairs (7 named, 6 seeded from the even counts
  2..32) × where the capture starts (its start, before the NumColumns write, just after it,
  after the commit): every CRC-valid command of the uncut decode from the cut's first one on
  is decoded, no sample lands at a position the uncut decode has none, and a cut that holds
  the port's setup decodes every sample with its value (`test_nothing_lost_at_a_blind_start`).
  A commit whose NumColumns_Next the cut does not hold re-detects at its SSP: the new count
  from that row within one row, one `re-detect` guess (`test_commit_of_unknown_next_follows_at_once`);
  a second commit needs none (`test_second_commit_needs_no_redetect`), nor a written one. A
  leading window with no command at any count is framed at 2 and recorded only when commands
  follow (`test_no_evidence_keeps_the_count_and_records_it`); that count is not held, so 20k,
  300k, 500k or 600k UIs of noise before the PHY2 demo cut in its 8-column region decode the
  cut's audio, and its commands from the resync that ends the leading count on, a command
  before that resync lost at 500k and none decoded that the cut does not hold, with a `resync`
  and a `leading-detect` guess past the detector's window
  (`test_a_capture_that_opens_with_noise_frames_what_follows`). The fixture refuses an odd
  count, by the SLC
  NumColumns rule in data/registers.json (`test_the_fixture_refuses_a_count_phy2_cannot_frame`).
- `test_dlv_geometry.py` — recovered-clock geometry (PHY3). `nominal_ui_samples` 0, −1, NaN or
  ∞ raises ValueError; a decode seeded at 2/4/8/16 and forced to none/4/16 equals the decode
  seeded at the forced count with the same row period, and an unforced one frames at its seed
  (`test_dlv_seed_and_forced_count`). A cut every half UI through three row periods of the
  16-column region, on the demo's wire and on one with a rising data edge at column 7 of every
  row, recovers the uncut decode's Row Sync Points (within a UI) and commands
  (`test_join_locks_to_row_sync`); a cut exactly on a Row Sync edge keeps that row
  (`test_cut_on_a_row_sync_keeps_that_row`); a prefix of pulses and a 100-row gap does not
  move the rows (`test_first_locking_stretch_after_a_prefix`); a wire whose CDS holds no
  command records one `dlv-lock` guess (`test_join_with_no_command_reports_the_guess`).
- `test_join_state.py` — register state at a join (`DecoderSettings.starts_at_cold_start`,
  required: an unset run raises ValueError, a non-bool TypeError). The silent-if-wrong table
  is derived by decoding the PHY2 and flow-control demos' ports with each single-ranked field
  at its reset: {SampleSize, ScramblerEn, FCP_ScramblerEn, FlowControlDelay}
  (`test_silent_if_wrong_table_is_derived`). With False, each port a PHY2, PHY1 or
  flow-control demo cut, or a `make_skipping_levels` cut, decodes is named by one
  `unknown-field` guess whose `values` hold the fields its placement reads that the cut does
  not hold, at 5 cuts each: every data/registers.json field the cut does not hold whose flip
  changes the port's samples or handshakes there is named (SkippingDenominator included), none
  the cut holds is, and a guard the decode does not enable names no polarity
  (`test_a_join_names_every_placement_field_it_does_not_hold`); a join before a DSCR that
  writes only EnableCh names the Interval and HorizontalStart
  (`test_a_dscr_that_rewrites_only_enablech_names_the_placement_it_does_not_hold`); each PHY1,
  PHY2 and PHY3 Cold Start demo cut 2000 samples before and after each port's DPn writes is a
  join where every port the uncut decode enables either runs or is left out of the ports its
  device's one `unknown-field` guess names as run or with their EnableCh in the capture, never
  both, the guess holding no values, with the cuts the hand-off ledger holds failing
  (`test_a_join_names_every_port_whose_enable_it_does_not_hold`); a join stretch followed by a
  later Cold Start names its device at that Cold Start's reset, and nothing at the run's end
  (`test_a_later_cold_start_names_the_join_stretchs_unheld_enables`); a port first
  configured while it runs keeps every sample, the first ones counted in one `settling` guess and
  every one after them the wire's, over width 4/9/12/16/24 × the four flow modes
  (`test_seed_at_a_join_marks_settling_samples`, fixture `make_running_join_levels`); its
  handshakes are checked from the first interval whose DRQ the capture holds, with no false
  failure, over RX/ASYNC × delay 0/1 × 9 cuts through one interval
  (`test_handshake_at_a_join_has_no_false_fail`); under a whole CSV a flow-controlled port is
  checked from the capture's FlowControl write and named and unchecked without one
  (`test_csv_join_fcp_fields`). A CSV join with no Stream Sync Point records one `ssp-phase`
  guess, none with a manual SSP row or an SSP before the CSV's region
  (`test_a_csv_join_with_no_ssp_names_the_interval_phase`), nor where the CSV's ports are first
  configured at a commit whose own SSP phases them: the PHY2 demo cut at 20k, 40k and 60k UIs
  and the uncut flow-control demo (`test_a_csv_port_first_run_at_a_commit_s_own_ssp_is_phased`,
  `test_the_flow_control_demo_under_its_csv_records_no_ssp_phase`).
- `test_start_kind.py` — the start kind a Session decodes with, over source (file, demo) ×
  first bring-up (none, Cold, Warm, a rejected Cold naming no known PHY, a later Cold after a
  join) × cut (none, inside the bring-up, after it, deep into audio), and an uncut rejected
  Cold or Warm whose audio start follows a clock pause: the kind the Decoder receives equals
  the one the Session states and the one the case implies (True only for an uncut capture
  written from reset or opening with a kept Cold Start), the restart and resume points it
  receives are those the Session's final bring-ups give, the audio and guesses equal a decode
  with that kind, and the notes follow from it
  (`test_the_session_decodes_with_the_start_kind_it_states`); the demo-flagged rejected Cold
  decodes its 40 CRC-valid commands with the pause as a resume point, and the file route's
  rejected Warm receives its pause
  (`test_a_rejected_bringup_decodes_with_the_resume_point_it_leaves`); each PHY's Cold Start
  demo cut inside its bring-up, after it and 100k and 200k samples into audio is decoded as a
  join, a cut that holds the setup decodes every sample, and a deep cut decodes each sample
  where the uncut decode has one, names a port whose values differ (`unknown-field`) and one
  it runs enabled with no sample (`no-audio`), with the cases the hand-off ledger holds
  reported as owed (`test_a_cut_cold_start_demo_decodes_as_a_join_on_every_phy`).
- `test_guess_sites.py` — the `Decoder.guesses()` site list at `Decoder::Guess` in
  `native/swi3score/Decoder.h` names exactly the sites `Decoder.cpp` records, each with a
  Session import note; a decode with `decode_audio` False records only the sites the list
  states, `re-detect` and `dlv-lock` among them.
- `test_decode_guesses.py` — `Decoder.guesses()`: a capture with bus traffic that configures no
  data port is recorded, also one that holds commits
  (`test_a_join_after_the_commits_and_before_any_port_write_is_recorded`), and a capture that
  configures ports, or has no CRC-valid command, records nothing; under the config CSV every
  flow-controlled port of the flow-control demo, whole or cut, is named and none of its
  handshakes is checked (`test_a_csv_s_flow_controlled_ports_are_named_and_not_checked`); the
  same through a Session, with the CSV imported for the capture or imposed on the region, whole
  or joined at 30% and 60%: no handshake checked, and each flow-controlled port the route
  configures named once in its exact import note
  (`test_a_csv_s_flow_controlled_ports_are_unchecked_and_named_on_every_route`); the
  Session names a capture that configures no port, and not one that opens with a Cold Start;
  under a config CSV that enables no port, imported for the capture or imposed on the region
  and joined at 10%, 30% and 60%, the note names the CSV and asks for none, and one that enables
  ports gives none (`test_the_no_configuration_note_names_a_config_csv_that_enables_no_port`);
  the PHY2 Cold-Start demo under a CSV that enables no port gets the CSV's note, and under one
  of its ports none (`test_a_cold_start_capture_names_a_config_csv_that_enables_no_port`); a
  whole-capture CSV of 12 columns on a capture framed at 16 is named with its 12
  (`test_a_config_csv_whose_column_count_frames_no_row_is_named`); a Warm Start
  with no committed NumColumns gets its exact note, its sample and the 16 columns kept
  (`test_the_session_notes_a_warm_start_framed_at_the_count_before_the_stop`). A port the decode
  runs enabled and decodes no sample of is named by one `no-audio` guess at the sample it first
  ran from: `make_skipping_levels` cut after its SkippingDenominator write
  (`test_an_enabled_port_that_decodes_no_sample_is_named`), none on a decode from reset
  (`test_a_port_that_decodes_samples_is_not_named_no_audio`), and the Session notes it
  (`test_the_session_notes_an_enabled_port_that_decodes_no_sample`). The PHY3 demo cut between
  its NumColumns_Next write and the commit: each port run from the commit is named with the
  commit's unknown column count as the cause, and a port with no such commit keeps the
  configuration wording
  (`test_a_port_after_a_phy3_commit_of_an_unheld_column_count_names_the_count`). The PHY3
  cold-start demo at 125 and 80 MS/s names each port once in a `low-rate` guess and its exact
  note with the samples per UI it was decoded at, and its decoded samples match a pinned
  digest (`test_a_phy3_port_below_3_samples_per_ui_is_noted_once_with_its_rate`); the same demo
  at exactly 3, 3.05 and 10 samples per UI, and the PHY1 and PHY2 demos, give none
  (`test_a_port_at_3_samples_per_ui_or_more_or_off_phy3_is_not_noted`).
- `test_warm_start_commit.py` — a Warm Start after the SSCR that entered Sleeping, cut between
  that SSCR and its SSP at three points: the wake frames on its committed NumColumns and, on
  PHY3 with the CDS at Columns 3, 10 and 12, its CDS_HorizontalStart; the SSCR's effective row
  is the restart's first row; the commands after the wake and the committed registers equal
  those of the capture cut after the SSP; no `warm-start` guess
  (`test_a_warm_start_frames_on_the_commit_the_stop_took_effect_at`, PHY2 and PHY3); a stop at
  three points inside the SSP row leaves the SSCR's effective row at that row, and the restart
  opens the next on the committed geometry
  (`test_a_stop_inside_the_ssp_row_leaves_the_commit_at_that_row`); a pin of 3, 8 or 12
  columns on the section a Cold or a Warm Start opens frames it
  (`test_a_pin_on_the_section_a_restart_opens_outranks_its_count`).
- `test_config_source.py` — each section's configuration source, crossing the source (none,
  a whole-capture CSV, a region CSV on the last section, both over that span, a region CSV on
  a section that ends mid-capture) × PHY1, PHY2 and PHY3 (CDS at Columns 2, 3, 10 and 12) ×
  the start (a Cold Start, a Warm Start after a complete commit, a Warm Start whose stop
  pre-empted the last commit's SSP, a join past the last commit, and on PHY2 a join inside
  the 8-column stretch): the bring-ups, segments, commands and audio equal the decode
  without the CSV with the ports supplied, each segment's `config_source` follows the rule,
  and the notes shown (`no-configuration`, `csv-columns`, `csv-geometry`) are a function of
  the source and the decode outcome (`test_a_section_decodes_its_configuration_source`); a
  pinned PHY3 join reads its CDS at the stretch's column. A PHY3 join past the last commit
  with no pin and no CSV, at CDS 2, 3 and 10 to 14, reads the columns its measured pick gives
  and notes the count as a guess (`dlv-columns`, or `dlv-lock`) however many commands decode
  at it (`test_an_unpinned_phy3_join_says_its_column_count_is_a_guess`).
  The cells the hand-off ledger (`tests/handoff_ledger.py`) holds for it, each required to
  fail, are the PHY3 joins at CDS 3, 10 and 12 under every source (the 3.4.0 CDS-moved join:
  a join reads its CDS at Column 2). Under
  a whole CSV the bus grid, exported config and Register Map of a section show its source's
  config, and a manual SSP re-phases only a decode whose first section is a CSV's
  (`test_the_session_shows_each_section_its_configuration_source`). Under a whole CSV that
  disables DP0 or moves DP1 (dual-ranked registers) or changes DP0's SampleSize (a
  single-ranked one), crossed with the capture's write of that port (none, before its
  first commit, rewritten after it and committed, written and never committed) on every PHY
  case, the ports the decode runs at the capture's last sample equal the exported config's
  and the Register Map's in-effect values, a single-ranked write replaces the CSV's value at
  once and a dual-ranked one only at its commit
  (`test_the_decode_runs_the_ports_the_session_shows`); its cells on the ledger are the
  PHY3 joins at CDS 3, 10 and 12 with no write of the port.
  A commit after a WriteA32 of SyncPointOffset 0, 2 or 5 takes effect Row_Delay minus that
  offset rows after it under no CSV, a whole CSV, a region CSV and both
  (`test_a_commit_s_ssp_row_takes_the_snooped_sync_point_offset`).
  A write that changes a running port's SampleSize, or writes its EnableCh_CURR while its
  Interval exceeds one row, is flagged under a whole CSV whose port runs, and not under no
  CSV, a region CSV or both, where the snoop holds no running port; a write of the value the
  CSV holds is not (`test_the_command_checks_read_the_section_s_register_state`).
- `test_transport_row.py` — `audio_columns()["transport_row"]` on the PHY2 and flow-control
  demos: a sample starts inside the interval its transport row opens; per sample, the exact
  row its interval opened, against the MSB's row less the Offset on the grid the last SSCR
  anchored, for a one-bit port moved to each PHY's first, a middle and its last port column,
  Intervals of 1, 2, 8 and 33 rows, and Offsets 0 and Interval − 1
  (`test_the_transport_row_is_the_row_the_samples_interval_opened`, PHY1, PHY2 and PHY3);
  transport rows advance by
  whole intervals per stream and segment, a grouped PDM port's two samples share one, and the
  skipping port advances by one interval or two across a skipped one.
- `test_cut_relation.py` — decoding a cut capture equals decoding the whole capture after the
  cut: the CRC-valid commands from the cut decode's first one on, at ten cut points of each
  demo's last region, with and without the config CSV. Under the config CSV, a cut between
  the NumColumns_Next write and the commit frames the commit at the CSV's NumColumns and decodes
  after it the audio the whole capture decodes.
- `test_native_sample_rate.py` — the rate the core reports for a port is the rate its placement
  carries: for sub-row-interval configs the reference validator accepts, the samples the grid
  completes per row times the row rate; a transport wider than its window, and a skipping
  numerator at or above the denominator, report 0 Hz.
- `test_running_port_write.py` — a Write that changes SampleSizeGrouping, PortControl,
  SkippingNumerator or FlowControl of a running port is flagged as a programming error and
  labelled with the register and port, and the decode before it is untouched; a write of the
  value already there, a register outside the set, and the demos' writes before their ports
  run are not flagged. A write covering a read-only data-port byte (PortStatus, ReadyCh_L/H, EC_TestFailCh0, EC_FlowControlFail, COUNT_ReceivedSSP) carries `read_only_write_error` whether or not the port runs; IntStat (RW1C) and a same-value RW write (CommitGroupMemb) do not. A read-only SLC byte (ID0, an EC_* counter) and a CDS register's _CURR alias carry it, the same CDS register's _NEXT address does not (`test_a_write_to_a_read_only_slc_or_cds_curr_register_is_flagged`), and a read-only write among the setup writes, before the port runs, carries it (`test_a_read_only_write_before_the_port_runs_is_flagged`), on `make_running_port_write_levels` and its `base` and `before_run`. A WriteA32 that starts on a read-only byte and covers an immediate one reconfigures the decode as the same write from the immediate byte does (`test_a_write_from_a_read_only_byte_that_covers_an_immediate_one_reconfigures`).
- `test_row_delay_error.py` — a confirmed DSCR whose Row_Delay is 0, 13, 16 or 255 carries
  `row_delay_error` and command_error's programming-error label, has no effective row, adds
  no audio for the port it would enable, and the register replay (config_from_commands over
  Session._grid_replay, Session._reg_replay_entry) does not commit it; a Row_Delay of 14 or 15
  is not flagged and enables the port (`test_a_dscr_with_a_row_delay_outside_14_15_is_flagged_and_has_no_effect`,
  `test_a_dscr_with_a_row_delay_of_14_or_15_is_not_flagged`). A confirmed SSCR with such a
  Row_Delay is flagged the same way and starts no port
  (`test_an_sscr_with_a_row_delay_outside_14_15_is_flagged_and_starts_nothing`); an SSPA with
  one is flagged and does not re-anchor, so an SSPA off the skip pattern is no unexpected SSP
  and the ramp runs through it
  (`test_an_sspa_with_a_row_delay_outside_14_15_is_flagged_and_does_not_re_anchor`); at 14 or
  15 neither is flagged. make_dscr_enable_levels refuses a dscr_row_delay or sscr_row_delay,
  and make_skipping_levels an sspa_row_delay, that is not a byte. A commit carrying `row_delay_error` takes no effect in
  the Session either (`model.registers.commit_takes_effect`): it adds no Commit Point row,
  timeline marker or commit column, does not count as the wire supplying the ports' SSP, and
  neither the register oracle (`apply_commands`) nor `register_history` commits it; an SSPA
  carrying it gives no `sspa_ssp_row`.
- `test_phy3_cds_column.py` — the PHY3 CDS column: a capture decode reads it at Column 2 and,
  after a commit of CDS_HorizontalStart, at the new column, in a new segment whose
  `cds_column` the symbol viewer, TX raster, grid and bus rows follow; an authored PHY3
  config places it after S1's tail and handover, as the visualizer does, and the expected
  registers carry it when it is not the reset value.
- `test_native_payload_diagnostics.py` — `SWI3S_SRC_SHIFT` reads each source-port bit that
  many UIs later and leaves sink ports alone, 0 is the default decode, and the windowed
  re-decode keeps the shift; `SWI3S_DUMP_PATH` lists the assembled bits in order, up to
  `SWI3S_DUMP_MAX`, for the port `SWI3S_DUMP_DP` names, with the recovered levels. The limit
  bounds the whole decode across its reconfigures (`test_the_bit_dump_keeps_its_limit_across_reconfigures`),
  and the windowed re-decode and the checkpoint read-back leave the decode's dump as it wrote
  it (`test_a_windowed_re_decode_leaves_the_dump_as_the_decode_wrote_it`).
- `test_native_reconfigure_survivor.py` — a port that keeps running through an immediate
  single-ranked write keeps its per-channel state: each channel's `index` continues without
  restarting, the sample in progress keeps its start sample, every sample starts after the
  previous one on its channel ends, and the sample size stays constant. Each case runs with
  the write on a sample boundary and halfway through an interval. Also an immediate SampleSizeGrouping write that
  lands mid-sample (`make_immediate_sample_size_levels`): the sample in flight finishes at
  its old width, later samples use the new width, all bit-exact.
- `test_native_payload_rules.py` — payload-engine rules: the running sample index across an
  SSCR and the descrambled TX_PRESENT bit in the flow-control handshake check; the RX_CONTROLLED handshake is bijective, so a skipped transport after a DRQ of 1 fails it, while ASYNC allows it (`test_a_skipped_transport_after_a_drq_of_1_fails_only_rx_controlled`); a TX_PRESENT slot carries bit index 0 (`test_a_tx_present_slot_carries_bit_index_0`); a wide bit is sampled on its last UI (`test_a_wide_bit_is_sampled_on_its_last_ui`); a sink port places no Guard or Tail (`test_a_sink_port_places_no_guard_or_tail`). It also pins the
  capture-format delta decoder at both sides of the int64 limit of `decode_saleae_v3_deltas`
  (a code is taken while its delta fits int64), the same guard `test_ingest_formats.py` describes. A source port places TailWidth Tail slots, and one Guard when enabled, in each data row (`test_a_source_port_places_its_tail_width_of_tail_slots`). A sink port with Guard/Tail set decodes the same bit points and audio as without.
- `test_native_dscr_channel_set.py` — a DSCR that changes a running port's channel set
  (`make_dscr_channel_set_levels`) keeps the port's phase, and every interval carries
  exactly one channel set, each channel once, in channel order. A commit point on an
  interval boundary applies the new set to that interval: a disabled channel sends nothing
  in it, an enabled one (ch1 of {0}, the middle ch1 of {0,2}) sends its first sample, index
  0, in it, and disabling ch0 of {0,1} sends ch1 once. A commit point after the interval's
  transport has begun (during it, or after it ends) leaves that interval on its old set and
  applies the new one from the next. A channel the DSCR enables decodes from a seeded
  descrambler and channel 0 from its running one; a windowed re-decode from inside the
  commit interval equals the full decode's sample points and channels.
- `test_native_scrambler_reseed.py` — a scrambler is seeded when its channel or FCP is
  enabled or its scrambler enable bit turns on, and continues otherwise.
  `make_channel_reseed_levels`: an independent descrambler over the wire bits (decoded with
  ScramblerEn forced off), seeded at each channel enable and where ScramblerEn turns on,
  gives every decoded value; a channel re-enabled by an SSCR or a DSCR, or whose ScramblerEn
  an immediate 0x0B write sets again, decodes from the seed; a channel surviving an SSCR or
  DSCR decodes from its running LFSR; with ScramblerEn cleared it decodes as sent; both 0x0B
  writes are flagged as programming errors. `make_fcp_reseed_levels`: an FCP across an
  SSCR, a DSCR, and 0x0E writes that remove and re-enable it and then clear and set
  FCP_ScramblerEn passes the RX_CONTROLLED handshake check when the wire's DRQ scrambler is
  seeded at each FCP enable and where FCP_ScramblerEn turns on, and fails it when seeded at
  the SSCR, the DSCR or every interval, or not where FCP_ScramblerEn turns on, or not at
  the re-enable. ScramblerEn cleared and set again across two full re-anchors (Warm Start restarts) seeds the channel at the second rather than resuming its earlier LFSR (`test_scrambler_en_off_then_on_across_two_re_anchors_seeds_the_channel`).
- `test_native_register_rules.py` — C++ register-model rules: `WriteIsImmediate` by rank and
  Commit Group 0 membership of the SLC, CDS and PHY Control registers (a Commit without
  group 0 leaves a staged _NEXT write unpromoted, one with it promotes it). A bus write of 0 to SkippingDenominator_L/H reads as its reset value 1, and the skipping decode follows a denominator of 1 (`test_a_bus_write_of_zero_to_the_skipping_denominator_reads_as_one`). A write to a read-only CDS _CURR alias changes no register, with or without a Commit (`test_a_write_to_a_read_only_curr_alias_changes_nothing`). A changed SkippingNumerator[11:8] write on a running port is flagged (`test_changing_the_skipping_numerator_high_byte_of_a_running_port_is_flagged`). A mid-stream write to SkippingDenominator_L or _H takes effect in the decoded config without a commit, the running port carrying no skipping (`test_an_immediate_skipping_denominator_write_updates_the_decoded_config`). NumColumns reads its five bits through config_from_commands (`test_num_columns_reads_its_five_bits`). SyncPointOffset 1..5 moves an SSCR's commit row by that many rows (`test_the_sync_point_offset_moves_the_commit_row_by_its_three_bits`).
- `test_native_reference_vectors.py` — wire-level reference checks the core's own encoder
  cannot make: an independent CRC-16 (0xA2EB) and descrambler (seed 0b101010100, taps Q4^Q0,
  No-Toggle) are compared with the demo's planned wire levels, a scrambled channel's LFSR continues across an SSCR that keeps it enabled, every transport checkpoint carries each channel's descrambler state as the independent descrambler leaves it over the full decode's wire bits before the checkpoint (the seed on an unscrambled port; `test_a_checkpoint_carries_the_full_decodes_descrambler_state`), and a windowed DLV replay must
  equal the full decode's bit sample points exactly, over exactly the source-UI range asked for (every bit of a row inside it, none of a row outside it); the No-Toggle rule at 16 bits on a port decoded with ScramblerEn
  forced, and the demo's 8b/10b encoder equal to the standard code tables for every byte (A7 included).
- `test_link_events.py` — PM_Action writes, including a write starting below 0x1011; a write that stops short of PM_Action or starts after it is no event (`test_writes_that_stop_short_of_or_start_after_pm_action_are_not_events`); the action reads as the register's label ('Force_Resync' for value 2), and as its hex value when there is no register map (`test_without_a_register_map_an_action_reads_as_its_hex_value`).
- `test_timebase.py` — `timebase.repeats` counted on every pair across chunk sizes, and the sample-rate range rule (`rate_problem` / `check_rate`, 1 Hz to 1e15 Hz, message pinned). It also covers the direct behaviour of the shared helpers: `to_samples` (rounding, the 0 and 2**63 limits, nan/inf, origin), `drop_nonfinite` across chunk edges, `require_finite`, `same_sample_note` singular/plural and `require_distinct` (`test_to_samples_rounds_to_the_nearest_sample_inside_the_range`, `test_to_samples_refuses_a_time_outside_the_sample_range`, `test_to_samples_counts_from_the_origin_and_leaves_its_input_alone`, `test_drop_nonfinite_reports_the_first_bad_position_across_chunk_edges`, `test_drop_nonfinite_returns_a_finite_array_as_given`, `test_require_finite_names_the_source_and_field`, `test_the_same_sample_note_agrees_with_its_count`, `test_require_distinct_refuses_only_a_repeated_selection`).
- `test_demo_capture_pinning.py` — `demo_capture` pins both the rate and the samples per UI
  when either is given.
- `test_config_csv_family.py` — a config CSV is read once, by the core's reader and its field
  table (oracle `tests/csv_cells.py`): for every non-text row × every cell form of its kind and
  the edges of its domain, the decode's config, Bus Config's and the one Save Settings writes
  hold one value, and Bus Config's notes are the decode's (`test_one_reading_per_cell`); an
  absent row, a bare row, a short row, a blank row and a blank cell read the field's default,
  checked against its source: a fresh swviz Interface and VizConfig for an interface or CDS row,
  data/registers.json's reset for a data-port row, the test's own list for the rows
  registers.json leaves ImpDef (`test_missing_value_by_source`); Save Settings writes every row
  the reader requires and none it does not know
  (`test_every_row_busconfig_writes_is_one_the_reader_knows`).
- `test_visualizer_bound_values.py` — a Visualizer-bound config CSV never holds a value the Visualizer refuses: over each interface field's values the Visualizer's loader refuses exactly the values `visualizer_replacements` replaces, the Visualizer-bound text always loads, and the value written is the nearest one the loader accepts (`test_an_interface_value_the_visualizer_refuses_is_written_as_the_nearest_it_accepts[field]`), except a row rate of 0, which is no rate and is written as the Visualizer's default 3072 kHz with a note saying so (`test_a_row_rate_of_0_is_written_as_the_visualizers_default_rate`); a data-port value loads or is replaced (`test_a_port_value_is_one_the_visualizer_accepts_or_is_replaced[field]`).
- `test_v20_upgrade_notes.py` — a v2.0 config's notes are reported once through Bus Config's Open and the decode's read, and a clean v2.0 file gives none (`test_a_v20_file_reports_each_note_once[case×reader]`).
- `test_device_cell_notes.py` — a DeviceNumber_REG cell naming no device on the bus (past the bus, negative, text, a fraction, a bare prefix) gives one note on a port that is enabled with a channel and none on an empty port (`test_a_device_naming_nothing_gives_one_note_on_a_running_port[cell×enabled]`).
- `test_device_number_sizes.py` — a data port's device reads back as saved through a config CSV whatever its size, and through a workspace, read by `untrusted.loads`, up to the largest float in magnitude (2^1024 − 2^971) (`test_a_device_of_any_size_round_trips[n]`); saved in a workspace, a device past it (from 2^1024 − 2^971 + 1, the band below 2^1024 − 2^970 where `float()` still rounds included) reads as `untrusted.loads` reads the number, ±Infinity, which is no number, with a note, from the file and the saved dict alike, by one rule (`untrusted.int_as_read`) (`test_a_device_past_a_floats_range_reads_from_a_workspace_as_the_file_holds_it[n]`), and a saved NaN or ±Infinity device reads as no number, Unset of its literal, with a note (`test_a_saved_non_finite_device_reads_as_no_number`).
- `test_fcp_unused_rule.py` — one rule, `csv_handler.fcp_unused`, decides which ports' FCP registers BusConfig's `clear_unused_fcp` and the Visualizer's save write as 0, for FlowMode 0..3 and with the rule replaced (`test_one_rule_decides_which_fcp_registers_both_writers_clear`).
- `test_model_failure_paths.py` — the model's failure paths, each executed: the CLI names a config it cannot build from and an output it cannot write, a register-map text of no known format is refused, Export Bus Grid as Visualizer settings says it could not write; and the CLI, that export and the JSON export each show the note of a value a Visualizer-bound file replaces (`BusConfig.visualizer_notes`). Dropped value labels of fields across bytes are counted per register and field (`test_dropped_value_labels_are_counted_per_register_and_field`), and the 8 MiB and 16 MiB limits the guides state are the readers' (`test_the_documented_byte_limits_are_the_readers`).
- `test_model_writer_rules.py` — a negative EnableCh_REG the Visualizer model holds reloads from its saved text (`test_a_negative_cell_the_visualizer_holds_reloads_from_its_saved_text`); a saved packed CDS guard sets the polarity only when the saved config holds none (`test_a_packed_guard_sets_the_polarity_only_without_a_saved_one`).
- `test_regmap_shapes.py` — a register map can never stop start-up: each of `hostile_values`' numbers and texts, a list, an object and null at every place of a small map, a container included, is read or refused whole, and `$SWI3S_REGISTERS` naming it still gives a map (`test_every_shape_at_every_place_is_read_or_refused[path]`); a non-list `fields`, a field or register that is not an object, a value of another kind and an offset span past its block are reported and skipped (`test_a_damaged_entry_is_reported_and_skipped`); a map whose blocks, registers (an array row's every member), fields, addresses and names hold over `MAX_REGISTER_MAP_BYTES` (each entry `ENTRY_BYTES`, each name its UTF-8 bytes) is too large and start-up uses the bundled map with one note (`test_a_map_that_builds_past_its_limit_is_too_large[shape]`: array rows with 65,536-digit names, 20,000 blocks over every address), a map holding exactly the limit is read and one byte past it refused (`test_a_map_is_read_up_to_its_limit_and_refused_past_it[small|array|blocks]`), the bundled map holds under a tenth of it (`test_the_bundled_map_holds_well_under_the_limit`); an oversized map is too large, a map that is not UTF-8 reads as any text file with one note, and a FIFO is refused unopened (`test_an_oversized_map_is_too_large`, `test_a_map_that_is_not_utf8_is_read_as_any_text_file_is`, `test_a_fifo_is_refused_without_being_opened`).
- `test_config_text_roundtrip.py` — save then load is the identity for text: a Name, a Description and a device that is not a number holding edge white space, tabs, CR, LF, CR LF, commas or quotes read back exactly from a workspace's saved form, a config CSV's text and its file (`test_saved_text_reads_back_as_written[text×route]`); a lone surrogate reads as U+FFFD with one note (`test_a_lone_surrogate_reads_as_a_replacement_character_with_one_note`).
- `test_config_csv_one_text.py` — every reader of a config CSV reads one text: UTF-8, UTF-8 with a byte-order mark, UTF-16 and UTF-32 LE and BE with one, cp1252 and Latin-1 copies of a config (non-ASCII in a Name, a Description and next to a value) read the values and notes of its UTF-8 copy, plus one note naming an encoding that is not UTF-8, in Bus Config, the decode (whose settings carry the text, no path), the expected registers, the import warnings, the column count and the Import Visualizer CSV dialog (which compares the text and refuses none of them), and the capture probe refuses each as a config; `swi3score.read_config(text).fields` reads the UTF-8 copies alike and refuses the others as not UTF-8 text (`test_one_text_for_every_reader[encoding×reader]`); Bus Config and the decode's read report one list of notes (`test_every_reader_reports_the_same_notes`), and a DisplayFields cell holding a letter other than s, c and b gives one note in both, for a current file and a v2.0 one (`test_displayfields_letters_it_does_not_read_are_noted_by_every_reader[version]`). A field given on two rows takes its last copy whole, whether that copy is short, blank or unreadable: Bus Config, the decode and `config_from_csv` read the file with the last copy alone, with one more note saying the row appears twice (`test_the_last_copy_of_a_repeated_row_supplies_every_cell[key×last]`). The dialog and the probe tell a config from a capture by `visualizer_csv.is_config_file`, which reads the whole lines of the file's first 64 KiB as the readers read the file: every start of a file reads as the characters it holds whole (`test_the_start_of_a_file_reads_as_the_whole_file_reads[encoding]`, `test_bytes_no_more_bytes_complete_read_as_the_whole_file_does`), a line the read cuts is not read (`test_a_line_the_sniff_cuts_is_not_read[first×encoding]`), and a path that is not a file is refused (`test_the_sniff_refuses_a_path_that_is_not_a_file`, `test_the_import_dialog_refuses_a_path_that_is_not_a_file`).
- `test_config_csv_bytes.py` — a config CSV's bytes become text by one rule in every reader (Bus Config's Open, `read_config_text`): a UTF-8 byte-order mark is dropped, UTF-8 reads as itself, other bytes as Windows-1252, else Latin-1, with one note naming the encoding, and a file over the size limit is refused naming the file (`test_bytes_read_once[encoding×reader]`).
- `test_config_codec_roundtrip.py` — each config-CSV writer inverts its reader, per target:
  every field of the table at the ends and middle of its domain, and 86 row rates (0 and
  rates to nine decimals among them), reads back from an Analyzer-bound text as written, the
  only notes those on values the reader keeps and names (a Reserved encoding, a rate of 0)
  (`test_analyzer_roundtrip_exact`); a Visualizer-bound text loads in the Visualizer's reader
  for every row rate, 0, negative, fractional, non-finite and past 48000 kHz written as 3072 and
  named (`test_visualizer_text_loads`); every cell swviz writes reads back as written, negative
  binary fields included (`test_swviz_every_cell_reparses`); a v2.0 file's upgrade decodes its
  EnableCh_REG as the file does (`test_upgrade_snapshot_decodes_as_read`).
- `test_saved_authoring.py` — a saved authoring config is read as a config CSV is: each of 36
  literals (in and out of every domain, 64-bit edges and past them, past float range, fractions,
  NaN, Infinity, flags, texts, null, empty containers) as a saved value and as the CSV cell of
  every field gives the same config and notes, apart from seven differences declared by policy
  (`test_saved_and_csv_judged_alike`), each of which occurs
  (`test_every_declared_difference_occurs`); any number at a saved device disables the port
  unless it names a device of the bus (`test_a_saved_device_that_names_no_device_disables_its_port`);
  an in-memory integer past the digit limit reads (`test_a_saved_config_with_any_integer_returns`);
  a saved default label reads as no name (`test_a_default_label_reads_as_no_name_on_the_workspace_route`);
  the saved form reads back as written (`test_the_saved_form_reads_back_as_written`); the older
  scalar and packed guard and tail keys stand for every source
  (`test_the_older_saved_guard_and_tail_keys_read_for_every_source`).
- `test_device_refs.py` — a data port's device (Device, Manager, Unset) through each codec:
  15 DeviceNumber_REG cells (negative, 0, 11, 12, 99, 2^40, past 64 bits, not a number,
  blank) with and without the ManagerDataport flag read, save and reread as the same device
  and decode alike, only the flag making the Manager (`test_csv_device_roundtrip`); every
  device survives a saved workspace and a CSV through a workspace saves its cells
  (`test_workspace_device_roundtrip`), an older workspace's -1 with no `manager` key is the
  Manager; a legacy upgrade makes the Manager only from In Manager and disables a port whose
  number names no device, noted (`test_legacy_device_number`); a device that is not a whole
  number disables the port, is noted and is saved as written, a blank one read as `none`
  (`test_unreadable_device_disables`); a Visualizer-bound text writes 12 for it, named.
- `test_config_csv_bom.py` — a config CSV with a UTF-8 byte-order mark keeps its first field; a current-format file with a BOM reads as without one in the native loader and the Visualizer engine.
- `test_cds_guard_polarity_row.py` — the per-source CDS guard's enable and polarity in
  BusConfig, the native loader (`swi3score.read_config(text).fields`) and the CSVHandler: the polarity
  row alone, with the scalar or the per-source enable, over a scalar polarity, a scalar
  polarity with the guard off or with the per-source enable, and a legacy file read the same
  `cds_guard_enable` and `cds_guard_polarity` in all three, with no note about the polarity
  (`test_the_three_loaders_read_enable_and_polarity_alike`,
  `test_the_three_loaders_read_a_legacy_guard_alike`); both writers write the polarity row
  back as read, and a round trip keeps polarity 1 with the guard off; a disabled guard's
  polarity is bit 2 of its expected CDS register; a saved workspace holding the packed
  `cds_guard` (0, 1, 2) or the scalar guard keys loads with no note and saves the two fields;
  a guard cell is drawn only where the guard is enabled, with that source's polarity
  (`test_a_guard_cell_is_drawn_only_where_the_guard_is_enabled`).
- `test_guard_dialogs.py` — the three guard controls of the authoring panel (the data port
  guard, the FCP guard, the per-source CDS guard): each keeps its polarity across Enable off
  and on, OK writes both fields and Cancel neither (the CDS guard only through both its
  dialog's and CDS Settings' OK), the panel's guard cell shows the polarity with the guard
  off, and the guard summary names a disabled guard at polarity 1.
- `test_config_csv_row_aliases.py` — the older spellings of the per-source CDS rows, in
  BusConfig, the CSVHandler and the native loader. Both writers write only the
  `CDS_<field>_REG_PerSource` names (`test_both_writers_write_the_current_names_only`); each
  row under its older spelling, and all five together, read as the file with the current
  names: the same values, registers and warnings, and the row takes effect
  (`test_a_row_under_its_older_spelling_reads_as_its_twin`,
  `test_a_file_with_every_older_spelling_reads_as_its_twin`); a
  row in both spellings reads as the current name given twice, the later row used, and the
  three readers report the repeat
  (`test_a_row_in_both_spellings_is_a_repeated_row`).
- `test_visualizer_handover_request.py` — a handover is a device's request: the requesting device's own data, port guard or port tail in its handover column is not a clash and keeps the marker, and another device's write clashes with the request.
  Another device's guard or tail clashes with the handover request, each case having a control with the guard or tail off; an override key must name a config row. The own-device cases also assert the bit is not in the model's bus_clashes; the other-device cases assert it is.
- `test_session_guessed_framing_warning.py` — a known column count framed with no CRC-valid command raises an import warning naming the first samples (not for a generated demo). A column count a resync re-detected without a commit raises one naming the old and new count and the sample (`test_a_column_count_re_detected_without_a_commit_warns_with_its_counts_and_sample`), Each guess site (`Decoder.guesses()`) gets a note for its first five entries and one counting the rest (`test_the_report_names_the_first_samples_and_counts_the_rest`). `framing_guesses.py` reads the framing sites.
  A step that decodes more than once warns once, for the decode it keeps. Two decodes guessing at the same samples give one note in one collector (`test_two_decodes_with_the_same_guess_report_it_once`).
- `test_dock_showing_gui.py` — the cursor tick refreshes a dock only while it is on screen; a tab behind another is not showing until it is raised, and raising it refreshes it at once.
  Raising the Registers tab shows the PHY block in force at the cursor (`test_raising_the_registers_tab_shows_the_phy_block_in_force_at_the_cursor`); the CDS test has a positive control (the tick refreshes the CDS dock while it is raised). A CDS or Samples pane floated from behind another tab is windowed at the cursor once the layout settles (`test_floating_a_tab_behind_another_refreshes_it_at_the_cursor`).
- `test_load_cancel_gui.py` — a decode in flight is cancelled through `Decoder.cancel()` when the window closes or a newer capture is opened, and the window shows the closing notice; a re-decode is not cancelled by opening another capture; a real decode stops promptly on close. A re-decode's decoder, a workspace Link's decode and the re-decode its saved what-if starts reach the load worker, so the close cancels each (the decode held until `cancel()` reaches its decoder); inside `announcing_decoders` every decoder a Session runs on that thread is handed over before it runs, and none on another thread.
  The close tests close the window (closeEvent) rather than calling join_worker_threads directly. A Locate Sub-Capture done or failed delivered after the close opens no message box and no import warnings, and places no cursors. The real-decode close test checks that the decode stopped before the end of the capture, within half the wait bound. A load emits exactly one of done, failed and cancelled: a decode that fails before a cancel is seen reports failed alone (`test_a_decode_that_fails_before_a_cancel_reports_failed_alone`).
- `test_open_config_csv_errors_gui.py` — a config CSV the reader cannot parse is reported naming the file by Open Capture and by the authoring panel, and the error does not escape the Qt slot.
- `test_window_state_declared.py` — MainWindow declares its load and locate state in `__init__`. Clear All Filters, after the kind, device and group menus, Errors Only and the text each set a criterion, shows every row with no criterion active and the title plain, tests each row once and refreshes the timeline ticks once (`test_clearing_every_filter_clears_each_criterion_and_tests_each_command_once`). A batch that changes the criteria tests nothing inside it and each row once at its end (`test_a_batch_that_changes_the_criteria_tests_each_row_once_at_its_end`); an empty batch, setters writing the current values, or a change undone inside the batch test none. Row tests are counted at the source model's command_at when called from filterAcceptsRow. The ribbon, the Audio, Capture and Samples views and the dock title bars answer through public accessors that agree with what they hold, and there is at least one title bar; that main_window.py uses them is test_main_window_source.py's.
- `test_run_scripts.py` — win32 only, marked `platform` so the guest scope runs it; runs run.ps1 under PowerShell against a stub venv and a stub swi3s_studio.app, and checks the headless/GUI launch choice for -o, -o=, --output, the --o..--outpu prefixes and -h/--help, and that -O and -H announce the window, and that a decode core at the checkout root that cannot load stops the launch naming the file and its `Remove-Item` command, before any install, build or app start, as run.sh's does (`test_a_root_core_that_cannot_load_stops_the_launch`; run on the Windows guest).
- `test_container_headers.py` — one parse of each container header. A version-0 header
  (`saleae_binary.read_header`), read by the `.bin` pair, the `.sal` v0 member whole and
  windowed, and the probe: an initial state of 2, 256, 2**31-1 or 0xFFFFFFFF on either line
  is read as its bit 0 with a note; an end time before the begin time, nan or ±inf is noted
  and no bound, and the probe's duration is finite and the loader's span; 1 or 5 times
  before the begin time or past the end time are kept, counted and noted with the first; a
  header within its bounds gives no note. A version-0 pair's end times, as a `.bin` pair and as a `.sal`'s two channels, equal, one ×10 or 1e300,
  both 1e300 or one nan, under a begin time of 0, −1 µs or −0.5 s: two that differ give one
  warning naming both in the load and the probe, and the probe's duration is the loader's
  span from the begin time to the last transition (`test_v0_pair_end_times`); a third version-0 channel the probe does not price as the load's pair gives no end-time note and leaves the duration the pair's (`test_the_probe_counts_only_the_v0_channels_a_load_reads`); the probe prices the pair the Open Capture dialog offers first, and its end-time note and duration are that default load's, for three channels whose quiet one ends 10× later and four wired as Links (`test_the_probe_prices_the_pair_the_open_capture_dialog_loads_by_default`); a version-0 channel holding fewer times than its header counts, refused by the load as truncated, is noted by the probe with the same reason, as a `.bin` pair or a `.sal` (`test_the_probe_notes_a_truncated_v0_channel_the_load_refuses`). A `.wfm` header (`wfm._header`): a curve starting
  at any even offset inside the header, through the curve buffer start or the data start, is
  refused by `read_header` and `read_wfm`, one just past it is read; a postcharge start before,
  at or one byte past the data start, or a file cut short of its curve, is refused by
  `read_header` with `read_wfm`'s error word for word
  (`test_wfm_read_header_refuses_what_read_wfm_refuses`); a negative vertical
  scale reads relative to the swing (`test_wfm_negative_scale_reads_relative_to_swing`).
- `test_wfm_header_checks.py` — a `.wfm` sample interval must be positive and give at most 1e15 Hz, in `read_wfm` and
  `read_header` alike (the probe offers no such pair); the label is the base name under either separator.
- `test_api_decode_temp.py` — a config CSV is handed to the decode as text: `api.decode`, `api.decode_capture`, a Session and its fork write no copy of it, a legacy one included, and a fork reads its Session's text (`test_decode_writes_no_copy_of_the_config`, `test_a_session_and_its_fork_read_the_text_and_write_no_copy`).
- `test_api_decode_inputs.py` — `api.decode` reports a forced column count outside 2..32 (the count is then detected) and leaves out a scrambler override whose key is not a (device -1..11, port) pair, each with an import note as Session gives (`test_a_forced_count_outside_the_range_is_detected_with_a_note`, `test_a_scrambler_override_with_a_bad_key_is_left_out_with_a_note`); an in-range count raises no note; a native core of another ABI is refused with the rebuild message (`test_a_bare_source_decode_refuses_a_core_of_another_abi`) (core, no widgets).
- `test_core_model_store_rules.py` — (marked `platform`: text encodings and a subprocess import) flow-controlled PDM native rate: a PDM port keeps the core's bit rate in flow modes 0-3, a normal port reports the rate the core supplied, and a flow-controlled port (modes 1-3) measures its bit rate on the bits' own positions of a jittered, gapped schedule (`test_a_flow_controlled_pdm_port_measures_its_bit_rate_on_the_bits_own_positions`), and register-map JSON and importer rules.
- `test_tooling_config.py` — `pyproject.toml`, the requirements files, CI and the launchers
  agree.
  `tools/bundle_constraints.txt` pins PySide6, PySide6_Essentials, PySide6_Addons and shiboken6 to one exact version of a release series the vendored Qt for Python `NOTICE.txt` names on its 'reviewed for this notice' line (`test_the_bundle_constraints_pin_every_qt_for_python_wheel_to_one_reviewed_release`), and both requirement files state the same PySide6 floor (`test_the_pyside6_requirement_floor_is_the_same_in_both_requirement_files`).
  CI's package job installs psutil alone, constrained by requirements.txt, before the smoke tool, which runs its children through tools/proctree.py (`test_ci_gives_the_smoke_tools_interpreter_psutil_at_the_requirements_pin`).
  The runtime requirements of pyproject.toml and requirements.txt are one set, compared both ways by name, specifier, extras and marker, and the setuptools build requirement is the one requirements-dev.txt installs; swi3score is no package-index dependency; the headless mode has a console script; every installed data file exists, the user guide among them; .gitignore repeats no rule and its comments tell no story; CI pins every action of every workflow (ci.yml and cla.yml) to a full commit, declares read-only repository permissions at the top level with no job setting its own, runs the leak scan in the lint job itself, and installs the wheel into a clean environment and runs `tools/package_smoke.py` on Linux and Windows; the CLA job's one condition is a pull_request_target event, or a comment on a pull request (not an issue) that is `recheck` or the configured sign phrase, and every bot is exempt through the one `*[bot]` allowlist pattern; requirements-dev floors coverage 7.10 and pytest-cov 7.0 for the subprocess option; package_smoke installs from a copy of the files a commit can carry, without an earlier build's build/ or *.egg-info, a tracked file deleted from the working tree, or anything ignored (`test_the_smoke_tool_installs_from_the_files_a_commit_can_carry`), names the installed data files and checks where the installed lookups resolve and that the icons shipped, the same data files and icons from a checkout whose path holds glob characters, with a data-files entry or icon glob that matches nothing a problem (`test_the_smoke_tool_reads_a_checkout_at_any_path_and_refuses_an_entry_matching_nothing`), reads the CLI's model file as a bus model (a JSON object with positive row and column counts and a non-empty bit map; `test_the_smoke_tool_reads_the_cli_model_file_as_a_bus_model`), copies the tree when git is missing or fails, leaving out the root's build/, dist/ and native/build/ and any .git, __pycache__ and *.egg-info (`test_the_smoke_tool_copies_the_tree_when_git_is_not_usable`), while a build/ deeper in the tree is copied (`test_the_smoke_copy_without_git_keeps_nested_build_dirs`) and names an interpreter that cannot report its prefix (`test_the_smoke_tool_names_an_interpreter_that_cannot_report_its_prefix`); three of the package_smoke tests are marked `platform`; CI sets a time limit on every job; run.sh reads every spelling of -o and -h the parser accepts as headless and opens a window for everything else (marked `platform`, needs bash). Every Ubuntu job installs .github/ubuntu-runtime-packages.txt and fails if QtMultimedia or its FFmpeg plugin cannot resolve a library (`test_every_ubuntu_job_installs_the_runtime_package_list_and_checks_it`); the same ldd step runs locally on Linux (`test_qt_multimedia_resolves_every_library_it_loads`, marked `platform`, skipped elsewhere).
- `test_exclude_patterns.py` — no exclude or ignore pattern drops a source path (core, no widgets). Every pattern of .gitignore, ruff's resolved `exclude`, mypy's `exclude`, coverage's `omit`, pytest's `norecursedirs` and package_smoke's copy without git is read from that tool's own configuration and instantiated, as a file and as a directory, at two depths in each source tree (swi3s_studio, tests, tools, data, native, docs, visualizer_examples); the tool's own matcher (`git check-ignore --no-index`, `ruff check --show-files`, mypy's and coverage's matchers, pytest's `fnmatch_ex`, `package_smoke.copy_ignore`) keeps every instance unless the pattern names only a never-source name, a dot-name or one of `__pycache__`, `__pypackages__`, `site-packages`, `node_modules`, `buck-out`, `*.egg-info`, `*.py[cod]`, `dev_docs` (`test_no_exclude_pattern_drops_a_source_path`), and every anchored pattern still leaves out the root output it names (`test_every_anchored_pattern_excludes_its_own_location`); the names go to `git check-ignore` and back as NUL-ended UTF-8 bytes, every one reported, so each reaches git as written, a newline, a space and a non-ASCII letter included (`test_every_name_reaches_git_as_written`). Every package module whose path holds build, dist or scratch is type-checked (`test_every_package_module_is_type_checked`, through mypy's own source finder) and linted (`test_ruff_lints_every_package_file`); pyproject's ruff `exclude` holds every entry of ruff's default list, an entry `./X` standing for the default `X` (`test_ruffs_copied_defaults_match_its_own`), so a ruff upgrade that adds a default fails here; every test file is at the top of tests/, the only place the gate and changed_tests look (`test_every_test_file_is_at_the_top_of_tests`).
- `test_tooling_conftest.py` — the suite's own fixtures in `tests/conftest.py` (marked `gui`): the per-test window teardown undoes the test's monkeypatches while the windows still hold them, so a pytest that undoes an instance patch by deleting the attribute passes (`test_a_patch_on_a_window_is_undone_before_the_window_is_emptied`; the test runs the teardown itself and asserts after it); the modal guard and the slot-exception guard keep their own patches, so both stay in place when the test's `monkeypatch` is undone, by the test or by the window teardown before it empties and collects the windows (`test_the_guards_stay_in_place_when_the_tests_patches_are_undone`). The window teardown requests both guards, so in a scratch run under tests/conftest.py both are in place while the teardown closes a window, and a test's patch of a guarded entry point leaves the original on the Qt class (`test_the_guards_hold_through_the_window_teardown_and_leave_no_stub_behind`). `SharedCompute` reads back an input evaluated before, keeps the `MAX` most recently used inputs, calls the real function while off, and in audit mode refuses a read the real function no longer agrees with (`test_shared_compute_reads_back_bounds_its_memo_and_audits`); in a scratch run, a module with `shared_compute` reads an input back across its tests, through `compute` and `_leg_margins`, a test taking `monkeypatch` or lifting the toggle ceiling computes afresh, and the next module calls the real `compute` and `_leg_margins` (`test_shared_compute_is_off_where_a_test_patches_and_gone_after_its_module`, marked `platform`). A test id longer than `conftest.MAX_TEST_ID` (1000 characters) stops the run at collection, since Windows refuses the `PYTEST_CURRENT_TEST` variable above 32767; a parametrized case holding large data names itself with `ids=`. Every test reads `conftest.AMPLE_FREE_MEMORY` (64 GiB) as the free memory, so the decode's memory watchdog and the load guards act the same on every machine and under any number of parallel test processes; a test of those rules sets its own reading, and a test of the reading itself requests the `real_free_memory` fixture (`test_every_test_reads_ample_free_memory_and_a_decode_runs_below_the_machines_floor`, `test_a_test_requesting_real_free_memory_reads_the_machine`). The per-test teardown closes and deletes every top-level QDialog a test left, shown or not, that no wider-scoped fixture owned (`test_no_top_level_dialog_survives_the_test_that_left_it`), a dialog a wider-scoped window caches during the test included (`test_a_dialog_an_older_window_caches_survives_the_test_that_opened_it`), including a dialog class Qt defines (`test_a_dialog_class_qt_defines_does_not_survive_the_test_that_left_it`). The dialogs are recorded as they are built; the teardown never lists `QApplication.topLevelWidgets()` (`test_the_window_teardown_does_not_list_the_top_level_widgets`). The default font resolves to an installed, proportional family, so text measures as glyphs rather than missing-glyph boxes; on Windows, where Qt's offscreen platform reads only the fonts folder the wheels do not ship, it is Segoe UI from the system's fonts (`test_the_default_font_is_an_installed_family_that_draws_text`).
- `test_tooling_snr.py` — the SNR helpers of `tests/conftest.py` (`core`, no widgets): `worst_snr` reads every sample of a stream, a slip in the partial last window or in the tail of a window longer than the 4096 samples `tone_snr` reads included.
- `test_release_faults.py` — the release tools on every path a named file cannot be read by (`tests/fault_fs.py`'s `READ_FAULTS`: missing, a directory, no permission, a dangling link, a link loop, through a file, a name too long): leak_scan's `--text=` file and its `$SWI3S_LEAK_PATTERNS` file exit 2 naming the file, with no traceback; publish_tree's `--message-out` file that cannot be written (a directory, through a file, a name too long, a read-only folder) is a named failure. A gzip or zip member is read up to leak_scan's member limit and not one byte past it, and the name review reads a file up to its size limit (`tests/boundary.py`'s points). Every refusal a child or a reading raises is executed: git missing or refusing the blob reader, an export of a revision git cannot list, a refused baseline read, a zip that is no zip, an encrypted member in the name review, a working copy deleted or unreadable beside its blob, a text side that is not UTF-8, a failed `git merge-file`, and a word alignment whose `git diff` fails or pairs no words (`test_a_word_alignment_that_fails_or_does_not_pair_the_words_is_an_error`, `test_the_whitespace_judgement_refuses_when_git_diff_fails`). A blob read cut or bent anywhere (no header, a header without its newline, a missing object, a size that is no number, content cut short, no newline after it, an object that is no blob, the second record cut) is unreadable naming the path (`test_a_blob_read_cut_or_bent_anywhere_is_unreadable_naming_the_path`). Over three records (one empty, one without a final newline), a byte deleted or a newline, letter or digit inserted at every position, each record's size off by one or two, a bent header (a doubled blank, a leading zero, a sign, a trailing blank, another id) and trailing bytes are each unreadable naming a path (`test_a_blob_read_one_byte_off_anywhere_is_unreadable_naming_a_path`). A git that refuses (a stand-in on PATH that exits 128 for one command line and runs git otherwise) at each git call of the three tools is a refusal, never a pass: each of check 3b's nine calls (`test_check_3b_refuses_when_any_git_call_fails`), the leak scan's index, untracked, blob and revision listings, exit 2 (`test_the_leak_scan_exits_2_when_any_git_call_fails`), the name review's baseline listing and blobs (`test_the_name_review_refuses_a_baseline_when_any_git_call_fails`), publish_tree's export, graft, check 7 and mode listings (`test_publish_tree_refuses_when_any_other_git_call_fails`), and a `git status` that fails warns that uncommitted changes are not ruled out (`test_a_git_status_that_fails_warns_that_changes_are_not_ruled_out`); each case passes with a working git first. Every reader of an assembled tree (the leak scan, the name review, checks 2, 3b and 7) fails closed, naming it, on a file or a folder without permission (`test_every_reader_of_a_tree_fails_closed_on_a_path_it_cannot_read`). The limits at their real values: the name review's 4 MB, a zip member's 64 MB, the 160 characters a listing prints of a side, and the 8 KB head a NUL decides the reading by, each at the points of `tests/boundary.py` (`test_the_name_review_reads_up_to_its_real_size_limit`, `test_a_member_at_the_real_limit_is_read_and_one_byte_past_it_is_not`, `test_a_side_is_printed_whole_up_to_the_cut_and_cut_one_character_past_it`, `test_a_nul_inside_the_8_kb_head_and_one_past_it_choose_the_reading`). File-mode and symlink cases skip on Windows.
- `test_release_git_config.py` — the release tools read no git configuration: every git call of `leak_scan`, `publish_tree` and `name_review` goes through `leak_scan.git` (`test_every_git_call_of_the_release_tools_is_isolated`), and each key of the sweep (28 key and value pairs: the diff keys that change hunks, prefixes or colour, the line-end, quoting, big-file, attributes and excludes keys, the merge conflict style, the log signature and encoding keys), set in the repository's configuration, a global one (as `$HOME/.gitconfig` and `$XDG_CONFIG_HOME/git/config`), a system one (through a git on `PATH` that names it, or `%PROGRAMDATA%` on Windows) and the environment, leaves check 3b's problems and digest, the tree and blob listings, the name review's words and the leak scan's working-tree files and blobs as they are with none set (`test_a_git_configuration_key_changes_no_verdict`; fused hunks through `proctree.run` itself in `test_check_3b_reads_no_configuration_through_its_own_runs`), as do `GIT_DIFF_OPTS`, `GIT_EXTERNAL_DIFF` and `GIT_CONFIG_PARAMETERS` (`test_a_git_environment_variable_changes_no_verdict`). A key planted as a global or a system configuration is read by a plain git and not through `leak_scan.git` (`test_the_wrapper_reads_no_global_or_system_configuration`; skipped on a Windows git that reads no `%PROGRAMDATA%` configuration). A graft in `info/grafts`, a `shallow` file and a replace ref that make upstream's head a root commit leave every check's output as it is (`test_a_graft_or_a_replace_ref_changes_no_verdict`).
- `test_release_interrupt.py` — an interrupted release tool leaves no descendant running and no child unreaped: publish_tree's native core build, its suite on the assembled tree, its leak scan and name review steps, and leak_scan and name_review run whole (their git a stand-in), each with a stand-in child whose leaf is in a session of its own (`tests/proc_shapes.py`), under SIGTERM, SIGHUP, SIGINT to the tool and SIGINT to its group; the tool ends within proctree's grace plus a margin. POSIX only.
- `test_publish_tree_build.py` — the `publish_tree` export and command line; a graft that shadows a file (a release commit carrying an upstream-owned file) fails `--check-published`. The throwaway repositories ignore the machine's global and system git configuration; the exec-bit tests assert git's recorded modes on Windows. A blob git cannot return stops the export naming its path (the read-only loose object is made writable before it is removed, so it runs on Windows); the tree listing is from the repository root whatever directory git runs in; check 7 reads a repository that names its objects by sha256; an assembled file or directory that cannot be read is named, not reported missing; check 3b catches a revert under any diff configuration (core.quotePath=false and a merge conflict style included) and of a file whose path git quotes (a tab, a double quote); --check-published refuses --message-out, --approve-names, --approve-conflicts and --preview, and --record-sync is an unknown option.
- `test_analog_csv_rows.py` — analog CSV rows: a line ending in a comma, row numbers in
  messages, the inferred rate. The preamble's Sample Interval is reported when it is no usable time (nan, inf, 0, negative, text, below 1e-15 s or above 1 s), is silent at the limits of its range, 1 s and 1e-15 s (`test_a_usable_preamble_interval_is_not_reported`, parametrized), and a subnormal interval or time step is refused by file name through the Session (`test_a_subnormal_preamble_interval_or_time_step_is_not_a_bare_overflow`). A file of non-numeric rows is scanned within a bound (`test_a_file_of_non_numeric_rows_is_scanned_within_a_bound`), and a row with a blank TIME cell is reported as having no TIME value, not as short (`test_a_row_with_no_time_cell_is_reported_as_such_not_as_short`).
- `test_audio_view_mixed_playback.py` — a mixed playback starts each data port at its own start time, the cursor sweep waits for the swept stream's first sample, and the channel menu shows the tooltip of its disabled Evenly Spaced entry. play() sweeps against the data port reaching furthest, from that port's own first sample, and the cursor does not move until the sink has played that lead. The capture rate is twice the play rate, so a lead is converted from capture samples to frames at the play rate (checked at two play rates). A Play records the streams of unknown rate it plays at the assumed rate. The mix read a block at a time equals it read whole (`test_a_mix_read_in_blocks_is_the_whole_mix`). The channel menu's Evenly Spaced entry is disabled with its explanation for an evenly arriving stream, and offered with no tooltip of its own for an irregular one. On CI (GITHUB_ACTIONS=true) on Linux, a playback test fails rather than skips when QtMultimedia cannot load, naming the import error; elsewhere it skips (`conftest.require_qt_multimedia`, `test_playback_fails_rather_than_skips_on_ci`, marked `platform`).
- `test_authoring_dialog_entries.py` — the Authoring dialogs commit only entries inside their
  ranges (the Flow Control dialog stays open with the entry marked), and CDS Settings opens for
  any stored bit width.
- `test_grid_view_export.py` — a Bus Grid whose PNG raster would exceed `_MAX_PNG_BYTES` (1 GiB) raises an OSError naming 'too large for a PNG' and SVG, writes no file, and still exports as SVG (`test_a_grid_too_large_for_a_png_says_so_and_still_exports_as_svg`). A grid image that fails to write leaves the previous file (`test_a_grid_image_that_fails_to_write_leaves_the_previous_file`).
- `test_authoring_entry_commit.py` — the Authoring panel commits a typed cell only when it is a
  valid entry; a blanked cell commits its row minimum. A blanked interface field shows the minimum it commits, and the test pins each attribute's minimum, and a blanked data-port cell shows 0 (`test_a_blanked_interface_field_shows_the_minimum_it_commits`, `test_a_blanked_data_port_cell_shows_the_0_it_commits`). The CDS Tail Width dialog offers 0, 1 and 2 only (3 is Reserved) (`test_the_cds_tail_dialog_offers_only_the_widths_the_register_defines`). The data-port identity dialog keeps a number outside 0..31 and the name unless edited (`test_the_identity_dialog_keeps_what_was_not_edited`), and stores a typed 'DP<n>' as auto-following (`test_the_identity_dialog_stores_a_typed_default_name_as_auto_following`). A row rate the box rounds is not rewritten by an unrelated commit (`test_a_row_rate_the_box_rounds_is_not_rewritten_by_an_unrelated_commit`). Typing the rounded Row Rate text over a finer model value commits the typed value, while a box that was not typed in is never the source of a commit (`test_typing_the_rounded_row_rate_over_a_finer_one_commits_it`). A populate forgets what was typed into the row-rate box (`test_a_populate_forgets_what_was_typed_into_the_row_rate_box`).
- `test_bus_config_reading.py` — BusConfig reading beyond the cell grammar (which
  `test_config_csv_family.py` covers): the per-source lists of a saved config (padded with the
  field's own default, reported when of the wrong length or kind), a saved config's unknown keys
  and data ports past the 12th, DisplayFields letters other
  than s, c and b (`test_display_fields_letters_other_than_scb_are_reported`), the scalar
  CDS_DriveType row, lone-CR line endings, a DeviceNumber_REG naming no device disabling the port
  as the decode does, a Name of "DP<slot>" or "DP<number>" reading as no name
  (`test_an_unnamed_port_stays_unnamed_through_a_csv_save_and_load`), and `to_csv_file` keeping
  the old file when the write fails.
- `test_command_filter_grammar.py` — the Filter Expression: generated term/and/or trees match a brute-force evaluation within the limits (32 nested parentheses, 256 terms) and raise `FilterError` naming the limit past them, also from a caller near the recursion limit (`test_generated_trees`); free text over the grammar's alphabet matches the frozen 3.3.1 parser within the limits, operators touching punctuation compared with the stated grammar instead (`test_free_text_against_331`); in a child, the proxy filters or refuses every shape up to 3,000 operands and nesting (`test_no_crash_at_any_size`); Python calls per row are bounded per shape (`test_flat_chain_cost_is_constant`, `test_or_of_and_cost`, `test_chain_nesting_cost`); operators are whole words (`test_operators_are_whole_words`); a typed or restored expression past a limit keeps the filter in use or is held as refused (`test_a_typed_expression_past_a_limit_keeps_the_filter_in_use`, `test_a_restored_expression_past_a_limit_is_kept_and_reported`).
- `test_ui_inflight.py` (harness `inflight.py`) — each kind of re-decode held in flight while an action is taken, alone or between two requests, ends with the window `inflight.sequential` gives (`test_in_flight_equals_sequential`); a decode reader opens only after the landing (`test_a_decode_reader_waits_for_the_landing`); no load starts under one (`test_no_load_starts_under_a_decode_reader`); a waiting action keeps its Link and sample (`test_waiting_binds_request`); SSP steps and sets, Auto among them and a generated mix from a row and from Auto, asked behind a waiting action land on the row they land on in order (`test_ssp_steps_and_sets_behind_a_waiting_action_land_in_order`); a step asked from Auto while a re-decode runs reads the cursor's bus row only once it lands (`test_a_step_from_auto_reads_the_cursors_row_once_the_redecode_lands`); a waiting Save runs at close (`test_waiting_save_runs_at_close`); one landing message (`test_status_one_landing`); decode inputs are read only where the decode is stable (`test_decode_inputs_are_read_where_the_decode_is_stable`).
- `test_workspace_open_kept.py` — a setting changed while a workspace opens is kept and named (`test_change_during_open_kept`); the window's own layout passes keep nothing (`test_open_no_user_action_dirty_empty`); a window-system resize and a divider drag are kept (`test_user_resize_kept`, `test_user_timeline_drag_kept`).
- `test_view_state_owned.py` — the filter remembered is the one applied (`test_remembered_is_applied`), a refused saved filter is kept (`test_refused_filter_kept`), the Audio window survives every sequence and rebuild (`test_window_owned_by_pane`, `test_window_survives_rebuild`, `test_ssp_holds_window`), bookmark lines belong to their track, Hide Clock is per Link (`test_hide_clock_per_link`).
- `test_time_ticks.py` — the one tick rule (`test_the_rule`), its limits over varied `gap_px`: from 2.5 x `gap_px` pixels a rated, resolvable span has a labelled tick, and with no rate a span holding no whole sample has none (`test_the_docstring_limits_of_a_tick`), and the Timeline and Audio rulers drawn by it.
- `test_eye_bins.py`, `test_eye_empty.py` — Timing histogram bars of whole sample periods, a margin on a bar boundary in its own bar, binned in integers (`test_a_margin_on_a_bar_boundary_lands_in_its_own_bar`); an empty Timing pane says why.
- `test_filter_gain_fields.py`, `test_spin_commit.py` — Filter & Gain's coupled fields keep typed text and floor the derived gain; a New Peak typed while a re-measure waits is taken against the peak of the fields as set (`test_new_peak_typed_while_a_remeasure_waits_is_against_the_fields_peak`); a typed number is used by a click that does not take focus; no spin box has keyboard tracking off.
- `test_playback_pcm.py`, `test_unknown_rate_playback.py`, `test_audio_gap_breaks.py` — playback ramps change only ramped frames, the de-click ramps read in blocks of any size; a stream of unknown rate is labelled "(assumed)"; the Audio line breaks at transport gaps only.
- `test_uix_untrusted.py`, `test_ui_plain_text.py`, `test_user_guide_renders.py` — saved values the UI reads go through `untrusted`; non-literal text reaches every label and box as plain text, with no remainder (`test_no_markup_paths`), the named rich sites escape what they interpolate (`test_rich_sites_escape_what_they_interpolate`), and `plain`'s message boxes show their text as typed (`test_a_message_shows_its_text_as_typed`), and a Link's timeline band label is plain text, bold for the Link on screen (`test_a_link_band_label_shows_its_name_as_typed`); a reopen asks about a missing config CSV, global or on a region, as a config CSV and about a missing capture as a capture file (`test_a_missing_config_csv_is_named_as_one`); the User Guide renders whole.
- `test_pane_empty.py` — a pane with nothing to draw says why: no capture open (`test_a_pane_with_no_capture_says_so`), a capture with nothing decoded (Symbols, Audio), every Audio channel hidden, Timing results with no margins until a recompute succeeds (`test_timing_results_with_no_margins_say_why_until_a_recompute_succeeds`); the Capture pane draws the wire of any capture.
- `test_ui_file_faults.py` — under each file fault of `fault_fs`, Save Workspace, Save Timing Settings and Export Commands keep the old file or write the new one whole and report a write that does not land or whose close fails; Open Workspace and Open Timing Settings report each unreadable path of `fault_fs.READ_FAULTS` and change nothing; Export Commands of All Links and Export Bus Grid Settings report a name UTF-8 cannot hold (a lone surrogate) naming the file and keep the previous one (`test_an_export_of_a_name_its_encoding_cannot_hold_says_so_and_keeps_the_file`).
- `test_filter_limits.py` — the Filter Expression's `MAX_FILTER_DEPTH` and `MAX_FILTER_TERMS` through the boundary harness: inside parses, past either raises `FilterError` naming it.
- `test_ui_handlers_narrowed.py` — the UI's handlers catch only what they name: a Cocoa call that fails propagates and a missing PyObjC skips the step (`test_a_cocoa_call_that_fails_is_not_swallowed`, `test_without_pyobjc_each_cocoa_step_is_skipped`); a window that cannot join at exit and an Audio view that cannot stop at close are logged and the rest go on; a wheel event without an orientation zooms; a hover over no sample shows no row and a failing row label propagates.
- `test_command_filter_edge_cases.py` — the Commands free-text filter: a trailing operator and
  an unmatched `)`, and All Links matching the global time shown.
- `test_csv_handler_row_checks.py` — `CSVHandler.load_csv` row checks (marked `platform`: the unix line ends and the byte-order mark run on the test guests): repeated field rows,
  DisplayFields characters, a field row without a value, a UTF-8 byte-order mark, and the
  VizConfig a load returns. A file's AppVersion, newer, older or not a version, is kept as
  written in `file_app_version` and changes nothing about the load
  (`test_a_file_s_app_version_is_kept_as_written_and_changes_nothing`). A repeated ManagerDataport row decides the port like any other
  row. A saved file has unix line endings. Stray DisplayFields characters in several ports give one message for the row naming each stray set and its data ports (`test_stray_display_fields_characters_in_several_ports_are_one_message`). A message's line number is the physical line the record starts on when a quoted Description spans lines (`test_a_reported_line_is_the_physical_line_when_a_description_spans_lines`). `load_csv` names the line, the field and, on a per-port row, the data port in value-parse and range errors (`test_an_interface_cell_that_is_refused_names_its_line_and_field`, `test_a_per_port_cell_that_is_refused_names_its_line_field_and_port`), and an over-range per-source CDS cell (tail width, drive type, end-drive-early) or scalar CDS_DriveType carries its low bits and warns with the line, field, source and value (`test_a_per_source_cds_cell_wider_than_its_register_carries_its_low_bits`, `test_a_scalar_cds_drive_type_wider_than_its_register_carries_its_low_bit`); `test_a_config_with_over_range_cds_values_builds_the_grid_of_the_carried_values` pins it end to end (BusConfig CSV -> swviz engine and native core build the same grid as the low-bits config, with an import note); a negative legacy scalar CDS_TailWidth_REG or CDS_DriveType row is ignored and reported with its line and field, so the sources keep the defaults of a file without the row, and it is silent beside a per-source row; the last row of the key decides (`test_a_negative_legacy_scalar_cds_row_is_ignored_and_reported`, `test_a_negative_legacy_scalar_is_silent_beside_its_per_source_row`, `test_the_last_row_of_a_legacy_scalar_decides`); a byte that is not UTF-8 is reported without a line, early or past the first read chunk (`test_a_byte_that_is_not_utf8_is_reported_without_a_line`); and `save_csv` is atomic (`test_a_failed_save_leaves_the_existing_file_and_no_temporary_file`). A flag, a whole-number and a RowRate cell read alike in `load_csv` and in BusConfig, and a cell neither accepts is refused by `load_csv` and noted by BusConfig (`test_a_flag_cell_reads_the_same_in_the_engine_and_in_bus_config`, `test_a_whole_number_cell_reads_the_same_in_the_engine_and_in_bus_config`, `test_a_cell_that_is_not_a_whole_number_is_refused_by_the_engine_and_noted_elsewhere`, `test_a_row_rate_cell_reads_the_same_in_the_engine_and_in_bus_config`, `test_a_row_rate_cell_that_is_not_a_number_is_refused_by_the_engine_and_noted_elsewhere`, `test_a_flag_cell_that_is_not_a_flag_is_refused_by_the_engine_and_noted_elsewhere`). A refused cell is quoted cut to 60 characters (`test_a_refused_cell_is_quoted_cut_to_sixty_characters`). Unrecognised fields are listed a few at a time and the rest counted (`test_unrecognised_fields_are_listed_a_few_at_a_time_and_the_rest_counted`). A legacy scalar CDS_TailWidth_REG above its register carries its low bits (`test_a_legacy_scalar_cds_tail_width_above_its_register_carries_its_low_bits`). Blank cells past the values a scalar, per-port or per-source row needs load clean; a non-blank one is ignored and reported with its line and field; a row short of a value is refused (`test_blank_cells_past_a_row_load_clean`, `test_a_non_blank_cell_past_a_row_is_ignored_and_reported`, `test_a_short_row_is_refused`). The cell readers over every cell of three pieces of a 16-piece alphabet (digits, prefixes, sign, point, exponent, underscore, a non-ASCII digit, space): a whole number or number that reads is ASCII with no underscore and is the value Python reads, the empty cell, a decimal run past Python's digit limit, `nan`, `inf` and an overflowing exponent are refused (`test_a_whole_number_cell_reads_only_ascii_digits_in_its_base`, `test_a_number_cell_reads_only_a_finite_ascii_number`), and a flag reads its six spellings in any case and refuses the rest (`test_a_flag_cell_reads_its_six_spellings_and_refuses_the_rest`).
- `test_decoded_sample_view.py` — the Decoded Samples pane: Binary grouped in fours from
  the LSB, the value filter's parsing, the port selection across a rename, and the window across
  a capped append. 0o, 0b, 0X and negative hex values filter. A value with digit-group underscores, non-ASCII digits, a bare or invalid prefix, an exponent or a doubled sign applies no filter and marks the field.
- `test_export_names.py` — `save_path.export_stems`: the stems of Links named `Mic`/`MIC`/`Mic 2`, pairs and triples differing past the length cap, names with no letters or digits next to `link1`/`LINK1`, counted names and 300 equal names are distinct ignoring case, and every export's file name around them is at most 255 bytes (`test_stems_distinct`); one Link has no stem; no Link's stem is the merged export's `_all_links`, ignoring case (`test_no_stem_is_the_merged_exports`); two Links named at 120–300 characters in five scripts can create every export's file (`test_long_names_creatable`); Export Commands of Links named `Mic` and `MIC` offers `commands_Mic.csv` and `commands_MIC_2.csv`.
- `test_typed_paths.py` — a typed file name: Export Capture's field over nine names × home or a remembered folder × the three formats resolves through `paths.resolve_typed`, never under the working folder, `~` in the home folder (`test_capture_export_typed_paths`); the Visualizer-config dialog's field likewise (`test_config_dialog_typed`); under Windows path rules every typed name resolves fully qualified, a drive-relative name on another drive at that drive's root (`test_windows_typed_paths_name_one_file`); a typed `.sal`/`.bin`/`.csv` in any case selects that format and any other name takes the chosen one (`test_typed_extension_selects_format`); a path field's text is read only through `resolve_typed` where it can reach the file system (`test_typed_text_resolved`, AST).
- `test_export_dialog_validation.py` — Export dialogs: ranges (To inclusive) and the exports refused (a rows or UI range ending before its start (both range kinds, `test_an_end_before_the_start_is_refused`), a time range ending before its start, no output file, no signal), Export Capture over existing files: one question names every file the export writes that exists (a .sal, a .csv after a format switch, a .bin export's per-channel files), No keeps the dialog open, and a new file or a name Browse confirmed asks nothing (`test_an_export_over_existing_files_asks_once_and_names_them`, `test_an_export_to_new_files_or_a_name_browse_confirmed_asks_nothing`); under Windows and POSIX path rules a name Browse returned is not asked about again at OK in the separators and spelling it came in, and a suffixed name that exists is asked once (`test_a_replacement_is_asked_once_for_the_name_written`), signal names, typed resample rates: a unit always wins and a number with no unit is kHz below 1000 (`test_a_typed_rate_with_no_unit_is_khz_below_1000_and_a_unit_always_wins`), a rate below the 1 kHz minimum is refused and not exported (`test_a_typed_rate_below_the_minimum_is_refused_and_not_exported`), and the ceiling (768 kHz, or a faster stream's own rate), and the grid image write. The over-limit message names the typed rate in plain decimal kHz, never exponent form ('1000000 kHz', '768.001 kHz'). A path typed in the File field gets the format's extension as Browse's choice does, and a suffixed name that exists is confirmed once, at OK (`test_a_typed_output_path_gets_the_formats_extension`, `test_a_typed_path_that_names_an_existing_file_is_confirmed_once_with_its_suffix`). Changing the format replaces only a `.sal`/`.bin`/`.csv` ending, so a dot inside a name stays (`test_switching_the_format_replaces_only_a_format_extension`). A .bin export asks about the per-channel files it writes, not `<name>.bin` (`test_a_bin_export_does_not_confirm_replacing_a_file_it_never_writes`).
- `test_eye_view_edges.py` — the Timing (eye) view: the histogram extent for a one-bin side, which spans 0 to that side's largest margin under the filter, and
  the driver-filter button label.
- `test_ingest_viz_edge_cases.py` — the analog front end (thresholds from numeric samples, a
  sample rate of at least 1 Hz), the digital CSV reader and the Visualizer engine's validation
  of data port devices and PHY3 system slots.
  A NaN sample leaves a channel's detected thresholds and a channel of only NaN takes the fallback; the median step of an even count is the mean of the middle two; the analog warnings name the channel by its role after the swap; the digital CSV reader refuses, naming the file, an empty file, a first row with no line break or with too many columns, and bytes that are not UTF-8 text; a wide DRQ truncation is reported only for a drawn port; a legacy flag that is not true or false reads false and is reported, naming its port for a per-port flag; the mismatch lists hold each mismatch once. A time axis with subnormal or sub-femtosecond steps and a given rate beyond the maximum; analog transitions landing on one sample are counted for both channels; the legacy visualizer CSV converter clamps and reports channel counts above 16 or below 1, counts below 1 and Rows to Draw outside 1..10240, and names the field and port of a cell that is not a number; the demo capture builder centres data edges in the UI and sets cold-start DN 2 us before its rising clock edge; the interval check counts TxP in every flow mode but NORMAL. A time axis with no step does not give a sample rate (`test_a_time_axis_with_no_step_does_not_give_a_sample_rate`); a given rate that is not a float is warned about and replaced (`test_a_given_rate_that_is_not_a_float_is_warned_about_and_replaced`); a RowRate outside its range is clamped and reported, one inside it is not changed, and one that is not finite is refused by field (`test_row_rate_outside_its_range_is_clamped_and_reported`, `test_row_rate_inside_its_range_is_not_changed`, `test_a_row_rate_that_is_not_finite_is_refused_by_field`); PHY3 system slots are reported only when they overflow the frame, REG being columns minus one (`test_phy3_system_slots_are_reported_only_when_they_overflow_the_frame`); the config-CSV file checks (non-UTF-8 refused by file, the size limit, a device refused unread) and the exact-fit PHY3 boundary are pinned beside the slot truncation, named for the slot; the /dev/zero test is a platform test skipped on Windows; the analog below-1-Hz text names the rate ("gives a sample rate of X Hz, below 1 Hz"). A config CSV with no content is reported as having no field, and a zero-byte file is reported when it is opened (`test_a_config_csv_with_no_content_is_reported_as_having_no_field`, `test_a_zero_byte_config_csv_file_is_reported_when_it_is_opened`); the rate-replacement tests pin each message; the non-integer centring bound is one sample. The 'never crosses its thresholds' warning pairs each channel with its own span after the swap (`test_the_never_crosses_warning_pairs_each_channel_with_its_own_span_after_the_swap`), and the demo capture centres every data edge in its UI (`test_the_demo_capture_centres_every_data_edge_in_its_ui`).
- `test_main_window_rules.py` — `MainWindow` rules not tied to one pane: which table a position
  indexes, how a worker's failure settles, which Link a diff is read from, what a limit tells
  the user, what a damaged workspace reports, and what a finished load leaves behind: Compare reads the active Link and `win.cursor.sample` inside both boxes, with the other Link counting the instant differently, a `.wfm` capture opens with the supplied config, Rows To Draw over the authored limit is named in the notifications, a maximized window is not resized to fit the screen, the SSP step leaves a lane that is gone alone, and closing takes down a search dialog still up.
  A failed persistence scan names its error in the status bar; a failed locate still shows the read's warnings; a new capture starts with cursor and playhead at 0. Export Audio asks before it replaces an existing file (default No; No writes nothing, Yes replaces it), and the wait cursor is removed after a failed write. Open Capture offers every format Export Capture writes, under the same name and pattern.
  A failed persist scan held running until a second request is pending still lets that request start. An unreadable window layout gives one exact note when reporting and none when not. A Locate failure names the exception's type for a KeyError or an exception with no text. A workspace's or settings CSV's NumColumns_REG outside 1..31 is clamped with one note, and the authored-grid fallback draws at most 32 columns. Export Bus Model (JSON) offers bus_model.json, writes at most MAX_AUTHORED_ROWS (1024) rows, and says '(limited to N rows)' in the status bar and the file status only when limited. An interrupted audio export takes the wait cursor down. Force Column Count offers 0..max and refuses outside the core's column range, its message naming swi3score's limits (`test_force_column_count_offers_and_accepts_the_cores_column_range`). Its prompt names the column count the imported config CSV is decoded at wherever the cursor is and offers it as the default, a NumColumns_REG of 40 clamped to the core's maximum, and names none for a CSV deleted or rewritten as bytes that are not text, or whose NumColumns_REG is `abc` (`test_force_column_count_names_the_imported_csvs_own_count`). A failed re-decode is titled 'Re-decode failed' and a failed open 'Open failed', each naming the error, and a failing after-step is reported as that step failing and not as the views failing (`test_a_failed_re_decode_is_titled_as_one_and_names_the_error`, `test_a_failed_open_keeps_its_title`, `test_a_failing_after_step_is_not_reported_as_the_views_failing`). Three loads and Link-menu rebuilds leave no more progress dialogs or menu actions than before (`test_loads_and_menus_do_not_accumulate_children`). Locate Sub-Capture during a running decode shows the 'Decode running' box and opens no file picker (`test_locate_waits_for_a_decode_that_is_running`). A close waits for the persist scan running, drops the request waiting and applies nothing (`test_a_close_waits_for_the_persist_scan_running_and_applies_nothing`); a failed persist scan's result carries the error and the token, and no lit columns (`test_a_failed_persist_scan_reports_no_result`). The persist scan runs on a LatestJob worker, a plain Python thread with automatic collection off, never on a QThread with a QObject worker (`test_the_persist_scan_runs_on_a_plain_worker_thread_with_collection_off`). The Compare overlay survives a re-decode of its Link (`test_the_compare_overlay_survives_a_re_decode_of_its_link`). It is removed when another capture opens (`test_the_compare_overlay_goes_with_the_capture_it_was_made_for`) or when the Registers pane shows another Link through the Links menu, its picker or an added Link (`test_the_compare_overlay_goes_when_the_registers_pane_shows_another_link`). Clear Compare removes it with no capture loaded (`test_clear_compare_removes_the_overlay_with_no_capture_loaded`). Compare counts the differences from the registers at the playhead, and says so in its box (`test_compare_diffs_against_the_registers_at_the_playhead`); the Registers pane's cursor refresh re-counts them, and Clear Compare stops the count (`test_the_compare_count_follows_the_playhead`). A bus-model export that fails leaves the previous file and no temporary file (`test_a_bus_model_export_that_fails_leaves_the_previous_file`). Force Column Count accepts the core's minimum, its maximum and 0, and pins that count (`test_force_column_count_accepts_a_legal_count_and_0_to_remove_the_pin`). A num_columns of 32 (workspace) and a NumColumns_REG of 32 (settings CSV) are clamped to 31 with a note. Compare shows its boxes with the active Link and the cursor restored (`test_compare_shows_its_boxes_with_the_active_link_and_cursor_restored`). A saved window entry that is not a mapping is reported (`test_a_saved_window_entry_that_is_not_a_mapping_is_reported`). The Registers column range is the core's less one (`test_the_register_column_range_is_the_cores_less_one`). Export Bus Grid gives a name typed without a suffix the chosen filter's (`test_export_grid_gives_a_name_typed_without_a_suffix_the_chosen_filters`). When the added suffix names an existing file, Export Bus Grid and Save Workspace ask before replacing it, and a No writes nothing (`test_export_grid_asks_before_an_added_suffix_replaces_an_existing_file`, `test_save_workspace_asks_before_an_added_suffix_replaces_an_existing_file`). The Rows To Draw box rejects a group separator in en_US and de_DE (`test_the_rows_to_draw_box_rejects_a_group_separator`). Every save dialog (workspace, bus config CSV, bus model JSON, timing settings JSON, commands CSV, Visualizer settings CSV) adds its format's suffix to a name typed without one, and asks before an added suffix replaces an existing file (`test_every_save_dialog_adds_its_formats_suffix_to_a_name_typed_without_one`, `test_every_save_dialog_asks_before_an_added_suffix_replaces_an_existing_file`); a workspace named with a dot inside keeps no false extension and a `.json` name is kept (`test_save_workspace_adds_its_suffix_to_a_dotted_name_and_keeps_a_json_one`). A Save timing settings that fails leaves the previous file (`test_save_timing_settings_that_fails_leaves_the_previous_file`). The authoring box, the Bus Grid box and the config share one rows limit (`test_the_authoring_box_the_bus_grid_box_and_the_config_share_one_rows_limit`). The Export Capture Browse button gives a name the format's suffix and asks before an added suffix replaces a file (`test_the_export_capture_browse_button_gives_a_name_the_formats_suffix`); the file an added suffix makes that exists is confirmed when OK is clicked (`test_an_added_suffix_replacing_a_file_from_export_capture_browse_is_confirmed_at_ok`).
- `test_main_window_dialogs.py` — the Devices, Dataport Scramblers and Export Capture handlers
  driven through their dialogs on the PHY2 demo. Each Devices item asks for a capture when
  none is open and opens the dialog on its own section; a name reaches the session, the
  Registers device selector and the Statistics rows, and a register map the session and the Commands table, with no
  re-decode; Cancel changes nothing; a changed hub depth re-decodes with the cursor kept and
  an unchanged one does not. The scrambler dialog asks for a capture, says when there is no
  audio port, lists each port on Auto, re-decodes nothing on Cancel, applies On and Off with
  the cursor kept, reopens showing each override, and Auto removes it. Export Capture asks for
  a capture, writes nothing on Cancel, writes the Bus rows, UI or Time range the dialog picked
  as the session's writer does and names that window, names no window for the whole capture,
  names each file of a .bin export, and reports a failed write with the wait cursor removed.
- `test_main_window_source.py` — main_window.py and each `ui/*_controller.py` read with ast; core (builds no widget). No getattr or hasattr call takes `self` (or a controller's `self._win`) as its object (`test_no_getattr_or_hasattr_reads_an_attribute_of_self`), and `_store`, `_dock`, `_table`, `_cursor`, `_total`, `_view_lo` and `_view_hi` are read only on the window, another object's through its accessor (`test_main_window_reads_no_accessor_backed_attribute_of_another_object`).
- `test_native_config_csv_rules.py` — rules of the native config CSV loader (`read_config(text).warnings` /
  `registers_from_config`): wide hex and binary cells, repeated fields, non-finite
  RowRate, the scalar CDS_DriveType row, unknown fields, a byte-order mark, a multi-line Description, an unopenable file, a '"' inside an unquoted cell, a quoted cell left open at the end of the
  file, a RowRate of 0, S1TailWidth_REG at the largest int. a RowRate outside 1..48000 kHz is reported and left unset (`test_a_row_rate_outside_its_range_is_reported_and_left_unset`); every field the Visualizer reader skips is silent (`test_the_fields_the_visualizer_reader_skips_are_silent`); a quoted cell left open on line 1 of a 100,000-line file is read in linear time (`test_an_unclosed_quote_reads_the_rest_of_a_long_file_in_linear_time`); a repeated field's last row gives the registers, a negative S1TailWidth_REG places the CDS as a tail of 0 and 255 or the largest int gives tail 31's registers, while 5 is not reported; a RowRate that is not a number is reported once (`test_a_row_rate_that_is_not_a_number_is_reported_once`); a repeated RowRate takes its last row, a blank one included (`test_a_repeated_row_rate_takes_its_last_row_a_blank_one_included`); Each missing row the decode reads is reported by name, and the others (Description, visualizer-only rows) are not (`test_each_missing_row_the_decode_reads_is_reported`). A file cut at a row boundary names every missing row, 3 listed and the rest counted (`test_a_file_cut_at_a_row_boundary_names_every_missing_row`). A legacy CDS scalar stands in for its per-source row (`test_a_legacy_cds_scalar_stands_in_for_its_per_source_row`). A negative legacy scalar CDS_TailWidth_REG or CDS_DriveType is ignored, gives the registers of the file without the row, and is reported once in BusConfig's words, also when BusConfig and the engine report both read the file; a file holding a byte that is not UTF-8 is read by Studio's reader as text with a note, and the core is handed that text (`test_a_file_that_is_not_utf8_is_read_as_text_with_a_note`). A quoted cell reads as its text (`test_a_quoted_cell_reads_as_its_text`), and a comma or doubled quote inside one is part of it (`test_a_comma_or_doubled_quote_inside_a_quoted_cell_is_part_of_it`). A hexadecimal RowRate is not a number (`test_a_hexadecimal_row_rate_is_not_a_number`). A RowRate reads with a '.' decimal point whatever LC_NUMERIC, and its warning writes the value read the same way, as BusConfig writes it (`test_a_row_rate_reads_with_a_decimal_point_under_a_comma_locale`, skipped when no comma-decimal locale is installed). Each bad RowRate gives exactly one RowRate warning, with its exact text (`test_a_bad_row_rate_gives_exactly_one_row_rate_warning`). A boolean cell holding a non-ASCII character (é, É, TRÜE, üno) gives one "not a valid value" warning and reads as false; ASCII case variants read with no warning (`test_a_non_ascii_boolean_cell_is_reported_once_and_read_as_false`). A line ends at LF, CR LF or a lone CR outside a quoted cell: LF, CRLF and CR-only copies of one file give the LF copy's registers and BusConfig's warnings word for word (`test_a_config_csv_reads_alike_with_lf_cr_lf_or_lone_cr_line_endings`). After 0x or 0b the next character is a digit of that base; a sign or space there is reported and reads as 0, as BusConfig reads it (`test_a_radix_prefix_without_a_digit_of_its_base_is_not_a_number`). pattern_period, the manual-SSP period, is the LCM of the enabled ports' pattern periods, capped rather than overflowing (`test_the_pattern_period_is_capped_rather_than_overflowing`).
- `test_native_command_parser.py` — the native command parser on synthetic CDS streams (`_parse_cds_test`, and `Decoder.commands()` on a 4-column bus carrying the stream): a garbled header is reported and the next phase decodes, a garbled DevMask selects no device, commit responses follow the hub depths, each device's commit response is read after its own hub gap (non-uniform depths, device 0 included), a multicast commit shows the device that is not ready, a reserved opcode is named by its number; a phase whose header did not read is "Bad header" in phase "?" whatever its PhaseID token held, and every decoded command carries header_valid (`test_a_bad_header_is_named_as_one_and_flagged_in_the_decode`), and a garbled WriteA32 header reads as 'Bad header' through Decoder.commands() too; a WriteA32 decodes its device mask, packet length, address and data (`test_a_write_a32_header_and_packet_decode`); one byte changed in a Manager Packet or its CRC makes crc_valid False, and one changed in a ReadData delivery makes read_data_crc_valid False (`test_a_corrupted_packet_or_read_data_fails_its_crc`); a completed ReadData clears the device's pending read (`test_a_completed_read_data_clears_the_pending_read`); the Device Mask's first token carries devices 8..11 (`test_the_first_device_mask_token_carries_devices_8_to_11`). Each Ping status is read after its own hub gap (`test_each_ping_status_is_read_after_its_own_hub_gap`). A hub depth above `max_hub_depth` (== `session.MAX_HUB_DEPTH`) reads as the limit on Ping and Commit, and a negative one as 0 (`test_a_hub_depth_above_the_limit_reads_as_the_limit`). The Bad-header test garbles each of the six header tokens. Only an SSCR or DSCR commits: a confirmed Commit with a reserved opcode is named by its number, carries is_commit False, commits no staged register and has no effective row (`test_only_an_sscr_or_dscr_commits_the_staged_registers`). `_bus` is the shared NRZS bus-level builder. `decode_symbols` frames hub-aware only when one of Devices 0..11 has a depth above 0: a depth at index 12 or later, or a negative one, frames as no depth (`test_symbol_framing_reads_only_the_depths_of_the_bus_devices`). With no hub depth, a K.28.7 bit pattern inside a Manager Packet (data bytes 0x60, 0x07) does not re-frame the symbols, which read the packet's codewords (`test_a_comma_pattern_inside_a_manager_packet_does_not_reframe_the_symbols`); with a hub depth set the idle symbols between phases show (`test_the_idle_symbols_between_phases_show_with_a_hub_depth_set`).
- `test_native_decoder_run.py` — `Decoder.run()` framing, resync and windowed-replay rules, and
  the native demo fixtures. `run()` raises on a second call also when the first read no UI; one CRC-valid command confirms a
  forced framing, none is a guess; cancel() and request_stop() from another thread end a long recovered-clock run promptly. A command-confidence resync holds the column count: with the CDS held flat for 15000 rows the segments and audio equal the undisturbed decode's (`test_a_resync_holds_the_column_count_and_keeps_the_payload_engine_in_step`) and no kept framing is recorded; a resync that keeps its count and phase with no CRC-valid command to place them, whether the held count's phase search or the blind detector found nothing, records one `resync` guess at its window's first UI when no CRC-valid command decodes before the watchdog fires again, with the segments unchanged (`test_a_held_resync_that_keeps_a_phase_no_command_places_records_it`, `test_a_resync_whose_detector_finds_no_count_records_the_kept_framing`); a resync the watchdog calls for that the capture ends before records one at the sample the watchdog fired at, a tail under 8192 command-free rows records none, and a watchdog firing followed by a CRC-valid command records none (`test_a_resync_the_capture_ends_before_records_the_kept_framing`); a DLV decode, at a forced count and without one, records one per 8192 command-free rows of a held CDS that the next 8192 confirm, none where a CRC-valid command follows, with the segments and the commands outside the held rows unchanged, and at a forced count one more where the Ping interval lapses (`test_a_dlv_decode_records_each_command_free_stretch_it_does_not_resync`); a DLV decode at a forced count records one `resync` guess at the row the Ping interval runs out when the next CRC-valid command starts more than 4096 rows after the one before or none follows, and none when it starts 4096 rows after; without a forced count none (`test_a_forced_dlv_decode_records_a_lapse_of_the_ping_interval`); a resync that moves Column 0 to another phase, after a 2-UI slip on a 4-column Ping bus, records the stretch since the watchdog fired as one `resync` guess, and the same bus with no slip records none (`test_a_resync_that_moves_column_0_records_the_stretch_before_it`); a command-free opening of 70000 or 140000 rows before Pings records its framing once, as the `leading-detect` guess, and no `resync` guess inside that stretch (`test_a_command_free_opening_records_its_framing_once_as_the_leading_window_s`); a decode forced to a count the bus does not carry records the command-free stretches before its first CRC-valid command, which no leading-detect guess covers (`test_a_forced_decode_records_the_kept_framing_before_its_first_command`); a capture with no CRC-valid command, of corrupt Pings or with its CDS held low over three watchdog windows, or a PHY3 decode at a forced count with its CDS held idle, records no `resync` guess of a kept framing (`test_a_capture_with_no_crc_valid_command_records_no_kept_framing`); a 4-column lock over an 8-column ramp stream entered mid-row holds 4 at the first resync, adopts 8 only after a second command-free window, records the change, and decodes every ramp sample past the next SSPA as the 8-column stream alone does, which fails with the Column-0 seed at 0 (`test_a_mislocked_count_is_held_once_then_re_detected_with_its_column_0_seed`); a CRC-valid Ping between the windows makes the next resync hold again (`test_a_crc_valid_command_between_the_windows_resets_the_fallback`). A resync or a clock resume into a pinned section searches the pinned count's Column-0 phase and records no guess, and a pinned width the wire does not carry is reported as guessed (`test_a_resync_into_a_pinned_section_searches_the_pinned_count_s_phase`, `test_a_resume_into_a_pinned_section_searches_the_pinned_count_s_phase`); a resync into a section pinned to 4 or 8 columns, a width the wire does not carry, records the pinned section's guess as the one guess there (`test_a_resync_into_a_pinned_section_no_command_places_records_one_guess`); an empty leading window at a restart point records no guessed framing (`test_an_empty_leading_window_at_a_restart_point_records_no_guessed_framing`); a Cold Start restart point on a 4-column Ping bus records its framing as one `resync` guess at the restart's segment when no command begins within 4096 rows of the restart's first row and a CRC-valid command decoded before it, and none with a Ping inside the interval, with no command before the restart, or when the restart's window is too long idle to place Column 0 (its own `restart` guess) (`test_a_restart_records_its_framing_when_no_command_begins_in_the_ping_interval`); an in-range DLV CDS column other than 2 moves the CDS read (`test_a_dlv_cds_column_in_the_row_is_read_there`); a DSCR fixture too short for its block raises a ValueError naming the samples_per_channel passed (0, 3 and 8 are tried), and from the smallest count that holds it each further sample moves the DSCR one interval later (`test_a_dscr_fixture_too_short_for_its_block_raises`, `test_the_dscr_lands_one_interval_later_per_sample`); a commit that changes no port keeps dp1's indices 0..63 and dp0 under an override equal to the unspliced decode; the single-event fixtures decode clean on a long run and at their smallest count (`test_a_long_fixture_decodes_clean`); the blind detector finds every even column count up to 32 (`test_the_column_count_is_detected_up_to_the_widest`); a command whose CRC fails does not place Column 0 (`test_a_command_whose_crc_fails_does_not_place_column_0`); on a tie between Column-0 phases the first even offset is taken (`test_on_a_tie_between_phases_the_first_even_offset_is_column_0`); a clock resume detects its column count with a config CSV as without one (`test_a_clock_resume_detects_its_column_count_with_a_config_csv_as_without`); a command-confidence resync re-frames the count a config CSV gave a leading window that held no command, as it re-frames a guessed count without one (`test_a_command_confidence_resync_reframes_a_config_csvs_count`); the largest-sample-edge decode runs in a child process bounded to 60 s; the PHY3 demo rejects a CDS column off the row or on a port and accepts a free one (`test_the_phy3_demo_rejects_a_cds_column_off_the_row_or_on_a_port`, `test_the_phy3_demo_accepts_a_free_cds_column`); a non-positive grid row count lays out no rows (`test_a_non_positive_grid_row_count_lays_out_no_rows`); a cancel before run() returns without reading the source (`test_a_cancel_before_run_returns_without_reading_the_source`).
- `test_open_capture_dialog_inputs.py` — the Open Capture dialog: figures round before they pick
  a unit, thresholds must be finite, and a typed Link name is compared the way it is validated.
- `test_register_view_fixes.py` — the Registers pane: a context-menu action after a rebuild, the
  Compare overlay's expected value and tooltip, a long Fields list, an action for a register no longer shown does nothing (`test_an_action_for_a_register_no_longer_shown_does_nothing`), and the device dropdown keeps its selection across a rename (`test_the_device_dropdown_keeps_its_selection_across_a_rename`). A device chosen before it has a file stays chosen as the cursor moves, and binding another Link forgets it (`test_a_device_chosen_before_it_has_a_file_stays_chosen`, `test_binding_another_link_forgets_the_chosen_device`). A saved device is chosen and kept through a scrub whether or not it has a file at the restored cursor, and one outside 0..11 is reported (`test_a_saved_device_with_no_file_at_the_cursor_is_chosen_and_kept`). A map listing several registers at one address shows, in each data port's block and in a device's Peripheral block, the register the address resolves to, once, in the map's order (`test_a_block_shows_one_register_per_address_the_one_it_resolves_to`).
- `test_saleae_binary_checks.py` — binary-capture checks: the first block's level field, the
  version-in-wrong-container message, and the export of a capture with two edges on one sample.
  The transitions named in the one-transition-per-sample error are numbered as the channel numbers them (including sample-0 edges), and a bin pair is refused above the maximum sample rate and below 1 Hz. An edge at sample 0 is folded into the initial level. A clock file that is also the data file is refused by name (`test_a_clock_file_that_is_also_the_data_file_is_refused_by_name`); the wrong-container message reads "a .bin pair holds version 0, a .sal holds versions 0, 3 and 4"; the level-field test finds the first block through `saleae_v3.walk_headers`. A symlink to the clock file is the same file (`test_a_symlink_to_the_clock_file_is_the_same_file`); the same-file test's alias is a string pathlib does not normalise. The times a `.bin` pair and a `.sal`'s version-0 members hand the rate engine are aligned arrays (`test_a_version_0_reader_hands_the_engine_aligned_times`). A pair whose files share a base name (`a/digital_0.bin` + `b/digital_0.bin`) keeps each file's times, read at 48 MHz with every edge exact in the probe and the load (`test_a_bin_pair_whose_files_share_a_base_name_keeps_each_files_times`).
- `test_sal_declared_rate.py` — the declared rates of a `.sal`
  (`timebase.declared_rate`), and, where a loaded channel is a version-0 member, the declared
  rate its times sit on: headers that disagree, or one header that differs from meta.json,
  give the one declared rate whose grid holds every v0 time (the load; the probe reads no
  times and follows the rows without them); a header rate of 50 MHz, 500 MHz or 12,500,000.5 Hz × meta.json
  equal, ×0.8, ×10, absent or 0 × two headers that agree, one Logic header and a v0 member,
  two headers that disagree, one Logic header and a header with no metadata, one Logic header
  and a v0 member with no times or one time, or two v0 members with no times beside a Logic
  header (a channel without times weighs no rate) × the whole
  read, the windowed read and the probe give the table's rate and note: agreeing headers'
  rate, with a note when meta.json gives none and a warning naming both when it differs;
  meta.json's rate with a warning naming each channel when the headers disagree; a refusal
  with no rate anywhere. A non-whole header rate is named and not used; a typed rate is read
  with no disagreement warning, and with a meta.json rate and a header rate that are no rate,
  with no warning naming a rate at all, while without one the outcome is worded once
  (`test_a_typed_rate_gives_no_rate_warning_and_a_declared_one_is_worded_once`); a header rate is read from the fixed prefix of a member whose
  chain starts past 70,000 bytes (`test_header_rate_past_64k_metadata`); a one-channel `.sal`'s
  probe follows the single-header row (`test_one_channel_sal_probe`); a rate is read only from
  the Logic layout (flag 1, a whole rate from 1 Hz to the maximum).
- `test_rate_forwarded_clock.py` — times whose gaps take a few values, printed to the ns: forwarded clocks at 100 MHz to 1 GHz with each edge at round(k·s) samples (two gap values, or four with an uneven duty), at 300 and 3,000 edges, `%.9f` and `%.12f`, read their rate or a guess naming it (`test_a_forwarded_clock_reads_its_rate_or_names_it_first`); the PHY3 demo's pair exported as a digital CSV (`%.15g`, `%.9f`, `%.12g`, either column order, the demo and 500 MHz at 7.3 samples a UI) reads 500 MHz or a guess naming it first (`test_a_dlv_pair_csv_reads_500_mhz_or_names_it_first`); a workspace that saved the pair's 500 MHz as inferred reopens at the rate read now with the note naming both (`test_a_dlv_pair_workspace_saved_at_500_mhz_reopens_at_the_rate_read_with_a_note`). A mixed-precision pair at 1 GHz printed `%g` is read at the coarsest grid holding every time, 1 GHz (`test_a_mixed_precision_dlv_pair_csv_is_read_at_the_coarsest_grid_holding_it`).
- `test_saleae_sal_checks.py` — `.sal` checks: a probe notes a version-0 member whose header cannot be read and goes on (`test_a_probe_notes_a_version_0_member_whose_header_cannot_be_read`), and a windowed load of a member whose header walk fails raises the walk's error naming the channel (`test_a_windowed_load_of_a_member_whose_header_walk_fails_names_it`); `meta.json` bounds and malformed fields, windows
  (a window that starts before the capture, ends at or before its start or ends past any sample count, malformed, non-finite and fractional windows, the sample-rate argument, and the `export_sal` limits), and that an error in a streamed window
  read is not retried whole.
  A meta.json whose binData is missing, empty or analog-only falls back to the digital-N.bin names with a note (`test_bin_data_with_no_digital_entry_falls_back_to_the_file_names_with_a_note`). A huge sampleRate is noted and taken as absent, and a huge deviceChannel is kept without an error (`test_a_huge_device_channel_is_kept_without_an_error`). A sample rate beyond 1e15 Hz, a non-zip file, a zip with no meta.json or a meta.json that is not readable JSON, a damaged deflate stream and a flip of every byte of a .sal all raise ValueError naming the file (or load); a given sample rate outside the range is refused by file. A clock channel that is also the data channel is refused by file (`test_a_clock_channel_that_is_also_the_data_channel_is_refused_by_file`). The failed-streamed-read test pins the error too: the window is kept, the message says the capture was read whole whatever the window, and the original exception text is named. `export_sal` stays within the sample limit: an exported .sal below it reads back exactly, and an edge past it is refused before anything is written (`test_an_exported_sal_below_the_sample_limit_reads_back_exactly`, `test_export_sal_refuses_an_edge_past_the_sample_limit_before_writing`). The flip-every-byte test asserts the message names the file. A failed `export_sal` leaves an existing file as it was and no temporary one, and creates nothing at a new path (`test_a_failed_export_leaves_the_existing_file_and_no_temporary_one`, `test_a_failed_export_to_a_new_path_creates_nothing`); its limit is the loader's window limit (`test_the_export_limit_is_the_loaders_window_limit`); a window beyond 2**53 cuts on exact sample numbers (`test_a_window_beyond_2_pow_53_cuts_on_exact_sample_numbers`); a fractional window end is cut at the sample it is rounded to (`test_a_fractional_window_end_is_cut_at_the_sample_it_is_rounded_to`).
- `test_reopen_rate_notes.py` — a Link reopened from its workspace source reads its rate as the
  open did. Over the rate oracle's outcomes (true rate, strays, guess, gap divisor) in a digital
  CSV (whole and windowed) and a VCD at two ticks, the `.sal` declared-rate shapes, `.wfm` and
  analog CSV time axes, a DLV pair CSV and a typed `.bin` pair, the reopen's reader notes, rate
  and source equal the open's, and a window note is the only note it may lose
  (`test_reopen_rate_notes_equal_open`); a note on the window as given is not repeated
  (`test_a_window_note_on_the_window_as_given_is_not_repeated`); and every factory saves
  `sample_rate_how` beside the rate (`test_every_factory_records_how_its_rate_was_decided`):
  each reader as it decides the rate, a `.sal` declared, a scope time axis inferred or, below
  1 Hz, guessed, and an analog CSV's preamble interval declared
  (`test_each_reader_records_how_it_decides_the_rate`), a DLV pair's rate as inferred
  (`test_a_dlv_pairs_rate_is_recorded_inferred`), and a
  reading's how as given (`test_the_readings_how_is_recorded_as_given`). A typed rate is kept
  by every factory that takes one, CSV, `.sal`, `.wfm` and `.bin`
  (`test_typed_rate_reopens_typed`); the how round-trips through a workspace
  (`test_rate_how_round_trips`); `typed` keeps the saved rate and every other how reads the
  files again (`test_saved_how_decides_the_reopen`), a rate that now reads differently is
  used with one note (`test_reopen_rate_change_is_noted`), a `.wfm` pair's reader, window and
  rate-change notes all name the Link (`test_a_two_file_links_reopen_notes_are_filed_under_its_one_name`), a source with no how keeps its
  saved rate, typed across a re-save (`test_a_source_without_how_reopens_at_its_saved_rate`), an unknown how reads as
  typed with a note (`test_unknown_rate_how_reads_typed`), a VCD or analog CSV reads its file
  again whatever its how, with the rate-change note and no note on the how
  (`test_a_factory_that_takes_no_rate_reads_its_files_whatever_the_how`), a `.bin` pair reads its
  times again unless its rate was typed, with the rate-change note
  (`test_a_bin_source_reads_its_times_again_unless_its_rate_was_typed`), and a how that is not
  text is refused
  (`test_rate_how_that_is_not_text_is_refused`). A source of no known type is refused naming
  the type before any rate or window is read or noted
  (`test_an_unknown_source_type_is_refused_naming_it_first`). The saved rate is read over the boundary
  points of 0..MAX_RATE_HZ (`test_saved_rate_is_read_in_the_rate_domain`), and a capture cut,
  exchanged or delayed keeps its `rate_how`
  (`test_a_capture_made_from_another_keeps_how_its_rate_was_decided`).
- `test_source_values.py` — a workspace source descriptor's values are untrusted: every numeric
  leaf of every source kind, spliced with each `hostile_values.NUMBERS` literal and read by
  `untrusted.loads`, reopens or is refused with ValueError naming the field or the file
  (`test_every_numeric_leaf_of_every_source_kind_reopens_or_is_refused_naming_it`); an analog
  channel is a whole index in the file's range or a header name, never text read as a number
  (`test_any_other_analog_channel_selection_is_refused_naming_the_file`); a threshold past
  the float range is read as its end with a note
  (`test_a_threshold_past_the_float_range_is_read_as_its_end_with_a_note`); an unknown source
  type is refused naming it (`test_an_unknown_source_type_is_refused_naming_it`); a section map
  drops, and lists, a key that is no whole section index
  (`test_a_section_map_drops_a_key_that_is_no_whole_section_index`).
- `test_decode_input_domains.py` — a decode-input setter admits exactly what a workspace reopen
  restores, from one table (`session.DECODE_INPUT_DOMAINS`): every field of `set_ssp_row`,
  `set_register_override`, `force_column_count_in` (section, column count) and
  `apply_config_csv_in` (section) × `hostile_values.ARGS`, the values around each range
  (a region pin takes the forced column count's rule, refusing with its message what the decode
  notes or refuses, and a reopened pin takes the same values, leaving the others out with the
  field's note and None or 0 as no pin, text, a Fraction and a Decimal included:
  `test_a_region_column_pin_takes_what_a_forced_column_count_takes`), a
  bool, a fraction, text, None, ±inf/nan and numpy integers (integers, as `untrusted.whole`
  reads them), with and without a config CSV, is accepted iff the workspace's reader of that
  field reads it, stored unmasked and reopened equal, or refused with
  ValueError naming the field and nothing changed
  (`test_a_setter_admits_what_the_reopen_restores`); moving a row of the table moves the setter
  and the reader together. The SSP choice is one value (a manual row or Auto) whose session
  state equals its reopen's over (an SSPA-anchored capture, a wire-anchored one) × (manual,
  clear, step, manual then clear, manual then remove the config CSV then clear) × (the CSV on
  the whole capture, on the first region) × (each step direct, through fork and adopt)
  (`test_the_ssp_choice_in_the_session_equals_its_reopen`). A
  forced column count is None or 0 (detect), 2..32, a whole count outside detected with a note,
  and anything else refused (`test_a_forced_column_count_is_none_zero_or_in_range`).
- `test_session_config_csv.py` — an imposed config CSV is one value read as text
  (`ConfigCsvSource`): over format (current, older) × fate (kept, deleted, made a directory,
  unreadable, emptied, overwritten, garbage bytes) × trigger (hub depth, what-if, scrambler,
  fork + adopt), a re-decode equals a fresh import of the file as it now is (a current-format
  file that reads) or of the import-time file (one that no longer reads, an older format), the
  register baseline included, with exactly one note per change across two decodes
  (`test_a_redecode_reads_the_config_csv_as_an_import_would`); a second edit is one more note;
  over re-decodes in scopes of their own (A, B, back to A, B, deleted, restored, a directory),
  one whose file text or readability differs from the previous decode's gives one note and one
  that finds the same gives none
  (`test_each_change_of_the_csv_text_gets_one_note_and_the_same_text_none`); a file edited and
  re-decoded, then made unreadable, decodes the import-time text with one note
  (`test_an_edited_file_that_no_longer_reads_decodes_the_import_text`); a config CSV path given
  as text, bytes or a path-like is held as one text in the source and the imposed source
  (`test_a_config_csv_path_of_any_form_is_held_as_one_text`), and `label_of` names a source
  file given as any of them (`test_a_source_file_given_as_a_path_like_names_the_label`); a
  two-decode scope whose second decode fails gives none, and the next kept decode gives it once
  (`test_a_two_decode_scope_whose_second_decode_fails_gives_no_note`); a reopen whose global CSV does not open decodes as the wire says, with one note naming the file
  (`test_a_reopen_whose_global_csv_is_gone_decodes_as_the_wire_says`), and a workspace saved again
  from it still names the CSV, which a reopen that finds it applies
  (`test_a_global_csv_a_reopen_cannot_open_stays_in_a_resaved_workspace`); a region import refuses
  what a global import refuses and changes nothing; a region CSV is read again by every
  re-decode; a region entry a reopen cannot read stays listed and decodes nothing; no import,
  re-decode, fork or adopt creates a file; one function fills a DecoderSettings
  (`test_one_settings_builder`, structural: no behaviour shows a second builder that agrees
  with the first); a re-read meeting each of `fault_fs.READ_FAULTS` keeps the
  import-time text with one change, and a region import of that path raises what a global
  import raises (`test_every_read_fault_keeps_the_import_text_and_refuses_a_region_import`).
- `test_window_marks.py` — a windowed mark query (`cds_column_samples`,
  `commit_column_samples`, `missing_rsp_samples`, `port_bit_marks`, and `port_sample_marks` by
  span overlap, nothing for an empty window) returns exactly the marks whose sample lies in its
  window [lo, hi), each once: none outside it and every one inside it, against the oracle of
  `tests/edge_windows.py`, which does not window (the Row Sync Points from the segments and
  the clock edges or the DLV row log, the other queries' whole-capture marks masked), over
  PHY1/PHY2/PHY3 from a Cold Start or a mid-stream cut, PHY3 resampled to 245.76/491.52/500 MHz
  at ±100 ppm, forwarded clocks with tied edges and a PHY3 wire jittered or missing five
  row-opening edges × over a hundred windows each: seeded,
  ending on marks, on a segment boundary and on the last edge, empty and reversed, and with
  ±inf, NaN, ±2^70 and fractional bounds
  (`test_a_window_query_returns_exactly_the_marks_inside_it`; a query whose whole capture holds
  no mark is not run there, and those pairs are declared); a window holding more Row Sync
  Points than `max_marks` shows none, and one holding exactly `max_marks` shows them all
  (`test_a_window_denser_than_its_limit_shows_no_row_syncs`).
- `test_row_clock.py` — the session's one row clock (`row_clock.py`) over the captures of
  `tests/edge_windows.py`: `ui_index(sample_at_ui(u)) == u` for every probed UI that holds a
  sample, the next UI that holds one for a tied clock edge's empty UI, and UI 0 holds sample 0
  (`test_ui_numbering_inverts`); `total_uis` is the decoder's UI count, the last sample is
  in the last UI and the bus-row count ends at its row (`test_total_uis_is_decoders`); each
  later region's rate and timing region starts at its first row's Row Sync Point, the decoder
  reading its first CDS bit cds + 1 UIs later on FBCSE and cds + 0.5 UIs later on DLV
  (`test_a_region_starts_at_its_first_row_sync`); on PHY3 every row's Row Sync Point maps to its
  Column-0 UI, the sample point of each probed UI maps to that UI, and every bit a window read
  returns maps into its UIs (`test_decoder_sample_points_map_to_their_ui`); a window covers
  exactly the UIs whose bit it holds (`test_a_window_covers_exactly_the_uis_whose_bit_it_holds`);
  a sample from 3 UIs before to 3 after a region's first Row Sync Point belongs to the region
  the row holds (`test_segment_of_sample_by_row`); `segment_of` names the segment of
  `row_of(sample)` at each segment's first sample, two samples either side and the capture's
  ends (`test_segment_of_is_the_segment_of_the_samples_row`); a segment holding no row (a
  forwarded clock's segment sharing the next one's row_base, a recovered clock's segment past
  the decode's rows) holds no sample though its `start_sample`, the Row Sync Point of its row_base, lies in
  the capture (`test_a_segment_holding_no_row_holds_no_sample`); on a forwarded clock a segment's
  UI widths are the clock intervals of its UIs, its first and last included
  (`test_a_forwarded_clocks_ui_widths_are_its_segments_clock_intervals`), and the as-of-cursor
  Bus Grid
  finds its segment with `row_of` and `ui_of` refused
  (`test_the_cursor_grid_makes_no_row_conversion`); a sample before the first Row Sync Point
  is in the first row, whose Row Sync Point it takes
  (`test_samples_before_the_first_row_sync_are_in_the_first_row`); symbols carry the row of their first
  sample (`test_symbol_windows_follow_row_clock`); the TX-map row is the bus row counted from
  the region's first (`test_tx_row_is_raster_row`); each commit mark is the last Row Sync Point
  at or before its effect (`test_commit_marks_are_the_row_syncs_of_their_effect`);
  the PHY3 demo resampled to every rate and clock error of the family numbers the same UIs and
  rows (`test_scaling_the_rate_keeps_the_ui_and_row_numbering`); on PHY3, with the wire
  jittered by two samples or five row-opening edges removed, the recovered clock rises on the
  row log's Row Sync Points, each drawn edge in its own bus row, a Row Sync Point is missing
  exactly when no 0→1 edge lies within half its row's UI, and each section's UI statistics
  span its rows' recovered UIs (`test_dlv_row_syncs_have_one_source`);
  on the PHY3 demo resampled to 100, 125 and 200 MHz at -100, 0 and +100 ppm and with a
  stretch of random wire edges, ports in columns 4-9 and 14-15, a row that overruns its next
  Row Sync Point has its last UI read on it, that sample is the next row's Column 0, the
  decoder reads every UI's bit at the oracle's sample point, every window holding a bit's
  sample point returns it, and a row's last UI otherwise runs to the next Row Sync Point
  (`test_an_overrunning_dlv_row_keeps_every_bit_in_its_windows`; the family's other tests run
  on these captures too);
  on every DLV capture the decoder reads each UI's port bits at the oracle's sample point
  (`test_the_decoder_reads_each_bit_at_the_oracles_sample_point`); the symbols before a later
  region's first Row Sync Point are decoded in the region before, on its rows
  (`test_symbols_before_a_region_start_come_from_the_region_before`); a forced DLV decode with
  no logged row answers every clock query with 0, an empty window and no transition
  (`test_an_empty_row_log_answers_every_query`);
  a new decode builds a new DLV analysis: after an in-place column re-decode of the wire-jitter
  capture the recovered-clock queries answer as a fresh Session's
  (`test_a_new_decode_builds_a_new_dlv_analysis`);
  a re-decode drops the previous decode's row clock and UI statistics: on PHY2 and PHY3, with
  the collector off, the old decoder is freed once it returns
  (`test_a_new_decode_drops_the_row_clock`);
  a Row Sync Point is present when a rising wire edge lies within half its row's UI, the
  bound included, and at least one sample
  (`test_a_row_sync_is_missing_past_half_its_rows_ui_and_at_least_one_sample`);
  a deleted PHY1, PHY2 or PHY3 Session is freed with its DLV clock analysis while the
  garbage collector is off (`test_a_deleted_session_is_freed_with_the_collector_off`);
  a DLV clock analysis kept past its session with the row clock it reads keeps no decoder
  alive (`test_the_dlv_clock_analysis_keeps_no_decoder_alive`); a PHY3 re-decode made on a
  fork and adopted answers each recovered-clock query once the fork is freed, cold start and
  join, as the same re-decode made in place does
  (`test_an_adopted_dlv_fork_answers_after_the_fork_is_freed`);
  `sample_at_ui` allocates under 64 KiB (`test_sample_at_ui_is_one_lookup`); `session.py`
  reads no segment geometry, searches no edge array and its converters do not branch on the
  PHY, apart from four named non-conversions (`test_session_holds_no_clock_arithmetic`, with
  `test_the_structural_scan_sees_each_idiom`).
- `test_session_edge_memory.py` — edge arrays are read by window, never copied whole: the
  PHY3 TX map over a fixed row window allocates the same at two capture lengths; the
  per-section UI statistics allocate at most 8 bytes per clock edge and 1 MB, once per decode,
  and equal a direct computation; the recovered clock is one read-only array per decode;
  `Capture.edges`/`window` are read-only views; session.py and dlv_clock.py read no
  `clock_edges`/`data_edges` attribute outside the listed sites
  (`test_no_edge_array_is_read_outside_the_capture_api`); after a decode and window queries on
  PHY1/PHY2/PHY3, no array the Session or its recovered clock keeps shares memory with the
  capture's edges or is as long (`test_capture_is_the_only_holder_of_the_edges`).
- `test_session_decode_inputs.py` — Session decode inputs: a re-decode the memory watchdog stops or the user cancels
  leaves the inputs as they were, and apply_config_csv also undoes a CSV that does not read or a decode that fails;
  a stopped set_ssp_row, or a stopped re-decode under Auto that derives an SSPA anchor, restores the SSP choice and the derived anchor, and keeps the decode (`test_a_stopped_ssp_re_decode_restores_the_ssp_inputs`); a failed or stopped decode after a config CSV undoes the CSV (`test_a_failed_decode_undoes_the_csv`, `test_a_stopped_ssp_re_phase_after_a_config_csv_undoes_the_csv`, marked `platform`); a stopped re-decode keeps the decoder, commands and segments; run_watched raises DecodeCancelled for a cancelled decode and a decoder with no `cancelled` raises; a later bring-up of the other PHY
  family costs no second decode; two identical .wfm channels reach the analog front end; sample_at_ui inverts ui_index;
  bus_rows_for_samples with no segments is row 0; the window reads the inputs through Session.config_csv and
  tx_persist_key, whose key changes when a config CSV is applied; a window cut from a capture read whole follows the .sal window rules; a workspace demo's sample count
  is clamped with a note and from_demo refuses one outside 1..DEMO_SAMPLES_MAX; unreadable source-descriptor entries are
  left out with one note per field (a label-field value that is not an integer 0..7 included). A register override the binding refuses leaves the Session as it was (`test_an_input_the_binding_refuses_leaves_the_session_as_it_was`); a stopped SSP re-phase after a config CSV undoes the CSV (`test_a_stopped_ssp_re_phase_after_a_config_csv_undoes_the_csv`); .sal and a cut read one window alike, a fractional bound is rounded and noted, an integer bound is taken as it is however large, an end past any sample count reads to the end, and a window with no transition is noted (`test_sal_and_a_cut_read_one_window_alike`, `test_a_fractional_window_bound_is_rounded_and_noted`, `test_an_integer_window_bound_is_taken_as_it_is_however_large`, `test_a_window_end_past_any_sample_count_is_read_to_the_end`, `test_a_window_with_no_transition_is_noted`); a window in seconds whose sample number overflows a float reads to the end with a note, and a window_s that is not a pair of numbers raises ValueError naming window_s (`test_a_window_in_seconds_past_the_float_range_is_read_to_the_end`); a malformed source field raises naming it (`test_a_malformed_source_field_raises_naming_it`); a column pin or forced count outside 2..32 is left out with a note, and the range is the core's (`test_a_column_pin_outside_the_range_is_left_out_with_a_note`, `test_a_forced_column_count_outside_the_range_is_detected_with_a_note`, `test_the_column_range_repeats_the_cores`); an analog CSV channel the file lacks names the file and its channels (`test_an_analog_csv_channel_the_file_lacks_names_the_file_and_its_channels`); exact values of last_sample, total_bus_rows, rate_regions, the two row-numbering conventions on a Row Sync Point edge, and the DLV row clamp (`test_the_last_sample_is_the_last_edge_on_either_line`, `test_the_row_count_covers_the_row_of_the_last_sample`, `test_a_region_is_rated_over_its_whole_rows_only`, `test_a_region_needs_two_whole_rows_between_its_ends`, `test_the_regions_start_at_the_audio_start`, `test_a_sample_on_a_row_sync_point_is_numbered_by_each_convention`, `test_a_dlv_row_past_the_last_row_sync_opens_at_the_last`). A source or decoder that fails to build leaves the decode (`test_a_source_or_decoder_that_fails_to_build_leaves_the_decode`). A demo phy or variant the demo does not build is noted (`test_a_demo_phy_or_variant_it_does_not_build_is_noted`). The signed value is two's complement at the most negative value (`test_the_signed_value_is_twos_complement_at_the_most_negative`), and 1-bit PDM reads ±1 (`test_a_one_bit_pdm_value_reads_as_minus_or_plus_one`). Out-of-range delay_samples/ssp_row, non-text paths and non-mapping map fields raise naming the field. Non-path region CSV entries are left out with a note. A decode-input key outside the core's range (a section index outside 0..2**31-1, a hub-depth device outside 0..11, a scrambler key that is not a (device -1..11, port 0..2**31-1) pair) is left out with a note, at construction and in the setters (`test_a_decode_input_key_outside_the_cores_range_is_left_out_with_a_note`, `test_a_bad_key_given_to_a_setter_is_left_out_with_a_note`, `test_a_key_past_the_cores_range_is_left_out_before_the_decode`); a hub depth that is a fraction and a scrambler-override key with a fractional part are left out with the note, whole-valued floats kept. DEMO_SAMPLES_MAX is `swi3score.max_demo_samples`, and every `make_*` generator of the core refuses a longer stream (`test_the_demo_cap_is_the_native_generators_bound`). A DLV region exports the row rate rate_regions measures for it (`test_a_dlv_regions_exported_row_rate_is_that_regions`); a sample in an unrated DLV region exports the decoder's row rate (`test_a_dlv_sample_before_any_rated_region_exports_the_decoders_row_rate`). A failure after the decode ran keeps the previous decode whole (`test_a_failure_after_the_decode_ran_keeps_the_previous_decode`). An analog CSV clock and data on one channel, and a .wfm pair naming one file, are refused before reading (`test_an_analog_csv_clock_and_data_on_one_channel_is_refused`, `test_a_wfm_clock_and_data_in_one_file_is_refused`). A source identifier, flag or threshold that does not read raises naming the field (`test_a_source_field_that_does_not_read_raises_naming_it`, `test_a_threshold_pair_reads_as_given`). The forced-DLV grid replays from the last Cold Start (`test_the_forced_dlv_grid_replays_the_config_since_the_last_cold_start`). An unknown value-filter operator raises, and each known one keeps what its comparison passes (`test_an_unknown_value_filter_operator_raises`, `test_the_value_filter_keeps_the_samples_its_comparison_passes`). section_ui_stats leaves out idle gaps (`test_section_ui_stats_leaves_out_idle_gaps`). A DLV sample belongs to the UI whose sample point is nearest (`test_a_dlv_sample_belongs_to_the_ui_whose_sample_point_is_nearest`). A workspace demo sample count that is not a whole number is refused (`test_a_workspace_demo_sample_count_that_is_not_a_whole_number_is_refused`). A demo phy that is not a whole number ([2], inf, 'x', True, 2.5) raises the ValueError that names it, with or without a clamped sample count (`test_a_demo_phy_that_is_not_a_whole_number_is_refused_naming_it`).
- `test_timing_diagram_layout.py` — the term diagram's layout rules: a row holds the edges of one signal at one pin
  with alternating edges, over every leg at five inputs, a clock one row at a pin with the edge between two same-polarity edges of it, a Peripheral-to-Peripheral panel names its driver "Per A", a reference label sits away from
  the resting edge, every panel paints within the height reserved for it (the maximum over all panels; these two and the same-spots check are one case per input set or layout and part, `timing_diagram_support.PARTS`, and a part's `cover` holds every leg and every term key, `test_a_sweeps_cover_holds_every_leg_and_term_and_its_rest_the_others`), and the labels of points on no drawn ramp stand on one line each (two at most, the second one `strip_pitch` lower), end `_MARK_MARGIN` lines short of the first row and above that row's level labels. The same check holds with every glyph widened to 0.82 line heights, as on a platform whose fonts run wide: a label wider than its row's gaps takes a taller row, one wider than the room beside its point wraps, and a heading wider than the plot wraps within it (`test_no_text_overlaps_another_or_a_line_with_wide_glyphs`). A box whose padded edge meets a placed box's edge or lies along a line is free at every panel top, however the top and the offsets round (`test_a_box_tangent_to_a_placed_box_or_line_is_free_wherever_it_sits`). A label with a headed leader takes no spot whose leader passes clear of a box placed before it but whose arrowhead crosses that box (`test_a_leaders_arrowhead_crosses_no_box_placed_before_it`). No text overlaps another or a line, and all stays in its plot (`test_no_text_overlaps_another_or_a_line_and_all_stays_in_its_plot`, one case per input set and layout): a recording painter collects every text box, line segment and dot each panel paints, over every leg and term at the five row inputs (no two equal, `test_the_input_sets_are_distinct`), the EDE pairing and a SoundWire Manager (the page's two columns at their worst corners), stacked at 380 and 900 px and side by side at 1580 px at the minimum height and 1000 px tall; a term whose panels equal those an earlier input set draws is left to that set's case (`test_a_term_an_earlier_input_set_draws_alike_is_left_to_it`); no two text boxes intersect, no line or dot lies inside a text box (a leader line starts off its label's box), and every box lies within its panel's plot. On the platform scope every input set but the default, both pairings and the wide-glyph font are swept at stacked 380 only (§1.1), and the `_COVER` cases are checked besides (`test_no_text_overlaps_another_or_a_line_at_the_platform_scopes_cover`, skipped on the whole suite, whose sweep holds them). A panel laid out from tops a fraction of a pixel apart places every label at the same spot relative to its top (texts equal, corners within 1e-5 px), a label whose padded box is tangent to its own line and a label on the fallback grid included, over every leg and term stacked at 380 and 900 px and side by side at 1580 px, every leg and term but an M→P or P→M t_PD,mis having a panel with signal rows (`test_a_panels_labels_take_the_same_spots_wherever_the_panel_sits`, one case per layout, stacked 380 in two parts). A signal row is `_row_floor` at the minimum height, grows with the pane and stops at `_ROW_ASPECT` of the column's width (`test_a_row_is_the_floor_grows_with_the_pane_and_stops_at_the_aspect_cap`). A shown diagram lays nothing out unseen while width steps follow each other and finds the floor at the new width `_FLOOR_DELAY_MS` after the last; a show_term drawing the same panels keeps the floor (`test_a_shown_diagram_finds_its_floor_once_a_width_change_settles`); the width steps run with the timer's interval held long, so the check depends on event order, not on how fast a step paints. The drawn segments are eight contiguous columns (x0, y0, x1, y1 and their bounds), and `_hit_rects` over them agrees with `_seg_hits` over each segment (`test_segment_bounds_are_contiguous_columns_and_crossing_reads_them`). The pairs of a query and a segment whose bounds overlap come in groups of at most `_NEAR`, with the run bounds or without, every pair once (`test_near_pairs_come_in_groups_no_larger_than_near`). One box's segments are found by their bounds alone, not through those groups, and agree with `_seg_hits` (`test_one_box_is_judged_by_its_segments_bounds_without_grouping`). The line height is measured once per font and again after the widget's own or inherited font changes (`test_the_line_height_is_measured_once_per_font`). A paint at the minimum height places every label where the floor search's unseen layout placed it, searching for none, and draws what a diagram that replays no layout draws; a font, palette or width change, or a `show_term` drawing other panels, lays out anew, one drawing the same panels keeps the layouts, and at most `_SPOTS_MAX` are kept (`test_a_paint_at_the_floor_places_its_labels_where_the_floor_search_did`).
- `tests/timing_diagram_support.py` — `sections` and `keys`, shared by the two diagram suites (a helper, not a test file).
- `test_inequality_diagram.py` — the whole-inequality view, over every inequality (at every pin a panel draws the clock at, every edge the clock makes in the panel's window is drawn, one UI apart and alternating, and two pins' clock rows are one sequence shifted by the clock's flight, so no pin holds a level through an edge the other makes, in the whole view of every leg and the term diagram of every term, `test_every_pin_draws_the_clock_as_it_runs_there`; the footnote states a view's own note on how it is drawn in place of the leg's (PM_contention's at the Peripheral alone, PP_contention's at A alone), `test_a_views_own_note_takes_the_place_of_the_legs_in_the_footnote`; a chain span's label sits over its own span, or beside it at most its own height past an end over no other span of its chain, or has a leader whose last piece points at its span between its ends, in an arrowhead, `test_a_span_label_reads_as_its_own_span_s`; a leader's arrowhead stops at least the leader gap (`_leader_gap`) short of its span's line, no two arrowheads meet, no leader crosses another's arrowhead, and by default inequality 8)'s leaders cross no other, `test_a_leader_s_arrowhead_stops_short_of_its_span_and_clear_of_the_others`; no chain label holds a guide or any other line, `test_no_chain_label_sits_over_a_guide_or_a_line`; every chain label lies within its panel's plot and one with no leader within the room the panel keeps by the chains (`_lanes`), `test_the_room_by_the_chains_holds_every_chain_label`; these three at the pane's and the maximized page's layouts, over every case, a SoundWire Peripheral and peripherals apart; the leg's title wraps in the width
  left of the corner widget, or below it at the full width where beside it it would take more
  lines, and the panels start under its last line, on one line where it fits,
  `test_the_title_wraps_clear_of_the_corner_widget_and_the_panels_start_under_it`): at seven
  column pairs, among them SWI3S PHY2 EDE on both sides, a SoundWire side, handover UIs 0 and 2,
  late turn-ons and late releases, a slow keeper, holding margins of both signs on every leg and
  on the platform scope's cases a short handover, contention, EDE contention and keeper leg
  (`test_the_cases_hold_margins_of_both_signs_on_every_leg`), stacked at 380 and 900 px and side
  by side at 1580 px (and 1000 px tall), no text box overlaps another or holds a line or dot,
  each lies in its panel's plot, and the footnote starts under the panels
  (`test_no_text_overlaps_another_or_a_line_and_the_footnote_is_under_the_panels`); every span's
  label is its term and its length, the margin's "margin", on every leg and of
  either sign, never overlap or short, and its sign, a gathered P→P term's two detections
  each by its own crossing, every label finding a free spot, no crossing's lane word drawn
  full size after its subscript
  (`test_every_span_label_shows_its_term_and_its_length`); a crossing's span label in the
  whole view and the term diagram sets its lane word in the pair's subscript after
  `LANE_SEP`, X<sub>MP,CLK</sub>, X<sub>MP,B,CLK</sub>, X<sub>K,DATA</sub>, the term diagram
  naming a gathered term by its pair alone, and follows `LANE_SEP` when it is set to "_"
  (`test_a_crossing_label_puts_its_lane_word_in_the_subscript`); each column's heading numbers, a term
  of the wrong sign in parentheses, add up to its margin
  (`test_a_columns_numbers_add_up_to_its_margin`); the time axis's 0 is under the chains' start,
  also where a span of the wrong sign runs back before it
  (`test_the_time_axis_counts_from_the_chains_start`); the margin's line ends where the
  first chain ends, its last span's end, pointing back where the margin is negative
  (`test_the_chains_close_on_the_margin`); a panel fills no band through the rows, on a gap, a
  short margin, a contention and a keeper leg (`test_no_band_is_filled_through_the_rows`); every guide a panel draws is vertical and starts at a dot drawn on a waveform, a chain point on no drawn ramp having none, over every case and leg, inequality 1) on the default inputs holding such a point in both panels (`test_every_vertical_guide_drops_from_a_point_drawn_on_a_waveform`); every dot lies on a line the panel draws, over every case and a keeper release in the middle of its ramp, the keeper having followed after it drawn on the level the wire holds (`test_every_dot_sits_on_a_drawn_line`); each row draws two lines across the plot, its
  receiver's GND and V_DD, or the device's at its pin, labelled with that device
  (`test_each_row_draws_its_receivers_rails`); side by side, the two columns' panels of every
  leg start their rows, draw their chains and time axes and end at one height, at the minimum
  height and a taller one, also where one column's labels take a tier more (keeper_Per on the
  EDE case) (`test_side_by_side_panels_share_one_height_and_their_axes_line_up`); a level line, a 20 % or 80 % point's or a
  threshold's, runs through its point within its edge's ramp, short of the plot's width, one per
  edge and level (`test_a_level_line_is_drawn_at_its_points_edge_alone`); the view exports as
  PNG, SVG and PDF, on the light palette too, and every leg at every case, a negative setup time
  among them, is drawn whole and exports (`test_the_view_exports_and_covers_every_leg`); on the
  page, a click on a heading or an equation row off its terms draws the inequality whole, a
  second click or blank space closes it, a term click draws the term, and the pane maximizes
  either way (`test_a_click_on_a_heading_or_an_equation_draws_the_inequality_whole`); every
  inequality's equation row draws it whole with both columns and the export enabled
  (`test_every_leg_s_equation_row_draws_it_whole_on_the_page`); drawn whole, every inequality is
  titled with the number its equation row starts with and its name, its heading's text and,
  for a setup or hold inequality, the launch (", t_DD" or ", t_ZD"), also while its result is
  computed (`test_the_whole_inequality_title_is_its_number_and_name`); a single leg is named so
  in the diagram's title, whole and for a term, the copied summary and Export Results, the
  tree's headings keep the plain title, and the drawn title subscripts the launch
  (`test_a_single_leg_is_named_by_its_heading_and_its_launch_everywhere`). The
  platform scope sweeps the label, rail and level-line tests over the default, EDE and
  slow-keeper cases (`_PLATFORM`), the whole suite over all seven; `tools/diagram_cover.py`
  checks the platform scope reaches every branch of `ui/inequality_diagram.py` the whole
  sweep does. With the diagram maximized, Previous and Next (the ← and → buttons and the Left
  and Right keys) draw the neighbouring inequality of the tree's numbered order whole and
  disable at the first and the last
  (`test_next_and_previous_draw_the_neighbouring_inequality_and_disable_at_the_ends`), in either
  column choice (`test_stepping_follows_the_trees_order_in_either_column_choice`), clear a
  highlighted term and leave the term's drawing for the whole one
  (`test_stepping_clears_a_highlighted_term_and_leaves_the_whole_drawing`), and a restore shows
  the inequality stepped to selected and scrolled into view
  (`test_restoring_the_diagram_shows_the_inequality_stepped_to_selected`); that reveal is a
  one-shot owned by the view, so a view deleted before it fires is not called back
  (`test_restoring_a_stepped_diagram_calls_back_only_a_view_still_alive`). The buttons are tool
  buttons in the corner row directly left of the ⤢, filled at rest as the ⤢ is while checked
  in both palettes, shown only while the diagram has the page
  (`test_the_arrows_are_corner_buttons_built_and_styled_as_the_maximize_button`). The keys act
  only while the diagram has the page (`test_the_arrow_keys_step_only_while_the_diagram_has_the_page`),
  with the focus in the view or nowhere (`test_the_arrow_keys_step_with_the_focus_in_the_view_or_nowhere`),
  and a focused tree elsewhere in the window keeps its arrow keys
  (`test_a_focused_tree_outside_the_view_keeps_its_arrow_keys`,
  `test_the_page_stops_taking_the_arrow_keys_when_the_diagram_gives_the_page_back`).
- `test_timing_results_export.py` — the Timing page's Export Results: the CSV reads back with
  the csv module as a title row, the inputs as name/value rows, a blank row, the table header
  and a row per inequality per column, 34 in the tree's order
  (`test_the_csv_holds_the_inputs_and_a_row_per_inequality_per_column`); each row's margin is
  the margin the page's summary shows for its column, its substitution ends in "=" and the
  margin and its equation in ">= 0", the four P→P setup and hold equations and P→P
  contention's, and no other, naming t_PD,mis,AB; the F_MAX column is the tree's F_max without its unit,
  empty where the tree shows none (`test_the_f_max_column_is_the_f_max_the_page_shows`); a
  column an inequality does not apply to keeps its row, reading "does not apply:" and the
  reason with its results empty (`test_a_column_an_inequality_does_not_apply_to_keeps_its_row`);
  every cell is ASCII on a SoundWire Manager with an EDE Peripheral and no text cell starts
  with -, =, + or @ (`test_every_cell_is_ascii_and_a_leading_minus_is_quoted`); the dialog
  starts in the Timing page's last folder and remembers the chosen one
  (`test_the_dialog_starts_in_the_last_timing_folder_and_remembers_the_chosen_one`); a failed
  write and a page with no margins show a message naming the file and write nothing
  (`test_a_failed_write_or_a_page_with_no_margins_is_reported`); the buttons read Save Example
  Settings, Load Example Settings and Export Results…
  (`test_the_buttons_read_save_and_load_example_settings_and_export_results`). Copy Summary,
  from its action and from the page's context menu (which holds it and Export Results…), puts
  the page's plain-text summary on the clipboard
  (`test_copy_summary_puts_the_summary_on_the_clipboard`); the Copy key copies it with the
  focus on the inequalities, and a number box holding a selection keeps the key for that
  selection (`test_the_copy_key_copies_the_summary_in_the_page_and_a_number_box_keeps_it`).
- `test_timing_diagram_export.py` — the term diagram's export: a PNG at the screen's pixel
  ratio is the widget's own paint pixel for pixel with the text antialiased in grey (an image's
  text is never antialiased by subpixel, a widget's may be), and a PNG at another scale, an SVG and a PDF
  paint the same text boxes and lines, at a launch, a crossing and a strip of points on no
  drawn ramp, with the widget's label spots replayed or placed anew on the export's device,
  an export leaving the widget's paint as it was
  (`test_the_export_paints_what_the_widget_paints`); every text drawn and every font measured
  is hinted vertically at most, so it takes its design widths on every device
  (`test_every_text_takes_its_design_widths`); a PNG decodes at the size times the
  scale, an SVG parses as XML holding the diagram's text with a generic font after each
  family, and a PDF is one page of the diagram's size; an export with no diagram, while
  computing, or of an unknown format or scale is refused; light background on the dark palette
  paints the light palette's background and edge colours and leaves the dark palette active;
  the two actions are in the diagram's context menu, disabled with no diagram and while a
  recompute runs, and the light background one shows on the dark palette only; the dialog's
  filter picks the format and PNG scale (2× by default) and the file takes its extension; a
  write that fails, and a diagram closed while the file is chosen, show a message naming the
  file; the offered name is the leg and the term, and `suffixed_save_path` puts its suffix in
  place of a `replaced` extension, asking before replacing an existing file.
- `test_timing_view_columns.py` — the Timing page's columns at the calculator, from the inputs its
  seed tables give (`tests/timing_page_inputs.py`), building no page (core): for every pairing of
  the spec selectors no column of any inequality prices a device's t_DZ and its EDE Delay together,
  and the equation and substitution texts anchor every term on its key, in order
  (`test_no_column_prices_a_release_by_t_dz_and_by_an_ede_delay_of_one_device`); for the default
  pairing, EDE on both sides and a SoundWire Manager with an EDE Peripheral, every term a column
  prints has a panel in each column, drawn where the column holds it, with the note that the flights net to zero on
  the P→M and P→P contention legs only, and "not in this column" where it does not, and the EDE
  Delay terms appear where an EDE side is (`test_every_term_a_column_prints_has_a_panel_in_each_column`).
  Under All near the Manager and All at the far end every inequality's corner line opens with
  the peripherals' distance, 0 cm or the bus length row's max, names no Bus Length pick and
  reaches the whole-inequality footnote; under a driver placement each P→P setup and hold
  leg's line opens with the driver's and the sampler's distance ("driver at 30 cm, sampler at
  0 cm") and no other leg's names one; under Worst Per Inequality none names a distance
  (`test_a_pinned_placements_corner_line_names_the_peripherals_distance`).
  No two distinct terms of an inequality, and no two distinct crossings within them, print alike
  once the crossings drop ,late / ,early, the anchor corrections and ramps to V_OH / V_OL drop
  ,fast and the keeper's response reads Man_t_Keeper: for every pairing's columns at their worst
  corners (`test_no_two_terms_of_an_inequality_print_alike`), and at the calculator over the spec
  pairings, EndDriveEarly, handover UIs, ramp shapes, launch modes, P→P placements, a forced
  keeper and shifted windows, which yield anchor corrections and ramps with and without ,fast
  (`test_no_two_terms_of_an_inequality_print_alike_across_the_models_options`); the check finds a
  constructed clash of two crossings, and of an anchor correction or a ramp with and without
  ,fast, and none between crossings differing by ,fast
  (`test_a_clash_of_two_crossings_that_print_alike_is_found`).
  On the Example column with both sides on the EDE source, a 1 ns higher EDE Delay maximum moves
  only the contention legs its device releases on, each 1 ns shorter, and a 1 ns higher minimum
  only the device's keeper leg, 1 ns longer, through the worst-corner search
  (`test_an_ede_delay_rows_max_moves_only_contention_and_its_min_only_the_keeper`); on every
  pairing with an EDE side the Specification column holds no EDE Delay row, releases neither side
  by one, and its margins do not move with the EDE Delay its inputs carry
  (`test_the_specification_column_reads_no_ede_delay`).
  One gui test pins the helper against the page: Reset to every pairing, and to the variants the
  core tests use, the page reads the inputs `column` gives, and on the default pair it shows the
  calculator's worst corners at them (`test_the_page_reads_the_inputs_its_seed_tables_give`).
- `tests/timing_inputs.py` — the timing model's inputs over the ranges the Timing page admits, for the family tests (a helper, not a test file): `boundary_inputs` (F_CLK × duty × placement × clock flight from just under UI/2 to 40 UI, each kept where its bus length is within the page's 0–10000 cm, × EDE × handover UIs), `random_inputs(seed, n)` and `control_inputs` (flights below UI/2).
- `test_timing_family_model.py` — the timing model's families over `timing_inputs`. Clock edge identity: every leg builds a timeline at every flight the page admits (to 40 UI: 10000 cm at 27 MHz), every clock at every pin numbered consecutively, its edges a UI apart and alternating in polarity, edge n of one polarity at every pin, and one edge's references at two pins a flight apart, `j·t_PD + i·t_PD,mis` with j in −2..2 and i in {−1, 0, 1} (`test_every_leg_numbers_its_clock_edges_at_the_boundary_flights`, `…_at_random_inputs`; flights below UI/2 the control, `test_the_flight_oracle_holds_below_half_a_ui`); a clock ramp built without its edge number is refused (`test_a_clock_ramp_without_its_edge_number_is_refused`). Clock edges whose numbers and polarities disagree are refused naming the leg (`test_a_clock_edge_of_the_wrong_polarity_is_refused_naming_the_leg`), and a leg with no gathered term says so (`test_a_leg_with_no_gathered_term_says_so_naming_the_leg`). The full grid and 11,000 random points are the slow tier (`…_over_the_full_grid`). The gathered term: every leg builds at every noise fraction α and supply tolerance δ of a grid crossing both joiners of a gathered bracket, " − " and " + ", and its gathered term carries its crossings (`Term.parts`), keyed by the two peripherals on the P→P legs and PP_contention and by the two corners on keeper_Per, no other term carrying any; on a " − " bracket, the control, its detections are labelled with the crossings its text names (`test_every_gathered_term_carries_its_crossings`; the full grid and 5,500 random points slow).
- `tests/timing_page_inputs.py` — `column` and `worst`, the Timing page's column inputs from its seed
  tables and their worst corners, shared by `test_timing_view_columns.py` and
  `test_timing_cross_spec.py` (a helper, not a test file).
- `test_timing_family_files.py` — the Timing readers over `hostile_values`: every numeric Diagram Settings value × every hostile number reads as the number held to its range, with a note naming it where it was outside (±inf and 400- to 5000-digit integers too), and NaN, a flag, text or null as not a number, the default kept (`test_every_numeric_diagram_setting_reads_any_number`); every colour, dash, weight and family leaf × every hostile number and text is kept or noted with its default kept (`test_every_text_diagram_setting_reads_any_value`); a file naming another format is refused, and a later or non-whole version is read with the workspace's wording (`test_a_diagram_settings_file_names_its_format_and_version`); 200 levels of nesting read and 201 are refused naming the file, through `from_json`, Import Diagram Settings and Load Example (`…_nested_past_the_limit_is_refused`, `test_import_diagram_settings_reports_what_it_refuses`); one bad stored entry keeps the other stored settings (`test_one_bad_stored_entry_keeps_the_other_stored_settings`); every Example number of a Timing file, every leaf of one at once, and every number of an Example file × every hostile value read without raising, a number past its range at the nearest end, every note at most 600 characters, the page computing on (`test_every_example_number_in_a_timing_file_reads_any_number`, `test_every_leaf_of_a_timing_file_reads_any_value`, `test_every_example_settings_number_reads_any_number`, `test_open_timing_settings_reads_a_number_past_float_range`); a saved Specification value at each row whose table value is a range end, and two others, differs exactly when it is a number more than half a displayed step from the table, ±10⁴⁰⁰ and ±1e400 included, and is noted as not a number otherwise (`test_a_saved_specification_value_is_compared_with_the_table`). Export Diagram Settings over an existing and a new file, in a folder that takes a second file, refuses one or refuses its name, with the disk full, the settings text failing or an interrupt, leaves the file holding its old content or the complete new one and no other file, a failure shown in a message naming the file (`test_export_diagram_settings_keeps_the_file_it_replaces`). Its every line ends in LF where a text file written with the platform's default gets CRLF, so its bytes are the settings' text in UTF-8 on every platform (`test_export_diagram_settings_writes_lf_line_ends_on_every_platform`). Export names and folders: a png, svg or pdf typed in lower, upper or mixed case, under each PNG scale, SVG and PDF filter, picks its format and keeps the name, a PNG at the filter's scale where the filter is a PNG one, else 2×; no extension, `.jpg`, `.tar.gz` or `run 1.5` takes the filter's format and extension (`test_a_typed_extension_picks_the_export_format`); Export Diagram, Export Results, Save and Load Example and Export and Import Diagram Settings start in the Timing folder and remember the one chosen (`test_every_timing_dialog_starts_in_and_remembers_the_timing_folder`). A Diagram Settings file in another encoding than UTF-8 reads with a note naming it, and one over 1 MiB is refused (`test_a_diagram_settings_file_in_another_encoding_reads_with_a_note`); inputs the model refuses while a column is read show the refusal at once and the summary says there are no margins (`test_inputs_the_model_refuses_show_no_margins`); Load Example and Import Diagram Settings given each path `fault_fs.READ_FAULTS` names show one message and change nothing (`test_every_timing_reader_reports_a_file_it_cannot_read`).
- `test_timing_family_layout.py` — label room and fit, through the extents harness `diagram_extents.py` (each panel's text boxes with its plot, its lines, and any exception a paint raises): at the axis-number, axis-weight, tick, span-label, every-key-high and band-maxima points, drawn whole and as terms at 462, 900 and 2400 px and at the diagram's least width where that is wider, every text box lies in its plot and the widget, every time axis draws its unit and a number, and no paint raises (`test_every_label_lies_in_its_panel_and_every_axis_draws_its_numbers`), but at the points of the running platform's clipped set (`timing_layout_platforms.CLIPPED`, none on macOS), each a strict expected failure and each a default-tier point; every numeric style key sizes a band of `_BAND_KEYS` or is declared in `_NO_ROOM` (`test_every_numeric_style_key_sizes_a_band_or_is_declared_to_size_none`); the maximized pane is as wide as each column's widest label with the plot's insets (`test_the_diagram_pane_holds_the_widest_label_it_draws`). The `slow` tier sweeps every key high and low alone, every key high, every key low and 12 seeded random points over every leg whole and the terms of 9 seeded legs at 462 and 900 px (`test_every_label_lies_in_its_panel_over_the_full_style_grid`). At every default-tier point the drawing's size and every panel's text boxes and leader lines equal, to the bit, those the running platform's record holds from the per-spot search (`timing_layout_platforms.PLACEMENTS`: `fixtures/timing_layout_placements.json` on macOS, `timing_layout_placements_linux.json` and `timing_layout_placements_win32.json` on the guests), each point drawn in a process of its own, since fonts whose pixel sizes round alike share one font engine and the first made sets their text's widths (`test_the_batched_search_places_every_label_where_the_per_spot_search_did`); a row's drawing, in a process whose first text was measured in the `_design` copy of a 10.08 pt or 9.45 pt font, equals the same drawing made first, `_design` giving a point-size font a whole pixel size (`test_a_placement_pin_row_holds_whatever_fonts_were_made_before_it`). The row is the first default-tier point at a 2.0 axis font that the platform's record pins. At a point the pin skips, its recorded leaders crossing or touching or its row floor moved by the leader rule (the platform's `FLOOR_CROSSED`), the drawing crosses no more pairs of leaders than the record; at a touching point of the platform's `MORE_PAIRS`, each in its crossing set, it crosses more, a strict expected failure. Each platform's record holds every default-tier point and no other (`test_every_platforms_placement_record_covers_the_default_tier`). `_Ink._edges_of` is asked only for the lists a panel holds (`test_box_edges_are_kept_only_for_the_held_lists`). Every leg of the default inputs drawn whole at 380 and 462 px and every term of the first specification at 380 px draws no two leader lines of a panel crossing at a point inside both, headed or not, and its rows under `_ROW_MAX`; a crossing counts as a miss only where growing helps: a chain label whose leader would cross another gives its lane one more tier, up to three, and with its lane at three counts nothing, the rows' height not moving a chain label, while its crossing stays one the scans see, at the first scan point of the platform's crossing set with a lane at its third tier (`test_a_chain_lane_at_its_last_tier_does_not_grow_the_rows`); any other label whose leader would cross another counts as a label with no free spot so that the rows grow; over the default tier and the slow scan's points `_TIERED` names; the same holds in the page's two views, every leg whole and every term of the first specification reduced beside the inequalities at 380, 420 and 462 px and maximized side by side at 900, 966, 1200 and 1499 px, the harness drawing each as the page does (`ext.VIEWS`; `test_no_leader_crosses_another_in_the_pages_views`), and at every point of the default tier's styles, where the rows may reach `_ROW_MAX` (`test_no_leader_crosses_another_at_every_style_point`); the `slow` tier draws every whole case at seven widths and the terms at 380, 462 and 900 px, and the points that cross are exactly those of the known set (`test_no_leader_crosses_another_over_every_case_and_width`). The points where neither taller rows nor a further tier frees a leader are one named set per platform, since the fonts differ: `_CROSSING` is the running platform's set of `timing_layout_platforms.CROSSING`, keyed by `sys.platform`, and a platform with no set of its own fails rather than reading another's (`test_a_platform_with_no_record_of_its_own_fails`); each platform's records name the default font family they were measured with (`timing_layout_platforms.FONT`: Noto Sans on Linux, from the fonts-noto-core package that every Ubuntu CI job installs), and the CPU architecture they were measured on (`MACHINE`: darwin-arm64, linux-aarch64, win32-AMD64); in a run whose default font is another family the file's record-comparing tests are skipped, naming both families, and `test_timing_layout_font.py` fails once (`test_the_running_default_font_is_the_one_the_layout_records_were_measured_with`, `test_every_platform_names_the_font_its_records_were_measured_with`), and in a run on another architecture they are skipped, naming both, and nothing fails (`test_a_record_holds_only_on_its_own_architecture`): the Linux guest is the authority for Linux layout; each point of it is a strict expected failure, so a point outside it that crosses fails and one in it that stops crossing fails, and each set only shrinks; every name of every platform's set is a point the scans draw (`test_every_platforms_sets_name_only_points_their_tests_draw`). A layout depends only on its inputs: at five scan points whose chain lanes take further tiers, and at the default PM_hold drawn whole at 462 px with span labels at 2.5, where tiers carried from another layout move the row floor, the diagram laid out at another width and back, shown again with the same sections, and painted with no layout kept has the height and places every label where it does laid out fresh and where a diagram that keeps no layout does, and at the five scan points no painted line runs through a text box (`test_a_layout_depends_only_on_its_inputs`).
- `test_timing_layout_font.py` — the default font family the Timing diagrams' layout records were measured with (`timing_layout_platforms.FONT`, read through `timing_layout_font.py`) is the running one (marked `gui`): when it is not, `test_timing_family_layout.py`'s record-comparing tests are skipped and this file fails once, naming both families; on another CPU architecture than a record's (`MACHINE`) those tests are skipped, naming both, and this file passes.
- `test_timing_family_page.py` — the Timing page's families. The draw commit: a leg made to fail (the page's `leg_timeline` replaced for it) on every route that draws — a click on the inequality or on a term, stepping the maximized diagram, an input edit applied by flush, by the event loop or by a later recompute — closes the pane, names the inequality and the error in the advisory line and raises the error on; the pane is then hidden or shows the drawing `_drawn` names, the status reads *Computing…* only while a recompute runs, Export is enabled only while the pane holds a drawing, and the next edit computes and draws, with no paint raising (`test_a_diagram_that_cannot_be_drawn_closes_and_says_so`, `test_a_redraw_that_cannot_be_drawn_closes_and_the_page_computes_on`); at a 300 cm bus and at α 19 % every leg draws whole and every term of the legs that once failed there draws (`test_every_leg_draws_whole_at_inputs_that_once_failed`, `test_every_term_draws_at_inputs_that_once_failed`). Clocked launch placement: under 2× and 4× clocks, each Manager launch row placed at 0, ¼, ½, ¾, 1 and 2 UI at 12.288 MHz shows, at 0.01–27 MHz, where its placement falls, past 10000 ns where it lands there, the model evaluating the same value, through a rate change and back, a reopen with no moved, grid or clamp note, and Load Example (`test_a_clocked_launch_row_keeps_its_placement_on_every_path`); an inverted launch range stays exchanged across rate changes, typed or read (`test_an_inverted_launch_range_stays_exchanged_across_a_rate_change`); an earlier version's file holding 10000 ns at 4× and 0.025 MHz reads 9000 ns with one note (`test_a_file_from_an_earlier_version_holding_a_clamped_launch_row_reads_its_grid_point`); a fresh page restores a saved clocked page key for key with no note (`test_saving_and_reopening_a_clocked_page_is_the_identity`). The commit keyed on the edit: an inverted analog range, an inverted clocked launch range and an off-grid launch value, typed and then interrupted by the placement or a ramp-shape selector, the Handover or keeper box or an F_CLK commit, end as with no interrupt when focus leaves the row, in the saved Example file and in a workspace snapshot, min ≤ max (`test_a_typed_value_is_checked_whatever_was_used_before_its_commit`); a snapshot taken with an inverted minimum typed and focus not left holds the pair exchanged and changes nothing on the page (`test_a_snapshot_changes_nothing_on_the_page`); Save timing settings writes the checked row (`test_save_timing_settings_writes_the_checked_row`). A clocked launch value typed on a grid point, focus not left, is computed as committed by the copied summary, the exported rows and the page's margins after a Handover box click, and once focus leaves the page is up to date with the same margins (`test_a_launch_value_typed_on_the_grid_is_computed_before_focus_leaves`). Ink at paint: every inequality drawn whole, with its margin passing (12.288 MHz) and failing (40 MHz), is coloured as a fresh drawing after an appearance switch either way and a margin-colour change (`test_a_whole_inequality_is_coloured_as_a_fresh_drawing_after_a_restyle`), and its light export from the dark appearance as a light drawing (`test_a_light_export_from_the_dark_appearance_is_coloured_as_a_light_drawing`), by the SVG's colours; no field of any panel holds a colour (`test_no_panel_holds_a_colour`).
- `test_timing_view_page.py` — the Timing page: Save and Load Example Settings start in the last timing folder and remember the one chosen (`test_save_and_load_example_start_in_the_last_timing_folder_and_remember_theirs`), the Manager-forces-keeper switch (keeper_Man's
  rows, summary line and diagram panels say it does not apply, keeper_Per is unchanged, the
  flag round-trips, a non-boolean one is reported and read as false, a missing one is false,
  and Reset clears it); the spec selectors (both start on PHY2 and leave out only the proposed
  revision), term keys (every printed EDE Delay and t_DZ term keys on its own input row, `test_an_ede_release_term_keys_on_the_row_it_reads`; a SoundWire anchor with a trailing `,fast` keys on its row, `test_a_soundwire_anchor_priced_on_the_fast_edge_keys_on_its_row`) and the washes of the rows an EDE release reads (a click on each of the releaser's t_DD, t_RF DATA and t_EDE terms washes the input row of that name, and UI washes none; `test_each_row_an_ede_release_reads_washes_its_term`), restored and loaded settings (a value that is
  not a number takes the selected pair's default and is reported, a saved handover_ui of true or false is kept, a missing one takes the selected pair's allocation (one UI on PHY2, none on PHY1 or EDE), and one that is not true or false is reported and takes the pair's allocation too (`test_a_saved_handover_flag_is_kept_and_a_missing_or_bad_one_follows_the_pair`), a number saved as text takes the pair's default and is reported (`test_a_saved_number_given_as_text_is_reported_as_not_a_number`), a range with its minimum above its maximum is exchanged and reported, Save and Load
  Example as JSON, a non-JSON file refused without a YAML reader), the hints (trace, one line with its clearing clicks in its tooltip, `test_the_trace_hint_says_a_click_draws_the_term`; launch limit), the
  diagram pane (closes when its term is cleared, a maximized diagram is put back, neither splitter side collapses, the
  Corner line), a substitution row's margin followed by its F_max to the thousandth of a MHz in parentheses, "(F<sub>MAX</sub> 15.128 MHz)" with no "F_max" in the row, the F_max red below the rate, in the text colour at or above it, "FAIL" in the parentheses where it fails at the lowest rates, nothing after the margin where the leg never fails, on setup and handover-hold legs, and the note naming higher passing rates as the row's tooltip, and an inequality with no UI term showing no F_max and no tooltip whatever its F_max, unless its column's Manager launch is clocked and it holds a Manager t_DD, t_ZD or t_DZ (`test_an_f_max_follows_the_margin_red_below_the_rate_and_absent_where_none_bounds`), a parenthesised negative coefficient in the substitution
  row, and the summary text; the summary's header names the columns the page shows: Spec/Example on a plain bus, PHY2 Proposed/PHY2 EDE with both sides on the EDE source, and 'Spec / PHY2 Proposed'/'Example / PHY2 EDE' with one, its F_max columns headed 'F_MAX (MHz)' (`test_the_summary_header_names_the_columns_the_page_shows`). A column heading names only what its column holds on every row: over the four pairings of plain and EDE sides, a side off the EDE source holds the spec as it stands and its Example, a side on it the PHY2 proposal and EDE (`test_a_column_heading_names_only_what_the_column_holds_on_every_row`). A per-edge slew tolerance of 100 % shows "No margins" in the tree, the advisory line and
  summary_text, is reported as an unevaluable-settings import note on load, and the margins return when the value is set
  back (`test_a_slew_tolerance_of_100_percent_shows_no_margins_and_recovers`); the notice quotes τ as typed, 100 % or 10000 %,
  not the range's midpoint (`test_no_margins_quotes_the_tolerance_as_typed`), as the corner search checks every row at its
  min and at its max first (`test_a_row_end_the_model_refuses_is_quoted_as_typed`). An Example range typed with its minimum
  above its maximum is exchanged on editingFinished, the advisory line says so, the margins equal those of the ordered
  range, and the note clears on the next range edit
  (`test_a_typed_minimum_above_the_maximum_is_exchanged_when_editing_finishes`); an inverted range gives the exchanged range's margins before editing finishes (`test_an_inverted_range_gives_the_margins_of_the_exchanged_one_before_editing_finishes`). No label states the handover allocation, with the Handover UI box ticked or cleared on a PHY1, PHY2 or EDE pairing, toggling the box leaves the top bar's height as it was, and the box's tooltip names the 1·UI term (`test_the_handover_box_shows_no_status_text_and_its_bar_keeps_its_height`). Both spec selectors offer the EDE source as 'SWI3S PHY2 EDE' under its key, settings naming the key select it with no warning, and the title's tooltip and the column headings name it (`test_the_ede_choice_reads_swi3s_phy2_ede_and_settings_load_it_by_its_key`). Where the columns' terms differ the inequality shows an equation row per column, headed by its label, each followed by its own substitution row, over the four pairings of plain and EDE buses (`test_a_leg_whose_columns_differ_shows_an_equation_row_per_column`); across every inequality, with a SoundWire Manager and an EDE Peripheral, no row holds a device's t_DZ and its EDE Delay together, and every term of every row is an anchor on its column's key (`test_no_equation_row_holds_a_release_by_t_dz_and_by_an_ede_delay_of_one_device`; every pairing is checked at the calculator in `test_timing_view_columns.py`); a plain bus has one row per inequality (`test_a_plain_bus_shows_one_equation_row_per_inequality`); each substitution sums to its column's margin within the rounding bound of the row's own printed numbers (`test_each_rows_substitution_sums_to_its_columns_margin`); the summary's Terms block follows the same rule after the margin table and a binding line per column (`test_the_summary_prints_an_equation_line_per_column_where_the_columns_differ`). A range typed upward, minimum first, is not exchanged between the boxes while it is typed, and is checked once focus leaves both boxes of its row (`test_a_range_typed_upward_box_by_box_is_not_exchanged_between_the_boxes`). With the page or the diagram maximized, an input the model cannot evaluate shows its 'No margins' reason above the results, and the term diagram closes even when it is maximized (`test_an_unevaluable_edit_on_a_maximized_page_is_explained_above_the_results`, `test_an_unevaluable_edit_closes_the_term_diagram_even_when_it_is_maximized`); maximizing the diagram with no term drawn leaves the page as it is (`test_maximizing_the_diagram_with_no_term_drawn_leaves_the_page_as_it_is`); a click on a substitution row's margin or its F_max keeps the traced term (`test_a_click_on_a_margin_or_an_f_max_does_not_clear_the_term`). The page opens on inequality 1) drawn whole with its heading washed, showing its title and 'Computing…' until the first result (`test_the_page_opens_on_inequality_1_drawn_whole_and_blank_until_its_result`); Reset and Load Example Settings return to it from a term or another inequality, and a spec change keeps what is drawn (`test_reset_and_load_example_return_the_diagram_to_inequality_1`); a later click on a term or a heading behaves as on any page, the wash following the heading of the inequality drawn whole (`test_a_click_after_the_default_view_behaves_as_on_any_page`). The tree is one column, the rows' text, under a blank header (`test_the_tree_is_one_column_under_a_blank_header`); each substitution row ends in ' = ' and its margin, in the diagram's margin green where positive, the page's red where negative and the text colour at zero and for '—', in both palettes, matching the summary's margins, and each colour reads at 4.5:1 on the page background, the dark red at 3:1 (`test_a_substitution_row_ends_in_its_margin_coloured_by_its_sign`). With the diagram open the splitter gives the inequalities the width of the tree's typical row, a substitution row with its margin and F_max, and the diagram the rest, keeps the diagram's minimum on a narrow page, keeps a dragged split through a resize and fits again once the pane is reopened (`test_the_splitter_gives_the_inequalities_their_typical_row_and_the_diagram_the_rest`); the typical row is the 90th-percentile row, nearest rank, widened by 15 % and no wider than the widest (`test_the_typical_row_width_is_the_90th_percentile_row_widened_by_15_percent`); at the default 1700 × 1050 page with the diagram open every row fits the pane, the four P→P setup rows among them, and nothing scrolls sideways (`test_the_pp_setup_rows_fit_the_pane_at_the_default_page`); a row much wider than the rest runs past the pane's edge and the cards end where the pane does (`test_a_row_much_wider_than_the_rest_scrolls_rather_than_widening_the_pane`); the tree, the summary, the term diagram's headings and an exported diagram print the crossings without ,late / ,early and the keeper's response as Man_t_Keeper, the trace keys unchanged (`test_the_page_prints_crossings_without_late_or_early_and_the_keeper_as_man_t_keeper`); on SoundWire buses and an EDE Manager they print an anchor correction and a ramp to V_OH / V_OL priced on the fast data edge without ,fast, and a crossing's ,fast or ,slow (`test_the_page_prints_anchors_and_ramps_without_fast_and_crossings_with_fast_or_slow`); the summary's margin table names each inequality by its number and name, the heading text the tree shows and, for the setup and hold legs, the launch (t_DD or t_ZD), and by no internal name (`test_the_summary_names_each_inequality_by_its_number_and_name`); the summary names the specification column 'Spec' throughout and fills its F_max difference column (`test_the_summary_names_a_column_one_way_throughout_and_fills_its_f_max_difference`); a clocked mode's launch hint names the driven column and the one keeping its analog delays by their headings; in analog mode on an EDE bus it says both columns use the tabulated ranges, and its seeding sentence appears only where the Manager is on the EDE source (`test_the_launch_hint_names_the_columns_the_page_shows`). With every MP leg holding to the toggle ceiling under a 2x launch the hint reads bound by t_RF (`test_the_launch_hint_is_bound_by_t_rf_where_every_mp_leg_holds_to_the_ceiling`); the limiting leg is judged against the toggle ceiling of its own worst-corner inputs (`test_the_launch_limit_reads_each_legs_own_toggle_ceiling`). Save Example Settings writes through a temporary sibling file: a failed write leaves the previous file whole, leaves no temporary file behind and shows the error (`test_save_example_leaves_the_earlier_file_whole_when_a_write_fails`). Save Example Settings stages in a new, uniquely named sibling file, so a file of the user's named '<target>.tmp' is neither overwritten nor removed, on success or failure (`test_save_example_stages_in_a_new_file_and_leaves_the_users_own_files_alone`). Load Example Settings's size cap counts bytes on disk, so a file of multibyte characters over the cap is refused (`test_load_example_caps_the_file_by_its_bytes`). An import warning cuts a saved value's repr to 60 characters, so an oversized value in a settings file cannot make the warning oversized (`test_an_import_warning_shows_a_saved_value_at_a_bounded_length`). A negative coefficient in the substitution row prints with a true minus in the two-factor and gathered forms, and a coefficient that rounds to zero carries no sign (`test_the_substitution_row_signs_every_coefficient_the_same_way`). Names this version does not read are cut to 60 characters in the import warnings, setting names and row names alike (`test_names_this_version_does_not_read_are_cut_in_the_warning`), and list the first three names and count the rest (`test_names_this_version_does_not_read_are_listed_three_at_a_time`). Save Example Settings asks before a `.json` it adds replaces an existing file (`test_save_example_asks_before_an_added_suffix_replaces_an_existing_file`). A switch to a SoundWire Manager spec with a clocked launch selected runs exactly one recompute (`test_switching_to_a_soundwire_manager_with_a_clocked_launch_recomputes_once`). The launch grid's duty is `CalcInputs().duty_min` (`test_the_launch_grid_is_placed_at_the_models_duty`). At each of the four EDE pairings each EDE Delay row's Specification cell reads 'does not apply' and holds no box, its Example cells are two editable boxes seeded 3–7 ns, the settings carry the Example pair and no Specification key, and the Specification column's corners name no EDE Delay row (`test_an_ede_delay_row_reads_does_not_apply_in_the_specification_column`); a committed edit of both EDE Delay ranges moves the Example margins and no Specification margin (`test_an_ede_delay_edit_leaves_the_specification_column_as_it_was`); an EDE Delay typed with its minimum above its maximum is exchanged when editing finishes, and the advisory line says so (`test_an_ede_delay_typed_with_its_minimum_above_its_maximum_is_exchanged`); both EDE Delay pairs round-trip through the settings and an Example file with no import warning (`test_the_ede_delay_ranges_round_trip_through_the_settings_and_the_example_file`); settings carrying a Specification EDE Delay pair, or no EDE Delay key at all, load with no warning, the first setting no box from that pair and the second leaving the Example pairs at their seeds (`test_settings_saved_with_a_specification_ede_delay_or_with_none_load_without_a_warning`). The placement picker is labelled Peripheral Placement and its default, the persisted token `unknown`, reads Worst Per Inequality (`test_the_placement_picker_reads_peripheral_placement_and_worst_per_inequality`). The top bar packs its launch, handover, clock and button blocks beside the spec pickers where they fit and onto rows under them that never run past the width (`test_the_top_bar_packs_its_blocks_into_the_width`); at 1700 and 1100 px it is the page's width, shows no subtitle and no launch advisory line (the title's and the launch selector's tooltips carry them), stacks the Manager picker over the Peripheral one with each ramp model beside it, keeps the keeper switch beside the data launch, and no control runs past the bar or overlaps another, on two rows at 1700 px and at most four at 1100 px (`test_the_top_bar_uses_the_full_width_in_few_rows_and_clips_nothing`).
- `test_timing_view_worker.py` — the Timing page's recompute off the UI thread (`ui/latest_job.py`):
  only the latest request's result is applied (a request superseded before it starts never runs, a
  result collected after a newer submit is dropped), a worker's exception is handed to `fail` and
  then raised on the UI thread (`test_a_worker_s_exception_is_handed_to_fail_before_it_is_raised`),
  a recompute that raises an error that is not a refusal shows no margins and names the error
  rather than staying blank (`test_a_failed_recompute_shows_no_margins_and_names_the_error`), the poll timer applies a finished result, `stop` cancels and joins the worker, and no
  garbage collection runs on a worker (collection is off while one runs). On the page the corner
  search runs on the worker, held there until the UI thread's event loop has ticked (no timing ratio),
  a superseded recompute stops after
  its column and only the newer one is shown, closing the page joins the worker, leaves it holding
  no results and showing it again recomputes, a deleted page's worker stops after its column, and
  an interpreter that exits with a recompute in flight exits with status 0. While a recompute runs
  (the corner search held by the test) the page holds no results: every substitution number and
  margin and every F_max shows the placeholder with the rows, the tree's size and the diagram's height
  kept, the diagram paints no panel, the status line says it is computing and the launch hint shows
  no rate; the result fills them with what a fresh page computes for the inputs
  (`test_the_page_is_blank_while_a_recompute_runs_and_filled_when_it_is_in`). A superseded
  recompute leaves the page blank until the latest result (`test_a_superseded_recompute_leaves_the_page_blank_until_the_latest_result`),
  a retheme while blank keeps it blank in the new palette's dim colour, and `summary_text` and a
  click on a term during a recompute wait for its result (`test_a_read_during_a_recompute_waits_for_its_result`).
- `test_packaging_doc.py` — docs/PACKAGING.md's bundle recipe has one block per OS family, with no
  activation, `&&` or `;`, drives the environment by its own path, pins every install with
  `tools/bundle_constraints.txt` and makes the environment from the interpreter version the review
  record names (`test_the_bundle_recipe_runs_in_any_shell`); its by-path line runs the environment's
  interpreter in sh, bash, zsh, dash, csh and tcsh, each present one
  (`test_the_posix_recipe_reaches_the_environment_by_path_in_each_shell`). The spec's `BUNDLE`
  call sets the macOS bundle identifier section 3 names
  (`test_the_spec_sets_the_bundle_identifier_the_doc_names`).
- `test_data_layouts.py` — the app's data files are found in the layout the running package came
  from (`paths.data_file`, over `tests/path_forms.py`'s `LAYOUTS`: every install scheme this
  interpreter knows, a distribution's `posix_local`, `pip --target`, a frozen bundle and a source
  tree, also one whose path ends as a scheme's purelib does; an installed layout holds an install
  record). Each data file and folder resolves under that layout's data root, at a path plain or
  holding glob characters, and the register map,
  the demo workspaces and the register-map library are read from there
  (`test_data_file_resolves_in_every_install_layout`); a layout holding none gives None whatever
  lies beside its site directory, and the lookups that need a file name it
  (`test_data_file_takes_no_other_layouts_file`); under `--target` the copy below the target whose
  sha256 the install record gives is taken, never one above it (another install's, stale or the
  same), and with no record or no matching copy below the target none
  (`test_data_file_under_target_takes_the_recorded_copy`), also for a target whose path ends as a
  scheme's purelib does, never another install's at that scheme's data directory
  (`test_a_target_at_a_scheme_shaped_path_reads_below_the_target`), and a record that cannot be read names
  none (`test_an_unreadable_target_record_names_no_copy`); a path with a `..` part is refused
  (`test_data_file_refuses_a_path_leaving_the_data_folders`), and so is a name holding a backslash,
  a drive or a `..` part on every platform, also where the platform reads it as a name inside a
  data folder (`test_data_file_refuses_a_name_windows_reads_as_leaving_the_data_folders`), and every data folder is read
  (`test_data_file_reads_every_data_folder`). Help ▸ User Guide reads the guide from
  the same layouts (`test_menus.py::test_the_user_guide_is_found_where_the_data_is`).
- `test_bundle_review.py` — the review record (`tools/bundle_review.toml`) and the tools that read
  binaries for it. Every reviewed distribution is pinned in `tools/bundle_constraints.txt` and every
  pin is reviewed, a distribution built here excepted; every inventory target is a notice its owner
  ships; the decode core's pybind11 licence equals the installed pybind11's
  (`test_the_review_record_is_consistent`). For each reviewed distribution installed here at a
  reviewed identity, every computed inventory item of a native file it would ship is covered and a
  binary whose inventory is not computable has an `inventory_source`
  (`test_every_inventory_item_is_covered`), and every notice-name sweep hit is declared, in `also` or
  in `not_notices` (`test_no_undeclared_notice_is_unaccounted_for`); a reviewed owner not installed
  here is skipped, naming it. A shared library defining hidden `SSL_*` functions and importing
  `initscr` inventories as `c:SSL` and nothing for the import
  (`test_the_inventory_counts_defined_symbols_only`). From a stubbed `readelf` listing
  (`tests/fixtures/readelf_localised_hidden.txt`), on every platform: an ELF symbol written after
  an empty-named `FILE` symbol is hidden and a file-local static, a mapping symbol or a `FILE` or
  `SECTION` symbol is not (`test_elf_symbols_localised_after_an_empty_file_symbol_are_hidden`), a
  `LOCAL` `HIDDEN` one is hidden (`test_elf_symbols_local_with_hidden_visibility_are_hidden`), and
  the listing inventories as `c:SSL` and nothing for the static or the linker-made locals, its
  `.dynsym` alone as not computable (`test_the_elf_inventory_counts_localised_hidden_symbols`);
  `tools/bundle_review.py` prints each owner's
  fingerprint, declared files, uncovered items under `?`, unaccounted sweep hits and a manifest's
  licences; the packaging files carry no plan or finding ids
  (`test_the_packaging_files_carry_no_plan_ids`).
- `test_bundle_notices.py` — what a bundle ships and whose notices go with it (`tools/bundle_notices.py`,
  run through the real spec by `tests/bundle_shapes.py` with stub PyInstaller classes over synthetic
  installed distributions and a synthetic interpreter). Every forwarded entry shape has an owner: a
  `SYMLINK` its target's, read through a chain of links (a framework's `Versions/Current`) or to a
  directory holding a shipped entry, a link cycle a stop; `base_library.zip` the interpreter, another
  generated file a stop
  (`test_every_forwarded_entry_shape_has_an_owner`); a chain of exactly `LINK_HOPS` links resolves
  and one of more stops (`test_a_chain_of_link_hops_links_resolves_and_a_longer_one_stops`); the running interpreter's native files stop the
  build as unreviewed or ship a notice holding each incorporated component's section
  (`test_interpreter_code_is_reviewed_or_stops`); a file outside every root, under an unreviewed
  interpreter or in an unreviewed distribution stops it, in each platform's spelling
  (`test_unowned_or_unreviewed_files_stop`), and one under the operating system's library directories is
  left to the host, also where they lie under the interpreter's root (`test_a_host_library_is_left_to_the_host`), while one under `/usr/local` or
  `/opt` needs an owner, whatever the loader's cache lists
  (`test_a_library_installed_locally_is_not_a_system_library`), and the Linux loader's
  directories are its trusted ones and its cache's outside those two
  (`test_the_host_library_directories_are_the_loaders`); an interpreter with one native file changed, a
  wheel edited after install, rebuilt or with an unhashed RECORD line is not the reviewed one; the
  interpreter fingerprint is equal for one installation at two roots, its Mach-O install name and
  signature rewritten, and for a root reached through a symbolic link
  (`test_a_root_reached_through_a_link_has_the_fingerprint_of_one_reached_directly`,
  `test_the_interpreter_fingerprint_does_not_depend_on_where_it_is_installed`,
  `test_the_running_libpython_reads_the_same_at_two_install_names`); the interpreter's licence is
  found under its standard library or at its root, and a missing one stops the build
  (`test_the_interpreter_licence_is_found_where_the_interpreter_keeps_it`); an interpreter notice
  other than its licence ships from the held notices
  (`test_an_interpreter_notice_other_than_its_licence_ships_from_the_held_notices`); installer-written rows do not
  change a payload fingerprint; every declared notice of the 624-point name grid ships under each
  metadata version and storage (`test_every_declared_notice_ships`); the decode core ships the
  pybind11 licence; the FFmpeg notice follows the collected FFmpeg files in every spelling and no app
  source is read (`test_ffmpeg_notice_follows_the_collected_libraries`,
  `test_the_build_reads_no_app_source`); PyInstaller is always an owner; checkout artefacts are never
  the environment and a root decode core stops the build; a site directory is one the interpreter
  imports from, so a requirement installed only in the base interpreter stops the build
  (`test_a_requirement_installed_only_in_the_base_interpreter_stops`); requirements are read with
  the requirement grammar; Qt keys are the same on every platform, for every file of the installed Qt wheels and the
  named Windows and Linux forms, versioned libraries, tools and top-level files included, and the
  build keys each form as its RECORD writes it also where paths fold case
  (`test_qt_keys_are_the_same_on_every_platform`); each rule of `qt_key` gives its key and a Qt
  wheel's dist-info files ship but its licence files are left out (`test_qt_key_gives_each_rule_its_key`); a left-out module or tool is
  removed in each spelling, the Windows one with paths folding case, and an unclassified Qt file
  stops the build; a faulty review record is
  refused naming the fault; the bundle's app data is exactly what a wheel built at the same
  checkout path carries, plain or holding glob characters
  (`test_the_wheel_and_the_bundle_carry_the_same_data`); an unreadable requirements file or review
  record raises the OS error naming it, each of `fault_fs.READ_FAULTS`
  (`test_an_unreadable_build_input_stops_with_its_os_error`); a dist-info or an interpreter folder
  that cannot be read raises the OS error naming it, a RECORD that is not UTF-8 stops the build
  naming it, and a dist-info without a RECORD is no distribution
  (`test_an_unreadable_environment_input_stops_naming_it`). Each stop rule has a case that
  fails without it: a requirement whose marker holds and which is not installed, a reviewed `also`
  notice not installed (`test_a_reviewed_also_notice_installed_nowhere_stops`), a declared or
  reviewed notice changed since install (`test_a_notice_changed_since_install_stops`), a
  `License-File` entry outside its dist-info
  (`test_a_declared_licence_file_outside_the_dist_info_stops`), a re-pointed link
  in the interpreter (`test_a_re_pointed_link_in_the_interpreter_changes_its_fingerprint`), the
  prefix the interpreter's configuration names read as a spelling of its root
  (`test_the_prefix_the_interpreters_configuration_names_is_a_spelling_of_its_root`), a file the
  base site's RECORDs list left out of the interpreter
  (`test_a_file_the_base_site_records_list_is_not_the_interpreters`); a
  dist-info's own RECORD ships as its distribution's, also where paths fold case
  (`test_a_forwarded_record_belongs_to_its_distribution`), a package file named RECORD is checked
  against its line (`test_a_package_file_named_record_is_checked_against_its_line`),
  the user site is a site directory when enabled
  (`test_the_user_site_is_a_site_directory_when_the_interpreter_enables_it`), and a component
  verdict of `leave_out` ships neither the file nor the component's notice
  (`test_a_component_verdict_of_leave_out_ships_neither_the_file_nor_its_notice`).
- `test_tool_command_lines.py` — the command lines and listings of the small tools: a mistyped
  option is refused, a non-ASCII path is read, a bad tree is an error, and the launchers and the
  bundle spec carry what they promise.
  `changed_tests.py --run` runs pytest with `-n N` / `--workers N` workers, else
  `$SWI3S_TEST_WORKERS` (a whole number, 0 read as 1), else one per CPU, and refuses an option
  count that is not a whole number of at least 1 (`test_run_caps_the_test_processes_at_the_option_else_the_variable_else_one_per_cpu`,
  `test_run_refuses_an_option_worker_count_that_is_not_a_whole_number_of_at_least_one`).
  The gate refuses an unknown option, --guest with --release, --quick with a stage and --on-guest without one before any check runs, and accepts every option it documents; it refuses `--base` without a revision or where the exception-paths check does not run, and gives it to that check (`test_base_goes_with_the_exception_paths_check_and_reaches_it`); the native C++ suite's runner comes from $SWI3S_NATIVE_CPP_SUITE, is run with bash, and its exit status decides the check (1 is FAIL, 2 ERROR), while a variable naming no file has no result (`test_the_native_cpp_suite_runs_the_script_the_variable_names`); diagram_cover refuses any argument, reads the tests skipped with a reason naming the platform scope from the JUnit report, names each arc only those tests reach with the tests reaching it, passes when the platform scope reaches every one, and fails a failed run or a scope that skips nothing (`test_diagram_cover_*`); leak_scan exits 2, naming the revision, for a `<sha>` git cannot resolve or with git missing, and walks the working tree without git (`test_a_revision_git_cannot_resolve_exits_two_with_a_message`, `test_without_git_a_revision_exits_two_and_the_working_tree_is_walked`), leak_scan `--text=` reports a home path in a UTF-8 or UTF-16 file with its line and passes a clean one (`test_a_text_file_holding_a_home_path_is_reported_with_its_line`, `test_a_clean_text_file_passes`), leak_scan finds a leak in a file with a non-ASCII name (git configuration isolated) and fails on a listed file it cannot read and scans a revision from a root below the repository's top level (`test_a_revision_is_scanned_from_a_root_below_the_repositorys_top_level`), and its private-address patterns separate addresses (10/8, 192.168/16, 172.16/12) from section citations, a four-part citation by its section sign; native_coverage reports only this checkout's sources, refuses a bad command line (an empty or dash-led --out value included), names a failed llvm-cov report or show step with its diagnostic (`test_a_failed_llvm_cov_step_is_named_with_its_diagnostic`), names its report by its absolute path where it is on another drive than the checkout (`test_a_report_on_another_drive_than_the_checkout_is_named_by_its_absolute_path`), shows the suite's stderr when the suite cannot start against the instrumented core (`test_a_suite_that_cannot_start_against_the_instrumented_core_shows_its_stderr`) and removes its working directory whether the build fails, passes or the measurement raises, and the gate reports its exit 3 as no result and its exit 0 as a pass with no note, and does not blame a failure on the build alone; changed_tests, on a synthetic checkout, maps a module imported by name to its tests, a changed test file or `tests/` helper to the test files importing it, directly or through another test file (`test_a_changed_test_file_or_helper_maps_to_the_test_files_importing_it`, `test_the_importing_tests_follow_a_chain_and_four_spellings_of_an_import`), and a `tools/` script, data file or `tests/` shell script to the test files naming it, a data file also through the tool naming it (`test_a_changed_tool_script_data_file_or_launcher_maps_to_the_tests_naming_it`), and a fixture, golden or `data/` file to the test files naming it, a `data/` file also through the package module naming it (`test_a_changed_fixture_or_data_file_maps_to_the_tests_naming_it_or_its_reader`), refuses a bad command line, and an unresolvable --base is an error; a suite run in which no test ran (every file had none in scope, or there was no file) is a failure, while a file with none beside files that ran is not (`test_a_suite_run_in_which_no_test_ran_is_a_failure`); a test file past its time limit is a named failure, a check whose process outlives `_STAGE_TIMEOUT` is a named failure and the gate goes on (`test_a_check_whose_process_outlives_the_stage_limit_is_a_named_failure`), the single-process run is the `gui` scope in one process under its own cap, every other check keeping `_STAGE_TIMEOUT` (`test_the_single_process_run_is_the_gui_scope_under_its_own_cap`), and a single-process run past that cap is a named failure (`test_a_single_process_run_past_its_own_cap_is_a_named_failure`), and the ending of a timed-out or interrupted child with every process it started is `tests/test_proctree.py`'s; a captured child's output is decoded as UTF-8 by name, not by the locale, with an undecodable byte replaced (`test_a_childs_output_is_decoded_as_utf8_and_a_bad_byte_is_replaced`), while the names a git listing gives are read, whatever their bytes, back to those bytes, by changed_tests' two listings and package_smoke's alike: on POSIX as the file system reads a name, on Windows a byte that is not UTF-8 kept as a surrogate escape, so such a name names no file there (`tests/test_listed_names.py`, on every platform: `test_every_listed_name_is_read_back_to_its_bytes`, over every pair of nine byte pieces and 20 generated listings, `test_a_childs_listed_names_are_read_back_to_their_bytes`, `test_each_listing_reader_reads_a_name_back_to_its_bytes`); package_smoke and mypy_gate run their Python children with PYTHONUTF8=1, the encoding their output is read in (`test_the_smoke_tool_makes_its_children_write_utf8`, `test_mypy_runs_with_a_utf8_environment`); the durations record is kept per scope (`<platform>.txt`, `<platform>-guest.txt`) and a line that does not parse is skipped (a file whose bad line is skipped ranks by its size); screenshots, test_report, package_smoke and mypy_gate refuse an unknown option or an option without a value (an empty one included) on stderr before doing any work, test_report refuses a missing --data file, and a --data file that is not a coverage database or holds no per-test branch data, and closes its database when a query fails, a screenshot that cannot be written is a finding, and the contact sheet orders by file name; name_review, on an empty baseline so it runs in a plain copy, refuses a missing, empty or unlistable tree; the bundle spec names no placeholder identifier; pybind11 has one bound; run.ps1 stops on a failed install step, setup_dev.ps1 stops when the virtual environment is not created (`test_setup_dev_ps1_stops_when_the_virtual_environment_is_not_created`), and run.ps1 opens no window for the spellings run.sh treats as headless; the setup scripts name the commit gate; data/registers.json flags excess-1 only on a split field's least significant part (`test_a_split_register_field_is_excess_one_on_its_least_significant_part_only`). convert_174 names a legacy CSV it cannot convert on stderr, converts the rest of a directory and exits 1 (`test_a_legacy_csv_that_cannot_be_converted_is_named_and_the_rest_are_converted`). Any other changed file (example data, package data, workflow and top-level files, docs) maps to the test files naming its file name or path, and a path no test names is listed as not mapped (`test_any_other_changed_file_outside_docs_maps_to_the_tests_naming_it`). `--run` leaves out the perf scope, and a pick of only perf files runs nothing and exits 3, no result (`test_a_run_whose_picked_files_are_all_perf_exits_three_and_says_nothing_ran`); `changed_files` reads a path with non-ASCII characters unquoted (`test_changed_files_reads_a_path_with_non_ascii_characters_unquoted`), decodes git's output as UTF-8 whatever the locale (`test_changed_files_decodes_git_output_as_utf8_whatever_the_locale`), and no tool captures a child's output with `text=True` (`test_no_tool_decodes_a_child_process_with_the_locales_code_page`), and `changed_tests` reads each test file once however many paths changed (`test_changed_tests_reads_the_test_files_once_however_many_paths_changed`). The legacy converter names a file it cannot convert once and reports each failure as an error line, converting the rest (`test_a_legacy_csv_that_cannot_be_converted_is_named_and_the_rest_are_converted`, `test_the_converter_names_a_file_once_and_reports_each_failure_as_an_error_line`), and reports a file that is not UTF-8 as a warning line naming the encoding it was read in (the same test); it warns about a file with no field and reads an upper-case `.CSV` extension (`test_the_converter_warns_about_a_file_with_no_field_and_reads_an_upper_case_extension`). A failed native build prints the end of its output (`test_a_failed_native_build_prints_the_end_of_its_output`). The kill tests assert that the processes are gone, not how long it took.
- `test_ui_pane_robustness.py` — small pane behaviours: tolerant view-state restores, the Filter
  & Gain opening gain, the Statistics refill, TSV copy of a ragged selection, the CDS running
  disparity of a window, line-style preferences, the register-map import report, the register-
  history summary, the notification list, the timeline axis colour and the exit sweep's threads (the subprocess test is marked `platform`).
  View-state restores report one note per pane (a Commands sort replaced by capture order has its own) and never raise on Infinity, huge integers or wrong types (audio, capture, samples, registers incl. open blocks and widths, statistics, timing pane); whole_number / bounded_number / valid_width; Commands column-width reporting; command-table helpers (device list, payload, implicit AND before '('); the Decimal value box parses ASCII whole numbers and marks itself without filters() changing it; the Open Capture dialog shows a file name as text. A Commands sort order that is not the whole number 0 or 1 (Infinity, 1.5, '1', True) is reported and the rows go back to capture order. A saved Commands filter reads on/off entries only as true or false and its text only as text, and reports anything else. The register-map JSON summary counts fields (example_amp.json). The authoring entries accept a dot and refuse a comma decimal mark and a group separator under a German default locale. A Registers column the user widened keeps its width through rebuilds. The light-palette axis test reads the pen each ruler label is drawn with (dark against the light plot) and restores the palette it started with.
  A Commands header with non-text hidden or columns entries gives one note naming the field, and the text entries of a partly bad hidden list are applied. The register-history summary escapes '&' as well as '<' and '>'. The Notifications 'No issues detected' line takes each theme's green. The Compare tooltip names the bus only for a value the bus wrote or read back; a register the bus never wrote is described as never written, with its reset value. Timeline ruler: the step is the next 1/2/5×10ⁿ; a label takes the capture's s/ms/µs/ns unit (exactly 1 s, 1 ms or 1 µs long reads in that unit) and decimals from the step, at most 6; an off-view pixel is clamped to just past the widget; the view keeps its 16-sample minimum at either end of the capture; a domain is at least one sample wide; a bookmark line is grabbed up to its pixel tolerance. A whole-valued fraction (120.0, 1.0) reads as a Registers column width and device. A missing or malformed saved Registers filter leaves the pane's filter. The parentless widgets each test builds are deleted after it. Every authoring row's range fits the data/registers.json field it sets, Spacing 0..15 and Skipping Denominator 1..4095 (`test_every_authoring_range_fits_the_register_field_it_sets`). The Flow dialog marks a bad entry in the theme's error colour (`test_the_flow_dialogs_bad_entry_is_marked_in_the_themes_error_colour`). Force value refuses what is not a byte 0..0xFF with a message and asks again, and a cancel after a refusal emits nothing (`test_force_value_refuses_what_is_not_a_byte_and_asks_again`, `test_force_value_cancelled_after_a_refusal_emits_nothing`). Every Registers Addr cell tips its full address (`test_every_registers_address_cell_tips_its_full_address`). The Compare tooltip says 'the bus read back' for a read-back register. A Commands 'hidden' that is not a list leaves the columns as they are (`test_a_commands_hidden_entry_that_is_not_a_list_leaves_the_columns_as_they_are`). A Samples value or op that is not text is reported and the pane keeps its own, while one that reads is applied in one pass (`test_a_samples_value_or_op_that_is_not_text_is_reported_and_the_pane_keeps_its_own`, `test_a_samples_value_and_op_that_read_are_applied_in_one_pass`). A Commands filter kinds/devices/groups entry that is not a list is empty and reported (`test_a_commands_filter_set_that_is_not_a_list_is_empty_and_reported`). Statistics folds keep their text entries and report the rest (`test_statistics_folds_keep_their_text_entries_and_report_the_rest`). A Commands header note says which entries were left as the pane has them and which were applied where they read (`test_a_commands_header_note_says_which_entries_were_left_and_which_applied`). A Samples entry with bad ports or channels still applies its op and value (`test_a_samples_entry_with_bad_ports_still_applies_its_op_and_value`). A saved Timing region the pane lacks is named in the note, and one it has is applied (`test_a_saved_timing_region_the_pane_lacks_is_named_in_the_note`). Force value reads decimal with leading zeros ('08', '010') and 0x/0o/0b prefixes, and refuses '_' and non-ASCII digits (`test_a_register_byte_reads_decimal_with_leading_zeros_and_prefixed_bases`), and survives a tree rebuild while its prompt is open (`test_force_value_survives_a_rebuild_while_its_prompt_is_open`). The Commands device and commit-group filters pass a command matching any one selected (`test_the_device_and_group_filters_pass_a_command_matching_any_one_selected`). The timeline's view slice takes both 5 % margin edges and nothing past them (`test_the_view_slice_takes_both_margin_edges_and_nothing_past_them`); ruler labels read ms at 5 ms and 10 ms and µs under 1 ms. The neutral-first CDS window checks both rows. A refused Force value says what reads and names the 0x, 0o and 0b prefixes (`test_a_refused_force_value_says_what_reads_and_names_the_prefix`). An imported config value without a Compare overlay tips no expected config (`test_an_imported_config_value_without_a_compare_overlay_tips_no_expected_config`). The constructor patching here uses a private MonkeyPatch. Earlier symbols prepended to the CDS table leave its highlight and current cell on the symbol they were on (`test_prepending_symbols_keeps_the_selection_on_its_symbol`). A theme switch recolours the Statistics pass and fail values in place (`test_a_theme_switch_recolours_the_statistics_pass_and_fail_rows`). A Commands filter's device and group lists keep only the numbers in range (0..11, 0..3) and name the key when one is left out (`test_a_commands_filter_number_outside_its_range_is_left_out_and_reported`).
- `test_native_fcp_start_column.py` — a config-CSV decode of the flow-control demo started at
  each column of a row places every DRQ at the same distance from the samples it gates as
  the wire decode does (the Flow Control Port shares the data port's Column-0 phase). A commit (SSCR or DSCR) that changes only FCP_HorizontalStart, FCP_Offset and FCP_BitWidth (0..3, a wide sink DRQ sampled on its last UI), with TX_PRESENT following the DRQ history from the port's enable across the commit, moves the DRQ the decoder reads: every handshake check passes, the audio is the sine, and the DRQ-to-sample distance moves by the placement change (`test_a_committed_fcp_placement_moves_the_drq_read`, on `make_fcp_move_levels` and its `fcp_bit_width`). Interval T's TX_PRESENT is checked against DRQ T−d for d = 1, 2, with the DRQ before or after the data window (`test_the_drq_history_reaches_back_d_intervals`). With every second interval skipped (`make_fcp_move_levels`' `skipping_numerator` and `skipping_denominator`), a DRQ committed to the interval's last UI is sent and read in the transported intervals only, and every handshake check passes (`test_a_drq_in_the_last_ui_of_an_interval_follows_that_intervals_skip`); a skipping ratio outside the fixture's range raises (`test_a_skipping_ratio_outside_the_fixtures_range_raises`). On a scrambled flow-controlled port TX_PRESENT passes through the channel's descrambler (`test_a_scrambled_port_descrambles_its_tx_present`). A DRQ whose fcp_bit_width + 1 UIs reach Columns 2..14 of Rows 2..4 is rejected (`test_a_drq_reaching_into_the_data_window_raises`); a count too small for the setup (65 with the default arguments, 64 with a commit_row_offset of 6 or more, 75 with reenable or columns_after 32) reports the count passed (`test_a_count_too_small_for_the_setup_reports_the_count_passed`).
- `test_native_fcp_drq_history.py` — a flow-controlled port's DRQ history runs from the port's
  enable ({ASW5204}, Table 160), on `make_fcp_move_levels`, whose d DRQs before the
  commit are 0 at its default length (read off the wire as the test premise). An SSCR or a DSCR
  that moves the FCP while the port stays enabled carries the history: the first d intervals after
  it carry TX_PRESENT 0, the decoder passes every handshake check and the audio is the sine, for d
  = 1, 2 and the DRQ before or after the data window
  (`test_a_config_changing_commit_carries_the_drq_history`; a decoder that cleared the history at
  the SSCR fails every SSCR case). With `reenable` a commit disables the port and the next enables
  it again: its first d intervals carry TX_PRESENT 1, every handshake check passes, and the audio
  before and after starts from the sine's first sample
  (`test_re_enabling_the_port_restarts_the_drq_history`). An SSCR or DSCR that also commits 32 columns rebuilds the port and carries the history (TX_PRESENT 0 for the first d intervals, every check passing, the audio the sine) (`test_a_commit_that_changes_the_column_count_carries_the_drq_history`). An SSCR landing 1, 8 or 15 rows into the interval (`commit_row_offset`) is an unexpected SSP, flagged on the SSCR with the mid-interval message, and restarts the history: TX_PRESENT 1 for the first d intervals, every check passing (`test_an_sscr_part_way_through_an_interval_is_an_unexpected_ssp_and_restarts_the_drq_history`). With FlowMode overridden to TX_CONTROLLED in the 16-column region, the commit to 32 columns gives the port its DRQ and the decoder fails exactly the first d checks against the carried wire values (`test_a_port_whose_flow_mode_gains_the_drq_at_a_commit_restarts_its_history`). A commit_row_offset outside 0..15 or with dscr/reenable, and a columns_after other than 16 or 32 or with reenable, raise ValueError (`test_a_commit_row_offset_or_column_count_outside_the_fixtures_range_raises`).
- `test_native_fcp_guard_tail.py` — the guard and tail of a source DRQ (the FCP of a sink
  data port), on `make_fcp_guard_tail_levels`. An SSCR or DSCR commits FCP_TailWidth (each of 0..3), FCP_GuardEnable and FCP_GuardPolarity with or without a new FCP placement, on an RX_CONTROLLED and an ASYNC port: the decoder's grid places the DRQ cells, then one guard cell only when FCP_GuardEnable is set, Guard1 or Guard0 as FCP_GuardPolarity selects, then FCP_TailWidth Tail cells, all at the committed placement, every handshake check passes and the audio is the sine; the capture drives each guard UI to its polarity (`test_the_guard_and_tail_follow_the_committed_fields`). With the fixture's first config's guard enabled (`first_guard_enable`, `first_guard_polarity`), a commit that changes FCP_GuardPolarity alone turns the guard cell from Guard0 to Guard1 or back and the guard UI's wire level with it, by SSCR and by DSCR, every handshake check passing and the audio the sine (`test_a_polarity_only_commit_with_the_guard_on_flips_the_guard`); the two arguments default to the guard-off fixture. The commit that changes none of FCP_TailWidth, FCP_GuardEnable and FCP_GuardPolarity at the unmoved placement is included: the fixture's TX_PRESENT follows the DRQ history from the port's enable across every commit, as the decode reads it. A width outside 0..3, or a cell outside the fixture's columns or on the data window, raises ValueError, each case at a length that builds and with its own message, 'fcp_bit_width and fcp_tail_width must be 0..3' or 'must lie in Columns 1..15 and Rows 0..15' (`test_a_field_or_cell_outside_the_fixtures_range_raises`). A count too small for the setup (the minimum is 86) reports the count passed (`test_a_count_too_small_for_the_setup_reports_the_count_passed`). The out-of-range cases include an fcp_h_start at or near the largest int.
- `test_build_id.py` — the version shown: the release number, plus the commits since its tag and
  the commit in a development checkout (`3.2.0+12 (abc1234)`, `, modified` with local changes);
  the release number alone at a tag with no tracked file modified, without a checkout, without git or
  without the release tag in the checkout, and when git's
  output is not valid UTF-8. `display_version()` against a real repository: bare at the tag,
  `+1 (<sha>)` after a commit, `, modified` with a changed tracked file. The window title is the
  shown version and About's text carries it (offscreen Qt, `gui`); the Timing results export
  is checked by source only (its call to `display_version()`).
- `test_release_gate.py` also pins that the gate and the mypy ratchet run the ruff and mypy installed beside their own interpreter, and use one on PATH only when the interpreter has none (`test_the_gate_runs_the_interpreters_own_linter_and_type_checker`).
- `test_release_gate.py` also pins that the job time limit is read from every .yml and .yaml workflow this tree owns and from none of the upstream-owned ones (`test_a_workflow_the_upstream_project_owns_is_not_held_to_the_time_limit`).
- `test_release_gate.py` also pins that the ABI check compares against the last release tag reachable from HEAD, a pre-release tag (`-rc1`) never being one (`test_the_abi_check_reads_the_native_sources_since_the_last_reachable_release`).
- `test_tool_command_lines.py` also pins that `leak_scan`, `publish_tree` and `name_review` refuse a value option given more than once, exit 2 (`test_leak_scan_refuses_a_value_option_given_more_than_once`, `test_publish_tree_refuses_a_value_option_given_more_than_once`, `test_name_review_refuses_a_value_option_given_more_than_once`).
- `test_tool_command_lines.py` also pins that `changed_tests` lists a renamed file under its old path and its new one, staged or committed (`test_a_renamed_file_is_listed_under_its_old_path_and_its_new_one`).
- `test_test_strategy.py` also pins that a change under `native/` maps to every test reaching `swi3s_studio.api` or `swi3s_studio.session`, one that decodes without naming the core included (`test_a_native_change_maps_to_every_test_reaching_the_api_or_the_session`).
- `test_release_gate.py` — the gate is one definition, CI and the gate stay in step, the
  wrappers (`gate.sh`, `gate.ps1`, `run_all.sh`) hold no logic, `--only` is never read as
  the gate, the release docs describe reality, and pyproject.toml is configuration
  setuptools accepts, listing every package and every asset a wheel must carry (each non-Python
  file of the package and each file of a data folder is in setuptools' own expansion of
  `[tool.setuptools]`, and a file planted in a subfolder, as a dotfile, outside the globs or in a
  data folder without being named is reported exactly when setuptools leaves it out:
  `test_the_package_data_check_agrees_with_setuptools`), the CI lint
  job pins the baseline's mypy and compares, the mypy ratchet reads no site-packages, the
  publish leak check fails without site patterns or when the scan read fewer files than the
  tree holds, the gate reports an empty pattern file as NOT RUN, a mypy run stopped by a
  blocking error is refused, publish check 6 compiles the core from the assembled tree's own
  sources, with no $SWI3S_NATIVE_OUT or $SWI3S_NATIVE_FLAGS from the caller, every job of every workflow in .github/workflows sets its own timeout-minutes (`test_every_workflow_job_has_a_time_limit`), the platform job's at least 300 (`test_the_platform_job_has_time_for_the_slowest_configuration`), the core job's at least 350 (`test_the_core_job_has_time_for_the_whole_suite_under_coverage`), ci.yml's comments state no measured run time (`test_the_workflow_comments_state_no_measured_run_time`), docs/DEVELOPMENT.md marks the tests that read the release tags as the gate's alone, while ci.yml's checkout is shallow (`test_development_md_says_the_tag_reading_tests_run_only_in_the_gate`), the ci.yml core job runs the whole suite but perf, unnarrowed, on ubuntu 3.14 with coverage's sys.monitoring core and every other configuration runs the guest gate's platform scope, each configuration once (`test_ci_runs_every_test_once_and_the_platform_scope_on_every_other_configuration`), the core job's matrix is shards 1 to N, each running under coverage the files `tools/ci_shard.py` gives it and keeping its data under its shard's name, and the coverage job, after it, combines every shard's data and applies the 82 % floor (`test_the_core_job_runs_every_test_file_once_across_its_shards_and_combines_their_coverage`), CI runs on a push to main or a release branch, on every pull request and by hand, the mypy ratchet compares each platform with its own baseline counts (a rise on
  a platform below another platform's count fails), `--update` records per-platform counts
  and the checked-in baseline holds them for every platform, publish check 5 runs this
  checkout's leak scan on the assembled tree, a symlink to a directory is counted by check 5
  and resolved by check 2, publish_tree's usage says a tree with no sha is built from HEAD
  and uncommitted tracked changes are reported, and the gate's native probe asserts which
  swi3score it imported; every released version kept its notes: v3.0.17.md in every tree (`test_the_first_v3_release_kept_its_notes`), and, in a checkout, the notes of every v3 tag from 3.0.17 on that is in HEAD's history and whose own tree carries them, a git that fails raising (`test_every_released_version_kept_its_notes`); a tag on a side branch or on a commit without its notes adds none (`test_only_a_released_tag_in_the_checkouts_history_needs_its_notes`); the aggregation test requires every release-stage check to run exactly once. The gate builds the core without the caller's build overrides (`test_the_gate_builds_the_core_without_the_callers_build_overrides`); check 6 names the failing tests and bounds the suite (`test_check_6_names_the_failing_tests_and_bounds_the_suite`). A timed-out assembled-tree suite takes its process group with it (`test_check_6_timeout_kills_the_processes_the_suite_started`). `tools/build_overrides.py` names every variable `native/build_local.sh` reads that changes the binary, and `gate.py` and `publish_tree.py` remove them (`test_the_build_overrides_name_every_variable_build_local_reads`). The type ratchet asks mypy for plain output with FORCE_COLOR removed from its environment, so a coloured pipe still parses (`test_the_ratchet_reads_plain_output_and_refuses_output_it_cannot_read`). The gate and the tools (publish_tree, leak_scan, name_review) print a character their console cannot encode (a cp1252 log, '▸') as '?' and carry on (`test_a_character_the_console_cannot_encode_is_printed_not_raised`, `test_the_scanners_report_a_line_the_console_cannot_encode`). Each test file the suite check runs gets its own `--basetemp` under one per-run directory that is removed at the end (`test_each_suite_process_has_its_own_pytest_basetemp_removed_at_the_end`). The ABI rule — bump score_abi whenever a core built before a change would read, accept or decode differently, once per release — is enforced by a conservative proxy: when the native sources (the .cpp, .h and .hpp under native/swi3score and native/CMakeLists.txt, build_local.sh and pyproject.toml; not README or other docs) changed since the last release tag reachable from HEAD (`git describe --tags --abbrev=0 --match 'v*'`, so a release commit is checked against the previous release), `_REQUIRED_SCORE_ABI` is higher than that tag's and never lower (`test_a_native_change_since_the_release_moves_the_abi_past_it`, skipped without git or a reachable tag). The verdict it applies holds for every (changed, then, now) case (`test_the_abi_verdict_requires_a_higher_number_after_a_native_change`); on a scratch repository a README edit is not a change, a header or CMakeLists edit is, and a tag off HEAD's history is not the last release (`test_the_abi_check_reads_the_native_sources_since_the_last_reachable_release`). A `.cpp` directly under native/swi3score counts as well as one in a subdirectory (`test_the_abi_check_counts_a_source_at_every_depth_under_the_core`).
- `test_collection.py` — every test file collects at least one test, and the suite check
  visits every file pytest collects.
- `test_checkout_rule.py` — a tree is a git checkout when `git rev-parse --show-toplevel`
  names it: a repository is, an exported tree, a folder inside another repository, a dangling
  worktree link and an empty `.git` folder are not (`test_in_checkout_is_git_naming_the_tree`).
  Two quick scans of tests/, within the limits their docstring declares: a function whose own
  code runs git in this tree skips by that rule, itself or through every function that reaches
  it (`test_a_test_that_runs_git_in_this_tree_skips_by_the_rule`, the forms it reads listed in
  `test_the_rule_reads_the_listed_forms`), and no module but conftest reads this tree's `.git`
  or git's exit 128 in the forms the scan reads
  (`test_no_module_but_conftest_decides_whether_this_is_a_checkout`). The authority is the
  guest gate's run of the tree exported without git.
- `test_platform_names.py` — every module of `tests/` and `tools/` collects on Windows. The
  authority is the import on the platform itself: `test_every_module_imports_on_this_system`
  (marked `platform`, so the guest gate runs it on Windows and Linux) imports every module of
  `tests/` and `tools/` there and fails on any import error, beside the guest gate's suite
  check, which runs every test file and fails a file pytest cannot collect. The quick check,
  on any system, imports each module as Windows would (`tests/simulated_windows.py`: `sys`,
  `os`, `signal`, `time`, `select`, `socket`, `errno`, `subprocess` and `mmap` with Windows'
  names from `tests/windows_names.json`, the platform tests reading Windows, and the
  standard-library modules Windows lacks refused) and finds no error
  (`test_every_module_imports_as_windows_would`); the names file is Windows'
  (`test_the_names_are_windows`); and the listed forms of reading a name on import and of a
  guard import as they do on Windows (`test_a_form_imports_as_it_does_on_windows`). The simulation reads its files on standard
  input, so a list of 8 MB, past a command line's limit on each platform, reaches it whole
  (`test_a_list_past_a_command_lines_limit_reaches_the_simulation_whole`), and it refuses a
  file on its command line (`test_the_simulation_refuses_a_file_on_its_command_line`). The forms
  the simulation does not see and the guards it misreads are its docstring's.
- `test_ci_shard.py` — `tools/ci_shard.py`, the split of the suite's test files into CI's core-job shards (core, no widgets): the shards of a count hold every test file the gate runs, each once and in shards whose sizes differ by at most one (`test_the_shards_hold_every_test_file_of_the_suite_once`); the split depends only on the file names (`test_the_split_depends_only_on_the_file_names`); the tool prints its shard one file a line, and a command line it cannot read exits 2 with its usage.
- `test_changed_tests_graph.py` — the dev loop's selection (§1.1): each generated import spelling in each context a test file holds one in, over a module in a sub-package and a top-level helper (`tests/import_spellings.py`); 200 generated checkouts whose dependencies are written as source text, an imported path builder and a local function or method sharing another file's builder name among them, compared by equality with brute-force reachability (`tests/dep_graphs.py`); and, on this checkout, test-to-test reach, the package's `__main__`, named and listed files, data files, the conftest rules, every tool and the native core.
- `test_arg_lists.py` — a child takes a list of any length: `tools/proctree.arg_file` hands pytest 8 MB of arguments whole through `@path` (`test_pytest_reads_a_list_past_every_command_lines_limit_whole`) and refuses an argument holding a line break; changed_tests, exception_paths and diagram_cover pass their tests, and native_coverage its process profiles, in that file, each command line far under Windows' 32,767 characters (`test_a_tool_passes_its_list_in_a_file`); llvm-profdata, or a stand-in reading its rules where it is absent, reads every profile native_coverage lists, each as `1,<path>`, from a directory whose path holds a comma or starts with `#` (`test_llvm_profdata_reads_every_profile_native_coverage_lists`); pyproject's pytest `minversion` is requirements-dev's pytest floor (`test_pytest_refuses_a_version_that_cannot_read_a_list_file`).
- `test_proctree.py` — `tools/proctree.py` and its adopters: interrupted tools leave no descendant over the tool, signal and descendant-shape dimensions (`tests/proc_shapes.py`), a leaf under a living intermediate, the child's group signalled only while its pid is held, a child another thread's ending reaped read as exited by the run waiting for it, a timeout ends an orphan and a process started during the grace, a concurrent run keeps its own processes and exit status, an interrupt while a child starts or during the ending, each interrupt with SIGINT inherited as Python sets it or ignored, as a background job starts it (the `inherited_sigint` dimension; the autouse `sigint_raises` gives every test and every tool it starts SIGINT at its default), nested tokens, the stated limit, and the one rule for starting children. The process cases skip on Windows, which has no POSIX signals, process groups or sessions; the one rule runs on every platform.
- `test_listed_names.py` — the names tools read from a git listing through `proctree.Run.names()`, on every platform: every pair of nine byte pieces and generated listings read back to their bytes, from a real child and through each reader.
- `test_outcome.py` — `tools/outcome.py` and its adopters: every commit-gate check × ten exception types, every `--only` selection of one or two checks × every outcome, every real check × every child exit (its fake core where the gate takes the build to be on each platform, `test_the_fake_core_is_where_the_gate_takes_the_build_to_be`; the native C++ suite's on the branch that runs it, Windows running none and giving no result, `test_the_native_cpp_suite_is_no_result_on_windows`), the real check failures, mypy_gate's damaged baseline, and changed_tests' unreadable sources and exit statuses.
- `test_tool_failure_paths.py` — the tools' failure paths, each injected at the call that meets it: mypy missing, or an error outside the package, exits 2 (`test_mypy_that_is_missing_or_fails_outside_the_package_exits_two`); package_smoke names a lookup probe that wrote no JSON (`test_package_smoke_names_a_lookup_probe_that_wrote_no_json`); the test report stops when the suite fails (`test_the_test_report_stops_when_the_suite_fails`); a process psutil cannot read is not alive, and a held child it cannot read has exited (`test_a_process_psutil_cannot_read_is_not_alive_and_a_held_child_has_exited`).
- `test_exception_paths.py` — `tools/exception_paths.py` on generated diffs: a module of every function shape (a function, a method, a nested function and the one around it, a decorated function, one deleted) committed, one edit made and the change read by `change_targets`; the targets are the edited function's own handlers and raises, a nested function's belonging to it alone, an unchanged function's ignored and a deleted one's none, each hit or not (`test_the_targets_of_a_changed_function_and_those_not_executed`); a deleted line touches the innermost function that held it in the base and still exists: a trailing block after a blank or a comment, a decorator at the top level or of a method, one of two decorators, a nested def, a middle line, a line of the next function, and not a blank between functions or a whole deleted function (`test_a_deleted_line_touches_the_function_that_held_it`); two functions sharing a dotted name, a property's getter and setter or a def in each branch, are two: an edit touches its own and deleting one touches neither (`test_functions_sharing_a_dotted_name_are_two_functions`); a content line that starts as a header once the diff marks it (`++ `, `-- `, `+++`, `---`) is content, and the hunks after it stay with their file (`test_a_content_line_that_looks_like_a_header_is_content`); no git configuration (`diff.noprefix`, `diff.mnemonicPrefix`, `diff.srcPrefix`/`dstPrefix`, `diff.relative`, `diff.interHunkContext`, colour, `core.quotePath`, `diff.external`, a textconv driver) changes the targets (`test_no_git_configuration_changes_the_targets`); a header's name is read back from git's C-quoting (tab, newline, quote, backslash, octal-escaped and raw non-ASCII) and from the TAB git ends a name holding a space with (`test_a_header_name_is_read_back_from_gits_quoting_and_its_tab`, `test_a_changed_file_whose_name_holds_a_space_is_read`), and a file the diff names that is not in the checkout is an error (`test_a_file_the_diff_names_that_is_not_in_the_checkout_is_an_error`); a new file's every function is touched (`test_a_new_file_touches_every_function`); a handler whose first statement, or a raise, comes after other code on its line (`except E: pass`, `if c: raise E`, `else:`, `try:`, `with`, `while`, `for`, a `;`) is a finding whether its line ran or not, and one on its own line, a multi-line test or raise included, is judged by its line (`test_a_target_sharing_its_line_is_a_finding_whatever_coverage_says`); a handler is probed at the first statement of its body coverage counts, past a `global`, `nonlocal`, a lone `...` or a statement under `# pragma: no cover` (`test_a_handler_is_probed_at_its_first_statement_coverage_counts`); a target coverage cannot see is excluded and no finding whether its line ran or not (`test_a_target_coverage_cannot_see_is_excluded_and_no_finding`), the `# pragma: no cover` raises of `vcd.py` and `regmap_import.py` among them (`test_the_raises_under_no_cover_are_excluded_so_an_edit_of_their_function_passes`), and on a checkout an excluded target is reported and a scope of excluded targets alone is no result (`test_an_excluded_target_is_reported_and_no_finding`); the package and tools/ hold no such form (`test_no_handler_or_raise_shares_its_line`); a line is the line Python numbers, split at LF, CRLF and CR only, so a form feed, vertical tab, U+001C to U+001E, NEL or U+2028/U+2029 earlier in the file moves no target (`test_a_line_is_the_line_python_numbers`); on a checkout, a raise no test reaches is a finding, one reached in a child process counts, the tests see `NESTED`, a failing test is noted and its coverage counts, and a file pytest cannot collect is no result (`test_the_check_runs_the_selected_tests_under_coverage`); started with `NESTED` set it has no result (`test_a_check_started_inside_another_checks_test_run_has_no_result`); a bad command line exits 2 (`test_a_bad_command_line_exits_two`), as does a `--base` git cannot resolve, naming it (`test_a_base_git_cannot_resolve_exits_two_naming_it`). With no `--base` the base is the newest release tag not on HEAD, a pre-release tag no release, and an empty scope is no result whatever the branch state: no tag, `--base HEAD`, a tag on HEAD alone, no Python change, or no handler or raise in the changed functions (`test_the_scope_is_the_change_since_the_previous_release_and_empty_is_no_result`), and in the tool's own process (`test_no_release_tag_is_no_result_in_process`). A diff header without the `b/` prefix, or a hunk git does not write, raises naming it (`test_a_diff_the_tool_did_not_ask_git_for_is_refused`). No test constructs a `coverage.Coverage` in its own process, which would lose the measurement of the process it runs in (`test_no_test_starts_coverage_in_its_own_process`, its reader tested by `test_the_coverage_check_finds_a_constructor_and_not_a_string`).
- `test_gui_mark_guard.py` — the gui-mark guard of §1.1, each test a child pytest under
  tests/conftest.py over generated test files: 11 ways of building a widget × function, method,
  async and `unittest.TestCase` test × 7 spellings of the mark, where the unmarked test fails
  and every marked one passes; a fixture of each scope returning a widget, a tuple holding one
  or an object holding one flags every unmarked user, named as an argument or requested with
  `getfixturevalue`, a marked test first or not; a temporary widget is seen, in the
  test that makes the QApplication too; a test building nothing, a QCoreApplication test and a
  test making only the QApplication pass. A junit `file` names its module with either
  separator (`test_a_junit_file_names_its_module_with_either_separator`).
- `test_test_strategy.py` — the tooling of §1.1: the guest scope runs `gui` and `platform` tests and the `core` smoke files, with the
  spread files first; `-m smoke` collects the whole of a `CORE_SMOKE` file and nothing of
  another; `tools/changed_tests.py` maps a change to the test files it touches;
  `tools/test_report.py` reads per-test lines from a coverage data file; and
  `tools/native_coverage.py` reports it cannot run where clang's tools are missing. The gate matrix script, sourced,
  offers its `verdict()` and runs nothing: a PASS summary, the failing checks of a Windows log
  (NULs, CRs, blank lines between items) and exits 124 and 125 each give their cell
  (`test_the_matrix_verdict_*`), and skip on Windows, where `bash` may be the WSL launcher (`test_the_matrix_verdict_tests_skip_on_windows`); on SIGTERM the matrix stops its lanes and the gates they
  started, then drops its `.running` marker
  (`test_the_matrix_stops_its_lanes_and_their_gates_on_sigterm_before_dropping_the_marker`); and each
  Mac gate starts with SIGINT and SIGQUIT at their default dispositions, whether the matrix was started
  with them at their defaults or ignored
  (`test_the_matrix_runs_each_mac_gate_with_sigint_and_sigquit_at_their_defaults`).
- `test_docs_claims.py` — statements in the docs that the code decides, each checked against the code it describes. The tag requirement (the release gate on each guest; the full Python matrix nightly) reads the same in DEVELOPMENT.md and TESTING.md.
- `test_testing_doc.py` — §3.2 opens an entry with every suite's name, and TESTING.md and
  DEVELOPMENT.md name no suite that is gone, whether cited bare, with `.py`, with a
  `tests/` path or with `::function`.
- `test_leak_scan.py` also pins that a UTF-8 byte-order mark opening the site-pattern file leaves its first line a comment, a `published-only:` line or a pattern (`test_a_byte_order_mark_in_the_pattern_file_does_not_disable_its_first_line`).
- `test_leak_scan.py` also pins that a site pattern is a hit in the scanner's own files, which are exempt from the structural patterns only (`test_a_site_pattern_reaches_the_scanners_own_files`), and that a `published-only:` pattern matches the content and the name of a published file and none in the internal tier, where every other pattern still applies (`test_a_published_only_pattern_holds_in_published_paths_and_not_in_the_internal_tier`).
- `test_leak_scan.py` also pins the scanned tree's own path in every spelling, each built from the root's own separators and, for a Windows root, from `/` too (`_own_path_spellings`: as written, quoted, a file URL, separators escaped, doubled and %-encoded, a `.` segment after the anchor and inside the path, ending at a separator, a quote, whitespace or the end of the text), with a sibling whose name only begins with the tree's name as a control: this platform's tree through the whole scan (`test_the_scanned_trees_own_path_in_every_spelling`), and a POSIX and a Windows root under a home folder on every platform, judged by the own-path reason alone (`test_a_trees_own_path_of_either_flavour_in_every_spelling`).
- `test_leak_scan.py` also pins that each private key header a file name can hold on every platform is found in a file name: a name has `/` as `-` and no trailing dot or space, and a header holding a character Windows forbids in a name (`<>:"/\|?*`, the PuTTY headers' `:`) is pinned in a file's content only (`test_every_private_key_header_is_found_in_a_file_name`, `test_a_file_name_windows_cannot_hold_is_not_written`).
- `test_scan_readings.py` — the scanners read every byte form a tracked file can hold text in (`tests/escape_forms.py`'s `encodings`: UTF-8, UTF-16 and UTF-32 with and without a byte-order mark, UTF-16 strings in a binary at an even and an odd offset, gzip, zip, and non-Latin UTF-32): every leak kind through the tree scan and `--text=`, a name through the name review, a reference into the internal tier through check 2 and the tier test's reader. The working-tree scan reads what a commit records (twelve index states: staged then fixed or deleted, partial staging, assume-unchanged, skip-worktree, sparse checkout, a retargeted symlink, a clean filter, and the controls). A `--text=` file holding no text exits 2 (ten inputs, a one-word control exits 0); a zip member past the size limit (`_LIMIT`, one byte over; one at the limit is read), an encrypted member and a corrupt gzip stream are named and exit 2; a binary is named as read as strings only, and a gzip or zip member that is itself a gzip or zip, or a binary, is named after its container while a container of text is not (`test_a_member_read_as_strings_only_is_named_with_its_container`); a UTF-16 home path after binary bytes that decode outside printable ASCII is found, LE and BE (`test_a_utf16_string_after_binary_bytes_is_read`); the string readings take under 12 times as long for 8 MB as for 1 MB and list at most 5% more words than the printable-ASCII runs on random bytes and on an array of code points; a revision is read with two git processes whatever its size, by the scan and by the name review's baseline.
- `test_scan_readings.py` also pins the limit of a binary's UTF-8 strings the docs state: a home path is seen up to its name's first letter outside ASCII, and not at all when the name starts with one (`test_a_binarys_utf8_strings_hold_a_name_up_to_its_first_letter_outside_ascii`).
- `test_leak_scan.py` also pins that no matcher depends on spelling, each over `tests/escape_forms.py`'s dimensions, scanned as one tree of point files whose expected verdict (reported or quiet) is the oracle: twelve private-key headers (PKCS#1, PKCS#8 plain and encrypted, OpenSSH, PGP, DH, ECDSA, SSH2, PuTTY 2 and 3) in four carriers (bare, JSON, a Python literal, lower case) and as a file name, with a public armour and prose as controls (`test_every_private_key_header_is_found`); twelve separator spellings times sixteen first characters of a name under `/Users` and `/home`, and nine Windows roots (drive, doubled backslashes, forward slashes, lower-case drive, UNC, `%5C`, Documents and Settings, WSL) times the sixteen names (`test_every_home_path_spelling_is_found`); placeholders are no home; the CI account is exempt only as the exact `/home/runner` component, followed by a separator, prose punctuation, a bracket, or a run of a string literal's `\n`, `\r` and `\t` escapes that no separator follows in the component (every run of one to three escapes before the end, a quote, a blank, and a path), with other accounts, a drive, parentheses and a literal (`test_the_ci_account_is_exempt_only_as_itself`); volume, container and iCloud paths in twenty-one spellings (iCloud Drive with and without `Library/`) with five prose controls; thirteen key-file names and twenty ssh, scp and sftp command forms, a continuation and options after the destination included, with six controls (a variable, a remote command's `-i`, `ssh --`, prose, an scp operand, `${KEY}`); relative paths holding `home` or `Users` are quiet; a site pattern and a published-only one match through an invisible character or an escaped letter in seven forms; `canonical` returns an ASCII line holding none of `& % \` as it is and decodes at most four layers. Every escape `canonical` reads decodes in its range and stays text past it, raising nothing: octal `\000` to `\777`, every `\xHH`, `\u` and `\U` around the surrogates and past U+10FFFF, references past U+10FFFF and at the surrogates, an unknown `\N{}` name and %-escapes that form no UTF-8, alone, in a run and inside a line (`test_every_escape_form_decodes_in_range_and_stays_text_out_of_it`).
- `test_leak_scan.py` also pins that a home root after what mounts it is a hit: the macOS data volume, a drive as Git Bash, WSL and Cygwin mount it, a `file:///` URL and a long path before a drive, the BSD, image-based Linux and Solaris roots, a `home` or `Users` component under any mount, a drive's folder, a network share or a `file:///` URL, and the removable-media roots, each in the twelve separator spellings, with relative paths and URL paths holding the same components as controls (`test_a_home_root_after_any_mount_is_found`).
- `test_leak_scan.py` also pins that a private IPv4 address joined to a word by `_` is a hit in content and in a file name, and that one joined by a letter or digit, or with a fifth dotted part on either side, is quiet (`test_an_address_joined_by_an_underscore_is_found_and_a_longer_dotted_number_is_not`, `test_an_address_joined_by_an_underscore_is_found_in_a_file_name`).
- `test_leak_scan.py` also pins that a key file named to ssh, scp or sftp is found inside the markup a command is written in (backticks, a code element, a table cell, emphasis, strong, a quote), ten command forms in each of seven wrappers, and in an ssh_config `IdentityFile` line with its value after a blank or an `=`, with a variable in each wrapper as the control (`test_every_key_file_name_and_identity_option_is_found`).
- `test_leak_scan.py` also pins that each site pattern compiles and runs on its own: backreferences by number and by name, inline global flags (`(?i)`, `(?x)`, `(?s)`) and a group name two patterns share each find their line and none stops the scan (`test_each_site_pattern_compiles_and_runs_on_its_own`).
- `test_leak_scan.py` also pins `path_form`'s dot segments: `/./` dropped, `seg/../` resolved against a name only, a trailing `.` or `..` and a run's leading `./` kept, at a depth of 3000 (`test_path_form_resolves_dot_segments_at_any_depth`).
- `test_leak_scan.py` also pins that a home path is found in UTF-16 after a NUL-free 8 KB UTF-8 head, %-encoded or byte-escaped with a Latin-1 byte (`test_a_home_path_after_a_text_head_or_escaped_as_latin_1_is_found`), and that the scanned tree's real path is a hit when the tree is named through a symlink (`test_the_scan_catches_the_real_path_of_a_tree_named_through_a_symlink`).
- `test_leak_scan.py` also pins that a scan writes nothing into the tree it scans: an exported tree scanned twice with bytecode writing on is clean both times and holds the same files afterwards (`test_the_scan_writes_nothing_into_the_tree_it_scans`).
- `test_name_review.py` also pins that a review writes nothing into the tree it reviews: run twice with bytecode writing on from a copy of the tools inside that tree, the tree holds the same files afterwards (`test_the_review_writes_nothing_into_the_tree_it_reviews`).
- `test_leak_scan.py` — the structural leak patterns catch real leaks (escaped Windows home
  paths, Linux home paths, macOS volume, iCloud Drive and container paths, and the scanned
  tree's own absolute path) and not prose. A stray NUL does not turn a text file into UTF-16,
  and UTF-16 is read with or without a byte-order mark. The working-tree scan includes
  untracked, non-ignored files. An exported tree is walked whole except what its own
  .gitignore excludes. A pattern file holding no patterns is reported as covering nothing.
  A symlink to a directory is listed as a file, not descended into, and scanned by its
  target path (skipped where the platform or account refuses symlinks, through conftest's `symlink_or_skip`). `--tree=DIR` walks a directory with the scanner's own patterns, including the
  absolute path of the scanner's checkout; `--tree` with a sha, with `--text=`, or naming no
  directory is refused. Every test runs under `isolated_git`, so git works on the scratch tree whatever GIT_DIR or an enclosing repository says.
  An empty tree, a second positional argument and a <sha> given with --text= are refused; a directory the scan cannot list fails it; the BOM-less UTF-16 detection thresholds (40 % of pairs, 5 % on the other side, BOMs, 90 % printable) and the 4-byte printable-run minimum are pinned.
- `test_publish_sync.py` also pins that a file the tree deleted whose executable bit alone upstream changed is a revert, and that one upstream left alone passes (`test_a_deleted_file_upstream_changed_only_the_executable_bit_of_is_a_revert`).
- `test_publish_sync.py` also pins that a blob git cannot return exits 2 naming its path, for a publish build and for `--check-published` (`test_a_blob_git_cannot_return_exits_2_naming_it`).
- `test_publish_sync.py` — `tools/publish_tree.py`'s check 3b on throwaway histories (`tests/revert_shapes.py`: a tagged release, an upstream branch, and a publish landed by a plain push, a merge commit, a rebase or a squash over a concurrent contribution): every point of the sweep (336: six contribution shapes at three line lengths, with a copy of the old or new text elsewhere or none, times every tree variant) is refused exactly when the tree undoes the contribution in whole or in part, and every kept variant is kept (`test_check_3b_finds_every_revert_shape`); the hunk shapes with a deleted or lengthened line and their sound neighbours; a tree equal to the upstream head passes whatever upstream did later (seven change kinds times revert, edit again, delete, rename); the base is the tag's tree under every landing, a lacking tree is refused and a path that changed only at landing is named so (`test_check_3b_reads_the_base_from_the_release_tag_whatever_the_landing`); a place both changed is a conflict, never a pass, and a LOST or REVERT region beside an edit refuses the path (`test_both_sides_changing_one_place_is_a_conflict_never_a_pass`); an edit passes only with its digest, another conflict has another, and a LOST path is refused whatever is approved; trees differing at one word anywhere in a conflict, past what is printed included, never share a digest (`test_two_trees_differing_anywhere_in_a_conflict_have_different_digests`, 12 seeded conflicts of 1 to 60 words); a whitespace EDIT's places are its whole conflicts, so trees writing one to three words of their own into a respaced gap, with their own spacing, or deleting the gap's right word, never share a digest (`test_two_trees_differing_anywhere_in_a_whitespace_conflict_have_different_digests`), and each pair of sides is aligned once (`test_the_whitespace_judgement_aligns_each_pair_of_sides_once`); a side longer than the screen's cut says where it is cut (`test_a_long_side_is_cut_on_screen_and_the_cut_is_said`); an upstream change and an edit of the tree's own with no untouched word between them (five shapes) are refused without the digest, and the listing names upstream's words the tree drops (`test_an_edit_at_distance_0_lists_upstreams_words_the_tree_drops`); whitespace upstream changed between words it kept (indentation, spacing in a literal, a paragraph split, a tab, line ends, the end of the file) passes when the tree holds it, beside an edit of its own far away too, and is undone when the tree holds the published whitespace (`test_whitespace_upstream_changed_between_words_it_kept_is_held`, 18 cases); whitespace beside a word change is judged by the words all three sides share: one gap's whitespace (the six kinds) times a word rewritten at distance 0, 1 or far by the tree or by upstream, times the tree holding the published or upstream's whitespace, is refused at distance 1 and far, an edit at distance 0 where the tree wrote the word, kept at distance 0 where upstream wrote it, and kept whenever the tree holds upstream's whitespace (`test_whitespace_beside_a_word_change_is_judged_by_the_words_all_sides_share`, 72 cases); re-wrapping text upstream wrote is kept, the published spacing back beside the tree's own is a revert and the tree's own spacing where upstream changed it an edit (`test_a_tree_rewrapping_text_upstream_wrote_keeps_it_and_one_reverting_spacing_is_refused`); no publish, a missing tag, two independent newest publishes, an upstream ref that does not resolve and a publish whose tree declares no version are refused (`test_check_3b_refuses_an_upstream_ref_that_does_not_resolve_or_a_publish_without_a_version`); a preview is no base and its text counts as upstream's; a publish that lost its mark leaves an EDIT to approve, never a pass; each problem names the upstream commits behind it; a binary or symlink that is the published one again is refused, and the executable bit is judged apart from the content on every path: every content verdict (kept, edit, lost, revert) with each side absent in turn, for text, a binary and a symlink, times the bit set or cleared upstream and kept or lost by the tree, gives the content's verdict plus a loss for a lost bit (`test_the_executable_bit_is_judged_on_every_path_whatever_the_content_verdict`, 68 points; `test_a_binary_at_upstreams_bytes_with_the_published_bit_is_lost_not_an_edit`); a path of the internal tier that upstream adds (the release's own note, a new note, the internal file outside the tier) is undone (`test_a_path_upstream_added_in_the_internal_tier_is_lost_not_skipped`); a rename upstream made that changes only the case is taken by a tree holding the new name and not by one holding the old, read from the tree's own listing on any file system (`test_a_rename_that_changes_only_the_case_is_read_from_the_trees_own_listing`); and, over seeded word histories, the verdict's properties hold (`test_check_3b_properties`: a tree equal to upstream is kept, one equal to the base is lost, one dropping upstream's words is never kept, an edit with two untouched words or more between it and every upstream change is kept, a word upstream wrote replaced by a new one is an edit). A file grafted from upstream is not named as a dangling reference. Also the `docs/releases/next.md` rules:
  a release tree carrying it is refused, an empty notes file is a named problem, a preview describes itself from it, and an open one is
  marked `(in development)`. And check 7 (`--check-published`): a pushed branch that is the
  assembled tree passes, a hand-edited, missing or extra file is named, a file whose mode
  differs is named, a symlink is compared by its target whatever the files it points to hold (skipped where the platform or account refuses symlinks, through conftest's `symlink_or_skip`),
  a tree built where git converts line ends (core.autocrlf=true) holds the bytes git stores,
  and an unresolved ref is refused. `--check-published=<ref>` runs check 7 alone and exits
  with its status, compares the modes git records (a grafted file takes the upstream ref's),
  lists 20 differences and counts the rest, and a value option given without `=<value>`, a
  flag given a value and an unknown option are refused before anything is built.
  The throwaway repositories ignore the machine's global and system git configuration; the exec-bit tests assert git's recorded modes on Windows. A file grafted from upstream is exempt from check 2's dangling-reference test. A publish build that stops midway removes the assembled tree (unless --keep) and the native core's work directory. The mode-from-git test is skipped on Windows, where files carry no execute bit.
- `test_publish_tiers.py` — the three content tiers stay apart. Every published file,
  whatever its type, is checked for references to the internal tier, by any path into it
  or a symlink resolved from the citing file (skipped where the platform or account refuses symlinks, through conftest's `symlink_or_skip`), by one function the tier test
  and publish_tree's check 2 share (`references_internal`). Every syntax of
  `escape_forms.SYNTAXES` (36: Markdown, HTML, CSS, reST, MyST) with every tier target spelling
  (13, two of them `file:` URLs) and control (7) from a document beside the tier, the root spellings (8) in plain text, a
  link and an href, a target in angle brackets after a blank, four targets (beside the tier,
  in upper case, from the root, the tier itself) followed by prose punctuation (`.:!?`, `...`)
  and enclosed in emphasis (`*`, `**`, `_`, `~~`) in prose and in three links, and the tier's
  bare name as the target of ten link syntaxes (a reference) and in prose or from the root
  (none), and four targets split over lines in two attributes, a `srcset` value, a reST
  hyperlink and a reST target (found),
  are found or quiet as the generator says
  (`test_check_2_finds_every_reference_into_the_tier`); a path split over lines in prose is
  read joined, a bare name in prose is not, and nine pairs of lines whose join holds no
  reference stay quiet (`test_a_path_split_over_lines_in_prose_is_read_joined`); the joined
  forms remove each line break with the blanks around it, replace it by one space, or remove
  it except before a line an attribute's name opens (`test_check_2_joins_a_file_in_linear_time`); every target
  form of `escape_forms.SPLITTABLE_TARGETS` (a bare name, a path, a `file:` URL, with five
  controls) split by a newline at every position inside it, and by each of seven line breaks
  and blanks at its first, middle and last position, in seventeen markups and seven whose title
  sits on the next line, and each target in eleven markups whose target opens on the line
  after the link and the seven with the title on the next line, has the verdict of the target
  unsplit (`test_a_link_target_split_over_lines_anywhere_is_read_joined`). Each such target
  in the tier, split by a newline at every position, in an inline link, an image, an `href`,
  an `href` split over lines, `:doc:`, `{doc}` and a definition with and without its title on
  the next line, is a reference after a definition, after a split definition and after a
  paragraph (`test_a_split_target_after_a_definition_or_a_paragraph_is_read_joined`). A
  definition's bare target ends at a `[`, so a definition right after another's target is read
  (`test_a_definition_s_bare_target_ends_at_a_bracket`). An
  attribute's name is read where it starts a word or follows a tag's name, and not inside a
  longer word (`test_an_attribute_name_inside_a_longer_word_is_not_read`); a removed line
  break before an attribute's name is a word's start, so a bare target split over lines in an
  attribute after a tag or attribute that ends in a word character is read
  (`test_an_attribute_after_a_word_character_on_the_line_before_is_read`); the multi-line
  forms are
  found through the tier test's reader, which holds no pattern of its own
  (`test_the_tier_test_is_check_2`). No tracked file is a document format the application does
  not need (PDF, LaTeX, office, notebook). The tracked-path listing is NUL-separated, so a
  non-ASCII name is read, classified and scanned as written.
  Check 2 names a file or directory it cannot read, and a file over its size limit with its
  size and the limit, while one at the limit is read; the limit is at least four times the
  largest tracked file (`test_check_2_refuses_a_file_over_its_size_limit`); a gzip file that
  decodes to more than the limit is named with the reason, one that decodes to the limit is
  read (`test_check_2_bounds_a_compressed_file_s_decoded_size_by_its_limit`).
  No tracked text file names a specification version or draft revision (a version-plus-revision
  citation, or the spec's next version); the Version register's decode in `data/registers.json` is
  the one allowed spelling (`test_no_tracked_file_names_a_spec_version_or_revision`).
- `test_tools_gitignore.py` — every .gitignore rule is a pattern git applies as written (no
  comment after a pattern on the same line), and the root scratch files bus_model.json,
  bus_config.csv and init.csv are ignored.
- `test_name_review.py` also pins that a name holding a default-ignorable character (each range's first and last, `escape_forms.IGNORABLES`) in each of its escapes, in a cased and a caseless name, or with a visible letter escaped, is one word; such a name is new beside a baseline holding its halves; and `&param`, `&timestamp`, `&reginald` and `&shyness` stay words.
- `test_name_review.py` also pins that a part number written digits first is kept whole with its leading digits, so two that differ only there are two words (`test_a_part_number_written_digits_first_is_kept_whole`, `test_two_part_numbers_differing_in_their_leading_digits_are_two_words`).
- `test_name_review.py` — the publish-time name review: a word new since the last published
  tree is listed (inside identifiers and file paths, in UTF-16 and binary files, part numbers
  kept whole, accented and non-Latin names read whole (Unicode letters after NFC
  normalisation, and a run of a script without case such as CJK or kana is one word at two
  characters or more), a symlink read as its target path in the tree and in the baseline (skipped where the platform or account refuses symlinks, through conftest's `symlink_or_skip`),
  hex-shaped part numbers included, -er/-al/-ly derivations of published words
  listed, English words included), a file too large to read is listed by name and its
  content is in the digest, an
  unknown option is refused, and approval is for exactly the list that was read, with the
  flag the output names.

## 4. Validation patterns we rely on

These are the recurring shapes that make the suite trustworthy rather than circular:

- **Round-trip / inverse pairs.** Encode then decode (or write then read) and assert
  equality. Used for: Saleae binary writer↔reader, workspace JSON,
  CDS command encode↔parse, and `registers_from_config` (the register encoder is the *exact
  inverse* of `CRegisterModel`'s decode — validated by feeding its output through the
  independent `grid_from_registers` path and matching `grid_from_config`). An inverse pair
  catches a bug in either direction without a hand-built oracle.
- **Equivalence between two code paths.** The windowed symbol decode must equal the full
  decode from the first shared comma; the capture-backed `TransitionSampleSource` must
  decode identically to the in-memory `MemorySampleSource`; the v1 CSV converted to v2
  must place dataports identically. If two independent paths agree, both are probably
  right.
- **Golden synthetic stream.** `make_demo_levels` (C++) / `transitions.demo_capture`
  (Python) generate a *known* PHY2 stream — config writes, commits, and a sine on four
  mono data ports of one device, the bus stepping 2 → 8 → 16 columns. Tests assert exact decoded values
  (the reconstructed waveform is a sine of known amplitude/frequency, so audio
  correctness is checkable, not eyeballed). This is the central fixture; most suites build
  on it.
- **Spec vectors.** The descrambler and 8b/10b tests use values published in the spec, so
  they are not self-referential.
- **External cross-check.** The C++ grid placement is compared against the companion
  visualizer's reference model across its directed-test configs.

## 5. Fixtures & test data

- **Synthetic demo** — the workhorse; deterministic, in-repo, no external files. Always
  prefer it for new tests. PHY1/2/3 each carry DP0 at **44.1 kHz by payload interval
  skipping** (13 of every 160 intervals, Section 14.1.10) against DP1 at 48 kHz, so mixed
  rates and skipping are exercised by default — see `tests/test_demo_skipping.py` and the
  `demo_skipped_rate_hz` / `demo_transported_samples` helpers in `conftest.py`. A skipping
  port's count is a BOUND, not a constant: the accumulator restarts at every SSP.
- **Two Links** — the app ships a two-Link demo (File ▸ Open Demo Capture ▸ PHY2,
  `MainWindow.load_demo_links`) and `conftest.two_link_captures` IS that demo: the PHY2
  FBCSE demo and the flow-control demo delayed by `transitions.DEMO_LINK2_DELAY_SAMPLES` (`TWO_LINK_SHIFT_SAMPLES` in the tests),
  at the shared 500 MHz rate. `test_two_links` pins the two edge for edge. The delay is a
  demo `source` key (`delay_samples`), so a workspace rebuilds it; a plain demo's source is
  unchanged. `conftest.export_sal_links` writes several Links into one `.sal`. The demo
  generators themselves are untouched, since exact-value tests depend on them. For Links at a
  DIFFERENT row rate use the PHY3 demo (3072 kHz): PHY1 and PHY2 end at 1536 kHz (PHY2 passes through 12288 and 3072 kHz first).
- **Real hardware captures** — large Logic 2 exports kept outside the repository: a
  cold-start capture that reconfigures 2-col to 8-col (as `.sal`, `.csv` and per-channel
  `.bin`), a 2-column cold start carrying a Ping, and an 8-column playback/record CSV. These
  exercise the messy realities the demo can't: multi-GB size, negative pre-trigger origin,
  2-col→8-col reconfiguration, cold-start-preloaded config, real audio. **Tests reference
  them only when present** (guarded by existence checks) so the suite stays green on a clean
  checkout. They are used heavily for *manual* validation during development; promoting a
  finding from a real capture into a deterministic synthetic regression test is preferred
  whenever feasible. **They cannot be committed, not even as small slices:** they are
  confidential. The only route into the suite is a synthetic reproduction of the behaviour.
- **Visualizer inputs** — the example configs under `visualizer_examples/` and the goldens under
  `tests/visualizer/`, for the placement and CSV-format conversion tests; the old-format tests use
  pinned inputs.

## 6. How to run

**Setting up.** `requirements-dev.txt` lists what testing needs: the runtime set, pytest,
pytest-cov, pytest-xdist, ruff pinned to one version (`test_the_linter_and_the_type_checker_are_pinned_to_one_version`),
and mypy at the version `tools/mypy_baseline.json` records. CI installs it.
`bash tools/setup_dev.sh` (macOS / Linux) or `.\tools\setup_dev.ps1` (Windows) installs it and
builds the decode core into the venv `run.sh` / `run.ps1` use, then prints that venv's activate
command; `--test` / `-Test` also runs the functional suite.

**Day to day, plain `pytest`.** `pyproject.toml` defaults it to `-m "not perf"`, so a
bare run is the functional suite; the perf ceilings are wall clocks and only mean something
in their own process, where the gate and CI run them (`pytest -m perf`). An explicit `-m`
on the command line overrides the default.

```bash
# from the checkout root
python3 tools/changed_tests.py --run  # the test files your change touches, in parallel
python3 tools/changed_tests.py --run -n 4  # the same in at most 4 test processes
python3 -m pytest -n auto --dist loadfile  # the functional suite, one worker per CPU
python3 -m pytest -m "gui or platform"   # one scope (core, gui, platform; §1.1)
python3 -m pytest tests/test_links_gui.py -k offset     # one suite / some tests
python3 -m pytest -m perf             # the perf ceilings, in their own process
SWI3S_SLOW=1 python3 -m pytest -m slow  # the family tests' long tiers (skipped otherwise)
```

**Per suite, one process each, several at once:** the runner, a thin wrapper over the gate's
suite check (`tools/gate.py --only suite`), so the gate and the runner cannot drift:

```bash
bash tests/run_all.sh                  # every suite in its own process (excludes perf, like CI)
bash tests/run_all.sh --build          # rebuild the core and assert its ABI first
bash tests/run_all.sh --perf           # the perf benchmarks instead
bash tests/run_all.sh --native         # also run the external native C++ suite ($SWI3S_NATIVE_CPP_SUITE names its runner)
bash tests/run_all.sh --build --native --verbose     # --verbose lists every suite's count
```

**The runner covers exactly what CI is configured to run**: `python -m pytest` per file with
the same `-m "not perf"` marker `ci.yml` declares. The only difference is process
granularity, so you get per-suite results and teardown crashes can't be masked by whichever
suites shared a process. A failing suite prints its last lines. `tests/test_collection.py`
pins that equivalence, and fails the build if any test file collects zero tests. Any
`python3 tools/gate.py --only a,b` run exits 0 only when every named check passed, and its PASS
says it was partial: only a whole stage is the gate. A run in which no check failed but a
check could not run its comparison or compared nothing (the mypy ratchet not comparable here,
native coverage or the native C++ suite not run) ends NO RESULT, exit 3, never PASS, whether
`--only` or a whole stage; the advisory mypy run is a note
(`test_an_only_run_passes_only_when_every_selected_check_passed`,
`test_a_whole_stage_holding_a_check_with_no_result_ends_with_no_result`,
`test_an_advisory_could_not_run_is_a_note_in_a_whole_stage`).

Running a suite as a script (`python3 tests/test_x.py`) executes nothing, except in the three
files with a `__main__`, which regenerate a golden or fixture with `--regenerate`:
`test_authoring_render_golden.py` (the authoring render golden), `test_filters.py`
(`tests/fixtures/highpass_reference.json`, with SciPy) and `test_timing_vs_reference.py`
(`tests/fixtures/timing_reference.json`, from the reference checkout; it also accepts
`--allow-dirty`, see its entry). Show the diff of the regenerated fixture first and wait for
review before committing it.

By hand, without the runner:

```bash
# 0. (after any C++ edit) rebuild the core — see §2.
cd native && PYBIND11_INCLUDE="$(python3 -c 'import pybind11; print(pybind11.get_include())')" bash build_local.sh

# 1. A single suite, from the checkout root (conftest sets the offscreen platform; PYTHONPATH as below):
cd ..
PYTHONPATH="$PWD" python3 -m pytest tests/test_gui_smoke.py -q

# 2. External native C++ suite (see §3.1):
SWI3S_NATIVE_CPP_SUITE=<runner script> python3 tools/gate.py --only native-cpp
```

Notes / gotchas:
- `PYTHONPATH=.` is required so `import swi3s_studio` resolves; the `swi3score` `.so`
  sits at the package root and imports once it's on the path.
- `QT_QPA_PLATFORM=offscreen` is set by `conftest.py`, so suites that touch Qt run headless
  without it on the command line.
- pytest's exit code is the reliable pass/fail signal. **Do not** grep stdout for words like "error"
  to judge pass/fail: several suites legitimately print "0 errors", which trips naive
  greps. Use the exit code.

## 7. Coverage matrix (audit table)

Use this to spot gaps. "Layer" indicates where the assertion bites.

| Production area | Module(s) | Test(s) | Layer |
|---|---|---|---|
| 8b/10b, CRC16, comma, tokens | C++ core | `test_symbols` | core |
| Descrambler | C++ core | `test_native_reference_vectors` | core (spec vectors) |
| Command transport parse | C++ core | `test_swi3score`, `test_cds_meaning` | core + binding |
| Register snoop / config build | C++ core | `test_swi3score`, `test_native_register_rules` | core |
| Register **encode** (config→writes) | `native/.../Decoder.cpp` | `test_compare` (round-trip) | core + binding |
| Column detect + phase offset / resync | C++ core | real captures, manual | core |
| Audio placement (§14.2.5) | C++ core | the external native suite (§3.1) | core + cross-check |
| Sample-rate formula | C++ core | `test_native_sample_rate` | core |
| Segments / continuous bus rows | `Decoder`, `session` | `test_seek_window` | binding + app |
| `.sal` / `.bin` / CSV ingest | `ingest/*` | `test_ingest_formats`, `test_capture_pipeline` | app |
| Capture ↔ source equivalence | `ingest/capture`, `TransitionSampleSource` | `test_capture_pipeline`, `test_native_input_hardening` | app + binding |
| Audio store / pyramid / WAV | `store/audio_store`, `export` | `test_audio_pyramid`, `test_audio_export` | app |
| Arbitrary-rate resampler / PDM | `dsp/resample` | `test_resample`, `test_audio_export` (export-at-rate) | app |
| Per-stream DC blocker, high-pass and gain | `dsp/filters`, `store/audio_store`, `ui/audio_process_dialog`, native `sosfilt` | `test_filters`, `test_stream_processing`, `test_stream_processing_gui` | core + app + GUI |
| Spectrogram lanes | `dsp/spectrogram`, `ui/audio_view` | `test_spectrogram` | app + GUI |
| Audio zoom kept across a track rebuild; titles in a narrow pane | `ui/audio_view` | `test_audio_zoom_kept` | GUI |
| Audio samples drawn as stems when zoomed in to them | `ui/audio_view` | `test_audio_stems` | GUI |
| Maximize one pane and restore the arrangement | `ui/main_window`, `ui/mode_controller` | `test_maximize_pane` | GUI |
| Data-port and region names | `session`, `ui/port_names`, the panes, `ui/timeline` | `test_dp_names`, `test_region_names` | app + GUI |
| Multi-Link model + time mapping | `links` | `test_links` | app (headless) |
| Multi-Link UI (switch, groups, All Links, offsets, workspace v4) | `ui/main_window`, `ui/link_state`, `workspace` | `test_links_gui`, `test_two_links`, `test_workspace`, `test_link_sequences` | app (offscreen GUI) |
| Load queue: every request settles, whichever stage fails | `ui/main_window._load_async`, `_on_load_done` | `test_load_queue_settles` | app (offscreen GUI) |
| Re-decode on a fork, adopted on the GUI thread | `session.Session.fork`, `adopt`, `ui/main_window._load_async`, `_adopt_redecode` | `test_redecode_fork_gui`, `test_session_fork` | core + app (offscreen GUI) |
| Later link bring-ups: restart the decode (DLV's recovered clock locking again), reset the registers | `analysis/link_control`, `session`, `api`, native `Decoder::restartAt`, `DlvSampleSource::Reacquire`, `ui/timeline`, `ui/main_window` | `test_link_restart` | core + app + GUI |
| Registers filtered by value provenance (the colour key) | `ui/register_view`, `ui/view_state` | `test_register_filter` | GUI |
| Exit teardown: nothing Python-owned left for PySide's exit sweep | `ui/teardown`, `app.main`, `conftest.pytest_sessionfinish` | `test_exit_teardown` | app (subprocess, offscreen) |
| None / True / False kept alive on Python 3.11 under PySide's Linux builds | `ui/singleton_pin`, `ui/__init__`, `conftest` | `test_singleton_pin` | app (subprocess) |
| Ctrl+C quits as File ▸ Quit, from the loop; a second one ends a hung quit | `app._QuitOnInterrupt` | `test_exit_teardown` | app (subprocess, offscreen) |
| Two-Link demo (= the test fixture) | `ui/main_window.load_demo_links`, `ingest/transitions` | `test_two_links` | app + GUI |
| Open Capture (probe, the one-page dialog, windows in every format, Locate's reference form) | `ingest/probe`, `ui/open_capture_dialog`, `session`, `ui/main_window` | `test_probe`, `test_open_capture_dialog`, `test_two_links` | app + GUI |
| Timeline zoom / pan / seek / drag (real input events), Links in step | `ui/timeline`, `ui/main_window` | `test_timeline_interaction`, `test_perf` (zoom/pan ceiling) | GUI |
| Timeline tick decimation (vectorised = the per-command loop) | `ui/timeline` | `test_timeline_decimation` | GUI (no paint) |
| Dialogs (audio export, Visualizer CSV, register map, Link offset) | `ui/*_dialog`, `ui/main_window` | `test_dialogs_gui` | GUI |
| No test can hang on a modal | `tests/conftest.py` | `test_modal_guard` | harness |
| Register model + provenance | `model/registers` | `test_register_model` | app |
| Register enums / PHY+CDS+link blocks | `model/registers`, `data/registers.json` | `test_register_model` (enum decode, PHY/CDS resolve) | app |
| Link-control events (PM_Action) | `analysis/link_events` | `test_link_events`, `test_register_model` (link_events) | app |
| Responses / measurements / errors / filter | `analysis/*` | `test_responses`, `test_measurements`, `test_analysis_filter` | app |
| Config compare (register diff + report + overlay) | `analysis/compare`, `ui/register_view` | `test_compare`, `test_gui_smoke` | app + GUI |
| Visualizer CSV v1→v2 conversion | `ingest/visualizer_csv` | `test_compare` | app |
| Visualizer placement parity (90 configs) | `Decoder` `layoutGrid`, `grid_from_config` | `test_visualizer_placement` | binding (vs Visualizer goldens) |
| CDS symbol meaning | `analysis/cds_meaning` | `test_cds_meaning` | app |
| Exports (CSV / SVG / PNG) | `export/*`, `ui/grid_view` | `test_export` | app + GUI |
| Bus grid render (per-device/DP colour, legend) | `ui/grid_view`, `Decoder` (GridCell.device) | `test_gui_smoke` (stream colours) | GUI |
| Workspace save/load | `workspace`, `ui/main_window` | `test_workspace` | app + GUI |
| Window assembly, all panes populate | `ui/*` | `test_gui_smoke` | GUI |
| Cross-panel cursor sync | `ui/main_window`, cursor/timeline/symbol/audio | `test_gui_smoke` | GUI |
| Timeline config bands (per-segment colour) | `ui/timeline`, `decoder.segments()` | `test_gui_smoke` (segments/bands) | GUI |
| Command filtering (Filter menu, boolean text, title indicator) | `ui/command_table`, `ui/main_window` | `test_analysis_filter`, `test_gui_smoke` | app + GUI |
| 64-bit (>2³¹) sample signals | `ui/cursor`, `ui/timeline` | `test_gui_smoke` | GUI |
| Three-mode shell (Mode menu, per-mode docks) | `ui/mode_controller`, `ui/main_window` | `test_modes_gui` | GUI |
| Authored config model + CSV/dict serialise | `model/bus_config` | `test_authoring` | app |
| Authored config placement (via core) | `model/bus_config`, `grid_from_config` | `test_authoring` | app + binding |
| Bus-Visualizer parity (bits+clashes+warnings, 96 configs) | `swviz`, `model/viz_engine` | `test_visualizer_engine` | engine vs golden JSON |
| Bus model → JSON export | `model/viz_engine.model_json` | `test_visualizer_engine` | app |
| Authoring panel + Use-as-Expected | `ui/authoring`, `ui/main_window` | `test_modes_gui` | GUI |
| SWI3S timing margins (compute, F_max, corner) | `timing/calculator`, `timing/delta_tpd` | `test_timing`, `test_timing_cross_spec`, `test_timing_fmax_rate` | app |
| Divergence from the reference analysis | `timing/*` vs the vendored reference fixture | `test_timing_vs_reference` (fixture; live check skips if absent) | app |
| Displayed equation sums to the margin printed beside it | `timing/calculator` | `test_timing_cross_spec` | app |
| Timing view (margins text + round-trip, the page and its settings, the recompute worker, its columns at the calculator) | `ui/timing_view`, `ui/latest_job` | `test_timing`, `test_timing_view_page`, `test_timing_view_settings`, `test_timing_view_worker`, `test_timing_view_columns`, `test_timing_results_export` | GUI (core for the calculator checks of `test_timing_view_columns`) |
| Timing term diagram (per-leg timelines, one term drawn, one inequality drawn whole) | `timing/timeline`, `ui/timing_diagram`, `ui/inequality_diagram` | `test_timing_timeline`, `test_timing_diagram`, `test_timing_diagram_layout`, `test_inequality_diagram` | app (core) for `test_timing_timeline`, GUI for the others |
| Timing diagram drawing settings (colours, lines, fonts; the Preferences tab) | `ui/diagram_style`, `ui/diagram_style_page` | `test_diagram_style` | GUI |
| Workspace (mode + authoring + timing) | `workspace`, `ui/main_window` | `test_modes_gui`, `test_workspace` | app + GUI |

## 8. Conventions for new tests

- **One concern per file**, named `tests/test_<concern>.py`, functions `test_*`, run by
  pytest. No `__main__` block other than a golden's or fixture's `--regenerate` (§6). Name the file in §3.2
  here: `test_testing_doc` fails otherwise.
- **No test can open a modal.** Offscreen nobody dismisses one. The conftest guard replaces
  every modal entry point the app uses
  (`QMessageBox.*`, `QFileDialog.get*`, `QInputDialog.get*`, `QColorDialog.getColor`,
  `QDialog.exec`, `QMenu.exec`) with one that answers "cancel", and a test that opened one
  it did not patch FAILS at teardown naming it. `QMenu.exec` also has a static overload, so
  PySide answers `menu.exec(pos)` on an instance with the built-in method whatever the class
  attribute holds; the guard routes QMenu's instance lookup through the class attribute. To
  drive a dialog, patch its
  entry point yourself: a static helper with `monkeypatch.setattr(QFileDialog,
  "getSaveFileName", ...)`, a dialog class with `test_dialogs_gui._drive`, whose function
  receives the live dialog, fills it in through its widgets and returns Accepted or
  Rejected. If the app starts calling a new static helper, add it to
  `conftest._MODAL_CANCEL` (`test_modal_guard` notices).
- **An exception in a Qt slot fails the test.** PySide prints one and carries on. The
  conftest guard records `sys.excepthook` and fails the test at teardown with the
  traceback. Both guards hold their patches apart from the test's `monkeypatch`, so an undo of it does not remove them.
- **Settings are a throwaway file, empty for every test.** conftest points every
  `QSettings()` of the run (the app's included) at a temporary ini and clears it before
  and after each test, so nothing reaches the developer's own settings and no test's saved
  choice (a colour, a folder) reaches the next.
- **The windows a test builds are deleted after it**, workers joined. A closed window is
  kept alive by its own Qt connections to its methods, with every Link it decoded. Deleted,
  the suite stays near 1 GB (one test that reads a real capture, where one is present, peaks
  higher). Windows are recorded as they are built (listing the top-level widgets segfaults),
  and a window's own `QTimer.singleShot`s take it as their context, so none fires on a
  deleted window. A `TimingView` a test built with no parent is deleted the same way (left
  to the collector after a click, it segfaults Python 3.13).
- **A key press lets go of its modifiers.** `QTest.keySequence` leaves Ctrl held after the
  test and its windows, so a later test's row click reads as a Ctrl-click; a test that
  leaves a modifier held fails. Follow a sequence with `QTest.keyRelease(w, Qt.Key_Control)`.
- **Wait for a decode with `conftest.pump_loads(win)`**, which fails if the loads do not
  finish in time, so a stuck load is reported as itself.
- **Patch with `monkeypatch`, never by assignment.** `module.Thing = fake` outlives the test
  and breaks whichever test later in the same process uses the real one.
- **Our own warnings are errors** (`pyproject.toml` `filterwarnings`): a `DeprecationWarning`
  from `swi3s_studio` or a test, and any `ResourceWarning` (an unclosed file). Read and
  write files with `pathlib.Path.read_text` / `write_text` or a `with` block. A
  `ResourceWarning` fires when the garbage collector finalizes the file, so it can surface
  in a LATER test than the one that leaked: search for the file name in the message, not
  the test that reported it.
- **A wall clock goes in `test_perf.py`**, marked `perf`; everywhere else, pin cost by
  counts (`test_cursor_cost.py`, the switch and zoom counts in `test_links_gui.py` and
  `test_timeline_interaction.py`). The perf file pauses the cyclic GC around each test.
  Write a new ceiling for the reference machine and pass it through
  `ceiling(seconds, kind=...)` with the kind its timed code spends its time on, listed under
  that kind in the file's docstring. It is scaled by the session's speed factor for that kind
  (`max(1, measured / reference)`, `tests/perf_scale.py`); a ceiling with no kind is an error.
  A ceiling catches a change in complexity, not a constant-factor difference between machines,
  and not a uniform slowdown on a machine that is slow at the ceiling's kind.
- **Build on the synthetic demo** unless you specifically need a real capture; if you do,
  guard on file existence and `pytest.skip(…)` so a clean checkout stays green (and says
  it skipped).
- **Add a regression test with every bug fix.** This is not optional. Name the behaviour,
  not the bug.
- **Prefer an inverse/equivalence assertion** (§4) over a hand-computed expected value
  when one is available — it's harder to fool and survives refactors.
- **C++ vs Python:** put protocol-correctness checks in the C++ suite (spec vectors), and
  re-assert the *observable result* from Python through the binding. Don't re-implement
  protocol logic in Python just to test it.
- **Address table columns by name, not by number.** The Commands table's columns are
  `command_table._COLUMNS`, and `_COL[name]` gives a column's index (`_COL["Opcode"]`), as
  `test_gui_smoke` does. A literal index breaks when a column is added or removed, and the
  All Links view leads with a Link column, so its indices are one higher. Where a test
  still uses a literal index, grep for it when you change a table's columns and fix it in
  the same commit.
- **Watch for state bleed in `test_gui_smoke`:** it's one long script over a single
  window; if your new check moves the cursor or mutates a view, restore the baseline
  (e.g. `win.cursor.set_sample(0)`) before the next section, or you'll break a later
  assertion that assumed the prior state.
- **Don't shadow module-level imports** inside a test function (a local `from … import X`
  makes `X` local for the *whole* function and `UnboundLocalError`s earlier uses).

## 9. Known gaps & risks (the audit's standing TODO list)

These are deliberately listed so an audit starts from an honest baseline:

- **CI covers less than the release gate, and vice versa.** `.github/workflows/ci.yml`
  runs on this repository: the whole suite under coverage on ubuntu 3.14, the platform
  scope on ubuntu 3.11/3.12/3.13 + windows 3.12/3.14 + macOS, a `-m perf` gate, and a
  **blocking** lint/type job. A `core` test runs in CI on ubuntu 3.14 only.
  *Risk: neither net is a superset of the other.* CI runs no test file in a process of its
  own and does not assert a stale native ABI; the hand-run gate runs only where it is run (the
  development machine at each commit, the guests per batch, and every platform before a tag:
  a Windows guest on 3.14 and a Linux guest on one of 3.11–3.13; the full 3.11–3.15 matrix runs
  nightly and is not a tag requirement), not on every push. Both are required at a release — see
  DEVELOPMENT.md ▸ Release checklist steps 2 and 3, and `tools/gate.py`, which is the one
  definition of the gate.
- **Performance is pinned by wall-clock cliff detectors and counts.** `tests/test_perf.py`
  holds wall-clock cliff-detectors on a large synthetic capture, run in CI and in the release
  gate (`-m perf`) and locally via `run_all.sh --perf`.
  It holds an **end-to-end per-cursor-move budget** with every dock open, on a fixture big
  enough to expose a per-move scan (`from_demo(20000)`: 10.2 M UIs, ~410 commands, 3 config regions),
  and a **memory prediction-vs-measurement** check that loads a `.sal` in a clean subprocess
  and compares `est_peak_bytes` against that process's peak RSS in both directions. The
  subprocess is load-bearing: `ru_maxrss` is a high-water mark, so building the fixture in
  the same process would hide most of the load. `test_timeline_interaction.py` drives
  wheel zoom and drag pan with real input events and counts that they touch no pane, and
  `test_zoom_and_pan_budget` holds the paint's ceiling. *Residual gap:* a wall clock loose
  enough for a shared runner catches ~+100 ms additions, not smaller drift; that is what the
  counts are for.
- **Real-capture decode is not pinned by CI**, and it will not be: real captures are never
  committed, even as small slices; only synthetic reproductions enter the suite. The hardest
  decode paths — 2-col→8-col reconfiguration, cold-start-preloaded config, negative
  pre-trigger origin — are exercised manually. *Mitigation:* capture the essence of each as
  a synthetic regression where possible. `test_ingest_formats`'s real `.sal` test
  reads the `.sal` files in `$SWI3S_REAL_SAL_DIR` (§3.2) but checks only that the edges are ordered.
- **GUI testing is mostly wiring-level.** Wiring and population are pinned everywhere;
  interaction is pinned for the timeline (zoom, pan, seek, bookmark drag) and the main
  dialogs, through real events and the dialogs' own widgets. Pixel rendering, and the
  Dataport Scramblers dialog, are not.
- **Compare is a register diff** (`register_diff` in `analysis/compare.py`), which matches
  registers by device and address. It is unreliable when the visualizer and decoder number
  dataports differently; it is the only comparison Compare makes.
- **Placement parity is self-contained.** The Visualizer's 96-config JSON corpus
  (`test_visualizer_engine`) and 90 per-DP goldens (`test_visualizer_placement`) are
  **bundled** under `tests/visualizer/`, so no sibling checkout is needed. Regenerate the
  goldens from the Visualizer's `model_dump.py` if placement intentionally changes, and show the
  diff first. The native C++ placement cross-check belongs to the external suite (§3.1).

## 10. Auditing checklist

When reviewing whether testing has kept up with the app:

1. **Build is current:** rebuilt the core after the last C++ change? (§2)
2. **All suites green by exit code**, both layers (§6). Not by stdout grep.
3. **Coverage matrix (§7) still complete:** does every new production module/feature have
   a row and a test? New `analysis/` or `ingest/` module without a suite = a gap.
4. **Every bug fixed since the last audit has a regression test** (§8). Cross-reference
   the release notes for recent fixes.
5. **New user-facing behaviour is pinned**, not just the happy path — error/edge cases
   (malformed file, empty window, missing device) where cheap.
6. **Brittle index-based UI assertions** were updated alongside any table-column change.
7. **Gaps list (§9) reviewed:** anything graduated from "manual only" to "automated"?
   Anything new that belongs on the list?

---

*Cross-references: `architecture.md` §3 (shared core), §11 (testing/headless overview).*
