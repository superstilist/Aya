use std::fs;
use std::path::Path as StdPath;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use axum::extract::{Path, Query, Request, State};
use axum::http::StatusCode;
use axum::middleware::{self, Next};
use axum::response::sse::{KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::Json;
use axum::Router;
use serde::Deserialize;
use serde_json::{json, Value};
use subtle::ConstantTimeEq;
use tower::Layer;
use tower_http::services::{ServeDir, ServeFile};

use crate::error::HarnessError;
use crate::executor::{executor_prompt_for, ExecutionConfig};
use crate::git::{GitEngine, GitOp, GitOutcome, GitPolicy};
use crate::orchestrator::Phase;
use crate::permission::{BreakMode, Decision, DecisionRequest, Scope};
use crate::storage::{Event, Run};
use crate::tools::ToolPolicy;
use crate::AppState;

pub fn router(state: Arc<AppState>) -> Router {
    let protected = Router::new()
        .route("/v1/harness/runs", post(create_run).get(list_runs))
        .route("/v1/harness/runs/{run_id}", get(get_run).delete(delete_run))
        .route("/v1/harness/runs/{run_id}/events", get(list_events))
        .route("/v1/harness/runs/{run_id}/start", post(start_run))
        .route("/v1/harness/runs/{run_id}/cancel", post(cancel_run))
        .route(
            "/v1/harness/runs/{run_id}/messages",
            get(list_messages).post(send_message),
        )
        .route("/v1/harness/runs/{run_id}/tool_calls", get(list_tool_calls))
        .route("/v1/harness/runs/{run_id}/usage", get(list_usage))
        .route(
            "/v1/harness/runs/{run_id}/checkpoints",
            get(list_checkpoints),
        )
        .route("/v1/harness/runs/{run_id}/agents", get(list_agents))
        .route("/v1/harness/runs/{run_id}/agents/{agent_id}", get(get_agent))
        .route("/v1/harness/runs/{run_id}/plans", get(list_plans))
        .route("/v1/harness/runs/{run_id}/plan", get(get_plan))
        .route("/v1/harness/runs/{run_id}/tasks", get(list_tasks))
        .route("/v1/harness/runs/{run_id}/blackboard", get(list_blackboard))
        .route("/v1/harness/runs/{run_id}/conflicts", get(list_conflicts))
        .route("/v1/harness/runs/{run_id}/audit", get(list_audit))
        .route("/v1/harness/runs/{run_id}/critic", get(list_critic))
        .route(
            "/v1/harness/runs/{run_id}/agent_messages",
            get(list_agent_messages),
        )
        .route(
            "/v1/harness/runs/{run_id}/orchestration",
            get(get_orchestration),
        )
        .route("/v1/harness/runs/{run_id}/locks", get(list_locks))
        .route("/v1/harness/runs/{run_id}/worktrees", get(list_worktrees))
        .route(
            "/v1/harness/runs/{run_id}/permissions",
            get(list_permissions),
        )
        .route("/v1/harness/runs/{run_id}/decision", post(decide_permission))
        .route("/v1/harness/runs/{run_id}/break", post(break_run))
        .route("/v1/harness/permissions", get(list_all_permissions))
        .route("/v1/harness/grants", get(list_grants))
        .route("/v1/harness/grants/{grant_id}", delete(revoke_grant))
        .route("/v1/harness/models", get(list_models))
        .route("/v1/harness/tools", get(list_tools))
        .route("/v1/harness/skills", get(list_skills))
        .route("/v1/harness/mcp", get(list_mcp))
        .route("/v1/harness/files", get(list_files))
        .route("/v1/harness/tree", get(list_tree))
        .route("/v1/harness/file", get(read_file_endpoint))
        .route("/v1/harness/terminal/exec", post(terminal_exec))
        .route("/v1/harness/repo", get(repo_status))
        .route("/v1/harness/git/status", get(git_status))
        .route("/v1/harness/git/diff", get(git_diff))
        .route("/v1/harness/git/log", get(git_log))
        .route("/v1/harness/git/branch", get(git_branch))
        .route("/v1/harness/git/accept", post(git_accept))
        .route("/v1/harness/git/reject", post(git_reject));

    // Stage 8: the web UI mini-API mirrors the same handlers under `/api`.
    let protected = protected.merge(web_router()).route_layer(middleware::from_fn_with_state(
        state.clone(),
        auth,
    ));

    let app = Router::new()
        .route("/health", get(health))
        .route("/v1/harness/health", get(health))
        .merge(protected)
        .with_state(state.clone());

    attach_static(app, &state.config.web_dir)
}

/// Mini-API consumed by `harness/web` (React). Same handlers as `/v1/harness`,
/// so behaviour cannot drift between Telegram/API and the UI.
fn web_router() -> Router<Arc<AppState>> {
    Router::new()
        .route("/api/runs", post(create_run).get(list_runs))
        .route("/api/runs/{run_id}", get(get_run).delete(delete_run))
        .route("/api/runs/{run_id}/start", post(start_run))
        .route("/api/runs/{run_id}/cancel", post(cancel_run))
        .route("/api/runs/{run_id}/events", get(list_events))
        .route(
            "/api/runs/{run_id}/messages",
            get(list_messages).post(send_message),
        )
        .route("/api/runs/{run_id}/tool_calls", get(list_tool_calls))
        .route("/api/runs/{run_id}/usage", get(list_usage))
        .route("/api/runs/{run_id}/plan", get(get_plan))
        .route("/api/runs/{run_id}/tasks", get(list_tasks))
        .route("/api/runs/{run_id}/agents", get(list_agents))
        .route("/api/runs/{run_id}/blackboard", get(list_blackboard))
        .route("/api/runs/{run_id}/conflicts", get(list_conflicts))
        .route("/api/runs/{run_id}/audit", get(list_audit))
        .route("/api/runs/{run_id}/critic", get(list_critic))
        .route("/api/runs/{run_id}/agent_messages", get(list_agent_messages))
        .route("/api/runs/{run_id}/orchestration", get(get_orchestration))
        .route("/api/runs/{run_id}/locks", get(list_locks))
        .route("/api/runs/{run_id}/worktrees", get(list_worktrees))
        .route(
            "/api/runs/{run_id}/permissions",
            get(list_permissions),
        )
        .route("/api/runs/{run_id}/decision", post(decide_permission))
        .route("/api/runs/{run_id}/break", post(break_run))
        .route("/api/permissions", get(list_all_permissions))
        .route("/api/grants", get(list_grants))
        .route("/api/grants/{grant_id}", delete(revoke_grant))
        .route("/api/models", get(list_models))
        .route("/api/tools", get(list_tools))
        .route("/api/skills", get(list_skills))
        .route("/api/mcp", get(list_mcp))
        .route("/api/files", get(list_files))
        .route("/api/tree", get(list_tree))
        .route("/api/file", get(read_file_endpoint))
        .route("/api/terminal/exec", post(terminal_exec))
        .route("/api/repo", get(repo_status))
        .route("/api/git/status", get(git_status))
        .route("/api/git/diff", get(git_diff))
        .route("/api/git/log", get(git_log))
        .route("/api/git/branch", get(git_branch))
        .route("/api/git/accept", post(git_accept))
        .route("/api/git/reject", post(git_reject))
        .route("/api/events", get(stream_events))
}

fn attach_static(app: Router, web_dir: &StdPath) -> Router {
    let index = web_dir.join("index.html");
    if !index.exists() {
        tracing::warn!(
            "web UI not found at {}; serving API only",
            web_dir.display()
        );
        return app;
    }
    tracing::info!("serving web UI from {}", web_dir.display());
    let serve_dir = ServeDir::new(web_dir).fallback(ServeFile::new(index));
    // Unknown `/api/*` (and `/v1/*`) paths must 404 as JSON instead of quietly
    // returning the SPA index.
    let spa_only = middleware::from_fn(move |request: Request, next: Next| async move {
        let path = request.uri().path().to_string();
        if path.starts_with("/api/") || path.starts_with("/v1/") {
            return (
                StatusCode::NOT_FOUND,
                Json(json!({"error": "not found"})),
            )
                .into_response();
        }
        next.run(request).await
    })
    .layer(serve_dir);
    app.fallback_service(spa_only)
}

#[derive(Debug, Deserialize)]
struct EventsQuery {
    #[serde(default)]
    run_id: Option<String>,
    #[serde(default)]
    after: Option<i64>,
}

/// Server-Sent Events stream of run events. The harness writes to SQLite from
/// many places; instead of touching every call site, the stream tails the
/// `events` table (500 ms) and sends rows with `id > after`. Clients fall back
/// to polling when the connection drops.
async fn stream_events(
    State(state): State<Arc<AppState>>,
    Query(query): Query<EventsQuery>,
) -> Response {
    let Some(run_id) = query.run_id.filter(|value| !value.is_empty()) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "run_id query parameter is required"})),
        )
            .into_response();
    };
    let after = query.after.unwrap_or(0).max(0);
    let stream = async_stream::stream! {
        let mut after = after;
        let mut interval = tokio::time::interval(Duration::from_millis(500));
        loop {
            interval.tick().await;
            match state.storage.list_events_after(&run_id, after) {
                Ok(events) => {
                    for event in events {
                        after = event.id;
                        let data = serde_json::to_string(&event).unwrap_or_default();
                        yield Ok(axum::response::sse::Event::default().data(data));
                    }
                }
                Err(error) => {
                    yield Err(axum::Error::new(error));
                    break;
                }
            }
        }
    };
    Sse::new(stream).keep_alive(
        KeepAlive::new()
            .interval(Duration::from_secs(15))
            .text("keepalive"),
    )
    .into_response()
}

