use std::fs;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::time::timeout;

use super::shell::build_shell_command;
use super::{validate, Tool, ToolContext, ToolPermission, ToolResult};

const MAX_OUTPUT: usize = 60_000;

pub struct SandboxTool;

#[async_trait::async_trait]
impl Tool for SandboxTool {
    fn name(&self) -> &str {
        "sandbox"
    }

    fn description(&self) -> &str {
        "Run commands or manage temporary files inside the isolated sandbox environment (separate from /repo, with no secrets). Actions: exec, list, read, write, delete."
    }

    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "One of: exec, list, read, write, delete"
                },
                "command": {"type": "string", "description": "Shell command for action=exec"},
                "path": {"type": "string", "description": "Relative path inside sandbox for list/read/write/delete"},
                "content": {"type": "string", "description": "UTF-8 file content for action=write"},
                "timeout_s": {"type": "number", "description": "Timeout in seconds for exec (1-120, default 30)"}
            },
            "required": ["action"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Sandbox
    }

    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::Sandbox) {
            return ToolResult::fail("permission denied: sandbox is disabled by policy")
                .with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }

        let action = args["action"].as_str().unwrap_or("").trim().to_ascii_lowercase();
        if !matches!(action.as_str(), "exec" | "list" | "read" | "write" | "delete") {
            return ToolResult::fail(format!(
                "unknown sandbox action '{action}' (expected exec|list|read|write|delete)"
            ))
            .with_duration(started);
        }

        if !ctx.sandbox_url.trim().is_empty() {
            return execute_remote(ctx, &action, args)
                .await
                .with_duration(started);
        }

        execute_local(ctx, &action, args)
            .await
            .with_duration(started)
    }
}

async fn execute_remote(ctx: &ToolContext, action: &str, args: &Value) -> ToolResult {
    let url = format!("{}/action", ctx.sandbox_url.trim_end_matches('/'));
    let timeout_s = args["timeout_s"].as_f64().unwrap_or(30.0).clamp(1.0, 120.0);
    let mut payload_args = serde_json::Map::new();
    for key in ["command", "path", "content"] {
        if let Some(val) = args.get(key).filter(|v| !v.is_null()) {
            payload_args.insert(key.into(), val.clone());
        }
    }
    if action == "exec" {
        payload_args.insert("timeout".into(), json!(timeout_s));
    }

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs_f64(timeout_s + 5.0))
        .build()
    {
        Ok(c) => c,
        Err(error) => return ToolResult::fail(format!("sandbox client: {error}")),
    };
    let mut req = client.post(url).json(&json!({
        "action": action,
        "arguments": payload_args,
    }));
    if !ctx.sandbox_token.trim().is_empty() {
        req = req.bearer_auth(ctx.sandbox_token.trim());
    }
    let response = match req.send().await {
        Ok(res) => res,
        Err(error) => return ToolResult::fail(format!("sandbox request failed: {error}")),
    };
    let status = response.status();
    let body: Value = match response.json().await {
        Ok(val) => val,
        Err(error) => return ToolResult::fail(format!("sandbox invalid JSON: {error}")),
    };
    if !status.is_success() {
        let err = body["error"]
            .as_str()
            .unwrap_or("sandbox HTTP error")
            .to_string();
        return ToolResult::fail(err);
    }
    if let Some(entries) = body.get("entries") {
        return ToolResult::ok(serde_json::to_string_pretty(entries).unwrap_or_default());
    }
    if let Some(content) = body.get("content").and_then(|v| v.as_str()) {
        return ToolResult::ok(content.chars().take(MAX_OUTPUT).collect::<String>());
    }
    if let Some(message) = body.get("message").and_then(|v| v.as_str()) {
        return ToolResult::ok(message);
    }
    if action == "exec" {
        let stdout = body["stdout"].as_str().unwrap_or("");
        let stderr = body["stderr"].as_str().unwrap_or("");
        let exit_code = body["exit_code"].as_i64().unwrap_or(0);
        let mut out = stdout.trim_end().to_string();
        if !stderr.trim().is_empty() {
            if !out.is_empty() {
                out.push_str("\n[stderr]\n");
            }
            out.push_str(stderr.trim_end());
        }
        let out: String = out.chars().take(MAX_OUTPUT).collect();
        if exit_code == 0 {
            return ToolResult::ok(out);
        }
        return ToolResult {
            ok: false,
            output: out,
            error: Some(format!("sandbox command exited with {exit_code}")),
            duration_ms: 0,
        };
    }
    ToolResult::ok(body.to_string())
}

fn local_sandbox_root(ctx: &ToolContext) -> Result<PathBuf, String> {
    let root = ctx.data_dir.join("sandbox");
    fs::create_dir_all(&root).map_err(|e| format!("create sandbox dir: {e}"))?;
    Ok(root.canonicalize().unwrap_or(root))
}

