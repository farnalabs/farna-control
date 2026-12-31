"""HITL (human-in-the-loop) gate seam moved from :mod:`node_runner` - FAR-3163 slice 7.

Holds the HITL gate machinery carved out of :mod:`node_runner` with no
behaviour change: the review gate node builder (:func:`make_hitl_review_fn`),
the resume decision handling (:func:`_hitl_review_resume_result`) including
gate-identity and action-vocabulary fail-closed checks and the revision binding
validation (:func:`_validate_approved_revision`), the reject-correction routing
(:func:`_dispatch_reject_correction_best_effort` and its ``correction_target``
edge), the human-decision provenance markers, the conditional-gate and
check-before-interrupt checks, the autonomy skip/auto-approve resolution and
telemetry, the post-decision Evidence grounding, and the helpers that resolve a
gate's subject and check target.

This is a pure move: the HITL safety semantics are byte-for-byte the code that
lived in :mod:`node_runner` and must stay that way. In particular:

* ``human_only`` overrides autonomy - a gate that omits the flag defaults to
  human-only and always interrupts (no auto-approve path for it);
* gate identity and action vocabulary fail closed on resume;
* approvals are bound to the revision the gate was raised for;
* the closed human-decision vocabulary lives in exactly one place.

Dependency direction: this module imports only ``farna.core`` and ``farna.db``
boundaries and never from :mod:`node_runner` - that would recreate the cycle
this extraction removes. ``node_runner`` re-imports and re-exports every name
here, so its intra-module references and every monkeypatch string target that
targets ``...node_runner.<name>`` keep resolving for call sites that stay in
``node_runner``.
"""

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable, Sequence
from typing import Any, cast, get_args

from jmespath.exceptions import JMESPathError
from langgraph.types import interrupt

from farna.core.check_engine import CheckBlockedError, CheckResult
from farna.core.check_engine.policy_gate_escalation import (
    ESCALATION_ORIGIN_HUMAN_GATE,
    ESCALATION_ORIGIN_POLICY_GATE,
    ESCALATION_STAGE_GATE_NODE,
    POLICY_GATE_ESCALATION_CONFIG_KEY,
    POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY,
    PolicyGateEscalation,
    PolicyGateEscalationRequiredError,
    build_policy_gate_escalation,
    is_gate_node_policy_gate_escalation_review_id,
    make_policy_gate_escalation_review_id,
    policy_gate_escalation_exemption,
    policy_gate_escalation_interrupt_payload,
)
from farna.core.hitl_manager.revision import revision_for_snapshot
from farna.core.node_output_split import (
    DEFAULT_NODE_TYPE,
    SPLITTABLE_NODE_TYPES,
    resolve_node_contract_output,
)
from farna.core.pipeline_engine import escalation_claims
from farna.core.pipeline_engine.check_persist_order import (
    CheckDefDTO,
    is_blocking_check_dto,
    run_checks_persist_before_decide,
)
from farna.core.pipeline_engine.error_codes import sanitize_error_text
from farna.core.pipeline_engine.hitl_context import _REDACTED_SENTINEL, serialize_value, slice_with_marker
from farna.core.pipeline_engine.jmespath_eval import compile_jmespath, evaluate_jmespath_result
from farna.core.pipeline_engine.llm_judge import resolve_model_judge_callable
from farna.core.pipeline_engine.node_runner_common import _log
from farna.core.pipeline_engine.policy_gate_escalation import (
    approved_escalations_from_state,
    record_policy_gate_escalation_resolution,
)
from farna.core.provenance import PROVENANCE_ATTESTED, PROVENANCE_KEY
from farna.core.run_context.autonomy import (
    AutonomyResolution,
    AutonomyStateUnavailableError,
    is_autonomy_gating_enabled,
    read_live_earned_autonomy,
    resolve_autonomy,
    should_notify_on_complete,
    should_skip_hitl_review,
)
from farna.core.run_context.autonomy_telemetry import (
    _REVIEW_ID_KEY,
    emit_autonomy_clamp_telemetry,
    emit_autonomy_telemetry,
)
from farna.credential_redaction import scrub_credentials
from farna.db.crud.hitl_review_config import human_only_effective
from farna.db.rls import set_rls_execution_context, set_rls_org

_OUTPUT_KEY = "output"
_ARTIFACTS_KEY = "artifacts"
_STATE_PIPELINE_ID_KEY = "_pipeline_id"
_CHECK_NAME_KEY = "check_name"
_EXPRESSION_KEY = "expression"
_HUMAN_ACTION_KEY = "human_action"
_RUN_ID_KEY = "run_id"
_CHOICE_KIND = "choice"
_STATE_RUN_ID_KEY = "_run_id"
_REJECTED = "rejected"
_ACTION_KEY = "action"
_REASON_KEY = "reason"
_STATUS_KEY = "status"
_NODE_ID_KEY = "node_id"
_THRESHOLD_KEY = "threshold"
_OPERATOR_KEY = "operator"
_SUBJECT_PATH_KEY = "subject_path"
_STATE_HITL_DECISION_KEY = "_hitl_decision"


def _normalize_required_team_id(review_id: str, raw: Any) -> str | None:
    """Validate a HITL gate's ``required_team_id`` and return a canonical UUID
    string, or None when absent/invalid.

    The executor parses the interrupt payload's ``required_team_id`` with
    ``uuid.UUID(...)``; an unparseable value would raise there and fail the
    run. The config normally arrives UUID-typed via ``HitlReviewConfig``
    validation, but a corrupted snapshot / raw-DB gate config can carry an
    arbitrary string — normalise here so the executor never sees an invalid
    value. An invalid value is logged and treated as "no team restriction"
    (the gate degrades to org-wide) rather than raising.
    """
    if raw is None:
        return None
    if isinstance(raw, uuid.UUID):
        return str(raw)
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError, AttributeError):
        _log.warning(
            "hitl_review.invalid_required_team_id",
            extra={_REVIEW_ID_KEY: review_id, "required_team_id_raw": str(raw)},
        )
        return None


class ApprovalRevisionStaleError(RuntimeError):
    """A human gate decision was bound to a governance revision the run has left.

    FAR-2837 / FAR-3694: an approval (``approved`` / ``deliver_manual``) is
    recorded against the revision the gate was raised for
    (``hitl_claims.revision``, the composite digest of the run's
    ``input_hash`` and the governance-content fingerprint of its frozen
    snapshot at fire time). On resume the decision is re-validated against the
    run's recomputed composite revision; when the stored revision does not
    match, the approval was bound to a different input or governance snapshot,
    so it must NOT be honoured. This exception is raised from the resume seam
    (``_validate_approved_revision``) and the executor terminalises the run with
    ``error_code="hitl.approval_stale"`` — the operator re-triggers to obtain a
    fresh gate against the new revision, rather than silently applying an
    approval for state the approver never saw. A ``rejected`` decision is a
    refusal, never an unsafe authorisation, so it is NOT subject to this check.
    """

    def __init__(
        self,
        run_id: object,
        review_id: str,
        approved_revision: str | None,
        current_revision: str | None,
    ) -> None:
        self.run_id = run_id
        self.review_id = review_id
        self.approved_revision = approved_revision
        self.current_revision = current_revision
        super().__init__(f"HITL approval for gate {review_id!r} on run {run_id} was given for revision {approved_revision or '<none>'} but the run is now at revision {current_revision or '<none>'} — the approval is stale and a fresh human decision is required")


def _evaluate_check_condition(score: float, threshold: float, operator: str) -> bool:
    """Evaluate an check-reference condition using the given operator.

    Returns True when the condition is satisfied (meaning the gate should fire/interrupt).
    Returns False when the condition is not satisfied (gate should be skipped).
    """
    match operator:
        case "lt":
            return score < threshold
        case "gt":
            return score > threshold
        case "lte":
            return score <= threshold
        case "gte":
            return score >= threshold
        case "eq":
            return score == threshold
        case "neq":
            return score != threshold
        case _:
            _log.warning("hitl_review.unknown_operator", extra={_OPERATOR_KEY: operator, "score": score, _THRESHOLD_KEY: threshold})
            return False


def _resolve_gate_check_envelope(
    state: dict[str, Any],
    node_id: str,
) -> dict[str, Any]:
    """Build the gate-check envelope from the source node's artifact - FAR-311."""
    artifacts = state.get(_ARTIFACTS_KEY)
    matching = [a for a in artifacts if isinstance(a, dict) and a.get(_NODE_ID_KEY) == node_id] if isinstance(artifacts, list) else []
    envelope: dict[str, Any] = {}
    if matching:
        matched = matching[-1]
        envelope[_ARTIFACTS_KEY] = [matched]
        if _OUTPUT_KEY in matched:
            envelope[_OUTPUT_KEY] = matched[_OUTPUT_KEY]
        elif _OUTPUT_KEY in state:
            envelope[_OUTPUT_KEY] = state[_OUTPUT_KEY]
    elif _OUTPUT_KEY in state:
        envelope[_OUTPUT_KEY] = state[_OUTPUT_KEY]
    return envelope


