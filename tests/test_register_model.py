"""Register-model tests: spec load, address->field resolution, provenance.

Run: python3 -m pytest tests/test_register_model.py
"""
import pytest

from swi3s_studio import decode_capture
from swi3s_studio.ingest import transitions
from swi3s_studio.model import DeviceRegisterFile, Provenance, RegisterMap, apply_commands


def test_load_and_resolve():
    rm = RegisterMap.default()
    assert "SLC" in rm.blocks and "DP" in rm.blocks

    # SLC NumColumns @ 0x1081 (dual-ranked _NEXT), excess-1 ColumnCount field.
    r = rm.resolve(0x1081)
    assert r and r.block == "SLC" and r.register.name == "NumColumns"
    assert r.rank == "NEXT"
    nc = next(f for f in r.register.fields if f.name == "NumColumns")
    assert nc.excess1 and (nc.hi, nc.lo) == (4, 0)
    # _CURR alias resolves to the same register.
    rc = rm.resolve(0x1081 + 0x40)
    assert rc and rc.register.name == "NumColumns" and rc.rank == "CURR"

    # DP0 PortControl @ 0x200B: ScramblerEn bit3 RESETS TO 1 (the key caveat).
    pc = rm.resolve(0x200B)
    assert pc and pc.dp_index == 0 and pc.register.name == "PortControl"
    se = next(f for f in pc.register.fields if f.name == "ScramblerEn")
    assert se.reset == 1, "ScramblerEn must reset to 1"

    # DP3 offset math.
    d3 = rm.resolve(0x2000 + 3 * 0x100 + 0x09)
    assert d3 and d3.dp_index == 3 and d3.register.name == "SampleSizeGrouping"


def test_field_summary():
    rm = RegisterMap.default()
    # Write of 0x03 to NumColumns -> ColumnCount = 3+1 reported as raw field=3.
    s = rm.field_summary(0x1081, 0x03)
    assert "NumColumns=3" in s
    # DP0 0x81 byte 0x82 -> EnableCh0=1, HorizontalCount=2.
    s2 = rm.field_summary(0x2081, 0x82)
    assert "EnableCh0=1" in s2 and "HorizontalCount=2" in s2


def test_enum_decode():
    rm = RegisterMap.default()
    # PM_Action enum: link state-machine actions decode to names (the "Effect of Explicitly
    # Commiting a Peripheral Management Action" table).
    assert "PM_Action=Enter_Dormant" in rm.field_summary(0x1011, 0x04)
    assert "PM_Action=Enter_Sleeping" in rm.field_summary(0x1011, 0x08)
    assert "PM_Action=Stay_Attached" in rm.field_summary(0x1011, 0x00)
    # WakeReqEnable bit.
    assert "WakeReqEnable=1" in rm.field_summary(0x1010, 0x01)


def test_phy_and_cds_blocks_resolve():
    rm = RegisterMap.default()
    assert {"CDS", "PHY1", "PHY2", "PHY3"} <= set(rm.blocks)
    # CDS transport: DriveType (0x1186) enum, and the dual-ranked _CURR alias.
    assert "CDS_DriveType=Normal" in rm.field_summary(0x1186, 0x80)
    assert rm.resolve(0x11C6).rank == "CURR"           # _CURR = _NEXT + 0x40
    # CDS bit/guard/tail field decode.
    s = rm.field_summary(0x1187, 0x08)                 # GuardEnable bit3
    assert "CDS_GuardEnable=add_guard_bit" in s
    # PHY blocks resolve (electrical params) with ramp-type enums.
    assert rm.resolve(0x182).block == "PHY1"
    assert "G-Ramp" in rm.field_summary(0x182, 0x06)
    assert rm.resolve(0x382).block == "PHY3"


def test_link_events():
    from swi3s_studio.analysis import link_events
    rm = RegisterMap.default()
    cmds = [
        {"command": "WriteA32", "crc_valid": True, "has_address": True,
         "address": 0x1011, "data": bytes([0x04]), "device_mask": 0b10,
         "bus_row": 1234, "start_sample": 5000},
        {"command": "WriteA32", "crc_valid": True, "has_address": True,
         "address": 0x2081, "data": bytes([0x81])},        # not PM_Action
        {"command": "WriteA32", "crc_valid": False, "has_address": True,
         "address": 0x1011, "data": bytes([0x08])},        # bad CRC -> ignored
    ]
    ev = link_events(cmds, rm)
    assert len(ev) == 1
    assert ev[0]["action"] == "Enter_Dormant" and ev[0]["bus_row"] == 1234


def test_reset_seed_and_provenance():
    rm = RegisterMap.default()
    dev = DeviceRegisterFile(rm, 0)
    # Reset seed: ScramblerEn defaults to 1 (DP0 PortControl @ 0x200B bit3).
    assert dev.value(0x200B) & 0x08, "ScramblerEn reset bit not seeded"
    assert dev.provenance(0x200B) == Provenance.DEFAULT
    # Apply a write -> provenance flips to WRITTEN.
    dev.apply_write(0x200B, bytes([0x00]))
    assert dev.value(0x200B) == 0x00
    assert dev.provenance(0x200B) == Provenance.WRITTEN


def test_decode_reset_table_matches_spec():
    # The C++ decode path sources un-written register values from a single reset
    # table (CRegisterModel::resetOf). It must match the spec model
    # (data/registers.json) for EVERY DP-block register, so a non-zero spec reset
    # can never be silently dropped.
    import swi3score

    from swi3s_studio.model.registers import DP_BASE
    rm = RegisterMap.default()
    for r in rm.blocks.get("DP", []):
        spec = r.reset_byte()
        cpp = swi3score.register_reset(DP_BASE + r.offset)
        assert cpp == spec, f"DP 0x{r.offset:02X} {r.name}: decode 0x{cpp:02X} != spec 0x{spec:02X}"
    # The SLC registers the decode reads must reset to 0 (so the decode's 0 default
    # is correct); their non-zero handling is special-cased (cold-start / SSP).
    slc = {r.name: r.reset_byte() for r in rm.blocks.get("SLC", [])}
    for nm in ("NumColumns", "SkippingDenominator_L", "SkippingDenominator_H",
               "SyncPointOffset", "ShortProtocolSpacer"):
        assert slc[nm] == 0, f"SLC {nm} reset expected 0, got 0x{slc[nm]:02X}"


