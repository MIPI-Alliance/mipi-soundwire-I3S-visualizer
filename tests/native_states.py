"""Oracle for the native objects' state contract (native/swi3score/Guard.h).

Each case runs in its own child process, so a crash is a failing result, not a lost run. The
child prelude builds a source of each kind (fbcse, memory, dlv), runs calls sequentially or
with one call parked at a test pause point (swi3score._pause_test), and prints one line the
test compares: ``REFUSED`` for a RuntimeError, ``ACCEPTED`` for a call that returned, or a
value signature. ``SIGNAL n`` reports a child killed by a signal.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import swi3score

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

KINDS = ("fbcse", "memory", "dlv")

PRE = textwrap.dedent('''
import sys, threading, time, hashlib
import numpy as np
import swi3score
from swi3s_studio.ingest.transitions import (build_capture_from_levels,
    build_dlv_capture_from_levels, DLV_ROW_RATE_HZ)

N = 64

def src(kind, n=N):
    if kind == "fbcse":
        cap = build_capture_from_levels(swi3score.make_demo_levels(n))
        return swi3score.TransitionSampleSource(np.asarray(cap.clock_edges, np.uint64),
            np.asarray(cap.data_edges, np.uint64), bool(cap.initial_clock),
            bool(cap.initial_data), int(cap.sample_rate_hz))
    if kind == "memory":
        return swi3score.MemorySampleSource(swi3score.make_demo_levels(n), 98_304_000, 4)
    d = swi3score.make_demo_levels_phy3(n)
    cap = build_dlv_capture_from_levels(d["levels"], d["row_columns"], 10.0, 491_520_000)
    return swi3score.DlvSampleSource(np.asarray(cap.clock_edges, np.uint64),
        bool(cap.initial_clock), 491_520_000, 4, 491_520_000 / (DLV_ROW_RATE_HZ * 4))

def settings(kind):
    s = swi3score.DecoderSettings(starts_at_cold_start=True)
    if kind == "dlv":
        s.dlv = True; s.forced_column_count = 4; s.cds_horizontal_start = 2
    return s

def decoded(kind):
    s = src(kind); d = swi3score.Decoder(s, settings(kind)); d.run(); return s, d

def sig(d):
    c = d.commands()
    h = hashlib.md5(repr([(x["start_sample"], x["data"]) for x in c]).encode()).hexdigest()[:8]
    a = d.audio_columns()
    ah = hashlib.md5(a["value"].tobytes() + a["start_sample"].tobytes()).hexdigest()[:8]
    return f"cmds={len(c)}:{h} audio={len(a['value'])}:{ah}"

def window(kind, s, d=None, at=-1):
    """A window read on source s: decode_symbols over segment `at`."""
    segs = d.segments() if d is not None else []
    seg = segs[at] if segs else {"column_count": 4 if kind == "dlv" else 2,
                                 "start_ui": 0, "row_base": 0, "cds_column": 2}
    cols, origin = seg["column_count"], seg["start_ui"]
    start = origin + 40 * cols if kind == "dlv" else origin
    return swi3score.decode_symbols(s, cols, 50, start, origin, seg["row_base"], 0,
                                    kind == "dlv", seg.get("cds_column", 2) or 2)

def call(fn):
    try:
        fn()
    except RuntimeError:
        return "REFUSED"
    return "ACCEPTED"

def during(point, holder, conflict):
    """Park `holder` (run on a thread) at `point`, make `conflict`, resume."""
    swi3score._pause_test(point)
    err = []
    def body():
        try:
            holder()
        except BaseException as e:   # reported below; a refused holder is a test failure
            err.append(repr(e))
    t = threading.Thread(target=body)
    t.start()
    deadline = time.time() + 30
    while not swi3score._paused_test():
        if time.time() > deadline or not t.is_alive():
            swi3score._pause_test("")
            print("NEVER-PARKED", err)
            raise SystemExit(0)
        time.sleep(0.001)
    try:
        r = call(conflict)
    finally:
        swi3score._resume_test()
        t.join()
    if err:
        return "HOLDER-FAILED " + err[0]
    return r
''')


def run_child(*parts: str, timeout: float = 120.0) -> str:
    """Run the prelude and `parts` (each dedented) in a child: the last line it printed, or
    ``SIGNAL n`` / ``EXC ...`` / ``TIMEOUT``."""
    # The child imports the swi3score this process imported (an instrumented build included),
    # then the tree; -P keeps the working directory off sys.path. The program goes on stdin, not
    # the command line: a single argument is capped (128 KiB on Linux, 32 Ki characters for a
    # whole Windows command line) and some programs embed a large capture.
    path = [os.path.dirname(swi3score.__file__), ROOT, os.environ.get("PYTHONPATH", "")]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(path))
    try:
        p = subprocess.run([sys.executable, "-P", "-"],
                           input=PRE + "".join(textwrap.dedent(p) for p in parts),
                           capture_output=True, text=True, timeout=timeout, cwd=ROOT, env=env)
    except subprocess.TimeoutExpired:
        return "TIMEOUT"
    if p.returncode < 0:
        return f"SIGNAL {-p.returncode}"
    if p.returncode != 0:
        tail = p.stderr.strip().splitlines() or ["?"]
        return "EXC " + tail[-1][:200]
    out = p.stdout.strip().splitlines()
    return out[-1] if out else ""
