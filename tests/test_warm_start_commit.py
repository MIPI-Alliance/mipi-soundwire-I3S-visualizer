"""A Warm Start after the SSCR that entered Sleeping, whose SSP the clock stop pre-empted.

That SSCR's commit takes effect at the stop: the wake frames on the *_CURR values it committed
(NumColumns, and on PHY3 CDS_HorizontalStart), and the command records the restart's first row
as its effective row. The oracle is the same capture cut after the SSP, where the commit ran
at its SSP row before the stop.

Each capture is the demo's bring-up, cut between the 16-column SSCR and its SSP or after the
SSP, then a stopped clock, then a Warm Start into the demo's own 16-column stretch.
"""
import numpy as np
import pytest
import swi3score
import test_link_restart as t

from swi3s_studio import dlv_clock
from swi3s_studio.ingest import transitions


def _phy3_capture(cds):
    rate = transitions.ANALYZER_SAMPLE_RATE_HZ
    d = swi3score.make_demo_levels_phy3(300, cds)
    spu = (rate / transitions.DLV_ROW_RATE_HZ) / 16.0
    return transitions.build_dlv_capture_from_levels(d["levels"], d["row_columns"], spu, rate)


def _decoder(cap, phy, restarts=()):
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.restart_points = list(restarts)
    if phy == 3:
        dlv_clock.configure_dlv(st, 4)
        src = dlv_clock.make_dlv_source(cap, 0, 4)
    else:
        st.forced_column_count = 0
        src = cap.sample_source()
    d = swi3score.Decoder(src, st)
    d.run()
    return d


@pytest.fixture(scope="module", params=[(2, 0), (3, 3), (3, 10), (3, 12)],
                ids=["phy2", "phy3-cds3", "phy3-cds10", "phy3-cds12"])
def demo(request):
    """(phy, CDS column, the demo, its SSCR into 16 columns, the 16-column segment, B)."""
    phy, cds = request.param
    cap = _phy3_capture(cds) if phy == 3 else transitions.demo_capture(300, cold_start=True, phy=2)
    whole = _decoder(cap, phy)
    seg16 = whole.segments()[-1]
    assert seg16["column_count"] == 16 and seg16["cds_column"] == cds
    sscr = [c for c in whole.commands()
            if c["is_commit"] and c["crc_valid"] and c["has_sync_point"]][-1]
    assert sscr["effective_row"] == seg16["row_base"]
    b = cap.subcapture(int(seg16["start_sample"]) + 200000, int(cap.clock_edges[-1]))
    return phy, cds, cap, sscr, seg16, b


def _warm(demo, cut):
    phy, _cds, cap, _sscr, _seg16, b = demo
    joined, shift = t._relinked(cap.subcapture(0, cut), b, int(t._GAP_S * cap.sample_rate_hz))
    stop, restart = t._stop_and_restart(joined, shift)
    return _decoder(joined, phy, [(restart, 4 if phy == 3 else 2, False, stop + 1)]), restart


def _after(d, restart):
    return [(c["command"], c["crc_valid"]) for c in d.commands() if int(c["start_sample"]) >= restart]


@pytest.mark.parametrize("at", [0.05, 0.5, 0.95])
def test_a_warm_start_frames_on_the_commit_the_stop_took_effect_at(demo, at):
    phy, cds, _cap, sscr, seg16, _b = demo
    end, ssp = int(sscr["end_sample"]), int(seg16["start_sample"])
    d, restart = _warm(demo, end + max(1, int(at * (ssp - end))))
    control, control_restart = _warm(demo, ssp + 100000)
    last = d.segments()[-1]
    assert (last["restart"], last["column_count"], last["cds_column"]) == (True, 16, cds)
    mine = next(c for c in d.commands() if int(c["start_sample"]) == int(sscr["start_sample"]))
    assert mine["effective_row"] == last["row_base"]
    after = _after(d, restart)
    theirs = _after(control, control_restart)
    assert after == theirs and sum(v for _c, v in after) > 0
    assert d.committed_registers() == control.committed_registers()
    assert not [g for g in d.guesses() if g["site"] == "warm-start"]


@pytest.mark.parametrize("pin", [3, 8, 12])
@pytest.mark.parametrize("cold", [False, True], ids=["warm", "cold"])
def test_a_pin_on_the_section_a_restart_opens_outranks_its_count(demo, cold, pin):
    """A pin on the restart's section frames it, over the committed count a Warm Start would
    take and the Safe-Lock count a Cold Start would."""
    phy, _cds, cap, sscr, seg16, b = demo
    joined, shift = t._relinked(cap.subcapture(0, int(seg16["start_sample"]) + 100000), b,
                                int(t._GAP_S * cap.sample_rate_hz))
    stop, restart = t._stop_and_restart(joined, shift)
    point = (restart, 4 if phy == 3 else 2, cold, stop + 1)

    def decode(pins):
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.restart_points = [point]
        st.forced_column_sections = pins
        if phy == 3:
            dlv_clock.configure_dlv(st, 4)
            src = dlv_clock.make_dlv_source(joined, 0, 4)
        else:
            st.forced_column_count = 0
            src = joined.sample_source()
        d = swi3score.Decoder(src, st)
        d.run()
        return d.segments()

    free = decode([])
    section = next(i for i, g in enumerate(free) if g["restart"])
    assert free[section]["column_count"] == (2 if cold and phy == 2 else 4 if cold else 16)
    assert decode([(section, pin)])[section]["column_count"] == pin


@pytest.mark.parametrize("at", [0.3, 0.6, 0.9])
def test_a_stop_inside_the_ssp_row_leaves_the_commit_at_that_row(demo, at):
    """The clock stops after the SSP row began: the commit took effect at its SSP row before
    the stop, which records it as its effective row, and the Warm Start opens the row after
    that cut-short row, framed on the committed geometry."""
    phy, cds, cap, sscr, seg16, _b = demo
    ssp = int(seg16["start_sample"])          # the SSP row's first CDS bit
    ce = np.asarray(cap.clock_edges, dtype=np.int64)
    if phy == 3:
        whole = _decoder(cap, phy)
        rs = np.asarray(whole.row_sync_samples(), dtype=np.int64)
        k = int(np.searchsorted(rs, ssp))
        begin, end = int(rs[k - 1]), int(rs[k])
    else:
        i = int(np.searchsorted(ce, ssp))
        begin, end = ssp, int(ce[i + 16])
    span = end - begin
    d, _restart = _warm(demo, begin + span // 16 + int(at * (span - span // 16)))
    last = d.segments()[-1]
    mine = next(c for c in d.commands() if int(c["start_sample"]) == int(sscr["start_sample"]))
    assert mine["effective_row"] == sscr["effective_row"]
    assert (last["restart"], last["row_base"]) == (True, sscr["effective_row"] + 1)
    assert (last["column_count"], last["cds_column"]) == (16, cds)
