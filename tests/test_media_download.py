"""Tests for downloading public media URLs into the vault."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aya.media.vault import MediaVault, configure_default_media_vault
from aya.tools import runtime


class _FakeResponse:
    def __init__(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.status_code = status
        self.headers = {
            "content-type": content_type,
            "content-length": str(len(body)),
        }
        self._body = body

    async def aiter_bytes(self):
        yield self._body


class _FakeStream:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _FakeClient:
    response: _FakeResponse

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def stream(self, method: str, url: str, headers: Any = None) -> _FakeStream:
        return _FakeStream(self.response)


@pytest.fixture()
def vault(tmp_path: Path):
    instance = MediaVault(tmp_path / "vault")
    configure_default_media_vault(instance)
    monkeypatch_index = instance

    async def _no_index(record):
        return False

    monkeypatch_index.index_record = _no_index  # type: ignore[method-assign]
    yield instance
    configure_default_media_vault(None)


def _allow_public(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip DNS/public-IP validation (offline tests use fake hosts)."""
    monkeypatch.setattr(runtime, "_public_http_url", lambda url: url)


def _patch_client(monkeypatch: pytest.MonkeyPatch, response: _FakeResponse) -> None:
    monkeypatch.setattr(
        runtime.httpx, "AsyncClient", lambda *args, **kwargs: _FakeClient()
    )
    _FakeClient.response = response


def test_media_download_saves_image(
    vault: MediaVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_public(monkeypatch)
    _patch_client(monkeypatch, _FakeResponse(b"\xff\xd8\xff", "image/jpeg"))
    result = runtime.asyncio.run(
        runtime.MediaDownload().run({"url": "https://cdn.example/cat.jpg"})
    )
    assert result.success, result.error
    data = json.loads(result.output)
    assert data["kind"] == "image"
    assert data["media_id"].startswith("ima_")
    assert Path(data["path"]).is_file()
    assert data["source_url"] == "https://cdn.example/cat.jpg"


def test_media_download_infers_video_kind(
    vault: MediaVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_public(monkeypatch)
    _patch_client(monkeypatch, _FakeResponse(b"mp4", "video/mp4"))
    result = runtime.asyncio.run(
        runtime.MediaDownload().run({"url": "https://cdn.example/clip.mp4"})
    )
    assert result.success, result.error
    assert json.loads(result.output)["kind"] == "video"


def test_media_download_rejects_non_media(
    vault: MediaVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_public(monkeypatch)
    _patch_client(monkeypatch, _FakeResponse(b"<html></html>", "text/html"))
    result = runtime.asyncio.run(
        runtime.MediaDownload().run({"url": "https://example.com/page"})
    )
    assert not result.success
    assert "not a media file" in result.error


def test_media_download_rejects_private_url(vault: MediaVault) -> None:
    result = runtime.asyncio.run(
        runtime.MediaDownload().run({"url": "http://127.0.0.1/cat.jpg"})
    )
    assert not result.success
    assert "non-public" in result.error


def test_media_download_requires_url(vault: MediaVault) -> None:
    result = runtime.asyncio.run(runtime.MediaDownload().run({}))
    assert not result.success
    assert "url is required" in result.error


def test_media_send_accepts_url_and_queues_outbox(
    vault: MediaVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_public(monkeypatch)
    _patch_client(monkeypatch, _FakeResponse(b"\xff\xd8\xff", "image/jpeg"))
    queued: list[dict[str, Any]] = []
    runtime.configure_telegram_outbox(queued.append)

    class Control:
        def snapshot(self) -> dict[str, Any]:
            return {"owner_id": 10}

        def is_allowed(self, user_id: int, username: str) -> bool:
            return True

    class Store:
        def list_private_chats(self) -> list[dict[str, Any]]:
            return []

        def get(self, chat_id: int) -> dict[str, Any]:
            return {"type": "private", "user_id": 10}

    monkeypatch.setattr(
        "aya.telegram.control.get_default_control_store", lambda: Control()
    )
    monkeypatch.setattr(
        "aya.telegram.chat_store.get_default_chat_store", lambda: Store()
    )
    result = runtime.asyncio.run(
        runtime.MediaSend().run(
            {"url": "https://cdn.example/cat.jpg", "target": "owner"}
        )
    )
    assert result.success, result.error
    assert len(queued) == 1
    assert queued[0]["media_kind"] == "image"
    assert Path(queued[0]["media_path"]).is_file()
    runtime.configure_telegram_outbox(None)
