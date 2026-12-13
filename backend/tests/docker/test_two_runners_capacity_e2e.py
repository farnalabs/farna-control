"""FAR-3278: two real SAQ runners, one Docker engine, one org cap - proven end to end.

The capability this module exists to prove is AT-MOST-ONCE, ORG-CAPPED sandbox
execution across more than one runner process: two independent
``python -m saq farna.core.saq_worker.runs_settings`` workers consuming the ONE
``runs`` queue must together never exceed the organisation's runner capacity,
must never start a second workspace for a run that already has one, and must
queue - not fail - the runs that cannot be admitted yet.

Everything here is real: a real Postgres and Redis (testcontainers), the real
Alembic migration chain, the real worker entry point in a real subprocess, the
real Docker runtime provider against the real engine, and the real D8 capacity
gate with the real dispatch-marker table. Nothing about capacity is mocked,
because a mocked capacity gate proves nothing about capacity.

The evidence, all observable:

* the peak number of LIVE runner dispatch markers (``runs.sandbox_dispatch_state``
  on ``running`` rows, tombstone-excluded - exactly the gate's own population)
  reaches the cap and never exceeds it;
* every run reaches ``complete``. A capacity denial is NOT terminal: the
  executor writes a fenced pending-reset and the shipped
  ``dispatcher_reconcile`` leg re-dispatches the parked row (that recovery is
  driven at test cadence here), and at least one run's ``claim_count`` is > 1,
  which is the observable proof it was genuinely parked and re-claimed;
* ``run_attempts`` carries the durable per-execution record: at least one
  attempt closed ``terminal_reason='reset'`` with ``error_code='capacity.org'``,
  and every run has a ``completed`` attempt;
* the Docker engine saw exactly ONE workspace-container create per run label
  (``farna-control.run.id``), and never more than the cap of them concurrently
  alive;
* zero live markers remain after every run is terminal AND after the shipped
  ``reconcile_runner_dispatch_markers`` sweep runs;
* both worker identities processed jobs - the same identity in
  ``saq:runs:stats`` and on the per-run job payload.

This module is wired into CI as an OPT-IN job (``runner-ci-harness.yml``'s
``two-worker-capacity`` job, behind a ``workflow_call`` input that defaults
false) with its own wall-clock budget, because a Docker + Postgres + Redis +
two-worker rig is minutes of real work that the merge train should not pay on
every PR.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import aiodocker
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.community.redis import RedisContainer

from tests.docker._two_worker_harness import (
    DockerRunObserver,
    WorkerProcess,
    apply_migrations,
    capture_job_attribution,
    claim_counts,
    create_checkpoint_tables,
    drive_dispatcher_reconcile_until_terminal,
    enqueue_runs,
    ensure_sandbox_image,
    ensure_workspace_network,
    live_marker_run_ids,
    reconcile_dispatch_markers,
    run_diagnostics,
    run_statuses,
    sample_peak_live_markers,
    seed_capacity_topology,
    settings_env,
    spawn_runs_worker,
    wait_for_all_terminal,
    wait_for_completed_attempts,
    wait_for_workers_listening,
    worker_ids_from_stats,
)

pytestmark = [pytest.mark.docker]

_BACKEND_ROOT = Path(__file__).resolve().parents[2]

_log = logging.getLogger(__name__)

#: The organisation's runner cap both scenarios are measured against. Two is
#: the smallest cap that still proves TWO runners can be useful at once; a cap
#: of one would make "two runners" indistinguishable from one.
ORG_CAP = 2

#: Four runs behind a cap of two: two waves, so the second wave must wait for a
#: slot and be retried rather than failed.
RUN_COUNT = 4

#: Bounded waits. Generous enough for a cold engine on a 2-vCPU runner, tight
#: enough that a wedged executor fails the test instead of hanging the job.
WORKER_REGISTRATION_DEADLINE_SECONDS = 180
RUN_DEADLINE_SECONDS = 420

_RUNS_QUEUE = "runs"


# ---------------------------------------------------------------------------
# Environment (module-scoped: the spawned workers inherit it verbatim)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def module_monkeypatch() -> Generator[pytest.MonkeyPatch, None, None]:
    """Module-scoped monkeypatch (module-scoped fixtures cannot use the builtin)."""
    monkeypatch = pytest.MonkeyPatch()
    yield monkeypatch
    monkeypatch.undo()


@pytest.fixture(scope="module")
def redis_container() -> Generator[RedisContainer, None, None]:
    with RedisContainer("redis:7-alpine") as redis:
        yield redis


@pytest.fixture(scope="module")
def redis_url(redis_container: RedisContainer) -> str:
    host = redis_container.get_container_host_ip()
    port = redis_container.get_exposed_port(6379)
    return f"redis://{host}:{port}/0"


@pytest.fixture(scope="module")
def postgres_container() -> Generator[object, None, None]:
    """The Postgres testcontainer, named explicitly so the URL is deterministic."""
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer(
        "postgres:16-alpine",
        username="farna_control_test",
        password="farna_control_test",
        dbname="farna_control_test",
    ) as container:
        yield container


@pytest.fixture(scope="module")
def db_url(postgres_container: object) -> str:
    raw = postgres_container.get_connection_url()  # type: ignore[attr-defined]
    return str(raw).replace("postgresql://", "postgresql+asyncpg://", 1).replace("psycopg2", "asyncpg")


@pytest.fixture(scope="module")
def worker_env(
    module_monkeypatch: pytest.MonkeyPatch,
    db_url: str,
    redis_url: str,
) -> dict[str, str]:
    """Apply the settings environment to this process and hand it to the workers.

    Applying it BEFORE any ``farna`` import that reads settings keeps the pytest
    process and the worker subprocesses on one configuration; the returned
    mapping is what every spawned worker is launched with.
    """
    for key, value in settings_env(db_url=db_url, redis_url=redis_url).items():
        module_monkeypatch.setenv(key, value)

    from farna.settings import get_settings

    get_settings.cache_clear()
    return os.environ.copy()


@pytest_asyncio.fixture(scope="module")
async def prepared_database(db_url: str, worker_env: dict[str, str]) -> str:
    """Migrate the database and prepare the engine-side prerequisites."""
    await apply_migrations(db_url)
    await create_checkpoint_tables(db_url)
    await ensure_workspace_network()
    await ensure_sandbox_image()
    return db_url


@pytest_asyncio.fixture(scope="module")
async def engine(prepared_database: str) -> AsyncGenerator[AsyncEngine, None]:
    """NullPool: module-scoped connections must not outlive their test section."""
    created = create_async_engine(prepared_database, poolclass=NullPool)
    yield created
    await created.dispose()


@pytest.fixture(scope="module")
def worker_log_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Per-worker log files, kept for the life of the module (evidence)."""
    return tmp_path_factory.mktemp("far3278-two-worker")


