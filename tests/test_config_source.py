"""Each section's data ports come from one configuration source; the geometry is the capture's.

A section's source is `wire` (the capture's own commits), `whole` (a config CSV covering the
whole capture, in a section framed at its NumColumns) or `region` (a config CSV imported for
that section), and a region CSV outranks a whole CSV on its section (Decoder.h, "Configuration
source"). The family crosses the source applied (none, a whole CSV, a region CSV on the last
section, both over that span, and a region CSV on a section that ends mid-capture) with the PHY
and the start of the capture (a Cold Start, a Warm Start after a complete commit, a Warm Start
whose stop pre-empted the commit's SSP, a join past the last commit, and on PHY2 a join inside
the 8-column stretch, before the commit into 16 columns).

For every cell it checks the decode against the oracle, and which notes are shown. The oracle is
the decode without the CSV, with the ports supplied by the wire: the same capture when it holds
its setup, and for a join past the last commit the demo's own audio over the joined stretch.
Each note's presence is a function of the source and the decode outcome, written once in
`_notes_expected`. Each section records its source (`config_source` in Decoder.segments()), and
the family checks it against the rule.

Each capture is a demo that brings up at its Safe-Lock count and commits its last count (and on
PHY3 the CDS column); the CSV is that last stretch's own ports.
"""
import os
import re
from typing import NamedTuple

import numpy as np
import pytest
import swi3score
import test_link_restart as t
from config_text import text_of
from handoff_ledger import expected

from swi3s_studio import import_notes
from swi3s_studio.ingest import transitions
from swi3s_studio.model import Provenance
from swi3s_studio.model.bus_config import BusConfig
from swi3s_studio.session import Session

_CASES = [(1, 0), (2, 0), (3, 2), (3, 3), (3, 10), (3, 12)]
_AUDIO = ("device", "dp", "channel", "value", "start_sample")
# A sample in flight at a commit was opened by the config before it.
_SETTLE_ROWS = 128
_SOURCES = ["wire", "whole", "region", "whole+region", "region-mid"]
_STARTS = ["cold", "warm", "warm-pre", "join", "mid"]


def _demo(phy, cds):
    if phy != 3:
        return transitions.demo_capture(300, cold_start=True, phy=phy)
    rate = transitions.ANALYZER_SAMPLE_RATE_HZ
    d = swi3score.make_demo_levels_phy3(300, cds)
    spu = (rate / transitions.DLV_ROW_RATE_HZ) / 16.0
    return transitions.prepend_cold_start(
        transitions.build_dlv_capture_from_levels(d["levels"], d["row_columns"], spu, rate),
        phy_number=3)


def _idle_start(cap, at, end):
    """(`cap` from the first sample at or after `at` where the clock idles low, that sample)."""
    for k in range(0, 400, 7):
        b = cap.subcapture(at + k, end)
        if not b.initial_clock:
            return b, at + k
    raise AssertionError("no idle-low start")


