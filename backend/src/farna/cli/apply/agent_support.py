"""Pure validation and normalisation helpers for apply-managed Farna Agents entities."""

from __future__ import annotations

import hashlib
from typing import Any

from farna.core.agent_composition import (
    MAX_FILE_BYTES,
    AgentCompositionError,
    assert_no_literal_secret,
    validate_agent_file_path,
)
from farna.db.runner_binding_constraints import BindingValidationError, validate_target_env_var


def normalise_agent_file_content(content: Any, path: str) -> str:
    """Validate and LF-normalise one agent version file body (same rules as the server)."""
    if not isinstance(content, str):
        msg = f"file {path} content must be a string"
        raise ValueError(msg)
    if content.startswith("\ufeff"):
        msg = f"file {path} content must not start with a UTF-8 BOM"
        raise ValueError(msg)
    if "\x00" in content:
        msg = f"file {path} content must not contain a NUL character"
        raise ValueError(msg)
    normalised = content.replace("\r\n", "\n").replace("\r", "\n")
    try:
        encoded = normalised.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"file {path} content must be valid UTF-8 text"
        raise ValueError(msg) from exc
    if len(encoded) > MAX_FILE_BYTES:
        msg = f"file {path} content exceeds the size cap"
        raise ValueError(msg)
    if not normalised.strip():
        msg = f"file {path} content must not be empty"
        raise ValueError(msg)
    try:
        assert_no_literal_secret(normalised, subject=f"file {path}")
    except AgentCompositionError as exc:
        raise ValueError(f"{exc.code}: {exc.detail}") from None
    return normalised


def normalise_agent_file_path(path: Any) -> str:
    """Validate one agent version file path, converting the core error to ValueError."""
    try:
        return validate_agent_file_path(path)
    except AgentCompositionError as exc:
        raise ValueError(f"{exc.code}: {exc.detail}") from None


def file_sha256(content: str) -> str:
    """Return the lower-case SHA-256 hex digest of UTF-8 file content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def validate_secret_env_var(value: str) -> str:
    """Validate and canonicalise a secret-reference target environment variable."""
    try:
        return validate_target_env_var(value)
    except BindingValidationError as exc:
        raise ValueError(str(exc)) from None
