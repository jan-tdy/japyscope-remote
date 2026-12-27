"""Display-independent controller state machine."""
from __future__ import annotations

import logging
import os
import random
import re
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from firmware.hal.backlight.base import BacklightHAL
from firmware.hal.backlight.simulator import SimulatorBacklight
from firmware.hal.display.base import DisplayHAL
from firmware.hal.input.base import InputHAL, released_key, tapped_key
from firmware.hal.input.keys import BKSP, DIGITS, ENC_DOWN, ENC_PUSH, ENC_UP, FN2
from shared import astro
from shared.db import AccessCodeRepo, CatalogRepo, SettingsRepo, StateRepo, TelescopeEventOutboxRepo
from shared.version import current_version

from .i18n import DEFAULT_LANGUAGE, LANGUAGES
from .i18n import t as translate
from .menu import MENU_KEYS, MENU_ORDER_SETTING, menu_order
from .search import SearchResult, SmartSearch
from .layouts import CUSTOM_LAYOUTS_SETTING, DEFAULT_LAYOUT, LAYOUT_SETTING, LITERAL_DIGIT_SCREENS, all_layouts, get_layout
from .themes import CUSTOM_THEMES_SETTING, DEFAULT_THEME, all_themes, get_theme
from .state import (
    BUILTIN_CATALOGS, DEBUG_LOGGING_POLL_SECONDS, DIAGNOSTICS_POLL_SECONDS,
    JOG_HOLD_TIMEOUT_SECONDS, PARK_CONFIRM_TIMEOUT_SECONDS, SPEEDS, SPEED_RATE_LABELS, STARS, T9,
    UIState, _ActiveJapyScopeEvent,
)
from .devtools import DevToolsMixin
from .japyscope_events import JapyScopeEventMixin
from .motion import MotionMixin
from .mount_link import MountLinkMixin
from .polling import PollingMixin

logger = logging.getLogger(__name__)


class ControllerUI(PollingMixin, JapyScopeEventMixin, MotionMixin, MountLinkMixin, DevToolsMixin):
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
        simulated: bool = False,
    ):
        # --simulate (and the browser simulator): Dev Tools actions that would run sudo or
        # start host processes only show a notice, since the panel has no login.
        self.simulated = simulated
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
        self._site_retry_at = 0.0  # monotonic time before which a rejected set_location isn't retried
        # Settings -> Debug logging raises this to DEBUG and restores it to
        # whatever level the process actually started at (JAPYSCOPE_LOG_LEVEL,
        # not necessarily INFO) when turned back off -- see _poll_debug_logging().
        self._base_log_level = logging.getLogger().level

    def start(self) -> None:
        # A previous process may have died while "moving"; this one starts idle.
        self.runtime.set("mount_busy", "false")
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
            # Nothing moves under this process any more; don't leave the
            # flag install/update.py waits on stuck at "true" (e.g. after an
            # aborted SLEW/PARKING, where the screen is never left again).
            try:
                self.runtime.set("mount_busy", "false")
            except Exception as exc:
                logger.error("could not clear mount_busy at teardown: %s", exc)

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
        # INDI polls are blocking subprocess calls (seconds on a Pi Zero); while a jog key
        # is held the key release would queue behind them and the mount keep slewing.
        jogging = bool(s.jog_ns.direction or s.jog_we.direction)
        if not jogging and self._poll_due(s.last_status_at, mono, 2):
            self._refresh_status()
            # From when the read finished, so slow (timing-out) reads can't run back-to-back.
            s.last_status_at = self._mono()
            if s.screen == "SLEW":
                # SLEW's progress line reads this same runtime -- without a
                # redraw here it stayed frozen at its on-entry value for the
                # whole slew, only updating once something else (a keypress,
                # the eventual TRACK transition) forced a render anyway.
                self.render(coalesce=True)
        if not jogging and self._poll_due(s.last_diagnostics_at, mono, DIAGNOSTICS_POLL_SECONDS):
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
        if not jogging:
            self._poll_indi_restart()
            self._poll_mount_connection()
        self._poll_japyscope_event_timeout()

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

    def _layouts(self):
        return all_layouts(self.settings.get(CUSTOM_LAYOUTS_SETTING, ""))

    def _theme(self):
        return get_theme(self.settings.get("ui_theme", DEFAULT_THEME), self.settings.get(CUSTOM_THEMES_SETTING, ""))

    def _themes(self):
        return all_themes(self.settings.get(CUSTOM_THEMES_SETTING, ""))

    def _layout_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """(pressed -> logical, logical -> pressed) for the active button
        layout; both empty on the default layout and on screens that read
        digits literally."""
        if self.state.screen in LITERAL_DIGIT_SCREENS:
            return {}, {}
        layout = get_layout(
            self.settings.get(LAYOUT_SETTING, DEFAULT_LAYOUT), self.settings.get(CUSTOM_LAYOUTS_SETTING, "")
        )
        return layout.mapping(), layout.inverse()

    _KEY_HINT = re.compile(r"(?<![0-9A-Za-z.])([0-9])(?==[A-Za-z])")

    def _localize_key_hints(self, lines: list[str]) -> list[str]:
        """Rewrite "9=back"-style hints to the keys the active layout puts those functions on."""
        _, inverse = self._layout_maps()
        if not inverse:
            return lines

        def swap(match: re.Match) -> str:
            return inverse.get(match.group(1), match.group(1))

        def localize(line: str) -> str:
            if "2/8/4/6/stick=" in line:
                jog = "/".join(inverse.get(k, k) for k in "2846")
                line = line.replace("2/8/4/6/stick=", jog + "/stick=")
            return self._KEY_HINT.sub(swap, line)

        return [localize(line) for line in lines]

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
            lines = self._visible(self._t("theme.title"), [theme.label for theme in self._themes()])
        elif screen == "LAYOUT":
            lines = self._visible(self._t("layout.title"), [layout.label for layout in self._layouts()])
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
        visible_lines = self._localize_key_hints(lines[: self.display.visible_rows])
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
        layout_map, _ = self._layout_maps()
        if up_key is not None:
            up_key = layout_map.get(up_key, up_key)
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
        key = layout_map.get(key, key)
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
            elif key == "9": self._set(s.return_screen, s.return_index if s.return_screen in ("LIST", "RESULTS") else 0)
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
            themes = self._themes()
            if self._move(key, len(themes)): return
            if key == "9": self._set_menu("menu.theme")
            elif key == ENC_PUSH:
                self.settings.set("ui_theme", themes[s.index].key)
                self._set_menu("menu.theme")
            return
        if s.screen == "LAYOUT":
            layouts = self._layouts()
            if self._move(key, len(layouts)): return
            if key == "9": self._set_menu("menu.layout")
            elif key == ENC_PUSH:
                self.settings.set(LAYOUT_SETTING, layouts[s.index].key)
                self._set_menu("menu.layout")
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
        if not s.access_code or self.clock() >= s.access_expires or not self.codes.is_valid(s.access_code):
            self._issue_access_code()  # the web login consumes a code, so the shown one may be dead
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
            keys = [theme.key for theme in self._themes()]
            self._set("THEME", keys.index(current) if current in keys else 0)
        elif item == "menu.layout":
            current = self.settings.get(LAYOUT_SETTING, DEFAULT_LAYOUT)
            keys = [layout.key for layout in self._layouts()]
            self._set("LAYOUT", keys.index(current) if current in keys else 0)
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
