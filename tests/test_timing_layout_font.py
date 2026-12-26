"""The default font the Timing diagrams' layout records were measured with
(`timing_layout_platforms.FONT`) is the running one, so `test_timing_family_layout.py` reads
the layout its records hold; when it is not, that file's record-comparing tests are skipped
and the test here fails once, naming both families. A run on another CPU architecture than a
record's (`MACHINE`) skips those tests too, naming both, and fails nothing."""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import timing_layout_font as tlf
import timing_layout_platforms as tlp

pytestmark = [pytest.mark.gui]


def test_the_running_default_font_is_the_one_the_layout_records_were_measured_with():
    assert tlp.font_mismatch(tlf.running_family()) is None


def test_every_platform_names_the_font_its_records_were_measured_with(monkeypatch):
    """Each platform with layout records names its default font family, and a run whose
    default font is another family is told which font each is, the package to install on
    Linux among them."""
    assert set(tlp.FONT) == set(tlp.CROSSING) == set(tlp.PLACEMENTS) == set(tlp.CLIPPED)
    monkeypatch.setattr(sys, "platform", "linux")
    assert tlp.font_mismatch("Noto Sans") is None
    message = tlp.font_mismatch("DejaVu Sans")
    assert "'Noto Sans'" in message and "'DejaVu Sans'" in message
    assert "fonts-noto-core" in message


def test_a_record_holds_only_on_its_own_architecture(monkeypatch):
    """Each platform names the CPU architecture its records were measured on; a run on
    another is told both, and the font is judged first."""
    assert set(tlp.MACHINE) == set(tlp.CROSSING)
    assert all(m.startswith(f"{p}-") for p, m in tlp.MACHINE.items())
    monkeypatch.setattr(sys, "platform", "linux")
    assert tlp.record_mismatch("Noto Sans", tlp.MACHINE["linux"].split("-", 1)[1]) is None
    message = tlp.record_mismatch("Noto Sans", "x86_64")
    assert f"'{tlp.MACHINE['linux']}'" in message and "'linux-x86_64'" in message
    assert "fonts-noto-core" in tlp.record_mismatch("DejaVu Sans", "x86_64")
