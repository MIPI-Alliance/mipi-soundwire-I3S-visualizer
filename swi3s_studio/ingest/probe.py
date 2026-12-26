"""What a capture file is, before anything is decoded: the Open Capture dialog's Source.

`probe(paths)` reads what is bounded in memory: a .sal's zip directory and the block
headers of each digital channel (each blob is inflated once and nothing of it is kept, so
the time taken grows with the file), a header, the tail of a text file for its last
timestamp, and a capped prefix for edge counts.
Whatever a format cannot report that way is None, and the dialog
shows "—" rather than a guess.

A probe also says whether a time window is READ on its own (`windowed`: a .sal seeks its
block chain) or the file is read whole and cut afterwards (everything else), and roughly
what loading costs, so the dialog can say whether All fits.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .timebase import MAX_LINE_CHARS

# Edge arrays are uint64: one transition is 8 bytes once loaded.
_EDGE_BYTES = 8


@dataclass
class ProbedChannel:
    value: Any                   # what the loader takes: a channel number, column, ident, name, path
    label: str
    edges: Optional[int] = None  # transitions, if known
    approx: bool = False         # `edges` is an estimate (an upper bound, or a prefix count)


@dataclass
class CaptureProbe:
    kind: str                    # "sal", "saleae_binary", "digital_csv", "vcd", "wfm", "analog_csv"
    paths: List[str]
    format_label: str
    channels: List[ProbedChannel] = field(default_factory=list)
    sample_rate_hz: Optional[float] = None
    rate_guessed: bool = False   # the rate is a guess (`timebase.infer_rate`'s "guessed")
    rate_noted: bool = False     # a note on the rate read sends the user to type one
    times_only: bool = False     # the files store times and no rate (a .bin pair, a CSV)
    rate_required: bool = False  # the file declares rates that give none (a .sal)
    duration_s: Optional[float] = None
    windowed: bool = False       # a window is read without the rest of the file
    analog: bool = False         # volts, thresholded on load (per-channel hi/lo)
    two_file: bool = False       # the two channels are two files (.bin / .wfm pair)
    cost_all_bytes: Optional[int] = None   # rough peak to load ONE Link, all of it
    # A windowed read's model (saleae_sal.SalWindowModel) over every channel: the figure
    # the loader's guard prices a window by, taken for a Link's two (SalWindowModel.of).
    window_model: Any = None
    # Each channel's share of a whole load's peak, where a Link's cost is the sum over its
    # two channels; empty when a Link costs cost_all_bytes whichever two it loads.
    cost_by_channel: Dict[Any, int] = field(default_factory=dict)
    # The two channels cost_all_bytes and window_model price when no Link names its own.
    priced_pair: Tuple[Any, ...] = ()
    # What the file's headers show the loader will warn about (a .sal's chain notes,
    # saleae_sal.SalWindowModel.notes), as import warning texts.
    notes: List[str] = field(default_factory=list)

    @property
    def asks_rate(self) -> bool:
        """Whether Open Capture asks for the sample rate: the files store times and no rate,
        and the times gave no rate or a reading whose note sends the user to type one
        (`timebase.RateReading.asks_rate`); or the file declares rates that give none
        (`rate_required`, `saleae_sal.rate_undecided`)."""
        return (self.times_only and (not self.sample_rate_hz or self.rate_noted)
                or self.rate_required)

    @property
    def name(self) -> str:
        return " + ".join(os.path.basename(p) for p in self.paths)

    def cost_bytes(self, t0: Optional[float] = None, t1: Optional[float] = None,
                   channels: Optional[Sequence[Any]] = None) -> Optional[int]:
        """Rough peak to load one Link's [t0, t1) s (None: all), the Link loading
        `channels` (channel values; None: `priced_pair`). A windowed read is priced by the
        loader's own window model of those channels (saleae_sal.SalWindowModel.peak_bytes,
        the blocks the window decodes), so a window this calls fitting is one the loader's
        guard admits; any other format reads the whole file whatever the window. Each
        further Link from the file is loaded, and kept, as well: the dialog sums."""
        if self.cost_all_bytes is None:
            return None
        whole = self.cost_all_bytes
        if channels is not None and self.cost_by_channel:
            whole = sum(self.cost_by_channel.get(c, 0) for c in channels)
        if t0 is None or t1 is None or not self.windowed or not self.duration_s:
            return whole
        rate = float(self.sample_rate_hz or 0.0)
        if self.window_model is not None and rate > 0:
            # The samples the loader will be asked for (Session.window_samples: the
            # nearest samples, the end one past).
            s0, s1 = int(round(t0 * rate)), int(round(t1 * rate)) + 1
            pair = self.priced_pair if channels is None else channels
            return self.window_model.of(pair).peak_bytes(s0, s1)
        return int(whole * max(0.0, min(1.0, (t1 - t0) / self.duration_s)))

    def largest_window_s(self, budget_bytes: int,
                         cost: Optional[Callable[[float, float], Optional[int]]] = None
                         ) -> Optional[float]:
        """Length in seconds of the longest window from the capture start whose `cost`
        (default `cost_bytes`, one Link) is within `budget_bytes`; None when the cost or the
        length is unknown, or a window is not read on its own; 0.0 when no window fits."""
        cost = cost or self.cost_bytes
        span = float(self.duration_s or 0.0)
        if self.cost_all_bytes is None or not self.windowed or span <= 0:
            return None
        if (cost(0.0, span) or 0) <= budget_bytes:
            return span
        lo, hi = 0.0, span
        if (cost(0.0, 0.0) or 0) > budget_bytes:
            return 0.0
        for _ in range(60):                  # the cost is non-decreasing in the length
            mid = (lo + hi) / 2.0
            if (cost(0.0, mid) or 0) <= budget_bytes:
                lo = mid
            else:
                hi = mid
        return lo

    def busiest_pair(self, among=None):
        """(clock, data) indices to offer for a Link among channel indices `among` (default
        all), the busier as the clock (a forwarded clock toggles every UI).

        The wiring is read first, since edge counts alone cannot pair Links whose clocks
        run at different rates: when the channels pair up (an even number of them) and
        the adjacent pairs, in file order, look like Links, every pair's busier line
        busier than every pair's quieter one, the first pair is offered. Otherwise the
        busiest is the clock and data the busiest with under half its edges. File order
        when the counts are unknown."""
        idx = sorted(range(len(self.channels)) if among is None else among)
        if len(idx) < 2:
            raise ValueError("a capture needs at least two channels")
        edges = {i: self.channels[i].edges for i in idx}
        if all(e is None for e in edges.values()):
            return idx[0], idx[1]
        pairs = [(a, b) if (edges[a] or 0) > (edges[b] or 0) else (b, a)
                 for a, b in zip(idx[0::2], idx[1::2])]
        known = all(edges[c] is not None and edges[d] is not None for c, d in pairs)
        if known and len(idx) % 2 == 0 and min(edges[c] for c, _ in pairs) > max(edges[d] for _, d in pairs):
            return pairs[0]
        order = sorted(idx, key=lambda i: -1 if edges[i] is None else edges[i], reverse=True)
        clock = order[0]
        top = edges[clock] or 0
        data = next((i for i in order[1:] if edges[i] is not None and edges[i] * 2 < top),
                    order[1])
        return clock, data


def _last_line(path: str, max_tail: int = 1 << 16) -> str:
    """The file's last non-empty line, read from its end."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_tail))
        tail = f.read()
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if line:
            return line.decode("utf-8", errors="replace")
    return ""


