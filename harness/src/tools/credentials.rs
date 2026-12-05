//! Stage 7 — credential bridge.
//!
//! The harness never stores secrets. This tool asks the main Aya process to
//! either list credential *references* or perform an HTTP request with a named
//! secret injected server-side. Raw values never enter the transcript, the
//! audit log or the harness filesystem: Aya strips them from proxied responses
//! before returning anything.
//!
//! Requests are HMAC-signed with the same `timestamp.nonce.body` scheme as the
//! permission callback, so the bridge works without storing a password in the
//! harness container.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use async_trait::async_trait;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::permission::sign_callback;
use crate::tools::{Tool, ToolContext, ToolPermission, ToolResult};

pub struct CredentialsTool;

#[async_trait]
impl Tool for CredentialsTool {
    fn name(&self) -> &str {
        "credentials"
    }

    fn description(&self) -> &str {
        "Work with owner credentials without ever seeing them. `action: \"list\"` \
         returns credential references (name/kind/source, never the value). \
         `action: \"proxy\"` asks Aya to call an HTTP API with a credential injected \
         into a header (or query) server-side. Use this instead of asking the user \
         to paste secrets into chat."
    }

    fn schema(&self) -> Value {
        json!({
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "\"list\" or \"proxy\""
                },
                "credential": {
                    "type": "string",
                    "description": "Credential reference id from action=\"list\""
                },
                "method": {
                    "type": "string",
                    "description": "HTTP method for proxy (default GET)"
                },
                "url": {
                    "type": "string",
                    "description": "Absolute http(s) URL for proxy"
                },
                "headers": {
                    "type": "object",
                    "description": "Extra request headers (never put secrets here)"
                },
                "body": {
                    "type": "string",
                    "description": "Optional raw request body"
                },
                "json_body": {
                    "type": "object",
                    "description": "Optional JSON request body"
                },
                "header_name": {
                    "type": "string",
                    "description": "Header that receives the credential (default Authorization)"
                },
                "prefix": {
                    "type": "string",
                    "description": "Value prefix, e.g. \"Bearer \" (default empty)"
                },
                "query_param": {
                    "type": "string",
                    "description": "Inject the credential as this query parameter instead of a header"
                }
            },
            "required": ["action"]
        })
    }

    fn permission(&self) -> ToolPermission {
        ToolPermission::Credentials
    }

    async fn execute(&self, ctx: &ToolContext, args: &Value) -> ToolResult {
        let started = std::time::Instant::now();
        let action = args["action"].as_str().unwrap_or("").trim();
        if action != "list" && action != "proxy" {
            return ToolResult::fail("action must be \"list\" or \"proxy\"").with_duration(started);
        }
        let secret = std::env::var("AYA_HARNESS_CALLBACK_SECRET")
            .unwrap_or_default()
            .trim()
            .to_string();
        let previous = std::env::var("AYA_HARNESS_CALLBACK_SECRET_PREVIOUS")
            .unwrap_or_default();
        if secret.is_empty() && previous.is_empty() {
            return ToolResult::fail(
                "credentials bridge is disabled: AYA_HARNESS_CALLBACK_SECRET is empty. \
                 Ask the owner to configure it in Aya and the harness.",
            )
            .with_duration(started);
        }
        let aya_url = std::env::var("AYA_HARNESS_AYA_URL")
            .unwrap_or_else(|_| "http://aya:8081".to_string())
            .trim_end_matches('/')
            .to_string();
        let endpoint = format!("{aya_url}/v1/harness/credentials");

        let mut payload = json!({
            "action": action,
            "run_id": ctx.run_id,
        });
        for key in [
            "credential",
            "method",
            "url",
            "headers",
            "body",
            "json_body",
            "header_name",
            "prefix",
            "query_param",
        ] {
            if let Some(value) = args.get(key) {
                if !value.is_null() {
                    payload[key] = value.clone();
                }
            }
        }
        let body = match serde_json::to_string(&payload) {
            Ok(body) => body,
            Err(error) => {
                return ToolResult::fail(format!("encode request: {error}")).with_duration(started)
            }
        };
        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
        let nonce = Uuid::new_v4().simple().to_string();
        let signature = sign_callback(&secret, &previous, timestamp, &nonce, &body);

        let client = match reqwest::Client::builder()
            .timeout(Duration::from_secs(60))
            .build()
        {
            Ok(client) => client,
            Err(error) => {
                return ToolResult::fail(format!("http client: {error}")).with_duration(started)
            }
        };
        let response = match client
            .post(&endpoint)
            .header("content-type", "application/json")
            .header("x-harness-timestamp", timestamp.to_string())
            .header("x-harness-nonce", nonce)
            .header("x-harness-signature", signature)
            .header("x-harness-capability", "credentials")
            .body(body)
            .send()
            .await
        {
            Ok(response) => response,
            Err(error) => {
                return ToolResult::fail(format!("credentials bridge unreachable: {error}"))
                    .with_duration(started)
            }
        };
        let status = response.status();
        let text = match response.text().await {
            Ok(text) => text,
            Err(error) => {
                return ToolResult::fail(format!("read bridge response: {error}"))
                    .with_duration(started)
            }
        };
        if !status.is_success() {
            return ToolResult::fail(format!(
                "credentials bridge returned HTTP {}: {}",
                status.as_u16(),
                text.chars().take(600).collect::<String>()
            ))
            .with_duration(started);
        }
        let value: Value = match serde_json::from_str(&text) {
            Ok(value) => value,
            Err(error) => {
                return ToolResult::fail(format!(
                    "invalid bridge response ({error}): {}",
                    text.chars().take(300).collect::<String>()
                ))
                .with_duration(started)
            }
        };
        if action == "list" {
            let mut out = String::from("Available credentials (values stay in Aya):\n");
            if let Some(items) = value.get("credentials").and_then(Value::as_array) {
                if items.is_empty() {
                    out.push_str("(none discovered)\n");
                }
                for item in items {
                    out.push_str(&format!(
                        "- `{}` — {} ({}, {})\n",
                        item["id"].as_str().unwrap_or("?"),
                        item["label"].as_str().unwrap_or(""),
                        item["kind"].as_str().unwrap_or(""),
                        item["source"].as_str().unwrap_or("")
                    ));
                }
            }
            return ToolResult::ok(out).with_duration(started);
        }

        let status_code = value["status"].as_u64().unwrap_or(0);
        let body_text = value["body"].as_str().unwrap_or("");
        let mut out = format!("HTTP {status_code}\n");
        if let Some(headers) = value.get("headers").and_then(Value::as_object) {
            for (key, header) in headers {
                if let Some(header) = header.as_str() {
                    out.push_str(&format!("{key}: {header}\n"));
                }
            }
        }
        out.push('\n');
        out.push_str(&body_text.chars().take(120_000).collect::<String>());
        if value["truncated"].as_bool() == Some(true) {
            out.push_str("\n[response truncated]");
        }
        ToolResult::ok(out).with_duration(started)
    }
}
