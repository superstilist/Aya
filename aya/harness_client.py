"""Async HTTP client for the independent aya-harness service.

Aya is the only client. The harness never imports Aya Python code; this module
is the single place that knows the v1 harness HTTP contract.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from aya.env_config import HarnessSettings, get_harness_settings

LOGGER = logging.getLogger("aya.harness.client")

_API_VERSION = "1"


class HarnessError(Exception):
    """Mapped harness failure. Never carries headers or the bearer token."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.request_id = request_id

    def __str__(self) -> str:
        return f"{self.message} (kind={self.kind} status={self.status} request_id={self.request_id})"


@dataclass(frozen=True, slots=True)
class RepoStatus:
    path: str
    exists: bool
    writable: bool


@dataclass(frozen=True, slots=True)
class Health:
    status: str
    version: str
    storage: str
    auth: str
    executor_ready: bool
    repo: RepoStatus


@dataclass(frozen=True, slots=True)
class CreatedRun:
    run_id: str
    status: str


@dataclass(slots=True)
class Run:
    id: str
    status: str
    task: str
    plan: str | None = None
    model: str | None = None
    agents: dict[str, Any] = field(default_factory=dict)
    budgets: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    created_at: int = 0
    updated_at: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Run":
        result = data.get("result")
        return cls(
            id=str(data.get("id") or data.get("run_id") or ""),
            status=str(data.get("status") or ""),
            task=str(data.get("task") or ""),
            plan=data.get("plan"),
            model=data.get("model"),
            agents=_object(data.get("agents")),
            budgets=_object(data.get("budgets")),
            metadata=_object(data.get("metadata")),
            result=result if isinstance(result, dict) else None,
            created_at=_int(data.get("created_at")),
            updated_at=_int(data.get("updated_at")),
        )


