"""Run-scoped evidence for HITL gate terminal outcomes (FAR-3152).

A run's signed evidence pack (``GET /api/v1/admin/audit/evidence-pack``) is
scoped to the run: it collects only audit events whose ``resource_type`` is
``run`` and ``resource_id`` is that run (see
:func:`farna.api.routes.audit._collect_pack_events`). HITL decisions were
audited only on the ``hitl_claim`` resource -- the claim row -- so no human
approval, rejection, manual delivery or expiry appeared in the run's pack. That
is the gap this module closes.

Every terminal gate outcome emits ONE extra audit event, ``hitl.gate_decided``,
scoped to the run (``resource_type="run"``, ``resource_id=<run_id>``) and
carrying the decision facts an auditor needs:

* ``review_id`` -- the gate id;
* ``node_id`` -- the source node the gate sits on (falls back to the gate id);
* ``gate_label`` -- the gate's human label (``hitl_review_config.label``), or
  ``None`` when the gate carries no label;
* ``decision`` -- ``approved`` / ``rejected`` / ``deliver_manual`` /
  ``expired_undecided``;
* ``actor_account_id`` / ``actor_display_name`` -- who decided (both ``None``
  for an expiry: no one decided);
* ``decided_at`` -- the decision timestamp (``None`` for an expiry);
* ``credential_class`` -- ``browser`` / ``api_key`` / ``mcp`` (``None`` when an
  internal caller cannot know it);
* ``required_approvals`` -- the gate's required approval count (1 today; there
  is deliberately no quorum, which is the one-decision invariant).

The event keeps the run's existing chain intact: it is appended through the
normal append path inside the decision transaction, so the run-scoped chain
re-derivation (``scope="run"``) verifies it as a subsequence of the org chain.

It is ADDITIVE evidence. The compliance evidence index still reads the
``hitl_claims`` rows (:func:`farna.compliance.evidence_index._collect_hitl_decisions`),
so its decision totals are unchanged: one decision is still counted as one
decision and this new event is never counted a second time.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import Account

_log = logging.getLogger(__name__)

#: The run-scoped audit event recorded for every HITL gate terminal outcome.
RUN_EVIDENCE_EVENT_TYPE: Final[str] = "hitl.gate_decided"

#: Required approval count for a gate. There is no quorum today -- one recorded
#: decision resolves a gate -- so this is the honest value stamped on the event.
#: Kept as a named constant so the one-decision invariant has a single owner.
REQUIRED_APPROVALS: Final[int] = 1

#: The decision vocabulary this event records (mirrors
#: ``ck_hitl_claims_decision`` plus the expiry outcome, which is not a claim-row
#: decision because no verdict was recorded).
DECISION_APPROVED: Final[str] = "approved"
DECISION_REJECTED: Final[str] = "rejected"
DECISION_DELIVER_MANUAL: Final[str] = "deliver_manual"
DECISION_EXPIRED_UNDECIDED: Final[str] = "expired_undecided"


def _as_mapping(value: object) -> dict[str, Any] | None:
    """Return *value* as a dict, or ``None`` when it is not a usable mapping."""
    return value if isinstance(value, dict) else None


def gate_label_from_config(config: object) -> str | None:
    """The human label carried in a gate config mapping, or ``None``."""
    mapping = _as_mapping(config)
    if mapping is None:
        return None
    label = mapping.get("label")
    if isinstance(label, str) and label.strip():
        return label.strip()
    return None


def gate_label(gate: Any) -> str | None:
    """The gate's human label from its stamped config, or ``None``.

    ``gate_config_json`` is the resolved ``hitl_review_config`` stamped at fire
    time (FAR-634). A legacy gate may carry no config, and a config without a
    ``label`` yields ``None`` rather than a fabricated name.
    """
    return gate_label_from_config(getattr(gate, "gate_config_json", None))


def gate_node_id(gate: Any) -> str:
    """The node the gate sits on, from the fire-time briefing, else the gate id.

    ``context_json`` captures ``source_node_id`` -- the node whose output fed the
    gate (FAR-613). Absent that, the gate id is the only stable node handle.
    """
    context = _as_mapping(getattr(gate, "context_json", None))
    if context is not None:
        source_node_id = context.get("source_node_id")
        if isinstance(source_node_id, str) and source_node_id:
            return source_node_id
    review_id = getattr(gate, "review_id", "")
    return review_id if isinstance(review_id, str) else str(review_id)


def _iso(value: datetime | None) -> str | None:
    """ISO-8601 string for a timestamp, or ``None`` when absent."""
    return value.isoformat() if isinstance(value, datetime) else None


def build_run_scoped_gate_evidence_payload(
    *,
    review_id: str,
    run_id: str,
    node_id: str | None,
    gate_label: str | None,
    decision: str,
    actor_account_id: str | None,
    actor_display_name: str | None,
    decided_at: str | None,
    credential_class: str | None,
    required_approvals: int = REQUIRED_APPROVALS,
) -> dict[str, Any]:
    """Build the run-scoped evidence payload for one terminal gate outcome.

    Pure function (no I/O) so the decision path, the expiry path and the tests
    all build the identical shape from one place.
    """
    return {
        "pipeline_run_id": run_id,
        "review_id": review_id,
        "node_id": node_id or review_id,
        "gate_label": gate_label,
        "decision": decision,
        "actor_account_id": actor_account_id,
        "actor_display_name": actor_display_name,
        "decided_at": decided_at,
        "credential_class": credential_class,
        "required_approvals": required_approvals,
    }


def gate_decision_evidence_payload(
    gate: Any,
    *,
    decision: str | None,
    actor_account_id: Any,
    actor_display_name: str | None,
    credential_class: str | None,
) -> dict[str, Any]:
    """Build the run-scoped payload from a claim row (the decision path)."""
    resolved_decision = decision if isinstance(decision, str) and decision else getattr(gate, "decision", None)
    decided_at = getattr(gate, "decision_at", None)
    return build_run_scoped_gate_evidence_payload(
        review_id=str(getattr(gate, "review_id", "")),
        run_id=str(getattr(gate, "run_id", "")),
        node_id=gate_node_id(gate),
        gate_label=gate_label(gate),
        decision=str(resolved_decision),
        actor_account_id=str(actor_account_id) if actor_account_id is not None else None,
        actor_display_name=actor_display_name,
        decided_at=_iso(decided_at if isinstance(decided_at, datetime) else None),
        credential_class=credential_class,
    )


async def resolve_actor_display_name(session: AsyncSession, account_id: Any) -> str | None:
    """Resolve the deciding actor's human-readable name, or ``None``.

    Best-effort enrichment, isolated in its own SAVEPOINT so a lookup failure can
    never poison (and therefore roll back) the decision transaction: on any
    failure the name is ``None`` and the evidence event still records the account
    id. ``display_name`` wins; an empty one falls back to ``email`` (the same
    precedence the review surfaces use). ``CancelledError`` always propagates.
    """
    if account_id is None:
        return None
    try:
        async with session.begin_nested():
            stmt = select(func.coalesce(Account.display_name, Account.email)).where(Account.id == account_id)
            value = (await session.execute(stmt)).scalar_one_or_none()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.debug("hitl_manager.evidence.actor_display_name_lookup_failed", exc_info=True)
        return None
    if isinstance(value, str) and value:
        return value
    return None