def _stop_between(cap, lo, hi, b):
    """The first sample past the middle of (lo, hi) where `cap`'s lines are at `b`'s idle levels,
    so the clock stops there with no edge of its own."""
    ce = np.asarray(cap.clock_edges, dtype=np.int64)
    de = np.asarray(cap.data_edges, dtype=np.int64)
    for at in range((lo + hi) // 2, hi):
        clock = bool(cap.initial_clock) ^ bool(np.searchsorted(ce, at) & 1)
        data = bool(cap.initial_data) ^ bool(np.searchsorted(de, at) & 1)
        if (clock, data) == (bool(b.initial_clock), bool(b.initial_data)):
            return at
    raise AssertionError("no idle levels between the commit and its SSP")


class Demo(NamedTuple):
    phy: int
    cds: int
    cap: object        # the Cold-Start demo
    columns: int       # its last stretch's column count
    stretch: object    # the demo from past its last commit, as a capture of its own
    offset: int        # the demo's sample the stretch starts at
    csv: str           # the path of a config CSV of the ports the demo ends with
    audio: list        # the demo's audio, decoded without the CSV
    phased: set        # the (device, port)s of the CSV that transport every row
    sspa: float        # the stretch's sample its first SSPA ends at (inf: none)
    pre_cut: int       # a sample between the last sync-point commit's end and its SSP
    mid_cut: int       # PHY2: an idle-low sample a quarter into the 8-column stretch (0: none)


@pytest.fixture(scope="module")
def demo(request, tmp_path_factory):
    phy, cds = request.param
    cap = _demo(phy, cds)
    alone = Session(cap, source={"type": "test"})
    last = alone.segments[-1]
    assert (last["column_count"], last.get("cds_column", 0)) == (4 if phy == 1 else 16, cds)
    cfg, _notes = BusConfig.from_decoder_config(
        alone.config_dataports_at(int(cap.clock_edges[-1])))
    path = os.path.join(tmp_path_factory.mktemp("csv"), "ports.csv")
    cfg.to_csv_file(path)
    end = int(cap.clock_edges[-1])
    commits = [c for c in alone.commands if c["crc_valid"] and c["is_commit"]]
    settled = max(int(c["end_sample"]) for c in commits)
    b, offset = _idle_start(cap, max(settled, int(last["start_sample"])) + 200000, end)
    cols = alone.audio_columns()
    audio = list(zip(*(np.asarray(cols[k]).tolist() for k in _AUDIO)))
    phased = {(p.device.number, p.dp_number) for p in cfg.dataports
              if p.enabled and p.interval == 0}
    sspa = min((int(c["end_sample"]) - offset for c in alone.commands
                if c["crc_valid"] and c["command"] == "SSPA" and int(c["start_sample"]) >= offset),
               default=float("inf"))
    sscr = [c for c in commits if c["has_sync_point"]][-1]
    pre_cut = _stop_between(cap, int(sscr["end_sample"]),
                            alone.sample_at_bus_row(int(sscr["effective_row"])), b)
    mid_cut = 0
    if phy == 2:
        lo, hi = (int(g["start_sample"]) for g in alone.segments[1:3])
        mid_cut = _idle_start(cap, lo + (hi - lo) // 4, end)[1]
    return Demo(phy, cds, cap, int(last["column_count"]), b, offset, path, audio, phased, sspa,
                pre_cut, mid_cut)


_CAPTURES: dict = {}


def _capture(demo, start):
    key = (demo.phy, demo.cds, start)
    if key not in _CAPTURES:
        gap = int(t._GAP_S * demo.cap.sample_rate_hz)
        end = int(demo.cap.clock_edges[-1])
        if start == "cold":
            cap = demo.cap
        elif start == "warm":
            cap = t._relinked(demo.cap, t._warm_prefixed(demo.stretch), gap)[0]
        elif start == "warm-pre":
            cap = t._relinked(demo.cap.subcapture(0, demo.pre_cut),
                              t._warm_prefixed(demo.stretch), gap)[0]
        elif start == "join":
            cap = demo.stretch
        else:
            cap = demo.cap.subcapture(demo.mid_cut, end)
        _CAPTURES[key] = cap
    return _CAPTURES[key]


def _joined_audio(demo, audio):
    """`audio`, demo samples shifted to the stretch's, from its 5 % mark (the recovered clock
    locks and every port's first whole sample opens in it). A join holds no SSP before its
    first SSPA, so before that mark past the SSPA only the ports that transport every row
    are phased."""
    span = int(demo.stretch.clock_edges[-1])
    lo = span // 20
    out = []
    for a in audio:
        at = a[4] - demo.offset
        if lo <= at <= span and (a[:2] in demo.phased or at >= demo.sspa + lo):
            out.append(a[:4] + (at,))
    return sorted(out)


def _mid_audio(audio, offset, start, end):
    """`audio` shifted by `offset`: every sample before `start`, the first sample of the rows
    framed at the CSV's count, and from that section's 5 % mark on (every port's first whole
    sample at the new count opens in it). A join inside an earlier stretch holds no setup of
    that stretch's ports, so the oracle has none there."""
    lo = start + (end - start) // 20
    return sorted(a[:4] + (a[4] - offset,) for a in audio
                  if a[4] - offset < start or lo <= a[4] - offset <= end)


def _region_section(s, source, columns):
    """The section `source` imports the CSV into: the last for `region` and `whole+region`;
    for `region-mid`, the last section framed at the CSV's `columns` that a later one
    follows."""
    if source in ("region", "whole+region"):
        return len(s.segments) - 1
    if source == "region-mid":
        mid = [i for i, g in enumerate(s.segments[:-1]) if g["column_count"] == columns]
        assert mid, "no section at the CSV's width that a later one follows"
        return mid[-1]
    return None


class Decoded(NamedTuple):
    session: object
    notes: list        # the import notes the last decode showed
    region: object     # the section the CSV is imported into (None: none)


def _decode(demo, start, source):
    """The decode of `start`'s capture under `source`; with no CSV, a join past the last commit
    is given the CSV's width as a pin."""
    cap = _capture(demo, start)
    whole = demo.csv if source in ("whole", "whole+region") else ""
    pin = {0: demo.columns} if start == "join" and source == "wire" else None
    with import_notes.collect() as notes:
        s = Session(cap, source={"type": "test"}, config_csv=whole, forced_column_sections=pin)
    region = _region_section(s, source, demo.columns)
    if region is not None:      # the notes shown are the last decode's
        with import_notes.collect() as notes:
            s.apply_config_csv_at(int(s.segments[region]["start_sample"]), demo.csv)
    return Decoded(s, list(notes), region)


def _view(s, columns):
    """What a decode shows: its bring-ups, geometry, commands, and the audio of the rows where
    the CSV's ports are the wire's: from the last commit's effective row, and in every row
    framed at another count than the CSV's `columns`. Rows are a sample's transport row."""
    commits = [int(c["effective_row"]) for c in s.commands
               if c["crc_valid"] and c["is_commit"] and int(c["effective_row"]) >= 0]
    settled = max(commits, default=-1)
    bases = np.asarray([int(g["row_base"]) for g in s.segments])
    widths = np.asarray([int(g["column_count"]) for g in s.segments])
    cols = s.audio_columns()
    rows = np.asarray(cols["transport_row"], dtype=np.int64)
    width = widths[np.maximum(np.searchsorted(bases, rows, side="right") - 1, 0)]
    keep = (rows >= settled + _SETTLE_ROWS) | (width != columns)
    audio = sorted(zip(*(np.asarray(cols[k])[keep].tolist() for k in _AUDIO)))
    return {
        "bring-ups": [x.sequence for x in s.link_controls],
        "geometry": [(g["column_count"], g.get("cds_column", 0), g["restart"])
                     for g in s.segments],
        "commands": [(int(c["start_sample"]), c["command"], c["crc_valid"])
                     for c in s.commands],
        "audio": audio,
    }


_ORACLES: dict = {}


def _mid_start(s):
    """The sample a mid-stretch join's last section, framed at the CSV's count, opens at."""
    return int(s.segments[-1]["start_sample"])


def _mid_end(demo):
    return int(demo.cap.clock_edges[-1]) - demo.mid_cut


def _oracle(demo, start):
    key = (demo.phy, demo.cds, start)
    if key not in _ORACLES:
        s = _decode(demo, start, "wire").session
        _ORACLES[key] = _view(s, demo.columns)
        if start == "join":     # the ports the demo's own setup supplies
            _ORACLES[key]["audio"] = _joined_audio(demo, demo.audio)
        if start == "mid":
            _ORACLES[key]["audio"] = _mid_audio(
                [a for a in demo.audio if a[4] >= demo.mid_cut + _mid_start(s)],
                demo.mid_cut, _mid_start(s), _mid_end(demo))
    return _ORACLES[key]


def _sources_expected(s, source, region, columns):
    """Each section's configuration source by the rule: a region CSV's section is `region`,
    else a section framed at a whole CSV's NumColumns is `whole`, else `wire`."""
    whole = source in ("whole", "whole+region")
    return ["region" if i == region else
            "whole" if whole and int(g["column_count"]) == columns else "wire"
            for i, g in enumerate(s.segments)]


def _notes_expected(s, source, phy, columns):
    """The guess sites whose notes a decode under `source` shows, from its outcome.

    - no-configuration: no CSV, the capture holds a CRC-valid command, the decode configured no
      port, and the capture does not open with a Cold Start (which makes it moot);
    - csv-columns: a whole CSV, and no section is framed at its NumColumns;
    - csv-geometry: a whole CSV, and the capture frames its first rows at another count with
      no bring-up to seed it (FBCSE; a PHY3 join is framed by its partial-capture seed)."""
    widths = [int(g["column_count"]) for g in s.segments]
    whole = source in ("whole", "whole+region")
    sites = set()
    if (source == "wire" and any(c["crc_valid"] for c in s.commands) and s.audio_count == 0
            and s.link_control.sequence != "cold"):
        sites.add("no-configuration")
    if whole and columns not in widths:
        sites.add("csv-columns")
    if whole and phy != 3 and s.link_control.sequence == "none" and widths[0] != columns:
        sites.add("csv-geometry")
    return sites


def _notes_shown(notes):
    """The guess site of each note shown (Session._GUESS_NOTES); a note of no guess site, a
    framing note (Session._FRAMING_NOTE), a phase note (`ssp-phase`) or a join
    note (`settling`, and an `unknown-field` the capture rather than a config CSV leaves
    unknown) is not the source's."""
    patterns = {site: re.compile(re.sub(r"\\\{\w+\\\}", ".*", re.escape(text)))
                for site, text in Session._GUESS_NOTES.items()
                if text != Session._FRAMING_NOTE
                and site not in ("settling", "ssp-phase")}
    return {site for n in notes for site, p in patterns.items() if p.fullmatch(n.message)
            and (site != "unknown-field" or "config CSV cannot carry" in n.message)}


def _cells():
    for phy, cds in _CASES:
        case = f"phy{phy}" if phy != 3 else f"phy3-cds{cds}"
        for start in _STARTS:
            if start == "mid" and phy != 2:
                continue        # only the PHY2 demo has a stretch at another width before its last
            for source in _SOURCES:
                # A region that ends mid-capture is a section at the CSV's width that a later
                # one follows: the Warm Start after a complete commit has one.
                if source == "region-mid" and start != "warm":
                    continue
                yield pytest.param((phy, cds), start, source, id=f"{case}-{start}-{source}")


_TEST = "test_a_section_decodes_its_configuration_source"


@pytest.mark.parametrize("demo, start, source", list(_cells()), indirect=["demo"])
def test_a_section_decodes_its_configuration_source(request, demo, start, source):
    """A case the hand-off ledger holds must fail, and is reported as owed; one that passes
    fails as a stale entry."""
    point = request.node.callspec.id
    owed = point in expected(_TEST)
    try:
        _compare(demo, start, source)
    except AssertionError:
        if owed:
            pytest.xfail(f"{point}: on the hand-off ledger")
        raise
    assert not owed, f"{point} passes: delete its hand-off ledger entry"


def _compare(demo, start, source):
    oracle = _oracle(demo, start)
    if source == "wire":
        assert oracle["audio"] or start == "mid"
        if start not in ("join", "mid"):   # a join holds no commit to place the PHY3 CDS
            assert oracle["geometry"][-1][:2] == (demo.columns, demo.cds)
            assert any(v for _s, _c, v in oracle["commands"])
    d = _decode(demo, start, source)
    s = d.session
    assert [g["config_source"] for g in s.segments] == _sources_expected(
        s, source, d.region, demo.columns), "sources"
    assert _notes_shown(d.notes) == _notes_expected(s, source, demo.phy, demo.columns), "notes"
    if source == "wire":
        if start == "join":                # pinned to the CSV's width: the CDS is read there
            assert [(int(g["column_count"]), int(g.get("cds_column", 0))) for g in s.segments] \
                == [(demo.columns, demo.cds)], "geometry"
        return
    mine = _view(s, demo.columns)
    if start == "join":
        mine["audio"] = _joined_audio(demo._replace(offset=0), mine["audio"])
    if start == "mid":
        mine["audio"] = _mid_audio(mine["audio"], 0, _mid_start(s), _mid_end(demo))
    for what in ("bring-ups", "geometry", "commands", "audio"):
        assert mine[what] == oracle[what], what


# The columns an unpinned join past the last commit reads, by the stretch's CDS column: the
# count whose decode reads the most CRC-valid commands with the CDS at Column 2.
_JOIN_READS = {2: 16, 3: 4, 10: 4, 11: 2, 12: 2, 13: 4, 14: 4}


@pytest.mark.parametrize("demo", [(3, c) for c in sorted(_JOIN_READS)], indirect=True,
                         ids=[f"phy3-cds{c}" for c in sorted(_JOIN_READS)])
def test_an_unpinned_phy3_join_says_its_column_count_is_a_guess(demo):
    """A PHY3 join past the last commit, with no pin and no CSV, reads the columns its measured
    pick gives, and no NumColumns commit confirms them, so the decode says the framing is a
    guess (`dlv-columns`, or `dlv-lock` where the recovered clock's row phase is the guess)
    whatever its CRC-valid commands."""
    with import_notes.collect():
        s = Session(_capture(demo, "join"), source={"type": "test"})
    assert s.is_dlv and s.dlv_detected is not None
    assert [int(g["column_count"]) for g in s.segments] == [_JOIN_READS[demo.cds]]
    sites = {g["site"] for g in s.decoder.guesses() + s._link_guesses(s.decoder.guesses())}
    assert sites & {"dlv-columns", "dlv-lock"}


def _csv_provenance(files):
    return {(dev, a) for dev, f in files.items() for a, _v in f.items()
            if f.provenance(a) == Provenance.CSV}


@pytest.mark.parametrize("demo", _CASES, indirect=True,
                         ids=[f"phy{p}" if p != 3 else f"phy3-cds{c}" for p, c in _CASES])
def test_the_session_shows_each_section_its_configuration_source(demo):
    """Under a whole CSV, the bus grid, the exported config and the register map at a sample
    show the config of its section's source: a Wire section's as without the CSV, a WholeCsv
    section's with the CSV's registers under the wire's (CSV provenance). A manual SSP
    re-phases only a decode whose first section's ports are a CSV's."""
    alone = _decode(demo, "cold", "wire").session
    s = _decode(demo, "cold", "whole").session
    ends = [int(g["start_sample"]) for g in s.segments[1:]] + [int(s.capture.clock_edges[-1])]
    sources = []
    for g, end in zip(s.segments, ends):
        at = (int(g["start_sample"]) + end) // 2
        sources.append(g["config_source"])
        csv = _csv_provenance(s.register_files_at(at))
        if g["config_source"] == "wire":
            assert s.config_dataports_at(at) == alone.config_dataports_at(at)
            assert s.grid_cells_at(at, 8) == alone.grid_cells_at(at, 8)
            assert not csv
        else:
            assert csv
    assert sources[0] == "wire" and "whole" in sources
    s.set_ssp_row(7)
    assert not s.ssp_effective
    if demo.phy == 3 and demo.cds != 2:
        return      # the PHY3 joins at another CDS column are on the hand-off ledger
    joined = _decode(demo, "join", "whole").session
    assert joined.segments[0]["config_source"] == "whole"
    joined.set_ssp_row(7)
    assert joined.ssp_effective


# The capture rewriting a port the whole CSV sets: `none` (the capture holds no write of it),
# `before` (written before the capture's first commit, which commits it), `after` (rewritten
# after the first commit, and committed), `uncommitted` (written and never committed).
_REWRITES = ["none", "before", "after", "uncommitted"]
# How the CSV differs from the wire's ports: DP0 disabled or DP1 moved four columns (dual-ranked
# registers), or DP0's SampleSize changed (a single-ranked register).
_CHANGES = ["dp0-off", "dp1-hstart", "dp0-size"]


def _changed_csv(path, change, out):
    """The config CSV at `path` with `change` applied, written to `out`."""
    rows = []
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for line in text.split("\n"):
        cells = line.split(",")
        if change == "dp0-off" and cells[0] == "Enabled":
            cells[1] = "False"
        if change == "dp1-hstart" and cells[0] == "HorizontalStart_REG":
            cells[2] = str(int(cells[2]) + 4)
        if change == "dp0-size" and cells[0] == "SampleSize_REG":
            cells[1] = "7" if cells[1] != "7" else "3"
        rows.append(",".join(cells))
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows))
    return out


