import logging
import os
import sqlite3
import subprocess
import tempfile
import time
from dataclasses import replace

import pytest
import requests

from firmware.hal.backlight.base import BacklightHAL
from firmware.hal.display.base import DisplayHAL
from firmware.hal.input.base import InputHAL, key_up
from firmware.hal.input.keys import BKSP, ENC_DOWN, ENC_PUSH, ENC_UP, FN2, JOY_LEFT, JOY_RIGHT
from firmware.indi.client import MountDiagnostics, MountStatus
from firmware.ui import ControllerUI, SearchResult, SmartSearch
from firmware.ui import controller as controller_module
from firmware.ui import state as state_module
from firmware.ui.state import INDI_STATUS_FAILURES_BEFORE_DISCONNECTED, MOUNT_RECONNECT_RETRY_SECONDS
from firmware.ui.menu import MENU_KEYS, MENU_ORDER_SETTING, menu_order
from shared import astro
from shared.db import AccessCodeRepo, CatalogRepo, SettingsRepo, StateRepo, connect, init_db


class Display(DisplayHAL):
    def __init__(self):
        super().__init__(); self.lines = []; self.invert_row = None; self.partial = None; self.scroll = None
    def draw_lines(self, lines, invert_row=None, partial=False, scroll=None):
        self.lines = lines; self.invert_row = invert_row; self.partial = partial; self.scroll = scroll


class Backlight(BacklightHAL):
    def __init__(self):
        self.value = None
    def set(self, r, g, b): self.value = (r, g, b)


class Input(InputHAL):
    def poll(self, timeout=0.1): return None


class Indi:
    def __init__(self):
        self.synced = None; self.synced_alt_az = None; self.goto_target = None; self.parked = False
        self.park_position = None; self.location = None; self.time_set = False
        self.tracking = False; self.aborted = False; self.jogs = []; self.jog_stops = []
    def connect(self): pass
    def sync(self, ra, dec): self.synced = (ra, dec)
    def sync_alt_az(self, alt_deg, az_deg, latitude_deg, longitude_deg):
        self.synced_alt_az = (alt_deg, az_deg, latitude_deg, longitude_deg)
    def goto(self, ra, dec): self.goto_target = (ra, dec); self.tracking = True
    def set_park_position(self, alt_deg, az_deg): self.park_position = (alt_deg, az_deg)
    def set_park_current(self): self.park_position = "current"
    def set_location(self, latitude_deg, longitude_deg, elevation_m=0.0):
        self.location = (latitude_deg, longitude_deg, elevation_m)
    def set_time(self): self.time_set = True
    def park(self): self.parked = True
    def unpark(self): self.parked = False
    def abort(self): self.aborted = True; self.tracking = False
    def jog(self, direction, speed): self.jogs.append((direction, speed))
    def stop_jog(self, direction): self.jog_stops.append(direction)
    def get_status(self):
        return MountStatus(
            connected=True, ra="", dec="", alt=0.0, az=0.0,
            tracking=self.tracking, aligned=False, parked=self.parked,
        )
    def get_diagnostics(self):
        return MountDiagnostics(
            latitude=48.0, longitude=17.0, elevation=0.0,
            time_utc="2023-11-14T22:13:20", time_offset="0",
        )


def make_ui():
    fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
    conn = connect(path); init_db(conn)
    ui = ControllerUI(Display(), Input(), Indi(), conn, backlight=Backlight())
    return ui, conn, path


def enter_devtools_code(ui, code):
    ui.state.screen = "IDLE"; ui.state.index = 2  # Home -> Dev Tools
    ui.handle(ENC_PUSH)
    assert ui.state.screen == "DEVTOOLS"
    for digit in code:
        for _ in range(int(digit)):
            ui.handle(ENC_UP)
        ui.handle(ENC_PUSH)


def test_boot_parked_syncs_mount_to_configured_zenith_park_position():
    # Confirmed on hardware as a real gap: confirming "Yes -- parked" at
    # boot used to just set the local `parked` flag -- the driver's own
    # idea of where it's pointed (EQUATORIAL_EOD_COORD) was left exactly
    # as it was before the reboot, not synced to the actual park
    # position, so a goto right after unparking would be computed from a
    # wrong starting point.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "48.0")
        SettingsRepo(conn).set("longitude", "17.0")
        # park_mode defaults to "zenith" (shared/db.py) -- straight up,
        # azimuth doesn't matter.
        ui.start()
        ui.handle(ENC_PUSH)  # "Yes -- parked" (index 0)
        assert ui.indi.synced_alt_az == (90.0, 0.0, 48.0, 17.0)
        assert StateRepo(conn).get("parked") == "true"
        assert ui.state.screen == "PARKED"
    finally: conn.close(); os.unlink(path)


def test_boot_parked_unparks_before_syncing_then_reparks_at_synced_position():
    # Confirmed on hardware: after a restart the driver already reports
    # itself parked at its own default position (not the configured
    # one), and INDI::Telescope rejects sync/goto coordinate writes
    # while parked -- so syncing without unparking first was silently
    # a no-op, and the driver kept reporting its own default position
    # instead of the configured park position.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "48.0")
        SettingsRepo(conn).set("longitude", "17.0")
        SettingsRepo(conn).set("park_mode", "home")
        calls = []
        real_unpark, real_sync, real_set_current, real_park = (
            ui.indi.unpark, ui.indi.sync_alt_az, ui.indi.set_park_current, ui.indi.park,
        )
        ui.indi.unpark = lambda: (calls.append("unpark"), real_unpark())
        ui.indi.sync_alt_az = lambda *a: (calls.append("sync"), real_sync(*a))
        ui.indi.set_park_current = lambda: (calls.append("set_park_current"), real_set_current())
        ui.indi.park = lambda: (calls.append("park"), real_park())
        ui.start()
        ui.handle(ENC_PUSH)  # "Yes -- parked"
        # The mount is physically at park: its current encoders become the park
        # position, so the re-park cannot slew it to a position computed from
        # an encoder zero that may not match (e.g. no saved park data).
        assert calls == ["unpark", "sync", "set_park_current", "park"]
        assert ui.indi.synced_alt_az == (0.0, 0.0, 48.0, 17.0)
        assert ui.indi.park_position == "current"
        assert ui.indi.parked is True
        assert ui.state.screen == "PARKED"
    finally: conn.close(); os.unlink(path)


def test_boot_parked_sync_uses_custom_park_alt_az():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "48.0")
        SettingsRepo(conn).set("longitude", "17.0")
        SettingsRepo(conn).set("park_mode", "custom")
        SettingsRepo(conn).set("park_alt", "30")
        SettingsRepo(conn).set("park_az", "200")
        ui.start()
        ui.handle(ENC_PUSH)
        assert ui.indi.synced_alt_az == (30.0, 200.0, 48.0, 17.0)
        assert ui.state.screen == "PARKED"
    finally: conn.close(); os.unlink(path)


def test_boot_parked_sync_failure_does_not_mark_parked(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("driver unreachable")
        ui.indi.sync_alt_az = fail
        ui.start()
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert StateRepo(conn).get("parked") is None
        ui.handle(ENC_PUSH)  # dismiss -> back to BOOT_PARK_CHECK, can retry
        assert ui.state.screen == "BOOT_PARK_CHECK"
    finally: conn.close(); os.unlink(path)


def test_boot_parked_sync_refuses_an_invalid_stored_location(caplog):
    # A bad site location would teach the driver a wrong sky position; the
    # location itself must not reach the journal either.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "nan")
        SettingsRepo(conn).set("longitude", "-5.46493")
        synced = []
        ui.indi.sync_alt_az = lambda *args: synced.append(args)
        ui.start()
        ui.handle(ENC_PUSH)
        assert synced == []
        assert ui.state.screen == "DEV_MESSAGE"
        assert "Location invalid" in ui.state.dev_message
        assert StateRepo(conn).get("parked") is None
        assert "-5.46493" not in caplog.text
    finally: conn.close(); os.unlink(path)


def test_boot_not_parked_walks_a_real_star_sync_before_idle():
    ui, conn, path = make_ui()
    try:
        ui.start(); assert ui.state.screen == "BOOT_PARK_CHECK"
        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # "No — sync now"
        assert ui.state.screen == "ALIGN_STAR_PICK" and ui.state.boot_sync is True
        star = state_module.STARS[0]
        ui.handle(ENC_PUSH)  # pick the first star
        assert ui.state.screen == "ALIGN_JOG" and ui.state.align_star is star
        ui.handle(ENC_PUSH)  # confirm it's centered
        assert ui.state.screen == "IDLE"
        assert ui.indi.synced == (star.ra, star.dec)
        assert StateRepo(conn).get("parked") == "false"
        assert StateRepo(conn).get("aligned") == "true"
        assert ui.state.boot_sync is False
    finally: conn.close(); os.unlink(path)


def test_boot_sync_failure_does_not_continue():
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("not connected")
        ui.indi.sync = fail
        ui.start(); ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # "No — sync now"
        ui.handle(ENC_PUSH)  # pick a star
        ui.handle(ENC_PUSH)  # confirm it's centered -> sync fails
        assert ui.state.screen == "BOOT_SYNC_FAILED"
        # The flow unparks the driver up front (UnPark causes no motion), so
        # `parked` is now honestly false -- but nothing synced, so `aligned`
        # must stay unset: the position is still not trusted.
        assert StateRepo(conn).get("parked") == "false"
        assert StateRepo(conn).get("aligned") is None
    finally: conn.close(); os.unlink(path)


def test_boot_sync_failure_retry_returns_to_star_pick():
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("not connected")
        ui.indi.sync = fail
        ui.start(); ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)
        ui.handle(ENC_PUSH); ui.handle(ENC_PUSH)
        assert ui.state.screen == "BOOT_SYNC_FAILED"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "ALIGN_STAR_PICK" and ui.state.boot_sync is True
        ui.handle("9")
        assert ui.state.screen == "BOOT_PARK_CHECK" and ui.state.boot_sync is False
    finally: conn.close(); os.unlink(path)


def test_boot_sync_now_unparks_before_the_star_flow():
    # The driver comes back up parked after every restart, and rejects both
    # TELESCOPE_MOTION_* (the jog used to center the star) and coordinate
    # writes while parked -- so from park this flow moved nothing and synced
    # nothing while the app carried on as if it had. Unpark first; UnPark
    # itself causes no motion.
    ui, conn, path = make_ui()
    try:
        calls = []
        real_unpark, real_jog = ui.indi.unpark, ui.indi.jog
        ui.indi.unpark = lambda: (calls.append("unpark"), real_unpark())
        ui.indi.jog = lambda *a: (calls.append("jog"), real_jog(*a))
        ui.indi.parked = True
        ui.start()
        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # "No — sync now"
        assert ui.state.screen == "ALIGN_STAR_PICK"
        assert ui.indi.parked is False
        assert StateRepo(conn).get("parked") == "false"
        ui.handle(ENC_PUSH)  # pick a star
        assert ui.state.screen == "ALIGN_JOG"
        ui.handle("2")       # jog north to center it
        assert calls == ["unpark", "jog"]  # the jog reaches an unparked driver
    finally: conn.close(); os.unlink(path)


def test_boot_sync_now_stops_when_the_driver_cannot_be_unparked():
    ui, conn, path = make_ui()
    try:
        def fail(): raise ConnectionError("driver unreachable")
        ui.indi.unpark = fail
        ui.start()
        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # "No — sync now"
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.boot_sync is False
        assert StateRepo(conn).get("parked") is None
        ui.handle(ENC_PUSH)  # dismiss -> back to the boot question, can retry
        assert ui.state.screen == "BOOT_PARK_CHECK"
    finally: conn.close(); os.unlink(path)


def test_boot_park_check_home_shortcut_key_skips_the_question():
    # "9" jumps straight to Home without answering either way -- same
    # contract as PARKED's own Home option: nothing at all sent to the
    # mount, so the driver's own parked state (it comes back up parked
    # after every restart) is left for the owner to resolve later via
    # Menu -> Park/Unpark or by answering the question on the next boot.
    ui, conn, path = make_ui()
    try:
        calls = []
        for name in ("unpark", "park", "sync_alt_az", "set_park_position"):
            setattr(ui.indi, name, lambda *a, _n=name, **kw: calls.append(_n))
        ui.start()
        ui.handle("9")
        assert ui.state.screen == "IDLE"
        assert calls == []
        assert StateRepo(conn).get("parked") is None
    finally: conn.close(); os.unlink(path)


def test_boot_park_check_home_menu_item_skips_the_question():
    ui, conn, path = make_ui()
    try:
        calls = []
        for name in ("unpark", "park", "sync_alt_az", "set_park_position"):
            setattr(ui.indi, name, lambda *a, _n=name, **kw: calls.append(_n))
        ui.start()
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)  # "Yes" -> "No" -> "Home"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        assert calls == []
        assert StateRepo(conn).get("parked") is None
    finally: conn.close(); os.unlink(path)


def test_menu_alignment_unparks_before_offering_stars():
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")
        ui._set("MENU", 1)  # Alignment's slot in ControllerUI.MENU
        ui.handle(ENC_PUSH)
        # No ALIGN_CHOOSE step: Smart alignment isn't implemented, so
        # Manual (2 stars) -- straight to star-picking -- was the only
        # real choice there.
        assert ui.state.screen == "ALIGN_STAR_PICK"
        assert ui.indi.parked is False
        assert StateRepo(conn).get("parked") == "false"
    finally: conn.close(); os.unlink(path)


def test_menu_alignment_reports_a_failed_unpark():
    ui, conn, path = make_ui()
    try:
        def fail(): raise ConnectionError("driver unreachable")
        ui.indi.unpark = fail
        StateRepo(conn).set("parked", "true")
        ui._set("MENU", 1)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.return_screen == "MENU"
        ui.handle("9")  # dismiss -> back where the owner started
        assert ui.state.screen == "MENU"
    finally: conn.close(); os.unlink(path)


