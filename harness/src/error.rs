use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::json;

#[derive(Debug)]
pub enum HarnessError {
    NotFound(String),
    BadRequest(String),
    Conflict(String),
    Unauthorized(String),
    Permission(String),
    Execution(String),
    Timeout(String),
    Cancelled(String),
    Internal(String),
    NotImplemented(String),
}

impl std::fmt::Display for HarnessError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::NotFound(msg) => write!(f, "not found: {msg}"),
            Self::BadRequest(msg) => write!(f, "bad request: {msg}"),
            Self::Conflict(msg) => write!(f, "conflict: {msg}"),
            Self::Unauthorized(msg) => write!(f, "unauthorized: {msg}"),
            Self::Permission(msg) => write!(f, "permission denied: {msg}"),
            Self::Execution(msg) => write!(f, "execution failed: {msg}"),
            Self::Timeout(msg) => write!(f, "timeout: {msg}"),
            Self::Cancelled(msg) => write!(f, "cancelled: {msg}"),
            Self::Internal(msg) => write!(f, "internal: {msg}"),
            Self::NotImplemented(msg) => write!(f, "not implemented: {msg}"),
        }
    }
}

impl std::error::Error for HarnessError {}

impl IntoResponse for HarnessError {
    fn into_response(self) -> Response {
        let (status, message) = match self {
            Self::NotFound(msg) => (StatusCode::NOT_FOUND, msg),
            Self::BadRequest(msg) => (StatusCode::BAD_REQUEST, msg),
            Self::Conflict(msg) => (StatusCode::CONFLICT, msg),
            Self::Unauthorized(msg) => (StatusCode::UNAUTHORIZED, msg),
            Self::Permission(msg) => (StatusCode::FORBIDDEN, msg),
            Self::Execution(msg) => (StatusCode::BAD_REQUEST, msg),
            Self::Timeout(msg) => (StatusCode::REQUEST_TIMEOUT, msg),
            Self::Cancelled(msg) => (StatusCode::BAD_REQUEST, msg),
            Self::Internal(msg) => {
                tracing::error!("harness internal error: {msg}");
                (StatusCode::INTERNAL_SERVER_ERROR, "internal error".into())
            }
            Self::NotImplemented(msg) => (StatusCode::NOT_IMPLEMENTED, msg),
        };
        (status, Json(json!({"error": message}))).into_response()
    }
}
