"""The large-capture threshold and the register checkpoint log.

Session.LARGE_CAPTURE_AUDIO_BYTES is the memory watchdog's minimum floor; under it the audio
store keeps its arrays in RAM. Register state at a cursor continues from the latest register
checkpoint (Session._reg_checkpoint) and equals the whole replay's.
"""
import bisect

import numpy as np
import pytest
import swi3score

import swi3s_studio.session as S
from swi3s_studio.ingest import saleae_sal
from swi3s_studio.session import Session


def test_the_large_capture_threshold_is_the_watchdogs_minimum_floor():
    assert Session.LARGE_CAPTURE_AUDIO_BYTES == saleae_sal._DECODE_FLOOR_MIN


def test_a_capture_under_the_threshold_keeps_its_audio_in_ram():
    s = Session.from_demo(32)
    assert not s.large_results
    store = s.audio_store()
    assert store._channels and not any(isinstance(a, np.memmap) for a in store._channels.values())


# ---- the register checkpoint log ------------------------------------------------------

def _replay_reference(s, sample):
    """register_files_at(sample) replayed whole, from the replay start, with no checkpoint."""
    reg_replay, reg_eff = s._reg_replay_sorted()
    reset = s._replay_start(sample)
    lo = bisect.bisect_left(reg_eff, reset)
    hi = bisect.bisect_right(reg_eff, int(sample))
    index = s.segment_index_for_sample(int(sample))
    stale = bool(reset and s.segments and int(s.segments[index]["start_sample"]) < reset)
    return s._build_register_files_from_replay(reg_replay[lo:hi], None if stale else index)


def _state(files):
    return {d: (dict(f._cells), dict(f._curr)) for d, f in files.items()}


@pytest.fixture(scope="module")
def relinked():
    """Two cold-start demos with the Link stopped between them (a register replay that
    restarts at the second's Bus Reset), with a what-if on the second region."""
    from test_link_restart import _GAP_S, _cold, _relinked
    a, b = _cold(), _cold()
    cap, _shift = _relinked(a, b, int(_GAP_S * a.sample_rate_hz))
    s = Session(cap, source={"type": "test"})
    s.set_register_override(len(s.segments) - 1, 0, 0x1081, 0x05)
    return s


@pytest.mark.parametrize("every", [1, 3, 512])
def test_register_state_from_a_checkpoint_is_the_whole_replays(relinked, monkeypatch, every):
    s = relinked
    monkeypatch.setattr(Session, "REG_CHECKPOINT_EVERY", every)
    _replay, reg_eff = s._reg_replay_sorted()
    assert s.bus_reset_samples() and len(reg_eff) > 9
    cursors = sorted({x for e in reg_eff for x in (e - 1, e, e + 1)} | {0, 10 ** 12}
                     | set(s.bus_reset_samples()))
    for x in cursors:
        assert _state(s.register_files_at(x)) == _state(_replay_reference(s, x)), x


def test_register_state_at_a_cursor_replays_at_most_one_checkpoint_interval(relinked,
                                                                            monkeypatch):
    s = relinked
    monkeypatch.setattr(Session, "REG_CHECKPOINT_EVERY", 4)
    reg_replay, reg_eff = s._reg_replay_sorted()
    assert len(reg_replay) > 8
    s.register_files_at(10 ** 12)                     # builds the log
    lengths = []
    real = swi3score.registers_from_commands

    def counted(cmds, *a, **k):
        lengths.append(len(cmds))
        return real(cmds, *a, **k)
    monkeypatch.setattr(S.swi3score, "registers_from_commands", counted)
    for x in reg_eff:
        s.register_files_at(x)
    assert lengths and max(lengths) <= 4


def test_the_core_continues_a_replay_from_a_snapshot():
    """registers_from_commands(rest, start=registers_from_commands(prefix)) equals the whole
    replay, overrides folded after, across writes, commits, reads and a write-1-to-clear."""
    devstat, nxt = 0x1021, 0x1081
    replay = [
        {"is_write": True, "device_mask": 0b11, "address": nxt, "data": b"\x07"},
        {"is_read": True, "device_mask": 0b01, "address": devstat, "data": b"\x03"},
        {"is_commit": True, "commit_confirmed": True, "group_mask": 1, "device_mask": 0b01},
        {"is_write": True, "device_mask": 0b01, "address": devstat, "data": b"\x01"},
        {"is_write": True, "device_mask": 0b10, "address": nxt, "data": b"\x09"},
        {"is_read": True, "device_mask": 0b10, "address": nxt + 0x40, "data": b"\x04"},
        {"is_commit": True, "commit_confirmed": True, "group_mask": 1, "device_mask": 0b10},
    ]
    overrides = [(0, nxt, 0x0B)]
    whole = swi3score.registers_from_commands(replay, register_overrides=overrides)
    for k in range(len(replay) + 1):
        start = swi3score.registers_from_commands(replay[:k])
        got = swi3score.registers_from_commands(replay[k:], register_overrides=overrides,
                                                start=start)
        assert got == whole, k
