"""Session authentication and CSRF checks."""
from __future__ import annotations

import json
import secrets
import time
from functools import wraps

from flask import abort, current_app, jsonify, redirect, request, session, url_for

from shared.db import SettingsRepo, db_session

# Absolute lifetime of a login. Enforced from the signed `iat` stamp, so it does
# not slide with every response the way the cookie's own expiry does.
SESSION_MAX_AGE_S = 14 * 24 * 3600
_REVOKED_SESSIONS_KEY = "revoked_sessions"


# Header the Android app (android/) sends on every mutating JSON API request.
# Standing in for the HTML pages' csrf_token field, which a JSON caller has no
# session-backed form to carry: a cross-site page can submit a form without
# JavaScript, but can't attach a custom header to it, so this still rules out
# a browser blindly replaying the app's session cookie into these routes.
ANDROID_API_HEADER = "X-Japyscope-App"


ANDROID_API_HEADER_VALUE = "android"


def _load_revoked(repo: SettingsRepo, now: float) -> dict[str, float]:
    try:
        stored = json.loads(repo.get(_REVOKED_SESSIONS_KEY, "{}") or "{}")
    except ValueError:
        return {}
    if not isinstance(stored, dict):
        return {}
    return {sid: expiry for sid, expiry in stored.items()
            if isinstance(sid, str) and isinstance(expiry, (int, float)) and expiry > now}


def start_session() -> None:
    """Replace the cookie contents with a fresh authenticated session."""
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    session["sid"] = secrets.token_urlsafe(16)
    session["iat"] = time.time()


def session_authenticated() -> bool:
    """Whether the cookie carries a live login: signed, within its absolute
    lifetime and not revoked by a logout (the cookie itself is stateless, so
    logout records the session id server side)."""
    if not session.get("authenticated"):
        return False
    sid, issued = session.get("sid"), session.get("iat")
    if not isinstance(sid, str) or isinstance(issued, bool) or not isinstance(issued, (int, float)):
        return False  # a cookie from before sessions were revocable: sign in again
    now = time.time()
    if now - issued > SESSION_MAX_AGE_S or issued - now > 60:
        return False
    with db_session(current_app.config["DATABASE"]) as conn:
        return sid not in _load_revoked(SettingsRepo(conn), now)


def end_session() -> None:
    """Log out: remember the session id until the cookie would have expired anyway."""
    sid, issued = session.get("sid"), session.get("iat")
    if isinstance(sid, str) and isinstance(issued, (int, float)) and not isinstance(issued, bool):
        with db_session(current_app.config["DATABASE"]) as conn:
            repo = SettingsRepo(conn)
            revoked = _load_revoked(repo, time.time())
            revoked[sid] = issued + SESSION_MAX_AGE_S
            repo.set(_REVOKED_SESSIONS_KEY, json.dumps(revoked))
    session.clear()


def auth_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session_authenticated():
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
