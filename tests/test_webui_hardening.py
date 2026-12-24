"""Input validation and hardening found in the 2026-12-24 bug hunt (#373-#380)."""
import pytest

from shared.db import CatalogRepo, SettingsRepo, StateRepo, db_session
from shared.visual_astro import PairFetchResult, VisualAstroClient
from tests.test_webui import API_HEADERS, authenticated_client, csrf
from webui.catalog_csv import MAX_CATALOG_ITEMS
from webui.forms import valid_mount_host
from webui.journal import redact_secrets


# ---- #375 -----------------------------------------------------------------
@pytest.mark.parametrize("host,expected", [
    ("192.168.4.1", True),
    ("::1", True),
    ("fe80::1%wlan0", True),
    ("fe80::1%a\nb;PORT=1", False),
    ("fe80::1%a;b", False),
    ("::1%" + "x" * 3000, False),
    ("192.168.4.1%eth0", False),  # scope ids only belong to IPv6
    ("fe80::1%%", False),
    ("", False),
    ("not-an-ip", False),
])
def test_valid_mount_host(host, expected):
    assert valid_mount_host(host) is expected


def test_mount_host_is_validated_in_both_routes(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    bad = "fe80::1%a\nb;PORT=1"
    response = client.post("/api/v1/controls", json={"action": "configure-mount-wifi", "mount_wifi_host": bad}, headers=API_HEADERS)
    assert response.status_code == 400
    client.post("/system", data={"csrf_token": csrf(client), "action": "configure-mount-wifi", "mount_wifi_host": bad})
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("mount_wifi_host") != bad


# ---- #376 -----------------------------------------------------------------
@pytest.mark.parametrize("value", ["1_0", "١٢", "١٢.5", "nan", "1e", "--1", ""])
def test_settings_reject_numbers_python_would_parse_but_a_form_cannot_show(tmp_path, value):
    client, db_path = authenticated_client(tmp_path)
    response = client.post("/api/v1/settings", json={"latitude": value}, headers=API_HEADERS)
    assert response.status_code == 400
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("latitude") != value


def test_settings_still_accept_ordinary_numbers(tmp_path):
    client, _ = authenticated_client(tmp_path)
    for value in ("37.5", "-4", "+12.25", ".5", "1e1"):
        assert client.post("/api/v1/settings", json={"longitude": value}, headers=API_HEADERS).status_code == 200


# ---- #378 -----------------------------------------------------------------
def test_alert_dismiss_without_a_usable_id_keeps_the_acknowledgement(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    assert client.post("/api/v1/alerts/dismiss", json={"id": "1700000000.0"}, headers=API_HEADERS).status_code == 200
    for body in ({}, {"id": None}, {"id": "  "}, {"id": ["x"]}):
        assert client.post("/api/v1/alerts/dismiss", json=body, headers=API_HEADERS).status_code == 400
    assert client.post("/api/v1/alerts/dismiss", data="{not json", content_type="application/json", headers=API_HEADERS).status_code == 400
    assert client.post("/alerts/dismiss", data={"csrf_token": csrf(client)}).status_code == 400
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("fatal_alert_ack") == "1700000000.0"


# ---- #379 -----------------------------------------------------------------
def test_set_many_is_all_or_nothing(tmp_path):
    db_path = str(tmp_path / "web.db")
    with db_session(db_path) as conn:
        repo = SettingsRepo(conn)
        repo.set("latitude", "1")
        with pytest.raises(Exception):
            repo.set_many({"latitude": "2", "zz_other": object()})
    with db_session(db_path) as conn:
        assert SettingsRepo(conn).get("latitude") == "1"
        assert SettingsRepo(conn).get("zz_other") is None


def test_set_many_writes_every_value(tmp_path):
    with db_session(str(tmp_path / "web.db")) as conn:
        repo = SettingsRepo(conn)
        repo.set_many({"a": "1", "b": "2"})
        repo.set_many({"a": "3"})
        assert (repo.get("a"), repo.get("b")) == ("3", "2")


# ---- #380 -----------------------------------------------------------------
@pytest.mark.parametrize("line,secret", [
    ('{"password": "hunter2"}', "hunter2"),
    ("{'psk': 'abc def'}", "abc"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("access code 123456 shown", "123456"),
    ("ran wifi --password s3cret --ssid x", "s3cret"),
    ("sudo_password=hunter2", "hunter2"),
    ("token: abc123", "abc123"),
])
def test_redact_secrets_covers_common_formats(line, secret):
    assert secret not in redact_secrets(line)
    assert "<redacted>" in redact_secrets(line)


def test_redact_secrets_leaves_ordinary_lines_alone():
    line = "japyscope-app[1]: INFO tracking started at 12:00 (passed: 3)"
    assert redact_secrets(line) == line


def test_diagnostics_page_and_api_redact_the_journal(tmp_path, monkeypatch):
    import webui.routes.diagnostics as diagnostics
    monkeypatch.setattr(diagnostics, "collect_journal", lambda units, lines: ("Oct 29 10:00:00 pi japyscope-app[1]: password=hunter2", ""))
    client, _ = authenticated_client(tmp_path)
    assert "hunter2" not in client.get("/diagnostics").get_data(as_text=True)
    assert "hunter2" not in client.get("/api/v1/diagnostics").get_data(as_text=True)


# ---- #373 -----------------------------------------------------------------
class _Reply:
    ok = True
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


@pytest.mark.parametrize("body", [[], None, "text", 5])
def test_visual_astro_ignores_a_reply_that_is_not_a_json_object(monkeypatch, body):
    monkeypatch.setattr("shared.visual_astro.requests.post", lambda *a, **k: _Reply(body))
    client = VisualAstroClient(project_url="https://abc123.supabase.co", anon_key="anon")
    assert client.pair_init() is None
    assert client.pair_fetch("p") == PairFetchResult(status="pending")


@pytest.mark.parametrize("token", [{"a": 1}, 12345, "", None])
def test_visual_astro_only_accepts_a_non_empty_string_token(monkeypatch, token):
    monkeypatch.setattr("shared.visual_astro.requests.post", lambda *a, **k: _Reply({"status": "claimed", "device_token": token}))
    client = VisualAstroClient(project_url="https://abc123.supabase.co", anon_key="anon")
    assert client.pair_fetch("p").device_token is None


# ---- #374 -----------------------------------------------------------------
def test_catalog_size_is_capped_for_adds_and_imports(tmp_path):
    client, db_path = authenticated_client(tmp_path)
    with db_session(db_path) as conn:
        repo = CatalogRepo(conn)
        catalog_id = repo.create_catalog("Big")
        repo.add_items(catalog_id, [(f"o{i}", "", "", "", "") for i in range(MAX_CATALOG_ITEMS - 1)])
    url = f"/api/v1/catalog/{catalog_id}/items"
    assert client.post(url, json={"name": "last"}, headers=API_HEADERS).status_code == 200
    assert client.post(url, json={"name": "one too many"}, headers=API_HEADERS).status_code == 409
    client.post(f"/catalog/{catalog_id}/items", data={"csrf_token": csrf(client), "name": "html too many"})
    import io
    upload = {"file": (io.BytesIO(b"name\nextra\n"), "x.csv")}
    assert client.post(f"/api/v1/catalog/{catalog_id}/import", data=upload, headers=API_HEADERS,
                       content_type="multipart/form-data").status_code == 400
    with db_session(db_path) as conn:
        assert CatalogRepo(conn).count_items(catalog_id) == MAX_CATALOG_ITEMS
