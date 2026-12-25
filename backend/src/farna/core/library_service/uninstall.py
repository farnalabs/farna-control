"""Collection uninstall service (FAR-762).

Removes entities created by a collection install, respecting the
modified-entity protection rule: if an entity was modified after install
(i.e. its ``collection_install_id`` was already cleared by the user), it
is detached from provenance rather than deleted.

In reverse topological order (checks → pipelines → agents → schemas): unmodified
entities are deleted; modified entities have their provenance detached.
A pinned ``check`` (FAR-2971) has no provenance column, so it is unmodified while
it is still scoped to the installed pipeline and its content still matches the
install-time fingerprint; it is retired with the entry via the model's
soft-delete column. An check-bearing install also RETIRES its pipeline
(soft-delete) instead of hard-deleting it, because a hard pipeline delete
cascades through ``checks`` into ``check_results`` and would destroy the evidence
the check produced.
Per-item savepoints: a blocked deletion (e.g. governance decision records
present) is reported and the batch continues.

The ``CollectionInstall`` provenance row itself is SOFT-deleted (``deleted_at``
stamped), never hard-deleted: it is append-only history and its
``collection_install_entity`` children must survive the uninstall. A second
uninstall of the same install raises ``InstallNotFoundError``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.library_service.install import compute_entity_fingerprint
from farna.db.crud.agent_version import purge_agent_versions
from farna.db.models import Agent, Check, CollectionInstall, CollectionInstallEntity, Pipeline, Schema
from farna.db.models.run import Run
from farna.db.models.trigger import Trigger
from farna.db.soft_delete import include_soft_deleted

__all__ = ["uninstall_collection"]

logger = logging.getLogger(__name__)


class UninstallError(Exception):
    """Base error for collection uninstall failures."""


class InstallNotFoundError(UninstallError):
    """Raised when the install record does not exist or belongs to another org."""


async def _load_install(
    session: AsyncSession,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
) -> CollectionInstall:
    """Load and validate the install record.

    Raises ``InstallNotFoundError`` if the record is absent, belongs to a
    different organisation, or is already retired (soft-deleted).
    """
    install = await session.get(CollectionInstall, install_id)
    if install is None or install.organisation_id != org_id:
        raise InstallNotFoundError(f"Install {install_id} not found for organisation {org_id}")
    # A FRESH ``session.get`` fetch IS covered by the global soft-delete
    # filter: the ``do_orm_execute`` listener injects ``deleted_at IS NULL``
    # into the get-by-PK SELECT (asserted by
    # ``tests/integration/db/test_soft_delete_filter.py``). What bypasses it is
    # a row already in the session IDENTITY MAP, which is returned without a
    # query — so an already-uninstalled row must be rejected explicitly here.
    # Otherwise a second uninstall would "succeed" against a row the rest of
    # the product treats as gone, and would re-run entity deletion for a
    # retired provenance record.
    if install.deleted_at is not None:
        raise InstallNotFoundError(f"Install {install_id} not found for organisation {org_id}")
    return install


async def _load_entity_rows(
    session: AsyncSession,
    install_id: uuid.UUID,
) -> list[CollectionInstallEntity]:
    """Load all entity tracking rows for this install."""
    stmt = select(CollectionInstallEntity).where(CollectionInstallEntity.install_id == install_id)
    result = await session.execute(stmt)
    return list(result.scalars())


async def _check_is_unmodified(
    session: AsyncSession,
    entity_id: uuid.UUID,
    *,
    pipeline_id: str | None,
    org_id: uuid.UUID | None,
    fingerprints: Mapping[str, str] | None,
) -> bool:
    """Return True if a pinned check still matches its install (FAR-2971).

    An ``check`` row has no ``collection_install_id`` column. Its provenance is
    the installed pipeline the pin bound it to, so it is unmodified only while
    it is still scoped there. Content is checked against the install-time
    fingerprint too: an operator edit to type/config/threshold/name is
    preserved, not deleted.
    """
    entity = await session.scalar(select(Check).where(Check.id == entity_id))
    if entity is None:
        return False
    if not pipeline_id or str(entity.pipeline_id) != pipeline_id:
        return False
    stored = (fingerprints or {}).get(str(entity_id))
    if org_id is not None and stored:
        current = await compute_entity_fingerprint(session, org_id, "check", entity_id)
        if current is not None and current != stored:
            return False
    return True


async def _check_unmodified(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
    install_id: uuid.UUID,
    *,
    pipeline_id: str | None = None,
    org_id: uuid.UUID | None = None,
    fingerprints: Mapping[str, str] | None = None,
) -> bool:
    """Check if an entity still carries the install's provenance stamp.

    Returns True if the entity is unmodified (collection_install_id still
    matches); False if the user already detached it. An ``check`` has no
    provenance column; :func:`_check_is_unmodified` owns that decision.
    """
    if entity_type == "schema":
        entity = await session.scalar(select(Schema).where(Schema.id == entity_id))
        if entity is None:
            return False
        return entity.collection_install_id == install_id
    if entity_type == "agent":
        entity = await session.scalar(select(Agent).where(Agent.id == entity_id))
        if entity is None:
            return False
        return bool(entity.collection_install_id == install_id)
    if entity_type == "pipeline":
        entity = await session.scalar(include_soft_deleted(select(Pipeline).where(Pipeline.id == entity_id)))
        if entity is None:
            return False
        return bool(entity.collection_install_id == install_id)
    if entity_type == "check":
        return await _check_is_unmodified(
            session,
            entity_id,
            pipeline_id=pipeline_id,
            org_id=org_id,
            fingerprints=fingerprints,
        )
    return False


async def _retire_check(session: AsyncSession, entity_id: uuid.UUID) -> None:
    """Soft-delete a pinned check, preserving its ``check_results`` evidence.

    FAR-2971: ``Check`` inherits ``SoftDeleteMixin`` and owns the governance
    ``check_results`` rows through an ON DELETE CASCADE FK, so hard-deleting it
    would destroy evidence; stamp the model's own soft-delete column instead.
    """
    entity = await session.scalar(select(Check).where(Check.id == entity_id))
    if entity is not None:
        entity.deleted_at = func.now()


async def _delete_agent_entity(session: AsyncSession, entity_id: uuid.UUID) -> None:
    entity = await session.scalar(select(Agent).where(Agent.id == entity_id))
    if entity is None:
        return
    if isinstance(getattr(entity, "id", None), uuid.UUID) and isinstance(getattr(entity, "organisation_id", None), uuid.UUID):
        await purge_agent_versions(session, org_id=entity.organisation_id, agent_ids=[entity.id])
    await session.delete(entity)


async def _delete_entity(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
    *,
    retire_pipeline: bool = False,
) -> None:
    """Delete an unmodified entity.

    ``retire_pipeline`` soft-deletes an unmodified pipeline instead of hard
    deleting it. The check-bearing uninstall path sets it: ``checks.pipeline_id``
    and ``check_results.check_id`` both cascade from a hard pipeline delete, so
    retiring the pipeline is what lets the pinned check and its scored evidence
    survive the uninstall (FAR-2971).
    """
    if entity_type == "schema":
        entity = await session.scalar(select(Schema).where(Schema.id == entity_id))
        if entity is not None:
            await session.delete(entity)
    elif entity_type == "agent":
        await _delete_agent_entity(session, entity_id)
    elif entity_type == "pipeline":
        entity = await session.scalar(include_soft_deleted(select(Pipeline).where(Pipeline.id == entity_id)))
        if entity is not None:
            if retire_pipeline:
                entity.deleted_at = func.now()
            else:
                await session.delete(entity)
    elif entity_type == "check":
        # FAR-2971: a pinned check is retired with its entry (soft-delete,
        # preserving its scored evidence) rather than hard-deleted.
        await _retire_check(session, entity_id)


async def _detach_entity(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
) -> None:
    """Detach provenance from a modified entity (set collection_install_id = None)."""
    if entity_type == "schema":
        entity = await session.scalar(select(Schema).where(Schema.id == entity_id))
        if entity is not None:
            entity.collection_install_id = None
    elif entity_type == "agent":
        entity = await session.scalar(select(Agent).where(Agent.id == entity_id))
        if entity is not None:
            entity.collection_install_id = None
    elif entity_type == "pipeline":
        entity = await session.scalar(include_soft_deleted(select(Pipeline).where(Pipeline.id == entity_id)))
        if entity is not None:
            entity.collection_install_id = None
    elif entity_type == "check":
        # FAR-2971: an check has no ``collection_install_id`` stamp to clear. It
        # is already "detached" from this install when its pipeline_id no longer
        # matches (that is what made it modified), so preserve it untouched.
        return


async def _entity_exists(
    session: AsyncSession,
    entity_type: str,
    entity_id: uuid.UUID,
) -> bool:
    """Return True if the tracked entity row still exists.

    A tracking row may outlive its entity when the entity was removed
    out-of-band; in that case there is nothing to delete or detach.
    """
    if entity_type == "schema":
        return await session.scalar(select(Schema).where(Schema.id == entity_id)) is not None
    if entity_type == "agent":
        return await session.scalar(select(Agent).where(Agent.id == entity_id)) is not None
    if entity_type == "pipeline":
        return await session.scalar(include_soft_deleted(select(Pipeline).where(Pipeline.id == entity_id))) is not None
    if entity_type == "check":
        # Soft-delete filtered on purpose: an check already retired is gone, so a
        # repeat/partial uninstall is idempotent for it.
        return await session.scalar(select(Check).where(Check.id == entity_id)) is not None
    return False


# Reverse topological order: triggers → checks → pipelines → agents → schemas.
# Triggers go FIRST so each can be disabled/deleted deliberately (and its
# disable-vs-delete decision recorded) before a pipeline cascade could remove it.
# Checks precede pipelines so a pinned check is retired deliberately (soft-deleted,
# preserving its check results) before a pipeline hard delete would cascade it.
_UNINSTALL_ORDER: list[str] = ["trigger", "check", "pipeline", "agent", "schema"]


async def uninstall_collection(
    session: AsyncSession,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    collection_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Uninstall a collection, removing or detaching entities as appropriate.

    Returns a report dict with ``deleted``, ``detached``, and ``blocked`` entity
    lists.  Modified entities (whose ``collection_install_id`` was already
    cleared) are detached rather than deleted.  A deletion blocked by a RESTRICT
    FK violation (e.g. governance decision records present) is reported as
    ``blocked`` and the batch continues to the next item.

    When ``collection_id`` is supplied it is validated against the install's
    owning collection so an install cannot be uninstalled through the wrong
    collection URL.

    Per-item savepoints: each pipeline deletion is wrapped in a savepoint so a
    blocked item does not roll back the rest of the batch.
    """
    install = await _load_install(session, org_id, install_id)
    if collection_id is not None and install.collection_id != collection_id:
        raise InstallNotFoundError(f"Install {install_id} does not belong to collection {collection_id}")
    entity_rows = await _load_entity_rows(session, install_id)
    sorted_entities = sorted(entity_rows, key=_uninstall_sort_key)
    # FAR-2971: an check has no collection_install_id stamp; provenance is the
    # installed pipeline recorded in the install snapshot.
    pipeline_id = str((install.resolved_manifest or {}).get("pipeline_id") or "") or None
    # FAR-2971: an check-bearing install retires its pipeline instead of hard
    # deleting it. A hard delete cascades through checks -> check_results; the
    # check row and its scored evidence must survive the entry's removal.
    retire_pipeline = any(row.entity_type == "check" for row in entity_rows)
    fingerprints = (install.resolved_manifest or {}).get("entity_fingerprints") or {}

    deleted: list[dict[str, str]] = []
    detached: list[dict[str, str]] = []
    blocked: list[dict[str, str]] = []

    for entity_row in sorted_entities:
        await _process_uninstall_entity(
            session,
            entity_row,
            install_id=install_id,
            deleted=deleted,
            detached=detached,
            blocked=blocked,
            pipeline_id=pipeline_id,
            retire_pipeline=retire_pipeline,
            org_id=org_id,
            fingerprints=fingerprints,
        )

    # Retire the CollectionInstall provenance row via SOFT delete — the row is
    # append-only history (its ``collection_install_entity`` children stay for
    # audit), so a hard ``session.delete`` would destroy the provenance trail.
    # The partial unique index (org, collection) WHERE deleted_at IS NULL then
    # permits a reinstall, and the global soft-delete filter hides the retired
    # row from every read path.
    install.deleted_at = func.now()
    await session.flush()

    return {
        "install_id": str(install_id),
        "deleted": deleted,
        "detached": detached,
        "blocked": blocked,
    }