async fn auth(
    State(state): State<Arc<AppState>>,
    request: Request,
    next: Next,
) -> Result<Response, HarnessError> {
    if state.config.token.is_empty() {
        return Ok(next.run(request).await);
    }
    let provided = request
        .headers()
        .get("authorization")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .unwrap_or("");
    let expected = state.config.token.as_bytes();
    let matches: bool = expected.ct_eq(provided.as_bytes()).into();
    if matches {
        Ok(next.run(request).await)
    } else {
        Err(HarnessError::Unauthorized("invalid harness token".into()))
    }
}

async fn health(State(state): State<Arc<AppState>>) -> Json<Value> {
    let storage = if state.storage.list_runs(1).is_ok() {
        "ok"
    } else {
        "error"
    };
    Json(json!({
        "status": "ok",
        "version": env!("CARGO_PKG_VERSION"),
        "storage": storage,
        "auth": if state.config.token.is_empty() { "disabled" } else { "enabled" },
        "executor_ready": state.executor_ready(),
        "repo": repo_value(&state.config.repo_dir),
        "skills": state.skills.list().len(),
        "plugins": state.skills.plugins().len(),
        "mcp_tools": state.mcp.tools().len(),
    }))
}

async fn repo_status(State(state): State<Arc<AppState>>) -> Json<Value> {
    Json(repo_value(&state.config.repo_dir))
}

