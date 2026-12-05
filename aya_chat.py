"""Simple CMD chat client for Aya.

Usage:
    python aya_chat.py "Your message here"
    python aya_chat.py
    echo "hello" | python aya_chat.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = (os.environ.get("AYA_API_URL") or "http://127.0.0.1:8081").strip().rstrip("/")


def _api_key() -> str:
    for key in ("AYA_API_KEY", "API_KEY", "NINEROUTER_API_KEY"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    env_path = Path(__file__).resolve().parent / ".env"
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() in {"AYA_API_KEY", "API_KEY", "NINEROUTER_API_KEY"}:
                val = v.strip().strip('"').strip("'")
                if val:
                    return val
    return ""


def send_chat(message: str, user: str = "cmd") -> str:
    payload = json.dumps({
        "model": "",
        "messages": [{"role": "user", "content": message}],
        "user": user,
        "source": "cmd",
        "stream": False,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    token = _api_key()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        f"{BASE_URL}/v1/chat/completions",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            return content.strip() or "(empty response)"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return f"[HTTP {exc.code}] {body}"
    except Exception as exc:  # noqa: BLE001
        return f"[ERROR] {exc}"


def main() -> int:
    if len(sys.argv) > 1:
        print(send_chat(" ".join(sys.argv[1:])))
        return 0

    print("Aya CMD chat. Empty line to quit.\n")
    while True:
        try:
            msg = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not msg:
            continue
        if msg.lower() in {"/exit", "/quit"}:
            return 0
        print("aya>", send_chat(msg))


if __name__ == "__main__":
    raise SystemExit(main())
