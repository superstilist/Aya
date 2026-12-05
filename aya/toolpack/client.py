"""Python port of the Tool pack SDK client surface.

Based on the official OpenAPI contract (``/api/session``, ``/api/session/{id}/prompt``,
``/api/session/{id}/message``, ``/api/event``) and the official client docs.
The in-process host part of the TS SDK cannot exist in Python; this module ports
the typed client, service discovery and session helpers.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from aya.toolpack.errors import (
    ToolPackAuthError,
    ToolPackError,
    ToolPackNotFoundError,
    ToolPackTimeoutError,
)

_DEFAULT_URL = "http://127.0.0.1:4096"


@dataclass(frozen=True, slots=True)
class ServiceEndpoint:
    url: str
    username: str = "opencode"
    password: str = ""

    def auth_header(self) -> dict[str, str]:
        if not self.password:
            return {}
        token = base64.b64encode(
            f"{self.username}:{self.password}".encode("utf-8")
        ).decode("ascii")
        return {"Authorization": f"Basic {token}"}


def discover_service() -> ServiceEndpoint | None:
    """Read the shared Tool pack service registration, like Service.discover()."""
    override = os.environ.get("TOOLPACK_SERVICE_FILE", "").strip()
    candidates = [Path(override)] if override else []
    home = Path.home()
    candidates.extend(
        [
            home / ".local" / "state" / "opencode" / "service.json",
            home / ".config" / "opencode" / "service.json",
        ]
    )
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        url = str(data.get("url") or "").strip()
        if not url:
            continue
        parts = urlsplit(url)
        if parts.hostname in {"0.0.0.0", "::"}:
            host = "127.0.0.1" if parts.hostname == "0.0.0.0" else "[::1]"
            netloc = host + (f":{parts.port}" if parts.port else "")
            url = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        return ServiceEndpoint(
            url=url.rstrip("/"),
            username=str(data.get("username") or "opencode"),
            password=str(data.get("password") or ""),
        )
    return None


def _extract_text(value: Any) -> str:
    """Pull assistant text out of Tool pack message payloads."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        parts = value.get("parts")
        if isinstance(parts, list):
            texts = [
                str(part.get("text") or "")
                for part in parts
                if isinstance(part, dict)
                and part.get("type") == "text"
                and part.get("text")
            ]
            if texts:
                return "\n".join(texts)
        for key in ("text", "content", "message", "data", "payload"):
            if key in value:
                found = _extract_text(value[key])
                if found:
                    return found
    if isinstance(value, list):
        for item in reversed(value):
            found = _extract_text(item)
            if found:
                return found
    return ""