def _resolve_gate_check_target(
    state: dict[str, Any],
    node_id: str | None,
    node_type_map: dict[str, str] | None,
) -> Any:
    """Resolve the output a HITL gate's check should validate - FAR-311.

    Gate checks are node-scoped to the edge's SOURCE node, but LangGraph merges
    each node's envelope into the state at its TOP-LEVEL keys — the node id is
    not a state key — so ``state["output"]`` holds the outer ``output``
    envelope (telemetry for a sandbox_agent: status/summary/cost, no pr_url /
    changed_files) and ``state["artifacts"]`` accumulates every completed
    node's artifact. The source node's own artifact is located by its
    ``node_id`` (not position — parallel fan-out concatenates artifacts in
    completion order, so the last artifact may belong to a sibling). That
    artifact's ``output.output_json`` is the sandbox agent's CONTRACT return;
    re-assembling the envelope and running it through ``split_node_output``
    yields the SAME contract output the standalone ``_run_post_node_checks``
    path validates - FAR-311.

    Falls back to the whole *state* when the shape cannot be resolved (no type
    map, unknown node type, or a state with no envelope keys) so legacy
    non-graph states keep their historical behaviour.
    """
    if not isinstance(state, dict) or not node_id or not node_type_map:
        return state
    node_type = node_type_map.get(node_id) or DEFAULT_NODE_TYPE
    if node_type not in SPLITTABLE_NODE_TYPES:
        return state
    artifacts = state.get(_ARTIFACTS_KEY)
    matching = [a for a in artifacts if isinstance(a, dict) and a.get(_NODE_ID_KEY) == node_id] if isinstance(artifacts, list) else []
    if not matching and _OUTPUT_KEY not in state:
        return state
    envelope = _resolve_gate_check_envelope(state, node_id)
    found, contract_output = resolve_node_contract_output(envelope, node_type)
    if found:
        return contract_output
    _log.debug(
        "hitl_review.check.missing_contract_output",
        extra={_NODE_ID_KEY: str(node_id), "node_type": node_type},
    )
    return state


def _build_hitl_review_artifact(review_id: str, status: str, **extra: Any) -> dict[str, Any]:
    """Build the standard HITL gate artifact envelope."""
    return {_ARTIFACTS_KEY: [{_NODE_ID_KEY: review_id, _STATUS_KEY: status, **extra}]}


async def _dispatch_reject_correction_inner(
    session_factory: Any,
    org_id: Any,
    run_id_for_correction: Any,
    correction_target: Any,
    node_output: dict[str, Any],
    decision: Any,
    review_id: str,
) -> None:
    """Dispatch a single-node correction for a rejected HITL gate (best-effort)."""
    from farna.core.feedback_manager import dispatch_reject_correction

    try:
        await dispatch_reject_correction(
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id_for_correction,
            node_id=str(correction_target),
            node_input=node_output,
            rejection_reason=((decision.get(_REASON_KEY) if isinstance(decision, dict) else None) or "rejected via HITL gate"),
            review_id=review_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "hitl_review.reject_correction_dispatch_failed",
            extra={_REVIEW_ID_KEY: review_id, _NODE_ID_KEY: str(correction_target)},
        )


async def _dispatch_reject_correction_best_effort(
    state: dict[str, Any],
    decision: Any,
    review_id: str,
    hitl_review_config: dict[str, Any],
    session_factory: Any,
    org_id: Any,
) -> None:
    # FAR-210 follow-up: the reject→correction edge. When this gate declares
    # a ``correction_target`` and the human REJECTED it, dispatch the
    # single-node correction for the blocked node (the AUTOMATED path) instead
    # of only kicking back to the plain ``reject_target``. Best-effort and
    # fully failure-isolated — a correction dispatch failure must never crash
    # the reject path.
    action = decision.get(_ACTION_KEY) if isinstance(decision, dict) else None
    is_rejected = action == _REJECTED
    if is_rejected and session_factory is not None and org_id is not None:
        correction_target = hitl_review_config.get("correction_target")
        run_id_for_correction = state.get(_STATE_RUN_ID_KEY)
        node_output = state.get(_OUTPUT_KEY)
        if correction_target and run_id_for_correction and isinstance(node_output, dict):
            await _dispatch_reject_correction_inner(session_factory, org_id, run_id_for_correction, correction_target, node_output, decision, review_id)


#: FAR-2489 / FAR-2490: the state key carrying the PROVENANCE MARKER for the
#: value a gate wrote into ``output`` — set whenever a HUMAN supplied that value
#: (``deliver_manual``, or approve-with-modification).
#:
#: Stable and derived from the gate id, exactly like
#: :data:`HITL_REVIEW_ANSWER_STATE_KEY_PREFIX`, so a pipeline author can read it
#: from a prompt template / JMESPath condition as
#: ``state.hitl_review_output_provenance_<review_id>``.
#:
#: WHAT THE MARKER DESCRIBES — AND WHAT IT DOES NOT
#: ------------------------------------------------
#: ``output`` is ONE SHARED "current node output" slot: every node returns a
#: value for it and the state reducer replaces it wholesale
#: (:func:`farna.core.pipeline_engine.graph_cache._pipeline_state_reducer`).
#:
#: Read it from the state update the gate node RETURNS (the dict ``await
#: make_hitl_review_fn(...)(state)`` yields on a resume) — the only moment the
#: marker and the value it describes are guaranteed to travel together. Verify
#: with :func:`hitl_output_provenance_marker`: a marker is valid for a value
#: ``v`` only when it equals ``hitl_output_provenance_marker(review_id, v)``.
#:
#: ``attested`` is the governed-run provenance class of a human statement
#: (:data:`farna.core.provenance.PROVENANCE_ATTESTED` — "governance events
#: Farna Control records natively: approvals, guardrail verdicts, HITL decisions").
#: Per ADR-042 an ``attested`` datum is a natively-recorded human/governance
#: statement, NOT a computed measurement and NOT an agent report — and agent
#: output carries no provenance class at all, so the marker is unambiguous.
#:
#: A ``None`` under this key is an explicit TOMBSTONE: it means "this gate's
#: most recent decision supplied no human-authored output", and it exists so a
#: marker from an EARLIER decision on the same re-entered gate can never outlive
#: the decision that superseded it. Consumers must treat ``None`` (and an
#: absent key) as "no human attestation".
HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX = "hitl_review_output_provenance_"


