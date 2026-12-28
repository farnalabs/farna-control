"""Parse and validate an optional onboarding job declaration."""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from farna.core.onboarding_jobs.branch_safety import BranchSafetyError, assert_valid_ref_name
from farna.core.onboarding_jobs.contracts import (
    CredentialScopeError,
    JobKind,
    validate_credential_scopes,
)

ONBOARDING_JOB_CONFIG_KEY = "onboarding_job"
ONBOARDING_JOB_POLICY_ERROR_CODE = "ONBOARDING_JOB_POLICY_INVALID"
_DECLARATION_FIELDS = frozenset({"job", "credential_scopes", "default_branch", "changed_path_scope", "open_pr"})


class OnboardingJobPolicyError(ValueError):
    """Typed refusal for a malformed or over-scoped onboarding job policy."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(f"{reason}: {message}")


@dataclass(frozen=True, slots=True)
class OnboardingJobPolicy:
    """The validated onboarding job contract declared by a pipeline config."""

    job: JobKind
    credential_scopes: frozenset[str]
    default_branch: str
    changed_path_scope: tuple[str, ...]
    open_pr: bool


def _relative_prefix(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OnboardingJobPolicyError("invalid_path_scope", "changed_path_scope entries must be non-empty strings")
    raw = value.strip().replace("\\", "/")
    normalized = posixpath.normpath(raw)
    if normalized in (".", "..") or normalized.startswith(("/", "../", "~")) or ":" in normalized:
        raise OnboardingJobPolicyError("invalid_path_scope", f"changed path scope must be repository-relative: {value!r}")
    return normalized


def _parse_declaration(declaration: Mapping[str, Any]) -> OnboardingJobPolicy:
    unknown = set(declaration) - _DECLARATION_FIELDS
    if unknown:
        raise OnboardingJobPolicyError("invalid_fields", f"unknown onboarding job fields: {sorted(unknown, key=str)}")
    raw_job = declaration.get("job")
    if not isinstance(raw_job, str):
        raise OnboardingJobPolicyError("invalid_job", "onboarding job must be named")
    try:
        job = JobKind(raw_job)
    except ValueError as exc:
        raise OnboardingJobPolicyError("invalid_job", f"unsupported onboarding job: {raw_job!r}") from exc
    open_pr = declaration.get("open_pr", True)
    if not isinstance(open_pr, bool):
        raise OnboardingJobPolicyError("invalid_open_pr", "open_pr must be a boolean")
    raw_scopes = declaration.get("credential_scopes")
    if not isinstance(raw_scopes, list | tuple):
        raise OnboardingJobPolicyError("invalid_credential_scopes", "credential_scopes must be a list of capability names")
    for item in raw_scopes:
        if not isinstance(item, str):
            raise OnboardingJobPolicyError("invalid_credential_scopes", "credential_scopes must be a list of capability names")
    try:
        scopes = validate_credential_scopes(job, frozenset(raw_scopes), open_pr=open_pr)
    except CredentialScopeError as exc:
        raise OnboardingJobPolicyError("credential_scope_exceeded", str(exc)) from exc
    default_branch = declaration.get("default_branch", "main")
    if not isinstance(default_branch, str):
        raise OnboardingJobPolicyError("invalid_default_branch", "default_branch must be a string")
    try:
        assert_valid_ref_name(default_branch)
    except BranchSafetyError as exc:
        raise OnboardingJobPolicyError("invalid_default_branch", str(exc)) from exc
    raw_scope = declaration.get("changed_path_scope", [])
    if not isinstance(raw_scope, list | tuple):
        raise OnboardingJobPolicyError("invalid_path_scope", "changed_path_scope must be a list")
    path_scope = tuple(_relative_prefix(entry) for entry in raw_scope)
    return OnboardingJobPolicy(
        job=job,
        credential_scopes=scopes,
        default_branch=default_branch,
        changed_path_scope=path_scope,
        open_pr=open_pr,
    )


def parse_onboarding_job_policy(config: Any) -> OnboardingJobPolicy | None:
    """Return the validated declaration, or None when no policy is declared.

    A present ``onboarding_job`` key with a null or non-mapping value is an
    invalid shape, never silently treated as absent. A non-mapping config
    fails closed too.
    """
    if config is None:
        return None
    if not isinstance(config, Mapping):
        raise OnboardingJobPolicyError("invalid_shape", "pipeline config must be an object")
    if ONBOARDING_JOB_CONFIG_KEY not in config:
        return None
    declaration = config[ONBOARDING_JOB_CONFIG_KEY]
    if not isinstance(declaration, Mapping):
        raise OnboardingJobPolicyError("invalid_shape", "onboarding_job must be an object")
    return _parse_declaration(declaration)
