"""Shared redirect helper for check-definition writes (FAR-1101, chunk 3b).

Every write path (REST create/update, MCP create/update, feedback publish)
passes through :func:`create_or_update_check` which constructs an ``Check``
row and (where appropriate) a ``PolicyGate`` row, then persists them.

Version stamping (FAR-382) lives inside the helper:
  - create → ``version=1``
  - update (``existing_check_id`` given) → bump ``version``, snapshot ``pre_version_raw``

The guardrail config-vocabulary validator (:func:`validate_guardrail_request`)
is consolidated here as the single shared validator; the FAR-209 Track B
binding guard (:func:`_reject_unbound_output_point_guardrail`) sits beside it
so EVERY authoring path (REST, MCP, feedback publish, config-as-code) fails
closed on an unenforceable output-point row.  The ``failure_behaviour``
parameter was retired from the public surface in FAR-1103 chunk 5a.
"""

from __future__ import annotations

import dataclasses
import logging
import uuid
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.check_engine.builtin_operators import (
    BuiltinOperatorConfigError,
    get_builtin_operator,
)
from farna.core.check_engine.changed_sets import DiffPolicyConfig, DiffPolicyConfigError
from farna.core.check_engine.policy_gate import (
    validate_binding,
)
from farna.core.check_engine.typed_judge import (
    CODE_BACKEND_NOT_ACTIVE,
    CODE_BACKEND_NOT_FOUND,
    CODE_BACKEND_NOT_ORG_OWNED,
    CODE_INVALID,
    JudgeConfigWriteError,
    is_typed_judge_config,
    reject_legacy_judge_write,
)
from farna.core.feature_flags import resolve_typed_judge
from farna.core.guardrails import loop_selector_error

if TYPE_CHECKING:
    from farna.db.models.check import Check

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Guardrail config-vocabulary validator (consolidated from api/routes/checks.py)
# ---------------------------------------------------------------------------


def _reject_invalid_action(config_json: dict[str, Any]) -> None:
    """Reject a guardrail action outside the config vocabulary."""
    action = config_json.get("action")
    if action is not None and action not in ("observe", "warn", "block", "redact", "escalate"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Guardrail action must be one of observe|warn|block|redact|escalate (got {action!r}).",
        )


def _reject_invalid_interception_point(config_json: dict[str, Any]) -> None:
    """Reject an unknown interception-point seam (FAR-209 Track B).

    An unknown seam value must never silently bind — the engine's
    input-passthrough/output-strict split would strand it.
    """
    interception_point = config_json.get("interception_point")
    if interception_point is not None and interception_point not in ("input", "output", "loop"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(f"Guardrail interception_point must be one of input|output|loop (got {interception_point!r})."),
        )


def _reject_invalid_loop_selector(config_json: dict[str, Any]) -> None:
    selector = config_json.get("selector")
    if selector is None:
        return
    error = loop_selector_error(selector)
    if error is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Guardrail {error}.",
        )
    point = config_json.get("interception_point")
    if point != "loop":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Guardrail selector requires interception_point='loop'.",
        )


def _reject_invalid_detection_type(config_json: dict[str, Any]) -> None:
    """Reject a top-level detection type outside regex|json_schema."""
    detection_type = config_json.get("type")
    if detection_type is not None and detection_type not in ("regex", "json_schema"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Guardrail detection must be regex|json_schema (got {detection_type!r}).",
        )


def _reject_invalid_detection_envelope(config_json: dict[str, Any]) -> None:
    """Reject a nested detection-envelope type outside regex|json_schema (PRD §8.17)."""
    envelope = config_json.get("detection")
    if isinstance(envelope, dict):
        env_type = envelope.get("type")
        if env_type is not None and env_type not in ("regex", "json_schema"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Guardrail detection envelope type must be regex|json_schema (got {env_type!r}).",
            )


