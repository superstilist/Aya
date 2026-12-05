"""Model routing selection, fallback and catalog checks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aya.model_router import DEFAULT_ROLES, ModelRouter


def _router(**overrides) -> ModelRouter:
    settings = SimpleNamespace(model="default-model", endpoint="http://router/v1")
    config = {
        "enabled": "true",
        "agent_control": "true",
        "big": "big-model",
        "small": "small-model",
        "code": "code-model",
        "vision": "vision-model",
        "fallback": "fallback-model",
    }
    config.update(overrides)
    return ModelRouter(settings, config)


def test_role_selection_by_task_and_query() -> None:
    router = _router()
    assert router.select("fix this python bug") == "code-model"
    assert router.select("", task="vision") == "vision-model"
    assert router.select("hi", source="telegram") == "small-model"
    assert router.select("explain the halting problem") == "big-model"
    assert router.select("why", source="api") == "big-model"
    assert router.control_model() == "big-model"
    assert router.worker_model("code") == "code-model"


def test_explicit_model_wins_and_disabled_uses_default() -> None:
    router = _router()
    assert router.select("hi", explicit="chosen") == "chosen"
    disabled = _router(enabled="false")
    assert disabled.select("fix python bug") == "default-model"


def test_catalog_is_unique_and_stable() -> None:
    catalog = _router().catalog()
    ids = [item["id"] for item in catalog]
    assert len(ids) == len(set(ids))
    assert set(ids) == {
        "big-model",
        "small-model",
        "code-model",
        "vision-model",
        "fallback-model",
    }


def test_chat_falls_back_on_429_and_success_keeps_model() -> None:
    calls: list[str | None] = []

    class Client:
        async def chat(self, messages, *, model=None, **kwargs):
            calls.append(model)
            if model == "small-model":
                return {"error": "rate limited", "status": 429}
            return {"choices": [{"message": {"content": "ok"}}], "status": 200}

    router = _router()
    result = asyncio.run(
        router.chat(Client(), [{"role": "user", "content": "hi"}], query="hi")
    )
    assert result["choices"][0]["message"]["content"] == "ok"
    assert calls == ["small-model", "fallback-model"]
    assert DEFAULT_ROLES["big"] == "codex"


def test_chat_routes_image_messages_to_vision_model() -> None:
    calls: list[str | None] = []

    class Client:
        async def chat(self, messages, *, model=None, **kwargs):
            calls.append(model)
            return {"choices": [{"message": {"content": "ok"}}], "status": 200}

    router = _router()
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Andrew (16:05): [photo]"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ],
        }
    ]
    result = asyncio.run(router.chat(Client(), messages, query="Andrew (16:05): [photo]"))
    assert result["choices"][0]["message"]["content"] == "ok"
    assert calls == ["vision-model"]


def test_flat_tool_name_xml_is_parsed_and_detected() -> None:
    from aya.tools.runtime import looks_like_tool_call, parse_tool_calls

    raw = "<tool_name>web_fetch</tool_name><url>https://github.com/veyhq</url>"
    assert looks_like_tool_call(raw) is True
    calls = parse_tool_calls(raw)
    assert calls == [{"name": "web_fetch", "arguments": {"url": "https://github.com/veyhq"}}]
