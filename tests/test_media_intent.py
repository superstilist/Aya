"""The 'search in web photo of anime catgirl' case: media must be sent, not described."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from aya.env_config import RouterSettings


class _FakeTool:
    def __init__(self, name: str, calls: list[dict], result: str) -> None:
        self.name = name
        self.description = f"Fake {name}."
        self._calls = calls
        self._result = result

    async def run(self, arguments):
        self._calls.append(dict(arguments))
        return SimpleNamespace(
            to_message=lambda: {"role": "tool", "content": self._result}
        )


def _build_app(monkeypatch, router, tools: dict[str, _FakeTool]):
    from fastapi import FastAPI

    from aya.api.routes import inference

    class Registry:
        def all(self):
            return tools

        def get(self, name):
            return tools.get(name)

    class Memory:
        user_nickname = ""
        known_nicknames = []

        def get(self):
            return self

        def update_recent_context(self, *args, **kwargs):
            return None

    app = FastAPI()
    app.state.router_client = router
    app.state.tool_registry = Registry()
    app.state.system_prompt = ""
    app.state.last_activity = 0
    inference.register(app)
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setattr(
        "aya.env_config.get_router_settings",
        lambda: RouterSettings("", "test-key", ""),
    )
    monkeypatch.setattr(
        "aya.core.working_memory.WorkingMemoryManager.get_instance", lambda: Memory()
    )

    async def _no_system_prompt(*args, **kwargs):
        return ""

    monkeypatch.setattr(inference, "_build_system_prompt_for_request", _no_system_prompt)
    monkeypatch.setattr(inference, "_inject_system_prompt", lambda *args: None)
    monkeypatch.setattr(inference, "build_current_memory", lambda *args, **kwargs: [])
    monkeypatch.setattr(inference, "insert_history", lambda messages, memory: messages)
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", "") == "/v1/chat/completions"
    )
    return endpoint


async def _post(endpoint, text: str):
    from starlette.requests import Request

    async def receive():
        return {
            "type": "http.request",
            "body": json.dumps({"messages": [{"role": "user", "content": text}]}).encode(),
            "more_body": False,
        }

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"authorization", b"Bearer test-key")],
        },
        receive=receive,
    )
    return await endpoint(request)


class _ScriptedRouter:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.turns: list[list[dict]] = []

    async def chat(self, messages, **kwargs):
        self.turns.append(messages)
        text = self.replies[min(len(self.turns) - 1, len(self.replies) - 1)]
        return {"choices": [{"message": {"content": text}}], "status": 200}


def test_photo_request_answered_with_text_gets_media_nudge(monkeypatch) -> None:
    router = _ScriptedRouter(
        [
            "Catgirls are fictional characters with cat ears, common in anime.",
            "Found it, sending the photo now.",
        ]
    )
    endpoint = _build_app(monkeypatch, router, {})

    async def run():
        response = await _post(endpoint, "search in web photo of anime catgirl")
        assert response.status_code == 200
        # The first text-only answer must not stand: a correction is injected and
        # the model gets another turn.
        assert len(router.turns) == 2
        correction = router.turns[1][-1]
        assert correction["role"] == "user"
        assert "[Note]" in correction["content"]
        assert "media_send" in correction["content"]
        assert (
            json.loads(response.body)["choices"][0]["message"]["content"]
            == "Found it, sending the photo now."
        )

    asyncio.run(run())


def test_photo_request_flow_sends_media_not_description(monkeypatch) -> None:
    search_calls: list[dict] = []
    download_calls: list[dict] = []
    send_calls: list[dict] = []
    hits = {
        "hits": [
            {
                "title": "Anime catgirl",
                "url": "https://cdn.example/catgirl.jpg",
                "snippet": "",
                "source": "openverse",
                "image_url": "https://cdn.example/catgirl.jpg",
            }
        ]
    }
    tools = {
        "web_search": _FakeTool("web_search", search_calls, json.dumps(hits)),
        "media_download": _FakeTool(
            "media_download",
            download_calls,
            json.dumps({"media_id": "ima_cat", "kind": "image"}),
        ),
        "media_send": _FakeTool("media_send", send_calls, "Queued image ima_cat."),
    }
    router = _ScriptedRouter(
        [
            '<tool name="web_search"><args>{"query":"anime catgirl","search_type":"image"}</args></tool>',
            '<tool name="media_download"><args>{"url":"https://cdn.example/catgirl.jpg"}</args></tool>',
            '<tool name="media_send"><args>{"media_id":"ima_cat","target":"owner"}</args></tool>',
            "Here is the photo.",
        ]
    )
    endpoint = _build_app(monkeypatch, router, tools)

    async def run():
        response = await _post(endpoint, "search in web photo of anime catgirl")
        assert response.status_code == 200
        # web_search used the image mode...
        assert search_calls == [{"query": "anime catgirl", "search_type": "image"}]
        # ...the downloaded URL came from the search hit...
        assert download_calls == [{"url": "https://cdn.example/catgirl.jpg"}]
        # ...and the send used the downloaded media id.
        assert send_calls == [{"media_id": "ima_cat", "target": "owner"}]
        assert len(router.turns) == 4
        # No correction was needed, and the final reply stays short.
        for turn in router.turns:
            assert all("[Note]" not in str(m) for m in turn)
        final = json.loads(response.body)["choices"][0]["message"]["content"]
        assert final == "Here is the photo."

    asyncio.run(run())