def _port_writes(s):
    return [c for c in s.commands if c["crc_valid"] and c["command"] == "WriteA32"
            and 0x2000 <= int(c["address"]) < 0x3000]


def _rewrite_capture(demo, rewrite):
    """(the capture of `rewrite` cut from the demo, the demo sample whose wire ports the CSV
    takes). The demo writes every port before its first commit and, outside PHY3, again before
    its second; the cut keeps the writes `rewrite` names."""
    alone = _decode(demo, "cold", "wire").session
    commits = [c for c in alone.commands if c["crc_valid"] and c["is_commit"]]
    ssp = [alone.sample_at_bus_row(int(c["effective_row"])) for c in commits]
    later = [c for c in _port_writes(alone) if int(c["start_sample"]) > ssp[0]]
    end = int(demo.cap.clock_edges[-1])
    if rewrite == "none":
        return demo.stretch, end
    if rewrite == "after":
        return demo.cap, int(alone.segments[-1]["start_sample"]) + 60000
    if rewrite == "before":
        cut = int(later[0]["start_sample"]) - 1000 if later else end
        assert ssp[0] < cut
        return demo.cap.subcapture(0, cut), cut
    cut = (int(later[-1]["end_sample"]) + int(commits[1]["start_sample"])) // 2
    b, start = _idle_start(demo.cap, ssp[0] + 20000, cut)
    assert start < int(later[0]["start_sample"])
    return b, start


