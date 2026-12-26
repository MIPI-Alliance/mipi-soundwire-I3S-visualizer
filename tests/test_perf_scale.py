"""Perf ceilings scaled per machine and per workload kind (tests/perf_scale.py): each kind's
factor, the floor of 1, a ceiling with no kind refused, the `perf margins` lines, the
reference's checks, the record tool, and the structural scans of tests/test_perf.py and
tests/perf_scale.py, each stating in its docstring the forms it does not see. No wall clock
is asserted: the calibration's measurements are replaced by given values."""
import ast
import json
import pathlib
import random
import re
import sys
import warnings

import conftest
import perf_scale
import pytest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.append(str(_HERE.parent / "tools"))
import pydefs  # noqa: E402

_PERF = _HERE / "test_perf.py"
_SCALE = _HERE / "perf_scale.py"
_REF_S = {"compute": 0.2, "allocation": 0.25}
_REF = {"machine": "reference-os arm64", "python": perf_scale.machine_id()["python"],
        "kinds": {k: {"workload": perf_scale.KINDS[k].version, "seconds": _REF_S[k]}
                  for k in perf_scale.KINDS}}


def _factors(seed: int, n: int, lo: float, hi: float) -> list[float]:
    """`n` factors spread log-uniformly over [lo, hi], with both ends."""
    rng = random.Random(seed)
    return [lo, hi] + [lo * (hi / lo) ** rng.random() for _ in range(n)]


@pytest.fixture
def calibrated(monkeypatch):
    """Make the session's calibration one whose measurement of each kind is the given factor
    times that kind's reference."""
    def make(factors: dict, reference: dict = _REF) -> perf_scale.Calibration:
        measured = {k: reference["kinds"][k]["seconds"] * f for k, f in factors.items()}
        cal = perf_scale.Calibration(measured, json.loads(json.dumps(reference)))
        monkeypatch.setattr(perf_scale, "CALIBRATION", cal)
        return cal
    monkeypatch.setattr(perf_scale, "SHARED_RUNNER", False)
    return make


def test_the_kinds_are_compute_and_allocation():
    assert {"compute", "allocation"} <= set(perf_scale.KINDS)


def test_a_ceiling_is_the_reference_ceiling_times_its_kinds_factor(calibrated):
    rng = random.Random(7)
    compute = _factors(seed=1, n=30, lo=1.0, hi=25.0)
    allocation = _factors(seed=3, n=30, lo=1.0, hi=25.0)
    rng.shuffle(allocation)
    for fc, fa in zip(compute, allocation):
        cal = calibrated({"compute": fc, "allocation": fa})
        assert cal.factor("compute") == pytest.approx(fc)
        assert cal.factor("allocation") == pytest.approx(fa)
        for reference_s in [0.002, 0.35, 15.0] + [rng.uniform(1e-3, 20) for _ in range(5)]:
            assert perf_scale.ceiling(reference_s, kind="compute") == pytest.approx(
                reference_s * fc)
            assert perf_scale.ceiling(reference_s, kind="allocation") == pytest.approx(
                reference_s * fa)
            assert perf_scale.scaled(reference_s, fa) == pytest.approx(reference_s * fa)


def test_one_kinds_factor_does_not_move_another_kinds_ceiling(calibrated):
    calibrated({"compute": 1.0, "allocation": 3.4})
    assert perf_scale.ceiling(6.0, kind="compute") == pytest.approx(6.0)
    assert perf_scale.ceiling(6.0, kind="allocation") == pytest.approx(20.4)
    calibrated({"compute": 2.0, "allocation": 1.0})
    assert perf_scale.ceiling(6.0, kind="compute") == pytest.approx(12.0)
    assert perf_scale.ceiling(6.0, kind="allocation") == pytest.approx(6.0)


def test_a_factor_below_one_is_clamped_to_one(calibrated):
    for low, high in zip(_factors(seed=2, n=40, lo=0.05, hi=0.999),
                         _factors(seed=4, n=40, lo=1.0, hi=9.0)):
        for slow, fast in (("compute", "allocation"), ("allocation", "compute")):
            cal = calibrated({fast: low, slow: high})
            assert cal.factor(fast) == 1.0
            assert cal.factor(slow) == pytest.approx(high)
            assert perf_scale.speed_factor(cal.measured_s[fast], _REF_S[fast]) == 1.0
            assert perf_scale.ceiling(3.0, kind=fast) == 3.0
            assert perf_scale.scaled(3.0, low) == 3.0
            line = next(x for x in cal.summary_lines() if x.startswith(f"speed factor {fast} "))
            assert "the factor is never below 1" in line


