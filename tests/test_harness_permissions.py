"""Stage 6 — harness permission gate: HMAC callback, policy, dialogue."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from aya.harness_permissions import (
    PermissionBroker,
    PermissionPolicy,
    RateLimiter,
    ReplayGuard,
    args_fingerprint,
    parse_decision_text,
    prompt_text,
    sign_body,
    verify_callback,
)


class _Cfg:
    """Minimal ConfigManager stand-in for the policy lookup."""

    def __init__(self, data: dict | None = None) -> None:
        self._data = data or {}

    def get_nested(self, *keys: str, default=None):
        value: object = self._data
        for key in keys:
            if not isinstance(value, dict):
                return default
            value = value.get(key)
        return default if value is None else value


def _body(tool: str = "file_write", capability: str = "pc") -> bytes:
    return json.dumps(
        {
            "tool": tool,
            "capability": capability,
            "run_id": "run-1",
            "permission_id": "perm_test",
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _headers(secret: str, body: bytes, timestamp: int, nonce: str) -> dict[str, str]:
    return {
        "x-harness-signature": sign_body(body, timestamp, nonce, secret),
        "x-harness-timestamp": str(timestamp),
        "x-harness-nonce": nonce,
    }


# --- owner phrases ---------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("дозволити", ("allow", "once")),
        ("Дозволити раз", ("allow", "once")),
        ("дозволити на сесію", ("allow", "session")),
        ("дозволити завжди", ("allow", "always")),
        ("завжди", ("allow", "always")),
        ("заборонити", ("deny", "once")),
        ("відхилити", ("deny", "once")),
        ("стоп", ("break", "once")),
        ("зупинити", ("break", "once")),
        ("allow", ("allow", "once")),
        ("allow session", ("allow", "session")),
        ("allow always", ("allow", "always")),
        ("yes", ("allow", "once")),
        ("ok", ("allow", "once")),
        ("okay", ("allow", "once")),
        ("ок", ("allow", "once")),
        ("окей", ("allow", "once")),
        ("можна", ("allow", "once")),
        ("да", ("allow", "once")),
        ("no", ("deny", "once")),
        ("break", ("break", "once")),
    ],
)
def test_owner_phrases_map_to_decision(text: str, expected: tuple[str, str]) -> None:
    assert parse_decision_text(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "як справи?", "дозвіл", "maybe", "дозволити будь-що"],
)
def test_ordinary_text_is_not_a_decision(text: str) -> None:
    assert parse_decision_text(text) is None


# --- callback signature ----------------------------------------------------


def test_valid_callback_signature_is_accepted() -> None:
    body = _body()
    timestamp = int(time.time())
    headers = _headers("s3cret", body, timestamp, "nonce-1")
    ok, reason = verify_callback(headers, body, "s3cret", replay=ReplayGuard())
    assert ok, reason


def test_tampered_body_is_rejected() -> None:
    body = _body()
    timestamp = int(time.time())
    headers = _headers("s3cret", body, timestamp, "nonce-2")
    ok, reason = verify_callback(
        headers, body + b" ", "s3cret", replay=ReplayGuard()
    )
    assert not ok
    assert "signature" in reason


def test_wrong_secret_is_rejected() -> None:
    body = _body()
    timestamp = int(time.time())
    headers = _headers("other", body, timestamp, "nonce-3")
    ok, _ = verify_callback(headers, body, "s3cret", replay=ReplayGuard())
    assert not ok


def test_stale_timestamp_is_rejected() -> None:
    body = _body()
    timestamp = int(time.time()) - 10_000
    headers = _headers("s3cret", body, timestamp, "nonce-4")
    ok, reason = verify_callback(headers, body, "s3cret", replay=ReplayGuard())
    assert not ok
    assert "timestamp" in reason


def test_missing_headers_are_rejected() -> None:
    ok, reason = verify_callback({}, _body(), "s3cret", replay=ReplayGuard())
    assert not ok
    assert "missing" in reason


def test_replay_is_rejected() -> None:
    body = _body()
    timestamp = int(time.time())
    headers = _headers("s3cret", body, timestamp, "nonce-5")
    guard = ReplayGuard()
    assert verify_callback(headers, body, "s3cret", replay=guard)[0]
    assert not verify_callback(headers, body, "s3cret", replay=guard)[0]


def test_previous_secret_is_accepted_during_rotation() -> None:
    body = _body()
    timestamp = int(time.time())
    headers = _headers("old-secret", body, timestamp, "nonce-6")
    ok, reason = verify_callback(
        headers, body, "new-secret", previous="old-secret", replay=ReplayGuard()
    )
    assert ok, reason


def test_replay_guard_prunes_expired_nonces() -> None:
    guard = ReplayGuard(ttl_seconds=1)
    assert guard.check("a", int(time.time()))
    assert not guard.check("a", int(time.time()))
    time.sleep(2.0)
    # The old timestamp is outside the window, so the nonce is forgotten.
    assert guard.check("a", int(time.time()))


# --- policy ----------------------------------------------------------------


def test_policy_asks_by_default() -> None:
    policy = PermissionPolicy(config=None, grants_path=Path("unused.json"))
    decision = policy.decide("pc", "git_reset", {})
    assert decision.decision == "ask"
    assert decision.source == "default"


def test_config_can_auto_allow_a_capability() -> None:
    cfg = _Cfg({"harness": {"policy": {"auto_allow_capabilities": ["network"]}}})
    policy = PermissionPolicy(config=cfg, grants_path=Path("unused.json"))
    decision = policy.decide("network", "web_fetch", {})
    assert decision.decision == "allow"
    assert decision.source == "config"


def test_config_can_auto_allow_a_tool() -> None:
    cfg = _Cfg({"harness": {"policy": {"auto_allow_tools": ["git_commit"]}}})
    policy = PermissionPolicy(config=cfg, grants_path=Path("unused.json"))
    assert policy.decide("pc", "git_commit", {}).decision == "allow"


def test_memory_beats_config(tmp_path: Path) -> None:
    path = tmp_path / "grants.json"
    cfg = _Cfg({"harness": {"policy": {"auto_allow_tools": ["file_write"]}}})
    policy = PermissionPolicy(config=cfg, grants_path=path)
    args = {"path": "secret.txt"}
    policy.remember("allow", "always", "pc", "file_write", args)
    # Same exact args: remembered allow wins over config.
    assert policy.decide("pc", "file_write", args).source == "memory"
    # A different file is not covered by the remembered grant.
    other = policy.decide("pc", "file_write", {"path": "other.txt"})
    assert other.source == "config"


def test_memory_deny_is_honoured(tmp_path: Path) -> None:
    path = tmp_path / "grants.json"
    policy = PermissionPolicy(config=None, grants_path=path)
    args = {"path": "x"}
    fingerprint = args_fingerprint("pc", "file_write", args)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "id": "grant_1",
                        "capability": "pc",
                        "tool": "file_write",
                        "fingerprint": fingerprint,
                        "effect": "deny",
                        "scope": "always",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    decision = policy.decide("pc", "file_write", args)
    assert decision.decision == "deny"
    assert decision.source == "memory"


def test_capabilities_are_independent(tmp_path: Path) -> None:
    path = tmp_path / "grants.json"
    policy = PermissionPolicy(config=None, grants_path=path)
    policy.remember("allow", "always", "pc", "shell_exec", {})
    assert policy.decide("pc", "shell_exec", {}).decision == "allow"
    assert policy.decide("credentials", "shell_exec", {}).decision == "ask"


def test_remember_persists_and_revoke_removes(tmp_path: Path) -> None:
    path = tmp_path / "grants.json"
    policy = PermissionPolicy(config=None, grants_path=path)
    args = {"a": 1}
    policy.remember("allow", "always", "pc", "file_write", args)
    assert len(policy.list_grants()) == 1
    grant_id = policy.list_grants()[0]["id"]
    assert policy.revoke(grant_id)
    assert policy.list_grants() == []
    assert policy.decide("pc", "file_write", args).decision == "ask"


def test_remember_ignores_non_always(tmp_path: Path) -> None:
    policy = PermissionPolicy(config=None, grants_path=tmp_path / "g.json")
    policy.remember("allow", "once", "pc", "file_write", {})
    assert policy.list_grants() == []


def test_args_fingerprint_is_stable_and_arg_sensitive() -> None:
    assert args_fingerprint("pc", "t", {"a": 1}) == args_fingerprint("pc", "t", {"a": 1})
    assert args_fingerprint("pc", "t", {"a": 1}) != args_fingerprint("pc", "t", {"a": 2})
    assert args_fingerprint("pc", "t", {"a": 1}) != args_fingerprint(
        "credentials", "t", {"a": 1}
    )


# --- broker ----------------------------------------------------------------


def test_broker_submit_resolves_oldest_pending() -> None:
    broker = PermissionBroker()
    broker.register(
        permission_id="p1", run_id="r1", tool="shell_exec", capability="pc", reason="x"
    )
    broker.register(
        permission_id="p2", run_id="r1", tool="git_reset", capability="pc", reason="y"
    )
    assert broker.pending_count() == 2
    assert broker.submit("p1", "allow", "once")
    assert broker.pending_count() == 1
    assert broker.submit("p1", "deny") is False


def test_broker_resolves_by_chat() -> None:
    broker = PermissionBroker()
    broker.register(
        permission_id="p1",
        run_id="r1",
        tool="shell_exec",
        capability="pc",
        reason="x",
        chat_id=111,
    )
    broker.register(
        permission_id="p2",
        run_id="r1",
        tool="git_reset",
        capability="pc",
        reason="y",
        chat_id=222,
    )
    assert broker.resolve_for_chat(222, "deny", "once") == "p2"
    assert broker.pending_count() == 1


def test_broker_wait_times_out() -> None:
    broker = PermissionBroker()
    pending = broker.register(
        permission_id="p1", run_id="r1", tool="t", capability="pc", reason="x"
    )
    assert pending.wait(0.05) is False
    assert pending.resolved is False


def test_rate_limiter_blocks_after_budget() -> None:
    limiter = RateLimiter(per_minute=2)
    assert limiter.allow()
    assert limiter.allow()
    assert not limiter.allow()


def test_prompt_text_names_the_tool_and_capability() -> None:
    broker = PermissionBroker()
    pending = broker.register(
        permission_id="p1",
        run_id="r1",
        tool="git_reset",
        capability="pc",
        reason="destructive",
    )
    text = prompt_text(pending)
    assert "git_reset" in text
    assert "pc" in text
    assert "дозволити" in text
    assert len(text) < 200
    assert "Run:" not in text
    assert "Причина:" not in text


def test_owner_chat_id_reads_the_control_snapshot() -> None:
    from types import SimpleNamespace

    from aya.api.routes.harness import _owner_chat_id

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                telegram_control=SimpleNamespace(
                    snapshot=lambda: {"owner_id": 7987358570}
                )
            )
        )
    )
    assert _owner_chat_id(request) == 7987358570

    missing = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(telegram_control=None)))
    assert _owner_chat_id(missing) == 0


def test_broker_resolve_for_chat_falls_back_to_oldest() -> None:
    broker = PermissionBroker()
    broker.register(
        permission_id="p1",
        run_id="r1",
        tool="a",
        capability="pc",
        reason="x",
        chat_id=1,
    )
    assert broker.resolve_for_chat(999, "allow", "once") == "p1"



# --- callback route --------------------------------------------------------


def _callback_app(policy: dict | None, secret: str = "s3cret"):
    from fastapi import FastAPI

    from aya.api.routes.harness import register

    app = FastAPI()
    app.state.config = _Cfg({"harness": {"policy": policy or {}}})
    app.state.telegram_control = None
    app.state.harness_callback_secret = secret
    register(app)
    return app


def test_callback_route_auto_allows_from_policy() -> None:
    from fastapi.testclient import TestClient

    app = _callback_app({"auto_allow_tools": ["file_write"]})
    client = TestClient(app)
    body = _body("file_write")
    headers = _headers("s3cret", body, int(time.time()), "n-route-1")
    response = client.post("/v1/harness/callback", content=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["decision"] == "allow"
    assert response.json()["source"] == "config"


def test_callback_route_rejects_bad_signature() -> None:
    from fastapi.testclient import TestClient

    app = _callback_app({"auto_allow_tools": ["file_write"]})
    client = TestClient(app)
    body = _body("file_write")
    headers = _headers("wrong", body, int(time.time()), "n-route-2")
    response = client.post("/v1/harness/callback", content=body, headers=headers)
    assert response.status_code == 401


def test_callback_route_denies_when_no_broker() -> None:
    from fastapi.testclient import TestClient

    app = _callback_app({})
    client = TestClient(app)
    body = _body("shell_exec")
    headers = _headers("s3cret", body, int(time.time()), "n-route-3")
    response = client.post("/v1/harness/callback", content=body, headers=headers)
    assert response.status_code == 200
    assert response.json()["decision"] == "deny"
