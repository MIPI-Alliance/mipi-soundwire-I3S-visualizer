"""Where an audio store's per-sample arrays live: in RAM, or in files of one scratch folder,
mapped read-only (`Arrays`).

Every array is written once through `put` and handed back read-only. A file is written with
`file.write`, never through a writable map, so no handed-out view can be written and no full
volume can fault a page; its `Handle` is released by the map's finalizer alone, once the last
view of it is dropped (the mapping is closed by then, so Windows removes it too). The first
OSError from the folder or a write moves that array, and every later one, to RAM: the blocks
already written are read back, the file is released, the rest of the source is read one block at
a time, and `note` says why; the note is appended to `notes` once and, when the move takes
effect, given to `listener` if one is set, on the thread that made the move.
"""
from __future__ import annotations

import itertools
import os
import weakref
from typing import Callable, Iterable, List, Optional, Tuple

import numpy as np

from ..fsutil import Handle, Scratch

_INT32 = np.iinfo(np.int32)


def _read_only(a: np.ndarray) -> np.ndarray:
    a.flags.writeable = False
    return a


class Arrays:
    """One store's array backend: `Arrays()` keeps arrays in RAM; `Arrays.on_disk()` in a new
    scratch subfolder, or in RAM with `note` set when the folder cannot be made. `notes` is the
    list the move to RAM appends `note` to, the store's own."""

    def __init__(self, folder: Optional[str] = None, note: Optional[str] = None) -> None:
        self.folder = folder
        self.note = note
        self.notes: List[str] = [note] if note else []
        self.listener: Optional[Callable[[str], None]] = None
        self._count = 0

    @classmethod
    def on_disk(cls, kind: str = "audio") -> "Arrays":
        try:
            return cls(Scratch.get().dir(kind))
        except OSError as e:
            return cls(note=_fallback_note(e))

    def put(self, name: str, dtype, n: int,
            blocks: Iterable[Tuple[int, np.ndarray]]) -> np.ndarray:
        """An array of `n` entries of `dtype` from `blocks`, (offset, values) pairs that cover
        [0, n) once in any order, read-only. An int32 array saturates at the int32 range. An
        error from `blocks`, or one other than OSError from the write, removes the file, adds no
        note and is raised."""
        dtype = np.dtype(dtype)
        fit = (lambda b: np.clip(b, _INT32.min, _INT32.max)) if dtype == np.int32 else (lambda b: b)
        if self.folder is None or n == 0:
            out = np.empty(n, dtype=dtype)
            for off, b in blocks:
                out[off:off + len(b)] = fit(b)
            return _read_only(out)
        self._count += 1
        handle = Handle(os.path.join(self.folder, f"{self._count}-{name}.bin"))
        written: List[Tuple[int, int]] = []
        pending: List[Tuple[int, np.ndarray]] = []     # the block being written
        source_failed: List[OSError] = []
        source = iter(blocks)

        def chunks():
            while True:
                try:
                    off, b = next(source)
                except StopIteration:
                    return
                except OSError as e:
                    source_failed.append(e)
                    raise
                pending[:] = [(off, b)]
                yield off * dtype.itemsize, np.ascontiguousarray(fit(b), dtype=dtype).tobytes()

        def done():
            written.append((pending[0][0], len(pending[0][1])))
            pending.clear()
        it = chunks()
        try:
            handle.fill(n * dtype.itemsize, it, done)
            mm = np.memmap(handle.path, dtype=dtype, mode="r", shape=(n,))
        except BaseException as e:
            if isinstance(e, OSError) and not source_failed:
                rest = itertools.chain(pending, source)     # read only after the release
                return self._to_ram(e, handle, dtype, n, written, rest, fit)
            handle.release()
            raise
        weakref.finalize(mm.base, handle.release)
        return mm

    def _to_ram(self, error: OSError, handle: Handle, dtype, n: int,
                written: List[Tuple[int, int]], rest, fit) -> np.ndarray:
        """Move to RAM after `error`: the blocks already in the file are read back, the file is
        released, and then the blocks of `rest` are read one at a time. The move, and its note,
        take effect once every block is in RAM."""
        try:
            out = np.empty(n, dtype=dtype)
            if written:
                with open(handle.path, "rb") as f:
                    for off, size in written:
                        f.seek(off * dtype.itemsize)
                        out[off:off + size] = np.frombuffer(f.read(size * dtype.itemsize), dtype)
        except OSError as e:
            raise OSError(e.errno, f"the audio could not be read back from the temporary "
                                   f"folder: {e.strerror}", handle.path) from error
        finally:
            handle.release()
        for off, b in rest:
            out[off:off + len(b)] = fit(b)
        self.folder, self.note = None, _fallback_note(error)
        self.notes.append(self.note)
        if self.listener is not None:
            self.listener(self.note)
        return _read_only(out)


def _fallback_note(e: OSError) -> str:
    return f"the audio is held in memory: the temporary folder refused a file ({e.strerror or e})"
