"""The boundary harness: the points a declared limit table generates for each reader and setter
that uses it. For a domain lo..hi they are lo, hi and 0 when it lies inside (`inside`); one past
each end and the huge integers of `hostile_values.ARGS` that lie outside (`outside`); and the
values of another type (`WRONG_TYPES`). A domain is compared with, never enumerated: one may
hold 2**64 values.

The limit tables it is driven by in the native core: `swi3score.demo_arg_domains`
(tests/test_native_args.py), the config CSV field domains of tests/csv_cells.py
(tests/test_config_cell_grammar.py), and the decode-input table `session.DECODE_INPUT_DOMAINS`
for the Session's setters (tests/test_decode_input_domains.py), and the Filter Expression's
`MAX_FILTER_DEPTH` and `MAX_FILTER_TERMS` (tests/test_filter_limits.py).
"""
from __future__ import annotations

from hostile_values import ARGS

WRONG_TYPES = (True, False, 1.0, "1", None)


def inside(lo: int, hi: int) -> list[int]:
    return sorted({lo, hi} | ({0} if lo <= 0 <= hi else set()))


def outside(lo: int, hi: int) -> list[int]:
    return sorted(v for v in {lo - 1, hi + 1, *ARGS} if not lo <= v <= hi)
