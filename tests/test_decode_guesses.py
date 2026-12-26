"""Decisions the decode takes without evidence are recorded in Decoder.guesses() and named
in an import note: a capture that configures no data port (whether or not it holds
commits), a config CSV's flow-controlled port, whose FlowControlDelay and FCP_ScramblerEn
the format cannot carry, so its handshakes are not checked, and a port the decode runs
enabled of which it decodes no sample (`no-audio`, one per port, at the sample it was first
run enabled from), and a PHY3 port decoded at fewer than 3 samples per UI (`low-rate`, one per
port, its samples kept)."""
import hashlib
import os

import numpy as np
import pytest
import swi3score

from swi3s_studio import import_notes
from swi3s_studio.ingest import transitions
from swi3s_studio.session import Session

_CSV = os.path.join(os.path.dirname(__file__), "fixtures", "flow_control_demo.csv")
_RATE = 98_304_000


def _decode(levels, csv=None, *, cold):
    st = swi3score.DecoderSettings(starts_at_cold_start=cold)
    if csv is not None:
        st.config_text = csv
    d = swi3score.Decoder(swi3score.MemorySampleSource(levels, _RATE, 4), st)
    d.run()
    return d


def _sites(d):
    return [(g["site"], g["what"]) for g in d.guesses()]


def _csv_text():
    with open(_CSV, encoding="utf-8") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def flow():
    return swi3score.make_demo_levels_flow_control(200)


def _cut(levels, fraction):
    """`levels` from `fraction` of the way in, at an even UI."""
    start = int(len(levels) * fraction) & ~1
    return levels[start:]


def test_a_capture_with_no_bus_traffic_records_no_guess():
    assert _sites(_decode([False, True] * 20_000, cold=True)) == []


def test_a_capture_that_configures_ports_records_no_guess(flow):
    assert _sites(_decode(flow, cold=True)) == []


def test_a_join_after_the_commits_and_before_any_port_write_is_recorded(flow):
    """The flow-control demo cut after its port writes: its later commits configure no
    port, and the decode says so."""
    d = _decode(_cut(flow, 0.6), cold=False)
    assert sum(c["crc_valid"] for c in d.commands()) > 0, "test premise: commands decode"
    assert ("no-configuration", "") in _sites(d)


@pytest.mark.parametrize("fraction", [0.0, 0.3, 0.6, 0.9])
def test_a_csv_s_flow_controlled_ports_are_named_and_not_checked(flow, fraction):
    """Under its config CSV, whole or cut, a flow-controlled port is named and unchecked
    unless the capture writes its FlowControl register before the CSV's region: the format
    cannot carry FlowControlDelay or FCP_ScramblerEn. The whole demo writes it for devices
    2 and 3 before its 16-column region, so they are checked with no failure; a cut holds
    no such write, and the Manager's ports have no register. The audio still decodes."""
    d = _decode(_cut(flow, fraction), _csv_text(), cold=fraction == 0.0)
    fc = d.flow_control_stats()
    named = ["Manager DP2", "Manager DP3"]
    if fraction == 0.0:
        assert fc["fails"] == 0 < fc["checked"] <= fc["drq_bits"], fc
    else:
        assert fc["fails"] == 0 and fc["checked"] == 0 < fc["drq_bits"], fc
        named += ["device 2 DP0", "device 3 DP0"]
    assert sorted(w for s, w in _sites(d) if s == "unknown-field") == named
    assert d.audio_columns()["value"].size > 0


def _notes(capture):
    with import_notes.collect() as notes:
        Session(capture, source={"type": "test"})
    return [n.message for n in notes]


def test_the_session_names_a_capture_that_configures_no_port():
    full = transitions.demo_capture(300, cold_start=False)
    last = int(Session(full, source={"type": "test"}).segments[-1]["start_sample"]) + 20000
    notes = _notes(full.subcapture(last, int(full.clock_edges[-1])))
    assert [n for n in notes if "configures no data port" in n]
    assert not [n for n in _notes(full) if "configures no data port" in n]


