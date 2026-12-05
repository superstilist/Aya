"""Run skill scripts as tools.

A skill declares ``provides:`` names in its ``SKILL.md``; each name is backed by
a Python file under ``aya/skills/<skill>/tools/``. Discovery happens once at
startup (cheap: a directory glob), execution happens lazily on first call.

The subprocess boundary is not a trust boundary — the script holds a scoped
token — so the real guard is the capability whitelist in the manifest, checked
per call by :mod:`aya.api.routes.sdk`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aya.tools.runtime import Tool, ToolResult

LOGGER = logging.getLogger("aya.tools.script")

_SKILLS_DIR = Path(__file__).parent.parent / "skills"
_PROJECT_ROOT = _SKILLS_DIR.parent.parent
DEFAULT_TIMEOUT = 30.0
MAX_OUTPUT_BYTES = 64 * 1024

# Environment variables that must never reach a skill script.
_SCRUBBED = (
    "API_KEY",
    "NINEROUTER_API_KEY",
    "AYA_ROUTER_API_KEY",
    "AYA_HARNESS_TOKEN",
    "AYA_HARNESS_CALLBACK_SECRET",
    "AYA_SANDBOX_TOKEN",
    "TOOLPACK_PASSWORD",
    "API_HASH",
)


@dataclass(slots=True)
class ScriptToolSpec:
    """A tool backed by a Python file in a skill directory."""

    name: str
    skill: str
    script: Path
    tool_name: str
    capabilities: list[str]
    description: str = ""

    def __post_init__(self) -> None:
        if not self.description:
            self.description = f"{self.skill} skill tool"


def _read_manifest_description(script: Path, tool_name: str) -> str:
    """Best-effort: ask the script to list its tools and pick the description.

    Runs with no token, so a script that needs Aya fails fast and we fall back
    to the name. This is a nicety, not a requirement.
    """
    try:
        completed = subprocess.run(
            [sys.executable, str(script), "--list"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(_PROJECT_ROOT),
            env=_script_env({}),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    try:
        payload = json.loads(completed.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return ""
    for entry in payload.get("tools") or []:
        if str(entry.get("name")) == tool_name:
            return str(entry.get("description") or "")
    return ""


def _script_env(extra: dict[str, str]) -> dict[str, str]:
    """A clean environment: scrubbed secrets plus the SDK handshake."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _SCRUBBED and not key.startswith("AYA_SDK_")
    }
    env["PYTHONPATH"] = str(_PROJECT_ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    # Scripts import `aya_sdk`, which lives next to the `aya` package.
    env["PYTHONSAFEPATH"] = ""
    env.update(extra)
    return env


def discover_scripts() -> list[ScriptToolSpec]:
    """Map every ``provides`` name to its script, if the file exists."""
    from aya.skills import get_default_skill_registry

    specs: list[ScriptToolSpec] = []
    registry = get_default_skill_registry()
    for skill in registry.all():
        tools_dir = (_SKILLS_DIR / skill.name / "tools")
        if not tools_dir.is_dir():
            continue
        scripts = sorted(tools_dir.glob("*.py"))
        if not scripts:
            continue
        declared = set(skill.provides)
        for script in scripts:
            for tool_name in _script_tool_names(script, declared):
                specs.append(
                    ScriptToolSpec(
                        name=tool_name,
                        skill=skill.name,
                        script=script,
                        tool_name=tool_name,
                        capabilities=list(skill.capabilities),
                    )
                )
    return specs


def _script_tool_names(script: Path, declared: set[str]) -> list[str]:
    """Tool names a script provides: its --list output, else the filename."""
    try:
        completed = subprocess.run(
            [sys.executable, str(script), "--list"],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=str(_PROJECT_ROOT),
            env=_script_env({}),
        )
        if completed.returncode == 0:
            payload = json.loads(completed.stdout.strip() or "{}")
            names = [
                str(entry.get("name"))
                for entry in payload.get("tools") or []
                if entry.get("name")
            ]
            if names:
                return names
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    fallback = script.stem
    return [fallback] if not declared or fallback in declared else [fallback]


class ScriptTool(Tool):
    """One tool call = one subprocess. Timeout and output are both capped."""

    def __init__(self, spec: ScriptToolSpec, api_url: str = "") -> None:
        self.name = spec.name
        self.description = spec.description
        self.spec = spec
        self._api_url = api_url

    def _sdk_url(self) -> str:
        if self._api_url:
            return self._api_url
        host = os.environ.get("AYA_SDK_HOST", "127.0.0.1")
        port = os.environ.get("AYA_PORT", "")
        if not port:
            try:
                from aya.core.config import ConfigManager

                port = str(ConfigManager().get_nested("server", "port", default=8081))
            except Exception:  # noqa: BLE001 - fall back to the default port
                port = "8081"
        return f"http://{host}:{port}"

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        from aya.api.routes.sdk import issue_skill_token, revoke_skill_token

        token = issue_skill_token(self.spec.skill, self.spec.capabilities)
        env = _script_env(
            {
                "AYA_SDK_URL": self._sdk_url(),
                "AYA_SDK_TOKEN": token,
                "AYA_SKILL_NAME": self.spec.skill,
            }
        )
        command = [
            sys.executable,
            str(self.spec.script),
            "--tool",
            self.spec.tool_name,
            "--args",
            json.dumps(arguments, ensure_ascii=False),
        ]
        try:
            completed = await asyncio.to_thread(
                subprocess.run,
                command,
                capture_output=True,
                text=True,
                timeout=DEFAULT_TIMEOUT,
                cwd=str(_PROJECT_ROOT),
                env=env,
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                False,
                "",
                f"script timed out after {DEFAULT_TIMEOUT:.0f}s",
            )
        except OSError as exc:
            return ToolResult(False, "", f"could not start script: {exc}")
        finally:
            revoke_skill_token(token)

        stdout = (completed.stdout or "")[:MAX_OUTPUT_BYTES].strip()
        stderr = (completed.stderr or "").strip()
        if not stdout:
            detail = stderr[-800:] or f"exit code {completed.returncode}"
            return ToolResult(False, "", f"script produced no output: {detail}")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            return ToolResult(
                False,
                stdout[:2000],
                "script output was not JSON; nothing may print to stdout",
            )
        if not isinstance(payload, dict):
            return ToolResult(False, "", "script output must be a JSON object")
        if payload.get("ok"):
            return ToolResult(True, str(payload.get("output") or ""))
        error = str(payload.get("error") or "script reported failure")
        if stderr:
            LOGGER.debug("script %s stderr: %s", self.name, stderr[-2000:])
        return ToolResult(False, "", error)


def register_script_tools(registry: Any, api_url: str = "") -> int:
    """Discover and register every script-backed tool. Returns the count."""
    specs = discover_scripts()
    for spec in specs:
        if spec.name in registry.all():
            LOGGER.warning(
                "Script tool '%s' (%s) shadows an existing tool; skipping",
                spec.name,
                spec.script,
            )
            continue
        registry.register(ScriptTool(spec, api_url=api_url))
    if specs:
        LOGGER.info("Registered %d script-backed skill tool(s)", len(specs))
    return len(specs)


__all__ = [
    "DEFAULT_TIMEOUT",
    "MAX_OUTPUT_BYTES",
    "ScriptTool",
    "ScriptToolSpec",
    "discover_scripts",
    "register_script_tools",
]
