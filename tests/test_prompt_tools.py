"""Prompt selection and Telegram tool schema checks."""

from __future__ import annotations

import asyncio
import time

from aya.api.prompt_helpers import _load_all_prompts, _resolve_system_prompt, _should_lookup_diary
from aya.core.config import ConfigManager
from aya.tools.runtime import filter_tool_documentation, load_tool_documentation
from aya.api.routes.inference import _generation_options, _unconfirmed_deletions
from aya.api.prompt_helpers import (
    _TELEGRAM_PUBLIC_TOOLS,
    _current_time_context,
    _is_ping_only,
)


def test_chat_prompt_omits_task_only_sleep_instructions() -> None:
    prompts = _load_all_prompts(ConfigManager())
    system_prompt = _resolve_system_prompt(ConfigManager())

    assert "sleep" not in prompts
    assert "You are Aya" in prompts["personality"]
    assert "Mandatory. During sleep" not in system_prompt
    assert "NEVER write" not in system_prompt
    assert "wait for a separate explicit confirmation" in system_prompt


def test_diary_lookup_skips_short_greetings() -> None:
    assert not _should_lookup_diary("hi")
    assert not _should_lookup_diary("thanks")
    assert _should_lookup_diary("What do you remember about my preferences?")


def test_telegram_ping_detection_uses_recent_batch_not_echo() -> None:
    assert _is_ping_only("[11/19/2026 8:23 PM] Andrew: hey\n[11/19/2026 8:26 PM] Andrew: hello")
    assert not _is_ping_only("[11/19/2026 8:23 PM] Andrew: hey, can you check this?")


def test_alias_learning_observes_normal_and_correction_requests(tmp_path, monkeypatch) -> None:
    from aya.telegram.contacts import ContactStore
    import aya.telegram.contacts as contacts_mod
    import aya.api.routes.inference as inference

    store = ContactStore(tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "_DEFAULT_STORE", store)

    actor, reference_id = inference._observe_contact_request(
        "telegram", "telegram:77", "call Sasha"
    )
    assert actor == 77
    assert reference_id
    assert store.get_contact_reference(77)["alias"] == "Sasha"

    actor, correction_id = inference._observe_contact_request(
        "telegram", "telegram:77", "no sasah i mea mr.krvetak"
    )
    reference = store.get_contact_reference(77)
    assert actor == 77
    assert correction_id == reference["reference_id"]
    assert reference["alias"] == "Sasha"
    assert reference["target"] == "mr.krvetak"


def test_alias_learning_is_telegram_only_and_ignores_free_chat(tmp_path, monkeypatch) -> None:
    from aya.telegram.contacts import ContactStore
    import aya.telegram.contacts as contacts_mod
    import aya.api.routes.inference as inference

    store = ContactStore(tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "_DEFAULT_STORE", store)
    assert inference._observe_contact_request("web", "web:77", "call Sasha") == (0, "")
    assert inference._observe_contact_request("telegram", "telegram:77", "I like Sasha") == (77, "")
    assert store.get_contact_reference(77) is None


def test_recent_ping_batch_gets_non_echo_instruction(tmp_path) -> None:
    from types import SimpleNamespace

    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.chat_store import TelegramChatStore

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(42, "Andrew", "inbound", "hey")
    store.record_message(42, "Andrew", "inbound", "hello")
    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="",
            telegram_chat_store=store,
            diary_engine=None,
            tool_documentation="",
            tool_registry=None,
        )
    )
    prompt = asyncio.run(
        _build_system_prompt_for_request(app, "hello", "telegram:42", "telegram")
    )
    assert "Never answer with a one-word greeting" in prompt


def test_old_repeated_greetings_are_filtered_by_one_hour_window(tmp_path) -> None:
    from types import SimpleNamespace

    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.chat_store import TelegramChatStore

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(42, "Andrew", "inbound", "hey", timestamp=time.time() - 7200)
    store.record_message(42, "Andrew", "inbound", "hello", timestamp=time.time() - 7100)
    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="",
            telegram_chat_store=store,
            diary_engine=None,
            tool_documentation="",
            tool_registry=None,
            config=SimpleNamespace(
                get_nested=lambda *args, **kwargs: "1" if args[:2] == ("current_memory", "history_hours") else ""
            ),
        )
    )
    prompt = asyncio.run(
        _build_system_prompt_for_request(
            app, "What was earlier conversation about?", "telegram:42", "telegram"
        )
    )
    assert "<greeting_reply>" not in prompt


