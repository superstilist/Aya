"""Isolated workspace sandbox for Aya (Docker HTTP runner + local base-mode fallback)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("aya.sandbox")
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SANDBOX_ROOT = _PROJECT_ROOT / "data" / "aya_env"
_MAX_OUTPUT_CHARS = 12000
_MAX_FILE_BYTES = 2 * 1024 * 1024


def sandbox_root() -> Path:
    configured = os.environ.get("AYA_SANDBOX_DIR", "").strip()
    root = Path(configured).expanduser().resolve() if configured else DEFAULT_SANDBOX_ROOT.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_rel(rel_path: str, *, root: Path | None = None) -> Path:
    base = (root or sandbox_root()).resolve()
    base.mkdir(parents=True, exist_ok=True)
    raw = str(rel_path or "").strip()
    if not raw or raw in {".", "./"}:
        return base
    if Path(raw).is_absolute():
        raise ValueError("sandbox paths must be relative")
    target = (base / raw).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError("path escapes sandbox root") from exc
    return target


def local_list(rel_path: str = "", *, root: Path | None = None) -> list[dict[str, Any]]:
    target = _resolve_rel(rel_path, root=root)
    if not target.exists():
        raise FileNotFoundError(f"path not found: {rel_path or '.'}")
    if target.is_file():
        return [{"name": target.name, "type": "file", "size": target.stat().st_size}]
    entries: list[dict[str, Any]] = []
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
        entries.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": 0 if child.is_dir() else child.stat().st_size,
            }
        )
    return entries


def local_read(rel_path: str, *, root: Path | None = None) -> str:
    if not str(rel_path or "").strip():
        raise ValueError("path is required")
    target = _resolve_rel(rel_path, root=root)
    if not target.is_file():
        raise FileNotFoundError(f"file not found: {rel_path}")
    if target.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"file exceeds {_MAX_FILE_BYTES} bytes")
    return target.read_text(encoding="utf-8", errors="replace")[:_MAX_OUTPUT_CHARS]


def local_write(rel_path: str, content: str, *, root: Path | None = None) -> str:
    if not str(rel_path or "").strip():
        raise ValueError("path is required")
    target = _resolve_rel(rel_path, root=root)
    data = str(content or "")
    if len(data.encode("utf-8")) > _MAX_FILE_BYTES:
        raise ValueError(f"content exceeds {_MAX_FILE_BYTES} bytes")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(data, encoding="utf-8")
    return f"Wrote {len(data)} chars to {rel_path}"


def local_read_binary(rel_path: str, *, root: Path | None = None) -> str:
    """Return base64 file content for binary artifacts such as screenshots."""
    import base64

    target = _resolve_rel(rel_path, root=root)
    if not target.is_file():
        raise FileNotFoundError(f"file not found: {rel_path}")
    if target.stat().st_size > _MAX_FILE_BYTES:
        raise ValueError(f"file exceeds {_MAX_FILE_BYTES} bytes")
    return base64.b64encode(target.read_bytes()).decode("ascii")


def local_delete(rel_path: str, *, root: Path | None = None) -> str:
    base = (root or sandbox_root()).resolve()
    if not str(rel_path or "").strip():
        raise ValueError("path is required")
    target = _resolve_rel(rel_path, root=base)
    if target == base:
        raise ValueError("cannot delete sandbox root")
    if not target.exists():
        raise FileNotFoundError(f"path not found: {rel_path}")
    if target.is_dir():
        shutil.rmtree(target)
        return f"Deleted directory {rel_path}"
    target.unlink()
    return f"Deleted file {rel_path}"


def local_exec(
    command: str, *, timeout: float = 30.0, root: Path | None = None
) -> dict[str, Any]:
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("command is required")
    base = (root or sandbox_root()).resolve()
    base.mkdir(parents=True, exist_ok=True)
    capped = max(1.0, min(float(timeout), 60.0))
    # Minimal environment: never forward API keys or Telegram secrets into sandboxed commands.
    safe_env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "LANG", "PYTHONIOENCODING", "PLAYWRIGHT_BROWSERS_PATH"}
    }
    safe_env["AYA_SANDBOX_DIR"] = str(base)
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(base),
            env=safe_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=capped,
        )
        return {
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "")[:_MAX_OUTPUT_CHARS],
            "stderr": (proc.stderr or "")[:_MAX_OUTPUT_CHARS],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "returncode": -1,
            "stdout": str(exc.stdout or "")[:_MAX_OUTPUT_CHARS],
            "stderr": f"Command timed out after {capped:.1f}s",
        }


async def run_sandbox_action(action: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Dispatch sandbox action to Docker sandbox service when configured, else local base mode."""
    remote_url = os.environ.get("AYA_SANDBOX_URL", "").strip().rstrip("/")
    token = os.environ.get("AYA_SANDBOX_TOKEN", "").strip()
    if remote_url:
        import httpx

        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        async with httpx.AsyncClient(timeout=70.0) as client:
            resp = await client.post(
                f"{remote_url}/action",
                json={"action": action, "arguments": arguments},
                headers=headers,
            )
            data = resp.json()
            if resp.status_code >= 300:
                raise RuntimeError(str(data.get("error") or f"sandbox HTTP {resp.status_code}"))
            return data

    if action == "list":
        return {"entries": await asyncio.to_thread(local_list, str(arguments.get("path", "")))}
    if action == "read":
        return {"content": await asyncio.to_thread(local_read, str(arguments.get("path", "")))}
    if action == "read_binary":
        return {
            "content": await asyncio.to_thread(
                local_read_binary, str(arguments.get("path", ""))
            )
        }
    if action == "write":
        return {
            "message": await asyncio.to_thread(
                local_write, str(arguments.get("path", "")), str(arguments.get("content", ""))
            )
        }
    if action == "delete":
        return {"message": await asyncio.to_thread(local_delete, str(arguments.get("path", "")))}
    if action == "exec":
        return await asyncio.to_thread(
            local_exec,
            str(arguments.get("command", "")),
            timeout=float(arguments.get("timeout", 30.0) or 30.0),
        )
    raise ValueError(f"unknown sandbox action: {action}")


