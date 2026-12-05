"""AgentTask bridge: HTTP harness first, legacy in-process fallback.

Fallback is used only when the harness is unavailable or its executor is not
ready. Once a run exists, a failure is never retried through the legacy path:
the run is non-idempotent and its state would be ambiguous.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from aya.env_config import get_harness_settings
from aya.harness_client import HarnessClient, HarnessError, Run, get_harness_client

LOGGER = logging.getLogger("aya.harness.runner")

_TERMINAL = {"done", "broken", "cancelled"}


@dataclass(slots=True)
class AgentTaskResult:
    text: str = ""
    steps: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    audit: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    run_id: str | None = None
    backend: str = "harness"


class _Fallback(Exception):
    """Harness cannot execute yet; legacy path may run."""


class _RunFailed(Exception):
    """Run exists or its state is unknown; never fall back."""

    def __init__(self, reason: str, run_id: str | None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.run_id = run_id


async def run_agent_task(
    task: str,
    *,
    plan: str = "",
    model: str | None = None,
    max_steps: int = 12,
    timeout: float = 240.0,
    verify: bool = True,
    context: str = "",
    source: str = "agent_task",
    mode: str = "executor",
) -> AgentTaskResult:
    """Execute AgentTask through harness HTTP, with logged legacy fallback."""
    settings = get_harness_settings()
    client = get_harness_client()
    correlation_id = uuid.uuid4().hex
    try:
        return await _run_http(
            client,
            task,
            plan=plan,
            model=model,
            max_steps=max_steps,
            timeout=timeout,
            verify=verify,
            context=context,
            source=source,
            correlation_id=correlation_id,
            mode=mode,
        )
    except _Fallback as exc:
        if not settings.fallback_enabled:
            LOGGER.error("agent_task harness unavailable and fallback disabled")
            return AgentTaskResult(error=str(exc), backend="harness")
        LOGGER.warning("agent_task fallback to legacy harness: %s", exc)
        return await _run_legacy(
            task,
            plan=plan,
            model=model,
            max_steps=max_steps,
            timeout=timeout,
            verify=verify,
        )
    except _RunFailed as exc:
        LOGGER.error("agent_task harness run failed: %s (run_id=%s)", exc.reason, exc.run_id)
        return AgentTaskResult(
            error=exc.reason,
            run_id=exc.run_id,
            backend="harness",
        )


async def _run_http(
    client: HarnessClient,
    task: str,
    *,
    plan: str,
    model: str | None,
    max_steps: int,
    timeout: float,
    verify: bool,
    context: str,
    source: str,
    correlation_id: str,
    mode: str = "executor",
) -> AgentTaskResult:
    try:
        health = await client.health(correlation_id=correlation_id)
    except HarnessError as exc:
        raise _Fallback(f"harness health failed: {exc.message}") from exc
    if not health.executor_ready:
        raise _Fallback("harness executor not ready")

    metadata: dict[str, Any] = {"source": source}
    if context:
        metadata["context"] = context
    try:
        created = await client.create_run(
            task=task,
            plan=plan,
            model=model,
            budgets={"max_steps": max_steps, "timeout_s": int(timeout)},
            metadata=metadata,
            correlation_id=correlation_id,
        )
    except HarnessError as exc:
        raise _RunFailed(f"harness create_run failed: {exc.message}", None) from exc

    run_id = created.run_id
    try:
        await client.start_run(
            run_id,
            model=model,
            max_steps=max_steps,
            timeout_s=timeout,
            mode=mode,
            correlation_id=correlation_id,
        )
    except HarnessError as exc:
        raise _RunFailed(f"harness start_run failed: {exc.message}", run_id) from exc

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1.0, timeout)
    poll = min(get_harness_settings().poll_interval, 5.0)
    try:
        while True:
            try:
                run = await client.get_run(run_id)
            except HarnessError as exc:
                raise _RunFailed(
                    f"harness run {run_id} state unknown: {exc.message}", run_id
                ) from exc
            if run.status in _TERMINAL:
                return _result_from_run(run)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise _RunFailed(
                    f"harness run {run_id} timed out after {timeout:.0f}s", run_id
                )
            await asyncio.sleep(min(poll, remaining))
    except asyncio.CancelledError:
        await _cancel_quiet(client, run_id)
        raise


async def _cancel_quiet(client: HarnessClient, run_id: str) -> None:
    try:
        await client.cancel_run(run_id)
    except HarnessError as exc:
        LOGGER.debug("harness cancel failed for %s: %s", run_id, exc.message)


def _result_from_run(run: Run) -> AgentTaskResult:
    result = run.result or {}
    error = result.get("error") if run.status in {"broken", "cancelled"} else None
    if run.status in {"broken", "cancelled"} and not error:
        error = f"harness run {run.status}"
    return AgentTaskResult(
        text=str(result.get("text") or ""),
        steps=_int(result.get("steps")),
        tool_counts=_counts(result.get("tool_counts")),
        calls=_list(result.get("calls")),
        audit=_dict(result.get("audit")),
        error=str(error) if error else None,
        run_id=run.id,
        backend="harness",
    )


async def _run_legacy(
    task: str,
    *,
    plan: str,
    model: str | None,
    max_steps: int,
    timeout: float,
    verify: bool,
) -> AgentTaskResult:
    from aya.harness import run_harness

    result = await run_harness(
        task,
        plan=plan,
        model=model,
        max_steps=max_steps,
        timeout=timeout,
        verify=verify,
    )
    return AgentTaskResult(
        text=result.text,
        steps=result.steps,
        tool_counts=dict(result.tool_counts),
        calls=list(result.calls),
        audit=dict(result.audit),
        error=result.error,
        run_id=None,
        backend="legacy",
    )


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _counts(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    counts: dict[str, int] = {}
    for name, count in value.items():
        try:
            counts[str(name)] = int(count or 0)
        except (TypeError, ValueError):
            continue
    return counts


__all__ = ["AgentTaskResult", "run_agent_task"]