# ---------------------------------------------------------------------------
# Scenario 1: one run, one worker - the harness itself is sound
# ---------------------------------------------------------------------------


async def test_single_worker_completes_one_sandbox_run(
    engine: AsyncEngine,
    worker_env: dict[str, str],
    worker_log_dir: Path,
    redis_url: str,
) -> None:
    """A single run completes end to end, so a later failure is about capacity.

    This is the control: it proves the seeding, the migration, the workspace
    image, the worker and the script-mode node all work on their own. Without
    it, a failure in the two-runner proof could not be attributed.
    """
    topology = await seed_capacity_topology(engine, cap=ORG_CAP, run_count=1)
    workers: list[WorkerProcess] = []
    try:
        workers.append(
            spawn_runs_worker(
                label="control",
                log_path=worker_log_dir / "control-worker.log",
                cwd=_BACKEND_ROOT,
                env=worker_env,
            )
        )
        await wait_for_workers_listening(
            redis_url,
            expected=1,
            deadline_seconds=WORKER_REGISTRATION_DEADLINE_SECONDS,
        )
        await enqueue_runs(
            redis_url,
            topology,
            retries=40,
            retry_delay=2,
            timeout_seconds=600,
        )
        statuses = await wait_for_all_terminal(engine, topology.run_ids, deadline_seconds=RUN_DEADLINE_SECONDS)
    finally:
        for worker in workers:
            worker.stop()

    tail = workers[0].log_tail()
    assert statuses[topology.run_ids[0]] == "complete", f"the control run did not complete: {await run_diagnostics(engine, topology.run_ids)}\n--- worker log ---\n{tail}"
    assert not await live_marker_run_ids(engine, topology.run_ids), f"the control run left a live dispatch marker behind\n--- worker log ---\n{tail}"


# ---------------------------------------------------------------------------
# Scenario 2: two workers, one engine, one cap - the capacity proof
# ---------------------------------------------------------------------------


