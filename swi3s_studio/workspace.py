"""Workspace (session) save/load.

A workspace is a small JSON sidecar that records how to reconstruct an analysis:
for each Link, the capture *source* (demo parameters or a Saleae clock/data file pair)
and its decode inputs (what-if register overlay, device settings), plus the user's
view state — bookmarks, the cursor, the mode.
The decoded results themselves are not stored; they are re-derived by re-running
the decode on load (fast, and keeps workspaces tiny + portable).
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields, replace
from functools import partial
from typing import Any, Dict, List, Optional, Tuple

from . import import_notes, paths, untrusted
from .fsutil import write_whole
from .session import CSV_SECTION_KEY, DECODE_INPUT_DOMAINS, Session
from .untrusted import clipped, repeats, shown

# The format a save writes: per-Link state in `links` (one entry per Link, each with its
# source and time offset) and bookmarks that carry the Link they are on. A file of version 3
# or lower reads as one Link at offset 0, and a bookmark list of bare samples reads as the
# pairs A1, A2, ...
WORKSPACE_VERSION = 4

# The per-Link keys a file of version 3 or lower holds at its top level.
_LINK_KEYS = ("overlay", "device_regmaps", "device_names", "device_hub_depths",
              "device_scramblers")


@dataclass
class LinkSpec:
    """How to rebuild ONE Link: its capture source, its decode inputs and its name/offset."""
    source: dict                                   # {"type": "demo"|"saleae_binary", ...}
    name: str = "Link 1"
    offset_ps: int = 0                             # this Link's sample 0 in global time
    overlay: List[list] = field(default_factory=list)   # what-if register overrides,
    #                                    [[section, device, address, value], ...]
    # Per-device peripheral register maps, embedded as normalized JSON keyed by
    # device number (as a string for JSON). Self-contained so a shared workspace
    # carries its vendor maps — no external regmap file needed on reload.
    device_regmaps: dict = field(default_factory=dict)
    # Per-device display names {str(device): name} and hub depths
    # {str(device): 0..5}. Hub depth feeds the decoder (responses delayed 2 rows
    # per level), so it is re-applied on load.
    device_names: dict = field(default_factory=dict)
    device_hub_depths: dict = field(default_factory=dict)
    # Per-(device, dp) scrambler overrides as [device, dp, on] triples (tuple keys
    # aren't JSON-able). Like hub depths, this is a DECODE input — it changes the
    # reconstructed audio — so it must be restored on reopen or the audio silently
    # re-decodes with the snooped/CSV scrambler state.
    device_scramblers: list = field(default_factory=list)
    # Per-stream line colours picked in the Audio pane, per theme, as
    # [device, dp, "dark"|"light", "#rrggbb"] (line_style.overrides_to_json). A view
    # preference, not a decode input; optional, a Link without it reads as empty.
    stream_colors: list = field(default_factory=list)
    # Per-stream Filter & Gain as [device, dp, {"highpass_hz", "gain_db",
    # "allow_clipping", "dc_block"}] (StreamProcessing.to_json). Changes what the waveform,
    # playback and export carry but not the decode; optional, a Link without it reads as
    # empty.
    stream_processing: list = field(default_factory=list)
    # Streams the Audio pane draws evenly spaced rather than at their transport times, as
    # [device, dp]; optional, a Link without it reads as empty.
    even_timing: list = field(default_factory=list)
    # The Link's own view (ui/view_state.py dicts): its Commands filter and column widths,
    # and its Audio and Capture panes' channels, zoom and toggles; optional, a Link without
    # it reads as empty.
    view: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d, source: str = "", index: int = 0) -> "LinkSpec":
        """Read one saved Link. A key it does not know, a value of the wrong type and a row
        that does not read are left out and reported through import_notes under `source`
        (the workspace file's name)."""
        if not isinstance(d, dict) or not isinstance(d.get("source"), dict):
            raise ValueError("not a valid workspace file (a Link is missing its 'source')")
        default_name = f"Link {index + 1}"
        saved_name = d.get("name", default_name)
        name_reads = isinstance(saved_name, str) and bool(saved_name.strip())
        name = saved_name if name_reads else default_name
        lead = link_lead(index, name)

        def note(msg: str) -> None:
            import_notes.warn(source, f"{lead}: {msg}")

        if not name_reads:
            note(f"its saved name is not text or is blank; {default_name} is used")

        unknown = sorted(str(k) for k in d if k not in _LINK_FIELDS)
        if unknown:
            note(f"{_plural(len(unknown), 'saved setting')} this version does not read, "
                 f"ignored: {import_notes.names_listed(unknown)}")
        got: Dict[str, Any] = {}
        for key, kind in _LINK_SHAPES.items():
            if key not in d:
                continue
            v = d[key]
            if not isinstance(v, kind):
                note(f"'{key}' is not a {'list' if kind is list else 'mapping'}; not read")
                continue
            got[key] = v
        for key, read, what, form in _ROW_LISTS:
            rows, bad = _rows(got.get(key, []), read)
            if bad:
                note(f"{_plural(bad, what)} not read (not {form})")
            got[key] = rows
        for key, what, check, why in (
                ("device_names", "device name", lambda v: isinstance(v, str), "is not text"),
                ("device_hub_depths", "hub depth", lambda v: _hub_depth(v) is not None,
                 f"is not {_span('hub_depth')}"),
                ("device_regmaps", "register map", lambda v: isinstance(v, dict),
                 "is not a map")):
            mapping = got.get(key, {})
            kept, dropped = {}, 0
            # A key the file names twice is collapsed by the parse, which counts it.
            repeated = sum(1 for k in repeats(mapping) if _device(k) is not None)
            for k, v in mapping.items():
                dev = _device(k)
                if dev is None or not check(v):
                    dropped += 1
                    continue
                if str(dev) in kept:
                    repeated += 1
                kept[str(dev)] = _hub_depth(v) if key == "device_hub_depths" else v
            if dropped:
                note(f"{_plural(dropped, what)} not read: the device is not "
                     f"{_span('device')} or the value {why}")
            if repeated:
                note(f"{_plural(repeated, what)} for a device named twice not read; "
                     f"the last is used")
            got[key] = kept
        view = d.get("view")
        if view is not None and not isinstance(view, dict):
            note("its saved view is not a mapping; not read")
        saved_offset = d.get("offset_ps", 0)
        offset = untrusted.whole(saved_offset, -_MAX_OFFSET_PS, _MAX_OFFSET_PS)
        if offset is None:
            outside = untrusted.whole(saved_offset) is not None \
                or saved_offset in (float("inf"), float("-inf"))
            note(f"its saved time offset is outside ±{_MAX_OFFSET_PS} ps; 0 is used" if outside
                 else "its saved time offset is not a whole number; 0 is used")
            offset = 0
        return cls(source=d["source"], name=name,
                   offset_ps=offset,
                   overlay=got["overlay"],
                   device_regmaps=got["device_regmaps"],
                   device_names=got["device_names"],
                   device_hub_depths=got["device_hub_depths"],
                   device_scramblers=got["device_scramblers"],
                   stream_colors=got["stream_colors"],
                   stream_processing=got["stream_processing"],
                   even_timing=got["even_timing"],
                   view=_dict_or_empty(view))


def link_lead(index: int, name: str) -> str:
    """How a note names the Link at `index` (0-based) called `name`: "Link 2 (Amp)", or
    "Link 2" alone when `name` is that position's default name."""
    default = f"Link {index + 1}"
    return default if name == default else f"{default} ({clipped(name)})"


# What LinkSpec.from_dict checks a saved Link's values against.
_LINK_SHAPES = {"overlay": list, "device_regmaps": dict, "device_names": dict,
                "device_hub_depths": dict, "device_scramblers": list, "stream_colors": list,
                "stream_processing": list, "even_timing": list}


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'s' if n != 1 else ''}"