fn repo_value(repo_dir: &std::path::Path) -> Value {
    let exists = repo_dir.exists();
    let writable = fs::metadata(repo_dir)
        .map(|metadata| !metadata.permissions().readonly())
        .unwrap_or(false);
    json!({
        "path": repo_dir.display().to_string(),
        "exists": exists,
        "writable": writable,
    })
}

async fn list_models(State(state): State<Arc<AppState>>) -> Json<Value> {
    let remote = match state.router.models().await {
        Ok(models) => json!({"ok": true, "models": models}),
        Err(error) => json!({"ok": false, "error": error}),
    };
    Json(json!({
        "roles": state.config.models,
        "router": remote,
    }))
}

async fn list_tools(State(state): State<Arc<AppState>>) -> Json<Value> {
    Json(state.registry.schemas())
}

async fn list_skills(State(state): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({
        "skills": state.skills.list(),
        "plugins": state.skills.plugins(),
        "roots": state.skills.roots(),
    }))
}

async fn list_mcp(State(state): State<Arc<AppState>>) -> Json<Value> {
    Json(state.mcp.status())
}

#[derive(Debug, Deserialize)]
struct FilesQuery {
    #[serde(default)]
    q: Option<String>,
    #[serde(default)]
    limit: Option<usize>,
}

async fn list_files(
    State(state): State<Arc<AppState>>,
    Query(query): Query<FilesQuery>,
) -> Json<Value> {
    let repo_dir = state.config.repo_dir.clone();
    let needle = query.q.unwrap_or_default();
    let limit = query.limit.unwrap_or(60).clamp(1, 200);
    let files = tokio::task::spawn_blocking(move || {
        crate::tools::fs::list_repo_files(&repo_dir, &needle, limit)
    })
    .await
    .unwrap_or_default();
    Json(json!({ "files": files }))
}

#[derive(Debug, Deserialize)]
struct TreeQuery {
    #[serde(default)]
    path: Option<String>,
}

async fn list_tree(
    State(state): State<Arc<AppState>>,
    Query(query): Query<TreeQuery>,
) -> Result<Json<Value>, HarnessError> {
    let repo_dir = state.config.repo_dir.clone();
    let rel = query.path;
    let entries = tokio::task::spawn_blocking(move || {
        crate::tools::fs::list_dir_tree(&repo_dir, rel.as_deref())
    })
    .await
    .map_err(|e| HarnessError::Internal(format!("tree task failed: {e}")))?
    .map_err(HarnessError::BadRequest)?;
    Ok(Json(json!({ "entries": entries })))
}

#[derive(Debug, Deserialize)]
struct FileReadQuery {
    path: String,
}

async fn read_file_endpoint(
    State(state): State<Arc<AppState>>,
    Query(query): Query<FileReadQuery>,
) -> Result<Json<Value>, HarnessError> {
    let repo_dir = state.config.repo_dir.clone();
    let path = query.path;
    let payload = tokio::task::spawn_blocking(move || {
        crate::tools::fs::read_repo_file(&repo_dir, &path)
    })
    .await
    .map_err(|e| HarnessError::Internal(format!("read file task failed: {e}")))?
    .map_err(HarnessError::BadRequest)?;
    Ok(Json(serde_json::to_value(payload).map_err(|e| HarnessError::Internal(e.to_string()))?))
}

#[derive(Debug, Deserialize)]
struct TerminalExecBody {
    command: String,
    #[serde(default)]
    workdir: Option<String>,
    #[serde(default)]
    target: Option<String>,
    #[serde(default)]
    timeout_s: Option<f64>,
}

