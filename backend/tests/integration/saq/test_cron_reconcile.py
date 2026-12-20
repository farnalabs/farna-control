"""Integration test: stale SAQ unique-cron registrations are reconciled on startup.

Reproduces FAR-356 — a unique cron's persisted Redis registration
(``cron:<qualname>`` in the job hash, ``incomplete`` zset, and ``queued`` list)
survives a worker restart and silently locks the cron at its OLD schedule when
the expression changes in code after first registration. ``reconcile_cron_registrations``
runs once at system-worker startup and atomically replaces each unique cron's stale
registration with one for the CURRENT expression (and leaves active, queued, due and
retry registrations alone).

Uses the real RedisContainer + migrated Postgres from ``conftest.py``
(``saq_settings_env`` / ``saq_redis_url``).
"""

from __future__ import annotations

import json
import time

import pytest
import redis.asyncio as aioredis
from saq import CronJob, Job, Status
from saq.queue.redis import RedisQueue

import farna.core.saq_worker as sw
from farna.core.saq_worker import reconcile_cron_registrations

pytestmark = pytest.mark.integration


async def my_dummy_cron(*_a: object, **_k: object) -> None:  # pragma: no cover - test fixture
    return None


async def my_active_cron(*_a: object, **_k: object) -> None:  # pragma: no cover - test fixture
    return None


async def my_queued_cron(*_a: object, **_k: object) -> None:  # pragma: no cover - test fixture
    return None


async def my_due_cron(*_a: object, **_k: object) -> None:  # pragma: no cover - test fixture
    return None


async def my_retry_cron(*_a: object, **_k: object) -> None:  # pragma: no cover - test fixture
    return None


