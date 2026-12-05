"""Harness control tools: Aya drives the separate coding-agent service.

The harness is its own process with its own workspace and state. These tools
are thin wrappers over :mod:`aya.harness_client` — no coding happens here, and
nothing in this module touches files, git or the shell directly.

All of them live in the ``harness`` skill, so the model only sees their
schemas after calling ``skill("harness")``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from aya.harness_client import HarnessError, get_harness_client
from aya.tools.runtime import Tool, ToolResult

LOGGER = logging.getLogger("aya.tools.harness")

_MAX_EVENT_CHARS = 6000
_MAX_ROWS = 40


def _dumps(value: Any, limit: int = _MAX_EVENT_CHARS) -> str:
    """Compact JSON, truncated so one tool result cannot flood the context."""
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > limit:
        return text[:limit] + f"\n… truncated ({len(text) - limit} chars)"
    return text


def _require(args: dict[str, Any], key: str) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise ValueError(f"{key} is required")
    return value


class _HarnessTool(Tool):
    """Shared error handling: harness failures are reported, never raised."""

    async def _call(self, action: Any) -> ToolResult:
        try:
            result = await action
        except HarnessError as exc:
            LOGGER.warning("harness tool %s failed: %s", self.name, exc)
            return ToolResult(False, "", f"harness error: {exc}")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        except Exception as exc:  # noqa: BLE001 - never break the turn
            LOGGER.exception("harness tool %s crashed", self.name)
            return ToolResult(False, "", f"harness tool failed: {exc}")
        return ToolResult(True, result)


class HarnessRun(_HarnessTool):
    name = "harness_run"
    description = (
        "Hand a coding or repository task to the separate harness service and "
        "get a run_id back immediately. The work continues in the background; "
        "check it with harness_status and harness_events."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            task = _require(arguments, "task")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        client = get_harness_client()
        plan = str(arguments.get("plan") or "").strip()
        model = str(arguments.get("model") or "").strip() or None
        agents = arguments.get("agents")
        result = await self._call(
            client.create_run(
                task=task,
                plan=plan,
                model=model,
                agents=agents if isinstance(agents, list) else None,
            )
        )
        if not result.success:
            return result
        return ToolResult(
            True,
            f"run_id={result.output.run_id} status={result.output.status}\n"
            "Use harness_status / harness_events to follow it.",
        )


class HarnessStatus(_HarnessTool):
    name = "harness_status"
    description = (
        "Current status of one harness run, or a list of recent runs when no "
        "run_id is given."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        client = get_harness_client()
        run_id = str(arguments.get("run_id") or "").strip()
        if not run_id:
            runs = await self._call(client.list_runs(limit=10))
            if not runs.success:
                return runs
            rows = [
                {
                    "run_id": run.id,
                    "status": run.status,
                    "task": (run.task or "")[:120],
                }
                for run in runs.output[:_MAX_ROWS]
            ]
            return ToolResult(True, _dumps(rows))
        run = await self._call(client.get_run(run_id))
        if not run.success:
            return run
        current = run.output
        return ToolResult(
            True,
            _dumps(
                {
                    "run_id": current.id,
                    "status": current.status,
                    "task": current.task,
                    "model": current.model,
                    "plan": current.plan,
                    "result": current.result,
                    "created_at": current.created_at,
                    "updated_at": current.updated_at,
                }
            ),
        )


class HarnessEvents(_HarnessTool):
    name = "harness_events"
    description = (
        "Recent events for a run: steps, tool calls, permission pauses and "
        "errors. Use it to report what the harness actually did."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        limit = arguments.get("limit", 25)
        try:
            limit = max(1, min(int(limit), _MAX_ROWS))
        except (TypeError, ValueError):
            limit = 25
        events = await self._call(get_harness_client().get_events(run_id))
        if not events.success:
            return events
        tail = events.output[-limit:]
        rows = [
            {
                "seq": event.seq,
                "kind": event.kind,
                "payload": event.payload,
            }
            for event in tail
        ]
        return ToolResult(
            True,
            f"{len(events.output)} event(s), showing last {len(rows)}:\n"
            + _dumps(rows),
        )


class HarnessCancel(_HarnessTool):
    name = "harness_cancel"
    description = "Stop a running harness run cleanly."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        result = await self._call(get_harness_client().cancel_run(run_id))
        if not result.success:
            return result
        return ToolResult(True, f"cancelled run {run_id}")


class HarnessMessage(_HarnessTool):
    name = "harness_message"
    description = (
        "Send a message into an existing harness run, optionally triggering "
        "another agent turn."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
            content = _require(arguments, "content")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        result = await self._call(
            get_harness_client().send_message(
                run_id,
                content,
                trigger_agent=bool(arguments.get("trigger_agent", True)),
            )
        )
        if not result.success:
            return result
        return ToolResult(True, _dumps(result.output, limit=2000))


class HarnessPermissionList(_HarnessTool):
    name = "harness_permission_list"
    description = (
        "List permissions waiting for a decision, either for one run or "
        "across every run."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        client = get_harness_client()
        run_id = str(arguments.get("run_id") or "").strip()
        if run_id:
            pending = await self._call(client.get_permissions(run_id))
        else:
            pending = await self._call(client.list_pending_permissions())
        if not pending.success:
            return pending
        if not pending.output:
            return ToolResult(True, "No pending permissions.")
        return ToolResult(True, _dumps(pending.output[:_MAX_ROWS]))


class HarnessPermissionDecide(_HarnessTool):
    name = "harness_permission_decide"
    description = (
        "Answer one pending permission: decision is allow or deny, scope is "
        "once, session or always. 'always' creates a persistent grant."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
            permission_id = _require(arguments, "permission_id")
            decision = _require(arguments, "decision").lower()
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        if decision not in {"allow", "deny"}:
            return ToolResult(False, "", "decision must be 'allow' or 'deny'")
        scope = str(arguments.get("scope") or "once").strip().lower()
        if scope not in {"once", "session", "always"}:
            return ToolResult(False, "", "scope must be once, session or always")
        result = await self._call(
            get_harness_client().decide_permission(
                run_id, permission_id, decision, scope
            )
        )
        if not result.success:
            return result
        return ToolResult(True, _dumps(result.output, limit=2000))


class HarnessGrants(_HarnessTool):
    name = "harness_grants"
    description = "List persistent 'always allow' grants the harness holds."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        grants = await self._call(get_harness_client().list_grants())
        if not grants.success:
            return grants
        if not grants.output:
            return ToolResult(True, "No persistent grants.")
        return ToolResult(True, _dumps(grants.output[:_MAX_ROWS]))


class HarnessRevoke(_HarnessTool):
    name = "harness_revoke"
    description = "Revoke one persistent permission grant by id."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            grant_id = _require(arguments, "grant_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        result = await self._call(get_harness_client().revoke_grant(grant_id))
        if not result.success:
            return result
        return ToolResult(True, f"revoked grant {grant_id}")


class HarnessPlan(_HarnessTool):
    name = "harness_plan"
    description = "Plan and task list the harness agent is working through."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        client = get_harness_client()
        orchestration = await self._call(client.get_orchestration(run_id))
        if not orchestration.success:
            return orchestration
        return ToolResult(True, _dumps(orchestration.output))


class HarnessTasks(_HarnessTool):
    name = "harness_tasks"
    description = "Task list and blackboard of a multi-agent harness run."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        client = get_harness_client()
        tasks = await self._call(client.get_tasks(run_id))
        if not tasks.success:
            return tasks
        blackboard = await self._call(client.get_blackboard(run_id))
        payload = {
            "tasks": tasks.output[:_MAX_ROWS],
            "blackboard": blackboard.output[:_MAX_ROWS] if blackboard.success else [],
        }
        return ToolResult(True, _dumps(payload))


class HarnessUsage(_HarnessTool):
    name = "harness_usage"
    description = "Token and cost usage recorded for a harness run."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        usage = await self._call(get_harness_client().get_usage(run_id))
        if not usage.success:
            return usage
        return ToolResult(True, _dumps(usage.output[:_MAX_ROWS]))


class HarnessAgents(_HarnessTool):
    name = "harness_agents"
    description = "Agents in a run (planner, executor, auditor, critic) and their state."

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        try:
            run_id = _require(arguments, "run_id")
        except ValueError as exc:
            return ToolResult(False, "", str(exc))
        client = get_harness_client()
        agents = await self._call(client.get_agents(run_id))
        if not agents.success:
            return agents
        worktrees = await self._call(client.get_worktrees(run_id))
        payload = {
            "agents": agents.output[:_MAX_ROWS],
            "worktrees": worktrees.output[:_MAX_ROWS] if worktrees.success else [],
        }
        return ToolResult(True, _dumps(payload))


class HarnessGit(_HarnessTool):
    name = "harness_git"
    description = (
        "Read git state from the harness workspace: action is status, diff, "
        "log or branch."
    )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action") or "status").strip().lower()
        client = get_harness_client()
        if action == "status":
            result = await self._call(client.git_status())
        elif action == "diff":
            result = await self._call(
                client.git_diff(
                    staged=bool(arguments.get("staged", False)),
                    path=str(arguments.get("path") or "") or None,
                )
            )
        elif action == "log":
            try:
                limit = max(1, min(int(arguments.get("limit", 20)), 200))
            except (TypeError, ValueError):
                limit = 20
            result = await self._call(
                client.git_log(
                    limit=limit, path=str(arguments.get("path") or "") or None
                )
            )
        elif action == "branch":
            result = await self._call(client.git_branch())
        else:
            return ToolResult(
                False, "", "action must be status, diff, log or branch"
            )
        if not result.success:
            return result
        return ToolResult(True, _dumps(result.output))


HARNESS_TOOLS = (
    HarnessRun,
    HarnessStatus,
    HarnessEvents,
    HarnessCancel,
    HarnessMessage,
    HarnessPermissionList,
    HarnessPermissionDecide,
    HarnessGrants,
    HarnessRevoke,
    HarnessPlan,
    HarnessTasks,
    HarnessUsage,
    HarnessAgents,
    HarnessGit,
)


def register_harness_tools(registry: Any) -> int:
    """Add every harness tool to a ToolRegistry. Returns how many were added."""
    for tool_type in HARNESS_TOOLS:
        registry.register(tool_type())
    return len(HARNESS_TOOLS)


__all__ = [
    "HARNESS_TOOLS",
    "HarnessAgents",
    "HarnessCancel",
    "HarnessEvents",
    "HarnessGit",
    "HarnessGrants",
    "HarnessMessage",
    "HarnessPermissionDecide",
    "HarnessPermissionList",
    "HarnessPlan",
    "HarnessRevoke",
    "HarnessRun",
    "HarnessStatus",
    "HarnessTasks",
    "HarnessUsage",
    "register_harness_tools",
]
