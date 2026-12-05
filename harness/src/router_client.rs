use std::time::Duration;

use serde_json::Value;

#[derive(Debug, Clone)]
pub struct RouterClient {
    client: reqwest::Client,
    endpoint: String,
    api_key: String,
    timeout: Duration,
}

impl RouterClient {
    pub fn new(endpoint: &str, api_key: &str, timeout_secs: u64) -> Self {
        Self {
            client: reqwest::Client::new(),
            endpoint: endpoint.trim().to_string(),
            api_key: api_key.trim().to_string(),
            timeout: Duration::from_secs(timeout_secs.max(1)),
        }
    }

    pub fn chat_url(&self) -> String {
        let base = self.endpoint.trim_end_matches('/');
        if base.ends_with("/chat/completions") {
            base.to_string()
        } else if base.ends_with("/v1") {
            format!("{base}/chat/completions")
        } else {
            format!("{base}/v1/chat/completions")
        }
    }

    fn base_url(&self) -> String {
        let base = self.endpoint.trim_end_matches('/');
        base.strip_suffix("/chat/completions")
            .unwrap_or(base)
            .to_string()
    }

    pub async fn chat(&self, body: Value) -> Result<Value, String> {
        let mut request = self
            .client
            .post(self.chat_url())
            .json(&body)
            .timeout(self.timeout);
        if !self.api_key.is_empty() {
            request = request.bearer_auth(&self.api_key);
        }
        let response = request.send().await.map_err(|error| error.to_string())?;
        let status = response.status();
        let text = response.text().await.map_err(|error| error.to_string())?;
        if !status.is_success() {
            return Err(format!(
                "router HTTP {status}: {}",
                text.chars().take(500).collect::<String>()
            ));
        }
        serde_json::from_str(&text).map_err(|error| error.to_string())
    }

    pub async fn models(&self) -> Result<Value, String> {
        let url = format!("{}/models", self.base_url());
        let mut request = self.client.get(url).timeout(self.timeout);
        if !self.api_key.is_empty() {
            request = request.bearer_auth(&self.api_key);
        }
        let response = request.send().await.map_err(|error| error.to_string())?;
        let status = response.status();
        let text = response.text().await.map_err(|error| error.to_string())?;
        if !status.is_success() {
            return Err(format!(
                "router HTTP {status}: {}",
                text.chars().take(500).collect::<String>()
            ));
        }
        serde_json::from_str(&text).map_err(|error| error.to_string())
    }
}
