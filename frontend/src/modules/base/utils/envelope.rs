use serde_json::Value;

/// The payload of a successful answer: `data` when the body is the `{code, data, meta}` envelope,
/// otherwise the body as it is. This client runs against backends of both kinds.
pub fn unwrap_envelope(mut body: Value) -> Value {
    let enveloped = body.get("code").is_some_and(Value::is_string)
        && body.get("meta").is_some_and(Value::is_object)
        && body.get("data").is_some();
    if enveloped {
        body["data"].take()
    } else {
        body
    }
}
