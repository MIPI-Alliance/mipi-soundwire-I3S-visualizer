"""The demo generator's PCM samples stay in their two's-complement range at every width
(native/swi3score/Demo.cpp ditheredSample; oracle tests/demo_samples.py)."""
import hashlib

import numpy as np
import pytest
import swi3score
from demo_samples import signed, sine_sample

N = 400


def _dp0(width):
    s = width - 1
    src = swi3score.MemorySampleSource(
        swi3score.make_immediate_sample_size_levels(N, s, s, 8), 98_304_000, 4)
    d = swi3score.Decoder(src, swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    return [a for a in d.audio() if a["dp"] == 0]


@pytest.mark.parametrize("width", range(1, 33))
def test_samples_stay_in_range_and_follow_the_sine(width):
    s = width - 1
    dp0 = _dp0(width)
    assert len(dp0) >= 2 * N
    wrong = [(a["index"], signed(a["value"], s)) for a in dp0
             if a["value"] != sine_sample(0, a["index"], s)]
    assert not wrong, wrong[:5]
    values = [signed(a["value"], s) for a in dp0]
    assert -(1 << s) <= min(values) and max(values) <= (1 << s) - 1


@pytest.mark.parametrize("width", range(1, 33))
def test_every_width_carries_both_signs(width):
    values = {signed(a["value"], width - 1) for a in _dp0(width)}
    assert min(values) < 0 <= max(values)


def test_the_oracle_never_wraps_a_peak():
    # Width 2: amplitude 0.9 plus dither reaches +2, which the range holds at +1.
    assert max(signed(sine_sample(0, i, 1), 1) for i in range(4 * N)) == 1
    assert {signed(sine_sample(0, i, 0), 0) for i in range(64)} == {-1, 0}


SHIPPED = {
    "make_demo_levels": (lambda: swi3score.make_demo_levels(), "03884e5dbed95dda"),
    "make_demo_levels_phy1": (lambda: swi3score.make_demo_levels_phy1(), "183e612241aff1f4"),
    "make_demo_levels_phy3": (lambda: swi3score.make_demo_levels_phy3()["levels"],
                              "3ad600419c538543"),
    "make_demo_levels_flow_control": (lambda: swi3score.make_demo_levels_flow_control(),
                                      "a8d29944e116c992"),
    "make_demo_levels_flow_control_scrambled": (
        lambda: swi3score.make_demo_levels_flow_control(32, True), "6f371a270701e25b"),
}


@pytest.mark.parametrize("name", sorted(SHIPPED))
def test_shipped_demos_unchanged(name):
    make, digest = SHIPPED[name]
    bits = np.packbits(np.asarray(make(), bool)).tobytes()
    assert hashlib.sha256(bits).hexdigest()[:16] == digest