class ToolPackClient:
    """Async client for a running Tool pack server."""

    def __init__(
        self,
        base_url: str = _DEFAULT_URL,
        *,
        username: str = "opencode",
        password: str = "",
        api_key: str = "",
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        headers = {
            "Accept": "application/json",
            "User-Agent": "aya-toolpack/0.1",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif password:
            headers.update(ServiceEndpoint("", username, password).auth_header())
        self._client = client or httpx.AsyncClient(timeout=timeout, headers=headers)
        if client is not None:
            self._client.headers.update(headers)

    @classmethod
    def from_env(cls, *, client: httpx.AsyncClient | None = None) -> "ToolPackClient":
        """Explicit env config wins; otherwise use the shared service registration."""
        url = os.environ.get("TOOLPACK_URL", "").strip()
        password = os.environ.get("TOOLPACK_PASSWORD", "").strip()
        username = os.environ.get("TOOLPACK_USERNAME", "opencode").strip()
        api_key = os.environ.get("TOOLPACK_API_KEY", "").strip()
        service = discover_service()
        if not url:
            if service is not None:
                return cls(
                    service.url,
                    username=service.username,
                    password=service.password,
                    client=client,
                )
            url = _DEFAULT_URL
        elif service is not None and not (password or api_key):
            # Keep the explicit URL (needed inside Docker) but reuse the
            # locally registered credentials.
            username = service.username
            password = service.password
        return cls(
            url,
            username=username,
            password=password,
            api_key=api_key,
            client=client,
        )

    def _url(self, path: str) -> str:
        if path.startswith("/api/") or path.startswith("/auth/"):
            return self.base_url + path
        return self.base_url + "/api" + path

    async def _request(
        self, method: str, path: str, *, json_body: Any = None, params: dict | None = None
    ) -> Any:
        try:
            response = await self._client.request(
                method, self._url(path), json=json_body, params=params
            )
        except httpx.TimeoutException as exc:
            raise ToolPackTimeoutError(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise ToolPackError(str(exc)) from exc
        if response.status_code == 401 or response.status_code == 403:
            raise ToolPackAuthError(f"Tool pack HTTP {response.status_code}")
        if response.status_code == 404:
            raise ToolPackNotFoundError(f"Tool pack HTTP 404: {path}")
        if response.status_code >= 400:
            raise ToolPackError(
                f"Tool pack HTTP {response.status_code}: {response.text[:300]}"
            )
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise ToolPackError("Tool pack returned invalid JSON") from exc

    # ------------------------------------------------------------- server
    async def server_info(self) -> dict[str, Any]:
        return await self._request("GET", "/info")

    async def agent_list(self) -> list[dict[str, Any]]:
        data = await self._request("GET", "/agent")
        return list(data.get("data") or []) if isinstance(data, dict) else []

    # ------------------------------------------------------------ session
    async def session_create(
        self,
        *,
        directory: str | None = None,
        parent_id: str | None = None,
        title: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if directory:
            body["location"] = {"directory": directory}
        if parent_id:
            body["parentID"] = parent_id
        if title:
            body["title"] = title
        if agent:
            body["agent"] = agent
        if model:
            body["model"] = {"modelID": model}
        if metadata:
            body["metadata"] = metadata
        data = await self._request("POST", "/session", json_body=body)
        return data.get("data", {}) if isinstance(data, dict) else {}

    async def session_get(self, session_id: str) -> dict[str, Any]:
        data = await self._request("GET", f"/session/{session_id}")
        return data.get("data", {}) if isinstance(data, dict) else {}

    async def session_list(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        params = {"limit": str(limit)} if limit else None
        data = await self._request("GET", "/session", params=params)
        return list(data.get("data") or []) if isinstance(data, dict) else []

    async def session_remove(self, session_id: str) -> None:
        await self._request("DELETE", f"/session/{session_id}")

    async def session_prompt(
        self,
        session_id: str,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text}
        if metadata:
            body["metadata"] = metadata
        data = await self._request("POST", f"/session/{session_id}/prompt", json_body=body)
        return data.get("data", {}) if isinstance(data, dict) else {}

    async def session_messages(self, session_id: str) -> list[dict[str, Any]]:
        data = await self._request("GET", f"/session/{session_id}/message")
        return list(data.get("data") or []) if isinstance(data, dict) else []

    # -------------------------------------------------------------- event
    async def event_subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Yield parsed SSE events from /api/event (live only, no replay)."""
        async with self._client.stream("GET", self._url("/event")) as response:
            if response.status_code >= 400:
                raise ToolPackError(f"Tool pack event stream HTTP {response.status_code}")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    yield json.loads(raw)
                except json.JSONDecodeError:
                    continue

    # ------------------------------------------------------------- helper
    async def run(
        self,
        task: str,
        *,
        directory: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        timeout: float = 180.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Create a session, send a prompt and return the assistant response."""
        session = await self.session_create(
            directory=directory, agent=agent, model=model
        )
        session_id = str(session.get("id") or "")
        if not session_id:
            raise ToolPackError("Tool pack did not return a session id")
        await self.session_prompt(session_id, task)
        deadline = asyncio.get_running_loop().time() + max(1.0, timeout)
        while True:
            messages = await self.session_messages(session_id)
            for message in reversed(messages):
                info = message.get("info") if isinstance(message, dict) else None
                role = str(message.get("type") or "") if isinstance(message, dict) else ""
                if isinstance(info, dict):
                    role = str(info.get("role") or role)
                if isinstance(message, dict) and not role:
                    role = str(message.get("role") or "")
                if role in {"assistant", "ai", "model"}:
                    text = _extract_text(message)
                    if text:
                        return {"session_id": session_id, "text": text}
            if asyncio.get_running_loop().time() >= deadline:
                raise ToolPackTimeoutError(
                    f"Tool pack task {session_id} did not finish within {timeout:.0f}s"
                )
            await asyncio.sleep(poll_interval)

    async def close(self) -> None:
        await self._client.aclose()


_DEFAULT_CLIENT: ToolPackClient | None = None
_DEFAULT_LOCK = threading.RLock()


def get_default_client() -> ToolPackClient:
    global _DEFAULT_CLIENT
    with _DEFAULT_LOCK:
        if _DEFAULT_CLIENT is None:
            _DEFAULT_CLIENT = ToolPackClient.from_env()
        return _DEFAULT_CLIENT


def configure_default_client(client: ToolPackClient | None) -> None:
    global _DEFAULT_CLIENT
    with _DEFAULT_LOCK:
        _DEFAULT_CLIENT = client


__all__ = [
    "ToolPackClient",
    "ServiceEndpoint",
    "configure_default_client",
    "discover_service",
    "get_default_client",
]
