"""Telegram API credentials for the user account, loaded from `.env`.

Canonical names are ``API_ID`` / ``API_HASH`` (lowercase and
``TELEGRAM_``-prefixed variants are accepted too). Values are read from
the process environment after loading the project-root ``.env`` file;
existing environment variables always win.
"""

from __future__ import annotations

import os

from aya.env_config import load_dotenv_file

DEFAULT_DB_DIR = "./sessions/telegram_user"


class TelegramConfigError(Exception):
    pass


def _pick(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "").strip().strip('"').strip("'")
        if value:
            return value
    return ""


def telegram_api_credentials() -> tuple[int, str]:
    """Return ``(api_id, api_hash)`` from the environment."""
    load_dotenv_file()
    raw_id = _pick("API_ID", "api_id", "TELEGRAM_API_ID", "telegram_api_id")
    api_hash = _pick("API_HASH", "api_hash", "TELEGRAM_API_HASH", "telegram_api_hash")
    if not raw_id or not api_hash:
        raise TelegramConfigError(
            "Telegram API credentials missing: set API_ID and API_HASH in .env"
        )
    try:
        api_id = int(raw_id)
    except ValueError:
        raise TelegramConfigError("API_ID must be an integer") from None
    return api_id, api_hash


def telegram_phone_number() -> str:
    """Return the phone number from `.env` (``PHONE`` / ``phone`` / variants).

    Empty string when not configured — caller falls back to prompting.
    The value is only used as the initial ``setAuthenticationPhoneNumber``
    argument when TDLib reports ``authorizationStateWaitPhoneNumber``;
    it is never logged and never written anywhere except TDLib's own
    persistent session database.
    """
    load_dotenv_file()
    return _pick(
        "PHONE",
        "phone",
        "TELEGRAM_PHONE",
        "telegram_phone",
        "PHONE_NUMBER",
        "phone_number",
        "TELEGRAM_PHONE_NUMBER",
        "telegram_phone_number",
    )
