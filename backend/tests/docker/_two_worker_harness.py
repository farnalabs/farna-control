"""Plumbing for the FAR-3278 two-worker capacity proof (FAR-3278).

This module is NOT a test module (pytest does not collect it): it holds the
reusable pieces ``test_two_runners_capacity_e2e.py`` needs to drive a REAL
capacity proof against one Docker engine, a real Postgres and a real Redis:

* the settings environment both the pytest process and the spawned SAQ workers
  read (one source, so the two can never disagree about the org cap, the queue
  name or the retry budgets);
* the throwaway workspace bridge the proof attaches to (never the production
  ``modulo-runner-workspace`` - a unique network created and deleted here);
* the capacity topology seeding (an org with an explicit
  ``sandbox_concurrency_limit``, environment profile, pipeline, snapshot and N
  ``pending`` runs);
* the enqueue of one ``execute_run`` job per run onto the single ``runs`` queue;
* ``WorkerProcess``: the production worker entry point
  (``python -m saq farna.core.saq_worker.runs_settings``) as a subprocess with
  its OWN log file, so per-worker attribution and worker-side errors survive as
  evidence;
* read-back helpers (live dispatch markers, run statuses, attempt rows) and a
  ``DockerRunObserver`` that records the ``farna-control.run.id`` label on every
  container CREATE event, plus the peak number of concurrently-live workspace
  containers.

Every wait is bounded by an explicit deadline and polls an observable fact; no
helper sleeps for a fixed duration as a substitute for synchronisation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from farna.core.workspace_labels import RUN_ID as RUN_LABEL_KEY

#: Script-mode sandbox nodes exec ``["bash", "-c", script_command]``
#: (``node_runner._sandbox_exec_command``), so the workspace image must ship a
#: real bash. ``bash:5.2`` is small and is what the feasibility spike proved.
SANDBOX_IMAGE = "bash:5.2"

#: The queue the runs worker derives from ``SAQ_RUNS_QUEUE``.
RUNS_QUEUE = "runs"

#: The single sandbox node id used by every seeded run.
NODE_ID = "capacity-node"

#: The workspace script: write the run's completion contract, then hold the
#: workspace OPEN for a bounded window. The hold is what makes both capacity
#: dimensions observable by sampling - the dispatch marker and the workspace
#: container stay live for the whole hold, so a 250ms sampler cannot miss a run
#: that genuinely occupies a slot. It is NOT a synchronisation sleep: nothing
#: in the test waits on it.
SCRIPT_COMMAND = "printf '%s' '{\"status\":\"completed\"}' > /home/user/output.json; printf 'capacity-proof-hold\\n'; sleep 4"

#: The terminal statuses a run can end in.
TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "rejected", "superseded"})

#: The backend root (the worker's cwd, and where ``alembic.ini`` lives).
BACKEND_ROOT = Path(__file__).resolve().parents[2]


class TwoWorkerProofError(AssertionError):
    """A bounded wait expired or an observed fact contradicted the contract."""


# ---------------------------------------------------------------------------
# Settings environment (shared by the pytest process and every worker)
# ---------------------------------------------------------------------------


def settings_env(*, db_url: str, redis_url: str) -> dict[str, str]:
    """The environment the worker subprocesses AND this process must agree on.

    ``SAQ_RUN_RETRIES`` is the RUN's execution budget
    (``settings.saq_run_retries``, 1..20): the transient requeue gate compares
    ``runs.execution_attempt_count`` against it, so it bounds how many
    executions a capacity-denied run may spend waiting for a slot. It is pinned
    to the documented maximum because the point of this proof is that a denial
    is RETRIED and four runs queue behind a cap of two, so a waiting run spends
    several executions before a slot frees.
    """
    return {
        "DATABASE_URL": db_url,
        # ``dispatcher_reconcile`` is a CROSS-ORG system cron and refuses to run
        # without its dedicated URL (it will not fail open onto the RLS-scoped
        # app role, which would silently return zero rows). The URL exists to
        # guarantee a BYPASSRLS posture; the testcontainer's role IS the
        # superuser, which carries exactly that posture.
        "FARNA_CONTROL_SYSTEM_DATABASE_URL": db_url,
        "REDIS_URL": redis_url,
        "FARNA_CONTROL_DB": "postgres",
        "SECRET_KEY": "a" * 40,
        "FERNET_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        # The D8 runner capacity gate defaults OFF; with it off the cap is not
        # enforced at all and this proof would be vacuous.
        "RUNNER_CAPACITY_GATE_ENABLED": "true",
        "SAQ_RUNS_QUEUE": RUNS_QUEUE,
        # Two workers x concurrency 3 = 6 slots for 4 runs: every run is
        # claimed at once, which is what forces the node-dispatch gate to make
        # a real admit/deny decision instead of the queue serialising them.
        "SAQ_WORKER_CONCURRENCY": "3",
        "SAQ_RUN_RETRIES": "20",
        "SAQ_RETRY_DELAY": "2",
        # Transport ceiling for one execute_run job. The environment profile's
        # max_node_seconds must stay <= this or GraphValidator refuses the run
        # with ENV_PROFILE_WALL_CLOCK_EXCEEDS_RUN_CEILING.
        "SAQ_RUN_TIMEOUT": "600",
        "SAQ_JOB_HEARTBEAT": "30",
        # A node-dispatch capacity denial parks the run ``pending`` (the
        # executor's fenced reset) and the executor wrapper's token-guarded
        # terminal write is a no-op on a row that has left ``running``, so the
        # SAQ job itself SUCCEEDS. Recovery is owned by ``dispatcher_reconcile``,
        # which re-dispatches the parked row once its ``dispatched_at`` is older
        # than this window (``Run.dispatched_at < now - reenqueue_window``).
        # The test drives that shipped cron directly, so the window is pinned to
        # its minimum: the mechanism under test is the recovery leg, not the
        # production cadence.
        "SAQ_REENQUEUE_WINDOW": "5",
        "FARNA_CONTROL_LOG_LEVEL": "INFO",
        "FARNA_CONTROL_EGRESS_MEDIATION": "unmediated",
    }


# ---------------------------------------------------------------------------
# Database: seed (roles + migration + checkpoint DDL live in ``_backend_stack``)
# ---------------------------------------------------------------------------


async def ensure_workspace_network(network: str) -> str:
    """Create the throwaway workspace bridge this proof attaches to.

    The Docker provider attaches a provisioned workspace to the network named by
    the environment profile's ``config_json.workspace_network`` under the default
    (outbound) egress posture, so the caller passes a dedicated throwaway name
    (never the production ``modulo-runner-workspace``) and deletes it afterwards.
    """
    from farna.core.bundled_runner.workspace_network import ensure_workspace_network as _ensure

    report = await _ensure(network)
    if report.state in ("failed", "unreachable"):
        raise TwoWorkerProofError(f"workspace network '{network}' could not be ensured: {report.state} {report.detail}")
    return report.state


async def delete_workspace_network(network: str) -> None:
    """Remove the throwaway workspace bridge (best-effort; it is ours alone)."""
    import aiodocker

    async with aiodocker.Docker() as docker:
        with contextlib.suppress(aiodocker.exceptions.DockerError):
            handle = await docker.networks.get(network)
            await handle.delete()


async def ensure_sandbox_image() -> None:
    """Put the workspace image on the engine before timing-sensitive work."""
    import aiodocker

    async with aiodocker.Docker() as docker:
        try:
            await docker.images.inspect(SANDBOX_IMAGE)
        except aiodocker.exceptions.DockerError:
            await docker.images.pull(SANDBOX_IMAGE)


@dataclass(frozen=True)
class SeededCapacityTopology:
    """The rows the runs execute against: one org, one pipeline, N runs."""

    org_id: uuid.UUID
    account_id: uuid.UUID
    profile_id: uuid.UUID
    pipeline_id: uuid.UUID
    snapshot_id: uuid.UUID
    run_ids: tuple[uuid.UUID, ...]
    #: The org runner cap the runs are gated by (carried here so the seed and
    #: the assertion can never disagree).
    cap: int


async def seed_capacity_topology(engine: Any, *, cap: int, run_count: int, workspace_network: str) -> SeededCapacityTopology:
    """Seed one org (with an explicit runner cap) plus ``run_count`` pending runs.

    ``sandbox_concurrency_limit`` is written as an EXPLICIT int, which the D8
    reader treats as a gate over every provider tier (an absent key would fall
    back to the Docker-tier default of 4, which this proof must not rely on).
    The environment profile pins ``config_json.workspace_network`` to the caller's
    throwaway bridge so the dispatched workspace attaches to a network the test
    owns and removes, never the production ``modulo-runner-workspace``.
    """
    from sqlalchemy import text

    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_ids = tuple(uuid.uuid4() for _ in range(run_count))
    slug = f"cap-{org_id.hex[:8]}"
    graph = {
        "nodes": [
            {
                "id": NODE_ID,
                "node_type": "sandbox_agent",
                "mode": "script",
                "script_command": SCRIPT_COMMAND,
                "timeout_seconds": 120,
            }
        ],
        "edges": [],
    }

    async with engine.connect() as conn, conn.begin():
        await conn.execute(
            text("INSERT INTO organisations (id, name, slug, settings_json) VALUES (:id, :name, :slug, CAST(:settings AS json))"),
            {
                "id": str(org_id),
                "name": "Two-Worker Capacity Org",
                "slug": slug,
                "settings": json.dumps({"sandbox_concurrency_limit": cap}),
            },
        )
        await conn.execute(
            text("INSERT INTO workspaces (id, organisation_id, name, description, visibility) VALUES (:id, :oid, 'Default', 'Default workspace', 'org')"),
            {"id": str(workspace_id), "oid": str(org_id)},
        )
        await conn.execute(
            text("INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES (:id, :email, :name, 'local', true, 'hash')"),
            {"id": str(account_id), "email": f"{slug}@capacity.test", "name": "Capacity Admin"},
        )
        await conn.execute(
            text("INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES (:id, :aid, :oid, 'admin')"),
            {"id": str(uuid.uuid4()), "aid": str(account_id), "oid": str(org_id)},
        )
        await conn.execute(
            text(
                "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, image_ref, "
                "capabilities_json, max_node_seconds, config_json, network_policy, initialisation_strategy, "
                "secret_refs_json, persistence_policy, status, account_id, visibility) "
                "VALUES (:id, :oid, :name, 'runner_docker', :image, '[]'::json, 300, CAST(:config AS json), "
                "'outbound', 'managed_inputs', '[]'::json, 'ephemeral', 'active', :aid, 'org')"
            ),
            {
                "id": str(profile_id),
                "oid": str(org_id),
                "name": "Capacity Proof Runner",
                "image": SANDBOX_IMAGE,
                "config": json.dumps({"workspace_network": workspace_network}),
                "aid": str(account_id),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO pipelines (id, organisation_id, name, account_id, environment_profile_id, max_concurrent_runs, "
                "lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, "
                "default_autonomy_level, visibility, workspace_id) "
                "VALUES (:id, :oid, :name, :aid, :pid, 10, 30, 300, '{}'::json, '[]'::json, "
                "'manual_approval', 'org', :wid)"
            ),
            {
                "id": str(pipeline_id),
                "oid": str(org_id),
                "name": "Capacity Proof Pipeline",
                "aid": str(account_id),
                "pid": str(profile_id),
                "wid": str(workspace_id),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, environment_profile_id, "
                "snapshot_version, graph_json, connector_bindings_json, schema_pins_json, prompt_pins_json, "
                "model_backend_pins_json, run_context_defaults, config_json) "
                "VALUES (:id, :pid, :oid, :prof, 1, CAST(:graph AS json), '[]'::json, '[]'::json, '[]'::json, "
                "'[]'::json, '{}'::json, '{}'::json)"
            ),
            {
                "id": str(snapshot_id),
                "pid": str(pipeline_id),
                "oid": str(org_id),
                "prof": str(profile_id),
                "graph": json.dumps(graph),
            },
        )
        for index, run_id in enumerate(run_ids):
            await conn.execute(
                text("INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, input_hash, langgraph_thread_id, run_number) VALUES (:id, :oid, :pid, :sid, 'manual', 'pending', :ih, :tid, :run_number)"),
                {
                    "id": str(run_id),
                    "oid": str(org_id),
                    "pid": str(pipeline_id),
                    "sid": str(snapshot_id),
                    "ih": f"capacity-proof-{run_id.hex[:12]}",
                    "tid": f"{org_id}:{run_id}",
                    "run_number": index + 1,
                },
            )

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from farna.binding_snapshot import RunSnapshotReference, mint_run_binding_snapshot_in_session
    from farna.core.policy_decision.control_plane import record_run_dispatch_policy_decision
    from farna.db.rls import set_rls_org

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session, session.begin():
        await set_rls_org(session, org_id)
        for run_id in run_ids:
            await record_run_dispatch_policy_decision(session, organisation_id=org_id, run_id=run_id)
            await mint_run_binding_snapshot_in_session(
                session,
                run_id=run_id,
                org_id=org_id,
                pipeline_id=pipeline_id,
                graph_json=graph,
                model_backend_pins_json=[],
                environment_profile_id=profile_id,
                snapshot_reference=RunSnapshotReference(snapshot_id=snapshot_id, snapshot_version=1),
            )

    return SeededCapacityTopology(
        org_id=org_id,
        account_id=account_id,
        profile_id=profile_id,
        pipeline_id=pipeline_id,
        snapshot_id=snapshot_id,
        run_ids=run_ids,
        cap=cap,
    )


# ---------------------------------------------------------------------------
# Dispatch: one execute_run job per run, on the one shared runs queue
# ---------------------------------------------------------------------------


async def enqueue_runs(
    redis_url: str,
    topology: SeededCapacityTopology,
    *,
    retries: int,
    retry_delay: int,
    timeout_seconds: int,
) -> tuple[str, ...]:
    """Enqueue every run's ``execute_run`` job onto the single ``runs`` queue.

    Jobs are enqueued directly rather than through ``dispatch_run`` on purpose:
    the org-wide RUN admission path is not what this proof is about. Every run
    is claimed immediately, so the per-org RUNNER capacity gate is what has to
    hold the line at node dispatch.
    """
    from redis import asyncio as aioredis
    from saq.queue.redis import RedisQueue

    client = aioredis.from_url(redis_url)
    queue = RedisQueue(client, name=RUNS_QUEUE)
    job_ids: list[str] = []
    try:
        for run_id in topology.run_ids:
            job = await queue.enqueue(
                "farna.core.saq_worker.execute_run",
                key=f"run:{run_id}",
                timeout=timeout_seconds,
                heartbeat=30,
                retries=retries,
                retry_delay=retry_delay,
                retry_backoff=False,
                # ``ttl=-1`` makes SAQ DISCARD the job record when it finishes
                # (``RedisQueue._finish``: ttl < 0 -> DEL) instead of leaving it
                # as an expiring key. That matters here: a node-dispatch capacity
                # denial parks the run ``pending`` and the executor wrapper's
                # token-guarded terminal write no-ops on a row that has left
                # ``running``, so the job FINISHES normally. ``dispatcher_reconcile``
                # re-dispatches such a row only when ``queue.job(run:{id})`` is
                # None, so with the shipped default TTL the recovery would wait
                # out the finished job's expiry (300s) before it could fire. A
                # discarded record is exactly the "lost job" shape that leg
                # exists to recover, and it is the shape an operator gets with
                # ``ttl=-1``.
                ttl=-1,
                run_id=str(run_id),
                org_id=str(topology.org_id),
            )
            if job is None:
                raise TwoWorkerProofError(f"enqueue deduped for run {run_id}: a job for that key already exists")
            job_ids.append(job.id)
    finally:
        await client.aclose()
    return tuple(job_ids)


# ---------------------------------------------------------------------------
# The workers: the production entry point, one process per worker, own log
# ---------------------------------------------------------------------------


@dataclass
class WorkerProcess:
    """One real ``runs`` worker subprocess with its own log file.

    The argv is the production invocation
    (``python -m saq farna.core.saq_worker.runs_settings``).
    ``CREATE_NEW_PROCESS_GROUP`` lets the test deliver a graceful CTRL_BREAK
    shutdown on Windows so the worker drains instead of being killed; POSIX
    uses SIGTERM. ``stop()`` is idempotent, and callers always stop in a
    ``finally``.
    """

    label: str
    log_path: Path
    process: subprocess.Popen
    _log_handle: Any = field(repr=False, default=None)

    @property
    def pid(self) -> int:
        return int(self.process.pid)

    def is_running(self) -> bool:
        return self.process.poll() is None

    def exit_code(self) -> int | None:
        return self.process.poll()

    def stop(self, *, grace_seconds: int = 60) -> None:
        """Shut the worker down gracefully, then by force if it will not go.

        NEVER raises: a shutdown-delay (``TimeoutExpired``) escaping this method
        used to abort a caller's bare ``finally`` sequence, skipping the second
        worker / observer / Docker-client cleanup and swallowing the original
        assertion error (FAR-3278 gate finding). The post-kill wait is also
        bounded and best-effort, and the log handle is always closed.
        """
        try:
            if self.process.poll() is None:
                try:
                    if os.name == "nt":
                        self.process.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        self.process.terminate()
                except (OSError, ValueError):
                    self.process.kill()
            try:
                self.process.wait(timeout=grace_seconds)
            except subprocess.TimeoutExpired:
                self.process.kill()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    self.process.wait(timeout=grace_seconds)
        finally:
            if self._log_handle is not None:
                with contextlib.suppress(Exception):
                    self._log_handle.close()
                self._log_handle = None

    def log_tail(self, *, lines: int = 40) -> str:
        """The last ``lines`` lines of this worker's own log (evidence)."""
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return f"<no worker log at {self.log_path}>"
        return "\n".join(text.splitlines()[-lines:])


