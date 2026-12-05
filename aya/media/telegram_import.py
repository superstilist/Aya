"""Import Telegram sticker packs and saved animations into the media vault.

Runs in a background worker: downloads every sticker from installed sticker
sets and every saved animation (GIF), stores them in the vault and indexes
their metadata for ``media_search``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

LOGGER = logging.getLogger("aya.media.telegram_import")


async def _index_records(vault: Any, records: list[Any]) -> int:
    """Index every imported record in one embedding batch."""
    if not records:
        return 0
    index_records = getattr(vault, "index_records", None)
    if index_records is None:
        await asyncio.gather(*(vault.index_record(record) for record in records))
        return len(records)
    return int(await index_records(records))


def _import_sticker_packs(
    client: Any, vault: Any, stats: dict[str, Any], records: list[Any]
) -> None:
    result = client.call(
        {
            "@type": "getInstalledStickerSets",
            "sticker_type": {"@type": "stickerTypeRegular"},
            "limit": 100,
        },
        timeout=30.0,
    )
    for info in result.get("sets") or []:
        name = str(info.get("name") or "").strip()
        title = str(info.get("title") or name).strip()
        if not name:
            continue
        try:
            full = client.call(
                {"@type": "searchStickerSet", "name": name}, timeout=30.0
            )
        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(f"set {name}: {exc}")
            continue
        for sticker in full.get("stickers") or []:
            file_info = sticker.get("sticker") or {}
            file_id = int(file_info.get("id") or 0)
            if not file_id:
                continue
            try:
                path = client.download_file(file_id)
                if path is None:
                    raise RuntimeError("download failed")
                emoji = str(sticker.get("emoji") or "").strip()
                fmt = str(
                    (sticker.get("format") or {}).get("@type") or ""
                ).removeprefix("stickerFormat").lower()
                tags = " ".join(part for part in (emoji, fmt, title) if part)
                record = vault.save_media(
                    str(path), kind="sticker", caption=title, tags=tags, emoji=emoji
                )
                records.append(record)
                stats["stickers"] += 1
            except Exception as exc:  # noqa: BLE001
                stats["errors"].append(f"sticker {file_id}: {exc}")


def _import_saved_animations(
    client: Any, vault: Any, stats: dict[str, Any], records: list[Any]
) -> None:
    result = client.call({"@type": "getSavedAnimations"}, timeout=30.0)
    for animation in result.get("animations") or []:
        file_info = animation.get("animation") or {}
        file_id = int(file_info.get("id") or 0)
        if not file_id:
            continue
        try:
            path = client.download_file(file_id)
            if path is None:
                raise RuntimeError("download failed")
            name = (
                str(animation.get("file_name") or "").strip() or "saved animation"
            )
            record = vault.save_media(
                str(path),
                kind="gif",
                caption=name,
                tags="gif saved animation telegram",
            )
            records.append(record)
            stats["gifs"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(f"animation {file_id}: {exc}")


def import_telegram_media(
    client: Any,
    *,
    include_stickers: bool = True,
    include_gifs: bool = True,
) -> dict[str, Any]:
    """Download and index Telegram sticker packs and saved GIFs (blocking)."""
    from aya.media.vault import get_default_media_vault

    vault = get_default_media_vault()
    stats: dict[str, Any] = {"stickers": 0, "gifs": 0, "indexed": 0, "errors": []}
    records: list[Any] = []
    if include_stickers:
        _import_sticker_packs(client, vault, stats, records)
    if include_gifs:
        _import_saved_animations(client, vault, stats, records)
    try:
        from aya.core.async_bridge import run_coroutine_sync

        indexed = run_coroutine_sync(_index_records(vault, records))
    except Exception as exc:  # noqa: BLE001
        stats["errors"].append(f"indexing: {exc}")
        indexed = 0
    stats["indexed"] = int(indexed)
    return stats


__all__ = ["import_telegram_media"]
