"""Working memory for Aya state (tasks, goals, user nickname, recent context)."""

from __future__ import annotations

import os
import json
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field

_DIR = Path(__file__).parent.parent.parent / "data" / "working"
_FILE = _DIR / "working_memory.json"
_LOCK = threading.RLock()


class WorkingMemory(BaseModel):
    user_nickname: str | None = Field(default="")
    known_nicknames: list[str] = Field(default_factory=list)
    tasks: list[str] = Field(default_factory=list)
    current_goals: list[str] = Field(default_factory=list)
    recent_context: list[dict[str, Any]] = Field(default_factory=list)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    user_location: str | None = Field(default=None)
    last_updated: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def save(self) -> None:
        with _LOCK:
            _DIR.mkdir(parents=True, exist_ok=True)
            data = {
                "user_nickname": self.user_nickname,
                "known_nicknames": self.known_nicknames,
                "tasks": self.tasks,
                "current_goals": self.current_goals,
                "recent_context": self.recent_context,
                "actions": self.actions,
                "user_location": self.user_location,
                "last_updated": self.last_updated.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            fd, temp_path = tempfile.mkstemp(dir=_DIR, prefix="tmp_wm_", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(fd)
                os.replace(temp_path, _FILE)
            except Exception as e:
                try:
                    os.unlink(temp_path)
                except Exception:
                    pass
                raise e

    @staticmethod
    def load() -> WorkingMemory:
        with _LOCK:
            if not _FILE.exists():
                wm = WorkingMemory()
                wm.save()
                return wm
            try:
                raw_data = json.loads(_FILE.read_text(encoding="utf-8"))
                user_nickname = raw_data.get("user_nickname")
                known_nicknames = raw_data.get("known_nicknames", [])
                tasks = raw_data.get("tasks", [])
                current_goals = raw_data.get("current_goals", [])
                recent_context = raw_data.get("recent_context", [])
                actions = raw_data.get("actions", [])
                user_location = raw_data.get("user_location")
                last_updated_str = raw_data.get("last_updated")
                if last_updated_str:
                    try:
                        last_updated = datetime.fromisoformat(last_updated_str.replace("Z", "+00:00"))
                    except Exception:
                        last_updated = datetime.now(timezone.utc)
                else:
                    last_updated = datetime.now(timezone.utc)

                return WorkingMemory(
                    user_nickname=user_nickname,
                    known_nicknames=known_nicknames,
                    tasks=tasks,
                    current_goals=current_goals,
                    recent_context=recent_context,
                    actions=actions,
                    user_location=user_location,
                    last_updated=last_updated,
                )
            except Exception:
                wm = WorkingMemory()
                try:
                    wm.save()
                except Exception:
                    pass
                return wm

    def update(self, **kwargs: Any) -> None:
        with _LOCK:
            current = WorkingMemory.load()
            for key, value in kwargs.items():
                if hasattr(current, key):
                    setattr(current, key, value)
            current.last_updated = datetime.now(timezone.utc)
            self.user_nickname = current.user_nickname
            self.known_nicknames = current.known_nicknames
            self.tasks = current.tasks
            self.current_goals = current.current_goals
            self.recent_context = current.recent_context
            self.actions = current.actions
            self.user_location = current.user_location
            self.last_updated = current.last_updated
            self.save()

    def add_action(self, action_type: str, description: str) -> None:
        with _LOCK:
            current = WorkingMemory.load()
            current.actions.append({
                "type": action_type,
                "description": description,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            })
            if len(current.actions) > 50:
                current.actions = current.actions[-50:]
            current.save()
            self.actions = current.actions
            self.last_updated = current.last_updated

    def set_user_nickname(self, nickname: str | None) -> None:
        self.update(user_nickname=nickname)

    def add_task(self, task: str) -> None:
        with _LOCK:
            current = WorkingMemory.load()
            if task not in current.tasks:
                new_tasks = list(current.tasks) + [task]
                self.update(tasks=new_tasks)

    def remove_task(self, task: str) -> None:
        with _LOCK:
            current = WorkingMemory.load()
            if task in current.tasks:
                new_tasks = [t for t in current.tasks if t != task]
                self.update(tasks=new_tasks)

    def set_location(self, location: str | None) -> None:
        self.update(user_location=location)


class WorkingMemoryManager:
    """Centralized manager for WorkingMemory."""
    _instance = None
    _lock = threading.RLock()

    def __init__(self, file_path: Path | None = None) -> None:
        self.file_path = file_path or _FILE
        self._wm = WorkingMemory.load()

    @classmethod
    def get_instance(cls) -> WorkingMemoryManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def get(self) -> WorkingMemory:
        with self._lock:
            self._wm = WorkingMemory.load()
            return self._wm

    def set_nickname(self, nickname: str | None) -> None:
        with self._lock:
            self._wm.set_user_nickname(nickname)

    def add_task(self, task: str) -> None:
        with self._lock:
            self._wm.add_task(task)

    def add_action(self, action_type: str, description: str) -> None:
        with self._lock:
            self._wm.add_action(action_type, description)

    def remove_task(self, task: str) -> None:
        with self._lock:
            self._wm.remove_task(task)

    def set_location(self, location: str | None) -> None:
        with self._lock:
            self._wm.set_location(location)

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            self._wm.update(**kwargs)

    def update_recent_context(
        self,
        role: str,
        content: str,
        source: str = "other",
        limit: int = 100,
        context_id: str | None = None,
    ) -> None:
        """Append to recent_context, cap at `limit`, dedupe consecutive identical entries.

        `source` tags which client wrote the message ("tg", "cmd", "raq", ...)
        so the context keeps channels separate.
        """
        with self._lock:
            current = WorkingMemory.load()
            context = list(current.recent_context)

            # Dedupe: skip if last entry has same role+content
            if context:
                last = context[-1]
                if (last.get("role") == role and last.get("content") == content
                        and last.get("context_id") == context_id):
                    return  # exact duplicate — skip

            context.append({
                "role": role,
                "content": content,
                "source": source,
                "timestamp": datetime.now(timezone.utc).isoformat()
            })
            if context_id:
                context[-1]["context_id"] = context_id
            # cap at limit (50 by default — enough context, not unbounded)
            if len(context) > limit:
                context = context[-limit:]
            self._wm.update(recent_context=context)
