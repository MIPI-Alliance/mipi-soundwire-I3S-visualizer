"""Integer arguments of the native bindings (bindings.cpp checkedArg, defDemo).

Every demo generator's integer arguments have one declared range (swi3score.demo_arg_domains):
a value outside it raises ValueError naming the argument and quoting the value, a bool raises
TypeError, NumPy integers are read as their value. The other bindings check their integers
against the C type's range the same way.
"""
from __future__ import annotations

import hashlib

import boundary
import numpy as np
import pytest
import swi3score

GENERATORS = sorted(n for n in dir(swi3score) if n.startswith("make_"))
DOMAINS = getattr(swi3score, "demo_arg_domains", {})
POINTS = [(g, a) for g in GENERATORS for a in sorted(DOMAINS.get(g, {}))]
LENGTHS = {"audio_samples_per_channel", "samples_per_channel", "samples_per_phase",
           "intervals_per_phase"}
REQUIRED = {"make_running_port_write_levels": {"samples_per_channel": 16, "offset": 0,
                                               "value": 0}}


def _call(gen, **kw):
    return getattr(swi3score, gen)(**{**REQUIRED.get(gen, {}), **kw})


def test_every_generator_declares_its_domains():
    assert GENERATORS and set(GENERATORS) == set(DOMAINS)
    for g in GENERATORS:
        doc = getattr(swi3score, g).__doc__
        for arg, (lo, hi) in DOMAINS[g].items():
            assert f"{arg}: int {lo}..{hi}" in doc


@pytest.mark.parametrize("gen,arg", POINTS)
def test_arguments_outside_their_domain_raise(gen, arg):
    lo, hi = DOMAINS[gen][arg]
    for v in boundary.outside(lo, hi):
        with pytest.raises(ValueError) as e:
            _call(gen, **{arg: v})
        assert arg in str(e.value) and str(v) in str(e.value), (v, str(e.value))


@pytest.mark.parametrize("gen,arg", POINTS)
def test_bool_is_refused(gen, arg):
    for v in (True, False, np.bool_(True)):
        with pytest.raises(TypeError, match=arg):
            _call(gen, **{arg: v})


@pytest.mark.parametrize("gen,arg", POINTS)
def test_non_integers_are_refused(gen, arg):
    for v in [t for t in boundary.WRONG_TYPES if not isinstance(t, bool)]:
        with pytest.raises(TypeError, match=arg):
            _call(gen, **{arg: v})


def _digest(out):
    levels = out["levels"] if isinstance(out, dict) else out
    return hashlib.sha256(np.packbits(np.asarray(levels, bool)).tobytes()).hexdigest()


@pytest.mark.parametrize("gen,arg", POINTS)
def test_numpy_integers_are_accepted(gen, arg):
    lo, hi = DOMAINS[gen][arg]
    v = lo if arg not in LENGTHS else max(lo, 16)
    try:
        ref = _digest(_call(gen, **{arg: v}))
    except ValueError as e:      # a relation between arguments, not the domain
        assert "is outside" not in str(e)
        return
    for t in (np.int64, np.int32, np.uint16):
        if np.iinfo(t).min <= v <= np.iinfo(t).max:
            assert _digest(_call(gen, **{arg: t(v)})) == ref


