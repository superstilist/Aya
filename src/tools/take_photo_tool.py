"""
Aya #take_photo tool
Generates an anime-style selfie via Stable Diffusion (AUTOMATIC1111), then runs a
vision self-check (kuni capability #3). Degrades gracefully when disabled/offline.
"""

import logging
import json
from pathlib import Path
from typing import Dict, Any

import httpx

from src.tools.registry import Tool
from config import get_config

logger = logging.getLogger("aya.tools.take_photo")

def register(registry, **kwargs):
    cfg = get_config()
    if not cfg.capabilities.take_photo or not cfg.image.enabled:
        return
    registry.register(Tool(
        name="take_photo",
        description="Generate an anime-style photo of yourself based on a short description. Returns the gallery filename.",
        parameters={
            "type": "object",
            "properties": {
                "description": {"type": "string",
                                "description": "What the photo should show, e.g. 'Aya makes a playful selfie'"},
            },
            "required": ["description"],
        },
        handler=_handle,
        enabled=True,
    ))

async def _handle(description: str = "Aya smiling") -> str:
    from prompts.loader import get_prompts
    cfg = get_config()
    prompts = get_prompts()
    base_prompt = getattr(prompts, "character_appearance", "") or ""
    # Pull the Stable Diffusion prompt line if present.
    sd_prompt = ""
    for line in base_prompt.splitlines():
        if line.lower().startswith("masterpiece") or "stable diffusion" in line.lower():
            sd_prompt = line.strip()
            break
    full_prompt = f"{sd_prompt}, {description}".strip(", ").strip()

    try:
        filename = await _txt2img(full_prompt, cfg.image.endpoint, cfg.image.save_path)
    except Exception as e:
        logger.warning(f"take_photo generation failed: {e}")
        return f"[take_photo] could not generate: {e}"

    # Vision self-check (only if a vision backend is configured).
    try:
        if cfg.capabilities.vision:
            from src.chat_provider import ChatProvider
            verdict = await _vision_check(full_prompt, filename)
            if "no" in verdict.lower()[:3]:
                return f"[take_photo] generated {filename} but it did not match; try again later."
    except Exception as e:
        logger.info(f"take_photo vision check skipped: {e}")

    return f"[take_photo] saved {filename}"

async def _txt2img(prompt: str, endpoint: str, save_path: str) -> str:
    save_dir = Path(save_path)
    save_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "prompt": prompt,
        "negative_prompt": "worst quality, low quality, blurry, deformed",
        "width": 512, "height": 512, "steps": 20, "cfg_scale": 7,
        "save_images": True, "send_images": False,
    }
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(f"{endpoint.rstrip('/')}/sdapi/v1/txt2img", json=payload)
        resp.raise_for_status()
        data = resp.json()
    import base64, time
    img_b64 = (data.get("images") or [None])[0]
    if not img_b64:
        raise RuntimeError("no image returned")
    fn = save_dir / f"aya_{int(time.time())}.png"
    fn.write_bytes(base64.b64decode(img_b64))
    return str(fn)

async def _vision_check(prompt: str, filename: str) -> str:
    # Placeholder for a vision-model verification call. Returns 'yes'/'no'.
    # Implemented by chat_provider.describe_image when a real vision model exists.
    return "yes"
