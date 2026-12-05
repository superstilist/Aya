"""Current memory: the live conversation window sent as normal OpenAI messages.

The window is limited both by count (30) and by age (1 hour by default).
It is inserted into the request's ``messages`` array so the provider sees it as
ordinary conversation. Older knowledge comes from the other memory layers
(diary embeddings, working memory, state), not from this window.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_CURRENT_MEMORY_MESSAGES = 30
DEFAULT_WINDOW_HOURS = 1.0


def prague_datetime(ts: float | None = None) -> datetime:
    """Return Europe/Prague datetime (with DST fallback when tzdata is absent)."""
    utc_dt = (
        datetime.fromtimestamp(float(ts), tz=timezone.utc)
        if ts is not None
        else datetime.now(timezone.utc)
    )
    try:
        return utc_dt.astimezone(ZoneInfo("Europe/Prague"))
    except ZoneInfoNotFoundError:

        def last_sunday(month: int) -> datetime:
            if month == 12:
                first_next = datetime(utc_dt.year + 1, 1, 1, tzinfo=timezone.utc)
            else:
                first_next = datetime(utc_dt.year, month + 1, 1, tzinfo=timezone.utc)
            last_day = first_next - timedelta(days=1)
            return last_day - timedelta(days=(last_day.weekday() + 1) % 7)

        dst_start = last_sunday(3).replace(hour=1)
        dst_end = last_sunday(10).replace(hour=1)
        is_dst = dst_start <= utc_dt < dst_end
        local_zone = timezone(
            timedelta(hours=2 if is_dst else 1),
            name="CEST" if is_dst else "CET",
        )
        return utc_dt.astimezone(local_zone)


def format_turn_time(ts: float, *, now_ts: float | None = None) -> str:
    if ts <= 0:
        return ""
    local_dt = prague_datetime(ts)
    now_dt = prague_datetime(now_ts)
    if local_dt.date() == now_dt.date():
        return f"[{local_dt:%H:%M}] "
    return f"[{local_dt:%m-%d %H:%M}] "


def _window_hours(app: Any) -> float:
    raw = (
        os.environ.get("AYA_CURRENT_MEMORY_HOURS", "").strip()
        or os.environ.get("AYA_SHORT_TERM_HOURS", "").strip()
    )
    if not raw:
        config = getattr(app.state, "config", None)
        if config is not None:
            try:
                raw = str(
                    config.get_nested("current_memory", "history_hours", default="")
                    or config.get_nested("conversation", "history_hours", default="")
                )
            except Exception:  # noqa: BLE001
                raw = ""
    try:
        value = float(raw) if raw else DEFAULT_WINDOW_HOURS
    except (TypeError, ValueError):
        value = DEFAULT_WINDOW_HOURS
    return max(0.0, value)


def _parse_ts(value: Any) -> float:
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds / 1000.0 if seconds > 1e11 else seconds
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return 0.0


def _media_url(path: str, kind: str) -> str | None:
    if not path:
        return None
    try:
        from pathlib import Path

        from aya.media import cached_visual, prepare_visual

        candidate = Path(path)
        if not candidate.is_file():
            return None
        url = cached_visual(candidate, kind=kind or "auto")
        if url:
            return url
        return prepare_visual(candidate, kind=kind or "auto").get("data_url")
    except Exception:  # noqa: BLE001
        return None


def _store_chat_items(store: Any, chat_id: int) -> list[dict[str, Any]]:
    """Map raw Telegram store messages to history entries (with timestamps)."""
    if store is None:
        return []
    try:
        chat = store.get(int(chat_id)) or {}
    except Exception:  # noqa: BLE001
        return []
    result: list[dict[str, Any]] = []
    for item in chat.get("messages") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        entry: dict[str, Any] = {
            "role": "assistant" if item.get("direction") == "outbound" else "user",
            "content": text[:1500],
            "ts": _parse_ts(item.get("at")),
        }
        if item.get("media_path"):
            entry["media_path"] = str(item.get("media_path"))
            entry["media_kind"] = str(item.get("media_kind") or "auto")
        result.append(entry)
    return result


def telegram_history_messages(
    store: Any,
    chat_id: int,
    *,
    limit: int = 12,
    include_media: bool = False,
    sender: str = "",
) -> list[dict[str, Any]]:
    """Return recent Telegram turns as normal OpenAI ``role``/``content`` messages.

    Used by the Telegram brain responder and the proactive loops so chat memory
    travels inside ``messages`` (the provider's conversation template) instead of
    being glued into a single prompt blob.
    """
    items = _store_chat_items(store, chat_id)[-max(1, int(limit)) :]
    output: list[dict[str, Any]] = []
    for item in items:
        content: Any = item["content"]
        if include_media and item.get("media_path"):
            url = _media_url(
                str(item["media_path"]), str(item.get("media_kind") or "auto")
            )
            if url:
                content = [
                    {"type": "text", "text": str(content)},
                    {"type": "image_url", "image_url": {"url": url}},
                ]
        output.append({"role": item["role"], "content": content})
    return output


def other_chats_digest(
    app: Any, chat_id: int, *, limit: int = 4
) -> list[tuple[str, str]]:
    """Newest line from each *other* private chat, as ``(name, text)`` pairs.

    This is background for the system prompt only. It is deliberately not part
    of the ``messages`` array: a user-role line from another chat reads like
    something the user said here, and models act on it.
    """
    store = getattr(app.state, "telegram_chat_store", None)
    if store is None:
        from aya.telegram_bridge import is_remote_telegram, remote_request_sync

        if is_remote_telegram():
            st, data = remote_request_sync("GET", f"/internal/context/{chat_id}", timeout=3.0)
            if st < 400 and isinstance(data.get("other_chats"), list):
                return [
                    (str(row[0]), str(row[1]))
                    for row in data["other_chats"]
                    if isinstance(row, (list, tuple)) and len(row) >= 2
                ]
        return []
    digest: list[tuple[str, str]] = []
    try:
        chats = store.list_private_chats() or []
    except Exception:  # noqa: BLE001 - the digest is best effort
        return []
    for other in chats:
        try:
            oid = int(other.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if oid == int(chat_id) or oid == 777000:
            continue
        name = str(other.get("name") or f"chat {oid}")
        recent = [
            str(item.get("text") or "").strip()
            for item in (other.get("messages") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ][-1:]
        for text in recent:
            digest.append((name, text[:300]))
    return digest[-max(1, int(limit)) :]


def _items(app: Any, context_id: str | None, source: str | None) -> list[dict[str, Any]]:
    if source == "telegram" and context_id and context_id.startswith("telegram:"):
        try:
            chat_id = int(context_id.partition(":")[2])
        except (TypeError, ValueError):
            return []
        store = getattr(app.state, "telegram_chat_store", None)
        if store is None:
            from aya.telegram_bridge import is_remote_telegram, remote_request_sync

            if is_remote_telegram():
                st, data = remote_request_sync(
                    "GET", f"/internal/context/{chat_id}", timeout=3.0
                )
                if st < 400 and isinstance(data.get("history_items"), list):
                    return list(data["history_items"])
            return []
        return _store_chat_items(store, chat_id)

    from aya.core.working_memory import WorkingMemoryManager

    wm = WorkingMemoryManager.get_instance().get()
    result: list[dict[str, Any]] = []
    for item in wm.recent_context or []:
        if not isinstance(item, dict):
            continue
        item_context = item.get("context_id")
        if context_id and item_context != context_id:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        result.append(
            {
                "role": "assistant" if item.get("role") == "assistant" else "user",
                "content": content[:4000],
                "ts": _parse_ts(item.get("timestamp")),
            }
        )
    return result


def _select_history_items(
    app: Any,
    *,
    context_id: str | None = None,
    source: str | None = None,
    current_text: str = "",
    limit: int = MAX_CURRENT_MEMORY_MESSAGES,
) -> tuple[float, list[dict[str, Any]]]:
    now = time.time()
    window = _window_hours(app)
    cutoff = now - window * 3600 if window > 0 else 0.0
    items = [
        item
        for item in _items(app, context_id, source)
        if not cutoff or (item["ts"] >= cutoff if item["ts"] else False)
    ][-max(1, int(limit)) :]

    current = str(current_text or "").strip()
    while current and items and items[-1]["role"] == "user":
        last = str(items[-1]["content"]).strip()
        if last and (last in current or current in last):
            items.pop()
        else:
            break
    return now, items


def last_history_timestamp(
    app: Any,
    *,
    context_id: str | None = None,
    source: str | None = None,
    current_text: str = "",
) -> float:
    """Return the timestamp of the most recent prior turn before ``current_text``."""
    _, items = _select_history_items(
        app, context_id=context_id, source=source, current_text=current_text
    )
    for item in reversed(items):
        ts = float(item.get("ts") or 0.0)
        if ts > 0:
            return ts
    return 0.0


def build_chat_history(
    app: Any,
    *,
    context_id: str | None = None,
    source: str | None = None,
    current_text: str = "",
    limit: int = MAX_CURRENT_MEMORY_MESSAGES,
    include_media: bool = True,
    include_timestamps: bool = False,
) -> list[dict[str, Any]]:
    """Return up to ``limit`` live turns, newest last, inside the time window."""
    now, items = _select_history_items(
        app,
        context_id=context_id,
        source=source,
        current_text=current_text,
        limit=limit,
    )

    latest_media_idx = None
    media_cluster_urls: list[tuple[str, str]] = []
    if include_media:
        candidate_idx = next(
            (i for i in range(len(items) - 1, -1, -1) if items[i].get("media_path")),
            None,
        )
        if candidate_idx is not None and (len(items) - candidate_idx) <= 4:
            latest_media_idx = candidate_idx
            # Collect a contiguous run of media turns from the same role (e.g. a
            # Telegram album of 5 photos) so follow-up turns see all of them.
            cluster_indices = [candidate_idx]
            role = items[candidate_idx].get("role")
            cursor = candidate_idx - 1
            while (
                cursor >= 0
                and len(cluster_indices) < 8
                and items[cursor].get("role") == role
                and items[cursor].get("media_path")
            ):
                cluster_indices.append(cursor)
                cursor -= 1
            cluster_indices.reverse()
            for pos, idx in enumerate(cluster_indices, start=1):
                url = _media_url(
                    str(items[idx]["media_path"]),
                    str(items[idx].get("media_kind") or "auto"),
                )
                if url:
                    note = str(items[idx].get("content") or "").strip()
                    label = f"#{pos} {note[:36]}" if note else f"#{pos}"
                    media_cluster_urls.append((label, url))
    output: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        content: Any = item["content"]
        prefix = (
            format_turn_time(float(item.get("ts") or 0.0), now_ts=now)
            if include_timestamps
            else ""
        )
        if prefix and isinstance(content, str) and not content.startswith(("[20", prefix)):
            content = prefix + content
        if index == latest_media_idx and media_cluster_urls:
            if len(media_cluster_urls) > 1:
                from aya.media.processor import combine_image_data_urls

                combined = combine_image_data_urls(media_cluster_urls)
                output_text = str(content)
                if combined:
                    content = [
                        {
                            "type": "text",
                            "text": (
                                f"{output_text}\n"
                                f"[combined contact sheet of {len(media_cluster_urls)} recent images, labeled #1..#{len(media_cluster_urls)}]"
                            ),
                        },
                        {"type": "image_url", "image_url": {"url": combined}},
                    ]
                else:
                    content = [{"type": "text", "text": output_text}] + [
                        {"type": "image_url", "image_url": {"url": url}}
                        for _, url in media_cluster_urls
                    ]
            else:
                output_text = str(content)
                content = [
                    {"type": "text", "text": output_text},
                    {"type": "image_url", "image_url": {"url": media_cluster_urls[0][1]}},
                ]
        output.append({"role": item["role"], "content": content})
    return output


# A leading ISO-8601 timestamp marks a log-style envelope, with or without a
# sender after it: "[2026-01-01T10:00:00+00:00] Andrew: art".
_SENDER_PREFIX = re.compile(r"^\[\d{4}-\d{2}-\d{2}[^\]]*\]\s*(?:[^:\n]{1,60}:\s*)?")
_ISO_PREFIX = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?\]\s*"
)
_TIME_PREFIX = re.compile(
    r"^\[(?:\d{1,2}:\d{2}|\d{2}-\d{2}\s+\d{1,2}:\d{2})\]\s*"
)
# Live Telegram batches arrive as "Andrew (15:28): text" — sender first, so the
# line does not look like a pasted log line. The sender is matched explicitly,
# because shape alone also matches prose ("Meeting (10:30): notes").
_NAME_TIME_PREFIX = re.compile(r"^(?![0-9\s])([^\n:()]{1,40})\s*\(\d{1,2}:\d{2}\):\s*")


def normalize_history_text(text: Any, *, sender: str = "") -> str:
    """Casefold and strip the envelope prefixes used for history comparisons.

    Handles every shape this codebase emits: ``[ISO] Name:``, ``[ISO]``,
    ``[HH:MM]``, ``[MM-DD HH:MM]`` and the live batch form ``Name (HH:MM):``.
    Pass ``sender`` when it is known so a bare ``"Name: text"`` line is treated
    as an envelope instead of ordinary prose.
    """
    value = str(text or "").strip()
    value = _SENDER_PREFIX.sub("", value, count=1).strip()
    value = _ISO_PREFIX.sub("", value.casefold(), count=1).strip()
    value = _TIME_PREFIX.sub("", value, count=1).strip()
    who = str(sender or "").strip().casefold()
    match = _NAME_TIME_PREFIX.match(value)
    if match and who and match.group(1).strip().casefold() == who:
        value = value[match.end() :]
    elif who and value.startswith(f"{who}: "):
        value = value[len(who) + 2 :]
    return value.casefold()


def _message_text(message: Any) -> str:
    """Flatten an OpenAI message (string or multimodal parts) to comparable text."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return normalize_history_text(content)
    if isinstance(content, list):
        return " ".join(
            normalize_history_text(part.get("text"))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


def insert_history(
    messages: list[dict[str, Any]], history: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Insert history before the final user turn of an OpenAI-style request.

    Entries already present in ``messages`` (for example because the caller sent
    its own chat memory inline) are dropped, so memory is never duplicated.
    The current turn is matched by envelope-independent text, not by literal
    comparison, because a stored turn has no timestamp while the batch does.
    """
    if not history:
        return messages
    result = list(messages or [])
    existing = [_message_text(item) for item in result]
    live_turns = [text for text in existing[-6:] if text]

    kept: list[dict[str, Any]] = []
    for item in history:
        text = _message_text(item)
        if not text:
            continue
        duplicate = any(
            text == other
            or (len(text) >= 16 and text in other)
            or (len(other) >= 16 and other in text)
            for other in existing
        )
        # Same words as the current turn, but only from the same chat: another
        # chat's line can legitimately repeat what the user says here.
        is_live_copy = (
            len(text) >= 8 and any(text in turn or turn in text for turn in live_turns)
        )
        if duplicate or is_live_copy:
            continue
        kept.append(dict(item))
        existing.append(text)
    if not kept:
        return result
    index = next(
        (
            i
            for i in range(len(result) - 1, -1, -1)
            if isinstance(result[i], dict) and result[i].get("role") == "user"
        ),
        len(result),
    )
    return result[:index] + kept + result[index:]


build_current_memory = build_chat_history

__all__ = [
    "build_chat_history",
    "build_current_memory",
    "format_turn_time",
    "insert_history",
    "last_history_timestamp",
    "normalize_history_text",
    "other_chats_digest",
    "prague_datetime",
    "telegram_history_messages",
]