def _probe_sal(path: str) -> CaptureProbe:
    from . import saleae_binary, saleae_sal
    info = saleae_sal.read_info(path)
    pr = CaptureProbe("sal", [path], "Logic 2 project (.sal)",
                      sample_rate_hz=float(info.sample_rate_hz) or None, windowed=True,
                      notes=info.notes + info.rate_notes + info.decided,
                      rate_required=saleae_sal.rate_undecided(info))
    try:
        cost = saleae_sal.estimate_cost(path)
        per = cost.per_channel
    except (OSError, ValueError) as e:            # a hint; the dialog works without
        cost, per = None, {}
        pr.notes.append(f"the memory a load takes cannot be estimated ({e})")
    pr.channels = [ProbedChannel(c, f"Channel {c}", per.get(c), approx=True)
                   for c in info.channels]
    # Two channels are loaded per Link, each Link priced by its own two (cost_bytes); with
    # none named, the pair the Open Capture dialog offers first (busiest_pair).
    two = ([pr.channels[i].value for i in pr.busiest_pair()] if len(pr.channels) >= 2
           else list(info.channels))
    pr.priced_pair = tuple(two)
    model = None
    try:
        model = saleae_sal.window_model(path)
        pr.notes.extend(model.notes)
        if model.span_samples and info.sample_rate_hz:
            pr.duration_s = model.span_samples / float(info.sample_rate_hz)
    except (OSError, ValueError) as e:
        pr.notes.append(f"the capture's length and windows cannot be read ({e})")
    try:
        spans = saleae_sal.v0_spans(path, info)
    except (OSError, ValueError, saleae_binary.UnsupportedSaleaeVersion) as e:
        spans = {}
        pr.notes.append(f"the version-0 channels' times cannot be read ({e})")
    pr.notes.extend(f"digital ch{ch}: {t}" for ch, s in spans.items() for t in s[3])
    loaded = {ch: spans[ch] for ch in two if ch in spans}      # in the order a load names them
    if loaded:
        # The span a load of the priced pair reads: from the earliest start to the latest
        # end, v3 chains' from sample 0.
        v0 = (max(s[1] for s in loaded.values()) - min(s[0] for s in loaded.values()))
        pr.duration_s = max(v0, pr.duration_s or 0.0)
        note = saleae_binary.v0_ends_note([(f"digital ch{ch}", s[2])
                                           for ch, s in loaded.items()])
        if note:
            pr.notes.append(note)
    if cost is not None:
        def share(c):
            frac = (per.get(c, 0) * _EDGE_BYTES / cost.est_edge_bytes
                    if cost.est_edge_bytes else 0.5)
            return int(cost.est_peak_bytes * min(1.0, max(frac, 0.0)))
        pr.cost_by_channel = {c: share(c) for c in info.channels}
        pr.cost_all_bytes = min(int(cost.est_peak_bytes), sum(share(c) for c in two))
        # A v0 blob has no block chain: a window is read whole, like the other formats.
        pr.windowed = cost.streamable
        if cost.streamable and model is not None and model.span_samples:
            pr.window_model = model
    return pr