def test_apply_decoded_commands():
    res = decode_capture(transitions.demo_capture(8))
    rm = RegisterMap.default()
    files = apply_commands(rm, res.commands)
    assert 0 in files, "device 0 should have register writes"
    dev0 = files[0]
    # Demo writes NumColumns_NEXT=15 (16 cols), DP0 SampleSize=15 (16-bit PCM), and
    # EnableCh0 (0x2081 bit7); all WRITTEN.
    assert dev0.value(0x1081) == 0x0F
    assert dev0.provenance(0x1081) == Provenance.WRITTEN
    assert dev0.value(0x2009) == 0x0F                     # SampleSizeGrouping = 16-bit PCM
    assert dev0.value(0x2081) & 0x80                      # EnableCh0 set
    assert dev0.provenance(0x2081) == Provenance.WRITTEN
    # The demo is a single device.
    assert set(files) == {0}


def test_register_override_unifies_grid_registers_audio():
    """A section-scoped what-if override of a register's _CURR rank re-decodes and drives
    ALL of the audio decode, bus grid, and register map from the one C++ config model —
    no independent notions. The decode reads _CURR, so forcing DP0 EnableCh0's _CURR to
    0 changes the audio; the register map shows it with Provenance.UI on _CURR; clearing
    restores everything. (A _NEXT-rank override stages only — see the next test.)"""
    from swi3s_studio.session import Session
    s = Session.from_demo(64)
    dev = sorted(s.register_files_at(None))[0]
    smp = int(s.capture.clock_edges[-1])
    sect = s.segment_index_for_sample(smp)
    base_audio = s.audio_count
    base_grid = sorted(map(repr, s.grid_cells_at(smp, 8)))

    before = s.register_files_at(smp)
    s.set_register_override(sect, dev, 0x20C1, 0x00)     # _CURR alias of DP0 EnableCh0/HCount (0x2081)
    assert s.audio_count != base_audio, "CURR override did not reach the audio decode"
    assert sorted(map(repr, s.grid_cells_at(smp, 8))) != base_grid, \
        "CURR override did not reach the bus grid"
    next_before = (before[dev].value(0x2081), before[dev].provenance(0x2081))
    f = s.register_files_at(smp)
    assert (f[dev].value(0x2081), f[dev].provenance(0x2081)) == next_before   # _NEXT row unchanged
    assert f[dev].curr_value(0x2081) == 0x00
    assert f[dev].curr_provenance(0x2081) == Provenance.UI   # display provenance, section-scoped

    s.clear_register_overrides()                          # re-decodes back
    assert s.audio_count == base_audio
    assert sorted(map(repr, s.grid_cells_at(smp, 8))) == base_grid
    assert s.register_files_at(smp)[dev].curr_provenance(0x2081) != Provenance.UI


def test_register_override_next_rank_only():
    """Overriding a register's _NEXT rank stages ONLY _NEXT: _CURR is untouched, so the
    decode (which reads _CURR) is unchanged. This is the causal model — to change the
    committed value, edit _CURR directly (previous test)."""
    from swi3s_studio.session import Session
    s = Session.from_demo(64)
    dev = sorted(s.register_files_at(None))[0]
    smp = int(s.capture.clock_edges[-1])
    sect = s.segment_index_for_sample(smp)
    base_audio = s.audio_count
    curr0 = s.register_files_at(smp)[dev].curr_value(0x2090)

    s.set_register_override(sect, dev, 0x2090, 0x00)     # _NEXT-base rank
    f = s.register_files_at(smp)[dev]
    assert f.value(0x2090) == 0x00 and f.provenance(0x2090) == Provenance.UI   # NEXT forced
    assert f.curr_value(0x2090) == curr0                 # CURR untouched
    assert s.audio_count == base_audio, "a NEXT-only override must not change the decode"


