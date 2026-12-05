"""Client for Aya's voice, TTS, transcription, image-gen, and live-call endpoint.

Connects to the OpenAI/Gemini-compatible local router (default:
``http://127.0.0.1:2048/v1``) for:
- Live bidirectional voice calls: ``gemini-4-live`` (fallback ``gemini-3.8-live``)
- Text-to-speech (send voice): ``gemini-3.8-flash-tts``
- Speech-to-text (listen user): ``gemini-3.5-transcribe``
- Image generation: ``gemini-3.1-flash-lite-image``
"""

from __future__ import annotations

import base64
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from aya.env_config import VoiceSettings, get_voice_settings

LOGGER = logging.getLogger("aya.media.voice_client")

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "host.docker.internal"}


class VoiceClientError(RuntimeError):
    """Raised when a voice, TTS, transcription, image, or live-call request fails."""


def _is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _sync_http_client(url: str, timeout: float = 90.0) -> httpx.Client:
    # Bypass system HTTP_PROXY/HTTPS_PROXY for local 127.0.0.1/localhost endpoints.
    return httpx.Client(timeout=timeout, trust_env=not _is_loopback(url))


def _async_http_client(url: str, timeout: float = 90.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, trust_env=not _is_loopback(url))


def _headers(settings: VoiceSettings, *, json_body: bool = True) -> dict[str, str]:
    headers: dict[str, str] = {}
    if json_body:
        headers["Content-Type"] = "application/json"
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    return headers


def _mime_for_audio(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".mp3": "audio/mpeg",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".flac": "audio/flac",
        ".webm": "audio/webm",
    }.get(ext, "application/octet-stream")


def _extract_error(response: httpx.Response) -> str:
    try:
        data = response.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    except ValueError:
        pass
    return response.text[:300] or f"HTTP {response.status_code}"


