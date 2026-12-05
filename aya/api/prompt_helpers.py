"""System-prompt helpers (moved verbatim from aya.server)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone

from aya.api.shared import (
    Any,
    ConfigManager,
    FastAPI,
    Path,
    _DIARY_CACHE,
    _DIARY_CACHE_TTL,
    hashlib,
    json,
    time,
)
from aya.api.history import (
    build_chat_history,
    last_history_timestamp,
    other_chats_digest,
    prague_datetime,
)
from aya.skills import build_skill_index, get_default_skill_registry
from aya.tools.runtime import filter_tool_documentation


def _get_default_system_prompt() -> str:
    try:
        from aya.prompts import load_prompt

        return load_prompt("default")
    except Exception:
        return "You are Aya, a helpful AI assistant."


_DEFAULT_SYSTEM_PROMPT = _get_default_system_prompt()
_SYSTEM_PROMPTS_DIR = "aya/prompts"
_PROJECT_ROOT = Path(__file__).parent.parent.parent
_TELEGRAM_CHAT_STYLE_PATH = _PROJECT_ROOT / "aya" / "telegram" / "prompts" / "chat_style.md"
# Task-only prompts that must not be part of the live chat system prompt.
_CHAT_PROMPT_EXCLUDE = {"sleep"}
_PING_TOKEN = re.compile(
    r"^(?:h+i+|h+e+y+|h+e+l+l+o+i*|a+l+o+|o+i+|o{2,}|s+u+p+|y+o+|"
    r"прив+ет|ал+о|йо+|ку+)$",
    re.IGNORECASE,
)
# Tools available in Telegram chats, including to people who are not the owner.
# Aya is a separate person here: anyone may write to her, and she decides for
# herself whether to act, based on who is asking and her own preferences. The
# safety that remains is in the tools themselves (a stranger cannot edit or
# delete the owner's messages) plus the prompt rules about confirming.
_TELEGRAM_PUBLIC_TOOLS = {
    "time_fetch", "time_now", "time_since", "calculate", "web_search", "web_fetch",
    "weather_fetch", "deep_research", "media_download", "media_send",
    "voice_send", "image_generate", "telegram_call", "telegram_control", "skill",
}


def _is_telegram_owner(app: FastAPI, source: str, context_id: str | None) -> bool:
    if source != "telegram":
        return True
    try:
        chat_id = int(str(context_id or "").partition(":")[2])
    except ValueError:
        return False
    control = getattr(app.state, "telegram_control", None)
    if control is not None:
        return bool(control.is_owner(chat_id))
    from aya.telegram_bridge import is_remote_telegram, remote_request_sync

    if is_remote_telegram():
        st, data = remote_request_sync("GET", f"/internal/context/{chat_id}", timeout=3.0)
        return st < 400 and bool(data.get("is_owner"))
    return False


def _should_lookup_diary(text: str) -> bool:
    """Skip the embedding call for greetings and one-word acknowledgements."""
    stripped = text.strip()
    return len(stripped) >= 12 and len(stripped.split()) >= 2


def _is_ping_only(text: str) -> bool:
    """Detect short greeting/ping batches, including Telegram's stamped format."""
    cleaned = re.sub(r"\[[^\]]+\]\s*[^:\n]+:\s*", "\n", text or "")
    # Live batches read "Andrew (15:28): text"; the sender is not part of it.
    cleaned = re.sub(
        r"(?m)^(?![0-9\s])[^\n:()]{1,60}\s*\(\d{1,2}:\d{2}\):\s*", "\n", cleaned
    )
    tokens = re.findall(r"[^\W_]+", cleaned.casefold(), flags=re.UNICODE)
    return bool(tokens) and len(tokens) <= 8 and all(
        _PING_TOKEN.fullmatch(token) for token in tokens
    )


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s ago"
    if total < 3600:
        return f"{total // 60}m ago"
    if total < 86400:
        return f"{total // 3600}h {(total % 3600) // 60}m ago"
    return f"{total // 86400}d ago"


