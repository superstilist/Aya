"""Tests for separated aya <-> aya-telegram HTTP bridge and service."""

from __future__ import annotations

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aya.api.app import create_app as create_aya_app
from aya.api.dashboard import execute_command
from aya.api.routes import sdk
from aya.telegram.service import create_app as create_telegram_app
from aya.tools.runtime import TelegramSend


def test_aya_boots_with_remote_telegram_without_local_stores(monkeypatch) -> None:
    monkeypatch.setenv("AYA_TELEGRAM_URL", "http://aya-telegram:8083")
    app = create_aya_app()
    assert app.state.telegram_chat_store is None
    assert app.state.telegram_control is None
    assert app.state.telegram_proactive_available is True


def test_aya_telegram_service_and_bridge_roundtrip(monkeypatch) -> None:
    monkeypatch.setenv("AYA_TELEGRAM_TOKEN", "tg-secret")
    auth_headers = {"Authorization": "Bearer tg-secret"}
    tg_app = create_telegram_app(start_worker=False)
    tg_client = TestClient(tg_app)

    assert tg_client.get("/health").json()["service"] == "aya-telegram"
    assert tg_client.get("/internal/status").status_code == 401
    status = tg_client.get("/internal/status", headers=auth_headers)
    assert status.status_code == 200
    assert "owner_id" in status.json()

    # Dashboard command executes in aya-telegram and updates its control store.
    cmd = tg_client.post(
        "/internal/dashboard_command",
        headers=auth_headers,
        json={"command": "/allowlist"},
    )
    assert cmd.status_code == 200
    assert "Allowlist:" in cmd.json()["output"]

    # Remote dashboard, tool, and SDK forwarding from core aya -> aya-telegram.
    monkeypatch.setenv("AYA_TELEGRAM_URL", "http://aya-telegram.test")

    real_async_client = httpx.AsyncClient

    def fake_async_client(*, timeout=30.0):
        return real_async_client(
            transport=httpx.ASGITransport(app=tg_app),
            base_url="http://aya-telegram.test",
            timeout=timeout,
        )

    monkeypatch.setattr("aya.telegram_bridge.httpx.AsyncClient", fake_async_client)

    import asyncio

    fake_aya = FastAPI()
    out = asyncio.run(execute_command(fake_aya, "/allowlist"))
    assert "Allowlist:" in out

    # Remote tool execution (TelegramSend -> /internal/tool -> enqueues to outbox).
    from aya.tools.runtime import configure_telegram_outbox

    outbox: list[dict] = []
    configure_telegram_outbox(outbox.append)
    try:
        res = asyncio.run(TelegramSend().run({"text": "hello", "target": "owner"}))
        assert res.success
        assert "Queued Telegram message" in res.output
        assert len(outbox) == 1
        assert outbox[0]["text"] == "hello"
    finally:
        configure_telegram_outbox(None)

    # Remote SDK telegram.send checks live client.
    sdk_app = FastAPI()
    sdk.register(sdk_app)
    token = sdk.issue_skill_token("test", ["telegram.send"])
    sdk_resp = TestClient(sdk_app).post(
        "/v1/sdk/telegram.send",
        headers={"Authorization": f"Bearer {token}"},
        json={"chat_id": 123, "text": "hi"},
    )
    assert sdk_resp.status_code == 503
