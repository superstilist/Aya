"""SDK broker: the narrow HTTP surface that skill scripts may call.

A skill script runs in its own process. It reaches Aya's internals only
through here, with a scoped token that names the skill and expires in a minute.
Every call is checked against the skill's ``capabilities`` list — the manifest
is the whitelist, not a suggestion.

Capability strings are ``<area>.<action>``::

    diary.read      diary.write
    working.read    working.write
    state.read      state.write
    telegram.send   telegram.read
    http.network
    llm.chat
    harness.read    harness.control
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any, Callable

from aya.api.shared import FastAPI, JSONResponse, Request

LOGGER = logging.getLogger("aya.api.sdk")

TOKEN_TTL_SECONDS = 60.0
MAX_BODY_BYTES = 64 * 1024

# capability -> (method, path) pairs that may serve it
_ROUTES: dict[str, set[tuple[str, str]]] = {
    "diary.read": {("POST", "diary.search"), ("POST", "diary.read")},
    "diary.write": {("POST", "diary.write"), ("POST", "diary.forget")},
    "working.read": {("POST", "working.read")},
    "working.write": {("POST", "working.write")},
    "state.read": {("POST", "state.read")},
    "state.write": {("POST", "state.write")},
    "telegram.read": {("POST", "telegram.contacts"), ("POST", "telegram.history")},
    "telegram.send": {("POST", "telegram.send")},
    "http.network": {("POST", "http.request")},
    "llm.chat": {("POST", "llm.chat")},
    "harness.read": {("POST", "harness.read")},
    "harness.control": {("POST", "harness.control")},
    "tools.read": {("POST", "tool.list")},
    "tools.call": {("POST", "tool.call"), ("POST", "tool.list")},
}


class _TokenStore:
    """Short-lived tokens: skill name, granted capabilities, expiry."""

    def __init__(self) -> None:
        self._tokens: dict[str, tuple[str, set[str], float]] = {}

    def issue(self, skill: str, capabilities: list[str]) -> str:
        token = secrets.token_urlsafe(32)
        self._tokens[token] = (
            skill,
            {cap.strip() for cap in capabilities if cap.strip()},
            time.time() + TOKEN_TTL_SECONDS,
        )
        return token

    def resolve(self, token: str) -> tuple[str, set[str]] | None:
        entry = self._tokens.get(token)
        if entry is None:
            return None
        skill, capabilities, expires = entry
        if expires < time.time():
            self._tokens.pop(token, None)
            return None
        return skill, capabilities

    def revoke(self, token: str) -> None:
        self._tokens.pop(token, None)

    def prune(self) -> None:
        now = time.time()
        for token in [key for key, value in self._tokens.items() if value[2] < now]:
            self._tokens.pop(token, None)


_TOKEN_STORE = _TokenStore()


def issue_skill_token(skill: str, capabilities: list[str]) -> str:
    """Called by the script runner before spawning a subprocess."""
    _TOKEN_STORE.prune()
    return _TOKEN_STORE.issue(skill, capabilities)


def revoke_skill_token(token: str) -> None:
    _TOKEN_STORE.revoke(token)


def _allowed(capabilities: set[str], action: str) -> bool:
    for capability in capabilities:
        if (("POST", action)) in _ROUTES.get(capability, set()):
            return True
    return False


def _error(message: str, status: int = 403) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def _diary_search(app: FastAPI, args: dict[str, Any]) -> Any:
    engine = getattr(app.state, "diary_engine", None)
    if engine is None:
        return _error("diary is not available", 503)
    query = str(args.get("query") or "").strip()
    if not query:
        return _error("query is required", 400)
    limit = max(1, min(int(args.get("limit", 5) or 5), 20))
    results = await engine.search(query, top_k=limit)
    return JSONResponse(
        {
            "results": [
                {"entry_id": item.entry_id, "text": item.text, "score": item.score}
                for item in results
            ]
        }
    )


async def _diary_write(app: FastAPI, args: dict[str, Any]) -> Any:
    engine = getattr(app.state, "diary_engine", None)
    if engine is None:
        return _error("diary is not available", 503)
    text = str(args.get("text") or "").strip()
    if not text:
        return _error("text is required", 400)
    entry = await engine.add_async(text, source=str(args.get("source") or "skill"))
    return JSONResponse({"entry_id": entry.entry_id})


async def _working_read(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya.core.working_memory import WorkingMemoryManager

    memory = WorkingMemoryManager.get_instance().get()
    return JSONResponse(
        {
            "user_nickname": memory.user_nickname,
            "tasks": memory.tasks,
            "current_goals": memory.current_goals,
            "user_location": memory.user_location,
        }
    )


async def _working_write(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya.core.working_memory import WorkingMemoryManager

    manager = WorkingMemoryManager.get_instance()
    memory = manager.get()
    for field in ("user_nickname", "user_location"):
        value = args.get(field)
        if isinstance(value, str) and value.strip():
            setattr(memory, field, value.strip())
    for field in ("tasks", "current_goals"):
        value = args.get(field)
        if isinstance(value, list):
            setattr(memory, field, [str(item) for item in value])
    manager.save(memory)
    return JSONResponse({"ok": True})


async def _state_read(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya.core.state import StateManager

    state = StateManager.get_instance().get()
    return JSONResponse(
        {
            "emotional_state": state.emotional_state,
            "physical_state": state.physical_state,
        }
    )


async def _telegram_send(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya.telegram_bridge import is_remote_telegram, remote_request_async
    from aya.tools.runtime import get_telegram_client

    text = str(args.get("text") or "").strip()
    chat_id = args.get("chat_id")
    if not text:
        return _error("text is required", 400)
    if chat_id in (None, "", 0):
        return _error("chat_id is required for script sends", 400)

    if is_remote_telegram():
        status, data = await remote_request_async(
            "POST",
            "/internal/send_direct",
            payload={"chat_id": int(chat_id), "text": text},
        )
        return JSONResponse(data, status_code=status)

    client = get_telegram_client()
    if client is None:
        return _error("telegram is not connected", 503)
    await client.send_text(int(chat_id), text)
    return JSONResponse({"ok": True})


async def _llm_chat(app: FastAPI, args: dict[str, Any]) -> Any:
    client = getattr(app.state, "router_client", None)
    if client is None:
        return _error("router is not configured", 503)
    messages = args.get("messages")
    if not isinstance(messages, list) or not messages:
        return _error("messages must be a non-empty list", 400)
    result = await client.chat(messages=messages, model=args.get("model") or None)
    return JSONResponse(result)


async def _http_request(app: FastAPI, args: dict[str, Any]) -> Any:
    import httpx

    url = str(args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return _error("url must be http(s)", 400)
    method = str(args.get("method") or "GET").upper()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
        return _error("unsupported method", 400)
    timeout = max(1.0, min(float(args.get("timeout", 15) or 15), 60.0))
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as http:
        response = await http.request(
            method,
            url,
            headers=args.get("headers") if isinstance(args.get("headers"), dict) else None,
            json=args.get("json"),
            params=args.get("params") if isinstance(args.get("params"), dict) else None,
        )
    text = response.text
    if len(text) > 20000:
        text = text[:20000] + f"\n… truncated ({len(response.text) - 20000} chars)"
    return JSONResponse(
        {"status": response.status_code, "body": text, "headers": dict(response.headers)}
    )


async def _tool_list(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya_sdk.tools import get_local_registry

    registry = getattr(app.state, "tool_registry", None) or get_local_registry()
    if registry is None:
        return _error("tool registry is not available", 503)
    return JSONResponse({"tools": sorted(registry.all().keys())})


async def _tool_call(app: FastAPI, args: dict[str, Any]) -> Any:
    from aya_sdk.tools import get_local_registry

    registry = getattr(app.state, "tool_registry", None) or get_local_registry()
    if registry is None:
        return _error("tool registry is not available", 503)
    name = str(args.get("name") or "").strip()
    if not name:
        return _error("name is required", 400)
    tool_args = args.get("arguments") or {}
    if not isinstance(tool_args, dict):
        return _error("arguments must be an object", 400)
    result = await registry.execute(name, tool_args)
    return JSONResponse(
        {"ok": result.success, "output": result.output, "error": result.error}
    )


_ACTIONS: dict[str, Callable[[FastAPI, dict[str, Any]], Any]] = {
    "diary.search": _diary_search,
    "diary.write": _diary_write,
    "working.read": _working_read,
    "working.write": _working_write,
    "state.read": _state_read,
    "telegram.send": _telegram_send,
    "llm.chat": _llm_chat,
    "http.request": _http_request,
    "tool.list": _tool_list,
    "tool.call": _tool_call,
}


def register(app: FastAPI) -> None:
    @app.post("/v1/sdk/{action}")
    async def sdk_call(action: str, request: Request) -> Any:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return _error("missing token", 401)
        token = header[len("Bearer ") :].strip()
        resolved = _TOKEN_STORE.resolve(token)
        if resolved is None:
            return _error("invalid or expired token", 401)
        skill, capabilities = resolved
        if not _allowed(capabilities, action):
            LOGGER.warning(
                "skill '%s' denied capability for action '%s' (has: %s)",
                skill,
                action,
                ", ".join(sorted(capabilities)) or "none",
            )
            return _error(f"skill '{skill}' lacks capability for {action}")

        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return _error("request body too large", 413)
        try:
            args = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _error("invalid JSON body", 400)
        if not isinstance(args, dict):
            return _error("body must be a JSON object", 400)

        handler = _ACTIONS.get(action)
        if handler is None:
            return _error(f"unknown action '{action}'", 404)
        try:
            return await handler(app, args)
        except Exception as exc:  # noqa: BLE001 - a script must not crash Aya
            LOGGER.exception("sdk action %s failed for skill %s", action, skill)
            return _error(f"{action} failed: {exc}", 500)


def sign_payload(payload: bytes, secret: str) -> str:
    """HMAC helper kept next to the broker for the future signed variant."""
    return hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()


__all__ = [
    "MAX_BODY_BYTES",
    "TOKEN_TTL_SECONDS",
    "issue_skill_token",
    "register",
    "revoke_skill_token",
    "sign_payload",
]