def test_menu_nags_about_default_sudo_password_until_changed():
    # Regression test for jan-tdy/japyscope-remote#35: a fresh install
    # must not silently keep the old well-known "1234" default — the Menu
    # entry itself flags it on every visit instead.
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 8)  # Sudo Password's slot in ControllerUI.MENU
        assert any("(default!)" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_setting_sudo_password_clears_default_reminder():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 8  # Menu -> Sudo Password
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "SUDO_SET"
        for digit in "5678":
            for _ in range(int(digit)):
                ui.handle(ENC_UP)
            ui.handle(ENC_PUSH)
        assert ui.state.screen == "MENU"
        settings = SettingsRepo(conn)
        assert settings.get("sudo_password_is_default") == "0"
        assert settings.verify_password("sudo_password", "5678") is True
        assert StateRepo(conn).get("sudo_password_first_boot") is None
        ui._set("MENU", 8)
        assert not any("(default!)" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_language_selection_persists_and_translates():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 6; ui.handle(ENC_PUSH)
        assert ui.state.screen == "LANGUAGE" and ui.state.index == 0  # default "en"
        ui.handle(ENC_DOWN)  # -> Slovenčina
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "MENU" and ui.state.index == 6
        assert SettingsRepo(conn).get("language") == "sk"
        ui._set("IDLE")
        assert any("Katalóg" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_language_screen_preselects_current_choice():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("language", "sk")
        ui.state.screen = "MENU"; ui.state.index = 6; ui.handle(ENC_PUSH)
        assert ui.state.screen == "LANGUAGE" and ui.state.index == 1
        ui.handle("9")
        assert ui.state.screen == "MENU" and ui.state.index == 6
    finally: conn.close(); os.unlink(path)


def test_backlight_menu_calls_injected_backlight_hal():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 5; ui.handle(ENC_PUSH)
        assert ui.state.screen == "BACKLIGHT"
        assert ui.state.backlight == [1, 0, 0]  # default: R=Med, G=Off, B=Off
        ui.handle(ENC_PUSH)  # cycle channel 0 (R): Med -> High
        assert ui.backlight.value == tuple(ui.state.backlight) == (2, 0, 0)
    finally: conn.close(); os.unlink(path)


def test_backlight_menu_survives_unwired_real_backlight():
    from firmware.hal.backlight.real import RealBacklight
    ui, conn, path = make_ui()
    try:
        ui.backlight = RealBacklight()
        ui.state.screen = "BACKLIGHT"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "BACKLIGHT"
        assert ui.state.backlight == [2, 0, 0]
    finally: conn.close(); os.unlink(path)


def test_system_menu_still_reachable_after_language_entry_added():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 9; ui.handle(ENC_PUSH)
        assert ui.state.screen == "SYSTEM_CONFIRM"
        ui.handle("9")
        assert ui.state.screen == "MENU" and ui.state.index == 9
    finally: conn.close(); os.unlink(path)


def test_menu_order_setting_reorders_items_and_navigation_follows_keys():
    fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
    conn = connect(path); init_db(conn)
    SettingsRepo(conn).set(MENU_ORDER_SETTING, "menu.system,menu.language,bogus,menu.language")
    ui = ControllerUI(Display(), Input(), Indi(), conn, backlight=Backlight())
    try:
        assert ui.menu[:3] == ("menu.system", "menu.language", "menu.time_sync")
        assert sorted(ui.menu) == sorted(MENU_KEYS)
        ui._set("MENU", 0)
        assert "System" in ui.display.lines[1]
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "SYSTEM_CONFIRM"
        ui.handle("9")  # back lands on System's configured slot, not its default one
        assert ui.state.screen == "MENU" and ui.state.index == 0
        ui.state.index = 1; ui.handle(ENC_PUSH)
        assert ui.state.screen == "LANGUAGE"
        ui.handle("9")
        assert ui.state.screen == "MENU" and ui.state.index == 1
    finally: conn.close(); os.unlink(path)


def test_menu_order_ignores_unknown_keys_and_keeps_every_item():
    assert menu_order("") == MENU_KEYS
    assert menu_order(None) == MENU_KEYS
    order = menu_order(" menu.about , nope,menu.about")
    assert order[0] == "menu.about" and sorted(order) == sorted(MENU_KEYS)


def test_render_survives_a_display_error_and_reinitialises_it():
    # One BUSY timeout or SPI error must not end the controller process.
    ui, conn, path = make_ui()
    try:
        resets = []
        failures = [TimeoutError("BUSY stuck high")]
        real_draw = ui.display.draw_lines

        def flaky_draw(*args, **kwargs):
            if failures:
                raise failures.pop()
            real_draw(*args, **kwargs)

        ui.display.draw_lines = flaky_draw
        ui.display.reset_after_error = lambda: resets.append(True)
        ui._set("MENU", 0)  # must not raise
        assert resets == [True]
        ui._set("IDLE")
        assert ui.display.lines, "the next draw must go through again"
        assert resets == [True]
    finally: conn.close(); os.unlink(path)


def test_shutdown_actually_calls_power_control():
    # Confirmed on hardware as a real gap: confirming shutdown only
    # stopped the app loop and never powered anything off, even though
    # install.sh already grants passwordless sudo for exactly this.
    fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
    conn = connect(path); init_db(conn)
    calls = []
    ui = ControllerUI(
        Display(), Input(), Indi(), conn, backlight=Backlight(),
        power_control=lambda: calls.append(True),
    )
    try:
        ui.state.screen = "SYSTEM_CONFIRM"
        ui.handle(ENC_PUSH)
        assert calls == [True]
        assert ui.running is False
        assert ui.state.screen == "SHUTDOWN"
    finally: conn.close(); os.unlink(path)


def test_failed_power_off_keeps_the_ui_running():
    fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
    conn = connect(path); init_db(conn)

    def failing_power_off():
        raise subprocess.CalledProcessError(1, ["sudo", "systemctl", "poweroff"])

    ui = ControllerUI(Display(), Input(), Indi(), conn, backlight=Backlight(), power_control=failing_power_off)
    try:
        ui.state.screen = "SYSTEM_CONFIRM"
        ui.handle(ENC_PUSH)
        assert ui.running is True
        assert ui.state.screen == "DEV_MESSAGE"
        assert "Power off failed" in ui.state.dev_message
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_shutdown_without_power_control_still_stops_cleanly():
    # --simulate / tests: power_control defaults to None, so this must
    # not raise — just stop the loop as before.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "SYSTEM_CONFIRM"
        ui.handle(ENC_PUSH)
        assert ui.running is False
        assert ui.state.screen == "SHUTDOWN"
    finally: conn.close(); os.unlink(path)


def test_shutdown_from_parked_screen_also_calls_power_control():
    fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
    conn = connect(path); init_db(conn)
    calls = []
    ui = ControllerUI(
        Display(), Input(), Indi(), conn, backlight=Backlight(),
        power_control=lambda: calls.append(True),
    )
    try:
        ui.state.screen = "PARKED"; ui.state.index = 1  # "Power off"
        ui.handle(ENC_PUSH)
        assert calls == [True]
        assert ui.running is False
        assert ui.state.screen == "SHUTDOWN"
    finally: conn.close(); os.unlink(path)


def test_park_waits_for_driver_confirmation_before_showing_parked():
    # park() only issues the command -- a real driver parks
    # asynchronously, so PARKING must not claim success until
    # get_status().parked actually comes back true (polled via
    # _refresh_status(), not a blind fixed timer).
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARKING"
        assert ui.indi.parked is True  # command issued

        # Time passes, but no status poll has happened yet (<2s) --
        # still PARKING, not optimistically PARKED.
        now[0] += 1.0
        ui.tick()
        assert ui.state.screen == "PARKING"

        # A status poll (>=2s since last) picks up indi.parked == True
        # and only then transitions.
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "PARKED"
        assert StateRepo(conn).get("parked") == "true"
    finally: conn.close(); os.unlink(path)


def test_park_writes_configured_position_before_parking():
    # Confirmed as a real gap: park() alone slews to whatever position
    # the driver already has stored (its own default, or a stale one
    # from a previous session) -- the Settings page's Park Configuration
    # was saved but the driver was never actually told about it.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("park_mode", "custom")
        SettingsRepo(conn).set("park_alt", "30")
        SettingsRepo(conn).set("park_az", "200")
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.indi.park_position == (30.0, 200.0)
        assert ui.indi.parked is True
        assert ui.state.screen == "PARKING"
    finally: conn.close(); os.unlink(path)


def test_park_uses_zenith_default_position():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.indi.park_position == (90.0, 0.0)
    finally: conn.close(); os.unlink(path)


def test_park_does_not_proceed_if_setting_position_fails(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail(alt, az): raise ConnectionError("driver unreachable")
        ui.indi.set_park_position = fail
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.indi.parked is False  # park() was never called
        assert ui.state.screen == "DEV_MESSAGE"
        ui.handle(ENC_PUSH)  # dismiss -> back to PARK_CONFIRM, can retry
        assert ui.state.screen == "PARK_CONFIRM"
    finally: conn.close(); os.unlink(path)


def test_parking_keeps_waiting_through_a_multi_minute_park_slew(monkeypatch):
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        monkeypatch.setattr(ui.indi, "get_status", lambda: None)
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        now[0] += 340  # a 180 deg park slew at 128x sidereal
        ui.tick()
        assert ui.state.screen == "PARKING"
    finally: conn.close(); os.unlink(path)


def test_park_confirmation_timeout_does_not_silently_claim_parked(monkeypatch):
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        # get_status() never reports parked (e.g. a flaky real driver).
        monkeypatch.setattr(ui.indi, "get_status", lambda: None)
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARKING"

        now[0] += state_module.PARK_CONFIRM_TIMEOUT_SECONDS + 1
        ui.tick()
        assert ui.state.screen == "DEV_MESSAGE"
        assert "did not confirm" in " ".join(ui.state.dev_message).lower()
        assert StateRepo(conn).get("parked") != "true"
    finally: conn.close(); os.unlink(path)


def test_park_timeout_message_dismisses_to_idle_not_a_stale_return_screen():
    # return_screen can still hold "LIST"/"RESULTS" from an earlier
    # _confirm_slew() call that starting PARKING never touches -- the
    # timeout message must not dismiss back to a screen that lets the
    # owner immediately slew again with the park result still unknown.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.return_screen = "LIST"  # stale, from an earlier slew
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARKING"

        ui.indi.get_status = lambda: None  # never confirms parked
        now[0] += state_module.PARK_CONFIRM_TIMEOUT_SECONDS + 1
        ui.tick()
        assert ui.state.screen == "DEV_MESSAGE"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_slew_timeout_message_dismisses_to_idle_not_a_stale_return_screen():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.indi.get_status = lambda: None  # never confirms tracking
        ui._confirm_slew(SearchResult("Moon", ra="1h", dec="+1d"), "LIST")
        assert ui.state.screen == "SLEW"
        assert ui.state.return_screen == "LIST"

        now[0] += state_module.SLEW_CONFIRM_TIMEOUT_SECONDS + 1
        ui.tick()
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.indi.aborted is True
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_slew_does_not_promote_to_track_on_stale_tracking_flag():
    # runtime["tracking"] is only refreshed by _refresh_status()'s
    # throttled poll -- if the mount was already tracking a PREVIOUS
    # target, that stale "true" must not let _poll_slew() promote a
    # brand-new goto straight to TRACK before any post-goto sample
    # confirms the new slew actually arrived.
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        StateRepo(conn).set("tracking", "true")  # stale, from a prior target
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]  # as if just refreshed a moment ago
        ui._confirm_slew(SearchResult("Moon", ra="1h", dec="+1d"), "LIST")
        assert ui.state.screen == "SLEW"

        # Immediately ticking (as run() does right after handle()), well
        # within _refresh_status()'s own 2s throttle, must not promote to
        # TRACK off the stale DB value alone -- _begin_slew() must have
        # cleared it synchronously.
        now[0] += 1.0
        ui.tick()
        assert ui.state.screen == "SLEW"
        assert StateRepo(conn).get("tracking") == "false"
    finally: conn.close(); os.unlink(path)


def test_parked_screen_can_open_devtools_without_unparking():
    # Dev Tools used to only be reachable from IDLE, forcing the owner to
    # unpark (a real mount motion) just to open a settings menu.
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")
        ui.state.screen = "PARKED"; ui.state.index = 2  # "Dev Tools"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEVTOOLS"
        assert ui.indi.parked is True  # not unparked just by opening Dev Tools

        # A code's own cancel ("9") comes back to PARKED, not IDLE --
        # IDLE would wrongly suggest the mount had been unparked.
        for digit in "9999":  # the Easter-egg joke code -> DEV_MESSAGE
            for _ in range(int(digit)):
                ui.handle(ENC_UP)
            ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        ui.handle("9")
        assert ui.state.screen == "PARKED"
        assert ui.indi.parked is True
    finally: conn.close(); os.unlink(path)


def test_unpark_from_parked_screen_calls_indi_unpark():
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")
        ui.state.screen = "PARKED"; ui.state.index = 0  # "Unpark"
        ui.handle(ENC_PUSH)
        assert ui.indi.parked is False
        assert ui.state.screen == "IDLE"
        assert StateRepo(conn).get("parked") == "false"
    finally: conn.close(); os.unlink(path)


def test_unpark_failure_keeps_parked_screen(monkeypatch):
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")

        def fail():
            raise ConnectionError("driver unreachable")
        monkeypatch.setattr(ui.indi, "unpark", fail)
        ui.state.screen = "PARKED"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Could not unpark mount"
        assert StateRepo(conn).get("parked") == "true"
        ui.handle(ENC_PUSH)  # dismiss -> back to PARKED, did not leave on failure
        assert ui.state.screen == "PARKED"
    finally: conn.close(); os.unlink(path)


def test_unpark_failure_from_the_menu_toggle_is_reported(monkeypatch):
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("parked", "true")

        def fail():
            raise ConnectionError("driver unreachable")
        monkeypatch.setattr(ui.indi, "unpark", fail)
        ui.state.screen = "MENU"; ui.state.index = 2
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Could not unpark mount"
        assert StateRepo(conn).get("parked") == "true"
    finally: conn.close(); os.unlink(path)


def test_park_failure_is_reported_and_can_be_retried(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail():
            raise ConnectionError("driver unreachable")
        monkeypatch.setattr(ui.indi, "park", fail)
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Could not park mount"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARK_CONFIRM"
    finally: conn.close(); os.unlink(path)


def test_home_from_parked_screen_leaves_the_mount_parked():
    # Reaching the home screen from PARKED (to get Menu -> Wi-Fi / Web
    # access, say) must not cost a motion command: nothing is sent to the
    # mount, and this app's own `parked` flag stays true so unparking is
    # still an explicit choice.
    ui, conn, path = make_ui()
    try:
        sent = []
        ui.indi.parked = True
        ui.indi.unpark = lambda: sent.append("unpark")
        StateRepo(conn).set("parked", "true")
        ui._set("PARKED")
        assert any("Home" in line for line in ui.display.lines)
        for _ in range(3):  # Unpark -> Power off -> Dev Tools -> Home
            ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        assert sent == []
        assert ui.indi.parked is True
        assert StateRepo(conn).get("parked") == "true"
    finally: conn.close(); os.unlink(path)


def test_back_key_from_parked_screen_goes_home():
    # PARKED handled no keys at all besides the wheel, so the owner was
    # stuck there -- every other screen treats "9" as its way out.
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")
        ui._set("PARKED")
        ui.handle("9")
        assert ui.state.screen == "IDLE"
        assert ui.indi.parked is True
        assert StateRepo(conn).get("parked") == "true"
    finally: conn.close(); os.unlink(path)


def test_idle_screen_clock_uses_the_injectable_utc_clock_not_the_os_wall_clock():
    # Every other time-dependent computation here (live altitude, slew
    # target precession, boot park-sync) goes through self.clock(), a UTC
    # epoch, specifically so it's deterministic under test and never
    # depends on the host's configured timezone. The Home screen's clock
    # text used naive datetime.now() instead -- the host OS's local wall
    # time, not UTC and not overridable via self.clock(). Harmless by
    # itself as long as the Pi's system timezone is UTC, but inconsistent
    # with this project's "everything is UTC" design and untestable.
    ui, conn, path = make_ui()
    try:
        ui.clock = lambda: 1_700_000_000.0  # 2023-11-14T22:13:20Z
        ui._set("IDLE")
        assert any("22:13" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_idle_screen_clock_honors_the_configured_site_timezone():
    # Settings -> Timezone had no reader anywhere in the codebase: the
    # owner could set it, but the Home screen (the only clock display)
    # always showed UTC regardless, silently ignoring the setting.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("timezone", "Europe/Madrid")
        ui.clock = lambda: 1_700_000_000.0  # 2023-11-14T22:13:20Z == 23:13:20 CET
        ui._set("IDLE")
        assert any("23:13" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_idle_screen_clock_falls_back_to_utc_on_invalid_timezone():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("timezone", "not/a/real/zone")
        ui.clock = lambda: 1_700_000_000.0  # 2023-11-14T22:13:20Z
        ui._set("IDLE")  # must not raise
        assert any("22:13" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_idle_clock_is_redrawn_when_the_minute_changes():
    ui, conn, path = make_ui()
    try:
        now = [1_700_000_000.0]  # 22:13:20Z
        ui.clock = lambda: now[0]
        ui._set("IDLE")
        assert any("22:13" in line for line in ui.display.lines)
        assert not any(":20" in line for line in ui.display.lines)

        now[0] += 30  # same minute: nothing to redraw
        ui.tick()
        assert any("22:13" in line for line in ui.display.lines)

        now[0] += 95  # 22:15:25
        ui.tick()
        assert any("22:15" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_unpark_from_menu_toggle_calls_indi_unpark():
    ui, conn, path = make_ui()
    try:
        ui.indi.parked = True
        StateRepo(conn).set("parked", "true")
        ui.state.screen = "MENU"; ui.state.index = 2
        ui.handle(ENC_PUSH)
        assert ui.indi.parked is False
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_theme_selection_persists_and_defaults_to_arrow():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 7; ui.handle(ENC_PUSH)
        assert ui.state.screen == "THEME" and ui.state.index == 0  # default "arrow"
        ui.handle(ENC_DOWN)  # -> invert
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "MENU" and ui.state.index == 7
        assert SettingsRepo(conn).get("ui_theme") == "invert"
    finally: conn.close(); os.unlink(path)


def test_theme_screen_preselects_current_choice():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("ui_theme", "brackets")
        ui.state.screen = "MENU"; ui.state.index = 7; ui.handle(ENC_PUSH)
        assert ui.state.screen == "THEME" and ui.state.index == 2
        ui.handle("9")
        assert ui.state.screen == "MENU" and ui.state.index == 7
    finally: conn.close(); os.unlink(path)


def test_arrow_theme_marks_selected_row_with_prefix_not_invert():
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        assert ui.display.invert_row is None
        assert ui.display.lines[1].startswith("> ")
    finally: conn.close(); os.unlink(path)


def test_invert_theme_flags_selected_row_without_text_marker():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("ui_theme", "invert")
        ui._set("MENU", 2)
        # MENU has no footer, so _visible() shows visible_rows - 1 item rows
        # at a time; picking an index past that window exercises the part
        # that scrolls to keep the selected item (index 2) as the first
        # visible row, regardless of exactly how many rows that is.
        assert ui.display.invert_row == 1
        assert ui.display.lines[1] == ui._t("menu.park_toggle")
    finally: conn.close(); os.unlink(path)


def test_brackets_theme_wraps_selected_row_without_invert():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("ui_theme", "brackets")
        ui._set("MENU", 0)
        assert ui.display.invert_row is None
        assert ui.display.lines[1] == f"[{ui._t('menu.time_sync')}]"
    finally: conn.close(); os.unlink(path)


def test_smartsearch_nine_types_and_fn2_cancels():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TYPE"; ui.handle("9")
        assert ui.state.text == "w"
        ui.handle("9"); assert ui.state.text == "x"
        ui.handle(FN2); assert ui.state.screen == "CATALOG_MENU"
    finally: conn.close(); os.unlink(path)


def test_smartsearch_typing_is_a_partial_refresh():
    # Typing changes a value (the search text) while staying on the same
    # TYPE screen — same category as scrolling, so it should coalesce to a
    # fast partial refresh rather than a full one on every keypress.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TYPE"; ui.handle("9")
        assert ui.display.partial is True
    finally: conn.close(); os.unlink(path)


def test_wifi_access_countdown_tick_is_a_partial_refresh():
    # The per-second countdown changes a value (remaining time) while
    # staying on the same WIFI_ACCESS screen — should coalesce to a
    # partial refresh, not force a full one every second.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.access_code = "123456"
        ui.state.access_expires = now[0] + 600
        ui._set("WIFI_ACCESS")
        assert ui.display.partial is False  # the screen transition itself is full

        now[0] += 1.0
        ui.tick()
        assert ui.display.partial is True
    finally: conn.close(); os.unlink(path)


def test_menu_wifi_access_reopening_with_valid_code_keeps_it():
    # Issue #37: opening Menu -> Wi-Fi / Web Access just to glance at the
    # remaining time must not throw away a still-valid, already-in-use code.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "MENU"; ui.state.index = 3
        ui.handle(ENC_PUSH)
        first_code = ui.state.access_code
        assert ui.state.screen == "WIFI_ACCESS"

        now[0] += 60
        ui.state.screen = "MENU"; ui.state.index = 3
        ui.handle(ENC_PUSH)
        assert ui.state.access_code == first_code
        assert AccessCodeRepo(conn).is_valid(first_code)
    finally: conn.close(); os.unlink(path)


def test_wifi_access_push_mints_a_new_code_and_invalidates_the_old_one():
    # The explicit regenerate action on the WIFI_ACCESS screen itself (as
    # opposed to just reopening the menu entry) must mint a fresh code and
    # stop the old one from being used to log in.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "MENU"; ui.state.index = 3
        ui.handle(ENC_PUSH)
        old_code = ui.state.access_code
        assert ui.state.screen == "WIFI_ACCESS"

        ui.handle(ENC_PUSH)
        new_code = ui.state.access_code
        assert ui.state.screen == "WIFI_ACCESS"
        assert new_code != old_code

        codes = AccessCodeRepo(conn)
        assert codes.is_valid(new_code)
        assert not codes.is_valid(old_code)
        assert not codes.consume(old_code)
    finally: conn.close(); os.unlink(path)


def test_custom_catalog_navigation_has_two_levels():
    ui, conn, path = make_ui()
    try:
        repo = CatalogRepo(conn); catalog_id = repo.create_catalog("Variables")
        repo.add_item(catalog_id, "V445 Her", "18:24:11", "+12:09")
        ui.state.screen = "CATALOG_MENU"; ui.state.index = 1; ui.handle(ENC_PUSH)
        assert ui.state.screen == "CUSTOM_CATALOGS"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST" and ui.state.list_items[0].name == "V445 Her"
    finally: conn.close(); os.unlink(path)


def test_custom_catalogs_screen_survives_catalogs_deleted_while_open():
    ui, conn, path = make_ui()
    try:
        repo = CatalogRepo(conn)
        ids = [repo.create_catalog(name) for name in ("A", "B", "C")]
        repo.add_item(ids[0], "V445 Her", "18:24:11", "+12:09")
        ui.state.screen = "CUSTOM_CATALOGS"; ui.state.index = 2
        repo.delete_catalog(ids[2]); repo.delete_catalog(ids[1])
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST" and ui.state.list_items[0].name == "V445 Her"

        ui.state.screen = "CUSTOM_CATALOGS"; ui.state.index = 0
        repo.delete_catalog(ids[0])
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "CUSTOM_CATALOGS"
    finally: conn.close(); os.unlink(path)


def test_custom_catalog_items_get_a_real_altitude_not_a_placeholder():
    # Custom catalog items (added through the Web UI) used to always show
    # "Alt: --" -- nothing ever computed one for them, unlike the
    # hardcoded demo values on BUILTIN_CATALOGS entries. With a location
    # configured, opening the catalog should now compute a real altitude
    # from the item's own RA/Dec.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "48.15")
        SettingsRepo(conn).set("longitude", "17.11")
        ui.clock = lambda: 1_700_000_000.0
        repo = CatalogRepo(conn); catalog_id = repo.create_catalog("Variables")
        repo.add_item(catalog_id, "V445 Her", "18:24:11", "+12:09")
        ui.state.screen = "CATALOG_MENU"; ui.state.index = 1; ui.handle(ENC_PUSH)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST"
        item = ui.state.list_items[0]
        assert item.name == "V445 Her"
        assert item.alt is not None
        assert -90.0 <= item.alt <= 90.0
    finally: conn.close(); os.unlink(path)


def test_list_labels_show_whole_degree_altitudes():
    ui, conn, path = make_ui()
    try:
        ui.state.catalog_title = "Test"
        ui.state.list_items = [SearchResult("NGC 7000", alt=70.069), SearchResult("Below", alt=-0.4), SearchResult("Unknown")]
        ui._set("LIST")
        text = " ".join(ui.display.lines)
        assert "[Alt:70°]" in text and "[Alt:0°]" in text and "[Alt:—]" in text
        assert "70.069" not in text
    finally: conn.close(); os.unlink(path)


def test_builtin_catalog_items_get_a_live_altitude():
    # The built-in entries used to carry fixed demo altitudes, so the
    # below-horizon warning was wrong whatever the date and site.
    from firmware.ui.controller import BUILTIN_CATALOGS
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "38.18")
        SettingsRepo(conn).set("longitude", "-5.46")
        ui.clock = lambda: 1_700_000_000.0
        ui.state.screen = "CATALOG_MENU"; ui.state.index = ui.CATALOG.index("Messier"); ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST"
        m42 = next(item for item in ui.state.list_items if item.name.startswith("M42"))
        ra = astro.ra_to_degrees(m42.ra); dec = astro.dec_to_degrees(m42.dec)
        ra, dec = astro.precess_j2000_to_date(ra, dec, 1_700_000_000.0)
        assert m42.alt == pytest.approx(astro.altitude_degrees(ra, dec, 38.18, -5.46, 1_700_000_000.0))
        for items in BUILTIN_CATALOGS.values():
            for item in items:
                assert item.alt is None
                assert astro.ra_to_degrees(item.ra) is not None and astro.dec_to_degrees(item.dec) is not None, item.name
    finally: conn.close(); os.unlink(path)


def test_custom_catalog_item_with_unparseable_coords_keeps_alt_none():
    ui, conn, path = make_ui()
    try:
        repo = CatalogRepo(conn); catalog_id = repo.create_catalog("Scratch")
        repo.add_item(catalog_id, "No coords yet", "", "")
        ui.state.screen = "CATALOG_MENU"; ui.state.index = 1; ui.handle(ENC_PUSH)
        ui.handle(ENC_PUSH)
        assert ui.state.list_items[0].alt is None
    finally: conn.close(); os.unlink(path)


def test_scheduled_update_does_not_interrupt_active_screen():
    # japyscope-update.timer fires at a random hour, fully independent of
    # whatever's on screen -- it must never yank the owner out of TRACK
    # (or any other non-idle screen) just because a routine background
    # update check happened to start.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        StateRepo(conn).set("update_status", "running")
        StateRepo(conn).set("update_phase", "downloading")
        ui.tick()
        assert ui.state.screen == "TRACK"
    finally: conn.close(); os.unlink(path)


def test_update_in_progress_shows_on_idle_screen_and_tracks_phase():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "checking")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"
        assert ui.display.partial is False  # the screen transition itself is full

        state.set("update_phase", "downloading")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"
        assert ui.display.partial is True  # same screen, just the phase text changed
    finally: conn.close(); os.unlink(path)


def test_hiding_update_status_does_not_immediately_bring_it_back():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "downloading")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"

        ui.handle("9")
        assert ui.state.screen == "IDLE"
        ui.tick()  # update is still "running" -- must not pop right back up
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_dismissed_update_screen_comes_back_for_the_next_update_run():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "downloading")
        ui.tick()
        ui.handle("9")
        assert ui.state.screen == "IDLE" and ui.state.update_dismissed

        state.set("update_status", "idle")  # that run finished while the screen was hidden
        ui.tick()
        assert not ui.state.update_dismissed

        state.set("update_status", "running"); state.set("update_phase", "checking")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"
    finally: conn.close(); os.unlink(path)


def test_update_left_running_for_hours_does_not_take_over_the_screen():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "downloading")
        real_now = ui.clock()
        ui.clock = lambda: real_now + 4 * 3600  # the updater died long ago
        ui.tick()
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_update_screen_is_left_when_the_running_status_goes_stale():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "downloading")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"
        real_now = ui.clock()
        ui.clock = lambda: real_now + 4 * 3600
        ui.tick()
        assert ui.state.screen == "IDLE"
        assert state.get("update_status") is None
    finally: conn.close(); os.unlink(path)


def test_update_finished_without_restart_returns_to_idle_and_clears_state():
    # The "already up to date" path (and a failure before anything was
    # actually touched) never restarts japyscope-app.service, so this
    # same process has to notice it finished and back out on its own.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        state = StateRepo(conn)
        state.set("update_status", "running"); state.set("update_phase", "checking")
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"

        state.set("update_status", "idle"); state.set("update_phase", "up_to_date")
        ui.tick()
        assert ui.state.screen == "IDLE"
        assert state.get("update_status") is None
    finally: conn.close(); os.unlink(path)


def test_wake_access_code_shows_wifi_access_from_idle_and_consumes_flag():
    # webui/app.py writes this when someone hits the login page without a
    # session -- the device should wake and show the code without the
    # owner having to walk over and open the menu by hand.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "IDLE"
        StateRepo(conn).set("wake_access_code", str(now[0]))
        ui.tick()
        assert ui.state.screen == "WIFI_ACCESS"
        assert ui.state.access_code
        assert StateRepo(conn).get("wake_access_code") is None  # consumed, won't re-trigger
    finally: conn.close(); os.unlink(path)


def test_wake_access_code_reuses_a_still_valid_existing_code():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "IDLE"
        ui.state.access_code = "654321"
        ui.state.access_expires = now[0] + 500
        ui.codes.issue("654321", 500)
        StateRepo(conn).set("wake_access_code", str(now[0]))
        ui.tick()
        assert ui.state.screen == "WIFI_ACCESS"
        assert ui.state.access_code == "654321"  # not invalidated just because it was glanced at again
    finally: conn.close(); os.unlink(path)


def test_wake_access_code_does_not_interrupt_tracking():
    # Same caution as _poll_update_status(): never jump to a new screen
    # over whatever the owner is actually doing.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "TRACK"
        StateRepo(conn).set("wake_access_code", str(now[0]))
        ui.tick()
        assert ui.state.screen == "TRACK"
    finally: conn.close(); os.unlink(path)


def test_wake_access_code_fires_once_screen_returns_to_idle():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "TRACK"
        StateRepo(conn).set("wake_access_code", str(now[0]))
        ui.tick()
        assert ui.state.screen == "TRACK"

        now[0] += 5
        ui.state.screen = "IDLE"
        ui.tick()
        assert ui.state.screen == "WIFI_ACCESS"
    finally: conn.close(); os.unlink(path)


def test_stale_wake_access_code_never_fires_once_idle():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "TRACK"
        StateRepo(conn).set("wake_access_code", str(now[0]))

        now[0] += state_module.WAKE_ACCESS_CODE_MAX_AGE_SECONDS + 1
        ui.state.screen = "IDLE"
        ui.tick()
        assert ui.state.screen == "IDLE"
        assert StateRepo(conn).get("wake_access_code") is None
    finally: conn.close(); os.unlink(path)


def test_boot_shows_update_result_then_continues_to_park_check():
    ui, conn, path = make_ui()
    try:
        state = StateRepo(conn)
        state.set("update_status", "success"); state.set("update_tag", "v9.9.9")
        ui.start()
        assert ui.state.screen == "UPDATE_RESULT"
        assert "v9.9.9" in " ".join(ui.state.dev_message)
        assert state.get("update_status") is None  # shown once, then cleared

        ui.handle(ENC_PUSH)
        assert ui.state.screen == "BOOT_PARK_CHECK"
    finally: conn.close(); os.unlink(path)


def test_boot_shows_rolled_back_update_failure():
    ui, conn, path = make_ui()
    try:
        state = StateRepo(conn)
        state.set("update_status", "failed"); state.set("update_phase", "rolled_back")
        state.set("update_error", "OTA-003 update failed and was rolled back")
        ui.start()
        assert ui.state.screen == "UPDATE_RESULT"
        assert "Rolled back" in " ".join(ui.state.dev_message)
    finally: conn.close(); os.unlink(path)


def test_smartsearch_network_failure_returns_local_results():
    class Offline:
        def get(self, *args, **kwargs): raise requests.ConnectionError("offline")
    results, online = SmartSearch(session=Offline()).search("vega", [SearchResult("Vega")])
    assert [result.name for result in results] == ["Vega"]
    assert online is False


def test_smartsearch_rejects_xml_entities():
    class Response:
        text = '<!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Sesame><Resolver><oname>&xxe;</oname></Resolver></Sesame>'
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    results, online = SmartSearch(session=Session()).search("vega", [SearchResult("Vega")])
    assert [result.name for result in results] == ["Vega"]
    assert online is False


def test_smartsearch_resolves_a_catalog_designation_online():
    # Sesame resolves designations (M31, NGC 7000, ...) across Simbad/NED/
    # VizieR -- a real response for a query with no local match at all.
    class Response:
        text = (
            "<Sesame><Resolver><oname>NGC 7000</oname>"
            "<jradeg>313.0375</jradeg><jdedeg>44.3200</jdedeg></Resolver></Sesame>"
        )
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    results, online = SmartSearch(session=Session()).search("ngc 7000", [])
    assert online is True
    assert [result.name for result in results] == ["NGC 7000"]
    assert results[0].ra == "20h 52m 09s" and results[0].dec == "44.3200"
    assert results[0].source == "sesame"


def test_smartsearch_online_result_merges_with_a_matching_local_object():
    class Response:
        text = "<Sesame><Resolver><oname>Vega</oname><jradeg>279.23</jradeg><jdedeg>38.78</jdedeg></Resolver></Sesame>"
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    results, online = SmartSearch(session=Session()).search("vega", [SearchResult("Vega")])
    assert online is True
    # Already present locally -- the online hit must not be appended as a duplicate.
    assert [result.name for result in results] == ["Vega"]


def test_smartsearch_resolve_online_returns_none_without_ra_dec():
    class Response:
        text = "<Sesame><Resolver><oname>Nothing useful</oname></Resolver></Sesame>"
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    results, online = SmartSearch(session=Session()).search("??", [])
    assert online is True
    assert results == []


def test_smartsearch_resolve_online_returns_none_with_no_resolver_element():
    class Response:
        text = "<Sesame></Sesame>"
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    results, online = SmartSearch(session=Session()).search("??", [])
    assert online is True
    assert results == []


def test_slew_without_coordinates_shows_error():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        ui._confirm_slew(SearchResult("Moon"), "LIST")
        assert ui.state.screen == "ERROR"
        assert ui.state.transition_at == 0
        assert ui.indi.goto_target is None
    finally: conn.close(); os.unlink(path)


def test_slew_screen_shows_remaining_separation_and_percentage():
    # Close to J2000 so the target's J2000->date precession is
    # negligible and doesn't fuzz the expected separation.
    ui, conn, path = make_ui()
    try:
        ui.clock = lambda: 946684800.0  # 2000-01-01T00:00:00Z
        StateRepo(conn).set("ra", "0h00m00.0s")
        StateRepo(conn).set("dec", "+00d00m00.0s")
        ui.state.selected = SearchResult("Polaris", ra="0h00m00s", dec="+10d00m00s")

        ui._begin_slew()
        assert ui.state.screen == "SLEW"
        assert ui.state.slew_start_separation_deg == pytest.approx(10.0, abs=0.02)

        ui.render()
        assert any("10.0° left" in line and "(0%)" in line for line in ui.display.lines)

        # Mount has covered half the distance -- remaining and percentage both update.
        StateRepo(conn).set("dec", "+05d00m00.0s")
        ui.render()
        assert any("5.0° left" in line and "(50%)" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_slew_screen_shows_no_progress_line_without_a_known_current_position():
    # Default Indi fake / fresh boot: runtime["ra"]/["dec"] are empty until
    # the first status poll -- must not show a bogus "0.0 left" or crash.
    ui, conn, path = make_ui()
    try:
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d")
        ui._begin_slew()
        assert ui.state.screen == "SLEW"
        assert ui.state.slew_start_separation_deg is None
        ui.render()
        assert ui.display.lines[2] == ""
    finally: conn.close(); os.unlink(path)


def test_tick_redraws_the_slew_screen_as_the_mount_moves():
    # Codex review on PR #187: the SLEW progress line was only computed
    # on screen entry -- _refresh_status() (called from tick()) kept
    # runtime["ra"]/["dec"] fresh, but nothing redrew the screen with it,
    # so the display stayed frozen at the starting distance/percentage
    # for the whole slew.
    ui, conn, path = make_ui()
    try:
        now = [946684800.0]  # 2000-01-01T00:00:00Z
        ui.clock = lambda: now[0]
        position = {"ra": "0h00m00.0s", "dec": "+00d00m00.0s"}
        ui.indi.get_status = lambda: MountStatus(
            connected=True, ra=position["ra"], dec=position["dec"], alt=0.0, az=0.0,
            tracking=False, aligned=False, parked=False,
        )
        StateRepo(conn).set("ra", position["ra"])
        StateRepo(conn).set("dec", position["dec"])
        ui.state.last_status_at = now[0]
        ui.state.selected = SearchResult("Polaris", ra="0h00m00s", dec="+10d00m00s")

        ui._begin_slew()
        assert ui.state.screen == "SLEW"
        assert any("10.0° left" in line for line in ui.display.lines)

        # Mount has covered half the distance -- a tick() alone (no
        # explicit render() call) must pick this up once the status-poll
        # interval has elapsed.
        position["dec"] = "+05d00m00.0s"
        now[0] += 2.0
        ui.tick()
        assert any("5.0° left" in line for line in ui.display.lines)
    finally: conn.close(); os.unlink(path)


def _just_set_target(latitude: float, dec: float, when_epoch: float) -> SearchResult:
    """A SearchResult whose RA places it just past setting (below the
    horizon, heading further down) for `latitude`/`dec` at `when_epoch`
    -- same deterministic construction test_astro.py's own
    hours_until_rise tests use, so "below horizon right now" doesn't
    depend on whatever the wall-clock happens to be."""
    import math as _math
    from datetime import datetime as _datetime, timezone as _timezone
    when_utc = _datetime.fromtimestamp(when_epoch, tz=_timezone.utc)
    lst_deg = astro._gmst_degrees(when_utc)  # longitude 0 => LST == GMST
    h_rise = _math.degrees(_math.acos(
        max(-1.0, min(1.0, -_math.tan(_math.radians(latitude)) * _math.tan(_math.radians(dec))))
    ))
    ra_deg = (lst_deg - (h_rise + 0.5)) % 360.0
    alt = astro.altitude_degrees(ra_deg, dec, latitude, 0.0, when_epoch)
    return replace(SearchResult(f"RA {ra_deg:.4f} Dec {dec}", ra=f"{ra_deg}d", dec=f"{dec}d"), alt=alt)


def test_warn_screen_shows_altitude_and_rise_estimate_when_aligned():
    ui, conn, path = make_ui()
    try:
        when_epoch = 1_700_000_000.0
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("latitude", "35.0")
        SettingsRepo(conn).set("longitude", "0.0")
        ui.clock = lambda: when_epoch
        ui.state.selected = _just_set_target(35.0, 10.0, when_epoch)
        assert ui.state.selected.alt < 0  # sanity: genuinely below horizon right now

        ui._set("WARN")
        lines = ui.display.lines
        assert lines[0] == "WARNING"
        assert any("Below horizon" in line for line in lines)
        assert any(("Rises in" in line) or ("Rising now" in line) for line in lines)
        assert len(lines) == 4
    finally: conn.close(); os.unlink(path)


def test_rise_estimate_uses_coordinates_precessed_to_the_date():
    ui, conn, path = make_ui()
    try:
        when_epoch = 1_700_000_000.0
        SettingsRepo(conn).set("latitude", "35.0")
        SettingsRepo(conn).set("longitude", "0.0")
        ui.clock = lambda: when_epoch
        target = _just_set_target(35.0, 10.0, when_epoch)
        ra, dec = astro.precess_j2000_to_date(astro.ra_to_degrees(target.ra), astro.dec_to_degrees(target.dec), when_epoch)
        assert ui._rise_estimate(target) == pytest.approx(astro.hours_until_rise(ra, dec, 35.0, 0.0, when_epoch))
    finally: conn.close(); os.unlink(path)


def test_warn_screen_omits_rise_estimate_when_also_not_aligned():
    # Only 2 content rows fit on the 4-line panel (title + footer take
    # the other two) -- "Not aligned" already uses the other slot.
    ui, conn, path = make_ui()
    try:
        when_epoch = 1_700_000_000.0
        SettingsRepo(conn).set("latitude", "35.0")
        SettingsRepo(conn).set("longitude", "0.0")
        ui.clock = lambda: when_epoch
        ui.state.selected = _just_set_target(35.0, 10.0, when_epoch)
        ui._set("WARN")
        lines = ui.display.lines
        assert any("Not aligned" in line for line in lines)
        assert any("Below horizon" in line for line in lines)
        assert not any("Rises" in line for line in lines)
        assert len(lines) == 4
    finally: conn.close(); os.unlink(path)


def test_warn_screen_below_horizon_without_a_rise_estimate_when_never_visible():
    # At the north pole, a target south of the celestial equator never rises.
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("latitude", "90.0")
        SettingsRepo(conn).set("longitude", "0.0")
        ui.state.selected = replace(SearchResult("South", ra="0h", dec="-30d"), alt=-30.0)
        ui._set("WARN")
        lines = ui.display.lines
        assert any("Below horizon" in line for line in lines)
        assert not any("Rises" in line or "Rising now" in line for line in lines)
    finally: conn.close(); os.unlink(path)


def test_slew_from_parked_unparks_before_goto():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        ui.runtime.set("parked", "true")
        ui.indi.parked = True
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d"); ui.state.return_screen = "LIST"
        ui._begin_slew()
        assert ui.indi.parked is False
        assert ui.indi.goto_target == ("1h", "+1d")
        assert ui.state.screen == "SLEW"
    finally: conn.close(); os.unlink(path)


def test_slew_from_parked_reports_failed_unpark_without_goto():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        ui.runtime.set("parked", "true")
        def fail(): raise ConnectionError("driver unreachable")
        ui.indi.unpark = fail
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d"); ui.state.return_screen = "LIST"
        ui._begin_slew()
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.return_screen == "LIST"
        assert ui.indi.goto_target is None
    finally: conn.close(); os.unlink(path)


def test_goto_failure_shows_a_message_and_dismisses_to_the_return_screen():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        def fail(ra, dec): raise ConnectionError("driver unreachable")
        ui.indi.goto = fail
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d"); ui.state.return_screen = "LIST"
        ui._begin_slew()
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message == ["Goto failed", "Check Diagnostics"]
        assert ui.state.return_screen == "LIST"
        assert ui.state.transition_at == 0
    finally: conn.close(); os.unlink(path)


def test_slew_waits_for_driver_confirmation_before_showing_track():
    # goto() only issues the command -- a real driver slews
    # asynchronously, so SLEW must not claim TRACK until
    # get_status().tracking actually comes back true (polled via
    # _refresh_status(), not a blind fixed timer).
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]
        ui._confirm_slew(SearchResult("Moon", ra="1h", dec="+1d"), "LIST")
        assert ui.state.screen == "SLEW"
        assert ui.indi.goto_target == ("1h", "+1d")  # command issued

        # Time passes, but no status poll has happened yet (<2s) --
        # still SLEW, not optimistically TRACK.
        now[0] += 1.0
        ui.tick()
        assert ui.state.screen == "SLEW"

        # A status poll (>=2s since last) picks up indi.tracking == True
        # and only then transitions.
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"
    finally: conn.close(); os.unlink(path)


def test_slew_confirmation_timeout_does_not_silently_claim_tracking(monkeypatch):
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        now = [1000.0]
        ui.clock = lambda: now[0]
        # get_status() never reports tracking (e.g. a flaky real driver).
        monkeypatch.setattr(ui.indi, "get_status", lambda: None)
        ui._confirm_slew(SearchResult("Moon", ra="1h", dec="+1d"), "LIST")
        assert ui.state.screen == "SLEW"

        now[0] += state_module.SLEW_CONFIRM_TIMEOUT_SECONDS + 1
        ui.tick()
        assert ui.state.screen == "DEV_MESSAGE"
        assert "did not confirm" in " ".join(ui.state.dev_message).lower()
    finally: conn.close(); os.unlink(path)


def test_abort_on_slew_screen_calls_indi_abort():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "SLEW"
        ui.indi.tracking = True
        ui.handle("7")
        assert ui.indi.aborted is True
        assert ui.state.screen == "SLEW_ABORTED"
    finally: conn.close(); os.unlink(path)


def open_devtools(ui):
    ui.state.screen = "IDLE"; ui.state.index = 2  # Home -> Dev Tools
    ui.handle("5")  # ENC_PUSH stand-in on Home
    assert ui.state.screen == "DEVTOOLS"


def test_devtools_code_typed_directly_on_keypad():
    # Every digit, including 1/3/5/7/9, is literal in Dev Tools: no
    # ENC_UP/ENC_DOWN/ENC_PUSH/Back/force-refresh meaning there.
    ui, conn, path = make_ui()
    try:
        open_devtools(ui)
        for digit in "0022":
            ui.handle(digit)
        assert ui.state.screen == "DEV_REPO_SELECT"
    finally: conn.close(); os.unlink(path)


def test_devtools_nine_is_a_digit_and_0000_exits():
    ui, conn, path = make_ui()
    try:
        open_devtools(ui)
        ui.handle("9")
        assert ui.state.screen == "DEVTOOLS" and ui.state.digits == [9]
        ui.handle(BKSP)
        assert ui.state.digits == []
        for digit in "0000":
            ui.handle(digit)
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_bksp_and_fn2_edit_the_entry():
    ui, conn, path = make_ui()
    try:
        open_devtools(ui)
        for digit in "135": ui.handle(digit)
        assert ui.state.digits == [1, 3, 5]
        ui.handle(BKSP)
        assert ui.state.digits == [1, 3]
        ui.handle(FN2)
        assert ui.state.digits == [] and ui.state.screen == "DEVTOOLS"
        ui.handle(BKSP)  # no-op when empty
        assert ui.state.digits == []
        for digit in "0022": ui.handle(digit)
        assert ui.state.screen == "DEV_REPO_SELECT"
    finally: conn.close(); os.unlink(path)


def test_sudo_set_takes_keypad_digits_and_fn2_cancels():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 8
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "SUDO_SET"
        ui.handle("9"); ui.handle(FN2)
        assert ui.state.screen == "MENU"
        ui.state.index = 8; ui.handle(ENC_PUSH)
        for digit in "0000": ui.handle(digit)  # 0000 is a valid password here, not "exit"
        assert ui.state.screen == "MENU"
        assert SettingsRepo(conn).verify_password("sudo_password", "0000")
    finally: conn.close(); os.unlink(path)


def test_devtools_0022_sets_repo():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "0022")
        assert ui.state.screen == "DEV_REPO_SELECT"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        assert SettingsRepo(conn).get("update_repo") == "jan-tdy/japyscope-remote"
    finally: conn.close(); os.unlink(path)


def test_devtools_0033_sets_update_channel():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "0033")
        assert ui.state.screen == "DEV_CHANNEL_SELECT" and ui.state.index == 0  # default "stable"
        ui.handle(ENC_DOWN)  # -> "Stable + prereleases"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        assert SettingsRepo(conn).get("update_channel") == "prerelease"
    finally: conn.close(); os.unlink(path)