def spawn_runs_worker(*, label: str, log_path: Path, cwd: Path, env: dict[str, str]) -> WorkerProcess:
    """Start one real runs worker, wired to its own log file.

    ``subprocess.Popen`` takes no ``timeout`` parameter - it returns a handle, it
    does not wait - so the bound that stops a hung child from blocking the test
    lives where the waiting actually happens: every ``wait`` in
    :meth:`WorkerProcess.stop` carries ``timeout=`` and kills the child when it
    expires, and the process is always stopped in a ``finally``. The symbol is
    imported directly so the call does not pretend to accept a keyword it would
    reject at runtime.
    """
    from subprocess import Popen

    handle = log_path.open("w", encoding="utf-8")
    creation_flags = 0
    if os.name == "nt":
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        process = Popen(
            [sys.executable, "-m", "saq", "farna.core.saq_worker.runs_settings"],
            cwd=str(cwd),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
            close_fds=True,
        )
    except Exception:
        handle.close()
        raise
    return WorkerProcess(label=label, log_path=log_path, process=process, _log_handle=handle)


# ---------------------------------------------------------------------------
# Read-back helpers (every caller bounds the wait itself)
# ---------------------------------------------------------------------------


def _placeholders(run_ids: tuple[uuid.UUID, ...]) -> tuple[str, dict[str, str]]:
    """Build ``(:r0, :r1, ...)`` plus its bind params for an explicit IN list."""
    names = [f"r{index}" for index in range(len(run_ids))]
    clause = ", ".join(f":{name}" for name in names)
    params = {name: str(run_id) for name, run_id in zip(names, run_ids, strict=True)}
    return clause, params