def _rewrite_cells():
    for phy, cds in _CASES:
        case = f"phy{phy}" if phy != 3 else f"phy3-cds{cds}"
        for rewrite in _REWRITES:
            if phy == 3 and rewrite in ("after", "uncommitted"):
                continue        # the PHY3 demo writes its ports once, before its one commit
            for change in _CHANGES:
                yield pytest.param((phy, cds), rewrite, change, id=f"{case}-{rewrite}-{change}")


def _ports(cfg):
    return sorted(tuple(sorted(p.items())) for p in cfg["dataports"] if p["enabled"])


def _map_ports(files):
    """The ports the register map's in-effect values configure: each dual-ranked register's
    _CURR rank, each single-ranked register's one value."""
    replay, devices = [], 0
    for dev, f in files.items():
        for addr, value in f.items():
            res = f.rmap.resolve(addr)
            v = f.curr_value(addr) if res and res.register.dual_ranked else value
            replay.append({"is_write": True, "device_mask": 1 << dev, "address": addr,
                           "data": bytes([v])})
            devices |= 1 << dev
    replay.append({"is_commit": True, "commit_confirmed": True, "group_mask": 0xFF,
                   "device_mask": devices})
    return _ports(swi3score.config_from_commands(replay))


_PORTS_TEST = "test_the_decode_runs_the_ports_the_session_shows"


