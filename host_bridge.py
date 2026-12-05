"""Host browser bridge — Aya's own browser, running on the owner's PC.

Aya lives in a container and cannot launch GUI programs on the host. This small
server runs *on the host* and exposes one browser over HTTP, so Aya can open
pages, read text and links, click, type and screenshot.

The browser is **Camoufox** — a Firefox build hardened against fingerprinting
and automation detection — with its own private profile directory. That means:

  * Aya never touches the owner's Chrome/Edge profile, tabs, history or cookies.
  * Aya has her own separate browser identity and her own logins.
  * Sites that block "headless Chromium" see an ordinary Firefox instead.

Run it on the host:

    python host_bridge.py

Then Aya reaches it at http://host.docker.internal:9334 with the token from
`.env` (`AYA_HOST_BRIDGE_TOKEN`).

Security notes:
  * binds 0.0.0.0 so the container can reach it, but every call needs the
    bearer token, and only a fixed set of browser actions exists — no shell.
  * the separate profile means Aya's cookies/logins are her own and the
    owner's session is untouched.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_PORT = 9334
DEFAULT_PROFILE = ".aya_camoufox"
DEFAULT_WINDOW = (1280, 900)

# Camoufox ships its own Firefox build; these are the process names it uses.
_BROWSER_PROCESS_NAMES = ("camoufox.exe", "firefox.exe")


def _http_json(url: str, timeout: float = 2.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def _camoufox_ready() -> tuple[bool, str]:
    """Is the camoufox package installed together with its browser binary?"""
    try:
        import camoufox  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, f"camoufox is not installed: {exc}"
    try:
        from camoufox.pkgman import installed_verstr

        return True, installed_verstr()
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


class _Driver:
    """Owns the browser. Playwright's sync API must live on one thread, so every
    request is funnelled through a single worker thread and answered by queue."""

    def __init__(self, profile: Path, window: tuple[int, int]) -> None:
        self.profile = profile
        self.window = window
        self._inbox: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._context = None
        self._page = None
        self._browser_version = ""
        self._pid: int | None = None

    # ------------------------------------------------------------------ thread

    def _ensure_thread(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="camoufox", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._inbox.get()
            if item is None:
                break
            fn, reply, box = item
            try:
                box["value"] = fn()
            except BaseException as exc:  # noqa: BLE001
                box["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                reply.set()

    def call(self, fn, timeout: float = 120.0):
        """Run `fn` on the browser thread and return its value (or raise)."""
        self._ensure_thread()
        reply = threading.Event()
        box: dict[str, Any] = {}
        self._inbox.put((fn, reply, box))
        if not reply.wait(timeout):
            raise TimeoutError("browser thread did not answer in time")
        if "error" in box:
            raise RuntimeError(box["error"])
        return box.get("value")

    # --------------------------------------------------------------- lifecycle

    def _launch_sync(self):
        from camoufox.sync_api import Camoufox

        self.profile.mkdir(parents=True, exist_ok=True)
        opts = {
            "headless": False,
            "persistent_context": True,
            "user_data_dir": str(self.profile),
            "window": self.window,
            "locale": ["en-US", "en"],
            "humanize": True,
            "os": ["windows"],
            "i_know_what_im_doing": True,
        }
        # The Camoufox context manager keeps the patched Firefox alive for the
        # whole life of the process; we only need it to hand us the context.
        manager = Camoufox(**opts)
        context = manager.__enter__()
        self._manager = manager
        self._context = context
        self._pid = _find_browser_pid()
        try:
            self._browser_version = f"Camoufox {context.browser.version}" if context.browser else "Camoufox"
        except Exception:  # noqa: BLE001
            self._browser_version = "Camoufox"
        return context

    def ensure(self):
        if self._context is not None:
            return self._context
        self._ensure_thread()
        return self.call(self._launch_sync, timeout=180.0)

    def _page_sync(self, create: bool = True):
        if self._context is None:
            self._launch_sync()
        context = self._context
        pages = [p for p in context.pages if not p.is_closed()]
        if pages:
            return pages[0]
        if not create:
            return None
        return context.new_page()

    def page(self):
        return self.call(lambda: self._page_sync(True))

    def close(self) -> None:
        def _close():
            manager = getattr(self, "_manager", None)
            self._context = None
            self._page = None
            if manager is not None:
                manager.__exit__(None, None, None)
                self._manager = None

        try:
            self.call(_close, timeout=60.0)
        except Exception:  # noqa: BLE001
            pass

    def info(self) -> dict:
        return {
            "running": self._context is not None,
            "browser": self._browser_version,
            "profile": str(self.profile),
        }

    def promote_window(self) -> None:
        """Restore and raise Aya's browser window so the owner can watch."""
        _promote_window(self._pid)


