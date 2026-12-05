"""Relevance and context-budget checks for diary retrieval."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aya.memory.diary.models import DiaryEntry
from aya.memory.diary.retriever import DiaryRetriever
from aya.memory.diary.storage import DiaryStorage
from aya.memory.vector.stores import VectorMatch


class FakeIndex:
    async def search(self, query: str, *, limit: int, memory_types=None):
        return [
            VectorMatch("relevant", 0.72),
            VectorMatch("unrelated", 0.58),
        ]


def test_similarity_threshold_excludes_embedding_baseline(tmp_path: Path) -> None:
    storage = DiaryStorage(tmp_path)
    storage.save(
        DiaryEntry(
            entry_id="relevant",
            text="superstilist prefers concise code reviews",
            confidence=1.0,
        )
    )
    storage.save(
        DiaryEntry(
            entry_id="unrelated",
            text="Aya likes rainy afternoons and blue lamps",
            confidence=1.0,
        )
    )
    retriever = DiaryRetriever(storage=storage, index=FakeIndex())

    results = asyncio.run(
        retriever.search(
            "superstilist coding preferences",
            threshold=0.0,
            similarity_threshold=0.60,
        )
    )

    assert [result.entry.entry_id for result in results] == ["relevant"]
