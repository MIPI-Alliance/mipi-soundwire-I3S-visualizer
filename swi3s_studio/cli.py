"""Command-line interface: argument parsing and the headless model dump.

Qt-FREE. `-o/--output` implies headless mode, so nothing on this path may need a display, a
QApplication, or the UI package — `app.main()` dispatches here and returns before it builds any
of them. The parser lives here too, so the whole surface is testable without Qt.

    swi3s-studio                                 # empty window
    swi3s-studio --demo                          # synthetic demo capture
    swi3s-studio -c config.csv                   # open a config CSV in Bus-Visualizer mode
    swi3s-studio -c config.csv -o model.json     # headless: write the bus model, no window

`-o` writes the BUS model (`BusModelJSONEncoder`), a summary `JSONHandler.load_bus_model`
reads back: each bit's position, slot, direction, device, port, sample, channel, bit and
clash, the clash and read-overlap lists, and the truncation/validation port lists. It does
not carry a bit's port mode, scrambler flag or display fields.
`-o` requires `-c`, and the parser reports a missing `-c` with usage attached.
"""
from __future__ import annotations

import argparse
import os
import sys

_EXIT_OK = 0
_EXIT_ERROR = 1
_EXIT_CRITICAL = 2      # a model was written, but it contains a bus clash / truncated DRQ


class _Parser(argparse.ArgumentParser):
    """argparse that exits 1, not 2, on a usage error.

    Each exit code means exactly ONE thing, and 2 means "the model was written and it contains
    a bus clash or a truncated DRQ".
    """

    def error(self, message: str):        # noqa: A003 - argparse's own name
        self.print_usage(sys.stderr)
        self.exit(_EXIT_ERROR, f"{self.prog}: error: {message}\n")


def program_name() -> str:
    """What to call this program in `usage:`, from the caller's point of view.

    A usage line names a command the reader can retype. The launcher says who it is via
    $SWI3S_LAUNCHER, and the fallbacks cover the rest:

      ./run.sh / .\\run.ps1     -> "run.sh" / ".\\run.ps1"   (the launcher exports it)
      swi3s-studio             -> "swi3s-studio"           (argv[0] IS the console script)
      python -m swi3s_studio.app -> "python -m swi3s_studio.app"
      python -m swi3s_studio     -> "python -m swi3s_studio"

    Under `python -m`, argv[0] is the full path to app.py or __main__.py, so argparse's own
    default would print `usage: app.py …` or `usage: __main__.py …`.
    """
    launcher = os.environ.get("SWI3S_LAUNCHER", "").strip()
    if launcher:
        return launcher
    argv0 = sys.argv[0] if sys.argv else ""
    # `python -m pkg.mod` sets argv[0] to the module's own file path.
    exe = os.path.basename(sys.executable) or "python3"
    if os.path.basename(argv0) == "__main__.py":
        return f"{exe} -m swi3s_studio"
    if not argv0 or os.path.basename(argv0) == "app.py":
        return f"{exe} -m swi3s_studio.app"
    return os.path.basename(argv0)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(
        prog=program_name(),
        description="SWI3S Studio — desktop MIPI SoundWire I3S bus analyzer.",
        epilog="With -o, no window is opened: the bus model is written and the process exits "
               "0 (clean), 1 (error) or 2 (model written, but it contains a bus clash or a "
               "truncated DRQ).",
    )
    p.add_argument("-c", "--config", metavar="FILE",
                   help="Visualizer config CSV file to open (or to build the bus model from "
                        "with -o)")
    p.add_argument("-o", "--output", metavar="FILE",
                   help="Output bus model to JSON file (implies headless mode; requires -c)")
    p.add_argument("--demo", action="store_true",
                   help="Open the synthetic PHY2 demo capture (one Link, with a §5.1.2 Cold "
                        "Start)")
    p.add_argument("--demo-bringup", action="store_true", help="Same as --demo")
    return p


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    """Parse our flags, RETURNING the rest for Qt.

    parse_known_args, not parse_args: Qt reads its own options off argv (-style, -platform,
    -stylesheet …) and a strict parser would reject them, breaking documented Qt invocations
    that have nothing to do with this program's flags.
    """
    args, rest = build_parser().parse_known_args(argv[1:])
    if args.output is not None and not args.output:
        build_parser().error("-o/--output needs a file name")
    if args.config is not None and not args.config:
        build_parser().error("-c/--config needs a file name")
    if (args.demo or args.demo_bringup) and (args.config or args.output):
        build_parser().error("--demo opens the demo capture; it takes no -c/--config or "
                             "-o/--output")
    if args.output and not args.config:
        build_parser().error("-o/--output requires -c/--config (nothing to build a model from)")
    return args, [argv[0], *rest]


