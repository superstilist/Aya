"""
Aya Diary System
Embedding-indexed memory with cosine similarity search for RAG.
"""

import json
import time
import hashlib
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any
from datetime import datetime

import numpy as np
import re

from config import get_config
from src.chat_provider import ChatProvider, EmbeddingResponse

logger = logging.getLogger("aya.diary")


@dataclass
class DiaryEntry:
    id: str
    text: str
    embedding: List[float]
    confidence: float = 0.5
    score: float = 0.0
    usage_count: int = 0
    last_used: str = "never"
    created_at: str = ""
    tags: List[str] = field(default_factory=list)


class Diary:
    """Embedding-indexed diary for long-term memory via RAG."""

    def __init__(self, chat_provider: ChatProvider):
        self.config = get_config()
        self.chat_provider = chat_provider
        self.save_path = Path(self.config.diary.save_path)
        self.save_path.mkdir(parents=True, exist_ok=True)
        self._entries: List[DiaryEntry] = []
        self._index: Dict[str, DiaryEntry] = {}
        self._load_all()

    def _load_all(self):
        """Load all diary entries: new .md format (frontmatter + body) and legacy .json."""
        loaded_ids = set()
        for file_path in self.save_path.glob("*.md"):
            try:
                meta, body = self._parse_frontmatter(file_path.read_text(encoding="utf-8"))
                entry = DiaryEntry(
                    id=meta.get("id", file_path.stem),
                    text=body.strip(),
                    embedding=meta.get("embedding", []),
                    confidence=float(meta.get("confidence", 0.5)),
                    score=float(meta.get("score", 0.0)),
                    usage_count=int(meta.get("usage_count", 0)),
                    last_used=meta.get("last_used", "never"),
                    created_at=meta.get("created_at", ""),
                    tags=meta.get("tags", []),
                )
                self._entries.append(entry)
                self._index[entry.id] = entry
                loaded_ids.add(entry.id)
            except Exception as e:
                logger.error(f"Failed to load diary entry {file_path}: {e}")

        for file_path in self.save_path.glob("*.json"):
            if file_path.stem in loaded_ids:
                continue
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
                entry = DiaryEntry(
                    id=data["id"],
                    text=data["text"],
                    embedding=data["embedding"],
                    confidence=data.get("confidence", 0.5),
                    score=data.get("score", 0.0),
                    usage_count=data.get("usage_count", 0),
                    last_used=data.get("last_used", "never"),
                    created_at=data.get("created_at", ""),
                    tags=data.get("tags", []),
                )
                self._entries.append(entry)
                self._index[entry.id] = entry
            except Exception as e:
                logger.error(f"Failed to load diary entry {file_path}: {e}")

        logger.info(f"Loaded {len(self._entries)} diary entries")

    def _generate_id(self, text: str) -> str:
        """Generate a unique ID for a diary entry."""
        hash_input = f"{text}{time.time()}"
        return hashlib.sha256(hash_input.encode()).hexdigest()[:16]

    @staticmethod
    def _parse_frontmatter(text: str):
        """Parse a simple YAML-frontmatter Markdown file -> (meta dict, body)."""
        if not text.startswith("---"):
            return {}, text
        lines = text.splitlines()
        end = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end = i
                break
        if end is None:
            return {}, text
        meta = {}
        for line in lines[1:end]:
            if ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip()
                if key in ("embedding", "tags"):
                    try:
                        meta[key] = json.loads(value)
                    except Exception:
                        meta[key] = [] if key == "embedding" else []
                else:
                    meta[key] = value
        body = chr(10).join(lines[end + 1:])
        return meta, body

    @staticmethod
    def _clean_text(text: str) -> str:
        """Normalize diary text: drop labels/code fences, collapse whitespace,
        strip control chars. Keeps only clean, readable content."""
        if not text:
            return ""
        t = text.strip()
        if t.startswith("```"):
            t = t[3:]
            if t.endswith("```"):
                t = t[:-3]
            t = t.strip()
            nl = t.find(chr(10))
            if nl != -1:
                first = t[:nl].strip()
                if 0 < len(first) <= 20 and " " not in first:
                    t = t[nl + 1:].strip()
        t = re.sub(r"^(diary\s*entry|diary|entry)\s*[:\-]\s*", "", t, flags=re.IGNORECASE).strip()
        if len(t) >= 2 and ((t[0] == chr(34) and t[-1] == chr(34)) or (t[0] == chr(39) and t[-1] == chr(39))):
            t = t[1:-1].strip()
        t = re.sub(r"\n{3,}", chr(10) + chr(10), t)
        t = "".join(ch for ch in t if ch in (chr(10), chr(9)) or ord(ch) >= 32)
        return t.strip()

    async def add_entry(self, text: str, confidence: float = 0.5) -> DiaryEntry:
        """Add a new diary entry: cleaned to technical-only Markdown + embedding."""
        text = self._clean_text(text)
        if not text:
            logger.warning("Diary entry empty after cleaning; skipping")
            return None

        entry_id = self._generate_id(text)

        embedding_resp = await self.chat_provider.embedding(text)

        entry = DiaryEntry(
            id=entry_id,
            text=text,
            embedding=embedding_resp.embedding,
            confidence=confidence,
            created_at=datetime.now().isoformat(),
        )

        self._entries.append(entry)
        self._index[entry.id] = entry

        await self._save_entry(entry)
        logger.info(f"Added diary entry: {entry_id}")
        return entry

    async def add_entries_from_summary(self, summary: str) -> List[DiaryEntry]:
        """Parse a summary (separated by ---) and add each as a diary entry."""
        entries = []
        parts = [p.strip() for p in summary.split("---") if p.strip()]

        for part in parts:
            entry = await self.add_entry(part, confidence=0.5)
            if entry is not None:
                entries.append(entry)

        logger.info(f"Added {len(entries)} diary entries from summary")
        return entries

    async def search(self, query: str, top_k: Optional[int] = None) -> List[DiaryEntry]:
        """Search diary entries by cosine similarity."""
        top_k = top_k or self.config.diary.max_relevant_entries

        if not self._entries:
            return []

        query_resp = await self.chat_provider.embedding(query)
        query_vec = np.array(query_resp.embedding)

        scored_entries = []
        for entry in self._entries:
            entry_vec = np.array(entry.embedding)
            similarity = self._cosine_similarity(query_vec, entry_vec)

            weighted_score = similarity * entry.confidence
            scored_entries.append((weighted_score, entry))

        scored_entries.sort(key=lambda x: x[0], reverse=True)

        results = []
        for score, entry in scored_entries[:top_k]:
            entry.score = score
            entry.usage_count += 1
            entry.last_used = datetime.now().isoformat()
            results.append(entry)

        return results

    def _cosine_similarity(self, a: np.ndarray, b: np.ndarray) -> float:
        """Compute cosine similarity between two vectors."""
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return float(np.dot(a, b) / (norm_a * norm_b))

    async def _save_entry(self, entry: DiaryEntry):
        """Save a single diary entry as a Markdown file with frontmatter metadata."""
        file_path = self.save_path / f"{entry.id}.md"
        nl = chr(10)
        front = nl.join([
            "---",
            f"id: {entry.id}",
            f"created_at: {entry.created_at}",
            f"confidence: {entry.confidence}",
            f"score: {entry.score}",
            f"usage_count: {entry.usage_count}",
            f"last_used: {entry.last_used}",
            f"tags: {json.dumps(entry.tags, ensure_ascii=False)}",
            f"embedding: {json.dumps(entry.embedding)}",
            "---",
            "",
            entry.text,
        ])
        file_path.write_text(front, encoding="utf-8")

    async def save_all(self):
        """Save all entries to disk."""
        for entry in self._entries:
            await self._save_entry(entry)
        logger.info(f"Saved {len(self._entries)} diary entries")

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    def get_recent(self, count: int = 5) -> List[DiaryEntry]:
        """Get most recently created entries."""
        sorted_entries = sorted(
            self._entries,
            key=lambda e: e.created_at,
            reverse=True,
        )
        return sorted_entries[:count]
