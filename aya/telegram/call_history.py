"""Persistent log of Telegram voice calls: who called whom, how long, what was said.

The log is a small, atomically written JSON file under ``data/``. It is read by
the live-call prompt builder so Aya remembers previous calls even when the chat
store or the diary index is unavailable, and by ``telegram_call op=status``.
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
DEFAULT_CALL_LOG = _PROJECT_ROOT / "data" / "telegram_calls.json"

_MAX_CALLS = 200
_MAX_TURNS = 400
_DEFAULT_STORE: "CallHistoryStore | None" = None
_DEFAULT_LOCK = threading.RLock()


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(
        dir=path.parent, prefix="tmp_telegram_calls_", suffix=".json"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


class CallHistoryStore:
    """Keep a bounded list of voice-call records in one versioned JSON file."""

    def __init__(self, path: str | Path = DEFAULT_CALL_LOG) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- storage
    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "calls": []}
        if not isinstance(raw, dict):
            return {"version": 1, "calls": []}
        calls = raw.get("calls")
        if not isinstance(calls, list):
            calls = []
        raw["calls"] = [row for row in calls if isinstance(row, dict)]
        return raw

    def _write(self, data: dict[str, Any]) -> None:
        _atomic_write(self.path, data)

    # ------------------------------------------------------------------ writes
    def start(
        self,
        call_id: int,
        user_id: int,
        *,
        name: str = "",
        username: str = "",
        is_outgoing: bool = False,
        started_at: float | None = None,
    ) -> dict[str, Any]:
        """Record that a call has been set up; returns the stored row."""
        now = float(started_at or time.time())
        with self._lock:
            data = self._read()
            calls = data["calls"]
            for row in calls:
                if int(row.get("call_id") or 0) == int(call_id):
                    row.update(
                        {
                            "user_id": int(user_id),
                            "name": name or row.get("name") or "",
                            "username": username or row.get("username") or "",
                            "direction": "out" if is_outgoing else "in",
                        }
                    )
                    if not row.get("started_at"):
                        row["started_at"] = now
                    self._write(data)
                    return dict(row)
            row = {
                "call_id": int(call_id),
                "user_id": int(user_id),
                "name": str(name or ""),
                "username": str(username or ""),
                "direction": "out" if is_outgoing else "in",
                "started_at": now,
                "ended_at": 0.0,
                "duration": 0.0,
                "reason": "",
                "turns": [],
                "summary": "",
            }
            calls.append(row)
            data["calls"] = calls[-_MAX_CALLS:]
            self._write(data)
            return dict(row)

    def finish(
        self,
        call_id: int,
        *,
        reason: str = "",
        ended_at: float | None = None,
        transcript: list[dict[str, Any]] | None = None,
        summary: str = "",
    ) -> dict[str, Any] | None:
        """Close a call record with its transcript and computed duration."""
        now = float(ended_at or time.time())
        with self._lock:
            data = self._read()
            target: dict[str, Any] | None = None
            for row in data["calls"]:
                if int(row.get("call_id") or 0) == int(call_id):
                    target = row
                    break
            if target is None:
                return None
            started = float(target.get("started_at") or now)
            target["ended_at"] = now
            target["duration"] = max(0.0, now - started)
            target["reason"] = str(reason or target.get("reason") or "")
            if transcript is not None:
                target["turns"] = [
                    dict(turn) for turn in transcript[-_MAX_TURNS:] if isinstance(turn, dict)
                ]
            if summary:
                target["summary"] = str(summary)[:2000]
            self._write(data)
            return dict(target)

    def append_turn(
        self,
        call_id: int,
        role: str,
        text: str,
        *,
        at: float | None = None,
    ) -> None:
        """Add one spoken turn to an in-progress call (best effort)."""
        clean = str(text or "").strip()
        if not clean:
            return
        with self._lock:
            data = self._read()
            for row in data["calls"]:
                if int(row.get("call_id") or 0) != int(call_id):
                    continue
                turns = list(row.get("turns") or [])
                turns.append(
                    {
                        "role": "aya" if role == "aya" else "user",
                        "text": clean[:2000],
                        "at": float(at or time.time()),
                    }
                )
                row["turns"] = turns[-_MAX_TURNS:]
                self._write(data)
                return

    # ------------------------------------------------------------------ reads
    def get(self, call_id: int) -> dict[str, Any] | None:
        with self._lock:
            for row in self._read()["calls"]:
                if int(row.get("call_id") or 0) == int(call_id):
                    return dict(row)
            return None

    def recent(self, limit: int = 5) -> list[dict[str, Any]]:
        with self._lock:
            calls = self._read()["calls"]
        return [dict(row) for row in calls[-max(1, int(limit)) :]]

    def active(self) -> list[dict[str, Any]]:
        """Calls that were started but never closed."""
        with self._lock:
            calls = self._read()["calls"]
        return [dict(row) for row in calls if not float(row.get("ended_at") or 0)]


def get_default_call_history() -> CallHistoryStore:
    """Return the process-wide call log shared by the bridge and the tools."""
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = CallHistoryStore()
        return _DEFAULT_STORE


def configure_default_call_history(store: CallHistoryStore | None) -> None:
    """Replace the process-wide call log (used by tests)."""
    global _DEFAULT_STORE
    with _DEFAULT_LOCK:
        _DEFAULT_STORE = store


__all__ = [
    "CallHistoryStore",
    "DEFAULT_CALL_LOG",
    "configure_default_call_history",
    "get_default_call_history",
]
