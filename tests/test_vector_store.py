"""Tests for the persistent local vector store."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aya.memory.vector import LocalVectorStore, VectorPoint, VectorStoreError


def test_upsert_search_and_persistence(tmp_path: Path) -> None:
    path = tmp_path / "vectors.json"
    store = LocalVectorStore(path)

    async def run() -> None:
        await store.upsert(
            [
                VectorPoint("1", [1.0, 0.0], {"text": "first"}),
                VectorPoint("2", [0.0, 1.0], {"text": "second"}),
            ]
        )
        matches = await store.search([0.9, 0.1], limit=2)
        assert [match.entry_id for match in matches] == ["1", "2"]
        assert matches[0].payload["text"] == "first"
        assert await store.count() == 2

    asyncio.run(run())

    reopened = LocalVectorStore(path)
    assert asyncio.run(reopened.count()) == 2
    matches = asyncio.run(reopened.search([0.0, 1.0], limit=1))
    assert matches[0].entry_id == "2"


def test_delete_and_reset(tmp_path: Path) -> None:
    store = LocalVectorStore(tmp_path / "vectors.json")

    async def run() -> None:
        await store.upsert([VectorPoint("1", [1.0, 0.0])])
        await store.delete(["1"])
        assert await store.count() == 0
        await store.upsert([VectorPoint("2", [1.0, 0.0])])
        await store.reset()
        assert await store.count() == 0

    asyncio.run(run())


def test_dimension_mismatch_is_rejected(tmp_path: Path) -> None:
    store = LocalVectorStore(tmp_path / "vectors.json")

    async def run() -> None:
        await store.ensure_collection(2)
        with pytest.raises(VectorStoreError):
            await store.ensure_collection(3)

    asyncio.run(run())


def test_score_threshold_filters(tmp_path: Path) -> None:
    store = LocalVectorStore(tmp_path / "vectors.json")

    async def run() -> None:
        await store.upsert(
            [
                VectorPoint("close", [1.0, 0.0]),
                VectorPoint("far", [0.0, 1.0]),
            ]
        )
        matches = await store.search([1.0, 0.0], limit=5, score_threshold=0.5)
        assert [match.entry_id for match in matches] == ["close"]

    asyncio.run(run())
