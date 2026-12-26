"""A v2.0 config's notes are reported once, through each reader of the file: Bus Config's
Open and the decode's read (`visualizer_csv.config_csv_text`). A clean v2.0 file gives none.
"""
import pytest

from swi3s_studio import import_notes
from swi3s_studio.ingest import visualizer_csv
from swi3s_studio.model.bus_config import BusConfig, demo_config


def _v20(**cells) -> str:
    rows = [r for r in demo_config().to_csv().splitlines() if not r.startswith("DataPortNumber,")]
    for key, value in cells.items():
        rows = [f"{key},{value}," + r.split(",", 2)[2] if r.startswith(key + ",") else r
                for r in rows]
    return "\n".join(rows) + "\n"


READERS = {"bus_config": BusConfig.from_csv, "decode": visualizer_csv.config_csv_text}
CASES = {"clean": ({}, None), "device-text": ({"DeviceNumber_REG": "abc"}, "DeviceNumber_REG"),
         "rowrate-0": ({"RowRate": "0"}, "RowRate"),
         "tail-reserved": ({"TailWidth_REG": "3"}, "TailWidth")}


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize("case", sorted(CASES))
def test_a_v20_file_reports_each_note_once(tmp_path, reader, case):
    cells, named = CASES[case]
    path = tmp_path / "v20.csv"
    text = _v20(**cells) if case != "rowrate-0" else _v20().replace("RowRate,3072.0", "RowRate,0")
    path.write_text(text, encoding="utf-8")
    assert visualizer_csv.detect_version(text) == "register_old"
    with import_notes.collect() as notes:
        READERS[reader](str(path))
    messages = [n.message for n in notes]
    if named is None:
        assert messages == []
    else:
        about = [m for m in messages if m.split(":")[0].endswith(named) or m.startswith(named)
                 or f"{named} " in m.split(";")[0]]
        assert about and len(about) == len(set(m.removeprefix("upgrading this v2.0 config: ")
                                               for m in about)), messages
    assert not [m for m in messages if "DataPortNumber" in m]
