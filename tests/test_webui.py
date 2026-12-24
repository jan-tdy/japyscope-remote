import io
import logging
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import requests

from firmware.ui.search import SearchResult, SmartSearch
from shared.db import AccessCodeRepo, CatalogRepo, SettingsRepo, StateRepo, TelescopePairingRepo, db_session
from shared.visual_astro import PairFetchResult, PairInitResult, VisualAstroClient
from webui.app import create_app
from webui.security import ANDROID_API_HEADER, ANDROID_API_HEADER_VALUE


def test_gen_code_cli_requires_dev_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("JAPYSCOPE_DEV_MODE", raising=False)
    app = create_app(str(tmp_path / "web.db"))
    result = app.test_cli_runner().invoke(args=["gen-code"])
    assert result.exit_code != 0  # command doesn't exist without dev mode


def test_gen_code_cli_issues_a_working_code(tmp_path, monkeypatch):
    monkeypatch.setenv("JAPYSCOPE_DEV_MODE", "1")
    db_path = str(tmp_path / "web.db")
    app = create_app(db_path)
    result = app.test_cli_runner().invoke(args=["gen-code"])
    assert result.exit_code == 0
    match = re.search(r"access code: (\d{6})", result.output)
    assert match, result.output
    with db_session(db_path) as conn:
        assert AccessCodeRepo(conn).is_valid(match.group(1))


def authenticated_client(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=lambda *_: None)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    response = client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    assert response.status_code == 302
    return client, db_path


def csrf(client):
    with client.session_transaction() as session: return session["csrf_token"]


