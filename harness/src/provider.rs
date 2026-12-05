use std::collections::{HashMap, VecDeque};
use std::sync::Mutex;

use async_trait::async_trait;
use serde_json::{json, Value};

use crate::error::HarnessError;
use crate::router_client::RouterClient;

#[derive(Debug, Clone, serde::Serialize)]
pub struct ChatRequest {
    pub model: String,
    pub messages: Vec<Value>,
    pub temperature: f64,
    pub max_tokens: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tools: Option<Vec<Value>>,
}

#[derive(Debug, Clone, Default)]
pub struct Usage {
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
}

#[derive(Debug, Clone)]
pub struct ModelToolCall {
    pub id: Option<String>,
    pub name: String,
    pub arguments: Value,
}

#[derive(Debug, Clone)]
pub struct ChatResponse {
    pub content: String,
    pub tool_calls: Vec<ModelToolCall>,
    pub usage: Usage,
}

#[async_trait]
pub trait Provider: Send + Sync {
    async fn complete(&self, request: ChatRequest) -> Result<ChatResponse, HarnessError>;
}

/// OpenAI-compatible provider through the shared 9Router endpoint.
pub struct RouterProvider {
    router: RouterClient,
}

impl RouterProvider {
    pub fn new(router: RouterClient) -> Self {
        Self { router }
    }
}

#[async_trait]
impl Provider for RouterProvider {
    async fn complete(&self, request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        let mut body = json!({
            "model": request.model,
            "messages": request.messages,
            "temperature": request.temperature,
            "stream": false,
        });
        if let Some(max_tokens) = request.max_tokens {
            body["max_tokens"] = json!(max_tokens);
        }
        if let Some(tools) = request.tools.filter(|list| !list.is_empty()) {
            body["tools"] = json!(tools);
            body["tool_choice"] = json!("auto");
        }
        let response = self
            .router
            .chat(body)
            .await
            .map_err(HarnessError::Execution)?;
        let message = response["choices"][0]["message"].clone();
        let content = message["content"].as_str().unwrap_or("").to_string();
        let mut tool_calls = Vec::new();
        if let Some(calls) = message["tool_calls"].as_array() {
            for call in calls {
                let id = call["id"]
                    .as_str()
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(ToOwned::to_owned);
                let name = call["function"]["name"].as_str().unwrap_or("").to_string();
                let arguments = match call["function"]["arguments"].as_str() {
                    Some(raw) => serde_json::from_str(raw).unwrap_or(Value::Null),
                    None => call["function"]["arguments"].clone(),
                };
                if !name.is_empty() {
                    tool_calls.push(ModelToolCall { id, name, arguments });
                }
            }
        }
        let usage = response["usage"].clone();
        Ok(ChatResponse {
            content,
            tool_calls,
            usage: Usage {
                prompt_tokens: usage["prompt_tokens"].as_u64().unwrap_or(0),
                completion_tokens: usage["completion_tokens"].as_u64().unwrap_or(0),
            },
        })
    }
}

/// Scripted provider for executor/orchestrator tests; never a live model.
/// `new` shares one queue across every request; `by_model` keeps an
/// independent queue per model so parallel agents stay deterministic.
pub struct MockProvider {
    queue: Mutex<MockQueue>,
    requests: Mutex<Vec<ChatRequest>>,
}

enum MockQueue {
    Shared(VecDeque<ChatResponse>),
    ByModel(HashMap<String, VecDeque<ChatResponse>>),
}

impl MockProvider {
    pub fn new(responses: Vec<ChatResponse>) -> Self {
        Self {
            queue: Mutex::new(MockQueue::Shared(responses.into())),
            requests: Mutex::new(Vec::new()),
        }
    }

    pub fn by_model(models: HashMap<String, Vec<ChatResponse>>) -> Self {
        Self {
            queue: Mutex::new(MockQueue::ByModel(
                models.into_iter().map(|(key, value)| (key, value.into())).collect(),
            )),
            requests: Mutex::new(Vec::new()),
        }
    }

    pub fn requests(&self) -> Vec<ChatRequest> {
        self.requests.lock().unwrap().clone()
    }
}

#[async_trait]
impl Provider for MockProvider {
    async fn complete(&self, request: ChatRequest) -> Result<ChatResponse, HarnessError> {
        self.requests.lock().unwrap().push(request.clone());
        let mut queue = self.queue.lock().unwrap();
        let popped = match &mut *queue {
            MockQueue::Shared(responses) => responses.pop_front(),
            MockQueue::ByModel(responses) => responses
                .get_mut(&request.model)
                .and_then(|model_queue| model_queue.pop_front()),
        };
        popped.ok_or_else(|| {
            HarnessError::Execution(format!(
                "mock provider exhausted for model {}",
                request.model
            ))
        })
    }
}
