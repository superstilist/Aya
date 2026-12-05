"""Aya's memory system: diary storage plus vector search."""

from aya.memory.diary import (
    DiaryConsolidator,
    DiaryEngine,
    DiaryEntry,
    DiaryRetriever,
    DiaryStorage,
    DiaryVectorIndex,
    RetrievalResult,
    build_diary_engine,
    configure_default_engine,
    get_default_engine,
)
from aya.memory.vector import (
    EmbeddingError,
    EmbeddingProvider,
    HashEmbeddingProvider,
    LocalVectorStore,
    OpenAICompatibleEmbeddingProvider,
    QdrantVectorStore,
    VectorMatch,
    VectorPoint,
    VectorStoreError,
)

__all__ = [
    "DiaryConsolidator",
    "DiaryEngine",
    "DiaryEntry",
    "DiaryRetriever",
    "DiaryStorage",
    "DiaryVectorIndex",
    "EmbeddingError",
    "EmbeddingProvider",
    "HashEmbeddingProvider",
    "LocalVectorStore",
    "OpenAICompatibleEmbeddingProvider",
    "QdrantVectorStore",
    "RetrievalResult",
    "VectorMatch",
    "VectorPoint",
    "VectorStoreError",
    "build_diary_engine",
    "configure_default_engine",
    "get_default_engine",
]