def test_a_cold_start_capture_with_no_port_gets_no_no_configuration_note():
    cap = transitions.demo_capture(300, cold_start=True)
    ce = cap.clock_edges
    early = cap.subcapture(int(ce[0]), int(ce[len(ce) // 50]))
    assert not [n for n in _notes(early) if "configures no data port" in n]


def _unknown_field_note(port):
    return (f"{port}: a config CSV cannot carry its FlowControlDelay or FCP_ScramblerEn, so "
            "its flow-control handshakes are not checked.")


def _drq_ports(decoder):
    """The enabled flow-controlled (DRQ) ports of the decode's config, as a guess names them."""
    return sorted(("Manager" if p["device_number"] < 0 else f"device {p['device_number']}")
                  + f" DP{p['dp_number']}"
                  for p in decoder.config_dataports()["dataports"]
                  if p["enabled"] and p["enable_ch"] and p["flow_mode"] in (2, 3))


@pytest.mark.parametrize("fraction", [0.0, 0.3, 0.6])
@pytest.mark.parametrize("route", ["apply_config_csv", "apply_config_csv_at"])
def test_a_csv_s_flow_controlled_ports_are_unchecked_and_named_on_every_route(route, fraction):
    """The flow-control demo, whole or joined mid-stream, its config CSV imported for the
    capture or imposed on the region: no handshake is checked, and each flow-controlled port
    the CSV configures is named in an import note, once. A whole-capture CSV takes the
    capture's FlowControl writes: the whole demo's devices 2 and 3 are then checked, with no
    failure, and not named."""
    full = transitions.demo_capture(200, cold_start=False, variant="flow_control")
    ce = full.clock_edges
    cap = full.subcapture(int(ce[int(len(ce) * fraction)]), int(ce[-1]))
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "test"})
        getattr(s, route)(*((_CSV,) if route == "apply_config_csv" else (0, _CSV)))
    fc = s.decoder.flow_control_stats()
    ports = _drq_ports(s.decoder)
    assert {"device 2 DP0", "device 3 DP0"} <= set(ports), ports
    if route == "apply_config_csv" and fraction == 0.0:
        assert fc["fails"] == 0 < fc["checked"], fc
        ports = [p for p in ports if p.startswith("Manager")]
    else:
        assert fc["checked"] == fc["fails"] == 0 < fc["drq_bits"], fc
    assert sorted(w for site, w in _sites(s.decoder) if site == "unknown-field") == ports
    named = [n.message for n in notes if "flow-control handshakes" in n.message]
    assert sorted(named) == sorted(_unknown_field_note(p) for p in ports)


def test_the_session_notes_a_warm_start_framed_at_the_count_before_the_stop():
    """A capture joined at 16 columns, stopped and woken by a Warm Start: it holds no
    committed NumColumns, so the note names the Warm Start's sample and the count kept."""
    import test_link_restart as t
    _a, b = t._sixteen_column_part()
    if b.initial_clock:
        b = b.subcapture(int(b.clock_edges[0]), int(b.clock_edges[-1]))
    cap, shift = t._relinked(b, t._warm_prefixed(b), int(t._GAP_S * b.sample_rate_hz))
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "test"})
    assert [lc.sequence for lc in s.link_controls][-1] == "warm"
    restart = next(int(g["start_sample"]) for g in s.segments if g["restart"])
    warm = [n.message for n in notes if "Warm Start" in n.message]
    assert len(warm) == 1 and warm[0].startswith("The Warm Start at sample ")
    sample = int(warm[0].split()[5])
    assert sample <= restart and cap.clock_edges[np.searchsorted(cap.clock_edges, sample)] == sample
    assert warm[0] == (f"The Warm Start at sample {sample} is framed at 16 columns, the count "
                       "before the clock stopped: the capture holds no committed NumColumns.")


_CSV_ENABLES_NO_PORT = ("The config CSV enables no data port, so ports that were already "
                        "running cannot be decoded.")


def _csv_enabling(tmp_path, enabled, text=None):
    """A config CSV of the flow-control demo (or `text`), enabling no port when `enabled` is
    "none"."""
    text = text or _csv_text()
    if enabled == "none":
        text = "\n".join("Enabled," + ",".join(["False"] * 12) if line.startswith("Enabled,")
                         else line for line in text.split("\n"))
    path = tmp_path / "config.csv"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("route", ["apply_config_csv", "apply_config_csv_at"])
@pytest.mark.parametrize("fraction", [0.1, 0.3, 0.6])
@pytest.mark.parametrize("enabled", ["none", "some"])
def test_the_no_configuration_note_names_a_config_csv_that_enables_no_port(enabled, fraction,
                                                                           route, tmp_path):
    """Under a config CSV that enables no port, imported for the capture or imposed on the
    region, the note names the CSV, and does not ask for one; a CSV that enables ports gives
    no such note."""
    path = _csv_enabling(tmp_path, enabled)
    full = transitions.demo_capture(200, cold_start=False, variant="flow_control")
    ce = full.clock_edges
    cut = full.subcapture(int(ce[int(len(ce) * fraction)]), int(ce[-1]))
    s = Session(cut, source={"type": "test"})
    with import_notes.collect() as notes:
        getattr(s, route)(*((path,) if route == "apply_config_csv" else (0, path)))
    named = [n.message for n in notes if "no data port" in n.message]
    assert named == ([_CSV_ENABLES_NO_PORT] if enabled == "none" else [])


