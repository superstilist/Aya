"""HarnessClient HTTP contract, retry, error mapping and SSE fallback checks."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aya.env_config import HarnessSettings
from aya.harness_client import (
    HarnessClient,
    HarnessError,
    close_harness_client,
    configure_harness_client,
    get_harness_client,
    startup_check,
    validate_harness_settings,
)


def settings(**overrides) -> HarnessSettings:
    values = {
        "url": "http://harness.test",
        "token": "secret",
        "timeout": 30.0,
        "fallback_enabled": True,
        "poll_interval": 0.05,
    }
    values.update(overrides)
    return HarnessSettings(**values)


def client(handler, **overrides) -> HarnessClient:
    return HarnessClient(
        settings(**overrides),
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://harness.test"
        ),
    )


def test_health_sends_bearer_request_id_and_api_version() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "version": "0.1.0",
                "storage": "ok",
                "auth": "enabled",
                "executor_ready": False,
                "repo": {"path": "/repo", "exists": True, "writable": True},
            },
        )

    async def run() -> None:
        async with client(handler) as harness:
            health = await harness.health(correlation_id="corr-1")
            assert health.executor_ready is False
            assert health.repo.writable is True

    asyncio.run(run())
    assert seen["authorization"] == "Bearer secret"
    assert seen["x-correlation-id"] == "corr-1"
    assert seen["harness-api-version"] == "1"
    assert seen["x-request-id"]


def test_auth_failure_maps_to_auth_kind_without_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"error": "bad token"})

    async def run() -> None:
        harness = client(handler)
        with pytest.raises(HarnessError) as exc:
            await harness.health()
        assert exc.value.kind == "auth"
        assert exc.value.status == 401
        await harness.close()

    asyncio.run(run())
    assert calls == 1


def test_safe_get_retries_transport_errors() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("refused")

    async def run() -> None:
        harness = client(handler)
        with pytest.raises(HarnessError) as exc:
            await harness.get_run("run_1")
        assert exc.value.kind == "unavailable"
        await harness.close()

    asyncio.run(run())
    assert calls == 3


def test_create_run_never_retries_ambiguous_post() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("refused")

    async def run() -> None:
        harness = client(handler)
        with pytest.raises(HarnessError):
            await harness.create_run(task="x")
        await harness.close()

    asyncio.run(run())
    assert calls == 1


def test_timeout_maps_to_timeout_kind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    async def run() -> None:
        harness = client(handler)
        with pytest.raises(HarnessError) as exc:
            await harness.health()
        assert exc.value.kind == "timeout"
        await harness.close()

    asyncio.run(run())


def test_invalid_json_maps_to_invalid_kind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    async def run() -> None:
        harness = client(handler)
        with pytest.raises(HarnessError) as exc:
            await harness.health()
        assert exc.value.kind == "invalid"
        await harness.close()

    asyncio.run(run())


def test_create_get_and_events_roundtrip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                201, json={"run_id": "run_abc", "status": "created"}
            )
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "run_id": "run_abc",
                        "seq": 1,
                        "kind": "run.created",
                        "payload": {"task": "x"},
                        "created_at": 5,
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                "id": "run_abc",
                "status": "done",
                "task": "x",
                "result": {"text": "done", "steps": 2},
                "metadata": {"source": "test"},
            },
        )

    async def run() -> None:
        harness = client(handler)
        created = await harness.create_run(task="x", metadata={"source": "test"})
        assert created.run_id == "run_abc"
        run = await harness.get_run("run_abc")
        assert run.status == "done"
        assert run.result == {"text": "done", "steps": 2}
        events = await harness.get_events("run_abc")
        assert events[0].kind == "run.created"
        await harness.close()

    asyncio.run(run())


def test_stream_events_accepts_json_array() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                {
                    "id": 1,
                    "run_id": "run_abc",
                    "seq": 1,
                    "kind": "run.created",
                    "payload": {},
                    "created_at": 1,
                }
            ],
        )

    async def run() -> None:
        harness = client(handler)
        events = [event async for event in harness.stream_events("run_abc")]
        assert len(events) == 1
        assert events[0].kind == "run.created"
        await harness.close()

    asyncio.run(run())


def test_stream_events_parses_sse() -> None:
    body = (
        b'data: {"id": 1, "run_id": "run_abc", "seq": 1, "kind": "run.created",'
        b' "payload": {}, "created_at": 1}\n\n'
        b"data: [DONE]\n\n"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
        )

    async def run() -> None:
        harness = client(handler)
        events = [event async for event in harness.stream_events("run_abc")]
        assert len(events) == 1
        assert events[0].seq == 1
        await harness.close()

    asyncio.run(run())


def test_settings_validation_warns_on_empty_token() -> None:
    warnings = validate_harness_settings(settings(token=""))
    assert any("TOKEN" in warning for warning in warnings)


def test_startup_check_fails_fast_when_required(monkeypatch) -> None:
    async def run() -> None:
        harness = client(lambda request: httpx.Response(500))
        monkeypatch.setattr(
            "aya.harness_client.get_harness_settings",
            lambda: settings(fallback_enabled=False),
        )
        monkeypatch.setattr(
            "aya.harness_client.get_harness_client", lambda: harness
        )
        with pytest.raises(RuntimeError):
            await startup_check()
        await harness.close()

    asyncio.run(run())


def test_singleton_configure_and_close() -> None:
    harness = client(lambda request: httpx.Response(200, json={}))
    configure_harness_client(harness)
    assert get_harness_client() is harness

    async def run() -> None:
        await close_harness_client()

    asyncio.run(run())
    assert get_harness_client() is not harness

    async def cleanup() -> None:
        await close_harness_client()

    asyncio.run(cleanup())


def test_start_run_is_not_retried_and_returns_payload() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert request.url.path == "/v1/harness/runs/run_abc/start"
        return httpx.Response(202, json={"run_id": "run_abc", "status": "running"})

    async def run() -> None:
        harness = client(handler)
        started = await harness.start_run(
            "run_abc", model="codex", max_steps=7, timeout_s=42
        )
        assert started["status"] == "running"
        await harness.close()

    asyncio.run(run())
    assert calls == 1


def test_execution_records_and_tools_roundtrip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"messages": [{"id": 1, "role": "user", "content": "hi"}]},
            )
        if path.endswith("/tool_calls"):
            return httpx.Response(
                200,
                json={"tool_calls": [{"id": 1, "tool": "file_read", "status": "ok"}]},
            )
        if path.endswith("/usage"):
            return httpx.Response(200, json={"usage": [{"id": 1, "model": "codex"}]})
        if path.endswith("/checkpoints"):
            return httpx.Response(
                200, json={"checkpoints": [{"id": 1, "state": {"step": 1}}]}
            )
        if path.endswith("/tools"):
            return httpx.Response(
                200,
                json=[{"name": "file_read", "description": "read", "input_schema": {}}],
            )
        if path.endswith("/git/status"):
            return httpx.Response(
                200, json={"ok": True, "command": "git status", "stdout": "clean"}
            )
        return httpx.Response(404, json={"error": "no route"})

    async def run() -> None:
        harness = client(handler)
        assert await harness.get_messages("run_abc") == [
            {"id": 1, "role": "user", "content": "hi"}
        ]
        assert await harness.get_tool_calls("run_abc") == [
            {"id": 1, "tool": "file_read", "status": "ok"}
        ]
        assert await harness.get_usage("run_abc") == [{"id": 1, "model": "codex"}]
        assert await harness.get_checkpoints("run_abc") == [
            {"id": 1, "state": {"step": 1}}
        ]
        tools = await harness.get_tools()
        assert tools[0]["name"] == "file_read"
        status = await harness.git_status()
        assert status["ok"] is True
        await harness.close()

    asyncio.run(run())


def test_git_query_endpoints_pass_parameters() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, (request.url.query or b"").decode()))
        return httpx.Response(200, json={"ok": True})

    async def run() -> None:
        harness = client(handler)
        await harness.git_diff(staged=True, path="src/main.rs")
        await harness.git_log(limit=5, path="src")
        await harness.git_branch()
        await harness.close()

    asyncio.run(run())
    assert seen[0] == ("/v1/harness/git/diff", "staged=true&path=src/main.rs")
    assert seen[1] == ("/v1/harness/git/log", "limit=5&path=src")
    assert seen[2] == ("/v1/harness/git/branch", "")


def test_start_run_sends_mode_and_defaults_to_executor() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content.decode()))
        return httpx.Response(202, json={"run_id": "run_abc", "status": "running"})

    async def run() -> None:
        harness = client(handler)
        await harness.start_run("run_abc")
        await harness.start_run("run_abc", mode="orchestrator")
        await harness.close()

    asyncio.run(run())
    assert bodies[0]["mode"] == "executor"
    assert bodies[1]["mode"] == "orchestrator"


def test_orchestration_getters_roundtrip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        payloads = {
            "/v1/harness/runs/run_abc/agents": {
                "agents": [{"id": "executor_1", "role": "executor", "status": "done"}]
            },
            "/v1/harness/runs/run_abc/agents/executor_1": {
                "agent": {"id": "executor_1", "role": "executor"}
            },
            "/v1/harness/runs/run_abc/plans": {
                "plans": [{"id": "plan_1", "version": 1, "status": "active"}]
            },
            "/v1/harness/runs/run_abc/plan": {
                "plan": {"id": "plan_1", "version": 1},
                "tasks": [{"id": "t1", "status": "done"}],
            },
            "/v1/harness/runs/run_abc/tasks": {"tasks": [{"id": "t1"}]},
            "/v1/harness/runs/run_abc/blackboard": {
                "entries": [{"id": 1, "kind": "finding"}]
            },
            "/v1/harness/runs/run_abc/conflicts": {"conflicts": []},
            "/v1/harness/runs/run_abc/audit": {
                "audit_reports": [{"id": 1, "payload": {"score": 80}}]
            },
            "/v1/harness/runs/run_abc/critic": {
                "critic_reviews": [{"id": 1, "decision": "approve"}]
            },
            "/v1/harness/runs/run_abc/agent_messages": {
                "agent_messages": [{"id": 1, "kind": "task_assignment"}]
            },
            "/v1/harness/runs/run_abc/orchestration": {
                "phase": "executing",
                "cycle": 0,
                "plan_version": 1,
            },
            "/v1/harness/runs/run_abc/locks": {"locks": []},
            "/v1/harness/runs/run_abc/worktrees": {
                "worktrees": [{"task_id": "t1", "branch": "aya/run_abc/t1"}]
            },
        }
        if path not in payloads:
            return httpx.Response(404, json={"error": "no route"})
        return httpx.Response(200, json=payloads[path])

    async def run() -> None:
        harness = client(handler)
        assert (await harness.get_agents("run_abc"))[0]["role"] == "executor"
        assert (await harness.get_agent("run_abc", "executor_1"))["id"] == "executor_1"
        assert (await harness.get_plans("run_abc"))[0]["version"] == 1
        assert (await harness.get_plan("run_abc"))["tasks"][0]["id"] == "t1"
        assert (await harness.get_tasks("run_abc"))[0]["id"] == "t1"
        assert (await harness.get_blackboard("run_abc", kind="finding"))[0]["id"] == 1
        assert await harness.get_conflicts("run_abc") == []
        assert (await harness.get_audit("run_abc"))[0]["payload"]["score"] == 80
        assert (await harness.get_critic("run_abc"))[0]["decision"] == "approve"
        assert (await harness.get_agent_messages("run_abc"))[0]["kind"] == "task_assignment"
        assert (await harness.get_orchestration("run_abc"))["phase"] == "executing"
        assert await harness.get_locks("run_abc") == []
        assert (await harness.get_worktrees("run_abc"))[0]["task_id"] == "t1"
        await harness.close()

    asyncio.run(run())


def test_send_message_permission_decision_and_break() -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        calls.append((request.method, request.url.path, body))
        if request.url.path.endswith("/messages"):
            return httpx.Response(202, json={"run_id": "run_abc", "status": "running"})
        if request.url.path.endswith("/permissions"):
            return httpx.Response(200, json={"permissions": [{"id": "perm_1", "status": "pending"}]})
        if request.url.path.endswith("/decision"):
            return httpx.Response(200, json={"permission": {"id": "perm_1", "status": "allowed"}})
        if request.url.path.endswith("/break"):
            return httpx.Response(200, json={"run_id": "run_abc", "status": "cancelled"})
        return httpx.Response(404)

    async def run() -> None:
        harness = client(handler)
        sent = await harness.send_message(
            "run_abc", "check tests", sender="aya", trigger_agent=False
        )
        assert sent["status"] == "running"
        perms = await harness.get_permissions("run_abc")
        assert perms[0]["id"] == "perm_1"
        decided = await harness.decide_permission("run_abc", "perm_1", "allow", scope="once")
        assert decided["permission"]["status"] == "allowed"
        broken = await harness.break_run("run_abc", mode="instant")
        assert broken["status"] == "cancelled"
        await harness.close()

    asyncio.run(run())
    assert calls[0] == (
        "POST",
        "/v1/harness/runs/run_abc/messages",
        {"content": "check tests", "sender": "aya", "trigger_agent": False},
    )


def test_harness_chat_tool_list_read_and_send() -> None:
    from aya.harness_client import configure_harness_client
    from aya.tools.runtime import HarnessChat

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/harness/runs":
            return httpx.Response(
                200,
                json={
                    "runs": [
                        {
                            "id": "run_web",
                            "status": "done",
                            "task": "Fix bug",
                            "metadata": {"source": "web_ui", "permission_mode": "user"},
                        }
                    ]
                },
            )
        if path == "/v1/harness/runs/run_web":
            return httpx.Response(
                200,
                json={
                    "id": "run_web",
                    "status": "done",
                    "task": "Fix bug",
                    "metadata": {"source": "web_ui", "permission_mode": "user"},
                    "result": {"text": "Fixed"},
                },
            )
        if path == "/v1/harness/runs/run_web/messages" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {"seq": 1, "role": "system", "content": "secret sys", "agent_id": ""},
                        {"seq": 2, "role": "user", "content": "Fix bug", "agent_id": ""},
                        {"seq": 3, "role": "user", "content": "[Tool results]\nok", "agent_id": ""},
                        {"seq": 4, "role": "assistant", "content": "Done", "agent_id": ""},
                    ]
                },
            )
        if path == "/v1/harness/runs/run_web/tool_calls":
            return httpx.Response(200, json={"tool_calls": [{"seq": 1, "tool": "file_read", "status": "ok"}]})
        if path == "/v1/harness/runs/run_web/permissions":
            return httpx.Response(200, json={"permissions": []})
        if path == "/v1/harness/runs/run_web/messages" and request.method == "POST":
            return httpx.Response(200, json={"run_id": "run_web", "status": "done", "posted": True})
        return httpx.Response(404)

    harness = client(handler)
    configure_harness_client(harness)
    tool = HarnessChat()

    async def run() -> None:
        listed = await tool.run({"action": "list"})
        assert listed.success
        assert "run_web" in listed.output

        read = await tool.run({"action": "read", "run_id": "run_web"})
        assert read.success
        parsed = json.loads(read.output)
        assert [m["content"] for m in parsed["conversation"]] == ["Fix bug", "Done"]

        posted = await tool.run(
            {
                "action": "send",
                "run_id": "run_web",
                "message": "Looks good!",
                "trigger_agent": False,
            }
        )
        assert posted.success
        assert "posted" in posted.output
        await harness.close()

    try:
        asyncio.run(run())
    finally:
        configure_harness_client(None)
