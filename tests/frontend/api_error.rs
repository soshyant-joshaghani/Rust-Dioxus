//! Reading both response shapes: the `{code, data, meta}` envelope, and the older bare body with
//! `{"detail": ...}` errors (the contract's string form and FastAPI's list form).

use rust_dioxus_client::modules::base::utils::api_error::{format_api_error, ApiError};
use rust_dioxus_client::modules::base::utils::envelope::unwrap_envelope;
use serde_json::json;

#[test]
fn an_enveloped_success_gives_its_data() {
    let body = json!({ "code": "SUCCESS", "data": { "id": 1 }, "meta": { "status": 200 } });
    assert_eq!(unwrap_envelope(body), json!({ "id": 1 }));
}

#[test]
fn a_bare_success_is_left_alone() {
    let bodies = [
        json!({ "access_token": "t", "token_type": "bearer" }),
        json!({ "data": [], "count": 0 }),
        json!([1, 2]),
        json!(true),
    ];
    for body in bodies {
        assert_eq!(unwrap_envelope(body.clone()), body);
    }
}

#[test]
fn an_enveloped_failure_keeps_message_code_and_request_id() {
    let body = json!({
        "code": "AUTH_BAD_CREDENTIALS",
        "data": null,
        "meta": { "status": 400, "request_id": "abc", "message": "Incorrect email or password" }
    });
    let err = ApiError::from_body(&body, 400, "fallback");
    assert_eq!(err.message, "Incorrect email or password");
    assert_eq!(err.code.as_deref(), Some("AUTH_BAD_CREDENTIALS"));
    assert_eq!(err.request_id.as_deref(), Some("abc"));
}

#[test]
fn string_detail() {
    let body = json!({ "detail": "Incorrect email or password" });
    assert_eq!(format_api_error(&body, "fallback"), "Incorrect email or password");
    assert_eq!(ApiError::from_body(&body, 400, "fallback").code, None);
}

#[test]
fn list_detail_joins_messages() {
    let body = json!({ "detail": [{ "msg": "field required" }, { "msg": "too short" }] });
    assert_eq!(format_api_error(&body, "fallback"), "field required, too short");
}

#[test]
fn missing_or_unknown_detail_uses_fallback() {
    assert_eq!(format_api_error(&json!({}), "fallback"), "fallback");
    assert_eq!(format_api_error(&json!(null), "fallback"), "fallback");
    assert_eq!(format_api_error(&json!({ "detail": 42 }), "fallback"), "fallback");
}
