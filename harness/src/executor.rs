//! Single-agent execution path.
//!
//! `Executor` is a thin compatibility wrapper over the shared
//! [`crate::agent::AgentRuntime`]: the harness has one model/tool loop, and the
//! orchestrator drives the same runtime with different role profiles.

use std::path::PathBuf;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

use serde_json::{json, Map, Value};

use crate::agent::{AgentProfile, AgentRuntime, AgentRole};
use crate::error::HarnessError;
use crate::permission::PermissionGate;
use crate::provider::Provider;
use crate::storage::Storage;
use crate::tools::{Registry, ToolPolicy};

#[derive(Debug, Clone)]
pub struct ExecutionConfig {
    pub model: String,
    pub max_steps: u32,
    pub timeout_s: u64,
    pub max_tokens: Option<u64>,
    pub repo_dir: PathBuf,
    pub router_url: String,
    pub router_api_key: String,
    pub sandbox_url: String,
    pub sandbox_token: String,
    pub policy: ToolPolicy,
    /// Optional model failover if `model` keeps failing.
    pub fallback_model: Option<String>,
    /// Stage 7: extra system-prompt context (skills index).
    pub extra_prompt: String,
}

impl Default for ExecutionConfig {
    fn default() -> Self {
        Self {
            model: "codex".into(),
            max_steps: 0,
            timeout_s: 1800,
            max_tokens: None,
            repo_dir: PathBuf::from("/repo"),
            router_url: String::new(),
            router_api_key: String::new(),
            sandbox_url: String::new(),
            sandbox_token: String::new(),
            policy: ToolPolicy::default(),
            fallback_model: None,
            extra_prompt: String::new(),
        }
    }
}

#[derive(Clone)]
pub struct Executor {
    runtime: AgentRuntime,
    registry: Arc<Registry>,
}

impl Executor {
    pub fn new(
        storage: Arc<dyn Storage>,
        provider: Arc<dyn Provider>,
        registry: Arc<Registry>,
        data_dir: PathBuf,
    ) -> Self {
        Self {
            runtime: AgentRuntime::new(storage, provider, registry.clone(), data_dir),
            registry,
        }
    }

    pub fn runtime(&self) -> &AgentRuntime {
        &self.runtime
    }

    /// Stage 6: attach the dynamic permission gate to the shared runtime.
    pub fn set_permission_gate(&mut self, gate: Arc<PermissionGate>) {
        self.runtime = self.runtime.clone().with_permission_gate(gate);
    }

    pub async fn execute(
        &self,
        run_id: &str,
        config: ExecutionConfig,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Value, HarnessError> {
        let outcome = self.execute_inner(run_id, &config, cancelled).await;
        if let Err(error) = &outcome {
            let status = if matches!(error, HarnessError::Cancelled(_)) {
                "cancelled"
            } else {
                "broken"
            };
            let _ = self
                .storage_result(run_id, &json!({"error": error.to_string()}));
            let _ = self.set_status(run_id, status);
            let _ = self.append_event(
                run_id,
                &format!("run.{status}"),
                &json!({"error": error.to_string()}),
            );
        }
        outcome
    }

    async fn execute_inner(
        &self,
        run_id: &str,
        config: &ExecutionConfig,
        cancelled: Arc<AtomicBool>,
    ) -> Result<Value, HarnessError> {
        let run = self
            .get_run(run_id)?
            .ok_or_else(|| HarnessError::NotFound(format!("run {run_id} not found")))?;
        if run.status == "done" || run.status == "broken" || run.status == "cancelled" {
            return Ok(run.result);
        }

        self.set_status(run_id, "running")?;
        self.append_event(
            run_id,
            "run.started",
            &json!({"model": config.model, "resumed": run.status == "running"}),
        )?;

        let profile = AgentProfile {
            role: AgentRole::Executor,
            model: config.model.clone(),
            temperature: 0.2,
            max_steps: config.max_steps,
            timeout_s: config.timeout_s,
            max_tokens: config.max_tokens,
            policy: config.policy.clone(),
            system_prompt: if config.extra_prompt.trim().is_empty() {
                executor_prompt(&self.registry)
            } else {
                format!("{}\n\n{}", executor_prompt(&self.registry), config.extra_prompt)
            },
            allowed_tools: None,
            repo_dir: config.repo_dir.clone(),
            router_url: config.router_url.clone(),
            router_api_key: config.router_api_key.clone(),
            sandbox_url: config.sandbox_url.clone(),
            sandbox_token: config.sandbox_token.clone(),
            fallback_model: config.fallback_model.clone(),
        };

        let outcome = self
            .runtime
            .run(run_id, "", &profile, &run.task, cancelled)
            .await?;

        let tool_counts: Value = outcome
            .tool_counts
            .as_object()
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .collect::<Map<String, Value>>()
            .into();
        let result = json!({
            "text": outcome.text,
            "steps": outcome.steps,
            "tool_counts": tool_counts,
            "calls": outcome.calls,
            "audit": {
                "tool_counts": outcome.tool_counts,
                "total_calls": outcome.calls.len(),
                "usage_total": outcome.usage_total,
            },
            "error": Value::Null,
        });
        self.storage_result(run_id, &result)?;
        self.set_status(run_id, "done")?;
        self.append_event(
            run_id,
            "run.done",
            &json!({"steps": outcome.steps, "usage_total": outcome.usage_total}),
        )?;
        Ok(result)
    }

    fn storage(&self) -> &Arc<dyn Storage> {
        self.runtime.storage()
    }

    fn get_run(&self, run_id: &str) -> Result<Option<crate::storage::Run>, HarnessError> {
        self.storage().get_run(run_id)
    }

    fn set_status(&self, run_id: &str, status: &str) -> Result<(), HarnessError> {
        self.storage().set_run_status(run_id, status)
    }

    fn storage_result(&self, run_id: &str, result: &Value) -> Result<(), HarnessError> {
        self.storage().set_run_result(run_id, result)
    }

    fn append_event(&self, run_id: &str, kind: &str, payload: &Value) -> Result<i64, HarnessError> {
        self.storage().append_event(run_id, kind, payload)
    }
}

pub fn executor_prompt_for(registry: &Registry) -> String {
    executor_prompt(registry)
}

fn executor_prompt(_registry: &Registry) -> String {
    "You are Aya Harness, an OpenCode-grade autonomous coding and general execution agent.\n\
     Core rules:\n\
     - You HAVE real tools: `glob`, `grep`, `file_read`, `file_write`, `file_edit`, `file_delete`, `shell_exec`, `sandbox`, `git_*`, `web_search` (including `search_type: \"images\"`), and `web_fetch`.\n\
     - NEVER say you cannot browse the web, search images, read files, or run commands. Always invoke the appropriate tool; if a tool requires user permission, the harness pauses automatically and asks the user in chat.\n\
     - When the user asks for images/pictures, call `web_search` with `search_type: \"images\"` and include the returned image(s) in your reply using Markdown `![title](url)` so they render inline in chat.\n\
     - For code work: locate files fast with `glob` and `grep`, read slices with `file_read` (`offset`/`limit`), apply precise edits with `file_edit`, and verify builds/tests with `shell_exec`.\n\
     - Use `sandbox` for untrusted code or temporary scratch files outside `/repo`.\n\
     - Call `skill` to load a local skill from the index when the task matches one; call `mcp__<server>__<tool>` for connected MCP tools.\n\
     - Never ask for passwords or API keys in chat. Use `credentials` to list references or proxy an authenticated request; Aya injects the secret server-side.\n\
     - Never fabricate tool output; report real verified results.\n"
        .to_string()
}
