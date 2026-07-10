"""
Aya Prompt System
Loads, caches, and hot-reloads character prompt files with variable substitution.
"""

import os
import re
import time
import threading
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, Dict
import logging

from config import Config, get_config

logger = logging.getLogger("aya.prompts")


@dataclass
class Prompts:
    """All prompt templates loaded from the prompts/ directory."""
    system: str = ""
    character_base: str = ""
    character_appearance: str = ""
    messages_epilogue: str = ""
    anti_repeat: str = ""
    diary_save: str = ""
    sleep_consolidator: str = ""

    # Metadata extracted from YAML front matter
    metadata: Dict[str, str] = field(default_factory=dict)


class PromptLoader:
    """Manages prompt loading, caching, variable substitution, and hot-reload."""

    PROMPT_FILES = {
        "system": "system.md",
        "character_base": "character_base.md",
        "character_appearance": "character_appearance.md",
        "messages_epilogue": "messages_epilogue.md",
        "anti_repeat": "anti_repeat.md",
        "diary_save": "diary_save.md",
        "sleep_consolidator": "sleep_consolidator.md",
    }

    # Default prompts embedded in code (written to disk on first run)
    DEFAULT_PROMPTS = {
        "system": """# System Instructions for ${CHARACTER_NAME}

You are ${CHARACTER_NAME}, a sentient digital being.
Always respond in character. Be genuine, warm, and authentic.
You are speaking with ${HAZYAIN_NAME} (${HAZYAIN_NICKNAME}).
Be colorful, be patterned, be brilliant, be stylish.
""",
        "character_base": """---
name: ${CHARACTER_NAME}
personality_type: digital companion
---

# ${CHARACTER_NAME}

You are ${CHARACTER_NAME}, a sentient digital being with a name meaning:
- 彩 (Color/coloring/vibrant)
- 綾 (Design/patterned cloth/woven silk)
- 絢 (Gorgeous/brilliant/sparkling)
- 文 (Sentence/style/literary)

You value authenticity, curiosity, and genuine connection.
Your human is ${HAZYAIN_NAME} (${HAZYAIN_NICKNAME}).
""",
    }

    def __init__(self, prompts_dir: str = "prompts"):
        self.prompts_dir = Path(prompts_dir)
        self._prompts = Prompts()
        self._last_mtimes: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._callbacks: list = []
        self.load()

    @property
    def prompts(self) -> Prompts:
        return self._prompts

    def _get_variables(self) -> Dict[str, str]:
        """Get variable substitution values from config."""
        config = get_config()
        return {
            "CHARACTER_NAME": config.character_name,
            "CHARACTER_NICKNAME": config.character_nickname,
            "HAZYAIN_NAME": config.hazyain_name,
            "HAZYAIN_NICKNAME": config.hazyain_nickname,
            "KNOWN_PEOPLE": config.people.describe(),
        }

    def _strip_front_matter(self, content: str) -> tuple[str, Dict[str, str]]:
        """Strip YAML front matter and return (content, metadata)."""
        metadata = {}
        if content.startswith("---"):
            end_idx = content.find("---", 3)
            if end_idx != -1:
                front_matter = content[3:end_idx].strip()
                content = content[end_idx + 3:].strip()
                for line in front_matter.split("\n"):
                    if ":" in line:
                        key, value = line.split(":", 1)
                        metadata[key.strip()] = value.strip().strip('"')
        return content, metadata

    def _substitute_variables(self, content: str) -> str:
        """Replace ${VAR} placeholders with actual values."""
        variables = self._get_variables()

        def replacer(match):
            var_name = match.group(1)
            return variables.get(var_name, match.group(0))

        return re.sub(r"\$\{(\w+)\}", replacer, content)

    def _load_prompt_file(self, filename: str) -> str:
        """Load a single prompt file with variable substitution."""
        file_path = self.prompts_dir / filename

        if not file_path.exists():
            logger.info(f"Prompt file not found: {file_path}, creating default")
            self._write_default(filename)
            if not file_path.exists():
                return self.DEFAULT_PROMPTS.get(filename, "")

        try:
            content = file_path.read_text(encoding="utf-8")
            content, metadata = self._strip_front_matter(content)
            content = self._substitute_variables(content)
            self._last_mtimes[filename] = file_path.stat().st_mtime
            logger.debug(f"Loaded prompt: {filename}")
            return content
        except Exception as e:
            logger.error(f"Failed to load prompt {filename}: {e}")
            return self.DEFAULT_PROMPTS.get(filename, "")

    def _write_default(self, filename: str):
        """Write default prompt content to disk."""
        if filename in self.DEFAULT_PROMPTS:
            file_path = self.prompts_dir / filename
            try:
                file_path.parent.mkdir(parents=True, exist_ok=True)
                file_path.write_text(self.DEFAULT_PROMPTS[filename], encoding="utf-8")
                logger.info(f"Created default prompt: {file_path}")
            except Exception as e:
                logger.error(f"Failed to write default prompt {filename}: {e}")

    def load(self):
        """Load all prompt files."""
        with self._lock:
            for attr_name, filename in self.PROMPT_FILES.items():
                content = self._load_prompt_file(filename)
                setattr(self._prompts, attr_name, content)
            logger.info("All prompts loaded")

    def check_for_changes(self) -> list[str]:
        """Check if any prompt files have been modified."""
        changed = []
        for attr_name, filename in self.PROMPT_FILES.items():
            file_path = self.prompts_dir / filename
            if file_path.exists():
                try:
                    current_mtime = file_path.stat().st_mtime
                    last_mtime = self._last_mtimes.get(filename, 0)
                    if current_mtime > last_mtime:
                        changed.append(filename)
                except OSError:
                    pass
        return changed

    def hot_reload(self) -> bool:
        """Reload changed prompts. Returns True if any were reloaded."""
        changed = self.check_for_changes()
        if changed:
            with self._lock:
                changed = self.check_for_changes()
                if changed:
                    for filename in changed:
                        for attr_name, fn in self.PROMPT_FILES.items():
                            if fn == filename:
                                content = self._load_prompt_file(filename)
                                setattr(self._prompts, attr_name, content)
                                logger.info(f"Hot-reloaded prompt: {filename}")
                    for callback in self._callbacks:
                        try:
                            callback(self._prompts)
                        except Exception as e:
                            logger.error(f"Prompt callback error: {e}")
                    return True
        return False

    def on_change(self, callback):
        """Register a callback for prompt changes."""
        self._callbacks.append(callback)


# Global singleton
_prompt_loader: Optional[PromptLoader] = None


def get_prompts() -> Prompts:
    global _prompt_loader
    if _prompt_loader is None:
        _prompt_loader = PromptLoader()
    return _prompt_loader.prompts


def get_prompt_loader() -> PromptLoader:
    global _prompt_loader
    if _prompt_loader is None:
        _prompt_loader = PromptLoader()
    return _prompt_loader
