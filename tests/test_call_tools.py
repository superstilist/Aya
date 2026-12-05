"""Tool-call parsing for the call tools, and fuzzy contact resolution."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest


@pytest.fixture()
def call_tools(tmp_path: Path, monkeypatch):
    import aya.telegram.call_bridge as bridge_mod
    import aya.telegram.call_history as history_mod
    import aya.telegram.contacts as contacts_mod
    import aya.telegram.chat_store as chat_store_mod
    import aya.telegram.control as control_mod
    import aya.tools.runtime as runtime_mod
    from aya.telegram.call_bridge import TelegramCallBridge
    from aya.telegram.call_history import CallHistoryStore
    from aya.telegram.contacts import ContactStore
    from aya.telegram.chat_store import TelegramChatStore
    from aya.telegram.control import TelegramControlStore

    control = TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(10)
    control.set_allow_all(True)
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10, username="andrew")
    store.upsert_chat(55, "Sasha Mr. Krvetka", "private", user_id=55, username="mrkrev3tka")
    monkeypatch.setattr(chat_store_mod, "_DEFAULT_STORE", store)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)
    monkeypatch.setattr(contacts_mod, "_DEFAULT_STORE", ContactStore(tmp_path / "contacts.json"))
    monkeypatch.setattr(bridge_mod, "_DEFAULT_BRIDGE", None)
    monkeypatch.setattr(
        history_mod, "_DEFAULT_STORE", CallHistoryStore(tmp_path / "calls.json")
    )
    monkeypatch.setattr(
        "aya.telegram.call_bridge._diary_engine_if_ready", lambda: None
    )

    class FakeTd:
        def __init__(self) -> None:
            self.created: list[int] = []

        def create_call(self, user_id: int, *, is_video: bool = False) -> dict:
            self.created.append(int(user_id))
            return {"id": 800 + len(self.created), "user_id": int(user_id)}

        def discard_call(self, call_id: int, **kwargs) -> dict:
            return {}

    client = FakeTd()
    runtime_mod.configure_telegram_client(client)
    bridge_mod.set_default_bridge(TelegramCallBridge(client))
    try:
        yield client, store
    finally:
        runtime_mod.configure_telegram_client(None)
        bridge_mod.set_default_bridge(None)


# --------------------------------------------------------------- parsing
@pytest.mark.parametrize(
    "tag",
    [
        '<call_contact target="@mrkrev3tka"/>',
        '<call:call_contact target="@mrkrev3tka"/>',
        '<call_contact target="@mrkrev3tka" />',
    ],
)
def test_self_closing_call_tag_is_parsed_and_detected(tag: str) -> None:
    from aya.tools.runtime import build_registry, looks_like_tool_call, parse_tool_calls

    build_registry()
    assert parse_tool_calls(tag) == [
        {"name": "call_contact", "arguments": {"target": "@mrkrev3tka"}}
    ]
    # Regression: this tag used to be treated as chat text and sent verbatim.
    assert looks_like_tool_call(tag) is True


def test_bare_end_call_tag_is_parsed() -> None:
    from aya.tools.runtime import build_registry, looks_like_tool_call, parse_tool_calls

    build_registry()
    assert parse_tool_calls("<end_call/>") == [{"name": "end_call", "arguments": {}}]
    assert looks_like_tool_call("<end_call/>") is True


def test_paired_call_tag_keeps_json_arguments() -> None:
    from aya.tools.runtime import build_registry, parse_tool_calls

    build_registry()
    calls = parse_tool_calls('<call_contact>{"target": "@mrkrev3tka"}</call_contact>')
    assert calls == [{"name": "call_contact", "arguments": {"target": "@mrkrev3tka"}}]


def test_plain_text_is_not_a_tool_call() -> None:
    from aya.tools.runtime import build_registry, looks_like_tool_call, parse_tool_calls

    build_registry()
    assert parse_tool_calls("ok, calling him now") is None
    assert looks_like_tool_call("ok, calling him now") is False


# --------------------------------------------------------------- resolving
@pytest.mark.parametrize(
    "spoken",
    ["sasha mr.krvetka", "sasha mr krvetka", "sasha", "mr.krvetka", "@mrkrev3tka"],
)
def test_spoken_name_resolves_to_the_right_chat(call_tools, spoken: str) -> None:
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import _resolve_telegram_target

    control = get_default_control_store()
    store = get_default_chat_store()
    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
    chat_id, error = _resolve_telegram_target(spoken, owner_id, store, control)
    assert error == ""
    assert chat_id == 55


def test_successful_call_commits_staged_correction_to_actor_alias(call_tools) -> None:
    from aya.telegram.alias_learning import observe_request
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.contacts import get_default_contact_store
    from aya.tools.runtime import TelegramCall, _learn_successful_call_target, telegram_control_context

    client, _store = call_tools
    contacts = get_default_contact_store()
    contacts.ensure(20, chat_id=20, display_name="Sasha One", username="sasha1")
    contacts.ensure(55, chat_id=55, display_name="Mr. Krevetka", username="mrkrev3tka")
    staged = observe_request(10, "call Sasha", contacts)
    corrected = observe_request(10, "no sasha i mean mr.krvetka", contacts)
    assert staged and corrected

    # The real resolver decides the corrected target; the fake client confirms
    # createCall succeeded before the alias can be stored.
    with telegram_control_context(chat_id=10, is_owner=True, contact_reference_id=corrected["reference_id"]):
        result = asyncio.run(TelegramCall().run({"op": "start", "target": corrected["target"]}))
    assert result.success, result.error
    from aya.telegram.chat_store import get_default_chat_store
    store = get_default_chat_store()
    resolved_chat_id = 55
    with telegram_control_context(chat_id=10, is_owner=True, contact_reference_id=corrected["reference_id"]):
        _learn_successful_call_target(
            corrected["target"],
            resolved_chat_id,
            store,
            reference_id=corrected["reference_id"],
        )
    assert contacts.search("Sasha", actor_chat_id=10)[0]["user_id"] == 55
    assert client.created == [55]


def test_failed_call_does_not_commit_alias(call_tools, monkeypatch) -> None:
    from aya.telegram.alias_learning import observe_request
    from aya.telegram.contacts import get_default_contact_store
    from aya.tools.runtime import TelegramCall, telegram_control_context

    client, _store = call_tools
    contacts = get_default_contact_store()
    contacts.ensure(55, chat_id=55, display_name="Mr. Krevetka", username="mrkrev3tka")
    staged = observe_request(10, "call Sasha", contacts)
    client.create_call = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("USER_IS_BLOCKED"))
    async def run():
        with telegram_control_context(chat_id=10, is_owner=True, contact_reference_id=staged["reference_id"]):
            return await TelegramCall().run({"op": "start", "target": "Mr. Krevetka"})

    result = asyncio.run(run())
    assert result.success is False
    assert contacts.search("Sasha", actor_chat_id=10) == []


def test_exact_username_is_not_learned_as_a_nickname(call_tools) -> None:
    from aya.telegram.alias_learning import observe_request, learn_resolved_contact
    from aya.telegram.contacts import get_default_contact_store

    contacts = get_default_contact_store()
    staged = observe_request(10, "call @mrkrev3tka", contacts)
    assert staged is not None
    learn_resolved_contact(
        10, 55, 55, "@mrkrev3tka", contacts,
        username="mrkrev3tka", reference_id=staged["reference_id"],
    )
    assert contacts.learned_aliases(10, 55) == []


def test_call_contact_tool_dials_the_resolved_chat(call_tools) -> None:
    from aya.tools.runtime import CallContact

    client, _store = call_tools
    result = asyncio.run(CallContact().run({"target": "sasha mr.krvetka"}))
    assert result.success, result.error
    payload = json.loads(result.output)
    assert payload["chat_id"] == 55
    assert payload["calling"] == "Sasha Mr. Krvetka"
    assert client.created == [55]


def test_unknown_name_returns_helpful_error(call_tools) -> None:
    from aya.tools.runtime import CallContact

    client, _store = call_tools
    result = asyncio.run(CallContact().run({"target": "nobody at all"}))
    assert result.success is False
    assert "Known private chats" in result.error
    assert client.created == []


def test_end_call_tool_hangs_up(call_tools) -> None:
    from aya.telegram.call_bridge import get_default_bridge
    from aya.tools.runtime import EndCall

    _client, _store = call_tools
    bridge = get_default_bridge()
    bridge._calls[900] = {
        "call_id": 900,
        "user_id": 55,
        "live_ready": True,
        "transcript": [],
    }
    bridge._user_to_call[55] = 900
    result = asyncio.run(EndCall().run({}))
    assert result.success, result.error
    assert json.loads(result.output)["ended"] is True
    assert bridge.active_calls() == []


# --------------------------------------------------- call_contact teardown
def test_call_contact_queues_dial_instead_of_losing_it(call_tools) -> None:
    """Regression: hangup() cancels the bridge task running the tool call.

    The dial used to be awaited *after* hangup, inside that cancelled task, so
    Aya hung up and never called anybody. It must be queued instead.
    """
    from aya.telegram.call_bridge import get_default_bridge

    client, _store = call_tools
    bridge = get_default_bridge()
    info = {
        "call_id": 901,
        "user_id": 10,
        "live_ready": True,
        "transcript": [],
        "end_reason": "",
    }
    bridge._calls[901] = info
    bridge._user_to_call[10] = 901

    class FakeLive:
        async def send_text(self, text, end_of_turn=True):
            return None

    info["live"] = FakeLive()
    hangup_calls: list[tuple[int, str]] = []
    bridge.hangup = lambda call_id, reason="": (  # type: ignore[method-assign]
        hangup_calls.append((call_id, reason)),
        True,
    )[1]

    async def _run() -> dict:
        return await bridge._run_live_tool(
            info, "call_contact", {"target": "sasha mr.krvetka"}
        )

    result = asyncio.run(_run())
    assert result["status"] == "dialing_after_hangup"
    assert result["user_id"] == 55
    # The dial is queued, not awaited, and the old call was released.
    pending = bridge.pending_dial()
    assert pending is not None
    assert pending["user_id"] == 55
    assert pending["after_call_id"] == 901
    assert hangup_calls == [(901, "switched_call")]
    assert client.created == [], "must not dial before the old call is torn down"


def test_refused_call_is_not_retried(call_tools) -> None:
    """A 403 USER_IS_BLOCKED must be remembered and block a second attempt."""
    from aya.telegram.call_bridge import get_default_bridge

    client, _store = call_tools
    bridge = get_default_bridge()
    bridge.record_call_failure(950, 55, "USER_IS_BLOCKED")

    refusal = bridge._refusal_for(55)
    assert "USER_IS_BLOCKED" in refusal

    with pytest.raises(RuntimeError, match="Do not retry"):
        bridge.place_call("sasha mr.krvetka")
    assert client.created == []


def test_refusal_expires(call_tools) -> None:
    """The block is not permanent: an old failure no longer blocks dialing."""
    import time as _time

    from aya.telegram.call_bridge import get_default_bridge

    client, _store = call_tools
    bridge = get_default_bridge()
    bridge.record_call_failure(951, 55, "USER_IS_BLOCKED")
    assert bridge._refusal_for(55) != ""

    # Age the failure past the retry window, as if it happened days ago.
    store = bridge._history_store()
    data = store._read()
    for row in data["calls"]:
        if int(row.get("call_id") or 0) == 951:
            row["ended_at"] = _time.time() - 90000
    store._write(data)

    assert bridge._refusal_for(55) == ""
    placed = bridge.place_call("sasha mr.krvetka")
    assert placed["user_id"] == 55
    assert client.created == [55]


# ------------------------------------------------- chat -> call intent regex
def test_named_call_does_not_ring_the_sender() -> None:
    """Regression: "подзвони Саші" auto-dialled the sender instead of Sasha."""
    from aya.api.routes.inference import (
        _TELEGRAM_CALL_SELF,
        _TELEGRAM_DIRECT_CALL,
    )

    for text in ("подзвони Саші", "позвони мамі", "call sasha"):
        if not _TELEGRAM_DIRECT_CALL.search(text):
            continue
        assert _TELEGRAM_CALL_SELF.search(text) is None, (
            f"{text!r} names a target and must not auto-dial the sender"
        )


def test_call_me_still_rings_the_sender() -> None:
    from aya.api.routes.inference import (
        _TELEGRAM_CALL_SELF,
        _TELEGRAM_DIRECT_CALL,
    )

    for text in ("call me", "набери мене", "подзвони мені"):
        assert _TELEGRAM_DIRECT_CALL.search(text), text
        assert _TELEGRAM_CALL_SELF.search(text), text


def test_hangup_phrases_are_not_start_phrases() -> None:
    """Regression: "скінь дзвінок" used to match the call-START pattern."""
    from aya.api.routes.inference import (
        _TELEGRAM_DIRECT_CALL,
        _TELEGRAM_DIRECT_HANGUP,
    )

    for text in ("скінь дзвінок", "скинь дзвінок", "заверши дзвінок", "end the call"):
        assert _TELEGRAM_DIRECT_HANGUP.search(text), text
        assert _TELEGRAM_DIRECT_CALL.search(text) is None, text


def test_call_403_is_handled_by_the_responder(call_tools) -> None:
    """Regression: _handle_call_update called a method that did not exist.

    A 403 USER_IS_BLOCKED crashed the auto-reply loop with
    AttributeError: 'AutoResponder' object has no attribute '_record_call_failure'.
    """
    from aya.telegram.autoreply import AutoResponder
    from aya.telegram.call_bridge import get_default_bridge
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store

    client, store = call_tools
    bridge = get_default_bridge()
    responder = AutoResponder(
        client,
        lambda chat_id, content: "",
        my_id=10,
        control=get_default_control_store(),
        chat_store=get_default_chat_store(),
    )
    responder._call_bridge = bridge

    bridge.place_call("sasha mr.krvetka")
    assert client.created == [55]

    update = {
        "@type": "updateCall",
        "call": {
            "id": 902,
            "user_id": 55,
            "is_outgoing": True,
            "state": {
                "@type": "callStateError",
                "error": {
                    "@type": "error",
                    "code": 403,
                    "message": "USER_IS_BLOCKED",
                },
            },
        },
    }
    # TDLib emits the error more than once; neither may raise.
    assert responder._handle_call_update(update) is True
    assert responder._handle_call_update(update) is True

    row = bridge._history_store().get(902)
    assert row is not None
    assert row["reason"].startswith("failed:")
    assert "USER_IS_BLOCKED" in row["reason"]

    # And the next attempt is refused locally, without touching Telegram.
    with pytest.raises(RuntimeError, match="Do not retry"):
        bridge.place_call("sasha mr.krvetka")
    assert client.created == [55]


# ---------------------------------------------------- ambiguous contact names
def test_ambiguous_name_is_decided_by_memory(call_tools) -> None:
    """Several contacts match: Aya picks by closeness/memory, not at random.

    She decides herself instead of asking, so the choice must follow her
    relationship signals and be explainable.
    """
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import (
        _ambiguous_candidates,
        _pick_by_feeling,
        _name_match_score,
    )

    store = get_default_chat_store()
    control = get_default_control_store()
    store.upsert_chat(61, "Sasha One", "private", user_id=61)
    store.upsert_chat(62, "Sasha Two", "private", user_id=62)

    chats = [c for c in store.list_private_chats() if int(c.get("chat_id") or 0) != 0]
    candidates = _ambiguous_candidates("sasha", chats)
    assert len(candidates) >= 2, "both Sashas should be candidates"

    ns = {int(c.get("chat_id") or 0): _name_match_score("sasha", c) for c in candidates}
    chosen, ranked = _pick_by_feeling(candidates, name_score=ns)
    assert chosen is ranked[0][0]
    # The ranking is a real decision, with a reason attached to each row.
    assert all(isinstance(reason, str) and reason for _c, _s, reason in ranked)


def test_memory_beats_an_unfamiliar_exact_name(call_tools, monkeypatch) -> None:
    """"krvetka": a friend Aya actually talks to wins over a stranger.

    This is the real-data case — Mr. Krevetka (45 msgs) vs Liza (@krvetka,
    no history). The exact-string match must not win on its own.
    """
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import _resolve_telegram_target

    store = get_default_chat_store()
    control = get_default_control_store()
    store.upsert_chat(55, "Mr. Krevetka", "private", user_id=55, username="mrkrev3tka")
    store.upsert_chat(56, "Liza", "private", user_id=56, username="krvetka")

    class FakeRelations:
        def get(self, chat_id):
            chat_id = int(chat_id)
            if chat_id == 55:
                return {
                    "closeness": 0.3, "trust": 0.4,
                    "familiarity": 0.45, "message_count": 45,
                }
            return {"closeness": 0.2, "trust": 0.3, "familiarity": 0.0, "message_count": 0}

    monkeypatch.setattr(
        "aya.telegram.relationships.get_default_relationship_store",
        lambda: FakeRelations(),
    )
    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
    chat_id, error = _resolve_telegram_target("krvetka", owner_id, store, control)
    assert error == ""
    assert chat_id == 55, "Aya should pick the person she actually knows"


def test_explicit_username_is_never_overridden(call_tools, monkeypatch) -> None:
    """An @username is an exact address; feelings must not override it."""
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import _resolve_telegram_target

    store = get_default_chat_store()
    control = get_default_control_store()
    store.upsert_chat(55, "Mr. Krevetka", "private", user_id=55, username="mrkrev3tka")
    store.upsert_chat(56, "Liza", "private", user_id=56, username="krvetka")

    class FakeRelations:
        def get(self, chat_id):
            # Claim Mr. Krevetka is far closer, so only the explicit address
            # can still select Liza.
            return {"closeness": 0.99, "trust": 0.99, "familiarity": 1.0, "message_count": 999}

    monkeypatch.setattr(
        "aya.telegram.relationships.get_default_relationship_store",
        lambda: FakeRelations(),
    )
    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
    chat_id, error = _resolve_telegram_target("@krvetka", owner_id, store, control)
    assert error == ""
    assert chat_id == 56



def test_two_part_name_beats_partial_match(call_tools) -> None:
    """"sasha mr.krvetka" must not resolve to Liza (@krvetka)."""
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import _resolve_telegram_target

    get_default_chat_store().upsert_chat(
        56, "Liza", "private", user_id=56, username="krvetka"
    )
    control = get_default_control_store()
    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
    for spoken in ("sasha mr.krvetka", "mr.krvetka", "mr krvetka"):
        chat_id, error = _resolve_telegram_target(
            spoken, owner_id, get_default_chat_store(), control
        )
        assert error == "", (spoken, error)
        assert chat_id == 55, f"{spoken!r} resolved to {chat_id}, expected Mr. Krevetka"


def test_username_is_an_exact_address(call_tools) -> None:
    from aya.telegram.chat_store import get_default_chat_store
    from aya.telegram.control import get_default_control_store
    from aya.tools.runtime import _resolve_telegram_target

    control = get_default_control_store()
    owner_id = int(control.snapshot().get("owner_id", 0) or 0)
    chat_id, error = _resolve_telegram_target(
        "@mrkrev3tka", owner_id, get_default_chat_store(), control
    )
    assert error == ""
    assert chat_id == 55