def _was(n: int) -> str:
    """The verb for `n` things: "was" for one, else "were"."""
    return "was" if n == 1 else "were"


# The largest workspace file read or written, in characters: register maps are its large part.
MAX_WORKSPACE_CHARS = 64 << 20
# The most Links a workspace opens: each is a decode and a set of panes.
MAX_WORKSPACE_LINKS = 64
_INDENT = 2                      # the indent of a saved workspace's text
_MAX_SAMPLE = 2 ** 63 - 1        # the cursor signal carries a signed 64-bit sample
_MAX_BOOKMARK_INDEX = 2 ** 31 - 1
_MAX_OFFSET_PS = 2 ** 63 - 1     # a Link's time offset is a signed 64-bit count of ps


def _domain(name: str):
    """The reader of a whole number in DECODE_INPUT_DOMAINS[`name`]."""
    return partial(untrusted.whole, lo=DECODE_INPUT_DOMAINS[name][0],
                   hi=DECODE_INPUT_DOMAINS[name][1])


def _span(name: str) -> str:
    lo, hi = DECODE_INPUT_DOMAINS[name]
    return f"{lo}..{hi}"


_sample = partial(untrusted.whole, lo=0, hi=_MAX_SAMPLE)
_hub_depth = _domain("hub_depth")


