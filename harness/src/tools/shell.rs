use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Instant;

use serde_json::json;
use tokio::io::AsyncReadExt;
use tokio::process::Command;
use tokio::sync::mpsc;
use tokio::time::{sleep, Duration};

use super::{validate, Tool, ToolContext, ToolPermission, ToolResult};

const MAX_OUTPUT: usize = 100_000;

/// Environment variables that contain secrets or internal harness auth and must
/// never leak to child commands executed by the coding agent.
pub(crate) const SCRUBBED_ENV_VARS: &[&str] = &[
    "AYA_ROUTER_API_KEY",
    "AYA_HARNESS_TOKEN",
    "AYA_HARNESS_CALLBACK_SECRET",
    "AYA_HARNESS_CALLBACK_SECRET_PREVIOUS",
    "AYA_SANDBOX_TOKEN",
    "API_KEY",
    "NINEROUTER_API_KEY",
];

pub(crate) fn is_catastrophic_command(command: &str) -> Option<&'static str> {
    let normalized = command
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_ascii_lowercase();
    for pattern in [
        "rm -rf /",
        "rm -fr /",
        "rm -rf /*",
        "rm -fr /*",
        "mkfs.",
        "mkfs ",
        "dd if=",
        ":(){ :|:& };:",
        "shutdown ",
        "reboot",
    ] {
        if normalized == pattern.trim() || normalized.contains(pattern) {
            return Some(pattern.trim());
        }
    }
    None
}

pub(crate) fn resolve_workdir(repo_dir: &Path, raw: Option<&str>) -> Result<PathBuf, String> {
    let base = repo_dir
        .canonicalize()
        .unwrap_or_else(|_| repo_dir.to_path_buf());
    let Some(rel) = raw.map(str::trim).filter(|s| !s.is_empty() && *s != ".") else {
        return Ok(base);
    };
    let path = Path::new(rel);
    if path.is_absolute() {
        return Err("workdir must be relative to the repository".into());
    }
    if path
        .components()
        .any(|component| matches!(component, Component::ParentDir))
    {
        return Err("workdir must not contain '..'".into());
    }
    let target = base.join(path);
    if !target.is_dir() {
        return Err(format!("workdir does not exist: {rel}"));
    }
    let canonical = target.canonicalize().unwrap_or(target);
    if !canonical.starts_with(&base) {
        return Err("workdir escapes the repository".into());
    }
    Ok(canonical)
}

pub(crate) fn build_shell_command(command_line: &str, cwd: &Path) -> Command {
    #[cfg(windows)]
    let mut cmd = {
        let mut command = Command::new("pwsh");
        command
            .arg("-NoLogo")
            .arg("-NoProfile")
            .arg("-Command")
            .arg(command_line);
        command
    };
    #[cfg(not(windows))]
    let mut cmd = {
        let mut command = Command::new("bash");
        command.arg("-lc").arg(command_line);
        command
    };

    cmd.current_dir(cwd);
    for key in SCRUBBED_ENV_VARS {
        cmd.env_remove(key);
    }
    cmd
}

