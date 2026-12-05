"""Media processing for images, audio, video and voice.

Uses Pillow for image metadata, ffmpeg/ffprobe for video, and the configured
voice endpoint (``gemini-3.5-transcribe``) for speech transcription.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from aya.media.recent import cached_visual, remember_path, remember_visual

LOGGER = logging.getLogger("aya.media.processor")

_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tga"}
_AUDIO = {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac", ".aac", ".wma"}
_VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv"}
_GIF = {".gif"}
_STICKER = {".tgs", ".webp", ".webm"}


class MediaError(Exception):
    """Media processing failed."""


def detect_kind(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in _STICKER:
        return "sticker"
    if suffix in _GIF:
        return "gif"
    if suffix in _IMAGE:
        return "image"
    if suffix in _AUDIO:
        return "audio"
    if suffix in _VIDEO:
        return "video"
    return "unknown"


def _run(args: list[str], timeout: float = 120.0) -> str:
    try:
        done = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError(str(exc)) from exc
    if done.returncode != 0:
        raise MediaError((done.stderr or "command failed").strip()[:500])
    return done.stdout


def image_info(path: str | Path) -> dict[str, Any]:
    from PIL import Image

    with Image.open(path) as image:
        width, height = image.size
        tiny = image.convert("RGB").resize((1, 1))
        dominant = tiny.getpixel((0, 0))
        return {
            "format": image.format,
            "size": [width, height],
            "mode": image.mode,
            "dominant_rgb": list(dominant),
        }


def image_caption(path: str | Path, context: str = "") -> str:
    """Interpret an image with conversational context (best effort)."""
    import base64
    import io

    import httpx
    from PIL import Image

    from aya.env_config import get_router_settings

    settings = get_router_settings()
    if not settings.endpoint:
        return ""
    try:
        with Image.open(path) as image:
            try:
                image.seek(0)
            except (EOFError, AttributeError):
                pass
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, format="PNG")
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("image decode failed for %s: %s", path, exc)
        return ""
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    mime = "png"
    try:
        from aya.model_router import get_model_router

        vision_model = get_model_router().select("", task="vision")
    except Exception:  # noqa: BLE001 - fall back to the default model
        vision_model = settings.model
    payload = {
        "model": vision_model or settings.model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Describe what is in this image briefly and naturally."
                            + (f"\n\n{context[:600]}" if context else "")
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/{mime};base64,{data}"},
                    },
                ],
            }
        ],
        "max_tokens": 160,
    }
    headers = {"Content-Type": "application/json"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    for attempt in range(2):
        try:
            response = httpx.post(
                settings.chat_url, json=payload, headers=headers, timeout=90.0
            )
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == 0:
                    import time

                    time.sleep(2.0)
                    continue
            response.raise_for_status()
            try:
                data_json = response.json()
                text = str(
                    data_json.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                    or ""
                ).strip()
                if text:
                    return text
            except ValueError:
                pass
            # Some routers stream even with stream=false.
            pieces: list[str] = []
            for line in response.text.splitlines():
                raw = line[6:].strip() if line.startswith("data:") else line.strip()
                if raw in {"", "[DONE]"}:
                    continue
                try:
                    chunk = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                message = choices[0].get("message") or {}
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str):
                    pieces.append(piece)
            text = "".join(pieces).strip()
            if text:
                return text
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("image caption failed: %s", exc)
    return ""


def transcribe(path: str | Path) -> dict[str, Any]:
    try:
        from aya.media.voice_client import get_voice_client

        remote = get_voice_client().transcribe_file(path)
        return {
            "text": str(remote.get("text") or "").strip(),
            "language": str(remote.get("language") or ""),
            "duration": 0.0,
            "model": remote.get("model", ""),
        }
    except Exception as exc:  # noqa: BLE001
        raise MediaError(str(exc)) from exc


def lottie_previews(
    path: str | Path, *, max_frames: int = 2, context: str = ""
) -> list[dict[str, Any]]:
    """Render a few Lottie frames to PNG and describe them with vision."""
    try:
        from rlottie_python import LottieAnimation
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise MediaError("rlottie-python is not installed") from exc

    previews: list[dict[str, Any]] = []
    try:
        with LottieAnimation.from_tgs(str(path)) as anim:
            total = max(1, int(anim.lottie_animation_get_totalframe()))
            positions = [0] if total == 1 else [0, total // 2]
            for frame_num in positions[: max(1, max_frames)]:
                image = anim.render_pillow_frame(frame_num=frame_num)
                if image is None:
                    continue
                handle, name = tempfile.mkstemp(
                    prefix="aya_lottie_", suffix=".png"
                )
                os.close(handle)
                temp = Path(name)
                try:
                    image.save(temp, format="PNG")
                    caption = image_caption(temp, context)
                finally:
                    temp.unlink(missing_ok=True)
                if caption:
                    previews.append({"frame": frame_num, "caption": caption})
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug("lottie preview failed: %s", exc)
    return previews


def sticker_info(path: str | Path) -> dict[str, Any]:
    """Describe a sticker: Lottie JSON (.tgs), video (.webm) or static image."""
    file_path = Path(path)
    if file_path.suffix.lower() == ".tgs":
        try:
            with gzip.open(file_path, "rt", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, json.JSONDecodeError) as exc:
            raise MediaError(f"invalid animated sticker: {exc}") from exc
        return {
            "format": "lottie",
            "width": data.get("w"),
            "height": data.get("h"),
            "layers": len(data.get("layers") or []),
            "frames": data.get("fr"),
            "duration_frames": data.get("op"),
            "name": str(data.get("nm") or ""),
        }
    if file_path.suffix.lower() == ".webm":
        result = video_info(file_path)
        result["format"] = "webm"
        return result
    result = image_info(file_path)
    result["animated"] = False
    return result


def video_info(path: str | Path) -> dict[str, Any]:
    if not shutil.which("ffprobe"):
        raise MediaError("ffprobe is not installed")
    raw = _run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(path),
        ]
    )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MediaError("ffprobe returned invalid JSON") from exc
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "duration": round(float(fmt.get("duration") or 0), 2),
        "size_bytes": int(fmt.get("size") or 0),
        "video": {
            "codec": video.get("codec_name"),
            "width": video.get("width"),
            "height": video.get("height"),
            "fps": video.get("avg_frame_rate"),
        },
        "has_audio": bool(audio),
        "audio_codec": audio.get("codec_name"),
    }


def _ffmpeg_to_temp(
    path: str | Path, *, extract_audio: bool, ss: float = 1.0
) -> Path:
    if not shutil.which("ffmpeg"):
        raise MediaError("ffmpeg is not installed")
    handle, name = tempfile.mkstemp(
        suffix=".wav" if extract_audio else ".jpg", prefix="aya_media_"
    )
    os.close(handle)
    out = Path(name)
    if extract_audio:
        args = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", str(out)]
    else:
        args = [
            "ffmpeg", "-y", "-v", "error", "-ss", str(ss), "-i", str(path),
            "-frames:v", "1", "-vf", "format=yuvj420p", str(out),
        ]
    try:
        _run(args)
    except Exception:
        out.unlink(missing_ok=True)
        raise
    return out


def _save_contact_sheet(
    frames: list[Any], labels: list[str]
) -> tuple[Path, int]:
    from PIL import Image, ImageDraw

    cell_width, image_height, label_height = 480, 270, 28
    columns = 2 if len(frames) > 1 else 1
    rows = (len(frames) + columns - 1) // columns
    sheet = Image.new(
        "RGB", (columns * cell_width, rows * (image_height + label_height)), "#111111"
    )
    draw = ImageDraw.Draw(sheet)
    for index, frame in enumerate(frames):
        frame.thumbnail((cell_width, image_height), Image.Resampling.LANCZOS)
        x = (index % columns) * cell_width + (cell_width - frame.width) // 2
        y = (index // columns) * (image_height + label_height)
        sheet.paste(frame, (x, y))
        label = labels[index] if index < len(labels) else f"Frame {index + 1}"
        draw.text((x, y + frame.height + 4), label, fill="white")

    handle, name = tempfile.mkstemp(suffix=".png", prefix="aya_media_sheet_")
    os.close(handle)
    output = Path(name)
    sheet.save(output, format="PNG")
    return output, len(frames)


def _video_contact_sheet(
    path: str | Path, duration: float, *, max_frames: int = 4
) -> tuple[Path, int]:
    """Extract evenly spaced frames into one image for temporal interpretation."""
    from PIL import Image

    count = max(1, int(max_frames))
    frames: list[Image.Image] = []
    for index in range(count):
        timestamp = max(0.0, duration) * (index + 0.5) / count
        frame_path: Path | None = None
        try:
            frame_path = _ffmpeg_to_temp(path, extract_audio=False, ss=timestamp)
            with Image.open(frame_path) as image:
                frames.append(image.convert("RGB"))
        except (MediaError, OSError) as exc:
            LOGGER.debug("video frame extraction failed at %.2fs: %s", timestamp, exc)
        finally:
            if frame_path is not None:
                frame_path.unlink(missing_ok=True)

    if not frames:
        raise MediaError("no video frames could be extracted")
    return _save_contact_sheet(frames, [f"Frame {i + 1}" for i in range(len(frames))])


def _pil_animation_contact_sheet(
    path: str | Path, *, max_frames: int = 4
) -> tuple[Path, int]:
    """Sample animated GIF/WebP frames with Pillow, without requiring ffmpeg."""
    from PIL import Image

    with Image.open(path) as animation:
        total = max(1, int(getattr(animation, "n_frames", 1)))
        count = min(total, max(1, int(max_frames)))
        positions = sorted(
            {min(total - 1, int((index + 0.5) * total / count)) for index in range(count)}
        )
        frames: list[Image.Image] = []
        for position in positions:
            animation.seek(position)
            frames.append(animation.convert("RGBA").convert("RGB"))
    return _save_contact_sheet(frames, [f"Frame {p + 1}" for p in positions])


def _lottie_contact_sheet(
    path: str | Path, *, max_frames: int = 4
) -> tuple[Path, int]:
    """Render sampled Lottie (.tgs) frames into a single contact sheet."""
    try:
        from rlottie_python import LottieAnimation
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise MediaError("rlottie-python is not installed") from exc

    frames: list[Any] = []
    positions: list[int] = []
    with LottieAnimation.from_tgs(str(path)) as anim:
        total = max(1, int(anim.lottie_animation_get_totalframe()))
        count = min(total, max(1, int(max_frames)))
        sampled = sorted(
            {min(total - 1, int((index + 0.5) * total / count)) for index in range(count)}
        )
        for frame_num in sampled:
            image = anim.render_pillow_frame(frame_num=frame_num)
            if image is not None:
                frames.append(image.convert("RGBA").convert("RGB"))
                positions.append(frame_num)
    if not frames:
        raise MediaError("no lottie frames could be rendered")
    return _save_contact_sheet(frames, [f"Frame {p + 1}" for p in positions])


def combine_image_data_urls(
    items: list[tuple[str, str]],
    *,
    max_dim: int = 1280,
) -> str | None:
    """Stitch multiple ``(label, data_url)`` images into one labeled contact sheet.

    Some OpenAI-compatible vision proxies drop or ignore extra ``image_url``
    parts in a single message. Packing a multi-photo batch (or album) into one
    labeled grid lets the model see every photo at once and keeps each item's
    label/media_id visible.
    """
    import base64
    import io

    from PIL import Image

    if len(items) < 2:
        return items[0][1] if items else None

    frames: list[Any] = []
    labels: list[str] = []
    for index, (label, data_url) in enumerate(items, start=1):
        raw = str(data_url or "")
        if "," not in raw:
            continue
        try:
            payload = base64.b64decode(raw.split(",", 1)[1])
            with Image.open(io.BytesIO(payload)) as img:
                frames.append(img.convert("RGB"))
            labels.append(str(label or f"Image {index}").strip()[:48])
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("skipping unreadable image_url #%d: %s", index, exc)
    if not frames:
        return None
    if len(frames) == 1:
        return items[0][1]

    sheet_path: Path | None = None
    try:
        sheet_path, _ = _save_contact_sheet(frames, labels)
        return _image_to_data_url(sheet_path, max_dim=max_dim)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("failed to combine %d images into a sheet: %s", len(frames), exc)
        return None
    finally:
        if sheet_path is not None:
            sheet_path.unlink(missing_ok=True)


def _image_to_data_url(path: str | Path, *, max_dim: int = 768) -> str:
    import base64
    import io
    from PIL import Image

    with Image.open(path) as image:
        try:
            image.seek(0)
        except (EOFError, AttributeError):
            pass
        rgb = image.convert("RGB")
        if max(rgb.size) > max_dim:
            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        rgb.save(buffer, format="PNG", optimize=True)
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{data}"


def _resolve_kind(file_path: Path, kind: str) -> str:
    resolved = detect_kind(file_path) if kind in {"auto", ""} else kind
    detected = detect_kind(file_path)
    if detected in {"video", "gif", "audio", "sticker"} and detected != resolved:
        # Preserve explicit "gif" intent when Telegram saves animations as .mp4.
        if not (kind == "gif" and detected == "video"):
            resolved = detected
    if resolved == "voice":
        return "audio"
    return resolved


def prepare_visual(path: str | Path, *, kind: str = "auto") -> dict[str, Any]:
    """Prepare direct visual/audio payload for Aya without generating text descriptions."""
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise MediaError(f"file not found: {file_path}")
    resolved = _resolve_kind(file_path, kind)
    remember_path(file_path)
    result: dict[str, Any] = {"path": str(file_path), "kind": resolved}

    if resolved == "audio":
        result.update(transcribe(file_path))
        return result

    if resolved == "image":
        result.update(image_info(file_path))
        result["data_url"] = _image_to_data_url(file_path)
    elif resolved == "gif":
        sheet: Path | None = None
        try:
            if file_path.suffix.lower() in _VIDEO:
                result.update(video_info(file_path))
                sheet, frame_count = _video_contact_sheet(
                    file_path, float(result.get("duration") or 1.0)
                )
            else:
                result.update(image_info(file_path))
                sheet, frame_count = _pil_animation_contact_sheet(file_path)
            result["frames"] = frame_count
            result["data_url"] = _image_to_data_url(sheet)
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
    elif resolved == "sticker":
        result.update(sticker_info(file_path))
        sheet = None
        try:
            suffix = file_path.suffix.lower()
            if suffix == ".tgs":
                try:
                    sheet, frame_count = _lottie_contact_sheet(file_path)
                    result["frames"] = frame_count
                    result["data_url"] = _image_to_data_url(sheet)
                except MediaError as exc:
                    LOGGER.debug("lottie render skipped: %s", exc)
            elif suffix == ".webm":
                sheet, frame_count = _video_contact_sheet(
                    file_path, float(result.get("duration") or 1.0)
                )
                result["frames"] = frame_count
                result["data_url"] = _image_to_data_url(sheet)
            else:
                from PIL import Image

                with Image.open(file_path) as img:
                    n_frames = int(getattr(img, "n_frames", 1))
                if n_frames > 1:
                    sheet, frame_count = _pil_animation_contact_sheet(file_path)
                    result["frames"] = frame_count
                    result["data_url"] = _image_to_data_url(sheet)
                else:
                    result["data_url"] = _image_to_data_url(file_path)
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
    elif resolved == "video":
        result.update(video_info(file_path))
        sheet = None
        audio: Path | None = None
        try:
            sheet, frame_count = _video_contact_sheet(
                file_path, float(result.get("duration") or 1.0)
            )
            result["frames"] = frame_count
            result["data_url"] = _image_to_data_url(sheet)
            if result.get("has_audio"):
                audio = _ffmpeg_to_temp(file_path, extract_audio=True)
                if audio.stat().st_size:
                    result["speech"] = transcribe(audio)
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
            if audio is not None:
                audio.unlink(missing_ok=True)
    else:
        result["error"] = "unsupported media kind"
    if result.get("data_url"):
        remember_visual(file_path, str(result["data_url"]), kind=resolved)
    return result


def process(
    path: str | Path, *, kind: str = "auto", context: str = ""
) -> dict[str, Any]:
    """Process a local media file and return a JSON-serializable summary."""
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise MediaError(f"file not found: {file_path}")
    resolved = detect_kind(file_path) if kind in {"auto", ""} else kind
    detected = detect_kind(file_path)
    if detected in {"video", "gif", "audio", "sticker"} and detected != resolved:
        # A model may label an MP4 as "image"; trust the file itself.
        resolved = detected
    if resolved == "voice":
        resolved = "audio"
    remember_path(file_path)
    result: dict[str, Any] = {"path": str(file_path), "kind": resolved}

    if resolved == "image":
        result.update(image_info(file_path))
        caption = image_caption(file_path, context)
        if caption:
            result["caption"] = caption
    elif resolved == "gif":
        try:
            result.update(video_info(file_path))
        except MediaError:
            result.update(image_info(file_path))
        sheet: Path | None = None
        try:
            if file_path.suffix.lower() in _VIDEO:
                sheet, frame_count = _video_contact_sheet(
                    file_path, float(result.get("duration") or 1.0)
                )
            else:
                sheet, frame_count = _pil_animation_contact_sheet(file_path)
            result["frames_analyzed"] = frame_count
            caption = image_caption(sheet, context)
            if caption:
                result["caption"] = caption
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
    elif resolved == "sticker":
        result.update(sticker_info(file_path))
        if file_path.suffix.lower() == ".tgs":
            result["previews"] = lottie_previews(file_path, context=context)
        elif file_path.suffix.lower() == ".webm":
            sheet: Path | None = None
            try:
                sheet, frame_count = _video_contact_sheet(
                    file_path, float(result.get("duration") or 1.0)
                )
                result["frames_analyzed"] = frame_count
                caption = image_caption(sheet, context)
                if caption:
                    result["caption"] = caption
            finally:
                if sheet is not None:
                    sheet.unlink(missing_ok=True)
        elif int(result.get("n_frames") or 1) > 1:
            sheet: Path | None = None
            try:
                sheet, frame_count = _pil_animation_contact_sheet(file_path)
                result["frames_analyzed"] = frame_count
                caption = image_caption(sheet, context)
                if caption:
                    result["caption"] = caption
            finally:
                if sheet is not None:
                    sheet.unlink(missing_ok=True)
        else:
            caption = image_caption(file_path, context)
            if caption:
                result["caption"] = caption
    elif resolved == "audio":
        result.update(transcribe(file_path))
    elif resolved == "video":
        result.update(video_info(file_path))
        sheet: Path | None = None
        audio: Path | None = None
        try:
            sheet, frame_count = _video_contact_sheet(
                file_path, float(result.get("duration") or 1.0)
            )
            result["frames_analyzed"] = frame_count
            caption = image_caption(sheet, context)
            if caption:
                result["frame_caption"] = caption
            if result.get("has_audio"):
                audio = _ffmpeg_to_temp(file_path, extract_audio=True)
                if audio.stat().st_size:
                    result["speech"] = transcribe(audio)
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
            if audio is not None:
                audio.unlink(missing_ok=True)
    else:
        result["error"] = "unsupported media kind"
    return result


__all__ = [
    "MediaError",
    "detect_kind",
    "image_caption",
    "image_info",
    "lottie_previews",
    "prepare_visual",
    "process",
    "sticker_info",
    "transcribe",
    "video_info",
]
