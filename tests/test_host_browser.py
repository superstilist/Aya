"""host_browser: the tool that drives a real browser on the owner's PC."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from aya.tools import host_browser as module
from aya.tools.host_browser import HostBrowser, bridge_token, bridge_url


def run(arguments: dict[str, Any]):
    return asyncio.run(HostBrowser().run(arguments))


class FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def install(monkeypatch, handler):
    """Patch httpx.AsyncClient so no real network is touched."""

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            return handler(url, json, headers)

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)


# ------------------------------------------------------------------- settings


def test_bridge_url_defaults_to_host_gateway(monkeypatch) -> None:
    monkeypatch.delenv("AYA_HOST_BRIDGE_URL", raising=False)
    assert bridge_url() == "http://host.docker.internal:9334"

    monkeypatch.setenv("AYA_HOST_BRIDGE_URL", "http://192.168.1.5:9334/")
    assert bridge_url() == "http://192.168.1.5:9334"


def test_token_is_read_from_env(monkeypatch) -> None:
    monkeypatch.setenv("AYA_HOST_BRIDGE_TOKEN", "  secret  ")
    assert bridge_token() == "secret"


# ----------------------------------------------------------------- validation


@pytest.mark.parametrize("action", ["fly", "rm -rf", "", "shell"])
def test_rejects_unknown_actions(action: str) -> None:
    result = run({"action": action})
    assert not result.success
    assert "unsupported action" in result.error


def test_rejects_non_http_url() -> None:
    result = run({"action": "open", "url": "file:///etc/passwd"})
    assert not result.success
    assert "http(s)" in result.error


def test_requires_selector_for_click_and_type() -> None:
    for action in ("click", "type"):
        result = run({"action": action})
        assert not result.success
        assert "selector is required" in result.error


# ------------------------------------------------------------------- dispatch


def test_status_reports_bridge_state(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def handler(url, payload, headers):
        seen["url"] = url
        seen["payload"] = payload
        seen["headers"] = headers
        return FakeResponse(
            200,
            {
                "ok": True,
                "running": True,
                "browser": "Chrome/157.0",
                "profile": "C:/profile",
            },
        )

    install(monkeypatch, handler)
    monkeypatch.setenv("AYA_HOST_BRIDGE_TOKEN", "tok")

    result = run({"action": "status"})
    assert result.success
    payload = json.loads(result.output)
    assert payload["running"] is True
    assert payload["browser"] == "Chrome/157.0"
    assert seen["headers"]["Authorization"] == "Bearer tok"
    assert seen["payload"]["action"] == "status"


def test_open_sends_url_and_returns_title(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def handler(url, payload, headers):
        seen.update(payload)
        return FakeResponse(
            200, {"ok": True, "url": "https://github.com/veyhq", "title": "Vey · GitHub"}
        )

    install(monkeypatch, handler)
    result = run({"action": "open", "url": "https://github.com/veyhq"})
    assert result.success
    payload = json.loads(result.output)
    assert payload["title"] == "Vey · GitHub"
    assert seen["arguments"]["url"] == "https://github.com/veyhq"


def test_extract_surfaces_text_and_links(monkeypatch) -> None:
    links = [
        {"text": "veyhq", "href": "https://github.com/veyhq"},
        {"text": "Vey", "href": "https://github.com/veyhq/Vey"},
    ]

    def handler(url, payload, headers):
        return FakeResponse(
            200,
            {
                "ok": True,
                "url": "https://github.com/veyhq",
                "title": "Vey · GitHub",
                "text": "native Rust/Slint music player",
                "links": links,
                "link_count": 2,
            },
        )

    install(monkeypatch, handler)
    payload = json.loads(run({"action": "extract"}).output)
    assert payload["links"] == links
    assert payload["link_count"] == 2
    assert "Rust/Slint" in payload["text"]


def test_click_and_type_forward_selector_and_text(monkeypatch) -> None:
    seen: list[dict] = []

    def handler(url, payload, args_headers):
        seen.append(payload)
        return FakeResponse(200, {"ok": True, "url": "https://x.test", "title": "X"})

    install(monkeypatch, handler)
    run({"action": "click", "selector": "#go"})
    run({"action": "type", "selector": "#email", "text": "a@b.c"})
    assert seen[0]["arguments"]["selector"] == "#go"
    assert seen[1]["arguments"]["selector"] == "#email"
    assert seen[1]["arguments"]["text"] == "a@b.c"


# --------------------------------------------------------------------- errors


def test_missing_bridge_gives_actionable_message(monkeypatch) -> None:
    import httpx

    class Refused:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr("httpx.AsyncClient", Refused)
    result = run({"action": "open", "url": "https://example.com"})
    assert not result.success
    assert "host_bridge.py" in result.error
    assert "browser_use" in result.error


def test_rejected_token_is_reported(monkeypatch) -> None:
    def handler(url, payload, headers):
        return FakeResponse(401, {"error": "unauthorized"})

    install(monkeypatch, handler)
    result = run({"action": "status"})
    assert not result.success
    assert "token" in result.error


def test_bridge_side_error_is_passed_through(monkeypatch) -> None:
    def handler(url, payload, headers):
        return FakeResponse(500, {"ok": False, "error": "no element for selector"})

    install(monkeypatch, handler)
    result = run({"action": "click", "selector": "#missing"})
    assert not result.success
    assert "no element" in result.error


def test_non_json_response_is_reported(monkeypatch) -> None:
    class Bad(FakeResponse):
        def json(self):
            raise ValueError("not json")

    def handler(url, payload, headers):
        return Bad(502, {})

    install(monkeypatch, handler)
    result = run({"action": "status"})
    assert not result.success
    assert "non-JSON" in result.error


# ---------------------------------------------------------------- screenshots


def test_screenshot_is_filed_in_the_vault(monkeypatch) -> None:
    import base64

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n fake").decode()

    def handler(url, payload, headers):
        return FakeResponse(
            200,
            {
                "ok": True,
                "url": "https://example.com",
                "title": "Example",
                "png_base64": png,
            },
        )

    install(monkeypatch, handler)

    saved: dict[str, Any] = {}

    class Record:
        media_id = "ima_host_1"
        path = "data/media_vault/images/x.png"

    class Vault:
        def save_media(self, path, **kwargs):
            saved["path"] = path
            saved["kwargs"] = kwargs
            return Record()

    import aya.media.vault as vault_module

    monkeypatch.setattr(vault_module, "get_default_media_vault", lambda: Vault())

    payload = json.loads(run({"action": "screenshot"}).output)
    assert payload["media_id"] == "ima_host_1"
    assert "host_browser screenshot" in saved["kwargs"]["tags"]


def test_empty_screenshot_is_reported(monkeypatch) -> None:
    def handler(url, payload, headers):
        return FakeResponse(200, {"ok": True, "url": "https://x.test", "png_base64": ""})

    install(monkeypatch, handler)
    payload = json.loads(run({"action": "screenshot"}).output)
    assert "screenshot_error" in payload


# -------------------------------------------------------------- registration


def test_registered_in_the_default_registry() -> None:
    from aya.tools.runtime import build_registry

    registry = build_registry()
    assert "browser" in registry.all()
    assert registry.get("host_browser") is not None
    assert module.HOST_BROWSER_TOOLS == (HostBrowser,)
