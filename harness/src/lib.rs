pub mod agent;
pub mod api;
pub mod blackboard;
pub mod config;
pub mod error;
pub mod executor;
pub mod git;
pub mod mcp;
pub mod orchestrator;
pub mod permission;
pub mod provider;
pub mod router_client;
pub mod skills;
pub mod storage;
pub mod tools;
pub mod worktree;

pub use agent::{AgentOutcome, AgentProfile, AgentRole, AgentRuntime};
pub use blackboard::Blackboard;
pub use config::{HarnessConfig, ModelRoles};
pub use error::HarnessError;
pub use executor::{ExecutionConfig, Executor};
pub use git::{GitEngine, GitOp, GitOutcome, GitPolicy};
pub use orchestrator::{
    extract_json, AuditPayload, CriticPayload, Isolation, OrchestrationState, Orchestrator,
    Phase, PlanSpec, RiskLevel,
};
pub use permission::{
    Authorization, BreakMode, Capability, Decision, PermissionGate, PermissionGateConfig,
    PermissionRequest, Scope, capability_for, redact,
};
pub use provider::{
    ChatRequest, ChatResponse, MockProvider, ModelToolCall, Provider, RouterProvider, Usage,
};
pub use router_client::RouterClient;
pub use skills::{PluginInfo, SkillInfo, SkillRegistry, SkillTool};
pub use mcp::McpHub;
pub use storage::{
    AgentMessage, AgentRecord, AuditReport, BlackboardEntry, Checkpoint, CriticReview, Event,
    Message, PlanRecord, PlanTask, ResourceLock, Run, SqliteStorage, Storage, ToolCallRecord,
    UsageRecord,
};
pub use tools::{default_registry, Registry, ToolPolicy, ToolResult};
pub use worktree::{IntegrationOutcome, Worktree, WorktreeManager};

use std::collections::HashMap;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex};

use serde_json::json;
use tokio::net::TcpListener;
use tracing::info;

pub struct AppState {
    pub config: HarnessConfig,
    pub storage: Arc<dyn Storage>,
    pub router: RouterClient,
    pub registry: Arc<Registry>,
    pub executor: Executor,
    pub orchestrator: Arc<Orchestrator>,
    pub permission: Arc<PermissionGate>,
    pub skills: Arc<SkillRegistry>,
    pub mcp: Arc<McpHub>,
    pub cancellations: Arc<Mutex<HashMap<String, Arc<AtomicBool>>>>,
}

impl AppState {
    pub fn executor_ready(&self) -> bool {
        self.storage.list_runs(1).is_ok()
            && !self.config.router_url.trim().is_empty()
            && !self.config.models.code.trim().is_empty()
    }
}

pub fn router(state: Arc<AppState>) -> axum::Router {
    api::router(state)
}
pub async fn run(config: HarnessConfig) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    if config.token.is_empty() {
        tracing::warn!("AYA_HARNESS_TOKEN is empty; /v1/harness/* is unauthenticated");
    }
    tokio::fs::create_dir_all(&config.data_dir).await?;
    let storage = Arc::new(SqliteStorage::open(&config.data_file())?);
    let router = RouterClient::new(
        &config.router_url,
        &config.router_api_key,
        config.request_timeout_secs,
    );
    recover_interrupted_runs(storage.as_ref())?;

    // Stage 7: skills/plugins + MCP. Loaded before the registry is frozen so
    // the model sees `skill` and every `mcp__<server>__<tool>` immediately.
    let skills = Arc::new(SkillRegistry::discover_default(
        &config.repo_dir,
        &config.data_dir,
    ));
    let mcp = Arc::new(McpHub::connect_default(&config).await);
    let mut registry = default_registry();
    registry.register(Arc::new(SkillTool::new(skills.clone())));
    for tool in mcp.build_tools() {
        registry.register(tool);
    }
    let registry = Arc::new(registry);
    let mut config = config;
    config.skills_prompt = skills.prompt_index();
    tracing::info!(
        "stage 7: {} skills, {} plugins, {} MCP tools ({} servers)",
        skills.list().len(),
        skills.plugins().len(),
        mcp.tools().len(),
        mcp.status()["servers"].as_array().map(Vec::len).unwrap_or(0)
    );

    let provider: Arc<dyn Provider> = Arc::new(RouterProvider::new(router.clone()));
    let permission = Arc::new(PermissionGate::new(
        storage.clone(),
        PermissionGateConfig {
            enabled: config.permissions_enabled,
            aya_url: config.aya_url.clone(),
            callback_secret: config.callback_secret.clone(),
            callback_secret_previous: config.callback_secret_previous.clone(),
            callback_timeout_s: config.callback_timeout_s,
            callback_max_attempts: config.callback_max_attempts,
            callback_rate_per_minute: config.callback_rate_per_minute,
        },
    ));
    let mut executor = Executor::new(
        storage.clone(),
        provider.clone(),
        registry.clone(),
        config.data_dir.clone(),
    );
    executor.set_permission_gate(permission.clone());
    let mut orchestrator = Orchestrator::new(
        storage.clone(),
        AgentRuntime::new(
            storage.clone(),
            provider,
            registry.clone(),
            config.data_dir.clone(),
        ),
        registry.clone(),
        Arc::new(config.clone()),
    );
    orchestrator.set_permission_gate(permission.clone());
    let orchestrator = Arc::new(orchestrator);
    let state = Arc::new(AppState {
        config: config.clone(),
        storage,
        router,
        registry,
        executor,
        orchestrator,
        permission,
        skills,
        mcp,
        cancellations: Arc::new(Mutex::new(HashMap::new())),
    });
    let app = api::router(state);
    let listener = TcpListener::bind((config.host.as_str(), config.port)).await?;
    info!(
        "aya-harness listening on {}:{} executor_ready={}",
        config.host, config.port, config.models.code
    );
    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;
    info!("aya-harness shutdown complete");
    Ok(())
}

/// A run left `running` by a crash/restart is moved back to `created` so the
/// executor can resume it from its persisted messages and checkpoints.
pub fn recover_interrupted_runs(
    storage: &dyn Storage,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    for run in storage.list_runs(1000)? {
        if run.status == "running" || run.status == "waiting_permission" {
            // Orchestration state lives in the run metadata, so a restarted
            // harness can resume from the persisted phase without repeating
            // completed agents or tasks.
            let phase = run
                .metadata
                .get("orchestration")
                .and_then(|state| state.get("phase"))
                .and_then(|phase| phase.as_str())
                .unwrap_or("");
            let reason = if run.status == "waiting_permission" {
                "harness restart while waiting for permission"
            } else {
                "harness restart"
            };
            // A pending permission cannot be answered after a restart; it is
            // closed as denied so the resumed run never repeats the action.
            for permission in storage.list_permissions_with_status("pending")? {
                if permission.run_id == run.id {
                    storage.decide_permission(
                        &permission.id,
                        "denied",
                        Some("deny"),
                        Some("harness restart"),
                        permission.attempts,
                    )?;
                }
            }
            storage.set_run_status(&run.id, "created")?;
            storage.append_event(
                &run.id,
                "run.recovered",
                &json!({"reason": reason, "phase": phase}),
            )?;
            tracing::info!("recovered interrupted run {} (phase {phase})", run.id);
        }
    }
    Ok(())
}

async fn shutdown_signal() {
    #[cfg(unix)]
    {
        let mut terminate =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                .expect("install SIGTERM handler");
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {},
            _ = terminate.recv() => {},
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}