@pytest.mark.parametrize("demo, rewrite, change", list(_rewrite_cells()), indirect=["demo"])
def test_the_decode_runs_the_ports_the_session_shows(request, demo, rewrite, change, tmp_path):
    """Under a whole CSV that differs from the wire's ports, at the capture's last sample the
    ports the decode runs are the ones the exported config and the register map show: the CSV's
    registers with the capture's writes and commits applied on top, later writes winning. A
    case the hand-off ledger holds must fail, and is reported as owed."""
    point = request.node.callspec.id
    owed = point in expected(_PORTS_TEST)
    try:
        _compare_ports(demo, rewrite, change, tmp_path)
    except AssertionError:
        if owed:
            pytest.xfail(f"{point}: on the hand-off ledger")
        raise
    assert not owed, f"{point} passes: delete its hand-off ledger entry"


def _compare_ports(demo, rewrite, change, tmp_path):
    cap, ref = _rewrite_capture(demo, rewrite)
    alone = _decode(demo, "cold", "wire").session
    cfg, _notes = BusConfig.from_decoder_config(alone.config_dataports_at(ref))
    wire = str(tmp_path / "wire.csv")
    cfg.to_csv_file(wire)
    csv = _changed_csv(wire, change, str(tmp_path / "changed.csv"))
    s = Session(cap, source={"type": "test"}, config_csv=csv)
    assert s.segments[-1]["config_source"] == "whole"
    at = int(cap.clock_edges[-1])
    ran = _ports(s.decoder.config_dataports())
    assert ran
    assert ran == _ports(s.config_dataports_at(at)), "exported config"
    assert ran == _map_ports(s.register_files_at(at)), "register map"
    # A write of the capture's to a single-ranked register (SampleSize) replaces the CSV's
    # value at once; one to a dual-ranked register's _NEXT (the port's enable and placement)
    # only at its commit.
    if rewrite == "none":
        rule = _placed(swi3score.read_config(text_of(csv)).fields)
    elif rewrite == "uncommitted":
        wire_size = {(p["device_number"], p["dp_number"]): p["sample_size"]
                     for p in alone.config_dataports_at(ref + at)["dataports"]}
        rule = sorted((dev, dp, hstart, wire_size[(dev, dp)])
                      for dev, dp, hstart, _size in _placed(swi3score.read_config(text_of(csv)).fields))
    else:
        rule = _placed(alone.config_dataports_at(at))
    assert _placed(s.decoder.config_dataports()) == rule, "the rule"


