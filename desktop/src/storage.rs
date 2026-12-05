use std::env;
use std::fs;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};

use crate::config::AppConfig;
use crate::theme::now_unix;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ChatMessage {
    pub role: String,
    pub content: String,
    #[serde(default)]
    pub timestamp: u64,
    #[serde(default)]
    pub model: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ChatSession {
    pub id: String,
    pub title: String,
    pub context_id: String,
    #[serde(default)]
    pub model: String,
    #[serde(default)]
    pub created_at: u64,
    #[serde(default)]
    pub updated_at: u64,
    #[serde(default)]
    pub messages: Vec<ChatMessage>,
}

impl ChatSession {
    pub fn new(seq: u64) -> Self {
        let ts = now_unix();
        let id = format!("{ts}-{seq}");
        Self {
            context_id: format!("desktop:{id}"),
            id,
            title: "New chat".to_string(),
            model: String::new(),
            created_at: ts,
            updated_at: ts,
            messages: Vec::new(),
        }
    }

    pub fn update_title_from_first_message(&mut self) {
        if self.title != "New chat" {
            return;
        }
        if let Some(first) = self.messages.iter().find(|m| m.role == "user") {
            let line = first.content.lines().next().unwrap_or("").trim();
            if !line.is_empty() {
                let clipped: String = line.chars().take(42).collect();
                self.title = if line.chars().count() > 42 {
                    format!("{clipped}…")
                } else {
                    clipped
                };
            }
        }
    }

    pub fn export_markdown(&self) -> String {
        let mut out = format!("# {}\n\n", self.title);
        for msg in &self.messages {
            let speaker = if msg.role == "user" {
                "You".to_string()
            } else if msg.model.is_empty() {
                "Aya".to_string()
            } else {
                format!("Aya ({})", msg.model)
            };
            out.push_str(&format!("### {speaker}\n\n{}\n\n", msg.content.trim()));
        }
        out
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PersistedState {
    pub sessions: Vec<ChatSession>,
    pub active_id: String,
    pub api_url: String,
    pub stream: bool,
    #[serde(default)]
    pub next_seq: u64,
    #[serde(default)]
    pub harness_url: String,
}

impl Default for PersistedState {
    fn default() -> Self {
        let first = ChatSession::new(1);
        let active_id = first.id.clone();
        let cfg = AppConfig::load();
        Self {
            sessions: vec![first],
            active_id,
            api_url: cfg.api_url,
            stream: false,
            next_seq: 2,
            harness_url: cfg.harness_url,
        }
    }
}

pub fn state_file_path() -> PathBuf {
    let base = env::var_os("APPDATA")
        .map(PathBuf::from)
        .or_else(|| env::var_os("XDG_CONFIG_HOME").map(PathBuf::from))
        .or_else(|| env::var_os("HOME").map(|h| PathBuf::from(h).join(".config")))
        .unwrap_or_else(|| PathBuf::from("."));
    base.join("aya-desktop").join("state.json")
}

pub fn load_state(cfg: &mut AppConfig) -> PersistedState {
    let path = state_file_path();
    if let Ok(raw) = fs::read_to_string(&path) {
        if let Ok(mut parsed) = serde_json::from_str::<PersistedState>(&raw) {
            if parsed.sessions.is_empty() {
                let s = ChatSession::new(1);
                parsed.active_id = s.id.clone();
                parsed.sessions.push(s);
                parsed.next_seq = parsed.next_seq.max(2);
            }
            if !parsed.api_url.trim().is_empty() {
                cfg.api_url = parsed.api_url.trim().trim_end_matches('/').to_string();
            }
            if !parsed.harness_url.trim().is_empty() {
                cfg.harness_url = parsed.harness_url.trim().trim_end_matches('/').to_string();
            }
            cfg.stream = parsed.stream;
            return parsed;
        }
    }
    PersistedState {
        api_url: cfg.api_url.clone(),
        harness_url: cfg.harness_url.clone(),
        stream: cfg.stream,
        ..Default::default()
    }
}

pub fn save_state(state: &PersistedState, cfg: &AppConfig) {
    let mut copy = state.clone();
    copy.api_url = cfg.api_url.clone();
    copy.harness_url = cfg.harness_url.clone();
    copy.stream = cfg.stream;
    let path = state_file_path();
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(text) = serde_json::to_string_pretty(&copy) {
        let _ = fs::write(path, text);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_auto_titles_from_first_user_message() {
        let mut s = ChatSession::new(1);
        s.messages.push(ChatMessage {
            role: "user".into(),
            content: "Привіт Aya, перевір мій щоденник будь ласка!".into(),
            timestamp: 100,
            model: String::new(),
        });
        s.update_title_from_first_message();
        assert!(s.title.starts_with("Привіт Aya"));
        let md = s.export_markdown();
        assert!(md.contains("### You"));
        assert!(md.contains("Привіт Aya"));
    }
}
