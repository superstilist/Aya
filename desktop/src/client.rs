use std::env;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use reqwest::blocking::{multipart, Client};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::config::AppConfig;
use crate::storage::ChatMessage;
use crate::theme::now_unix;

#[derive(Clone, Debug, Default)]
pub struct CoreStatus {
    pub online: bool,
    pub status: String,
    pub model: String,
    pub provider: String,
    pub uptime_seconds: u64,
    pub diary_ok: bool,
    pub vector_backend: String,
    pub voice_configured: bool,
    pub voice_endpoint: String,
    pub error: String,
    pub models: Vec<String>,
    pub info_json: String,
}

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct DiaryEntry {
    #[serde(default)]
    pub entry_id: String,
    #[serde(default)]
    pub text: String,
    #[serde(rename = "memoryType", default)]
    pub memory_type: String,
    #[serde(rename = "usageCount", default)]
    pub usage_count: u64,
    #[serde(default)]
    pub confidence: f64,
    #[serde(default)]
    pub score: f64,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct WorkingMemoryData {
    #[serde(default)]
    pub user_nickname: String,
    #[serde(default)]
    pub known_nicknames: Vec<String>,
    #[serde(default)]
    pub tasks: Vec<String>,
    #[serde(default)]
    pub current_goals: Vec<String>,
    #[serde(default)]
    pub user_location: String,
    #[serde(default)]
    pub recent_context: Vec<Value>,
    #[serde(default)]
    pub actions: Vec<Value>,
    #[serde(default)]
    pub last_updated: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct AyaStateData {
    #[serde(default)]
    pub emotional_state: Value,
    #[serde(default)]
    pub physical_state: Value,
    #[serde(default)]
    pub last_updated: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct GrantItem {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub tool: String,
    #[serde(default)]
    pub capability: String,
    #[serde(default)]
    pub scope: String,
    #[serde(default)]
    pub pattern: String,
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct PendingPermission {
    #[serde(default)]
    pub permission_id: String,
    #[serde(default)]
    pub run_id: String,
    #[serde(default)]
    pub tool: String,
    #[serde(default)]
    pub capability: String,
    #[serde(default)]
    pub reason: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct GraphNode {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub text: String,
    #[serde(rename = "type", default)]
    pub kind: String,
    #[serde(default)]
    pub x: f32,
    #[serde(default)]
    pub y: f32,
    #[serde(default)]
    pub z: f32,
    #[serde(default)]
    pub radius: Option<f32>,
}

#[derive(Clone, Debug, Default)]
pub struct GraphData {
    pub nodes: Vec<GraphNode>,
    pub edges: Vec<(usize, usize, f32)>,
}

fn http_client(timeout_secs: u64) -> Result<Client, String> {
    Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .build()
        .map_err(|e| format!("HTTP client init failed: {e}"))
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

fn parse_json_error(code: reqwest::StatusCode, val: &Value) -> String {
    val.get("error")
        .and_then(|v| v.as_str())
        .map(str::to_string)
        .unwrap_or_else(|| format!("HTTP {}", code.as_u16()))
}

pub fn fetch_status(cfg: &AppConfig) -> CoreStatus {
    let Ok(client) = http_client(6) else {
        return CoreStatus {
            error: "Failed to build HTTP client".into(),
            ..Default::default()
        };
    };

    let info_url = format!("{}/info", cfg.api_url);
    let resp = match apply_auth(client.get(&info_url), cfg).send() {
        Ok(r) => r,
        Err(e) => {
            return CoreStatus {
                online: false,
                status: "offline".into(),
                error: e.to_string(),
                ..Default::default()
            };
        }
    };

    if !resp.status().is_success() {
        return CoreStatus {
            online: false,
            status: format!("HTTP {}", resp.status().as_u16()),
            error: resp.text().unwrap_or_default(),
            ..Default::default()
        };
    }

    let info: Value = resp.json().unwrap_or(Value::Null);
    let mut models = Vec::new();
    if let Ok(mresp) = apply_auth(client.get(format!("{}/v1/models", cfg.api_url)), cfg).send() {
        if mresp.status().is_success() {
            if let Ok(mval) = mresp.json::<Value>() {
                if let Some(arr) = mval["data"].as_array() {
                    for item in arr {
                        if let Some(id) = item["id"].as_str() {
                            if !id.is_empty() && !models.contains(&id.to_string()) {
                                models.push(id.to_string());
                            }
                        }
                    }
                }
            }
        }
    }

    let mut voice_configured = false;
    let mut voice_endpoint = String::new();
    if let Ok(vresp) =
        apply_auth(client.get(format!("{}/v1/voice/status", cfg.api_url)), cfg).send()
    {
        if vresp.status().is_success() {
            if let Ok(vval) = vresp.json::<Value>() {
                voice_configured = vval["configured"].as_bool().unwrap_or(false);
                voice_endpoint = vval["endpoint"].as_str().unwrap_or("").to_string();
            }
        }
    }

    CoreStatus {
        online: true,
        status: info["status"].as_str().unwrap_or("ok").to_string(),
        model: info["inference"]["model"].as_str().unwrap_or("").to_string(),
        provider: info["inference"]["provider"]
            .as_str()
            .unwrap_or("9router")
            .to_string(),
        uptime_seconds: info["uptime_seconds"].as_u64().unwrap_or(0),
        diary_ok: info["components"]["diary"].as_bool().unwrap_or(false),
        vector_backend: info["components"]["vector_backend"]
            .as_str()
            .unwrap_or("")
            .to_string(),
        voice_configured,
        voice_endpoint,
        error: String::new(),
        models,
        info_json: serde_json::to_string_pretty(&info).unwrap_or_default(),
    }
}

pub fn send_chat(
    cfg: &AppConfig,
    context_id: &str,
    model: &str,
    messages: &[ChatMessage],
    cancel: &Arc<AtomicBool>,
    mut on_delta: impl FnMut(&str),
) -> Result<(String, String), String> {
    let client = http_client(180)?;
    let api_messages: Vec<Value> = messages
        .iter()
        .map(|m| json!({ "role": m.role, "content": m.content }))
        .collect();
    let payload = json!({
        "model": model,
        "messages": api_messages,
        "user": "desktop",
        "source": "desktop",
        "context_id": context_id,
        "stream": cfg.stream,
    });

    if !cfg.stream {
        let url = format!("{}/v1/chat/completions", cfg.api_url);
        let resp = apply_auth(client.post(&url).json(&payload), cfg)
            .send()
            .map_err(|e| format!("Request failed: {e}"))?;
        if cancel.load(Ordering::Relaxed) {
            return Err("Cancelled".into());
        }
        let code = resp.status();
        let body: Value = resp
            .json()
            .map_err(|e| format!("Invalid JSON response (HTTP {code}): {e}"))?;
        if !code.is_success() {
            return Err(parse_json_error(code, &body));
        }
        if let Some(err) = body.get("error").and_then(|v| v.as_str()) {
            return Err(err.to_string());
        }
        let used_model = body["model"].as_str().unwrap_or(model).to_string();
        let text = body["choices"][0]["message"]["content"]
            .as_str()
            .unwrap_or("")
            .trim()
            .to_string();
        let reply = if text.is_empty() {
            "(empty response)".to_string()
        } else {
            text
        };
        return Ok((reply, used_model));
    }

    let url = format!("{}/v1/chat/completions/stream", cfg.api_url);
    let resp = apply_auth(client.post(&url).json(&payload), cfg)
        .send()
        .map_err(|e| format!("Stream request failed: {e}"))?;
    let code = resp.status();
    if !code.is_success() {
        let raw = resp.text().unwrap_or_default();
        return Err(format!("HTTP {}: {raw}", code.as_u16()));
    }

    let mut reader = BufReader::new(resp);
    let mut line = String::new();
    let mut full = String::new();
    let mut used_model = model.to_string();
    loop {
        if cancel.load(Ordering::Relaxed) {
            break;
        }
        line.clear();
        let read = reader
            .read_line(&mut line)
            .map_err(|e| format!("Stream read failed: {e}"))?;
        if read == 0 {
            break;
        }
        let trimmed = line.trim();
        if !trimmed.starts_with("data:") {
            continue;
        }
        let data = trimmed[5..].trim();
        if data == "[DONE]" {
            break;
        }
        if let Ok(val) = serde_json::from_str::<Value>(data) {
            if let Some(m) = val["model"].as_str() {
                if !m.is_empty() {
                    used_model = m.to_string();
                }
            }
            if let Some(piece) = val["choices"][0]["delta"]["content"].as_str() {
                if !piece.is_empty() {
                    full.push_str(piece);
                    on_delta(piece);
                }
            }
        }
    }
    if cancel.load(Ordering::Relaxed) && full.trim().is_empty() {
        return Err("Cancelled".into());
    }
    let reply = if full.trim().is_empty() {
        "(empty response)".to_string()
    } else {
        full
    };
    Ok((reply, used_model))
}

pub fn fetch_pending_permissions(cfg: &AppConfig) -> Vec<PendingPermission> {
    if cfg.api_key.is_empty() {
        return Vec::new();
    }
    let Ok(client) = http_client(4) else {
        return Vec::new();
    };
    let url = format!("{}/v1/harness/permissions/pending", cfg.api_url);
    let Ok(resp) = apply_auth(client.get(&url), cfg).send() else {
        return Vec::new();
    };
    if !resp.status().is_success() {
        return Vec::new();
    }
    let val: Value = resp.json().unwrap_or(Value::Null);
    serde_json::from_value(val["permissions"].clone()).unwrap_or_default()
}

pub fn submit_permission_decision(
    cfg: &AppConfig,
    permission_id: &str,
    decision: &str,
    scope: &str,
) -> Result<(), String> {
    let client = http_client(10)?;
    let url = format!(
        "{}/v1/harness/permissions/{}/decision",
        cfg.api_url, permission_id
    );
    let resp = apply_auth(
        client
            .post(&url)
            .json(&json!({ "decision": decision, "scope": scope })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    if !code.is_success() {
        let val: Value = resp.json().unwrap_or(Value::Null);
        return Err(parse_json_error(code, &val));
    }
    Ok(())
}

pub fn fetch_grants(cfg: &AppConfig) -> Result<Vec<GrantItem>, String> {
    let client = http_client(10)?;
    let resp = apply_auth(client.get(format!("{}/v1/harness/grants", cfg.api_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    Ok(serde_json::from_value(val["grants"].clone()).unwrap_or_default())
}

pub fn fetch_diary(cfg: &AppConfig) -> Result<Vec<DiaryEntry>, String> {
    let client = http_client(15)?;
    let resp = apply_auth(client.get(format!("{}/memory/diary", cfg.api_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    Ok(serde_json::from_value(val["entries"].clone()).unwrap_or_default())
}

pub fn search_diary(cfg: &AppConfig, query: &str) -> Result<Vec<DiaryEntry>, String> {
    let client = http_client(20)?;
    let resp = apply_auth(
        client
            .get(format!("{}/memory/diary/search", cfg.api_url))
            .query(&[("q", query), ("top_k", "15")]),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    Ok(serde_json::from_value(val["results"].clone()).unwrap_or_default())
}

pub fn add_diary(
    cfg: &AppConfig,
    title: &str,
    text: &str,
    memory_type: &str,
) -> Result<String, String> {
    let client = http_client(30)?;
    let resp = apply_auth(
        client
            .post(format!("{}/memory/diary", cfg.api_url))
            .json(&json!({
                "title": title,
                "text": text,
                "memoryType": memory_type,
                "source": "desktop"
            })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    Ok(val["entry"]["entry_id"].as_str().unwrap_or("ok").to_string())
}

pub fn delete_diary(cfg: &AppConfig, entry_id: &str) -> Result<(), String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client.delete(format!("{}/memory/diary/{}", cfg.api_url, entry_id)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    if !code.is_success() {
        let val: Value = resp.json().unwrap_or(Value::Null);
        return Err(parse_json_error(code, &val));
    }
    Ok(())
}

pub fn ask_memory(cfg: &AppConfig, question: &str) -> Result<(String, Vec<String>), String> {
    let client = http_client(60)?;
    let resp = apply_auth(
        client
            .post(format!("{}/memory/ask", cfg.api_url))
            .json(&json!({ "question": question })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if let Some(err) = val.get("error").and_then(|v| v.as_str()) {
        return Err(err.to_string());
    }
    let answer = val["answer"].as_str().unwrap_or("No answer.").to_string();
    let sources = val["sources"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    Ok((answer, sources))
}

pub fn sleep_memory(cfg: &AppConfig) -> Result<String, String> {
    let client = http_client(90)?;
    let resp = apply_auth(
        client
            .post(format!("{}/memory/sleep", cfg.api_url))
            .json(&json!({})),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn wake_memory(cfg: &AppConfig) -> Result<String, String> {
    let client = http_client(30)?;
    let resp = apply_auth(
        client
            .post(format!("{}/memory/wake", cfg.api_url))
            .json(&json!({})),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn rebuild_vectors(cfg: &AppConfig) -> Result<String, String> {
    let client = http_client(120)?;
    let resp = apply_auth(
        client.post(format!("{}/memory/vector/rebuild", cfg.api_url)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn fetch_working_and_state(
    cfg: &AppConfig,
) -> Result<(WorkingMemoryData, AyaStateData), String> {
    let client = http_client(15)?;
    let w_resp = apply_auth(client.get(format!("{}/memory/working", cfg.api_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?;
    let wm: WorkingMemoryData = w_resp.json().map_err(|e| e.to_string())?;

    let s_resp = apply_auth(client.get(format!("{}/state", cfg.api_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?;
    let st: AyaStateData = s_resp.json().map_err(|e| e.to_string())?;
    Ok((wm, st))
}

pub fn save_working_memory(
    cfg: &AppConfig,
    user_nickname: &str,
    tasks: Vec<String>,
    goals: Vec<String>,
) -> Result<(), String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client
            .put(format!("{}/memory/working", cfg.api_url))
            .json(&json!({
                "user_nickname": user_nickname,
                "tasks": tasks,
                "current_goals": goals,
            })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    if !code.is_success() {
        let val: Value = resp.json().unwrap_or(Value::Null);
        return Err(parse_json_error(code, &val));
    }
    Ok(())
}

pub fn save_state(cfg: &AppConfig, emotional: Value, physical: Value) -> Result<(), String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client
            .put(format!("{}/state", cfg.api_url))
            .json(&json!({
                "emotional_state": emotional,
                "physical_state": physical,
            })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    if !code.is_success() {
        let val: Value = resp.json().unwrap_or(Value::Null);
        return Err(parse_json_error(code, &val));
    }
    Ok(())
}

pub fn fetch_graph(cfg: &AppConfig) -> Result<GraphData, String> {
    let client = http_client(15)?;
    let resp = apply_auth(client.get(format!("{}/3d/graph", cfg.api_url)), cfg)
        .send()
        .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    let nodes: Vec<GraphNode> =
        serde_json::from_value(val["nodes"].clone()).unwrap_or_default();
    let edges = val["edges"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|e| {
                    let items = e.as_array()?;
                    let a = items.first()?.as_u64()? as usize;
                    let b = items.get(1)?.as_u64()? as usize;
                    let s = items.get(2).and_then(|v| v.as_f64()).unwrap_or(0.3) as f32;
                    Some((a, b, s))
                })
                .collect()
        })
        .unwrap_or_default();
    Ok(GraphData { nodes, edges })
}

pub fn rebuild_graph(cfg: &AppConfig) -> Result<String, String> {
    let client = http_client(60)?;
    let resp = apply_auth(
        client.post(format!("{}/memory/graph/rebuild", cfg.api_url)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn fetch_instant_memory(cfg: &AppConfig, target: &str) -> Result<String, String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client
            .get(format!("{}/memory/instant", cfg.api_url))
            .query(&[("target", target), ("save", "0")]),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn clear_instant_memory(cfg: &AppConfig, target: &str) -> Result<String, String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client
            .delete(format!("{}/memory/instant", cfg.api_url))
            .query(&[("target", target)]),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn run_command(cfg: &AppConfig, command: &str) -> Result<String, String> {
    let client = http_client(180)?;
    let resp = apply_auth(
        client
            .post(format!("{}/dashboard/command", cfg.api_url))
            .json(&json!({ "command": command })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if let Some(err) = val.get("error").and_then(|v| v.as_str()) {
        return Err(err.to_string());
    }
    Ok(val["output"].as_str().unwrap_or("").to_string())
}

pub fn fetch_system_prompt(cfg: &AppConfig) -> Result<String, String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client.get(format!("{}/settings/system_prompt", cfg.api_url)),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    Ok(val["system_prompt"].as_str().unwrap_or("").to_string())
}

pub fn save_system_prompt(cfg: &AppConfig, prompt: &str) -> Result<String, String> {
    let client = http_client(15)?;
    let resp = apply_auth(
        client
            .put(format!("{}/settings/system_prompt", cfg.api_url))
            .json(&json!({ "system_prompt": prompt })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    let saved = val["saved_to_file"].as_bool().unwrap_or(false);
    Ok(if saved {
        "Saved to core.md".to_string()
    } else {
        "Updated in memory".to_string()
    })
}

pub fn voice_tts_save(cfg: &AppConfig, text: &str, voice: &str) -> Result<PathBuf, String> {
    let client = http_client(60)?;
    let resp = apply_auth(
        client
            .post(format!("{}/v1/voice/tts", cfg.api_url))
            .json(&json!({ "text": text, "voice": voice, "response_format": "mp3" })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    if !code.is_success() {
        let body = resp.text().unwrap_or_default();
        return Err(format!("HTTP {}: {body}", code.as_u16()));
    }
    let bytes = resp.bytes().map_err(|e| e.to_string())?;
    let out = env::temp_dir().join(format!("aya-tts-{}.mp3", now_unix()));
    fs::write(&out, &bytes).map_err(|e| e.to_string())?;
    open_with_os(&out);
    Ok(out)
}

pub fn voice_image(cfg: &AppConfig, prompt: &str) -> Result<String, String> {
    let client = http_client(120)?;
    let resp = apply_auth(
        client
            .post(format!("{}/v1/voice/image", cfg.api_url))
            .json(&json!({ "prompt": prompt })),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    if let Some(p) = val["path"].as_str() {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            open_with_os(&pb);
        }
    }
    Ok(serde_json::to_string_pretty(&val).unwrap_or_default())
}

pub fn voice_transcribe_file(cfg: &AppConfig, path: &str) -> Result<String, String> {
    let client = http_client(60)?;
    let p = Path::new(path);
    if !p.is_file() {
        return Err(format!("File not found: {path}"));
    }
    let form = multipart::Form::new()
        .file("file", p)
        .map_err(|e| e.to_string())?;
    let resp = apply_auth(
        client
            .post(format!("{}/v1/voice/transcribe", cfg.api_url))
            .multipart(form),
        cfg,
    )
    .send()
    .map_err(|e| e.to_string())?;
    let code = resp.status();
    let val: Value = resp.json().map_err(|e| e.to_string())?;
    if !code.is_success() {
        return Err(parse_json_error(code, &val));
    }
    Ok(val["text"]
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| serde_json::to_string_pretty(&val).unwrap_or_default()))
}

fn open_with_os(path: &Path) {
    #[cfg(target_os = "windows")]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/C", "start", "", &path.to_string_lossy()])
            .spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let _ = std::process::Command::new("xdg-open").arg(path).spawn();
    }
    #[cfg(target_os = "macos")]
    {
        let _ = std::process::Command::new("open").arg(path).spawn();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_diary_graph_and_permission_json() {
        let diary_val: Value = json!({
            "entries": [{"entry_id": "1", "text": "Привіт Aya", "memoryType": "fact", "usageCount": 3}]
        });
        let entries: Vec<DiaryEntry> =
            serde_json::from_value(diary_val["entries"].clone()).unwrap();
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].text, "Привіт Aya");

        let graph_val: Value = json!({
            "nodes": [{"id": "a", "label": "a", "text": "alpha", "type": "fact", "x": 1.0, "y": 0.0, "z": 0.5}],
            "edges": [[0, 0, 0.9]]
        });
        let nodes: Vec<GraphNode> = serde_json::from_value(graph_val["nodes"].clone()).unwrap();
        assert_eq!(nodes.len(), 1);
        assert_eq!(nodes[0].kind, "fact");

        let perm_val: Value = json!({
            "permissions": [{"permission_id": "p1", "tool": "shell_exec", "capability": "shell", "reason": "test"}]
        });
        let perms: Vec<PendingPermission> =
            serde_json::from_value(perm_val["permissions"].clone()).unwrap();
        assert_eq!(perms[0].permission_id, "p1");
    }
}
