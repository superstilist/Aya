# Aya Standalone Architecture (Post-Stage 10)

Aya is a two-process, self-contained AI companion and coding-agent system with zero external OpenCode or ToolPack dependencies.

## Services (Docker Compose)

| Service | Container | Port | Responsibility |
|---|---|---|---|
| `aya` | `aya` | `8081` | Python orchestrator: Telegram TDLib user client, diary & vector memory, working memory, media pipeline, 9Router proxy, owner permission judge & Telegram dialog, owner credential vault & HMAC proxy. |
| `harness` | `aya-harness` | `8091` | Independent Rust coding-agent service: executor loop, multi-agent orchestrator, SQLite state/recovery, native repository/git/web/skills/MCP tools, streaming shell & integrated workspace Web UI. |
| `sandbox` | `aya-sandbox` | `8090` (internal) | Isolated container for untrusted scratch execution (`sandbox` tool and terminal `/sandbox` mode) without access to `/repo` rw or owner secrets. |
| `router` | `aya-router` | `20128` (internal) | `9router` OpenAI-compatible model gateway backed by `data/9router/`. |
| `qdrant` | `aya-qdrant` | `6333`, `6334` | Vector store for semantic diary retrieval (`data/qdrant/`). |

## Security & Trust Boundaries

1. **Secrets stay in `aya`**: `aya-harness` never receives raw API keys, `.env` secrets, or Telegram credentials. When a coding task needs an external authenticated API call, the harness `credentials` tool sends an HMAC-SHA256 signed request (`timestamp.nonce.body`, capability `credentials`) to `POST /v1/harness/credentials` on Aya; Aya injects the secret server-side and scrubs it from responses.
2. **Granular capabilities & Permission Gate**:
   - Capabilities: `read`, `write`, `shell`, `sandbox`, `git.write`, `git.destructive`, `network`, `credentials`.
   - Runs in `permission_mode: "user"` pause cleanly in `waiting_permission` and surface interactive `Allow once` / `Allow session` / `Allow always` / `Deny` / `Break` controls directly in chat.
   - Runs in `permission_mode: "aya"` sign an HMAC callback to `POST /v1/harness/callback` where Aya's policy/judge/owner Telegram dialog decides.
3. **Child process scrubbing**: `shell_exec` and `/api/terminal/exec` strip internal auth variables (`AYA_ROUTER_API_KEY`, `AYA_HARNESS_TOKEN`, `AYA_HARNESS_CALLBACK_SECRET`, `AYA_SANDBOX_TOKEN`, `API_KEY`, `NINEROUTER_API_KEY`) and block catastrophic system commands.

## Coding-Agent Runtime (`harness/src/`)

- **Single shared loop (`agent.rs`)**: Both direct chat (`executor.rs`) and multi-agent roles (`orchestrator.rs`: `Planner`, `Brainstormer`, `Researcher`, `Executor`, `Auditor`, `Critic`) run on `AgentRuntime`.
- **Live SSE streaming (`api.rs`, `agent.rs`)**: Emits `run.*`, `step.started`, `model.response`, `tool.started`, `tool.output` (live `stdout`/`stderr` chunks from `shell_exec`), `tool.executed`, `assistant.message`, `permission.*`, and `run.recovered`.
- **Native tools (`tools/`)**:
  - Repository: `file_read` (line slices + binary guard), `file_list`, `file_search`, `glob`, `grep`, `file_write`, `file_edit` (exact + CRLF + trailing-whitespace fallback + diff summary), `file_delete`.
  - Execution: `shell_exec` (streaming `bash`/`pwsh` in `/repo`), `sandbox` (remote HTTP `aya-sandbox` or isolated `data/sandbox`).
  - Git (`git.rs`): `git_status`, `git_diff`, `git_log`, `git_branch`, `git_checkout`, `git_add`, `git_commit`, `git_apply`, `git_stash`, `git_reset`, plus UI `git/accept` and `git/reject` with automatic checkpoint backups.
  - Web: `web_search` (text + image search via DuckDuckGo, Wikipedia, arXiv, Safebooru, nekos.best, Wikimedia) and `web_fetch` over `rustls-tls`.
  - Extensions: `skills.rs` (`SKILL.md`, Claude/ChatGPT plugin manifests), `mcp.rs` (`stdio` & HTTP/SSE JSON-RPC 2.0), `tools/credentials.rs`.
- **Persistence & Recovery (`storage.rs`, `lib.rs`)**: SQLite tables for runs, events, messages, tool calls, usage, checkpoints, permissions, persistent `always` grants, plans, tasks, blackboard entries, audit reports, critic reviews, agent messages, and resource locks. On startup `recover_interrupted_runs` moves interrupted `running`/`waiting_permission` runs back to `created`, closes orphaned pending permissions as `denied`, and records `run.recovered` so sessions can resume from preserved context.

## Workspace IDE Web UI (`harness/web/src/`)

Served by Axum at `http://127.0.0.1:8091/` (with SPA fallback for `/runs/:id`, `/files`, `/permissions`, `/grants`):
- **Sessions & concurrent background runs**: Left collapsible sidebar (`Ctrl+B`), `New session` (`Ctrl+K`), search filter, `Today`/`Yesterday`/`This week`/`Older` grouping, per-session delete, URL persistence.
- **Agent Chat**: Auto-grow composer, `@` repository file autocomplete (`/api/files`), `/` slash commands, inline `EditDiff` & `ToolCard` renderers, live streamed `tool.output`, GFM tables & copyable code blocks, inline `PermissionCard` approval dock, `Resume` recovery banner.
- **File Explorer (`/files`)**: Lazy directory tree (`/api/tree`), file search, line-numbered code viewer (`/api/file`), `@Mention in chat` insertion.
- **Integrated Terminal (`Ctrl+\``)**: Live NDJSON streaming terminal (`/api/terminal/exec`) supporting `/repo` (with relative `cwd`) and `/sandbox`, command history (`↑`/`↓`), and cancel.
- **Diff Viewer with Accept / Reject**: Per-file staging (`POST /api/git/accept`) and checkpoint-backed revert (`POST /api/git/reject`), unstaged & accepted staged diff views, and large-diff line cap.
- **Context, Usage & Multi-Agent Management**: Toggleable token/message/router context drawer and full orchestration view (`phase`, `plan`, `tasks`, `agents`, `blackboard`, `audit`, `critic`, `worktrees`).