async def test_two_runners_enforce_the_org_cap_and_release_every_slot(
    engine: AsyncEngine,
    worker_env: dict[str, str],
    worker_log_dir: Path,
    redis_url: str,
) -> None:
    """Two real runners share one org cap: admitted at most R at once, all N finish.

    The assertions are ordered from the strongest observable fact outward, and
    every one of them carries its evidence in the failure message.
    """
    topology = await seed_capacity_topology(engine, cap=ORG_CAP, run_count=RUN_COUNT)
    workers: list[WorkerProcess] = []
    docker = aiodocker.Docker()
    observer = DockerRunObserver(docker, run_ids=topology.run_ids)
    try:
        await observer.start()
        for label in ("capacity-a", "capacity-b"):
            workers.append(
                spawn_runs_worker(
                    label=label,
                    log_path=worker_log_dir / f"{label}.log",
                    cwd=_BACKEND_ROOT,
                    env=worker_env,
                )
            )
        # Both workers must be listening before anything is enqueued, or the
        # first wave would be claimed by one worker alone and "two runners" would
        # be untested.
        await wait_for_workers_listening(
            redis_url,
            expected=2,
            deadline_seconds=WORKER_REGISTRATION_DEADLINE_SECONDS,
        )
        await enqueue_runs(
            redis_url,
            topology,
            retries=40,
            retry_delay=2,
            timeout_seconds=600,
        )
        # Three things run CONCURRENTLY, each observing a different layer:
        #   * the marker sampler observes the slot population;
        #   * the shipped ``dispatcher_reconcile`` cron re-dispatches whatever
        #     the gate parked (its documented recovery owner);
        #   * the attribution capture reads each run's job payload while the job
        #     is alive (these jobs are discarded when they finish).
        peak_result, _reconcile_progress, snapshots = await asyncio.gather(
            sample_peak_live_markers(engine, topology.run_ids, deadline_seconds=RUN_DEADLINE_SECONDS),
            drive_dispatcher_reconcile_until_terminal(
                engine,
                topology.run_ids,
                slot_count=ORG_CAP,
                deadline_seconds=RUN_DEADLINE_SECONDS,
            ),
            capture_job_attribution(redis_url, topology.run_ids, deadline_seconds=RUN_DEADLINE_SECONDS),
        )
        peak_live_markers, peak_marker_run_ids = peak_result
        statuses = await run_statuses(engine, topology.run_ids)
        claim_count_by_run = await claim_counts(engine, topology.run_ids)
        # Read the queue's liveness registry NOW: both workers have just
        # processed jobs, so both are registered (the registry is TTL-bounded,
        # and an earlier snapshot could still hold a worker from the control
        # test instead of one of these two).
        final_registered = await worker_ids_from_stats(redis_url)
        # Stop the workers before the marker reads: nothing may mutate the
        # marker table between the observation and the assertions.
        for worker in workers:
            worker.stop()
        live_after_terminal = await live_marker_run_ids(engine, topology.run_ids)
        sweep_result = await reconcile_dispatch_markers(engine)
        live_after_sweep = await live_marker_run_ids(engine, topology.run_ids)
        attempts = await wait_for_completed_attempts(engine, topology.run_ids, deadline_seconds=120)
    finally:
        for worker in workers:
            worker.stop()
        await observer.stop()
        await docker.close()

    observation = observer.observation
    diagnostics = await run_diagnostics(engine, topology.run_ids)
    worker_logs = "\n\n".join(f"--- {worker.label} ({worker.log_path}) ---\n{worker.log_tail()}" for worker in workers)

    resets = [row for row in attempts if row.terminal_reason == "reset"]
    completed_attempts = [row for row in attempts if row.terminal_reason == "completed"]
    job_worker_ids = {snapshot.worker_id for snapshot in snapshots.values() if snapshot.worker_id}

    # The evidence this run actually produced, emitted BEFORE the assertions so a
    # passing run is still auditable from its log and a failing run carries its
    # numbers next to the failure.
    _log.info(
        "far-3278 two-worker capacity proof runs=%d all_complete=%s cap=%d peak_live_markers=%d containers=%s peak_concurrent_containers=%d container_samples=%d claims=%s reset_attempts=%d reset_codes=%s reconcile_ticks=%s worker_ids=%s sweep_scanned=%s sweep_cleared=%s",
        len(statuses),
        all(status == "complete" for status in statuses.values()),
        ORG_CAP,
        peak_live_markers,
        observation.creates,
        observation.peak_concurrent,
        observation.samples,
        {str(key): value for key, value in claim_count_by_run.items()},
        len(resets),
        sorted({str(row.error_code) for row in resets}),
        _reconcile_progress.get("ticks"),
        sorted(job_worker_ids),
        sweep_result.get("scanned"),
        sweep_result.get("cleared"),
    )

    # 1. Every run finished successfully. A capacity denial is non-terminal: the
    #    executor parks the run ``pending`` and the shipped recovery leg
    #    re-dispatches it. This is the outcome-level claim.
    incomplete = {str(run_id): status for run_id, status in statuses.items() if status != "complete"}
    assert len(statuses) == RUN_COUNT, f"expected {RUN_COUNT} run rows, saw {len(statuses)}\n{diagnostics}"
    assert not incomplete, f"runs did not all complete: {incomplete}\n{diagnostics}\n{worker_logs}"

    # 2. The capacity gate was actually BINDING: at least one attempt was
    #    refused for capacity and closed as a reset, every run still has a
    #    completed attempt, and at least one run had to be claimed more than
    #    once (parked, then re-dispatched by the shipped recovery cron).
    #    Without these, "peak == cap" could be luck rather than enforcement.
    assert resets, f"no attempt was refused-and-reset; the cap never bound\n{diagnostics}\n{worker_logs}"
    assert {row.error_code for row in resets} == {"capacity.org"}, f"capacity denials were not recorded as capacity.org: {sorted({str(row.error_code) for row in resets})}"
    completed_run_ids = {row.run_id for row in completed_attempts}
    assert completed_run_ids == set(topology.run_ids), f"runs without a completed attempt: {sorted(str(run_id) for run_id in set(topology.run_ids) - completed_run_ids)}"
    parked_and_reclaimed = {str(run_id): count for run_id, count in claim_count_by_run.items() if count > 1}
    assert parked_and_reclaimed, f"no run was claimed more than once, so nothing was ever parked by the cap and re-dispatched; claims={ {str(k): v for k, v in claim_count_by_run.items()} }\n{diagnostics}"

    # 3. The live dispatch-marker population reached the cap and never passed
    #    it. Both halves matter: reaching it proves the cap is usable, not
    #    passing it proves it is enforced.
    assert peak_live_markers <= ORG_CAP, f"live dispatch markers peaked at {peak_live_markers}, above the cap of {ORG_CAP} (runs at peak: {sorted(str(run_id) for run_id in peak_marker_run_ids)})\n{diagnostics}"
    assert peak_live_markers == ORG_CAP, f"live dispatch markers only reached {peak_live_markers} of the cap of {ORG_CAP}, so the cap was not saturated\n{diagnostics}"

    # 4. The real resource follows the same bound: exactly one workspace
    #    container per run, and never more than the cap alive at once.
    expected_runs = {str(run_id) for run_id in topology.run_ids}
    assert set(observation.creates) == expected_runs, f"workspace containers were created for {sorted(observation.creates)} but expected {sorted(expected_runs)}\ncreates={observation.creates}\n{diagnostics}\n{worker_logs}"
    duplicates = observation.runs_with_multiple_creates()
    assert not duplicates, f"a run got more than one workspace container (at-most-once violated): {duplicates}"
    assert observation.samples, "the container observer never sampled; the concurrency bound is unproven"
    assert observation.peak_concurrent <= ORG_CAP, f"{observation.peak_concurrent} workspace containers were alive at once, above the cap of {ORG_CAP} (runs: {sorted(observation.peak_run_ids)})"
    assert observation.peak_concurrent == ORG_CAP, f"workspace containers only reached {observation.peak_concurrent} of the cap of {ORG_CAP} concurrently\ncreates={observation.creates}\n{diagnostics}"

    # 5. No slot leaks: zero live markers once everything is terminal, and zero
    #    again after the shipped reconciliation sweep.
    assert not live_after_terminal, f"a live dispatch marker survived every run becoming terminal: {sorted(str(run_id) for run_id in live_after_terminal)}"
    assert sweep_result["orgs_failed"] == 0, f"the marker sweep reported failures: {sweep_result}"
    assert not live_after_sweep, f"a live dispatch marker survived reconcile_runner_dispatch_markers: {sorted(str(run_id) for run_id in live_after_sweep)} (sweep={sweep_result})"

    # 6. Both worker processes did real work: two distinct identities, each
    #    stamped on at least one run's job, and both among the workers that
    #    registered for this queue.
    job_worker_ids = {snapshot.worker_id for snapshot in snapshots.values() if snapshot.worker_id}
    assert len(snapshots) == RUN_COUNT, f"expected {RUN_COUNT} job payloads, read {len(snapshots)}"
    assert len(job_worker_ids) == 2, f"expected two distinct worker identities to consume jobs, saw {sorted(job_worker_ids)}\nregistered={sorted(final_registered)}\n{worker_logs}"
    assert job_worker_ids <= set(final_registered), f"a job was processed by an identity that never registered on this queue: {sorted(job_worker_ids - set(final_registered))}"
    unattributed = [str(rid) for rid, snapshot in snapshots.items() if not snapshot.worker_id]
    assert not unattributed, f"a run's job carries no worker attribution: {unattributed}\n{worker_logs}"
    assert all((snapshot.attempts or 0) >= 1 for snapshot in snapshots.values()), f"a job payload reports zero attempts: {[(str(rid), snapshot.attempts) for rid, snapshot in snapshots.items()]}"
