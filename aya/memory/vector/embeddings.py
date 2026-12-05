"""Embedding providers used by Aya's long-term memory.

The production provider is an OpenAI-compatible ``/v1/embeddings`` client
pointed at the local router (``gemini/gemini-embedding-2-preview`` by
default). ``HashEmbeddingProvider`` is a deterministic offline fallback for
tests and for machines without the embedding endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
from typing import Protocol, runtime_checkable

import httpx

LOGGER = logging.getLogger("aya.memory.vector.embeddings")

DEFAULT_EMBEDDING_MODEL = "gemini/gemini-embedding-2-preview"
DEFAULT_HASH_DIMENSIONS = 256


class EmbeddingError(RuntimeError):
    """Raised when an embedding provider cannot produce a vector."""


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Minimal async embedding interface."""

    name: str
    fingerprint: str

    async def embed(self, text: str) -> list[float]:
        ...

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        ...


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[\w']+", (text or "").lower())


class HashEmbeddingProvider:
    """Deterministic signed-hash embeddings for offline use and tests."""

    name = "hash"

    def __init__(self, dimensions: int = DEFAULT_HASH_DIMENSIONS) -> None:
        if dimensions < 8:
            raise ValueError("hash embedding dimensions must be >= 8")
        self.dimensions = int(dimensions)
        self.fingerprint = f"hash:{self.dimensions}"

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for token in _tokenize(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign
        norm = sum(value * value for value in vector) ** 0.5
        if norm == 0.0:
            return vector
        return [value / norm for value in vector]

    async def embed(self, text: str) -> list[float]:
        return self._embed(text)

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]


def _embeddings_url(endpoint: str) -> str:
    value = (endpoint or "").strip().rstrip("/")
    if not value:
        raise EmbeddingError("embedding endpoint is not configured")
    if value.endswith("/embeddings"):
        return value
    return f"{value}/embeddings"


class OpenAICompatibleEmbeddingProvider:
    """Async client for any OpenAI-compatible ``/embeddings`` endpoint."""

    name = "api"

    def __init__(
        self,
        endpoint: str,
        model: str = DEFAULT_EMBEDDING_MODEL,
        api_key: str = "",
        *,
        timeout: float = 60.0,
        batch_size: int = 32,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not (model or "").strip():
            raise EmbeddingError("embedding model is not configured")
        self.url = _embeddings_url(endpoint)
        self.model = model.strip()
        self.api_key = (api_key or "").strip()
        self.batch_size = max(1, int(batch_size))
        self.timeout = float(timeout)
        self.fingerprint = f"api:{self.model}"
        self._client = client or httpx.AsyncClient(timeout=self.timeout)
        self._owns_client = client is None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def embed(self, text: str) -> list[float]:
        vectors = await self.embed_batch([text])
        return vectors[0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        cleaned = [str(text or "").strip() for text in texts]
        vectors: list[list[float]] = []
        for start in range(0, len(cleaned), self.batch_size):
            vectors.extend(await self._request(cleaned[start : start + self.batch_size]))
        return vectors

    async def embed_multimodal(
        self, items: list[str | list[dict[str, object]]]
    ) -> list[list[float]]:
        """Embed text or multimodal (text + image_url) items via ``/embeddings``."""
        if not items:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(items), self.batch_size):
            vectors.extend(await self._request(items[start : start + self.batch_size]))
        return vectors

    async def _request(self, batch: list[object]) -> list[list[float]]:
        payload: dict[str, object] = {"model": self.model, "input": batch}
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                response = await self._client.post(
                    self.url, json=payload, headers=self._headers()
                )
                if response.status_code >= 400:
                    raise EmbeddingError(
                        f"embedding endpoint returned {response.status_code}: "
                        f"{response.text[:300]}"
                    )
                vectors = self._parse(response.json(), len(batch))
                return vectors
            except (httpx.HTTPError, ValueError, EmbeddingError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
        raise EmbeddingError(f"embedding request failed: {last_error}") from last_error

    @staticmethod
    def _parse(data: object, expected: int) -> list[list[float]]:
        if not isinstance(data, dict):
            raise EmbeddingError("embedding response is not a JSON object")
        items = data.get("data")
        if not isinstance(items, list) or len(items) != expected:
            raise EmbeddingError(
                f"embedding response has {len(items) if isinstance(items, list) else 0} "
                f"items, expected {expected}"
            )
        ordered: list[dict] = []
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                raise EmbeddingError("embedding response contains a non-object item")
            ordered.append((int(item.get("index", position)), item))
        ordered.sort(key=lambda pair: pair[0])
        vectors: list[list[float]] = []
        for _, item in ordered:
            embedding = item.get("embedding")
            if not isinstance(embedding, list) or not embedding:
                raise EmbeddingError("embedding response item has no vector")
            vectors.append([float(value) for value in embedding])
        return vectors

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def build_embedding_provider(
    config: dict | None = None,
    *,
    allow_hash: bool = True,
) -> EmbeddingProvider:
    """Create the configured embedding provider.

    Resolution order: ``EMBEDDING_*`` environment variables, then the
    ``[memory]`` config section, then the main provider ``ENDPOINT`` /
    ``API_KEY`` from ``.env``.
    """
    from aya.env_config import load_dotenv_file

    load_dotenv_file()
    memory_cfg = config or {}
    endpoint = (
        os.environ.get("EMBEDDING_ENDPOINT", "").strip()
        or str(memory_cfg.get("embedding_endpoint") or "").strip()
        or os.environ.get("ENDPOINT", "").strip()
    )
    model = (
        os.environ.get("EMBEDDING_MODEL", "").strip()
        or str(memory_cfg.get("embedding_model") or "").strip()
        or DEFAULT_EMBEDDING_MODEL
    )
    api_key = (
        os.environ.get("EMBEDDING_API_KEY", "").strip()
        or str(memory_cfg.get("embedding_api_key") or "").strip()
        or os.environ.get("API_KEY", "").strip()
    )
    if not endpoint:
        if allow_hash:
            LOGGER.warning("No embedding endpoint configured; using hash embeddings")
            return HashEmbeddingProvider()
        raise EmbeddingError("No embedding endpoint configured")

    provider = OpenAICompatibleEmbeddingProvider(endpoint, model, api_key)
    LOGGER.info("Embedding provider: %s at %s", provider.model, provider.url)
    return provider


_PROVIDER_CACHE: dict[tuple[str, str, str], EmbeddingProvider] = {}
_PROVIDER_LOCK = threading.RLock()


def get_default_embedding_provider(config: dict | None = None) -> EmbeddingProvider:
    """Return a process-wide provider so diary and media share one HTTP client.

    Callers with identical resolution inputs get the same instance; this keeps
    ``httpx.AsyncClient`` connection pooling intact and prevents a second
    provider (and second client) from being built per feature module.
    """
    from aya.env_config import load_dotenv_file

    load_dotenv_file()
    memory_cfg = config or {}
    endpoint = (
        os.environ.get("EMBEDDING_ENDPOINT", "").strip()
        or str(memory_cfg.get("embedding_endpoint") or "").strip()
        or os.environ.get("ENDPOINT", "").strip()
    )
    model = (
        os.environ.get("EMBEDDING_MODEL", "").strip()
        or str(memory_cfg.get("embedding_model") or "").strip()
        or DEFAULT_EMBEDDING_MODEL
    )
    api_key = (
        os.environ.get("EMBEDDING_API_KEY", "").strip()
        or str(memory_cfg.get("embedding_api_key") or "").strip()
        or os.environ.get("API_KEY", "").strip()
    )
    key = (endpoint, model, api_key)
    with _PROVIDER_LOCK:
        provider = _PROVIDER_CACHE.get(key)
        if provider is None:
            provider = build_embedding_provider(memory_cfg)
            _PROVIDER_CACHE[key] = provider
        return provider


def reset_default_embedding_provider() -> None:
    """Drop cached providers (tests, or after a config change)."""
    with _PROVIDER_LOCK:
        _PROVIDER_CACHE.clear()


__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_HASH_DIMENSIONS",
    "EmbeddingError",
    "EmbeddingProvider",
    "HashEmbeddingProvider",
    "OpenAICompatibleEmbeddingProvider",
    "build_embedding_provider",
    "get_default_embedding_provider",
    "reset_default_embedding_provider",
]