def test_status_live_view_is_opt_in(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.get("/status")
    assert b"Start live view" in response.data
    assert b'http-equiv="refresh"' not in response.data
    response = client.post("/status", data={"csrf_token": csrf(client), "action": "start"}, follow_redirects=True)
    assert b"Stop live view" in response.data
    assert b'http-equiv="refresh"' in response.data


def test_app_mode_class_only_set_for_android_wrapper_user_agent(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.get("/status")
    assert b'class="app-mode"' not in response.data
    response = client.get("/status", headers={"User-Agent": "Mozilla/5.0 JapyScopeApp/1.0"})
    assert b'class="app-mode"' in response.data


def test_health_check_does_not_require_login(tmp_path):
    app = create_app(str(tmp_path / "health.db")); app.config.update(TESTING=True)
    response = app.test_client().get("/healthz")
    assert response.status_code == 200 and response.json == {"status": "ok"}


def test_multi_catalog_create_and_item_add(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    client.post("/catalog/create", data={"csrf_token": csrf(client), "name": "Variables"})
    with db_session(db_path) as conn: catalog_id = CatalogRepo(conn).list_catalogs()[0]["id"]
    client.post(f"/catalog/{catalog_id}/items", data={"csrf_token": csrf(client), "name": "V445 Her", "ra": "18:24"})
    response = client.get("/catalog")
    assert b"Variables" in response.data and b"V445 Her" in response.data


def test_catalog_item_name_cannot_break_out_of_the_delete_confirm_handler(tmp_path):
    from html.parser import HTMLParser

    class Handlers(HTMLParser):
        def __init__(self):
            super().__init__(); self.onsubmit = []
        def handle_starttag(self, tag, attrs):
            self.onsubmit += [value for name, value in attrs if name == "onsubmit"]

    client, db_path = authenticated_client(tmp_path)
    client.post("/catalog/create", data={"csrf_token": csrf(client), "name": "Variables"})
    with db_session(db_path) as conn: catalog_id = CatalogRepo(conn).list_catalogs()[0]["id"]
    name = "x');alert(document.domain);//"
    client.post(f"/catalog/{catalog_id}/items", data={"csrf_token": csrf(client), "name": name, "ra": "18:24"})
    parser = Handlers()
    parser.feed(client.get("/catalog").get_data(as_text=True))
    item_handler = [value for value in parser.onsubmit if "alert" in value]
    assert len(item_handler) == 1
    assert item_handler[0].startswith('return confirm("Delete x') and item_handler[0].endswith('?")')
    assert "');alert" not in item_handler[0] and '"' not in item_handler[0][len('return confirm("'):-2]


def test_catalog_lookup_fills_ra_dec(tmp_path, monkeypatch):
    monkeypatch.setattr(
        SmartSearch, "resolve_online",
        lambda self, query: SearchResult(name="M31", ra="10.6847", dec="41.269", type="G", source="sesame"),
    )
    client, _ = authenticated_client(tmp_path)
    response = client.get("/catalog/lookup?name=M31")
    assert response.get_json() == {"name": "M31", "ra": "10.6847", "dec": "41.269", "type": "G"}


def test_catalog_lookup_reports_no_match(tmp_path, monkeypatch):
    monkeypatch.setattr(SmartSearch, "resolve_online", lambda self, query: None)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/catalog/lookup?name=not-a-real-object")
    assert response.status_code == 404
    assert "No match found" in response.get_json()["error"]


def test_catalog_lookup_reports_network_failure(tmp_path, monkeypatch):
    def raise_offline(self, query):
        raise requests.ConnectionError("offline")
    monkeypatch.setattr(SmartSearch, "resolve_online", raise_offline)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/catalog/lookup?name=M31")
    assert response.status_code == 502
    assert "Online lookup failed" in response.get_json()["error"]


def test_catalog_lookup_requires_a_name(tmp_path):
    client, _ = authenticated_client(tmp_path)
    assert client.get("/catalog/lookup?name=").status_code == 400


def test_duplicate_catalog_rename_returns_message(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        repo = CatalogRepo(conn); first = repo.create_catalog("First"); repo.create_catalog("Second")
    response = client.post(
        f"/catalog/{first}/rename",
        data={"csrf_token": csrf(client), "name": "Second"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"already exists" in response.data


def test_invalid_csv_import_is_atomic(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn: catalog_id = CatalogRepo(conn).create_catalog("Import")
    response = client.post(
        f"/catalog/{catalog_id}/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(b"name,ra\nValid,12:00\nBad,1,2,3,4,5\n"), "objects.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    with db_session(db_path) as conn: assert CatalogRepo(conn).list_items(catalog_id) == []


def test_malformed_csv_import_is_atomic(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn: catalog_id = CatalogRepo(conn).create_catalog("Import")
    response = client.post(
        f"/catalog/{catalog_id}/import",
        data={
            "csrf_token": csrf(client),
            "file": (io.BytesIO(b'name,ra\nValid,12:00\n"unterminated\n'), "objects.csv"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    with db_session(db_path) as conn: assert CatalogRepo(conn).list_items(catalog_id) == []


def test_setup_requires_csrf(tmp_path):
    configured = []
    app = create_app(
        str(tmp_path / "setup.db"),
        wifi_configurator=lambda ssid, password: configured.append((ssid, password)),
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    assert client.post("/setup", data={"ssid": "Home", "password": "password"}).status_code == 400
    client.get("/setup")
    response = client.post(
        "/setup",
        data={"csrf_token": csrf(client), "ssid": "Home", "password": "password"},
    )
    assert response.status_code == 200
    assert configured == [("Home", "password")]


def test_login_requires_csrf(tmp_path):
    app = create_app(str(tmp_path / "csrf.db"))
    app.config.update(TESTING=True)
    client = app.test_client()
    response = client.post("/", data={"code": "123456"})
    assert response.status_code == 400


def test_login_session_survives_browser_restart(tmp_path):
    from datetime import timedelta

    client, _ = authenticated_client(tmp_path)
    with client.session_transaction() as session:
        assert session.permanent is True
    set_cookie = client.get_cookie("session")
    assert set_cookie is not None and set_cookie.expires is not None, "cookie must outlive the browser session"
    assert client.application.config["PERMANENT_SESSION_LIFETIME"] >= timedelta(days=1)


def test_login_locks_after_five_failures(tmp_path):
    app = create_app(str(tmp_path / "lock.db"))
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    token = csrf(client)
    for _ in range(4): assert client.post("/", data={"code": "000000", "csrf_token": token}).status_code == 401
    assert client.post("/", data={"code": "000000", "csrf_token": token}).status_code == 429


def test_login_page_requests_access_code_wake_once_per_ten_minutes(tmp_path, monkeypatch):
    db_path = str(tmp_path / "wake.db")
    app = create_app(db_path)
    app.config.update(TESTING=True)
    client = app.test_client()

    now = [1_000_000.0]
    monkeypatch.setattr("webui.sysinfo.time.time", lambda: now[0])

    client.get("/"); client.get("/"); client.get("/")
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") == str(now[0])

    now[0] += 599  # still inside the 10-minute window
    client.get("/")
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") == "1000000.0"

    now[0] += 2  # window has now elapsed
    client.get("/")
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") == str(now[0])


def test_login_page_does_not_wake_access_code_once_authenticated(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        StateRepo(conn).delete("wake_access_code")
    client.get("/")
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") is None


def test_api_session_requests_access_code_wake_when_unauthenticated(tmp_path):
    db_path = str(tmp_path / "api_wake.db")
    app = create_app(db_path)
    app.config.update(TESTING=True)
    client = app.test_client()
    response = client.get("/api/v1/session")
    assert response.json == {"authenticated": False}
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") is not None


def test_api_session_does_not_wake_access_code_once_authenticated(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        StateRepo(conn).delete("wake_access_code")
    response = client.get("/api/v1/session")
    assert response.json == {"authenticated": True}
    with db_session(db_path) as conn:
        assert StateRepo(conn).get("wake_access_code") is None


def test_parse_journal_entries_keeps_raw_multiline_text_and_levels():
    from webui.journal import parse_journal_entries

    sample = (
        "Sep 20 12:00:01 pi japyscope-app[42]: ERROR: mount disconnected\n"
        "  retrying connection\n"
        "2026-09-20T12:00:02+00:00 pi japyscope-webui[9]: priority=4 slow request"
    )
    entries = parse_journal_entries(sample)

    assert [entry["level"] for entry in entries] == ["error", "warning"]
    assert [entry["unit"] for entry in entries] == ["japyscope-app", "japyscope-webui"]
    assert entries[0]["message"] == "mount disconnected"
    assert entries[0]["details"] == "  retrying connection"
    assert "\n".join(entry["raw"] for entry in entries) == sample


def test_parse_journal_entries_keeps_a_leading_level_word_that_is_message_text():
    from webui.journal import parse_journal_entries

    sample = (
        "Sep 20 12:00:01 pi japyscope-app[42]: Error handling request failed\n"
        "Sep 20 12:00:02 pi japyscope-app[42]: Warning level reached 90%\n"
        "Sep 20 12:00:03 pi japyscope-app[42]: [warning] disk almost full"
    )
    entries = parse_journal_entries(sample)

    assert [entry["message"] for entry in entries] == [
        "Error handling request failed", "Warning level reached 90%", "disk almost full",
    ]
    assert [entry["level"] for entry in entries] == ["error", "warning", "warning"]


def test_diagnostics_page_renders_logs_or_fallback(tmp_path, monkeypatch):
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics?unit=app&lines=50")
    assert response.status_code == 200
    assert b"Diagnostics" in response.data
    assert b"journal" in response.data.lower()


def test_diagnostics_reports_real_failure_instead_of_lying(tmp_path, monkeypatch):
    from webui import journal as app_module

    def fake_run(command, **kwargs):
        if command[0] == "sudo":
            return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="sudo: a password is required\n")
        return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="Failed to open system journal: Permission denied\n")

    monkeypatch.setattr(app_module.subprocess, "run", fake_run)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics?unit=app&lines=50")
    assert response.status_code == 200
    assert b"Log retrieval failed" in response.data
    assert b"password is required" in response.data


def test_collect_journal_keeps_multi_line_entries_together_when_reversing(monkeypatch):
    from webui import journal as app_module

    newest_first = (
        "Sep 20 12:00:03 pi japyscope-app[1]: third\n"
        "Sep 20 12:00:02 pi japyscope-app[1]: second, part 1\n"
        "                                     (1/3)\n"
        "                                     (2/3)\n"
        "Sep 20 12:00:01 pi japyscope-app[1]: first\n"
    )
    monkeypatch.setattr(
        app_module.subprocess, "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, returncode=0, stdout=newest_first, stderr=""),
    )
    log_text, failure = app_module.collect_journal(["japyscope-app"], 50)
    assert failure == ""
    assert [line.strip() for line in log_text.splitlines()] == [
        "Sep 20 12:00:01 pi japyscope-app[1]: first",
        "Sep 20 12:00:02 pi japyscope-app[1]: second, part 1",
        "(1/3)",
        "(2/3)",
        "Sep 20 12:00:03 pi japyscope-app[1]: third",
    ]


def test_diagnostics_requests_reverse_order_and_displays_oldest_first(tmp_path, monkeypatch):
    # journalctl's -n combined with multiple -u filters is unreliable on
    # some systemd versions and can return the OLDEST N matches instead of
    # the newest N. --reverse forces a tail-anchored seek (guaranteed
    # newest N); the app then flips the lines back to the usual
    # oldest-on-top reading order.
    from webui import journal as app_module

    def fake_run(command, **kwargs):
        assert "--reverse" in command
        return subprocess.CompletedProcess(
            command,
            returncode=0,
            stdout=(
                "Sep 20 12:00:03 pi japyscope-app[1]: third\n"
                "Sep 20 12:00:02 pi japyscope-app[1]: second\n"
                "Sep 20 12:00:01 pi japyscope-app[1]: first\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(app_module.subprocess, "run", fake_run)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics?unit=app&lines=50")
    body = response.data.decode("utf-8")
    # The raw log (id="log-output") keeps the usual oldest-on-top order.
    raw_log = body[body.index('id="log-output"'):]
    assert raw_log.index("first") < raw_log.index("second") < raw_log.index("third")


def test_diagnostics_structured_entries_show_newest_first(tmp_path, monkeypatch):
    # Unlike the raw log above, the structured/clickable entry list reads
    # newest-first -- the most recent event is what someone checking
    # Diagnostics almost always wants first, without scrolling.
    from webui import journal as app_module

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            command,
            returncode=0,
            stdout=(
                "Sep 20 12:00:03 pi japyscope-app[1]: third\n"
                "Sep 20 12:00:02 pi japyscope-app[1]: second\n"
                "Sep 20 12:00:01 pi japyscope-app[1]: first\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(app_module.subprocess, "run", fake_run)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics?unit=app&lines=50")
    body = response.data.decode("utf-8")
    structured = body[body.index('id="structured-logs"'):body.index('id="log-output"')]
    assert structured.index("third") < structured.index("second") < structured.index("first")


def test_diagnostics_page_has_a_follow_toggle_for_the_raw_log(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/diagnostics").get_data(as_text=True)
    assert 'id="follow-toggle"' in page
    assert "diagnosticsFollow" in page  # persisted across reloads


def test_diagnostics_follow_toggle_actually_polls_for_new_log_lines(tmp_path, monkeypatch):
    # Codex review on PR #187: Follow originally only scrolled whatever
    # was already rendered -- it never asked the server for anything new,
    # so it wasn't really "tail -f". The fix re-fetches this same page's
    # URL on an interval; this can't drive the browser's JS from here, but
    # it proves what that fetch would see: a later GET of the same route,
    # once the journal has moved on, returns the newer lines rather than
    # a cached copy -- which is what the poll depends on to ever show
    # anything new. It also checks the page actually ships the polling
    # logic, not just the checkbox.
    from webui import journal as app_module

    responses = [
        "Sep 20 12:00:01 pi japyscope-app[1]: first\n",
        "Sep 20 12:00:01 pi japyscope-app[1]: first\n"
        "Sep 20 12:00:02 pi japyscope-app[1]: second\n",
    ]

    def fake_run(command, **kwargs):
        # Every page render also shells out to vcgencmd for the sidebar's
        # CPU temperature (common_template_values()'s telemetry) -- only
        # the journalctl calls should draw from `responses`.
        if "journalctl" not in command:
            return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="")
        return subprocess.CompletedProcess(command, returncode=0, stdout=responses.pop(0), stderr="")

    monkeypatch.setattr(app_module.subprocess, "run", fake_run)
    client, _ = authenticated_client(tmp_path)

    page = client.get("/diagnostics").get_data(as_text=True)
    assert "pollForNewLogLines" in page and "FOLLOW_POLL_MS" in page
    assert "second" not in page[page.index('id="log-output"'):]

    polled = client.get("/diagnostics").get_data(as_text=True)
    assert "second" in polled[polled.index('id="log-output"'):]


def test_diagnostics_uses_sudo_fallback_output(tmp_path, monkeypatch):
    from webui import journal as app_module

    def fake_run(command, **kwargs):
        if command[0] == "sudo":
            return subprocess.CompletedProcess(
                command, returncode=0, stdout="Sep 20 12:00:00 pi japyscope-app[1]: started\n", stderr=""
            )
        return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="Failed to open system journal: Permission denied\n")

    monkeypatch.setattr(app_module.subprocess, "run", fake_run)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics?unit=app&lines=50")
    assert response.status_code == 200
    assert b"japyscope-app[1]: started" in response.data
    assert b"No log entries found" not in response.data


def test_catalog_import_template_download(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.get("/catalog/import-template")
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert "attachment" in response.headers["Content-Disposition"]
    assert response.data.decode("utf-8").splitlines()[0] == "name,ra,dec,type,note"


def test_catalog_export_round_trips_with_import(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        repo = CatalogRepo(conn)
        catalog_id = repo.create_catalog("Messier")
        repo.add_item(catalog_id, "M31", "00:42:44", "+41:16:09", "Galaxy", "Andromeda Galaxy")
        repo.add_item(catalog_id, "M42", "05:35:17", "-05:23:28", "Nebula", "Orion Nebula")

    response = client.get(f"/catalog/{catalog_id}/export")
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert 'filename="Messier.csv"' in response.headers["Content-Disposition"]
    rows = response.data.decode("utf-8").splitlines()
    assert rows[0] == "name,ra,dec,type,note"
    assert rows[1] == "M31,00:42:44,+41:16:09,Galaxy,Andromeda Galaxy"
    assert rows[2] == "M42,05:35:17,-05:23:28,Nebula,Orion Nebula"

    # Re-importing the export into a fresh catalog must reproduce the same items.
    with db_session(db_path) as conn:
        second_id = CatalogRepo(conn).create_catalog("Messier copy")
    import_response = client.post(
        f"/catalog/{second_id}/import",
        data={"csrf_token": csrf(client), "file": (io.BytesIO(response.data), "export.csv")},
        content_type="multipart/form-data",
    )
    assert import_response.status_code == 302
    with db_session(db_path) as conn:
        items = CatalogRepo(conn).list_items(second_id)
    assert [item["name"] for item in items] == ["M31", "M42"]


def test_catalog_export_unknown_catalog_404s(tmp_path):
    client, _ = authenticated_client(tmp_path)
    assert client.get("/catalog/999/export").status_code == 404


def test_catalog_import_without_merge_still_duplicates_by_default(tmp_path):
    # The default must not change for anyone who doesn't ask for merge behavior.
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Import")
        CatalogRepo(conn).add_item(catalog_id, "M31", "00:42:00", "+41:00:00")
    client.post(
        f"/catalog/{catalog_id}/import",
        data={"csrf_token": csrf(client), "file": (io.BytesIO(b"name,ra,dec\nM31,00:42:44,+41:16:09\n"), "objects.csv")},
        content_type="multipart/form-data",
    )
    with db_session(db_path) as conn:
        names = [item["name"] for item in CatalogRepo(conn).list_items(catalog_id)]
    assert names == ["M31", "M31"]


def test_catalog_import_merge_updates_existing_items_by_name_instead_of_duplicating(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Import")
        CatalogRepo(conn).add_item(catalog_id, "M31", "00:00:00", "+00:00:00", note="stale")
    response = client.post(
        f"/catalog/{catalog_id}/import",
        data={
            "csrf_token": csrf(client),
            "merge": "1",
            "file": (io.BytesIO(b"name,ra,dec,type,note\nM31,00:42:44,+41:16:09,Galaxy,fresh\nM42,05:35:17,-05:23:28,Nebula,new\n"), "objects.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Imported 1 new object" in response.data and b"updated 1 existing" in response.data
    with db_session(db_path) as conn:
        items = {item["name"]: item for item in CatalogRepo(conn).list_items(catalog_id)}
    assert set(items) == {"M31", "M42"}
    assert items["M31"]["ra"] == "00:42:44" and items["M31"]["note"] == "fresh"
    assert items["M42"]["ra"] == "05:35:17"


def test_api_catalog_import_merge_reports_inserted_and_updated_counts(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Import")
        CatalogRepo(conn).add_item(catalog_id, "M31", "00:00:00", "+00:00:00")
    response = client.post(
        f"/api/v1/catalog/{catalog_id}/import",
        data={
            "merge": "1",
            "file": (io.BytesIO(b"name,ra,dec\nM31,00:42:44,+41:16:09\nM42,05:35:17,-05:23:28\n"), "objects.csv"),
        },
        content_type="multipart/form-data",
        headers={ANDROID_API_HEADER: ANDROID_API_HEADER_VALUE},
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "inserted": 1, "updated": 1}


def test_catalog_export_sanitizes_the_filename(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog('we"ird/na\r\nme')
    response = client.get(f"/catalog/{catalog_id}/export")
    assert response.status_code == 200
    disposition = response.headers["Content-Disposition"]
    assert "\r" not in disposition and "\n" not in disposition and '\\"' not in disposition
    assert 'filename="we_ird_na_me.csv"' in disposition


def test_system_update_action_starts_update_service(tmp_path):
    triggered = []
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=triggered.append)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system", data={"csrf_token": csrf(client), "action": "update-now"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert triggered == [["sudo", "systemctl", "start", "japyscope-update-now.service"]]


def test_system_wifi_page_shows_configured_ssids(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn:
        AccessCodeRepo(conn).issue("123456", 60)
        SettingsRepo(conn).set("wifi_ssid", "HomeNet")
        SettingsRepo(conn).set("wifi_ssid_secondary", "FieldHotspot")
        SettingsRepo(conn).set("wifi_active_slot", "secondary")
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=lambda *_: None)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.get("/system")
    assert response.status_code == 200
    body = response.data.decode("utf-8")
    assert "HomeNet" in body and "FieldHotspot" in body


def test_system_configure_secondary_wifi_saves_without_connecting(tmp_path):
    configured = []
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(
        db_path,
        wifi_configurator=lambda ssid, password, slot: configured.append((ssid, password, slot)),
        action_runner=lambda *_: None,
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system",
        data={
            "csrf_token": csrf(client),
            "action": "configure-wifi-secondary",
            "ssid": "FieldHotspot",
            "password": "password123",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert configured == [("FieldHotspot", "password123", "secondary")]
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        assert repo.get("wifi_ssid_secondary") == "FieldHotspot"
        # Saving never connects on its own — activating it is a separate,
        # explicit Dev Tools step (code 5001), not a side effect of saving.
        assert repo.get("wifi_active_slot") is None


def test_system_configure_secondary_wifi_validates_password_length(tmp_path):
    configured = []
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(
        db_path,
        wifi_configurator=lambda ssid, password, slot: configured.append((ssid, password, slot)),
        action_runner=lambda *_: None,
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system",
        data={
            "csrf_token": csrf(client),
            "action": "configure-wifi-secondary",
            "ssid": "FieldHotspot",
            "password": "short",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert configured == []
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("wifi_ssid_secondary") is None


def test_secondary_wifi_password_longer_than_63_characters_is_rejected(tmp_path):
    # install/wifi-config.sh rejects it, which used to surface as a generic failure.
    configured = []
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(
        db_path,
        wifi_configurator=lambda ssid, password, slot="primary": configured.append((ssid, password, slot)),
        action_runner=lambda *_: None,
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    too_long = "p" * 64
    page = client.post("/system", data={
        "csrf_token": csrf(client), "action": "configure-wifi-secondary", "ssid": "Field", "password": too_long,
    }, follow_redirects=True)
    assert "8 to 63 characters" in page.get_data(as_text=True)
    api = client.post("/api/v1/system", json={"action": "configure-wifi-secondary", "ssid": "Field", "password": too_long},
                      headers=API_HEADERS)
    assert api.status_code == 400
    assert configured == []
    client.post("/api/v1/system", json={"action": "configure-wifi-secondary", "ssid": "Field", "password": "p" * 63},
                headers=API_HEADERS)
    assert configured == [("Field", "p" * 63, "secondary")]


def test_setup_rejects_a_wifi_password_longer_than_63_characters(tmp_path):
    configured = []
    app = create_app(
        str(tmp_path / "setup.db"),
        wifi_configurator=lambda ssid, password: configured.append((ssid, password)),
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/setup")
    response = client.post("/setup", data={"csrf_token": csrf(client), "ssid": "Home", "password": "p" * 64})
    assert "8 to 63 characters" in response.get_data(as_text=True)
    assert configured == []


def test_api_upload_over_the_limit_answers_json_413(tmp_path):
    client, _ = authenticated_client(tmp_path)
    created = client.post("/api/v1/catalog", json={"name": "Big"}, headers=API_HEADERS).get_json()
    catalog_id = created["id"] if "id" in created else created["catalog"]["id"]
    big = b"Name,RA,Dec\n" + b"x" * 1_100_000
    response = client.post(
        f"/api/v1/catalog/{catalog_id}/import",
        data={"file": (io.BytesIO(big), "big.csv")},
        headers=API_HEADERS, content_type="multipart/form-data",
    )
    assert response.status_code == 413
    assert response.is_json and "too large" in response.get_json()["error"].lower()


def test_api_settings_accepts_truthy_strings_and_rejects_unknown_toggle_values(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    assert client.post("/api/v1/settings", json={"debug_logging": "true"}, headers=API_HEADERS).status_code == 200
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("debug_logging") == "1"
    assert client.post("/api/v1/settings", json={"debug_logging": "off"}, headers=API_HEADERS).status_code == 200
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("debug_logging") == "0"
    client.post("/api/v1/settings", json={"debug_logging": True}, headers=API_HEADERS)
    response = client.post("/api/v1/settings", json={"debug_logging": "banana"}, headers=API_HEADERS)
    assert response.status_code == 400
    assert "debug_logging" in response.get_json()["errors"][0]
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("debug_logging") == "1"  # untouched


def test_api_does_not_store_json_null_or_containers_as_text(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    for bad in (None, ["a"], {"a": 1}, True):
        response = client.post("/api/v1/catalog", json={"name": bad}, headers=API_HEADERS)
        assert response.status_code == 400, bad
    created = client.post("/api/v1/catalog", json={"name": "Mine"}, headers=API_HEADERS)
    assert created.status_code == 200
    catalog_id = created.get_json()["id"] if "id" in created.get_json() else created.get_json()["catalog"]["id"]
    item = client.post(
        f"/api/v1/catalog/{catalog_id}/items",
        json={"name": "X", "ra": "1h", "dec": "+1d", "type": None, "note": None},
        headers=API_HEADERS,
    )
    assert item.status_code == 200
    with db_session(db_path) as conn:
        rows = [dict(r) for r in CatalogRepo(conn).list_items(catalog_id)]
    assert rows and rows[0]["type"] != "None" and rows[0]["note"] != "None"


def test_setup_requires_the_hotspot_to_be_active_not_just_the_subnet(tmp_path, monkeypatch):
    app = create_app(str(tmp_path / "gate.db"), wifi_configurator=lambda ssid, password: None)
    client = app.test_client()
    lan = {"REMOTE_ADDR": "192.168.4.77"}

    monkeypatch.setattr("webui.routes.auth.hotspot_active", lambda: False)
    assert client.get("/setup", environ_overrides=lan).status_code == 403

    monkeypatch.setattr("webui.routes.auth.hotspot_active", lambda: True)
    assert client.get("/setup", environ_overrides=lan).status_code == 200
    assert client.get("/setup", environ_overrides={"REMOTE_ADDR": "10.0.0.5"}).status_code == 403


def test_hotspot_active_needs_the_hotspot_address_on_this_host(monkeypatch):
    import subprocess as sp
    from shared import netinfo

    def fake(output):
        return lambda *a, **k: sp.CompletedProcess(a, 0, stdout=output)

    monkeypatch.setattr(netinfo.subprocess, "run", fake("192.168.4.1 \n"))
    assert netinfo.hotspot_active()
    monkeypatch.setattr(netinfo.subprocess, "run", fake("192.168.4.12 10.0.0.4\n"))
    assert not netinfo.hotspot_active()

    def boom(*a, **k):
        raise OSError("no hostname")

    monkeypatch.setattr(netinfo.subprocess, "run", boom)
    assert not netinfo.hotspot_active()


def test_wifi_credentials_reject_control_characters_and_non_ascii_passwords():
    from webui.forms import _wifi_credentials_valid

    assert _wifi_credentials_valid("Home", "password1")
    assert _wifi_credentials_valid("Caf\u00e9 WiFi", "pass word with spaces!")
    assert not _wifi_credentials_valid('x"\n}\nnetwork={', "password1")
    assert not _wifi_credentials_valid("Home\u2029Net", "password1")
    assert not _wifi_credentials_valid("Home", "abcdefgh\nXXXX")
    assert not _wifi_credentials_valid("Home", "abcdefgh\x00")
    assert not _wifi_credentials_valid("Home", "\u017e" * 10)


def test_system_api_rejects_a_wifi_password_with_a_newline(tmp_path):
    configured = []
    app = create_app(
        str(tmp_path / "nl.db"),
        wifi_configurator=lambda ssid, password, slot="primary": configured.append((ssid, password, slot)),
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/setup")
    response = client.post("/setup", data={"csrf_token": csrf(client), "ssid": "Home", "password": "abcdefgh\nXXXX"})
    assert "printable ASCII" in response.get_data(as_text=True)
    assert configured == []


def test_form_inputs_match_what_the_server_accepts(tmp_path):
    client, _ = authenticated_client(tmp_path)
    settings_page = client.get("/settings").get_data(as_text=True)
    for field in ("elevation_m", "park_alt", "park_az", "japyscope_min_duration_seconds"):
        tag = re.search(r'<input[^>]*name="%s"[^>]*>' % field, settings_page).group(0)
        assert 'step="any"' in tag, field
    assert 'maxlength="63"' in client.get("/system").get_data(as_text=True)
    client.post("/catalog/create", data={"csrf_token": csrf(client), "name": "Mine"})
    catalog_page = client.get("/catalog").get_data(as_text=True)
    assert 'name="name" maxlength="120"' in catalog_page


def test_system_configure_mount_wifi_saves_valid_ip(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, action_runner=lambda *_: None)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system",
        data={
            "csrf_token": csrf(client),
            "action": "configure-mount-wifi",
            "mount_wifi_host": "192.168.4.1",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("mount_wifi_host") == "192.168.4.1"


def test_system_configure_mount_wifi_rejects_invalid_ip(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, action_runner=lambda *_: None)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system",
        data={
            "csrf_token": csrf(client),
            "action": "configure-mount-wifi",
            "mount_wifi_host": "not-an-ip",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("mount_wifi_host") is None


def test_api_telemetry_endpoint(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.get("/api/telemetry")
    assert response.status_code == 200
    data = response.get_json()
    assert "cpu_temp" in data
    assert "cpu_load" in data
    assert "ram_usage" in data
    assert "disk_usage" in data
    assert "uptime" in data



def test_service_worker_is_served_from_site_root_not_static(tmp_path):
    # A service worker's maximum allowed scope defaults to its own
    # script's directory; base.html registers it with the browser's
    # default scope (the script's own path), so it must be served from
    # "/", not "/static/sw.js" -- Flask's static route sends no
    # Service-Worker-Allowed header to widen that scope.
    client, _ = authenticated_client(tmp_path)
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert b"self.addEventListener" in response.data


def test_service_worker_route_needs_no_authentication(tmp_path):
    # Must be reachable before login too -- the login page itself serves
    # base.html, which registers the service worker on every page load.
    app = create_app(str(tmp_path / "sw.db"))
    app.config.update(TESTING=True)
    client = app.test_client()
    response = client.get("/sw.js")
    assert response.status_code == 200


def test_sidebar_has_logout_and_it_logs_out(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/status").data
    assert b'action="/logout"' in page
    assert b"<h3>Session</h3>" not in client.get("/system").data
    response = client.post("/logout", data={"csrf_token": csrf(client)})
    assert response.status_code == 302
    assert client.get("/status").status_code in (302, 401)


def test_connectors_page_lists_five_connectors(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/connectors").data
    for name in (b"Stellarium", b"CCDciel", b"Visual Astro", b"MCP", b"Home Assistant"):
        assert name in page
    # Visual Astro and Home Assistant both have real content now (see the
    # dedicated tests below) -- only the other three are still placeholders.
    assert page.count(b"Coming soon") == 3


def test_connectors_page_shows_home_assistant_instructions_with_device_ip(tmp_path, monkeypatch):
    import webui.routes.connectors as webui_app
    monkeypatch.setattr(webui_app, "_local_ip", lambda: "192.168.1.42")
    client, _ = authenticated_client(tmp_path)
    page = client.get("/connectors").get_data(as_text=True)
    assert "INDI Client" in page and "HACS" in page
    assert "192.168.1.42" in page


def test_connectors_requires_login(tmp_path):
    client = create_app(str(tmp_path / "web.db")).test_client()
    assert client.get("/connectors").status_code in (302, 401)


def test_log_bundle_requires_login_and_redacts_secrets(tmp_path, monkeypatch):
    import webui.routes.diagnostics as webui_app
    secret_log = "Oct 29 10:00:00 pi japyscope-app[1]: sudo_password=hunter2 psk: abcdefgh passed: 3"
    monkeypatch.setattr(webui_app, "collect_journal", lambda units, lines: (secret_log, ""))
    anonymous = create_app(str(tmp_path / "anon.db")).test_client()
    assert anonymous.get("/diagnostics/logs.txt").status_code in (302, 401)
    client, _ = authenticated_client(tmp_path)
    response = client.get("/diagnostics/logs.txt")
    assert response.status_code == 200
    assert "attachment" in response.headers["Content-Disposition"]
    text = response.get_data(as_text=True)
    assert "hunter2" not in text and "abcdefgh" not in text
    assert "passed: 3" in text and text.startswith("JapyScope Remote log bundle")


def test_diagnostics_has_send_logs_mailto_and_report_issue(tmp_path, monkeypatch):
    import webui.routes.diagnostics as webui_app
    from webui import journal
    noisy = "\n".join(f"Oct 29 10:00:{i:02d} pi japyscope-app[1]: ERROR INDI-002 failure {i} " + "x" * 150 for i in range(40))
    monkeypatch.setattr(webui_app, "collect_journal", lambda units, lines: (noisy, ""))
    client, _ = authenticated_client(tmp_path)
    page = client.get("/diagnostics").get_data(as_text=True)
    assert "mailto:j44soft@gmail.com?subject=" in page
    assert "https://github.com/jan-tdy/japyscope-remote/issues/new?template=bug_report.yml" in page
    assert len(journal.build_mailto("v1", noisy)) <= journal.MAILTO_MAX_LENGTH


def test_system_restart_indi_kills_only_indiserver(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    commands = []
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=commands.append)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    assert b"Restart INDI" in client.get("/system").data
    response = client.post("/system", data={"csrf_token": csrf(client), "action": "restart-indi"})
    assert response.status_code == 302
    assert commands == [["pkill", "-x", "indiserver"]]


def test_system_action_that_fails_immediately_is_reported(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)

    def refused(command):
        raise subprocess.CalledProcessError(1, command)

    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=refused)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post("/system", data={"csrf_token": csrf(client), "action": "poweroff"}, follow_redirects=True)
    page = response.get_data(as_text=True)
    assert "System action failed: poweroff" in page
    assert "System action queued" not in page


def test_default_action_runner_raises_on_immediate_failure_only():
    import webui.sysinfo as webui_app
    with pytest.raises(subprocess.CalledProcessError):
        webui_app._default_action_runner([sys.executable, "-c", "raise SystemExit(1)"])
    webui_app._default_action_runner([sys.executable, "-c", "pass"])
    started = time.monotonic()
    webui_app._default_action_runner([sys.executable, "-c", "import time; time.sleep(30)"])
    assert time.monotonic() - started < webui_app.ACTION_EARLY_FAILURE_WAIT_S + 1


def test_status_shows_indi_process_and_connection_state(tmp_path, monkeypatch):
    import webui.routes.status as webui_app
    monkeypatch.setattr(webui_app, "indi_process_status", lambda: {"indiserver": True, "driver": False})
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn: StateRepo(conn).set("indi_connected", "True")
    page = client.get("/status").get_data(as_text=True)
    assert "indiserver process</strong></td>\n      <td>running" in page
    assert "Mount driver process</strong></td>\n      <td>not running" in page
    assert "Mount connection</strong></td>\n      <td>connected" in page


def test_status_shows_when_the_driver_read_back_was_never_polled(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/status").get_data(as_text=True)
    assert "Last polled: never" in page


def test_status_shows_when_the_driver_read_back_was_last_polled(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        # _refresh_diagnostics() writes this unconditionally on every
        # successful poll, unlike indi_time_utc and friends (which only
        # write -- and so only bump their own updated_at -- when the
        # value actually changed).
        StateRepo(conn).set("diagnostics_polled_at", "1")
    page = client.get("/status").get_data(as_text=True)
    assert "Last polled: never" not in page
    assert "Last polled:" in page and "UTC" in page


def test_indi_process_status_handles_missing_pgrep(monkeypatch):
    import webui.sysinfo as webui_app
    def fail(*_a, **_k): raise FileNotFoundError("pgrep")
    monkeypatch.setattr(webui_app.subprocess, "run", fail)
    assert webui_app.indi_process_status() == {"indiserver": False, "driver": False}


def test_connectors_page_warns_when_visual_astro_refuses_the_link(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        SettingsRepo(conn).set("visual_astro_device_token", "tok")
        SettingsRepo(conn).set("visual_astro_auth_failed", "1")
    page = client.get("/connectors").get_data(as_text=True)
    assert "no longer accepts this device" in page
    assert "Disconnect" in page


def _queue_events(db_path, count):
    from shared.db import TelescopeEventOutboxRepo
    with db_session(db_path) as conn:
        repo = TelescopeEventOutboxRepo(conn)
        for i in range(count):
            repo.enqueue(f"evt-{i}", "M31", 1000.0 + i, 1060.0 + i)


def test_connectors_page_shows_queued_visual_astro_events(tmp_path):
    http, db_path = authenticated_client(tmp_path)
    assert "queued, not yet uploaded" not in http.get("/connectors").get_data(as_text=True)
    _queue_events(db_path, 3)
    assert "3 events queued, not yet uploaded" in http.get("/connectors").get_data(as_text=True)


def test_api_connectors_reports_queued_visual_astro_events(tmp_path):
    http, db_path = api_authenticated_client(tmp_path)
    assert http.get("/api/v1/connectors").get_json()["visual_astro"]["queued"] == 0
    _queue_events(db_path, 2)
    assert http.get("/api/v1/connectors").get_json()["visual_astro"]["queued"] == 2


def test_api_alerts_report_the_last_crash_until_dismissed(tmp_path):
    http, db_path = api_authenticated_client(tmp_path)
    assert http.get("/api/v1/alerts").get_json()["fatal"] is None
    with db_session(db_path) as conn:
        state = StateRepo(conn)
        state.set("last_fatal_code", "SYS-980")
        state.set("last_fatal_detail", "readonly database")
        state.set("last_fatal_at", "1700000000.0")
    fatal = http.get("/api/v1/alerts").get_json()["fatal"]
    assert fatal["code"] == "SYS-980" and fatal["detail"] == "readonly database"
    assert "SYS-980" in fatal["issue_url"] and "issues/new" in fatal["issue_url"]
    assert "SYS-980" in http.get("/status").get_data(as_text=True)

    # A newer crash arriving after the banner was rendered must stay visible.
    with db_session(db_path) as conn:
        StateRepo(conn).set("last_fatal_at", "1700000999.0")
    assert http.post("/api/v1/alerts/dismiss", json={"id": fatal["id"]}, headers=API_HEADERS).get_json()["ok"] is True
    newer = http.get("/api/v1/alerts").get_json()["fatal"]
    assert newer["code"] == "SYS-980" and newer["id"] == "1700000999.0"

    http.post("/api/v1/alerts/dismiss", json={"id": newer["id"]}, headers=API_HEADERS)
    assert http.get("/api/v1/alerts").get_json()["fatal"] is None


def test_api_connectors_lists_queued_events_for_the_outbox_view(tmp_path):
    http, db_path = api_authenticated_client(tmp_path)
    assert http.get("/api/v1/connectors").get_json()["visual_astro"]["queued_events"] == []
    _queue_events(db_path, 2)
    events = http.get("/api/v1/connectors").get_json()["visual_astro"]["queued_events"]
    assert [e["object"] for e in events] == ["M31", "M31"]
    assert events[0]["ended_at"] == 1060.0


def test_api_system_reports_the_installed_version(tmp_path, monkeypatch):
    import webui.routes.system as webui_app
    monkeypatch.setattr(webui_app, "current_version", lambda: "v1.2.3")
    http, _ = api_authenticated_client(tmp_path)
    assert http.get("/api/v1/system").get_json()["version"] == "v1.2.3"


def test_indi_process_status_finds_driver_child_with_long_name(monkeypatch):
    import webui.sysinfo as webui_app
    monkeypatch.setattr(
        webui_app.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="4242\n"),
    )
    seen = []
    monkeypatch.setattr(webui_app, "find_driver_child", lambda pid, name: seen.append((pid, name)) or 4343)
    assert webui_app.indi_process_status() == {"indiserver": True, "driver": True}
    assert seen == [(4242, "indi_skywatcherAltAzMount")]

    monkeypatch.setattr(webui_app, "find_driver_child", lambda pid, name: None)
    assert webui_app.indi_process_status() == {"indiserver": True, "driver": False}


def test_indi_process_status_without_indiserver_reports_no_driver(monkeypatch):
    import webui.sysinfo as webui_app
    monkeypatch.setattr(
        webui_app.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=""),
    )
    assert webui_app.indi_process_status() == {"indiserver": False, "driver": False}


def _android_app_client(tmp_path, with_files=True):
    app_dir = tmp_path / "android-app"
    if with_files:
        app_dir.mkdir()
        (app_dir / "version.json").write_text('{"versionCode": 52000, "versionName": "0.52.0"}')
        (app_dir / "japyscope.apk").write_bytes(b"PK\x03\x04fake-apk")
    app = create_app(str(tmp_path / "web.db"), wifi_configurator=lambda *_: None, action_runner=lambda *_: None)
    app.config.update(TESTING=True, ANDROID_APP_DIR=str(app_dir))
    return app.test_client()


def test_android_app_version_and_apk_are_served_without_login(tmp_path):
    client = _android_app_client(tmp_path)
    version = client.get("/app/version.json")
    assert version.status_code == 200
    assert version.get_json() == {"versionCode": 52000, "versionName": "0.52.0"}
    apk = client.get("/app/latest.apk")
    assert apk.status_code == 200
    assert apk.mimetype == "application/vnd.android.package-archive"
    assert "attachment" in apk.headers["Content-Disposition"]
    assert apk.data == b"PK\x03\x04fake-apk"


def test_android_app_routes_404_when_release_has_no_app(tmp_path):
    client = _android_app_client(tmp_path, with_files=False)
    assert client.get("/app/version.json").status_code == 404
    assert client.get("/app/latest.apk").status_code == 404


def test_visual_astro_connectors_page_shows_connect_when_not_linked(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/connectors").get_data(as_text=True)
    assert "Visual Astro" in page
    assert "Connect" in page
    assert "Disconnect" not in page
    assert "Open Visual Astro" not in page


def test_visual_astro_pair_start_shows_code_and_stores_pairing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        VisualAstroClient, "pair_init",
        lambda self: PairInitResult(pairing_id="pairing-1", code="123456"),
    )
    client, db_path = authenticated_client(tmp_path)

    response = client.post("/connectors/visual-astro/start", data={"csrf_token": csrf(client)})
    assert response.status_code == 302

    with db_session(db_path) as conn:
        pairing = TelescopePairingRepo(conn).current()
    assert pairing is not None and len(pairing["code"]) == 6 and pairing["code"].isdigit()

    page = client.get("/connectors").get_data(as_text=True)
    assert pairing["code"] in page
    assert 'href="https://visastro-dev.bombol.space"' in page and "Open Visual Astro" in page


def test_visual_astro_pair_start_failure_does_not_store_pairing(tmp_path, monkeypatch):
    monkeypatch.setattr(VisualAstroClient, "pair_init", lambda self: None)
    client, db_path = authenticated_client(tmp_path)

    client.post("/connectors/visual-astro/start", data={"csrf_token": csrf(client)})
    with db_session(db_path) as conn:
        assert TelescopePairingRepo(conn).current() is None


def test_visual_astro_pair_poll_claims_token_and_links(tmp_path, monkeypatch):
    monkeypatch.setattr(
        VisualAstroClient, "pair_init",
        lambda self: PairInitResult(pairing_id="pairing-1", code="123456"),
    )
    client, db_path = authenticated_client(tmp_path)
    client.post("/connectors/visual-astro/start", data={"csrf_token": csrf(client)})

    monkeypatch.setattr(
        VisualAstroClient, "pair_fetch",
        lambda self, pairing_id: PairFetchResult(status="claimed", device_token="tok-abc"),
    )
    response = client.post(
        "/connectors/visual-astro/poll",
        data={"csrf_token": csrf(client)},
        content_type="application/x-www-form-urlencoded",
    )
    assert response.get_json() == {"status": "claimed"}

    with db_session(db_path) as conn:
        settings = SettingsRepo(conn)
        assert settings.get("visual_astro_device_token") == "tok-abc"
        assert TelescopePairingRepo(conn).current() is None

    page = client.get("/connectors").get_data(as_text=True)
    assert "Disconnect" in page


def test_visual_astro_pair_poll_expired_clears_pairing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        VisualAstroClient, "pair_init",
        lambda self: PairInitResult(pairing_id="pairing-1", code="123456"),
    )
    client, db_path = authenticated_client(tmp_path)
    client.post("/connectors/visual-astro/start", data={"csrf_token": csrf(client)})

    monkeypatch.setattr(
        VisualAstroClient, "pair_fetch", lambda self, pairing_id: PairFetchResult(status="expired")
    )
    response = client.post("/connectors/visual-astro/poll", data={"csrf_token": csrf(client)})
    assert response.get_json() == {"status": "expired"}
    with db_session(db_path) as conn:
        assert TelescopePairingRepo(conn).current() is None


def test_visual_astro_pair_poll_with_no_pending_pairing_reports_expired(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.post("/connectors/visual-astro/poll", data={"csrf_token": csrf(client)})
    assert response.get_json() == {"status": "expired"}


def test_visual_astro_disconnect_clears_token_and_revokes(tmp_path, monkeypatch):
    revoked = []
    monkeypatch.setattr(VisualAstroClient, "revoke", lambda self, token: revoked.append(token) or True)
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        SettingsRepo(conn).set("visual_astro_device_token", "tok-abc")

    response = client.post("/connectors/visual-astro/disconnect", data={"csrf_token": csrf(client)})
    assert response.status_code == 302
    assert revoked == ["tok-abc"]
    with db_session(db_path) as conn:
        assert not SettingsRepo(conn).get("visual_astro_device_token")

    page = client.get("/connectors").get_data(as_text=True)
    assert "Connect" in page and "Disconnect" not in page


def test_visual_astro_disconnect_clears_token_even_if_revoke_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(VisualAstroClient, "revoke", lambda self, token: False)
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        SettingsRepo(conn).set("visual_astro_device_token", "tok-abc")

    client.post("/connectors/visual-astro/disconnect", data={"csrf_token": csrf(client)})
    with db_session(db_path) as conn:
        assert not SettingsRepo(conn).get("visual_astro_device_token")


def test_settings_page_timezone_field_has_a_suggestion_list(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/settings").get_data(as_text=True)
    assert 'id="timezone"' in page
    assert 'list="timezone-list"' in page
    assert '<datalist id="timezone-list">' in page
    assert 'value="Europe/Madrid"' in page  # the project's own site


def test_settings_page_exposes_japyscope_min_duration(tmp_path):
    client, _ = authenticated_client(tmp_path)
    page = client.get("/settings").get_data(as_text=True)
    assert 'name="japyscope_min_duration_seconds"' in page
    assert 'value="85"' in page

    response = client.post(
        "/settings",
        data={"csrf_token": csrf(client), "japyscope_min_duration_seconds": "120"},
        follow_redirects=True,
    )
    assert 'value="120"' in response.get_data(as_text=True)


_VALID_SETTINGS = {
    "latitude": "38.17687", "longitude": "-5.46493", "elevation_m": "250", "timezone": "Europe/Madrid",
    "park_mode": "custom", "park_alt": "45", "park_az": "180", "japyscope_min_duration_seconds": "85",
}


def test_settings_saves_a_valid_form(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    response = client.post("/settings", data={"csrf_token": csrf(client), **_VALID_SETTINGS})
    assert response.status_code == 302
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        assert repo.get("latitude") == "38.17687"
        assert repo.get("timezone") == "Europe/Madrid"
        assert repo.get("park_az") == "180"


def test_settings_menu_order_moves_items_and_resets(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    page = client.get("/settings").get_data(as_text=True)
    assert page.index("Time Sync") < page.index("Connection")
    response = client.post("/settings/menu-order", data={"csrf_token": csrf(client), "key": "menu.alignment", "move": "up"})
    assert response.status_code == 302
    with db_session(db_path) as conn:
        order = SettingsRepo(conn).get("menu_order").split(",")
    assert order[:2] == ["menu.alignment", "menu.time_sync"]
    client.post("/settings/menu-order", data={"csrf_token": csrf(client), "key": "menu.alignment", "move": "up"})
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("menu_order").split(",")[0] == "menu.alignment"
    client.post("/settings/menu-order", data={"csrf_token": csrf(client), "move": "reset"})
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("menu_order").split(",")[:2] == ["menu.time_sync", "menu.alignment"]


def test_settings_menu_order_rejects_unknown_keys_and_missing_csrf(tmp_path):
    client, _ = authenticated_client(tmp_path)
    assert client.post("/settings/menu-order", data={"csrf_token": csrf(client), "key": "menu.nope", "move": "up"}).status_code == 400
    assert client.post("/settings/menu-order", data={"key": "menu.about", "move": "up"}).status_code in (400, 403)


def test_settings_page_lists_menu_order_after_a_rejected_save(tmp_path):
    client, _ = authenticated_client(tmp_path)
    response = client.post("/settings", data={"csrf_token": csrf(client), "latitude": "999"})
    assert response.status_code == 400
    assert "Controller menu order" in response.get_data(as_text=True)


def test_settings_debug_logging_toggle_saves_and_applies_immediately(tmp_path):
    # Set before create_app() (inside authenticated_client()) so BASE_LOG_LEVEL
    # actually captures WARNING -- the assertion below is that turning the
    # toggle off restores *this*, not a hardcoded INFO.
    logging.getLogger().setLevel(logging.WARNING)
    client, db_path = authenticated_client(tmp_path)
    try:
        page = client.get("/settings").get_data(as_text=True)
        assert 'name="debug_logging"' in page

        response = client.post(
            "/settings", data={"csrf_token": csrf(client), **_VALID_SETTINGS, "debug_logging": "1"},
        )
        assert response.status_code == 302
        with db_session(db_path) as conn:
            assert SettingsRepo(conn).get("debug_logging") == "1"
        assert logging.getLogger().level == logging.DEBUG

        client.post("/settings", data={"csrf_token": csrf(client), **_VALID_SETTINGS})
        with db_session(db_path) as conn:
            assert SettingsRepo(conn).get("debug_logging") == "0"
        # Restores the process's own base level, not a hardcoded INFO.
        assert logging.getLogger().level == logging.WARNING
    finally:
        logging.getLogger().setLevel(logging.WARNING)


def test_api_partial_settings_update_keeps_toggles_it_did_not_send(tmp_path):
    client, db_path = api_authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        for key in ("joystick_enabled", "debug_logging", "hw_sim_mount"):
            repo.set(key, "1")
    assert client.post("/api/v1/settings", json={"latitude": "11"}, headers=API_HEADERS).status_code == 200
    assert client.post("/api/v1/settings", json=[1], headers=API_HEADERS).status_code == 200
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        assert [repo.get(key) for key in ("joystick_enabled", "debug_logging", "hw_sim_mount")] == ["1", "1", "1"]
        assert repo.get("latitude") == "11"
    client.post("/api/v1/settings", json={"joystick_enabled": False}, headers=API_HEADERS)
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("joystick_enabled") == "0"
        assert SettingsRepo(conn).get("debug_logging") == "1"


def test_api_settings_debug_logging_applies_log_level_like_the_html_route(tmp_path):
    logging.getLogger().setLevel(logging.WARNING)
    client, _ = api_authenticated_client(tmp_path)
    try:
        client.post("/api/v1/settings", json={"debug_logging": True}, headers=API_HEADERS)
        assert logging.getLogger().level == logging.DEBUG
        client.post("/api/v1/settings", json={"debug_logging": False}, headers=API_HEADERS)
        assert logging.getLogger().level == logging.WARNING
    finally:
        logging.getLogger().setLevel(logging.WARNING)


def test_create_app_applies_debug_logging_already_enabled_on_restart(tmp_path):
    db_path = str(tmp_path / "restart.db")
    with db_session(db_path) as conn:
        SettingsRepo(conn).set("debug_logging", "1")
    logging.getLogger().setLevel(logging.WARNING)
    try:
        create_app(db_path)
        assert logging.getLogger().level == logging.DEBUG
    finally:
        logging.getLogger().setLevel(logging.WARNING)


@pytest.mark.parametrize("field, value", [
    ("latitude", "95"), ("latitude", "nan"), ("latitude", ""), ("longitude", "-181"), ("longitude", "inf"),
    ("elevation_m", "nan"), ("park_alt", "500"), ("park_alt", "-1"), ("park_az", "360"), ("park_az", "nan"),
    ("park_mode", "sideways"), ("timezone", "Mars/Olympus"), ("timezone", "../etc/passwd"),
    ("japyscope_min_duration_seconds", "-5"), ("japyscope_min_duration_seconds", "abc"),
])
def test_settings_rejects_an_invalid_value_and_saves_nothing(tmp_path, field, value):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        before = SettingsRepo(conn).all()
    form = {**_VALID_SETTINGS, field: value, "joystick_enabled": "1"}
    response = client.post("/settings", data={"csrf_token": csrf(client), **form})
    assert response.status_code == 400
    page = response.get_data(as_text=True)
    assert "Settings saved" not in page
    assert f'value="{value}"' in page or field in ("park_mode",), "the typed value comes back for fixing"
    with db_session(db_path) as conn:
        after = SettingsRepo(conn).all()
    assert after == before, "no field, not even the valid ones or the checkboxes, may be saved"


# -------------------------------------------------------------------------
# JSON API for the native Android app (android/) -- /api/v1/*
# -------------------------------------------------------------------------

API_HEADERS = {ANDROID_API_HEADER: ANDROID_API_HEADER_VALUE}


def api_authenticated_client(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=lambda *_: None)
    app.config.update(TESTING=True)
    client = app.test_client()
    response = client.post("/api/v1/login", json={"code": "123456"}, headers=API_HEADERS)
    assert response.status_code == 200
    return client, db_path


def test_api_mutations_require_the_app_header(tmp_path):
    app = create_app(str(tmp_path / "web.db"))
    app.config.update(TESTING=True)
    response = app.test_client().post("/api/v1/login", json={"code": "123456"})
    assert response.status_code == 400


def test_api_login_reports_session_state_and_lockout(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path)
    app.config.update(TESTING=True)
    client = app.test_client()
    assert client.get("/api/v1/session").get_json() == {"authenticated": False}
    for _ in range(4):
        assert client.post("/api/v1/login", json={"code": "000000"}, headers=API_HEADERS).status_code == 401
    assert client.post("/api/v1/login", json={"code": "000000"}, headers=API_HEADERS).status_code == 429
    response = client.post("/api/v1/login", json={"code": "123456"}, headers=API_HEADERS)
    assert response.status_code == 429, "still inside the lockout window"
    assert client.get("/api/v1/session").get_json() == {"authenticated": False}


def test_api_login_session_survives_app_restart(tmp_path):
    client, _ = api_authenticated_client(tmp_path)
    with client.session_transaction() as session:
        assert session.permanent is True
    set_cookie = client.get_cookie("session")
    assert set_cookie is not None and set_cookie.expires is not None, "cookie must outlive the app process"


def test_api_status_reports_state_and_toggles_live(tmp_path):
    client, db_path = api_authenticated_client(tmp_path)
    with db_session(db_path) as conn: StateRepo(conn).set("ra", "10:00:00")
    data = client.get("/api/v1/status").get_json()
    assert data["state"]["ra"] == "10:00:00" and data["live"] is False
    data = client.post("/api/v1/status", json={"action": "start"}, headers=API_HEADERS).get_json()
    assert data["live"] is True


def test_api_status_hides_first_boot_sudo_password(tmp_path):
    client, db_path = api_authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        StateRepo(conn).set("sudo_password_first_boot", "2941")
        StateRepo(conn).set("ra", "10:00:00")
    response = client.get("/api/v1/status")
    state = response.get_json()["state"]
    assert "sudo_password_first_boot" not in state and state["ra"] == "10:00:00"
    assert "2941" not in response.get_data(as_text=True)


def test_api_returns_json_401_without_a_session(tmp_path):
    client, _ = api_authenticated_client(tmp_path)
    client.post("/api/v1/logout", headers=API_HEADERS)
    for method, path in (("get", "/api/v1/status"), ("get", "/api/v1/settings"), ("post", "/api/v1/settings"),
                         ("get", "/api/v1/catalog"), ("get", "/api/v1/diagnostics")):
        response = getattr(client, method)(path, headers=API_HEADERS)
        assert response.status_code == 401, path
        assert response.get_json() == {"error": "Not logged in."}


@pytest.mark.parametrize("body", [[1], "text", 5, None, True])
@pytest.mark.parametrize("path", [
    "/api/v1/status", "/api/v1/catalog", "/api/v1/catalog/1/rename", "/api/v1/catalog/1/items",
    "/api/v1/catalog/items/1/edit", "/api/v1/alerts/dismiss", "/api/v1/settings",
    "/api/v1/system", "/api/v1/controls",
])
def test_api_non_object_json_body_is_not_a_server_error(tmp_path, path, body):
    client, _ = api_authenticated_client(tmp_path)
    response = client.post(path, json=body, headers=API_HEADERS)
    assert response.status_code < 500, (path, body)


def test_api_login_with_non_object_json_body_is_refused(tmp_path):
    app = create_app(str(tmp_path / "web.db"))
    app.config.update(TESTING=True)
    for body in ([1], "text", 5, None):
        response = app.test_client().post("/api/v1/login", json=body, headers=API_HEADERS)
        assert response.status_code in (400, 401), body


@pytest.mark.parametrize("path", [
    "/api/v1/catalog/99999999999999999999/rename", "/api/v1/catalog/99999999999999999999/delete",
    "/api/v1/catalog/99999999999999999999/items", "/api/v1/catalog/items/99999999999999999999/edit",
    "/api/v1/catalog/items/99999999999999999999/delete",
])
def test_api_catalog_ids_beyond_sqlite_integer_range_are_not_found(tmp_path, path):
    client, _ = api_authenticated_client(tmp_path)
    response = client.post(path, json={"name": "x"}, headers=API_HEADERS)
    assert response.status_code == 404


def test_html_catalog_ids_beyond_sqlite_integer_range_are_not_found(tmp_path):
    client, _ = authenticated_client(tmp_path)
    assert client.get("/catalog/99999999999999999999/export").status_code == 404
    response = client.post("/catalog/99999999999999999999/delete", data={"csrf_token": csrf(client)})
    assert response.status_code == 404


def test_api_lone_surrogate_in_json_string_is_not_a_server_error(tmp_path):
    client, _ = api_authenticated_client(tmp_path)
    response = client.post("/api/v1/catalog", data=b'{"name": "\\ud800x"}',
                           content_type="application/json", headers=API_HEADERS)
    assert response.status_code == 400
    response = client.post("/api/v1/login", data=b'{"code": "\\ud800"}', content_type="application/json",
                           headers=API_HEADERS)
    assert response.status_code in (400, 401)


def test_html_pages_still_redirect_to_login_without_a_session(tmp_path):
    app = create_app(str(tmp_path / "web.db"))
    app.config.update(TESTING=True)
    response = app.test_client().get("/status")
    assert response.status_code == 302 and response.headers["Location"].endswith("/")


def test_api_catalog_crud_and_csv_import(tmp_path):
    client, db_path = api_authenticated_client(tmp_path)
    created = client.post("/api/v1/catalog", json={"name": "Variables"}, headers=API_HEADERS).get_json()
    catalog_id = created["id"]
    assert client.post("/api/v1/catalog", json={"name": "Variables"}, headers=API_HEADERS).status_code == 409

    item = client.post(
        f"/api/v1/catalog/{catalog_id}/items", json={"name": "V445 Her", "ra": "18:24"}, headers=API_HEADERS,
    ).get_json()
    listing = client.get("/api/v1/catalog").get_json()
    assert listing["catalogs"][0]["items"][0]["name"] == "V445 Her"

    edited = client.post(
        f"/api/v1/catalog/items/{item['id']}/edit", json={"name": "V445 Her", "note": "variable star"},
        headers=API_HEADERS,
    ).get_json()
    assert edited["note"] == "variable star"

    response = client.post(
        f"/api/v1/catalog/{catalog_id}/import",
        data={"file": (io.BytesIO(b"name,ra\nM31,00:42:44\n"), "objects.csv")},
        headers=API_HEADERS,
        content_type="multipart/form-data",
    )
    assert response.status_code == 200 and response.get_json()["imported"] == 1

    assert client.post(f"/api/v1/catalog/items/{item['id']}/delete", headers=API_HEADERS).get_json() == {"ok": True}
    assert client.post(f"/api/v1/catalog/{catalog_id}/delete", headers=API_HEADERS).get_json() == {"ok": True}
    with db_session(db_path) as conn: assert CatalogRepo(conn).get_catalog(catalog_id) is None


def test_catalog_item_with_out_of_range_coordinates_is_rejected(tmp_path):
    # A typo like Dec +410:16:09 used to be stored and then clamped to the pole at GoTo.
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Mine")
    page = client.post(
        f"/catalog/{catalog_id}/items",
        data={"csrf_token": csrf(client), "name": "Typo", "ra": "00:42:44", "dec": "+410:16:09"},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Dec must be between" in page
    with db_session(db_path) as conn:
        assert CatalogRepo(conn).list_items(catalog_id) == []


def test_catalog_csv_import_names_the_row_with_bad_coordinates(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Import")
    page = client.post(
        f"/catalog/{catalog_id}/import",
        data={"csrf_token": csrf(client), "file": (io.BytesIO(b"name,ra,dec\nM31,00:42:44,+41:16:09\nBad,25:00:00,+10\n"), "o.csv")},
        content_type="multipart/form-data", follow_redirects=True,
    ).get_data(as_text=True)
    assert "CSV row 3 (Bad): RA must be below 24h" in page
    with db_session(db_path) as conn:
        assert CatalogRepo(conn).list_items(catalog_id) == []


def test_api_catalog_item_rejects_unparseable_coordinates(tmp_path):
    client, _ = api_authenticated_client(tmp_path)
    catalog_id = client.post("/api/v1/catalog", json={"name": "Mine"}, headers=API_HEADERS).get_json()["id"]
    response = client.post(
        f"/api/v1/catalog/{catalog_id}/items", json={"name": "X", "ra": "abc", "dec": "+10"}, headers=API_HEADERS,
    )
    assert response.status_code == 400
    assert "RA must look like" in response.get_json()["error"]


def test_api_catalog_lookup_fills_ra_dec(tmp_path, monkeypatch):
    monkeypatch.setattr(
        SmartSearch, "resolve_online",
        lambda self, query: SearchResult(name="M31", ra="10.6847", dec="41.269", type="G", source="sesame"),
    )
    client, _ = api_authenticated_client(tmp_path)
    response = client.get("/api/v1/catalog/lookup?name=M31")
    assert response.get_json() == {"name": "M31", "ra": "10.6847", "dec": "41.269", "type": "G"}


def test_api_connectors_visual_astro_start_and_poll(tmp_path, monkeypatch):
    monkeypatch.setattr(
        VisualAstroClient, "pair_init",
        lambda self: PairInitResult(pairing_id="pairing-1", code="123456"),
    )
    client, db_path = api_authenticated_client(tmp_path)
    started = client.post("/api/v1/connectors/visual-astro/start", headers=API_HEADERS).get_json()
    assert started["code"] == "123456"

    monkeypatch.setattr(
        VisualAstroClient, "pair_fetch",
        lambda self, pairing_id: PairFetchResult(status="claimed", device_token="tok-abc"),
    )
    polled = client.post("/api/v1/connectors/visual-astro/poll", headers=API_HEADERS).get_json()
    assert polled == {"status": "claimed"}
    state = client.get("/api/v1/connectors").get_json()
    assert state["visual_astro"]["linked"] is True
    assert state["device_ip"]

    client.post("/api/v1/connectors/visual-astro/disconnect", headers=API_HEADERS)
    with db_session(db_path) as conn:
        assert not SettingsRepo(conn).get("visual_astro_device_token")


def test_api_settings_get_set_and_rejects_invalid(tmp_path):
    client, db_path = api_authenticated_client(tmp_path)
    response = client.post("/api/v1/settings", json=_VALID_SETTINGS, headers=API_HEADERS)
    assert response.status_code == 200
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("latitude") == "38.17687"

    response = client.post("/api/v1/settings", json={**_VALID_SETTINGS, "latitude": "95"}, headers=API_HEADERS)
    assert response.status_code == 400 and "errors" in response.get_json()
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("latitude") == "38.17687"


def test_api_system_queues_action_and_rejects_unknown(tmp_path):
    triggered = []
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=triggered.append)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/api/v1/login", json={"code": "123456"}, headers=API_HEADERS)

    response = client.post("/api/v1/system", json={"action": "update-now"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert triggered == [["sudo", "systemctl", "start", "japyscope-update-now.service"]]

    triggered.clear()
    response = client.post("/api/v1/system", json={"action": "update-now", "scope": ["apt"]}, headers=API_HEADERS)
    assert response.status_code == 200 and triggered == [["sudo", "systemctl", "start", "japyscope-update-now.service"]]
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("update_scope_request") == "apt"

    triggered.clear()
    assert client.post("/api/v1/system", json={"action": "update-now", "scope": ["bogus"]}, headers=API_HEADERS).status_code == 400
    response = client.post("/api/v1/system", json={"action": "update-now", "scope": []}, headers=API_HEADERS)
    assert response.status_code == 200 and triggered == []

    assert client.post("/api/v1/system", json={"action": "not-a-real-action"}, headers=API_HEADERS).status_code == 400


def test_update_status_counts_the_scheduled_updater_unit_as_running(tmp_path, monkeypatch):
    import webui.sysinfo as webui_app
    http, db_path = api_authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        StateRepo(conn).set("update_status", "running")
        conn.execute("UPDATE state SET updated_at = ? WHERE key = 'update_status'", (time.time() - 300,))
        conn.commit()

    def fake_run(command, check=False):
        return SimpleNamespace(returncode=0 if command[-1] == "japyscope-update.service" else 3)
    monkeypatch.setattr(webui_app.subprocess, "run", fake_run)
    assert http.get("/api/v1/update/status").get_json()["running"] is True

    monkeypatch.setattr(webui_app.subprocess, "run", lambda command, check=False: SimpleNamespace(returncode=3))
    assert http.get("/api/v1/update/status").get_json()["running"] is False


def test_api_update_status_reports_progress_and_blocks_a_second_start(tmp_path):
    http, db_path = api_authenticated_client(tmp_path)
    assert http.get("/api/v1/update/status").get_json()["running"] is False
    with db_session(db_path) as conn:
        state = StateRepo(conn)
        state.set("update_status", "running")
        state.set("update_step", "apt")
        state.set("update_phase", "apt_upgrading")
        state.set("update_scope", "apt,fw")
    status = http.get("/api/v1/update/status").get_json()
    assert status["running"] is True and status["step"] == "apt" and status["phase"] == "apt_upgrading"
    assert status["scope"] == ["apt", "fw"]
    response = http.post("/api/v1/system", json={"action": "update-now"}, headers=API_HEADERS)
    assert response.status_code == 409


def test_update_now_is_blocked_while_the_scheduled_updater_unit_is_active(tmp_path, monkeypatch):
    import webui.sysinfo as webui_app
    monkeypatch.setattr(webui_app, "_update_unit_active", lambda: True)
    triggered = []
    http, _ = _controls_client(tmp_path, triggered)
    assert http.post("/api/v1/system", json={"action": "update-now"}, headers=API_HEADERS).status_code == 409

    db_path = str(tmp_path / "web2.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, wifi_configurator=lambda *_: None, action_runner=triggered.append)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.get("/")
    client.post("/", data={"code": "123456", "csrf_token": csrf(client)})
    response = client.post(
        "/system", data={"csrf_token": csrf(client), "action": "update-now"}, follow_redirects=True
    )
    assert "An update is already running." in response.get_data(as_text=True)
    assert triggered == []


def _controls_client(tmp_path, triggered):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn: AccessCodeRepo(conn).issue("123456", 60)
    app = create_app(db_path, action_runner=triggered.append)
    app.config.update(TESTING=True)
    client = app.test_client()
    client.post("/api/v1/login", json={"code": "123456"}, headers=API_HEADERS)
    return client, db_path


def test_api_controls_reports_languages_themes_and_scripts(tmp_path, monkeypatch):
    scripts_dir = tmp_path / "custom"; scripts_dir.mkdir()
    (scripts_dir / "b.sh").write_text("#!/bin/sh\n")
    (scripts_dir / "a.sh").write_text("#!/bin/sh\n")
    monkeypatch.setenv("JAPYSCOPE_CUSTOM_SCRIPTS_DIR", str(scripts_dir))
    import webui.forms as webui_app
    monkeypatch.setattr(webui_app, "list_official_scripts", lambda: ["cleanup-old-rollbacks.sh"])

    client, _ = _controls_client(tmp_path, [])
    data = client.get("/api/v1/controls?scripts=official").get_json()
    assert data["language"] == "en" and {"code": "sk", "label": "Slovenčina"} in data["languages"]
    assert data["theme"] == "arrow" and any(t["key"] == "invert" for t in data["themes"])
    assert data["sudo_password_is_default"] is True, "a fresh install starts with a random default password"
    assert data["custom_scripts"] == ["a.sh", "b.sh"]
    assert data["official_scripts"] == ["cleanup-old-rollbacks.sh"]


def test_api_controls_official_scripts_unavailable_reports_empty(tmp_path, monkeypatch):
    import webui.forms as webui_app

    def fail():
        raise subprocess.CalledProcessError(1, ["sudo"], stderr="offline")

    monkeypatch.setattr(webui_app, "list_official_scripts", fail)
    client, _ = _controls_client(tmp_path, [])
    assert client.get("/api/v1/controls?scripts=official").get_json()["official_scripts"] == []


def test_api_controls_does_not_list_official_scripts_unless_asked(tmp_path, monkeypatch):
    # Listing them runs curl against github.com (up to 15 s offline); the Android app's default
    # GET/POST must not wait for that.
    import webui.forms as webui_app

    def boom():
        raise AssertionError("official scripts must not be listed for a plain controls request")

    monkeypatch.setattr(webui_app, "list_official_scripts", boom)
    client, _ = _controls_client(tmp_path, [])
    data = client.get("/api/v1/controls").get_json()
    assert data["official_scripts"] == [] and data["official_scripts_included"] is False
    posted = client.post("/api/v1/controls", json={"action": "set-language", "language": "sk"}, headers=API_HEADERS)
    assert posted.status_code == 200 and posted.get_json()["language"] == "sk"


def test_api_controls_sets_language_and_theme(tmp_path):
    client, db_path = _controls_client(tmp_path, [])
    response = client.post("/api/v1/controls", json={"action": "set-language", "language": "sk"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["language"] == "sk"
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("language") == "sk"

    assert client.post("/api/v1/controls", json={"action": "set-language", "language": "xx"}, headers=API_HEADERS).status_code == 400

    response = client.post("/api/v1/controls", json={"action": "set-theme", "theme": "invert"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["theme"] == "invert"
    assert client.post("/api/v1/controls", json={"action": "set-theme", "theme": "neon"}, headers=API_HEADERS).status_code == 400


@pytest.mark.parametrize("code", ["123", "12345", "abcd", "", "²³⁴⁵", "١٢٣٤", "１２３４"])
def test_api_controls_rejects_invalid_sudo_password(tmp_path, code):
    client, db_path = _controls_client(tmp_path, [])
    with db_session(db_path) as conn: before = SettingsRepo(conn).get("sudo_password")
    assert client.post("/api/v1/controls", json={"action": "set-sudo-password", "code": code}, headers=API_HEADERS).status_code == 400
    with db_session(db_path) as conn: assert SettingsRepo(conn).get("sudo_password") == before


def test_api_controls_sets_sudo_password(tmp_path):
    client, db_path = _controls_client(tmp_path, [])
    with db_session(db_path) as conn:
        StateRepo(conn).set("sudo_password_first_boot", "1")
        SettingsRepo(conn).set("sudo_password_is_default", "1")

    response = client.post("/api/v1/controls", json={"action": "set-sudo-password", "code": "4821"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["sudo_password_is_default"] is False
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        assert repo.verify_password("sudo_password", "4821")
        assert repo.get("sudo_password_is_default") == "0"
        assert StateRepo(conn).get("sudo_password_first_boot") is None


def test_api_controls_runs_custom_script_from_the_configured_list_only(tmp_path, monkeypatch):
    scripts_dir = tmp_path / "custom"; scripts_dir.mkdir()
    (scripts_dir / "a.sh").write_text("#!/bin/sh\n")
    monkeypatch.setenv("JAPYSCOPE_CUSTOM_SCRIPTS_DIR", str(scripts_dir))
    triggered = []
    client, _ = _controls_client(tmp_path, triggered)

    response = client.post("/api/v1/controls", json={"action": "run-custom-script", "name": "a.sh"}, headers=API_HEADERS)
    assert response.status_code == 200
    assert triggered == [["/bin/sh", str(scripts_dir / "a.sh")]]

    response = client.post(
        "/api/v1/controls", json={"action": "run-custom-script", "name": "../../etc/passwd"}, headers=API_HEADERS,
    )
    assert response.status_code == 400 and len(triggered) == 1, "only a script already on disk may run"


def test_api_controls_runs_official_script_from_the_verified_list_only(tmp_path, monkeypatch):
    import webui.forms as webui_app
    monkeypatch.setattr(webui_app, "list_official_scripts", lambda: ["cleanup-old-rollbacks.sh"])
    triggered = []
    client, _ = _controls_client(tmp_path, triggered)

    response = client.post(
        "/api/v1/controls", json={"action": "run-official-script", "name": "cleanup-old-rollbacks.sh"}, headers=API_HEADERS,
    )
    assert response.status_code == 200
    assert triggered == [["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", "cleanup-old-rollbacks.sh"]]

    response = client.post(
        "/api/v1/controls", json={"action": "run-official-script", "name": "not-a-real-script.sh"}, headers=API_HEADERS,
    )
    assert response.status_code == 400 and len(triggered) == 1


def test_api_diagnostics_returns_structured_entries(tmp_path, monkeypatch):
    import webui.routes.diagnostics as webui_app
    monkeypatch.setattr(
        webui_app, "collect_journal",
        lambda units, lines: ("Sep 20 12:00:01 pi japyscope-app[1]: ERROR: mount disconnected", ""),
    )
    client, _ = api_authenticated_client(tmp_path)
    data = client.get("/api/v1/diagnostics?unit=app&lines=50").get_json()
    assert data["entries"][0]["level"] == "error"
    assert data["mailto_url"].startswith("mailto:")
    assert "issues/new" in data["issue_url"]


def test_api_logout_ends_the_session(tmp_path):
    client, _ = api_authenticated_client(tmp_path)
    assert client.post("/api/v1/logout", headers=API_HEADERS).get_json() == {"ok": True}
    assert client.get("/api/v1/status").status_code in (302, 401)


def test_concurrent_wrong_codes_cannot_exceed_the_attempt_limit(tmp_path, monkeypatch):
    import threading
    db_path = str(tmp_path / "web.db")
    app = create_app(db_path)
    app.config.update(TESTING=True)
    guesses = []

    def slow_consume(self, code):
        guesses.append(code)
        time.sleep(0.2)  # all racing requests are past the lockout check by now
        return False
    monkeypatch.setattr(AccessCodeRepo, "consume", slow_consume)

    statuses = []
    start = threading.Barrier(20)

    def attempt(index):
        client = app.test_client()
        start.wait()
        statuses.append(client.post("/api/v1/login", json={"code": f"{index:06d}"}, headers=API_HEADERS).status_code)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(20)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()

    assert len(guesses) == 5
    assert sorted(statuses) == [401] * 4 + [429] * 16


@pytest.mark.parametrize("delimiter", [";", "\t"])
def test_catalog_csv_import_accepts_semicolon_and_tab_delimited_files(delimiter):
    from webui.catalog_csv import _parse_catalog_csv
    lines = [
        ["name", "ra", "dec", "type", "note"],
        ["M31", "00:42:44", "+41:16:09", "Galaxy", "Andromeda, the big one"],
        ["M42", "05:35:17", "-05:23:28", "Nebula", ""],
    ]
    text = "\n".join(delimiter.join(line) for line in lines).encode()
    assert _parse_catalog_csv(io.BytesIO(text)) == [
        ("M31", "00:42:44", "+41:16:09", "Galaxy", "Andromeda, the big one"),
        ("M42", "05:35:17", "-05:23:28", "Nebula", ""),
    ]


def test_catalog_csv_import_preserves_object_named_name():
    from webui.catalog_csv import _parse_catalog_csv
    expected = [("Name", "10", "20", "", "")]
    for header in (b"", b" Name , RA , Dec\n"):
        assert _parse_catalog_csv(io.BytesIO(header + b"Name,10,20\n")) == expected


def test_catalog_csv_import_warns_on_header_only(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Import")
    url = f"/catalog/{catalog_id}/import"
    header = b"name,ra,dec\n"
    response = client.post(
        url, data={"csrf_token": csrf(client), "file": (io.BytesIO(header), "objects.csv")},
        follow_redirects=True,
    )
    assert b"Nothing imported" in response.data
    for merge, counts in [("0", {"imported": 0}), ("1", {"inserted": 0, "updated": 0})]:
        response = client.post(
            "/api/v1" + url, headers=API_HEADERS,
            data={"merge": merge, "file": (io.BytesIO(header), "objects.csv")},
        )
        assert response.status_code == 200
        result = response.get_json()
        assert "Nothing imported" in result.pop("warning")
        assert result == {"ok": True, **counts}


def test_catalog_csv_import_keeps_commas_inside_quoted_names():
    from webui.catalog_csv import _parse_catalog_csv
    text = b'name,ra,dec,type,note\n"Pleiades; M45, cluster",03:47:00,+24:07:00,Cluster,\n'
    assert _parse_catalog_csv(io.BytesIO(text)) == [("Pleiades; M45, cluster", "03:47:00", "+24:07:00", "Cluster", "")]


def test_catalog_export_neutralises_spreadsheet_formulas_and_round_trips(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        repo = CatalogRepo(conn)
        catalog_id = repo.create_catalog("Formulas")
        repo.add_item(catalog_id, "=1+1", "00:42:44", "-05:23:28", "@SUM(A1)", "- tonight")
    response = client.get(f"/catalog/{catalog_id}/export")
    row = response.data.decode("utf-8").splitlines()[1]
    assert row == "'=1+1,00:42:44,-05:23:28,'@SUM(A1),'- tonight"

    with db_session(db_path) as conn:
        second_id = CatalogRepo(conn).create_catalog("Formulas copy")
    client.post(
        f"/catalog/{second_id}/import",
        data={"csrf_token": csrf(client), "file": (io.BytesIO(response.data), "export.csv")},
        content_type="multipart/form-data",
    )
    with db_session(db_path) as conn:
        (item,) = CatalogRepo(conn).list_items(second_id)
    assert (item["name"], item["ra"], item["dec"], item["type"], item["note"]) == ("=1+1", "00:42:44", "-05:23:28", "@SUM(A1)", "- tonight")


def test_item_type_and_note_are_capped_at_the_importer_limit(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        catalog_id = CatalogRepo(conn).create_catalog("Long")
    long_note = "n" * 1001
    response = client.post(
        f"/catalog/{catalog_id}/items",
        data={"csrf_token": csrf(client), "name": "M1", "ra": "", "dec": "", "type": "", "note": long_note},
    )
    assert response.status_code == 302
    with db_session(db_path) as conn:
        assert CatalogRepo(conn).list_items(catalog_id) == []

    (tmp_path / "api").mkdir()
    api_client, api_db = api_authenticated_client(tmp_path / "api")
    with db_session(api_db) as conn:
        api_catalog = CatalogRepo(conn).create_catalog("Long")
    for payload in ({"name": "M1", "note": long_note}, {"name": "M1", "type": long_note}):
        response = api_client.post(f"/api/v1/catalog/{api_catalog}/items", json=payload, headers=API_HEADERS)
        assert response.status_code == 400
    ok = api_client.post(f"/api/v1/catalog/{api_catalog}/items", json={"name": "M1", "note": "n" * 1000}, headers=API_HEADERS)
    assert ok.status_code == 200
    item_id = ok.get_json()["id"]
    response = api_client.post(f"/api/v1/catalog/items/{item_id}/edit", json={"name": "M1", "note": long_note}, headers=API_HEADERS)
    assert response.status_code == 400


@pytest.mark.parametrize("value", ["=1+1", "'=1+1", "''@SUM(A1)", "'- tonight", "'plain", "plain", "", "-", "\tindented"])
def test_csv_text_cell_encoding_is_reversible(value):
    from webui.catalog_csv import _csv_text_cell, _csv_text_value
    assert _csv_text_value(_csv_text_cell(value)) == value
