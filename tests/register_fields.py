"""The data-port fields of data/registers.json, for tests that name or flip them."""
import json
import re
from pathlib import Path


def json_fields():
    """[(field, block base, register offset, the field's lowest bit, dual-ranked)] for every
    field of data/registers.json's DP block and the SLC SkippingDenominator, the name without
    its bit range ('Interval[3:0]' and 'Interval[11:4]' are both Interval)."""
    regs = json.loads((Path(__file__).parents[1] / "data" / "registers.json").read_text())
    out = []
    for block in regs["blocks"]:
        base = int(block["base_offset"], 16)
        for r in block["registers"]:
            if base not in (0x1000, 0x2000) or "-" in r["offset"]:
                continue
            for f in r["fields"]:
                name = re.sub(r"[\[<].*$", "", f["name"])
                if name in ("Reserved", "ImpDef") or (base == 0x1000 and name != "SkippingDenominator"):
                    continue
                hi, lo = re.fullmatch(r"\[(\d+)(?::(\d+))?\]", f["bits"]).groups()
                out.append((name, base, int(r["offset"], 16), int(lo or hi),
                            bool(r["dual_ranked"])))
    return out


def address(base, dp, offset):
    """The register's address for data port `dp` (a DP block register) or the device (SLC)."""
    return base + offset + (0x100 * dp if base == 0x2000 else 0)


def registers_of(field):
    """{(block base, offset)} of the registers `field` spans."""
    return {(b, o) for name, b, o, _lo, _dual in json_fields() if name == field}