fn resolve_local(root: &Path, raw: &str) -> Result<PathBuf, String> {
    let rel = raw.trim();
    if rel.is_empty() || rel == "." || rel == "./" {
        return Ok(root.to_path_buf());
    }
    let path = Path::new(rel);
    if path.is_absolute() {
        return Err("sandbox path must be relative".into());
    }
    if path
        .components()
        .any(|c| matches!(c, Component::ParentDir))
    {
        return Err("sandbox path must not contain '..'".into());
    }
    let target = root.join(path);
    if !target.starts_with(root) {
        return Err("path escapes sandbox".into());
    }
    Ok(target)
}

async fn execute_local(ctx: &ToolContext, action: &str, args: &Value) -> ToolResult {
    let root = match local_sandbox_root(ctx) {
        Ok(r) => r,
        Err(error) => return ToolResult::fail(error),
    };

    match action {
        "list" => {
            let rel = args["path"].as_str().unwrap_or("");
            let target = match resolve_local(&root, rel) {
                Ok(p) => p,
                Err(e) => return ToolResult::fail(e),
            };
            if !target.exists() {
                return ToolResult::fail("path not found");
            }
            let mut entries = Vec::new();
            if target.is_file() {
                entries.push(target.file_name().unwrap_or_default().to_string_lossy().to_string());
            } else if let Ok(rd) = fs::read_dir(&target) {
                for entry in rd.flatten().take(200) {
                    entries.push(entry.file_name().to_string_lossy().to_string());
                }
                entries.sort();
            }
            ToolResult::ok(entries.join("\n"))
        }
        "read" => {
            let rel = args["path"].as_str().unwrap_or("");
            if rel.trim().is_empty() {
                return ToolResult::fail("path is required");
            }
            let target = match resolve_local(&root, rel) {
                Ok(p) => p,
                Err(e) => return ToolResult::fail(e),
            };
            match fs::read_to_string(&target) {
                Ok(s) => ToolResult::ok(s.chars().take(MAX_OUTPUT).collect::<String>()),
                Err(e) => ToolResult::fail(format!("read failed: {e}")),
            }
        }
        "write" => {
            let rel = args["path"].as_str().unwrap_or("");
            if rel.trim().is_empty() {
                return ToolResult::fail("path is required");
            }
            let target = match resolve_local(&root, rel) {
                Ok(p) => p,
                Err(e) => return ToolResult::fail(e),
            };
            if let Some(parent) = target.parent() {
                if let Err(e) = fs::create_dir_all(parent) {
                    return ToolResult::fail(format!("mkdir failed: {e}"));
                }
            }
            let content = args["content"].as_str().unwrap_or("");
            match fs::write(&target, content) {
                Ok(()) => ToolResult::ok(format!("wrote {} bytes to sandbox/{rel}", content.len())),
                Err(e) => ToolResult::fail(format!("write failed: {e}")),
            }
        }
        "delete" => {
            let rel = args["path"].as_str().unwrap_or("");
            if rel.trim().is_empty() {
                return ToolResult::fail("path is required");
            }
            let target = match resolve_local(&root, rel) {
                Ok(p) => p,
                Err(e) => return ToolResult::fail(e),
            };
            if !target.is_file() {
                return ToolResult::fail("not a file");
            }
            match fs::remove_file(&target) {
                Ok(()) => ToolResult::ok(format!("deleted sandbox/{rel}")),
                Err(e) => ToolResult::fail(format!("delete failed: {e}")),
            }
        }
        "exec" => {
            let command_line = args["command"].as_str().unwrap_or("").trim();
            if command_line.is_empty() {
                return ToolResult::fail("command is required");
            }
            let timeout_s = args["timeout_s"].as_f64().unwrap_or(30.0).clamp(1.0, 120.0);
            let output = timeout(
                Duration::from_secs_f64(timeout_s),
                build_shell_command(command_line, &root).output(),
            )
            .await;
            let output = match output {
                Ok(Ok(o)) => o,
                Ok(Err(e)) => return ToolResult::fail(format!("sandbox spawn failed: {e}")),
                Err(_) => return ToolResult::fail(format!("sandbox timed out after {timeout_s:.0}s")),
            };
            let stdout = String::from_utf8_lossy(&output.stdout);
            let stderr = String::from_utf8_lossy(&output.stderr);
            let mut text = stdout.trim_end().to_string();
            if !stderr.trim().is_empty() {
                if !text.is_empty() {
                    text.push_str("\n[stderr]\n");
                }
                text.push_str(stderr.trim_end());
            }
            let text: String = text.chars().take(MAX_OUTPUT).collect();
            if output.status.success() {
                ToolResult::ok(text)
            } else {
                ToolResult {
                    ok: false,
                    output: text,
                    error: Some(format!("sandbox exited with {}", output.status.code().unwrap_or(-1))),
                    duration_ms: 0,
                }
            }
        }
        _ => ToolResult::fail("unsupported sandbox action"),
    }
}
