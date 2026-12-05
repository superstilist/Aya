"""Discovery and parsing for Aya skills.

Deliberately close to the coding agent's loader (``harness/src/skills.rs``) so
the same ``SKILL.md`` file works on both sides, with one difference: a skill
never names tools it forbids. ``provides`` lists what it adds; there is no
deny-list because Aya exposes every tool it has.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

LOGGER = logging.getLogger("aya.skills")

MAX_SKILLS = 128
MAX_BODY_BYTES = 256 * 1024
MAX_INDEX_CHARS = 6000
MAX_DESCRIPTION_CHARS = 200

_SKILLS_DIR = Path(__file__).parent
_PROJECT_ROOT = _SKILLS_DIR.parent.parent.parent

_LIST_KEY = re.compile(
    r"^(name|description|provides|capabilities|version|source)\s*:\s*(.*)$"
)


@dataclass(slots=True)
class Skill:
    """One skill loaded from ``SKILL.md``."""

    name: str
    description: str
    body: str
    provides: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    path: Path | None = None

    @property
    def tools(self) -> list[str]:
        """Tools this skill contributes, script-backed or alias."""
        return list(self.provides)

    def summary_line(self) -> str:
        """Index entry: heading, then tool names wrapped to a readable width."""
        text = f"## {self.name} — {self.description}".rstrip(" —")
        if not self.provides:
            return text
        width = 78
        lines: list[str] = []
        current = ""
        for tool in self.provides:
            piece = tool if not current else f" · {tool}"
            if len(current) + len(piece) > width:
                lines.append(current)
                current = tool
            else:
                current += piece
        if current:
            lines.append(current)
        return text + "\n" + "\n".join(lines)


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _parse_list(lines: list[str], start: int) -> tuple[list[str], int]:
    """Parse a YAML block list (``- item``) starting at `start`."""
    items: list[str] = []
    index = start
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("#"):
            index += 1
            continue
        if stripped.startswith("- "):
            items.append(_strip_quotes(stripped[2:]))
            index += 1
            continue
        if line.startswith((" ", "\t")):
            index += 1
            continue
        break
    return items, index


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """Split ``SKILL.md`` into frontmatter fields and body.

    Tolerant by design: a file without frontmatter is all body, and the skill
    name falls back to the directory name at load time.
    """
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    try:
        end = next(
            index for index, line in enumerate(lines[1:], start=1) if line.strip() == "---"
        )
    except StopIteration:
        return {}, text

    fields: dict[str, object] = {}
    index = 1
    while index < end:
        raw = lines[index]
        match = _LIST_KEY.match(raw.strip())
        if not match:
            index += 1
            continue
        key, value = match.group(1), match.group(2).strip()
        if value:
            inline = value.strip("[]")
            fields[key] = (
                [_strip_quotes(part) for part in inline.split(",") if part.strip()]
                if value.startswith("[")
                else _strip_quotes(value)
            )
            index += 1
            continue
        items, index = _parse_list(lines, index + 1)
        fields[key] = items
    body = "\n".join(lines[end + 1 :]).strip()
    return fields, body


def _as_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def load_skill(skill_file: Path) -> Skill | None:
    """Load one ``SKILL.md``, or None when unreadable or over the size cap."""
    try:
        if skill_file.stat().st_size > MAX_BODY_BYTES:
            LOGGER.warning("Skill too large, skipped: %s", skill_file)
            return None
        text = skill_file.read_text(encoding="utf-8")
    except OSError as exc:
        LOGGER.warning("Skill unreadable %s: %s", skill_file, exc)
        return None

    fields, body = parse_frontmatter(text)
    name = str(fields.get("name") or skill_file.parent.name).strip().lower()
    if not name:
        return None
    description = str(fields.get("description") or "").strip()
    if not description:
        description = next(
            (line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")),
            "",
        )
    return Skill(
        name=name,
        description=description[:MAX_DESCRIPTION_CHARS],
        body=body,
        provides=_as_list(fields.get("provides")),
        capabilities=_as_list(fields.get("capabilities")),
        path=skill_file,
    )


@dataclass
class SkillRegistry:
    """Ordered collection of discovered skills, keyed by name."""

    skills: dict[str, Skill] = field(default_factory=dict)
    roots: list[Path] = field(default_factory=list)

    @classmethod
    def discover(cls, roots: Iterable[Path]) -> "SkillRegistry":
        registry = cls(roots=[Path(root) for root in roots])
        for root in registry.roots:
            if not root.is_dir():
                continue
            # A root may be a skill directory itself, or a folder of skills.
            candidates = [root / "SKILL.md", *sorted(root.glob("*/SKILL.md"))]
            for skill_file in candidates:
                if not skill_file.is_file():
                    continue
                if len(registry.skills) >= MAX_SKILLS:
                    LOGGER.warning("Skill cap reached (%d); ignoring the rest", MAX_SKILLS)
                    break
                skill = load_skill(skill_file)
                if skill is None:
                    continue
                if skill.name in registry.skills:
                    LOGGER.warning(
                        "Duplicate skill '%s' at %s; keeping the first",
                        skill.name,
                        skill_file,
                    )
                    continue
                registry.skills[skill.name] = skill
        return registry

    def __len__(self) -> int:
        return len(self.skills)

    def __contains__(self, name: object) -> bool:
        return str(name).strip().lower() in self.skills

    def get(self, name: str) -> Skill | None:
        return self.skills.get(str(name).strip().lower())

    def names(self) -> list[str]:
        return list(self.skills)

    def all(self) -> list[Skill]:
        return list(self.skills.values())

    def provided_tools(self) -> list[str]:
        """Every tool name contributed by any skill, de-duplicated, in order."""
        seen: dict[str, None] = {}
        for skill in self.skills.values():
            for tool in skill.provides:
                seen.setdefault(tool, None)
        return list(seen)


def build_skill_index(registry: SkillRegistry, limit: int = MAX_INDEX_CHARS) -> str:
    """Render the compact prompt index: one block per skill."""
    if not registry.skills:
        return ""
    blocks: list[str] = []
    total = 0
    for skill in registry.skills.values():
        block = skill.summary_line()
        if total + len(block) > limit:
            LOGGER.warning("Skill index truncated at %d chars", limit)
            break
        blocks.append(block)
        total += len(block)
    if not blocks:
        return ""
    return (
        "\n\n".join(blocks)
        + "\n\nCall skill(name) for full instructions and tool schemas "
        "before using a group.\n"
        'Call syntax: <tool_name arg="val"/> or\n'
        '<tool name="tool_name"><args>{"arg":"val"}</args></tool>.'
    )


_DEFAULT_REGISTRY: SkillRegistry | None = None


def get_default_skill_registry(refresh: bool = False) -> SkillRegistry:
    """Process-wide registry over ``aya/skills/`` (plus an optional override)."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is not None and not refresh:
        return _DEFAULT_REGISTRY
    roots = [_SKILLS_DIR]
    extra = _PROJECT_ROOT / "data" / "skills"
    if extra.is_dir():
        roots.append(extra)
    _DEFAULT_REGISTRY = SkillRegistry.discover(roots)
    LOGGER.info(
        "Loaded %d skill(s), %d contributed tool(s)",
        len(_DEFAULT_REGISTRY),
        len(_DEFAULT_REGISTRY.provided_tools()),
    )
    return _DEFAULT_REGISTRY


__all__ = [
    "MAX_BODY_BYTES",
    "MAX_INDEX_CHARS",
    "MAX_SKILLS",
    "Skill",
    "SkillRegistry",
    "build_skill_index",
    "get_default_skill_registry",
    "load_skill",
    "parse_frontmatter",
]
