"""Telegram chat history tool and reply_to plumbing."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest


@pytest.fixture()
def telegram_env(tmp_path: Path, monkeypatch):
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.record_message(10, "Andrew", "inbound", "hello", message_id=5)
    store.record_message(10, "Aya", "outbound", "hi there", message_id=6)
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)
    return store, control


def test_chat_history_reads_messages(telegram_env) -> None:
    from aya.tools.runtime import TelegramChatHistory

    result = asyncio.run(TelegramChatHistory().run({"target": "owner"}))
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["chat_id"] == 10
    assert [row["text"] for row in payload["messages"]] == ["hello", "hi there"]
    assert payload["messages"][0]["direction"] == "them"
    assert payload["messages"][1]["direction"] == "Aya"
    assert payload["messages"][0]["id"] == 5


def test_chat_history_respects_limit(telegram_env) -> None:
    from aya.tools.runtime import TelegramChatHistory

    store, _ = telegram_env
    for index in range(10):
        store.record_message(10, "Andrew", "inbound", f"m{index}", message_id=100 + index)
    result = asyncio.run(TelegramChatHistory().run({"limit": 3}))
    assert result.success
    payload = json.loads(result.output)
    assert payload["count"] == 3
    assert [row["text"] for row in payload["messages"]] == ["m7", "m8", "m9"]


def test_chat_history_unknown_target_fails_cleanly(telegram_env) -> None:
    from aya.tools.runtime import TelegramChatHistory

    result = asyncio.run(TelegramChatHistory().run({"target": "nobody"}))
    assert not result.success


def test_chat_history_registered_and_documented() -> None:
    from aya.tools.runtime import build_registry, filter_tool_documentation, load_tool_documentation

    registry = build_registry()
    assert registry.get("telegram_chat_history") is not None
    filtered = filter_tool_documentation(
        load_tool_documentation(), {"telegram_chat_history"}
    )
    assert "## telegram_chat_history" in filtered


def test_telegram_send_queues_reply_to(telegram_env, monkeypatch) -> None:
    from aya.tools.runtime import TelegramSend, configure_telegram_outbox

    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        result = asyncio.run(
            TelegramSend().run({"target": "owner", "text": "answer", "reply_to": 6})
        )
        assert result.success, result.error
        assert queued[-1]["reply_to"] == 6
        assert "replying to 6" in result.output
    finally:
        configure_telegram_outbox(None)


def test_telegram_send_without_reply_omits_key(telegram_env) -> None:
    from aya.tools.runtime import TelegramSend, configure_telegram_outbox

    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        result = asyncio.run(TelegramSend().run({"target": "owner", "text": "plain"}))
        assert result.success, result.error
        assert "reply_to" not in queued[-1]
    finally:
        configure_telegram_outbox(None)


def test_media_send_queues_reply_to(telegram_env, tmp_path, monkeypatch) -> None:
    from aya.tools.runtime import MediaSend, configure_telegram_outbox

    media_file = tmp_path / "pic.png"
    media_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    class Record:
        path = str(media_file)
        kind = "image"
        caption = "cap"
        media_id = "m1"

    class Vault:
        def get(self, media_id):
            return Record()

        def increment_usage(self, media_id):
            return None

    monkeypatch.setattr("aya.media.vault.get_default_media_vault", lambda: Vault())
    queued: list[dict] = []
    configure_telegram_outbox(queued.append)
    try:
        result = asyncio.run(
            MediaSend().run({"target": "owner", "media_id": "m1", "reply_to": 9})
        )
        assert result.success, result.error
        assert queued[-1]["reply_to"] == 9
        assert queued[-1]["media_path"] == str(media_file)
    finally:
        configure_telegram_outbox(None)


def test_proactive_sender_passes_reply_to(telegram_env, monkeypatch) -> None:
    from aya.telegram.autoreply import AutoResponder

    _, control = telegram_env
    sent: dict[str, int] = {}

    class FakeClient:
        my_id = 100

        def get_chat_info(self, chat_id):
            return {"type": {"@type": "chatTypePrivate"}}

        def send_message(self, chat_id, text, reply_to_message_id=0):
            sent["reply_to"] = reply_to_message_id
            return 1

        def send_chat_action(self, chat_id, action):
            return None

        def get_private_peer(self, chat_id):
            return 0

    responder = AutoResponder(FakeClient(), lambda chat_id, content: "", control=control)
    captured: dict[str, int] = {}

    def fake_human_send(*args, **kwargs):
        captured["reply_to"] = int(args[2])
        return True

    monkeypatch.setattr(responder, "_human_send", fake_human_send)
    delivered = responder._send_proactive(
        10, "hello", threading.Event(), manual=True, reply_to=42
    )
    assert delivered is True
    assert captured["reply_to"] == 42