@pytest.mark.parametrize("gen,arg", POINTS)
def test_values_inside_the_domain_are_accepted(gen, arg):
    lo, hi = DOMAINS[gen][arg]
    values = {lo, max(lo, 64)} if arg in LENGTHS else {lo, (lo + hi) // 2, hi}
    for v in values:
        try:
            _call(gen, **{arg: v})
        except ValueError as e:  # a relation between arguments, not the domain
            assert "is outside" not in str(e), (v, str(e))


# The arguments under which a generator accepts an end of a domain its defaults refuse:
# (generator, argument, end) -> the other arguments.
END_WITNESSES = {
    ("make_dscr_enable_levels", "samples_per_channel", 14):
        {"enable_channel": True, "dscr_row_delay": 0, "sscr_row_delay": 0},
    ("make_dscr_channel_set_levels", "samples_per_channel", 13):
        {"from_mask": 0, "to_mask": 0, "row_in_interval": 31},
    ("make_fcp_move_levels", "intervals_per_phase", 64): {"commit_row_offset": 6},
    ("make_fcp_move_levels", "fcp_bit_width", 3): {"fcp_h_start": 12},
    ("make_fcp_move_levels", "skipping_numerator", 4094):
        {"intervals_per_phase": 4095, "skipping_denominator": 4095},
    ("make_fcp_move_levels", "skipping_denominator", 4095): {"intervals_per_phase": 4095},
}


@pytest.mark.parametrize("gen,arg", POINTS)
def test_each_end_of_a_domain_is_accepted(gen, arg):
    """The table is the oracle: each end of a domain is a value the generator accepts, with
    its other arguments at their defaults or as END_WITNESSES gives them (a length's upper end
    aside, which builds the largest stream)."""
    lo, hi = DOMAINS[gen][arg]
    for v in [lo] if arg in LENGTHS else [lo, hi]:
        _call(gen, **{**END_WITNESSES.get((gen, arg, v), {}), arg: v})


FIELD_ARGS = [("make_running_port_write_levels", "offset", 0, 255),
              ("make_running_port_write_levels", "value", 1, 255),
              ("make_dscr_channel_set_levels", "from_mask", 1, 7),
              ("make_dscr_channel_set_levels", "row_in_interval", 0, 63),
              ("make_immediate_sample_size_levels", "from_size", 0, 31),
              ("make_immediate_sample_size_levels", "rows_into_sample", 0, 63)]


@pytest.mark.parametrize("gen,arg,a,b", FIELD_ARGS)
def test_in_domain_field_values_give_distinct_streams(gen, arg, a, b):
    assert _digest(_call(gen, **{arg: a})) != _digest(_call(gen, **{arg: b}))


@pytest.mark.parametrize("base", [0xFFFFFF01, 0xFFFFFFF2, 0xFFFFFFFF])
def test_base_plus_offset_past_32_bits_raises(base):
    offset = 0xFFFFFFFF - base + 1
    with pytest.raises(ValueError, match="base \\+ offset"):
        swi3score.make_running_port_write_levels(16, offset, 0, base)
    swi3score.make_running_port_write_levels(16, offset - 1, 0, base)


def _audio(levels):
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, 98_304_000, 4),
                          swi3score.DecoderSettings(starts_at_cold_start=True))
    d.run()
    return d


@pytest.mark.parametrize("interval", [0, 1, 2, 7, 14, 15, 16, 63])
def test_every_enablech_interval_decodes_audio(interval):
    d = _audio(swi3score.make_enablech_curr_write_levels(16, interval))
    assert d.audio_count > 0
    flags = [c["enablech_curr_error"] for c in d.commands() if c["command"] == "WriteA32"
             and c["address"] == 0x20C1]
    assert flags == [interval != 0]


# Interval 15 and above carries a 16-bit sample, so those streams are the 16-bit fixture's.
ENABLECH_DIGESTS = {15: "a089afed8274f12d", 16: "b6553afecd806258", 63: "1957bcec2ec1ad64",
                    4095: "1b2d640586da42fd"}


@pytest.mark.parametrize("interval", sorted(ENABLECH_DIGESTS))
def test_enablech_streams_from_interval_15_are_unchanged(interval):
    digest = _digest(swi3score.make_enablech_curr_write_levels(16, interval))
    assert digest[:16] == ENABLECH_DIGESTS[interval]


