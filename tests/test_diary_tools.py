"""Diary write behaviour: auto-consolidation and honest tool reporting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aya.api.helpers as helpers
from aya.api.helpers import _maybe_consolidate_memory
import aya.core.working_memory as working_memory_mod


class _Config:
    def get_nested(self, *keys, default=None):
        table = {
            "enabled": True,
            "idle_minutes": 30.0,
            "cooldown_minutes": 30.0,
            "memory_flush_minutes": 10.0,
            "agent_mode": False,
            "agent_max_steps": 50,
        }
        return table.get(keys[-1], default)


class _Control:
    def is_muted(self) -> bool:
        return False

    def is_sleeping(self) -> bool:
        return False


class _Tool:
    def __init__(self, success: bool = True) -> None:
        self.calls: list[dict] = []
        self.success = success

    async def run(self, arguments: dict) -> SimpleNamespace:
        self.calls.append(arguments)
        return SimpleNamespace(
            success=self.success,
            output="Diary entry created: 1.",
            error="" if self.success else "boom",
        )


class _Registry:
    def __init__(self, tool: _Tool) -> None:
        self._tool = tool

    def get(self, name: str):
        return self._tool if name == "working_memory_consolidate" else None


class _Manager:
    def __init__(self, wm: SimpleNamespace) -> None:
        self._wm = wm

    def get(self) -> SimpleNamespace:
        return self._wm


def _app(monkeypatch, wm: SimpleNamespace, tool: _Tool) -> SimpleNamespace:
    manager = _Manager(wm)
    monkeypatch.setattr(
        working_memory_mod.WorkingMemoryManager, "get_instance", lambda: manager
    )
    return SimpleNamespace(
        state=SimpleNamespace(
            config=_Config(),
            telegram_control=_Control(),
            last_diary_consolidation=0.0,
            tool_registry=_Registry(tool),
        )
    )


def test_auto_consolidation_triggers_at_reachable_threshold(monkeypatch) -> None:
    tool = _Tool()
    wm = SimpleNamespace(
        recent_context=[{"content": f"message {i}"} for i in range(12)],
        actions=[],
        tasks=[],
        current_goals=[],
    )
    app = _app(monkeypatch, wm, tool)

    asyncio.run(_maybe_consolidate_memory(app))

    assert len(tool.calls) == 1
    assert "auto-consolidation" in tool.calls[0]["title"]
    assert app.state.last_diary_consolidation > 0


def test_auto_consolidation_skips_thin_sessions(monkeypatch) -> None:
    tool = _Tool()
    wm = SimpleNamespace(
        recent_context=[{"content": "hi"}],
        actions=[],
        tasks=[],
        current_goals=[],
    )
    app = _app(monkeypatch, wm, tool)

    asyncio.run(_maybe_consolidate_memory(app))

    assert tool.calls == []
    assert app.state.last_diary_consolidation == 0.0


def test_auto_consolidation_respects_cooldown(monkeypatch) -> None:
    import time

    tool = _Tool()
    wm = SimpleNamespace(
        recent_context=[{"content": f"message {i}"} for i in range(20)],
        actions=[],
        tasks=[],
        current_goals=[],
    )
    app = _app(monkeypatch, wm, tool)
    app.state.last_diary_consolidation = time.time()

    asyncio.run(_maybe_consolidate_memory(app))

    assert tool.calls == []


def test_diary_create_write_reports_index_failure_honestly(monkeypatch) -> None:
    class _Index:
        last_error = "embedding request failed"

    class _Engine:
        def __init__(self, last_error: str) -> None:
            self.index = SimpleNamespace(last_error=last_error)
            self.storage = SimpleNamespace(list_recent=lambda limit=30: [])

        async def add_async(self, text, *, source="conversation", **metadata):
            return SimpleNamespace(entry_id="entry-1")

    from aya.tools.runtime import DiaryCreateWrite

    engine = _Engine("embedding request failed")
    import aya.memory.diary as diary_mod

    monkeypatch.setattr(diary_mod, "get_default_engine", lambda: engine)

    result = asyncio.run(
        DiaryCreateWrite().run({"title": "Test", "text": "something worth saving"})
    )

    assert result.success
    assert "Indexing deferred" in result.output
    assert "embedding request failed" in result.output

    clean = _Engine("")
    monkeypatch.setattr(diary_mod, "get_default_engine", lambda: clean)
    ok = asyncio.run(
        DiaryCreateWrite().run({"title": "Test", "text": "another thing to save"})
    )
    assert ok.success
    assert "saved to diary and indexed" in ok.output


def test_diary_prompt_teaches_writing_when_asked() -> None:
    from pathlib import Path

    from aya.api.prompt_helpers import _resolve_system_prompt
    from aya.core.config import ConfigManager
    from aya.tools.runtime import filter_tool_documentation, load_tool_documentation

    docs = filter_tool_documentation(
        load_tool_documentation(), {"diary_create_write"}
    )
    assert "asks you to save, remember, or write something to the diary" in docs
    assert "never say you do not write to the diary" in docs

    prompt = _resolve_system_prompt(ConfigManager())
    assert "Never say you do not write to the diary" in prompt

    style = (
        Path(__file__).resolve().parents[1]
        / "aya"
        / "telegram"
        / "prompts"
        / "chat_style.md"
    ).read_text(encoding="utf-8")
    assert "actually call `diary_create_write`" in style
