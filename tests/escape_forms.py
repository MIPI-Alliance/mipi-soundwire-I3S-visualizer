"""The shared oracle of the scanners' family tests: the ways a text can be stored and spelled.

`encodings(text)` gives each byte form a tracked file can hold `text` in, by name: UTF-8 with and
without a byte-order mark; UTF-16 and UTF-32, little- and big-endian, with and without one;
UTF-16 strings inside a binary, little-endian at an even and an odd offset and big-endian; and
`text` as a gzip stream and as a zip member. Every form holds `text` whole, so a scanner that
reads every form finds in each what it finds in the UTF-8 one.

The spellings: `SEPARATORS`, the path separator in twelve escape forms; `NAMES`, a user name by
its first character (sixteen); `IGNORABLES`, each range of the default-ignorable characters by
its first and last code point; and `escapes(ch)`, a character in each escape form that applies.
"""
from __future__ import annotations

import gzip
import io
import itertools
import zipfile

# Bytes no text encoding reads as a printable run: a binary's surroundings.
_NOISE = bytes([0, 1, 2, 3, 0xFF, 0xFE, 0x80, 0x90, 7, 0]) * 3


def _zip(text: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("notes.txt", text.encode("utf-8"))
    return out.getvalue()


def _embedded(text: str, codec: str, odd: bool) -> bytes:
    """`text` in `codec` inside a binary, starting at an odd or even offset."""
    lead = _NOISE + (b"\x01" if odd else b"")
    return lead + text.encode(codec) + _NOISE


def encodings(text: str) -> dict[str, bytes]:
    """{form name: the bytes of `text` in that form} (module docstring)."""
    forms = {"utf-8": text.encode("utf-8"),
             "utf-8 bom": b"\xef\xbb\xbf" + text.encode("utf-8")}
    for codec, bom in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"),
                       ("utf-32-le", b"\xff\xfe\x00\x00"), ("utf-32-be", b"\x00\x00\xfe\xff")):
        forms[codec] = text.encode(codec)
        forms[f"{codec} bom"] = bom + text.encode(codec)
    forms["binary utf-16-le even"] = _embedded(text, "utf-16-le", odd=False)
    forms["binary utf-16-le odd"] = _embedded(text, "utf-16-le", odd=True)
    forms["binary utf-16-be"] = _embedded(text, "utf-16-be", odd=False)
    forms["gzip"] = gzip.compress(text.encode("utf-8"), mtime=0)
    forms["zip"] = _zip(text)
    return forms


# Text in a script without case, so its UTF-32 holds no byte a Latin-text rule would expect.
NON_LATIN = "山田の記録 "


def non_latin_utf32(text: str) -> bytes:
    """`text` after a non-Latin lead, as little-endian UTF-32 without a byte-order mark."""
    return (NON_LATIN + text).encode("utf-32-le")


# ------------------------------------------------------------------------------ spellings
# The separator `/` in each spelling a text format writes it in.
SEPARATORS = {"raw /": "/", "json \\/": "\\/", "%2F": "%2F", "%2f": "%2f", "&#47;": "&#47;",
              "&#047;": "&#047;", "&#x2F;": "&#x2F;", "&sol;": "&sol;", "\\x2f": "\\x2f",
              "\\057": "\\057", "\\u002f": "\\u002f", "\\N{SOLIDUS}": "\\N{SOLIDUS}"}
# A user name by its first character, raw and escaped.
NAMES = {"ascii lower": "jdoe", "ascii upper": "Jdoe", "digit first": "1jdoe",
         "underscore first": "_jdoe", "Latin-1 first": "Øyvind", "Latin-Ext first": "Łukasz",
         "Cyrillic": "Иван", "CJK": "山田", "Greek": "Νίκος", "plus first": "+jdoe",
         "tilde first": "~jdoe", "apostrophe": "O'Brien", "json \\u-escaped first": "\\u00d8yvind",
         "%-encoded first": "%C3%98yvind", "octal-escaped first": "\\303\\230yvind",
         "&#216; first": "&#216;yvind"}
