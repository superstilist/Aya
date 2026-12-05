"""Shared API helpers: tool execution, proactive loops, background tasks."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aya.api.history import prague_datetime
from aya.api.instant_memory import instant_memory_messages
from aya.api.shared import (
    LOGGER,
    _DATA_DIR,
    _DIARY_CACHE,
    _DIARY_CACHE_TTL,
    json,
    looks_like_tool_call,
    parse_tool_calls,
    time,
)
from aya.api.prompt_helpers import _build_system_prompt_for_request
from aya.telegram_bridge import is_remote_telegram, remote_request_async

# Tools an unattended proactive turn may use when `[proactive] agent_mode` is
# off: read-only or additive actions plus messaging. Anything outside this set
# needs a human in the loop.
_TELEGRAM_PROACTIVE_TOOL_NAMES = {
    "working_memory_read",
    "working_memory_consolidate",
    "diary_read",
    "diary_search_similar",
    "diary_create_write",
    "diary_edit_write",
    "web_search",
    "web_fetch",
    "time_fetch",
    "time_now",
    "time_since",
    "calculate",
    "weather_fetch",
    "telegram_send",
    "telegram_contacts",
    "telegram_chat_history",
    "telegram_control",
    "proactive_wait",
    "aya_timer",
    "working_memory_write",
    "image_text",
}

# Never available to an unattended proactive turn, not even in agent mode:
# these delete data, and the owner cannot undo them by reading the reply
# afterwards. Everything else follows the mode's own rules.
_TELEGRAM_PROACTIVE_FORBIDDEN_TOOLS = {
    "diary_delete",
    "file_delete",
    "env_delete",
    "telegram_delete",
    "media_delete",
    "working_memory_clear",
}

# A user asking for a photo/picture/meme wants the asset delivered, not a
# description of it. These tools actually put media in the chat.
MEDIA_DELIVERY_TOOLS = {"media_send", "media_download", "voice_send", "image_generate"}
_MEDIA_INTENT = re.compile(
    r"\b(photo|photos|picture|pictures|image|images|meme|memes|wallpaper|wallpapers|"
    r"pic|pics|drawing|drawings|artwork|illustration|illustrations|"
    r"voice|voice message|voice note|audio message)\b"
    r"|\b(фото|картинк[аиу]|зображення|мем|меми|малюнок|малюнки|арт|арти|"
    r"голосове|голосову|голосом)\b",
    re.IGNORECASE,
)


def wants_media(text: Any) -> bool:
    """True when the user asked for an image/photo/meme/voice to be delivered."""
    return bool(_MEDIA_INTENT.search(str(text or "")))


def media_intent_nudge() -> str:
    """Correction injected when a media request ended without any media sent."""
    return (
        "[Note] The user asked for media (an image/photo or a voice message). "
        "No media was sent. For a voice message, call voice_send(text=...). "
        "For an image, either call image_generate(prompt=..., target=...) or "
        "search with web_search search_type=image, media_download, then media_send. "
        "If it truly fails, say so plainly instead of claiming you cannot."
    )


def _prague_now() -> datetime:
    """Return Prague local time, including DST, on Windows without tzdata."""
    return prague_datetime()


def _collect_chunk_text(chunk: bytes, collected: list[str]) -> None:
    """Append text content of an SSE chunk (OpenAI format) to `collected`."""
    for line in chunk.decode("utf-8", errors="ignore").splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        choices = data.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        piece = delta.get("content") if isinstance(delta, dict) else None
        if isinstance(piece, str):
            collected.append(piece)


async def _execute_tool_calls(
    registry, tool_calls: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Execute parsed tool calls concurrently and return result messages."""

    async def run_one(call: dict[str, Any]) -> dict[str, str]:
        tool_name = call.get("name", "")
        arguments = call.get("arguments", {})
        tool = registry.get(tool_name)
        if tool is None:
            return {
                "role": "tool",
                "content": f"[Tool error] Unknown tool: {tool_name}",
            }
        try:
            result = await tool.run(arguments)
            return result.to_message()
        except Exception as exc:  # noqa: BLE001
            LOGGER.error("Tool %s execution failed: %s", tool_name, exc)
            return {
                "role": "tool",
                "content": f"[Tool error] {tool_name}: {exc}",
            }

    if len(tool_calls) == 1:
        return [await run_one(tool_calls[0])]
    return list(await asyncio.gather(*(run_one(call) for call in tool_calls)))