/// Integrated workspace terminal: streams real NDJSON stdout/stderr chunks and
/// final exit status from either `/repo` or the isolated sandbox.
async fn terminal_exec(
    State(state): State<Arc<AppState>>,
    Json(body): Json<TerminalExecBody>,
) -> Result<Response, HarnessError> {
    let command_line = body.command.trim().to_string();
    if command_line.is_empty() {
        return Err(HarnessError::BadRequest("command is required".into()));
    }
    if let Some(pattern) = crate::tools::shell::is_catastrophic_command(&command_line) {
        return Err(HarnessError::BadRequest(format!(
            "command refused: matches dangerous system pattern '{pattern}'"
        )));
    }
    let timeout_s = body.timeout_s.unwrap_or(120.0).clamp(1.0, 300.0);
    let target = body
        .target
        .as_deref()
        .unwrap_or("repo")
        .trim()
        .to_ascii_lowercase();

    if target == "sandbox" {
        use crate::tools::{Tool, ToolContext, ToolPolicy};
        let ctx = ToolContext {
            repo_dir: state.config.repo_dir.clone(),
            data_dir: state.config.data_dir.clone(),
            run_id: "terminal".into(),
            policy: ToolPolicy::default(),
            router_url: state.config.router_url.clone(),
            router_api_key: state.config.router_api_key.clone(),
            sandbox_url: state.config.sandbox_url.clone(),
            sandbox_token: state.config.sandbox_token.clone(),
            cancelled: Arc::new(std::sync::atomic::AtomicBool::new(false)),
            output_tx: None,
        };
        let started = std::time::Instant::now();
        let res = crate::tools::sandbox::SandboxTool
            .execute(&ctx, &json!({"action": "exec", "command": command_line, "timeout_s": timeout_s}))
            .await;
        let mut ndjson = String::new();
        if !res.output.is_empty() {
            ndjson.push_str(&json!({"type": "stdout", "data": format!("{}\n", res.output)}).to_string());
            ndjson.push('\n');
        }
        if let Some(err) = &res.error {
            ndjson.push_str(&json!({"type": "stderr", "data": format!("{err}\n")}).to_string());
            ndjson.push('\n');
        }
        ndjson.push_str(
            &json!({
                "type": "exit",
                "code": if res.ok { 0 } else { 1 },
                "duration_ms": started.elapsed().as_millis() as u64,
            })
            .to_string(),
        );
        ndjson.push('\n');
        return Ok((
            StatusCode::OK,
            [("content-type", "application/x-ndjson")],
            ndjson,
        )
            .into_response());
    }

    let cwd = crate::tools::shell::resolve_workdir(&state.config.repo_dir, body.workdir.as_deref())
        .map_err(HarnessError::BadRequest)?;
    let cancelled = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<(String, String)>();
    let started = std::time::Instant::now();

    let handle = tokio::spawn(async move {
        let result = crate::tools::shell::run_streaming_shell(
            &command_line,
            &cwd,
            timeout_s,
            &cancelled,
            Some(&tx),
        )
        .await;
        match result {
            Ok((code, _, _)) => {
                let _ = tx.send((
                    "exit".into(),
                    json!({
                        "type": "exit",
                        "code": code,
                        "duration_ms": started.elapsed().as_millis() as u64,
                    })
                    .to_string(),
                ));
            }
            Err(err) => {
                let _ = tx.send(("stderr".into(), format!("{err}\n")));
                let _ = tx.send((
                    "exit".into(),
                    json!({
                        "type": "exit",
                        "code": -1,
                        "duration_ms": started.elapsed().as_millis() as u64,
                    })
                    .to_string(),
                ));
            }
        }
    });

    let stream = async_stream::stream! {
        while let Some((kind, data)) = rx.recv().await {
            let line = if kind == "exit" {
                format!("{data}\n")
            } else {
                format!("{}\n", json!({"type": kind, "data": data}))
            };
            yield Ok::<_, std::convert::Infallible>(axum::body::Bytes::from(line));
        }
        let _ = handle.await;
    };

    Ok((
        StatusCode::OK,
        [("content-type", "application/x-ndjson")],
        axum::body::Body::from_stream(stream),
    )
        .into_response())
}

#[derive(Debug, Deserialize)]
struct CreateRunRequest {
    task: String,
    #[serde(default)]
    plan: Option<String>,
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    agents: Option<Value>,
    #[serde(default)]
    budgets: Option<Value>,
    #[serde(default)]
    metadata: Option<Value>,
}

async fn create_run(
    State(state): State<Arc<AppState>>,
    Json(request): Json<CreateRunRequest>,
) -> Result<Response, HarnessError> {
    let task = request.task.trim().to_string();
    if task.is_empty() {
        return Err(HarnessError::BadRequest("task is required".into()));
    }
    let mut run = Run::new(task);
    run.plan = request.plan.filter(|value| !value.trim().is_empty());
    run.model = request.model.filter(|value| !value.trim().is_empty());
    if let Some(agents) = request.agents {
        run.agents = agents;
    }
    if let Some(budgets) = request.budgets {
        run.budgets = budgets;
    }
    if let Some(metadata) = request.metadata {
        run.metadata = metadata;
    }
    state.storage.create_run(&run)?;
    Ok((
        StatusCode::CREATED,
        Json(json!({"run_id": run.id, "status": run.status})),
    )
        .into_response())
}

async fn list_runs(State(state): State<Arc<AppState>>) -> Result<Json<Value>, HarnessError> {
    let runs = state.storage.list_runs(100)?;
    Ok(Json(json!({ "runs": runs })))
}

async fn get_run(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Run>, HarnessError> {
    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
    Ok(Json(run))
}

async fn delete_run(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
    if run.status == "running" || run.status == "waiting_permission" {
        return Err(HarnessError::Conflict(format!(
            "run {run_id} is currently {}; stop it before deleting",
            run.status
        )));
    }
    state.storage.delete_run(&run_id)?;
    Ok(Json(json!({"deleted": run_id})))
}

async fn list_events(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Vec<Event>>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(state.storage.list_events(&run_id)?))
}

async fn list_messages(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(
        json!({"messages": state.storage.list_messages(&run_id)?}),
    ))
}

async fn list_tool_calls(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(
        json!({"tool_calls": state.storage.list_tool_calls(&run_id)?}),
    ))
}

async fn list_usage(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"usage": state.storage.list_usage(&run_id)?})))
}

async fn list_checkpoints(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(
        json!({"checkpoints": state.storage.list_checkpoints(&run_id)?}),
    ))
}

// --- stage 5: multi-agent orchestration read model ----------------------

async fn list_agents(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"agents": state.storage.list_agents(&run_id)?})))
}

