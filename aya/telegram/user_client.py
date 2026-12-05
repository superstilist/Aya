"""TDLib user-account client with a persistent local session.

Normal Telegram *user* login (phone + login code + optional 2FA password),
NOT a bot — no Bot API involved.

Auth state lives in one fixed database directory (default
``./sessions/telegram_user``). The first launch walks the TDLib
authorization states and prompts for each credential exactly when TDLib
asks for it; later launches reuse the same directory and TDLib restores
the session straight to ``authorizationStateReady`` without any prompts.

Transport is the ``tdjson`` wheel (raw TDLib C API); no native build needed.
"""

from __future__ import annotations

import json
import logging
import platform
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aya.telegram.config import DEFAULT_DB_DIR, TelegramConfigError

LOGGER = logging.getLogger("aya.telegram")

_APP_VERSION = "1.0"


class TelegramAuthError(Exception):
    """Raised for auth failures, timeouts and unsupported states."""


@dataclass(frozen=True)
class TdUser:
    id: int
    first_name: str = ""
    last_name: str = ""
    username: str = ""


def _image_dimensions(path: str | Path) -> tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except Exception:  # noqa: BLE001
        return 0, 0


class TelegramUserClient:
    """Minimal TDLib client: persistent auth, identity, send-as-user."""

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        database_directory: str | Path = DEFAULT_DB_DIR,
        *,
        td: Any | None = None,
    ) -> None:
        if not api_id or not api_hash:
            raise TelegramConfigError("api_id and api_hash are required")
        self._api_id = int(api_id)
        self._api_hash = api_hash
        self._db_dir = Path(database_directory)
        self._db_dir.mkdir(parents=True, exist_ok=True)
        if td is None:
            from tdjson import tdjson_ext as td
        self._td = td
        self._client_id: int | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._updates: queue.Queue[dict[str, Any]] = queue.Queue()
        self._known_chat_ids: set[int] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._chat_cache: dict[int, dict[str, Any]] = {}

    # ------------------------------------------------------------ lifecycle
    def connect(self) -> None:
        """Create the TDLib client and start the receive pump (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        # Silence the TDLib C++ chatter (Client.cpp Begin/End wait lines)
        # before creating the client. Best-effort: fakes in tests lack it.
        try:
            execute = getattr(self._td, "td_execute", None)
            if execute is not None:
                execute(
                    json.dumps(
                        {"@type": "setLogVerbosityLevel", "new_verbosity_level": 1}
                    ).encode("utf-8")
                )
        except Exception:  # noqa: BLE001
            pass
        self._client_id = self._td.td_create_client_id()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._pump, name="tdlib-receive", daemon=True
        )
        self._thread.start()

    def _pump(self) -> None:
        while not self._stop.is_set():
            try:
                raw = self._td.td_receive(1.0)
            except Exception as exc:  # noqa: BLE001
                LOGGER.debug("td_receive failed: %s", exc)
                continue
            if not raw:
                continue
            try:
                obj = json.loads(bytes(raw).decode("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("@type") == "updateNewChat":
                chat = obj.get("chat") or {}
                chat_id = int(chat.get("id", 0) or 0)
                if chat_id:
                    self._known_chat_ids.add(chat_id)
                    self._chat_cache[chat_id] = chat
            extra = obj.get("@extra")
            if extra is not None:
                with self._lock:
                    box = self._pending.pop(extra, None)
                if box is not None:
                    box["result"] = obj
                    box["event"].set()
                continue
            self._updates.put(obj)

    def call(self, request: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        """Send a request and wait for its matching response (raises on error)."""
        if self._client_id is None:
            raise TelegramAuthError("client not connected")
        extra = uuid.uuid4().hex
        box: dict[str, Any] = {"event": threading.Event(), "result": None}
        with self._lock:
            self._pending[extra] = box
        payload = dict(request)
        payload["@extra"] = extra
        self._td.td_send(self._client_id, json.dumps(payload).encode("utf-8"))
        if not box["event"].wait(timeout):
            with self._lock:
                self._pending.pop(extra, None)
            raise TelegramAuthError(
                f"timed out waiting for {request.get('@type', 'request')}"
            )
        result = box["result"] or {}
        if result.get("@type") == "error":
            raise TelegramAuthError(
                f"{request.get('@type', 'request')} failed: "
                f"{result.get('message', 'unknown error')} "
                f"(code {result.get('code', '?')})"
            )
        return result

    def close(self, timeout: float = 30.0) -> None:
        """Close TDLib WITHOUT logging out — the session stays on disk."""
        try:
            if self._client_id is not None and self._thread is not None:
                self._td.td_send(
                    self._client_id, json.dumps({"@type": "close"}).encode("utf-8")
                )
                deadline = time.time() + timeout
                while time.time() < deadline:
                    try:
                        obj = self._updates.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    if (
                        obj.get("@type") == "updateAuthorizationState"
                        and (obj.get("authorization_state") or {}).get("@type")
                        == "authorizationStateClosed"
                    ):
                        break
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("close failed: %s", exc)
        finally:
            self._stop.set()
            thread, self._thread = self._thread, None
            if thread is not None:
                thread.join(timeout=10)

    def __enter__(self) -> "TelegramUserClient":
        self.connect()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ auth
    def _wait_auth_state(self, timeout: float = 600.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        last_note = time.time()
        silence_since = time.time()
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TelegramAuthError(
                    "timed out waiting for authorization state "
                    "(TDLib sent nothing — is another app instance holding "
                    f"{self._db_dir} open?)"
                )
            try:
                obj = self._updates.get(timeout=min(remaining, 5.0))
            except queue.Empty:
                now = time.time()
                if now - last_note >= 30:
                    LOGGER.info("still waiting for Telegram authorization state...")
                    last_note = now
                if now - silence_since >= 10:
                    # TDLib went quiet: poke it. The answer comes back as a
                    # direct call response (never pollutes the update queue).
                    silence_since = now
                    try:
                        probe = self.call(
                            {"@type": "getAuthorizationState"},
                            timeout=min(remaining, 10.0),
                        )
                    except TelegramAuthError:
                        continue
                    if str(probe.get("@type", "")).startswith("authorizationState"):
                        return probe
                continue
            silence_since = time.time()
            if obj.get("@type") == "updateAuthorizationState":
                return obj.get("authorization_state") or {}
            LOGGER.debug("ignoring pre-auth update: %s", obj.get("@type"))

    def _set_parameters(self) -> None:
        self.call(
            {
                "@type": "setTdlibParameters",
                "api_id": self._api_id,
                "api_hash": self._api_hash,
                "device_model": "Aya",
                "system_version": f"{platform.system()} {platform.release()}",
                "application_version": _APP_VERSION,
                "system_language_code": "en",
                "database_directory": str(self._db_dir),
                "files_directory": str(self._db_dir / "files"),
                "database_encryption_key": "",
                "use_test_dc": False,
                "use_file_database": True,
                "use_chat_info_database": True,
                "use_message_database": True,
                "use_secret_chats": False,
            },
            timeout=60.0,
        )

    def ensure_authorized(
        self,
        *,
        phone_provider: Callable[[], str] | None = None,
        code_provider: Callable[[], str] | None = None,
        password_provider: Callable[[str], str] | None = None,
        state_timeout: float = 600.0,
    ) -> bool:
        """Drive the TDLib auth machine until ``authorizationStateReady``.

        Each credential is requested from its provider only when TDLib
        actually reports the matching state. Returns True when ready.
        """
        self.connect()
        pending: list[dict[str, Any]] = []
        # Grace period first: a healthy TDLib emits its state almost
        # instantly, and using the natural update avoids seeing the same
        # state twice (query answer + queued update).
        try:
            pending.append(self._wait_auth_state(timeout=5.0))
        except TelegramAuthError:
            pass
        if not pending:
            # TDLib stayed quiet (the reported hang): poke it directly.
            # Fails fast with a clear error when the transport is dead,
            # instead of hanging silently in the wait loop below.
            try:
                initial = self.call({"@type": "getAuthorizationState"}, timeout=30.0)
                if str(initial.get("@type", "")).startswith("authorizationState"):
                    pending.append(initial)
            except TelegramAuthError:
                pass  # fall through to the update wait loop
        acted: str | None = None
        while True:
            if pending:
                state = pending.pop(0)
            else:
                state = self._wait_auth_state(state_timeout)
            st = state.get("@type", "")
            if st in (
                "authorizationStateWaitTdlibParameters",
                "authorizationStateWaitPhoneNumber",
                "authorizationStateWaitCode",
                "authorizationStateWaitPassword",
            ):
                if st == acted:
                    # TDLib emits a state only when it CHANGES, so a repeat
                    # of the state we already acted on is always a stale
                    # duplicate (query answer + queued update, or a re-probe).
                    # Acting twice breaks: duplicate setTdlibParameters and
                    # duplicate code checks fail with 400.
                    LOGGER.debug("ignoring duplicate authorization state: %s", st)
                    continue
                acted = st
            if st == "authorizationStateReady":
                LOGGER.info("telegram authorizationStateReady")
                return True
            if st == "authorizationStateWaitTdlibParameters":
                self._set_parameters()
                continue
            if st == "authorizationStateWaitPhoneNumber":
                if phone_provider is None:
                    raise TelegramAuthError("phone number required but no provider given")
                phone = (phone_provider() or "").strip()
                if not phone:
                    raise TelegramAuthError("empty phone number")
                self.call({"@type": "setAuthenticationPhoneNumber", "phone_number": phone})
                continue
            if st == "authorizationStateWaitCode":
                if code_provider is None:
                    raise TelegramAuthError("login code required but no provider given")
                code = (code_provider() or "").strip().replace(" ", "")
                if not code:
                    raise TelegramAuthError("empty login code")
                self.call({"@type": "checkAuthenticationCode", "code": code})
                continue
            if st == "authorizationStateWaitPassword":
                if password_provider is None:
                    raise TelegramAuthError("2FA password required but no provider given")
                hint = str(state.get("password_hint", ""))
                password = password_provider(hint) or ""
                if not password:
                    raise TelegramAuthError("empty 2FA password")
                self.call({"@type": "checkAuthenticationPassword", "password": password})
                continue
            if st in (
                "authorizationStateLoggingOut",
                "authorizationStateClosing",
                "authorizationStateClosed",
            ):
                raise TelegramAuthError(f"session ended during auth: {st}")
            if st == "authorizationStateWaitRegistration":
                raise TelegramAuthError(
                    "phone number is not registered on Telegram — "
                    "register it in an official app first, then retry"
                )
            if st == "authorizationStateWaitOtherDeviceConfirm":
                raise TelegramAuthError(
                    "Telegram asks for QR/other-device confirmation, "
                    "which phone-code login cannot satisfy"
                )
            raise TelegramAuthError(f"unsupported authorization state: {st or state}")

    # --------------------------------------------------------------- identity
    def get_me(self) -> TdUser:
        """Return the authorized user (proves which account was restored)."""
        me = self.call({"@type": "getMe"})
        usernames = me.get("usernames") or {}
        actives = usernames.get("active_usernames") or []
        username = usernames.get("editable_username") or (actives[0] if actives else "")
        return TdUser(
            id=int(me.get("id", 0)),
            first_name=str(me.get("first_name", "")),
            last_name=str(me.get("last_name", "")),
            username=str(username or ""),
        )

    # ------------------------------------------------------------------ speak
    def _send_content(
        self,
        chat_id: int | str,
        input_content: dict[str, Any],
        timeout: float = 60.0,
        *,
        reply_to_message_id: int = 0,
    ) -> int:
        request: dict[str, Any] = {
            "@type": "sendMessage",
            "chat_id": int(chat_id),
            "input_message_content": input_content,
        }
        if reply_to_message_id:
            request["reply_to"] = {
                "@type": "inputMessageReplyToMessage",
                "message_id": int(reply_to_message_id),
            }
        res = self.call(request, timeout=timeout)
        return int(res.get("id", 0))

    @staticmethod
    def _formatted_text(text: str) -> dict[str, Any]:
        return {"@type": "formattedText", "text": str(text or ""), "entities": []}

    @staticmethod
    def _local_input_file(path: str | Path) -> dict[str, Any]:
        file_path = Path(path).expanduser()
        if not file_path.is_file():
            raise TelegramAuthError(f"media file not found: {file_path}")
        return {"@type": "inputFileLocal", "path": str(file_path)}

    def send_message(
        self,
        chat_id: int | str,
        text: str,
        timeout: float = 60.0,
        *,
        reply_to_message_id: int = 0,
    ) -> int:
        """Send a text message as the user account. Returns the message id."""
        if not str(text).strip():
            raise TelegramAuthError("cannot send an empty message")
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessageText",
                "text": self._formatted_text(text),
                "disable_web_page_preview": True,
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def send_photo(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str = "",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        width, height = _image_dimensions(path)
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessagePhoto",
                "photo": {
                    "@type": "inputPhoto",
                    "photo": self._local_input_file(path),
                    "width": width,
                    "height": height,
                },
                "caption": self._formatted_text(caption),
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def send_video(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str = "",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        width, height = _image_dimensions(path)
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessageVideo",
                "video": {
                    "@type": "inputVideo",
                    "video": self._local_input_file(path),
                    "supports_streaming": True,
                    "width": width,
                    "height": height,
                },
                "caption": self._formatted_text(caption),
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def send_animation(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str = "",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        width, height = _image_dimensions(path)
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessageAnimation",
                "animation": {
                    "@type": "inputAnimation",
                    "animation": self._local_input_file(path),
                    "width": width,
                    "height": height,
                },
                "caption": self._formatted_text(caption),
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def send_sticker(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        emoji: str = "",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        width, height = _image_dimensions(path)
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessageSticker",
                "sticker": {
                    "@type": "inputSticker",
                    "sticker": self._local_input_file(path),
                    "width": width,
                    "height": height,
                },
                "emoji": str(emoji or ""),
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def send_voice(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str = "",
        duration: int = 0,
        waveform: bytes = b"",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        content: dict[str, Any] = {
            "@type": "inputMessageVoiceNote",
            "voice_note": {
                "@type": "inputVoiceNote",
                "voice_note": self._local_input_file(path),
                "duration": max(0, int(duration or 0)),
            },
            "caption": self._formatted_text(caption),
        }
        if waveform:
            import base64

            content["voice_note"]["waveform"] = base64.b64encode(waveform).decode("ascii")
        try:
            return self._send_content(
                chat_id,
                content,
                timeout=timeout,
                reply_to_message_id=reply_to_message_id,
            )
        except TelegramAuthError as exc:
            if "Unknown" not in str(exc) and "inputVoiceNote" not in str(exc):
                raise
            # Older TDLib schema puts voice_note directly on inputMessageVoiceNote.
            legacy: dict[str, Any] = {
                "@type": "inputMessageVoiceNote",
                "voice_note": self._local_input_file(path),
                "duration": max(0, int(duration or 0)),
                "caption": self._formatted_text(caption),
            }
            if waveform:
                import base64

                legacy["waveform"] = base64.b64encode(waveform).decode("ascii")
            return self._send_content(
                chat_id,
                legacy,
                timeout=timeout,
                reply_to_message_id=reply_to_message_id,
            )

    def send_audio(
        self,
        chat_id: int | str,
        path: str | Path,
        *,
        caption: str = "",
        duration: int = 0,
        title: str = "",
        performer: str = "",
        reply_to_message_id: int = 0,
        timeout: float = 120.0,
    ) -> int:
        return self._send_content(
            chat_id,
            {
                "@type": "inputMessageAudio",
                "audio": self._local_input_file(path),
                "duration": max(0, int(duration or 0)),
                "title": str(title or ""),
                "performer": str(performer or ""),
                "caption": self._formatted_text(caption),
            },
            timeout=timeout,
            reply_to_message_id=reply_to_message_id,
        )

    def create_call(self, user_id: int, *, is_video: bool = False) -> dict[str, Any]:
        """Start an outgoing Telegram 1-on-1 call."""
        return self.call(
            {
                "@type": "createCall",
                "user_id": int(user_id),
                "protocol": {
                    "@type": "callProtocol",
                    "udp_p2p": True,
                    "udp_reflector": True,
                    "min_layer": 65,
                    "max_layer": 110,
                    "library_versions": ["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
                },
                "is_video": bool(is_video),
            }
        )

    def accept_call(
        self,
        call_id: int,
        *,
        protocol: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Accept an incoming Telegram call."""
        proto = dict(protocol) if isinstance(protocol, dict) and protocol else {
            "@type": "callProtocol",
            "udp_p2p": True,
            "udp_reflector": True,
            "min_layer": 65,
            "max_layer": 110,
            "library_versions": ["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
        }
        supported_versions = {"13.0.0", "12.0.0", "9.0.0", "8.0.0"}
        filtered = [v for v in (proto.get("library_versions") or []) if v in supported_versions]
        proto["library_versions"] = filtered or ["13.0.0", "12.0.0", "9.0.0", "8.0.0"]
        proto.setdefault("@type", "callProtocol")
        return self.call(
            {
                "@type": "acceptCall",
                "call_id": int(call_id),
                "protocol": proto,
            }
        )

    def send_call_signaling_data(self, call_id: int, data: bytes) -> dict[str, Any]:
        """Forward WebRTC signaling bytes for an active call through TDLib."""
        import base64

        return self.call(
            {
                "@type": "sendCallSignalingData",
                "call_id": int(call_id),
                "data": base64.b64encode(data).decode("ascii"),
            }
        )

    def discard_call(
        self,
        call_id: int,
        *,
        is_disconnected: bool = False,
        duration: int = 0,
    ) -> dict[str, Any]:
        """End or decline a Telegram call."""
        return self.call(
            {
                "@type": "discardCall",
                "call_id": int(call_id),
                "is_disconnected": bool(is_disconnected),
                "duration": max(0, int(duration or 0)),
                "is_video": False,
                "connection_id": 0,
            }
        )

    # ------------------------------------------------- incoming + human touch
    def view_messages(
        self,
        chat_id: int | str,
        message_ids: list[int],
        *,
        force_read: bool = True,
    ) -> bool:
        """Mark TDLib messages in a chat as read (best effort)."""
        ids = [int(mid) for mid in message_ids if int(mid or 0) > 0]
        if self._client_id is None or not ids:
            return False
        try:
            self.call(
                {
                    "@type": "viewMessages",
                    "chat_id": int(chat_id),
                    "message_ids": ids,
                    "force_read": bool(force_read),
                },
                timeout=15.0,
            )
            return True
        except TelegramAuthError as exc:
            LOGGER.debug("viewMessages failed for chat %s: %s", chat_id, exc)
            return False
    def get_message(self, chat_id: int | str, message_id: int | str) -> dict[str, Any]:
        """Fetch one message by id (raises on error / missing)."""
        return self.call(
            {
                "@type": "getMessage",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
            }
        )

    def get_messages(self, chat_id: int | str, message_ids: list[int]) -> list[dict[str, Any]]:
        """Fetch several messages; TDLib drops the ones that are gone."""
        ids = [int(mid) for mid in message_ids if int(mid or 0) > 0]
        if not ids:
            return []
        result = self.call(
            {"@type": "getMessages", "chat_id": int(chat_id), "message_ids": ids},
            timeout=30.0,
        )
        rows = result.get("messages") if isinstance(result, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def get_chat_history(
        self,
        chat_id: int | str,
        *,
        from_message_id: int = 0,
        offset: int = 0,
        limit: int = 100,
        only_local: bool = False,
    ) -> list[dict[str, Any]]:
        """Read a window of real Telegram history (newest-first when reversed)."""
        result = self.call(
            {
                "@type": "getChatHistory",
                "chat_id": int(chat_id),
                "from_message_id": int(from_message_id or 0),
                "offset": max(0, int(offset or 0)),
                "limit": max(1, min(int(limit or 50), 100)),
                "only_local": bool(only_local),
            },
            timeout=30.0,
        )
        rows = result.get("messages") if isinstance(result, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def delete_messages(
        self,
        chat_id: int | str,
        message_ids: list[int],
        *,
        revoke: bool = True,
    ) -> bool:
        """Delete messages; ``revoke`` also removes them for the other side."""
        ids = [int(mid) for mid in message_ids if int(mid or 0) > 0]
        if not ids:
            return False
        self.call(
            {
                "@type": "deleteMessages",
                "chat_id": int(chat_id),
                "message_ids": ids,
                "revoke": bool(revoke),
            }
        )
        return True

    def edit_message_text(
        self, chat_id: int | str, message_id: int | str, text: str
    ) -> dict[str, Any]:
        """Replace the text of an own message."""
        return self.call(
            {
                "@type": "editMessageText",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "input_message_content": {
                    "@type": "inputMessageText",
                    "text": self._formatted_text(str(text or "")),
                },
            },
            timeout=20.0,
        )

    def forward_messages(
        self,
        chat_id: int | str,
        from_chat_id: int | str,
        message_ids: list[int],
    ) -> dict[str, Any]:
        """Forward messages into a chat (keeps the original sender tag)."""
        ids = [int(mid) for mid in message_ids if int(mid or 0) > 0]
        return self.call(
            {
                "@type": "forwardMessages",
                "chat_id": int(chat_id),
                "from_chat_id": int(from_chat_id),
                "message_ids": ids,
            },
            timeout=30.0,
        )

    def set_reaction(
        self,
        chat_id: int | str,
        message_id: int | str,
        reaction: str = "",
        *,
        big: bool = False,
    ) -> bool:
        """Set (or clear, with an empty reaction) a reaction on a message.

        TDLib builds differ: newer ones expose ``setMessageReaction`` and
        ``reactionTypeEmpty``, older ones only the
        ``addMessageReaction``/``removeMessageReaction`` pair. Try the modern
        calls first and fall back piece by piece when a class is unknown.
        """
        emoji = str(reaction or "").strip()
        reaction_type: dict[str, Any] = (
            {"@type": "reactionTypeEmoji", "emoji": emoji}
            if emoji
            else {"@type": "reactionTypeEmpty"}
        )
        payload: dict[str, Any] = {
            "@type": "setMessageReaction",
            "chat_id": int(chat_id),
            "message_id": int(message_id),
            "reaction_type": reaction_type,
        }
        if big:
            payload["is_big"] = True
        try:
            self.call(payload)
            return True
        except TelegramAuthError as exc:
            if "Unknown class" not in str(exc):
                raise

        if emoji:
            legacy: dict[str, Any] = {
                "@type": "addMessageReaction",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "reaction_type": reaction_type,
            }
            if big:
                legacy["is_big"] = True
                legacy["update_recent_reactions"] = True
            self.call(legacy)
            return True

        # Legacy clear: some builds have no reactionTypeEmpty, so remove the
        # reaction Aya actually chose on that message.
        try:
            self.call(
                {
                    "@type": "removeMessageReaction",
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "reaction_type": reaction_type,
                }
            )
            return True
        except TelegramAuthError as exc:
            if "Unknown class" not in str(exc):
                raise
        chosen = self._chosen_reaction_type(chat_id, message_id)
        if chosen is None:
            return False
        self.call(
            {
                "@type": "removeMessageReaction",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "reaction_type": chosen,
            }
        )
        return True

    def _chosen_reaction_type(
        self, chat_id: int | str, message_id: int | str
    ) -> dict[str, Any] | None:
        """Return the reaction type Aya has chosen on a message, if any."""
        try:
            message = self.get_message(chat_id, message_id)
        except Exception:  # noqa: BLE001 - best effort lookup
            return None
        info = message.get("interaction_info") if isinstance(message, dict) else None
        reactions = (info or {}).get("reactions")
        # messageInteractionInfo.reactions is a messageReactions object that
        # itself carries the list; accept a bare list for older shapes too.
        items = reactions.get("reactions") if isinstance(reactions, dict) else reactions
        for item in items or []:
            if not isinstance(item, dict) or not item.get("is_chosen"):
                continue
            chosen = item.get("type") or {}
            kind = chosen.get("@type")
            if kind == "reactionTypeEmoji":
                return {
                    "@type": "reactionTypeEmoji",
                    "emoji": str(chosen.get("emoji") or ""),
                }
            if kind == "reactionTypeCustomEmoji":
                return {
                    "@type": "reactionTypeCustomEmoji",
                    "custom_emoji_id": str(chosen.get("custom_emoji_id") or ""),
                }
            if kind == "reactionTypePaid":
                return {"@type": "reactionTypePaid"}
        return None

    def available_reactions(
        self, chat_id: int | str, message_id: int | str, *, row_size: int = 20
    ) -> list[str]:
        """Emojis Telegram accepts as a reaction on this message."""
        result = self.call(
            {
                "@type": "getMessageAvailableReactions",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "row_size": max(1, min(int(row_size), 50)),
            },
            timeout=30.0,
        )
        emojis: list[str] = []
        for row in result.get("top_reactions") or []:
            kind = (row or {}).get("type") or {}
            if kind.get("@type") == "reactionTypeEmoji":
                emoji = str(kind.get("emoji") or "")
                if emoji:
                    emojis.append(emoji)
        return emojis

    def pin_message(
        self,
        chat_id: int | str,
        message_id: int | str,
        *,
        disable_notification: bool = True,
    ) -> bool:
        self.call(
            {
                "@type": "pinChatMessage",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
                "disable_notification": bool(disable_notification),
            }
        )
        return True

    def unpin_message(self, chat_id: int | str, message_id: int | str) -> bool:
        self.call(
            {
                "@type": "unpinChatMessage",
                "chat_id": int(chat_id),
                "message_id": int(message_id),
            }
        )
        return True

    def unpin_all_messages(self, chat_id: int | str) -> bool:
        self.call(
            {"@type": "unpinAllChatMessages", "chat_id": int(chat_id)}
        )
        return True

    def poll_update(self, timeout: float = 1.0) -> dict[str, Any] | None:
        """Return the next TDLib update, or None on timeout.

        Public feed for loops (e.g. the auto-responder) that watch incoming
        messages. Never raises on empty.
        """
        try:
            return self._updates.get(timeout=timeout)
        except queue.Empty:
            return None

    def send_chat_action(
        self, chat_id: int | str, action: str = "chatActionTyping"
    ) -> None:
        """Show e.g. "typing..." in a chat, like a real user. Best-effort."""
        if self._client_id is None:
            return
        try:
            self.call(
                {
                    "@type": "sendChatAction",
                    "chat_id": int(chat_id),
                    "action": {"@type": action},
                },
                timeout=10.0,
            )
        except TelegramAuthError:
            pass

    def get_user(self, user_id: int | str) -> TdUser:
        """Resolve a user id to names (who wrote to Aya)."""
        user = self.call({"@type": "getUser", "user_id": int(user_id)})
        usernames = user.get("usernames") or {}
        actives = usernames.get("active_usernames") or []
        username = usernames.get("editable_username") or (
            actives[0] if actives else ""
        )
        return TdUser(
            id=int(user.get("id", user_id) or 0),
            first_name=str(user.get("first_name", "")),
            last_name=str(user.get("last_name", "")),
            username=str(username or ""),
        )

    def get_chat_type(self, chat_id: int | str) -> str:
        """Return the chat type (e.g. chatTypePrivate), "" when unknown."""
        chat = self.get_chat_info(chat_id)
        return str((chat.get("type") or {}).get("@type", ""))

    def get_chat_info(self, chat_id: int | str) -> dict[str, Any]:
        """Return cached chat metadata without requesting any message/read state."""
        cid = int(chat_id)
        cached = self._chat_cache.get(cid)
        if cached is not None:
            return dict(cached)
        try:
            chat = self.call({"@type": "getChat", "chat_id": cid})
        except TelegramAuthError:
            return {}
        self._chat_cache[cid] = chat
        return dict(chat)

    def download_file(
        self, file_id: int | str, *, timeout: float = 90.0
    ) -> Path | None:
        """Download a TDLib file and return its local path (best effort)."""
        fid = int(file_id)
        try:
            result = self.call(
                {"@type": "downloadFile", "file_id": fid, "priority": 16},
                timeout=timeout,
            )
            file_info = result.get("file") or result
            local = file_info.get("local") or {}
            deadline = time.time() + max(1.0, timeout)
            while not local.get("is_downloading_completed"):
                if time.time() >= deadline:
                    return None
                time.sleep(0.5)
                file_info = self.call(
                    {"@type": "getFile", "file_id": fid}, timeout=10.0
                )
                local = file_info.get("local") or {}
            path = str(local.get("path") or "")
            return Path(path) if path and Path(path).exists() else None
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("file download failed for %s: %s", fid, exc)
            return None

    def load_chats(self, limit: int = 100) -> bool:
        """Ask TDLib to load another page of the main chat list."""
        try:
            self.call(
                {
                    "@type": "loadChats",
                    "chat_list": {"@type": "chatListMain"},
                    "limit": max(1, int(limit)),
                },
                timeout=15.0,
            )
            return True
        except TelegramAuthError:
            return False

    def get_chats(self, limit: int = 100) -> list[int]:
        """Return IDs already present in TDLib's main chat list."""
        limit = min(100, max(1, int(limit)))
        try:
            result = self.call(
                {
                    "@type": "getChats",
                    "chat_list": {"@type": "chatListMain"},
                    "limit": limit,
                },
                timeout=15.0,
            )
        except TelegramAuthError:
            return []
        ids = {int(value) for value in result.get("chat_ids", []) if int(value)}
        ids.update(self._known_chat_ids)
        return list(ids)

    def get_private_peer(self, chat_id: int | str) -> int:
        """The other user of a private chat (== you for Saved Messages)."""
        chat = self.get_chat_info(chat_id)
        return int(((chat.get("type") or {}).get("user_id")) or 0)
