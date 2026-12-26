# Development & Release Workflow

How SWI3S Studio is developed, tested, reviewed, and released. For setup/build see the
[README](../README.md); for the test strategy see [TESTING.md](TESTING.md); for the
design see [architecture.md](architecture.md).

## Branch model

- **`main`** is the integration branch. Every change reaches it through a reviewed pull
  request, it is kept releasable (the gate green), and new major and minor releases are
  tagged on it.
- **Work happens on short-lived branches off `main`**: a feature branch
  (`feature/<topic>`) or a fix branch (`fix/<topic>`) for one change, or a sprint branch
  (`sprint/<name>`) for a group of changes that only make sense together. Each merges to
  `main` through its own pull request once it is reviewed and CI is green, and is deleted
  on merge. Prefer several small pull requests to one large one: a reviewer can keep up
  with them, a finding on one does not hold up the rest, and an outside contributor's
  pull request against `main` does not collide with a long-running branch.
- **Work prepared elsewhere arrives the same way**: as a branch based on the current
  `main` and a pull request, so that whatever was merged meanwhile, outside contributions
  included, is kept. A publish branch built by `tools/publish_tree.py` replaces the whole
  tree, so the tool refuses to build while `main` has commits the release tree has not taken
  in, or when the tree would undo a change the upstream branch made since the last release
  published there (check 3b; see "Pre-flight before
  publishing a release").
- **Release branches `vX.Y`** are created when a minor release `vX.Y.0` is tagged on
  `main` ([GOVERNANCE.md](../GOVERNANCE.md), Branching and Tags). Sub-minor releases of
  that line are made on that branch: a fix lands on `main` first and is cherry-picked to
  `vX.Y`, which is then tagged `vX.Y.1`, `vX.Y.2`, and so on.

**Version numbers are applied only to releases.** No branch is named after the version it
is expected to become, and nothing during development changes the version: the three
version sites (`swi3s_studio/__init__.py::__version__`, `pyproject.toml::version`,
`swi3s_studio/swviz/version.py::APP_VERSION`) keep the last release's number until the
release commit sets the new one. The number follows from what the release contains
([GOVERNANCE.md](../GOVERNANCE.md), Version Numbering): any new user-visible
functionality makes it a minor release, and a sub-minor release carries fixes only.

**A development build names its commit.** Run from a checkout past the release tag, the
window title, About and the Timing results export show the release number with the commits
since its tag and the commit: `3.3.0+12 (1a2b3c4)`, and `, modified` while tracked files
differ from it (`swi3s_studio/build_id.py`, from `git describe`). At the tag they show the
release number alone, or `3.3.0 (1a2b3c4, modified)` with tracked files changed; in an
installed package or a bundle they show the release number alone. Nothing in the tree
changes for it.

### What the repository holds

**Push only the files the application needs.** The repository holds the application, the
code that builds, tests and publishes it, and the documentation for using, building and
contributing to it.

- Analysis write-ups, review documents, typeset papers, scratch work and generated reports
  stay in the maintainer's own notes, outside the repository. The maintainers' tier is the one
  tracked exception; `tools/publish_tree.py` prunes it from the published tree.
- A tracked file that needs a result from those documents states the result or names the
  code that computes it.

`tests/test_publish_tiers.py` rejects tracked document formats (PDF, LaTeX, office and
notebook files).

### A pushed branch is a checkpoint, not a release

Pushing a branch, opening a pull request for it, and merging it to `main` are all
checkpoints. A release happens once, at the end, and is the only one of these that sets a
version or creates a tag:

| | when | what runs | what moves |
|---|---|---|---|
| **local commit** | continuously | the gate (`bash tests/gate.sh`) | nothing outside this machine |
| **branch push / pull request** | whenever convenient | CI on each push to an open pull request, and the gate before review | the work branch. **No version change, no tag.** |
| **merge** | when reviewed and green | CI | `main` |
| **release** | once, at the end | the gate **and both test guests** | the version, the notes file, one signed tag |

Two rules:

- **The version changes only in the release commit.** Release notes for the next release
  collect in `docs/releases/next.md`, titled `(in development)`. The release commit sets
  the version, renames the notes file to `vX.Y.Z.md` and finalises its title.
  `tests/test_release_gate.py` pins the three version sites to each other.
- **Tag once, at the end, and never move or delete it.** The tag is the last step after the
  guests are green, not a by-product of merging. An annotation that turns out to be wrong
  stays as it is; the correction goes in the release notes or the next release. If a
  checkpoint needs a name — a build handed to someone, a bisect anchor — use a pre-release
  tag (`vX.Y.Z-rc1`), which the next one supersedes.

## CI (`.github/workflows/ci.yml`)

**Where it runs:** on **this repository**, where Actions is enabled.

Jobs (on every push to `main` or a `vX.Y` release branch, and on every PR; a work branch
without a pull request runs by hand, through the workflow's `workflow_dispatch`). Every job but `package` installs
`requirements-dev.txt`, the one list of what testing needs; a job does not name packages of
its own, but for the psutil the `package` job installs for the smoke tool's interpreter
(`tests/test_release_gate.py` checks this).

- **`core`** — builds the native core and runs the full pytest suite (goldens included)
  once, on the reference configuration, ubuntu 3.14, under coverage, in three shards:
  `tools/ci_shard.py` splits the test files by name, each shard runs its files, and together
  they run every test once. Excludes perf. Coverage measures through `sys.monitoring` there
  (`COVERAGE_CORE=sysmon`), and each shard keeps its coverage data as an artifact.
- **`coverage`** — after the shards, combines their coverage data and fails below 82 %.
- **`platform`** — the platform scope, `-m "(gui or platform or smoke) and not perf"`, the
  expression the guest gate runs (`tools/gate.py`, `_GUEST_SCOPE`), on every other
  configuration: ubuntu (3.11/3.12/3.13), windows (3.12 **and 3.14**) and macos (3.12). A `core`
  test reads the same source on every platform, so it runs once, in the `core` job, and
  the `smoke` files (`tests/conftest.py`, `CORE_SMOKE`) check that each interpreter still
  decodes, replays registers, times and parses. `tests/test_release_gate.py` holds the
  expression equal to the guest gate's and the `core` job unnarrowed. The term diagram's
  sweeps are trimmed there as on a guest (`docs/TESTING.md` §1.1).
- **`perf`** — the perf-regression gate (`-m perf`) on one consistent runner.
- **`package`** — `tools/package_smoke.py`, on ubuntu and windows: a clean venv, `./native`
  and the app installed into it, `swi3s-studio-cli` run from outside the checkout, and the
  `share/swi3s-studio` data files checked. It installs through pip, not from
  `requirements-dev.txt`; the runner's interpreter first gets psutil alone, at
  `requirements.txt`'s pin, because the tool runs its children through `tools/proctree.py`.
  The job's check names are `installed package ubuntu-latest` and `installed package
  windows-latest`; a branch-protection rule lists both full check names, because a rule
  naming `installed package` matches neither.
- **`lint`** — `ruff`, the structural leak scan (`tools/leak_scan.py`, without the site
  patterns) and the `mypy` non-regression gate, with mypy pinned in
  `requirements-dev.txt` to the version `tools/mypy_baseline.json` records so the ratchet
  compares. **Blocking**: a ruff finding, a leak, a
  mypy regression, mypy failing to run, or a NOT COMPARABLE result fails the job.

### Neither gate subsumes the other — run both

CI and the hand-run gate cover different things:

| | CI | `tools/gate.py` |
|---|---|---|
| pytest, perf gate | ✅ (the whole suite on ubuntu 3.14, the platform scope on 6 more configs) | ✅ (macOS, Windows and Linux; the full 3.11–3.15 matrix runs nightly, not as a tag requirement) |
| ruff, mypy | ✅ | ✅ (not `--guest`) |
| runs on every push and PR | ✅ | ❌ (by hand: each commit, each batch on the guests, each release) |
| coverage floor (82 %, lines and branches) | ✅ | ❌ |
| each test file in a process of its own | ❌ | ✅ |
| single-process run: the `gui` tests in one process, under the stage's own cap | ❌ (`pytest -n auto --dist loadfile` spreads files over xdist workers) | ✅ (`--release`) |
| leak scan | ✅ (structural patterns only; the local gate adds the site patterns) | ✅ |
| installed package: `tools/package_smoke.py` builds a clean venv, installs `./native` and the app, runs `swi3s-studio-cli -c <config> -o <model>` from outside the checkout, checks the `share/swi3s-studio` data files and that the register map, demo workspaces and register-map library resolve under `share/swi3s-studio` and the UI icons are installed beside `swi3s_studio.ui` | ✅ | ❌ |
| native core coverage | ❌ | ✅ (`--release`, where clang's tools are) |
| exception paths: every `except` handler and `raise` in a function changed since the previous release tag is executed by a test (`tools/exception_paths.py`) | ❌ | ✅ (`--release`, on the development machine) |
| diagram cover: the platform scope reaches every branch of `ui/timing_diagram.py` and `ui/inequality_diagram.py` the full sweep reaches (`tools/diagram_cover.py`) | ❌ | ✅ (`--release`, on the development machine) |
| stale-ABI assertion | ❌ | ✅ |
| the tests that read the release tags (the native-change-since-the-release ABI assertion, and the notes kept for every earlier release): CI's checkout is shallow and holds no tags, so they skip or check only 3.0.17 | ❌ | ✅ |

The **release gate is `tools/gate.py`, run by hand**: on the development machine (checklist
step 2), on both test guests, Windows and Linux (step 3), and on the development machine again
at the release commit (step 4).
A tag requires the release gate on each guest as step 3 states: Windows on Python 3.14, Linux on
one of 3.11–3.13. The gate matrix, which runs the gate on every Python from 3.11 to 3.15 on all
three platforms, runs nightly on the gate machine and is not a tag requirement. CI is a second,
differently-shaped net — useful, not sufficient.

Every action in `ci.yml` and `cla.yml` is pinned to a full commit SHA with its version in a
trailing comment. Nothing updates the pins: at each release, for each action, resolve its
newest release tag to a commit (`git ls-remote --tags https://github.com/<owner>/<action>
'refs/tags/<tag>^{}'`, or the tag itself when it has no peeled entry) and replace the SHA and
the version comment together. `tests/test_tooling_config.py` checks that each `uses:` in
every file under `.github/workflows` is a 40-hex commit.

## Running tests locally

`bash tools/setup_dev.sh` (macOS / Linux) or `.\tools\setup_dev.ps1` (Windows) installs
`requirements-dev.txt` and builds the decode core into the venv `run.sh` / `run.ps1` use, and
prints that venv's activate command; `--test` / `-Test` then runs the functional suite.
The gate runs `$PYTHON` (`$env:PYTHON` on Windows), else the interpreter on the path (on Windows, `.venv\Scripts\python.exe` first), so
activate that venv or set `PYTHON=<venv python> bash tests/gate.sh` (`$env:PYTHON = "<venv python>"; .\tests\gate.ps1`).

```bash
python3 tools/changed_tests.py --run  # the test files your change touches, in parallel
python3 -m pytest -q -n auto --dist loadfile  # full functional suite (-m "not perf" is the default)
python3 -m pytest -m perf -q          # perf gate, in its own process
bash tests/run_all.sh                 # per-suite pass/fail summary (--verbose: test counts)
```

Every tool under `tools/` that runs as `outcome.tool_main` exits 0 when it passed, 1 when it
found a problem, 2 when it could not run (a crash included, or an interpreter without psutil)
and 3 when it has no result; the gate's own statuses are 0, 1 and 3, and 2 for a bad command
line or an interpreter without psutil.

The runner and CI run the same tests. `run_all.sh` is a wrapper over the gate's suite check
(`tools/gate.py --only suite`): one process per file, several at once, so you get per-suite
results and a teardown crash can't be masked by whichever suites shared a process.
`tests/test_collection.py` fails the build if any test file collects zero tests. Warnings
from our own code are errors, and a test that opens an unpatched modal dialog fails rather
than hangs; see `docs/TESTING.md` §8.

`tests/conftest.py` sets the offscreen Qt platform, a short demo, and a test-scoped
QSettings identity. After editing `native/`, rebuild the core you import (below). The ABI
check catches a stale core only when the edit bumped `score_abi`; otherwise the tests silently
run the previous build, and `changed_tests.py` does not rebuild it. There are two builds, and
under `PYTHONPATH=.` the first one wins:

- `bash native/build_local.sh` writes `swi3score*.so` at the checkout's root. The gate's
  Unix build is this one, so after a gate run the root module exists, and the tests, the
  manual recipe and `./run.sh` (which all put the checkout first on the path) import it.
- `python3 -m pip install --force-reinstall --no-deps ./native` installs into the active
  environment (`./run.sh --rebuild` does this for its venv). pip rebuilds a local directory
  on every install, even at the same package version, so a plain install rebuilds it too.

Rebuild the one you import: `python3 -c 'import swi3score; print(swi3score.__file__)'` from
the checkout's root names it. If the root module exists, rebuild it with `build_local.sh`,
or delete it to use the installed one.

## Writing code

These rules apply to every change, however small.

### Use the module that owns the idiom

Each of the idioms below has exactly one implementation. Write a change through it, never around
it. A structural test refuses, outside that module, the forms the row's last column names, as
far as the row states; each test names today's remaining sites on its exemption list, and a new
site fails it.

| to do this | use | the structural test refuses |
|---|---|---|
| read a number or text from a file or a saved document | `swi3s_studio.untrusted` (`loads`, `whole`, `whole_text`, `flag`, `shown`) | `json.load`/`json.loads` on file text; a number read (`int()`, `float()`, `round()`, `math.floor()`, `operator.index()`) or a truth read (`bool()`, a test, `any()`) of a value of a JSON document read from a file, text narrowed by `isinstance(v, str)` included (a CSV cell and a settings store are not followed) |
| write a file | `swi3s_studio.fsutil.write_whole` | a call that opens or creates a file for writing: `open`, `fdopen` or `Path.open` in a writing mode, `os.open` with a writing flag, `FileIO`, `ZipFile`, a writing `memmap`, `write_text`, `write_bytes`, `write_table`, `tofile`, `shutil.copy*`, a move or rename, a temporary file; a scratch file is listed as such until `fsutil.Scratch` owns it |
| read a path a user saved, or find a moved file | `swi3s_studio.paths` (`writer_flavour`, `resolve_saved`, `relocate`) | `os.path`, `ntpath`, `posixpath`, a `pathlib` class or a path's `/` applied to a value of a JSON document read from a file |
| start a child process from a tool | `tools/proctree.py` (`run`, `interruptible`) | a `subprocess` call, `os.system`, `os.spawn*` or `os.exec*` in a tool, but in the tools the test names as starting their children themselves |
| end a tool or a gate check | `tools/outcome.py` (`from_exit`, `verdict`, `tool_main`) | a tool's `__main__` block that ends through neither `outcome.tool_main` nor `proctree.interruptible` |

The structural tests are `tests/test_paved_roads.py` (`untrusted`, `write_whole`, `paths`) and
`tests/test_proctree.py` (`proctree`, and each tool's `__main__` block ending through
`outcome.tool_main` or `proctree.interruptible`). A step that adds a module of this kind adds
its row here and its structural test.

### Check at the boundary, trust inside

- **Read each external value once, where it enters, into a typed value.** External values are
  values from a file, a saved document, the command line, an environment variable or a child
  process. A value that cannot be read is left out with an import note (see "Importers report what
  they did not read") or refused with a named error.
- **Inside, rely on the type.** Assert an invariant where breaking it would be a programming error.
  Do not re-check a value the boundary already checked.
- **Never swallow an error.** Do not write a bare `except` or an `except Exception` that continues
  silently. A handler names what failed and either reports it or re-raises it.
  `tests/test_broad_handlers.py` refuses a new silent broad handler.
- **No in-band sentinels.** Represent "absent", "not yet known" or "the Manager" with a type or a
  named constant, not with `-1`, `0` or `""` in a field that also holds real values.

### Write the contract before the code, for anything over an open input

A parser, a detector, a heuristic, or any function whose input is not a small closed set starts
from a contract:
- the input's dimensions, by name (for example: rate × timestamp format × lead-in × burst length);
- what is in scope and what is not, stated in the module's docstring;
- the oracle: a generated test over those dimensions, with its expected outcome. Where the input
  cannot decide, the expected outcome is "ambiguous → warn".

Prefer a design that closes the class over one that lists its members:
- normalise, then match;
- constrain the input the tree may use, and lint the rest;
- an exact algorithm rather than a heuristic;
- report the ambiguity rather than guess.

A function that has needed two earlier fixes is not patched a third time. It gets a contract and a
redesign, or an explicit descope in its docstring.

### Test the family, not the case

- **Every fix comes with a test that fails without it.** Revert the fix once and see the test fail.
- **A test for a function over input generates its inputs** along the contract's dimensions,
  either exhaustively over a small alphabet or randomly with a fixed seed. It does not list the
  reported cases. Reuse the standing harnesses:
  - `tests/hostile_values.py`: values a saved document can hold;
  - `tests/fault_fs.py`: a file-system error at each step of a write it names (`FAULTS`);
  - `tests/path_forms.py`: each system's path forms;
  - `tests/roundtrip.py`: write, then read back, and compare;
  - `tests/proc_shapes.py`: process trees a tool can leave;
  - `tests/dep_graphs.py`: generated checkouts for test selection.
- **Test the behaviour, not the implementation.** A test that walks the source for function names,
  or compares a function's output with the same function, is not a test of the behaviour.
- **Execute each exception path you write or change in a test.** A file error is driven with
  `tests/fault_fs.py`; other failures by injecting the exception at the call that raises it. The release gate's `exception-paths` check
  (`tools/exception_paths.py`) reports a handler or `raise` in a changed function that no test
  executes, and an empty scope is no result; a review runs it by name over the change it
  reviews (`tools/gate.py --only exception-paths --base REF`). A broad handler
  (`except Exception`) names what it catches and reports it; `tests/test_broad_handlers.py`
  refuses a new silent one.
- **Test the bounds of each declared limit.** A limit table is the oracle: for every reader and
  setter that uses a limit, generate the minimum, the maximum, one past each end, zero, empty, a
  huge value and the wrong type.
- **Prefer a relation to a hand-written expected value** where one exists:
  - decoding a cut capture equals decoding the whole capture after the cut;
  - save followed by load is the identity;
  - export followed by import is the identity;
  - scaling the rate scales the times.
- **Give a reader of a user file a size limit, and a perf case at that limit.** The case reads
  hostile shapes generated over the format's alphabet, and its ceiling bounds the time to linear in
  the size (see "Performance").

### Keep the change small and the code smaller

- Prefer extending a shared module to writing a local helper. A second copy of a rule is a defect.
- An interface lands with its first caller. Do not add code for a later change.
- Do not add a new special case to a function that already enumerates cases. That function takes
  the contract path above.
- A change states its net product, tooling and test line counts, and what any growth buys:
  correctness, maintainability or performance.

## Performance

- Hot paths are guarded by **wall-clock ceilings** in `tests/test_perf.py` (marked
  `perf`). They are *cliff detectors*, not micro-benchmarks: they catch a change in
  complexity, not a constant-factor difference between machines.
- **Each ceiling is written for the reference machine** (the one `tests/perf_reference.json`
  names) **and names its workload kind**: `ceiling(seconds, kind=...)` multiplies it by this
  machine's speed factor for that kind, `max(1, measured / reference)`. The kinds are
  `perf_scale.KINDS`: `compute` (Python and NumPy work over existing data, the native core,
  Qt) and `allocation` (building and freeing millions of small Python objects). Each kind
  has a calibration workload of its own, under 0.5 s on the reference machine and importing
  no application code; `measured` is its median of 5 runs, taken once per perf session, and
  `reference` that median recorded on the reference machine.
- Give a new ceiling the kind its timed code spends its time on, and list the case under
  that kind in `test_perf.py`'s docstring. A ceiling with no kind, or one `KINDS` does not
  define, is an error, and a test checks the docstring's list against the code. No platform
  name decides a ceiling; the machine reaches it only as a measured factor.
- The structural scans of `test_perf.py` and `perf_scale.py` (a literal ceiling, a platform
  name or probe) see the forms their docstrings list and state the forms they do not see.
  The guest gate's perf stage, which runs each ceiling on Windows and Linux, is the
  authority on a ceiling that does not scale.
- A factor is never below 1, so no ceiling is tightened on a faster machine. The floor does
  not stop a ceiling from loosening: the factor varies between sessions on one machine, the
  reference machine included, by more than the code under test moves with it. A ceiling
  therefore has headroom for that variation. `perf margins` prints each kind's factor, and a reference
  recorded under another interpreter series is reported there and as a warning.
- The ceilings stay cliff detectors. They do not catch a uniform constant-factor slowdown of
  a workload on a machine that is slow at that kind: the factor absorbs it there, and only
  the reference machine sees it.
- A shared CI runner's ceilings are values of their own (`shared_runner_s`), taken unscaled
  through the same function.
- Re-record the reference on a quiet reference machine after changing a calibration
  workload (and its version in `KINDS`): `python tests/perf_scale.py --record`; on a new
  reference machine, add `--new-machine`. `--record` tells machines apart by operating system
  and architecture alone, so another machine of the same operating system and architecture
  records without being refused: record on the reference machine itself.
  `python tests/perf_scale.py` prints this machine's factors.
- When you optimize (or touch) a hot path, add/adjust a ceiling so the win is defended.
  For a **per-interaction** op (cursor move / toggle / re-decode), drive the ceiling with
  a large synthetic capture (`_big_capture()`), not the demo — the demo is too small to
  expose an O(#UIs) scan.
- Capture memory scales with bus *activity* (edge arrays), not duration x sample rate —
  keep it that way; prefer windowed/on-demand work over full-capture materialization.
- Work scales with what is active, not with capture duration. Anything a user waits on
  shows progress, and heavy work runs off the GUI thread with a placeholder and a
  token-guarded result.
- Before a release, profile each interaction on a large real capture, then look at the
  screenshots check's contact sheet (`build/screenshots/contact_sheet.png`) in both themes
  for clipping, misalignment, unreadable tab text and the empty and bring-up states.

| Interaction | Budget (guidance) | If it cannot meet it |
|---|---|---|
| Cursor move / settle → visible panes | < 100 ms | window or lazy-load the pane; defer hidden tabs |
| Show Toggles / pane switch | < 150 ms | windowed render, cache per capture |
| Persistence / region summary | < 100 ms cached | worker thread on a miss |
| Re-decode (SSP / override / CSV / scrambler) | progress, off the GUI thread | never block the GUI thread |
| Open capture | progress, off the GUI thread | the async load worker |

## Code review

Every change is reviewed before it lands, by a reviewer who did not write it and does not see the
author's reasoning. The depth of review follows the risk of what the change touches.

| a change that touches… | review |
|---|---|
| input from a file or a user, a file write, a path, a child process, threads or object lifetimes, native code, a documented claim, or a shared module from "Writing code" | a **gate review** of the diff and a separate **cousin hunt** that tries to break the changed functions on neighbouring inputs; both run their findings as probes |
| any other code | a **diff review** with a probe for each finding |
| docs only | a **claims and prose read**: every number, list, "every" or "any" is backed by a named test, and the text follows "Write the RULE, not the story" |

For every review:
1. **Report the declared gates' state first.** State whether `bash tests/gate.sh` and the
   exception-paths check (`python3 tools/gate.py --only exception-paths`) pass at the reviewed
   commit. A red declared gate blocks the review.
2. **Apply the probe methods for the code touched:**
   - round trips of every field at its edge values;
   - failure injection on every write;
   - hostile input at the size limit;
   - render rather than compute;
   - focus and order of user actions;
   - mutation of our own checkers;
   - the platforms the code names.
3. **A finding needs a probe or a precise code citation.** Without one, it is a question.
4. **Trace every writer of the state a change touches.** For each field the change reads or
   writes, list everything that writes it. Check that each writer keeps whatever is derived from it
   current: a range computed from it, a memo keyed on it, a model built from it.
   `tests/window_checks.py` recomputes that derived state for any test to compare.
5. **Make each stage fail.** For a pipeline with callbacks, check that every request still ends,
   once, when any stage raises. `tests/test_load_queue_settles.py` is the pattern.
6. **Name the correct side** of any disagreement (spec, guide or code), and why.

**A change lands when its review finds no high or medium in the diff.** Lows are fixed or entered
in the backlog by name. A finding goes back to the change's author, who fixes its class, not its
case.

Before a release, the release candidate gets an **audit**: a blind, probe-mode review of every
area, run by fresh reviewers. Its highs block the tag. Its mediums and lows enter the backlog by
severity.

## Mechanical sweeps (auto-fixers, formatters, bulk renames)

A sweep is not a normal change: it is large, looks cosmetic, and green tests prove less
than they appear to. Rules:

- **Land sweeps at the START of a cycle, never in a release commit.** A release tree should
  not mix feature work with mechanical churn, and a reviewer cannot see the former through
  the latter.
- **Prove behaviour preservation, don't assert it.** Compare the parsed AST before/after for
  every changed file. Where an AST legitimately differs (isort reorders statements), say so
  and account for it. For "whitespace only" claims, prove it: re-apply just that whitespace
  to the old source and show the ASTs then match.
- **Check the hazard the tests cannot see.** `conftest.py` sets `QT_QPA_PLATFORM` and
  `PYQTGRAPH_QT_LIB` itself, so import reordering that moves an `os.environ` line relative
  to a Qt import passes every test and breaks only the real launch. Grep the diff for moved
  env-var lines and import the real entry points.
- **Never bulk-apply `--unsafe-fixes`.** Ruff flags them unsafe because they can change
  behaviour. Handle each by hand or leave it.
- **Some fixes are wrong.** `app = QApplication(...)` in a test looks unused but keeps the
  object alive — rename to `_app`, don't delete. An `F401` in a package `__init__` may be a
  deliberate re-export. Decide per case; verify with a repo-wide search before removing.
- **The published reference model** (`swviz/models/dataport.py`, `flow_control_port.py`)
  needs the AST proof *and* a zero-comment check — see "The swviz reference model is a
  published spec deliverable" below.
- **Prefer ignoring a style rule to churning the tree for it.** Silence it in
  `[tool.ruff.lint] ignore` with a written rationale rather than hand-editing statements
  across many files.
- **A sweep over PROSE has no test at all — read the result as prose.** The rules above lean
  on the AST and the suite; a comment has neither. A substitution that changes the grammar
  around it therefore ships silently, through a green gate and a green leak scan: a doubled
  article, a dangling object, a pronoun with no antecedent. The scan checks whether a string
  is present, not whether the sentence still parses to a human. So diff the
  swept text and read every changed line, including the lines either side of it, since a
  replacement's fallout usually lands on its neighbour rather than on itself.

## Importers report what they did not read

Every importer of a user file (captures, config / Visualizer CSVs, register maps, workspaces,
Timing Calculator settings) reports each part of its input that it skipped, clamped, masked,
defaulted, truncated, reinterpreted or ignored, through `swi3s_studio.import_notes`:

- **Call `import_notes.warn(import_notes.source_name(path), message)`.** The message says what
  was not read as written and what was used instead. One warning per condition per file,
  summarised: "37 rows with an unparseable timestamp were skipped (first at line 120)".
- **The caller that owns the import collects.** `_LoadWorker` opens `import_notes.collect()`
  on its own thread around each load and re-decode and hands the list back with the session
  (`extras["import_warnings"]`, `session.import_warnings`); a GUI-thread import runs inside
  `MainWindow.reporting_import()`. The window shows each import's warnings once, in a
  non-modal **Import warnings** window, and counts them in the status bar. With no
  collector open, `warn` issues an `ImportIssueWarning`.
- **Warn on the calling thread.** The collector is a `contextvars.ContextVar` and does not
  reach a pool thread; run such work through `contextvars.copy_context().run`, or report
  from the thread that started it.
- **Warn in the load path, not the probe.** The Open Capture dialog's probe estimates; the
  load reports, so a condition is reported once.
- **Native code returns its warnings as strings**: `SwI3sConfig::warnings`, filled by
  `LoadCsvText` and reached through `swi3score.read_config(text).warnings`, re-raised
  through `import_notes` by `visualizer_csv.report_csv_warnings`.
- **A hard failure is still an exception.** A condition the format documents as normal (an
  optional column absent, an earlier workspace without a later key) is not a warning.
- **A new importer, or a new silent case in an existing one, comes with a test** in
  `tests/test_import_warnings_*.py`: an input that triggers it gives the expected warning,
  and a well-formed input gives none.

## Golden tests

`test_visualizer_engine.py` compares `viz_engine.model_json(csv)` to
`tests/visualizer/golden_json/**`. **Never regenerate goldens without a diff review** —
when output changes, explain *why* first.

Three test files are executed directly, each to regenerate its fixture through a flag in
its `__main__`:

```bash
PYTHONPATH=. python3 tests/test_authoring_render_golden.py --regenerate   # the authoring-render golden
PYTHONPATH=. python3 tests/test_filters.py --regenerate           # tests/fixtures/highpass_reference.json (needs SciPy)
PYTHONPATH=. python3 tests/test_timing_vs_reference.py --regenerate  # tests/fixtures/timing_reference.json (needs the reference checkout)
```

The same rule applies to all three: show the regenerated fixture's diff (which fields, old → new)
and wait for review before committing it. Every other suite runs through pytest only (see
[TESTING.md](TESTING.md) §6).

## The swviz reference model is a published spec deliverable

`swi3s_studio/swviz/models/dataport.py` and `flow_control_port.py` are the golden reference
model for the SWI3S transport algorithm, **published in the MIPI specification**. Treat both
as **VENDORED**: they are authored externally, arrive as whole-file drops, and this repository
owns the code path they sit on rather than their contents.

**Do not edit either file without its owners' explicit approval** — not a comment, not a
docstring, not a rename, not a hoist. No local change to them is only local: the next drop
either reverts it silently or has to be reconciled by hand. If a defect really is in the
model, the fix belongs upstream in the incoming drop; raise it, and open a `tech-debt` issue for
it meanwhile. If something needs to change on this side of the boundary, change the
code path around them instead.

Two further rules are enforced by `tests/test_reference_model_clean.py`:

- **No `#` comments, at all.** The spec text is the explanation. Implementation rationale
  goes in `docs/` or in the test that covers the behaviour — never in the deliverable.
- **Keep the module and class docstrings.** They are the documentation form these files do
  use, so the no-comment rule must not be met by deleting docs instead.

If you are about to explain something in one of those two files, that explanation belongs
somewhere else: the commit message or a covering test is where it goes; the
partial-channel-group behaviour is covered by `tests/test_transport_slot_budget.py`.

**What is NOT enforced: the docstrings' content.** This repository owns the code path these
files sit on and not their prose. A docstring that names this codebase (module and test
paths, a comparison to the C++ core, "the engine") is the authors' to change: raise it with
them on the incoming drop, and do not "fix" such a docstring here. Speed is not a goal of
this model either: it carries no hoists that exist only for speed. The partial-channel-group
clamp is not one of them.

## One release, one description

**A release is described ONCE, in `docs/releases/vX.Y.Z.md`, and every consumer reads that
file.** It is the release's changelog entry: write it during the cycle as
`docs/releases/next.md`; renaming it and finalising its title, which drops the
`(in development)` marker, is part of the release commit.

| consumer | how |
|---|---|
| GitHub release | `gh release create vX.Y.Z --verify-tag --latest --notes-file docs/releases/vX.Y.Z.md`, with the bundle archives and `SHA256SUMS` attached (Release checklist, step 6) |
| publish branch commit message | `tools/publish_tree.py <sha> --message-out=<f>` (derived preamble + the file verbatim) |
| pull request body | the same file |
| annotated tag | a one-paragraph summary, a pointer at the file and the signing line — nothing else in it to drift |

Because the file is in the tree:

- it is in the **tagged tree**, so a claim about post-tag work cannot be added without amending
  something reviewable;
- it appears in the release **diff**, and gets read like any other change;
- the **leak scan covers it automatically** as a tracked file — no `--text=` to remember;
- `tests/test_release_gate.py` asserts it exists for the current `__version__`, that its title
  names that version, and that it **references no later version** except under an explicit
  `## Not in this release` heading, which is how a scope correction is recorded;
  `tests/test_publish_sync.py` asserts that an open `next.md` is marked `(in development)`.

`tools/publish_tree.py` refuses to build a tree whose version has no notes file, whose notes
are still marked `(in development)`, or that still carries `next.md`. A `--preview` of an
unfinished cycle describes itself from `next.md`.

**A claim about every case names the test that shows it.** "Each step allows less",
"never", "always", "every": a sentence of that shape is a property, and a property either
has a test or is a guess. When writing one, find the test; if there is none, write it or
narrow the sentence.

**What does NOT go in it:** anything about the publish mechanism. Which files were pruned, what
was grafted and from where, and how the tree relates to the tag are all things the tool knows
for a fact, so it generates that preamble. The notes file is about the software.

## Release checklist

1. Land all planned work and review follow-ups on `main` through their pull requests,
   and keep `docs/releases/next.md` current as you go (see "One release, one description"
   above). For a sub-minor release, cherry-pick the fixes from `main` to `vX.Y`. Refresh the
   action pins in `.github/workflows/ci.yml` and `cla.yml` (see CI, above).
2. **The release gate — one command:**

   ```bash
   bash tests/gate.sh --release          # macOS / Linux
   .\tests\gate.ps1 --release            # Windows (PowerShell)
   python3 tools/test_report.py          # the test report (build/test-report/report.md)
   ```

   Both are thin wrappers around **`tools/gate.py`** — one implementation, so the two
   platforms cannot diverge. It rebuilds the native core and **asserts** `score_abi` against
   `session.py::_REQUIRED_SCORE_ABI`, then runs the suite (each file in its own process,
   several at once), the perf gate, the diagrams' cover check, the single-process run (the `gui`
   tests in one process, under its own cap), the exception-paths check, ruff, the mypy ratchet, the leak scan, the screenshots check and the
   native core's coverage — aggregating failures so you
   see all of them, not just the first, and printing each check's time. Exit 0 is the gate.
   Without `--release` it is the commit gate, which leaves out the diagram cover check, the
   single-process run, the exception-paths check and the native coverage; the stages, their
   budgets and the time limit on a test file are `docs/TESTING.md` §1.1.
   `tools/test_report.py` reruns the suite with per-test coverage and writes the coverage,
   redundancy, fragility and durations report; read it before tagging.

   **The screenshots check** (`tools/screenshots.py`) renders the Bus Visualizer, Timing
   Calculator and Bus Analyzer, and the Filter Expression, Open Capture, Export Capture, Export
   Audio, Preferences and Devices dialogs, in light and dark, each
   started in a theme and each switched live, on the platform's own windowing system and style. It fails on a window drawn in the
   other theme's background, text under 3:1 contrast (or not drawn at all), and a button,
   label or entry narrower than its text. A live switch to a theme must leave every entry and
   button with the background tone it has in a window started in that theme; a widget styled
   only at creation fails as "THEME not re-applied". `build/screenshots/report.txt` lists every
   finding. Its contact sheet, `build/screenshots/contact_sheet.png`, is the gate's visual
   review: look at it on every platform before
   tagging, since the checks cannot see a layout that is merely wrong. With no display (a
   Linux shell) it checks the offscreen platform and lists the native style as NOT RUN HERE.

   `tools/build_overrides.py` is the one definition of the build-override variables (`SWI3S_NATIVE_OUT`,
   `SWI3S_NATIVE_FLAGS`) that `gate.py` and `publish_tree.py` remove before they build the core.

   If you extend the gate, extend `tools/gate.py`, never a wrapper: the wrappers are
   per-platform, and `native/build_local.sh` is a Unix compile path (Windows builds through
   pip/MSVC).

   **`NOT RUN HERE` in the summary is not a pass.** The mypy ratchet runs mypy with
   `--no-site-packages`, so its count depends only on the source and the mypy version, which
   the baseline records (`env` in `tools/mypy_baseline.json`). With any other mypy version
   the step reports NOT COMPARABLE and the gate lists it here. Install the recorded version,
   or re-baseline deliberately (`python3 tools/mypy_gate.py --update`) and pin the new
   version in `requirements-dev.txt`. The leak scan's site-specific half is NOT RUN when
   `$SWI3S_LEAK_PATTERNS` is unset or names a file holding no patterns. A mypy run that
   stopped on a blocking error (a syntax error; mypy says "errors prevented further
   checking") is reported as "mypy could not run", never as a pass.

   That does not leave the guests' code paths unchecked. The ratchet runs mypy once per
   supported platform (`--platform darwin`, `linux`, `win32`) wherever it runs, and compares
   each platform's per-file counts with that platform's counts in the baseline
   (`per_platform` in tools/mypy_baseline.json), so a Windows-only branch is type-checked on
   the Mac and a rise on one platform fails even where another platform counts more. A guest
   compares against the baseline when it has the recorded mypy version installed.

   **The advisory mypy run.** The gate also runs mypy with site-packages (`mypy-typed`), so
   numpy's and PySide6's installed types apply, and prints its error count under `ADVISORY` in
   the summary. It is not a gate: it never fails the run, is not a regression check, and says
   `could not run` where it cannot. It does not affect the ratchet's baseline or counts
   (docs/TESTING.md §1.1).

   The gate lives in that script, not in this list. `tests/test_release_gate.py` fails the
   build if `ci.yml` declares a check `tools/gate.py` does not run.

   **A green CI is not a green gate.** CI runs on this repository, without a process of
   its own per test file or the stale-ABI assertion; the gate runs only where it is run by hand
   (here and on the two guests of step 3), not on every push. Run both.
3. **Run the release gate on the test VMs, BEFORE tagging.** Not after, and not "if there
   is time". Dialog layout follows each platform's font metrics, so a defect on one guest can
   be invisible on macOS. A guest runs `tools/gate.py --release --on-guest`, leaving the single-process
   run, the native coverage and the diagram cover check to step 2. The per-batch scope, `--guest`, is
   `docs/TESTING.md` §1.1, and a run at that scope is not this step.

   **Run both guests at once, and read each verdict.** A guest that was not run is
   UNTESTED, which is not a pass — the same principle as `NOT RUN HERE`. A guest is a
   separate machine that is not a git checkout: put the exact tree being tagged on it
   (`git archive <sha>`), extracted beside the working copy rather than over it. The tag
   requires Windows on a 3.14 venv and Linux on one venv of 3.11, 3.12 or 3.13; the other
   Pythons of 3.11–3.15 are covered by the nightly matrix, not by this step.

   **When a re-run is required, and when it is not.** Gate the commit you will tag. If
   something changes after that run, re-run it when the change touches anything the guest
   would **execute or import** — product code, tests, tooling the gate calls, CI config,
   packaging. PROSE does not earn a cycle, wherever it lives: what a documentation change can
   break is a leak or a tier violation, and both are checked on the machine you are sitting
   at, not by a second platform. Note the delta in the release notes instead.

   **The release commit does not need a new guest run** when the guests gated its parent and
   it changes only the version sites, the bundled examples' `AppVersion`, the notes file and
   the README's Releases section. None of these behaves differently on another platform, and
   the gate on the development machine runs every check that reads them. Anything else in the
   release commit needs the guests again.

   **A simulated font is not this step.** Scaling the application font locally can reproduce
   a layout defect, but a point size is not a width.

   **Review the three contact sheets.** Fetch each guest's `build/screenshots/` into
   `build/screenshots/<platform>-<sha>/` on the development machine; with the Mac's own
   `build/screenshots/`, that is every mode in both themes on all three platforms. Look at all
   three before tagging.
4. Make the release commit, through a pull request to `main` (or to `vX.Y` for a
   sub-minor release): choose the number (see Branch model), set it in the three version
   sites, rename `docs/releases/next.md` to `vX.Y.Z.md`, and finalise its title. For a new
   minor version, also update the README's Releases section, which names the minor version
   that receives fixes. **Only when
   the cycle is finished** — every push and merge before it is a checkpoint, not a release
   (see "A pushed branch is a checkpoint, not a release" under Branch model). Steps 4-6 are
   one event at the end, not a habit.

   **Run the release gate of step 2 again on the release commit, on the development machine,
   before tagging** (`bash tests/gate.sh --release` / `.\tests\gate.ps1 --release`). It is
   the run that reads the version sites and the notes file, and the one the guests' exception
   in step 3 relies on.
5. Tag **once**, at the end: annotated `vX.Y.Z` on the release commit (GPG-signed, as
   [GOVERNANCE.md](../GOVERNANCE.md) requires). For a new minor release, create the `vX.Y`
   branch from the tag at the same time. Push the tag before step 6.
   If signing fails with `gpg: signing failed: No agent running`, start the agent with
   `gpgconf --launch gpg-agent` and retry — do NOT fall back to an unsigned tag.

   **Keep the annotation to a one-paragraph summary, a pointer at `docs/releases/vX.Y.Z.md` and the signing line.** It is the
   one description no tool can regenerate, and the tag is never moved or replaced, so the
   annotation cannot be corrected at all. A pointer has nothing in it to drift.
6. Build each platform's bundle from the release commit by [PACKAGING.md](PACKAGING.md) §3 and
   archive it, on each platform from the folder holding `dist/`:

   ```bash
   ditto -c -k --norsrc --keepParent "dist/SWI3S Studio.app" SWI3S-Studio-X.Y.Z-macos-arm64.zip  # macOS
   tar -C dist -czf SWI3S-Studio-X.Y.Z-linux-arm64.tar.gz "SWI3S Studio"                         # Linux
   ```
   ```powershell
   Compress-Archive "dist\SWI3S Studio" SWI3S-Studio-X.Y.Z-windows-arm64.zip                     # Windows
   ```

   With the three archives in one folder, write their checksums and publish the release with
   the archives and `SHA256SUMS` attached:

   ```bash
   shasum -a 256 SWI3S-Studio-X.Y.Z-macos-arm64.zip SWI3S-Studio-X.Y.Z-windows-arm64.zip \
       SWI3S-Studio-X.Y.Z-linux-arm64.tar.gz > SHA256SUMS
   gh release create vX.Y.Z --verify-tag --latest --notes-file docs/releases/vX.Y.Z.md \
       SWI3S-Studio-X.Y.Z-macos-arm64.zip SWI3S-Studio-X.Y.Z-windows-arm64.zip \
       SWI3S-Studio-X.Y.Z-linux-arm64.tar.gz SHA256SUMS
   ```

   `--verify-tag` stops the release object creating a lightweight tag on the branch head. The
   bundles are unsigned. Never a hand-written body — see "One release, one description".
7. **Open a fresh `docs/releases/next.md`** with the `(in development)` marker. Nothing
   else changes: the version stays at the release just made until the next release commit.

### Pre-flight before publishing a release

Two things must hold: the checks are green, and the tree carries nothing that only makes
sense inside the project's development environment.

1. **The gate must be green**, lint included.
2. **Scan the exact tree you will publish for leakage:**

   ```bash
   python3 tools/leak_scan.py            # the working tree: the index's content of every tracked path, its working copy where that differs, and untracked files .gitignore does not exclude
   python3 tools/leak_scan.py <sha>      # a specific commit's tree
   python3 tools/leak_scan.py --tree=<dir>   # a directory that is not a checkout (an exported tree), walked whole
   ```

   It exits 2 for a usage error or an input it cannot read: an unknown option, more than one
   `<sha>`, `--tree=` or `--text=` combined with a `<sha>` (or `--tree=` with `--text=`), a
   directory or file that does not exist, a `<sha>` git cannot resolve (or git missing where a
   `<sha>` is given), any git read that git refuses inside a checkout (the index, the untracked
   files, a blob), a tree with no files, a listed file or a member of one it cannot read
   (a gzip or zip member over 64 MB, encrypted or corrupt), and a `--text=` file holding no
   text. Every file is read in each of its readings: UTF-8, UTF-16 and UTF-32 by byte-order
   mark or by structure, the members of a gzip or zip file, and a binary's strings (runs of
   printable ASCII, and of UTF-16); the summary names each binary read as strings only, and
   each gzip or zip member read so after its container (a member that is itself a gzip or zip
   is not opened and is read as strings). A file whose first 8 KB hold no NUL is read as UTF-8
   and, when a NUL follows, as strings from the byte before it. An escaped byte (`%E9`, `\xe9`) that is no part of a UTF-8 character is
   read as Latin-1, and the scanned tree's path is matched as given and as its real path. Not
   read whole: a name in a script other than ASCII inside a binary's UTF-8 strings, which is
   read up to its first letter outside ASCII, so a home path whose name starts with one is not
   seen at all; or one making up over a quarter of a UTF-16 string inside a binary.
   `tools/name_review.py` exits 2
   for an unknown or malformed option, a `--tree` that is not a directory or holds no files, a
   baseline (`--baseline`) it cannot read, and a file or directory of the tree it cannot read.

   "Leak" is **broader than secrets.** Anything that reveals or depends on the development
   environment is one, because a reader here cannot verify it and should not have to:

   - **Machine and account identifiers** — user names, absolute home paths, host names, lab
     or VM addresses, key file names. A home path is each operating system's home root
     (`/Users/`, `/home/`, a drive's `Users`, `home` or `Documents and Settings`, a network
     share's `<drive>$/Users/`, a WSL distribution's `home/`, and `/usr/home/`, `/var/home/` and
     `/export/home/`) at the start of a path or after what mounts it (`/System/Volumes/Data`, a
     drive as Git Bash, WSL and Cygwin mount it: `/c`, `/mnt/c`, `/cygdrive/c`; a `file:///` URL
     or a `\\?\` long path before a drive), or a `Users`, `home` or `Documents and Settings`
     component of any absolute path (after any mount, a drive's folder or a network share's),
     or a Linux desktop's removable-media root (`/media/`, `/run/media/`), followed by any name
     that is not a placeholder (`$USER`, `${USER}`, `%USERNAME%`, `{user}`); the hosted CI
     account is exempt only as itself, `/home/runner`. Every pattern reads each line as written and decoded (HTML
     references ending in `;`, %-escapes, backslash escapes, invisible characters removed) with
     its separators normalised (`\` as `/`, repeated separators, `/./` and `seg/../`), so a
     spelling cannot hide a match; text built by code is not read.
   - **Infrastructure names** — git hosts, repository names, CI hosts, internal tooling.
   - **Process detail that assumes a second repository** — wording that refers to a release,
     tag or review that happened somewhere the reader cannot see, or branch and tag names
     that do not exist here. Describe what a reader can check in *this* tree instead.
     (Phrase the rule, don't quote the phrases: a document that lists the exact wording it
     forbids will trip the scanner that enforces it.)
   - **Third-party material** — customer or partner names, and capture files that are not
     cleared for release.
   - **Credentials**, of any kind.

   **Write the RULE, not the story.** Tracked files carry WHAT and HOW only: what a module,
   function, field, test or section does, how to use, run, extend or configure it, and the
   rules it must keep. The leak scan cannot see this property of prose; review does.

   - **State constraints as rules.** "Bind both key spellings; the OS delivers Ctrl+Shift+.
     for Ctrl+>." One clause naming the mechanism is enough to stop someone breaking it.
   - **Keep the checkable facts:** spec references, formulas, units, the meaning of a magic
     number, compatibility notes such as "absent from workspaces saved before 3.0.20".
   - **Leave out the why:** history ("used to", "originally", "since 3.0.x"), how a defect
     was found, before/after measurements, rejected alternatives, credits and who asked for
     what. That context goes to the maintainer's local notes, outside both remotes.
   - **Generalise the artifact.** A specific capture filename, a particular machine, a named
     individual's configuration: none of it is verifiable from here, and a capture name may
     be third-party material. (This rule states the categories rather than quoting the
     words — a document that spells out the vocabulary it forbids trips the scanner
     enforcing it.) Say "a 291 MB capture", "a real cold-start capture".

   The same applies to a **release description and a commit message on a published branch**,
   which are usually the FIRST things an outside reader sees. The structural answer is "One
   release, one description" above: the description lives in `docs/releases/vX.Y.Z.md`, so it
   is a tracked file and this scan covers it with no extra step. For anything genuinely
   outside the tree — a pull request comment, a mail — `python3 tools/leak_scan.py --text=<f>`
   scans it.

   The scanner's built-in patterns are structural (private IP addresses of exactly four
   parts, bounded by any character but a letter or digit, so one joined to a word by `_` is
   found; home-directory paths, macOS volume, iCloud Drive and container paths, the absolute path of the scanned tree
   and, with --tree, of the scanner's checkout, OpenSSH's key file names with any suffix and
   a key file named to ssh, scp or sftp by their own option grammar, private-key armour of any
   type and PuTTY key files) so they are safe to publish. Site-specific
   names go in a file named by `$SWI3S_LEAK_PATTERNS`, kept **outside** the repository — a
   published list of the strings you are trying not to publish is itself the leak. An
   exported tree with no `.git` is walked whole, except what its own `.gitignore` excludes;
   the scan prints how many paths it left out. A `.gitignore` using `!` or `**` excludes
   nothing.
3. **Check what this repository will run** — its Actions state and required checks may differ
   from where the work was staged, and a check that is advisory in one place may gate in
   another.
4. **Build the tree with the tool, never by hand:**

   ```bash
   git fetch <publish remote>                 # the graft in step 3 of the tool needs it
   python3 tools/publish_tree.py <sha>        # prune, graft, scan, and run the suite on it
   ```

   **Take in what the publish branch merged first.** Check 3b holds the release tree to
   everything the upstream branch changed since the last release published there. Its base is
   the published tree: the tree of the tag `v<version>` of the newest publish commit reachable
   from the upstream head that is no preview, less the internal tier; the checkout must hold
   that tag. For each path upstream changed since then, the upstream-owned files aside:
   - text is compared word by word; then, where that undoes nothing, the whitespace upstream
     changed between two words the published tree and upstream hold side by side (indentation,
     spacing, a tab, a paragraph split, line ends, the end of the file) is held, whatever else
     the path or the place holds: one the tree left as published is undone, the published
     whitespace back between the same two words beside other changes is a revert, and
     whitespace of the tree's own there is an edit. A word of the tree's own written into or
     beside such a gap makes it an edit unless the tree holds upstream's whitespace beside its
     word. Re-wrapping text upstream did not reformat, and the whitespace beside a word
     upstream wrote or deleted, does not count. Aligning the words of one path takes time
     quadratic in them where the sides differ densely, the stated bound;
   - a place upstream changed that the tree left as published is undone (refused);
   - a place both changed is a conflict: with no word of the tree's own there it is a revert
     (refused); otherwise an edit, listed with the base's, upstream's and the tree's words and
     refused until the tool is re-run with the `--approve-conflicts=<digest>` it prints. The
     digest stands for every word of every side of each place, whatever is printed: a side
     longer than 160 characters is cut on screen, where the listing says so, and upstream's
     words there that the tree does not hold are printed in full. A path holding any undone or
     reverted place is refused whatever else it holds;
   - an upstream change and an edit of the tree's own with no untouched word between them are
     one place of the word comparison, an edit, even where the tree reverts upstream's words
     there (the whitespace comparison can find a loss beside it): a person reads
     upstream's words the tree drops in the listing before approving it. With one untouched
     word or more between them they are two places, and an upstream change the tree left as
     published is undone;
   - a file upstream added or changed in any way, its executable bit alone included, must be
     present: one the tree deleted is a revert. A
     path is present when the release tree's own listing names it letter for letter, whatever
     the file system's case rules answer;
   - a path of the internal tier, or an internal file beside it, that upstream holds is one it
     added, since the published tree has none, and the publish deletes it: it is undone
     (refused), whatever the release's own tier holds at that path;
   - a binary or symlink whose bytes are the published ones again is undone, one the tree
     deleted is a revert, and one holding bytes of its own is an edit;
   - an executable bit upstream set or cleared, or set on a file it added, that the tree holds
     as published again is undone, whatever the content's verdict (not on Windows);
   - a git read the check needs that git refuses (a listing, a blob, the merge), and a file or
     folder of the release tree it cannot read, refuse the check, naming the read.
   A publish whose message lost its mark is not seen, so the base is the release before it: a
   word that publish wrote, rewritten upstream and put back by the tree, is then an edit to
   approve rather than undone. Text a preview landed counts as upstream's until the next
   release's tag; deleting it is undone. The check reads the local upstream ref, which the
   tool does not fetch, and prints the commit and date it compared against.

   With no <sha> the tree is built from HEAD: uncommitted changes are not in it, and the tool
   prints a warning when tracked files have any. Check 5 runs this checkout's
   tools/leak_scan.py on the assembled tree (`--tree=`), so a tree from an older commit is
   scanned with the current patterns. Check 2 finds a path into the internal tier in any
   syntax, spelling and case — the tier's path or an internal file's name, a path that
   resolves into it, a pruned file named below the tier's directory name from anywhere, the
   tier's bare name as a link's whole target, a `file:` URL's path — followed by prose
   punctuation or enclosed in emphasis, and a symlink into it. It reads each line, and the
   whole file as one line three times: with every line break and the blanks around it
   removed, with each replaced by one space, and with each removed but the one before a line
   an attribute's name (`href`, `src`, `action`, `data`, `poster`) opens, which is a space. So a path or link target split over lines, in any markup
   or in prose, is read joined, wherever the breaks fall, when the target opens on the line
   after its link and when a title follows on the next line. A split target that starts or
   ends a line (a Markdown definition's, a reST directive's) is read joined to the text
   before or after it.
   Reading more never hides a reference, so a split path in prose can only add a refusal.
   Check 2's time at most triples when a run of a hostile piece of `_CHECK_2_RUNS` in
   `tests/test_perf.py` doubles in each place of `_CHECK_2_PLACES`. It refuses a file over 4 MiB
   (`CHECK_2_LIMIT`, at least four times the largest tracked file), naming the file, its size
   and the limit, and a gzip or zip file with a member that decodes to more, naming the file
   and the member.

   Set `$SWI3S_LEAK_PATTERNS` first: the tool's leak check fails when the scan ran no
   site-specific patterns, because host, repository and third-party names are only in that
   file. The leak check also fails when the scan read fewer files than the assembled tree
   holds. The suite runs against a native core the tool compiles from the assembled tree's
   own `native/`, in a temporary directory outside the tree (`native/build_local.sh` on macOS
   and Linux; `pip install --target` on Windows, which needs the build requirements from the
   package index). A core that does not build fails the check.

   Publishing is a tree **replacement** onto a repository that has its own history, so a file
   added there by its maintainers is invisible from here and a naive replacement deletes it.

   The rule is **one-directional ownership.** A short declared set of paths belongs upstream;
   this tree does not carry them at all, and the tool grafts them in from the upstream ref.
   Carrying our own copy would be worse than dropping them: dropping shows up in a diff,
   overwriting does not. The tool refuses to build a tree if the upstream ref is unavailable,
   if a declared file is missing there, or if this tree carries a copy of one.

   **It also lists every name the tree would publish for the first time** — each word the
   published tree does not already contain, split out of identifiers, with where it appears —
   and fails until a person has read the list and re-run with the `--approve-names=<digest>`
   it prints. The digest stands for that exact list, so an approval cannot cover a word added
   after it was read. It stands for words, not occurrences: a new use of a word already in the
   approved list does not change it. The review reads file paths and every file as
   tools/leak_scan.py reads it, each line as written and decoded (so a name holding an
   invisible character or an escape is one word), and keeps a letter+digit token whole, so a part number is
   listed as itself, including one made only of hex letters and digits (two or more letters,
   then two or more digits, ten characters at most). A plural, past or -ing form of a
   published word is not listed; -er, -ers, -al and -ly derivations are. A file over 4 MB is
   not read; it is listed by name and SHA-256 to be opened by hand, and the digest approves
   those exact bytes. Read it for companies, people, products and part numbers, codenames and
   hosts. The leak scan cannot do this: it refuses only what someone thought to list. An agent
   preparing a publish must hand the list to the maintainer and wait for the digest.
5. Push the release branch's **content tip** — the last real commit of the release, not a
   merge commit — and never force-push `main`.
6. **Check that the publish branch as pushed is the assembled tree:**

   ```bash
   git fetch <publish remote>
   python3 tools/publish_tree.py <sha> --check-published=<publish remote>/<publish branch>
   ```

   `--check-published` runs check 7 on its own: the tool builds the tree from `<sha>`
   (prune, and graft from `--upstream=<ref>`, `public/main` by default), compares it with
   the pushed branch, and exits 0 only when they are identical. It runs none of the other
   checks (1–6), so it needs no `--approve-names` and does not run the suite. The flag takes
   its ref after `=`; given without one, the tool refuses to run, as it does for an option
   it does not know. Check 7 fails on every file of the pushed branch that is missing from
   the assembled tree, extra to it, holds different bytes, or has a different mode (regular,
   executable or symlink), and on a graft that fails. The assembled tree's modes are the
   ones git records: `<sha>`'s for its own files, the upstream ref's for the grafted ones.
   It lists the first 20 differences and counts the rest. The tree is built with line-end
   conversion off, so it holds the bytes git stores whatever the checkout's
   `core.autocrlf`. Any change the assembled tree needs is a commit on the release branch,
   published from that commit; the assembled tree is never edited by hand.

The published tree is the release tree **minus** the maintainers' tier and **plus** the
upstream-owned layer. Both halves are derivable, so the tag can state the relationship; the
published tree is not byte-identical to what the tag names, and the tag annotation must say
so. Fix anything you find in the NEXT cycle rather than patching the published copy: a tree
that differs from its tag in ways the tag does not state makes both untrustworthy.

## Deferred work

Findings consciously deferred from a review are tracked as issues with the `tech-debt`
label, so they aren't lost between releases and anyone can see what is known and left for
later. A finding from a pull request review that is not fixed in that pull request gets an
issue before the pull request is merged or closed. Pick one strategic item per cycle.
