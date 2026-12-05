"""Telegram user-account client and auth state machine for Aya."""

from aya.telegram.config import (
    DEFAULT_DB_DIR,
    TelegramConfigError,
    telegram_api_credentials,
    telegram_phone_number,
)
from aya.telegram.user_client import TdUser, TelegramAuthError, TelegramUserClient
from aya.telegram.login import (
    code_provider,
    connect_telegram,
    password_provider,
    phone_provider,
)
from aya.telegram.autoreply import (
    AutoResponder,
    compute_delay,
    display_of,
    make_brain_responder,
)

try:
    from aya.telegram.speak import speak_as_user, who_am_i
except Exception:  # noqa: BLE001
    speak_as_user = None  # type: ignore[assignment]
    who_am_i = None  # type: ignore[assignment]

__all__ = [
    "DEFAULT_DB_DIR",
    "TdUser",
    "TelegramAuthError",
    "TelegramConfigError",
    "TelegramUserClient",
    "AutoResponder",
    "code_provider",
    "compute_delay",
    "connect_telegram",
    "display_of",
    "make_brain_responder",
    "password_provider",
    "phone_provider",
    "speak_as_user",
    "telegram_api_credentials",
    "telegram_phone_number",
    "who_am_i",
]
