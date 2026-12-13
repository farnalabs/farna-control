"""Immediate dispatcher reconcile on takeover; see FAR-3149.

A run left ``pending`` with no SAQ job — the row shape the FAR-1627 worker
shutdown handback writes (``worker_handoff._HANDBACK_RESET_SQL``), and every
capacity-deferred admission — is recovered ONLY by the ``dispatcher_reconcile``
system cron. On a deploy that cron tick *is* the takeover latency: the next
release can be healthy and idle while a handed-back run waits up to one full
60s cadence (plus the tick itself) before it is re-enqueued.

This module nudges the SAME reconcile immediately at the two moments a rollout
can leave such a run behind:

* a ``runs`` worker starting (a takeover from a previous worker that died
  without handing back, or any worker restart), and
* the deploy drain being released (the point a rollout declares itself done —
  the moment after which the drain-gated admission freeze no longer holds the
  rollout).

The nudge deliberately re-implements NOTHING of the reconcile. It enqueues the
existing ``dispatcher_reconcile`` job onto the system queue, so every recovery
gate the sweep applies (the FAR-2076 retry budget, capacity admission, the HITL
decision payload, the node-started belt) is applied exactly as on a cron tick.
:func:`farna.core.cron_helpers.dispatcher_reconcile` takes a single-flight
Redis lock, so a nudge can never interleave with a cron tick.

Best-effort by design: a nudge that cannot be enqueued is logged and dropped.
The cron remains the correctness backstop, so the nudge only ever makes the
recovery prompt — it is never a dependency of a run being recovered.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from redis.asyncio import Redis as AsyncRedis
from saq.queue.redis import RedisQueue

from farna.core.dispatch import _apply_queued_ttl
from farna.settings import get_settings

_log = logging.getLogger(__name__)

#: The registered name of the system worker's reconcile job. ``_system_functions``
#: registers each callable under its ``__qualname__`` (``saq/worker.py``
#: ``schedule``/``__init__``), and the cron uses the same name — this string must
#: therefore equal ``saq_worker.dispatcher_reconcile.__qualname__``. Pinned by
#: ``tests/unit/core/test_takeover_redispatch.py`` against the real worker
#: settings, so a rename cannot silently enqueue a job no worker serves.
DISPATCHER_RECONCILE_FUNCTION = "dispatcher_reconcile"

#: Dedupe bucket for the nudge job key. A bucket (rather than one fixed key)
#: bounds the coalescing window to this many seconds: a burst of worker starts
#: collapses into one nudge, while a later takeover moment (e.g. the drain
#: release AFTER a new worker started) is never suppressed by an earlier nudge.
NUDGE_BUCKET_SECONDS = 15

#: Job knobs mirror the cron's own ``CronJob`` (``saq_worker._system_cron_jobs``):
#: timeout=120, heartbeat=30, retries=3, ttl=300. Kept in lockstep by
#: ``tests/unit/core/test_takeover_redispatch.py``.
NUDGE_JOB_TIMEOUT_SECONDS = 120
NUDGE_JOB_HEARTBEAT_SECONDS = 30
NUDGE_JOB_RETRIES = 3
NUDGE_JOB_TTL_SECONDS = 300

#: Bounded Redis client for the single enqueue (the nudge is a rare event; it
#: must never hold a slot in the worker's shared pool).
_NUDGE_REDIS_SOCKET_TIMEOUT_SECONDS = 5
_NUDGE_REDIS_POOL_SIZE = 2


def system_queue_name(runs_queue: str | None = None) -> str:
    """The system worker's queue name — single source for every call site.

    Matches ``health._configured_queues`` (``runs_queue.replace("runs",
    "system")``) so the readiness gate checks the queue the worker actually
    listens on. Falls back to ``"system"`` for a runs queue name without
    ``"runs"`` (a custom deployment name).

    *runs_queue* is an explicit override (``saq_worker`` passes its own
    settings read so the worker's settings seam stays the one source); omitted,
    it is read here.
    """
    resolved = runs_queue if runs_queue is not None else get_settings().saq_runs_queue
    return resolved.replace("runs", "system") if "runs" in resolved else "system"


def _nudge_key(now_seconds: float | None = None) -> str:
    bucket = int((now_seconds if now_seconds is not None else time.time()) // NUDGE_BUCKET_SECONDS)
    return f"nudge:dispatcher_reconcile:{bucket}"


async def nudge_dispatcher_reconcile(*, source: str) -> str | None:
    """Enqueue one immediate ``dispatcher_reconcile`` run on the system queue.

    Returns the SAQ job id, or ``None`` when the enqueue was deduped (a nudge
    already went out in this bucket) or failed. NEVER raises: the cron is the
    correctness backstop, so a nudge failure is a lost promptness improvement,
    never a lost run — mirroring ``worker_handoff``'s posture.
    """
    redis_client: AsyncRedis | None = None
    try:
        settings = get_settings()
        redis_client = AsyncRedis.from_url(
            settings.redis_url,
            socket_connect_timeout=_NUDGE_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=_NUDGE_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_keepalive=True,
            max_connections=_NUDGE_REDIS_POOL_SIZE,
        )
        queue = RedisQueue(redis_client, name=system_queue_name())
        key = _nudge_key()
        job: Any = await queue.enqueue(
            DISPATCHER_RECONCILE_FUNCTION,
            key=key,
            timeout=NUDGE_JOB_TIMEOUT_SECONDS,
            heartbeat=NUDGE_JOB_HEARTBEAT_SECONDS,
            retries=NUDGE_JOB_RETRIES,
            ttl=NUDGE_JOB_TTL_SECONDS,
        )
        if job is None:
            _log.info("takeover.nudge coalesced source=%s key=%s", source, key)
            return None
        # FAR-2002: a shed nudge hash is RECOVERABLE (the cron re-runs the
        # reconcile every 60s), so the status-gated queued TTL is safe here.
        await _apply_queued_ttl(redis_client, job.id)
        _log.info("takeover.nudge enqueued source=%s job=%s key=%s", source, job.id, key)
        return str(job.id)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "takeover.nudge failed (best-effort; the dispatcher_reconcile cron remains the backstop) source=%s",
            source,
            exc_info=True,
        )
        return None
    finally:
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                _log.debug("takeover.nudge redis close failed", exc_info=True)
