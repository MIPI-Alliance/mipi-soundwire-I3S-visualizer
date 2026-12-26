"""The records of the Timing diagrams' layout tests (`test_timing_family_layout.py`) that
depend on the platform's fonts, keyed by `sys.platform`: each platform's own measurement,
read through `platform()`, which fails on a platform with no record of its own. Each record
holds for the CPU architecture and the default font it was measured with (`MACHINE`, `FONT`,
`record_mismatch`).
"""
import sys


def platform() -> str:
    """The running platform's key in every record of this module (`sys.platform`). Raises
    LookupError on a platform none of them holds."""
    key = sys.platform
    if key not in CROSSING:
        raise LookupError(f"no timing layout record for the platform {key!r}: measure its "
                          f"crossing set and placements and add them here")
    return key


# The points of every crossing scan where a leader crosses another at every row height and
# with every further tier of its chain lane (`inequality_diagram._TIER_MORE`), where growing
# does not free it, on each platform. Each is a strict expected failure there: a point outside
# its platform's set that crosses fails, and a point in it that stops crossing fails, so each
# set only shrinks.
CROSSING = {
    "darwin": frozenset({
        "EDE PP_hold 380",
        "EDE PP_hold 462",
        "SoundWire Manager PM_hold 380",
        "SoundWire Manager PM_hold 462",
        "SoundWire Manager PP_hold 380",
        "SoundWire Manager PP_hold 462",
        "SoundWire Peripheral PM_hold 380",
        "SoundWire Peripheral PM_hold 462",
        "SoundWire Peripheral PM_hold 900",
        "SoundWire Peripheral PP_contention 380",
        "SoundWire Peripheral PP_contention 600",
        "SoundWire Peripheral PP_hold 380",
        "SoundWire Peripheral PP_hold 462",
        "SoundWire Peripheral PP_hold 600",
        "all high SW13_1V2 462 MP_contention",
        "all high SW13_1V2 462 MP_setup",
        "all high SW13_1V2 462 PM_contention",
        "all high SW13_1V2 462 PM_hold",
        "all high SW13_1V2 462 PM_hold_ho",
        "all high SW13_1V2 462 PP_hold_ho",
        "all high SW13_1V2 462 PP_setup",
        "all high SW13_1V2 462 keeper_Per",
        "all high SWI3S_PHY2 462 MP_contention",
        "all high SWI3S_PHY2 462 PM_contention",
        "all high SWI3S_PHY2 462 PM_hold",
        "all high SWI3S_PHY2 462 PM_hold_ho",
        "all high SWI3S_PHY2 462 PM_setup_ho",
        "all high SWI3S_PHY2 462 PP_contention",
        "all high SWI3S_PHY2 462 PP_hold",
        "all high SWI3S_PHY2 462 PP_hold_ho",
        "all high SWI3S_PHY2 462 PP_setup_ho",
        "all high SWI3S_PHY2 462 keeper_Per",
        "axis numbers 2.0 SWI3S_PHY2 462 PM_hold",
        "band flight at its maxima SWI3S_PHY2 462 PM_hold",
        "band panel heading at its maxima SWI3S_PHY2 462 PM_hold",
        "band signal row head at its maxima SWI3S_PHY2 462 PM_hold",
        "band time axis at its maxima SWI3S_PHY2 462 PM_hold",
        "band title at its maxima SWI3S_PHY2 462 PM_hold",
        "default PM_hold 462",
        "default PP_hold 380",
        "driver far PM_hold 462",
        "driver far PP_hold 380",
        "driver far PP_hold 462",
        "keeper slow PM_hold_ho 900",
        "keeper slow PP_hold 1580",
        "keeper slow PP_hold 600",
        "keeper slow PP_hold_ho 1200",
        "keeper slow PP_hold_ho 2400",
        "maximized PM_hold whole 900",
        "maximized PM_hold whole 966",
        "peripherals apart PM_hold 462",
        "peripherals apart PP_hold 380",
        "peripherals apart PP_hold 462",
        "reduced PM_hold whole 380",
        "short and long PP_hold 380",
        "turn-on late MP_contention 462",
        "turn-on late PM_hold 462",
        "turn-on late PP_hold 380",
        "turn-on late PP_hold_ho 462",
        "turn-on late PP_hold_ho 600",
    }),
    "linux": frozenset({
        "EDE PM_hold 380",
        "EDE PM_hold 462",
        "EDE PP_hold 380",
        "SoundWire Manager PM_hold 380",
        "SoundWire Manager PM_hold 462",
        "SoundWire Manager PP_hold 380",
        "SoundWire Manager PP_hold 462",
        "SoundWire Manager PP_hold 600",
        "SoundWire Peripheral PM_hold 380",
        "SoundWire Peripheral PM_hold 462",
        "SoundWire Peripheral PM_hold_ho 380",
        "SoundWire Peripheral PP_hold 380",
        "SoundWire Peripheral PP_hold 462",
        "SoundWire Peripheral PP_hold_ho 1580",
        "all high SW13_1V2 462 MP_contention",
        "all high SW13_1V2 462 MP_setup",
        "all high SW13_1V2 462 MP_setup_ho",
        "all high SW13_1V2 462 PM_contention",
        "all high SW13_1V2 462 PM_hold",
        "all high SW13_1V2 462 PM_hold_ho",
        "all high SW13_1V2 462 PM_setup_ho",
        "all high SW13_1V2 462 PP_contention",
        "all high SW13_1V2 462 PP_hold",
        "all high SW13_1V2 462 PP_hold_ho",
        "all high SW13_1V2 462 PP_setup",
        "all high SW13_1V2 462 PP_setup_ho",
        "all high SW13_1V2 462 keeper_Per",
        "all high SWI3S_PHY2 462 MP_contention",
        "all high SWI3S_PHY2 462 MP_hold_ho",
        "all high SWI3S_PHY2 462 MP_setup",
        "all high SWI3S_PHY2 462 MP_setup_ho",
        "all high SWI3S_PHY2 462 PM_contention",
        "all high SWI3S_PHY2 462 PM_hold",
        "all high SWI3S_PHY2 462 PM_hold_ho",
        "all high SWI3S_PHY2 462 PM_setup_ho",
        "all high SWI3S_PHY2 462 PP_hold",
        "all high SWI3S_PHY2 462 PP_hold_ho",
        "all high SWI3S_PHY2 462 PP_setup",
        "all high SWI3S_PHY2 462 PP_setup_ho",
        "all high SWI3S_PHY2 462 keeper_Per",
        "axis numbers 2.0 SWI3S_PHY2 462 PM_hold",
        "band flight at its maxima SWI3S_PHY2 462 PM_hold",
        "band panel heading at its maxima SWI3S_PHY2 462 PM_hold",
        "band time axis at its maxima SWI3S_PHY2 462 PM_hold",
        "band title at its maxima SWI3S_PHY2 462 PM_hold",
        "default PM_hold 380",
        "default PM_hold 462",
        "driver far PM_hold 380",
        "driver far PM_hold 462",
        "driver far PP_hold 380",
        "driver far PP_hold 462",
        "keeper slow PM_hold_ho 1580",
        "keeper slow PM_hold_ho 380",
        "keeper slow PM_hold_ho 900",
        "keeper slow PP_hold 1580",
        "keeper slow PP_hold 380",
        "keeper slow PP_hold 462",
        "keeper slow PP_hold 600",
        "keeper slow PP_hold 900",
        "maximized PM_hold whole 900",
        "maximized PM_hold whole 966",
        "peripherals apart PM_hold 380",
        "peripherals apart PM_hold 462",
        "peripherals apart PP_hold 380",
        "peripherals apart PP_hold 462",
        "short and long PM_hold 380",
        "turn-on late PM_hold 380",
        "turn-on late PM_hold 462",
        "turn-on late PM_hold_ho 380",
        "turn-on late PP_hold_ho 380",
        "turn-on late PP_hold_ho 462",
        "turn-on late PP_hold_ho 600",
    }),
    "win32": frozenset({
        "EDE PP_hold 380",
        "SoundWire Manager PM_hold 380",
        "SoundWire Manager PP_hold 380",
        "SoundWire Manager PP_hold 462",
        "SoundWire Manager PP_hold 600",
        "SoundWire Peripheral PM_hold 380",
        "SoundWire Peripheral PM_hold 462",
        "SoundWire Peripheral PP_hold 380",
        "SoundWire Peripheral PP_hold 462",
        "all high SW13_1V2 462 MP_contention",
        "all high SW13_1V2 462 MP_setup",
        "all high SW13_1V2 462 MP_setup_ho",
        "all high SW13_1V2 462 PM_contention",
        "all high SW13_1V2 462 PM_hold",
        "all high SW13_1V2 462 PM_setup_ho",
        "all high SW13_1V2 462 PP_hold",
        "all high SW13_1V2 462 PP_hold_ho",
        "all high SW13_1V2 462 PP_setup",
        "all high SW13_1V2 462 keeper_Per",
        "all high SWI3S_PHY2 462 MP_contention",
        "all high SWI3S_PHY2 462 MP_setup_ho",
        "all high SWI3S_PHY2 462 PM_contention",
        "all high SWI3S_PHY2 462 PM_hold",
        "all high SWI3S_PHY2 462 PM_hold_ho",
        "all high SWI3S_PHY2 462 PM_setup_ho",
        "all high SWI3S_PHY2 462 PP_contention",
        "all high SWI3S_PHY2 462 PP_hold",
        "all high SWI3S_PHY2 462 PP_hold_ho",
        "all high SWI3S_PHY2 462 PP_setup",
        "all high SWI3S_PHY2 462 keeper_Per",
        "band chain lanes at its maxima SWI3S_PHY2 462 PM_hold",
        "band dimension lane at its maxima SWI3S_PHY2 462 PM_hold",
        "band flight at its maxima SWI3S_PHY2 462 PM_hold",
        "default PP_hold 380",
        "driver far PP_hold 380",
        "keeper slow PM_hold_ho 1580",
        "keeper slow PM_hold_ho 900",
        "keeper slow PP_hold 1580",
        "keeper slow PP_hold 900",
        "peripherals apart PP_hold 380",
        "turn-on late PP_hold 380",
        "turn-on late PP_hold_ho 600",
    }),
}


