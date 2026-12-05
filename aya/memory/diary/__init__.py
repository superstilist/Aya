"""Aya's diary: file-backed long-term memory with a Qdrant semantic index.

Markdown entries under ``data/diary`` are the source of truth. The vector
index is a searchable projection of them, so the diary still works when the
embedding endpoint or Qdrant is temporarily unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from aya.memory.diary.consolidator import DiaryConsolidator
from aya.memory.diary.index import DiaryVectorIndex
from aya.memory.diary.models import DiaryEntry
from aya.memory.diary.retriever import DiaryRetriever, RetrievalResult
from aya.memory.diary.storage import DiaryStorage
from aya.memory.vector import (
    EmbeddingProvider,
    HashEmbeddingProvider,
    LocalVectorStore,
    QdrantVectorStore,
    build_embedding_provider,
    get_default_embedding_provider,
)

LOGGER = logging.getLogger("aya.memory.diary")

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DATA_DIR = _PROJECT_ROOT / "data"
_DEFAULT_COLLECTION = "aya_diary"


def _make_offline_index(collection: str = _DEFAULT_COLLECTION) -> DiaryVectorIndex:
    vector_dir = _DATA_DIR / "vector"
    return DiaryVectorIndex(
        LocalVectorStore(vector_dir / f"{collection}_local.json"),
        HashEmbeddingProvider(),
        collection=collection,
        state_path=vector_dir / f"{collection}_indexed.json",
        local_path=vector_dir / f"{collection}_local.json",
    )


class DiaryEngine:
    """Manages diary writes, retrieval, indexing and sleep consolidation."""

    def __init__(
        self,
        storage: DiaryStorage | None = None,
        index: DiaryVectorIndex | None = None,
    ) -> None:
        self.storage = storage or DiaryStorage()
        self.index = index or _make_offline_index()
        self.retriever = DiaryRetriever(self.storage, self.index)
        self.consolidator = DiaryConsolidator(self.storage, self.index)
        self._pending: set[str] = set()
        self._index_task: asyncio.Task[Any] | None = None
        self._initialized = False
        # Optional structured memory graph projection (set by the API layer).
        self.memory_graph: Any | None = None

    @property
    def entries(self) -> list[DiaryEntry]:
        return self.storage.list_all()

    def _new_entry_id(self, created_at: float) -> str:
        entry_id = (
            str(int(created_at * 1000))
            if created_at < 1e11
            else str(int(created_at))
        )
        while self.storage.exists(entry_id):
            entry_id = str(int(entry_id) + 1)
        return entry_id

    def _create_entry(
        self, text: str, *, source: str, metadata: dict[str, Any]
    ) -> DiaryEntry:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("diary entry text must not be empty")

        memory_type = metadata.pop("memoryType", None) or metadata.pop(
            "memory_type", None
        )
        if not memory_type:
            memory_type = {
                "dialogue": "dialogue",
                "working_memory_consolidation": "reflection",
                "telegram_command": "fact",
            }.get(source, "episodic")

        created_at = float(metadata.pop("created_at", time.time()))
        confidence = float(metadata.pop("confidence", 0.5))
        metadata["source"] = source
        metadata["memoryType"] = memory_type

        entry = DiaryEntry(
            entry_id=self._new_entry_id(created_at),
            text=clean,
            confidence=confidence,
            metadata=metadata,
            created_at=created_at,
        )
        self.storage.save(entry)
        return entry

    def _remember_graph(self, entry: DiaryEntry) -> None:
        graph = self.memory_graph
        if graph is None:
            return
        try:
            graph.ingest_text(
                entry.text,
                source_entry_id=entry.entry_id,
                source=str((entry.metadata or {}).get("source") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - graph is a projection only
            LOGGER.warning("Memory graph ingest failed for %s: %s", entry.entry_id, exc)

    def add(self, text: str, *, source: str = "conversation", **metadata: Any) -> DiaryEntry:
        """Write a diary entry to disk immediately and queue its indexing."""
        entry = self._create_entry(text, source=source, metadata=metadata)
        self._pending.add(entry.entry_id)
        self._remember_graph(entry)
        self._schedule_index()
        return entry

    async def add_async(
        self, text: str, *, source: str = "conversation", **metadata: Any
    ) -> DiaryEntry:
        entry = self._create_entry(text, source=source, metadata=metadata)
        await self.index_entries([entry], force=True)
        self._remember_graph(entry)
        self._pending.discard(entry.entry_id)
        return entry

    def _schedule_index(self) -> None:
        if not self._pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._index_task is not None and not self._index_task.done():
            return
        self._index_task = loop.create_task(self._index_queued())

    async def _index_queued(self) -> None:
        try:
            await self.index_pending()
        except Exception as exc:  # noqa: BLE001 - never break the caller
            LOGGER.warning("Queued diary indexing failed: %s", exc)
        finally:
            self._index_task = None

    async def index_pending(self) -> int:
        pending_ids = list(self._pending)
        if not pending_ids:
            return 0
        entries = [
            entry
            for entry_id in pending_ids
            if (entry := self.storage.load(entry_id)) is not None
        ]
        indexed = await self.index_entries(entries)
        if not self.index.last_error:
            self._pending.difference_update(entry.entry_id for entry in entries)
        return indexed

    async def index_entries(
        self, entries: list[DiaryEntry], *, force: bool = False
    ) -> int:
        if not entries:
            return 0
        return await self.index.index_entries(entries, force=force)

    async def sync_index(self, *, force: bool = False) -> int:
        return await self.index.sync(self.storage.list_all(), force=force)

    async def rebuild_index(self) -> dict[str, Any]:
        entries = self.storage.list_all()
        indexed = await self.index.reset(entries)
        return {"entries": len(entries), "indexed": indexed, **(await self.index.status())}

    async def initialize(self) -> bool:
        """Check the vector backend once at startup (with local fallback)."""
        if self._initialized:
            return True
        healthy = await self.index.initialize()
        self._initialized = healthy
        if not healthy:
            LOGGER.warning(
                "Vector backend unavailable; semantic search disabled until restart"
            )
        return healthy

    async def query(
        self,
        text: str,
        *,
        top_k: int = 5,
        threshold: float = 0.35,
        similarity_threshold: float | None = None,
    ) -> list[RetrievalResult]:
        return await self.retriever.search(
            text,
            top_k=top_k,
            threshold=threshold,
            similarity_threshold=similarity_threshold,
        )

    async def get_context(
        self,
        query: str,
        *,
        top_k: int = 5,
        threshold: float = 0.35,
        similarity_threshold: float | None = None,
        max_block_chars: int = 2400,
        max_total_chars: int = 9000,
    ) -> str:
        results = await self.retriever.search(
            query,
            top_k=top_k,
            threshold=threshold,
            similarity_threshold=similarity_threshold,
        )
        if not results:
            return ""
        blocks: list[str] = []
        total = 0
        for result in results:
            text = result.entry.text.strip()
            if len(text) > max_block_chars:
                text = text[:max_block_chars].rstrip() + "\n…"
            block = (
                f'<memory id="{result.entry.entry_id}">\n'
                f"{text}\n</memory>"
            )
            if blocks and total + len(block) > max_total_chars:
                break
            self.touch_usage(result.entry)
            blocks.append(block)
            total += len(block)
        return "\n\n".join(blocks)

    def touch_usage(self, entry: DiaryEntry) -> None:
        entry.touch()
        self.storage.save(entry)

    async def delete_async(self, entry_id: str) -> bool:
        deleted = self.storage.delete(entry_id)
        if deleted:
            self._pending.discard(entry_id)
            await self.index.delete([entry_id])
        return deleted

    async def run_sleep(self, *, max_duration_hours: float = 6.0) -> list[DiaryEntry]:
        return await self.consolidator.consolidate(
            max_duration_hours=max_duration_hours
        )

    async def status(self) -> dict[str, Any]:
        data = await self.index.status()
        data["entries"] = len(self.storage.list_all())
        data["pending_index"] = len(self._pending)
        return data

    async def close(self) -> None:
        if self._index_task is not None and not self._index_task.done():
            self._index_task.cancel()
        await self.index.close()


def build_diary_engine(
    config: Any = None,
    *,
    diary_dir: str | Path | None = None,
) -> DiaryEngine:
    """Build the production diary engine from env vars and ``[memory]`` config."""
    from aya.env_config import load_dotenv_file

    load_dotenv_file()
    memory_cfg = {}
    if config is not None:
        memory_cfg = config.get_nested("memory", default={}) or {}

    collection = (
        os.environ.get("QDRANT_COLLECTION", "").strip()
        or str(memory_cfg.get("qdrant_collection") or _DEFAULT_COLLECTION)
    )
    qdrant_url = (
        os.environ.get("QDRANT_URL", "").strip()
        or str(memory_cfg.get("qdrant_url") or "http://localhost:6333")
    )
    qdrant_api_key = (
        os.environ.get("QDRANT_API_KEY", "").strip()
        or str(memory_cfg.get("qdrant_api_key") or "")
    )
    vector_dir = _DATA_DIR / "vector"
    embeddings: EmbeddingProvider = get_default_embedding_provider(memory_cfg)
    store = QdrantVectorStore(qdrant_url, collection, api_key=qdrant_api_key)
    index = DiaryVectorIndex(
        store,
        embeddings,
        collection=collection,
        state_path=vector_dir / f"{collection}_indexed.json",
        local_path=vector_dir / f"{collection}_local.json",
    )
    return DiaryEngine(
        storage=DiaryStorage(diary_dir=Path(diary_dir or _DATA_DIR / "diary")),
        index=index,
    )


_DEFAULT_ENGINE: DiaryEngine | None = None
_ENGINE_LOCK = threading.RLock()


def configure_default_engine(engine: DiaryEngine | None) -> None:
    """Register the process-wide diary engine used by tools and routes."""
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        _DEFAULT_ENGINE = engine


def get_default_engine() -> DiaryEngine:
    """Return the shared diary engine, creating it from environment/config if needed."""
    global _DEFAULT_ENGINE
    with _ENGINE_LOCK:
        if _DEFAULT_ENGINE is None:
            _DEFAULT_ENGINE = build_diary_engine()
        return _DEFAULT_ENGINE


__all__ = [
    "DiaryConsolidator",
    "DiaryEngine",
    "DiaryEntry",
    "DiaryRetriever",
    "DiaryStorage",
    "DiaryVectorIndex",
    "RetrievalResult",
    "build_diary_engine",
    "configure_default_engine",
    "get_default_engine",
]
