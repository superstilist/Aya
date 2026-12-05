"""Bridge Telegram 1-on-1 calls (TDLib + ntgcalls) to Aya's Gemini Live voice session.

Besides audio plumbing the bridge is Aya's *call* runtime:

* every spoken turn is transcribed into ``data/telegram_calls.json`` and the
  matching chat, so a call is remembered exactly like text messages;
* the live model can call tools, so Aya herself can hang up (``end_call``) or
  dial somebody else (``call_contact``) without the owner touching the phone;
* the system prompt is assembled from the full Aya context (persona, state,
  working memory, relationship, diary, other chats and past calls), so she
  knows everything she knows in text while on the phone.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
import threading
import time
from typing import Any, Callable

from aya.media.voice_client import LiveCallSession

LOGGER = logging.getLogger("aya.telegram.call_bridge")

_FRAME_MS = 10  # ntgcalls expects 10 ms PCM16 frames
_IN_RATE = 16000  # Gemini Live input expects 16 kHz mono PCM16 (320 B / 10 ms)
_OUT_RATE = 24000  # Gemini Live output is 24 kHz mono PCM16 (480 B / 10 ms)
_OUT_FRAME_BYTES = _OUT_RATE * 2 * _FRAME_MS // 1000  # 480 bytes
_IN_BATCH_BYTES = 1920  # 60 ms @ 16 kHz mono

# Tools the live voice model may call mid-call. Gemini Live wants SCREAMING
# types in ``parameters``; an empty object means "no arguments".
LIVE_CALL_TOOLS: list[dict[str, Any]] = [
    {
        "functionDeclarations": [
            {
                "name": "end_call",
                "description": (
                    "Hang up the current Telegram voice call. Use it when the "
                    "conversation is over or the person asks you to hang up."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "reason": {
                            "type": "STRING",
                            "description": "Short private note about why you hung up.",
                        }
                    },
                },
            },
            {
                "name": "call_contact",
                "description": (
                    "Hang up and immediately dial another Telegram contact. "
                    "Use it when someone asks you to call a person."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "target": {
                            "type": "STRING",
                            "description": "Contact name, @username, or chat id.",
                        }
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "send_message",
                "description": (
                    "Send a Telegram text message to somebody while staying on "
                    "the call. Use it when the caller asks you to text a person."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "target": {
                            "type": "STRING",
                            "description": "Contact name, @username, chat id, or 'owner'.",
                        },
                        "text": {
                            "type": "STRING",
                            "description": "The message to send.",
                        },
                    },
                    "required": ["target", "text"],
                },
            },
            {
                "name": "remember_about_contact",
                "description": (
                    "Save a durable fact about the person you are talking to "
                    "into your diary so you remember it later."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "note": {
                            "type": "STRING",
                            "description": "The fact to remember, in one sentence.",
                        }
                    },
                    "required": ["note"],
                },
            },
            {
                "name": "search_memory",
                "description": (
                    "Search your long-term memory (diary) mid-call when you need "
                    "to recall something you cannot remember right now."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {
                            "type": "STRING",
                            "description": "What to look up.",
                        }
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "lookup_contact",
                "description": (
                    "List or find Telegram contacts you can call or message. "
                    "Use it when the caller names somebody you are not sure about."
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "query": {
                            "type": "STRING",
                            "description": "Name or @username to search for.",
                        }
                    },
                },
            },
        ]
    }
]

# Process-wide bridge so tools (telegram_call) can reach the live call runtime.
_DEFAULT_BRIDGE: "TelegramCallBridge | None" = None
_DEFAULT_BRIDGE_LOCK = threading.RLock()


def get_default_bridge() -> "TelegramCallBridge | None":
    """Return the bridge that currently owns the Telegram call runtime."""
    with _DEFAULT_BRIDGE_LOCK:
        return _DEFAULT_BRIDGE


def set_default_bridge(bridge: "TelegramCallBridge | None") -> None:
    """Register (or clear) the process-wide call bridge."""
    global _DEFAULT_BRIDGE
    with _DEFAULT_BRIDGE_LOCK:
        _DEFAULT_BRIDGE = bridge


def _persona_instruction(base_instruction: str = "") -> str:
    """Resolve Aya's base persona the same way the text brain does."""
    if base_instruction.strip():
        return base_instruction.strip()
    try:
        from aya.api.prompt_helpers import _resolve_system_prompt
        from aya.core.config.manager import ConfigManager

        return _resolve_system_prompt(ConfigManager()).strip()
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Could not load base system prompt for call: %s", exc)
        return ""