def _reject_destroy_without_pepper(config_json: dict[str, Any]) -> None:
    """Reject a destroy-redaction rule with no configured deployment pepper (FAR-209 Track B).

    The config-as-code propose path enforces this (``_validate_config_item``)
    but the graph-save authoring paths did not, so a destroy rule could be
    authored with the pepper unset and only fail (closed) at the runtime edge.
    Reject at authoring here too. Checked regardless of ``action`` (mirroring
    ``_validate_config_item``); a non-list ``redaction`` is left to shape-level
    validation elsewhere.
    """
    redaction = config_json.get("redaction")
    if isinstance(redaction, list):
        from farna.core.guardrails import FieldRedactionMode
        from farna.core.guardrails.redaction_mode import resolve_guardrail_destroy_pepper

        if any(isinstance(rule, dict) and rule.get("mode") == FieldRedactionMode.DESTROY for rule in redaction) and not resolve_guardrail_destroy_pepper():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=("Guardrail destroy redaction mode requires the guardrail_destroy_pepper setting to be configured."),
            )


def validate_guardrail_request(
    *,
    check_type: str,
    config_json: dict[str, Any] | None,
) -> None:
    """Graph-save validation for guardrail definitions (FAR-208 item 5).

    Six checks.  The ``failure_behaviour`` parameter was retired from the
    public surface in FAR-1103 chunk 5a.

    1. ``config_json.action`` not in ``("observe", "warn", "block", "redact", "escalate")`` → reject.
    2. Top-level ``config_json.type`` not in ``("regex", "json_schema")`` → reject.
    3. Nested ``config_json.detection.type`` not in ``("regex", "json_schema")`` → reject.
    4. ``config_json.interception_point`` (FAR-209 Track B) not in
       ``("input", "output", "loop")`` → reject (an unknown seam value must
       never silently bind — the engine's input-passthrough/output-strict
       split would strand it).
    5. ``config_json.selector`` malformed, containing unknown keys, or paired
       with a non-``loop`` interception point → reject.
    6. A ``destroy`` redaction rule with no configured deployment pepper
       (FAR-209 Track B) → reject, mirroring the config-as-code propose path
       (``_validate_config_item``) so the graph-save authoring paths fail
       closed at authoring time too.

    Raises :class:`fastapi.HTTPException` (422) on violation.
    """
    if check_type != "guardrail":
        return

    if config_json is None:
        return

    _reject_invalid_action(config_json)
    _reject_invalid_interception_point(config_json)
    _reject_invalid_loop_selector(config_json)
    _reject_invalid_detection_type(config_json)
    _reject_invalid_detection_envelope(config_json)
    _reject_destroy_without_pepper(config_json)


def validate_diff_policy_request(
    *,
    check_type: str,
    config_json: dict[str, Any] | None,
) -> None:
    if check_type != "diff_policy":
        return
    if config_json is not None and not isinstance(config_json, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"diff_policy config must be an object, got {type(config_json).__name__}",
        )
    try:
        DiffPolicyConfig.from_mapping(config_json if config_json is not None else {})
    except DiffPolicyConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"diff_policy config is malformed: {exc}",
        ) from None


def validate_builtin_operator_request(
    *,
    check_type: str,
    config_json: dict[str, Any] | None,
) -> None:
    """Reject a malformed built-in operator ``function_config`` with HTTP 422.

    Applies to ``custom_function`` checks that name a shipped built-in operator;
    unknown function names are left untouched.

    Raises :class:`fastapi.HTTPException` (422) on violation.
    """
    if check_type != "custom_function":
        return
    config = config_json if isinstance(config_json, dict) else {}
    function_name = config.get("function")
    if not isinstance(function_name, str):
        return
    operator = get_builtin_operator(function_name)
    if operator is None:
        return
    try:
        operator.validate(config.get("function_config", {}))
    except BuiltinOperatorConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None


# ---------------------------------------------------------------------------
# Judge config chokepoint (ADR 066 D8)
# ---------------------------------------------------------------------------


def _typed_backend_refs(config_json: dict[str, Any]) -> list[Any]:
    """Every model-backend id a typed config references (backing + cascade).

    Both are resolved at WRITE time (ADR 066 D4): a definition that names a
    missing / inactive / another org's backend must be rejected with a typed
    422 rather than discovered as an execution error later.
    """
    refs: list[Any] = []
    backing = config_json.get("backing")
    if isinstance(backing, dict) and backing.get("kind") == "model_backend":
        refs.append(backing.get("model_backend_id"))
    cascade = config_json.get("cascade")
    if isinstance(cascade, dict):
        escalate_to = cascade.get("escalate_to")
        if isinstance(escalate_to, dict) and escalate_to.get("kind") == "model_backend":
            refs.append(escalate_to.get("model_backend_id"))
    return [ref for ref in refs if ref]