def _placed(cfg):
    return sorted((p["device_number"], p["dp_number"], p["horizontal_start"], p["sample_size"])
                  for p in cfg["dataports"] if p["enabled"])


_SYNC_POINT_OFFSET = 0x1014
# A whole CSV of a 4-column bus that enables no port: the commit below is all it decodes.
_NO_PORT_CSV = "\n".join(["NumColumns_REG,3", "RowRate,1536", "Enabled," + ",".join(["False"] * 12)])
# A whole CSV of a 4-column bus whose DP0 on device 0 runs 16-bit samples every 32 rows.
_DP0_CSV = "\n".join(["NumColumns_REG,3", "RowRate,1536"] + [
    f"{name},{dp0}," + ",".join([rest] * 11) for name, dp0, rest in (
        ("Enabled", "True", "False"), ("DeviceNumber_REG", "0", "0"), ("EnableCh_REG", "1", "0"),
        ("SampleSize_REG", "15", "0"), ("Interval_REG", "31", "0"),
        ("HorizontalStart_REG", "3", "0"))])


def _decode_phases(phases, source, csv):
    """The decode of `phases` to device 0 on a 4-column bus under `source`, with `csv` the
    whole CSV; it has one section, of that source."""
    import test_native_command_parser as cp
    cds = cp._idle(4)
    for p in phases:
        cds += p + cp._idle(2)
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.forced_column_count, st.decode_audio = 4, False
    if source in ("whole", "whole+region"):
        st.config_text = csv
    if source in ("region", "whole+region"):
        st.imported_config_sections = [0]
    d = swi3score.Decoder(swi3score.MemorySampleSource(cp._bus(4, {0: cds + cp._idle(4)}),
                                                       98_304_000, 4), st)
    d.run()
    assert [g["config_source"] for g in d.segments()] == [
        "region" if "region" in source else source]
    return d


