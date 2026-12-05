"""Unified tool primitives for Aya and every script/service that talks to her.

Every built-in tool, skill tool, and internal helper uses the exact same
``Tool``, ``ToolResult``, and ``ToolRegistry`` contract defined here.

Key features:
  * ``Tool`` / ``ToolResult`` — single execution interface (async).
  * ``AliasTool`` + ``ToolRegistry.register_alias`` — backward-compatible
    aliases (e.g. ``diary_read`` -> ``diary(action="read")``) that execute
    seamlessly without cluttering ``all()`` or the LLM system prompt.
  * ``FunctionTool`` — wraps any sync or async callable as a ``Tool``.
  * Process-wide default registry hooks (``set_local_registry`` /
    ``get_local_registry``) so ``aya_sdk.aya.call(...)`` works both in-process
    and over HTTP from external scripts.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable


class ToolResult:
    """Standardized tool execution result."""

    def __init__(self, success: bool, output: str, error: str | None = None) -> None:
        self.success = success
        self.output = output
        self.error = error

    def to_message(self) -> dict[str, str]:
        if self.success:
            return {"role": "tool", "content": f"[Tool result]\n{self.output}"}
        return {"role": "tool", "content": f"[Tool error: {self.error}]\n{self.output}"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "success": self.success,
            "output": self.output,
            "error": self.error,
        }


class Tool(ABC):
    """Base class for all Aya tools."""

    name: str = ""
    description: str = ""

    @abstractmethod
    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        ...


class FunctionTool(Tool):
    """Wrap any sync or async function ``(args: dict) -> Any`` as a ``Tool``."""

    def __init__(
        self,
        name: str,
        fn: Callable[[dict[str, Any]], Any],
        description: str = "",
    ) -> None:
        self.name = name
        self._fn = fn
        self.description = description or (fn.__doc__ or "").strip().split("\n")[0]

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            if inspect.iscoroutinefunction(self._fn):
                value = await self._fn(arguments)
            else:
                value = await asyncio.to_thread(self._fn, arguments)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(False, "", f"{type(exc).__name__}: {exc}")
        if isinstance(value, ToolResult):
            return value
        if isinstance(value, (dict, list)):
            return ToolResult(True, json.dumps(value, ensure_ascii=False))
        return ToolResult(True, str(value))


class AliasTool(Tool):
    """Transparent alias that forwards to a primary tool with default arguments.

    Legacy tool names (such as ``host_browser`` or ``diary_read``) keep working
    for existing callers and tests, while only the primary merged tools are
    exposed to the LLM in ``ToolRegistry.all()``.
    """

    def __init__(
        self,
        alias_name: str,
        target: Tool,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        self.name = alias_name
        self.description = target.description
        self._target = target
        self._defaults = dict(defaults or {})

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        merged = dict(self._defaults)
        merged.update(arguments or {})
        return await self._target.run(merged)


class ToolRegistry:
    """Registry mapping tool names (and hidden legacy aliases) to tools."""

    def __init__(self, docs_dir: Path | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self._aliases: dict[str, AliasTool] = {}
        self._docs_dir = docs_dir

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def register_function(
        self,
        name: str,
        fn: Callable[[dict[str, Any]], Any],
        description: str = "",
    ) -> FunctionTool:
        wrapped = FunctionTool(name=name, fn=fn, description=description)
        self.register(wrapped)
        return wrapped

    def register_alias(
        self,
        alias_name: str,
        target_name: str,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        target = self._tools.get(target_name)
        if target is None:
            raise KeyError(f"cannot alias '{alias_name}' to unknown tool '{target_name}'")
        self._aliases[alias_name] = AliasTool(alias_name, target, defaults=defaults)

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name) or self._aliases.get(name)

    def all(self) -> dict[str, Tool]:
        """Primary tools only (aliases are intentionally omitted)."""
        return dict(self._tools)

    def aliases(self) -> dict[str, AliasTool]:
        return dict(self._aliases)

    async def execute(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        tool = self.get(name)
        if tool is None:
            return ToolResult(False, "", f"unknown tool: {name}")
        return await tool.run(dict(arguments or {}))

    def tool_docs(self, docs_dir: Path | None = None) -> str:
        """Concatenate markdown documentation for all primary tools."""
        base = docs_dir or self._docs_dir
        docs: list[str] = []
        for tool in self._tools.values():
            if base is not None:
                doc_path = base / f"{tool.name}.md"
                if doc_path.exists():
                    docs.append(doc_path.read_text(encoding="utf-8").strip())
                    continue
            if tool.description:
                docs.append(f"## {tool.name}\n{tool.description}")
        return "\n\n".join(docs)


_LOCAL_REGISTRY: ToolRegistry | None = None


def set_local_registry(registry: ToolRegistry | None) -> None:
    """Bind the in-process ToolRegistry so ``aya_sdk.aya.call`` works locally."""
    global _LOCAL_REGISTRY
    _LOCAL_REGISTRY = registry


def get_local_registry() -> ToolRegistry | None:
    return _LOCAL_REGISTRY


__all__ = [
    "AliasTool",
    "FunctionTool",
    "Tool",
    "ToolRegistry",
    "ToolResult",
    "get_local_registry",
    "set_local_registry",
]