def _backend_not_found(backend_id: Any) -> JudgeConfigWriteError:
    return JudgeConfigWriteError(
        CODE_BACKEND_NOT_FOUND,
        f"model backend {backend_id!r} does not exist in this organisation",
        hint="Pick an existing active model backend for the judge backing.",
    )


def _backend_not_org_owned(backend_id: Any) -> JudgeConfigWriteError:
    return JudgeConfigWriteError(
        CODE_BACKEND_NOT_ORG_OWNED,
        f"model backend {backend_id!r} belongs to another organisation",
        hint="A judge may only use this organisation's model backends (ADR 066 D16).",
    )


def _backend_not_active(backend_id: Any) -> JudgeConfigWriteError:
    return JudgeConfigWriteError(
        CODE_BACKEND_NOT_ACTIVE,
        f"model backend {backend_id!r} is not active",
        hint="Activate the model backend (or pick another) before using it as a judge.",
    )


def _decision_model_backing_config(config_json: dict[str, Any]) -> dict[str, Any] | None:
    """Return the typed config's decision-model backing, when it selects one."""
    backing = config_json.get("backing")
    if isinstance(backing, dict) and backing.get("kind") == "decision_model":
        return backing
    return None


async def _resolve_decision_model_backing(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    backing: dict[str, Any],
) -> None:
    """Verify an active org registry row exists for a decision-model backing."""
    from farna.db.models.typed_judge_backend import TypedJudgeBackend

    raw_vendor = backing.get("vendor")
    raw_class = backing.get("model_class")
    vendor = raw_vendor.strip().lower() if isinstance(raw_vendor, str) and raw_vendor.strip() else "jev"
    model_class = raw_class.strip().lower() if isinstance(raw_class, str) and raw_class.strip() else "system_one"
    if vendor != "jev" or model_class != "system_one":
        raise JudgeConfigWriteError(
            CODE_BACKEND_NOT_FOUND,
            f"unsupported decision-model judge backing (vendor={vendor!r}, model_class={model_class!r}); the judge backend registry supports vendor 'jev' with model class 'system_one'",
            hint="Create an active decision-model judge backend in the registry for vendor 'jev' and model class 'system_one'.",
        )
    rows = list(
        (
            await session.execute(
                select(TypedJudgeBackend).where(
                    TypedJudgeBackend.organisation_id == org_id,
                    TypedJudgeBackend.kind == "decision_model",
                    TypedJudgeBackend.vendor == vendor,
                    TypedJudgeBackend.model_class == model_class,
                )
            )
        ).scalars()
    )
    active_rows = [row for row in rows if row.status == "active"]
    if len(active_rows) > 1:
        raise JudgeConfigWriteError(
            CODE_INVALID,
            f"ambiguous decision-model judge registry: {len(active_rows)} active rows match vendor {vendor!r} and model class {model_class!r}; keep exactly one active row",
            hint="Deactivate all but one decision-model judge backend in the registry, then retry.",
        )
    if active_rows:
        return
    if rows:
        raise JudgeConfigWriteError(
            CODE_BACKEND_NOT_ACTIVE,
            f"the decision-model judge backend for vendor {vendor!r} and model class {model_class!r} is not active",
            hint="Activate the decision-model judge backend in the registry before using it as a judge backing.",
        )
    raise JudgeConfigWriteError(
        CODE_BACKEND_NOT_FOUND,
        f"no decision-model judge backend is registered for vendor {vendor!r} and model class {model_class!r}; a decision-model backing requires an active registry row (not a model_backend_id)",
        hint="Create and activate a decision-model judge backend in the registry, then retry.",
    )


