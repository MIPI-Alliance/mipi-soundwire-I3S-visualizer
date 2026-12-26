"""A wake the decode runs through gets a `resync` guess exactly when its commands are lost.

Family: a lead-in of the plain demo (its first edges, or edges late in its last
configuration region), a stop of under or over 1 ms, then a Warm Start or a Cold Start part
(`link_shapes.relinked`), on PHY1, PHY2 and PHY3, at lead-in lengths whose wake count is in
and out of spec; and a Warm Start part longer than the leading window (`warm_long`, the
demo of 3000 samples on PHY1 and PHY3, 1500 on PHY2), whose lost commands the watchdog's
resyncs meet, after a stop of 0.2, 0.9 or 1.1 ms. Oracle: the part decoded alone; a command lost is one of its CRC-valid
commands the joined decode does not hold from the part's start on.

- No false alarm: where no command is lost, no `resync` guess kept a framing.
- No silent loss on a PHY1 or PHY2 Warm Start after a stop under 1 ms, or on a PHY3 Warm
  Start (a decode at its detected column count, which watches the Ping interval): where
  commands are lost, a `resync` guess (or the commit's `re-detect` guess) says the framing is
  a guess.

- A restart whose part runs no command inside the Ping interval records its framing once.
- A later bring-up keeps the guess: a lossy Warm Start followed 3 ms later by a Cold Start,
  a Warm Start or a clock resume records the guess the Warm Start alone records.
"""
import collections
import functools

import link_shapes as ls
import pytest
from framing_guesses import kept_framings

from swi3s_studio.ingest import transitions

_LEADS = [("start", 1000), ("start", 8000), ("start", 10000), ("start", 30000), ("late", 1000),
          ("late", 20000), ("late", 30000)]
_STOPS = (0.0002, 0.0011)


@functools.lru_cache(maxsize=None)
def _long_warm(phy):
    return ls.warm_prefixed(transitions.demo_capture(1500 if phy == 2 else 3000,
                                                     cold_start=False, phy=phy))


def _lost(phy, kind, lead, n, gap):
    if kind == "warm_long":
        a, b = ls.lead_in(phy, lead, n), _long_warm(phy)
        cap, shift = ls.join(a, b, int(gap * a.sample_rate_hz))
    else:
        cap, _a, b, shift = ls.relinked(phy, kind, lead, n, gap)
    s, _notes = ls.session(cap)
    ref = collections.Counter(ls.texts(ls.valid(ls.session(b)[0].commands)))
    got = collections.Counter(ls.texts(ls.valid(s.commands, shift)))
    return sum((ref - got).values()), s


@pytest.mark.parametrize("gap", _STOPS)
@pytest.mark.parametrize("lead, n", _LEADS)
@pytest.mark.parametrize("kind", ["warm", "cold"])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_wake_records_a_resync_guess_only_where_its_commands_are_lost(phy, kind, lead, n,
                                                                       gap):
    lost, s = _lost(phy, kind, lead, n, gap)
    kept = kept_framings(s.decoder)
    if not lost:
        assert kept == []
    elif kind != "cold" and (gap < 0.001 or phy == 3):
        sites = {g["site"] for g in s.decoder.guesses()}
        assert kept or "re-detect" in sites, lost


@pytest.mark.parametrize("gap", _STOPS + (0.0009,))
@pytest.mark.parametrize("lead, n", [("start", 10000), ("start", 30000), ("late", 20000)])
@pytest.mark.parametrize("phy", [1, 2, 3])
def test_a_long_wake_records_a_resync_guess_only_where_its_commands_are_lost(phy, lead, n,
                                                                            gap):
    test_a_wake_records_a_resync_guess_only_where_its_commands_are_lost(phy, "warm_long",
                                                                       lead, n, gap)


@pytest.mark.parametrize("then", ["cold", "warm", "audio"])
@pytest.mark.parametrize("phy", [1, 2])
def test_a_later_bring_up_keeps_the_guess_of_a_lossy_wake_before_it(phy, then):
    a = ls.lead_in(phy, "start", 10000)
    b = ls.part(phy, "warm")
    two, sb = ls.join(a, b, int(0.0002 * a.sample_rate_hz))
    alone = ls.session(two)[0]
    three, sc = ls.join(two, ls.part(phy, then), int(0.003 * a.sample_rate_hz))
    s = ls.session(three)[0]
    ref = collections.Counter(ls.texts(ls.valid(ls.session(b)[0].commands)))
    got = collections.Counter(ls.texts(ls.valid(s.commands, sb, sc)))
    assert sum((ref - got).values()) == sum(ref.values())        # the Warm Start's commands
    want = kept_framings(alone.decoder)
    assert want and all(sb <= at < sc for at, _cols in want)
    assert [k for k in kept_framings(s.decoder) if k[0] < sc] == want


@pytest.mark.parametrize("phy, parts", [(2, ("warm", "warm")), (3, ("warm",))])
def test_a_restart_whose_commands_fail_to_decode_records_its_framing(phy, parts):
    """Warm Starts after stops of 1.1 ms (restarts) following a lead-in from the demo's start:
    the last one wakes at a column count its part does not run, and none of its part's
    commands begins within 4096 rows (the Ping interval) of its first row. Its framing is
    recorded as one `resync` guess, between the part's start and the restart's first row.
    A PHY1 restart of this shape, and one of PHY2 alone, decode a command inside the interval
    and are a stated limit."""
    cap = ls.lead_in(phy, "start", 10000)
    for kind in parts:
        cap, at = ls.join(cap, ls.part(phy, kind), int(0.0011 * cap.sample_rate_hz))
    s = ls.session(cap)[0]
    ref = collections.Counter(ls.texts(ls.valid(ls.session(ls.part(phy, parts[-1]))[0].commands)))
    got = collections.Counter(ls.texts(ls.valid(s.commands, at)))
    assert sum((ref - got).values())                               # the part's commands
    restart = next(g for g in s.decoder.segments() if g["restart"] and g["start_sample"] >= at)
    mine = [k for k, _cols in kept_framings(s.decoder) if k >= at]
    assert len(mine) == 1 and mine[0] <= restart["start_sample"]
