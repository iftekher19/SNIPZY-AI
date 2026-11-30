"""Self-hosted start gate: one username + password in front of the dashboard.

Self-hosted installs have no accounts of their own (``cloud/`` auth is billing
only, and it is off unless BILLING_ENABLED is set), so anyone who can reach the
port opens the app straight away. This module adds the missing switch: make the
dashboard ask for a password first.

Environment only, no database:

    APP_LOCK_PASSWORD  the password. Empty = gate off (the app opens as before).
    APP_LOCK_USER      the username (default ``snipzy``).
    APP_LOCK_SECRET    signing secret for the session token. Defaults to a value
                       derived from the password, so changing the password signs
                       every device out.
    APP_LOCK_DAYS      session lifetime in days (default 30).

The token is a signed, expiring string: nothing to migrate, nothing to store.
It gates the dashboard *UI* (see lib/appLock.js). The HTTP API still answers
unsigned calls, because <video>/<img> tags cannot send an Authorization header;
this is a lock on the front door, not on every request.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from typing import Optional


def username() -> str:
    return (os.environ.get("APP_LOCK_USER") or "").strip() or "snipzy"


def password() -> str:
    return os.environ.get("APP_LOCK_PASSWORD") or ""


def enabled() -> bool:
    return bool(password())


def days() -> int:
    try:
        return max(1, int(os.environ.get("APP_LOCK_DAYS") or "30"))
    except ValueError:
        return 30


def _secret() -> bytes:
    explicit = (os.environ.get("APP_LOCK_SECRET") or "").strip()
    # Without an explicit secret the password is one: changing the password
    # has to invalidate the sessions handed out for the old one.
    return (explicit or f"snipzy-app-lock:{password()}").encode("utf-8")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(_secret(), payload.encode("ascii"), hashlib.sha256).digest())


def issue(user: Optional[str] = None) -> str:
    """A signed session token for ``user``, valid for APP_LOCK_DAYS."""
    payload = _b64(json.dumps(
        {"u": user or username(), "exp": int(time.time()) + days() * 86400},
        separators=(",", ":"),
    ).encode("utf-8"))
    return f"{payload}.{_sign(payload)}"


def verify(token: str) -> Optional[dict]:
    """The token's payload, or None when it is missing, forged or expired."""
    if not enabled() or not token or "." not in token:
        return None
    payload, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign(payload)):
        return None
    try:
        data = json.loads(_unb64(payload))
        if not isinstance(data, dict):
            return None
        if int(data.get("exp") or 0) < time.time():
            return None
    except Exception:
        return None
    return data


def check(user: str, secret: str) -> bool:
    """Constant-time check of a submitted username + password."""
    return (hmac.compare_digest((user or "").strip().lower().encode("utf-8"),
                               username().lower().encode("utf-8"))
            and hmac.compare_digest((secret or "").encode("utf-8"),
                                    password().encode("utf-8")))
