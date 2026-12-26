from __future__ import annotations

import pytest

from farna.model_backends.health import classify_health_failure


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("401 Incorrect API key provided", "invalid_credentials"),
        ('{"error": {"code": "invalid_api_key"}}', "invalid_credentials"),
        ("API key not valid. Please pass a valid API key", "invalid_credentials"),
        ("403 Quota exceeded for this project", "rate_limited"),
        ("Error code: 403 - forbidden", "invalid_credentials"),
        ("429 rate limit exceeded", "rate_limited"),
        ("rate_limit_exceeded: too many requests", "rate_limited"),
        ("404 model not found", "model_not_found"),
        ("The model `gpt-5` does not exist", "model_not_found"),
        ("Health check timed out", "timeout"),
        ("All connection attempts failed", "unreachable"),
        ("Connection refused", "unreachable"),
        (
            "This model's maximum context length is 8192 tokens. You requested 4032 tokens.",
            "unknown",
        ),
        ("This model's maximum context length is 205401 tokens.", "unknown"),
        ("4290 tokens exceeds the model limit", "unknown"),
        ("Invalid payload (request id req_abc401)", "unknown"),
        ("HTTP 401 Unauthorized", "invalid_credentials"),
        ("status 429: slow down", "rate_limited"),
        ("boom", "unknown"),
    ],
    ids=[
        "401-detail",
        "invalid-api-key-json",
        "google-invalid-api-key-400",
        "403-quota-exceeded",
        "403-forbidden",
        "429-rate-limit",
        "rate-limit-exceeded",
        "404-model-not-found",
        "model-does-not-exist",
        "timed-out",
        "all-connections-failed",
        "connection-refused",
        "context-length-4032-tokens",
        "context-length-205401-tokens",
        "rate-limit-4290-tokens",
        "request-id-contains-401",
        "http-401-unauthorized",
        "status-429-detail",
        "unknown-detail",
    ],
)
def test_classify_health_failure_maps_detail_to_reason_code(detail: str, expected: str) -> None:
    assert classify_health_failure(detail) == expected


def test_classify_health_failure_treats_missing_detail_as_unknown() -> None:
    assert classify_health_failure(None) == "unknown"
    assert classify_health_failure("") == "unknown"


def test_classify_health_failure_prefers_structured_status_code() -> None:
    assert classify_health_failure("", status_code=401) == "invalid_credentials"
    assert classify_health_failure("", status_code=403) == "invalid_credentials"
    assert classify_health_failure("", status_code=404) == "unreachable"
    assert classify_health_failure("", status_code=429) == "rate_limited"
    assert classify_health_failure("", status_code=503) == "unreachable"
    assert classify_health_failure("model not found", status_code=400) == "model_not_found"
    assert classify_health_failure("model not found", status_code=404) == "model_not_found"
    assert classify_health_failure("404 Not Found", status_code=404) == "unreachable"
    assert classify_health_failure("endpoint does not exist", status_code=404) == "unreachable"
    assert classify_health_failure("The /models endpoint does not exist", status_code=404) == "unreachable"
    assert classify_health_failure("GET /v1/models does not exist", status_code=404) == "unreachable"
    assert classify_health_failure("Configured model 'x' was not found in the provider's model list", status_code=404) == "model_not_found"


def test_classify_health_failure_keeps_numeric_token_counts_out_of_classification() -> None:
    detail = "This model's maximum context length is 8192 tokens. You requested 4032 tokens."
    assert classify_health_failure(detail, status_code=400) == "unknown"
    assert classify_health_failure(detail, status_code=401) == "invalid_credentials"
    assert classify_health_failure("4290 tokens exceeds the model limit", status_code=429) == "rate_limited"


def test_classify_health_failure_prefers_transport_error_kind() -> None:
    assert classify_health_failure("", error_kind="timeout") == "timeout"
    assert classify_health_failure("", error_kind="connection") == "unreachable"
