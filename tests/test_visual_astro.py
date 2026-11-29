import os
import tempfile

import pytest

from shared.db import TelescopeEventOutboxRepo, connect, init_db
from shared.db import SettingsRepo
from shared.visual_astro import (
    AUTH_FAILED_SETTING, INGEST_OK, INGEST_REJECTED, INGEST_RETRY, INGEST_UNAUTHORIZED,
    PairFetchResult, PairInitResult, VisualAstroClient, _functions_url, flush_outbox,
)


@pytest.fixture
def conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = connect(path)
    init_db(c)
    yield c
    c.close()
    os.unlink(path)


class FakeResponse:
    def __init__(self, ok=True, status_code=200, json_data=None, text=""):
        self.ok = ok
        self.status_code = status_code
        self._json_data = json_data or {}
        self.text = text

    def json(self):
        return self._json_data


def test_functions_url_derives_functions_host_from_project_url():
    assert _functions_url("https://abc123.supabase.co", "telescope-ingest") == "https://abc123.functions.supabase.co/telescope-ingest"


def test_pair_init_sends_empty_body_and_returns_server_minted_values(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return FakeResponse(ok=True, json_data={"ok": True, "pairing_id": "pairing-1", "code": "123456"})

    monkeypatch.setattr("shared.visual_astro.requests.post", fake_post)
    client = VisualAstroClient(project_url="https://abc123.supabase.co", anon_key="anon-key")
    assert client.pair_init() == PairInitResult(pairing_id="pairing-1", code="123456")
    assert captured["url"] == "https://abc123.functions.supabase.co/telescope-pair-init"
    # Nothing device-chosen crosses the wire here -- pairing_id/code are
    # Visual Astro's own to mint (see pair_init's docstring for why).
    assert captured["json"] == {}
    assert captured["headers"]["apikey"] == "anon-key"
    assert "Authorization" not in captured["headers"]


def test_pair_init_returns_none_on_failure(monkeypatch):
    monkeypatch.setattr(
        "shared.visual_astro.requests.post",
        lambda *a, **k: FakeResponse(ok=False, status_code=500),
    )
    assert VisualAstroClient().pair_init() is None


def test_pair_fetch_claimed_returns_device_token(monkeypatch):
    monkeypatch.setattr(
        "shared.visual_astro.requests.post",
        lambda *a, **k: FakeResponse(ok=True, json_data={"status": "claimed", "device_token": "tok-abc"}),
    )
    result = VisualAstroClient().pair_fetch("pairing-1")
    assert result == PairFetchResult(status="claimed", device_token="tok-abc")


def test_pair_fetch_network_failure_reports_pending_not_expired(monkeypatch):
    import requests

    def raise_error(*a, **k):
        raise requests.RequestException("boom")

    monkeypatch.setattr("shared.visual_astro.requests.post", raise_error)
    result = VisualAstroClient().pair_fetch("pairing-1")
    assert result.status == "pending"


def test_ingest_sends_bearer_token(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["headers"] = headers
        captured["json"] = json
        return FakeResponse(ok=True)

    monkeypatch.setattr("shared.visual_astro.requests.post", fake_post)
    client = VisualAstroClient()
    assert client.ingest("device-token", [{"event_id": "e1"}]) == INGEST_OK
    assert captured["headers"]["Authorization"] == "Bearer device-token"
    assert captured["json"]["events"] == [{"event_id": "e1"}]


def test_flush_outbox_sends_and_removes_rows_on_success(conn, monkeypatch):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0, ra="18h", dec="+45d")
    outbox.enqueue("event-2", "AG Dra", started_at=1200.0, ended_at=1260.0)

    sent_events = []

    class StubClient:
        def ingest(self, device_token, events):
            sent_events.extend(events)
            return INGEST_OK

    sent = flush_outbox(conn, StubClient(), "device-token")
    assert sent == 2
    assert outbox.count() == 0
    assert sent_events[0]["event_id"] == "event-1"
    assert sent_events[0]["ra"] == "18h" and sent_events[0]["dec"] == "+45d"
    assert "ra" not in sent_events[1] and "dec" not in sent_events[1]
    assert sent_events[0]["started_at"] == "1970-01-01T00:16:40Z"


def test_flush_outbox_keeps_rows_on_failure(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0)

    class StubClient:
        def ingest(self, device_token, events):
            return INGEST_RETRY

    sent = flush_outbox(conn, StubClient(), "device-token")
    assert sent == 0
    assert outbox.count() == 1


def test_flush_outbox_noop_when_empty(conn):
    class StubClient:
        def ingest(self, device_token, events):
            raise AssertionError("should not be called with no queued events")

    assert flush_outbox(conn, StubClient(), "device-token") == 0


@pytest.mark.parametrize("status, expected", [
    (400, INGEST_REJECTED), (413, INGEST_REJECTED), (422, INGEST_REJECTED),
    (401, INGEST_UNAUTHORIZED), (403, INGEST_UNAUTHORIZED),
    # Endpoint-level failures (e.g. telescope-ingest not deployed) must never drop queued events.
    (404, INGEST_RETRY), (405, INGEST_RETRY),
    (408, INGEST_RETRY), (429, INGEST_RETRY), (500, INGEST_RETRY), (503, INGEST_RETRY),
])
def test_ingest_classifies_http_failures(monkeypatch, status, expected):
    monkeypatch.setattr(
        "shared.visual_astro.requests.post",
        lambda *a, **kw: FakeResponse(ok=False, status_code=status, text="nope"),
    )
    assert VisualAstroClient().ingest("device-token", [{"event_id": "e1"}]) == expected


def test_ingest_network_failure_is_retried(monkeypatch):
    import requests

    def fail(*a, **kw):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr("shared.visual_astro.requests.post", fail)
    assert VisualAstroClient().ingest("device-token", []) == INGEST_RETRY


def test_rejected_batch_drops_only_the_bad_event_and_delivers_the_rest(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("bad", "Broken", started_at=1000.0, ended_at=1100.0)
    outbox.enqueue("good-1", "V445Her", started_at=1200.0, ended_at=1300.0)
    outbox.enqueue("good-2", "AG Dra", started_at=1400.0, ended_at=1500.0)
    delivered = []

    class StubClient:
        def ingest(self, device_token, events):
            if any(e["event_id"] == "bad" for e in events):
                return INGEST_REJECTED
            delivered.extend(e["event_id"] for e in events)
            return INGEST_OK

    assert flush_outbox(conn, StubClient(), "device-token") == 3
    assert outbox.count() == 0
    assert delivered == ["good-1", "good-2"]


def test_transient_failure_while_isolating_a_rejection_keeps_the_rest(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("bad", "Broken", started_at=1000.0, ended_at=1100.0)
    outbox.enqueue("later", "V445Her", started_at=1200.0, ended_at=1300.0)

    class StubClient:
        def ingest(self, device_token, events):
            if len(events) > 1 or events[0]["event_id"] == "bad":
                return INGEST_REJECTED
            return INGEST_RETRY

    assert flush_outbox(conn, StubClient(), "device-token") == 1
    assert [row["event_id"] for row in outbox.list_batch(10)] == ["later"]


def test_unauthorized_keeps_events_and_flags_the_link(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("event-1", "V445Her", started_at=1000.0, ended_at=1100.0)
    settings = SettingsRepo(conn)

    class Unauthorized:
        def ingest(self, device_token, events):
            return INGEST_UNAUTHORIZED

    assert flush_outbox(conn, Unauthorized(), "device-token") == 0
    assert outbox.count() == 1
    assert settings.get(AUTH_FAILED_SETTING) == "1"

    class Accepted:
        def ingest(self, device_token, events):
            return INGEST_OK

    assert flush_outbox(conn, Accepted(), "device-token") == 1
    assert settings.get(AUTH_FAILED_SETTING) == ""


def test_unserialisable_row_is_dropped_without_blocking_the_batch(conn):
    outbox = TelescopeEventOutboxRepo(conn)
    outbox.enqueue("huge", "Broken", started_at=1e20, ended_at=1e20)
    outbox.enqueue("good", "V445Her", started_at=1200.0, ended_at=1300.0)
    delivered = []

    class StubClient:
        def ingest(self, device_token, events):
            delivered.extend(e["event_id"] for e in events)
            return INGEST_OK

    assert flush_outbox(conn, StubClient(), "device-token") == 2
    assert outbox.count() == 0
    assert delivered == ["good"]
