"""Tests for http_request, python_exec, and repository git tools."""

from __future__ import annotations

import asyncio

import pytest

from aya.tools.runtime import (
    GitDiff,
    GitStatus,
    HttpRequest,
    PythonExec,
    _public_http_url,
    build_registry,
)


def test_public_http_url_rejects_internal_targets() -> None:
    for url in (
        "http://127.0.0.1/",
        "http://localhost:8081/",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/",
        "http://[::1]/",
        "ftp://example.com/",
        "not-a-url",
    ):
        with pytest.raises(ValueError):
            _public_http_url(url)


def test_http_request_blocks_private_url_before_network(monkeypatch) -> None:
    async def fail(*args, **kwargs):
        raise AssertionError("network must not be used for private URLs")

    monkeypatch.setattr("httpx.AsyncClient", fail)
    result = asyncio.run(HttpRequest().run({"url": "http://127.0.0.1:8081/health"}))
    assert not result.success
    assert "non-public" in (result.error or "")


def test_python_exec_writes_and_cleans_up(monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    async def fake(action: str, arguments: dict):
        calls.append((action, dict(arguments)))
        if action == "exec":
            return {"returncode": 0, "stdout": "42\n", "stderr": ""}
        return {"ok": True}

    monkeypatch.setattr("aya.sandbox.run_sandbox_action", fake)
    result = asyncio.run(PythonExec().run({"code": "print(6 * 7)"}))
    assert result.success
    assert '"stdout": "42\\n"' in result.output
    assert calls[0][0] == "write"
    assert calls[-1] == ("delete", {"path": calls[0][1]["path"]})
    assert calls[1][0] == "exec"
    assert calls[1][1]["command"].startswith("python3 .aya_tmp/aya_exec_")


def test_git_tools_build_read_only_commands(monkeypatch) -> None:
    commands: list[str] = []

    async def fake(action: str, arguments: dict):
        commands.append(arguments["command"])
        return {"returncode": 0, "stdout": " M aya/main.py\n", "stderr": ""}

    monkeypatch.setattr("aya.sandbox.run_sandbox_action", fake)
    status = asyncio.run(GitStatus().run({}))
    diff = asyncio.run(GitDiff().run({"staged": True, "path": "aya/main.py"}))
    assert status.success and diff.success
    assert "status --porcelain=v1 -b" in commands[0]
    assert "--no-optional-locks" in commands[0]
    assert "diff --cached -- aya/main.py" in commands[1]


def test_git_diff_rejects_escaping_path(monkeypatch) -> None:
    async def fake(action: str, arguments: dict):
        raise AssertionError("must not run")

    monkeypatch.setattr("aya.sandbox.run_sandbox_action", fake)
    result = asyncio.run(GitDiff().run({"path": "../outside.txt"}))
    assert not result.success
    assert "inside" in (result.error or "")


def test_new_tools_registered() -> None:
    registry = build_registry()
    assert {"web", "env"} <= set(registry.all())
    for legacy in ("http_request", "python_exec", "git_status", "git_diff"):
        assert registry.get(legacy) is not None


def test_media_send_queues_vault_item(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from aya.tools import runtime
    from aya.tools.runtime import MediaSend

    sent: list[dict] = []
    runtime.configure_telegram_outbox(sent.append)
    sticker = tmp_path / "sticker.webp"
    sticker.write_bytes(b"webp")
    record = SimpleNamespace(
        media_id="sti_test", kind="sticker", path=str(sticker), caption="cat"
    )

    class Vault:
        def get(self, media_id):
            return record if media_id == "sti_test" else None

        def increment_usage(self, media_id):
            pass

    class Store:
        def list_private_chats(self):
            return []

    class Control:
        def snapshot(self):
            return {"owner_id": 123}

        def is_allowed(self, *args):
            return True

    monkeypatch.setattr("aya.media.vault.get_default_media_vault", lambda: Vault())
    monkeypatch.setattr("aya.telegram.chat_store.get_default_chat_store", lambda: Store())
    monkeypatch.setattr("aya.telegram.control.get_default_control_store", lambda: Control())

    result = asyncio.run(MediaSend().run({"media_id": "sti_test", "target": "owner"}))
    assert result.success
    assert sent and sent[0]["media_kind"] == "sticker"
    assert sent[0]["media_path"] == str(sticker)
    assert sent[0]["chat_id"] == 123


def test_media_search_lists_recent_by_kind(monkeypatch) -> None:
    from types import SimpleNamespace

    from aya.tools import runtime
    from aya.tools.runtime import MediaSearch

    class Vault:
        async def search(self, query, **kwargs):
            return [{"media_id": "sti_1", "kind": "sticker"}]

    monkeypatch.setattr("aya.media.vault.get_default_media_vault", lambda: Vault())
    result = asyncio.run(MediaSearch().run({"kind": "sticker"}))
    assert result.success
    assert '"sti_1"' in result.output


def test_media_send_falls_back_to_recent_kind(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from aya.tools import runtime
    from aya.tools.runtime import MediaSend

    sent: list[dict] = []
    runtime.configure_telegram_outbox(sent.append)
    sticker = tmp_path / "sticker.webp"
    sticker.write_bytes(b"webp")
    record = SimpleNamespace(
        media_id="sti_recent", kind="sticker", path=str(sticker), caption=""
    )

    class Vault:
        def get(self, media_id):
            return None

        async def search(self, query, **kwargs):
            return []

        def list_items(self, kind=None, limit=1, **kwargs):
            return [record] if kind == "sticker" else []

        def increment_usage(self, media_id):
            pass

    class Store:
        def list_private_chats(self):
            return []

    class Control:
        def snapshot(self):
            return {"owner_id": 123}

        def is_allowed(self, *args):
            return True

    monkeypatch.setattr("aya.media.vault.get_default_media_vault", lambda: Vault())
    monkeypatch.setattr("aya.telegram.chat_store.get_default_chat_store", lambda: Store())
    monkeypatch.setattr("aya.telegram.control.get_default_control_store", lambda: Control())

    result = asyncio.run(MediaSend().run({"kind": "sticker", "target": "owner"}))
    assert result.success
    assert sent[0]["media_path"] == str(sticker)
    assert sent[0]["media_kind"] == "sticker"
