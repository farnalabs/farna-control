"""Policy Gate resolution module (FAR-1060, chunk 1).

Standalone, unwired, pure synchronous Python over plain data.

Fixed source-priority order for ``resolve_policy_gate``:
    (c) node_id mismatch → (a) no CheckResult →
    (d) persistence failure (out of scope for chunk 1 / FAR-971).

Fail-closed / fail-open semantics:
    - ``block`` fails CLOSED on undefined — the run halts.
    - ``warn`` fails OPEN — log and continue.
    - ``escalate`` is a ROUTING TRANSITION, not a terminal resolution
      FAR-1694 S5: a failed check on an escalate gate suspends the run
      through the shared HITL escalation path (:mod:`farna.core.check_engine.
      policy_gate_escalation`); undefined on an escalate gate fails closed.
    The ``Outcome`` carries the resolved action; the CALLER enforces
    halt-vs-log-vs-suspend — this module does not raise for warn/block/escalate.

``check_result_id`` is ``None`` for source (a) (no CheckResult exists) and
for soft-deleted check (criterion 2 evaluation), and populated for sources
(c) when an CheckResult happens to exist (Check scoring is
independent of PolicyGate validity).

Guardrail-type checks are no longer special-cased at evaluation time
(chunk 8 retired the ``GUARDRAIL_CHECK_TYPE`` re-check branch); they
resolve through the same code path as non-guardrail checks.

Pin-set integrity fingerprint (FAR-967 chunk 10, §3.3):
    ``fingerprint_policy_gate_pins()`` computes a deterministic SHA-256
    over the canonical JSON of a policy-gate pin set.  Unlike the
    predecessor ``fingerprint_guardrail_pins()``, an empty list ``[]``
    produces a deterministic digest (empty ≠ absent).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from farna.db.models.policy_gate_decision import PolicyGateDecision


#: Policy-gate action vocabulary in enforcement order (warn < escalate < block).
#: Must match the ``ck_policy_gates_action`` CHECK constraint, which admits
#: ``warn``, ``escalate`` and ``block`` (widened for FAR-1694 S1; the baseline
#: schema carries the widened constraint).
POLICY_GATE_ACTION_VALUES: tuple[str, ...] = ("warn", "escalate", "block")
_POLICY_GATE_ACTION_SEVERITY = {"warn": 0, "escalate": 1, "block": 2}


def policy_gate_action_rank(action: str) -> int | None:
    """Enforcement rank of a policy-gate action, or None when unknown."""
    return _POLICY_GATE_ACTION_SEVERITY.get(action)


def is_policy_gate_weakening(previous_action: str, new_action: str) -> bool:
    """True when moving to *new_action* LOWERS enforcement (needs weaken grant)."""
    previous = policy_gate_action_rank(previous_action)
    new = policy_gate_action_rank(new_action)
    if previous is None or new is None:
        return False
    return new < previous


def is_policy_gate_raising(previous_action: str, new_action: str) -> bool:
    """True when moving to *new_action* RAISES enforcement (needs raise grant)."""
    previous = policy_gate_action_rank(previous_action)
    new = policy_gate_action_rank(new_action)
    if previous is None or new is None:
        return False
    return new > previous


class PolicyGateBindingViolationError(ValueError):
    """Raised by validate_binding when the PolicyGate→Check binding violates one or more exclusions."""

    def __init__(self, violations: list[dict[str, str]]) -> None:
        self.violations = violations
        names = ", ".join(v["exclusion"] for v in violations)
        super().__init__(f"PolicyGate binding violations: {names}")


def _coerce_uuid(value: Any, field_name: str) -> uuid.UUID:
    """Validate that *value* is a UUID instance, not a string (C10)."""
    if isinstance(value, str):
        raise TypeError(f"{field_name} must be a uuid.UUID, not str — callers must normalise before constructing the snapshot")
    if not isinstance(value, uuid.UUID):
        raise TypeError(f"{field_name} must be a uuid.UUID, got {type(value).__name__}")
    return value


@dataclass(frozen=True, slots=True)
class PolicyGateView:
    id: uuid.UUID
    organisation_id: uuid.UUID
    version: int
    node_id: uuid.UUID
    action: str

    def __post_init__(self) -> None:
        # frozen=True means we use object.__setattr__ via the _coerce helper
        # — but post_init runs after __init__, so direct assignment works for
        # the validation pass.  For frozen dataclasses we need to re-assign
        # via object.__setattr__ if we want to normalise.  Here we only check.
        _coerce_uuid(self.node_id, "node_id")


@dataclass(frozen=True, slots=True)
class CheckView:
    id: uuid.UUID
    organisation_id: uuid.UUID
    node_id: uuid.UUID | None
    check_type: str
    deleted_at: datetime | None

    def __post_init__(self) -> None:
        if self.node_id is not None:
            _coerce_uuid(self.node_id, "node_id")


@dataclass(frozen=True, slots=True)
class CheckResultView:
    id: uuid.UUID
    passed: bool


@dataclass(frozen=True, slots=True)
class CheckPolicySnapshot:
    policy_gate: PolicyGateView
    check: CheckView
    check_result: CheckResultView | None


@dataclass(frozen=True, slots=True)
class Outcome:
    result: bool | None  # None == undefined
    # Resolved automatic-mode action: "continue" | "warn" | "block"
    # (terminal) or "escalate" (routing transition — the caller suspends).
    action: str
    check_result_id: uuid.UUID | None
    error: str | None  # set when result is undefined; identifies the source


def resolve_policy_gate(snapshot: CheckPolicySnapshot) -> Outcome:
    """Resolve a PolicyGate evaluation outcome from an ``CheckPolicySnapshot``.

    Called ONLY for a live (non-soft-deleted) PolicyGate — the caller checks
    ``PolicyGate.deleted_at IS NULL`` before constructing a snapshot.

    Source priority (deterministic, fixed):
        (c) node_id mismatch         → undefined, error="node_id_mismatch"
        (a) no CheckResult             → undefined, error="no_check_result"
        (d) persistence failure       → out of scope for chunk 1 (FAR-971)

    ``check_result_id`` is populated whenever an CheckResult exists in the
    snapshot (sources b, c when an CheckResult is present) and ``None`` only
    when no CheckResult exists at all (source a).
    """
    pg = snapshot.policy_gate
    ev = snapshot.check
    er = snapshot.check_result

    # Source (c): node_id-match re-check
    if ev.node_id is None or ev.node_id != pg.node_id:
        return Outcome(
            result=None,
            action=pg.action,
            check_result_id=er.id if er is not None else None,
            error="node_id_mismatch",
        )

    # Source (a): no CheckResult — also covers soft-deleted check (criterion 2)
    if ev.deleted_at is not None or er is None:
        return Outcome(
            result=None,
            action=pg.action,
            check_result_id=None,
            error="no_check_result",
        )

    # Defined result
    if er.passed:
        return Outcome(
            result=True,
            action="continue",
            check_result_id=er.id,
            error=None,
        )
    return Outcome(
        result=False,
        action=pg.action,
        check_result_id=er.id,
        error=None,
    )


# ---------------------------------------------------------------------------
# Human evaluation mode (FAR-939 chunk 12)
# ---------------------------------------------------------------------------

#: The gate-action vocabulary a human-mode gate may carry on the OUTCOME.
#: Chunk 12's ``Outcome`` contract is the terminal ``continue|warn|block``
#: set (chunk 12 §3.2 / RQ1: ``escalate`` is a routing transition, never a
#: terminal resolution). The LIVE ``policy_gates.action`` CHECK admits
#: ``escalate`` (widened by FAR-1694 S1; the baseline schema carries the
#: widened constraint), so a live row CAN carry an action outside this set —
#: :func:`resolve_human_evaluation` fails closed on it (see
#: :func:`_safe_gate_action`) instead of propagating it.
HumanGateAction = Literal["warn", "block"]


def _safe_gate_action(action: str) -> HumanGateAction:
    """Fail-closed normalisation of a live gate action for the human path.

    Only ``warn``/``block`` may reach the ``Outcome``. Anything else — in
    particular ``escalate`` (admitted by the live row's CHECK, illegal on a
    human-path Outcome per chunk 12 RQ1/§3.2) or corrupt data — maps to
    ``block``: the module's fail-closed action (``block`` fails CLOSED on
    undefined — the run halts; see the module docstring). The alternative,
    raising, would abort the Evidence grounding of an already-committed
    human decision (§3.4's fail-open contract) for a configuration defect
    the resolver can resolve conservatively on its own.
    """
    if action in {"warn", "block"}:
        # The membership check IS the guard; mypy does not narrow a plain
        # ``str`` by membership, hence the cast.
        return cast(HumanGateAction, action)
    return "block"


@dataclass(frozen=True)
class HumanDecision:
    """Closed vocabulary for human gate decisions."""

    action: Literal["approved", "rejected", "deliver_manual"]
    decided_by: str | None = None  # who decided, when carried by the payload
    reason: str | None = None


@dataclass(frozen=True)
class HumanGateView:
    """Read-only view of the governing gate for the human resolver."""

    policy_gate_id: uuid.UUID
    check_id: uuid.UUID
    # The gate's configured action for this path. Typed ``warn|block`` (the
    # only values the Outcome contract admits); callers building the view
    # from a LIVE row (whose CHECK also allows ``escalate``) cast, and
    # :func:`resolve_human_evaluation` fail-closes anything out of set.
    action: HumanGateAction
    version: int


def resolve_human_evaluation(
    gate_view: HumanGateView,
    decision: HumanDecision,
) -> Outcome:
    """Resolve the Outcome for a human evaluation-mode gate.

    - ``"approved"``       -> ``Outcome(result=True,  action="continue", ...)``
    - ``"deliver_manual"`` -> ``Outcome(result=True,  action="continue", ...)``
      (manual delivery is a form of approval)
    - ``"rejected"``       -> ``Outcome(result=False, action=<gate_view.action>, ...)``
    - anything else        -> ``Outcome(result=None,  action=<gate_view.action>, ...,
      error="unrecognized_human_action")``

    The gate action on the ``Outcome`` is ALWAYS inside the terminal
    ``continue|warn|block`` vocabulary: a live gate carrying ``escalate``
    (or any out-of-set value) is normalised by :func:`_safe_gate_action`
    before it can reach the ``Outcome`` — the human resolver never emits
    ``escalate`` (chunk 12 §3.2 / RQ1).

    ``check_result_id`` is ``None`` BY CONSTRUCTION: a human decision is not
    a measurement, and no ``CheckResult`` exists for a human-governed check
    (chunk 12 §3.3). The returned ``Outcome`` is NEVER persisted as a
    ``PolicyGateDecision`` row (chunk 12 §3.5) — the human decision is
    grounded on an Evidence row instead.

    Called ONCE the human has decided — it does not trigger or consume the
    interrupt; the gate node's existing machinery owns that. Sibling of
    ``resolve_policy_gate`` (automatic mode), not a variant of it.
    """
    if decision.action == "approved":
        return Outcome(result=True, action="continue", check_result_id=None, error=None)
    if decision.action == "deliver_manual":
        # Manual delivery is a form of approval.
        return Outcome(result=True, action="continue", check_result_id=None, error=None)
    if decision.action == "rejected":
        return Outcome(
            result=False,
            action=_safe_gate_action(gate_view.action),
            check_result_id=None,
            error=None,
        )
    # Fail closed on anything outside the resume path's recognised set.
    return Outcome(
        result=None,
        action=_safe_gate_action(gate_view.action),
        check_result_id=None,
        error="unrecognized_human_action",
    )


def build_decision_row(
    snapshot: CheckPolicySnapshot,
    outcome: Outcome,
    run_id: uuid.UUID,
) -> PolicyGateDecision:
    """Construct a ``PolicyGateDecision`` ORM row from an evaluation outcome.

    Pure construction — never touches a database or a repository.
    Persistence, and the fail-open wrapper around it, are the write-path
    concern (``check_persist_order.run_checks_persist_before_decide``).

    The row carries the PolicyGate's OWN denormalized ``node_id`` (from the
    snapshot), not a fresh read.  This preserves what the gate BELIEVED its
    node_id was at evaluation time, which is the correct audit-trail value.
    """
    from farna.db.models.policy_gate_decision import PolicyGateDecision

    pg_org = snapshot.policy_gate.organisation_id
    ev_org = snapshot.check.organisation_id
    assert pg_org == ev_org, f"cross-tenancy sanity check failed: policy_gate.organisation_id={pg_org} != check.organisation_id={ev_org}"

    return PolicyGateDecision(
        organisation_id=pg_org,
        policy_gate_id=snapshot.policy_gate.id,
        check_id=snapshot.check.id,
        resolved_action=outcome.action,
        error_detail=outcome.error,
        node_id=snapshot.policy_gate.node_id,
        check_result_id=outcome.check_result_id,
        run_id=run_id,
        policy_gate_version=snapshot.policy_gate.version,
    )


def validate_binding(
    policy_gate_fields: Mapping[str, Any],
    check_fields: Mapping[str, Any],
) -> None:
    """Validate PolicyGate→Check binding exclusions at creation time.

    Collects ALL violated exclusions (no short-circuit), then raises
    ``PolicyGateBindingViolationError`` ONCE with the full list.
    Returns ``None`` when the binding is valid.

    Organisation identifier VALUES are never included in the violation
    payload (they may reach a caller).
    """
    violations: list[dict[str, str]] = []

    pg_org = policy_gate_fields["organisation_id"]
    ev_org = check_fields["organisation_id"]
    pg_id = policy_gate_fields["id"]
    ev_id = check_fields["id"]

    # 1. Cross-tenancy
    if pg_org != ev_org:
        violations.append({"exclusion": "cross_tenancy", "policy_gate_id": str(pg_id), "check_id": str(ev_id)})

    # 2. Suite-scoped check (node_id IS NULL)
    if check_fields["node_id"] is None:
        violations.append({"exclusion": "suite_scoped_check", "policy_gate_id": str(pg_id), "check_id": str(ev_id)})

    # 3. node_id mismatch
    ev_node = check_fields["node_id"]
    pg_node = policy_gate_fields["node_id"]
    if ev_node is not None and ev_node != pg_node:
        violations.append({"exclusion": "node_id_mismatch", "policy_gate_id": str(pg_id), "check_id": str(ev_id)})

    if violations:
        raise PolicyGateBindingViolationError(violations)


# ---------------------------------------------------------------------------
# Pin-set integrity fingerprint (FAR-967 chunk 10, §3.3)
# ---------------------------------------------------------------------------


def fingerprint_policy_gate_pins(
    pins: Sequence[Any] | None,
) -> str | None:
    """Deterministic fingerprint of a serialized policy-gate pin set.

    Computed over the canonical JSON of EVERY entry in the pin list (sorted
    so re-serialization order never changes the digest).  A snapshot's
    ``policy_gate_pins_json`` is fingerprinted at snapshot creation; the
    run-start replay seam re-computes the fingerprint of the LOADED pins
    and compares — a mismatch means the pins were tampered with (or
    drifted) since creation and the replay fails closed as a mechanism
    error.

    **Every entry is covered verbatim** — dict or not.  Filtering
    non-dict entries out of the digest (the pre-FAR-967-F5 behaviour)
    meant appending a junk entry to the pin list left the digest
    unchanged, so corruption went undetected and the junk later crashed
    per-entry consumers.  Entries are now digested as-is, so ANY
    appended/removed/replaced element — including a non-dict — flips the
    digest and fails closed at run start.

    **IMPORTANT — different empty-set semantics from the predecessor:**

    - ``None`` (absent) → returns ``None`` (legacy snapshot, no pins)
    - ``[]`` (empty list) → returns a **deterministic digest** (canonical
      ``[]`` JSON).  An empty pin set means "zero gates pinned" — a
      deliberate state, NOT indistinguishable from absent.
    - Non-empty list → returns SHA-256 hex digest over all entries.

    An implementer MUST NOT call ``fingerprint_guardrail_pins()`` for
    Policy Gate pins — the semantics are wrong (the predecessor collapses
    empty and absent into the same ``None`` return).
    """
    if pins is None:
        return None
    # Empty list IS a deliberate state — produce a deterministic digest.
    if not pins:
        canonical = "[]"
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if isinstance(pins, (str, bytes)) or not isinstance(pins, Sequence):
        # Corrupt non-list top-level value: fail closed with a digest that
        # can never equal a stored (list-computed) fingerprint, without
        # raising out of the run-start seam.
        canonical = "[<corrupt-policy-gate-pin-set>]"
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    # Cover every entry verbatim (dict, str, int, list — anything JSON-ish),
    # so no element of the pin set is invisible to the integrity check.
    items = sorted(json.dumps(pin, sort_keys=True, separators=(",", ":"), default=str) for pin in pins)
    canonical = "[" + ",".join(items) + "]"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
