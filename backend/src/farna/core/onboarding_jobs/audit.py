"""Immutable audit records for onboarding job safety events."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from farna.core.onboarding_jobs.contracts import JobKind
from farna.core.onboarding_jobs.untrusted import redact_secrets


class AuditContractError(ValueError):
    """Raised when an audit event violates the approved audit contract."""


class AuditEventType(StrEnum):
    AUTHENTICATED = "auth"
    CREDENTIAL_SCOPE = "credential_scope"
    WORKSPACE_DECISION = "workspace_decision"
    INPUT_HASHED = "input_hashed"
    TOOL_CALL = "tool_call"
    CHANGED_PATHS = "changed_paths"
    COMMIT_RECORDED = "commit_recorded"
    PR_RECORDED = "pr_recorded"
    REVIEW_RECORDED = "review_recorded"
    REFUSAL = "refusal"
    RECOVERY = "recovery"


ALLOWED_DETAIL_FIELDS = frozenset(
    {
        "credential_identity",
        "credential_scopes",
        "workspace_decision",
        "input_sha256",
        "prompt_sha256",
        "tool",
        "changed_paths",
        "commit_sha",
        "pr_id",
        "pr_url",
        "review_id",
        "review_url",
        "refusal_reason",
        "recovery_action",
        "branch",
        "target",
    }
)
REQUIRED_DETAIL_FIELDS: dict[AuditEventType, frozenset[str]] = {
    AuditEventType.AUTHENTICATED: frozenset({"credential_identity"}),
    AuditEventType.CREDENTIAL_SCOPE: frozenset({"credential_identity", "credential_scopes"}),
    AuditEventType.WORKSPACE_DECISION: frozenset({"workspace_decision"}),
    AuditEventType.INPUT_HASHED: frozenset({"input_sha256"}),
    AuditEventType.TOOL_CALL: frozenset({"tool"}),
    AuditEventType.CHANGED_PATHS: frozenset({"changed_paths"}),
    AuditEventType.COMMIT_RECORDED: frozenset({"commit_sha"}),
    AuditEventType.PR_RECORDED: frozenset({"pr_id", "pr_url"}),
    AuditEventType.REVIEW_RECORDED: frozenset({"review_id", "review_url"}),
    AuditEventType.REFUSAL: frozenset({"refusal_reason"}),
    AuditEventType.RECOVERY: frozenset({"recovery_action"}),
}
_PATH_CHAR = r"""[^\s"'<>()\[\]{},;]"""
_PATH_TAIL = rf"""{_PATH_CHAR}*(?:[ \t]+{_PATH_CHAR}+)*"""
_HOST_PATH = re.compile(
    rf"""(?:
        file://[^/\s"'<>][^\s"'<>]*
        |~[A-Za-z0-9._-]*[\\/]
        |(?i:\$env:)[A-Za-z_][A-Za-z0-9_]*[\\/]
        |\$[A-Za-z_][A-Za-z0-9_]*[\\/]
        |\$\{{[A-Za-z_][A-Za-z0-9_]*\}}[\\/]
        |%[A-Za-z_][A-Za-z0-9_]*%[\\/]
        |(?<![A-Za-z0-9_-])/(?:home|Users|root|etc|var|opt|tmp|srv|mnt|usr|media|Volumes|private|proc|dev|run|bin|sbin|lib|lib64|boot|sys|Library|System|Applications|app|workspace|code|repo)(?=/|\b)
        |(?<![A-Za-z0-9])[A-Za-z]:[\\/]Program[ ]Files(?:[ ]\(x86\))?[\\/]
        |(?<![A-Za-z0-9])[A-Za-z]:[\\/]
        |(?<![A-Za-z0-9])[A-Za-z]:(?:Users|Windows|Program[ ]Files|ProgramData)[\\/]
        |(?<![A-Za-z0-9_-])/cygdrive/[A-Za-z]/(?:Users|home|root|Windows|Program[ ]Files|workspace|app|tmp|etc|usr|var|opt|media|Volumes|private|proc|dev|run|bin|sbin|lib|lib64|boot|sys|Library|System|Applications|code|repo)(?=/|\b)
        |(?<![A-Za-z0-9_-])/[A-Za-z]/(?:Users|home|root|Windows|Program[ ]Files|workspace|app)(?=/|\b)
        |(?<![A-Za-z0-9\\])\\Program[ ]Files(?:[ ]\(x86\))?[\\/]
        |(?<![A-Za-z0-9\\])\\(?:Users|Windows|Program[ ]Files|ProgramData)(?=\\|$|\b)
        |(?<![A-Za-z0-9\\])\\\\[A-Za-z0-9._$-]+\\[A-Za-z0-9._$-]+
    ){_PATH_TAIL}""",
    re.VERBOSE,
)


@dataclass(frozen=True, slots=True)
class AuditEvent:
    event_type: AuditEventType
    job: JobKind
    details: tuple[tuple[str, Any], ...]
    occurred_at: datetime


def _scrub_string(value: str) -> str:
    return _HOST_PATH.sub("<host-path>", redact_secrets(value))


def _scrub_value(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, bool | int):
        return value
    if isinstance(value, set | frozenset):
        return tuple(sorted((_scrub_value(item) for item in value), key=lambda item: (type(item).__name__, str(item))))
    if isinstance(value, Sequence) and not isinstance(value, bytes):
        return tuple(_scrub_value(item) for item in value)
    raise AuditContractError(f"audit detail value must be a string, integer, boolean or sequence: {type(value).__name__}")


def build_audit_event(
    event_type: AuditEventType | str,
    *,
    job: JobKind | str,
    details: Mapping[str, Any],
    occurred_at: datetime | None = None,
) -> AuditEvent:
    """Build a validated, scrubbed and immutable audit event."""
    kind = AuditEventType(event_type)
    selected_job = JobKind(job)
    unknown = set(details) - ALLOWED_DETAIL_FIELDS
    if unknown:
        raise AuditContractError(f"audit fields outside the approved contract: {sorted(unknown, key=str)}")
    missing = REQUIRED_DETAIL_FIELDS[kind] - set(details)
    if missing:
        raise AuditContractError(f"audit event {kind.value} missing required fields: {sorted(missing)}")
    if kind is AuditEventType.CHANGED_PATHS:
        paths = details["changed_paths"]
        if isinstance(paths, str) or not isinstance(paths, Sequence):
            raise AuditContractError("changed_paths must be a sequence of repository-relative paths")
        for path in paths:
            if not isinstance(path, str):
                raise AuditContractError(f"changed path must be repository-relative: {path!r}")
            normalized = path.replace("\\", "/")
            if not normalized or normalized.startswith("/") or ".." in normalized.split("/") or ":" in normalized:
                raise AuditContractError(f"changed path must be repository-relative: {path!r}")
    frozen = tuple(sorted((key, _scrub_value(value)) for key, value in details.items()))
    timestamp = datetime.now(UTC) if occurred_at is None else occurred_at
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        raise AuditContractError("audit timestamp must be timezone-aware")
    return AuditEvent(event_type=kind, job=selected_job, details=frozen, occurred_at=timestamp)