async fn get_agent(
    State(state): State<Arc<AppState>>,
    Path((run_id, agent_id)): Path<(String, String)>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let agent = state
        .storage
        .get_agent(&agent_id)?
        .filter(|agent| agent.run_id == run_id)
        .ok_or_else(|| HarnessError::NotFound(format!("agent {agent_id} not found")))?;
    Ok(Json(json!({"agent": agent})))
}

async fn list_plans(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"plans": state.storage.list_plans(&run_id)?})))
}

async fn get_plan(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let plan = state.storage.latest_plan(&run_id)?;
    let tasks = match &plan {
        Some(plan) => state
            .storage
            .list_plan_tasks(&run_id)?
            .into_iter()
            .filter(|task| task.plan_id == plan.id)
            .collect(),
        None => Vec::new(),
    };
    Ok(Json(json!({
        "plan": plan,
        "tasks": tasks,
    })))
}

async fn list_tasks(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"tasks": state.storage.list_plan_tasks(&run_id)?})))
}

#[derive(Debug, Deserialize)]
struct BlackboardQuery {
    #[serde(default)]
    kind: Option<String>,
}

async fn list_blackboard(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
    Query(query): Query<BlackboardQuery>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({
        "entries": state.storage.list_blackboard(&run_id, query.kind.as_deref())?,
    })))
}

async fn list_conflicts(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let conflicts = crate::blackboard::Blackboard::new(state.storage.as_ref(), &run_id)
        .detect_conflicts()?;
    Ok(Json(json!({"conflicts": conflicts})))
}

async fn list_audit(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"audit_reports": state.storage.list_audit(&run_id)?})))
}

async fn list_critic(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"critic_reviews": state.storage.list_critic(&run_id)?})))
}

async fn list_agent_messages(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(
        json!({"agent_messages": state.storage.list_agent_messages(&run_id)?}),
    ))
}

async fn get_orchestration(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
    let state_value = run
        .metadata
        .get("orchestration")
        .cloned()
        .unwrap_or(Value::Null);
    let phase = state_value["phase"].as_str().unwrap_or("planning");
    let cycle = state_value["cycle"].as_u64().unwrap_or(0);
    let plan_version = state_value["plan_version"].as_i64().unwrap_or(0);
    let phase_enum = Phase::parse(phase);
    let tasks = match state.storage.latest_plan(&run_id)? {
        Some(_plan) => state.storage.list_plan_tasks(&run_id)?,
        None => Vec::new(),
    };
    Ok(Json(json!({
        "run_id": run_id,
        "status": run.status,
        "phase": phase,
        "phase_known": phase_enum.is_some(),
        "cycle": cycle,
        "plan_version": plan_version,
        "tasks": tasks.iter().map(|task| json!({
            "task_id": task.id,
            "status": task.status,
            "role": task.assigned_role,
            "agent_id": task.agent_id,
        })).collect::<Vec<_>>(),
        "agents": state.storage.list_agents(&run_id)?.len(),
        "events": state.storage.list_events(&run_id)?.len(),
    })))
}

async fn list_locks(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({"locks": state.storage.list_locks(&run_id)?})))
}

async fn list_worktrees(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let worktrees: Vec<Value> = state
        .orchestrator
        .worktrees()
        .list(&run_id)
        .into_iter()
        .map(|worktree| {
            json!({
                "task_id": worktree.task_id,
                "branch": worktree.branch,
                "path": worktree.path.display().to_string(),
            })
        })
        .collect();
    Ok(Json(json!({"worktrees": worktrees})))
}

// --- stage 6: permission gate -----------------------------------------

async fn list_permissions(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    Ok(Json(json!({
        "permissions": state.storage.list_permissions(&run_id)?,
    })))
}

#[derive(Debug, Deserialize)]
struct PermissionQuery {
    #[serde(default)]
    status: Option<String>,
}

async fn list_all_permissions(
    State(state): State<Arc<AppState>>,
    Query(query): Query<PermissionQuery>,
) -> Result<Json<Value>, HarnessError> {
    let permissions = match query.status.as_deref() {
        // The web UI's history filter asks for every status with `all`.
        Some(status) if !status.eq_ignore_ascii_case("all") => {
            state.storage.list_permissions_with_status(status)?
        }
        _ => {
            let mut all = Vec::new();
            for run in state.storage.list_runs(200)? {
                all.extend(state.storage.list_permissions(&run.id)?);
            }
            all
        }
    };
    Ok(Json(json!({"permissions": permissions})))
}

#[derive(Debug, Deserialize)]
struct DecisionBody {
    permission_id: String,
    decision: String,
    #[serde(default)]
    scope: Option<String>,
}

async fn decide_permission(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
    Json(request): Json<DecisionBody>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let decision = Decision::parse(&request.decision).ok_or_else(|| {
        HarnessError::BadRequest(format!(
            "unknown decision '{}' (expected allow|deny|break)",
            request.decision
        ))
    })?;
    let scope = request
        .scope
        .as_deref()
        .and_then(Scope::parse)
        .unwrap_or(Scope::Once);
    let existing = state
        .storage
        .get_permission(&request.permission_id)?
        .ok_or_else(|| {
            HarnessError::NotFound(format!(
                "permission {} not found",
                request.permission_id
            ))
        })?;
    if existing.run_id != run_id {
        return Err(HarnessError::NotFound(format!(
            "permission {} does not belong to run {run_id}",
            request.permission_id
        )));
    }
    let record = state
        .permission
        .decide(&request.permission_id, DecisionRequest { decision, scope })?
        .ok_or_else(|| {
            HarnessError::NotFound(format!(
                "permission {} not found",
                request.permission_id
            ))
        })?;
    Ok(Json(json!({"permission": record})))
}

