"""Server-rendered JapyScope administration UI."""
from __future__ import annotations

import argparse
import logging
import os
import secrets
from datetime import timedelta
from typing import Callable, Optional

from flask import Flask, jsonify, request, send_from_directory, session

from shared.db import AccessCodeRepo, SettingsRepo, db_session
from webui.forms import _RowIdConverter
from webui.routes import auth, catalog, connectors, diagnostics, settings, status, system
from webui.security import session_authenticated, verify_csrf
from webui.alerts import _fatal_alert
from webui.sysinfo import _default_action_runner, _default_wifi_configurator, get_system_telemetry

MAX_UPLOAD_BYTES = 1_000_000


def create_app(
    db_path: Optional[str] = None,
    wifi_configurator: Callable[..., None] = _default_wifi_configurator,
    action_runner: Callable[[list[str]], None] = _default_action_runner,
) -> Flask:
    app = Flask(__name__)
    app.url_map.converters["rowid"] = _RowIdConverter
    app.config.update(
        DATABASE=db_path or os.environ.get("JAPYSCOPE_DB_PATH", "/var/lib/japyscope/japyscope.db"),
        # Whatever level this process actually started at (main()'s --log-level/
        # JAPYSCOPE_LOG_LEVEL, via logging.basicConfig() before create_app() is
        # called) -- settings()'s debug_logging toggle restores this on turn-off
        # rather than hardcoding INFO.
        BASE_LOG_LEVEL=logging.getLogger().level,
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SECRET_KEY=os.environ.get("JAPYSCOPE_SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # 14 days: long enough that a legitimate user (Android app or browser) isn't bounced back
        # to the access-code screen between visits, short enough to bound a stolen cookie's
        # lifetime; webui.security enforces it as an absolute limit from the signed `iat`
        # stamp and records logged-out session ids server side (the cookie is stateless).
        # JAPYSCOPE_SECRET_KEY is persistent (install.sh), so a restart does not end sessions.
        PERMANENT_SESSION_LIFETIME=timedelta(days=14),
        SESSION_REFRESH_EACH_REQUEST=False,
        # release.yml packs the signed Android app into the release tree next to webui/.
        ANDROID_APP_DIR=os.environ.get(
            "JAPYSCOPE_ANDROID_APP_DIR",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "android-app"),
        ),
    )
    # A service restart while Settings -> Debug logging was already on must
    # not silently drop back to the process's base level until the next
    # unrelated settings() save happens to run.
    with db_session(app.config["DATABASE"]) as conn:
        if SettingsRepo(conn).get("debug_logging", "0") == "1":
            logging.getLogger().setLevel(logging.DEBUG)
    app.before_request(verify_csrf)

    @app.after_request
    def security_headers(response):
        # SAMEORIGIN, not DENY: the browser simulator (simulator/) shows this UI in a same-origin iframe.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.endpoint != "static":  # pages, logs and API replies must not sit in a shared browser cache
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.errorhandler(413)
    def payload_too_large(error):
        # The Android app (and any API client) expects JSON errors, not Werkzeug's HTML page.
        if request.path.startswith("/api/"):
            return jsonify(error=f"Upload too large (max {MAX_UPLOAD_BYTES // 1_000_000} MB)"), 413
        return error

    @app.context_processor
    def common_template_values():
        token = session.setdefault("csrf_token", secrets.token_urlsafe(24))
        fatal_alert = None
        if session_authenticated():
            with db_session(app.config["DATABASE"]) as conn:
                fatal_alert = _fatal_alert(conn)
        return {
            "fatal_alert": fatal_alert,
            "csrf_token": token,
            "telemetry": get_system_telemetry(),
            # Set by the Android wrapper app's WebView (see android/), which
            # appends this token to its User-Agent so templates can drop the
            # in-page header/chrome that the native app already provides.
            "app_mode": "JapyScopeApp/" in request.headers.get("User-Agent", ""),
        }

    @app.route("/healthz")
    def healthz():
        with db_session(app.config["DATABASE"]) as conn:
            conn.execute("SELECT 1").fetchone()
        return jsonify(status="ok")

    # Unauthenticated: the Android app checks for its own update before anyone logs in.
    @app.route("/app/version.json")
    def android_app_version():
        response = send_from_directory(app.config["ANDROID_APP_DIR"], "version.json", mimetype="application/json")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.route("/app/latest.apk")
    def android_app_apk():
        return send_from_directory(
            app.config["ANDROID_APP_DIR"], "japyscope.apk",
            mimetype="application/vnd.android.package-archive",
            as_attachment=True, download_name="japyscope.apk",
        )

    @app.route("/sw.js")
    def service_worker():
        # Served at the site root, not /static/sw.js: a service worker's
        # maximum allowed scope defaults to its own script's directory,
        # and Flask's static route sends no Service-Worker-Allowed header
        # to widen it -- base.html registers this with scope '/', which
        # the browser rejects outright unless the script itself already
        # lives at '/'.
        response = send_from_directory(app.static_folder, "sw.js")
        response.headers["Cache-Control"] = "no-cache"
        return response

    auth.register(app, wifi_configurator)
    status.register(app)
    catalog.register(app)
    connectors.register(app)
    settings.register(app)
    diagnostics.register(app)
    system.register(app, wifi_configurator, action_runner)

    if os.environ.get("JAPYSCOPE_DEV_MODE") == "1":
        @app.cli.command("gen-code")
        def gen_code_command():
            """Dev/test only (requires JAPYSCOPE_DEV_MODE=1): generate a
            Web UI access code over SSH, without the physical e-ink
            controller. Mirrors exactly what Menu -> Wi-Fi / Web Access
            does on real hardware (firmware/ui/controller.py) — a random
            6-digit code, valid 10 minutes."""
            code = f"{secrets.randbelow(900000) + 100000}"
            with db_session(app.config["DATABASE"]) as conn:
                AccessCodeRepo(conn).issue(code, 600)
            print(f"Web UI access code: {code} (valid 10 minutes)")

    return app


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="JapyScope Remote Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db")
    parser.add_argument(
        "--log-level",
        default=os.environ.get("JAPYSCOPE_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Overridable via JAPYSCOPE_LOG_LEVEL (e.g. in /etc/japyscope/environment), same as "
        "firmware/main.py -- Settings -> Debug logging raises this at runtime without restarting.",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    create_app(args.db).run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