@pytest.mark.parametrize("shared_runner", [False, True])
def test_a_ceiling_with_no_kind_is_refused(calibrated, monkeypatch, shared_runner):
    calibrated({"compute": 1.5, "allocation": 2.5})
    monkeypatch.setattr(perf_scale, "SHARED_RUNNER", shared_runner)
    with pytest.raises(TypeError, match="kind"):
        perf_scale.ceiling(1.0)                                     # type: ignore[call-arg]
    with pytest.raises(TypeError, match="kind"):
        perf_scale.ceiling(1.0, shared_runner_s=2.0)                # type: ignore[call-arg]
    for kind in (None, "", "io", "Compute", 1):
        with pytest.raises(ValueError, match="names its workload kind"):
            perf_scale.ceiling(1.0, kind=kind, shared_runner_s=2.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="names its workload kind"):
            perf_scale.CALIBRATION.factor(kind)                     # type: ignore[arg-type]


def test_a_shared_runner_ceiling_is_its_own_value_unscaled(calibrated, monkeypatch):
    calibrated({"compute": 3.0, "allocation": 5.0})
    monkeypatch.setattr(perf_scale, "SHARED_RUNNER", True)
    assert perf_scale.ceiling(1.0, kind="allocation", shared_runner_s=2.0) == 2.0
    assert perf_scale.ceiling(1.0, kind="allocation") == pytest.approx(5.0)
    monkeypatch.setattr(perf_scale, "SHARED_RUNNER", False)
    assert perf_scale.ceiling(1.0, kind="compute", shared_runner_s=2.0) == pytest.approx(3.0)


def test_a_ceiling_without_a_calibration_is_an_error(monkeypatch):
    monkeypatch.setattr(perf_scale, "CALIBRATION", None)
    monkeypatch.setattr(perf_scale, "SHARED_RUNNER", False)
    with pytest.raises(RuntimeError, match="calibrate"):
        perf_scale.ceiling(1.0, kind="compute")


class _Reporter:
    def __init__(self):
        self.lines: list[str] = []

    def section(self, title: str) -> None:
        self.lines.append(f"== {title} ==")

    def write_line(self, line: str) -> None:
        self.lines.append(line)


def test_the_margins_table_shows_each_kinds_factor(calibrated, monkeypatch):
    monkeypatch.setattr(conftest, "_PERF_MARGINS", [])
    calibrated({"compute": 2.5, "allocation": 3.4})
    tr = _Reporter()
    conftest._perf_margins_summary(tr)
    assert tr.lines[0] == "== perf margins =="
    expected = {"compute": "speed factor compute 2.50: calibration 500 ms against 200 ms",
                "allocation": "speed factor allocation 3.40: calibration 850 ms against 250 ms"}
    for kind, start in expected.items():
        assert sum(line.startswith(start) for line in tr.lines) == 1, (kind, tr.lines)
    monkeypatch.setattr(conftest, "_PERF_MARGINS", [("budget", 0.1, 0.2, 0.15, 0.3)])
    tr = _Reporter()
    conftest._perf_margins_summary(tr)
    factors = [i for i, line in enumerate(tr.lines) if line.startswith("speed factor ")]
    budget = next(i for i, line in enumerate(tr.lines) if line.startswith("budget:"))
    assert len(factors) == len(perf_scale.KINDS) and max(factors) < budget


def test_no_margins_table_without_a_calibration_or_a_margin(monkeypatch):
    monkeypatch.setattr(conftest, "_PERF_MARGINS", [])
    monkeypatch.setattr(perf_scale, "CALIBRATION", None)
    tr = _Reporter()
    conftest._perf_margins_summary(tr)
    assert tr.lines == []


def _write(tmp_path, ref: dict) -> pathlib.Path:
    path = tmp_path / "perf_reference.json"
    path.write_text(json.dumps(ref), encoding="utf-8")
    return path


def _measured(kind: str) -> float:
    return {"compute": 0.4, "allocation": 1.0}[kind]


def test_calibrate_measures_every_kind(tmp_path, monkeypatch):
    monkeypatch.setattr(perf_scale, "CALIBRATION", None)
    monkeypatch.setattr(perf_scale, "measure", _measured)
    cal = perf_scale.calibrate(_write(tmp_path, _REF))
    assert perf_scale.CALIBRATION is cal
    assert cal.factor("compute") == pytest.approx(2.0)
    assert cal.factor("allocation") == pytest.approx(4.0)