# The default font family each platform's records were measured with: the family
# `QFontInfo(QFont())` resolves to under the offscreen platform, as tests/conftest.py sets it
# up, which lays out every diagram label. A run whose font differs reads another layout than
# the records hold (`font_mismatch`).
FONT = {
    "darwin": ".AppleSystemUIFont",
    "linux": "Noto Sans",
    "win32": "Segoe UI",
}


def font_mismatch(family: str) -> str | None:
    """None when `family`, the running default font family, is the one the running
    platform's records were measured with; else the message that names both."""
    want = FONT[platform()]
    if family == want:
        return None
    return (f"the timing layout records for {platform()!r} were measured with the default font "
            f"family {want!r}, and this run resolves {family!r}: install that font (on Linux, "
            f"the fonts-noto-core package) or measure a record for this font")


# The configuration each platform's records were measured on, `sys.platform` and the CPU
# architecture (`platform.machine()`) joined by "-": text layout differs between
# architectures by a few pixels, so a record holds only on its own.
MACHINE = {
    "darwin": "darwin-arm64",
    "linux": "linux-aarch64",
    "win32": "win32-AMD64",
}


def record_mismatch(family: str, machine: str) -> str | None:
    """None when the running default font `family` and CPU architecture `machine` (as
    `platform.machine()` names it) are the ones the running platform's records were measured
    with; else the message that names the first that differs, the font before the
    architecture."""
    font = font_mismatch(family)
    if font:
        return font
    want, running = MACHINE[platform()], f"{platform()}-{machine}"
    if running == want:
        return None
    return (f"the timing layout records for {platform()!r} were measured on {want!r}, and this "
            f"run is on {running!r}: they hold only on their own architecture, and {running!r} "
            f"has no record of its own")