def _kept(v):
    """An entry kept as saved, for its owner's reader (line_style, StreamProcessing)."""
    return v


def _device(k) -> Optional[int]:
    """A device-keyed mapping's key as a device, or None. A key is the device's decimal text
    with no sign, space, separator or leading zero (a JSON object key is text), or a whole
    number."""
    lo, hi = DECODE_INPUT_DOMAINS["device"]
    if isinstance(k, str):
        return untrusted.whole_text(k, lo, hi)
    return untrusted.whole(k, lo, hi)


def _keyed(*rest):
    """The reader of a stream row [device, data port, *rest]: the device (the Manager, -1,
    included) and the data port are read as decode inputs, the other entries by `rest`."""
    return lambda v: untrusted.row(v, _domain("scrambler_device"), _domain("port"), *rest)


# The row lists a Link holds: (key, row reader, what a row is, the form a row must have).
_ROW_LISTS = (
    ("overlay", lambda v: untrusted.row(v, _domain("section"), _domain("device"),
                                        _domain("address"), _domain("value")),
     "register override", f"[region, device {_span('device')}, 32-bit address, value "
                          f"{_span('value')}] whole numbers"),
    ("device_scramblers", _keyed(untrusted.flag), "scrambler override",
     f"[device {_span('scrambler_device')}, data port, true/false]"),
    ("even_timing", _keyed(), "Evenly Spaced stream",
     f"[device {_span('scrambler_device')}, data port]"),
    ("stream_colors", _keyed(_kept, _kept), "stream colour",
     f"[device {_span('scrambler_device')}, data port, theme, colour]"),
    ("stream_processing", _keyed(_kept), "Filter & Gain setting",
     f"[device {_span('scrambler_device')}, data port, settings]"),
)


def _rows(rows: list, read) -> Tuple[list, int]:
    """(each row as `read` gives it, for the rows it reads; how many it did not)."""
    kept = [r for r in (read(x) for x in rows) if r is not None]
    return kept, len(rows) - len(kept)


def _dict_or_empty(v) -> dict:
    return v if isinstance(v, dict) else {}


def _note_repeats(with_repeats: List[untrusted.Parsed], source: str) -> None:
    """One note for the keys named twice that no more specific note named."""
    keys = sorted({str(k) for m in with_repeats if not m.reported for k in m.repeated})
    n = sum(len(m.repeated) for m in with_repeats if not m.reported)
    if n:
        shown = import_notes.names_listed(keys)
        import_notes.warn(source, f"{_plural(n, 'saved setting')} named twice in one place; "
                                  f"the last of each is used: {shown}")


