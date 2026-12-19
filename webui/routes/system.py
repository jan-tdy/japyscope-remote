"""Routes: system."""
from __future__ import annotations

import ipaddress
import logging
import subprocess

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, url_for

from firmware.ui.i18n import LANGUAGES
from firmware.ui.layouts import (
    CUSTOM_LAYOUTS_SETTING, DEFAULT_LAYOUT, LAYOUT_SETTING, MAX_CUSTOM_LAYOUTS, all_layouts,
    custom_layout_from_payload, dump_custom_layouts, load_custom_layouts,
)
from firmware.ui.themes import (
    CUSTOM_THEMES_SETTING, DEFAULT_THEME, MAX_CUSTOM_THEMES, all_themes, custom_theme_from_payload,
    dump_custom_themes, load_custom_themes,
)
from shared.db import SettingsRepo, StateRepo, db_session
from shared.scripts import custom_scripts_dir, list_custom_scripts
from shared.version import current_version

from webui.forms import WIFI_CREDENTIALS_MESSAGE, _controls_state, _json_payload, _safe_list_official_scripts, _wifi_credentials_valid
from webui.security import auth_required
from webui.sysinfo import SYSTEM_COMMANDS, UPDATE_SCOPES, _update_busy, _update_status

logger = logging.getLogger(__name__)


