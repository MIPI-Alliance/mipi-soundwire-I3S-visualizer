"""Each decoded audio sample carries its transport row: the bus row at which the interval that
carried it opened (`audio_columns()["transport_row"]`, `audio()`'s "transport_row"), in the
decode's continuous row count. Samples of one interval share it, and consecutive intervals
of a port advance it by whole intervals, skipped ones included."""
import numpy as np
import pytest

from swi3s_studio.session import Session


@pytest.fixture(scope="module", params=["phy2", "flow"])
def demo(request):
    if request.param == "flow":
        return Session.from_demo(200, phy=2, cold_start=True, variant="flow_control")
    return Session.from_demo(300, phy=2, cold_start=True)


def _streams(cols):
    key = np.stack([cols["device"], cols["dp"], cols["channel"]], axis=1)
    for k in np.unique(key, axis=0):
        m = np.all(key == k, axis=1)
        order = np.argsort(cols["index"][m], kind="stable")
        yield tuple(int(x) for x in k), {f: cols[f][m][order] for f in cols}


def test_a_sample_starts_inside_the_interval_its_transport_row_opens(demo):
    cols = demo.audio_columns()
    assert cols["transport_row"].dtype == np.int64 and cols["transport_row"].size > 0
    rows = demo.bus_rows_for_samples(cols["start_sample"])
    within = rows - cols["transport_row"]
    assert within.min() >= 0 and within.max() < 4096


# The port the exact-row family moves: DP0 of each PHY demo, rewritten in the demo's last
# region (register overrides at its _CURR addresses) to one-bit samples at HorizontalStart
# `column`, Interval `length` - 1 and Offset `offset`. Each interval then carries one sample,
# its MSB at row `offset` of the interval, in `column`.
_PORT_COLUMNS = {1: (1, 2, 3), 2: (1, 8, 15), 3: (3, 9, 14)}   # each PHY's first, a middle
#                                     and its last port column (PHY3: before Sync0)
_LENGTHS = (1, 2, 8, 33)


@pytest.fixture(scope="module", params=sorted(_PORT_COLUMNS), ids=lambda p: f"phy{p}")
def phy_demo(request):
    return request.param, Session.from_demo(300, phy=request.param, cold_start=True)


def _moved(session, column, length, offset):
    sec = len(session.segments) - 1
    iv = length - 1
    session.set_register_overrides({
        (sec, 0, 0x2009): 0,                                        # SampleSize 1 bit
        (sec, 0, 0x20C0): column,                                   # BitWidth 1, HorizontalStart
        (sec, 0, 0x20C3): ((offset & 0xF) << 4) | (iv & 0xF),       # Offset, Interval [3:0]
        (sec, 0, 0x20C4): iv >> 4,                                  # Interval [11:4]
        (sec, 0, 0x20C5): offset >> 4,                              # Offset [11:4]
    })


@pytest.mark.parametrize("length", _LENGTHS)
def test_the_transport_row_is_the_row_the_samples_interval_opened(phy_demo, length):
    """Exact, per sample: the transport row is the MSB's row less the Offset, on the interval
    grid the last SSCR's SSP anchored, for the MSB in each PHY's first, a middle and its last port
    column, at the first and the last row of the interval."""
    phy, s = phy_demo
    for column in _PORT_COLUMNS[phy]:
        for offset in sorted({0, length - 1}):
            _moved(s, column, length, offset)
            ssp = [c for c in s.commands if c["crc_valid"] and c["has_sync_point"]]
            last = max(i for i, c in enumerate(ssp) if c["is_commit"])
            anchor = int(ssp[last]["effective_row"])
            # Up to the next SSP (an SSPA), which anchors the demo's own interval grid.
            until = int(ssp[last + 1]["start_sample"]) if last + 1 < len(ssp) else 1 << 62
            cols = s.audio_columns()
            rows = s.bus_rows_for_samples(cols["start_sample"])
            mine = (cols["dp"] == 0) & (rows > anchor) & (cols["start_sample"] < until)
            assert mine.sum() > 2000 // length, (column, offset)
            want = rows[mine] - offset
            assert np.all((want - anchor) % length == 0), (column, offset)
            got = cols["transport_row"][mine]
            assert np.array_equal(got, want), (column, offset, sorted(set((got - want).tolist())))


def test_transport_rows_advance_by_whole_intervals(demo):
    """Per stream and per segment, the transport row never goes back, and every advance is
    a whole number of the segment's shortest one."""
    starts = np.array([int(g["start_sample"]) for g in demo.segments], dtype=np.int64)
    for key, s in _streams(demo.audio_columns()):
        seg = np.searchsorted(starts, s["start_sample"].astype(np.int64), side="right") - 1
        for g in np.unique(seg):
            adv = np.diff(s["transport_row"][seg == g])
            assert adv.size == 0 or adv.min() >= 0, key
            moving = adv[adv > 0]
            if moving.size:
                assert np.all(moving % moving.min() == 0), (key, int(g), sorted(set(moving.tolist())))


def test_a_grouped_port_shares_its_transport_row_across_the_group():
    """The PHY2 demo's PDM ports carry two samples per interval (SampleGrouping 1): each
    transport row holds two consecutive samples of a channel."""
    s = Session.from_demo(300, phy=2, cold_start=True)
    for (dev, dp, ch), st in _streams(s.audio_columns()):
        if dp not in (2, 3):
            continue
        _rows, counts = np.unique(st["transport_row"], return_counts=True)
        assert np.all(counts[1:-1] == 2), (dev, dp, ch, counts[:10])


def test_a_skipping_port_advances_past_its_skipped_intervals():
    """The PHY2 demo's DP0 skips 13 of every 160 intervals: its transport row advances by
    one interval, or by two across a skipped one."""
    s = Session.from_demo(300, phy=2, cold_start=True)
    adv = set()
    for (_dev, dp, _ch), st in _streams(s.audio_columns()):
        if dp == 0:
            seg = int(s.segments[-1]["start_sample"])
            late = st["start_sample"] >= seg
            adv |= set(np.diff(st["transport_row"][late]).tolist())
    assert adv == {32, 64}, adv
