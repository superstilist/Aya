use std::io::{BufRead, BufReader};
use std::time::Duration;

use reqwest::blocking::Client;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::config::AppConfig;

#[derive(Clone, Debug, Default, Deserialize)]
pub struct HarnessRun {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub task: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub updated_at: u64,
    #[serde(default)]
    pub result: Option<Value>,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct HarnessMessage {
    #[serde(default)]
    pub role: String,
    #[serde(default)]
    pub content: String,
    #[serde(default)]
    pub created_at: u64,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct HarnessToolCall {
    #[serde(default)]
    pub tool: String,
    #[serde(default)]
    pub status: String,
    #[serde(default)]
    pub duration_ms: Option<f64>,
    #[serde(default)]
    pub args: Value,
    #[serde(default)]
    pub result: String,
    #[serde(default)]
    pub error: String,
}

#[derive(Clone, Debug, Default)]
pub struct HarnessSnapshot {
    pub online: bool,
    pub repo_path: String,
    pub branch: String,
    pub runs: Vec<HarnessRun>,
    pub diff_files: Vec<(String, String)>,
    pub diff_text: String,
}

#[derive(Clone, Debug, Default)]
pub struct HarnessRunDetail {
    pub run: HarnessRun,
    pub messages: Vec<HarnessMessage>,
    pub tool_calls: Vec<HarnessToolCall>,
}

fn client(timeout_secs: u64) -> Result<Client, String> {
    Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .build()
        .map_err(|e| e.to_string())
}

fn apply_auth(
    builder: reqwest::blocking::RequestBuilder,
    cfg: &AppConfig,
) -> reqwest::blocking::RequestBuilder {
    if cfg.api_key.is_empty() {
        builder
    } else {
        builder.bearer_auth(&cfg.api_key)
    }
}

pub fn fetch_snapshot(cfg: &AppConfig) -> HarnessSnapshot {
    let Ok(c) = client(5) else {
        return HarnessSnapshot::default();
    };
    let runs_resp = apply_auth(c.get(format!("{}/api/runs", cfg.harness_url)), cfg).send();
    let Ok(resp) = runs_resp else {
        return HarnessSnapshot::default();
    };
    if !resp.status().is_success() {
        return HarnessSnapshot::default();
    }
    let runs_val: Value = resp.json().unwrap_or(Value::Null);
    let runs: Vec<HarnessRun> =
        serde_json::from_value(runs_val["runs"].clone()).unwrap_or_default();

    let mut repo_path = String::new();
    if let Ok(r) = apply_auth(c.get(format!("{}/api/repo", cfg.harness_url)), cfg).send() {
        if let Ok(v) = r.json::<Value>() {
            repo_path = v["path"].as_str().unwrap_or("").to_string();
        }
    }

    let mut branch = String::new();
    if let Ok(r) = apply_auth(c.get(format!("{}/api/git/branch", cfg.harness_url)), cfg).send() {
        if let Ok(v) = r.json::<Value>() {
            branch = v["stdout"]
                .as_str()
                .or_else(|| v["branch"].as_str())
                .unwrap_or("")
                .trim()
                .to_string();
        }
    }

    let mut diff_files = Vec::new();
    if let Ok(r) = apply_auth(c.get(format!("{}/api/git/status", cfg.harness_url)), cfg).send() {
        if let Ok(v) = r.json::<Value>() {
            for line in v["stdout"].as_str().unwrap_or("").lines() {
                if line.trim().is_empty() || line.starts_with("## ") {
                    continue;
                }
                let status = line.get(0..2).unwrap_or("M").trim().to_string();
                let raw_path = line.get(3..).unwrap_or("").trim();
                let clean = raw_path
                    .split(" -> ")
                    .last()
                    .unwrap_or(raw_path)
                    .to_string();
                if !clean.is_empty() {
                    diff_files.push((if status.is_empty() { "M".into() } else { status }, clean));
                }
            }
        }
    }

    let mut diff_text = String::new();
    if let Ok(r) = apply_auth(c.get(format!("{}/api/git/diff", cfg.harness_url)), cfg).send() {
        if let Ok(v) = r.json::<Value>() {
            diff_text = v["stdout"].as_str().unwrap_or("").to_string();
        }
    }

    HarnessSnapshot {
        online: true,
        repo_path,
        branch,
        runs,
        diff_files,
        diff_text,
    }
}

pub fn fetch_run_detail(cfg: &AppConfig, run_id: &str) -> Result<HarnessRunDetail, String> {
    let c = client(8)?;
    let run_val: Value = apply_auth(c.get(format!("{}/api/runs/{run_id}", cfg.harness_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?
        .json()
        .map_err(|e| e.to_string())?;
    let run: HarnessRun = serde_json::from_value(run_val).map_err(|e| e.to_string())?;

    let msgs_val: Value = apply_auth(
        c.get(format!("{}/api/runs/{run_id}/messages", cfg.harness_url)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?
    .json()
    .map_err(|e| e.to_string())?;
    let messages: Vec<HarnessMessage> =
        serde_json::from_value(msgs_val["messages"].clone()).unwrap_or_default();

    let tools_val: Value = apply_auth(
        c.get(format!("{}/api/runs/{run_id}/tool_calls", cfg.harness_url)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?
    .json()
    .map_err(|e| e.to_string())?;
    let tool_calls: Vec<HarnessToolCall> =
        serde_json::from_value(tools_val["tool_calls"].clone()).unwrap_or_default();

    Ok(HarnessRunDetail {
        run,
        messages,
        tool_calls,
    })
}

pub fn start_or_follow_run(
    cfg: &AppConfig,
    existing_run_id: Option<&str>,
    task: &str,
    mode_idx: i32,
    perm_idx: i32,
) -> Result<String, String> {
    let c = client(20)?;
    let mode = if mode_idx == 1 { "orchestrator" } else { "executor" };
    let (permission_mode, policy) = match perm_idx {
        1 => (
            "user",
            json!({ "allow_write": false, "allow_shell": false, "allow_git_write": false }),
        ),
        2 => (
            "user",
            json!({ "allow_write": true, "allow_shell": true, "allow_git_write": true }),
        ),
        3 => (
            "aya",
            json!({ "allow_write": true, "allow_shell": false, "allow_git_write": false }),
        ),
        _ => (
            "user",
            json!({ "allow_write": true, "allow_shell": false, "allow_git_write": false }),
        ),
    };

    if let Some(run_id) = existing_run_id {
        let resp = apply_auth(
            c.post(format!("{}/api/runs/{run_id}/messages", cfg.harness_url))
                .json(&json!({
                    "content": task,
                    "policy": policy,
                    "permission_mode": permission_mode,
                })),
            cfg,
        )
        .send()
        .map_err(|e| e.to_string())?;
        if !resp.status().is_success() {
            return Err(format!("HTTP {}", resp.status()));
        }
        return Ok(run_id.to_string());
    }

    let created: Value = apply_auth(
        c.post(format!("{}/api/runs", cfg.harness_url))
            .json(&json!({
                "task": task,
                "metadata": { "source": "desktop_slint", "permission_mode": permission_mode, "policy": policy }
            })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?
    .json()
    .map_err(|e| e.to_string())?;
    let run_id = created["run_id"]
        .as_str()
        .ok_or_else(|| "Missing run_id from harness".to_string())?
        .to_string();

    let started = apply_auth(
        c.post(format!("{}/api/runs/{run_id}/start", cfg.harness_url))
            .json(&json!({
                "mode": mode,
                "max_steps": 0,
                "timeout_s": 1800,
                "permission_mode": permission_mode,
                "policy": policy,
            })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    if !started.status().is_success() {
        return Err(format!("Start failed: HTTP {}", started.status()));
    }
    Ok(run_id)
}

pub fn break_run(cfg: &AppConfig, run_id: &str, mode: &str) -> Result<(), String> {
    let c = client(10)?;
    let resp = apply_auth(
        c.post(format!("{}/api/runs/{run_id}/break", cfg.harness_url))
            .json(&json!({ "mode": mode })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("HTTP {}", resp.status()));
    }
    Ok(())
}

pub fn git_accept(cfg: &AppConfig, path: Option<&str>) -> Result<(), String> {
    let c = client(15)?;
    let body = match path {
        Some(p) => json!({ "path": p }),
        None => json!({}),
    };
    let resp = apply_auth(
        c.post(format!("{}/api/git/accept", cfg.harness_url)).json(&body),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("HTTP {}", resp.status()));
    }
    Ok(())
}

pub fn git_reject(cfg: &AppConfig, path: &str) -> Result<(), String> {
    let c = client(15)?;
    let resp = apply_auth(
        c.post(format!("{}/api/git/reject", cfg.harness_url))
            .json(&json!({ "path": path })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    if !resp.status().is_success() {
        return Err(format!("HTTP {}", resp.status()));
    }
    Ok(())
}

pub fn search_files(cfg: &AppConfig, query: &str) -> Result<Vec<String>, String> {
    let c = client(10)?;
    let val: Value = apply_auth(
        c.get(format!("{}/api/files", cfg.harness_url))
            .query(&[("q", query), ("limit", "60")]),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?
    .json()
    .map_err(|e| e.to_string())?;
    Ok(val["files"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default())
}

pub fn read_file(cfg: &AppConfig, path: &str) -> Result<String, String> {
    let c = client(10)?;
    let val: Value = apply_auth(
        c.get(format!("{}/api/file", cfg.harness_url))
            .query(&[("path", path)]),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?
    .json()
    .map_err(|e| e.to_string())?;
    if val["binary"].as_bool().unwrap_or(false) {
        return Ok("(binary file preview not supported)".to_string());
    }
    Ok(val["content"].as_str().unwrap_or("").to_string())
}

pub fn exec_terminal(cfg: &AppConfig, command: &str, workdir: &str) -> Result<String, String> {
    let c = client(120)?;
    let mut body = json!({ "command": command, "target": "repo" });
    if !workdir.trim().is_empty() {
        body["workdir"] = json!(workdir.trim());
    }
    let resp = apply_auth(
        c.post(format!("{}/api/terminal/exec", cfg.harness_url)).json(&body),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(resp);
    let mut line = String::new();
    let mut out = format!("$ {command}\n");
    loop {
        line.clear();
        let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        let t = line.trim();
        let payload = t.strip_prefix("data:").map(str::trim).unwrap_or(t);
        if payload.is_empty() {
            continue;
        }
        if let Ok(v) = serde_json::from_str::<Value>(payload) {
            match v["type"].as_str().unwrap_or("") {
                "stdout" | "stderr" => {
                    if let Some(d) = v["data"].as_str() {
                        out.push_str(d);
                    }
                }
                "exit" => {
                    out.push_str(&format!(
                        "\n[exit {} · {}ms]\n",
                        v["code"].as_i64().unwrap_or(0),
                        v["duration_ms"].as_u64().unwrap_or(0)
                    ));
                }
                _ => {}
            }
        }
    }
    Ok(out)
}
