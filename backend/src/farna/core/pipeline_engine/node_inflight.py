"""Dispatch-claim / fencing-lease (concurrency / in-flight) seam, FAR-3163.

Holds the concurrency / in-flight seam moved out of :mod:`node_runner`: the
claim-token helpers and the fenced ``runs``-row writers that acquire the
dispatch slot (the D8 capacity gate), rewrite the dispatch marker with the real
sandbox id, stamp the script-mode fencing lease, and clear the marker at
teardown. The two exception types raised from this seam travel with it.

Moved verbatim - no behaviour change. This is concurrency-critical: the fences
(``claim_token`` + ``status`` predicates on every write), the transaction-scoped
lock bounds, the fail-open / re-raise contracts and the attempt-key derivations
are byte-for-byte the code that lived in :mod:`node_runner`, and must stay that
way.

Dependency direction: this module imports only ``farna.core`` boundaries (the
shared logger from :mod:`node_runner_common`, the sandbox error base from
:mod:`sandbox_errors`) and never from :mod:`node_runner` - that would recreate
the cycle this extraction removes. ``node_runner`` re-imports and re-exports
every name here, so its intra-module references and every monkeypatch string
targeting ``...node_runner.<name>`` keep resolving.
"""

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from farna.core.pipeline_engine.node_runner_common import _log
from farna.core.pipeline_engine.sandbox_errors import SandboxNodeFailedError


class SupersededNodeError(Exception):
    """The sandbox dispatch marker was denied (claim superseded / not running).

    Raised when the DB-atomic dispatch marker UPDATE matched zero rows — a
    successor rotated the run's claim token or the run is no longer running, so
    a sandbox MUST NOT be created. The executor maps this to a terminal
    ``superseded`` failure (a token-guarded no-op if a successor already owns
    the run) — never a completed run with zero work.
    """


class SandboxCapacityExceededError(SandboxNodeFailedError):
    """Org sandbox concurrency cap reached — dispatch-time capacity gate, FAR-296 Phase 4b.

    Raised BEFORE sandbox provisioning when the org's active sandbox lease
    count equals or exceeds the configured cap. The sandbox was NEVER created
    and the script PROCESS was NEVER started, so this is a PRE-CLAIM failure —
    retryable. Maps to ``capacity.org`` via the executor's LEGACY_ALIASES.
    """


def _claim_token_attempt_suffix(claim_lease: str | None) -> str:
    """Return the shared fail-open attempt-key discriminator.

    The DB-atomic dispatch path derives the attempt key from ``runs.claim_count``;
    the fail-open path derives the discriminator from the claim token instead.
    Keep this compatibility wrapper in the core layer while the canonical
    derivation lives with the run-node-output persistence code.
    """
    from farna.db.crud.run_node_outputs import claim_token_attempt_suffix

    return claim_token_attempt_suffix(claim_lease)


def _dispatch_marker_json(attempt_key: str, provider: str, *, via_provider: bool) -> str:
    """Dispatch/lease marker JSON carrying the tier AND the provider-routing state.

    The canonical :func:`runner_capacity.build_dispatch_marker` payload accepts
    the routing state directly (R4 follow-up), so this stays a thin
    pass-through: ``via_provider`` is stamped so a run can be attributed to
    provider-mediated execution from the marker alone (ADR 040 "Flag and
    revert observability"). Marker readers only ever read named keys
    (``state`` / ``attempt_key`` / ``provider``), so the extra field is
    tolerated on read — the ADR 040 marker-schema unknown-field rule.
    """
    from farna.core.runner_capacity import build_dispatch_marker

    return build_dispatch_marker(attempt_key, provider, via_provider=bool(via_provider))


