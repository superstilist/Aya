# Aya — Agent Brief

Fast reminder before any change. For details, see `RULES.md`, `STRUCTURE.md`, `SPEECH_STYLE.md`.

- Config is truth. Read from TOML, never hardcode URLs, models, tokens, or paths.
- Never leak secrets. Mask keys with `to_dict()`. Bot token is off-limits.
- Async for I/O. HTTP, files, Telegram = `async/await`.
- Tool pattern. Core tools inherit `Tool`; Telegram tools inherit `TelegramTool`. Implement `async run(arguments: dict)`.
- Thread-safe persistence. JSON writes: temp-file replace + `RLock()`.
- Prompts are markdown. No long prompt text in Python.
- Type hints required on public API.
- `old/` is reference-only. Copy/move out, but never modify or delete inside it.
- `data/` is read-only. No writes without explicit user confirmation.
- Run diagnostics after changes. Run `pytest` or file-level checks on changed files.
- Language: Ukrainian for chat, English for rules/docs.
