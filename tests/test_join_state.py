"""Register state at a join: unknown is not reset.

Contract (DecoderSettings.starts_at_cold_start, Decoder.guesses):
- The start state is a required setting: a run with it unset raises ValueError and leaves
  the source decodable; a value other than True, False or None raises TypeError.
- The silent-if-wrong table is derived, not chosen: of the single-ranked port fields the
  decoder reads, those whose reset value decodes a demo port with the same sample count and
  positions but other values or handshake results are {SampleSize, ScramblerEn,
  FCP_ScramblerEn, FlowControlDelay}.
- With starts_at_cold_start False, a register the capture neither writes nor reads is
  unknown. A port that carries audio in a Wire section is named by one `unknown-field` guess
  whose `values` hold every field its placement reads (CRegisterModel::PortFieldReads) that
  the capture does not hold, with the value read; a field the capture holds before the port's
  first sample is not named. The set is derived: every data/registers.json field whose flip
  changes a demo port's whole decode and that a cut does not hold is named, and a guard the
  decode does not enable does not name its polarity. The samples are
  decoded with the values read, never altered on a guess. With True nothing is named.
- A port whose EnableCh the capture does not hold and that the decode never runs may run
  unseen: it is not decoded, and its device, when the capture writes it or it answers a
  Ping, is named by one `unknown-field` guess (what: "device <d>"; no values) whose basis
  names every other port, those the decode runs or whose EnableCh the capture holds: "only
  DP0 to DP3 are run by the decode or have their EnableCh in the capture; any other port may
  run unseen and is not decoded; ...", or "no data port is run by the decode or has its
  EnableCh in the capture; any port ...". Dimensions: PHY1, PHY2, PHY3 x each port x a cut
  before and after its DPn writes.
- A port the decode first configures while it runs (its stopped state unknown) is joined
  running: each scrambled channel's first samples, recovered while its descrambler settles
  on the wire's bits, are kept and counted in one `settling` guess, and every sample after
  them equals the wire's. Dimensions: width x flow mode.
- A joined port's flow-control handshakes are checked from the first interval whose
  Earlier_FCP_DRQ the capture holds: no false failure at a join. Dimensions: flow mode
  (RX_CONTROLLED, ASYNC) x FlowControlDelay x cut position through one interval.
- Under a whole config CSV, a flow-controlled port is checked from the capture's write of
  its FlowControl register on; a port whose write the capture does not hold is named and
  not checked.

Out of scope: inferring a field's value from the audio; an unknown field is named, never
switched. Oracle: the fixture's own generator (make_running_join_levels: sample n is
sine_at(1000, 48000, n, width - 1)) and the full decode of the PHY2 demo. Every input is
synthetic."""
import json
import re
from pathlib import Path

import pytest
import swi3score
from demo_samples import sine_at
from handoff_ledger import assert_matches
from register_fields import address, json_fields

from swi3s_studio import import_notes
from swi3s_studio.analysis.link_control import decode_link_control
from swi3s_studio.ingest import transitions
from swi3s_studio.model import RegisterMap
from swi3s_studio.model.bus_config import BusConfig
from swi3s_studio.session import Session

_RATE, _SPU = 100_000_000, 4


def _decode(levels, cold, text=None):
    s = swi3score.DecoderSettings(starts_at_cold_start=cold)
    if text is not None:
        s.config_text = text
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), s)
    d.run()
    return d


def _as_if_from_reset(levels):
    """A decode of a stream that joins a running bus as if the bus were at reset at its first
    UI: a counterfactual a join's decode is compared with, never a reading of the stream."""
    return _decode(levels, True)


def _sites(d, site):
    return [g for g in d.guesses() if g["site"] == site]


# ---------------------------------------------------------------- the required setting

def test_run_requires_the_start_state():
    levels = swi3score.make_demo_levels(16)
    src = swi3score.MemorySampleSource(levels, _RATE, _SPU)
    settings = swi3score.DecoderSettings()
    assert settings.starts_at_cold_start is None
    with pytest.raises(ValueError, match="starts_at_cold_start is not set"):
        swi3score.Decoder(src, settings).run()
    settings.starts_at_cold_start = True
    d = swi3score.Decoder(src, settings)        # the refused run left the source decodable
    d.run()
    assert any(c["crc_valid"] for c in d.commands())


