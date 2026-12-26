"""Imposing a Visualizer config CSV on an open Session.

A capture that begins after the setup commit has no WriteA32 or commit on the wire, so its
port geometry cannot be snooped. `ConfigCsvImporter.apply` re-decodes the Session with the
CSV as the decode's configuration and seeds the bus grid and the register map from it
(Provenance.CSV).

An imposed config CSV, global or on one region, is a `ConfigCsvSource`: the text the decode
reads, made from the file the user named. Its rules:

- the decode's text, the register baseline's text and the persisted path of one CSV belong to
  one `ConfigCsvSource`;
- every re-decode reads every imposed CSV again through `ConfigCsvSource.current`: a
  current-format file whose text changed is decoded as it now reads; one that no longer reads
  is decoded as it was read at import; an older-format file is decoded as upgraded at import;
- a re-decode whose file text, or whether the file reads, differs from what the previous
  decode found carries one `CsvChange`, its notes given for a decode that is kept
  (`Session._warn_csv_changes`); a re-decode that finds what the previous one found carries
  none;
- no import, re-decode, fork, adopt or close creates or removes a file;
- a region import reads its file before anything is stored, and refuses what a global import
  refuses.

The Session keeps the global CSV in `_csv` and the baseline in `_csv_seed_key`, `_csv_replay`,
`_csv_snap` and `_csv_base`, attributes its re-decode and its rollback
(`Session._undone_on_failure`) cover, and the path in `source["config_csv"]`.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, replace
from typing import List, Optional, Tuple

import swi3score

from . import import_notes, untrusted


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class CsvChange:
    """What a re-decode found changed in the imposed CSV at `path`: its import notes, the
    change first."""
    path: str
    notes: Tuple[str, ...]


@dataclass(frozen=True)
class UnreadCsv:
    """A region config CSV a reopen could not read: its path stays listed on its region
    (`Session.csv_sections`, persisted and removable) and it decodes nothing."""


def read_reason(exc: BaseException) -> str:
    """Why a config CSV did not read, as every note about it says it."""
    return untrusted.clipped(exc.strerror if isinstance(exc, OSError) and exc.strerror
                             else str(exc))


@dataclass(frozen=True)
class ConfigCsvSource:
    """A config CSV imposed on a Session: `text`, the current-format text its decode reads;
    `path`, the file as the user named it, which the source descriptor persists; `found`,
    what the last read of the file found: (digest of its text, "") or ("", the reason it did
    not read); `upgraded`, whether `text` is an older format's upgrade, made once at
    import; `imported`, the text read at import, which a file that no longer reads decodes."""
    path: str
    text: str
    found: Tuple[str, str]
    upgraded: bool
    imported: str

    @classmethod
    def read(cls, path) -> "ConfigCsvSource":
        """The CSV at `path` (text, bytes or a path-like, held as text: `os.fsdecode`) read as
        an import reads it: its text
        (`visualizer_csv.read_config_text`), upgraded when it is an older format
        (`to_current_text`), and what the core's reader does not take as written
        (`report_csv_warnings`), each note reported under the file's name. OSError when it
        cannot be read; ValueError naming the file when it is too large or does not
        upgrade."""
        from .ingest import visualizer_csv
        path = os.fsdecode(path)
        name = import_notes.source_name(path)
        raw = visualizer_csv.read_config_text(path, name)
        try:
            text = visualizer_csv.to_current_text(raw, name)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from None
        visualizer_csv.report_csv_warnings(text, name)
        return cls(path, text, (_digest(raw), ""), text != raw, text)

    def current(self) -> Tuple["ConfigCsvSource", Optional[CsvChange]]:
        """The source a re-decode reads, and what changed: None when the file reads as the
        last read found it (`found`). A current-format file whose text changed is read again
        as an import reads it, its notes kept in the change; a file that no longer reads is
        decoded as read at import (`imported`); an older-format one that changed keeps its
        upgrade made at import. Reports nothing."""
        from .model import config_csv
        name = import_notes.source_name(self.path)
        try:
            raw, _notes = config_csv.read_config_file(self.path, source=name)
        except (OSError, ValueError) as exc:
            return self._unread(read_reason(exc))
        found = (_digest(raw), "")
        if found == self.found:
            return self, None
        if self.upgraded:
            return replace(self, found=found), CsvChange(self.path, (
                "changed on disk; an older-format config is decoded as it was upgraded at "
                "import; import it again to use the edit.",))
        try:
            with import_notes.collect() as notes:
                new = ConfigCsvSource.read(self.path)
        except (OSError, ValueError) as exc:
            return self._unread(read_reason(exc))
        return replace(new, imported=self.imported), CsvChange(self.path, (
            "changed on disk since it was imported; decoded as it now is.",
            *(n.message for n in notes)))

    def _unread(self, reason: str) -> Tuple["ConfigCsvSource", Optional[CsvChange]]:
        found = ("", reason)
        if found == self.found:
            return self, None
        return replace(self, text=self.imported, found=found), CsvChange(self.path, (
            f"can no longer be read ({reason}); decoded as read at import.",))


class ConfigCsvImporter:
    """The global config CSV of one Session: applying it, removing it, and the grid and
    register baseline it encodes."""

    def __init__(self, session) -> None:
        self.session = session

    @staticmethod
    def column_count(text: str) -> int:
        """The column count the decode frames config-CSV `text` in
        (swi3score.ConfigRead.column_count: its NumColumns_REG + 1, clamped as the decode
        clamps it), or 0 when its NumColumns_REG cell is no number."""
        from .model import config_csv
        read = config_csv.read_config(text, source="")
        cells = [c for c in read.cells if c[1] == "NumColumns_REG"]
        if not cells or cells[-1][5] not in ("as_written", "out_of_domain"):
            return 0
        return int(read.column_count)

    @staticmethod
    def writes_replay(seed) -> List[dict]:
        """A config CSV's (device, address, value) triples as a WriteA32 + confirmed-commit
        replay, for the C++ register authority the grid and the register map use
        (registers_from_commands / grid_from_commands); it reproduces grid_from_config and
        registers_from_config of the CSV's text. The trailing commit promotes the staged _NEXT writes, which a
        write alone only stages. The decode seeds a whole CSV's sections by the same replay
        (Decoder.h, modelFromConfig). Empty for an empty seed."""
        replay: List[dict] = [
            {"is_write": True, "device_mask": 1 << int(d), "address": int(a),
             "data": bytes([int(v) & 0xFF])} for d, a, v in seed]
        if replay:
            devices = 0
            for d, _a, _v in seed:
                devices |= 1 << int(d)
            replay.append({"is_commit": True, "commit_confirmed": True, "group_mask": 0xFFFF,
                           "device_mask": devices})
        return replay

    def reload_seed(self) -> None:
        """(Re)build the Session's CSV baseline from its applied config CSV: `_csv_replay`,
        the write + commit replay; `_csv_base`, the register model it leaves, which the bus
        grid replays the wire's commands on; and `_csv_snap`, the register snapshot seeded as
        Provenance.CSV. All are empty (None for `_csv_base`) when no CSV is applied.
        Memoized on the CSV's text (`_csv_seed_key`), so a re-decode that leaves the CSV alone
        does not parse it again."""
        s = self.session
        key = (s._config_text,)
        if key == getattr(s, "_csv_seed_key", None):
            return
        seed = swi3score.registers_from_config(key[0]) if key[0] else []
        s._csv_replay = self.writes_replay(seed)
        s._csv_snap = (swi3score.registers_from_commands(s._csv_replay)
                       if s._csv_replay else [])
        # The register model after the CSV replay, which grid_cells / grid_cells_at
        # continue from (grid_from_commands base=) instead of replaying the CSV each call.
        s._csv_base = (swi3score.ReplayCheckpoint(s._csv_replay)
                       if s._csv_replay else None)
        s._csv_seed_key = key

    def apply(self, path: Optional[str]) -> None:
        """Impose the config CSV at `path` and re-decode; None or "" removes it. The
        re-decode derives the SSP again under Auto (Session._ssp_anchor_moved), since the CSV
        is what gives a partial capture its port geometry. A CSV that does not read, or a
        decode that fails or is stopped, leaves the Session, its decode and its source
        descriptor as they were."""
        s = self.session
        with s._framing_warning_after():
            with s._undone_on_failure(whole=True):
                self._set(path)

    def _set(self, path: Optional[str]) -> None:
        """Write the CSV inputs for `path` (`ConfigCsvSource.read`, read now) and
        re-decode."""
        s = self.session
        if path:
            s._csv = ConfigCsvSource.read(path)
            s.source["config_csv"] = s._csv.path
        else:
            s.source.pop("config_csv", None)
            s._csv = None
        s._csv_seed_key = None
        s._redecode()
