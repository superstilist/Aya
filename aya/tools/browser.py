"""Unified `browser` tool — one interface over Camoufox (host) and sandbox Chromium.

Replaces the duplicated `host_browser` + `browser_use` pair with a single tool:

    browser(action="open", url="https://...", mode="auto"|"host"|"sandbox")

* ``mode="auto"`` (default): uses Aya's own Camoufox browser on the host PC
  (visible window, separate profile, real logins). If the host bridge is not
  running, falls back cleanly to the sandbox headless Chromium.
* ``mode="host"``: strictly Camoufox on the host (never falls back silently).
* ``mode="sandbox"``: strictly headless Chromium inside ``aya-sandbox``.

Legacy tool names ``host_browser`` and ``browser_use`` are registered as
transparent aliases via ``aya_sdk.ToolRegistry.register_alias``.
"""

from __future__ import annotations

from typing import Any

from aya_sdk.tools import Tool, ToolRegistry, ToolResult


class UnifiedBrowser(Tool):
    name = "browser"
    description = (
        "Drive Aya's browser. By default (`mode='auto'`) uses your own Camoufox "
        "window on the host PC (separate profile, persistent logins, no bot wall) "
        "and falls back to sandbox Chromium if the host bridge is offline. "
        "Pass `mode='host'` to require Camoufox or `mode='sandbox'` for headless "
        "sandbox. Actions: status, open (url), extract (text + links), links, "
        "html, click/type (selector), press (key), scroll (dy), wait (ms), "
        "back/forward/reload, screenshot (full_page), close."
    )

    def __init__(self, host_tool: Tool, sandbox_tool: Tool) -> None:
        self._host = host_tool
        self._sandbox = sandbox_tool

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        args = dict(arguments or {})
        mode = str(args.pop("mode", "auto")).strip().lower() or "auto"
        action = str(args.get("action", "status")).strip().lower()

        if mode == "host":
            return await self._host.run(args)
        if mode == "sandbox":
            return await self._sandbox.run(args)
        if mode != "auto":
            return ToolResult(False, "", f"unsupported mode: {mode}; use auto, host, or sandbox")

        # Host-only actions go straight to Camoufox bridge.
        if action in {"status", "close"}:
            return await self._host.run(args)

        # Sandbox-only actions (hover, select, wait_for, evaluate) go to sandbox.
        if action in {"hover", "select", "wait_for", "evaluate"}:
            return await self._sandbox.run(args)

        # Try Camoufox on host first; fall back to sandbox only when bridge is down.
        host_result = await self._host.run(args)
        if host_result.success:
            return host_result
        err = (host_result.error or "").lower()
        if "no host browser bridge" in err or "timed out" in err:
            return await self._sandbox.run(args)
        return host_result


def register_browser_tool(
    registry: ToolRegistry,
    *,
    host_tool: Tool,
    sandbox_tool: Tool,
) -> None:
    """Register unified `browser` plus legacy aliases `host_browser` & `browser_use`."""
    registry.register(UnifiedBrowser(host_tool=host_tool, sandbox_tool=sandbox_tool))
    registry.register_alias("host_browser", "browser", defaults={"mode": "host"})
    registry.register_alias("browser_use", "browser", defaults={"mode": "sandbox"})


__all__ = ["UnifiedBrowser", "register_browser_tool"]