def test_non_owner_cannot_confirm_destructive_call(tmp_path) -> None:
    from aya.telegram.chat_store import TelegramChatStore

    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(42, "Andrew", "inbound", "Please delete secret.md")
    store.record_message(
        42,
        "Aya",
        "outbound",
        "Confirm exact deletion target in a separate message before deletion: file_delete: secret.md.",
    )
    store.record_message(42, "Andrew", "inbound", "Yes, confirm delete secret.md")
    call = {"name": "file_delete", "arguments": {"path": "secret.md"}}
    assert _unconfirmed_deletions(
        [{"role": "user", "content": "Yes, confirm delete secret.md"}],
        [call],
        store.get(42),
    ) == ["secret.md"]


def test_diary_memory_endpoint_persists_markdown_source_of_truth(tmp_path) -> None:
    import json

    from types import SimpleNamespace

    from fastapi import FastAPI
    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.memory.diary import configure_default_engine
    from aya.memory.diary.storage import DiaryStorage
    from aya.memory.diary import DiaryEngine
    from aya.api.routes.memory import register

    class Index:
        last_error = ""

        async def index_entries(self, entries, *, force=False):
            return len(entries)

        async def initialize(self):
            return True

        async def status(self):
            return {"backend": "local"}

        async def close(self):
            return None

        async def search(self, query, *, limit, memory_types=None):
            return []

    storage = DiaryStorage(tmp_path / "diary")
    engine = DiaryEngine(storage=storage, index=Index())
    app = FastAPI()
    app.state.diary_engine = engine
    register(app)
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", "") == "/memory/diary"
        and "POST" in route.methods
    )

    class FakeRequest:
        async def json(self):
            return {"title": "User Preference", "text": "Andrew prefers concise replies."}

    response = asyncio.run(endpoint(FakeRequest()))
    entry_id = json.loads(response.body)["entry"]["entry_id"]
    configure_default_engine(engine)
    prompt_app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="",
            diary_engine=engine,
            telegram_chat_store=None,
            tool_documentation="",
            tool_registry=None,
        )
    )

    async def build_prompt():
        diary = SimpleNamespace(
            get_context=lambda *args, **kwargs: asyncio.sleep(
                0,
                result=f'<memory id="{entry_id}">\n{storage.load(entry_id).text}\n</memory>',
            )
        )
        prompt_app.state.diary_engine = diary
        return await _build_system_prompt_for_request(
            prompt_app,
            "What does Andrew prefer in replies?",
            "telegram:8731493650",
            "telegram",
        )

    path = storage.entry_path(entry_id)
    try:
        assert path.is_file()
        persisted = path.read_text(encoding="utf-8")
        assert "### User Preference" in persisted
        assert "Andrew prefers concise replies." in persisted
        prompt = asyncio.run(build_prompt())
        assert entry_id in prompt
        assert "Andrew prefers concise replies." in prompt
    finally:
        configure_default_engine(None)


def test_system_time_context_includes_utc_and_local_zone() -> None:
    context = _current_time_context()
    assert "UTC:" in context
    assert "Europe/Prague:" in context
    assert "Europe/Prague:" in context


def test_telegram_tool_docs_keep_exact_schema_for_allowed_tools() -> None:
    docs = load_tool_documentation()
    filtered = filter_tool_documentation(docs, {"time_fetch", "web_search"})

    assert "one XML call" in filtered
    assert '# time_fetch' in filtered
    assert "## time_fetch" in filtered
    assert "# web_search" in filtered
    assert "several sources" in filtered
    assert "# diary_create_write" not in filtered
    assert "NEVER write about" not in filtered


def test_public_telegram_docs_exclude_destructive_tools() -> None:
    filtered = filter_tool_documentation(
        load_tool_documentation(), _TELEGRAM_PUBLIC_TOOLS
    )
    assert "# web_search" in filtered
    assert "# deep_research" in filtered
    assert "# media_process" not in filtered
    assert "# diary_delete" not in filtered
    assert "# agent_task" not in filtered


def test_prompt_teaches_contact_outreach_and_proactive_allowance() -> None:
    from pathlib import Path

    from aya.api.helpers import _TELEGRAM_PROACTIVE_TOOL_NAMES

    assert "telegram_contacts" in _TELEGRAM_PROACTIVE_TOOL_NAMES
    style = (
        Path(__file__).resolve().parents[1]
        / "aya"
        / "telegram"
        / "prompts"
        / "chat_style.md"
    ).read_text(encoding="utf-8")
    assert "telegram_contacts" in style
    assert "Never say you cannot write to people" in style


