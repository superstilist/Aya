"""OpenAI-compatible chat routes backed by the single native 9Router API."""

from __future__ import annotations

import re

from aya.api.shared import (
    Any,
    FastAPI,
    JSONResponse,
    LOGGER,
    Request,
    StreamingResponse,
    json,
    looks_like_tool_call,
    parse_tool_calls,
    time,
)
from aya.api.prompt_helpers import (
    _build_system_prompt_for_request,
    _inject_system_prompt,
    _is_telegram_owner,
    _TELEGRAM_PUBLIC_TOOLS,
)
from aya.api.helpers import (
    _collect_chunk_text,
    _dialogue_message_text,
    _dedupe_tool_calls,
    _execute_tool_calls,
    _tool_key,
    _trim_messages,
    _telegram_tool_is_allowed,
    MEDIA_DELIVERY_TOOLS,
    media_intent_nudge,
    wants_media,
)
from aya.api.history import build_current_memory, insert_history

_TELEGRAM_DIRECT_VOICE = re.compile(
    r"\b(voice|voice message|voice note|audio message|say it out loud|record voice|record a voice)\b"
    r"|\b(голосове|голосову|голосом|запиши голосове|скажи голосом)\b",
    re.IGNORECASE,
)
_TELEGRAM_DIRECT_IMAGE = re.compile(
    r"\b(generate|draw|create|make|render)\b.*\b(image|picture|photo|art|illustration)\b"
    r"|\b(намалюй|згенеруй|створи)\b.*\b(картинк[аиу]|зображення|фото|арт)\b",
    re.IGNORECASE,
)
_TELEGRAM_DIRECT_CALL = re.compile(
    r"\b(call me|ring me|start a call|voice call)\b"
    r"|\b(подзвони|позвони|набери)\b(?!\s+дзвін)",
    re.IGNORECASE,
)
_TELEGRAM_DIRECT_HANGUP = re.compile(
    r"\b(end (the )?call|hang up|hangup|stop the call|drop the call)\b"
    # скинь/скінь and заверши are spelled with both Russian и and Ukrainian і
    # in real messages; accept either.
    r"|\b(скинь|скінь|заверши|заверші|кінець)\b[\s\w]*\bдзвін\w*",
    re.IGNORECASE,
)
# "call Sasha", "подзвони Саші" — a target is named, so the fallback must not
# dial the sender. Only the "call me" forms may dial the current chat.
_TELEGRAM_CALL_SELF = re.compile(
    r"\b(call me|ring me)\b|\b(мені|мене|me)\b",
    re.IGNORECASE,
)


def _observe_contact_request(
    source: str, context_id: str | None, user_text: str
) -> tuple[int, str]:
    """Stage raw user text; return its actor and unforgeable turn reference."""
    if source != "telegram" or not context_id:
        return 0, ""
    try:
        actor_chat_id = int(str(context_id).partition(":")[2])
    except (TypeError, ValueError):
        return 0, ""
    if not actor_chat_id:
        return 0, ""
    try:
        from aya.telegram_bridge import is_remote_telegram, remote_request_sync

        if is_remote_telegram():
            status, data = remote_request_sync(
                "POST",
                "/internal/observe",
                payload={"chat_id": actor_chat_id, "text": user_text},
                timeout=2.0,
            )
            return actor_chat_id, str(data.get("reference_id") or "") if status < 400 else ""
        from aya.telegram.alias_learning import observe_request

        reference = observe_request(actor_chat_id, user_text)
        return actor_chat_id, str((reference or {}).get("reference_id") or "")
    except Exception as exc:  # noqa: BLE001 - optional memory enrichment
        LOGGER.debug("Could not stage contact nickname: %s", exc)
        return actor_chat_id, ""


def _remember_nickname(wmm, user_nickname: Any) -> None:
    if not user_nickname:
        return
    current = wmm.get()
    if not current.user_nickname:
        wmm.set_nickname(user_nickname)
        wmm.update(known_nicknames=[user_nickname])
    elif current.user_nickname != user_nickname:
        known = list(current.known_nicknames or [])
        if user_nickname not in known:
            known.append(user_nickname)
        wmm.update(known_nicknames=known)


