"""Workspace states for the codec tests: the shared oracle of the save/open round trip.

`states(seed)` draws in-domain workspaces: a Link count over 0..100, names in ASCII, non-ASCII
and at 2,000 characters, every row list from DECODE_INPUT_DOMAINS, register maps of 0 to
7,000 registers and a view nested up to MAX_DEPTH ± 2.
"""
from __future__ import annotations

import random

from swi3s_studio.session import DECODE_INPUT_DOMAINS
from swi3s_studio.untrusted import MAX_DEPTH
from swi3s_studio.workspace import LinkSpec, Workspace


def _in(rng: random.Random, name: str) -> int:
    lo, hi = DECODE_INPUT_DOMAINS[name]
    return rng.choice([lo, hi, rng.randint(lo, hi)])


def _regmap(n: int) -> dict:
    return {"_meta": {"name": "Amp"}, "registers": [
        {"name": f"R{i}", "address": f"0x{i:08X}", "reset": "0x00", "access": "RW",
         "fields": []} for i in range(n)]}


def _nested(depth: int) -> dict:
    out: dict = {}
    for _ in range(depth):
        out = {"n": out}
    return out


def state(rng: random.Random) -> Workspace:
    n_links = rng.choice([0, 1, 2, 64, 65, 100])
    name = rng.choice(["Amp", "Verstärker ✓", "x" * 2000])
    links = []
    for i in range(n_links):
        dev, port = _in(rng, "scrambler_device"), _in(rng, "port")
        links.append(LinkSpec(
            source={"type": "demo"}, name=f"{name} {i}",
            overlay=[[_in(rng, "section"), _in(rng, "device"), _in(rng, "address"),
                      _in(rng, "value")]],
            device_scramblers=[[dev, port, True]], even_timing=[[dev, port]],
            device_hub_depths={str(_in(rng, "device")): _in(rng, "hub_depth") or 1},
            device_regmaps={"1": _regmap(rng.choice([0, 10, 7000 if i == 0 else 0]))}))
    depth = rng.choice([0, MAX_DEPTH - 6, MAX_DEPTH - 2, MAX_DEPTH + 2])
    return Workspace(links=links, view={"deep": _nested(depth)} if depth else {})