@dataclass
class Workspace:
    links: List[LinkSpec]                          # one per Link, in LinkSet order
    active_link: int = 0
    bookmarks: List = field(default_factory=list)      # paired bookmarks:
    #   [{"sample":int,"group":"A","index":1,"label":"","link":0}, ...]  (a bare [int] reads too)
    cursor: int = 0                                # in the ACTIVE Link's samples
    mode: str = "Analysis"                         # active macro-mode on save
    authoring: Optional[dict] = None               # BusConfig.to_dict() (Visualization mode)
    timing: Optional[dict] = None                  # TimingView inputs (Timing mode)
    # Window-wide view state, re-applied after the decode; a Link's own view is on its
    # LinkSpec. The keys, by writer (MainWindow):
    #   save_workspace: Bus Grid and Raw Capture prefs {tx_map, tx_persist, grid_rows,
    #     tx_start_row}; a saved `show_clock` is read as the Hide Clock default for a Link
    #     whose capture view has none
    #   _link_view_prefs: the multi-Link layout, present only with two or more Links
    #     {pane_links, commands_all, bottom_all, timeline_height}
    #   _window_view_state: {window (geometry, docks, bottom_settle), timeline_ps,
    #     commands_header, samples, registers, statistics, timing_pane, and with
    #     All Links Commands on, all_links_commands}
    # A new key is named once across these writers.
    view: dict = field(default_factory=dict)
    version: int = WORKSPACE_VERSION

    @classmethod
    def single(cls, source: dict, **kw) -> "Workspace":
        """A one-Link workspace: `source`, the Link's name and offset and its decode inputs
        (`_LINK_KEYS`) go to the Link, every other keyword to the workspace. A Link's `view`
        and its stream settings are set on the LinkSpec itself."""
        link_kw = {k: kw.pop(k) for k in list(kw) if k in _LINK_KEYS + ("name", "offset_ps")}
        return cls(links=[LinkSpec(source=source, **link_kw)], **kw)

    def to_data(self, base: Optional[str] = None) -> dict:
        """The document a save writes: every field, with each capture file named relative to
        the folder `base` (and absolute under "saved_at") when it is given."""
        if base is None:
            return asdict(self)
        return asdict(replace(self, links=[replace(link, source=relative_source(link.source,
                                                                                base))
                                           for link in self.links]))

    def to_json(self) -> str:
        return _saved_text(self.to_data())

    @classmethod
    def from_json(cls, text: str, source: str = "") -> "Workspace":
        """Read a workspace. A key this version does not know, a value of the wrong type,
        and a file from a newer version are reported through import_notes under `source`
        (the file's name); a file that is not a workspace raises ValueError. A key named
        twice in one place keeps its last value, with a note."""
        d, with_repeats = untrusted.loads(text, source=source or "workspace",
                                          max_chars=MAX_WORKSPACE_CHARS)
        ws = cls.from_data(d, source)
        _note_repeats(with_repeats, source)
        return ws

    @classmethod
    def from_data(cls, d, source: str = "") -> "Workspace":
        """Read a workspace from its parsed JSON `d`, as from_json does. Links past the
        first MAX_WORKSPACE_LINKS are not read, with a note."""
        if not isinstance(d, dict):
            raise ValueError("not a valid workspace file (missing 'source')")
        n_saved = 1
        if "links" in d:
            raw_links = d["links"]
            if not isinstance(raw_links, list) or not raw_links:
                raise ValueError("not a valid workspace file (no Links)")
            n_saved = len(raw_links)
            if n_saved > MAX_WORKSPACE_LINKS:
                import_notes.warn(source, f"{_plural(n_saved - MAX_WORKSPACE_LINKS, 'Link')} "
                                          f"past the first {MAX_WORKSPACE_LINKS} not opened")
                raw_links = raw_links[:MAX_WORKSPACE_LINKS]
            links = [LinkSpec.from_dict(x, source, i) for i, x in enumerate(raw_links)]
            known = _WORKSPACE_FIELDS
        else:
            # v3 and earlier: one Link, its state at the top level.
            if not isinstance(d.get("source"), dict):
                raise ValueError("not a valid workspace file (missing 'source')")
            links = [LinkSpec.from_dict({k: d[k] for k in ("source",) + _LINK_KEYS
                                         if k in d}, source)]
            known = _WORKSPACE_FIELDS | {"source", *_LINK_KEYS}
        active = untrusted.whole(d.get("active_link", 0))
        if active is None:
            import_notes.warn(source, "the saved active Link is not a number; the first is "
                                      "used")
            active = 0
        if len(links) <= active < n_saved:
            import_notes.warn(source, "the saved active Link is one not opened; the first is "
                                      "used")
            active = 0
        elif not 0 <= active < len(links):
            import_notes.warn(source, f"the saved active Link index {shown(active)} is outside the "
                                      f"{_plural(len(links), 'Link')} saved; the first is used")
            active = 0
        unknown = sorted(str(k) for k in d if k not in known)
        if unknown:
            import_notes.warn(source, f"{_plural(len(unknown), 'saved setting')} this "
                                      f"version does not read, ignored: "
                                      f"{import_notes.names_listed(unknown)}")
        version = untrusted.whole(d.get("version", WORKSPACE_VERSION))
        if version is None:
            import_notes.warn(source, "the saved format version is not a whole number; the "
                                      "file is read as the current format")
        elif version > WORKSPACE_VERSION:
            import_notes.warn(source, f"saved in workspace format {shown(version)}, newer than the "
                                      f"{WORKSPACE_VERSION} this version reads: what that "
                                      f"format adds is not restored")
        view = d.get("view", {})
        if not isinstance(view, dict):
            import_notes.warn(source, "the saved window view is not a mapping; not read")
            view = {}
        out: dict = {}
        for key in ("authoring", "timing"):
            v = d.get(key)
            if v is not None and not isinstance(v, dict):
                import_notes.warn(source, f"the saved '{key}' settings are not a mapping; "
                                          f"not read")
                v = None
            out[key] = v
        bookmarks = d.get("bookmarks", [])
        if not isinstance(bookmarks, list):
            import_notes.warn(source, "the saved cursors are not a list; not read")
            bookmarks = []
        kept, unread, off_link = _readable_bookmarks(bookmarks, len(links))
        if unread:
            import_notes.warn(source, f"{_plural(unread, 'cursor')} with no readable sample, "
                                      f"index, Link, group or label {_was(unread)} not read")
        if off_link:
            import_notes.warn(source, f"{_plural(off_link, 'cursor')} on a Link the workspace "
                                      f"does not have {_was(off_link)} not read")
        cursor = _sample(d.get("cursor", 0))
        if cursor is None:
            import_notes.warn(source, "the saved cursor is not a sample; 0 is used")
            cursor = 0
        mode = d.get("mode", "Analysis")
        if not isinstance(mode, str):
            import_notes.warn(source, "the saved mode is not text; Analysis is used")
            mode = "Analysis"
        return cls(links=links, active_link=active,
                   bookmarks=kept, cursor=cursor,
                   mode=mode, authoring=out["authoring"],
                   timing=out["timing"],
                   view=view)    # a save writes WORKSPACE_VERSION

    def save(self, path: str) -> None:
        """Write the workspace as `_saved_text`, each capture file named relative to the
        workspace's folder (and absolute as a fallback), so a folder holding both can be
        moved or shared. The file is written to a uniquely named file beside the file
        `path` resolves to and moved over that file, so a failed write leaves the previous
        workspace intact and a symbolic link at `path` stays a link; the new file is on the
        disk before it replaces the old (`fsutil.write_whole`, `fsync`). An existing file keeps its permission bits;
        a new one gets the mode a plain file created there gets. A file that is not writable
        is refused with PermissionError, and a writable file in a folder that does not allow
        a new file is written in place, its previous content put back if the write fails.

        A workspace that Open Workspace would refuse or cut (no Links, more than
        `MAX_WORKSPACE_LINKS`, over `MAX_WORKSPACE_CHARS` characters, nested deeper than
        `untrusted.MAX_DEPTH`) is not written: WorkspaceNotSaved names `path` and the limit,
        and a file at `path` is left as it was."""
        data = self.to_data(os.path.dirname(os.path.abspath(path)))
        text, problem = _saved_form(data)
        if problem is not None:
            raise WorkspaceNotSaved(f"{path}: not saved: {problem}")
        write_whole(path, lambda f: f.write(text), mode="w", fsync=True, encoding="utf-8")

    @classmethod
    def load(cls, path: str) -> "Workspace":
        """Read a workspace and find its capture files: relative to the workspace's folder
        first, then where they were when it was saved. `missing_files` lists any not found.
        A number in the file that is not of its setting's kind is left out with a note and the
        rest opens; only a file that cannot be read, is not UTF-8, is over
        `MAX_WORKSPACE_CHARS` characters, nests deeper than `untrusted.MAX_DEPTH` or is not
        JSON raises ValueError naming `path` (a device or pipe is read no further than the
        limit), and one that is JSON but not a workspace raises ValueError. A leading byte-order mark is skipped, and a key named twice in one place
        keeps its last value, with a note."""
        try:
            with open(path, encoding="utf-8-sig") as f:
                text = f.read(MAX_WORKSPACE_CHARS + 1)
            d, with_repeats = untrusted.loads(text, source="the file",
                                              max_chars=MAX_WORKSPACE_CHARS)
        except (ValueError, OSError) as e:
            raise ValueError(f"{path}: not a readable workspace ({e})") from None
        name = import_notes.source_name(path)
        ws = cls.from_data(d, name)
        _note_repeats(with_repeats, name)
        base = os.path.dirname(os.path.abspath(path))
        for link in ws.links:
            link.source = resolve_source(link.source, base)
        return ws

    def missing_files(self) -> List[Tuple[int, str, str]]:
        """(Link index, source key, path looked for) for each file not found, a capture or a
        config CSV. A path not fully qualified on this system (another system's, or a Windows
        name with a drive and no root or a root and no drive) is listed as saved and never
        looked for."""
        return [(i, key, str(link.source[key])) for i, link in enumerate(self.links)
                for key in source_files(link.source)
                if not (paths.fully_qualified(link.source[key])
                        and os.path.isfile(link.source[key]))]

    def locate(self, link: int, key: str, path: str) -> None:
        """The user found a missing file at `path`. The folder it was looked for in is taken
        to have moved to the folder `path` is in, with the folders the two share at their
        ends: each other missing file that was under it is taken from the same place under
        the new one, where it is there (`paths.relocate`)."""
        looked_for = str(self.links[link].source[key])
        found = os.path.abspath(path)
        self.links[link].source = {**self.links[link].source, key: found}
        for i, k, saved in self.missing_files():
            moved = paths.relocate(saved, looked_for, found)
            if moved is not None:
                self.links[i].source = {**self.links[i].source, k: moved}


