"""AgentTask HTTP harness path, fallback rules and cancellation checks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from aya.env_config import HarnessSettings
from aya.harness_client import CreatedRun, HarnessError, Health, RepoStatus, Run
from aya.tools.runtime import AgentTask


def settings(**overrides) -> HarnessSettings:
    values = {
        "url": "http://harness.test",
        "token": "secret",
        "timeout": 30.0,
        "fallback_enabled": True,
        "poll_interval": 0.02,
    }
    values.update(overrides)
    return HarnessSettings(**values)


def ready_health() -> Health:
    return Health(
        status="ok",
        version="0.1.0",
        storage="ok",
        auth="enabled",
        executor_ready=True,
        repo=RepoStatus(path="/repo", exists=True, writable=True),
    )


def not_ready_health() -> Health:
    return Health(
        status="ok",
        version="0.1.0",
        storage="ok",
        auth="enabled",
        executor_ready=False,
        repo=RepoStatus(path="/repo", exists=True, writable=True),
    )


def done_run(run_id: str = "run_http") -> Run:
    return Run(
        id=run_id,
        status="done",
        task="fix",
        result={
            "text": "fixed it",
            "steps": 3,
            "tool_counts": {"file_edit": 1},
            "calls": [],
            "audit": {"score": 9},
        },
    )


class FakeClient:
    def __init__(
        self,
        health: Health,
        runs: list[Run] | None = None,
        get_error: HarnessError | None = None,
        default_status: str = "done",
    ) -> None:
        self._health = health
        self._runs = list(runs or [])
        self._get_error = get_error
        self._default_status = default_status
        self.created: list[dict] = []
        self.started: list[dict] = []
        self.cancel_calls: list[str] = []

    async def health(self, correlation_id: str | None = None) -> Health:
        return self._health

    async def create_run(self, **kwargs) -> CreatedRun:
        self.created.append(kwargs)
        return CreatedRun(run_id="run_http", status="created")

    async def start_run(self, run_id: str, **kwargs) -> dict:
        self.started.append({"run_id": run_id, **kwargs})
        return {"run_id": run_id, "status": "running"}

    async def get_run(self, run_id: str) -> Run:
        if self._get_error is not None:
            raise self._get_error
        if self._runs:
            return self._runs.pop(0)
        return Run(id=run_id, status=self._default_status, task="fix")

    async def cancel_run(self, run_id: str) -> None:
        self.cancel_calls.append(run_id)


def patch_runner(monkeypatch, client: FakeClient, harness_settings: HarnessSettings):
    monkeypatch.setattr(
        "aya.harness_runner.get_harness_client", lambda: client
    )
    monkeypatch.setattr(
        "aya.harness_runner.get_harness_settings", lambda: harness_settings
    )


def legacy_spy(monkeypatch, text: str = "legacy done"):
    calls: list[dict] = []

    async def fake_run_harness(task, **kwargs):
        calls.append({"task": task, **kwargs})
        return SimpleNamespace(
            text=text,
            steps=1,
            tool_counts={"legacy": 1},
            calls=[],
            audit={"score": 5},
            error=None,
        )

    monkeypatch.setattr("aya.harness.run_harness", fake_run_harness)
    return calls


def test_agent_task_uses_http_harness(monkeypatch) -> None:
    fake = FakeClient(ready_health(), runs=[done_run()])
    patch_runner(monkeypatch, fake, settings())
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run(
            {"task": "fix", "context": "repo", "max_steps": 5, "timeout": 10}
        )
        assert result.success is True
        assert "fixed it" in result.output
        assert "[harness audit]" in result.output

    asyncio.run(run())
    assert len(fake.created) == 1
    assert fake.created[0]["metadata"] == {
        "source": "agent_task",
        "context": "repo",
    }
    assert fake.created[0]["budgets"] == {"max_steps": 5, "timeout_s": 10}
    assert fake.started == [
        {
            "run_id": "run_http",
            "model": None,
            "max_steps": 5,
            "timeout_s": 10.0,
            "mode": "executor",
            "correlation_id": fake.started[0]["correlation_id"],
        }
    ]
    assert legacy == []


def test_agent_task_falls_back_when_executor_not_ready(monkeypatch) -> None:
    fake = FakeClient(not_ready_health())
    patch_runner(monkeypatch, fake, settings())
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run({"task": "fix"})
        assert result.success is True
        assert "legacy done" in result.output

    asyncio.run(run())
    assert fake.created == []
    assert len(legacy) == 1


def test_agent_task_fallback_disabled_returns_error(monkeypatch) -> None:
    fake = FakeClient(not_ready_health())
    patch_runner(monkeypatch, fake, settings(fallback_enabled=False))
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run({"task": "fix"})
        assert result.success is False
        assert "executor not ready" in (result.error or "")

    asyncio.run(run())
    assert legacy == []


def test_agent_task_never_falls_back_after_run_created(monkeypatch) -> None:
    fake = FakeClient(
        ready_health(),
        get_error=HarnessError("unavailable", "connection lost"),
    )
    patch_runner(monkeypatch, fake, settings())
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run({"task": "fix"})
        assert result.success is False
        assert "state unknown" in (result.error or "")

    asyncio.run(run())
    assert len(fake.created) == 1
    assert legacy == []


def test_agent_task_timeout_does_not_fall_back(monkeypatch) -> None:
    fake = FakeClient(ready_health(), default_status="running")
    patch_runner(monkeypatch, fake, settings(poll_interval=0.02))
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run({"task": "fix", "timeout": 0.2})
        assert result.success is False
        assert "timed out" in (result.error or "")

    asyncio.run(run())
    assert legacy == []


def test_agent_task_cancellation_calls_cancel(monkeypatch) -> None:
    fake = FakeClient(ready_health(), default_status="running")
    patch_runner(monkeypatch, fake, settings(poll_interval=0.02))

    async def run() -> None:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                AgentTask().run({"task": "fix", "timeout": 30}), timeout=0.2
            )

    asyncio.run(run())
    assert fake.cancel_calls == ["run_http"]


def test_agent_task_start_failure_never_falls_back(monkeypatch) -> None:
    fake = FakeClient(ready_health())
    patch_runner(monkeypatch, fake, settings())

    async def failing_start(run_id: str, **kwargs) -> dict:
        raise HarnessError("bad_request", "cannot start")

    fake.start_run = failing_start  # type: ignore[method-assign]
    legacy = legacy_spy(monkeypatch)

    async def run() -> None:
        result = await AgentTask().run({"task": "fix"})
        assert result.success is False
        assert "start_run failed" in (result.error or "")

    asyncio.run(run())
    assert len(fake.created) == 1
    assert legacy == []
