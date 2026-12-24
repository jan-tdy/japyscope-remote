"""Controller fixes from the 2026-12-24 bug hunt (#381-#389)."""
import os

from firmware.ui import SearchResult
from firmware.ui import state as state_module
from shared.db import SettingsRepo, StateRepo
from tests.test_ui import Indi, make_ui


def _cleanup(conn, path):
    conn.close()
    os.unlink(path)


def test_indi_polls_are_skipped_while_a_jog_key_is_held():
    # #381: a blocking poll would delay the key release and the mount keeps slewing.
    ui, conn, path = make_ui()
    try:
        calls = []

        class CountingIndi(Indi):
            def get_status(self):
                calls.append("status")
                return super().get_status()

            def get_diagnostics(self):
                calls.append("diagnostics")
                return super().get_diagnostics()

        ui.indi = CountingIndi()
        ui.state.screen = "IDLE"
        ui.state.jog_ns.direction = "N"
        ui.state.jog_ns.started_at = ui._mono()
        ui.tick()
        assert calls == []
        ui.state.jog_ns.direction = None
        ui.tick()
        assert "status" in calls
    finally:
        _cleanup(conn, path)


def test_wake_does_not_reuse_an_access_code_the_web_login_already_consumed():
    # #382
    ui, conn, path = make_ui()
    try:
        ui.state.access_code = "654321"
        ui.state.access_expires = ui.clock() + 500
        ui.codes.issue("654321", 500)
        assert ui.codes.consume("654321")
        ui._mint_or_reuse_access_code()
        assert ui.state.access_code != "654321"
        assert ui.codes.is_valid(ui.state.access_code)
    finally:
        _cleanup(conn, path)


def test_a_failed_update_is_shown_and_kept_for_the_web_ui():
    # #383
    ui, conn, path = make_ui()
    try:
        state = StateRepo(conn)
        state.set("update_status", "running")
        state.set("update_phase", "downloading")
        ui.state.screen = "IDLE"
        ui.tick()
        assert ui.state.screen == "UPDATE_STATUS"
        state.set("update_status", "failed")
        state.set("update_error", "OTA-002 release checksum verification failed")
        ui.tick()
        assert ui.state.screen == "DEV_MESSAGE"
        assert ui.state.dev_message[0] == "Update failed"
        assert state.get("update_error") == "OTA-002 release checksum verification failed"
        assert ui.state.return_screen == "IDLE"
    finally:
        _cleanup(conn, path)


def test_slew_warning_uses_the_altitude_now_not_the_one_from_when_the_list_opened():
    # #385: a stale +29 deg on a target that can never rise at this latitude
    ui, conn, path = make_ui()
    try:
        settings = SettingsRepo(conn)
        settings.set("latitude", "48.0")
        settings.set("longitude", "17.0")
        StateRepo(conn).set("aligned", "true")
        ui._confirm_slew(SearchResult("Far south", ra="12h", dec="-80d", alt=29.0), "LIST")
        assert ui.state.screen == "WARN"
        assert ui.state.selected.alt < 0
    finally:
        _cleanup(conn, path)


def test_warn_back_returns_to_the_same_list_row():
    # #389
    ui, conn, path = make_ui()
    try:
        items = [SearchResult(f"o{i}", ra="1h", dec="+1d") for i in range(10)]
        ui.state.list_items = items
        ui._set("LIST", 5)
        ui._confirm_slew(items[5], "LIST")  # not aligned: WARN
        assert ui.state.screen == "WARN"
        ui.handle("9")
        assert (ui.state.screen, ui.state.index) == ("LIST", 5)
    finally:
        _cleanup(conn, path)


def test_no_japyscope_event_is_opened_for_a_jog_while_parked():
    # #386
    ui, conn, path = make_ui()
    try:
        StateRepo(conn).set("parked", "true")
        ui._start_japyscope_event_from_jog()
        assert ui._active_japyscope_event is None
        StateRepo(conn).set("parked", "false")
        ui._start_japyscope_event_from_jog()
        assert ui._active_japyscope_event is not None
    finally:
        _cleanup(conn, path)


def test_japyscope_event_duration_ignores_a_stepped_wall_clock():
    # #387: the first NTP sync steps the clock of a Pi without RTC by hours.
    ui, conn, path = make_ui()
    try:
        SettingsRepo(conn).set("japyscope_min_duration_seconds", "60")
        wall, mono = [1000.0], [50.0]
        ui.clock = lambda: wall[0]
        ui._mono = lambda: mono[0]
        ui._start_japyscope_event_from_jog()
        wall[0] += 7200.0  # NTP step
        mono[0] += 100.0
        ui._poll_japyscope_event_timeout()
        assert ui._active_japyscope_event is not None  # a step is not 'inactivity'
        ui._close_japyscope_event()
        row = ui.events.list_batch()[0]
        assert row["started_at"] == 1000.0
        assert row["ended_at"] - row["started_at"] == 100.0
    finally:
        _cleanup(conn, path)


def test_japyscope_event_times_out_on_monotonic_time():
    ui, conn, path = make_ui()
    try:
        wall, mono = [1000.0], [50.0]
        ui.clock = lambda: wall[0]
        ui._mono = lambda: mono[0]
        ui._start_japyscope_event_from_jog()
        mono[0] += state_module.JAPYSCOPE_EVENT_INACTIVITY_SECONDS + 1
        ui._poll_japyscope_event_timeout()
        assert ui._active_japyscope_event is None
    finally:
        _cleanup(conn, path)


def test_online_search_gives_up_after_its_overall_deadline():
    # #384: DNS and a trickling server are not covered by requests' own timeout.
    import threading
    import time

    from firmware.ui import SmartSearch

    release = threading.Event()

    class Hanging:
        def get(self, url, timeout=None):
            release.wait(10)

    started = time.monotonic()
    try:
        results, online = SmartSearch(timeout=0.2, session=Hanging()).search("vega", [SearchResult("Vega")])
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert [r.name for r in results] == ["Vega"] and online is False
