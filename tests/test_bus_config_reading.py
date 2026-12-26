"""BusConfig reading: what a short or blank config-CSV cell takes, what is reported (including
rows missing from the file and values past a register's width, in a CSV and in a saved config),
the RowRate range and the per-source lists of a saved config."""
import csv
import io
import json
import typing

import pytest
import swi3score
from config_text import text_of

from swi3s_studio import import_notes
from swi3s_studio.model.bus_config import (
    CDS_NUM_SOURCES,
    ROW_RATE_MAX_KHZ,
    ROW_RATE_MIN_KHZ,
    BusConfig,
    DataPortConfig,
    Device,
    Manager,
    demo_config,
)


def _read(rows):
    """BusConfig and the warning messages from CSV `rows` (lists of cells)."""
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    with import_notes.collect() as notes:
        cfg = BusConfig.from_csv_text(buf.getvalue(), "t.csv")
    return cfg, [n.message for n in notes]


def _rows():
    return [r for r in csv.reader(io.StringIO(demo_config().to_csv()))]


def _row(rows, key):
    return next(r for r in rows if r[0] == key)


def test_an_absent_skipping_denominator_reads_as_the_register_reset():
    """The C++ core and the Visualizer's Interface both take 1 for a file with no
    SkippingDenominator_REG row; the 16 seeding a new document applies only outside a file."""
    from swi3s_studio.swviz.models.interface import Interface
    rows = [r for r in _rows() if r[0] != "SkippingDenominator_REG"]
    cfg, notes = _read(rows)
    assert cfg.skipping_denominator == Interface().SkippingDenominator_REG == 1
    assert notes == ["1 row is missing and takes its default: SkippingDenominator_REG."]
    assert BusConfig().skipping_denominator == 16


def test_a_non_finite_row_rate_is_reported_and_not_kept():
    for text in ("nan", "inf", "-inf"):
        rows = _rows()
        _row(rows, "RowRate")[1] = text
        cfg, notes = _read(rows)
        assert cfg.row_rate_khz == 0.0
        assert notes == [f"RowRate: 1 cell is not a valid value: '{text}' read as 0.0."]


def test_display_fields_letters_other_than_scb_are_reported():
    rows = _rows()
    _row(rows, "DisplayFields")[1] = "sx"
    cfg, notes = _read(rows)
    assert cfg.dataports[0].display_fields == 1
    assert notes == ["DisplayFields: 1 cell is not a valid value: DP0 'sx' read as 's'."]
    _row(rows, "DisplayFields")[1] = "xyz"
    cfg, notes = _read(rows)
    assert cfg.dataports[0].display_fields == 0
    assert notes == ["DisplayFields: 1 cell is not a valid value: DP0 'xyz' read as no fields."]


def test_a_saved_config_with_a_wrong_length_source_list_is_padded_and_reported():
    d = demo_config().to_dict()
    d["cds_tail"] = [2, 1]
    d["cds_drive_type"] = [1] * (CDS_NUM_SOURCES + 2)
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, "ws.swi3s")
    assert cfg.cds_tail == [2, 1] + [0] * (CDS_NUM_SOURCES - 2)
    assert cfg.cds_drive_type == [1] * CDS_NUM_SOURCES
    assert {n.source for n in notes} == {"ws.swi3s"}
    assert [n.message.split(" has ")[0] for n in notes] == ["cds_tail", "cds_drive_type"]
    assert len(BusConfig.from_csv_text(cfg.to_csv()).cds_tail) == CDS_NUM_SOURCES


def test_a_saved_config_with_unknown_keys_or_extra_data_ports_reports_them():
    d = demo_config().to_dict()
    d["future_setting"] = 1
    d["dataports"][0]["future_field"] = 2
    d["dataports"] += [dict(d["dataports"][0]) for _ in range(2)]
    with import_notes.collect() as notes:
        BusConfig.from_dict(d, "ws.swi3s")
    msgs = [n.message for n in notes]
    assert len(msgs) == 2
    assert "ignored: future_setting, data port future_field" in msgs[0]
    assert "14 data ports saved; the 2 past the 12th are not read" in msgs[1]


