"""Persistent media vault with SQLite metadata and optional Qdrant embeddings."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aya.media.vault")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VAULT_DIR = _PROJECT_ROOT / "data" / "media_vault"
_VALID_KINDS = {"image", "video", "audio", "gif", "sticker"}
_KIND_SUBDIR = {
    "image": "images",
    "video": "videos",
    "audio": "audio",
    "gif": "gifs",
    "sticker": "stickers",
}

_DEFAULT_VAULT: MediaVault | None = None
_DEFAULT_LOCK = threading.RLock()


@dataclass(slots=True)
class MediaRecord:
    media_id: str
    sha256: str
    kind: str
    path: str
    caption: str = ""
    tags: str = ""
    emoji: str = ""
    chat_id: int = 0
    visibility: str = "private"
    telegram_file_id: str = ""
    created_at: float = 0.0
    usage_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MediaVault:
    """Stores deduplicated media assets in SQLite + optional vector search."""

    def __init__(
        self,
        vault_dir: str | Path = DEFAULT_VAULT_DIR,
        *,
        vector_store: Any | None = None,
        embedder: Any | None = None,
    ) -> None:
        self.vault_dir = Path(vault_dir).resolve()
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        for sub in _KIND_SUBDIR.values():
            (self.vault_dir / sub).mkdir(parents=True, exist_ok=True)
        self.db_path = self.vault_dir / "media.db"
        self._lock = threading.RLock()
        self._vector_store = vector_store
        self._embedder = embedder
        # Guards lazy backend construction and the "collection exists" flag so
        # concurrent indexers do not build duplicate clients or re-issue
        # GET /collections on every single point.
        self._backend_lock = threading.RLock()
        self._collection_ready = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS media_items (
                    media_id TEXT PRIMARY KEY,
                    sha256 TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL,
                    path TEXT NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    emoji TEXT NOT NULL DEFAULT '',
                    chat_id INTEGER NOT NULL DEFAULT 0,
                    visibility TEXT NOT NULL DEFAULT 'private',
                    telegram_file_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0,
                    usage_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_kind ON media_items(kind)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_chat ON media_items(chat_id)"
            )

    @staticmethod
    def _sha256(file_path: Path) -> str:
        digest = hashlib.sha256()
        with file_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _resolve_path(self, raw: str) -> str:
        """Map legacy host-absolute paths onto this vault's real directory.

        Media ingested before containerization stores paths like
        ``C:\\...\\data\\media_vault\\gifs\\x.mp4``; the vault now lives at
        ``/app/data/media_vault``. Keep the vault-relative tail when the file
        exists there, otherwise return the stored path unchanged.
        """
        text = str(raw or "")
        path = Path(text)
        if path.is_absolute() and self._is_inside_vault(path):
            return text
        parts = [part for part in re.split(r"[\\/]+", text) if part]
        if len(parts) > 1 and len(parts[0]) == 2 and parts[0].endswith(":"):
            parts = parts[1:]
        filename = parts[-1] if parts else path.name
        if "media_vault" in parts:
            candidate = self.vault_dir.joinpath(*parts[parts.index("media_vault") + 1:])
            if candidate.is_file():
                return str(candidate)
        for sub in _KIND_SUBDIR.values():
            candidate = self.vault_dir / sub / filename
            if candidate.is_file():
                return str(candidate)
        return text

    def _row_to_record(self, row: sqlite3.Row) -> MediaRecord:
        return MediaRecord(
            media_id=str(row["media_id"]),
            sha256=str(row["sha256"]),
            kind=str(row["kind"]),
            path=self._resolve_path(str(row["path"])),
            caption=str(row["caption"] or ""),
            tags=str(row["tags"] or ""),
            emoji=str(row["emoji"] or ""),
            chat_id=int(row["chat_id"] or 0),
            visibility=str(row["visibility"] or "private"),
            telegram_file_id=str(row["telegram_file_id"] or ""),
            created_at=float(row["created_at"] or 0.0),
            usage_count=int(row["usage_count"] or 0),
        )

    def _is_inside_vault(self, candidate: Path) -> bool:
        try:
            candidate.resolve().relative_to(self.vault_dir)
            return True
        except ValueError:
            return False

    def save_media(
        self,
        source_path: str | Path,
        *,
        kind: str = "image",
        caption: str = "",
        tags: str = "",
        emoji: str = "",
        chat_id: int = 0,
        visibility: str | None = None,
        telegram_file_id: str = "",
    ) -> MediaRecord:
        """Copy media into vault (deduplicated by SHA256) and save metadata."""
        src = Path(source_path).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"media source not found: {src}")
        resolved_kind = kind.strip().lower()
        if resolved_kind not in _VALID_KINDS:
            raise ValueError(f"unsupported media kind: {kind}")
        if int(chat_id or 0) == 777000:
            raise ValueError("refusing to store Telegram service account media")

        vis = visibility or ("shared" if resolved_kind in {"gif", "sticker"} else "private")
        if vis not in {"private", "shared"}:
            vis = "private"

        sha = self._sha256(src)
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM media_items WHERE sha256 = ?", (sha,)
            ).fetchone()
            if existing is not None:
                rec = self._row_to_record(existing)
                new_caption = caption.strip() or rec.caption
                new_tags = tags.strip() or rec.tags
                new_emoji = emoji.strip() or rec.emoji
                if (new_caption, new_tags, new_emoji) != (rec.caption, rec.tags, rec.emoji):
                    conn.execute(
                        "UPDATE media_items SET caption = ?, tags = ?, emoji = ? WHERE media_id = ?",
                        (new_caption, new_tags, new_emoji, rec.media_id),
                    )
                    rec.caption, rec.tags, rec.emoji = new_caption, new_tags, new_emoji
                return rec

            media_id = f"{resolved_kind[:3]}_{sha[:12]}"
            ext = src.suffix.lower() or {
                "image": ".png",
                "video": ".mp4",
                "gif": ".mp4",
                "sticker": ".webp",
            }[resolved_kind]
            dest = self.vault_dir / _KIND_SUBDIR[resolved_kind] / f"{media_id}{ext}"
            if src != dest:
                shutil.copy2(src, dest)
            now = time.time()
            conn.execute(
                """
                INSERT INTO media_items (
                    media_id, sha256, kind, path, caption, tags, emoji,
                    chat_id, visibility, telegram_file_id, created_at, usage_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    media_id,
                    sha,
                    resolved_kind,
                    str(dest),
                    caption.strip()[:600],
                    tags.strip()[:300],
                    emoji.strip()[:32],
                    int(chat_id or 0),
                    vis,
                    str(telegram_file_id or ""),
                    now,
                ),
            )
            return MediaRecord(
                media_id=media_id,
                sha256=sha,
                kind=resolved_kind,
                path=str(dest),
                caption=caption.strip()[:600],
                tags=tags.strip()[:300],
                emoji=emoji.strip()[:32],
                chat_id=int(chat_id or 0),
                visibility=vis,
                telegram_file_id=str(telegram_file_id or ""),
                created_at=now,
                usage_count=0,
            )

    def get(self, media_id: str) -> MediaRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM media_items WHERE media_id = ?", (str(media_id or "").strip(),)
            ).fetchone()
            if row is None:
                return None
            rec = self._row_to_record(row)
            if not self._is_inside_vault(Path(rec.path)):
                return None
            return rec

    def list_items(
        self,
        *,
        kind: str | None = None,
        chat_id: int | None = None,
        owner: bool = True,
        limit: int = 50,
    ) -> list[MediaRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if kind and kind.strip().lower() in _VALID_KINDS:
            clauses.append("kind = ?")
            params.append(kind.strip().lower())
        if not owner:
            if chat_id:
                clauses.append("(visibility = 'shared' OR chat_id = ?)")
                params.append(int(chat_id))
            else:
                clauses.append("visibility = 'shared'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        # TDLib rejects video stickers as inputMessageSticker; prefer webp/tgs.
        sql = (
            f"SELECT * FROM media_items {where} ORDER BY "
            "CASE WHEN path LIKE '%.webp' OR path LIKE '%.tgs' THEN 0 ELSE 1 END, "
            "created_at DESC LIMIT ?"
        )
        params.append(max(1, min(int(limit), 200)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_record(r) for r in rows]

    def increment_usage(self, media_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE media_items SET usage_count = usage_count + 1 WHERE media_id = ?",
                (media_id,),
            )

    @staticmethod
    def _embed_text(record: MediaRecord) -> str:
        parts = [record.kind, record.caption, record.tags, record.emoji]
        return " | ".join(p.strip() for p in parts if p and p.strip())

    @staticmethod
    def _visual_data_url(record: MediaRecord) -> str | None:
        """Return a PNG data URL for any visual media record (image/gif/sticker/video)."""
        if record.kind not in {"image", "gif", "sticker", "video"}:
            return None
        path = Path(record.path)
        if not path.is_file():
            return None
        try:
            from aya.media.processor import prepare_visual
            from aya.media.recent import cached_visual

            url = cached_visual(path, kind=record.kind)
            if url:
                return url
            data = prepare_visual(path, kind=record.kind)
            return str(data.get("data_url") or "") or None
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("visual data_url unavailable for %s: %s", record.media_id, exc)
            return None

    def _ensure_vector_backends(self) -> tuple[Any, Any] | tuple[None, None]:
        """Build the Qdrant store + embedder exactly once, even under contention."""
        if self._vector_store is not None and self._embedder is not None:
            return self._vector_store, self._embedder
        with self._backend_lock:
            if self._vector_store is not None and self._embedder is not None:
                return self._vector_store, self._embedder
            try:
                from aya.core.config import ConfigManager
                from aya.memory.vector import QdrantVectorStore, get_default_embedding_provider

                cfg = ConfigManager()
                mem = cfg.get_nested("memory", default={}) or {}
                qdrant_url = os.environ.get("QDRANT_URL", "").strip() or str(
                    mem.get("qdrant_url") or "http://localhost:6333"
                )
                qdrant_key = os.environ.get("QDRANT_API_KEY", "").strip() or str(
                    mem.get("qdrant_api_key") or ""
                )
                embedder = get_default_embedding_provider(mem)
                store = QdrantVectorStore(
                    qdrant_url, "aya_media", api_key=qdrant_key, timeout=15.0
                )
                self._embedder = embedder
                self._vector_store = store
                return store, embedder
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Media vector backend unavailable: %s", exc)
                return None, None

    async def _ensure_collection_once(self, store: Any, dimensions: int) -> None:
        """Create/verify the collection a single time per vault instance."""
        if self._collection_ready:
            return
        with self._backend_lock:
            if self._collection_ready:
                return
            await store.ensure_collection(dimensions)
            self._collection_ready = True

    async def index_record(self, record: MediaRecord) -> bool:
        """Index one media record (image + metadata) into Qdrant `aya_media`."""
        return await self.index_records([record]) == 1

    async def index_records(self, records: list[MediaRecord]) -> int:
        """Index many media records with multimodal image embeddings when supported."""
        payload_records: list[tuple[MediaRecord, str, str | None]] = []
        for record in records:
            text = self._embed_text(record)
            image_url = self._visual_data_url(record)
            if text or image_url:
                payload_records.append((record, text, image_url))
        if not payload_records:
            return 0
        store, embedder = self._ensure_vector_backends()
        if store is None or embedder is None:
            return 0
        try:
            from aya.memory.vector.stores import VectorPoint

            vectors: list[list[float]] = []
            if hasattr(embedder, "embed_multimodal") and any(
                url for _, _, url in payload_records
            ):
                multimodal_inputs: list[str | list[dict[str, object]]] = []
                for _, text, image_url in payload_records:
                    if image_url:
                        parts: list[dict[str, object]] = []
                        if text:
                            parts.append({"type": "text", "text": text})
                        parts.append({"type": "image_url", "image_url": {"url": image_url}})
                        multimodal_inputs.append(parts)
                    else:
                        multimodal_inputs.append(text)
                try:
                    vectors = await embedder.embed_multimodal(multimodal_inputs)
                except Exception as exc:  # noqa: BLE001 - fall back to text-only embeddings
                    LOGGER.debug(
                        "Multimodal media embedding failed, falling back to text: %s", exc
                    )
                    vectors = []
            if not vectors:
                texts = [text or record.kind for record, text, _ in payload_records]
                if hasattr(embedder, "embed_batch"):
                    vectors = await embedder.embed_batch(texts)
                else:
                    vectors = [await embedder.embed(text) for text in texts]
            pairs = [
                (record, vector)
                for (record, _, _), vector in zip(payload_records, vectors)
                if vector
            ]
            if not pairs:
                return 0
            await self._ensure_collection_once(store, len(pairs[0][1]))
            await store.upsert(
                [
                    VectorPoint(
                        entry_id=record.media_id,
                        vector=vector,
                        payload={
                            "media_id": record.media_id,
                            "kind": record.kind,
                            "caption": record.caption,
                            "tags": record.tags,
                            "emoji": record.emoji,
                            "chat_id": record.chat_id,
                            "visibility": record.visibility,
                        },
                    )
                    for record, vector in pairs
                ]
            )
            return len(pairs)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Media vector upsert failed for %d record(s): %s", len(records), exc)
            return 0

    async def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        chat_id: int | None = None,
        owner: bool = True,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Semantic + lexical media search scoped by visibility."""
        q = str(query or "").strip()
        candidates = self.list_items(kind=kind, chat_id=chat_id, owner=owner, limit=200)
        if not candidates:
            return []
        by_id = {c.media_id: c for c in candidates}
        scores: dict[str, float] = {}

        if q:
            store, embedder = self._ensure_vector_backends()
            if store is not None and embedder is not None:
                try:
                    if hasattr(embedder, "embed_batch"):
                        vecs = await embedder.embed_batch([q])
                    else:
                        vecs = [await embedder.embed(q)]
                    if vecs and vecs[0]:
                        matches = await store.search(vecs[0], limit=max(10, limit * 3))
                        for m in matches:
                            if m.entry_id in by_id:
                                scores[m.entry_id] = max(scores.get(m.entry_id, 0.0), float(m.score))
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("Media semantic search fallback to lexical: %s", exc)

            q_tokens = {t for t in q.casefold().split() if len(t) >= 2}
            for rec in candidates:
                haystack = self._embed_text(rec).casefold()
                if q.casefold() in haystack:
                    lex = 0.85
                elif q_tokens:
                    hits = sum(1 for tok in q_tokens if tok in haystack)
                    lex = hits / len(q_tokens) * 0.75
                else:
                    lex = 0.0
                if lex > 0:
                    scores[rec.media_id] = max(scores.get(rec.media_id, 0.0), lex)

        if not q:
            ranked = candidates[: max(1, int(limit))]
            return [dict(r.to_dict(), score=1.0) for r in ranked]

        ordered_ids = sorted(
            [mid for mid, sc in scores.items() if sc > 0.15],
            key=lambda mid: (scores[mid], by_id[mid].created_at),
            reverse=True,
        )[: max(1, int(limit))]
        return [dict(by_id[mid].to_dict(), score=round(scores[mid], 4)) for mid in ordered_ids]


def get_default_media_vault() -> MediaVault:
    global _DEFAULT_VAULT
    with _DEFAULT_LOCK:
        if _DEFAULT_VAULT is None:
            _DEFAULT_VAULT = MediaVault()
        return _DEFAULT_VAULT


def configure_default_media_vault(vault: MediaVault | None) -> None:
    global _DEFAULT_VAULT
    with _DEFAULT_LOCK:
        _DEFAULT_VAULT = vault


__all__ = [
    "DEFAULT_VAULT_DIR",
    "MediaRecord",
    "MediaVault",
    "configure_default_media_vault",
    "get_default_media_vault",
]
