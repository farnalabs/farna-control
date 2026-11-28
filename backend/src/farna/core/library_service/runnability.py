"""Collection runnability check (FAR-762).

``compute_readiness`` is a pure function derived on read — not stored. It
returns the structured verdict (a ``Readiness`` with one
``ReadinessRequirement`` per unmet requirement) and ``compute_runnable`` is the
flat boolean view over it that every existing caller uses. An install is
runnable when:

1. The install itself is live (a soft-deleted / missing install is retired
   history and never runnable).
2. All connector requirements in the ``connector_checklist`` are
   ``'configured+bound'`` (every required connector type has an active
   instance in the org).
3. IF any node in the installed bundle's pipeline graph uses a model, the org
   has at least one model backend configured.

Requirement 3 is derived from the GRAPH, not applied unconditionally (FAR-2840):
a bundle of pure orchestration, deterministic-check or dispatch-only steps
needs no model at all, so demanding a model backend made such a bundle
permanently unrunnable even with every connector configured. A node uses a
model unless its ``node_type`` is one of :data:`NO_MODEL_NODE_TYPES` —
``manual``, ``hitl``, ``join``, ``router`` or ``dispatch``. Everything else
(``agent``, ``sandbox_agent``, ``composite``, and an absent/unknown
``node_type`` — absent defaults to ``agent``) requires a model backend: an
unknown type must never silently become "no model needed". An install with no
pipeline entity, or a pipeline with no nodes, imposes no model requirement (an
empty graph is separately refused by the install guard).

The structured form exists so a caller (the onboarding wizard, the install
response) can tell the operator WHICH requirement is missing instead of only
that something is.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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

#: The node types that use NO model, i.e. that do not make a model call and so
#: impose no model-backend requirement on their own. The rule itself — and why
#: every other type (including an absent/unknown one) DOES require a backend —
#: is declared once, in :func:`_node_uses_model`.
NO_MODEL_NODE_TYPES: frozenset[str] = frozenset(
    {
        "manual",
        "hitl",
        "join",
        "router",
        "dispatch",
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


def _node_uses_model(node_type: object) -> bool:
    """Return True when a graph node of *node_type* needs a model backend.

    This is the ONE place the node rule is declared: a node uses a model unless
    its ``node_type`` is in :data:`NO_MODEL_NODE_TYPES` (``manual``, ``hitl``,
    ``join``, ``router``, ``dispatch`` — control-flow, operator and
    connector-dispatch steps that make no model call).

    Everything else — ``agent``, ``sandbox_agent``, ``composite``, and an
    absent, empty or unrecognised ``node_type`` — requires a model backend. The
    default is model-USING on purpose: an unknown type must never silently
    become "no model needed", or a bundle would report runnable and then fail
    the first time its agent node dispatches. An absent ``node_type`` is the
    engine's own default and means ``agent``.
    """
    normalised = "" if node_type is None else str(node_type).strip()
    return normalised not in NO_MODEL_NODE_TYPES


def _graph_uses_model(nodes: object) -> bool:
    """Return True when any node in a pipeline graph uses a model.

    An empty graph (or a graph that is not a list) has no nodes and therefore
    imposes no requirement. A malformed (non-dict) node entry is treated as
    model-USING: it cannot be shown to be model-free, and a corrupt graph must
    never be mistaken for a model-free one.
    """
    if not isinstance(nodes, list):
        return False
    for node in nodes:
        if not isinstance(node, dict):
            return True
        if _node_uses_model(node.get("node_type")):
            return True
    return False


async def _bundle_uses_model(session: AsyncSession, install_id: uuid.UUID) -> bool:
    """Return True when any node of this install's pipelines uses a model.

    The installed pipelines are the ``collection_install_entity`` child rows
    with ``entity_type == 'pipeline'`` — the single source of truth for "what
    this install wrote" since the parent's duplicate ``installed_entities``
    JSON column was dropped (FAR-1754) — joined to ``Pipeline`` for its
    ``graph_nodes_json``.

    Runs on the CALLER's session and issues no commit, so it stays inside the
    org-RLS transaction the install response already opened: the entity rows and
    pipelines are invisible without ``SET LOCAL app.organisation_id`` on
    Postgres.

    No pipeline entity, or a pipeline with no nodes, means no model requirement
    — an empty graph is separately refused by the install guard, so this check
    must not invent a requirement from one.
    """
    stmt = (
        select(Pipeline.graph_nodes_json)
        .join(
            CollectionInstallEntity,
            CollectionInstallEntity.entity_id == Pipeline.id,
        )
        .where(
            CollectionInstallEntity.install_id == install_id,
            CollectionInstallEntity.entity_type == "pipeline",
        )
    )
    graphs = (await session.execute(stmt)).scalars().all()
    return any(_graph_uses_model(graph) for graph in graphs)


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


def _unmet_connector_requirements(
    connector_checklist: list[dict[str, Any]] | None,
) -> list[ReadinessRequirement]:
    """Return one unmet requirement per connector not ``configured+bound``.

    An empty or missing checklist means no connector requirements exist, which
    is trivially satisfied. The detail names the connector type so the operator
    knows which connector to bind.
    """
    unmet: list[ReadinessRequirement] = []
    for entry in connector_checklist or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "configured+bound":
            continue
        connector_type_id = str(entry.get("connector_type_id") or "unknown")
        unmet.append(
            ReadinessRequirement(
                code=CODE_CONNECTOR_UNBOUND,
                detail=f"Connector '{connector_type_id}' is not configured and bound in this organisation",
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

    Pure function on read: checks the connector checklist and, only when the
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
