"""First-run login and session check for the Telegram user account.

Usage:
    python -m aya.telegram
    python -m aya.telegram --db ./sessions/telegram_user
    python -m aya.telegram --send 123456 --text "hello from Aya"

Credentials come from `.env` (API_ID / API_HASH / PHONE). On the first
launch TDLib asks for the login code and (if set) the 2FA password —
each prompt appears only when TDLib requests it. The phone number is
taken from `.env` automatically so it is never typed on every run.
On later launches the existing session in the database directory is
restored with no prompts at all.
"""

from __future__ import annotations

import argparse
import logging
import sys

from aya.telegram.config import DEFAULT_DB_DIR, telegram_api_credentials
from aya.telegram.login import code_provider as _code_provider
from aya.telegram.login import password_provider as _password_provider
from aya.telegram.login import phone_provider as _phone_provider
from aya.telegram.user_client import TelegramAuthError, TelegramUserClient

logging.basicConfig(level=logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Aya Telegram user-account login")
    parser.add_argument("--db", default=DEFAULT_DB_DIR, help="TDLib database directory")
    parser.add_argument("--send", default=None, help="chat id to message after login")
    parser.add_argument("--text", default="", help="message text for --send")
    args = parser.parse_args(argv)

    try:
        api_id, api_hash = telegram_api_credentials()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    client = TelegramUserClient(api_id, api_hash, args.db)
    try:
        client.ensure_authorized(
            phone_provider=_phone_provider,
            code_provider=_code_provider,
            password_provider=_password_provider,
        )
        me = client.get_me()
        handle = f"@{me.username}" if me.username else me.first_name or f"id {me.id}"
        print(f"Authorized as {handle} (id {me.id}). Session: {args.db}")
        if args.send:
            if not args.text:
                print("error: --text is required with --send", file=sys.stderr)
                return 2
            mid = client.send_message(args.send, args.text)
            print(f"Sent message {mid} to chat {args.send}")
    except TelegramAuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
