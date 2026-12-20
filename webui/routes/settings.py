"""Routes: settings."""
from __future__ import annotations

import logging

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, url_for

from firmware.ui.menu import MENU_KEYS, MENU_ORDER_SETTING, menu_order, serialize_menu_order
from shared.db import HARDWARE_COMPONENTS, SettingsRepo, db_session

from webui.forms import SETTINGS_FIELDS, TOGGLE_FIELDS, _json_payload, _menu_items, _public_settings, _toggle_value, validate_settings_form
from webui.security import auth_required


def register(app: Flask) -> None:
    def _apply_debug_logging(enabled: bool) -> None:
        logging.getLogger().setLevel(logging.DEBUG if enabled else app.config["BASE_LOG_LEVEL"])

    @app.route("/settings", methods=["GET", "POST"])
    @auth_required
    def settings():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                submitted, errors = validate_settings_form(request.form)
                toggles = {f"hw_sim_{name}": "1" if request.form.get(f"hw_sim_{name}") == "1" else "0" for name in HARDWARE_COMPONENTS}
                toggles["joystick_enabled"] = "1" if request.form.get("joystick_enabled") == "1" else "0"
                toggles["debug_logging"] = "1" if request.form.get("debug_logging") == "1" else "0"
                if errors:
                    # Nothing is saved; the form comes back with what was typed so it can be fixed.
                    for message in errors:
                        flash(message, "error")
                    values = {**repo.all(), **submitted, **toggles}
                    return render_template(
                        "settings.html", settings=values, hardware_components=HARDWARE_COMPONENTS,
                        menu_items=_menu_items(repo),
                    ), 400
                for key, value in {**submitted, **toggles}.items():
                    repo.set(key, value)
                # Applies to this process immediately -- the controller is a
                # separate process that picks up the same setting on its own
                # slow poll (see ControllerUI._poll_debug_logging()).
                _apply_debug_logging(toggles["debug_logging"] == "1")
                flash("Settings saved. Restart the controller for hardware changes to take effect.", "ok")
                return redirect(url_for("settings"))
            values = repo.all()
            items = _menu_items(repo)
        return render_template("settings.html", settings=values, hardware_components=HARDWARE_COMPONENTS, menu_items=items)

    @app.route("/settings/menu-order", methods=["POST"])
    @auth_required
    def settings_menu_order():
        key = request.form.get("key", "")
        move = request.form.get("move", "")
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            order = list(menu_order(repo.get(MENU_ORDER_SETTING, "")))
            if move == "reset":
                order = list(MENU_KEYS)
            elif key in order and move in ("up", "down"):
                index = order.index(key)
                other = index - 1 if move == "up" else index + 1
                if 0 <= other < len(order):
                    order[index], order[other] = order[other], order[index]
            else:
                abort(400)
            repo.set(MENU_ORDER_SETTING, serialize_menu_order(order))
        flash("Menu order saved. Restart the controller (System page) to apply it.", "ok")
        return redirect(url_for("settings") + "#menu-order")

    @app.route("/api/v1/settings", methods=["GET", "POST"])
    @auth_required
    def api_settings():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                values_in: dict[str, str] = {}
                for key in SETTINGS_FIELDS:
                    if key in payload:
                        values_in[key] = str(payload[key])
                toggle_errors: list[str] = []
                for key in TOGGLE_FIELDS:
                    if key in payload:
                        flag = _toggle_value(payload[key])
                        if flag is None:
                            toggle_errors.append(f"{key} must be true or false.")
                        else:
                            values_in[key] = "1" if flag else "0"
                if toggle_errors:
                    return jsonify(errors=toggle_errors), 400
                submitted, errors = validate_settings_form(values_in)
                if errors:
                    return jsonify(errors=errors), 400
                # Only what the client sent is written: a partial update must
                # not switch off the toggles it left out.
                toggles = {key: values_in[key] for key in TOGGLE_FIELDS if key in values_in}
                for key, value in {**submitted, **toggles}.items():
                    repo.set(key, value)
                if "debug_logging" in toggles:
                    _apply_debug_logging(toggles["debug_logging"] == "1")
            return jsonify(settings=_public_settings(repo), hardware_components=list(HARDWARE_COMPONENTS))