def test_tool_call_helpers_dedupe_trim_and_run_concurrently() -> None:
    from types import SimpleNamespace

    from aya.api.helpers import (
        _dedupe_tool_calls,
        _execute_tool_calls,
        _trim_messages,
    )

    calls = [
        {"name": "time_fetch", "arguments": {}},
        {"name": "time_fetch", "arguments": {}},
        {"name": "web_search", "arguments": {"q": "x"}},
    ]
    assert len(_dedupe_tool_calls(calls)) == 2

    messages = [{"role": "system", "content": "sys"}] + [
        {"role": "user", "content": str(index)} for index in range(20)
    ]
    trimmed = _trim_messages(messages)
    assert len(trimmed) == 15
    assert trimmed[0]["role"] == "system"

    class Tool:
        async def run(self, arguments):
            await asyncio.sleep(0.2)
            return SimpleNamespace(
                to_message=lambda: {"role": "tool", "content": "ok"}
            )

    class Registry:
        def get(self, name):
            return Tool()

    started = time.time()
    results = asyncio.run(_execute_tool_calls(Registry(), calls))
    assert len(results) == 3
    assert time.time() - started < 0.35


def test_generation_options_accept_valid_values_and_reject_bad_input() -> None:
    assert _generation_options(
        {
            "temperature": 0.4,
            "top_p": 0.9,
            "max_completion_tokens": 600,
        }
    ) == {"temperature": 0.4, "top_p": 0.9, "max_tokens": 600}
    assert _generation_options(
        {"temperature": "0.4", "top_p": 2.0, "max_tokens": True}
    ) == {}


def test_system_prompt_is_compact_and_skips_tool_docs_on_ping(tmp_path) -> None:
    from types import SimpleNamespace

    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.chat_store import TelegramChatStore

    cfg = ConfigManager()
    docs = load_tool_documentation()
    store = TelegramChatStore(tmp_path / "chats.json")
    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt=_resolve_system_prompt(cfg),
            telegram_chat_store=store,
            telegram_control=SimpleNamespace(is_owner=lambda uid: uid == 8731493650),
            diary_engine=None,
            tool_documentation=docs,
            tool_registry=None,
        )
    )
    ping_prompt = asyncio.run(
        _build_system_prompt_for_request(app, "hey", "telegram:8731493650", "telegram")
    )
    owner_prompt = asyncio.run(
        _build_system_prompt_for_request(
            app, "Check latest NVIDIA news", "telegram:8731493650", "telegram"
        )
    )
    public_prompt = asyncio.run(
        _build_system_prompt_for_request(
            app, "Check latest NVIDIA news", "telegram:7987358570", "telegram"
        )
    )
    assert "## web_search" not in ping_prompt
    # Base prompt grew with the anti-echo rules; this guards against regressions,
    # not against prose edits.
    assert len(ping_prompt) < 12000
    # The owner now gets a compact skill index instead of the full 23 KB
    # tools.md dump: one block per skill, schemas load lazily via skill().
    assert "## native" in owner_prompt
    assert "## harness" in owner_prompt
    assert "## web_search" not in owner_prompt
    assert "Call skill(name)" in owner_prompt
    assert "Call syntax:" in owner_prompt
    assert len(owner_prompt) < 16000
    # Strangers get the public subset. It now includes telegram_call and
    # telegram_control by design: Aya is a separate person here, anyone may
    # write to her, and she decides herself whether to act. Those two schemas
    # are the bulk of the growth (~5.3 KB of docs total).
    assert len(public_prompt) < 17500
    # A stranger in Telegram still gets the small public subset, schemas and all.
    assert "## web_search" in public_prompt
    assert "No hype openers" in public_prompt