def serve_sandbox(host: str = "0.0.0.0", port: int = 8090) -> None:
    """Minimal stdlib HTTP daemon run inside the isolated `sandbox` container."""
    expected_token = os.environ.get("AYA_SANDBOX_TOKEN", "").strip()
    root = sandbox_root()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return None

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(200, {"status": "ok", "root": str(root)})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/action":
                self._send(404, {"error": "not found"})
                return
            if expected_token:
                supplied = self.headers.get("Authorization", "")
                if not secrets.compare_digest(supplied, f"Bearer {expected_token}"):
                    self._send(401, {"error": "unauthorized"})
                    return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                action = str(body.get("action") or "")
                args = body.get("arguments") or {}
                if action == "list":
                    self._send(200, {"entries": local_list(str(args.get("path", "")), root=root)})
                elif action == "read":
                    self._send(200, {"content": local_read(str(args.get("path", "")), root=root)})
                elif action == "read_binary":
                    self._send(
                        200,
                        {"content": local_read_binary(str(args.get("path", "")), root=root)},
                    )
                elif action == "write":
                    self._send(
                        200,
                        {"message": local_write(str(args.get("path", "")), str(args.get("content", "")), root=root)},
                    )
                elif action == "delete":
                    self._send(200, {"message": local_delete(str(args.get("path", "")), root=root)})
                elif action == "exec":
                    self._send(
                        200,
                        local_exec(
                            str(args.get("command", "")),
                            timeout=float(args.get("timeout", 30.0) or 30.0),
                            root=root,
                        ),
                    )
                else:
                    self._send(400, {"error": f"unknown action: {action}"})
            except Exception as exc:  # noqa: BLE001
                self._send(400, {"error": str(exc)})

    server = ThreadingHTTPServer((host, int(port)), Handler)
    server.serve_forever()


if __name__ == "__main__":
    serve_sandbox(
        host=os.environ.get("AYA_SANDBOX_HOST", "0.0.0.0"),
        port=int(os.environ.get("AYA_SANDBOX_PORT", "8090")),
    )