def test_register_map_sourced_from_cpp_matches_python_oracle():
    """The register map's VALUES come from the C++ decode authority (same model as grid
    + audio) via register_files_at. The Python replay (apply_commands) is an independent
    oracle: at several cursor samples, the C++-sourced files must match it for NEXT +
    CURR + written/default provenance."""
    from swi3s_studio.model import DeviceRegisterFile, apply_commands
    from swi3s_studio.session import Session
    s = Session.from_demo(64)
    rm = s.register_map
    last = int(s.capture.clock_edges[-1])
    samples = [0, last // 4, last // 2, (3 * last) // 4, last]
    checked = 0
    for smp in samples:
        cpp = s.register_files_at(smp)                              # production: C++-sourced
        oracle = apply_commands(rm, s._commands_in_effect(smp),     # independent Python replay
                                peripheral_maps=s.peripheral_maps)
        for dev in sorted(set(cpp) | set(oracle)):
            cf = cpp.get(dev) or DeviceRegisterFile(rm, dev)
            of = oracle.get(dev) or DeviceRegisterFile(rm, dev)
            addrs = {a for a, _ in cf.items()} | {a for a, _ in of.items()}
            for a in addrs:
                res = rm.resolve(a)
                dual = bool(res and res.register.dual_ranked)
                assert cf.value(a) == of.value(a), \
                    f"NEXT mismatch @{smp} dev{dev} 0x{a:04X}: {cf.value(a)} vs {of.value(a)}"
                if dual:
                    assert cf.curr_value(a) == of.curr_value(a), \
                        f"CURR mismatch @{smp} dev{dev} 0x{a:04X}"
                assert cf.provenance(a) == of.provenance(a), \
                    f"provenance mismatch @{smp} dev{dev} 0x{a:04X}"
                checked += 1
    assert checked > 0


def test_register_read_overlay():
    """Reads reveal the device's live value (READ provenance), modelled by the C++
    authority (CRegisterModel::ApplyRead). A CRC-valid ReadA32 routed through
    _build_register_files must surface with READ provenance."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    read_cmd = {"has_read_data": True, "read_data_crc_valid": True, "has_address": True,
                "device_mask": 0b1, "address": 0x1081, "read_data": bytes([0x0A])}
    files = s._build_register_files([read_cmd], None)
    assert files[0].value(0x1081) == 0x0A
    assert files[0].provenance(0x1081) == Provenance.READ


def test_register_reads_sourced_from_cpp_match_oracle():
    """Reads are modelled in the C++ authority (register_files come from
    registers_from_commands via ApplyRead). Cross-check against the independent
    apply_commands oracle (which models reads its own way): a write→commit→read
    stream must agree on value/curr_value AND provenance (WRITTEN vs READ) for every
    touched register. Locks the C++ read modelling to the oracle so they can't drift."""
    from swi3s_studio.model import DeviceRegisterFile, apply_commands
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    rm = s.register_map
    # Write NumColumns_NEXT, commit it (→ _CURR), then read the DP0 PortControl the
    # device reports live, plus a read of a NEXT-base dual register.
    cmds = [
        {"command": "WriteA32", "crc_valid": True, "has_address": True,
         "address": 0x1081, "data": bytes([0x0F]), "device_mask": 0b1},
        {"is_commit": True, "commit_confirmed": True, "group_mask": 0x01, "device_mask": 0b1},
        {"has_read_data": True, "read_data_crc_valid": True, "has_address": True,
         "device_mask": 0b1, "address": 0x200B, "read_data": bytes([0x08])},   # single-ranked
        {"has_read_data": True, "read_data_crc_valid": True, "has_address": True,
         "device_mask": 0b1, "address": 0x1081, "read_data": bytes([0x07])},   # dual _NEXT
    ]
    cpp = s._build_register_files(cmds, None)                 # production: C++-sourced (reads in C++)
    oracle = apply_commands(rm, cmds)                          # independent Python replay + read overlay
    checked = 0
    for dev in sorted(set(cpp) | set(oracle)):
        cf = cpp.get(dev) or DeviceRegisterFile(rm, dev)
        of = oracle.get(dev) or DeviceRegisterFile(rm, dev)
        addrs = {a for a, _ in cf.items()} | {a for a, _ in of.items()}
        for a in addrs:
            res = rm.resolve(a)
            dual = bool(res and res.register.dual_ranked)
            assert cf.value(a) == of.value(a), \
                f"value mismatch dev{dev} 0x{a:04X}: {cf.value(a):#x} vs {of.value(a):#x}"
            if dual:
                assert cf.curr_value(a) == of.curr_value(a), f"curr mismatch dev{dev} 0x{a:04X}"
            assert cf.provenance(a) == of.provenance(a), \
                f"provenance mismatch dev{dev} 0x{a:04X}: {cf.provenance(a)} vs {of.provenance(a)}"
            checked += 1
    # The commit promoted the write, and the _NEXT read left _CURR as committed.
    assert cpp[0].curr_value(0x1081) == 0x0F
    assert cpp[0].curr_provenance(0x1081) == Provenance.WRITTEN
    # The reads must actually be present and READ-tagged (not just trivially equal).
    assert cpp[0].value(0x200B) == 0x08 and cpp[0].provenance(0x200B) == Provenance.READ
    assert cpp[0].value(0x1081) == 0x07 and cpp[0].provenance(0x1081) == Provenance.READ
    assert checked > 0


def _assert_cpp_matches_oracle(s, cmds):
    """The C++-sourced files and the apply_commands oracle agree on every touched register's
    _NEXT value and provenance, and on the _CURR value and provenance of a dual-ranked one."""
    from swi3s_studio.model import DeviceRegisterFile
    rm = s.register_map
    cpp = s._build_register_files(cmds, None)
    oracle = apply_commands(rm, cmds)
    for dev in sorted(set(cpp) | set(oracle)):
        cf = cpp.get(dev) or DeviceRegisterFile(rm, dev)
        of = oracle.get(dev) or DeviceRegisterFile(rm, dev)
        for a in {a for a, _ in cf.items()} | {a for a, _ in of.items()}:
            res = rm.resolve(a)
            assert (cf.value(a), cf.provenance(a)) == (of.value(a), of.provenance(a)), hex(a)
            if res and res.register.dual_ranked:
                assert (cf.curr_value(a), cf.curr_provenance(a)) == (
                    of.curr_value(a), of.curr_provenance(a)), hex(a)
    return cpp


def test_a_curr_alias_read_after_a_commit_leaves_the_next_row_alone():
    """NumColumns (_NEXT 0x1081, _CURR 0x10C1) is written and committed; a bus read of the
    _CURR alias then changes _CURR only. The _NEXT row still holds the value written there,
    as the oracle holds it."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    cmds = [_oracle_write(0x1081, bytes([0x0F]), 1), _oracle_commit(True, 2),
            _oracle_read(0x10C1, bytes([0x07]), 3, True)]
    f = _assert_cpp_matches_oracle(s, cmds)[0]
    assert (f.value(0x1081), f.provenance(0x1081)) == (0x0F, Provenance.WRITTEN)
    assert (f.curr_value(0x1081), f.curr_provenance(0x1081)) == (0x07, Provenance.READ)


def test_a_curr_alias_read_of_a_register_never_written_leaves_the_next_row_at_reset():
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    f = _assert_cpp_matches_oracle(
        s, [_oracle_read(0x10C1, bytes([0x07]), 1, True)])[0]
    assert f.value(0x1081) == DeviceRegisterFile(s.register_map, 0).value(0x1081)
    assert f.provenance(0x1081) == Provenance.DEFAULT
    assert (f.curr_value(0x1081), f.curr_provenance(0x1081)) == (0x07, Provenance.READ)


def test_a_commit_leaves_the_next_register_holding_its_value():
    """After a commit the _NEXT row still shows the committed value, WRITTEN, and a second
    commit of the same group changes neither rank."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    cmds = [_oracle_write(0x1081, bytes([0x0F]), 1), _oracle_commit(True, 2),
            _oracle_commit(True, 3)]
    f = _assert_cpp_matches_oracle(s, cmds)[0]
    assert (f.value(0x1081), f.curr_value(0x1081)) == (0x0F, 0x0F)
    assert f.provenance(0x1081) == f.curr_provenance(0x1081) == Provenance.WRITTEN


