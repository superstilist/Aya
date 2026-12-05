"""Voice, TTS, transcription, image generation, and live-call routes."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from fastapi import File, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from aya.api.shared import FastAPI, JSONResponse, LOGGER, Request
from aya.env_config import get_voice_settings
from aya.media.voice_client import LiveCallSession, VoiceClient, VoiceClientError


def _client_for_app(app: FastAPI) -> VoiceClient:
    cfg = getattr(app.state, "config", None)
    voice_cfg = cfg.get_nested("voice", default={}) if cfg is not None else {}
    return VoiceClient(get_voice_settings(voice_cfg or None))


def register(app: FastAPI) -> None:
    @app.get("/v1/voice/status")
    async def voice_status() -> dict[str, Any]:
        return _client_for_app(app).status()

    @app.post("/v1/voice/tts")
    async def voice_tts(request: Request) -> Response:
        body = await request.json()
        text = str(body.get("text") or body.get("input") or "").strip()
        if not text:
            return JSONResponse({"error": "text is required"}, status_code=400)
        voice = str(body.get("voice") or "").strip()
        fmt = str(body.get("response_format") or "mp3").strip() or "mp3"
        try:
            audio = await _client_for_app(app).asynthesize_speech(
                text, voice=voice, response_format=fmt
            )
        except VoiceClientError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        media_type = "audio/ogg" if fmt in {"ogg", "opus"} else "audio/mpeg"
        return Response(content=audio, media_type=media_type)

    @app.post("/v1/voice/transcribe")
    async def voice_transcribe(file: UploadFile = File(...)) -> JSONResponse:
        raw = await file.read()
        if not raw:
            return JSONResponse({"error": "empty audio file"}, status_code=400)
        try:
            result = await _client_for_app(app).atranscribe_bytes(
                raw, filename=file.filename or "voice.ogg"
            )
        except VoiceClientError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    @app.post("/v1/voice/image")
    async def voice_image(request: Request) -> JSONResponse:
        body = await request.json()
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return JSONResponse({"error": "prompt is required"}, status_code=400)
        size = str(body.get("size") or "").strip() or None
        try:
            result = await _client_for_app(app).agenerate_image(prompt, size=size)
        except VoiceClientError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(result)

    @app.websocket("/v1/voice/call")
    async def voice_call(websocket: WebSocket) -> None:
        await websocket.accept()
        cfg = getattr(app.state, "config", None)
        voice_cfg = cfg.get_nested("voice", default={}) if cfg is not None else {}
        settings = get_voice_settings(voice_cfg or None)
        system_prompt = str(getattr(app.state, "system_prompt", "") or "")
        session = LiveCallSession(
            settings,
            system_instruction=system_prompt[:4000],
            response_modalities=["AUDIO"],
        )
        try:
            active_model = await session.connect()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Live voice call connect failed: %s", exc)
            await websocket.send_json({"type": "error", "error": str(exc)})
            await websocket.close(code=1011)
            return

        await websocket.send_json({"type": "ready", "model": active_model})

        async def _upstream_to_client() -> None:
            while True:
                msg = await session.receive()
                await websocket.send_json(msg)

        async def _client_to_upstream() -> None:
            while True:
                packet = await websocket.receive()
                if packet.get("type") == "websocket.disconnect":
                    break
                if packet.get("bytes") is not None:
                    await session.send_audio(packet["bytes"])
                    continue
                raw_text = packet.get("text")
                if not raw_text:
                    continue
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    await session.send_text(raw_text)
                    continue
                if isinstance(data, dict) and data.get("audio"):
                    await session.send_audio(
                        base64.b64decode(str(data["audio"])),
                        mime_type=str(data.get("mime_type") or "audio/pcm;rate=16000"),
                    )
                elif isinstance(data, dict) and data.get("text"):
                    await session.send_text(
                        str(data["text"]),
                        end_of_turn=bool(data.get("end_of_turn", True)),
                    )

        upstream_task = asyncio.create_task(_upstream_to_client())
        client_task = asyncio.create_task(_client_to_upstream())
        try:
            done, pending = await asyncio.wait(
                {upstream_task, client_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    LOGGER.debug("voice_call task ended: %s", exc)
        finally:
            await session.close()
