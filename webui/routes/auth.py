"""Routes: auth."""
from __future__ import annotations

import ipaddress
import logging
import secrets
import subprocess
import threading
import time
from typing import Optional

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, session, url_for

from shared.db import AccessCodeRepo, SettingsRepo, db_session
from shared.netinfo import hotspot_active

from webui.forms import WIFI_CREDENTIALS_MESSAGE, _json_payload, _text, _wifi_credentials_valid
from webui.security import auth_required
from webui.sysinfo import request_access_code_wake

logger = logging.getLogger(__name__)


MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_SECONDS = 30


def register(app: Flask, wifi_configurator) -> None:
    attempts: dict[str, dict[str, float]] = {}
    attempts_lock = threading.Lock()

    def consume_access_code(code: str, address: str) -> tuple[bool, Optional[str], int]:
        """Validates+consumes a login code under the per-address lockout
        shared by the HTML login page and the JSON API. Returns
        (ok, error_message, http_status); error_message is None on success."""
        now = time.monotonic()
        with attempts_lock:
            for stale_address, stale_record in list(attempts.items()):
                if now - stale_record.get("last_attempt", now) > 600:
                    del attempts[stale_address]
            record = attempts.setdefault(address, {"count": 0, "until": 0, "last_attempt": now})
            record["last_attempt"] = now
            if record["until"] > now:
                return False, f"Locked out. Try again in {int(record['until'] - now) + 1}s.", 429
            # The attempt is counted before the code is checked: concurrent
            # requests that all pass the lock test above must not each get a
            # free guess while the first ones are still in the database.
            record["count"] += 1
            attempt = record["count"]
            if attempt > MAX_LOGIN_ATTEMPTS:
                return False, "Too many attempts in progress. Try again shortly.", 429
        with db_session(app.config["DATABASE"]) as conn:
            codes = AccessCodeRepo(conn)
            codes.purge_expired()
            valid = bool(code) and codes.consume(code)
        with attempts_lock:
            record = attempts[address]
            if not valid:
                if attempt >= MAX_LOGIN_ATTEMPTS:
                    record.update(count=0, until=now + LOCKOUT_SECONDS)
                    return False, "5 wrong attempts — locked out for 30 seconds.", 429
                return False, f"Wrong or expired code ({attempt}/5 attempts).", 401
            record.update(count=0, until=0, last_attempt=now)
        return True, None, 200

    @app.route("/", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            if not session.get("authenticated"):
                with db_session(app.config["DATABASE"]) as conn:
                    request_access_code_wake(conn)
            return render_template("login.html")
        address = request.remote_addr or "unknown"
        code = request.form.get("code", "").strip()
        ok, message, status = consume_access_code(code, address)
        if not ok:
            flash(message, "error")
            return render_template("login.html"), status
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        session["csrf_token"] = secrets.token_urlsafe(24)
        return redirect(url_for("status"))

    @app.route("/logout", methods=["POST"])
    @auth_required
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        try:
            client_ip = ipaddress.ip_address(request.remote_addr or "")
        except ValueError:
            abort(403)
        # Unauthenticated page that can re-point the device's Wi-Fi: only
        # reachable from the hotspot subnet *and* only while this device is
        # actually the hotspot (it holds 192.168.4.1), not on any LAN that
        # happens to use 192.168.4.0/24.
        if not app.testing and (client_ip not in ipaddress.ip_network("192.168.4.0/24") or not hotspot_active()):
            abort(403)
        if request.method == "POST":
            ssid = request.form.get("ssid", "").strip()
            password = request.form.get("password", "")
            if not _wifi_credentials_valid(ssid, password):
                flash(WIFI_CREDENTIALS_MESSAGE, "error")
            else:
                try:
                    wifi_configurator(ssid, password)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.error("WIFI-001 Wi-Fi configuration failed: %s", exc)
                    flash("Wi-Fi configuration failed; check Diagnostics.", "error")
                else:
                    with db_session(app.config["DATABASE"]) as conn:
                        repo = SettingsRepo(conn)
                        repo.set("wifi_ssid", ssid)
                        repo.set("wifi_active_slot", "primary")
                    flash(f"Connecting to {ssid}. Rejoin that network to continue.", "ok")
        return render_template("setup.html")

    # ------------------------------------------------------------------
    # JSON API for the native Android app (android/). Same session-cookie
    # auth and database as the pages above; see ANDROID_API_HEADER for why
    # these skip the form csrf_token check instead of requiring one.
    # ------------------------------------------------------------------

    @app.route("/api/v1/session")
    def api_session():
        authenticated = bool(session.get("authenticated"))
        if not authenticated:
            with db_session(app.config["DATABASE"]) as conn:
                request_access_code_wake(conn)
        return jsonify(authenticated=authenticated)

    @app.route("/api/v1/login", methods=["POST"])
    def api_login():
        payload = _json_payload()
        code = _text(payload.get("code")).strip()
        ok, message, status = consume_access_code(code, request.remote_addr or "unknown")
        if not ok:
            return jsonify(error=message), status
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        return jsonify(ok=True)

    @app.route("/api/v1/logout", methods=["POST"])
    @auth_required
    def api_logout():
        session.clear()
        return jsonify(ok=True)
