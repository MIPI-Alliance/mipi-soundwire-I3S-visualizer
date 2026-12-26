"""An audio store's lifetime: an array it handed out stays valid, and unchanged, until Python
drops it, however the store, its Session or a replaced decode is let go of; a call on a closed
store raises RuntimeError naming the store and the call; a Session builds one store per decode.
"""
from __future__ import annotations

import inspect

import numpy as np
import pytest
from native_states import run_child

from swi3s_studio.session import Session
from swi3s_studio.store.audio_store import AudioStore, StreamProcessing

# How the arrays are let go of. Each body runs after `arrs = grab(st)` took the arrays from
# `st`, a store built over the Session `s`; `fresh` builds a store the Session does not hold.
WAYS = {
    "temp store": "arrs = grab(fresh(s))",
    "del store": "st = fresh(s); arrs = grab(st); del st",
    "close": "st = fresh(s); arrs = grab(st); st.close()",
    "with": "with fresh(s) as st:\n    arrs = grab(st)",
    "Session.close": "arrs = grab(s.audio_store()); s.close()",
    "release_replaced after a re-decode":
        "arrs = grab(s.audio_store()); s._redecode(); s.release_replaced()",
    "adopt then release_replaced":
        "arrs = grab(s.audio_store()); f = s.fork(); f._redecode(); s.adopt(f); "
        "s.release_replaced()",
    "finalizer by gc": "st = s.audio_store(); arrs = grab(st); del st",
    "del session": "arrs = grab(s.audio_store()); del s",
}
ARRAYS = ("samples", "slice", "np view", "raw after gain", "envelope", "positions")

_CHILD = '''
import gc
import numpy as np
from swi3s_studio.session import Session
from swi3s_studio.store.audio_store import AudioStore, StreamProcessing
Session.LARGE_CAPTURE_AUDIO_BYTES = {threshold}
s = Session.from_demo(32)

def fresh(s):
    return AudioStore.from_session(s)

def grab(st):
    dev, dp = st.streams()[0]
    ch = st.channels(dev, dp)[0]
    n = len(st.samples(dev, dp, ch))
    got = {{"samples": st.samples(dev, dp, ch), "slice": st.samples(dev, dp, ch)[10:100],
           "np view": np.asarray(st.samples(dev, dp, ch))[::3],
           "positions": st.sample_positions(dev, dp, ch),
           "envelope": st.envelope(dev, dp, ch, 0, n, 64)[1]}}
    st.set_processing(dev, dp, StreamProcessing(gain_db=6.0))
    got["raw after gain"] = st.raw_samples(dev, dp, ch)
    return {{k: (a, np.array(a, copy=True)) for k, a in got.items()}}

{way}
gc.collect()
ok = [k for k, (a, want) in arrs.items() if np.array_equal(np.asarray(a), want)]
print("OK", ",".join(sorted(ok)))
'''


@pytest.mark.parametrize("backend", ["ram", "disk"])
@pytest.mark.parametrize("way", sorted(WAYS))
def test_view_outlives_every_release(way, backend):
    """Every array kind, taken from a store let go of in every way, reads its values after the
    release, on both backends; each (way, backend) runs in a child, so a crash is a result."""
    threshold = -1 if backend == "disk" else 1 << 60
    out = run_child(_CHILD.format(threshold=threshold, way=WAYS[way]))
    assert out == "OK " + ",".join(sorted(ARRAYS)), out


# ---- a closed store raises from every public reader ----

def _store():
    n = 3000
    cols = {"device": np.zeros(n, np.int32), "dp": np.ones(n, np.int32),
            "channel": np.zeros(n, np.int32), "sample_size": np.full(n, 16, np.int32),
            "value": (np.arange(n) % 2000).astype(np.uint32),
            "index": np.arange(n, dtype=np.uint64),
            "start_sample": (np.arange(n) * 10).astype(np.uint64),
            "flow_mode": np.zeros(n, np.int32), "transport_row": np.arange(n, dtype=np.int64)}
    return AudioStore.from_audio_columns(cols, {(0, 1): 48000.0}, capture_rate_hz=480000.0)


# The arguments each public method of AudioStore is called with on a closed store. A method
# missing here fails the test, so a method added later declares its arguments and is checked.
ARGS = {
    "streams": (), "channels": (0, 1), "samples": (0, 1, 0), "sample_bits": (0, 1, 0),
    "native_sample_bits": (0, 1, 0), "native_size_range": (0, 1, 0), "rate": (0, 1),
    "rate_known": (0, 1), "output_rate": (0, 1), "native_rate": (0, 1), "is_empty": (),
    "envelope": (0, 1, 0, 0, 100), "pyramid_levels": (0, 1, 0),
    "index_range_for_samples": (0, 1, 0, 0, 100), "stream_index_range": (0, 1, 0, 100),
    "sample_at_index": (0, 1, 0, 5), "sample_positions": (0, 1, 0),
    "transport_gaps": (0, 1, 0), "timing_is_irregular": (0, 1), "evenly_spaced": (0, 1),
    "transport_step": (0, 1, 0), "set_evenly_spaced": (0, 1, True), "raw_samples": (0, 1, 0),
    "processing": (0, 1), "setting": (0, 1),
    "set_processing": (0, 1, StreamProcessing(gain_db=1.0)), "peak_db": (0, 1),
    "on_note": (None,), "pcm_stream": (0, 1), "pcm_play": (0, 1), "pcm_int16": (0, 1), "wav_rate": (0, 1),
    "export_wav": (0, 1, "unused.wav"), "export_all": ("unused"),
}