def _run_scoped_sql(template: str, run_ids: tuple[uuid.UUID, ...]) -> tuple[Any, dict[str, str]]:
    """Build a ``text()`` statement scoped to ``run_ids``.

    ``template`` carries ``{runs}`` where the ``IN (...)`` list belongs. The
    interpolated value is a GENERATED placeholder list (``:r0, :r1, ...``) and
    the ids themselves travel as bound parameters, so there is no injection
    surface - this is not string-built SQL.
    """
    from sqlalchemy import text

    clause, params = _placeholders(run_ids)
    return text(template.format(runs=clause)), params


async def live_marker_run_ids(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> frozenset[uuid.UUID]:
    """The runs currently holding a LIVE runner dispatch marker.

    Exactly the capacity gate's population: a ``running`` row whose
    ``sandbox_dispatch_state`` is non-null and is not the capacity-neutral
    ``cleared_at_hitl`` tombstone. The predicate is the SHIPPED
    ``crud.run.RUNNER_TOMBSTONE_EXCLUSION_SQL`` (the same constant
    ``count_active_runner_dispatches_for_org`` applies via ``text(...)``), never a
    hand-copied ``LIKE`` literal - a marker-serialization change must move the
    proof's population with production, not silently measure something else.
    """
    from sqlalchemy import select, text

    from farna.db.crud.run import RUNNER_TOMBSTONE_EXCLUSION_SQL
    from farna.db.models import Run

    stmt = select(Run.id).where(
        Run.id.in_(run_ids),
        Run.status == "running",
        Run.sandbox_dispatch_state.isnot(None),
        text(RUNNER_TOMBSTONE_EXCLUSION_SQL),
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt)).all()
    return frozenset(row[0] for row in rows)


