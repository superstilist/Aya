"""Unified Telegram control, relationship profiles, recycle bin and audit log."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aya.telegram.user_client import TelegramAuthError


class FakeTd:
    """In-memory TDLib request router used as ``client.call``."""

    def __init__(self) -> None:
        self.chats: dict[int, dict[int, dict]] = {}
        self.deleted: list[dict] = []
        self.edited: list[dict] = []
        self.reactions: list[dict] = []
        self.pinned: dict[int, int] = {}
        self.forwarded: list[dict] = []
        self.requests: list[dict] = []
        self.available: list[str] = ["\U0001F44D", "\U0001F525", "\U0001F389"]
        self.unavailable: list[str] = []
        self.legacy_reactions = False

    def add(
        self,
        message_id: int,
        *,
        chat_id: int = 10,
        text: str = "",
        outgoing: bool = False,
        reply_to: int = 0,
        can_all: bool = True,
        can_self: bool = False,
        forward_from_chat_id: int = 0,
    ) -> dict:
        message = {
            "id": int(message_id),
            "date": 1700000000 + int(message_id),
            "is_outgoing": bool(outgoing),
            "sender_id": {
                "@type": "messageSenderUser",
                "user_id": 10 if outgoing else 20,
            },
            "content": {"@type": "messageText", "text": {"text": text}},
            "can_be_deleted_for_all_users": bool(can_all),
            "can_be_deleted_only_for_self": bool(can_self),
        }
        if reply_to:
            message["reply_to"] = {
                "@type": "messageReplyToMessage",
                "message_id": int(reply_to),
            }
        if forward_from_chat_id:
            message["forward_info"] = {
                "@type": "messageForwardInfo",
                "origin": {
                    "@type": "messageOriginChat",
                    "chat_id": int(forward_from_chat_id),
                    "sender_name": "Bohdan",
                },
            }
        self.chats.setdefault(int(chat_id), {})[int(message_id)] = message
        return message

    def request(self, request: dict, timeout: float = 60.0) -> dict:
        self.requests.append(dict(request))
        kind = request["@type"]
        chat_id = int(request.get("chat_id") or 0)
        if kind == "getChat":
            return {
                "id": chat_id,
                "title": "Andrew",
                "type": {"@type": "chatTypePrivate", "user_id": chat_id},
                "pinned_message_id": self.pinned.get(chat_id, 0),
            }
        if kind == "getMessage":
            return self.chats[chat_id][int(request["message_id"])]
        if kind == "getMessages":
            wanted = {int(mid) for mid in request["message_ids"]}
            rows = [
                message
                for mid, message in self.chats.get(chat_id, {}).items()
                if mid in wanted
            ]
            return {"messages": rows}
        if kind == "getChatHistory":
            rows = sorted(
                self.chats.get(chat_id, {}).values(),
                key=lambda item: item["id"],
                reverse=True,
            )
            offset = int(request.get("offset") or 0)
            limit = int(request.get("limit") or 50)
            return {"messages": rows[offset : offset + limit]}
        if kind == "deleteMessages":
            ids = [int(mid) for mid in request["message_ids"]]
            for mid in ids:
                self.chats.get(chat_id, {}).pop(mid, None)
            self.deleted.append(
                {"chat_id": chat_id, "ids": ids, "revoke": bool(request.get("revoke"))}
            )
            return {"@type": "ok"}
        if kind == "editMessageText":
            message = self.chats[chat_id][int(request["message_id"])]
            text = request["input_message_content"]["text"]["text"]
            message["content"] = {"@type": "messageText", "text": {"text": text}}
            self.edited.append({"chat_id": chat_id, "id": message["id"], "text": text})
            return message
        if kind == "forwardMessages":
            self.forwarded.append(dict(request))
            return {"messages": [{"id": 900 + index} for index in range(len(request["message_ids"]))]}
        if kind == "setMessageReaction":
            if self.legacy_reactions:
                raise TelegramAuthError(
                    'setMessageReaction failed: Unknown class "setMessageReaction" (code 400)'
                )
            self.reactions.append(dict(request))
            return {"@type": "ok"}
        if kind == "removeMessageReaction":
            reaction_type = (request.get("reaction_type") or {}).get("@type")
            if self.legacy_reactions and reaction_type == "reactionTypeEmpty":
                raise TelegramAuthError(
                    'removeMessageReaction failed: Unknown class "reactionTypeEmpty" (code 400)'
                )
            self.reactions.append(dict(request))
            return {"@type": "ok"}
        if kind == "addMessageReaction":
            emoji = str((request.get("reaction_type") or {}).get("emoji") or "")
            if emoji in self.unavailable:
                raise RuntimeError(
                    "addMessageReaction failed: The reaction isn't available "
                    "for the message (code 400)"
                )
            self.reactions.append(dict(request))
            return {"@type": "ok"}
        if kind == "getMessageAvailableReactions":
            rows = [
                {
                    "@type": "availableReaction",
                    "type": {"@type": "reactionTypeEmoji", "emoji": emoji},
                    "needs_premium": False,
                }
                for emoji in self.available
            ]
            return {"top_reactions": rows}
        if kind == "pinChatMessage":
            self.pinned[chat_id] = int(request["message_id"])
            return {"@type": "ok"}
        if kind == "unpinChatMessage":
            self.pinned.pop(chat_id, None)
            return {"@type": "ok"}
        if kind == "unpinAllChatMessages":
            self.pinned.pop(chat_id, None)
            return {"@type": "ok"}
        raise AssertionError(f"unexpected TDLib request {kind}")


@pytest.fixture()
def control_env(tmp_path: Path, monkeypatch):
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    import aya.telegram.recycle as recycle_mod
    import aya.telegram.relationships as relations_mod
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore
    from aya.telegram.recycle import RecycleBin, configure_default_recycle_bin
    from aya.telegram.relationships import (
        RelationshipStore,
        configure_default_relationship_store,
    )
    from aya.telegram.user_client import TelegramUserClient
    from aya.tools.runtime import configure_telegram_client, configure_telegram_outbox

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.upsert_chat(20, "Bohdan", "private", user_id=20, username="bohdan")
    store.record_message(10, "Andrew", "inbound", "привіт", message_id=1)
    store.record_message(10, "Aya", "outbound", "привітик", message_id=2)
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    relations = RelationshipStore(tmp_path / "relations.json")
    monkeypatch.setattr(relations_mod, "_DEFAULT_STORE", relations)
    configure_default_relationship_store(relations)

    recycle = RecycleBin(tmp_path / "recycle.json")
    monkeypatch.setattr(recycle_mod, "_DEFAULT_BIN", recycle)
    configure_default_recycle_bin(recycle)

    monkeypatch.setattr(
        "aya.telegram.audit.DEFAULT_AUDIT_PATH", tmp_path / "audit.jsonl"
    )

    td = FakeTd()
    td.add(100, chat_id=10, text="старий мем", outgoing=True)
    td.add(101, chat_id=10, text="чиєсь повідомлення", outgoing=False, can_all=False)

    class DummyTd:
        pass

    client = TelegramUserClient(12345, "hash", tmp_path / "tddb", td=DummyTd())
    client._client_id = 1
    client.call = td.request  # type: ignore[method-assign]
    configure_telegram_client(client)
    queued: list[dict] = []
    configure_telegram_outbox(queued.append)

    yield SimpleNamespace(
        td=td,
        store=store,
        control=control,
        relations=relations,
        recycle=recycle,
        queued=queued,
        audit_path=tmp_path / "audit.jsonl",
    )

    configure_telegram_outbox(None)
    configure_telegram_client(None)
    configure_default_relationship_store(None)
    configure_default_recycle_bin(None)


def run(tool, arguments: dict):
    return asyncio.run(tool.run(arguments))


def run_as(tool, arguments: dict, *, chat_id: int, is_owner: bool):
    from aya.tools.runtime import telegram_control_context

    with telegram_control_context(chat_id=chat_id, is_owner=is_owner):
        return asyncio.run(tool.run(arguments))


# ------------------------------------------------------------------- user client


def test_user_client_control_wrappers(tmp_path: Path) -> None:
    from aya.telegram.user_client import TelegramUserClient

    sent: list[dict] = []

    class DummyTd:
        pass

    client = TelegramUserClient(12345, "hash", tmp_path / "db", td=DummyTd())
    client._client_id = 1

    def fake_call(req, timeout=60.0):
        sent.append(req)
        return {"id": len(sent)}

    client.call = fake_call  # type: ignore[method-assign]

    assert client.delete_messages(10, [1, 2], revoke=True) is True
    assert sent[-1] == {
        "@type": "deleteMessages",
        "chat_id": 10,
        "message_ids": [1, 2],
        "revoke": True,
    }
    assert client.delete_messages(10, []) is False

    client.edit_message_text(10, 7, "новий текст")
    assert sent[-1]["@type"] == "editMessageText"
    assert sent[-1]["message_id"] == 7

    client.set_reaction(10, 8, "💜", big=True)
    assert sent[-1] == {
        "@type": "setMessageReaction",
        "chat_id": 10,
        "message_id": 8,
        "reaction_type": {"@type": "reactionTypeEmoji", "emoji": "💜"},
        "is_big": True,
    }
    client.set_reaction(10, 8, "")
    assert sent[-1]["reaction_type"] == {"@type": "reactionTypeEmpty"}

    client.pin_message(10, 9)
    assert sent[-1]["@type"] == "pinChatMessage"
    client.unpin_message(10, 9)
    assert sent[-1]["@type"] == "unpinChatMessage"
    client.unpin_all_messages(10)
    assert sent[-1] == {"@type": "unpinAllChatMessages", "chat_id": 10}

    history = client.get_chat_history(10, limit=500)
    assert sent[-1]["limit"] == 100
    assert history == []


def test_set_reaction_falls_back_to_legacy_api(tmp_path: Path) -> None:
    from aya.telegram.user_client import TelegramAuthError, TelegramUserClient

    sent: list[dict] = []

    class DummyTd:
        pass

    client = TelegramUserClient(1, "h", tmp_path / "db", td=DummyTd())
    client._client_id = 1

    def legacy_call(req, timeout=60.0):
        sent.append(req)
        if req["@type"] == "setMessageReaction":
            raise TelegramAuthError(
                'setMessageReaction failed: Failed to parse JSON object as TDLib '
                'request: Unknown class "setMessageReaction" (code 400)'
            )
        if (
            req["@type"] == "removeMessageReaction"
            and req["reaction_type"]["@type"] == "reactionTypeEmpty"
        ):
            raise TelegramAuthError(
                'removeMessageReaction failed: Failed to parse JSON object as '
                'TDLib request: Unknown class "reactionTypeEmpty" (code 400)'
            )
        return {"@type": "ok"}

    client.call = legacy_call  # type: ignore[method-assign]
    client.get_message = lambda *_a, **_k: {  # type: ignore[method-assign]
        "interaction_info": {
            "reactions": {
                "@type": "messageReactions",
                "reactions": [
                    {
                        "is_chosen": True,
                        "type": {"@type": "reactionTypeEmoji", "emoji": "💜"},
                    }
                ],
            }
        }
    }

    assert client.set_reaction(10, 8, "💜", big=True) is True
    assert sent[-1]["@type"] == "addMessageReaction"
    assert sent[-1]["reaction_type"] == {"@type": "reactionTypeEmoji", "emoji": "💜"}
    assert sent[-1]["is_big"] is True

    # Clearing needs the reaction Aya actually chose: this build has no
    # reactionTypeEmpty, so the chosen type is looked up first.
    assert client.set_reaction(10, 8, "") is True
    assert sent[-1]["@type"] == "removeMessageReaction"
    assert sent[-1]["reaction_type"] == {"@type": "reactionTypeEmoji", "emoji": "💜"}

    # Nothing chosen -> nothing to clear, reported without raising.
    client.get_message = lambda *_a, **_k: {"interaction_info": {}}  # type: ignore[method-assign]
    assert client.set_reaction(10, 8, "") is False

    # Any other failure must surface instead of being retried blindly.
    def failing(req, timeout=60.0):
        raise TelegramAuthError("setMessageReaction failed: Chat not Found (code 400)")

    client.call = failing  # type: ignore[method-assign]
    with pytest.raises(TelegramAuthError):
        client.set_reaction(10, 8, "💜")


def test_get_messages_drops_missing_and_rejects_empty(tmp_path: Path) -> None:
    from aya.telegram.user_client import TelegramUserClient

    calls: list[dict] = []

    class DummyTd:
        pass

    client = TelegramUserClient(1, "h", tmp_path / "db", td=DummyTd())
    client._client_id = 1
    client.call = lambda req, timeout=60.0: calls.append(req) or {
        "messages": [{"id": 1}]
    }  # type: ignore[method-assign]

    assert client.get_messages(10, [1, 2]) == [{"id": 1}]
    assert client.get_messages(10, []) == []


# ------------------------------------------------------------------ relationships


def test_relationship_profile_develops_from_interactions(control_env, monkeypatch) -> None:
    monkeypatch.setattr(
        "aya.core.state.StateManager",
        SimpleNamespace(get=lambda: SimpleNamespace(emotional_state={"happiness": 0.8}), update=lambda **_: None),
    )
    store = control_env.relations
    profile = store.ensure(20, name="Bohdan", username="bohdan")
    assert not store.has_signal(profile)
    assert store.render_brief(profile)  # still renderable, but prompt skips it

    profile = store.observe(20, "дякую, це було круто ❤️")
    assert profile["positive_count"] >= 1
    assert store.has_signal(profile)
    assert profile["familiarity"] > 0

    store.remember(20, "Bohdan likes vinyl records")
    profile = store.get(20)
    assert "vinyl" in " ".join(profile["memories"])

    updated = store.update(20, {"relationship_type": "friend", "trust": 0.9})
    # Drift is gradual, never teleporting.
    assert updated["trust"] < 0.9
    assert updated["relationship_type"] == "friend"

    brief = store.render_brief(updated)
    assert "<relationship" in brief and "</relationship>" in brief


def test_relationship_duplicate_memory_is_ignored(control_env) -> None:
    store = control_env.relations
    store.ensure(20)
    store.remember(20, "same line")
    store.remember(20, "same line")
    assert len(store.get(20)["memories"]) == 1


# --------------------------------------------------------------------- recycle


def test_recycle_bin_stores_and_pops_deleted(control_env) -> None:
    recycle = control_env.recycle
    messages = [
        {"id": 1, "is_outgoing": True, "sender_id": {"user_id": 10}, "content": {"text": {"text": "a"}}},
        {"id": 2, "is_outgoing": False, "sender_id": {"user_id": 20}, "content": {"text": {"text": "b"}}},
    ]
    assert recycle.add(10, messages) == 2
    assert len(recycle.list(chat_id=10)) == 2
    taken = recycle.pop(10, [1])
    assert [item["message_id"] for item in taken] == [1]
    assert [item["message_id"] for item in recycle.list(chat_id=10)] == [2]


def test_recycle_bin_expires_entries(tmp_path: Path) -> None:
    from aya.telegram.recycle import RecycleBin

    recycle = RecycleBin(tmp_path / "r.json", ttl_seconds=0.0)
    recycle.add(10, [{"id": 1, "is_outgoing": True, "content": {"text": {"text": "x"}}}])
    assert recycle.list() == []


# ----------------------------------------------------------------------- audit


def test_audit_log_records_and_filters(tmp_path: Path, monkeypatch) -> None:
    import aya.telegram.audit as audit

    monkeypatch.setattr(audit, "DEFAULT_AUDIT_PATH", tmp_path / "a.jsonl")
    audit.log_action("telegram_control:delete", actor="10", chat_id=10, detail={"deleted": [1]})
    audit.log_action("telegram_control:react", actor="20", chat_id=20, detail={})

    assert [row["action"] for row in audit.recent()] == [
        "telegram_control:delete",
        "telegram_control:react",
    ]
    assert audit.stats()["total"] == 2
    assert len(audit.recent(action="telegram_control:delete")) == 1


# ---------------------------------------------------------------------- control


def test_control_search_read_and_history(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    search = run(tool, {"action": "search", "query": "приві"})
    assert search.success, search.error
    payload = json.loads(search.output)
    assert payload["count"] >= 1

    read = run(tool, {"action": "read", "message_ids": [100, 101]})
    payload = json.loads(read.output)
    assert [row["id"] for row in payload["messages"]] == [100, 101]
    assert payload["messages"][1]["can_delete_for_all"] is False

    history = run(tool, {"action": "history", "limit": 5})
    assert json.loads(history.output)["chat_id"] == 10


def test_control_search_around_id_window(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    control_env.store.record_message(10, "Andrew", "inbound", "a", message_id=3)
    control_env.store.record_message(10, "Aya", "outbound", "b", message_id=4)
    control_env.store.record_message(10, "Andrew", "inbound", "c", message_id=5)
    payload = json.loads(
        run(TelegramControl(), {"action": "search", "around_id": 4, "context": 1}).output
    )
    assert [row["id"] for row in payload["messages"]] == [3, 4, 5]


def test_control_delete_own_message_and_restore(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    result = run(tool, {"action": "delete", "message_id": 100})
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["deleted"] == [100]
    assert payload["recycled"] == 1
    assert 100 not in control_env.td.chats[10]

    restored = run(tool, {"action": "restore"})
    assert json.loads(restored.output)["rescued"] == 1
    assert any(item["text"] == "старий мем" for item in control_env.queued)


def test_control_delete_foreign_message_needs_capability(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    # Non-owner actor (chat 20) cannot delete other people's messages.
    result = run_as(
        TelegramControl(),
        {"action": "delete", "message_id": 101},
        chat_id=20,
        is_owner=False,
    )
    assert result.success
    payload = json.loads(result.output)
    assert payload["deleted"] == []
    assert payload["skipped"][0]["reason"]

    # Even with capability flags, a non-owner actor stays blocked.
    control_env.td.chats[10][101]["can_be_deleted_for_all_users"] = True
    result = run_as(
        TelegramControl(),
        {"action": "delete", "message_id": 101},
        chat_id=20,
        is_owner=False,
    )
    assert json.loads(result.output)["deleted"] == []

    # The owner (chat 10) may delete what Telegram allows.
    result = run_as(
        TelegramControl(),
        {"action": "delete", "target": "owner", "message_id": 101},
        chat_id=10,
        is_owner=True,
    )
    assert result.success
    assert json.loads(result.output)["deleted"] == [101]


def test_control_clean_removes_only_allowed_messages(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    control_env.td.add(102, chat_id=10, text="мемасик", outgoing=True)
    control_env.td.add(103, chat_id=10, text="ще одне", outgoing=True)
    result = run(TelegramControl(), {"action": "clean", "limit": 10, "mode": "mine"})
    assert result.success, result.error
    payload = json.loads(result.output)
    assert set(payload["deleted"]) == {100, 102, 103}
    assert payload["recycled"] == 3


def test_control_edit_pin_react(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    edited = run(tool, {"action": "edit", "message_id": 100, "text": "новий"})
    assert edited.success, edited.error
    assert json.loads(edited.output)["edited"] == 100
    assert control_env.td.edited[-1]["text"] == "новий"

    # "edit my previous own message" without needing an exact id
    control_env.td.add(101, text="старе", outgoing=True)
    last = run(tool, {"action": "edit", "last_own": 1, "text": "свіже"})
    assert last.success, last.error
    assert json.loads(last.output)["edited"] == 101

    pinned = run(tool, {"action": "pin", "message_id": 100})
    assert json.loads(pinned.output)["pinned"] == 100
    assert control_env.td.pinned[10] == 100
    assert json.loads(run(tool, {"action": "unpin", "message_id": 100}).output)

    reacted = run(tool, {"action": "react", "message_id": 100, "reaction": "💀"})
    assert json.loads(reacted.output)["reaction"] == "💀"
    assert control_env.td.reactions[-1]["reaction_type"]["emoji"] == "💀"


def test_control_react_accepts_last_own(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    control_env.td.add(201, text="перше", outgoing=True)
    control_env.td.add(202, text="друге", outgoing=True)

    reacted = run(
        tool, {"action": "react", "last_own": 1, "reaction": "\U0001F525"}
    )
    assert reacted.success, reacted.error
    assert json.loads(reacted.output)["reacted"] == 202
    assert control_env.td.reactions[-1]["message_id"] == 202

    older = run(tool, {"action": "react", "last_own": 2, "reaction": "\U0001F44D"})
    assert older.success, older.error
    assert json.loads(older.output)["reacted"] == 201

    missing = run(tool, {"action": "react", "last_own": 5, "reaction": "\U0001F525"})
    assert not missing.success
    assert "message_id" in missing.error


def test_control_react_reports_available_when_unavailable(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    control_env.td.add(100, text="привіт")
    control_env.td.unavailable = ["💀"]
    control_env.td.legacy_reactions = True

    refused = run(tool, {"action": "react", "message_id": 100, "reaction": "💀"})
    assert not refused.success
    assert "isn't available" in refused.error
    assert "\U0001F44D" in refused.error  # Aya can immediately pick one of these

    allowed = run(tool, {"action": "react", "message_id": 100, "reaction": "\U0001F525"})
    assert allowed.success, allowed.error
    assert json.loads(allowed.output)["reacted"] == 100


def test_control_react_on_legacy_tdlib_build(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    control_env.td.add(100, text="привіт")
    control_env.td.legacy_reactions = True

    set_result = run(tool, {"action": "react", "message_id": 100, "reaction": "\U0001F525"})
    assert set_result.success, set_result.error
    assert json.loads(set_result.output)["reacted"] == 100
    assert control_env.td.reactions[-1]["@type"] == "addMessageReaction"

    # Nothing is chosen on this message, so clearing must not claim success.
    cleared = run(tool, {"action": "react", "message_id": 100, "reaction": ""})
    assert cleared.success
    payload = json.loads(cleared.output)
    assert payload["reacted"] is None
    assert payload["note"]


def test_control_edit_refuses_foreign_message(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    result = run(TelegramControl(), {"action": "edit", "message_id": 101, "text": "хак"})
    assert not result.success
    assert "own messages" in result.error


def test_control_forward_and_resend(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    forwarded = run(
        tool,
        {"action": "forward", "from_chat_id": 10, "message_ids": [100], "forward_target": "bohdan"},
    )
    assert forwarded.success, forwarded.error
    payload = json.loads(forwarded.output)
    assert payload["to_chat_id"] == 20
    assert control_env.td.forwarded[-1]["chat_id"] == 20

    resent = run(
        tool,
        {"action": "resend", "from_chat_id": 10, "message_id": 100, "target": "bohdan"},
    )
    assert resent.success, resent.error
    assert json.loads(resent.output)["to_chat_id"] == 20
    assert control_env.queued[-1]["text"] == "старий мем"


def test_control_resend_rejects_media(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    control_env.td.chats[10][100]["content"] = {"@type": "messagePhoto", "caption": {"text": ""}}
    result = run(
        TelegramControl(),
        {"action": "resend", "from_chat_id": 10, "message_id": 100, "target": "bohdan"},
    )
    assert not result.success
    assert "forward" in result.error


def test_control_user_card_updates_profile(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    tool = TelegramControl()
    result = run(
        tool,
        {
            "action": "user_card",
            "target": "bohdan",
            "relationship_type": "friend",
            "memory": "Bohdan is learning Rust",
            "preferences": ["dark chocolate"],
            "boundaries": ["no spoilers"],
        },
    )
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["profile"]["relationship_type"] == "friend"
    assert payload["profile"]["memories"] == ["Bohdan is learning Rust"]
    assert "relationship" in payload["prompt"]


def test_control_owner_only_actions_block_non_owner(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    # Chat 20 is the acting chat; pin/edit/clean are owner-only.
    result = run_as(
        TelegramControl(),
        {"action": "pin", "target": 20, "message_id": 1},
        chat_id=20,
        is_owner=False,
    )
    assert not result.success
    assert "owner-only" in result.error

    result = run_as(
        TelegramControl(),
        {"action": "clean", "target": 20},
        chat_id=20,
        is_owner=False,
    )
    assert not result.success


def test_control_reads_other_chat_only_as_owner(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    result = run(
        TelegramControl(), {"action": "history", "target": "bohdan", "limit": 5}
    )
    assert result.success
    assert json.loads(result.output)["name"] == "Bohdan"


def test_control_unknown_action_fails_cleanly(control_env) -> None:
    from aya.tools.runtime import TelegramControl

    result = run(TelegramControl(), {"action": "explode"})
    assert not result.success
    assert "unknown action" in result.error
    # Refusals are audited too, otherwise they vanish without a trace.
    entries = [
        json.loads(line)
        for line in control_env.audit_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [row["action"] for row in entries][-1] == "telegram_control:explode"
    assert entries[-1]["detail"]["error"]


def test_relationship_context_injected_into_prompt(control_env, monkeypatch) -> None:
    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.relationships import configure_default_relationship_store

    control_env.relations.observe(20, "привіт")
    control_env.relations.remember(20, "Bohdan collects vinyl")
    configure_default_relationship_store(control_env.relations)
    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="base",
            telegram_chat_store=control_env.store,
            telegram_control=SimpleNamespace(is_owner=lambda uid: uid == 10),
            diary_engine=None,
            tool_documentation="",
            tool_registry=None,
        )
    )
    prompt = asyncio.run(
        _build_system_prompt_for_request(app, "hi", "telegram:20", "telegram")
    )
    assert "<relationship_context>" in prompt
    assert "vinyl" in prompt
    # A brand-new chat has no signal, so nothing is injected.
    fresh = asyncio.run(
        _build_system_prompt_for_request(app, "hi", "telegram:99", "telegram")
    )
    assert "<relationship_context>\n<relationship" not in fresh
    configure_default_relationship_store(None)


# -------------------------------------------------------------------- chat store


def test_chat_store_keeps_reply_and_forward_metadata(tmp_path: Path) -> None:
    from aya.telegram.chat_store import TelegramChatStore

    store = TelegramChatStore(tmp_path / "chats.json")
    message = {
        "id": 7,
        "content": {"@type": "messageText", "text": {"text": "переслав"}},
        "reply_to": {"message_id": 6},
        "forward_info": {
            "@type": "messageForwardInfo",
            "origin": {
                "@type": "messageOriginChat",
                "chat_id": 30,
                "sender_name": "Katya",
            },
        },
    }
    store.record_message(
        10,
        "Aya",
        "outbound",
        "переслав",
        message_id=7,
        reply_to_id=int(message["reply_to"]["message_id"]),
        is_forwarded=True,
        forward_from_chat_id=30,
        forward_sender="Katya",
    )
    row = store.get(10)["messages"][-1]
    assert row["reply_to_id"] == 6
    assert row["is_forwarded"] is True
    assert row["forward_from_chat_id"] == 30
    assert row["forward_sender"] == "Katya"
