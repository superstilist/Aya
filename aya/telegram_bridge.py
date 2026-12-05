"""HTTP bridge from core ``aya`` to the isolated ``aya-telegram`` container."""

from __future__ import annotations

import os
from typing import Any

import httpx


def telegram_url() -> str:
    return os.environ.get("AYA_TELEGRAM_URL", "").strip().rstrip("/")


def is_remote_telegram() -> bool:
    return bool(telegram_url())


def telegram_token() -> str:
    return (
        os.environ.get("AYA_TELEGRAM_TOKEN", "").strip()
        or os.environ.get("API_KEY", "").strip()
        or os.environ.get("NINEROUTER_API_KEY", "").strip()
    )


def _headers() -> dict[str, str]:
    token = telegram_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


async def remote_request_async(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    base = telegram_url()
    if not base:
        return 503, {"error": "AYA_TELEGRAM_URL is not configured"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(
                method,
                f"{base}{path}",
                params=params,
                json=payload,
                headers=_headers(),
            )
    except httpx.HTTPError as exc:
        return 502, {"error": f"aya-telegram unreachable: {exc}"}
    try:
        data = resp.json()
    except ValueError:
        return resp.status_code, {"error": resp.text or "Invalid JSON from aya-telegram"}
    return resp.status_code, data if isinstance(data, dict) else {"data": data}


def remote_request_sync(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    base = telegram_url()
    if not base:
        return 503, {"error": "AYA_TELEGRAM_URL is not configured"}
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.request(
                method,
                f"{base}{path}",
                params=params,
                json=payload,
                headers=_headers(),
            )
    except httpx.HTTPError as exc:
        return 502, {"error": f"aya-telegram unreachable: {exc}"}
    try:
        data = resp.json()
    except ValueError:
        return resp.status_code, {"error": resp.text or "Invalid JSON from aya-telegram"}
    return resp.status_code, data if isinstance(data, dict) else {"data": data}


async def remote_tool_async(
    name: str,
    arguments: dict[str, Any],
    *,
    context: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> tuple[bool, str, str]:
    status, data = await remote_request_async(
        "POST",
        "/internal/tool",
        payload={
            "name": name,
            "arguments": dict(arguments or {}),
            "context": dict(context or {}),
        },
        timeout=timeout,
    )
    if status >= 400 and "success" not in data:
        return False, "", str(data.get("error") or f"aya-telegram HTTP {status}")
    return (
        bool(data.get("success")),
        str(data.get("output") or ""),
        str(data.get("error") or ""),
    )


__all__ = [
    "is_remote_telegram",
    "remote_request_async",
    "remote_request_sync",
    "remote_tool_async",
    "telegram_token",
    "telegram_url",
]
