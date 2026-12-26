"""What a Link's decode inputs will be once its re-decodes land, and when the window may act on
its decode.

- `INPUTS` is the one table of decode inputs a re-decode sets: how to read each on a Session,
  how a re-decode's fork applies it, and how a saved workspace records it.
- A re-decode request records the whole value of every input it sets (`LoadRequest.sets`);
  `build_fn` makes the worker's change from that record, so what a request sets and what the
  worker writes are the same data.
- `effective` is the value an input will hold once every running and queued re-decode of the
  Session lands.
- `when_idle`: an action that reads the decode runs when no load is running or queued; actions
  take effect in the order asked; no load starts while such an action is running, so none
  lands under its dialog. A waiting action keeps the Session, the cursor sample and the
  arguments it was asked with; only values derived from the decode are read when it runs.
"""
from __future__ import annotations

import functools
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Tuple, Union

from ..session import CSV_SECTION_KEY
from . import timers

logger = logging.getLogger(__name__)

Key = Union[str, Tuple[str, Optional[int]]]     # an input's name, or (name, section) for a regional one


def _patch(source: dict, key: str, value) -> None:
    if value is None:
        source.pop(key, None)
    else:
        source[key] = value


def _forced_source(source: dict, section, cols) -> None:
    pins = {k: v for k, v in (source.get("forced_column_sections") or {}).items()
            if k != str(section)}
    if cols:
        pins[str(section)] = int(cols)
    _patch(source, "forced_column_sections", dict(sorted(pins.items())) or None)


@dataclass(frozen=True)
class Input:
    """A decode input: `live(session, section)` reads it, `apply(fork, section, value)` sets
    it on a re-decode's fork, and `record(source, section, value)` writes it into a source
    descriptor (None: the workspace records it outside the source)."""
    name: str
    live: Callable[[Any, Any], Any]
    apply: Callable[[Any, Any, Any], None]
    record: Optional[Callable[[dict, Any, Any], None]] = None
    regional: bool = False


INPUTS = {i.name: i for i in (
    Input("scramblers", lambda s, _k: dict(s.scrambler_overrides),
          lambda f, _k, v: f.set_scrambler_overrides(v)),
    Input("hub_depths", lambda s, _k: dict(s.hub_depths),
          lambda f, _k, v: f.set_hub_depths(v)),
    Input("register_overrides", lambda s, _k: dict(s.register_overrides),
          lambda f, _k, v: f.set_register_overrides(v)),
    Input("ssp_row", lambda s, _k: int(s.source.get("ssp_row", -1)),
          lambda f, _k, v: f.set_ssp_row(v),
          lambda src, _k, v: _patch(src, "ssp_row", v if v >= 0 else None)),
    Input("forced_columns", lambda s, k: int(s.forced_column_sections.get(k, 0)),
          lambda f, k, v: f.force_column_count_in(k, v), _forced_source, regional=True),
    Input("config_csv",
          lambda s, k: (s.config_csv if k is None else s.csv_sections.get(k, "")) or None,
          lambda f, k, v: f.apply_config_csv(v) if k is None else f.apply_config_csv_in(k, v),
          lambda src, k, v: _patch(src, "config_csv" if k is None else f"{CSV_SECTION_KEY}{k}",
                                   v or None),
          regional=True),
)}


def _input(key: Key) -> Tuple[Input, Any]:
    return (INPUTS[key[0]], key[1]) if isinstance(key, tuple) else (INPUTS[key], None)


def build_fn(sets: Mapping[Key, Any]) -> Callable:
    """The worker's change for a re-decode that sets `sets`: each input applied to the fork,
    in the order recorded."""
    def build(fork, sets=dict(sets)):
        for key, value in sets.items():
            inp, section = _input(key)
            inp.apply(fork, section, value)
        return fork
    return build


@dataclass(frozen=True)
class LoadRequest:
    """One load the window runs or has queued. `kind` is "open", "add" or "redecode"; a
    re-decode forks `session` and sets `sets`, the whole value of each input it changes."""
    factory: Callable
    after: Optional[Callable]
    kind: str
    session: Any = None
    on_fail: Optional[Callable] = None
    sets: Mapping[Key, Any] = field(default_factory=dict)
    holds_audio_view: bool = False
    status: str = ""                 # the message its landing writes
    said: str = ""                   # the status line when it was asked for
    before: Optional[Callable] = None    # runs as it lands, before the window changes

    def supersedes(self, other: "LoadRequest") -> bool:
        """Whether this request makes the queued `other` pointless: a re-decode of the same
        Session whose inputs include every input `other` sets."""
        return (self.kind == other.kind == "redecode" and other.session is self.session
                and bool(other.sets) and set(other.sets) <= set(self.sets))


def requests(win) -> list:
    """The window's running request, if any, then its queued ones, in order."""
    running = [win._load_request] if win._load_thread is not None and win._load_request else []
    return running + list(win._load_pending or [])