class TestReconcileCronRegistrations:
    async def test_stale_unique_cron_cleared_and_non_unique_untouched(self, saq_settings_env: str, saq_redis_url: str) -> None:
        redis_client = aioredis.from_url(saq_redis_url, socket_connect_timeout=10)
        try:
            q = RedisQueue(redis_client, name="system")

            # --- seed a STALE unique-cron registration (scheduled, not yet due) --
            stale_key = "cron:my_dummy_cron"
            stale_jid = q.job_id(stale_key)
            incomplete = q.namespace("incomplete")
            queued = q.namespace("queued")
            await redis_client.set(stale_jid, b"{}")
            await redis_client.zadd(incomplete, {stale_jid: 9999999999.0})

            # --- seed a NON-unique cron registration that must survive -----------
            other_key = "cron:my_other_cron"
            other_jid = q.job_id(other_key)
            await redis_client.set(other_jid, b"{}")
            await redis_client.zadd(incomplete, {other_jid: 9999999999.0})
            await redis_client.lpush(queued, other_jid)

            unique_job = CronJob(function=my_dummy_cron, cron="* * * * *", unique=True)
            non_unique_job = CronJob(function=my_dummy_cron, cron="* * * * *", unique=False)

            await reconcile_cron_registrations(q, [unique_job, non_unique_job])

            # Stale UNIQUE registration atomically refreshed to the current
            # expression's next occurrence (never left absent for a peer to
            # re-add the old schedule).
            assert await redis_client.exists(stale_jid) == 1
            refreshed_score = await redis_client.zscore(incomplete, stale_jid)
            assert refreshed_score is not None
            assert refreshed_score > time.time()
            assert refreshed_score <= time.time() + 65
            refreshed_payload = json.loads(await redis_client.get(stale_jid))
            assert refreshed_payload["function"] == "my_dummy_cron"
            assert refreshed_payload["key"] == stale_key
            assert refreshed_payload["scheduled"] == int(refreshed_score)
            assert await redis_client.lpos(queued, stale_jid) is None

            # NON-unique registration left untouched.
            assert await redis_client.exists(other_jid) == 1
            assert await redis_client.zscore(incomplete, other_jid) is not None
            assert await redis_client.lpos(queued, other_jid) is not None

            # The function is reachable on the module (import smoke).
            assert sw.reconcile_cron_registrations is reconcile_cron_registrations
        finally:
            # Close the client explicitly: an unclosed redis connection leaks its
            # socket/StreamWriter and surfaces as a ResourceWarning (an error
            # under the unraisable-warning gate).
            await redis_client.aclose()

    async def test_retry_unique_cron_registration_is_preserved(self, saq_settings_env: str, saq_redis_url: str) -> None:
        """FAR-3338: a pending SAQ retry lives in ``incomplete`` with a future score.

        ``RedisQueue._retry`` removes the job from ``active``/``queued`` and
        zadds ``incomplete`` at now+delay while the stored job carries
        attempts>=1 and its original ``scheduled``. A booting peer must not
        mistake that for a stale schedule and drop the retry.
        """
        redis_client = aioredis.from_url(saq_redis_url, socket_connect_timeout=10)
        try:
            q = RedisQueue(redis_client, name="system")
            target = q.job_id("cron:my_retry_cron")
            incomplete = q.namespace("incomplete")
            retry_job = Job(
                function="my_retry_cron",
                key="cron:my_retry_cron",
                scheduled=1,
                retries=3,
                attempts=1,
                error="transient failure",
                status=Status.QUEUED,
                queue=q,
            )
            await redis_client.set(target, q.serialize(retry_job))
            retry_score = time.time() + 30
            await redis_client.zadd(incomplete, {target: retry_score})

            unique_job = CronJob(function=my_retry_cron, cron="* * * * *", unique=True, retries=3)
            await reconcile_cron_registrations(q, [unique_job])

            assert await redis_client.exists(target) == 1
            assert await redis_client.zscore(incomplete, target) == pytest.approx(retry_score)
            stored = json.loads(await redis_client.get(target))
            assert stored["attempts"] == 1
            assert stored["error"] == "transient failure"
        finally:
            await redis_client.aclose()

    async def test_active_unique_cron_registration_is_preserved(self, saq_settings_env: str, saq_redis_url: str) -> None:
        """FAR-3338: a booting peer must NOT clear an actively executing cron.

        SAQ keeps an active job in ``incomplete`` (score 0) AND in the ``active``
        list. Clearing its registration would delete the dedupe key and let the
        next ``schedule()`` enqueue a duplicate concurrent execution under the
        same key.
        """
        redis_client = aioredis.from_url(saq_redis_url, socket_connect_timeout=10)
        try:
            q = RedisQueue(redis_client, name="system")
            target = q.job_id("cron:my_active_cron")
            incomplete = q.namespace("incomplete")
            active = q.namespace("active")
            await redis_client.set(target, b"{}")
            await redis_client.zadd(incomplete, {target: 0.0})
            await redis_client.lpush(active, target)

            unique_job = CronJob(function=my_active_cron, cron="* * * * *", unique=True)
            await reconcile_cron_registrations(q, [unique_job])

            assert await redis_client.exists(target) == 1
            assert await redis_client.zscore(incomplete, target) is not None
            assert await redis_client.lpos(active, target) is not None
        finally:
            await redis_client.aclose()

    async def test_queued_unique_cron_registration_is_preserved(self, saq_settings_env: str, saq_redis_url: str) -> None:
        """FAR-3338: a due (queued) unique cron is about to run — keep it."""
        redis_client = aioredis.from_url(saq_redis_url, socket_connect_timeout=10)
        try:
            q = RedisQueue(redis_client, name="system")
            queued_key = "cron:my_queued_cron"
            queued_jid = q.job_id(queued_key)
            incomplete = q.namespace("incomplete")
            queued = q.namespace("queued")
            await redis_client.set(queued_jid, b"{}")
            await redis_client.zadd(incomplete, {queued_jid: 0.0})
            await redis_client.lpush(queued, queued_jid)

            unique_job = CronJob(function=my_queued_cron, cron="* * * * *", unique=True)
            await reconcile_cron_registrations(q, [unique_job])

            assert await redis_client.exists(queued_jid) == 1
            assert await redis_client.zscore(incomplete, queued_jid) is not None
            assert await redis_client.lpos(queued, queued_jid) is not None
        finally:
            await redis_client.aclose()

    async def test_due_unique_cron_registration_is_preserved(self, saq_settings_env: str, saq_redis_url: str) -> None:
        """FAR-3338: a due-but-not-yet-promoted registration must not drop its tick."""
        redis_client = aioredis.from_url(saq_redis_url, socket_connect_timeout=10)
        try:
            q = RedisQueue(redis_client, name="system")
            target = q.job_id("cron:my_due_cron")
            incomplete = q.namespace("incomplete")
            await redis_client.set(target, b"{}")
            await redis_client.zadd(incomplete, {target: time.time() - 10})

            unique_job = CronJob(function=my_due_cron, cron="* * * * *", unique=True)
            await reconcile_cron_registrations(q, [unique_job])

            assert await redis_client.exists(target) == 1
            assert await redis_client.zscore(incomplete, target) is not None
        finally:
            await redis_client.aclose()
