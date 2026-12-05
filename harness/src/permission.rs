//! Stage 6 — dynamic permission gate.
//!
//! The harness never approves an action on its own. When a tool needs a
//! capability the static [`ToolPolicy`](crate::tools::ToolPolicy) does not
//! allow, the runtime pauses the run in `waiting_permission`, persists a
//! permission request and calls Aya over an HMAC-signed callback. Aya decides
//! (`allow` / `deny` / `break`) with a scope (`once` / `session` / `always`).
//!
//! PC access and credentials access are separate capabilities: a grant for one
//! never authorises the other.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use hmac::{Hmac, Mac};
use serde::Serialize;
use serde_json::{json, Value};
use sha2::Sha256;
use tokio::sync::oneshot;
use uuid::Uuid;

use crate::error::HarnessError;
use crate::storage::{now_millis, PermissionGrant, PermissionRecord, Storage};
use crate::tools::ToolPermission;

const PERMISSION_ID_PREFIX: &str = "perm_";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Capability {
    Pc,
    FsWrite,
    Shell,
    Sandbox,
    GitWrite,
    GitDestructive,
    Credentials,
    Network,
}

impl Capability {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Pc => "pc",
            Self::FsWrite => "fs.write",
            Self::Shell => "shell",
            Self::Sandbox => "sandbox",
            Self::GitWrite => "git.write",
            Self::GitDestructive => "git.destructive",
            Self::Credentials => "credentials",
            Self::Network => "network",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "pc" | "pc_access" | "computer" => Some(Self::Pc),
            "fs.write" | "fs_write" | "write" | "fs" => Some(Self::FsWrite),
            "shell" | "bash" | "shell_exec" => Some(Self::Shell),
            "sandbox" => Some(Self::Sandbox),
            "git.write" | "git_write" => Some(Self::GitWrite),
            "git.destructive" | "git_destructive" | "destructive" => Some(Self::GitDestructive),
            "credentials" | "credential" | "creds" | "secrets" => Some(Self::Credentials),
            "network" | "net" | "web" => Some(Self::Network),
            _ => None,
        }
    }
}