#[derive(Debug, Deserialize)]
struct BreakBody {
    #[serde(default)]
    mode: Option<String>,
}

async fn break_run(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
    Json(request): Json<BreakBody>,
) -> Result<Json<Value>, HarnessError> {
    require_run(&state, &run_id)?;
    let mode = request
        .mode
        .as_deref()
        .and_then(BreakMode::parse)
        .unwrap_or(BreakMode::Instant);
    match mode {
        BreakMode::Instant => {
            // Close any permission the run is waiting on, then cancel it.
            for permission in state.storage.list_permissions(&run_id)? {
                if permission.status == "pending" {
                    let _ = state.permission.decide(
                        &permission.id,
                        DecisionRequest {
                            decision: Decision::Break,
                            scope: Scope::Once,
                        },
                    );
                }
            }
            if let Some(flag) = state.cancellations.lock().unwrap().get(&run_id).cloned() {
                flag.store(true, Ordering::Relaxed);
            }
        }
        BreakMode::AfterStep => {
            state.permission.set_break(&run_id, BreakMode::AfterStep);
            state.storage.append_event(
                &run_id,
                "run.break",
                &json!({"mode": "after_step"}),
            )?;
        }
    }
    let status = state
        .storage
        .get_run(&run_id)?
        .map(|run| run.status)
        .unwrap_or_default();
    Ok(Json(json!({"run_id": run_id, "status": status, "mode": mode.as_str()})))
}

async fn list_grants(
    State(state): State<Arc<AppState>>,
) -> Result<Json<Value>, HarnessError> {
    Ok(Json(json!({"grants": state.permission.list_grants()?})))
}

async fn revoke_grant(
    State(state): State<Arc<AppState>>,
    Path(grant_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    state.permission.revoke_grant(&grant_id)?;
    Ok(Json(json!({"revoked": grant_id})))
}

#[derive(Debug, Deserialize)]
struct StartRunRequest {
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    max_steps: Option<u32>,
    #[serde(default)]
    timeout_s: Option<u64>,
    #[serde(default)]
    max_tokens: Option<u64>,
    #[serde(default)]
    policy: Option<ToolPolicy>,
    #[serde(default)]
    mode: Option<String>,
    #[serde(default)]
    permission_mode: Option<String>,
}

async fn start_run(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
    Json(request): Json<StartRunRequest>,
) -> Result<Response, HarnessError> {
    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
    if run.status != "created" {
        return Err(HarnessError::BadRequest(format!(
            "run {run_id} cannot be started from status {}",
            run.status
        )));
    }
    state.permission.clear_break(&run_id);
    let cancelled = Arc::new(std::sync::atomic::AtomicBool::new(false));
    state
        .cancellations
        .lock()
        .unwrap()
        .insert(run_id.clone(), cancelled.clone());

    let mode = request
        .mode
        .unwrap_or_else(|| "executor".to_string())
        .to_ascii_lowercase();
    if mode != "executor" && mode != "orchestrator" {
        return Err(HarnessError::BadRequest(format!(
            "unknown start mode '{mode}' (expected executor|orchestrator)"
        )));
    }

    if let Some(perm_mode) = request.permission_mode.as_deref() {
        set_permission_mode(&state, &run, perm_mode)?;
    }

    if mode == "orchestrator" {
        let orchestrator = state.orchestrator.clone();
        let task_state = state.clone();
        let task_run_id = run_id.clone();
        tokio::spawn(async move {
            let result = orchestrator.drive(&task_run_id, cancelled).await;
            if let Err(error) = &result {
                tracing::error!("orchestrated run {} failed: {}", task_run_id, error);
            }
            task_state
                .cancellations
                .lock()
                .unwrap()
                .remove(&task_run_id);
        });
        return Ok((
            StatusCode::ACCEPTED,
            Json(json!({"run_id": run_id, "status": "running", "mode": "orchestrator"})),
        )
            .into_response());
    }

    let policy = request
        .policy
        .unwrap_or_else(|| policy_from_metadata(&run.metadata));

    let config = ExecutionConfig {
        model: request
            .model
            .filter(|value| !value.trim().is_empty())
            .or_else(|| run.model.clone().filter(|value| !value.trim().is_empty()))
            .unwrap_or_else(|| state.config.models.code.clone()),
        max_steps: request.max_steps.unwrap_or(state.config.max_steps),
        timeout_s: request
            .timeout_s
            .unwrap_or(state.config.executor_timeout_s)
            .max(1),
        max_tokens: request.max_tokens,
        repo_dir: state.config.repo_dir.clone(),
        router_url: state.config.router_url.clone(),
        router_api_key: state.config.router_api_key.clone(),
        sandbox_url: state.config.sandbox_url.clone(),
        sandbox_token: state.config.sandbox_token.clone(),
        policy,
        fallback_model: Some(state.config.models.fallback.clone()),
        extra_prompt: state.config.skills_prompt.clone(),
    };

    spawn_executor(state, run_id.clone(), config, cancelled);

    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"run_id": run_id, "status": "running"})),
    )
        .into_response())
}

