"""Structured memory graph extraction, recall and consolidation checks."""

from __future__ import annotations

import time

from aya.memory.entities import MemoryGraph


def test_ingest_conflict_recall_and_consolidate(tmp_path) -> None:
    graph = MemoryGraph(tmp_path / "graph.sqlite")
    count = graph.ingest_text(
        "# Trip Plan\n\nAndrew's favourite opening is the Grob. "
        "Contact @mrkrev3tka about #chess.",
        source_entry_id="e1",
        source="diary",
    )
    assert count >= 4
    first = graph.recall("Grob opening", limit=5)
    assert any("Grob" in item["value"] for item in first)

    # Same entity/predicate: latest value wins, no duplicate fact row.
    graph.note("Grob", "preference", "preferred", "Grob Attack", confidence=0.9)
    graph.note("Grob", "preference", "preferred", "Indian Defence", confidence=0.7)
    facts = [item for item in graph.recall("Grob", limit=10)]
    values = [
        item["value"]
        for item in facts
        if item["entity"] == "Grob" and item["predicate"] == "preferred"
    ]
    assert values == ["Indian Defence"]
    assert len(graph.stats()) == 3

    stats_before = graph.stats()
    assert stats_before["relations"] > 0
    graph.relate("x", "x")  # ignored
    consolidated = graph.consolidate(half_life_days=0.0001)
    assert consolidated["entities"] >= 1
    assert consolidated["facts"] >= 1


def test_diary_engine_writes_graph_projection(tmp_path) -> None:
    from aya.memory.diary import DiaryEngine
    from aya.memory.diary.storage import DiaryStorage

    graph = MemoryGraph(tmp_path / "graph.sqlite")
    engine = DiaryEngine(storage=DiaryStorage(diary_dir=tmp_path / "diary"))
    engine.memory_graph = graph
    entry = engine.add(
        "### Preference\n\nAndrew likes the Grob opening.", source="test"
    )
    assert entry.entry_id
    assert any(
        item["entity"] == "Grob" or "Grob" in item["value"]
        for item in graph.recall("Grob")
    )
    # Usage timestamps are not part of graph extraction; only structure matters.
    assert graph.stats()["entities"] >= 1


def test_recall_empty_query_returns_recent_facts(tmp_path) -> None:
    graph = MemoryGraph(tmp_path / "graph.sqlite")
    graph.note("Andrew", "person", "name", "Andrew", confidence=0.8)
    time.sleep(0.01)
    recent = graph.recall("", limit=3)
    assert recent and recent[0]["entity"] == "Andrew"


def test_prompt_injects_structured_memory_graph(tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace

    from aya.api.prompt_helpers import _build_system_prompt_for_request
    from aya.telegram.chat_store import TelegramChatStore

    graph = MemoryGraph(tmp_path / "graph.sqlite")
    graph.note("Grob", "preference", "preferred", "Grob Attack", confidence=0.9)
    store = TelegramChatStore(tmp_path / "chats.json")
    app = SimpleNamespace(
        state=SimpleNamespace(
            system_prompt="",
            telegram_chat_store=store,
            telegram_control=SimpleNamespace(is_owner=lambda uid: uid == 1),
            diary_engine=None,
            tool_documentation="",
            tool_registry=None,
            memory_graph=graph,
        )
    )
    prompt = asyncio.run(
        _build_system_prompt_for_request(app, "what opening do I like", "telegram:1", "telegram")
    )
    assert "<memory_graph>" in prompt
    assert "Grob Attack" in prompt
