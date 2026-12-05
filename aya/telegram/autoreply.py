"""Auto-reply like a real user through the Telegram *user* account.

When someone writes to Aya, the responder:

1. Checks the owner-controlled allowlist, mute state and group policy.
2. Shows ``typing...`` in the chat (refreshed until the reply is ready).
3. Waits a human delay scaled to the reply length (plus jitter).
4. Sends the reply as a threaded answer (quotes the incoming message).

The owner can control Aya from Saved Messages (or the owner account) with
commands such as ``/help``, ``/mute 30`` and ``/proactive off``. Those commands
are handled locally and never reach the language model.
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from aya.telegram.chat_store import TelegramChatStore
from aya.telegram.control import (
    HELP_TEXT,
    TelegramControlStore,
    get_default_control_store,
    parse_command,
)
from aya.telegram.user_client import TdUser, TelegramUserClient

try:  # harness permission dialogue (stage 6); optional at import time
    from aya.harness_permissions import (
        get_permission_broker,
        parse_decision_text,
    )
except Exception:  # noqa: BLE001 - the responder must still work without it
    get_permission_broker = None  # type: ignore[assignment]
    parse_decision_text = None  # type: ignore[assignment]

LOGGER = logging.getLogger("aya.telegram.autoreply")

_TypingAction = "chatActionTyping"
_ACTION_TTL = 4.0
_BATCH_QUIET_SECONDS = 2.3
_UPDATE_POLL_SECONDS = 0.2
_PROACTIVE_POLL_SECONDS = 3.0
_WAKE_PHRASE_RE = re.compile(
    r"(?:^|\b)(?:"
    r"up\s+aya|wake\s+up\s+aya|aya\s+wake\s+up|aya\s+up|get\s+up\s+aya|wakey\s+aya|"
    r"прокидайся(?:\s+ая)?|ая\s+прокидайся|вставай(?:\s+ая)?|ая\s+вставай|"
    r"підйом(?:\s+ая)?|ая\s+підйом"
    r")(?:\b|$)",
    re.IGNORECASE,
)


def is_wake_phrase(text: str) -> bool:
    """Detect explicit wake calls such as 'up Aya' or 'wake up Aya'."""
    return bool(_WAKE_PHRASE_RE.search(str(text or "").strip()))


def display_of(user: TdUser) -> str:
    """Human handle: @username, or First Last, or id fallback."""
    if user.username:
        return f"@{user.username}"
    full = f"{user.first_name} {user.last_name}".strip()
    return full or f"id {user.id}"


def compute_delay(
    text: str, *, base: float = 1.2, cps: float = 15.0, cap: float = 15.0
) -> float:
    """Human typing delay for a reply: base + len/cps, capped."""
    return min(cap, base + len(text) / cps)


def normalize_separators(text: str) -> str:
    """Normalize the model's Cyrillic `//н` into the sender's literal `//n`."""
    return (
        str(text or "")
        .replace("//н", "//n")
        .replace("//Н", "//n")
        .replace("//N", "//n")
    )


# Aya decides where bubbles go. `//n` is her explicit choice, so the code
# never second-guesses it by measuring length — "Ок" can be a message of its
# own when she means it. Only these caps exist, and they are configurable.
MAX_BUBBLES = 6
# A reply longer than this is worth splitting on blank lines even when Aya
# forgot a separator; shorter replies stay whole.
PARAGRAPH_SPLIT_MIN_CHARS = 320


def _bubble_limit() -> int:
    """Bubble cap from config, so it can change without a rebuild."""
    try:
        from aya.core.config import ConfigManager

        raw = ConfigManager().get_nested("telegram", "max_bubbles", default=MAX_BUBBLES)
        return max(1, min(int(raw), 12))
    except Exception:  # noqa: BLE001 - config is optional
        return MAX_BUBBLES


def _fold_overflow(parts: list[str], max_parts: int) -> list[str]:
    """Keep the first bubbles, let the last one carry whatever is left."""
    if max_parts <= 0 or len(parts) <= max_parts:
        return parts
    head = parts[: max_parts - 1]
    tail = "\n\n".join(parts[max_parts - 1 :])
    return [*head, tail]


def split_reply_parts(text: str, *, max_parts: int | None = None) -> list[str]:
    """Split a reply on the separators Aya wrote. No length heuristics.

    `//n` always starts a new bubble, however short the fragment — the model
    chose that break deliberately. A reply with no separator stays one
    message unless it is long enough that its own blank lines are meaningful.
    """
    value = normalize_separators(telegram_plain_text(text))
    if not value.strip():
        return []

    if "//n" in value:
        parts = [part.strip() for part in re.split(r"[ \t]*//n[ \t]*", value)]
    elif len(value) >= PARAGRAPH_SPLIT_MIN_CHARS:
        parts = [part.strip() for part in re.split(r"\n\s*\n", value)]
    else:
        parts = [value.strip()]

    parts = [part for part in parts if part]
    if not parts:
        return []
    return _fold_overflow(parts, _bubble_limit() if max_parts is None else max_parts)


def telegram_plain_text(text: str) -> str:
    """Remove common Markdown wrappers before sending Telegram plain text."""
    value = str(text or "")
    value = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", value)
    value = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]*", "", value)
    value = re.sub(r"(?m)^[ \t]{0,3}>[ \t]?", "", value)
    value = re.sub(r"(?m)^[ \t]*[-*+][ \t]+", "", value)
    value = re.sub(r"(?m)^[ \t]*\d+[.)][ \t]+", "", value)
    value = re.sub(r"(?m)^[ \t]*\|?[ \t:|-]{3,}\|?[ \t]*$", "", value)
    value = re.sub(
        r"(?m)^\|(.+)\|$",
        lambda match: match.group(1).replace("|", " — ").strip(),
        value,
    )
    value = value.replace("```", "").replace("`", "")
    value = re.sub(r"(\*\*|__)(.+?)\1", r"\2", value, flags=re.DOTALL)
    value = re.sub(r"(?<!\w)([*_])([^*_\n]+)\1(?!\w)", r"\2", value)
    value = re.sub(r"~~(.+?)~~", r"\1", value, flags=re.DOTALL)
    return value.strip()


def extract_text(message: dict[str, Any]) -> str:
    """Text or caption of a supported Telegram message."""
    content = message.get("content") or {}
    if content.get("@type") == "messageText":
        return str(((content.get("text") or {}).get("text")) or "")
    return str(((content.get("caption") or {}).get("text")) or "")


def telegram_dialogue_text(message: dict[str, Any]) -> str:
    """Extract plain text or caption of a Telegram message."""
    text = extract_text(message).strip()
    return text or "[non-text message]"


def sender_user_id(message: dict[str, Any]) -> int:
    """Author id of a TDLib message, 0 when not a plain user sender."""
    sender = message.get("sender_id") or {}
    if sender.get("@type") != "messageSenderUser":
        return 0
    return int(sender.get("user_id", 0) or 0)


def media_file_id(message: dict[str, Any]) -> tuple[int, str] | None:
    """Return (TDLib file_id, media kind) for a supported attachment."""
    content = message.get("content") or {}
    kind = str(content.get("@type") or "")
    try:
        if kind == "messagePhoto":
            sizes = (content.get("photo") or {}).get("sizes") or []
            if sizes:
                return int(sizes[-1]["photo"]["id"]), "image"
        if kind == "messageVideo":
            return int(content["video"]["video"]["id"]), "video"
        if kind == "messageVideoNote":
            return int(content["video_note"]["video"]["id"]), "video"
        if kind == "messageAnimation":
            return int(content["animation"]["animation"]["id"]), "gif"
        if kind == "messageSticker":
            return int(content["sticker"]["sticker"]["id"]), "sticker"
        if kind == "messageAnimatedEmoji":
            emoji = content.get("animated_emoji") or {}
            sticker = emoji.get("sticker") or {}
            file = sticker.get("sticker") or {}
            if file.get("id"):
                return int(file["id"]), "sticker"
        if kind == "messageAudio":
            return int(content["audio"]["audio"]["id"]), "audio"
        if kind == "messageVoice":
            return int(content["voice"]["voice"]["id"]), "voice"
        if kind == "messageDocument":
            document = content.get("document") or {}
            mime = str(document.get("mime_type") or "")
            if mime.startswith("image/"):
                return int(document["document"]["id"]), "image"
            if mime.startswith("audio/"):
                return int(document["document"]["id"]), "audio"
            if mime.startswith("video/"):
                return int(document["document"]["id"]), "video"
    except (KeyError, TypeError, ValueError):
        return None
    return None


def batch_line(sender: str, text: str, msg_date: int) -> str:
    """One line of the live inbound batch: ``Andrew (15:28): text``.

    The sender comes first and the clock sits in parentheses on purpose. The
    old ``[ISO timestamp] Name: text`` shape is indistinguishable from a pasted
    log line, and the prompt tells the model to treat pasted logs as data — so
    the user's own live request was being filed as quoted material and ignored.
    """
    who = str(sender or "").strip() or "Telegram user"
    clock = ""
    if msg_date > 0:
        try:
            from aya.api.history import prague_datetime

            clock = f"{prague_datetime(float(msg_date)):%H:%M}"
        except Exception:  # noqa: BLE001 - the envelope must never break a reply
            clock = ""
    return f"{who} ({clock}): {text}" if clock else f"{who}: {text}"


def make_brain_responder(
    api_url: str,
    *,
    history_provider: Callable[[int], list[dict[str, Any]]] | None = None,
) -> Callable[[int, list[dict[str, Any]]], str]:
    """Reply generator asking Aya's brain (local HTTP API).

    ``history_provider(chat_id)`` returns recent chat turns as ordinary OpenAI
    messages; they are sent inside ``messages`` so the model sees real
    conversation context instead of a single timestamped blob.

    Returns "" when the brain is unreachable — the caller then stays
    silent instead of sending a dumb fallback.
    """

    endpoint = api_url.rstrip("/") + "/v1/chat/completions"
    from aya.api.history import normalize_history_text

    def _respond(chat_id: int, content: list[dict[str, Any]]) -> str:
        messages: list[dict[str, Any]] = []
        if history_provider is not None:
            try:
                history = history_provider(chat_id) or []
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("brain history unavailable for chat %s: %s", chat_id, exc)
                history = []
            batch_lines = [
                normalized
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
                for normalized in [normalize_history_text(part.get("text"))]
                if normalized
            ]
            batch_text = " ".join(batch_lines)
            batch_set = set(batch_lines)
            for item in history:
                if not isinstance(item, dict):
                    continue
                raw = item.get("content")
                if isinstance(raw, list):
                    text = " ".join(
                        normalize_history_text(part.get("text"))
                        for part in raw
                        if isinstance(part, dict) and part.get("type") == "text"
                    ).strip()
                else:
                    text = normalize_history_text(raw)
                # The incoming batch already carries its own newest turns.
                if (
                    text
                    and (
                        text in batch_set
                        or text == batch_text
                        or (len(text) >= 12 and text in batch_text)
                    )
                ):
                    continue
                messages.append(dict(item))
        messages.append({"role": "user", "content": content})
        from aya.env_config import get_router_settings

        api_key = get_router_settings().api_key
        if not api_key:
            LOGGER.error("Telegram brain request blocked: API_KEY is not configured")
            return ""
        payload = json.dumps(
            {
                "model": "",
                "messages": messages,
                "source": "telegram",
                "context_id": f"telegram:{chat_id}",
                "stream": False,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content_value = (
                data.get("choices", [{}])[0].get("message", {}).get("content", "")
            )
            return str(content_value or "").strip()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Aya brain unreachable, staying silent (%s)", exc)
            return ""

    return _respond


@dataclass
class AutoResponder:
    """Watches incoming messages and answers like a real user."""

    client: TelegramUserClient
    respond: Callable[[int, list[dict[str, Any]]], str]
    my_id: int = 0
    delay_scale: float = 1.0
    respond_in_groups: bool = False
    answer_self_chat: bool = True
    proactive_enabled: bool = True
    proactive_interval_seconds: float = 120.0
    proactive_min_gap_minutes: float = 90.0
    proactive_global_gap_seconds: float = 60.0
    proactive_poll_url: str = ""
    proactive_result_url: str = ""
    api_url: str = ""
    reaction_replies: bool = True
    reaction_reply_gap_seconds: float = 90.0
    chat_store: TelegramChatStore | None = None
    control: TelegramControlStore | None = None
    batch_quiet_seconds: float = _BATCH_QUIET_SECONDS
    worker_count: int = 4
    _stop: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)
    _own_sent_ids: set[int] = field(default_factory=set, init=False)
    _pending: dict[int, tuple[list[dict[str, Any]], float]] = field(default_factory=dict, init=False)
    _inflight: dict[int, Future[Any]] = field(default_factory=dict, init=False)
    _executor: ThreadPoolExecutor | None = field(default=None, init=False)
    _proactive_queue: deque[dict[str, Any]] = field(default_factory=deque, init=False)
    _proactive_poll_future: Future[Any] | None = field(default=None, init=False)
    _proactive_future: Future[Any] | None = field(default=None, init=False)
    _next_proactive_poll: float = field(default=0.0, init=False)
    _last_proactive_delivery: float = field(default=0.0, init=False)
    _proactive_backoff: dict[int, float] = field(default_factory=dict, init=False)
    _user_cache: dict[int, TdUser] = field(default_factory=dict, init=False)
    _media_futures: dict[int, Future[Any]] = field(default_factory=dict, init=False)
    _sleep_missed: dict[int, list[dict[str, Any]]] = field(default_factory=dict, init=False)
    _was_sleeping: bool = field(default=False, init=False)
    _last_reaction_reply_at: dict[int, float] = field(default_factory=dict, init=False)
    _last_reaction_signature: dict[int, str] = field(default_factory=dict, init=False)
    _ringing_logged: set[int] = field(default_factory=set, init=False)

    # ------------------------------------------------------------- control
    def start(self) -> "AutoResponder":
        """Start the watch loop in a daemon thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop = threading.Event()
        if self.chat_store is None:
            try:
                self.chat_store = TelegramChatStore()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Telegram chat store unavailable: %s", exc)
        control = self._get_control()
        control.ensure_owner(self.my_id)
        store = self._get_chat_store()
        if store is not None:
            try:
                store.backfill(self.client, self.my_id)
                last_proactive = max(
                    (
                        float(chat.get("last_proactive_at", 0) or 0)
                        for chat in store.list_private_chats()
                    ),
                    default=0.0,
                )
                if last_proactive:
                    self._last_proactive_delivery = time.monotonic() - max(
                        0.0, time.time() - last_proactive
                    )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Telegram chat backfill failed: %s", exc)
        self._ensure_executor().submit(self._import_telegram_media)
        self._thread = threading.Thread(
            target=self.run_forever, name="aya-autoreply", daemon=True
        )
        self._thread.start()
        return self

    def _import_telegram_media(self) -> None:
        """Background import of Telegram sticker packs and saved GIFs."""
        try:
            from aya.media.telegram_import import import_telegram_media

            stats = import_telegram_media(self.client)
            LOGGER.info("Telegram media import finished: %s", stats)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Telegram media import failed: %s", exc)

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        try:
            thread = self._thread
            if thread is not None:
                thread.join(timeout=timeout)
            if thread is None or not thread.is_alive():
                self._thread = None
                executor, self._executor = self._executor, None
                if executor is not None:
                    executor.shutdown(wait=False, cancel_futures=True)
                self._pending.clear()
                self._proactive_queue.clear()
        finally:
            bridge = getattr(self, "_call_bridge", None)
            if bridge is not None:
                bridge.close()
                from aya.telegram.call_bridge import set_default_bridge

                set_default_bridge(None)

    def run_forever(self) -> None:
        stop_event = self._stop
        LOGGER.info("telegram auto-reply watching (like a real user)")
        self._ensure_executor()
        try:
            while not stop_event.is_set():
                try:
                    update = self.client.poll_update(timeout=_UPDATE_POLL_SECONDS)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("poll failed: %s", exc)
                    continue
                if update is not None:
                    try:
                        self.handle_update(update)
                    except Exception as exc:  # noqa: BLE001
                        LOGGER.warning("auto-reply handling failed: %s", exc, exc_info=True)
                self._reap_completed_batches()
                self._dispatch_due_batches(time.monotonic())
                self._check_scheduled_wake()
                self._poll_and_dispatch_proactive(time.monotonic())
        finally:
            executor, self._executor = self._executor, None
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            self._pending.clear()

    # -------------------------------------------------------------- update
    def handle_update(self, update: dict[str, Any]) -> bool:
        """Handle one TDLib update; return True when it was accepted."""
        kind = update.get("@type")
        if kind in {"updateNewChat", "updateChatLastMessage"}:
            self._track_chat(update)
            return False
        if kind in {"updateMessageReactions", "updateMessageInteractionInfo"}:
            return self._handle_reaction_update(update)
        if kind == "updateCall":
            return self._handle_call_update(update)
        if kind == "updateNewCallSignalingData":
            bridge = getattr(self, "_call_bridge", None)
            if bridge is not None:
                bridge.handle_signaling_data(
                    int(update.get("call_id") or 0),
                    str(update.get("data") or ""),
                )
            return True
        if kind != "updateNewMessage":
            return False

        message = update.get("message") or {}
        msg_id = int(message.get("id", 0) or 0)
        chat_id = int(message.get("chat_id", 0) or 0)
        if not chat_id:
            return False
        received_at = time.time()
        outgoing = bool(message.get("is_outgoing"))
        author_id = sender_user_id(message)
        text = extract_text(message)
        if msg_id in self._own_sent_ids:
            return False
        media = media_file_id(message)
        if media is not None and hasattr(self.client, "download_file"):
            future = self._ensure_executor().submit(
                self._prepare_media, *media
            )
            self._media_futures[msg_id] = future
        if not text.strip() and media is not None:
            text = "[media]"
        message_date = int(message.get("date", 0) or 0) or int(received_at)

        store = self._get_chat_store()
        control = self._get_control()
        chat_type = self.client.get_chat_type(chat_id)
        is_private = chat_type == "chatTypePrivate"
        self_chat = self._is_self_chat(chat_id)
        user = self._lookup_user(author_id) if author_id else None
        username = user.username if user else ""

        LOGGER.info(
            "tg msg id=%s chat=%s outgoing=%s sender=%s text_len=%d",
            msg_id,
            chat_id,
            outgoing,
            author_id,
            len(text),
        )

        if not outgoing and author_id and author_id != self.my_id and is_private:
            self._record_message(
                store, chat_id, self._who(author_id), "inbound", message,
                message_date, msg_id, user_id=author_id, username=username,
                text_override=text,
            )
            self._observe_relationship(store, chat_id, "inbound", text)

        # Owner commands are private-chat only and never reach the model.
        if is_private and text.strip().startswith("/"):
            owner = self_chat or control.is_owner(author_id)
            if owner:
                self._handle_command(chat_id, text)
                return True
            if not outgoing and control.is_allowed(author_id, username):
                self._command_reply(chat_id, "Commands are owner-only. /help")
            return False

        # Harness permission dialogue: while a permission request is pending, an
        # exact owner phrase decides it. Ordinary conversation is left to Aya.
        if not outgoing and author_id and parse_decision_text is not None:
            owner = self_chat or control.is_owner(author_id)
            if owner:
                phrase = parse_decision_text(text)
                if phrase is not None:
                    decision, scope = phrase
                    resolved = ""
                    broker = get_permission_broker() if callable(get_permission_broker) else None
                    if broker is not None and broker.pending_count():
                        resolved = broker.resolve_for_chat(chat_id, decision, scope) or ""
                    elif broker is None and self.api_url:
                        resolved = self._resolve_remote_permission(chat_id, decision, scope)
                    if resolved:
                        LOGGER.info(
                            "harness permission %s decided in Telegram: %s/%s",
                            resolved,
                            decision,
                            scope,
                        )
                        self._reply_permission(chat_id, resolved, decision, scope)
                        return True

        if not text.strip():
            return False

        if outgoing:
            if self.my_id and not self_chat:
                info = self.client.get_chat_info(chat_id)
                if (info.get("type") or {}).get("@type") == "chatTypePrivate":
                    peer = int((info.get("type") or {}).get("user_id") or 0)
                    peer_user = self._lookup_user(peer) if peer else None
                    self._record_message(
                        store, chat_id, str(info.get("title") or ""), "outbound",
                        message, message_date, msg_id,
                        user_id=peer, username=peer_user.username if peer_user else "",
                    )
                    self._observe_relationship(store, chat_id, "outbound", text)
            if not self.answer_self_chat or not self_chat:
                LOGGER.info("skipping outgoing message id=%s (not self-chat)", msg_id)
                return False
            who = "you (Saved Messages)"
            LOGGER.info("owner note to self received (%d chars)", len(text))
        else:
            if not author_id or author_id == self.my_id:
                return False
            if is_private:
                if not control.is_allowed(author_id, username):
                    LOGGER.info("ignoring message from non-allowed user %s", self._who(author_id))
                    return False
            elif not control.allow_groups(default=self.respond_in_groups):
                LOGGER.info("skipping group chat %s (groups disabled)", chat_id)
                return False
            if control.is_muted():
                LOGGER.info("Telegram replies muted; recorded message only")
                return False
            if not control.auto_reply_enabled():
                return False
            who = self._who(author_id)
            LOGGER.info("%s wrote to Aya (%d chars)", who, len(text))

        payload = dict(message)
        payload["date"] = message_date
        item = {
            "message": payload,
            "sender": who,
            "text": text,
            "media_wait_until": (
                time.monotonic() + 300.0 if msg_id in self._media_futures else 0.0
            ),
        }

        if control.is_sleeping():
            self._was_sleeping = True
            if is_wake_phrase(text):
                control.wake()
                self._was_sleeping = False
                self._async_api_json(
                    "POST",
                    "/memory/wake",
                    {"who": who, "text": text[:200], "force_diary": True},
                )
                missed = self._sleep_missed.pop(chat_id, [])
                deadline = time.monotonic() + max(0.0, float(self.batch_quiet_seconds))
                pending = self._pending.get(chat_id)
                batch = [*missed, item]
                if pending is None:
                    self._pending[chat_id] = (batch, deadline)
                else:
                    messages, _ = pending
                    messages.extend(batch)
                    self._pending[chat_id] = (messages, deadline)
                LOGGER.info("woke from sleep by %s in chat %s", who, chat_id)
                return True
            missed_list = self._sleep_missed.setdefault(chat_id, [])
            missed_list.append(item)
            if len(missed_list) > 10:
                self._sleep_missed[chat_id] = missed_list[-10:]
            LOGGER.info("Aya sleeping; ignored message id=%s in chat %s", msg_id, chat_id)
            return False

        self._was_sleeping = False
        deadline = time.monotonic() + max(0.0, float(self.batch_quiet_seconds))
        pending = self._pending.get(chat_id)
        if pending is None:
            self._pending[chat_id] = ([item], deadline)
        else:
            messages, _ = pending
            messages.append(item)
            self._pending[chat_id] = (messages, deadline)
        LOGGER.info(
            "queued Telegram message id=%s chat=%s batch_size=%d quiet_window=%.1fs",
            msg_id,
            chat_id,
            len(self._pending[chat_id][0]),
            self.batch_quiet_seconds,
        )
        return True

    def _handle_reaction_update(self, update: dict[str, Any]) -> bool:
        """Notice reactions on Aya's own messages and answer them when fit.

        tdjson 1.8.x reports reaction changes as ``updateMessageInteractionInfo``
        (the full current state lives in ``interaction_info.reactions``); newer
        builds may use ``updateMessageReactions`` instead. Both are accepted.
        """
        chat_id = int(update.get("chat_id") or 0)
        message_id = int(update.get("message_id") or 0)
        if not chat_id or not message_id:
            return False
        try:
            if self.client.get_chat_type(chat_id) != "chatTypePrivate":
                return False
        except Exception:  # noqa: BLE001 - unknown chat type
            return False
        if self._is_self_chat(chat_id):
            return False

        kind = str(update.get("@type"))
        if kind == "updateMessageReactions":
            raw_rows = list(update.get("new_reactions") or [])
        elif kind == "updateMessageInteractionInfo":
            info = update.get("interaction_info") or {}
            reactions = info.get("reactions") or {}
            raw_rows = list(reactions.get("reactions") or [])
        else:
            return False

        rows: list[str] = []
        added: list[tuple[int, str]] = []
        for row in raw_rows:
            emoji_kind = (row or {}).get("type") or {}
            if emoji_kind.get("@type") != "reactionTypeEmoji":
                continue
            emoji = str(emoji_kind.get("emoji") or "").strip()
            senders = self._reaction_sender_ids(row)
            if not emoji or not senders:
                continue
            rows.append(",".join(str(uid) for uid in senders) + ":" + emoji)
            for uid in senders:
                if uid != self.my_id:
                    added.append((uid, emoji))
        signature = "|".join(sorted(rows))
        previous = self._last_reaction_signature.get(chat_id)
        self._last_reaction_signature[chat_id] = signature
        if not added or signature == previous:
            return False

        store = self._get_chat_store()
        control = self._get_control()
        names: list[str] = []
        allowed = False
        emojis: list[str] = []
        for uid, emoji in added:
            user = self._lookup_user(uid)
            names.append(display_of(user) if user else f"id {uid}")
            emojis.append(emoji)
            username = user.username if user else ""
            if control.is_owner(uid) or control.is_allowed(uid, username):
                allowed = True
        unique_emojis = " ".join(dict.fromkeys(emojis))

        own_message = self._is_own_stored_message(chat_id, message_id)
        if store is not None:
            store.record_reaction(
                chat_id,
                message_id,
                added[0][0],
                unique_emojis,
                on_own_message=own_message,
            )
        self._observe_relationship(
            store, chat_id, "inbound", "", reactions=unique_emojis
        )

        LOGGER.info(
            "tg reaction chat=%s message=%s from=%s emojis=%s own=%s",
            chat_id,
            message_id,
            ",".join(names),
            unique_emojis,
            own_message,
        )
        if not allowed or not own_message:
            return True
        if not (self.reaction_replies and control.auto_reply_enabled()):
            return True
        if control.is_muted() or control.is_sleeping():
            return True
        if chat_id in self._pending or chat_id in self._inflight:
            return True
        now_mono = time.monotonic()
        last = float(self._last_reaction_reply_at.get(chat_id, 0.0))
        gap = max(0.0, float(self.reaction_reply_gap_seconds))
        if last and (now_mono - last) < gap:
            return True

        who = ", ".join(dict.fromkeys(names))
        text = (
            f"[reaction] {who} поставили реакцію {unique_emojis} на твоє "
            "повідомлення. Відреагуй, якщо це доречно; можеш і сама вибрати "
            "реакцію через telegram_control react."
        )
        item = {
            "message": {
                "id": message_id,
                "date": int(time.time()),
                "chat_id": chat_id,
            },
            "sender": who,
            "text": text,
            "media_wait_until": 0.0,
            "reaction": True,
        }
        deadline = now_mono + max(0.0, float(self.batch_quiet_seconds))
        pending = self._pending.get(chat_id)
        if pending is None:
            self._pending[chat_id] = ([item], deadline)
        else:
            messages, _ = pending
            messages.append(item)
            self._pending[chat_id] = (messages, deadline)
        self._last_reaction_reply_at[chat_id] = now_mono
        LOGGER.info("queued reaction reply for chat %s", chat_id)
        return True

    def _get_call_bridge(self) -> Any:
        """Return (creating once) the bridge that owns Aya's call runtime."""
        bridge = getattr(self, "_call_bridge", None)
        if bridge is not None:
            return bridge
        from aya.telegram.call_bridge import (
            TelegramCallBridge,
            get_default_bridge,
            set_default_bridge,
        )

        # The tools may have created a bridge first; reuse it so a call has one
        # owner instead of two competing media sessions.
        bridge = get_default_bridge()
        if bridge is None or getattr(bridge, "td_client", None) is not self.client:
            bridge = TelegramCallBridge(self.client)
            set_default_bridge(bridge)
        self._call_bridge = bridge
        return bridge

    def _handle_call_update(self, update: dict[str, Any]) -> bool:
        """Let Aya decide whether to accept incoming calls; bridge the media."""
        call = update.get("call") or {}
        call_id = int(call.get("id") or 0)
        if not call_id:
            return False
        user_id = int(call.get("user_id") or 0)
        is_outgoing = bool(call.get("is_outgoing"))
        state = call.get("state") or {}
        state_type = str(state.get("@type") or "")
        if state_type == "callStatePending" and not is_outgoing:
            control = self._get_control()
            if not control.is_allowed(user_id) or control.is_muted() or control.is_sleeping():
                LOGGER.info(
                    "Declining incoming call %s from user %s (allowed=%s muted=%s sleeping=%s)",
                    call_id,
                    user_id,
                    control.is_allowed(user_id),
                    control.is_muted(),
                    control.is_sleeping(),
                )
                try:
                    self.client.discard_call(call_id)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("discard_call failed: %s", exc)
                return True
            caller = self._who(user_id)
            decision_prompt = (
                f"[incoming_call] {caller} (user_id={user_id}, call_id={call_id}) is calling you on Telegram. "
                "Decide whether to answer or decline right now. "
                "Reply with ONLY 'yes' (to answer) or 'no' (to decline), optionally followed by a short reason."
            )
            answer_call = True
            try:
                verdict = self.respond(
                    user_id,
                    [{"type": "text", "text": decision_prompt}],
                )
                lowered = str(verdict or "").strip().lower()
                LOGGER.info("Incoming call %s decision for %s: %r", call_id, caller, lowered[:80])
                if lowered and re.match(
                    r"^(no|nope|ні|не\s|не$|decline|reject|skip|busy|зайнят|\[stop\]|\[no_reply\])",
                    lowered,
                ):
                    answer_call = False
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Call decision failed, defaulting to accept: %s", exc)
            if not answer_call:
                LOGGER.info("Aya decided to decline incoming call %s from %s", call_id, caller)
                try:
                    self.client.discard_call(call_id)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("discard_call failed: %s", exc)
                return True
            if hasattr(self.client, "accept_call"):
                try:
                    peer_proto = state.get("protocol") if isinstance(state.get("protocol"), dict) else None
                    self.client.accept_call(call_id, protocol=peer_proto)
                    LOGGER.info("Aya accepted incoming Telegram call %s from %s", call_id, caller)
                except TypeError:
                    self.client.accept_call(call_id)
                    LOGGER.info("Aya accepted incoming Telegram call %s from %s", call_id, caller)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("accept_call %s failed: %s", call_id, exc)
            return True
        if state_type == "callStatePending" and is_outgoing:
            # Aya dialled someone herself; the media bridge starts on Ready.
            # TDLib re-emits Pending several times while ringing, so log once.
            if call_id not in self._ringing_logged:
                self._ringing_logged.add(call_id)
                LOGGER.info("Outgoing call %s to user %s is ringing", call_id, user_id)
            self._get_call_bridge()
            return True
        if state_type == "callStateReady":
            LOGGER.info("Telegram call %s is ready (user=%s)", call_id, user_id)
            self._ringing_logged.discard(call_id)
            self._get_call_bridge().start_call_media(call)
            return True
        if state_type in {"callStateDiscarded", "callStateError"}:
            self._ringing_logged.discard(call_id)
            bridge = self._get_call_bridge()
            err = state.get("error") or {}
            code = int(err.get("code") or 0) if isinstance(err, dict) else 0
            message = str(err.get("message") or "") if isinstance(err, dict) else ""
            reason = (state.get("reason") or {}).get("@type") or state_type
            # A 403 means Telegram refused the call (blocked, privacy, no
            # permission). Retrying cannot help, and it is not Aya's fault.
            refused = (
                code == 403
                or "BLOCKED" in message.upper()
                or "PRIVACY" in message.upper()
            )
            if refused:
                detail = message or str(code)
                LOGGER.warning(
                    "Telegram refused call %s to user %s: %s. "
                    "The person blocks calls or restricts who may call them; "
                    "do not retry.",
                    call_id,
                    user_id,
                    detail,
                )
                # Record before stop_call so finalizing the call keeps the
                # failure reason instead of overwriting it with "ended".
                bridge.record_call_failure(call_id, user_id, detail)
                bridge.stop_call(call_id, reason=f"failed: {detail}"[:200])
                return True
            LOGGER.warning(
                "Telegram call %s ended (%s reason=%s error=%s)",
                call_id,
                state_type,
                reason,
                err,
            )
            bridge.stop_call(call_id, reason=str(reason))
            return True
        return False

    @staticmethod
    def _reaction_sender_ids(row: dict[str, Any]) -> list[int]:
        """User ids behind one messageReaction entry."""

        def from_sender(sender: Any) -> list[int]:
            if not isinstance(sender, dict):
                return []
            if sender.get("@type") != "messageSenderUser":
                return []
            uid = int(sender.get("user_id") or 0)
            return [uid] if uid else []

        # Interaction-info entries carry both the user's own choice and the
        # recent senders; union them so a human reaction is never missed.
        ids = from_sender(row.get("used_sender_id"))
        for sender in row.get("recent_sender_ids") or []:
            ids.extend(from_sender(sender))
        return [uid for uid in dict.fromkeys(ids) if uid]

    def _is_own_stored_message(self, chat_id: int, message_id: int) -> bool:
        """True when the reacted message was sent by Aya."""
        store = self._get_chat_store()
        if store is not None:
            chat = store.get(chat_id) or {}
            for item in chat.get("messages") or []:
                if (
                    int(item.get("id") or 0) == int(message_id)
                    and item.get("direction") == "outbound"
                ):
                    return True
        get_message = getattr(self.client, "get_message", None)
        if not callable(get_message):
            return False
        try:
            message = get_message(chat_id, message_id)
        except Exception:  # noqa: BLE001 - ownership check is best effort
            return False
        return bool(isinstance(message, dict) and message.get("is_outgoing"))

    def _reply_permission(
        self, chat_id: int, permission_id: str, decision: str, scope: str
    ) -> None:
        """Confirm a harness permission decision in the chat."""
        label = {
            "allow": "✅ Дозволено",
            "deny": "🚫 Заборонено",
            "break": "⏹ Зупинено",
        }.get(decision, decision)
        if decision == "allow" and scope == "always":
            label += " (завжди)"
        elif decision == "allow" and scope == "session":
            label += " (на сесію)"
        try:
            message_id = self.client.send_message(chat_id, f"{label} — {permission_id}")
            self._own_sent_ids.add(message_id)
            store = self._get_chat_store()
            if store is not None and not self._is_self_chat(chat_id):
                store.record_message(
                    chat_id,
                    self._chat_name(chat_id),
                    "outbound",
                    f"{label} — {permission_id}",
                    message_id=message_id,
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("permission reply failed: %s", exc)

    def _track_chat(self, update: dict[str, Any]) -> None:
        chat = update.get("chat") or {}
        chat_id = int(chat.get("id", 0) or 0)
        chat_type = str((chat.get("type") or {}).get("@type", ""))
        store = self._get_chat_store()
        if store is None or not chat_id or chat_id == self.my_id:
            return
        peer = int((chat.get("type") or {}).get("user_id") or 0)
        if chat_type == "chatTypePrivate" and peer == self.my_id:
            store.exclude_chat(chat_id)
            return
        store.upsert_chat(
            chat_id,
            str(chat.get("title") or ""),
            chat_type,
            last_interaction_at=float(
                (chat.get("last_message") or {}).get("date", 0) or time.time()
            ),
            user_id=peer if chat_type == "chatTypePrivate" else 0,
        )

    def _prepare_media(self, file_id: int, kind: str) -> dict[str, Any]:
        """Download and prepare visual/audio payload for a Telegram attachment."""
        try:
            path = self.client.download_file(file_id)
            if path is None:
                return {"note": f"[{kind} unavailable]", "image_url": None, "path": None, "kind": kind}
            from aya.media import prepare_visual

            data = prepare_visual(path, kind=kind)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Telegram %s preparation failed: %s", kind, exc)
            return {"note": f"[{kind} unavailable]", "image_url": None, "path": None, "kind": kind}

        resolved = str(data.get("kind") or kind)
        record = None
        if resolved in {"image", "video", "gif", "sticker"}:
            try:
                from aya.media.vault import get_default_media_vault

                vault = get_default_media_vault()
                record = vault.save_media(str(path), kind=resolved)
                from aya.core.async_bridge import run_coroutine_sync

                run_coroutine_sync(vault.index_record(record), timeout=30.0)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("media vault ingest failed for %s: %s", path, exc)
        image_url = data.get("data_url")
        if kind in {"audio", "voice"} or resolved == "audio":
            text = str(data.get("text") or "").strip()
            note = f"[voice: {text}]" if text else "[voice: no speech]"
        elif kind == "gif" or resolved == "gif":
            duration = data.get("duration") or 0
            note = f"[GIF {duration}s]" if duration else "[GIF]"
        elif kind == "sticker" or resolved == "sticker":
            animated = (
                int(data.get("frames") or 1) > 1
                or data.get("format") in {"lottie", "webm"}
            )
            note = "[animated sticker]" if animated else "[sticker]"
        elif kind == "image" or resolved == "image":
            note = "[photo]"
        else:
            duration = data.get("duration") or 0
            speech = (data.get("speech") or {}).get("text") or ""
            note = f"[video {duration}s"
            if speech:
                note += f", speech: {speech[:400]}"
            note += "]"
        if record is not None:
            # Expose the vault id so the model can send this exact item back.
            note = f"{note} {record.media_id}"
        return {
            "note": note,
            "image_url": image_url,
            "path": str(path),
            "kind": resolved,
        }

    def _record_message(
        self,
        store: TelegramChatStore | None,
        chat_id: int,
        name: str,
        direction: str,
        message: dict[str, Any],
        timestamp: float,
        message_id: int,
        *,
        user_id: int = 0,
        username: str = "",
        text_override: str | None = None,
    ) -> None:
        if store is None:
            return
        reply_to = message.get("reply_to") if isinstance(message.get("reply_to"), dict) else {}
        forward_info = (
            message.get("forward_info")
            if isinstance(message.get("forward_info"), dict)
            else {}
        )
        origin = (
            forward_info.get("origin")
            if isinstance(forward_info.get("origin"), dict)
            else {}
        )
        forward_sender = str(origin.get("sender_name") or "")
        if not forward_sender and int(origin.get("user_id") or 0):
            peer = self._lookup_user(int(origin.get("user_id") or 0))
            forward_sender = display_of(peer) if peer else ""
        store.record_message(
            chat_id,
            name,
            direction,
            str(text_override) if text_override is not None else telegram_dialogue_text(message),
            timestamp=timestamp,
            message_id=message_id,
            user_id=user_id,
            username=username,
            reply_to_id=int(reply_to.get("message_id") or 0),
            is_forwarded=bool(forward_info),
            forward_from_chat_id=int(origin.get("chat_id") or 0),
            forward_sender=forward_sender,
        )
        self._track_contact(chat_id, name, user_id=user_id, username=username)

    def _track_contact(
        self,
        chat_id: int,
        name: str,
        *,
        user_id: int = 0,
        username: str = "",
        call: bool = False,
    ) -> None:
        """Keep the dedicated contact store in step with real activity."""
        peer_id = int(user_id or chat_id or 0)
        if not peer_id or peer_id == 777000:
            return
        try:
            from aya.telegram.contacts import get_default_contact_store

            contacts = get_default_contact_store()
            contacts.ensure(
                peer_id,
                chat_id=int(chat_id),
                username=username,
                display_name=name,
                is_owner=(int(chat_id) == int(self.my_id)),
            )
            contacts.note_activity(peer_id, message=not call, call=call)
        except Exception as exc:  # noqa: BLE001 - contact tracking is best effort
            LOGGER.debug("Could not track contact %s: %s", peer_id, exc)

    def _observe_relationship(
        self,
        store: TelegramChatStore | None,
        chat_id: int,
        direction: str,
        text: str,
        *,
        reactions: str = "",
    ) -> None:
        """Fold one real turn into the relationship profile (best effort)."""
        try:
            from aya.telegram.relationships import get_default_relationship_store

            profile_store = get_default_relationship_store()
            chat = (store.get(chat_id) if store is not None else None) or {}
            owner_id = 0
            try:
                from aya.telegram.control import get_default_control_store

                owner_id = int(
                    get_default_control_store().snapshot().get("owner_id", 0) or 0
                )
            except Exception:  # noqa: BLE001
                pass
            profile_store.ensure(
                chat_id,
                name=str(chat.get("name") or ""),
                username=str(chat.get("username") or ""),
                user_id=int(chat.get("user_id") or chat_id),
                is_owner=bool(owner_id and int(chat_id) == owner_id),
            )
            profile_store.observe(
                chat_id, text, outbound=direction == "outbound", reactions=reactions
            )
            if direction == "inbound" and text.strip():
                self._extract_entities(chat_id, text)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _extract_entities(chat_id: int, text: str) -> None:
        """Mirror what the text states into the shared entity graph (best effort)."""
        body = str(text or "").strip()
        if len(body) < 12:
            return
        try:
            from aya.memory.entities import get_default_memory_graph

            get_default_memory_graph().ingest_text(
                body, source_entry_id=f"tg:{chat_id}", source="telegram"
            )
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------- commands
    def _get_control(self) -> TelegramControlStore:
        if self.control is None:
            self.control = get_default_control_store()
        return self.control

    def _handle_command(self, chat_id: int, text: str) -> None:
        parsed = parse_command(text)
        if parsed is None:
            return
        name, args = parsed
        control = self._get_control()
        lower = args.lower().strip()

        if name in {"start", "help"}:
            self._command_reply(chat_id, HELP_TEXT)
        elif name == "status":
            self._command_reply(chat_id, self._status_text())
        elif name == "whoami":
            self._command_reply(
                chat_id,
                f"Your user id: {self.my_id}\nSaved Messages is always owner.",
            )
        elif name == "mute":
            try:
                minutes = float(args) if args else 60.0
            except ValueError:
                minutes = 60.0
            until = control.mute(minutes)
            self._command_reply(
                chat_id,
                "Muted until "
                + datetime.fromtimestamp(until, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
                + ".",
            )
        elif name == "unmute":
            control.unmute()
            self._command_reply(chat_id, "Replies resumed.")
        elif name == "sleep":
            try:
                minutes = float(args) if args else 480.0
            except ValueError:
                minutes = 480.0
            until = control.enter_sleep(minutes, reason="owner command")
            self._was_sleeping = True
            self._async_api_json(
                "POST",
                "/memory/sleep",
                {"minutes": minutes, "reason": "owner command", "enter_sleep": True},
            )
            self._command_reply(
                chat_id,
                "Sleeping until "
                + datetime.fromtimestamp(until, tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
                + '. Say "up Aya" to wake.',
            )
        elif name == "wake":
            info = control.wake()
            self._was_sleeping = False
            if info.get("was_sleeping"):
                self._async_api_json(
                    "POST",
                    "/memory/wake",
                    {"reason": "owner /wake", "force_diary": True},
                )
            self._command_reply(chat_id, "Awake now.")
        elif name == "auto":
            enabled = self._on_off(
                lower, current=control.auto_reply_enabled()
            )
            if enabled is None:
                self._command_reply(chat_id, "Usage: /auto on|off")
            else:
                control.set_auto_reply(enabled)
                self._command_reply(
                    chat_id, f"Auto-reply {'on' if enabled else 'off'}."
                )
        elif name == "proactive":
            enabled = self._on_off(lower, current=control.proactive_enabled(True))
            if enabled is None:
                self._command_reply(chat_id, "Usage: /proactive on|off")
            else:
                control.set_proactive(enabled)
                self.proactive_enabled = enabled
                self._command_reply(
                    chat_id, f"Proactive messages {'on' if enabled else 'off'}."
                )
        elif name == "groups":
            enabled = self._on_off(lower, current=control.allow_groups(self.respond_in_groups))
            if enabled is None:
                self._command_reply(chat_id, "Usage: /groups on|off")
            else:
                control.set_allow_groups(enabled)
                self.respond_in_groups = enabled
                self._command_reply(
                    chat_id, f"Group replies {'on' if enabled else 'off'}."
                )
        elif name == "allow":
            if not args:
                self._command_reply(chat_id, "Usage: /allow <id|@username> | /allow all")
                return
            if args.strip().lower() in {"all", "*", "everyone"}:
                control.set_allow_all(True)
                self._command_reply(chat_id, "DMs open: anyone can talk to Aya.")
                return
            try:
                ref = control.add_allowed(args)
            except ValueError as exc:
                self._command_reply(chat_id, str(exc))
                return
            control.set_allow_all(False)
            self._command_reply(
                chat_id, f"Allowed: {ref}. Strict allowlist is now on."
            )
        elif name == "deny":
            if not args:
                self._command_reply(chat_id, "Usage: /deny <id|@username>")
                return
            removed = control.remove_allowed(args)
            if not removed:
                self._command_reply(chat_id, "Not in the allowlist.")
            elif control.allow_all():
                self._command_reply(chat_id, f"Removed {args.strip()}.")
            else:
                self._command_reply(
                    chat_id,
                    f"Removed {args.strip()}. "
                    + (
                        "Allowlist is empty, so only you can talk to Aya."
                        if not control.snapshot().get("allowed_users")
                        else "Strict allowlist is still on."
                    ),
                )
        elif name == "allowlist":
            snapshot = control.snapshot()
            refs = snapshot.get("allowed_users") or []
            if snapshot.get("allow_all", True):
                self._command_reply(chat_id, "DMs open: everyone is allowed.")
            else:
                self._command_reply(
                    chat_id,
                    "Allowed: " + (", ".join(refs) if refs else "nobody (owner only)"),
                )
        elif name == "diary":
            if not args:
                self._command_reply(chat_id, "Usage: /diary <query>")
                return
            query = urllib.parse.urlencode({"q": args, "top_k": 3})
            result = self._api_json("GET", f"/memory/diary/search?{query}")
            rows = result.get("results") or []
            if not rows:
                self._command_reply(chat_id, "No matching memories.")
            else:
                lines = [
                    f"[{row.get('entry_id')}] {str(row.get('text') or '')[:300]}"
                    for row in rows
                ]
                self._command_reply(chat_id, "\n\n".join(lines))
        elif name == "forget":
            if not args:
                self._command_reply(chat_id, "Usage: /forget <entry_id>")
                return
            result = self._api_json(
                "DELETE", f"/memory/diary/{urllib.parse.quote(args.strip())}"
            )
            self._command_reply(
                chat_id,
                f"Deleted {args.strip()}."
                if result.get("deleted")
                else "Memory not found.",
            )
        elif name in {"call", "hangup", "calls"}:
            self._handle_call_command(chat_id, name, args)
        else:
            self._command_reply(chat_id, "Unknown command. /help")

    def _handle_call_command(self, chat_id: int, name: str, args: str) -> None:
        """Owner-side call control: `/call <who>`, `/hangup`, `/calls`."""
        bridge = getattr(self, "_call_bridge", None)
        if name == "calls":
            if bridge is None:
                self._command_reply(chat_id, "No calls yet.")
                return
            active = bridge.active_calls()
            if not active:
                self._command_reply(chat_id, "No active calls.")
                return
            self._command_reply(
                chat_id,
                "\n".join(
                    f"{call['call_id']}: {call['name'] or call['user_id']} "
                    f"({'connected' if call['live_ready'] else 'connecting'})"
                    for call in active
                ),
            )
            return
        bridge = self._get_call_bridge()
        if name == "hangup":
            target = args.strip()
            call_id = bridge.call_id_for_user(int(target)) if target.isdigit() else 0
            if not call_id:
                active = bridge.active_calls()
                if len(active) == 1:
                    call_id = int(active[0]["call_id"])
            if not call_id:
                self._command_reply(
                    chat_id,
                    "No matching active call. Use /calls to see them.",
                )
                return
            ended = bridge.hangup(call_id, reason="owner_command")
            self._command_reply(
                chat_id,
                f"Hung up call {call_id}." if ended else f"Could not end call {call_id}.",
            )
            return
        if not args.strip():
            self._command_reply(chat_id, "Usage: /call <@username|id|owner>")
            return
        try:
            call = bridge.place_call(args.strip())
        except Exception as exc:  # noqa: BLE001
            self._command_reply(chat_id, f"Could not call: {exc}")
            return
        call_id = int((call or {}).get("id") or 0)
        self._command_reply(chat_id, f"Calling {args.strip()} (call {call_id}).")

    @staticmethod
    def _on_off(value: str, *, current: bool) -> bool | None:
        if value in {"on", "true", "1", "yes"}:
            return True
        if value in {"off", "false", "0", "no"}:
            return False
        return None if value else not current

    def _status_text(self) -> str:
        control = self._get_control().snapshot()
        vector = self._api_json("GET", "/memory/vector/status")
        muted = control.get("muted")
        lines = [
            "Aya status",
            f"auto-reply: {'on' if control.get('auto_reply', True) else 'off'}",
            f"muted: {'yes' if muted else 'no'}",
            f"sleeping: {'yes' if control.get('sleeping_active') else 'no'}",
            f"proactive: {'on' if control.get('proactive_enabled') else 'off'}",
            f"groups: {'on' if control.get('allow_groups') else 'off'}",
            "allowed: "
            + (
                "everyone"
                if control.get("allow_all", True)
                else (", ".join(control.get("allowed_users") or []) or "nobody")
            ),
            f"diary backend: {vector.get('backend', 'unknown')}",
            f"embedding: {vector.get('provider', 'unknown')}",
            f"indexed memories: {vector.get('indexed_entry_ids', '?')}",
        ]
        if vector.get("last_error"):
            lines.append(f"vector error: {vector['last_error']}")
        return "\n".join(lines)

    def _command_reply(self, chat_id: int, text: str) -> None:
        reply = telegram_plain_text(text)[:4000]
        if not reply:
            return
        try:
            message_id = self.client.send_message(chat_id, reply)
            self._own_sent_ids.add(message_id)
            store = self._get_chat_store()
            if store is not None and not self._is_self_chat(chat_id):
                store.record_message(
                    chat_id,
                    self._chat_name(chat_id),
                    "outbound",
                    reply,
                    message_id=message_id,
                )
            LOGGER.info("sent control reply in chat %s", chat_id)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("could not send control reply in chat %s: %s", chat_id, exc)

    def _api_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        if not self.api_url:
            return {"error": "API URL is not configured"}
        data = (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {"Content-Type": "application/json"}
        from aya.env_config import get_router_settings

        api_key = get_router_settings().api_key
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        request = urllib.request.Request(
            self.api_url.rstrip("/") + path,
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {"error": "invalid response"}
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Telegram control API call failed (%s %s): %s", method, path, exc)
            return {"error": str(exc)}

    def _async_api_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if not self.api_url:
            return
        try:
            self._ensure_executor().submit(self._api_json, method, path, payload)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("async API dispatch failed (%s %s): %s", method, path, exc)

    def _check_scheduled_wake(self) -> None:
        control = self._get_control()
        sleeping_now = control.is_sleeping()
        if self._was_sleeping and not sleeping_now:
            self._was_sleeping = False
            self._sleep_missed.clear()
            self._async_api_json(
                "POST",
                "/memory/wake",
                {"reason": "scheduled wake", "force_diary": True},
            )
        else:
            self._was_sleeping = sleeping_now
    def _ensure_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=max(1, int(self.worker_count)),
                thread_name_prefix="aya-tg-reply",
            )
        return self._executor

    def flush_due_batches(self) -> None:
        """Dispatch all currently due batches; exposed for deterministic tests."""
        self._dispatch_due_batches(
            time.monotonic() + max(0.0, self.batch_quiet_seconds)
        )

    def _dispatch_due_batches(self, now: float) -> None:
        executor = self._ensure_executor()
        for chat_id, (messages, deadline) in list(self._pending.items()):
            if deadline > now or chat_id in self._inflight:
                continue
            for item in messages:
                msg_id = int(item.get("message", {}).get("id", 0) or 0)
                future = self._media_futures.get(msg_id)
                if future is None:
                    continue
                if not future.done():
                    if float(item.get("media_wait_until") or 0) > now:
                        self._pending[chat_id] = (messages, now + 5.0)
                        break
                    self._media_futures.pop(msg_id, None)
                    current_text = str(item.get("text") or "").strip()
                    if not current_text or current_text == "[media]":
                        item["text"] = "[media still processing]"
                    continue
                self._media_futures.pop(msg_id, None)
                try:
                    prepared = future.result()
                except Exception:  # noqa: BLE001
                    prepared = {}
                if isinstance(prepared, dict):
                    note = str(prepared.get("note") or "").strip()
                    image_url = prepared.get("image_url")
                    media_path = prepared.get("path")
                    media_kind = prepared.get("kind")
                else:
                    note = str(prepared or "").strip()
                    image_url = None
                    media_path = None
                    media_kind = None
                if image_url:
                    item["image_url"] = str(image_url)
                if note:
                    current_text = str(item.get("text") or "").strip()
                    if not current_text or current_text == "[media]":
                        item["text"] = note
                    else:
                        item["text"] = f"{current_text}\n{note}".strip()
                    store = self._get_chat_store()
                    if store is not None and msg_id:
                        store.update_message_text(
                            chat_id,
                            msg_id,
                            str(item["text"]),
                            media_path=media_path,
                            media_kind=media_kind,
                        )
            else:
                del self._pending[chat_id]
                self._inflight[chat_id] = executor.submit(
                    self._process_batch, chat_id, messages, self._stop
                )
                LOGGER.info("sending Telegram batch chat=%s messages=%d", chat_id, len(messages))

    def _reap_completed_batches(self) -> None:
        for chat_id, future in list(self._inflight.items()):
            if not future.done():
                continue
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Telegram batch failed in chat %s: %s", chat_id, exc)
            del self._inflight[chat_id]

    def _poll_and_dispatch_proactive(self, now: float) -> None:
        control = self._get_control()
        if not self.proactive_poll_url:
            return
        if control.is_muted() or control.is_sleeping():
            return
        if self.proactive_enabled and control.proactive_enabled(self.proactive_enabled):
            if now >= self._next_proactive_poll:
                self._next_proactive_poll = now + _PROACTIVE_POLL_SECONDS
                if self._proactive_poll_future is None:
                    self._proactive_poll_future = self._ensure_executor().submit(
                        self._fetch_proactive_messages
                    )

        poll_future = self._proactive_poll_future
        if poll_future is not None and poll_future.done():
            try:
                self._proactive_queue.extend(poll_future.result())
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("proactive queue poll failed: %s", exc)
            self._proactive_poll_future = None

        future = self._proactive_future
        if future is not None and future.done():
            try:
                future.result()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("proactive Telegram send failed: %s", exc)
            self._last_proactive_delivery = time.monotonic()
            self._proactive_future = None
        if self._proactive_future is not None or not self._proactive_queue:
            return

        item = self._proactive_queue.popleft()
        is_manual = item.get("source") in {"manual", "timer"}
        if not is_manual:
            if not self.proactive_enabled or not control.proactive_enabled(self.proactive_enabled):
                return
            if now - self._last_proactive_delivery < max(
                0.0, float(self.proactive_global_gap_seconds)
            ):
                self._proactive_queue.appendleft(item)
                return
        try:
            chat_id = int(item.get("chat_id", 0) or 0)
        except (TypeError, ValueError):
            return
        text = str(item.get("text") or "").strip()
        media_path = str(item.get("media_path") or "").strip()
        try:
            reply_to = max(0, int(item.get("reply_to") or 0))
        except (TypeError, ValueError):
            reply_to = 0
        lowered = text.lower()
        if (
            not chat_id
            or (not text and not media_path)
            or lowered.startswith(("[stop]", "[no_reply]"))
            or text.startswith(("<tool", "<function", "<toolcall"))
        ):
            return
        if not is_manual and self._proactive_backoff.get(chat_id, 0.0) > now:
            return
        if not is_manual and (chat_id in self._inflight or chat_id in self._pending):
            self._proactive_queue.append(item)
            return
        if not is_manual:
            store = self._get_chat_store()
            if store is not None:
                chat = store.get(chat_id) or {}
                last_interaction = float(chat.get("last_interaction_at", 0) or 0)
                if last_interaction and (time.time() - last_interaction) < 120.0:
                    return
        if media_path:
            self._proactive_future = self._ensure_executor().submit(
                self._send_media_item, chat_id, item, self._stop, reply_to=reply_to
            )
            return
        self._proactive_future = self._ensure_executor().submit(
            self._send_proactive, chat_id, text, self._stop, manual=is_manual,
            reply_to=reply_to,
        )

    def enqueue_outbox(self, item: dict[str, Any]) -> None:
        """Queue an outbound manual/proactive item directly into the responder."""
        if isinstance(item, dict):
            self._proactive_queue.append(item)

    def _api_auth_headers(self) -> dict[str, str]:
        try:
            from aya.env_config import get_router_settings

            token = get_router_settings().api_key
        except Exception:  # noqa: BLE001
            token = ""
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _resolve_remote_permission(
        self, chat_id: int, decision: str, scope: str
    ) -> str:
        """Resolve a pending harness permission on the core Aya API over HTTP."""
        base = self.api_url.rstrip("/")
        headers = self._api_auth_headers()
        try:
            req = urllib.request.Request(
                f"{base}/v1/harness/permissions/pending",
                headers={"Accept": "application/json", **headers},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return ""
        pending = data.get("permissions") if isinstance(data, dict) else None
        if not isinstance(pending, list) or not pending:
            return ""
        match = next(
            (p for p in pending if int(p.get("chat_id") or 0) == int(chat_id)),
            None,
        )
        if match is None:
            match = pending[0]
        permission_id = str(match.get("permission_id") or "").strip()
        if not permission_id:
            return ""
        try:
            body = json.dumps({"decision": decision, "scope": scope}).encode("utf-8")
            post_req = urllib.request.Request(
                f"{base}/v1/harness/permissions/{urllib.parse.quote(permission_id)}/decision",
                data=body,
                headers={"Content-Type": "application/json", **headers},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=5.0):
                return permission_id
        except Exception:  # noqa: BLE001
            return ""

    def _fetch_proactive_messages(self) -> list[dict[str, Any]]:
        request = urllib.request.Request(
            self.proactive_poll_url,
            headers={"Accept": "application/json", **self._api_auth_headers()},
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=5.0) as response:
            payload = json.loads(response.read().decode("utf-8"))
        messages = payload.get("messages", []) if isinstance(payload, dict) else []
        return [
            item
            for item in messages
            if isinstance(item, dict) and item.get("channel") == "tg"
        ]

    def _send_proactive(
        self,
        chat_id: int,
        text: str,
        stop_event: threading.Event,
        *,
        manual: bool = False,
        reply_to: int = 0,
    ) -> bool:
        try:
            control = self._get_control()
            if control.is_muted() or control.is_sleeping():
                if not manual:
                    self._report_proactive_result(chat_id, False)
                return False
            if not manual and not control.proactive_enabled(self.proactive_enabled):
                self._report_proactive_result(chat_id, False)
                return False
            info = self.client.get_chat_info(chat_id)
            if (info.get("type") or {}).get("@type") != "chatTypePrivate":
                if not manual:
                    self._report_proactive_result(chat_id, False)
                return False
            if not manual and self.my_id and self.client.get_private_peer(chat_id) == self.my_id:
                self._report_proactive_result(chat_id, False)
                return False
            store = self._get_chat_store()
            if not manual and store is not None:
                store.note_proactive_attempt(chat_id)
            delivered = self._human_send(
                chat_id, text, reply_to, "", stop_event, proactive=not manual
            )
            if not manual:
                if not delivered:
                    self._apply_proactive_backoff(chat_id)
                self._report_proactive_result(chat_id, delivered)
            return delivered
        except Exception:
            if not manual:
                self._apply_proactive_backoff(chat_id)
                self._report_proactive_result(chat_id, False)
            raise

    def _send_media_item(
        self,
        chat_id: int,
        item: dict[str, Any],
        stop_event: threading.Event,
        *,
        reply_to: int = 0,
    ) -> bool:
        try:
            control = self._get_control()
            if control.is_muted() or control.is_sleeping():
                return False
            path = str(item.get("media_path") or "")
            kind = str(item.get("media_kind") or "").strip().lower()
            if not path or not Path(path).is_file():
                return False
            caption = str(item.get("caption") or "").strip()
            if kind == "image":
                message_id = self.client.send_photo(
                    chat_id, path, caption=caption, reply_to_message_id=reply_to
                )
            elif kind == "video":
                message_id = self.client.send_video(
                    chat_id, path, caption=caption, reply_to_message_id=reply_to
                )
            elif kind == "gif":
                message_id = self.client.send_animation(
                    chat_id, path, caption=caption, reply_to_message_id=reply_to
                )
            elif kind == "sticker":
                if path.lower().endswith((".webm", ".mp4")):
                    # TDLib inputMessageSticker rejects video stickers; deliver as video.
                    message_id = self.client.send_video(
                        chat_id, path, caption=caption, reply_to_message_id=reply_to
                    )
                else:
                    message_id = self.client.send_sticker(
                        chat_id, path, emoji=caption, reply_to_message_id=reply_to
                    )
            elif kind == "voice":
                duration = 0
                try:
                    from aya.media.processor import video_info

                    duration = int(round(float(video_info(path).get("duration") or 0)))
                except Exception:  # noqa: BLE001
                    duration = 0
                message_id = self.client.send_voice(
                    chat_id,
                    path,
                    caption=caption,
                    duration=duration,
                    reply_to_message_id=reply_to,
                )
            elif kind == "audio":
                message_id = self.client.send_audio(
                    chat_id, path, caption=caption, reply_to_message_id=reply_to
                )
            else:
                return False
            store = self._get_chat_store()
            if store is not None:
                store.record_message(
                    chat_id,
                    self._chat_name(chat_id),
                    "outbound",
                    caption or f"[{kind}]",
                    message_id=message_id,
                )
            LOGGER.info("sent %s media to chat %s (id=%s)", kind, chat_id, message_id)
            return True
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "media send failed kind=%s path=%s: %s", kind, path, exc
            )
            raise

    def _apply_proactive_backoff(self, chat_id: int) -> None:
        interval = max(1.0, float(self.proactive_interval_seconds))
        self._proactive_backoff[chat_id] = time.monotonic() + interval
        store = self._get_chat_store()
        if store is not None:
            store.note_proactive_failure(chat_id, time.time() + interval)

    def _report_proactive_result(self, chat_id: int, success: bool) -> None:
        if not self.proactive_result_url:
            return
        try:
            payload = json.dumps(
                {"channel": "tg", "chat_id": chat_id, "success": bool(success)}
            ).encode("utf-8")
            request = urllib.request.Request(
                self.proactive_result_url,
                data=payload,
                headers={"Content-Type": "application/json", **self._api_auth_headers()},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=3.0):
                pass
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("could not report proactive delivery outcome: %s", exc)

    def _get_chat_store(self) -> TelegramChatStore | None:
        return self.chat_store

    def _chat_name(self, chat_id: int) -> str:
        try:
            return str(self.client.get_chat_info(chat_id).get("title") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _process_batch(
        self,
        chat_id: int,
        messages: list[dict[str, Any]],
        stop_event: threading.Event | None = None,
    ) -> bool:
        stop_event = stop_event or self._stop
        content: list[dict[str, Any]] = []
        text_for_delay: list[str] = []
        ordered_messages = sorted(
            messages,
            key=lambda entry: (
                int(entry["message"].get("date", 0) or 0),
                int(entry["message"].get("id", 0) or 0),
            ),
        )
        # Quote-reply only a single inbound message. Quoting one line of a
        # multi-message batch anchors the answer to the wrong bubble.
        reply_to = (
            int(ordered_messages[-1]["message"].get("id", 0) or 0)
            if len(ordered_messages) == 1
            else 0
        )
        msg_ids = [
            int((entry.get("message") or {}).get("id", 0) or 0)
            for entry in ordered_messages
        ]
        if any(mid > 0 for mid in msg_ids) and hasattr(self.client, "view_messages"):
            self._sleep(random.uniform(0.35, 0.9), stop_event)
            try:
                self.client.view_messages(chat_id, msg_ids)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("mark read failed for chat %s: %s", chat_id, exc)
        batch_images: list[tuple[str, str]] = []
        for idx, item in enumerate(ordered_messages, start=1):
            message = item["message"]
            msg_date = int(message.get("date", 0) or 0)
            text = str(item.get("text") or "").strip()
            sender = str(item.get("sender") or "Telegram user")
            content.append(
                {"type": "text", "text": batch_line(sender, text, msg_date)}
            )
            if item.get("image_url"):
                label = f"#{idx}"
                if text:
                    label = f"#{idx} {text[:36]}"
                batch_images.append((label, str(item["image_url"])))
            if text:
                text_for_delay.append(text)
        if len(batch_images) > 1:
            from aya.media.processor import combine_image_data_urls

            combined_url = combine_image_data_urls(batch_images)
            if combined_url:
                content.append(
                    {
                        "type": "text",
                        "text": f"[combined contact sheet of {len(batch_images)} images from this batch, labeled #1..#{len(batch_images)}]",
                    }
                )
                content.append(
                    {"type": "image_url", "image_url": {"url": combined_url}}
                )
            else:
                for _, url in batch_images:
                    content.append({"type": "image_url", "image_url": {"url": url}})
        elif len(batch_images) == 1:
            content.append(
                {"type": "image_url", "image_url": {"url": batch_images[0][1]}}
            )
        if not content or stop_event.is_set():
            return False
        reply = self.respond(chat_id, content)
        if not reply.strip():
            LOGGER.warning("brain returned empty reply for chat %s, staying silent", chat_id)
            return False
        if reply.strip().lower().startswith(("[stop]", "[no_reply]")):
            LOGGER.info("brain chose silence for chat %s", chat_id)
            return False
        if stop_event.is_set():
            return False
        LOGGER.info("brain reply %d chars for chat %s", len(reply), chat_id)
        return self._human_send(
            chat_id, reply, reply_to, " ".join(text_for_delay), stop_event
        )

    # -------------------------------------------------------------- helpers
    def _is_self_chat(self, chat_id: int) -> bool:
        """True for Saved Messages (private chat with yourself)."""
        return (
            self.my_id != 0
            and self.client.get_chat_type(chat_id) == "chatTypePrivate"
            and self.client.get_private_peer(chat_id) == self.my_id
        )

    def _lookup_user(self, user_id: int) -> TdUser | None:
        if not user_id:
            return None
        cached = self._user_cache.get(user_id)
        if cached is not None:
            return cached
        try:
            user = self.client.get_user(user_id)
        except Exception:  # noqa: BLE001
            return None
        if len(self._user_cache) > 500:
            self._user_cache.clear()
        self._user_cache[user_id] = user
        return user

    def _who(self, user_id: int) -> str:
        user = self._lookup_user(user_id)
        return display_of(user) if user else f"id {user_id}"

    def _sleep(
        self, seconds: float, stop_event: threading.Event | None = None
    ) -> None:
        if seconds > 0 and self.delay_scale > 0:
            (stop_event or self._stop).wait(seconds * self.delay_scale)

    def _human_send(
        self,
        chat_id: int,
        reply: str,
        reply_to: int,
        source_text: str = "",
        stop_event: threading.Event | None = None,
        *,
        proactive: bool = False,
        action: str = _TypingAction,
    ) -> bool:
        stop_event = stop_event or self._stop
        parts = split_reply_parts(reply)
        if (
            not parts
            or str(reply).strip().lower().startswith(("[stop]", "[no_reply]"))
            or stop_event.is_set()
        ):
            return False
        self._sleep(random.uniform(0.3, 0.8), stop_event)
        for index, part in enumerate(parts):
            if stop_event.is_set():
                return False
            if action == _TypingAction and len(part) <= 8:
                self._sleep(random.uniform(0.25, 0.6), stop_event)
            else:
                total = (
                    compute_delay(part or source_text, base=0.4, cps=24.0, cap=5.0)
                    * random.uniform(0.85, 1.15)
                    * self.delay_scale
                )
                start = time.time()
                while True:
                    if stop_event.is_set():
                        return False
                    self.client.send_chat_action(chat_id, action)
                    remaining = total - (time.time() - start)
                    if remaining <= 0:
                        break
                    stop_event.wait(min(_ACTION_TTL, remaining))
            message_id = self.client.send_message(
                chat_id,
                part,
                reply_to_message_id=reply_to if index == 0 else 0,
            )
            self._own_sent_ids.add(message_id)
            store = self._get_chat_store()
            if store is not None and not self._is_self_chat(chat_id):
                store.record_message(
                    chat_id,
                    self._chat_name(chat_id),
                    "outbound",
                    part,
                    message_id=message_id,
                    proactive=proactive,
                )
            LOGGER.info(
                "sent reply part %d/%d in chat %s (%d chars)",
                index + 1,
                len(parts),
                chat_id,
                len(part),
            )
            if index + 1 < len(parts):
                self._sleep(random.uniform(0.45, 0.95), stop_event)
        if len(self._own_sent_ids) > 500:
            self._own_sent_ids = set(list(self._own_sent_ids)[-250:])
        return True


__all__ = [
    "AutoResponder",
    "compute_delay",
    "display_of",
    "extract_text",
    "is_wake_phrase",
    "make_brain_responder",
    "normalize_separators",
    "sender_user_id",
    "telegram_dialogue_text",
    "telegram_plain_text",
]
