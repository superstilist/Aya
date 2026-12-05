---
name: aya-harness
description: Navigate and change the Aya repository safely — Python orchestrator, Rust harness, web UI, tests and Docker.
allowed-tools: Read, Edit, Write, Glob, Grep, Bash
---

# Aya repository map

Aya has two cooperating processes. Keep the boundary intact.

## Layout

- `aya/` — Python mother process: Telegram bot, memory, media, Qdrant,
  dashboard, owner credentials, permission dialogue. It must not implement
  coding-agent execution.
- `harness/` — independent Rust coding-agent service. HTTP only, repo `rw`,
  never holds raw credentials. `src/api.rs` routes, `src/agent.rs` model/tool
  loop, `src/executor.rs` chat executor, `src/orchestrator.rs` planning,
  `src/permission.rs` HMAC permission gate, `src/skills.rs` skills,
  `src/mcp.rs` MCP client, `src/tools/` tool implementations.
- `harness/web/` — React/Vite chat UI served by the harness at `/`.
- `aya/api/routes/harness.py` — Aya side of the harness bridge (permission
  callbacks and credential proxying).
- `docs/harness-migration-plan.md` — phases and acceptance gates.

## Rules

- Do not move secrets, PC control or Telegram into the harness.
- Untrusted or scratch commands belong in `sandbox`, not `/repo`.
- Network access is a separate capability; do not silently enable it.
- Legacy OpenCode / `aya/toolpack/` have been retired; all coding-agent work runs natively through `harness/`.

## Checks

```bash
cargo test --manifest-path harness/Cargo.toml
python -m pytest tests -q
cd harness/web && npm run build
docker compose up -d --build aya-harness
curl -fsS http://127.0.0.1:8091/api/health
```
