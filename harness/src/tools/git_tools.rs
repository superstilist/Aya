use std::path::PathBuf;
use std::time::Instant;

use serde_json::{json, Value};

use super::{validate, Tool, ToolContext, ToolPermission, ToolResult};
use crate::git::{GitEngine, GitOp, GitOutcome, GitPolicy};

fn engine(ctx: &ToolContext) -> GitEngine {
    GitEngine::new(
        ctx.repo_dir.clone(),
        PathBuf::from(&ctx.data_dir)
            .join("checkpoints")
            .join(&ctx.run_id),
        GitPolicy {
            allow_write: ctx.policy.allow_git_write,
            allow_destructive: ctx.policy.allow_destructive_git,
        },
    )
}

fn finish(outcome: GitOutcome, started: Instant) -> ToolResult {
    let output = outcome.stdout.trim();
    let error = outcome.stderr.trim();
    let text = if output.is_empty() {
        error.to_string()
    } else {
        output.to_string()
    };
    let mut result = if outcome.is_success() {
        ToolResult::ok(text)
    } else {
        ToolResult {
            ok: false,
            output: text,
            error: Some(format!(
                "{} exited with {}{}",
                outcome.command,
                outcome.code,
                outcome
                    .checkpoint
                    .as_ref()
                    .map(|path| format!(" (checkpoint: {path})"))
                    .unwrap_or_default()
            )),
            duration_ms: 0,
        }
    };
    if let Some(checkpoint) = outcome.checkpoint.as_ref() {
        if result.ok {
            result
                .output
                .push_str(&format!("\n[checkpoint: {checkpoint}]"));
        }
    }
    result.with_duration(started)
}

fn denied(permission: ToolPermission) -> ToolResult {
    ToolResult::fail(format!(
        "permission denied: {permission:?} is disabled by policy"
    ))
}

fn args_str(args: &Value, key: &str) -> String {
    args[key].as_str().unwrap_or("").trim().to_string()
}

fn args_bool(args: &Value, key: &str) -> bool {
    args[key].as_bool().unwrap_or(false)
}

pub struct GitStatus;

#[async_trait::async_trait]
impl Tool for GitStatus {
    fn name(&self) -> &str {
        "git_status"
    }
    fn description(&self) -> &str {
        "Show repository working tree status (read-only)."
    }
    fn schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }
    async fn execute(&self, ctx: &ToolContext, _args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        match engine(ctx).execute(GitOp::Status) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitDiff;

#[async_trait::async_trait]
impl Tool for GitDiff {
    fn name(&self) -> &str {
        "git_diff"
    }
    fn description(&self) -> &str {
        "Show unstaged or staged repository changes (read-only)."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "staged": {"type": "boolean"},
                "path": {"type": "string"}
            }
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        let op = GitOp::Diff {
            staged: args_bool(args, "staged"),
            path: Some(args_str(args, "path")),
        };
        match engine(ctx).execute(op) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitLog;

#[async_trait::async_trait]
impl Tool for GitLog {
    fn name(&self) -> &str {
        "git_log"
    }
    fn description(&self) -> &str {
        "Show recent repository commits (read-only)."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "limit": {"type": "integer"},
                "path": {"type": "string"}
            }
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        let op = GitOp::Log {
            limit: args["limit"].as_u64().unwrap_or(20) as u32,
            path: Some(args_str(args, "path")),
        };
        match engine(ctx).execute(op) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitBranchList;

#[async_trait::async_trait]
impl Tool for GitBranchList {
    fn name(&self) -> &str {
        "git_branch"
    }
    fn description(&self) -> &str {
        "List repository branches (read-only)."
    }
    fn schema(&self) -> Value {
        json!({"type": "object", "properties": {}})
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::Read
    }
    async fn execute(&self, ctx: &ToolContext, _args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        match engine(ctx).execute(GitOp::BranchList) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitCheckout;

#[async_trait::async_trait]
impl Tool for GitCheckout {
    fn name(&self) -> &str {
        "git_checkout"
    }
    fn description(&self) -> &str {
        "Checkout a branch. Requires git write permission and confirmation on a dirty tree."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "branch": {"type": "string"},
                "confirm": {"type": "boolean"}
            },
            "required": ["branch"]
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::GitWrite
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let op = GitOp::Checkout {
            branch: args_str(args, "branch"),
            confirm: args_bool(args, "confirm"),
        };
        match engine(ctx).execute(op) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitAdd;

#[async_trait::async_trait]
impl Tool for GitAdd {
    fn name(&self) -> &str {
        "git_add"
    }
    fn description(&self) -> &str {
        "Stage repository paths. Requires git write permission."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {"paths": {"type": "array"}},
            "required": ["paths"]
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::GitWrite
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let paths = args["paths"]
            .as_array()
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect::<Vec<String>>()
            })
            .unwrap_or_default();
        match engine(ctx).execute(GitOp::Add { paths }) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitCommit;

#[async_trait::async_trait]
impl Tool for GitCommit {
    fn name(&self) -> &str {
        "git_commit"
    }
    fn description(&self) -> &str {
        "Commit staged changes. Requires git write permission."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"]
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::GitWrite
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        match engine(ctx).execute(GitOp::Commit {
            message: args_str(args, "message"),
        }) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitApply;

#[async_trait::async_trait]
impl Tool for GitApply {
    fn name(&self) -> &str {
        "git_apply"
    }
    fn description(&self) -> &str {
        "Apply a patch file inside the repository. Requires git write permission."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {"patch_path": {"type": "string"}},
            "required": ["patch_path"]
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::GitWrite
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let patch_path = ctx
            .repo_dir
            .join(args_str(args, "patch_path"))
            .display()
            .to_string();
        match engine(ctx).execute(GitOp::Apply { patch_path }) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitStash;

#[async_trait::async_trait]
impl Tool for GitStash {
    fn name(&self) -> &str {
        "git_stash"
    }
    fn description(&self) -> &str {
        "Stash working tree changes. Requires git write permission."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"]
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::GitWrite
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        match engine(ctx).execute(GitOp::Stash {
            message: args_str(args, "message"),
        }) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}

pub struct GitReset;

#[async_trait::async_trait]
impl Tool for GitReset {
    fn name(&self) -> &str {
        "git_reset"
    }
    fn description(&self) -> &str {
        "Reset repository to HEAD. Hard reset requires destructive git permission and confirmation."
    }
    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "hard": {"type": "boolean"},
                "confirm": {"type": "boolean"}
            }
        })
    }
    fn permission(&self) -> ToolPermission {
        ToolPermission::Destructive
    }
    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::GitWrite) {
            return denied(ToolPermission::GitWrite).with_duration(started);
        }
        if args_bool(args, "hard") && !ctx.policy.permits(ToolPermission::Destructive) {
            return denied(ToolPermission::Destructive).with_duration(started);
        }
        match engine(ctx).execute(GitOp::Reset {
            hard: args_bool(args, "hard"),
            confirm: args_bool(args, "confirm"),
        }) {
            Ok(outcome) => finish(outcome, started),
            Err(error) => ToolResult::fail(error.to_string()).with_duration(started),
        }
    }
}