def test_a_whole_length_source_list_and_a_scalar_read_without_warnings():
    d = demo_config().to_dict()
    d["cds_tail"] = 2
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d)
    assert notes == [] and cfg.cds_tail == [2] * CDS_NUM_SOURCES


def _rows_of(cfg):
    return list(csv.reader(io.StringIO(cfg.to_csv())))


def test_from_decoder_config_returns_the_config_and_the_enabled_count():
    hints = typing.get_type_hints(BusConfig.from_decoder_config)
    assert hints["return"] == typing.Tuple[BusConfig, int]
    cfg, n = BusConfig.from_decoder_config({"dataports": [{"enabled": True}] * 14})
    assert isinstance(cfg, BusConfig) and n == 14


def test_a_short_source_list_is_padded_with_the_fields_own_default():
    """cds_drive_type defaults to Normal (1), not 0: the padding is the default."""
    d = demo_config().to_dict()
    d["cds_drive_type"] = [0, 0]
    d["cds_end_drive_early"] = [1]
    with import_notes.collect():
        cfg = BusConfig.from_dict(d)
    assert cfg.cds_drive_type == [0, 0] + [1] * (CDS_NUM_SOURCES - 2)
    assert cfg.cds_end_drive_early == [1] + [0] * (CDS_NUM_SOURCES - 1)


_RANGED = (("NumColumns_REG", "num_columns", 1, 31), ("S0Width", "s0_width", 1, 8),
           ("S1TailWidth_REG", "s1_tail_width", 0, 2),
           ("SkippingDenominator_REG", "skipping_denominator", 1, 4095),
           ("RowsToDraw", "rows_to_draw", 1, 10240))


def _defaults():
    """A new config as a saved config reads it (each port's number resolved)."""
    return BusConfig.from_dict(BusConfig().to_dict())


def test_a_saved_config_with_wrong_typed_values_reads_the_rest_and_reports_them():
    """A value of the wrong kind reads as a config CSV cell of its text does, named by its
    row; a text field that is not a string, a per-source value that is not a list and a port
    that is not a mapping read as the default and are named in one note."""
    d = demo_config().to_dict()
    d["num_columns"] = "x"
    d["rows_to_draw"] = None
    d["row_rate_khz"] = float("inf")
    d["cds_drive_type"][3] = "x"
    d["cds_guard_enable"] = {}
    d["description"] = 5
    d["dataports"][0]["enabled"] = "x"
    d["dataports"][0]["horizontal_start"] = 1.5
    d["dataports"][1]["interval"] = None
    d["dataports"][2]["name"] = ["DP2"]
    d["dataports"][3] = "not a port"
    d["dataports"][4]["sample_size"] = 5.0           # a whole number, read as written
    d["dataports"][4]["guard_enable"] = 1            # 0/1, read as a flag
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, "ws.swi3s")
    defaults = BusConfig()
    assert cfg.num_columns == defaults.num_columns
    assert cfg.rows_to_draw == defaults.rows_to_draw
    assert cfg.row_rate_khz == 0.0                   # the decode measures the rate
    assert cfg.cds_drive_type == defaults.cds_drive_type
    assert cfg.cds_guard_enable == defaults.cds_guard_enable
    assert cfg.description == ""
    assert cfg.dataports[0].enabled is False and cfg.dataports[0].horizontal_start == 0
    assert cfg.dataports[1].interval == 0
    assert cfg.dataports[2].name == ""
    assert cfg.dataports[3] == _defaults().dataports[3]
    assert cfg.dataports[4].sample_size == 5 and cfg.dataports[4].guard_enable is True
    assert cfg.dataports[5] == BusConfig.from_dict(demo_config().to_dict()).dataports[5]
    assert {n.source for n in notes} == {"ws.swi3s"}
    text = " ".join(n.message for n in notes)
    for fragment in ("NumColumns_REG", "RowsToDraw", "RowRate", "CDS_DriveType_REG_PerSource",
                     "Enabled", "HorizontalStart_REG", "Interval_REG", "description 5",
                     "dataports[2].name", "dataports[3] 'not a port'",
                     "CDS_GuardEnable_REG_PerSource: 13 cells"):
        assert fragment in text, fragment