def test_a_reference_from_another_interpreter_series_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(perf_scale, "CALIBRATION", None)
    monkeypatch.setattr(perf_scale, "measure", _measured)
    path = _write(tmp_path, {**_REF, "python": "CPython 3.99"})
    with pytest.warns(perf_scale.PerfReferenceWarning, match="CPython 3.99"):
        cal = perf_scale.calibrate(path)
    assert perf_scale.CALIBRATION is cal and cal.factor("compute") == pytest.approx(2.0)
    mismatch = [line for line in cal.summary_lines() if line.startswith("REFERENCE MISMATCH")]
    assert len(mismatch) == 1
    assert "CPython 3.99" in mismatch[0] and perf_scale.machine_id()["python"] in mismatch[0]


def test_a_reference_from_the_same_interpreter_series_reports_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(perf_scale, "CALIBRATION", None)
    monkeypatch.setattr(perf_scale, "measure", lambda kind: 0.1)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cal = perf_scale.calibrate(_write(tmp_path, _REF))
    assert cal.mismatches == [] and len(cal.summary_lines()) == len(perf_scale.KINDS)


def _without(ref: dict, *path: str) -> dict:
    ref = json.loads(json.dumps(ref))
    node = ref
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return ref


def _with(ref: dict, value, *path: str) -> dict:
    ref = json.loads(json.dumps(ref))
    node = ref
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return ref


@pytest.mark.parametrize("ref", [
    _without(_REF, "python"),
    _without(_REF, "kinds"),
    _without(_REF, "kinds", "allocation"),
    _with(_REF, {"workload": 1, "seconds": 0.1}, "kinds", "disk"),
    _with(_REF, perf_scale.KINDS["compute"].version + 1, "kinds", "compute", "workload"),
    _without(_REF, "kinds", "allocation", "seconds"),
], ids=["no python", "no kinds", "a kind missing", "an unknown kind", "another workload",
        "no seconds"])
def test_a_reference_that_does_not_match_the_kinds_is_refused(tmp_path, ref):
    with pytest.raises(ValueError, match="re-record"):
        perf_scale.load_reference(_write(tmp_path, ref))


def test_the_contract_states_that_the_floor_stops_tightening_and_not_loosening():
    """A factor varies between sessions on one machine, so the floor of 1 does not keep the
    reference machine's ceilings as written."""
    development = (_HERE.parent / "docs" / "DEVELOPMENT.md").read_text(encoding="utf-8")
    perf_doc = ast.get_docstring(ast.parse(_PERF.read_text(encoding="utf-8"))) or ""
    for name, text in (("perf_scale.py", perf_scale.__doc__ or ""), ("test_perf.py", perf_doc),
                       ("DEVELOPMENT.md", development)):
        flat = " ".join(text.split())
        assert "varies between sessions on one machine" in flat, name
        assert re.search(r"not (stop a ceiling )?from loosening", flat), name
        assert not re.search(r"no ceiling is loosened|Not scaled: the reference machine", flat), name


def test_the_trees_reference_records_every_kind():
    ref = perf_scale.load_reference()
    assert ref["machine"] and ref["python"].startswith("CPython 3.")
    for kind in perf_scale.KINDS:
        assert 0.05 < ref["kinds"][kind]["seconds"] < 0.5, kind


def test_a_measurement_is_the_median_of_five_timed_runs_after_one_untimed_run(monkeypatch):
    durations = iter([100.0, 9.0, 1.0, 4.0, 2.0, 3.0])     # the untimed run first
    clock = [0.0]

    def workload() -> int:
        clock[0] += next(durations)
        return 0

    monkeypatch.setitem(perf_scale.KINDS, "fake", perf_scale.Kind(workload, 1))
    monkeypatch.setattr(perf_scale, "time", type("Clock", (), {
        "perf_counter": staticmethod(lambda: clock[0])}))
    assert perf_scale.RUNS == 5
    assert perf_scale.measure("fake") == 3.0
    assert next(durations, None) is None


@pytest.mark.parametrize("kind", list(perf_scale.KINDS))
def test_each_calibration_workload_is_deterministic(kind):
    spec = perf_scale.KINDS[kind]
    args = spec.setup()
    assert spec.workload(*args) == spec.workload(*args)


_APPLICATION = ("swi3s_studio", "swi3score")


def _application_imports(source: str) -> list[str]:
    """The imports of an application module in `source`, and any import of `importlib` or
    call of `__import__`.

    Declared limits: it does not see a module loaded through `exec`, `runpy`, `sys.modules`
    or a name bound to `__import__` first."""
    found = []
    for n in ast.walk(ast.parse(source)):
        names = ([a.name for a in n.names] if isinstance(n, ast.Import)
                 else [n.module or ""] if isinstance(n, ast.ImportFrom) else [])
        found += [m for m in names if m.split(".")[0] in _APPLICATION + ("importlib",)]
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "__import__":
            found.append("__import__")
    return found


