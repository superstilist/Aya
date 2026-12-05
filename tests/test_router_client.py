"""OpenAI-compatible 9Router payload forwarding checks."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx

from aya.env_config import RouterSettings
from aya.router_client import RouterClient


def test_chat_forwards_model_and_generation_controls() -> None:
    payloads: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "OK"}}
                ]
            },
        )

    async def run() -> None:
        client = RouterClient(RouterSettings("http://router/v1", "key", "model"))
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        result = await client.chat(
            [{"role": "user", "content": "hello"}],
            model="1/gemini-3.5-flash-lite",
            temperature=0.2,
            top_p=0.8,
            max_tokens=123,
        )
        assert result["choices"][0]["message"]["content"] == "OK"
        await client.close()

    asyncio.run(run())

    assert payloads == [
        {
            "model": "1/gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": False,
            "temperature": 0.2,
            "top_p": 0.8,
            "max_tokens": 123,
        }
    ]


def test_9router_api_key_falls_back_to_compose_internal_key(monkeypatch) -> None:
    from aya.api.routes.inference import _authorized
    from starlette.requests import Request

    monkeypatch.setattr("aya.env_config.get_router_settings", lambda: RouterSettings("", "", ""))
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("NINEROUTER_API_KEY", "compose-key")

    def request_for(value: str):
        return Request(
            {"type": "http", "method": "POST", "path": "/", "headers": [(b"authorization", value.encode())]},
            receive=lambda: None,
        )

    assert not _authorized(request_for(""))
    assert _authorized(request_for("Bearer compose-key"))


def test_chat_tool_result_reaches_final_router_turn(monkeypatch) -> None:
    from fastapi import FastAPI
    from starlette.requests import Request

    from aya.api.routes import inference

    class Tool:
        description = "Search current headlines with web_search."

        async def run(self, arguments):
            assert arguments == {"query": "NVIDIA news"}
            return SimpleNamespace(
                to_message=lambda: {"role": "tool", "content": "Headline: NVIDIA news"}
            )

    class Registry:
        def all(self):
            return {"web_search": Tool()}

        def get(self, name):
            return self.all().get(name)

    class Router:
        def __init__(self):
            self.turns = []

        async def chat(self, messages, **kwargs):
            self.turns.append(messages)
            if len(self.turns) == 1:
                text = '<tool name="web_search"><args>{"query":"NVIDIA news"}</args></tool>'
            else:
                text = "NVIDIA news: https://example.com"
            return {"choices": [{"message": {"content": text}}], "status": 200}

    class Memory:
        user_nickname = ""
        known_nicknames = []

        def get(self):
            return self

        def update_recent_context(self, *args, **kwargs):
            return None

    router = Router()
    app = FastAPI()
    app.state.router_client = router
    app.state.tool_registry = Registry()
    app.state.system_prompt = ""
    app.state.last_activity = 0
    inference.register(app)
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setattr("aya.env_config.get_router_settings", lambda: RouterSettings("", "test-key", ""))
    monkeypatch.setattr("aya.core.working_memory.WorkingMemoryManager.get_instance", lambda: Memory())
    monkeypatch.setattr(inference, "_build_system_prompt_for_request", _no_system_prompt)
    monkeypatch.setattr(inference, "_inject_system_prompt", lambda *args: None)
    monkeypatch.setattr(inference, "build_current_memory", lambda *args, **kwargs: [])
    monkeypatch.setattr(inference, "insert_history", lambda messages, memory: messages)
    endpoint = next(
        route.endpoint for route in app.routes
        if getattr(route, "path", "") == "/v1/chat/completions"
    )

    async def request():
        async def receive():
            return {
                "type": "http.request",
                "body": json.dumps({"messages": [{"role": "user", "content": "Find NVIDIA news"}]}).encode(),
                "more_body": False,
            }

        return Request(
            {"type": "http", "method": "POST", "path": "/", "headers": [(b"authorization", b"Bearer test-key")]},
            receive=receive,
        )

    async def run():
        response = await endpoint(await request())
        assert response.status_code == 200
        assert len(router.turns) == 2
        assert router.turns[1][-1] == {
            "role": "user",
            "content": "[Tool results]\nHeadline: NVIDIA news",
        }
        assert json.loads(response.body)["choices"][0]["message"]["content"].startswith("NVIDIA news:")

    asyncio.run(run())


def test_chat_never_returns_raw_tool_tag(monkeypatch) -> None:
    from fastapi import FastAPI
    from starlette.requests import Request

    from aya.api.routes import inference

    class Tool:
        description = "No-op."

        async def run(self, arguments):
            return SimpleNamespace(
                to_message=lambda: {"role": "tool", "content": "done"}
            )

    class Registry:
        def all(self):
            return {"web_search": Tool()}

        def get(self, name):
            return self.all().get(name)

    class Router:
        def __init__(self):
            self.turns = 0

        async def chat(self, messages, **kwargs):
            self.turns += 1
            return {
                "choices": [
                    {
                        "message": {
                            "content": '<tool name="web_search"><args>{"query":"x"}</args></tool>'
                        }
                    }
                ],
                "status": 200,
            }

    class Memory:
        user_nickname = ""
        known_nicknames = []

        def get(self):
            return self

        def update_recent_context(self, *args, **kwargs):
            return None

    router = Router()
    app = FastAPI()
    app.state.router_client = router
    app.state.tool_registry = Registry()
    app.state.system_prompt = ""
    app.state.last_activity = 0
    inference.register(app)
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setattr("aya.env_config.get_router_settings", lambda: RouterSettings("", "test-key", ""))
    monkeypatch.setattr("aya.core.working_memory.WorkingMemoryManager.get_instance", lambda: Memory())
    monkeypatch.setattr(inference, "_build_system_prompt_for_request", _no_system_prompt)
    monkeypatch.setattr(inference, "_inject_system_prompt", lambda *args: None)
    monkeypatch.setattr(inference, "build_current_memory", lambda *args, **kwargs: [])
    monkeypatch.setattr(inference, "insert_history", lambda messages, memory: messages)
    endpoint = next(
        route.endpoint for route in app.routes
        if getattr(route, "path", "") == "/v1/chat/completions"
    )

    async def request():
        async def receive():
            return {
                "type": "http.request",
                "body": json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode(),
                "more_body": False,
            }

        return Request(
            {"type": "http", "method": "POST", "path": "/", "headers": [(b"authorization", b"Bearer test-key")]},
            receive=receive,
        )

    async def run():
        response = await endpoint(await request())
        assert response.status_code == 200
        # Repeated identical tool calls stop the loop instead of spinning.
        assert router.turns < 6
        assert json.loads(response.body)["choices"][0]["message"]["content"] == ""

    asyncio.run(run())


async def _no_system_prompt(*args, **kwargs):
    return ""


def test_signed_session_cookie_login_and_auth_check(monkeypatch) -> None:
    from starlette.requests import Request

    from aya.api import auth as api_auth

    monkeypatch.setenv("API_KEY", "secret-ui-key")
    monkeypatch.setattr("aya.env_config.get_router_settings", lambda: RouterSettings("", "secret-ui-key", ""))

    token = api_auth.make_session_token("secret-ui-key", now=1000.0, ttl_seconds=120)
    assert api_auth.verify_session_token(token, "secret-ui-key", now=1050.0)
    assert not api_auth.verify_session_token(token, "secret-ui-key", now=1200.0)
    assert not api_auth.verify_session_token(token, "wrong-key", now=1050.0)

    live_token = api_auth.make_session_token("secret-ui-key")
    authed_req = Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [(b"cookie", f"{api_auth.COOKIE_NAME}={live_token}".encode())]},
        receive=lambda: None,
    )
    assert api_auth.is_authorized(authed_req)

    bearer_req = Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [(b"authorization", b"Bearer secret-ui-key")]},
        receive=lambda: None,
    )
    assert api_auth.is_authorized(bearer_req)