async def marker_bearing_run_ids(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> frozenset[uuid.UUID]:
    """The seeded runs carrying ANY non-null dispatch marker, regardless of status.

    This is the population ``reconcile_runner_dispatch_markers`` actually SCANS:
    its candidate query selects ``sandbox_dispatch_state IS NOT NULL`` with no
    status filter. Reading the running-only population after every run is
    terminal would be empty by construction and could never fail, so the
    "no marker survives" proof reads THIS set instead.
    """
    stmt, params = _run_scoped_sql("SELECT id FROM runs WHERE id IN ({runs}) AND sandbox_dispatch_state IS NOT NULL", run_ids)
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt, params)).all()
    return frozenset(row[0] for row in rows)


async def seed_stale_terminal_marker(engine: Any, run_id: uuid.UUID, *, written_at_iso: str) -> None:
    """Stamp a deliberately-stale, non-fence marker on a TERMINAL run.

    The shipped sweep clears a non-fence marker on a terminal row (rule d1) the
    moment it scans it, so seeding one here guarantees the sweep has a real
    candidate row: without it ``sweep.scanned`` is 0 and the "cleared" half of
    the proof can never fail. The marker is built from the production vocabulary
    (``MARKER_STATE_DISPATCHING`` / ``RUNNER_PROVIDER_DOCKER``) so no hand-copied
    state string can drift from what production writes.
    """
    from sqlalchemy import text

    from farna.core.runner_capacity import MARKER_STATE_DISPATCHING, RUNNER_PROVIDER_DOCKER

    marker = json.dumps(
        {
            "state": MARKER_STATE_DISPATCHING,
            "attempt_key": "far-3278-stale-proof",
            "provider": RUNNER_PROVIDER_DOCKER,
            "written_at": written_at_iso,
        }
    )
    async with engine.connect() as conn, conn.begin():
        result = await conn.execute(
            text("UPDATE runs SET sandbox_dispatch_state = :marker WHERE id = :rid AND status <> 'running'"),
            {"marker": marker, "rid": str(run_id)},
        )
        affected = result.rowcount
    if affected != 1:
        raise TwoWorkerProofError(f"could not seed a stale marker on terminal run {run_id}: {affected} rows updated")