class WorkspaceNotSaved(ValueError):
    """Save Workspace refused a workspace Open Workspace would refuse or cut."""


def _saved_form(data: dict) -> Tuple[str, Optional[str]]:
    """The text Save writes for the document `data`, and why Open Workspace would refuse it
    or cut its Links (None when it opens whole). A text over the size limit names its
    largest part; a document refused before its text is written has the text ""."""
    links = data["links"]
    if not links:
        return "", "it has no Links"
    if len(links) > MAX_WORKSPACE_LINKS:
        return "", (f"it has {len(links)} Links, more than the {MAX_WORKSPACE_LINKS} Open "
                    f"Workspace opens")
    try:
        untrusted.check_depth(data, source="the workspace")
    except ValueError as e:
        return "", str(e)
    text = _saved_text(data)
    if len(text) > MAX_WORKSPACE_CHARS:
        size, part = _largest_part(data)
        return text, (f"the workspace is {len(text):,} characters, more than the "
                      f"{MAX_WORKSPACE_CHARS:,} Open Workspace reads; its largest part, "
                      f"{part}, holds {size:,}")
    return text, None


def _largest_part(data: dict) -> Tuple[int, str]:
    """The field of the saved document `data` whose value takes the most characters of its
    saved text, those characters, and its name: "Link N's 'key'" for a field of a Link, "'key'"
    for one of the workspace. A value written at nesting level L (1 for a workspace field,
    3 for a Link's) takes its own text and _INDENT * L spaces after each of its newlines."""
    parts = [(v, 3, f"Link {i + 1}'s '{k}'") for i, link in enumerate(data["links"])
             for k, v in link.items()]
    parts += [(v, 1, f"'{k}'") for k, v in data.items() if k != "links"]
    return max((_written(v, level), name) for v, level, name in parts)