def _canonical_output_serialisation(value: Any) -> str:
    """The canonical text the marker's ``output_sha256`` digest is taken over.

    Key-sorted and separator-stable so the digest depends on the VALUE, not on
    dict insertion order — a consumer holding the same value can reproduce it.
    ``default=str`` keeps the stamp TOTAL: the digest must never raise on an
    exotic payload (a raising stamp would break the resume path), and a payload
    that is not plain-JSON would already fail the run's own checkpoint
    serialisation.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def hitl_output_provenance_marker(review_id: str, value: Any) -> dict[str, Any]:
    """Build the provenance marker describing *value* as HUMAN-authored.

    ``value`` is never mutated and never copied into the marker: only its digest
    is stored, so the marker stays small and cannot leak payload content.
    """
    return {
        PROVENANCE_KEY: PROVENANCE_ATTESTED,
        _REVIEW_ID_KEY: review_id,
        "output_sha256": hashlib.sha256(_canonical_output_serialisation(value).encode("utf-8")).hexdigest(),
    }


def _stamp_human_output_provenance(review_id: str, gate_result: dict[str, Any]) -> None:
    """Mark a gate result's ``output`` as HUMAN-authored, ADDITIVELY.

    Mutates *gate_result* in place (the caller owns the dict).

    The provenance override rule (adopted 2026-11-09) requires a human override
    of a computed result to be a distinct, additive fact — never a write over
    the computed value — and to be labelled wherever it is read. The human's
    payload therefore stays byte-identical under ``output`` (pipelines read that
    key directly, and it IS the human's value), while the marker rides in a
    sibling state key. The value the human overrode is untouched and stays
    readable on the source node's own output.
    """
    gate_result[f"{HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX}{review_id}"] = hitl_output_provenance_marker(review_id, gate_result[_OUTPUT_KEY])


def _clear_human_output_provenance(review_id: str, gate_result: dict[str, Any]) -> None:
    """Retire whatever marker this gate left on a PREVIOUS decision.

    Mutates *gate_result* in place (the caller owns the dict).

    A gate can be re-entered (a loop back onto the same edge) and decided again.
    A decision that supplies NO human-authored output must not leave the earlier
    decision's marker standing, or a stale human attestation would outlive the
    decision that superseded it. The reducer cannot delete a key, so the marker
    is retired with an explicit ``None`` tombstone — documented on
    :data:`HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX` and the shape a
    consumer must treat as "no human attestation".

    Note this does NOT write, replace or clear the computed ``output`` itself:
    the gate simply wrote no output on this decision, so the upstream value
    survives untouched.
    """
    gate_result[f"{HITL_REVIEW_OUTPUT_PROVENANCE_STATE_KEY_PREFIX}{review_id}"] = None


def _hitl_review_deliver_manual_result(
    review_id: str,
    decision: Any,
) -> tuple[bool, dict[str, Any]]:
    manual_output = decision.get(_OUTPUT_KEY, {})
    gate_result: dict[str, Any] = {
        _ARTIFACTS_KEY: [
            {
                _NODE_ID_KEY: review_id,
                _STATUS_KEY: "interrupted",
                "result": "delivered_manual",
                "human_data": decision,
                "manual_output": manual_output,
            }
        ],
        _OUTPUT_KEY: manual_output,
    }
    # FAR-2490: the human supplied this value directly — stamp its provenance so
    # a downstream consumer can never mistake it for agent-generated output.
    _stamp_human_output_provenance(review_id, gate_result)
    return (True, gate_result)


# FAR-860: the state key prefix for the human's choice answer. Downstream
# conditional edges branch on ``hitl_answer_<review_id>`` to read the chosen
# option id. The key is stable (derived from the gate id) and documented so
# pipeline authors know the exact state path to reference in JMESPath
# conditions.
HITL_REVIEW_ANSWER_STATE_KEY_PREFIX = "hitl_review_answer_"


def _inject_answer_state(
    review_id: str,
    decision: dict[str, Any] | Any,
    gate_result: dict[str, Any],
) -> None:
    """Inject the human's choice answer into the gate result as state.

    The injection reuses the existing gate-result-as-state-seam: the gate
    node's return dict IS the state update merged by LangGraph. No new
    routing primitive is needed — existing conditional edges read this key
    with ``state["hitl_answer_<review_id>"]``.

    ``gate_result`` is mutated in place (the caller owns the dict).

    Security (MAJOR-2): only ``kind: choice`` answers inject state.
    Approval answers must NOT inject ``option_id`` into state — doing so
    would let a downstream conditional edge branch on an attacker-controlled
    value. The ``kind == "choice"`` check is defence-in-depth; validation
    already rejects ``option_id`` on non-choice answers.
    """
    if not isinstance(decision, dict):
        return
    answer = decision.get("answer")
    if not isinstance(answer, dict):
        return
    # MAJOR-2: only inject for kind=choice — approval answers inject nothing.
    if answer.get("kind") != _CHOICE_KIND:
        return
    option_id = answer.get("option_id")
    if isinstance(option_id, str) and option_id:
        state_key = f"{HITL_REVIEW_ANSWER_STATE_KEY_PREFIX}{review_id}"
        gate_result[state_key] = option_id
        # Transition shim FAR-1104: also write under the old key prefix
        # so in-flight runs checkpointed before the vocab rename can still
        # read the answer state via the old JMESPath key.
        old_prefix = "hitl_answer_"
        old_key = f"{old_prefix}{review_id}"
        if old_key != state_key:
            gate_result[old_key] = option_id


def _hitl_review_approve_reject_result(
    review_id: str,
    decision: Any,
    is_rejected: bool,
    reject_disposition: str | None = None,
) -> dict[str, Any]:
    """Build the gate result for an approve/reject resume decision.

    FAR-1487: a REJECTED artifact carries the gate's compile-time
    ``reject_disposition`` (``route`` / ``terminate`` / ``proceed``) so the
    executor finalize can tell a gate whose router ENDED the run (``terminate``)
    from one that diverted or continued - it must only downgrade the former to
    ``rejected``.

    FAR-2489: EVERY resume outcome through this builder leaves the sibling
    provenance key in a state consistent with what it wrote — the human marker
    when ``modified_output`` replaced ``output``, an explicit ``None`` tombstone
    otherwise (see :func:`_clear_human_output_provenance`). No decision can
    therefore leave a marker behind that describes a value it did not write.
    """
    result_status = _REJECTED if is_rejected else "approved"
    artifact: dict[str, Any] = {
        _NODE_ID_KEY: review_id,
        _STATUS_KEY: "interrupted",
        "result": result_status,
        "human_data": decision,
    }
    if is_rejected and reject_disposition:
        artifact["reject_disposition"] = reject_disposition
    gate_result: dict[str, Any] = {_ARTIFACTS_KEY: [artifact]}
    # If the human provided modified output, write it into state so
    # downstream nodes receive the human's version instead of the
    # original agent output.
    if isinstance(decision, dict) and "modified_output" in decision:
        gate_result[_OUTPUT_KEY] = decision["modified_output"]
        # FAR-2489: this replacement value is HUMAN-authored — stamp it exactly
        # as ``deliver_manual`` does so a downstream consumer can tell the two
        # apart from agent output (the artifact's ``result`` says the gate was
        # approved; this says who wrote the payload).
        _stamp_human_output_provenance(review_id, gate_result)
    else:
        # FAR-2489 re-entry hole: this decision supplies NO human-authored
        # output (plain approve, or reject). Retire any marker an EARLIER
        # decision on this same, re-entered gate left behind, so a stale human
        # attestation can never outlive the decision that superseded it.
        _clear_human_output_provenance(review_id, gate_result)
    return gate_result


#: The closed human-decision vocabulary the resume path resolves - FAR-541.
#: Defined ABOVE its first consumer (``_hitl_review_resume_result``) so the
#: vocabulary has exactly one home — the resume path checks membership here
#: instead of inlining the set.
_HUMAN_DECISION_ACTIONS = ("approved", _REJECTED, "deliver_manual")


async def _validate_approved_revision(
    decision: Any,
    review_id: str,
    state: dict[str, Any],
    session_factory: Any,
    org_id: Any,
) -> None:
    """Refuse a gate decision given for a revision the run has since left.

    FAR-2837 / FAR-3694. The gate row records the revision it was raised for
    (``hitl_claims.revision`` = the composite digest of the run's
    ``input_hash`` and the governance-content fingerprint of its frozen
    snapshot at fire time, stamped by ``HITLManager.create_gate``). On resume
    we recompute that composite revision from the run's ``input_hash`` and its
    frozen snapshot's governance content and compare it with the stored value.
    A mismatch means the stored revision was bound to a different input
    content or governance configuration (the snapshot is immutable per run, so
    this is a stored revision from another input/snapshot or a moved input
    hash), and the decision requires a fresh human decision
    (``ApprovalRevisionStaleError``).

    Scoping / failure policy:

    * Only ``approved`` / ``deliver_manual`` are checked — a ``rejected``
      decision is a refusal, never an unsafe authorisation, so it is honoured
      regardless of revision (the caller gates the call).
    * Skipped entirely when the check itself cannot run: no ``session_factory``
      / ``org_id`` / ``state["_run_id"]`` (e.g. a pure-function resume unit
      test), or a legacy gate whose STORED ``revision`` is NULL (cannot
      validate, never fabricated).
    * A run whose current composite revision cannot be resolved (missing run
      row or snapshot, missing ``input_hash``) is STALE, never equal.
    * A failure READING the revision (transient DB error) fails OPEN with a
      warning, mirroring the other post-decision best-effort HITL seams
      (``_ground_human_gate_evidence``): the human's decision already committed
      and must not be retro-failed by a read blip. A POSITIVE mismatch fails
      CLOSED (raises) — the stale approval is never silently applied.
    """
    if session_factory is None or org_id is None:
        return
    run_id = state.get(_STATE_RUN_ID_KEY)
    if run_id is None:
        return
    # Lazy imports: keep the sqlalchemy / ORM import off this module's load path
    # (the file's established convention — see the sibling best-effort readers).
    from sqlalchemy import select

    from farna.db.models.hitl_claim import HitlClaim
    from farna.db.models.pipeline_snapshot import PipelineSnapshot
    from farna.db.models.run import Run

    approved_revision: str | None
    current_revision: str | None
    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            approved_revision = (
                await session.execute(
                    select(HitlClaim.revision).where(
                        HitlClaim.run_id == run_id,
                        HitlClaim.review_id == review_id,
                        HitlClaim.organisation_id == org_id,
                    )
                )
            ).scalar_one_or_none()
            if approved_revision is None:
                # Legacy gate / no bound revision — cannot validate; never
                # fabricate staleness.
                return
            run_row = (
                await session.execute(
                    select(Run.input_hash, PipelineSnapshot)
                    .join(PipelineSnapshot, PipelineSnapshot.id == Run.snapshot_id)
                    .where(
                        Run.id == run_id,
                        Run.organisation_id == org_id,
                        PipelineSnapshot.organisation_id == org_id,
                    )
                )
            ).one_or_none()
            current_revision = revision_for_snapshot(run_row[0], run_row[1]) if run_row is not None else None
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "hitl_review.revision_revalidation_failed",
            extra={_REVIEW_ID_KEY: review_id, _RUN_ID_KEY: str(run_id)},
        )
        return
    if approved_revision != current_revision:
        _log.warning(
            "hitl_review.stale_approval_rejected",
            extra={
                _REVIEW_ID_KEY: review_id,
                _RUN_ID_KEY: str(run_id),
                "approved_revision": approved_revision,
                "current_revision": current_revision,
            },
        )
        raise ApprovalRevisionStaleError(run_id, review_id, approved_revision, current_revision)


async def _hitl_review_resume_result(
    decision: Any,
    review_id: str,
    state: dict[str, Any],
    hitl_review_config: dict[str, Any],
    session_factory: Any,
    org_id: Any,
) -> tuple[bool, dict[str, Any] | None]:
    """Handle a resume where ``state`` carries ``_hitl_decision``.

    Returns ``(True, gate_result)`` when the human's decision resolves the
    gate, or ``(False, None)`` on first invocation so the caller proceeds to
    the condition/check/autonomy checks.

    Two fail-closed checks apply per FAR-541, and BOTH must pass:

    1. Gate identity: the decision must be STAMPED with THIS gate's id
       (``decision["review_id"] == review_id``). Decisions are per-RUN but
       consumers are per-gate, and ``_hitl_decision`` persists in state for
       the whole run (it is never cleared after consumption), so a decision
       made at an earlier gate would otherwise resolve this one with zero
       human action. A mismatched or missing stamp is ignored with a
       ``hitl_review.foreign_decision_ignored`` warning (the gate id and the
       decision's stamped gate id only — never payload content) and the gate
       falls through to re-interrupt under human_only.
    2. Action vocabulary: only recognized actions resume — ``approved`` (the
       approve-with-modification API submits ``approved`` plus a
       ``modified_output`` member, so it is covered by ``approved``),
       ``rejected``, and ``deliver_manual``. Anything else — a missing action,
       an empty ``{}``, an unknown action value — FAILS CLOSED. (A non-dict
       decision fails the identity check first: it carries no stamp.)

    Belt-and-braces against stale/foreign/empty-decision resumes per FAR-541:
    the dispatcher-reconcile F6a gate-scoping guard is the first line of
    defense, this is the second.
    """
    if decision is None:
        return (False, None)
    action = decision.get(_ACTION_KEY) if isinstance(decision, dict) else None
    stamped_gate = decision.get(_REVIEW_ID_KEY) if isinstance(decision, dict) else None
    if stamped_gate != review_id:
        _log.warning(
            "hitl_review.foreign_decision_ignored",
            extra={_REVIEW_ID_KEY: review_id, "decision_review_id": stamped_gate},
        )
        return (False, None)
    # FAR-541 / M6: the closed vocabulary lives in exactly ONE place
    # (``_HUMAN_DECISION_ACTIONS``) so this path and the Evidence grounding
    # path can never drift apart. Anything outside it fails closed here —
    # a missing action, an empty ``{}``, an unknown action value.
    if action not in _HUMAN_DECISION_ACTIONS:
        _log.warning(
            "hitl_review.malformed_decision_ignored",
            extra={_REVIEW_ID_KEY: review_id, "decision_type": type(decision).__name__, _ACTION_KEY: action},
        )
        return (False, None)
    # FAR-2837: a decision is bound to the revision the gate was raised for.
    # Re-validate it on resume for the actions that let the run PROCEED on the
    # reviewed artefact (approved / deliver_manual). A rejection is a refusal,
    # never an unsafe authorisation, so it is honoured regardless of revision —
    # only the positive actions can apply an approval to code the approver never
    # saw. Raises ApprovalRevisionStaleError when the revision has moved.
    if action != _REJECTED:
        await _validate_approved_revision(decision, review_id, state, session_factory, org_id)
    if action == "deliver_manual":
        gate_result = _hitl_review_deliver_manual_result(review_id, decision)
        _inject_answer_state(review_id, decision, gate_result[1])
        return gate_result
    is_rejected = action == _REJECTED
    await _dispatch_reject_correction_best_effort(state, decision, review_id, hitl_review_config, session_factory, org_id)
    ar_result = _hitl_review_approve_reject_result(review_id, decision, is_rejected, hitl_review_config.get("reject_disposition"))
    _inject_answer_state(review_id, decision, ar_result)
    return (True, ar_result)


def _human_gated_dtos(check_definitions: Sequence[CheckDefDTO]) -> list[CheckDefDTO]:
    """The HUMAN-governed, gate-owned DTOs baked into this gate.

    Extracted from :func:`_ground_human_gate_evidence` for the
    cognitive-complexity budget (S3776); behaviour unchanged.
    """
    return [dto for dto in check_definitions if getattr(dto, "policy_gate_evaluation_mode", None) == "human" and dto.policy_gate_id is not None]


def _build_human_gate_decision(action: Any, decision: Any) -> Any:
    """Construct the resolver's ``HumanDecision`` from the resume payload.

    Extracted from :func:`_ground_human_gate_evidence` for the
    cognitive-complexity budget (S3776); behaviour unchanged. The lazy import
    runs at call time so this MUST be called inside the fail-open guard
    (criterion 12): the resume path only resolves the three recognised
    actions (anything else fails closed before this call) and the cast
    carries a stray value through to the resolver's fail-closed branch.
    """
    from farna.core.check_engine.policy_gate import HumanDecision

    return HumanDecision(
        action=cast("Any", action),
        decided_by=decision.get("decided_by") if isinstance(decision, dict) else None,
        reason=decision.get(_REASON_KEY) if isinstance(decision, dict) else None,
    )


async def _ground_one_human_gate_evidence(
    session: Any,
    dto: CheckDefDTO,
    *,
    human_decision: Any,
    gate_actions_in_set: set[Any],
    org_id: Any,
    run_id: Any,
    review_id: str,
    action: Any,
) -> None:
    """Resolve and ground ONE human-gated DTO on an Evidence row.

    Extracted from :func:`_ground_human_gate_evidence` for the
    cognitive-complexity budget (S3776); behaviour unchanged. Called with the
    session already open, inside the fail-open guard (criterion 12). The
    lazy imports run at call time and therefore stay inside that guard.
    """
    from farna.core.check_engine.evidence_layer import append_evidence
    from farna.core.check_engine.policy_gate import (
        HumanGateView,
        resolve_human_evaluation,
    )
    from farna.db.run_ownership import resolve_run_owner_team_id

    # Re-checked here so mypy narrows policy_gate_id (the list comprehension
    # filter in ``_human_gated_dtos`` does not narrow the element type).
    if dto.policy_gate_id is None:
        return
    if dto.failure_behaviour not in gate_actions_in_set:
        # Loud, but deliberately NOT a skip: the live row's CHECK admits
        # ``escalate`` - FAR-1694 - while the Outcome contract does not, so the
        # resolver fail-closes the out-of-set action to ``block`` (M3) and the
        # decision is still grounded (criterion 9).
        _log.warning(
            "hitl_review.human_gate_action_out_of_set",
            extra={
                _REVIEW_ID_KEY: review_id,
                "policy_gate_id": str(dto.policy_gate_id),
                _ACTION_KEY: dto.failure_behaviour,
            },
        )
    outcome = resolve_human_evaluation(
        HumanGateView(
            policy_gate_id=dto.policy_gate_id,
            check_id=dto.id,
            # Live rows carry a plain `str` action (the CHECK
            # admits escalate); the resolver narrows it.
            action=cast("Any", dto.failure_behaviour),
            version=dto.policy_gate_version or 1,
        ),
        human_decision,
    )
    if not isinstance(outcome.result, bool):
        # result=None (unrecognised action) is not a decision —
        # nothing to ground.
        _log.warning(
            "hitl_review.human_gate_evidence_unresolved_decision",
            extra={
                _REVIEW_ID_KEY: review_id,
                "policy_gate_id": str(dto.policy_gate_id),
                _HUMAN_ACTION_KEY: action,
            },
        )
        return
    append_evidence(
        session,
        organisation_id=org_id,
        key=f"gate_decision_{dto.policy_gate_id}",
        subject_type="run",
        subject_id=str(run_id),
        value=outcome.result,
        producer_type="policy_gate",
        producer_id=dto.policy_gate_id,
        # ADR 070 Phase 1A: the fact belongs to the run's team. Resolved from the
        # run (never the live pipeline) in this same transaction; NULL when the
        # run's pipeline is org-level or the run is legacy-unowned.
        owner_team_id=await resolve_run_owner_team_id(session, run_id),
    )


async def _ground_human_gate_evidence_body(
    decision: Any,
    check_definitions: Sequence[CheckDefDTO],
    *,
    session_factory: Any,
    org_id: Any,
    run_id: Any,
    review_id: str,
    action: Any,
) -> None:
    """Post-decision grounding body, executed INSIDE the fail-open guard.

    Extracted from :func:`_ground_human_gate_evidence` for the
    cognitive-complexity budget (S3776); behaviour unchanged. Every line
    that can raise after the human's decision committed runs here — the DTO
    scan, the missing-context bail, the lazy imports, the ``HumanDecision``
    construction, the session and the Evidence writes (criterion 12).
    """
    human_dtos = _human_gated_dtos(check_definitions)
    if not human_dtos:
        return

    if session_factory is None or org_id is None or run_id is None:
        _log.warning(
            "hitl_review.human_gate_evidence_grounding_skipped",
            extra={
                _REVIEW_ID_KEY: review_id,
                _RUN_ID_KEY: str(run_id),
                _HUMAN_ACTION_KEY: action,
                _REASON_KEY: "missing_session_org_or_run",
            },
        )
        return

    from farna.core.check_engine.policy_gate import HumanGateAction

    human_decision = _build_human_gate_decision(action, decision)

    # M6: the gate-action vocabulary is DERIVED from the policy_gate
    # module's HumanGateAction literal — never restated here, so the
    # two cannot drift.
    gate_actions_in_set = set(get_args(HumanGateAction))

    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        await set_rls_execution_context(session)
        for dto in human_dtos:
            await _ground_one_human_gate_evidence(
                session,
                dto,
                human_decision=human_decision,
                gate_actions_in_set=gate_actions_in_set,
                org_id=org_id,
                run_id=run_id,
                review_id=review_id,
                action=action,
            )


async def _ground_human_gate_evidence(
    decision: Any,
    check_definitions: Sequence[CheckDefDTO] | None,
    *,
    session_factory: Any,
    org_id: Any,
    run_id: Any,
    review_id: str,
) -> None:
    """Ground a human gate decision on Evidence rows - FAR-939 chunk 12 §3.4).

    For EACH human-governed check DTO baked into this gate, append ONE
    Evidence row through the store's single write path
    (``append_evidence`` → ``assert_write_authorisation``, which fails
    CLOSED on an unowned key):

    * ``key`` = ``gate_decision_<policy_gate_id>``
    * ``subject_type`` / ``subject_id`` = ``run`` / ``<run_id>``
    * ``value`` = the gate's boolean evaluation result — ``true`` for
      ``approved`` / ``deliver_manual``, ``false`` for ``rejected``
      (resolved through ``resolve_human_evaluation``; the configured
      enforcement ``warn``/``block`` is NOT duplicated into ``value``)
    * ``producer_type`` / ``producer_id`` = ``policy_gate`` /
      ``<policy_gate_id>``

    The human's decision has ALREADY committed in the route transaction
    before resume runs, so the grounding write is **fail-open with a
    structured log** — it must never retro-fail an already-committed
    decision (mirrors chunk 4's fail-open decision-record philosophy).
    The guard covers the WHOLE post-decision body — the extracted
    :func:`_ground_human_gate_evidence_body` runs entirely inside this
    ``try``, so the DTO scan, the lazy imports, the ``HumanDecision``
    construction, the session and the Evidence write are all inside it
    (criterion 12 / §3.4). ``CancelledError`` propagates.

    Called from the gate node's RESUME path only — the write happens after
    the human's decision exists, never before. No ``PolicyGateDecision``
    row is written here (chunk 12 §3.5 — the reconciler's NULL
    ``check_result_id`` invariant stays absolute).
    """
    if not check_definitions:
        return
    action = decision.get(_ACTION_KEY) if isinstance(decision, dict) else None
    # M8 (criterion 12): EVERYTHING that can raise after the human's
    # decision committed lives INSIDE this fail-open guard — including the
    # lazy imports and the HumanDecision construction (which the body
    # performs), which previously sat above the ``try`` and could escape
    # ``resume`` with the decision already durable.
    try:
        await _ground_human_gate_evidence_body(
            decision,
            check_definitions,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            review_id=review_id,
            action=action,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        # Fail-OPEN: the human's decision already committed in the route
        # transaction — a grounding failure must never retro-fail it.
        _log.warning(
            "hitl_review.human_gate_evidence_grounding_failed",
            extra={
                _REVIEW_ID_KEY: review_id,
                _RUN_ID_KEY: str(run_id),
                "organisation_id": str(org_id),
                _HUMAN_ACTION_KEY: action,
            },
            exc_info=True,
        )


#: Deterministic cap for each serialised ``condition_result`` member carried
#: in the interrupt payload - FAR-688. The matched value is derived from run
#: STATE (node outputs — redacted, then bounded); the expression is
#: user-authored but can exceed the REST save contract's 500-char cap on an
#: MCP-authored graph (which bypasses the Pydantic contract), so BOTH members
#: are bounded before they can reach persistence (the checkpointer persists
#: interrupt payloads) or the briefing. A sliced member carries the shared
#: truncation marker (WITHIN the cap).
_CONDITION_RESULT_FIELD_MAX_CHARS = 2000


def _serialize_condition_value(value: Any) -> str:
    """Serialise a matched condition value deterministically, redacted + bounded.

    FAR-688: the value the JMESPath condition matched is derived from run
    state (node outputs — agent/connector content), so it runs through the
    shared redaction primitive BEFORE truncation - FAR-163: a secret
    straddling the cut point must still be removed) and is then bounded,
    marked when sliced. Serialisation reuses the briefing's deterministic
    serializer (:func:`farna.core.pipeline_engine.hitl_context.serialize_value`)
    instead of re-implementing it; the slice carries the marker WITHIN the cap.
    """
    scrubbed_value, _changed = scrub_credentials(value, sentinel=_REDACTED_SENTINEL, scrub_keys=True)
    return slice_with_marker(sanitize_error_text(serialize_value(scrubbed_value)), _CONDITION_RESULT_FIELD_MAX_CHARS)


def _bound_condition_expression(expression: str) -> str:
    """The payload's ``condition_result.expression``, bounded with the marker.

    User-authored (save-time) text, so redaction does not apply — but the cap
    does: an MCP-authored graph bypasses the REST 500-char condition cap and
    the expression rides into checkpointer-persisted payloads. The marker is
    carved out of the slice (WITHIN the cap).
    """
    return slice_with_marker(expression, _CONDITION_RESULT_FIELD_MAX_CHARS)


def _hitl_review_condition_evaluate(review_id: str, condition_expr: str | None, state: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    """Evaluate the conditional-gate JMESPath expression - FAR-688.

    Returns ``(skip_artifact, condition_result)``:

    * No condition → ``(None, None)`` — the gate fires unconditionally.
    * Falsy result → ``(condition_skipped artifact, None)`` — the gate is
      skipped entirely (no interrupt); the raw result stays in the artifact
      (mirrors the pre-refactor behaviour).
    * Truthy result → ``(None, payload)`` — the gate proceeds and the payload
      rides in the interrupt payload (``{"expression", "value"}``): the
      MATCHED value + the expression that produced it, so the fire-time
      briefing records what actually made the condition true instead of
      re-guessing it from the expression string - FAR-613's regex heuristic
      extracts zero node ids for conditions authored against merged-state
      keys like ``output.score > 0.5``).
    """
    if not condition_expr:
        return None, None
    try:
        result = evaluate_jmespath_result(state, condition_expr)
    except JMESPathError:
        # Compile failures are surfaced as a plain ValueError by
        # ``compile_jmespath`` (below). A JMESPathError reaching here is a
        # RUNTIME error during ``search`` (e.g. a type error in a function) and
        # must percolate as a JMESPathError node error, not be re-labelled as an
        # invalid expression — the expression itself parsed fine.
        raise
    except ValueError:
        _log.exception("hitl_review.invalid_condition", extra={"condition": condition_expr})
        raise ValueError(f"Invalid HITL gate condition expression: {condition_expr}") from None
    if not bool(result):
        # Condition falsy — skip the gate entirely. Preserve the raw result
        # in the artifact (mirrors the pre-refactor behaviour).
        return (
            _build_hitl_review_artifact(
                review_id,
                "condition_skipped",
                condition=condition_expr,
                condition_result=result,
            ),
            None,
        )
    return None, {
        _EXPRESSION_KEY: _bound_condition_expression(condition_expr),
        "value": _serialize_condition_value(result),
    }


async def _run_gate_checks(
    state: dict[str, Any],
    check_definitions: Sequence[CheckDefDTO] | None,
    node_type_map: dict[str, str] | None,
    review_id: str,
    session_factory: Any,
    org_id: Any,
    *,
    approved_escalations: Sequence[Any] = (),
) -> dict[str, CheckResult]:
    """Run the gate's node-scoped checks (check-before-interrupt) and persist results.

    Per-check compute→persist→decide (persist-before-decide, FAR-971 chunk 2).
    Each ``CheckResult`` is committed in its own transaction *before* the
    block/warn decision is taken, so a ``block`` check's result is always
    durable when ``CheckBlockedError`` propagates.
    """
    if not check_definitions:
        return {}
    _run_id = state.get(_STATE_RUN_ID_KEY)

    def _resolve_check_target_for_gate(check_def: CheckDefDTO) -> Any:
        """Per-check target resolution (Defect 4 fix)."""
        return _resolve_gate_check_target(state, check_def.node_id, node_type_map)

    def _on_gate_check_result(check_def: CheckDefDTO, result: CheckResult) -> None:
        """Per-check structured log (Defect 3 fix — restores dropped log)."""
        _log.info(
            "hitl_review.check_result",
            extra={
                _REVIEW_ID_KEY: review_id,
                _CHECK_NAME_KEY: check_def.name,
                "check_id": str(check_def.id),
                "passed": result.passed,
                "score": result.score,
                "detail": result.detail,
            },
        )

    return await run_checks_persist_before_decide(
        check_defs=check_definitions,
        resolve_check_target=_resolve_check_target_for_gate,
        run_id=_run_id,  # None ⇒ no persistence (Defect 2 fix: no uuid4)
        org_id=org_id,
        session_factory=session_factory,
        node_id=review_id,
        resolve_model_judge=resolve_model_judge_callable,
        on_check_result=_on_gate_check_result,
        approved_escalations=approved_escalations,
    )


def _hitl_review_check_condition_skip(
    review_id: str,
    check_condition_raw: Any,
    check_results_by_name: dict[str, CheckResult],
) -> dict[str, Any] | None:
    """Evaluate the check-reference condition against captured check results."""
    if check_condition_raw is not None and check_results_by_name:
        check_name: str = check_condition_raw.get(_CHECK_NAME_KEY, "")
        threshold: float = check_condition_raw.get(_THRESHOLD_KEY, 0.0)
        operator: str = check_condition_raw.get(_OPERATOR_KEY, "lt")
        matched_result = check_results_by_name.get(check_name)
        if matched_result is not None:
            score: float = matched_result.score or 0.0
            condition_true: bool = _evaluate_check_condition(score, threshold, operator)
            _log.info(
                "hitl_review.check_condition",
                extra={
                    _REVIEW_ID_KEY: review_id,
                    _CHECK_NAME_KEY: check_name,
                    "score": score,
                    _THRESHOLD_KEY: threshold,
                    _OPERATOR_KEY: operator,
                    "condition_true": condition_true,
                },
            )
            if not condition_true:
                return _build_hitl_review_artifact(
                    review_id,
                    "condition_skipped",
                    condition=check_condition_raw,
                    condition_result=False,
                )
    return None


def _hitl_review_autonomy_result(
    review_id: str,
    state: dict[str, Any],
    human_only: bool,
    *,
    earned_live: str | None = None,
    gating_enabled: bool = False,
    unavailable_reason: str | None = None,
) -> tuple[AutonomyResolution, dict[str, Any] | None]:
    """Resolve the ceiling-clamped autonomy level; return skip/auto-approve artifact, if any.

    ``earned_live`` / ``gating_enabled`` - FAR-1175 - are read by the async gate
    caller (the pipeline's live earned level + the org's ``autonomy_gating``
    flag) and forwarded to :func:`resolve_autonomy`, which combines the live
    earned level with the run's pinned-at-start level. Defaults reproduce the
    S0 signature exactly so existing callers/tests are unaffected.
    """
    run_context: dict[str, Any] = state.get("run_context") or {}
    pipeline_default: str | None = run_context.get("_pipeline_default_autonomy")
    resolution = resolve_autonomy(
        pipeline_default,
        run_context,
        earned_live=earned_live,
        gating_enabled=gating_enabled,
        state_unavailable=unavailable_reason is not None,
    )
    autonomy = resolution.effective
    human_only_effective: bool = human_only

    # human_only overrides everything — always interrupt.
    if not human_only_effective and should_skip_hitl_review(autonomy):
        # fully_autonomous: silently skip the gate.
        return (resolution, _build_hitl_review_artifact(review_id, "skipped", autonomy=autonomy.value))
    if not human_only_effective and should_notify_on_complete(autonomy):
        # notify_on_complete: auto-approve, record notification artifact.
        return (
            resolution,
            _build_hitl_review_artifact(review_id, "auto_approved", autonomy=autonomy.value),
        )
    return (resolution, None)


def _resolve_subject_parent_and_key(
    subject_path: str,
    state: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve the parent container and leaf key for a JMESPath subject_path.

    Walks the path prefix (everything before the last ``.key`` segment) to
    find the dict that holds the subject value, and returns that dict plus
    the leaf key.  Used by FAR-862 so the frontend can reconstruct a
    shape-preserving ``modified_output``.

    Failure-isolated by contract: any resolution error returns ``(None, None)``
    — the frontend then hides the editor (fail-safe).
    """
    # Find the last `.` that separates a parent expression from a leaf key.
    # The leaf must be a simple identifier after the last dot.  Expressions
    # like `a.b["key"]` or filter syntax are treated as unresolvable.
    last_dot = subject_path.rfind(".")
    if last_dot <= 0:
        return None, None
    prefix = subject_path[:last_dot]
    leaf_key = subject_path[last_dot + 1 :]
    if not leaf_key or not leaf_key.isidentifier():
        return None, None
    try:
        compiled_prefix = compile_jmespath(prefix)
        parent = compiled_prefix.search(state)
        if isinstance(parent, dict) and leaf_key in parent:
            return parent, leaf_key
    except Exception:
        _log.debug(
            "hitl_review.subject_parent_resolution_failed",
            extra={_SUBJECT_PATH_KEY: subject_path, "prefix": prefix, "leaf_key": leaf_key},
            exc_info=True,
        )
    return None, None


