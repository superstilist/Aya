"""Diary retrieval: semantic search with a lexical fallback and reranking."""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field

from aya.memory.diary.index import DiaryVectorIndex
from aya.memory.diary.models import DiaryEntry
from aya.memory.diary.storage import DiaryStorage

LOGGER = logging.getLogger("aya.memory.diary.retriever")

_STOPWORDS = {
    "the", "and", "for", "are", "but", "not", "you", "your", "with", "from",
    "this", "that", "was", "were", "have", "has", "had", "she", "her", "him",
    "his", "they", "them", "what", "when", "where", "who", "how", "why", "all",
    "can", "will", "would", "could", "should", "about", "into", "out", "just",
    "like", "than", "then", "there", "their", "been", "being", "very", "too",
    "aya", "i'm", "it's", "don't", "didn't", "doesn't",
}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[\w']+", (text or "").lower())
    return {word for word in words if len(word) >= 3 and word not in _STOPWORDS}


def _overlap_count(left: set[str], right: set[str]) -> int:
    """Count shared tokens, treating long words with a shared prefix as a match."""
    count = 0
    for token in left:
        if token in right:
            count += 1
        elif len(token) >= 5 and any(
            token[:5] == other[:5] for other in right
        ):
            count += 1
    return count


@dataclass(slots=True)
class RetrievalResult:
    entry: DiaryEntry
    similarity: float
    confidence: float
    recency: float
    usage: float
    final_score: float
    rank: int | None = None


@dataclass(slots=True)
class DiaryRetriever:
    storage: DiaryStorage = field(default_factory=DiaryStorage)
    index: DiaryVectorIndex | None = None
    semantic_weight: float = 0.60
    confidence_weight: float = 0.15
    recency_weight: float = 0.20
    usage_weight: float = 0.05
    half_life_seconds: float = 86400 * 30
    # Relevance floor for a diary entry to be injected into chat. Embedding
    # models such as Gemini give unrelated text a fairly high cosine baseline
    # (~0.5), so the old 0.08 floor returned the entire diary for every query.
    min_similarity: float = 0.65
    min_score: float = 0.35

    @staticmethod
    def lexical_similarity(left: str, right: str) -> float:
        left_tokens = _tokens(left)
        right_tokens = _tokens(right)
        if not left_tokens or not right_tokens:
            return 0.0
        overlap = _overlap_count(left_tokens, right_tokens)
        if not overlap:
            return 0.0
        return (2.0 * overlap) / (len(left_tokens) + len(right_tokens))

    async def _semantic_scores(
        self,
        query: str,
        *,
        limit: int,
        memory_types: list[str] | None,
    ) -> dict[str, float]:
        if self.index is None:
            return {}
        try:
            matches = await self.index.search(
                query, limit=limit, memory_types=memory_types
            )
        except Exception as exc:  # noqa: BLE001 - retrieval must never crash chat
            LOGGER.warning("Semantic diary search unavailable: %s", exc)
            return {}
        return {
            match.entry_id: max(0.0, float(match.score))
            for match in matches
            if match.score > 0.0
        }

    async def search(
        self,
        query: str,
        *,
        top_k: int = 10,
        threshold: float | None = None,
        similarity_threshold: float | None = None,
        memory_types: list[str] | None = None,
    ) -> list[RetrievalResult]:
        """Return the most relevant diary entries for a query."""
        if not query.strip():
            return []
        entries = self.storage.list_all()
        if not entries:
            return []

        semantic = await self._semantic_scores(
            query,
            limit=max(top_k * 4, 24),
            memory_types=memory_types,
        )
        query_tokens = _tokens(query)
        # Keep the legacy weighted-score threshold; use a separate cosine floor
        # because embedding models return a high baseline for unrelated text.
        score_threshold = self.min_score if threshold is None else float(threshold)
        similarity_floor = (
            self.min_similarity
            if similarity_threshold is None
            else float(similarity_threshold)
        )
        now = time.time()
        results: list[RetrievalResult] = []

        for entry in entries:
            if memory_types and entry.memory_type not in memory_types:
                continue
            semantic_score = semantic.get(entry.entry_id, 0.0)
            lexical_score = self._lexical_score(query_tokens, entry.text)
            similarity = max(semantic_score, lexical_score)
            if similarity < similarity_floor:
                continue

            confidence = max(0.0, min(float(entry.confidence), 1.0))
            age = max(0.0, now - float(entry.created_at))
            recency = math.exp(-age / max(1.0, self.half_life_seconds))
            usage = (
                min(1.0, math.log1p(entry.usage_count) / math.log(100))
                if entry.usage_count > 0
                else 0.0
            )
            final_score = (
                similarity * self.semantic_weight
                + confidence * self.confidence_weight
                + recency * self.recency_weight
                + usage * self.usage_weight
            )
            if final_score < score_threshold:
                continue
            results.append(
                RetrievalResult(
                    entry=entry,
                    similarity=round(similarity, 4),
                    confidence=confidence,
                    recency=round(recency, 4),
                    usage=round(usage, 4),
                    final_score=round(min(1.0, final_score), 4),
                )
            )

        results.sort(key=lambda result: result.final_score, reverse=True)
        top = results[: max(0, int(top_k))]
        for position, result in enumerate(top, start=1):
            result.rank = position
        return top

    def _lexical_score(self, query_tokens: set[str], text: str) -> float:
        if not query_tokens:
            return 0.0
        text_tokens = _tokens(text)
        if not text_tokens:
            return 0.0
        overlap = _overlap_count(query_tokens, text_tokens)
        if not overlap:
            return 0.0
        return overlap / math.sqrt(len(query_tokens) * len(text_tokens))

    async def find_related(
        self,
        entry: DiaryEntry,
        entries: list[DiaryEntry],
        *,
        similarity_threshold: float = 0.86,
        lexical_threshold: float = 0.55,
        limit: int = 12,
    ) -> list[DiaryEntry]:
        """Find candidates for consolidation, preferring semantic matches."""
        candidates = {
            other.entry_id: other
            for other in entries
            if other.entry_id != entry.entry_id
        }
        if not candidates:
            return []
        semantic = await self._semantic_scores(
            entry.text, limit=max(limit * 2, 20), memory_types=None
        )
        related: list[DiaryEntry] = []
        for other in candidates.values():
            if other.memory_type != entry.memory_type:
                continue
            semantic_score = semantic.get(other.entry_id)
            semantic_hit = (
                semantic_score is not None
                and semantic_score >= similarity_threshold
            )
            lexical_hit = (
                self.lexical_similarity(entry.text, other.text)
                >= lexical_threshold
            )
            if semantic_hit or lexical_hit:
                related.append(other)
        related.sort(key=lambda other: other.created_at)
        return related[:limit]


__all__ = ["DiaryRetriever", "RetrievalResult"]
