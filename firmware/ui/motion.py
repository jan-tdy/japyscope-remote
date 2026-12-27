"""Jog, park, slew and alignment actions."""
from __future__ import annotations

import logging
import math
import subprocess
from dataclasses import replace
from typing import Optional

from shared import astro

from .search import SearchResult
from .state import JOG_AXES, JOG_DIRECTIONS, JogAxisState, SLEW_CONFIRM_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)


class MotionMixin:
    def _refresh_mount_busy(self) -> None:
        """Persisted via StateRepo so install/update.py, a separate
        process, can avoid running apt while the mount is moving. True
        while any jog axis is held, a goto is in flight (SLEW, before
        tracking is confirmed) or a park is (PARKING); not during
        steady tracking."""
        s = self.state
        busy = bool(s.jog_ns.direction or s.jog_we.direction or s.screen in ("SLEW", "PARKING"))
        self.runtime.set("mount_busy", "true" if busy else "false")

    def _jog_axis_state(self, axis: str) -> JogAxisState:
        return self.state.jog_ns if axis == "ns" else self.state.jog_we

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
        # Every held axis gets its stop even if the first one's bookkeeping
        # raises (e.g. a locked or read-only DB in _refresh_mount_busy): a
        # diagonal jog must never be left half-stopped.
        stopped = True
        for axis in ("ns", "we"):
            try:
                stopped = self._stop_jog_axis(axis, reason) and stopped
            except Exception as exc:
                logger.error("INDI-004 jog stop bookkeeping failed on %s (%s): %s", axis, reason, exc)
                stopped = False
        return stopped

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
            # The jogs that follow center alignment stars, not the target the
            # open JapyScope event was recorded for: end that observation now
            # instead of letting it run on (and be journaled) against the
            # wrong object.
            self._close_japyscope_event()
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

    def _confirm_slew(self, obj: SearchResult, return_screen: str) -> None:
        obj = self._with_live_alt(replace(obj, alt=None))  # list items carry the altitude from when the list opened
        self.state.selected = obj; self.state.return_screen = return_screen
        self.state.return_index = self.state.index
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
