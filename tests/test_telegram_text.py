"""Tests for Telegram text helpers."""

from __future__ import annotations

from aya.telegram.autoreply import (
    compute_delay,
    extract_text,
    normalize_separators,
    sender_user_id,
    telegram_plain_text,
)


def test_extract_text_from_message_text() -> None:
    message = {
        "content": {
            "@type": "messageText",
            "text": {"text": "hello"},
        }
    }
    assert extract_text(message) == "hello"


def test_extract_text_from_caption() -> None:
    message = {
        "content": {
            "@type": "messagePhoto",
            "caption": {"text": "a cat"},
        }
    }
    assert extract_text(message) == "a cat"


def test_sender_user_id() -> None:
    assert sender_user_id({"sender_id": {"@type": "messageSenderUser", "user_id": 5}}) == 5
    assert sender_user_id({"sender_id": {"@type": "messageSenderChat", "chat_id": 5}}) == 0
    assert sender_user_id({}) == 0


def test_plain_text_strips_markdown() -> None:
    markdown = "# Title\n\n**bold** and `code`\n- item\n[link](https://example.com)"
    plain = telegram_plain_text(markdown)
    assert "#" not in plain
    assert "**" not in plain
    assert "`" not in plain
    assert "https://example.com" in plain


def test_compute_delay_is_capped() -> None:
    assert compute_delay("") == 1.2
    assert compute_delay("x" * 1000) == 15.0


def test_cyrillic_separator_is_normalized() -> None:
    assert normalize_separators("_one//нtwo//Nthree") == "_one//ntwo//nthree"

