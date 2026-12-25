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
from farna.core.onboarding_jobs.review_pr import (
    GeneratedReview,
    ReviewJobError,
    ReviewJobOutcome,
    collect_review_context,
    execute_review_job,
    validate_generated_review,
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
    "GeneratedReview",
    "JobKind",
    "OnboardingJobPolicy",
    "OnboardingJobPolicyError",
    "OperationRecord",
    "ReviewJobError",
    "ReviewJobOutcome",
    "allowed_scopes_for",
    "assert_changed_paths_in_scope",
    "assert_clean_start",
    "assert_no_merge_capability",
    "assert_not_default_branch",
    "assert_preserve_on_failure",
    "assert_valid_ref_name",
    "build_audit_event",
    "collect_review_context",
    "data_boundary",
    "execute_review_job",
    "generate_branch_name",
    "hash_input",
    "operation_key",
    "parse_onboarding_job_policy",
    "redact_secrets",
    "reject_duplicate",
    "validate_credential_scopes",
    "validate_generated_review",
]
