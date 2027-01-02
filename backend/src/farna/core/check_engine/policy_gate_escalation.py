"""Policy-gate escalation vocabulary and pure helpers FAR-1694 S5.

A policy gate configured with ``action = "escalate"`` raises an escalation
instead of silently continuing: the evaluation is a ROUTING TRANSITION, not a
terminal resolution (chunk 12 RQ1). The run suspends through the same HITL
interrupt / ``awaiting_human`` machinery an in-loop guardrail escalation uses
(:mod:`farna.core.guardrails.loop_intercept`, FAR-1694 S3/S4) — one escalation
mechanism, not two.

Two suspension stages exist:

* ``gate_node`` — a check evaluated by the HITL gate node
  (``node_hitl.make_hitl_review_fn``). The node re-executes on resume, but
  LangGraph discards in-place state mutations made before ``interrupt()``, so
  the pending escalation context is stamped onto the claim's
  ``gate_config_json`` and read back from the durable claim on resume.
* ``post_node`` — a standalone post-node check evaluated by the executor's
  stream handler (outside any LangGraph node). The node is not re-executed, so
  the escalation context is likewise stamped onto the claim's
  ``gate_config_json`` and resolved on the resume path.

This module is pure (no DB, no executor imports) so both the check engine and
the executor mixins can import it without a cycle.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: Discriminates a policy-gate escalation from the in-loop guardrail escalation
#: payload (``HostEscalation.to_payload``), which shares the interrupt
#: ``escalation`` key.
POLICY_GATE_ESCALATION_KIND = "policy_gate"

ESCALATION_STAGE_GATE_NODE = "gate_node"
ESCALATION_STAGE_POST_NODE = "post_node"

ESCALATION_ORIGIN_POLICY_GATE = "policy_gate"
ESCALATION_ORIGIN_HUMAN_GATE = "human_gate"

#: State key carrying the list of one-shot run-scoped exemptions granted by an
#: approved escalation (evidence dicts, see :meth:`PolicyGateEscalationExemption.evidence`).
#: Concatenated by ``graph_cache._pipeline_state_reducer`` so sequential
#: approvals append rather than clobber earlier exemptions.
POLICY_GATE_ESCALATION_EXEMPTIONS_STATE_KEY = "_policy_gate_escalation_exemptions"
#: ``gate_config_json`` member carrying the escalation context so the resume
#: path can reconstruct it from the durable claim row.
POLICY_GATE_ESCALATION_CONFIG_KEY = "policy_gate_escalation"

_GATE_NODE_REVIEW_ID_PREFIX = "policy_gate_escalation_node_"
_POST_NODE_REVIEW_ID_PREFIX = "policy_gate_escalation_post_"

#: Stated on the review evidence and the audit trail FAR-1694 D4/D6.
POLICY_GATE_ESCALATION_HONESTY_BOUNDARY = "The human approved a one-shot capability exemption for this run (this policy gate and check), not a terminal gate resolution: the check is exempted for this run and the run continues."


def _required_nonempty_str(mapping: Mapping[Any, Any], key: str) -> str | None:
    """The mapping's non-empty string value under *key*, or None when absent/invalid."""
    value = mapping.get(key)
    if not isinstance(value, str) or not value:
        return None
    return value


def _optional_str(mapping: Mapping[Any, Any], key: str, default: str = "") -> str:
    """The mapping's stringified value under *key*, or *default* when absent/empty."""
    return str(mapping.get(key) or default)


def _stage_prefix(stage: str) -> str:
    """The review-id prefix for one suspension stage (defaults to gate_node)."""
    if stage == ESCALATION_STAGE_POST_NODE:
        return _POST_NODE_REVIEW_ID_PREFIX
    return _GATE_NODE_REVIEW_ID_PREFIX


def make_policy_gate_escalation_review_id(node_id: str, stage: str = ESCALATION_STAGE_GATE_NODE) -> str:
    """Build a unique review id for a policy-gate escalation gate.

    Not topology-derived (there is no edge gate): the id starts with the
    stage-specific ``policy_gate_escalation_*`` prefix, which is how the resume
    path recognises a post-node policy-gate escalation.
    """
    safe_node = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(node_id or "node"))[:60].strip("_") or "node"
    return f"{_stage_prefix(stage)}{safe_node}_{uuid.uuid4().hex[:12]}"


def is_gate_node_policy_gate_escalation_review_id(review_id: object) -> bool:
    """True when *review_id* names a gate-node policy-gate escalation gate."""
    return isinstance(review_id, str) and review_id.startswith(_GATE_NODE_REVIEW_ID_PREFIX)


def is_post_node_policy_gate_escalation_review_id(review_id: object) -> bool:
    """True when *review_id* names a post-node policy-gate escalation gate."""
    return isinstance(review_id, str) and review_id.startswith(_POST_NODE_REVIEW_ID_PREFIX)