def _public_methods():
    for name, member in inspect.getmembers(AudioStore):
        static = inspect.getattr_static(AudioStore, name)
        if (name.startswith("_") or name in ("close", "closed")
                or isinstance(static, (classmethod, staticmethod, property))
                or not callable(member)):
            continue
        yield name


@pytest.mark.parametrize("name", sorted(_public_methods()))
def test_closed_store_raises_from_every_public_method(name):
    assert name in ARGS, f"declare the arguments of AudioStore.{name} in ARGS"
    st = _store()
    st.close()
    args = ARGS[name] if isinstance(ARGS[name], tuple) else (ARGS[name],)
    with pytest.raises(RuntimeError, match=rf"AudioStore\.{name}.*closed"):
        getattr(st, name)(*args)


def test_every_array_handed_out_is_read_only():
    st = _store()
    for arr in (st.samples(0, 1, 0), st.sample_positions(0, 1, 0), st.raw_samples(0, 1, 0),
                st.transport_gaps(0, 1, 0)):
        assert not arr.flags.writeable
    st.set_processing(0, 1, StreamProcessing(gain_db=3.0))
    assert not st.samples(0, 1, 0).flags.writeable


# ---- one store per decode ----

@pytest.fixture
def builds(monkeypatch):
    seen = []
    real = AudioStore.from_session.__func__

    def counting(cls, session, *a, **k):
        seen.append(session)
        return real(cls, session, *a, **k)
    monkeypatch.setattr(AudioStore, "from_session", classmethod(counting))
    return seen


def test_one_store_per_decode(builds):
    from swi3s_studio.analysis.measurements import capture_measurements
    s = Session.from_demo(32)
    first = s.audio_store()
    assert s.audio_store() is first
    capture_measurements(s)
    assert len(builds) == 1
    s._redecode()
    second = s.audio_store()
    assert second is not first and s.audio_store() is second and len(builds) == 2
    fork = s.fork()
    fork._redecode()
    assert fork.audio_store() is not second and len(builds) == 3
    s.adopt(fork)
    s.release_replaced()
    assert first.closed and second.closed and not s.audio_store().closed
    assert len(builds) == 3


def test_accessor_builds_on_first_call():
    s = Session.from_demo(32)
    assert isinstance(s.audio_store(), AudioStore)


def test_fork_does_not_close_parent_store():
    s = Session.from_demo(32)
    st = s.audio_store()
    for adopt in (False, True):
        fork = s.fork()
        fork.audio_store()
        fork._redecode()
        fork.audio_store()
        if adopt:
            s.adopt(fork)
        fork.close()
        assert not st.closed and st.samples(*st.streams()[0], 0).size
        if adopt:
            s.release_replaced()
            assert st.closed


def test_adopting_a_fork_that_built_without_re_decoding_replaces_the_store():
    s = Session.from_demo(32)
    st = s.audio_store()
    fork = s.fork()
    theirs = fork.audio_store()
    s.adopt(fork)
    assert s.audio_store() is theirs and not st.closed
    s.release_replaced()
    assert st.closed and not theirs.closed


def test_a_failed_re_decode_keeps_the_store_and_closes_nothing(monkeypatch):
    s = Session.from_demo(32)
    st = s.audio_store()

    def fail():
        raise RuntimeError("stop")
    monkeypatch.setattr(s, "_reload_csv_seed", fail)
    with pytest.raises(RuntimeError, match="stop"):
        s._redecode()
    s.release_replaced()
    assert s.audio_store() is st and not st.closed


@pytest.fixture
def scratch_in(monkeypatch, tmp_path):
    """Large captures' stores in a scratch folder of this test's own; yields the .bin files
    present at a call."""
    from swi3s_studio import fsutil
    monkeypatch.setattr(Session, "LARGE_CAPTURE_AUDIO_BYTES", -1)
    monkeypatch.setattr(fsutil.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(fsutil.Scratch, "_the", None)

    def files():
        import gc
        gc.collect()
        return {p for p in tmp_path.rglob("*.bin")}
    yield files
    if fsutil.Scratch._the is not None:
        fsutil.Scratch._the._leave()


def test_a_closed_store_releases_its_files_once_its_last_view_goes(scratch_in):
    """close() lets go of every array, though the store object lives on: the files go with
    the last view of each."""
    s = Session.from_demo(32)
    st = s.audio_store()
    dev, dp = st.streams()[0]
    view = st.samples(dev, dp, st.channels(dev, dp)[0])[5:50]
    want = np.array(view, copy=True)
    assert len(scratch_in()) > 2
    st.close()
    assert len(scratch_in()) == 1 and np.array_equal(view, want)
    del view
    assert scratch_in() == set() and st.closed


def test_adopting_a_fork_closes_the_stores_it_replaced_at_release(scratch_in):
    """A store the fork replaced is closed by the parent's release_replaced(), with the
    parent's own replaced store: only the adopted store's files remain."""
    s = Session.from_demo(32)
    s.audio_store()
    fork = s.fork()
    replaced = fork.audio_store()
    fork._redecode()
    before = scratch_in()
    theirs = fork.audio_store()
    own = scratch_in() - before
    s.adopt(fork)
    del fork
    s.release_replaced()
    assert replaced.closed and s.audio_store() is theirs and not theirs.closed
    assert scratch_in() == own