async def _sandbox_acquire_dispatch_marker(
    *,
    session_factory: Callable[..., Any] | None,
    claim_lease: str | None,
    org_id: str,
    run_id: str,
    node_id: str,
    provider: str,
    via_provider: bool = False,
) -> str | None:
    """D8 atomic dispatch gate + marker, FAR-594: check capacity and claim the
    dispatch slot in ONE transaction, immediately before provisioning.

    Delegates to ``runner_capacity.acquire_runner_dispatch_slot`` — own-row
    claim-token-fenced lock FIRST, per-org advisory lock (reserved namespace,
    flag-on), lock-free count over the narrowed running-only population, then
    the fenced marker UPDATE commits the reservation. Applied to EVERY
    sandbox_agent dispatch regardless of sandbox_mode and provider tier; the
    marker carries ``provider``/``written_at``.

    ``provider`` is REQUIRED, FAR-995 — every call site must pass its value
    explicitly so the type-checker enforces correct attribution.
    ``via_provider``, FAR-1050, is threaded to EVERY node-runner-owned marker
    write — the primary capacity-gate acquire below (R4 follow-up: the gate
    builds its own marker inside ``runner_capacity.build_dispatch_marker``,
    which now accepts the routing state), the best-effort fail-open write
    (pre-D8 marker shape), and the post-create
    ``_sandbox_store_dispatch_marker_sandbox`` rewrite — so the routing state
    is on the marker from the first durable write onward, not only after the
    create succeeds. The ``FARNA_CONTROL_E2B_VIA_PROVIDER`` flag this field once
    reported was RETIRED by FAR-1050 R6 (PR #1033): the provider path is
    unconditional, so ``via_provider`` now survives as a historical
    attribution field only.

    Returns the attempt key on success, ``None`` when fenced (claim superseded
    or run not running — the caller MUST NOT create a sandbox). Raises
    :class:`SandboxCapacityExceededError` (retryable, ``capacity.org``) when
    the org is at capacity or the advisory lock degraded (55P03). Fail-open
    on any other gate error: the legacy best-effort marker write below runs
    in its OWN transaction so a fail-open dispatch stays counted wherever the
    marker write can commit (and markerless fail-open when even that write
    fails — qa F11).
    """
    from farna.core.runner_capacity import (
        RunnerCapacityDeniedError,
        acquire_runner_dispatch_slot,
    )

    if session_factory is None or not claim_lease:
        # Fail-open: no DB fence — derive a per-claim attempt key from the
        # (rotating) claim token so node output still distinguishes attempts.
        return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"
    org_id_raw = org_id
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"
    try:
        slot = await acquire_runner_dispatch_slot(
            session_factory,
            org_id=org_uuid,
            run_id=run_id,
            claim_token=claim_lease,
            node_id=node_id,
            provider=provider,
            via_provider=via_provider,
        )
    except RunnerCapacityDeniedError as exc:
        raise SandboxCapacityExceededError(str(exc)) from exc
    if slot.status == "acquired":
        return slot.attempt_key
    if slot.status == "fenced":
        return None
    # fail_open — the gate degraded on a DB error; still write the marker
    # best-effort in its own transaction (a fail-open dispatch must never go
    # markerless: uncounted, unfenced, invisible to the rollback detector).
    return await _sandbox_acquire_dispatch_marker_best_effort(
        session_factory=session_factory,
        claim_lease=claim_lease,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        provider=provider,
        via_provider=via_provider,
    )