@pytest.mark.parametrize("value", [1, 0, "yes", 1.0])
def test_the_start_state_is_a_bool(value):
    with pytest.raises(TypeError, match="starts_at_cold_start"):
        swi3score.DecoderSettings(starts_at_cold_start=value)
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    with pytest.raises(TypeError, match="starts_at_cold_start"):
        s.starts_at_cold_start = value
    s.starts_at_cold_start = None
    assert s.starts_at_cold_start is None


# ------------------------------------------------- an unknown ScramblerEn is named

_PHY2 = swi3score.make_demo_levels(400)
_PHY2_FULL = _decode(_PHY2, True)
_PHY1 = swi3score.make_demo_levels_phy1(400)
_PHY1_FULL = _decode(_PHY1, True)


_CUTS = [0.02, 0.1, 0.2, 0.3, 0.38]
_REGISTER_MAP = RegisterMap.default()
_DEMOS = {"phy2": swi3score.make_demo_levels, "phy1": swi3score.make_demo_levels_phy1,
          "flow": swi3score.make_demo_levels_flow_control,
          "skip": swi3score.make_skipping_levels}
# The skipping port's set-up writes lie in the first 0.06 of its stream: these cuts fall before,
# between and after its SkippingDenominator write, and two inside its run.
_SKIP_CUTS = [0.005, 0.01, 0.02, 0.1, 0.5]
_JOINS = ([(n, f) for n in ("phy2", "phy1", "flow") for f in _CUTS]
          + [("skip", f) for f in _SKIP_CUTS])


def _changes_the_port(levels, d, port, field):
    """Whether flipping `field` (its lowest bit, in its register's _CURR rank, over every
    section) changes `port`'s samples or the handshakes of the decode `d` of `levels`."""
    dev, dp = port
    committed = {(dv, a): v for dv, a, v in d.committed_registers()}
    overrides = []
    for name, block, offset, lo, dual in json_fields():
        if name != field:
            continue
        addr = address(block, dp, offset)
        byte = committed.get((dev, addr), _REGISTER_MAP.resolve(addr).register.reset_byte())
        overrides += [(k, dev, addr + (0x40 if dual else 0), byte ^ (1 << lo))
                      for k in range(len(d.segments()))]
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.register_overrides = overrides
    flipped = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), s)
    flipped.run()
    return (_streams(flipped).get(port) != _streams(d).get(port)
            or flipped.flow_control_stats() != d.flow_control_stats())


def _held_fields(full, cut, first):
    """{(device, dp): the fields whose every register a CRC-valid write of the cut sets before
    the port's first sample}."""
    written = {}
    for c in full.commands():
        if not (c["crc_valid"] and c["command"] == "WriteA32" and c["start_sample"] >= cut * _SPU):
            continue
        dev = (c["device_mask"] & -c["device_mask"]).bit_length() - 1
        for i in range(len(c["data"])):
            a = c["address"] + i
            if 0x2000 <= a < 0x4000 and (a - 0x2000) % 0x100 >= 0xC0:
                a -= 0x40                                      # a _CURR write holds the field
            written.setdefault((dev, a), c["start_sample"] - cut * _SPU)
    regs = {}
    for field, block, offset, _lo, _dual in json_fields():
        regs.setdefault(field, set()).add((block, offset))
    held = {}
    for (dev, dp), at in first.items():
        def holds(block, offset, dev=dev, dp=dp, at=at):
            return written.get((dev, address(block, dp, offset)), at) < at
        held[(dev, dp)] = {f for f, rs in regs.items() if all(holds(*r) for r in rs)}
    return held


@pytest.mark.parametrize("name, frac", _JOINS)
def test_a_join_names_every_placement_field_it_does_not_hold(name, frac):
    """At a join, each port that carries audio is named by one `unknown-field` guess whose
    `values` hold the fields its placement reads that the cut does not hold. Derived at the
    join: of the data/registers.json fields the cut does not hold, each whose flip changes the
    port's samples or handshakes is named; no field the cut holds is, and every name is a
    registers.json field. A guard the decode does not enable does not name its polarity."""
    full_levels = _DEMOS[name](200)
    full = _decode(full_levels, True)
    cut = int(len(full_levels) * frac) // 2 * 2
    levels = full_levels[cut:]
    d = _decode(levels, False)
    audio = d.audio_columns()
    first = {}
    for dv, dp, at in zip(audio["device"], audio["dp"], audio["start_sample"]):
        if int(dv) >= 0:
            first.setdefault((int(dv), int(dp)), int(at))
    guesses = [g for g in _sites(d, "unknown-field") if g["values"]]
    named = {g["what"]: set(g["values"]) for g in guesses}
    assert len(named) == len(guesses)
    fields = {f for f, *_ in json_fields()}
    held = _held_fields(full, cut, first)
    for port in first:
        mine = named.get(f"device {port[0]} DP{port[1]}", set())
        assert mine <= fields, mine - fields
        assert not mine & held[port], (port, mine & held[port])
        used = {f for f in fields - held[port] if _changes_the_port(levels, d, port, f)}
        assert used <= mine, (port, used - mine)
        dps = {(p["device_number"], p["dp_number"]): p for p in d.config_dataports()["dataports"]}
        for enable, polarity in (("guard_enable", "GuardPolarity"),
                                 ("fcp_guard_enable", "FCP_GuardPolarity")):
            if not dps[port][enable]:
                assert polarity not in mine, (port, polarity)


