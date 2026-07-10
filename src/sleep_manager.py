"""
Aya Sleep Manager
Handles random sleep behavior and sleep state.
"""

import asyncio
import random
import logging
from datetime import datetime, timedelta
from typing import Optional, Callable, Awaitable

from config import get_config

logger = logging.getLogger("aya.sleep")


class SleepManager:
    """Manages Aya's sleep/wake state."""

    def __init__(self):
        self._is_sleeping = False
        self._sleep_until: Optional[datetime] = None
        self._wake_callback: Optional[Callable[[], Awaitable[None]]] = None

    @property
    def is_sleeping(self) -> bool:
        if self._is_sleeping and self._sleep_until:
            if datetime.now() >= self._sleep_until:
                self._is_sleeping = False
                self._sleep_until = None
                return False
        return self._is_sleeping

    async def maybe_fall_asleep(self) -> bool:
        """Chance to fall asleep based on config. Returns True if she fell asleep."""
        config = get_config()

        if not config.random_sleep.enabled:
            return False

        if random.random() > config.random_sleep.sleep_chance:
            return False

        sleep_minutes = random.randint(
            config.random_sleep.min_minutes,
            config.random_sleep.max_minutes,
        )

        self._is_sleeping = True
        self._sleep_until = datetime.now() + timedelta(minutes=sleep_minutes)

        logger.info(f"Aya is falling asleep for {sleep_minutes} minutes")
        return True

    async def wake_up(self):
        """Wake Aya up (called by owner)."""
        if self._is_sleeping:
            self._is_sleeping = False
            self._sleep_until = None
            logger.info("Aya has been woken up")
            if self._wake_callback:
                await self._wake_callback()

    def set_wake_callback(self, callback: Callable[[], Awaitable[None]]):
        self._wake_callback = callback

    def get_sleep_status(self) -> str:
        """Get human-readable sleep status."""
        if not self.is_sleeping:
            return "Awake"

        remaining = self._sleep_until - datetime.now()
        minutes = int(remaining.total_seconds() / 60)
        return f"Sleeping ({minutes} minutes remaining)"
