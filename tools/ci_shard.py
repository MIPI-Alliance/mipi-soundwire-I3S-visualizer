#!/usr/bin/env python3
"""The test files of one shard of the suite, for CI's sharded core job.

    python3 tools/ci_shard.py SHARD COUNT     # 1 <= SHARD <= COUNT

Prints, one per line as a path from the checkout's root, the files of shard SHARD of COUNT:
every test file the suite runs (tests/test_*.py, as tools/gate.py lists them), sorted by
name, the i-th of them (from 0) in shard i mod COUNT + 1. Each file is in exactly one shard,
and the shards of one COUNT together are the whole suite. Exits 2 on a command line it
cannot read.
"""
from __future__ import annotations

import glob
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import outcome  # noqa: E402,I001 — tools/ is not a package; loaded from beside this file

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_USAGE = "usage: python3 tools/ci_shard.py SHARD COUNT   (whole numbers, 1 <= SHARD <= COUNT)"


def test_files(root: str = _ROOT) -> list[str]:
    """Every test file the suite runs under `root`, sorted by name, as paths from `root`."""
    found = glob.glob(os.path.join(root, "tests", "test_*.py"))
    return sorted(os.path.relpath(f, root).replace(os.sep, "/") for f in found)


def shard(files: list[str], index: int, count: int) -> list[str]:
    """The files of shard `index` (from 1) of `count`, in their order in `files`."""
    return [f for i, f in enumerate(files) if i % count == index - 1]


def _parse(argv: list[str]) -> tuple[int, int] | None:
    if len(argv) != 2 or not all(a.isdigit() for a in argv):
        return None
    index, count = int(argv[0]), int(argv[1])
    return (index, count) if 1 <= index <= count else None


def main(argv: list[str]) -> int:
    parsed = _parse(argv)
    if parsed is None:
        print(_USAGE, file=sys.stderr)
        return 2
    for f in shard(test_files(), *parsed):
        print(f)
    return 0


if __name__ == "__main__":
    outcome.tool_main(main)
