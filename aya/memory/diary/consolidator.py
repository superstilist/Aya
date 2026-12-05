"""Sleep consolidation and memory maintenance for Aya's diary."""

from __future__ import annotations

import logging
import time

from aya.memory.diary.index import DiaryVectorIndex
from aya.memory.diary.models import DiaryEntry
from aya.memory.diary.retriever import DiaryRetriever
from aya.memory.diary.storage import DiaryStorage

LOGGER = logging.getLogger("aya.memory.diary.consolidator")


class DiaryConsolidator:
    """Merges near-duplicate memories and prunes stale ones."""

    def __init__(
        self,
        storage: DiaryStorage | None = None,
        index: DiaryVectorIndex | None = None,
        *,
        immutable_threshold: float = 0.92,
    ) -> None:
        self.storage = storage or DiaryStorage()
        self.index = index
        self.immutable_threshold = immutable_threshold
        self.retriever = DiaryRetriever(self.storage, index)

    async def consolidate(self, *, max_duration_hours: float = 6.0) -> list[DiaryEntry]:
        """Run one sleep cycle and return merged/created entries."""
        entries = self.storage.list_all()
        if not entries:
            return []

        deadline = time.time() + max(0.0, float(max_duration_hours)) * 3600
        processed: set[str] = set()
        consolidated: list[DiaryEntry] = []

        for entry in entries:
            if time.time() >= deadline:
                break
            if entry.entry_id in processed:
                continue

            if self._should_prune(entry):
                self.storage.delete(entry.entry_id)
                if self.index:
                    await self.index.delete([entry.entry_id])
                processed.add(entry.entry_id)
                continue

            related = await self.retriever.find_related(entry, entries)
            related = [
                other
                for other in related
                if other.entry_id not in processed
                and not (self._is_protected(other) and not self._is_protected(entry))
            ]
            if not related:
                processed.add(entry.entry_id)
                continue

            if any(self._detect_contradiction(entry, other) for other in related):
                self._age_contradiction(entry, related)
                processed.update({entry.entry_id, *(other.entry_id for other in related)})
                continue

            merged = await self._merge_memories(entry, related)
            source_ids = [entry.entry_id, *(other.entry_id for other in related)]
            for source_id in source_ids:
                self.storage.delete(source_id)
            self.storage.save(merged)
            if self.index:
                await self.index.delete(source_ids)
                await self.index.index_entries([merged], force=True)
            processed.update(source_ids)
            consolidated.append(merged)
            LOGGER.info(
                "Consolidated %d diary entries into %s",
                len(source_ids),
                merged.entry_id,
            )

        return consolidated

    def _age_contradiction(
        self, entry: DiaryEntry, related: list[DiaryEntry]
    ) -> None:
        """Favour newer information by lowering the older entry's confidence."""
        for other in related:
            if not self._detect_contradiction(entry, other):
                continue
            older = entry if entry.created_at < other.created_at else other
            older.confidence = round(max(0.0, older.confidence - 0.2), 2)
            older.updated_at = time.time()
            self.storage.save(older)
            LOGGER.info(
                "Contradiction: lowered confidence of diary entry %s",
                older.entry_id,
            )

    def _should_prune(self, entry: DiaryEntry) -> bool:
        if self._is_protected(entry):
            return False
        if not entry.text.strip():
            return True
        if entry.confidence < 0.15:
            return True
        age_days = (time.time() - entry.created_at) / 86400
        return (
            entry.confidence < 0.35
            and age_days > 60
            and entry.usage_count == 0
        )

    def _is_protected(self, entry: DiaryEntry) -> bool:
        if entry.confidence >= self.immutable_threshold:
            return True
        if entry.metadata.get("pinned") or entry.metadata.get("protected"):
            return True
        return (
            entry.metadata.get("memoryType") == "fact"
            and entry.confidence >= 0.8
        )

    @staticmethod
    def _detect_contradiction(first: DiaryEntry, second: DiaryEntry) -> bool:
        text_a = first.text.lower()
        text_b = second.text.lower()
        if "prefer" in text_a and "prefer" in text_b:
            if ("light" in text_a and "dark" in text_b) or (
                "dark" in text_a and "light" in text_b
            ):
                return True
        words_a = set(text_a.split())
        words_b = set(text_b.split())
        if len(words_a & words_b) <= 1:
            return False
        pairs = [
            ("like", "dislike"),
            ("hate", "love"),
            ("always", "never"),
        ]
        return any(
            (left in text_a and right in text_b)
            or (left in text_b and right in text_a)
            for left, right in pairs
        )

    async def _merge_memories(
        self, target: DiaryEntry, related: list[DiaryEntry]
    ) -> DiaryEntry:
        summary = await self._llm_summary(target, related)
        if not summary:
            lines: list[str] = []
            for entry in [target, *related]:
                text = entry.text.strip()
                if text and text not in lines:
                    lines.append(text)
            summary = "\n\n".join(lines)

        metadata = dict(target.metadata)
        for entry in related:
            metadata.update(entry.metadata)
        metadata["memoryType"] = "reflection"

        merged_from: list[str] = []
        for entry in [target, *related]:
            previous = entry.metadata.get("mergedFrom")
            if isinstance(previous, list):
                merged_from.extend(str(value) for value in previous)
            else:
                merged_from.append(entry.entry_id)
        metadata["mergedFrom"] = sorted(set(merged_from))

        created_at = min(target.created_at, *(entry.created_at for entry in related))
        return DiaryEntry(
            entry_id=self._new_entry_id(),
            text=summary,
            confidence=max(target.confidence, *(entry.confidence for entry in related)),
            usage_count=target.usage_count + sum(entry.usage_count for entry in related),
            last_used=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            metadata=metadata,
            created_at=created_at,
            updated_at=time.time(),
        )

    def _new_entry_id(self) -> str:
        entry_id = str(int(time.time() * 1000))
        while self.storage.exists(entry_id):
            entry_id = str(int(entry_id) + 1)
        return entry_id

    async def _llm_summary(
        self, target: DiaryEntry, related: list[DiaryEntry]
    ) -> str:
        try:
            from aya.router_client import get_router_client

            prompt = (
                "Merge these diary entries into one concise, chronologically "
                "accurate memory. Keep concrete facts and emotional context. "
                "Return Markdown only.\n\n"
                + "\n\n---\n\n".join(
                    entry.text.strip() for entry in [target, *related]
                )
            )
            response = await get_router_client().chat(
                [{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=512,
            )
            return str(
                response.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                or ""
            ).strip()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("LLM merge failed, using rule-based merge: %s", exc)
            return ""


__all__ = ["DiaryConsolidator"]
