"""Timing model inputs over the ranges the Timing page admits, for the family tests.

- `boundary_inputs(full)`: F_CLK × duty × placement × clock flight × EDE × handover UIs, each
  flight kept only where its bus length (flight · UI · v) is within the page's 0–10000 cm.
  With `full` False every F_CLK, flight and placement is crossed and the other dimensions
  rotate with the point's index (the first that fits the bus range), so each value of each
  dimension still occurs.
- `random_inputs(seed, n)`: seeded points over the page's ranges (bus 0–10000 cm, F_CLK
  0.001–27 MHz) and the model's discrete choices.
- `control_inputs()`: flights below UI/2, at which every leg builds on every model version.
"""
from __future__ import annotations

import itertools
import random
from dataclasses import replace
from typing import Iterator, NamedTuple

from swi3s_studio.timing import CalcInputs

BUS_MAX_CM = 10000.0            # the page's bus-length box maximum
F_MAX_MHZ = 27.0                # the page's F_CLK box maximum
F_MIN_MHZ = 0.001               # the page's F_CLK box minimum

F_CLKS = (1.0, 6.0, 13.2, 19.2, 27.0)
DUTIES = (0.42, 0.45, 0.5)
PLACEMENTS = ("unknown", "driver_near", "driver_far", "both_far", "both_near")
# Clock flights to the far pin, in UIs: either side of UI/2, whole and non-whole folds.
FLIGHTS_UI = (0.5 - 1e-6, 0.5, 0.5 + 1e-6, 1.0, 1.5, 1.76, 2.5, 2.7, 5.5, 10.0, 20.0, 40.0)
EDES = ((False, False), (True, False), (False, True))
HANDOVERS = (1.0, 2.0)
SPECS = ("SWI3S_PHY2", "SW13_1V2")


class Point(NamedTuple):
    inp: CalcInputs
    flight_ui: float            # the clock's flight to the far pin, in UIs (0 for "both_near")


def at_flight(base: CalcInputs, flight_ui: float) -> CalcInputs | None:
    """`base` with the bus length that puts the clock `flight_ui` UIs from the Manager, or None
    where that length is past the page's maximum."""
    cm = flight_ui * base.UI_ns() * base.vPCB_cm_per_ns
    if cm > BUS_MAX_CM * (1 + 1e-12):
        return None
    return replace(base, bus_length_cm=min(cm, BUS_MAX_CM))


def boundary_inputs(full: bool = False) -> Iterator[Point]:
    others = list(itertools.product(DUTIES, EDES, HANDOVERS))
    for k, (f, flight, place) in enumerate(itertools.product(F_CLKS, FLIGHTS_UI, PLACEMENTS)):
        found = False
        for duty, (m_ede, p_ede), ho in others[k % len(others):] + others[:k % len(others)]:
            base = CalcInputs(F_CLK_target_MHz=f, duty_min=duty, pp_placement=place,
                              Man_ede=m_ede, Per_ede=p_ede, handover_UIs=ho)
            inp = at_flight(base, flight)
            if inp is not None and not (found and not full):
                found = True
                yield Point(inp, 0.0 if place == "both_near" else flight)


def control_inputs() -> Iterator[Point]:
    """Flights below UI/2 over F_CLK × placement × mismatch."""
    for f, place, mis, flight in itertools.product(
            (1.0, 6.0, 13.2, 27.0), PLACEMENTS, (0.0, 0.1), (0.0, 0.1, 0.25, 0.4, 0.499)):
        base = CalcInputs(F_CLK_target_MHz=f, pp_placement=place, vPCB_err_frac=mis)
        inp = at_flight(base, flight)
        assert inp is not None
        yield Point(inp, 0.0 if place == "both_near" else flight)


def random_inputs(seed: int, n: int) -> Iterator[Point]:
    rng = random.Random(seed)
    for _ in range(n):
        f = F_MIN_MHZ * (F_MAX_MHZ / F_MIN_MHZ) ** rng.random()      # log-uniform
        m_ede, p_ede = rng.choice(EDES)
        base = CalcInputs(
            F_CLK_target_MHz=f, duty_min=rng.choice(DUTIES), pp_placement=rng.choice(PLACEMENTS),
            Man_ede=m_ede, Per_ede=p_ede, handover_UIs=rng.choice((0.0, 1.0, 2.0)),
            vPCB_err_frac=rng.choice((0.0, 0.05, 0.1, 0.25)),
            Man_spec=rng.choice(SPECS), Per_spec=rng.choice(SPECS),
            bus_length_cm=rng.choice((rng.uniform(0.0, BUS_MAX_CM), rng.uniform(0.0, 60.0))))
        flight = (0.0 if base.pp_placement == "both_near"
                  else base.bus_length_cm / base.vPCB_cm_per_ns / base.UI_ns())
        yield Point(base, flight)
