"""Tests for Aya's scheduled timers and planning tools."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aya.core.timers import Timer, TimerStore


def run(coro):
    return asyncio.run(coro)


def test_timer_store_roundtrip_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "timers.json"
    store = TimerStore(path)
    timer = store.add(text="написати Андрію", chat_id=10, fire_at=time.time() + 60)
    assert timer.id
    assert store.list() == [timer]
    assert store.due(now=time.time() + 120) == [timer]
    assert store.due(now=time.time()) == []

    reloaded = TimerStore(path)
    assert [row.text for row in reloaded.list()] == ["написати Андрію"]

    assert store.cancel(timer.id) is True
    assert store.list() == []
    assert store.cancel("missing") is False

    with pytest.raises(ValueError):
        store.add(text="", chat_id=10, fire_at=time.time() + 5)
    with pytest.raises(ValueError):
        store.add(text="x", chat_id=10, fire_at=time.time() - 5)
    with pytest.raises(ValueError):
        store.add(text="x", chat_id=10, fire_at=time.time() + 8 * 24 * 3600)


def _bind_tmp_stores(tmp_path: Path, monkeypatch):
    from aya.telegram import chat_store as chat_mod
    from aya.telegram import control as control_mod

    store = TimerStore(tmp_path / "timers.json")
    monkeypatch.setattr(
        "aya.core.timers.get_default_timer_store", lambda: store
    )
    control = control_mod.TelegramControlStore(tmp_path / "control.json")
    control.ensure_owner(7)
    chats = chat_mod.TelegramChatStore(tmp_path / "chats.json")
    chats.upsert_chat(10, "Andrew", "private", user_id=7)
    monkeypatch.setattr(control_mod, "_DEFAULT_STORE", control)
    monkeypatch.setattr(chat_mod, "_DEFAULT_STORE", chats)
    return store


def test_aya_timer_set_list_cancel(tmp_path: Path, monkeypatch) -> None:
    from aya.tools.runtime import AyaTimer

    _bind_tmp_stores(tmp_path, monkeypatch)

    created = run(
        AyaTimer().run(
            {"action": "set", "text": "ping", "seconds": 60, "target": "owner"}
        )
    )
    assert created.success, created.error
    payload = json.loads(created.output)
    assert payload["chat_id"] == 7
    assert payload["in_seconds"] >= 1

    listed = run(AyaTimer().run({"action": "list"}))
    timers = json.loads(listed.output)["timers"]
    assert len(timers) == 1
    assert timers[0]["text"] == "ping"

    cancelled = run(
        AyaTimer().run({"action": "cancel", "id": payload["scheduled"]})
    )
    assert cancelled.success
    assert run(AyaTimer().run({"action": "list"})).output == '{"timers": []}'

    missing = run(AyaTimer().run({"action": "cancel", "id": "nope"}))
    assert not missing.success

    refused = run(AyaTimer().run({"action": "set", "text": "", "seconds": 10}))
    assert not refused.success


def test_aya_timer_parses_at_and_minutes(tmp_path: Path, monkeypatch) -> None:
    from aya.tools.runtime import AyaTimer

    _bind_tmp_stores(tmp_path, monkeypatch)

    minutes = run(
        AyaTimer().run({"action": "set", "text": "a", "minutes": 5, "target": "owner"})
    )
    assert minutes.success, minutes.error
    assert 290 <= json.loads(minutes.output)["in_seconds"] <= 300

    clock = run(
        AyaTimer().run({"action": "set", "text": "b", "at": "23:59", "target": "owner"})
    )
    assert clock.success, clock.error

    bad = run(AyaTimer().run({"action": "set", "text": "c", "at": "not-a-time"}))
    assert not bad.success


def test_due_timers_are_queued_for_delivery(tmp_path: Path, monkeypatch) -> None:
    from aya.api.helpers import _maybe_fire_timers

    store = _bind_tmp_stores(tmp_path, monkeypatch)
    due = Timer(
        id="t1",
        text="година вышла",
        chat_id=10,
        fire_at=time.time() - 5,
        created_at=time.time() - 600,
    )
    store._timers.append(due)  # already in the past: fire on next tick
    queue: list[dict] = []
    app = SimpleNamespace(state=SimpleNamespace(proactive_messages=queue))

    run(_maybe_fire_timers(app))

    assert queue == [
        {
            "text": "година вышла",
            "channel": "tg",
            "chat_id": 10,
            "source": "timer",
            "created_at": queue[0]["created_at"],
        }
    ]
    assert store.list() == []


class _FakeManager:
    def __init__(self) -> None:
        self.wm = SimpleNamespace(current_goals=[], recent_context=[])
        self.calls: list[tuple[str, dict]] = []

    def get(self):
        return self.wm

    def add_task(self, task):
        self.calls.append(("add_task", {"task": task}))

    def remove_task(self, task):
        self.calls.append(("remove_task", {"task": task}))

    def update(self, **kwargs):
        self.calls.append(("update", kwargs))
        for key, value in kwargs.items():
            setattr(self.wm, key, value)

    def update_recent_context(self, role, content, source="other"):
        self.calls.append(("context", {"role": role, "content": content}))


def test_working_memory_write_plans_tasks_goals_and_context(monkeypatch) -> None:
    from aya.tools.runtime import WorkingMemoryWrite

    manager = _FakeManager()
    monkeypatch.setattr(
        "aya.core.working_memory.WorkingMemoryManager.get_instance",
        lambda: manager,
    )

    result = run(
        WorkingMemoryWrite().run(
            {
                "task": "протестувати таймер",
                "goal": "Ая сама планує наступні кроки",
                "context": "таймери живуть у data/working/timers.json",
            }
        )
    )
    assert result.success, result.error
    assert manager.wm.current_goals == ["Ая сама планує наступні кроки"]

    replaced = run(WorkingMemoryWrite().run({"tasks": ["a", "b"], "remove_task": "a"}))
    assert replaced.success
    assert manager.calls[-1][0] == "remove_task"

    empty = run(WorkingMemoryWrite().run({}))
    assert not empty.success
