"""File-based diary storage for Aya's long-term memory."""

from __future__ import annotations

import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from aya.memory.diary.models import DiaryEntry

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
DIARY_DIR = Path(os.getenv("AYA_DIARY_DIR", _PROJECT_ROOT / "data" / "diary"))


@dataclass
class DiaryStorage:
    diary_dir: Path = field(default_factory=lambda: DIARY_DIR)
    _cache: dict[str, DiaryEntry] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)
    _loaded: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.diary_dir = Path(self.diary_dir)

    def ensure_dir(self) -> None:
        self.diary_dir.mkdir(parents=True, exist_ok=True)

    def entry_path(self, entry_id: str) -> Path:
        return self.diary_dir / f"{entry_id}.md"

    def _ensure_loaded(self) -> None:
        with self._lock:
            if self._loaded:
                return
            self.ensure_dir()
            for path in sorted(self.diary_dir.glob("*.md")):
                try:
                    entry = DiaryEntry.from_file_content(
                        path.read_text(encoding="utf-8"), entry_id=path.stem
                    )
                except OSError:
                    continue
                if entry.text.strip():
                    self._cache[entry.entry_id] = entry
            self._loaded = True

    def save(self, entry: DiaryEntry) -> Path:
        with self._lock:
            self._ensure_loaded()
            self.ensure_dir()
            path = self.entry_path(entry.entry_id)
            fd, tmp_path = tempfile.mkstemp(
                dir=self.diary_dir, prefix=".tmp_", suffix=".md"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(entry.to_file_content())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_path, path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            self._cache[entry.entry_id] = entry
            return path

    def load(self, entry_id: str) -> DiaryEntry | None:
        with self._lock:
            self._ensure_loaded()
            return self._cache.get(entry_id)

    def exists(self, entry_id: str) -> bool:
        with self._lock:
            self._ensure_loaded()
            return entry_id in self._cache

    def delete(self, entry_id: str) -> bool:
        with self._lock:
            self._ensure_loaded()
            deleted = False
            path = self.entry_path(entry_id)
            if path.exists():
                path.unlink()
                deleted = True
            if self._cache.pop(entry_id, None) is not None:
                deleted = True
            return deleted

    def list_all(self) -> list[DiaryEntry]:
        with self._lock:
            self._ensure_loaded()
            return sorted(self._cache.values(), key=lambda entry: entry.created_at)

    def list_recent(self, limit: int = 50) -> list[DiaryEntry]:
        with self._lock:
            self._ensure_loaded()
            return sorted(
                self._cache.values(), key=lambda entry: entry.created_at, reverse=True
            )[: max(0, int(limit))]



__all__ = ["DIARY_DIR", "DiaryStorage"]