fn default_true() -> bool {
    true
}

fn policy_from_metadata(metadata: &Value) -> ToolPolicy {
    metadata
        .get("policy")
        .cloned()
        .and_then(|value| serde_json::from_value::<ToolPolicy>(value).ok())
        .unwrap_or_default()
}

fn set_permission_mode(state: &AppState, run: &Run, mode: &str) -> Result<(), HarnessError> {
    let trimmed = mode.trim().to_ascii_lowercase();
    if trimmed != "user" && trimmed != "aya" {
        return Err(HarnessError::BadRequest(format!(
            "unknown permission_mode '{mode}' (expected user|aya)"
        )));
    }
    let mut metadata = run.metadata.as_object().cloned().unwrap_or_default();
    metadata.insert("permission_mode".into(), json!(trimmed));
    state
        .storage
        .set_run_metadata(&run.id, &Value::Object(metadata))
}

fn spawn_executor(
    state: Arc<AppState>,
    run_id: String,
    config: ExecutionConfig,
    cancelled: Arc<std::sync::atomic::AtomicBool>,
) {
    let executor = state.executor.clone();
    let task_state = state.clone();
    tokio::spawn(async move {
        let result = executor.execute(&run_id, config, cancelled).await;
        if let Err(error) = &result {
            tracing::error!("harness run {} failed: {}", run_id, error);
        }
        task_state.cancellations.lock().unwrap().remove(&run_id);
    });
}

#[derive(Debug, Deserialize)]
struct SendMessageRequest {
    content: String,
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    max_steps: Option<u32>,
    #[serde(default)]
    timeout_s: Option<u64>,
    #[serde(default)]
    max_tokens: Option<u64>,
    #[serde(default)]
    policy: Option<ToolPolicy>,
    #[serde(default)]
    sender: Option<String>,
    #[serde(default = "default_true")]
    trigger_agent: bool,
    #[serde(default)]
    permission_mode: Option<String>,
}

/// Append a message to an existing run/chat session (from the Web UI user or
/// from Aya). When `trigger_agent` is true (default), runs the coding agent
/// for the next turn with full conversation history; when false, posts a
/// note/comment into the chat without starting a turn.
async fn send_message(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
    Json(request): Json<SendMessageRequest>,
) -> Result<Response, HarnessError> {
    let raw_content = request.content.trim().to_string();
    if raw_content.is_empty() {
        return Err(HarnessError::BadRequest("message content is required".into()));
    }
    let sender = request
        .sender
        .as_deref()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "user".to_string());
    let stored_content = if sender == "aya" && !raw_content.starts_with("[Aya]") {
        format!("[Aya] {raw_content}")
    } else {
        raw_content.clone()
    };

    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;

    if !request.trigger_agent {
        state
            .storage
            .append_agent_turn(&run_id, "", "user", &stored_content)?;
        state.storage.append_event(
            &run_id,
            "chat.message",
            &json!({"role": "user", "sender": sender, "content": stored_content, "trigger_agent": false}),
        )?;
        return Ok((
            StatusCode::OK,
            Json(json!({"run_id": run_id, "status": run.status, "posted": true})),
        )
            .into_response());
    }

    if run.status == "running" || run.status == "waiting_permission" {
        return Err(HarnessError::Conflict(format!(
            "run {run_id} is currently {}; wait for it to finish or break it first",
            run.status
        )));
    }

    if let Some(mode) = request.permission_mode.as_deref() {
        set_permission_mode(&state, &run, mode)?;
    }

    let existing = state.storage.list_messages(&run_id)?;
    let has_main_turns = existing.iter().any(|message| message.agent_id.is_empty());
    if !has_main_turns {
        let base_prompt = executor_prompt_for(&state.registry);
        let full_prompt = if state.config.skills_prompt.trim().is_empty() {
            base_prompt
        } else {
            format!("{base_prompt}\n\n{}", state.config.skills_prompt)
        };
        state
            .storage
            .append_agent_turn(&run_id, "", "system", &full_prompt)?;
        if run.status != "created" || !run.task.trim().is_empty() {
            state
                .storage
                .append_agent_turn(&run_id, "", "user", &run.task)?;
        }
        if run.status != "created" {
            if let Some(prev) = run
                .result
                .get("text")
                .and_then(|value| value.as_str())
                .filter(|value| !value.trim().is_empty())
            {
                state
                    .storage
                    .append_agent_turn(&run_id, "", "assistant", prev)?;
            }
        }
    }
    state
        .storage
        .append_agent_turn(&run_id, "", "user", &stored_content)?;
    state.storage.append_event(
        &run_id,
        "chat.message",
        &json!({"role": "user", "sender": sender, "content": stored_content, "trigger_agent": true}),
    )?;
    state.storage.set_run_status(&run_id, "running")?;
    state.permission.clear_break(&run_id);

    let cancelled = Arc::new(std::sync::atomic::AtomicBool::new(false));
    state
        .cancellations
        .lock()
        .unwrap()
        .insert(run_id.clone(), cancelled.clone());

    let policy = request
        .policy
        .unwrap_or_else(|| policy_from_metadata(&run.metadata));

    let config = ExecutionConfig {
        model: request
            .model
            .filter(|value| !value.trim().is_empty())
            .or_else(|| run.model.clone().filter(|value| !value.trim().is_empty()))
            .unwrap_or_else(|| state.config.models.code.clone()),
        max_steps: request.max_steps.unwrap_or(state.config.max_steps),
        timeout_s: request
            .timeout_s
            .unwrap_or(state.config.executor_timeout_s)
            .max(1),
        max_tokens: request.max_tokens,
        repo_dir: state.config.repo_dir.clone(),
        router_url: state.config.router_url.clone(),
        router_api_key: state.config.router_api_key.clone(),
        sandbox_url: state.config.sandbox_url.clone(),
        sandbox_token: state.config.sandbox_token.clone(),
        policy,
        fallback_model: Some(state.config.models.fallback.clone()),
        extra_prompt: state.config.skills_prompt.clone(),
    };

    spawn_executor(state, run_id.clone(), config, cancelled);

    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"run_id": run_id, "status": "running"})),
    )
        .into_response())
}

