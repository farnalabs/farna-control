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
* no dispatch marker survives the shipped ``reconcile_runner_dispatch_markers``
  sweep: the sweep's own scan population (any marker-bearing row, regardless of
  status) is read, a deliberately-stale marker is seeded on a terminal run, and
  the sweep is required to scan and clear it (``sweep.scanned >= 1``,
  ``sweep.cleared >= 1``, nothing left);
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
import contextlib
import logging
import os
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiodocker
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.community.redis import RedisContainer

from tests.docker._backend_stack import (
    asyncpg_url,
    create_checkpoint_tables,
    migrate_database,
)
from tests.docker._two_worker_harness import (
    DockerRunObserver,
    WorkerProcess,
    capture_job_attribution,
    claim_counts,
    delete_workspace_network,
    drive_dispatcher_reconcile_until_terminal,
    enqueue_runs,
    ensure_sandbox_image,
    ensure_workspace_network,
    marker_bearing_run_ids,
    reconcile_dispatch_markers,
    run_diagnostics,
    run_statuses,
    sample_peak_live_markers,
    seed_capacity_topology,
    seed_stale_terminal_marker,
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


def _runner_docker_provider_configured() -> bool:
    """Whether ``build_hub`` would register the ``runner_docker`` runtime provider.

    ``build_hub`` registers ``runner_docker`` only when an explicit
    ``FARNA_CONTROL_DOCKER_HOST`` / ``DOCKER_HOST`` endpoint is set
    (``resolve_docker_host() is not None``). The autouse ``_require_engine``
    fixture in ``conftest.py`` only proves a Docker socket is *reachable* (it
    auto-detects ``/var/run/docker.sock``), so on a lane that has an engine but
    no explicit runner endpoint - e.g. the "Strict transport policy (changed
    test modules)" lane that runs every changed test module - the workers cannot
    register ``runner_docker`` and every run fails with
    ``SandboxDispatchUnboundError`` instead of skipping. The dedicated opt-in
    ``two-worker-capacity`` job sets ``FARNA_CONTROL_DOCKER_HOST`` explicitly, so
    the proof still runs there.
    """
    from farna.core.runtime_provider.docker_endpoint import resolve_docker_host

    return resolve_docker_host() is not None


if not _runner_docker_provider_configured():
    pytest.skip(
        "runner_docker runtime provider is not configured (set FARNA_CONTROL_DOCKER_HOST or DOCKER_HOST to a reachable Docker engine; this proof runs in the opt-in runner-ci-harness 'two-worker-capacity' job)",
        allow_module_level=True,
    )

#: Worker ids registered by an EARLIER scenario in this module (the stopped
#: ``control`` worker). SAQ keeps a stopped worker's stats member until its TTL
#: (up to 60s) passes, so the two-worker proof must exclude these ids when it
#: gates on "two workers are listening" - otherwise one live worker plus the
#: corpse of the control worker would satisfy a two-worker gate.
_control_worker_ids: set[str] = set()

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
    return asyncpg_url(str(raw))


@pytest.fixture(scope="module")
def workspace_network_name() -> str:
    """A UNIQUE throwaway workspace bridge (never ``modulo-runner-workspace``).

    Mirrors ``test_runner_workspace_network.py``'s convention: each run uses its
    own named bridge and deletes it, so the proof can never adopt or leave behind
    the deployment's production network on the ambient engine.
    """
    return f"farna-control-test-workspace-net-{uuid.uuid4().hex[:12]}"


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
async def prepared_database(
    db_url: str,
    worker_env: dict[str, str],
    workspace_network_name: str,
) -> AsyncGenerator[str, None]:
    """Migrate the database, create the throwaway network, then tear it down.

    The workspace bridge is created here (once, module-scoped) and DELETED on
    teardown so the proof leaves no network behind on the shared engine.
    """
    await migrate_database(db_url, backend_root=_BACKEND_ROOT)
    await create_checkpoint_tables(db_url)
    await ensure_workspace_network(workspace_network_name)
    await ensure_sandbox_image()
    try:
        yield db_url
    finally:
        with contextlib.suppress(Exception):
            await delete_workspace_network(workspace_network_name)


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
    workspace_network_name: str,
) -> None:
    """A single run completes end to end, so a later failure is about capacity.

    This is the control: it proves the seeding, the migration, the workspace
    image, the worker and the script-mode node all work on their own. Without
    it, a failure in the two-runner proof could not be attributed.
    """
    topology = await seed_capacity_topology(engine, cap=ORG_CAP, run_count=1, workspace_network=workspace_network_name)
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
        # Capture the control worker's identity so the two-worker scenario can
        # exclude this now-stopped worker from its "two workers listening" gate
        # (its stats member lingers in the sorted set for up to its 60s TTL).
        _control_worker_ids.update(
            await wait_for_workers_listening(
                redis_url,
                expected=1,
                deadline_seconds=WORKER_REGISTRATION_DEADLINE_SECONDS,
            )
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
            with contextlib.suppress(Exception):
                worker.stop()

    tail = workers[0].log_tail()
    assert statuses[topology.run_ids[0]] == "complete", f"the control run did not complete: {await run_diagnostics(engine, topology.run_ids)}\n--- worker log ---\n{tail}"
    # Regardless-of-status marker read: a running-only read would be empty by
    # construction once the run is terminal and could never fail.
    assert not await marker_bearing_run_ids(engine, topology.run_ids), f"the control run left a dispatch marker behind after completion\n--- worker log ---\n{tail}"


# ---------------------------------------------------------------------------
# Scenario 2: two workers, one engine, one cap - the capacity proof
# ---------------------------------------------------------------------------


async def test_two_runners_enforce_the_org_cap_and_release_every_slot(
    engine: AsyncEngine,
    worker_env: dict[str, str],
    worker_log_dir: Path,
    redis_url: str,
    workspace_network_name: str,
) -> None:
    """Two real runners share one org cap: admitted at most R at once, all N finish.

    The assertions are ordered from the strongest observable fact outward, and
    every one of them carries its evidence in the failure message.
    """
    topology = await seed_capacity_topology(engine, cap=ORG_CAP, run_count=RUN_COUNT, workspace_network=workspace_network_name)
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
        # Both of THESE workers must be listening before anything is enqueued,
        # or the first wave could be claimed by one worker alone. Exclude the
        # (now-stopped) control worker: its stats member lingers for up to its
        # 60s TTL, so counting it would let one live worker satisfy the gate.
        registered_workers = await wait_for_workers_listening(
            redis_url,
            expected=2,
            deadline_seconds=WORKER_REGISTRATION_DEADLINE_SECONDS,
            exclude_ids=frozenset(_control_worker_ids),
        )
        # Exactly the two new workers - not one plus a corpse, not a third.
        assert len(registered_workers) == 2, f"expected exactly the two new capacity workers to register, saw {sorted(registered_workers)} (control excluded: {sorted(_control_worker_ids)})"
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
        background = [
            asyncio.create_task(sample_peak_live_markers(engine, topology.run_ids, deadline_seconds=RUN_DEADLINE_SECONDS)),
            asyncio.create_task(
                drive_dispatcher_reconcile_until_terminal(
                    engine,
                    topology.run_ids,
                    slot_count=ORG_CAP,
                    deadline_seconds=RUN_DEADLINE_SECONDS,
                )
            ),
            asyncio.create_task(capture_job_attribution(redis_url, topology.run_ids, deadline_seconds=RUN_DEADLINE_SECONDS)),
        ]
        # ``asyncio.gather`` propagates the FIRST exception WITHOUT cancelling
        # its siblings (CPython docs), so a failed assertion would leave the
        # reconcile driver re-enqueueing runs into a queue whose workers are
        # stopped, for up to the deadline. Hold the tasks and cancel them in a
        # finally, always awaiting them to completion before stopping workers.
        try:
            peak_result, _reconcile_progress, snapshots = await asyncio.gather(*background)
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
        peak_live_markers, peak_marker_run_ids = peak_result
        statuses = await run_statuses(engine, topology.run_ids)
        claim_count_by_run = await claim_counts(engine, topology.run_ids)
        # Read the queue's liveness registry NOW (score-bounded, excluding the
        # stopped control worker): both of THESE workers just processed jobs, so
        # both are freshly registered.
        final_registered = (await worker_ids_from_stats(redis_url)) - frozenset(_control_worker_ids)
        # Wait for the durable per-attempt bookkeeping WHILE the workers are still
        # alive: ``mark_complete`` commits ``status='complete'`` and THEN calls
        # ``record_attempt_close`` on the worker, so stopping the worker inside
        # that window aborts the close and leaves the final attempt's
        # ``terminal_reason`` NULL forever (the capacity-denied runs are the ones
        # most exposed, because they complete last after re-dispatch).
        attempts = await wait_for_completed_attempts(engine, topology.run_ids, deadline_seconds=120)
        # Now stop the workers before the marker reads: nothing may mutate the
        # marker table between the observation and the assertions.
        for worker in workers:
            with contextlib.suppress(Exception):
                worker.stop()
        # The sweep scans ANY marker-bearing row (regardless of status); a
        # running-only read here is empty by construction once every run is
        # terminal and could never fail.
        markers_after_terminal = await marker_bearing_run_ids(engine, topology.run_ids)
        # Seed one deliberately-stale marker on a terminal run so the shipped
        # sweep has a real candidate row: without it sweep.scanned is 0 and the
        # "cleared" half of the proof can never go red.
        stale_marker_run_id = topology.run_ids[-1]
        await seed_stale_terminal_marker(
            engine,
            stale_marker_run_id,
            written_at_iso=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        )
        markers_before_sweep = await marker_bearing_run_ids(engine, topology.run_ids)
        sweep_result = await reconcile_dispatch_markers(engine)
        markers_after_sweep = await marker_bearing_run_ids(engine, topology.run_ids)
    finally:
        for worker in workers:
            with contextlib.suppress(Exception):
                worker.stop()
        await observer.stop()
        with contextlib.suppress(Exception):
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

    # 5. No slot leaks, proven falsifiably. The population is marker-bearing
    #    rows REGARDLESS of status (the sweep's own scan population) - a
    #    running-only read is empty by construction once every run is terminal.
    #    We seed a deliberately-stale marker on a terminal run, then require the
    #    shipped sweep to scan and clear it, leaving no marker behind.
    assert stale_marker_run_id in markers_before_sweep, f"the seeded stale marker was not visible on terminal run {stale_marker_run_id}; markers_before_sweep={sorted(str(run_id) for run_id in markers_before_sweep)}"
    assert sweep_result["orgs_failed"] == 0, f"the marker sweep reported failures: {sweep_result}"
    assert sweep_result["scanned"] >= 1, f"the marker sweep scanned no rows, so the cleanup was never exercised: {sweep_result}"
    assert sweep_result["cleared"] >= 1, f"the marker sweep cleared no rows despite a seeded stale terminal marker: {sweep_result}"
    assert not markers_after_sweep, f"a dispatch marker survived reconcile_runner_dispatch_markers: {sorted(str(run_id) for run_id in markers_after_sweep)} (markers_after_terminal={sorted(str(run_id) for run_id in markers_after_terminal)}, sweep={sweep_result})"

    # 6. Both worker processes did real work: two distinct identities, each
    #    stamped on at least one run's job, and both among the workers that
    #    registered for this queue.
    job_worker_ids = {snapshot.worker_id for snapshot in snapshots.values() if snapshot.worker_id}
    assert len(snapshots) == RUN_COUNT, f"expected {RUN_COUNT} job payloads, read {len(snapshots)}"
    assert len(job_worker_ids) == 2, f"expected two distinct worker identities to consume jobs, saw {sorted(job_worker_ids)}\nregistered={sorted(final_registered)}\n{worker_logs}"
    assert set(final_registered) == job_worker_ids, f"the registered-worker set is not exactly the two identities that consumed jobs: job={sorted(job_worker_ids)} registered={sorted(final_registered)} (control excluded)"
    unattributed = [str(rid) for rid, snapshot in snapshots.items() if not snapshot.worker_id]
    assert not unattributed, f"a run's job carries no worker attribution: {unattributed}\n{worker_logs}"
    assert all((snapshot.attempts or 0) >= 1 for snapshot in snapshots.values()), f"a job payload reports zero attempts: {[(str(rid), snapshot.attempts) for rid, snapshot in snapshots.items()]}"
