"""Vector memory primitives: embeddings plus Qdrant/local stores."""

from aya.memory.vector.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    EmbeddingError,
    EmbeddingProvider,
    HashEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
    build_embedding_provider,
    get_default_embedding_provider,
    reset_default_embedding_provider,
)
from aya.memory.vector.stores import (
    LocalVectorStore,
    QdrantVectorStore,
    VectorMatch,
    VectorPoint,
    VectorStore,
    VectorStoreError,
)

__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "EmbeddingError",
    "EmbeddingProvider",
    "HashEmbeddingProvider",
    "LocalVectorStore",
    "OpenAICompatibleEmbeddingProvider",
    "QdrantVectorStore",
    "VectorMatch",
    "VectorPoint",
    "VectorStore",
    "VectorStoreError",
    "build_embedding_provider",
    "get_default_embedding_provider",
    "reset_default_embedding_provider",
]
