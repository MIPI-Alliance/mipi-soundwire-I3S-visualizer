"""Playback PCM: the de-click ramps and the stop fade change only the frames they ramp, each
computed in float64, rounded and clipped to the sample type; every frame at unity gain reaches
the sink as decoded, for int16 and int32, mono and stereo, up to full scale."""
import os
import warnings

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from swi3s_studio.ui.audio_view import _FADE_MS, _PcmSource

_RATE = 48000
_NFADE = int(_RATE * _FADE_MS / 1000.0)
_FRAMES = 4800 + 2 * _NFADE


def _pcm(dtype, nch, kind, seed=7):
    info = np.iinfo(dtype)
    rng = np.random.default_rng(seed)
    if kind == "full_scale":
        a = rng.choice([info.min, info.max, info.max - 1, info.min + 1], size=(_FRAMES, nch))
    else:
        a = rng.integers(info.min, info.max, size=(_FRAMES, nch), endpoint=True)
    return a.astype(dtype)


def _reference(frames, gain):
    info = np.iinfo(frames.dtype)
    return np.clip(np.rint(frames.astype(np.float64) * gain[:, None]),
                   info.min, info.max).astype(frames.dtype)


_GRID = [(dt, nch, kind) for dt in (np.int16, np.int32) for nch in (1, 2)
         for kind in ("random", "full_scale")]
_IDS = [f"{np.dtype(d).name}-{n}ch-{k}" for d, n, k in _GRID]


@pytest.mark.parametrize("block", [7, 1000, _FRAMES])
@pytest.mark.parametrize("dtype,nch,kind", _GRID, ids=_IDS)
def test_declick_changes_only_the_ramps(dtype, nch, kind, block):
    """Read in blocks of `block` frames, the middle frames are the source's; each ramp equals
    the float64 reference."""
    a = _pcm(dtype, nch, kind)
    src = _PcmSource(a.tobytes(), nch, np.dtype(dtype).itemsize, 1, declick_frames=_NFADE)
    bpf = nch * np.dtype(dtype).itemsize
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        got = [bytes(src.readData(block * bpf)) for _ in range(-(-_FRAMES // block))]
    out = np.frombuffer(b"".join(got), dtype=dtype).reshape(-1, nch)[:_FRAMES]
    nfade = _NFADE
    assert np.array_equal(out[nfade:_FRAMES - nfade], a[nfade:_FRAMES - nfade])
    assert np.array_equal(out[:nfade], _reference(a[:nfade], np.linspace(0.0, 1.0, nfade)))
    assert np.array_equal(out[-nfade:], _reference(a[-nfade:], np.linspace(1.0, 0.0, nfade)))


@pytest.mark.parametrize("block", [64, 1000, 4096])
@pytest.mark.parametrize("dtype,nch,kind", _GRID, ids=_IDS)
def test_stop_fade_changes_only_the_ramp(dtype, nch, kind, block):
    """Read in blocks of `block` frames with the fade asked mid-stream: the frames before it
    are the source's, the ramp equals the float64 reference across block boundaries, and
    silence follows."""
    a = _pcm(dtype, nch, kind)
    fade = 480
    src = _PcmSource(a.tobytes(), nch, np.dtype(dtype).itemsize, fade)
    bpf = nch * np.dtype(dtype).itemsize
    got = [np.frombuffer(bytes(src.readData(block * bpf)), dtype=dtype)]
    src.stop_fade()
    fa = src.fade_at
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        while sum(g.size for g in got) < (fa + fade + block) * nch:
            got.append(np.frombuffer(bytes(src.readData(block * bpf)), dtype=dtype))
    out = np.concatenate(got).reshape(-1, nch)
    assert np.array_equal(out[:fa + 1], a[:fa + 1])
    i = np.arange(1, fade + 1, dtype=np.float64)
    want = _reference(a[fa + 1:fa + fade + 1], np.clip(1.0 - i / fade, 0.0, 1.0))
    assert np.array_equal(out[fa + 1:fa + fade + 1], want)
    assert not out[fa + fade:].any()
