"""The skipping fixture decodes the ramp it generates, over the skipping ratio N/D and the stream
length: every case decodes at least `samples_per_channel` samples and sample n is n. A ratio near
1 makes a long stream of 8-column keep-alive Pings after a short Safe-Lock-2 setup, so these
cases also pin that the decode frames a capture at the column count its first commands decode
at (CColumnDetector::Detect)."""
import numpy as np
import pytest
import swi3score

from swi3s_studio.ingest.transitions import build_capture_from_levels

# (numerator, denominator, samples_per_channel)
CASES = [
    (0, 1, 16), (1, 2, 16), (13, 160, 16), (3, 4, 16), (30, 31, 16),
    (98, 101, 16), (99, 101, 16), (100, 101, 16), (62, 63, 16), (63, 64, 16),
    (126, 127, 16), (254, 255, 16), (1000, 1001, 16), (4050, 4095, 16), (4094, 4095, 8),
    (1, 101, 400), (1, 101, 800), (1, 101, 1600), (50, 101, 1600),
]


@pytest.mark.parametrize("num,den,spc", CASES, ids=[f"{n}of{d}x{s}" for n, d, s in CASES])
def test_the_skipping_fixture_decodes_its_ramp(num, den, spc):
    cap = build_capture_from_levels(swi3score.make_skipping_levels(spc, num, den))
    d = swi3score.Decoder(cap.sample_source(), swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    v = np.asarray(d.audio_columns()["value"], dtype=np.int64)
    assert v.size >= spc, f"{v.size} samples decoded of {spc}"
    assert np.array_equal(v, np.arange(v.size)), v[:8].tolist()
    assert d.segments()[0]["column_count"] == 2
