"""Own subagent harness: one executor agent for tool work, one audit agent.

No external agent service. The executor is a model loop over Aya's own tool
registry; the auditor re-reads the transcript, counts tool usage, checks plan
adherence and flags bad or unverified results.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from aya.api.helpers import _dedupe_tool_calls, _execute_tool_calls, _tool_key
from aya.api.shared import parse_tool_calls
from aya.model_router import get_model_router
from aya.router_client import get_router_client
from aya.tools.runtime import (
    ToolRegistry,
    build_registry,
    filter_tool_documentation,
    load_tool_documentation,
)

LOGGER = logging.getLogger("aya.harness")

AGENT_TOOL_NAMES = {
    "file_read",
    "file_create",
    "file_edit",
    "file_delete",
    "python_exec",
    "git_status",
    "git_diff",
    "web_search",
    "web_fetch",
    "http_request",
    "deep_research",
    "browser_use",
}

_DEFAULT_MAX_STEPS = 12
_DEFAULT_TIMEOUT = 240.0
_MAX_PARSE_RETRIES = 2
_MAX_HISTORY_MESSAGES = 40


@dataclass(slots=True)
class HarnessResult:
    text: str = ""
    steps: int = 0
    tool_counts: dict[str, int] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    audit: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "steps": self.steps,
            "tool_counts": self.tool_counts,
            "calls": self.calls,
            "audit": self.audit,
            "error": self.error,
        }


def _system_prompt(task: str, plan: str, tool_names: set[str]) -> str:
    docs = filter_tool_documentation(load_tool_documentation(), tool_names)
    plan_text = f"Approved plan:\n{plan}\n\n" if plan else "Plan the work yourself.\n\n"
    return (
        "You are Aya's execution subagent. You work directly on the project repository.\n\n"
        f"{plan_text}Task: {task}\n\n"
        "Rules:\n"
        "- Inspect before changing. Emit XML tool calls exactly as documented.\n"
        "- Make the smallest change that satisfies the task.\n"
        "- Verify with a concrete command or test before finishing; include the exact "
        "command and its output in the final message.\n"
        "- Never claim success without tool output.\n"
        "- If blocked, state the exact blocker.\n\n"
        f"Available tools:\n{docs}\n"
    )


def _audit_prompt() -> str:
    return (
        "You are Aya's audit subagent. Review the executor transcript below.\n"
        "Count what was used, whether the work followed the plan, and what is bad "
        "(failed tools, wrong files, missing verification, unsupported claims).\n"
        "Return JSON only with keys: plan_adherence (string), bad (array of strings), "
        "missing_verification (bool), score (integer 0-10)."
    )


def _transcript(
    task: str, plan: str, calls: list[dict[str, Any]], text: str, error: str | None
) -> str:
    lines = [
        f"Task: {task}",
        f"Plan: {plan or '-'}",
        f"Final error: {error or '-'}",
        f"Final message: {text[:4000] or '-'}",
        "Actions:",
    ]
    for index, call in enumerate(calls, 1):
        args = json.dumps(call.get("arguments") or {}, ensure_ascii=False)[:500]
        result = str(call.get("result") or "")[:500]
        lines.append(
            f"{index}. {call.get('name')} args={args} ok={call.get('ok')} result={result}"
        )
    return "\n".join(lines)


def _parse_json(text: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def _audit(
    client: Any,
    router: Any,
    *,
    task: str,
    plan: str,
    calls: list[dict[str, Any]],
    text: str,
    error: str | None,
    model: str | None,
) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": _audit_prompt()},
        {
            "role": "user",
            "content": _transcript(task, plan, calls, text, error),
        },
    ]
    result = await router.chat(
        client, messages, query="audit", source="harness", explicit=model
    )
    raw = str(
        result.get("choices", [{}])[0].get("message", {}).get("content", "")
    )
    parsed = _parse_json(raw)
    if parsed is None:
        return {"raw": raw[:2000], "parse_error": True}
    return parsed


def _restricted_registry(full: ToolRegistry) -> ToolRegistry:
    registry = ToolRegistry()
    for name in AGENT_TOOL_NAMES:
        tool = full.get(name)
        if tool is not None:
            registry.register(tool)
    return registry


def _trim_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep leading system prompts plus the most recent exchanges."""
    if len(messages) <= _MAX_HISTORY_MESSAGES:
        return messages
    head: list[dict[str, Any]] = []
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        head.append(messages[index])
        index += 1
    return head + messages[len(messages) - _MAX_HISTORY_MESSAGES :]


