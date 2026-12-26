"""The native objects' state contract (native/swi3score/Guard.h; oracle tests/native_states.py).

A call made in the wrong state raises RuntimeError and changes nothing; no call waits; a
source is read by one Decoder run; window reads change nothing a later call reports. The
concurrent rows park the holding call at a test pause point, so they are deterministic.
"""
from __future__ import annotations

import pytest
import swi3score
from native_states import KINDS, run_child

GUARDED = ("Decoder", "TransitionSampleSource", "MemorySampleSource", "DlvSampleSource",
           "VcdScanner")


def test_every_bound_call_is_in_the_state_table():
    table = swi3score._call_states()
    missing = []
    for cls in GUARDED:
        for name in dir(getattr(swi3score, cls)):
            if name.startswith("_") or name in ("capture", "counts"):
                continue
            if f"{cls}.{name}" not in table:
                missing.append(f"{cls}.{name}")
    assert not missing
    names = {"idle", "running", "done", "released", "consumed", "decoded"}
    assert all(v == "any" or set(v.split("|")) <= names for v in table.values())


DURING_RUN = {
    "second_run": "swi3score.Decoder(s, settings(KIND)).run()",
    "decode_symbols": "window(KIND, s)",
    "bit_samples_window": "d.bit_samples_window(0, 1000)",
    "commands": "d.commands()",
    "audio": "d.audio()",
    "audio_columns": "d.audio_columns()",
    "release_audio": "d.release_audio()",
    "config_dataports": "d.config_dataports()",
    "committed_registers": "d.committed_registers()",
    "segments": "d.segments()",
    "column_count": "d.column_count",
}


@pytest.mark.parametrize("call", sorted(DURING_RUN))
@pytest.mark.parametrize("kind", KINDS)
def test_call_during_run_raises_and_the_run_is_unchanged(kind, call):
    out = run_child(f"""
        KIND = {kind!r}
        _, ref = decoded(KIND)
        control = sig(ref)
        s = src(KIND); d = swi3score.Decoder(s, settings(KIND))
        r = during("run", d.run, lambda: {DURING_RUN[call]})
        print(r, sig(d) == control)
    """)
    assert out == "REFUSED True"


def test_source_accessor_during_run_raises():
    out = run_child("""
        s = src("dlv"); d = swi3score.Decoder(s, settings("dlv"))
        print(during("run", d.run, lambda: s.recovered_row_syncs()))
    """)
    assert out == "REFUSED"


@pytest.mark.parametrize("call", ["commands", "audio", "audio_columns", "release_audio",
                                  "config_dataports", "segments", "bit_samples_window"])
@pytest.mark.parametrize("kind", KINDS)
def test_result_accessor_before_run_raises_and_changes_nothing(kind, call):
    expr = DURING_RUN[call]
    out = run_child(f"""
        KIND = {kind!r}
        _, ref = decoded(KIND)
        s = src(KIND); d = swi3score.Decoder(s, settings(KIND))
        r1 = call(lambda: {expr}); r2 = call(lambda: {expr})
        d.run()
        print(r1, r2, sig(d) == sig(ref))
    """)
    assert out == "REFUSED REFUSED True"


@pytest.mark.parametrize("kind", KINDS)
def test_release_audio_refused_while_audio_columns_fills(kind):
    out = run_child(f"""
        s, d = decoded({kind!r})
        control = sig(d)
        box = []
        r = during("audio_columns.fill", lambda: box.append(d.audio_columns()),
                   d.release_audio)
        a = box[0]
        same = control.endswith(hashlib.md5(a["value"].tobytes()
                                + a["start_sample"].tobytes()).hexdigest()[:8])
        print(r, same, call(d.release_audio), call(d.audio_columns))
    """)
    assert out == "REFUSED True ACCEPTED REFUSED"


@pytest.mark.parametrize("after", ["after_run", "after_window"])
@pytest.mark.parametrize("kind", KINDS)
def test_used_source_cannot_be_run_again(kind, after):
    extra = "window(KIND, s, d)" if after == "after_window" else "None"
    out = run_child(f"""
        KIND = {kind!r}
        s, d = decoded(KIND)
        {extra}
        print(call(lambda: swi3score.Decoder(s, settings(KIND)).run()))
    """)
    assert out == "REFUSED"


