"""Stage 7 credential vault and harness bridge tests.

The harness must never see raw credential values. These tests pin down the two
guarantees that matter: ``list`` only exposes masked metadata, and ``proxy``
injects the secret server-side while stripping it from the response.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from aya.credentials import Credential, CredentialVault
from aya.harness_permissions import sign_body


def _vault(tmp_path: Path) -> CredentialVault:
    project = tmp_path / "project"
    home = tmp_path / "home"
    project.mkdir()
    home.mkdir()
    (project / ".env").write_text(
        "OPENAI_API_KEY=sk-test-value-123456\n"
        "PLAIN_SETTING=not-a-secret\n"
        "# comment\n",
        encoding="utf-8",
    )
    (home / ".aws").mkdir()
    (home / ".aws" / "credentials").write_text(
        "[default]\naws_access_key_id=AKIAIOSFODNN7EXAMPLE\n"
        "aws_secret_access_key=aws-secret-value\n",
        encoding="utf-8",
    )
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text(
        "github.com:\n    oauth_token: ghp_example_token\n    user: owner\n",
        encoding="utf-8",
    )
    return CredentialVault(project_root=project, home=home)


def test_vault_lists_references_and_never_returns_values(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    items = vault.list_safe()
    ids = {item["id"] for item in items}
    assert "dotenv:.env:OPENAI_API_KEY" in ids
    assert "aws:default:aws_secret_access_key" in ids
    assert "gh:github.com" in ids
    assert "dotenv:.env:PLAIN_SETTING" not in ids
    serialized = json.dumps(items)
    assert "sk-test-value-123456" not in serialized
    assert "aws-secret-value" not in serialized
    assert "ghp_example_token" not in serialized


def test_vault_resolves_known_and_rejects_unknown(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    assert vault.resolve("dotenv:.env:OPENAI_API_KEY") == "sk-test-value-123456"
    try:
        vault.resolve("missing")
    except KeyError as exc:
        assert "missing" in str(exc)
    else:  # pragma: no cover - explicit failure message
        raise AssertionError("unknown credential resolved")


def test_vault_refuses_private_proxy_targets(tmp_path: Path) -> None:
    vault = _vault(tmp_path)
    try:
        vault._validate_url("http://127.0.0.1:8080/steal")
    except ValueError as exc:
        assert "private" in str(exc) or "loopback" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("loopback target accepted")


def test_proxy_injects_header_and_redacts_secret(tmp_path: Path, monkeypatch) -> None:
    vault = _vault(tmp_path)
    vault._cache = [Credential("test:token", "Test", "env", "test", "super-secret")]
    vault._cache_at = time.time()
    captured: dict = {}

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = '{"ok": true, "echo": "super-secret"}'

    class FakeClient:
        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def request(self, **kwargs):
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr("aya.credentials.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr(vault, "_validate_url", lambda url: url)

    result = asyncio.run(
        vault.proxy(
            "test:token",
            {"url": "https://example.test/v1/me", "method": "get"},
        )
    )
    assert captured["method"] == "GET"
    assert captured["headers"]["Authorization"] == "Bearer super-secret"
    assert "super-secret" not in result["body"]
    assert "***" in result["body"]
    assert result["status"] == 200


def _bridge_app(secret: str = "bridge-secret"):
    from fastapi import FastAPI

    from aya.api.routes.harness import register

    app = FastAPI()
    app.state.harness_callback_secret = secret
    register(app)
    return app


def _signed_headers(body: bytes, secret: str = "bridge-secret") -> dict[str, str]:
    timestamp = int(time.time())
    nonce = f"cred-{time.time_ns()}"
    return {
        "x-harness-signature": sign_body(body, timestamp, nonce, secret),
        "x-harness-timestamp": str(timestamp),
        "x-harness-nonce": nonce,
        "x-harness-capability": "credentials",
        "content-type": "application/json",
    }


def test_bridge_lists_masked_credentials(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import aya.credentials as credentials

    class StubVault:
        def list_safe(self):
            return [
                {
                    "id": "envproc:TOKEN",
                    "label": "TOKEN",
                    "kind": "env",
                    "source": "environment",
                    "masked": "abc…yz",
                }
            ]

    monkeypatch.setattr(credentials, "get_credential_vault", lambda: StubVault())
    body = json.dumps({"action": "list", "run_id": "run-1"}).encode()
    response = TestClient(_bridge_app()).post(
        "/v1/harness/credentials", content=body, headers=_signed_headers(body)
    )
    assert response.status_code == 200, response.text
    assert response.json()["credentials"][0]["id"] == "envproc:TOKEN"
    assert "value" not in response.json()["credentials"][0]


def test_bridge_rejects_bad_signature() -> None:
    from fastapi.testclient import TestClient

    body = json.dumps({"action": "list"}).encode()
    headers = _signed_headers(body, secret="wrong")
    response = TestClient(_bridge_app()).post(
        "/v1/harness/credentials", content=body, headers=headers
    )
    assert response.status_code == 401


def test_bridge_proxies_with_server_side_secret(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import aya.credentials as credentials

    seen: dict = {}

    class StubVault:
        async def proxy(self, credential_id: str, spec: dict):
            seen["credential"] = credential_id
            seen["spec"] = spec
            return {"status": 200, "headers": {}, "body": '{"ok":true}', "truncated": False}

    monkeypatch.setattr(credentials, "get_credential_vault", lambda: StubVault())
    body = json.dumps(
        {
            "action": "proxy",
            "credential": "envproc:TOKEN",
            "method": "POST",
            "url": "https://example.test/v1/items",
            "json_body": {"name": "x"},
            "run_id": "run-2",
        }
    ).encode()
    response = TestClient(_bridge_app()).post(
        "/v1/harness/credentials", content=body, headers=_signed_headers(body)
    )
    assert response.status_code == 200, response.text
    assert seen["credential"] == "envproc:TOKEN"
    assert seen["spec"]["method"] == "POST"
    assert seen["spec"]["json_body"] == {"name": "x"}
    assert response.json()["status"] == 200