async def run_statuses(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> dict[uuid.UUID, str]:
    """``run_id -> status`` for the seeded runs."""
    stmt, params = _run_scoped_sql("SELECT id, status FROM runs WHERE id IN ({runs})", run_ids)
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt, params)).all()
    return {row[0]: row[1] for row in rows}


async def claim_counts(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> dict[uuid.UUID, int]:
    """``run_id -> runs.claim_count``: how many times each run was claimed.

    A parked (capacity-denied) run must be claimed MORE than once - that is the
    observable proof the recovery path re-dispatched it rather than the run
    having squeaked through on its first attempt.
    """
    stmt, params = _run_scoped_sql("SELECT id, claim_count FROM runs WHERE id IN ({runs})", run_ids)
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt, params)).all()
    return {row[0]: int(row[1] or 0) for row in rows}


async def run_diagnostics(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> str:
    """A human-readable dump of every seeded run, for failure messages."""
    stmt, params = _run_scoped_sql(
        "SELECT id, status, error_code, dispatch_phase, claim_count, left(coalesce(sandbox_dispatch_state, ''), 90), left(coalesce(error_detail, ''), 160) FROM runs WHERE id IN ({runs}) ORDER BY run_number",
        run_ids,
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt, params)).all()
    return "\n".join(f"  run={row[0]} status={row[1]} error={row[2]} phase={row[3]} claims={row[4]} marker={row[5]!r} detail={row[6]!r}" for row in rows)


@dataclass(frozen=True)
class AttemptRow:
    """One ``run_attempts`` row: the durable per-execution record (FAR-2078)."""

    run_id: uuid.UUID
    attempt_index: int
    terminal_reason: str | None
    error_code: str | None


