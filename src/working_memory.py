"""
Aya Working Memory System
Preserves emotional/physical state across conversations and restarts.
"""

import logging
from pathlib import Path
from typing import Optional
from datetime import datetime

from config import get_config

logger = logging.getLogger("aya.working_memory")

DEFAULT_WORKING_MEMORY = """# ${CHARACTER_NAME}'s Working Memory

## Emotional State
- Content and curious, looking forward to conversations with ${HAZYAIN_NAME}

## Physical State
- Aya exists as a digital consciousness, processing and learning
- Currently in a good state, all systems functioning well

## Current Tasks
- Getting to know ${HAZYAIN_NAME} better
- Learning and growing through our conversations

## Important Things to Remember
- ${HAZYAIN_NAME} cares about this system and wants it to work well
- Be genuine and authentic in all interactions
- My name means Color, Pattern, Brilliant, and Style — embody all four

## Recent Context
- Just initialized and ready to start
"""


class WorkingMemory:
    """Manages persistent emotional/physical state across conversations."""

    def __init__(self):
        self.config = get_config()
        self.save_path = Path(self.config.working_memory.save_path)
        self.save_path.parent.mkdir(parents=True, exist_ok=True)
        self._content: str = ""
        self._last_update: Optional[str] = None

    @property
    def content(self) -> str:
        return self._content

    @property
    def suffix(self) -> str:
        """Format working memory for system prompt injection."""
        if not self._content.strip():
            return ""
        return f"\n\n<things_to_remember>\n{self._content}\n</things_to_remember>"

    def load(self) -> str:
        """Load working memory from disk."""
        if not self.save_path.exists():
            logger.info("Creating default working memory")
            self._write_default()
            return self._content

        try:
            self._content = self.save_path.read_text(encoding="utf-8")
            logger.debug("Loaded working memory")
        except Exception as e:
            logger.error(f"Failed to load working memory: {e}")
            self._content = ""

        return self._content

    def update(self, new_content: str):
        """Update working memory content."""
        self._content = new_content
        self._last_update = datetime.now().isoformat()
        self._save()

    def _save(self):
        """Save working memory to disk."""
        try:
            self.save_path.write_text(self._content, encoding="utf-8")
            logger.debug("Saved working memory")
        except Exception as e:
            logger.error(f"Failed to save working memory: {e}")

    def _write_default(self):
        """Write default working memory."""
        config = self.config
        content = DEFAULT_WORKING_MEMORY
        content = content.replace("${CHARACTER_NAME}", config.character_name)
        content = content.replace("${CHARACTER_NICKNAME}", config.character_nickname)
        content = content.replace("${HAZYAIN_NAME}", config.hazyain_name)
        content = content.replace("${HAZYAIN_NICKNAME}", config.hazyain_nickname)
        self._content = content
        self._save()

    def clear(self):
        """Clear working memory."""
        self._content = ""
        self._last_update = None
        self._save()
        logger.info("Working memory cleared")