def _current_time_context(last_ts: float | None = None) -> str:
    now = datetime.now(timezone.utc)
    lines = [
        f"UTC: {now:%Y-%m-%d %H:%M:%S UTC}",
        f"Europe/Prague: {prague_datetime():%Y-%m-%d %H:%M:%S %Z}",
    ]
    if last_ts and last_ts > 0:
        lines.append(f"Previous turn: {_format_elapsed(time.time() - last_ts)}")
    return "\n".join(lines)


def _prompts_dir_path(config_mgr: ConfigManager) -> Path | None:
    """Resolve the prompts directory referenced in config (project root or config-relative)."""
    configured = str((config_mgr.get_nested("system") or {}).get("prompts_dir") or "")
    if configured:
        for base in (_PROJECT_ROOT, config_mgr.config_path.parent):
            candidate = (
                base / configured
                if not Path(configured).is_absolute()
                else Path(configured)
            )
            if candidate.is_dir():
                return candidate
    return None


def _load_all_prompts(config_mgr: ConfigManager) -> dict[str, str]:
    """Load every prompt file (md/txt) from the configured prompts directory."""
    prompts_dir = _prompts_dir_path(config_mgr)
    if prompts_dir is not None:
        loaded: dict[str, str] = {}
        for entry in sorted(prompts_dir.iterdir()):
            if entry.stem in _CHAT_PROMPT_EXCLUDE:
                continue
            if entry.is_file() and entry.suffix.lower() in {".md", ".txt"}:
                try:
                    loaded[entry.stem] = entry.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
        if loaded:
            return loaded
    try:
        from aya.prompts import load_all

        return {
            name: content
            for name, content in load_all().items()
            if name not in _CHAT_PROMPT_EXCLUDE
        }
    except Exception:
        return {}


def _resolve_system_prompt(config_mgr: ConfigManager) -> str:
    """Build the system prompt from ALL prompt files in the configured directory."""
    prompts = _load_all_prompts(config_mgr)
    if not prompts:
        return _DEFAULT_SYSTEM_PROMPT
    return "\n\n---\n\n".join(
        f"## {name}\n{content}" for name, content in prompts.items()
    )