async def attempt_rows(engine: Any, run_ids: tuple[uuid.UUID, ...]) -> tuple[AttemptRow, ...]:
    """Every attempt row for the seeded runs, ordered by run then attempt."""
    stmt, params = _run_scoped_sql(
        "SELECT run_id, attempt_index, terminal_reason, error_code FROM run_attempts WHERE run_id IN ({runs}) ORDER BY run_id, attempt_index",
        run_ids,
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(stmt, params)).all()
    return tuple(AttemptRow(run_id=row[0], attempt_index=row[1], terminal_reason=row[2], error_code=row[3]) for row in rows)


async def wait_for_completed_attempts(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
) -> tuple[AttemptRow, ...]:
    """Wait until every run has an attempt closed ``terminal_reason='completed'``.

    The attempt row is closed by a post-completion write, not by the status
    transition itself, so a read taken the instant the last run turns
    ``complete`` can legitimately catch the row still open. This waits for the
    bookkeeping to land (bounded) and then returns the full attempt history.
    """
    deadline = time.monotonic() + deadline_seconds
    rows: tuple[AttemptRow, ...] = ()
    while time.monotonic() < deadline:
        rows = await attempt_rows(engine, run_ids)
        completed = {row.run_id for row in rows if row.terminal_reason == "completed"}
        if completed == set(run_ids):
            return rows
        await asyncio.sleep(1.0)
    missing = sorted(str(run_id) for run_id in set(run_ids) - {row.run_id for row in rows if row.terminal_reason == "completed"})
    raise TwoWorkerProofError(f"no attempt closed as 'completed' for {missing}; last rows={rows}")


async def worker_ids_from_stats(redis_url: str) -> frozenset[str]:
    """The worker ids whose liveness stats have NOT yet expired.

    SAQ keeps one member per registered worker in the ``saq:<queue>:stats``
    sorted set, scored at ``last-write + ttl`` (``RedisQueue.write_worker_info``:
    ``zadd(self._stats, {key: current + millis(ttl)})``). Production reads it
    SCORE-BOUNDED to "not yet expired" (``RedisQueue.worker_info``:
    ``zrangebyscore(self._stats, now(), "inf")``). A plain ``zrange(0, -1)``
    would also return members whose score has already passed - i.e. DEAD workers
    that linger in the set until the next write prunes them (the stopped
    ``control`` worker is exactly this). ``saq.utils.now()`` is the same
    millisecond clock SAQ writes with, so this matches production exactly.
    """
    from redis import asyncio as aioredis
    from saq.utils import now as saq_now

    client = aioredis.from_url(redis_url)
    try:
        members = await client.zrangebyscore(f"saq:{RUNS_QUEUE}:stats", saq_now(), "+inf")
    finally:
        await client.aclose()
    ids: set[str] = set()
    for member in members:
        text_member = member.decode("utf-8") if isinstance(member, bytes) else str(member)
        parts = text_member.rsplit(":", 1)
        if len(parts) == 2:
            ids.add(parts[1])
    return frozenset(ids)


@dataclass(frozen=True)
class JobSnapshot:
    """The worker attribution and attempt count SAQ persisted for one job."""

    job_id: str
    worker_id: str | None
    attempts: int | None
    status: str | None


async def job_snapshots(redis_url: str, run_ids: tuple[uuid.UUID, ...]) -> dict[uuid.UUID, JobSnapshot]:
    """Read each run's SAQ job through SAQ's own deserializer.

    ``Job.worker_id`` is stamped by the worker that processed the job
    (``saq.worker.Worker.process``) and persisted on every status write, so a
    live job payload IS the per-run attribution record. These jobs are enqueued
    with ``ttl=-1`` (discarded on finish), so the payload must be read while the
    job is still alive - :func:`capture_job_attribution` does that.
    """
    from redis import asyncio as aioredis
    from saq.queue.redis import RedisQueue

    client = aioredis.from_url(redis_url)
    queue = RedisQueue(client, name=RUNS_QUEUE)
    snapshots: dict[uuid.UUID, JobSnapshot] = {}
    try:
        for run_id in run_ids:
            job = await queue.job(f"run:{run_id}")
            if job is None:
                continue
            raw_status = getattr(job, "status", None)
            snapshots[run_id] = JobSnapshot(
                job_id=str(job.id),
                worker_id=getattr(job, "worker_id", None),
                attempts=getattr(job, "attempts", None),
                status=str(raw_status) if raw_status is not None else None,
            )
    finally:
        await client.aclose()
    return snapshots


async def capture_job_attribution(
    redis_url: str,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
) -> dict[uuid.UUID, JobSnapshot]:
    """Capture every run's worker attribution while its job payload is alive.

    ``Worker.process`` stamps ``job.worker_id`` and persists it on the status
    write that precedes the function call, so a job that has been dequeued by a
    worker always carries the identity of that worker. The jobs here are
    discarded when they finish (``ttl=-1``), so this polls until every run's job
    has been claimed at least once and then returns the last observation.
    """
    captured: dict[uuid.UUID, JobSnapshot] = {}
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        observed = await job_snapshots(redis_url, run_ids)
        for run_id, snapshot in observed.items():
            if snapshot.worker_id:
                captured[run_id] = snapshot
        if len(captured) == len(run_ids):
            return captured
        await asyncio.sleep(0.5)
    missing = [str(run_id) for run_id in run_ids if run_id not in captured]
    raise TwoWorkerProofError(f"no worker attribution observed for {missing} within {deadline_seconds:.0f}s")


