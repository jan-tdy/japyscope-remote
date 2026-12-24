"""#372: sessions are signed cookies, so logout has to be remembered server side."""
import time

from shared.db import AccessCodeRepo, db_session
from tests.test_webui import API_HEADERS, authenticated_client, csrf
from webui.app import create_app


def test_logout_revokes_the_session_cookie_even_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("JAPYSCOPE_SECRET_KEY", "k" * 64)
    client, db_path = authenticated_client(tmp_path)
    stolen = client.get_cookie("session").value
    assert client.get("/status").status_code == 200
    assert client.post("/logout", data={"csrf_token": csrf(client)}).status_code == 302

    for app in (client.application, create_app(db_path)):
        replay = app.test_client()
        replay.set_cookie("session", stolen)
        assert replay.get("/api/v1/session").get_json() == {"authenticated": False}
        assert replay.get("/status").status_code == 302


def test_api_logout_revokes_only_that_session(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    other = client.application.test_client()
    with db_session(db_path) as conn:
        AccessCodeRepo(conn).issue("654321", 60)
    assert other.post("/api/v1/login", json={"code": "654321"}, headers=API_HEADERS).status_code == 200
    assert client.post("/api/v1/logout", headers=API_HEADERS).status_code == 200
    assert client.get("/api/v1/session").get_json() == {"authenticated": False}
    assert other.get("/api/v1/session").get_json() == {"authenticated": True}


def test_session_has_an_absolute_lifetime_and_is_not_extended_by_requests(tmp_path, monkeypatch):
    import webui.security as security

    client, _ = authenticated_client(tmp_path)
    assert "Set-Cookie" not in client.get("/status").headers  # no sliding refresh
    real_time = time.time
    monkeypatch.setattr(security.time, "time", lambda: real_time() + security.SESSION_MAX_AGE_S + 5)
    assert client.get("/api/v1/session").get_json() == {"authenticated": False}


def test_cookie_without_a_session_id_is_not_accepted(tmp_path):
    client, _ = authenticated_client(tmp_path)
    with client.session_transaction() as session:
        del session["sid"]
    assert client.get("/api/v1/session").get_json() == {"authenticated": False}


def test_responses_carry_security_headers_and_are_not_cached(tmp_path):
    # #377
    client, _ = authenticated_client(tmp_path)
    for path in ("/status", "/diagnostics", "/api/v1/session"):
        headers = client.get(path).headers
        assert headers["X-Frame-Options"] == "SAMEORIGIN"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Referrer-Policy"] == "same-origin"
        assert "frame-ancestors 'self'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"
    assert client.get("/sw.js").headers["Cache-Control"] == "no-cache"  # keeps its own policy
