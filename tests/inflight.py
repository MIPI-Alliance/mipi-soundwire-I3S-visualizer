"""Holding a re-decode in flight: the shared harness of the decode-state family tests.

`hold(win)` parks every re-decode the window starts at a barrier on its worker thread, before
its change is made to the fork, until `release()`; the GUI thread runs on meanwhile, so an action
taken in between meets a running (and, after a second request, a queued) re-decode.
`sequential` is the oracle: the same requests and action with each re-decode run to its
landing at the request.
"""
from __future__ import annotations

import functools
import threading
from contextlib import contextmanager

from conftest import pump_loads


class Held:
    """The barrier the held re-decodes wait at."""

    def __init__(self, win):
        self.win = win
        self.gate = threading.Event()

    def release(self) -> None:
        self.gate.set()
        pump_loads(self.win)


@contextmanager
def hold(win, monkeypatch, kind: str = "redecode"):
    """Park each load of `kind` ("redecode", or "add" for the Links after the first of a
    workspace open) started inside the block until `held.release()`; the block's end
    releases any still parked."""
    held = Held(win)
    real = win._load_async

    def load_async(factory, *a, **kw):
        if kw.get("kind", a[1] if len(a) > 1 else None) == kind:
            build = factory

            @functools.wraps(build)            # the worker reads its signature
            def factory(*fa, **fk):
                held.gate.wait(60)
                return build(*fa, **fk)
        return real(factory, *a, **kw)
    monkeypatch.setattr(win, "_load_async", load_async)
    try:
        yield held
    finally:
        held.gate.set()
        pump_loads(win)
        monkeypatch.setattr(win, "_load_async", real)


def sequential(win, steps) -> None:
    """Run `steps` (callables of the window) in order, each re-decode landing before the
    next step."""
    for step in steps:
        step(win)
        pump_loads(win)


def inputs(win) -> list:
    """Every Link's decode inputs, read off its Session."""
    return [{"scramblers": dict(s.scrambler_overrides), "hub_depths": dict(s.hub_depths),
             "register_overrides": dict(s.register_overrides),
             "ssp_row": s.source.get("ssp_row", -1),
             "forced_columns": dict(s.forced_column_sections),
             "config_csv": (s.config_csv, dict(s.csv_sections))}
            for s in (link.session for link in win._links)]