def _written(value, level: int) -> int:
    text = _saved_text(value)
    return len(text) + _INDENT * level * text.count("\n")


def _saved_text(value) -> str:
    """`value` as a saved workspace writes it: JSON indented by _INDENT, each character as
    itself, and a lone surrogate, which UTF-8 cannot hold, as its \\u escape. A high
    surrogate directly before a low one reopens as the character they spell."""
    return json.dumps(value, indent=_INDENT, ensure_ascii=False).encode(
        "utf-8", "backslashreplace").decode("utf-8")


# The keys a saved workspace and a saved Link may carry.
_WORKSPACE_FIELDS = frozenset(f.name for f in fields(Workspace))
_LINK_FIELDS = frozenset(f.name for f in fields(LinkSpec))


# What _bookmark_state finds a saved paired bookmark to be.
_BOOKMARK_READS, _BOOKMARK_UNREAD, _BOOKMARK_OFF_LINK = "reads", "unread", "off_link"


def _bookmark_state(b, n_links: int) -> str:
    """_BOOKMARK_READS when `b` is a paired bookmark BookmarkSet.from_json reads: a mapping
    whose sample is a whole sample number, whose index is a whole number 0..2**31-1, whose
    group and label, where given, are text and whose Link is one of 0..`n_links` - 1.
    _BOOKMARK_OFF_LINK when only its Link fails (it is not one of those, or not a whole
    number); _BOOKMARK_UNREAD otherwise."""
    if not (isinstance(b, dict) and _sample(b.get("sample")) is not None):
        return _BOOKMARK_UNREAD
    if untrusted.whole(b.get("index", 1), 0, _MAX_BOOKMARK_INDEX) is None:
        return _BOOKMARK_UNREAD
    if not all(isinstance(b.get(k, ""), str) for k in ("group", "label")):
        return _BOOKMARK_UNREAD
    link = untrusted.whole(b.get("link", 0), 0, n_links - 1)
    return _BOOKMARK_READS if link is not None else _BOOKMARK_OFF_LINK


