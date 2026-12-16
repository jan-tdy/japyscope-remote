"""Session authentication and CSRF checks."""
from __future__ import annotations

import secrets
from functools import wraps

from flask import abort, jsonify, redirect, request, session, url_for


# Header the Android app (android/) sends on every mutating JSON API request.
# Standing in for the HTML pages' csrf_token field, which a JSON caller has no
# session-backed form to carry: a cross-site page can submit a form without
# JavaScript, but can't attach a custom header to it, so this still rules out
# a browser blindly replaying the app's session cookie into these routes.
ANDROID_API_HEADER = "X-Japyscope-App"


ANDROID_API_HEADER_VALUE = "android"


def auth_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/v1/"):
                return jsonify(error="Not logged in."), 401
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def verify_csrf():
    if request.method != "POST":
        return None
    if request.path.startswith("/api/v1/"):
        # JSON requests have no session-backed form to carry csrf_token
        # in; the Android app's custom header stands in for it instead
        # (see ANDROID_API_HEADER's docstring above).
        if request.headers.get(ANDROID_API_HEADER) != ANDROID_API_HEADER_VALUE:
            abort(400, "Missing app header")
        return None
    supplied = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not supplied or not expected or not secrets.compare_digest(supplied, expected):
        abort(400, "Invalid CSRF token")
    return None
