"""The command-line interface: argument dispatch, and the headless model dump.

`-o/--output` is the batch entry point. Three properties are pinned:

* **`-o` IMPLIES HEADLESS, LITERALLY.** Not "does not show a window" — does not import Qt or the
  UI package at all, so it runs on a build machine. Any module-level Qt import added to
  `app.py` breaks it. Pinned in a subprocess, because sys.modules in THIS process is already
  polluted by the rest of the suite.
* **Each exit code means exactly one thing.** A batch caller branches on them. A usage error
  exits 1, not argparse's default 2, which means "wrote a model, and it contains a bus clash".
* **The batch JSON and the UI's Export are the same bytes.** Both go through
  `viz_engine`/`JSONHandler.save_bus_model`.
"""
from __future__ import annotations

import glob
import io
import json
import os
import pathlib
import subprocess
import sys
import time

import pytest
from conftest import symlink_or_skip

from swi3s_studio import cli, import_notes
from swi3s_studio.model import viz_engine
from swi3s_studio.model.bus_config import BusConfig, Device

pytestmark = [pytest.mark.gui, pytest.mark.platform]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EXAMPLES = sorted(glob.glob(os.path.join(_ROOT, "visualizer_examples", "**", "*.csv"),
                             recursive=True))


# Every subprocess below is bounded: a parsing regression that starts the UI instead of
# exiting would otherwise hang the run rather than fail it (TimeoutExpired fails the test).
_TIMEOUT_S = 180


def _example(*parts):
    return os.path.join(_ROOT, "visualizer_examples", *parts)


# Both configs are NAMED, not searched for, so a corpus change that removes one fails loudly
# instead of quietly testing the wrong thing. Their properties are asserted below rather than
# assumed: "the first config in the corpus" happens to carry a bus clash, and correctly exits 2.
_CLEAN = _example("spec_figures",
                  "PDM_Streams_with_PHY_Tail_Bits_No_Sample_Grouping.csv")
_CLASH = _example("directed_tests", "intentional_errors", "clash_logic_1.csv")       # 14 bus clashes -> exit 2


def _run(*args):
    """Invoke the app as a SUBPROCESS: the exit code is what a caller sees, and the import
    check below needs a clean interpreter."""
    return subprocess.run([sys.executable, "-m", "swi3s_studio.app", *args],
                          cwd=_ROOT, capture_output=True, text=True, timeout=_TIMEOUT_S)


def test_the_fixture_configs_have_the_properties_these_tests_assume():
    """Check the premise. Every test below depends on _CLEAN being clash-free and _CLASH
    carrying a BUS clash (not merely a device clash or a read overlap, which do not gate)."""
    assert len(_EXAMPLES) > 50, f"only {len(_EXAMPLES)} example configs found — corpus missing?"
    for path in (_CLEAN, _CLASH):
        assert os.path.isfile(path), f"{path} is gone; these tests would test nothing"
    clean, _i, _v = viz_engine.build_bus_model(_CLEAN)
    assert not clean.bus_clashes and not clean.warnings.drq_truncation_warnings, (
        f"{os.path.basename(_CLEAN)} is no longer clean — the exit-0 tests need a config that is")
    clash, _i, _v = viz_engine.build_bus_model(_CLASH)
    assert clash.bus_clashes, (
        f"{os.path.basename(_CLASH)} no longer has a bus clash — the exit-2 path would go "
        "untested while every assertion still passed")


# ---------------------------------------------------------------- headless means headless

def test_the_headless_path_imports_neither_qt_nor_the_ui(tmp_path):
    """The property that makes -o usable where there is no display, and the one a module-level
    import in app.py would break without reddening anything else."""
    out = tmp_path / "model.json"
    # The marker is prefixed and grepped for, because run_headless prints its own report to
    # stdout — parsing the whole stream would couple this test to that wording.
    probe = (
        "import sys, swi3s_studio.app as a;"
        f"rc = a.main(['swi3s-studio', '-c', {_CLEAN!r}, '-o', {str(out)!r}]);"
        "qt = [m for m in sys.modules if m.startswith('PySide6')];"
        "ui = [m for m in sys.modules if m.startswith('swi3s_studio.ui')];"
        "print('PROBE', rc, len(qt), len(ui), ','.join(sorted(qt + ui)))"
    )
    r = subprocess.run([sys.executable, "-c", probe], cwd=_ROOT, capture_output=True,
                       text=True, timeout=_TIMEOUT_S)
    assert r.returncode == 0, r.stderr
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("PROBE ")), None)
    assert line, f"probe produced no marker line; stdout={r.stdout!r} stderr={r.stderr!r}"
    _, rc, n_qt, n_ui, names = (line.split(" ", 4) + [""])[:5]
    assert rc == "0", f"headless run exited {rc}"
    assert n_qt == "0", (
        f"{n_qt} PySide6 module(s) imported on the headless path — '-o implies headless' is no "
        f"longer true. Check for a module-level Qt import in swi3s_studio/app.py. Imported: "
        f"{names}")
    assert n_ui == "0", (
        f"{n_ui} swi3s_studio.ui module(s) imported on the headless path: {names}")


def test_headless_writes_a_loadable_bus_model(tmp_path):
    out = tmp_path / "model.json"
    r = _run("-c", _CLEAN, "-o", str(out))
    assert r.returncode == 0, r.stderr
    assert out.is_file()
    # The BUS model round-trips through the loader.
    from swi3s_studio.swviz.io.json_handler import JSONHandler
    model = JSONHandler.load_bus_model(str(out))
    assert model.num_rows > 0 and model.num_columns > 0


