"""
Aya Message Splitter
Splits long responses into multiple short messages like Kuni does.
"""

from typing import List
from config import get_config


def split_message(text: str) -> List[str]:
    """Split a response into multiple short messages."""
    config = get_config()

    if not config.message_splitting.enabled:
        return [text]

    max_chars = config.message_splitting.max_chars_per_message
    max_messages = config.message_splitting.max_messages

    if len(text) <= max_chars:
        return [text]

    messages = []
    sentences = []
    current = ""

    for char in text:
        current += char
        if char in ".!?\n" and len(current) >= 20:
            sentences.append(current.strip())
            current = ""

    if current.strip():
        sentences.append(current.strip())

    buffer = ""
    for sentence in sentences:
        if len(buffer) + len(sentence) + 1 <= max_chars:
            buffer = f"{buffer} {sentence}".strip() if buffer else sentence
        else:
            if buffer:
                messages.append(buffer)
            buffer = sentence

    if buffer:
        messages.append(buffer)

    return messages[:max_messages]
