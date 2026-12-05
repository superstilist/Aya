"""Video/audio download from sites yt-dlp understands (YouTube, Vimeo, ...).

The plain HTTP downloader in ``aya.tools.runtime`` handles a direct file URL.
Most "see this video" links are *pages*, not files, so they need yt-dlp. This
module is deliberately small: resolve one URL into a local file plus metadata,
and let the caller decide what to keep.

ffmpeg is required for merging separate video/audio streams and for audio-only
extraction; it is already in the image for the rest of the media pipeline.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aya.media.ytdlp")

# Keep a single download bounded: a 3-hour 4K video would fill the disk and
# stall the Telegram loop for minutes.
_MAX_DURATION_SECONDS = 3 * 60 * 60
_MAX_FILESIZE = 512 * 1024 * 1024

# Prefer a single progressive mp4 (no merge needed), then the smallest
# reasonable video+audio pair, and finally audio-only.
_FORMAT = (
    "best[ext=mp4][filesize<{limit}]"
    "/bestvideo[height<=720][filesize<{limit}]+bestaudio"
    "/best[height<=720]"
    "/best"
)
_AUDIO_FORMAT = "bestaudio/best"


class YtDlpError(RuntimeError):
    """Downloading or inspecting a page failed."""


def available() -> bool:
    """True when yt-dlp is importable in this process."""
    try:
        import yt_dlp  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def _base_options(url: str = "", *, refresh_cookies: bool = False) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 2,
        "max_filesize": _MAX_FILESIZE,
        "match_filter": _duration_filter,
        # Never let a site's HTML sneak in as "media".
        "overwrites": True,
    }
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        options["ffmpeg_location"] = ffmpeg
    cookies = _cookies_setting(url, refresh=refresh_cookies)
    if cookies:
        options.update(cookies)
    return options


def _cookies_setting(url: str = "", *, refresh: bool = False) -> dict[str, Any]:
    """Cookies for sites that require a signed-in session.

    YouTube increasingly answers anonymous requests with "Sign in to confirm
    you're not a bot". Options, in priority order:

    1. ``AYA_YTDLP_COOKIES`` - an explicit Netscape cookie file;
    2. ``AYA_YTDLP_COOKIES_FROM_BROWSER`` - read from a local browser profile;
    3. **automatic**: pull live cookies from Aya's own Camoufox browser via the
       host bridge, cached to a temp file. This needs no manual export: the
       browser is already signed in from normal use.
    """
    import os

    options: dict[str, Any] = {}
    cookie_file = os.environ.get("AYA_YTDLP_COOKIES", "").strip()
    if cookie_file:
        path = Path(cookie_file).expanduser()
        if path.is_file():
            options["cookiefile"] = str(path)
            return options
        LOGGER.warning("AYA_YTDLP_COOKIES points at a missing file: %s", path)
    browser = os.environ.get("AYA_YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if browser:
        options["cookiesfrombrowser"] = (browser,)
        return options

    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    needs_youtube = any(host == d or host.endswith("." + d)
                        for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))
    if not needs_youtube or os.environ.get("AYA_YTDLP_AUTO_COOKIES", "true").lower() in {"0", "false", "off"}:
        return options
    auto = _auto_cookie_text(url, force=refresh)
    if auto:
        # Private transient option; _extract writes it to a per-job cookie file
        # and deletes that file in finally. It is never returned by a tool.
        options["_aya_cookie_text"] = auto
    return options


# Signed-in cookie text stays in memory. yt-dlp receives a private cookie file
# created for one operation and removed immediately afterwards.
_AUTO_COOKIE_TEXT: str | None = None
_AUTO_COOKIE_FETCHED_AT = 0.0
_AUTO_COOKIES_TTL = 6 * 60 * 60
_AUTO_COOKIE_LAST_FAILURE = 0.0
_AUTO_COOKIES_LOCK = threading.Lock()


def _auto_cookie_text(url: str = "", *, force: bool = False) -> str | None:
    """Fetch filtered cookie text from Aya's Camoufox via the internal bridge."""
    global _AUTO_COOKIE_TEXT, _AUTO_COOKIE_FETCHED_AT, _AUTO_COOKIE_LAST_FAILURE
    with _AUTO_COOKIES_LOCK:
        now = time.time()
        if not force and _AUTO_COOKIE_TEXT and now - _AUTO_COOKIE_FETCHED_AT < _AUTO_COOKIES_TTL:
            return _AUTO_COOKIE_TEXT
        if not force and _AUTO_COOKIE_LAST_FAILURE and time.monotonic() - _AUTO_COOKIE_LAST_FAILURE < 60:
            return None

        base = (os.environ.get("AYA_HOST_BRIDGE_URL", "").strip() or "http://host.docker.internal:9334").rstrip("/")
        token = os.environ.get("AYA_HOST_BRIDGE_TOKEN", "").strip()
        if not token:
            _AUTO_COOKIE_LAST_FAILURE = time.monotonic()
            LOGGER.info("Automatic video cookies unavailable: host bridge token is not configured")
            return None
        import urllib.error
        import urllib.request
        request = urllib.request.Request(
            f"{base}/internal/cookies", data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}", "Cache-Control": "no-store"},
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=180.0) as response:
                raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("cookie response too large")
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            _AUTO_COOKIE_LAST_FAILURE = time.monotonic()
            LOGGER.info("Automatic video cookies unavailable (%s)", type(exc).__name__)
            return None

        netscape = payload.get("netscape") if isinstance(payload, dict) and payload.get("ok") else ""
        if not isinstance(netscape, str) or not netscape.startswith("# Netscape HTTP Cookie File"):
            _AUTO_COOKIE_LAST_FAILURE = time.monotonic()
            LOGGER.info("Aya's browser has no signed-in YouTube cookies")
            return None
        from urllib.parse import urlsplit
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        parsed = _parse_netscape_cookies(netscape, host)
        auth_names = {"sapisid", "__secure-1psid", "__secure-3psid", "sid", "ssid", "sessionid"}
        if not any(row["name"].lower() in auth_names for row in parsed):
            _AUTO_COOKIE_LAST_FAILURE = time.monotonic()
            LOGGER.info("Aya's browser has no authenticated cookies for this site")
            return None
        _AUTO_COOKIE_TEXT = _to_netscape_cookie_file(parsed)
        _AUTO_COOKIE_FETCHED_AT = now
        _AUTO_COOKIE_LAST_FAILURE = 0.0
        LOGGER.info("Fetched authenticated site cookies from Aya's own browser")
        return _AUTO_COOKIE_TEXT

