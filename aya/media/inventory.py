"""Overview of every piece of media Aya has, so she can actually see her library.

Two sources are merged:

* the vault database (indexed images/videos/GIFs/stickers with captions);
* files on disk in the vault directory and the media download temp area, which
  catch anything the index missed (a crash between copy and commit, a manual
  drop, a half-finished import).

The result is deliberately compact: one row per item with just enough to
recognise it, plus totals by kind and by size.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aya.media.inventory")

_MEDIA_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff", ".tga",
    ".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".wmv",
    ".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".aac", ".wma",
    ".tgs",
}


def _human_size(num_bytes: float) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _kind_of(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".tgs":
        return "sticker"
    if suffix == ".gif":
        return "gif"
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tga"}:
        return "image"
    if suffix in {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".wmv"}:
        return "video"
    if suffix in {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".aac", ".wma"}:
        return "audio"
    return "other"


def _vault_rows(vault: Any, *, limit: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        items = vault.list_items(limit=limit)
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Vault listing failed: %s", exc)
        return rows
    for record in items:
        rows.append(
            {
                "source": "vault",
                "media_id": getattr(record, "media_id", ""),
                "kind": getattr(record, "kind", "") or "image",
                "path": str(getattr(record, "path", "")),
                "caption": str(getattr(record, "caption", "") or "")[:160],
                "created_at": float(getattr(record, "created_at", 0) or 0),
                "usage": int(getattr(record, "usage_count", 0) or 0),
            }
        )
    return rows


def _scan_dirs(roots: list[Path], *, limit: int) -> list[dict[str, Any]]:
    """Files on disk that are not in the vault index."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        try:
            entries = list(root.rglob("*"))
        except OSError:
            continue
        for path in entries:
            try:
                if not path.is_file():
                    continue
                if path.suffix.lower() not in _MEDIA_SUFFIXES:
                    continue
                resolved = str(path.resolve())
                if resolved in seen:
                    continue
                seen.add(resolved)
                stat = path.stat()
                found.append(
                    {
                        "source": "disk",
                        "media_id": "",
                        "kind": _kind_of(path),
                        "path": resolved,
                        "caption": "",
                        "created_at": float(stat.st_mtime),
                        "usage": 0,
                        "bytes": int(stat.st_size),
                    }
                )
            except OSError:
                continue
    found.sort(key=lambda row: row["created_at"], reverse=True)
    return found[:limit]


def inventory(*, limit: int = 60, include_disk: bool = True) -> dict[str, Any]:
    """Return a compact, honest picture of the media Aya currently has."""
    from aya.media.vault import get_default_media_vault

    vault = get_default_media_vault()
    # Ask for everything: list_items() sorts stickers first and caps at the
    # limit, which would hide the newest photos behind old stickers.
    rows = _vault_rows(vault, limit=200)
    known_paths = {str(Path(row["path"]).resolve()) for row in rows if row["path"]}

    if include_disk:
        roots = [Path(getattr(vault, "vault_dir", "") or "")]
        extra = _scan_dirs([r for r in roots if str(r)], limit=200)
        for row in extra:
            if row["path"] not in known_paths:
                rows.append(row)

    rows.sort(key=lambda row: row["created_at"], reverse=True)
    rows = rows[: max(1, int(limit))]

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1

    total_bytes = 0
    for row in rows:
        if row.get("bytes"):
            total_bytes += int(row["bytes"])
            continue
        try:
            total_bytes += Path(row["path"]).stat().st_size
        except OSError:
            pass

    for row in rows:
        row["created_at_human"] = (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(row["created_at"]))
            if row.get("created_at")
            else ""
        )
    return {
        "total": len(rows),
        "by_kind": counts,
        "total_size": _human_size(total_bytes),
        "items": rows,
    }


__all__ = ["inventory"]
