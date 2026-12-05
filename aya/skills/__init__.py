"""Aya skills: instruction files that may also provide tools.

A skill is a directory under ``aya/skills/`` holding a ``SKILL.md`` with
YAML-ish frontmatter::

    ---
    name: morning
    description: Brief the owner with weather, agenda and diary.
    provides:
      - morning_brief
    capabilities: [diary.read, http.network]
    ---
    # Morning brief

    Body text the model reads after calling ``skill("morning")``.

Unlike the coding agent, a skill here never *restricts* tools — it only
describes them and adds new ones. The prompt carries an index (one line per
skill); full bodies and schemas load lazily through the ``skill`` tool.
"""

from aya.skills.registry import (
    MAX_BODY_BYTES,
    MAX_INDEX_CHARS,
    Skill,
    SkillRegistry,
    build_skill_index,
    get_default_skill_registry,
    load_skill,
    parse_frontmatter,
)

__all__ = [
    "MAX_BODY_BYTES",
    "MAX_INDEX_CHARS",
    "Skill",
    "SkillRegistry",
    "build_skill_index",
    "get_default_skill_registry",
    "load_skill",
    "parse_frontmatter",
]
