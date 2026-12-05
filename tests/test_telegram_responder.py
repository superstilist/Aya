"""Tests for owner commands in the Telegram auto-responder."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx

import aya.env_config
from aya.telegram.autoreply import AutoResponder
from aya.telegram.chat_store import TelegramChatStore
from aya.telegram.control import TelegramControlStore
from aya.telegram.user_client import TdUser


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.sent_reply_to: list[int] = []
        self.my_id = 100
        self.users = {5: TdUser(5, "Friend", username="friend")}
        self.download_path: Path | None = None
        self.media_sent: list[tuple[str, int, str, str]] = []

    def download_file(self, file_id: int | str) -> Path | None:
        return self.download_path

    def send_message(
        self, chat_id: int, text: str, reply_to_message_id: int = 0
    ) -> int:
        self.sent.append((chat_id, text))
        self.sent_reply_to.append(reply_to_message_id)
        return len(self.sent)

    def send_chat_action(self, chat_id: int, action: str) -> None:
        return None

    def send_photo(self, chat_id: int, path, *, caption: str = "", **kwargs) -> int:
        self.media_sent.append(("photo", chat_id, str(path), caption))
        return 1

    def send_video(self, chat_id: int, path, *, caption: str = "", **kwargs) -> int:
        self.media_sent.append(("video", chat_id, str(path), caption))
        return 2

    def send_animation(self, chat_id: int, path, *, caption: str = "", **kwargs) -> int:
        self.media_sent.append(("animation", chat_id, str(path), caption))
        return 3

    def send_sticker(self, chat_id: int, path, *, emoji: str = "", **kwargs) -> int:
        self.media_sent.append(("sticker", chat_id, str(path), emoji))
        return 4

    def get_chat_type(self, chat_id: int) -> str:
        return "chatTypePrivate"

    def get_private_peer(self, chat_id: int) -> int:
        return 0

    def get_user(self, user_id: int) -> TdUser:
        return self.users.get(user_id, TdUser(user_id))

    def get_chat_info(self, chat_id: int) -> dict:
        return {"title": "Friend", "type": {"@type": "chatTypePrivate", "user_id": 5}}


def test_brain_responder_sends_router_api_key(monkeypatch) -> None:
    from aya.env_config import RouterSettings
    from aya.telegram.autoreply import make_brain_responder

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Here."}}]})

    monkeypatch.setattr(
        aya.env_config,
        "get_router_settings",
        lambda: RouterSettings("http://localhost:8081", "secret-test-key", "model"),
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _response_from_httpx(handler, request),
    )
    assert make_brain_responder("http://localhost:8081")(1, [{"type": "text", "text": "hi"}]) == "Here."
    assert seen == ["Bearer secret-test-key"]


def test_brain_responder_sends_chat_memory_as_openai_messages(monkeypatch) -> None:
    import json

    from aya.env_config import RouterSettings
    from aya.telegram.autoreply import make_brain_responder

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(
        aya.env_config,
        "get_router_settings",
        lambda: RouterSettings("http://localhost:8081", "secret-test-key", "model"),
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _response_from_httpx(handler, request),
    )
    history = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
    ]
    responder = make_brain_responder(
        "http://localhost:8081",
        history_provider=lambda chat_id: history if chat_id == 7 else [],
    )
    assert responder(7, [{"type": "text", "text": "now"}]) == "ok"
    messages = captured[0]["messages"]
    assert messages[0] == {"role": "user", "content": "earlier question"}
    assert messages[1] == {"role": "assistant", "content": "earlier answer"}
    assert messages[-1] == {"role": "user", "content": [{"type": "text", "text": "now"}]}


def test_brain_responder_drops_history_already_in_batch(monkeypatch) -> None:
    import json

    from aya.env_config import RouterSettings
    from aya.telegram.autoreply import make_brain_responder

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(
        aya.env_config,
        "get_router_settings",
        lambda: RouterSettings("http://localhost:8081", "secret-test-key", "model"),
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _response_from_httpx(handler, request),
    )
    responder = make_brain_responder(
        "http://localhost:8081",
        history_provider=lambda chat_id: [{"role": "user", "content": "art"}],
    )
    content = [{"type": "text", "text": "[2026-01-01T10:00:00+00:00] Andrew: art"}]
    assert responder(7, content) == "ok"
    assert captured[0]["messages"] == [{"role": "user", "content": content}]


def _response_from_httpx(handler: Any, request: Any) -> httpx.Response:
    from contextlib import contextmanager

    @contextmanager
    def response_context():
        yield handler(
            httpx.Request(
                request.get_method(),
                request.full_url,
                headers=dict(request.header_items()),
                content=request.data,
            )
        )

    return response_context()


def build_responder(
    tmp_path: Path,
) -> tuple[AutoResponder, FakeClient, TelegramControlStore]:
    client = FakeClient()
    control = TelegramControlStore(tmp_path / "control.json")
    responder = AutoResponder(
        client,
        lambda chat_id, content: "",
        my_id=client.my_id,
        control=control,
        chat_store=TelegramChatStore(tmp_path / "chats.json"),
    )
    return responder, client, control


def test_observe_relationship_updates_profile(tmp_path: Path, monkeypatch) -> None:
    import aya.memory.entities as entities_mod
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    import aya.telegram.relationships as relations_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.telegram.relationships import (
        RelationshipStore,
        configure_default_relationship_store,
    )

    responder, _, _ = build_responder(tmp_path)
    store = TelegramChatStore(tmp_path / "chats2.json")
    control = TelegramControlStore(tmp_path / "control2.json")
    control.ensure_owner(10)
    relations = RelationshipStore(tmp_path / "relations.json")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)
    monkeypatch.setattr(relations_mod, "_DEFAULT_STORE", relations)
    configure_default_relationship_store(relations)

    ingested: list[str] = []

    class FakeGraph:
        def ingest_text(self, text, **kwargs):
            ingested.append(text)
            return 1

    monkeypatch.setattr(entities_mod, "get_default_memory_graph", lambda: FakeGraph())
    try:
        responder._observe_relationship(store, 20, "inbound", "дякую, круто ❤️")
        profile = relations.get(20)
        assert profile["message_count"] == 1
        assert profile["positive_count"] >= 1
        assert profile["familiarity"] > 0
        assert ingested == ["дякую, круто ❤️"]
    finally:
        configure_default_relationship_store(None)



def test_help_lists_commands(tmp_path: Path) -> None:
    responder, client, _ = build_responder(tmp_path)
    responder._handle_command(1, "/help")
    assert client.sent
    assert "Aya Telegram controls" in client.sent[-1][1]
    assert "no asterisks" not in client.sent[-1][1]
    assert "/call" in client.sent[-1][1]
    assert "/hangup" in client.sent[-1][1]


def test_owner_call_commands_dial_and_hang_up(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.call_bridge as bridge_mod
    import aya.telegram.call_history as history_mod
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore

    monkeypatch.setattr(bridge_mod, "_DEFAULT_BRIDGE", None)
    monkeypatch.setattr(
        bridge_mod, "_resolve_call_target", lambda target: (5, "")
    )
    monkeypatch.setattr(
        history_mod,
        "_DEFAULT_STORE",
        CallHistoryStore(tmp_path / "calls.json"),
    )

    class CallClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.created: list[int] = []
            self.discarded: list[int] = []

        def create_call(self, user_id: int, *, is_video: bool = False) -> dict:
            self.created.append(int(user_id))
            return {"id": 700, "user_id": int(user_id)}

        def discard_call(self, call_id: int, **kwargs) -> dict:
            self.discarded.append(int(call_id))
            return {}

    client = CallClient()
    responder = AutoResponder(
        client,
        lambda chat_id, content: "",
        my_id=client.my_id,
        control=TelegramControlStore(tmp_path / "control.json"),
        chat_store=TelegramChatStore(tmp_path / "chats.json"),
    )

    responder._handle_command(1, "/call @friend")
    assert client.created == [5]
    assert "Calling" in client.sent[-1][1]

    # /calls lists the active media session when one exists.
    bridge = responder._call_bridge
    assert isinstance(bridge, TelegramCallBridge)
    bridge._calls[700] = {
        "call_id": 700,
        "user_id": 5,
        "live_ready": True,
        "transcript": [],
    }
    bridge._user_to_call[5] = 700
    responder._handle_command(1, "/calls")
    assert "700" in client.sent[-1][1]

    responder._handle_command(1, "/hangup 5")
    assert client.discarded == [700]
    assert bridge.active_calls() == []

    responder._handle_command(1, "/hangup")
    assert "No matching active call" in client.sent[-1][1]


def test_auto_toggle_is_persisted(tmp_path: Path) -> None:
    responder, client, control = build_responder(tmp_path)
    responder._handle_command(1, "/auto off")
    assert control.auto_reply_enabled() is False
    assert "off" in client.sent[-1][1].lower()

    responder._handle_command(1, "/auto on")
    assert control.auto_reply_enabled() is True
    assert TelegramControlStore(control.path).auto_reply_enabled() is True


def test_mute_and_unmute(tmp_path: Path) -> None:
    responder, _, control = build_responder(tmp_path)
    responder._handle_command(1, "/mute 5")
    assert control.is_muted()
    responder._handle_command(1, "/unmute")
    assert not control.is_muted()


def test_allow_and_deny(tmp_path: Path) -> None:
    responder, client, control = build_responder(tmp_path)
    responder._handle_command(1, "/allow @Friend")
    assert control.is_allowed(0, "friend")
    assert not control.is_allowed(5, "stranger")
    responder._handle_command(1, "/deny @Friend")
    assert not control.is_allowed(0, "friend")
    assert "Removed" in client.sent[-1][1]


def test_allow_all_opens_dms(tmp_path: Path) -> None:
    responder, client, control = build_responder(tmp_path)
    responder._handle_command(1, "/allow all")
    assert control.is_allowed(5, "stranger")
    assert "open" in client.sent[-1][1].lower()
    responder._handle_command(1, "/allowlist")
    assert "everyone" in client.sent[-1][1].lower()


def test_unknown_command(tmp_path: Path) -> None:
    responder, client, _ = build_responder(tmp_path)
    responder._handle_command(1, "/nonsense")
    assert "Unknown command" in client.sent[-1][1]


def test_inbound_message_is_recorded_and_queued(tmp_path: Path) -> None:

    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    update = {
        "@type": "updateNewMessage",
        "message": {
            "id": 1,
            "chat_id": 10,
            "is_outgoing": False,
            "sender_id": {"@type": "messageSenderUser", "user_id": 5},
            "content": {"@type": "messageText", "text": {"text": "hello"}},
            "date": 1000,
        },
    }
    assert responder.handle_update(update) is True
    chat = responder.chat_store.get(10)
    assert chat is not None
    assert chat["user_id"] == 5
    assert chat["messages"][0]["text"] == "hello"
    assert 10 in responder._pending


def test_batch_quiet_window_is_2_3_seconds(tmp_path: Path) -> None:
    responder, _, _ = build_responder(tmp_path)
    assert responder.batch_quiet_seconds == 2.3


def _reaction_update(
    *, message_id: int = 42, sender_id: int = 5, emoji: str = "❤️", chat_id: int = 10
) -> dict[str, Any]:
    return {
        "@type": "updateMessageReactions",
        "chat_id": chat_id,
        "message_id": message_id,
        "old_reactions": [],
        "new_reactions": [
            {
                "type": {"@type": "reactionTypeEmoji", "emoji": emoji},
                "total_count": 1,
                "is_chosen": False,
                "used_sender_id": {"@type": "messageSenderUser", "user_id": sender_id},
            }
        ],
    }


def _interaction_info_update(
    *, message_id: int = 42, sender_id: int = 5, emoji: str = "❤️", chat_id: int = 10
) -> dict[str, Any]:
    """Exact payload tdjson 1.8.x delivers when a reaction changes."""
    return {
        "@type": "updateMessageInteractionInfo",
        "chat_id": chat_id,
        "message_id": message_id,
        "interaction_info": {
            "@type": "messageInteractionInfo",
            "view_count": 3,
            "forward_count": 0,
            "reactions": {
                "@type": "messageReactions",
                "reactions": [
                    {
                        "@type": "messageReaction",
                        "type": {"@type": "reactionTypeEmoji", "emoji": emoji},
                        "total_count": 1,
                        "is_chosen": False,
                        "used_sender_id": {
                            "@type": "messageSenderUser",
                            "user_id": sender_id,
                        },
                        "recent_sender_ids": [
                            {"@type": "messageSenderUser", "user_id": sender_id}
                        ],
                    }
                ],
                "are_tags": False,
                "paid_reactors": [],
                "can_get_added_reactions": False,
            },
        },
    }


def test_interaction_info_reaction_is_noticed_and_answered(
    tmp_path: Path, monkeypatch
) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "оце важливо", message_id=42
    )

    assert responder.handle_update(_interaction_info_update()) is True
    chat = responder.chat_store.get(10)
    assert chat["reactions"][-1]["message_id"] == 42
    assert chat["reactions"][-1]["on_own_message"] is True
    pending = responder._pending[10][0]
    assert "[reaction]" in pending[-1]["text"]

    # The same full-state report replayed by TDLib must not answer twice.
    assert responder.handle_update(_interaction_info_update()) is False
    assert len(responder._pending[10][0]) == 1
    responder.stop(timeout=2)


def test_interaction_info_unions_used_and_recent_senders(
    tmp_path: Path, monkeypatch
) -> None:
    responder, client, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "своє", message_id=42
    )
    update = _interaction_info_update(sender_id=client.my_id)
    update["interaction_info"]["reactions"]["reactions"][0]["recent_sender_ids"] = [
        {"@type": "messageSenderUser", "user_id": 7}
    ]

    assert responder.handle_update(update) is True
    assert "[reaction]" in responder._pending[10][0][-1]["text"]
    responder.stop(timeout=2)


def test_interaction_info_view_change_without_reactions_is_ignored(
    tmp_path: Path, monkeypatch
) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)

    update = _interaction_info_update()
    update["interaction_info"]["reactions"]["reactions"][:] = []
    assert responder.handle_update(update) is False
    assert 10 not in responder._pending
    responder.stop(timeout=2)


def _bind_relations(tmp_path: Path, monkeypatch):
    import aya.telegram.relationships as relations_mod
    from aya.telegram.relationships import RelationshipStore

    relations = RelationshipStore(tmp_path / "relations.json")
    monkeypatch.setattr(relations_mod, "_DEFAULT_STORE", relations)
    return relations


def test_reaction_on_aya_message_is_noticed_and_answered(
    tmp_path: Path, monkeypatch
) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "оце важливо", message_id=42
    )

    assert responder.handle_update(_reaction_update()) is True
    chat = responder.chat_store.get(10)
    assert chat["reactions"][-1]["message_id"] == 42
    assert chat["reactions"][-1]["on_own_message"] is True
    pending = responder._pending[10][0]
    assert "[reaction]" in pending[-1]["text"]
    assert "❤️" in pending[-1]["text"]

    # An identical update (TDLib can replay state) must not answer twice.
    assert responder.handle_update(_reaction_update()) is False
    assert len(responder._pending[10][0]) == 1
    responder.stop(timeout=2)


def test_reaction_by_aya_herself_is_ignored(tmp_path: Path, monkeypatch) -> None:
    responder, client, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "своє", message_id=42
    )

    assert responder.handle_update(_reaction_update(sender_id=client.my_id)) is False
    assert 10 not in responder._pending
    assert responder.chat_store.get(10).get("reactions", []) == []
    responder.stop(timeout=2)


def test_reaction_on_foreign_message_is_recorded_but_not_answered(
    tmp_path: Path, monkeypatch
) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    _bind_relations(tmp_path, monkeypatch)

    assert responder.handle_update(_reaction_update(message_id=99)) is True
    chat = responder.chat_store.get(10)
    assert chat["reactions"][-1]["on_own_message"] is False
    assert 10 not in responder._pending
    responder.stop(timeout=2)


def test_muted_reaction_does_not_queue_a_reply(tmp_path: Path, monkeypatch) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    control.mute(10)
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "своє", message_id=42
    )

    assert responder.handle_update(_reaction_update()) is True
    assert 10 not in responder._pending
    assert responder.chat_store.get(10)["reactions"]
    responder.stop(timeout=2)


def test_reaction_reply_gap_blocks_immediate_second_answer(
    tmp_path: Path, monkeypatch
) -> None:
    responder, _, control = build_responder(tmp_path)
    control.set_allow_all(True)
    responder.reaction_reply_gap_seconds = 300.0
    _bind_relations(tmp_path, monkeypatch)
    responder.chat_store.record_message(
        10, "Aya", "outbound", "своє", message_id=42
    )
    # A reaction reply just went out in this chat: stay quiet for the gap.
    responder._last_reaction_reply_at[10] = time.monotonic()

    assert responder.handle_update(_reaction_update(emoji="❤️")) is True
    assert 10 not in responder._pending
    assert responder.chat_store.get(10)["reactions"]
    responder.stop(timeout=2)


def test_telegram_style_handles_repeated_greetings_once() -> None:
    prompt = Path(__file__).parents[1] / "aya" / "telegram" / "prompts" / "chat_style.md"
    text = prompt.read_text(encoding="utf-8")
    assert "TELEGRAM FORMAT" in text
    assert "Never answer a greeting with a one-word greeting" in text


def test_two_quick_messages_batch_into_one_ai_call(tmp_path: Path, monkeypatch) -> None:
    responder, _, _ = build_responder(tmp_path)
    captured: list[list[dict]] = []

    def fake_process(chat_id, messages, stop_event=None):
        captured.append(messages)
        return True

    monkeypatch.setattr(responder, "_process_batch", fake_process)
    for msg_id, text in ((1, "first"), (2, "second")):
        responder.handle_update(
            {
                "@type": "updateNewMessage",
                "message": {
                    "id": msg_id,
                    "chat_id": 10,
                    "is_outgoing": False,
                    "sender_id": {"@type": "messageSenderUser", "user_id": 5},
                    "content": {"@type": "messageText", "text": {"text": text}},
                    "date": 1000 + msg_id,
                },
            }
        )
    assert len(responder._pending[10][0]) == 2
    responder.flush_due_batches()
    futures = list(responder._inflight.values())
    if futures:
        futures[0].result(timeout=5)
    assert len(captured) == 1
    assert [item["text"] for item in captured[0]] == ["first", "second"]
    responder.stop(timeout=2)


class TestBatchEnvelope:
    """The batch must read as the user writing now, not as pasted log material."""

    def test_live_line_is_sender_first(self) -> None:
        from aya.telegram.autoreply import batch_line

        line = batch_line("Andrew", "open browser and search my organization", 0)
        assert line.startswith("Andrew: ")
        assert "open browser" in line
        # No ISO timestamp: that shape is what made a live request look pasted.
        assert "[" not in line
        stamped = batch_line("Andrew", "art", 1767261600)
        assert stamped.startswith("Andrew (")
        assert "art" in stamped

    def test_batch_envelope_is_normalized_back_to_the_raw_text(self) -> None:
        from aya.api.history import normalize_history_text
        from aya.telegram.autoreply import batch_line

        # Without the sender name the line is prose, not an envelope.
        assert normalize_history_text(batch_line("Andrew", "hey", 0)) == "andrew: hey"
        # With it, the comparison key is the message alone.
        assert (
            normalize_history_text(
                batch_line("Andrew", "open browser adn searhc my vey oragnziation", 0),
                sender="Andrew",
            )
            == "open browser adn searhc my vey oragnziation"
        )

    def test_normalize_strips_every_envelope_shape(self) -> None:
        from aya.api.history import normalize_history_text

        assert (
            normalize_history_text("[2026-01-01T10:00:00+00:00] Andrew: art") == "art"
        )
        assert normalize_history_text("[2026-01-01T10:00:00+00:00] art") == "art"
        assert normalize_history_text("[21:07] art") == "art"
        assert normalize_history_text("[01-02 21:07] art") == "art"
        assert normalize_history_text("Andrew (21:07): art", sender="Andrew") == "art"
        assert normalize_history_text("Andrew: art", sender="Andrew") == "art"
        # Ordinary prose with a time in parentheses is not an envelope.
        assert normalize_history_text("Meeting (10:30): notes") == "meeting (10:30): notes"

    def test_single_message_batch_quotes_the_message(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        responder, client, _ = build_responder(tmp_path)
        replies = iter(["Зроблено"])
        responder.respond = lambda chat_id, content: next(replies)
        responder.delay_scale = 0.0
        responder._process_batch(
            10, [{"message": {"id": 7, "date": 1000}, "text": "ping", "sender": "Friend"}]
        )
        assert client.sent_reply_to[-1] == 7
        responder.stop(timeout=2)

    def test_multi_message_batch_is_not_a_quote_reply(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        responder, client, _ = build_responder(tmp_path)
        responder.respond = lambda chat_id, content: "Відповіла"
        responder.delay_scale = 0.0
        responder._process_batch(
            10,
            [
                {"message": {"id": 7, "date": 1000}, "text": "first", "sender": "Friend"},
                {"message": {"id": 8, "date": 1001}, "text": "second", "sender": "Friend"},
            ],
        )
        assert client.sent_reply_to[-1] == 0
        responder.stop(timeout=2)

    def test_live_turn_is_not_duplicated_from_history(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from aya.api.history import insert_history

        live = [{"type": "text", "text": "Andrew (21:07): open the browser"}]
        # History repeats the same words as the live turn and must be dropped.
        result = insert_history(
            [{"role": "user", "content": live}],
            [{"role": "user", "content": "open the browser"}],
        )
        assert result == [{"role": "user", "content": live}]

    def test_long_reply_does_not_split_without_a_separator_or_blank_lines(
        self,
    ) -> None:
        from aya.telegram.autoreply import split_reply_parts

        text = " ".join(["речення"] * 120)
        assert len(split_reply_parts(text)) == 1

    def test_multi_image_batch_is_combined_into_one_image_part(
        self, tmp_path: Path
    ) -> None:
        import base64
        import io

        from PIL import Image

        def _data_url(color: tuple[int, int, int]) -> str:
            buf = io.BytesIO()
            Image.new("RGB", (64, 64), color).save(buf, format="PNG")
            return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        captured: list[list[dict]] = []
        responder, _, _ = build_responder(tmp_path)
        responder.respond = lambda chat_id, content: (captured.append(content) or "Бачу всі 3")
        responder.delay_scale = 0.0
        responder._process_batch(
            10,
            [
                {"message": {"id": 1, "date": 1000}, "text": "[photo] m1", "sender": "Andrew", "image_url": _data_url((255, 0, 0))},
                {"message": {"id": 2, "date": 1001}, "text": "[photo] m2", "sender": "Andrew", "image_url": _data_url((0, 255, 0))},
                {"message": {"id": 3, "date": 1002}, "text": "[photo] m3", "sender": "Andrew", "image_url": _data_url((0, 0, 255))},
            ],
        )
        responder.stop(timeout=2)
        assert len(captured) == 1
        image_parts = [p for p in captured[0] if p.get("type") == "image_url"]
        assert len(image_parts) == 1
        text_parts = " ".join(p.get("text", "") for p in captured[0] if p.get("type") == "text")
        assert "combined contact sheet of 3 images" in text_parts


def test_flush_due_batches_dispatches_work(tmp_path: Path) -> None:
    responder, _, _ = build_responder(tmp_path)
    responder._pending[10] = (
        [{"message": {"id": 1, "date": 1000}, "text": "hello", "sender": "friend"}],
        time.monotonic() - 1,
    )
    responder.flush_due_batches()
    assert 10 not in responder._pending
    assert 10 in responder._inflight
    responder.stop(timeout=2)


def test_media_item_sends_sticker_and_video_fallback(tmp_path: Path) -> None:
    import threading

    responder, client, _ = build_responder(tmp_path)
    webp = tmp_path / "sticker.webp"
    webp.write_bytes(b"webp")
    webm = tmp_path / "sticker.webm"
    webm.write_bytes(b"webm")
    stop = threading.Event()

    assert responder._send_media_item(
        1, {"media_path": str(webp), "media_kind": "sticker", "caption": ""}, stop
    )
    assert client.media_sent[-1][0] == "sticker"
    assert responder._send_media_item(
        1, {"media_path": str(webm), "media_kind": "sticker", "caption": ""}, stop
    )
    assert client.media_sent[-1][0] == "video"


def test_tdlib_user_client_read_and_media_send_primitives(tmp_path: Path) -> None:
    from aya.telegram.user_client import TelegramAuthError, TelegramUserClient

    sent_calls: list[dict] = []

    class DummyTd:
        pass

    client = TelegramUserClient(12345, "hash", tmp_path / "db", td=DummyTd())
    client._client_id = 1

    def fake_call(req, timeout=60.0):
        sent_calls.append(req)
        return {"id": len(sent_calls)}

    client.call = fake_call  # type: ignore[method-assign]

    assert client.view_messages(99, [10, 20]) is True
    assert sent_calls[-1] == {
        "@type": "viewMessages",
        "chat_id": 99,
        "message_ids": [10, 20],
        "force_read": True,
    }
    assert client.view_messages(99, []) is False

    photo = tmp_path / "img.png"
    photo.write_bytes(b"png")
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"mp4")
    gif = tmp_path / "anim.mp4"
    gif.write_bytes(b"gif")
    sticker = tmp_path / "st.webp"
    from PIL import Image

    Image.new("RGBA", (8, 8)).save(sticker, format="WEBP")

    assert client.send_photo(99, photo, caption="pic") == 2
    photo_content = sent_calls[-1]["input_message_content"]
    assert photo_content["@type"] == "inputMessagePhoto"
    assert photo_content["photo"]["@type"] == "inputPhoto"
    assert photo_content["photo"]["photo"]["@type"] == "inputFileLocal"
    assert client.send_video(99, video, caption="vid") == 3
    video_content = sent_calls[-1]["input_message_content"]
    assert video_content["@type"] == "inputMessageVideo"
    assert video_content["video"]["@type"] == "inputVideo"
    assert video_content["video"]["video"]["@type"] == "inputFileLocal"
    assert video_content["video"]["supports_streaming"] is True
    assert client.send_animation(99, gif) == 4
    animation_content = sent_calls[-1]["input_message_content"]
    assert animation_content["@type"] == "inputMessageAnimation"
    assert animation_content["animation"]["@type"] == "inputAnimation"
    assert animation_content["animation"]["animation"]["@type"] == "inputFileLocal"
    assert client.send_sticker(99, sticker, emoji="🐱") == 5
    content = sent_calls[-1]["input_message_content"]
    assert content["@type"] == "inputMessageSticker"
    assert content["emoji"] == "🐱"
    assert content["sticker"]["@type"] == "inputSticker"
    assert content["sticker"]["sticker"]["@type"] == "inputFileLocal"
    assert content["sticker"]["width"] > 0
    assert content["sticker"]["height"] > 0

    try:
        client.send_photo(99, tmp_path / "missing.png")
    except TelegramAuthError:
        pass
    else:
        raise AssertionError("expected TelegramAuthError for missing media file")


def test_smart_typing_and_read_receipts_on_batch(tmp_path: Path) -> None:
    from aya.telegram.autoreply import AutoResponder

    class TrackingClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.actions: list[tuple[int, str]] = []
            self.read_ids: list[tuple[int, list[int]]] = []

        def send_chat_action(self, chat_id: int, action: str) -> None:
            self.actions.append((chat_id, action))

        def view_messages(self, chat_id: int, message_ids: list[int], *, force_read: bool = True) -> bool:
            self.read_ids.append((chat_id, list(message_ids)))
            return True

    client = TrackingClient()
    control = TelegramControlStore(tmp_path / "control.json")
    control.set_allow_all(True)
    replies = ["[no_reply]", "ok", "Yes, that longer answer definitely needs typing."]
    responder = AutoResponder(
        client,
        lambda chat_id, content: replies.pop(0),
        my_id=client.my_id,
        delay_scale=0.0,
        control=control,
        chat_store=TelegramChatStore(tmp_path / "chats.json"),
    )

    # Queuing must not immediately show typing
    responder.handle_update(
        {
            "@type": "updateNewMessage",
            "message": {
                "id": 11, "chat_id": 10, "is_outgoing": False,
                "sender_id": {"@type": "messageSenderUser", "user_id": 5},
                "content": {"@type": "messageText", "text": {"text": "ping"}},
                "date": 1000,
            },
        }
    )
    assert client.actions == []

    # [no_reply] marks read without typing
    responder._process_batch(10, [{"message": {"id": 11, "date": 1000}, "text": "ping", "sender": "Friend"}])
    assert client.read_ids == [(10, [11])]
    assert client.actions == []

    # Short <=8 char reply skips typing indicator
    responder._process_batch(10, [{"message": {"id": 12, "date": 1001}, "text": "hey", "sender": "Friend"}])
    assert client.read_ids[-1] == (10, [12])
    assert client.actions == []
    assert client.sent[-1] == (10, "ok")

    # Normal reply shows typing once before sending
    responder._process_batch(10, [{"message": {"id": 13, "date": 1002}, "text": "tell me", "sender": "Friend"}])
    assert client.read_ids[-1] == (10, [13])
    assert client.actions == [(10, "chatActionTyping")]
    assert client.sent[-1][1].startswith("Yes, that longer answer")
    responder.stop(timeout=2)


def test_manual_queue_dispatches_even_when_proactive_disabled(tmp_path: Path) -> None:
    responder, client, _ = build_responder(tmp_path)
    responder.proactive_enabled = False
    responder.proactive_poll_url = "http://localhost/proactive"
    responder.delay_scale = 0.0
    responder._proactive_queue.append(
        {"source": "manual", "chat_id": 1, "text": "hello", "created_at": time.time()}
    )
    try:
        responder._poll_and_dispatch_proactive(time.monotonic())
        assert responder._proactive_future is not None
        assert responder._proactive_future.result(timeout=5) is True
        assert client.sent[-1] == (1, "hello")
    finally:
        responder.stop()


def test_manual_media_queue_dispatches(tmp_path: Path) -> None:
    responder, client, _ = build_responder(tmp_path)
    responder.proactive_enabled = False
    responder.proactive_poll_url = "http://localhost/proactive"
    responder.delay_scale = 0.0
    media_path = tmp_path / "note.png"
    media_path.write_bytes(b"x")
    responder._proactive_queue.append(
        {
            "source": "manual",
            "chat_id": 1,
            "media_path": str(media_path),
            "media_kind": "image",
            "caption": "look",
        }
    )
    try:
        responder._poll_and_dispatch_proactive(time.monotonic())
        assert responder._proactive_future is not None
        assert responder._proactive_future.result(timeout=5) is True
        assert client.media_sent[-1] == ("photo", 1, str(media_path), "look")
    finally:
        responder.stop()


def test_sleep_blocks_listening_and_up_aya_wakes_and_writes_diary(tmp_path: Path) -> None:
    from aya.telegram.autoreply import AutoResponder, is_wake_phrase

    assert is_wake_phrase("up Aya")
    assert is_wake_phrase("hey, wake up aya please")
    assert is_wake_phrase("Ая прокидайся")
    assert not is_wake_phrase("how is it going")

    class ReadClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.read_ids: list[tuple[int, list[int]]] = []

        def view_messages(self, chat_id: int, message_ids: list[int], *, force_read: bool = True) -> bool:
            self.read_ids.append((chat_id, list(message_ids)))
            return True

    client = ReadClient()
    control = TelegramControlStore(tmp_path / "control.json")
    control.set_allow_all(True)
    control.enter_sleep(60, reason="night")
    api_calls: list[tuple[str, str, dict | None]] = []
    seen_batches: list[list[dict]] = []

    responder = AutoResponder(
        client,
        lambda chat_id, content: (seen_batches.append(content), "I'm awake now.")[1],
        my_id=client.my_id,
        delay_scale=0.0,
        api_url="http://127.0.0.1:8081",
        control=control,
        chat_store=TelegramChatStore(tmp_path / "chats.json"),
    )
    responder._api_json = lambda method, path, payload=None, timeout=20.0: (  # type: ignore[method-assign]
        api_calls.append((method, path, payload)), {"ok": True}
    )[1]

    # Normal message ignored while sleeping (stays unread, not queued)
    accepted = responder.handle_update(
        {
            "@type": "updateNewMessage",
            "message": {
                "id": 21, "chat_id": 10, "is_outgoing": False,
                "sender_id": {"@type": "messageSenderUser", "user_id": 5},
                "content": {"@type": "messageText", "text": {"text": "are you there?"}},
                "date": 2000,
            },
        }
    )
    assert accepted is False
    assert control.is_sleeping() is True
    assert client.read_ids == []
    assert 10 not in responder._pending

    # Wake phrase breaks sleep, calls /memory/wake, and queues missed + wake messages
    woke = responder.handle_update(
        {
            "@type": "updateNewMessage",
            "message": {
                "id": 22, "chat_id": 10, "is_outgoing": False,
                "sender_id": {"@type": "messageSenderUser", "user_id": 5},
                "content": {"@type": "messageText", "text": {"text": "up Aya"}},
                "date": 2005,
            },
        }
    )
    assert woke is True
    assert control.is_sleeping() is False
    responder.flush_due_batches()
    for fut in list(responder._inflight.values()):
        fut.result(timeout=5)
    assert responder._executor is not None
    responder._executor.shutdown(wait=True)
    responder.stop(timeout=2)
    assert any(path == "/memory/wake" for _, path, _ in api_calls)
    assert client.read_ids == [(10, [21, 22])]
    assert len(seen_batches) == 1
    assert any("are you there?" in part["text"] for part in seen_batches[0])
    assert any("up Aya" in part["text"] for part in seen_batches[0])


def test_incoming_call_decision_accepts_and_declines(tmp_path: Path) -> None:
    class CallClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.accepted: list[tuple[int, dict | None]] = []
            self.discarded: list[int] = []

        def accept_call(self, call_id: int, *, protocol: dict | None = None) -> dict:
            self.accepted.append((call_id, protocol))
            return {}

        def discard_call(self, call_id: int, **kwargs) -> dict:
            self.discarded.append(call_id)
            return {}

    client = CallClient()
    control = TelegramControlStore(tmp_path / "control.json")
    control.set_allow_all(True)
    decisions = iter(["yes, pick up", "no, busy"])
    responder = AutoResponder(
        client,
        lambda chat_id, content: next(decisions),
        my_id=client.my_id,
        control=control,
        chat_store=TelegramChatStore(tmp_path / "chats.json"),
    )

    proto = {"@type": "callProtocol", "library_versions": ["13.0.0", "8.0.0"]}
    responder.handle_update(
        {
            "@type": "updateCall",
            "call": {
                "id": 101,
                "user_id": 5,
                "is_outgoing": False,
                "state": {"@type": "callStatePending", "protocol": proto},
            },
        }
    )
    responder.handle_update(
        {
            "@type": "updateCall",
            "call": {
                "id": 102,
                "user_id": 5,
                "is_outgoing": False,
                "state": {"@type": "callStatePending", "protocol": proto},
            },
        }
    )
    responder.stop(timeout=2)

    assert client.accepted == [(101, proto)]
    assert client.discarded == [102]


