"""Tests for the Telegram chat store."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from aya.api.history import (
    build_chat_history,
    build_current_memory,
    other_chats_digest,
)
from aya.telegram.chat_store import TelegramChatStore


def test_record_message_persists_peer_identity(tmp_path: Path) -> None:
    path = tmp_path / "chats.json"
    store = TelegramChatStore(path)
    store.record_message(
        10,
        "@friend",
        "inbound",
        "hello",
        timestamp=100.0,
        message_id=1,
        user_id=5,
        username="Friend",
    )
    reopened = TelegramChatStore(path)
    chat = reopened.get(10)
    assert chat is not None
    assert chat["user_id"] == 5
    assert chat["username"] == "friend"
    assert chat["last_inbound"]["text"] == "hello"


def test_duplicate_message_id_is_ignored(tmp_path: Path) -> None:
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "a", "inbound", "one", timestamp=1.0, message_id=7)
    store.record_message(10, "a", "inbound", "one", timestamp=2.0, message_id=7)
    chat = store.get(10)
    assert chat is not None
    assert len(chat["messages"]) == 1
    assert chat["last_interaction_at"] == 1.0


def test_proactive_metadata_is_tracked(tmp_path: Path) -> None:
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(
        10, "a", "outbound", "hi", timestamp=5.0, message_id=2, proactive=True
    )
    store.note_proactive_attempt(10, timestamp=6.0)
    store.note_proactive_failure(10, 99.0)
    chat = TelegramChatStore(store.path).get(10)
    assert chat is not None
    assert chat["last_proactive_at"] == 5.0
    assert chat["last_proactive_attempt_at"] == 6.0
    assert chat["proactive_backoff_until"] == 99.0


def test_manual_outreach_daily_limit_only(tmp_path: Path) -> None:
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "a", "inbound", "hi", timestamp=1.0, message_id=1)
    allowed, reason = store.manual_outreach_allowed(10, daily_limit=2, now=10.0)
    assert allowed and not reason
    store.note_manual_outreach(10, timestamp=10.0)

    # No cooldown: an immediate repeat is allowed, only the daily cap applies.
    allowed, _ = store.manual_outreach_allowed(10, daily_limit=2, now=20.0)
    assert allowed
    store.note_manual_outreach(10, timestamp=20.0)
    allowed, reason = store.manual_outreach_allowed(10, daily_limit=2, now=401.0)
    assert not allowed and "daily" in reason

    store.note_manual_outreach(10, timestamp=100000.0)
    allowed, _ = store.manual_outreach_allowed(10, daily_limit=2, now=100001.0)
    assert allowed


def test_excluded_chat_is_removed(tmp_path: Path) -> None:
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "a", "inbound", "hi", timestamp=1.0, message_id=1)
    store.exclude_chat(10)
    assert store.get(10) is None


def test_old_media_note_survives_in_chat_history(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(
        10, "a", "inbound", "[image: ramen with sausages]",
        timestamp=1.0, message_id=1,
    )
    for index in range(2, 22):
        store.record_message(
            10, "a", "inbound", f"plain {index}",
            timestamp=float(index), message_id=index,
        )
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_chat_history(
        app, context_id="telegram:10", source="telegram",
        current_text="what was on those photos?",
    )
    assert any("ramen with sausages" in item["content"] for item in history)


def test_short_term_window_is_30_of_100(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    store = TelegramChatStore(tmp_path / "chats.json")
    for index in range(1, 121):
        store.record_message(
            10, "a", "inbound", f"turn-{index}",
            timestamp=float(index), message_id=index,
        )
    chat = store.get(10)
    assert chat is not None
    assert len(chat["messages"]) == 100
    assert chat["messages"][0]["text"] == "turn-21"

    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_chat_history(
        app, context_id="telegram:10", source="telegram", current_text="summarize"
    )
    assert len(history) == 30
    assert history[0]["content"] == "turn-91"
    assert history[-1]["content"] == "turn-120"
    assert all(item["role"] in {"user", "assistant"} for item in history)


def test_time_window_filters_old_turns(tmp_path: Path, monkeypatch) -> None:
    import time

    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "1")
    store = TelegramChatStore(tmp_path / "chats.json")
    now = time.time()
    store.record_message(10, "a", "inbound", "very old", timestamp=now - 7200, message_id=1)
    store.record_message(10, "a", "inbound", "fresh", timestamp=now - 60, message_id=2)
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_chat_history(app, context_id="telegram:10", source="telegram")
    assert [item["content"] for item in history] == ["fresh"]


def test_retrieval_query_is_not_echoed_with_recent_turns(tmp_path: Path, monkeypatch) -> None:
    """Retrieval keys on the request alone — no "Recent:" echo of prior turns."""
    import asyncio
    from types import SimpleNamespace

    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.chat_store import TelegramChatStore

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "earlier question", timestamp=1.0, message_id=1)
    queries: list[str] = []

    class FakeDiary:
        async def get_context(self, query, **_kwargs):
            queries.append(query)
            return ""

    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="",
            telegram_chat_store=store,
            telegram_control=SimpleNamespace(is_owner=lambda uid: True),
            diary_engine=FakeDiary(),
            tool_documentation="",
            tool_registry=None,
            memory_graph=None,
        )
    )
    asyncio.run(
        _build_system_prompt_for_request(app, "check my calendar", "telegram:10", "telegram")
    )
    assert queries and all("\nRecent:" not in item for item in queries)
    assert queries[0].strip() == "check my calendar"


def test_other_chats_are_kept_out_of_the_message_window(tmp_path: Path, monkeypatch) -> None:
    """Other chats are background, never user-role lines in this chat.

    A ``role: user`` line reading ``[other chat: …]`` is indistinguishable from
    something the user said here, so it was answered as if it were a request.
    """
    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "current topic", timestamp=10, message_id=1)
    store.record_message(20, "B", "inbound", "bug in parser seen there", timestamp=11, message_id=2)
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_current_memory(
        app, context_id="telegram:10", source="telegram"
    )
    assert [item["content"] for item in history] == ["current topic"]
    digest = other_chats_digest(app, 10)
    assert [text for _name, text in digest] == ["bug in parser seen there"]


def test_recent_media_in_history_retains_visual_url(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image

    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    image = tmp_path / "photo.png"
    Image.new("RGB", (8, 8), "blue").save(image)

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "[media]", timestamp=10, message_id=1)
    store.update_message_text(
        10, 1, "[photo]", media_path=str(image), media_kind="image"
    )
    store.record_message(10, "Aya", "outbound", "cool blue square", timestamp=11, message_id=2)
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_current_memory(
        app, context_id="telegram:10", source="telegram", current_text="look closer"
    )
    assert isinstance(history[0]["content"], list)
    assert history[0]["content"][0]["text"] == "[photo]"
    assert history[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert history[1] == {"role": "assistant", "content": "cool blue square"}


def test_batched_user_turns_deduplicated(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "earlier", timestamp=9, message_id=1)
    store.record_message(10, "A", "inbound", "[GIF 1.2s]", timestamp=10, message_id=2)
    store.record_message(10, "A", "inbound", "now?", timestamp=11, message_id=3)
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_current_memory(
        app,
        context_id="telegram:10",
        source="telegram",
        current_text="[ts] A: [GIF 1.2s] [ts] A: now?",
    )
    assert [item["content"] for item in history] == ["earlier"]


def test_insert_history_goes_before_last_user_turn() -> None:
    from aya.api.history import insert_history

    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "NOW"},
    ]
    result = insert_history(messages, [{"role": "user", "content": "OLD"}])
    assert [item["content"] for item in result] == ["SYS", "OLD", "NOW"]


def test_telegram_history_messages_are_openai_roles(tmp_path: Path) -> None:
    from aya.api.history import telegram_history_messages

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "hello there", timestamp=1, message_id=1)
    store.record_message(10, "Aya", "outbound", "hi!", timestamp=2, message_id=2)
    history = telegram_history_messages(store, 10, limit=5)
    assert history == [
        {"role": "user", "content": "hello there"},
        {"role": "assistant", "content": "hi!"},
    ]


def test_insert_history_skips_inline_duplicates() -> None:
    from aya.api.history import insert_history

    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "older turn"},
        {"role": "assistant", "content": "older reply"},
        {"role": "user", "content": "brand new question"},
    ]
    result = insert_history(
        messages,
        [
            {"role": "user", "content": "older turn"},
            {"role": "assistant", "content": "older reply"},
        ],
    )
    assert result == messages


def test_insert_history_normalizes_timestamped_sender_prefix() -> None:
    from aya.api.history import insert_history

    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "[2026-01-01T10:00:00+00:00] Andrew: art"},
    ]
    result = insert_history(messages, [{"role": "user", "content": "art"}])
    assert result == messages
    result = insert_history(messages, [{"role": "user", "content": "[21:07] art"}])
    assert result == messages


def test_working_memory_default_limit_is_100() -> None:
    import inspect

    from aya.core.working_memory import WorkingMemoryManager

    signature = inspect.signature(WorkingMemoryManager.update_recent_context)
    assert signature.parameters["limit"].default == 100


def test_proactive_duplicate_message_id_updates_proactive_timestamp(tmp_path: Path) -> None:
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "a", "outbound", "hi", timestamp=10.0, message_id=77, proactive=False)
    store.record_message(10, "a", "outbound", "hi", timestamp=12.0, message_id=77, proactive=True)
    chat = TelegramChatStore(store.path).get(10)
    assert chat is not None
    assert chat["last_proactive_at"] == 12.0
    assert chat["messages"][0]["proactive"] is True


def test_service_chat_excluded_and_stale_media_not_reattached(tmp_path: Path, monkeypatch) -> None:
    from PIL import Image

    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "0")
    image = tmp_path / "photo.png"
    Image.new("RGB", (8, 8), "red").save(image)

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(777000, "Telegram", "inbound", "login code 12345", timestamp=10, message_id=1)
    store.record_message(10, "A", "inbound", "[photo]", timestamp=11, message_id=2)
    store.update_message_text(10, 2, "[photo]", media_path=str(image), media_kind="image")
    for idx in range(3, 8):
        store.record_message(10, "A", "inbound", f"msg {idx}", timestamp=10 + idx, message_id=idx)

    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))
    history = build_current_memory(app, context_id="telegram:10", source="telegram")
    assert all("login code 12345" not in str(item["content"]) for item in history)
    assert all(isinstance(item["content"], str) for item in history)


def test_history_timestamps_and_previous_turn_context(tmp_path: Path, monkeypatch) -> None:
    import time
    from aya.api.history import last_history_timestamp
    from aya.api.prompt_helpers import _current_time_context

    monkeypatch.setenv("AYA_CURRENT_MEMORY_HOURS", "1")
    now = time.time()
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(10, "A", "inbound", "earlier question", timestamp=now - 300, message_id=1)
    store.record_message(10, "Aya", "outbound", "earlier answer", timestamp=now - 240, message_id=2)
    store.record_message(10, "A", "inbound", "latest", timestamp=now, message_id=3)
    app = SimpleNamespace(state=SimpleNamespace(telegram_chat_store=store))

    stamped = build_current_memory(
        app,
        context_id="telegram:10",
        source="telegram",
        current_text="latest",
        include_timestamps=True,
    )
    assert len(stamped) == 2
    assert stamped[0]["content"].startswith("[") and stamped[0]["content"].endswith("earlier question")
    assert stamped[1]["content"].startswith("[") and stamped[1]["content"].endswith("earlier answer")

    last_ts = last_history_timestamp(
        app, context_id="telegram:10", source="telegram", current_text="latest"
    )
    assert abs(last_ts - (now - 240)) < 1.0
    ctx = _current_time_context(last_ts)
    assert "Previous turn:" in ctx



