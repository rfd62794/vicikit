"""Login, roles (viewer/admin), CSRF and login throttling.

Passwords come only from environment variables named in the YAML
(``pass_env``). The env value may be plain text or a werkzeug hash
(``pbkdf2:...`` / ``scrypt:...``, e.g. from ``vici dashboard hash-password``).
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
import time
from functools import wraps
from typing import Dict, List, Optional, Tuple

from flask import abort, g, redirect, request, session, url_for

from ..errors import ConfigError

log = logging.getLogger(__name__)

MAX_FAILURES, WINDOW = 5, 300


class UserStore:
    def __init__(self, users, env=None):
        env = os.environ if env is None else env
        self._users: Dict[str, Tuple[str, str]] = {}
        missing = []
        for u in users:
            pw = env.get(u.pass_env)
            if not pw:
                missing.append(f"{u.user} ({u.pass_env})")
                continue
            self._users[u.user] = (u.role, pw)
        if missing:
            log.warning("dashboard users without a password env var (disabled): %s", ", ".join(missing))
        if not self._users:
            raise ConfigError("no dashboard users can log in: define dashboard.users with pass_env and set those "
                              "environment variables")
        self._failures: Dict[str, List[float]] = {}

    def locked(self, key: str) -> bool:
        now = time.time()
        f = [t for t in self._failures.get(key, []) if now - t < WINDOW]
        self._failures[key] = f
        return len(f) >= MAX_FAILURES

    def check(self, user: str, password: str, key: str) -> Optional[str]:
        """Return the role on success, None on failure (failures are throttled)."""
        if self.locked(key):
            return None
        role_pw = self._users.get(user)
        ok = False
        if role_pw:
            stored = role_pw[1]
            if stored.startswith(("pbkdf2:", "scrypt:")):
                from werkzeug.security import check_password_hash
                ok = check_password_hash(stored, password)
            else:
                ok = hmac.compare_digest(stored.encode(), password.encode())
        else:
            hmac.compare_digest(b"x" * 16, password.encode())   # similar timing for unknown users
        if not ok:
            self._failures.setdefault(key, []).append(time.time())
            return None
        self._failures.pop(key, None)
        return role_pw[0]


def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def verify_csrf():
    # header first: a raw-body upload (module routes) must not trigger form parsing, which enforces the global size cap
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
    if not session.get("csrf") or not hmac.compare_digest(sent, session["csrf"]):
        abort(400, description="CSRF token missing or invalid. Reload the page and try again.")


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("user"):
            return redirect(url_for("login", next=request.path))
        g.user, g.role = session["user"], session.get("role", "viewer")
        return fn(*a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*a, **kw):
        if g.role != "admin":
            abort(403, description="Your role is read-only (viewer). Ask an admin to make this change.")
        return fn(*a, **kw)
    return wrapper
