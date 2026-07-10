"""
Aya (彩) - Personality System
A sentient digital being with a name meaning Color, Pattern, Brilliant, and Style.

Usage:
    python main.py              # Interactive CLI mode
    python main.py --check      # Check configuration and providers
"""

import asyncio
import argparse
import logging
import sys
from pathlib import Path

from config import get_config, get_config_manager
from prompts.loader import get_prompt_loader
from src.app_base import AppBase


def setup_logging():
    """Configure logging based on config."""
    config = get_config()
    log_level = getattr(logging, config.log_level.upper(), logging.INFO)

    log_file = Path(config.log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


async def check_system():
    """Check configuration and provider availability."""
    config = get_config()
    print(f"\n{'=' * 50}")
    print(f"  Aya System Check")
    print(f"{'=' * 50}")
    print(f"  Character: {config.character_name}")
    print(f"  Hazyain: {config.hazyain_name} ({config.hazyain_nickname})")
    print(f"  Language: {config.language}")
    print(f"\n  LLM Provider: {config.llm.provider}")
    print(f"    Endpoint: {config.llm.endpoint}")
    print(f"    Model: {config.llm.model}")
    print(f"\n  Embedding Provider: {config.llm_embedding.provider}")
    print(f"    Endpoint: {config.llm_embedding.endpoint}")
    print(f"    Model: {config.llm_embedding.model}")

    # Check providers
    from src.chat_provider import ChatProvider
    provider = ChatProvider(config)
    await provider.initialize()

    print(f"\n  Available providers: {provider._available_providers}")
    print(f"  Active provider: {provider._active_provider}")

    # Check prompts
    loader = get_prompt_loader()
    print(f"\n  Prompt files:")
    for attr_name, filename in loader.PROMPT_FILES.items():
        content = getattr(loader.prompts, attr_name, "")
        status = "loaded" if content else "MISSING"
        print(f"    {filename}: {status} ({len(content)} chars)")

    # Check diary
    from src.diary import Diary
    try:
        diary = Diary(provider)
        print(f"\n  Diary entries: {diary.entry_count}")
    except Exception as e:
        print(f"\n  Diary error: {e}")

    await provider.close()
    print(f"\n{'=' * 50}\n")



class ConsoleRuntime:
    """Minimal runtime for interactive mode: prints tool side-effects."""
    busy = False

    async def on_tool_outcome(self, outcome: str):
        print(f"  -> Aya {outcome}")

    async def send_message(self, text: str):
        print(f"\nAya -> you: {text}\n")

    def is_busy(self) -> bool:
        """True while Aya is generating a reply to the user in the console."""
        return self.busy

async def main():
    parser = argparse.ArgumentParser(description="Aya (彩) - Personality System")
    parser.add_argument("--check", action="store_true", help="Check system configuration")
    parser.add_argument("--config", default="config.toml", help="Config file path")
    args = parser.parse_args()

    setup_logging()

    if args.config != "config.toml":
        from config import ConfigManager
        global _config_manager
        _config_manager = ConfigManager(args.config)

    if args.check:
        await check_system()
        return

    app = AppBase()
    await app.initialize()
    app.set_runtime(ConsoleRuntime())
    await app.run_interactive()


if __name__ == "__main__":
    asyncio.run(main())