async def _resolve_typed_backings(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    config_json: dict[str, Any],
) -> None:
    """Verify every referenced judge backend exists, is org-owned and active."""
    from farna.db.models.model_backend import ModelBackend

    dm_backing = _decision_model_backing_config(config_json)
    if dm_backing is not None:
        if not await resolve_typed_judge(org_id=org_id, session=session):
            raise JudgeConfigWriteError(
                CODE_INVALID,
                "a decision-model judge backing requires the typed_judge feature flag, which is not enabled for this organisation",
                hint="Enable the typed_judge org flag for this organisation (Admin > Features), then retry; or use a model_backend backing.",
            )
        await _resolve_decision_model_backing(session, org_id=org_id, backing=dm_backing)
    for raw_id in _typed_backend_refs(config_json):
        try:
            backend_id = uuid.UUID(str(raw_id))
        except (ValueError, TypeError):
            raise JudgeConfigWriteError(
                "judge_config_invalid",
                f"model_backend_id {raw_id!r} is not a valid UUID",
                hint="Fix config_json and retry.",
            ) from None
        row = await session.get(ModelBackend, backend_id)
        if row is None:
            raise _backend_not_found(raw_id)
        if row.organisation_id != org_id:
            raise _backend_not_org_owned(raw_id)
        if row.status != "active":
            raise _backend_not_active(raw_id)


async def _enforce_judge_config_write(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    check_type: str,
    config_json: dict[str, Any],
    existing_check_id: uuid.UUID | None,
) -> Check | None:
    """Require the typed dialect on create; freeze a stored legacy config.

    ``create_or_update_check`` is the single chokepoint for every write path, so
    enforcing here covers REST, MCP, feedback publish and config-as-code at
    once. No backfill: a stored legacy config stays byte-identical and is
    executable as today; editing it is a typed 422 (ADR 066 D8).

    Returns the ``Check`` row loaded for ``existing_check_id`` (or ``None`` when
    there is no update id / no such row) so the caller reuses it for the update
    rather than issuing the same SELECT twice.
    """
    stored_config: Any = None
    stored_check_type: str | None = None
    existing_row: Check | None = None
    if existing_check_id is not None:
        from farna.db.models.check import Check

        existing_row = (
            await session.execute(
                select(Check).where(
                    Check.id == existing_check_id,
                    Check.organisation_id == org_id,
                )
            )
        ).scalar_one_or_none()
        if existing_row is not None:
            stored_config = existing_row.config_json
            stored_check_type = existing_row.check_type

    # Run for a write that lands ``model_judge`` AND for one leaving a frozen
    # legacy judge (changing its type away would otherwise discard the config
    # without a migration).
    if check_type != "model_judge" and stored_check_type != "model_judge":
        return existing_row
    try:
        reject_legacy_judge_write(
            config_json=config_json,
            stored_config=stored_config,
            stored_check_type=stored_check_type,
            is_update=stored_config is not None,
            new_check_type=check_type,
        )
    except JudgeConfigWriteError as exc:
        raise _judge_config_422(exc) from None

    # Resolution checks run only for a config that will actually execute: a
    # resend of a frozen legacy config is not re-validated (it is read-only and
    # may reference a backend that has since been removed).
    if check_type == "model_judge" and is_typed_judge_config(config_json):
        try:
            await _resolve_typed_backings(session, org_id=org_id, config_json=config_json)
        except JudgeConfigWriteError as exc:
            raise _judge_config_422(exc) from None
    return existing_row


def _judge_config_422(exc: JudgeConfigWriteError) -> HTTPException:
    """Translate a write rejection into the repo's typed 422 contract.

    The repo's error contract surfaces ``detail["error"]`` as the RFC 9457
    ``code`` extension member (api/models/problem.py). The hint is kept in the
    human detail so REST callers see the remediation, and as its own key for the
    MCP mapper (which does not go through RFC 9457).
    """
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={
            "error": exc.code,
            "detail": f"{exc.message} {exc.hint}",
            "hint": exc.hint,
        },
    )


# ---------------------------------------------------------------------------
# Shared redirect helper
# ---------------------------------------------------------------------------


