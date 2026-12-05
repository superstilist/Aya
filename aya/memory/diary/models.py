"""Diary entry model for Aya's long-term memory."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

_RESERVED_META = {
    "confidence",
    "score",
    "usageCount",
    "lastUsed",
    "createdAt",
    "updatedAt",
}


@dataclass(slots=True)
class DiaryEntry:
    entry_id: str
    text: str
    confidence: float = 0.5
    score: float = 0.0
    usage_count: int = 0
    last_used: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def memory_type(self) -> str:
        return str(self.metadata.get("memoryType") or self.metadata.get("source") or "")

    def to_frontmatter(self) -> str:
        meta = {
            "confidence": self.confidence,
            "score": self.score,
            "usageCount": self.usage_count,
            "lastUsed": self.last_used,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }
        meta.update(self.metadata)
        return json.dumps(meta, ensure_ascii=False, sort_keys=True)

    def to_file_content(self) -> str:
        # Vectors live in Qdrant, not in the Markdown file: a 3072-dimension
        # embedding would bloat every diary file by tens of kilobytes.
        return "\n".join(
            ["---", self.to_frontmatter(), "---", self.text.strip()]
        ) + "\n"

    @classmethod
    def from_file_content(cls, content: str, entry_id: str | None = None) -> DiaryEntry:
        resolved_id = entry_id or str(int(time.time() * 1000))
        if not content.startswith("---\n"):
            return cls(entry_id=resolved_id, text=content.strip())

        parts = content.split("---\n", 2)
        if len(parts) < 3:
            return cls(entry_id=resolved_id, text=content.strip())

        try:
            meta = json.loads(parts[1].strip())
        except json.JSONDecodeError:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}

        return cls(
            entry_id=resolved_id,
            text=parts[2].strip(),
            confidence=float(meta.get("confidence", 0.5)),
            score=float(meta.get("score", 0.0)),
            usage_count=int(meta.get("usageCount", 0)),
            last_used=str(meta.get("lastUsed", "")),
            metadata={k: v for k, v in meta.items() if k not in _RESERVED_META},
            created_at=float(meta.get("createdAt", time.time())),
            updated_at=float(meta.get("updatedAt", time.time())),
        )

    def touch(self) -> None:
        self.last_used = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.usage_count += 1
        self.updated_at = time.time()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DiaryEntry:
        return cls(
            entry_id=str(data.get("entry_id") or int(time.time() * 1000)),
            text=str(data.get("text", "")),
            confidence=float(data.get("confidence", 0.5)),
            score=float(data.get("score", 0.0)),
            usage_count=int(data.get("usage_count", 0)),
            last_used=str(data.get("last_used", "")),
            metadata=dict(data.get("metadata") or {}),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
        )


__all__ = ["DiaryEntry"]
