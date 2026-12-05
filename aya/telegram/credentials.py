"""Bridge for Telegram login credentials submitted from the web CLI.

The server-side TDLib login thread waits on these queues instead of reading
stdin, so a code/2FA password can be pasted into the ASCII dashboard.
"""

from __future__ import annotations

import logging
import threading
import time

from aya.telegram.user_client import TelegramAuthError

LOGGER = logging.getLogger("aya.telegram.credentials")


class CredentialQueue:
    """One-slot, thread-safe mailbox for a single credential type."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._value: str | None = None

    def submit(self, value: str) -> None:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError(f"{self.name} must not be empty")
        with self._lock:
            self._value = cleaned
        self._event.set()

    def take(self, timeout: float = 600.0) -> str:
        """Wait for a submitted value; never echo it."""
        deadline = time.time() + max(1.0, timeout)
        while True:
            with self._lock:
                if self._value is not None:
                    value, self._value = self._value, None
                    self._event.clear()
                    return value
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TelegramAuthError(
                    f"Timed out waiting for {self.name}; paste it in the CLI"
                )
            self._event.wait(min(remaining, 1.0))
            self._event.clear()


_CODE_QUEUE = CredentialQueue("Telegram login code")
_PASSWORD_QUEUE = CredentialQueue("Telegram 2FA password")


def submit_login_code(code: str) -> None:
    """Feed a login code pasted in the dashboard to the TDLib login thread."""
    _CODE_QUEUE.submit(str(code).replace(" ", ""))


def submit_login_password(password: str) -> None:
    """Feed a 2FA password pasted in the dashboard to TDLib."""
    _PASSWORD_QUEUE.submit(password)


def web_code_provider() -> str:
    """Server-mode provider: wait for a code from the dashboard."""
    return _CODE_QUEUE.take()


def web_password_provider(hint: str) -> str:
    """Server-mode provider: wait for a 2FA password from the dashboard."""
    if hint:
        LOGGER.info("Telegram 2FA hint: %s", hint)
    return _PASSWORD_QUEUE.take()



__all__ = [
    "submit_login_code",
    "submit_login_password",
    "web_code_provider",
    "web_password_provider",
]
