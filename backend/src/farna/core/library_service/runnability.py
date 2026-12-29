"""Collection runnability check (FAR-762).

``compute_readiness`` is a pure function derived on read — not stored. It
returns the structured verdict (a ``Readiness`` with one
``ReadinessRequirement`` per unmet requirement) and ``compute_runnable`` is the
flat boolean view over it that every existing caller uses. An install is
runnable when:

1. The install itself is live (a soft-deleted / missing install is retired
   history and never runnable).
2. All connector requirements in the ``connector_checklist`` are met: every
   ungrouped connector type is ``'configured+bound'`` and each alternative
   group has at least one ``'configured+bound'`` member (so one configured
   code-source provider satisfies its group).
3. IF any node in the installed bundle's pipeline graph uses a model, or its
   pipeline config declares an ``onboarding_job`` policy (a manual onboarding
   placeholder whose runtime calls a model directly), the org has at least one
   model backend configured.
4. IF the install recorded a tier → backend mapping step (an entry that ships
   the risk-tiered review content, FAR-2958), every review tier on that install
   is bound to a backend. A partial mapping is not ready and the requirement
   NAMES each unbound tier, so a tier never silently falls back to whatever
   backend its node happens to carry.

Requirement 3 is derived from the GRAPH, not applied unconditionally (FAR-2840):
a bundle of pure orchestration, deterministic-check or dispatch-only steps
needs no model at all, so demanding a model backend made such a bundle
permanently unrunnable even with every connector configured.

WHETHER a node uses a model is decided by the same SHAPE the engine uses to
pick its node function, never by ``node_type`` alone: :func:`_node_uses_model`
mirrors the branch order of ``farna.core.pipeline_engine.graph_cache._make_node_fn``
and asks the engine's own routing predicate
(``farna.connectors.base.node_routes_binding_to_connector``) rather than
re-deriving "does this node reach a connector". Only the engine's non-LLM
shapes are exempt: a node whose binding the engine routes to a connector, and
``manual`` / ``router`` / ``join`` / ``dispatch`` (:data:`NO_MODEL_NODE_TYPES`).
``hitl`` uses a model only when it carries an ``agent_id``; ``sandbox_agent``,
``agent``, ``composite`` and an absent/unknown ``node_type`` (absent defaults
to ``agent``) all require a model backend: an unknown type must never silently
become "no model needed". An install with no pipeline entity, or a pipeline
with no nodes, imposes no model requirement (an empty graph is separately
refused by the install guard).

The structured form exists so a caller (the onboarding wizard, the install
response) can tell the operator WHICH requirement is missing instead of only
that something is.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.library.risk_tiered_review import unmapped_review_tiers
from farna.db.models.collection_install import CollectionInstall, CollectionInstallEntity
from farna.db.models.model_backend import ModelBackend
from farna.db.models.pipeline import Pipeline

__all__ = [
    "NO_MODEL_NODE_TYPES",
    "Readiness",
    "ReadinessRequirement",
    "compute_readiness",
    "compute_runnable",
]

logger = logging.getLogger(__name__)

#: Readiness requirement codes. Stable, branchable identifiers — a caller keys
#: its remediation copy off these, so they are never reworded.
CODE_INSTALL_RETIRED = "install.retired"
CODE_CONNECTOR_UNBOUND = "connector.unbound"
CODE_MODEL_BACKEND_MISSING = "model_backend.missing"
CODE_TIER_BACKEND_UNMAPPED = "tier_backend.unmapped"

#: The node types that NEVER use a model, whatever else the node carries:
#: ``manual`` (an operator step), ``router`` (a pure pass-through decision),
#: ``join`` (a fan-in aggregation), ``dispatch`` (a connector-dispatch step,
#: whose binding the engine routes to a connector) and ``licence_gate`` (the
#: deterministic licence/dependency policy gate). ``hitl`` is deliberately NOT
#: in here — it is conditionally model-using (a hitl node with an ``agent_id``
#: builds the LLM node function), so it has its own branch. The rule itself —
#: and why every other shape (including an absent/unknown one) DOES require a
#: backend — is declared once, in :func:`_node_uses_model`.
NO_MODEL_NODE_TYPES: frozenset[str] = frozenset(
    {
        "manual",
        "router",
        "join",
        "dispatch",
        # FAR-2935: the deterministic licence/dependency gate makes no model call.
        "licence_gate",
    }
)


@dataclass(frozen=True)
class ReadinessRequirement:
    """One unmet requirement that keeps an install from being runnable."""

    code: str
    detail: str


@dataclass(frozen=True)
class Readiness:
    """A structured runnability verdict for one install.

    ``runnable`` is True exactly when ``unmet`` is empty, so a caller can show
    the boolean and the reasons from one read.
    """

    runnable: bool
    unmet: list[ReadinessRequirement] = field(default_factory=list)


def _node_uses_model(node: object) -> bool:
    """Return True when a graph node (the whole dict) needs a model backend.

    This is the ONE place the node rule is declared, and it mirrors the branch
    ORDER of the engine's node-function factory,
    ``farna.core.pipeline_engine.graph_cache._make_node_fn`` — which factory the
    engine picks is what decides whether a model call happens at all, so the
    readiness verdict has to follow the same shape test rather than read
    ``node_type`` alone. In the engine's order:

    1. A node that is not a dict is model-USING (conservative: a corrupt node
       entry cannot be shown model-free, and a corrupt graph must never be
       mistaken for a model-free one).
    2. ``sandbox_agent`` builds the sandbox agent function: uses a model.
    3. ``farna.connectors.base.node_routes_binding_to_connector(node)`` builds
       the CONNECTOR function: no model. This is the engine's own routing
       predicate, reused rather than re-derived, so the two cannot drift — it
       already encodes the two shapes whose binding the engine ignores
       (``sandbox_agent``, and an ``agent`` node with an ``agent_id``). The
       import is lazy (inside this helper, never at module import) so this
       module takes on no import-time dependency on the connectors layer and a
       module-import cycle stays impossible.
    4. ``manual``, ``router``, ``join``, ``dispatch`` and ``licence_gate``
       (:data:`NO_MODEL_NODE_TYPES`) build the manual / pass-through / join /
       dispatch / deterministic-gate functions: no model. A ``dispatch`` node with no binding cannot
       even build (``_make_node_fn`` raises for it), so this rule is
       deterministic on a shape the install guard or the graph validator
       rejects rather than a shape-dependent guess.
    5. ``hitl`` builds the LLM function only when it carries a non-empty
       ``agent_id``; otherwise it is a manual step. A binding-carrying hitl node
       has already been matched by step 3, exactly as in the engine.
    6. Anything else — ``agent``, ``composite``, and an absent, empty or
       unrecognised ``node_type`` — uses a model. The default is model-USING on
       purpose: an unknown type must never silently become "no model needed", or
       a bundle would report runnable and then fail the first time its agent
       node dispatches. ``composite`` stays on this side for the same reason
       (its subgraph can hold agent nodes). An absent ``node_type`` is the
       engine's own default and means ``agent``.
    """
    if not isinstance(node, dict):
        return True
    node_type = node.get("node_type") or "agent"
    if node_type == "sandbox_agent":
        return True
    # Lazy import (module-import-cycle safety): the engine's routing predicate
    # is the ONE shared answer to "does this node's binding reach a connector?".
    # Consulting the same function here is what keeps this rule from drifting
    # away from the engine's own branch order.
    from farna.connectors.base import node_routes_binding_to_connector

    if node_routes_binding_to_connector(node):
        return False
    if node_type in NO_MODEL_NODE_TYPES:
        return False
    if node_type == "hitl":
        return bool(node.get("agent_id"))
    return True


def _graph_uses_model(nodes: object) -> bool:
    """Return True when any node in a pipeline graph uses a model.

    An empty graph (or a graph that is not a list) has no nodes and therefore
    imposes no requirement. Whether a given node uses a model is decided by
    :func:`_node_uses_model` — the engine's own shape test — and a malformed
    (non-dict) node entry there is treated as model-USING.
    """
    if not isinstance(nodes, list):
        return False
    return any(_node_uses_model(node) for node in nodes)


def _pipeline_config_uses_model(config_json: object) -> bool:
    """Return True when a pipeline config declares a model-backed onboarding job.

    The Deliver a Ticket onboarding runtime runs a model directly from a manual
    placeholder node (no agent or sandbox_agent node in the graph), so the
    onboarding_job policy is the authoritative signal that the pipeline needs a
    model backend even though its node graph alone is model-free.
    """
    if not isinstance(config_json, Mapping):
        return False
    policy = config_json.get("onboarding_job")
    return isinstance(policy, Mapping)


async def _bundle_uses_model(session: AsyncSession, install_id: uuid.UUID) -> bool:
    """Return True when any installed pipeline's graph or config uses a model.

    The installed pipelines are the ``collection_install_entity`` child rows
    with ``entity_type == 'pipeline'`` — the single source of truth for "what
    this install wrote" since the parent's duplicate ``installed_entities``
    JSON column was dropped (FAR-1754) — joined to ``Pipeline`` for its
    ``graph_nodes_json`` and ``config_json`` (an onboarding-job policy is a
    model requirement even when its manual placeholder node is model-free).

    Runs on the CALLER's session and issues no commit, so it stays inside the
    org-RLS transaction the install response already opened: the entity rows and
    pipelines are invisible without ``SET LOCAL app.organisation_id`` on
    Postgres.

    No pipeline entity, or a pipeline with no nodes, means no model requirement
    — an empty graph is separately refused by the install guard, so this check
    must not invent a requirement from one.
    """
    stmt = (
        select(Pipeline.graph_nodes_json, Pipeline.config_json)
        .join(
            CollectionInstallEntity,
            CollectionInstallEntity.entity_id == Pipeline.id,
        )
        .where(
            CollectionInstallEntity.install_id == install_id,
            CollectionInstallEntity.entity_type == "pipeline",
        )
    )
    rows = (await session.execute(stmt)).all()
    return any(_graph_uses_model(graph) or _pipeline_config_uses_model(config) for graph, config in rows)


async def _org_has_model_backend(session: AsyncSession, org_id: uuid.UUID) -> bool:
    """Return True when the org has at least one active model backend."""
    stmt = (
        select(ModelBackend.id)
        .where(
            ModelBackend.organisation_id == org_id,
            ModelBackend.status == "active",
        )
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


def _unmet_tier_backend_requirements(
    install: CollectionInstall,
) -> list[ReadinessRequirement]:
    """Return one unmet requirement per review tier with no backend bound.

    The install-scoped tier → backend mapping is stored on the install record
    (FAR-2958), never derived from the entry at read time, so an entry edit can
    neither satisfy nor break this check. An install with no mapping step at all
    (an ordinary entry) has nothing to satisfy. A present-but-partial mapping is
    NOT ready, and each missing tier is named in its own requirement: a tier
    must never silently fall back to whatever backend its node happens to carry.
    """
    return [
        ReadinessRequirement(
            code=CODE_TIER_BACKEND_UNMAPPED,
            detail=f"Review tier '{tier}' has no model backend bound on this install; bind one before running",
        )
        for tier in unmapped_review_tiers(install.resolved_manifest or {})
    ]


def _checklist_group(entry: dict[str, Any]) -> str | None:
    """Return an entry's alternative-requirement group, if it declares one.

    The Deliver a Ticket starter declares ``alternative_group`` while the Find
    and Fix starter declares ``requirement_group``; both mean "one of these
    connector types satisfies the requirement".
    """
    for key in ("alternative_group", "requirement_group"):
        group = entry.get(key)
        if isinstance(group, str) and group.strip():
            return group.strip()
    return None


def _apply_checklist_entry(
    entry: dict[str, Any],
    pending_groups: dict[str, list[str]],
    met_groups: set[str],
) -> str | None:
    connector_type_id = str(entry.get("connector_type_id") or "unknown")
    group = _checklist_group(entry)
    if group is not None:
        if entry.get("status") == "configured+bound":
            met_groups.add(group)
        else:
            pending_groups.setdefault(group, []).append(connector_type_id)
        return None
    if entry.get("status") == "configured+bound":
        return None
    return connector_type_id


def _unmet_connector_requirements(
    connector_checklist: list[dict[str, Any]] | None,
) -> list[ReadinessRequirement]:
    """Return one unmet requirement per connector not ``configured+bound``.

    An empty or missing checklist means no connector requirements exist, which
    is trivially satisfied. The detail names the connector type so the operator
    knows which connector to bind.
    """
    unmet: list[ReadinessRequirement] = []
    pending_groups: dict[str, list[str]] = {}
    met_groups: set[str] = set()
    for entry in connector_checklist or []:
        if not isinstance(entry, dict):
            continue
        unbound_type_id = _apply_checklist_entry(entry, pending_groups, met_groups)
        if unbound_type_id is not None:
            unmet.append(
                ReadinessRequirement(
                    code=CODE_CONNECTOR_UNBOUND,
                    detail=f"Connector '{unbound_type_id}' is not configured and bound in this organisation",
                )
            )
    for group, connector_types in pending_groups.items():
        if group in met_groups:
            continue
        unmet.append(
            ReadinessRequirement(
                code=CODE_CONNECTOR_UNBOUND,
                detail=f"One connector from alternative group '{group}' must be configured and bound in this organisation ({', '.join(connector_types)})",
            )
        )
    return unmet


def _retired_readiness(install_id: uuid.UUID, *, deleted: bool) -> Readiness:
    """The verdict for an install that is missing or soft-deleted."""
    state = "has been uninstalled" if deleted else "no longer exists"
    return Readiness(
        runnable=False,
        unmet=[
            ReadinessRequirement(
                code=CODE_INSTALL_RETIRED,
                detail=f"Install {install_id} {state}; it cannot run",
            )
        ],
    )


async def compute_readiness(
    session: AsyncSession,
    install_id: uuid.UUID,
) -> Readiness:
    """Determine whether an install is runnable, with one entry per unmet requirement.

    Pure function on read: checks the connector checklist, the install-scoped
    tier → backend mapping (when the entry recorded one) and, only when the
    bundle's graph actually uses a model, org model-backend presence. A
    soft-deleted (uninstalled) install is retired history and is never runnable
    — ``session.get`` can resolve such a row from the session identity map,
    bypassing the global ``deleted_at IS NULL`` filter, so the check is explicit
    (same rule as ``uninstall._load_install``).
    """
    install = await session.get(CollectionInstall, install_id)
    if install is None:
        return _retired_readiness(install_id, deleted=False)
    if install.deleted_at is not None:
        return _retired_readiness(install_id, deleted=True)

    unmet = _unmet_connector_requirements(install.connector_checklist)

    # FAR-2958: a tier → backend mapping captured at install is part of what
    # makes the pipeline runnable — an unbound tier would otherwise run on
    # whatever backend its node carries, silently.
    unmet.extend(_unmet_tier_backend_requirements(install))

    # FAR-2840: only require a model backend when the bundle's graph uses a
    # model. The graph read gates the backend read, so a model-free bundle
    # never touches model_backends at all.
    if await _bundle_uses_model(session, install_id) and not await _org_has_model_backend(session, install.organisation_id):
        unmet.append(
            ReadinessRequirement(
                code=CODE_MODEL_BACKEND_MISSING,
                detail="The organisation has no active model backend; add one before running this pipeline",
            )
        )

    return Readiness(runnable=not unmet, unmet=unmet)


async def compute_runnable(
    session: AsyncSession,
    install_id: uuid.UUID,
) -> bool:
    """Determine whether an install is runnable.

    Thin boolean view over :func:`compute_readiness` — every existing caller
    keeps its flat contract while the structured verdict powers the newer
    readiness-aware surfaces.
    """
    return (await compute_readiness(session, install_id)).runnable