# Each platform's record of every default-tier point's placements (`tests/fixtures/`), laid out
# by the per-spot search and drawn on that platform, each point in a process of its own.
PLACEMENTS = {
    "darwin": "timing_layout_placements.json",
    "linux": "timing_layout_placements_linux.json",
    "win32": "timing_layout_placements_win32.json",
}

# The points whose record lets no leaders cross or touch but whose drawing on that platform
# differs from it, the leader rule moving its row floor: each crosses no more pairs of leaders
# than its record and is not pinned.
FLOOR_CROSSED = {
    "darwin": frozenset({"all high SW13_1V2 462 keeper_Man"}),
    "linux": frozenset({"all high SW13_1V2 462 MP_hold"}),
    "win32": frozenset(),
}

# The points whose record shows leaders touching and whose drawing on that platform crosses
# more pairs of leaders than its record: each is a point of the platform's `CROSSING` set, and
# its crossed-pairs check is a strict expected failure there.
MORE_PAIRS = {
    "darwin": frozenset(),
    "linux": frozenset({"all high SWI3S_PHY2 462 MP_hold_ho",
                        "all high SWI3S_PHY2 462 PM_contention"}),
    "win32": frozenset({"all high SW13_1V2 462 PP_hold"}),
}

# The default-tier points where a label lies outside its panel on that platform: each is a
# strict expected failure of the label-room test there, so each set only shrinks.
CLIPPED = {
    "darwin": frozenset(),
    "linux": frozenset({"all high SW13_1V2 462 PP_hold",
                        "all high SW13_1V2 462 keeper_Man"}),
    "win32": frozenset({"all high SW13_1V2 462 PM_setup",
                        "all high SW13_1V2 462 PM_hold",
                        "all high SW13_1V2 462 keeper_Man"}),
}
