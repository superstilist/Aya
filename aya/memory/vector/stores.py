"""Vector store backends: Qdrant over REST, plus a persistent local store.

Qdrant is the production backend. The local JSON store is deliberately a real
persistent store (not an in-memory stub) and is used only when Qdrant is
unreachable and ``fallback_local`` is enabled in ``[memory]``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

LOGGER = logging.getLogger("aya.memory.vector.stores")

_POINT_NAMESPACE = uuid.UUID("f7f1a6f4-3f0f-5a1e-9c1e-8f7c2b6d5a10")


class VectorStoreError(RuntimeError):
    """Raised when a vector store operation fails."""


@dataclass(slots=True)
class VectorPoint:
    entry_id: str
    vector: list[float]
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class VectorMatch:
    entry_id: str
    score: float
    payload: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class VectorStore(Protocol):
    name: str

    async def health(self) -> bool:
        ...

    async def ensure_collection(self, dimensions: int) -> None:
        ...

    async def upsert(self, points: list[VectorPoint]) -> None:
        ...

    async def search(
        self,
        vector: list[float],
        *,
        limit: int = 10,
        score_threshold: float | None = None,
    ) -> list[VectorMatch]:
        ...

    async def list_points(self, limit: int = 200) -> list[dict[str, Any]]:
        ...

    async def delete(self, entry_ids: list[str]) -> None:
        ...

    async def count(self) -> int:
        ...

    async def reset(self) -> None:
        ...

    async def close(self) -> None:
        ...


def _point_id(entry_id: str) -> str:
    return str(uuid.uuid5(_POINT_NAMESPACE, f"aya-diary:{entry_id}"))


class QdrantVectorStore:
    """Minimal Qdrant REST client for one collection."""

    name = "qdrant"

    def __init__(
        self,
        url: str,
        collection: str,
        *,
        api_key: str = "",
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not url.strip():
            raise VectorStoreError("Qdrant URL is not configured")
        if not collection.strip():
            raise VectorStoreError("Qdrant collection is not configured")
        self.url = url.rstrip("/")
        self.collection = collection.strip()
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["api-key"] = api_key
        self._client = client or httpx.AsyncClient(
            base_url=self.url, headers=headers, timeout=timeout
        )
        self._owns_client = client is None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_not_found: bool = False,
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(method, path, json=json_body)
        except httpx.HTTPError as exc:
            raise VectorStoreError(f"Qdrant request failed: {exc}") from exc
        if response.status_code == 404 and allow_not_found:
            return {}
        if response.status_code >= 400:
            raise VectorStoreError(
                f"Qdrant {method} {path} returned {response.status_code}: "
                f"{response.text[:400]}"
            )
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise VectorStoreError("Qdrant returned invalid JSON") from exc
        return data if isinstance(data, dict) else {}

    async def health(self) -> bool:
        try:
            await self._request("GET", "/collections")
            return True
        except VectorStoreError as exc:
            LOGGER.warning("Qdrant is unavailable at %s: %s", self.url, exc)
            return False

    async def ensure_collection(self, dimensions: int) -> None:
        if dimensions <= 0:
            raise VectorStoreError("collection dimensions must be positive")
        info = await self._request(
            "GET", f"/collections/{self.collection}", allow_not_found=True
        )
        if not info:
            await self._request(
                "PUT",
                f"/collections/{self.collection}",
                json_body={
                    "vectors": {"size": int(dimensions), "distance": "Cosine"}
                },
            )
            LOGGER.info(
                "Created Qdrant collection %s (%d dimensions)",
                self.collection,
                dimensions,
            )
            return
        try:
            vectors = ((info.get("result") or {}).get("config") or {}).get(
                "params", {}
            ).get("vectors")
            existing = int((vectors or {}).get("size", 0))
        except (TypeError, ValueError):
            existing = 0
        if existing and existing != int(dimensions):
            raise VectorStoreError(
                f"Qdrant collection '{self.collection}' has {existing} dimensions "
                f"but the embedding model produces {dimensions}. "
                "Change [memory].qdrant_collection or rebuild the collection."
            )

    async def upsert(self, points: list[VectorPoint]) -> None:
        if not points:
            return
        for start in range(0, len(points), 64):
            chunk = points[start : start + 64]
            await self._request(
                "PUT",
                f"/collections/{self.collection}/points?wait=true",
                json_body={
                    "points": [
                        {
                            "id": _point_id(point.entry_id),
                            "vector": point.vector,
                            "payload": {**point.payload, "entry_id": point.entry_id},
                        }
                        for point in chunk
                    ]
                },
            )

    async def search(
        self,
        vector: list[float],
        *,
        limit: int = 10,
        score_threshold: float | None = None,
    ) -> list[VectorMatch]:
        base_body: dict[str, Any] = {
            "limit": max(1, int(limit)),
            "with_payload": True,
            "with_vector": False,
        }
        if score_threshold is not None:
            base_body["score_threshold"] = float(score_threshold)
        # Qdrant 1.10+ exposes /points/query; older releases only /points/search.
        try:
            data = await self._request(
                "POST",
                f"/collections/{self.collection}/points/query",
                json_body={"query": vector, **base_body},
            )
            points = (data.get("result") or {}).get("points") or []
        except VectorStoreError as exc:
            if "404" not in str(exc):
                raise
            data = await self._request(
                "POST",
                f"/collections/{self.collection}/points/search",
                json_body={"vector": vector, **base_body},
                allow_not_found=True,
            )
            points = data.get("result") or []
        matches: list[VectorMatch] = []
        for item in points:
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") or {}
            entry_id = str(payload.get("entry_id") or item.get("id") or "")
            if not entry_id:
                continue
            matches.append(
                VectorMatch(
                    entry_id=entry_id,
                    score=float(item.get("score", 0.0) or 0.0),
                    payload=payload,
                )
            )
        return matches

    async def list_points(self, limit: int = 200) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        offset: Any = None
        while len(points) < max(1, int(limit)):
            body: dict[str, Any] = {
                "limit": min(64, max(1, int(limit)) - len(points)),
                "with_payload": True,
                "with_vector": True,
            }
            if offset is not None:
                body["offset"] = offset
            data = await self._request(
                "POST",
                f"/collections/{self.collection}/points/scroll",
                json_body=body,
            )
            batch = (data.get("result") or {}).get("points") or []
            for item in batch:
                if not isinstance(item, dict):
                    continue
                payload = item.get("payload") or {}
                entry_id = str(payload.get("entry_id") or item.get("id") or "")
                vector = item.get("vector") or []
                if entry_id and vector:
                    points.append(
                        {
                            "entry_id": entry_id,
                            "vector": [float(value) for value in vector],
                            "payload": payload,
                        }
                    )
            offset = (data.get("result") or {}).get("next_page_offset")
            if not batch or offset is None:
                break
        return points

    async def delete(self, entry_ids: list[str]) -> None:
        if not entry_ids:
            return
        await self._request(
            "POST",
            f"/collections/{self.collection}/points/delete?wait=true",
            json_body={"points": [_point_id(entry_id) for entry_id in entry_ids]},
        )

    async def count(self) -> int:
        data = await self._request(
            "GET", f"/collections/{self.collection}", allow_not_found=True
        )
        try:
            return int((data.get("result") or {}).get("points_count", 0) or 0)
        except (TypeError, ValueError):
            return 0

    async def reset(self) -> None:
        await self._request(
            "DELETE", f"/collections/{self.collection}", allow_not_found=True
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _cosine(left: list[float], right: list[float]) -> float:
    size = min(len(left), len(right))
    if size == 0:
        return 0.0
    dot = sum(left[index] * right[index] for index in range(size))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / (left_norm * right_norm)


class LocalVectorStore:
    """Persistent cosine-search store used when Qdrant is unavailable."""

    name = "local"

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data = self._read()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": 1, "dimensions": 0, "points": {}}

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return self._empty()
        if not isinstance(raw, dict) or not isinstance(raw.get("points"), dict):
            return self._empty()
        return {
            "version": 1,
            "dimensions": int(raw.get("dimensions", 0) or 0),
            "points": raw["points"],
        }

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix="tmp_vector_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    async def health(self) -> bool:
        return True

    async def ensure_collection(self, dimensions: int) -> None:
        dimensions = int(dimensions)
        if dimensions <= 0:
            raise VectorStoreError("collection dimensions must be positive")
        with self._lock:
            current = int(self._data.get("dimensions", 0) or 0)
            if current and current != dimensions:
                raise VectorStoreError(
                    f"Local vector store has {current} dimensions but the "
                    f"embedding model produces {dimensions}. Delete {self.path} "
                    "or run a full memory rebuild."
                )
            if current != dimensions:
                self._data["dimensions"] = dimensions
                self._write()

    async def upsert(self, points: list[VectorPoint]) -> None:
        if not points:
            return
        with self._lock:
            await self.ensure_collection(len(points[0].vector))
            for point in points:
                self._data["points"][point.entry_id] = {
                    "vector": [round(float(value), 6) for value in point.vector],
                    "payload": {**point.payload, "entry_id": point.entry_id},
                }
            self._write()

    async def search(
        self,
        vector: list[float],
        *,
        limit: int = 10,
        score_threshold: float | None = None,
    ) -> list[VectorMatch]:
        with self._lock:
            points = list(self._data["points"].items())
        matches: list[VectorMatch] = []
        for entry_id, stored in points:
            if not isinstance(stored, dict):
                continue
            score = _cosine(vector, stored.get("vector") or [])
            if score_threshold is not None and score < score_threshold:
                continue
            matches.append(
                VectorMatch(
                    entry_id=str(entry_id),
                    score=score,
                    payload=stored.get("payload") or {},
                )
            )
        matches.sort(key=lambda match: match.score, reverse=True)
        return matches[: max(1, int(limit))]

    async def list_points(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "entry_id": str(entry_id),
                    "vector": [float(value) for value in stored.get("vector") or []],
                    "payload": stored.get("payload") or {},
                }
                for entry_id, stored in list(self._data["points"].items())[
                    : max(1, int(limit))
                ]
                if isinstance(stored, dict)
            ]

    async def delete(self, entry_ids: list[str]) -> None:
        if not entry_ids:
            return
        with self._lock:
            changed = False
            for entry_id in entry_ids:
                changed = self._data["points"].pop(entry_id, None) is not None or changed
            if changed:
                self._write()

    async def count(self) -> int:
        with self._lock:
            return len(self._data["points"])

    async def reset(self) -> None:
        with self._lock:
            self._data = self._empty()
            self._write()

    async def close(self) -> None:
        return None


__all__ = [
    "LocalVectorStore",
    "QdrantVectorStore",
    "VectorMatch",
    "VectorPoint",
    "VectorStore",
    "VectorStoreError",
]
