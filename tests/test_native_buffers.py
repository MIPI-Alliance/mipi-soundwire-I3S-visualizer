"""Caller buffers the native core reads (bindings.cpp edgeArray, decode_saleae_v3_deltas).

RULE: a native call reads a caller's buffer only through an immutable `bytes` owner or its own
copy, so a decode is a function of the array's contents when the call was made.
"""
from __future__ import annotations

import sys

import numpy as np
import pytest
import swi3score
from native_states import run_child

from swi3s_studio.ingest.transitions import build_capture_from_levels


def _edges():
    cap = build_capture_from_levels(swi3score.make_demo_levels(64))
    return (np.array(cap.clock_edges, np.uint64), np.array(cap.data_edges, np.uint64),
            bool(cap.initial_clock), bool(cap.initial_data), int(cap.sample_rate_hz))


def _decode(src):
    d = swi3score.Decoder(src, swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    return [(c["start_sample"], c["data"]) for c in d.commands()]


@pytest.fixture(scope="module")
def control():
    clock, data, ic, idata, rate = _edges()
    return _decode(swi3score.TransitionSampleSource(clock, data, ic, idata, rate))


REWRITES = {
    "reverse_tail": lambda a: a.__setitem__(slice(len(a) // 2, None), a[len(a) // 2:][::-1]),
    "zero_tail": lambda a: a.__setitem__(slice(len(a) // 2, None), 0),
    "plus_one": lambda a: a.__iadd__(1),
    "huge": lambda a: a.__setitem__(slice(len(a) // 2, None), 1 << 63),
}


@pytest.mark.parametrize("rewrite", sorted(REWRITES))
def test_writeable_edge_array_is_copied(control, rewrite):
    clock, data, ic, idata, rate = _edges()
    src = swi3score.TransitionSampleSource(clock, data, ic, idata, rate)
    REWRITES[rewrite](clock)
    assert _decode(src) == control


def test_flipped_read_only_array_is_copied(control):
    clock, data, ic, idata, rate = _edges()
    clock.flags.writeable = False
    src = swi3score.TransitionSampleSource(clock, data, ic, idata, rate)
    clock.flags.writeable = True
    REWRITES["reverse_tail"](clock)
    assert _decode(src) == control


def test_read_only_view_of_mutable_memory_is_copied(control):
    clock, data, ic, idata, rate = _edges()
    store = bytearray(clock.tobytes())
    view = np.frombuffer(memoryview(store).toreadonly(), np.uint64)
    src = swi3score.TransitionSampleSource(view, data, ic, idata, rate)
    store[len(store) // 2:] = bytes(len(store) - len(store) // 2)
    assert _decode(src) == control


@pytest.mark.parametrize("opener", ["memmap_r", "mmap_access_read"])
def test_file_backed_array_is_copied(control, tmp_path, opener):
    import mmap
    clock, data, ic, idata, rate = _edges()
    path = tmp_path / "clock.bin"
    path.write_bytes(clock.tobytes())
    if opener == "memmap_r":
        arr = np.memmap(path, np.uint64, mode="r")
    else:
        with open(path, "rb") as f:
            arr = np.frombuffer(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ), np.uint64)
    src = swi3score.TransitionSampleSource(arr, data, ic, idata, rate)
    with open(path, "r+b") as w:          # another handle rewrites the file
        w.seek(len(clock) * 4)
        w.write(bytes(len(clock) * 4))
    assert _decode(src) == control


def test_bytes_owned_array_is_viewed(control):
    clock, data, ic, idata, rate = _edges()
    view = np.frombuffer(clock.tobytes(), np.uint64)
    before = sys.getrefcount(view)
    src = swi3score.TransitionSampleSource(view, data, ic, idata, rate)
    assert sys.getrefcount(view) == before + 1      # held as the source's owner: no copy
    with pytest.raises(ValueError):
        view.flags.writeable = True
    assert _decode(src) == control


def test_a_mutable_array_is_not_held(control):
    clock, data, ic, idata, rate = _edges()
    before = sys.getrefcount(clock)
    swi3score.TransitionSampleSource(clock, data, ic, idata, rate)
    assert sys.getrefcount(clock) == before


@pytest.mark.parametrize("which", ["clock", "data", "dp", "checked"])
def test_edge_array_must_not_descend(which):
    clock, data, ic, idata, rate = _edges()
    bad = (clock if which != "data" else data).copy()
    bad[7], bad[8] = bad[8], bad[7]
    with pytest.raises(ValueError, match=r"index 8"):
        if which == "clock":
            swi3score.TransitionSampleSource(bad, data, ic, idata, rate)
        elif which == "data":
            swi3score.TransitionSampleSource(clock, bad, ic, idata, rate)
        elif which == "dp":
            swi3score.DlvSampleSource(bad, ic, rate, 4, 10.0)
        else:
            swi3score.checked_edges(bad, "clock_edges")


def _source(which, bad):
    clock, data, ic, idata, rate = _edges()
    if which == "clock":
        return swi3score.TransitionSampleSource(bad, data, ic, idata, rate)
    if which == "data":
        return swi3score.TransitionSampleSource(clock, bad, ic, idata, rate)
    if which == "dp":
        return swi3score.DlvSampleSource(bad, ic, rate, 4, 10.0)
    return swi3score.checked_edges(bad, "edges")


EDGE_NAMES = {"clock": "clock_edges", "data": "data_edges", "dp": "dp_edges", "checked": "edges"}


@pytest.mark.parametrize("shape", [(2, 3), (1, 6), (6, 1), (1, 2, 3)])
@pytest.mark.parametrize("which", sorted(EDGE_NAMES))
def test_an_edge_array_that_is_not_one_dimensional_is_refused(which, shape):
    """As hold_edges refuses it, whatever the values: a view of checked edges included."""
    flat = swi3score.checked_edges(np.arange(6, dtype=np.uint64))
    for bad in (np.arange(6, dtype=np.uint64).reshape(shape), flat.reshape(shape),
                np.arange(6, dtype=np.int64).reshape(shape)):
        with pytest.raises(ValueError, match=f"{EDGE_NAMES[which]} is a {len(shape)}-dimensional "
                                             f"array; an edge array is one-dimensional"):
            _source(which, bad)
    assert not swi3score.edge_array_is_checked(flat.reshape(shape))


@pytest.mark.parametrize("which", sorted(EDGE_NAMES))
def test_an_edge_at_or_past_2_63_is_refused(which):
    """As hold_edges refuses it; 2**63 - 1 is the largest edge a source takes."""
    top = np.array([1, 2 ** 63 - 1], np.uint64)
    assert swi3score.checked_edges(top).tolist() == top.tolist()
    for last in (2 ** 63, 2 ** 64 - 1):
        bad = np.array([1, 2, last], np.uint64)
        with pytest.raises(ValueError, match=rf"{EDGE_NAMES[which]} holds the sample {last}, "
                                             rf"past 2\*\*63 - 1"):
            _source(which, bad)


NOT_ARRAYS = {"ragged": [[1, 2], [3]], "ragged_deep": [1, [2, 3]], "object": object(),
              "text": "abc"}


@pytest.mark.parametrize("arg", ["ragged", "ragged_deep"])   # the others are 0-d arrays
@pytest.mark.parametrize("which", ["clock", "data", "dp"])
def test_an_edge_argument_that_is_no_array_raises_type_error(which, arg):
    clock, data, ic, idata, rate = _edges()
    bad = NOT_ARRAYS[arg]
    with pytest.raises(TypeError, match=f"{which}_edges is not an array of sample numbers"):
        if which == "clock":
            swi3score.TransitionSampleSource(bad, data, ic, idata, rate)
        elif which == "data":
            swi3score.TransitionSampleSource(clock, bad, ic, idata, rate)
        else:
            swi3score.DlvSampleSource(bad, ic, rate, 4, 10.0)


@pytest.mark.parametrize("dtype", [np.float64, np.float32, np.complex128, object, "U4"])
@pytest.mark.parametrize("which", ["clock", "data", "dp", "checked"])
def test_an_edge_array_of_another_dtype_raises_type_error(which, dtype):
    clock, data, ic, idata, rate = _edges()
    bad = np.arange(1, 9).astype(dtype)
    name = {"clock": "clock_edges", "data": "data_edges", "dp": "dp_edges", "checked": "edges"}
    with pytest.raises(TypeError, match=f"{name[which]} has dtype "):
        if which == "clock":
            swi3score.TransitionSampleSource(bad, data, ic, idata, rate)
        elif which == "data":
            swi3score.TransitionSampleSource(clock, bad, ic, idata, rate)
        elif which == "dp":
            swi3score.DlvSampleSource(bad, ic, rate, 4, 10.0)
        else:
            swi3score.checked_edges(bad)


@pytest.mark.parametrize("arg", sorted(NOT_ARRAYS))
def test_a_v3_buffer_that_is_no_byte_array_raises_type_error(arg):
    with pytest.raises(TypeError, match="buf is not a byte buffer"):
        swi3score.decode_saleae_v3_deltas(NOT_ARRAYS[arg], 0, 1)


def test_equal_neighbours_are_accepted():
    clock, data, ic, idata, rate = _edges()
    tied = np.insert(data, 5, data[5])
    swi3score.TransitionSampleSource(clock, tied, ic, idata, rate)


@pytest.mark.parametrize("dtype", [np.int64, np.int32, np.uint32, np.uint16])
def test_other_integer_dtypes_decode_alike(control, dtype):
    clock, data, ic, idata, rate = _edges()
    if np.iinfo(dtype).max < int(clock[-1]):
        pytest.skip("edges do not fit the dtype")
    src = swi3score.TransitionSampleSource(clock.astype(dtype), data.astype(dtype), ic,
                                           idata, rate)
    assert _decode(src) == control


def test_negative_signed_edge_raises():
    clock, data, ic, idata, rate = _edges()
    neg = clock.astype(np.int64)
    neg[0] = -1
    with pytest.raises(ValueError, match="negative"):
        swi3score.TransitionSampleSource(neg, data, ic, idata, rate)


def _v3(content: bytes) -> list:
    return swi3score.decode_saleae_v3_deltas(np.frombuffer(content, np.uint8), 0,
                                             len(content)).tolist()


@pytest.mark.parametrize("mib", [4, 16])
@pytest.mark.parametrize("direction", ["single_to_multi", "multi_to_single", "same"])
def test_v3_deltas_result_is_one_snapshot(mib, direction):
    out = run_child(f"""
        n = {mib} << 20
        single = np.full(n, 0x05, np.uint8)
        multi = np.tile(np.array([0x41, 0x81, 0x02], np.uint8), n // 3 + 1)[:n]
        a, b = {{"single_to_multi": (single, multi), "multi_to_single": (multi, single),
                 "same": (single, single.copy())}}[{direction!r}]
        buf = a.copy()
        expect = swi3score.decode_saleae_v3_deltas(a.copy(), 0, n)
        box = []
        r = during("v3_deltas.pass2",
                   lambda: box.append(swi3score.decode_saleae_v3_deltas(buf, 0, n)),
                   lambda: buf.__setitem__(slice(None), b))
        print(r, np.array_equal(box[0], expect))
    """)
    assert out == "ACCEPTED True"


def test_v3_deltas_range_past_the_end_raises():
    with pytest.raises(ValueError, match="past end"):
        swi3score.decode_saleae_v3_deltas(np.zeros(4, np.uint8), 2, 3)


def test_v3_deltas_overflow_raises():
    with pytest.raises(ValueError, match="too long"):
        _v3(bytes([0x7F] + [0xFF] * 12 + [0x00]))


# One 9-byte delta code: an MSB digit, seven interior digits and a terminal digit.
_CODE9 = bytes([0x41] + [0x80] * 7 + [0x01])


@pytest.mark.parametrize("owner", ["bytes", "bytes_slice", "bytearray", "writeable_array"])
@pytest.mark.parametrize("window", ["whole", "tail_half", "middle_code"])
def test_v3_deltas_copy_only_what_a_caller_can_change(owner, window):
    import tracemalloc
    raw = _CODE9 * 100_000
    n = len(raw)
    off, nbytes = {"whole": (0, n), "tail_half": (n // 2 // 9 * 9, n - n // 2 // 9 * 9),
                   "middle_code": (9 * 500, 9)}[window]
    buf = {"bytes": lambda: np.frombuffer(raw, np.uint8),
           "bytes_slice": lambda: np.frombuffer(raw, np.uint8)[:],
           "bytearray": lambda: np.frombuffer(bytearray(raw), np.uint8),
           "writeable_array": lambda: np.frombuffer(raw, np.uint8).copy()}[owner]()
    out_bytes = nbytes // 9 * 8
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        r = swi3score.decode_saleae_v3_deltas(buf, off, nbytes)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert r.size == nbytes // 9 and int(r[0]) == 128 ** 8 + 2
    copied = peak - base - out_bytes
    if owner.startswith("bytes") and owner != "bytearray":
        assert copied < 64 << 10
    else:
        assert nbytes <= copied < nbytes + (64 << 10)


_V3 = bytes([0x05, 0xAC, 0x02, 0x01])       # the deltas 6, 13827 and 2
_V3_DELTAS = [6, 13827, 2]


@pytest.mark.parametrize("kind", ["bytes", "bytearray", "memoryview", "memoryview-c", "mmap",
                                  "uint8", "int8", "uint8-2d", "uint8-strided", "uint16",
                                  "int64", "list"])
def test_a_v3_buffer_of_every_named_kind_decodes_alike(kind, tmp_path):
    """Every byte buffer the docstring names decodes the same bytes to the same deltas."""
    if kind == "mmap":
        import mmap
        path = tmp_path / "v3.bin"
        path.write_bytes(_V3)
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as m:
            assert swi3score.decode_saleae_v3_deltas(m, 0, 4).tolist() == _V3_DELTAS
        return
    buf = {"bytes": _V3, "bytearray": bytearray(_V3), "memoryview": memoryview(_V3),
           "memoryview-c": memoryview(_V3).cast("c"),
           "uint8": np.frombuffer(_V3, np.uint8), "int8": np.frombuffer(_V3, np.int8),
           "uint8-2d": np.frombuffer(_V3, np.uint8).reshape(2, 2),
           "uint8-strided": np.frombuffer(bytes(b for c in _V3 for b in (c, 0)), np.uint8)[::2],
           "uint16": np.array(list(_V3), np.uint16), "int64": np.array(list(_V3), np.int64),
           "list": list(_V3)}[kind]
    assert swi3score.decode_saleae_v3_deltas(buf, 0, 4).tolist() == _V3_DELTAS


@pytest.mark.parametrize("at", [0, 2, 3])
@pytest.mark.parametrize("value", [-1, 256, 2**40])
@pytest.mark.parametrize("kind", ["list", "int64", "uint16"])
def test_a_v3_element_outside_a_byte_raises_value_error_naming_it(kind, value, at):
    elements = list(_V3)
    elements[at] = value
    if kind == "uint16" and not 0 <= value <= 0xFFFF:
        pytest.skip("not a uint16")
    buf = elements if kind == "list" else np.array(elements, getattr(np, kind))
    with pytest.raises(ValueError, match=f"buf element {at} is {value}, outside 0..255"):
        swi3score.decode_saleae_v3_deltas(buf, 0, 4)


@pytest.mark.parametrize("buf", [[5.0, 172.0, 2.0, 1.0], np.array([1, 0, 1, 1], bool),
                                 [True, False, True, True], memoryview(bytes([1, 0, 1, 1])).cast("?"),
                                 np.array([5, 172, 2, 1], np.float32), "abcd"],
                         ids=["float list", "bool", "bool list", "bool memoryview", "float32",
                              "str"])
def test_a_v3_buffer_of_non_integers_raises_type_error(buf):
    with pytest.raises(TypeError, match="buf is not a byte buffer: its elements are"):
        swi3score.decode_saleae_v3_deltas(buf, 0, 4)


def test_a_v3_buffer_that_is_not_contiguous_raises_type_error():
    strided = memoryview(bytes(b for c in _V3 for b in (c, 0)))[::2]
    with pytest.raises(TypeError, match="items are not contiguous"):
        swi3score.decode_saleae_v3_deltas(strided, 0, 4)


def test_a_v3_buffer_of_wide_items_raises_type_error():
    import array
    with pytest.raises(TypeError, match="items are 4 bytes wide"):
        swi3score.decode_saleae_v3_deltas(array.array("i", [5, 172, 2, 1]), 0, 4)
