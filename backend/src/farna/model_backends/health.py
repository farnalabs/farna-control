"""Classify a model-backend health-check failure into a stable reason code.

The provider's health check returns a human-readable detail (already redacted
before it reaches this module). The onboarding model step needs a machine-
branchable result to show specific, recoverable copy (invalid credentials,
rate limit, missing model, unreachable provider) instead of parsing the
provider's wording client-side. This is the one classifier for that mapping.

Classification reads the detail text because the existing save-time health
helper projects ``HealthResult`` to ``(status, detail)``; the provider's error
body and exception message carry the status (``401``, ``429``, ``404``,
``timed out``, connection failure) for every supported backend.
"""

from __future__ import annotations

from typing import Literal

HealthReasonCode = Literal[
    "invalid_credentials",
    "rate_limited",
    "model_not_found",
    "unreachable",
    "timeout",
    "unknown",
]

_CREDENTIAL_MARKERS = (
    "401",
    "403",
    "invalid_api_key",
    "invalid api key",
    "incorrect_api_key",
    "incorrect api key",
    "authentication",
    "unauthorized",
    "credential",
)

_RATE_LIMIT_MARKERS = (
    "429",
    "rate_limit",
    "rate limit",
    "rate-limit",
    "quota",
    "too many requests",
)

_MODEL_MARKERS = (
    "404",
    "model_not_found",
    "model not found",
    "no such model",
    "unknown model",
    "does not exist",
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


def classify_health_failure(detail: str | None) -> HealthReasonCode:
    """Map a redacted provider failure detail to a stable reason code.

    Markers are checked in specificity order: credentials, rate limit, missing
    model, timeout, then connectivity. An unrecognised failure returns
    ``"unknown"`` so the caller still surfaces the failure instead of assuming
    the backend is healthy.
    """
    text = (detail or "").lower()
    if any(marker in text for marker in _CREDENTIAL_MARKERS):
        return "invalid_credentials"
    if any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return "rate_limited"
    if any(marker in text for marker in _MODEL_MARKERS):
        return "model_not_found"
    if any(marker in text for marker in _TIMEOUT_MARKERS):
        return "timeout"
    if any(marker in text for marker in _UNREACHABLE_MARKERS):
        return "unreachable"
    return "unknown"
