"""Regressions: self-closing tool tags (including `skill`) must parse."""

from __future__ import annotations

from aya.tools.runtime import build_registry, parse_tool_calls


class TestSelfClosingTags:
    def test_skill_tag_parses(self) -> None:
        build_registry()  # populates the registered-name set
        assert parse_tool_calls('<skill name="morning"/>') == [
            {"name": "skill", "arguments": {"name": "morning"}}
        ]

    def test_skill_tag_with_space_parses(self) -> None:
        build_registry()
        assert parse_tool_calls('<skill name="morning" />') == [
            {"name": "skill", "arguments": {"name": "morning"}}
        ]

    def test_bare_skill_tag_parses(self) -> None:
        build_registry()
        assert parse_tool_calls("<skill/>") == [{"name": "skill", "arguments": {}}]

    def test_unknown_tag_is_ignored(self) -> None:
        build_registry()
        assert parse_tool_calls('<not_a_tool name="x"/>') is None

    def test_existing_self_closing_tag_still_parses(self) -> None:
        build_registry()
        assert parse_tool_calls('<media_send kind="sticker"/>') == [
            {"name": "media_send", "arguments": {"kind": "sticker"}}
        ]

    def test_tag_inside_prose_parses(self) -> None:
        build_registry()
        assert parse_tool_calls('hey <skill name="harness"/> ok') == [
            {"name": "skill", "arguments": {"name": "harness"}}
        ]

    def test_harness_tool_parses(self) -> None:
        build_registry()
        assert parse_tool_calls('<harness_status run_id="r1"/>') == [
            {"name": "harness_status", "arguments": {"run_id": "r1"}}
        ]

    def test_new_tool_parses_without_map_entry(self) -> None:
        """A registered tool is parseable even with no _TOOL_NAME_MAP entry."""
        registry = build_registry()
        assert "morning_brief" in registry.all()
        calls = parse_tool_calls('<morning_brief chat_id="42"/>')
        assert calls == [{"name": "morning_brief", "arguments": {"chat_id": "42"}}]


class TestAttributesContainingSlashes:
    """A URL in an attribute used to kill the whole tag.

    The attribute pattern excluded `/`, so `<browser_use url="https://..."/>`
    matched nothing and Aya's browser call was silently dropped — the exact
    failure that happened live with `https://github.com/veyhq`.
    """

    def test_browser_use_with_url_parses(self) -> None:
        build_registry()
        assert parse_tool_calls(
            '<browser_use action="open" url="https://github.com/veyhq"/>'
        ) == [
            {
                "name": "browser_use",
                "arguments": {"action": "open", "url": "https://github.com/veyhq"},
            }
        ]

    def test_browser_use_with_url_and_space_parses(self) -> None:
        build_registry()
        assert parse_tool_calls(
            '<browser_use action="open" url="https://example.com/a/b?c=d" />'
        ) == [
            {
                "name": "browser_use",
                "arguments": {
                    "action": "open",
                    "url": "https://example.com/a/b?c=d",
                },
            }
        ]

    def test_unclosed_tag_with_url_parses(self) -> None:
        build_registry()
        calls = parse_tool_calls('<browser_use action="open" url="https://example.com">')
        assert calls == [
            {
                "name": "browser_use",
                "arguments": {"action": "open", "url": "https://example.com"},
            }
        ]

    def test_single_quoted_attribute_parses(self) -> None:
        build_registry()
        assert parse_tool_calls("<browser_use action='extract'/>") == [
            {"name": "browser_use", "arguments": {"action": "extract"}}
        ]

    def test_xml_form_with_args_still_wins(self) -> None:
        """The structured form must keep working and not double-count."""
        build_registry()
        assert parse_tool_calls(
            '<tool name="browser_use"><args>{"action": "open", '
            '"url": "https://example.com"}</args></tool>'
        ) == [
            {
                "name": "browser_use",
                "arguments": {"action": "open", "url": "https://example.com"},
            }
        ]

    def test_url_with_slash_does_not_create_phantom_calls(self) -> None:
        build_registry()
        calls = parse_tool_calls('<browser_use action="open" url="https://example.com/x"/>')
        assert calls is not None
        assert len(calls) == 1


class TestActionCallPrefixTags:
    """Gemini/Gemma native `<action><call:tool .../></action>` calls must execute."""

    def test_action_wrapped_call_tag_with_url_parses(self) -> None:
        build_registry()
        raw = '<action>\n<call:web_fetch url="https://github.com/veyhq"/>\n</action>'
        assert parse_tool_calls(raw) == [
            {"name": "web_fetch", "arguments": {"url": "https://github.com/veyhq"}}
        ]

    def test_paired_call_tag_with_json_or_xml_body_parses(self) -> None:
        build_registry()
        assert parse_tool_calls(
            '<call:web_fetch>{"url": "https://github.com/veyhq"}</call:web_fetch>'
        ) == [{"name": "web_fetch", "arguments": {"url": "https://github.com/veyhq"}}]
        assert parse_tool_calls(
            "<call:web_fetch><url>https://github.com/veyhq</url></call:web_fetch>"
        ) == [{"name": "web_fetch", "arguments": {"url": "https://github.com/veyhq"}}]

    def test_unparsed_call_wrapper_is_flagged_for_retry_and_never_leaks(self) -> None:
        from aya.tools.runtime import looks_like_tool_call

        build_registry()
        malformed = '<action>\n<call:unknown_tool url="https://example.com"/>\n</action>'
        assert parse_tool_calls(malformed) is None
        assert looks_like_tool_call(malformed)
        assert not looks_like_tool_call("Супер, шукаю організацію на GitHub.")

    def test_alias_tool_resolves_via_registry_get(self) -> None:
        """Alias tools like web_fetch live in registry.get(), not registry.all()."""
        registry = build_registry()
        assert registry.get("web_fetch") is not None
        assert registry.get("browser_use") is not None
