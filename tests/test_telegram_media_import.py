"""Telegram sticker-pack / saved-GIF vault import tests."""

from __future__ import annotations

import asyncio
from pathlib import Path


class FakeTelegramClient:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.calls: list[str] = []

    def call(self, request: dict, timeout: float = 60.0) -> dict:
        kind = request["@type"]
        self.calls.append(kind)
        if kind == "getInstalledStickerSets":
            return {"sets": [{"id": "1", "name": "HotCherry", "title": "Hot Cherry"}]}
        if kind == "searchStickerSet":
            return {
                "stickers": [
                    {
                        "id": "11",
                        "emoji": "😂",
                        "format": {"@type": "stickerFormatTgs"},
                        "sticker": {"id": 101},
                    },
                    {
                        "id": "12",
                        "emoji": "👍",
                        "format": {"@type": "stickerFormatWebp"},
                        "sticker": {"id": 102},
                    },
                ]
            }
        if kind == "getSavedAnimations":
            return {
                "animations": [
                    {"animation": {"id": 201}, "file_name": "clip.mp4"}
                ]
            }
        raise AssertionError(f"unexpected request {kind}")

    def download_file(self, file_id: int, timeout: float = 90.0) -> Path:
        path = self.tmp_path / f"file_{file_id}.bin"
        path.write_bytes(bytes([file_id % 255]) * 16)
        return path


def test_import_telegram_media_indexes_stickers_and_gifs(
    tmp_path: Path, monkeypatch
) -> None:
    from aya.media.telegram_import import import_telegram_media
    from aya.media.vault import MediaVault

    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(vault, "_ensure_vector_backends", lambda: (None, None))
    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )

    stats = import_telegram_media(FakeTelegramClient(tmp_path))

    assert stats["stickers"] == 2
    assert stats["gifs"] == 1
    assert stats["errors"] == []
    assert len(vault.list_items(kind="sticker", limit=10)) == 2
    assert len(vault.list_items(kind="gif", limit=10)) == 1
    hits = asyncio.run(vault.search("Hot Cherry", kind="sticker", limit=5))
    assert hits


def test_import_telegram_media_can_skip_kinds(tmp_path: Path, monkeypatch) -> None:
    from aya.media.telegram_import import import_telegram_media
    from aya.media.vault import MediaVault

    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(vault, "_ensure_vector_backends", lambda: (None, None))
    monkeypatch.setattr(
        "aya.media.vault.get_default_media_vault", lambda: vault
    )
    client = FakeTelegramClient(tmp_path)

    stats = import_telegram_media(
        client, include_stickers=False, include_gifs=False
    )

    assert stats["stickers"] == 0
    assert stats["gifs"] == 0
    assert client.calls == []


def test_media_import_tool_requires_telegram_client(monkeypatch) -> None:
    from aya.tools.runtime import MediaImport, configure_telegram_client

    configure_telegram_client(None)
    result = asyncio.run(MediaImport().run({}))
    assert not result.success
    assert "Telegram client is not active" in (result.error or "")