class PolicyGateEscalationRequiredError(RuntimeError):
    """Raised by the check decide seam when a failed check's gate action is ``escalate``.

    Sibling of :class:`farna.core.check_engine.CheckBlockedError` — deliberately
    NOT a subclass: a handler that catches ``CheckBlockedError`` would
    terminalize the run, whereas an escalation must suspend for a human. The
    executor's stream handler and the gate node catch this type explicitly and
    route it through the shared HITL interrupt; a site that does not catch it
    fails the run loudly (never a silent continue).
    """

    def __init__(
        self,
        *,
        node_id: str,
        policy_gate_id: str,
        check_id: str,
        check_name: str,
        check_result_id: str | None = None,
        detail: str = "",
    ) -> None:
        self.node_id = node_id
        self.policy_gate_id = policy_gate_id
        self.check_id = check_id
        self.check_name = check_name
        self.check_result_id = check_result_id
        self.detail = detail
        message = f"Policy gate escalation required for check {check_name!r}"
        if detail:
            message = f"{message}: {detail}"
        super().__init__(message)


@dataclass(frozen=True)
class PolicyGateEscalation:
    """Summary-only context for one policy-gate escalation gate.

    Carries identity and a summary reason — never raw node output. Persisted
    in the claim's ``gate_config_json`` at fire time so the resume path can
    reconstruct it without relying on graph-state mutations before ``interrupt()``.
    """

    review_id: str
    run_id: str
    node_id: str
    policy_gate_id: str
    check_id: str
    check_name: str
    check_result_id: str | None = None
    stage: str = ESCALATION_STAGE_GATE_NODE
    origin: str = ESCALATION_ORIGIN_POLICY_GATE
    reason: str = ""

    def to_payload(self) -> dict[str, Any]:
        """The dictionary persisted as the gate_config escalation stamp / interrupt context."""
        return {
            "kind": POLICY_GATE_ESCALATION_KIND,
            "review_id": self.review_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "policy_gate_id": self.policy_gate_id,
            "check_id": self.check_id,
            "check_name": self.check_name,
            "check_result_id": self.check_result_id,
            "stage": self.stage,
            "origin": self.origin,
            "reason": self.reason,
        }

    @classmethod
    def from_mapping(cls, mapping: Any) -> PolicyGateEscalation | None:
        """Reconstruct an escalation from a persisted mapping, or None when malformed."""
        if not isinstance(mapping, Mapping):
            return None
        kind = mapping.get("kind")
        if kind is not None and kind != POLICY_GATE_ESCALATION_KIND:
            return None
        review_id = _required_nonempty_str(mapping, "review_id")
        policy_gate_id = _required_nonempty_str(mapping, "policy_gate_id")
        check_id = _required_nonempty_str(mapping, "check_id")
        if review_id is None or policy_gate_id is None or check_id is None:
            return None
        check_result_id = mapping.get("check_result_id")
        return cls(
            review_id=review_id,
            run_id=_optional_str(mapping, "run_id"),
            node_id=_optional_str(mapping, "node_id"),
            policy_gate_id=policy_gate_id,
            check_id=check_id,
            check_name=_optional_str(mapping, "check_name"),
            check_result_id=str(check_result_id) if check_result_id else None,
            stage=_optional_str(mapping, "stage", ESCALATION_STAGE_GATE_NODE),
            origin=_optional_str(mapping, "origin", ESCALATION_ORIGIN_POLICY_GATE),
            reason=_optional_str(mapping, "reason"),
        )


def build_policy_gate_escalation(
    exc: PolicyGateEscalationRequiredError,
    *,
    run_id: Any,
    stage: str,
    origin: str = ESCALATION_ORIGIN_POLICY_GATE,
    review_id: str | None = None,
) -> PolicyGateEscalation:
    """Build the persisted escalation record from a raised required-exception."""
    return PolicyGateEscalation(
        review_id=review_id or make_policy_gate_escalation_review_id(exc.node_id, stage),
        run_id=str(run_id) if run_id is not None else "",
        node_id=exc.node_id,
        policy_gate_id=exc.policy_gate_id,
        check_id=exc.check_id,
        check_name=exc.check_name,
        check_result_id=exc.check_result_id,
        stage=stage,
        origin=origin,
        reason=exc.detail,
    )