# Every range of Unicode's Default_Ignorable_Code_Point, by its first and last code point.
_IGNORABLE_RANGES = ((0xAD, 0xAD), (0x34F, 0x34F), (0x61C, 0x61C), (0x115F, 0x1160),
                     (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
                     (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
                     (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
                     (0xE0000, 0xE0FFF))
IGNORABLES = sorted({chr(cp) for lo, hi in _IGNORABLE_RANGES for cp in (lo, hi)})


def escapes(ch: str) -> dict[str, str]:
    """{form: `ch` written in that form}: raw, as an HTML decimal and hexadecimal reference, a
    backslash escape, %-encoded UTF-8, and, where they exist, a named HTML reference and
    \\N{name}."""
    import html.entities
    import unicodedata
    cp = ord(ch)
    out = {"raw": ch, "&#dec;": f"&#{cp};", "&#xhex;": f"&#x{cp:X};",
           "backslash": f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}",
           "%utf-8": "".join(f"%{b:02X}" for b in ch.encode("utf-8"))}
    named = sorted(k for k, v in html.entities.html5.items() if v == ch and k.endswith(";"))
    if named:
        out["&name;"] = f"&{named[0]}"
    if unicodedata.name(ch, ""):
        out["\\N{}"] = f"\\N{{{unicodedata.name(ch)}}}"
    return out


# ------------------------------------------------------------------- references into a tier
# Every syntax a published document can carry a path in; {t} is the target, {tn} the target
# without its .md extension, as Sphinx writes a document name.
SYNTAXES = {
    "md inline": "[a]({t})", "md inline + title": '[a]({t} "t")', "md angle": "[a](<{t}>)",
    "md image": "![a]({t})", "md ref def": "[a]: {t}", "md ref def in blockquote": "> [a]: {t}",
    "md ref def in list item": "- [a]: {t}", "md ref def, label with \\]": "[a\\]b]: {t}",
    "md inline, target on next line": "[a](\n{t})",
    "html href dq": '<a href="{t}">a</a>', "html href sq": "<a href='{t}'>a</a>",
    "html href unquoted": "<a href={t}>a</a>", "HTML HREF upper": '<A HREF="{t}">a</A>',
    "html href leading blank": '<a href=" {t}">a</a>', "img src": '<img src="{t}">',
    "img srcset": '<img srcset="{t} 2x">', "object data": '<object data="{t}"></object>',
    "video poster": '<video poster="{t}"></video>', "svg xlink:href": '<image xlink:href="{t}"/>',
    "meta refresh": '<meta http-equiv="refresh" content="0; url={t}">',
    "css url()": "body {{ background: url({t}); }}", "css url('')": "x {{ background: url('{t}') }}",
    "css @import": '@import "{t}";', "form action": '<form action="{t}"></form>',
    "html href split over lines": '<a\nhref=\n"{t}">a</a>',
    "rst hyperlink": "`a <{t}>`_", "rst target": ".. _a: {t}", "rst include": ".. include:: {t}",
    "rst image": ".. image:: {t}", "rst literalinclude": ".. literalinclude:: {t}",
    "rst figure": ".. figure:: {t}", "rst :doc:": ":doc:`{tn}`", "rst :download:": ":download:`{t}`",
    "rst toctree entry": ".. toctree::\n\n   {tn}\n", "myst include": "```{{include}} {t}\n```",
    "myst {doc}": "{{doc}}`{tn}`"}
# A target in the tier, relative to a document beside it (docs/), in each spelling.
TIER_TARGETS = {
    "plain": "internal/vm_gate.md", "./": "./internal/vm_gate.md", "//": "internal//vm_gate.md",
    "backslash": "internal\\vm_gate.md", "&#47;": "internal&#47;vm_gate.md",
    "&#x2F;": "internal&#x2F;vm_gate.md", "%-encoded letter": "intern%61l/vm_gate.md",
    "%2F": "internal%2Fvm_gate.md", "fragment+query": "internal/vm_gate.md?x=1#s",
    "dir itself": "internal/", "upper case": "INTERNAL/vm_gate.md",
    "file: URL": "file:internal/vm_gate.md", "FILE:./ URL": "FILE:./internal/vm_gate.md"}
# The tier named from the root, in each spelling, and the internal file's name.
ROOT_TARGETS = {
    "docs/./internal": "docs/./internal/vm_gate.md", "docs//internal": "docs//internal/vm_gate.md",
    "docs\\internal\\": "docs\\internal\\vm_gate.md",
    "docs\\\\internal\\\\": "docs\\\\internal\\\\vm_gate.md",
    "docs/x/../internal": "docs/x/../internal/vm_gate.md", "%-encoded": "docs/%69nternal/vm_gate.md",
    "claude.md": "claude.md", "CLAUDE&#46;md": "CLAUDE&#46;md"}
# Paths a document beside the tier may carry that name nothing the prune removes.
TIER_CONTROLS = {"sibling": "internal_notes.md", "URL": "https://example.invalid/internal/x",
                 "anchor": "#internal", "another internal/": "../tools/internal/x.md",
                 "not in the tier": "internal/external", "a word": "internal prose",
                 "package path": "swi3s_studio/internal_x"}


# Prose punctuation that may end a path, and the emphasis that may enclose one.
TRAILING = {"none": "", ".": ".", ":": ":", "!": "!", "?": "?", "...": "..."}
ENCLOSING = {"none": ("", ""), "*": ("*", "*"), "**": ("**", "**"), "_": ("_", "_"),
             "~~": ("~~", "~~")}
# (citing file, a target in the tier from it), in each case.
PUNCTUATED_TARGETS = {"beside": ("docs/GUIDE.md", "internal/vm_gate.md"),
                      "beside, upper": ("docs/GUIDE.md", "INTERNAL/VM_GATE.MD"),
                      "root": ("README.md", "docs/internal/vm_gate.md"),
                      "root, the tier": ("README.md", "docs/internal")}
PUNCTUATED_SYNTAXES = ("md inline", "html href dq", "rst hyperlink")
# The tier's bare name, holding no separator, as a link from docs/ targets it.
BARE_TARGETS = {"bare": "internal", "upper": "INTERNAL", "title case": "Internal",
                "fragment": "internal#top", "query": "internal?x=1", "trailing .": "internal."}
BARE_SYNTAXES = ("md inline", "md inline + title", "md angle", "md ref def", "html href dq",
                 "html href sq", "html href unquoted", "rst hyperlink", "rst :doc:", "myst {doc}")


def references() -> list[tuple[str, str, str, str]]:
    """(citing file, point name, text, "E" or "N") for every syntax with every tier target
    and control from docs/GUIDE.md, every root spelling in plain text, a link and an href
    from README.md, a target written inside angle brackets after a blank, every target
    followed by prose punctuation and enclosed in emphasis in prose and in three links, and
    the tier's bare name as a link's target (a reference) and in prose (none), and a target
    split over lines in an attribute, a `srcset` value, a reST hyperlink or a reST target. An
    unquoted attribute value ends at a blank, so `href=internal prose` targets the tier."""
    rows = []
    for (sk, syntax), (tk, t) in itertools.product(SYNTAXES.items(),
                                                   {**TIER_TARGETS, **TIER_CONTROLS}.items()):
        tn = t[:-3] if t.endswith(".md") else t
        control = tk in TIER_CONTROLS and (sk, tk) != ("html href unquoted", "a word")
        rows.append(("docs/GUIDE.md", f"{sk} / {tk}", syntax.format(t=t, tn=tn),
                     "N" if control else "E"))
    for (pk, (rel, t)), sk, (ek, (o, c)), (tk, trail) in itertools.product(
            PUNCTUATED_TARGETS.items(), ("prose",) + PUNCTUATED_SYNTAXES, ENCLOSING.items(),
            TRAILING.items()):
        target = o + t + c + trail if sk == "prose" else o + t + trail + c
        text = f"see {target} now" if sk == "prose" else SYNTAXES[sk].format(t=target, tn=target)
        rows.append((rel, f"{sk} / {pk} / {ek} / {tk}", text, "E"))
    for (bk, t), sk in itertools.product(BARE_TARGETS.items(), BARE_SYNTAXES):
        rows.append(("docs/GUIDE.md", f"bare {sk} / {bk}", SYNTAXES[sk].format(t=t, tn=t), "E"))
    for bk, t in BARE_TARGETS.items():
        rows.append(("docs/GUIDE.md", f"bare prose / {bk}", f"see {t} now", "N"))
        rows.append(("README.md", f"bare from the root / {bk}", SYNTAXES["md inline"].format(t=t),
                     "N"))
    for tk, t in ROOT_TARGETS.items():
        for sk in ("plain text", "md inline", "html href dq"):
            text = t if sk == "plain text" else SYNTAXES[sk].format(t=t, tn=t)
            rows.append(("README.md", f"{sk} / {tk}", text, "E"))
    rows.append(("docs/GUIDE.md", "angle bracket and blank", "[a](< internal/x.md>)", "E"))
    for (rel, t), sk in itertools.product(SPLIT_TARGETS, SPLIT_SYNTAXES):
        rows.append((rel, f"{sk} / split over lines from {rel}", SYNTAXES[sk].format(t=t), "E"))
    return rows


# A tier target split over lines inside a link target, from beside the tier and from the root,
# and the link syntaxes whose target may hold a line break.
SPLIT_TARGETS = (("docs/GUIDE.md", "inter\nnal/vm_gate.md"),
                 ("docs/GUIDE.md", "internal/\n   vm_gate.md"),
                 ("docs/GUIDE.md", "inter\n   nal/vm_gate.md"),
                 ("README.md", "docs/inter\r\nnal/vm_gate.md"))
SPLIT_SYNTAXES = ("html href dq", "html href sq", "rst hyperlink", "rst target", "img srcset")


# Link targets that may be split over lines: (citing file, target, "E" or "N"), the controls
# included; the markups holding a whole target that may hold a line break, and those whose
# target may open on the line after the link; and the line breaks, each with blanks.
SPLITTABLE_TARGETS = (
    ("docs/GUIDE.md", "internal", "E"), ("docs/GUIDE.md", "Internal", "E"),
    ("docs/GUIDE.md", "internal#top", "E"), ("docs/GUIDE.md", "internal/vm_gate.md", "E"),
    ("docs/GUIDE.md", "./internal/x.md", "E"), ("docs/GUIDE.md", "../docs/internal", "E"),
    ("docs/GUIDE.md", "file:internal", "E"), ("docs/GUIDE.md", "file:internal/vm_gate.md", "E"),
    ("docs/GUIDE.md", "FILE:./internal/x.md", "E"), ("README.md", "docs/internal/x.md", "E"),
    ("README.md", "CLAUDE.md", "E"), ("README.md", "file:///docs/internal/x.md", "E"),
    ("docs/GUIDE.md", "internal_notes.md", "N"), ("docs/GUIDE.md", "external", "N"),
    ("docs/GUIDE.md", "https://example.invalid/internal/zz", "N"),
    ("docs/GUIDE.md", "#internal", "N"), ("README.md", "CLAUDEX.md", "N"))
SPLITTABLE_SYNTAXES = ("md inline", "md inline + title", "md angle", "md image", "md ref def",
                       "md ref def in blockquote", "html href dq", "html href sq",
                       "HTML HREF upper", "img src", "object data", "video poster",
                       "form action", "html href split over lines", "rst hyperlink", "rst :doc:",
                       "myst {doc}")
OPENING_ON_THE_NEXT_LINE = ("[a](\n{t})", "[a](  \n\t{t})", '[a](\n{t} "t")', "[a](\n<{t}>)",
                            "[a]:\n  {t}", "[a]:\r\n{t}", '<a href=\n"{t}">a</a>',
                            "<a href\n='{t}'>a</a>", '<a\nhref\n=\n"{t}">a</a>',
                            "`a\n<{t}>`_", "`a <\n{t}>`_")
# Markdown links whose title sits on the line after the target.
TITLE_ON_THE_NEXT_LINE = {"md inline, title on the next line": '[a]({t}\n"t")',
                          "md inline, title in ' on the next line": "[a]({t}\n'title')",
                          "md inline, title indented on the next line": '[a]({t}\n   "t")',
                          "md inline, title in () on the next line": "[a]({t}\r\n(t))",
                          "md angle, title on the next line": "[a](<{t}>\n'title')",
                          "md image, title on the next line": '![a]({t}\n"t")',
                          "md ref def, title on the next line": '[a]: {t}\n"t"'}
LINE_BREAKS = ("\n", "\r\n", "\r", " \n\t ", "\n\n", "\u2028", "\f")


def split_references() -> list[tuple[str, str, str, str, str]]:
    """(citing file, point name, text, the text unsplit, "E" or "N"): every splittable target
    split by a line break at every position inside it (each break of LINE_BREAKS at the
    first, middle and last position, a newline at every one), in every splittable markup, and
    each target unsplit in every markup whose target opens on the next line. The markups
    include those whose title sits on the next line (TITLE_ON_THE_NEXT_LINE), each also with
    the target unsplit. A control is not split in a reference definition, which ends at a line
    break, so its first line is a definition of its own."""
    rows = []
    markups = {**{sk: SYNTAXES[sk] for sk in SPLITTABLE_SYNTAXES}, **TITLE_ON_THE_NEXT_LINE}
    for rel, t, expect in SPLITTABLE_TARGETS:
        cuts = {(at, "\n") for at in range(1, len(t))}
        cuts |= {(at, br) for at in (1, len(t) // 2, len(t) - 1) for br in LINE_BREAKS}
        for (at, br), (sk, markup) in itertools.product(sorted(cuts), markups.items()):
            if expect == "N" and "ref def" in sk:
                continue
            whole = markup.format(t=t, tn=t)
            rows.append((rel, f"{sk} / {t!r} split at {at} by {br!r}",
                         markup.format(t=t[:at] + br + t[at:], tn=t[:at] + br + t[at:]),
                         whole, expect))
        for sk, markup in TITLE_ON_THE_NEXT_LINE.items():
            rows.append((rel, f"{sk} / {t!r}", markup.format(t=t), SYNTAXES["md inline"]
                         .format(t=t), expect))
        for markup in OPENING_ON_THE_NEXT_LINE:
            rows.append((rel, f"{markup!r} / {t!r}", markup.format(t=t), SYNTAXES["md inline"]
                         .format(t=t), expect))
    return rows
