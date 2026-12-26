"""Perf ceilings scaled per machine and per workload kind: one calibration workload per kind,
one speed factor per kind, one ceiling function.

A ceiling in tests/test_perf.py is written for the reference machine that
tests/perf_reference.json names, and reaches its test through `ceiling(seconds, kind=...)`.
The kind says what the timed code spends its time on (`KINDS`):

- `compute`: Python and NumPy work over data that already exists, and Qt painting.
- `allocation`: building and freeing millions of small Python objects (JSON parsing through
  Python callbacks), where the allocator and the page faults set the pace.

On any machine, `ceiling()` returns the written value times that kind's speed factor:

    factor[kind] = max(1, measured[kind] / reference[kind])

`measured[kind]` is the median of `RUNS` runs of the kind's calibration workload in this
process; `reference[kind]` is the same median recorded on the reference machine. A factor is
never below 1, so a faster machine keeps the reference ceilings: the floor stops a ceiling
from tightening, not from loosening. A factor varies between sessions on one machine, the
reference machine included, by more than the code under test moves with it; a ceiling
therefore has headroom for that variation. A ceiling without a kind, or with a kind not in `KINDS`, is
an error. The calibration workloads import no application code, so a regression in the code
under test cannot raise a factor.

On a shared CI runner, a ceiling given a `shared_runner_s` value takes that value unscaled:
a CI ceiling is set from CI measurements per budget, through this same function.

A reference recorded under another interpreter series than the running one is reported (in
the `perf margins` section and as a `PerfReferenceWarning`), and the factors are still used.
A reference that lacks a kind, or records another workload version of one, is an error:
re-record it.

    python tests/perf_scale.py                          # this machine's factors
    python tests/perf_scale.py --record                 # re-record on the reference machine
    python tests/perf_scale.py --record --new-machine   # make this machine the reference

`--record` without `--new-machine` refuses a machine whose operating system and architecture
differ from the reference's, and tells machines apart by those alone: another machine of the
same operating system and architecture records without being refused. Record on the
reference machine itself.

Change a workload only together with its version in `KINDS` and a re-recorded reference.
"""
import gc
import json
import os
import pathlib
import platform
import statistics
import sys
import time
import warnings
from dataclasses import dataclass, field
from typing import Callable

REFERENCE_PATH = pathlib.Path(__file__).resolve().parent / "perf_reference.json"
RUNS = 5
SHARED_RUNNER = os.environ.get("GITHUB_ACTIONS") == "true"


class PerfReferenceWarning(UserWarning):
    """The reference was recorded under another interpreter series than the running one."""


def compute_workload() -> int:
    """About 0.2 s on the reference machine, in the proportions the compute ceilings spend:
    pure-Python dict, string and list work, JSON parsing, and NumPy allocation, sorting,
    scans and reductions. Deterministic. Returns a checksum of its results."""
    import numpy as np

    counts: dict = {}
    words = []
    for i in range(230_000):
        key = "k%d" % ((i * 7919) % 1009)
        counts[key] = counts.get(key, 0) + (i * 2654435761) % 1013
        if i % 3 == 0:
            words.append(f"{key}:{i}")
    words.sort(key=lambda w: (len(w), w))
    total = sum(counts.values()) + len(words[0])

    doc = json.dumps([{"name": f"r{i}", "rows": [[i, i + 1, i + 2, i + 3]],
                       "on": i % 2 == 0, "v": i / 7} for i in range(3000)])
    for _ in range(45):
        total += len(json.loads(doc))

    a = np.random.default_rng(0).integers(0, 1 << 40, 800_000, dtype=np.int64)
    s = np.sort(a)
    c = np.cumsum(s, dtype=np.uint64)
    idx = np.searchsorted(s, a[:130_000])
    m = np.maximum.reduceat(a, np.arange(0, a.size, 64))
    u = np.unique((a & 0xFFFF).astype(np.uint16))
    return total + int(idx[-1]) + int(m[0] & 1) + int(c[-1] & 1) + int(u.size)


_ALLOCATION_ITEMS = 400_000


