"""Decision-model backing resolution and typed-judge callable (ADR 066 S3).

This module owns the runtime wiring for a typed judge definition whose backing
is a decision model: it resolves the organisation's active
:class:`~farna.db.models.typed_judge_backend.TypedJudgeBackend` registry row and
its vault credential reference, then runs the lazy Jev adapter.

The optional vendor SDK is never imported here: ``typed_judge_jev`` owns the
lazy load and the optional-extra failure, so this module stays import-safe on a
default install. The resolved API key is held only in memory for the call and
is never included in an error detail, log line or verdict.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine import typed_judge_jev
from farna.core.check_engine.typed_judge import (
    TYPED_ANSWER_CONTRACT,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
    JudgeVerdict,
)
from farna.core.check_engine.typed_judge.cascade import (
    CascadeReservationRejectedError,
    cascade_settings,
    run_typed_cascade,
)
from farna.core.check_engine.typed_judge.config import (
    timeout_seconds as judge_timeout_seconds,
)
from farna.core.check_engine.typed_judge.config import typed_config_questions
from farna.core.check_engine.typed_judge_jev import JEV_CONFIDENCE_KIND, JEV_MODEL_CLASS, JEV_VENDOR
from farna.core.feature_flags import resolve_typed_judge

if TYPE_CHECKING:
    from farna.core.check_engine import CheckDefinition, ModelJudgeCallable
    from farna.db.models.typed_judge_backend import TypedJudgeBackend

_log = logging.getLogger(__name__)

__all__ = [
    "DecisionModelBackendRow",
    "ResolvedDecisionModelBacking",
    "build_decision_model_judge_callable",
    "decision_model_backing",
    "load_decision_model_credentials",
    "require_hosted_egress_opt_in",
    "resolve_decision_model_backend",
]


@dataclass(frozen=True)
class DecisionModelBackendRow:
    """Detached snapshot of the active registry row needed for one judge call."""

    id: uuid.UUID
    vendor: str
    model_class: str
    base_url: str | None


@dataclass(frozen=True)
class ResolvedDecisionModelBacking:
    """A resolved registry row paired with its vault secret (never logged)."""

    row: DecisionModelBackendRow
    api_key: str = field(repr=False)


def decision_model_backing(config: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return the backing dict when a typed config selects a decision model."""
    if not isinstance(config, Mapping):
        return None
    if config.get("answer_contract") != TYPED_ANSWER_CONTRACT:
        return None
    backing = config.get("backing")
    if isinstance(backing, dict) and backing.get("kind") == "decision_model":
        return backing
    return None


def _normalise_decision_model_name(raw: Any, *, default: str, label: str) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"decision-model backing {label} must be a non-empty string",
        )
    return raw.strip().lower()


def _validated_vendor_and_class(vendor: Any, model_class: Any) -> tuple[str, str]:
    normalised_vendor = _normalise_decision_model_name(vendor, default=JEV_VENDOR, label="vendor")
    normalised_class = _normalise_decision_model_name(model_class, default=JEV_MODEL_CLASS, label="model_class")
    if normalised_vendor != JEV_VENDOR:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"unsupported decision-model vendor {normalised_vendor!r}; only {JEV_VENDOR!r} is supported",
        )
    if normalised_class != JEV_MODEL_CLASS:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"unsupported decision-model model_class {normalised_class!r}; only {JEV_MODEL_CLASS!r} is supported",
        )
    return normalised_vendor, normalised_class


async def resolve_decision_model_backend(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    vendor: str | None = None,
    model_class: str | None = None,
) -> TypedJudgeBackend | None:
    """Resolve the org's active decision-model registry row for this backing."""
    from farna.db.models.typed_judge_backend import TypedJudgeBackend

    normalised_vendor, normalised_class = _validated_vendor_and_class(vendor, model_class)
    rows = list(
        (
            await session.execute(
                select(TypedJudgeBackend).where(
                    TypedJudgeBackend.organisation_id == org_id,
                    TypedJudgeBackend.kind == "decision_model",
                    TypedJudgeBackend.status == "active",
                    TypedJudgeBackend.vendor == normalised_vendor,
                    TypedJudgeBackend.model_class == normalised_class,
                )
            )
        ).scalars()
    )
    if len(rows) > 1:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"ambiguous decision-model judge registry: {len(rows)} active rows match vendor {normalised_vendor!r} and model_class {normalised_class!r}; keep exactly one active row",
        )
    return rows[0] if rows else None