/// Map a tool permission onto the capability Aya or the Web UI user must authorise.
pub fn capability_for(permission: ToolPermission) -> Capability {
    match permission {
        ToolPermission::Read => Capability::Pc,
        ToolPermission::Write => Capability::FsWrite,
        ToolPermission::Shell => Capability::Shell,
        ToolPermission::Sandbox => Capability::Sandbox,
        ToolPermission::GitWrite => Capability::GitWrite,
        ToolPermission::Destructive => Capability::GitDestructive,
        ToolPermission::Credentials => Capability::Credentials,
        ToolPermission::Network => Capability::Network,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Decision {
    Allow,
    Deny,
    Break,
}

impl Decision {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Allow => "allow",
            Self::Deny => "deny",
            Self::Break => "break",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "allow" | "allowed" | "yes" | "approve" | "дозволити" => Some(Self::Allow),
            "deny" | "denied" | "no" | "reject" | "заборонити" => Some(Self::Deny),
            "break" | "stop" | "стоп" => Some(Self::Break),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Scope {
    Once,
    Session,
    Always,
}

impl Scope {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Once => "once",
            Self::Session => "session",
            Self::Always => "always",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "once" | "one" | "раз" | "single" => Some(Self::Once),
            "session" | "сесія" => Some(Self::Session),
            "always" | "forever" | "завжди" | "назавжди" => Some(Self::Always),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct PermissionRequest {
    pub run_id: String,
    pub agent_id: String,
    pub task_id: Option<String>,
    pub tool: String,
    pub args: Value,
    pub capability: Capability,
    pub scope: Scope,
    pub reason: String,
}

#[derive(Debug, Clone, Copy)]
pub struct DecisionRequest {
    pub decision: Decision,
    pub scope: Scope,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Authorization {
    Allow,
    Deny,
    Break,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BreakMode {
    Instant,
    AfterStep,
}

impl BreakMode {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Instant => "instant",
            Self::AfterStep => "after_step",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value.trim().to_ascii_lowercase().as_str() {
            "instant" | "immediate" | "зараз" => Some(Self::Instant),
            "after_step" | "after-step" | "after step" | "після кроку" => Some(Self::AfterStep),
            _ => None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct PermissionGateConfig {
    pub enabled: bool,
    pub aya_url: String,
    pub callback_secret: String,
    pub callback_secret_previous: String,
    pub callback_timeout_s: u64,
    pub callback_max_attempts: u32,
    pub callback_rate_per_minute: u32,
}

#[derive(Clone)]
pub struct PermissionGate {
    inner: Arc<PermissionGateInner>,
}

struct PermissionGateInner {
    storage: Arc<dyn Storage>,
    http: reqwest::Client,
    config: PermissionGateConfig,
    pending: Mutex<HashMap<String, oneshot::Sender<DecisionRequest>>>,
    session: Mutex<HashSet<String>>,
    rate: Mutex<RateWindow>,
    breaks: Mutex<HashMap<String, BreakMode>>,
}

struct RateWindow {
    window_start: u64,
    count: u32,
}

impl PermissionGate {
    pub fn new(storage: Arc<dyn Storage>, config: PermissionGateConfig) -> Self {
        Self {
            inner: Arc::new(PermissionGateInner {
                storage,
                http: reqwest::Client::new(),
                config,
                pending: Mutex::new(HashMap::new()),
                session: Mutex::new(HashSet::new()),
                rate: Mutex::new(RateWindow {
                    window_start: unix_secs(),
                    count: 0,
                }),
                breaks: Mutex::new(HashMap::new()),
            }),
        }
    }

    pub fn enabled(&self) -> bool {
        self.inner.config.enabled
    }

    pub fn config(&self) -> &PermissionGateConfig {
        &self.inner.config
    }

    fn is_user_controlled(&self, run_id: &str) -> bool {
        self.inner
            .storage
            .get_run(run_id)
            .ok()
            .flatten()
            .and_then(|run| {
                run.metadata
                    .get("permission_mode")
                    .and_then(|value| value.as_str())
                    .map(|mode| mode.eq_ignore_ascii_case("user"))
            })
            .unwrap_or(false)
    }

    /// Ask the configured authority (the user directly in Web UI chat, or Aya
    /// via callback) to authorise one action. Never grants anything by itself.
    pub async fn authorize(
        &self,
        request: PermissionRequest,
    ) -> Result<Authorization, HarnessError> {
        let user_controlled = self.is_user_controlled(&request.run_id);
        if !user_controlled && !self.inner.config.enabled {
            return Ok(Authorization::Deny);
        }
        let grant_key = grant_key(request.capability, &request.tool);
        if self.inner.session.lock().unwrap().contains(&grant_key) {
            return Ok(Authorization::Allow);
        }
        if self.has_always_grant(&request)? {
            return Ok(Authorization::Allow);
        }

        let record = PermissionRecord {
            id: format!("{PERMISSION_ID_PREFIX}{}", Uuid::new_v4().simple()),
            run_id: request.run_id.clone(),
            agent_id: request.agent_id.clone(),
            task_id: request.task_id.clone(),
            tool: request.tool.clone(),
            args: redact(&request.args),
            capability: request.capability.as_str().to_string(),
            scope: request.scope.as_str().to_string(),
            reason: request.reason.clone(),
            status: "pending".into(),
            decision: None,
            error: None,
            attempts: 0,
            created_at: now_millis(),
            decided_at: None,
        };
        self.inner.storage.create_permission(&record)?;
        self.inner
            .storage
            .set_run_status(&request.run_id, "waiting_permission")?;
        self.inner.storage.append_event(
            &request.run_id,
            "permission.requested",
            &permission_event(&record),
        )?;

        let (sender, receiver) = oneshot::channel();
        self.inner
            .pending
            .lock()
            .unwrap()
            .insert(record.id.clone(), sender);

        let authorization = if user_controlled {
            // Web UI user-controlled mode: wait directly for the user in chat
            // without invoking Aya's callback or auto-judge.
            let wait_for = Duration::from_secs(self.inner.config.callback_timeout_s.max(1));
            match tokio::time::timeout(wait_for, receiver).await {
                Ok(decision) => {
                    decision.map_err(|_| {
                        HarnessError::Internal("permission decision channel closed".into())
                    })?;
                    match self
                        .inner
                        .storage
                        .get_permission(&record.id)?
                        .map(|stored| stored.status)
                    {
                        Some(status) if status == "allowed" => Authorization::Allow,
                        Some(status) if status == "cancelled" => Authorization::Break,
                        _ => Authorization::Deny,
                    }
                }
                Err(_) => {
                    self.apply_failure(
                        &record,
                        "timed out waiting for user decision in Web UI",
                        0,
                    )?;
                    Authorization::Deny
                }
            }
        } else {
            let callback = self.send_callback(&record);
            tokio::pin!(callback);
            tokio::select! {
                result = &mut callback => match result {
                    Ok(decision) => {
                        let attempts = self.attempts_of(&record.id)?;
                        self.apply_decision(&record, decision, attempts)?
                    }
                    Err(error) => {
                        // A callback that cannot be answered is conservative: the
                        // action is denied and the agent continues with a refusal.
                        let attempts = self.attempts_of(&record.id)?;
                        self.apply_failure(&record, &error.to_string(), attempts)?;
                        Authorization::Deny
                    }
                },
                decision = receiver => {
                    decision.map_err(|_| {
                        HarnessError::Internal("permission decision channel closed".into())
                    })?;
                    // `decide` already persisted the verdict.
                    match self
                        .inner
                        .storage
                        .get_permission(&record.id)?
                        .map(|stored| stored.status)
                    {
                        Some(status) if status == "allowed" => Authorization::Allow,
                        Some(status) if status == "cancelled" => Authorization::Break,
                        _ => Authorization::Deny,
                    }
                }
            }
        };
        self.inner.pending.lock().unwrap().remove(&record.id);
        Ok(authorization)
    }

    fn attempts_of(&self, permission_id: &str) -> Result<i64, HarnessError> {
        Ok(self
            .inner
            .storage
            .get_permission(permission_id)?
            .map(|stored| stored.attempts)
            .unwrap_or(0))
    }

    /// Close a permission that could never be answered as an explicit denial.
    fn apply_failure(
        &self,
        record: &PermissionRecord,
        error: &str,
        attempts: i64,
    ) -> Result<(), HarnessError> {
        self.inner.storage.decide_permission(
            &record.id,
            "denied",
            Some("deny"),
            Some(error),
            attempts,
        )?;
        self.inner
            .storage
            .set_run_status(&record.run_id, "running")?;
        self.inner.storage.append_event(
            &record.run_id,
            "permission.failed",
            &json!({
                "permission_id": record.id,
                "tool": record.tool,
                "capability": record.capability,
                "error": error,
                "agent_id": record.agent_id,
            }),
        )?;
        Ok(())
    }

    /// Resolve a pending permission from the harness API/UI.
    pub fn decide(
        &self,
        permission_id: &str,
        decision: DecisionRequest,
    ) -> Result<Option<PermissionRecord>, HarnessError> {
        let record = self.inner.storage.get_permission(permission_id)?;
        let Some(record) = record else {
            return Ok(None);
        };
        if record.status != "pending" {
            return Ok(Some(record));
        }
        let attempts = record.attempts;
        self.apply_decision(&record, decision, attempts)?;
        if let Some(sender) = self.inner.pending.lock().unwrap().remove(permission_id) {
            let _ = sender.send(decision);
        }
        Ok(self.inner.storage.get_permission(permission_id)?)
    }

    pub fn set_break(&self, run_id: &str, mode: BreakMode) {
        self.inner
            .breaks
            .lock()
            .unwrap()
            .insert(run_id.to_string(), mode);
    }

    pub fn break_mode(&self, run_id: &str) -> Option<BreakMode> {
        self.inner.breaks.lock().unwrap().get(run_id).copied()
    }

    pub fn clear_break(&self, run_id: &str) {
        self.inner.breaks.lock().unwrap().remove(run_id);
    }

    pub fn list_grants(&self) -> Result<Vec<PermissionGrant>, HarnessError> {
        self.inner.storage.list_permission_grants()
    }

    pub fn revoke_grant(&self, id: &str) -> Result<(), HarnessError> {
        self.inner.storage.revoke_permission_grant(id)
    }

    fn apply_decision(
        &self,
        record: &PermissionRecord,
        decision: DecisionRequest,
        attempts: i64,
    ) -> Result<Authorization, HarnessError> {
        let capability = Capability::parse(&record.capability).unwrap_or(Capability::Pc);
        match decision.decision {
            Decision::Allow => {
                match decision.scope {
                    Scope::Session => {
                        self.inner
                            .session
                            .lock()
                            .unwrap()
                            .insert(grant_key(capability, &record.tool));
                    }
                    Scope::Always => {
                        self.inner.storage.add_permission_grant(&PermissionGrant {
                            id: format!("grant_{}", Uuid::new_v4().simple()),
                            capability: capability.as_str().to_string(),
                            tool: record.tool.clone(),
                            args_fingerprint: String::new(),
                            scope: "always".into(),
                            created_at: now_millis(),
                            expires_at: None,
                        })?;
                    }
                    Scope::Once => {}
                }
                self.inner.storage.decide_permission(
                    &record.id,
                    "allowed",
                    Some("allow"),
                    None,
                    attempts,
                )?;
                self.inner
                    .storage
                    .set_run_status(&record.run_id, "running")?;
                self.inner.storage.append_event(
                    &record.run_id,
                    "permission.allowed",
                    &json!({
                        "permission_id": record.id,
                        "tool": record.tool,
                        "capability": record.capability,
                        "scope": decision.scope.as_str(),
                        "agent_id": record.agent_id,
                    }),
                )?;
                Ok(Authorization::Allow)
            }
            Decision::Deny => {
                self.inner.storage.decide_permission(
                    &record.id,
                    "denied",
                    Some("deny"),
                    None,
                    attempts,
                )?;
                self.inner
                    .storage
                    .set_run_status(&record.run_id, "running")?;
                self.inner.storage.append_event(
                    &record.run_id,
                    "permission.denied",
                    &json!({
                        "permission_id": record.id,
                        "tool": record.tool,
                        "capability": record.capability,
                        "agent_id": record.agent_id,
                    }),
                )?;
                Ok(Authorization::Deny)
            }
            Decision::Break => {
                self.inner.storage.decide_permission(
                    &record.id,
                    "cancelled",
                    Some("break"),
                    None,
                    attempts,
                )?;
                self.set_break(&record.run_id, BreakMode::Instant);
                self.inner
                    .storage
                    .set_run_status(&record.run_id, "cancelled")?;
                self.inner.storage.append_event(
                    &record.run_id,
                    "run.break",
                    &json!({
                        "permission_id": record.id,
                        "tool": record.tool,
                        "capability": record.capability,
                        "mode": "instant",
                        "agent_id": record.agent_id,
                    }),
                )?;
                Ok(Authorization::Break)
            }
        }
    }

    fn has_always_grant(&self, request: &PermissionRequest) -> Result<bool, HarnessError> {
        let now = now_millis();
        for grant in self.inner.storage.list_permission_grants()? {
            if grant.scope != "always" {
                continue;
            }
            if grant.capability != request.capability.as_str() {
                continue;
            }
            if grant.tool != request.tool {
                continue;
            }
            if let Some(expires_at) = grant.expires_at {
                if expires_at <= now {
                    continue;
                }
            }
            return Ok(true);
        }
        Ok(false)
    }

    async fn send_callback(
        &self,
        record: &PermissionRecord,
    ) -> Result<DecisionRequest, HarnessError> {
        let body = serde_json::to_string(&callback_body(record))
            .map_err(|error| HarnessError::Internal(format!("callback body: {error}")))?;
        let timestamp = unix_secs();
        let nonce = Uuid::new_v4().simple().to_string();
        let signature = sign_callback(
            &self.inner.config.callback_secret,
            &self.inner.config.callback_secret_previous,
            timestamp,
            &nonce,
            &body,
        );
        let url = format!(
            "{}/v1/harness/callback",
            self.inner.config.aya_url.trim_end_matches('/')
        );
        let mut last_error = String::from("callback not attempted");
        for attempt in 1..=self.inner.config.callback_max_attempts {
            if !self.allow_rate() {
                last_error = "callback rate limit exceeded".into();
                break;
            }
            let request = self
                .inner
                .http
                .post(&url)
                .header("content-type", "application/json")
                .header("x-harness-timestamp", timestamp.to_string())
                .header("x-harness-nonce", &nonce)
                .header("x-harness-signature", &signature)
                .body(body.clone())
                .timeout(Duration::from_secs(self.inner.config.callback_timeout_s));
            match request.send().await {
                Ok(response) => {
                    let status = response.status();
                    let text = response.text().await.unwrap_or_default();
                    if status.is_success() {
                        let value: Value = serde_json::from_str(&text).map_err(|error| {
                            HarnessError::Internal(format!("callback reply: {error}"))
                        })?;
                        let decision = value["decision"].as_str().and_then(Decision::parse)
                            .ok_or_else(|| {
                                HarnessError::Internal(format!(
                                    "callback reply without a valid decision: {}",
                                    text.chars().take(200).collect::<String>()
                                ))
                            })?;
                        let scope = value["scope"]
                            .as_str()
                            .and_then(Scope::parse)
                            .unwrap_or(Scope::Once);
                        self.inner.storage.decide_permission(
                            &record.id,
                            "pending",
                            None,
                            None,
                            attempt as i64,
                        )?;
                        return Ok(DecisionRequest { decision, scope });
                    }
                    last_error = format!(
                        "callback HTTP {status}: {}",
                        text.chars().take(200).collect::<String>()
                    );
                    if status.is_client_error() {
                        break;
                    }
                }
                Err(error) => {
                    last_error = error.to_string();
                }
            }
            if attempt < self.inner.config.callback_max_attempts {
                tokio::time::sleep(Duration::from_millis(500 * attempt as u64)).await;
            }
        }
        self.inner.storage.decide_permission(
            &record.id,
            "pending",
            None,
            Some(&last_error),
            self.inner.config.callback_max_attempts as i64,
        )?;
        Err(HarnessError::Internal(format!(
            "permission callback failed: {last_error}"
        )))
    }

    fn allow_rate(&self) -> bool {
        let now = unix_secs();
        let mut window = self.inner.rate.lock().unwrap();
        if now - window.window_start >= 60 {
            window.window_start = now;
            window.count = 0;
        }
        if window.count >= self.inner.config.callback_rate_per_minute {
            return false;
        }
        window.count += 1;
        true
    }
}

fn callback_body(record: &PermissionRecord) -> Value {
    json!({
        "run_id": record.run_id,
        "permission_id": record.id,
        "agent_id": record.agent_id,
        "task_id": record.task_id,
        "tool": record.tool,
        "args": record.args,
        "capability": record.capability,
        "scope": record.scope,
        "reason": record.reason,
    })
}

fn permission_event(record: &PermissionRecord) -> Value {
    json!({
        "permission_id": record.id,
        "tool": record.tool,
        "capability": record.capability,
        "agent_id": record.agent_id,
        "task_id": record.task_id,
    })
}

fn grant_key(capability: Capability, tool: &str) -> String {
    format!("{}|{}", capability.as_str(), tool)
}

/// Mask secret-looking argument values before they reach SQLite or Aya.
pub fn redact(args: &Value) -> Value {
    match args {
        Value::Object(map) => Value::Object(
            map.iter()
                .map(|(key, value)| {
                    let lowered = key.to_ascii_lowercase();
                    let sensitive = lowered.contains("token")
                        || lowered.contains("secret")
                        || lowered.contains("password")
                        || lowered.contains("api_key")
                        || lowered.contains("apikey")
                        || lowered.contains("credential");
                    let masked = if sensitive {
                        Value::String("[redacted]".into())
                    } else {
                        redact(value)
                    };
                    (key.clone(), masked)
                })
                .collect(),
        ),
        Value::Array(items) => Value::Array(items.iter().map(redact).collect()),
        other => other.clone(),
    }
}

pub(crate) fn sign_callback(
    secret: &str,
    previous: &str,
    timestamp: u64,
    nonce: &str,
    body: &str,
) -> String {
    let payload = format!("{timestamp}.{nonce}.{body}");
    // Mirror Aya: an empty primary secret is not a usable key, so rotation can
    // fall back to the previous one.
    let key = if secret.is_empty() { previous } else { secret };
    let mut mac = Hmac::<Sha256>::new_from_slice(key.as_bytes())
        .expect("hmac accepts any key length");
    mac.update(payload.as_bytes());
    hex(&mac.finalize().into_bytes())
}

fn hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

fn unix_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs())
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn capabilities_are_separate() {
        assert_eq!(Capability::Pc.as_str(), "pc");
        assert_eq!(Capability::Credentials.as_str(), "credentials");
        assert_eq!(Capability::Network.as_str(), "network");
        assert_ne!(Capability::Pc, Capability::Credentials);
        assert_eq!(Capability::parse("creds"), Some(Capability::Credentials));
    }

    #[test]
    fn decisions_and_scopes_parse() {
        assert_eq!(Decision::parse("allow"), Some(Decision::Allow));
        assert_eq!(Decision::parse("заборонити"), Some(Decision::Deny));
        assert_eq!(Decision::parse("стоп"), Some(Decision::Break));
        assert_eq!(Scope::parse("session"), Some(Scope::Session));
        assert_eq!(Scope::parse("завжди"), Some(Scope::Always));
        assert_eq!(Decision::parse("maybe"), None);
    }

    #[test]
    fn redaction_masks_secret_arguments_only() {
        let args = json!({
            "path": "README.md",
            "api_key": "sk-secret",
            "nested": {"password": "hunter2", "command": "ls"}
        });
        let redacted = redact(&args);
        assert_eq!(redacted["path"], "README.md");
        assert_eq!(redacted["api_key"], "[redacted]");
        assert_eq!(redacted["nested"]["password"], "[redacted]");
        assert_eq!(redacted["nested"]["command"], "ls");
    }

    #[test]
    fn capability_mapping_keeps_capabilities_granular_and_distinct() {
        assert_eq!(capability_for(ToolPermission::Write), Capability::FsWrite);
        assert_eq!(capability_for(ToolPermission::Shell), Capability::Shell);
        assert_eq!(capability_for(ToolPermission::Sandbox), Capability::Sandbox);
        assert_eq!(capability_for(ToolPermission::GitWrite), Capability::GitWrite);
        assert_eq!(
            capability_for(ToolPermission::Destructive),
            Capability::GitDestructive
        );
        assert_eq!(
            capability_for(ToolPermission::Credentials),
            Capability::Credentials
        );
        assert_eq!(
            capability_for(ToolPermission::Network),
            Capability::Network
        );
        assert_eq!(Capability::parse("fs.write"), Some(Capability::FsWrite));
        assert_eq!(Capability::parse("shell"), Some(Capability::Shell));
        assert_eq!(Capability::parse("sandbox"), Some(Capability::Sandbox));
    }
}