def register(app: Flask, wifi_configurator, action_runner) -> None:
    @app.route("/system", methods=["GET", "POST"])
    @auth_required
    def system():
        commands = SYSTEM_COMMANDS
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                action = request.form.get("action", "")
                if action == "configure-wifi-secondary":
                    ssid = request.form.get("ssid", "").strip()
                    password = request.form.get("password", "")
                    if not _wifi_credentials_valid(ssid, password):
                        flash(WIFI_CREDENTIALS_MESSAGE, "error")
                    else:
                        try:
                            wifi_configurator(ssid, password, "secondary")
                        except (OSError, subprocess.SubprocessError) as exc:
                            logger.error("WIFI-001 secondary Wi-Fi configuration failed: %s", exc)
                            flash("Wi-Fi configuration failed; check Diagnostics.", "error")
                        else:
                            repo.set("wifi_ssid_secondary", ssid)
                            flash(
                                f"Secondary network saved as {ssid}. It won't connect on its own — "
                                "switch to it from the controller's Dev Tools (code 5001) when you're "
                                "actually in range.",
                                "ok",
                            )
                elif action == "configure-mount-wifi":
                    host = request.form.get("mount_wifi_host", "").strip()
                    try:
                        ipaddress.ip_address(host)
                    except ValueError:
                        flash("Enter a valid IPv4/IPv6 address (e.g. 192.168.4.1 for the mount's own hotspot, or its LAN IP in Station mode).", "error")
                    else:
                        repo.set("mount_wifi_host", host)
                        flash(
                            f"Mount WiFi IP saved as {host}. Select WiFi on the controller's "
                            "Dev Tools (code 9600) to actually connect.",
                            "ok",
                        )
                elif action in commands:
                    if action == "update-now":
                        if _update_busy(conn):
                            flash("An update is already running.", "error")
                            return redirect(url_for("system"))
                        repo.set("update_scope_request", ",".join(UPDATE_SCOPES))
                    try:
                        action_runner(commands[action])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("SYS-991 system action %s failed: %s", action, exc)
                        flash(f"System action failed: {action}. Check Diagnostics.", "error")
                    else:
                        flash(f"System action queued: {action}.", "ok")
                else: abort(400)
                return redirect(url_for("system"))
            primary_ssid = repo.get("wifi_ssid", "")
            secondary_ssid = repo.get("wifi_ssid_secondary", "")
            active_slot = repo.get("wifi_active_slot", "primary")
            mount_wifi_host = repo.get("mount_wifi_host", "")
        return render_template(
            "system.html",
            primary_ssid=primary_ssid,
            secondary_ssid=secondary_ssid,
            active_slot=active_slot,
            mount_wifi_host=mount_wifi_host,
        )

    @app.route("/api/v1/system", methods=["GET", "POST"])
    @auth_required
    def api_system():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                action = str(payload.get("action", ""))
                if action == "configure-wifi-secondary":
                    ssid = str(payload.get("ssid", "")).strip()
                    password = str(payload.get("password", ""))
                    if not _wifi_credentials_valid(ssid, password):
                        return jsonify(error=WIFI_CREDENTIALS_MESSAGE), 400
                    try:
                        wifi_configurator(ssid, password, "secondary")
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("WIFI-001 secondary Wi-Fi configuration failed: %s", exc)
                        return jsonify(error="Wi-Fi configuration failed; check Diagnostics."), 502
                    repo.set("wifi_ssid_secondary", ssid)
                    return jsonify(ok=True, message=f"Secondary network saved as {ssid}.")
                if action == "configure-mount-wifi":
                    host = str(payload.get("mount_wifi_host", "")).strip()
                    try:
                        ipaddress.ip_address(host)
                    except ValueError:
                        return jsonify(error="Enter a valid IPv4/IPv6 address."), 400
                    repo.set("mount_wifi_host", host)
                    return jsonify(ok=True, message=f"Mount WiFi IP saved as {host}.")
                if action == "update-now":
                    requested = payload.get("scope", list(UPDATE_SCOPES))
                    if not isinstance(requested, list) or any(s not in UPDATE_SCOPES for s in requested):
                        return jsonify(error="Unknown update scope."), 400
                    if not requested:
                        return jsonify(ok=True, message="Nothing to update on the device.")
                    if _update_busy(conn):
                        return jsonify(error="An update is already running."), 409
                    repo.set("update_scope_request", ",".join(requested))
                if action in SYSTEM_COMMANDS:
                    try:
                        action_runner(SYSTEM_COMMANDS[action])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("SYS-991 system action %s failed: %s", action, exc)
                        return jsonify(error=f"System action failed: {action}. Check Diagnostics."), 502
                    return jsonify(ok=True, message=f"System action queued: {action}.")
                return jsonify(error="Unknown action"), 400
            return jsonify(
                primary_ssid=repo.get("wifi_ssid", ""),
                secondary_ssid=repo.get("wifi_ssid_secondary", ""),
                active_slot=repo.get("wifi_active_slot", "primary"),
                mount_wifi_host=repo.get("mount_wifi_host", ""),
                version=current_version() or "dev",
            )

    @app.route("/api/v1/update/status")
    @auth_required
    def api_update_status():
        with db_session(app.config["DATABASE"]) as conn:
            return jsonify(_update_status(conn))

    @app.route("/api/v1/controls", methods=["GET", "POST"])
    @auth_required
    def api_controls():
        with db_session(app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            if request.method == "POST":
                payload = _json_payload()
                action = str(payload.get("action", ""))
                if action == "set-language":
                    language = str(payload.get("language", ""))
                    if language not in (code for _, code in LANGUAGES):
                        return jsonify(error="Unknown language."), 400
                    repo.set("language", language)
                elif action == "set-theme":
                    theme = str(payload.get("theme", ""))
                    if theme not in (t.key for t in all_themes(repo.get(CUSTOM_THEMES_SETTING, ""))):
                        return jsonify(error="Unknown theme."), 400
                    repo.set("ui_theme", theme)
                elif action == "save-custom-theme":
                    try:
                        new = custom_theme_from_payload(payload)
                    except ValueError:
                        return jsonify(error=(
                            "Invalid theme: name up to 20 ASCII characters, marker up to 3 characters, "
                            "an optional wrap pair of up to 2 characters each, or invert."
                        )), 400
                    existing = load_custom_themes(repo.get(CUSTOM_THEMES_SETTING, ""))
                    if new.key not in (t.key for t in existing) and len(existing) >= MAX_CUSTOM_THEMES:
                        return jsonify(error=f"At most {MAX_CUSTOM_THEMES} custom themes."), 400
                    if new.key in (t.key for t in existing):
                        themes = tuple(new if t.key == new.key else t for t in existing)
                    else:
                        themes = (*existing, new)
                    repo.set(CUSTOM_THEMES_SETTING, dump_custom_themes(themes))
                elif action == "delete-custom-theme":
                    key = str(payload.get("theme", ""))
                    existing = load_custom_themes(repo.get(CUSTOM_THEMES_SETTING, ""))
                    if key not in (t.key for t in existing):
                        return jsonify(error="Unknown custom theme."), 400
                    repo.set(CUSTOM_THEMES_SETTING, dump_custom_themes(tuple(t for t in existing if t.key != key)))
                    if repo.get("ui_theme", DEFAULT_THEME) == key:
                        repo.set("ui_theme", DEFAULT_THEME)
                elif action == "set-layout":
                    layout = str(payload.get("layout", ""))
                    if layout not in (item.key for item in all_layouts(repo.get(CUSTOM_LAYOUTS_SETTING, ""))):
                        return jsonify(error="Unknown layout."), 400
                    repo.set(LAYOUT_SETTING, layout)
                elif action == "save-custom-layout":
                    try:
                        new = custom_layout_from_payload(payload)
                    except ValueError:
                        return jsonify(error=(
                            "Invalid layout: name up to 20 ASCII characters and a map of digit keys in which "
                            "every key is also the target of another."
                        )), 400
                    existing = load_custom_layouts(repo.get(CUSTOM_LAYOUTS_SETTING, ""))
                    if new.key in (item.key for item in existing):
                        layouts = tuple(new if item.key == new.key else item for item in existing)
                    elif len(existing) >= MAX_CUSTOM_LAYOUTS:
                        return jsonify(error=f"At most {MAX_CUSTOM_LAYOUTS} custom layouts."), 400
                    else:
                        layouts = (*existing, new)
                    repo.set(CUSTOM_LAYOUTS_SETTING, dump_custom_layouts(layouts))
                elif action == "delete-custom-layout":
                    key = str(payload.get("layout", ""))
                    existing = load_custom_layouts(repo.get(CUSTOM_LAYOUTS_SETTING, ""))
                    if key not in (item.key for item in existing):
                        return jsonify(error="Unknown custom layout."), 400
                    repo.set(CUSTOM_LAYOUTS_SETTING, dump_custom_layouts(tuple(i for i in existing if i.key != key)))
                    if repo.get(LAYOUT_SETTING, DEFAULT_LAYOUT) == key:
                        repo.set(LAYOUT_SETTING, DEFAULT_LAYOUT)
                elif action == "set-sudo-password":
                    code = str(payload.get("code", ""))
                    if not (code.isascii() and code.isdigit() and len(code) == 4):
                        return jsonify(error="Enter a 4-digit code."), 400
                    repo.set_password("sudo_password", code)
                    repo.set("sudo_password_is_default", "0")
                    StateRepo(conn).delete("sudo_password_first_boot")
                elif action == "run-custom-script":
                    name = str(payload.get("name", ""))
                    if name not in list_custom_scripts():
                        return jsonify(error="Unknown script."), 400
                    try:
                        action_runner(["/bin/sh", str(custom_scripts_dir() / name)])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("CTRL-001 custom script %s failed: %s", name, exc)
                        return jsonify(error=f"Script failed: {name}. Check Diagnostics."), 502
                elif action == "run-official-script":
                    name = str(payload.get("name", ""))
                    if name not in _safe_list_official_scripts():
                        return jsonify(error="Unknown script, or the official script list is currently unavailable."), 400
                    try:
                        action_runner(["sudo", "/usr/local/sbin/japyscope-run-official-script", "run", name])
                    except (OSError, subprocess.SubprocessError) as exc:
                        logger.error("CTRL-002 official script %s failed: %s", name, exc)
                        return jsonify(error=f"Script failed: {name}. Check Diagnostics."), 502
                else:
                    return jsonify(error="Unknown action"), 400
            return jsonify(_controls_state(repo))
