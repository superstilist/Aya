"""Aya's own Telegram call control: dial anyone, hang up, report status."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest


@pytest.fixture()
def call_env(tmp_path: Path, monkeypatch):
    import aya.telegram.call_bridge as bridge_mod
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    import aya.tools.runtime as runtime_mod
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    control.set_allow_all(True)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10, username="andrew")
    store.upsert_chat(20, "Friend", "private", user_id=20, username="friend")
    store.record_message(10, "Andrew", "inbound", "привіт, є хвилинка?", message_id=1)
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)

    history = CallHistoryStore(tmp_path / "calls.json")
    monkeypatch.setattr(
        "aya.telegram.call_history._DEFAULT_STORE", history
    )
    monkeypatch.setattr(bridge_mod, "_DEFAULT_BRIDGE", None)
    monkeypatch.setattr(
        "aya.telegram.call_bridge._contact_name",
        lambda user_id: {10: "Andrew", 20: "Friend"}.get(int(user_id), ""),
    )
    monkeypatch.setattr(
        "aya.telegram.call_bridge._diary_engine_if_ready", lambda: None
    )

    class FakeTd:
        def __init__(self) -> None:
            self.created: list[tuple[int, bool]] = []
            self.discarded: list[int] = []

        def create_call(self, user_id: int, *, is_video: bool = False) -> dict:
            self.created.append((user_id, is_video))
            return {"id": 900 + len(self.created), "user_id": user_id}

        def discard_call(self, call_id: int, **kwargs) -> dict:
            self.discarded.append(call_id)
            return {}

    client = FakeTd()
    runtime_mod.configure_telegram_client(client)
    bridge = TelegramCallBridge(client, history=history)
    bridge_mod.set_default_bridge(bridge)
    try:
        yield client, bridge, history
    finally:
        runtime_mod.configure_telegram_client(None)
        bridge_mod.set_default_bridge(None)


def test_aya_can_call_any_contact_by_username(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    client, bridge, history = call_env
    result = asyncio.run(TelegramCall().run({"op": "start", "target": "@friend"}))
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["status"] == "calling"
    assert payload["target"] == 20
    assert client.created == [(20, False)]
    assert history.get(payload["call_id"])["direction"] == "out"


def test_aya_can_call_by_name_and_owner_alias(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    client, _bridge, _history = call_env
    by_name = asyncio.run(TelegramCall().run({"op": "start", "target": "Friend"}))
    assert by_name.success, by_name.error
    owner = asyncio.run(TelegramCall().run({"op": "start", "target": "owner"}))
    assert owner.success, owner.error
    assert [user_id for user_id, _ in client.created] == [20, 10]


def test_aya_can_hang_up_without_a_call_id(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    client, bridge, _history = call_env
    started = asyncio.run(TelegramCall().run({"op": "start", "target": "@friend"}))
    call_id = json.loads(started.output)["call_id"]
    # The bridge only knows about live media sessions, so register one.
    bridge._calls[call_id] = {
        "call_id": call_id,
        "user_id": 20,
        "live_ready": True,
        "transcript": [],
    }
    bridge._user_to_call[20] = call_id

    result = asyncio.run(
        TelegramCall().run({"op": "discard", "target": "@friend", "reason": "bye"})
    )
    assert result.success, result.error
    assert json.loads(result.output)["ended"] is True
    assert client.discarded == [call_id]
    assert bridge.active_calls() == []


def test_aya_hangup_uses_the_single_active_call(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    client, bridge, _history = call_env
    bridge._calls[321] = {
        "call_id": 321,
        "user_id": 20,
        "live_ready": True,
        "transcript": [],
    }
    bridge._user_to_call[20] = 321

    result = asyncio.run(TelegramCall().run({"op": "hangup"}))
    assert result.success, result.error
    assert client.discarded == [321]


def test_call_status_reports_active_calls(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    _client, bridge, _history = call_env
    bridge._calls[44] = {
        "call_id": 44,
        "user_id": 20,
        "live_ready": False,
        "transcript": [],
    }
    result = asyncio.run(TelegramCall().run({"op": "status"}))
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["active"][0]["call_id"] == 44
    assert payload["active"][0]["name"] == "Friend"


def test_hangup_without_any_call_reports_clearly(call_env) -> None:
    from aya.tools.runtime import TelegramCall

    result = asyncio.run(TelegramCall().run({"op": "discard"}))
    assert result.success is False
    assert "no active call" in result.error


def test_call_context_includes_past_calls_and_other_chats(call_env) -> None:
    from aya.telegram.call_bridge import _build_call_context

    _client, _bridge, history = call_env
    history.start(1, 20, name="Friend", started_at=1000.0)
    history.append_turn(1, "user", "як справи?", at=1002.0)
    history.append_turn(1, "aya", "добре, дякую", at=1003.0)
    history.finish(1, reason="ended", ended_at=1120.0)

    instruction, turns = _build_call_context(20, "Be Aya")
    assert "Be Aya" in instruction
    assert "<past_calls>" in instruction
    assert "добре, дякую" in instruction
    assert "LIVE VOICE CALL RULES" in instruction
    # Aya also sees the newest line from her other chats while on the phone.
    assert "<other_chats>" in instruction
    assert "є хвилинка" in instruction
    assert turns == []
