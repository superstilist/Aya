"""Bubble splitting: Aya's `//n` is authoritative, the code never measures.

The old implementation merged fragments under 20 characters, which silently
overrode the model's choice — "Ок" could not be a bubble even when she meant
it. Length heuristics are gone: a separator starts a bubble, full stop.
"""

from __future__ import annotations

import pytest

from aya.telegram.autoreply import MAX_BUBBLES, split_reply_parts


class TestSingleBubble:
    def test_plain_reply_is_one_message(self) -> None:
        assert split_reply_parts("Привіт! Я тут.") == ["Привіт! Я тут."]

    def test_short_multiline_stays_one_message(self) -> None:
        # Single newlines are wrapping, not a decision to send twice.
        assert split_reply_parts("Рядок один\nРядок два") == ["Рядок один\nРядок два"]

    def test_blank_reply_gives_nothing(self) -> None:
        assert split_reply_parts("   \n  ") == []


class TestExplicitSeparator:
    def test_separator_makes_two_bubbles(self) -> None:
        assert split_reply_parts(
            "Погода сьогодні гидка.//nАле я знайшла тобі мем."
        ) == ["Погода сьогодні гидка.", "Але я знайшла тобі мем."]

    @pytest.mark.parametrize("fragment", ["Ок", "Ок.", "Ага", "ну", "так)", "🙂"])
    def test_short_fragment_can_be_its_own_bubble(self, fragment: str) -> None:
        """The point of this test: no length threshold overrides Aya."""
        parts = split_reply_parts(f"Я все зробила, як ти просив.//n{fragment}")
        assert len(parts) == 2
        assert parts[1] == fragment

    def test_cyrillic_separator_works(self) -> None:
        assert len(split_reply_parts("Перше повідомлення.//нДруге повідомлення.")) == 2

    def test_three_bubbles(self) -> None:
        parts = split_reply_parts("Один.//nДва.//nТри.")
        assert parts == ["Один.", "Два.", "Три."]

    def test_empty_fragment_is_dropped(self) -> None:
        assert split_reply_parts("Перше.//n//n//nДруге.") == ["Перше.", "Друге."]

    def test_whitespace_around_separator_is_trimmed(self) -> None:
        assert split_reply_parts("Один.   //n   Два.") == ["Один.", "Два."]


class TestLimits:
    def test_too_many_bubbles_are_folded(self) -> None:
        text = "//n".join(f"Думка {index}" for index in range(1, 15))
        assert len(split_reply_parts(text)) <= MAX_BUBBLES

    def test_last_bubble_carries_overflow(self) -> None:
        text = "//n".join(f"Думка {index}" for index in range(1, 12))
        parts = split_reply_parts(text)
        assert len(parts) == MAX_BUBBLES
        assert "Думка 11" in parts[-1]

    def test_custom_cap_is_respected(self) -> None:
        text = "//n".join(f"Думка {index}" for index in range(1, 5))
        assert len(split_reply_parts(text, max_parts=2)) == 2

    def test_cap_of_one_keeps_everything(self) -> None:
        parts = split_reply_parts("Один.//nДва.//nТри.", max_parts=1)
        assert len(parts) == 1
        assert "Один." in parts[0] and "Три." in parts[0]


class TestParagraphs:
    def test_long_paragraphs_split(self) -> None:
        text = ("А" * 200) + "\n\n" + ("Б" * 200)
        assert len(split_reply_parts(text)) == 2

    def test_long_single_paragraph_does_not_split(self) -> None:
        assert len(split_reply_parts("А" * 500)) == 1

    def test_separator_wins_over_paragraph_heuristics(self) -> None:
        text = ("А" * 200) + "//n" + ("Б" * 200) + "\n\n" + ("В" * 200)
        assert len(split_reply_parts(text)) >= 2


class TestNoLengthHeuristic:
    def test_no_minimum_length_constant_exists(self) -> None:
        import aya.telegram.autoreply as module

        assert not hasattr(module, "MIN_BUBBLE_CHARS")

    def test_one_char_bubble_is_allowed(self) -> None:
        assert split_reply_parts("Довга думка тут.//n!") == ["Довга думка тут.", "!"]
