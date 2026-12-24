"""Access control for this web app.

Why this exists at all: the native app ran on your device, where the OS
protected its keychain. This runs as a server on your LAN, holding credentials
to your file server, reachable by anything that can route to the container --
a guest's phone, a smart TV, an IoT device. Unauthenticated, it would be a
file-server credential store with an open web UI in front of it.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from typing import Optional

from fastapi import Cookie, HTTPException, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from .config import (ADMIN_PASSWORD, AUTH_ENABLED, SESSION_SECRET,
                     SESSION_TTL_SECONDS)
from .services.store import settings_store

log = logging.getLogger(__name__)

COOKIE_NAME = "smbweb_session"

_lock = threading.Lock()
_failures: dict[str, list[float]] = {}
_MAX_FAILURES = 8
_WINDOW = 300.0


def _secret() -> str:
    if SESSION_SECRET:
        return SESSION_SECRET
    data = settings_store.read()
    secret = data.get("session_secret")
    if not secret:
        secret = secrets.token_urlsafe(48)
        data["session_secret"] = secret
        settings_store.write(data)
    return secret


def _serializer() -> URLSafeTimedSerializer:
    # The password is part of the signing key, so changing it signs every
    # browser out. That is what someone changing a leaked password expects.
    key = hmac.new(_secret().encode(), ADMIN_PASSWORD.encode(),
                   hashlib.sha256).hexdigest()
    return URLSafeTimedSerializer(key, salt="smbweb-session")


def auth_configured() -> bool:
    return bool(ADMIN_PASSWORD)


def auth_required() -> bool:
    return AUTH_ENABLED and auth_configured()


def throttled(client: str) -> bool:
    now = time.monotonic()
    with _lock:
        # Forget every address whose window has passed, not only this one:
        # otherwise the table grows for as long as the app runs.
        for key in list(_failures):
            recent = [t for t in _failures[key] if now - t < _WINDOW]
            if recent:
                _failures[key] = recent
            else:
                del _failures[key]
        return len(_failures.get(client, [])) >= _MAX_FAILURES


def record_failure(client: str) -> None:
    with _lock:
        _failures.setdefault(client, []).append(time.monotonic())


def clear_failures(client: str) -> None:
    with _lock:
        _failures.pop(client, None)


def verify_password(candidate: str) -> bool:
    if not ADMIN_PASSWORD:
        return False
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(),
        hashlib.sha256(ADMIN_PASSWORD.encode()).digest(),
    )


def issue_session(response: Response, secure: bool = False) -> None:
    token = _serializer().dumps({"sub": "admin", "jti": secrets.token_urlsafe(12)})
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_TTL_SECONDS,
                        httponly=True, samesite="lax", secure=secure, path="/")


def clear_session(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def _claims(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    try:
        claims = _serializer().loads(token, max_age=SESSION_TTL_SECONDS)
    except BadSignature:  # SignatureExpired is a subclass
        return None
    return claims if isinstance(claims, dict) else None


def revoke_session(token: Optional[str]) -> None:
    """Make a signed-out token useless, across restarts as well."""
    claims = _claims(token)
    if not claims or not claims.get("jti"):
        return
    now = time.time()

    def mutate(data):
        revoked = {jti: until for jti, until
                   in data.get("revoked_sessions", {}).items() if until > now}
        # After this the token has expired on its own.
        revoked[claims["jti"]] = now + SESSION_TTL_SECONDS
        data["revoked_sessions"] = revoked

    settings_store.update(mutate)


def session_valid(token: Optional[str]) -> bool:
    claims = _claims(token)
    if not claims or not claims.get("jti"):
        return False
    return claims["jti"] not in settings_store.read().get("revoked_sessions", {})


async def require_auth(
    smbweb_session: Optional[str] = Cookie(default=None),
) -> None:
    if not auth_required():
        return
    if not session_valid(smbweb_session):
        raise HTTPException(status_code=401, detail="authentication required")
