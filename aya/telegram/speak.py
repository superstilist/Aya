"""Speak as the Telegram *user* account (persistent TDLib session).

This is the single entry point Aya uses to talk through the normal
Telegram user account — NOT a bot, NOT the Bot API.

Credentials (API_ID / API_HASH / PHONE) come from `.env`; the session
lives in ``./sessions/telegram_user`` and is reused on every launch::

    FIRST RUN:  TDLib -> phone (from .env) -> code -> 2FA? -> Ready -> saved
    NEXT RUNS:  TDLib -> existing database -> Ready (no prompts)

Usage:
    from aya.telegram.speak import speak_as_user
    speak_as_user("123456", "hello from Aya")

    python -m aya.telegram --send 123456 --text "hello from Aya"
"""

from __future__ import annotations

from aya.telegram.config import (
    DEFAULT_DB_DIR,
    telegram_api_credentials,
)
from aya.telegram.login import code_provider, password_provider, phone_provider
from aya.telegram.user_client import TdUser, TelegramUserClient


def speak_as_user(
    chat_id: int | str,
    text: str,
    *,
    database_directory: str = DEFAULT_DB_DIR,
) -> int:
    """Authorize (restoring the saved session when present) and send *text*.

    Returns the Telegram message id. Prompts for login code / 2FA password
    only when TDLib actually requests them; the phone number comes from
    `.env` automatically. Codes and passwords are never logged or stored.
    """
    api_id, api_hash = telegram_api_credentials()
    client = TelegramUserClient(api_id, api_hash, database_directory)
    try:
        client.ensure_authorized(
            phone_provider=phone_provider,
            code_provider=code_provider,
            password_provider=password_provider,
        )
        return client.send_message(chat_id, text)
    finally:
        client.close()


def who_am_i(*, database_directory: str = DEFAULT_DB_DIR) -> TdUser:
    """Return the authorized user (proves which account was restored)."""
    api_id, api_hash = telegram_api_credentials()
    client = TelegramUserClient(api_id, api_hash, database_directory)
    try:
        client.ensure_authorized(
            phone_provider=phone_provider,
            code_provider=code_provider,
            password_provider=password_provider,
        )
        return client.get_me()
    finally:
        client.close()


__all__ = ["speak_as_user", "who_am_i"]