pub(crate) async fn run_streaming_shell(
    command_line: &str,
    cwd: &Path,
    timeout_s: f64,
    cancelled: &Arc<AtomicBool>,
    output_tx: Option<&mpsc::UnboundedSender<(String, String)>>,
) -> Result<(i32, String, String), String> {
    let mut cmd = build_shell_command(command_line, cwd);
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.kill_on_drop(true);

    let mut child = cmd.spawn().map_err(|error| format!("spawn failed: {error}"))?;
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    let tx_out = output_tx.cloned();
    let out_task = tokio::spawn(async move {
        let mut collected = Vec::<u8>::new();
        let Some(mut reader) = stdout else {
            return String::new();
        };
        let mut buf = [0u8; 4096];
        loop {
            match reader.read(&mut buf).await {
                Ok(0) => break,
                Ok(n) => {
                    let text = String::from_utf8_lossy(&buf[..n]).to_string();
                    if let Some(tx) = &tx_out {
                        let _ = tx.send(("stdout".into(), text));
                    }
                    if collected.len() < MAX_OUTPUT {
                        let remain = MAX_OUTPUT - collected.len();
                        collected.extend_from_slice(&buf[..n.min(remain)]);
                    }
                }
                Err(_) => break,
            }
        }
        String::from_utf8_lossy(&collected).to_string()
    });

    let tx_err = output_tx.cloned();
    let err_task = tokio::spawn(async move {
        let mut collected = Vec::<u8>::new();
        let Some(mut reader) = stderr else {
            return String::new();
        };
        let mut buf = [0u8; 4096];
        loop {
            match reader.read(&mut buf).await {
                Ok(0) => break,
                Ok(n) => {
                    let text = String::from_utf8_lossy(&buf[..n]).to_string();
                    if let Some(tx) = &tx_err {
                        let _ = tx.send(("stderr".into(), text));
                    }
                    if collected.len() < MAX_OUTPUT {
                        let remain = MAX_OUTPUT - collected.len();
                        collected.extend_from_slice(&buf[..n.min(remain)]);
                    }
                }
                Err(_) => break,
            }
        }
        String::from_utf8_lossy(&collected).to_string()
    });

    let deadline = sleep(Duration::from_secs_f64(timeout_s));
    tokio::pin!(deadline);

    let status = loop {
        tokio::select! {
            res = child.wait() => {
                break res.map_err(|error| format!("wait failed: {error}"))?;
            }
            _ = &mut deadline => {
                let _ = child.kill().await;
                let _ = out_task.await;
                let _ = err_task.await;
                return Err(format!("command timed out after {timeout_s:.0}s"));
            }
            _ = sleep(Duration::from_millis(25)) => {
                if cancelled.load(Ordering::Relaxed) {
                    let _ = child.kill().await;
                    let _ = out_task.await;
                    let _ = err_task.await;
                    return Err("command cancelled".into());
                }
            }
        }
    };

    let stdout_str = out_task.await.unwrap_or_default();
    let stderr_str = err_task.await.unwrap_or_default();
    Ok((status.code().unwrap_or(-1), stdout_str, stderr_str))
}

pub struct ShellExec;

#[async_trait::async_trait]
impl Tool for ShellExec {
    fn name(&self) -> &str {
        "shell_exec"
    }

    fn description(&self) -> &str {
        "Execute a non-interactive shell command (bash) inside the repository. Supports pipes, &&, redirections, tests, builds, and scripts. Secrets are scrubbed from the child environment."
    }

    fn schema(&self) -> serde_json::Value {
        json!({
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command line to run"},
                "workdir": {"type": "string", "description": "Optional relative directory inside the repository"},
                "timeout_s": {"type": "number", "description": "Timeout in seconds (1-300, default 60)"}
            },
            "required": ["command"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Shell
    }

    async fn execute(&self, ctx: &ToolContext, args: &serde_json::Value) -> ToolResult {
        let started = Instant::now();
        if let Err(error) = ctx.cancel_check() {
            return ToolResult::fail(error.to_string()).with_duration(started);
        }
        if !ctx.policy.permits(ToolPermission::Shell) {
            return ToolResult::fail("permission denied: shell is disabled by policy")
                .with_duration(started);
        }
        if let Err(error) = validate(&self.schema(), args) {
            return ToolResult::fail(error).with_duration(started);
        }
        let command_line = args["command"].as_str().unwrap_or("").trim().to_string();
        if command_line.is_empty() {
            return ToolResult::fail("command is required").with_duration(started);
        }
        if let Some(pattern) = is_catastrophic_command(&command_line) {
            return ToolResult::fail(format!(
                "command refused: matches dangerous system pattern '{pattern}'"
            ))
            .with_duration(started);
        }
        let cwd = match resolve_workdir(&ctx.repo_dir, args["workdir"].as_str()) {
            Ok(cwd) => cwd,
            Err(error) => return ToolResult::fail(error).with_duration(started),
        };
        let timeout_s = args["timeout_s"].as_f64().unwrap_or(60.0).clamp(1.0, 300.0);

        let (code, stdout, stderr) = match run_streaming_shell(
            &command_line,
            &cwd,
            timeout_s,
            &ctx.cancelled,
            ctx.output_tx.as_ref(),
        )
        .await
        {
            Ok(res) => res,
            Err(err) => return ToolResult::fail(err).with_duration(started),
        };

        let mut text = stdout.trim_end().to_string();
        if !stderr.trim().is_empty() {
            if !text.is_empty() {
                text.push_str("\n[stderr]\n");
            } else {
                text.push_str("[stderr]\n");
            }
            text.push_str(stderr.trim_end());
        }
        let text: String = text.chars().take(MAX_OUTPUT).collect();
        if code == 0 {
            ToolResult::ok(text).with_duration(started)
        } else {
            ToolResult {
                ok: false,
                output: text,
                error: Some(format!("command exited with {code}")),
                duration_ms: 0,
            }
            .with_duration(started)
        }
    }
}
