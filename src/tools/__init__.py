"""
Aya Tools package
Builds the active tool registry from configuration + runtime dependencies.
"""

import logging
from typing import Optional

from src.tools.registry import ToolRegistry
from config import get_config

logger = logging.getLogger("aya.tools")

def build_registry(diary=None, prompts=None, runtime=None) -> ToolRegistry:
    """Register every enabled tool based on config + provided dependencies."""
    registry = ToolRegistry()
    cfg = get_config()

    from src.tools.ask_tool import register as reg_ask
    from src.tools.react_tool import register as reg_react
    from src.tools.web_search_tool import register as reg_web
    from src.tools.take_photo_tool import register as reg_photo
    from src.tools.record_voice_tool import register as reg_voice
    from src.tools.sticker_tool import register as reg_sticker
    from src.tools.message_ops_tool import register as reg_ops

    reg_ask(registry, diary=diary, prompts=prompts)
    reg_react(registry)
    reg_web(registry)
    reg_photo(registry)
    reg_voice(registry)
    reg_sticker(registry)
    reg_ops(registry, runtime=runtime)

    logger.info(f"Built tool registry with {len(registry.names)} tools: {registry.names}")
    return registry