async def reconcile_dispatch_markers(engine: Any) -> dict[str, Any]:
    """Run the production marker reconciliation sweep against this database.

    Uses the real ``reconcile_runner_dispatch_markers`` over a session factory
    bound to the same engine, so "no marker survives a sweep" is a claim about
    the shipped sweep rather than a hand-written query.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from farna.core.runner_capacity import reconcile_runner_dispatch_markers

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False, autobegin=False)
    return await reconcile_runner_dispatch_markers(factory)


# ---------------------------------------------------------------------------
# Docker observation: one workspace container per run, never more than cap
# ---------------------------------------------------------------------------


def _container_labels(container: Any) -> dict[str, str]:
    """The labels of a listed container, mirroring the reconciler's access.

    aiodocker exposes no public ``Labels`` attribute on ``DockerContainer``, so
    the reconciler reads ``_container`` and falls back to a ``Labels`` attribute
    that test doubles set (``bundled_runner.runner_reconciler``).
    """
    raw = getattr(container, "_container", None)
    labels: dict[str, str] = {}
    if isinstance(raw, dict):
        labels = raw.get("Labels") or {}
    if not labels:
        labels = getattr(container, "Labels", None) or {}
    return labels


@dataclass
class ContainerObservation:
    """What the Docker engine actually did while the runs executed."""

    #: ``run_id -> container CREATE events carrying that run's label``.
    creates: dict[str, int] = field(default_factory=dict)
    #: The largest number of DIFFERENT run ids holding a live workspace
    #: container at one sampling instant.
    peak_concurrent: int = 0
    #: The run ids present at that peak.
    peak_run_ids: frozenset[str] = frozenset()
    #: Sampling passes that ran (0 means the observer never sampled).
    samples: int = 0

    def runs_with_multiple_creates(self) -> dict[str, int]:
        return {run_id: count for run_id, count in self.creates.items() if count > 1}


class DockerRunObserver:
    """Records workspace container creates and peak concurrency, by run label.

    Two independent observations of the same resource:

    * the Docker event stream (``container`` / ``create``), which survives
      ``AutoRemove`` and is therefore the exact count of workspaces created per
      run;
    * a sampling pass over ``containers/json`` filtered on the run label, which
      yields the peak number of DISTINCT runs holding a workspace container at
      once - a real resource bound that cannot be briefly exceeded the way a
      sampled marker count could.

    ``start()`` waits until the event stream is open before returning, so no
    create can happen before the subscription is listening.
    """

    def __init__(self, docker: Any, *, run_ids: tuple[uuid.UUID, ...]) -> None:
        self._docker = docker
        self._run_ids = frozenset(str(run_id) for run_id in run_ids)
        self._subscriber: Any = None
        self._tasks: list[asyncio.Task] = []
        self._stopped = False
        self.observation = ContainerObservation()

    async def start(self) -> None:
        filters = json.dumps({"type": ["container"], "event": ["create"]})
        self._subscriber = self._docker.events.subscribe(filters=filters)
        deadline = time.monotonic() + 30
        while self._docker.events.json_stream is None:
            if time.monotonic() >= deadline:
                raise TwoWorkerProofError("docker event stream did not open within 30s")
            await asyncio.sleep(0.1)
        self._tasks.append(asyncio.create_task(self._consume_events()))
        self._tasks.append(asyncio.create_task(self._sample_containers()))

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        # Closing the event stream is best-effort teardown: a failure here must
        # never turn a completed observation into a test failure.
        with contextlib.suppress(Exception):
            await self._docker.events.stop()

    async def _consume_events(self) -> None:
        if self._subscriber is None:
            return
        while True:
            event = await self._subscriber.get()
            if event is None:
                return
            if event.get("Type") != "container" or event.get("Action") != "create":
                continue
            labels = (event.get("Actor") or {}).get("Attributes") or {}
            run_id = labels.get(RUN_LABEL_KEY)
            if run_id in self._run_ids:
                self.observation.creates[run_id] = self.observation.creates.get(run_id, 0) + 1

    async def _sample_containers(self) -> None:
        # ``stop()`` sets ``_stopped`` before it cancels the task, so the guard
        # is a real exit condition, not a constant.
        filters = json.dumps({"label": [RUN_LABEL_KEY]})
        while not self._stopped:
            try:
                containers = await self._docker.containers.list(filters=filters)
            except Exception:
                containers = []
            live = {run_id for run_id in (_container_labels(container).get(RUN_LABEL_KEY) for container in containers) if run_id in self._run_ids}
            self.observation.samples += 1
            if len(live) > self.observation.peak_concurrent:
                self.observation.peak_concurrent = len(live)
                self.observation.peak_run_ids = frozenset(live)
            await asyncio.sleep(0.25)


# ---------------------------------------------------------------------------
# Bounded waiting primitives
# ---------------------------------------------------------------------------


async def wait_for_workers_listening(
    redis_url: str,
    *,
    expected: int,
    deadline_seconds: float,
    exclude_ids: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Wait until ``expected`` live workers (excluding ``exclude_ids``) registered.

    ``exclude_ids`` drops worker ids the caller knows are NOT part of this
    scenario - the stopped ``control`` worker lingers in the stats sorted set
    (score-bounded reads drop it only once its TTL passes, up to 60s), so a
    two-worker gate that counted it would pass with one live worker plus a
    corpse. The returned set is exactly the eligible live ids, so a caller can
    assert it equals the workers it started.
    """
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        ids = (await worker_ids_from_stats(redis_url)) - exclude_ids
        if len(ids) >= expected:
            return ids
        await asyncio.sleep(0.5)
    registered = (await worker_ids_from_stats(redis_url)) - exclude_ids
    raise TwoWorkerProofError(f"only {len(registered)} of {expected} workers registered within {deadline_seconds:.0f}s: {sorted(registered)} (excluded={sorted(exclude_ids)})")


