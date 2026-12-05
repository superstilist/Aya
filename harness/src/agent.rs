//! Shared agent runtime and role profiles.
//!
//! Every orchestration role (Planner, Researcher, Executor, Auditor, Critic)
//! runs through the same [`AgentRuntime`] loop; only the [`AgentProfile`]
//! differs. There is exactly one model/tool loop in the harness.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use tokio::sync::Semaphore;
use tokio::time::{sleep, timeout};

use crate::error::HarnessError;
use crate::permission::{capability_for, Authorization, BreakMode, PermissionGate, PermissionRequest};
use crate::provider::{ChatRequest, ChatResponse, ModelToolCall, Provider};
use crate::storage::Storage;
use crate::tools::{
    validate, Registry, ToolContext, ToolPermission, ToolPolicy, ToolResult,
};

/// Per-tool hard timeout. Also bounded by the remaining run/agent deadline.
pub const TOOL_TIMEOUT_S: u64 = 120;
const MAX_RETRY_ATTEMPTS: u32 = 5;
/// How many times an agent may retry a malformed `<tool>` call before the run
/// is allowed to end with the raw reply.
const MAX_PARSE_RETRIES: u32 = 2;
const RETRY_BACKOFF_MS: u64 = 1000;

/// Process-wide default cap on concurrent model calls. Parallel agents still
/// overlap (tools run concurrently), but the router is never hit by an
/// unbounded burst. Configurable per runtime via `AYA_HARNESS_MODEL_CONCURRENCY`.
fn default_model_concurrency() -> usize {
    std::env::var("AYA_HARNESS_MODEL_CONCURRENCY")
        .ok()
        .and_then(|value| value.trim().parse::<usize>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(2)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AgentRole {
    Planner,
    Brainstormer,
    Researcher,
    Executor,
    Auditor,
    Critic,
}

impl AgentRole {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Planner => "planner",
            Self::Brainstormer => "brainstormer",
            Self::Researcher => "researcher",
            Self::Executor => "executor",
            Self::Auditor => "auditor",
            Self::Critic => "critic",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "planner" => Some(Self::Planner),
            "brainstormer" | "brainstorm" => Some(Self::Brainstormer),
            "researcher" | "research" => Some(Self::Researcher),
            "executor" | "execute" => Some(Self::Executor),
            "auditor" | "audit" => Some(Self::Auditor),
            "critic" | "reviewer" => Some(Self::Critic),
            _ => None,
        }
    }

    /// Roles that may modify the working tree.
    pub fn writes_code(self) -> bool {
        matches!(self, Self::Executor)
    }

    /// Sampling temperature per role: creative roles hotter, verification cold.
    pub fn temperature(self) -> f64 {
        match self {
            Self::Planner => 0.3,
            Self::Brainstormer => 0.7,
            Self::Researcher => 0.2,
            Self::Executor => 0.1,
            Self::Auditor => 0.1,
            Self::Critic => 0.3,
        }
    }

    /// Step budget derived from the harness base budget (`0` = unlimited).
    pub fn step_budget(self, base: u32) -> u32 {
        if base == 0 {
            return 0;
        }
        let multiplier = match self {
            Self::Planner => 0.6,
            Self::Brainstormer => 0.8,
            Self::Researcher => 1.0,
            Self::Executor => 2.0,
            Self::Auditor => 1.0,
            Self::Critic => 0.8,
        };
        ((base as f64) * multiplier).ceil().max(2.0) as u32
    }
}

/// A role-specific configuration for one agent invocation.
#[derive(Debug, Clone)]
pub struct AgentProfile {
    pub role: AgentRole,
    pub model: String,
    pub temperature: f64,
    pub max_steps: u32,
    pub timeout_s: u64,
    pub max_tokens: Option<u64>,
    pub policy: ToolPolicy,
    pub system_prompt: String,
    pub allowed_tools: Option<Vec<String>>,
    pub repo_dir: PathBuf,
    pub router_url: String,
    pub router_api_key: String,
    pub sandbox_url: String,
    pub sandbox_token: String,
    /// Model used when the primary model fails after its retries. `None`
    /// disables failover for this profile.
    pub fallback_model: Option<String>,
}