# The times of each file of a .bin pair the probe reads its rate from (the load reads every
# time): the pair's rows, at most, that the digital CSV probe reads.
PROBE_TIMES = 1_000_000


def _probe_bin(paths: List[str]) -> CaptureProbe:
    from .. import import_notes
    from . import saleae_binary
    pr = CaptureProbe("saleae_binary", list(paths), "Saleae binary (.bin pair)",
                      two_file=True, times_only=True)
    try:
        saleae_binary.check_budget(paths[0], paths[1])
        chans, _ = saleae_binary.rate_channels(paths, PROBE_TIMES)
        reading = saleae_binary.rate_reading(
            {name: ch.times_s for name, ch in chans}, [ch.begin_time for _, ch in chans], [],
            " + ".join(import_notes.source_name(p) for p in paths))
    except (OSError, ValueError, saleae_binary.UnsupportedSaleaeVersion,
            saleae_binary.BinTooLargeError) as e:
        reading = None
        pr.notes.append(f"the sample rate cannot be read from the times ({e})")
    pr.sample_rate_hz = float(reading.rate_hz) if reading is not None else None
    pr.rate_guessed = reading is not None and reading.how == "guessed"
    pr.rate_noted = reading is not None and reading.asks_rate
    starts, ends, stated = [], [], []
    for p in paths:
        n = saleae_binary.transition_count(p)
        pr.channels.append(ProbedChannel(p, os.path.basename(p), n if n >= 0 else None))
        try:
            start, end, header_end, notes = saleae_binary.time_span(p)
        except (OSError, ValueError, saleae_binary.UnsupportedSaleaeVersion) as e:
            pr.notes.append(f"{os.path.basename(p)}: {e}")
            continue
        starts.append(start)
        ends.append(end)
        stated.append((os.path.basename(p), header_end))
        pr.notes.extend(f"{os.path.basename(p)}: {t}" for t in notes)
    note = saleae_binary.v0_ends_note(stated)
    if note:
        pr.notes.append(note)
    pr.duration_s = max(ends) - min(starts) if ends else None
    # The loader's own pre-flight figure, so "fits" here is what its guard admits.
    try:
        pr.cost_all_bytes = saleae_binary.predict_peak_bytes(paths[0], paths[1])
    except OSError:
        pr.cost_all_bytes = None
    return pr