def test_headless_creates_the_output_directory(tmp_path):
    """batch_mode=True: a caller writing into a fresh results tree should not have to mkdir."""
    out = tmp_path / "fresh" / "nested" / "model.json"
    assert _run("-c", _CLEAN, "-o", str(out)).returncode == 0
    assert out.is_file()


# ---------------------------------------------------------------- one meaning per exit code

def test_a_usage_error_exits_one_not_two(tmp_path):
    """2 means "wrote a model with a bus clash", so a usage error exits 1 and a batch script
    can tell a mistake from a finding."""
    r = _run("-o", str(tmp_path / "m.json"))              # -o with no -c
    assert r.returncode == 1, f"exit {r.returncode}; stderr={r.stderr!r}"
    assert "requires -c" in r.stderr
    r = _run("-c")                                        # -c missing its value: argparse's own
    assert r.returncode == 1, f"exit {r.returncode}; stderr={r.stderr!r}"


def test_a_missing_config_exits_one_and_writes_nothing(tmp_path):
    out = tmp_path / "m.json"
    r = _run("-c", str(tmp_path / "nope.csv"), "-o", str(out))
    assert r.returncode == 1
    assert "not found" in r.stderr
    assert not out.exists(), "an unreadable config must not leave a partial model behind"


def test_a_bus_clash_exits_two_and_still_writes_the_model(tmp_path):
    """2 is not a failure to produce output — the model IS written, and the code says it
    contains something a human must look at."""
    out = tmp_path / "clash.json"
    r = _run("-c", _CLASH, "-o", str(out))
    assert r.returncode == 2, f"exit {r.returncode}; stdout={r.stdout!r}"
    assert out.is_file(), "exit 2 must still have written the model"
    assert "Bus Clash" in r.stdout


def test_a_report_the_stdout_encoding_cannot_hold_is_escaped_not_raised(tmp_path):
    """The report follows the model write: an output path outside stdout's code page is
    printed as an escape, the exit code stays the clash's 2 and the model is on disk."""
    out = tmp_path / "\u6a21\u578b.json"
    env = dict(os.environ, PYTHONIOENCODING="cp1252:strict")
    r = subprocess.run([sys.executable, "-m", "swi3s_studio.app", "-c", _CLASH, "-o", str(out)],
                       cwd=_ROOT, capture_output=True, text=True, timeout=_TIMEOUT_S, env=env)
    assert out.is_file()
    assert r.returncode == 2, f"exit {r.returncode}; stderr={r.stderr!r}"
    assert "Traceback" not in r.stderr
    assert "\\u6a21\\u578b.json" in r.stdout and "Bus Clash" in r.stdout


def test_a_clean_config_exits_zero():
    assert _run("-c", _CLEAN, "-o", os.devnull).returncode == 0


def test_a_truncated_drq_without_a_bus_clash_exits_two(tmp_path):
    """A wide DRQ whose last UI falls past the row end is a configuration error the exit code
    reports as a clash is, though the bus has no clash. The printed issue list names it: the
    FCP-fits-row check fails on every config the truncation check flags."""
    from swi3s_studio.model.bus_config import BusConfig
    cfg = BusConfig(num_columns=15)
    port = cfg.dataports[3]
    port.enabled, port.device, port.enable_ch, port.port_direction = True, Device(0), 1, True
    port.flow_mode, port.fcp_horizontal_start, port.fcp_bit_width = 2, 15, 2
    csv_path = tmp_path / "drq.csv"
    csv_path.write_text(cfg.to_csv(), encoding="utf-8")
    model, _i, _v = viz_engine.build_bus_model(str(csv_path))
    assert not model.bus_clashes and model.warnings.drq_truncation_warnings == [("DP3", 17, 16)]
    out = io.StringIO()
    assert cli.run_headless(str(csv_path), str(tmp_path / "m.json"), out=out) == 2
    assert "ERROR   DP3: FCP bits would overflow row" in out.getvalue(), out.getvalue()
    assert (tmp_path / "m.json").is_file()


_SPLIT_GUARD = _example("directed_tests", "intentional_errors", "CDS_split_guard_1.csv")


def _truncated_copy(tmp_path):
    """_SPLIT_GUARD with one cell dropped from its last row, which the CSV handler rejects."""
    lines = pathlib.Path(_SPLIT_GUARD).read_text(encoding="utf-8").splitlines()
    assert lines[-1].startswith("DisplayFields,"), "fixture's last row moved"
    lines[-1] = lines[-1].rsplit(",", 1)[0]
    bad = tmp_path / "truncated.csv"
    bad.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bad