def test_the_import_scan_sees_the_application_importlib_and_dunder_import():
    source = ("import json\nimport swi3score\nfrom swi3s_studio.io import x\n"
              "import importlib\nfrom importlib import import_module\n"
              "def f():\n    import swi3s_studio.timing\n    __import__('swi3score')\n")
    assert _application_imports(source) == ["swi3score", "swi3s_studio.io", "importlib",
                                             "importlib", "swi3s_studio.timing", "__import__"]


def test_the_calibration_imports_no_application_code():
    """A regression in the code under test must not raise a factor: perf_scale.py holds no
    import `_application_imports` sees."""
    assert _application_imports(_SCALE.read_text(encoding="utf-8")) == []


def test_record_writes_every_kind_and_keeps_the_reference_machine(tmp_path, monkeypatch, capsys):
    path = tmp_path / "perf_reference.json"
    monkeypatch.setattr(perf_scale, "REFERENCE_PATH", path)
    monkeypatch.setattr(perf_scale, "measure",
                        lambda kind: {"compute": 0.23456, "allocation": 0.31234}[kind])
    here = {"machine": "reference-os arm64", "python": "CPython 3.11"}
    other = {"machine": "other-os x86_64", "python": "CPython 3.11"}
    monkeypatch.setattr(perf_scale, "machine_id", lambda: here)
    assert perf_scale.main(["--record"]) == 0          # no reference yet: this one becomes it
    recorded = {**here, "kinds": {
        "compute": {"workload": perf_scale.KINDS["compute"].version, "seconds": 0.2346},
        "allocation": {"workload": perf_scale.KINDS["allocation"].version, "seconds": 0.3123}}}
    assert perf_scale.load_reference(path) == recorded
    monkeypatch.setattr(perf_scale, "machine_id", lambda: other)
    assert perf_scale.main(["--record"]) == 2
    assert "reference machine (reference-os arm64)" in capsys.readouterr().err
    assert perf_scale.load_reference(path) == recorded
    assert perf_scale.main(["--record", "--new-machine"]) == 0
    assert perf_scale.load_reference(path)["machine"] == "other-os x86_64"
    for argv in (["--bogus"], ["--new-machine"], ["--record", "--bogus"]):
        assert perf_scale.main(argv) == 2


def test_record_tells_machines_apart_by_operating_system_and_architecture_alone(
        tmp_path, monkeypatch):
    """The stated limit of `--record`: a machine of the reference's operating system and
    architecture is not refused, whatever else differs."""
    path = tmp_path / "perf_reference.json"
    monkeypatch.setattr(perf_scale, "REFERENCE_PATH", path)
    monkeypatch.setattr(perf_scale, "measure", lambda kind: 0.2)
    path.write_text(json.dumps(_REF), encoding="utf-8")
    monkeypatch.setattr(perf_scale, "machine_id",
                        lambda: {"machine": _REF["machine"], "python": "CPython 3.99"})
    assert perf_scale.main(["--record"]) == 0
    doc = " ".join((perf_scale.__doc__ or "").split())
    assert "tells machines apart by those alone" in doc


def _ceiling_calls(tree: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name) and n.func.id == "ceiling"]


