"""Production runtime for the Review a PR onboarding job.

Resolves the selected forge connector and model backend, reads the review
context through the code-source contract, generates the review through the
model, and calls :func:`execute_review_job` so the review is posted once with
the onboarding job's evidence, usage and idempotency records.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from langchain_core.messages import HumanMessage
from sqlalchemy import select

from farna.connectors.base import validate_code_source_number
from farna.connectors.code_source import (
    CodeSource,
    CodeSourceAdapter,
    CodeSourceCapability,
    CodeSourceProvider,
    UnsupportedCodeSourceCapabilityError,
    require_capability,
)
from farna.core.connector_hub import ConnectorNotFoundError
from farna.core.library_service.onboarding_review_pr import REVIEW_INPUT_SCHEMA, REVIEW_PROMPT
from farna.core.model_backend_hub import BackendDecryptError, BackendNotFoundError, BackendUnavailableError
from farna.core.onboarding_jobs.agent_reply import extract_json_object, response_text
from farna.core.onboarding_jobs.contracts import JobKind, allowed_scopes_for, validate_credential_scopes
from farna.core.onboarding_jobs.deliver_ticket_runtime import (
    _usable_backend,
    _usage_cost,
    _usage_tokens,
    _visible_connector_rows,
)
from farna.core.onboarding_jobs.find_and_fix_runtime import (
    _connector_read_permitted,
    _first_graph_agent_id,
    _model_backend_usable,
)
from farna.core.onboarding_jobs.idempotency import OperationRecord
from farna.core.onboarding_jobs.policy import OnboardingJobPolicy
from farna.core.onboarding_jobs.review_pr import (
    REVIEW_STATUS_GENERATED_NOT_POSTED,
    REVIEW_STATUS_PARTIALLY_POSTED,
    ReviewContext,
    ReviewInputError,
    ReviewJobError,
    ReviewJobOutcome,
    ReviewValidationError,
    execute_review_job,
)
from farna.core.onboarding_jobs.untrusted import redact_secrets
from farna.core.team_visibility import model_backend_team_mismatch
from farna.db.background import background_session
from farna.db.models.agent import Agent
from farna.db.models.connector_instance import ConnectorInstance
from farna.db.models.model_backend import ModelBackend

_INPUT_SCHEMA_FIELDS = frozenset(REVIEW_INPUT_SCHEMA["properties"]) | {"run_id"}
_REVIEW_VALIDATION_FAILED_CODE = "review.validation_failed"
_REVIEW_GENERATED_NOT_POSTED_CODE = "review.generated_not_posted"
_REVIEW_PARTIALLY_POSTED_CODE = "review.partially_posted"

REVIEW_ERROR_CODE_ALIASES: dict[str, str] = {
    "review_job_error": "review.error",
    "ReviewJobError": "review.error",
    "review_target_error": "review.target_error",
    "ReviewTargetError": "review.target_error",
    "review_target_closed": "review.target_closed",
    "ReviewTargetClosedError": "review.target_closed",
    "review_target_merged": "review.target_merged",
    "ReviewTargetMergedError": "review.target_merged",
    "review_target_inaccessible": "review.target_inaccessible",
    "ReviewTargetAccessError": "review.target_inaccessible",
    "review_target_ref_missing": "review.target_ref_missing",
    "ReviewTargetRefError": "review.target_ref_missing",
    "review_validation_failed": _REVIEW_VALIDATION_FAILED_CODE,
    "ReviewValidationError": _REVIEW_VALIDATION_FAILED_CODE,
    "review_input_invalid": "review.input_invalid",
    "ReviewInputError": "review.input_invalid",
    "deliver_validation_failed": _REVIEW_VALIDATION_FAILED_CODE,
    "DeliverValidationError": _REVIEW_VALIDATION_FAILED_CODE,
    "missing_credential_scope": "review.missing_credential_scope",
    "credential_scope_exceeded": "review.credential_scope_exceeded",
    "CredentialScopeError": "review.credential_scope_exceeded",
    "provider_mismatch": "review.provider_mismatch",
    "review_unsupported_capability": "review.unsupported_capability",
    "unsupported_capability": "review.code_source_unsupported_capability",
    "UnsupportedCodeSourceCapabilityError": "review.code_source_unsupported_capability",
    "not_found": "review.code_source_not_found",
    "no_access": "review.code_source_no_access",
    "rate_limited": "review.code_source_rate_limited",
    "missing_scope": "review.code_source_missing_scope",
    "provider_error": "review.code_source_provider_error",
    "validation_failed": "review.code_source_validation_failed",
    "code_source_error": "review.code_source_error",
    "CodeSourceError": "review.code_source_error",
    "review_connector_unavailable": "review.connector_unavailable",
    "review_connector_ambiguous": "review.connector_ambiguous",
    "review_connector_forbidden": "review.connector_forbidden",
    "ConnectorPermissionError": "review.connector_permission_denied",
    "review_model_backend_unavailable": "review.model_backend_unavailable",
    "review_model_backend_ambiguous": "review.model_backend_ambiguous",
    "review_model_backend_forbidden": "review.model_backend_forbidden",
    "generated_not_posted": _REVIEW_GENERATED_NOT_POSTED_CODE,
    "review_generated_not_posted": _REVIEW_GENERATED_NOT_POSTED_CODE,
    "partially_posted": _REVIEW_PARTIALLY_POSTED_CODE,
    "review_partially_posted": _REVIEW_PARTIALLY_POSTED_CODE,
    "ONBOARDING_JOB_POLICY_INVALID": "onboarding.policy_invalid",
    "OnboardingJobPolicyError": "onboarding.policy_invalid",
}


def canonicalize_review_error_code(code: str | None) -> str | None:
    """Map review-a-pr raw error codes to their ``review.*`` registry codes."""
    if code is None:
        return None
    return REVIEW_ERROR_CODE_ALIASES.get(code, code)


@dataclass(frozen=True, slots=True)
class ReviewInput:
    provider: CodeSourceProvider
    owner: str | None
    repository: str | None
    pull_number: str
    run_id: str
    credential_scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class ReviewJobOnboardingOutcome:
    """Runtime outcome shaped for the pipeline executor and the result schema."""

    status: str
    message: str
    review: dict[str, Any]
    evidence: dict[str, Any]
    operation_key: str
    review_id: str | None
    review_url: str | None
    operation_records: tuple[OperationRecord, ...]
    audits: tuple[Any, ...]
    observed: dict[str, Any]
    model_usage: dict[str, int] | None = None
    model_cost_usd: float = 0.0
    failure_code: str | None = None

    @property
    def summary(self) -> str:
        return self.message

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "review": dict(self.review),
            "evidence": dict(self.evidence),
            "observed": dict(self.observed),
            "operation_key": self.operation_key,
            "review_id": self.review_id,
            "review_url": self.review_url,
            "model_usage": dict(self.model_usage) if self.model_usage else None,
            "model_cost_usd": self.model_cost_usd,
        }


def _optional_text(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReviewInputError(f"{label} must be a string")
    stripped = value.strip()
    return stripped or None


def _validated_provider(raw: Any) -> CodeSourceProvider:
    if not isinstance(raw, str) or not raw.strip():
        raise ReviewInputError("review-a-pr requires a provider")
    try:
        provider = CodeSourceProvider(raw.strip())
    except ValueError as exc:
        raise ReviewInputError(f"unsupported review-a-pr provider: {raw!r}") from exc
    if provider is CodeSourceProvider.LOCAL:
        raise ReviewInputError("review-a-pr requires a git forge provider")
    try:
        require_capability(provider, CodeSourceCapability.POST_PULL_REQUEST_REVIEW)
    except UnsupportedCodeSourceCapabilityError as exc:
        raise ReviewJobError(f"{provider.value} cannot post pull-request reviews", error_code="review_unsupported_capability") from exc
    return provider


def _validated_pull_number(raw: Any) -> str:
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ReviewInputError("pull_number must be a pull-request number")
    try:
        return validate_code_source_number(raw)
    except ValueError as exc:
        raise ReviewInputError(f"invalid pull_number: {exc}") from exc


def _resolve_scopes(payload: Mapping[str, Any], policy: OnboardingJobPolicy) -> frozenset[str]:
    allowed = allowed_scopes_for(JobKind.REVIEW_A_PR)
    policy_scopes = frozenset(policy.credential_scopes)
    if "credential_scopes" not in payload:
        return frozenset(policy_scopes & allowed)
    raw = payload["credential_scopes"]
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        raise ReviewInputError("credential_scopes must be a list of capability names")
    requested: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ReviewInputError("credential_scopes must be a list of capability names")
        requested.add(item.strip())
    excess = requested - policy_scopes
    if excess:
        raise ReviewJobError(f"credential_scopes exceed the onboarding policy: {sorted(excess)}", error_code="credential_scope_exceeded")
    return validate_credential_scopes(JobKind.REVIEW_A_PR, requested)


def build_review_input(*, run_id: str, input_payload: Mapping[str, Any], policy: OnboardingJobPolicy) -> ReviewInput:
    """Validate and bound the review-a-pr job input under the pipeline policy."""
    if policy.job is not JobKind.REVIEW_A_PR:
        raise ReviewInputError("the onboarding policy does not select review-a-pr")
    payload: dict[str, Any] = {key: value for key, value in input_payload.items() if key in _INPUT_SCHEMA_FIELDS and key != "run_id"}
    provider = _validated_provider(payload.get("provider"))
    pull_number = _validated_pull_number(payload.get("pull_number"))
    repository = _optional_text(payload.get("repository"), "repository")
    owner = _optional_text(payload.get("owner"), "owner")
    try:
        CodeSource(provider=provider, repository=repository, owner=owner)
    except ValueError as exc:
        raise ReviewInputError(str(exc)) from exc
    scopes = _resolve_scopes(payload, policy)
    return ReviewInput(
        provider=provider,
        owner=owner,
        repository=repository,
        pull_number=pull_number,
        run_id=str(run_id),
        credential_scopes=scopes,
    )


async def _active_connector_rows(*, org_id: uuid.UUID, session_factory: Callable[[], Any], connector_type_id: str) -> list[Any]:
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        rows = (
            (
                await session.execute(
                    select(ConnectorInstance).where(
                        ConnectorInstance.organisation_id == org_id,
                        ConnectorInstance.status == "active",
                        ConnectorInstance.connector_type_id == connector_type_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def resolve_review_adapter(
    request: ReviewInput,
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    connector_hub: Any | None,
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> CodeSourceAdapter:
    """Resolve exactly one usable forge connector into a code-source adapter."""
    if connector_hub is None:
        raise ReviewJobError("no connector hub is available for the selected forge", error_code="review_connector_unavailable")
    rows = await _active_connector_rows(org_id=org_id, session_factory=session_factory, connector_type_id=request.provider.value)
    if not rows:
        raise ReviewJobError(f"no active {request.provider.value} connector is available", error_code="review_connector_unavailable")
    usable = _visible_connector_rows(rows, pipeline_owner_team_id=pipeline_owner_team_id)
    if not usable:
        raise ReviewJobError(f"no connector usable by this pipeline is available for {request.provider.value}", error_code="review_connector_forbidden")
    if len(usable) > 1:
        raise ReviewJobError(f"multiple active {request.provider.value} connectors are configured; select exactly one", error_code="review_connector_ambiguous")
    row = usable[0]
    try:
        connector = connector_hub.get(row.id)
    except ConnectorNotFoundError as exc:
        raise ReviewJobError(f"no active {request.provider.value} connector is available", error_code="review_connector_unavailable") from exc
    if not _connector_read_permitted(connector_hub, row.id):
        raise ReviewJobError(f"the selected {request.provider.value} connector does not permit reading pull requests", error_code="review_connector_forbidden")
    return CodeSourceAdapter(connector, request.provider, owner=request.owner, repository=request.repository)


async def _declared_agent_backend_id(
    session: Any,
    *,
    org_id: uuid.UUID,
    agent_id: uuid.UUID,
    pipeline_owner_team_id: uuid.UUID | None,
) -> uuid.UUID | None:
    agent = (await session.execute(select(Agent).where(Agent.organisation_id == org_id, Agent.id == agent_id))).scalar_one_or_none()
    if agent is None or agent.model_backend_id is None:
        return None
    backend = (await session.execute(select(ModelBackend).where(ModelBackend.organisation_id == org_id, ModelBackend.id == agent.model_backend_id))).scalar_one_or_none()
    if backend is None:
        return None
    if model_backend_team_mismatch(getattr(backend, "visibility", "org"), getattr(backend, "owner_team_id", None), pipeline_owner_team_id):
        raise ReviewJobError("the selected model backend is private to another team", error_code="review_model_backend_forbidden")
    if not _model_backend_usable(backend):
        raise ReviewJobError("the selected model backend is unavailable", error_code="review_model_backend_unavailable")
    return cast(uuid.UUID, backend.id)


async def _active_model_backend_rows(*, org_id: uuid.UUID, session_factory: Callable[[], Any]) -> list[Any]:
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        rows = (
            (
                await session.execute(
                    select(ModelBackend).where(
                        ModelBackend.organisation_id == org_id,
                        ModelBackend.status == "active",
                    )
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _resolve_backend_id(
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    graph_json: Mapping[str, Any],
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> uuid.UUID:
    agent_id = _first_graph_agent_id(graph_json)
    if agent_id is not None:
        async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
            declared = await _declared_agent_backend_id(
                session,
                org_id=org_id,
                agent_id=agent_id,
                pipeline_owner_team_id=pipeline_owner_team_id,
            )
        if declared is not None:
            return declared
    rows = await _active_model_backend_rows(org_id=org_id, session_factory=session_factory)
    usable = [row for row in rows if _usable_backend(row, pipeline_owner_team_id)]
    if not usable:
        raise ReviewJobError("no usable model backend is configured for the review-a-pr agent", error_code="review_model_backend_unavailable")
    if len(usable) > 1:
        raise ReviewJobError("multiple usable model backends are configured; select exactly one", error_code="review_model_backend_ambiguous")
    return cast(uuid.UUID, usable[0].id)


class _ReviewModelInvoker:
    def __init__(self, backend: Any) -> None:
        self._backend = backend
        self.last_usage: dict[str, int] = {}
        self.last_cost_usd = 0.0

    async def __call__(self, context: ReviewContext) -> dict[str, Any]:
        from farna.model_backends.base import ProviderUnavailableError

        prompt = REVIEW_PROMPT.replace("{{ input }}", context.prompt_input)
        try:
            reply = await self._backend.invoke([HumanMessage(content=prompt)])
        except (BackendUnavailableError, BackendDecryptError, ProviderUnavailableError) as exc:
            raise ReviewJobError(f"model backend invocation failed: {redact_secrets(str(exc))}", error_code="review_model_backend_unavailable") from exc
        usage = _usage_tokens(getattr(reply, "usage_metadata", None))
        self.last_usage = usage
        self.last_cost_usd = _usage_cost(usage)
        return extract_json_object(response_text(reply), error_type=ReviewValidationError)


async def resolve_review_agent(
    *,
    org_id: uuid.UUID,
    session_factory: Callable[[], Any],
    model_backend_hub: Any | None,
    graph_json: Mapping[str, Any],
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> _ReviewModelInvoker:
    """Resolve the model backend that generates the structured review."""
    if model_backend_hub is None:
        raise ReviewJobError("no model backend hub is available for the review-a-pr agent", error_code="review_model_backend_unavailable")
    backend_id = await _resolve_backend_id(
        org_id=org_id,
        session_factory=session_factory,
        graph_json=graph_json,
        pipeline_owner_team_id=pipeline_owner_team_id,
    )
    try:
        backend = await model_backend_hub.get(backend_id)
    except (BackendNotFoundError, BackendUnavailableError, BackendDecryptError) as exc:
        raise ReviewJobError(f"model backend is unavailable: {redact_secrets(str(exc))}", error_code="review_model_backend_unavailable") from exc
    return _ReviewModelInvoker(backend)


async def _emit_audit_event(
    *,
    session_factory: Callable[[], Any],
    org_id: uuid.UUID,
    run_id: str,
    event: Any,
) -> None:
    from farna.core.audit_logger.background import append_background_audit_event

    try:
        resource_id: uuid.UUID | None = uuid.UUID(run_id)
    except (ValueError, AttributeError):
        resource_id = None
    await append_background_audit_event(
        cast("Any", session_factory),
        org_id=org_id,
        event_type=f"onboarding_job.{event.event_type.value}",
        resource_type="run",
        resource_id=resource_id,
        actor_source="onboarding_job",
        payload_json={"job": event.job.value, "details": dict(event.details)},
        log_key="onboarding_job.audit_append_failed",
    )


def _outcome_failure_code(status: str) -> str | None:
    if status == REVIEW_STATUS_PARTIALLY_POSTED:
        return _REVIEW_PARTIALLY_POSTED_CODE
    if status == REVIEW_STATUS_GENERATED_NOT_POSTED:
        return _REVIEW_GENERATED_NOT_POSTED_CODE
    return None


def _observed_facts(
    request: ReviewInput,
    outcome: ReviewJobOutcome,
    *,
    usage: dict[str, int] | None,
    cost_usd: float,
    failure_code: str | None,
) -> dict[str, Any]:
    return {
        "provider": request.provider.value,
        "target": outcome.evidence.get("target"),
        "pull_request": outcome.evidence.get("pull_request"),
        "decision": outcome.review.get("decision"),
        "review_id": outcome.review_id,
        "review_url": outcome.review_url,
        "input_sha256": outcome.evidence.get("input_sha256"),
        "diff_sha256": outcome.evidence.get("diff_sha256"),
        "changed_files": list(outcome.evidence.get("changed_files") or []),
        "checks": list(outcome.evidence.get("checks") or []),
        "failure_code": failure_code,
        "model_usage": usage,
        "model_cost_usd": cost_usd,
    }


async def run_review_pr_onboarding_job(
    *,
    run_id: str,
    org_id: uuid.UUID,
    input_payload: Mapping[str, Any],
    policy: OnboardingJobPolicy,
    session_factory: Callable[[], Any],
    connector_hub: Any | None,
    model_backend_hub: Any | None,
    graph_json: Mapping[str, Any],
    records: Sequence[OperationRecord] = (),
    pipeline_owner_team_id: uuid.UUID | None = None,
) -> ReviewJobOnboardingOutcome:
    """Run the review-a-pr onboarding job end to end."""
    request = build_review_input(run_id=run_id, input_payload=input_payload, policy=policy)
    adapter = await resolve_review_adapter(
        request,
        org_id=org_id,
        session_factory=session_factory,
        connector_hub=connector_hub,
        pipeline_owner_team_id=pipeline_owner_team_id,
    )
    invoke = await resolve_review_agent(
        org_id=org_id,
        session_factory=session_factory,
        model_backend_hub=model_backend_hub,
        graph_json=graph_json,
        pipeline_owner_team_id=pipeline_owner_team_id,
    )
    outcome = await execute_review_job(
        adapter,
        connector_type=request.provider.value,
        number=request.pull_number,
        run_id=request.run_id,
        generate_review=invoke,
        credential_scopes=request.credential_scopes,
        repository=request.repository,
        owner=request.owner,
        records=tuple(records),
    )
    usage_raw = getattr(invoke, "last_usage", None)
    usage = dict(usage_raw) if isinstance(usage_raw, Mapping) and usage_raw else None
    cost_raw = getattr(invoke, "last_cost_usd", 0.0)
    cost_usd = float(cost_raw) if isinstance(cost_raw, int | float) and not isinstance(cost_raw, bool) else 0.0
    failure_code = _outcome_failure_code(outcome.status)
    observed = _observed_facts(request, outcome, usage=usage, cost_usd=cost_usd, failure_code=failure_code)
    runtime_outcome = ReviewJobOnboardingOutcome(
        status=outcome.status,
        message=outcome.message,
        review=dict(outcome.review),
        evidence=dict(outcome.evidence),
        operation_key=outcome.operation_key,
        review_id=outcome.review_id,
        review_url=outcome.review_url,
        operation_records=(outcome.operation_record,) if outcome.operation_record is not None else (),
        audits=(outcome.audit_event,),
        observed=observed,
        model_usage=usage,
        model_cost_usd=cost_usd,
        failure_code=failure_code,
    )
    await _emit_audit_event(session_factory=session_factory, org_id=org_id, run_id=str(run_id), event=outcome.audit_event)
    return runtime_outcome


__all__ = [
    "REVIEW_ERROR_CODE_ALIASES",
    "ReviewInput",
    "ReviewJobOnboardingOutcome",
    "build_review_input",
    "canonicalize_review_error_code",
    "resolve_review_adapter",
    "resolve_review_agent",
    "run_review_pr_onboarding_job",
]
