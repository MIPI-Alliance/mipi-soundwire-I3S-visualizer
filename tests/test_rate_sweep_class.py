"""The known-open class of the rate sweep (`test_rate_sweep.X100_STRAYS_OPEN`) is exactly the
`x100` cases with strays of the sweep product that read silent.

Every `x100` case with strays (54 a rate, 810 in all) is read, sampled or not, one test per
rate: a case reads silent exactly when it is in the class, every case of the class meets the
Nyquist criterion, and the class holds at most `_X100_STRAYS_BOUND` cases, each an `x100` case
with strays. A case is 300 times; a rate's test reads its 54 cases in a few minutes at most.
"""
from __future__ import annotations

import pytest
from rate_cases import Case
from test_rate_sweep import _CASES, _X100_STRAYS_BOUND, RATES, X100_STRAYS_OPEN, _kind


@pytest.mark.parametrize("rate", RATES)
def test_the_known_open_class_is_the_x100_cases_with_strays_that_read_silent(rate):
    """Every `x100` case with strays of `rate` that meets the Nyquist criterion, sampled or
    not, is read: it reads silent exactly when it is in `X100_STRAYS_OPEN`, so the class is
    the cases that read silent; and the class holds at most `_X100_STRAYS_BOUND` cases, each
    an `x100` case with strays."""
    assert len(X100_STRAYS_OPEN) <= _X100_STRAYS_BOUND
    assert all(_CASES[i][1] == "x100" and _CASES[i][4][0] for i in X100_STRAYS_OPEN)
    wrong = []
    for i, (r, gaps, fmt, origin, (k, at, late)) in enumerate(_CASES):
        if r != rate or gaps != "x100" or not k:
            continue
        case = Case(rate, origin, gaps, fmt, strays=k, stray_at=at, late=late).build()
        if not case.nyquist:
            if i in X100_STRAYS_OPEN:
                wrong.append((i, "outside the Nyquist criterion"))
            continue
        got, why = _kind(case)
        if (got == "silent") != (i in X100_STRAYS_OPEN):
            wrong.append((i, got, why))
    assert not wrong, f"cases whose silence disagrees with X100_STRAYS_OPEN: {wrong}"