def _allocation_texts() -> list[str]:
    """JSON texts of about 5.8 M characters in all: arrays of empty and keyed objects, of
    1-digit integers, and of integers 50 arrays deep."""
    n = _ALLOCATION_ITEMS
    return ["[" + ",".join(["{}"] * n) + "]",
            "[" + ",".join(['{"a":0}'] * (n // 2)) + "]",
            "[" + ",".join(['{"a":0,"a":0}'] * (n // 4)) + "]",
            "[" + "0," * n + "0]",
            "[" * 50 + "0," * n + "0" + "]" * 50]


def allocation_workload(texts: list[str] | None = None) -> int:
    """About 0.25 s on the reference machine, in the pattern a workspace read spends: each
    text parsed with a Python object hook and integer hook, walked level by level, and its
    millions of small objects freed. Deterministic. Returns the number of containers walked."""
    texts = _allocation_texts() if texts is None else texts

    def pairs(items):
        out = dict(items)
        return out if len(out) == len(items) else {"kept": out, "items": list(items)}

    def integer(literal):
        return int(literal) if len(literal) < 309 else float("inf")

    total = 0
    for text in texts:
        value = json.loads(text, object_pairs_hook=pairs, parse_int=integer)
        level = [value]
        while level:
            total += len(level)
            level = [c for v in level for c in (v if isinstance(v, list) else v.values())
                     if isinstance(c, (list, dict))]
        del value
    return total


@dataclass(frozen=True)
class Kind:
    workload: Callable[..., int]
    version: int            # the version of `workload`; a reference records the one it timed
    setup: Callable[[], tuple] = tuple     # untimed arguments for `workload`


KINDS: dict[str, Kind] = {
    "compute": Kind(compute_workload, 1),
    "allocation": Kind(allocation_workload, 1, lambda: (_allocation_texts(),)),
}


def measure(kind: str, runs: int = RUNS) -> float:
    """The median seconds of `runs` runs of `kind`'s workload, after one untimed run, with the
    cyclic garbage collector paused as it is in the perf tests."""
    spec = KINDS[kind]
    args = spec.setup()
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        spec.workload(*args)
        times = []
        for _ in range(runs):
            t0 = time.perf_counter()
            spec.workload(*args)
            times.append(time.perf_counter() - t0)
    finally:
        if enabled:
            gc.enable()
    return statistics.median(times)


def machine_id() -> dict:
    """The running machine and interpreter series, as a reference records them."""
    return {"machine": f"{sys.platform} {platform.machine()}",
            "python": f"{platform.python_implementation()} "
                      f"{sys.version_info.major}.{sys.version_info.minor}"}


_RERECORD = "re-record it (python tests/perf_scale.py --record)"


def load_reference(path: pathlib.Path = REFERENCE_PATH) -> dict:
    """The recorded reference. Raises ValueError for a file that lacks a field or a kind,
    records a kind `KINDS` does not define, or records another workload version of one."""
    ref = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in ("machine", "python", "kinds") if k not in ref]
    if missing:
        raise ValueError(f"{path.name} lacks {', '.join(missing)}: {_RERECORD}")
    kinds = ref["kinds"]
    if set(kinds) != set(KINDS):
        raise ValueError(f"{path.name} records the kinds {sorted(kinds)}, perf_scale defines "
                         f"{sorted(KINDS)}: {_RERECORD}")
    for name, spec in KINDS.items():
        entry = kinds[name]
        if "seconds" not in entry or entry.get("workload") != spec.version:
            raise ValueError(f"{path.name} times {name} workload {entry.get('workload')}, "
                             f"this is {name} workload {spec.version}: {_RERECORD}")
    return ref


def mismatches(reference: dict, current: dict) -> list[str]:
    """What separates the running interpreter from the one the reference was recorded on."""
    if reference["python"] == current["python"]:
        return []
    return [f"the reference was recorded under {reference['python']}, this run is "
            f"{current['python']}"]


def speed_factor(measured_s: float, reference_s: float) -> float:
    """max(1, measured / reference)."""
    return max(1.0, measured_s / reference_s)


def scaled(reference_ceiling_s: float, factor: float) -> float:
    """A ceiling written for the reference machine, on a machine of speed `factor`."""
    return reference_ceiling_s * max(1.0, factor)


def check_kind(kind: object) -> str:
    """`kind` when it names a kind in `KINDS`; ValueError otherwise."""
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError(f"a perf ceiling names its workload kind, one of {sorted(KINDS)}; "
                         f"got {kind!r}")
    return kind


@dataclass
class Calibration:
    measured_s: dict[str, float]
    reference: dict
    current: dict = field(default_factory=machine_id)

    def reference_s(self, kind: str) -> float:
        return self.reference["kinds"][check_kind(kind)]["seconds"]

    def factor(self, kind: str) -> float:
        return speed_factor(self.measured_s[check_kind(kind)], self.reference_s(kind))

    @property
    def mismatches(self) -> list[str]:
        return mismatches(self.reference, self.current)

    def summary_lines(self) -> list[str]:
        """The lines the `perf margins` section prints: one per kind, then any mismatch."""
        lines = []
        for kind in KINDS:
            measured, reference = self.measured_s[kind], self.reference_s(kind)
            lines.append(
                f"speed factor {kind} {self.factor(kind):.2f}: calibration "
                f"{measured * 1000:.0f} ms against {reference * 1000:.0f} ms on the reference "
                f"({self.reference['machine']}, {self.reference['python']})"
                + ("; ceilings unscaled, the factor is never below 1"
                   if measured < reference else ""))
        lines += [f"REFERENCE MISMATCH: {m}" for m in self.mismatches]
        return lines


CALIBRATION: Calibration | None = None


def measure_all() -> dict[str, float]:
    """This machine's median for every kind."""
    return {kind: measure(kind) for kind in KINDS}


def calibrate(path: pathlib.Path = REFERENCE_PATH) -> Calibration:
    """Measure this machine against the reference at `path`, every kind, and make it the
    session's calibration. A mismatched interpreter series is warned about."""
    global CALIBRATION
    reference = load_reference(path)
    cal = Calibration(measure_all(), reference)
    for m in cal.mismatches:
        warnings.warn(f"perf speed factor: {m}", PerfReferenceWarning, stacklevel=2)
    CALIBRATION = cal
    return cal


def ceiling(reference_s: float, *, kind: str, shared_runner_s: float | None = None) -> float:
    """This machine's ceiling, in seconds, for a ceiling of `reference_s` written for the
    reference machine over a workload of `kind`: scaled by the session's factor for that
    kind, or `shared_runner_s` unscaled on a shared CI runner when one is given. A ceiling
    in test_perf.py goes through here."""
    check_kind(kind)
    if SHARED_RUNNER and shared_runner_s is not None:
        return shared_runner_s
    if CALIBRATION is None:
        raise RuntimeError("no perf calibration in this session: test_perf.py's session "
                           "fixture calls calibrate()")
    return scaled(reference_s, CALIBRATION.factor(kind))


_USAGE = "usage: python tests/perf_scale.py [--record [--new-machine]]"


def main(argv: list[str]) -> int:
    if argv not in ([], ["--record"], ["--record", "--new-machine"]):
        print(_USAGE, file=sys.stderr)
        return 2
    current = machine_id()
    if argv:
        if REFERENCE_PATH.exists() and "--new-machine" not in argv:
            recorded = json.loads(REFERENCE_PATH.read_text(encoding="utf-8")).get("machine")
            if recorded != current["machine"]:
                print(f"--record runs on the reference machine ({recorded}); this is "
                      f"{current['machine']}. Add --new-machine to make this machine the "
                      "reference.", file=sys.stderr)
                return 2
        measured = measure_all()
        ref = {**current, "kinds": {kind: {"workload": KINDS[kind].version,
                                           "seconds": round(measured[kind], 4)}
                                    for kind in KINDS}}
        REFERENCE_PATH.write_text(json.dumps(ref, indent=2) + "\n", encoding="utf-8")
        for kind in KINDS:
            print(f"recorded {kind} {measured[kind] * 1000:.0f} ms in {REFERENCE_PATH.name}")
        return 0
    reference = load_reference()
    for line in Calibration(measure_all(), reference, current).summary_lines():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
