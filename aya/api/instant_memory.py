"""Instant memory: the last N Telegram turns as a normal OpenAI chat template.

The window is bounded by message count and a conservative token estimate, then
can be persisted as the plain ``messages`` array a provider expects. This is the
"instant" layer: immediate chat context, not diary/working memory.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from aya.api.history import _store_chat_items, telegram_history_messages

DEFAULT_MAX_MESSAGES = 60
DEFAULT_MAX_TOKENS = 140_000

_DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "instant_memory"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def get_limits(config_mgr: Any = None) -> dict[str, int]:
    """Resolve ``max_messages`` / ``max_tokens`` from env then config."""
    limits = {
        "max_messages": _env_int(
            "AYA_INSTANT_MEMORY_MESSAGES", DEFAULT_MAX_MESSAGES
        ),
        "max_tokens": _env_int(
            "AYA_INSTANT_MEMORY_MAX_TOKENS", DEFAULT_MAX_TOKENS
        ),
    }
    if config_mgr is not None:
        for key in list(limits):
            try:
                limits[key] = max(
                    1,
                    int(
                        config_mgr.get_nested(
                            "instant_memory", key, default=limits[key]
                        )
                    ),
                )
            except (TypeError, ValueError):
                pass
    return limits


def content_text(content: Any) -> str:
    """Flatten an OpenAI message content (string or multimodal parts) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text") or "").strip()
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


def estimate_tokens(content: Any) -> int:
    """Conservative BPE-style token estimate without a tokenizer dependency.

    Latin text is roughly one token per four characters, Cyrillic/CJK closer to
    one per two; a small word term covers punctuation and short tokens.
    """
    value = content_text(content)
    if not value:
        return 0
    chars = len(value)
    words = len(value.split())
    cyrillic = sum(1 for ch in value if "Ѐ" <= ch <= "ӿ")
    cjk = sum(
        1
        for ch in value
        if "぀" <= ch <= "ヿ" or "一" <= ch <= "鿿"
    )
    other = max(0, chars - cyrillic - cjk)
    return max(1, int(other / 4 + (cyrillic + cjk) / 2 + words / 5))


def message_tokens(message: dict[str, Any]) -> int:
    """Token cost of one chat message, including role/JSON overhead."""
    return estimate_tokens(message.get("content")) + 4


def trim_messages_to_token_budget(
    messages: list[dict[str, Any]], max_tokens: int
) -> tuple[list[dict[str, Any]], int]:
    """Keep the newest messages that fit ``max_tokens``; return (kept, dropped)."""
    items = list(messages or [])
    budget = max(1, int(max_tokens))
    kept: list[dict[str, Any]] = []
    total = 0
    for message in reversed(items):
        cost = message_tokens(message)
        if kept and total + cost > budget:
            break
        kept.append(message)
        total += cost
    kept.reverse()
    return kept, len(items) - len(kept)


def render_instant_memory(
    store: Any,
    chat_id: int,
    *,
    config_mgr: Any = None,
    max_messages: int | None = None,
    max_tokens: int | None = None,
    include_media: bool = False,
    save: bool = True,
    data_dir: Any = None,
) -> dict[str, Any]:
    """Render the last messages of a Telegram chat as an OpenAI template."""
    limits = get_limits(config_mgr)
    limit = max(1, int(max_messages or limits["max_messages"]))
    budget = max(1, int(max_tokens or limits["max_tokens"]))
    messages = telegram_history_messages(
        store, chat_id, limit=limit, include_media=include_media
    )
    kept, _dropped_by_tokens = trim_messages_to_token_budget(messages, budget)
    available = max(len(messages), len(_store_chat_items(store, int(chat_id))))
    data: dict[str, Any] = {
        "chat_id": int(chat_id),
        "source": "telegram",
        "max_messages": limit,
        "max_tokens": budget,
        "estimated_tokens": sum(message_tokens(item) for item in kept),
        "count": len(kept),
        "dropped": max(0, available - len(kept)),
        "messages": kept,
        "saved": False,
    }
    if save:
        data["saved"] = str(
            save_instant_memory(data, data_dir=data_dir)
        )
    return data


def instant_memory_messages(
    store: Any,
    chat_id: int,
    *,
    config_mgr: Any = None,
    max_messages: int | None = None,
    max_tokens: int | None = None,
    include_media: bool = False,
    save: bool = False,
    data_dir: Any = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper returning only the ``messages`` array."""
    return render_instant_memory(
        store,
        chat_id,
        config_mgr=config_mgr,
        max_messages=max_messages,
        max_tokens=max_tokens,
        include_media=include_media,
        save=save,
        data_dir=data_dir,
    )["messages"]


def instant_memory_path(chat_id: int, *, data_dir: Any = None) -> Path:
    base = Path(data_dir) if data_dir is not None else _DATA_DIR
    return base / f"telegram_{int(chat_id)}.json"


def save_instant_memory(
    data: dict[str, Any], *, data_dir: Any = None, chat_id: int | None = None
) -> Path:
    """Persist the template as plain OpenAI-style JSON (atomic replace)."""
    target = int(data.get("chat_id") if chat_id is None else chat_id)
    path = instant_memory_path(target, data_dir=data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(data)
    payload["chat_id"] = target
    fd, temp_path = tempfile.mkstemp(
        dir=path.parent, prefix="tmp_instant_memory_", suffix=".json"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return path


def load_instant_memory(chat_id: int, *, data_dir: Any = None) -> dict[str, Any] | None:
    path = instant_memory_path(chat_id, data_dir=data_dir)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def clear_instant_memory(chat_id: int, *, data_dir: Any = None) -> bool:
    try:
        instant_memory_path(chat_id, data_dir=data_dir).unlink()
        return True
    except OSError:
        return False


__all__ = [
    "DEFAULT_MAX_MESSAGES",
    "DEFAULT_MAX_TOKENS",
    "clear_instant_memory",
    "content_text",
    "estimate_tokens",
    "get_limits",
    "instant_memory_messages",
    "instant_memory_path",
    "load_instant_memory",
    "message_tokens",
    "render_instant_memory",
    "save_instant_memory",
    "trim_messages_to_token_budget",
]
