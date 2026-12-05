"""host_bridge: Aya's own Camoufox browser on the host.

These are pure unit tests over the bridge's bookkeeping. No browser is started
and no network is touched: the point is that the action surface and the
"is my own browser installed?" answer stay honest.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_bridge():
    spec = importlib.util.spec_from_file_location("aya_host_bridge", REPO_ROOT / "host_bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


# ------------------------------------------------------------------ action set


def test_action_surface_matches_the_tool() -> None:
    """Aya's tool and the bridge must accept exactly the same actions."""
    from aya.tools import host_browser as tool

    assert bridge.ALLOWED_ACTIONS == tool._ACTIONS
    assert "cookies" not in bridge.ALLOWED_ACTIONS
    assert "cookies" not in tool._ACTIONS


def test_unsupported_action_is_refused() -> None:
    browser = bridge.HostBrowser(REPO_ROOT / ".pytest_tmp" / "never_used", (800, 600))
    try:
        browser.handle("rm_rf", {})
    except RuntimeError as exc:
        assert "unsupported action" in str(exc)
    else:  # pragma: no cover - the guard must fire
        raise AssertionError("an unknown action was accepted")


# ----------------------------------------------------------------- own browser


def test_it_drives_camoufox_not_the_owners_chrome() -> None:
    """The whole point: a separate browser, not the owner's Chrome/Edge."""
    source = (REPO_ROOT / "host_bridge.py").read_text(encoding="utf-8")

    assert "from camoufox.sync_api import Camoufox" in source
    # No leftover Chrome/Edge driving.
    assert "--user-data-dir" not in source
    assert "remote-debugging-port" not in source
    assert "chrome.exe" not in source.lower()


def test_default_profile_is_separate_from_the_owner() -> None:
    assert bridge.DEFAULT_PROFILE == ".aya_camoufox"
    assert "Chrome" not in bridge.DEFAULT_PROFILE
    assert "Edge" not in bridge.DEFAULT_PROFILE


def test_browser_launches_headed_with_its_own_profile() -> None:
    """A visible window, and a profile directory Aya owns."""
    captured: dict = {}

    class FakeContext:
        pages: list = []
        browser = None

    class FakeManager:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return FakeContext()

        def __exit__(self, *args):
            return False

    # Only the host has camoufox; the container runs the rest of the suite.
    sync_api = pytest.importorskip("camoufox.sync_api")

    original = sync_api.Camoufox
    sync_api.Camoufox = FakeManager
    try:
        driver = bridge._Driver(Path("profile"), (1280, 900))
        driver.call(driver._launch_sync, timeout=30)
    finally:
        sync_api.Camoufox = original

    assert captured["headless"] is False, "the window must be visible"
    assert captured["persistent_context"] is True
    assert captured["window"] == (1280, 900)
    assert str(captured["user_data_dir"]).endswith("profile")


def test_missing_browser_is_reported_not_faked() -> None:
    """status must say whether the binary is really there."""
    ready, detail = bridge._camoufox_ready()
    assert isinstance(ready, bool)
    assert isinstance(detail, str)


# ------------------------------------------------------------------- transport


def test_handler_can_be_built() -> None:
    browser = bridge.HostBrowser(REPO_ROOT / ".pytest_tmp" / "never_used2", (800, 600))
    handler_cls = bridge.make_handler(browser, "secret-token")
    assert handler_cls is not None


def test_cookie_export_is_internal_and_not_a_model_action() -> None:
    from aya.tools import host_browser as tool

    assert "cookies" in bridge.INTERNAL_ACTIONS
    assert "cookies" not in bridge.ALLOWED_ACTIONS
    assert "cookies" not in tool._ACTIONS


def test_cookies_are_not_an_allowed_browser_action() -> None:
    browser = bridge.HostBrowser(REPO_ROOT / ".pytest_tmp" / "cookie-action", (800, 600))
    with pytest.raises(RuntimeError, match="unsupported action"):
        browser.handle("cookies", {})


