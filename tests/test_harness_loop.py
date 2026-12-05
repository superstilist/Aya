"""Loop-safety tests for the Python execution harness."""

from __future__ import annotations

import asyncio
from typing import Any

from aya.harness import run_harness
from aya.tools.runtime import Tool, ToolRegistry, ToolResult


class _ReadTool(Tool):
    name = "file_read"
    description = "read a file"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(True, "file body")


class _Router:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls = 0

    async def chat(self, client: Any, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        reply = self.replies.pop(0) if self.replies else "done"
        return {"choices": [{"message": {"content": reply}}]}


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(_ReadTool())
    return registry


def test_harness_stops_on_repeated_identical_tool_call() -> None:
    call = '<tool name="file_read"><args>{"path": "a.txt"}</args></tool>'
    router = _Router([call, call, call])
    result = asyncio.run(
        run_harness(
            "read a file",
            max_steps=8,
            verify=False,
            registry=_registry(),
            client=object(),
            model_router=router,
        )
    )
    assert result.error == "harness stopped after repeated identical tool calls"
    assert router.calls == 3
    assert [item["name"] for item in result.calls] == ["file_read"]
