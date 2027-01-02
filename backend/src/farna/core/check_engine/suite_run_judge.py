"""Suite-run model-judge wiring (FAR-1712).

The production suite-run path (the SAQ ``execute_suite_run`` job) previously
never supplied an ``model_judge_callable``, so the runner
(:mod:`farna.core.check_engine.execute_suite_run`) hard-refused every
``CheckSuite`` that contained an ``model_judge`` definition. This module closes the
gap: it builds an ORG-SCOPED :class:`~farna.core.model_backend_hub.ModelBackendHub`
from the org's ACTIVE ``ModelBackend`` rows and a single dispatch callable that
resolves each judge definition's OWN ``config["model_backend_id"]`` through that
hub.

Because the hub supports self-hosted / local providers (ollama, vllm, llamacpp,
localai, lm_studio, tgi, ...), a locally-configured backend is used with no
outbound dependency - the air-gap path.

This module deliberately does NOT reimplement the judge itself. It owns only
hub construction + per-definition dispatch; the sync->async invoke bridge, the
timeout bounds and the malformed-id fail-closed behaviour all stay in
:mod:`farna.core.pipeline_engine.llm_judge` (the in-pipeline judge path). That
keeps one source of truth for judge behaviour across both call sites.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine import CheckDefinition, ModelJudgeCallable
from farna.core.check_engine.typed_judge import (
    TYPED_ANSWER_CONTRACT,
    JudgeErrorCode,
    JudgeExecutionError,
    JudgeIdentity,
)
from farna.core.model_backend_hub import (
    BackendInitialisationError,
    BackendNotFoundError,
    ModelBackendHub,
)
from farna.db.models.model_backend import ModelBackend

_log = logging.getLogger(__name__)

__all__ = [
    "build_org_model_backend_hub",
    "build_suite_run_model_judge_callable",
]


async def build_org_model_backend_hub(
    session: AsyncSession,
    org_id: uuid.UUID,
) -> ModelBackendHub | None:
    """Build and initialise an org-scoped :class:`ModelBackendHub`, or ``None``.

    Loads the org's ACTIVE ``ModelBackend`` rows with an UNCONDITIONAL
    ``organisation_id == org_id`` predicate (the primary isolation control; RLS
    is never relied on alone) and returns an entered + initialised hub. Returns
    ``None`` when the org has no active backend - the caller then passes no
    judge callable, so the runner's existing loud refusal is preserved.

    The caller OWNS the returned hub and MUST tear it down
    (``await hub.__aexit__(None, None, None)``) in a ``finally``. No
    module-global hub is used or set: the SAQ path has no run context (no
    ContextVar), so a hub local to the job is the only correct scope.

    An ``initialise`` failure AFTER ``__aenter__`` succeeded must not leak the
    entered hub's transport resources, so the pair is wrapped and the hub torn
    down (cancellation-shielded, via the executor's ``_teardown_hub``) before
    the error is re-raised - mirroring
    :meth:`PipelineExecutor._init_model_backend_hub`'s init-failure path.
    """
    rows = list(
        (
            await session.execute(
                select(ModelBackend).where(
                    ModelBackend.organisation_id == org_id,
                    ModelBackend.status == "active",
                )
            )
        ).scalars()
    )
    if not rows:
        return None

    from farna.core.secrets_backend import create_secrets_backend
    from farna.settings import get_settings

    secrets_backend = create_secrets_backend(
        fernet_key=get_settings().fernet_key,
        session=session,
    )
    hub = ModelBackendHub()
    await hub.__aenter__()
    try:
        await hub.initialise(rows, secrets_backend=secrets_backend)
    except BaseException:
        # A failure after ``__aenter__`` succeeded (bad credentials, unknown
        # provider, cancellation mid-init) would otherwise leak the entered
        # hub. Tear it down (cancellation-shielded) before re-raising, exactly
        # as the executor does on its init-failure path.
        from farna.core.pipeline_engine.executor import _teardown_hub

        await _teardown_hub(hub)
        raise
    return hub


def _decision_model_judge(
    output: dict[str, Any],
    check_def: CheckDefinition,
    backing: dict[str, Any],
    decision_cache: dict[tuple[str, str, str, bool], ModelJudgeCallable],
    *,
    hub: ModelBackendHub | None = None,
) -> dict[str, Any]:
    from farna.core.check_engine.typed_judge_backends import (
        build_decision_model_judge_callable,
        require_hosted_egress_opt_in,
    )

    # Validate the CURRENT definition's backing before consulting the
    # cache: a cached callable is built from ANOTHER definition's backing
    # and must never let a non-opted-in definition execute (or refuse an
    # opted-in one that follows it).
    require_hosted_egress_opt_in(backing)
    vendor = str(backing.get("vendor") or "").strip().lower()
    model_class = str(backing.get("model_class") or "").strip().lower()
    allow_hosted_egress = backing.get("allow_hosted_egress") is True
    key = (str(check_def.org_id), vendor, model_class, allow_hosted_egress)
    judge = decision_cache.get(key)
    if judge is None:
        judge = build_decision_model_judge_callable(backing, org_id=check_def.org_id, hub=hub)
        decision_cache[key] = judge
    return judge(output, check_def)


async def _decision_model_judge_async(
    output: dict[str, Any],
    check_def: CheckDefinition,
    backing: dict[str, Any],
    decision_cache: dict[tuple[str, str, str, bool], ModelJudgeCallable],
    *,
    hub: ModelBackendHub | None = None,
) -> dict[str, Any]:
    """Async twin of :func:`_decision_model_judge` (no sync bridge)."""
    from farna.core.check_engine.typed_judge_backends import (
        build_decision_model_judge_callable,
        require_hosted_egress_opt_in,
    )

    require_hosted_egress_opt_in(backing)
    vendor = str(backing.get("vendor") or "").strip().lower()
    model_class = str(backing.get("model_class") or "").strip().lower()
    allow_hosted_egress = backing.get("allow_hosted_egress") is True
    key = (str(check_def.org_id), vendor, model_class, allow_hosted_egress)
    judge = decision_cache.get(key)
    if judge is None:
        judge = build_decision_model_judge_callable(backing, org_id=check_def.org_id, hub=hub)
        decision_cache[key] = judge
    ajudge = getattr(judge, "ajudge", None)
    if callable(ajudge):
        return cast(dict[str, Any], await ajudge(output, check_def))
    return judge(output, check_def)


def _model_backend_id_from_config(config: dict[str, Any]) -> Any:
    # ``backing.model_backend_id`` is the ONLY source for a typed config —
    # identical to the pipeline path. A top-level key must never select a
    # different backend here than it does there.
    if config.get("answer_contract") == TYPED_ANSWER_CONTRACT:
        backing = config.get("backing")
        return backing.get("model_backend_id") if isinstance(backing, dict) else None
    return config.get("model_backend_id")


def _raise_missing_model_backend(check_def: CheckDefinition) -> None:
    detail = "model_judge check has no model_backend_id configured; set the check definition's config['model_backend_id'] (or the typed config['backing']['model_backend_id']) to an active model backend id"
    _log.error(
        "suite_run_judge.missing_model_backend_id",
        extra={"check_id": str(check_def.id), "detail": detail},
    )
    raise JudgeExecutionError(
        JudgeErrorCode.JUDGE_CONFIGURATION,
        detail,
        judge=JudgeIdentity(mechanism="model_backend"),
    )


def _model_backend_judge(
    output: dict[str, Any],
    check_def: CheckDefinition,
    config: dict[str, Any],
    hub: ModelBackendHub,
    cache: dict[str, ModelJudgeCallable],
) -> dict[str, Any]:
    judge = _cached_model_backend_judge(check_def, config, hub, cache)
    backend_id_raw = _model_backend_id_from_config(config)
    key = str(backend_id_raw)
    try:
        return judge(output, check_def)
    except BackendInitialisationError as exc:
        raise _backend_initialisation_error(check_def, key, exc) from exc
    except BackendNotFoundError as exc:
        raise _unknown_backend_error(check_def, key) from exc


async def _model_backend_judge_async(
    output: dict[str, Any],
    check_def: CheckDefinition,
    config: dict[str, Any],
    hub: ModelBackendHub,
    cache: dict[str, ModelJudgeCallable],
) -> dict[str, Any]:
    """Async twin of :func:`_model_backend_judge` (awaits ``ajudge``)."""
    judge = _cached_model_backend_judge(check_def, config, hub, cache)
    backend_id_raw = _model_backend_id_from_config(config)
    key = str(backend_id_raw)
    try:
        ajudge = getattr(judge, "ajudge", None)
        if callable(ajudge):
            return cast(dict[str, Any], await ajudge(output, check_def))
        return judge(output, check_def)
    except BackendInitialisationError as exc:
        raise _backend_initialisation_error(check_def, key, exc) from exc
    except BackendNotFoundError as exc:
        raise _unknown_backend_error(check_def, key) from exc


def _cached_model_backend_judge(
    check_def: CheckDefinition,
    config: dict[str, Any],
    hub: ModelBackendHub,
    cache: dict[str, ModelJudgeCallable],
) -> ModelJudgeCallable:
    from farna.core.pipeline_engine.llm_judge import build_model_judge_callable

    backend_id_raw = _model_backend_id_from_config(config)
    if not backend_id_raw:
        _raise_missing_model_backend(check_def)
    key = str(backend_id_raw)
    judge = cache.get(key)
    if judge is None:
        judge = build_model_judge_callable(hub, key)
        cache[key] = judge
    return judge


def _backend_initialisation_error(
    check_def: CheckDefinition,
    key: str,
    exc: BackendInitialisationError,
) -> JudgeExecutionError:
    from farna.core.pipeline_engine.llm_judge import backend_initialisation_detail

    # The backend row EXISTS but failed initialisation (credentials could not be
    # decrypted, provider build failed). Surface the real cause as a configuration
    # error (no verdict), not the static "not an active model backend" text.
    detail = backend_initialisation_detail(exc)
    _log.error(
        "suite_run_judge.backend_initialisation_failed",
        extra={"check_id": str(check_def.id), "model_backend_id": key, "detail": detail},
    )
    return JudgeExecutionError(
        JudgeErrorCode.JUDGE_CONFIGURATION,
        detail,
        judge=JudgeIdentity(mechanism="model_backend", judge_backend_id=key),
    )


def _unknown_backend_error(check_def: CheckDefinition, key: str) -> JudgeExecutionError:
    # A VALID-UUID id that the hub does not hold (deleted, deactivated,
    # or another org's backend) means the judge cannot run. It is a
    # configuration error (no verdict), never a failing verdict.
    detail = f"model_judge check's model_backend_id {key!r} is not an active model backend for this organisation; set the check definition's config['model_backend_id'] to an active model backend id"
    _log.error(
        "suite_run_judge.unknown_model_backend_id",
        extra={"check_id": str(check_def.id), "detail": detail},
    )
    return JudgeExecutionError(
        JudgeErrorCode.JUDGE_CONFIGURATION,
        detail,
        judge=JudgeIdentity(mechanism="model_backend", judge_backend_id=key),
    )


class _SuiteRunJudge:
    """One dispatcher exposing BOTH the sync call and the async ``ajudge``."""

    def __init__(self, hub: ModelBackendHub) -> None:
        self._hub = hub
        self._cache: dict[str, ModelJudgeCallable] = {}
        self._decision_cache: dict[tuple[str, str, str, bool], ModelJudgeCallable] = {}

    def __call__(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        from farna.core.check_engine.typed_judge_backends import decision_model_backing

        config = check_def.config or {}
        dm_backing = decision_model_backing(config)
        if dm_backing is not None:
            return _decision_model_judge(
                output,
                check_def,
                dm_backing,
                self._decision_cache,
                hub=self._hub,
            )
        return _model_backend_judge(output, check_def, config, self._hub, self._cache)

    async def ajudge(self, output: dict[str, Any], check_def: CheckDefinition) -> dict[str, Any]:
        from farna.core.check_engine.typed_judge_backends import decision_model_backing

        config = check_def.config or {}
        dm_backing = decision_model_backing(config)
        if dm_backing is not None:
            return await _decision_model_judge_async(
                output,
                check_def,
                dm_backing,
                self._decision_cache,
                hub=self._hub,
            )
        return await _model_backend_judge_async(output, check_def, config, self._hub, self._cache)


def build_suite_run_model_judge_callable(hub: ModelBackendHub) -> ModelJudgeCallable:
    """Build ONE synchronous judge callable that dispatches per definition.

    The :class:`~farna.core.check_engine.ModelJudgeCallable` protocol is
    synchronous and receives ``(output, check_def)`` per call, and the suite
    runner hands the SAME callable to every definition in the suite. This
    dispatcher therefore resolves each definition's own backing per call: a
    typed ``decision_model`` backing has its hosted-egress opt-in validated
    for the CURRENT definition's backing BEFORE the callable cache is consulted
    (so a non-opted-in definition can never reuse another definition's cached
    callable, and an opted-in definition still runs after a refused one), then
    gets the decision-model callable (cached per org/vendor/model_class and the
    strict opt-in flag), and a model-backend definition resolves its
    ``model_backend_id`` through the hub (cached per backend id) so a suite with
    N cases x M definitions does not rebuild the sync->async bridge on every
    call.

    A MISSING or malformed ``model_backend_id``, and an id the hub does not
    know (a VALID UUID for a deleted, deactivated, or another org's backend),
    raise :class:`~farna.core.check_engine.typed_judge.JudgeExecutionError` with
    ``judge.configuration``. The engine turns that into
    ``outcome=error``/NULL score for THAT definition — no verdict, never a
    ``passed=False, score=0.0`` verdict — and the remaining definitions and
    cases still run. ADR 066 D6/D13.
    """
    return cast(ModelJudgeCallable, _SuiteRunJudge(hub))
