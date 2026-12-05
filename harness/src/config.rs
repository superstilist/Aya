use std::env;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelRoles {
    pub big: String,
    pub small: String,
    pub code: String,
    pub vision: String,
    pub fallback: String,
}

impl ModelRoles {
    /// Default model for an orchestration role. Explicit per-role overrides
    /// live on [`HarnessConfig`]; nothing here is tied to a concrete model id.
    pub fn for_role(&self, role: &str) -> &str {
        match role.trim().to_ascii_lowercase().as_str() {
            "planner" => &self.big,
            "brainstormer" | "brainstorm" => &self.big,
            "researcher" | "research" => &self.small,
            "executor" | "execute" => &self.code,
            "auditor" | "audit" => &self.big,
            "critic" | "reviewer" => &self.big,
            _ => &self.fallback,
        }
    }
}

impl Default for ModelRoles {
    fn default() -> Self {
        Self {
            big: "codex".into(),
            small: "gemini/gemini-3.5-flash-lite".into(),
            code: "codex".into(),
            vision: "gemini/gemini-3.5-flash-lite".into(),
            fallback: "codex".into(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct HarnessConfig {
    pub host: String,
    pub port: u16,
    pub token: String,
    pub router_url: String,
    pub router_api_key: String,
    pub data_dir: PathBuf,
    pub repo_dir: PathBuf,
    pub request_timeout_secs: u64,
    pub max_steps: u32,
    pub executor_timeout_s: u64,
    pub models: ModelRoles,
    // --- stage 5: multi-agent orchestration -------------------------------
    pub planner_model: String,
    pub brainstormer_model: String,
    pub researcher_model: String,
    pub auditor_model: String,
    pub critic_model: String,
    pub max_parallel: usize,
    pub max_review_cycles: u32,
    pub planner_timeout_s: u64,
    pub researcher_timeout_s: u64,
    pub auditor_timeout_s: u64,
    pub critic_timeout_s: u64,
    /// Stage 5: network tools stay off unless explicitly configured.
    pub allow_network: bool,
    // --- stage 6: dynamic permission gate --------------------------------
    /// Ask Aya before executing an action the static policy does not allow.
    pub permissions_enabled: bool,
    /// Aya base URL used for the signed permission callback.
    pub aya_url: String,
    /// Shared HMAC secret for the permission callback (never logged).
    pub callback_secret: String,
    /// Previous secret, accepted during rotation.
    pub callback_secret_previous: String,
    pub callback_timeout_s: u64,
    pub callback_max_attempts: u32,
    pub callback_rate_per_minute: u32,
    /// Stage 8: directory with the built web UI (`index.html` + assets).
    pub web_dir: PathBuf,
    /// Isolated sandbox service URL (empty = local `data_dir/sandbox` fallback).
    pub sandbox_url: String,
    /// Optional Bearer token for the sandbox HTTP service.
    pub sandbox_token: String,
    /// Stage 7: compact skill/plugin index injected into every agent prompt.
    pub skills_prompt: String,
}

impl HarnessConfig {
    pub fn model_for_role(&self, role: &str) -> String {
        match role.trim().to_ascii_lowercase().as_str() {
            "planner" => self.planner_model.clone(),
            "brainstormer" | "brainstorm" => self.brainstormer_model.clone(),
            "researcher" | "research" => self.researcher_model.clone(),
            "auditor" | "audit" => self.auditor_model.clone(),
            "critic" | "reviewer" => self.critic_model.clone(),
            "executor" | "execute" => self.models.code.clone(),
            other => {
                let fallback = self.models.for_role(other).to_string();
                fallback
            }
        }
    }

    pub fn timeout_for_role(&self, role: &str) -> u64 {
        match role.trim().to_ascii_lowercase().as_str() {
            "planner" => self.planner_timeout_s,
            "brainstormer" | "brainstorm" => self.planner_timeout_s,
            "researcher" | "research" => self.researcher_timeout_s,
            "auditor" | "audit" => self.auditor_timeout_s,
            "critic" | "reviewer" => self.critic_timeout_s,
            "executor" | "execute" => self.executor_timeout_s,
            _ => self.executor_timeout_s,
        }
    }

    pub fn from_env() -> Self {
        Self {
            host: env_string("AYA_HARNESS_HOST", "0.0.0.0"),
            port: env_string("AYA_HARNESS_PORT", "8091")
                .parse()
                .unwrap_or(8091),
            token: env_string("AYA_HARNESS_TOKEN", ""),
            router_url: env_string("AYA_ROUTER_URL", "http://router:20128/v1"),
            router_api_key: env_string("AYA_ROUTER_API_KEY", ""),
            data_dir: PathBuf::from(env_string("AYA_HARNESS_DATA", "/harness/data")),
            repo_dir: PathBuf::from(env_string("AYA_REPO_DIR", "/repo")),
            request_timeout_secs: env_string("AYA_HARNESS_TIMEOUT_SECS", "120")
                .parse()
                .unwrap_or(120),
            // 0 = unlimited steps (stop only on completion, cancellation/break, or timeout).
            max_steps: env_string("AYA_HARNESS_MAX_STEPS", "0")
                .parse()
                .unwrap_or(0),
            executor_timeout_s: env_string("AYA_HARNESS_EXECUTOR_TIMEOUT_SECS", "1800")
                .parse()
                .unwrap_or(1800),
            models: ModelRoles {
                big: env_string("AYA_MODEL_BIG", "codex"),
                small: env_string("AYA_MODEL_SMALL", "gemini/gemini-3.5-flash-lite"),
                code: env_string("AYA_MODEL_CODE", "codex"),
                vision: env_string("AYA_MODEL_VISION", "gemini/gemini-3.5-flash-lite"),
                fallback: env_string("AYA_MODEL_FALLBACK", "codex"),
            },
            planner_model: env_string("AYA_MODEL_PLANNER", "codex"),
            brainstormer_model: env_string("AYA_MODEL_BRAINSTORMER", "codex"),
            researcher_model: env_string("AYA_MODEL_RESEARCHER", "gemini/gemini-3.5-flash-lite"),
            auditor_model: env_string("AYA_MODEL_AUDITOR", "codex"),
            critic_model: env_string("AYA_MODEL_CRITIC", "codex"),
            max_parallel: env_string("AYA_HARNESS_MAX_PARALLEL", "3")
                .parse()
                .unwrap_or(3)
                .max(1),
            max_review_cycles: env_string("AYA_HARNESS_MAX_REVIEW_CYCLES", "2")
                .parse()
                .unwrap_or(2),
            planner_timeout_s: env_string("AYA_HARNESS_PLANNER_TIMEOUT_SECS", "180")
                .parse()
                .unwrap_or(180),
            researcher_timeout_s: env_string("AYA_HARNESS_RESEARCHER_TIMEOUT_SECS", "240")
                .parse()
                .unwrap_or(240),
            auditor_timeout_s: env_string("AYA_HARNESS_AUDITOR_TIMEOUT_SECS", "240")
                .parse()
                .unwrap_or(240),
            critic_timeout_s: env_string("AYA_HARNESS_CRITIC_TIMEOUT_SECS", "180")
                .parse()
                .unwrap_or(180),
            allow_network: env_string("AYA_HARNESS_ALLOW_NETWORK", "false")
                .eq_ignore_ascii_case("true"),
            permissions_enabled: env_string("AYA_HARNESS_PERMISSIONS_ENABLED", "false")
                .eq_ignore_ascii_case("true"),
            aya_url: env_string("AYA_HARNESS_AYA_URL", "http://aya:8081"),
            callback_secret: env_string("AYA_HARNESS_CALLBACK_SECRET", ""),
            callback_secret_previous: env_string("AYA_HARNESS_CALLBACK_SECRET_PREVIOUS", ""),
            callback_timeout_s: env_string("AYA_HARNESS_CALLBACK_TIMEOUT_SECS", "300")
                .parse()
                .unwrap_or(300)
                .max(1),
            callback_max_attempts: env_string("AYA_HARNESS_CALLBACK_MAX_ATTEMPTS", "2")
                .parse()
                .unwrap_or(2)
                .clamp(1, 5),
            callback_rate_per_minute: env_string("AYA_HARNESS_CALLBACK_RATE_PER_MIN", "30")
                .parse()
                .unwrap_or(30)
                .max(1),
            web_dir: PathBuf::from(env_string(
                "AYA_HARNESS_WEB_DIR",
                "web/dist",
            )),
            sandbox_url: env_string("AYA_SANDBOX_URL", ""),
            sandbox_token: env_string("AYA_SANDBOX_TOKEN", ""),
            skills_prompt: String::new(),
        }
    }

    pub fn data_file(&self) -> PathBuf {
        self.data_dir.join("harness.sqlite")
    }
}

fn env_string(key: &str, default: &str) -> String {
    env::var(key)
        .ok()
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| default.into())
}