@pytest.mark.parametrize("enabled", ["none", "some"])
def test_a_cold_start_capture_names_a_config_csv_that_enables_no_port(enabled, tmp_path):
    """The PHY2 Cold-Start demo under a config CSV of its 16-column ports, or one that enables
    none: the CSV's note shows after the Cold Start as anywhere, and the capture's own
    no-configuration note does not."""
    from swi3s_studio.model.bus_config import BusConfig
    cap = transitions.demo_capture(300, cold_start=True, phy=2)
    alone = Session(cap, source={"type": "test"})
    cfg, _n = BusConfig.from_decoder_config(alone.config_dataports_at(int(cap.clock_edges[-1])))
    path = _csv_enabling(tmp_path, enabled, cfg.to_csv())
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "test"}, config_csv=path)
    assert s.link_control.sequence == "cold"
    named = [n.message for n in notes if "no data port" in n.message]
    assert named == ([_CSV_ENABLES_NO_PORT] if enabled == "none" else [])


def test_a_config_csv_whose_column_count_frames_no_row_is_named(tmp_path):
    """A whole-capture config CSV of 12 columns on a capture the wire frames at 16 runs no
    port, and its note names the 12."""
    text = "\n".join("NumColumns_REG,11" if line.startswith("NumColumns_REG,") else line
                     for line in _csv_text().split("\n"))
    path = _csv_enabling(tmp_path, "some", text)
    with import_notes.collect() as notes:
        s = Session(transitions.demo_capture(200, cold_start=True, variant="flow_control"),
                    source={"type": "test"}, config_csv=path)
    assert s.segments[-1]["column_count"] == 16
    assert ("csv-columns", "12") in _sites(s.decoder)
    assert [n.message for n in notes if "-column rows" in n.message] == [
        "The config CSV places its data ports in 12-column rows and the capture frames none, "
        "so its ports are not decoded."]


@pytest.mark.parametrize("cut", [1360, 1870])
def test_an_enabled_port_that_decodes_no_sample_is_named(cut):
    """make_skipping_levels cut after its SkippingDenominator write and before its port
    writes: the port runs enabled with the denominator at its reset, which skips every
    interval, and the decode names it."""
    d = _decode(swi3score.make_skipping_levels(200, 13)[cut:], cold=False)
    assert len(d.audio_columns()["value"]) == 0
    assert [p["dp_number"] for p in d.config_dataports()["dataports"] if p["enabled"]] == [0]
    named = [g for g in d.guesses() if g["site"] == "no-audio"]
    assert [g["what"] for g in named] == ["device 0 DP0"] and named[0]["sample"] > 0


def test_a_port_that_decodes_samples_is_not_named_no_audio():
    for levels in (swi3score.make_skipping_levels(200, 13), swi3score.make_demo_levels(200)):
        assert not [g for g in _decode(levels, cold=True).guesses() if g["site"] == "no-audio"]


def test_the_session_notes_an_enabled_port_that_decodes_no_sample():
    levels = swi3score.make_skipping_levels(200, 13)[1360:]
    cap = transitions.build_capture_from_levels(levels)
    with import_notes.collect() as notes:
        Session(cap, source={"type": "file", "path": "x"})
    assert any(n.message.startswith("device 0 DP0 runs enabled from sample") for n in notes)