def test_last_access_provenance_wins():
    """The register map colours a value by its LAST access: a write AFTER a read reads
    WRITTEN (green), a read AFTER a write reads READ (purple), with the value from that
    last access. Covers a dual-ranked _NEXT register and a single-ranked one."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    for addr in (0x1081, 0x200B):     # dual-ranked _NEXT, then single-ranked
        rd = {"has_read_data": True, "read_data_crc_valid": True, "has_address": True,
              "device_mask": 0b1, "address": addr, "read_data": bytes([0x0A])}
        wr = {"command": "WriteA32", "crc_valid": True, "has_address": True,
              "device_mask": 0b1, "address": addr, "data": bytes([0x0F])}
        f = s._build_register_files([dict(rd), dict(wr)], None)          # read → write
        assert f[0].value(addr) == 0x0F and f[0].provenance(addr) == Provenance.WRITTEN, \
            f"write after read @0x{addr:04X}: {f[0].value(addr):#x}/{f[0].provenance(addr)}"
        f = s._build_register_files([dict(wr), dict(rd)], None)          # write → read
        assert f[0].value(addr) == 0x0A and f[0].provenance(addr) == Provenance.READ, \
            f"read after write @0x{addr:04X}: {f[0].value(addr):#x}/{f[0].provenance(addr)}"


def test_commit_takes_effect_at_ssp_not_command():
    """Selecting a commit COMMAND places the cursor at the command (so the grid /
    register map show the PRE-commit state there); the separate 'Commit Point' row
    sits at the SSP where the commit actually takes effect."""
    from swi3s_studio.session import Session
    s = Session.from_demo(64, cold_start=True)
    commit = next(c for c in s.commands
                  if c.get("is_commit") and c.get("commit_confirmed") and c.get("has_sync_point"))
    # Selecting the commit COMMAND anchors the cursor at ITS row's Row Sync Point (the
    # command's row start = pre-commit state), NOT at the SSP. The RSP is the rising edge
    # opening the command's Column 0 (spec: a command phase begins at a Row Sync Point).
    cmd_cur = s.command_cursor_sample(commit)
    assert cmd_cur == s.sample_at_bus_row(int(commit["bus_row"]))
    assert s.bus_row_for_sample(cmd_cur) == int(commit["bus_row"])
    # The RSP the cursor lands on is STRICTLY BEFORE the command's Column-0 closing edge
    # (start_sample). The check above (cmd_cur == sample_at_bus_row) cannot see a move to
    # the closing edge, since both sides move together.
    assert cmd_cur < int(commit["start_sample"]), (
        f"command cursor {cmd_cur} must precede the Column-0 closing edge "
        f"{int(commit['start_sample'])} by one UI (the RSP), not sit on it")
    cps = s.commit_point_rows()
    assert cps, "demo has a confirmed sync-point commit"
    cp = cps[0]
    # The Commit Point row is at the SSP (the effective sample), at/after the command, and
    # its cursor is that SSP's Row Sync Point (the Commit Synchronization Point).
    assert s.command_cursor_sample(cp) == int(cp["start_sample"])
    assert int(cp["start_sample"]) == s._effective_commit_sample(commit)
    assert cmd_cur <= int(cp["start_sample"])


def test_commit_point_uses_core_effective_row():
    """The commit point (where a confirmed sync-point commit takes effect) is sourced
    from the decode core's authoritative `effective_row` — the SSP the streaming decode
    actually committed at — not a Python re-estimate."""
    from swi3s_studio.session import Session
    s = Session.from_demo(64, cold_start=True)
    commit = next(c for c in s.commands
                  if c.get("is_commit") and c.get("commit_confirmed") and c.get("has_sync_point"))
    eff_row = int(commit["effective_row"])
    assert eff_row >= 0, "core must record the SSP row the sync-commit fired at"
    assert eff_row >= int(commit["bus_row"]), "the SSP is at/after the commit command"
    eff = s._effective_commit_sample(commit)
    assert eff == s.sample_at_bus_row(eff_row), "marker must be the core's effective row, not an estimate"
    assert s.bus_row_for_sample(eff) == eff_row


def test_commit_and_command_cursor_land_on_rsp():
    """Spec: the Commit Synchronization Point is coincident with a Row Sync Point, and a
    command phase begins at a Row Sync Point. So a commit point / command cursor must land
    ON the RSP rising edge (where the CDS / commit markers sit), not the Column-0 closing
    (falling) edge one UI later. The RSP still maps back to the row it opens (side='right')."""
    from swi3s_studio.session import Session
    s = Session.from_demo(64, cold_start=True)
    spu = int(max(1, s.sample_rate_hz / s.ui_rate_hz))
    commit = next(c for c in s.commands
                  if c.get("is_commit") and c.get("commit_confirmed") and c.get("has_sync_point"))
    eff = s._effective_commit_sample(commit)
    mk = set(int(m) for m in s.commit_column_samples(eff - 5 * spu, eff + 5 * spu))
    assert eff in mk, (eff, sorted(mk))                     # commit point == its RSP marker
    w = next(c for c in s.commands if c.get("command") == "WriteA32")
    cur = s.command_cursor_sample(w)
    cds = set(int(m) for m in s.cds_column_samples(cur - 2 * spu, cur + 2 * spu))
    assert cur in cds                                       # command cursor sits on a CDS RSP edge
    assert cur < int(w["start_sample"])                     # one UI before the Column-0 close
    assert s.bus_row_for_sample(cur) == int(w["bus_row"])   # ...and still maps to its own row


def test_segment_selection_is_rsp_aligned():
    """A width-changing sync-point commit takes effect at its SSP row's Row Sync Point (the
    rising edge opening Column 0), one UI before the segment's closing-edge start_sample.
    The bus grid forces the column count from row_clock.segment_of, so that selection must
    treat the RSP as already IN the new segment — else the grid draws the OLD width for one
    UI after the commit (register map updated at the RSP, grid lagging). The single-segment
    demo does not exercise the force path, so the test sets a synthetic two-width geometry."""
    import numpy as np

    from swi3s_studio.session import Session
    s = Session.from_demo(16)
    ce = np.asarray(s.capture.clock_edges)
    assert ce.size > 120
    # Synthetic two-width geometry (2 col then 16 col); segment B opens at Column-0 UI 100.
    s.segments = [
        {"start_ui": 10, "start_sample": int(ce[10]), "row_base": 0, "column_count": 2},
        {"start_ui": 100, "start_sample": int(ce[100]), "row_base": 45, "column_count": 16},
    ]
    rsp_b = int(ce[99])            # seg B's first-row RSP: opening edge, one UI before start_sample
    assert rsp_b < int(ce[100])
    # At the RSP the cursor is already in seg B (where the width-changing commit takes effect).
    assert s.column_count_at(rsp_b) == 16
    assert s.segment_index_for_sample(rsp_b) == 1
    assert s.column_count_at(rsp_b) == 16
    # One UI earlier it's still seg A (the old width).
    assert s.row_clock.segment_of(int(ce[98])).columns == 2
    assert s.column_count_at(int(ce[98])) == 2


def test_sample_at_bus_row_roundtrips():
    """sample_at_bus_row inverts bus_row_for_sample: row -> its Column-0 sample -> row."""
    from swi3s_studio.session import Session
    s = Session.from_demo(16)
    edges = s.capture.clock_edges
    for smp in (int(edges[len(edges) // 4]), int(edges[len(edges) // 2]), int(edges[-2])):
        r = s.bus_row_for_sample(smp)
        assert s.bus_row_for_sample(s.sample_at_bus_row(r)) == r, r


def test_windowed_bit_samples_match_full_decode():
    """Windowed bit-sample decode is the on-demand path behind the Raw Capture overlay:
    it reconstructs each visible window from transport checkpoints instead of collecting
    the whole capture. It must be bit-exact — for any UI window, bit_samples_window must
    return exactly the bits the authoritative full decode (collect_bit_samples) produced
    in that window. The full decode is the oracle."""
    import numpy as np
    import swi3score

    from swi3s_studio.session import Session
    s = Session.from_demo(64, cold_start=True)
    ce = np.asarray(s.capture.clock_edges, dtype=np.int64)

    # Oracle: a full-capture collect through the same core.
    src = s.capture.sample_source()
    st = swi3score.DecoderSettings(starts_at_cold_start=True)
    st.collect_bit_samples = True
    d = swi3score.Decoder(src, st)
    d.run()
    full = d.bit_samples()
    fs = np.asarray(full["sample"], dtype=np.int64)
    assert fs.size, "demo should produce data-bit sample points"

    def key_set(b, lo_s, hi_s):
        smp = np.asarray(b["sample"], dtype=np.int64)
        m = (smp >= lo_s) & (smp <= hi_s)
        dev = np.asarray(b["device"], dtype=np.int64)[m]
        dp = np.asarray(b["dp"], dtype=np.int64)[m]
        ch = np.asarray(b["channel"], dtype=np.int64)[m]
        iss = np.asarray(b["is_start"], dtype=np.int64)[m]
        return set(zip(smp[m].tolist(), dev.tolist(), dp.tolist(), ch.tolist(), iss.tolist()))

    n = int(ce.size)
    # Windows INSIDE the audio region (so the comparison exercises real bits, not just
    # empty==empty), including one crossing the region's midpoint.
    blo = int(np.searchsorted(ce, int(fs.min())))
    bhi = int(np.searchsorted(ce, int(fs.max())))
    span = max(1, (bhi - blo) // 4)
    matched = 0
    for lo_ui, hi_ui in ((blo, blo + span),
                         (blo + span, blo + 2 * span),
                         (blo + span, bhi - span)):
        wb = s.decoder.bit_samples_window(int(lo_ui), int(hi_ui))
        lo_s, hi_s = int(ce[lo_ui]), int(ce[hi_ui])
        win = key_set(wb, lo_s, hi_s)
        oracle = key_set(full, lo_s, hi_s)
        assert win == oracle, (lo_ui, hi_ui, len(win), len(oracle))
        matched += len(oracle)
    assert matched > 0, "windows should have covered real bit samples"

    # And the Session's overlay provider (sample-space) returns sorted marks for a
    # narrow window inside the audio region (a wide window trips the density cap and is
    # intentionally empty).
    mid_s = int(fs[fs.size // 2])
    mid_ui = int(np.searchsorted(ce, mid_s))
    marks = s.port_bit_marks(int(ce[mid_ui]), int(ce[min(mid_ui + 200, n - 1)]))
    assert marks["sample"].size > 0
    assert list(marks["sample"]) == sorted(marks["sample"])


def test_override_does_not_promote_other_staged_registers():
    """A what-if register override forces ONLY its own register (both ranks); it must
    NOT commit (_NEXT->_CURR) every other staged register."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    cmds = [   # two dual-ranked DP writes, no commit -> staged in _NEXT, _CURR at reset
        {"command": "WriteA32", "crc_valid": True, "has_address": True,
         "address": 0x2080, "data": bytes([0x01]), "device_mask": 0b1},
        {"command": "WriteA32", "crc_valid": True, "has_address": True,
         "address": 0x2083, "data": bytes([0x0F]), "device_mask": 0b1},
    ]
    base = s._build_register_files(cmds, None)[0]
    assert base.value(0x2080) == 1 and base.curr_value(0x2080) == 0      # staged, uncommitted
    assert base.value(0x2083) == 0x0F and base.curr_value(0x2083) == 0
    s.set_register_override(0, 0, 0x2080, 0x02)                          # override ONE register's NEXT
    f = s._build_register_files(cmds, 0)[0]
    assert f.value(0x2080) == 2 and f.provenance(0x2080) == Provenance.UI   # NEXT forced
    assert f.curr_value(0x2080) == 0                     # NEXT edit does NOT promote to CURR
    assert f.value(0x2083) == 0x0F and f.curr_value(0x2083) == 0, \
        "override must not promote OTHER staged registers to _CURR"


