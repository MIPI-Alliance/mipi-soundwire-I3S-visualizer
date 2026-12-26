"""The Filter Expression's limit table, `MAX_FILTER_DEPTH` and `MAX_FILTER_TERMS`, through the
boundary harness: each point inside parses, each buildable point outside raises FilterError
naming the limit."""
import pytest
from boundary import inside, outside

from swi3s_studio.ui.command_table import (
    MAX_FILTER_DEPTH,
    MAX_FILTER_TERMS,
    FilterError,
    parse_filter,
)

# (limit, its domain, an expression at a point of it). An expression is built, so a point
# outside is kept only while it is a buildable size.
_TABLE = {
    "depth": (0, MAX_FILTER_DEPTH, lambda n: "(" * n + "ping" + ")" * n),
    "terms": (1, MAX_FILTER_TERMS, lambda n: " or ".join(["ping"] * n)),
}
_BUILDABLE = 8 * MAX_FILTER_TERMS


def _points(where):
    return [(name, n) for name, (lo, hi, _make) in sorted(_TABLE.items())
            for n in where(lo, hi) if where is inside or lo <= n <= _BUILDABLE]


@pytest.mark.parametrize("name, n", _points(inside))
def test_a_point_inside_a_limit_parses(name, n):
    parse_filter(_TABLE[name][2](n))


@pytest.mark.parametrize("name, n", _points(outside))
def test_a_point_past_a_limit_is_refused_naming_it(name, n):
    with pytest.raises(FilterError, match=str(_TABLE[name][1])):
        parse_filter(_TABLE[name][2](n))