def _readable_bookmarks(bookmarks: list, n_links: int) -> Tuple[list, int, int]:
    """(the entries kept, how many do not read, how many name a Link that does not exist).
    Each entry is read by its own form, as BookmarkSet.from_json does: a mapping is a paired
    bookmark and a bare whole sample number is the list form; the workspace rule is
    stricter in taking whole JSON numbers only, never text or a fraction."""
    kept, unread, off_link = [], 0, 0
    for b in bookmarks:
        if isinstance(b, dict):
            state = _bookmark_state(b, n_links)
            if state == _BOOKMARK_READS:
                kept.append(b)
            elif state == _BOOKMARK_OFF_LINK:
                off_link += 1
            else:
                unread += 1
        elif _sample(b) is not None:
            kept.append(b)
        else:
            unread += 1
    return kept, unread, off_link


# A workspace file's extension. A "*.json" workspace file opens too.
WORKSPACE_SUFFIX = ".swi3s"

# Which keys of a source name files, by source type: an analog CSV's "clock" and "data" are
# channel names, a .bin pair's are its two files. "config_csv" is a file for every type,
# and so is each region's "config_csv@<n>" (Session.apply_config_csv_at).
_FILE_KEYS = {"sal": ("path",), "digital_csv": ("path",), "vcd": ("path",),
              "analog_csv": ("path",), "saleae_binary": ("clock", "data"),
              "wfm": ("clock_path", "data_path")}
