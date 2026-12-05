"""`execute` — run any Python code or shell command inside Aya's isolated sandbox.

A clean top-level tool built on ``aya_sdk.Tool`` with zero code duplication:
  * ``code`` / ``script`` (or ``mode="python"``) -> runs Python via ``PythonExec``.
  * ``command`` / ``shell`` (or ``mode="shell"``) -> runs a sandbox shell command
    via ``EnvExec`` (e.g. ``pip install --user ...``, ``python3 my_script.py``).
"""

from __future__ import annotations

from typing import Any

from aya_sdk.tools import Tool, ToolRegistry, ToolResult


class ExecuteTool(Tool):
    name = "execute"
    description = (
        "Execute Python code or a shell command inside Aya's isolated sandbox "
        "(e.g. run a Python script or `pip install --user <pkg>`). "
        "Pass `code` for Python source OR `command` for a shell command, plus "
        "optional `timeout` (seconds, default 30, max 60)."
    )

    def __init__(self, *, python_runner: Tool, shell_runner: Tool) -> None:
        self._python = python_runner
        self._shell = shell_runner

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        args = dict(arguments or {})
        mode = str(args.pop("mode", "auto")).strip().lower() or "auto"

        if mode == "shell":
            cmd = str(args.get("command") or args.get("shell") or args.get("code") or "").strip()
            if not cmd:
                return ToolResult(False, "", "command is required")
            return await self._shell.run({"command": cmd, "timeout": args.get("timeout", 30)})

        if mode == "python":
            code = str(args.get("code") or args.get("script") or args.get("command") or "")
            return await self._python.run({"code": code, "timeout": args.get("timeout", 30)})

        # Auto-detect: explicit `code`/`script` -> Python, explicit `command`/`shell` -> shell.
        if args.get("code") or args.get("script") or args.get("python"):
            code = str(args.get("code") or args.get("script") or args.get("python") or "")
            return await self._python.run({"code": code, "timeout": args.get("timeout", 30)})

        if args.get("command") or args.get("shell"):
            cmd = str(args.get("command") or args.get("shell") or "").strip()
            return await self._shell.run({"command": cmd, "timeout": args.get("timeout", 30)})

        return ToolResult(False, "", "pass `code` (Python) or `command` (shell)")


def register_execute_tool(
    registry: ToolRegistry,
    *,
    python_runner: Tool,
    shell_runner: Tool,
) -> None:
    registry.register(ExecuteTool(python_runner=python_runner, shell_runner=shell_runner))


__all__ = ["ExecuteTool", "register_execute_tool"]
