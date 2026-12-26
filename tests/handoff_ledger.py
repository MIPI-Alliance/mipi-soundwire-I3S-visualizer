"""The points a family test sees fail that a later step fixes, each with the step that owns it.

A family test collects the set of points it saw fail and calls `assert_matches(test, seen)`.
The set must equal this ledger's entries for that test: a point not listed fails the test as a
new defect, and a listed point that now passes fails it as a stale entry. An owner landing a
fix deletes exactly its own entries.

`assert_ratchet` is that rule over counted sites, for the structural tests' exemption lists:
each list maps a site to its owner step and how many times it occurs there.

A point is a code site, `path/module.py::function`, a leaf path of a saved document (list
indices replaced by `*`) with the name of the value put there, `view.samples.op×text`, or a
parametrised family test's case, `phy3-cds10-join-whole`.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Mapping

# An owner step's name: its step number, then what it is ("P3 model", "P6 store: Scratch"),
# or the release that holds the item ("3.4.0 CDS-moved join").
OWNER_STEP = re.compile(r"(?:[PT]\d+|\d+\.\d+\.\d+) \S")

# A PHY3 join whose CDS is not at Column 2 is read with its CDS at the reset column, as the
# PHY3 reading with a guess note; reading the moved CDS is the 3.4.0 CDS-moved join.
_CDS_MOVED_JOIN = "3.4.0 CDS-moved join: a PHY3 join reads its CDS at Column 2"

LEDGER: dict[tuple[str, str], str] = {
    **{("test_a_section_decodes_its_configuration_source", f"phy3-cds{cds}-join-{csv}"):
       _CDS_MOVED_JOIN for cds in (3, 10, 12) for csv in ("whole", "region", "whole+region")},
    **{("test_the_decode_runs_the_ports_the_session_shows", f"phy3-cds{cds}-none-{change}"):
       _CDS_MOVED_JOIN for cds in (3, 10, 12) for change in ("dp0-off", "dp1-hstart", "dp0-size")},
    **{("test_a_section_decodes_its_configuration_source", f"phy3-cds{cds}-join-wire"):
       _CDS_MOVED_JOIN for cds in (3, 10, 12)},
}


def expected(test: str) -> set[str]:
    """The points the ledger holds for `test`."""
    return {point for (t, point) in LEDGER if t == test}


def assert_ratchet(what: str, found: Counter, exempt: Mapping[str, tuple[str, int]]) -> None:
    """`found` ({site: count}) equals `exempt` ({site: (owner step, count)}): a site found
    more often than listed fails as new, and one found less often fails as stale until its
    entry is shrunk or deleted. Each entry names its owner step (`OWNER_STEP`)."""
    unowned = sorted(site for site, (owner, _n) in exempt.items()
                     if not OWNER_STEP.match(owner))
    assert not unowned, f"{what}: entries naming no owner step: {unowned}"
    want = Counter({site: n for site, (_owner, n) in exempt.items()})
    new = {s: n - want[s] for s, n in sorted(found.items()) if n > want[s]}
    stale = {s: n - found[s] for s, n in sorted(want.items()) if found[s] < n}
    assert not new and not stale, (
        f"{what}: not on the list (new): {new}; listed but gone (shrink or delete the "
        f"entry): {stale}")


def assert_matches(test: str, seen: set[str]) -> None:
    """`seen` equals the ledger's points for `test`; the message names each difference."""
    assert_ratchet(test, Counter(seen),
                   {point: (owner, 1) for (t, point), owner in LEDGER.items() if t == test})