def _literal_ceilings(source: str) -> list[int]:
    """The lines of an `assert` holding `<expr> < <number>` whose left side is not `ratio`.

    Declared limits: it does not see another comparison (`assert dt <= 8.0`), a number bound
    to a name first (`worst_ceiling = 0.25`, then `assert worst < worst_ceiling`), or a
    ceiling compared outside an `assert`. The guest gate's perf stage, which runs each
    ceiling on Windows and Linux, is the authority on a ceiling that does not scale."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assert):
            for cmp in ast.walk(node.test):
                if (isinstance(cmp, ast.Compare) and isinstance(cmp.ops[0], ast.Lt)
                        and isinstance(cmp.comparators[0], ast.Constant)
                        and not (isinstance(cmp.left, ast.Name) and cmp.left.id == "ratio")):
                    lines.append(cmp.lineno)
    return lines


def test_the_literal_ceiling_scan_sees_an_assert_less_than_a_number():
    assert _literal_ceilings("assert dt < 8.0\nassert a + b < 2\nassert ratio < 3.0\n"
                             "assert dt < ceiling(8.0, kind='compute')\n") == [1, 2]


def test_test_perf_has_no_literal_ceiling_and_each_ceiling_call_names_a_defined_kind():
    """No `assert` in test_perf.py that `_literal_ceilings` sees, no machine test of the names
    listed, and each call of `ceiling` by that name gives a kind perf_scale defines, as a
    literal. A call through another name (`perf_scale.ceiling`) is not seen."""
    source = _PERF.read_text(encoding="utf-8")
    literal = _literal_ceilings(source)
    assert literal == [], f"test_perf.py lines with a literal ceiling: {literal}"
    for name in ("sys.platform", "GITHUB_ACTIONS", "_SHARED_RUNNER"):
        assert name not in source, f"test_perf.py tests the machine itself: {name}"
    calls = _ceiling_calls(ast.parse(source))
    assert len(calls) >= 20
    kindless = [c.lineno for c in calls
                if not any(k.arg == "kind" and isinstance(k.value, ast.Constant)
                           and k.value.value in perf_scale.KINDS for k in c.keywords)]
    assert kindless == [], f"test_perf.py ceilings with no kind perf_scale defines: {kindless}"


def test_the_contract_lists_each_cases_kind_as_the_code_assigns_it():
    """test_perf.py's docstring names, under each kind, exactly the cases whose ceilings use
    it."""
    tree = ast.parse(_PERF.read_text(encoding="utf-8"))
    used: dict[str, set] = {}
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef):
            for call in _ceiling_calls(fn):
                for k in call.keywords:
                    if k.arg == "kind" and isinstance(k.value, ast.Constant):
                        used.setdefault(k.value.value, set()).add(fn.name)
    doc = ast.get_docstring(tree) or ""
    listed: dict[str, set] = {}
    kind = None
    for line in doc.splitlines():
        head = re.match(r"  - (\w+) \(", line)
        if head:
            kind = head.group(1)
            listed[kind] = set()
        elif kind and line.startswith("    "):
            listed[kind] |= set(re.findall(r"\btest_\w+", line))
        else:
            kind = None
    assert listed == used
    assert set(used) == set(perf_scale.KINDS)


_PLATFORM = re.compile(r"\b(darwin|win32|win64|windows|cygwin|linux|macos)\b", re.IGNORECASE)
_PROBES = {"sys.platform", "os.name", "platform.system", "platform.platform"}


def _platform_names(source: str) -> list[int]:
    """The lines of a string constant other than a docstring naming a platform in a spelling
    `_PLATFORM` lists, and of a probe in `_PROBES` outside `machine_id()`.

    Declared limits: it does not see another spelling or probe (`os.environ["OS"]`,
    `platform.uname().system`, `os.sep`, `os.pathsep`), a platform name built from pieces, or
    a probe reached through an alias. The guest gate's perf stage, which runs each ceiling on
    Windows and Linux, is the authority on a ceiling the machine decides."""
    tree = ast.parse(source)
    owner = pydefs.owners(tree)
    allowed = {id(n) for n in ast.walk(tree) if owner.get(id(n)) == "machine_id"}
    allowed |= {id(body[0].value) for body in [tree.body] + [d.node.body for d in pydefs.defs(tree)]
                if body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)}
    return sorted({n.lineno for n in ast.walk(tree) if id(n) not in allowed and (
        (isinstance(n, ast.Constant) and isinstance(n.value, str) and _PLATFORM.search(n.value))
        or (isinstance(n, ast.Attribute) and ast.unparse(n) in _PROBES))})


@pytest.mark.parametrize("name", ["darwin", "Win32", "win64", "Windows", "cygwin", "linux",
                                  "macOS"])
def test_the_platform_scan_sees_each_listed_spelling(name):
    assert _platform_names(f"x = 1\nif s == {name!r}:\n    pass\n") == [2]


def test_the_platform_scan_skips_a_docstring():
    assert _platform_names('"""linux"""\ndef f():\n    """windows"""\n    return "linux"\n') == [4]


def test_the_platform_scan_sees_a_probe_outside_machine_id_only():
    assert _platform_names("import sys\ndef machine_id():\n    return sys.platform\n"
                           "def scaled():\n    return sys.platform\n") == [5]


@pytest.mark.parametrize("path", [_PERF, _SCALE], ids=lambda p: p.name)
def test_neither_file_names_a_platform_the_scan_sees(path):
    """The machine reaches a ceiling only as a measured factor: no line of test_perf.py or
    perf_scale.py that `_platform_names` sees."""
    found = _platform_names(path.read_text(encoding="utf-8"))
    assert found == [], f"{path.name} lines naming or probing a platform: {found}"
