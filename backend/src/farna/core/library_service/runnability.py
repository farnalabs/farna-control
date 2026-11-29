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
3. The org has at least one model backend configured.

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

from farna.db.models.collection_install import CollectionInstall
from farna.db.models.model_backend import ModelBackend

__all__ = [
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

    Pure function on read: checks the connector checklist and org model backend
    presence. A soft-deleted (uninstalled) install is retired history and is
    never runnable — ``session.get`` can resolve such a row from the session
    identity map, bypassing the global ``deleted_at IS NULL`` filter, so the
    check is explicit (same rule as ``uninstall._load_install``).
    """
    install = await session.get(CollectionInstall, install_id)
    if install is None:
        return _retired_readiness(install_id, deleted=False)
    if install.deleted_at is not None:
        return _retired_readiness(install_id, deleted=True)

    unmet = _unmet_connector_requirements(install.connector_checklist)

    # Check org has at least one model backend
    if not await _org_has_model_backend(session, install.organisation_id):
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
