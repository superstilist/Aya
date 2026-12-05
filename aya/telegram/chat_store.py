"""Persistent metadata and recent conversation snippets for Telegram chats."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CHAT_STORE = _PROJECT_ROOT / "data" / "telegram_chats.json"
_MAX_MESSAGES = 100
_DEFAULT_STORE: TelegramChatStore | None = None  # type: ignore[name-defined]
_DEFAULT_STORE_LOCK = threading.RLock()


_MEDIA_MARKERS = (
    "[photo",
    "[image",
    "[voice",
    "[video",
    "[gif",
    "[sticker",
    "[animated sticker",
)


def _has_media_marker(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _MEDIA_MARKERS)


class TelegramChatStore:
    """Keep the known Telegram chats in one versioned, atomically written file."""

    def __init__(self, path: str | Path = DEFAULT_CHAT_STORE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data = self._read()
        self._migrate_media_notes()
        if self._data.get("_migrated"):
            self._data.pop("_migrated", None)
            self._write()

    def _migrate_media_notes(self) -> None:
        """Build the media-note index for chats saved before it existed."""
        for chat in self._data.get("chats", {}).values():
            if not isinstance(chat, dict) or chat.get("media_notes"):
                continue
            notes = [
                str(item.get("text") or "")[:600]
                for item in (chat.get("messages") or [])
                if isinstance(item, dict) and _has_media_marker(str(item.get("text") or ""))
            ]
            if notes:
                chat["media_notes"] = notes[-30:]
                self._write()

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 2, "chats": {}}
        except json.JSONDecodeError:
            return {"version": 2, "chats": {}}
        except OSError:
            raw = {}
        if isinstance(raw, dict) and raw.get("version") == 2:
            chats = raw.get("chats")
            return {"version": 2, "chats": chats if isinstance(chats, dict) else {}}
        if isinstance(raw, dict) and raw.get("version") == 1:
            legacy_chats = raw.get("chats")
            if isinstance(legacy_chats, dict):
                raw = legacy_chats

        chats: dict[str, Any] = {}
        if isinstance(raw, dict):
            for key, old in raw.items():
                if not isinstance(old, dict):
                    continue
                try:
                    chat_id = int(old.get("id", key))
                except (TypeError, ValueError):
                    continue
                chats[str(chat_id)] = {
                    "chat_id": chat_id,
                    "name": str(old.get("name") or old.get("title") or ""),
                    "type": self._normalize_type(old.get("type")),
                    "last_inbound": None,
                    "last_outbound": None,
                    "last_proactive_at": float(old.get("last_proactive_at", 0) or 0),
                    "last_interaction_at": float(old.get("last_seen_at", 0) or 0),
                    "messages": [],
                }
        return {"version": 2, "chats": chats, "_migrated": True}

    @staticmethod
    def _normalize_type(value: Any) -> str:
        value = str(value or "")
        if value in {"private", "chatTypePrivate"}:
            return "private"
        if value in {"group", "supergroup", "chatTypeBasicGroup", "chatTypeSupergroup"}:
            return "group"
        if value in {"chatTypeSecret"}:
            return "secret"
        return value

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_telegram_chats_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    def list_private_chats(self) -> list[dict[str, Any]]:
        with self._lock:
            refreshed = self._read()
            self._data = {"version": 2, "chats": refreshed.get("chats", {})}
            return [
                dict(value, chat_id=int(value.get("chat_id", key)))
                for key, value in self._data["chats"].items()
                if isinstance(value, dict) and value.get("type") == "private"
            ]

    def get(self, chat_id: int | str) -> dict[str, Any] | None:
        with self._lock:
            # Telegram and the API may run in separate processes. Refresh so the
            # API prompt sees messages written by the Telegram process moments ago.
            refreshed = self._read()
            self._data = {"version": 2, "chats": refreshed.get("chats", {})}
            value = self._data["chats"].get(str(int(chat_id)))
            return dict(value) if isinstance(value, dict) else None

    def exclude_chat(self, chat_id: int) -> None:
        with self._lock:
            if self._data["chats"].pop(str(int(chat_id)), None) is not None:
                self._write()

    def upsert_chat(
        self,
        chat_id: int,
        name: str,
        chat_type: str,
        *,
        last_interaction_at: float | None = None,
        user_id: int = 0,
        username: str = "",
    ) -> None:
        normalized_type = self._normalize_type(chat_type)
        if normalized_type not in {"private", "group"}:
            return
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].setdefault(
                key, self._new_chat(chat_id, normalized_type)
            )
            chat["chat_id"] = int(chat_id)
            if name:
                chat["name"] = str(name)
            chat["type"] = normalized_type
            if last_interaction_at is not None:
                chat["last_interaction_at"] = float(last_interaction_at)
            self._apply_peer(chat, user_id, username)
            self._write()

    @staticmethod
    def _new_chat(chat_id: int, chat_type: str = "private") -> dict[str, Any]:
        return {
            "chat_id": int(chat_id),
            "name": "",
            "type": chat_type,
            "user_id": 0,
            "username": "",
            "last_inbound": None,
            "last_outbound": None,
            "last_proactive_at": 0.0,
            "last_proactive_attempt_at": 0.0,
            "proactive_backoff_until": 0.0,
            "last_manual_outreach_at": 0.0,
            "manual_outreach_day": "",
            "manual_outreach_count": 0,
            "last_interaction_at": 0.0,
            "messages": [],
        }

    @staticmethod
    def _apply_peer(chat: dict[str, Any], user_id: int, username: str) -> None:
        if user_id:
            chat["user_id"] = int(user_id)
        if username:
            chat["username"] = str(username).lstrip("@").lower()

    def record_message(
        self,
        chat_id: int,
        name: str,
        direction: str,
        text: str,
        *,
        timestamp: float | None = None,
        message_id: int = 0,
        proactive: bool = False,
        user_id: int = 0,
        username: str = "",
        reply_to_id: int = 0,
        forward_from_chat_id: int = 0,
        forward_sender: str = "",
        is_forwarded: bool = False,
    ) -> None:
        if direction not in {"inbound", "outbound"}:
            return
        timestamp = float(timestamp or time.time())
        clean_text = str(text or "").strip()
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].setdefault(key, self._new_chat(chat_id))
            if name:
                chat["name"] = str(name)
            chat["type"] = "private"
            self._apply_peer(chat, user_id, username)
            message = {
                "id": int(message_id or 0),
                "direction": direction,
                "text": clean_text[:2000],
                "at": timestamp,
                "proactive": bool(proactive),
            }
            if reply_to_id:
                message["reply_to_id"] = int(reply_to_id)
            if is_forwarded:
                message["is_forwarded"] = True
                message["forward_from_chat_id"] = int(forward_from_chat_id or 0)
                if forward_sender:
                    message["forward_sender"] = str(forward_sender)
            messages = list(chat.get("messages") or [])
            if message_id and any(
                int(item.get("id", 0) or 0) == message_id for item in messages
            ):
                if proactive:
                    updated = False
                    for item in messages:
                        if int(item.get("id", 0) or 0) == message_id and not item.get("proactive"):
                            item["proactive"] = True
                            updated = True
                    if updated or timestamp > float(chat.get("last_proactive_at", 0) or 0):
                        chat["messages"] = messages
                        chat["last_proactive_at"] = max(
                            float(chat.get("last_proactive_at", 0) or 0), timestamp
                        )
                        self._write()
                return
            messages.append(message)
            chat["messages"] = messages[-_MAX_MESSAGES:]
            if _has_media_marker(clean_text):
                notes = chat.setdefault("media_notes", [])
                if clean_text[:600] not in notes:
                    notes.append(clean_text[:600])
                chat["media_notes"] = notes[-30:]
            chat["last_inbound" if direction == "inbound" else "last_outbound"] = message
            chat["last_interaction_at"] = timestamp
            if proactive:
                chat["last_proactive_at"] = timestamp
            self._write()

    def update_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        media_path: str | None = None,
        media_kind: str | None = None,
    ) -> None:
        """Replace the stored text (and optional media reference) once ready."""
        with self._lock:
            chat = self._data["chats"].get(str(int(chat_id)))
            if not isinstance(chat, dict):
                return
            for message in chat.get("messages") or []:
                if int(message.get("id") or 0) == int(message_id):
                    text = str(text or "")[:2000]
                    message["text"] = text
                    if media_path:
                        message["media_path"] = str(media_path)
                        if media_kind:
                            message["media_kind"] = str(media_kind)
                    if _has_media_marker(text):
                        notes = chat.setdefault("media_notes", [])
                        if text[:600] not in notes:
                            notes.append(text[:600])
                        chat["media_notes"] = notes[-30:]
                    self._write()
                    return

    def record_reaction(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        reaction: str,
        *,
        timestamp: float | None = None,
        on_own_message: bool = False,
    ) -> None:
        """Remember that someone reacted to a message in this chat."""
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].setdefault(key, self._new_chat(chat_id))
            events = list(chat.get("reactions") or [])
            events.append(
                {
                    "message_id": int(message_id or 0),
                    "user_id": int(user_id or 0),
                    "reaction": str(reaction or "")[:80],
                    "at": float(timestamp or time.time()),
                    "on_own_message": bool(on_own_message),
                }
            )
            chat["reactions"] = events[-50:]
            self._write()

    def note_proactive_attempt(self, chat_id: int, *, timestamp: float | None = None) -> None:
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].get(key)
            if not isinstance(chat, dict):
                return
            chat["last_proactive_attempt_at"] = float(timestamp or time.time())
            self._write()

    def note_proactive_failure(self, chat_id: int, backoff_until: float) -> None:
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].get(key)
            if not isinstance(chat, dict):
                return
            chat["proactive_backoff_until"] = float(backoff_until)
            self._write()

    def manual_outreach_allowed(
        self,
        chat_id: int,
        *,
        daily_limit: int = 6,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Enforce the per-chat daily cap for manual outreach."""
        ts = float(now or time.time())
        with self._lock:
            chat = self._data["chats"].get(str(int(chat_id)))
            if not isinstance(chat, dict):
                return False, "unknown chat"
            day = time.strftime("%Y-%m-%d", time.localtime(ts))
            count = int(chat.get("manual_outreach_count", 0) or 0)
            if str(chat.get("manual_outreach_day") or "") != day:
                count = 0
            if count >= max(1, int(daily_limit)):
                return False, f"daily manual outreach limit reached ({daily_limit})"
            return True, ""

    def note_manual_outreach(self, chat_id: int, *, timestamp: float | None = None) -> None:
        ts = float(timestamp or time.time())
        with self._lock:
            key = str(int(chat_id))
            chat = self._data["chats"].get(key)
            if not isinstance(chat, dict):
                chat = self._new_chat(chat_id)
                self._data["chats"][key] = chat
            day = time.strftime("%Y-%m-%d", time.localtime(ts))
            if str(chat.get("manual_outreach_day") or "") != day:
                chat["manual_outreach_day"] = day
                chat["manual_outreach_count"] = 0
            chat["manual_outreach_count"] = int(chat.get("manual_outreach_count", 0) or 0) + 1
            chat["last_manual_outreach_at"] = ts
            self._write()

    def backfill(self, client: Any, my_id: int, *, pages: int = 1000, page_size: int = 100) -> None:
        """Load already-known private chats from TDLib, including message history."""
        if not hasattr(client, "get_chats") or not hasattr(client, "get_chat_info"):
            return
        try:
            seen_ids: set[int] = set()
            for _ in range(max(1, pages)):
                loaded = client.load_chats(page_size)
                chat_ids = client.get_chats(page_size)
                for chat_id in chat_ids:
                    if int(chat_id) in seen_ids:
                        continue
                    seen_ids.add(int(chat_id))
                    try:
                        info = client.get_chat_info(chat_id)
                    except Exception:
                        continue
                    chat_type = str((info.get("type") or {}).get("@type", ""))
                    if chat_type != "chatTypePrivate":
                        continue
                    private_peer = int(((info.get("type") or {}).get("user_id")) or 0)
                    if private_peer == int(my_id):
                        self.exclude_chat(int(chat_id))
                        continue
                    latest = info.get("last_message") or {}
                    title = str(info.get("title") or "")
                    self.upsert_chat(
                        int(chat_id),
                        title,
                        "private",
                        user_id=private_peer,
                    )
                    history_rows: list[dict[str, Any]] = []
                    get_history = getattr(client, "get_chat_history", None)
                    if callable(get_history):
                        try:
                            history_rows = list(get_history(int(chat_id), limit=page_size) or [])
                        except Exception:  # noqa: BLE001
                            history_rows = []
                    if not history_rows and latest:
                        history_rows = [latest]
                    for message in reversed(history_rows):
                        if not isinstance(message, dict):
                            continue
                        text = self._message_text(message)
                        if not text:
                            text = "[media]" if message.get("content") else ""
                        if not text:
                            continue
                        self.record_message(
                            int(chat_id),
                            title,
                            "outbound" if message.get("is_outgoing") else "inbound",
                            text,
                            timestamp=float(message.get("date", 0) or time.time()),
                            message_id=int(message.get("id", 0) or 0),
                            user_id=private_peer,
                        )
                if not loaded:
                    break
        except Exception:
            return

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        content = message.get("content") or {}
        if content.get("@type") == "messageText":
            return str(((content.get("text") or {}).get("text")) or "").strip()
        return str(((content.get("caption") or {}).get("text")) or "").strip()


def get_default_chat_store() -> TelegramChatStore:
    """Return the process-wide chat store shared by API and Telegram threads."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = TelegramChatStore()
        return _DEFAULT_STORE


__all__ = ["DEFAULT_CHAT_STORE", "TelegramChatStore", "get_default_chat_store"]
