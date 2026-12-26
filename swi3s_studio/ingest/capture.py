"""The Capture container: a SWI3S bus capture as two transition (edge) lists.

A capture is represented by the *edges* of the forwarded clock and the data
line, not per-sample data — the compact form a .sal / digital CSV decodes to,
and exactly what the decode core walks. Edge counts scale with bus activity,
not capture duration × sample rate.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional, Tuple

import numpy as np
import swi3score

from ..nputil import in_window

if TYPE_CHECKING:
    from .timebase import How


def hold_edges(edges: np.ndarray, name: str) -> np.ndarray:
    """`edges` as checked edges (`swi3score.checked_edges`): a read-only, non-decreasing uint64
    array below 2**63, checked once, that no caller can make writeable and that every
    decode-core source views without checking it again. Checked edges are returned as they
    are; a bytes-owned uint64 array is held without a copy; any other is copied once.
    ValueError or TypeError naming `name` for an array off that invariant, one that is not
    one-dimensional included. A reader holds each line this way as soon as it has read it,
    so the copy's peak is one line."""
    if np.ndim(edges) != 1:
        raise ValueError(f"{name} is a {np.ndim(edges)}-dimensional array; an edge array is "
                         f"one-dimensional")
    return swi3score.checked_edges(edges, name)


@dataclass
class Capture:
    """RULE: a Capture holds one copy of its edges, as checked edges (:func:`hold_edges`):
    built once, when the Capture is, and refused there with a ValueError naming `source`
    when an array is not a one-dimensional run of non-decreasing whole sample numbers below
    2**63. Every source,
    forwarded-clock or recovered-clock, views them or a run of them unchecked."""

    clock_edges: np.ndarray      # uint64 sample numbers, non-decreasing
    data_edges: np.ndarray       # uint64 sample numbers, non-decreasing
    initial_clock: bool          # clock level before the first edge
    initial_data: bool           # data level before the first edge
    sample_rate_hz: int
    # The bus is at a Cold Start's reset at the first edge: true for a generated capture
    # whose stream starts at the reset, false for a file read from disk and for any cut of
    # a capture (subcapture). The decode reads it as DecoderSettings.starts_at_cold_start,
    # together with a Cold Start bring-up it finds at the start.
    starts_at_reset: bool = False
    # the file or generator the edges came from, which every error names: a keyword
    # every construction gives
    source: str = field(kw_only=True)
    # How a rate reading decided `sample_rate_hz` (`timebase.RateReading.how`); None when no
    # reading did. A capture made from this one at the same rate keeps it.
    rate_how: Optional["How"] = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        self.clock_edges = hold_edges(self.clock_edges, f"{self.source}: clock_edges")
        self.data_edges = hold_edges(self.data_edges, f"{self.source}: data_edges")

    @property
    def duration_s(self) -> float:
        last = 0
        if self.clock_edges.size:
            last = max(last, int(self.clock_edges[-1]))
        if self.data_edges.size:
            last = max(last, int(self.data_edges[-1]))
        return last / self.sample_rate_hz if self.sample_rate_hz else 0.0

    def edges(self, line: str) -> np.ndarray:
        """The held edges of `line` ("clock" or "data") as int64 sample numbers: a read-only
        view, no copy (every edge is below 2**63)."""
        held = {"clock": self.clock_edges, "data": self.data_edges}[line]
        return held.view(np.int64)

    def window(self, line: str, lo, hi) -> np.ndarray:
        """The edges of `line` in [lo, hi) (`edges`, a read-only view; `nputil.in_window`)."""
        return in_window(self.edges(line), lo, hi)

    def exchanged(self) -> "Capture":
        """This capture with its clock and data lines exchanged, sharing their held edges."""
        return Capture(self.data_edges, self.clock_edges, self.initial_data, self.initial_clock,
                       self.sample_rate_hz, self.starts_at_reset, source=self.source,
                       rate_how=self.rate_how)

    def checked_edges(self) -> Tuple[np.ndarray, np.ndarray]:
        """(clock edges, data edges) as checked edges (the RULE). Every sample source is built
        over these, or over a contiguous run of them, and views them without checking them
        again."""
        return self.clock_edges, self.data_edges

    def sample_source(self) -> "swi3score.TransitionSampleSource":
        """Build the C++ ISampleSource that walks these edges at native speed, over the
        capture's checked edges (`checked_edges`)."""
        clock, data = self.checked_edges()
        return swi3score.TransitionSampleSource(
            clock, data,
            bool(self.initial_clock), bool(self.initial_data), int(self.sample_rate_hz),
        )

    def subcapture(self, start_sample: int, end_sample: int) -> "Capture":
        """A new Capture holding just the edges in ``[start_sample, end_sample)``,
        rebased so the window starts at sample 0. Each channel's initial level is the
        level it held AT `start_sample` (the parity of the edges before it), so the
        windowed capture reproduces the original signal over the range. Used to export
        a sub-range of a capture."""
        s0 = max(0, int(start_sample))
        s1 = int(end_sample)
        if s1 <= s0:
            raise ValueError(f"subcapture: end_sample ({s1}) must be past start ({s0})")

        def window(edges: np.ndarray, initial: bool):
            # Fold an edge landing exactly AT s0 into the initial level (side='right'):
            # it would otherwise become a rebased edge at sample 0 (a zero-length gap the
            # .sal v3 codec rejects). The level held from s0 is the parity of every edge
            # at/before it; kept edges are strictly inside the window, rebased to 0.
            lo = int(np.searchsorted(edges, s0, side="right"))    # edges at/before s0
            hi = int(np.searchsorted(edges, s1, side="left"))     # first edge at/after s1
            kept = edges[lo:hi].astype(np.int64) - s0             # rebased to 0 (all > 0)
            new_initial = bool(initial) ^ (lo % 2 == 1)           # level held at s0
            return np.ascontiguousarray(kept, dtype=np.uint64), new_initial

        clk, ic = window(self.clock_edges, self.initial_clock)
        dat, idt = window(self.data_edges, self.initial_data)
        return Capture(clk, dat, ic, idt, int(self.sample_rate_hz), source=self.source,
                       rate_how=self.rate_how)