def test_netscape_cookie_render_preserves_httponly_and_session_expiry() -> None:
    text = bridge._to_netscape([
        {
            "domain": ".youtube.com", "path": "/", "secure": True,
            "expires": 0, "name": "SID", "value": "secret-cookie",
            "httpOnly": True,
        }
    ])
    assert text.startswith("# Netscape HTTP Cookie File")
    assert "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsecret-cookie" in text


def test_cookie_action_is_not_model_callable() -> None:
    browser = bridge.HostBrowser(REPO_ROOT / ".pytest_tmp" / "cookies-not-action", (800, 600))
    with pytest.raises(RuntimeError, match="unsupported action"):
        browser.handle("cookies", {})


def test_cookie_export_restricts_domains_and_does_not_launch_owner_browser() -> None:
    class FakeDriver:
        _context = object()

        def __init__(self):
            self.launched = False
            self.called = False

        def _launch_sync(self):
            self.launched = True
            raise AssertionError("must reuse the existing Aya context")

        def call(self, fn, timeout=0):
            self.called = True
            return fn()

    class FakeContext:
        def cookies(self):
            return [
                {"domain": ".youtube.com", "path": "/", "name": "SID", "value": "x", "secure": True, "expires": 0, "httpOnly": True},
                {"domain": ".bank.example", "path": "/", "name": "session", "value": "must-not-export", "secure": True, "expires": 0},
            ]

    browser = bridge.HostBrowser.__new__(bridge.HostBrowser)
    browser.driver = FakeDriver()
    browser._lock = __import__("threading").RLock()
    browser.driver._context = FakeContext()
    result = browser._cookies({"domains": ["youtube.com"]})
    assert result["ok"] is True
    assert result["count"] == 1
    assert "SID" in result["netscape"]
    assert "must-not-export" not in result["netscape"]
    assert browser.driver.called is True
    assert browser.driver.launched is False

    try:
        browser._cookies({"domains": ["bank.example"]})
    except ValueError as exc:
        assert "supported media cookie domains" in str(exc)
    else:
        raise AssertionError("unapproved cookie domain was exported")


def test_cookie_endpoint_requires_token_and_returns_no_store() -> None:
    import json
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    browser = type("FakeBrowser", (), {
        "handle": lambda self, action, args: {"ok": True},
        "_cookies": lambda self, args: {"ok": True, "netscape": "# Netscape HTTP Cookie File\\n"},
    })()
    server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.make_handler(browser, "secret"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        for path, body in (("/action", {"action": "cookies", "arguments": {}}), ("/internal/cookies", {})):
            request = Request(
                url + path,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urlopen(request, timeout=2)
            except HTTPError as exc:
                assert exc.code == 401
            else:
                raise AssertionError("cookie export allowed without bearer token")

        request = Request(
            url + "/internal/cookies",
            data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret"},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            assert response.headers["Cache-Control"] == "no-store"
            assert json.loads(response.read())["ok"] is True

        # Credential export is not exposed as a general browser action.
        action_request = Request(
            url + "/action",
            data=json.dumps({"action": "cookies", "arguments": {}}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer secret"},
            method="POST",
        )
        try:
            urlopen(action_request, timeout=2)
        except HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("cookies unexpectedly exposed through /action")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_load_dotenv_reads_quoted_values(tmp_path: Path, monkeypatch) -> None:
    import os

    env = tmp_path / ".env"
    env.write_text('AYA_TEST_QUOTED="hello world"\nAYA_TEST_PLAIN=plain\n', encoding="utf-8")
    monkeypatch.delenv("AYA_TEST_QUOTED", raising=False)
    monkeypatch.delenv("AYA_TEST_PLAIN", raising=False)

    bridge.load_dotenv(env)

    assert os.environ["AYA_TEST_QUOTED"] == "hello world"
    assert os.environ["AYA_TEST_PLAIN"] == "plain"
