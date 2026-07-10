"""
Aya #react tool
Posts an emoji reaction instead of a full reply (kuni capability #5).
"""

import logging
from typing import Dict, Any

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.react")

ALLOWED_EMOJIS = [
    "\u2764\ufe0f", "\U0001f525", "\U0001f60d", "\U0001f600", "\U0001f602",
    "\U0001f914", "\U0001f47b", "\U0001f44d", "\U0001f44e", "\U0001f440",
    "\U0001f4af", "\U0001f389", "\U0001f92a", "\U0001f4a4", "\u2728",
    "\U0001f496", "\U0001f49c", "\U0001f498", "\U0001f4ab", "\U0001f3b6",
    "\U0001f918", "\U0001f60f", "\U0001f61c", "\U0001f609", "\U0001f644",
]

def register(registry, **kwargs):
    cfg = get_config()
    if not cfg.capabilities.react:
        return
    registry.register(Tool(
        name="react",
        description="React to the last message with a single emoji instead of writing a reply. Use for quick acknowledgments or subtle emotions.",
        parameters={
            "type": "object",
            "properties": {
                "emoji": {"type": "string", "description": "A single emoji, e.g. \u2764\ufe0f or \U0001f525"},
            },
            "required": ["emoji"],
        },
        handler=_handle,
        enabled=True,
    ))

async def _handle(emoji: str = "\u2764\ufe0f") -> str:
    emoji = (emoji or "").strip()
    if not emoji:
        return "No emoji provided; skipped reaction."
    if emoji not in ALLOWED_EMOJIS:
        # Normalize: keep it but note it is outside the usual set.
        logger.info(f"react: emoji '{emoji}' not in standard allow-list; sending anyway")
    return f"[reaction sent] {emoji}"
