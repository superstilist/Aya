"""
Aya Proactive Manager
Handles timer-based proactive behavior - reflecting on memories, initiating conversations.
"""

import asyncio
import random
import logging
from typing import Optional, Callable, Awaitable

from config import get_config

logger = logging.getLogger("aya.proactive")


class ProactiveManager:
    """Manages proactive behavior - timer-based reflection and conversation initiation."""

    def __init__(self):
        self._timer: Optional[asyncio.Task] = None
        self._proactive_callback: Optional[Callable[[], Awaitable[None]]] = None
        self._running = False

    async def start(self):
        """Start the proactive timer loop."""
        if not self._running:
            self._running = True
            self._timer = asyncio.create_task(self._loop())

    async def stop(self):
        """Stop the proactive timer loop."""
        self._running = False
        if self._timer:
            self._timer.cancel()
            try:
                await self._timer
            except asyncio.CancelledError:
                pass

    async def _loop(self):
        """Main loop - fires every N minutes."""
        while self._running:
            try:
                config = get_config()
                if not config.proactive.enabled:
                    await asyncio.sleep(60)
                    continue

                # Wait for interval
                await asyncio.sleep(config.proactive.interval_minutes * 60)

                if not self._running:
                    break

                # Random skip (50% chance by default)
                if random.random() < config.proactive.skip_chance:
                    logger.debug("Proactive: randomly skipped")
                    continue

                # Fire proactive callback
                if self._proactive_callback:
                    logger.info("Proactive: timer fired, reflecting...")
                    try:
                        await self._proactive_callback()
                    except Exception as e:
                        logger.error(f"Proactive callback error: {e}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Proactive loop error: {e}")
                await asyncio.sleep(60)

    def set_callback(self, callback: Callable[[], Awaitable[None]]):
        """Set the callback to fire when proactive timer triggers."""
        self._proactive_callback = callback
