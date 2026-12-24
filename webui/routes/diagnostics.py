"""Routes: diagnostics."""
from __future__ import annotations


from flask import Flask, Response, jsonify, render_template, request

from shared.version import current_version

from webui.journal import LOG_BUNDLE_UNITS, build_issue_url, build_log_bundle, build_mailto, collect_journal, parse_journal_entries, redact_secrets
from webui.security import auth_required
from webui.sysinfo import get_system_telemetry


def register(app: Flask) -> None:
    @app.route("/diagnostics")
    @auth_required
    def diagnostics():
        unit_arg = request.args.get("unit", "all").strip().lower()
        lines_arg = request.args.get("lines", "100").strip()
        try:
            lines = max(10, min(1000, int(lines_arg)))
        except ValueError:
            lines = 100

        unit_mapping = {
            "all": ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"],
            "app": ["japyscope-app"],
            "webui": ["japyscope-webui"],
            "wifi": ["japyscope-wifi-ap"],
            "splash": ["japyscope-splash"],
            "update": ["japyscope-update"],
        }
        active_units = unit_mapping.get(unit_arg, unit_mapping["all"])
        log_text, failure_detail = collect_journal(active_units, lines)
        log_text = redact_secrets(log_text)

        if not log_text:
            header = f"-- No log entries found for {' + '.join(active_units)} (last {lines} lines) --"
            if failure_detail:
                log_text = f"{header}\nLog retrieval failed: {failure_detail}"
            else:
                log_text = f"{header}\nThe selected services may not have generated journal entries yet."

        version = current_version() or "dev"
        return render_template(
            "diagnostics.html",
            logs=log_text,
            mailto_url=build_mailto(version, log_text),
            issue_url=build_issue_url(version),
            # Newest-first for the structured list -- the raw log above
            # stays oldest-on-top (the usual journalctl reading order);
            # parsing first and reversing the resulting entries (rather
            # than the raw lines) keeps each multi-line entry's own
            # internal line order intact.
            entries=list(reversed(parse_journal_entries(log_text))),
            selected_unit=unit_arg,
            selected_lines=lines,
        )

    @app.route("/diagnostics/logs.txt")
    @auth_required
    def diagnostics_bundle():
        log_text, failure_detail = collect_journal(LOG_BUNDLE_UNITS, 300)
        bundle = build_log_bundle(current_version() or "dev", log_text, failure_detail)
        return Response(
            bundle,
            mimetype="text/plain",
            headers={"Content-Disposition": 'attachment; filename="japyscope-logs.txt"'},
        )

    @app.route("/api/telemetry")
    @auth_required
    def api_telemetry():
        return jsonify(get_system_telemetry())

    @app.route("/api/v1/diagnostics")
    @auth_required
    def api_diagnostics():
        unit_arg = request.args.get("unit", "all").strip().lower()
        lines_arg = request.args.get("lines", "100").strip()
        try:
            lines = max(10, min(1000, int(lines_arg)))
        except ValueError:
            lines = 100
        unit_mapping = {
            "all": ["japyscope-app", "japyscope-webui", "japyscope-wifi-ap", "japyscope-splash", "japyscope-update"],
            "app": ["japyscope-app"],
            "webui": ["japyscope-webui"],
            "wifi": ["japyscope-wifi-ap"],
            "splash": ["japyscope-splash"],
            "update": ["japyscope-update"],
        }
        active_units = unit_mapping.get(unit_arg, unit_mapping["all"])
        log_text, failure_detail = collect_journal(active_units, lines)
        log_text = redact_secrets(log_text)
        if not log_text:
            header = f"-- No log entries found for {' + '.join(active_units)} (last {lines} lines) --"
            log_text = f"{header}\nLog retrieval failed: {failure_detail}" if failure_detail else \
                f"{header}\nThe selected services may not have generated journal entries yet."
        version = current_version() or "dev"
        return jsonify(
            entries=list(reversed(parse_journal_entries(log_text))),
            selected_unit=unit_arg,
            selected_lines=lines,
            mailto_url=build_mailto(version, log_text),
            issue_url=build_issue_url(version),
        )