impl AgentProfile {
    /// Restricted tool set for this profile; `None` means the whole registry.
    pub fn tool_names(&self, registry: &Registry) -> Vec<String> {
        match &self.allowed_tools {
            Some(names) => names.clone(),
            None => registry.names(),
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct AgentOutcome {
    pub agent_id: String,
    pub role: String,
    pub text: String,
    pub steps: u32,
    pub tool_counts: Value,
    pub calls: Vec<Value>,
    pub usage_total: u64,
}

impl AgentOutcome {
    pub fn to_result_json(&self) -> Value {
        json!({
            "agent_id": self.agent_id,
            "role": self.role,
            "text": self.text,
            "steps": self.steps,
            "tool_counts": self.tool_counts,
            "calls": self.calls,
            "usage_total": self.usage_total,
        })
    }
}

struct StepCall {
    name: String,
    arguments: Value,
    ok: bool,
    result: String,
    error: Option<String>,
}

#[derive(Clone)]
pub struct AgentRuntime {
    storage: Arc<dyn Storage>,
    provider: Arc<dyn Provider>,
    registry: Arc<Registry>,
    data_dir: PathBuf,
    model_permits: Arc<Semaphore>,
    permission: Option<Arc<PermissionGate>>,
}

impl AgentRuntime {
    pub fn new(
        storage: Arc<dyn Storage>,
        provider: Arc<dyn Provider>,
        registry: Arc<Registry>,
        data_dir: PathBuf,
    ) -> Self {
        Self {
            storage,
            provider,
            registry,
            data_dir,
            model_permits: Arc::new(Semaphore::new(default_model_concurrency())),
            permission: None,
        }
    }

    /// Stage 6: attach the dynamic permission gate. Without it, actions the
    /// static policy does not allow are refused outright.
    pub fn with_permission_gate(mut self, gate: Arc<PermissionGate>) -> Self {
        self.permission = Some(gate);
        self
    }

    pub fn permission(&self) -> Option<&Arc<PermissionGate>> {
        self.permission.as_ref()
    }

    pub fn registry(&self) -> &Arc<Registry> {
        &self.registry
    }

    pub fn storage(&self) -> &Arc<dyn Storage> {
        &self.storage
    }

    /// Run one agent until it stops calling tools, hits a budget, or is cancelled.
    pub async fn run(
        &self,
        run_id: &str,
        agent_id: &str,
        profile: &AgentProfile,
        task: &str,
        cancelled: Arc<AtomicBool>,
    ) -> Result<AgentOutcome, HarnessError> {
        let started = Instant::now();
        let deadline = started + Duration::from_secs(profile.timeout_s.max(1));

        let mut messages = self.load_turns(run_id, agent_id)?;
        if messages.is_empty() {
            let system = self.system_message(profile);
            self.storage
                .append_agent_turn(run_id, agent_id, "system", &system)?;
            self.storage
                .append_agent_turn(run_id, agent_id, "user", task)?;
            messages = self.load_turns(run_id, agent_id)?;
        }

        let mut step_calls: Vec<StepCall> = Vec::new();
        let mut counts: HashMap<String, usize> = HashMap::new();
        let mut usage_total: u64 = 0;
        let mut step_index: u32 = 0;
        let mut parse_retries: u32 = 0;
        let final_text: String;

        loop {
            self.check_cancelled(&cancelled)?;
            // `break after_step` stops the agent at a step boundary instead of
            // killing it mid-tool.
            if let Some(gate) = &self.permission {
                if gate.break_mode(run_id) == Some(BreakMode::AfterStep) {
                    final_text = "[Break requested after step]".to_string();
                    break;
                }
            }
            if Instant::now() >= deadline {
                return Err(HarnessError::Timeout(format!(
                    "agent {} exceeded {}s timeout",
                    profile.role.as_str(),
                    profile.timeout_s
                )));
            }
            // `max_steps == 0` means unlimited steps (stop only when the agent
            // finishes, is cancelled/broken, or hits `timeout_s`).
            if profile.max_steps > 0 && step_index >= profile.max_steps {
                return Err(HarnessError::Execution(format!(
                    "agent {} stopped after {} steps",
                    profile.role.as_str(),
                    profile.max_steps
                )));
            }
            step_index += 1;
            let _ = self.storage.append_event(
                run_id,
                "step.started",
                &json!({"agent_id": agent_id, "step": step_index}),
            );

            let (response, model_used) = self
                .complete_with_retry(profile, &messages, &cancelled)
                .await?;
            usage_total = usage_total
                .saturating_add(response.usage.prompt_tokens + response.usage.completion_tokens);
            self.storage.record_agent_usage(
                run_id,
                agent_id,
                &model_used,
                response.usage.prompt_tokens as i64,
                response.usage.completion_tokens as i64,
            )?;
            if let Some(max_tokens) = profile.max_tokens {
                if usage_total > max_tokens {
                    return Err(HarnessError::Execution(format!(
                        "agent {} token budget exceeded: {usage_total} > {max_tokens}",
                        profile.role.as_str()
                    )));
                }
            }

            let tool_calls = if response.tool_calls.is_empty() {
                parse_xml_tool_calls(&response.content)
            } else {
                response.tool_calls.clone()
            };
            let _ = self.storage.append_event(
                run_id,
                "model.response",
                &json!({
                    "agent_id": agent_id,
                    "model": model_used,
                    "prompt_tokens": response.usage.prompt_tokens,
                    "completion_tokens": response.usage.completion_tokens,
                    "tool_calls": tool_calls.len(),
                }),
            );
            let stored_assistant = if response.content.trim().is_empty() && !tool_calls.is_empty()
            {
                tool_calls
                    .iter()
                    .map(|c| format!("<tool name=\"{}\"><args>{}</args></tool>", c.name, c.arguments))
                    .collect::<Vec<_>>()
                    .join("\n")
            } else {
                response.content.clone()
            };
            self.storage
                .append_agent_turn(run_id, agent_id, "assistant", &stored_assistant)?;
            if !response.content.trim().is_empty() && tool_calls.is_empty() {
                let _ = self.storage.append_event(
                    run_id,
                    "assistant.message",
                    &json!({"agent_id": agent_id, "step": step_index}),
                );
            }

            if tool_calls.is_empty() {
                // The model tried to call a tool but the call was not parseable.
                // Asking it to retry is far better than ending the agent with a
                // malformed tool call as its "result".
                if response.content.contains("<tool") && parse_retries < MAX_PARSE_RETRIES {
                    parse_retries += 1;
                    self.storage.append_agent_turn(
                        run_id,
                        agent_id,
                        "user",
                        "[Tool call format error] The <tool> call could not be parsed. \
                             Reply with exactly one valid call: \
                             <tool name=\"tool_name\"><args>{\"key\":\"value\"}</args></tool>",
                    )?;
                    messages = self.load_turns(run_id, agent_id)?;
                    continue;
                }
                final_text = response.content.trim().to_string();
                break;
            }

            // A model sometimes repeats the same read-only call many times in
            // one message. Execute each distinct read once; writes and shell
            // commands are never deduplicated.
            let mut seen_reads: HashSet<(String, String)> = HashSet::new();
            let mut deduped: Vec<ModelToolCall> = Vec::new();
            for call in tool_calls {
                let read_only = self
                    .registry
                    .get(&call.name)
                    .map(|tool| tool.permission() == ToolPermission::Read)
                    .unwrap_or(false);
                if read_only {
                    let key = (call.name.clone(), call.arguments.to_string());
                    if !seen_reads.insert(key) {
                        continue;
                    }
                }
                deduped.push(call);
            }
            let tool_calls = deduped;
            if tool_calls.is_empty() {
                final_text = response.content.trim().to_string();
                break;
            }

            let mut tool_results_text = String::new();
            for call in &tool_calls {
                self.check_cancelled(&cancelled)?;
                let normalized_args = normalize_tool_args(&call.name, &call.arguments);
                let normalized_call = ModelToolCall {
                    id: call.id.clone(),
                    name: call.name.clone(),
                    arguments: normalized_args,
                };
                let text = self
                    .execute_tool(
                        run_id,
                        agent_id,
                        profile,
                        &cancelled,
                        deadline,
                        &normalized_call,
                        &mut step_calls,
                        &mut counts,
                    )
                    .await?;
                tool_results_text.push_str(&format!("[{}]\n{}\n\n", call.name, text));
            }

            self.storage.append_agent_turn(
                run_id,
                agent_id,
                "user",
                &format!("[Tool results]\n{tool_results_text}"),
            )?;
            messages = self.load_turns(run_id, agent_id)?;
            self.storage.append_checkpoint(
                run_id,
                &json!({
                    "agent_id": agent_id,
                    "role": profile.role.as_str(),
                    "step": step_index,
                    "messages": messages.len(),
                    "tool_calls": step_calls.len(),
                    "usage_total": usage_total,
                }),
            )?;
        }

        let calls: Vec<Value> = step_calls
            .iter()
            .map(|call| {
                json!({
                    "name": call.name,
                    "arguments": call.arguments,
                    "ok": call.ok,
                    "result": call.result,
                    "error": call.error,
                })
            })
            .collect();
        let tool_counts: Value = counts
            .iter()
            .map(|(name, count)| (name.clone(), json!(count)))
            .collect::<Map<String, Value>>()
            .into();

        Ok(AgentOutcome {
            agent_id: agent_id.to_string(),
            role: profile.role.as_str().to_string(),
            text: final_text,
            steps: step_index,
            tool_counts,
            calls,
            usage_total,
        })
    }

    async fn execute_tool(
        &self,
        run_id: &str,
        agent_id: &str,
        profile: &AgentProfile,
        cancelled: &Arc<AtomicBool>,
        deadline: Instant,
        call: &ModelToolCall,
        step_calls: &mut Vec<StepCall>,
        counts: &mut HashMap<String, usize>,
    ) -> Result<String, HarnessError> {
        let tool = match self.registry.get(&call.name) {
            Some(tool) => tool,
            None => {
                let error = format!("unknown tool: {}", call.name);
                self.record_tool(run_id, agent_id, call, false, "", Some(&error), 0)?;
                step_calls.push(StepCall {
                    name: call.name.clone(),
                    arguments: call.arguments.clone(),
                    ok: false,
                    result: String::new(),
                    error: Some(error.clone()),
                });
                *counts.entry(call.name.clone()).or_insert(0) += 1;
                return Ok(format!("[Tool error: {error}]"));
            }
        };
        if let Some(allowed) = &profile.allowed_tools {
            if !allowed.iter().any(|name| name == &call.name) {
                let error = format!("tool not permitted for this role: {}", call.name);
                self.record_tool(run_id, agent_id, call, false, "", Some(&error), 0)?;
                step_calls.push(StepCall {
                    name: call.name.clone(),
                    arguments: call.arguments.clone(),
                    ok: false,
                    result: String::new(),
                    error: Some(error.clone()),
                });
                *counts.entry(call.name.clone()).or_insert(0) += 1;
                return Ok(format!("[Tool error: {error}]"));
            }
        }
        if let Err(error) = validate(&tool.schema(), &call.arguments) {
            self.record_tool(run_id, agent_id, call, false, "", Some(&error), 0)?;
            step_calls.push(StepCall {
                name: call.name.clone(),
                arguments: call.arguments.clone(),
                ok: false,
                result: String::new(),
                error: Some(error.clone()),
            });
            *counts.entry(call.name.clone()).or_insert(0) += 1;
            return Ok(format!("[Tool error: {error}]"));
        }

        // Stage 6: an action the static policy does not cover is paused and
        // authorised by Aya. The harness never approves it locally.
        let mut effective_policy = profile.policy.clone();
        if let Some(gate) = &self.permission {
            let permission = tool.permission();
            if profile.policy.requires_permission(permission) {
                let capability = capability_for(permission);
                let request = PermissionRequest {
                    run_id: run_id.to_string(),
                    agent_id: agent_id.to_string(),
                    task_id: None,
                    tool: call.name.clone(),
                    args: call.arguments.clone(),
                    capability,
                    scope: crate::permission::Scope::Once,
                    reason: format!(
                        "{} needs the '{}' capability, which the policy does not allow",
                        call.name,
                        capability.as_str()
                    ),
                };
                match gate.authorize(request).await? {
                    Authorization::Allow => effective_policy.allow(permission),
                    Authorization::Deny => {
                        let error = "permission denied by Aya".to_string();
                        self.record_tool(run_id, agent_id, call, false, "", Some(&error), 0)?;
                        if !agent_id.is_empty() {
                            self.storage.append_event(
                                run_id,
                                "tool.denied",
                                &json!({"agent_id": agent_id, "tool": call.name}),
                            )?;
                        }
                        step_calls.push(StepCall {
                            name: call.name.clone(),
                            arguments: call.arguments.clone(),
                            ok: false,
                            result: String::new(),
                            error: Some(error.clone()),
                        });
                        *counts.entry(call.name.clone()).or_insert(0) += 1;
                        return Ok(format!("[Tool error: {error}]"));
                    }
                    Authorization::Break => {
                        return Err(HarnessError::Cancelled("run broken by user".into()));
                    }
                }
            }
        }

        let (output_tx, mut output_rx) =
            tokio::sync::mpsc::unbounded_channel::<(String, String)>();
        let ctx = ToolContext {
            repo_dir: profile.repo_dir.clone(),
            data_dir: self.data_dir.clone(),
            run_id: run_id.to_string(),
            policy: effective_policy,
            router_url: profile.router_url.clone(),
            router_api_key: profile.router_api_key.clone(),
            sandbox_url: profile.sandbox_url.clone(),
            sandbox_token: profile.sandbox_token.clone(),
            cancelled: cancelled.clone(),
            output_tx: if call.name == "shell_exec" {
                Some(output_tx)
            } else {
                drop(output_tx);
                None
            },
        };
        let _ = self.storage.append_event(
            run_id,
            "tool.started",
            &json!({
                "agent_id": agent_id,
                "tool": call.name,
                "args": crate::permission::redact(&call.arguments),
            }),
        );
        let stream_storage = self.storage.clone();
        let stream_run = run_id.to_string();
        let stream_agent = agent_id.to_string();
        let stream_tool = call.name.clone();
        let stream_handle = tokio::spawn(async move {
            while let Some((stream, chunk)) = output_rx.recv().await {
                if chunk.is_empty() {
                    continue;
                }
                let snippet: String = chunk.chars().take(4000).collect();
                let _ = stream_storage.append_event(
                    &stream_run,
                    "tool.output",
                    &json!({
                        "agent_id": stream_agent,
                        "tool": stream_tool,
                        "stream": stream,
                        "chunk": snippet,
                    }),
                );
            }
        });
        let started = Instant::now();
        let remaining = deadline.saturating_duration_since(Instant::now());
        let tool_timeout = remaining.min(Duration::from_secs(TOOL_TIMEOUT_S));
        let outcome = tokio::select! {
            result = timeout(tool_timeout, tool.execute(&ctx, &call.arguments)) => {
                match result {
                    Ok(result) => result,
                    Err(_) => ToolResult::fail(format!(
                        "tool timed out after {}s",
                        tool_timeout.as_secs()
                    )),
                }
            }
            _ = watch_cancelled(cancelled) => {
                drop(ctx);
                let _ = stream_handle.await;
                return Err(HarnessError::Cancelled("run cancelled by user".into()));
            }
        };
        drop(ctx);
        let _ = stream_handle.await;
        let duration_ms = started.elapsed().as_millis() as i64;
        self.record_tool(
            run_id,
            agent_id,
            call,
            outcome.ok,
            &outcome.output,
            outcome.error.as_deref(),
            duration_ms,
        )?;
        self.storage.append_event(
            run_id,
            "tool.executed",
            &json!({
                "agent_id": agent_id,
                "tool": call.name,
                "status": if outcome.ok { "ok" } else { "error" },
                "ok": outcome.ok,
                "duration_ms": duration_ms,
            }),
        )?;
        step_calls.push(StepCall {
            name: call.name.clone(),
            arguments: call.arguments.clone(),
            ok: outcome.ok,
            result: outcome.output.clone(),
            error: outcome.error.clone(),
        });
        *counts.entry(call.name.clone()).or_insert(0) += 1;

        if outcome.output.is_empty() {
            Ok(outcome.error.unwrap_or_default())
        } else {
            Ok(outcome.output)
        }
    }

    async fn complete_with_retry(
        &self,
        profile: &AgentProfile,
        messages: &[Value],
        cancelled: &Arc<AtomicBool>,
    ) -> Result<(ChatResponse, String), HarnessError> {
        let mut models: Vec<String> = vec![profile.model.clone()];
        if let Some(fallback) = profile.fallback_model.as_ref() {
            if !fallback.is_empty() && fallback != &profile.model {
                models.push(fallback.clone());
            }
        }
        let mut last_error: Option<HarnessError> = None;
        for model in models {
            match self
                .complete_with_model(&model, profile, messages, cancelled)
                .await
            {
                Ok(response) => return Ok((response, model)),
                Err(error) => {
                    tracing::warn!(
                        "agent {} model {} failed: {}",
                        profile.role.as_str(),
                        model,
                        error
                    );
                    last_error = Some(error);
                }
            }
        }
        Err(last_error.unwrap_or_else(|| {
            HarnessError::Execution(format!(
                "agent {} had no model available",
                profile.role.as_str()
            ))
        }))
    }

    async fn complete_with_model(
        &self,
        model: &str,
        profile: &AgentProfile,
        messages: &[Value],
        cancelled: &Arc<AtomicBool>,
    ) -> Result<ChatResponse, HarnessError> {
        let tools = {
            let defs = self
                .registry
                .openai_tools(profile.allowed_tools.as_deref());
            if defs.is_empty() {
                None
            } else {
                Some(defs)
            }
        };
        let mut request = ChatRequest {
            model: model.to_string(),
            messages: messages.to_vec(),
            temperature: profile.temperature,
            max_tokens: profile.max_tokens.map(|v| v.min(u32::MAX as u64) as u32),
            tools,
        };
        let mut attempt = 0;
        loop {
            self.check_cancelled(cancelled)?;
            let call_request = request.clone();
            // Bound concurrent model calls so a burst of parallel agents cannot
            // exhaust the router's rate limit before the retry backoff kicks in.
            let permit = {
                tokio::select! {
                    permit = self.model_permits.acquire() => {
                        permit.expect("model semaphore is never closed")
                    }
                    _ = watch_cancelled(cancelled) => {
                        return Err(HarnessError::Cancelled("run cancelled by user".into()));
                    }
                }
            };
            tokio::select! {
                response = self.provider.complete(call_request) => {
                    drop(permit);
                    match response {
                        Ok(response) => return Ok(response),
                        // If a router backend rejects `tools` (HTTP 400), retry once
                        // without native tools so XML `<tool>` fallback works cleanly.
                        Err(ref error)
                            if request.tools.is_some()
                                && error.to_string().to_ascii_lowercase().contains("router http 400") =>
                        {
                            tracing::warn!(
                                "model {} rejected native tools payload, falling back to XML prompt tools",
                                model
                            );
                            request.tools = None;
                            continue;
                        }
                        Err(error) if attempt < MAX_RETRY_ATTEMPTS && is_transient(&error) => {
                            attempt += 1;
                            let backoff = retry_delay_ms(&error, attempt);
                            tracing::warn!(
                                "agent {} model attempt {} failed, retrying in {}ms: {}",
                                profile.role.as_str(),
                                attempt,
                                backoff,
                                error
                            );
                            tokio::select! {
                                _ = sleep(Duration::from_millis(backoff)) => {}
                                _ = watch_cancelled(cancelled) => {
                                    return Err(HarnessError::Cancelled(
                                        "run cancelled by user".into(),
                                    ));
                                }
                            }
                        }
                        Err(error) => return Err(error),
                    }
                }
                _ = watch_cancelled(cancelled) => {
                    return Err(HarnessError::Cancelled("run cancelled by user".into()));
                }
            }
        }
    }

    fn check_cancelled(&self, cancelled: &Arc<AtomicBool>) -> Result<(), HarnessError> {
        if cancelled.load(Ordering::Relaxed) {
            return Err(HarnessError::Cancelled("run cancelled by user".into()));
        }
        Ok(())
    }

    fn record_tool(
        &self,
        run_id: &str,
        agent_id: &str,
        call: &ModelToolCall,
        ok: bool,
        result: &str,
        error: Option<&str>,
        duration_ms: i64,
    ) -> Result<(), HarnessError> {
        self.storage.record_agent_tool_call(
            run_id,
            agent_id,
            &call.name,
            &call.arguments,
            if ok { "ok" } else { "error" },
            if result.is_empty() {
                None
            } else {
                Some(result)
            },
            error,
            Some(duration_ms),
        )?;
        Ok(())
    }

    fn load_turns(&self, run_id: &str, agent_id: &str) -> Result<Vec<Value>, HarnessError> {
        let turns = self.storage.list_messages(run_id)?;
        Ok(turns
            .into_iter()
            .filter(|message| message.agent_id == agent_id)
            .map(|message| json!({"role": message.role, "content": message.content}))
            .collect())
    }

    fn system_message(&self, profile: &AgentProfile) -> String {
        let schemas = self
            .registry
            .schemas()
            .as_array()
            .cloned()
            .unwrap_or_default();
        let selected = match &profile.allowed_tools {
            Some(names) => schemas
                .into_iter()
                .filter(|schema| {
                    schema["name"]
                        .as_str()
                        .map(|name| names.iter().any(|allowed| allowed == name))
                        .unwrap_or(false)
                })
                .collect::<Vec<_>>(),
            None => schemas,
        };
        let tools_json = serde_json::to_string(&selected)
            .unwrap_or_else(|_| "[]".to_string());
        format!(
            "{}\n\nTool call format (one or more per message):\n\
             <tool name=\"tool_name\"><args>{{\"key\": \"value\"}}</args></tool>\n\n\
             Available tools:\n{tools_json}\n",
            profile.system_prompt
        )
    }
}

async fn watch_cancelled(cancelled: &Arc<AtomicBool>) {
    loop {
        if cancelled.load(Ordering::Relaxed) {
            return;
        }
        sleep(Duration::from_millis(20)).await;
    }
}

/// Map common OpenAI/Claude model tool parameter aliases onto the harness's
/// canonical schema keys so slight model habits never trigger avoidable errors.
fn normalize_tool_args(tool_name: &str, args: &Value) -> Value {
    let Some(map) = args.as_object() else {
        return args.clone();
    };
    let mut out = map.clone();
    let alias = |out: &mut serde_json::Map<String, Value>, target: &str, alts: &[&str]| {
        if out.contains_key(target) {
            return;
        }
        for alt in alts {
            if let Some(val) = out.remove(*alt) {
                out.insert(target.into(), val);
                return;
            }
        }
    };
    match tool_name {
        "file_read" | "file_write" | "file_delete" | "file_list" | "file_search" => {
            alias(&mut out, "path", &["file_path", "filepath", "file"]);
        }
        "file_edit" => {
            alias(&mut out, "path", &["file_path", "filepath", "file"]);
            alias(&mut out, "old_text", &["old_string", "oldString", "old"]);
            alias(&mut out, "new_text", &["new_string", "newString", "new"]);
            alias(&mut out, "replace_all", &["replaceAll"]);
        }
        "shell_exec" => {
            alias(&mut out, "command", &["cmd"]);
            alias(&mut out, "workdir", &["cwd"]);
            alias(&mut out, "timeout_s", &["timeout"]);
        }
        "sandbox" => {
            alias(&mut out, "command", &["cmd"]);
            alias(&mut out, "path", &["file_path", "filepath"]);
            alias(&mut out, "timeout_s", &["timeout"]);
        }
        "glob" => {
            alias(&mut out, "pattern", &["glob", "query"]);
        }
        "grep" => {
            alias(&mut out, "pattern", &["query", "regex"]);
        }
        "web_search" => {
            alias(&mut out, "query", &["q"]);
        }
        _ => {}
    }
    Value::Object(out)
}

/// Provider/transport failures worth retrying. Router rate limits (HTTP 429/5xx)
/// and connectivity errors are transient; a deterministic task failure (for
/// example "task exploded") must fail fast so failure isolation stays fast.
fn is_transient(error: &HarnessError) -> bool {
    match error {
        HarnessError::Timeout(_) => true,
        HarnessError::Execution(message) => {
            const MARKERS: [&str; 7] = [
                "router http 429",
                "router http 5",
                "rate limit",
                "reset after",
                "temporary router",
                "timed out",
                "connection",
            ];
            let lower = message.to_ascii_lowercase();
            MARKERS.iter().any(|marker| lower.contains(marker))
        }
        _ => false,
    }
}

/// Sleep long enough for the router's reported rate-limit reset when the error
/// carries one (`reset after 8s`); otherwise fall back to exponential backoff.
fn retry_delay_ms(error: &HarnessError, attempt: u32) -> u64 {
    if let Some(reset_secs) = parse_reset_after(&error.to_string()) {
        // One extra second so we do not race the router's reset window.
        return ((reset_secs + 1) * 1000).clamp(1000, 60_000);
    }
    RETRY_BACKOFF_MS.saturating_mul(1u64 << (attempt - 1).min(4))
}

fn parse_reset_after(message: &str) -> Option<u64> {
    const MARKER: &str = "reset after ";
    let index = message.find(MARKER)?;
    let rest = &message[index + MARKER.len()..];
    let digits: String = rest.chars().take_while(|ch| ch.is_ascii_digit()).collect();
    digits.parse().ok()
}

/// Parse the XML tool-call dialect used by models without native tool calling.
///
/// Tolerant of the two shapes real models emit: `<args>{...}</args>` and the
/// common typo `<args {...}</args>` (no `>` after `<args`). A body that is not
/// valid JSON is salvaged by taking its first balanced `{...}` block.
pub fn parse_xml_tool_calls(text: &str) -> Vec<ModelToolCall> {
    let mut calls = Vec::new();
    let mut rest = text;
    while let Some(start) = rest.find("<tool") {
        let after = &rest[start..];
        let Some(gt) = after.find('>') else { break };
        let header = &after[..gt];
        let Some(name_start) = header.find("name=\"") else {
            break;
        };
        let name_rest = &header[name_start + 6..];
        let Some(name_end) = name_rest.find('"') else {
            break;
        };
        let name = name_rest[..name_end].to_string();
        let Some(args_tag) = after.find("<args") else {
            break;
        };
        let args_rest = &after[args_tag..];
        let Some(args_end) = args_rest.find("</args>") else {
            break;
        };
        let segment = &args_rest[..args_end];
        let body = segment.strip_prefix("<args").unwrap_or(segment);
        let body = body.strip_prefix('>').unwrap_or(body).trim();
        let arguments = serde_json::from_str(body)
            .ok()
            .or_else(|| salvage_json_object(body))
            .unwrap_or(Value::Null);
        if !name.is_empty() {
            calls.push(ModelToolCall {
                id: None,
                name,
                arguments,
            });
        }
        rest = &args_rest[args_end + 7..];
    }
    calls
}

/// First balanced `{...}` substring of `text`, parsed as JSON.
fn salvage_json_object(text: &str) -> Option<Value> {
    let start = text.find('{')?;
    let bytes = text.as_bytes();
    let mut depth = 0usize;
    let mut in_string = false;
    let mut escaped = false;
    for (index, byte) in bytes.iter().enumerate().skip(start) {
        let ch = *byte as char;
        if in_string {
            if escaped {
                escaped = false;
            } else if ch == '\\' {
                escaped = true;
            } else if ch == '"' {
                in_string = false;
            }
            continue;
        }
        match ch {
            '"' => in_string = true,
            '{' => depth += 1,
            '}' => {
                depth -= 1;
                if depth == 0 {
                    return serde_json::from_str(&text[start..=index]).ok();
                }
            }
            _ => {}
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reset_after_is_parsed_from_router_errors() {
        let error = HarnessError::Execution(
            "router HTTP 503: rate limit exceeded (reset after 8s)".into(),
        );
        assert_eq!(parse_reset_after(&error.to_string()), Some(8));
        assert_eq!(retry_delay_ms(&error, 1), 9000);
    }

    #[test]
    fn non_rate_limit_errors_use_exponential_backoff() {
        let error = HarnessError::Execution("router HTTP 500: boom".into());
        assert_eq!(parse_reset_after(&error.to_string()), None);
        assert_eq!(retry_delay_ms(&error, 1), 1000);
        assert_eq!(retry_delay_ms(&error, 2), 2000);
        assert_eq!(retry_delay_ms(&error, 3), 4000);
    }

    #[test]
    fn huge_reset_values_are_capped() {
        let error = HarnessError::Execution("rate limit (reset after 9999s)".into());
        assert_eq!(retry_delay_ms(&error, 1), 60_000);
    }

    #[test]
    fn only_router_and_connectivity_failures_are_transient() {
        assert!(is_transient(&HarnessError::Timeout("deadline".into())));
        assert!(is_transient(&HarnessError::Execution(
            "router HTTP 503: rate limit exceeded (reset after 8s)".into()
        )));
        assert!(is_transient(&HarnessError::Execution(
            "temporary router error".into()
        )));
        assert!(!is_transient(&HarnessError::Execution(
            "task exploded".into()
        )));
        assert!(!is_transient(&HarnessError::Execution(
            "mock provider exhausted for model planner-m".into()
        )));
        assert!(!is_transient(&HarnessError::BadRequest("nope".into())));
    }

    #[test]
    fn xml_tool_calls_accept_both_args_shapes() {
        let canonical = r#"<tool name="file_read"><args>{"path":"a.txt"}</args></tool>"#;
        let calls = parse_xml_tool_calls(canonical);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].name, "file_read");
        assert_eq!(calls[0].arguments["path"], "a.txt");

        let spaced = "<tool name=\"file_read\"><args>{\"path\": \"README.md\"}</args></tool>";
        let calls = parse_xml_tool_calls(spaced);
        assert_eq!(calls.len(), 1, "spaced canonical args must parse");
        assert_eq!(calls[0].arguments["path"], "README.md");

        // Real models often omit the '>' after <args.
        let typo = r#"<tool name="shell_exec"><args {"command":"ls"}</args></tool>"#;
        let calls = parse_xml_tool_calls(typo);
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].name, "shell_exec");
        assert_eq!(calls[0].arguments["command"], "ls");
    }

    #[test]
    fn xml_tool_calls_salvage_nested_json() {
        let text = r#"<tool name="file_write"><args>{"path":"a.txt","content":"x"}</args></tool>"#;
        let calls = parse_xml_tool_calls(text);
        assert_eq!(calls[0].arguments["content"], "x");
    }

    #[test]
    fn tool_argument_aliases_normalize_to_canonical_keys() {
        let edit_args = normalize_tool_args(
            "file_edit",
            &json!({"file_path": "src/main.rs", "old_string": "a", "new_string": "b", "replaceAll": true}),
        );
        assert_eq!(edit_args["path"], "src/main.rs");
        assert_eq!(edit_args["old_text"], "a");
        assert_eq!(edit_args["new_text"], "b");
        assert_eq!(edit_args["replace_all"], true);

        let shell_args = normalize_tool_args(
            "shell_exec",
            &json!({"cmd": "cargo test", "cwd": "harness"}),
        );
        assert_eq!(shell_args["command"], "cargo test");
        assert_eq!(shell_args["workdir"], "harness");
    }
}