def test_a_register_array_expands_to_one_register_per_index():
    """The spec's tables collapse a run of addresses into one row — the "Peripheral Register
    Map for Data Port (DPn_*)" table's "0x20-0x2F  EC_TestFailCh<c>" is sixteen whole-byte
    per-channel counters, one per address. The loader expands such a row to one register
    per address."""
    rm = RegisterMap.default()
    for ch in (0, 3, 15):
        r = rm.resolve(0x2020 + ch)
        assert r and r.dp_index == 0 and r.register.name == f"EC_TestFailCh{ch}"
        # A whole-byte saturating counter, not a bit field.
        assert [(f.hi, f.lo) for f in r.register.fields] == [(7, 0)]
    assert "EC_TestFailCh3=7" in rm.field_summary(0x2023, 7)


def test_a_bit_array_numbers_its_members_ascending_from_the_lowest_address():
    """IntStat_SDCA spreads 64 interrupt bits over 0x40-0x47 and IntStat_ImpDef 32 over
    0x4C-0x4F, ascending: the lowest-numbered member is at the LOWEST address and at bit 0
    (the "Peripheral Register Map for System and Link Control (SLC_*)" table's own column
    layout)."""
    rm = RegisterMap.default()
    assert "IntStat_SDCA00=1" in rm.field_summary(0x1040, 0x01)
    assert "IntStat_SDCA07=1" in rm.field_summary(0x1040, 0x80)
    assert "IntStat_SDCA63=1" in rm.field_summary(0x1047, 0x80)
    assert "IntStat_ImpDef08=1" in rm.field_summary(0x104D, 0x01)
    assert "IntStat_ImpDef31=1" in rm.field_summary(0x104F, 0x80)
    # The enable arrays mirror the status ones.
    assert "IntEn_SDCA56=1" in rm.field_summary(0x1057, 0x01)
    assert "IntEn_ImpDef24=1" in rm.field_summary(0x105F, 0x01)