# Values outside an argument's range, each refused rather than masked, clamped or narrowed to its C type.
G3_ROWS = (
    [("make_running_port_write_levels", "offset", v) for v in (256, -1, 257)]
    + [("make_running_port_write_levels", "value", v) for v in (256, -1)]
    + [("make_immediate_sample_size_levels", a, v) for a in ("from_size", "to_size")
       for v in (32, -1)]
    + [("make_immediate_sample_size_levels", "rows_into_sample", v) for v in (64, -1)]
    + [("make_dscr_channel_set_levels", a, v) for a in ("from_mask", "to_mask")
       for v in (8, 9, 2 ** 31, 2 ** 31 - 1)]
    + [("make_dscr_channel_set_levels", "row_in_interval", v) for v in (64, -1)]
    + [("make_skipping_levels", "numerator", -1), ("make_skipping_levels", "denominator", -1),
       ("make_enablech_curr_write_levels", "interval", -1)]
    + [(g, a, -1) for g, a in (
        ("make_demo_levels", "audio_samples_per_channel"),
        ("make_demo_levels_phy1", "audio_samples_per_channel"),
        ("make_demo_levels_phy3", "audio_samples_per_channel"),
        ("make_skipping_levels", "samples_per_channel"),
        ("make_dscr_disable_levels", "samples_per_channel"),
        ("make_dscr_enable_levels", "samples_per_channel"),
        ("make_channel_reseed_levels", "samples_per_phase"),
        ("make_fcp_reseed_levels", "intervals_per_phase"),
        ("make_immediate_scrambler_levels", "samples_per_channel"),
        ("make_immediate_sample_size_levels", "samples_per_channel"),
        ("make_enablech_curr_write_levels", "samples_per_channel"),
        ("make_running_port_write_levels", "samples_per_channel"))]
    + [("make_demo_levels_flow_control", "audio_samples_per_channel", v)
       for v in (-1, -8, -119, -120, -2 ** 31)])


@pytest.mark.parametrize("gen,arg,value", G3_ROWS)
def test_masked_or_clamped_arguments_raise(gen, arg, value):
    with pytest.raises(ValueError) as e:
        _call(gen, **{arg: value})
    assert arg in str(e.value) and str(value) in str(e.value)


@pytest.mark.parametrize("gen,arg", [("make_demo_levels", "audio_samples_per_channel"),
                                     ("make_running_port_write_levels", "offset"),
                                     ("make_dscr_channel_set_levels", "from_mask")])
def test_bool_rows(gen, arg):
    with pytest.raises(TypeError, match=arg):
        _call(gen, **{arg: True})


def test_skipping_numerator_at_or_above_the_denominator_decodes_no_samples():
    d = _audio(swi3score.make_skipping_levels(16, 160, 160))
    assert d.audio_count == 0


@pytest.mark.parametrize("setting", ["forced_column_count", "cds_horizontal_start",
                                     "bit_sample_start", "ssp_row"])
def test_decoder_settings_integers(setting):
    s = swi3score.DecoderSettings(starts_at_cold_start=True)
    setattr(s, setting, np.int64(4))
    assert getattr(s, setting) == 4
    for v in (True, np.bool_(False), 4.0, "4"):
        with pytest.raises(TypeError, match=setting):
            setattr(s, setting, v)
    with pytest.raises(ValueError, match=setting):
        setattr(s, setting, 2 ** 64)


NON_DEMO = [
    ("register_reset", lambda v: swi3score.register_reset(v), 0, 2 ** 32 - 1),
    ("register_read_only", lambda v: swi3score.register_read_only(v), 0, 2 ** 32 - 1),
    ("register_rw1c_mask", lambda v: swi3score.register_rw1c_mask(v), 0, 2 ** 32 - 1),
    ("register_write_is_immediate", lambda v: swi3score.register_write_is_immediate(v), 0,
     2 ** 32 - 1),
    ("decode_codeword", lambda v: swi3score.decode_codeword(v), 0, 2 ** 16 - 1),
    ("encode_codeword", lambda v: swi3score.encode_codeword(v), 0, 255),
    ("_token_symbol", lambda v: swi3score._token_symbol(v), -2 ** 31, 2 ** 31 - 1),
    ("grid_from_registers", lambda v: swi3score.grid_from_registers([], rows=v), -2 ** 31,
     2 ** 31 - 1),
    ("grid_from_commands", lambda v: swi3score.grid_from_commands([], force_columns=v),
     -2 ** 31, 2 ** 31 - 1),
    ("config_from_commands", lambda v: swi3score.config_from_commands([], force_columns=v),
     -2 ** 31, 2 ** 31 - 1),
]