def _reject_unbound_output_point_guardrail(
    *,
    node_id: uuid.UUID | None,
    config_json: dict[str, Any] | None,
) -> None:
    """Fail closed on an UNBOUND output-point guardrail (FAR-209 Track B).

    An ``interception_point == "output"`` guardrail is enforced ONLY at the
    executor's node-output seam, which loads node-scoped checks
    (``Check.node_id IS NOT NULL``) and is keyed per node in
    ``check_definitions_by_node``. A pipeline-level (``node_id IS NULL``) row:

    * is excluded from the ingestion-edge pass by
      ``exclude_non_input_interception_definitions`` (the input pass must not
      see an output-point def), and
    * is never loaded by the output seam (it has no node to bind to),

    so a block/redact OUTPUT guardrail authored pipeline-level would be
    **silently unenforced** — a security hole with no error anywhere. Reject
    at authoring with a clear 422 instead: the operator binds it to a node or
    moves it to the input seam.

    ``interception_point`` values other than the literal ``"output"``
    (including unknown ones) are deliberately NOT rejected here — loop-scoped
    rows are selected by the loop seam, and unknown values stay on the input
    pass whose strict validation fails closed on them.
    """
    point = (config_json or {}).get("interception_point")
    if node_id is None and point == "output":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Guardrail interception_point='output' requires a node binding: an "
                "output-point guardrail is enforced only at the node-output seam, so a "
                "pipeline-level (unbound, node_id=null) row would never fire. Bind it to "
                "a node, or set interception_point='input' to enforce it at the "
                "ingestion edge."
            ),
        )


@dataclasses.dataclass(frozen=True)
class CheckWriteOptions:
    """Optional write-path modifiers for :func:`create_or_update_check`.

    Groups the three trailing optional arguments (S107 — the helper had 14
    parameters, above the 13 authorized). Semantics are unchanged from the
    former keyword parameters:

      * ``check_suite_id`` — optional FK onto the owning check suite; ``None``
        leaves the row's ``check_suite_id`` untouched on update / unset on
        create.
      * ``existing_check_id`` — when set, the helper takes the UPDATE path
        (load, snapshot ``pre_version_raw``, bump ``version``) instead of
        CREATE; a missing row falls back to a first-time create with that id.
      * ``evaluation_mode`` — FAR-939 chunk 12 §3.1 preserve-or-default:
        ``None`` means *preserve the live gate's mode on update* /
        *default to ``automatic`` on create*; a non-``None`` value is the
        explicit write.
    """

    check_suite_id: uuid.UUID | None = None
    existing_check_id: uuid.UUID | None = None
    evaluation_mode: str | None = None


async def create_or_update_check(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    node_id: uuid.UUID | None,
    name: str,
    check_type: str,
    config_json: dict[str, Any],
    failure_behaviour: str,
    pass_threshold: float | None,
    suite_id: str | None,
    write_options: CheckWriteOptions | None = None,
) -> Any:
    """Persist an ``Check`` row and optionally a ``PolicyGate`` row.

    Branches on check type BEFORE calling ``validate_binding`` (R5):

    1. ``check_type == 'guardrail'`` → config-vocabulary validator +
       :func:`_reject_unbound_output_point_guardrail` (FAR-209 Track B:
       reject ``interception_point='output'`` with ``node_id IS NULL`` — such
       a row is enforced by no seam and would fire silently never);
       persist ``Check`` row only (no ``PolicyGate``, never call ``validate_binding``).
    2. Else ``node_id is not None`` → call ``validate_binding``;
       on        ``PolicyGateBindingViolationError`` re-raise for the caller.
       Persist ``Check`` + ``PolicyGate(action=failure_behaviour,
       evaluation_mode=<see the preserve-or-default rule below>)``.
    3. Else (suite-scoped non-guardrail) → persist ``Check`` row only
       (no ``PolicyGate``).

    ``failure_behaviour`` is internal — callers always pass ``"warn"``
    since FAR-1103 chunk 5a retired the public surface.

    ``write_options.evaluation_mode`` (FAR-939 chunk 12) is persisted on
    BOTH gate upsert paths, with preserve-or-default semantics (§3.1 —
    every update surface must carry OR preserve the field):

      - **CREATE** (no live gate): ``evaluation_mode or "automatic"`` — a
        fresh gate is automatic (current behaviour) unless the caller
        passes a mode explicitly.
      - **UPDATE** (live gate): assigned ONLY when the caller passes a
        non-``None`` value; ``None`` means *preserve the live gate's
        mode*. This is what makes an MCP (or any partial) check edit
        unable to silently reset a ``human`` gate to ``automatic`` —
        mirroring ``failure_behaviour`` preservation.

    REST callers forward the live value; callers that do not carry the
    field pass ``None`` and preserve on update / default on create.

    Version stamping lives inside the helper:
      - create → ``version=1``
      - update (``write_options.existing_check_id`` given) → bump ``version``,
        snapshot ``pre_version_raw``.

    The three optional modifiers ride on ``write_options`` (an
    :class:`CheckWriteOptions`) rather than as bare keyword parameters —
    same semantics, one fewer parameter (S107).

    Returns the persisted ``Check`` row instance.
    """
    opts = write_options if write_options is not None else CheckWriteOptions()
    check_suite_id = opts.check_suite_id
    existing_check_id = opts.existing_check_id
    evaluation_mode = opts.evaluation_mode

    # --- Judge dialect gate (ADR 066 D8) — every write path lands here ---

    existing_row = await _enforce_judge_config_write(
        session,
        org_id=org_id,
        check_type=check_type,
        config_json=config_json,
        existing_check_id=existing_check_id,
    )

    validate_builtin_operator_request(check_type=check_type, config_json=config_json)
    validate_diff_policy_request(check_type=check_type, config_json=config_json)

    # --- Branch on check type BEFORE calling validate_binding ---
    pg_action = _resolve_pg_action(
        check_type=check_type,
        org_id=org_id,
        node_id=node_id,
        existing_check_id=existing_check_id,
        failure_behaviour=failure_behaviour,
        config_json=config_json,
    )

    # --- Check row persistence ---
    check_row = await _persist_check_row(
        session,
        org_id=org_id,
        account_id=account_id,
        pipeline_id=pipeline_id,
        node_id=node_id,
        name=name,
        check_type=check_type,
        config_json=config_json,
        pass_threshold=pass_threshold,
        suite_id=suite_id,
        check_suite_id=check_suite_id,
        existing_check_id=existing_check_id,
        existing_row=existing_row,
    )

    # --- PolicyGate persistence (branch 2 only) ---
    await _upsert_policy_gate(
        session,
        org_id=org_id,
        node_id=node_id,
        check_type=check_type,
        check_id=check_row.id,
        pg_action=pg_action,
        evaluation_mode=evaluation_mode,
    )
    return check_row