def _find_browser_pid() -> int | None:
    """PID of the Camoufox/Firefox process we just launched, if we can tell."""
    if sys.platform != "win32":
        return None
    try:
        import subprocess

        out = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                "Get-Process -Name camoufox,firefox -ErrorAction SilentlyContinue | "
                "Select-Object Id,StartTime | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout.strip()
        if not out:
            return None
        rows = json.loads(out)
        if isinstance(rows, dict):
            rows = [rows]
        # The newest process is the one we started.
        best = max(rows, key=lambda r: str(r.get("StartTime") or ""))
        return int(best["Id"])
    except Exception:  # noqa: BLE001
        return None


def _promote_window(pid: int | None) -> None:
    """Bring Aya's browser window to the front (Windows only)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        candidates: list[tuple[int, str]] = []

        def collect(hwnd, _):
            if pid is not None:
                owner = wt.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value != pid:
                    return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if "Mozilla" not in cls.value:
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if not length:
                return True
            title = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title, length + 1)
            candidates.append((hwnd, title.value))
            return True

        user32.EnumWindows(ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)(collect), 0)
        if not candidates:
            return
        hwnd = candidates[0][0]
        SW_RESTORE = 9
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        pass


class HostBrowser:
    """The action surface Aya talks to over HTTP."""

    def __init__(self, profile: Path, window: tuple[int, int] = DEFAULT_WINDOW) -> None:
        self.driver = _Driver(profile, window)
        self._lock = threading.Lock()

    # ------------------------------------------------------------- primitives

    @staticmethod
    def _text(page) -> str:
        try:
            return page.inner_text("body", timeout=15000)
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _links(page) -> list[dict]:
        try:
            return page.eval_on_selector_all(
                "a[href]",
                """els => els.map(a => ({
                    text: (a.innerText || '').trim().slice(0, 80),
                    href: a.href
                })).filter(l => l.href.startsWith('http')).slice(0, 200)""",
            )
        except Exception:  # noqa: BLE001
            return []

    def _describe(self, page) -> dict:
        try:
            url = page.url
        except Exception:  # noqa: BLE001
            url = ""
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            title = ""
        return {"ok": True, "url": url, "title": title}

    # ------------------------------------------------------------------ public

    def handle(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if action not in ALLOWED_ACTIONS:
            raise RuntimeError(f"unsupported action: {action}")
        if action == "status":
            ready, version = _camoufox_ready()
            info = self.driver.info()
            return {
                "ok": True,
                "running": info["running"],
                "browser": info["browser"] or version,
                "installed": ready,
                "profile": info["profile"],
            }
        if action == "close":
            self.driver.close()
            return {"ok": True, "message": "browser closed"}
        if action == "cookies":
            return self._cookies(args)

        with self._lock:
            result = self.driver.call(lambda: self._act(action, args))
        self.driver.promote_window()
        return result

    def _cookies(self, args: dict[str, Any]) -> dict[str, Any]:
        """Export live browser cookies in Netscape format for yt-dlp.

        Opening the browser (rather than reading cookies.sqlite from disk) is
        deliberate: the DB is locked while Firefox runs and its WAL may not be
        flushed, so the file can be stale or unreadable.
        """
        domains = args.get("domains") or ["youtube.com", "google.com"]
        if not isinstance(domains, list) or not domains:
            raise ValueError("domains must be a nonempty list")
        domains = [str(d).strip().lower() for d in domains]
        if any(d not in COOKIE_DOMAINS for d in domains):
            raise ValueError("only supported media cookie domains may be exported")

        def _collect() -> list[dict[str, Any]]:
            # Already on the driver thread: ensure() would queue another call
            # to this same thread and deadlock if the browser is not launched.
            context = self.driver._context or self.driver._launch_sync()
            cookies = context.cookies()
            out: list[dict[str, Any]] = []
            now = time.time()
            for cookie in cookies:
                domain = str(cookie.get("domain") or "").lstrip(".").lower()
                expires = float(cookie.get("expires") or 0)
                if expires and expires <= now:
                    continue
                if not domain:
                    continue
                if not any(domain == d or domain.endswith("." + d) for d in domains):
                    continue
                out.append(
                    {
                        "domain": str(cookie.get("domain") or ""),
                        "path": str(cookie.get("path") or "/"),
                        "secure": bool(cookie.get("secure")),
                        "expires": float(cookie.get("expires") or 0),
                        "name": str(cookie.get("name") or ""),
                        "value": str(cookie.get("value") or ""),
                        "httpOnly": bool(cookie.get("httpOnly")),
                    }
                )
            return out

        with self._lock:
            rows = self.driver.call(_collect, timeout=180.0)
        if not rows:
            return {
                "ok": False,
                "count": 0,
                "message": (
                    "no cookies found for " + ", ".join(domains) + ". "
                    "Open the browser and sign in once, then try again."
                ),
                "netscape": "",
            }
        return {
            "ok": True,
            "count": len(rows),
            "domains": domains,
            "netscape": _to_netscape(rows),
        }

    def _act(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        page = self.driver._page_sync(True)

        if action == "open":
            url = str(args.get("url") or "").strip()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            out = self._describe(page)
            out["text"] = self._text(page)[:20000]
            out["links"] = self._links(page)
            return out

        if action == "extract":
            out = self._describe(page)
            out["text"] = self._text(page)[:20000]
            out["links"] = self._links(page)
            return out

        if action == "links":
            out = self._describe(page)
            out["links"] = self._links(page)
            return out

        if action == "html":
            out = self._describe(page)
            out["html"] = page.content()[:200000]
            return out

        if action == "click":
            page.click(str(args["selector"]), timeout=20000)
            page.wait_for_timeout(600)
            return self._describe(page)

        if action == "type":
            page.fill(str(args["selector"]), str(args.get("text") or ""), timeout=20000)
            return self._describe(page)

        if action == "press":
            page.keyboard.press(str(args.get("key") or "Enter"))
            page.wait_for_timeout(400)
            return self._describe(page)

        if action == "scroll":
            dy = int(args.get("dy") or 600)
            page.mouse.wheel(0, dy)
            page.wait_for_timeout(400)
            return self._describe(page)

        if action == "wait":
            page.wait_for_timeout(int(args.get("ms") or 1000))
            return self._describe(page)

        if action == "back":
            page.go_back(timeout=30000)
            page.wait_for_timeout(500)
            return self._describe(page)

        if action == "forward":
            page.go_forward(timeout=30000)
            page.wait_for_timeout(500)
            return self._describe(page)

        if action == "reload":
            page.reload(timeout=60000)
            page.wait_for_timeout(800)
            return self._describe(page)

        if action == "screenshot":
            full = bool(args.get("full_page"))
            raw = page.screenshot(full_page=full, type="png")
            out = self._describe(page)
            out["png_base64"] = base64.b64encode(raw).decode("ascii")
            return out

        raise RuntimeError(f"unsupported action: {action}")


def _to_netscape(rows: list[dict[str, Any]]) -> str:
    """Render cookies as a Netscape cookie file (what yt-dlp expects)."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Exported by aya-host-bridge for yt-dlp",
        "",
    ]
    for row in rows:
        domain = str(row.get("domain") or "")
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        expires = max(0, int(float(row.get("expires") or 0)))
        if row.get("httpOnly"):
            domain = "#HttpOnly_" + domain
        # Zero is Netscape's session-cookie expiry; don't invent a long lifetime.
        if any("\n" in str(row.get(k) or "") or "\t" in str(row.get(k) or "")
               for k in ("domain", "path", "name", "value")):
            continue
        lines.append(
            "\t".join(
                [
                    domain,
                    include_sub,
                    str(row.get("path") or "/"),
                    "TRUE" if row.get("secure") else "FALSE",
                    str(expires),
                    str(row.get("name") or ""),
                    str(row.get("value") or ""),
                ]
            )
        )
    return "\n".join(lines) + "\n"