def _uninstall_sort_key(entity_row: Any) -> int:
    """Sort key placing entities in reverse topological uninstall order."""
    if entity_row.entity_type in _UNINSTALL_ORDER:
        return _UNINSTALL_ORDER.index(entity_row.entity_type)
    return len(_UNINSTALL_ORDER)


def _entity_ref(entity_row: Any) -> dict[str, str]:
    """Build the report entry identifying a tracked entity."""
    return {
        "entity_type": entity_row.entity_type,
        "entity_id": str(entity_row.entity_id),
    }


async def _process_uninstall_entity(
    session: AsyncSession,
    entity_row: Any,
    *,
    install_id: uuid.UUID,
    deleted: list[dict[str, str]],
    detached: list[dict[str, str]],
    blocked: list[dict[str, str]],
    pipeline_id: str | None = None,
    retire_pipeline: bool = False,
    org_id: uuid.UUID | None = None,
    fingerprints: Mapping[str, str] | None = None,
) -> None:
    """Delete an unmodified entity, or detach a modified one, into the report."""
    # Triggers carry no ``collection_install_id`` provenance column; their
    # "unmodified vs attached-to-other-work" decision is the run-history check
    # in the dedicated handler.
    if entity_row.entity_type == "trigger":
        await _process_uninstall_trigger(session, entity_row, deleted=deleted, blocked=blocked)
        return

    # The underlying entity may have been removed out-of-band. Skip it:
    # there is nothing to delete or detach, and reporting it as "detached"
    # would be misleading. Its tracking row is kept as provenance — the
    # install record is soft-deleted (not cascaded away) below.
    if not await _entity_exists(session, entity_row.entity_type, entity_row.entity_id):
        return

    if await _check_unmodified(
        session,
        entity_row.entity_type,
        entity_row.entity_id,
        install_id,
        pipeline_id=pipeline_id,
        org_id=org_id,
        fingerprints=fingerprints,
    ):
        await _delete_unmodified_entity(session, entity_row, deleted=deleted, blocked=blocked, retire_pipeline=retire_pipeline)
        return

    await _detach_entity(session, entity_row.entity_type, entity_row.entity_id)
    detached.append(_entity_ref(entity_row))