def _report(text: str, out) -> None:
    """Print one report line to `out`. A character the stream's encoding cannot hold (a
    non-ASCII path or message on a legacy code page) is written as a backslash escape, so
    the report never fails after the model is written and the exit code stays the caller's
    to read."""
    try:
        print(text, file=out)
    except UnicodeEncodeError:
        enc = getattr(out, "encoding", None) or "ascii"
        print(text.encode(enc, "backslashreplace").decode(enc), file=out)


def _same_file(a: str, b: str) -> bool:
    """Whether paths `a` and `b` name one file. The device and file index decide it where the
    volume reports a file index (nonzero); a volume that reports none gives every file index 0,
    so the resolved paths decide instead."""
    sa, sb = os.stat(a), os.stat(b)
    if sa.st_ino and sb.st_ino:
        return os.path.samestat(sa, sb)
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def run_headless(config: str, output: str, out=None) -> int:
    """Build the bus model from `config` and write it to `output` as JSON.

    Returns the process exit code; an `output` that is the `config` file (by any path or
    link) is refused before anything is read or written. Imports the engine lazily so that merely parsing arguments
    does not drag in the model layer.
    """
    out = sys.stdout if out is None else out
    if not os.path.isfile(config):
        print(f"error: configuration file not found: {config}", file=sys.stderr)
        return _EXIT_ERROR
    if os.path.exists(output) and _same_file(config, output):
        print(f"error: the output {output} is the configuration file; name another file",
              file=sys.stderr)
        return _EXIT_ERROR

    import tempfile

    from . import import_notes
    from .model.bus_config import BusConfig, Target
    from .model.viz_engine import authored_rows, build_bus_model, issues_from_model
    from .swviz.io.json_handler import JSONHandler

    # The UI's Export Bus Model path: the config is read by the config reader into a
    # BusConfig, written as the Visualizer-bound text and built from that.
    try:
        with import_notes.collect() as notes:
            cfg = BusConfig.from_csv(config)
            rows, rows_note = authored_rows(cfg.rows_to_draw)
            with tempfile.TemporaryDirectory() as d:
                path = cfg.to_csv_file(os.path.join(d, os.path.basename(config)),
                                       Target.VISUALIZER)
                bus_model, _iface, _viz = build_bus_model(path, rows)
    except (OSError, ValueError) as exc:
        print(f"error: could not build a model from {config}: {exc}", file=sys.stderr)
        return _EXIT_ERROR
    for note in notes:
        print(f"warning: {note}", file=sys.stderr)
    for replaced in cfg.visualizer_notes():
        print(f"warning: {replaced}", file=sys.stderr)
    if rows_note is not None:
        print(f"note: {rows_note.message}", file=sys.stderr)

    try:
        # batch_mode creates the parent directory — a batch caller writing into a fresh
        # results/ tree should not have to mkdir first.
        JSONHandler.save_bus_model(output, bus_model, batch_mode=True)
    except (OSError, TypeError) as exc:
        print(f"error: could not write {output}: {exc}", file=sys.stderr)
        return _EXIT_ERROR

    _report(f"Bus model written to {output}", out)
    _report(f"  rows    {bus_model.num_rows}", out)
    _report(f"  columns {bus_model.num_columns}", out)
    _report(f"  bits    {len(bus_model.bits)}", out)

    # The SAME issue list the UI's notifications panel shows, from the same function, so a
    # batch run and the window cannot disagree about what is wrong with a config.
    issues = issues_from_model(bus_model)
    for issue in issues:
        _report(f"  {issue.severity.upper():7} {issue.source}: {issue.message}", out)

    critical = bool(bus_model.bus_clashes) or bool(bus_model.warnings.drq_truncation_warnings)
    return _EXIT_CRITICAL if critical else _EXIT_OK
