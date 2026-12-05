pub mod credentials;
pub mod fs;
pub mod git_tools;
pub mod sandbox;
pub mod shell;
pub mod web;

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Instant;

use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::error::HarnessError;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToolPermission {
    Read,
    Write,
    Shell,
    Sandbox,
    GitWrite,
    Destructive,
    Credentials,
    Network,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ToolPolicy {
    pub allow_write: bool,
    pub allow_shell: bool,
    #[serde(default = "default_true")]
    pub allow_sandbox: bool,
    pub allow_git_write: bool,
    pub allow_destructive_git: bool,
    /// Stage 6: reading credentials is a capability of its own; PC access is
    /// not enough to obtain it.
    pub allow_credentials: bool,
    pub allow_network: bool,
}

impl Default for ToolPolicy {
    fn default() -> Self {
        Self {
            allow_write: true,
            allow_shell: true,
            allow_sandbox: true,
            allow_git_write: false,
            allow_destructive_git: false,
            allow_credentials: false,
            // Stage 5: network stays off unless explicitly configured.
            allow_network: false,
        }
    }
}

impl ToolPolicy {
    pub fn read_only() -> Self {
        Self {
            allow_write: false,
            allow_shell: false,
            allow_sandbox: false,
            allow_git_write: false,
            allow_destructive_git: false,
            allow_credentials: false,
            allow_network: false,
        }
    }

    pub fn permits(&self, permission: ToolPermission) -> bool {
        match permission {
            ToolPermission::Read => true,
            ToolPermission::Write => self.allow_write,
            ToolPermission::Shell => self.allow_shell,
            ToolPermission::Sandbox => self.allow_sandbox,
            ToolPermission::GitWrite => self.allow_git_write,
            ToolPermission::Destructive => self.allow_destructive_git,
            ToolPermission::Credentials => self.allow_credentials,
            ToolPermission::Network => self.allow_network,
        }
    }

    /// Stage 6: widen the static policy with one capability just granted.
    /// Dynamic approval is per action; everything else stays restricted.
    pub fn allow(&mut self, permission: ToolPermission) {
        match permission {
            ToolPermission::Read => {}
            ToolPermission::Write => self.allow_write = true,
            ToolPermission::Shell => self.allow_shell = true,
            ToolPermission::Sandbox => self.allow_sandbox = true,
            ToolPermission::GitWrite => self.allow_git_write = true,
            ToolPermission::Destructive => {
                self.allow_git_write = true;
                self.allow_destructive_git = true;
            }
            ToolPermission::Credentials => self.allow_credentials = true,
            ToolPermission::Network => self.allow_network = true,
        }
    }

    /// Stage 6: permission requests the policy does not already cover.
    pub fn requires_permission(&self, permission: ToolPermission) -> bool {
        !self.permits(permission)
    }
}

#[derive(Debug, Clone)]
pub struct ToolResult {
    pub ok: bool,
    pub output: String,
    pub error: Option<String>,
    pub duration_ms: u64,
}

impl ToolResult {
    pub fn ok(output: impl Into<String>) -> Self {
        Self {
            ok: true,
            output: output.into(),
            error: None,
            duration_ms: 0,
        }
    }

    pub fn fail(error: impl Into<String>) -> Self {
        Self {
            ok: false,
            output: String::new(),
            error: Some(error.into()),
            duration_ms: 0,
        }
    }

    pub fn with_duration(mut self, started: Instant) -> Self {
        self.duration_ms = started.elapsed().as_millis() as u64;
        self
    }
}

#[derive(Clone)]
pub struct ToolContext {
    pub repo_dir: PathBuf,
    pub data_dir: PathBuf,
    pub run_id: String,
    pub policy: ToolPolicy,
    pub router_url: String,
    pub router_api_key: String,
    pub sandbox_url: String,
    pub sandbox_token: String,
    pub cancelled: Arc<AtomicBool>,
    pub output_tx: Option<tokio::sync::mpsc::UnboundedSender<(String, String)>>,
}

impl ToolContext {
    pub fn cancel_check(&self) -> Result<(), HarnessError> {
        if self.cancelled.load(Ordering::Relaxed) {
            return Err(HarnessError::Cancelled("run cancelled".into()));
        }
        Ok(())
    }
}

#[async_trait]
pub trait Tool: Send + Sync {
    fn name(&self) -> &str;
    fn description(&self) -> &str;
    fn schema(&self) -> Value;
    fn permission(&self) -> ToolPermission;

    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult;
}

pub struct Registry {
    tools: HashMap<String, Arc<dyn Tool>>,
}

impl Registry {
    pub fn new() -> Self {
        Self {
            tools: HashMap::new(),
        }
    }

    pub fn register(&mut self, tool: Arc<dyn Tool>) {
        self.tools.insert(tool.name().to_string(), tool);
    }

    pub fn get(&self, name: &str) -> Option<Arc<dyn Tool>> {
        self.tools.get(name).cloned()
    }

    pub fn names(&self) -> Vec<String> {
        let mut names: Vec<String> = self.tools.keys().cloned().collect();
        names.sort();
        names
    }

    pub fn schemas(&self) -> Value {
        Value::Array(
            self.names()
                .into_iter()
                .filter_map(|name| {
                    self.tools.get(&name).map(|tool| {
                        json!({
                            "name": tool.name(),
                            "description": tool.description(),
                            "input_schema": tool.schema(),
                        })
                    })
                })
                .collect(),
        )
    }

    /// OpenAI-compatible function tool definitions sent to 9Router on every turn.
    pub fn openai_tools(&self, allowed: Option<&[String]>) -> Vec<Value> {
        self.names()
            .into_iter()
            .filter(|name| match allowed {
                Some(list) => list.iter().any(|item| item == name),
                None => true,
            })
            .filter_map(|name| {
                self.tools.get(&name).map(|tool| {
                    json!({
                        "type": "function",
                        "function": {
                            "name": tool.name(),
                            "description": tool.description(),
                            "parameters": tool.schema(),
                        }
                    })
                })
            })
            .collect()
    }
}

impl Default for Registry {
    fn default() -> Self {
        Self::new()
    }
}

pub fn validate(schema: &Value, args: &Value) -> Result<(), String> {
    let object = args
        .as_object()
        .ok_or_else(|| "arguments must be a JSON object".to_string())?;
    let required = schema["required"].as_array().cloned().unwrap_or_default();
    for key in required {
        let key = key
            .as_str()
            .ok_or_else(|| "invalid required key".to_string())?;
        if !object.contains_key(key) {
            return Err(format!("missing required argument: {key}"));
        }
    }
    let properties = match schema["properties"].as_object() {
        Some(properties) => properties,
        None => return Ok(()),
    };
    for (key, value) in object {
        let spec = match properties.get(key) {
            Some(spec) => spec,
            None => continue,
        };
        if value.is_null() {
            continue;
        }
        let kind = spec["type"].as_str().unwrap_or("string");
        let valid = match kind {
            "string" => value.is_string(),
            "integer" => value.is_i64() || value.is_u64(),
            "number" => value.is_number(),
            "boolean" => value.is_boolean(),
            "array" => value.is_array(),
            "object" => value.is_object(),
            _ => true,
        };
        if !valid {
            return Err(format!("argument {key} must be of type {kind}"));
        }
    }
    Ok(())
}

pub fn default_registry() -> Registry {
    let mut registry = Registry::new();
    registry.register(Arc::new(fs::FileRead));
    registry.register(Arc::new(fs::FileList));
    registry.register(Arc::new(fs::FileSearch));
    registry.register(Arc::new(fs::GlobFiles));
    registry.register(Arc::new(fs::GrepTool));
    registry.register(Arc::new(fs::FileWrite));
    registry.register(Arc::new(fs::FileEdit));
    registry.register(Arc::new(fs::FileDelete));
    registry.register(Arc::new(shell::ShellExec));
    registry.register(Arc::new(sandbox::SandboxTool));
    registry.register(Arc::new(web::WebFetch));
    registry.register(Arc::new(web::WebSearch));
    registry.register(Arc::new(credentials::CredentialsTool));
    registry.register(Arc::new(git_tools::GitStatus));
    registry.register(Arc::new(git_tools::GitDiff));
    registry.register(Arc::new(git_tools::GitLog));
    registry.register(Arc::new(git_tools::GitBranchList));
    registry.register(Arc::new(git_tools::GitCheckout));
    registry.register(Arc::new(git_tools::GitAdd));
    registry.register(Arc::new(git_tools::GitCommit));
    registry.register(Arc::new(git_tools::GitApply));
    registry.register(Arc::new(git_tools::GitStash));
    registry.register(Arc::new(git_tools::GitReset));
    registry
}