def test_a_port_after_a_phy3_commit_of_an_unheld_column_count_names_the_count():
    """The PHY3 demo cut after its NumColumns_Next write and before the commit that takes it:
    each port run enabled from that commit decodes no sample, and its `no-audio` guess and note
    name the commit's unknown column count, not the port's configuration. A port that decodes
    no sample with no such commit before it keeps the configuration's wording."""
    cap = transitions.demo_capture(64, phy=3)
    with import_notes.collect():
        whole = Session(cap, source={"type": "test"})
    cmds = whole.commands
    write = max(int(c["end_sample"]) for c in cmds
                if c["crc_valid"] and c["command"].startswith("Write") and c["address"] == 0x1081)
    commit = min(int(c["start_sample"]) for c in cmds
                 if c["crc_valid"] and c["is_commit"] and int(c["start_sample"]) > write)
    at = write + 50
    end = int(max(cap.clock_edges[-1], cap.data_edges[-1])) + 1
    with import_notes.collect() as notes:
        s = Session(cap.subcapture(at, end), source={"type": "file", "path": "x"})
    assert len(s.audio_columns()["value"]) == 0
    named = [g for g in s.decoder.guesses() if g["site"] == "no-audio"]
    assert [g["what"] for g in named] == [f"device 0 DP{n}" for n in range(4)]
    cause = (f"the PHY3 column count from the commit at sample {commit - at} is unknown, as "
             f"the capture does not hold the NumColumns_Next it commits")
    assert all(g["sample"] >= commit - at for g in named)
    assert {g["basis"] for g in named} == {"no sample of it is decoded: " + cause}
    assert sorted(n.message for n in notes if " runs enabled from sample " in n.message) == [
        f"{g['what']} runs enabled from sample {g['sample']}, but no sample of it is "
        f"decoded: {cause}." for g in named]
    levels = swi3score.make_skipping_levels(200, 13)[1360:]
    with import_notes.collect() as notes:
        Session(transitions.build_capture_from_levels(levels), source={"type": "file", "path": "x"})
    assert [n.message.split(", but ")[1] for n in notes
            if n.message.startswith("device 0 DP0 runs enabled")] == [
        "no sample of it is decoded: the capture may not hold the configuration it runs with "
        "(import the Visualizer config CSV)."]


# The digest of every decoded sample (device, port, channel, index, value, start) of the
# PHY3 cold-start demo at each low analyzer rate: the `low-rate` guess changes none of them.
_LOW_RATE_DIGESTS = {
    125_000_000: "17be3480b95ec6da1efb9ce0643ea9b9f0769ae9159d2e1c9e05efda3a29c15c",
    80_000_000: "5b86da2db78a921b21c1b5e3b8abd65ca3b5f1a710e7da0beea6745d446f3dab",
}


def _phy3_demo(rate):
    spu = rate / (transitions.DLV_ROW_RATE_HZ * 16)
    return transitions.demo_capture(150, cold_start=True, phy=3, sample_rate_hz=rate,
                                    samples_per_ui=spu)


def _audio_digest(s):
    a = s.audio_columns()
    h = hashlib.sha256()
    for key in ("device", "dp", "channel", "index", "value", "start_sample"):
        h.update(np.ascontiguousarray(a[key], dtype=np.int64).tobytes())
    return h.hexdigest()


@pytest.mark.parametrize("rate, at", [(125_000_000, "2.54"), (80_000_000, "1.6")])
def test_a_phy3_port_below_3_samples_per_ui_is_noted_once_with_its_rate(rate, at):
    """Each port of the PHY3 demo captured at 125 and 80 MS/s (2.54 and 1.63 samples per
    16-column UI) has one `low-rate` guess and one note giving the samples per UI it was
    decoded at; its decoded samples are those the decode gives without the guess."""
    with import_notes.collect() as notes:
        s = Session(_phy3_demo(rate), source={"type": "file", "path": "x"})
    named = [g for g in s.decoder.guesses() if g["site"] == "low-rate"]
    assert [g["what"] for g in named] == [f"device 0 DP{n}" for n in range(4)]
    assert all(g["basis"].startswith(at) and len(g["basis"]) == 4 for g in named)
    assert sorted(n.message for n in notes if "samples per UI" in n.message) == [
        f"{g['what']} is decoded from sample {g['sample']} at {g['basis']} samples per UI of "
        f"the recovered PHY3 clock, below 3: its data columns may be mis-sampled at that rate."
        for g in named]
    assert _audio_digest(s) == _LOW_RATE_DIGESTS[rate]
    s.close()


@pytest.mark.parametrize("phy, rate", [(3, 147_456_000), (3, 150_000_000), (3, 491_520_000),
                                       (1, None), (2, None)])
def test_a_port_at_3_samples_per_ui_or_more_or_off_phy3_is_not_noted(phy, rate):
    """The PHY3 demo at exactly 3, at 3.05 and at 10 samples per UI, and the PHY1 and PHY2
    demos, have no `low-rate` guess and no note of one."""
    cap = (_phy3_demo(rate) if phy == 3 else transitions.demo_capture(64, phy=phy))
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "file", "path": "x"})
    assert len(s.audio_columns()["value"]) > 0
    assert not [g for g in s.decoder.guesses() if g["site"] == "low-rate"]
    assert not [n for n in notes if "samples per UI" in n.message]
    s.close()
