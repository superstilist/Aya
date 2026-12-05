"""Aya's persistent state: emotions and physical state only.

Stored separately from working memory (tasks/goals) and exposed via /state.
"""

from __future__ import annotations

import os
import json
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field, field_validator

_DIR = Path(__file__).parent.parent.parent / "data" / "working"
_FILE = _DIR / "state.json"
_LOCK = threading.RLock()


class AyaState(BaseModel):
    emotional_state: dict[str, float] = Field(
        default_factory=lambda: {
            "happiness": 0.8,
            "calm": 0.6,
            "curiosity": 0.7,
            "confidence": 0.8,
        }
    )
    physical_state: dict[str, float] = Field(
        default_factory=lambda: {
            "energy": 3.5,
            "mood": 4.2,
        }
    )
    last_updated: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("emotional_state")
    @classmethod
    def clamp_emotional(cls, v: dict[str, float]) -> dict[str, float]:
        return {k: max(0.0, min(float(val), 1.0)) for k, val in v.items()}

    @field_validator("physical_state")
    @classmethod
    def clamp_physical(cls, v: dict[str, float]) -> dict[str, float]:
        return {k: max(0.0, min(float(val), 5.0)) for k, val in v.items()}

    def save(self) -> None:
        with _LOCK:
            _DIR.mkdir(parents=True, exist_ok=True)
            data = {
                "emotional_state": self.emotional_state,
                "physical_state": self.physical_state,
                "last_updated": self.last_updated.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            fd, temp_path = tempfile.mkstemp(dir=_DIR, prefix="tmp_state_", suffix=".json")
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
    def load() -> AyaState:
        with _LOCK:
            AyaState.migrate_if_needed()

            if not _FILE.exists():
                state = AyaState()
                state.save()
                return state
            try:
                raw_data = json.loads(_FILE.read_text(encoding="utf-8"))
                emotional = raw_data.get("emotional_state", {})
                physical = raw_data.get("physical_state", {})
                last_updated_str = raw_data.get("last_updated")
                if last_updated_str:
                    try:
                        last_updated = datetime.fromisoformat(last_updated_str.replace("Z", "+00:00"))
                    except Exception:
                        last_updated = datetime.now(timezone.utc)
                else:
                    last_updated = datetime.now(timezone.utc)

                state = AyaState(
                    emotional_state=emotional,
                    physical_state=physical,
                    last_updated=last_updated
                )
                return state
            except Exception:
                state = AyaState()
                try:
                    state.save()
                except Exception:
                    pass
                return state

    def update(self, **kwargs: Any) -> None:
        with _LOCK:
            current = AyaState.load()
            if "emotional_state" in kwargs:
                current.emotional_state = kwargs["emotional_state"]
            if "physical_state" in kwargs:
                current.physical_state = kwargs["physical_state"]

            current.last_updated = datetime.now(timezone.utc)
            updated_state = AyaState(
                emotional_state=current.emotional_state,
                physical_state=current.physical_state,
                last_updated=current.last_updated
            )
            self.emotional_state = updated_state.emotional_state
            self.physical_state = updated_state.physical_state
            self.last_updated = updated_state.last_updated
            self.save()

    def update_emotional_state(self, emotional_state: dict[str, float]) -> None:
        with _LOCK:
            current = AyaState.load()
            new_emotions = {**current.emotional_state, **emotional_state}
            self.update(emotional_state=new_emotions)

    def update_physical_state(self, physical_state: dict[str, float]) -> None:
        with _LOCK:
            current = AyaState.load()
            new_physical = {**current.physical_state, **physical_state}
            self.update(physical_state=new_physical)

    def to_dict(self) -> dict[str, Any]:
        return {
            "emotional_state": self.emotional_state,
            "physical_state": self.physical_state,
            "last_updated": self.last_updated.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    @staticmethod
    def migrate_if_needed() -> None:
        if not _FILE.exists():
            return
        try:
            content = _FILE.read_text(encoding="utf-8")
            data = json.loads(content)
        except Exception:
            return

        migrated = False
        nickname = data.pop("nickname", None) or data.pop("user_nickname", None)
        tasks = data.pop("tasks", None)
        current_goals = data.pop("current_goals", None)

        if nickname is not None or tasks is not None or current_goals is not None:
            migrated = True

        if migrated:
            clean_state_data = {
                "emotional_state": data.get("emotional_state", {}),
                "physical_state": data.get("physical_state", {}),
                "last_updated": data.get("last_updated", datetime.now(timezone.utc).isoformat()),
            }
            fd, temp_path = tempfile.mkstemp(dir=_DIR, prefix="tmp_state_", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(clean_state_data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(fd)
                os.replace(temp_path, _FILE)
            except Exception:
                try:
                    os.unlink(temp_path)
                except Exception:
                    pass

            try:
                from aya.core.working_memory import WorkingMemory
                wm = WorkingMemory.load()
                wm_updated = False
                if nickname and not wm.user_nickname:
                    wm.user_nickname = str(nickname)
                    wm_updated = True
                if tasks and not wm.tasks:
                    wm.tasks = list(tasks)
                    wm_updated = True
                if current_goals and not wm.current_goals:
                    wm.current_goals = list(current_goals)
                    wm_updated = True
                if wm_updated:
                    wm.save()
            except Exception:
                pass


class StateManager:
    """Centralized manager for AyaState."""
    _instance = None
    _lock = threading.RLock()

    def __init__(self, file_path: Path | None = None) -> None:
        self.file_path = file_path or _FILE
        self._state = AyaState.load()

    @classmethod
    def get_instance(cls) -> StateManager:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def get(self) -> AyaState:
        with self._lock:
            self._state = AyaState.load()
            return self._state

    def update_emotion(self, key: str, value: float) -> None:
        with self._lock:
            self._state.update_emotional_state({key: value})

    def update_physical(self, key: str, value: float) -> None:
        with self._lock:
            self._state.update_physical_state({key: value})

    def save(self) -> None:
        with self._lock:
            self._state.save()
