"""Routes: connectors."""
from __future__ import annotations

import time
from urllib.parse import urlsplit

from flask import Flask, flash, jsonify, redirect, render_template, url_for

from shared.db import SettingsRepo, TelescopeEventOutboxRepo, TelescopePairingRepo, db_session
from shared.visual_astro import AUTH_FAILED_SETTING as VISUAL_ASTRO_AUTH_FAILED_SETTING, VisualAstroClient

from webui.security import auth_required
from webui.sysinfo import _local_ip


# How long a Visual Astro pairing code stays valid once shown on the
# Connectors page (TelescopePairingRepo.start()'s ttl_seconds).
VISUAL_ASTRO_PAIRING_TTL_SECONDS = 600


# Visual Astro's own web app, for the Connectors page's "Open" link.
VISUAL_ASTRO_WEB_URL = "https://visastro-dev.bombol.space"


def _visual_astro_web_url(settings: SettingsRepo) -> str:
    """The web app that matches this device's backend: a device pointed at another Visual Astro
    project (visual_astro_project_url) sets visual_astro_web_url as well. Anything that is not a
    plain https URL falls back to the default."""
    configured = (settings.get("visual_astro_web_url", "") or "").strip()
    parts = urlsplit(configured)
    if parts.scheme == "https" and parts.hostname and "@" not in parts.netloc:
        return configured.rstrip("/")
    return VISUAL_ASTRO_WEB_URL


def _visual_astro_client(settings: SettingsRepo) -> VisualAstroClient:
    return VisualAstroClient(
        project_url=settings.get("visual_astro_project_url", "") or VisualAstroClient().project_url,
        anon_key=settings.get("visual_astro_anon_key", "") or VisualAstroClient().anon_key,
    )


def register(app: Flask) -> None:
    @app.route("/connectors")
    @auth_required
    def connectors():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            linked = bool(settings.get("visual_astro_device_token"))
            auth_failed = linked and settings.get(VISUAL_ASTRO_AUTH_FAILED_SETTING) == "1"
            pairing = TelescopePairingRepo(conn).current()
            queued = TelescopeEventOutboxRepo(conn).count()
            web_url = _visual_astro_web_url(settings)
        remaining = max(0, int(pairing["expires_at"] - time.time())) if pairing is not None else 0
        return render_template(
            "connectors.html",
            visual_astro_linked=linked,
            visual_astro_auth_failed=auth_failed,
            visual_astro_queued=queued,
            visual_astro_code=(pairing["code"] if pairing is not None else None),
            visual_astro_remaining=remaining,
            visual_astro_web_url=web_url,
            device_ip=_local_ip(),
        )

    @app.route("/connectors/visual-astro/start", methods=["POST"])
    @auth_required
    def visual_astro_pair_start():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            client = _visual_astro_client(settings)
            # pairing_id and code are both minted by Visual Astro itself, not
            # here -- telescope-pair-init has no auth, so a value this device
            # picked and merely reported the hash of could be pre-empted by
            # anyone else calling the same endpoint first (see its docstring).
            result = client.pair_init()
            if result is None:
                flash("Could not reach Visual Astro — check the network and try again.", "error")
                return redirect(url_for("connectors"))
            TelescopePairingRepo(conn).start(result.pairing_id, result.code, VISUAL_ASTRO_PAIRING_TTL_SECONDS)
        return redirect(url_for("connectors"))

    @app.route("/connectors/visual-astro/poll", methods=["POST"])
    @auth_required
    def visual_astro_pair_poll():
        with db_session(app.config["DATABASE"]) as conn:
            pairing_repo = TelescopePairingRepo(conn)
            pairing = pairing_repo.current()
            if pairing is None:
                return jsonify(status="expired")
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_fetch(pairing["pairing_id"])
            if result.status == "claimed" and result.device_token:
                settings.set("visual_astro_device_token", result.device_token)
                settings.set("visual_astro_linked_at", str(time.time()))
                settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
                pairing_repo.clear()
                return jsonify(status="claimed")
            if result.status == "expired":
                pairing_repo.clear()
                return jsonify(status="expired")
        return jsonify(status="pending")

    @app.route("/connectors/visual-astro/disconnect", methods=["POST"])
    @auth_required
    def visual_astro_disconnect():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            token = settings.get("visual_astro_device_token")
            if token:
                # Best-effort: the local link is cleared either way below --
                # a revoke that fails to reach Visual Astro must not leave
                # the owner stuck "connected" here with no way out.
                _visual_astro_client(settings).revoke(token)
            settings.set("visual_astro_device_token", "")
            settings.set("visual_astro_linked_at", "")
            settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
        flash("Visual Astro disconnected.", "ok")
        return redirect(url_for("connectors"))

    @app.route("/api/v1/connectors")
    @auth_required
    def api_connectors():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            linked = bool(settings.get("visual_astro_device_token"))
            auth_failed = linked and settings.get(VISUAL_ASTRO_AUTH_FAILED_SETTING) == "1"
            pairing = TelescopePairingRepo(conn).current()
            outbox = TelescopeEventOutboxRepo(conn)
            queued = outbox.count()
            queued_events = [
                {"object": row["object_name"], "started_at": row["started_at"], "ended_at": row["ended_at"]}
                for row in outbox.list_batch(25)
            ]
            web_url = _visual_astro_web_url(settings)
        remaining = max(0, int(pairing["expires_at"] - time.time())) if pairing is not None else 0
        return jsonify(
            visual_astro={
                "linked": linked,
                "auth_failed": auth_failed,
                "queued": queued,
                "queued_events": queued_events,
                "code": pairing["code"] if pairing is not None else None,
                "remaining": remaining,
                "web_url": web_url,
            },
            device_ip=_local_ip(),
        )

    @app.route("/api/v1/connectors/visual-astro/start", methods=["POST"])
    @auth_required
    def api_visual_astro_pair_start():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_init()
            if result is None:
                return jsonify(error="Could not reach Visual Astro — check the network and try again."), 502
            TelescopePairingRepo(conn).start(result.pairing_id, result.code, VISUAL_ASTRO_PAIRING_TTL_SECONDS)
        return jsonify(code=result.code, remaining=VISUAL_ASTRO_PAIRING_TTL_SECONDS)

    @app.route("/api/v1/connectors/visual-astro/poll", methods=["POST"])
    @auth_required
    def api_visual_astro_pair_poll():
        with db_session(app.config["DATABASE"]) as conn:
            pairing_repo = TelescopePairingRepo(conn)
            pairing = pairing_repo.current()
            if pairing is None:
                return jsonify(status="expired")
            settings = SettingsRepo(conn)
            result = _visual_astro_client(settings).pair_fetch(pairing["pairing_id"])
            if result.status == "claimed" and result.device_token:
                settings.set("visual_astro_device_token", result.device_token)
                settings.set("visual_astro_linked_at", str(time.time()))
                settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
                pairing_repo.clear()
                return jsonify(status="claimed")
            if result.status == "expired":
                pairing_repo.clear()
                return jsonify(status="expired")
        return jsonify(status="pending")

    @app.route("/api/v1/connectors/visual-astro/disconnect", methods=["POST"])
    @auth_required
    def api_visual_astro_disconnect():
        with db_session(app.config["DATABASE"]) as conn:
            settings = SettingsRepo(conn)
            token = settings.get("visual_astro_device_token")
            if token:
                _visual_astro_client(settings).revoke(token)
            settings.set("visual_astro_device_token", "")
            settings.set("visual_astro_linked_at", "")
            settings.set(VISUAL_ASTRO_AUTH_FAILED_SETTING, "")
        return jsonify(ok=True)