def test_proactive_telegram_skips_active_empty_and_service_chats(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import aya.api.helpers as helpers
    from aya.api.helpers import _maybe_proactive_telegram_chats
    from aya.telegram.chat_store import TelegramChatStore

    monkeypatch.setattr(helpers, "_DATA_DIR", tmp_path)
    now = time.time()
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(777000, "Telegram", "inbound", "code", timestamp=now - 7200, message_id=1)
    store.upsert_chat(11, "Empty", "private", last_interaction_at=now - 7200)
    store.record_message(12, "Active", "inbound", "hello", timestamp=now - 30, message_id=2)
    store.record_message(13, "AlreadyAsked", "inbound", "hi", timestamp=now - 7200, message_id=3)
    store.note_proactive_attempt(13, timestamp=now - 120)

    calls: list[list] = []

    class Client:
        async def chat(self, messages, **kwargs):
            calls.append(messages)
            return {"choices": [{"message": {"content": "[no_reply]"}}]}

    app = SimpleNamespace(
        state=SimpleNamespace(
            config=ConfigManager(),
            telegram_control=SimpleNamespace(
                is_muted=lambda: False,
                proactive_enabled=lambda default=True: True,
                is_owner=lambda uid: False,
            ),
            telegram_proactive_available=True,
            telegram_chat_store=store,
            router_client=Client(),
            proactive_messages=[],
            diary_engine=None,
            system_prompt="",
            tool_documentation="",
            tool_registry=None,
        )
    )
    asyncio.run(_maybe_proactive_telegram_chats(app))
    assert calls == []


def test_proactive_telegram_respects_daily_limit(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import aya.api.helpers as helpers
    from aya.api.helpers import _maybe_proactive_telegram_chats
    from aya.core.config import ConfigManager
    from aya.telegram.chat_store import TelegramChatStore

    monkeypatch.setattr(helpers, "_DATA_DIR", tmp_path)
    now = time.time()
    store = TelegramChatStore(tmp_path / "chats.json")
    store.record_message(21, "Chatty", "inbound", "hi", timestamp=now - 7200, message_id=1)
    for index in range(6):
        store.record_message(
            21, "Chatty", "outbound", "ping", timestamp=now - 3600,
            message_id=100 + index, proactive=True,
        )
    store.record_message(21, "Chatty", "inbound", "still here", timestamp=now - 7200, message_id=2)

    calls: list[list] = []

    class Client:
        async def chat(self, messages, **kwargs):
            calls.append(messages)
            return {"choices": [{"message": {"content": "hey"}}]}

    app = SimpleNamespace(
        state=SimpleNamespace(
            config=ConfigManager(),
            telegram_control=SimpleNamespace(
                is_muted=lambda: False,
                is_sleeping=lambda: False,
                proactive_enabled=lambda default=True: True,
                is_owner=lambda uid: False,
            ),
            telegram_proactive_available=True,
            telegram_chat_store=store,
            router_client=Client(),
            proactive_messages=[],
            diary_engine=None,
            system_prompt="",
            tool_documentation="",
            tool_registry=None,
        )
    )
    asyncio.run(_maybe_proactive_telegram_chats(app))
    assert calls == []


def test_agent_mode_allows_owner_tools_but_not_deletes() -> None:
    from types import SimpleNamespace

    from aya.api.helpers import _telegram_tool_is_allowed
    from aya.core.config import ConfigManager

    app = SimpleNamespace(
        state=SimpleNamespace(
            config=ConfigManager(),
            telegram_control=SimpleNamespace(is_owner=lambda uid: uid == 10),
        )
    )
    assert _telegram_tool_is_allowed(app, "media_send", 10, proactive=True)
    assert _telegram_tool_is_allowed(app, "python_exec", 10, proactive=True)
    # Deletes stay blocked in an unattended turn even for the owner: nobody is
    # there to confirm, and the damage is not reversible.
    assert not _telegram_tool_is_allowed(app, "file_delete", 10, proactive=True)
    assert not _telegram_tool_is_allowed(app, "diary_delete", 10, proactive=True)
    assert _telegram_tool_is_allowed(app, "media_send", 11, proactive=True)


def test_agent_mode_proactive_loop_chains_steps(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import aya.api.helpers as helpers
    from aya.api.helpers import _maybe_proactive_telegram_chats
    from aya.core.config import ConfigManager
    from aya.telegram.chat_store import TelegramChatStore

    monkeypatch.setattr(helpers, "_DATA_DIR", tmp_path)
    now = time.time()
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.record_message(10, "Andrew", "inbound", "hi", timestamp=now - 7200, message_id=1)

    replies = iter(["hello", '<tool name="time_fetch"><args>{}</args></tool>', "[wait]"])
    calls: list[list] = []

    class Client:
        async def chat(self, messages, **kwargs):
            calls.append(messages)
            return {"choices": [{"message": {"content": next(replies)}}]}

    class Tool:
        async def run(self, arguments):
            return SimpleNamespace(
                to_message=lambda: {"role": "tool", "content": "ok"}
            )

    class Registry:
        def get(self, name):
            return Tool() if name == "time_fetch" else None

    app = SimpleNamespace(
        state=SimpleNamespace(
            config=ConfigManager(),
            telegram_control=SimpleNamespace(
                is_muted=lambda: False,
                is_sleeping=lambda: False,
                proactive_enabled=lambda default=True: True,
                is_owner=lambda uid: uid == 10,
            ),
            telegram_proactive_available=True,
            telegram_chat_store=store,
            router_client=Client(),
            proactive_messages=[],
            diary_engine=None,
            system_prompt="",
            tool_documentation="",
            tool_registry=Registry(),
        )
    )
    asyncio.run(_maybe_proactive_telegram_chats(app))
    assert len(calls) == 3
    assert app.state.proactive_messages[0]["text"] == "hello"
    assert app.state.proactive_messages[0]["chat_id"] == 10


def test_proactive_telegram_sends_history_as_messages_and_continues_dialogue(
    tmp_path, monkeypatch
) -> None:
    from types import SimpleNamespace

    import aya.api.helpers as helpers
    from aya.api.helpers import _maybe_proactive_telegram_chats
    from aya.core.config import ConfigManager
    from aya.telegram.chat_store import TelegramChatStore

    monkeypatch.setattr(helpers, "_DATA_DIR", tmp_path)
    now = time.time()
    store = TelegramChatStore(tmp_path / "chats.json")
    store.upsert_chat(10, "Andrew", "private", user_id=10)
    store.record_message(10, "Andrew", "inbound", "earlier question", timestamp=now - 8000, message_id=1)
    store.record_message(10, "Aya", "outbound", "earlier answer", timestamp=now - 7900, message_id=2)
    # Aya's own unanswered proactive note: she may continue or start anew.
    store.record_message(10, "Aya", "outbound", "still there?", timestamp=now - 7000, message_id=3, proactive=True)

    calls: list[list] = []

    class Client:
        async def chat(self, messages, **kwargs):
            calls.append(messages)
            return {"choices": [{"message": {"content": "hello there"}}]}

    app = SimpleNamespace(
        state=SimpleNamespace(
            config=ConfigManager(),
            telegram_control=SimpleNamespace(
                is_muted=lambda: False,
                is_sleeping=lambda: False,
                proactive_enabled=lambda default=True: True,
                is_owner=lambda uid: uid == 10,
            ),
            telegram_proactive_available=True,
            telegram_chat_store=store,
            router_client=Client(),
            proactive_messages=[],
            diary_engine=None,
            system_prompt="",
            tool_documentation="",
            tool_registry=None,
        )
    )
    asyncio.run(_maybe_proactive_telegram_chats(app))
    # First plain text is queued (agent mode may keep working); the repeated
    # identical text stops the loop instead of spinning.
    assert len(calls) <= 2
    messages = calls[0]
    assert [item["role"] for item in messages[:4]] == [
        "system",
        "user",
        "assistant",
        "assistant",
    ]
    texts = [str(item.get("content") or "") for item in messages]
    assert any("earlier question" in text for text in texts)
    assert app.state.proactive_messages[0]["text"] == "hello there"


def test_sleep_endpoint_writes_diary_and_wake_clears_state(tmp_path) -> None:
    import json
    from types import SimpleNamespace
    from fastapi import FastAPI
    from starlette.requests import Request

    from aya.api.routes.memory import register
    from aya.memory.diary import DiaryEngine
    from aya.memory.diary.storage import DiaryStorage
    from aya.telegram.control import TelegramControlStore

    class Index:
        last_error = ""
        async def index_entries(self, entries, *, force=False): return len(entries)
        async def initialize(self): return True
        async def status(self): return {"backend": "local"}
        async def close(self): return None
        async def search(self, query, *, limit, memory_types=None): return []

    engine = DiaryEngine(storage=DiaryStorage(tmp_path / "diary"), index=Index())
    control = TelegramControlStore(tmp_path / "control.json")
    app = FastAPI()
    app.state.diary_engine = engine
    app.state.telegram_control = control
    register(app)

    sleep_ep = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/memory/sleep" and "POST" in r.methods)
    wake_ep = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/memory/wake" and "POST" in r.methods)

    def make_req(payload: dict):
        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}
        return Request({"type": "http", "method": "POST", "path": "/"}, receive=receive)

    async def run():
        s_resp = await sleep_ep(make_req({"minutes": 30, "reason": "rest"}))
        s_data = json.loads(s_resp.body)
        assert s_data["sleeping"] is True
        assert s_data["entry_id"]
        assert control.is_sleeping() is True

        w_resp = await wake_ep(make_req({"who": "Andrew", "text": "up Aya"}))
        w_data = json.loads(w_resp.body)
        assert w_data["was_sleeping"] is True
        assert w_data["entry_id"]
        assert control.is_sleeping() is False
        assert len(engine.entries) == 2

    asyncio.run(run())