def _duration_filter(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
    """Reject entries longer than the cap before downloading bytes."""
    duration = info.get("duration")
    if duration and float(duration) > _MAX_DURATION_SECONDS:
        return "video is longer than the 3 hour limit"
    return None


def _auth_error(error: Exception) -> bool:
    text = str(error).casefold()
    return any(part in text for part in (
        "sign in", "not a bot", "login required", "cookies",
        "confirm you're not", "confirm you’re not", "authentication required",
    ))


def _login_error(_detail: str = "") -> str:
    """Safe user-facing hint; never echo a URL, cookie or extractor response."""
    return (
        "Sign in to YouTube once in Aya's Camoufox browser, then retry. "
        "Aya fetches the browser's session cookies automatically; they stay "
        "private and are never shown in chat."
    )


def _parse_netscape_cookies(
    contents: str, host: str, *, now: float | None = None
) -> list[dict[str, Any]]:
    """Parse and filter a Netscape cookie file to one approved request host."""
    current = time.time() if now is None else float(now)
    host = str(host or "").casefold().strip(".")
    if not host:
        return []
    youtube_family = any(host == d or host.endswith("." + d) for d in (
        "youtube.com", "youtu.be", "youtube-nocookie.com"
    ))
    if youtube_family:
        approved = {"youtube.com", "youtu.be", "youtube-nocookie.com", "google.com", "googlevideo.com"}
    else:
        # For other extractors, transfer only cookies for that exact site and
        # its parent domains; never include unrelated sites' sessions.
        labels = host.split(".")
        approved = {
            ".".join(labels[i:])
            for i in range(max(1, len(labels) - 1))
        }
    result: list[dict[str, Any]] = []
    for line in str(contents or "").splitlines():
        line = line.rstrip("\r")
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        fields = line.split("\t")
        if len(fields) != 7:
            continue
        domain, _include_subdomains, path, secure, expires, name, value = fields
        domain = domain.lstrip(".").casefold()
        if not domain or not (domain in approved or any(domain.endswith("." + d) for d in approved)):
            continue
        try:
            expiry = float(expires or 0)
        except ValueError:
            continue
        if expiry and expiry <= current:
            continue
        if not name or not value:
            continue
        result.append({
            "domain": fields[0], "name": name, "value": value,
            "path": path or "/", "secure": secure.upper() == "TRUE",
            "expires": int(expiry), "httpOnly": http_only,
        })
    return result


def _to_netscape_cookie_file(rows: list[dict[str, Any]]) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for row in rows:
        domain = str(row.get("domain") or "")
        http_only = bool(row.get("httpOnly"))
        expires = int(float(row.get("expires") or 0))
        include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
        if http_only:
            domain = "#HttpOnly_" + domain
        lines.append("\t".join((
            domain, include_subdomains, str(row.get("path") or "/"),
            "TRUE" if row.get("secure") else "FALSE", str(expires),
            str(row.get("name") or ""), str(row.get("value") or ""),
        )))
    return "\n".join(lines) + "\n"


def _extract(url: str, options: dict[str, Any], *, download: bool) -> tuple[dict[str, Any], Path | None]:
    """Run yt-dlp; auto-cookie temp files are deleted on every exit path."""
    import yt_dlp

    explicit = bool(os.environ.get("AYA_YTDLP_COOKIES") or os.environ.get("AYA_YTDLP_COOKIES_FROM_BROWSER"))
    for attempt in range(2):
        work_options = dict(options)
        transient_dir: Path | None = None
        try:
            cookie_text = work_options.pop("_aya_cookie_text", None)
            if cookie_text:
                transient_dir = Path(tempfile.mkdtemp(prefix="aya_cookie_job_"))
                try:
                    os.chmod(transient_dir, 0o700)
                except OSError:
                    pass
                cookie_path = transient_dir / "cookies.txt"
                cookie_path.write_text(str(cookie_text), encoding="utf-8")
                try:
                    os.chmod(cookie_path, 0o600)
                except OSError:
                    pass
                work_options["cookiefile"] = str(cookie_path)
            with yt_dlp.YoutubeDL(work_options) as ydl:
                info = ydl.extract_info(url, download=download)
                if not isinstance(info, dict) or info.get("_type") == "playlist":
                    raise YtDlpError("this link did not resolve to a single video")
                return info, Path(ydl.prepare_filename(info)) if download else None
        except Exception as exc:
            if attempt == 0 and not explicit and _auth_error(exc):
                fresh = _cookies_setting(url, refresh=True).get("_aya_cookie_text")
                if fresh:
                    options["_aya_cookie_text"] = fresh
                    continue
            if _auth_error(exc):
                raise YtDlpError(_login_error(str(exc))) from exc
            raise YtDlpError(f"media extraction failed: {type(exc).__name__}") from exc
        finally:
            if transient_dir is not None:
                shutil.rmtree(transient_dir, ignore_errors=True)
    raise YtDlpError("media extraction failed")


def probe(url: str) -> dict[str, Any]:
    """Resolve a URL to metadata without downloading the media."""
    import yt_dlp

    options = _base_options(url)
    options["skip_download"] = True
    info, _ = _extract(url, options, download=False)
    return {
        "title": str(info.get("title") or ""),
        "uploader": str(info.get("uploader") or info.get("channel") or ""),
        "duration": float(info.get("duration") or 0),
        "webpage_url": str(info.get("webpage_url") or url),
        "extractor": str(info.get("extractor_key") or ""),
        "thumbnail": str(info.get("thumbnail") or ""),
        "description": str(info.get("description") or "")[:1500],
        "view_count": int(info.get("view_count") or 0),
    }


def download(
    url: str, *, audio_only: bool = False, output_dir: str | Path | None = None
) -> dict[str, Any]:
    """Download one video (or its audio) to a temp dir; return file + metadata.

    The caller owns the returned path and must delete it when done.
    """
    import yt_dlp

    target_dir = Path(output_dir) if output_dir else Path(tempfile.mkdtemp(prefix="aya_yt_"))
    target_dir.mkdir(parents=True, exist_ok=True)
    options = _base_options(url)
    options.update(
        {
            "outtmpl": str(target_dir / "%(title).80B-%(id)s.%(ext)s"),
            "format": _AUDIO_FORMAT if audio_only else _FORMAT.format(limit=_MAX_FILESIZE),
            "restrictfilenames": True,
        }
    )
    if audio_only:
        options["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}
        ]

    try:
        info, prepared = _extract(url, options, download=True)
    except Exception:
        if output_dir is None:
            shutil.rmtree(target_dir, ignore_errors=True)
        raise
    if prepared is None:
        raise YtDlpError("download produced no path")

    # Postprocessing (audio extraction) changes the extension, so pick the
    # real file from the download directory rather than trusting the template.
    if not prepared.is_file():
        candidates = sorted(
            (p for p in target_dir.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            raise YtDlpError("download finished but produced no file")
        prepared = candidates[0]

    return {
        "path": str(prepared),
        "title": str(info.get("title") or ""),
        "uploader": str(info.get("uploader") or info.get("channel") or ""),
        "duration": float(info.get("duration") or 0),
        "webpage_url": str(info.get("webpage_url") or url),
        "extractor": str(info.get("extractor_key") or ""),
        "description": str(info.get("description") or "")[:1500],
        "kind": "audio" if audio_only else "video",
        "bytes": prepared.stat().st_size,
    }


def is_supported_url(url: str) -> bool:
    """Cheap check: is this a page a media extractor probably understands?"""
    try:
        from yt_dlp.utils import url_or_none
    except Exception:  # noqa: BLE001
        url_or_none = None
    if url_or_none is not None and not url_or_none(url):
        return False
    if not str(url).startswith(("http://", "https://")):
        return False
    try:
        import yt_dlp

        extractors = yt_dlp.extractor.gen_extractors()
    except Exception:  # noqa: BLE001
        return False
    for extractor in extractors:
        try:
            if extractor.suitable(url) and extractor.IE_NAME != "generic":
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


__all__ = [
    "YtDlpError",
    "available",
    "download",
    "is_supported_url",
    "probe",
]
