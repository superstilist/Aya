"""Native 9Router client (OpenAI-compatible chat completions only).

One provider, one model, no multi-provider registry, no combos, no quota.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from typing import Any

import httpx

from aya.env_config import RouterSettings, get_router_settings

LOGGER = logging.getLogger("aya.router")


class RouterClient:
    """Thin async client for the single 9Router endpoint."""

    def __init__(
        self, settings: RouterSettings, *, timeout: float = 120.0
    ) -> None:
        self.settings = settings
        self.url = settings.chat_url
        self.model = settings.model
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        return headers

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Single non-streaming chat call; always returns an OpenAI-shaped dict."""
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        try:
            client = await self._http()
            response = await client.post(
                self.url, json=payload, headers=self._headers()
            )
            if response.status_code >= 400:
                return {
                    "error": f"9Router HTTP {response.status_code}: {response.text[:300]}",
                    "status": response.status_code,
                }
            data = response.json()
            if not isinstance(data, dict):
                return {"error": "9Router returned a non-object response", "status": 502}
            data.setdefault("status", response.status_code)
            return data
        except Exception as exc:  # noqa: BLE001 - never break the caller
            LOGGER.warning("9Router chat failed: %s", exc)
            return {"error": str(exc), "status": 502}

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[bytes]:
        """Yield raw SSE chunks from 9Router."""
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": True,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        try:
            client = await self._http()
            async with client.stream(
                "POST", self.url, json=payload, headers=self._headers()
            ) as response:
                if response.status_code >= 400:
                    body = await response.aread()
                    payload_error = {
                        "error": f"9Router HTTP {response.status_code}: {body.decode('utf-8', 'ignore')[:300]}",
                        "status": response.status_code,
                    }
                    yield (
                        "data: "
                        + httpx.Response(200, json=payload_error).text
                        + "\n\n"
                    ).encode()
                    return
                async for chunk in response.aiter_bytes():
                    yield chunk
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("9Router stream failed: %s", exc)
            yield (
                "data: "
                + httpx.Response(200, json={"error": str(exc)}).text
                + "\n\n"
            ).encode()

    def status(self) -> dict[str, Any]:
        return {
            "name": "9router",
            "endpoint": self.settings.endpoint,
            "chat_url": self.url,
            "model": self.model,
            "configured": bool(self.settings.endpoint),
        }

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and not client.is_closed:
            await client.aclose()


_DEFAULT_CLIENT: RouterClient | None = None
_DEFAULT_LOCK = threading.RLock()


def get_router_client() -> RouterClient:
    """Process-wide client shared by routes, tools and background loops."""
    global _DEFAULT_CLIENT
    with _DEFAULT_LOCK:
        if _DEFAULT_CLIENT is None:
            _DEFAULT_CLIENT = RouterClient(get_router_settings())
        return _DEFAULT_CLIENT


def configure_router_client(client: RouterClient) -> None:
    """Replace the process-wide client (used by the app factory and tests)."""
    global _DEFAULT_CLIENT
    with _DEFAULT_LOCK:
        _DEFAULT_CLIENT = client


__all__ = [
    "RouterClient",
    "configure_router_client",
    "get_router_client",
]
