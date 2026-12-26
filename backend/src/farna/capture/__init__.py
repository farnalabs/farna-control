"""Observation capture contract (OBS-01/OBS-02/OBS-03).

The package exposes the closed allowlist schema and validator for Beta
observation capture plus the redaction-before-write boundary and scrub-failure
tombstone. Only metadata and configuration classes are permitted; raw
reasoning, memory and private runtime state are rejected at capture.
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
from farna.capture.redaction import (
    CAPTURE_TOMBSTONE_REASON,
    CaptureScrubError,
    capture_tombstone_payload,
    scrub_capture_payload,
)

__all__ = [
    "CAPTURE_CLASSES",
    "CAPTURE_SCHEMA_VERSION",
    "CAPTURE_TOMBSTONE_REASON",
    "FORBIDDEN_FIELD_CATEGORIES",
    "CaptureError",
    "CaptureForbiddenFieldError",
    "CaptureScrubError",
    "CaptureValidationError",
    "UnknownCaptureClassError",
    "capture_allowlist_schema",
    "capture_tombstone_payload",
    "scrub_capture_payload",
    "validate_capture_payload",
]