async def _resolve_live_autonomy(
    *,
    org_id: uuid.UUID | None,
    session_factory: Callable[..., Any] | None,
    pipeline_id: Any,
    run_id: Any,
    decision_point: str,
) -> tuple[bool, str | None, str | None]:
    gating_enabled = False
    try:
        gating_enabled = await is_autonomy_gating_enabled(org_id=org_id)
        if not gating_enabled:
            return False, None, None
        earned_live = await read_live_earned_autonomy(session_factory, org_id=org_id, pipeline_id=pipeline_id)
    except AutonomyStateUnavailableError as exc:
        _log.warning(
            "autonomy.state_unavailable_human_required",
            extra={_REASON_KEY: exc.reason, _RUN_ID_KEY: str(run_id), "decision_point": decision_point},
        )
        return gating_enabled, None, exc.reason
    return True, earned_live, None


async def _emit_autonomy_clamp_event(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    run_id: Any,
    pipeline_id: Any,
    review_id: str,
    resolution: AutonomyResolution,
) -> None:
    if not (resolution.clamped and resolution.requested is not None):
        return
    await emit_autonomy_clamp_telemetry(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        review_id=review_id,
        requested=resolution.requested.value,
        effective=resolution.effective.value,
        ceiling=resolution.ceiling.value,
        # FAR-1163: carry the pipeline id (seeded into state by the executor
        # alongside _run_id/_org_id) — without it every production clamp event
        # had pipeline_id: null while the unit test passed it explicitly.
        pipeline_id=pipeline_id,
    )