def test_a_dscr_that_rewrites_only_enablech_names_the_placement_it_does_not_hold():
    """A join before a DSCR that writes only the port's EnableCh: the Interval and
    HorizontalStart the decode places the channels with are not in the capture, and named."""
    levels = swi3score.make_dscr_channel_set_levels(64, 3, 1)
    d = _decode(levels[14276:], False)
    values = [g["values"] for g in _sites(d, "unknown-field") if g["what"] == "device 0 DP0"]
    assert len(values) == 1 and {"Interval", "HorizontalStart"} <= set(values[0])


def test_a_capture_from_reset_names_nothing():
    for full in (_PHY2_FULL, _PHY1_FULL):
        assert not [g for g in full.guesses() if g["site"] in ("unknown-field", "settling")]


# --------------------------------------------- an unheld EnableCh at a join

def _port_writes(s):
    """{data port of device 0: (first start, last end) of the CRC-valid writes to its block}."""
    out = {}
    for c in s.commands:
        if c["crc_valid"] and c["command"] == "WriteA32" and 0x2000 <= c["address"] < 0x4000:
            dp = (c["address"] - 0x2000) // 0x100
            lo, hi = out.get(dp, (c["start_sample"], c["end_sample"]))
            out[dp] = (min(lo, c["start_sample"]), max(hi, c["end_sample"]))
    return out


_ENABLES = "test_a_join_names_every_port_whose_enable_it_does_not_hold"
_HELD = re.compile(r"(?:only (.+) (?:is run by the decode or has its|are run by the decode "
                   r"or have their) EnableCh in the capture; any other port|no data port is "
                   r"run by the decode or has its EnableCh in the capture; any port) may run "
                   r"unseen and is not decoded; "
                   r"import the Visualizer config CSV if one runs")


def _unheld(basis):
    """The data ports a device note's basis leaves unheld: every port but those it names
    ("DP0, DP2 and DP4 to DP7")."""
    m = _HELD.fullmatch(basis)
    assert m, basis
    held = set()
    for run in re.split(r", | and ", m.group(1) or ""):
        if run:
            lo, _, hi = run.partition(" to ")
            held |= set(range(int(lo[2:]), int((hi or lo)[2:]) + 1))
    return set(range(32)) - held


def test_a_join_names_every_port_whose_enable_it_does_not_hold():
    """Each PHY's Cold Start demo cut before and after each port's DPn writes, read as a file,
    is decoded as a join, and each port the uncut decode enables either runs (it carries audio,
    is enabled at the end or is named `no-audio`) or is listed in its device's `unknown-field`
    guess (Decoder::nameUnheldEnables), whose basis leaves it out of the ports it holds and
    whose `values` are empty: never both, so no port is
    decoded on a guessed EnableCh. A case the hand-off ledger holds must fail, and is reported
    as owed."""
    seen = set()
    for phy in (1, 2, 3):
        cap = transitions.demo_capture(400, cold_start=True, phy=phy)
        end = int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 1
        with import_notes.collect():
            whole = Session(cap, source={"type": "test"})
        enabled = {p["dp_number"] for p in whole.decoder.config_dataports()["dataports"]
                   if p["enabled"] and p["device_number"] == 0}
        writes = _port_writes(whole)
        assert enabled and enabled <= set(writes)
        assert decode_link_control(cap).audio_start_sample < min(lo for lo, _ in writes.values())
        for dp in sorted(enabled):
            for side, at in (("before", writes[dp][0] - 2000), ("after", writes[dp][1] + 2000)):
                with import_notes.collect():
                    s = Session(cap.subcapture(at, end), source={"type": "file", "path": "x"})
                guesses = s.decoder.guesses()
                notes = [g for g in guesses
                         if g["site"] == "unknown-field" and g["what"] == "device 0"]
                assert all(not g["values"] for g in notes), notes
                lists = [_unheld(g["basis"]) for g in notes]
                listed = lists[0] if lists else set()
                audio = s.audio_columns()
                ran = {int(p) for dv, p in zip(audio["device"], audio["dp"]) if int(dv) == 0}
                ran |= {p["dp_number"] for p in s.decoder.config_dataports()["dataports"]
                        if p["enabled"] and p["device_number"] == 0}
                ran |= {int(g["what"].split("DP")[1]) for g in guesses
                        if g["site"] == "no-audio" and g["what"].startswith("device 0 ")}
                if (s._starts_at_cold_start() is not False or len(lists) > 1
                        or listed & ran or dp not in ran | listed):
                    seen.add(f"phy{phy}-dp{dp}-{side}")
    assert_matches(_ENABLES, seen)


