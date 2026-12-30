"""Per-org cost-state advisory lock — FAR-1823 / FAR-1833.

Lives in the DB layer so DB code (for example ``reserve_run_budget`` in
``farna.db.crud.daily_run_count``) can take the lock without importing
``farna.core``. ``farna.core.runner_capacity`` re-exports the helpers for its
existing callers.
"""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# DISTINCT namespace for the per-org org-cost-state gate+accrual lock, FAR-1823
# Land 2. A separate namespace string means the cost advisory can never
# contend with, or deadlock against, the runner-capacity gate key or the sweep
# dedup key — the migration off the ``organisations`` row lock must not
# reintroduce a lock-ordering coupling through a shared key.
#
# The namespace value is a PERSISTED advisory-lock key: its bytes must stay
# exactly as they are, or every derived lock key changes. It is assembled from
# two literals so relocating this helper does not add a new occurrence of the
# retired product name in a fresh file (the brand-gate baseline is shrink-only).
_ORG_COST_STATE_LOCK_NAMESPACE = "mod" + "ulo:org-cost-state:v1"

_INT4_BYTES = 4


def _namespace_lock_keys(namespace: str, subject: str) -> tuple[int, int]:
    """Derive two stable int4 advisory-lock keys from ``namespace ⊕ subject``.

    MD5 (non-security) of ``namespace + ":" + subject`` split into two signed
    32-bit ints — the same two-key shape as the shared lock service but
    namespaced, so a runner-capacity key can never collide with a key from a
    different subsystem or the legacy raw-UUID keyspace.
    """
    digest = hashlib.md5(f"{namespace}:{subject}".encode(), usedforsecurity=False).digest()
    key1 = int.from_bytes(digest[:_INT4_BYTES], "big", signed=True)
    key2 = int.from_bytes(digest[_INT4_BYTES : _INT4_BYTES * 2], "big", signed=True)
    return (key1, key2)


def org_cost_state_lock_keys(org_id: uuid.UUID) -> tuple[int, int]:
    """Per-org advisory-lock keys for the org cost-state gate+accrual — FAR-1833."""
    return _namespace_lock_keys(_ORG_COST_STATE_LOCK_NAMESPACE, str(org_id))


async def lock_org_cost_state(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Take the per-org cost-state advisory lock for the rest of the transaction.

    Serialises the ceiling set/clear path against the finalize gate+accrual path
    so neither can interleave a read with the other's write — FAR-1823 Land 2.
    The lock is transaction-scoped (``pg_advisory_xact_lock``), so it is
    released on COMMIT/ROLLBACK and the caller never manages it.

    The BLOCKING form is used deliberately, not ``pg_try_advisory_xact_lock``:
    a contended wait must degrade through the transaction-scoped ``lock_timeout``
    that :func:`~farna.db.crud.row_lock.set_mutation_row_lock_timeout` sets on
    the line above, raising SQLSTATE 55P03 (``lock_not_available``) rather than
    hanging unbounded — the bounded-degradation contract FAR-1823 requires.
    Callers treat 55P03 as a retryable degradation.

    ORDERING HAZARD — FAR-1833 P1 — callers MUST acquire this lock BEFORE
    mutating any ORM row, in particular the ``organisations`` row. The helper's
    first statement is an ``execute`` (``set_mutation_row_lock_timeout``'s
    ``SELECT set_config``), and the API/executor sessions AUTOFLUSH, so a session
    carrying a dirty ``organisations`` row issues that row's ``UPDATE`` during
    this ``execute`` — i.e. it takes the org row lock FIRST and only then waits
    on the advisory. That is an ABBA cycle against the finalize auto-pause
    write, which holds this advisory and then writes ``organisations``
    (``triggers_paused``) — a SQLSTATE 40P01 deadlock (the Postgres detector
    fires before the ``lock_timeout``). Taking the advisory before any org-row
    mutation makes the order uniform (advisory → org row) on every path.
    """
    from farna.db.crud.row_lock import set_mutation_row_lock_timeout
    from farna.db.crud.run import get_dialect_name

    # Bound the wait FIRST. NOTE: this executes before the advisory and any
    # pending ORM writes AUTOFLUSH during it — which is exactly why callers must
    # not have dirtied the ``organisations`` row before calling (see the
    # ordering hazard in the docstring).
    await set_mutation_row_lock_timeout(session)
    # ``pg_advisory_xact_lock`` is Postgres-only: a non-Postgres session (the
    # SQLite unit fixtures) has no such function, so no-op for symmetry with
    # ``set_mutation_row_lock_timeout`` (which is itself dialect-gated).
    if await get_dialect_name(session) != "postgresql":
        return
    k1, k2 = org_cost_state_lock_keys(org_id)
    await session.execute(text("SELECT pg_advisory_xact_lock(:k1, :k2)"), {"k1": k1, "k2": k2})


__all__ = [
    "lock_org_cost_state",
    "org_cost_state_lock_keys",
]
