# Aya — Coding Rules

Detailed conventions and hard rules for the Aya project.

---

## Hard rules

1. **Config is truth**. Settings live in `config.toml`; secrets and the model
   endpoint live in `.env`. Do not hardcode provider URLs, model names, tokens
   or absolute paths in Python.
2. **Never leak secrets**. Mask API keys in every external representation with
   `ProviderConfig.to_dict()`; use `to_dict_full()` only for persistence. Never
   log Telegram credentials, session databases or `.env` contents.
3. **Async for I/O**. HTTP, file access, Qdrant calls and Telegram operations
   use `async/await`.
4. **Tool pattern**. Core tools subclass `Tool` from `aya/tools/runtime.py`,
   implement `async run(arguments: dict)` and return `ToolResult`. Register in
   `build_registry()` and declare the name in the `provides:` list of the
   owning `aya/skills/<name>/SKILL.md` — that list is the index the model
   actually sees. Add prose to `aya/tools/tools.md` only for the legacy
   full-documentation path.
5. **Thread-safe persistence**. JSON writes use temp-file replace plus
   `threading.RLock()`.
6. **Prompts in markdown**. Persona and behavior text lives in `aya/prompts/`
   and `aya/telegram/prompts/`; never inline long prompts in Python.
7. **Type hints on public API**. All public functions and methods are typed.
8. **`data/` is user data**. Reading for context is fine; deleting or rewriting
   diary entries, media, sessions or working state requires explicit
   confirmation.
9. **One diary engine**. Request and tool paths call
   `aya.memory.diary.get_default_engine()`. Do not build separate engines with
   their own embedding providers.
10. **Ask before destructive changes**. Wiping diary/history or changing the
    `.env` model requires confirmation.
11. **Run diagnostics after changes**. The interpreter is
    `.venv\Scripts\python.exe` (bare `python` is not on PATH here):
    ```powershell
    .\.venv\Scripts\python.exe -m compileall -q aya main.py
    .\.venv\Scripts\python.exe -m pytest -q
    ```
12. **One event loop for sync call sites**. Blocking threads (TDLib, media
    import) must use `aya.core.async_bridge.run_coroutine_sync()`, never
    `asyncio.run()` — a fresh loop per call rebuilds every connection pool.

---

## Language & style

- Python 3.11+ (`from __future__ import annotations` everywhere).
- Type hints on all public functions and methods.
- Dataclasses use `frozen=True, slots=True` for immutable value objects.
- Async/await for all I/O: HTTP, files, Qdrant, Telegram.
- Logging via `logging.getLogger("aya.<module>")`.

## Error handling

- Shared exceptions live in `aya/core/exceptions.py`: `AyaError`,
  `ConfigurationError`.
- 9Router errors are returned with their upstream status (e.g. 429).
- Vector/embedding errors: `VectorStoreError`, `EmbeddingError` — the diary
  index catches them and falls back to the local store.
- Never expose raw provider errors to API clients; return sanitized 4xx/5xx
  responses.

## Persistence

- JSON persistence uses the **temp-file replace pattern**:
  ```python
  fd, temp_path = tempfile.mkstemp(dir=_DIR, prefix="tmp_", suffix=".json")
  with os.fdopen(fd, "w", encoding="utf-8") as f:
      json.dump(data, f, ensure_ascii=False, indent=2)
      f.flush()
      os.fsync(fd)
  os.replace(temp_path, _FILE)
  ```
- File access is wrapped in `threading.RLock()`.
- Config persistence: `ConfigManager.save()` → `config.toml`.
- Diary: one Markdown file per entry; vectors are a derived index and never
  written into diary files.

## API key safety

- **Never** log or return raw API keys.
- `ProviderConfig.to_dict()` masks keys as `"configured"` and adds
  `api_key_count`.
- `ProviderConfig.to_dict_full()` exposes real keys; persistence only.

## Threading

- `StateManager`, `WorkingMemoryManager` and `TelegramControlStore` are
  lock-guarded singletons/file stores.
- FastAPI runs in ASGI mode; file I/O is the shared resource, not the event
  loop.

## Prompts

- Markdown files in `aya/prompts/` and `aya/telegram/prompts/`.
- Core prompts load from `system.prompts_dir`; Telegram prompts load through
  the prompt helpers.
- Never hardcode prompt text in Python files.

## Tests

- Tests live in `tests/` and run with `python -m pytest`.
- Use `HashEmbeddingProvider` and `LocalVectorStore` with `tmp_path`; tests
  must stay offline and must never touch `data/` or a live Qdrant.
