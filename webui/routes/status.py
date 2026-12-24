"""Routes: status."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for

from shared.db import SettingsRepo, StateRepo, db_session

from webui.forms import _json_payload, _public_state, _text
from webui.security import auth_required
from webui.alerts import FATAL_ALERT_ACK_SETTING, _fatal_alert
from webui.sysinfo import get_system_telemetry, indi_process_status


def register(app: Flask) -> None:
    @app.route("/status", methods=["GET", "POST"])
    @auth_required
    def status():
        if request.method == "POST":
            session["live_position"] = request.form.get("action") == "start"
            return redirect(url_for("status"))
        with db_session(app.config["DATABASE"]) as conn:
            state_repo = StateRepo(conn)
            values = _public_state(state_repo.all())
            # diagnostics_polled_at is written unconditionally on every
            # successful _refresh_diagnostics() read -- unlike the actual
            # value keys (indi_time_utc etc.), which only write when the
            # value changed, and so would freeze this timestamp if the
            # driver kept reporting the same TIME_UTC. None means never
            # successfully polled.
            diagnostics_at = state_repo.get_updated_at("diagnostics_polled_at")
        diagnostics_label = (
            datetime.fromtimestamp(diagnostics_at, tz=timezone.utc).strftime("%H:%M:%S UTC")
            if diagnostics_at is not None else "never"
        )
        return render_template(
            "status.html", state=values, live=session.get("live_position", False), indi=indi_process_status(),
            diagnostics_updated_at=diagnostics_label,
        )

    @app.route("/api/v1/status", methods=["GET", "POST"])
    @auth_required
    def api_status():
        if request.method == "POST":
            payload = _json_payload()
            session["live_position"] = payload.get("action") == "start"
        with db_session(app.config["DATABASE"]) as conn:
            state = _public_state(StateRepo(conn).all())
        return jsonify(
            state=state,
            indi=indi_process_status(),
            live=session.get("live_position", False),
            telemetry=get_system_telemetry(),
        )

    @app.route("/alerts/dismiss", methods=["POST"])
    @auth_required
    def dismiss_fatal_alert():
        alert_id = request.form.get("id", "").strip()
        if not alert_id or len(alert_id) > 200:
            abort(400, "Missing alert id")  # an empty id would overwrite the acknowledgement
        with db_session(app.config["DATABASE"]) as conn:
            SettingsRepo(conn).set(FATAL_ALERT_ACK_SETTING, alert_id)
        return redirect(url_for("status"))

    @app.route("/api/v1/alerts")
    @auth_required
    def api_alerts():
        with db_session(app.config["DATABASE"]) as conn:
            return jsonify(fatal=_fatal_alert(conn))

    @app.route("/api/v1/alerts/dismiss", methods=["POST"])
    @auth_required
    def api_dismiss_fatal_alert():
        alert_id = _text(_json_payload().get("id")).strip()
        if not alert_id or len(alert_id) > 200:
            return jsonify(error="Missing alert id"), 400
        with db_session(app.config["DATABASE"]) as conn:
            SettingsRepo(conn).set(FATAL_ALERT_ACK_SETTING, alert_id)
        return jsonify(ok=True)