async def load_decision_model_credentials(
    org_id: uuid.UUID,
    backing: Mapping[str, Any],
) -> ResolvedDecisionModelBacking:
    """Load the active registry row and its vault secret for one judge call."""
    from farna.core.secrets_backend import (
        CredentialReferenceError,
        create_secrets_backend,
        resolve_credential_reference,
    )
    from farna.db.background import background_session
    from farna.settings import get_settings

    vendor, model_class = _validated_vendor_and_class(backing.get("vendor"), backing.get("model_class"))
    async with background_session(org_id) as session:
        row = await resolve_decision_model_backend(
            session,
            org_id,
            vendor=vendor,
            model_class=model_class,
        )
        if row is None:
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                f"no active decision-model judge backend is registered for vendor {vendor!r} and model_class {model_class!r}; create and activate one in the judge backend registry",
            )
        reference = row.credential_secret_key
        if not isinstance(reference, str) or not reference.strip():
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                "decision-model judge backend has no credential reference configured",
            )
        try:
            secrets_backend = create_secrets_backend(
                fernet_key=get_settings().fernet_key,
                session=session,
            )
            api_key = await resolve_credential_reference(secrets_backend, reference)
        except CredentialReferenceError as exc:
            _log.error(
                "judge.decision_model_credential_unavailable",
                extra={"judge_backend_id": str(row.id), "exception_type": type(exc).__name__},
            )
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                f"decision-model judge backend credential reference could not be resolved ({exc.reason}); no verdict was produced",
            ) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.error(
                "judge.decision_model_credential_unavailable",
                extra={"judge_backend_id": str(row.id), "exception_type": type(exc).__name__},
            )
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                "decision-model judge backend credential is missing or unreadable in the vault; no verdict was produced",
            ) from exc
        snapshot = DecisionModelBackendRow(
            id=row.id,
            vendor=vendor,
            model_class=model_class,
            base_url=row.base_url,
        )
        return ResolvedDecisionModelBacking(row=snapshot, api_key=api_key)


def _fallback_identity(backing: Mapping[str, Any]) -> JudgeIdentity:
    raw_vendor = backing.get("vendor")
    vendor = raw_vendor.strip().lower() if isinstance(raw_vendor, str) and raw_vendor.strip() else JEV_VENDOR
    return JudgeIdentity(mechanism="decision_model", vendor=vendor)


_HOSTED_EGRESS_REQUIRED_DETAIL = "a decision-model judge is hosted and sends evaluated content off the deployment; backing.allow_hosted_egress: true is required as the explicit opt-in"


def require_hosted_egress_opt_in(
    backing: Mapping[str, Any],
    *,
    identity: JudgeIdentity | None = None,
) -> None:
    """Refuse a decision-model backing without the strict hosted-egress opt-in.

    The check is strict identity: only the literal JSON boolean ``True`` opts
    in. A missing key, ``False``, the string ``"true"`` and the integer ``1``
    are all refused, before any registry lookup, credential load or egress.
    This is the single validator shared by the direct decision-model judge and
    the suite-run dispatcher (which validates the CURRENT definition's backing
    before consulting its callable cache).
    """
    if backing.get("allow_hosted_egress") is not True:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            _HOSTED_EGRESS_REQUIRED_DETAIL,
            judge=identity if identity is not None else _fallback_identity(backing),
        )


def _resolution_row_and_key(resolved: Any) -> tuple[Any, str]:
    if isinstance(resolved, tuple):
        row, api_key = resolved
    else:
        row = getattr(resolved, "row", resolved)
        api_key = getattr(resolved, "api_key", getattr(resolved, "secret", None))
    if not isinstance(api_key, str) or not api_key:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "decision-model judge backend credential is missing; no verdict was produced",
        )
    return row, api_key


async def _resolve_decision_model_credentials(
    org_id: uuid.UUID,
    backing: Mapping[str, Any],
) -> Any:
    try:
        return await load_decision_model_credentials(org_id, backing)
    except JudgeExecutionError:
        raise
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
        raise
    except Exception as exc:
        _log.error(
            "judge.decision_model_resolution_failed",
            extra={"exception_type": type(exc).__name__},
        )
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "decision-model judge backend could not be resolved from the registry or credential vault; no verdict was produced",
        ) from exc


async def _invoke_jev_verdict(
    *,
    config: dict[str, Any],
    content: Any,
    api_key: str,
    base_url: str | None,
    identity: JudgeIdentity,
) -> JudgeVerdict:
    _per_question, per_definition = judge_timeout_seconds(config)
    pass_rule = config.get("pass_rule") if isinstance(config.get("pass_rule"), dict) else None
    return await typed_judge_jev.judge_questions_with_jev(
        api_key=api_key,
        questions=typed_config_questions(config),
        content=str(content),
        pass_rule=pass_rule,
        identity=identity,
        base_url=base_url,
        per_definition_seconds=per_definition,
    )


