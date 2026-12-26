"""Help ▸ User Guide renders the whole guide: read as Markdown the way the viewer reads it,
every `##` heading and the last paragraph appear. The rule it relies on: a bare `<word>` outside
code is read as an HTML block and swallows what follows; inside inline code it is text."""
import os
import re
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QTextDocument
from PySide6.QtWidgets import QApplication

pytestmark = pytest.mark.gui

_app = QApplication.instance() or QApplication([])
_GUIDE = Path(__file__).resolve().parent.parent / "docs" / "USER_GUIDE.md"


def _plain(markdown: str) -> str:
    doc = QTextDocument()
    doc.setMarkdown(markdown)
    return doc.toPlainText()


def test_every_section_of_the_guide_renders():
    text = _GUIDE.read_text(encoding="utf-8")
    shown = _plain(text)
    headings = [h.strip("# ").strip() for h in re.findall(r"^## .+$", text, re.M)]
    assert headings
    missing = [h for h in headings if re.sub(r"[`*]", "", h) not in shown]
    assert missing == []
    last = [p for p in text.strip().split("\n\n") if p.strip()][-1].splitlines()[-1]
    assert re.sub(r"[`*]", "", last).split()[-1] in shown


@pytest.mark.parametrize("token", ["<column>", "<N>", "<path>", "<x y>", "<dev>"])
@pytest.mark.parametrize("where", ["paragraph", "list item", "bold"])
def test_the_rule(token, where):
    wrap = {"paragraph": "{}", "list item": "- {}", "bold": "**{}**"}[where]
    after = "\n\n## After\n\nthe rest"
    assert "the rest" in _plain(wrap.format(f"a `{token}` b") + after)
    assert "the rest" not in _plain(wrap.format(f"a {token} b") + after)
