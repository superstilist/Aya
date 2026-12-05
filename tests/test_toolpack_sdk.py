"""Tests for the Python Tool pack SDK client port."""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest

from aya.toolpack import ToolPackAuthError, ToolPackClient


def _transport(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_session_create_and_prompt_use_official_routes() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/api/session"):
            return httpx.Response(200, json={"data": {"id": "ses_1"}})
        if request.url.path.endswith("/prompt"):
            return httpx.Response(200, json={"data": {"id": "msg_1"}})
        if request.url.path.endswith("/message"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "msg_1",
                            "type": "user",
                            "text": "Say OK",
                        },
                        {
                            "id": "msg_2",
                            "type": "assistant",
                            "content": [
                                {"type": "reasoning", "text": "easy"},
                                {"type": "text", "text": "OK"},
                            ],
                        },
                    ]
                },
            )
        return httpx.Response(404)

    async def run() -> None:
        client = ToolPackClient(
            "http://tool.test",
            password="secret",
            client=_transport(handler),
        )
        session = await client.session_create(directory="/tmp/work", title="test")
        assert session["id"] == "ses_1"
        result = await client.run("Say OK", directory="/tmp/work")
        assert result == {"session_id": "ses_1", "text": "OK"}
        await client.close()

    asyncio.run(run())
    assert ("POST", "/api/session", {"location": {"directory": "/tmp/work"}, "title": "test"}) in calls
    assert ("POST", "/api/session/ses_1/prompt", {"text": "Say OK"}) in calls


def test_basic_auth_header_is_applied() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.headers))
        return httpx.Response(200, json={"version": "2.3.2"})

    async def run() -> None:
        client = ToolPackClient(
            "http://tool.test",
            username="opencode",
            password="pw",
            client=_transport(handler),
        )
        await client.server_info()
        await client.close()

    asyncio.run(run())
    expected = "Basic " + base64.b64encode(b"opencode:pw").decode()
    assert seen.get("authorization") == expected


def test_auth_error_is_mapped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "nope"})

    async def run() -> None:
        client = ToolPackClient("http://tool.test", client=_transport(handler))
        with pytest.raises(ToolPackAuthError):
            await client.server_info()
        await client.close()

    asyncio.run(run())