async def _emit_autonomy_level_applied(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    run_id: Any,
    pipeline_id: Any,
    review_id: str,
    autonomy_level: str,
    gate_outcome: str,
    human_only: bool,
    reason: str | None = None,
    capped_at_earned: bool = False,
) -> None:
    """Record the effective autonomy granted on a gate (skip / auto-approve / fired)."""
    await emit_autonomy_telemetry(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        review_id=review_id,
        autonomy_level=autonomy_level,
        gate_outcome=gate_outcome,
        human_only=human_only,
        # FAR-1163: carry the pipeline id so the level-applied event is joinable.
        pipeline_id=pipeline_id,
        reason=reason,
        capped_at_earned=capped_at_earned,
    )


def _resolve_hitl_subject(subject_path: str | None, state: dict[str, Any], review_id: str) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Resolve ``subject_path`` against ``state`` (failure-isolated) — FAR-859 / FAR-862.

    Returns ``(resolved_subject, subject_parent, subject_leaf_key)``; a bad path
    or an unresolvable value yields ``(None, None, None)``. The parent container
    and leaf key let the frontend reconstruct a shape-preserving
    ``modified_output``.
    """
    if not subject_path:
        return None, None, None
    resolved_subject: str | None = None
    resolved_subject_parent: dict[str, Any] | None = None
    resolved_subject_leaf_key: str | None = None
    try:
        compiled_subject = compile_jmespath(subject_path)
        subject_value = compiled_subject.search(state)
        if subject_value is not None:
            # The interrupt payload is checkpointed durably, so scrub the
            # structured subject (key-named and secret-shaped values) BEFORE
            # serialising and persisting it (OBS-02).
            scrubbed_subject, _changed = scrub_credentials(subject_value, sentinel=_REDACTED_SENTINEL, scrub_keys=True)
            resolved_subject = serialize_value(scrubbed_subject)
            raw_parent, resolved_subject_leaf_key = _resolve_subject_parent_and_key(subject_path, state)
            if raw_parent is not None:
                scrubbed_parent, _parent_changed = scrub_credentials(raw_parent, sentinel=_REDACTED_SENTINEL, scrub_keys=True)
                resolved_subject_parent = scrubbed_parent
    except Exception:
        _log.debug(
            "hitl_review.subject_path_resolution_failed",
            extra={_REVIEW_ID_KEY: review_id, _SUBJECT_PATH_KEY: subject_path},
            exc_info=True,
        )
    return resolved_subject, resolved_subject_parent, resolved_subject_leaf_key


def _rejected_human_mode_escalation_dto(
    decision: Any,
    check_definitions: Sequence[CheckDefDTO] | None,
) -> CheckDefDTO | None:
    """The human-governed ``escalate`` DTO when the human REJECTED this gate.

    FAR-1694 S5 human-mode parity: a human-mode policy gate configured with
    ``action="escalate"`` routes a rejection into a second human escalation
    review instead of a terminal block — ``escalate`` is a routing transition,
    not a terminal resolution. Returns None for any non-rejection decision or
    when no human-governed escalate DTO is bound to the gate.
    """
    action = decision.get(_ACTION_KEY) if isinstance(decision, dict) else None
    if action != _REJECTED or not check_definitions:
        return None
    for dto in check_definitions:
        if getattr(dto, "policy_gate_evaluation_mode", None) == "human" and dto.failure_behaviour == "escalate" and dto.policy_gate_id is not None:
            return dto
    return None


def _human_gate_escalation(
    dto: CheckDefDTO,
    *,
    gate_review_id: str,
    run_id: Any,
    decision: Any,
) -> PolicyGateEscalation:
    """Build the escalation record for a rejected human-mode escalate gate."""
    node_id = str(dto.node_id or gate_review_id)
    raw_reason = decision.get(_REASON_KEY) if isinstance(decision, dict) else None
    return PolicyGateEscalation(
        review_id=make_policy_gate_escalation_review_id(node_id, ESCALATION_STAGE_GATE_NODE),
        run_id=str(run_id) if run_id is not None else "",
        node_id=node_id,
        policy_gate_id=str(dto.policy_gate_id),
        check_id=str(dto.id),
        check_name=dto.name,
        check_result_id=None,
        stage=ESCALATION_STAGE_GATE_NODE,
        origin=ESCALATION_ORIGIN_HUMAN_GATE,
        reason=str(raw_reason or "human-mode policy gate rejected"),
    )


def _suspend_gate_node_escalation(
    state: dict[str, Any],
    escalation: PolicyGateEscalation,
) -> None:
    """Log the suspension and raise the LangGraph interrupt.

    ``state`` is intentionally not mutated: LangGraph discards in-place state
    mutations made before ``interrupt()``. The pending context is persisted on
    the claim's ``gate_config_json`` at fire time (``_create_interrupt_gate_row``
    stamps the interrupt payload's ``escalation`` dict) and read back from the
    durable claim on resume. If ``interrupt()`` returns without raising (a
    mocked runtime), fail closed rather than continuing past a required
    escalation.
    """
    _log.info(
        "policy_gate.escalation_suspended",
        extra={
            _REVIEW_ID_KEY: escalation.review_id,
            "node_id": escalation.node_id,
            "policy_gate_id": escalation.policy_gate_id,
            "check_id": escalation.check_id,
            "origin": escalation.origin,
            "stage": escalation.stage,
        },
    )
    interrupt(policy_gate_escalation_interrupt_payload(escalation))
    raise CheckBlockedError(
        escalation.check_name or "policy_gate_escalation",
        "policy gate escalation interrupt returned without a human decision; failing closed",
    )


async def _load_gate_node_escalation(
    *,
    session_factory: Any,
    run_id: Any,
    org_id: Any,
    review_key: str,
    gate_review_id: str,
) -> PolicyGateEscalation:
    """Load and validate the pending gate-node escalation from the claim row.

    A missing, malformed or mismatched claim context fails closed with
    ``CheckBlockedError`` without re-interrupting.
    """
    gate_config = await escalation_claims.load_escalation_gate_config(
        session_factory,
        run_id=run_id,
        org_id=org_id,
        review_id=review_key,
    )
    escalation = PolicyGateEscalation.from_mapping(gate_config.get(POLICY_GATE_ESCALATION_CONFIG_KEY)) if isinstance(gate_config, dict) else None
    if escalation is None or escalation.review_id != review_key or escalation.stage != ESCALATION_STAGE_GATE_NODE:
        _log.error(
            "policy_gate.escalation_record_missing",
            extra={_REVIEW_ID_KEY: review_key, "gate_review_id": gate_review_id},
        )
        raise CheckBlockedError("policy_gate_escalation", "policy gate escalation record is missing or malformed; failing closed")
    return escalation


async def _resolve_pending_gate_node_escalation(
    state: dict[str, Any],
    *,
    gate_review_id: str,
    session_factory: Any,
    org_id: Any,
) -> dict[str, Any] | None:
    """Resolve a gate-node policy-gate escalation decision on resume.

    Pending context is read from the claim's ``gate_config_json`` at fire time,
    not from graph state (LangGraph discards in-place state mutations made
    before ``interrupt()``). Returns None when the resume decision is not a
    gate-node policy-gate escalation. Otherwise returns
    ``{"origin", "escalation", "decision", "exemption"}`` after recording the
    human's decision on Evidence + audit. Rejection fails closed with
    ``CheckBlockedError``; an approved check escalation returns its one-shot
    exemption evidence for the caller's state update. A missing, malformed or
    mismatched claim context fails closed without re-interrupting. An unknown
    or foreign decision re-interrupts; a non-dict interrupt replay fails closed.
    """
    decision = state.get(_STATE_HITL_DECISION_KEY)
    if not isinstance(decision, dict):
        return None
    review_id = decision.get(_REVIEW_ID_KEY)
    if not is_gate_node_policy_gate_escalation_review_id(review_id):
        return None
    review_key = cast("str", review_id)
    run_id = state.get(_STATE_RUN_ID_KEY)
    escalation = await _load_gate_node_escalation(
        session_factory=session_factory,
        run_id=run_id,
        org_id=org_id,
        review_key=review_key,
        gate_review_id=gate_review_id,
    )
    payload = policy_gate_escalation_interrupt_payload(escalation)
    current: dict[str, Any] = decision
    while True:
        action = current.get(_ACTION_KEY)
        stamped_gate = current.get(_REVIEW_ID_KEY)
        if stamped_gate == escalation.review_id and action in _HUMAN_DECISION_ACTIONS:
            break
        _log.warning(
            "policy_gate.escalation_decision_rejected_state",
            extra={
                _REVIEW_ID_KEY: escalation.review_id,
                "decision_review_id": stamped_gate,
                _ACTION_KEY: action,
            },
        )
        replay = interrupt(payload)
        if not isinstance(replay, dict):
            raise CheckBlockedError(
                escalation.check_name or "policy_gate_escalation",
                "policy gate escalation resume value was not a decision; failing closed",
            )
        current = replay
    approved = action != _REJECTED
    await record_policy_gate_escalation_resolution(
        session_factory,
        org_id=org_id,
        run_id=run_id,
        escalation=escalation,
        approved=approved,
    )
    if not approved:
        raise CheckBlockedError(
            escalation.check_name or "policy_gate_escalation",
            f"policy gate escalation rejected by the human reviewer: {escalation.check_name or escalation.check_id}",
        )
    exemption_evidence: dict[str, str] | None = None
    if escalation.origin != ESCALATION_ORIGIN_HUMAN_GATE:
        exemption_evidence = policy_gate_escalation_exemption(escalation).evidence()
    return {
        "origin": escalation.origin,
        "escalation": escalation,
        "decision": current,
        "exemption": exemption_evidence,
    }


async def _resolve_hitl_entry_gate(
    state: dict[str, Any],
    *,
    review_id: str,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    hitl_review_config: dict[str, Any],
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    escalation_result = await _resolve_pending_gate_node_escalation(
        state,
        gate_review_id=review_id,
        session_factory=session_factory,
        org_id=org_id,
    )
    if escalation_result is not None and escalation_result["origin"] == ESCALATION_ORIGIN_HUMAN_GATE:
        approval = _hitl_review_approve_reject_result(
            review_id,
            escalation_result["decision"],
            False,
            hitl_review_config.get("reject_disposition"),
        )
        return None, {**approval, _STATE_HITL_DECISION_KEY: None}
    granted_evidence = escalation_result["exemption"] if escalation_result is not None else None
    return granted_evidence, None


async def _handle_hitl_gate_resume(
    state: dict[str, Any],
    *,
    check_definitions: Sequence[CheckDefDTO] | None,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    review_id: str,
) -> None:
    await _ground_human_gate_evidence(
        state.get(_STATE_HITL_DECISION_KEY),
        check_definitions,
        session_factory=session_factory,
        org_id=org_id,
        run_id=state.get(_STATE_RUN_ID_KEY),
        review_id=review_id,
    )
    rejected_human_escalation = _rejected_human_mode_escalation_dto(
        state.get(_STATE_HITL_DECISION_KEY),
        check_definitions,
    )
    if rejected_human_escalation is not None:
        _suspend_gate_node_escalation(
            state,
            _human_gate_escalation(
                rejected_human_escalation,
                gate_review_id=review_id,
                run_id=state.get(_STATE_RUN_ID_KEY),
                decision=state.get(_STATE_HITL_DECISION_KEY),
            ),
        )


async def _run_hitl_gate_checks(
    state: dict[str, Any],
    *,
    check_definitions: Sequence[CheckDefDTO] | None,
    node_type_map: dict[str, str] | None,
    review_id: str,
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    granted_evidence: dict[str, str] | None,
) -> dict[str, CheckResult]:
    approved_escalations = approved_escalations_from_state(state)
    if granted_evidence is not None:
        approved_escalations.append(granted_evidence)
    try:
        return await _run_gate_checks(
            state,
            check_definitions,
            node_type_map,
            review_id,
            session_factory,
            org_id,
            approved_escalations=approved_escalations,
        )
    except PolicyGateEscalationRequiredError as exc:
        _suspend_gate_node_escalation(
            state,
            build_policy_gate_escalation(
                exc,
                run_id=state.get(_STATE_RUN_ID_KEY),
                stage=ESCALATION_STAGE_GATE_NODE,
                origin=ESCALATION_ORIGIN_POLICY_GATE,
            ),
        )
        return {}


async def _resolve_hitl_autonomy_gate(
    state: dict[str, Any],
    *,
    org_id: uuid.UUID | None,
    session_factory: Callable[..., Any] | None,
    review_id: str,
    human_only: bool,
) -> tuple[AutonomyResolution, dict[str, Any] | None, str | None]:
    gating_enabled, earned_live, unavailable_reason = await _resolve_live_autonomy(
        org_id=org_id,
        session_factory=session_factory,
        pipeline_id=state.get(_STATE_PIPELINE_ID_KEY),
        run_id=state.get(_STATE_RUN_ID_KEY),
        decision_point=review_id,
    )
    resolution, autonomy_result = _hitl_review_autonomy_result(
        review_id,
        state,
        human_only,
        earned_live=earned_live,
        gating_enabled=gating_enabled,
        unavailable_reason=unavailable_reason,
    )
    await _emit_autonomy_clamp_event(
        session_factory=session_factory,
        org_id=org_id,
        run_id=state.get(_STATE_RUN_ID_KEY),
        pipeline_id=state.get(_STATE_PIPELINE_ID_KEY),
        review_id=review_id,
        resolution=resolution,
    )
    return resolution, autonomy_result, unavailable_reason


def make_check_barrier_fn(
    source_node_id: str,
    *,
    check_definitions: Sequence[CheckDefDTO] | None = None,
    session_factory: Callable[..., Any] | None = None,
    org_id: uuid.UUID | None = None,
    node_type_map: dict[str, str] | None = None,
    barrier_id: str | None = None,
) -> Any:
    """Return an automated check-only barrier node function (ADR 078, FAR-3701).

    The barrier is compiled between a source node that carries a node-scoped
    automatic ``failure_behaviour='block'`` check and EVERY forwarding route
    (successors, HITL gates, routers, conditional/LLM/loop branches) from that
    node. It has no human, no review row and no autonomy decision: it runs the
    source's block checks through the same ``_run_gate_checks``
    persistence/decide path a HITL gate uses, raises ``CheckBlockedError`` on
    failure in every autonomy level (including ``fully_autonomous``), and
    otherwise returns an empty update so every route proceeds normally.
    Guardrail and human-governed checks are not barrier-owned (see
    ``is_blocking_check_dto``); warn/observation checks stay post-node.
    """
    gate_id = barrier_id or f"check_barrier_{source_node_id}"
    block_definitions: list[CheckDefDTO] = [dto for dto in (check_definitions or ()) if is_blocking_check_dto(dto)]

    async def _check_barrier(state: dict[str, Any]) -> dict[str, Any]:
        await _run_gate_checks(
            state,
            block_definitions,
            node_type_map,
            gate_id,
            session_factory,
            org_id,
        )
        return {}

    _check_barrier.__name__ = f"check_barrier_{source_node_id}"
    return _check_barrier


def make_hitl_review_fn(
    hitl_review_config: dict[str, Any],
    *,
    check_definitions: Sequence[CheckDefDTO] | None = None,
    session_factory: Callable[..., Any] | None = None,
    org_id: uuid.UUID | None = None,
    node_type_map: dict[str, str] | None = None,
) -> Any:
    """Return a node function that raises a HITL interrupt.

    The node checks the effective autonomy level from ``run_context`` at
    runtime.  If the gate should be bypassed (autonomous mode) or
    auto-approved (notify mode), no interrupt is raised.

    Conditional gating:
      If ``hitl_review_config`` contains a ``condition`` JMESPath expression,
      it is evaluated against the current state.  If the result is falsy
      the gate is skipped entirely (no autonomy or decision checks).

    Check-before-interrupt:
      If ``check_definitions`` is provided, each definition is evaluated
      against the current state *after* the condition check but *before*
      the interrupt.  Any check with ``failure_behaviour='block'`` that
      fails raises ``CheckBlockedError``, preventing the interrupt.

      Checks target the SOURCE node's CONTRACT output (the agent's actual
      return) when ``node_type_map`` is provided — the same target the
      standalone ``_run_post_node_checks`` path validates — rather than the
      whole merged state (whose ``output`` key holds the outer envelope /
      telemetry for a sandbox_agent).  Without a type map the whole state is
      used as before.

      If ``session_factory`` is provided, check results are persisted to
      the ``check_results`` table.

    On resume (via ``aupdate_state`` + ``astream_events(None, config)``),
    the node is re-invoked with ``state["_hitl_decision"]`` populated.
    It then returns artifacts reflecting the human's decision.
    """
    review_id: str = hitl_review_config.get(_REVIEW_ID_KEY, "gate")
    # FAR-609: the human_only default lives in the shared resolver module — a
    # gate config that omits the flag is human-only (every HITL gate defaults
    # to human_only: true; opting out requires an explicit false).
    human_only: bool = human_only_effective(hitl_review_config)
    condition_expr: str | None = hitl_review_config.get("condition")
    check_condition_raw: dict[str, Any] | None = hitl_review_config.get("check_condition")
    required_team_id: str | None = _normalize_required_team_id(review_id, hitl_review_config.get("required_team_id"))
    subject_path: str | None = hitl_review_config.get(_SUBJECT_PATH_KEY)

    async def _hitl_review(state: dict[str, Any]) -> dict[str, Any]:
        # --- Pending policy-gate escalation resolution FAR-1694 S5 — always first ---
        granted_evidence, escalation_response = await _resolve_hitl_entry_gate(
            state,
            review_id=review_id,
            session_factory=session_factory,
            org_id=org_id,
            hitl_review_config=hitl_review_config,
        )
        if escalation_response is not None:
            return escalation_response

        def _attach_exemptions(result: dict[str, Any]) -> dict[str, Any]:
            if granted_evidence is None:
                return result
            return {
                **result,
                # Only the newly granted entry: the key is concatenated by the
                # graph reducer, so this appends to any prior exemptions.
                POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY: [granted_evidence],
                _STATE_HITL_DECISION_KEY: None,
            }

        # --- Resume check — always first so condition/checks aren't re-evaluated. ---
        resumed, resume_result = await _hitl_review_resume_result(
            state.get(_STATE_HITL_DECISION_KEY),
            review_id,
            state,
            hitl_review_config,
            session_factory,
            org_id,
        )
        if resumed:
            # FAR-939 chunk 12 §3.4: ground each human-governed gate's
            # decision on an Evidence row (fail-open, after the human's
            # decision has committed). Ordinary automatic-mode gates have no
            # human-governed DTOs and pay only the list scan.
            await _handle_hitl_gate_resume(
                state,
                check_definitions=check_definitions,
                session_factory=session_factory,
                org_id=org_id,
                review_id=review_id,
            )
            return _attach_exemptions(resume_result)  # type: ignore[arg-type]

        # --- Conditional gate (Section 8.17) — evaluate condition against state. ---
        # FAR-688: on the fire (truthy) path the MATCHED value rides in the
        # interrupt payload as ``condition_result`` so the executor's briefing
        # capture records what made the condition true. The coalescing revision
        # is the composite of ``Run.input_hash`` and the governance-content
        # fingerprint of the run's frozen snapshot, never this payload —
        # adding a member cannot change coalescing outcomes.
        condition_skip, condition_result = _hitl_review_condition_evaluate(review_id, condition_expr, state)
        if condition_skip is not None:
            return _attach_exemptions(condition_skip)

        # --- Check-before-interrupt (Section 8.17) — run node-scoped checks. ---
        check_results_by_name = await _run_hitl_gate_checks(
            state,
            check_definitions=check_definitions,
            node_type_map=node_type_map,
            review_id=review_id,
            session_factory=session_factory,
            org_id=org_id,
            granted_evidence=granted_evidence,
        )

        # --- Check-reference condition check (Section 8.17 v1). ---
        check_condition_skip = _hitl_review_check_condition_skip(review_id, check_condition_raw, check_results_by_name)
        if check_condition_skip is not None:
            return _attach_exemptions(check_condition_skip)

        # --- Autonomy skip/approve. ---
        resolution, autonomy_result, unavailable_reason = await _resolve_hitl_autonomy_gate(
            state,
            org_id=org_id,
            session_factory=session_factory,
            review_id=review_id,
            human_only=human_only,
        )
        autonomy = resolution.effective
        if autonomy_result is not None:
            # skipped (fully_autonomous) or auto_approved (notify_on_complete):
            # record the effective autonomy granted as evidence (fail-open).
            outcome = autonomy_result[_ARTIFACTS_KEY][0][_STATUS_KEY]
            await _emit_autonomy_level_applied(
                session_factory=session_factory,
                org_id=org_id,
                run_id=state.get(_STATE_RUN_ID_KEY),
                pipeline_id=state.get(_STATE_PIPELINE_ID_KEY),
                review_id=review_id,
                autonomy_level=autonomy.value,
                gate_outcome=outcome,
                human_only=human_only,
                capped_at_earned=resolution.capped_at_earned,
            )
            return _attach_exemptions(autonomy_result)

        # --- First invocation — store config and interrupt. ---
        # Gate fired (human path): record the effective autonomy + fired outcome.
        await _emit_autonomy_level_applied(
            session_factory=session_factory,
            org_id=org_id,
            run_id=state.get(_STATE_RUN_ID_KEY),
            pipeline_id=state.get(_STATE_PIPELINE_ID_KEY),
            review_id=review_id,
            autonomy_level=autonomy.value,
            gate_outcome="fired",
            human_only=human_only,
            reason=unavailable_reason,
            capped_at_earned=resolution.capped_at_earned,
        )
        hitl_reviews: list[dict[str, Any]] = list(state.get("_hitl_reviews") or [])
        hitl_reviews.append(hitl_review_config)
        state["_hitl_reviews"] = hitl_reviews

        # FAR-859: resolve subject_path against the SAME state root the
        # condition evaluates against (failure-isolated — a bad path or
        # unresolvable value yields None).
        resolved_subject, resolved_subject_parent, resolved_subject_leaf_key = _resolve_hitl_subject(subject_path, state, review_id)

        decision = interrupt(
            {
                _REVIEW_ID_KEY: review_id,
                "autonomy_level": autonomy.value,
                "human_only": human_only,
                "overdue_threshold_minutes": hitl_review_config.get("overdue_threshold_minutes"),
                "required_team_id": required_team_id,
                "condition_result": condition_result,
                # FAR-859: the resolved subject under review, bounded +
                # redacted by the builder. None when subject_path is absent
                # or unresolvable.
                "subject": resolved_subject,
                # FAR-862: the parent container holding the subject + the leaf
                # key, so the frontend can reconstruct a shape-preserving
                # modified_output (replacing only the subject, never dropping
                # sibling keys). None when the parent is unresolvable — the
                # frontend hides the editor in that case (fail-safe).
                "subject_parent": resolved_subject_parent,
                "subject_leaf_key": resolved_subject_leaf_key,
            }
        )
        return await _hitl_review({**state, _STATE_HITL_DECISION_KEY: decision})

    _hitl_review.__name__ = f"hitl_review_{review_id}"
    return _hitl_review
