"""End-to-end tests for the diary engine with a local vector index."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aya.memory.diary import (
    DiaryEngine,
    DiaryStorage,
    DiaryVectorIndex,
)
from aya.memory.vector import HashEmbeddingProvider, LocalVectorStore


def build_engine(tmp_path: Path) -> DiaryEngine:
    vector_path = tmp_path / "vectors.json"
    index = DiaryVectorIndex(
        LocalVectorStore(vector_path),
        HashEmbeddingProvider(dimensions=128),
        collection="test_diary",
        state_path=tmp_path / "indexed.json",
        local_path=vector_path,
    )
    return DiaryEngine(
        storage=DiaryStorage(diary_dir=tmp_path / "diary"),
        index=index,
    )


def test_add_search_delete_roundtrip(tmp_path: Path) -> None:
    engine = build_engine(tmp_path)

    async def run() -> None:
        await engine.initialize()
        entry = await engine.add_async(
            "Aya loves strong coffee and quiet mornings.",
            source="test",
            memoryType="fact",
        )
        assert entry.entry_id
        results = await engine.query(
            "coffee", top_k=5, threshold=0.0, similarity_threshold=0.0
        )
        assert results
        assert results[0].entry.entry_id == entry.entry_id

        status = await engine.status()
        assert status["entries"] == 1
        assert status["indexed_entry_ids"] == 1

        assert await engine.delete_async(entry.entry_id) is True
        assert await engine.delete_async(entry.entry_id) is False
        assert await engine.status() == {
            **status,
            "entries": 0,
            "indexed_entry_ids": 0,
            "stored_vectors": 0,
            "pending_index": 0,
        }

    asyncio.run(run())


def test_entries_survive_restart_and_reindex(tmp_path: Path) -> None:
    async def write() -> str:
        engine = build_engine(tmp_path)
        await engine.initialize()
        entry = await engine.add_async(
            "Aya keeps a diary about the sea.", source="test"
        )
        await engine.close()
        return entry.entry_id

    entry_id = asyncio.run(write())
    engine = build_engine(tmp_path)

    async def search() -> None:
        assert engine.storage.load(entry_id) is not None
        rebuilt = await engine.rebuild_index()
        assert rebuilt["indexed"] == 1
        results = await engine.query(
            "sea diary", top_k=3, threshold=0.0, similarity_threshold=0.0
        )
        assert results and results[0].entry.entry_id == entry_id
        await engine.close()

    asyncio.run(search())


def test_get_context_wraps_memories(tmp_path: Path) -> None:
    engine = build_engine(tmp_path)

    async def run() -> None:
        await engine.initialize()
        await engine.add_async("Aya is learning to paint.", source="test")
        context = await engine.get_context(
            "painting", top_k=3, threshold=0.0, similarity_threshold=0.0
        )
        assert "<memory id=" in context
        assert "learning to paint" in context
        await engine.close()

    asyncio.run(run())


class UnhealthyQdrant:
    """Qdrant stand-in that fails its health check."""

    name = "qdrant"

    def __init__(self) -> None:
        self.closed = False

    async def health(self) -> bool:
        return False

    async def close(self) -> None:
        self.closed = True


def test_qdrant_fallback_keeps_local_index_state(tmp_path: Path) -> None:
    vector_path = tmp_path / "vectors.json"
    state_path = tmp_path / "indexed.json"

    async def seed() -> str:
        index = DiaryVectorIndex(
            LocalVectorStore(vector_path),
            HashEmbeddingProvider(dimensions=128),
            collection="test_diary",
            state_path=state_path,
            local_path=vector_path,
        )
        engine = DiaryEngine(
            storage=DiaryStorage(diary_dir=tmp_path / "diary"), index=index
        )
        await engine.initialize()
        entry = await engine.add_async("Aya keeps a local index state.", source="test")
        await engine.close()
        return entry.entry_id

    entry_id = asyncio.run(seed())
    dead = UnhealthyQdrant()
    index = DiaryVectorIndex(
        dead,
        HashEmbeddingProvider(dimensions=128),
        collection="test_diary",
        state_path=state_path,
        local_path=vector_path,
    )

    async def fallback() -> None:
        assert await index.initialize() is True
        assert dead.closed is True
        assert index.backend == "local"
        assert index._indexed == {entry_id}
        results = await index.search("local index state", limit=3)
        assert results and results[0].entry_id == entry_id
        await index.close()

    asyncio.run(fallback())
