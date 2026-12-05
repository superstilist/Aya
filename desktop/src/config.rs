use std::collections::HashMap;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct AppConfig {
    pub api_url: String,
    pub api_key: String,
    pub stream: bool,
    #[serde(default = "default_harness_url")]
    pub harness_url: String,
}

fn default_harness_url() -> String {
    "http://127.0.0.1:8091".to_string()
}

impl Default for AppConfig {
    fn default() -> Self {
        Self::load()
    }
}

impl AppConfig {
    pub fn load() -> Self {
        let dotenv = load_dotenv_map();

        let pick = |keys: &[&str]| -> String {
            for k in keys {
                if let Ok(v) = env::var(k) {
                    let t = v.trim().trim_matches('"').trim_matches('\'').to_string();
                    if !t.is_empty() {
                        return t;
                    }
                }
            }
            for k in keys {
                if let Some(v) = dotenv.get(*k) {
                    if !v.is_empty() {
                        return v.clone();
                    }
                }
            }
            String::new()
        };

        let mut api_url = pick(&["AYA_API_URL"]);
        if api_url.is_empty() {
            api_url = "http://127.0.0.1:8081".to_string();
        }
        api_url = api_url.trim_end_matches('/').to_string();

        let api_key = pick(&["AYA_API_KEY", "API_KEY", "NINEROUTER_API_KEY"]);
        let mut harness_url = pick(&["AYA_HARNESS_URL"]);
        if harness_url.is_empty() {
            harness_url = default_harness_url();
        }
        harness_url = harness_url.trim_end_matches('/').to_string();

        Self {
            api_url,
            api_key,
            stream: false,
            harness_url,
        }
    }
}

fn find_dotenv() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(cwd) = env::current_dir() {
        candidates.push(cwd);
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            candidates.push(dir.to_path_buf());
        }
    }
    for start in candidates {
        let mut cur: Option<&Path> = Some(start.as_path());
        for _ in 0..6 {
            let Some(dir) = cur else { break };
            let candidate = dir.join(".env");
            if candidate.is_file() {
                return Some(candidate);
            }
            cur = dir.parent();
        }
    }
    None
}

fn load_dotenv_map() -> HashMap<String, String> {
    let mut map = HashMap::new();
    let Some(path) = find_dotenv() else {
        return map;
    };
    let Ok(text) = fs::read_to_string(path) else {
        return map;
    };
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((k, v)) = line.split_once('=') else {
            continue;
        };
        let key = k.trim().to_string();
        let val = v.trim().trim_matches('"').trim_matches('\'').to_string();
        if !key.is_empty() {
            map.insert(key, val);
        }
    }
    map
}