@pytest.mark.parametrize("name,call,lo,hi", NON_DEMO, ids=[n[0] for n in NON_DEMO])
def test_non_demo_int_arguments(name, call, lo, hi):
    call(lo)
    call(np.int64(hi) if hi < 2 ** 63 else hi)
    for v in boundary.outside(lo, hi):
        with pytest.raises(ValueError, match="is outside"):
            call(v)
    for v in (True, 1.5):
        with pytest.raises(TypeError):
            call(v)


def test_decode_symbols_integers():
    src = swi3score.MemorySampleSource(swi3score.make_demo_levels(16), 98_304_000, 4)
    with pytest.raises(ValueError, match="column_count"):
        swi3score.decode_symbols(src, 2 ** 31, 10)
    with pytest.raises(TypeError, match="max_symbols"):
        swi3score.decode_symbols(src, 2, True)
    assert swi3score.decode_symbols(src, np.int64(2), np.int32(10))


def test_call_shape_errors():
    calls = [
        (lambda: swi3score.make_demo_levels(16, 2), "takes at most 1 arguments"),
        (lambda: swi3score.make_demo_levels(x=1), "unexpected keyword argument 'x'"),
        (lambda: swi3score.make_demo_levels(16, audio_samples_per_channel=16),
         "multiple values for 'audio_samples_per_channel'"),
        (lambda: swi3score.make_running_port_write_levels(offset=0, value=0),
         "missing argument 'samples_per_channel'"),
        (lambda: swi3score.make_demo_levels_flow_control(16, 1), "fcp_scrambled must be a bool"),
        (lambda: swi3score.make_fcp_reseed_levels(96, 1), "generator_seed must be a str"),
    ]
    for call, message in calls:
        with pytest.raises(TypeError, match=message):
            call()


_REFUSE_CHILD = r"""
import sys
import swi3score
for gen, dom in sorted(swi3score.demo_arg_domains.items()):
    for arg, (lo, hi) in dom.items():
        if arg not in %r:
            continue
        for v in (hi + 1, 2 ** 31 - 1):
            kw = {"samples_per_channel": 16, "offset": 0, "value": 0} \
                if gen == "make_running_port_write_levels" else {}
            kw[arg] = v
            try:
                getattr(swi3score, gen)(**kw)
            except ValueError:
                continue
            sys.exit(f"{gen}({arg}={v}) was accepted")
if sys.platform == "win32":
    import psutil
    print(psutil.Process().memory_info().peak_wset)
elif sys.platform.startswith("linux"):
    # This process image's own peak (kB). Linux's ru_maxrss also keeps the peak of the parent
    # the child was forked from, which is the test runner's.
    with open("/proc/self/status", encoding="ascii") as f:
        print(next(int(line.split()[1]) for line in f if line.startswith("VmHWM:")) * 1024)
else:
    import resource
    print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)      # bytes on macOS
"""


def test_a_length_past_its_domain_is_refused_before_anything_is_built():
    """Each length argument at its upper bound + 1 and at the largest int raises before the
    generator runs: the child, killed by a watchdog above 1 GB, stays at the size of an
    imported module, its own peak whatever the size of the process that started it."""
    import os
    import subprocess
    import sys
    import time

    import psutil
    env = dict(os.environ, PYTHONPATH=os.path.dirname(swi3score.__file__))
    child = subprocess.Popen([sys.executable, "-P", "-c", _REFUSE_CHILD % (sorted(LENGTHS),)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    proc = psutil.Process(child.pid)
    deadline = time.monotonic() + 60
    while child.poll() is None:
        try:
            if proc.memory_info().rss > 1 << 30 or time.monotonic() > deadline:
                child.kill()
        except psutil.Error:
            pass
        time.sleep(0.01)
    out, err = child.communicate()
    assert child.returncode == 0, err[-500:]
    peak = int(out.split()[-1])                       # bytes
    assert peak < 300 * 2 ** 20, peak
