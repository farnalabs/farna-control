"""Per-check compute→persist→decide helper (FAR-971 chunk 2, FAR-1102 chunk 4).

Implements the persist-before-decide reordering for both the post-node
evaluation loop (executor) and the HITL gate-check loop (node-runner).

Each check definition is processed independently:
  1. **Compute** via :meth:`CheckEngine.evaluate_result` (never raises ``CheckBlockedError``).
  2. **Persist** one ``CheckResult`` row in its own transaction (per-check commit).
  3. **Persist decision record** (FAR-1102 chunk 4) — build a ``PolicyGateDecision``
     row from the ``resolve_policy_gate`` outcome and persist it in its own
     savepoint with a **fail-open** wrapper.  Only when a PolicyGate exists
     for this check.
  4. **Decide** — raise ``CheckBlockedError`` if the check failed *and* its
     ``failure_behaviour == "block"``; raise ``PolicyGateEscalationRequiredError``
     if it failed and its ``failure_behaviour == "escalate"`` (a routing
     transition that suspends the run for a human, FAR-1694 S5).

Both call sites (``_run_post_node_checks`` and ``_run_gate_checks``) delegate
to :func:`run_checks_persist_before_decide`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from farna.core.check_engine import (
    CheckBlockedError,
    CheckEngine,
    ModelJudgeCallable,
)
from farna.core.check_engine import (
    CheckResult as EngineCheckResult,
)
from farna.core.check_engine.changed_sets import DiffPolicyOutcome, record_changed_set_evidence
from farna.core.check_engine.policy_gate import (
    CheckPolicySnapshot,
    CheckResultView,
    CheckView,
    PolicyGateView,
    build_decision_row,
    resolve_policy_gate,
)
from farna.core.check_engine.policy_gate_escalation import (
    PolicyGateEscalationRequiredError,
    find_matching_escalation_exemption,
)
from farna.core.pipeline_engine.diff_policy_wiring import (
    DiffPolicyCheckContext,
    resolve_run_diff_policy_changed_set,
)
from farna.credential_redaction import REDACTED_VALUE, scrub_credentials, scrub_text_credentials
from farna.db.models.check_result import CheckResult as CheckResultModel
from farna.db.rls import set_rls_execution_context, set_rls_org


@dataclass
class CheckDefDTO:
    """Per-check DTO consumed by CheckEngine.evaluate() and run_checks_persist_before_decide.

    After the FAR-1100 cutover this is built from ``Check`` + ``PolicyGate``
    (not from ``CheckDefinition``).  The ``failure_behaviour`` field is populated
    from ``PolicyGate.action`` when a gate exists, defaulting to ``"warn"``
    when no gate is present (guardrail-typed Checks and any check whose binding
    was rejected during backfill).

    Attribute names are identical to the previous Pydantic ``CheckDefinition``
    alias so that existing tests (which pass Pydantic DTOs or duck-typed
    objects as the DTO) continue to work — the engine and helpers only read
    attributes by name.

    PolicyGate metadata (FAR-1102 chunk 4): when a PolicyGate is present for
    this check, ``policy_gate_id``, ``policy_gate_version``, and
    ``policy_gate_node_id`` carry the gate's own identity for decision-record
    construction.  These are ``None`` when no gate exists (guardrail-typed
    Checks, backfill-rejected bindings).
    """

    id: uuid.UUID
    org_id: uuid.UUID
    pipeline_id: uuid.UUID | None = None
    node_id: str | None = None
    name: str = ""
    check_type: str = "regex"
    config: dict[str, Any] = field(default_factory=dict)
    failure_behaviour: str = "warn"
    pass_threshold: Decimal | float | None = None
    suite_id: str | None = None
    version: int = 1

    # PolicyGate metadata (FAR-1102 chunk 4) — None when no gate exists.
    policy_gate_id: uuid.UUID | None = None
    policy_gate_version: int | None = None
    policy_gate_node_id: uuid.UUID | None = None
    # FAR-939 chunk 12, extended by FAR-1749 — the governing gate's
    # evaluation mode (``policy_gates.evaluation_mode``): ``"automatic"``
    # (current behaviour) or ``"human"`` (the human's HITL decision is the
    # gate's evaluation result). ``None`` when no gate governs this check.
    # Read once at DTO assembly (run start) and run-frozen for the run's
    # duration: the snapshot PIN carries the run-start mode for every
    # pinned gate (FAR-1749), so a live flip in EITHER direction does not
    # affect an in-flight run. The fire-time stamp on the HITL claim still
    # covers the already-fired gate and legacy pins. A live DISABLE (or a
    # replaced gate) still wins for an in-flight run — operator control can
    # remove, never add or alter, a gate. Operator-facing limitation:
    # tightening an in-flight run (automatic -> human) requires cancelling
    # and restarting it; that total freeze is the FAR-1749 design.
    policy_gate_evaluation_mode: str | None = None


def is_blocking_check_dto(dto: Any) -> bool:
    """True for a node-scoped check that must run as a graph block barrier (ADR 078).

    Guardrail-typed defs are interception-owned (output/loop interception runs
    them at the output seam), and human-governed policy checks are decided by
    their HITL gate, so neither compiles an automated check barrier. Only an
    automatic ``failure_behaviour='block'`` check is barrier-owned.
    """
    if str(getattr(dto, "check_type", "")) == "guardrail":
        return False
    if getattr(dto, "policy_gate_evaluation_mode", None) == "human":
        return False
    return getattr(dto, "failure_behaviour", None) == "block"


_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Metrics — OTel counters for persistence failures and suite completeness
# ---------------------------------------------------------------------------
_check_result_persist_failures_total: Any = None
_decision_record_persist_failures_total: Any = None


def _get_otel_meter() -> Any:
    """Return the ``modulo.pipeline_engine`` meter, or ``None``."""
    try:
        from opentelemetry import metrics as _otel_metrics

        provider = _otel_metrics.get_meter_provider()
        if provider is None:
            return None
        return provider.get_meter("modulo.pipeline_engine", version="0.1.0")
    except Exception:
        return None


def _ensure_metrics() -> None:
    """Lazily initialise the persistence-failure counters (idempotent)."""
    global _check_result_persist_failures_total, _decision_record_persist_failures_total
    if _check_result_persist_failures_total is not None and _decision_record_persist_failures_total is not None:
        return
    meter = _get_otel_meter()
    if meter is None:
        return
    if _check_result_persist_failures_total is None:
        _check_result_persist_failures_total = meter.create_counter(
            name="modulo_check_result_persist_failures_total",
            description="CheckResult persistence failures, by failure_behaviour",
            unit="1",
        )
    if _decision_record_persist_failures_total is None:
        _decision_record_persist_failures_total = meter.create_counter(
            name="modulo_policy_gate_decision_persistence_failures_total",
            description="PolicyGateDecision persistence failures, by resolved_action and failure_class",
            unit="1",
        )


def _record_persist_failure(*, failure_behaviour: str) -> None:
    """Best-effort counter increment on a persistence failure."""
    try:
        _ensure_metrics()
        if _check_result_persist_failures_total is not None:
            _check_result_persist_failures_total.add(1, {"failure_behaviour": failure_behaviour})
    except Exception:
        _log.warning("check_persist_order.metrics_unavailable", exc_info=True)


# ---------------------------------------------------------------------------
# FAR-1102 chunk 4: decision-record persistence helpers
# ---------------------------------------------------------------------------


def _classify_persistence_failure(exc: BaseException) -> str:
    """Classify a decision-record persistence failure as ``referential`` or ``transient``.

    A referential failure is an ``IntegrityError`` whose constraint name
    (extracted via the shared ``_extract_constraint_name`` helper which
    handles asyncpg ``exc.orig`` and message parsing) matches one of the
    two composite FK constraint names on ``policy_gate_decisions``.
    Everything else is transient.
    """
    from sqlalchemy.exc import IntegrityError

    if isinstance(exc, IntegrityError):
        from farna.db.crud.policy_gate_decision import (
            _DECISION_FK_CONSTRAINTS,
            _extract_constraint_name,
        )

        constraint_name = _extract_constraint_name(exc)
        if constraint_name is not None:
            if constraint_name in _DECISION_FK_CONSTRAINTS:
                return "referential"
            # Substring fallback for exact name unavailable (e.g. some drivers)
            lower = constraint_name.lower()
            if "policy_gate_decision" in lower:
                return "referential"
    return "transient"


def _record_decision_persist_failure(*, resolved_action: str, failure_class: str) -> None:
    """Best-effort counter increment on a decision-record persistence failure."""
    try:
        _ensure_metrics()
        if _decision_record_persist_failures_total is not None:
            _decision_record_persist_failures_total.add(
                1,
                {"resolved_action": resolved_action, "failure_class": failure_class},
            )
    except Exception:
        _log.warning("check_persist_order.metrics_unavailable", exc_info=True)


async def _persist_decision_row(
    snapshot: CheckPolicySnapshot,
    outcome: Any,
    run_id: uuid.UUID,
    *,
    session_factory: SessionFactory,
    org_id: uuid.UUID,
) -> None:
    """Persist a PolicyGateDecision row in its own savepoint (fail-OPEN).

    The decision has ALREADY been made and is already propagating.  A
    failure to persist the record must NEVER block, delay, or reverse
    the decision.  This is the OPPOSITE of CheckResult persistence
    (which is fail-CLOSED for block gates, per chunk 2).

    ``CancelledError`` propagates — a cancelled run's missing record
    is acceptable.
    """
    decision_row = build_decision_row(snapshot, outcome, run_id)
    try:
        async with session_factory() as session, session.begin(), session.begin_nested():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            session.add(decision_row)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure_class = _classify_persistence_failure(exc)
        if failure_class == "referential":
            from farna.db.crud.policy_gate_decision import _extract_constraint_name

            _log.exception(
                "policy_gate_decision.persist_failed_referential",
                extra={
                    "policy_gate_id": str(snapshot.policy_gate.id),
                    "check_id": str(snapshot.check.id),
                    "run_id": str(run_id),
                    "resolved_action": outcome.action,
                    "organisation_id": str(snapshot.policy_gate.organisation_id),
                    "constraint_name": _extract_constraint_name(exc),
                    "exception_message": str(exc),
                    "failure_class": "referential",
                },
            )
        else:
            _log.warning(
                "policy_gate_decision.persist_failed",
                extra={
                    "policy_gate_id": str(snapshot.policy_gate.id),
                    "run_id": str(run_id),
                    "resolved_action": outcome.action,
                    "failure_class": "transient",
                },
            )
        _record_decision_persist_failure(
            resolved_action=outcome.action,
            failure_class=failure_class,
        )
        # The decision propagates normally — the failure is logged, not raised.


# ---------------------------------------------------------------------------
# Shared per-check helper
# ---------------------------------------------------------------------------

# Type alias for the session-factory callable.  Matches the signature used
# by both the executor and the node-runner: ``session_factory()`` returns an
# async context manager yielding an ``AsyncSession``.
SessionFactory = Callable[[], Any]

ChangedSetResolver = Callable[[CheckDefDTO, Any], Awaitable[DiffPolicyCheckContext | None]]


# ---------------------------------------------------------------------------
# Per-phase helpers for run_checks_persist_before_decide (S3776 structural
# extraction).  The phases are extracted WITHOUT changing the per-check
# interleaving: each loop iteration still runs compute → persist → decision
# record → decide, and a block on check N still prevents check N+1 from being
# computed at all.
# ---------------------------------------------------------------------------


#: Sentinel for "no pre-resolved judge was supplied".
_UNRESOLVED: Any = object()


def _compute_check_result(
    check_def: CheckDefDTO,
    *,
    engine: CheckEngine,
    compute_run_id: uuid.UUID,
    resolve_check_target: Callable[[CheckDefDTO], Any],
    resolve_model_judge: Callable[[CheckDefDTO], ModelJudgeCallable | None],
    on_check_result: Callable[[CheckDefDTO, EngineCheckResult], None] | None,
    resolved_judge: Any = _UNRESOLVED,
    changed_set: Any = None,
    resolved_target: Any = _UNRESOLVED,
) -> EngineCheckResult:
    """Phase 1 — compute the check result (never raises ``CheckBlockedError``)."""
    judge = resolve_model_judge(check_def) if resolved_judge is _UNRESOLVED else resolved_judge
    check_target = resolve_check_target(check_def) if resolved_target is _UNRESOLVED else resolved_target
    check_result = engine.evaluate_result(
        check_target,
        check_def,  # type: ignore[arg-type]  # CheckDefDTO duck-types CheckDefinition
        run_id=compute_run_id,
        model_judge_callable=judge,
        changed_set=changed_set,
    )
    # Per-check structured log callback (Defect 3 fix).
    if on_check_result is not None:
        on_check_result(check_def, check_result)
    return check_result


async def _compute_check_result_async(
    check_def: CheckDefDTO,
    *,
    engine: CheckEngine,
    compute_run_id: uuid.UUID,
    resolve_check_target: Callable[[CheckDefDTO], Any],
    judge: Any,
    on_check_result: Callable[[CheckDefDTO, EngineCheckResult], None] | None,
    changed_set: Any = None,
    resolved_target: Any = _UNRESOLVED,
) -> EngineCheckResult:
    """Phase 1 for an async-capable judge — awaited on the caller's own loop.

    The pipeline post-node and HITL gate loops both run inside ``asyncio``, so
    an async judge needs no sync bridge and no worker thread. A judge without
    ``ajudge`` never reaches here (the loop keeps the sync path).
    """
    check_target = resolve_check_target(check_def) if resolved_target is _UNRESOLVED else resolved_target
    check_result = await engine.evaluate_result_async(
        check_target,
        check_def,  # type: ignore[arg-type]  # CheckDefDTO duck-types CheckDefinition
        run_id=compute_run_id,
        model_judge_callable=judge,
        changed_set=changed_set,
    )
    if on_check_result is not None:
        on_check_result(check_def, check_result)
    return check_result


async def _persist_check_outcome(
    check_def: CheckDefDTO,
    check_result: EngineCheckResult,
    *,
    session_factory: SessionFactory,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    node_id: str | None,
    diff_policy_context: DiffPolicyCheckContext | None = None,
    diff_policy_outcome: DiffPolicyOutcome | None = None,
) -> tuple[bool, uuid.UUID | None]:
    """Phase 2 — persist one ``CheckResult`` row in its own transaction.

    Returns ``(True, row_id)`` on success.  On persistence failure
    (spec §4.1): a ``block`` OR ``escalate`` check raises ``CheckBlockedError``
    carrying the machine-parseable persistence-failure marker (an escalation
    needs a durable evaluation result to ground the human decision, so it fails
    closed); a ``warn`` check returns ``(False, None)`` (fail-open — the caller
    skips the decision record and decide steps for this check).
    ``CancelledError`` propagates untouched.

    ``row_id`` may be ``None`` on success when the backend has not
    populated the row's ``id`` yet (e.g. mock sessions in tests) — a
    successful persist must NOT be mistaken for the warn-fail-open
    outcome, which is why the boolean is returned alongside.
    """
    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            node_uuid: uuid.UUID | None = uuid.UUID(check_def.node_id) if check_def.node_id else None
            verdict = check_result.judge_verdict
            judge_result_json: dict[str, Any] | None = None
            if verdict is not None:
                scrubbed_judge, _changed = scrub_credentials(verdict.to_json(), sentinel=REDACTED_VALUE, scrub_keys=True)
                judge_result_json = scrubbed_judge
            check_result_row = CheckResultModel(
                organisation_id=org_id,
                run_id=run_id,
                node_id=node_uuid,
                check_id=check_def.id,
                check_definition_version=check_def.version,
                # ``outcome`` is the truth; ``passed`` is its compatibility
                # projection (ADR 066 D5). ``score`` is NULL on error.
                outcome=check_result.outcome.value,
                passed=check_result.passed,
                score=check_result.score,
                judge_result_json=judge_result_json,
                judge_confidence_kind=(verdict.confidence_kind.value if verdict is not None else None),
                error_code=(verdict.error_code.value if verdict is not None and verdict.error_code is not None else None),
                detail=scrub_text_credentials(check_result.detail) or "",
            )
            session.add(check_result_row)
            await session.flush()
            if diff_policy_context is not None:
                if diff_policy_context.skip_evidence:
                    _log.warning(
                        "check_persist_order.changed_set_evidence_skipped",
                        extra={"check_id": str(check_def.id), "run_id": str(run_id)},
                    )
                else:
                    record_changed_set_evidence(
                        session,
                        organisation_id=org_id,
                        run_id=run_id,
                        resolved=diff_policy_context.resolved,
                        outcome=diff_policy_outcome,
                        owner_team_id=diff_policy_context.owner_team_id,
                        check_id=check_def.id,
                        node_id=node_id or check_def.node_id,
                    )
            # Capture the id for decision-record construction.
            return True, check_result_row.id
    except asyncio.CancelledError:
        raise
    except Exception:
        # --- Persistence failure (spec §4.1) -------------------
        failure_behaviour = check_def.failure_behaviour
        _log.exception(
            "check_persist_order.persist_failed",
            extra={
                "node_id": node_id,
                "check_name": check_def.name,
                "check_id": str(check_def.id),
                "failure_behaviour": failure_behaviour,
                "outcome": "persistence_failure",
            },
        )
        _record_persist_failure(failure_behaviour=failure_behaviour)

        if failure_behaviour in ("block", "escalate"):
            # Halt with the EXISTING block control-flow identity
            # (check_blocked).  The distinction lives in the detail
            # channel: a machine-parseable persistence-failure marker.
            marker = json.dumps(
                {
                    "persistence_failure": True,
                    "check_id": str(check_def.id),
                    "failure_behaviour": failure_behaviour,
                }
            )
            raise CheckBlockedError(check_def.name, marker) from None
        # warn → log and continue (fail-open); the next check is
        # still processed.
        return False, None


async def _persist_policy_gate_decision(
    check_def: CheckDefDTO,
    check_result: EngineCheckResult,
    check_result_id: uuid.UUID | None,
    *,
    session_factory: SessionFactory,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
) -> None:
    """Phase 2.5 — persist the PolicyGateDecision audit record (fail-OPEN).

    A no-op when no PolicyGate exists for this check.  The decision is
    resolved by ``resolve_policy_gate``; the row is persisted via
    ``_persist_decision_row`` whose fail-OPEN wrapper is the opposite of
    CheckResult persistence (fail-CLOSED for block gates).
    """
    if check_def.policy_gate_id is None:
        return
    if check_def.policy_gate_node_id is None:
        _log.warning(
            "check_persist_order.policy_gate_node_id_missing",
            extra={
                "check_id": str(check_def.id),
                "policy_gate_id": str(check_def.policy_gate_id),
                "check_name": check_def.name,
            },
        )
    snapshot = CheckPolicySnapshot(
        policy_gate=PolicyGateView(
            id=check_def.policy_gate_id,
            organisation_id=check_def.org_id,
            version=check_def.policy_gate_version or 1,
            node_id=check_def.policy_gate_node_id or uuid.uuid4(),
            action=check_def.failure_behaviour,
        ),
        check=CheckView(
            id=check_def.id,
            organisation_id=check_def.org_id,
            node_id=uuid.UUID(check_def.node_id) if check_def.node_id else None,
            check_type=check_def.check_type,
            deleted_at=None,
        ),
        check_result=CheckResultView(
            id=check_result_id,
            passed=check_result.passed,
        )
        if check_result_id is not None
        else None,
    )
    outcome = resolve_policy_gate(snapshot)
    await _persist_decision_row(
        snapshot,
        outcome,
        run_id,
        session_factory=session_factory,
        org_id=org_id,
    )


def _decide_after_persist(
    check_def: CheckDefDTO,
    check_result: EngineCheckResult,
    *,
    node_id: str | None,
    check_result_id: uuid.UUID | None = None,
) -> None:
    """Phase 3 — decide (after successful persistence).

    ``block`` raises ``CheckBlockedError``; ``escalate`` raises
    ``PolicyGateEscalationRequiredError`` (routing transition — the caller suspends
    through the shared HITL escalation path). An ``escalate`` gate with no
    governing ``policy_gate_id`` cannot be routed to a human, so it fails
    closed rather than silently continuing.
    """
    _log.debug(
        "check_persist_order.persisted",
        extra={
            "check_name": check_def.name,
            "check_id": str(check_def.id),
            "node_id": node_id,
            "passed": check_result.passed,
            "outcome": check_result.outcome.value,
        },
    )
    if check_result.passed:
        return
    if check_def.failure_behaviour == "block":
        raise CheckBlockedError(check_def.name, check_result.detail)
    if check_def.failure_behaviour == "escalate":
        if check_def.policy_gate_id is None:
            # No gate to route the escalation through — fail closed.
            raise CheckBlockedError(check_def.name, check_result.detail)
        raise PolicyGateEscalationRequiredError(
            node_id=str(check_def.node_id or node_id or ""),
            policy_gate_id=str(check_def.policy_gate_id),
            check_id=str(check_def.id),
            check_name=check_def.name,
            check_result_id=str(check_result_id) if check_result_id is not None else None,
            detail=check_result.detail,
        )


def _skip_check_def(
    check_def: CheckDefDTO,
    *,
    node_id: str | None,
    run_id: uuid.UUID | None,
    approved_escalations: Sequence[Any],
) -> bool:
    if str(check_def.check_type) == "guardrail":
        _log.warning(
            "checks.guardrail_typed_def_skipped_in_check_loop",
            extra={"check_name": check_def.name, "node_id": node_id},
        )
        return True
    if getattr(check_def, "policy_gate_evaluation_mode", None) == "human":
        _log.info(
            "checks.human_governed_check_skipped",
            extra={
                "check_name": check_def.name,
                "check_id": str(check_def.id),
                "node_id": node_id,
                "policy_gate_id": str(check_def.policy_gate_id),
            },
        )
        return True
    if check_def.failure_behaviour != "escalate" or not approved_escalations:
        return False
    escalation_node_id = str(check_def.node_id or node_id or "")
    exemption = find_matching_escalation_exemption(
        approved_escalations,
        run_id=run_id,
        policy_gate_id=check_def.policy_gate_id,
        check_id=check_def.id,
        node_id=escalation_node_id,
    )
    if exemption is None:
        return False
    _log.info(
        "checks.policy_gate_escalation_exempted",
        extra={
            "check_name": check_def.name,
            "check_id": str(check_def.id),
            "node_id": escalation_node_id,
            "policy_gate_id": str(check_def.policy_gate_id),
            "review_id": exemption.review_id,
        },
    )
    return True


async def _compute_check_outcome(
    check_def: CheckDefDTO,
    *,
    engine: CheckEngine,
    compute_run_id: uuid.UUID,
    resolve_check_target: Callable[[CheckDefDTO], Any],
    resolve_model_judge: Callable[[CheckDefDTO], ModelJudgeCallable | None],
    on_check_result: Callable[[CheckDefDTO, EngineCheckResult], None] | None,
    changed_set: Any = None,
    resolved_target: Any = _UNRESOLVED,
) -> EngineCheckResult:
    resolved_judge = resolve_model_judge(check_def)
    if hasattr(resolved_judge, "ajudge"):
        return await _compute_check_result_async(
            check_def,
            engine=engine,
            compute_run_id=compute_run_id,
            resolve_check_target=resolve_check_target,
            judge=resolved_judge,
            on_check_result=on_check_result,
            changed_set=changed_set,
            resolved_target=resolved_target,
        )
    return _compute_check_result(
        check_def,
        engine=engine,
        compute_run_id=compute_run_id,
        resolve_check_target=resolve_check_target,
        resolve_model_judge=resolve_model_judge,
        on_check_result=on_check_result,
        resolved_judge=resolved_judge,
        changed_set=changed_set,
        resolved_target=resolved_target,
    )


async def _persist_check_result_if_enabled(
    check_def: CheckDefDTO,
    check_result: EngineCheckResult,
    *,
    can_persist: bool,
    session_factory: SessionFactory | None,
    org_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    node_id: str | None,
    diff_policy_context: DiffPolicyCheckContext | None = None,
    diff_policy_outcome: DiffPolicyOutcome | None = None,
) -> tuple[bool, uuid.UUID | None]:
    if not can_persist:
        return True, None
    assert session_factory is not None
    assert org_id is not None
    assert run_id is not None
    persisted, persisted_id = await _persist_check_outcome(
        check_def,
        check_result,
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        diff_policy_context=diff_policy_context,
        diff_policy_outcome=diff_policy_outcome,
    )
    if not persisted:
        return False, None
    await _persist_policy_gate_decision(
        check_def,
        check_result,
        persisted_id,
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
    )
    return True, persisted_id


async def run_checks_persist_before_decide(
    *,
    check_defs: Sequence[CheckDefDTO],
    resolve_check_target: Callable[[CheckDefDTO], Any],
    run_id: uuid.UUID | None = None,
    org_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    node_id: str | None = None,
    resolve_model_judge: Callable[[CheckDefDTO], ModelJudgeCallable | None],
    on_check_result: Callable[[CheckDefDTO, EngineCheckResult], None] | None = None,
    approved_escalations: Sequence[Any] = (),
    resolve_changed_set: ChangedSetResolver | None = None,
) -> dict[str, EngineCheckResult]:
    """Per-check compute→persist→decide loop (shared by both call sites).

    Each check is processed independently:
      1. Compute via ``CheckEngine.evaluate_result`` (never raises
         ``CheckBlockedError``).
      2. Persist one ``CheckResult`` row in its **own** transaction (per-check
         commit).  RLS org and execution context are re-set inside every
         transaction.
      3. Decide — raise ``CheckBlockedError`` if the check failed and its
         ``failure_behaviour == "block"``.

    When ``session_factory`` is ``None``, ``org_id`` is ``None``, or
    ``run_id`` is ``None``, only the compute and decide steps run —
    persistence is skipped (matching the legacy no-persistence path when
    no session or run id is available).

    Persistence-failure handling (spec §4.1):
      - **block gate** → halt with the existing ``check_blocked`` error code.
        The error detail carries a machine-parseable persistence-failure
        marker (JSON ``{"persistence_failure": true, "check_id": "...",
        "failure_behaviour": "block"}``).
      - **warn gate** → log and continue (fail-open); the next check is
        still processed.

    The helper **always opens its own session** via ``session_factory()``
    (spec §3.7.1 — the HITL call site has an ambient-transaction hazard).

    Args:
        check_defs: Check definitions to process sequentially.
        resolve_check_target: Callback ``check_def → Any`` that resolves the
            check target for each definition.  The executor ignores the
            check_def and returns a pre-resolved target; the node-runner
            calls ``_resolve_gate_check_target`` per check.
        run_id: Pipeline run ID.  When ``None``, persistence is skipped
            (no fabricated run id — the absence is intentional).
        org_id: Organisation ID (for RLS context).  When ``None``,
            persistence is skipped.
        session_factory: Callable returning an async context manager for
            ``AsyncSession``.  When ``None``, persistence is skipped.
        node_id: Graph node id (for logging / DB row).
        resolve_model_judge: REQUIRED callback ``check_def → ModelJudgeCallable | None``
            (FAR-1652: previously optional, so a call site that simply forgot
            it silently fail-closed every ``model_judge`` check to 0.0 — the
            exact FAR-315 symptom). Both call sites pass
            ``llm_judge.resolve_model_judge_callable``: the executor's
            post-node path (FAR-315) and the node-runner HITL-gate path
            (FAR-307) — each resolves a real judge callable from
            ``check_def.config["model_backend_id"]`` via the
            ModelBackendHub. A call site that genuinely has no hub passes an
            explicit ``lambda check_def: None`` so the omission is visible.
        on_check_result: Optional per-check callback invoked after each check
            is computed.  Signature: ``(check_def, result) → None``.
            Each call site passes its own callback to emit the appropriate
            structured log event.
        approved_escalations: Human-approved one-shot exemptions
            (:class:`PolicyGateEscalationExemption` instances or their
            evidence dicts). A failing ``escalate`` check matching an exemption
            (run + gate + check + node) is skipped before compute — the
            capability exemption means the evaluation is not re-escalated.
        resolve_changed_set: Optional resolver for a ``diff_policy`` check's
            changed-set context; defaults to resolving the run's observed
            (GitHub) or agent-reported changed set.

    Returns:
        Name→result mapping for all checks that were *computed* (including
        those that triggered a block — their result is persisted before
        the exception).

    Raises:
        CheckBlockedError: When a ``block`` check fails and persistence
            succeeds.  Also raised on persistence failure for a ``block`` or
            ``escalate`` check (the detail carries the persistence-failure
            marker), and for an ``escalate`` gate with no ``policy_gate_id``.
        PolicyGateEscalationRequiredError: When an ``escalate`` check fails and is
            not covered by an approved exemption — the caller suspends the run
            through the shared HITL escalation path.
    """
    engine = CheckEngine()
    results: dict[str, EngineCheckResult] = {}
    can_persist = session_factory is not None and org_id is not None and run_id is not None

    async def _default_changed_set_resolver(_check_def: CheckDefDTO, output: Any) -> DiffPolicyCheckContext | None:
        return await resolve_run_diff_policy_changed_set(
            output=output,
            run_id=run_id,
            org_id=org_id,
            session_factory=session_factory,
        )

    changed_set_resolver: ChangedSetResolver = resolve_changed_set or _default_changed_set_resolver
    # Use a stable UUID for the engine compute call when no run_id is
    # available — the engine needs a run_id parameter, but we must NOT
    # use it for persistence (Defect 2 fix: absent run_id ⇒ no persist).
    compute_run_id = run_id if run_id is not None else uuid.uuid4()

    for check_def in check_defs:
        if _skip_check_def(check_def, node_id=node_id, run_id=run_id, approved_escalations=approved_escalations):
            continue

        diff_policy_context: DiffPolicyCheckContext | None = None
        changed_set: Any = None
        resolved_target: Any = _UNRESOLVED
        if str(check_def.check_type) == "diff_policy":
            resolved_target = resolve_check_target(check_def)
            diff_policy_context = await changed_set_resolver(check_def, resolved_target)
            changed_set = diff_policy_context.resolved if diff_policy_context is not None else None

        check_result = await _compute_check_outcome(
            check_def,
            engine=engine,
            compute_run_id=compute_run_id,
            resolve_check_target=resolve_check_target,
            resolve_model_judge=resolve_model_judge,
            on_check_result=on_check_result,
            changed_set=changed_set,
            resolved_target=resolved_target,
        )
        results[check_def.name] = check_result

        persisted, check_result_id = await _persist_check_result_if_enabled(
            check_def,
            check_result,
            can_persist=can_persist,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            diff_policy_context=diff_policy_context,
            diff_policy_outcome=getattr(check_result, "diff_policy_outcome", None),
        )
        if not persisted:
            continue
        _decide_after_persist(
            check_def,
            check_result,
            node_id=node_id,
            check_result_id=check_result_id,
        )

    return results
