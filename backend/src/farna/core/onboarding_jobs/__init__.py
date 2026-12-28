"""Safety contracts shared by onboarding starter jobs."""

from farna.core.onboarding_jobs.audit import (
    ALLOWED_DETAIL_FIELDS,
    AuditContractError,
    AuditEvent,
    AuditEventType,
    build_audit_event,
)
from farna.core.onboarding_jobs.branch_safety import (
    BranchSafetyError,
    assert_changed_paths_in_scope,
    assert_clean_start,
    assert_no_merge_capability,
    assert_not_default_branch,
    assert_preserve_on_failure,
    assert_valid_ref_name,
    generate_branch_name,
)
from farna.core.onboarding_jobs.contracts import (
    FORBIDDEN_DELIVERY_SCOPES,
    CredentialScopeError,
    JobKind,
    allowed_scopes_for,
    required_capabilities_for,
    required_credential_scopes_for,
    validate_credential_scopes,
)
from farna.core.onboarding_jobs.idempotency import (
    OPERATIONS,
    DuplicateOperationError,
    OperationRecord,
    operation_key,
    reject_duplicate,
)
from farna.core.onboarding_jobs.policy import (
    ONBOARDING_JOB_CONFIG_KEY,
    ONBOARDING_JOB_POLICY_ERROR_CODE,
    OnboardingJobPolicy,
    OnboardingJobPolicyError,
    parse_onboarding_job_policy,
)
from farna.core.onboarding_jobs.preflight import (
    RunnerPreflightRequest,
    RunnerPreflightResponse,
    build_runner_preflight,
)
from farna.core.onboarding_jobs.untrusted import (
    DATA_END,
    DATA_START,
    data_boundary,
    hash_input,
    redact_secrets,
)

__all__ = [
    "ALLOWED_DETAIL_FIELDS",
    "DATA_END",
    "DATA_START",
    "FORBIDDEN_DELIVERY_SCOPES",
    "ONBOARDING_JOB_CONFIG_KEY",
    "ONBOARDING_JOB_POLICY_ERROR_CODE",
    "OPERATIONS",
    "AuditContractError",
    "AuditEvent",
    "AuditEventType",
    "BranchSafetyError",
    "CredentialScopeError",
    "DuplicateOperationError",
    "JobKind",
    "OnboardingJobPolicy",
    "OnboardingJobPolicyError",
    "OperationRecord",
    "RunnerPreflightRequest",
    "RunnerPreflightResponse",
    "allowed_scopes_for",
    "assert_changed_paths_in_scope",
    "assert_clean_start",
    "assert_no_merge_capability",
    "assert_not_default_branch",
    "assert_preserve_on_failure",
    "assert_valid_ref_name",
    "build_audit_event",
    "build_runner_preflight",
    "data_boundary",
    "generate_branch_name",
    "hash_input",
    "operation_key",
    "parse_onboarding_job_policy",
    "redact_secrets",
    "reject_duplicate",
    "required_capabilities_for",
    "required_credential_scopes_for",
    "validate_credential_scopes",
]
