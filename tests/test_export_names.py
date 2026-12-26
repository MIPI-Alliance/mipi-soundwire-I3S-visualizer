"""Every export names its Link's file by `save_path.export_stems`: one stem per Link, distinct
ignoring case, with room for the longest export name around it within the 255-byte name limit
of APFS, NTFS and ext4. Offscreen Qt for the export written through the window."""
import os
import random

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QFileDialog

from swi3s_studio.ui.save_path import export_stems

# The name of each export around a Link's stem, at its longest.
_EXPORTS = ["capture{}.sal", "capture{}-digital-1.bin", "capture{}.csv",
            "swi3s{}_dev11_dp14.wav", "commands{}.csv", "bus_grid{}.svg",
            "bus_grid_settings{}.csv"]

_rng = random.Random(121)
_WORDS = ["Mic", "MIC", "Amp bus", "amp_bus", "Amp-Bus", "L", "l", "Link 2", "link_2", "",
          "日本", "Ünïcødé", "a b", "a_b", "x" * 251 + "a", "x" * 251 + "b"]
_CASES = {
    "triple": ["Mic", "MIC", "Mic 2"],
    "long_pair": ["x" * 251 + "a", "x" * 251 + "b"],
    "long_triple": ["y" * 300 + "1", "y" * 300 + "2", "Y" * 300 + "3"],
    "empty_slugs": ["日本", "link1", "LINK1"],
    "counted": ["a", "a", "a_2", "A 2"],
    "equal_300": ["q"] * 300,
    **{f"pairs{i}": [_rng.choice(_WORDS) for _ in range(2)] for i in range(14)},
    **{f"mixed{i}": [_rng.choice(_WORDS) for _ in range(_rng.randint(2, 9))] for i in range(14)},
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_stems_distinct(case):
    names = _CASES[case]
    stems = export_stems(names)
    assert len({s.casefold() for s in stems}) == len(names), stems
    assert all(len(form.format(s).encode("utf-8")) <= 255 for s in stems for form in _EXPORTS)


@pytest.mark.parametrize("names", [["All Links", "Mic"], ["Mic", "all_links"],
                                   ["ALL-LINKS", "all links", "Mic"]])
def test_no_stem_is_the_merged_exports(names):
    """The stem of an export of every Link ("commands_all_links.csv") is no Link's, ignoring
    case."""
    stems = export_stems(names)
    assert "_all_links" not in {s.casefold() for s in stems}, stems
    assert len({s.casefold() for s in stems}) == len(names), stems


def test_one_link_has_no_stem():
    assert export_stems(["Mic"]) == [""] and export_stems([]) == []


@pytest.mark.parametrize("script", ["ascii", "word", "mixed", "accented", "cjk"])
@pytest.mark.parametrize("length", [120, 230, 240, 245, 255, 300])
def test_long_names_creatable(tmp_path, length, script):
    """Two Links with long names: every export's file for each can be created. The rule is the
    per-name limit; a whole-path limit depends on the folder the user picks, so on Windows the
    files are made through the long-path prefix, which lifts that limit and keeps the per-name
    one."""
    unit = {"ascii": "a", "word": "word ", "mixed": "Mic-2_", "accented": "é", "cjk": "日"}[script]
    names = [(unit * length)[:length] + "1", (unit * length)[:length] + "2"]
    folder = "\\\\?\\" + os.path.abspath(tmp_path) if os.name == "nt" else str(tmp_path)
    for stem in export_stems(names):
        for form in _EXPORTS:
            with open(os.path.join(folder, form.format(stem)), "wb"):
                pass
    assert len(os.listdir(folder)) == 2 * len(_EXPORTS)


@pytest.mark.gui
def test_exports_of_links_named_apart_by_case_do_not_share_a_file(tmp_path, monkeypatch):
    """Export Commands of Links named "Mic" and "MIC" writes two files."""
    from test_links_gui import _with_added_link
    win, _a, _b = _with_added_link()
    win.links.rename(0, "Mic")
    win.links.rename(1, "MIC")
    offered = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda _p, _t, start, *_a, **_k: (
        offered.append(os.path.basename(start)) or (str(tmp_path / offered[-1]), "")))
    for k in (0, 1):
        win.switch_link(k)
        win.export_commands()
    assert offered == ["commands_Mic.csv", "commands_MIC_2.csv"]
    assert len({p.casefold() for p in os.listdir(tmp_path)}) == 2