async fn cancel_run(
    State(state): State<Arc<AppState>>,
    Path(run_id): Path<String>,
) -> Result<Json<Value>, HarnessError> {
    let run = state
        .storage
        .get_run(&run_id)?
        .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
    let active = state.cancellations.lock().unwrap().get(&run_id).cloned();
    if let Some(flag) = active {
        // A live executor observes the flag and records the cancelled result.
        flag.store(true, Ordering::Relaxed);
    } else if run.status == "created" {
        state
            .storage
            .set_run_result(&run_id, &json!({"error": "run cancelled by user"}))?;
        state.storage.set_run_status(&run_id, "cancelled")?;
        state
            .storage
            .append_event(&run_id, "run.cancelled", &json!({}))?;
    }
    let status = state
        .storage
        .get_run(&run_id)?
        .map(|run| run.status)
        .unwrap_or_default();
    Ok(Json(json!({"run_id": run_id, "status": status})))
}

fn require_run(state: &Arc<AppState>, run_id: &str) -> Result<(), HarnessError> {
    if state.storage.get_run(run_id)?.is_none() {
        return Err(HarnessError::NotFound(format!("run {run_id} not found")));
    }
    Ok(())
}

fn read_git_engine(state: &Arc<AppState>) -> GitEngine {
    GitEngine::new(
        state.config.repo_dir.clone(),
        state.config.data_dir.join("checkpoints").join("git-read"),
        GitPolicy {
            allow_write: false,
            allow_destructive: false,
        },
    )
}

async fn git_status(State(state): State<Arc<AppState>>) -> Result<Json<Value>, HarnessError> {
    Ok(Json(git_json(
        &read_git_engine(&state).execute(GitOp::Status)?,
    )))
}

#[derive(Debug, Deserialize)]
struct GitDiffQuery {
    #[serde(default)]
    staged: bool,
    #[serde(default)]
    path: Option<String>,
}

async fn git_diff(
    State(state): State<Arc<AppState>>,
    Query(query): Query<GitDiffQuery>,
) -> Result<Json<Value>, HarnessError> {
    let outcome = read_git_engine(&state).execute(GitOp::Diff {
        staged: query.staged,
        path: query.path,
    })?;
    Ok(Json(git_json(&outcome)))
}

#[derive(Debug, Deserialize)]
struct GitLogQuery {
    #[serde(default)]
    limit: Option<u32>,
    #[serde(default)]
    path: Option<String>,
}

async fn git_log(
    State(state): State<Arc<AppState>>,
    Query(query): Query<GitLogQuery>,
) -> Result<Json<Value>, HarnessError> {
    let outcome = read_git_engine(&state).execute(GitOp::Log {
        limit: query.limit.unwrap_or(20),
        path: query.path,
    })?;
    Ok(Json(git_json(&outcome)))
}

async fn git_branch(State(state): State<Arc<AppState>>) -> Result<Json<Value>, HarnessError> {
    Ok(Json(git_json(
        &read_git_engine(&state).execute(GitOp::BranchList)?,
    )))
}

fn write_git_engine(state: &Arc<AppState>) -> GitEngine {
    GitEngine::new(
        state.config.repo_dir.clone(),
        state.config.data_dir.join("checkpoints").join("git-ui"),
        GitPolicy {
            allow_write: true,
            allow_destructive: false,
        },
    )
}

#[derive(Debug, Deserialize)]
struct GitAcceptBody {
    #[serde(default)]
    path: Option<String>,
}

async fn git_accept(
    State(state): State<Arc<AppState>>,
    Json(body): Json<GitAcceptBody>,
) -> Result<Json<Value>, HarnessError> {
    let paths = match body.path.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        Some(p) => vec![p.to_string()],
        None => vec!["-A".to_string()],
    };
    let outcome = write_git_engine(&state).execute(GitOp::Add { paths })?;
    Ok(Json(git_json(&outcome)))
}

#[derive(Debug, Deserialize)]
struct GitRejectBody {
    path: String,
}

async fn git_reject(
    State(state): State<Arc<AppState>>,
    Json(body): Json<GitRejectBody>,
) -> Result<Json<Value>, HarnessError> {
    let outcome = write_git_engine(&state).execute(GitOp::Discard { path: body.path })?;
    Ok(Json(git_json(&outcome)))
}

fn git_json(outcome: &GitOutcome) -> Value {
    json!({
        "command": outcome.command,
        "ok": outcome.is_success(),
        "stdout": outcome.stdout,
        "stderr": outcome.stderr,
        "code": outcome.code,
        "checkpoint": outcome.checkpoint,
    })
}
