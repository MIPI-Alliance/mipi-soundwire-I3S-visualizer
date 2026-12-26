"""Workspaces: File ▸ Save Workspace and Open Workspace, and the apply of a workspace's
Links, cursors, cursor, mode, Bus Visualizer and Timing settings and view onto the window.

`WorkspaceController` writes the window's state as a `Workspace`, decodes a workspace's
Links through the window's load queue, asks about a capture it cannot find, and applies
the rest once every Link has settled. Its own state is the name of the workspace being
applied, which its import warnings are filed under; everything else is the window's.
"""
from __future__ import annotations

import contextlib
import copy
import os
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QHeaderView, QMessageBox

from .. import import_notes, untrusted
from ..model.bookmarks import BookmarkSet
from ..model.bus_config import BusConfig
from ..session import CSV_SECTION_KEY, Session
from ..untrusted import quoted, shown
from ..workspace import (
    WORKSPACE_SUFFIX,
    LinkSpec,
    Workspace,
    link_lead,
    session_from_source,
)
from . import line_style, link_intent, plain, timers, view_state
from .command_table import COLUMN_NAMES
from .mode_controller import ANALYSIS, MODES

if TYPE_CHECKING:
    from .main_window import MainWindow

def processing_from_json(rows) -> Tuple[dict, int]:
    """A Link's Filter & Gain rows, [device, dp, {...}] with the keys LinkSpec.from_dict has
    read, as ({(device, dp): StreamProcessing}, how many rows' settings do not read). A row
    whose settings read as no processing is left out and not counted."""
    from ..store.audio_store import StreamProcessing
    out, unread = {}, 0
    for dev, dp, d in rows or ():
        proc = StreamProcessing.from_json(d)
        if proc is None:
            unread += 1
        elif not proc.is_default():
            out[(dev, dp)] = proc
    return out, unread


def widths_by_name(widths, names, report=None) -> dict:
    """Saved Commands column widths as {column name: width}: from a dict by name, or from a
    positional list only when it has one entry per name. Entries that are not a whole number
    of 1..view_state.MAX_PX pixels are dropped; anything else gives {}. `report(text)` is
    given what was left out, as a clause that starts with "column width" and reads after "the
    saved Commands "."""
    if isinstance(widths, dict):
        pairs = list(widths.items())
    elif isinstance(widths, list) and len(widths) == len(names):
        pairs = list(zip(names, widths))
    else:
        if widths is not None and report is not None:
            report("column widths are not a mapping, or a list with one width per column")
        return {}
    read = [(str(k), untrusted.whole(w, 1, view_state.MAX_PX)) for k, w in pairs]
    dropped = [k for k, w in read if w is None]
    if dropped and report is not None:
        which = import_notes.names_listed(shown(k) for k in dropped)
        report((f"column widths of {which} are not widths" if len(dropped) > 1 else
                f"column width of {which} is not a width") + f" of 1..{view_state.MAX_PX} pixels")
    return {k: w for k, w in read if w is not None}


@dataclass(frozen=True)
class ApplyPlan:
    """What applying a workspace sets, read before anything is set. `entries` maps a key
    naming each setting to the value read for it: a saved leaf (`links[1].name`,
    `view.grid_rows`), or a group of values set together (`links[1].view`, `register_view`).
    The commit sets them in its own order, not the entries'. `notes` are (key, import note)
    pairs. `where` maps each saved Link's index to the Link it loaded as, and `active` is the
    Link made active."""
    where: Dict[int, int]
    active: int
    entries: Dict[str, Any]
    notes: Tuple[Tuple[str, import_notes.ImportNote], ...]

    def without(self, kept: Mapping[str, Any]) -> "ApplyPlan":
        """This plan keeping the leaves in `kept` (leaf path: the value the user left it at,
        or `ABSENT`) as they are, `active_link` included. An entry that is a
        leaf in `kept` is left out. A group entry that is a mapping of leaves takes each kept
        leaf's value now over its saved one, and the rest of it is applied; any other group
        holding a kept leaf is left out."""
        def under(key: str) -> list:
            return [lf for lf in kept if lf == key or lf.startswith((key + ".", key + "["))]
        entries = {}
        for k, v in self.entries.items():
            held = under(k)
            if not held:
                entries[k] = v
                continue
            names = [lf[len(k) + 1:] for lf in held if lf.startswith(k + ".")]
            if len(names) != len(held) or not isinstance(v, dict) \
                    or any("." in n or "[" in n for n in names):
                continue
            v = dict(v)
            for name, lf in zip(names, held):
                if kept[lf] is ABSENT:
                    v.pop(name, None)
                else:
                    v[name] = kept[lf]
            entries[k] = v
        active = kept.get("active_link", self.active)
        return ApplyPlan(self.where, active if isinstance(active, int) else self.active,
                         entries, self.notes)


ABSENT = object()            # a kept leaf that is not in the document now


