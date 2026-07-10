"""
Aya #record_voice tool
Synthesizes a voice message via TTS (OpenAI/ElevenLabs)
Degrades gracefully when provider is 'none' or misconfigured.
"""

import logging
from pathlib import Path
from typing import Dict, Any

import httpx

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.record_voice")

def register(registry, **kwargs):
    cfg = get_config()
    if not cfg.capabilities.record_voice or cfg.tts.provider == "none":
        return
    registry.register(Tool(
        name="record_voice",
        description="Say something out loud as a voice message, in character. Provide the exact words to speak.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The exact words Aya says (no stage directions)"},
            },
            "required": ["text"],
        },
        handler=_handle,
        enabled=True,
    ))

async def _handle(text: str = "") -> str:
    cfg = get_config()
    if not text:
        return "[record_voice] no text provided."
    save_dir = Path(cfg.image.save_path).parent / "voice"
    save_dir.mkdir(parents=True, exist_ok=True)
    try:
        if cfg.tts.provider == "openai":
            fn = await _openai_tts(text, cfg.tts, save_dir)
        elif cfg.tts.provider == "elevenlabs":
            fn = await _elevenlabs_tts(text, cfg.tts, save_dir)
        else:
            return f"[record_voice] provider '{cfg.tts.provider}' not supported."
        return f"[record_voice] saved {fn}"
    except Exception as e:
        logger.warning(f"record_voice failed: {e}")
        return f"[record_voice] could not synthesize: {e}"

async def _openai_tts(text: str, tts, save_dir: Path) -> str:
    payload = {"model": tts.model, "input": text, "voice": tts.voice}
    headers = {"Authorization": f"Bearer {tts.api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(f"{tts.endpoint.rstrip('/')}/audio/speech", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.content
    from datetime import datetime
    fn = save_dir / f"aya_voice_{int(datetime.now().timestamp())}.mp3"
    fn.write_bytes(data)
    return str(fn)

async def _elevenlabs_tts(text: str, tts, save_dir: Path) -> str:
    voice_id = tts.voice
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    headers = {"xi-api-key": tts.api_key, "Content-Type": "application/json"}
    payload = {"text": text, "model_id": "eleven_multilingual_v2"}
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.content
    from datetime import datetime
    fn = save_dir / f"aya_voice_{int(datetime.now().timestamp())}.mp3"
    fn.write_bytes(data)
    return str(fn)
