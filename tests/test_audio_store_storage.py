"""Where an audio store's per-sample arrays live, and who owns their files: a large capture's
store keeps every per-sample array in read-only mapped files of a scratch folder of its own;
a refused file moves the audio to RAM with an import warning naming the reason; each file is
released once, when its last view is dropped; a killed run's scratch folder is swept at the
next start."""
from __future__ import annotations

import ast
import contextlib
import errno
import gc
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import fault_fs
import numpy as np
import pytest

from swi3s_studio import fsutil, import_notes
from swi3s_studio.session import Session
from swi3s_studio.store.arrays import Arrays
from swi3s_studio.store.audio_store import AudioStore, StreamProcessing

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def large(monkeypatch):
    monkeypatch.setattr(Session, "LARGE_CAPTURE_AUDIO_BYTES", -1)


def _arrays_of(store):
    """Every array the store keeps, by where it is kept."""
    out = {}
    for name, value in vars(store).items():
        if isinstance(value, dict):
            for k, v in value.items():
                if isinstance(v, np.ndarray):
                    out[(name, k)] = v
                elif hasattr(v, "gaps"):
                    out[(name, k, "gaps")] = v.gaps
                elif name == "_pyramids":
                    for i, (_f, lo, hi) in enumerate(v):
                        out[(name, k, i, "min")], out[(name, k, i, "max")] = lo, hi
    return out


def _exercised(store):
    dev, dp = store.streams()[0]
    store.envelope(dev, dp, 0, 0, len(store.samples(dev, dp, 0)), 64)
    store.set_processing(dev, dp, StreamProcessing(gain_db=3.0))
    store.envelope(dev, dp, 0, 0, len(store.samples(dev, dp, 0)), 64)
    return store


def test_disk_store_keeps_no_per_sample_array_in_ram(large):
    """Every array a large capture's store keeps whose length grows with the capture (samples,
    positions, gaps, render pyramid, Filter & Gain results) is a read-only map of a file."""
    store = _exercised(Session.from_demo(32).audio_store())
    kept = _arrays_of(store)
    assert any(k[0] == "_pyramids" for k in kept) and any(k[0] == "_raw" for k in kept)
    in_ram = [k for k, a in kept.items() if a.size and not isinstance(a, np.memmap)]
    assert in_ram == []
    assert all(not a.flags.writeable for a in kept.values())


@pytest.mark.parametrize("err", fault_fs.SCRATCH_ERRNOS, ids=errno.errorcode.get)
@pytest.mark.parametrize("point", fault_fs.SCRATCH_POINTS)
def test_refused_write_falls_back_to_memory(large, monkeypatch, point, err):
    """A large capture opens when the temporary folder refuses a file at any point: every
    array equals the RAM build, and the import warning names the system's reason."""
    s = Session.from_demo(32)
    want = AudioStore.from_audio_columns(s.audio_columns(), s.decoder.audio_sample_rates(),
                                         capture_rate_hz=s.sample_rate_hz)
    fault_fs.refuse_scratch(monkeypatch, point, err)
    with import_notes.collect() as notes:
        store = s.audio_store()
    for key in want._channels:
        assert np.array_equal(store.samples(*key), want.samples(*key))
        assert np.array_equal(store.sample_positions(*key), want.sample_positions(*key))
    assert any(os.strerror(err) in n.message and "held in memory" in n.message for n in notes)


@pytest.mark.parametrize("after", ["filter and gain", "evenly spaced", "export resampling"])
def test_a_refusal_after_the_build_reaches_the_stores_notes_once(monkeypatch, tmp_path, after):
    """A temporary folder that refuses a file after the build moves the audio to RAM and puts
    its note in `AudioStore.notes` once, however many arrays follow it."""
    from fractions import Fraction

    from audio_streams import Config, generate
    from test_audio_transport import columns
    s = generate(Config([(0, 0.05), (0, 0.06), (0, 0.07), (0, 0.08)], rows=4,
                        skip=Fraction(147, 160), intervals=3000))
    store = AudioStore.from_audio_columns(columns(s), {}, arrays=Arrays.on_disk(),
                                          capture_rate_hz=48e6)
    before = list(store.notes)
    fault_fs.refuse_scratch(monkeypatch, "first file", errno.ENOSPC)
    for _ in range(2):
        if after == "filter and gain":
            store.set_processing(0, 1, StreamProcessing(gain_db=3.0, highpass_hz=100.0))
        elif after == "evenly spaced":
            store.set_evenly_spaced(0, 1, True)
            store.set_evenly_spaced(0, 1, False)
        else:
            store.export_wav(0, 1, str(tmp_path / "x.wav"), target_rate=44_100.0)
    held = [n for n in store.notes[len(before):] if "held in memory" in n]
    assert store.notes[:len(before)] == before and len(held) == 1, store.notes