@dataclass(slots=True)
class HarnessEvent:
    id: int
    run_id: str
    seq: int
    kind: str
    payload: dict[str, Any]
    created_at: int


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class HarnessClient:
    """Thin async harness client: bearer auth, pooling, safe-op retries."""

    def __init__(
        self,
        settings: HarnessSettings,
        *,
        client: httpx.AsyncClient | None = None,
        retry_attempts: int = 2,
    ) -> None:
        self.settings = settings
        self.retry_attempts = max(0, retry_attempts)
        self._client = client or httpx.AsyncClient(
            base_url=settings.url.rstrip("/"),
            timeout=httpx.Timeout(settings.timeout),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "HarnessClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    def _headers(self, correlation_id: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Harness-Api-Version": _API_VERSION,
        }
        if self.settings.token:
            headers["Authorization"] = f"Bearer {self.settings.token}"
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        correlation_id: str | None = None,
        retry: int | None = None,
    ) -> httpx.Response:
        attempts = self.retry_attempts if retry is None else retry
        attempt = 0
        while True:
            request_id = uuid.uuid4().hex
            headers = self._headers(correlation_id)
            headers["X-Request-Id"] = request_id
            try:
                response = await self._client.request(
                    method, path, headers=headers, json=body
                )
            except httpx.TimeoutException as exc:
                raise HarnessError(
                    "timeout",
                    f"harness {method} {path} timed out",
                    request_id=request_id,
                ) from exc
            except httpx.HTTPError as exc:
                if attempt < attempts:
                    attempt += 1
                    LOGGER.debug(
                        "harness %s %s transport error, retry %d request_id=%s",
                        method,
                        path,
                        attempt,
                        request_id,
                    )
                    await asyncio.sleep(0.2 * attempt)
                    continue
                raise HarnessError(
                    "unavailable",
                    f"harness {method} {path} unreachable: {type(exc).__name__}",
                    request_id=request_id,
                ) from exc

            if response.status_code >= 400:
                kind = self._status_kind(response.status_code)
                if kind in {"server", "rate_limit"} and attempt < attempts:
                    attempt += 1
                    LOGGER.debug(
                        "harness %s %s status=%d, retry %d request_id=%s",
                        method,
                        path,
                        response.status_code,
                        attempt,
                        request_id,
                    )
                    await asyncio.sleep(0.2 * attempt)
                    continue
                raise HarnessError(
                    kind,
                    f"harness {method} {path} HTTP {response.status_code}",
                    status=response.status_code,
                    request_id=request_id,
                )
            return response

    @staticmethod
    def _status_kind(status: int) -> str:
        if status in {401, 403}:
            return "auth"
        if status == 404:
            return "not_found"
        if status in {400, 422}:
            return "bad_request"
        if status == 429:
            return "rate_limit"
        if status >= 500:
            return "server"
        return "invalid"

    @staticmethod
    async def _json(response: httpx.Response) -> Any:
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise HarnessError(
                "invalid",
                f"harness returned invalid JSON from {response.request.url.path}",
            ) from exc

    async def health(self, *, correlation_id: str | None = None) -> Health:
        response = await self._request(
            "GET", "/health", correlation_id=correlation_id
        )
        data = await self._json(response)
        if not isinstance(data, dict):
            raise HarnessError("invalid", "harness health payload is not an object")
        repo = data.get("repo") if isinstance(data.get("repo"), dict) else {}
        return Health(
            status=str(data.get("status") or ""),
            version=str(data.get("version") or ""),
            storage=str(data.get("storage") or ""),
            auth=str(data.get("auth") or ""),
            executor_ready=bool(data.get("executor_ready", False)),
            repo=RepoStatus(
                path=str(repo.get("path") or ""),
                exists=bool(repo.get("exists", False)),
                writable=bool(repo.get("writable", False)),
            ),
        )

    async def repo_status(self) -> RepoStatus:
        response = await self._request("GET", "/v1/harness/repo")
        data = await self._json(response)
        return RepoStatus(
            path=str(data.get("path") or ""),
            exists=bool(data.get("exists", False)),
            writable=bool(data.get("writable", False)),
        )

    async def models(self) -> dict[str, Any]:
        response = await self._request("GET", "/v1/harness/models")
        data = await self._json(response)
        return data if isinstance(data, dict) else {}

    async def create_run(
        self,
        *,
        task: str,
        plan: str = "",
        model: str | None = None,
        budgets: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        agents: list[dict[str, Any]] | None = None,
        correlation_id: str | None = None,
    ) -> CreatedRun:
        body: dict[str, Any] = {"task": task}
        if plan:
            body["plan"] = plan
        if model:
            body["model"] = model
        if budgets:
            body["budgets"] = budgets
        if metadata:
            body["metadata"] = metadata
        if agents:
            body["agents"] = agents
        # POST is not idempotent: never retry an ambiguous create.
        response = await self._request(
            "POST",
            "/v1/harness/runs",
            body=body,
            correlation_id=correlation_id,
            retry=0,
        )
        data = await self._json(response)
        run_id = str(data.get("run_id") or "") if isinstance(data, dict) else ""
        if not run_id:
            raise HarnessError("invalid", "harness create_run response has no run_id")
        return CreatedRun(run_id=run_id, status=str(data.get("status") or "created"))

    async def get_run(self, run_id: str) -> Run:
        response = await self._request("GET", f"/v1/harness/runs/{run_id}")
        data = await self._json(response)
        if not isinstance(data, dict):
            raise HarnessError("invalid", "harness run payload is not an object")
        return Run.from_dict(data)

    async def list_runs(self, limit: int = 100) -> list[Run]:
        response = await self._request(
            "GET", f"/v1/harness/runs?limit={max(1, min(limit, 100))}"
        )
        data = await self._json(response)
        runs = data.get("runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            raise HarnessError("invalid", "harness runs payload is not a list")
        return [Run.from_dict(item) for item in runs if isinstance(item, dict)]

    async def get_events(self, run_id: str) -> list[HarnessEvent]:
        response = await self._request(
            "GET", f"/v1/harness/runs/{run_id}/events"
        )
        data = await self._json(response)
        if not isinstance(data, list):
            raise HarnessError("invalid", "harness events payload is not a list")
        return [
            HarnessEvent(
                id=_int(item.get("id")),
                run_id=str(item.get("run_id") or ""),
                seq=_int(item.get("seq")),
                kind=str(item.get("kind") or ""),
                payload=_object(item.get("payload")),
                created_at=_int(item.get("created_at")),
            )
            for item in data
            if isinstance(item, dict)
        ]

    async def cancel_run(self, run_id: str) -> None:
        await self._request(
            "POST", f"/v1/harness/runs/{run_id}/cancel", retry=0
        )

    async def send_message(
        self,
        run_id: str,
        content: str,
        *,
        model: str | None = None,
        max_steps: int | None = None,
        timeout_s: float | None = None,
        sender: str = "aya",
        trigger_agent: bool = True,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "content": content,
            "sender": sender,
            "trigger_agent": bool(trigger_agent),
        }
        if model:
            body["model"] = model
        if max_steps is not None:
            body["max_steps"] = int(max_steps)
        if timeout_s is not None:
            body["timeout_s"] = max(1, int(timeout_s))
        if permission_mode:
            body["permission_mode"] = permission_mode
        response = await self._request(
            "POST",
            f"/v1/harness/runs/{run_id}/messages",
            body=body,
            retry=0,
        )
        data = await self._json(response)
        return data if isinstance(data, dict) else {}

    async def get_permissions(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._json(
                await self._request("GET", f"/v1/harness/runs/{run_id}/permissions")
            ),
            "permissions",
            "permissions",
        )

    async def decide_permission(
        self,
        run_id: str,
        permission_id: str,
        decision: str,
        scope: str = "once",
    ) -> dict[str, Any]:
        data = await self._json(
            await self._request(
                "POST",
                f"/v1/harness/runs/{run_id}/decision",
                body={
                    "permission_id": permission_id,
                    "decision": decision,
                    "scope": scope,
                },
                retry=0,
            )
        )
        return data if isinstance(data, dict) else {}

    async def break_run(self, run_id: str, mode: str = "instant") -> dict[str, Any]:
        data = await self._json(
            await self._request(
                "POST",
                f"/v1/harness/runs/{run_id}/break",
                body={"mode": mode},
                retry=0,
            )
        )
        return data if isinstance(data, dict) else {}

    async def start_run(
        self,
        run_id: str,
        *,
        model: str | None = None,
        max_steps: int | None = None,
        timeout_s: float | None = None,
        max_tokens: int | None = None,
        policy: dict[str, Any] | None = None,
        mode: str = "executor",
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"mode": mode}
        if model:
            body["model"] = model
        if max_steps is not None:
            body["max_steps"] = int(max_steps)
        if timeout_s is not None:
            body["timeout_s"] = max(1, int(timeout_s))
        if max_tokens is not None:
            body["max_tokens"] = int(max_tokens)
        if policy:
            body["policy"] = policy
        # Starting a run is non-idempotent: never retry.
        response = await self._request(
            "POST",
            f"/v1/harness/runs/{run_id}/start",
            body=body,
            correlation_id=correlation_id,
            retry=0,
        )
        data = await self._json(response)
        if not isinstance(data, dict):
            raise HarnessError("invalid", "harness start_run payload is not an object")
        return data

    async def get_messages(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._json(
                await self._request("GET", f"/v1/harness/runs/{run_id}/messages")
            ),
            "messages",
            "messages",
        )

    async def get_tool_calls(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._json(
                await self._request("GET", f"/v1/harness/runs/{run_id}/tool_calls")
            ),
            "tool_calls",
            "tool_calls",
        )

    async def get_usage(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._json(
                await self._request("GET", f"/v1/harness/runs/{run_id}/usage")
            ),
            "usage",
            "usage",
        )

    async def get_checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._json(
                await self._request("GET", f"/v1/harness/runs/{run_id}/checkpoints")
            ),
            "checkpoints",
            "checkpoints",
        )

    # -- stage 5: multi-agent orchestration --------------------------------

    async def _get_json(self, path: str) -> Any:
        return await self._json(await self._request("GET", path))

    async def get_agents(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/agents"),
            "agents",
            "agents",
        )

    async def get_agent(self, run_id: str, agent_id: str) -> dict[str, Any]:
        data = await self._get_json(f"/v1/harness/runs/{run_id}/agents/{agent_id}")
        agent = data.get("agent") if isinstance(data, dict) else None
        if not isinstance(agent, dict):
            raise HarnessError("invalid", "harness agent payload is not an object")
        return agent

    async def get_plans(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/plans"),
            "plans",
            "plans",
        )

    async def get_plan(self, run_id: str) -> dict[str, Any]:
        data = await self._get_json(f"/v1/harness/runs/{run_id}/plan")
        if not isinstance(data, dict):
            raise HarnessError("invalid", "harness plan payload is not an object")
        return data

    async def get_tasks(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/tasks"),
            "tasks",
            "tasks",
        )

    async def get_blackboard(
        self, run_id: str, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        query = f"?kind={kind}" if kind else ""
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/blackboard{query}"),
            "entries",
            "blackboard",
        )

    async def get_conflicts(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/conflicts"),
            "conflicts",
            "conflicts",
        )

    async def get_audit(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/audit"),
            "audit_reports",
            "audit_reports",
        )

    async def get_critic(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/critic"),
            "critic_reviews",
            "critic_reviews",
        )

    async def get_agent_messages(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/agent_messages"),
            "agent_messages",
            "agent_messages",
        )

    async def get_orchestration(self, run_id: str) -> dict[str, Any]:
        data = await self._get_json(f"/v1/harness/runs/{run_id}/orchestration")
        if not isinstance(data, dict):
            raise HarnessError(
                "invalid", "harness orchestration payload is not an object"
            )
        return data

    async def get_locks(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/locks"),
            "locks",
            "locks",
        )

    async def get_worktrees(self, run_id: str) -> list[dict[str, Any]]:
        return self._records(
            await self._get_json(f"/v1/harness/runs/{run_id}/worktrees"),
            "worktrees",
            "worktrees",
        )

    @staticmethod
    def _records(data: Any, key: str, label: str) -> list[dict[str, Any]]:
        records = data.get(key) if isinstance(data, dict) else None
        if not isinstance(records, list):
            raise HarnessError("invalid", f"harness {label} payload is not a list")
        return [item for item in records if isinstance(item, dict)]

    async def get_tools(self) -> list[dict[str, Any]]:
        data = await self._json(await self._request("GET", "/v1/harness/tools"))
        if not isinstance(data, list):
            raise HarnessError("invalid", "harness tools payload is not a list")
        return [item for item in data if isinstance(item, dict)]

    async def list_grants(self) -> list[dict[str, Any]]:
        """Persistent `always` permission grants held by the harness."""
        return self._records(
            await self._json(await self._request("GET", "/v1/harness/grants")),
            "grants",
            "grants",
        )

    async def revoke_grant(self, grant_id: str) -> dict[str, Any]:
        data = await self._json(
            await self._request(
                "DELETE", f"/v1/harness/grants/{grant_id}", retry=0
            )
        )
        return data if isinstance(data, dict) else {}

    async def list_pending_permissions(self) -> list[dict[str, Any]]:
        """Every pending permission across runs, not scoped to one run."""
        return self._records(
            await self._json(
                await self._request("GET", "/v1/harness/permissions?status=pending")
            ),
            "permissions",
            "permissions",
        )

    async def list_skills(self) -> list[dict[str, Any]]:
        """Skill index of the harness itself (separate from Aya's skills)."""
        data = await self._json(await self._request("GET", "/v1/harness/skills"))
        if isinstance(data, dict):
            for key in ("skills", "data", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
            return []
        if not isinstance(data, list):
            raise HarnessError("invalid", "harness skills payload is not a list")
        return [item for item in data if isinstance(item, dict)]

    async def list_all_permissions(self) -> list[dict[str, Any]]:
        return self._records(
            await self._json(await self._request("GET", "/v1/harness/permissions")),
            "permissions",
            "permissions",
        )

    async def git_status(self) -> dict[str, Any]:
        return self._git(await self._request("GET", "/v1/harness/git/status"))

    async def git_diff(
        self, *, staged: bool = False, path: str | None = None
    ) -> dict[str, Any]:
        query = "?" + "&".join(
            part
            for part in [
                "staged=true" if staged else "",
                f"path={path}" if path else "",
            ]
            if part
        )
        return self._git(await self._request("GET", f"/v1/harness/git/diff{query}"))

    async def git_log(
        self, *, limit: int = 20, path: str | None = None
    ) -> dict[str, Any]:
        query = "?" + "&".join(
            part
            for part in [f"limit={max(1, min(limit, 200))}", f"path={path}" if path else ""]
            if part
        )
        return self._git(await self._request("GET", f"/v1/harness/git/log{query}"))

    async def git_branch(self) -> dict[str, Any]:
        return self._git(await self._request("GET", "/v1/harness/git/branch"))

    @staticmethod
    def _git(response: httpx.Response) -> dict[str, Any]:
        # Synchronous helper: callers already hold the awaited response.
        try:
            data = response.json()
        except (json.JSONDecodeError, ValueError):
            raise HarnessError("invalid", "harness git payload is not valid JSON")
        return data if isinstance(data, dict) else {}

    async def stream_events(
        self, run_id: str, *, correlation_id: str | None = None
    ) -> AsyncIterator[HarnessEvent]:
        """Yield events; accepts SSE now and JSON array for the current API."""
        headers = self._headers(correlation_id)
        headers["Accept"] = "text/event-stream"
        request_id = uuid.uuid4().hex
        headers["X-Request-Id"] = request_id
        async with self._client.stream(
            "GET",
            f"/v1/harness/runs/{run_id}/events",
            headers=headers,
        ) as response:
            if response.status_code >= 400:
                raise HarnessError(
                    self._status_kind(response.status_code),
                    f"harness events HTTP {response.status_code}",
                    status=response.status_code,
                    request_id=request_id,
                )
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" not in content_type:
                data = await response.aread()
                try:
                    payload = json.loads(data)
                except (json.JSONDecodeError, ValueError) as exc:
                    raise HarnessError(
                        "invalid", "harness events payload is not valid JSON"
                    ) from exc
                for item in payload if isinstance(payload, list) else []:
                    if isinstance(item, dict):
                        yield _event(item)
                return
            buffer = ""
            async for chunk in response.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    data_line = next(
                        (
                            line[5:].strip()
                            for line in block.splitlines()
                            if line.startswith("data:")
                        ),
                        None,
                    )
                    if not data_line or data_line == "[DONE]":
                        continue
                    try:
                        item = json.loads(data_line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict):
                        yield _event(item)


def _event(item: dict[str, Any]) -> HarnessEvent:
    return HarnessEvent(
        id=_int(item.get("id")),
        run_id=str(item.get("run_id") or ""),
        seq=_int(item.get("seq")),
        kind=str(item.get("kind") or ""),
        payload=_object(item.get("payload")),
        created_at=_int(item.get("created_at")),
    )


_CLIENT: HarnessClient | None = None


def get_harness_client() -> HarnessClient:
    """Return the process-wide client, building it from settings on first use."""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = HarnessClient(get_harness_settings())
    return _CLIENT


def configure_harness_client(client: HarnessClient | None) -> None:
    """Inject a client (tests, app lifecycle) or clear the singleton."""
    global _CLIENT
    _CLIENT = client


async def close_harness_client() -> None:
    global _CLIENT
    if _CLIENT is not None:
        await _CLIENT.close()
        _CLIENT = None


def validate_harness_settings(settings: HarnessSettings) -> list[str]:
    warnings: list[str] = []
    if not settings.url:
        warnings.append("AYA_HARNESS_URL is empty")
    if not settings.token:
        warnings.append("AYA_HARNESS_TOKEN is empty; harness auth is disabled")
    if settings.required and not settings.token:
        warnings.append("harness is required but AYA_HARNESS_TOKEN is empty")
    return warnings


async def startup_check() -> None:
    """Validate harness config at boot; fail fast when harness is required."""
    settings = get_harness_settings()
    for warning in validate_harness_settings(settings):
        LOGGER.warning("harness config: %s", warning)
    client = get_harness_client()
    try:
        health = await client.health()
    except HarnessError as exc:
        if settings.required:
            raise RuntimeError(
                f"aya-harness is required but unreachable: {exc.message}"
            ) from exc
        LOGGER.warning("harness unavailable at startup; legacy fallback active: %s", exc)
        return
    if settings.required and not health.executor_ready:
        raise RuntimeError("aya-harness executor is not ready but fallback is disabled")
    LOGGER.info(
        "harness ready url=%s executor_ready=%s fallback=%s",
        settings.url,
        health.executor_ready,
        "enabled" if settings.fallback_enabled else "disabled",
    )


__all__ = [
    "CreatedRun",
    "HarnessClient",
    "HarnessError",
    "HarnessEvent",
    "Health",
    "RepoStatus",
    "Run",
    "close_harness_client",
    "configure_harness_client",
    "get_harness_client",
    "startup_check",
    "validate_harness_settings",
]
