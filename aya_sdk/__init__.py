"""aya_sdk — what a skill script imports.

A skill script runs in its own process and reaches Aya only over HTTP, with a
short-lived token injected by Aya. This module is deliberately thin: a
decorator, a typed client, and nothing that knows about Aya's internals.

    from aya_sdk import tool, aya

    @tool
    def morning_brief(args: dict) -> str:
        weather = aya.http.get("https://wttr.in/?format=3")
        notes = aya.diary.search("plans", limit=2)
        return f"{weather}\\n{notes}"

The script prints a JSON object on stdout; Aya turns that into a tool result.
"""

from aya_sdk.client import Aya, AyaError, CapabilityError, ToolError, aya
from aya_sdk.decorator import ToolSpec, tool
from aya_sdk.tools import (
    AliasTool,
    FunctionTool,
    Tool,
    ToolRegistry,
    ToolResult,
    get_local_registry,
    set_local_registry,
)

__version__ = "0.2.0"

__all__ = [
    "AliasTool",
    "Aya",
    "AyaError",
    "CapabilityError",
    "FunctionTool",
    "Tool",
    "ToolError",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "aya",
    "get_local_registry",
    "set_local_registry",
    "tool",
]