@pytest.mark.parametrize("kind", KINDS)
def test_a_window_read_source_cannot_then_be_decoded(kind):
    # A window read on a fresh source moves its cursor; a run after it would decode from
    # there. The run is refused instead of decoding a part of the capture.
    out = run_child(f"""
        KIND = {kind!r}
        s = src(KIND)
        window(KIND, s)
        print(call(lambda: swi3score.Decoder(s, settings(KIND)).run()))
    """)
    assert out == "REFUSED"


@pytest.mark.parametrize("at", [0, -1])
@pytest.mark.parametrize("reader", ["decode_symbols", "bit_samples_window"])
def test_window_reads_freeze_recovered_values(reader, at):
    expr = (f"swi3score.decode_symbols(s, d.segments()[{at}]['column_count'], 50, "
            f"d.segments()[{at}]['start_ui'] + 10, dlv=True, cds_column=2)"
            if reader == "decode_symbols" else
        f"d.bit_samples_window(d.segments()[{at}]['start_ui'] + 400, "
        f"d.segments()[{at}]['start_ui'] + 900)")
    out = run_child(f"""
        s, d = decoded("dlv")
        def frozen():
            log = s.row_log()
            return (s.recovered_ui_samples(), s.recovered_row_syncs().tobytes(),
                    log.row_sync.tobytes(), log.first_ui.tobytes(), log.ui_samples.tobytes(),
                    log.ui_count)
        before = frozen()
        {expr}
        after = frozen()
        print(before == after, before[0], after[0])
    """)
    assert out.startswith("True ")


@pytest.mark.parametrize("kind", KINDS)
def test_concurrent_window_read_is_refused(kind):
    out = run_child(f"""
        KIND = {kind!r}
        s, d = decoded(KIND)
        first = d.bit_samples_window(0, 5000)["sample"].tobytes()
        box = []
        r = during("window.replay", lambda: box.append(d.bit_samples_window(0, 5000)),
                   lambda: window(KIND, s, d))
        print(r, box[0]["sample"].tobytes() == first)
    """)
    assert out == "REFUSED True"


# What a DLV source went through before its recovered values are read, and the state a refusal
# names (None: the values are read).
HISTORY = {
    "new": ("", "idle"),
    "window_read": ("window('dlv', s)", "consumed"),
    "window_read_then_refused_run": (
        "window('dlv', s); call(lambda: swi3score.Decoder(s, settings('dlv')).run())",
        "consumed"),
    "decoded": ("d = swi3score.Decoder(s, settings('dlv')); d.run()", None),
    "decoded_then_window_read": (
        "d = swi3score.Decoder(s, settings('dlv')); d.run(); window('dlv', s, d)", None),
    "decoded_then_bit_window": (
        "d = swi3score.Decoder(s, settings('dlv')); d.run(); d.bit_samples_window(0, 900)", None),
}


@pytest.mark.parametrize("accessor", ["recovered_row_syncs", "recovered_ui_samples", "row_log"])
@pytest.mark.parametrize("history", sorted(HISTORY))
def test_recovered_values_are_read_in_the_decoded_state_only(history, accessor):
    steps, state = HISTORY[history]
    out = run_child(f"""
        s = src("dlv")
        {steps}
        try:
            s.{accessor}()
            print("READ")
        except RuntimeError as e:
            print(str(e))
    """)
    if state is None:
        assert out == "READ"
        return
    call = f"DlvSampleSource.{accessor}"
    assert out.startswith(f"swi3score: {call} is not allowed in state '{state}'"), out
    assert state not in swi3score._call_states()[call].split("|")
    if state == "consumed":
        assert "run a Decoder over it first" not in out


def test_dlv_recovered_values_need_a_decode():
    out = run_child("""
        s = src("dlv")
        print(call(s.recovered_row_syncs), call(s.recovered_ui_samples), call(s.row_log))
    """)
    assert out == "REFUSED REFUSED REFUSED"