def pending(win, session=None) -> bool:
    """Whether a load is running or queued (of `session`, when given)."""
    return any(session is None or r.session is session for r in requests(win))


def effective(win, session, key: Key):
    """The value `key` will hold on `session` once every running and queued re-decode of it
    lands: the last of their `sets[key]`, else the live value."""
    for r in reversed(requests(win)):
        if r.kind == "redecode" and r.session is session and key in r.sets:
            return r.sets[key]
    inp, section = _input(key)
    return inp.live(session, section)


def effective_source(win, session) -> dict:
    """`session.source` with each input it records replaced by its effective value."""
    src = dict(session.source)
    keys = {k for r in requests(win) if r.kind == "redecode" and r.session is session
            for k in r.sets}
    for key in keys:
        inp, section = _input(key)
        if inp.record is not None:
            inp.record(src, section, effective(win, session, key))
    return src


@dataclass
class Waiting:
    """An action asked for while it could not run. A per-Link action runs as the Session and
    at the cursor sample it was asked with, and not at all once that Link is removed; a
    window action (`per_link` False, Save) runs as the window is when its turn comes."""
    run: Callable[[], None]
    reads_decode: bool
    what: str
    session: Any
    sample: int
    saves: bool = False
    per_link: bool = True


def run_after_pending(win, fn: Callable[[], None], *, reads_decode: bool, what: str,
                      saves: bool = False, per_link: bool = True,
                      session: Any = None, first: bool = False) -> None:
    """Run `fn` now if nothing is waiting and it may run, else append it to the window's wait
    list and say so in the status line, as a landing message the next landing replaces.
    `session` is the Session it acts on (default: the active Link's). With `first` it runs
    ahead of the waiting actions and waits at the head of the list: an action that a waiting
    action asks for as it runs keeps that action's place in request order."""
    entry = Waiting(fn, reads_decode, what, win._session if session is None else session,
                    int(win.cursor.sample), saves, per_link)
    if (first or not win._waiting) and not (reads_decode and pending(win)):
        _run(win, entry, bound=False)
        return
    if first:
        win._waiting.insert(0, entry)
    else:
        win._waiting.append(entry)
    line = f"{what} waits for the re-decode to land."
    win._landing_line, win._landing_base = line, None
    win._status.setText(line)
    if not pending(win) and not win._draining:
        timers.after(0, win, win._drain_waiting)    # no landing will drain it


def _run(win, entry: Waiting, bound: bool = True) -> None:
    """Run `entry` under an output dialog (`_output_dialog`); a waiting per-Link one runs as
    its Session's Link at the sample it was asked at, or not at all if that Link is gone."""
    if not bound or not entry.per_link:
        with win._output_dialog():
            entry.run()
        return
    index = win._links.index_of(entry.session)
    if index < 0:
        win._status.setText(f"{entry.what} was not run: its Link was removed.")
        return
    with win._as_link(index):
        here = win.cursor.sample
        win.cursor.rebase(entry.sample)
        try:
            with win._output_dialog():
                entry.run()
        finally:
            if win.cursor.sample == entry.sample:
                win.cursor.rebase(here)


def drain(win) -> None:
    """Run the wait list from its head while the head may run: a head that reads the decode
    waits while a load is running or queued. An action that raises is logged and named in the
    status line, and the actions after it still run."""
    if win._draining:
        return
    win._draining = True
    try:
        while win._waiting and not win._closing:
            head = win._waiting[0]
            if head.reads_decode and pending(win):
                return
            win._waiting.pop(0)
            try:
                _run(win, head)
            except Exception as exc:  # noqa: BLE001 - reported; the list behind it still runs
                logger.exception("%s failed", head.what)
                win._status.setText(f"{head.what} failed: {exc}")
    finally:
        win._draining = False


def drop_waiting(win, why: str) -> None:
    """Empty the wait list, first running each waiting Save (it reads inputs only, through
    `effective`), and name in the status line what was not run."""
    entries, win._waiting = list(win._waiting), []
    for e in entries:
        if e.saves:
            _run(win, e)
    lost = [e.what for e in entries if not e.saves]
    if lost:
        win._status.setText(f"Not run ({why}): {', '.join(lost)}.")


def when_idle(what: str, *, reads_decode: bool = True, saves: bool = False,
              bind: Optional[Callable[..., Tuple[Any, dict]]] = None):
    """Decorate a MainWindow action named `what` in the status line: it runs through
    `run_after_pending`. `bind(win, *args, **kwargs)` runs at the request and returns the
    Session the action acts on and the keyword arguments it runs with, in place of the asked
    ones: every value the action reads that is not derived from the decode is bound there."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(win, *args, **kwargs):
            session = None
            if bind is not None:
                session, kwargs = bind(win, *args, **kwargs)
            run_after_pending(win, functools.partial(fn, win, *args, **kwargs),
                              reads_decode=reads_decode, what=what, saves=saves,
                              session=session)
        wrapper.when_idle = True           # type: ignore[attr-defined]
        return wrapper
    return deco