def test_a_bool_in_a_number_field_reads_as_not_a_number_and_is_reported():
    """JSON true or false is not a number: num_columns and a port's interval read their
    missing value and the row rate 0, each named by its row."""
    d = demo_config().to_dict()
    d["num_columns"] = True
    d["row_rate_khz"] = False
    d["dataports"][0]["interval"] = True
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, "ws.swi3s")
    assert cfg.num_columns == BusConfig().num_columns
    assert cfg.row_rate_khz == 0.0
    assert cfg.dataports[0].interval == 0
    text = " ".join(n.message for n in notes)
    for fragment in ("NumColumns_REG", "'true'", "RowRate", "'false'", "Interval_REG"):
        assert fragment in text, fragment


def test_a_saved_config_whose_dataports_are_not_a_list_reads_as_the_defaults():
    d = demo_config().to_dict()
    d["dataports"] = "x"
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, "ws.swi3s")
    assert cfg.dataports == _defaults().dataports and "dataports 'x'" in notes[0].message


def test_a_row_rate_of_zero_is_reported_once():
    rows = _rows()
    _row(rows, "RowRate")[1] = "0"
    cfg, notes = _read(rows)
    assert cfg.row_rate_khz == 0.0
    assert notes == ["RowRate is 0; the decode uses the row rate it measures."]


_RATE_RANGE = f"{ROW_RATE_MIN_KHZ:g}..{ROW_RATE_MAX_KHZ:g}"


def _rate_note(text):
    return (f"RowRate {text} kHz is outside {_RATE_RANGE} kHz; the decode uses the row rate it "
            "measures.")


@pytest.mark.parametrize("text, rate, note", [
    ("1", 1.0, None), ("48000", 48000.0, None),
    ("0.5", 0.0, _rate_note("0.5")), ("48001", 0.0, _rate_note("48001")),
    ("1e+300", 0.0, _rate_note("1e+300")),
    ("-1", 0.0, "RowRate: 1 cell is not a valid value: '-1' read as 0.0."),
])
def test_the_row_rate_is_held_in_range_on_the_csv_and_the_authoring_dict(text, rate, note):
    """RowRate reads as written inside 1..48000 kHz and as 0 (the decode measures the rate)
    outside it, reported once; a negative one is an invalid value. A saved rate reads as the
    CSV cell of its digits."""
    rows = _rows()
    _row(rows, "RowRate")[1] = text
    cfg, notes = _read(rows)
    assert cfg.row_rate_khz == rate
    assert notes == ([note] if note else [])
    d = demo_config().to_dict()
    d["row_rate_khz"] = json.loads(text)
    with import_notes.collect() as collected:
        assert BusConfig.from_dict(d, "ws").row_rate_khz == rate
    assert [n.message for n in collected] == notes


@pytest.mark.parametrize("word, value", [("no", False), ("No", False), ("false", False),
                                         ("0", False), ("yes", True), ("TRUE", True), ("1", True)])
def test_every_boolean_spelling_reads_without_a_warning(word, value):
    rows = _rows()
    _row(rows, "Enabled")[2] = word
    cfg, notes = _read(rows)
    assert cfg.dataports[1].enabled is value
    assert notes == []
    _row(rows, "Enabled")[2] = "maybe"
    assert _read(rows)[1] == ["Enabled: 1 cell is not a valid value: DP1 'maybe' read as false."]


def _native_notes(rows, tmp_path, name="n.csv"):
    path = tmp_path / name
    path.write_text("\n".join(",".join(r) for r in rows) + "\n", encoding="utf-8")
    return swi3score.read_config(text_of(str(path))).warnings


# The native reader reads a cell by one full-match grammar, and a cell that is not a number
# as a blank cell of its field; BusConfig reads a cell's leading number, and a bad
# SkippingDenominator cell as 0, until it reads through read_config.
_BUSCONFIG_GRAMMAR = pytest.mark.xfail(strict=True, reason="BusConfig keeps its own cell grammar")