def _sscr_row(offset, source):
    """The effective row of a confirmed commit (Row_Delay 14) after a WriteA32 of
    SyncPointOffset `offset` to device 0, on a 4-column bus decoded under `source`."""
    import test_native_command_parser as cp
    phases = [cp._ping(), cp._write(packet=[0, 0, 0, _SYNC_POINT_OFFSET >> 8,
                                            _SYNC_POINT_OFFSET & 0xFF, offset]),
              cp._confirmed_commit(0x00)] + [cp._ping()] * 20
    d = _decode_phases(phases, source, _NO_PORT_CSV)
    [row] = [c["effective_row"] for c in d.commands() if c["command"] == "SSCR"]
    return row


@pytest.mark.parametrize("source", ["wire", "whole", "region", "whole+region"])
@pytest.mark.parametrize("offset", [0, 2, 5])
def test_a_commit_s_ssp_row_takes_the_snooped_sync_point_offset(offset, source):
    """A commit's SSP row is Row_Delay minus the device's snooped SyncPointOffset rows after
    it, under every configuration source: a config CSV carries no SyncPointOffset."""
    assert _sscr_row(offset, source) == _sscr_row(0, "wire") - offset


@pytest.mark.parametrize("source", ["wire", "whole", "region", "whole+region"])
@pytest.mark.parametrize("address, value, flags", [
    (0x2009, 0x17, (True, False)),      # DP0's SampleSize 16 -> 24 bits while it runs
    (0x2009, 0x0F, (False, False)),     # the SampleSize DP0 has: nothing changes
    (0x20C1, 0x01, (False, True)),      # DP0's EnableCh_CURR, with an Interval of 32 rows
], ids=["size-changed", "size-kept", "enablech-curr"])
def test_the_command_checks_read_the_section_s_register_state(address, value, flags, source):
    """A write's running-port and EnableCh_CURR checks read the register state the section's
    ports are built from: under a whole CSV, the CSV's registers with the capture's writes on
    top, where DP0 runs; under the wire or a region CSV, the snoop, where no port runs."""
    import test_native_command_parser as cp
    phases = [cp._ping(), cp._write(packet=[0, 0, 0, address >> 8, address & 0xFF, value])]
    d = _decode_phases(phases + [cp._ping()] * 4, source, _DP0_CSV)
    [w] = [c for c in d.commands() if c["command"] == "WriteA32" and c["crc_valid"]]
    assert (w["running_port_write_error"], w["enablech_curr_error"]) == (
        flags if source == "whole" else (False, False))
