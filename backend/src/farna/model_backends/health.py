from __future__ import annotations

import re
from typing import Literal

HealthReasonCode = Literal[
    "invalid_credentials",
    "rate_limited",
    "model_not_found",
    "unreachable",
    "timeout",
    "unknown",
]

_CREDENTIAL_CODE_PATTERN = re.compile(r"\b(?:401|403)\b")

_CREDENTIAL_MARKERS = (
    "invalid_api_key",
    "invalid api key",
    "incorrect_api_key",
    "incorrect api key",
    "authentication",
    "unauthorized",
    "credential",
    "api key not valid",
    "valid api key",
    "api key is invalid",
)

_RATE_LIMIT_CODE_PATTERN = re.compile(r"\b429\b")

_RATE_LIMIT_MARKERS = (
    "rate_limit",
    "rate limit",
    "rate-limit",
    "quota",
    "too many requests",
)

_MODEL_MARKERS = (
    "model_not_found",
    "model not found",
    "no such model",
    "unknown model",
    "not found in the provider",
)

_TIMEOUT_MARKERS = ("timed out", "timeout")

_UNREACHABLE_MARKERS = (
    "connection",
    "unreachable",
    "name resolution",
    "all connection attempts failed",
    "failed to establish",
    "network is unreachable",
    "connection refused",
)


def _classify_health_text(text: str) -> HealthReasonCode | None:
    if any(marker in text for marker in _MODEL_MARKERS):
        return "model_not_found"
    if re.search(r"\bmodel\b", text) and "does not exist" in text:
        return "model_not_found"
    if _RATE_LIMIT_CODE_PATTERN.search(text) or any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return "rate_limited"
    if _CREDENTIAL_CODE_PATTERN.search(text) or any(marker in text for marker in _CREDENTIAL_MARKERS):
        return "invalid_credentials"
    return None


def _classify_health_status(status_code: int) -> HealthReasonCode | None:
    if status_code in (401, 403):
        return "invalid_credentials"
    if status_code == 404:
        return "unreachable"
    if status_code == 429:
        return "rate_limited"
    if status_code >= 500:
        return "unreachable"
    return None


def _classify_health_transport_text(text: str) -> HealthReasonCode:
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return "timeout"
    if any(marker in text for marker in _UNREACHABLE_MARKERS):
        return "unreachable"
    return "unknown"


def classify_health_failure(
    detail: str | None,
    *,
    status_code: int | None = None,
    error_kind: str | None = None,
) -> HealthReasonCode:
    if error_kind == "timeout":
        return "timeout"
    if error_kind == "connection":
        return "unreachable"
    text = (detail or "").lower()
    text_reason = _classify_health_text(text)
    if text_reason is not None:
        return text_reason
    if status_code is not None:
        status_reason = _classify_health_status(status_code)
        if status_reason is not None:
            return status_reason
    return _classify_health_transport_text(text)