def _resolve_pg_action(
    *,
    check_type: str,
    org_id: uuid.UUID,
    node_id: uuid.UUID | None,
    existing_check_id: uuid.UUID | None,
    failure_behaviour: str,
    config_json: dict[str, Any],
) -> str | None:
    """Validate the binding branch and return the PolicyGate action (or None)."""
    if check_type == "guardrail":
        # Branch 1: guardrail — config-vocabulary validator only, no PolicyGate
        validate_guardrail_request(
            check_type=check_type,
            config_json=config_json,
        )
        _reject_unbound_output_point_guardrail(node_id=node_id, config_json=config_json)
        return None

    if node_id is not None:
        # Branch 2: node-scoped non-guardrail — call validate_binding
        pg_id = existing_check_id or uuid.uuid4()
        pg_fields = {
            "id": pg_id,
            "organisation_id": org_id,
            "node_id": node_id,
        }
        ev_fields = {
            "id": existing_check_id or uuid.uuid4(),
            "organisation_id": org_id,
            "node_id": node_id,
            "check_type": check_type,
        }
        validate_binding(pg_fields, ev_fields)
        return failure_behaviour or "warn"

    # Branch 3: suite-scoped non-guardrail — no PolicyGate
    return None


async def _persist_check_row(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    node_id: uuid.UUID | None,
    name: str,
    check_type: str,
    config_json: dict[str, Any],
    pass_threshold: float | None,
    suite_id: str | None,
    check_suite_id: uuid.UUID | None,
    existing_check_id: uuid.UUID | None,
    existing_row: Any = None,
) -> Any:
    """Persist the Check row (update path when ``existing_check_id`` is given).

    ``existing_row`` is the row the judge gate already loaded for this update
    (``_enforce_judge_config_write``), so the update path reuses it instead of
    issuing the same SELECT twice.
    """
    from farna.db.models.check import Check

    if existing_check_id is not None:
        existing = existing_row
        if existing is not None:
            _apply_check_update(
                existing,
                pipeline_id=pipeline_id,
                node_id=node_id,
                name=name,
                check_type=check_type,
                config_json=config_json,
                pass_threshold=pass_threshold,
                suite_id=suite_id,
                check_suite_id=check_suite_id,
            )
            await session.flush()
            return existing
        row = _build_check_row(
            Check,
            check_id=existing_check_id,
            org_id=org_id,
            account_id=account_id,
            pipeline_id=pipeline_id,
            node_id=node_id,
            name=name,
            check_type=check_type,
            config_json=config_json,
            pass_threshold=pass_threshold,
            suite_id=suite_id,
            check_suite_id=check_suite_id,
        )
    else:
        row = _build_check_row(
            Check,
            check_id=None,
            org_id=org_id,
            account_id=account_id,
            pipeline_id=pipeline_id,
            node_id=node_id,
            name=name,
            check_type=check_type,
            config_json=config_json,
            pass_threshold=pass_threshold,
            suite_id=suite_id,
            check_suite_id=check_suite_id,
        )
    session.add(row)
    await session.flush()
    return row


