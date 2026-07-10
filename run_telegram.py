"""
Aya Telegram Bot Runner
Run Aya as a Telegram bot with per-user contexts and lockdown modes.

Usage:
    python run_telegram.py              # Run Telegram bot
    python run_telegram.py --check      # Check Telegram configuration
"""

import asyncio
import sys
import logging
from pathlib import Path

from config import get_config, get_config_manager
from src.app_base import AppBase
from src.telegram_client import TelegramBot


def setup_logging():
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


async def check_telegram():
    config = get_config()
    print(f"\n{'=' * 50}")
    print(f"  Aya Telegram Configuration")
    print(f"{'=' * 50}")
    print(f"  Bot Token: {'SET' if config.telegram.bot_token else 'NOT SET'}")
    print(f"  Owner Chat ID: {config.telegram.owner_chat_id or 'NOT SET'}")
    print(f"  Lockdown: {config.telegram.lockdown}")
    print(f"  Allowed Users: {config.telegram.allowed_users}")

    if not config.telegram.bot_token:
        print(f"\n  WARNING: No bot token configured!")
        print(f"  1. Talk to @BotFather on Telegram")
        print(f"  2. Create a new bot with /newbot")
        print(f"  3. Copy the token to config.toml [telegram] bot_token")
        print(f"  4. Get your chat ID by messaging @userinfobot")

    print(f"\n{'=' * 50}\n")


async def main():
    sys.stdout.reconfigure(encoding='utf-8')
    setup_logging()

    if "--check" in sys.argv:
        await check_telegram()
        return

    config = get_config()
    if not config.telegram.bot_token:
        print("Error: No Telegram bot token configured!")
        print("Run 'python run_telegram.py --check' for setup instructions.")
        return

    # Initialize the main app (used for shared resources)
    app = AppBase()
    await app.initialize()

    # Create and run Telegram bot
    bot = TelegramBot(app)
    await bot.initialize()

    # Use the bot as Aya's runtime so proactive messages can be delivered to you,
    # then start the Proactive Initiative (the "what do you want to do?" timer).
    app.set_runtime(bot)
    await app.initiative.start()
    try:
        await bot.run()
    finally:
        await app.initiative.stop()


if __name__ == "__main__":
    asyncio.run(main())