def test_the_dp_interrupt_cascade_corrects_a_spec_typo():
    """Table 169 prints `IntCascade_DP11` at 0x2A bit 1 — a duplicate of the label at 0x29
    bit 3. Every other bit of both bytes ascends unbroken, so bit 1 of 0x2A is DP17, and
    the generated names say so rather than reproducing the defect."""
    rm = RegisterMap.default()
    assert "IntCascade_DP17=1" in rm.field_summary(0x102A, 0x02)
    assert "IntCascade_DP11=1" in rm.field_summary(0x1029, 0x08)   # the correct DP11
    assert "IntCascade_DP31=1" in rm.field_summary(0x102B, 0x80)


def test_filler_ranges_resolve_without_flooding_the_register_list():
    """Reserved / ImpDef runs have nothing to index, so they stay the ONE row the spec
    table shows (the register view lists them once, not forty-eight times) while every
    address inside still resolves — a write into Reserved space is then identifiable as
    Reserved instead of unknown."""
    rm = RegisterMap.default()
    for addr in (0x2040, 0x2055, 0x206F):                  # DP 0x40-0x6F, 48 Reserved bytes
        r = rm.resolve(addr)
        assert r and r.register.name == "Reserved"
    reserved = [s for s in rm.blocks["DP"] if s.name == "Reserved" and s.offset == 0x40]
    assert len(reserved) == 1 and reserved[0].span == 48
    # DP 0x70-0x7F is vendor space.
    assert rm.resolve(0x2070).register.name == "ImpDef"
    # A dual-ranked filler range aliases its _CURR across the WHOLE span, not just its
    # first byte: DP 0xB0-0xBF ImpDef_NEXT aliases to 0xF0-0xFF.
    curr = rm.resolve(0x2000 + 0xFF)
    assert curr and curr.register.name == "ImpDef" and curr.rank == "CURR"


# ---- CDS and PHY Control registers are dual-ranked ----------------------------------
#
# Like SLC, the CDS block (0x1100) and the PHY1/2/3 Control blocks (0x100/0x200/0x300) hold
# _NEXT registers at offsets 0x80..0xBF and their _CURR aliases at 0xC0..0xFF, and are fixed
# Commit Group 0 members (Section 9.1.10.4.1).

def _cur_next(rows, dev, addr):
    by = {(d, a): (cur, has_cur, nxt) for d, a, cur, has_cur, _cs, nxt, _hn, _ns in rows}
    return by.get((dev, addr))


@pytest.mark.parametrize("addr", [0x1187, 0x1184, 0x0181, 0x0281, 0x0388])
def test_a_cds_or_phy_next_write_waits_for_a_commit(addr):
    import swi3score
    write = {"is_write": True, "device_mask": 0b1, "address": addr, "data": bytes([0x5A])}
    commit = {"is_commit": True, "commit_confirmed": True, "group_mask": 0b1, "device_mask": 0b1}
    cur, has_cur, nxt = _cur_next(swi3score.registers_from_commands([write]), 0, addr)
    assert nxt == 0x5A and not (has_cur and cur == 0x5A)          # staged in _NEXT only
    cur, has_cur, _ = _cur_next(swi3score.registers_from_commands([write, commit]), 0, addr)
    assert has_cur and cur == 0x5A                                  # promoted by Commit Group 0


