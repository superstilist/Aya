"""Settings routes: system prompt only (no provider/quota management)."""

from __future__ import annotations

from aya.api.shared import Any, FastAPI, JSONResponse, Request
from aya.api.prompt_helpers import (
    _DEFAULT_SYSTEM_PROMPT,
    _SYSTEM_PROMPTS_DIR,
    _prompts_dir_path,
)


def register(app: FastAPI) -> None:
    @app.get("/settings/system_prompt")
    async def system_prompt_settings() -> dict[str, Any]:
        return {
            "system_prompt": getattr(app.state, "system_prompt", _DEFAULT_SYSTEM_PROMPT)
        }

    @app.put("/settings/system_prompt")
    async def update_system_prompt(request: Request) -> JSONResponse:
        body = await request.json()
        prompt = str(body.get("system_prompt", "")).strip()
        if not prompt:
            return JSONResponse({"error": "system_prompt is required"}, status_code=400)
        app.state.system_prompt = prompt
        saved = False
        prompts_dir = _prompts_dir_path(app.state.config)
        if prompts_dir is not None:
            try:
                (prompts_dir / "core.md").write_text(prompt + "\n", encoding="utf-8")
                saved = True
            except OSError:
                pass
        return JSONResponse(
            {
                "system_prompt": prompt,
                "saved_to_file": saved,
                "prompts_dir": _SYSTEM_PROMPTS_DIR,
            }
        )

    @app.get("/settings/system_prompt/file")
    async def system_prompt_file_settings() -> dict[str, Any]:
        prompts_dir = _prompts_dir_path(app.state.config)
        return {
            "prompts_dir": _SYSTEM_PROMPTS_DIR,
            "resolved_dir": str(prompts_dir) if prompts_dir else None,
            "prompt_files": sorted(
                p.name
                for p in prompts_dir.iterdir()
                if p.is_file() and p.suffix.lower() in {".md", ".txt"}
            )
            if prompts_dir
            else [],
        }