ALLOWED_ACTIONS = {
    "status",
    "close",
    "open",
    "extract",
    "links",
    "html",
    "click",
    "type",
    "press",
    "scroll",
    "wait",
    "back",
    "forward",
    "reload",
    "screenshot",
}

# Internal credential transfer, never a model-facing browser action.
INTERNAL_ACTIONS = {"cookies"}
COOKIE_DOMAINS = frozenset({"youtube.com", "google.com", "googlevideo.com"})


def make_handler(browser: HostBrowser, token: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") in {"", "/health"}:
                self._send(200, {"status": "ok", "service": "aya-host-bridge"})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            if path not in {"/action", "/internal/cookies"}:
                self._send(404, {"error": "not found"})
                return
            if path == "/internal/cookies" and not token:
                self._send(403, {"error": "cookie export requires a bridge token"})
                return
            if token:
                header = self.headers.get("Authorization", "")
                if header != f"Bearer {token}":
                    self._send(401, {"error": "unauthorized"})
                    return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._send(400, {"error": "bad JSON"})
                return
            if path == "/internal/cookies":
                try:
                    payload = browser._cookies({"domains": ["youtube.com", "google.com", "googlevideo.com"]})
                    self._send(200, payload)
                except Exception as exc:  # noqa: BLE001
                    safe_detail = str(exc).splitlines()[0][:240]
                    print(f"internal cookie export failed: {type(exc).__name__}: {safe_detail}", file=sys.stderr)
                    self._send(500, {"error": type(exc).__name__})
                return
            action = str(body.get("action") or "").strip()
            if action not in ALLOWED_ACTIONS:
                self._send(400, {"error": f"unsupported action: {action}"})
                return
            try:
                self._send(200, browser.handle(action, body.get("arguments") or {}))
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": str(exc)[:800]})

        def log_message(self, *args) -> None:
            pass

    return Handler


def load_dotenv(path: Path = Path(".env")) -> None:
    """Read simple KEY=VALUE lines from .env without extra dependencies."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def main() -> None:
    parser = argparse.ArgumentParser(description="Aya host browser bridge (Camoufox)")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--profile", default="")
    parser.add_argument("--token", default="")
    parser.add_argument("--host", default="")
    parser.add_argument("--width", type=int, default=DEFAULT_WINDOW[0])
    parser.add_argument("--height", type=int, default=DEFAULT_WINDOW[1])
    args = parser.parse_args()

    load_dotenv()
    port = args.port or int(os.environ.get("AYA_HOST_BRIDGE_PORT", DEFAULT_PORT))
    profile_arg = args.profile or os.environ.get("AYA_HOST_PROFILE", DEFAULT_PROFILE)
    token = args.token or os.environ.get("AYA_HOST_BRIDGE_TOKEN", "")
    host = args.host or os.environ.get("AYA_HOST_BRIDGE_BIND", "0.0.0.0")

    profile = Path(profile_arg).expanduser().resolve()
    browser = HostBrowser(profile, (args.width, args.height))

    ready, detail = _camoufox_ready()
    if not ready:
        print(f"WARNING: {detail}", file=sys.stderr)
        print("         Run: python -m camoufox fetch", file=sys.stderr)

    if not token:
        print(
            "WARNING: no token set. Anyone on your network could drive this browser.\n"
            "         Set AYA_HOST_BRIDGE_TOKEN in .env to require one.",
            file=sys.stderr,
        )

    handler = make_handler(browser, token)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"aya host bridge listening on http://{host}:{port}")
    print(f"  browser: Camoufox (own profile, own identity)")
    print(f"  profile: {profile}")
    print(f"  window:  {args.width}x{args.height}")
    print(f"  token required: {'yes' if token else 'NO'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        server.server_close()
        browser.driver.close()


if __name__ == "__main__":
    main()