def test_the_row_log_is_the_decodes_own_record():
    """row_log's row syncs are recovered_row_syncs; each row's Column-0 UI ascends, the UIs
    the rows hold sum to ui_count, which is the decoder's UI count; every array is a read-only
    copy that owns its memory."""
    out = run_child("""
        s, d = decoded("dlv")
        log = s.row_log()
        arrays = (log.row_sync, log.first_ui, log.ui_samples)
        print(np.array_equal(log.row_sync, s.recovered_row_syncs()),
              log.first_ui[0] == 0, bool(np.all(np.diff(log.first_ui.astype(np.int64)) > 0)),
              log.ui_count == d.total_uis, log.ui_count > log.first_ui[-1],
              len({a.size for a in arrays}) == 1 and log.row_sync.size > 100,
              all(a.flags.owndata and not a.flags.writeable for a in arrays),
              s.row_log().first_ui is not log.first_ui,
              (log.row_sync.dtype, log.first_ui.dtype, log.ui_samples.dtype))
    """)
    assert out == "True True True True True True True True " \
        "(dtype('uint64'), dtype('uint64'), dtype('float64'))", out


# ---- VcdScanner ----

VCD = (b"$timescale 1ns $end\n$var wire 1 ! clk $end\n$var wire 1 \" dat $end\n"
       b"$enddefinitions $end\n#0\n0!\n0\"\n" +
       b"".join(b"#%d\n%d!\n" % (10 * k, k % 2) for k in range(1, 20000)))

SCANNER = f"""
VCD = {VCD!r}
def scanner(mode):
    if mode == "capture":
        return swi3score.VcdScanner.capture(b"!", b'"', 0, 0, 16)
    return swi3score.VcdScanner.counts(-1)
"""

DURING_FEED = {
    "capture_result": "sc.capture_result()",
    "counts_result": "sc.counts_result()",
    "error": "sc.error()",
    "feed": "sc.feed(b'#1\\n')",
    "finish": "sc.finish()",
}


@pytest.mark.parametrize("call", sorted(DURING_FEED))
@pytest.mark.parametrize("mode", ["capture", "counts"])
def test_scanner_call_during_feed_raises(mode, call):
    out = run_child(SCANNER, f"""
        sc = scanner({mode!r})
        print(during("feed", lambda: sc.feed(VCD), lambda: {DURING_FEED[call]}))
    """)
    assert out == "REFUSED"


@pytest.mark.parametrize("mode", ["capture", "counts"])
def test_result_accessor_of_the_other_mode_raises(mode):
    other = "counts_result" if mode == "capture" else "capture_result"
    out = run_child(SCANNER, f"""
        sc = scanner({mode!r}); sc.feed(VCD); sc.finish()
        print(call(lambda: sc.{other}()))
    """)
    assert out == "REFUSED"


@pytest.mark.parametrize("when", ["after_finish", "after_result"])
@pytest.mark.parametrize("call", ["feed", "finish"])
def test_scanner_after_stop_refuses_feed_and_finish(call, when):
    take = "sc.capture_result()" if when == "after_result" else "None"
    out = run_child(SCANNER, f"""
        sc = scanner("capture"); sc.feed(VCD); sc.finish()
        {take}
        print(call(lambda: {DURING_FEED[call]}))
    """)
    assert out == "REFUSED"


def test_capture_result_once_after_stop():
    out = run_child(SCANNER, """
        sc = scanner("capture"); sc.feed(VCD)
        early = call(sc.capture_result)
        sc.finish()
        r = sc.capture_result()
        print(early, len(r["clock_edges"]) > 0, call(sc.capture_result), sc.error())
    """)
    assert out == "REFUSED True REFUSED None"


def test_counts_result_repeats_after_stop():
    out = run_child(SCANNER, """
        sc = scanner("counts"); sc.feed(VCD); sc.finish()
        print(sc.counts_result() == sc.counts_result(), call(sc.counts_result))
    """)
    assert out == "True ACCEPTED"


def test_pause_point_names_are_checked():
    with pytest.raises(ValueError):
        swi3score._pause_test("no-such-point")