def test_a_later_cold_start_names_the_join_stretchs_unheld_enables():
    """The PHY2 demo cut into its audio, then the clock stopped and a Cold Start demo: the
    join stretch's device is named for the ports whose EnableCh it does not hold at the
    Cold Start's reset (Decoder::resetRegisters), which every register of the stretch after
    it holds, so the run's end names none."""
    from test_link_restart import _relinked
    full = transitions.demo_capture(200, cold_start=True, phy=2)
    cold = transitions.demo_capture(64, cold_start=True, phy=2)
    end = int(max(full.clock_edges[-1], full.data_edges[-1])) + 1
    for cut in (1_500_000, 2_200_000):
        cap, _shift = _relinked(full.subcapture(cut, end), cold,
                                int(2000e-6 * full.sample_rate_hz))
        with import_notes.collect():
            s = Session(cap, source={"type": "file", "path": "x"})
        assert s._starts_at_cold_start() is False
        assert [r.sequence for r in s.link_controls] == ["none", "cold"]
        notes = [g for g in s.decoder.guesses()
                 if g["site"] == "unknown-field" and g["what"] == "device 0"]
        assert len(notes) == 1 and not notes[0]["values"], notes
        assert {0, 1, 2, 3}.isdisjoint(_unheld(notes[0]["basis"])) and _unheld(notes[0]["basis"])


# ------------------------------------------------------------- settling at a join

def _aligned(values, width, spc):
    """The generator index of the first decoded sample: the offset at which most values
    equal the generator's (searched over the stream's own sample count)."""
    def hits(n0):
        return sum(v == sine_at(1000, 48000, n0 + k, width - 1) for k, v in enumerate(values))
    return max(range(0, 8 * spc), key=hits)