def _tool_key(call: dict[str, Any]) -> str:
    try:
        arguments = json.dumps(
            call.get("arguments") or {}, sort_keys=True, ensure_ascii=False
        )
    except (TypeError, ValueError):
        arguments = str(call.get("arguments"))
    return f"{call.get('name') or ''}|{arguments}"


def _dedupe_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop repeated identical calls; agent loops often re-emit the same step."""
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for call in tool_calls:
        key = _tool_key(call)
        if key in seen:
            continue
        seen.add(key)
        unique.append(call)
    return unique


def _trim_messages(messages: list[dict[str, Any]], keep: int = 14) -> list[dict[str, Any]]:
    """Keep leading system messages and the most recent ``keep`` turns."""
    if len(messages) <= keep:
        return messages
    head: list[dict[str, Any]] = []
    index = 0
    while index < len(messages) and messages[index].get("role") == "system":
        head.append(messages[index])
        index += 1
    tail = keep
    if tail <= 0:
        return head
    return head + messages[len(messages) - tail :]


def _telegram_tool_is_allowed(
    app: Any, tool_name: str, chat_id: int, *, proactive: bool = False
) -> bool:
    """Gate Telegram tool calls by ownership and, in proactive mode, by safety.

    Reactive chats keep the public-chat guard. Proactive turns run without a
    human in the loop, so they are stricter: the owner is still required and
    destructive tools (deletes, shell/python execution, config writes) are
    always refused — Aya may act on her own judgment, but never destroy data
    unattended.
    """
    from aya.api.prompt_helpers import _TELEGRAM_PUBLIC_TOOLS, _is_telegram_owner

    name = str(tool_name or "").strip().lower()
    owner = _is_telegram_owner(app, "telegram", f"telegram:{chat_id}")

    if proactive:
        # Destructive tools stay off-limits even for the owner: a proactive
        # turn has nobody to confirm the action before it runs.
        if name in _TELEGRAM_PROACTIVE_FORBIDDEN_TOOLS:
            return False
        if not _proactive_config(app)["agent_mode"]:
            return owner and name in _TELEGRAM_PROACTIVE_TOOL_NAMES
        return True

    if owner:
        return True
    return name in _TELEGRAM_PUBLIC_TOOLS


def _proactive_config(app: Any) -> dict[str, Any]:
    cfg = getattr(app.state, "config", None)

    def get(key: str, default: Any) -> Any:
        return cfg.get_nested("proactive", key, default=default) if cfg else default

    return {
        "enabled": bool(get("enabled", True)),
        "idle_minutes": float(get("idle_minutes", 15.0)),
        "cooldown_minutes": float(get("cooldown_minutes", 30.0)),
        "memory_flush_minutes": float(get("memory_flush_minutes", 10.0)),
        "agent_mode": bool(get("agent_mode", False)),
        "agent_max_steps": max(1, int(get("agent_max_steps", 50))),
    }


def _flush_memory_to_history(app: Any) -> None:
    from aya.core.working_memory import WorkingMemoryManager

    wm = WorkingMemoryManager.get_instance().get()
    wm.update(tasks=wm.tasks)


def _working_memory_size(wm: Any) -> int:
    """Estimate how much substance working memory holds, in rough lines."""
    return (
        len(wm.recent_context) * 3
        + len(wm.actions) * 2
        + len(wm.tasks)
        + len(wm.current_goals)
    )


async def _maybe_consolidate_memory(app: Any) -> None:
    """Write working memory into the diary once a session has enough substance.

    The previous ``> 500`` estimate was unreachable: recent_context is capped at
    100 entries and actions at 50, so the maximum estimate is 400 and the diary
    was never written automatically.
    """
    cfg = _proactive_config(app)
    if not cfg["enabled"]:
        return
    control = getattr(app.state, "telegram_control", None)
    if control is not None and (
        control.is_muted()
        or (callable(getattr(control, "is_sleeping", None)) and control.is_sleeping())
    ):
        return
    if control is None and is_remote_telegram():
        st_code, st = await remote_request_async("GET", "/internal/status", timeout=5.0)
        if st_code < 400 and (st.get("muted") or st.get("sleeping")):
            return
    now = time.time()
    if now - float(getattr(app.state, "last_diary_consolidation", 0.0)) < 900.0:
        return
    try:
        from aya.core.working_memory import WorkingMemoryManager

        wm = WorkingMemoryManager.get_instance().get()
        meaningful = [
            item
            for item in (wm.recent_context or [])
            if str((item or {}).get("content") or "").strip()
        ]
        if len(meaningful) < 12 and _working_memory_size(wm) <= 150:
            return
        tool_registry = getattr(app.state, "tool_registry", None)
        tool = (
            tool_registry.get("working_memory_consolidate") if tool_registry else None
        )
        if tool is None:
            return
        title = (
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            + " auto-consolidation"
        )
        result = await tool.run({"title": title})
        app.state.last_diary_consolidation = now
        if result.success:
            LOGGER.info(
                "Auto-consolidated working memory into the diary: %s", result.output
            )
        else:
            LOGGER.warning("Auto-consolidation failed: %s", result.error)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Memory consolidation check failed: %s", exc)


def _dialogue_message_text(message: Any) -> str:
    content = message.get("content", "") if isinstance(message, dict) else getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


async def _maybe_proactive(app: Any) -> None:
    """Self-reflection loop using the single 9Router client."""
    cfg = _proactive_config(app)
    now = time.time()
    control = getattr(app.state, "telegram_control", None)
    remote_status: dict[str, Any] | None = None
    if control is not None and (
        control.is_muted()
        or (callable(getattr(control, "is_sleeping", None)) and control.is_sleeping())
        or not control.proactive_enabled(cfg["enabled"])
    ):
        return
    if control is None and is_remote_telegram():
        st_code, st = await remote_request_async("GET", "/internal/status", timeout=5.0)
        if st_code < 400:
            remote_status = st
            if st.get("muted") or st.get("sleeping") or not st.get("proactive_enabled", True):
                return
    if now - app.state.last_activity < cfg["idle_minutes"] * 60:
        return
    if now - app.state.last_proactive < cfg["cooldown_minutes"] * 60:
        return

    pause_file = _DATA_DIR / "working" / "proactive_pause.json"
    if pause_file.exists():
        try:
            paused_until = float(
                json.loads(pause_file.read_text(encoding="utf-8")).get(
                    "paused_until", 0
                )
            )
            if now < paused_until:
                LOGGER.info("Proactive: paused for %.1f more seconds", paused_until - now)
                return
            pause_file.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    try:
        client = getattr(app.state, "router_client", None)
        if client is None:
            return

        tool_registry = getattr(app.state, "tool_registry", None)
        tool_names = list(tool_registry.all().keys()) if tool_registry else []
        tool_list = ", ".join(tool_names) if tool_names else "none available"

        owner_id = (
            int(control.snapshot().get("owner_id", 0) or 0)
            if control
            else int((remote_status or {}).get("owner_id", 0) or 0)
        )

        agent = cfg["agent_mode"]
        if agent:
            instruction = (
                "[agent mode — what to do now?] Tools: " + tool_list + ". "
                "Ask yourself: what actually needs attention right now? "
                "1) Check facts first if unsure: read working memory (`memory(action='read')`), "
                "diary (`diary(action='search')`), or recent chat (`telegram(action='history')`). "
                "Never guess about promises or people, and always verify `@username`/`chat_id` "
                "so you never message a banned contact or confuse two people with the same name. "
                "2) Decide with explicit if/else branches: "
                "if a useful step needs doing now -> run its tool; "
                "elif a later moment fits better -> schedule it with `proactive(action='timer')` "
                "(or save the plan with `memory(action='write')`); "
                "else -> stop. "
                "After each tool result decide the next branch. Output [wait] to pause "
                "this cycle or [stop] to end it."
            )
        else:
            instruction = (
                "[proactive check — what to do now?] Tools: " + tool_list + ". "
                "Ask yourself: is there anything genuinely worth doing or checking right now? "
                "1) Verify before acting: check `memory(action='read')`, `diary(action='search')`, "
                "or `telegram(action='history')` before claiming anything about promises or people. "
                "Strictly respect owner contact bans and always match people by `@username`/`chat_id`. "
                "2) Decide with explicit if/else: "
                "if something is genuinely unfinished, due, or worth saying -> "
                "either run the needed tool (including `telegram(action='send')` to whoever fits) "
                "or write one short Telegram message; "
                "elif it belongs later -> schedule it with `proactive(action='timer')` or note it in `memory`; "
                "else -> output [no_reply]. Plain text goes to Telegram."
            )
        system_prompt = await _build_system_prompt_for_request(app, "")
        messages = [
            {"role": "system", "content": instruction + "\n\n" + system_prompt}
        ]
        # Owner chat memory as ordinary role messages, like any other request.
        if owner_id:
            store = getattr(app.state, "telegram_chat_store", None)
            try:
                if store is not None:
                    messages.extend(
                        instant_memory_messages(
                            store,
                            owner_id,
                            save=False,
                            config_mgr=getattr(app.state, "config", None),
                        )
                    )
                elif is_remote_telegram():
                    st_code, im_data = await remote_request_async(
                        "GET", f"/internal/instant_messages/{owner_id}", timeout=5.0
                    )
                    if st_code < 400:
                        messages.extend(im_data.get("messages") or [])
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("proactive history unavailable: %s", exc)
        max_steps = cfg["agent_max_steps"] if agent else 30
        model_router = getattr(app.state, "model_router", None)
        loop_model = (
            model_router.control_model()
            if model_router is not None and agent
            else None
        )
        loop_deadline = time.time() + 120.0
        seen_calls: set[str] = set()
        repeats: int = 0
        queued_texts: set[str] = set()
        queued_count: int = 0
        for iteration in range(max_steps):
            if time.time() >= loop_deadline:
                LOGGER.info("Proactive loop hit its time budget")
                break
            messages = _trim_messages(messages)
            if loop_model:
                result = await client.chat(messages=messages, model=loop_model)
            else:
                result = await client.chat(messages=messages)
            content = (
                result.get("choices", [{}])[0].get("message", {}).get("content", "")
            )
            if result.get("error") or not content:
                break
            trimmed = content.strip()
            if trimmed.startswith(("[stop]", "[no_reply]", "[wait]")):
                break
            tool_calls = parse_tool_calls(trimmed)
            if tool_calls and tool_registry:
                tool_calls = _dedupe_tool_calls(tool_calls)
                if not owner_id or not all(
                    _telegram_tool_is_allowed(
                        app, str(call.get("name") or ""), owner_id, proactive=True
                    )
                    for call in tool_calls
                ):
                    LOGGER.warning("Blocked proactive tool call")
                    messages.extend(
                        [
                            {"role": "assistant", "content": trimmed},
                            {
                                "role": "user",
                                "content": (
                                    "[Note] One of those tools is not allowed in "
                                    "this context. Continue with an allowed tool or "
                                    "reply with plain text."
                                ),
                            },
                        ]
                    )
                    continue
                keys = {_tool_key(call) for call in tool_calls}
                if keys and keys <= seen_calls:
                    repeats += 1
                    if repeats >= 2:
                        LOGGER.info("Proactive loop repeated the same tool call; stopping")
                        break
                    messages.extend(
                        [
                            {"role": "assistant", "content": trimmed},
                            {
                                "role": "user",
                                "content": (
                                    "[Note] You already ran that exact tool call. "
                                    "Use its result, try a different call, or reply "
                                    "with plain text."
                                ),
                            },
                        ]
                    )
                    continue
                seen_calls |= keys
                repeats = 0
                from aya.tools.runtime import telegram_control_context

                with telegram_control_context(
                    chat_id=owner_id, is_owner=True
                ):
                    calls = await _execute_tool_calls(tool_registry, tool_calls)
                output = "\n".join(item.get("content", "") for item in calls)
                messages.extend(
                    [
                        {"role": "assistant", "content": trimmed},
                        {"role": "user", "content": f"[Result]\n{output}"},
                    ]
                )
                continue
            if trimmed.startswith(("<tool", "<function", "<toolcall")):
                break
            if looks_like_tool_call(trimmed):
                break
            if trimmed.casefold() in queued_texts:
                break
            queue = getattr(app.state, "proactive_messages", None)
            if queue is not None and queued_count < 3:
                queue.append(
                    {
                        "text": trimmed,
                        "channel": "tg",
                        "chat_id": owner_id,
                        "source": "proactive",
                        "created_at": time.time(),
                    }
                )
                queued_count += 1
            queued_texts.add(trimmed.casefold())
            if not agent or queued_count >= 3:
                break
        app.state.last_proactive = now
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Proactive loop failed: %s", exc, exc_info=True)
        app.state.last_proactive = now


async def _maybe_fire_timers(app: Any) -> None:
    """Deliver timers whose moment has come into the proactive queue."""
    try:
        from aya.core.timers import get_default_timer_store

        store = get_default_timer_store()
        due = store.due()
        if not due:
            return
        queue = getattr(app.state, "proactive_messages", None)
        fired: list[str] = []
        for timer in due:
            fired.append(timer.id)
            if queue is not None:
                queue.append(
                    {
                        "text": timer.text,
                        "channel": "tg",
                        "chat_id": int(timer.chat_id),
                        "source": "timer",
                        "created_at": time.time(),
                    }
                )
            else:
                LOGGER.warning("Timer %s fired but no proactive queue exists", timer.id)
        for timer_id in fired:
            store.remove(timer_id)
        LOGGER.info("Fired %d timer(s): %s", len(fired), ", ".join(fired))
    except Exception as exc:  # noqa: BLE001 - timers must never kill the loop
        LOGGER.warning("Timer dispatch failed: %s", exc)


async def _background_loop(app: Any) -> None:
    next_telegram_check = 0.0
    while True:
        try:
            await asyncio.sleep(10)
            now = time.time()
            await _maybe_fire_timers(app)
            config = getattr(app.state, "config", None)
            tg_cfg = config.get_nested("telegram", default={}) if config else {}
            interval = max(10.0, float((tg_cfg or {}).get("proactive_interval_seconds", 300)))
            tg_proactive = bool((tg_cfg or {}).get("proactive_enabled", False))
            control = getattr(app.state, "telegram_control", None)
            if control is not None:
                tg_proactive = (
                    control.proactive_enabled(tg_proactive)
                    and not control.is_muted()
                    and not (callable(getattr(control, "is_sleeping", None)) and control.is_sleeping())
                )
            elif is_remote_telegram():
                st_code, st = await remote_request_async("GET", "/internal/status", timeout=5.0)
                if st_code < 400:
                    tg_proactive = (
                        bool(st.get("proactive_enabled", tg_proactive))
                        and not bool(st.get("muted"))
                        and not bool(st.get("sleeping"))
                    )
            if tg_proactive and now >= next_telegram_check:
                next_telegram_check = now + min(10.0, interval)
                await _maybe_proactive_telegram_chats(app)

            memory_cfg = _proactive_config(app)
            if memory_cfg["agent_mode"]:
                await _maybe_proactive(app)
            if memory_cfg["enabled"]:
                await _maybe_consolidate_memory(app)
            if (
                memory_cfg["enabled"]
                and now - app.state.last_memory_flush
                >= memory_cfg["memory_flush_minutes"] * 60
            ):
                _flush_memory_to_history(app)
                app.state.last_memory_flush = now
                expired = [
                    key
                    for key, (_, ts) in list(_DIARY_CACHE.items())
                    if now - ts >= _DIARY_CACHE_TTL
                ]
                for key in expired:
                    _DIARY_CACHE.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Background loop error: %s", exc)


async def _maybe_proactive_telegram_chats(app: Any) -> None:
    """Ask 9Router whether Aya wants to message each quiet private chat."""
    config = getattr(app.state, "config", None)
    if not config:
        return
    telegram_cfg = config.get_nested("telegram", default={}) or {}
    default_enabled = bool(telegram_cfg.get("proactive_enabled", False))
    control = getattr(app.state, "telegram_control", None)
    if control is not None:
        if (
            control.is_muted()
            or (callable(getattr(control, "is_sleeping", None)) and control.is_sleeping())
            or not control.proactive_enabled(default_enabled)
        ):
            return
    elif not default_enabled:
        return
    if not bool(getattr(app.state, "telegram_proactive_available", False)):
        return
    if not _proactive_config(app)["enabled"]:
        return
    pause_file = _DATA_DIR / "working" / "proactive_pause.json"
    try:
        if time.time() < float(
            json.loads(pause_file.read_text(encoding="utf-8")).get("paused_until", 0)
        ):
            return
    except Exception:  # noqa: BLE001
        pass

    min_gap_seconds = max(
        60.0, float(telegram_cfg.get("proactive_min_gap_minutes", 90.0)) * 60.0
    )
    daily_limit = max(1, int(telegram_cfg.get("proactive_daily_limit", 6)))
    store = getattr(app.state, "telegram_chat_store", None)
    remote_chats: list[dict[str, Any]] | None = None
    if store is None and is_remote_telegram():
        st_code, cand = await remote_request_async(
            "GET", "/internal/proactive_candidates", timeout=10.0
        )
        if st_code >= 400:
            return
        if cand.get("muted") or cand.get("sleeping") or not cand.get("proactive_enabled", default_enabled):
            return
        remote_chats = list(cand.get("chats") or [])
    elif store is None:
        try:
            from aya.telegram.chat_store import DEFAULT_CHAT_STORE, TelegramChatStore

            store = TelegramChatStore(DEFAULT_CHAT_STORE)
            app.state.telegram_chat_store = store
        except ImportError:
            return
    client = getattr(app.state, "router_client", None)
    if client is None:
        return

    agent_mode = _proactive_config(app)["agent_mode"]
    prompt_path = Path(__file__).parent.parent / "telegram" / "prompts" / "proactive_want.md"
    try:
        want_instruction = prompt_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        LOGGER.error("Telegram proactive prompt unavailable: %s", exc)
        return
    if agent_mode:
        want_instruction = (
            "Aya agent mode for this private Telegram chat. Plan with explicit "
            "if/else branches: run the tools that belong to now, and use "
            "aya_timer for any step that belongs to a later moment instead of "
            "looping. Chain any allowed tools and send messages to this chat, "
            "owner, or other chats. After each action decide the next branch. "
            "Output [wait] to pause or [stop] to end."
        )

    chat_iter = remote_chats if remote_chats is not None else store.list_private_chats()
    for chat in chat_iter:
        chat_id = int(chat.get("chat_id", 0) or 0)
        if not chat_id or chat_id == 777000 or chat.get("type") != "private":
            continue
        if control is not None and not control.is_owner(chat_id):
            peer_uid = int(chat.get("user_id") or chat_id)
            peer_uname = str(chat.get("username") or "")
            allowed_fn = getattr(control, "is_allowed", None)
            if callable(allowed_fn) and not allowed_fn(peer_uid, peer_uname):
                continue
        messages = [item for item in chat.get("messages", []) if isinstance(item, dict)]
        if not messages:
            continue
        # Aya may start or continue a dialogue on her own; the last turn does not
        # have to be an unanswered user message. Rate limits below still apply.
        now = time.time()
        last_interaction = float(chat.get("last_interaction_at", 0) or 0)
        if not last_interaction:
            stamps = [
                float(item.get("at") or 0) for item in messages
                if float(item.get("at") or 0) > 0
            ]
            last_interaction = max(stamps) if stamps else 0.0
        if not last_interaction:
            continue
        proactive_today = sum(
            1
            for item in messages
            if item.get("direction") == "outbound"
            and item.get("proactive")
            and float(item.get("at") or 0) >= now - 86400.0
        )
        if proactive_today >= daily_limit:
            continue
        quiet_hours = max(0.0, (now - last_interaction) / 3600.0)
        idle_seconds = max(300.0, float(_proactive_config(app)["idle_minutes"]) * 60)
        if quiet_hours * 3600 < idle_seconds:
            continue
        last_proactive = float(chat.get("last_proactive_at", 0) or 0)
        if last_proactive and now - last_proactive < min_gap_seconds:
            continue
        if float(chat.get("proactive_backoff_until", 0) or 0) > now:
            continue
        interval = max(60.0, float(telegram_cfg.get("proactive_interval_seconds", 300)))
        last_attempt = float(chat.get("last_proactive_attempt_at", 0) or 0)
        if last_attempt and now - last_attempt < interval:
            continue
        if last_attempt and last_interaction <= last_attempt and now - last_attempt < min_gap_seconds:
            continue

        try:
            if store is not None:
                store.note_proactive_attempt(chat_id, timestamp=now)
            elif is_remote_telegram():
                await remote_request_async(
                    "POST",
                    "/internal/proactive_attempt",
                    payload={"chat_id": chat_id, "timestamp": now},
                    timeout=5.0,
                )
            local_now = _prague_now()
            time_of_day = (
                "night" if local_now.hour < 6 else "morning" if local_now.hour < 12
                else "afternoon" if local_now.hour < 18 else "evening"
            )
            if store is not None:
                history_messages = instant_memory_messages(
                    store,
                    chat_id,
                    save=False,
                    config_mgr=getattr(app.state, "config", None),
                )
            elif is_remote_telegram():
                st_code, im_data = await remote_request_async(
                    "GET", f"/internal/instant_messages/{chat_id}", timeout=5.0
                )
                history_messages = (im_data.get("messages") or []) if st_code < 400 else []
            else:
                history_messages = []
            recent_text = (
                "\n".join(
                    f"{'Aya' if item.get('direction') == 'outbound' else 'Them'}: "
                    f"{str(item.get('text') or '[media]')[:400]}"
                    for item in messages[-6:]
                )
                or "(No recent message text is available.)"
            )
            from aya.core.state import StateManager

            mood = StateManager.get_instance().get()
            last_msg_text = str(messages[-1].get("text") or "")[:120]
            system_prompt = await _build_system_prompt_for_request(
                app,
                last_msg_text,
                context_id=f"telegram:{chat_id}",
                source="telegram",
                include_tool_docs=False,
            )
            decision_messages = [
                {
                    "role": "system",
                    "content": want_instruction + "\n\n" + system_prompt,
                }
            ]
            # Chat memory travels as ordinary OpenAI role messages.
            decision_messages.extend(history_messages)
            context_lines = [
                f"Private chat: {chat.get('name') or 'Telegram contact'}",
                f"Local time: {local_now.strftime('%Y-%m-%d %H:%M')} Europe/Prague ({time_of_day})",
                f"Quiet hours: {quiet_hours:.1f}",
            ]
            if not history_messages:
                context_lines.append(f"Recent conversation:\n{recent_text}")
            context_lines.append(
                "Mood: "
                + json.dumps(mood.emotional_state, ensure_ascii=False, separators=(",", ":"))
            )
            decision_messages.append(
                {"role": "user", "content": "\n".join(context_lines)}
            )
            tool_registry = getattr(app.state, "tool_registry", None)
            model_router = getattr(app.state, "model_router", None)
            max_steps = (
                _proactive_config(app)["agent_max_steps"] if agent_mode else 5
            )
            loop_model = (
                model_router.control_model()
                if model_router is not None and agent_mode
                else (
                    model_router.select(last_msg_text, source="telegram")
                    if model_router is not None
                    else None
                )
            )
            loop_deadline = time.time() + 90.0
            seen_calls: set[str] = set()
            repeats: int = 0
            queued_texts: set[str] = set()
            queued_count: int = 0
            for _step in range(max_steps):
                if time.time() >= loop_deadline:
                    LOGGER.info("Telegram proactive loop hit its time budget")
                    break
                decision_messages = _trim_messages(decision_messages)
                if loop_model:
                    result = await client.chat(
                        messages=decision_messages, model=loop_model
                    )
                else:
                    result = await client.chat(messages=decision_messages)
                text = str(
                    result.get("choices", [{}])[0].get("message", {}).get("content", "")
                    or ""
                ).strip()
                if result.get("error") or not text:
                    break
                if text.lower().startswith(("[no_reply]", "[stop]", "[wait]")):
                    break
                calls = parse_tool_calls(text)
                if calls:
                    calls = _dedupe_tool_calls(calls)
                    if tool_registry is None:
                        break
                    names = [
                        str(call.get("name") or "").strip().lower()
                        for call in calls
                    ]
                    if not agent_mode and any(
                        name not in _TELEGRAM_PROACTIVE_TOOL_NAMES for name in names
                    ):
                        decision_messages.extend(
                            [
                                {"role": "assistant", "content": text},
                                {
                                    "role": "user",
                                    "content": (
                                        "[Note] Those tools are not allowed for this "
                                        f"chat. Allowed: {', '.join(sorted(_TELEGRAM_PROACTIVE_TOOL_NAMES))}."
                                    ),
                                },
                            ]
                        )
                        continue
                    blocked = [
                        name
                        for name in names
                        if not _telegram_tool_is_allowed(
                            app, name, chat_id, proactive=True
                        )
                    ]
                    if blocked:
                        LOGGER.warning(
                            "Blocked proactive tool call(s) %s for chat %s",
                            ", ".join(blocked),
                            chat_id,
                        )
                        decision_messages.extend(
                            [
                                {"role": "assistant", "content": text},
                                {
                                    "role": "user",
                                    "content": (
                                        "[Note] These tools are unavailable while I act "
                                        f"on my own: {', '.join(sorted(blocked))}. "
                                        "Ask me directly if you want them used."
                                    ),
                                },
                            ]
                        )
                        continue
                    keys = {_tool_key(call) for call in calls}
                    if keys and keys <= seen_calls:
                        repeats += 1
                        if repeats >= 2:
                            LOGGER.info(
                                "Telegram proactive loop repeated the same tool call; stopping"
                            )
                            break
                        decision_messages.extend(
                            [
                                {"role": "assistant", "content": text},
                                {
                                    "role": "user",
                                    "content": (
                                        "[Note] You already ran that exact tool call. "
                                        "Use its result, try a different call, or reply "
                                        "with plain text."
                                    ),
                                },
                            ]
                        )
                        continue
                    seen_calls |= keys
                    repeats = 0
                    from aya.tools.runtime import telegram_control_context

                    with telegram_control_context(
                        chat_id=chat_id,
                        is_owner=bool(control is not None and control.is_owner(chat_id)),
                    ):
                        tool_results = await _execute_tool_calls(tool_registry, calls)
                    output = "\n".join(item.get("content", "") for item in tool_results)
                    decision_messages.extend(
                        [
                            {"role": "assistant", "content": text},
                            {"role": "user", "content": f"[Tool result]\n{output}"},
                        ]
                    )
                    continue
                if text.startswith(("<tool", "<function", "<toolcall")) or looks_like_tool_call(text):
                    break
                if text.casefold() in queued_texts:
                    break
                queue = getattr(app.state, "proactive_messages", None)
                if queue is not None and queued_count < 3:
                    queue.append(
                        {
                            "text": text,
                            "channel": "tg",
                            "chat_id": chat_id,
                            "source": "proactive",
                            "created_at": now,
                        }
                    )
                    queued_count += 1
                queued_texts.add(text.casefold())
                if not agent_mode or queued_count >= 3:
                    break
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Telegram want decision failed for chat %s: %s", chat_id, exc)


__all__ = [
    "_background_loop",
    "_dedupe_tool_calls",
    "_execute_tool_calls",
    "_trim_messages",
]