@pytest.mark.parametrize("cell,value", [
    pytest.param("3072 kHz", 3072.0, marks=_BUSCONFIG_GRAMMAR),
    pytest.param("1_000", 1.0, marks=_BUSCONFIG_GRAMMAR),
    pytest.param("1.5e3abc", 1500.0, marks=_BUSCONFIG_GRAMMAR),
    pytest.param("1e", 1.0, marks=_BUSCONFIG_GRAMMAR),
    ("\u0663", 0.0), ("  48000 ", 48000.0)])
def test_a_row_rate_cell_reads_its_leading_number_as_the_native_loader_does(
        cell, value, tmp_path):
    rows = _rows()
    _row(rows, "RowRate")[1] = cell
    cfg, notes = _read(rows)
    assert cfg.row_rate_khz == value
    native = [n for n in _native_notes(rows, tmp_path) if n.startswith("RowRate: 1 cell")]
    if cell.strip() == "48000":
        assert notes == [] and native == []
        return
    assert len(native) == 1 and len(notes) >= 1
    quoted = native[0].split("'")[1]
    assert f"'{quoted}' read as {value}" in notes[0]
    assert float(native[0].rsplit("read as ", 1)[1].rstrip(".")) == value


def test_a_packed_cds_guard_outside_off_g0_g1_in_a_saved_config_reads_as_the_default():
    d = demo_config().to_dict()
    del d["cds_guard_enable"], d["cds_guard_polarity"]
    d["cds_guard"] = [7, -1, 3, 0, 1, 2] + [0] * (CDS_NUM_SOURCES - 6)
    with import_notes.collect() as collected:
        cfg = BusConfig.from_dict(d, "ws")
    assert cfg.cds_guard_enable[:6] == [False] * 3 + [False, True, True]
    assert cfg.cds_guard_polarity[:6] == [0] * 3 + [0, 0, 1]
    msgs = [n.message for n in collected]
    assert len(msgs) == 1
    assert msgs[0].startswith("CDS_GuardEnable_REG_PerSource: 3 cells are not a valid value")
    back = BusConfig.from_csv_text(cfg.to_csv())
    assert (back.cds_guard_enable, back.cds_guard_polarity) == (
        cfg.cds_guard_enable, cfg.cds_guard_polarity)


def test_a_cds_guard_polarity_other_than_0_or_1_in_a_saved_config_reads_as_the_default():
    d = demo_config().to_dict()
    d["cds_guard_polarity"] = [2, -1, "x", 0, 1, True] + [0] * (CDS_NUM_SOURCES - 6)
    with import_notes.collect() as collected:
        cfg = BusConfig.from_dict(d, "ws")
    assert cfg.cds_guard_polarity[:6] == [0, 0, 0, 0, 1, 1]
    msgs = [n.message for n in collected]
    assert len(msgs) == 1
    assert msgs[0].startswith("CDS_GuardPolarity_REG_PerSource: 3 cells are not a valid value")


def test_a_saved_config_with_hostile_text_gives_short_warnings():
    d = demo_config().to_dict()
    d["cds_guard_polarity"] = ["x" * 1_000_000] * CDS_NUM_SOURCES
    for i in range(3000):
        d[f"unknown_{i}_" + "k" * 1000] = 1
    d["dataports"][0]["num_wide"] = 1
    with import_notes.collect() as collected:
        BusConfig.from_dict(d, "ws")
    assert sum(len(n.message) for n in collected) < 5000
    csv_text = ("RowRate," + "9" * 100_000 + "x\nNumColumns_REG," + "z" * 100_000 + "\n"
                + "".join(f"junk{i}_" + "j" * 1000 + ",1\n" for i in range(300)))
    with import_notes.collect() as collected:
        BusConfig.from_csv_text(csv_text, "t.csv")
    assert sum(len(n.message) for n in collected) < 5000


def _csv_rows(extra, drop=()):
    rows = [r for r in _rows() if r and r[0] not in drop]
    buf = io.StringIO()
    csv.writer(buf).writerows(rows + extra)
    return buf.getvalue()


