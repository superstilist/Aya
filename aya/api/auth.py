"""Shared Bearer + signed-cookie verification for Aya API."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time

from aya.api.shared import JSONResponse, Request

COOKIE_NAME = "aya_session"
DEFAULT_TTL_SECONDS = 86400 * 7


def expected_api_key() -> str:
    from aya.env_config import get_router_settings

    return (
        os.getenv("AYA_API_KEY", "")
        or os.getenv("API_KEY", "")
        or os.getenv("NINEROUTER_API_KEY", "")
        or get_router_settings().api_key
    )


def _sign(payload: str, secret: str) -> str:
    key = hashlib.sha256(f"aya-session:{secret}".encode("utf-8")).digest()
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def make_session_token(
    secret: str, *, ttl_seconds: int = DEFAULT_TTL_SECONDS, now: float | None = None
) -> str:
    if not secret:
        return ""
    exp = int((time.time() if now is None else now) + max(60, ttl_seconds))
    payload = str(exp)
    return f"{payload}.{_sign(payload, secret)}"


def verify_session_token(
    token: str, secret: str, *, now: float | None = None
) -> bool:
    if not token or not secret or "." not in token:
        return False
    payload, sig = token.split(".", 1)
    try:
        exp = int(payload)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if exp < current:
        return False
    expected_sig = _sign(payload, secret)
    return secrets.compare_digest(sig, expected_sig)


def is_authorized(request: Request) -> bool:
    expected = expected_api_key()
    if not expected:
        return False
    supplied = request.headers.get("authorization", "")
    if secrets.compare_digest(supplied, f"Bearer {expected}"):
        return True
    cookie = request.cookies.get(COOKIE_NAME, "")
    return verify_session_token(cookie, expected)


def require_auth(request: Request) -> JSONResponse | None:
    if not is_authorized(request):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return None


__all__ = [
    "COOKIE_NAME",
    "expected_api_key",
    "is_authorized",
    "make_session_token",
    "require_auth",
    "verify_session_token",
]
