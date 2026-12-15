"""Display-independent controller state machine.
"""
from __future__ import annotations

import logging
import math
import os
import random
import socket
import sqlite3
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from firmware.hal.backlight.base import BacklightHAL
from firmware.hal.backlight.simulator import SimulatorBacklight
from firmware.hal.display.base import DisplayHAL
from firmware.hal.input.base import InputHAL, released_key, tapped_key
from firmware.hal.input.keys import BKSP, DIGITS, ENC_DOWN, ENC_PUSH, ENC_UP, FN2, JOY_LEFT, JOY_RIGHT
from shared import astro, scripts
from shared.db import AccessCodeRepo, CatalogRepo, SettingsRepo, StateRepo, TelescopeEventOutboxRepo
from shared.version import current_version

from .i18n import DEFAULT_LANGUAGE, LANGUAGES
from .i18n import t as translate
from .menu import MENU_KEYS, MENU_ORDER_SETTING, menu_order
from .search import SearchResult, SmartSearch
from .themes import DEFAULT_THEME, THEMES, get_theme

logger = logging.getLogger(__name__)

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
# How stale an external "wake_access_code" request (webui/app.py, written to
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
# Settings -> Debug logging (webui/app.py) is a separate process from this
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


class ControllerUI:
    # i18n keys, not display text — translated via self._t() at render time.
    HOME = ("home.menu", "home.catalog", "home.dev_tools")
    MENU = MENU_KEYS
    CATALOG = ("SmartSearch", "Custom Catalogs", *BUILTIN_CATALOGS)
    # Dev Tools codes 0022/0033 — see docs/CODES.md. Single-option for now,
    # same "real placeholder for future hardware/config" spirit as DRIVERS/
    # INTERFACES above.
    REPOS = ("jan-tdy/japyscope-remote",)
    UPDATE_CHANNELS = (("stable", "Stable only"), ("prerelease", "Stable + prereleases"))
    # Dev Tools code 5001 — see docs/CODES.md. Configuring each slot's
    # SSID/password happens in the Web UI (System page); this only flips
    # which already-configured slot is live, via install/wifi-switch.sh.
    WIFI_SWITCH_SLOTS = ("primary", "secondary")
    # Dev Tools codes 9600/9601 — see docs/CODES.md. Picking "bluetooth"
    # here for the first time (or 9601 any time) triggers a scan + pick
    # screen (_start_bluetooth_scan/BT_SCAN_SELECT) instead of just
    # recording the choice — there's no module paired yet to talk to.
    MOUNT_INTERFACES = (
        ("rj12", "RJ12 serial"), ("bluetooth", "Bluetooth (SynScan)"), ("wifi", "WiFi (SynScan)"),
        ("synscan_app", "SynScan/Stellarium app"),
    )
    # indi_skywatcherAltAzMount's own INDI device name and connection
    # property names used to point it at the mount's SynScan WiFi module
    # over the network (UDP port 11880 — the module is a transparent
    # serial<->UDP bridge for the same SynScan protocol RJ12 carries,
    # confirmed against independent open-source reimplementations of it)
    # instead of a serial port. Verified against the driver's actual
    # source (indilib/indi, drivers/telescope/skywatcherAPIMount.cpp,
    # built as the indi_skywatcherAltAzMount binary): getDefaultName()
    # returns exactly "Skywatcher Alt-Az" (lowercase "w" — not
    # "SkyWatcher"), its tcpConnection defaults to 192.168.4.1:11880/UDP,
    # and CONNECTION_MODE/DEVICE_ADDRESS/CONNECTION are the standard
    # INDI::Connection::TCP property names (libs/indibase/
    # connectionplugins/connectiontcp.cpp, libs/indibase/defaultdevice.cpp).
    INDI_MOUNT_DEVICE = "Skywatcher Alt-Az"
    INDI_MOUNT_WIFI_PORT = 11880
    # Candidate ports for the "SynScan/Stellarium app" interface choice --
    # unlike INDI_MOUNT_WIFI_PORT above, these are NOT independently
    # confirmed against this project's own hardware (see
    # _connect_mount_app()'s docstring): SynScan Pro app (11881),
    # "SynScan" (11882), and Stellarium's own telescope-server protocol
    # (10001). Tried in this order until one actually comes up.
    INDI_MOUNT_APP_PORTS = ((11881, "SynScan Pro app"), (11882, "SynScan"), (10001, "Stellarium"))

    def __init__(
        self,
        display: DisplayHAL,
        input_hal: InputHAL,
        indi_client,
        conn,
        search: Optional[SmartSearch] = None,
        clock: Callable[[], float] = time.time,
        backlight: Optional[BacklightHAL] = None,
        indi_manager=None,
        power_control: Optional[Callable[[], None]] = None,
    ):
        self.display = display
        self.input = input_hal
        self.indi = indi_client
        # Owns the indiserver subprocess (firmware.indi.manager.IndiServerManager) —
        # None in --simulate mode, where there's no real indiserver to restart.
        # Dev Tools code 1111.
        self.indi_manager = indi_manager
        # Actually powers off the Pi (firmware/main.py wires this to `sudo
        # systemctl poweroff`) — None in --simulate mode and in tests,
        # where there's no real hardware to shut down. Confirmed on
        # hardware as a real gap: MENU -> System -> shutdown only stopped
        # this process (self.running = False below) and never powered off
        # anything, even though install.sh already grants the `japyscope`
        # user passwordless sudo for exactly this command.
        self.power_control = power_control
        self.backlight = backlight or SimulatorBacklight()
        self.catalogs = CatalogRepo(conn)
        self.settings = SettingsRepo(conn)
        # Read once: a new order from the Web UI applies on controller restart.
        self.menu = menu_order(self.settings.get(MENU_ORDER_SETTING, ""))
        self.runtime = StateRepo(conn)
        self.codes = AccessCodeRepo(conn)
        self.events = TelescopeEventOutboxRepo(conn)
        self.search = search or SmartSearch()
        self.clock = clock
        self._event_at: Optional[float] = None
        self.state = UIState()
        self.running = True
        # The currently-open JapyScope observing event, if any -- see
        # _start_japyscope_event()/_close_japyscope_event().
        self._active_japyscope_event: Optional[_ActiveJapyScopeEvent] = None
        # Baseline for _poll_indi_restart() -- set for real once start()
        # below has done the initial reconnect, so the first tick() doesn't
        # immediately see a "change" and redo it.
        self._indi_restart_count = 0
        # Driver PID read just before the mount setup was last sent; a different
        # running driver (indiserver restarts crashed ones) never got that setup.
        self._setup_driver_pid: Optional[int] = None
        self._driver_replay_due_at = 0.0
        # Next time _poll_mount_connection() may retry a disconnected mount
        # -- 0 means "try as soon as a disconnect is seen" (see its
        # docstring for why this needs its own cooldown).
        self._mount_reconnect_due_at = 0.0
        self._status_read_failures = 0
        # Site last accepted by the driver -- see _poll_site_change().
        self._sent_site: Optional[tuple[float, float, float]] = None
        # Settings -> Debug logging raises this to DEBUG and restores it to
        # whatever level the process actually started at (JAPYSCOPE_LOG_LEVEL,
        # not necessarily INFO) when turned back off -- see _poll_debug_logging().
        self._base_log_level = logging.getLogger().level

    def start(self) -> None:
        self.render()
        if self.indi_manager is not None:
            # Baseline before sending, so a restart during setup still triggers a replay.
            self._indi_restart_count = self.indi_manager.restart_count
            self._setup_driver_pid = self._driver_pid_now()
            self._reconnect_mount_interface()
            self._sync_indi_location_and_time()
        update_status = self.runtime.get("update_status")
        if update_status in ("success", "failed"):
            # A finished OTA update (`install/update.py`'s `apply()`)
            # restarts this very process right after writing this status
            # -- so this boot is the first chance to actually show the
            # result, before the usual BOOT_PARK_CHECK question. Cleared
            # immediately so a later, unrelated boot never replays it.
            tag = self.runtime.get("update_tag", "")
            phase = self.runtime.get("update_phase", "")
            error = self.runtime.get("update_error", "")
            for key in ("update_status", "update_phase", "update_tag", "update_error"):
                self.runtime.delete(key)
            if update_status == "success":
                self.state.dev_message = ["Update installed", f"Now running {tag}" if tag else "Update complete"]
            else:
                detail = "Rolled back to the previous version" if phase == "rolled_back" else "Update failed"
                self.state.dev_message = ["Update failed", detail, error[:32] if error else ""]
            self._set("UPDATE_RESULT")
            return
        self.state.screen = "BOOT_PARK_CHECK"
        self.state.index = 0
        self.render()

    def run(self) -> None:
        self.start()
        while self.running:
            key = self.input.poll(0.2)
            if key:
                # Presses queue while a refresh/status read blocks this loop;
                # T9 multi-tap must time them by when they happened.
                self._event_at = getattr(self.input, "last_event_at", None)
                try:
                    self.handle(key)
                finally:
                    self._event_at = None
            self.tick()

    def stop_motion(self) -> None:
        """Best-effort stop for physical motion before process teardown, which
        also journals the observation still being tracked (power-off, restart)."""
        open_event = self._active_japyscope_event
        try:
            if self.state.jog_ns.direction or self.state.jog_we.direction:
                self._stop_jog("process teardown")
            elif self.state.screen in ("SLEW", "PARKING"):
                self._abort_slew()
        finally:
            if self._active_japyscope_event is not open_event:
                self._active_japyscope_event = None  # opened by this very stop: nothing was observed
            self._close_japyscope_event()

    def _mono(self) -> float:
        """Time base for intervals and deadlines. The wall clock (`self.clock`)
        steps when NTP corrects it, which would freeze or instantly fire them;
        a clock injected in place of `time.time` drives both, as the tests need."""
        return time.monotonic() if self.clock is time.time else self.clock()

    @staticmethod
    def _poll_due(last_at: float, mono: float, interval: float) -> bool:
        """0.0 means never polled: monotonic time is small just after boot,
        so the first poll must not wait for `interval` seconds of uptime."""
        return last_at == 0.0 or mono - last_at >= interval

    def tick(self) -> None:
        now = self.clock()
        mono = self._mono()
        s = self.state
        for axis in ("ns", "we"):
            axis_state = self._jog_axis_state(axis)
            if axis_state.direction and mono - axis_state.started_at >= JOG_HOLD_TIMEOUT_SECONDS:
                axis_state.blocked_key = axis_state.key
                self._stop_jog_axis(axis, "jog hold timeout")
        if self._poll_due(s.last_status_at, mono, 2):
            self._refresh_status()
            # From when the read finished, so slow (timing-out) reads can't run back-to-back.
            s.last_status_at = self._mono()
            if s.screen == "SLEW":
                # SLEW's progress line reads this same runtime -- without a
                # redraw here it stayed frozen at its on-entry value for the
                # whole slew, only updating once something else (a keypress,
                # the eventual TRACK transition) forced a render anyway.
                self.render(coalesce=True)
        if self._poll_due(s.last_diagnostics_at, mono, DIAGNOSTICS_POLL_SECONDS):
            self._refresh_diagnostics()
            s.last_diagnostics_at = self._mono()
        if self._poll_due(s.last_debug_logging_at, mono, DEBUG_LOGGING_POLL_SECONDS):
            self._poll_debug_logging()
            self._poll_site_change()
            s.last_debug_logging_at = self._mono()
        if s.transition_at and mono >= s.transition_at and s.screen not in ("PARKING", "SLEW"):
            s.transition_at = 0
            if s.screen == "ALIGN_SAVE": self._set("IDLE")
        if s.screen == "WIFI_ACCESS":
            remaining = max(0, int(s.access_expires - now))
            if now >= s.access_expires: self._set_menu("menu.wifi_access")
            elif remaining != s.access_last_remaining:
                s.access_last_remaining = remaining
                self.render(coalesce=True)
        if s.screen == "IDLE" and int(now // 60) != s.idle_clock_minute:
            self.render(coalesce=True)
        self._poll_update_status()
        self._poll_wake_access_code()
        self._poll_parking()
        self._poll_slew()
        self._poll_indi_restart()
        self._poll_mount_connection()
        self._poll_japyscope_event_timeout()

    def _poll_parking(self) -> None:
        """PARK_CONFIRM's `self.indi.park()` call only issues the park
        command — on real hardware the driver's `Park()` starts an
        asynchronous slew to the park position that can take far longer
        than a fixed timer, so PARKING used to claim "parked" after a
        blind 1.5s regardless of whether the mount had actually finished
        moving, letting the owner reach the power-off screen while it was
        still in motion. Waits instead for `runtime["parked"]` to
        actually read true — kept fresh by `_refresh_status()`'s own
        periodic `get_status()` poll — before showing PARKED.
        `PARK_CONFIRM_TIMEOUT_SECONDS` (set as `transition_at` when
        parking starts) is a safety net for a status read that never
        confirms (e.g. a flaky `get_status()`): it reports the timeout
        rather than silently proceeding as if parked."""
        s = self.state
        if s.screen != "PARKING":
            return
        if self._truth(self.runtime.get("parked", "false")):
            s.transition_at = 0
            self._set("PARKED")
        elif s.transition_at and self._mono() >= s.transition_at:
            s.transition_at = 0
            logger.error("INDI-002 park did not confirm within %ss", PARK_CONFIRM_TIMEOUT_SECONDS)
            # _devtools_message()'s DEV_MESSAGE screen returns to
            # s.return_screen on dismissal -- fine for an actual Dev
            # Tools message, but return_screen can still hold whatever
            # a much earlier _confirm_slew()/_speed() call left there
            # (e.g. "LIST"), which starting PARKING never touches. Pin
            # it to a safe screen so dismissing this doesn't drop the
            # owner back where they could immediately issue another
            # slew with the park result still unconfirmed.
            s.return_screen = "IDLE"
            self._devtools_message(["Park did not confirm", "check mount position", "before powering off"])

    def _poll_slew(self) -> None:
        """`_begin_slew()`'s `self.indi.goto()` call only issues the goto
        — the driver slews asynchronously and, per
        `skywatcherAPIMount.cpp`'s own status-polling loop, only starts
        tracking once the axes report full-stop (confirmed against its
        source, same place that motivated `goto()` selecting
        `ON_COORD_SET.TRACK` — see `firmware/indi/client.py`). SLEW used
        to claim "tracking" after a blind 1.5s regardless of whether the
        mount had actually arrived, same class of bug `_poll_parking()`
        fixes for parking. Waits instead for `runtime["tracking"]` to
        actually read true — kept fresh by `_refresh_status()`'s own
        periodic `get_status()` poll — before showing TRACK.
        `SLEW_CONFIRM_TIMEOUT_SECONDS` is the same kind of safety net as
        `PARK_CONFIRM_TIMEOUT_SECONDS`."""
        s = self.state
        if s.screen != "SLEW":
            return
        if self._truth(self.runtime.get("tracking", "false")):
            s.transition_at = 0
            self._set("TRACK")
            self._start_japyscope_event()
        elif s.transition_at and self._mono() >= s.transition_at:
            s.transition_at = 0
            logger.error("INDI-002 slew did not confirm tracking within %ss", SLEW_CONFIRM_TIMEOUT_SECONDS)
            self._abort_slew()
            # Same stale-return_screen risk _poll_parking() has (see its
            # comment) -- return_screen here is whatever _confirm_slew()
            # set (e.g. "LIST"), which would let the owner immediately
            # issue another slew with this one's outcome still unknown.
            s.return_screen = "IDLE"
            self._devtools_message(["Slew did not confirm", "check mount position", "before trusting TRACK"])

    def _start_japyscope_event(self) -> None:
        """Called the moment `_poll_slew()` confirms tracking on a fresh
        goto -- opens a JapyScope observing event for whatever object was
        selected. Any previously open event must already have been closed
        by whichever of `_begin_slew()`/the PARK_CONFIRM handler issued the
        command that led here; this never overwrites one still open (that
        would silently drop it instead of queuing it)."""
        if self._active_japyscope_event is not None:
            logger.warning("JapyScope event for %r still open at new tracking confirmation -- closing it first", self._active_japyscope_event.object_name)
            self._close_japyscope_event()
        obj = self.state.selected
        if obj is None or not obj.name:
            return
        self._active_japyscope_event = _ActiveJapyScopeEvent(
            object_name=obj.name, started_at=self.clock(), ra=obj.ra, dec=obj.dec,
        )

    def _find_catalog_match_by_position(self, ra_deg: float, dec_deg: float) -> Optional[str]:
        """Best-effort reverse lookup for a manually-jogged-to position
        with no catalog selection behind it: the nearest catalog item
        within `JAPYSCOPE_MATCH_TOLERANCE_DEGREES` of (`ra_deg`,
        `dec_deg`), or `None` if nothing is close enough. `ra_deg`/
        `dec_deg` are equinox-of-date (the mount's own
        EQUATORIAL_EOD_COORD, same as `get_status()` reports); catalog
        items are stored in J2000 (`shared/astro.py`'s module docstring),
        so each candidate is precessed forward before comparing -- the
        same direction `IndiClient._ra_dec_to_indi()` precesses when
        slewing to one."""
        now = self.clock()
        best_name: Optional[str] = None
        best_sep = JAPYSCOPE_MATCH_TOLERANCE_DEGREES
        for catalog in self.catalogs.list_catalogs():
            for item in self.catalogs.list_items(catalog["id"]):
                item_ra_deg = astro.ra_to_degrees(item["ra"])
                item_dec_deg = astro.dec_to_degrees(item["dec"])
                if item_ra_deg is None or item_dec_deg is None:
                    continue
                item_ra_deg, item_dec_deg = astro.precess_j2000_to_date(item_ra_deg, item_dec_deg, now)
                sep = astro.angular_separation_degrees(ra_deg, dec_deg, item_ra_deg, item_dec_deg)
                if sep <= best_sep:
                    best_sep = sep
                    best_name = item["name"]
        return best_name

    def _start_japyscope_event_from_jog(self) -> None:
        """Opens a JapyScope observing event the first time a manual jog
        settles with none already open -- the equivalent of
        `_poll_slew()` confirming tracking after a catalog GoTo, but for
        "nudge the mount by hand from IDLE/TRACK" instead (see the IDLE
        jog comment above). Not from ALIGN_JOG: that jog centers a known
        alignment star, not an observing target. A later jog stop while
        this event is still open (fine-centering mid-observation) is a
        no-op here -- JapyScope wants one continuing event per target,
        not one per nudge -- and it only closes the same way a
        GoTo-sourced one does: a new GoTo, a park, or
        `_poll_japyscope_event_timeout()`'s inactivity timeout."""
        if self.state.screen == "ALIGN_JOG" or self._active_japyscope_event is not None:
            return
        ra = self.runtime.get("ra", "")
        dec = self.runtime.get("dec", "")
        ra_deg = astro.ra_to_degrees(ra) if ra else None
        dec_deg = astro.dec_to_degrees(dec) if dec else None
        name = self._find_catalog_match_by_position(ra_deg, dec_deg) if ra_deg is not None and dec_deg is not None else None
        self._active_japyscope_event = _ActiveJapyScopeEvent(
            object_name=name or _describe_unmatched_position(ra, dec),
            started_at=self.clock(), ra=ra, dec=dec,
        )

    def _close_japyscope_event(self) -> None:
        """Closes the open JapyScope event, if any, and queues it for
        Visual Astro -- unless it tracked its target for less than the
        configured minimum duration (`japyscope_min_duration_seconds`,
        default 85s per the spec's "1.42 min"), in which case it's
        discarded here and never reaches the offline outbox at all."""
        event = self._active_japyscope_event
        if event is None:
            return
        self._active_japyscope_event = None
        ended_at = self.clock()
        duration = ended_at - event.started_at
        try:
            threshold = float(self.settings.get("japyscope_min_duration_seconds", "85"))
        except (TypeError, ValueError):
            threshold = 85.0
        if not (math.isfinite(threshold) and threshold >= 0):
            threshold = 85.0
        if duration < threshold:
            logger.debug("JapyScope event for %r discarded: %.1fs below %.1fs threshold", event.object_name, duration, threshold)
            return
        self.events.enqueue(
            event_id=str(uuid.uuid4()), object_name=event.object_name,
            started_at=event.started_at, ended_at=ended_at, ra=event.ra, dec=event.dec,
        )

    def _poll_japyscope_event_timeout(self) -> None:
        """Closes an open JapyScope event on its own once it's been open
        for `JAPYSCOPE_EVENT_INACTIVITY_SECONDS` with no new goto/park --
        the "dlhá nečinnosť" auto-close case. Otherwise an event the owner
        never explicitly ends (walking away mid-session, leaving the mount
        tracking) would simply never queue for upload."""
        event = self._active_japyscope_event
        if event is None:
            return
        if self.clock() - event.started_at >= JAPYSCOPE_EVENT_INACTIVITY_SECONDS:
            self._close_japyscope_event()

    def _poll_indi_restart(self) -> None:
        """Notices a fresh indiserver/driver process -- `IndiServerManager`'s
        watchdog respawning a crashed one, the Web UI's "Restart INDI"
        button (which just `pkill`s indiserver and leaves the respawn to
        that same watchdog), or Dev Tools 1111's own `restart()` call --
        and replays start()'s boot-time mount reconnect and location/time
        sync on it.

        Confirmed from a v0.49.1 log bundle: without this, a driver that
        comes back from any of those three paths keeps the connection
        settings nothing told it (CONNECTION.CONNECT for WiFi/app,
        GEOGRAPHIC_COORD, TIME_UTC) -- every indi_setprop/indi_getprop
        then fails for the rest of the session, since only `start()`
        itself ever sent that setup, exactly once, at the previous boot.

        Reads `indi_manager.restart_count` rather than reacting to a
        callback from the watchdog thread: that thread doesn't own the
        sqlite connection `self.settings` reads through, so the replay has
        to run on this thread, the same way every other `_poll_*()` here
        already does.

        Waits for indiserver's control port to actually accept a
        connection first (`_wait_for_indiserver()`) -- `restart_count`
        bumps the instant `IndiServerManager` calls `Popen()`, well before
        indiserver has bound its port or started the driver, and unlike
        boot (where `firmware/main.py`'s `connect_indi()` already does
        this same wait before `ControllerUI.start()` ever runs) there's
        no later retry: `restart_count` only changes again on the *next*
        restart, so a reconnect attempted too early would otherwise fail
        outright and stay failed for the rest of the session -- the exact
        bug this method exists to fix, just moved earlier."""
        if self.indi_manager is None:
            return
        count = self.indi_manager.restart_count
        observed = self._observed_driver_pid()
        if count != self._indi_restart_count:
            self._indi_restart_count = count
            logger.info("indiserver restarted -- replaying mount reconnect")
        elif (
            observed is not None and observed != self._setup_driver_pid
            and self._mono() >= self._driver_replay_due_at
        ):
            logger.info("mount driver restarted -- replaying mount reconnect")
        else:
            return
        if not self._wait_for_indiserver():
            logger.error("INDI-002 indiserver did not come back up in time for mount reconnect replay")
            # The driver change stays pending; the wait blocks this thread, so don't retry every tick.
            self._driver_replay_due_at = self._mono() + DRIVER_REPLAY_RETRY_SECONDS
            return
        fresh = self._driver_pid_now()
        self._setup_driver_pid = fresh if fresh is not None else self._observed_driver_pid()
        self._reconnect_mount_interface()
        self._sync_indi_location_and_time()

    def _driver_tracked(self) -> bool:
        return bool(getattr(self.indi_manager, "driver_tracking", False))

    def _driver_pid_now(self) -> Optional[int]:
        return self.indi_manager.current_driver_pid() if self._driver_tracked() else None

    def _observed_driver_pid(self) -> Optional[int]:
        return self.indi_manager.observed_driver_pid if self._driver_tracked() else None

    def _wait_for_indiserver(self, attempts: int = 30, delay: float = 0.5) -> bool:
        """Bounded poll of indiserver's plain TCP reachability (same check
        `IndiClient.connect()` does at boot) -- blocks this thread (so the
        UI is briefly unresponsive) for up to `attempts * delay` seconds
        (15s by default, matching `connect_indi()`'s own default timeout
        in `firmware/main.py`), which only happens right after an
        indiserver restart, a rare event. Returns whether it came up."""
        for _ in range(attempts):
            try:
                self.indi.connect()
                return True
            except ConnectionError:
                time.sleep(delay)
        return False

    def _poll_mount_connection(self) -> None:
        """Notices the driver itself reporting disconnected
        (`CONNECTION.CONNECT` off, mirrored into `runtime["indi_connected"]`
        by `_refresh_status()`) and retries the same WiFi/app reconnect
        `_poll_indi_restart()` replays after an indiserver respawn --
        but for the case that one doesn't cover: the mount's own WiFi link
        (to the SynScan module, or the phone running the SynScan app)
        dropping on its own while indiserver and the driver process keep
        running fine. `restart_count` never changes in that case, so
        nothing before this replayed the connection, and every
        jog/goto/sync/park kept silently failing against a driver that
        was never told to reconnect -- until the owner noticed and used
        Menu -> Connection -> Reconnect by hand.

        Only meaningful for interfaces `_reconnect_mount_interface()`
        itself knows how to replay (WiFi/app) -- RJ12/Bluetooth have no
        automatic reconnect yet (see `_menu_reconnect()`), so there's
        nothing useful to retry there and this leaves them alone.

        Retries on a cooldown (`MOUNT_RECONNECT_RETRY_SECONDS`) rather
        than every tick: a genuinely absent/powered-off mount would
        otherwise mean a fresh indi_setprop subprocess every 0.2s for as
        long as it stays off."""
        if self.indi_manager is None:
            return
        if self.settings.get("mount_interface", "rj12") not in ("wifi", "synscan_app"):
            return
        raw = self.runtime.get("indi_connected")
        if raw is None:
            return  # no status read yet -- nothing to react to
        if self._truth(raw):
            self._mount_reconnect_due_at = 0.0
            return
        now = self._mono()
        if now < self._mount_reconnect_due_at:
            return
        self._mount_reconnect_due_at = now + MOUNT_RECONNECT_RETRY_SECONDS
        logger.info("mount reports disconnected -- retrying WiFi/app reconnect")
        self._reconnect_mount_interface()

    def _poll_update_status(self) -> None:
        """Surfaces `install/update.py`'s progress (written to `state` as
        `update_status`/`update_phase`) on the device -- but only ever by
        taking over an already-idle screen, never by interrupting
        whatever the owner is actually doing (TRACK, aligning, browsing a
        catalog, Dev Tools...). The scheduled daily update timer
        (`japyscope-update.timer`) fires at a random hour completely
        independent of what's on screen -- unconditionally jumping to an
        update screen from any screen would make that routine, unattended
        background check actively interrupt real use."""
        s = self.state
        status = self.runtime.get("update_status")
        if status == "running":
            age = self.clock() - (self.runtime.get_updated_at("update_status") or self.clock())
            if age > UPDATE_RUNNING_MAX_AGE_SECONDS:
                status = "stale"
        # A dismissal only covers the run that was showing; the next run must
        # be able to take over the screen again.
        if status != "running" and s.update_dismissed and s.screen != "UPDATE_STATUS":
            s.update_dismissed = False
        if s.screen == "IDLE" and status == "running" and not s.update_dismissed:
            s.update_last_phase = ""
            self._set("UPDATE_STATUS")
        elif s.screen == "UPDATE_STATUS":
            if status == "running":
                phase = self.runtime.get("update_phase", "")
                if phase != s.update_last_phase:
                    s.update_last_phase = phase
                    self.render(coalesce=True)
            else:
                # Finished without the process restart a real install
                # triggers -- e.g. already up to date, or a failure
                # before anything was actually touched -- so this screen
                # has nothing left to watch.
                for key in ("update_status", "update_phase", "update_tag", "update_error"):
                    self.runtime.delete(key)
                s.update_dismissed = False
                self._set("IDLE")

    def _poll_wake_access_code(self) -> None:
        """Mirrors `_poll_update_status()`'s own caution: `wake_access_code`
        (webui/app.py, written when someone hits the login page without a
        session yet) only ever takes over an already-idle screen, never
        interrupting TRACK, an in-progress slew/alignment, or anything else
        actually going on -- it just waits, same as a pending update does,
        until the screen goes idle on its own. Dropped once it's too stale
        to still matter (WAKE_ACCESS_CODE_MAX_AGE_SECONDS), e.g. a request
        left behind by a long alignment session."""
        requested_at = self.runtime.get("wake_access_code")
        if requested_at is None:
            return
        try:
            stale = self.clock() - float(requested_at) > WAKE_ACCESS_CODE_MAX_AGE_SECONDS
        except ValueError:
            stale = True
        if stale:
            self.runtime.delete("wake_access_code")
            return
        if self.state.screen != "IDLE":
            return
        self.runtime.delete("wake_access_code")
        self._mint_or_reuse_access_code()
        self._set("WIFI_ACCESS")

    def _refresh_status(self) -> None:
        get_status = getattr(self.indi, "get_status", None)
        if get_status is None: return
        try:
            status = get_status()
        except (NotImplementedError, ConnectionError) as exc:
            logger.debug("INDI status not available: %s", exc)
            self._mark_indi_disconnected()
            return
        if status is None:
            self._mark_indi_disconnected()
            return
        self._status_read_failures = 0
        values = {
            "indi_connected": status.connected, "ra": status.ra, "dec": status.dec,
            "alt": status.alt, "az": status.az, "tracking": status.tracking,
            "aligned": status.aligned, "parked": status.parked,
        }
        for key, value in values.items():
            encoded = str(value).lower() if isinstance(value, bool) else str(value)
            try:
                if self.runtime.get(key) != encoded:
                    self.runtime.set(key, encoded)
            except sqlite3.OperationalError as exc:
                logger.warning("Skipping status write for %s: %s", key, exc)
                continue

    def _refresh_diagnostics(self) -> None:
        """Surfaces what the driver currently holds for GEOGRAPHIC_COORD/
        TIME_UTC on the Web UI's Status page, so a stale or never-applied
        value is visible without a repo investigation. Best-effort and
        independent of _refresh_status(): a failed/partial read here must
        not touch indi_connected or anything _refresh_status() owns."""
        get_diagnostics = getattr(self.indi, "get_diagnostics", None)
        if get_diagnostics is None:
            return
        try:
            diagnostics = get_diagnostics()
        except (NotImplementedError, ConnectionError) as exc:
            logger.debug("INDI diagnostics not available: %s", exc)
            return
        try:
            # Written unconditionally on every successful read, unlike the
            # per-value keys below (which only write -- and so only bump
            # their own updated_at -- when the value actually changed).
            # Codex review on PR #187: Status page's "Last polled" used
            # indi_time_utc's updated_at as a stand-in for "polled", but a
            # driver reporting the same TIME_UTC across several polls
            # would freeze that timestamp even though polling kept
            # succeeding.
            self.runtime.set("diagnostics_polled_at", "1")
        except sqlite3.OperationalError as exc:
            logger.warning("Skipping diagnostics poll-time write: %s", exc)
        values = {
            "indi_latitude": "" if diagnostics.latitude is None else str(diagnostics.latitude),
            "indi_longitude": "" if diagnostics.longitude is None else str(diagnostics.longitude),
            "indi_elevation": "" if diagnostics.elevation is None else str(diagnostics.elevation),
            "indi_time_utc": diagnostics.time_utc,
            "indi_time_offset": diagnostics.time_offset,
        }
        for key, value in values.items():
            try:
                if self.runtime.get(key) != value:
                    self.runtime.set(key, value)
            except sqlite3.OperationalError as exc:
                logger.warning("Skipping diagnostics write for %s: %s", key, exc)
                continue

    def _poll_debug_logging(self) -> None:
        """Settings -> Debug logging (webui/app.py's `debug_logging` setting)
        toggles this process's own root logger level without a restart --
        this process and the Web UI are separate, so the only way this one
        finds out is polling the shared setting. Raises to DEBUG when on;
        restores `self._base_log_level` (whatever JAPYSCOPE_LOG_LEVEL the
        process actually started at) when off, rather than hardcoding INFO
        and clobbering an operator's own more-verbose deployment default."""
        enabled = self.settings.get("debug_logging", "0") == "1"
        target = logging.DEBUG if enabled else self._base_log_level
        root = logging.getLogger()
        if root.level != target:
            root.setLevel(target)
            logger.info("Debug logging %s via Web UI Settings", "enabled" if enabled else "disabled")

    def _mark_indi_disconnected(self) -> None:
        """Repeated failed status reads must flip indi_connected to false, not
        leave the last successful read in place -- _poll_mount_connection()'s
        reconnect retry only fires once this flag actually turns false."""
        self._status_read_failures += 1
        if self._status_read_failures < INDI_STATUS_FAILURES_BEFORE_DISCONNECTED:
            return
        try:
            if self.runtime.get("indi_connected") != "false":
                self.runtime.set("indi_connected", "false")
        except sqlite3.OperationalError as exc:
            logger.warning("Skipping status write for indi_connected: %s", exc)

    def _set(self, screen: str, index: int = 0) -> None:
        if screen != self.state.screen and (self.state.jog_ns.direction or self.state.jog_we.direction):
            self._stop_jog("screen changed")
        self.state.screen = screen
        self.state.index = index
        self._refresh_mount_busy()
        self.render()

    def _set_menu(self, item: str) -> None:
        """Back to the Menu with `item` highlighted, wherever the configured order put it."""
        self._set("MENU", self.menu.index(item))

    def _shutdown(self) -> None:
        """Actually power off (see `power_control`'s docstring above),
        then stop this process. The panel is left showing SHUTDOWN —
        e-ink holds its last image with no power, so that's what stays
        visible through the whole power-off sequence; the dedicated
        japyscope-shutdown-splash.service (ExecStop) repaints the boot
        logo over it right as systemd actually tears the system down,
        however shutdown was triggered (this menu, the Web UI, `sudo
        poweroff` from SSH, …) — see install/systemd/."""
        if self.power_control is not None:
            try:
                self.power_control()
            except (OSError, subprocess.SubprocessError) as exc:
                logger.error("SYS-990 poweroff command failed: %s", exc)
                # Nothing will power the Pi off or restart this app, so keep the UI alive.
                self.state.return_screen = "IDLE"
                self._devtools_message(["Power off failed", "SYS-990", "Check Diagnostics"])
                return
        self.running = False
        self._set("SHUTDOWN")

    @staticmethod
    def _truth(value: Optional[str]) -> bool:
        return str(value).lower() in {"1", "true", "yes", "on"}

    def _t(self, key: str, **kwargs: object) -> str:
        return translate(key, self.settings.get("language", DEFAULT_LANGUAGE), **kwargs)

    def _theme(self):
        return get_theme(self.settings.get("ui_theme", DEFAULT_THEME))

    def _visible(self, title: str, values: Sequence[str], footer: Optional[str] = None) -> list[str]:
        """`footer`, when given, is genuinely useful per-screen status (e.g.
        IDLE's aligned/not-aligned, RESULTS' online/offline note) — never a
        generic control hint ("rotate · push · 9=back" used to default
        here on every list screen regardless of whether it was even
        accurate, wasting a quarter of the 4-line panel on it). With no
        footer, the row it would have taken goes to one more visible item
        instead.

        When `values` doesn't fit within `rows` at a glance, also sets
        `self._scroll` to `(row_start, rows, start, len(values))` — row 1
        is always right after the title (row 0), regardless of whether a
        footer follows the item rows — so `render()` can draw a scrollbar
        showing where this page sits in the whole list (see its own
        `scroll` plumbing, and `rasterizer.py`'s `_draw_scrollbar` for how
        the real e-ink backend turns it into pixels). Left at its
        default (None, reset at the top of `render()`) when everything
        already fits, so no screen gets a scrollbar that has nothing to
        indicate."""
        rows = max(1, self.display.visible_rows - (2 if footer else 1))
        start = max(0, min(self.state.index, max(0, len(values) - rows)))
        theme = self._theme()
        lines = [title]
        for i in range(start, min(len(values), start + rows)):
            selected = i == self.state.index
            text = values[i]
            if selected and theme.wrap:
                text = f"{theme.wrap[0]}{text}{theme.wrap[1]}"
            lines.append((theme.marker if selected else theme.unmarked) + text)
            if selected and theme.invert:
                self._invert_row = len(lines) - 1
        if len(values) > rows:
            self._scroll = (1, rows, start, len(values))
        return [*lines, footer] if footer else lines

    def render(self, *, coalesce: bool = False) -> None:
        """Redraw the current screen. `coalesce=True` (only passed by
        `_move`, for same-screen scrolling, and a handful of other
        within-screen value changes — T9 typing, the WIFI_ACCESS
        countdown, a digit/backlight/speed adjustment) always draws a
        fast partial refresh, with no automatic promotion to a full one —
        confirmed on hardware that any auto "clean up" full refresh during
        or after scrolling (a fixed "every Nth" cadence, or an idle flush
        once scrolling stopped) was still visibly interrupting otherwise-
        smooth scrolling, so neither exists anymore; keypad "3" (see
        `handle()`) is the only way to force a full refresh, on demand,
        when ghosting actually needs clearing. `_set()` (any screen
        transition) always draws full (coalesce left at its default
        False): its content is a completely different frame from whatever
        came before, so there's nothing to usefully diff a partial refresh
        against, and a full refresh there also gives the user an
        unambiguous "this is a new screen" cue — don't make this
        coalesce=True again without an explicit request; it was tried and
        reverted (confirmed on hardware as wrong, especially noticeable
        backing out with "9"). The lines are always computed fresh from
        the current state either way, so a later render never draws
        anything stale. `_visible()` may also set `self._scroll` — see
        its own docstring — drawn as a scrollbar on screens whose list
        doesn't fit `visible_rows` at a glance."""
        s = self.state
        screen = s.screen
        self._invert_row: Optional[int] = None
        self._scroll: Optional[tuple[int, int, int, int]] = None
        if screen == "BOOT":
            lines = ["JapyScope Remote", "by JapySoft", "", "Starting…"]
        elif screen == "BOOT_PARK_CHECK":
            lines = self._visible(
                self._t("boot.park_question"),
                [self._t("boot.park_yes"), self._t("boot.park_no"), self._t("park.home")],
            )
        elif screen == "BOOT_SYNC_FAILED":
            lines = [
                self._t("boot.sync_failed_1"), self._t("boot.sync_failed_2"),
                self._t("boot.sync_failed_3"), self._t("boot.sync_failed_4"),
            ]
        elif screen == "IDLE":
            aligned = self._truth(self.runtime.get("aligned", "false"))
            s.idle_clock_minute = int(self.clock() // 60)
            now = datetime.fromtimestamp(self.clock(), tz=timezone.utc)
            try:
                now = now.astimezone(ZoneInfo(self.settings.get("timezone", "UTC")))
            except (TypeError, ValueError, ZoneInfoNotFoundError):
                pass
            lines = self._visible(
                f"JapyScope {now:%H:%M}", [self._t(k) for k in self.HOME],
                self._t("home.aligned") if aligned else self._t("home.not_aligned"),
            )
        elif screen == "MENU":
            items = [self._t(k) for k in self.menu]
            if self.settings.get("sudo_password_is_default") == "1":
                # Nagged on every Menu visit (not just once at first boot,
                # which is easy to miss) until the owner picks their own
                # sudo password instead of the random one generated at
                # install — see docs/CODES.md's "Sudo password" section
                # and shared/db.py's init_db().
                sudo_index = self.menu.index("menu.sudo_password")
                items[sudo_index] = f"{items[sudo_index]} (default!)"
            lines = self._visible(self._t("menu.title"), items)
        elif screen == "LANGUAGE":
            lines = self._visible(self._t("language.title"), [name for name, _ in LANGUAGES])
        elif screen == "THEME":
            lines = self._visible(self._t("theme.title"), [theme.label for theme in THEMES])
        elif screen == "CATALOG_MENU":
            lines = self._visible("CATALOG", self.CATALOG)
        elif screen == "CUSTOM_CATALOGS":
            names = [row["name"] for row in self.catalogs.list_catalogs()]
            lines = self._visible("Custom catalogs", names or ["(empty)"])
        elif screen == "LIST":
            labels = [f"{o.name} [Alt:{'—' if o.alt is None else f'{round(o.alt)}°'}]" for o in s.list_items]
            lines = self._visible(f"{s.catalog_title} ({len(labels)})", labels or ["(empty)"])
        elif screen == "TYPE":
            lines = ["SmartSearch", s.text + "_", "push=search BKSP=delete", "FN2=back · 9=wxyz"]
        elif screen == "RESULTS":
            labels = [o.name for o in s.results]
            note = "online + local" if s.online_available else "offline · local only"
            lines = self._visible("Search results", labels or ["Nothing found"], note + " · 9=back")
        elif screen == "WARN":
            warnings = []
            not_aligned = not self._truth(self.runtime.get("aligned", "false"))
            if not_aligned:
                warnings.append("Not aligned — pointing may be off")
            below_horizon = s.selected and s.selected.alt is not None and s.selected.alt < 0
            if below_horizon:
                warnings.append(f"Below horizon ({s.selected.alt:.0f}°)")
                # Only room for a 3rd line (4-line panel: title + 2 + footer)
                # when "Not aligned" isn't already taking the other slot.
                if not not_aligned:
                    hours = self._rise_estimate(s.selected)
                    if hours is not None:
                        warnings.append("Rising now" if hours < 0.1 else f"Rises in ~{hours:.1f}h")
            lines = ["WARNING", *(warnings or ["Confirm slew"]), "push=slew · 9=back"]
        elif screen == "TRACK":
            obj = s.selected or SearchResult("Unknown")
            lines = ["TRACKING", obj.name, f"RA {obj.ra or '—'}", f"Dec {obj.dec or '—'} · 9=back"]
        elif screen == "SLEW":
            lines = ["SLEWING TO", s.selected.name if s.selected else "—", self._slew_progress_line(), "7=abort"]
        elif screen == "SLEW_ABORTED":
            lines = ["SLEW ABORTED", s.selected.name if s.selected else "—", "push=continue", "9=back"]
        elif screen == "ALIGN_STAR_PICK":
            lines = self._visible(f"Point {s.align_points + 1}", [star.name for star in STARS])
        elif screen == "ALIGN_JOG":
            lines = [f"Point to {s.jog_target}", f"Speed {SPEED_RATE_LABELS.get(s.speed, '—')}", "2/8/4/6/stick=jog", "7=spd · push=ok · 9=back"]
        elif screen == "ALIGN_MORE":
            lines = self._visible(f"Points: {s.align_points}", ["Add another point", "Finish alignment"])
        elif screen == "ALIGN_CONFIRM":
            lines = self._visible("Looks right?", ["Yes, done", "Fine-tune"])
        elif screen == "ALIGN_SAVE":
            lines = ["ALIGNED", "Saving alignment…", "", ""]
        elif screen == "SPEED_ADJUST":
            lines = ["Jog speed", SPEED_RATE_LABELS.get(s.speed, "—"), "rotate=change", "push/9=back"]
        elif screen == "PARK_CONFIRM":
            lines = self._visible(
                self._t("park.confirm_question"), [self._t("park.confirm_yes"), self._t("park.confirm_cancel")]
            )
        elif screen == "PARKING":
            lines = [self._t("park.parking"), "", "", self._t("park.abort")]
        elif screen == "PARKED":
            lines = self._visible(
                self._t("park.parked_title"),
                [self._t("park.unpark"), self._t("park.power_off"), self._t("home.dev_tools"), self._t("park.home")],
            )
        elif screen == "WIFI_ACCESS":
            remain = max(0, int(s.access_expires - self.clock()))
            lines = [
                "Web UI access code",
                s.access_code,
                f"{self._local_ip()}:8080 · {remain // 60:02}:{remain % 60:02}",
                "push=new code · 9=back",
            ]
        elif screen == "WIFI_SETUP":
            password_path = os.environ.get(
                "JAPYSCOPE_AP_PASSWORD_FILE", "/etc/japyscope/setup-ap-password"
            )
            try:
                password = Path(password_path).read_text(encoding="ascii").strip()
            except OSError:
                password = "see local admin"
            lines = ["Join JapyScope-Setup", f"Password: {password}", "Open 192.168.4.1:8080", "9=back"]
        elif screen == "BACKLIGHT":
            levels = ("Off", "Med", "High")
            labels = [f"{ch}: {levels[s.backlight[i]]}" for i, ch in enumerate("RGB")]
            lines = self._visible("Backlight", labels)
        elif screen in {"DEVTOOLS", "SUDO_SET"}:
            entered = " ".join(map(str, s.digits))
            slots = (entered + " " if entered else "") + " ".join([str(s.digit_value), *(["_"] * max(0, 3 - len(s.digits)))])
            lines = ["Dev Tools" if screen == "DEVTOOLS" else "Set sudo password", f"[ {slots} ]", *(("type code  BKSP=del", "0000=exit") if screen == "DEVTOOLS" else ("type 4 digits  BKSP=del", "FN2=cancel"))]
        elif screen == "LOCATION":
            lines = ["Location", f"Lat {self.settings.get('latitude')}", f"Lon {self.settings.get('longitude')}", "push/9=back"]
        elif screen == "ABOUT":
            version = current_version() or "dev"
            lines = [
                self._t("about.line1"), self._t("about.line2"),
                self._t("about.line3", version=version), self._t("footer.push_back"),
            ]
        elif screen == "DRIVER_SELECT":
            lines = self._visible("Mount driver", ["Sky-Watcher Alt-Az"])
        elif screen == "IFACE_SELECT":
            lines = self._visible("Mount interface", [label for _, label in self.MOUNT_INTERFACES])
        elif screen == "CONNECTION":
            current = self.settings.get("mount_interface", "rj12")
            label = dict(self.MOUNT_INTERFACES).get(current, current)
            lines = self._visible(f"Connection: {label}", [self._t("connection.reconnect")])
        elif screen == "DEV_REPO_SELECT":
            lines = self._visible("Set repo", list(self.REPOS))
        elif screen == "DEV_CHANNEL_SELECT":
            lines = self._visible("Update channel", [label for _, label in self.UPDATE_CHANNELS])
        elif screen == "DEV_SCRIPT_SELECT":
            lines = self._visible("Run custom script", s.dev_scripts or ["(no .sh scripts found)"])
        elif screen == "DEV_OFFICIAL_SCRIPT_SELECT":
            lines = self._visible("Run official script", s.dev_scripts or ["(none found / offline)"])
        elif screen == "WIFI_SWITCH_SELECT":
            lines = self._visible("Switch Wi-Fi network", s.wifi_switch_labels)
        elif screen == "BT_SCAN_SELECT":
            lines = self._visible(
                "Select Bluetooth device", [name for _, name in s.bt_scan_results] or ["(none found)"]
            )
        elif screen == "DEV_MESSAGE":
            lines = [*s.dev_message, "push/9=back"]
        elif screen == "UPDATE_STATUS":
            phase_text = {
                "checking": "Checking for update…",
                "downloading": "Downloading…",
                "installing": "Installing…",
            }.get(self.runtime.get("update_phase", ""), "Working…")
            lines = ["Software Update", phase_text, "", "9=hide (keeps running)"]
        elif screen == "UPDATE_RESULT":
            lines = [*s.dev_message, "push/9=continue"]
        elif screen == "TIME_SYNC":
            synced, method = self._time_sync_status()
            lines = [
                "Clock synchronized" if synced else "Clock NOT synchronized",
                method,
                "",
                "push/9=back",
            ]
        elif screen == "SYSTEM_CONFIRM":
            lines = ["Power off controller?", "push=yes", "", "9=back"]
        elif screen == "SHUTDOWN":
            lines = ["SHUTTING DOWN…"]
        elif screen == "FN2_EASTER":
            lines = ["Made in Piconcillo.", "Solder and stubbornness.", "", "push/9=back"]
        elif screen == "ERROR":
            lines = ["Cannot slew", s.error_message, "", "push/9=back"]
        else:
            lines = [screen]
        visible_lines = lines[: self.display.visible_rows]
        try:
            self.display.draw_lines(
                visible_lines, invert_row=self._invert_row, partial=coalesce, scroll=self._scroll,
            )
        except OSError as exc:  # includes TimeoutError (BUSY stuck high)
            # A glitchy refresh must not take down the app (and indiserver/tracking with it).
            logger.warning("Display refresh failed, re-initialising on the next draw: %s", exc)
            self.display.reset_after_error()

    def _move(self, key: str, count: int, wrap: bool = True) -> bool:
        """Scroll the current list/menu by one item on ENC_UP/ENC_DOWN.
        """
        if key == "1":
            key = ENC_UP
        elif key == "7" and self.state.screen != "IDLE":
            key = ENC_DOWN
        if key not in (ENC_UP, ENC_DOWN) or count <= 0:
            return False
        delta = -1 if key == ENC_UP else 1
        self.state.index = (self.state.index + delta) % count if wrap else max(0, min(count - 1, self.state.index + delta))
        self.render(coalesce=True)
        return True

    def _jog_axis_state(self, axis: str) -> JogAxisState:
        return self.state.jog_ns if axis == "ns" else self.state.jog_we

    def _refresh_mount_busy(self) -> None:
        """Persisted via StateRepo so install/update.py, a separate
        process, can avoid running apt while the mount is moving. True
        while any jog axis is held, a goto is in flight (SLEW, before
        tracking is confirmed) or a park is (PARKING); not during
        steady tracking."""
        s = self.state
        busy = bool(s.jog_ns.direction or s.jog_we.direction or s.screen in ("SLEW", "PARKING"))
        self.runtime.set("mount_busy", "true" if busy else "false")

    def _jog(self, key: str, momentary: bool = False) -> bool:
        """Continuous manual motion for held keys, with bounded encoder taps.
        N/S and E/W are independent axes (see JOG_AXES above) -- holding
        one doesn't stop or replace the other, so diagonal motion (both
        held at once, e.g. the joystick pushed diagonally) actually moves
        both. Returns whether `key` was a jog key at all, same calling
        convention as `_move`, so callers fall through to their own
        handling otherwise."""
        direction = JOG_DIRECTIONS.get(key)
        if direction is None:
            return False
        axis = JOG_AXES[direction]
        axis_state = self._jog_axis_state(axis)
        if key == axis_state.blocked_key:
            return True
        if axis_state.direction:
            # A rotary detent must not stop or replace a jog held by another
            # input that happens to use the same direction code.
            if momentary or axis_state.direction == direction:
                return True
            if not self._stop_jog_axis(axis, "direction changed"):
                return True
        try:
            self.indi.jog(direction, self.state.speed)
            axis_state.direction = direction
            axis_state.key = key
            axis_state.started_at = self._mono()
            if momentary:
                self._stop_jog_axis(axis, "encoder detent")
        except (NotImplementedError, ConnectionError, OSError, subprocess.SubprocessError) as exc:
            # Issue #119's real-hardware DEBUG capture: indi_setprop/indi_getprop
            # failing after ~2s (their own property-wait timeout, not the 10s
            # subprocess timeout) under Pi load, confirming jog() itself never
            # reaches the driver here -- no motion has started. Aborting
            # unconditionally used to send a real TELESCOPE_ABORT_MOTION on
            # every such glitch, which could stop an unrelated slew/track
            # already in progress. Only a failed *stop* (_stop_jog_axis below)
            # still aborts, since a real motion may already be running there.
            logger.error("INDI-004 jog failed: %s", exc)
        self._refresh_mount_busy()
        return True

    def _best_effort_abort(self) -> bool:
        try:
            self.indi.abort()
            return True
        except Exception as exc:
            logger.error("INDI-004 jog safety abort failed: %s", exc)
            return False

    def _stop_jog_axis(self, axis: str, reason: str = "key released") -> bool:
        axis_state = self._jog_axis_state(axis)
        direction = axis_state.direction
        if not direction:
            return True
        try:
            self.indi.stop_jog(direction)
        except (AttributeError, NotImplementedError, ConnectionError, OSError, subprocess.SubprocessError) as exc:
            logger.error("INDI-004 jog stop failed (%s): %s", reason, exc)
            if not self._best_effort_abort():
                return False
        axis_state.direction = ""
        axis_state.key = ""
        axis_state.started_at = 0.0
        self._refresh_mount_busy()
        self._start_japyscope_event_from_jog()
        return True

    def _stop_jog(self, reason: str = "key released") -> bool:
        """Stops whichever axis/axes are currently held -- for callers
        that don't know (or don't need to know) which one: process
        teardown, a screen change, the bare `handle()` release path's
        key-without-a-matching-axis case. Prefer `_stop_jog_axis()`
        directly when the axis is already known."""
        stopped_ns = self._stop_jog_axis("ns", reason)
        stopped_we = self._stop_jog_axis("we", reason)
        return stopped_ns and stopped_we

    def _park_alt_az(self) -> tuple[float, float]:
        """The configured park position (Settings page's "Park
        Configuration"), as (alt, az) in degrees.

        "zenith": straight up -- azimuth is meaningless there, any value
        works. "home": the SynScan Alt-Az GTi's own mechanical home
        position (tube level, pointing north) -- this specific value is
        NOT independently confirmed against real hardware (unlike
        "zenith", which is geometry, not a hardware fact); verify it
        matches the actual power-on position before relying on it.
        "custom": the saved `park_alt`/`park_az` settings directly."""
        mode = self.settings.get("park_mode", "zenith")
        if mode == "zenith":
            return 90.0, 0.0
        if mode == "home":
            return 0.0, 0.0
        try:
            alt = float(self.settings.get("park_alt", "45"))
            az = float(self.settings.get("park_az", "180"))
        except (TypeError, ValueError):
            return 45.0, 180.0
        # Same ranges the Web UI enforces; a stored nan/out-of-range value must never reach the mount.
        if not (math.isfinite(alt) and math.isfinite(az) and 0.0 <= alt <= 90.0 and 0.0 <= az < 360.0):
            logger.error("Ignoring invalid custom park position alt=%r az=%r; using 45/180", alt, az)
            return 45.0, 180.0
        return alt, az

    def _sync_park_position(self) -> bool:
        """BOOT_PARK_CHECK's "Yes — parked": tell the driver it's
        actually at the configured park position instead of leaving
        whatever RA/Dec it happened to have before the reboot --
        confirmed on hardware as a real gap (the driver's own
        connection setting has no memory of a previous session's
        position; see `IndiClient.sync_alt_az()`'s docstring).

        Returns whether it succeeded, so the caller only marks
        `parked`/advances the screen on success -- same pattern as
        `_unpark()`."""
        location = self._valid_location()
        if location is None:
            # Syncing from a bad site location would teach the driver a wrong sky position.
            logger.error("INDI-002 boot park-position sync skipped: stored latitude/longitude are invalid")
            self.state.return_screen = "BOOT_PARK_CHECK"
            self._devtools_message(["Location invalid", "Fix it in Web UI", "-> Settings"])
            return False
        latitude, longitude = location
        alt, az = self._park_alt_az()
        try:
            self.indi.unpark()
            self.indi.sync_alt_az(alt, az, latitude, longitude)
            # The owner says the mount is physically at park: keep its current
            # encoders as park, so this park() can never slew it elsewhere.
            self.indi.set_park_current()
            self.indi.park()
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 boot park-position sync failed: %s", exc)
            s = self.state
            s.return_screen = "BOOT_PARK_CHECK"
            self._devtools_message(["Could not sync park", "position with the driver", "Check Diagnostics"])
            return False
        return True

    def _park_to_configured_position(self) -> bool:
        """PARK_CONFIRM's "Yes" -- writes the configured Park
        Configuration (Settings page) to the driver's own park position
        before commanding `park()`, which otherwise slews to whatever
        position the driver already has (its own default, or a stale
        one from a previous session) instead of what's configured here.
        Returns whether it succeeded, so the caller only proceeds to the
        actual park command on success -- same pattern as
        `_sync_park_position()`/`_unpark()`."""
        alt, az = self._park_alt_az()
        try:
            self.indi.set_park_position(alt, az)
        except (AttributeError, NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 setting park position failed: %s", exc)
            s = self.state
            s.return_screen = "PARK_CONFIRM"
            self._devtools_message(["Could not set park", "position with the driver", "Check Diagnostics"])
            return False
        return True

    def _unpark(self) -> bool:
        """Sends the mount's own unpark command before clearing the local
        `parked` flag — a bare `runtime.set("parked", "false")` used to
        leave the driver itself still parked, which real drivers reject
        every subsequent goto/sync/jog against. Returns whether it
        succeeded, so callers only leave PARKED on success."""
        try:
            self.indi.unpark()
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 unpark failed: %s", exc)
            return False
        self.runtime.set("parked", "false")
        return True

    def _unpark_failed(self, return_screen: str) -> None:
        self.state.return_screen = return_screen
        self._devtools_message(["Could not unpark mount", "check INDI connection"])

    def _unpark_for_alignment(self, return_screen: str) -> bool:
        """Entry gate for the two flows that move the mount and then teach
        it where it is: the boot question's "No — sync now" and Menu ->
        Alignment. `INDI::Telescope` rejects `TELESCOPE_MOTION_*` (jog) and
        `EQUATORIAL_EOD_COORD` writes while parked, and the driver comes back
        up parked after every restart — so from park every input in those
        flows was dropped by the driver while this app happily carried on,
        leaving a position nothing had actually confirmed.

        Sent unconditionally rather than when this app's own `parked` flag
        says so: the flag is stale at boot, and `unpark()` is a no-op on a
        driver that is already unparked (it just logs "Telescope already
        unparked"). Returns whether the driver took it; on failure the flow
        stops here with a message instead of running where nothing works."""
        if self._unpark():
            return True
        s = self.state
        s.return_screen = return_screen
        self._devtools_message(["Could not unpark mount", "check INDI connection", "before aligning"])
        return False

    def _abort_slew(self) -> None:
        """Sends the mount's own abort command before leaving the SLEW
        screen — pressing "7" used to just switch screens without ever
        telling the driver to stop, leaving a real mount still slewing
        toward the (possibly wrong, pre-sync) target in the background.
        Best-effort, same as `_jog()`'s failure handling: still shows
        SLEW_ABORTED either way, since the UI has no better screen to
        offer if the abort command itself fails to reach the driver."""
        try:
            self.indi.abort()
        except (NotImplementedError, ConnectionError, OSError, subprocess.SubprocessError) as exc:
            logger.error("INDI-002 abort failed: %s", exc)

    def _confirm_align_point(self) -> None:
        """Called when the wheel is pushed on ALIGN_JOG: the star picked on
        ALIGN_STAR_PICK is now centered, so tell the mount driver "you are
        pointed at this star's real coordinates" via INDI Sync — this is
        what actually teaches the driver's pointing/alignment model,
        star by star. Used by both the Manual (2 stars) menu flow and the
        boot-time single-star quick sync (`s.boot_sync`)."""
        s = self.state
        star = s.align_star
        if s.boot_sync:
            if star is not None:
                try:
                    self.indi.sync(star.ra, star.dec)
                except (NotImplementedError, ConnectionError) as exc:
                    logger.error("INDI-002 boot Sync failed: %s", exc)
                    self._set("BOOT_SYNC_FAILED")
                    return
            s.boot_sync = False
            self.runtime.set("aligned", "true")
            self.runtime.set("parked", "false")
            self._set("IDLE")
            return
        if star is not None:
            try:
                self.indi.sync(star.ra, star.dec)
            except NotImplementedError as exc:
                logger.error("INDI-002 alignment sync failed: %s", exc)
            except ConnectionError as exc:
                logger.error("INDI-002 alignment sync failed: %s", exc)
                # Not counted: the driver learned nothing from this star.
                s.return_screen = "ALIGN_JOG"
                self._devtools_message(["Sync not accepted", "recenter and retry", "or pick another star"])
                return
        s.align_points += 1
        self._set("ALIGN_STAR_PICK" if s.align_points < 2 else "ALIGN_MORE")

    def handle(self, key: str) -> None:
        # TEMPORARY: key omitted on SUDO_SET -- that screen reads ENC_UP/
        # ENC_DOWN/ENC_PUSH directly to build the sudo password digit by
        # digit (_digits()), so logging the raw key there would let
        # anyone reading DEBUG logs reconstruct it.
        if self.state.screen == "SUDO_SET":
            logger.debug("DIAG handle() screen=SUDO_SET at %.3f", self.clock())
        else:
            logger.debug("DIAG handle() key=%r screen=%s at %.3f", key, self.state.screen, self.clock())
        s = self.state
        tap_key = tapped_key(key)
        momentary = tap_key is not None
        if momentary:
            key = tap_key
        up_key = released_key(key)
        if up_key is not None:
            # Only the input that started the active hold owns its
            # release. Different devices can map to the same mount
            # direction (for example keypad "2" and joystick ENC_UP both
            # mean north) -- and each axis (NS/WE) releases independently
            # of the other.
            for axis in ("ns", "we"):
                axis_state = self._jog_axis_state(axis)
                if up_key == axis_state.key:
                    self._stop_jog_axis(axis)
                if up_key == axis_state.blocked_key:
                    axis_state.blocked_key = ""
            return
        # Keypad "3" — manual "force a full refresh" on the current
        # screen, no state change. The only way to clear ghosting left
        # over from scrolling's partial refreshes, since nothing does
        # that automatically; excluded on TYPE, where it's still a T9
        # letter key ("ghi").
        if key == "3" and s.screen not in ("TYPE", "DEVTOOLS", "SUDO_SET"):
            self.render()
            return
        # Keypad "5" — the center key below the 2/4/6/8 jog directions,
        # phone-keypad "OK" position — stands in for ENC_PUSH everywhere
        # except TYPE, where it's still a T9 letter key ("mno"). Same
        # stopgap spirit as "1"/"7" standing in for ENC_UP/ENC_DOWN in
        # _move() while the KY-040 rotary encoder is unreliable. DEVTOOLS/
        # SUDO_SET take the keypad's digits literally (see _digits()).
        if key == "5" and s.screen not in ("TYPE", "DEVTOOLS", "SUDO_SET"):
            key = ENC_PUSH
        if s.screen == "BOOT_PARK_CHECK":
            if self._move(key, 3): return
            if key == "9":
                # Same destination as the Home option below -- lets the
                # owner reach Home (and through it Menu -> Wi-Fi / Web
                # access) without first committing to either park answer.
                # Nothing sent to the mount, same contract as PARKED's own
                # Home option: it keeps coming up parked after every
                # restart until explicitly unparked (Menu -> Park/Unpark,
                # or BOOT_PARK_CHECK's own "No" next boot).
                self._set("IDLE")
            elif key == ENC_PUSH:
                if s.index == 0:
                    if not self._sync_park_position():
                        return
                    self.runtime.set("parked", "true")
                    self._set("PARKED")
                elif s.index == 1:
                    # "No — sync now": point at a known star, center it, and
                    # sync on it for real — see ALIGN_STAR_PICK/ALIGN_JOG
                    # below, entered here with boot_sync set so confirming
                    # the point returns to IDLE instead of looping into the
                    # full Manual (2 stars) menu flow. Unpark first: the
                    # driver comes back up parked after every restart, and
                    # both the jog below and the sync at the end of it are
                    # rejected while parked.
                    if not self._unpark_for_alignment("BOOT_PARK_CHECK"):
                        return
                    s.boot_sync = True
                    s.align_points = 0
                    self._set("ALIGN_STAR_PICK")
                else:
                    self._set("IDLE")
            return
        if s.screen == "BOOT_SYNC_FAILED":
            if key == ENC_PUSH:
                s.boot_sync = True
                s.align_points = 0
                self._set("ALIGN_STAR_PICK")
            elif key == "9": self._set("BOOT_PARK_CHECK", 1)
            return
        if s.screen == "IDLE":
            if self._move(key, len(self.HOME)): return
            # Manual jog from the home screen, not just TRACK/ALIGN_JOG --
            # requested so the mount can be nudged without first starting
            # a slew or alignment. _move() above already claims
            # ENC_UP/ENC_DOWN/"1"/"7" for Home menu navigation and
            # returns early for them, so only the keys it doesn't use
            # (keypad 2/4/6/8, and the external joystick's X-axis) ever
            # reach _jog() here -- the rotary encoder still scrolls HOME
            # exactly as before.
            if self._jog(key, momentary=momentary): return
            if key == ENC_PUSH:
                s.return_screen = "IDLE"
                self._set(("MENU", "CATALOG_MENU", "DEVTOOLS")[s.index]); s.digits = []
            elif key == "7": self._speed("IDLE")
            elif key == FN2: self._set("FN2_EASTER")
            return
        if s.screen == "MENU":
            if self._move(key, len(self.menu)): return
            if key == "9": self._set("IDLE")
            elif key == ENC_PUSH: self._select_menu()
            return
        if s.screen == "CATALOG_MENU":
            if self._move(key, len(self.CATALOG)): return
            if key == "9": self._set("IDLE")
            elif key == ENC_PUSH: self._open_catalog()
            return
        if s.screen == "CUSTOM_CATALOGS":
            rows = self.catalogs.list_catalogs()
            s.index = min(s.index, max(0, len(rows) - 1))  # catalogs can be deleted in the Web UI meanwhile
            if self._move(key, max(1, len(rows))): return
            if key == "9": self._set("CATALOG_MENU", 1)
            elif key == ENC_PUSH and rows:
                row = rows[s.index]; s.catalog_id = row["id"]
                s.list_items = [
                    self._with_live_alt(SearchResult(i["name"], i["ra"], i["dec"], i["type"], i["source"]))
                    for i in self.catalogs.list_items(row["id"])
                ]
                s.catalog_title = row["name"]; self._set("LIST")
            return
        if s.screen == "LIST":
            if self._move(key, max(1, len(s.list_items)), wrap=False): return
            if key == "9": self._leave_list()
            elif key == ENC_PUSH and s.list_items: self._confirm_slew(s.list_items[s.index], "LIST")
            return
        if s.screen == "TYPE": self._type(key); return
        if s.screen == "RESULTS":
            if self._move(key, max(1, len(s.results)), wrap=False): return
            # Keeps s.text so the query can be refined, but the multi-tap
            # cycle belongs to the typing that happened before this search
            # -- continuing it here would let a same-key press land in the
            # middle of the preserved text instead of starting a new
            # character, same as BKSP already resets it mid-TYPE.
            if key == "9": s.t9_key = None; s.bksp_at = 0.0; self._set("TYPE")
            elif key == ENC_PUSH and s.results: self._confirm_slew(s.results[s.index], "RESULTS")
            return
        if s.screen == "WARN":
            if key == ENC_PUSH: self._begin_slew()
            elif key == "9": self._set(s.return_screen)
            return
        if s.screen == "SLEW":
            if key == "7": self._abort_slew(); self._set("SLEW_ABORTED")
            return
        if s.screen == "PARKING":
            if key == "7":
                s.transition_at = 0
                self._abort_slew()
                self._set("IDLE")
            return
        if s.screen == "SLEW_ABORTED":
            if key == ENC_PUSH: self._begin_slew()
            elif key == "9": self._set("IDLE")
            return
        if s.screen == "TRACK":
            if self._jog(key, momentary=momentary): return
            if key == "9": self._set("IDLE")
            elif key == "7": self._speed("TRACK")
            return
        if s.screen == "SPEED_ADJUST":
            key = {"1": ENC_UP, "7": ENC_DOWN}.get(key, key)
            idx = SPEEDS.index(s.speed)
            if key in (ENC_UP, ENC_DOWN):
                s.speed = SPEEDS[max(0, min(len(SPEEDS) - 1, idx + (-1 if key == ENC_UP else 1)))]; self.render(coalesce=True)
            elif key in (ENC_PUSH, "9"): self._set(s.return_screen)
            return
        if s.screen == "ALIGN_STAR_PICK":
            if self._move(key, len(STARS)): return
            if key == "9":
                if s.boot_sync:
                    s.boot_sync = False
                    self._set("BOOT_PARK_CHECK", 1)
                else:
                    self._set_menu("menu.alignment")
            elif key == ENC_PUSH:
                s.align_star = STARS[s.index]
                s.jog_target = s.align_star.name
                self._set("ALIGN_JOG")
            return
        if s.screen == "ALIGN_JOG":
            if self._jog(key, momentary=momentary): return
            if key == "7": self._speed("ALIGN_JOG")
            elif key == "9":
                if s.boot_sync: self._set("ALIGN_STAR_PICK")
                else: self._set_menu("menu.alignment")
            elif key == ENC_PUSH:
                self._confirm_align_point()
            return
        if s.screen == "ALIGN_MORE":
            if self._move(key, 2): return
            if key == "9": self._set_menu("menu.alignment")
            elif key == ENC_PUSH: self._set("ALIGN_STAR_PICK" if s.index == 0 else "ALIGN_CONFIRM")
            return
        if s.screen == "ALIGN_CONFIRM":
            if self._move(key, 2): return
            if key == "9": self._set_menu("menu.alignment")
            elif key == ENC_PUSH:
                if s.index == 0:
                    self.runtime.set("aligned", "true")
                    s.transition_at = self._mono() + 1.5
                    self._set("ALIGN_SAVE")
                else: self._set("ALIGN_STAR_PICK")
            return
        if s.screen == "PARK_CONFIRM":
            if self._move(key, 2): return
            if key == "9" or (key == ENC_PUSH and s.index == 1): self._set_menu("menu.park_toggle")
            elif key == ENC_PUSH:
                if not self._park_to_configured_position():
                    return
                try:
                    self.indi.park()
                except (NotImplementedError, ConnectionError) as exc:
                    logger.error("INDI-002 park failed: %s", exc)
                    s.return_screen = "PARK_CONFIRM"
                    self._devtools_message(["Could not park mount", "check INDI connection"])
                    return
                # Same reasoning as _begin_slew(): the mount is no longer
                # pointed at whatever it was observing the instant park()
                # is accepted, regardless of how long the physical slew to
                # the park position actually takes.
                self._close_japyscope_event()
                s.transition_at = self._mono() + PARK_CONFIRM_TIMEOUT_SECONDS
                self._set("PARKING")
            return
        if s.screen == "PARKED":
            if self._move(key, 4): return
            if key == "9":
                # Same destination as the Home option below -- PARKED handled
                # no keys at all apart from the wheel, so the owner was stuck
                # here until they unparked or powered off.
                self._set("IDLE")
            elif key == ENC_PUSH and s.index == 0:
                if self._unpark(): self._set("IDLE")
                else: self._unpark_failed("PARKED")
            elif key == ENC_PUSH and s.index == 1: self._shutdown()
            elif key == ENC_PUSH and s.index == 3:
                # Home while staying parked, with nothing sent to the mount:
                # getting at the home screen (and through it Menu -> Wi-Fi /
                # Web access for the Web UI code) must not cost a motion
                # command. The driver keeps its own parked state and this
                # app's `parked` flag stays true, so unparking is still an
                # explicit choice -- Unpark above, or Menu -> Park / Unpark
                # once on Home.
                self._set("IDLE")
            elif key == ENC_PUSH:
                # Dev Tools from PARKED without unparking first -- unparking
                # is a real mount motion the owner shouldn't have to trigger
                # just to reach a settings menu. s.return_screen (read by
                # _digits()/_devtools_code()/every Dev Tools subscreen's "9")
                # makes the whole subtree come back here instead of
                # defaulting to IDLE, which would wrongly suggest the mount
                # had been unparked.
                s.return_screen = "PARKED"
                self._set("DEVTOOLS"); s.digits = []
            return
        if s.screen == "WIFI_ACCESS":
            if key == "9": self._set_menu("menu.wifi_access")
            elif key == ENC_PUSH:
                # Revoke the old code explicitly -- issue() keys on the new
                # code string, so it would otherwise leave the old one valid
                # (and loggable-with) until its own 10-minute expiry.
                old_code = s.access_code
                self._issue_access_code()
                if old_code: self.codes.revoke(old_code)
                s.access_last_remaining = -1
                self.render(coalesce=True)
            return
        if s.screen == "BACKLIGHT":
            if self._move(key, 3): return
            if key == ENC_PUSH:
                s.backlight[s.index] = (s.backlight[s.index] + 1) % 3
                try:
                    self.backlight.set(*s.backlight)
                except NotImplementedError:
                    logger.warning("Backlight hardware not wired; level %s not applied", s.backlight)
                self.render(coalesce=True)
            elif key == "9": self._set_menu("menu.backlight")
            return
        if s.screen == "LANGUAGE":
            if self._move(key, len(LANGUAGES)): return
            if key == "9": self._set_menu("menu.language")
            elif key == ENC_PUSH:
                self.settings.set("language", LANGUAGES[s.index][1])
                self._set_menu("menu.language")
            return
        if s.screen == "THEME":
            if self._move(key, len(THEMES)): return
            if key == "9": self._set_menu("menu.theme")
            elif key == ENC_PUSH:
                self.settings.set("ui_theme", THEMES[s.index].key)
                self._set_menu("menu.theme")
            return
        if s.screen in {"DEVTOOLS", "SUDO_SET"}: self._digits(key); return
        if s.screen == "DEV_REPO_SELECT":
            if self._move(key, len(self.REPOS)): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH:
                self.settings.set("update_repo", self.REPOS[s.index])
                self._set(s.return_screen)
            return
        if s.screen == "DEV_CHANNEL_SELECT":
            if self._move(key, len(self.UPDATE_CHANNELS)): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH:
                self.settings.set("update_channel", self.UPDATE_CHANNELS[s.index][0])
                self._set(s.return_screen)
            return
        if s.screen == "IFACE_SELECT":
            if self._move(key, len(self.MOUNT_INTERFACES)): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH:
                selected = self.MOUNT_INTERFACES[s.index][0]
                if selected == "bluetooth" and self.settings.get("bluetooth_mount_paired", "0") != "1":
                    # Not paired yet — scan instead of just recording the
                    # choice, since there's no mount to talk to otherwise.
                    self._start_bluetooth_scan()
                elif selected == "wifi":
                    self._connect_mount_wifi()
                elif selected == "synscan_app":
                    self._connect_mount_app()
                else:
                    self.settings.set("mount_interface", selected)
                    self._set(s.return_screen)
            return
        if s.screen == "CONNECTION":
            if self._move(key, 1): return
            if key == "9": self._set_menu("menu.connection"); return
            if key == ENC_PUSH:
                s.return_screen = "CONNECTION"
                self._menu_reconnect()
            return
        if s.screen == "DEV_SCRIPT_SELECT":
            if self._move(key, max(1, len(s.dev_scripts)), wrap=False): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH and s.dev_scripts: self._run_custom_script(s.dev_scripts[s.index])
            return
        if s.screen == "DEV_OFFICIAL_SCRIPT_SELECT":
            if self._move(key, max(1, len(s.dev_scripts)), wrap=False): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH and s.dev_scripts: self._run_official_script(s.dev_scripts[s.index])
            return
        if s.screen == "WIFI_SWITCH_SELECT":
            if self._move(key, len(self.WIFI_SWITCH_SLOTS)): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH: self._devtools_wifi_switch(self.WIFI_SWITCH_SLOTS[s.index])
            return
        if s.screen == "BT_SCAN_SELECT":
            if self._move(key, max(1, len(s.bt_scan_results)), wrap=False): return
            if key == "9": self._set(s.return_screen); return
            if key == ENC_PUSH and s.bt_scan_results:
                mac, name = s.bt_scan_results[s.index]
                self._devtools_bluetooth_pair(mac, name)
            return
        if s.screen == "DEV_MESSAGE":
            if key in ("9", ENC_PUSH): self._set(s.return_screen)
            return
        if s.screen == "UPDATE_STATUS":
            # Just hides it -- the update (a separate process,
            # `install/update.py`) keeps running either way; there is
            # nothing here to cancel. `update_dismissed` stops
            # `_poll_update_status` from immediately bringing it right
            # back on the very next tick while the same update is still
            # running.
            if key in ("9", ENC_PUSH):
                s.update_dismissed = True
                self._set("IDLE")
            return
        if s.screen == "UPDATE_RESULT":
            if key in ("9", ENC_PUSH): self._set("BOOT_PARK_CHECK")
            return
        if s.screen == "SYSTEM_CONFIRM":
            if key == "9": self._set_menu("menu.system")
            elif key == ENC_PUSH: self._shutdown()
            return
        if s.screen in {"LOCATION", "ABOUT", "TIME_SYNC"}:
            if key in ("9", ENC_PUSH):
                self._set_menu({"LOCATION": "menu.location", "ABOUT": "menu.about", "TIME_SYNC": "menu.time_sync"}[s.screen])
            return
        if s.screen == "ERROR" and key in ("9", ENC_PUSH):
            self._set(s.return_screen)
            return
        if s.screen in {"WIFI_SETUP", "DRIVER_SELECT"} and key in ("9", ENC_PUSH):
            # Both are only reachable via Dev Tools codes (5000/5555) — back
            # goes to wherever Dev Tools itself was opened from (IDLE, or
            # PARKED without having to unpark first).
            self._set(s.return_screen)
            return
        if s.screen == "FN2_EASTER" and key in ("9", ENC_PUSH):
            self._set("IDLE")

    def _speed(self, return_screen: str) -> None:
        self.state.return_screen = return_screen; self._set("SPEED_ADJUST")

    def _issue_access_code(self) -> None:
        s = self.state
        s.access_code = f"{random.SystemRandom().randrange(100000, 1000000)}"
        s.access_expires = self.clock() + 600  # wall clock: the stored code expires on the same basis
        self.codes.issue(s.access_code, 600)

    def _mint_or_reuse_access_code(self) -> None:
        """Only mint a fresh code (and restart the 10-minute countdown) when
        the current one is gone or expired -- reused by both the menu's
        WIFI_ACCESS entry and `_poll_wake_access_code()`'s external trigger,
        so glancing at a still-valid, already-in-use code never invalidates
        it early. A deliberate new one is a push on the WIFI_ACCESS screen
        itself, which calls `_issue_access_code()` directly and revokes the
        old code."""
        s = self.state
        if not s.access_code or self.clock() >= s.access_expires:
            self._issue_access_code()
        s.access_last_remaining = -1

    def _select_menu(self) -> None:
        s = self.state
        item = self.menu[s.index]
        if item == "menu.time_sync": self._set("TIME_SYNC")
        elif item == "menu.alignment":
            # Alignment jogs the mount to center each star and then syncs
            # it; the driver rejects both while parked (see BOOT_PARK_CHECK's
            # "No — sync now").
            if not self._unpark_for_alignment("MENU"):
                return
            # No ALIGN_CHOOSE step: Smart (plate-solve) alignment isn't
            # implemented yet, so "Manual (2 stars)" was the only real
            # choice on that screen -- go straight to it instead of making
            # every alignment navigate past a single-option menu.
            s.align_points = 0
            s.boot_sync = False
            self._set("ALIGN_STAR_PICK")
        elif item == "menu.park_toggle":
            if self._truth(self.runtime.get("parked", "false")):
                if self._unpark(): self._set("IDLE")
                else: self._unpark_failed("MENU")
            else: self._set("PARK_CONFIRM")
        elif item == "menu.wifi_access":
            self._mint_or_reuse_access_code()
            self._set("WIFI_ACCESS")
        elif item == "menu.location": self._set("LOCATION")
        elif item == "menu.backlight": self._set("BACKLIGHT")
        elif item == "menu.language":
            current = self.settings.get("language", DEFAULT_LANGUAGE)
            codes = [code for _, code in LANGUAGES]
            self._set("LANGUAGE", codes.index(current) if current in codes else 0)
        elif item == "menu.theme":
            current = self.settings.get("ui_theme", DEFAULT_THEME)
            keys = [theme.key for theme in THEMES]
            self._set("THEME", keys.index(current) if current in keys else 0)
        elif item == "menu.sudo_password": s.digits = []; s.digit_value = 0; self._set("SUDO_SET")
        elif item == "menu.system": self._set("SYSTEM_CONFIRM")
        elif item == "menu.about": self._set("ABOUT")
        elif item == "menu.connection": self._set("CONNECTION")

    def _open_catalog(self) -> None:
        s = self.state
        if s.index == 0: s.text = ""; s.t9_key = None; s.bksp_at = 0.0; self._set("TYPE")
        elif s.index == 1: self._set("CUSTOM_CATALOGS")
        else:
            s.catalog_id = None; s.catalog_title = self.CATALOG[s.index]
            s.list_items = [self._with_live_alt(o) for o in BUILTIN_CATALOGS[s.catalog_title]]; self._set("LIST")

    def _leave_list(self) -> None:
        """Back from a catalog's items to the row that opened it."""
        s = self.state
        if not s.catalog_id:
            self._set("CATALOG_MENU", self.CATALOG.index(s.catalog_title) if s.catalog_title in self.CATALOG else 0)
            return
        ids = [row["id"] for row in self.catalogs.list_catalogs()]
        self._set("CUSTOM_CATALOGS", ids.index(s.catalog_id) if s.catalog_id in ids else 0)

    def _local_objects(self) -> list[SearchResult]:
        objects = [self._with_live_alt(item) for values in BUILTIN_CATALOGS.values() for item in values]
        for catalog in self.catalogs.list_catalogs():
            objects.extend(
                self._with_live_alt(SearchResult(i["name"], i["ra"], i["dec"], i["type"], i["source"]))
                for i in self.catalogs.list_items(catalog["id"])
            )
        return objects

    def _with_live_alt(self, obj: SearchResult) -> SearchResult:
        """Fill in `obj.alt` from its RA/Dec plus the configured observer
        location and the current time, when it doesn't already have one.
        Custom catalog items (`shared/db.py`'s `CatalogItem`, via the Web
        UI), `BUILTIN_CATALOGS` entries and online SmartSearch/Sesame
        results never carry an `alt`. Returns
        `obj` unchanged if it already has an `alt`, or if its RA/Dec can't
        be parsed, or the device has no location configured yet."""
        if obj.alt is not None:
            return obj
        ra_deg = astro.ra_to_degrees(obj.ra)
        dec_deg = astro.dec_to_degrees(obj.dec)
        site = self._observer_location()
        if ra_deg is None or dec_deg is None or site is None:
            return obj
        latitude, longitude = site
        now = self.clock()
        # Catalog RA/Dec are J2000; GOTO precesses to the date, so the altitude must too.
        ra_deg, dec_deg = astro.precess_j2000_to_date(ra_deg, dec_deg, now)
        alt = astro.altitude_degrees(ra_deg, dec_deg, latitude, longitude, now)
        return replace(obj, alt=alt)

    def _rise_estimate(self, obj: SearchResult) -> Optional[float]:
        """Hours until `obj` rises above the horizon at the configured
        site, for the WARN screen's "below horizon" message -- None if
        that can't be computed (missing location/unparseable RA/Dec) or
        the object is circumpolar/never visible there, same caveats as
        `shared.astro.hours_until_rise()`. Coordinates are precessed to the
        date, like `_with_live_alt()`'s altitude and GOTO."""
        ra_deg = astro.ra_to_degrees(obj.ra)
        dec_deg = astro.dec_to_degrees(obj.dec)
        site = self._observer_location()
        if ra_deg is None or dec_deg is None or site is None:
            return None
        latitude, longitude = site
        now = self.clock()
        ra_deg, dec_deg = astro.precess_j2000_to_date(ra_deg, dec_deg, now)
        return astro.hours_until_rise(ra_deg, dec_deg, latitude, longitude, now)

    def _type(self, key: str) -> None:
        s = self.state
        if key == FN2: self._set("CATALOG_MENU"); return
        if key == ENC_PUSH and s.text.strip():
            s.results, s.online_available = self.search.search(s.text, self._local_objects()); self._set("RESULTS"); return
        if key == BKSP:
            now = self.clock()
            # Same quick-repeat idiom as "0"'s digit/space cycle below:
            # a second BKSP within the window clears the whole typed
            # string instead of one more character, so starting over
            # doesn't mean holding BKSP down one character at a time.
            if s.text and now - s.bksp_at <= 0.65:
                s.text = ""
            else:
                s.text = s.text[:-1]
            s.bksp_at = now
            s.t9_key = None
            self.render(coalesce=True)
            return
        if key not in T9: return
        now = self._event_at if self._event_at is not None else self.clock(); letters = T9[key]
        if s.t9_key == key and now - s.t9_at <= 0.65 and s.text:
            s.t9_pos = (s.t9_pos + 1) % len(letters); s.text = s.text[:-1] + letters[s.t9_pos]
        else:
            s.t9_key = key; s.t9_pos = 0; s.text += letters[0]
        s.t9_at = now
        # Typing a character ends any BKSP clear-repeat window -- the
        # whole-clear gesture is for consecutive BKSP presses only, not
        # "one more BKSP sometime after I typed something".
        s.bksp_at = 0.0
        self.render(coalesce=True)

    def _confirm_slew(self, obj: SearchResult, return_screen: str) -> None:
        obj = self._with_live_alt(obj)
        self.state.selected = obj; self.state.return_screen = return_screen
        if not self._truth(self.runtime.get("aligned", "false")) or (obj.alt is not None and obj.alt < 0): self._set("WARN")
        else: self._begin_slew()

    def _begin_slew(self) -> None:
        obj = self.state.selected
        if obj is None or not obj.ra or not obj.dec:
            self.state.error_message = "Missing RA / Dec"
            logger.warning("Cannot slew without both RA and Dec coordinates")
            self._set("ERROR")
            return
        # Out-of-range values would otherwise be wrapped or clamped into a different target.
        coordinate_error = astro.ra_error(obj.ra) or astro.dec_error(obj.dec)
        if coordinate_error:
            self.state.error_message = "Invalid RA / Dec"
            logger.warning("Cannot slew to %s: %s", obj.name, coordinate_error)
            self._set("ERROR")
            return
        # The driver silently rejects a goto while parked.
        if self._truth(self.runtime.get("parked", "false")) and not self._unpark():
            self.state.return_screen = self.state.return_screen or "IDLE"
            self._devtools_message(["Could not unpark mount", "check INDI connection"])
            return
        try:
            self.indi.goto(obj.ra, obj.dec)
        except (NotImplementedError, ConnectionError, OSError, subprocess.SubprocessError) as exc:
            logger.error("INDI-002 goto failed: %s", exc)
            self.state.return_screen = self.state.return_screen or "IDLE"
            self._devtools_message(["Goto failed", "Check Diagnostics"])
            return
        # The mount has accepted a new target -- whatever JapyScope event
        # was open for the previous one ends here, the instant it stopped
        # being pointed there, not whenever this new slew happens to finish.
        self._close_japyscope_event()
        # runtime["tracking"] is only ever refreshed by _refresh_status()'s
        # periodic get_status() poll (no synchronous reset the way
        # _unpark() clears "parked" immediately) -- if the mount was
        # already tracking a previous target, that stale "true" would
        # otherwise still be sitting there on the very next tick() (run()
        # calls it right after handle()), letting _poll_slew() promote
        # straight to TRACK before any post-goto sample confirms the NEW
        # slew has actually arrived. Clearing it here forces _poll_slew()
        # to wait for a fresh sample.
        self.runtime.set("tracking", "false")
        self.state.transition_at = self._mono() + SLEW_CONFIRM_TIMEOUT_SECONDS
        self.state.slew_start_separation_deg = self._separation_to_target(obj)
        self._set("SLEW")

    def _separation_to_target(self, obj: SearchResult) -> Optional[float]:
        """Great-circle separation (degrees) between the mount's
        last-known position (runtime["ra"]/["dec"], refreshed every 2s by
        _refresh_status()) and `obj`'s target, precessed to the same
        epoch-of-date frame as the live position. Used only for the SLEW
        screen's rough progress display -- None (shown as no progress
        line at all) on any missing/unparseable coordinate, same
        best-effort spirit as the rest of this screen's feedback."""
        ra_deg = astro.ra_to_degrees(self.runtime.get("ra", "") or "")
        dec_deg = astro.dec_to_degrees(self.runtime.get("dec", "") or "")
        target_ra = astro.ra_to_degrees(obj.ra)
        target_dec = astro.dec_to_degrees(obj.dec)
        if None in (ra_deg, dec_deg, target_ra, target_dec):
            return None
        target_ra, target_dec = astro.precess_j2000_to_date(target_ra, target_dec, self.clock())
        return astro.angular_separation_degrees(ra_deg, dec_deg, target_ra, target_dec)

    def _slew_progress_line(self) -> str:
        s = self.state
        if s.selected is None:
            return ""
        remaining = self._separation_to_target(s.selected)
        if remaining is None:
            return ""
        if s.slew_start_separation_deg and s.slew_start_separation_deg > 0.05:
            pct = max(0, min(100, round(100 * (1 - remaining / s.slew_start_separation_deg))))
            return f"{remaining:.1f}° left ({pct}%)"
        return f"{remaining:.1f}° left"

    def _digits(self, key: str) -> None:
        """Dev Tools code / sudo password entry. Keypad digits 0-9 are typed
        literally (so "9" is a digit here, not Back -- leave Dev Tools with
        code 0000); BKSP deletes the last one. The encoder (rotate to pick a
        digit, push to lock it in) stays as a fallback for builds without a
        keypad."""
        s = self.state
        if key == FN2:
            if s.screen == "SUDO_SET":
                self._set_menu("menu.sudo_password")
            else:
                s.digits = []; s.digit_value = 0
                self.render(coalesce=True)
            return
        if key == BKSP:
            if s.digits: s.digits.pop()
            s.digit_value = 0
            self.render(coalesce=True)
            return
        if key in DIGITS: self._enter_digit(int(key)); return
        if key == ENC_UP: s.digit_value = (s.digit_value + 1) % 10; self.render(coalesce=True); return
        if key == ENC_DOWN: s.digit_value = (s.digit_value - 1) % 10; self.render(coalesce=True); return
        if key == ENC_PUSH: self._enter_digit(s.digit_value)

    def _enter_digit(self, value: int) -> None:
        s = self.state
        s.digits.append(value); s.digit_value = 0
        if len(s.digits) < 4:
            self.render(coalesce=True)
            return
        code = "".join(map(str, s.digits))
        s.digits = []
        if s.screen == "SUDO_SET":
            self.settings.set_password("sudo_password", code)
            self.settings.set("sudo_password_is_default", "0")
            self.runtime.delete("sudo_password_first_boot")
            self._set_menu("menu.sudo_password")
        else:
            self._devtools_code(code)

    def _devtools_code(self, code: str) -> None:
        """Dispatch a 4-digit Dev Tools code — see docs/CODES.md for the
        full table, which must stay in sync with this method."""
        if code == "0000":
            self._set(self.state.return_screen)
        elif code == "0022":
            current = self.settings.get("update_repo", self.REPOS[0])
            self._set("DEV_REPO_SELECT", self.REPOS.index(current) if current in self.REPOS else 0)
        elif code == "0033":
            channels = [c for c, _ in self.UPDATE_CHANNELS]
            current = self.settings.get("update_channel", "stable")
            self._set("DEV_CHANNEL_SELECT", channels.index(current) if current in channels else 0)
        elif code == "0044":
            self._devtools_ssh()
        elif code == "1001":
            self._devtools_message(["More INDI drivers", "(camera, focuser, etc.)", "Coming soon"])
        elif code == "1111":
            self._devtools_restart_indi()
        elif code == "1234":
            self._devtools_system_info()
        elif code == "5000":
            self._set("WIFI_SETUP")
        elif code == "5001":
            self._open_wifi_switch_select()
        elif code == "5555":
            self._set("DRIVER_SELECT")
        elif code == "9600":
            ifaces = [k for k, _ in self.MOUNT_INTERFACES]
            current = self.settings.get("mount_interface", ifaces[0])
            self._set("IFACE_SELECT", ifaces.index(current) if current in ifaces else 0)
        elif code == "9601":
            self._start_bluetooth_scan()
        elif code == "9955":
            self.state.dev_scripts = self._list_custom_scripts()
            self._set("DEV_SCRIPT_SELECT")
        elif code == "9956":
            self.state.dev_scripts = self._list_official_scripts()
            self._set("DEV_OFFICIAL_SCRIPT_SELECT")
        elif code == "9999":
            self._devtools_message(["Why did the astronomer", "break up with the Moon?", "Because it needed space."])
        elif code == "4200":
            self._devtools_message(["42.", "Now point it at something", "interesting."])
        elif code == "1957":
            self._devtools_message(["1957 — Sputnik beeped.", "This one just tracks quietly."])
        elif code == "0905":
            self._devtools_message(["Protocol 09:", "the code stays free.", "— JapySoft"])
        else:
            self._devtools_message(["Invalid code.", "Full list: docs/CODES.md", "or the Web UI"])

    def _devtools_restart_indi(self) -> None:
        if self.indi_manager is None:
            self._devtools_message(["INDI restart unavailable", "(no managed indiserver", "in this mode)"])
            return
        try:
            self.indi_manager.restart()
            self._devtools_message(["INDI server restarted"])
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: INDI restart failed: %s", exc)
            self._devtools_message(["INDI restart failed", str(exc)[:32]])

    def _devtools_system_info(self) -> None:
        connected = self._truth(self.runtime.get("indi_connected", "false"))
        self._devtools_message([
            "System Info",
            f"{self._local_ip()} · {socket.gethostname()}.local",
            f"Uptime {self._uptime()} · INDI {'up' if connected else 'down'}",
            f"Web UI: http://{self._local_ip()}:8080/",
        ])

    @staticmethod
    def _subprocess_failure_detail(exc: Exception) -> str:
        """The real reason a sudo'd Dev Tools subprocess failed, for the
        one-line status screen — `str(CalledProcessError)` is just a repr
        of the command and its exit code ("Command '[...]' returned
        non-zero exit status 1."), which told the owner nothing they
        didn't already know and used to be all that got shown (truncated
        to 32 chars, e.g. "Command '['sudo', '/usr/local/s"). Prefer the
        failed command's own stderr/stdout — e.g. bluetoothctl's "No
        default controller available" — when there is any."""
        if isinstance(exc, subprocess.CalledProcessError):
            for stream in (exc.stderr, exc.stdout):
                if stream:
                    lines = [line.strip() for line in stream.strip().splitlines() if line.strip()]
                    if lines:
                        return lines[-1][:42]
            return f"exit status {exc.returncode}"
        return str(exc)[:42]

    @staticmethod
    def _time_sync_status() -> tuple[bool, str]:
        """Ask systemd whether the clock has actually been synchronized
        against NTP, and via what — the Menu's Time Sync screen used to
        claim "Time synchronized using system NTP" unconditionally, with
        no real check behind it."""
        try:
            result = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized", "-p", "NTP", "--value"],
                capture_output=True, text=True, timeout=5, check=True,
            )
            lines = result.stdout.splitlines()
            synced = lines[0].strip() == "yes" if lines else False
            ntp_enabled = lines[1].strip() == "yes" if len(lines) > 1 else False
        except (OSError, subprocess.SubprocessError, IndexError):
            return False, "NTP status unknown"
        if synced:
            return True, "via systemd-timesyncd (NTP)"
        if ntp_enabled:
            return False, "NTP enabled, not synced yet"
        return False, "NTP is disabled"

    @staticmethod
    def _uptime() -> str:
        try:
            with open("/proc/uptime", encoding="ascii") as source:
                seconds = float(source.readline().split()[0])
        except (OSError, ValueError, IndexError):
            return "unknown"
        minutes, _ = divmod(int(seconds), 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h{minutes:02d}m"

    def _devtools_message(self, lines: list[str]) -> None:
        self.state.dev_message = list(lines)
        self._set("DEV_MESSAGE")

    def _devtools_ssh(self) -> None:
        try:
            subprocess.run(["sudo", "/bin/systemctl", "enable", "--now", "ssh"], check=True, timeout=10)
            status = "SSH enabled"
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Dev Tools: could not enable ssh: %s", exc)
            status = "Could not enable SSH"
        self._devtools_message([status, f"{self._local_ip()} · {socket.gethostname()}.local", "user: japyscope"])

    def _open_wifi_switch_select(self) -> None:
        # Primary's SSID is only ever known here if it was set up via /setup
        # — a device whose Wi-Fi was configured some other way (Raspberry Pi
        # Imager, raspi-config, by hand) never recorded one, even though
        # that network is what's actually working. "(unknown)" rather than
        # "(not configured)" for that case — switching to it below doesn't
        # need this label to be right, it's display-only.
        primary = self.settings.get("wifi_ssid", "") or "(unknown)"
        secondary = self.settings.get("wifi_ssid_secondary", "") or "(not configured)"
        self.state.wifi_switch_labels = [f"Primary: {primary}", f"Secondary: {secondary}"]
        active = self.settings.get("wifi_active_slot", "primary")
        index = self.WIFI_SWITCH_SLOTS.index(active) if active in self.WIFI_SWITCH_SLOTS else 0
        self._set("WIFI_SWITCH_SELECT", index)

    def _devtools_wifi_switch(self, slot: str) -> None:
        # Only secondary needs a guard: it's the one slot JapyScope actually
        # creates, so nothing-saved-yet is a real "can't do this". Primary
        # is deliberately never gated on knowing its SSID — switching to it
        # means "stop overriding with secondary", which install/
        # wifi-switch.sh can always do regardless of whether this device's
        # Wi-Fi was ever set up through /setup (see its own comment).
        if slot == "secondary" and not self.settings.get("wifi_ssid_secondary", ""):
            self._devtools_message(["Secondary not set up", "Configure it in the Web UI", "System page first"])
            return
        try:
            subprocess.run(["sudo", "/usr/local/sbin/japyscope-wifi-switch", slot], check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Wi-Fi switch to %s failed: %s", slot, exc)
            self._devtools_message([f"Switch to {slot} failed", str(exc)[:32]])
            return
        self.settings.set("wifi_active_slot", slot)
        self._devtools_message([f"Switched to {slot}", "Rejoin that network", "to keep using the Web UI"])

    def _start_bluetooth_scan(self) -> None:
        """Dev Tools codes 9600 (first-time Bluetooth pick) and 9601
        (re-pair). Blocks the UI for the scan's duration — same tradeoff
        as the other synchronous sudo'd Dev Tools actions, but longer
        (~8s) since it's a real radio scan; the message painted first is
        the only feedback until it's done."""
        self.state.dev_message = ["Scanning Bluetooth...", "(about 8 seconds)"]
        self._set("DEV_MESSAGE")
        try:
            result = subprocess.run(
                ["sudo", "/usr/local/sbin/japyscope-bluetooth-mount", "scan", "8"],
                capture_output=True, text=True, check=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Bluetooth scan failed: %s", exc)
            self._devtools_message(["Bluetooth scan failed", self._subprocess_failure_detail(exc)])
            return
        devices: list[tuple[str, str]] = []
        for line in result.stdout.splitlines():
            mac, _, name = line.partition("|")
            if mac:
                devices.append((mac, name or mac))
        self.state.bt_scan_results = devices
        if not devices:
            self._devtools_message(["No Bluetooth devices found", "Check the mount is on", "and in range, then retry"])
            return
        self._set("BT_SCAN_SELECT")

    def _devtools_bluetooth_pair(self, mac: str, name: str) -> None:
        try:
            subprocess.run(
                ["sudo", "/usr/local/sbin/japyscope-bluetooth-mount", "pair", mac],
                capture_output=True, text=True, check=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.error("Dev Tools: Bluetooth pairing with %s failed: %s", mac, exc)
            self._devtools_message([
                "Pairing failed", name[:21], self._subprocess_failure_detail(exc), "pair once over SSH",
            ])
            return
        self.settings.set("bluetooth_mount_paired", "1")
        self.settings.set("mount_interface", "bluetooth")
        self._devtools_message([f"Paired: {name[:21]}", "Bluetooth is now the", "active mount interface"])

    def _indi_setprop_steps(self, indi_host: str, indi_port: str, steps: list[str]) -> Optional[Exception]:
        """Runs each `indi_setprop` step in order, returning the first
        failure (or `None` on full success). Retries briefly, but only
        on exit code 2 -- per indi_setprop's own source
        (tools/setINDIproperty.c), that's specifically what
        openINDIServer() raises on a plain connect() failure to
        indiserver itself (the local control channel, not the mount),
        which is exactly the transient case a just-restarted indiserver
        can hit. Anything else (a malformed/unknown property) won't fix
        itself on retry."""
        for step in steps:
            exc: Optional[Exception] = None
            for attempt in range(3):
                try:
                    subprocess.run(
                        ["indi_setprop", "-h", indi_host, "-p", indi_port, step],
                        capture_output=True, text=True, check=True, timeout=10,
                    )
                    exc = None
                    break
                except (OSError, subprocess.SubprocessError) as retry_exc:
                    exc = retry_exc
                    retryable = isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 2
                    if attempt < 2 and retryable:
                        time.sleep(1)
                    else:
                        break
            if exc is not None:
                return exc
        return None

    def _indi_getprop(self, indi_host: str, indi_port: str, spec: str) -> Optional[str]:
        try:
            result = subprocess.run(
                ["indi_getprop", "-1", "-h", indi_host, "-p", indi_port, spec],
                capture_output=True, text=True, check=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Dev Tools: indi_getprop %s failed: %s", spec, exc)
            return None
        return result.stdout.strip()

    def _reconnect_mount_interface(self) -> None:
        """Replays whichever mount interface was last selected via Dev
        Tools 9600 (`settings["mount_interface"]`) -- the connection
        setting `indi_skywatcherAltAzMount` actually uses lives on the
        driver process, not in this app's own SQLite state, so a freshly
        started indiserver has no memory of a previous boot's choice.
        Confirmed on hardware: without this, `mount_interface` already
        says "wifi" and `mount_wifi_host` is already saved, but every
        status poll fails after a reboot until the owner reopens Dev
        Tools and picks WiFi again manually.

        Logs and gives up quietly on failure -- the owner can still fix
        it via Dev Tools -- rather than blocking the whole boot on a
        mount that may simply be off or out of range right now."""
        interface = self.settings.get("mount_interface", "rj12")
        if interface not in ("wifi", "synscan_app"):
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            logger.error("Boot: mount_interface is %s but no mount_wifi_host is saved; skipping reconnect", interface)
            return
        port = self.INDI_MOUNT_WIFI_PORT if interface == "wifi" else self.settings.get("mount_app_port", "")
        if not port:
            logger.error("Boot: mount_interface is synscan_app but no mount_app_port is saved; skipping reconnect")
            return
        steps = [
            f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
            f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
            f"{device}.DEVICE_ADDRESS.PORT={port}",
            f"{device}.CONNECTION.CONNECT=On",
        ]
        exc = self._indi_setprop_steps(indi_host, indi_port, steps)
        if exc is not None:
            logger.error("Boot: mount %s reconnect to %s:%s failed: %s", interface, host, port, exc)

    def _sync_indi_location_and_time(self) -> None:
        """
        Best-effort, same as _reconnect_mount_interface(): logs and
        continues on failure rather than blocking boot on it."""
        self._sent_site = None
        self._send_site_to_driver()
        # Time doesn't depend on the site; the driver needs it either way.
        try:
            self.indi.set_time()
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 setting time failed: %s", exc)

    def _observer_location(self) -> Optional[tuple[float, float]]:
        """(latitude, longitude) when a real site is configured. The untouched
        0/0 default counts as unset, so the UI neither shows altitudes nor
        warns "below horizon" for a site the owner never entered."""
        location = self._valid_location()
        return None if location == (0.0, 0.0) else location

    def _driver_site(self) -> Optional[tuple[float, float, float]]:
        """(latitude, longitude, elevation) to send to the driver, or None.

        The driver's alignment database keeps the first site it is given
        for the driver's lifetime, so the unset 0/0 default must not be sent."""
        location = self._observer_location()
        if location is None:
            return None
        try:
            elevation = float(self.settings.get("elevation_m", "0"))
        except (TypeError, ValueError):
            elevation = 0.0
        if not math.isfinite(elevation):
            elevation = 0.0
        return location[0], location[1], elevation

    def _send_site_to_driver(self) -> None:
        site = self._driver_site()
        if site is None:
            # The site location itself stays out of the journal (it is personal data).
            logger.error("INDI-002 not sending location: stored latitude/longitude are unset or invalid")
            return
        try:
            self.indi.set_location(*site)
        except (NotImplementedError, ConnectionError) as exc:
            logger.error("INDI-002 setting location failed: %s", exc)
            return
        self._sent_site = site

    def _poll_site_change(self) -> None:
        """Settings saved in the Web UI reach the driver without a restart."""
        if self.indi_manager is None:
            return
        site = self._driver_site()
        if site is not None and site != self._sent_site:
            logger.info("Site location changed in Settings -- sending it to the mount driver")
            self._send_site_to_driver()

    def _valid_location(self) -> Optional[tuple[float, float]]:
        """Stored (latitude, longitude), or None unless both are finite and in range."""
        try:
            latitude = float(self.settings.get("latitude", "0.0"))
            longitude = float(self.settings.get("longitude", "0.0"))
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(latitude) and math.isfinite(longitude)):
            return None
        if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
            return None
        return latitude, longitude

    def _menu_reconnect(self) -> None:
        """Menu -> Connection -> Reconnect: the same WiFi/app reconnect
        `_reconnect_mount_interface()` already replays silently at boot,
        but triggerable on demand and with real feedback on the panel --
        for when the mount was off/out of range at boot and is now back,
        without waiting for the next reboot or hunting for the Dev Tools
        9600 code. Reuses `_connect_mount_wifi()`/`_connect_mount_app()`
        directly: same indi_setprop sequence, same success/failure
        message, same `mount_interface` persistence on success."""
        interface = self.settings.get("mount_interface", "rj12")
        if interface == "wifi":
            self._connect_mount_wifi()
        elif interface == "synscan_app":
            self._connect_mount_app()
        else:
            label = dict(self.MOUNT_INTERFACES).get(interface, interface)
            self._devtools_message([
                f"{label} has no", "automatic reconnect yet", "see docs/WIRING.md",
            ])

    def _connect_mount_wifi(self) -> None:
        """Dev Tools code 9600's "WiFi" choice. Points the already-running
        indi_skywatcherAltAzMount driver (firmware/indi/manager.py) at the
        mount's SynScan WiFi module over the network instead of a serial
        port, using indi_setprop directly (bundled with indi-bin, same
        subprocess style firmware/indi/client.py's IndiClient itself now
        uses for get_status/sync/goto/park/jog) — this is about which
        transport the driver talks to the mount over, unrelated to that."""
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            self._devtools_message([
                "No mount WiFi IP set", "Set it in Web UI ->", "System first, then retry",
            ])
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        steps = [
            f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
            f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
            f"{device}.DEVICE_ADDRESS.PORT={self.INDI_MOUNT_WIFI_PORT}",
            f"{device}.CONNECTION.CONNECT=On",
        ]
        exc = self._indi_setprop_steps(indi_host, indi_port, steps)
        if exc is not None:
            logger.error("Dev Tools: mount WiFi connect failed: %s", exc)
            self._devtools_message(["Mount WiFi connect failed", self._subprocess_failure_detail(exc)])
            return
        self.settings.set("mount_interface", "wifi")
        self._devtools_message(["Connecting via WiFi", host, "now the active mount interface"])

    def _connect_mount_app(self) -> None:
        """Dev Tools code 9600's "SynScan/Stellarium app" choice.

        Unlike _connect_mount_wifi() (one fixed port, 11880, for the
        mount's own SynScan WiFi module), this is for the handful of
        other ports planetarium/mobile apps are known to use when they
        expect to be the ones listening, or connecting to a
        differently-configured relay: SynScan Pro app (11881), "SynScan"
        (11882), and Stellarium's own telescope-server protocol (10001).
        None of these three are independently confirmed against this
        project's actual hardware yet (unlike every other property in
        this file — see firmware/indi/client.py's module docstring) —
        this tries each in turn and keeps the first the driver can
        actually read EQUATORIAL_EOD_COORD back from, rather than assume
        indi_setprop's success (which only means indiserver accepted the
        request, not that the driver reached anything at that address —
        see _indi_setprop_steps' docstring). A real packet capture from
        Stellarium/SynScan Pro would let this be narrowed to the one
        port that's actually right instead of a guess-and-check list."""
        host = self.settings.get("mount_wifi_host", "")
        if not host:
            self._devtools_message([
                "No mount WiFi IP set", "Set it in Web UI ->", "System first, then retry",
            ])
            return
        indi_host = str(getattr(self.indi, "host", "localhost"))
        indi_port = str(getattr(self.indi, "port", 7624))
        device = self.INDI_MOUNT_DEVICE
        last_exc: Optional[Exception] = None
        for port, label in self.INDI_MOUNT_APP_PORTS:
            steps = [
                f"{device}.CONNECTION_MODE.CONNECTION_TCP=On",
                f"{device}.DEVICE_ADDRESS.ADDRESS={host}",
                f"{device}.DEVICE_ADDRESS.PORT={port}",
                f"{device}.CONNECTION.CONNECT=On",
            ]
            exc = self._indi_setprop_steps(indi_host, indi_port, steps)
            if exc is not None:
                last_exc = exc
                logger.error("Dev Tools: mount app connect via %s (%s) failed to set up: %s", label, port, exc)
                continue
            # CONNECT=On only means indiserver accepted the request --
            # the driver's own TCP connect to the mount happens async.
            # Give it a moment, then check whether it actually came up.
            connected = False
            for _ in range(5):
                time.sleep(1)
                if self._indi_getprop(indi_host, indi_port, f"{device}.CONNECTION.CONNECT") == "On":
                    connected = True
                    break
            if connected:
                self.settings.set("mount_interface", "synscan_app")
                self.settings.set("mount_app_port", str(port))
                self._devtools_message([f"Connected: {label}", f"{host}:{port}", "now the active mount interface"])
                return
            logger.error("Dev Tools: mount app connect via %s (%s) did not come up", label, port)
            # Best-effort: back out before trying the next port instead
            # of leaving the driver mid-connect-attempt to this one.
            self._indi_setprop_steps(indi_host, indi_port, [f"{device}.CONNECTION.DISCONNECT=On"])
        detail = self._subprocess_failure_detail(last_exc) if last_exc is not None else "no port responded"
        self._devtools_message(["Mount app connect failed", detail, "tried app/SynScan/Stellarium ports"])

    @staticmethod
    def _local_ip() -> str:
        # UDP "connect" never sends a packet — just asks the routing table
        # which local address would be used, which is all we need here.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        except OSError:
            return "unknown"
        finally:
            sock.close()

    def _list_custom_scripts(self) -> list[str]:
        return scripts.list_custom_scripts()

    def _run_custom_script(self, name: str) -> None:
        path = scripts.custom_scripts_dir() / name
        try:
            subprocess.Popen(["/bin/sh", str(path)], cwd=str(path.parent))
            self._devtools_message([f"Running {name}", "", "(started in background)"])
        except OSError as exc:
            logger.error("Dev Tools: failed to run script %s: %s", name, exc)
            self._devtools_message([f"Failed to run {name}", str(exc)[:32]])

    def _list_official_scripts(self) -> list[str]:
        """Dev Tools code 9956 — see shared.scripts.list_official_scripts
        for what these are and how they're verified."""
        try:
            return scripts.list_official_scripts()
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Dev Tools: could not list official scripts: %s", exc)
            return []

    def _run_official_script(self, name: str) -> None:
        # Fire-and-forget, same as _run_custom_script — the privileged
        # helper does its own download+checksum-verify+execute inline
        # before this returns, which can take a while (network fetch
        # plus whatever the script itself does), so this doesn't block
        # the UI waiting for it.
        try:
            subprocess.Popen(["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", name])
            self._devtools_message(["Verifying & running", name, "(started in background)"])
        except OSError as exc:
            logger.error("Dev Tools: failed to run official script %s: %s", name, exc)
            self._devtools_message([f"Failed to run {name}", str(exc)[:32]])
