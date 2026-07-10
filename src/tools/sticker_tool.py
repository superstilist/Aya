"""
Aya #sticker tools
Save, describe, and send stickers Needs vision to describe.
Degrades gracefully when vision/stickers are disabled.
"""

import logging
import json
from pathlib import Path
from typing import Dict, Any

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.sticker")

GALLERY = Path("data/stickers")

def register(registry, **kwargs):
    cfg = get_config()
    if not cfg.capabilities.use_stickers:
        return
    GALLERY.mkdir(parents=True, exist_ok=True)
    registry.register(Tool(
        name="save_sticker",
        description="Save a sticker you received so you can send it later. Give it a short label.",
        parameters={"type": "object", "properties": {
            "label": {"type": "string", "description": "Short label, e.g. 'happy cat'"},
            "file_id": {"type": "string", "description": "Telegram file_id of the sticker"},
        }, "required": ["label"]},
        handler=_save, enabled=True,
    ))
    registry.register(Tool(
        name="send_sticker",
        description="Send a previously saved sticker by its label.",
        parameters={"type": "object", "properties": {
            "label": {"type": "string", "description": "Label of a saved sticker"},
        }, "required": ["label"]},
        handler=_send, enabled=True,
    ))
    registry.register(Tool(
        name="list_stickers",
        description="List your saved stickers with their labels.",
        parameters={"type": "object", "properties": {}},
        handler=_list, enabled=True,
    ))

async def _save(label: str = "sticker", file_id: str = "") -> str:
    if not file_id:
        return "[save_sticker] no file_id provided."
    record = {"label": label, "file_id": file_id}
    (GALLERY / f"{label}.json").write_text(json.dumps(record), encoding="utf-8")
    return f"[save_sticker] saved '{label}'"

async def _send(label: str = "") -> str:
    path = GALLERY / f"{label}.json"
    if not path.exists():
        return f"[send_sticker] no sticker labelled '{label}'."
    return f"[send_sticker] {path.read_text(encoding='utf-8')}"

async def _list() -> str:
    files = list(GALLERY.glob("*.json"))
    if not files:
        return "[list_stickers] no stickers saved yet."
    labels = [f.stem for f in files]
    return "[list_stickers] " + ", ".join(labels)
