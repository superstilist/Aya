"""
Aya Tool Registry
Mirrors kuni's tool framework. Each tool is an OpenAI-style function the LLM can
call. Tools degrade gracefully when their backend (SD, TTS, vision, web) is off.
"""

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Any, Callable, Awaitable, Optional

logger = logging.getLogger("aya.tools")

ToolFunc = Callable[..., Awaitable[str]]

@dataclass
class Tool:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: ToolFunc
    enabled: bool = True

class ToolRegistry:
    """Holds available tools and dispatches LLM tool calls."""

    def __init__(self):
        self._tools: Dict[str, Tool] = {}

    def register(self, tool: Tool):
        if not tool.enabled:
            logger.debug(f"Tool disabled, skipping registration: {tool.name}")
            return
        self._tools[tool.name] = tool
        logger.debug(f"Registered tool: {tool.name}")

    def definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]

    async def dispatch(self, name: str, arguments: Dict[str, Any]) -> str:
        tool = self._tools.get(name)
        if not tool:
            return f"Unknown tool: {name}"
        try:
            return await tool.handler(**arguments)
        except Exception as e:
            logger.error(f"Tool {name} failed: {e}", exc_info=True)
            return f"Tool {name} error: {e}"

    @property
    def names(self) -> List[str]:
        return list(self._tools.keys())