def test_a_refusal_after_the_build_is_given_to_the_listener_once_when_the_move_takes_effect(
        monkeypatch):
    """The store's listener gets the move's note once, when the move has taken effect and the
    note is in `notes`, however many arrays follow it."""
    from fractions import Fraction

    from audio_streams import Config, generate
    from test_audio_transport import columns
    s = generate(Config([(0, 0.05), (0, 0.06)], rows=4, skip=Fraction(147, 160),
                        intervals=3000))
    store = AudioStore.from_audio_columns(columns(s), {}, arrays=Arrays.on_disk(),
                                          capture_rate_hz=48e6)
    got = []
    store.on_note(lambda note: got.append((note, list(store.notes))))
    fault_fs.refuse_scratch(monkeypatch, "first file", errno.ENOSPC)
    for _ in range(2):
        store.set_processing(0, 1, StreamProcessing(gain_db=3.0, highpass_hz=100.0))
    assert len(got) == 1 and "held in memory" in got[0][0] and got[0][0] in got[0][1]
    assert store.notes.count(got[0][0]) == 1


def test_a_refusal_after_the_open_is_an_import_warning_of_the_capture(large, monkeypatch):
    """A session's store whose temporary folder refuses a file after the open gives the move
    to RAM as an import warning of the capture, once, when the move happens."""
    s = Session.from_demo(4000)
    with import_notes.collect() as at_open:
        store = s.audio_store()
    assert at_open == []
    dev, dp = store.streams()[0]
    fault_fs.refuse_scratch(monkeypatch, "first file", errno.ENOSPC)
    with import_notes.collect() as later:
        store.envelope(dev, dp, 0, 0, len(store.samples(dev, dp, 0)), 64)
        store.set_processing(dev, dp, StreamProcessing(gain_db=3.0))
    assert [(n.source, "held in memory" in n.message) for n in later] == [(s.source_label(), True)]


@pytest.mark.parametrize("point", fault_fs.SCRATCH_SHORT)
def test_a_short_write_is_completed_or_moves_to_memory(large, monkeypatch, point):
    """A scratch write that comes up short is written on until every byte is in the file, or,
    where a write fails or writes nothing, moves the audio to RAM with an import warning: every
    array equals the RAM build either way, so no sample reads as an unwritten zero."""
    s = Session.from_demo(32)
    want = AudioStore.from_audio_columns(s.audio_columns(), s.decoder.audio_sample_rates(),
                                         capture_rate_hz=s.sample_rate_hz)
    fault_fs.refuse_scratch(monkeypatch, point)
    with import_notes.collect() as notes:
        store = s.audio_store()
    for key in want._channels:
        assert np.array_equal(store.samples(*key), want.samples(*key))
        assert np.array_equal(store.sample_positions(*key), want.sample_positions(*key))
    on_disk = isinstance(store.samples(*next(iter(want._channels))), np.memmap)
    held = [n.message for n in notes if "held in memory" in n.message]
    assert (on_disk, len(held)) == ((True, 0) if point == "short write" else (False, 1)), held


@pytest.mark.parametrize("point", fault_fs.SCRATCH_SHORT)
def test_a_short_write_keeps_every_block(monkeypatch, tmp_path, point):
    """Three arrays of three blocks each, the third written short: a write completed in
    pieces is on disk exactly; one that fails or writes nothing moves to RAM, exact, and its
    file is released."""
    folder = tmp_path / "a"
    folder.mkdir()
    fault_fs.refuse_scratch(monkeypatch, point)
    arrays = Arrays(str(folder))
    data = np.arange(1, 31, dtype=np.int64) * 7
    got = [arrays.put(name, np.int64, 30, ((o, data[o:o + 10]) for o in (20, 0, 10)))
           for name in "xyz"]
    assert all(np.array_equal(g, data) for g in got)
    assert [isinstance(g, np.memmap) for g in got] == [True, True, point == "short write"]
    assert (arrays.note is None) == (point == "short write")
    assert len(list(folder.iterdir())) == (3 if point == "short write" else 2)