@pytest.mark.parametrize("flow_mode", [0, 1, 2, 3], ids=["normal", "tx", "rx", "async"])
@pytest.mark.parametrize("width", [4, 9, 12, 16, 24])
def test_seed_at_a_join_marks_settling_samples(width, flow_mode):
    spc = 48
    levels = swi3score.make_running_join_levels(width, flow_mode, 0, spc)
    d = _decode(levels, False)
    values = [int(v) for v in d.audio_columns()["value"]]
    assert values
    n0 = _aligned(values, width, spc)
    wrong = [k for k, v in enumerate(values) if v != sine_at(1000, 48000, n0 + k, width - 1)]
    settling = _sites(d, "settling")
    counted = int(settling[0]["basis"]) if settling else 0
    assert all(k < counted for k in wrong), (wrong, settling)
    assert len(settling) <= 1 and counted <= -(-9 // width) + 1
    if wrong:
        assert settling and settling[0]["what"] == "device 0 DP0 channel 0"
    # Kept: the cold-start decode of the same stream emits as many samples.
    assert len(_as_if_from_reset(levels).audio_columns()["value"]) == len(values)


# ------------------------------------------------------- handshakes at a join

@pytest.mark.parametrize("cut", range(0, 16 * 16 + 1, 32))
@pytest.mark.parametrize("delay", [0, 1])
@pytest.mark.parametrize("flow_mode", [2, 3], ids=["rx", "async"])
def test_handshake_at_a_join_has_no_false_fail(flow_mode, delay, cut):
    levels = swi3score.make_running_join_levels(16, flow_mode, delay, 48)
    stats = _decode(levels[cut:], False).flow_control_stats()
    assert stats["checked"] > 0
    assert stats["fails"] == 0


def test_the_startup_rule_holds_after_a_cold_start():
    """The same stream read as starting at reset checks its first intervals under the
    startup rule (Earlier_FCP_DRQ = 1), which the joined wire does not follow."""
    for delay in (0, 1):
        levels = swi3score.make_running_join_levels(16, 2, delay, 64)
        joined = _decode(levels, False).flow_control_stats()
        reset = _as_if_from_reset(levels).flow_control_stats()
        assert reset["checked"] > joined["checked"]
        assert reset["fails"] > 0 and joined["fails"] == 0


# -------------------------------------------- a whole CSV and the FlowControl register

def _csv_of(levels, tmp_path):
    full = _decode(levels, False)
    cfg, _n = BusConfig.from_decoder_config(full.config_dataports())
    path = cfg.to_csv_file(str(tmp_path / "cfg.csv"))
    with open(path, encoding="utf-8") as fh:
        return fh.read()


@pytest.mark.parametrize("flow_mode", [2, 3], ids=["rx", "async"])
def test_csv_join_fcp_fields(flow_mode, tmp_path):
    levels = swi3score.make_running_join_levels(16, flow_mode, 1, 48)
    text = _csv_of(levels, tmp_path)
    # The capture holds the port's FlowControl write: checked from there, with no false
    # failure (before it, the port runs on the CSV's config and is unchecked).
    held = _decode(levels, False, text)
    assert held.flow_control_stats()["checked"] > 0
    assert held.flow_control_stats()["fails"] == 0
    # A cut after the setup: the CSV cannot carry the field, so the port is named, unchecked.
    full = _decode(levels, False)
    after = max(c["end_sample"] for c in full.commands()
                if c["crc_valid"] and c["command"] == "WriteA32") // _SPU + 64
    late = _decode(levels[after:], False, text)
    assert [g["what"] for g in _sites(late, "unknown-field") if "FCP" in g["basis"]] == \
        ["device 0 DP0"]
    assert late.flow_control_stats()["checked"] == 0


# -------------------------------------------------------- the silent-if-wrong table

_FIELDS = [("SampleSize", 0x09, 0x1F), ("SampleGrouping", 0x09, 0xE0),
           ("ScramblerEn", 0x0B, 0x08), ("PortDirection", 0x0B, 0x04), ("PortMode", 0x0B, 0x03),
           ("SkippingNumerator", 0x0C, 0xFF), ("FlowMode", 0x0E, 0x03),
           ("FCP_ScramblerEn", 0x0E, 0x08), ("FlowControlDelay", 0x0E, 0x80)]


def _dp_resets():
    """The reset byte of each single-ranked data-port register the table reads, from
    data/registers.json's field resets."""
    regs = json.loads((Path(__file__).parents[1] / "data" / "registers.json").read_text())
    block = next(b for b in regs["blocks"] if b["base_offset"].lower() == "0x2000")

    def num(x):
        if isinstance(x, int):
            return x
        try:
            return int(x, 0)
        except ValueError:      # 'ImpDef', 'PerMfr': no reset the table can use
            return 0
    out = {}
    for r in block["registers"]:
        if r["offset"] not in ("0x09", "0x0B", "0x0C", "0x0E"):
            continue
        byte = 0
        for f in r["fields"]:
            hi, lo = re.fullmatch(r"\[(\d+)(?::(\d+))?\]", f["bits"]).groups(default=None)
            hi, lo = int(hi), int(lo if lo is not None else hi)
            if f["reset"] != "-":
                byte |= (num(f["reset"]) & ((1 << (hi - lo + 1)) - 1)) << lo
        out[int(r["offset"], 16)] = byte
    return out


def _streams(d):
    a = d.audio_columns()
    out = {}
    for dv, dp, at, v in zip(a["device"], a["dp"], a["start_sample"], a["value"]):
        out.setdefault((int(dv), int(dp)), []).append((int(at), int(v)))
    return out


def test_silent_if_wrong_table_is_derived():
    resets = _dp_resets()
    table = set()
    for levels in (swi3score.make_demo_levels(200), swi3score.make_demo_levels_flow_control(200)):
        base = _decode(levels, True)
        whole, fails = _streams(base), base.flow_control_stats()["fails"]
        written = {(dev, (a - 0x2000) // 0x100, (a - 0x2000) % 0x100): v
                   for dev, a, v in base.committed_registers() if a >= 0x2000}
        sections = range(len(base.segments()))
        for field, offset, mask in _FIELDS:
            for dev, dp in whole:
                byte = written.get((dev, dp, offset), resets[offset])
                at_reset = (byte & ~mask) | (resets[offset] & mask)
                if at_reset == byte:
                    continue
                s = swi3score.DecoderSettings(starts_at_cold_start=True)
                s.register_overrides = [(k, dev, 0x2000 + 0x100 * dp + offset, at_reset)
                                        for k in sections]
                d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), s)
                d.run()
                mine = _streams(d).get((dev, dp), [])
                placed = [t for t, _v in mine] == [t for t, _v in whole[(dev, dp)]]
                differs = ([v for _t, v in mine] != [v for _t, v in whole[(dev, dp)]]
                           or d.flow_control_stats()["fails"] != fails)
                if placed and differs:
                    table.add(field)
    assert table == {"SampleSize", "ScramblerEn", "FCP_ScramblerEn", "FlowControlDelay"}


