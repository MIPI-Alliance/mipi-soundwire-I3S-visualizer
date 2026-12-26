"""SWI3S register model: the spec map + per-device register state.

Loads ``data/registers.json`` (the source of truth, extracted from the spec) into a
:class:`RegisterMap` that can resolve a 32-bit WriteA32/ReadA32 address to its
block / register / field decode, and a :class:`DeviceRegisterFile` that tracks
each register's value AND provenance (DEFAULT reset value / WRITTEN on the wire /
CSV-imported / UI-modified) for the register-map view's colour coding.

Registers are byte-granular (each abs_address is one byte; fields are bit ranges
within it); a WriteA32 of N bytes writes consecutive addresses.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from ..paths import data_file

# The largest register map read, in bytes: the file, and what reading it builds
# (`RegisterMap.load`), where each register, field and address held counts ENTRY_BYTES and
# each name its UTF-8 bytes.
MAX_REGISTER_MAP_BYTES = 16 << 20
ENTRY_BYTES = 256
# The addresses of one block: a register's offsets are 0..BLOCK_SIZE - 1.
BLOCK_SIZE = 0x100


SLC_BASE = 0x1000
DP_BASE = 0x2000
DP_STRIDE = BLOCK_SIZE
CURR_RANK_OFFSET = 0x40
# DP CommitGroupMemb (single-ranked, offset 0x0A, reset 0b0001 = Commit Group 0):
# a data port commits iff its membership mask intersects the commit's group mask.
DP_COMMIT_GROUP_OFFSET = 0x0A
DEVICE_COUNT = 12               # bits in a command's Device Mask
# PHY electrical + CDS transport region bases ("Peripheral Address Map Blocks for SWI3S
# Interface Registers" table). One instance each.
PHY1_BASE = 0x100
PHY2_BASE = 0x200
PHY3_BASE = 0x300
CDS_BASE = 0x1100
CDS_BLOCK_SIZE = BLOCK_SIZE
CDS_CURR_BASE = CDS_BASE + 0xC0       # the CDS block's _CURR aliases: Dual-CURR-RO

# SWI3S peripheral address-region map (the spec's "Peripheral Top-Level Address Map",
# "Peripheral Address Map Regions for Local SWI3S Registers" and "Peripheral Address Map
# Blocks for SWI3S Interface Registers" tables). Used to label an address by its region
# when it isn't a register we model (e.g. device-defined space, PFP/Hub blocks). Ordered,
# non-overlapping, covering the full 32-bit space.
ADDRESS_REGIONS = [
    (0x00000000, 0x000000FF, "PHY0 (reserved)"),
    (0x00000100, 0x000001FF, "PHY1 (FBCSE)"),
    (0x00000200, 0x000002FF, "PHY2 (FBCSE)"),
    (0x00000300, 0x000003FF, "PHY3 (DLV)"),
    (0x00000400, 0x00000FFF, "PHY4-15 (reserved)"),
    (0x00001000, 0x000010FF, "System & Link Control"),
    (0x00001100, 0x000011FF, "Control Data Stream Transport"),
    (0x00001200, 0x00001FFF, "Reserved"),
    (0x00002000, 0x00003FFF, "Data Port Registers"),
    (0x00004000, 0x00005FFF, "Payload Forwarding Port"),
    (0x00006000, 0x00011FFF, "Reserved"),
    (0x00012000, 0x0001FFFF, "HubDFI1-7"),
    (0x00020000, 0x0FFFFFFF, "Reserved (SWI3S registers)"),
    (0x10000000, 0x3FFFFFFF, "Device-defined (Local)"),
    (0x40000000, 0x7FFFFFFF, "SDCA (Local)"),
    (0x80000000, 0x8FFFFFFF, "Reserved (Remote)"),
    (0x90000000, 0xBFFFFFFF, "Device-defined (Remote)"),
    (0xC0000000, 0xFFFFFFFF, "SDCA (Remote)"),
]


def region_name(address: int) -> str:
    """The `ADDRESS_REGIONS` region an address falls in (e.g. 'Device-defined
    (Local)'), for labelling addresses outside the registers we model."""
    a = int(address) & 0xFFFFFFFF
    for lo, hi, name in ADDRESS_REGIONS:
        if lo <= a <= hi:
            return name
    return "Unknown"


class Provenance(Enum):
    DEFAULT = "default"   # reset value, never touched ("Cold Reset")
    WRITTEN = "written"   # set by a CRC-valid WriteA32 on the wire ("Bus Write")
    READ = "read"         # revealed by a CRC-valid Read's returned data ("Bus Read")
    CSV = "csv"           # imported from a visualizer CSV/JSON config ("CSV Import")
    UI = "ui"             # manually forced in the UI for what-if debug ("Manual Edit")


def _parse_int(value) -> Optional[int]:
    """Parse a reset/value token to an int, or None if not a plain number
    (e.g. 'ImpDef', 'see fields', PHY-dependent 'PHY2:1', '-')."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    s = value.strip()
    try:
        if s.lower().startswith("0x"):
            return int(s, 16)
        if s.lower().startswith("0b"):
            return int(s, 2)
        return int(s, 10)
    except ValueError:
        return None


def _parse_offset_span(value) -> Tuple[Optional[int], int]:
    """An `offset` token to (first address, count of addresses it covers).

    The spec's register tables collapse runs of consecutive addresses into one row —
    "0x20-0x2F  EC_TestFailCh", "0x40-0x6F  [48 x Reserved]" — and this file mirrors that
    notation. Returns (None, 0) for a token that is neither a number nor a range, so the
    caller skips it rather than inventing an address.
    """
    single = _parse_int(value)
    if single is not None:
        return single, 1
    if not isinstance(value, str):
        return None, 0
    m = re.match(r"\s*(0[xX][0-9a-fA-F]+|\d+)\s*-\s*(0[xX][0-9a-fA-F]+|\d+)\s*$", value)
    if not m:
        return None, 0
    first, last = _parse_int(m.group(1)), _parse_int(m.group(2))
    if first is None or last is None or last < first:
        return None, 0
    return first, last - first + 1


def _parse_bits(bits: str) -> Tuple[int, int]:
    """'[7:5]' -> (7, 5); '[3]' -> (3, 3). A register is one byte, so a range is 7 >= hi >= lo >= 0;
    anything else raises ValueError."""
    m = re.match(r"\[([0-9]{1,9})(?::([0-9]{1,9}))?\]", bits.strip())
    if not m:
        raise ValueError(f"bad bit range {bits!r}")
    hi = int(m.group(1))
    lo = int(m.group(2)) if m.group(2) is not None else hi
    if not 0 <= lo <= hi <= 7:
        raise ValueError(f"bit range {bits!r} is not within a byte, high bit first")
    return hi, lo


def _parse_enum(valid) -> Dict[int, str]:
    """Parse a field's `valid` string into a {value: name} map for symbolic
    decode, e.g. '0x0=Stay_Attached,0x4=Enter_Dormant' or 'b1000=Idle'. Tokens
    without a parseable integer key (ranges like '0x02-0x0F=Rsvd', or plain
    '0-11') are skipped — only exact single-value labels are kept."""
    out: Dict[int, str] = {}
    if not isinstance(valid, str):
        return out
    for tok in valid.split(","):
        if "=" not in tok:
            continue
        key, name = tok.split("=", 1)
        key, name = key.strip(), name.strip()
        if "-" in key:                      # a range key (e.g. 0x02-0x0F) — skip
            continue
        k = _parse_int(key)
        if k is None and re.fullmatch(r"b[01]+", key):   # 'b1001' binary token
            k = int(key[1:], 2)
        if k is not None and name:
            out[k] = name
    return out


@dataclass
class FieldSpec:
    name: str
    hi: int
    lo: int
    reset: Optional[int]
    access: str = ""
    excess1: bool = False
    description: str = ""
    enum: Dict[int, str] = field(default_factory=dict)

    @property
    def mask(self) -> int:
        return ((1 << (self.hi - self.lo + 1)) - 1) << self.lo

    def extract(self, byte_value: int) -> int:
        return (byte_value & self.mask) >> self.lo

    def value_label(self, value: int) -> str:
        """Symbolic name for `value` if the field defines an enum (`valid`
        "v=Name,…"), else the plain number. (Excess-1 fields still report the
        stored value, matching how they appear elsewhere.)"""
        return self.enum.get(value, f"{value}")


@dataclass
class RegisterSpec:
    name: str
    offset: int                 # offset within the block (the _NEXT offset)
    abs_address: int
    reset: Optional[int]
    access: str
    dual_ranked: bool
    curr_offset: Optional[int]
    fields: List[FieldSpec]
    # Addresses this ONE spec covers, for a table row that collapses a run of identical
    # bytes (Reserved / ImpDef filler). Defined register ARRAYS are expanded to one spec
    # per address instead, so their per-index field names survive — see _expand_array.
    span: int = 1

    def reset_byte(self) -> int:
        """Best-effort reset byte: register reset if numeric, else assembled
        from numeric field resets (non-numeric/ImpDef fields contribute 0)."""
        if self.reset is not None:
            return self.reset & 0xFF
        v = 0
        for f in self.fields:
            if f.reset is not None:
                v |= (f.reset << f.lo) & f.mask
        return v & 0xFF

    def decode(self, byte_value: int) -> List[Tuple[str, int, FieldSpec]]:
        return [(f.name, f.extract(byte_value), f) for f in self.fields]


# The JSON kinds a register's and a field's keys hold (`RegisterMap.load`); `offset` is read
# by `_parse_offset_span`, and a key not listed is not read.
_REGISTER_KINDS = {"name": (str,), "abs_address": (str, int), "reset": (str, int),
                   "access": (str,), "dual_ranked": (bool,), "curr_offset": (str, int),
                   "fields": (list,), "array": (dict,)}
_FIELD_KINDS = {"name": (str,), "bits": (str,), "reset": (str, int), "access": (str,),
                "excess1": (bool,), "description": (str,), "valid": (str,)}


def _of_kinds(entry: dict, kinds: Dict[str, tuple], where: str, wrong: List[str]) -> dict:
    """`entry`, an object of a register map, without each key whose value is not of the kinds
    `kinds` names for it (true and false are not numbers); each is listed in `wrong` as
    `<where>.<key>`."""
    out = {}
    for key, value in entry.items():
        want = kinds.get(key)
        if want is not None and (not isinstance(value, want)
                                 or (isinstance(value, bool) and bool not in want)):
            wrong.append(f"{where}.{key}")
            continue
        out[key] = value
    return out


def _array_index(v) -> Optional[int]:
    """An array descriptor's `first` or `digits`: a whole number in 0..2**16, else None."""
    from ..untrusted import whole
    return whole(v, 0, 1 << 16)


def _array_readable(array: dict) -> bool:
    """Whether an `array` descriptor is of a known kind with whole-number indices."""
    return (array.get("kind") in ("bits", "register")
            and _array_index(array.get("first", 0)) is not None
            and _array_index(array.get("digits", 0)) is not None)


def _expand_array(base: RegisterSpec, array: Optional[dict]
                  ) -> Optional[Iterable[RegisterSpec]]:
    """Turn one table row into the RegisterSpecs it really describes, made one at a time
    as they are taken; None for a row
    covering several addresses whose ``array`` is of an unknown kind or index
    (`_array_readable`).

    A row covering several addresses is one of two things, and the ``array`` descriptor in
    data/registers.json says which:

    ``{"kind": "bits", "member": N, ...}``
        A bit-per-member group spread over the range, 8 members to a byte, ascending with
        the lowest-numbered member at the LOWEST address and at bit 0 — ``IntStat_SDCA``
        (0x40 = SDCA07:00 … 0x47 = SDCA63:56), ``IntStat_ImpDef``, ``IntCascade_DP``.
        Expands to one spec per address carrying 8 correctly-numbered single-bit fields.
    ``{"kind": "register", "member": N, ...}``
        One whole-byte register per member — ``DPn_EC_TestFailCh`` (0x20 = channel 0's
        8-bit saturating counter … 0x2F = channel 15's). Expands to one spec per address.
    absent
        Filler (Reserved / ImpDef): identical bytes with nothing to index. Kept as the
        SINGLE spec the table shows, spanning the range, so the register view lists one
        row; every address in the span still resolves.

    Bit ordering here is the spec's own table layout (Table 166 / Table 169), not an
    inference. One correction: Table 169 prints ``IntCascade_DP11`` at 0x2A bit 1, a
    duplicate of the label at 0x29 bit 3; every other bit of both bytes ascends
    unbroken, so the generated name is DP17.
    """
    if array is None or base.span <= 1:
        return [base]
    if not _array_readable(array):
        return None
    member = array.get("member") or base.name
    first = _array_index(array.get("first", 0)) or 0
    digits = _array_index(array.get("digits", 0)) or 0
    return _members(base, array.get("kind"), member, first, digits)


def _members(base: RegisterSpec, kind, member, first: int, digits: int
             ) -> Iterator[RegisterSpec]:
    """The RegisterSpecs of `_expand_array`'s readable array row, one per address."""
    src = base.fields[0] if base.fields else None

    def index(n: int) -> str:
        return f"{n:0{digits}d}" if digits else str(n)

    for i in range(base.span):
        if kind == "bits":
            lo_n = first + i * 8
            fields = [FieldSpec(
                name=f"{member}{index(lo_n + b)}", hi=b, lo=b,
                reset=(src.reset if src else 0), access=base.access,
                description=(src.description if src else ""),
            ) for b in range(8)]
            name = f"{member}[{index(lo_n + 7)}:{index(lo_n)}]"
        elif kind == "register":
            name = f"{member}{index(first + i)}"
            fields = [FieldSpec(
                name=name, hi=7, lo=0, reset=(src.reset if src else 0),
                access=base.access, description=(src.description if src else ""),
            )]
        yield RegisterSpec(
            name=name, offset=base.offset + i, abs_address=base.abs_address + i,
            reset=base.reset, access=base.access, dual_ranked=base.dual_ranked,
            curr_offset=(base.curr_offset + i) if base.curr_offset is not None else None,
            fields=fields, span=1,
        )


@dataclass
class ResolveResult:
    block: str
    register: RegisterSpec
    dp_index: Optional[int]      # data-port index for DP block, else None
    rank: str                    # 'NEXT' | 'CURR' | 'single'


@dataclass
class RegisterMap:
    blocks: Dict[str, List[RegisterSpec]] = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    # offset (within block) -> RegisterSpec, per block, for _NEXT and _CURR.
    _by_next: Dict[str, Dict[int, RegisterSpec]] = field(default_factory=dict)
    _by_curr: Dict[str, Dict[int, RegisterSpec]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str) -> "RegisterMap":
        """Read a spec register map (`untrusted.read_text_file`: a regular file of at most
        MAX_REGISTER_MAP_BYTES). OSError when the file cannot be read; ValueError naming it
        when it is not a regular file, is too large, or its text is not a register map (not
        JSON, not an object, `blocks` not a list, no readable block). What the map builds
        is bounded too: each block, register (an array row's every member), field and
        address held counts ENTRY_BYTES, and each name its UTF-8 bytes, and a map past
        MAX_REGISTER_MAP_BYTES of them is too large. Within a map each of
        these is reported through import_notes under the file's name and skipped: a block
        that is not an object with a name and a list of registers; a register that is not an
        object, or whose offset is neither a number nor a range inside its block
        (0..BLOCK_SIZE - 1); a field that is not an object, or whose bits are not `[hi:lo]`
        or `[n]`. A register's or a field's value of another kind than its key holds
        (`_REGISTER_KINDS`, `_FIELD_KINDS`) is reported and reads as that key's default, and
        an `array` of an unknown kind or with an index that is not a whole number in
        0..65536 is reported and kept as one register."""
        from .. import import_notes, untrusted
        src = import_notes.source_name(path)
        text, read = untrusted.read_text_file(path, MAX_REGISTER_MAP_BYTES, source=src,
                                              what="a register map")
        for note in read:
            import_notes.warn(src, note)
        doc, _repeats = untrusted.loads(text, source=src, max_chars=MAX_REGISTER_MAP_BYTES)
        if not isinstance(doc, dict) or not isinstance(doc.get("blocks", []), list):
            raise ValueError(f"{src}: not a register map (an object with a list of blocks)")
        meta = doc.get("_meta", {})
        rm = cls(meta=meta if isinstance(meta, dict) else {})
        no_offset: List[str] = []
        bad_bits: List[str] = []
        bad_array: List[str] = []
        bad_block: List[str] = []
        wrong_kind: List[str] = []
        not_object: List[str] = []
        held = 0

        def hold(entries: int, names: Iterable) -> None:
            """Count `entries` and `names` against MAX_REGISTER_MAP_BYTES; ValueError past it."""
            nonlocal held
            held += ENTRY_BYTES * entries
            held += sum(len(str(n).encode("utf-8", "surrogatepass")) for n in names)
            if held > MAX_REGISTER_MAP_BYTES:
                raise ValueError(f"{src}: too large for a register map (its blocks, registers, "
                                 f"fields, addresses and names take over "
                                 f"{MAX_REGISTER_MAP_BYTES:,} bytes)")
        for i, blk in enumerate(doc.get("blocks", [])):
            if (not isinstance(blk, dict) or not isinstance(blk.get("name"), str)
                    or not isinstance(blk.get("registers"), list)):
                bad_block.append(f"blocks[{i}]")
                continue
            name = blk["name"]
            hold(1, [name])
            regs: List[RegisterSpec] = []
            nxt: Dict[int, RegisterSpec] = {}
            cur: Dict[int, RegisterSpec] = {}
            for j, r in enumerate(blk["registers"]):
                if not isinstance(r, dict):
                    not_object.append(f"{name}.registers[{j}]")
                    continue
                r = _of_kinds(r, _REGISTER_KINDS, f"{name}.registers[{j}]", wrong_kind)
                offset, span = _parse_offset_span(r.get("offset"))
                if offset is None or not 0 <= offset <= offset + span <= BLOCK_SIZE:
                    no_offset.append(f"{name}.{r.get('name', '?')}")
                    continue
                fields = []
                for k, fdef in enumerate(r.get("fields", [])):
                    where = f"{name}.{r.get('name', '?')}"
                    if not isinstance(fdef, dict):
                        not_object.append(f"{where}.fields[{k}]")
                        continue
                    fdef = _of_kinds(fdef, _FIELD_KINDS, f"{where}.fields[{k}]", wrong_kind)
                    try:
                        hi, lo = _parse_bits(fdef["bits"])
                    except (ValueError, KeyError):
                        bad_bits.append(f"{where}.{fdef.get('name', '?')}")
                        continue
                    fields.append(FieldSpec(
                        name=fdef.get("name", "?"), hi=hi, lo=lo,
                        reset=_parse_int(fdef.get("reset")),
                        access=fdef.get("access", ""),
                        excess1=bool(fdef.get("excess1", False)),
                        description=fdef.get("description", ""),
                        enum=_parse_enum(fdef.get("valid")),
                    ))
                curr_off = _parse_int(r.get("curr_offset"))
                base = RegisterSpec(
                    name=r.get("name", "?"), offset=offset,
                    abs_address=_parse_int(r.get("abs_address")) or 0,
                    reset=_parse_int(r.get("reset")), access=r.get("access", ""),
                    dual_ranked=bool(r.get("dual_ranked", False)),
                    curr_offset=curr_off, fields=fields, span=span,
                )
                specs = _expand_array(base, r.get("array"))
                if specs is None:
                    bad_array.append(f"{name}.{base.name}")
                    specs = [base]
                for spec in specs:
                    hold(1 + len(spec.fields) + spec.span * (1 + spec.dual_ranked),
                         [spec.name] + [f.name for f in spec.fields])
                    regs.append(spec)
                    for k in range(spec.span):
                        nxt[spec.offset + k] = spec
                    if spec.dual_ranked:
                        cbase = (spec.curr_offset if spec.curr_offset is not None
                                 else spec.offset + CURR_RANK_OFFSET)
                        for k in range(spec.span):
                            cur[cbase + k] = spec
            rm.blocks[name] = regs
            rm._by_next[name] = nxt
            rm._by_curr[name] = cur
        if not rm.blocks:
            raise ValueError(f"{src}: no block of registers (a name and a list of registers)")
        for items, what in (
                (bad_block, "block(s) without a name and a list of registers skipped"),
                (not_object, "register(s) or field(s) that are not an object skipped"),
                (no_offset, "register(s) with an offset that is neither a number nor a range "
                            "skipped"),
                (bad_bits, "field(s) with an unreadable bits spec skipped"),
                (bad_array, "array row(s) of an unknown kind or index kept as one register"),
                (wrong_kind, "value(s) of another kind than the key holds read as its "
                             "default")):
            if items:
                more = f", and {len(items) - 3} more" if len(items) > 3 else ""
                import_notes.warn(src, f"{len(items)} {what}: {', '.join(items[:3])}{more}")
        return rm

    @classmethod
    def default(cls) -> "RegisterMap":
        """The start-up register map, resolved at the first call and cached: the file
        `$SWI3S_REGISTERS` names (`~` expanded) when it is a readable register map, else the
        bundled data/registers.json. Resolving reports nothing; `default_notes` holds what
        it found."""
        if _DEFAULT is None:
            _resolve_default()
        assert _DEFAULT is not None
        return _DEFAULT[0]

    @staticmethod
    def default_notes() -> Tuple[str, ...]:
        """What resolving the start-up register map found: one note when `$SWI3S_REGISTERS`
        names no readable register map, and the notes on a damaged block or row of the
        map used. The front ends show them; a capture's notes never carry them."""
        if _DEFAULT is None:
            _resolve_default()
        assert _DEFAULT is not None
        return _DEFAULT[1]

    def resolve(self, address: int) -> Optional[ResolveResult]:
        """Resolve a 32-bit (within-device) address to its register + rank."""
        if SLC_BASE <= address < SLC_BASE + DP_STRIDE:
            return self._resolve_in_block("SLC", address - SLC_BASE)
        if CDS_BASE <= address < CDS_BASE + CDS_BLOCK_SIZE:
            return self._resolve_in_block("CDS", address - CDS_BASE)
        for name, base in (("PHY1", PHY1_BASE), ("PHY2", PHY2_BASE), ("PHY3", PHY3_BASE)):
            if base <= address < base + DP_STRIDE:
                return self._resolve_in_block(name, address - base)
        if DP_BASE <= address < DP_BASE + DP_STRIDE * 32:
            dp = (address - DP_BASE) // DP_STRIDE
            off = (address - DP_BASE) % DP_STRIDE
            res = self._resolve_in_block("DP", off)
            if res:
                res.dp_index = dp
            return res
        return None

    def read_only(self, address: int) -> bool:
        """Whether a write to `address` changes nothing because the byte is read-only: a
        single-ranked register of access RO (every field RO), or an address in the CDS
        block's _CURR window (offsets 0xC0-0xFF), whose aliases are Dual-CURR-RO. Such a
        write is a programming error, as C++ CRegisterModel::IsReadOnly flags it."""
        if CDS_CURR_BASE <= address < CDS_BASE + CDS_BLOCK_SIZE:
            return True
        res = self.resolve(address)
        return res is not None and res.rank == "single" and res.register.access == "RO"

    def rw1c_mask(self, address: int) -> int:
        """The write-1-to-clear bits of the single-ranked register at `address`: the fields
        of access RW1C, 0 when it has none."""
        res = self.resolve(address)
        if res is None or res.rank != "single":
            return 0
        mask = 0
        for f in res.register.fields:
            if f.access == "RW1C":
                mask |= f.mask
        return mask & 0xFF

    def _resolve_in_block(self, block: str, offset: int) -> Optional[ResolveResult]:
        nxt = self._by_next.get(block, {})
        cur = self._by_curr.get(block, {})
        if offset in nxt:
            spec = nxt[offset]
            return ResolveResult(block, spec, None,
                                 "NEXT" if spec.dual_ranked else "single")
        if offset in cur:
            return ResolveResult(block, cur[offset], None, "CURR")
        return None

    def field_summary(self, address: int, byte_value: int) -> str:
        """'NumColumns=3' style summary for a written byte (for command tables)."""
        res = self.resolve(address)
        if not res:
            return ""
        parts = [f"{n}={f.value_label(v)}" for n, v, f in res.register.decode(byte_value)
                 if not n.lower().startswith("reserved")]
        label = res.register.name
        if res.dp_index is not None:
            label = f"DP{res.dp_index}.{label}"
        return f"{label}: " + ", ".join(parts) if parts else label


@dataclass
class _Cell:
    value: int
    provenance: Provenance


class DeviceRegisterFile:
    """Per-device register state with provenance, for the register-map view.

    Reset values are LAZY: an address that was never written resolves its reset
    byte from the spec on read (provenance DEFAULT). Only explicitly set
    addresses are stored, so this scales across 32 data ports x 12 devices.

    Dual-ranked registers are modelled with the hardware's two ranks: a WriteA32 to
    the _NEXT alias updates the **_NEXT** value (staged); a confirmed Commit whose
    device mask includes this device and whose commit-group mask intersects the
    register's group copies _NEXT -> **_CURR** (live). A WriteA32 to the _CURR alias
    sets both ranks at once (Dual-Curr-is-RW, "Register Access Type" table), except where the
    _CURR alias is read-only (CDS, Dual-CURR-RO), whose writes have no effect. The view shows
    both.
    Single-ranked registers apply immediately (stored as _NEXT, with no separate _CURR).
    """

    def __init__(self, rmap: RegisterMap, device: int, pmap=None):
        self.rmap = rmap
        self.device = device
        # Optional per-device peripheral (vendor) register map for addresses in
        # device-defined space — duck-typed: any object with resolve(addr) ->
        # spec-with-reset_byte(). Lets unwritten vendor registers show their reset.
        self.pmap = pmap
        self._cells: Dict[int, _Cell] = {}      # NEXT/staged (or single-ranked) by addr
        self._curr: Dict[int, _Cell] = {}       # committed _CURR by NEXT-base addr

    def _reset_byte(self, address: int) -> int:
        res = self.rmap.resolve(address)
        if res:
            return res.register.reset_byte()
        if self.pmap is not None:
            preg = self.pmap.resolve(address)
            if preg is not None:
                return preg.reset_byte()
        return 0

    def _set(self, address: int, value: int, prov: Provenance) -> None:
        self._cells[address] = _Cell(value & 0xFF, prov)

    def apply_write(self, address: int, data: bytes,
                    prov: Provenance = Provenance.WRITTEN) -> List[int]:
        """Apply a WriteA32: consecutive bytes from `address`, as C++
        CRegisterModel::applyWrite does. A byte at a dual-ranked register's _NEXT alias stages
        there and reaches _CURR via commit(). A byte at its _CURR alias sets _CURR and _NEXT
        both, by the _NEXT-base address, with no Commit (Dual-Curr-is-RW, "Register Access
        Type" table). A byte at a read-only address (`RegisterMap.read_only`: an RO register
        or a Dual-CURR-RO _CURR alias) changes nothing. An RW1C bit written 1 clears and
        written 0 keeps its value; the register's other bits take the written byte.

        Returns the read-only addresses the write covered: each is a programming error."""
        read_only: List[int] = []
        for i, b in enumerate(data):
            addr = address + i
            if self.rmap.read_only(addr):
                read_only.append(addr)
                continue
            base = self._next_base_of_curr(addr)
            if base is None:
                rw1c = self.rmap.rw1c_mask(addr)
                if rw1c:
                    b = (self.value(addr) & rw1c & ~int(b)) | (int(b) & ~rw1c)
                self._set(addr, int(b), prov)
            else:
                self._set(base, int(b), prov)
                self._curr[base] = _Cell(int(b) & 0xFF, prov)
        return read_only

    def _next_base_of_curr(self, address: int) -> Optional[int]:
        """The _NEXT-base address of the dual-ranked register whose _CURR alias holds
        `address`, or None when `address` is not a _CURR alias."""
        res = self.rmap.resolve(address)
        if res is None or not res.register.dual_ranked or res.rank != "CURR":
            return None
        spec = res.register
        return address - (spec.curr_offset - spec.offset
                          if spec.curr_offset is not None else CURR_RANK_OFFSET)

    def apply_read(self, address: int, data: bytes) -> None:
        """Apply a Read's returned bytes: the device reported its live value for
        `address`+, recorded with READ provenance (revealed via a read, distinct
        from a WRITTEN bus write). Rank-aware: a read of a dual-ranked register's
        _NEXT alias reveals the staged value and updates _NEXT; a read of its _CURR
        alias reveals the committed value and updates _CURR; single-ranked reads
        update the one value. (A _NEXT read does NOT touch _CURR.)"""
        for i, b in enumerate(data):
            addr = address + i
            b = int(b) & 0xFF
            base = self._next_base_of_curr(addr)
            if base is not None:
                self._curr[base] = _Cell(b, Provenance.READ)
            else:
                self._set(addr, b, Provenance.READ)

    def _dp_commit_group(self, dp_index: int) -> int:
        """The data port's CommitGroupMemb mask (single-ranked, reset 0b0001=CG0)."""
        addr = DP_BASE + dp_index * DP_STRIDE + DP_COMMIT_GROUP_OFFSET
        c = self._cells.get(addr)
        if c is not None:
            return c.value & 0xFF
        return self._reset_byte(addr) or 0x01

    def commit(self, group_mask: int) -> None:
        """Promote staged _NEXT values to _CURR for dual-ranked registers whose
        commit group intersects `group_mask`. SLC/CDS/PHY dual-ranked registers
        are Commit Group 0; each data port commits iff its CommitGroupMemb mask
        intersects the group mask (Section 9.1.10.4)."""
        for addr, cell in list(self._cells.items()):
            res = self.rmap.resolve(addr)
            if res is None or not res.register.dual_ranked or res.rank != "NEXT":
                continue
            if res.dp_index is not None:
                memb = self._dp_commit_group(res.dp_index)
            else:
                memb = 0x01                       # SLC/CDS/PHY dual-ranked = CG0
            if memb & group_mask:
                self._curr[addr] = _Cell(cell.value, cell.provenance)

    def seed(self, address: int, cur: int, has_cur: bool, cur_prov: Provenance,
             next_val: int, has_next: bool, next_prov: Provenance) -> None:
        """Seed this file from the C++ decode authority's register snapshot for one
        address (see swi3score.registers_from_commands / CRegisterModel::Snapshot).
        A dual-ranked register's NEXT display value is its _NEXT register's value (the last
        value written or read there, which a commit leaves in place), and stays at the reset
        value while the snapshot has none: a change to _CURR alone does not reach it. The
        _CURR bank is set only for dual-ranked registers that have a committed value; a
        single-ranked register's one value shows in the NEXT display too. Each rank carries
        its own provenance from the authority (WRITTEN vs READ vs, for a what-if, UI), so a
        read-revealed value shows as a Bus Read in the map. Used instead of the Python
        write/commit/read replay so register values AND provenance come from the same model
        as the grid and audio."""
        res = self.rmap.resolve(address)
        dual = bool(res and res.register.dual_ranked)
        if has_next:
            self._cells[address] = _Cell(int(next_val) & 0xFF, next_prov)
        elif has_cur and not dual:
            self._cells[address] = _Cell(int(cur) & 0xFF, cur_prov)
        if dual and has_cur:
            self._curr[address] = _Cell(int(cur) & 0xFF, cur_prov)

    def get(self, address: int) -> _Cell:
        c = self._cells.get(address)
        return c if c else _Cell(self._reset_byte(address), Provenance.DEFAULT)

    def value(self, address: int) -> int:
        """The register byte at `address`: its set value, else its reset byte (0 when the
        address has no register)."""
        c = self._cells.get(address)
        return c.value if c else self._reset_byte(address)

    def provenance(self, address: int) -> Provenance:
        c = self._cells.get(address)
        return c.provenance if c else Provenance.DEFAULT

    def curr_value(self, next_address: int) -> int:
        """Committed (_CURR) value for a dual-ranked register, by its _NEXT-base
        address. Falls back to the reset byte if nothing has been committed yet."""
        c = self._curr.get(next_address)
        return c.value if c else self._reset_byte(next_address)

    def curr_provenance(self, next_address: int) -> Provenance:
        """Provenance of the committed (_CURR) value: DEFAULT until a commit has
        promoted a staged write into it."""
        c = self._curr.get(next_address)
        return c.provenance if c else Provenance.DEFAULT

    def items(self):
        """(address, value) for every register with a stored byte, whatever its
        provenance (written, read, UI)."""
        return [(addr, cell.value) for addr, cell in self._cells.items()]



def selects_one_device(device_mask: int) -> bool:
    """True when `device_mask` selects exactly one of the DEVICE_COUNT devices: the
    only WriteA32 the register model applies (Section 8.1.2.2)."""
    return bin(int(device_mask) & ((1 << DEVICE_COUNT) - 1)).count("1") == 1


def commit_takes_effect(cmd) -> bool:
    """True for a commit that commits: confirmed, with no Row_Delay the decode rejected
    (`row_delay_error`, a Row_Delay outside 14..15), which leaves the command with no
    effect anywhere (Section 9.1.13)."""
    return bool(cmd.get("is_commit") and cmd.get("commit_confirmed")
                and not cmd.get("row_delay_error"))


def apply_commands(rmap: RegisterMap, commands, up_to_sample: Optional[int] = None,
                   peripheral_maps: Optional[Dict[int, "object"]] = None) -> Dict[int, DeviceRegisterFile]:
    """Build per-device register files by replaying CRC-valid WriteA32 and Commit
    commands in order. A WriteA32 stages dual-ranked values at _NEXT (single-ranked
    apply immediately); a CONFIRMED Commit promotes _NEXT -> _CURR for the targeted
    devices and commit groups (so the view shows what the bus has actually committed
    vs what is merely staged). A CRC-valid Read's returned data also populates the
    addressed register(s) — a read reveals the live device value, so it fills in the
    map just like a write snooped from the bus. The target of a write/commit/read is
    each set bit of its device mask. A WriteA32 is applied only when its mask selects
    exactly one device (Section 8.1.2.2), as in C++ CRegisterModel::OnCommand; a Commit
    or a read applies to every device its mask selects, and a zero mask selects none.
    If `up_to_sample` is given, only commands started at or before it are applied — the
    register state as-of a time cursor.

    `peripheral_maps` optionally maps a device number to its vendor register map, so
    addresses in device-defined space resolve their reset/fields per device.

    NOTE: this pure-Python replay is a TEST ORACLE / offline helper. The live
    as-of-cursor register view uses the C++ authority instead
    (Session.register_files_at -> registers_from_commands), which defers a confirmed
    sync-point commit to its SSP (Row_Delay rows later) rather than its start_sample.
    So the `up_to_sample` filter here is deliberately simpler than the view's timing.
    """
    files: Dict[int, DeviceRegisterFile] = {}
    pmaps = peripheral_maps or {}

    def file_for(dev: int) -> DeviceRegisterFile:
        return files.setdefault(dev, DeviceRegisterFile(rmap, dev, pmaps.get(dev)))

    for c in commands:
        if up_to_sample is not None and c.get("start_sample", 0) > up_to_sample:
            continue
        mask = c.get("device_mask", 0)
        if c.get("command") == "WriteA32" and c.get("crc_valid") and c.get("has_address"):
            if selects_one_device(mask):
                file_for((mask & -mask).bit_length() - 1).apply_write(c["address"], c["data"])
        elif commit_takes_effect(c):
            group_mask = int(c.get("group_mask", 0))
            # Only the devices the mask selects commit; a zero mask selects none
            # (Section 8.1.1.5.1, "Commit Phase for SSCR and DSCR Commands" table), as in
            # C++ CRegisterModel::Commit.
            targets = [d for d in range(DEVICE_COUNT) if mask & (1 << d)]
            for dev in targets:
                file_for(dev).commit(group_mask)
        elif (c.get("has_read_data") and c.get("read_data_crc_valid")
              and c.get("has_address")):
            # Read-back: the device returned its live value for this address range.
            read_data = c.get("read_data") or b""
            if read_data:
                for dev in range(DEVICE_COUNT):
                    if mask & (1 << dev):
                        file_for(dev).apply_read(c["address"], read_data)
    return files


# (the start-up register map, the notes resolving it gave), once resolved.
_DEFAULT: Optional[Tuple[RegisterMap, Tuple[str, ...]]] = None


def _resolve_default() -> None:
    global _DEFAULT
    from .. import import_notes
    from ..untrusted import clipped, quoted
    env = os.environ.get("SWI3S_REGISTERS")
    rmap: Optional[RegisterMap] = None
    notes: List[str] = []
    if env:
        with import_notes.collect() as found:
            try:
                rmap = RegisterMap.load(os.path.expanduser(env))
            except (OSError, ValueError) as exc:
                notes.append(f"$SWI3S_REGISTERS names {quoted(env)}, which is not a readable "
                             f"register map ({clipped(str(exc))}); the bundled register map "
                             "is used.")
        notes += [f"$SWI3S_REGISTERS ({n.source}): {n.message}" for n in found]
    if rmap is None:
        path = data_file("data/registers.json")
        if path is None:
            raise FileNotFoundError("the bundled register map, data/registers.json, is not "
                                    "where the app was installed")
        with import_notes.collect():
            rmap = RegisterMap.load(path)
    _DEFAULT = (rmap, tuple(notes))
