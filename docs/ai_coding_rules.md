# Aya — AI Coding Rules

Fast-reference rules for coding agents. For architecture detail, see
`docs/how_it_works.md`.

---

## Project in 3 sentences

- Aya is an OpenAI-compatible inference server plus a Telegram **user-account**
  client (TDLib, not a bot).
- Memory is server-side: Markdown diary files, Qdrant semantic index, working
  memory and emotional state.
- `.env` holds the provider; `config.toml` holds runtime settings; `data/`
  holds mutable state.

---

## Hard rules

1. **Config is truth**. No hardcoded URLs, model names, tokens, or paths. Read
   from `config.toml`, `.env`, or module constants in `aya/api/shared.py`.
2. **Never leak secrets**. Mask API keys with `to_dict()`; use `to_dict_full()`
   only for persistence. Never log Telegram credentials or session data.
3. **Async for I/O**. HTTP, file, Qdrant and Telegram operations use
   `async/await`.
4. **Tool pattern**. Core tools subclass `Tool` from `aya/tools/runtime.py`,
   implement `async run(arguments: dict)` and return `ToolResult`. Register new
   tools in `build_registry()` and document them in `aya/tools/tools.md`.
5. **Thread-safe persistence**. JSON writes use temp-file replace plus
   `threading.RLock()`.
6. **Prompts are markdown**. Persona text lives in `aya/prompts/`; Telegram
   prompts in `aya/telegram/prompts/`. No long prompt strings in Python.
7. **Type hints required** on public functions and methods.
8. **`data/` is user data**. Read it freely for context, but never delete or
   rewrite diary entries, media, sessions or working state without explicit
   confirmation.
9. **Memory has one engine**. Use `get_default_engine()` from
   `aya.memory.diary`; never construct an ad-hoc `DiaryEngine` in a request or
   tool path.
10. **Run diagnostics after changes**. `python -m compileall -q aya main.py`
    and `python -m pytest`.

---

## File map

| Path | Role |
|---|---|
| `main.py` | Launcher: Telegram client + uvicorn |
| `aya/api/app.py` | FastAPI factory, lifespan, diary/control wiring |
| `aya/api/shared.py` | Shared imports, paths, caches |
| `aya/api/helpers.py` | Tool execution + proactive loops |
| `aya/api/prompt_helpers.py` | System prompt assembly + diary injection |
| `aya/api/routes/*.py` | HTTP route groups |
| `config.toml` | Server, proactive, memory, Telegram settings |
| `aya/env_config.py` | `.env` loading + 9Router settings |
| `aya/router_client.py` | Native 9Router client (the only chat path) |
| `aya/core/config/manager.py` | TOML config engine |
| `aya/core/exceptions.py` | `AyaError`, `ConfigurationError` |
| `aya/core/state.py` | `AyaState` + `StateManager` |
| `aya/core/working_memory.py` | `WorkingMemory` + manager singleton |
| `aya/memory/diary/` | Engine, storage, retriever, index, consolidation |
| `aya/memory/vector/` | Embedding providers, Qdrant + local stores |
| `aya/telegram/user_client.py` | TDLib client with persistent session |
| `aya/telegram/autoreply.py` | Auto-reply loop + owner commands |
| `aya/telegram/control.py` | Persistent allowlist / mute / proactive store |
| `aya/telegram/chat_store.py` | Private-chat history store |
| `aya/tools/runtime.py` | Tool registry + built-in tools |

---

## How code works

### Inference

1. `POST /v1/chat/completions` (or `/stream`).
2. `RouterClient` sends messages directly to the single 9Router endpoint
   using `ENDPOINT` + `MODEL_KEY`. No provider selection, combos or failover.
3. `_build_system_prompt_for_request()` injects prompts, tools, state, working
   memory, recent context and `<your_diary>` memories.
4. The reply (or SSE chunks) is returned as-is; upstream errors such as 429 are
   passed through.
5. XML tool calls run for up to five rounds and are fed back.

### Telegram

1. TDLib update → `AutoResponder.handle_update()`.
2. `TelegramControlStore` enforces allowlist, mute, groups; owner commands are
   answered locally.
3. Messages batch for a short quiet window, then post to the API with
   `source="telegram"` and `context_id="telegram:<chat_id>"`.
4. The reply goes out with typing delays and a threaded reply.
5. Proactive messages are polled from `/proactive/poll?channel=tg`.

### Memory

- **Diary**: Markdown source of truth in `data/diary/`
- **Index**: `gemini/gemini-embedding-2-preview` → Qdrant `aya_diary`
- **Fallback**: `data/vector/` persistent local cosine store
- **Working memory**: `data/working/working_memory.json`
- **State**: `data/working/state.json`
- **Telegram control**: `data/telegram_control.json`

---

## Extension patterns

- **Change the router endpoint/model**: edit `ENDPOINT` / `MODEL_KEY` in `.env`
  and restart. Do not add a provider registry.
- **New tool**: class in `aya/tools/runtime.py` subclassing `Tool`, register in
  `build_registry()`, document in `aya/tools/tools.md`.
- **New route**: add to the matching module in `aya/api/routes/` and register it
  in `aya/api/app.py`.
- **New embedding backend**: implement `EmbeddingProvider` in
  `aya/memory/vector/embeddings.py` and extend `build_embedding_provider()`.
- **New vector backend**: implement the store protocol in
  `aya/memory/vector/stores.py` and use it from `DiaryVectorIndex`.

---

## Workflow

- Small fix: do it, summarize the change.
- Medium: 1–3 sentence plan, then proceed.
- Big/risky: ask clarifying questions first.
- Destructive: always confirm.
- After edits: run compile + tests.
- Language: Ukrainian for chat, English for rules/docs.

---

## Testing

- `python -m pytest` — offline suite, hash embeddings, temp directories.
- Never point tests at real Qdrant, the network, or `data/`.
- Add a test with every behavior change; regressions should fail loudly.
