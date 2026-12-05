"""Shared Telegram user login: one helper used by every entry point.

Credentials come from `.env` (API_ID / API_HASH / PHONE). The session
lives in ``./sessions/telegram_user`` and is reused on every launch::

    FIRST RUN:  TDLib -> phone (from .env) -> code -> 2FA? -> Ready -> saved
    NEXT RUNS:  TDLib -> existing database -> Ready (no prompts)

Login code and 2FA password are always typed interactively and are never
stored, logged, or written to `.env`. Only requested when TDLib asks.
"""

from __future__ import annotations

import getpass
import logging
from typing import Callable

from aya.telegram.config import (
    DEFAULT_DB_DIR,
    TelegramConfigError,
    telegram_api_credentials,
    telegram_phone_number,
)
from aya.telegram.credentials import web_code_provider, web_password_provider
from aya.telegram.user_client import TelegramAuthError, TelegramUserClient

LOGGER = logging.getLogger("aya.telegram")


def phone_provider() -> str:
    """Phone from `.env`; ask only when missing. Never logged."""
    env_phone = ""
    try:
        env_phone = telegram_phone_number()
    except Exception:  # noqa: BLE001
        env_phone = ""
    if env_phone:
        return env_phone
    try:
        return input("Phone number (international format, e.g. +380...): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise TelegramAuthError("phone number entry cancelled") from None


def code_provider() -> str:
    """Ask for the Telegram login code. Never logged or stored."""
    try:
        return input("Telegram login code: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise TelegramAuthError("login code entry cancelled") from None


def password_provider(hint: str) -> str:
    """Ask for the 2FA password. Never logged or stored."""
    suffix = f" (hint: {hint})" if hint else ""
    try:
        return getpass.getpass(f"Telegram 2FA password{suffix}: ")
    except (EOFError, KeyboardInterrupt):
        print()
        raise TelegramAuthError("2FA password entry cancelled") from None


def connect_telegram(
    database_directory: str = DEFAULT_DB_DIR,
    *,
    phone: Callable[[], str] | None = None,
    code: Callable[[], str] | None = None,
    password: Callable[[str], str] | None = None,
) -> TelegramUserClient | None:
    """Authorize the user account and return the live client.

    Returns None when API credentials are missing (Aya core still runs).
    Raises TelegramAuthError when the user cancels code/2FA entry.
    The caller owns the client and must call ``client.close()`` on exit
    (close keeps the session on disk — it does NOT log out).
    """
    try:
        api_id, api_hash = telegram_api_credentials()
    except TelegramConfigError as exc:
        LOGGER.warning("telegram disabled: %s", exc)
        return None
    client = TelegramUserClient(api_id, api_hash, database_directory)
    print("Connecting to Telegram (login code is asked only if needed)...")
    client.ensure_authorized(
        phone_provider=phone or phone_provider,
        code_provider=code or web_code_provider,
        password_provider=password or web_password_provider,
    )
    try:
        me = client.get_me()
    except TelegramAuthError:
        raise
    except Exception:  # noqa: BLE001
        me = None
    if me is not None:
        handle = f"@{me.username}" if me.username else me.first_name or f"id {me.id}"
        LOGGER.info("telegram ready as %s (id %s)", handle, me.id)
        print(f"Telegram ready as {handle} (id {me.id}).")
    else:
        LOGGER.info("telegram authorizationStateReady")
        print("Telegram ready.")
    return client


__all__ = [
    "code_provider",
    "connect_telegram",
    "password_provider",
    "phone_provider",
]
