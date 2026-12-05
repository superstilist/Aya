"""Persistent one-shot timers Aya can schedule for herself.

A timer is a plain JSON record: text, target chat and fire time. The API
background loop hands due timers to the Telegram proactive queue, where they
are delivered like any other proactive message but bypass the "proactive
disabled" gate -- a scheduled commitment should still be kept.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TIMERS_PATH = _PROJECT_ROOT / "data" / "working" / "timers.json"

MAX_TIMERS = 64
MAX_AHEAD_SECONDS = 7 * 24 * 3600.0


@dataclass
class Timer:
    """One scheduled future action."""

    id: str
    text: str
    chat_id: int
    fire_at: float
    created_at: float
    source: str = "tool"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "chat_id": int(self.chat_id),
            "fire_at": float(self.fire_at),
            "created_at": float(self.created_at),
            "source": str(self.source or "tool"),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Timer":
        return cls(
            id=str(raw.get("id") or ""),
            text=str(raw.get("text") or ""),
            chat_id=int(raw.get("chat_id") or 0),
            fire_at=float(raw.get("fire_at") or 0.0),
            created_at=float(raw.get("created_at") or 0.0),
            source=str(raw.get("source") or "tool"),
        )


class TimerStore:
    """Small, thread-safe, atomically written collection of timers."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_TIMERS_PATH
        self._lock = threading.RLock()
        self._timers: list[Timer] = []
        self._read()

    # ------------------------------------------------------------ persistence
    def _read(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        items = raw.get("timers") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return
        timers: list[Timer] = []
        for item in items:
            if isinstance(item, dict) and item.get("id"):
                timers.append(Timer.from_dict(item))
        self._timers = sorted(timers, key=lambda row: row.fire_at)

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "timers": [row.to_dict() for row in self._timers]},
            ensure_ascii=False,
            indent=2,
        )
        fd, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_timers_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(temp_path, self.path)
        except BaseException:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise

    # ---------------------------------------------------------------- queries
    def list(self) -> list[Timer]:
        with self._lock:
            return list(self._timers)

    def due(self, now: float | None = None) -> list[Timer]:
        ts = float(now if now is not None else time.time())
        with self._lock:
            return [row for row in self._timers if row.fire_at <= ts]

    # --------------------------------------------------------------- mutation
    def add(
        self,
        *,
        text: str,
        chat_id: int,
        fire_at: float,
        source: str = "tool",
    ) -> Timer:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("timer text is required")
        delay = float(fire_at) - time.time()
        if delay < 1.0:
            raise ValueError("timer must fire at least 1 second in the future")
        if delay > MAX_AHEAD_SECONDS:
            raise ValueError("timer cannot be more than 7 days ahead")
        with self._lock:
            if len(self._timers) >= MAX_TIMERS:
                raise ValueError(f"too many timers (max {MAX_TIMERS})")
            timer = Timer(
                id=secrets.token_hex(6),
                text=clean[:2000],
                chat_id=int(chat_id),
                fire_at=float(fire_at),
                created_at=time.time(),
                source=str(source or "tool"),
            )
            self._timers.append(timer)
            self._timers.sort(key=lambda row: row.fire_at)
            self._write()
            return timer

    def remove(self, timer_id: str) -> bool:
        with self._lock:
            before = len(self._timers)
            self._timers = [
                row for row in self._timers if row.id != str(timer_id or "")
            ]
            if len(self._timers) == before:
                return False
            self._write()
            return True

    def cancel(self, timer_id: str) -> bool:
        """Alias used by the tool layer."""
        return self.remove(timer_id)


_DEFAULT_STORE: TimerStore | None = None
_DEFAULT_STORE_LOCK = threading.RLock()


def get_default_timer_store() -> TimerStore:
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = TimerStore()
        return _DEFAULT_STORE


def configure_default_timer_store(store: TimerStore | None) -> None:
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        _DEFAULT_STORE = store


__all__ = [
    "MAX_AHEAD_SECONDS",
    "MAX_TIMERS",
    "Timer",
    "TimerStore",
    "configure_default_timer_store",
    "get_default_timer_store",
]
