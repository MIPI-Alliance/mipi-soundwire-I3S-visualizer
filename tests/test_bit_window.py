"""A bit-sample window is the full decode's bits in that window (Decoder.bit_samples_window;
oracle: the same decode's collect_bit_samples bits). The window is [start_ui, end_ui], both
inclusive, and may start anywhere: before the first configured port, before or inside a stretch
where every port is disabled."""
import numpy as np
import pytest
import swi3score

from swi3s_studio.ingest.transitions import build_capture_from_levels

FIXTURES = {
    "enablech": lambda: swi3score.make_enablech_curr_write_levels(32, 3),
    "demo": lambda: swi3score.make_demo_levels(64),
    "dscr_disable": lambda: swi3score.make_dscr_disable_levels(64),
    "dscr_disable_all": lambda: swi3score.make_dscr_disable_levels(64, True),
    "dscr_enable_channel": lambda: swi3score.make_dscr_enable_levels(64, True),
    "fcp_move": lambda: swi3score.make_fcp_move_levels(96),
    "fcp_reenable": lambda: swi3score.make_fcp_move_levels(96, reenable=True),
    "skipping": lambda: swi3score.make_skipping_levels(200, 13),
    "phy1": lambda: swi3score.make_demo_levels_phy1(64),
    "channel_reseed": lambda: swi3score.make_channel_reseed_levels(32),
}
OFFSETS = (-3000, -1000, -50, -10, -1, 0, 1, 50)
WIDTHS = (1, 64, 2000)

_cache: dict = {}


def _decoded(name):
    if name not in _cache:
        cap = build_capture_from_levels(FIXTURES[name]())
        st = swi3score.DecoderSettings(starts_at_cold_start=True)
        st.collect_bit_samples = True
        d = swi3score.Decoder(cap.sample_source(), st)
        d.run()
        ce = np.asarray(cap.clock_edges, dtype=np.int64)
        full = d.bit_samples()
        ui = np.searchsorted(ce, np.asarray(full["sample"], dtype=np.int64), side="right") - 1
        _cache[name] = (d, full, ui)
    return _cache[name]


def _rows(b, mask=None):
    cols = [np.asarray(b[k], dtype=np.int64) for k in ("sample", "device", "dp", "channel",
                                                         "is_start")]
    if mask is not None:
        cols = [c[mask] for c in cols]
    return sorted(zip(*(c.tolist() for c in cols)))


def _check(name, lo, hi):
    d, full, ui = _decoded(name)
    lo = max(lo, 0)
    want = _rows(full, (ui >= lo) & (ui <= hi))
    got = _rows(d.bit_samples_window(lo, hi))
    assert got == want, (name, lo, hi, len(got), len(want))
    return len(want)


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_window_equals_full_decode_around_the_first_bit(name):
    _, _, ui = _decoded(name)
    first = int(ui.min())
    seen = sum(_check(name, first + off, first + off + w - 1)
               for off in OFFSETS for w in WIDTHS)
    assert seen > 0


@pytest.mark.parametrize("name", ["dscr_disable_all", "fcp_reenable", "channel_reseed"])
def test_window_inside_a_gap_equals_full_decode(name):
    """Windows that start inside the longest stretch with no bit: one where every port is
    disabled (dscr_disable_all, fcp_reenable) or one where a channel is. The replay starts
    from a checkpoint inside the stretch (one is taken at every transport event), so it
    never fast-forwards from before it."""
    d, _, ui = _decoded(name)
    u = np.unique(ui)
    k = int(np.argmax(np.diff(u)))
    gap_lo, gap_hi = int(u[k]) + 1, int(u[k + 1]) - 1
    assert gap_hi - gap_lo > 64
    mid = (gap_lo + gap_hi) // 2
    for lo in (gap_lo, mid, gap_hi):
        for w in WIDTHS:
            _check(name, lo, lo + w - 1)
    assert _check(name, mid, gap_hi + 2000) > 0
    checkpoints = [c["ui"] for c in d.checkpoint_descramblers()]
    # A disabling commit lets the sample in flight finish: under 256 UIs at these widths.
    assert max(c for c in checkpoints if c <= mid) >= int(u[k]) - 256


def test_whole_capture_window_is_the_full_decode():
    for name in sorted(FIXTURES):
        d, full, ui = _decoded(name)
        assert _check(name, 0, int(ui.max()) + 10) == len(full["sample"]) > 0