class VoiceClient:
    """HTTP + WebSocket client for voice, TTS, STT, image-gen, and live calls."""

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        *,
        timeout: float = 90.0,
    ) -> None:
        self.settings = settings or get_voice_settings()
        self.timeout = timeout

    # ------------------------------------------------------------------ STT
    def transcribe_file(
        self,
        path: str | Path,
        *,
        model: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        file_path = Path(path)
        if not file_path.is_file():
            raise VoiceClientError(f"Audio file not found: {file_path}")
        chosen_model = model or self.settings.transcribe_model
        data: dict[str, str] = {"model": chosen_model}
        if language:
            data["language"] = language
        mime = _mime_for_audio(file_path)
        with (
            _sync_http_client(self.settings.transcriptions_url, self.timeout) as client,
            file_path.open("rb") as handle,
        ):
            response = client.post(
                self.settings.transcriptions_url,
                headers=_headers(self.settings, json_body=False),
                data=data,
                files={"file": (file_path.name, handle, mime)},
            )
        if response.status_code >= 400:
            raise VoiceClientError(
                f"Transcription failed ({response.status_code}): {_extract_error(response)}"
            )
        payload = response.json()
        return {
            "text": str(payload.get("text") or "").strip(),
            "language": str(payload.get("language") or language or ""),
            "model": chosen_model,
            "usage": payload.get("usage"),
        }

    async def atranscribe_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.ogg",
        model: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        chosen_model = model or self.settings.transcribe_model
        data: dict[str, str] = {"model": chosen_model}
        if language:
            data["language"] = language
        mime = _mime_for_audio(Path(filename))
        async with _async_http_client(
            self.settings.transcriptions_url, self.timeout
        ) as client:
            response = await client.post(
                self.settings.transcriptions_url,
                headers=_headers(self.settings, json_body=False),
                data=data,
                files={"file": (filename, audio_bytes, mime)},
            )
        if response.status_code >= 400:
            raise VoiceClientError(
                f"Transcription failed ({response.status_code}): {_extract_error(response)}"
            )
        payload = response.json()
        return {
            "text": str(payload.get("text") or "").strip(),
            "language": str(payload.get("language") or language or ""),
            "model": chosen_model,
            "usage": payload.get("usage"),
        }

    # ------------------------------------------------------------------ TTS
    def synthesize_speech(
        self,
        text: str,
        *,
        voice: str = "",
        model: str | None = None,
        response_format: str = "mp3",
    ) -> bytes:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise VoiceClientError("TTS text cannot be empty")
        chosen_model = model or self.settings.tts_model
        body: dict[str, Any] = {
            "model": chosen_model,
            "input": clean_text,
            "response_format": response_format,
        }
        if voice:
            body["voice"] = voice
        with _sync_http_client(self.settings.speech_url, self.timeout) as client:
            response = client.post(
                self.settings.speech_url,
                headers=_headers(self.settings, json_body=True),
                json=body,
            )
        if response.status_code >= 400:
            raise VoiceClientError(
                f"TTS failed ({response.status_code}): {_extract_error(response)}"
            )
        if not response.content:
            raise VoiceClientError("TTS returned empty audio")
        return response.content

    async def asynthesize_speech(
        self,
        text: str,
        *,
        voice: str = "",
        model: str | None = None,
        response_format: str = "mp3",
    ) -> bytes:
        clean_text = str(text or "").strip()
        if not clean_text:
            raise VoiceClientError("TTS text cannot be empty")
        chosen_model = model or self.settings.tts_model
        body: dict[str, Any] = {
            "model": chosen_model,
            "input": clean_text,
            "response_format": response_format,
        }
        if voice:
            body["voice"] = voice
        async with _async_http_client(self.settings.speech_url, self.timeout) as client:
            response = await client.post(
                self.settings.speech_url,
                headers=_headers(self.settings, json_body=True),
                json=body,
            )
        if response.status_code >= 400:
            raise VoiceClientError(
                f"TTS failed ({response.status_code}): {_extract_error(response)}"
            )
        if not response.content:
            raise VoiceClientError("TTS returned empty audio")
        return response.content

    async def asynthesize_voice_note(
        self,
        text: str,
        *,
        voice: str = "",
        model: str | None = None,
        output_dir: str | Path | None = None,
    ) -> Path:
        """Synthesize speech and convert to OGG/Opus for Telegram voice notes."""
        mp3_bytes = await self.asynthesize_speech(
            text, voice=voice, model=model, response_format="mp3"
        )
        target_dir = Path(output_dir) if output_dir else Path(tempfile.gettempdir())
        target_dir.mkdir(parents=True, exist_ok=True)
        handle, mp3_name = tempfile.mkstemp(
            prefix="aya_tts_", suffix=".mp3", dir=str(target_dir)
        )
        mp3_path = Path(mp3_name)
        with open(handle, "wb") as stream:
            stream.write(mp3_bytes)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return mp3_path
        ogg_path = mp3_path.with_suffix(".ogg")
        try:
            done = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(mp3_path),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "48k",
                    str(ogg_path),
                ],
                capture_output=True,
                text=True,
                timeout=60.0,
            )
            if done.returncode == 0 and ogg_path.is_file() and ogg_path.stat().st_size > 0:
                mp3_path.unlink(missing_ok=True)
                return ogg_path
        except (OSError, subprocess.TimeoutExpired) as exc:
            LOGGER.debug("ffmpeg opus conversion failed, keeping mp3: %s", exc)
        ogg_path.unlink(missing_ok=True)
        return mp3_path

    # ------------------------------------------------------------ Image gen
    async def agenerate_image(
        self,
        prompt: str,
        *,
        model: str | None = None,
        size: str | None = None,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise VoiceClientError("Image prompt cannot be empty")
        chosen_model = model or self.settings.image_model
        body: dict[str, Any] = {"model": chosen_model, "prompt": clean_prompt}
        if size:
            body["size"] = size
        async with _async_http_client(self.settings.images_url, self.timeout) as client:
            response = await client.post(
                self.settings.images_url,
                headers=_headers(self.settings, json_body=True),
                json=body,
            )
        if response.status_code >= 400:
            raise VoiceClientError(
                f"Image generation failed ({response.status_code}): {_extract_error(response)}"
            )
        payload = response.json()
        items = payload.get("data") or []
        if not items or not isinstance(items[0], dict):
            raise VoiceClientError("Image generation returned no image data")
        first = items[0]
        raw_bytes: bytes
        if first.get("b64_json"):
            raw_bytes = base64.b64decode(first["b64_json"])
        elif first.get("url"):
            async with _async_http_client(str(first["url"]), self.timeout) as dl:
                img_resp = await dl.get(str(first["url"]))
                img_resp.raise_for_status()
                raw_bytes = img_resp.content
        else:
            raise VoiceClientError("Image generation returned neither b64_json nor url")

        target_dir = Path(output_dir) if output_dir else Path(tempfile.gettempdir())
        target_dir.mkdir(parents=True, exist_ok=True)
        handle, out_name = tempfile.mkstemp(
            prefix="aya_img_", suffix=".png", dir=str(target_dir)
        )
        out_path = Path(out_name)
        with open(handle, "wb") as stream:
            stream.write(raw_bytes)
        return {
            "path": str(out_path),
            "model": chosen_model,
            "bytes": len(raw_bytes),
            "b64_json": first.get("b64_json") or base64.b64encode(raw_bytes).decode("ascii"),
        }

    # ------------------------------------------------------------ Live calls
    def live_models(self) -> list[str]:
        """Return ordered live models: primary (gemini-4-live) then fallback (gemini-3.8-live)."""
        models = [self.settings.live_model]
        if self.settings.live_fallback and self.settings.live_fallback not in models:
            models.append(self.settings.live_fallback)
        return [m for m in models if m]

    def status(self) -> dict[str, Any]:
        return {
            "endpoint": self.settings.base_url,
            "live_model": self.settings.live_model,
            "live_fallback": self.settings.live_fallback,
            "image_model": self.settings.image_model,
            "tts_model": self.settings.tts_model,
            "transcribe_model": self.settings.transcribe_model,
        }


class LiveCallSession:
    """Bidirectional Gemini Live WebSocket session with automatic fallback.

    Tries ``settings.live_model`` (``gemini-4-live``) first; if setup fails or
    the connection is rejected, falls back to ``settings.live_fallback``
    (``gemini-3.8-live``).
    """

    def __init__(
        self,
        settings: VoiceSettings | None = None,
        *,
        system_instruction: str = "",
        response_modalities: list[str] | None = None,
        voice_name: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings or get_voice_settings()
        self.system_instruction = system_instruction
        self.response_modalities = response_modalities or ["AUDIO"]
        self.voice_name = voice_name
        # Gemini Live function declarations: [{"functionDeclarations": [...]}].
        self.tools = list(tools or [])
        self._tools_rejected = False
        self.ws: Any = None
        self.active_model: str = ""

    def _setup_payload(self, model: str, *, include_tools: bool = True) -> dict[str, Any]:
        gen_cfg: dict[str, Any] = {"responseModalities": list(self.response_modalities)}
        if self.voice_name:
            gen_cfg["speechConfig"] = {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice_name}}
            }
        setup: dict[str, Any] = {
            "model": model if model.startswith("models/") else f"models/{model}",
            "generationConfig": gen_cfg,
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }
        if self.system_instruction:
            setup["systemInstruction"] = {
                "parts": [{"text": self.system_instruction}]
            }
        if include_tools and self.tools:
            setup["tools"] = [dict(tool) for tool in self.tools]
        return {"setup": setup}

    async def connect(self) -> str:
        """Connect and complete Gemini Live setup, falling back if primary fails."""
        import websockets

        ws_url = self.settings.live_ws_url
        connect_kwargs: dict[str, Any] = {"open_timeout": 15.0}
        if _is_loopback(ws_url):
            connect_kwargs["proxy"] = None
        if self.settings.api_key:
            connect_kwargs["additional_headers"] = {
                "Authorization": f"Bearer {self.settings.api_key}"
            }

        candidates = [self.settings.live_model]
        if (
            self.settings.live_fallback
            and self.settings.live_fallback not in candidates
        ):
            candidates.append(self.settings.live_fallback)

        # Each attempt is (model, include_tools). If a setup with function
        # declarations is rejected we retry that model once without them, so a
        # router that does not support live tools still gives us a working call.
        attempts: list[tuple[str, bool]] = [(model, bool(self.tools)) for model in candidates]
        if self.tools:
            attempts.extend((model, False) for model in candidates)

        last_exc: Exception | None = None
        for model, include_tools in attempts:
            ws = None
            try:
                ws = await websockets.connect(ws_url, **connect_kwargs)
                await ws.send(
                    json.dumps(self._setup_payload(model, include_tools=include_tools))
                )
                raw = await ws.recv()
                text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
                data = json.loads(text)
                if isinstance(data, dict) and data.get("error"):
                    raise VoiceClientError(str(data["error"]))
                self.ws = ws
                self.active_model = model
                self._tools_rejected = not include_tools
                if not include_tools:
                    LOGGER.warning(
                        "Live model %s connected without voice tools; "
                        "hang up from chat instead",
                        model,
                    )
                LOGGER.info("LiveCallSession connected using %s", model)
                return model
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                LOGGER.warning(
                    "Live model %s failed (%s); trying next attempt", model, exc
                )
                if ws is not None:
                    try:
                        await ws.close()
                    except Exception:  # noqa: BLE001
                        pass
        raise VoiceClientError(f"All live models failed: {last_exc}") from last_exc

    async def send_audio(
        self, audio_bytes: bytes, *, mime_type: str = "audio/pcm;rate=16000"
    ) -> None:
        if self.ws is None:
            raise VoiceClientError("LiveCallSession is not connected")
        payload = {
            "realtimeInput": {
                "mediaChunks": [
                    {
                        "mimeType": mime_type,
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                ]
            }
        }
        await self.ws.send(json.dumps(payload))

    async def send_text(self, text: str, *, end_of_turn: bool = True) -> None:
        if self.ws is None:
            raise VoiceClientError("LiveCallSession is not connected")
        payload = {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": end_of_turn,
            }
        }
        await self.ws.send(json.dumps(payload))

    async def send_turns(
        self, turns: list[dict[str, Any]], *, turn_complete: bool = False
    ) -> None:
        if self.ws is None:
            raise VoiceClientError("LiveCallSession is not connected")
        if not turns:
            return
        payload = {
            "clientContent": {
                "turns": turns,
                "turnComplete": turn_complete,
            }
        }
        await self.ws.send(json.dumps(payload))

    async def send_tool_response(
        self, responses: list[dict[str, Any]]
    ) -> None:
        """Answer a ``toolCall`` from the live model with function results.

        ``responses`` is a list of ``{"id": ..., "name": ..., "response": {...}}``
        entries, matching the Gemini Live ``toolResponse.functionResponses``
        shape.
        """
        if self.ws is None:
            raise VoiceClientError("LiveCallSession is not connected")
        if not responses:
            return
        payload = {"toolResponse": {"functionResponses": list(responses)}}
        await self.ws.send(json.dumps(payload))

    async def receive(self) -> dict[str, Any]:
        if self.ws is None:
            raise VoiceClientError("LiveCallSession is not connected")
        raw = await self.ws.recv()
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return json.loads(text)

    async def close(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass


_DEFAULT_VOICE_CLIENT: VoiceClient | None = None


def get_voice_client() -> VoiceClient:
    global _DEFAULT_VOICE_CLIENT
    if _DEFAULT_VOICE_CLIENT is None:
        _DEFAULT_VOICE_CLIENT = VoiceClient()
    return _DEFAULT_VOICE_CLIENT


__all__ = [
    "LiveCallSession",
    "VoiceClient",
    "VoiceClientError",
    "get_voice_client",
]
