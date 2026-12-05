"""Tests for the media vault and isolated sandbox."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from aya.media.vault import MediaVault
from aya.sandbox import run_sandbox_action


def _png(payload: bytes) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + payload


def test_media_vault_dedupes_and_searches_lexically(tmp_path: Path, monkeypatch) -> None:
    vault = MediaVault(tmp_path / "vault")
    monkeypatch.setattr(vault, "_ensure_vector_backends", lambda: (None, None))

    first_src = tmp_path / "first.png"
    first_src.write_bytes(_png(b"one"))
    first = vault.save_media(
        first_src, kind="image", caption="sunset over the sea", tags="sky", emoji="🌅"
    )
    second = vault.save_media(first_src, kind="image", caption="sunset over the sea")
    assert first.media_id == second.media_id

    other_src = tmp_path / "other.png"
    other_src.write_bytes(_png(b"two"))
    other = vault.save_media(other_src, kind="image", caption="cat")
    assert other.media_id != first.media_id

    hits = asyncio.run(vault.search("sunset", limit=5))
    assert [item["media_id"] for item in hits] == [first.media_id]
    assert vault.get(first.media_id) is not None
    assert vault.get("missing") is None

    with pytest.raises(ValueError):
        vault.save_media(first_src, kind="image", chat_id=777000)
    audio_src = tmp_path / "voice.mp3"
    audio_src.write_bytes(b"mp3data")
    audio = vault.save_media(audio_src, kind="audio")
    assert audio.kind == "audio"
    assert Path(audio.path).parent.name == "audio"


def test_vault_resolves_legacy_host_paths(tmp_path: Path) -> None:
    vault = MediaVault(tmp_path / "vault")
    src = tmp_path / "anim.mp4"
    src.write_bytes(b"mp4data")
    record = vault.save_media(src, kind="gif")
    fake_host = (
        "C:\\Users\\x\\Aya\\data\\media_vault\\gifs\\" + Path(record.path).name
    )
    with vault._lock, vault._connect() as conn:
        conn.execute(
            "UPDATE media_items SET path = ? WHERE media_id = ?",
            (fake_host, record.media_id),
        )

    got = vault.get(record.media_id)
    assert got is not None
    assert got.path != fake_host
    assert Path(got.path).is_file()
    assert vault._is_inside_vault(Path(got.path))


def test_list_items_prefers_static_stickers(tmp_path: Path) -> None:
    vault = MediaVault(tmp_path / "vault")

    webm_src = tmp_path / "clip.webm"
    webm_src.write_bytes(b"webm")
    webm = vault.save_media(webm_src, kind="sticker")
    webp_src = tmp_path / "still.webp"
    webp_src.write_bytes(b"webp")
    webp = vault.save_media(webp_src, kind="sticker")

    items = vault.list_items(kind="sticker", limit=10)
    assert [item.media_id for item in items] == [webp.media_id, webm.media_id]


def test_media_vault_indexes_with_vector_backend(tmp_path: Path) -> None:
    class FakeEmbedder:
        async def embed_batch(self, texts):
            return [[1.0, 0.0] for _ in texts]

    class FakeStore:
        def __init__(self) -> None:
            self.upserted = []

        async def ensure_collection(self, size):
            return None

        async def upsert(self, points):
            self.upserted.extend(points)

    vault = MediaVault(tmp_path / "vault", vector_store=FakeStore(), embedder=FakeEmbedder())
    src = tmp_path / "note.png"
    src.write_bytes(_png(b"x"))
    record = vault.save_media(src, kind="sticker", caption="hello", tags="greet")
    assert asyncio.run(vault.index_record(record)) is True
    assert vault._vector_store.upserted[0].entry_id == record.media_id


def test_media_vault_indexes_images_multimodally(tmp_path: Path) -> None:
    from PIL import Image

    seen_inputs: list[object] = []

    class FakeMultimodalEmbedder:
        async def embed_multimodal(self, items):
            seen_inputs.extend(items)
            return [[0.5, 0.5] for _ in items]

        async def embed_batch(self, texts):
            raise AssertionError("should use embed_multimodal for images")

    class FakeStore:
        def __init__(self) -> None:
            self.upserted = []

        async def ensure_collection(self, size):
            return None

        async def upsert(self, points):
            self.upserted.extend(points)

    vault = MediaVault(
        tmp_path / "vault",
        vector_store=FakeStore(),
        embedder=FakeMultimodalEmbedder(),
    )
    src = tmp_path / "logo.png"
    Image.new("RGB", (16, 16), (10, 20, 30)).save(src, format="PNG")
    record = vault.save_media(src, kind="image")
    assert asyncio.run(vault.index_record(record)) is True
    assert len(seen_inputs) == 1
    assert isinstance(seen_inputs[0], list)
    assert any(part.get("type") == "image_url" for part in seen_inputs[0])


def test_sandbox_local_roundtrip_and_path_escape(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AYA_SANDBOX_DIR", str(tmp_path / "env"))

    asyncio.run(run_sandbox_action("write", {"path": "notes/hello.txt", "content": "hi"}))
    read = asyncio.run(run_sandbox_action("read", {"path": "notes/hello.txt"}))
    assert read["content"] == "hi"

    listing = asyncio.run(run_sandbox_action("list", {"path": ""}))
    assert any(entry["name"] == "notes" for entry in listing["entries"])

    executed = asyncio.run(run_sandbox_action("exec", {"command": "echo ok"}))
    assert executed["returncode"] == 0
    assert "ok" in executed["stdout"]

    removed = asyncio.run(run_sandbox_action("delete", {"path": "notes/hello.txt"}))
    assert "Deleted" in removed["message"]
    with pytest.raises(FileNotFoundError):
        asyncio.run(run_sandbox_action("read", {"path": "notes/hello.txt"}))

    with pytest.raises(ValueError):
        asyncio.run(run_sandbox_action("write", {"path": "../escape.txt", "content": "no"}))
    with pytest.raises(ValueError):
        asyncio.run(run_sandbox_action("write", {"path": "big.txt", "content": "x" * (3 * 1024 * 1024)}))
