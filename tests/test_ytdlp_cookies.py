"""Automatic yt-dlp cookies stay private and are only used where needed."""

from __future__ import annotations

import json
from pathlib import Path

from aya.media import ytdlp


def test_direct_media_does_not_fetch_browser_cookies(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise AssertionError("unexpected cookie access")
    monkeypatch.setattr(ytdlp, "_auto_cookie_text", fail)
    assert ytdlp._cookies_setting("https://cdn.example/video.mp4") == {}


def test_youtube_auto_cookies_use_authenticated_internal_endpoint(monkeypatch) -> None:
    calls: list[dict] = []
    cookies = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET\n"

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self, size): return json.dumps({"ok": True, "netscape": cookies}).encode()

    class Opener:
        def open(self, request, timeout):
            calls.append({"url": request.full_url, "body": request.data,
                          "headers": dict(request.header_items()), "timeout": timeout})
            return Response()

    monkeypatch.setenv("AYA_HOST_BRIDGE_URL", "http://host.docker.internal:9334")
    monkeypatch.setenv("AYA_HOST_BRIDGE_TOKEN", "test-token")
    monkeypatch.delenv("AYA_YTDLP_COOKIES", raising=False)
    monkeypatch.delenv("AYA_YTDLP_COOKIES_FROM_BROWSER", raising=False)
    import urllib.request
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: Opener())
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_TEXT", None)
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_FETCHED_AT", 0.0)
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_LAST_FAILURE", 0.0)

    options = ytdlp._cookies_setting("https://www.youtube.com/watch?v=abc", refresh=True)
    assert options["_aya_cookie_text"] == cookies
    assert calls[0]["url"] == "http://host.docker.internal:9334/internal/cookies"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-token"
    assert calls[0]["body"] == b"{}"


def test_cookie_transfer_requires_token_and_rate_limits_failure(monkeypatch) -> None:
    calls = []
    class Opener:
        def open(self, *args, **kwargs):
            calls.append(1)
            raise AssertionError("must not request an unauthenticated cookie export")

    monkeypatch.delenv("AYA_HOST_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AYA_YTDLP_COOKIES", raising=False)
    monkeypatch.delenv("AYA_YTDLP_COOKIES_FROM_BROWSER", raising=False)
    import urllib.request
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: Opener())
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_TEXT", None)
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_LAST_FAILURE", 0.0)

    assert ytdlp._cookies_setting("https://youtube.com/watch?v=abc") == {}
    assert ytdlp._cookies_setting("https://youtube.com/watch?v=abc") == {}
    assert calls == []


def test_netscape_parser_keeps_http_only_and_filters_expired_and_other_domains() -> None:
    text = "\n".join([
        "# Netscape HTTP Cookie File",
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET",
        ".youtube.com\tTRUE\t/\tTRUE\t1\tOLD\tOLDVALUE",
        ".bank.example\tTRUE\t/\tTRUE\t9999999999\tSESSION\tPRIVATE",
        "",
    ])
    parsed = ytdlp._parse_netscape_cookies(text, "www.youtube.com", now=100)
    assert len(parsed) == 1
    assert parsed[0]["name"] == "SID"
    assert parsed[0]["value"] == "SECRET"
    assert parsed[0]["httpOnly"] is True
    assert ytdlp._parse_netscape_cookies(text, "vimeo.com", now=100) == []


def test_login_hint_does_not_echo_url_or_extractor_error() -> None:
    hint = ytdlp._login_error("https://youtube.com/watch?v=secret-id: cookie token")
    assert "Sign in to YouTube" in hint
    assert "secret-id" not in hint
    assert "cookie token" not in hint
    assert "Camoufox" in hint


def test_ytdlp_temp_cookie_file_is_removed_when_extraction_fails(monkeypatch, tmp_path: Path) -> None:
    import sys
    import types

    cookie_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET\n"
    seen: list[Path] = []
    class YDL:
        def __init__(self, options):
            self.options = options
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def extract_info(self, url, download=False):
            path = Path(self.options["cookiefile"])
            seen.append(path)
            assert path.read_text(encoding="utf-8") == cookie_text
            raise RuntimeError("network temporarily unavailable")

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    monkeypatch.setattr(ytdlp, "_cookies_setting", lambda url, refresh=False: {"_aya_cookie_text": cookie_text})
    import pytest
    with pytest.raises(ytdlp.YtDlpError, match="RuntimeError"): 
        ytdlp._extract("https://youtube.com/watch?v=abc", {"_aya_cookie_text": cookie_text}, download=False)
    assert seen and not seen[0].exists()
    assert "SECRET" not in json.dumps({"error": "network temporarily unavailable"})


def test_automatic_cookie_text_cache_never_creates_a_shared_file(monkeypatch, tmp_path: Path) -> None:
    import sys
    import types

    cookie_text = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tSECRET\n"
    seen_cookie_paths: list[Path] = []

    class YDL:
        def __init__(self, options):
            self.options = options
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def extract_info(self, url, download=False):
            path = Path(self.options["cookiefile"])
            seen_cookie_paths.append(path)
            assert path.read_text(encoding="utf-8") == cookie_text
            return {"id": "1", "title": "x", "ext": "mp4"}
        def prepare_filename(self, info): return str(tmp_path / "x.mp4")

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=YDL))
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_TEXT", cookie_text)
    monkeypatch.setattr(ytdlp, "_AUTO_COOKIE_FETCHED_AT", 1e20)
    options = {"_aya_cookie_text": cookie_text}
    info, _ = ytdlp._extract("https://youtube.com/watch?v=abc", options, download=False)
    assert info["title"] == "x"
    assert len(seen_cookie_paths) == 1
    assert not seen_cookie_paths[0].exists()
    assert "cookiefile" not in options
    assert options["_aya_cookie_text"] == cookie_text  # RAM only, no shared file
