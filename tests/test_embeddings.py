"""Tests for embedding providers."""

from __future__ import annotations

import asyncio
import json
import math

import httpx
import pytest

from aya.memory.vector import (
    EmbeddingError,
    HashEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
)


def test_hash_embedding_is_deterministic_and_unit_length() -> None:
    provider = HashEmbeddingProvider(dimensions=64)
    first = asyncio.run(provider.embed("Aya remembers the quiet mornings."))
    second = asyncio.run(provider.embed("Aya remembers the quiet mornings."))
    assert first == second
    assert len(first) == 64
    assert math.isclose(sum(value * value for value in first), 1.0, rel_tol=1e-6)


def test_hash_embedding_batch_preserves_order() -> None:
    provider = HashEmbeddingProvider(dimensions=32)
    vectors = asyncio.run(provider.embed_batch(["alpha", "beta", "gamma"]))
    assert len(vectors) == 3
    assert vectors[0] == asyncio.run(provider.embed("alpha"))


def test_openai_provider_parses_out_of_order_items() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["model"] == "test-model"
        assert payload["input"] == ["first", "second"]
        assert request.headers["Authorization"] == "Bearer secret"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            },
        )

    async def run() -> list[list[float]]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = OpenAICompatibleEmbeddingProvider(
            "http://router/v1", "test-model", "secret", client=client
        )
        try:
            return await provider.embed_batch(["first", "second"])
        finally:
            await client.aclose()

    assert asyncio.run(run()) == [[1.0, 0.0], [0.0, 1.0]]


def test_openai_provider_rejects_count_mismatch() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})

    async def run() -> None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = OpenAICompatibleEmbeddingProvider(
            "http://router", "test-model", client=client
        )
        try:
            with pytest.raises(EmbeddingError):
                await provider.embed_batch(["one", "two"])
        finally:
            await client.aclose()

    asyncio.run(run())


def test_embedding_url_normalization() -> None:
    provider = OpenAICompatibleEmbeddingProvider("http://router/v1/", "m")
    assert provider.url == "http://router/v1/embeddings"
    other = OpenAICompatibleEmbeddingProvider(
        "http://router/v1/embeddings", "m"
    )
    assert other.url == "http://router/v1/embeddings"
    asyncio.run(provider.aclose())
    asyncio.run(other.aclose())
