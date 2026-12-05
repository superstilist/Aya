"""Append-only audit log for Aya's Telegram actions.

Every control action (delete/edit/forward/react/pin/user_card/...) lands here
with an id, actor and enough context to answer "who did what" afterwards.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_AUDIT_PATH = _PROJECT_ROOT / "data" / "telegram_audit.jsonl"
_LOCK = threading.RLock()


def _append(path: Path, row: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    entry_id = uuid.uuid4().hex[:16]
    record = {
        "id": entry_id,
        "at": time.time(),
        "action": "",
        "actor": "",
        "chat_id": 0,
        **row,
    }
    line = json.dumps(record, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(line + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return entry_id


def log_action(
    action: str,
    *,
    actor: str = "",
    chat_id: int | str = 0,
    detail: dict[str, Any] | None = None,
    path: str | Path | None = None,
) -> str:
    """Record one action and return its audit id."""
    target = Path(path) if path is not None else DEFAULT_AUDIT_PATH
    with _LOCK:
        return _append(target, {"action": action, "actor": actor, "chat_id": chat_id, "detail": detail or {}})


def recent(
    limit: int = 50,
    *,
    action: str = "",
    chat_id: int | str = 0,
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read the newest audit rows (oldest-first within the returned slice)."""
    file_path = Path(path) if path is not None else DEFAULT_AUDIT_PATH
    if not file_path.exists():
        return []
    with _LOCK:
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
    rows: list[dict[str, Any]] = []
    for line in lines[-max(500, limit * 4) :]:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if action and row.get("action") != action:
            continue
        if chat_id and int(row.get("chat_id", 0) or 0) != int(chat_id):
            continue
        rows.append(row)
    return rows[-max(0, int(limit)) :]


def stats(*, path: str | Path | None = None) -> dict[str, Any]:
    """Counts per action over the whole log."""
    counts: dict[str, int] = {}
    total = 0
    file_path = Path(path) if path is not None else DEFAULT_AUDIT_PATH
    if not file_path.exists():
        return {"total": 0, "actions": {}}
    with _LOCK:
        try:
            lines = file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        name = str(row.get("action") or "")
        counts[name] = counts.get(name, 0) + 1
        total += 1
    return {"total": total, "actions": dict(sorted(counts.items()))}


__all__ = [
    "DEFAULT_AUDIT_PATH",
    "log_action",
    "recent",
    "stats",
]