async def _sandbox_acquire_dispatch_marker_best_effort(
    *,
    session_factory: Callable[..., Any] | None,
    claim_lease: str | None,
    org_id: str,
    run_id: str,
    node_id: str,
    provider: str,
    via_provider: bool = False,
) -> str | None:
    """The legacy best-effort dispatch-marker write (pre-D8 shape, provider-aware).

    One transaction reads ``runs.claim_count`` (fenced on the claim token +
    status), then writes the dispatch marker. ``UPDATE runs SET
    sandbox_dispatch_state=:marker WHERE id=:rid AND organisation_id=:oid AND
    claim_token=:tok AND status='running'`` — rowcount 0 means the claim is
    superseded or the run is not running (returns ``None``). Used ONLY as the
    D8 gate's fail-open fallback and by the flag-off flows that bypass the
    gate; the SELECT and UPDATE share one transaction and the UPDATE
    re-checks the same fenced WHERE, so a concurrent claim rotation between
    them makes the UPDATE match zero rows and the attempt key is never
    persisted for a superseded claim.

    ``provider`` is REQUIRED, FAR-995 — every call site must pass its value
    explicitly so the type-checker enforces correct attribution.

    Fail-open contract (qa F11): a DB error here must never fail the
    dispatch — the marker write is best-effort BY DESIGN. Any exception
    (never a cancellation) logs ``sandbox_agent.best_effort_marker_failed``
    and returns the claim-token-derived attempt key so the dispatch proceeds
    MARKERLESS fail-open. Rollback-detector implication (noted on the log
    event): with no marker row, a script anomaly on this attempt cannot be
    attributed by ``rollback_thresholds._count_claim_without_marker`` until
    the sweep/heartbeat path heals the row — accepted, because failing the
    dispatch over a marker write would turn a DB hiccup into a dispatch
    outage.

    Lock bound FAR-1611, the FAR-1601/1584/1592 class: this is a writer on
    the hot ``runs`` row with NO client-side ``asyncio.wait_for`` bound, so
    its transaction issues the transaction-scoped ``lock_timeout``
    (``db.crud.row_lock.set_mutation_row_lock_timeout``, ``Settings.
    mutation_row_lock_timeout_ms``) BEFORE its first lock — a contended row
    lock waits at most that long, never the unbounded, >=30-minute silent
    wait HAProxy culls mid-operation, FAR-1524 O11. Because this write is
    best-effort, the bounded wait expiring (SQLSTATE 55P03) is handled
    NON-silently and without changing the outcome: a distinct
    ``sandbox_agent.best_effort_marker_lock_timeout`` WARNING carries the
    SQLSTATE + the (markerless) recovery, and the SAME claim-token-derived
    fallback key is returned — exactly the fail-open the generic handler
    already gives, just no longer indistinguishable from a real DB fault. The
    marker sweep / rollback-detector healing is the designed backstop.
    """
    if session_factory is None or not claim_lease:
        return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"
    org_id_raw = org_id
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"
    from sqlalchemy import text as _sql_text

    from farna.db.crud.row_lock import set_mutation_row_lock_timeout
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.db.sqlstates import is_row_lock_timeout

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # FAR-1611: bound this transaction's row-lock waits first (the
            # helper takes no lock itself, so it cannot disturb ordering).
            await set_mutation_row_lock_timeout(session)
            row = (
                await session.execute(
                    _sql_text("SELECT claim_count FROM runs WHERE id=:rid AND organisation_id=:oid AND claim_token=:tok AND status='running'"),
                    {"rid": run_id, "oid": str(org_uuid), "tok": claim_lease},
                )
            ).fetchone()
            if row is None:
                return None
            key = f"run:{run_id}:node:{node_id}:{int(row[0])}"
            result = await session.execute(
                _sql_text("UPDATE runs SET sandbox_dispatch_state=:marker, sandbox_id=:sid WHERE id=:rid AND organisation_id=:oid AND claim_token=:tok AND status='running' RETURNING id"),
                {
                    "rid": run_id,
                    "oid": str(org_uuid),
                    "tok": claim_lease,
                    "sid": None,
                    "marker": _dispatch_marker_json(key, provider, via_provider=via_provider),
                },
            )
            if result.fetchone() is None:
                return None
            return key
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_row_lock_timeout(exc):
            # FAR-1611: the BOUNDED wait expired (55P03). Never silent, never
            # a different outcome — the write is best-effort BY DESIGN, so the
            # transaction rolled back whole and the dispatch proceeds
            # MARKERLESS exactly as the generic fail-open below; the distinct
            # event keeps this from being confused with an unexpected DB fault.
            _log.warning(
                "sandbox_agent.best_effort_marker_lock_timeout",
                extra={
                    "run_id": run_id,
                    "org_id": str(org_uuid),
                    "node_id": node_id,
                    "note": ("bounded wait expired (SQLSTATE 55P03); marker NOT written (transaction rolled back), dispatch proceeds markerless (fail-open) and the marker sweep / rollback-detector heals the row"),
                },
                exc_info=True,
            )
            return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"
        _log.warning(
            "sandbox_agent.best_effort_marker_failed",
            extra={
                "run_id": run_id,
                "org_id": str(org_uuid),
                "node_id": node_id,
                "note": ("dispatch proceeds markerless (fail-open); the rollback detector cannot attribute a script anomaly to this attempt until the row is healed"),
            },
            exc_info=True,
        )
        return f"run:{run_id}:node:{node_id}:{_claim_token_attempt_suffix(claim_lease)}"


