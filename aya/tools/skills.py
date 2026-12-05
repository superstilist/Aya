"""The ``skill`` tool: list skill groups, or load one group in full.

Both Aya and the harness expose a tool with this exact shape, so a model that
learned the pattern on one side recognises it on the other. Listing costs one
prompt line per skill; loading returns the body plus the markdown schemas of
every tool the skill provides.
"""

from __future__ import annotations

import logging
from typing import Any

from aya.skills.registry import Skill, SkillRegistry, get_default_skill_registry
from aya.tools.runtime import Tool, ToolResult

LOGGER = logging.getLogger("aya.tools.skills")


def _tool_docs_for(names: list[str]) -> str:
    """Markdown schema block for exactly these tool names."""
    if not names:
        return ""
    from aya.tools.runtime import filter_tool_documentation, load_tool_documentation

    return filter_tool_documentation(load_tool_documentation(), set(names)).strip()


class SkillTool(Tool):
    name = "skill"
    description = (
        "List Aya skill groups, or load one by name to get its instructions and "
        "the full schemas of the tools it provides. Call with no name to list."
    )

    def __init__(self, registry: SkillRegistry | None = None) -> None:
        self._registry = registry

    @property
    def registry(self) -> SkillRegistry:
        if self._registry is None:
            self._registry = get_default_skill_registry()
        return self._registry

    def _list(self) -> str:
        skills = self.registry.all()
        if not skills:
            return "No skills are installed."
        lines = [f"Skills ({len(skills)}):"]
        for skill in skills:
            entry = f"- {skill.name}: {skill.description}"
            if skill.provides:
                entry += f" [tools: {', '.join(skill.provides)}]"
            lines.append(entry)
        return "\n".join(lines)

    def _load(self, skill: Skill) -> str:
        parts = [f"# Skill: {skill.name}", skill.body.strip()]
        if skill.capabilities:
            parts.append(
                "Capabilities granted to this skill's scripts: "
                + ", ".join(skill.capabilities)
            )
        docs = _tool_docs_for(skill.provides)
        if docs:
            parts.append(docs)
        return "\n\n".join(part for part in parts if part)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        name = str(arguments.get("name") or "").strip()
        if not name:
            return ToolResult(True, self._list())
        skill = self.registry.get(name)
        if skill is None:
            available = ", ".join(self.registry.names()) or "none"
            return ToolResult(
                False,
                f"Available skills: {available}",
                f"unknown skill '{name}'",
            )
        try:
            return ToolResult(True, self._load(skill))
        except Exception as exc:  # noqa: BLE001 - a broken skill must not kill the turn
            LOGGER.exception("Failed to load skill %s", name)
            return ToolResult(False, "", f"could not load skill: {exc}")


__all__ = ["SkillTool"]