def _refuse_chunk(monkeypatch, k):
    """Make every scratch file refuse its k-th chunk with ENOSPC."""
    real = fsutil.Handle.fill

    def fill(self, size, chunks, done):
        def counted():
            for i, chunk in enumerate(chunks, 1):
                if i == k:
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
                yield chunk
        real(self, size, counted(), done)
    monkeypatch.setattr(fsutil.Handle, "fill", fill)


@pytest.mark.parametrize("k", [1, 2, 3])
def test_fallback_mid_array_keeps_every_block(monkeypatch, tmp_path, k):
    """A write refused at the k-th of three blocks keeps every block: those written are read
    back from the file, the rest go to RAM, and the file is released."""
    folder = tmp_path / "a"
    folder.mkdir()
    _refuse_chunk(monkeypatch, k)
    arrays = Arrays(str(folder))
    data = np.arange(30, dtype=np.int64) * 7
    blocks = ((o, data[o:o + 10]) for o in (20, 0, 10))          # in any order
    got = arrays.put("x", np.int64, 30, blocks)
    assert np.array_equal(got, data) and not isinstance(got, np.memmap)
    assert arrays.folder is None and "held in memory" in arrays.note
    assert not folder.exists()
    later = arrays.put("y", np.int32, 3, [(0, np.array([1, 2, 3]))])
    assert not isinstance(later, np.memmap)


@pytest.mark.parametrize("error", [MemoryError, KeyboardInterrupt, ValueError])
def test_an_error_other_than_oserror_removes_the_file_and_is_raised(tmp_path, error):
    folder = tmp_path / "a"
    folder.mkdir()
    other = folder / "other"
    other.write_bytes(b"")                             # keeps the folder

    def blocks():
        yield 0, np.ones(10, np.int64)
        raise error("the source")
    arrays = Arrays(str(folder))
    with pytest.raises(error, match="the source"):
        arrays.put("y", np.int64, 20, blocks())
    assert [p.name for p in folder.iterdir()] == ["other"] and arrays.folder == str(folder)


def test_an_oserror_from_the_source_is_raised_as_its_own_with_no_move_to_ram(tmp_path):
    """An OSError the blocks' source raises is the source's error, not the folder's refusal:
    it is raised, the file is removed, no note is added and later arrays still go to files."""
    folder = tmp_path / "a"
    folder.mkdir()
    other = folder / "other"
    other.write_bytes(b"")                             # keeps the folder

    def blocks():
        yield 0, np.ones(10, np.int64)
        raise OSError(errno.EIO, "the source could not be read")
    arrays = Arrays(str(folder))
    with pytest.raises(OSError, match="the source could not be read"):
        arrays.put("y", np.int64, 20, blocks())
    assert [p.name for p in folder.iterdir()] == ["other"]
    assert arrays.folder == str(folder) and arrays.note is None and arrays.notes == []
    assert isinstance(arrays.put("z", np.int64, 3, [(0, np.arange(3))]), np.memmap)