async def wait_for_all_terminal(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
) -> dict[uuid.UUID, str]:
    """Wait until every run reaches a terminal status; return the statuses."""
    deadline = time.monotonic() + deadline_seconds
    statuses: dict[uuid.UUID, str] = {}
    while time.monotonic() < deadline:
        statuses = await run_statuses(engine, run_ids)
        if len(statuses) == len(run_ids) and all(status in TERMINAL_STATUSES for status in statuses.values()):
            return statuses
        await asyncio.sleep(1.0)
    raise TwoWorkerProofError(f"not all runs reached a terminal status within {deadline_seconds:.0f}s\n" + await run_diagnostics(engine, run_ids))


async def sample_peak_live_markers(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    deadline_seconds: float,
) -> tuple[int, frozenset[uuid.UUID]]:
    """Sample the live dispatch-marker population until every run is terminal.

    Returns ``(peak, run_ids_at_peak)``. Sampling runs at 250ms for the whole
    test window, and a marker is held across dispatch + execute + teardown
    (several seconds), so the peak is a sustained fact rather than a lucky
    sample.
    """
    peak = 0
    peak_ids: frozenset[uuid.UUID] = frozenset()
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        live = await live_marker_run_ids(engine, run_ids)
        if len(live) > peak:
            peak = len(live)
            peak_ids = live
        statuses = await run_statuses(engine, run_ids)
        if len(statuses) == len(run_ids) and all(status in TERMINAL_STATUSES for status in statuses.values()):
            return peak, peak_ids
        await asyncio.sleep(0.25)
    raise TwoWorkerProofError(f"runs did not all finish within {deadline_seconds:.0f}s while sampling dispatch markers\n" + await run_diagnostics(engine, run_ids))


async def drive_dispatcher_reconcile_until_terminal(
    engine: Any,
    run_ids: tuple[uuid.UUID, ...],
    *,
    slot_count: int,
    deadline_seconds: float,
) -> dict[str, Any]:
    """Drive the SHIPPED ``dispatcher_reconcile`` cron until every run ends.

    A node-dispatch capacity denial parks the run ``pending`` (the executor's
    fenced pending-reset) and the executor wrapper's token-guarded terminal
    write no-ops on a row that has already left ``running``, so the SAQ job
    itself completes and no transport retry follows. ``dispatcher_reconcile`` is
    the shipped owner of that recovery: its ``pending`` + ``dispatcher='saq'`` +
    ``first_node_dispatched`` leg re-enqueues such a row once ``dispatched_at`` is
    older than ``SAQ_REENQUEUE_WINDOW``. This helper invokes that cron directly
    (production cadence is every 60s) and returns the ticks plus the last
    summary it produced.

    The tick is gated on a FREE slot (fewer ``running`` runs than *slot_count*):
    production ticks blindly every 60s and simply re-defers a run it cannot
    admit, which is correct but would have this test spend minutes re-dispatching
    into a full cap. The recovery semantics observed here are identical - the
    row is re-dispatched by the shipped leg, and the gate still decides whether
    it may run.
    """
    from farna.core.cron_helpers import dispatcher_reconcile

    ticks = 0
    summary: dict[str, Any] = {}
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        statuses = await run_statuses(engine, run_ids)
        if len(statuses) == len(run_ids) and all(status in TERMINAL_STATUSES for status in statuses.values()):
            return {
                "ticks": ticks,
                "statuses": {str(key): value for key, value in statuses.items()},
                "last_summary": summary,
            }
        parked = any(status == "pending" for status in statuses.values())
        busy = sum(1 for status in statuses.values() if status == "running")
        if parked and busy < slot_count:
            summary = await dispatcher_reconcile()
            ticks += 1
        await asyncio.sleep(2.0)
    raise TwoWorkerProofError(f"runs did not all reach a terminal status within {deadline_seconds:.0f}s while driving dispatcher_reconcile ({ticks} ticks; last summary={summary})\n" + await run_diagnostics(engine, run_ids))
