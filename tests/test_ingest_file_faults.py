"""The capture readers and writers of the .sal, .bin, .wfm and VCD formats on a file system that
fails (`fault_fs`): a reader of a path it cannot open raises the OSError the system gives,
naming the path; a writer that fails leaves the file it replaces whole: its old content or
its new content complete.

Every file is built in the test.
"""
import errno
import os
import sys

import fault_fs as ff
import numpy as np
import pytest

from swi3s_studio.ingest import sal_export, saleae_binary, saleae_sal, vcd, wfm
from swi3s_studio.ingest.capture import Capture

READERS = {
    "bin.load_capture": lambda p: saleae_binary.load_capture(p, p + ".data", 1_000_000,
                                                             max_bytes=0),
    "bin.read_channel": saleae_binary.read_channel,
    "bin.time_span": saleae_binary.time_span,
    "sal.read_info": saleae_sal.read_info,
    "sal.load_capture": lambda p: saleae_sal.load_capture(p, 0, 1, max_bytes=0),
    "sal.window_model": saleae_sal.window_model,
    "sal.estimate_cost": saleae_sal.estimate_cost,
    "wfm.read_header": wfm.read_header,
    "wfm.read_wfm": lambda p: wfm.read_wfm(p, max_bytes=0),
    "vcd.read_info": vcd.read_info,
    "vcd.load_capture": lambda p: vcd.load_capture(p, "!", "%", max_bytes=0),
    "vcd.transition_counts_until": vcd.transition_counts_until,
}


@pytest.mark.parametrize("kind", ff.READ_FAULTS)
@pytest.mark.parametrize("reader", sorted(READERS))
def test_a_reader_of_a_path_it_cannot_open_raises_the_systems_error(tmp_path, reader, kind):
    if kind in ("no_permission", "dangling_link", "link_loop") and (
            sys.platform == "win32" or os.geteuid() == 0):
        pytest.skip("file modes and symlinks do not refuse this user here")
    path, error, number = ff.unreadable(kind, tmp_path)
    with pytest.raises(error) as e:
        READERS[reader](path)
    assert e.value.errno == number and e.value.filename == path


def test_a_folder_is_unreadable_as_the_platforms_open_names_it(tmp_path, monkeypatch):
    """On Windows, opening a folder raises PermissionError (EACCES), not IsADirectoryError."""
    import builtins

    def refuse(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(builtins, "open", refuse)
    assert ff.unreadable("directory", tmp_path) == (str(tmp_path), PermissionError, errno.EACCES)


def _capture(n=20_000) -> Capture:
    rng = np.random.default_rng(1)
    clk = np.cumsum(rng.integers(1, 3000, n)).astype(np.uint64)
    dat = np.cumsum(rng.integers(1, 9000, n // 3)).astype(np.uint64)
    return Capture(clock_edges=clk, data_edges=dat, initial_clock=False, initial_data=True,
                   sample_rate_hz=500_000_000, source="test")


WRITERS = {
    "export_sal": lambda cap, p: sal_export.export_sal(cap, p),
    "write_channel": lambda cap, p: saleae_binary.write_channel(
        p, cap.initial_clock, cap.clock_edges.astype("<f8") / cap.sample_rate_hz),
}
READ_BACK = {
    "export_sal": lambda p: saleae_sal.load_capture(p, 0, 1, max_bytes=0).clock_edges,
    "write_channel": lambda p: np.round(saleae_binary.read_channel(p).times_s * 500_000_000),
}
WRITE_FAULTS = ("efbig", "replace_fails", "staging_enospc", "close_fails")


@pytest.mark.parametrize("fault", WRITE_FAULTS)
@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_failed_capture_write_leaves_the_file_it_replaces_whole(tmp_path, monkeypatch,
                                                                  writer, fault):
    if fault == "efbig" and sys.platform == "win32":
        pytest.skip("RLIMIT_FSIZE is POSIX")
    cap = _capture()
    target = tmp_path / "out.bin"
    target.write_bytes(ff.OLD)
    with ff.inject(monkeypatch, fault):
        try:
            WRITERS[writer](cap, str(target))
            failed = None
        except OSError as e:
            failed = e
    monkeypatch.undo()
    assert ff.leftovers(str(tmp_path), {"out.bin"}) == []
    if target.read_bytes() != ff.OLD:          # the old file, or the new one complete
        assert np.array_equal(READ_BACK[writer](str(target)), cap.clock_edges)
    assert fault == "staging_enospc" or failed is not None, "the fault did not reach the write"