def test_a_blank_scalar_cds_drive_type_leaves_the_default():
    text = _csv_rows([["CDS_DriveType", ""]], drop=("CDS_DriveType_REG_PerSource",))
    with import_notes.collect() as notes:
        cfg = BusConfig.from_csv_text(text, "t.csv")
    assert cfg.cds_drive_type == [1] * 13
    assert any("CDS_DriveType" in n.message for n in notes)


def test_a_scalar_cds_drive_type_broadcasts_to_every_source():
    text = _csv_rows([["CDS_DriveType", "0"]], drop=("CDS_DriveType_REG_PerSource",))
    assert BusConfig.from_csv_text(text, "t.csv").cds_drive_type == [0] * 13


def test_a_config_csv_with_a_bom_reads_its_first_field(tmp_path):
    text = "NumColumns_REG,9\nCDS_BitWidth_REG,3\n"
    p = tmp_path / "bom.csv"
    p.write_text(text, encoding="utf-8-sig")
    assert BusConfig.from_csv(str(p)).num_columns == 9
    assert BusConfig.from_csv_text("\ufeff" + text).num_columns == 9


@pytest.mark.parametrize("fault", ["replace_fails", "efbig"])
def test_saving_a_bus_config_over_a_file_keeps_the_file_when_the_write_fails(
        fault, tmp_path, monkeypatch):
    """A write that fails at the file system (the replace, a full disk) raises OSError and
    leaves the file it would have replaced as it was, with no file beside it."""
    import os

    import fault_fs
    if fault == "efbig" and os.name == "nt":
        pytest.skip("file-size limits are POSIX")
    path = tmp_path / "bus.csv"
    path.write_text("old config\n", encoding="utf-8")
    cfg = demo_config()
    context = (fault_fs.size_limit(len("old config\n")) if fault == "efbig"
               else fault_fs.inject(monkeypatch, fault))
    with context, pytest.raises(OSError):
        cfg.to_csv_file(str(path))
    assert path.read_text(encoding="utf-8") == "old config\n"
    assert [p.name for p in tmp_path.iterdir()] == ["bus.csv"]
    monkeypatch.undo()
    assert cfg.to_csv_file(str(path)) == str(path)
    assert BusConfig.from_csv(str(path)).to_csv() == cfg.to_csv()


def test_a_config_csv_with_lone_cr_line_endings_reads_as_one_with_lf_endings():
    """A lone CR ends a line, as the native loader reads it."""
    text = demo_config().to_csv().replace("\r\n", "\n")
    with import_notes.collect() as notes:
        lf = BusConfig.from_csv_text(text, "t.csv")
        cr = BusConfig.from_csv_text(text.replace("\n", "\r"), "t.csv")
    assert cr.to_csv() == lf.to_csv()
    assert [n.message for n in notes] == []


@pytest.mark.parametrize("number", ["-1", "-5", "12", "40"])
def test_a_device_number_naming_no_device_disables_the_port_as_the_native_loader_does(
        number, tmp_path):
    """DeviceNumber_REG outside 0..11 without the ManagerDataport flag: -1 is not the Manager
    there. The port is disabled and the note is the native loader's."""
    rows = _rows()
    _row(rows, "DeviceNumber_REG")[1] = number
    cfg, notes = _read(rows)
    assert cfg.dataports[0].enabled is False
    native = _native_notes(rows, tmp_path)
    assert native and notes == native
    assert native[0].startswith("DeviceNumber_REG names no device on the bus (0..11) for DP0")