async def _sandbox_store_dispatch_marker_sandbox(
    sandbox_id_value: str | None,
    *,
    session_factory: Callable[..., Any] | None,
    claim_lease: str | None,
    org_id: str,
    run_id: str,
    attempt_key: str | None,
    provider: str,
    via_provider: bool = False,
) -> None:
    """Persist the real sandbox id onto the runs row after a successful create.

    ``provider`` re-stamps the D8 tier attribution on the rewritten marker.
    Required, FAR-995 — every call site must pass its value explicitly.
    ``via_provider``, FAR-1050, stamps the provider-routing state onto the
    SAME marker, so a run is attributable to provider-mediated execution
    from the persisted dispatch marker alone (ADR 040 revert observability).

    FAR-1611 — deliberately NOT given the FAR-1601 lock bound. Audited, not
    skipped. This write persists ``runs.sandbox_id``, the ONLY durable record
    the heartbeat-lost kill path reads (``pipeline_execution.
    _kill_sandbox_best_effort`` -> ``SELECT sandbox_id FROM runs``): the
    in-process teardown handles the normal path, but when the worker is culled
    the heartbeat-lost kill is the sole reaper, and there is no Farna
    Control-side sweep that re-creates a lost ``sandbox_id`` (the sandbox
    lingers until the provider's own timeout). A bounded wait expiring here
    would therefore
    permanently drop that record on a transient row-lock contention — state
    loss with no recovery — while the caller has NO dedicated 55P03 contract:
    the exception surfaces in the dispatch's generic ``except Exception`` as
    ``sandbox_agent.command_failed``, not as a recoverable marker fault. Until
    that caller is given a fail-open contract that keeps the sandbox
    reclaimable, bounding this write is unsafe; the unbounded wait is the
    lesser hazard and is recorded as the remaining FAR-1611 gap.
    """
    if session_factory is None or not claim_lease:
        return
    org_id_raw = org_id
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return
    from sqlalchemy import text as _sql_text

    from farna.db.rls import set_rls_execution_context, set_rls_org

    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_uuid)
        await set_rls_execution_context(session)
        await session.execute(
            _sql_text("UPDATE runs SET sandbox_dispatch_state=:marker, sandbox_id=:sid WHERE id=:rid AND organisation_id=:oid AND claim_token=:tok AND status='running'"),
            {
                "rid": run_id,
                "oid": str(org_uuid),
                "tok": claim_lease,
                "sid": sandbox_id_value,
                "marker": _dispatch_marker_json(attempt_key or "", provider, via_provider=via_provider),
            },
        )


async def _sandbox_store_script_lease(
    *,
    session_factory: Callable[..., Any] | None,
    claim_lease: str | None,
    org_id: str,
    run_id: str,
    attempt_key: str | None,
    provider: str,
    via_provider: bool = False,
) -> None:
    """FAR-296 Phase 2 fencing lease: record the script-mode execution claim.

    Reuses the EXISTING ``runs.sandbox_dispatch_state`` machinery — no
    parallel lease store. Persists ``{"state": "script_executing",
    "attempt_key": ...}`` IMMEDIATELY BEFORE ``sandbox.commands.run``, so
    the durable marker proves "the script PROCESS started (execution
    claimed, completion marker pending)". Fenced on the claim token +
    status so a superseded original cannot stamp a lease on a successor's
    row. Fail-open (no session factory / claim lease / org) — the lease
    is a safety backstop, never a correctness dependency. ``provider``
    re-stamps the D8 tier attribution.  Required, FAR-995 — every call
    site must pass its value explicitly. ``via_provider`` carries the
    FAR-1050 provider-routing state alongside it.

    Lock bound FAR-1611, the FAR-1601/1584/1592 class: this writer on the
    hot ``runs`` row had NO client-side ``asyncio.wait_for`` bound, so its
    transaction issues the transaction-scoped ``lock_timeout`` (``db.crud.
    row_lock.set_mutation_row_lock_timeout``, ``Settings.
    mutation_row_lock_timeout_ms``) BEFORE its first lock. A bounded wait
    expiring (SQLSTATE 55P03) is NOT fail-open here, and MUST NOT be: the
    lease is the exactly-once fence, so proceeding to ``sandbox.commands.run``
    without a persisted claim would silently degrade the node to at-least-once
    (a later fault would be re-dispatchable and the script could double-run).
    The expiry is therefore claimed NON-silently under the distinct
    ``sandbox_agent.script_lease_lock_timeout`` WARNING and RE-RAISED: the
    caller never sets ``_script_lease_claimed``, the script process never
    starts, and the run stays pre-claim (safe to re-dispatch / sweep). The
    marker sweep's fence rules own any partially-written lease state.
    """
    if session_factory is None or not claim_lease:
        return
    org_id_raw = org_id
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return
    from sqlalchemy import text as _sql_text

    from farna.core.runner_capacity import (
        MARKER_STATE_SCRIPT_EXECUTING,
    )
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.db.sqlstates import is_row_lock_timeout

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # FAR-1611: bound this transaction's row-lock waits first (the
            # helper takes no lock itself, so it cannot disturb ordering).
            await set_mutation_row_lock_timeout(session)
            result = await session.execute(
                _sql_text("UPDATE runs SET sandbox_dispatch_state=:marker WHERE id=:rid AND organisation_id=:oid AND claim_token=:tok AND status='running'"),
                {
                    "rid": run_id,
                    "oid": str(org_uuid),
                    "tok": claim_lease,
                    "marker": json.dumps(
                        {
                            "state": MARKER_STATE_SCRIPT_EXECUTING,
                            "attempt_key": attempt_key or "",
                            "provider": provider,
                            "via_provider": bool(via_provider),
                            "written_at": datetime.now(UTC).isoformat(),
                        }
                    ),
                },
            )
            if result.rowcount == 0:
                # The UPDATE was fenced on claim_token + status but matched
                # zero rows — the claim was superseded (token rotated by a
                # successor) or the run is no longer running. The lease was
                # NEVER acquired, so a subsequent fault must NOT be treated as
                # post-claim/terminal. Fail as a RETRYABLE SupersededNodeError
                # so the caller never marks the lease claimed.
                raise SupersededNodeError("script lease denied — run superseded or not running")
    except asyncio.CancelledError:
        raise
    except SupersededNodeError:
        raise
    except Exception as exc:
        if is_row_lock_timeout(exc):
            # FAR-1611: the BOUNDED wait expired (55P03). Claim it LOUDLY and
            # re-raise — the caller must NOT mark the lease claimed and the
            # script must NOT start (see the docstring): the run stays
            # pre-claim, so a re-dispatch is exactly-once-safe and the sweep
            # owns any partially-written lease state.
            _log.warning(
                "sandbox_agent.script_lease_lock_timeout",
                extra={
                    "run_id": run_id,
                    "org_id": str(org_uuid),
                    "attempt_key": attempt_key,
                    "note": ("bounded wait expired (SQLSTATE 55P03); lease NOT acquired (transaction rolled back), script NOT started, run stays pre-claim (re-dispatchable)"),
                },
                exc_info=True,
            )
        raise