def test_a_what_if_override_makes_a_field_known():
    """A register override of the port's 0x0B or 0x09 states the field: it is not named."""
    levels = _PHY2[int(len(_PHY2) * 0.2) // 2 * 2:]
    plain = _decode(levels, False)
    named = {g["what"]: set(g["values"]) for g in _sites(plain, "unknown-field")}
    assert "ScramblerEn" in named["device 0 DP0"]
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.register_overrides = [(k, 0, 0x2000 + off, v) for k in range(4)
                            for off, v in ((0x0B, 0x00), (0x09, 0x0F))]
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, _SPU), s)
    d.run()
    overridden = {"ScramblerEn", "PortDirection", "PortMode", "SampleSize", "SampleGrouping"}
    assert not [g for g in _sites(d, "unknown-field")
                if g["what"] == "device 0 DP0" and overridden & set(g["values"])]


# ------------------------------------------- the interval phase at a CSV join

def test_a_csv_join_with_no_ssp_names_the_interval_phase(tmp_path):
    """At a join decoded from a config CSV, before any Stream Sync Point, a port of more than
    one row per interval runs at the decode's phase, not the capture's: one `ssp-phase`
    guess. A manual SSP row, or an SSP the capture holds before the CSV's region, fixes
    it: none."""
    full = _PHY2_FULL
    cfg, _n = BusConfig.from_decoder_config(full.config_dataports())
    path = cfg.to_csv_file(str(tmp_path / "cfg.csv"))
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    cut = int(full.segments()[-1]["start_ui"]) + 16 * 200
    joined = _decode(_PHY2[cut:], False, text)
    assert [g["site"] for g in joined.guesses()].count("ssp-phase") == 1
    s = swi3score.DecoderSettings(starts_at_cold_start=False)
    s.config_text = text
    s.ssp_row = 0
    pinned = swi3score.Decoder(swi3score.MemorySampleSource(_PHY2[cut:], _RATE, _SPU), s)
    pinned.run()
    assert "ssp-phase" not in [g["site"] for g in pinned.guesses()]
    assert "ssp-phase" not in [g["site"] for g in _decode(_PHY2, True, text).guesses()]


def _csv_text_of(full, tmp_path):
    cfg, _n = BusConfig.from_decoder_config(full.config_dataports())
    path = cfg.to_csv_file(str(tmp_path / "cfg.csv"))
    with open(path, encoding="utf-8") as fh:
        return fh.read()


@pytest.mark.parametrize("cut", [20_000, 40_000, 60_000])
def test_a_csv_port_first_run_at_a_commit_s_own_ssp_is_phased(cut, tmp_path):
    """The PHY2 demo cut in its 8-column region under its own config CSV: the CSV's ports are
    first configured at the 8-to-16 SSCR, whose SSP re-anchors them in the same row, so no
    row runs unphased and no `ssp-phase` is recorded."""
    d = _decode(_PHY2[cut:], False, _csv_text_of(_PHY2_FULL, tmp_path))
    assert d.segments()[-1]["config_source"] == "whole"
    assert "ssp-phase" not in [g["site"] for g in d.guesses()]


def test_the_flow_control_demo_under_its_csv_records_no_ssp_phase():
    with open(Path(__file__).parent / "fixtures" / "flow_control_demo.csv",
              encoding="utf-8") as fh:
        text = fh.read()
    s = swi3score.DecoderSettings(starts_at_cold_start=True)
    s.config_text = text
    d = swi3score.Decoder(swi3score.MemorySampleSource(
        swi3score.make_demo_levels_flow_control(200), 98_304_000, _SPU), s)
    d.run()
    assert d.segments()[-1]["config_source"] == "whole"
    assert d.flow_control_stats()["checked"] > 0
    assert "ssp-phase" not in [g["site"] for g in d.guesses()]