@pytest.mark.parametrize("cells", [None, 4])
def test_an_absent_or_short_device_number_row_reads_device_0_in_both_engines(cells, tmp_path):
    """No DeviceNumber_REG row, or one with fewer cells than ports: a port it does not cover
    is on Device 0 and stays enabled, in BusConfig and in the native loader alike."""
    rows = _rows()
    zero = [list(r) for r in rows]
    _row(zero, "DeviceNumber_REG")[1:] = ["0"] * (len(_row(zero, "DeviceNumber_REG")) - 1)
    if cells is None:
        rows.remove(_row(rows, "DeviceNumber_REG"))
    else:
        del _row(rows, "DeviceNumber_REG")[1 + cells:]
        _row(rows, "DeviceNumber_REG")[1:] = ["0"] * cells
    cfg, _notes = _read(rows)
    want, _ = _read(zero)
    flagged = [dp.device == Manager() for dp in want.dataports]
    assert [dp.device for dp in cfg.dataports] == \
        [Manager() if m else Device(0) for m in flagged] == [dp.device for dp in want.dataports]
    assert [dp.enabled for dp in cfg.dataports] == [dp.enabled for dp in want.dataports]
    assert any(dp.enabled and dp.device == Device(0) for dp in cfg.dataports)
    paths = []
    for name, content in (("got.csv", rows), ("zero.csv", zero)):
        path = tmp_path / name
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(content)
        paths.append(str(path))
    assert swi3score.registers_from_config(text_of(paths[0])) == swi3score.registers_from_config(text_of(paths[1]))
    assert not any("names no device" in n for n in swi3score.read_config(text_of(paths[0])).warnings)


def test_a_flagged_manager_port_and_a_valid_device_number_are_not_reported():
    rows = _rows()
    _row(rows, "DeviceNumber_REG")[1] = "0"
    _row(rows, "ManagerDataport")[1] = "True"
    cfg, notes = _read(rows)
    assert cfg.dataports[0].device == Manager() and cfg.dataports[0].enabled is True
    assert notes == []
    _row(rows, "ManagerDataport")[1] = "False"
    _row(rows, "DeviceNumber_REG")[1] = "11"
    cfg, notes = _read(rows)
    assert cfg.dataports[0].device == Device(11) and cfg.dataports[0].enabled is True
    assert notes == []


def test_ports_with_no_device_are_listed_and_a_port_without_channels_is_only_disabled(tmp_path):
    rows = _rows()
    for col in range(1, 7):                    # DP0..DP5 on devices 12..17
        _row(rows, "Enabled")[col] = "True"
        _row(rows, "EnableCh_REG")[col] = "1" if col < 6 else "0"
        _row(rows, "DeviceNumber_REG")[col] = str(11 + col)
    cfg, notes = _read(rows)
    assert not any(dp.enabled for dp in cfg.dataports[:6])
    assert notes == _native_notes(rows, tmp_path)
    assert "for DP0 (12), DP1 (13), DP2 (14) and 2 more; those ports are disabled" in notes[0]


def test_a_saved_config_with_a_device_number_naming_no_device_disables_the_port():
    d = demo_config().to_dict()
    d["dataports"][0]["device_number"] = 12
    d["dataports"][1]["device_number"] = -1                # an older file's Manager
    del d["dataports"][1]["manager"]
    with import_notes.collect() as notes:
        cfg = BusConfig.from_dict(d, "ws")
    assert cfg.dataports[0].enabled is False and cfg.dataports[1].device == Manager()
    assert [n.message for n in notes] == [
        "DeviceNumber_REG names no device on the bus (0..11) for DP0 (12); that port is "
        "disabled and left out of the audio, the grid and the registers."]


def test_an_unnamed_port_stays_unnamed_through_a_csv_save_and_load():
    """to_csv writes "DP<slot>" for an unnamed port; reading it back gives no name, so the
    chip reads 'DP<number>' (not '<number>·DP<slot>'). A name of "DP<number>" is no name
    either, and a real name survives. (The chip text is pinned in test_dp_names.py.)"""
    cfg = demo_config()
    cfg.dataports[3] = DataPortConfig(dp_number=17)
    cfg.dataports[4] = DataPortConfig(dp_number=9, name="DP9")
    cfg.dataports[5] = DataPortConfig(dp_number=2, name="MicL")
    back = BusConfig.from_csv_text(cfg.to_csv())
    assert [back.dataports[i].name for i in (3, 4, 5)] == ["", "", "MicL"]
    assert BusConfig.from_csv_text(back.to_csv()).to_dict() == back.to_dict()