async def run_harness(
    task: str,
    *,
    plan: str = "",
    model: str | None = None,
    audit_model: str | None = None,
    max_steps: int = _DEFAULT_MAX_STEPS,
    timeout: float = _DEFAULT_TIMEOUT,
    verify: bool = True,
    token_budget: int | None = None,
    registry: ToolRegistry | None = None,
    client: Any | None = None,
    model_router: Any | None = None,
) -> HarnessResult:
    """Run the executor subagent, then the audit subagent when ``verify``."""
    if not task.strip():
        return HarnessResult(error="task is required")
    full = registry or build_registry()
    registry_limited = _restricted_registry(full)
    client = client or get_router_client()
    router = model_router or get_model_router()

    messages = [
        {"role": "system", "content": _system_prompt(task, plan, AGENT_TOOL_NAMES)},
        {"role": "user", "content": task},
    ]
    calls: list[dict[str, Any]] = []
    text = ""
    error: str | None = None
    usage_total = 0
    parse_retries = 0
    seen_calls: set[str] = set()
    repeats = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(10.0, timeout)

    for step in range(max(1, max_steps)):
        if loop.time() >= deadline:
            error = f"harness timed out after {timeout:.0f}s"
            break
        messages = _trim_history(messages)
        result = await router.chat(
            client,
            messages,
            query=task,
            source="harness",
            task="code",
            explicit=model,
        )
        if result.get("error"):
            error = str(result.get("error"))
            break
        text = str(
            result.get("choices", [{}])[0].get("message", {}).get("content", "")
        )
        usage = result.get("usage") or {}
        try:
            usage_total += int(usage.get("prompt_tokens") or 0) + int(
                usage.get("completion_tokens") or 0
            )
        except (TypeError, ValueError):
            pass
        if token_budget is not None and usage_total > token_budget:
            error = (
                f"harness token budget exceeded: {usage_total} > {token_budget}"
            )
            break

        parsed = parse_tool_calls(text) if text else None
        if not parsed:
            # A malformed <tool> block is recoverable: ask for one valid call
            # instead of ending the run with the raw fragment as its result.
            if "<tool" in text and parse_retries < _MAX_PARSE_RETRIES:
                parse_retries += 1
                messages = list(messages)
                messages.append({"role": "assistant", "content": text})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Tool call format error] The <tool> call could not be "
                            'parsed. Reply with exactly one valid call: <tool '
                            'name="tool_name"><args>{"key":"value"}</args></tool>'
                        ),
                    }
                )
                continue
            break
        parsed = _dedupe_tool_calls(parsed)
        keys = {_tool_key(call) for call in parsed}
        if keys and keys <= seen_calls:
            repeats += 1
            if repeats >= 2:
                error = error or "harness stopped after repeated identical tool calls"
                break
            messages = list(messages)
            messages.append({"role": "assistant", "content": text})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "[Note] You already ran that exact tool call. Use its "
                        "result, try a different call, or reply with plain text."
                    ),
                }
            )
            continue
        seen_calls |= keys
        repeats = 0
        tool_results = await _execute_tool_calls(registry_limited, parsed)
        failures = 0
        for call, item in zip(parsed, tool_results):
            content = str(item.get("content") or "")
            ok = not content.startswith("[Tool error")
            if not ok:
                failures += 1
            calls.append(
                {
                    "name": call.get("name"),
                    "arguments": call.get("arguments") or {},
                    "ok": ok,
                    "result": content[:4000],
                }
            )
        messages = list(messages)
        messages.append({"role": "assistant", "content": text})
        feedback = "[Tool results]\n" + "\n\n".join(
            str(item.get("content") or "") for item in tool_results
        )
        if failures:
            feedback += (
                f"\n\n[Note] {failures} tool call(s) failed. Read the errors above, "
                "correct the arguments or target, and try a different approach."
            )
        messages.append({"role": "user", "content": feedback})
    else:
        error = error or f"harness stopped after {max_steps} steps"

    counts = dict(Counter(str(call.get("name") or "?") for call in calls))
    audit: dict[str, Any] = {}
    if verify:
        try:
            audit = await _audit(
                client,
                router,
                task=task,
                plan=plan,
                calls=calls,
                text=text,
                error=error,
                model=audit_model,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("harness audit failed: %s", exc)
            audit = {"error": str(exc)}
    audit["tool_counts"] = counts
    audit["total_calls"] = len(calls)
    return HarnessResult(
        text=text,
        steps=len(calls),
        tool_counts=counts,
        calls=calls,
        audit=audit,
        error=error,
    )


__all__ = [
    "AGENT_TOOL_NAMES",
    "HarnessResult",
    "run_harness",
]