@pytest.mark.parametrize("shape", ["truncated", "rows-only", "blank-cells", "clamped"])
def test_cli_equals_ui_export(tmp_path, shape):
    """A config the UI's Export Bus Model writes, -c FILE -o JSON writes too, the same JSON:
    both read the file into a BusConfig and build from its Visualizer-bound text."""
    src = tmp_path / "in.csv"
    if shape == "truncated":
        src = _truncated_copy(tmp_path)
    elif shape == "rows-only":
        src.write_text("RowsToDraw,12\n", encoding="utf-8")
    else:
        with open(_SPLIT_GUARD, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        edit = {"blank-cells": lambda c: c[:1] + [""] * (len(c) - 1),
                "clamped": lambda c: [c[0], "40"]}[shape]
        key = "Interval_REG" if shape == "blank-cells" else "NumColumns_REG"
        src.write_text("\n".join(",".join(edit(ln.split(","))) if ln.startswith(key + ",")
                                 else ln for ln in lines) + "\n", encoding="utf-8")
    out = tmp_path / "m.json"
    r = _run("-c", str(src), "-o", str(out))
    assert r.returncode != 1, r.stderr
    with import_notes.collect():
        cfg = BusConfig.from_csv(str(src))
        want = viz_engine.authored_model_json(cfg, viz_engine.authored_rows(cfg.rows_to_draw)[0])
    assert json.loads(out.read_text(encoding="utf-8")) == want


def test_build_bus_model_refuses_a_csv_that_does_not_load(tmp_path):
    """The UI's render path and the CLI share build_bus_model, so both see the failure."""
    with pytest.raises(ValueError, match="did not load"):
        viz_engine.build_bus_model(str(_truncated_copy(tmp_path)))
    bm, _i, _v = viz_engine.build_bus_model(_SPLIT_GUARD)
    assert bm.bus_clashes, "the intact fixture builds, with its bus clash"


# ---------------------------------------------------------------- the batch and UI agree

@pytest.mark.parametrize("config", _EXAMPLES,
                         ids=[os.path.basename(c)[:-4] for c in _EXAMPLES])
def test_batch_json_is_identical_to_the_ui_export(config, tmp_path):
    """Every config in the corpus: the JSON `-o` writes equals what File > Export Bus Model
    (JSON) writes for the same file. The Export loads the CSV into the authoring panel's
    BusConfig, writes it back to CSV and builds from that (`authored_model_json`), so a field
    the round trip drops or re-derives shows as a difference."""
    from swi3s_studio.model.bus_config import BusConfig
    from swi3s_studio.ui.authoring_controller import authored_rows
    out = tmp_path / "m.json"
    rc = _run("-c", config, "-o", str(out)).returncode
    assert rc in (0, 2), f"{config} exited {rc}"
    cfg = BusConfig.from_csv(config)
    exported = viz_engine.authored_model_json(cfg, authored_rows(cfg.rows_to_draw)[0])
    assert json.loads(pathlib.Path(out).read_text()) == exported, (
        f"batch JSON differs from the UI's Export for {os.path.basename(config)}")


# ---------------------------------------------------------------- parsing

def test_qt_options_are_passed_through_not_rejected():
    """parse_known_args, deliberately: Qt reads -style/-platform off argv itself, and a strict
    parser would reject documented Qt invocations that have nothing to do with our flags."""
    args, qt_argv = cli.parse(["swi3s-studio", "-platform", "offscreen", "--demo"])
    assert args.demo is True
    assert "-platform" in qt_argv and "offscreen" in qt_argv
    assert qt_argv[0] == "swi3s-studio", "argv[0] must survive for QApplication"
    assert "--demo" not in qt_argv, "our own flags should not reach Qt"


def test_demo_flags_still_parse():
    """--demo and --demo-bringup parse as flags, and are off by default."""
    assert cli.parse(["x", "--demo"])[0].demo is True
    assert cli.parse(["x", "--demo-bringup"])[0].demo_bringup is True
    assert cli.parse(["x"])[0].demo is False


def test_an_empty_config_and_a_demo_with_a_config_or_output_are_usage_errors(capsys):
    for argv, says in ((["x", "-c", ""], "-c/--config needs a file name"),
                       (["x", "-c", "cfg.csv", "--demo"], "takes no -c/--config"),
                       (["x", "--demo-bringup", "-c", "cfg.csv"], "takes no -c/--config"),
                       (["x", "--demo", "-c", "cfg.csv", "-o", "m.json"], "takes no")):
        with pytest.raises(SystemExit) as e:
            cli.parse(argv)
        assert e.value.code == 1, argv
        assert says in capsys.readouterr().err, argv


def test_help_names_what_each_flag_opens():
    """--demo-bringup opens the same capture as --demo, and the help says so; the config
    flag names the file kind and leaves format versions to the CSV reader."""
    help_text = " ".join(cli.build_parser().format_help().split())
    assert "PHY2 demo capture" in help_text
    assert "--demo-bringup Same as --demo" in help_text
    assert "Visualizer config CSV" in help_text and "v2.0" not in help_text


def test_help_describes_the_bus_model_not_a_frame_model():
    """The help text says "bus model", which is what -o writes, not "frame model"."""
    help_text = cli.build_parser().format_help()
    assert "bus model" in help_text.lower()
    assert "frame model" not in help_text.lower()


# ---------------------------------------------------------------- the launchers forward argv
# Both launchers forward their arguments to the app: run.sh through "$@", run.ps1 through
# $args.
#
# Read as TEXT rather than executed: run.sh builds a venv and can install ~200 MB of wheels, and
# run.ps1 runs only on Windows (tests/test_run_scripts.py executes it there). The text guards
# cover both on every platform: the argument reaches the app, and the launcher's own flag
# does not.

_RUN_SH = os.path.join(_ROOT, "run.sh")
_RUN_PS1 = os.path.join(_ROOT, "run.ps1")


def test_run_sh_forwards_its_arguments_to_the_app():
    text = pathlib.Path(_RUN_SH).read_text(encoding="utf-8")
    launch = [ln for ln in text.splitlines() if "swi3s_studio.app" in ln and "#" not in ln[:2]]
    assert launch, "run.sh no longer launches swi3s_studio.app"
    assert any("app_args" in ln or '"$@"' in ln for ln in launch), (
        f"run.sh launches the app without forwarding arguments: {launch!r} — `./run.sh --demo` "
        "and `-c/-o` would be silently ignored, which is the bug this pins.")


def test_run_sh_keeps_its_own_flag_out_of_the_app():
    """--rebuild is the launcher's; argparse would not recognise it, and passing it through would
    make every rebuild print a usage error."""
    text = pathlib.Path(_RUN_SH).read_text(encoding="utf-8")
    import re
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert re.search(r"^\s*--rebuild\)[^\n]*\bcontinue\b", code, re.M), (
        "run.sh must strip its own --rebuild before forwarding: its case arm must `continue` "
        "past the forwarding line")


def test_run_ps1_forwards_its_arguments_to_the_app():
    text = pathlib.Path(_RUN_PS1).read_text(encoding="utf-8")
    assert "$AppArgs = @($args)" in text, (
        "run.ps1 must collect the remaining arguments from $args, or the Windows launcher "
        "silently drops them")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "[Parameter" not in code and "[CmdletBinding" not in code, (
        "run.ps1 must stay a simple script: an advanced script gets the common parameters, and "
        "-o is then an ambiguous prefix of -OutVariable and -OutBuffer, so `-o m.json` never "
        "reaches the CLI")
    launch = [ln for ln in text.splitlines() if "swi3s_studio.app" in ln]
    assert any("@AppArgs" in ln for ln in launch), (
        f"run.ps1 launches the app without splatting the arguments: {launch!r}")


def test_run_ps1_propagates_the_exit_code():
    """PowerShell does not exec: without an explicit exit, the script's own code is returned and
    the 0/1/2 contract is lost for every Windows caller."""
    text = pathlib.Path(_RUN_PS1).read_text(encoding="utf-8")
    assert "exit $LASTEXITCODE" in text, (
        "run.ps1 must propagate the app's exit code; -o's 0/1/2 is useless otherwise")


# ------------------------------------------------- the launchers, EXECUTED rather than read
# The text guards above assert that source LOOKS right. A quoting slip, a loop that builds the
# array but never uses it, or a `set -u` failure on an empty array all leave the text matching
# and the behaviour broken.
#
# So run.sh is RUN, with every expensive step stubbed: a fake venv whose activate script puts a
# fake `python` on PATH, and stamps newer than their sources so the dependency install and the
# native build are both skipped. What executes is the real script, including the argument loop.
#
# run.ps1 is executed only on Windows, by tests/test_run_scripts.py; here it keeps the text
# guards above.

def _make_stub(tmp_path, passthrough=False):
    """A fake venv + fake python, so run.sh reaches its exec without installing anything.

    Returns (env, record). With passthrough=False the fake python RECORDS the argv it was handed
    and exits; with passthrough=True it execs the real interpreter, so the app actually runs while
    the launcher's venv and build steps stay stubbed.
    """
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    binroot = tmp_path / "bin"
    binroot.mkdir()
    record = tmp_path / "argv.txt"

    # `activate` only has to put our fake python first; run.sh sources it and then calls `python`.
    (venv / "bin" / "activate").write_text(f'export PATH="{binroot}:$PATH"\n', encoding="utf-8")

    # Answers every probe run.sh makes, and records the app invocation. `-c` covers the
    # version/header checks (exit 0 = supported, headers present); `-m pip` is never reached
    # because of the stamps, but exits 0 if it is.
    fake = binroot / "python"
    if passthrough:
        # Hand the app to the REAL interpreter. Used by the usage-line test, which needs the
        # actual argparse output — a recording stub cannot produce it. run.sh sets
        # PYTHONPATH=.; the run's own PYTHONPATH, where a core built outside the tree is, is
        # appended to it.
        inherited = os.environ.get("PYTHONPATH", "")
        body = ("#!/bin/sh\n"
                'case " $* " in\n'
                f'  *" swi3s_studio.app "*) PYTHONPATH="$PYTHONPATH{os.pathsep if inherited else ""}'
                f'{inherited}" exec {sys.executable} "$@" ;;\n'
                "esac\n"
                "exit 0\n")
    else:
        body = ("#!/bin/sh\n"
                'case " $* " in\n'
                '  *" swi3s_studio.app "*)\n'
                # Everything AFTER the module name is what got forwarded. Printed one per line so
                # an argument containing a space stays one record — the point of the quoting test.
                '     printf "%s\\n" "$@" | sed -n "/^swi3s_studio.app$/,\\$p" | tail -n +2 '
                f'       > "{record}"\n'
                "     exit 0 ;;\n"
                "esac\n"
                "exit 0\n")
    fake.write_text(body, encoding="utf-8")
    fake.chmod(0o755)
    (binroot / "python3").symlink_to(fake)

    # Stamps newer than their sources -> skip `pip install` and the native build entirely.
    # Newer than the sources, not merely "now": a tree extracted with its commit's times on a
    # machine whose clock is behind has sources in the future.
    sources = [pathlib.Path(_ROOT) / "requirements.txt",
               *(f for f in (pathlib.Path(_ROOT) / "native").rglob("*") if f.is_file())]
    after = max([time.time(), *(f.stat().st_mtime for f in sources)]) + 1
    for name in (".deps-stamp", ".native-stamp"):
        (venv / name).write_text("", encoding="utf-8")
        os.utime(venv / name, (after, after))

    env = dict(os.environ, SWI3S_VENV=str(venv), PYTHON=str(fake))
    return env, record


@pytest.fixture
def stub_launcher_env(tmp_path):
    return _make_stub(tmp_path)


@pytest.fixture
def stub_launcher_passthrough(tmp_path):
    return _make_stub(tmp_path, passthrough=True)


def _launch(env, record, *args):
    r = subprocess.run(["bash", _RUN_SH, *args], cwd=_ROOT, env=env,
                       capture_output=True, text=True, timeout=_TIMEOUT_S)
    forwarded = (record.read_text(encoding="utf-8").split("\n") if record.exists() else [])
    return r, [a for a in forwarded if a]


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_actually_forwards_what_it_was_given(stub_launcher_env):
    """The behavioural half. Not "the source mentions $@" — the arguments arrive."""
    env, record = stub_launcher_env
    r, forwarded = _launch(env, record, "-c", "cfg.csv", "-o", "out.json")
    assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert forwarded == ["-c", "cfg.csv", "-o", "out.json"], (
        f"run.sh forwarded {forwarded!r} — the launcher is dropping or mangling arguments")


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_forwards_nothing_when_given_nothing(stub_launcher_env):
    """`set -u` plus an empty array is the classic way this breaks: the plain `./run.sh` case
    must still reach the app, with no stray empty argument."""
    env, record = stub_launcher_env
    r, forwarded = _launch(env, record)
    assert r.returncode == 0, f"bare ./run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert forwarded == [], f"bare ./run.sh forwarded {forwarded!r}"


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_keeps_rebuild_for_itself(stub_launcher_env):
    """--rebuild is the launcher's flag. Forwarding it would make every rebuild print a usage
    error from argparse."""
    env, record = stub_launcher_env
    r, forwarded = _launch(env, record, "--rebuild", "--demo")
    assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert forwarded == ["--demo"], f"forwarded {forwarded!r}; --rebuild must be consumed"


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
@pytest.mark.parametrize("args", [("--rebuild", "--demo"), ("--demo", "--rebuild")])
def test_run_sh_rebuilds_wherever_rebuild_is_given(stub_launcher_env, args):
    """The forwarding loop drops --rebuild from any position, so the build step has to see it
    in any position too."""
    env, record = stub_launcher_env
    r, forwarded = _launch(env, record, *args)
    assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert "Building the swi3score decode core" in r.stdout, f"{args}: no rebuild"
    assert forwarded == ["--demo"]


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
@pytest.mark.parametrize("present", [True, False])
def test_run_sh_stops_on_a_root_core_that_cannot_load(tmp_path, present):
    """A decode core at the checkout root is imported before the venv's build. A truncated one
    stops the launch with its name and the fix, before any build and before the app starts;
    without one, the launch goes ahead.

    Run in a scratch checkout (run.sh, requirements.txt, native/) so a broken root core never
    sits in the real one. The fake python hands the EXT_SUFFIX query and the import probes to
    the real interpreter, so the loader's own error is what run.sh sees."""
    checkout = tmp_path / "checkout"
    (checkout / "native").mkdir(parents=True)
    run_sh = checkout / "run.sh"
    run_sh.write_text(pathlib.Path(_RUN_SH).read_text(encoding="utf-8"), encoding="utf-8")
    (checkout / "requirements.txt").write_text("", encoding="utf-8")
    (checkout / "native" / "source.cpp").write_text("", encoding="utf-8")
    suffix = subprocess.run([sys.executable, "-c",
                             "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX'))"],
                            capture_output=True, text=True, check=True).stdout.strip()
    root_core = checkout / f"swi3score{suffix}"
    if present:
        root_core.write_bytes(b"")

    venv, binroot = tmp_path / "venv", tmp_path / "bin"
    (venv / "bin").mkdir(parents=True)
    binroot.mkdir()
    (venv / "bin" / "activate").write_text(f'export PATH="{binroot}:$PATH"\n', encoding="utf-8")
    log = tmp_path / "calls.txt"
    spaced = tmp_path / "an interpreter dir"        # the real interpreter's path holds a space
    spaced.mkdir()
    real = spaced / "python"
    symlink_or_skip(sys.executable, real)
    fake = binroot / "python"
    fake.write_text("#!/bin/sh\n"
                    'case " $* " in\n'
                    f'  *" swi3s_studio.app "*) echo app >> "{log}"; exit 0 ;;\n'
                    f'  *" pip install "*) echo pip >> "{log}"; exit 0 ;;\n'
                    f'  *EXT_SUFFIX*|*"import swi3score"*) exec "{real}" "$@" ;;\n'
                    "esac\n"
                    "exit 0\n", encoding="utf-8")
    fake.chmod(0o755)
    after = time.time() + 1
    for name in (".deps-stamp", ".native-stamp"):
        (venv / name).write_text("", encoding="utf-8")
        os.utime(venv / name, (after, after))

    env = dict(os.environ, SWI3S_VENV=str(venv), PYTHON=str(fake))
    r = subprocess.run(["bash", str(run_sh), "--demo"], cwd=checkout, env=env,
                       capture_output=True, text=True)
    calls = log.read_text(encoding="utf-8").split() if log.exists() else []
    if present:
        assert r.returncode == 1, f"run.sh went on past a broken root core: {r.stderr!r}"
        assert f"Cannot load ./{root_core.name}" in r.stderr, r.stderr
        assert f"rm ./{root_core.name}" in r.stderr, r.stderr
        assert "app" not in calls and "pip" not in calls, f"run.sh still ran {calls}"
    else:
        assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
        assert "Cannot load" not in r.stderr
        assert calls[-1:] == ["app"], f"the app was not launched: {calls}"


def test_run_sh_reads_its_arguments_in_one_place():
    """One loop reads all the arguments, so the build step and the forwarding see the same
    list."""
    sh = pathlib.Path(_RUN_SH).read_text(encoding="utf-8")
    code = "\n".join(ln for ln in sh.splitlines() if not ln.lstrip().startswith("#"))
    assert code.count('"$@"') == 1, "run.sh reads its arguments in more than one place"


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_does_not_rebuild_unasked(stub_launcher_env):
    """The other half: with the build current and no flag, nothing is rebuilt."""
    env, record = stub_launcher_env
    r, _ = _launch(env, record, "--demo")
    assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert "Building the swi3score decode core" not in r.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_preserves_arguments_containing_spaces(stub_launcher_env):
    """The quoting case a text guard cannot see at all: `"${app_args[@]}"` unquoted would split
    this into two arguments, and a config path with a space is ordinary on macOS."""
    env, record = stub_launcher_env
    r, forwarded = _launch(env, record, "-c", "my configs/bus one.csv")
    assert r.returncode == 0, f"run.sh failed: {r.stdout!r} {r.stderr!r}"
    assert forwarded == ["-c", "my configs/bus one.csv"], (
        f"forwarded {forwarded!r} — a path with a space was split")


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_is_quiet_about_a_window_it_will_not_open(stub_launcher_env):
    """-o opens no window, so the 'Starting SWI3S Studio…' notice must not appear. It is the
    last thing a batch caller's log would show before silence."""
    env, record = stub_launcher_env
    r, _ = _launch(env, record, "-c", "cfg.csv", "-o", "out.json")
    assert "Starting SWI3S Studio" not in r.stdout, r.stdout
    r, _ = _launch(env, record, "--demo")
    assert "Starting SWI3S Studio" in r.stdout, "the GUI path must still say it is starting"


# The headless spellings, the same set in both launchers; a case variant is none of them.
_HEADLESS_FORMS = [("-o", "m.json"), ("-om.json",), ("-o=m.json",), ("--output", "m.json"),
                   ("--output=m.json",), ("--o",), ("--ou=m.json",), ("--out",), ("--outp",),
                   ("--outpu=m.json",), ("-h",), ("--h",), ("--he",), ("--hel",), ("--help",)]
_NOT_HEADLESS_FORMS = [("-O",), ("-H",), ("-O", "m.json"), ("--OUTPUT",), ("--Output=m.json",),
                       ("--HELP",), ("--He",), ("-O=m.json",)]


def _ps1_is_headless(arg):
    """Whether run.ps1's `$headless` test counts `arg`, evaluated from the script's own text
    with PowerShell's operators: -ceq / -clike compare case-sensitively, -eq / -like do not."""
    import fnmatch
    import re
    text = pathlib.Path(_RUN_PS1).read_text(encoding="utf-8")
    start = text.index("$headless = @(")
    block = text[start:text.index(".Count -gt 0", start)]
    terms = re.findall(r'\$_ -(ceq|clike|eq|like) "([^"]*)"', block)
    assert terms, "run.ps1's $headless test no longer reads as `$_ -op \"literal\"` terms"
    for op, literal in terms:
        sensitive = op.startswith("c")
        a, b = (arg, literal) if sensitive else (arg.lower(), literal.lower())
        if op.endswith("eq") and a == b or op.endswith("like") and fnmatch.fnmatchcase(a, b):
            return True
    return False


def test_run_ps1_compares_the_headless_flags_case_sensitively():
    """run.ps1's headless test uses -ceq / -clike only, as run.sh's case patterns are
    case-sensitive: -O and -H are not headless on either launcher."""
    import re
    text = pathlib.Path(_RUN_PS1).read_text(encoding="utf-8")
    start = text.index("$headless = @(")
    block = text[start:text.index(".Count -gt 0", start)]
    assert not re.search(r"-(eq|like|ne|notlike|match)\b", block), (
        "a case-insensitive operator in run.ps1's headless test")
    for form in _HEADLESS_FORMS:
        assert any(_ps1_is_headless(a) for a in form), f"run.ps1 misses {form}"
    for form in _NOT_HEADLESS_FORMS:
        assert not any(_ps1_is_headless(a) for a in form), f"run.ps1 counts {form} as headless"


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
@pytest.mark.parametrize("form", _HEADLESS_FORMS + _NOT_HEADLESS_FORMS, ids=" ".join)
def test_both_launchers_agree_on_which_arguments_are_headless(stub_launcher_env, form):
    """run.sh prints no launch notice for a headless form and does print it for any other
    (-O and -H among them); run.ps1's test, evaluated from its text, gives the same answer."""
    env, record = stub_launcher_env
    r, _ = _launch(env, record, *form)
    sh_headless = "Starting SWI3S Studio" not in r.stdout
    assert sh_headless == (form in _HEADLESS_FORMS), (form, r.stdout)
    assert any(_ps1_is_headless(a) for a in form) == sh_headless, form


# ---------------------------------------------------------------- usage names the real command
# The usage line's first word is a command the reader can retype. The launcher announces itself
# via $SWI3S_LAUNCHER; everything else is inferred.

def test_the_launcher_name_reaches_the_usage_line():
    env_before = os.environ.get("SWI3S_LAUNCHER")
    try:
        for announced in ("./run.sh", ".\\run.ps1"):
            os.environ["SWI3S_LAUNCHER"] = announced
            assert cli.program_name() == announced
            assert cli.build_parser().format_usage().startswith(f"usage: {announced} ")
    finally:
        if env_before is None:
            os.environ.pop("SWI3S_LAUNCHER", None)
        else:
            os.environ["SWI3S_LAUNCHER"] = env_before


def test_module_invocation_names_something_runnable(monkeypatch):
    """`python -m swi3s_studio.app` sets argv[0] to app.py's full path, so argparse's own default
    would print `usage: app.py …` — also not runnable as written."""
    monkeypatch.delenv("SWI3S_LAUNCHER", raising=False)
    monkeypatch.setattr(sys, "argv", ["/some/where/swi3s_studio/app.py", "-h"])
    name = cli.program_name()
    assert "-m swi3s_studio.app" in name, name
    assert "app.py" not in name


def test_console_script_keeps_its_own_name(monkeypatch):
    """Installed via pip, argv[0] IS the command — infer it rather than overriding."""
    monkeypatch.delenv("SWI3S_LAUNCHER", raising=False)
    monkeypatch.setattr(sys, "argv", ["/usr/local/bin/swi3s-studio", "-h"])
    assert cli.program_name() == "swi3s-studio"


@pytest.mark.skipif(sys.platform == "win32", reason="run.sh is the Unix launcher")
def test_run_sh_really_produces_its_own_name_in_usage(stub_launcher_passthrough):
    """End to end through the actual launcher, not just the env-var contract.

    STUBBED, not bare: run.sh keys its venv cache on the checkout's PATH, so a bare `bash run.sh
    -h` passes only where that cache is warm, and anywhere else (a fresh clone, CI, the tree
    publish_tree assembles) starts creating a venv and installing wheels.
    """
    env, record = stub_launcher_passthrough
    r = subprocess.run(["bash", _RUN_SH, "-h"], cwd=_ROOT, env=env,
                       capture_output=True, text=True, timeout=_TIMEOUT_S)
    usage = next((ln for ln in r.stdout.splitlines() if ln.startswith("usage:")), "")
    assert usage.startswith("usage: ./run.sh "), f"got {usage!r}; stdout={r.stdout!r}"


def test_both_launchers_announce_themselves():
    """A text guard for the PowerShell launcher; the behavioural check above covers the Unix
    one."""
    sh = pathlib.Path(_RUN_SH).read_text(encoding="utf-8")
    ps = pathlib.Path(_RUN_PS1).read_text(encoding="utf-8")
    assert "SWI3S_LAUNCHER=./run.sh" in sh, "run.sh must name itself for the usage line"
    assert 'SWI3S_LAUNCHER = ".\\run.ps1"' in ps, "run.ps1 must name itself for the usage line"


def test_the_directed_tests_readme_lists_exactly_the_configs_that_report_issues(tmp_path):
    # visualizer_examples/directed_tests/README.md tells a reviewer which configs report
    # errors or warnings ON PURPOSE, and they live apart in intentional_errors/. The README
    # must name every one of them, and no other, under the right heading, and the folder
    # must hold exactly those: a stale list, or a config reporting issues outside the
    # folder, would excuse a real regression.
    import io
    import re

    from swi3s_studio import cli
    folder = os.path.join(os.path.dirname(_RUN_SH), "visualizer_examples", "directed_tests")
    text = pathlib.Path(folder, "README.md").read_text(encoding="utf-8")
    listed = {}
    section = None
    for line in text.splitlines():
        if line.startswith("**"):
            section = line.split("**")[1]
        for name in re.findall(r"`([^`/]+\.csv)`", line):
            listed[name] = section
    def issues(sub):
        found = {}
        here = os.path.join(folder, *sub)
        for name in sorted(os.listdir(here)):
            if not name.endswith(".csv"):
                continue
            out = io.StringIO()
            code = cli.run_headless(os.path.join(here, name), str(tmp_path / "m.json"), out=out)
            lines = [ln.strip() for ln in out.getvalue().splitlines()]
            if code == 2:
                found[name] = "Bus clash"
            elif any(ln.startswith("ERROR") for ln in lines):
                found[name] = "Placement rule errors"
            elif any(ln.startswith("WARNING") for ln in lines):
                found[name] = "Warnings only:"
        return found
    assert issues(()) == {}, "a config outside intentional_errors/ reports issues"
    inside = issues(("intentional_errors",))
    held = {n for n in os.listdir(os.path.join(folder, "intentional_errors")) if n.endswith(".csv")}
    assert held == set(inside), f"in intentional_errors/ with no issue: {sorted(held - set(inside))}"
    assert {n: s.rstrip(":") for n, s in listed.items()} == \
        {n: s.rstrip(":") for n, s in inside.items()}


def test_package_invocation_names_something_runnable(monkeypatch):
    """`python -m swi3s_studio` sets argv[0] to __main__.py's full path; the usage line names the
    command that was typed, not the file."""
    monkeypatch.delenv("SWI3S_LAUNCHER", raising=False)
    monkeypatch.setattr(sys, "argv", ["/some/where/swi3s_studio/__main__.py", "-h"])
    name = cli.program_name()
    assert name.endswith(" -m swi3s_studio"), name
    assert "__main__" not in name


def test_a_usage_error_from_the_package_entry_names_the_command():
    r = subprocess.run([sys.executable, "-m", "swi3s_studio", "-o"], cwd=_ROOT,
                       capture_output=True, text=True, timeout=_TIMEOUT_S,
                       env={**os.environ, "SWI3S_LAUNCHER": ""})
    assert r.returncode == 1
    assert "-m swi3s_studio [-h]" in r.stderr and "__main__.py" not in r.stderr, r.stderr


def test_a_launcher_whose_name_merely_ends_in_app_py_keeps_its_own_name(monkeypatch):
    monkeypatch.delenv("SWI3S_LAUNCHER", raising=False)
    monkeypatch.setattr(sys, "argv", ["/some/where/runapp.py", "-h"])
    assert cli.program_name() == "runapp.py"


@pytest.mark.parametrize("asked, built", [(-5, 1), (0, 1)])
def test_headless_builds_at_least_one_row_as_the_ui_export_does(tmp_path, asked, built):
    src = os.path.join(_ROOT, "tests", "fixtures", "flow_control_demo.csv")
    with open(src, encoding="utf-8") as fh:
        text = fh.read().replace("RowsToDraw,32", f"RowsToDraw,{asked}")
    assert f"RowsToDraw,{asked}" in text
    cfg = tmp_path / "rows.csv"
    cfg.write_text(text, encoding="utf-8")
    out = tmp_path / "m.json"
    r = _run("-c", str(cfg), "-o", str(out))
    assert f"RowsToDraw: 1 cell is outside 1..10240: '{asked}' read as {built}." in r.stderr, \
        r.stderr
    from swi3s_studio.swviz.io.json_handler import JSONHandler
    assert JSONHandler.load_bus_model(str(out)).num_rows == built


def test_headless_builds_at_most_the_ui_ceiling_of_rows(tmp_path):
    """A RowsToDraw above the ceiling is built to the ceiling, with a note naming both."""
    src = os.path.join(_ROOT, "tests", "fixtures", "flow_control_demo.csv")
    with open(src, encoding="utf-8") as fh:
        text = fh.read().replace("RowsToDraw,32", "RowsToDraw,5000")
    assert "RowsToDraw,5000" in text
    cfg = tmp_path / "rows.csv"
    cfg.write_text(text, encoding="utf-8")
    out = tmp_path / "m.json"
    r = _run("-c", str(cfg), "-o", str(out))
    assert (f"Rows To Draw is 5000; the Bus Grid and the JSON export build the first "
            f"{viz_engine.MAX_AUTHORED_ROWS} rows.") in r.stderr, r.stderr
    from swi3s_studio.swviz.io.json_handler import JSONHandler
    assert JSONHandler.load_bus_model(str(out)).num_rows == viz_engine.MAX_AUTHORED_ROWS


@pytest.mark.parametrize("wanted", [-5, 0, 1, 1024, 5000])
def test_the_headless_and_ui_row_clamps_agree(tmp_path, wanted):
    """The UI's Rows To Draw clamp and the headless build give the same row count for the
    same RowsToDraw."""
    from swi3s_studio.ui import authoring_controller
    src = os.path.join(_ROOT, "tests", "fixtures", "flow_control_demo.csv")
    with open(src, encoding="utf-8") as fh:
        text = fh.read().replace("RowsToDraw,32", f"RowsToDraw,{wanted}")
    assert f"RowsToDraw,{wanted}" in text
    cfg = tmp_path / "rows.csv"
    cfg.write_text(text, encoding="utf-8")
    out = tmp_path / "m.json"
    assert cli.run_headless(str(cfg), str(out), out=io.StringIO()) in (0, 2)
    from swi3s_studio.swviz.io.json_handler import JSONHandler
    ui_rows, _issue = authoring_controller.authored_rows(wanted)
    assert JSONHandler.load_bus_model(str(out)).num_rows == ui_rows


def test_a_missing_decode_core_names_how_to_install_it():
    """Importing the package without the compiled core fails with the install command, not a
    bare ModuleNotFoundError."""
    probe = ("import sys; sys.modules['swi3score'] = None\n"
             "try:\n    import swi3s_studio\n"
             "except ImportError as e:\n    print('MSG', str(e).replace(chr(10), ' | '))\n")
    r = subprocess.run([sys.executable, "-c", probe], cwd=_ROOT, capture_output=True,
                       text=True, timeout=_TIMEOUT_S)
    msg = next((ln for ln in r.stdout.splitlines() if ln.startswith("MSG ")), "")
    assert "pip install ./native" in msg and "build_local.sh" in msg, (r.stdout, r.stderr)


def test_the_usage_block_names_the_demo_menu_item_the_window_has():
    from swi3s_studio import app
    assert "Load Demo" not in app.__doc__
    assert "File ▸ Open Demo Capture" in app.__doc__


def test_an_empty_output_name_is_a_usage_error_not_a_window():
    """-o "" is an output given with no name: it exits 1 like any other usage error, where
    a falsy test would fall through to opening the window."""
    for argv in (["app", "-c", _CLEAN, "-o", ""], ["app", "-c", _CLEAN, "--output="],
                 ["app", "-o", ""]):
        with pytest.raises(SystemExit) as ex:
            cli.parse(argv)
        assert ex.value.code == 1, argv
    args, _rest = cli.parse(["app", "-c", _CLEAN, "-o", "m.json"])
    assert args.output == "m.json"


def test_an_output_that_is_the_config_is_refused_and_the_config_kept(tmp_path, capsys):
    cfg = tmp_path / "bus.csv"
    cfg.write_bytes(pathlib.Path(_CLEAN).read_bytes())
    before = cfg.read_bytes()
    link = tmp_path / "link.csv"
    os.link(cfg, link)
    for output in (str(cfg), str(tmp_path / "." / "bus.csv"), str(link)):
        assert cli.run_headless(str(cfg), output, out=io.StringIO()) == 1, output
        assert "is the configuration file" in capsys.readouterr().err
        assert cfg.read_bytes() == before, output


def test_an_output_is_not_the_config_on_a_volume_that_reports_no_file_index(
        tmp_path, monkeypatch, capsys):
    """A volume with no file index gives every file st_ino 0, so (st_ino, st_dev) alone would
    call two different files one: another output file is written, the same file by path is
    still recognised."""
    cfg = tmp_path / "bus.csv"
    cfg.write_bytes(pathlib.Path(_CLEAN).read_bytes())
    model = tmp_path / "model.json"
    model.write_text("{}", encoding="utf-8")
    real_stat = os.stat

    def no_index(path, *a, **k):
        fields = list(real_stat(path, *a, **k))
        fields[1] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(os, "stat", no_index)
    assert not cli._same_file(str(cfg), str(model))
    assert cli._same_file(str(cfg), str(tmp_path / "." / "bus.csv"))
    monkeypatch.undo()
    assert cli.run_headless(str(cfg), str(model), out=io.StringIO()) == 0, capsys.readouterr().err