def test_a_cds_curr_alias_write_changes_nothing():
    """A CDS register's _CURR alias is read-only (Dual-CURR-RO, data/registers.json): a
    WriteA32 to it leaves both ranks as they were, in the C++ model and the Python replay."""
    import swi3score

    from swi3s_studio.model.registers import DeviceRegisterFile, RegisterMap
    write = {"is_write": True, "device_mask": 0b1, "address": 0x11C6, "data": bytes([0x3C])}
    row = _cur_next(swi3score.registers_from_commands([write]), 0, 0x1186)
    assert row is None or (not (row[1] and row[0] == 0x3C) and row[2] != 0x3C), row
    rm = RegisterMap.default()
    assert rm.resolve(0x11C6).register.access == "Dual-CURR-RO"
    assert rm.read_only(0x11C6) and not rm.read_only(0x1186)
    assert not rm.read_only(0x01C1) and not rm.read_only(0xFFFFFF)
    # The window is the data's: every CDS alias at or above CDS_CURR_BASE is Dual-CURR-RO.
    from swi3s_studio.model.registers import CDS_BASE, CDS_BLOCK_SIZE, CDS_CURR_BASE
    for addr in range(CDS_BASE, CDS_BASE + CDS_BLOCK_SIZE):
        res = rm.resolve(addr)
        if res is not None and res.rank == "CURR":
            assert rm.read_only(addr) and addr >= CDS_CURR_BASE, hex(addr)
    dev = DeviceRegisterFile(rm, 0)
    dev.apply_write(0x11C6, bytes([0x3C]))
    assert dev.curr_value(0x1186) != 0x3C and dev.value(0x1186) != 0x3C


def test_a_phy_curr_alias_write_is_immediate_and_mirrors_next():
    """A PHY Control register's _CURR alias is writable (RW): the write sets both ranks with no
    Commit, in the C++ model and the Python replay."""
    import swi3score

    from swi3s_studio.model.registers import DeviceRegisterFile, RegisterMap
    write = {"is_write": True, "device_mask": 0b1, "address": 0x01C1, "data": bytes([0x3C])}
    cur, has_cur, nxt = _cur_next(swi3score.registers_from_commands([write]), 0, 0x0181)
    assert has_cur and cur == 0x3C and nxt == 0x3C
    dev = DeviceRegisterFile(RegisterMap.default(), 0)
    dev.apply_write(0x01C1, bytes([0x3C]))
    assert dev.curr_value(0x0181) == 0x3C and dev.value(0x0181) == 0x3C


def _block_addresses():
    """Every address of the SLC, CDS and PHY Control blocks and of the first and last data
    port blocks."""
    from swi3s_studio.model.registers import DP_BASE, DP_STRIDE
    spans = [(0x0100, 0x0400), (0x1000, 0x1200), (DP_BASE, DP_BASE + DP_STRIDE),
             (DP_BASE + 31 * DP_STRIDE, DP_BASE + 32 * DP_STRIDE)]
    return [a for lo, hi in spans for a in range(lo, hi)]


def test_read_only_and_rw1c_tables_match_spec():
    """CRegisterModel::IsReadOnly / Rw1cMask match RegisterMap.read_only / rw1c_mask, read
    from data/registers.json, at every address of the modelled blocks."""
    import swi3score
    rm = RegisterMap.default()
    n_ro = n_rw1c = 0
    for a in _block_addresses():
        assert swi3score.register_read_only(a) == rm.read_only(a), f"read-only 0x{a:04X}"
        assert swi3score.register_rw1c_mask(a) == rm.rw1c_mask(a), f"RW1C mask 0x{a:04X}"
        n_ro += rm.read_only(a)
        n_rw1c += bool(rm.rw1c_mask(a))
    assert n_ro and n_rw1c
    assert rm.read_only(0x2005) and rm.read_only(0x11C6) and not rm.read_only(0x200B)
    assert rm.rw1c_mask(0x2000) == 0xDF and rm.rw1c_mask(0x1021) == 0x03


def _wr(addr, data):
    return {"command": "WriteA32", "crc_valid": True, "has_address": True, "is_write": True,
            "device_mask": 0b1, "address": addr, "data": bytes(data)}


def _rd(addr, data):
    return {"has_read_data": True, "read_data_crc_valid": True, "has_address": True,
            "is_read": True, "device_mask": 0b1, "address": addr, "read_data": bytes(data),
            "data": bytes(data)}


def test_read_only_and_rw1c_writes_agree_across_engines():
    """A write to a read-only byte changes nothing and an RW1C bit written 1 clears, in the
    C++ model (registers_from_commands) and the Python replay (apply_commands) alike."""
    from swi3s_studio.session import Session
    s = Session.from_demo(8)
    rm = s.register_map
    cmds = [
        _rd(0x2000, [0x1F]), _wr(0x2000, [0x05]),            # DP0 IntStat: 0x1F -> 0x1A
        _rd(0x1021, [0x03]), _wr(0x1021, [0x01]),            # SLC DevStat: 0x03 -> 0x02
        _rd(0x2005, [0x02]), _wr(0x2005, [0x03]),            # PortStatus (RO) keeps its read
        _wr(0x1000, [0x55]),                                 # ID0 (RO): no effect
        _wr(0x2004, [0x01, 0x03, 0xFF, 0xFF]),               # DevStat, PortStatus, ReadyCh_L/H
    ]
    cpp = s._build_register_files(cmds, None)[0]
    py = apply_commands(rm, cmds)[0]
    want = {0x2000: (0x1A, Provenance.WRITTEN), 0x1021: (0x02, Provenance.WRITTEN),
            0x2005: (0x02, Provenance.READ), 0x2004: (0x00, Provenance.WRITTEN),
            0x1000: (rm.resolve(0x1000).register.reset_byte(), Provenance.DEFAULT),
            0x2006: (rm.resolve(0x2006).register.reset_byte(), Provenance.DEFAULT),
            0x2007: (rm.resolve(0x2007).register.reset_byte(), Provenance.DEFAULT)}
    for a, (value, prov) in want.items():
        for name, f in (("C++", cpp), ("Python", py)):
            assert (f.value(a), f.provenance(a)) == (value, prov), (
                f"{name} 0x{a:04X}: {f.value(a):#x}/{f.provenance(a)}")
    dev = DeviceRegisterFile(rm, 0)
    assert dev.apply_write(0x2004, bytes([0x01, 0x03, 0xFF, 0xFF])) == [0x2005, 0x2006, 0x2007]
    assert dev.apply_write(0x11C6, bytes([0x3C])) == [0x11C6]
    assert dev.apply_write(0x200B, bytes([0x00])) == []


