"""
Aya #ask tool
RAG query over the diary (kuni capability #8 - remember).
"""

import json
from typing import Dict, Any

from src.tools.registry import Tool
from src.diary import Diary
from prompts.loader import Prompts

class AskTool:
    """RAG query tool for searching diary memories."""

    def __init__(self, diary: Diary, prompts: Prompts):
        self.diary = diary
        self.prompts = prompts

    @property
    def definition(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "ask",
                "description": "Search your memories and diary for relevant information about past conversations, events, or feelings.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to search for in your memories"},
                    },
                    "required": ["query"],
                },
            },
        }

    async def execute(self, query: str) -> str:
        entries = await self.diary.search(query)
        if not entries:
            return "No relevant memories found."
        results = []
        for entry in entries:
            results.append(
                f"[Memory (relevance: {entry.score:.2f}, used {entry.usage_count} times)]\n{entry.text}"
            )
        header = f"Based on your query '{query}', here are the most relevant memories:\n\n"
        return header + "\n\n---\n\n".join(results)

def register(registry, diary: Diary = None, prompts: Prompts = None, **kwargs):
    if diary is None or prompts is None:
        return
    tool = AskTool(diary, prompts)
    registry.register(Tool(
        name="ask",
        description=tool.definition["function"]["description"],
        parameters=tool.definition["function"]["parameters"],
        handler=tool.execute,
        enabled=True,
    ))
