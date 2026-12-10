use std::fmt;

use serde_json::Value;

/// An HTTP failure. `status` is 0 when the request never reached the API.
#[derive(Debug, Clone, PartialEq)]
pub struct ApiError {
    pub message: String,
    pub status: u16,
    /// What went wrong, for code to branch on (`USER_EMAIL_TAKEN`). `None` from a backend that
    /// sends only a message.
    pub code: Option<String>,
    /// The server's log lines carry it, so it is what to quote in a bug report.
    pub request_id: Option<String>,
}

impl ApiError {
    pub fn new(message: impl Into<String>, status: u16) -> Self {
        Self { message: message.into(), status, code: None, request_id: None }
    }

    /// From the body of a failed answer.
    pub fn from_body(body: &Value, status: u16, fallback: &str) -> Self {
        let text = |value: &Value| value.as_str().map(str::to_string);
        Self {
            code: text(&body["code"]),
            request_id: text(&body["meta"]["request_id"]),
            ..Self::new(format_api_error(body, fallback), status)
        }
    }

    pub fn is_unauthorized(&self) -> bool {
        self.status == 401
    }
}

impl fmt::Display for ApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ApiError {}

/// The message of a failure: `meta.message` of the envelope, else `{"detail": "..."}` or
/// FastAPI's `{"detail": [{"msg": ...}]}`; anything else is `fallback`.
pub fn format_api_error(body: &Value, fallback: &str) -> String {
    if let Some(message) = body["meta"]["message"].as_str() {
        return message.to_string();
    }
    match body.get("detail") {
        Some(Value::String(detail)) => detail.clone(),
        Some(Value::Array(items)) if !items.is_empty() => items
            .iter()
            .map(|item| match item.get("msg") {
                Some(Value::String(msg)) => msg.clone(),
                Some(other) => other.to_string(),
                None => match item {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                },
            })
            .collect::<Vec<_>>()
            .join(", "),
        _ => fallback.to_string(),
    }
}
