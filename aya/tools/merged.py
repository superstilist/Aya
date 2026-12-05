"""Merged domain tools built on ``aya_sdk.Tool``.

Instead of exposing ~60 fragmented single-action tools to the LLM, related
capabilities are grouped into clean multi-action tools:

    diary     (read | write | edit | delete | search | research)
    memory    (read | write | consolidate | clear)
    files     (read | edit | create | delete | peek)
    env       (list | read | write | delete | exec | python | git_status | git_diff)
    web       (search | fetch | research | http | weather | geo)
    telegram  (contacts | history | send | control)
    media     (process | import | download | save | search | send | ocr)
    time      (now | since)
    proactive (stop | wait | timer)

Every legacy tool name (e.g. ``diary_read``, ``file_read``, ``time_fetch``)
is registered as a transparent alias in ``ToolRegistry`` so existing callers,
scripts and tests keep working without duplication.
"""

from __future__ import annotations

from typing import Any

from aya_sdk.tools import Tool, ToolRegistry, ToolResult


class ActionRouterTool(Tool):
    """Generic multi-action tool that dispatches ``action`` to sub-tools."""

    def __init__(
        self,
        name: str,
        description: str,
        actions: dict[str, Tool],
        default_action: str = "",
    ) -> None:
        self.name = name
        self.description = description
        self._actions = dict(actions)
        self._default_action = default_action

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        args = dict(arguments or {})
        action = str(args.pop("action", self._default_action)).strip().lower()
        target = self._actions.get(action)
        if target is None:
            valid = ", ".join(sorted(self._actions))
            return ToolResult(
                False,
                "",
                f"{self.name}: unsupported action '{action}'; use one of: {valid}",
            )
        return await target.run(args)


def register_merged_tools(
    registry: ToolRegistry,
    *,
    groups: list[tuple[str, str, dict[str, tuple[Tool, str]], str]],
) -> None:
    """Register merged ``ActionRouterTool`` instances and their legacy aliases.

    Each item in ``groups`` is:
        ``(merged_name, description, {action_name: (tool_instance, legacy_name)}, default_action)``
    """
    for merged_name, description, mapping, default_action in groups:
        actions = {act: pair[0] for act, pair in mapping.items()}
        router = ActionRouterTool(
            name=merged_name,
            description=description,
            actions=actions,
            default_action=default_action,
        )
        registry.register(router)
        for act, (_, legacy_name) in mapping.items():
            if legacy_name and legacy_name != merged_name:
                registry.register_alias(
                    legacy_name,
                    merged_name,
                    defaults={"action": act},
                )


__all__ = ["ActionRouterTool", "register_merged_tools"]