def _allowed_tools(app: FastAPI, source: str, context_id: str | None) -> Any:
    """Expose all tools to owner; only search, time, and weather to other Telegram chats."""
    registry = getattr(app.state, "tool_registry", None)
    if registry is None or _is_telegram_owner(app, source, context_id):
        return registry
    from aya.tools.runtime import ToolRegistry

    limited = ToolRegistry()
    for name in _TELEGRAM_PUBLIC_TOOLS:
        tool = registry.get(name)
        if tool is not None:
            limited.register(tool)
    return limited


from aya.api.auth import expected_api_key as _expected_api_key
from aya.api.auth import is_authorized as _authorized
from aya.api.auth import require_auth


def _generation_options(body: dict[str, Any]) -> dict[str, Any]:
    """Pass through supported OpenAI generation controls with basic validation."""
    options: dict[str, Any] = {}
    for key, maximum in (("temperature", 2.0), ("top_p", 1.0)):
        value = body.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            number = float(value)
            if 0.0 <= number <= maximum:
                options[key] = number
    value = body.get("max_tokens", body.get("max_completion_tokens"))
    if value is not None:
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            options["max_tokens"] = min(value, 32768)
    return options


def _unconfirmed_deletions(
    messages: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    chat: dict[str, Any] | None = None,
) -> list[str]:
    destructive = [
        call for call in calls
        if call.get("name") in {"diary_delete", "file_delete", "env_delete"}
    ]
    if not destructive:
        return []
    user_indexes = [
        index
        for index, message in enumerate(messages)
        if isinstance(message, dict) and message.get("role") == "user"
    ]
    if not user_indexes:
        return ["(missing target)" for _ in destructive]
    latest_user_index = user_indexes[-1]
    last_user_text = _dialogue_message_text(messages[latest_user_index]).strip().casefold()
    explicit = any(
        re.search(rf"\b{phrase}\b", last_user_text)
        for phrase in ("confirm", "confirmed", "yes delete", "delete it", "go ahead")
    )
    if not explicit:
        return [
            str(call.get("arguments", {}).get("entry_id" if call.get("name") == "diary_delete" else "path") or "(missing target)")
            for call in destructive
        ]
    targets: list[str] = []
    recent = [
        item
        for item in (chat or {}).get("messages", [])
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ][-8:]
    prior_asked: set[str] = set()
    for index, item in enumerate(recent):
        if (
            item.get("direction") == "outbound"
            and "confirm" in str(item.get("text") or "").casefold()
            and index + 1 < len(recent)
            and recent[index + 1].get("direction") == "inbound"
        ):
            prior_asked.update(
                target.casefold()
                for target in re.findall(r"(?:diary_delete|file_delete):\s*([^,.;]+)", str(item.get("text") or ""), re.IGNORECASE)
            )
    for call in destructive:
        key = "entry_id" if call.get("name") == "diary_delete" else "path"
        target = str(call.get("arguments", {}).get(key) or "").strip()
        target_folded = target.casefold()
        prior_confirmation = bool(target_folded and target_folded in prior_asked)
        if not target or target_folded not in last_user_text or not prior_confirmation:
            targets.append(target or "(missing target)")
    return targets


