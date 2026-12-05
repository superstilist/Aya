"""HTTP client for skill scripts. One object, namespaced by area.

Every method is a POST to ``/v1/sdk/<action>`` with the token Aya injected into
the subprocess environment. Nothing here caches, retries or falls back: a
script that cannot reach Aya should fail loudly, not silently degrade.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

DEFAULT_TIMEOUT = 30.0


class AyaError(RuntimeError):
    """Any failure talking to Aya."""


class CapabilityError(AyaError):
    """The skill's manifest does not grant this capability."""


class ToolError(RuntimeError):
    """Raised by a script when the tool cannot do what was asked."""


class _Transport:
    def __init__(self) -> None:
        self.url = os.environ.get("AYA_SDK_URL", "").rstrip("/")
        self.token = os.environ.get("AYA_SDK_TOKEN", "")
        self.skill = os.environ.get("AYA_SKILL_NAME", "")
        self.timeout = float(os.environ.get("AYA_SDK_TIMEOUT", DEFAULT_TIMEOUT))

    def call(self, action: str, payload: dict[str, Any]) -> Any:
        if not self.url or not self.token:
            raise AyaError(
                "aya_sdk is not configured: AYA_SDK_URL and AYA_SDK_TOKEN must be set"
            )
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{self.url}/v1/sdk/{action}",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "aya-sdk/0.1",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            if exc.code == 403:
                raise CapabilityError(detail or "capability denied") from exc
            raise AyaError(f"{action} failed ({exc.code}): {detail}") from exc
        except urllib.error.URLError as exc:
            raise AyaError(f"cannot reach Aya: {exc.reason}") from exc
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise AyaError(f"{action} returned non-JSON: {raw[:200]}") from exc


class _Diary:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def search(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        data = self._t.call("diary.search", {"query": query, "limit": limit})
        return data.get("results") or []

    def read(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        return self.search(query, limit=limit)

    def write(self, text: str, *, source: str = "skill") -> str:
        data = self._t.call("diary.write", {"text": text, "source": source})
        return str(data.get("entry_id") or "")


class _Working:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def read(self) -> dict[str, Any]:
        return self._t.call("working.read", {})

    def write(self, **fields: Any) -> dict[str, Any]:
        return self._t.call("working.write", fields)


class _State:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def read(self) -> dict[str, Any]:
        return self._t.call("state.read", {})


class _Telegram:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def send(self, text: str, *, chat_id: int | str | None = None) -> bool:
        data = self._t.call("telegram.send", {"text": text, "chat_id": chat_id})
        return bool(data.get("ok"))


class _Http:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def request(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return self._t.call(
            "http.request",
            {
                "method": method,
                "url": url,
                "json": json_body,
                "headers": headers,
                "params": params,
                "timeout": timeout,
            },
        )

    def get(self, url: str, **kwargs: Any) -> str:
        return str(self.request("GET", url, **kwargs).get("body") or "")

    def post(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self.request("POST", url, **kwargs)


class _Llm:
    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    def chat(self, messages: list[dict[str, str]], *, model: str | None = None) -> str:
        data = self._t.call("llm.chat", {"messages": messages, "model": model})
        try:
            return str(data["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError):
            return ""


class _Tools:
    """Invoke any registered Aya tool — locally in-process or over HTTP."""

    def __init__(self, transport: _Transport) -> None:
        self._t = transport

    async def acall(self, name: str, **arguments: Any) -> Any:
        from aya_sdk.tools import get_local_registry

        registry = get_local_registry()
        if registry is not None:
            result = await registry.execute(name, arguments)
            if not result.success:
                raise ToolError(result.error or f"tool '{name}' failed")
            return result.output
        data = self._t.call("tool.call", {"name": name, "arguments": arguments})
        if not data.get("ok", True):
            raise ToolError(str(data.get("error") or f"tool '{name}' failed"))
        return data.get("output", "")

    def call(self, name: str, **arguments: Any) -> Any:
        import asyncio
        from aya_sdk.tools import get_local_registry

        registry = get_local_registry()
        if registry is not None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                result = asyncio.run(registry.execute(name, arguments))
                if not result.success:
                    raise ToolError(result.error or f"tool '{name}' failed")
                return result.output
            raise AyaError(
                f"aya.call('{name}') called inside a running event loop; use `await aya.acall(...)`"
            )
        data = self._t.call("tool.call", {"name": name, "arguments": arguments})
        if not data.get("ok", True):
            raise ToolError(str(data.get("error") or f"tool '{name}' failed"))
        return data.get("output", "")

    def list(self) -> list[str]:
        from aya_sdk.tools import get_local_registry

        registry = get_local_registry()
        if registry is not None:
            return sorted(registry.all().keys())
        data = self._t.call("tool.list", {})
        return list(data.get("tools") or [])


class Aya:
    """The object any script or internal module talks to. Exposed as ``aya``."""

    def __init__(self, transport: _Transport | None = None) -> None:
        self._transport = transport or _Transport()
        self.diary = _Diary(self._transport)
        self.working = _Working(self._transport)
        self.state = _State(self._transport)
        self.telegram = _Telegram(self._transport)
        self.http = _Http(self._transport)
        self.llm = _Llm(self._transport)
        self.tools = _Tools(self._transport)

    def call(self, name: str, **arguments: Any) -> Any:
        """Call any registered Aya tool synchronously (in-process or over HTTP)."""
        return self.tools.call(name, **arguments)

    async def acall(self, name: str, **arguments: Any) -> Any:
        """Call any registered Aya tool asynchronously (in-process or over HTTP)."""
        return await self.tools.acall(name, **arguments)

    @property
    def skill(self) -> str:
        return self._transport.skill


aya = Aya()


__all__ = ["Aya", "AyaError", "CapabilityError", "ToolError", "aya"]