def _state_block() -> str:
    try:
        from aya.core.state import StateManager

        st = StateManager.get_instance().get()
        return (
            "<aya_state>"
            + json.dumps(
                {
                    "emotional_state": st.emotional_state,
                    "physical_state": st.physical_state,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "</aya_state>"
        )
    except Exception:  # noqa: BLE001
        return ""


def _working_memory_block() -> str:
    try:
        from aya.core.working_memory import WorkingMemoryManager

        wm = WorkingMemoryManager.get_instance().get()
        payload: dict[str, Any] = {}
        if wm.user_nickname:
            payload["user_nickname"] = wm.user_nickname
        if wm.tasks:
            payload["tasks"] = wm.tasks
        if wm.current_goals:
            payload["current_goals"] = wm.current_goals
        if wm.user_location:
            payload["user_location"] = wm.user_location
        if not payload:
            return ""
        return (
            "<working_memory>"
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            + "</working_memory>"
        )
    except Exception:  # noqa: BLE001
        return ""


def _relationship_block(user_id: int) -> str:
    try:
        from aya.telegram.relationships import get_default_relationship_store

        return get_default_relationship_store().render_context(user_id) or ""
    except Exception:  # noqa: BLE001
        return ""


def _contact_name(user_id: int) -> str:
    try:
        from aya.telegram.chat_store import get_default_chat_store

        chat = get_default_chat_store().get(user_id) or {}
        return str(chat.get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


def _other_chats_block(user_id: int, limit: int = 5) -> str:
    """Newest line from every *other* private chat: Aya knows all her chats."""
    try:
        from aya.telegram.chat_store import get_default_chat_store

        chats = get_default_chat_store().list_private_chats() or []
    except Exception:  # noqa: BLE001
        return ""
    lines: list[str] = []
    for chat in chats:
        try:
            chat_id = int(chat.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id or chat_id in {int(user_id), 777000}:
            continue
        texts = [
            str(item.get("text") or "").strip()
            for item in (chat.get("messages") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if not texts:
            continue
        name = str(chat.get("name") or f"chat {chat_id}")
        lines.append(f"- {name}: {texts[-1][:200]}")
    if not lines:
        return ""
    return "<other_chats>\n" + "\n".join(lines[-max(1, limit) :]) + "\n</other_chats>"


def _past_calls_block(user_id: int, limit: int = 3) -> str:
    """Recent calls with this person (and the newest overall) as short notes."""
    try:
        from aya.telegram.call_history import get_default_call_history

        store = get_default_call_history()
        rows = [
            row
            for row in store.recent(limit=40)
            if int(row.get("user_id") or 0) == int(user_id)
            and float(row.get("ended_at") or 0)
        ][-max(1, limit) :]
    except Exception:  # noqa: BLE001
        return ""
    if not rows:
        return ""
    lines: list[str] = []
    for row in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(row.get("started_at") or 0)))
        minutes = int(float(row.get("duration") or 0) // 60)
        seconds = int(float(row.get("duration") or 0) % 60)
        direction = "я телефонувала" if row.get("direction") == "out" else "мені телефонували"
        summary = str(row.get("summary") or "").strip()
        if not summary:
            spoken = [
                f"{'Aya' if turn.get('role') == 'aya' else 'user'}: {str(turn.get('text') or '')[:160]}"
                for turn in (row.get("turns") or [])[-6:]
                if isinstance(turn, dict) and str(turn.get("text") or "").strip()
            ]
            summary = " / ".join(spoken)
        line = f"- {when} ({minutes}хв {seconds}с, {direction})"
        if summary:
            line += f": {summary[:400]}"
        lines.append(line)
    return "<past_calls>\n" + "\n".join(lines) + "\n</past_calls>"


def _chat_history_turns(user_id: int, limit: int = 16) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    try:
        from aya.telegram.chat_store import get_default_chat_store

        chat = get_default_chat_store().get(user_id) or {}
        messages = list(chat.get("messages") or [])[-max(1, limit) :]
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            text = str(msg.get("text") or "").strip()
            if not text:
                continue
            role = "model" if msg.get("direction") == "outbound" else "user"
            if turns and turns[-1]["role"] == role:
                turns[-1]["parts"][0]["text"] += "\n" + text
            else:
                turns.append({"role": role, "parts": [{"text": text}]})
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Could not load chat history for call: %s", exc)
    return turns


def _diary_engine_if_ready() -> Any | None:
    """Return the already-configured diary engine, never building a new one.

    A call must not spin up Qdrant/embeddings on its own: when the API process
    has not configured the engine yet, the call simply runs without long-term
    memory instead of blocking on network setup.
    """
    try:
        from aya.memory import diary as diary_module

        return getattr(diary_module, "_DEFAULT_ENGINE", None)
    except Exception:  # noqa: BLE001
        return None


async def _diary_block(query: str) -> str:
    """Long-term memory lookup for the call, mirroring the text brain."""
    engine = _diary_engine_if_ready()
    if engine is None:
        return ""
    try:
        context = await engine.get_context(
            query,
            top_k=3,
            threshold=0.30,
            similarity_threshold=0.65,
            max_block_chars=600,
            max_total_chars=1600,
        )
        return str(context or "").strip()
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("Diary lookup for call failed: %s", exc)
        return ""


def _call_rules() -> str:
    return (
        "LIVE VOICE CALL RULES:\n"
        "- You are currently on a live voice call on Telegram.\n"
        "- Speak in Ukrainian (українською мовою) by default, matching the user's language if they switch.\n"
        "- Keep spoken replies natural, warm, concise (1-3 sentences), without markdown, emojis, or XML tool tags.\n"
        "- Never say you are an AI assistant; speak as Aya.\n"
        "- You remember the whole chat with this person, your diary, your other chats and previous calls: use them.\n"
        "- On a call you can actually act, not just talk. Use these tools and never say you cannot:\n"
        "  * `end_call` — hang up when the conversation is over or you are asked to.\n"
        "  * `call_contact` — hang up and dial somebody else.\n"
        "  * `send_message` — text a person while staying on the call.\n"
        "  * `lookup_contact` — check which contacts you have before calling or texting.\n"
        "  * `search_memory` — look something up in your diary mid-call.\n"
        "  * `remember_about_contact` — keep a durable fact after the call.\n"
        "- If a tool is slow, tell the caller in one short sentence what you are doing.\n"
        "- Everything said on this call is saved and written to your diary, so you will remember it."
    )


def _build_call_context(
    user_id: int, base_instruction: str = ""
) -> tuple[str, list[dict[str, Any]]]:
    """Build Aya's persona + state + memory + relationship + recent chat history.

    Synchronous on purpose: it is also used by tests and by callers that cannot
    await. ``_build_call_context_async`` adds the diary lookup on top.
    """
    parts: list[str] = []
    persona = _persona_instruction(base_instruction)
    if persona:
        parts.append(persona)
    parts.append(_call_rules())
    for block in (
        _state_block(),
        _working_memory_block(),
        _relationship_block(user_id),
        _other_chats_block(user_id),
        _past_calls_block(user_id),
    ):
        if block:
            parts.append(block)
    return "\n\n".join(parts)[:14000], _chat_history_turns(user_id)


async def _build_call_context_async(
    user_id: int, base_instruction: str = ""
) -> tuple[str, list[dict[str, Any]]]:
    """Like ``_build_call_context`` plus a semantic diary lookup."""
    system_instruction, turns = _build_call_context(user_id, base_instruction)
    name = _contact_name(user_id)
    recent = [
        str(turn["parts"][0]["text"])
        for turn in turns[-4:]
        if turn.get("parts")
    ]
    query = " ".join([name, *recent]).strip() or name
    diary = await _diary_block(query) if query else ""
    if diary:
        system_instruction = f"{system_instruction}\n\n<your_diary>\n{diary}\n</your_diary>"
    return system_instruction[:16000], turns


class TelegramCallBridge:
    """Manages active Telegram P2P calls bridged via ntgcalls + LiveCallSession."""

    def __init__(
        self,
        td_client: Any,
        system_instruction: str = "",
        *,
        history: Any = None,
        tool_runner: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.td_client = td_client
        self.system_instruction = system_instruction
        # ``history`` may be a CallHistoryStore or False to disable persistence.
        self._history = history
        self._tool_runner = tool_runner
        self._ntg: Any = None
        self._calls: dict[int, dict[str, Any]] = {}  # call_id -> session info
        self._user_to_call: dict[int, int] = {}
        self._pending_dials: list[tuple[int, int, str]] = []
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

    # ------------------------------------------------------------- plumbing
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(
                target=_runner, name="aya-tg-call-loop", daemon=True
            )
            thread.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._loop_thread = thread
            return loop

    def _ensure_ntg(self) -> Any:
        with self._lock:
            if self._ntg is not None:
                return self._ntg
            import ntgcalls

            ntg = ntgcalls.NTgCalls()
            ntg.on_signaling_data(self._on_ntg_signaling)
            ntg.on_frames(self._on_ntg_frames)
            ntg.on_connection_change(self._on_ntg_connection_change)
            self._ntg = ntg
            return ntg

    # ------------------------------------------------------- post-hangup dial
    def _queue_dial_after_hangup(
        self, old_call_id: int, user_id: int, label: str = ""
    ) -> None:
        """Dial somebody once the current call is fully torn down.

        A voice tool runs *inside* the bridge task. ``hangup()`` cancels that
        task, so anything awaited after it never executes. This queues the dial
        on a detached task instead, which survives the teardown.
        """
        loop = self._ensure_loop()
        with self._lock:
            self._pending_dials.append((int(old_call_id), int(user_id), str(label or "")))
        LOGGER.info(
            "Queued call to user %s after call %s ends", user_id, old_call_id
        )

        async def _run() -> None:
            # Give TDLib + ntgcalls time to release the old session before
            # asking Telegram to create a new one.
            await asyncio.sleep(2.5)
            with self._lock:
                if not self._pending_dials:
                    return
                old_id, target_id, target_label = self._pending_dials.pop(0)
            # If the old call is somehow still registered, stop it first.
            with self._lock:
                still_open = old_id in self._calls
            if still_open:
                self.stop_call(old_id, reason="switched_call")
                await asyncio.sleep(1.5)
            try:
                placed = await asyncio.to_thread(self.place_call, str(target_id))
                LOGGER.info(
                    "Post-hangup call placed: user=%s call=%s (%s)",
                    target_id,
                    placed.get("id"),
                    target_label or "",
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "Queued call to %s failed: %s", target_id, exc, exc_info=True
                )
                self._notify_dial_failed(target_id, str(exc))

        future = asyncio.run_coroutine_threadsafe(_run(), loop)

        def _report(fut: Any) -> None:
            # Nothing awaits this future, so surface its exception here instead
            # of losing the dial to a silent failure.
            try:
                fut.result()
            except asyncio.CancelledError:
                LOGGER.info("Queued dial to user %s was cancelled", user_id)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "Queued dial task crashed for user %s: %s", user_id, exc, exc_info=True
                )

        future.add_done_callback(_report)

    def _notify_dial_failed(self, user_id: int, error: str) -> None:
        """Tell the person why the follow-up call did not happen."""
        try:
            from aya.telegram.chat_store import get_default_chat_store

            chat = get_default_chat_store().get(int(user_id)) or {}
            name = str(chat.get("name") or "")
            if name:
                LOGGER.info("Could not call %s: %s", name, error)
        except Exception:  # noqa: BLE001
            pass

    def pending_dial(self) -> dict[str, Any] | None:
        """The queued post-hangup call, if any (for status/tests)."""
        with self._lock:
            if not self._pending_dials:
                return None
            old_id, user_id, label = self._pending_dials[0]
            return {"after_call_id": old_id, "user_id": user_id, "label": label}

    def record_call_failure(self, call_id: int, user_id: int, error: str) -> None:
        """Remember a refused call so Aya does not keep retrying it."""
        store = self._history_store()
        if store is None:
            return
        try:
            existing = store.get(call_id)
            if existing is None:
                store.start(
                    call_id, int(user_id), name=_contact_name(int(user_id))
                )
            store.finish(call_id, reason=f"failed: {error}"[:200])
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not record failed call %s: %s", call_id, exc)

    # -------------------------------------------------------------- history
    def _history_store(self) -> Any:
        if self._history is False:
            return None
        if self._history is not None:
            return self._history
        try:
            from aya.telegram.call_history import get_default_call_history

            self._history = get_default_call_history()
            return self._history
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Call history unavailable: %s", exc)
            self._history = False
            return None

    def _record_call_start(
        self, call_id: int, user_id: int, *, is_outgoing: bool
    ) -> None:
        store = self._history_store()
        if store is None:
            return
        try:
            store.start(
                call_id,
                user_id,
                name=_contact_name(user_id),
                is_outgoing=is_outgoing,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not record call start %s: %s", call_id, exc)

    def _record_turn(
        self, info: dict[str, Any], role: str, text: str, *, final: bool = False
    ) -> None:
        """Accumulate one spoken turn.

        Gemini Live streams transcription as *deltas* (``"Привіт! Я вже"``,
        ``"на зв'язку."``), not whole sentences. Each delta must be appended to
        the turn in progress — recording them as separate turns flooded the
        chat store with fragments and pushed real messages out of the window.
        ``final=True`` closes the turn (sent on ``turnComplete``/``interrupted``).
        """
        raw = str(text or "")
        clean = raw.strip()
        if not clean and not final:
            return
        bucket = "aya" if role == "aya" else "user"
        buffers: dict[str, str] = info.setdefault("turn_buffers", {})
        pending = str(info.get("pending_role") or "")

        if clean:
            if pending and pending != bucket:
                # Speaker changed without a turnComplete: flush the old turn.
                self._flush_turn(info)
            # Append the raw delta: stripping each piece would glue words
            # together ("вже" + " на" -> "вжена"). Only the finished turn is
            # trimmed, in _flush_turn.
            buffers[bucket] = buffers.get(bucket, "") + raw
            info["pending_role"] = bucket
            info.setdefault("turn_started_at", {}).setdefault(bucket, time.time())

        if final:
            self._flush_turn(info)

    def _flush_turn(self, info: dict[str, Any]) -> None:
        """Move the accumulated turn text into the transcript and call log."""
        buffers: dict[str, str] = info.get("turn_buffers") or {}
        bucket = str(info.get("pending_role") or "")
        text = str(buffers.get(bucket) or "").strip()
        buffers[bucket] = ""
        info["pending_role"] = ""
        started = float((info.get("turn_started_at") or {}).get(bucket) or time.time())
        (info.get("turn_started_at") or {}).pop(bucket, None)
        if not text:
            return
        turn = {"role": bucket, "text": text, "at": started}
        info.setdefault("transcript", []).append(turn)
        if len(info["transcript"]) > 400:
            del info["transcript"][:-400]
        store = self._history_store()
        if store is None:
            return
        try:
            store.append_turn(int(info["call_id"]), bucket, text, at=turn["at"])
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not append call turn: %s", exc)

    def _finalize_call(
        self, info: dict[str, Any], *, reason: str = "", ended_at: float | None = None
    ) -> None:
        """Persist the transcript, mirror it into the chat, and write a diary note."""
        call_id = int(info.get("call_id") or 0)
        user_id = int(info.get("user_id") or 0)
        transcript = list(info.get("transcript") or [])
        summary = _summarize_transcript(transcript)
        store = self._history_store()
        if store is not None:
            try:
                store.finish(
                    call_id,
                    reason=reason,
                    ended_at=ended_at,
                    transcript=transcript,
                    summary=summary,
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("Could not finalize call %s: %s", call_id, exc)

        if not transcript or not user_id:
            return
        name = _contact_name(user_id) or f"id {user_id}"
        started = float(info.get("started_at") or time.time())
        duration = max(0.0, float(ended_at or time.time()) - started)
        try:
            from aya.telegram.chat_store import get_default_chat_store

            chat_store = get_default_chat_store()
            # One compact message per call, not one per turn: the chat window
            # holds only 100 messages, and a talkative call used to evict the
            # real conversation. The full transcript lives in the call log and
            # the diary; the chat only needs enough to remember the call.
            minutes, seconds = divmod(int(duration), 60)
            recap = summary or _summarize_transcript(transcript)
            label = (
                f"[voice call {minutes}m {seconds}s"
                f"{', you called' if info.get('is_outgoing') else ', they called'}"
                f"{', refused: ' + reason if reason.startswith('failed:') else ''}]"
            )
            chat_store.record_message(
                user_id,
                name,
                "outbound" if info.get("is_outgoing") else "inbound",
                f"{label} {recap}"[:2000],
                timestamp=started,
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not mirror call %s into chat store: %s", call_id, exc)
        engine = _diary_engine_if_ready()
        if engine is None:
            return
        try:
            minutes, seconds = divmod(int(duration), 60)
            body = "\n".join(
                f"{'Aya' if turn.get('role') == 'aya' else name}: {turn.get('text')}"
                for turn in transcript
                if str(turn.get("text") or "").strip()
            )
            entry_text = (
                f"# Aya's Diary\n\n## Voice call with {name}\n\n"
                f"*{time.strftime('%Y-%m-%d %H:%M', time.localtime(started))} · "
                f"{minutes}m {seconds}s · {reason or 'ended'}*\n\n{body}\n\n---"
            )
            engine.add(
                entry_text[:6000],
                source="voice_call",
                memoryType="episodic",
                contact_id=user_id,
                contact_name=name,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not write call diary entry for %s: %s", call_id, exc)

    # ---------------------------------------------------------- call control
    def active_calls(self) -> list[dict[str, Any]]:
        """Snapshot of the calls this bridge is handling."""
        with self._lock:
            return [
                {
                    "call_id": int(info["call_id"]),
                    "user_id": int(info["user_id"]),
                    "name": _contact_name(int(info["user_id"])),
                    "live_ready": bool(info.get("live_ready")),
                    "turns": len(info.get("transcript") or []),
                }
                for info in self._calls.values()
            ]

    def call_id_for_user(self, user_id: int) -> int:
        with self._lock:
            return int(self._user_to_call.get(int(user_id)) or 0)

    def hangup(self, call_id: int, *, reason: str = "aya_hangup") -> bool:
        """End a call from Aya's side: tell TDLib, then release the media bridge."""
        call_id = int(call_id or 0)
        if not call_id:
            return False
        with self._lock:
            info = self._calls.get(call_id)
            user_id = int(info["user_id"]) if info else 0
        if not user_id:
            try:
                row = self._history_store().get(call_id) if self._history_store() else None
            except Exception:  # noqa: BLE001
                row = None
            user_id = int((row or {}).get("user_id") or 0)
        discarded = False
        try:
            self.td_client.discard_call(call_id, is_disconnected=True, duration=0)
            discarded = True
            LOGGER.info("Aya hung up call %s (user=%s, reason=%s)", call_id, user_id, reason)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("discard_call %s failed: %s", call_id, exc)
        self.stop_call(call_id, reason=reason)
        return discarded

    def place_call(self, target: str, *, is_video: bool = False) -> dict[str, Any]:
        """Dial a contact with Aya's own voice; returns the TDLib call object."""
        user_id, error = _resolve_call_target(target)
        if error:
            raise RuntimeError(error)
        if not user_id:
            raise RuntimeError("target did not resolve to a Telegram user")
        if not hasattr(self.td_client, "create_call"):
            raise RuntimeError("Telegram client cannot place calls")
        refusal = self._refusal_for(int(user_id))
        if refusal:
            raise RuntimeError(
                f"Telegram refused the last call to this person ({refusal}); "
                "they block calls or restrict who may call them. Do not retry."
            )
        call = self.td_client.create_call(int(user_id), is_video=is_video)
        call_id = int((call or {}).get("id") or 0)
        if call_id:
            self._record_call_start(call_id, int(user_id), is_outgoing=True)
            self._track_call_contact(int(user_id))
        LOGGER.info("Aya is calling user %s (call=%s)", user_id, call_id or "?")
        return dict(call or {})

    @staticmethod
    def _track_call_contact(user_id: int) -> None:
        """Count the call on the contact record."""
        try:
            from aya.telegram.contacts import get_default_contact_store

            get_default_contact_store().note_activity(int(user_id), call=True)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not track call contact %s: %s", user_id, exc)

    def _refusal_for(self, user_id: int, *, max_age_seconds: float = 86400.0) -> str:
        """A recent 403 for this person, so a refused call is never retried."""
        store = self._history_store()
        if store is None:
            return ""
        try:
            rows = [
                row
                for row in store.recent(limit=50)
                if int(row.get("user_id") or 0) == int(user_id)
                and str(row.get("reason") or "").startswith("failed:")
            ]
        except Exception:  # noqa: BLE001
            return ""
        if not rows:
            return ""
        latest = rows[-1]
        ended = float(latest.get("ended_at") or 0)
        if ended and (time.time() - ended) > max_age_seconds:
            return ""
        return str(latest.get("reason") or "").removeprefix("failed: ").strip()

    def start_call_media(self, call: dict[str, Any]) -> None:
        """Schedule ntgcalls P2P media + Gemini Live session on the bridge event loop."""
        call_id = int(call.get("id") or 0)
        user_id = int(call.get("user_id") or 0)
        if not call_id or not user_id:
            return
        with self._lock:
            if call_id in self._calls:
                return
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(self._start_call_async(call), loop)
        try:
            fut.result(timeout=15.0)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "Failed to start call media bridge for call %s: %s",
                call_id,
                exc,
                exc_info=True,
            )

    async def _maybe_await(self, value: Any) -> Any:
        if hasattr(value, "__await__"):
            return await value
        return value

    async def _start_call_async(self, call: dict[str, Any]) -> None:
        call_id = int(call.get("id") or 0)
        user_id = int(call.get("user_id") or 0)
        is_outgoing = bool(call.get("is_outgoing"))
        state = call.get("state") or {}

        import ntgcalls

        ntg = self._ensure_ntg()

        enc_b64 = str(state.get("encryption_key") or "")
        encryption_key = base64.b64decode(enc_b64) if enc_b64 else b""
        protocol = state.get("protocol") or {}
        versions = list(
            protocol.get("library_versions")
            or ntg.get_protocol().library_versions
        )
        p2p_allowed = bool(state.get("allow_p2p", True))
        custom_parameters = str(state.get("custom_parameters") or "") or None

        servers: list[Any] = []
        for srv in state.get("servers") or []:
            if not isinstance(srv, dict):
                continue
            srv_type = srv.get("type") or {}
            t_name = str(srv_type.get("@type") or "")
            is_tg = t_name == "callServerTypeTelegramReflector"
            is_rtc = t_name == "callServerTypeWebrtc"
            peer_tag_b64 = str(srv_type.get("peer_tag") or "")
            peer_tag = base64.b64decode(peer_tag_b64) if peer_tag_b64 else None
            servers.append(
                ntgcalls.RTCServer(
                    int(srv.get("id") or 0),
                    str(srv.get("ip_address") or ""),
                    str(srv.get("ipv6_address") or ""),
                    int(srv.get("port") or 0),
                    str(srv_type.get("username") or "") or None,
                    str(srv_type.get("password") or "") or None,
                    bool(is_tg or (is_rtc and srv_type.get("supports_turn"))),
                    bool(is_rtc and srv_type.get("supports_stun")),
                    bool(srv_type.get("is_tcp", False)),
                    peer_tag,
                )
            )

        sys_instruction, history_turns = await _build_call_context_async(
            user_id, self.system_instruction
        )
        info: dict[str, Any] = {
            "call_id": call_id,
            "user_id": user_id,
            "is_outgoing": is_outgoing,
            "started_at": time.time(),
            "live": LiveCallSession(
                system_instruction=sys_instruction,
                response_modalities=["AUDIO"],
                tools=LIVE_CALL_TOOLS,
            ),
            "history_turns": history_turns,
            "transcript": [],
            "task": None,
            "pump_task": None,
            "closed": False,
            "live_ready": False,
            "end_reason": "",
            "connected_event": asyncio.Event(),
            "in_queue": asyncio.Queue(maxsize=200),
            "out_queue": asyncio.Queue(maxsize=1000),
            "clear_out": False,
            "in_frames_seen": 0,
            "in_speech_seen": False,
        }
        with self._lock:
            self._calls[call_id] = info
            self._user_to_call[user_id] = call_id
        self._record_call_start(call_id, user_id, is_outgoing=is_outgoing)

        await self._maybe_await(ntg.create_p2p_call(user_id))
        await self._maybe_await(
            ntg.set_stream_sources(
                user_id,
                ntgcalls.StreamMode.CAPTURE,
                ntgcalls.MediaDescription(
                    microphone=ntgcalls.AudioDescription(
                        ntgcalls.MediaSource.EXTERNAL,
                        _OUT_RATE,
                        1,
                        "",
                        True,
                    ),
                    speaker=None,
                    camera=None,
                    screen=None,
                ),
            )
        )
        # ntgcalls P2PCall attaches incoming audio to (Playback, Microphone) and gates
        # pc->enable_audio_incoming on external_writers_.contains(Microphone).
        await self._maybe_await(
            ntg.set_stream_sources(
                user_id,
                ntgcalls.StreamMode.PLAYBACK,
                ntgcalls.MediaDescription(
                    microphone=ntgcalls.AudioDescription(
                        ntgcalls.MediaSource.EXTERNAL,
                        _IN_RATE,
                        1,
                        "",
                        True,
                    ),
                    speaker=None,
                    camera=None,
                    screen=None,
                ),
            )
        )
        LOGGER.info(
            "Telegram call %s p2p setup: servers=%d versions=%s p2p_allowed=%s history_turns=%d",
            call_id,
            len(servers),
            versions,
            p2p_allowed,
            len(history_turns),
        )
        await self._maybe_await(ntg.skip_exchange(user_id, encryption_key, is_outgoing))
        await self._maybe_await(
            ntg.connect_p2p(user_id, servers, versions, p2p_allowed, custom_parameters)
        )

        info["task"] = asyncio.create_task(self._run_live_bridge(info))
        info["pump_task"] = asyncio.create_task(self._run_audio_pumps(info))
        LOGGER.info("Telegram call %s media bridge started (user=%s)", call_id, user_id)

    def handle_signaling_data(self, call_id: int, data_b64: str) -> None:
        """Forward TDLib updateNewCallSignalingData to ntgcalls."""
        if not call_id or not data_b64:
            return
        with self._lock:
            info = self._calls.get(call_id)
        if not info or self._ntg is None or self._loop is None:
            return
        try:
            raw = base64.b64decode(data_b64)
            asyncio.run_coroutine_threadsafe(
                self._send_signaling_async(info["user_id"], raw),
                self._loop,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("send_signaling_data failed for call %s: %s", call_id, exc)

    async def _send_signaling_async(self, user_id: int, raw: bytes) -> None:
        if self._ntg is not None:
            await self._maybe_await(self._ntg.send_signaling_data(user_id, raw))

    def stop_call(self, call_id: int, *, reason: str = "") -> None:
        with self._lock:
            info = self._calls.pop(call_id, None)
            if info:
                self._user_to_call.pop(info["user_id"], None)
                info["closed"] = True
                if reason:
                    info["end_reason"] = reason
        if not info:
            return
        loop = self._loop
        if loop is not None and loop.is_running():
            connected = info.get("connected_event")
            if connected is not None:
                loop.call_soon_threadsafe(connected.set)
            asyncio.run_coroutine_threadsafe(self._stop_call_async(info), loop)
        LOGGER.info("Stopped Telegram call %s media bridge", call_id)

    def close(self) -> None:
        with self._lock:
            call_ids = list(self._calls.keys())
        for call_id in call_ids:
            self.stop_call(call_id, reason="shutdown")

    async def _stop_call_async(self, info: dict[str, Any]) -> None:
        for tkey in ("pump_task", "task"):
            task = info.get(tkey)
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
        if self._ntg is not None:
            try:
                await self._maybe_await(self._ntg.stop(info["user_id"]))
            except Exception:  # noqa: BLE001
                pass
        try:
            await info["live"].close()
        except Exception:  # noqa: BLE001
            pass
        # File writes must not stall the call loop while audio is still draining.
        try:
            await asyncio.to_thread(
                self._finalize_call,
                info,
                reason=str(info.get("end_reason") or "ended"),
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Call finalize failed for %s: %s", info.get("call_id"), exc)

    def _on_ntg_signaling(self, user_id: int, data: bytes) -> None:
        with self._lock:
            call_id = self._user_to_call.get(user_id)
        if not call_id:
            return
        try:
            self.td_client.send_call_signaling_data(call_id, data)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("TDLib sendCallSignalingData failed for call %s: %s", call_id, exc)

    def _on_ntg_connection_change(self, user_id: int, state: Any) -> None:
        kind = getattr(state, "kind", None)
        conn_state = getattr(state, "state", state)
        LOGGER.info(
            "ntgcalls connection change user=%s kind=%s state=%s",
            user_id,
            kind,
            conn_state,
        )
        if "CONNECTED" in str(conn_state).upper():
            with self._lock:
                call_id = self._user_to_call.get(user_id)
                info = self._calls.get(call_id) if call_id else None
            loop = self._loop
            if info and loop is not None and loop.is_running():
                loop.call_soon_threadsafe(info["connected_event"].set)

    def _on_ntg_frames(
        self, user_id: int, mode: Any, device: Any, frames: list[Any]
    ) -> None:
        with self._lock:
            call_id = self._user_to_call.get(user_id)
            info = self._calls.get(call_id) if call_id else None
        if not info or info["closed"]:
            return
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        for frame in frames:
            raw = bytes(getattr(frame, "data", b"") or b"")
            if not raw:
                continue
            info["in_frames_seen"] += 1
            if info["in_frames_seen"] == 1:
                LOGGER.info(
                    "Receiving caller audio frames for call %s (mode=%s device=%s first_len=%d)",
                    info["call_id"],
                    mode,
                    device,
                    len(raw),
                )
            if not info["in_speech_seen"] and len(raw) >= 2:
                even = len(raw) - (len(raw) % 2)
                peak = max(
                    (abs(s) for s in struct.unpack(f"<{even // 2}h", raw[:even])),
                    default=0,
                )
                if peak > 200:
                    info["in_speech_seen"] = True
                    LOGGER.info(
                        "Detected non-silent caller audio on call %s (peak=%d)",
                        info["call_id"],
                        peak,
                    )
            if info["live_ready"]:
                loop.call_soon_threadsafe(self._enqueue_in_audio, info, raw)

    @staticmethod
    def _enqueue_in_audio(info: dict[str, Any], raw: bytes) -> None:
        q: asyncio.Queue[bytes] = info["in_queue"]
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(raw)
        except asyncio.QueueFull:
            pass

    @staticmethod
    def _clear_out_queue(info: dict[str, Any]) -> None:
        info["clear_out"] = True
        q: asyncio.Queue[bytes] = info["out_queue"]
        while not q.empty():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def _run_audio_pumps(self, info: dict[str, Any]) -> None:
        """Concurrent upstream (caller -> Gemini) and downstream (Gemini -> caller) pumps."""
        await asyncio.gather(
            self._pump_inbound_audio(info),
            self._pump_outbound_audio(info),
            return_exceptions=True,
        )

    async def _pump_inbound_audio(self, info: dict[str, Any]) -> None:
        in_q: asyncio.Queue[bytes] = info["in_queue"]
        buf = bytearray()
        while not info["closed"]:
            try:
                raw = await asyncio.wait_for(in_q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            buf.extend(raw)
            while not in_q.empty() and len(buf) < _IN_BATCH_BYTES:
                buf.extend(in_q.get_nowait())
            if len(buf) < _IN_BATCH_BYTES:
                continue
            even_len = len(buf) - (len(buf) % 2)
            chunk_16k = bytes(buf[:even_len])
            del buf[:even_len]
            if chunk_16k and info["live_ready"]:
                try:
                    await info["live"].send_audio(
                        chunk_16k, mime_type="audio/pcm;rate=16000"
                    )
                except Exception as exc:  # noqa: BLE001
                    if not info["closed"]:
                        LOGGER.debug("send_audio failed for call %s: %s", info["call_id"], exc)

    async def _pump_outbound_audio(self, info: dict[str, Any]) -> None:
        import ntgcalls

        try:
            await asyncio.wait_for(info["connected_event"].wait(), timeout=12.0)
        except asyncio.TimeoutError:
            pass
        if info["closed"]:
            return

        out_q: asyncio.Queue[bytes] = info["out_queue"]
        user_id = int(info["user_id"])
        out_tail = bytearray()
        silence = b"\x00" * _OUT_FRAME_BYTES
        next_frame_at = time.monotonic()
        empty_ticks = 0

        while not info["closed"]:
            if info["clear_out"]:
                out_tail.clear()
                info["clear_out"] = False
            while not out_q.empty():
                out_tail.extend(out_q.get_nowait())
                empty_ticks = 0

            if len(out_tail) >= _OUT_FRAME_BYTES:
                frame = bytes(out_tail[:_OUT_FRAME_BYTES])
                del out_tail[:_OUT_FRAME_BYTES]
                empty_ticks = 0
            elif out_tail:
                empty_ticks += 1
                if empty_ticks >= 2:
                    frame = bytes(out_tail) + b"\x00" * (_OUT_FRAME_BYTES - len(out_tail))
                    out_tail.clear()
                    empty_ticks = 0
                else:
                    frame = silence
            else:
                empty_ticks += 1
                frame = silence

            if self._ntg is not None and not info["closed"]:
                try:
                    await self._maybe_await(
                        self._ntg.send_external_frame(
                            user_id,
                            ntgcalls.StreamDevice.MICROPHONE,
                            frame,
                            ntgcalls.FrameData(),
                        )
                    )
                except Exception:  # noqa: BLE001
                    if info["closed"]:
                        break

            next_frame_at += _FRAME_MS / 1000.0
            now = time.monotonic()
            delay = next_frame_at - now
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.1:
                next_frame_at = now

    # ------------------------------------------------------------ live tools
    async def _handle_tool_call(
        self, info: dict[str, Any], tool_call: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Execute the live model's function calls and build the responses."""
        responses: list[dict[str, Any]] = []
        for call in tool_call.get("functionCalls") or []:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            call_id = str(call.get("id") or "")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            try:
                result = await self._run_live_tool(info, name, dict(args))
                payload: dict[str, Any] = {"ok": True, **result}
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Live call tool %s failed: %s", name, exc)
                payload = {"ok": False, "error": str(exc)}
            responses.append(
                {"id": call_id, "name": name, "response": payload}
            )
        return responses

    async def _run_live_tool(
        self, info: dict[str, Any], name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        call_id = int(info["call_id"])
        if name == "end_call":
            reason = str(args.get("reason") or "aya_hangup").strip()[:200]
            info["end_reason"] = reason or "aya_hangup"
            await self._maybe_await(info["live"].send_text(
                "Добре, завершую дзвінок.", end_of_turn=True
            ))
            # Let the farewell audio flush before TDLib drops the call.
            await asyncio.sleep(1.2)
            # TDLib I/O is blocking; never stall the audio pumps with it.
            await asyncio.to_thread(self.hangup, call_id, reason=info["end_reason"])
            return {"ended": True, "call_id": call_id}
        if name == "call_contact":
            target = str(args.get("target") or "").strip()
            if not target:
                raise ValueError("target is required")
            user_id, error = _resolve_call_target(target)
            if error:
                raise ValueError(error)            # Hand the dial-off to a detached task that outlives this bridge
            # task: hangup() tears down this very coroutine, so awaiting the
            # new call here would be cancelled before it is ever placed.
            self._queue_dial_after_hangup(call_id, int(user_id), target)
            info["end_reason"] = "switched_call"
            await self._maybe_await(
                info["live"].send_text(
                    f"Гаразд, перетелефоную. Бувай!", end_of_turn=True
                )
            )
            await asyncio.sleep(1.0)
            await asyncio.to_thread(self.hangup, call_id, reason="switched_call")
            return {
                "calling": target,
                "user_id": user_id,
                "call_id": 0,
                "status": "dialing_after_hangup",
            }
        if name == "remember_about_contact":
            note = str(args.get("note") or "").strip()
            if not note:
                raise ValueError("note is required")
            await asyncio.to_thread(self._remember_note, int(info["user_id"]), note)
            return {"saved": True}
        if name == "search_memory":
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query is required")
            context = await _diary_block(query)
            return {"found": bool(context), "memory": context[:2000]}
        if name == "lookup_contact":
            query = str(args.get("query") or "").strip()
            rows = await asyncio.to_thread(self._contact_rows, query)
            return {"contacts": rows[:10], "count": len(rows)}
        if name == "send_message":
            target = str(args.get("target") or "").strip()
            text = str(args.get("text") or "").strip()
            if not target or not text:
                raise ValueError("target and text are required")
            chat_id = await asyncio.to_thread(self._resolve_chat_id, target)
            if not chat_id:
                raise ValueError(f"unknown contact: {target}")
            message_id = await asyncio.to_thread(
                self.td_client.send_message, chat_id, text
            )
            return {"sent": True, "chat_id": chat_id, "message_id": int(message_id or 0)}
        if self._tool_runner is not None:
            result = self._tool_runner(name, args)
            if hasattr(result, "__await__"):
                result = await result
            return {"result": result}
        raise ValueError(f"Unknown call tool '{name}'")

    @staticmethod
    def _contact_rows(query: str) -> list[dict[str, Any]]:
        """Small contact list for the voice model: name, username, chat id."""
        try:
            from aya.telegram.chat_store import get_default_chat_store
            from aya.telegram.control import get_default_control_store

            store = get_default_chat_store()
            control = get_default_control_store()
            owner_id = int(control.snapshot().get("owner_id", 0) or 0)
            rows = _contact_rows_for_call(store, control, owner_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Contact lookup for call failed: %s", exc)
            return []
        needle = str(query or "").strip().lstrip("@").casefold()
        if not needle:
            return rows
        return [
            row
            for row in rows
            if needle in str(row.get("name") or "").casefold()
            or needle in str(row.get("username") or "").casefold()
            or needle == str(row.get("chat_id") or "")
        ]

    @staticmethod
    def _resolve_chat_id(target: str) -> int:
        try:
            from aya.telegram.chat_store import get_default_chat_store
            from aya.telegram.control import get_default_control_store
            from aya.tools.runtime import _resolve_telegram_target

            control = get_default_control_store()
            owner_id = int(control.snapshot().get("owner_id", 0) or 0)
            store = get_default_chat_store()
            chat_id, error = _resolve_telegram_target(target, owner_id, store, control)
            return 0 if error else int(chat_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not resolve message target %r: %s", target, exc)
            return 0

    @staticmethod
    def _remember_note(user_id: int, note: str) -> None:
        name = _contact_name(user_id) or f"id {user_id}"
        engine = _diary_engine_if_ready()
        if engine is None:
            return
        try:
            engine.add(
                f"# Aya's Diary\n\n## Note about {name}\n\n{note}\n\n---",
                source="voice_call",
                memoryType="fact",
                contact_id=user_id,
                contact_name=name,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not save call note: %s", exc)

    # ---------------------------------------------------------------- bridge
    async def _run_live_bridge(self, info: dict[str, Any]) -> None:
        live: LiveCallSession = info["live"]
        call_id = int(info["call_id"])
        try:
            model = await live.connect()
            info["live_ready"] = True
            LOGGER.info("LiveCallSession connected (%s) for Telegram call %s", model, call_id)
            if info.get("history_turns"):
                await live.send_turns(info["history_turns"], turn_complete=False)
            try:
                await asyncio.wait_for(info["connected_event"].wait(), timeout=12.0)
            except asyncio.TimeoutError:
                pass
            if info["closed"]:
                return
            greeting = (
                "Я щойно зателефонувала. Привітайся коротко і природно українською."
                if info.get("is_outgoing")
                else "Я щойно взяла слухавку. Привітайся коротко і природно українською."
            )
            await live.send_text(greeting, end_of_turn=True)

            while not info["closed"]:
                msg = await live.receive()
                if not isinstance(msg, dict):
                    continue
                tool_call = msg.get("toolCall")
                if isinstance(tool_call, dict):
                    responses = await self._handle_tool_call(info, tool_call)
                    if responses:
                        try:
                            await live.send_tool_response(responses)
                        except Exception as exc:  # noqa: BLE001
                            LOGGER.debug("send_tool_response failed: %s", exc)
                    if info["closed"]:
                        break
                    continue
                server_content = msg.get("serverContent")
                if not isinstance(server_content, dict):
                    continue
                if server_content.get("inputTranscription"):
                    tr_in = str(server_content["inputTranscription"].get("text") or "").strip()
                    if tr_in:
                        LOGGER.info("Call %s heard user: %s", call_id, tr_in)
                        self._record_turn(info, "user", tr_in)
                if server_content.get("outputTranscription"):
                    tr_out = str(server_content["outputTranscription"].get("text") or "").strip()
                    if tr_out:
                        LOGGER.info("Call %s Aya spoke: %s", call_id, tr_out)
                        self._record_turn(info, "aya", tr_out)
                if server_content.get("turnComplete"):
                    # Close whatever was being spoken before the next turn.
                    self._flush_turn(info)
                if server_content.get("interrupted"):
                    # She was cut off mid-sentence: keep what was actually said.
                    self._flush_turn(info)
                    self._clear_out_queue(info)
                    continue
                model_turn = server_content.get("modelTurn") or {}
                for part in model_turn.get("parts") or []:
                    if not isinstance(part, dict):
                        continue
                    inline = part.get("inlineData") or {}
                    b64 = inline.get("data")
                    if not b64:
                        continue
                    pcm_24k = base64.b64decode(b64)
                    if pcm_24k:
                        await info["out_queue"].put(pcm_24k)
        except Exception as exc:  # noqa: BLE001
            if not info["closed"]:
                LOGGER.warning("Live bridge ended for call %s: %s", call_id, exc)


def _summarize_transcript(transcript: list[dict[str, Any]]) -> str:
    """Compact one-line recap of a call, stored next to the full transcript."""
    lines = [
        f"{'Aya' if turn.get('role') == 'aya' else 'user'}: {str(turn.get('text') or '').strip()}"
        for turn in transcript
        if isinstance(turn, dict) and str(turn.get("text") or "").strip()
    ]
    if not lines:
        return ""
    if len(lines) <= 8:
        return " / ".join(lines)[:2000]
    return " / ".join([*lines[:4], "…", *lines[-4:]])[:2000]


def _contact_rows_for_call(
    store: Any, control: Any, owner_id: int, limit: int = 20
) -> list[dict[str, Any]]:
    """Compact contact list for the voice model (name, username, chat_id)."""
    rows: list[dict[str, Any]] = []
    try:
        chats = store.list_private_chats() or []
    except Exception:  # noqa: BLE001
        return rows
    for chat in chats:
        try:
            chat_id = int(chat.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id or chat_id == 777000:
            continue
        user_id = int(chat.get("user_id") or 0) or chat_id
        username = str(chat.get("username") or "").lstrip("@")
        is_owner = bool(owner_id) and chat_id == int(owner_id)
        if not is_owner:
            try:
                if not control.is_allowed(user_id, username):
                    continue
            except Exception:  # noqa: BLE001
                continue
        rows.append(
            {
                "name": str(chat.get("name") or "").strip() or f"id {chat_id}",
                "username": username,
                "chat_id": chat_id,
                "owner": is_owner,
            }
        )
    rows.sort(key=lambda row: (not row["owner"], row["name"].casefold()))
    return rows[: max(1, int(limit))]


def _resolve_call_target(target: str) -> tuple[int, str]:
    """Resolve a call target (name, @username, chat id, "owner") to a user id."""
    text = str(target or "").strip()
    try:
        from aya.telegram.chat_store import get_default_chat_store
        from aya.telegram.control import get_default_control_store
        from aya.tools.runtime import _resolve_telegram_target

        control = get_default_control_store()
        owner_id = int(control.snapshot().get("owner_id", 0) or 0)
        store = get_default_chat_store()
        chat_id, error = _resolve_telegram_target(text, owner_id, store, control)
        if error:
            return 0, error
        if chat_id <= 0:
            return 0, "calls are only supported for private user chats"
        chat = store.get(chat_id) or {}
        return int(chat.get("user_id") or chat_id), ""
    except Exception as exc:  # noqa: BLE001
        return 0, f"could not resolve call target: {exc}"


__all__ = [
    "LIVE_CALL_TOOLS",
    "TelegramCallBridge",
    "_build_call_context",
    "_build_call_context_async",
    "get_default_bridge",
    "set_default_bridge",
]
