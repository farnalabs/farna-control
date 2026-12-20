"""Observation capture contract (OBS-01).

The package exposes the closed allowlist schema and validator for Beta
observation capture. Only metadata and configuration classes are permitted;
raw reasoning, memory and private runtime state are rejected at capture.
"""

from farna.capture.contract import (
    CAPTURE_CLASSES,
    CAPTURE_SCHEMA_VERSION,
    FORBIDDEN_FIELD_CATEGORIES,
    CaptureError,
    CaptureForbiddenFieldError,
    CaptureValidationError,
    UnknownCaptureClassError,
    capture_allowlist_schema,
    validate_capture_payload,
)

__all__ = [
    "CAPTURE_CLASSES",
    "CAPTURE_SCHEMA_VERSION",
    "FORBIDDEN_FIELD_CATEGORIES",
    "CaptureError",
    "CaptureForbiddenFieldError",
    "CaptureValidationError",
    "UnknownCaptureClassError",
    "capture_allowlist_schema",
    "validate_capture_payload",
]