_SAVED_AT = "saved_at"         # the absolute paths at save time, under this source key


def source_files(source: dict) -> List[str]:
    """The keys of `source` that hold a file path."""
    keys = list(_FILE_KEYS.get(str(source.get("type")), ())) + ["config_csv"]
    keys += sorted(k for k in source if str(k).startswith(CSV_SECTION_KEY))
    return [k for k in keys if isinstance(source.get(k), str) and source.get(k)]


def relative_source(source: dict, base: str) -> dict:
    """`source` with each file relative to `base`, the absolute paths kept under
    "saved_at". A file on another drive (Windows) stays absolute."""
    out = dict(source)
    saved = {}
    for key in source_files(source):
        full = os.path.abspath(source[key])
        saved[key] = full
        try:
            out[key] = os.path.relpath(full, base).replace(os.sep, "/")
        except ValueError:
            out[key] = full
    if saved:
        out[_SAVED_AT] = saved
    return out


def resolve_source(source: dict, base: str) -> dict:
    """`source` with each file as a path that exists if one can be found: its saved name
    relative to `base`, then the path it had when saved. Each name is read by the rules of the
    system that saved it (`saved_at`), so a relative name is found under `base`, never in the
    working directory, and an absolute path of another system, or a Windows name with a drive
    and no root or a root and no drive, is kept as saved and not looked for. A file found
    nowhere keeps the first of those paths, which `Workspace.missing_files` reports."""
    out = {k: v for k, v in source.items() if k != _SAVED_AT}
    saved = _dict_or_empty(source.get(_SAVED_AT))
    for key in source_files(out):
        p = out[key]
        at = saved.get(key) if isinstance(saved.get(key), str) else None
        first = paths.resolve_saved(p, base, paths.writer_flavour(at, p))
        tries = [t for t in (first, at) if t is not None and paths.fully_qualified(t)]
        found = next((t for t in tries if os.path.isfile(t)), None)
        out[key] = os.path.normpath(found) if found is not None else (
            first if first is not None else p)
    return out


# The workspace each File ▸ Open Demo Capture entry opens with, by entry, in data/demos.
DEMO_WORKSPACES = {"phy1": "phy1.swi3s", "phy2": "phy2.swi3s",
                   "phy2_flow_control": "phy2_flow_control.swi3s", "phy3": "phy3.swi3s"}


def demo_dir() -> Optional[str]:
    """The bundled demo workspaces (data/demos) of the running app's layout
    (`paths.data_file`), or None when it holds none."""
    return paths.data_file("data/demos")


def demo_workspace(key: str, samples: int) -> Workspace:
    """The bundled workspace of demo `key` (a DEMO_WORKSPACES key), each Link's demo
    source set to `samples` audio samples per channel. Raises OSError when the file is
    missing and ValueError when it does not read as a workspace."""
    name = DEMO_WORKSPACES[key]
    path = paths.data_file(f"data/demos/{name}")
    if path is None:
        raise FileNotFoundError(f"the demo workspace {name} is not where the app was installed")
    with open(path, encoding="utf-8") as f:
        ws = Workspace.from_json(f.read(), name)
    for link in ws.links:
        if link.source.get("type") != "demo":
            raise ValueError(f"{name}: Link {link.name!r} is not a demo source")
        link.source = {**link.source, "audio_samples_per_channel": int(samples)}
    return ws


def session_from_source(source: dict, register_map=None) -> Session:
    """Rebuild a Session from a workspace `source` descriptor. The type→factory
    dispatch lives on Session (co-located with the from_* factories); this is the
    workspace-layer entry point."""
    return Session.from_source(source, register_map=register_map)