def test_devtools_0033_preselects_current_channel():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("update_channel", "prerelease")
        enter_devtools_code(ui, "0033")
        assert ui.state.screen == "DEV_CHANNEL_SELECT" and ui.state.index == 1
    finally: conn.close(); os.unlink(path)


def test_devtools_0044_enables_ssh_and_shows_status(monkeypatch):
    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(controller_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        monkeypatch.setattr(ControllerUI, "_local_ip", staticmethod(lambda: "10.0.0.5"))
        enter_devtools_code(ui, "0044")
        assert calls == [["sudo", "/bin/systemctl", "enable", "--now", "ssh"]]
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "SSH enabled"
        assert "10.0.0.5" in ui.state.dev_message[1]
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_0044_reports_failure_without_crashing(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail(cmd, **kw): raise OSError("systemctl not found")
        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        monkeypatch.setattr(ControllerUI, "_local_ip", staticmethod(lambda: "10.0.0.5"))
        enter_devtools_code(ui, "0044")
        assert ui.state.dev_message[0] == "Could not enable SSH"
    finally: conn.close(); os.unlink(path)


def test_devtools_9955_lists_and_runs_custom_script(monkeypatch, tmp_path):
    scripts_dir = tmp_path / "custom"; scripts_dir.mkdir()
    (scripts_dir / "b.sh").write_text("#!/bin/sh\necho hi\n")
    (scripts_dir / "a.sh").write_text("#!/bin/sh\necho hi\n")
    (scripts_dir / "notes.txt").write_text("ignore me")
    monkeypatch.setenv("JAPYSCOPE_CUSTOM_SCRIPTS_DIR", str(scripts_dir))
    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(controller_module.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
        enter_devtools_code(ui, "9955")
        assert ui.state.screen == "DEV_SCRIPT_SELECT"
        assert ui.state.dev_scripts == ["a.sh", "b.sh"]  # sorted, .sh only
        ui.handle(ENC_PUSH)  # run "a.sh" (index 0)
        assert calls[0][0] == ["/bin/sh", str(scripts_dir / "a.sh")]
        assert ui.state.screen == "DEV_MESSAGE"
        assert "Running a.sh" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_9956_lists_and_runs_official_script(monkeypatch):
    ui, conn, path = make_ui()
    try:
        calls = []

        def fake_run(cmd, **kw):
            calls.append(("run", cmd))
            assert cmd[-1] == "list"
            return subprocess.CompletedProcess(cmd, 0, stdout="cleanup-old-rollbacks.sh\n")

        def fake_popen(cmd, **kw):
            calls.append(("popen", cmd))

        monkeypatch.setattr(controller_module.subprocess, "run", fake_run)
        monkeypatch.setattr(controller_module.subprocess, "Popen", fake_popen)
        enter_devtools_code(ui, "9956")
        assert ui.state.screen == "DEV_OFFICIAL_SCRIPT_SELECT"
        assert ui.state.dev_scripts == ["cleanup-old-rollbacks.sh"]
        ui.handle(ENC_PUSH)  # run it
        assert calls[0] == ("run", ["sudo", "/usr/local/sbin/japyscope-run-official-script", "list"])
        assert calls[1] == ("popen", ["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", "cleanup-old-rollbacks.sh"])
        assert ui.state.screen == "DEV_MESSAGE"
        assert "cleanup-old-rollbacks.sh" in ui.state.dev_message
    finally: conn.close(); os.unlink(path)


def test_devtools_9956_list_failure_shows_empty_not_a_crash(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail(cmd, **kw): raise subprocess.CalledProcessError(1, cmd, stderr="offline\n")
        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        enter_devtools_code(ui, "9956")
        assert ui.state.screen == "DEV_OFFICIAL_SCRIPT_SELECT"
        assert ui.state.dev_scripts == []
        ui.handle(ENC_PUSH)  # nothing to run, screen unchanged
        assert ui.state.screen == "DEV_OFFICIAL_SCRIPT_SELECT"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_9955_no_scripts_found(monkeypatch, tmp_path):
    monkeypatch.setenv("JAPYSCOPE_CUSTOM_SCRIPTS_DIR", str(tmp_path / "missing"))
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "9955")
        assert ui.state.screen == "DEV_SCRIPT_SELECT"
        assert ui.state.dev_scripts == []
        ui.handle(ENC_PUSH)  # nothing to run, screen unchanged
        assert ui.state.screen == "DEV_SCRIPT_SELECT"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_1001_is_coming_soon():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "1001")
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "More INDI drivers"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_invalid_code_shows_message_with_a_pointer_to_the_full_list():
    # No on-device way to discover/recall the codes otherwise (docs/CODES.md
    # is the only full list) -- point there right when a wrong one is typed.
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "6666")
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Invalid code."
        assert any("CODES.md" in line for line in ui.state.dev_message)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_1111_restarts_indi_via_manager():
    ui, conn, path = make_ui()
    try:
        calls = []
        class Manager:
            def restart(self): calls.append("restart")
        ui.indi_manager = Manager()
        enter_devtools_code(ui, "1111")
        assert calls == ["restart"]
        assert ui.state.dev_message == ["INDI server restarted"]
    finally: conn.close(); os.unlink(path)


def test_devtools_1111_without_manager_shows_unavailable():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "1111")  # ui.indi_manager is None (default)
        assert ui.state.screen == "DEV_MESSAGE"
        assert "unavailable" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_1111_restart_failure_is_reported(monkeypatch):
    ui, conn, path = make_ui()
    try:
        class Manager:
            def restart(self): raise OSError("indiserver binary not found")
        ui.indi_manager = Manager()
        enter_devtools_code(ui, "1111")
        assert ui.state.dev_message[0] == "INDI restart failed"
    finally: conn.close(); os.unlink(path)


