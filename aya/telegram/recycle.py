"""Recycle bin for Telegram messages Aya deletes.

Deletion is irreversible on Telegram's side, so every deleted message is kept
here (text + media path) for a short window and can be resent by ``restore``.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RECYCLE_PATH = _PROJECT_ROOT / "data" / "telegram_recycle.json"
_LOCK = threading.RLock()
_DEFAULT_TTL_SECONDS = 30 * 60.0


class RecycleBin:
    def __init__(
        self,
        path: str | Path = DEFAULT_RECYCLE_PATH,
        *,
        ttl_seconds: float = _DEFAULT_TTL_SECONDS,
    ) -> None:
        self.path = Path(path)
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._lock = threading.RLock()

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "items": []}
        except (json.JSONDecodeError, OSError):
            return {"version": 1, "items": []}
        if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
            return {"version": 1, "items": []}
        return raw

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_telegram_recycle_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass

    def add(self, chat_id: int | str, messages: list[dict[str, Any]]) -> int:
        """Snapshot messages before they are deleted; returns stored count."""
        rows = [row for row in messages if isinstance(row, dict) and int(row.get("id") or 0) > 0]
        if not rows:
            return 0
        now = time.time()
        with self._lock:
            data = self._read()
            items = [item for item in data["items"] if now - float(item.get("deleted_at") or 0) < self.ttl_seconds]
            for row in rows:
                content = row.get("content") or {}
                text = ""
                if isinstance(content, dict):
                    text = str((content.get("text") or {}).get("text") or "") or str(
                        (content.get("caption") or {}).get("text") or ""
                    )
                sender = row.get("sender_id")
                if isinstance(sender, dict):
                    author_id = int(sender.get("user_id") or sender.get("chat_id") or 0)
                else:
                    author_id = int(row.get("author_id") or 0)
                items.append(
                    {
                        "chat_id": int(chat_id),
                        "message_id": int(row.get("id") or 0),
                        "is_outgoing": bool(row.get("is_outgoing")),
                        "author_id": author_id,
                        "text": text[:4000],
                        "raw": row,
                        "deleted_at": now,
                    }
                )
            self._write({"version": 1, "items": items[-200:]})
            return len(rows)

    def list(self, *, chat_id: int | str = 0, limit: int = 50) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            data = self._read()
            items = [
                item for item in data["items"]
                if now - float(item.get("deleted_at") or 0) < self.ttl_seconds
            ]
            if chat_id:
                items = [item for item in items if int(item.get("chat_id") or 0) == int(chat_id)]
            return items[-max(0, int(limit)) :]

    def pop(self, chat_id: int | str, message_ids: list[int] | None = None) -> list[dict[str, Any]]:
        ids = {int(mid) for mid in (message_ids or []) if int(mid or 0) > 0}
        now = time.time()
        with self._lock:
            data = self._read()
            kept: list[dict[str, Any]] = []
            taken: list[dict[str, Any]] = []
            for item in data["items"]:
                expired = now - float(item.get("deleted_at") or 0) >= self.ttl_seconds
                matches = (
                    not expired
                    and int(item.get("chat_id") or 0) == int(chat_id)
                    and (not ids or int(item.get("message_id") or 0) in ids)
                )
                if matches:
                    taken.append(item)
                else:
                    kept.append(item)
            if taken:
                self._write({"version": 1, "items": kept})
            return taken


_DEFAULT_BIN: RecycleBin | None = None
_DEFAULT_LOCK = threading.RLock()


def get_default_recycle_bin() -> RecycleBin:
    global _DEFAULT_BIN
    with _DEFAULT_LOCK:
        if _DEFAULT_BIN is None:
            _DEFAULT_BIN = RecycleBin()
        return _DEFAULT_BIN


def configure_default_recycle_bin(bin_: RecycleBin | None) -> None:
    global _DEFAULT_BIN
    with _DEFAULT_LOCK:
        _DEFAULT_BIN = bin_


__all__ = [
    "DEFAULT_RECYCLE_PATH",
    "RecycleBin",
    "configure_default_recycle_bin",
    "get_default_recycle_bin",
]
