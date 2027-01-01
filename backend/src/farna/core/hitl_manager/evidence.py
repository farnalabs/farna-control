"""Run-scoped evidence for HITL gate terminal outcomes (FAR-3152).

A run's signed evidence pack (``GET /api/v1/admin/audit/evidence-pack``) is
scoped to the run: it collects only audit events whose ``resource_type`` is
``run`` and ``resource_id`` is that run (see
:func:`farna.api.routes.audit._collect_pack_events`). HITL decisions were
audited only on the ``hitl_claim`` resource -- the claim row -- so no human
approval, rejection, manual delivery or expiry appeared in the run's pack. That
is the gap this module closes.

Every terminal gate outcome emits ONE extra audit event, ``hitl.gate_decided``,
scoped to the run (``resource_type="run"``, ``resource_id=<run_id>``) with a
FIXED key set -- every key is always present, ``None`` where the fact is absent,
so a reader can tell "absent" from "not recorded". ``decision`` and ``outcome``
are kept strictly distinct: ``decision`` is the claim row's ``decision`` column,
while ``outcome`` is the terminal gate outcome, which includes values
(``expired_undecided``, ``superseded``) the claim-row decision vocabulary does
not allow. The facts:

* ``review_id`` -- the gate id. It is a synthetic gate handle, NOT a graph node.
* ``node_id`` -- the source node the gate sits on, from the fire-time
  ``context_json``; ``None`` when the briefing is unavailable. The gate id is
  never substituted here -- that is ``review_id``'s value, not a node.
* ``gate_label`` -- the gate's human label (``hitl_review_config.label``), or
  ``None`` when the gate carries no label.
* ``decision`` -- exactly the claim row's ``decision`` column (``approved`` /
  ``rejected`` / ``deliver_manual`` / ``None`` for an expiry, where no verdict
  was recorded).
* ``outcome`` -- the terminal gate outcome: ``approved`` / ``rejected`` /
  ``deliver_manual`` / ``expired_undecided`` / ``superseded`` /
  ``manual_output_submitted``.
* ``reason`` -- an optional machine reason (e.g. ``gate_superseded``).
* ``output_modified`` -- ``True`` only for an approve-with-modification.
* ``revision`` -- the gate's bound governance revision (``hitl_claims.revision``),
  or ``None`` when the gate carries none.
* ``actor_account_id`` / ``actor_display_name`` -- who decided (both ``None``
  for an expiry or supersede: no human decided).
* ``decided_at`` -- the decision timestamp (``None`` for an expiry).
* ``credential_class`` -- the caller's credential class (see below), or
  ``None`` when an internal caller cannot know it.
* ``required_approvals`` -- the gate's required approval count (1 today; there
  is deliberately no quorum), and ``None`` for a manual-output submission,
  which is not a gate approval at all.

``credential_class`` records the credential class the audit enrichment can
actually distinguish: ``browser`` (a browser JWT login), ``programmatic`` (a
non-browser JWT client class), ``api_key`` (an ``mk_`` API key) and ``mcp``.
``mcp`` is the MCP TRANSPORT, not the underlying credential: an MCP caller
stamps ``mcp`` regardless of whether the call is backed by a browser-linked
OAuth token or a user-scoped API key, so the underlying credential is not
distinguishable today -- do not read ``mcp`` as more precision than that.

The event keeps the run's existing hash chain intact: it is appended through the
normal append path inside the decision transaction, so it participates in the
chain the pack signs. The pack's chain proof establishes that the EXPORTED
events are unaltered and hash to the signed head; it does NOT prove
completeness (that every terminal outcome emitted an event) and it does not
prove the exported events are a subsequence of the organisation-wide chain.

It is ADDITIVE evidence. The compliance evidence index still reads the
``hitl_claims`` rows (:func:`farna.compliance.evidence_index._collect_hitl_decisions`),
so its decision totals are unchanged: one decision is still counted as one
decision and this new event is never counted a second time.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.account import Account

_log = logging.getLogger(__name__)

#: The run-scoped audit event recorded for every HITL gate terminal outcome.
RUN_EVIDENCE_EVENT_TYPE: Final[str] = "hitl.gate_decided"

#: Default required approval count stamped on a gate decision event. This is NOT
#: the one-decision invariant -- that is enforced by the ``hitl_claims`` unique
#: constraint and the ``decision IS NULL`` guard on the decision UPDATE. This
#: constant only records the expected approval count (1; there is deliberately no
#: quorum today). A manual-output submission records ``None`` because no gate
#: approval occurred.
REQUIRED_APPROVALS: Final[int] = 1

#: The terminal gate outcomes this event records. ``approved`` / ``rejected`` /
#: ``deliver_manual`` mirror the claim-row decision values; the remaining three
#: are outcomes the claim-row decision vocabulary does not allow.
OUTCOME_APPROVED: Final[str] = "approved"
OUTCOME_REJECTED: Final[str] = "rejected"
OUTCOME_DELIVER_MANUAL: Final[str] = "deliver_manual"
OUTCOME_EXPIRED_UNDECIDED: Final[str] = "expired_undecided"
OUTCOME_SUPERSEDED: Final[str] = "superseded"
OUTCOME_MANUAL_OUTPUT_SUBMITTED: Final[str] = "manual_output_submitted"

#: Optional machine reason carried in the ``reason`` field.
REASON_GATE_SUPERSEDED: Final[str] = "gate_superseded"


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


def node_id_from_context(context: object) -> str | None:
    """The source node id captured in a fire-time briefing, or ``None``.

    ``context_json`` captures ``source_node_id`` -- the node whose output fed the
    gate (FAR-613). Absent that, the node is genuinely UNKNOWN.
    """
    mapping = _as_mapping(context)
    if mapping is None:
        return None
    source_node_id = mapping.get("source_node_id")
    if isinstance(source_node_id, str) and source_node_id:
        return source_node_id
    return None


def gate_node_id(gate: Any) -> str | None:
    """The node the gate sits on, from the fire-time briefing, or ``None``.

    ``review_id`` is a synthetic gate id, not a graph node, so it is never
    substituted here -- an unknown node is reported as ``None``.
    """
    return node_id_from_context(getattr(gate, "context_json", None))


def revision_from_gate(gate: Any) -> str | None:
    """The gate's bound governance revision (``hitl_claims.revision``), or ``None``.

    Mirrors :meth:`HITLManager._base_audit_payload`: a non-empty string is a real
    revision; anything else is ``None`` rather than a fabricated claim.
    """
    revision = getattr(gate, "revision", None)
    return revision if isinstance(revision, str) and revision else None


def _iso(value: datetime | None) -> str | None:
    """ISO-8601 string for a timestamp, or ``None`` when absent."""
    return value.isoformat() if isinstance(value, datetime) else None


@dataclass(frozen=True)
class ActorIdentity:
    """Who decided a gate: the account id and its resolved display name.

    Grouped as one value object because the two facts always travel together in
    the run-scoped evidence payload. Both are ``None`` for an expiry or a
    supersede -- no human decided those outcomes.
    """

    account_id: str | None
    display_name: str | None


#: The "no human decided" actor for outcomes that are not a person's decision.
_NO_ACTOR: Final[ActorIdentity] = ActorIdentity(account_id=None, display_name=None)


def build_run_scoped_gate_evidence_payload(
    *,
    review_id: str,
    run_id: str,
    node_id: str | None,
    gate_label: str | None,
    decision: str | None,
    outcome: str,
    actor: ActorIdentity = _NO_ACTOR,
    reason: str | None = None,
    output_modified: bool = False,
    revision: str | None = None,
    decided_at: str | None,
    credential_class: str | None,
    required_approvals: int | None = REQUIRED_APPROVALS,
) -> dict[str, Any]:
    """Build the run-scoped evidence payload for one terminal gate outcome.

    Pure function (no I/O) so the decision path, the expiry path, the supersede
    path and the tests all build the identical FIXED shape from one place. Every
    key is always present (``None`` where a fact is absent).
    """
    return {
        "pipeline_run_id": run_id,
        "review_id": review_id,
        "node_id": node_id,
        "gate_label": gate_label,
        "decision": decision,
        "outcome": outcome,
        "reason": reason,
        "output_modified": output_modified,
        "revision": revision,
        "actor_account_id": actor.account_id,
        "actor_display_name": actor.display_name,
        "decided_at": decided_at,
        "credential_class": credential_class,
        "required_approvals": required_approvals,
    }


def gate_decision_evidence_payload(
    gate: Any,
    *,
    outcome: str,
    output_modified: bool = False,
    actor_account_id: Any,
    actor_display_name: str | None,
    credential_class: str | None,
    required_approvals: int | None = REQUIRED_APPROVALS,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build the run-scoped payload from a decided claim row (the decision path).

    ``decision`` is read STRICTLY from the claim row's ``decision`` column and is
    never fabricated -- a null decision on this path is a programming error (the
    decision UPDATE always stamps one) and is refused, never stringified to
    ``"None"``. ``outcome`` and the modification flag are supplied EXPLICITLY by
    the decision call site; the expiry and supersede paths build the payload
    directly because their terminal outcome lives outside the row's decision
    column.
    """
    decision = getattr(gate, "decision", None)
    if not isinstance(decision, str) or not decision:
        raise ValueError("a run-scoped gate decision payload requires a recorded decision")
    decided_at = getattr(gate, "decision_at", None)
    return build_run_scoped_gate_evidence_payload(
        review_id=str(getattr(gate, "review_id", "")),
        run_id=str(getattr(gate, "run_id", "")),
        node_id=gate_node_id(gate),
        gate_label=gate_label(gate),
        decision=decision,
        outcome=outcome,
        reason=reason,
        output_modified=output_modified,
        revision=revision_from_gate(gate),
        actor=ActorIdentity(
            account_id=str(actor_account_id) if actor_account_id is not None else None,
            display_name=actor_display_name,
        ),
        decided_at=_iso(decided_at if isinstance(decided_at, datetime) else None),
        credential_class=credential_class,
        required_approvals=required_approvals,
    )


async def resolve_actor_display_name(session: AsyncSession, account_id: Any) -> str | None:
    """Resolve the deciding actor's human-readable name, or ``None``.

    Best-effort enrichment, isolated in its own SAVEPOINT so a lookup failure can
    never poison (and therefore roll back) the decision transaction: on any
    failure the name is ``None`` and the evidence event still records the account
    id. ``display_name`` wins; a BLANK one falls back to ``email`` via
    ``coalesce(nullif(display_name, ''), email)`` -- ``display_name`` is NOT NULL
    at the DB level, so a plain ``coalesce`` would never fall through.
    ``CancelledError`` always propagates.
    """
    if account_id is None:
        return None
    try:
        async with session.begin_nested():
            stmt = select(func.coalesce(func.nullif(Account.display_name, ""), Account.email)).where(Account.id == account_id)
            value = (await session.execute(stmt)).scalar_one_or_none()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.debug("hitl_manager.evidence.actor_display_name_lookup_failed", exc_info=True)
        return None
    if isinstance(value, str) and value:
        return value
    return None