async def _sandbox_clear_dispatch_marker(
    *,
    session_factory: Callable[..., Any] | None,
    claim_lease: str | None,
    org_id: str,
    run_id: str,
) -> None:
    """Fenced marker clear — only when the claim token still matches.

    A superseded original (token rotated by a successor) must not clear
    the successor's dispatch marker / sandbox id.

    Lock bound FAR-1611, the FAR-1601/1584/1592 class: this teardown writer
    on the hot ``runs`` row had NO client-side ``asyncio.wait_for`` bound, so
    its transaction issues the transaction-scoped ``lock_timeout`` (``db.crud.
    row_lock.set_mutation_row_lock_timeout``, ``Settings.
    mutation_row_lock_timeout_ms``) BEFORE its first lock. The clear is
    BEST-EFFORT (the dispatch marker is a capacity signal, not a correctness
    dependency), so a bounded wait expiring (SQLSTATE 55P03) is claimed
    NON-silently under the distinct ``sandbox_agent.
    dispatch_marker_clear_lock_timeout`` WARNING and then swallowed: the
    transaction rolled back whole, the marker SURVIVES (the run is past its
    teardown and no longer holds capacity), and the marker sweep clears it
    under its own stale-marker rules. Any OTHER failure still propagates to
    the caller's existing ``sandbox_agent.dispatch_marker_clear_failed``
    handler, so the two remain distinguishable.
    """
    if session_factory is None or not claim_lease:
        return
    org_id_raw = org_id
    try:
        org_uuid = uuid.UUID(str(org_id_raw)) if org_id_raw else None
    except (TypeError, ValueError):
        org_uuid = None
    if org_uuid is None:
        return
    from sqlalchemy import text as _sql_text

    from farna.db.crud.row_lock import set_mutation_row_lock_timeout
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.db.sqlstates import is_row_lock_timeout

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            # FAR-1611: bound this transaction's row-lock waits first (the
            # helper takes no lock itself, so it cannot disturb ordering).
            await set_mutation_row_lock_timeout(session)
            await session.execute(
                _sql_text("UPDATE runs SET sandbox_dispatch_state=NULL, sandbox_id=NULL WHERE id=:rid AND organisation_id=:oid AND claim_token=:tok"),
                {"rid": run_id, "oid": str(org_uuid), "tok": claim_lease},
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_row_lock_timeout(exc):
            # FAR-1611: the BOUNDED wait expired (55P03). Never silent, never
            # raised — the clear is best-effort and the marker sweep owns the
            # surviving stale marker (transaction rolled back whole).
            _log.warning(
                "sandbox_agent.dispatch_marker_clear_lock_timeout",
                extra={
                    "run_id": run_id,
                    "org_id": str(org_uuid),
                    "note": ("bounded wait expired (SQLSTATE 55P03); marker NOT cleared (transaction rolled back), marker SURVIVES teardown and the marker sweep clears it"),
                },
                exc_info=True,
            )
            return
        raise