def test_a_read_of_a_curr_alias_updates_curr_only_and_a_next_read_leaves_curr_alone():
    """SLC NumColumns: _NEXT 0x1081, _CURR 0x10C1."""
    dev = DeviceRegisterFile(RegisterMap.default(), 0)
    dev.apply_read(0x10C1, bytes([0x40]))
    assert dev.curr_value(0x1081) == 0x40
    assert dev.curr_provenance(0x1081) == Provenance.READ
    assert dev.value(0x1081) != 0x40 and dev.provenance(0x1081) == Provenance.DEFAULT
    dev.apply_read(0x1081, bytes([0x21]))
    assert dev.value(0x1081) == 0x21 and dev.curr_value(0x1081) == 0x40


def test_a_data_port_with_no_commit_group_write_is_in_commit_group_zero():
    """DP1 BitWidth_HorizontalStart: _NEXT 0x2180, _CURR 0x21C0. CommitGroupMemb resets to
    CG0; a write of CG1 moves the port out of it."""
    rm = RegisterMap.default()
    dev = DeviceRegisterFile(rm, 0)
    dev.apply_write(0x2180, bytes([7]))
    dev.commit(0b0010)
    assert dev.curr_value(0x2180) == 0
    dev.commit(0b0001)
    assert dev.curr_value(0x2180) == 7
    moved = DeviceRegisterFile(rm, 0)
    moved.apply_write(0x210A, bytes([0b0010]))
    moved.apply_write(0x2180, bytes([7]))
    moved.commit(0b0001)
    assert moved.curr_value(0x2180) == 0
    moved.commit(0b0010)
    assert moved.curr_value(0x2180) == 7


def _oracle_write(address, data, sample, mask=1):
    return {"command": "WriteA32", "crc_valid": True, "has_address": True,
            "address": address, "data": data, "device_mask": mask, "start_sample": sample}


def _oracle_commit(confirmed, sample, mask=1, groups=1):
    return {"command": "SSCR", "is_commit": True, "commit_confirmed": confirmed,
            "group_mask": groups, "device_mask": mask, "start_sample": sample}


def _oracle_read(address, data, sample, crc_ok, mask=1):
    return {"command": "ReadA32", "has_read_data": True, "read_data_crc_valid": crc_ok,
            "has_address": True, "address": address, "read_data": data,
            "device_mask": mask, "start_sample": sample}


def test_the_replay_promotes_next_to_curr_only_on_a_confirmed_commit():
    rm = RegisterMap.default()
    nxt = 0x1081                                           # NumColumns_NEXT, reset 0
    reset = DeviceRegisterFile(rm, 0).curr_value(nxt)
    staged = [_oracle_write(nxt, b"\x05", 10)]
    cancelled = apply_commands(rm, staged + [_oracle_commit(False, 20)])[0]
    assert cancelled.value(nxt) == 5 and cancelled.curr_value(nxt) == reset
    confirmed = apply_commands(rm, staged + [_oracle_commit(True, 20)])[0]
    assert confirmed.curr_value(nxt) == 5


def test_the_replay_ignores_a_read_whose_data_failed_its_crc():
    rm = RegisterMap.default()
    addr = 0x1081
    bad = apply_commands(rm, [_oracle_read(addr, b"\x07", 10, crc_ok=False)])
    assert not bad
    good = apply_commands(rm, [_oracle_read(addr, b"\x07", 10, crc_ok=True)])[0]
    assert good.value(addr) == 7 and good.provenance(addr) == Provenance.READ


def test_the_replay_as_of_a_sample_includes_a_command_starting_exactly_there():
    rm = RegisterMap.default()
    addr = 0x1081
    cmds = [_oracle_write(addr, b"\x01", 100), _oracle_write(addr, b"\x02", 200),
            _oracle_write(addr, b"\x03", 201)]
    assert apply_commands(rm, cmds, up_to_sample=199)[0].value(addr) == 1
    assert apply_commands(rm, cmds, up_to_sample=200)[0].value(addr) == 2
    assert apply_commands(rm, cmds, up_to_sample=201)[0].value(addr) == 3


def test_a_one_address_range_is_a_one_address_span():
    from swi3s_studio.model.registers import _parse_offset_span
    assert _parse_offset_span("0x10-0x10") == (0x10, 1)
    assert _parse_offset_span("0x20-0x2F") == (0x20, 16)
    assert _parse_offset_span("0x20-0x1F") == (None, 0)


def test_an_enum_keeps_single_values_in_hex_or_b_tokens_and_drops_ranges():
    from swi3s_studio.model.registers import _parse_enum
    assert _parse_enum("b1000=Idle, 0x02-0x0F=Rsvd, 0x0=Zero, 0x3=") == {8: "Idle", 0: "Zero"}


def test_a_negative_address_is_labelled_by_its_32_bit_region():
    from swi3s_studio.model.registers import region_name
    assert region_name(-1) == region_name(0xFFFFFFFF) == "SDCA (Remote)"


def test_a_register_reset_byte_keeps_its_low_eight_bits():
    from swi3s_studio.model.registers import RegisterSpec
    spec = RegisterSpec(name="R", offset=0, abs_address=0, reset=0x1A5, access="RW",
                        dual_ranked=False, curr_offset=None, fields=[])
    assert spec.reset_byte() == 0xA5


def test_a_bit_range_must_be_high_bit_first_within_a_byte():
    from swi3s_studio.model.registers import _parse_bits
    assert _parse_bits("[7:5]") == (7, 5) and _parse_bits("[3]") == (3, 3)
    for bad in ("[3:7]", "[8:0]", "[9]"):
        with pytest.raises(ValueError):
            _parse_bits(bad)