@dataclass(frozen=True)
class PolicyGateEscalationExemption:
    """A one-shot human-approved exemption for one policy-gate check + run.

    Keyed to the approved ``review_id`` + ``run_id`` + ``policy_gate_id`` +
    ``check_id`` + ``node_id``. Matching the whole key is what makes the
    exemption capability-scoped rather than a blanket pass.
    """

    review_id: str
    run_id: str
    node_id: str
    policy_gate_id: str
    check_id: str

    def matches(
        self,
        *,
        run_id: str | None,
        policy_gate_id: str,
        check_id: str,
        node_id: str,
    ) -> bool:
        """True when this exemption authorises the same gate/check/node/run."""
        return bool(self.review_id and self.run_id and self.policy_gate_id and self.check_id and str(run_id or "") == self.run_id and policy_gate_id == self.policy_gate_id and check_id == self.check_id and node_id == self.node_id)

    def evidence(self) -> dict[str, str]:
        """The honesty-boundary evidence record stored in state and the audit."""
        return {
            "kind": POLICY_GATE_ESCALATION_KIND,
            "review_id": self.review_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "policy_gate_id": self.policy_gate_id,
            "check_id": self.check_id,
            "scope": "capability_exemption_for_run",
            "honesty_boundary": POLICY_GATE_ESCALATION_HONESTY_BOUNDARY,
        }

    @classmethod
    def from_evidence(cls, mapping: Any) -> PolicyGateEscalationExemption | None:
        """Reconstruct an exemption from its evidence mapping, or None when malformed."""
        if not isinstance(mapping, Mapping):
            return None
        kind = mapping.get("kind")
        if kind is not None and kind != POLICY_GATE_ESCALATION_KIND:
            return None
        required = ("review_id", "run_id", "node_id", "policy_gate_id", "check_id")
        parsed: dict[str, str] = {}
        for key in required:
            value = mapping.get(key)
            if not isinstance(value, str) or not value:
                return None
            parsed[key] = value
        return cls(
            review_id=parsed["review_id"],
            run_id=parsed["run_id"],
            node_id=parsed["node_id"],
            policy_gate_id=parsed["policy_gate_id"],
            check_id=parsed["check_id"],
        )


def policy_gate_escalation_exemption(escalation: PolicyGateEscalation) -> PolicyGateEscalationExemption:
    """Build the one-shot exemption a human approval grants for *escalation*."""
    return PolicyGateEscalationExemption(
        review_id=escalation.review_id,
        run_id=escalation.run_id,
        node_id=escalation.node_id,
        policy_gate_id=escalation.policy_gate_id,
        check_id=escalation.check_id,
    )


def find_matching_escalation_exemption(
    exemptions: Sequence[Any] | None,
    *,
    run_id: Any,
    policy_gate_id: Any,
    check_id: Any,
    node_id: Any,
) -> PolicyGateEscalationExemption | None:
    """Return the first approved exemption matching the escalation key, or None."""
    for entry in exemptions or ():
        exemption = entry if isinstance(entry, PolicyGateEscalationExemption) else PolicyGateEscalationExemption.from_evidence(entry)
        if exemption is None:
            continue
        if exemption.matches(
            run_id=str(run_id) if run_id is not None else None,
            policy_gate_id=str(policy_gate_id or ""),
            check_id=str(check_id or ""),
            node_id=str(node_id or ""),
        ):
            return exemption
    return None


def policy_gate_escalation_summary(escalation: PolicyGateEscalation) -> str:
    """A one-line summary-only descriptor (never raw node output)."""
    parts = [f"policy_gate={escalation.policy_gate_id}", f"check={escalation.check_name or escalation.check_id}"]
    if escalation.node_id:
        parts.append(f"node={escalation.node_id}")
    if escalation.reason:
        parts.append(f"reason={escalation.reason}")
    return "; ".join(parts)


def policy_gate_escalation_description(escalation: PolicyGateEscalation) -> str:
    """The human review description for a policy-gate escalation gate."""
    reason = escalation.reason or "policy gate requires human approval"
    return f"Policy gate escalation: check {escalation.check_name or escalation.check_id!r} failed and policy gate {escalation.policy_gate_id} is configured to escalate. Reason: {reason}. {POLICY_GATE_ESCALATION_HONESTY_BOUNDARY}"


def policy_gate_escalation_interrupt_payload(escalation: PolicyGateEscalation) -> dict[str, Any]:
    """The LangGraph interrupt payload routed through the shared HITL machinery."""
    return {
        "review_id": escalation.review_id,
        "node_id": escalation.node_id,
        "escalation": escalation.to_payload(),
        "description": policy_gate_escalation_description(escalation),
        "subject": policy_gate_escalation_summary(escalation),
    }


def escalation_exemption_evidence(exemptions: Sequence[Any] | None) -> list[dict[str, str]]:
    """Normalise stored exemption entries to their evidence dicts (malformed dropped)."""
    result: list[dict[str, str]] = []
    for entry in exemptions or ():
        exemption = entry if isinstance(entry, PolicyGateEscalationExemption) else PolicyGateEscalationExemption.from_evidence(entry)
        if exemption is not None:
            result.append(exemption.evidence())
    return result
