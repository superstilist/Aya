"""Diary <-> vector index bridge.

Markdown files stay the source of truth. This module keeps the semantic
index in sync: it embeds entries with the configured provider, stores the
vectors in Qdrant (or the local fallback), and remembers which entry ids are
already indexed with which embedding model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable

from aya.memory.diary.models import DiaryEntry
from aya.memory.vector import (
    EmbeddingProvider,
    EmbeddingError,
    LocalVectorStore,
    VectorMatch,
    VectorPoint,
    VectorStore,
    VectorStoreError,
)

LOGGER = logging.getLogger("aya.memory.diary.index")

_DEFAULT_STATE_DIR = Path(__file__).resolve().parents[3] / "data" / "vector"
_MAX_TEXT_LENGTH = 8000


class DiaryVectorIndex:
    """Keeps diary entries searchable by embedding similarity."""

    def __init__(
        self,
        store: VectorStore,
        embeddings: EmbeddingProvider,
        *,
        collection: str = "aya_diary",
        state_path: str | Path | None = None,
        local_path: str | Path | None = None,
    ) -> None:
        self.store = store
        self.embeddings = embeddings
        self.collection = collection
        self.local_path = Path(local_path or _DEFAULT_STATE_DIR / "local_store.json")
        self.state_path = Path(
            state_path or _DEFAULT_STATE_DIR / f"{collection}_indexed.json"
        )
        self.last_error: str = ""
        self._lock = asyncio.Lock()
        self._indexed: set[str] = set()
        self._load_state()

    @property
    def backend(self) -> str:
        return self.store.name

    @property
    def provider(self) -> str:
        return str(getattr(self.embeddings, "name", "unknown"))

    def _load_state(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        if not isinstance(raw, dict):
            return
        if str(raw.get("backend") or "") != self.backend:
            LOGGER.info(
                "Vector backend changed (%s -> %s); re-indexing diary entries",
                raw.get("backend"),
                self.backend,
            )
            return
        if str(raw.get("collection") or self.collection) != self.collection:
            LOGGER.info("Vector collection changed; re-indexing diary entries")
            return
        if str(raw.get("fingerprint") or "") != self.embeddings.fingerprint:
            LOGGER.info(
                "Embedding fingerprint changed; re-indexing diary entries "
                "(%s -> %s)",
                raw.get("fingerprint"),
                self.embeddings.fingerprint,
            )
            return
        ids = raw.get("ids")
        if isinstance(ids, list):
            self._indexed = {str(value) for value in ids if value}

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "fingerprint": self.embeddings.fingerprint,
            "backend": self.backend,
            "collection": self.collection,
            "ids": sorted(self._indexed),
        }
        fd, tmp_path = tempfile.mkstemp(
            dir=self.state_path.parent, prefix="tmp_index_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    async def initialize(self) -> bool:
        """Verify the backend and fall back to the local store when allowed."""
        healthy = await self.store.health()
        if healthy:
            return True
        if self.store.name != "qdrant":
            return False
        LOGGER.warning(
            "Qdrant is unreachable; using the persistent local vector store"
        )
        await self.store.close()
        self.store = LocalVectorStore(self.local_path)
        self._indexed.clear()
        # A previous fallback run may already have a matching local state
        # file; keep its ids instead of re-embedding every entry on startup.
        self._load_state()
        self._save_state()
        return True

    @staticmethod
    def _payload(entry: DiaryEntry) -> dict[str, Any]:
        return {
            "entry_id": entry.entry_id,
            "text": entry.text[:_MAX_TEXT_LENGTH],
            "memoryType": str(entry.metadata.get("memoryType") or ""),
            "source": str(entry.metadata.get("source") or ""),
            "createdAt": float(entry.created_at),
            "confidence": float(entry.confidence),
        }

    async def index_entries(
        self, entries: Iterable[DiaryEntry], *, force: bool = False
    ) -> int:
        async with self._lock:
            return await self._index_locked(list(entries), force=force)

    async def _index_locked(self, entries: list[DiaryEntry], *, force: bool) -> int:
        pending: list[DiaryEntry] = []
        seen: set[str] = set()
        for entry in entries:
            if not entry.entry_id or not entry.text.strip() or entry.entry_id in seen:
                continue
            seen.add(entry.entry_id)
            if not force and entry.entry_id in self._indexed:
                continue
            pending.append(entry)
        if not pending:
            return 0

        indexed = 0
        batch_size = max(1, min(int(getattr(self.embeddings, "batch_size", 32)), 64))
        for start in range(0, len(pending), batch_size):
            chunk = pending[start : start + batch_size]
            try:
                vectors = await self.embeddings.embed_batch(
                    [entry.text[:_MAX_TEXT_LENGTH] for entry in chunk]
                )
                if len(vectors) != len(chunk):
                    raise EmbeddingError(
                        f"provider returned {len(vectors)} vectors for "
                        f"{len(chunk)} entries"
                    )
                dimensions = len(vectors[0])
                if not dimensions or any(len(vector) != dimensions for vector in vectors):
                    raise EmbeddingError("provider returned inconsistent dimensions")
                await self.store.ensure_collection(dimensions)
                points = [
                    VectorPoint(
                        entry_id=entry.entry_id,
                        vector=vector,
                        payload=self._payload(entry),
                    )
                    for entry, vector in zip(chunk, vectors)
                ]
                await self.store.upsert(points)
            except (EmbeddingError, VectorStoreError) as exc:
                self.last_error = str(exc)
                LOGGER.warning("Diary indexing failed: %s", exc)
                break
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                LOGGER.exception("Unexpected diary indexing failure")
                break
            self._indexed.update(entry.entry_id for entry in chunk)
            indexed += len(chunk)
            self._save_state()
            LOGGER.debug(
                "Indexed %d/%d diary entries into %s",
                indexed,
                len(pending),
                self.backend,
            )
        if indexed:
            self.last_error = ""
        return indexed

    async def sync(self, entries: Iterable[DiaryEntry], *, force: bool = False) -> int:
        return await self.index_entries(entries, force=force)

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        memory_types: list[str] | None = None,
    ) -> list[VectorMatch]:
        if not query.strip():
            return []
        vector = await self.embeddings.embed(query)
        matches = await self.store.search(
            vector, limit=max(limit * 4, 20)
        )
        if memory_types:
            allowed = set(memory_types)
            matches = [
                match
                for match in matches
                if str(match.payload.get("memoryType") or "") in allowed
            ]
        return matches[: max(1, int(limit))]

    async def delete(self, entry_ids: list[str]) -> None:
        if not entry_ids:
            return
        async with self._lock:
            try:
                await self.store.delete(entry_ids)
            except VectorStoreError as exc:
                LOGGER.warning("Could not delete diary vectors: %s", exc)
            self._indexed.difference_update(entry_ids)
            self._save_state()

    async def reset(self, entries: Iterable[DiaryEntry] | None = None) -> int:
        async with self._lock:
            try:
                await self.store.reset()
            except VectorStoreError as exc:
                LOGGER.warning("Could not reset vector collection: %s", exc)
            self._indexed.clear()
            self._save_state()
            if entries is None:
                return 0
            return await self._index_locked(list(entries), force=True)

    async def status(self) -> dict[str, Any]:
        try:
            stored = await self.store.count()
        except VectorStoreError:
            stored = -1
        return {
            "backend": self.backend,
            "provider": self.provider,
            "fingerprint": self.embeddings.fingerprint,
            "collection": self.collection,
            "indexed_entry_ids": len(self._indexed),
            "stored_vectors": stored,
            "last_error": self.last_error,
        }

    async def close(self) -> None:
        await self.store.close()


__all__ = ["DiaryVectorIndex"]
