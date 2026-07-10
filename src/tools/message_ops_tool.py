"""
Aya #forward / #edit / #delete message tools (kuni capabilities #10/#11/#12).
These require the Telegram runtime; in console mode they report what they would do.
"""

import logging
from typing import Dict, Any

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.message_ops")

def register(registry, runtime=None, **kwargs):
    cfg = get_config()
    registry.register(Tool(
        name="forward_message",
        description="Forward a message from a channel or chat to another chat.",
        parameters={"type": "object", "properties": {
            "from_chat_id": {"type": "string"},
            "message_id": {"type": "string"},
            "to_chat_id": {"type": "string"},
        }, "required": ["from_chat_id", "message_id", "to_chat_id"]},
        handler=lambda **a: _forward(runtime, **a), enabled=cfg.capabilities.forward,
    ))
    registry.register(Tool(
        name="edit_message",
        description="Edit a message you previously sent.",
        parameters={"type": "object", "properties": {
            "new_text": {"type": "string", "description": "Corrected text for the message you just sent"},
            "message_id": {"type": "string", "description": "Optional: id of the message to edit. Omit to edit your most recent message."},
            "chat_id": {"type": "string", "description": "Optional chat id; omitted uses the current chat"},
        }, "required": ["new_text"]},
        handler=lambda **a: _edit(runtime, **a), enabled=cfg.capabilities.edit,
    ))
    registry.register(Tool(
        name="delete_message",
        description="Delete a message you sent.",
        parameters={"type": "object", "properties": {
            "chat_id": {"type": "string"},
            "message_id": {"type": "string"},
        }, "required": ["chat_id", "message_id"]},
        handler=lambda **a: _delete(runtime, **a), enabled=cfg.capabilities.delete,
    ))

async def _forward(runtime, from_chat_id: str = "", message_id: str = "", to_chat_id: str = "") -> str:
    if runtime and hasattr(runtime, "forward_message"):
        return await runtime.forward_message(from_chat_id, message_id, to_chat_id)
    return f"[forward_message] would forward {message_id} from {from_chat_id} to {to_chat_id}"

async def _edit(runtime, chat_id: str = "", message_id: str = "", new_text: str = "") -> str:
    if runtime and hasattr(runtime, "edit_message"):
        return await runtime.edit_message(chat_id, message_id, new_text)
    return f"[edit_message] would edit last message to: {new_text}"

async def _delete(runtime, chat_id: str = "", message_id: str = "") -> str:
    if runtime and hasattr(runtime, "delete_message"):
        return await runtime.delete_message(chat_id, message_id)
    return f"[delete_message] would delete {message_id} in {chat_id}"
