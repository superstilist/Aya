"""
Aya Typing Delay Simulation
Simulates realistic typing delays based on message length.
"""

import asyncio
import random
from config import get_config


async def simulate_typing_delay(message_length: int):
    """Wait a realistic amount of time before 'sending' a message."""
    config = get_config()

    if not config.typing_delay.enabled:
        return

    # Estimate word count from characters (avg 5 chars per word)
    words = message_length / 5

    # Calculate typing time based on words per minute
    minutes = words / config.typing_delay.words_per_minute
    seconds = minutes * 60

    # Add base delay (thinking time)
    seconds += config.typing_delay.base_delay_ms / 1000

    # Add some randomness (±30%)
    seconds *= random.uniform(0.7, 1.3)

    # Cap between 0.5s and 10s
    seconds = max(0.5, min(seconds, 10.0))

    await asyncio.sleep(seconds)
