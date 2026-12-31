"""Adapter-free installation binding validation for the shared run-creation mint gate.

The composition root owns the binding decision: it resolves the installation's
execution-environment provider through
:func:`farna.composition_root.selection.select_execution_environment_provider`
and asks the core controller to judge the provider's structural capability
manifest/probe. It imports no concrete adapter, so the DB run-creation seam can
call it without making ``farna.core`` transitively import ``farna.adapters``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session, SessionTransaction

from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    select_execution_environment_provider,
)
from farna.core.controller import decide_binding
from farna.core.runtime_provider.execution_environment_capabilities import (
    build_execution_environment_manifest,
    build_execution_environment_probe,
    execution_environment_provider_identity,
)
from farna.execution_environment_capabilities import EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES
from farna.ports import (
    BindingDecision,
    BindingRefusedError,
    UnboundSlotError,
)

_log = logging.getLogger(__name__)

SANDBOX_TEST_REQUIRED_CAPABILITIES: frozenset[str] = EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES

CAPABILITY_BINDING_REFUSED_AUDIT_EVENT = "run.binding_capability_refused"
CAPABILITY_BINDING_REFUSAL_AUDIT_LOG_KEY = "run.binding_capability_refused.audit_append_failed"

#: Bounded row-lock wait for one attempt AFTER the caller transaction has
#: ended (so the caller-held audit-chain lock is already released; this bound
#: only covers unrelated concurrent audit writers).
CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS = 5000
CAPABILITY_BINDING_REFUSAL_AUDIT_MAX_ATTEMPTS = 3
CAPABILITY_BINDING_REFUSAL_AUDIT_RETRY_DELAY_SECONDS = 0.1

_PENDING_AUDITS_KEY = "_farna_pending_capability_refusal_audits"
_DEFERRED_AUDIT_TASKS_KEY = "_farna_deferred_capability_refusal_audit_tasks"
_TRANSACTION_HOOK_KEY = "_farna_capability_refusal_audit_hook_installed"
_AUDIT_FIELD_ORG_ID = "org_id"
_AUDIT_FIELD_PIPELINE_ID = "pipeline_id"


@dataclass(frozen=True)
class _DeferredRefusalAudit:
    """One refusal audit payload waiting for the caller transaction to end."""

    org_id: uuid.UUID
    pipeline_id: uuid.UUID
    payload_json: dict[str, Any]


def defer_capability_binding_refusal_audit(
    session: Any,
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    trigger_type: str,
    error: BindingRefusedError,
) -> None:
    """Queue the named mint-refusal audit event for after the transaction ends.

    The refusal unwinds (and rolls back) the caller's run-creation transaction.
    An earlier write in that same transaction (for example a
    ``guardrail.skipped`` audit event) holds the organisation's
    ``audit_chain_heads`` row lock until the caller commits or rolls back, so a
    fresh-session append attempted while the caller transaction is still open
    blocks on that lock and a bounded wait would drop the event. Instead the
    event is queued on the caller session and emitted from a fresh session
    *after* the caller's outermost transaction ends (the rollback releases the
    lock first). It is never written inside the caller transaction, so the
    rollback cannot remove it.

    Exact semantics:

    * the event is emitted once, after the outermost transaction on *session*
      ends by commit, rollback or close (a nested savepoint exit keeps it
      queued for the root transaction);
    * emission runs in a background task on the running event loop, tracked on
      *that session* (never in a process-global registry), opening a fresh
      session through ``append_background_audit_event``;
    * each attempt has a bounded row-lock wait (5s) and the append is retried up
      to 3 times with linear backoff for unrelated audit-chain contention;
    * a persistent failure or cancellation is logged at ERROR
      (``audit_lost`` / ``audit_cancelled``), never silently swallowed;
    * the typed refusal still propagates whether or not the audit can be
      written, and callers that need the audit persisted before returning can
      await :func:`drain_pending_capability_refusal_audits` with the session
      after the transaction closes.
    """
    payload_json = {
        _AUDIT_FIELD_PIPELINE_ID: str(pipeline_id),
        "attempted_snapshot_id": str(snapshot_id),
        "trigger_type": trigger_type,
        "port": error.decision.port,
        "adapter_identifier": error.adapter_identity,
        "refusal_code": error.code,
        "missing_required_capabilities": list(error.decision.missing_required),
    }
    pending_item = _DeferredRefusalAudit(org_id=org_id, pipeline_id=pipeline_id, payload_json=payload_json)
    sync_session: Session = getattr(session, "sync_session", session)
    pending: list[_DeferredRefusalAudit] = sync_session.info.setdefault(_PENDING_AUDITS_KEY, [])
    pending.append(pending_item)
    _install_transaction_end_hook(sync_session)
    if not sync_session.in_transaction():
        # Defensive: no transaction is open to end, so emit now rather than
        # leaving the payload stranded on the session.
        _flush_deferred_refusal_audits(sync_session)


def _install_transaction_end_hook(sync_session: Session) -> None:
    """Register the transaction-end hook on *sync_session* once."""
    if sync_session.info.get(_TRANSACTION_HOOK_KEY):
        return
    sync_session.info[_TRANSACTION_HOOK_KEY] = True
    event.listen(sync_session, "after_transaction_end", _on_transaction_end)


def _on_transaction_end(session: Session, transaction: SessionTransaction) -> None:
    del transaction
    if session.in_transaction():
        # A nested savepoint ended while the root transaction is still open.
        return
    _flush_deferred_refusal_audits(session)


def _flush_deferred_refusal_audits(sync_session: Session) -> None:
    pending: list[_DeferredRefusalAudit] | None = sync_session.info.pop(_PENDING_AUDITS_KEY, None)
    if not pending:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _log.error(
            "run.binding_capability_refused.audit_no_running_loop",
            extra={"pending_count": len(pending)},
        )
        return
    tasks: list[asyncio.Task[bool]] = sync_session.info.setdefault(_DEFERRED_AUDIT_TASKS_KEY, [])
    for item in pending:
        task = loop.create_task(_emit_deferred_refusal_audit(item))
        tasks.append(task)
        task.add_done_callback(partial(_discard_deferred_audit_task, tasks))


def _discard_deferred_audit_task(tasks: list[asyncio.Task[bool]], task: asyncio.Task[bool]) -> None:
    with contextlib.suppress(ValueError):
        tasks.remove(task)


async def _emit_deferred_refusal_audit(item: _DeferredRefusalAudit) -> bool:
    """Write one deferred refusal audit event in a fresh session.

    Retries bounded-lock-wait failures so transient audit-chain contention does
    not silently lose the event; a final failure logs at ERROR.
    """
    try:
        from farna.core.audit_logger.background import append_background_audit_event
        from farna.db.session import AsyncSessionLocal

        for attempt in range(1, CAPABILITY_BINDING_REFUSAL_AUDIT_MAX_ATTEMPTS + 1):
            recorded = await append_background_audit_event(
                AsyncSessionLocal,
                org_id=item.org_id,
                event_type=CAPABILITY_BINDING_REFUSED_AUDIT_EVENT,
                resource_type="pipeline",
                resource_id=item.pipeline_id,
                actor_source="run_mint",
                payload_json=item.payload_json,
                log_key=CAPABILITY_BINDING_REFUSAL_AUDIT_LOG_KEY,
                lock_timeout_ms=CAPABILITY_BINDING_REFUSAL_AUDIT_LOCK_TIMEOUT_MS,
            )
            if recorded:
                return True
            if attempt < CAPABILITY_BINDING_REFUSAL_AUDIT_MAX_ATTEMPTS:
                await asyncio.sleep(CAPABILITY_BINDING_REFUSAL_AUDIT_RETRY_DELAY_SECONDS * attempt)
    except asyncio.CancelledError:
        _log.error(
            "run.binding_capability_refused.audit_cancelled",
            extra={
                _AUDIT_FIELD_ORG_ID: str(item.org_id),
                _AUDIT_FIELD_PIPELINE_ID: str(item.pipeline_id),
            },
        )
        raise
    except Exception:
        _log.exception(
            "run.binding_capability_refused.audit_emit_failed",
            extra={
                _AUDIT_FIELD_ORG_ID: str(item.org_id),
                _AUDIT_FIELD_PIPELINE_ID: str(item.pipeline_id),
            },
        )
        return False
    _log.error(
        "run.binding_capability_refused.audit_lost",
        extra={
            _AUDIT_FIELD_ORG_ID: str(item.org_id),
            _AUDIT_FIELD_PIPELINE_ID: str(item.pipeline_id),
            "attempts": CAPABILITY_BINDING_REFUSAL_AUDIT_MAX_ATTEMPTS,
        },
    )
    return False


async def drain_pending_capability_refusal_audits(session: Any) -> None:
    """Await every deferred refusal-audit emission owned by *session*.

    Call with the closed session after its transaction has ended when the
    caller must know the audit append has landed before it returns (request/MCP
    session teardown and tests). Tasks are tracked per session, so a caller
    never waits on deferred work queued by an unrelated request or event loop;
    a no-op when this session queued nothing.

    Completed tasks are discarded inline before awaiting so the loop never
    depends on a queued done-callback having run to make progress.
    """
    sync_session: Any = getattr(session, "sync_session", session)
    session_info = getattr(sync_session, "info", None)
    if not isinstance(session_info, dict):
        return
    while True:
        tracked: list[asyncio.Task[bool]] | None = session_info.get(_DEFERRED_AUDIT_TASKS_KEY)
        if not tracked:
            return
        done = [task for task in tracked if task.done()]
        for task in done:
            _discard_deferred_audit_task(tracked, task)
        pending = [task for task in tracked if not task.done()]
        if not pending:
            return
        # shield so a cancelled caller does not cancel an in-flight audit write
        # it can no longer wait for; the task completes on the loop.
        await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)


def require_execution_environment_binding(
    provider: Any,
    *,
    required_capabilities: Iterable[str] = SANDBOX_TEST_REQUIRED_CAPABILITIES,
    optional_capabilities: Iterable[str] = (),
) -> BindingDecision:
    """Return the eligible decision or raise a named refusal error.

    The adapter-free twin of
    :func:`farna.composition_root.execution_environment.require_execution_environment_binding`:
    it derives the same structural manifest/probe view of *provider* and judges
    it through the core controller.
    """
    identity = execution_environment_provider_identity(provider)
    manifest = build_execution_environment_manifest(provider, adapter_identity=identity)
    probe = build_execution_environment_probe(provider, manifest=manifest)
    decision = decide_binding(
        manifest,
        probe,
        required_capabilities=required_capabilities,
        optional_capabilities=optional_capabilities,
    )
    if not decision.eligible:
        raise BindingRefusedError(decision, adapter_identity=identity)
    return decision


def resolve_provider_hub(hub: Any | None) -> Any:
    """Return *hub*, building a fresh one when absent; fail closed on build failure.

    A hub build failure means the installation genuinely has no
    execution-environment provider available, so it is surfaced as the same
    :class:`UnboundSlotError` naming the unbound required slot and
    requirement (with the build error as the cause), never an opaque error.
    """
    if hub is not None:
        return hub
    from farna.core.runtime_provider import build_hub

    try:
        return build_hub()
    except Exception as exc:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"execution-environment provider hub could not be built: {exc}",
        ) from exc


def validate_installation_bindings(
    profile: Any | None,
    *,
    hub: Any | None = None,
) -> BindingDecision:
    """Select and validate the installation's execution-environment binding.

    A profile-less pipeline/snapshot (``profile is None``) resolves the
    default execution-environment route through the hub's registered ``e2b``
    provider; when no default-route provider is available, or the hub cannot
    be built, the installation fails closed with
    :class:`UnboundSlotError` naming the slot and requirement.
    """
    from farna.core.runtime_provider import ProviderNotConfiguredError

    resolved_hub = resolve_provider_hub(hub)
    provider = select_execution_environment_provider(
        profile,
        hub=resolved_hub,
        unbound_error_types=(ProviderNotConfiguredError,),
    )
    return require_execution_environment_binding(provider)


async def validate_snapshot_installation_bindings(
    session: Any,
    snapshot: Any,
    *,
    hub: Any | None = None,
) -> BindingDecision:
    """Validate the frozen snapshot's bound installation slot at run-creation mint."""
    from farna.db.crud.environment_profile import get_environment_profile

    raw_profile_id = getattr(snapshot, "environment_profile_id", None)
    if raw_profile_id is None:
        return validate_installation_bindings(None, hub=hub)
    if not isinstance(raw_profile_id, uuid.UUID):
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"bound environment profile id {raw_profile_id!r} is not a valid profile UUID",
        )
    profile = await get_environment_profile(session, raw_profile_id)
    if profile is None:
        raise UnboundSlotError(
            EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
            cause=f"bound environment profile {raw_profile_id} was not found",
        )
    return validate_installation_bindings(profile, hub=hub)


__all__ = [
    "CAPABILITY_BINDING_REFUSED_AUDIT_EVENT",
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "defer_capability_binding_refusal_audit",
    "drain_pending_capability_refusal_audits",
    "require_execution_environment_binding",
    "validate_installation_bindings",
    "validate_snapshot_installation_bindings",
]