def _probe_digital_csv(path: str) -> CaptureProbe:
    from . import digital_csv
    header = digital_csv.read_header(path)   # ValueError: empty, over-long, over-wide, non-text
    cols = list(range(1, len(header)))
    notes = []
    try:
        counts, reading = digital_csv.scan_reading(path)   # one bounded pass: counts and rate
    except (OSError, ValueError) as e:
        counts, reading = [], None
        notes.append(f"the transitions and the sample rate cannot be read ({e})")
    with open(path, "rb") as fb:
        sample = fb.read(64 << 10)
    rows = digital_csv.predict_rows(path, sample)
    pr = CaptureProbe("digital_csv", [path], "Digital CSV (.csv)", times_only=True,
                      notes=notes)
    # The counts read the first 2,000,000 rows: exact for a file that short, else a prefix.
    approx = rows > 2_000_000
    pr.channels = [ProbedChannel(c, header[c], counts[i] if i < len(counts) else None,
                                 approx=approx) for i, c in enumerate(cols)]
    pr.sample_rate_hz = float(reading.rate_hz) if reading is not None else None
    pr.rate_guessed = reading is not None and reading.how == "guessed"
    pr.rate_noted = reading is not None and reading.asks_rate
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            f.readline(MAX_LINE_CHARS)
            first = f.readline(MAX_LINE_CHARS).split(",")[0]
        last = _last_line(path).split(",")[0]
        scale = digital_csv.time_unit(header)[0]         # the Time column's unit, in seconds
        pr.duration_s = max(0.0, (float(last) - float(first)) * scale)
    except (OSError, ValueError) as e:
        pr.notes.append(f"the length cannot be read from the first and last rows ({e})")
    # The loader's own pre-flight figure, so "fits" here is what its guard admits.
    pr.cost_all_bytes = (digital_csv.predict_peak_bytes(rows, len(header), sample)
                         if rows else None)
    return pr


def _probe_vcd(path: str) -> CaptureProbe:
    from . import vcd
    info = vcd.read_info(path)
    sigs = info.scalar_signals
    idents = [s.ident for s in sigs]
    scanned = True
    try:
        per, truncated, t_read = vcd.transition_counts_until(path, idents, 2_000_000)
    except Exception:  # noqa: BLE001
        per, truncated, t_read, scanned = {}, False, 0, False
    pr = CaptureProbe("vcd", [path], "Value change dump (.vcd)")
    # The scan lists only signals that changed: one it read without a change has 0.
    pr.channels = [ProbedChannel(s.ident, s.name, per.get(s.ident, 0 if scanned else None),
                                 approx=truncated)
                   for s in sigs]
    tick = float(info.timescale_s or 0.0)
    pr.sample_rate_hz = float(info.sample_rate_hz) or None
    last = 0
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - (1 << 16)))
            for tok in f.read().split():
                if tok.startswith(b"#") and tok[1:].isdigit():
                    last = int(tok[1:])
        if tick and last:
            pr.duration_s = last * tick
    except Exception:  # noqa: BLE001
        pass
    two = sorted((v for v in per.values() if v), reverse=True)[:2]   # one Link's lines
    edges = sum(two)
    if truncated:
        # The counts cover #0 to #t_read: scale them to the dump's last time stamp.
        edges = int(edges * last / t_read) if (edges and last and t_read > 0) else 0
    pr.cost_all_bytes = edges * vcd.BYTES_PER_EDGE if edges else None
    return pr


