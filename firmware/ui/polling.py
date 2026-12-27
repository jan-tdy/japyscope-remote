"""Polling of the INDI driver and cross-process state, run from the tick loop."""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Optional

from .state import (
    DRIVER_REPLAY_RETRY_SECONDS, INDI_STATUS_FAILURES_BEFORE_DISCONNECTED,
    MOUNT_RECONNECT_RETRY_SECONDS, PARK_CONFIRM_TIMEOUT_SECONDS, SLEW_CONFIRM_TIMEOUT_SECONDS,
    UPDATE_RUNNING_MAX_AGE_SECONDS, WAKE_ACCESS_CODE_MAX_AGE_SECONDS,
)

logger = logging.getLogger(__name__)


class PollingMixin:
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
                s.update_dismissed = False
                if status == "failed":
                    # Keep the keys: the Web UI reports update_error too.
                    s.return_screen = "IDLE"
                    detail = (self.runtime.get("update_error", "") or "see Diagnostics")[:24]
                    self._devtools_message(["Update failed", detail, "see Diagnostics"])
                    return
                for key in ("update_status", "update_phase", "update_tag", "update_error"):
                    self.runtime.delete(key)
                self._set("IDLE")

    def _poll_wake_access_code(self) -> None:
        """Mirrors `_poll_update_status()`'s own caution: `wake_access_code`
        (webui/sysinfo.py, written when someone hits the login page without a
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
        """Settings -> Debug logging (webui/routes/settings.py's `debug_logging` setting)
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