def _history_item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(
            str(part.get("text") or "").strip()
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


async def _build_system_prompt_for_request(
    app: FastAPI,
    user_text: str,
    context_id: str | None = None,
    source: str | None = None,
    *,
    include_tool_docs: bool = True,
) -> str:
    from aya.core.state import StateManager
    from aya.core.working_memory import WorkingMemoryManager

    base_prompt = getattr(app.state, "system_prompt", "")
    state = StateManager.get_instance().get()
    wm = WorkingMemoryManager.get_instance().get()

    aya_state_str = json.dumps(
        {
            "emotional_state": state.emotional_state,
            "physical_state": state.physical_state,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    wm_payload: dict[str, Any] = {}
    if wm.user_nickname:
        wm_payload["user_nickname"] = wm.user_nickname
    if wm.tasks:
        wm_payload["tasks"] = wm.tasks
    if wm.current_goals:
        wm_payload["current_goals"] = wm.current_goals
    if wm.user_location:
        wm_payload["user_location"] = wm.user_location
    working_memory_str = json.dumps(
        wm_payload, ensure_ascii=False, separators=(",", ":")
    )

    # Long-term diary memories are provided separately as <your_diary>.
    # Chat history is sent to the provider as normal `messages`, not here.
    diary_context_str = ""
    diary = getattr(app.state, "diary_engine", None)
    # Retrieval runs on the request alone. Gluing previous turns onto the query
    # dragged unrelated memories in and made a short ping look like a long batch.
    effective_query = user_text.strip()
    telegram_history: list[dict[str, Any]] = []
    if source == "telegram" and context_id and context_id.startswith("telegram:"):
        try:
            telegram_history = build_chat_history(
                app,
                context_id=context_id,
                source=source,
                current_text=user_text,
                include_media=False,
            )
        except (AttributeError, TypeError, ValueError):
            pass
    if _is_ping_only(effective_query) and telegram_history:
        recent_pings = [
            text
            for item in telegram_history[-2:]
            if item.get("role") == "user" and (text := _history_item_text(item))
        ]
        if recent_pings:
            effective_query = " ".join([*recent_pings, effective_query]).strip()
    if diary and _should_lookup_diary(effective_query):
        _cache_key = hashlib.md5(effective_query.encode("utf-8", errors="replace")).hexdigest()
        _cached = _DIARY_CACHE.get(_cache_key)
        if _cached and (time.time() - _cached[1]) < _DIARY_CACHE_TTL:
            diary_context_str = _cached[0]
        else:
            res_context = await diary.get_context(
                effective_query,
                top_k=3,
                threshold=0.30,
                similarity_threshold=0.65,
                max_block_chars=700,
                max_total_chars=1800,
            )
            diary_context_str = res_context.strip() if res_context else ""
            _DIARY_CACHE[_cache_key] = (diary_context_str, time.time())

    other_chat_block = ""
    if source == "telegram" and context_id:
        try:
            digest = other_chats_digest(app, int(context_id.partition(":")[2]))
        except (TypeError, ValueError):
            digest = []
        if digest:
            other_chat_block = (
                "<other_chats>\n"
                "Background from other private chats. The user did NOT write any of "
                "this here — never answer it, echo it, or ask about it.\n"
                + "\n".join(f"- {name}: {text}" for name, text in digest)
                + "\n</other_chats>"
            )

    tool_docs = ""
    if include_tool_docs and not _is_ping_only(user_text):
        is_owner = source != "telegram" or _is_telegram_owner(app, source, context_id)
        if is_owner:
            # Skill index only: one block per skill, full schemas load lazily
            # through the `skill` tool. Replaces the 23 KB tools.md dump.
            tool_docs = build_skill_index(get_default_skill_registry())
        else:
            # A stranger in Telegram sees exactly the small public subset.
            raw_docs = getattr(app.state, "tool_documentation", "") or getattr(
                getattr(app.state, "tool_registry", None), "tool_docs", lambda: ""
            )()
            tool_docs = filter_tool_documentation(raw_docs, _TELEGRAM_PUBLIC_TOOLS)
    prompt_parts = []
    if base_prompt.strip():
        prompt_parts.append(base_prompt.strip())

    if source == "telegram":
        try:
            telegram_style = _TELEGRAM_CHAT_STYLE_PATH.read_text(encoding="utf-8").strip()
        except OSError:
            telegram_style = "Reply in concise plain text without Markdown."
        if telegram_style:
            prompt_parts.append(f"<telegram_chat_style>\n{telegram_style}\n</telegram_chat_style>")
        recent_history = [
            {
                "direction": "outbound" if item.get("role") == "assistant" else "inbound",
                "text": _history_item_text(item),
            }
            for item in telegram_history[-8:]
        ]
        recent_user_texts = [
            str(item.get("text") or "").strip()
            for item in recent_history
            if item.get("direction") == "inbound"
        ][-4:]
        repeated_ping = (
            len(recent_user_texts) > 1
            and _is_ping_only("\n".join(recent_user_texts))
        )
        latest_user = next(
            (item for item in reversed(recent_history) if item.get("direction") == "inbound"),
            None,
        )
        confirmed_target_text = ""
        confirmation_is_affirmative = False
        if latest_user and re.search(
            r"\b(confirm|confirmed|yes delete|delete it|go ahead)\b",
            str(latest_user.get("text") or ""),
            re.IGNORECASE,
        ):
            confirmation_index = next(
                (
                    index
                    for index, item in enumerate(recent_history)
                    if item is latest_user
                ),
                -1,
            )
            if confirmation_index > 0:
                previous = recent_history[confirmation_index - 1]
                previous_text = str(previous.get("text") or "").strip()
                if previous.get("direction") == "outbound" and re.search(
                    r"confirm exact deletion target.*?:\s*(.+?)\.?$",
                    previous_text,
                    re.IGNORECASE,
                ):
                    confirmed_target_text = previous_text.rsplit(":", 1)[-1].strip().rstrip(".")
                    confirmation_is_affirmative = bool(
                        re.search(
                            r"\b(yes|confirm|confirmed|go ahead|delete it)\b",
                            str(latest_user.get("text") or ""),
                            re.IGNORECASE,
                        )
                    )
        if _is_ping_only(user_text) or repeated_ping:
            prompt_parts.append(
                "<greeting_reply>\n"
                "The recent messages contain only greeting(s) or attention pings. "
                "Treat them as an attempt to reach you, not text to echo. "
                "Use recent chat history, answer once in the user's language, "
                "Never answer with a one-word greeting or repeat their greeting. "
                "Say you are here and ask what they need; do not repeat a question "
                "you just asked. Keep reply short and natural.\n</greeting_reply>"
            )
        if confirmed_target_text and latest_user and confirmation_is_affirmative:
            prompt_parts.append(
                "<deletion_confirmation>\n"
                f"User sent new message after Aya explicitly requested confirmation: {latest_user.get('text', '')}\n"
                "Only treat as confirmation if message contains an affirmative and the exact target.\n"
                "</deletion_confirmation>"
            )

    if tool_docs.strip():
        prompt_parts.append(tool_docs.strip())

    last_ts = last_history_timestamp(
        app, context_id=context_id, source=source, current_text=user_text
    )
    prompt_parts.append(f"<aya_state>{aya_state_str}</aya_state>")
    prompt_parts.append(f"<current_time>{_current_time_context(last_ts)}</current_time>")
    prompt_parts.append(f"<working_memory>{working_memory_str}</working_memory>")

    if source == "telegram" and context_id:
        relation_block = _relationship_context(app, context_id)
        if relation_block:
            prompt_parts.append(relation_block)
        if other_chat_block:
            prompt_parts.append(other_chat_block)
        # Call context stays owner-only: a stranger does not need the owner's
        # call history, and it keeps the public prompt smaller.
        if _is_telegram_owner(app, source, context_id):
            call_block = _active_call_context(context_id)
            if call_block:
                prompt_parts.append(call_block)
            recent_calls = _recent_calls_context(context_id)
            if recent_calls:
                prompt_parts.append(recent_calls)

    if diary_context_str:
        prompt_parts.append(f"<your_diary>\n{diary_context_str}\n</your_diary>")

    memory_graph = getattr(app.state, "memory_graph", None)
    if memory_graph is not None and not _is_ping_only(effective_query):
        try:
            facts = await asyncio.to_thread(
                memory_graph.recall, effective_query, limit=5
            )
        except Exception:  # noqa: BLE001 - structured recall is best effort
            facts = []
        if facts:
            lines = [
                f"- {item['entity']} [{item['type']}] {item['predicate']}: "
                f"{item['value']} (confidence {item['confidence']})"
                for item in facts
            ]
            prompt_parts.append(
                "<memory_graph>\n" + "\n".join(lines) + "\n</memory_graph>"
            )

    return "\n\n---\n\n".join(prompt_parts)


def _active_call_context(context_id: str) -> str:
    """Tell the text brain whether a voice call with this chat is live right now."""
    try:
        chat_id = int(str(context_id or "").partition(":")[2])
    except (TypeError, ValueError):
        return ""
    from aya.telegram_bridge import is_remote_telegram, remote_request_sync

    if is_remote_telegram():
        try:
            st, data = remote_request_sync("GET", f"/internal/context/{chat_id}", timeout=2.0)
            return str(data.get("active_calls") or "") if st < 400 else ""
        except Exception:  # noqa: BLE001
            return ""
    try:
        from aya.telegram.call_bridge import get_default_bridge

        bridge = get_default_bridge()
        if bridge is None:
            return ""
        active = bridge.active_calls()
    except Exception:  # noqa: BLE001 - the call bridge is optional
        return ""
    if not active:
        return ""
    mine = [call for call in active if int(call.get("user_id") or 0) == chat_id]
    lines = []
    for call in active:
        state = "connected" if call.get("live_ready") else "connecting"
        who = str(call.get("name") or f"user {call.get('user_id')}")
        marker = " (this chat)" if call in mine else ""
        lines.append(f"- call_id={call.get('call_id')} with {who}: {state}{marker}")
    header = (
        "<active_calls>\n"
        "You are on a live Telegram voice call. To hang up use "
        "`telegram_call` op=discard with the target (or call_id); to dial somebody "
        "else use op=start.\n"
    )
    return header + "\n".join(lines) + "\n</active_calls>"


def _recent_calls_context(context_id: str, limit: int = 3) -> str:
    """Recent voice calls with this chat, so the text brain knows what was spoken.

    The transcript is also mirrored into the chat store, but that can fall
    outside the current-memory window; this block keeps the newest calls
    visible in text even days later.
    """
    try:
        chat_id = int(str(context_id or "").partition(":")[2])
    except (TypeError, ValueError):
        return ""
    from aya.telegram_bridge import is_remote_telegram, remote_request_sync

    if is_remote_telegram():
        try:
            st, data = remote_request_sync("GET", f"/internal/context/{chat_id}", timeout=2.0)
            return str(data.get("recent_calls") or "") if st < 400 else ""
        except Exception:  # noqa: BLE001
            return ""
    try:
        from aya.telegram.call_history import get_default_call_history

        store = get_default_call_history()
        rows = [
            row
            for row in store.recent(limit=40)
            if int(row.get("user_id") or 0) == chat_id
            and float(row.get("ended_at") or 0)
        ][-max(1, limit) :]
    except Exception:  # noqa: BLE001 - call history is optional
        return ""
    if not rows:
        return ""
    lines: list[str] = []
    for row in rows:
        started = float(row.get("started_at") or 0)
        when = time.strftime("%m-%d %H:%M", time.localtime(started)) if started else "?"
        minutes, seconds = divmod(int(float(row.get("duration") or 0)), 60)
        who = "you called them" if row.get("direction") == "out" else "they called you"
        summary = str(row.get("summary") or "").strip()
        if not summary:
            spoken = [
                f"{'Aya' if turn.get('role') == 'aya' else 'them'}: "
                f"{str(turn.get('text') or '')[:160]}"
                for turn in (row.get("turns") or [])[-6:]
                if isinstance(turn, dict) and str(turn.get("text") or "").strip()
            ]
            summary = " / ".join(spoken)
        line = f"- {when} ({minutes}m {seconds}s, {who})"
        if summary:
            line += f": {summary[:400]}"
        lines.append(line)
    return (
        "<recent_calls>\n"
        "Voice calls you had with this person. Treat them as things you already "
        "know; never claim you do not remember a call.\n"
        + "\n".join(lines)
        + "\n</recent_calls>"
    )


def _relationship_context(app: FastAPI, context_id: str) -> str:
    """Relationship profile + current mood for one Telegram chat (best effort)."""
    try:
        chat_id = int(str(context_id or "").partition(":")[2])
    except (TypeError, ValueError):
        return ""
    control = getattr(app.state, "telegram_control", None)
    from aya.telegram_bridge import is_remote_telegram, remote_request_sync

    if control is None and is_remote_telegram():
        try:
            st, data = remote_request_sync("GET", f"/internal/context/{chat_id}", timeout=2.0)
            return str(data.get("relationship_context") or "") if st < 400 else ""
        except Exception:  # noqa: BLE001
            return ""
    try:
        from aya.telegram.relationships import get_default_relationship_store, mood_bias

        store = get_default_relationship_store()
        profile = store.ensure(
            chat_id,
            is_owner=bool(control and control.is_owner(chat_id)),
        )
        if not store.has_signal(profile):
            return ""
        rendered = store.render_brief(profile)
        if not rendered:
            return ""
        return (
            f"<relationship_context>\n{rendered}\n"
            f"<mood_bias {mood_bias()}>\n</relationship_context>"
        )
    except Exception:  # noqa: BLE001 - profile injection is best effort
        return ""


def _inject_system_prompt(
    app: FastAPI, body: dict[str, Any], system_prompt: str
) -> None:
    messages = body.get("messages") or []
    if (
        messages
        and isinstance(messages[0], dict)
        and messages[0].get("role") == "system"
    ):
        existing = messages[0]["content"] or ""
        merged = existing
        if system_prompt and system_prompt not in existing:
            merged = existing + "\n\n" + system_prompt
        messages[0]["content"] = merged
    else:
        body["messages"] = [{"role": "system", "content": system_prompt}] + list(
            messages
        )