def test_devtools_1234_shows_real_system_info(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(ControllerUI, "_local_ip", staticmethod(lambda: "10.0.0.5"))
        monkeypatch.setattr(ControllerUI, "_uptime", staticmethod(lambda: "2h14m"))
        StateRepo(conn).set("indi_connected", "true")
        enter_devtools_code(ui, "1234")
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "System Info"
        assert "10.0.0.5" in ui.state.dev_message[1]
        assert "2h14m" in ui.state.dev_message[2] and "INDI up" in ui.state.dev_message[2]
    finally: conn.close(); os.unlink(path)


def test_devtools_5000_opens_wifi_setup_and_back_returns_idle():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "5000")
        assert ui.state.screen == "WIFI_SETUP"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_5555_opens_driver_select_and_back_returns_idle():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "5555")
        assert ui.state.screen == "DRIVER_SELECT"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_opens_iface_select_and_back_returns_idle():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "9600")
        assert ui.state.screen == "IFACE_SELECT"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        # Default (no prior selection) persists "rj12", the first option.
        assert SettingsRepo(conn).get("mount_interface") == "rj12"
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_bluetooth_not_yet_paired_triggers_scan(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="AA:BB:CC:DD:EE:FF|SynScan Mount\n"),
        )
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN)  # select Bluetooth (index 1), not persisted yet
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "BT_SCAN_SELECT"
        assert ui.state.bt_scan_results == [("AA:BB:CC:DD:EE:FF", "SynScan Mount")]
        assert SettingsRepo(conn).get("mount_interface") == "rj12"  # unchanged until paired
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_wifi_without_configured_ip_shows_message():
    ui, conn, path = make_ui()
    try:
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)  # select WiFi (index 2)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "No mount WiFi IP set"
        assert SettingsRepo(conn).get("mount_interface") == "rj12"  # unchanged
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_wifi_configures_indi_and_persists(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)  # select WiFi (index 2)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Connecting via WiFi"
        assert "192.168.4.1" in ui.state.dev_message
        assert SettingsRepo(conn).get("mount_interface") == "wifi"
        # The fake Indi has no host/port attrs -- _connect_mount_wifi()
        # falls back to indi_setprop's own defaults (localhost:7624) via
        # getattr(), same as if a real IndiClient were constructed with
        # no explicit host/port override.
        assert calls == [
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.CONNECTION_MODE.CONNECTION_TCP=On"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.DEVICE_ADDRESS.ADDRESS=192.168.4.1"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.DEVICE_ADDRESS.PORT=11880"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.CONNECTION.CONNECT=On"],
        ]
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_wifi_reports_real_failure_reason(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")

        def fail(cmd, **kw):
            # returncode 1, not the retryable 2 (indiserver unreachable) --
            # a malformed/unknown property won't fix itself on retry.
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="No such property CONNECTION_MODE\n")

        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Mount WiFi connect failed"
        assert "No such property" in ui.state.dev_message[1]
        assert SettingsRepo(conn).get("mount_interface") == "rj12"  # unchanged on failure
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_wifi_retries_transient_connect_refusal(monkeypatch):
    # Exit code 2 from indi_setprop (setINDIproperty.c's openINDIServer())
    # specifically means it could not connect to indiserver yet -- e.g. a
    # restart still coming up -- worth one brief retry instead of failing
    # the whole WiFi switch on the first refusal.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        attempts = {"n": 0}

        def flaky_then_ok(cmd, **kw):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise subprocess.CalledProcessError(2, cmd, output="", stderr="connect: Connection refused\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="")

        monkeypatch.setattr(controller_module.subprocess, "run", flaky_then_ok)
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Connecting via WiFi"
        assert SettingsRepo(conn).get("mount_interface") == "wifi"
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_wifi_gives_up_after_repeated_connect_refusal(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")

        def always_refused(cmd, **kw):
            raise subprocess.CalledProcessError(2, cmd, output="", stderr="connect: Connection refused\n")

        monkeypatch.setattr(controller_module.subprocess, "run", always_refused)
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Mount WiFi connect failed"
        assert SettingsRepo(conn).get("mount_interface") == "rj12"
    finally: conn.close(); os.unlink(path)


def test_menu_connection_shows_current_interface_and_reconnects(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui.state.screen = "MENU"; ui.state.index = 11; ui.handle(ENC_PUSH)
        assert ui.state.screen == "CONNECTION"
        assert ui.display.lines[0] == "Connection: WiFi (SynScan)"
        ui.handle(ENC_PUSH)  # "Reconnect"
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Connecting via WiFi"
        assert len(calls) == 4  # same indi_setprop sequence as Dev Tools 9600

        # Returns to CONNECTION (not all the way back to IDLE), so the
        # owner sees the result land right where they triggered it.
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "CONNECTION"
        ui.handle("9")
        assert ui.state.screen == "MENU" and ui.state.index == 11
    finally: conn.close(); os.unlink(path)


def test_menu_connection_rj12_has_no_reconnect_action():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "MENU"; ui.state.index = 11; ui.handle(ENC_PUSH)
        assert ui.display.lines[0] == "Connection: RJ12 serial"
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert "no" in ui.state.dev_message[0].lower()
    finally: conn.close(); os.unlink(path)


def test_menu_connection_bluetooth_explains_no_automated_reconnect_yet():
    # No confirmed/tested _connect_mount_bluetooth() equivalent exists yet
    # (see docs/WIRING.md) -- same reasoning as the boot-time reconnect.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_interface", "bluetooth")
        ui.state.screen = "MENU"; ui.state.index = 11; ui.handle(ENC_PUSH)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert "no" in ui.state.dev_message[0].lower()
        assert "WIRING.md" in " ".join(ui.state.dev_message)
    finally: conn.close(); os.unlink(path)


def test_boot_reconnects_saved_wifi_interface(monkeypatch):
    # Confirmed on hardware: mount_interface already says "wifi" and
    # mount_wifi_host is already saved from a previous Dev Tools 9600
    # session, but indi_skywatcherAltAzMount's own connection setting
    # lives on the driver process, not in our SQLite state -- a freshly
    # started indiserver has no memory of it, so every status poll fails
    # until this replays the same indi_setprop sequence Dev Tools 9600
    # itself runs.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui.indi_manager = object()  # non-None marks this as real hardware, not --simulate
        ui._reconnect_mount_interface()
        assert calls == [
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.CONNECTION_MODE.CONNECTION_TCP=On"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.DEVICE_ADDRESS.ADDRESS=192.168.4.1"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.DEVICE_ADDRESS.PORT=11880"],
            ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.CONNECTION.CONNECT=On"],
        ]
    finally: conn.close(); os.unlink(path)


def test_boot_reconnects_saved_synscan_app_interface(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "synscan_app")
        SettingsRepo(conn).set("mount_app_port", "11882")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui.indi_manager = object()
        ui._reconnect_mount_interface()
        assert calls[-1] == [
            "indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.CONNECTION.CONNECT=On",
        ]
        assert ["indi_setprop", "-h", "localhost", "-p", "7624", "Skywatcher Alt-Az.DEVICE_ADDRESS.PORT=11882"] in calls
    finally: conn.close(); os.unlink(path)


def test_boot_skips_reconnect_for_default_rj12(monkeypatch):
    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui.indi_manager = object()
        ui._reconnect_mount_interface()  # mount_interface defaults to "rj12"
        assert calls == []
    finally: conn.close(); os.unlink(path)


def test_boot_skips_reconnect_for_bluetooth(monkeypatch):
    # No confirmed/tested _connect_mount_bluetooth() equivalent exists yet
    # (see docs/WIRING.md) -- reconnect must not invent one blind.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_interface", "bluetooth")
        SettingsRepo(conn).set("bluetooth_mount_paired", "1")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui.indi_manager = object()
        ui._reconnect_mount_interface()
        assert calls == []
    finally: conn.close(); os.unlink(path)


def test_boot_logs_but_does_not_raise_on_reconnect_failure(monkeypatch, caplog):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")

        def fail(cmd, **kw):
            raise subprocess.CalledProcessError(1, cmd, output="", stderr="No such property\n")

        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        ui.indi_manager = object()
        ui._reconnect_mount_interface()  # must not raise
        assert any("Boot: mount wifi reconnect" in r.message for r in caplog.records)
    finally: conn.close(); os.unlink(path)


def test_poll_indi_restart_replays_reconnect_when_indiserver_respawns(monkeypatch):
    # Confirmed from a v0.49.1 log bundle: once indiserver crashes and the
    # IndiServerManager watchdog respawns it (or the Web UI's "Restart
    # INDI" button pkills it and the same watchdog respawns it, or Dev
    # Tools 1111's own restart() runs), the fresh driver never got the
    # WiFi CONNECTION.CONNECT this app only ever sent once, at the
    # previous boot -- every slew/sync/park then failed for the rest of
    # the session. tick() must notice indi_manager.restart_count moving
    # and replay the same reconnect start() does at boot.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )

        class Manager:
            restart_count = 0

        ui.indi_manager = Manager()
        assert ui._indi_restart_count == 0

        ui._poll_indi_restart()
        assert calls == [], "restart_count unchanged -- must not replay reconnect"

        Manager.restart_count = 1  # a crash+respawn (or a manual restart) happened
        ui._poll_indi_restart()
        assert calls, "expected the WiFi reconnect to be replayed after indiserver restarted"
        assert ui._indi_restart_count == 1

        calls.clear()
        ui._poll_indi_restart()
        assert calls == [], "same restart_count again -- must not replay a second time"
    finally: conn.close(); os.unlink(path)


def test_poll_indi_restart_waits_for_indiserver_before_replaying(monkeypatch):
    # restart_count bumps the instant IndiServerManager calls Popen() --
    # well before indiserver has actually bound its port. _wait_for_
    # indiserver() must retry the plain TCP check instead of attempting
    # the reconnect (and thus the indi_setprop calls) immediately.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        setprop_calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: setprop_calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        connect_attempts = []

        def flaky_connect():
            connect_attempts.append(1)
            if len(connect_attempts) < 3:
                raise ConnectionError("not up yet")

        monkeypatch.setattr(ui.indi, "connect", flaky_connect)

        class Manager:
            restart_count = 1

        ui.indi_manager = Manager()
        ui._poll_indi_restart()
        assert len(connect_attempts) == 3, "expected it to retry the TCP check until it succeeded"
        assert setprop_calls, "expected the reconnect to run once indiserver was reachable"
    finally: conn.close(); os.unlink(path)


def test_poll_indi_restart_skips_reconnect_if_indiserver_never_comes_back(monkeypatch, caplog):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        setprop_calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: setprop_calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)

        def never_up():
            raise ConnectionError("still down")

        monkeypatch.setattr(ui.indi, "connect", never_up)

        class Manager:
            restart_count = 1

        ui.indi_manager = Manager()
        ui._poll_indi_restart()
        assert setprop_calls == [], "must not attempt the reconnect against an unreachable indiserver"
        assert any("did not come back up" in r.message for r in caplog.records)
    finally: conn.close(); os.unlink(path)


def test_poll_mount_connection_retries_reconnect_when_driver_reports_disconnected(monkeypatch):
    # The driver can report CONNECTION.CONNECT off (e.g. the mount's own
    # WiFi link drops) without indiserver/the driver process ever
    # restarting -- _poll_indi_restart()'s restart_count check sees
    # nothing happen in that case, so nothing else replayed the
    # reconnect until now.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        ui.indi_manager = object()  # non-None marks this as real hardware, not --simulate
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        now = [1000.0]
        ui.clock = lambda: now[0]

        StateRepo(conn).set("indi_connected", "true")
        ui._poll_mount_connection()
        assert calls == [], "reported connected -- must not reconnect"

        StateRepo(conn).set("indi_connected", "false")
        ui._poll_mount_connection()
        assert calls, "expected the WiFi reconnect to be retried once the driver reported disconnected"

        calls.clear()
        ui._poll_mount_connection()
        assert calls == [], "within the retry cooldown -- must not retry again immediately"

        now[0] += MOUNT_RECONNECT_RETRY_SECONDS
        ui._poll_mount_connection()
        assert calls, "cooldown elapsed and still disconnected -- expected another retry"
    finally: conn.close(); os.unlink(path)


def test_poll_mount_connection_ignores_interfaces_with_no_reconnect(monkeypatch):
    # RJ12/Bluetooth have no automatic reconnect to replay yet (see
    # _menu_reconnect()) -- nothing useful to retry there.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_interface", "rj12")
        ui.indi_manager = object()
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        StateRepo(conn).set("indi_connected", "false")
        ui._poll_mount_connection()
        assert calls == []
    finally: conn.close(); os.unlink(path)


def test_poll_mount_connection_skips_in_simulate_mode(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        assert ui.indi_manager is None
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        StateRepo(conn).set("indi_connected", "false")
        ui._poll_mount_connection()
        assert calls == []
    finally: conn.close(); os.unlink(path)


def test_poll_mount_connection_does_nothing_before_first_status_read(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        ui.indi_manager = object()
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        assert StateRepo(conn).get("indi_connected") is None
        ui._poll_mount_connection()
        assert calls == []
    finally: conn.close(); os.unlink(path)


class _TrackingManager:
    """IndiServerManager stand-in that reports a driver PID."""
    driver_tracking = True

    def __init__(self, pid):
        self.restart_count = 1
        self.observed_driver_pid = pid
        self.pid_now = pid

    def current_driver_pid(self):
        return self.pid_now


def test_poll_indi_restart_replays_setup_when_indiserver_restarts_its_driver(monkeypatch):
    # indiserver restarts a crashed driver itself: restart_count stays put, but
    # the new driver PID never got the mount setup and must get a replay.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        manager = _TrackingManager(100)
        ui.indi_manager = manager
        ui.start()
        calls.clear()

        ui._poll_indi_restart()
        assert calls == [], "same driver as at setup -- nothing to replay"

        manager.observed_driver_pid = manager.pid_now = 200
        ui._poll_indi_restart()
        assert calls, "a replaced driver must get the WiFi reconnect replayed"
        assert ui._setup_driver_pid == 200

        calls.clear()
        ui._poll_indi_restart()
        assert calls == [], "the replacement must only be replayed once"
    finally: conn.close(); os.unlink(path)


def test_driver_replay_stays_pending_when_indiserver_wait_fails(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        now = [1000.0]
        ui.clock = lambda: now[0]
        manager = _TrackingManager(100)
        ui.indi_manager = manager
        ui.start()
        calls.clear()

        manager.observed_driver_pid = manager.pid_now = 200
        waits = []
        monkeypatch.setattr(ui, "_wait_for_indiserver", lambda: waits.append(now[0]) or False)
        ui._poll_indi_restart()
        assert calls == [] and ui._setup_driver_pid == 100, "a failed wait must leave the replay pending"

        ui._poll_indi_restart()
        assert len(waits) == 1, "within the retry delay -- must not block on another wait"

        now[0] += state_module.DRIVER_REPLAY_RETRY_SECONDS
        monkeypatch.setattr(ui, "_wait_for_indiserver", lambda: True)
        ui._poll_indi_restart()
        assert calls, "retry delay elapsed -- the replay must run"
        assert ui._setup_driver_pid == 200
    finally: conn.close(); os.unlink(path)


def test_driver_replaced_during_boot_setup_is_replayed(monkeypatch):
    # The PID is read before setup is sent: a driver replaced while setup was
    # going out is treated as not set up, at worst costing one extra replay.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        manager = _TrackingManager(100)

        def crash_during_setup(cmd, **kw):
            manager.observed_driver_pid = manager.pid_now = 200
            return subprocess.CompletedProcess(cmd, 0, stdout="")

        monkeypatch.setattr(controller_module.subprocess, "run", crash_during_setup)
        ui.indi_manager = manager
        ui.start()
        assert ui._setup_driver_pid == 100

        calls = []
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        ui._poll_indi_restart()
        assert calls, "the driver that replaced the set-up one must get a replay"
    finally: conn.close(); os.unlink(path)


def test_start_baselines_indi_restart_count():
    ui, conn, path = make_ui()
    try:
        class Manager:
            restart_count = 3  # e.g. start() itself already bumped it once
            def restart(self): pass
        ui.indi_manager = Manager()
        ui.start()
        assert ui._indi_restart_count == 3
    finally: conn.close(); os.unlink(path)


def test_boot_sends_configured_location_and_time_to_driver():
    # Confirmed on hardware as a real gap: GEOGRAPHIC_COORD/TIME_UTC on
    # the driver read back as 0/0 and empty -- this app's Settings page
    # latitude/longitude were only ever used locally, never told to the
    # driver itself, which independently needs them for its own
    # internal alt/az<->RA/Dec conversions.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "38.17687")
        SettingsRepo(conn).set("longitude", "-5.46493")
        ui.indi_manager = object()  # non-None marks this as real hardware, not --simulate
        ui._sync_indi_location_and_time()
        assert ui.indi.location == (38.17687, -5.46493, 0.0)
        assert ui.indi.time_set is True
    finally: conn.close(); os.unlink(path)


def test_invalid_stored_location_is_never_sent_to_the_driver():
    ui, conn, path = make_ui()
    try:
        for latitude, longitude in (("95", "0"), ("nan", "0"), ("10", "inf"), ("10", "-181")):
            SettingsRepo(conn).set("latitude", latitude)
            SettingsRepo(conn).set("longitude", longitude)
            ui._sync_indi_location_and_time()
            assert ui.indi.location is None, (latitude, longitude)
    finally: conn.close(); os.unlink(path)


def test_invalid_stored_custom_park_position_falls_back_to_default():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("park_mode", "custom")
        for alt, az in (("500", "180"), ("nan", "180"), ("45", "360"), ("-1", "10"), ("45", "inf")):
            SettingsRepo(conn).set("park_alt", alt)
            SettingsRepo(conn).set("park_az", az)
            assert ui._park_alt_az() == (45.0, 180.0), (alt, az)
        SettingsRepo(conn).set("park_alt", "30")
        SettingsRepo(conn).set("park_az", "270")
        assert ui._park_alt_az() == (30.0, 270.0)
    finally: conn.close(); os.unlink(path)


def test_boot_location_sync_failure_is_logged_not_raised(caplog):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "37.9")
        SettingsRepo(conn).set("longitude", "-4.8")
        def fail(*_a, **_kw): raise ConnectionError("driver unreachable")
        ui.indi.set_location = fail
        ui.indi_manager = object()
        ui._sync_indi_location_and_time()  # must not raise
        assert any("INDI-002 setting location failed" in r.message for r in caplog.records)
        assert ui.indi.time_set is True, "a failed location write must not skip the time"
    finally: conn.close(); os.unlink(path)


def test_default_zero_location_is_not_sent_to_driver():
    # The driver's alignment database keeps the first site it gets for its
    # lifetime, so the untouched 0/0 default must not be what it gets.
    ui, conn, path = make_ui()
    try:
        ui._sync_indi_location_and_time()
        assert ui.indi.location is None
        assert ui.indi.time_set is True
    finally: conn.close(); os.unlink(path)


def test_location_includes_elevation_and_follows_settings_changes():
    ui, conn, path = make_ui()
    try:
        ui.indi_manager = object()
        SettingsRepo(conn).set("latitude", "37.9")
        SettingsRepo(conn).set("longitude", "-4.8")
        SettingsRepo(conn).set("elevation_m", "650")
        ui._sync_indi_location_and_time()
        assert ui.indi.location == (37.9, -4.8, 650.0)
        ui.indi.location = None
        ui._poll_site_change()
        assert ui.indi.location is None, "unchanged site must not be resent"
        SettingsRepo(conn).set("latitude", "38.0")
        ui._poll_site_change()
        assert ui.indi.location == (38.0, -4.8, 650.0)
    finally: conn.close(); os.unlink(path)


def test_rejected_location_is_retried_with_a_cooldown_not_every_poll():
    ui, conn, path = make_ui()
    try:
        ui.indi_manager = object()
        SettingsRepo(conn).set("latitude", "37.9")
        SettingsRepo(conn).set("longitude", "-4.8")
        attempts = []
        def fail(*args, **kwargs):
            attempts.append(args)
            raise ConnectionError("driver rejects it")
        ui.indi.set_location = fail
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._poll_site_change()
        ui._poll_site_change()
        ui._poll_site_change()
        assert len(attempts) == 1, "a rejected location must not be retried on every poll"
        now[0] += 61.0
        ui._poll_site_change()
        assert len(attempts) == 2
    finally: conn.close(); os.unlink(path)


def test_alignment_closes_the_open_japyscope_event_of_the_previous_target():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "0")
        ui._active_japyscope_event = {"id": 1, "object_name": "M31"}
        closed = []
        ui._close_japyscope_event = lambda *a, **k: closed.append(True)
        assert ui._unpark_for_alignment("IDLE") is True
        assert closed, "alignment jogs center a star, not the previous GoTo target"
    finally: conn.close(); os.unlink(path)


def test_invalid_location_still_sends_time():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("latitude", "nan")
        ui._sync_indi_location_and_time()
        assert ui.indi.location is None
        assert ui.indi.time_set is True
    finally: conn.close(); os.unlink(path)


def test_boot_does_not_attempt_reconnect_in_simulate_mode():
    # indi_manager is None in --simulate (firmware/main.py) -- there's no
    # real indiserver/driver to point anywhere.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        SettingsRepo(conn).set("mount_interface", "wifi")
        assert ui.indi_manager is None
        ui.start()  # must not touch subprocess at all; absence of a crash is the assertion
        assert ui.state.screen == "BOOT_PARK_CHECK"
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_app_connects_on_first_candidate_port(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")
        setprop_calls = []

        def fake_run(cmd, **kw):
            if cmd[0] == "indi_setprop":
                setprop_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="")
            return subprocess.CompletedProcess(cmd, 0, stdout="On\n")  # indi_getprop

        monkeypatch.setattr(controller_module.subprocess, "run", fake_run)
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)  # SynScan/Stellarium app (index 3)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Connected: SynScan Pro app"
        assert SettingsRepo(conn).get("mount_interface") == "synscan_app"
        assert SettingsRepo(conn).get("mount_app_port") == "11881"
        assert any("DEVICE_ADDRESS.PORT=11881" in c[-1] for c in setprop_calls)
        # Only the first candidate port was ever tried.
        assert not any("11882" in c[-1] or "10001" in c[-1] for c in setprop_calls)
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_app_falls_through_to_a_later_port(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")

        # Track which port is currently "active" so the getprop readback
        # reflects only the most recent DEVICE_ADDRESS.PORT setprop, like
        # a real driver would -- only the 10001 (Stellarium) attempt
        # actually comes up.
        state = {"port": None}

        def run(cmd, **kw):
            if cmd[0] == "indi_setprop":
                spec = cmd[-1]
                if "DEVICE_ADDRESS.PORT=" in spec:
                    state["port"] = spec.split("=")[-1]
                return subprocess.CompletedProcess(cmd, 0, stdout="")
            stdout = "On\n" if state["port"] == "10001" else "Off\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout)

        monkeypatch.setattr(controller_module.subprocess, "run", run)
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Connected: Stellarium"
        assert SettingsRepo(conn).get("mount_app_port") == "10001"
    finally: conn.close(); os.unlink(path)


def test_devtools_9600_app_reports_failure_when_no_port_connects(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("mount_wifi_host", "192.168.4.1")

        def run(cmd, **kw):
            if cmd[0] == "indi_setprop":
                return subprocess.CompletedProcess(cmd, 0, stdout="")
            return subprocess.CompletedProcess(cmd, 0, stdout="Off\n")  # never comes up

        monkeypatch.setattr(controller_module.subprocess, "run", run)
        monkeypatch.setattr(controller_module.time, "sleep", lambda s: None)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN); ui.handle(ENC_DOWN); ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Mount app connect failed"
        assert SettingsRepo(conn).get("mount_interface") == "rj12"  # unchanged
    finally: conn.close(); os.unlink(path)


def test_devtools_bluetooth_scan_pair_persists_and_reopens_selected(monkeypatch):
    ui, conn, path = make_ui()
    try:
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[-2:] == ["scan", "8"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="AA:BB:CC:DD:EE:FF|SynScan Mount\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="")

        monkeypatch.setattr(controller_module.subprocess, "run", fake_run)
        enter_devtools_code(ui, "9600")
        ui.handle(ENC_DOWN)
        ui.handle(ENC_PUSH)  # scans
        assert ui.state.screen == "BT_SCAN_SELECT"
        ui.handle(ENC_PUSH)  # pick the only device, pair it
        assert ui.state.screen == "DEV_MESSAGE"
        assert "Paired" in ui.state.dev_message[0]
        assert SettingsRepo(conn).get("bluetooth_mount_paired") == "1"
        assert SettingsRepo(conn).get("mount_interface") == "bluetooth"
        assert calls[0][-2:] == ["scan", "8"]
        assert calls[1][-2:] == ["pair", "AA:BB:CC:DD:EE:FF"]

        # Reopening 9600 now goes straight to IDLE on push (already paired),
        # no rescanning needed, and starts on the previously picked slot.
        enter_devtools_code(ui, "9600")
        assert ui.state.screen == "IFACE_SELECT"
        assert ui.state.index == 1
        calls.clear()
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "IDLE"
        assert calls == []
    finally: conn.close(); os.unlink(path)


def test_devtools_bluetooth_scan_finds_nothing(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(
            controller_module.subprocess, "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=""),
        )
        enter_devtools_code(ui, "9601")
        assert ui.state.screen == "DEV_MESSAGE"
        assert "No Bluetooth devices found" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_bluetooth_scan_failure_is_reported(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fail(cmd, **kw): raise OSError("bluetoothctl not found")
        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        enter_devtools_code(ui, "9601")
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Bluetooth scan failed"
    finally: conn.close(); os.unlink(path)


def test_devtools_bluetooth_scan_failure_shows_the_real_reason(monkeypatch):
    # A failed scan used to show a useless truncated repr of the command
    # itself ("Command '['sudo', '/usr/local/s") instead of the actual
    # reason (bluetoothctl's own stderr) — this is what the owner actually
    # needs to diagnose a real hardware/adapter problem.
    ui, conn, path = make_ui()
    try:
        def fail(cmd, **kw):
            raise subprocess.CalledProcessError(
                1, cmd, output="", stderr="No default controller available\n"
            )
        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        enter_devtools_code(ui, "9601")
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Bluetooth scan failed"
        assert "No default controller available" in ui.state.dev_message[1]
    finally: conn.close(); os.unlink(path)


def test_devtools_bluetooth_pair_failure_suggests_manual_ssh_pairing(monkeypatch):
    ui, conn, path = make_ui()
    try:
        def fake_run(cmd, **kw):
            if cmd[-2:] == ["scan", "8"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="AA:BB:CC:DD:EE:FF|SynScan Mount\n")
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(controller_module.subprocess, "run", fake_run)
        enter_devtools_code(ui, "9601")
        ui.handle(ENC_PUSH)  # pick the only device, pairing fails (e.g. needs a PIN)
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Pairing failed"
        assert SettingsRepo(conn).get("bluetooth_mount_paired") is None
    finally: conn.close(); os.unlink(path)


def test_devtools_5001_shows_configured_ssids_and_switches(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("wifi_ssid", "HomeNet")
        SettingsRepo(conn).set("wifi_ssid_secondary", "FieldHotspot")
        calls = []
        monkeypatch.setattr(controller_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        enter_devtools_code(ui, "5001")
        assert ui.state.screen == "WIFI_SWITCH_SELECT"
        assert ui.state.wifi_switch_labels == ["Primary: HomeNet", "Secondary: FieldHotspot"]
        ui.handle(ENC_DOWN)  # move to Secondary
        ui.handle(ENC_PUSH)
        assert calls == [["sudo", "/usr/local/sbin/japyscope-wifi-switch", "secondary"]]
        assert SettingsRepo(conn).get("wifi_active_slot") == "secondary"
        assert ui.state.screen == "DEV_MESSAGE"
        assert "Switched to secondary" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_5001_reopens_on_previously_active_slot():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("wifi_ssid_secondary", "FieldHotspot")
        SettingsRepo(conn).set("wifi_active_slot", "secondary")
        enter_devtools_code(ui, "5001")
        assert ui.state.screen == "WIFI_SWITCH_SELECT"
        assert ui.state.index == 1
    finally: conn.close(); os.unlink(path)


def test_devtools_5001_unconfigured_slot_shows_error_without_switching(monkeypatch):
    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(controller_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        enter_devtools_code(ui, "5001")
        ui.handle(ENC_DOWN)  # Secondary, never configured
        ui.handle(ENC_PUSH)
        assert calls == []
        assert ui.state.screen == "DEV_MESSAGE"
        assert "not set up" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_5001_switch_to_primary_works_even_when_its_ssid_was_never_recorded(monkeypatch):
    # Wi-Fi configured some other way than /setup (Raspberry Pi Imager,
    # raspi-config, by hand) never writes settings.wifi_ssid, even though
    # that network is the one actually working. Switching back to it must
    # not be gated on knowing its SSID -- only secondary (the one slot
    # JapyScope actually creates) needs that guard.
    ui, conn, path = make_ui()
    try:
        calls = []
        monkeypatch.setattr(controller_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
        enter_devtools_code(ui, "5001")
        assert ui.state.wifi_switch_labels[0] == "Primary: (unknown)"
        ui.handle(ENC_PUSH)  # Primary (index 0), still never configured via /setup
        assert calls == [["sudo", "/usr/local/sbin/japyscope-wifi-switch", "primary"]]
        assert SettingsRepo(conn).get("wifi_active_slot") == "primary"
        assert "Switched to primary" in ui.state.dev_message[0]
    finally: conn.close(); os.unlink(path)


def test_devtools_5001_switch_failure_is_reported(monkeypatch):
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("wifi_ssid", "HomeNet")

        def fail(cmd, **kw): raise OSError("sudo: command not found")
        monkeypatch.setattr(controller_module.subprocess, "run", fail)
        enter_devtools_code(ui, "5001")
        ui.handle(ENC_PUSH)  # Primary (index 0)
        assert ui.state.dev_message[0] == "Switch to primary failed"
        assert SettingsRepo(conn).get("wifi_active_slot") is None
    finally: conn.close(); os.unlink(path)


def test_devtools_easter_eggs_show_and_dismiss():
    ui, conn, path = make_ui()
    try:
        for code, first_line in (
            ("9999", "Why did the astronomer"),
            ("4200", "42."),
            ("1957", "1957 — Sputnik beeped."),
            ("0905", "Protocol 09:"),
        ):
            enter_devtools_code(ui, code)
            assert ui.state.screen == "DEV_MESSAGE"
            assert ui.state.dev_message[0] == first_line
            ui.handle("9")
            assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_idle_jogs_with_keypad_and_joystick_without_breaking_menu_nav():
    # Requested so the mount can be manually nudged from the home screen,
    # not just while already in TRACK/ALIGN_JOG. Keypad 2/4/6/8 and the
    # joystick's X-axis (JOY_LEFT/JOY_RIGHT) weren't claimed by anything
    # on IDLE before -- they must not disturb the rotary encoder's own
    # HOME menu scrolling (ENC_UP/ENC_DOWN), which _move() still owns.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        ui.handle("2"); assert ui.indi.jogs[-1] == ("N", 1)
        ui.handle("8"); assert ui.indi.jogs[-1] == ("S", 1)
        ui.handle("4"); assert ui.indi.jogs[-1] == ("W", 1)
        ui.handle("6"); assert ui.indi.jogs[-1] == ("E", 1)
        ui.handle(JOY_LEFT); assert ui.indi.jogs[-1] == ("W", 1)
        ui.handle(JOY_RIGHT); assert ui.indi.jogs[-1] == ("E", 1)
        assert ui.state.screen == "IDLE"  # jogging doesn't change screen
        assert len(ui.indi.jogs) == 6

        # The encoder still scrolls the HOME menu, not jog N/S.
        ui.handle(ENC_DOWN)
        assert ui.state.index == 1
        assert len(ui.indi.jogs) == 6  # unchanged -- not reinterpreted as jog
    finally: conn.close(); os.unlink(path)


def test_idle_jog_stops_on_release_same_as_track():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        ui.handle("6")
        assert ui.indi.jogs == [("E", 1)]
        ui.handle(key_up("6"))
        assert ui.indi.jog_stops == ["E"]
        assert ui.state.jog_we.direction == ""
    finally: conn.close(); os.unlink(path)


def test_diagonal_jog_holds_both_axes_independently():
    # Confirmed on hardware as a real bug: N/S and E/W are independent
    # switches on the driver (both can be On at once for true diagonal
    # motion) -- but jog state used to track only one active direction,
    # so holding a second axis (e.g. the joystick pushed diagonally)
    # stopped the first axis instead of running both simultaneously.
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("6")  # East (WE axis)
        ui.handle("2")  # North (NS axis), held at the same time
        assert ui.indi.jogs == [("E", 1), ("N", 1)]
        assert ui.indi.jog_stops == []  # neither axis was stopped to start the other
        assert ui.state.jog_we.direction == "E"
        assert ui.state.jog_ns.direction == "N"

        ui.handle(key_up("6"))
        assert ui.indi.jog_stops == ["E"]
        assert ui.state.jog_we.direction == ""
        assert ui.state.jog_ns.direction == "N"  # the other axis keeps going

        ui.handle(key_up("2"))
        assert ui.indi.jog_stops == ["E", "N"]
        assert ui.state.jog_ns.direction == ""
    finally: conn.close(); os.unlink(path)


def test_align_jog_screen_jogs_with_keypad_encoder_and_joystick():
    ui, conn, path = make_ui()
    try:
        star = state_module.STARS[1]  # Vega
        ui.state.screen = "ALIGN_JOG"
        ui.state.align_star = star; ui.state.jog_target = star.name; ui.state.align_points = 0
        ui.handle("2"); assert ui.indi.jogs[-1] == ("N", 1)
        ui.handle("8"); assert ui.indi.jogs[-1] == ("S", 1)
        ui.handle("4"); assert ui.indi.jogs[-1] == ("W", 1)
        ui.handle("6"); assert ui.indi.jogs[-1] == ("E", 1)
        ui.handle(ENC_UP); assert ui.indi.jogs[-1] == ("N", 1)  # joystick Y-axis
        ui.handle(ENC_DOWN); assert ui.indi.jogs[-1] == ("S", 1)
        ui.handle(JOY_LEFT); assert ui.indi.jogs[-1] == ("W", 1)  # joystick X-axis
        ui.handle(JOY_RIGHT); assert ui.indi.jogs[-1] == ("E", 1)
        assert ui.state.screen == "ALIGN_JOG"  # jogging doesn't change screen
        assert len(ui.indi.jogs) == 8

        ui.handle(ENC_PUSH)
        assert ui.state.screen == "ALIGN_STAR_PICK" and ui.state.align_points == 1
        assert ui.indi.synced == (star.ra, star.dec)
    finally: conn.close(); os.unlink(path)


def test_align_jog_survives_indi_not_implemented():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "ALIGN_JOG"
        def fail(direction, speed): raise NotImplementedError("no hardware yet")
        ui.indi.jog = fail
        ui.handle(ENC_UP)  # must not raise, and must not leave the jog screen
        assert ui.state.screen == "ALIGN_JOG"
        ui.handle("9")
        assert ui.state.screen == "MENU"
    finally: conn.close(); os.unlink(path)


def test_align_jog_sync_failure_does_not_block_the_menu_flow():
    """Unlike the boot-time single-star sync, a sync failure during the
    Manual (2 stars) menu flow must not strand the user — real hardware
    doesn't implement sync() yet, so this path has to keep working."""
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise NotImplementedError("no hardware yet")
        ui.indi.sync = fail
        ui.state.screen = "ALIGN_JOG"
        ui.state.align_star = state_module.STARS[0]; ui.state.align_points = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "ALIGN_STAR_PICK" and ui.state.align_points == 1
    finally: conn.close(); os.unlink(path)


def test_align_jog_sync_rejected_by_driver_is_not_counted():
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("driver rejected the sync point")
        ui.indi.sync = fail
        ui.state.screen = "ALIGN_JOG"
        ui.state.align_star = state_module.STARS[0]; ui.state.align_points = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "DEV_MESSAGE" and ui.state.align_points == 0
        ui.handle(ENC_PUSH)  # dismiss -> back to centering the same star
        assert ui.state.screen == "ALIGN_JOG"
    finally: conn.close(); os.unlink(path)


def test_manual_two_star_alignment_syncs_each_real_star():
    ui, conn, path = make_ui()
    try:
        first, second = state_module.STARS[0], state_module.STARS[1]
        ui.state.screen = "ALIGN_STAR_PICK"; ui.state.align_points = 0
        ui.handle(ENC_PUSH)  # pick first star (index 0)
        assert ui.state.align_star is first
        ui.handle(ENC_PUSH)  # confirm centered -> sync(first)
        assert ui.indi.synced == (first.ra, first.dec)
        assert ui.state.screen == "ALIGN_STAR_PICK" and ui.state.align_points == 1

        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # pick second star (index 1)
        assert ui.state.align_star is second
        ui.handle(ENC_PUSH)  # confirm centered -> sync(second)
        assert ui.indi.synced == (second.ra, second.dec)
        assert ui.state.screen == "ALIGN_MORE" and ui.state.align_points == 2

        # "aligned" only flips once the user explicitly confirms, at the
        # end of ALIGN_CONFIRM — not merely from syncing each star.
        assert StateRepo(conn).get("aligned") is None
        ui.handle(ENC_DOWN); ui.handle(ENC_PUSH)  # ALIGN_MORE -> "Finish alignment"
        assert ui.state.screen == "ALIGN_CONFIRM"
        ui.handle(ENC_PUSH)  # "Yes, done"
        assert StateRepo(conn).get("aligned") == "true"
    finally: conn.close(); os.unlink(path)


def test_align_save_lands_on_idle_not_back_on_align_confirm():
    # Confirmed on hardware as an infinite loop: ALIGN_SAVE's timer used to
    # send the screen back to ALIGN_CONFIRM — the very screen whose "Yes,
    # done" enters ALIGN_SAVE in the first place — so any further input
    # (a queued push, encoder noise) re-entered ALIGN_SAVE and the cycle
    # repeated until the app crashed.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.screen = "ALIGN_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)  # "Yes, done" -> ALIGN_SAVE
        assert ui.state.screen == "ALIGN_SAVE"

        now[0] += 2.0  # past the 1.5s transition_at
        ui.tick()
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_track_screen_jogs_and_keeps_its_own_keys_working():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle(JOY_LEFT)
        assert ui.indi.jogs[-1] == ("W", 1)
        ui.handle("7")
        assert ui.state.screen == "SPEED_ADJUST" and ui.state.return_screen == "TRACK"
        ui.state.screen = "TRACK"
        ui.handle("9")
        assert ui.state.screen == "IDLE"
    finally: conn.close(); os.unlink(path)


def test_jog_uses_the_current_speed():
    ui, conn, path = make_ui()
    try:
        assert state_module.SPEEDS == tuple(range(1, 10))
        ui.state.screen = "TRACK"; ui.state.speed = 8
        ui.handle("6")
        assert ui.indi.jogs[-1] == ("E", 8)
    finally: conn.close(); os.unlink(path)


def test_speed_screens_display_the_actual_mount_rate():
    ui, conn, path = make_ui()
    try:
        ui.state.speed = 9
        ui._set("SPEED_ADJUST")
        assert ui.display.lines[1] == "Max"

        ui._set("ALIGN_JOG")
        assert "Speed Max" in " ".join(ui.display.lines)
    finally: conn.close(); os.unlink(path)


def test_jog_stays_on_while_held_and_stops_on_release():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("2")
        assert ui.indi.jogs == [("N", 1)]
        for _ in range(5):
            ui.tick()
        assert ui.indi.jog_stops == []
        ui.handle(key_up("2"))
        assert ui.indi.jog_stops == ["N"]
        assert ui.state.jog_ns.direction == ""
    finally: conn.close(); os.unlink(path)


def test_jog_ignores_release_from_a_different_input():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("2")  # keypad starts north
        ui.handle(key_up(ENC_UP))  # joystick also maps to north, but did not start it
        assert ui.indi.jog_stops == []
        assert ui.state.jog_ns.direction == "N"

        ui.handle(key_up("2"))
        assert ui.indi.jog_stops == ["N"]
        assert ui.state.jog_ns.direction == ""
    finally: conn.close(); os.unlink(path)


def test_jog_watchdog_stops_a_stuck_held_key():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("6")
        ui.state.jog_we.started_at = ui._mono() - state_module.JOG_HOLD_TIMEOUT_SECONDS - 1
        ui.tick()
        assert ui.indi.jog_stops == ["E"]
        assert ui.state.jog_we.direction == ""
        ui.handle("6")
        assert len(ui.indi.jogs) == 1
        ui.handle(key_up("6"))
        ui.handle("6")
        assert len(ui.indi.jogs) == 2
    finally: conn.close(); os.unlink(path)


def test_process_teardown_stops_active_jog():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("2")
        ui.stop_motion()
        assert ui.indi.jog_stops == ["N"]
        assert ui.state.jog_ns.direction == ""
    finally: conn.close(); os.unlink(path)


def test_process_teardown_aborts_active_slew():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "SLEW"
        ui.stop_motion()
        assert ui.indi.aborted is True
    finally: conn.close(); os.unlink(path)


def test_failed_jog_start_does_not_safety_abort():
    # Issue #119: a jog() failure means the command never reached the
    # driver, so no motion started -- aborting here would send a real
    # TELESCOPE_ABORT_MOTION that could stop an unrelated slew/track
    # already in progress. A failed *stop* still aborts (see
    # test_failed_jog_stop_attempts_safety_abort below), since a real
    # motion may already be running there.
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("mount stopped responding")
        ui.indi.jog = fail
        ui.state.screen = "TRACK"
        ui.handle("2")
        assert ui.indi.aborted is False
        assert ui.state.jog_ns.direction == ""
    finally: conn.close(); os.unlink(path)


def test_failed_jog_stop_attempts_safety_abort():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("2")
        assert ui.state.jog_ns.direction == "N"

        def fail(*_args): raise ConnectionError("mount stopped responding")
        ui.indi.stop_jog = fail
        ui.handle(key_up("2"))
        assert ui.indi.aborted is True
    finally: conn.close(); os.unlink(path)


def test_mount_busy_flag_tracks_jog_start_and_stop():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TRACK"
        ui.handle("2")
        assert StateRepo(conn).get("mount_busy") == "true"
        ui.handle(key_up("2"))
        assert StateRepo(conn).get("mount_busy") == "false"
    finally: conn.close(); os.unlink(path)


def test_mount_busy_is_cleared_by_teardown_during_slew_and_by_a_fresh_start():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "SLEW"
        ui._refresh_mount_busy()
        assert StateRepo(conn).get("mount_busy") == "true"
        ui.stop_motion()
        assert StateRepo(conn).get("mount_busy") == "false"
        StateRepo(conn).set("mount_busy", "true")  # left behind by a process that died mid-slew
        ui.start()
        assert StateRepo(conn).get("mount_busy") == "false"
    finally: conn.close(); os.unlink(path)


def test_mount_busy_flag_tracks_slew_until_tracking_confirmed():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d")
        ui._begin_slew()
        assert ui.state.screen == "SLEW"
        assert StateRepo(conn).get("mount_busy") == "true"

        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"
        assert StateRepo(conn).get("mount_busy") == "false"
    finally: conn.close(); os.unlink(path)


def test_mount_busy_flag_covers_the_whole_park_slew():
    ui, conn, path = make_ui()
    try:
        ui.state.last_status_at = ui.clock()
        ui._set("PARKING")
        assert StateRepo(conn).get("mount_busy") == "true"

        StateRepo(conn).set("parked", "true")
        ui._poll_parking()
        assert ui.state.screen == "PARKED"
        assert StateRepo(conn).get("mount_busy") == "false"
    finally: conn.close(); os.unlink(path)


def test_failed_goto_start_does_not_safety_abort():
    # Issue #125, same reasoning as test_failed_jog_start_does_not_safety_abort:
    # a goto() failure means the new slew never reached the driver, so no
    # motion has started -- aborting here would send a real
    # TELESCOPE_ABORT_MOTION that could stop an unrelated slew/track already
    # in progress.
    ui, conn, path = make_ui()
    try:
        def fail(*_args): raise ConnectionError("mount stopped responding")
        ui.indi.goto = fail
        ui.state.selected = SearchResult("Moon", ra="1h", dec="+1d")
        ui.state.return_screen = "TRACK"
        ui._begin_slew()
        assert ui.indi.aborted is False
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.return_screen == "TRACK"
    finally: conn.close(); os.unlink(path)


def test_out_of_range_coordinates_never_reach_the_mount():
    ui, conn, path = make_ui()
    try:
        sent = []
        ui.indi.goto = lambda ra, dec: sent.append((ra, dec))
        ui.state.selected = SearchResult("Typo", ra="00:42:44", dec="+410:16:09")
        ui.state.return_screen = "LIST"
        ui._begin_slew()
        assert sent == []
        assert ui.state.screen == "ERROR"
        assert ui.state.error_message == "Invalid RA / Dec"
    finally: conn.close(); os.unlink(path)


def test_scrolling_never_forces_a_full_refresh_mid_burst():
    # A fixed "every Nth scroll is full" cadence used to interrupt
    # otherwise-smooth scrolling with an unwanted full, visibly-flashing
    # refresh mid-burst — removed. Scrolling should stay partial no
    # matter how many consecutive detents happen; only keypad "3" clears
    # ghosting.
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        assert ui.display.partial is False  # screen transitions always get a full refresh

        for _ in range(10):
            ui.handle(ENC_DOWN)
            assert ui.display.partial is True
    finally: conn.close(); os.unlink(path)


def test_tick_never_auto_promotes_scrolling_to_a_full_refresh():
    # An idle flush used to force a full, visibly-flashing refresh shortly
    # after scrolling stopped (even after a single isolated click) —
    # reported on hardware as still interrupting otherwise-smooth
    # scrolling, so it was removed outright. tick() should never turn a
    # pending partial frame into a full one on its own, whether scrolling
    # was a single click or a longer burst; only keypad "3" forces a full
    # refresh now.
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        now = [1000.0]
        ui.clock = lambda: now[0]

        ui.handle(ENC_DOWN)
        ui.handle(ENC_DOWN)
        assert ui.display.partial is True

        now[0] += 10.0
        ui.tick()
        assert ui.display.partial is True  # no auto full refresh, however long idle
    finally: conn.close(); os.unlink(path)


def test_about_screen_shows_the_actual_running_release(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(controller_module, "current_version", lambda: "v1.2.3")
        ui._set("ABOUT")
        assert ui.display.lines[2] == "Firmware v1.2.3"
    finally: conn.close(); os.unlink(path)


def test_about_screen_falls_back_to_dev_outside_an_installed_release(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(controller_module, "current_version", lambda: None)
        ui._set("ABOUT")
        assert ui.display.lines[2] == "Firmware dev"
    finally: conn.close(); os.unlink(path)


def test_keypad_1_and_7_are_encoder_up_down_stand_ins_on_menu():
    # Temporary stopgap while the physical rotary encoder is unreliable —
    # "1"/"7" on the matrix keypad should move the selection exactly like
    # ENC_UP/ENC_DOWN wherever _move() is used.
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        ui.handle("7")
        assert ui.state.index == 1
        ui.handle("1")
        assert ui.state.index == 0
    finally: conn.close(); os.unlink(path)


def test_keypad_7_on_idle_still_opens_speed_adjust_not_navigation():
    # IDLE is the one screen where literal "7" already means something
    # (open SPEED_ADJUST) — that binding must keep winning over the
    # ENC_DOWN stand-in, so "7" there should NOT move the IDLE menu.
    ui, conn, path = make_ui()
    try:
        ui._set("IDLE", 0)
        ui.handle("7")
        assert ui.state.screen == "SPEED_ADJUST"
    finally: conn.close(); os.unlink(path)


def test_speed_adjust_accepts_keypad_1_and_7_like_the_encoder():
    ui, conn, path = make_ui()
    try:
        ui.state.speed = state_module.SPEEDS[1]
        ui._set("SPEED_ADJUST")
        ui.handle("7")
        assert ui.state.speed == state_module.SPEEDS[2]
        ui.handle("1")
        assert ui.state.speed == state_module.SPEEDS[1]
        assert ui.state.screen == "SPEED_ADJUST"
    finally: conn.close(); os.unlink(path)


def test_keypad_1_still_works_as_encoder_up_stand_in_on_idle():
    # "1" has no conflicting binding on IDLE, so it should still navigate
    # the home menu there even though "7" is reserved for speed.
    ui, conn, path = make_ui()
    try:
        ui._set("IDLE", 1)
        ui.handle("1")
        assert ui.state.screen == "IDLE" and ui.state.index == 0
    finally: conn.close(); os.unlink(path)


def test_keypad_5_is_an_encoder_push_stand_in():
    # Same stopgap spirit as "1"/"7": "5" (the keypad's center "OK" key,
    # below the 2/4/6/8 jog directions) should act as ENC_PUSH everywhere
    # except TYPE, where it's still a T9 letter key.
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        ui.handle("5")
        assert ui.state.screen == "TIME_SYNC"  # MENU item 0 selected, same as ENC_PUSH
    finally: conn.close(); os.unlink(path)


def test_keypad_5_still_types_in_smartsearch_not_select():
    ui, conn, path = make_ui()
    try:
        ui._set("TYPE")
        ui.handle("5")
        assert ui.state.text == "m"  # T9 letter entry, not ENC_PUSH's "search"
    finally: conn.close(); os.unlink(path)


def _t9(ui, now, key, presses):
    for _ in range(presses):
        ui.handle(key); now[0] += 0.1  # within the multi-tap window
    now[0] += 1.0  # pause: the next key starts a new character


def test_smartsearch_types_catalog_designations_with_digits_and_spaces():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        _t9(ui, now, "5", 1)  # m
        _t9(ui, now, "3", 4)  # g h i 3
        _t9(ui, now, "1", 4)  # a b c 1
        assert ui.state.text == "m31"

        ui.state.text = ""
        for key, presses in (("5", 2), ("3", 1), ("1", 3), ("0", 2), ("7", 4), ("0", 1), ("0", 1), ("0", 1)):
            _t9(ui, now, key, presses)
        assert ui.state.text == "ngc 7000"
    finally: conn.close(); os.unlink(path)


def test_smartsearch_back_from_results_starts_a_new_letter_not_a_stale_cycle():
    # RESULTS -> TYPE ("9") keeps s.text so the query can be refined, but
    # it must not keep the multi-tap cycle from the typing that happened
    # before the search -- otherwise a same-key press lands inside the
    # preserved text instead of starting a new character (the fresh
    # CATALOG_MENU -> TYPE entry already resets this; this path didn't).
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        ui.handle("1")  # 'a'
        assert ui.state.text == "a"
        ui.state.screen = "RESULTS"
        now[0] += 0.1  # well within the 0.65s multi-tap window
        ui.handle("9")  # back to TYPE
        assert ui.state.screen == "TYPE" and ui.state.text == "a"
        ui.handle("1")  # same key again, still inside that old window
        assert ui.state.text == "aa"  # a new 'a', not a cycle to 'b'
    finally: conn.close(); os.unlink(path)


def test_smartsearch_double_tap_bksp_clears_the_whole_text():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        for key, presses in (("5", 1), ("4", 1), ("1", 1)):  # "m" "j" "a" -> "mja"
            _t9(ui, now, key, presses)
        assert ui.state.text == "mja"

        now[0] += 0.1  # within the quick-repeat window
        ui.handle(BKSP)  # first press: one character, same as ever
        assert ui.state.text == "mj"
        now[0] += 0.1  # still within the window
        ui.handle(BKSP)  # second press within the window: clears everything
        assert ui.state.text == ""
    finally: conn.close(); os.unlink(path)


def test_smartsearch_single_bksp_presses_only_delete_one_character_each():
    # Presses spaced further apart than the quick-repeat window must
    # each remove exactly one character, same as before this existed.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        for key, presses in (("5", 1), ("4", 1), ("1", 1)):  # "mja"
            _t9(ui, now, key, presses)
        assert ui.state.text == "mja"

        now[0] += 1.0  # outside the quick-repeat window every time
        ui.handle(BKSP); assert ui.state.text == "mj"
        now[0] += 1.0
        ui.handle(BKSP); assert ui.state.text == "m"
    finally: conn.close(); os.unlink(path)


def test_smartsearch_bksp_clear_window_does_not_survive_leaving_and_retyping():
    # A double-tap-clear's timing window from a previous SmartSearch
    # session must not carry over into a new one -- otherwise the first
    # BKSP press after retyping could wrongly clear everything instead
    # of removing one character, purely because of when the *previous*
    # session's BKSP press happened to land.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        ui.handle("1")  # 'a'
        now[0] += 0.1
        ui.handle(BKSP)  # sets bksp_at; text back to "" either way (single char)
        ui.handle(FN2)  # cancel out of SmartSearch
        assert ui.state.screen == "CATALOG_MENU"

        ui.handle(ENC_PUSH)  # back into a fresh SmartSearch (index 0)
        assert ui.state.screen == "TYPE" and ui.state.text == ""
        ui.handle("1")  # 'a'
        now[0] += 0.1
        ui.handle("4")  # a different T9 key -- a fresh second character, "aj"
        assert ui.state.text == "aj"

        now[0] += 0.1  # within 0.65s of the *previous session's* stale bksp_at too
        ui.handle(BKSP)
        assert ui.state.text == "a"  # one character removed, not cleared
    finally: conn.close(); os.unlink(path)


def test_smartsearch_bksp_clear_window_does_not_survive_typing_in_between():
    # Codex review on PR #187: delete one character, type a new one, then
    # BKSP again soon after -- that second BKSP is only the second
    # *consecutive* BKSP in spirit, not in fact (a character was typed
    # in between), so it must remove one character, not clear the text.
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui._set("TYPE")
        for key, presses in (("5", 1), ("4", 1)):  # "mj"
            _t9(ui, now, key, presses)
        assert ui.state.text == "mj"

        now[0] += 0.1  # within the quick-repeat window
        ui.handle(BKSP)  # sets bksp_at; "m" remains
        assert ui.state.text == "m"
        now[0] += 0.1
        ui.handle("1")  # types 'a' -- "ma"; must reset the clear window
        assert ui.state.text == "ma"

        now[0] += 0.1  # within 0.65s of the BKSP above, but a character was typed since
        ui.handle(BKSP)
        assert ui.state.text == "m"  # one character removed, not cleared
    finally: conn.close(); os.unlink(path)


def test_keypad_0_still_types_zero_on_a_single_press():
    ui, conn, path = make_ui()
    try:
        ui._set("TYPE")
        ui.handle("0")
        assert ui.state.text == "0"
    finally: conn.close(); os.unlink(path)


def test_keypad_3_forces_a_full_refresh_without_changing_state():
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 2)
        ui.display.partial = True  # pretend the last draw was partial
        ui.handle("3")
        assert ui.state.screen == "MENU" and ui.state.index == 2  # unchanged
        assert ui.display.partial is False  # forced full refresh
    finally: conn.close(); os.unlink(path)


def test_keypad_3_still_types_in_smartsearch_not_force_refresh():
    ui, conn, path = make_ui()
    try:
        ui._set("TYPE")
        ui.handle("3")
        assert ui.state.text == "g"  # T9 letter entry, not a forced refresh
    finally: conn.close(); os.unlink(path)


def test_screen_transitions_are_always_a_full_refresh():
    # Confirmed on hardware: making _set() partial was wrong, especially
    # noticeable going back with "9" — screen transitions (a completely
    # different frame each time) should always be a full refresh.
    ui, conn, path = make_ui()
    try:
        ui._set("IDLE")
        assert ui.display.partial is False
        ui._set("MENU", 0)
        assert ui.display.partial is False
        ui.handle("9")
        assert ui.state.screen == "IDLE" and ui.display.partial is False
    finally: conn.close(); os.unlink(path)


def test_scroll_indicator_set_when_a_menu_does_not_fit_at_a_glance():
    # MENU has more entries than the 5 rows available for them (6
    # visible_rows minus 1 for the title, no footer) — it doesn't fit at
    # a glance, so render() should hand the display a scrollbar (see
    # ControllerUI._visible()'s docstring): (row_start=1, rows, start,
    # total).
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        assert ui.display.scroll == (1, 5, 0, len(MENU_KEYS))
    finally: conn.close(); os.unlink(path)


def test_scroll_indicator_absent_when_a_menu_fits_on_screen():
    # IDLE's HOME menu is only 3 entries with a footer (aligned/not
    # aligned) — 4 rows are available, so everything fits already; no
    # scrollbar should be drawn for it.
    ui, conn, path = make_ui()
    try:
        ui._set("IDLE")
        assert ui.display.scroll is None
    finally: conn.close(); os.unlink(path)


def test_scroll_indicator_tracks_the_current_position_while_scrolling():
    ui, conn, path = make_ui()
    try:
        ui._set("MENU", 0)
        assert ui.display.scroll == (1, 5, 0, len(MENU_KEYS))

        for _ in range(6):
            ui.handle(ENC_DOWN)
        assert ui.state.index == 6
        assert ui.display.scroll == (1, 5, 6, len(MENU_KEYS))  # window scrolled to keep index 6 visible
    finally: conn.close(); os.unlink(path)


def test_refresh_status_skips_a_locked_key_instead_of_crashing(monkeypatch):
    # A transient "database is locked" on one status key must be logged and
    # skipped for that tick, not propagate out of _refresh_status() and crash
    # the whole UI loop (see issue #36 — busy_timeout/WAL already handle the
    # retry at the SQLite level; this is the belt-and-suspenders layer).
    ui, conn, path = make_ui()
    try:
        status = MountStatus(
            connected=True, ra="1:00:00", dec="+10:00:00", alt=45.0, az=90.0,
            tracking=True, aligned=True, parked=False,
        )
        ui.indi.get_status = lambda: status

        real_set = ui.runtime.set
        calls = []

        def flaky_set(key, value):
            calls.append(key)
            if key == "ra":
                raise sqlite3.OperationalError("database is locked")
            real_set(key, value)

        monkeypatch.setattr(ui.runtime, "set", flaky_set)

        ui._refresh_status()  # must not raise

        assert "ra" in calls  # the locked key was attempted
        assert StateRepo(conn).get("ra") is None  # ...but its write was skipped
        assert StateRepo(conn).get("dec") == "+10:00:00"  # other keys still wrote fine
        assert StateRepo(conn).get("indi_connected") == "true"
    finally: conn.close(); os.unlink(path)


def test_refresh_status_clears_indi_connected_once_status_read_fails():
    # get_status() returns None once the driver process has died (its own
    # property reads start failing) -- _refresh_status() must flip
    # indi_connected to false instead of leaving the last successful read
    # in place, or the Status page keeps showing "connected" forever and
    # _poll_mount_connection() never notices anything is wrong.
    ui, conn, path = make_ui()
    try:
        status = MountStatus(
            connected=True, ra="1:00:00", dec="+10:00:00", alt=45.0, az=90.0,
            tracking=True, aligned=True, parked=False,
        )
        ui.indi.get_status = lambda: status
        ui._refresh_status()
        assert StateRepo(conn).get("indi_connected") == "true"

        ui.indi.get_status = lambda: None
        for _ in range(INDI_STATUS_FAILURES_BEFORE_DISCONNECTED - 1):
            ui._refresh_status()
        assert StateRepo(conn).get("indi_connected") == "true", "a transient failed read must not flip it"
        ui._refresh_status()
        assert StateRepo(conn).get("indi_connected") == "false"
    finally: conn.close(); os.unlink(path)


def test_refresh_status_success_resets_the_failure_count():
    ui, conn, path = make_ui()
    try:
        status = MountStatus(
            connected=True, ra="1:00:00", dec="+10:00:00", alt=45.0, az=90.0,
            tracking=True, aligned=True, parked=False,
        )
        ui.indi.get_status = lambda: status
        ui._refresh_status()
        for _ in range(3):
            ui.indi.get_status = lambda: None
            for _ in range(INDI_STATUS_FAILURES_BEFORE_DISCONNECTED - 1):
                ui._refresh_status()
            assert StateRepo(conn).get("indi_connected") == "true", "failures must not carry over a successful read"
            ui.indi.get_status = lambda: status
            ui._refresh_status()
        assert StateRepo(conn).get("indi_connected") == "true"
    finally: conn.close(); os.unlink(path)


def test_slow_status_reads_do_not_run_back_to_back():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        reads = []

        def slow_get_status():
            reads.append(now[0])
            now[0] += 2.5  # indi_getprop waiting out its property timeout
            return None

        ui.indi.get_status = slow_get_status
        ui.tick()
        ui.tick()
        assert len(reads) == 1, "the next read must wait 2s after the slow one finished"
    finally: conn.close(); os.unlink(path)


def test_refresh_status_clears_indi_connected_on_connection_error():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("indi_connected", "true")

        def raising_get_status():
            raise ConnectionError("indiserver unreachable")

        ui.indi.get_status = raising_get_status
        for _ in range(INDI_STATUS_FAILURES_BEFORE_DISCONNECTED):
            ui._refresh_status()
        assert StateRepo(conn).get("indi_connected") == "false"
    finally: conn.close(); os.unlink(path)


def test_refresh_diagnostics_writes_location_and_time_readback():
    ui, conn, path = make_ui()
    try:
        ui.indi.get_diagnostics = lambda: MountDiagnostics(
            latitude=38.17687, longitude=354.53507, elevation=120.0,
            time_utc="2023-11-14T22:13:20", time_offset="0",
        )
        ui._refresh_diagnostics()
        state = StateRepo(conn)
        assert state.get("indi_latitude") == "38.17687"
        assert state.get("indi_longitude") == "354.53507"
        assert state.get("indi_elevation") == "120.0"
        assert state.get("indi_time_utc") == "2023-11-14T22:13:20"
        assert state.get("indi_time_offset") == "0"
    finally: conn.close(); os.unlink(path)


def test_refresh_diagnostics_missing_values_write_as_empty_not_crash():
    ui, conn, path = make_ui()
    try:
        ui.indi.get_diagnostics = lambda: MountDiagnostics(
            latitude=None, longitude=None, elevation=None, time_utc="", time_offset="",
        )
        ui._refresh_diagnostics()  # must not raise
        state = StateRepo(conn)
        assert state.get("indi_latitude") == ""
        assert state.get("indi_time_utc") == ""
    finally: conn.close(); os.unlink(path)


def test_refresh_diagnostics_connection_error_is_swallowed():
    ui, conn, path = make_ui()
    try:
        def raising_get_diagnostics():
            raise ConnectionError("indiserver unreachable")
        ui.indi.get_diagnostics = raising_get_diagnostics
        ui._refresh_diagnostics()  # must not raise
        assert StateRepo(conn).get("indi_latitude") is None
    finally: conn.close(); os.unlink(path)


def test_refresh_diagnostics_poll_marker_advances_even_when_values_are_unchanged(monkeypatch):
    # Codex review on PR #187: the Web UI's Status page used
    # indi_time_utc's own updated_at as "when was this last polled" --
    # but the per-value keys only write (and so only bump their own
    # updated_at) when the value actually changed, so a driver reporting
    # the same TIME_UTC across several successful polls froze that
    # timestamp, making a responsive driver look stalled.
    # diagnostics_polled_at is written unconditionally and must advance
    # on every successful poll regardless.
    ui, conn, path = make_ui()
    try:
        ui.indi.get_diagnostics = lambda: MountDiagnostics(
            latitude=38.0, longitude=354.0, elevation=120.0,
            time_utc="2023-11-14T22:13:20", time_offset="0",
        )
        clock = [1000.0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        ui._refresh_diagnostics()
        state = StateRepo(conn)
        assert state.get_updated_at("diagnostics_polled_at") == 1000.0
        assert state.get_updated_at("indi_time_utc") == 1000.0

        clock[0] = 2000.0
        ui._refresh_diagnostics()  # same diagnostics values as before
        assert state.get_updated_at("diagnostics_polled_at") == 2000.0  # advanced
        assert state.get_updated_at("indi_time_utc") == 1000.0  # unchanged value -- frozen
    finally: conn.close(); os.unlink(path)


def test_tick_polls_diagnostics_on_its_own_slower_cadence():
    ui, conn, path = make_ui()
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]
        calls = []
        ui.indi.get_diagnostics = lambda: (calls.append(now[0]) or MountDiagnostics(
            latitude=None, longitude=None, elevation=None, time_utc="", time_offset="",
        ))
        ui.tick()
        assert len(calls) == 1, "must poll once immediately, same as _refresh_status()"
        now[0] += 2.0
        ui.tick()
        assert len(calls) == 1, "must not poll again before DIAGNOSTICS_POLL_SECONDS has passed"
        now[0] += state_module.DIAGNOSTICS_POLL_SECONDS
        ui.tick()
        assert len(calls) == 2
    finally: conn.close(); os.unlink(path)


def test_debug_logging_setting_raises_and_restores_the_root_logger_level():
    # Settings -> Debug logging (webui/app.py) is a separate process; this
    # one finds out by polling the shared setting, same pattern as
    # _refresh_diagnostics() above.
    root = logging.getLogger()
    original_level = root.level
    root.setLevel(logging.WARNING)  # before make_ui(), which captures _base_log_level at construction
    ui, conn, path = make_ui()
    try:
        assert ui._base_log_level == logging.WARNING
        SettingsRepo(conn).set("debug_logging", "1")
        ui._poll_debug_logging()
        assert root.level == logging.DEBUG

        SettingsRepo(conn).set("debug_logging", "0")
        ui._poll_debug_logging()
        # Restores the level the process actually started at, not a
        # hardcoded INFO that would clobber a more verbose deployment default.
        assert root.level == logging.WARNING
    finally:
        conn.close(); os.unlink(path); root.setLevel(original_level)


def test_tick_polls_debug_logging_on_its_own_slower_cadence():
    ui, conn, path = make_ui()
    root = logging.getLogger()
    original_level = root.level
    root.setLevel(logging.WARNING)
    try:
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]
        ui.state.last_diagnostics_at = now[0]
        SettingsRepo(conn).set("debug_logging", "1")
        ui.tick()
        assert root.level == logging.DEBUG, "must poll once immediately, same as _refresh_diagnostics()"

        root.setLevel(logging.WARNING)
        SettingsRepo(conn).set("debug_logging", "0")
        now[0] += state_module.DEBUG_LOGGING_POLL_SECONDS - 1
        ui.tick()
        assert root.level == logging.WARNING, "no poll yet -- nothing should have changed it anyway"

        SettingsRepo(conn).set("debug_logging", "1")
        now[0] += 1
        ui.tick()
        assert root.level == logging.DEBUG
    finally:
        conn.close(); os.unlink(path); root.setLevel(original_level)


def test_japyscope_event_queued_when_closed_by_next_goto():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"

        now[0] += 120.0  # above the 60s threshold
        # Bypasses _confirm_slew()'s below-horizon WARN gate (irrelevant
        # here, and the sidereal position of a fixed RA/Dec a couple of
        # minutes later isn't worth pinning down) -- this is exactly what
        # _confirm_slew() itself calls once that gate passes.
        ui.state.selected = SearchResult("AG Dra", ra="1h", dec="+1d")
        ui._begin_slew()
        assert ui.state.screen == "SLEW"

        assert ui.events.count() == 1
        row = ui.events.list_batch()[0]
        assert row["object_name"] == "V445Her"
        assert row["ra"] == "1h" and row["dec"] == "+1d"
        assert row["started_at"] == 1002.0
        assert row["ended_at"] == 1122.0
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_below_threshold_is_discarded():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"

        now[0] += 10.0  # below the 60s threshold
        ui.state.selected = SearchResult("AG Dra", ra="1h", dec="+1d")
        ui._begin_slew()

        assert ui.events.count() == 0
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_queued_when_closed_by_park():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"

        now[0] += 90.0
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARKING"
        assert ui.indi.parked is True

        assert ui.events.count() == 1
        row = ui.events.list_batch()[0]
        assert row["object_name"] == "V445Her" and row["ended_at"] == 1092.0
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_auto_closes_after_inactivity_timeout():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"
        assert ui._active_japyscope_event is not None

        now[0] += state_module.JAPYSCOPE_EVENT_INACTIVITY_SECONDS + 1
        ui.tick()

        assert ui._active_japyscope_event is None
        assert ui.events.count() == 1
        assert ui.events.list_batch()[0]["object_name"] == "V445Her"
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_not_started_without_a_selected_object():
    # Guards the (should-be-impossible) case of reaching TRACK with no
    # selected object -- must not crash trying to read obj.name.
    ui, conn, path = make_ui()
    try:
        ui.state.selected = None
        ui._start_japyscope_event()
        assert ui._active_japyscope_event is None
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_closing_twice_is_a_noop():
    ui, conn, path = make_ui()
    try:
        ui._close_japyscope_event()  # nothing open -- must not raise
        assert ui.events.count() == 0
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_opens_on_idle_jog_with_catalog_match():
    # Requested so JapyScope also covers "manually slewed with the jog
    # keys to something", not just a catalog GoTo -- the mount's live
    # position (equinox-of-date) is reverse-matched against the catalog
    # (stored J2000, so precessed forward the same way a GoTo does it).
    ui, conn, path = make_ui()
    try:
        now = [1_700_000_000.0]
        ui.clock = lambda: now[0]

        repo = CatalogRepo(conn)
        catalog_id = repo.create_catalog("Variables")
        repo.add_item(catalog_id, "V445 Her", "18:24:11", "+12:09")

        ra_j2000 = astro.ra_to_degrees("18:24:11")
        dec_j2000 = astro.dec_to_degrees("+12:09")
        ra_eod, dec_eod = astro.precess_j2000_to_date(ra_j2000, dec_j2000, now[0])
        StateRepo(conn).set("ra", str(ra_eod))
        StateRepo(conn).set("dec", str(dec_eod))

        ui.state.screen = "IDLE"
        ui.handle("6")  # jog East
        ui.handle(key_up("6"))

        assert ui._active_japyscope_event is not None
        assert ui._active_japyscope_event.object_name == "V445 Her"
        assert ui.events.count() == 0  # still open, not queued yet
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_opens_unmatched_when_no_catalog_item_is_close():
    # No catalog match within JAPYSCOPE_MATCH_TOLERANCE_DEGREES -- the
    # event still opens (so it isn't silently lost), with a position
    # description standing in for a name Visual Astro's observer can
    # resolve by hand, instead of an empty object_name (which
    # telescope-ingest rejects outright and would drop the event before
    # it ever reached the inbox).
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("ra", "123.0")
        StateRepo(conn).set("dec", "45.0")

        ui.state.screen = "IDLE"
        ui.handle("6")
        ui.handle(key_up("6"))

        event = ui._active_japyscope_event
        assert event is not None
        assert event.object_name == "RA 123.0 Dec 45.0"
        assert event.ra == "123.0" and event.dec == "45.0"
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_from_jog_keeps_fine_tuning_as_one_continuing_event():
    # "Jeden pokračujúci event" -- a further jog nudge while an event is
    # already open (centering on the same target) must not split it into
    # a second event or overwrite its recorded position.
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("ra", "10.0")
        StateRepo(conn).set("dec", "20.0")
        ui.state.screen = "IDLE"
        ui.handle("6"); ui.handle(key_up("6"))
        first_event = ui._active_japyscope_event
        assert first_event is not None

        StateRepo(conn).set("ra", "10.2")  # nudged a bit further
        StateRepo(conn).set("dec", "20.1")
        ui.handle("8"); ui.handle(key_up("8"))

        assert ui._active_japyscope_event is first_event  # unchanged, not replaced
        assert ui._active_japyscope_event.ra == "10.0"  # original position kept
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_from_jog_does_not_disturb_one_already_open_from_a_goto():
    # Same "one continuing event" rule, but fine-tuning from the TRACK
    # screen after a catalog GoTo rather than from IDLE -- must not
    # overwrite the GoTo's own object_name/ra/dec with the jog position.
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"
        goto_event = ui._active_japyscope_event
        assert goto_event is not None and goto_event.object_name == "V445Her"

        StateRepo(conn).set("ra", "99.0")
        StateRepo(conn).set("dec", "-5.0")
        ui.handle("6"); ui.handle(key_up("6"))

        assert ui._active_japyscope_event is goto_event
        assert ui._active_japyscope_event.object_name == "V445Her"
    finally: conn.close(); os.unlink(path)


def test_align_jog_does_not_open_a_japyscope_event():
    # ALIGN_JOG centers a known alignment star to sync on it -- that's
    # not an observation, and must never queue a JapyScope event.
    ui, conn, path = make_ui()
    try:
        star = state_module.STARS[1]
        ui.state.screen = "ALIGN_JOG"
        ui.state.align_star = star; ui.state.jog_target = star.name; ui.state.align_points = 0
        StateRepo(conn).set("ra", "10.0")
        StateRepo(conn).set("dec", "20.0")

        ui.handle("6"); ui.handle(key_up("6"))

        assert ui._active_japyscope_event is None
    finally: conn.close(); os.unlink(path)


def test_t9_multitap_uses_press_time_when_the_loop_was_busy_refreshing():
    # A slow e-ink refresh / INDI status read blocks the loop; the second
    # press of a quick repeat then gets dequeued after the 0.65 s window.
    # It must still cycle the letter, timed by when the key was pressed.
    ui, conn, path = make_ui()
    try:
        ui._set("TYPE")
        ui.clock = lambda: 1000.0
        ui._event_at = 1000.0
        ui.handle("2")
        ui.clock = lambda: 1001.5  # loop was blocked for 1.5 s
        ui._event_at = 1000.3      # but the user pressed again after 0.3 s
        ui.handle("2")
        assert ui.state.text == "e"
    finally:
        conn.close(); os.unlink(path)


def test_timeouts_follow_monotonic_time_not_the_wall_clock(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monotonic_now = [1000.0]
        monkeypatch.setattr(time, "monotonic", lambda: monotonic_now[0])
        ui.state.screen = "TRACK"
        ui.handle("6")
        monotonic_now[0] += state_module.JOG_HOLD_TIMEOUT_SECONDS + 1
        ui.tick()
        assert ui.indi.jog_stops == ["E"]
        assert ui.state.last_status_at == monotonic_now[0]
    finally: conn.close(); os.unlink(path)


def test_first_tick_polls_even_when_uptime_is_below_the_poll_intervals(monkeypatch):
    ui, conn, path = make_ui()
    try:
        monkeypatch.setattr(time, "monotonic", lambda: 1.0)  # controller started right after boot
        calls = []
        monkeypatch.setattr(ui, "_refresh_diagnostics", lambda: calls.append("diagnostics"))
        monkeypatch.setattr(ui, "_poll_debug_logging", lambda: calls.append("debug"))
        ui.tick()
        assert "diagnostics" in calls and "debug" in calls
    finally: conn.close(); os.unlink(path)


def test_japyscope_event_queued_when_the_process_is_torn_down_while_tracking():
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("aligned", "true")
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        now = [1000.0]
        ui.clock = lambda: now[0]
        ui.state.last_status_at = now[0]

        ui._confirm_slew(SearchResult("V445Her", ra="1h", dec="+1d"), "LIST")
        now[0] += 2.0
        ui.tick()
        assert ui.state.screen == "TRACK"

        now[0] += 1200.0  # a 20-minute observation, then power-off or service stop
        ui.stop_motion()

        assert ui._active_japyscope_event is None
        row = ui.events.list_batch()[0]
        assert row["object_name"] == "V445Her" and row["ended_at"] == 2202.0
    finally: conn.close(); os.unlink(path)


def test_teardown_with_a_held_jog_does_not_queue_an_event_it_opened_itself():
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "0")
        ui.state.screen = "TRACK"
        ui.handle("6")
        assert ui._active_japyscope_event is None
        ui.stop_motion()
        assert ui._active_japyscope_event is None
        assert ui.events.count() == 0
    finally: conn.close(); os.unlink(path)


def test_teardown_stops_the_second_jog_axis_even_if_the_first_axis_bookkeeping_raises():
    import sqlite3

    ui, conn, path = make_ui()
    try:
        ui.state.screen = "IDLE"
        ui.handle("2")
        ui.handle("6")  # diagonal: N and E held
        assert ui.state.jog_ns.direction and ui.state.jog_we.direction

        def read_only(*args, **kwargs):
            raise sqlite3.OperationalError("attempt to write a readonly database")

        ui.runtime.set = read_only
        ui.stop_motion()  # must not raise

        assert len(ui.indi.jog_stops) == 2  # both axes were told to stop
    finally: conn.close(); os.unlink(path)


def test_parking_can_be_aborted_with_key_7():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "PARK_CONFIRM"; ui.state.index = 0
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "PARKING"
        assert any("7=abort" in line for line in ui.display.lines)
        ui.handle("9")
        assert ui.state.screen == "PARKING"  # other keys stay ignored
        assert ui.indi.aborted is False
        ui.handle("7")
        assert ui.indi.aborted is True
        assert ui.state.screen == "IDLE"
        assert ui.state.transition_at == 0
    finally: conn.close(); os.unlink(path)


def test_process_teardown_aborts_a_park_in_progress():
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "PARKING"
        ui.stop_motion()
        assert ui.indi.aborted is True
    finally: conn.close(); os.unlink(path)


def test_unset_location_hides_altitudes_and_skips_the_horizon_warning():
    # 0/0 is the untouched default: the driver already treats it as unset,
    # so the UI must not invent altitudes (or "Below horizon") from it.
    ui, conn, path = make_ui()
    try:
        ui.clock = lambda: 1_700_000_000.0
        StateRepo(conn).set("aligned", "true")
        ui.state.screen = "CATALOG_MENU"; ui.state.index = ui.CATALOG.index("Messier"); ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST"
        assert all(item.alt is None for item in ui.state.list_items)
        assert ui._rise_estimate(ui.state.list_items[0]) is None
        ui.state.index = 0; ui.handle(ENC_PUSH)
        assert ui.state.screen == "SLEW"
    finally: conn.close(); os.unlink(path)


def test_location_on_the_equator_or_prime_meridian_still_counts_as_set():
    ui, conn, path = make_ui()
    try:
        ui.clock = lambda: 1_700_000_000.0
        SettingsRepo(conn).set("latitude", "0.0")
        SettingsRepo(conn).set("longitude", "10.0")
        obj = ui._with_live_alt(SearchResult("M31", "00h42m44s", "+41°16′09″", "Galaxy", "builtin"))
        assert obj.alt is not None
    finally: conn.close(); os.unlink(path)


def test_blank_smartsearch_query_does_not_list_the_whole_catalog():
    class Offline:
        def get(self, *args, **kwargs): raise requests.ConnectionError("offline")
    objects = [SearchResult("Vega"), SearchResult("Deneb")]
    for query in ("", " ", "  ", "-"):
        results, _online = SmartSearch(session=Offline()).search(query, objects)
        assert results == []
    ui, conn, path = make_ui()
    try:
        ui.state.screen = "TYPE"; ui.state.text = "  "
        ui.handle(ENC_PUSH)
        assert ui.state.screen == "TYPE"  # nothing to search for yet
    finally: conn.close(); os.unlink(path)


def test_leaving_a_menu_subscreen_keeps_the_cursor_on_its_item():
    # The Menu order is configurable, so the item is not necessarily the first row.
    ui, conn, path = make_ui()
    try:
        for screen, item in (("LOCATION", "menu.location"), ("ABOUT", "menu.about"), ("TIME_SYNC", "menu.time_sync")):
            ui._set(screen)
            ui.handle("9")
            assert ui.state.screen == "MENU"
            assert ui.state.index == ui.menu.index(item), screen
        ui.state.screen = "MENU"; ui.state.index = ui.menu.index("menu.sudo_password"); ui.handle(ENC_PUSH)
        assert ui.state.screen == "SUDO_SET"
        ui.handle(FN2)
        assert ui.state.index == ui.menu.index("menu.sudo_password")
        ui.handle(ENC_PUSH)
        for digit in "1234": ui.handle(digit)
        assert ui.state.screen == "MENU"
        assert ui.state.index == ui.menu.index("menu.sudo_password")
    finally: conn.close(); os.unlink(path)


def test_leaving_a_catalog_list_returns_to_the_row_that_opened_it():
    ui, conn, path = make_ui()
    try:
        repo = CatalogRepo(conn)
        ids = [repo.create_catalog(name) for name in ("A", "B", "C")]
        repo.add_item(ids[2], "V445 Her", "18:24:11", "+12:09")
        ui.state.screen = "CATALOG_MENU"; ui.state.index = ui.CATALOG.index("Messier"); ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST"
        ui.handle("9")
        assert (ui.state.screen, ui.state.index) == ("CATALOG_MENU", ui.CATALOG.index("Messier"))

        ui.state.screen = "CUSTOM_CATALOGS"; ui.state.index = 2; ui.handle(ENC_PUSH)
        assert ui.state.screen == "LIST"
        ui.handle("9")
        assert (ui.state.screen, ui.state.index) == ("CUSTOM_CATALOGS", 2)
        ui.handle("9")
        assert (ui.state.screen, ui.state.index) == ("CATALOG_MENU", 1)
    finally: conn.close(); os.unlink(path)


def test_leaving_a_list_whose_catalog_was_deleted_meanwhile_falls_back_to_the_first_row():
    ui, conn, path = make_ui()
    try:
        repo = CatalogRepo(conn)
        ids = [repo.create_catalog(name) for name in ("A", "B")]
        ui.state.screen = "CUSTOM_CATALOGS"; ui.state.index = 1; ui.handle(ENC_PUSH)
        repo.delete_catalog(ids[1])
        ui.handle("9")
        assert (ui.state.screen, ui.state.index) == ("CUSTOM_CATALOGS", 0)
    finally: conn.close(); os.unlink(path)


def _sesame_result(jradeg):
    class Response:
        text = f"<Sesame><Resolver><oname>X</oname><jradeg>{jradeg}</jradeg><jdedeg>-5.39</jdedeg></Resolver></Sesame>"
        def raise_for_status(self): pass
    class Session:
        def get(self, *args, **kwargs): return Response()
    return SmartSearch(session=Session()).resolve_online("x")


def test_sesame_right_ascension_is_shown_in_hours_not_decimal_degrees():
    # The screens label it "RA", and 83.8221 reads as hours there.
    result = _sesame_result("83.8221")
    assert result.ra == "05h 35m 17s"
    assert astro.ra_to_degrees(result.ra) == pytest.approx(83.8221, abs=0.0025)  # rounded to whole seconds of RA: at most half of 15"
    assert astro.ra_error(result.ra) is None


def test_sesame_right_ascension_rounding_wraps_at_24_hours():
    assert _sesame_result("359.9999").ra == "00h 00m 00s"


def test_a_sesame_right_ascension_that_is_not_a_number_is_kept_as_received():
    assert _sesame_result("abc").ra == "abc"
