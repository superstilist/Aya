"""Tests for the unified aya_sdk core, merged tools, and unified browser."""

from __future__ import annotations

import asyncio
from typing import Any

import aya_sdk
from aya.tools.browser import UnifiedBrowser
from aya.tools.runtime import build_registry
from aya_sdk import Tool, ToolRegistry, ToolResult, aya, set_local_registry


class _EchoTool(Tool):
    def __init__(self, name: str, tag: str, *, ok: bool = True, err: str | None = None) -> None:
        self.name = name
        self._tag = tag
        self._ok = ok
        self._err = err

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if not self._ok:
            return ToolResult(False, "", self._err or "failed")
        return ToolResult(True, f"{self._tag}:{arguments}")


def test_registry_aliases_stay_out_of_all_but_execute() -> None:
    reg = ToolRegistry()
    reg.register(_EchoTool("diary", "D"))
    reg.register_alias("diary_read", "diary", defaults={"action": "read"})

    assert list(reg.all()) == ["diary"]
    assert reg.get("diary_read") is not None

    res = asyncio.run(reg.execute("diary_read", {"query": "coffee"}))
    assert res.success
    assert "'action': 'read'" in res.output
    assert "'query': 'coffee'" in res.output


def test_aya_call_and_acall_work_in_process() -> None:
    reg = ToolRegistry()
    reg.register_function("add", lambda a: int(a["x"]) + int(a["y"]))
    previous = aya_sdk.get_local_registry()
    set_local_registry(reg)
    try:
        assert aya.call("add", x=2, y=3) == "5"
        assert asyncio.run(aya.acall("add", x=10, y=5)) == "15"
        assert aya.tools.list() == ["add"]
    finally:
        set_local_registry(previous)


def test_unified_browser_modes_and_fallback() -> None:
    host_ok = _EchoTool("host_browser", "HOST")
    host_down = _EchoTool("host_browser", "HOST", ok=False, err="no host browser bridge at http://x")
    sandbox = _EchoTool("browser_use", "SANDBOX")

    # auto -> uses host when available
    b1 = UnifiedBrowser(host_tool=host_ok, sandbox_tool=sandbox)
    r1 = asyncio.run(b1.run({"action": "open", "url": "https://example.com"}))
    assert r1.success and r1.output.startswith("HOST:")

    # auto -> falls back to sandbox when bridge is offline
    b2 = UnifiedBrowser(host_tool=host_down, sandbox_tool=sandbox)
    r2 = asyncio.run(b2.run({"action": "open", "url": "https://example.com"}))
    assert r2.success and r2.output.startswith("SANDBOX:")

    # mode=host -> never falls back silently
    r3 = asyncio.run(b2.run({"action": "open", "url": "https://example.com", "mode": "host"}))
    assert not r3.success

    # mode=sandbox -> always uses sandbox
    r4 = asyncio.run(b1.run({"action": "open", "url": "https://example.com", "mode": "sandbox"}))
    assert r4.success and r4.output.startswith("SANDBOX:")


def test_execute_tool_accepts_code_or_command() -> None:
    from aya.tools.execute import ExecuteTool

    py = _EchoTool("python_exec", "PY")
    sh = _EchoTool("env_exec", "SH")
    tool = ExecuteTool(python_runner=py, shell_runner=sh)

    r1 = asyncio.run(tool.run({"code": "print(1)"}))
    assert r1.success and r1.output.startswith("PY:") and "'code': 'print(1)'" in r1.output

    r2 = asyncio.run(tool.run({"command": "pip install --user requests"}))
    assert r2.success and r2.output.startswith("SH:") and "pip install --user requests" in r2.output


def test_parse_longcat_tool_call_format() -> None:
    from aya.tools.runtime import parse_tool_calls

    raw = (
        "<longcat_tool_call>diary_create_write\n"
        "<longcat_arg_key>text</longcat_arg_key>\n"
        "<longcat_arg_value>Do not write to @GarinSasha and ira.</longcat_arg_value>\n"
        "</longcat_tool_call>"
    )
    calls = parse_tool_calls(raw)
    assert calls == [
        {
            "name": "diary_create_write",
            "arguments": {"text": "Do not write to @GarinSasha and ira."},
        }
    ]


def test_default_registry_is_compact_and_preserves_aliases() -> None:
    reg = build_registry()
    primary = set(reg.all())
    assert {
        "browser",
        "execute",
        "diary",
        "memory",
        "files",
        "env",
        "web",
        "telegram",
        "media",
        "time",
        "proactive",
        "calculate",
        "skill",
    } <= primary
    # Primary count dropped dramatically from ~67
    assert len(primary) < 35
    # Legacy names still resolve
    for legacy in (
        "host_browser",
        "browser_use",
        "diary_read",
        "working_memory_read",
        "file_read",
        "data_peek",
        "time_now",
        "time_fetch",
        "web_search",
        "python_exec",
    ):
        assert reg.get(legacy) is not None, f"missing alias {legacy}"
