"""Tests for instant memory: Telegram chat -> OpenAI chat template."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aya.api import instant_memory as im
from aya.api.routes import memory
from aya.telegram.chat_store import TelegramChatStore


def _store(tmp_path: Path, count: int = 100) -> TelegramChatStore:
    store = TelegramChatStore(tmp_path / "chats.json")
    now = time.time()
    for index in range(count):
        inbound = index % 2 == 0
        store.record_message(
            10,
            "Andrew" if inbound else "Aya",
            "inbound" if inbound else "outbound",
            f"message {index} " + "x" * 20,
            timestamp=now - (count - index),
            message_id=index + 1,
        )
    return store


def test_estimate_tokens_is_positive_and_script_aware() -> None:
    assert im.estimate_tokens("") == 0
    latin = im.estimate_tokens("a" * 400)
    cyrillic = im.estimate_tokens("а" * 400)
    assert latin > 0
    assert cyrillic > latin


def test_trim_keeps_newest_within_budget() -> None:
    messages = [{"role": "user", "content": "x" * 100} for _ in range(10)]
    budget = im.message_tokens(messages[0]) * 3
    kept, dropped = im.trim_messages_to_token_budget(messages, budget)
    assert kept == messages[-3:]
    assert dropped == 7

    kept, dropped = im.trim_messages_to_token_budget(messages, 1)
    assert len(kept) == 1
    assert dropped == 9


def test_render_saves_openai_template(tmp_path: Path) -> None:
    store = _store(tmp_path)
    data_dir = tmp_path / "instant"
    data = im.render_instant_memory(store, 10, save=True, data_dir=data_dir)

    assert data["chat_id"] == 10
    assert data["source"] == "telegram"
    assert data["max_messages"] == im.DEFAULT_MAX_MESSAGES == 60
    assert data["max_tokens"] == im.DEFAULT_MAX_TOKENS == 140_000
    assert data["count"] == 60
    assert data["dropped"] == 40
    assert data["estimated_tokens"] <= data["max_tokens"]
    assert [item["role"] for item in data["messages"]] == ["user", "assistant"] * 30

    path = Path(data["saved"])
    assert path.is_file()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["messages"] == data["messages"]
    assert loaded["chat_id"] == 10


def test_render_respects_token_budget(tmp_path: Path) -> None:
    store = _store(tmp_path, count=10)
    data = im.render_instant_memory(
        store, 10, max_messages=10, max_tokens=50, save=False
    )
    assert data["count"] < 10
    assert data["estimated_tokens"] <= 50
    assert data["messages"][-1]["content"].endswith("x" * 20)


def test_config_overrides_limits(tmp_path: Path) -> None:
    store = _store(tmp_path, count=10)

    class Cfg:
        def get_nested(self, section: str, key: str, default=None):
            return {"max_messages": 3, "max_tokens": 1000}.get(key, default)

    data = im.render_instant_memory(store, 10, config_mgr=Cfg(), save=False)
    assert data["max_messages"] == 3
    assert data["count"] == 3


def test_load_and_clear(tmp_path: Path) -> None:
    store = _store(tmp_path, count=5)
    data_dir = tmp_path / "instant"
    im.render_instant_memory(store, 10, save=True, data_dir=data_dir)
    assert im.load_instant_memory(10, data_dir=data_dir) is not None
    assert im.clear_instant_memory(10, data_dir=data_dir) is True
    assert im.load_instant_memory(10, data_dir=data_dir) is None
    assert im.clear_instant_memory(10, data_dir=data_dir) is False


def test_instant_memory_messages_returns_plain_roles(tmp_path: Path) -> None:
    store = _store(tmp_path, count=5)
    messages = im.instant_memory_messages(
        store, 10, save=True, data_dir=tmp_path / "instant"
    )
    assert messages
    assert all(set(item) == {"role", "content"} for item in messages)
    assert all(item["role"] in {"user", "assistant"} for item in messages)


def test_instant_memory_api_roundtrip(tmp_path: Path) -> None:
    store = _store(tmp_path, count=4)
    app = FastAPI()
    app.state.telegram_chat_store = store
    app.state.telegram_control = SimpleNamespace(
        snapshot=lambda: {"owner_id": 10}
    )
    app.state.config = None
    memory.register(app)
    client = TestClient(app)

    response = client.get("/memory/instant?target=10&save=1")
    assert response.status_code == 200
    payload = response.json()
    assert payload["chat_id"] == 10
    assert payload["count"] == 4
    assert [item["role"] for item in payload["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    deleted = client.delete("/memory/instant?target=10")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True

    missing = client.get("/memory/instant?target=999&save=0")
    assert missing.status_code == 404