def _probe_wfm(paths: List[str]) -> CaptureProbe:
    from . import wfm
    pr = CaptureProbe("wfm", list(paths), "Tektronix waveform (.wfm pair)", analog=True,
                      two_file=True)
    heads: List[Optional[dict]] = []
    for p in paths:
        try:
            heads.append(wfm.read_header(p))
        except (OSError, ValueError, NotImplementedError) as e:
            heads.append(None)
            pr.notes.append(f"{os.path.basename(p)}: {e}")
        pr.channels.append(ProbedChannel(p, os.path.basename(p)))
    good = [h for h in heads if h]
    if good:
        pr.sample_rate_hz = good[0]["sample_rate_hz"] or None
        pr.duration_s = max(h["duration_s"] for h in good)
        # The loader's own pre-flight figure (read_wfm prices the pair).
        pr.cost_all_bytes = wfm.predict_pair_peak_bytes(int(max(h["n_points"] for h in good)))
    return pr


def _probe_analog_csv(path: str) -> CaptureProbe:
    from . import analog_csv
    _pre, header, offset, _sample = analog_csv.scan_header(path)
    names = header[1:]
    pr = CaptureProbe("analog_csv", [path], "Analog CSV (.csv, scope export)", analog=True)
    pr.channels = [ProbedChannel(n, n) for n in names]
    try:
        import csv as _csv
        times = []
        with open(path, newline="", encoding="utf-8") as f:
            f.seek(offset)                   # the first data row, past the TIME header
            for row in _csv.reader(f):
                if row and row[0].strip():
                    times.append(float(row[0]))
                if len(times) >= 2000:
                    break
        if len(times) >= 2:
            import numpy as np
            dt = np.diff(np.asarray(times))
            dt = dt[dt > 0]
            if dt.size:
                pr.sample_rate_hz = 1.0 / float(np.median(dt))
        last = float(_last_line(path).split(",")[0])
        pr.duration_s = max(0.0, last - times[0]) if times else None
    except Exception:  # noqa: BLE001
        pass
    try:
        # The loader's own pre-flight figure, so "fits" here is what its guard admits.
        pr.cost_all_bytes = analog_csv.predict_peak_bytes(path)
    except Exception:  # noqa: BLE001
        pass
    return pr


def probe(paths: List[str]) -> CaptureProbe:
    """Probe the file(s) a user picked: one capture, or both files of a .bin / .wfm pair.
    Raises ValueError for a pick that is not one capture (one .wfm, three files, a
    Visualizer config CSV) with a message the dialog can show."""
    paths = list(paths)
    if not paths:
        raise ValueError("no file chosen")
    low = [p.lower() for p in paths]
    bins = [p for p, lp in zip(paths, low) if lp.endswith(".bin")]
    wfms = [p for p, lp in zip(paths, low) if lp.endswith(".wfm")]
    if len(paths) == 2 and len(bins) == 2:
        return _probe_bin(bins)
    if len(paths) == 2 and len(wfms) == 2:
        return _probe_wfm(wfms)
    if len(paths) > 2 or (len(paths) == 2 and (bins or wfms)):
        # Not quietly the pair out of a bigger pick: the rest would be ignored unseen.
        raise ValueError("Select one capture file, or both files of one .bin / .wfm pair "
                         "and nothing else.")
    if wfms or bins:
        raise ValueError("A .bin or .wfm capture is two files, one channel each: select "
                         "BOTH files together.")
    if len(paths) > 1:
        raise ValueError("Select one capture file (or both files of a .bin / .wfm pair).")
    path, lp = paths[0], low[0]
    if lp.endswith(".sal"):
        return _probe_sal(path)
    if lp.endswith(".vcd"):
        return _probe_vcd(path)
    if lp.endswith(".csv"):
        from . import analog_csv, visualizer_csv
        if visualizer_csv.is_config_file(path):
            raise ValueError("This looks like a Visualizer config CSV, not a capture.\n\n"
                             "Open it in the Bus Visualizer with File ▸ Open Visualizer CSV.")
        if analog_csv.is_analog_csv(path):
            return _probe_analog_csv(path)
        return _probe_digital_csv(path)
    raise ValueError(f"{os.path.basename(path)}: not a capture format this app opens "
                     f"(.sal, .csv, .vcd, or a .bin / .wfm pair).")
