"""Constants and state shared by the controller and its mixins."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from firmware.hal.input.keys import ENC_DOWN, ENC_UP, JOY_LEFT, JOY_RIGHT

from .search import SearchResult

# Each key ends its cycle on its own digit, so catalog designations ("M31",
# "NGC 7000") can be typed; "0" types 0 first and a space on a quick repeat.
T9 = {
    "0": "0 ",
    "1": "abc1",
    "2": "def2",
    "3": "ghi3",
    "4": "jkl4",
    "5": "mno5",
    "6": "pqrs6",
    "7": "tuv7",
    "8": "wxyz8",
    "9": "wxyz9",  # SmartSearch-only exception; FN2 is back on TYPE.
}
SPEEDS = tuple(range(1, 10))
SPEED_RATE_LABELS = {
    1: "1x", 2: "2x", 3: "4x", 4: "8x", 5: "16x",
    6: "32x", 7: "64x", 8: "128x", 9: "Max",
}
JOG_HOLD_TIMEOUT_SECONDS = 45
# How long PARKING waits for the driver to actually confirm parked
# (polled via runtime["parked"] — see _poll_parking()) before giving up
# and reporting a timeout instead of assuming the mount finished moving.
# Silent-mode goto runs at 128x sidereal (~0.53 deg/s): a 180 deg park slew takes ~340 s.
PARK_CONFIRM_TIMEOUT_SECONDS = 600
# How long SLEW waits for the driver to actually confirm tracking
# (polled via runtime["tracking"] — see _poll_slew()) before giving up.
# A full-sky alt-az GOTO can take several minutes, so leave a generous
# window before aborting motion that may still be progressing.
SLEW_CONFIRM_TIMEOUT_SECONDS = 600
# How often to retry _reconnect_mount_interface() while the driver
# reports CONNECTION.CONNECT off without indiserver's own process having
# restarted (see _poll_mount_connection()) -- e.g. the mount's WiFi link
# dropping on its own, not indiserver/the driver binary crashing. Chosen
# to match IndiServerManager.HEALTH_CHECK_INTERVAL_S's own cadence for
# the same class of "keep trying quietly" recovery.
MOUNT_RECONNECT_RETRY_SECONDS = 5.0
# How stale an external "wake_access_code" request (webui/sysinfo.py, written to
# `state` when someone hits the login page) can be and still be honored once
# the screen actually goes idle -- a request that sat behind a long slew or
# menu session no longer matches anyone still waiting on the login page.
WAKE_ACCESS_CODE_MAX_AGE_SECONDS = 60
# Same cutoff as the Web UI's update_status check: an update left "running"
# for longer than this was killed without recording a result.
UPDATE_RUNNING_MAX_AGE_SECONDS = 3 * 3600
# Consecutive failed status reads (one per ~2s tick) before indi_connected
# is cleared; single indi_getprop timeouts under Pi load are routine.
INDI_STATUS_FAILURES_BEFORE_DISCONNECTED = 3
# Retry delay for a driver-change setup replay whose indiserver wait failed.
DRIVER_REPLAY_RETRY_SECONDS = 60.0
# GEOGRAPHIC_COORD/TIME_UTC read-back is diagnostic only (see
# IndiClient.get_diagnostics()), not needed at get_status()'s 2s cadence.
DIAGNOSTICS_POLL_SECONDS = 30.0
# Settings -> Debug logging (webui/routes/settings.py) is a separate process from this
# one -- polled on its own slow cadence rather than every tick() so flipping
# it takes effect within a few seconds without needing a controller restart.
DEBUG_LOGGING_POLL_SECONDS = 5.0
# How long a JapyScope observing event (see _start_japyscope_event()/
# _close_japyscope_event()) can stay open with no further goto/park before
# it's closed on its own -- "dlhá nečinnosť" in the JapyScope Remote <->
# Visual Astro spec. A fixed constant, not a Settings value: unlike the
# minimum-duration threshold below, this is a safety net against an event
# never closing at all (the owner wanders off mid-session), not something
# an observer would tune per device.
JAPYSCOPE_EVENT_INACTIVITY_SECONDS = 1800
# How close (in degrees) a manually-jogged-to position has to land to one
# of the local catalog's items for `_find_catalog_match_by_position()` to
# report it as a match, instead of leaving the event's object name for
# Visual Astro's own manual-assignment UI. Loose enough to absorb the
# mount's own pointing slop and this module's low-precision math, tight
# enough that a sparse variable-star catalog won't false-match the wrong
# neighbor.
JAPYSCOPE_MATCH_TOLERANCE_DEGREES = 0.5


@dataclass
class _ActiveJapyScopeEvent:
    """One open observing event: tracking confirmed on `object_name` since
    `started_at`. Lives only in process memory, never written to
    `shared.db` until it closes -- a firmware restart while an event is
    open loses it rather than guessing at how long the mount kept tracking
    unattended."""

    object_name: str
    started_at: float
    ra: str = ""
    dec: str = ""
    # Durations and the inactivity timeout use this: the Pi has no RTC, so the
    # first NTP sync steps the wall clock (`started_at`) by hours.
    started_mono: float = 0.0


def _describe_unmatched_position(ra: str, dec: str) -> str:
    """`object_name` to report for a jog-sourced event when
    `_find_catalog_match_by_position()` found nothing close enough.
    Visual Astro's telescope-ingest Edge Function rejects an empty or
    whitespace-only `object_name` outright, so sending "" would silently
    drop the event before it ever reached the observer's JapyScope
    inbox -- and its fuzzy star matcher is keyed on catalog designations,
    so a human-readable RA/Dec string reports the raw position while
    being certain never to collide with a real star name. The observer's
    JapyScope tab shows it as "Unmatched" (same as any other name its
    matcher can't resolve) with the position visible, and picks the star
    by hand."""
    if ra or dec:
        return f"RA {ra} Dec {dec}".strip()
    return "Unknown object"


# A full e-paper refresh (see firmware/hal/display/epaper.py) is
# electromechanical — on the order of a second, visibly flashing — but a
# *partial* refresh (same module) is much faster at the cost of some
# ghosting that builds up over repeated partial refreshes. So scrolling
# (`_move`, below) draws every single detent as a partial refresh and
# never auto-promotes to a full one, however many consecutive scrolls
# happen — confirmed on hardware that any automatic "clean up" full
# refresh during/after scrolling (whether a fixed "every Nth scroll"
# cadence, or an idle flush shortly after scrolling stopped) was still
# visibly interrupting otherwise-smooth scrolling, so neither exists
# anymore. Keypad "3" (see `handle()`) is the only way to force a full
# refresh on demand, to clear ghosting when it's actually noticeable.
# Screen transitions (`_set`) always get a full refresh regardless.
# Bright, easy-to-recognize alignment stars with real J2000 coordinates —
# picking one and centering it (ALIGN_STAR_PICK -> ALIGN_JOG) calls
# IndiClient.sync() with these, which is what actually teaches the mount
# driver's own pointing/alignment model where it's really pointed. Used for
# both the Manual (2 stars) menu flow and the boot-time "No — sync now"
# quick single-star sync (see JOG_DIRECTIONS' screens and BOOT_PARK_CHECK).
STARS: tuple[SearchResult, ...] = (
    SearchResult("Polaris", "02h31m49s", "+89°15′51″", source="align"),
    SearchResult("Vega", "18h36m56s", "+38°47′01″", source="align"),
    SearchResult("Capella", "05h16m41s", "+45°59′53″", source="align"),
    SearchResult("Deneb", "20h41m26s", "+45°16′49″", source="align"),
    SearchResult("Arcturus", "14h15m40s", "+19°10′56″", source="align"),
    SearchResult("Altair", "19h50m47s", "+08°52′06″", source="align"),
)
# Manual N/S/E/W jog, available on screens where the mount can move (see
# docs/CODES.md) — from either the keypad's 2/4/6/8 or the external
# joystick (ENC_UP/ENC_DOWN for its Y-axis, JOY_LEFT/JOY_RIGHT for its
# X-axis; see keys.py for why the joystick reuses the encoder's codes).
JOG_DIRECTIONS = {
    "2": "N", ENC_UP: "N",
    "8": "S", ENC_DOWN: "S",
    "4": "W", JOY_LEFT: "W",
    "6": "E", JOY_RIGHT: "E",
}
# N/S (TELESCOPE_MOTION_NS) and E/W (TELESCOPE_MOTION_WE) are independent
# switches on the driver -- both can be On at once for true diagonal
# motion. Confirmed on hardware as a real bug when jog state only tracked
# a single active direction: holding a second axis (e.g. the joystick
# pushed diagonally) stopped the first axis instead of running both.
# UIState tracks each axis separately (jog_ns/jog_we below) so they can
# be held independently.
JOG_AXES = {"N": "ns", "S": "ns", "E": "we", "W": "we"}

BUILTIN_CATALOGS: dict[str, tuple[SearchResult, ...]] = {
    # Fixed J2000 objects only: no ephemeris here, so no Moon or planets.
    "Basic Objects": (
        SearchResult("Polaris", "02h31m49s", "+89°15′", source="basic"),
        SearchResult("Vega", "18h36m56s", "+38°47′", source="basic"),
    ),
    "Messier": (
        SearchResult("M31 Andromeda Galaxy", "00h42m44s", "+41°16′", source="messier"),
        SearchResult("M42 Orion Nebula", "05h35m17s", "−05°23′", source="messier"),
        SearchResult("M13 Hercules Cluster", "16h41m41s", "+36°28′", source="messier"),
    ),
    "NGC": (
        SearchResult("NGC 7000 North America", "20h58m48s", "+44°20′", source="ngc"),
        SearchResult("NGC 869 Double Cluster", "02h19m00s", "+57°09′", source="ngc"),
    ),
    "Caldwell": (
        SearchResult("C14 Double Cluster", "02h20m00s", "+57°08′", source="caldwell"),
    ),
}


@dataclass
class JogAxisState:
    """One jog axis's (NS or WE) currently-held direction, if any."""
    direction: str = ""
    key: str = ""
    blocked_key: str = ""
    started_at: float = 0.0


@dataclass
class UIState:
    screen: str = "BOOT"
    index: int = 0
    return_screen: str = "IDLE"
    return_index: int = 0  # where WARN returns to inside a LIST/RESULTS screen
    speed: int = 1
    text: str = ""
    t9_key: Optional[str] = None
    t9_pos: int = 0
    t9_at: float = 0.0
    bksp_at: float = 0.0
    results: list[SearchResult] = field(default_factory=list)
    online_available: bool = True
    selected: Optional[SearchResult] = None
    slew_start_separation_deg: Optional[float] = None
    catalog_id: Optional[int] = None
    catalog_title: str = ""
    list_items: list[SearchResult] = field(default_factory=list)
    align_points: int = 0
    jog_target: str = ""
    align_star: Optional[SearchResult] = None
    boot_sync: bool = False
    digits: list[int] = field(default_factory=list)
    digit_value: int = 0
    access_code: str = ""
    access_expires: float = 0.0
    access_last_remaining: int = -1
    transition_at: float = 0.0
    jog_ns: "JogAxisState" = field(default_factory=lambda: JogAxisState())
    jog_we: "JogAxisState" = field(default_factory=lambda: JogAxisState())
    last_status_at: float = 0.0
    last_diagnostics_at: float = 0.0
    last_debug_logging_at: float = 0.0
    error_message: str = ""
    backlight: list[int] = field(default_factory=lambda: [1, 0, 0])
    dev_scripts: list[str] = field(default_factory=list)
    dev_message: list[str] = field(default_factory=list)
    wifi_switch_labels: list[str] = field(default_factory=list)
    bt_scan_results: list[tuple[str, str]] = field(default_factory=list)  # (mac, name)
    update_last_phase: str = ""
    update_dismissed: bool = False
    idle_clock_minute: int = -1  # epoch minute last drawn on the Home clock