def register(app: FastAPI) -> None:
    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        if unauthorized := require_auth(request):
            return unauthorized
        body = await request.json()
        from aya.core.working_memory import WorkingMemoryManager

        wmm = WorkingMemoryManager.get_instance()
        _remember_nickname(wmm, body.get("user"))
        context_id = str(body.get("context_id") or "").strip() or None
        source = str(body.get("source") or "")
        app.state.last_activity = time.time()

        user_text = ""
        for msg in reversed(body.get("messages") or []):
            if isinstance(msg, dict) and msg.get("role") == "user":
                user_text = _dialogue_message_text(msg)
                break
        if user_text and source != "telegram":
            wmm.update_recent_context(
                "user", user_text, source=source or "other", context_id=context_id
            )
        actor_chat_id, contact_reference_id = _observe_contact_request(
            source, context_id, user_text
        )

        system_prompt = await _build_system_prompt_for_request(
            app, user_text, context_id, source
        )
        _inject_system_prompt(app, body, system_prompt)

        body["messages"] = insert_history(
            body.get("messages") or [],
            build_current_memory(
                app,
                context_id=context_id,
                source=source,
                current_text=user_text,
                include_timestamps=True,
            ),
        )

        client = app.state.router_client
        model_router = getattr(app.state, "model_router", None)
        tool_registry = _allowed_tools(app, source, context_id)
        generation_options = _generation_options(body)
        result: dict[str, Any] = {"error": "no response", "status": 502}
        max_agent_steps = 6
        try:
            proactive_cfg = (
                app.state.config.get_nested("proactive", default={}) or {}
            )
            if bool(proactive_cfg.get("agent_mode", False)):
                max_agent_steps = max(
                    1, int(proactive_cfg.get("agent_max_steps", 50))
                )
        except Exception:  # noqa: BLE001
            pass
        loop_deadline = time.time() + 90.0
        seen_calls: set[str] = set()
        repeats = 0
        wants_media_request = wants_media(user_text)
        media_sent = False
        media_nudges = 0
        format_retries = 0
        try:
            _chat_part = str(context_id or "").partition(":")[2]
            control_chat_id = int(_chat_part) if _chat_part.isdigit() else 0
        except ValueError:
            control_chat_id = 0
        control_is_owner = (
            _is_telegram_owner(app, source, context_id) if source == "telegram" else True
        )
        for _ in range(max_agent_steps):
            if time.time() >= loop_deadline:
                LOGGER.info("Chat agent loop hit its time budget")
                break
            body["messages"] = _trim_messages(body.get("messages", []))
            chat_kwargs = dict(generation_options)
            if model_router is not None:
                result = await model_router.chat(
                    client,
                    body.get("messages", []),
                    query=user_text,
                    source=source,
                    explicit=body.get("model") or None,
                    **chat_kwargs,
                )
            else:
                result = await client.chat(
                    messages=body.get("messages", []),
                    model=body.get("model") or None,
                    **chat_kwargs,
                )
            aya_text = (
                result.get("choices", [{}])[0].get("message", {}).get("content", "")
            )
            parsed_calls = parse_tool_calls(aya_text) if aya_text else None
            calls = _dedupe_tool_calls(parsed_calls) if parsed_calls else None
            if not calls or tool_registry is None or result.get("error"):
                if (
                    not calls
                    and tool_registry is not None
                    and not result.get("error")
                    and format_retries < 1
                    and looks_like_tool_call(aya_text)
                ):
                    format_retries += 1
                    messages = list(body.get("messages", []))
                    messages.append({"role": "assistant", "content": aya_text})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "[Tool call format error] Could not parse that tool tag. "
                                'Call one tool directly as <tool_name arg="value"/> or '
                                '<tool name="tool_name"><args>{"key":"value"}</args></tool>.'
                            ),
                        }
                    )
                    body["messages"] = messages
                    continue
                if (
                    wants_media_request
                    and not media_sent
                    and media_nudges < 1
                    and tool_registry is not None
                    and not result.get("error")
                    and str(aya_text or "").strip()
                ):
                    media_nudges += 1
                    messages = list(body.get("messages", []))
                    messages.append({"role": "assistant", "content": aya_text})
                    messages.append({"role": "user", "content": media_intent_nudge()})
                    body["messages"] = messages
                    continue
                break
            if any(
                tool_registry.get(str(call.get("name") or "")) is None for call in calls
            ):
                result["choices"][0]["message"]["content"] = (
                    "I can't run that tool in this Telegram chat."
                    if source == "telegram"
                    else "Requested tool is unavailable."
                )
                break
            if source == "telegram" and not _is_telegram_owner(app, source, context_id):
                rejected = [
                    str(call.get("name") or "")
                    for call in calls
                    if str(call.get("name") or "") not in _TELEGRAM_PUBLIC_TOOLS
                ]
                if rejected:
                    result["choices"][0]["message"]["content"] = (
                        "I can't run that tool in this Telegram chat."
                    )
                    break
            chat = None
            if source == "telegram" and context_id:
                store = getattr(app.state, "telegram_chat_store", None)
                try:
                    chat = store.get(int(context_id.partition(":")[2])) if store else None
                except (TypeError, ValueError):
                    chat = None
            unconfirmed_targets = _unconfirmed_deletions(
                body.get("messages", []), calls, chat
            )
            if unconfirmed_targets:
                result["choices"][0]["message"]["content"] = (
                    "Confirm exact deletion target in a separate message before deletion: "
                    + ", ".join(unconfirmed_targets)
                    + "."
                )
                break
            keys = {_tool_key(call) for call in calls}
            if keys and keys <= seen_calls:
                repeats += 1
                if repeats >= 2:
                    LOGGER.info("Chat agent loop repeated the same tool call; stopping")
                    result["choices"][0]["message"]["content"] = ""
                    break
                messages = list(body.get("messages", []))
                messages.append({"role": "assistant", "content": aya_text})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Note] You already ran that exact tool call. Use its "
                            "result, try a different call, or reply with plain text."
                        ),
                    }
                )
                body["messages"] = messages
                continue
            seen_calls |= keys
            repeats = 0
            if any(
                str(call.get("name") or "") in MEDIA_DELIVERY_TOOLS for call in calls
            ):
                media_sent = True
            from aya.tools.runtime import telegram_control_context

            with telegram_control_context(
                chat_id=control_chat_id,
                is_owner=control_is_owner,
                contact_reference_id=contact_reference_id if control_chat_id else "",
            ):
                tool_results = await _execute_tool_calls(tool_registry, calls)
            messages = list(body.get("messages", []))
            messages.append({"role": "assistant", "content": aya_text})
            messages.append(
                {
                    "role": "user",
                    "content": "[Tool results]\n"
                    + "\n\n".join(item.get("content", "") for item in tool_results),
                }
            )
            body["messages"] = messages

        if result.get("error"):
            return JSONResponse(result, status_code=result.get("status", 502))
        aya_text = result.get("choices", [{}])[0].get("message", {}).get("content", "")
        if aya_text and (parse_tool_calls(aya_text) or looks_like_tool_call(aya_text)):
            # Never leak a raw tool tag as chat text when the loop runs out.
            result["choices"][0]["message"]["content"] = ""
            aya_text = ""

        # If the user asked for a voice message, generated image, or call in Telegram
        # and the model replied with plain text without invoking the tool, execute it
        # directly so the user actually receives the voice note / image / call.
        if (
            source == "telegram"
            and tool_registry is not None
            and not result.get("error")
            and not media_sent
            and control_chat_id
            and user_text
        ):
            from aya.tools.runtime import telegram_control_context

            if _TELEGRAM_DIRECT_VOICE.search(user_text) and str(aya_text or "").strip():
                with telegram_control_context(
                    chat_id=control_chat_id, is_owner=control_is_owner
                ):
                    await _execute_tool_calls(
                        tool_registry,
                        [
                            {
                                "name": "voice_send",
                                "arguments": {
                                    "text": aya_text,
                                    "target": str(control_chat_id),
                                },
                            }
                        ],
                    )
            elif _TELEGRAM_DIRECT_IMAGE.search(user_text):
                with telegram_control_context(
                    chat_id=control_chat_id, is_owner=control_is_owner
                ):
                    await _execute_tool_calls(
                        tool_registry,
                        [
                            {
                                "name": "image_generate",
                                "arguments": {
                                    "prompt": user_text,
                                    "target": str(control_chat_id),
                                },
                            }
                        ],
                    )
            elif control_is_owner and _TELEGRAM_DIRECT_HANGUP.search(user_text):
                with telegram_control_context(
                    chat_id=control_chat_id, is_owner=control_is_owner
                ):
                    await _execute_tool_calls(
                        tool_registry,
                        [
                            {
                                "name": "telegram_call",
                                "arguments": {
                                    "op": "discard",
                                    "target": str(control_chat_id),
                                    "reason": "owner asked to hang up",
                                },
                            }
                        ],
                    )
            elif control_is_owner and _TELEGRAM_DIRECT_CALL.search(user_text):
                # Only auto-dial the current chat when the user asked for *me*
                # ("call me", "подзвони мені"). If they named somebody else
                # ("call Sasha"), let the model resolve the target instead of
                # ringing the sender by mistake.
                if _TELEGRAM_CALL_SELF.search(user_text):
                    with telegram_control_context(
                        chat_id=control_chat_id,
                        is_owner=control_is_owner,
                        contact_reference_id=contact_reference_id,
                    ):
                        direct_results = await _execute_tool_calls(
                            tool_registry,
                            [
                                {
                                    "name": "telegram_call",
                                    "arguments": {
                                        "op": "start",
                                        "target": str(control_chat_id),
                                    },
                                }
                            ],
                        )
                    if direct_results and "[Tool result]" in direct_results[0].get("content", ""):
                        try:
                            from aya.telegram_bridge import is_remote_telegram, remote_request_async

                            if is_remote_telegram():
                                await remote_request_async(
                                    "POST",
                                    "/internal/learn_call",
                                    payload={
                                        "target": str(control_chat_id),
                                        "chat_id": control_chat_id,
                                        "reference_id": contact_reference_id,
                                    },
                                    timeout=5.0,
                                )
                            else:
                                from aya.telegram.chat_store import get_default_chat_store

                                store = get_default_chat_store()
                                _learn_successful_call_target(
                                    str(control_chat_id), control_chat_id, store,
                                    reference_id=contact_reference_id,
                                )
                        except Exception as exc:  # noqa: BLE001
                            LOGGER.debug("Could not learn direct call contact: %s", exc)

        if aya_text and source != "telegram":
            wmm.update_recent_context(
                "assistant", aya_text, source=source or "other", context_id=context_id
            )
        return JSONResponse(result, status_code=result.get("status", 200))

    @app.post("/v1/chat/completions/stream")
    async def chat_completions_stream(request: Request) -> StreamingResponse:
        if unauthorized := require_auth(request):
            return unauthorized
        body = await request.json()
        from aya.core.working_memory import WorkingMemoryManager

        wmm = WorkingMemoryManager.get_instance()
        _remember_nickname(wmm, body.get("user"))
        context_id = str(body.get("context_id") or "").strip() or None
        source = str(body.get("source") or "")
        app.state.last_activity = time.time()

        user_text = ""
        for msg in reversed(body.get("messages") or []):
            if isinstance(msg, dict) and msg.get("role") == "user":
                user_text = _dialogue_message_text(msg)
                break
        if user_text:
            wmm.update_recent_context(
                "user", user_text, source=source or "other", context_id=context_id
            )
        actor_chat_id, contact_reference_id = _observe_contact_request(
            source, context_id, user_text
        )

        system_prompt = await _build_system_prompt_for_request(
            app,
            user_text,
            context_id,
            source,
            include_tool_docs=False,
        )
        _inject_system_prompt(app, body, system_prompt)

        body["messages"] = insert_history(
            body.get("messages") or [],
            build_current_memory(
                app,
                context_id=context_id,
                source=source,
                current_text=user_text,
                include_timestamps=True,
            ),
        )

        client = app.state.router_client
        model_router = getattr(app.state, "model_router", None)
        generation_options = _generation_options(body)
        stream_model = body.get("model") or None
        if stream_model is None and model_router is not None:
            stream_model = model_router.select(user_text, source=source)

        async def stream_response():
            collected: list[str] = []
            async for chunk in client.chat_stream(
                messages=body.get("messages", []),
                model=stream_model,
                **generation_options,
            ):
                _collect_chunk_text(chunk, collected)
                yield chunk
            final_text = "".join(collected)
            if final_text and source != "telegram":
                wmm.update_recent_context(
                    "assistant", final_text, source=source or "other", context_id=context_id
                )

        return StreamingResponse(
            stream_response(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
