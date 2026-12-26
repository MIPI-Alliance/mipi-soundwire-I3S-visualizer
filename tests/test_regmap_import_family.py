"""A vendor register map is recognised on its parsed document and admitted through its stored
form: whatever spelling, namespace or attribute its tags carry, it imports, and the map
imported is the map reopened, with every value label, field or register the stored form does
not hold named in the report.
"""
import pytest

from swi3s_studio import import_notes
from swi3s_studio.model.regmap_import import PeripheralRegisterMap, import_text

ADDR = 0x10000100


def _field_map(width: int, lo: int, keys) -> str:
    hi = lo + width - 1
    values = "".join(f'<Value Value="{k}"><Description>L{i}</Description></Value>'
                     for i, k in enumerate(keys))
    return (f"<Registers><Register><Name>CTRL</Name><Address>0x{ADDR:08X}</Address>"
            f"<DefaultValue>0x0</DefaultValue><Access>R/W</Access></Register></Registers>"
            f"<Fields><Field><Name>MODE</Name><Address>CTRL[{hi}:{lo}]</Address>"
            f"<Access>R/W</Access><Values>{values}</Values></Field></Fields>")


KEY_SETS = {
    "edges": lambda w: [-1, 0, (1 << w) - 1, 1 << w, 255, 256],
    "repeated": lambda w: [0, 0, 1],
}
GEOMETRIES = [(w, lo) for w in range(1, 17) for lo in range(0, 13)]


def _labels(pmap) -> int:
    return sum(len(f.enum) for r in pmap.registers for f in r.fields)


@pytest.mark.parametrize("keys", sorted(KEY_SETS))
@pytest.mark.parametrize("width, lo", GEOMETRIES, ids=lambda v: str(v))
def test_import_equals_reopen(width, lo, keys):
    written = KEY_SETS[keys](width)
    with import_notes.collect():
        pmap, report = import_text(_field_map(width, lo, written), "amp.xml")
        again = PeripheralRegisterMap.from_json(pmap.to_json(), "amp.json")
    assert again == pmap
    if _labels(pmap) < len(written):
        assert [w for w in report.warnings if "label" in w], report.warnings


_FIELD_FORMS = {
    "plain": ("<Register>", "<Field>"),
    "register-attr": ('<Register id="1">', "<Field>"),
    "register-space": ("<Register >", "<Field>"),
    "field-attr": ("<Register>", '<Field kind="x">'),
}
_EMPTY_FIELDS = {"no-field": "<Fields></Fields>", "fields-empty": "<Fields/>", "no-fields": ""}

_BIT_FORMS = {
    "attr": '<bit position="0" name="EN"/>',
    "newline": '<bit\nposition="0" name="EN"/>',
    "tab": '<bit\tposition="0" name="EN"/>',
    "spaced": '<bit position = "0" name="EN"/>',
    "element": '<bit name="EN"><position>0</position></bit>',
}
NAMESPACES = {"none": ("", ""), "default": (' xmlns="urn:vendor"', ""),
              "prefixed": (' xmlns:v="urn:vendor"', "v:")}


def _ns(xml: str, ns: str) -> str:
    """`xml` wrapped in a root element in namespace `ns`, every element prefixed."""
    decl, prefix = NAMESPACES[ns]
    if prefix:
        xml = xml.replace("</", "\x00").replace("<", "<" + prefix).replace("\x00", "</" + prefix)
    return f"<{prefix}map{decl}>{xml}</{prefix}map>"


def _register_field(form: str, fields: str | None) -> str:
    reg, fld = _FIELD_FORMS[form]
    body = (f"<Registers>{reg}<Name>CTRL</Name><Address>0x{ADDR:08X}</Address>"
            f"<DefaultValue>0x5</DefaultValue></Register></Registers>")
    if fields is None:
        fields = f"<Fields>{fld}<Name>MODE</Name><Address>CTRL[3:0]</Address></Field></Fields>"
    return body + fields


CASES = ([("field", f, None, ns) for f in _FIELD_FORMS for ns in NAMESPACES]
         + [("field", "plain", e, ns) for e in _EMPTY_FIELDS for ns in NAMESPACES]
         + [("bit", b, None, ns) for b in _BIT_FORMS for ns in NAMESPACES])


@pytest.mark.parametrize("importer, form, empty, ns", CASES,
                         ids=lambda v: str(v) if v is not None else "-")
def test_recognised_by_structure(importer, form, empty, ns):
    if importer == "field":
        xml = _register_field(form, None if empty is None else _EMPTY_FIELDS[empty])
    else:
        xml = (f'<register name="CTRL" address="0x{ADDR:08X}">{_BIT_FORMS[form]}'
               f'<reset hex="0x01"/></register>')
    with import_notes.collect():
        pmap, report = import_text(_ns(xml, ns), "amp.xml")
    assert pmap.registers, report.warnings
    if empty is not None:
        assert "no fields: the registers are imported with their resets" in report.warnings
    else:
        assert any(r.fields for r in pmap.registers)


LATE = {"field": _register_field("plain", None),
        "bit": f'<register name="CTRL" address="0x{ADDR:08X}">{_BIT_FORMS["attr"]}</register>'}


@pytest.mark.parametrize("importer", sorted(LATE))
@pytest.mark.parametrize("pad", [3900, 3990, 10 ** 5, 10 ** 6])
def test_late_header(pad, importer):
    xml = "<!--" + "x" * pad + "-->" + LATE[importer]
    with import_notes.collect():
        pmap, _report = import_text(xml, "amp.xml")
    assert pmap.registers