def _leaves(doc, path: str = "") -> Dict[str, Any]:
    """A saved document as {leaf path: value}: mappings and the Links list are walked, any
    other list is one leaf."""
    out: Dict[str, Any] = {}
    if isinstance(doc, dict):
        for k, v in doc.items():
            out.update(_leaves(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(doc, list) and path == "links":
        for i, v in enumerate(doc):
            out.update(_leaves(v, f"{path}[{i}]"))
    else:
        out[path] = doc
    return out


# Geometry leaves the window's own layout passes keep changing during an open, each with the
# user input that changes it: a leaf counts as the user's change only after that input.
GEOMETRY = (("view.window.geometry", "resize"), ("view.window.docks", "separator"),
            ("view.timeline_height", "separator"), ("col_widths", "header"))


class _UserInput(QObject):
    """Records which GEOMETRY inputs the user gave the window while it is installed: a
    spontaneous resize of the main window, a spontaneous press on the main window with no
    child under it (a dock separator), or a spontaneous press on a table header or on its
    viewport, where a press on a header arrives. It removes itself (`stop`) at the first
    event after a newer open than its own (`gen`) is asked for."""

    def __init__(self, win, gen: int, stop: Callable[[], None]) -> None:
        super().__init__(win)
        self._win, self._gen, self._stop = win, gen, stop
        self.seen: set = set()

    def eventFilter(self, obj, event):  # noqa: N802 - Qt override
        if self._win._open_gen > self._gen:
            self._stop()
            return False
        if event.spontaneous():
            kind = event.type()
            if kind == QEvent.Resize and obj is self._win:
                self.seen.add("resize")
            elif kind == QEvent.MouseButtonPress:
                if isinstance(obj, QHeaderView) or isinstance(obj.parent(), QHeaderView):
                    self.seen.add("header")
                elif obj is self._win and self._win.childAt(
                        event.position().toPoint()) is None:
                    self.seen.add("separator")
        return False


def _text(v) -> Optional[str]:
    return v if isinstance(v, str) else None


class _Reading:
    """The entries and notes of an ApplyPlan as `_read` collects them."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.entries: Dict[str, Any] = {}
        self.notes: List[Tuple[str, import_notes.ImportNote]] = []

    def set(self, path: str, value) -> None:
        self.entries[path] = value

    def note(self, path: str, text: str) -> None:
        self.notes.append((path, import_notes.ImportNote(self.source, text)))

    def flag(self, view: dict, key: str, default: bool) -> bool:
        """The saved on/off `view[key]`: a JSON true or false; absent, `default`; any other
        value, null included, `default` with a note on "view.<key>" (`untrusted.saved_flag`)."""
        v, read = untrusted.saved_flag(view, key, default)
        if not read:
            self.note(f"view.{key}", f"the saved {quoted(key)} {shown(view[key])} is not true "
                                     f"or false; {'on' if default else 'off'} is used")
        return v

    @contextlib.contextmanager
    def collecting(self, path: str) -> Iterator[None]:
        """The notes another reader raises inside the block, attached to `path`."""
        with import_notes.collect() as got:
            yield
        self.notes += [(path, n) for n in got]





class WorkspaceController:
    """The workspaces of `win`, a MainWindow. `source` is the file name of the workspace
    `apply` is applying, for its import warnings; None otherwise."""

    def __init__(self, win: "MainWindow") -> None:
        self._win = win
        self.source: Optional[str] = None
        # The open generation of the workspace being opened, until its apply runs or its
        # first Link fails; None otherwise.
        self._opening: Optional[int] = None
        # The user-input recorder while an open settles (_watch_*); None otherwise.
        self._input: Optional[_UserInput] = None

    def opening(self) -> bool:
        """Whether a workspace is opening: its Links are still loading, and no newer open
        has superseded it."""
        win = self._win
        return (self._opening is not None and win._open_gen <= self._opening
                and (win._load_thread is not None or bool(win._load_pending)))

    def save(self) -> None:
        """Save Workspace. It takes effect in the order asked, once every running and queued
        re-decode has landed (`link_intent`), so it writes only the inputs the Sessions
        accepted; a Save still waiting when the window closes writes them as they would be
        once those land (`link_intent.effective`). It belongs to the window, not to a Link,
        and is refused while a workspace opens."""
        if self.opening():
            QMessageBox.information(self._win, "Workspace opening",
                                    "Wait until the workspace has opened, then save.")
            return
        link_intent.run_after_pending(self._win, self._save, reads_decode=True,
                                      what="Save Workspace", saves=True, per_link=False)

    def _save(self) -> None:
        if self._win._session is None:
            QMessageBox.information(self._win, "No session", "Load a capture first.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self._win, "Save workspace",
            os.path.join(self._win._last_capture_dir("analyzer"), f"workspace{WORKSPACE_SUFFIX}"),
            f"Workspace (*{WORKSPACE_SUFFIX})")
        if not path:
            return
        path = self._win._suffixed_save_path(path, WORKSPACE_SUFFIX, "Save workspace", (".json",))
        if path is None:
            return
        self._win._remember_capture_dir(path, "analyzer")
        try:
            self.snapshot().save(path)
        except (OSError, ValueError) as exc:
            plain.critical(self._win, "Save failed", str(exc))
            return
        self._win._status.setText(f"Workspace saved: {path}")

    def snapshot(self) -> Workspace:
        """The window's state as a workspace, what Save Workspace writes. Changes nothing:
        each shown pane's state is laid over a copy of its Link's (`_shown_views`)."""
        win = self._win
        shown = self._shown_views()
        links = []
        for link in win._links:
            view = link.view
            if id(view) in shown:
                view = copy.copy(view)
                for key, value in shown[id(link.view)][1].items():
                    setattr(view, key, value)
            links.append(self.link_spec(SimpleNamespace(session=link.session, name=link.name,
                                                        offset_ps=link.offset_ps, view=view)))
        return Workspace(
            links=links,
            active_link=win._links.active_index,
            bookmarks=win._bookmarks_ctl.bookmarks.to_json(),
            cursor=win.cursor.sample,
            mode=win._mode_mgr.current() or ANALYSIS,
            authoring=win._authoring.config().to_dict(),
            timing=win._timing_page.committed_dict(),
            view={**self._link_view_prefs(),
                  "tx_map": win._tx_map, "tx_persist": win._tx_persist,
                  "grid_rows": win._grid_rows, "tx_start_row": win._tx_start_row,
                  **self._window_view_state()},
        )

    def _shown_views(self) -> Dict[int, Tuple[Any, dict]]:
        """By id of a Link's state, (the state, what the panes on screen show for it that is
        not yet kept there): each shown lane's Audio and Capture state, and the Commands
        pane's filter and column widths when it shows one Link."""
        win = self._win
        out: Dict[int, Tuple[Any, dict]] = {}
        for _k, raw, audio in win._bottom_lanes():
            for state, key, value in win._lane_view_states(raw, audio):
                out.setdefault(id(state), (state, {}))[1][key] = value
        k = win._pane_link["commands"]
        if not win._cmd_all and 0 <= k < len(win._links):
            state = win._links[k].view
            out.setdefault(id(state), (state, {}))[1].update(win._commands_view_state())
        return out

    def _link_view_prefs(self) -> dict:
        """The multi-Link layout, saved only when there is one: each pane group's Link,
        whether Commands shows All Links, and the Timeline dock's height."""
        if len(self._win._links) < 2:
            return {}
        return {"pane_links": dict(self._win._pane_link), "commands_all": bool(self._win._cmd_all),
                "bottom_all": bool(self._win._bottom_all),
                "timeline_height": int(self._win._timeline_dock.height())}


    def link_spec(self, link) -> LinkSpec:
        """What a workspace records to rebuild one Link: its decode inputs as they will be
        once its running and queued re-decodes land (`link_intent.effective`)."""
        sess = link.session

        def eff(key):
            return link_intent.effective(self._win, sess, key)
        return LinkSpec(
            source=link_intent.effective_source(self._win, sess), name=link.name,
            offset_ps=int(link.offset_ps),
            overlay=[[int(s), int(d), int(a), int(v)]
                     for (s, d, a), v in eff("register_overrides").items()],
            device_regmaps={str(d): pm.to_json_dict() for d, pm in sess.peripheral_maps.items()},
            device_names={str(d): n for d, n in sess.device_names.items()},
            device_hub_depths={str(d): v for d, v in eff("hub_depths").items() if v},
            device_scramblers=[[int(d), int(p), bool(on)]
                               for (d, p), on in eff("scramblers").items()],
            stream_colors=line_style.overrides_to_json(
                getattr(link.view, "stream_colors", None) or {}),
            stream_processing=[[int(d), int(p), proc.to_json()] for (d, p), proc in
                               sorted((getattr(link.view, "stream_processing", None)
                                       or {}).items())],
            even_timing=[[int(d), int(p)] for d, p in
                         sorted(getattr(link.view, "even_timing", None) or ())],
            view={"commands": {"filters": view_state.filters_to_json(link.view.filters),
                               "col_widths": dict(link.view.col_widths or {})},
                  "audio": link.view.audio_view, "capture": link.view.capture_view},
        )

    def open(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self._win, "Open workspace", self._win._last_capture_dir("analyzer"),
            f"Workspace (*{WORKSPACE_SUFFIX} *.json)")
        if not path:
            return
        self._win._remember_capture_dir(path, "analyzer")
        name = import_notes.source_name(path)
        try:
            with import_notes.collect() as ws_notes:
                ws = Workspace.load(path)
        except Exception as exc:  # noqa: BLE001
            plain.critical(self._win, "Open failed", str(exc))
            return
        skipped = self._locate_missing_captures(ws, path)
        if skipped is None:
            return
        order = [i for i in range(len(ws.links)) if i not in skipped]
        if not order:
            self._win._status.setText("Open workspace: every Link was skipped; nothing opened.")
            self._win.show_import_warnings(ws_notes, name)
            return
        self.load_links(ws, name, ws_notes, order)

    def load_links(self, ws: Workspace, name: str, ws_notes, order: list) -> None:
        """Decode the saved Links `order` names (indices into ws.links) through the load
        queue, then apply `ws` to them. `ws_notes` are the warnings reading the workspace
        gave, shown with the apply's under `name`."""
        first_i, rest = order[0], order[1:]
        # Apply saved hub depths AND what-if register overrides inside the worker-
        # thread factory (both change the decode), in a single off-GUI-thread decode per
        # Link. Doing it in apply_workspace (GUI thread) would re-decode again and freeze
        # the UI. The Links decode one after another through the load queue: the first
        # replaces the analysis, the rest are added (never dropped by the queue), and the
        # view state is applied once the LAST one has loaded.
        #
        # A Link skipped at the missing-capture prompt is left out of the load list: the
        # first Link not skipped is the open, the others are added. The Links after the
        # first are queued only once the first has LOADED: if it fails, nothing else runs.
        # Each Link that loads records which saved Link it is and its
        # Session, and the view state is applied once every Link has settled, loaded or
        # failed, to the Link that holds each Session then (LinkSet.index_of). A failure
        # in the middle, a Link added from Open Capture while these load, or a Link removed,
        # leaves each saved Link's names, offsets and bookmarks on its own capture.
        # (saved Link, Session) for each Link loaded; how many are still loading.
        state: Dict[str, Any] = {"loaded": [], "waiting": 0}

        def finish(w=ws):
            self._opening = None
            # The workspace's own warnings, its parse's and the apply's, in one window.
            where = {spec_i: self._win._links.index_of(sess)
                     for spec_i, sess in state["loaded"]}
            where = {k: v for k, v in where.items() if v >= 0}
            kept = self._watch_end(where)
            with import_notes.collect() as applied:
                self.apply(w, where=where, source=name, kept=kept)
            self._win.show_import_warnings(list(ws_notes) + applied, name)

        def settle(i: int, session) -> None:
            if session is not None:
                state["loaded"].append((i, session))
            self._rebase()
            state["waiting"] -= 1
            if state["waiting"] == 0:
                finish()

        def first_loaded(session, w=ws) -> None:
            state["loaded"].append((first_i, session))
            self._watch_start()
            state["waiting"] = len(rest)
            if not rest:
                finish()
            for i in rest:
                self._win._load_async(
                    lambda spec=w.links[i], **kw: self.build_link_session(spec, **kw),
                    after=lambda s, i=i: settle(i, s), kind="add",
                    on_fail=lambda i=i: settle(i, None), before=self._watch_settle)

        def first_failed() -> None:
            self._opening = None
            self._win.show_import_warnings(ws_notes, name)

        # Through _after_open, as Open Capture's: a newer open asked for while the first
        # Link decodes must not get this workspace's other Links added on top of it.
        self._opening = self._win._open_gen + 1
        self._win._load_async(
            lambda spec=ws.links[first_i], **kw: self.build_link_session(spec, **kw),
            after=self._win._after_open(first_loaded, opening=True), kind="open",
            on_fail=first_failed)

    def build_link_session(self, w: LinkSpec, **kw) -> Session:
        """Rebuild one saved Link's Session, decode inputs and all, on the load worker."""
        # **kw absorbs decoder_ready (see _factory_takes_decoder_ready). The load worker
        # runs this inside announcing_decoders, so the first decode and each re-decode a
        # setter below starts reach its cancel() and progress poll.
        sess = session_from_source(w.source, register_map=self._win._rmap)
        depths = ({int(d): int(v) for d, v in w.device_hub_depths.items()}
                  if w.device_hub_depths else None)
        scram = {}
        for row in (w.device_scramblers or []):
            try:                                  # [device, dp, on]
                d, p, on = int(row[0]), int(row[1]), bool(row[2])
            except (IndexError, TypeError, ValueError):
                continue
            scram[(d, p)] = on
        overs = {}
        for row in (w.overlay or []):
            try:                                  # [section, device, address, value]
                sect, d, a, v = int(row[0]), int(row[1]), int(row[2]), int(row[3])
            except (IndexError, TypeError, ValueError):
                continue
            overs[(sect, d, a)] = v & 0xFF
        # Stage every decode input (hub depths + scrambler overrides), then do a
        # SINGLE re-decode, so reopening doesn't fan out into several decodes: the
        # register overrides' setter when there are any, else a re-decode of its own.
        if depths:
            sess.hub_depths = sess._checked_hub_depths(depths)
        if scram:
            sess.scrambler_overrides = sess._checked_scrambler_overrides(scram)
        if overs:
            sess.set_register_overrides(overs)    # sets overrides + one re-decode
        elif depths or scram:
            sess._redecode()
        return sess

    def apply(self, ws: Workspace, loaded=None, where=None, source: str = "",
              kept: Mapping[str, Any] = MappingProxyType({})) -> None:
        """Apply view state (bookmarks, cursor, active Link, pane layout) and each Link's
        name, offset and device metadata onto the loaded Links.

        The saved settings are read first and applied after (`_read`, then `_commit`): a
        setting that does not read (a stream colour or Filter & Gain row, a register map's
        unreadable entries, an unknown mode, a pane's Link that is not open, a view value
        that is not a number) is reported through import_notes under `source`, the
        workspace file's name, and left as it is, and the others are applied.

        `where` maps each loaded saved Link's index to the index of the Link it loaded as.
        Without it, `loaded` lists, in Link order, which of the workspace's Links each
        loaded Link is (default: all of them, in order). A saved Link that failed to load is
        simply absent, and everything that referred to it (its bookmarks, a pane group
        showing it) is dropped or falls back, instead of landing on its neighbour. A setting
        in `kept` (leaf paths of the saved document, with their values now) is left as it is
        (`ApplyPlan.without`), and one note names them."""
        self.source = source
        try:
            plan = self._read(ws, loaded, where)
            if kept:
                plan = plan.without(kept)
                import_notes.warn(source, "Kept the changes made while the workspace opened: "
                                          + import_notes.listed(sorted(kept), 8))
            self._commit(plan)
        finally:
            self.source = None

    # ---- the user's changes while a workspace opens ----
    def _watch_start(self) -> None:
        """Begin recording what the user changes while the open runs: the state Save would
        write is the baseline, re-taken once the events posted so far have run."""
        self._stop_watch()
        self._kept: Dict[str, Any] = {}
        self._input = _UserInput(self._win, self._win._open_gen, self._stop_watch)
        QApplication.instance().installEventFilter(self._input)
        self._rebase()

    def _stop_watch(self) -> None:
        """Remove the recorder, if one is installed."""
        if self._input is not None:
            QApplication.instance().removeEventFilter(self._input)
            self._input = None

    def _rebase(self) -> None:
        self._baseline = _leaves(self.snapshot().to_data())
        timers.after(0, self._win, self._rebase_flushed)

    def _rebase_flushed(self) -> None:
        if self._input is not None:
            self._baseline = _leaves(self.snapshot().to_data())

    def _watch_settle(self) -> None:
        """A Link of the open lands: keep what changed since the baseline, with its value
        before the landing's own changes (the baseline is re-taken after them, `_rebase`)."""
        self._kept.update(self._changed())

    def _changed(self) -> Dict[str, Any]:
        """The leaves changed since the baseline with their values now (`ABSENT` for one no
        longer in the document), a geometry leaf only after the user input that changes it;
        none once the recorder is removed."""
        if self._input is None:               # a newer open superseded this one
            return {}
        now = _leaves(self.snapshot().to_data())
        seen = self._input.seen
        out = {}
        for leaf in set(now) | set(self._baseline):
            if now.get(leaf) == self._baseline.get(leaf):
                continue
            owner = next((who for pat, who in GEOMETRY if pat in leaf), None)
            if owner is None or owner in seen:
                out[leaf] = now.get(leaf, ABSENT)
        return out

    def _watch_end(self, where: Dict[int, int]) -> Dict[str, Any]:
        """Stop recording; the changed leaves with their values now (`ABSENT` for one no
        longer in the document), their Links named by saved Link (`where`)."""
        kept = {**self._kept, **self._changed()}
        self._stop_watch()
        back = {k: spec for spec, k in where.items()}
        out = {}
        for leaf, value in kept.items():
            if leaf.startswith("links["):
                k = int(leaf[6:leaf.index("]")])
                if k not in back:
                    continue
                leaf = f"links[{back[k]}]{leaf[leaf.index(']') + 1:]}"
            out[leaf] = value
        return out

    def _read(self, ws: Workspace, loaded, where) -> ApplyPlan:
        """Every value `ws` sets on the window, read and checked, with its notes. Changes
        nothing in the window."""
        win, r = self._win, _Reading(self.source or "")
        n_links = len(win._links)
        if where is None:
            loaded = list(range(len(ws.links))) if loaded is None else list(loaded)
            where = {spec_i: link_i for link_i, spec_i in enumerate(loaded) if link_i < n_links}
        else:
            where = {int(k): int(v) for k, v in where.items()
                     if 0 <= int(k) < len(ws.links) and 0 <= int(v) < n_links}
        active = where.get(ws.active_link, 0)
        for spec_i, link_i in where.items():
            self._read_link(r, ws.links[spec_i], spec_i, win._links[link_i])
        bms = BookmarkSet.from_json(ws.bookmarks)
        # A bookmark on a Link that did not load has nowhere to be shown; keep the rest,
        # renumbered to the Links as loaded.
        kept = []
        for b in bms:
            if b.link in where:
                b.link = where[b.link]
                kept.append(b)
        if len(kept) != len(bms):
            n = len(bms) - len(kept)
            r.note("bookmarks", f"{n} saved cursor{'s' if n != 1 else ''} on a Link that was "
                                f"not opened {'was' if n == 1 else 'were'} not restored")
        r.set("bookmarks", kept)
        # The saved cursor is clamped into the active Link's capture, whose length may differ
        # from the one it was saved against.
        sess = win._links[active].session if 0 <= active < n_links else win._session
        cur = untrusted.whole(ws.cursor, 0) or 0
        if sess is not None:
            cur = min(cur, max(0, int(sess.last_sample())))
        r.set("cursor", cur)
        shown_spec = ws.links[ws.active_link] if ws.active_link in where else None
        if shown_spec is not None:
            r.set("register_view", (bool(shown_spec.device_names),
                                    bool(shown_spec.device_regmaps)))
        if ws.authoring:
            with r.collecting("authoring"):
                r.set("authoring", BusConfig.from_dict(ws.authoring, r.source))
        if ws.timing:
            r.set("timing", ws.timing)
        view = dict(ws.view or {})
        self._read_view_prefs(r, view)
        self._read_pane_links(r, view, where, active, n_links)
        if ws.mode in MODES:
            r.set("mode", ws.mode)
        else:
            r.note("mode", f"the saved mode {shown(ws.mode)} is not one of "
                           f"{', '.join(MODES)}; the mode is left as it is")
        self._read_window_view(r, view, n_links)
        return ApplyPlan(where=where, active=active, entries=r.entries, notes=tuple(r.notes))

    def _read_link(self, r: _Reading, spec: LinkSpec, spec_i: int, link) -> None:
        at, lead = f"links[{spec_i}]", link_lead(spec_i, spec.name)
        r.set(f"{at}.name", spec.name)
        r.set(f"{at}.offset_ps", untrusted.whole(spec.offset_ps) or 0)
        if link.view is not None:
            colors = line_style.overrides_from_json(spec.stream_colors)
            processing, lost_p = processing_from_json(spec.stream_processing)
            lost_c = len(spec.stream_colors or ()) - len(colors)
            for n, what in ((lost_c, "stream colour"), (lost_p, "Filter & Gain setting")):
                if n > 0:
                    r.note(f"{at}.stream_{'colors' if what[0] == 's' else 'processing'}",
                           f"{lead}: {n} saved {what}{'s' if n != 1 else ''} could not be "
                           f"read and {'was' if n == 1 else 'were'} not restored")
            r.set(f"{at}.stream_colors", colors)
            r.set(f"{at}.stream_processing", processing)
            r.set(f"{at}.even_timing", {(d, p) for d, p in spec.even_timing or ()})
        if spec.device_names:
            r.set(f"{at}.device_names", {int(d): n for d, n in spec.device_names.items()})
        if spec.device_regmaps:
            from ..model.regmap_import import PeripheralRegisterMap
            maps = {}
            for dev, doc in spec.device_regmaps.items():
                with r.collecting(f"{at}.device_regmaps.{dev}"):
                    maps[int(dev)] = PeripheralRegisterMap.from_json_dict(doc, r.source)
            r.set(f"{at}.device_regmaps", maps)
        v: dict = spec.view if isinstance(spec.view, dict) else {}
        saved_cmd = v.get("commands")
        cmd: dict = saved_cmd if isinstance(saved_cmd, dict) else {}
        with r.collecting(f"{at}.view.commands.filters"):
            filters = view_state.filters_from_json(cmd.get("filters"), self.source,
                                                   f"{lead} Commands filter")
        widths = widths_by_name(
            cmd.get("col_widths"), COLUMN_NAMES,
            lambda t: r.note(f"{at}.view.commands.col_widths",
                             f"{lead}: the saved Commands {t}; the columns keep their widths"))
        audio, capture = v.get("audio"), v.get("capture")
        if filters:
            r.set(f"{at}.view.commands.filters", filters)
        if widths:
            r.set(f"{at}.view.commands.col_widths", widths)
        if isinstance(audio, dict):
            r.set(f"{at}.view.audio", audio)
        r.set(f"{at}.view.capture", capture if isinstance(capture, dict) else None)

    def _read_view_prefs(self, r: _Reading, view: dict) -> None:
        """The Bus Grid and Raw Capture prefs. Every one is set, a missing key to its
        default, since an open reuses the window and must not keep the previous capture's."""
        def number(key, default, lo, hi):
            """The saved whole number `key` within lo..hi; a value outside is clamped, and
            one that is not a whole number is `default`, each with a note."""
            if key not in view:
                return default
            n = untrusted.whole(view[key])
            if n is None:
                r.note(f"view.{key}", f"the saved '{key}' {shown(view[key])} is not a number; "
                                      f"{default} is used")
                return default
            if not lo <= n <= hi:
                r.note(f"view.{key}", f"the saved '{key}' {shown(n)} is outside {lo}..{hi}; "
                                      f"{shown(min(max(n, lo), hi))} is used")
            return min(max(n, lo), hi)

        from .main_window import DEFAULT_GRID_ROWS, MAX_GRID_ROWS
        r.set("view.grid_rows", number("grid_rows", DEFAULT_GRID_ROWS, 1, MAX_GRID_ROWS))
        r.set("view.show_clock", r.flag(view, "show_clock", True))
        tx_on, persist = r.flag(view, "tx_map", False), r.flag(view, "tx_persist", False)
        r.set("view.tx_map", tx_on)
        # Persistence only matters while toggles are shown; it is off otherwise so a
        # disabled-but-checked button can't be restored or re-saved.
        r.set("view.tx_persist", tx_on and persist)
        if tx_on:
            r.set("view.tx_start_row", number("tx_start_row", 0, 0, 2 ** 31 - 1))

    def _read_pane_links(self, r: _Reading, view: dict, where: dict, active: int,
                         n_links: int) -> None:
        """Each pane group's Link and the multi-Link scopes (with two or more Links)."""
        saved = view.get("pane_links")
        if saved is not None and not isinstance(saved, dict):
            r.note("view.pane_links", "the saved Links of the panes are not a mapping; the "
                                      "panes show the active Link")
        panes: Dict[str, int] = {}
        if isinstance(saved, dict):
            links = {str(g): untrusted.whole(i) for g, i in saved.items()}
            odd = sorted(g for g, i in links.items() if i is None)
            if odd:
                r.note("view.pane_links", f"the saved Link of the "
                                          f"{import_notes.names_listed(odd)} panes is not a "
                                          f"Link number; they show the active Link")
            gone = sorted(g for g, i in links.items() if i is not None and i not in where)
            if gone:
                r.note("view.pane_links", f"the saved Link of the "
                                          f"{import_notes.names_listed(gone)} panes is not a "
                                          f"Link that was opened; they show the active Link")
            panes = {g: where[i] for g, i in links.items() if i is not None and i in where}
        if n_links < 2:
            return
        # A workspace with no "grid" entry shows the Bus Grid on the bottom group's Link.
        panes.setdefault("grid", panes.get("bottom", active))
        from .main_window import _PANE_GROUPS  # main_window imports this module
        r.set("view.pane_links", {g: panes.get(g, active) for g in _PANE_GROUPS})
        r.set("view.commands_all", r.flag(view, "commands_all", False))
        r.set("view.bottom_all", r.flag(view, "bottom_all", False))
        if "timeline_height" in view:
            h = untrusted.whole(view["timeline_height"], 0, view_state.MAX_PX)
            if h is None:
                r.note("view.timeline_height",
                       f"the saved timeline height {shown(view['timeline_height'])} is not a "
                       f"height of 0..{view_state.MAX_PX} pixels; it is left as it is")
            else:
                r.set("view.timeline_height", h)

    def _read_window_view(self, r: _Reading, view: dict, n_links: int) -> None:
        """The window-wide part of a saved view: the All Links Commands filter, the panes'
        own state (read by view_state when it is restored), the timeline's zoom, and the
        window and dock layout."""
        allc = view.get("all_links_commands")
        cmd_all = self._win._cmd_all or r.entries.get("view.commands_all", False)
        if cmd_all and isinstance(allc, dict):
            with r.collecting("view.all_links_commands.filters"):
                snap = view_state.filters_from_json(allc.get("filters"), self.source,
                                                    "All Links Commands filter")
            r.set("view.all_links_commands", (snap, allc.get("col_widths")))
        for key in ("commands_header", "samples", "registers", "statistics", "timing_pane"):
            r.set(f"view.{key}", view.get(key))
        rng = view.get("timeline_ps")
        if rng is not None:
            lo_hi = untrusted.row(rng, untrusted.whole, untrusted.whole)
            if lo_hi is None:
                r.note("view.timeline_ps", f"the saved timeline range {shown(rng)} is not two "
                                           f"times; the zoom is left as it is")
            elif lo_hi[1] <= lo_hi[0]:
                r.note("view.timeline_ps", f"the saved timeline range {shown(rng)} ends before "
                                           f"it starts; the zoom is left as it is")
            else:
                r.set("view.timeline_ps", tuple(lo_hi))
        win = view.get("window")
        if isinstance(win, dict):
            from base64 import b64decode
            from binascii import Error as B64Error
            try:
                geometry = b64decode(str(win.get("geometry", "")), validate=True)
                docks = b64decode(str(win.get("docks", "")), validate=True)
            except (B64Error, ValueError):
                r.note("view.window", "the saved window layout could not be read; the default "
                                      "layout is shown")
                geometry = docks = b""
            settle = untrusted.row(win.get("bottom_settle"), _text, partial(untrusted.whole, lo=1))
            r.set("view.window", (geometry, docks, settle))
        elif win is not None:
            r.note("view.window", "the saved window layout is not a mapping; the default "
                                  "layout is shown")

    def _commit(self, plan: ApplyPlan) -> None:
        """Set on the window what `plan` holds, in the order the window needs: the Links'
        names, offsets and stream settings before the timeline's domain, the active Link,
        cursors, the cursor, the register view, Bus Visualizer and Timing settings, view
        prefs, pane Links, the mode, each Link's own view, the cursor re-sync and the window
        layout. Reads no saved text but the Timing settings and the panes' own state, which
        their views read as they restore them."""
        win, get, where, active = self._win, plan.entries.get, plan.where, plan.active
        import_notes.extend([n for _, n in plan.notes])
        for spec_i, link_i in where.items():
            link, at = win._links[link_i], f"links[{spec_i}]"
            link.name = get(f"{at}.name", link.name)
            link.offset_ps = get(f"{at}.offset_ps", link.offset_ps)
            if link.view is not None and f"{at}.stream_colors" in plan.entries:
                link.view.stream_colors = get(f"{at}.stream_colors")
                link.view.stream_processing = get(f"{at}.stream_processing")
                link.view.even_timing = get(f"{at}.even_timing")
                if link.view.stream_processing or link.view.even_timing:   # panes drawn first
                    win._apply_stream_processing(link.view)
                    win._refresh_processed_views(link_i)
            # Device names and register maps are UI metadata (cheap). Hub depths were
            # already applied in the worker-thread factory, so there's no re-decode here.
            if f"{at}.device_names" in plan.entries:
                link.session.device_names = get(f"{at}.device_names")
            if f"{at}.device_regmaps" in plan.entries:
                for dev, pm in plan.entries[f"{at}.device_regmaps"].items():
                    link.session.set_peripheral_map(dev, pm)
                # The Commands table took a copy of the maps when the Link loaded, before
                # these: give it them, or its vendor register names stay unresolved.
                if link.view is not None and link.view.cmd_model is not None:
                    link.view.cmd_model.set_peripheral_maps(link.session.peripheral_maps)
        if win._cmd_all:                       # it draws through the per-Link models
            win._refresh_all_model()
        # The offsets are assigned directly, and each band's domain was computed as its Link
        # was added, at offset 0: recompute it once for all of them.
        win._update_timeline_domain()
        if 0 <= active < len(win._links):
            win.switch_link(active)
        win._push_stream_colors()              # switch_link is a no-op on the shown Link
        win._update_link_switcher()
        win._update_title()
        if "bookmarks" in plan.entries:
            # Cursors placed on the Links while they loaded are kept after the saved ones:
            # the first Link's load cleared the window's earlier ones.
            restored = BookmarkSet(get("bookmarks"))
            restored.merge(win._bookmarks_ctl.bookmarks)
            win._bookmarks_ctl.bookmarks = restored
            win._bookmarks_ctl.push()
        cur = get("cursor", win.cursor.sample)
        win.cursor.set_sample(cur)
        names, maps = get("register_view", (False, False))
        if win._session is not None:
            if names:
                win._reg_view.set_device_names(win._session.device_names)
            if maps:
                win._reg_view.set_peripheral_maps(win._session.peripheral_maps)
                win._reg_view.set_files(win._session.register_files_at(win.cursor.sample))
        if "authoring" in plan.entries:
            win._authoring.set_config(plan.entries["authoring"])
        if "timing" in plan.entries:
            win._timing_page.set_from_dict(plan.entries["timing"], source=self.source)
        self._commit_view_prefs(get)
        self._commit_pane_links(get, active)
        if "mode" in plan.entries:
            win._mode_mgr.switch_to(get("mode"))
        self._commit_link_views(plan)
        # The offsets moved the Links' mapping, so a remembered instant no longer applies,
        # and an unchanged cursor sample emits nothing: re-sync every pane and playhead at
        # the saved cursor on the saved active Link, before the saved zooms are restored.
        if 0 <= active < len(win._links) and win._session is not None:
            win._activate_link(active, resync=False)
            win._cursor_instant = None
            win._restore_cursor(cur)
        self._commit_window_view(get)

    def _commit_view_prefs(self, get) -> None:
        """The Bus Grid and Raw Capture prefs, through the widgets so their handlers run,
        then one render so the result holds whichever setters changed. A setting the plan
        leaves out (`ApplyPlan.without`) is left as it is."""
        win = self._win
        if get("view.grid_rows") is not None:
            win._grid_rows_edit.setText(str(get("view.grid_rows")))
            win._on_grid_rows_edit()
        for key, btn in (("view.tx_map", win._toggles_btn), ("view.tx_persist", win._persist_btn)):
            if get(key) is not None:
                btn.setChecked(get(key))
        if get("view.tx_start_row") is not None:
            win._tx_scroll.setValue(get("view.tx_start_row"))
        win._refresh_grid()

    def _commit_pane_links(self, get, active: int) -> None:
        win = self._win
        panes = get("view.pane_links")
        if panes is None:
            return
        for group, i in panes.items():
            if 0 <= i < len(win._links) and i != win._pane_link[group]:
                win.set_group_link(group, i)
        if get("view.commands_all"):
            win.set_commands_scope_all(True)
        if get("view.bottom_all"):
            win.set_bottom_scope_all(True)
        win._activate_link(active)            # the saved active Link, not the last set
        win._update_link_switcher()
        h = get("view.timeline_height")
        if h:
            win.resizeDocks([win._timeline_dock], [h], Qt.Vertical)

    def _commit_link_views(self, plan: ApplyPlan) -> None:
        """Each Link's own view: kept with the Link, and shown on the panes that show it
        now."""
        win = self._win
        for spec_i, link_i in plan.where.items():
            at, st = f"links[{spec_i}].view", win._links[link_i].view
            get = plan.entries.get            # an entry left out is kept as the user left it
            st.filters = get(f"{at}.commands.filters") or st.filters
            st.col_widths = get(f"{at}.commands.col_widths") or st.col_widths
            audio = get(f"{at}.audio")
            st.audio_view = audio if audio is not None else st.audio_view
            if f"{at}.capture" not in plan.entries:
                continue
            capture = get(f"{at}.capture")
            clock = get("view.show_clock")    # the default for a Link with none
            if clock is not None and "show_clock" not in (capture or {}):
                capture = {**(capture or {}), "show_clock": clock}
            st.capture_view = capture if capture is not None else st.capture_view
        for k, raw, audio_lane in win._bottom_lanes():
            st = win._links[k].view
            view_state.restore_audio(audio_lane, st.audio_view, zoom=not win._bottom_all,
                                     source=self.source)
            view_state.restore_capture(raw, st.capture_view, zoom=not win._bottom_all,
                                       source=self.source)
            audio_lane.shown_state = raw.shown_state = st
        if not win._cmd_all:
            k = win._pane_link["commands"]
            st = win._links[k].view
            with win._as_link(k):            # its kinds, not the active Link's
                if st.filters is not None:
                    win._restore_filters(st.filters, report=self.note)
                win._apply_column_widths(st.col_widths)

    def _commit_window_view(self, get) -> None:
        """The window-wide part of a saved view, after every Link is bound and the mode is
        set: the panes' own state, the timeline's zoom, and last the window and dock layout,
        applied again once the deferred layout passes have run."""
        win, src = self._win, self.source
        allc = get("view.all_links_commands")
        if win._cmd_all and allc is not None:
            snap, col_widths = allc
            if snap is not None:
                win._restore_filters(snap, kinds=win._all_kinds(),     # every Link's
                                     report=self.note)
            win._apply_column_widths(col_widths, report=self.note)
        view_state.restore_commands_header(win._cmd_view, get("view.commands_header"),
                                           source=src)
        view_state.restore_samples(win._sample_view, get("view.samples"), source=src)
        view_state.restore_registers(win._reg_view, get("view.registers"), source=src)
        view_state.restore_statistics(win._meas_view, get("view.statistics"), source=src)
        view_state.restore_timing(win._eye_view, get("view.timing_pane"), source=src)
        rng = get("view.timeline_ps")
        a = win._links.active_index
        if rng is not None and 0 <= a < min(len(win._ribbons), len(win._links)):
            link = win._links[a]
            win._ribbons[a].zoom_to(link.to_sample(rng[0]), link.to_sample(rng[1]))
        layout = get("view.window")
        if layout is not None:
            win._analysis_laid_out = True         # not the one-time default over it
            self._put_window(*layout)
            timers.after(0, win, lambda: self._put_window(*layout))

    def _put_window(self, geometry: bytes, docks: bytes, settle) -> None:
        """Restore the saved window geometry and pane layout; `settle` is the bottom dock's
        (name, height) to resize once the layout is restored, or None."""
        from PySide6.QtCore import QByteArray
        if geometry:
            self._win.restoreGeometry(QByteArray(geometry))
        if docks:
            self._win.restore_panes()
            self._win.restoreState(QByteArray(docks))
            if settle is not None:
                dock = next((d for d in self._win._dock_area if d.objectName() == settle[0]),
                            None)
                if dock is not None:
                    self._win._settle_bottom_height(dock, settle[1])



    def note(self, message: str) -> None:
        """An import warning for the workspace being applied (none outside apply_workspace)."""
        source = self.source
        if source is not None:
            import_notes.warn(source, message)

    def _locate_missing_captures(self, ws: Workspace, ws_path: str) -> Optional[set]:
        """Ask about each file a workspace names, a capture file or a config CSV, that is
        neither where the workspace says (relative to it) nor where it was when saved: Locate
        it, Skip that Link (it is not loaded and the rest open), or Cancel the open. Returns the indices of the Links
        skipped, or None on Cancel: nothing opens."""
        skipped: set = set()
        while True:
            missing = [m for m in ws.missing_files() if m[0] not in skipped]
            if not missing:
                return skipped
            i, key, saved = missing[0]
            what = ("config CSV" if key == "config_csv" or key.startswith(CSV_SECTION_KEY)
                    else "capture file")
            answer = self._ask_missing_capture(ws.links[i].name, saved, len(missing) - 1, what)
            if answer == "cancel":
                return None
            if answer == "skip":
                skipped.add(i)
                continue
            name = import_notes.source_name(saved)
            ext = os.path.splitext(name)[1]
            found, _ = QFileDialog.getOpenFileName(
                self._win, f"Locate {name}", os.path.dirname(os.path.abspath(ws_path)),
                f"{name} (*{ext});;All files (*)" if ext else "All files (*)")
            if found:
                ws.locate(i, key, found)

    def _ask_missing_capture(self, link_name: str, saved: str, others: int,
                             what: str = "capture file") -> str:
        """"locate", "skip" or "cancel" for one file a workspace cannot find: `what` names
        its kind, "capture file" or "config CSV"."""
        title = "Config CSV not found" if what == "config CSV" else "Capture not found"
        box = QMessageBox(QMessageBox.Warning, title,
                          f"{link_name}'s {what} was not found:\n{shown(saved)}",
                          parent=self._win)
        box.setTextFormat(Qt.PlainText)
        more = f" {others} other file(s) are also missing." if others else ""
        box.setInformativeText("Locate it, or skip this Link and open the rest." + more)
        locate = box.addButton("Locate…", QMessageBox.AcceptRole)
        skip = box.addButton("Skip This Link", QMessageBox.DestructiveRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(locate)
        box.exec()
        clicked = box.clickedButton()
        return "locate" if clicked is locate else "skip" if clicked is skip else "cancel"

    def keep_shown_views(self) -> None:
        """Leave what the panes on screen show with the Links they show it for."""
        for state, values in self._shown_views().values():
            for name, value in values.items():
                setattr(state, name, value)

    def _window_view_state(self) -> dict:
        """What a workspace records of the window, beyond each Link's own view."""
        from base64 import b64encode
        a = self._win._links.active_index
        timeline = None
        if 0 <= a < len(self._win._ribbons) and a < len(self._win._links):
            r = self._win._ribbons[a]
            lo, hi = r.view_range
            timeline = [self._win._links[a].to_ps(round(lo)),
                        self._win._links[a].to_ps(round(hi))]
        max_pane = self._win._max_pane
        window: Dict[str, Any] = {
            "geometry": b64encode(bytes(self._win.saveGeometry())).decode("ascii"),
            "docks": b64encode(bytes(max_pane["state"] if max_pane
                                     else self._win.saveState())).decode("ascii")}
        settle = self._win._max_pane["settle"] if self._win._max_pane else None
        if settle is not None:
            # All Links turned off while a pane is maximized: the arrangement put back is
            # resized after it is restored, so the workspace carries that resize too.
            window["bottom_settle"] = [settle[0].objectName(), int(settle[1])]
        out = {
            "window": window,
            "timeline_ps": timeline,
            "commands_header": view_state.commands_header_state(self._win._cmd_view),
            "samples": view_state.samples_state(self._win._sample_view),
            "registers": view_state.registers_state(self._win._reg_view),
            "statistics": view_state.statistics_state(self._win._meas_view),
            "timing_pane": view_state.timing_state(self._win._eye_view),
        }
        if self._win._cmd_all:
            out["all_links_commands"] = {
                "filters": view_state.filters_to_json(self._win._filter_snapshot()),
                "col_widths": self._win._command_column_widths()}
        return out





