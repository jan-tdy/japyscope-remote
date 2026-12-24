"""HTTP client for Visual Astro's Supabase Edge Functions.

This is the JapyScope Remote <-> Visual Astro telescope-events integration
(JapyScope Remote spec v1.1): a short-lived pairing code shown on the Web UI
Connectors page is entered in Visual Astro, which issues a device token this
device then uses to upload observing events. Kept as a small, self-contained
client (not folded into webui/app.py) so both the pairing flow (Web UI
request/response cycle) and the background offline-queue flush (firmware's
own thread, see firmware/main.py) share one implementation of the HTTP
contract instead of each reinventing it.

Every endpoint lives at ``https://<project-ref>.functions.supabase.co/<name>``
-- a different host than the project's own REST API
(``https://<project-ref>.supabase.co``), which is what Visual Astro's own
``.env``/Web UI settings store as the "project URL". ``_functions_url()``
below derives the former from the latter.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_PROJECT_URL = "https://tbmyxbratepxomskzzsq.supabase.co"
DEFAULT_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InRibXl4YnJhdGVweG9tc2t6enNxIiwi"
    "cm9sZSI6ImFub24iLCJpYXQiOjE3Nzc4ODQxOTAsImV4cCI6MjA5MzQ2MDE5MH0.ZwkV2ztqLMMEZlyVfyqVkh6FMKLdrFq7-fojXywj3OM"
)
REQUEST_TIMEOUT_SECONDS = 10
INGEST_BATCH_SIZE = 25

INGEST_OK = "ok"
# Visual Astro refused the events themselves; sending them again can't succeed.
INGEST_REJECTED = "rejected"
# The device token is revoked or invalid; the owner has to link the device again.
INGEST_UNAUTHORIZED = "unauthorized"
# Network failure, 5xx or any 4xx not about the payload: keep the events and try again next pass.
INGEST_RETRY = "retry"
_PAYLOAD_REJECTED_STATUSES = frozenset({400, 413, 422})
# Set while Visual Astro refuses the stored device token (Connectors page warns).
AUTH_FAILED_SETTING = "visual_astro_auth_failed"


def _functions_url(project_url: str, name: str) -> str:
    ref = project_url.strip().rstrip("/").split("//", 1)[-1].split(".", 1)[0]
    return f"https://{ref}.functions.supabase.co/{name}"


def _iso_utc(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class PairFetchResult:
    status: str  # "pending" | "claimed" | "expired"
    device_token: Optional[str] = None


@dataclass
class PairInitResult:
    pairing_id: str
    code: str


class VisualAstroClient:
    def __init__(self, project_url: str = DEFAULT_PROJECT_URL, anon_key: str = DEFAULT_ANON_KEY):
        self.project_url = project_url
        self.anon_key = anon_key

    def _post(self, name: str, json_body: dict, bearer: Optional[str] = None) -> requests.Response:
        headers = {"apikey": self.anon_key}
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        return requests.post(
            _functions_url(self.project_url, name), json=json_body, headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    def pair_init(self) -> Optional[PairInitResult]:
        """Asks Visual Astro to mint a fresh pairing_id + 6-digit code,
        which this call then displays to the user. Both are generated
        server-side, not here -- telescope-pair-init has no auth (the Pi
        has no Visual Astro user session yet), so a value this device
        picked itself and merely told the server about could be
        pre-empted by anyone else calling the same endpoint first."""
        try:
            response = self._post("telescope-pair-init", {})
            if not response.ok:
                return None
            data = response.json()
            if not isinstance(data, dict):
                return None
            pairing_id, code = data.get("pairing_id"), data.get("code")
            if not isinstance(pairing_id, str) or not isinstance(code, str):
                return None
            return PairInitResult(pairing_id=pairing_id, code=code)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Visual Astro pair-init failed: %s", exc)
            return None

    def pair_fetch(self, pairing_id: str) -> PairFetchResult:
        """Polled from the Connectors page while a pairing code is
        displayed. Any transport failure is reported as still "pending"
        rather than "expired" -- a flaky connection must not make an
        otherwise-valid, still-unclaimed code look dead."""
        try:
            response = self._post("telescope-pair-fetch", {"pairing_id": pairing_id})
            if not response.ok:
                return PairFetchResult(status="expired" if response.status_code == 404 else "pending")
            data = response.json()
            if not isinstance(data, dict):
                return PairFetchResult(status="pending")
            status, token = data.get("status", "pending"), data.get("device_token")
            if not isinstance(status, str):
                status = "pending"
            if not isinstance(token, str) or not token:
                token = None
            return PairFetchResult(status=status, device_token=token)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Visual Astro pair-fetch failed: %s", exc)
            return PairFetchResult(status="pending")

    def revoke(self, device_token: str) -> bool:
        try:
            response = self._post("telescope-revoke", {}, bearer=device_token)
            return response.ok
        except requests.RequestException as exc:
            logger.warning("Visual Astro revoke failed: %s", exc)
            return False

    def ingest(self, device_token: str, events: list[dict]) -> str:
        """One of INGEST_OK / INGEST_REJECTED / INGEST_UNAUTHORIZED / INGEST_RETRY."""
        try:
            response = self._post("telescope-ingest", {"events": events}, bearer=device_token)
        except requests.RequestException as exc:
            logger.warning("Visual Astro ingest failed: %s", exc)
            return INGEST_RETRY
        status = response.status_code
        if response.ok:
            return INGEST_OK
        if status in (401, 403):
            return INGEST_UNAUTHORIZED
        # Only statuses that judge the payload itself drop events; an endpoint-level
        # 4xx (404 undeployed function, 405, ...) keeps them queued until it is fixed.
        if status in _PAYLOAD_REJECTED_STATUSES:
            logger.warning("Visual Astro ingest rejected (HTTP %s): %s", status, response.text[:200])
            return INGEST_REJECTED
        logger.warning("Visual Astro ingest failed (HTTP %s)", status)
        return INGEST_RETRY


def _event_payload(row) -> dict:
    event: dict = {
        "event_id": row["event_id"],
        "object_name": row["object_name"],
        "started_at": _iso_utc(row["started_at"]),
        "ended_at": _iso_utc(row["ended_at"]),
    }
    if row["ra"]:
        event["ra"] = row["ra"]
    if row["dec"]:
        event["dec"] = row["dec"]
    return event


def flush_outbox(conn, client: VisualAstroClient, device_token: str, batch_size: int = INGEST_BATCH_SIZE) -> int:
    """Sends one batch of queued events and removes every row the pass
    settled: uploaded, rejected by Visual Astro, or unserialisable. Returns
    how many rows it removed; 0 means the outbox is empty or the upload has
    to wait for a later pass (network, server or auth failure)."""
    from shared.db import SettingsRepo, TelescopeEventOutboxRepo  # local import: avoids a hard import-time dependency for callers that only need the HTTP client

    repo = TelescopeEventOutboxRepo(conn)
    settings = SettingsRepo(conn)
    rows = repo.list_batch(batch_size)
    if not rows:
        return 0
    settled: list[str] = []
    payloads: list[tuple[str, dict]] = []
    for row in rows:
        try:
            payloads.append((row["event_id"], _event_payload(row)))
        except (OverflowError, OSError, ValueError, TypeError) as exc:
            logger.error("Dropping unserialisable Visual Astro event %s: %s", row["event_id"], exc)
            settled.append(row["event_id"])

    if payloads:
        result = client.ingest(device_token, [event for _, event in payloads])
        if result == INGEST_REJECTED and len(payloads) > 1:
            # One bad event refuses the whole batch: send them singly to find and drop it.
            for event_id, event in payloads:
                single = client.ingest(device_token, [event])
                if single == INGEST_REJECTED:
                    logger.error("Dropping Visual Astro event rejected by the server: %s", event)
                    settled.append(event_id)
                elif single == INGEST_OK:
                    settled.append(event_id)
                else:
                    result = single
                    break
            else:
                result = INGEST_OK
        elif result == INGEST_REJECTED:
            logger.error("Dropping Visual Astro event rejected by the server: %s", payloads[0][1])
            settled.append(payloads[0][0])
            result = INGEST_OK
        elif result == INGEST_OK:
            settled.extend(event_id for event_id, _ in payloads)

        if result == INGEST_UNAUTHORIZED:
            logger.error("Visual Astro refused the device token; the device has to be linked again")
            if settings.get(AUTH_FAILED_SETTING) != "1":
                settings.set(AUTH_FAILED_SETTING, "1")
        elif result == INGEST_OK and settings.get(AUTH_FAILED_SETTING):
            settings.set(AUTH_FAILED_SETTING, "")

    if settled:
        repo.delete_many(settled)
    return len(settled)
