"""Entity/fact memory graph over SQLite.

Deterministic extraction keeps this dependency-free and private. The graph is a
structured projection of diary Markdown, not a replacement for it.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

LOGGER = logging.getLogger("aya.memory.entities")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DB = _PROJECT_ROOT / "data" / "memory_graph.sqlite"

_NAME = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\b")
_MENTION = re.compile(r"@([A-Za-z0-9_]{3,})")
_TAG = re.compile(r"#([A-Za-z0-9_]{2,})")
_HEADING = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_PREF = re.compile(
    r"\b(?:my|his|her|their|andrew's|owner's)\s+"
    r"(favou?rite|preferred|likes?|loves?)\s+"
    r"([^\n.!?;]{2,80})",
    re.IGNORECASE,
)
_KEY_VALUE = re.compile(r"^\s*([A-Za-z][\w ]{1,30}):\s*([^\n]{1,160})\s*$", re.MULTILINE)
_WORD = re.compile(r"[\w']+")

_STOP_NAMES = {
    "I", "Aya", "The", "This", "That", "It", "He", "She", "They", "We",
    "You", "My", "His", "Her", "Their", "Our", "Its", "Monday", "Tuesday",
    "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "January",
    "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December", "Telegram", "Docker",
    "Note", "Summary", "User", "Aya's Diary",
}


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _title(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


class MemoryGraph:
    """SQLite-backed entities, facts and relations with importance decay."""

    def __init__(self, db_path: str | Path = _DEFAULT_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entities (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    type TEXT NOT NULL DEFAULT 'topic',
                    importance REAL NOT NULL DEFAULT 0.5,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_entity_name
                    ON entities(lower(name), type);
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    value TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.5,
                    source_entry_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY(entity_id) REFERENCES entities(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_fact_entity ON facts(entity_id);
                CREATE INDEX IF NOT EXISTS idx_fact_text ON facts(predicate, value);
                CREATE TABLE IF NOT EXISTS relations (
                    src_id TEXT NOT NULL,
                    dst_id TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'related',
                    weight REAL NOT NULL DEFAULT 1.0,
                    PRIMARY KEY(src_id, dst_id, kind)
                );
                """
            )

    def _entity_id(self, name: str, kind: str) -> str:
        return f"{kind[:2]}_{_norm(name)[:64]}"

    def note(
        self,
        name: str,
        kind: str,
        predicate: str,
        value: str,
        *,
        confidence: float = 0.6,
        source_entry_id: str = "",
    ) -> str:
        name = _title(name)
        predicate = _norm(predicate)
        value = str(value or "").strip()
        if not name or not predicate or not value:
            return ""
        now = time.time()
        entity_id = self._entity_id(name, kind)
        confidence = max(0.0, min(1.0, float(confidence)))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO entities(id, name, type, importance, created_at, updated_at)
                VALUES(?, ?, ?, 0.5, ?, ?)
                ON CONFLICT(lower(name), type) DO UPDATE SET
                    importance = MIN(1.0, entities.importance + 0.03),
                    updated_at = excluded.updated_at
                """,
                (entity_id, name, kind, now, now),
            )
            # Conflict handling: one current fact per (entity, predicate).  A new
            # mention refreshes the value and keeps the stronger confidence.
            row = conn.execute(
                "SELECT id, confidence FROM facts WHERE entity_id = ? AND predicate = ?",
                (entity_id, predicate),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO facts(entity_id, predicate, value, confidence,
                                      source_entry_id, created_at)
                    VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entity_id,
                        predicate,
                        value[:500],
                        confidence,
                        str(source_entry_id or ""),
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE facts
                    SET value = ?, confidence = ?, source_entry_id = ?, created_at = ?
                    WHERE id = ?
                    """,
                    (
                        value[:500],
                        max(float(row["confidence"]), confidence),
                        str(source_entry_id or ""),
                        now,
                        int(row["id"]),
                    ),
                )
        return entity_id

    def relate(
        self,
        src_id: str,
        dst_id: str,
        kind: str = "co_occurs",
        weight: float = 0.1,
    ) -> None:
        if not src_id or not dst_id or src_id == dst_id:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relations(src_id, dst_id, kind, weight)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(src_id, dst_id, kind) DO UPDATE SET
                    weight = relations.weight + excluded.weight
                """,
                (src_id, dst_id, kind, max(0.0, float(weight))),
            )

    def ingest_text(
        self,
        text: str,
        *,
        source_entry_id: str = "",
        source: str = "",
    ) -> int:
        """Extract entities and facts from one diary entry or message."""
        body = str(text or "").strip()
        if not body:
            return 0
        count = 0
        noted: list[str] = []

        def keep(entity_id: str) -> None:
            if entity_id and entity_id not in noted:
                noted.append(entity_id)

        for heading in _HEADING.findall(body):
            heading = heading.strip()
            if heading:
                keep(self.note(heading, "topic", "heading", heading, source_entry_id=source_entry_id))
                count += 1
        for mention in _MENTION.findall(body):
            keep(self.note(mention, "contact", "handle", "@" + mention, source_entry_id=source_entry_id))
            count += 1
        for tag in _TAG.findall(body):
            keep(self.note(tag, "topic", "tag", "#" + tag, source_entry_id=source_entry_id))
            count += 1
        for match in _PREF.finditer(body):
            target = match.group(2).strip(" ,.")
            if target:
                keep(self.note(target, "preference", "preferred", target, source_entry_id=source_entry_id))
                count += 1
        for key, value in _KEY_VALUE.findall(body):
            keep(self.note(key.strip(), "fact", _norm(key), value.strip(), source_entry_id=source_entry_id))
            count += 1
        for name in _NAME.findall(body):
            if name in _STOP_NAMES:
                continue
            keep(self.note(name, "entity", "mentioned_in", source or "diary", source_entry_id=source_entry_id))
            count += 1
        # Bounded co-occurrence edges make the graph usable without an embedding
        # model; only the first few entities per entry are connected.
        for index, src_id in enumerate(noted[:12]):
            for dst_id in noted[index + 1 : index + 6]:
                self.relate(src_id, dst_id)
        return count

    def ingest_entries(self, entries: Iterable[Any]) -> int:
        total = 0
        for entry in entries:
            text = getattr(entry, "text", "") or ""
            entry_id = str(getattr(entry, "entry_id", "") or "")
            source = str(getattr(entry, "metadata", {}).get("source") or "")
            total += self.ingest_text(text, source_entry_id=entry_id, source=source)
        return total

    def _score(self, row: sqlite3.Row, query_tokens: set[str], now: float) -> float:
        text = f"{row['name']} {row['predicate']} {row['value']}".casefold()
        words = set(_WORD.findall(text))
        hits = sum(1 for token in query_tokens if token in words or token in text)
        recency = math.exp(-max(0.0, now - float(row["created_at"])) / (86400.0 * 30.0))
        return (
            hits * 1.0
            + float(row["confidence"]) * 0.3
            + float(row["importance"]) * 0.4
            + recency * 0.2
        )

    def recall(self, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        tokens = [t for t in _WORD.findall((query or "").casefold()) if len(t) >= 2]
        token_set = set(tokens)
        now = time.time()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT e.name, e.type, e.importance, e.updated_at,
                       f.predicate, f.value, f.confidence, f.created_at
                FROM facts f JOIN entities e ON e.id = f.entity_id
                ORDER BY f.created_at DESC LIMIT 4000
                """
            ).fetchall()
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            score = self._score(row, token_set, now)
            if token_set and score <= 0.5:
                continue
            item = {
                "entity": row["name"],
                "type": row["type"],
                "predicate": row["predicate"],
                "value": row["value"],
                "confidence": round(float(row["confidence"]), 3),
                "score": 0.0,
            }
            duplicate = next(
                (
                    existing
                    for _, existing in scored
                    if existing["entity"] == item["entity"]
                    and existing["predicate"] == item["predicate"]
                    and existing["value"] == item["value"]
                ),
                None,
            )
            if duplicate is None:
                scored.append((score, item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        results = []
        for score, item in scored[: max(1, int(limit))]:
            item["score"] = round(score, 3)
            results.append(item)
        return results

    def graph(self, *, limit: int = 120) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            entities = conn.execute(
                "SELECT name, type, importance, updated_at FROM entities "
                "ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            facts = conn.execute(
                "SELECT e.name AS entity, f.predicate, f.value, f.confidence "
                "FROM facts f JOIN entities e ON e.id = f.entity_id "
                "ORDER BY f.created_at DESC LIMIT ?",
                (max(1, int(limit * 2)),),
            ).fetchall()
            relations = conn.execute(
                "SELECT e1.name AS src, e2.name AS dst, r.kind, r.weight "
                "FROM relations r "
                "JOIN entities e1 ON e1.id = r.src_id "
                "JOIN entities e2 ON e2.id = r.dst_id LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        nodes = [
            {
                "id": str(index),
                "name": row["name"],
                "type": row["type"],
                "importance": round(float(row["importance"]), 3),
            }
            for index, row in enumerate(entities)
        ]
        edges = [
            {"source": row["src"], "target": row["dst"], "kind": row["kind"]}
            for row in relations
        ]
        fact_nodes = [
            {
                "entity": row["entity"],
                "predicate": row["predicate"],
                "value": row["value"],
                "confidence": round(float(row["confidence"]), 3),
            }
            for row in facts
        ]
        return {"nodes": nodes, "edges": edges, "facts": fact_nodes}

    def consolidate(self, *, half_life_days: float = 30.0) -> dict[str, int]:
        """Decay stale entity importance and drop relations that faded away."""
        now = time.time()
        half_life = max(1.0, float(half_life_days)) * 86400.0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, updated_at, importance FROM entities"
            ).fetchall()
            for row in rows:
                age = max(0.0, now - float(row["updated_at"]))
                factor = math.exp(-age / half_life)
                importance = max(0.05, min(1.0, float(row["importance"]) * (0.5 + 0.5 * factor)))
                conn.execute(
                    "UPDATE entities SET importance = ? WHERE id = ?",
                    (importance, row["id"]),
                )
            conn.execute("DELETE FROM relations WHERE weight < 0.05")
            conn.execute(
                "DELETE FROM facts WHERE entity_id NOT IN (SELECT id FROM entities)"
            )
            return {
                "entities": int(conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]),
                "facts": int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]),
                "relations": int(conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]),
            }

    def stats(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            return {
                "entities": int(conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]),
                "facts": int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]),
                "relations": int(conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]),
            }


_DEFAULT_GRAPH: MemoryGraph | None = None
_DEFAULT_LOCK = threading.RLock()


def get_default_memory_graph() -> MemoryGraph:
    global _DEFAULT_GRAPH
    with _DEFAULT_LOCK:
        if _DEFAULT_GRAPH is None:
            _DEFAULT_GRAPH = MemoryGraph()
        return _DEFAULT_GRAPH


def configure_default_memory_graph(graph: MemoryGraph | None) -> None:
    global _DEFAULT_GRAPH
    with _DEFAULT_LOCK:
        _DEFAULT_GRAPH = graph


__all__ = [
    "MemoryGraph",
    "configure_default_memory_graph",
    "get_default_memory_graph",
]