def _escalation_backend_uuid(config: dict[str, Any]) -> uuid.UUID:
    settings = cascade_settings(config, JEV_CONFIDENCE_KIND)
    if settings is None:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            "cascade escalation was requested but the config has no effective cascade settings",
        )
    try:
        return uuid.UUID(settings.escalate_to_backend_id)
    except (ValueError, TypeError) as exc:
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_CONFIGURATION,
            f"cascade.escalate_to.model_backend_id {settings.escalate_to_backend_id!r} is not a valid UUID",
            judge=JudgeIdentity(
                mechanism="model_backend",
                judge_backend_id=settings.escalate_to_backend_id,
            ),
        ) from exc


async def _run_decision_model_judge_verdict(
    backing: Mapping[str, Any],
    org_id: uuid.UUID,
    output: dict[str, Any],
    check_def: Any,
    *,
    hub: Any = None,
) -> JudgeVerdict:
    fallback_identity = _fallback_identity(backing)
    identity = fallback_identity
    try:
        # Enforce the hosted-egress opt-in at execution too: a stored config
        # written before the opt-in existed (or hand-edited) must never egress.
        require_hosted_egress_opt_in(backing, identity=fallback_identity)
        if not await resolve_typed_judge(org_id=org_id):
            raise JudgeExecutionError(
                JudgeErrorCode.JUDGE_CONFIGURATION,
                "typed_judge is not enabled for this organisation; a decision-model judge backing is refused until the typed_judge org feature flag is enabled",
                judge=fallback_identity,
            )
        config = dict(check_def.config or {})
        from farna.core.pipeline_engine import llm_judge

        content = llm_judge._judge_content(output, config)
        resolved = await _resolve_decision_model_credentials(org_id, backing)
        row, api_key = _resolution_row_and_key(resolved)
        identity = JudgeIdentity(
            mechanism="decision_model",
            judge_backend_id=str(row.id),
            vendor=row.vendor,
            model=None,
        )

        async def _primary() -> JudgeVerdict:
            return await _invoke_jev_verdict(
                config=config,
                content=content,
                api_key=api_key,
                base_url=row.base_url,
                identity=identity,
            )

        async def _escalate() -> JudgeVerdict:
            from farna.core.pipeline_engine import llm_judge
            from farna.core.pipeline_engine.decorator import get_model_backend_hub

            active_hub = hub if hub is not None else get_model_backend_hub()
            if active_hub is None:
                raise JudgeExecutionError(
                    JudgeErrorCode.JUDGE_CONFIGURATION,
                    "cascade escalation to a model backend requires an active model backend hub",
                    judge=JudgeIdentity(mechanism="model_backend"),
                )
            escalation_id = _escalation_backend_uuid(config)
            return await llm_judge.judge_model_backend_rung(active_hub, escalation_id, output, check_def)

        return await run_typed_cascade(
            config,
            primary_kind=JEV_CONFIDENCE_KIND,
            primary=_primary,
            escalation=_escalate,
        )
    except JudgeExecutionError as exc:
        if exc.judge is not None:
            raise
        raise JudgeExecutionError(exc.code, exc.detail, judge=identity) from exc
    except CascadeReservationRejectedError:
        raise
    except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
        raise
    except Exception as exc:
        _log.error(
            "judge.decision_model_call_failed",
            extra={"exception_type": type(exc).__name__},
        )
        raise JudgeExecutionError(
            JudgeErrorCode.JUDGE_UNAVAILABLE,
            "decision-model judge call failed unexpectedly; no verdict was produced",
            judge=identity,
        ) from exc


async def _run_decision_model_judge(
    backing: Mapping[str, Any],
    org_id: uuid.UUID,
    output: dict[str, Any],
    check_def: Any,
    *,
    hub: Any = None,
) -> dict[str, Any]:
    verdict = await _run_decision_model_judge_verdict(
        backing,
        org_id,
        output,
        check_def,
        hub=hub,
    )
    return verdict.to_json()


class _DecisionModelJudgeCallable:
    """Decision-model judge supporting the sync bridge and the async path."""

    def __init__(self, backing: Mapping[str, Any], org_id: uuid.UUID, hub: Any = None) -> None:
        self._backing = dict(backing)
        self._org_id = org_id
        self._hub = hub

    def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        from farna.core.pipeline_engine import llm_judge

        return cast(
            dict[str, Any],
            llm_judge.run_coroutine_sync(self.ajudge(output, check_def)),
        )

    async def ajudge(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        return await _run_decision_model_judge(
            self._backing,
            self._org_id,
            output,
            check_def,
            hub=self._hub,
        )


def build_decision_model_judge_callable(
    backing: Mapping[str, Any],
    *,
    org_id: uuid.UUID,
    hub: Any = None,
) -> ModelJudgeCallable:
    """Build the callable for a typed decision-model backing."""
    return cast("ModelJudgeCallable", _DecisionModelJudgeCallable(backing, org_id, hub))