@pytest.mark.parametrize("error", [OSError(errno.EIO, "the source could not be read"),
                                   ValueError("the source"), MemoryError("the source"),
                                   KeyboardInterrupt("the source")], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("k", [1, 2])
def test_a_source_failing_after_a_refusal_removes_the_file_and_is_raised(monkeypatch, tmp_path,
                                                                         error, k):
    """A source that fails while the rest of its blocks move to RAM after a refused write: its
    own error is raised, the file is removed, no note is added and the folder is kept."""
    folder = tmp_path / "a"
    folder.mkdir()
    (folder / "other").write_bytes(b"")                # keeps the folder
    _refuse_chunk(monkeypatch, k)

    def blocks():
        for off in range(0, 30, 10):
            yield off, np.ones(10, np.int64)
        raise error
    arrays = Arrays(str(folder))
    with pytest.raises(type(error)) as info:
        arrays.put("x", np.int64, 40, blocks())
    assert info.value is error
    assert [p.name for p in folder.iterdir()] == ["other"]
    assert arrays.folder == str(folder) and arrays.note is None and arrays.notes == []


def test_the_move_to_ram_holds_one_block_beyond_the_array(monkeypatch, tmp_path):
    """A write refused at the first block moves the array to RAM block by block: the peak
    traced RAM beyond the array it returns stays within a few blocks."""
    import tracemalloc
    n, block = 4 << 20, 1 << 15                        # 32 MiB of int64 in 256 KiB blocks
    _refuse_chunk(monkeypatch, 1)
    arrays = Arrays(str(tmp_path))

    def blocks():
        for off in range(0, n, block):
            yield off, np.full(block, off, np.int64)
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        out = arrays.put("x", np.int64, n, blocks())
        peak = tracemalloc.get_traced_memory()[1] - base - out.nbytes
    finally:
        tracemalloc.stop()
    assert not isinstance(out, np.memmap) and out[-1] == n - block
    assert peak <= 8 * block * 8, peak                 # 2 MiB, against the array's 32


def test_a_failed_read_back_raises_naming_the_temporary_folder(monkeypatch, tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    _refuse_chunk(monkeypatch, 2)
    real_open = open

    def opening(path, mode="r", *a, **k):
        if "r" in mode and str(path).startswith(str(folder)):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real_open(path, mode, *a, **k)
    monkeypatch.setattr("builtins.open", opening)
    with pytest.raises(OSError, match="read back from the temporary folder") as info:
        Arrays(str(folder)).put("x", np.int64, 20, [(0, np.arange(10)), (10, np.arange(10))])
    assert info.value.__cause__.errno == errno.ENOSPC


def test_int32_saturation_rule(tmp_path):
    """An int32 array saturates at the int32 range alike in RAM and on disk; a value inside it,
    a PDM overshoot past the sample size included, is kept; other dtypes are kept as given."""
    vals = np.array([2 ** 40, -2 ** 40, 2 ** 31 - 1, -2 ** 31, 70_000, -5], dtype=np.int64)
    folder = tmp_path / "a"
    folder.mkdir()
    ram = Arrays().put("s", np.int32, 6, [(0, vals)])
    disk = Arrays(str(folder)).put("s", np.int32, 6, [(0, vals)])
    want = [2 ** 31 - 1, -2 ** 31, 2 ** 31 - 1, -2 ** 31, 70_000, -5]
    assert ram.tolist() == disk.tolist() == want
    assert Arrays().put("p", np.int64, 6, [(0, vals)]).tolist() == vals.tolist()


def test_handle_released_once(large, monkeypatch):
    """Each file is released exactly once, by its map's finalizer, however the store and its
    Session are let go of; it exists while a view of it lives and is gone after."""
    calls = {}
    real = fsutil.Handle.release

    def counting(self):
        if not self._released:
            calls[self.path] = calls.get(self.path, 0) + 1
        real(self)
    monkeypatch.setattr(fsutil.Handle, "release", counting)
    s = Session.from_demo(32)
    store = _exercised(s.audio_store())
    view = store.samples(*store.streams()[0], 0)[5:50]
    path = view.base.filename if hasattr(view.base, "filename") else store.samples(
        *store.streams()[0], 0).filename
    s.close()
    del store
    gc.collect()
    assert os.path.exists(path) and int(view[0]) == int(view[0])
    del view
    gc.collect()
    assert not os.path.exists(path)
    s.audio_store()
    s.close()
    gc.collect()
    assert calls and set(calls.values()) == {1}


def test_no_unmap_no_writable_map():
    """No module unmaps an array it handed out or maps a file writable: every np.memmap is
    opened with mode "r", and nothing calls an mmap's close."""
    found = []
    for p in sorted((ROOT / "swi3s_studio").rglob("*.py")):
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "memmap":
                    mode = [k.value for k in node.keywords if k.arg == "mode"]
                    if not (mode and isinstance(mode[0], ast.Constant) and mode[0].value == "r"):
                        found.append(f"{p.name}:{node.lineno} memmap")
                if node.func.attr == "close" and "mmap" in ast.unparse(node.func.value):
                    found.append(f"{p.name}:{node.lineno} close")
    assert found == []


_HOLDER = textwrap.dedent("""
    import sys, time
    from swi3s_studio.fsutil import Scratch
    print(Scratch.get().dir("audio"), flush=True)
    time.sleep(60)
""")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
def test_a_killed_runs_scratch_folder_is_swept_and_a_live_ones_kept(tmp_path):
    env = dict(os.environ, TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path),
               PYTHONPATH=str(ROOT))
    procs = [subprocess.Popen([sys.executable, "-c", _HOLDER], stdout=subprocess.PIPE,
                              text=True, env=env) for _ in range(2)]
    try:
        dirs = [Path(p.stdout.readline().strip()).parent for p in procs]
        os.kill(procs[0].pid, signal.SIGKILL)
        procs[0].wait()
        for d in dirs:
            os.utime(d / "owner", (0, 0))         # past SWEEP_AFTER_S
        orphan = tmp_path / (fsutil.SCRATCH_PREFIX + "orphan")
        orphan.mkdir()
        os.utime(orphan, (0, 0))                  # no owner file, past SCRATCH_STALE_S
        young = tmp_path / (fsutil.SCRATCH_PREFIX + "young")
        young.mkdir()
        assert fsutil.Scratch.sweep_stale(str(tmp_path)) == 2
        assert not dirs[0].exists() and dirs[1].exists()
        assert not orphan.exists() and young.exists()
    finally:
        for p in procs:
            p.kill()
            p.wait()
            p.stdout.close()


_EXITS = textwrap.dedent("""
    import numpy as np
    from swi3s_studio.store.arrays import Arrays
    kept = Arrays.on_disk().put("x", np.int64, 3, [(0, np.arange(3))])
    Arrays.on_disk()                                   # a folder no array is written to
    print(type(kept).__name__, flush=True)
""")


def test_a_normal_exit_removes_the_scratch_folder_and_the_first_use_sweeps(tmp_path):
    """A run that makes its scratch folder sweeps the folders of gone runs, and its normal
    exit, with a view still live, leaves no scratch folder of its own; on Windows, where a
    live map holds its file, that file and the owner file stay for the next sweep."""
    env = dict(os.environ, TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path),
               PYTHONPATH=str(ROOT))
    gone = tmp_path / (fsutil.SCRATCH_PREFIX + "gone")
    (gone / "audio-x").mkdir(parents=True)
    (gone / "owner").write_bytes(b"")
    os.utime(gone / "owner", (0, 0))
    out = subprocess.run([sys.executable, "-c", _EXITS], env=env, capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.strip() == "memmap", out.stderr
    left = [p for p in tmp_path.iterdir() if p.name.startswith(fsutil.SCRATCH_PREFIX)]
    if sys.platform != "win32":
        assert left == []
        return
    assert gone not in left and len(left) <= 1, left
    for folder in left:
        files = sorted(p.relative_to(folder).parts[0] for p in folder.rglob("*") if p.is_file())
        assert len(files) == 2 and "owner" in files, files


def test_a_file_that_cannot_go_at_exit_leaves_the_folder_to_the_next_sweep(monkeypatch, tmp_path):
    """At exit a file that cannot be removed (a live map on Windows) stays with the owner
    file, no longer held, and the next sweep removes the folder; a young owner file of a gone
    run is kept, and this process's folder always is."""
    monkeypatch.setattr(fsutil.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(fsutil.Scratch, "_the", None)
    scratch = fsutil.Scratch.get()
    root = Path(scratch.root)
    assert fsutil.Scratch.sweep_stale(str(tmp_path)) == 0 and root.exists()
    held = Path(scratch.dir("audio")) / "1-x.bin"
    held.write_bytes(b"1")
    real = os.remove

    def refuse(path, *a, **k):
        if os.fspath(path) == str(held):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        return real(path, *a, **k)
    def rmtree(path, ignore_errors=False):
        for name in os.listdir(path):
            with contextlib.suppress(OSError):
                refuse(os.path.join(path, name))
        with contextlib.suppress(OSError):
            os.rmdir(path)
    monkeypatch.setattr(fsutil.os, "remove", refuse)
    monkeypatch.setattr(fsutil.shutil, "rmtree", rmtree)
    scratch._leave()
    scratch._leave()                                    # once only
    assert sorted(p.name for p in root.rglob("*")) == ["1-x.bin", held.parent.name, "owner"]
    monkeypatch.undo()                                  # the file can go now, as at a next run
    assert fsutil.Scratch.sweep_stale(str(tmp_path)) == 0           # its owner file is young
    os.utime(root / "owner", (0, 0))
    assert fsutil.Scratch.sweep_stale(str(tmp_path)) == 1 and not root.exists()


def _remove_as_windows(path: str, held: list) -> None:
    """os.remove as Windows does it: a file one of the open descriptors `held` holds stays."""
    for fd in held:
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            raise PermissionError(errno.EACCES, "the file is open", path)
    os.remove(path)


def test_exit_removes_a_file_beside_the_subfolders_and_passes_a_folder_already_gone(
        monkeypatch, tmp_path):
    monkeypatch.setattr(fsutil.tempfile, "tempdir", str(tmp_path))
    kept, gone = fsutil.Scratch(), fsutil.Scratch()
    (Path(kept.root) / "stray").write_bytes(b"1")
    kept.dir("audio")
    os.close(gone._owner)                       # an open file cannot be removed on Windows
    gone._owner = os.open(os.devnull, os.O_RDONLY)
    for name in os.listdir(gone.root):
        _remove_as_windows(os.path.join(gone.root, name), [kept._owner, gone._owner])
    os.rmdir(gone.root)
    kept._leave()
    gone._leave()
    assert list(tmp_path.iterdir()) == []


def test_a_handle_removes_its_file_and_then_its_folder_once_empty(tmp_path):
    folder = tmp_path / "s"
    folder.mkdir()
    a, b = folder / "a", folder / "b"
    a.write_bytes(b"1")
    b.write_bytes(b"2")
    first, second = fsutil.Handle(str(a)), fsutil.Handle(str(b))
    first.release()
    assert not a.exists() and folder.exists()          # another file holds the folder
    first.release()                                     # a second release does nothing
    b.unlink()
    second.release()                                    # its file already gone: nothing raises
    assert folder.exists()
    fsutil.Handle(str(folder / "c")).release()
    assert folder.exists()


def test_a_scratch_folder_whose_owner_file_cannot_be_made_is_removed(monkeypatch, tmp_path):
    monkeypatch.setattr(fsutil.tempfile, "tempdir", str(tmp_path))
    real = os.open

    def refuse(path, *a, **k):
        if os.path.basename(path) == "owner":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return real(path, *a, **k)
    monkeypatch.setattr(fsutil.os, "open", refuse)
    with pytest.raises(OSError, match=os.strerror(errno.EMFILE)):
        fsutil.Scratch()
    assert list(tmp_path.iterdir()) == []


def test_the_sweep_skips_what_it_cannot_read(monkeypatch, tmp_path):
    """A temporary folder that cannot be listed sweeps nothing; a scratch folder that goes,
    or cannot be read, while the sweep runs is left."""
    assert fsutil.Scratch.sweep_stale(str(tmp_path / "missing")) == 0

    class Vanished:
        name, path = fsutil.SCRATCH_PREFIX + "gone", str(tmp_path / "gone")

        def is_dir(self, follow_symlinks=True):
            return True

        def stat(self, follow_symlinks=True):
            raise FileNotFoundError(errno.ENOENT, "gone")
    monkeypatch.setattr(fsutil.os, "scandir", lambda _p: [Vanished()])
    assert fsutil.Scratch.sweep_stale(str(tmp_path)) == 0


def test_exporting_a_stream_with_no_channels_is_refused(tmp_path):
    st = AudioStore.from_audio_columns(
        {k: np.zeros(0, t) for k, t in (("device", np.int32), ("dp", np.int32),
                                         ("channel", np.int32), ("sample_size", np.int32),
                                         ("value", np.uint32), ("index", np.uint64),
                                         ("start_sample", np.uint64),
                                         ("transport_row", np.int64))}, {})
    with pytest.raises(ValueError, match="device 0 dp 1 has no channels to export"):
        st.export_wav(0, 1, str(tmp_path / "x.wav"))