async def _process_uninstall_trigger(
    session: AsyncSession,
    entity_row: Any,
    *,
    deleted: list[dict[str, str]],
    blocked: list[dict[str, str]],
) -> None:
    """Remove a trigger this install created, or disable it if it has run history.

    FAR-2931: install and uninstall are SYMMETRIC for triggers. A trigger that
    never ran is deleted with the entry. A trigger the customer has attached to
    other work — proven by the runs it has fired — is DISABLED (``active=False``)
    and reported with the reason, never silently deleted (its run history stays
    meaningful). Either way no ACTIVE trigger survives the uninstall.
    """
    trigger = await session.scalar(include_soft_deleted(select(Trigger).where(Trigger.id == entity_row.entity_id)))
    if trigger is None or trigger.deleted_at is not None:
        return

    fired_runs = await session.scalar(select(func.count()).select_from(Run).where(Run.trigger_id == entity_row.entity_id))
    if fired_runs:
        trigger.active = False
        blocked.append(_disabled_trigger_ref(entity_row, blocked_by="run_history", reason="trigger has run history; disabled rather than deleted"))
        return

    try:
        async with session.begin_nested():
            await session.delete(trigger)
        deleted.append(_entity_ref(entity_row))
    except IntegrityError:
        # A RESTRICT/cascade block must not leave the trigger ACTIVE — fall back
        # to disabling it (the acceptance guarantee: no active trigger survives).
        # Attribute the cause as a delete block, not run history: the trigger had
        # no runs (we checked), a foreign-key/DB block prevented the delete.
        trigger.active = False
        blocked.append(_disabled_trigger_ref(entity_row, blocked_by="delete_blocked", reason="trigger could not be deleted; disabled instead"))