def _apply_check_update(
    existing: Check,
    *,
    pipeline_id: uuid.UUID,
    node_id: uuid.UUID | None,
    name: str,
    check_type: str,
    config_json: dict[str, Any],
    pass_threshold: float | None,
    suite_id: str | None,
    check_suite_id: uuid.UUID | None,
) -> None:
    """Apply the UPDATE path's field writes to an existing Check row."""
    # Check row exists (backfilled) — update it
    existing.pre_version_raw = {"config_json": existing.config_json}
    existing.version = (existing.version or 1) + 1
    existing.pipeline_id = pipeline_id
    existing.node_id = node_id
    existing.name = name
    existing.check_type = check_type
    existing.config_json = config_json
    existing.pass_threshold = pass_threshold  # type: ignore[assignment]
    existing.suite_id = suite_id
    if check_suite_id is not None:
        existing.check_suite_id = check_suite_id


def _build_check_row(
    check_model: type[Check],
    *,
    check_id: uuid.UUID | None,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    node_id: uuid.UUID | None,
    name: str,
    check_type: str,
    config_json: dict[str, Any],
    pass_threshold: float | None,
    suite_id: str | None,
    check_suite_id: uuid.UUID | None,
) -> Check:
    """Construct a new Check row (version=1)."""
    fields: dict[str, Any] = {
        "organisation_id": org_id,
        "pipeline_id": pipeline_id,
        "node_id": node_id,
        "name": name,
        "check_type": check_type,
        "config_json": config_json,
        "pass_threshold": pass_threshold,
        "suite_id": suite_id,
        "check_suite_id": check_suite_id,
        "account_id": account_id,
        "version": 1,
    }
    if check_id is not None:
        fields["id"] = check_id
    return check_model(**fields)


async def _upsert_policy_gate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    node_id: uuid.UUID | None,
    check_type: str,
    check_id: Any,
    pg_action: str | None,
    evaluation_mode: str | None,
) -> None:
    """Upsert the PolicyGate row for branch 2 (no-op for other branches)."""
    if pg_action is None or node_id is None or check_type == "guardrail":
        return

    from farna.db.models.policy_gate import PolicyGate

    existing_gate = (
        await session.execute(
            select(PolicyGate).where(
                PolicyGate.check_id == check_id,
                PolicyGate.organisation_id == org_id,
                PolicyGate.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    if existing_gate is not None:
        _apply_gate_update(existing_gate, node_id=node_id, pg_action=pg_action, evaluation_mode=evaluation_mode)
    else:
        session.add(
            PolicyGate(
                organisation_id=org_id,
                check_id=check_id,
                node_id=node_id,
                action=pg_action,
                evaluation_mode=evaluation_mode or "automatic",
                version=1,
            )
        )

    await session.flush()


def _apply_gate_update(
    existing_gate: Any,
    *,
    node_id: uuid.UUID,
    pg_action: str,
    evaluation_mode: str | None,
) -> None:
    """Apply the UPDATE path's field writes to an existing PolicyGate row."""
    existing_gate.action = pg_action
    existing_gate.node_id = node_id
    # FAR-939 chunk 12 §3.1: ``None`` means *preserve the live mode* — an
    # update surface that does not carry the field (the MCP write seam) must
    # never reset a human-approval gate to automatic. Callers that carry it
    # (the REST update route) pass the resolved live value, so an explicit
    # write lands.
    if evaluation_mode is not None:
        existing_gate.evaluation_mode = evaluation_mode