def _disabled_trigger_ref(entity_row: Any, *, blocked_by: str, reason: str) -> dict[str, str]:
    """Report entry for a trigger disabled (not deleted) on uninstall.

    ``blocked_by`` names the ACTUAL cause: ``run_history`` (the trigger has fired
    runs, so it is retained) or ``delete_blocked`` (a DB integrity block stopped
    the delete). Hardcoding one value misattributed the other path.
    """
    return {
        "entity_type": entity_row.entity_type,
        "entity_id": str(entity_row.entity_id),
        "blocked_by": blocked_by,
        "error": reason,
    }


async def _delete_unmodified_entity(
    session: AsyncSession,
    entity_row: Any,
    *,
    deleted: list[dict[str, str]],
    blocked: list[dict[str, str]],
    retire_pipeline: bool = False,
) -> None:
    """Delete one unmodified entity in a savepoint, recording the outcome."""
    try:
        async with session.begin_nested():
            await _delete_entity(session, entity_row.entity_type, entity_row.entity_id, retire_pipeline=retire_pipeline)
        deleted.append(_entity_ref(entity_row))
    except IntegrityError as exc:
        _record_integrity_block(exc, entity_row, blocked)


def _record_integrity_block(
    exc: IntegrityError,
    entity_row: Any,
    blocked: list[dict[str, str]],
) -> None:
    """Record a policy-gate-decision FK block, re-raising any other integrity error."""
    from farna.db.crud.policy_gate_decision import is_policy_gate_decision_fk_error

    if not is_policy_gate_decision_fk_error(exc):
        raise
    blocked.append(
        {
            "entity_type": entity_row.entity_type,
            "entity_id": str(entity_row.entity_id),
            "blocked_by": "policy_gate_decisions",
            "error": (f"Cannot delete {entity_row.entity_type} {entity_row.entity_id}: governance decision records present — archive or purge policy_gate_decisions first"),
        }
    )
