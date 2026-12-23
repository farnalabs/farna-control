#!/usr/bin/env python3

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

RUNS_QUEUE = "runs"
PROOF_WORKSPACE_NETWORK = "farna-runner-proof-workspace"
RUN_LABEL = "farna-control.run.id"
MACHINE_LABEL = "farna-control.machine.id"
CREATED_AT_LABEL = "farna-control.created_at"
TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "rejected", "superseded"})
SANDBOX_IMAGE = "bash:5.2"
ORG_CAP = 2
RUN_COUNT = 4
NODE_ID = "capacity-node"
SCRIPT_COMMAND = "printf '%s' '{\"status\":\"completed\"}' > /home/user/output.json; sleep 8"
EVIDENCE_PREFIX = "HELM_RUNNER_REPLICA_EVIDENCE "
ORPHAN_EVIDENCE_PREFIX = "HELM_RUNNER_ORPHAN_EVIDENCE "
POSTGRESQL_URL = "postgresql://"
POSTGRESQL_ASYNCPG_URL = "postgresql+asyncpg://"
RECONCILER_STATS_KEY = "saq:cron:stats:runner_workspace_reconcile"
ORPHAN_AGE_SECONDS = 600
FOREIGN_MACHINE_ID = "foreign-deployment-machine"
ORPHAN_CONTAINER_PREFIX = "helm-runner-orphan-"
FOREIGN_CONTAINER_PREFIX = "helm-runner-foreign-"
PROXY_DENIED_PROBE_PATH = "/networks"
PROXY_DENIED_EXPECTED_STATUS = 403


class EvidenceError(AssertionError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def validate_evidence(evidence: dict[str, Any]) -> None:
    cap = int(evidence["cap"])
    _require(cap == ORG_CAP, f"evidence cap {cap} does not match the proof cap {ORG_CAP}")
    run_ids = list(evidence["run_ids"])
    expected = set(run_ids)
    _require(len(run_ids) == RUN_COUNT, f"expected {RUN_COUNT} run ids, got {len(run_ids)}")
    statuses = evidence["statuses"]
    _require(all(statuses.get(run_id) == "complete" for run_id in run_ids), f"not all runs completed: {statuses}")
    _require(int(evidence["peak_live_markers"]) <= cap, f"live dispatch markers exceeded cap {cap}: {evidence['peak_live_markers']}")
    _require(int(evidence["peak_live_markers"]) == cap, f"live dispatch markers never reached cap {cap}: {evidence['peak_live_markers']}")
    creates = evidence["creates_per_run"]
    _require(set(creates) == expected, f"workspace creates were observed for {sorted(creates)}, expected {sorted(expected)}")
    _require(all(int(creates[run_id]) == 1 for run_id in run_ids), f"a run had other than one workspace create: {creates}")
    _require(int(evidence["peak_concurrent_workspace_containers"]) <= cap, f"workspace concurrency exceeded cap {cap}: {evidence['peak_concurrent_workspace_containers']}")
    _require(int(evidence["peak_concurrent_workspace_containers"]) == cap, f"workspace concurrency never reached cap {cap}: {evidence['peak_concurrent_workspace_containers']}")
    _require(int(evidence["reset_capacity_attempts"]) >= 1, "no attempt was refused and reset for capacity")
    _require(evidence["reset_error_codes"] == ["capacity.org"], f"capacity resets carried unexpected codes: {evidence['reset_error_codes']}")
    _require(int(evidence["runs_with_completed_attempt"]) == len(run_ids), f"not every run has a completed attempt: {evidence['runs_with_completed_attempt']}")
    _require(int(evidence["completed_attempt_rows"]) == len(run_ids), f"a run was executed more than once: {evidence['completed_attempt_rows']} completed attempts for {len(run_ids)} runs")
    _require(int(evidence["runs_claimed_more_than_once"]) >= 1, "no parked run was reclaimed after a capacity denial")
    _require(int(evidence["terminal_markers_final"]) == 0, f"dispatch markers remained after terminal: {evidence['terminal_markers_final']}")
    _require(len(evidence["initial_worker_ids"]) == 2, f"expected two registered runs workers before enqueue: {evidence['initial_worker_ids']}")
    _require(len(evidence["job_worker_ids"]) == 2, f"expected two distinct job worker identities: {evidence['job_worker_ids']}")
    _require(set(evidence["job_worker_ids"]) == set(evidence["registered_worker_ids"]), f"job workers {evidence['job_worker_ids']} differ from registered workers {evidence['registered_worker_ids']}")
    _require(set(evidence["job_attributed_runs"]) == expected, f"job attribution was missing for some runs: {sorted(evidence['job_attributed_runs'])}")
    networks = evidence["workspace_networks_by_run"]
    _require(set(networks) == expected, f"workspace networks were not observed for every run: {sorted(networks)}")
    _require(evidence["workspace_network"] == PROOF_WORKSPACE_NETWORK, f"evidence workspace network is {evidence['workspace_network']!r}, expected {PROOF_WORKSPACE_NETWORK!r}")
    expected_network = PROOF_WORKSPACE_NETWORK
    _require(all(set(value) == {expected_network} for value in networks.values()), f"a workspace attached outside {expected_network}: {networks}")
    expected_machine_id = str(evidence["expected_machine_id"])
    _require(bool(expected_machine_id), "evidence expected_machine_id is empty")
    labels_by_run = evidence["workspace_machine_ids_by_run"]
    _require(set(labels_by_run) == expected, f"workspace machine-id labels were not recorded for every run: {sorted(labels_by_run)}")
    for run_id in run_ids:
        labels = labels_by_run[run_id]
        _require(isinstance(labels, list), f"machine-id labels for run {run_id} are not a list: {labels!r}")
        _require(len(labels) == int(creates[run_id]), f"run {run_id} recorded {len(labels)} machine-id labels for {creates[run_id]} container creates")
        _require(all(label == expected_machine_id for label in labels), f"run {run_id} workspace label was not {expected_machine_id!r}: {labels!r}")
    _require(evidence["workspace_machine_ids"] == [expected_machine_id], f"workspace machine identities were {evidence['workspace_machine_ids']!r}, expected [{expected_machine_id!r}]")
    list_errors = evidence.get("workspace_sampling_list_errors")
    _require(isinstance(list_errors, list), f"workspace_sampling_list_errors is not a list: {list_errors!r}")
    _require(not list_errors, f"workspace container list errors occurred: {list_errors}")
    inspect_errors = evidence.get("workspace_inspection_errors")
    _require(isinstance(inspect_errors, list), f"workspace_inspection_errors is not a list: {inspect_errors!r}")
    _require(not inspect_errors, f"workspace container inspect errors occurred: {inspect_errors}")
    _require(int(evidence["remaining_workspace_containers"]) == 0, f"workspace containers remained after completion: {evidence['remaining_workspace_containers']}")
    denied_path = evidence.get("socket_proxy_denied_path")
    _require(denied_path == PROXY_DENIED_PROBE_PATH, f"denied proxy probe path was {denied_path!r}, expected {PROXY_DENIED_PROBE_PATH!r}")
    denied_status = evidence.get("socket_proxy_denied_status")
    _require(denied_status == PROXY_DENIED_EXPECTED_STATUS, f"denied proxy probe GET {PROXY_DENIED_PROBE_PATH} returned {denied_status!r}, expected {PROXY_DENIED_EXPECTED_STATUS}")


def validate_orphan_evidence(evidence: dict[str, Any]) -> None:
    _require(bool(evidence.get("orphan_container_id")), "orphan evidence is missing orphan_container_id")
    _require(bool(evidence.get("foreign_container_id")), "orphan evidence is missing foreign_container_id")
    _require(bool(evidence.get("orphan_run_id")), "orphan evidence is missing orphan_run_id")
    _require(bool(evidence.get("foreign_run_id")), "orphan evidence is missing foreign_run_id")
    _require(evidence.get("orphan_initial_exists") is True, "orphan container was not observed after injection")
    _require(evidence.get("foreign_initial_exists") is True, "foreign container was not observed after injection")
    expected = str(evidence.get("expected_machine_id") or "")
    _require(bool(expected), "orphan evidence is missing expected_machine_id")
    _require(evidence.get("orphan_machine_id") == expected, f"orphan container machine-id label was {evidence.get('orphan_machine_id')!r}, expected {expected!r}")
    foreign_machine = str(evidence.get("foreign_machine_id") or "")
    _require(bool(foreign_machine), "orphan evidence is missing foreign_machine_id")
    _require(foreign_machine != expected, f"foreign machine id {foreign_machine!r} equals the deployment machine id {expected!r}")
    _require(evidence.get("orphan_destroyed") is True, "the deployment reconciler did not destroy the injected orphan")
    _require(evidence.get("foreign_survived") is True, "the foreign machine-id container was destroyed")
    _require(evidence.get("reconciler_stats_after_injection") is True, "reconciler stats did not record a sweep after injection")
    stats = evidence.get("reconciler_stats")
    _require(isinstance(stats, dict), f"reconciler stats are missing: {stats!r}")
    _require(int(stats.get("orphans_destroyed") or 0) >= 1, f"reconciler stats reported no destroyed orphan: {stats}")
    _require(int(stats.get("scanned") or 0) >= 1, f"reconciler stats reported no scanned workspaces: {stats}")
    errors = evidence.get("cleanup_errors")
    _require(isinstance(errors, list), f"cleanup_errors is not a list: {errors!r}")
    _require(not errors, f"injected container cleanup errors occurred: {errors}")
    remaining = evidence.get("injected_remaining_after_cleanup")
    _require(isinstance(remaining, int) and not isinstance(remaining, bool), f"injected_remaining_after_cleanup is not an int: {remaining!r}")
    _require(remaining == 0, f"injected containers remained after cleanup: {remaining}")


def _normalize_db_url(raw: str) -> str:
    return raw.replace(POSTGRESQL_ASYNCPG_URL, POSTGRESQL_URL, 1)


def _database_url() -> str:
    raw = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not raw:
        raise EvidenceError("no database URL is present in the pod environment")
    return _normalize_db_url(raw)


def _sqlalchemy_database_url() -> str:
    raw = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not raw:
        raise EvidenceError("no database URL is present in the pod environment")
    if raw.startswith(POSTGRESQL_URL):
        return raw.replace(POSTGRESQL_URL, POSTGRESQL_ASYNCPG_URL, 1)
    return raw


def _redis_url() -> str:
    raw = os.environ.get("REDIS_URL") or ""
    if not raw:
        raise EvidenceError("REDIS_URL is not present in the pod environment")
    return raw


def _docker_host() -> str:
    raw = os.environ.get("FARNA_CONTROL_DOCKER_HOST") or os.environ.get("DOCKER_HOST") or ""
    if not raw:
        raise EvidenceError("FARNA_CONTROL_DOCKER_HOST is not present in the pod environment")
    return raw


def _workspace_network() -> str:
    return os.environ.get("HELM_RUNNER_WORKSPACE_NETWORK") or PROOF_WORKSPACE_NETWORK


def _expected_machine_id() -> str:
    value = (os.environ.get("FARNA_CONTROL_RUNNER_MACHINE_ID") or "").strip()
    if not value:
        raise EvidenceError("FARNA_CONTROL_RUNNER_MACHINE_ID is not present in the pod environment")
    return value


@dataclass(frozen=True)
class SeededTopology:
    org_id: uuid.UUID
    run_ids: tuple[uuid.UUID, ...]
    cap: int


async def seed_topology(conn: Any, *, cap: int, run_count: int, workspace_network: str) -> SeededTopology:
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    run_ids = tuple(uuid.uuid4() for _ in range(run_count))
    slug = f"helm-proof-{org_id.hex[:8]}"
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
    await conn.execute(
        "INSERT INTO organisations (id, name, slug, settings_json) VALUES ($1, $2, $3, $4::json)",
        org_id,
        "Helm Runner Replica Proof Org",
        slug,
        json.dumps({"sandbox_concurrency_limit": cap}),
    )
    await conn.execute(
        "INSERT INTO accounts (id, email, display_name, auth_provider, active, password_hash) VALUES ($1, $2, $3, 'local', true, 'hash')",
        account_id,
        f"{slug}@proof.test",
        "Helm Proof Admin",
    )
    await conn.execute(
        "INSERT INTO org_memberships (id, account_id, organisation_id, role) VALUES ($1, $2, $3, 'admin')",
        uuid.uuid4(),
        account_id,
        org_id,
    )
    await conn.execute(
        "INSERT INTO environment_profiles (id, organisation_id, name, provider_type, image_ref, capabilities_json, max_node_seconds, config_json, network_policy, initialisation_strategy, secret_refs_json, persistence_policy, status, account_id, visibility) VALUES ($1, $2, $3, 'runner_docker', $4, '[]'::json, 300, $5::json, 'outbound', 'managed_inputs', '[]'::json, 'ephemeral', 'active', $6, 'org')",
        profile_id,
        org_id,
        "Helm Runner Proof Docker",
        SANDBOX_IMAGE,
        json.dumps({"workspace_network": workspace_network}),
        account_id,
    )
    await conn.execute(
        "INSERT INTO pipelines (id, organisation_id, name, account_id, environment_profile_id, max_concurrent_runs, lock_wait_timeout_seconds, node_timeout_seconds, run_context_defaults, graph_nodes_json, default_autonomy_level, visibility) VALUES ($1, $2, $3, $4, $5, 10, 30, 300, '{}'::json, '[]'::json, 'manual_approval', 'org')",
        pipeline_id,
        org_id,
        "Helm Runner Replica Proof",
        account_id,
        profile_id,
    )
    await conn.execute(
        "INSERT INTO pipeline_snapshots (id, pipeline_id, organisation_id, environment_profile_id, snapshot_version, graph_json, connector_bindings_json, schema_pins_json, prompt_pins_json, model_backend_pins_json, run_context_defaults, config_json) VALUES ($1, $2, $3, $4, 1, $5::json, '[]'::json, '[]'::json, '[]'::json, '[]'::json, '{}'::json, '{}'::json)",
        snapshot_id,
        pipeline_id,
        org_id,
        profile_id,
        json.dumps(graph),
    )
    for index, run_id in enumerate(run_ids, 1):
        await conn.execute(
            "INSERT INTO runs (id, organisation_id, pipeline_id, snapshot_id, trigger_type, status, input_hash, langgraph_thread_id, run_number) VALUES ($1, $2, $3, $4, 'manual', 'pending', $5, $6, $7)",
            run_id,
            org_id,
            pipeline_id,
            snapshot_id,
            f"helm-proof-{run_id.hex[:12]}",
            f"{org_id}:{run_id}",
            index,
        )
    return SeededTopology(org_id=org_id, run_ids=run_ids, cap=cap)


async def open_redis(redis_url: str, *, deadline_seconds: float = 60) -> Any:
    from redis import asyncio as aioredis

    deadline = time.monotonic() + deadline_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        client = aioredis.from_url(redis_url, socket_connect_timeout=10, socket_timeout=15)
        try:
            await client.ping()
            return client
        except Exception as exc:
            last_error = exc
            with contextlib.suppress(Exception):
                await client.aclose()
            await asyncio.sleep(1.0)
    raise EvidenceError(f"redis did not accept a connection within {deadline_seconds:.0f}s: {last_error}")


async def open_database(dsn: str, *, deadline_seconds: float = 60) -> Any:
    import asyncpg

    deadline = time.monotonic() + deadline_seconds
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            conn = await asyncpg.connect(dsn, timeout=10)
            await conn.fetchval("SELECT 1")
            return conn
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(1.0)
    raise EvidenceError(f"postgres did not accept a connection within {deadline_seconds:.0f}s: {last_error}")


async def seed_policy_decisions(database_url: str, topology: SeededTopology) -> None:
    from farna.core.policy_decision.control_plane import record_run_dispatch_policy_decision
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    engine = create_async_engine(database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session, session.begin():
            for run_id in topology.run_ids:
                await record_run_dispatch_policy_decision(session, organisation_id=topology.org_id, run_id=run_id)
    finally:
        await engine.dispose()


async def enqueue_runs(client: Any, topology: SeededTopology) -> None:
    from saq.queue.redis import RedisQueue

    queue = RedisQueue(client, name=RUNS_QUEUE)
    for run_id in topology.run_ids:
        job = await queue.enqueue(
            "farna.core.saq_worker.execute_run",
            key=f"run:{run_id}",
            timeout=600,
            heartbeat=30,
            retries=20,
            retry_delay=2,
            retry_backoff=False,
            ttl=-1,
            run_id=str(run_id),
            org_id=str(topology.org_id),
        )
        if job is None:
            raise EvidenceError(f"enqueue was deduplicated for run {run_id}")


async def worker_ids_from_stats(client: Any) -> tuple[frozenset[str], list[str]]:
    from saq.utils import now as saq_now

    members = await client.zrangebyscore(f"saq:{RUNS_QUEUE}:stats", saq_now(), "+inf")
    raw: list[str] = []
    ids: set[str] = set()
    for member in members:
        text = member.decode("utf-8") if isinstance(member, bytes) else str(member)
        raw.append(text)
        parts = text.rsplit(":", 1)
        if len(parts) == 2:
            ids.add(parts[1])
    return frozenset(ids), sorted(raw)


async def wait_for_workers(client: Any, *, expected: int, deadline_seconds: float) -> frozenset[str]:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        ids, _raw = await worker_ids_from_stats(client)
        if len(ids) >= expected:
            return ids
        await asyncio.sleep(0.5)
    ids, raw = await worker_ids_from_stats(client)
    raise EvidenceError(f"only {len(ids)} worker identities registered within {deadline_seconds:.0f}s: {sorted(ids)} raw={raw}")


async def terminal_statuses(conn: Any, run_ids: tuple[uuid.UUID, ...]) -> dict[str, str]:
    rows = await conn.fetch("SELECT id::text AS id, status FROM runs WHERE id = ANY($1::uuid[])", list(run_ids))
    return {row["id"]: row["status"] for row in rows}


async def wait_for_terminal(conn: Any, run_ids: tuple[uuid.UUID, ...], *, deadline_seconds: float) -> dict[str, str]:
    deadline = time.monotonic() + deadline_seconds
    statuses: dict[str, str] = {}
    while time.monotonic() < deadline:
        statuses = await terminal_statuses(conn, run_ids)
        if len(statuses) == len(run_ids) and all(status in TERMINAL_STATUSES for status in statuses.values()):
            return statuses
        await asyncio.sleep(1.0)
    rows = await conn.fetch(
        "SELECT id::text AS id, status, error_code, claim_count, left(coalesce(sandbox_dispatch_state, ''), 80) AS marker, left(coalesce(error_detail, ''), 160) AS detail FROM runs WHERE id = ANY($1::uuid[]) ORDER BY run_number",
        list(run_ids),
    )
    raise EvidenceError(f"runs did not all reach terminal within {deadline_seconds:.0f}s: {[dict(row) for row in rows]}")


async def sample_peak_live_markers(dsn: str, run_ids: tuple[uuid.UUID, ...], stop_event: asyncio.Event) -> tuple[int, list[str], int]:
    from farna.db.crud.run import RUNNER_TOMBSTONE_EXCLUSION_SQL

    conn = await open_database(dsn)
    peak = 0
    peak_ids: list[str] = []
    samples = 0
    sql = f"SELECT id::text AS id FROM runs WHERE id = ANY($1::uuid[]) AND status = 'running' AND sandbox_dispatch_state IS NOT NULL AND {RUNNER_TOMBSTONE_EXCLUSION_SQL}"
    try:
        while not stop_event.is_set():
            rows = await conn.fetch(sql, list(run_ids))
            live = [row["id"] for row in rows]
            samples += 1
            if len(live) > peak:
                peak = len(live)
                peak_ids = sorted(live)
            await asyncio.sleep(0.25)
    finally:
        await conn.close()
    return peak, peak_ids, samples


@dataclass
class AttributionObservation:
    job_worker_ids: set[str] = field(default_factory=set)
    runs_attributed: set[str] = field(default_factory=set)
    samples: int = 0


async def capture_job_attribution(client: Any, run_ids: tuple[uuid.UUID, ...], stop_event: asyncio.Event) -> AttributionObservation:
    from saq.queue.redis import RedisQueue

    queue = RedisQueue(client, name=RUNS_QUEUE)
    observation = AttributionObservation()
    while not stop_event.is_set():
        observation.samples += 1
        for run_id in run_ids:
            job = await queue.job(f"run:{run_id}")
            if job is None:
                continue
            worker_id = getattr(job, "worker_id", None)
            if worker_id:
                observation.job_worker_ids.add(str(worker_id))
                observation.runs_attributed.add(str(run_id))
        await asyncio.sleep(0.05)
    return observation


async def wait_for_completed_attempts(conn: Any, run_ids: tuple[uuid.UUID, ...], *, deadline_seconds: float) -> list[dict[str, Any]]:
    deadline = time.monotonic() + deadline_seconds
    rows: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        records = await conn.fetch(
            "SELECT run_id::text AS run_id, attempt_index, terminal_reason, error_code FROM run_attempts WHERE run_id = ANY($1::uuid[]) ORDER BY run_id, attempt_index",
            list(run_ids),
        )
        rows = [dict(record) for record in records]
        completed = {row["run_id"] for row in rows if row["terminal_reason"] == "completed"}
        if completed == {str(run_id) for run_id in run_ids}:
            return rows
        await asyncio.sleep(1.0)
    raise EvidenceError(f"no completed attempt landed for every run within {deadline_seconds:.0f}s: {rows}")


async def wait_for_no_remaining_markers(conn: Any, run_ids: tuple[uuid.UUID, ...], *, deadline_seconds: float) -> tuple[int, int]:
    initial = int(
        await conn.fetchval(
            "SELECT count(*) FROM runs WHERE id = ANY($1::uuid[]) AND sandbox_dispatch_state IS NOT NULL",
            list(run_ids),
        )
    )
    remaining = initial
    if remaining == 0:
        return 0, 0
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        await asyncio.sleep(2.0)
        remaining = int(
            await conn.fetchval(
                "SELECT count(*) FROM runs WHERE id = ANY($1::uuid[]) AND sandbox_dispatch_state IS NOT NULL",
                list(run_ids),
            )
        )
        if remaining == 0:
            return initial, 0
    return initial, remaining


class WorkspaceObserver:
    def __init__(self, docker: Any, *, run_ids: tuple[uuid.UUID, ...]) -> None:
        self._docker = docker
        self._run_ids = frozenset(str(run_id) for run_id in run_ids)
        self._subscriber: Any = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._stopped = False
        self._inspected: set[str] = set()
        self.creates: dict[str, int] = {}
        self.machine_ids_by_run: dict[str, list[str | None]] = {}
        self.peak_concurrent = 0
        self.peak_run_ids: list[str] = []
        self.samples = 0
        self.networks_by_run: dict[str, set[str]] = {}
        self.machine_ids: set[str] = set()
        self.images: set[str] = set()
        self.list_errors: list[str] = []
        self.inspect_errors: list[str] = []

    async def start(self) -> None:
        filters = json.dumps({"type": ["container"], "event": ["create"]})
        self._subscriber = self._docker.events.subscribe(filters=filters)
        deadline = time.monotonic() + 30
        while self._docker.events.json_stream is None:
            if time.monotonic() >= deadline:
                raise EvidenceError("docker event stream did not open within 30s")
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
            attributes = (event.get("Actor") or {}).get("Attributes") or {}
            run_id = attributes.get(RUN_LABEL)
            if run_id in self._run_ids:
                self.creates[run_id] = self.creates.get(run_id, 0) + 1
                machine_id = attributes.get(MACHINE_LABEL)
                label_value = str(machine_id) if machine_id is not None else None
                self.machine_ids_by_run.setdefault(run_id, []).append(label_value)

    @staticmethod
    def _container_run_id(container: Any) -> tuple[str | None, str, dict[str, str]]:
        raw = getattr(container, "_container", None)
        if not isinstance(raw, dict):
            raw = {}
        labels = raw.get("Labels") or {}
        if not labels:
            labels = getattr(container, "Labels", None) or {}
        container_id = str(raw.get("Id") or getattr(container, "id", "") or "")
        run_id = labels.get(RUN_LABEL)
        if run_id is None:
            return None, container_id, labels
        return str(run_id), container_id, labels

    async def _inspect_container(self, container: Any, run_id: str, container_id: str, labels: dict[str, str]) -> None:
        machine_id = labels.get(MACHINE_LABEL)
        if machine_id:
            self.machine_ids.add(str(machine_id))
        if container_id in self._inspected:
            return
        self._inspected.add(container_id)
        try:
            details = await container.show()
        except Exception as exc:
            message = f"container inspect failed for {container_id}: {type(exc).__name__}: {exc}"
            self.inspect_errors.append(message)
            print(message, file=sys.stderr)
            return
        networks = (details.get("NetworkSettings") or {}).get("Networks") or {}
        self.networks_by_run.setdefault(run_id, set()).update(str(name) for name in networks)
        inspect_labels = (details.get("Config") or {}).get("Labels") or {}
        inspected_machine = inspect_labels.get(MACHINE_LABEL)
        if inspected_machine:
            self.machine_ids.add(str(inspected_machine))
        image = (details.get("Config") or {}).get("Image")
        if image:
            self.images.add(str(image))

    async def _sample_containers(self) -> None:
        filters = json.dumps({"label": [RUN_LABEL]})
        while not self._stopped:
            try:
                containers = await self._docker.containers.list(filters=filters)
            except Exception as exc:
                message = f"container list failed: {type(exc).__name__}: {exc}"
                self.list_errors.append(message)
                print(message, file=sys.stderr)
                containers = []
            live: set[str] = set()
            for container in containers:
                run_id, container_id, labels = self._container_run_id(container)
                if run_id is None or run_id not in self._run_ids:
                    continue
                live.add(run_id)
                await self._inspect_container(container, run_id, container_id, labels)
            self.samples += 1
            if len(live) > self.peak_concurrent:
                self.peak_concurrent = len(live)
                self.peak_run_ids = sorted(live)
            await asyncio.sleep(0.25)


async def _workspace_containers_remaining(docker: Any, run_id_set: set[str]) -> int:
    containers = await docker.containers.list(filters=json.dumps({"label": [RUN_LABEL]}))
    return sum(WorkspaceObserver._container_run_id(container)[0] in run_id_set for container in containers)


async def wait_for_workspace_cleanup(docker: Any, run_ids: tuple[uuid.UUID, ...], *, deadline_seconds: float) -> int:
    run_id_set = {str(run_id) for run_id in run_ids}
    remaining = 0
    last_error: Exception | None = None
    deadline = time.monotonic() + deadline_seconds
    while True:
        try:
            remaining = await _workspace_containers_remaining(docker, run_id_set)
        except Exception as exc:
            last_error = exc
        else:
            last_error = None
            if remaining == 0:
                return 0
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.25)
    if last_error is not None:
        raise EvidenceError(f"Docker container list failed while waiting for workspace cleanup: {type(last_error).__name__}: {last_error}")
    raise EvidenceError(f"{remaining} workspace containers remained after {deadline_seconds:.1f}s")


def _docker_error_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


async def container_exists(docker: Any, container_id: str) -> bool:
    try:
        await docker.containers.get(container_id)
    except Exception as exc:
        if _docker_error_status(exc) == 404:
            return False
        raise
    return True


def _proxy_http_base(docker_host: str) -> str:
    if not docker_host.startswith("tcp://"):
        raise EvidenceError(f"denied proxy probe requires a tcp:// Docker endpoint, got {docker_host!r}")
    # NOSONAR python:S5332: the kind socket-proxy Docker endpoint is a local plaintext TCP service by construction (no TLS configured), and this probe targets only its denied-path status
    return "http://" + docker_host[len("tcp://") :]


async def probe_denied_proxy_path(docker_host: str, path: str = PROXY_DENIED_PROBE_PATH, *, timeout_seconds: float = 10.0) -> int:
    import aiohttp

    base = _proxy_http_base(docker_host)
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{base}{path}", timeout=aiohttp.ClientTimeout(total=timeout_seconds)) as response,
        ):
            await response.read()
            return int(response.status)
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise EvidenceError(f"denied proxy probe GET {path} failed: {type(exc).__name__}: {exc}") from exc


async def _count_labelled_containers(docker: Any, run_ids: list[str]) -> int:
    total = 0
    for run_id in run_ids:
        containers = await docker.containers.list(filters=json.dumps({"label": [f"{RUN_LABEL}={run_id}"]}))
        total += len(containers)
    return total


async def cleanup_injected_containers(docker: Any, *, container_ids: list[str], run_ids: list[str]) -> dict[str, Any]:
    errors: list[str] = []
    for container_id in container_ids:
        if not container_id:
            continue
        try:
            container = await docker.containers.get(container_id)
        except Exception as exc:
            if _docker_error_status(exc) != 404:
                errors.append(f"inspect {container_id}: {type(exc).__name__}: {exc}")
            continue
        try:
            await container.delete(force=True)
        except Exception as exc:
            if _docker_error_status(exc) != 404:
                errors.append(f"delete {container_id}: {type(exc).__name__}: {exc}")
    try:
        remaining = await _count_labelled_containers(docker, [run_id for run_id in run_ids if run_id])
    except Exception as exc:
        errors.append(f"list remaining: {type(exc).__name__}: {exc}")
        remaining = -1
    return {"injected_remaining_after_cleanup": remaining, "cleanup_errors": errors}


async def inject_orphan_containers(
    docker: Any,
    *,
    orphan_run_id: str,
    foreign_run_id: str,
    machine_id: str,
    foreign_machine_id: str,
    created_at_epoch: int,
    image: str = SANDBOX_IMAGE,
) -> dict[str, Any]:
    created_label = str(created_at_epoch)
    orphan_labels = {RUN_LABEL: orphan_run_id, MACHINE_LABEL: machine_id, CREATED_AT_LABEL: created_label}
    foreign_labels = {RUN_LABEL: foreign_run_id, MACHINE_LABEL: foreign_machine_id, CREATED_AT_LABEL: created_label}
    orphan: Any = None
    foreign: Any = None
    try:
        orphan = await docker.containers.create(
            config={"Image": image, "Cmd": ["sleep", "3600"], "Labels": orphan_labels},
            name=f"{ORPHAN_CONTAINER_PREFIX}{orphan_run_id[:12]}",
        )
        foreign = await docker.containers.create(
            config={"Image": image, "Cmd": ["sleep", "3600"], "Labels": foreign_labels},
            name=f"{FOREIGN_CONTAINER_PREFIX}{foreign_run_id[:12]}",
        )
        await orphan.start()
        await foreign.start()
    except Exception:
        ids = [getattr(container, "id", "") for container in (orphan, foreign) if container is not None]
        with contextlib.suppress(Exception):
            await cleanup_injected_containers(docker, container_ids=ids, run_ids=[orphan_run_id, foreign_run_id])
        raise
    return {
        "orphan_container_id": orphan.id,
        "foreign_container_id": foreign.id,
        "orphan_run_id": orphan_run_id,
        "foreign_run_id": foreign_run_id,
        "orphan_machine_id": machine_id,
        "foreign_machine_id": foreign_machine_id,
        "orphan_created_at_label": created_label,
        "orphan_initial_exists": True,
        "foreign_initial_exists": True,
        "injected_at_epoch": int(time.time()),
    }


async def _read_reconciler_stats(redis_client: Any) -> dict[str, Any] | None:
    raw = await redis_client.get(RECONCILER_STATS_KEY)
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _epoch_from_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


async def observe_and_cleanup_orphans(
    docker: Any,
    redis_client: Any,
    *,
    orphan_id: str,
    foreign_id: str,
    orphan_run_id: str,
    foreign_run_id: str,
    not_before_epoch: float,
    deadline_seconds: float,
) -> dict[str, Any]:
    started = time.monotonic()
    deadline = started + deadline_seconds
    evidence: dict[str, Any] = {
        "orphan_destroyed": False,
        "orphan_destroy_elapsed_seconds": None,
        "foreign_survived": False,
        "reconciler_stats": None,
        "reconciler_stats_after_injection": False,
    }
    try:
        while True:
            if not await container_exists(docker, orphan_id):
                evidence["orphan_destroyed"] = True
                evidence["orphan_destroy_elapsed_seconds"] = round(time.monotonic() - started, 3)
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(2.0)
        stats_deadline = time.monotonic() + min(30.0, deadline_seconds)
        while True:
            stats = await _read_reconciler_stats(redis_client)
            if stats is not None:
                evidence["reconciler_stats"] = stats
                last_epoch = _epoch_from_iso(stats.get("last_run_at"))
                if last_epoch is not None and last_epoch >= not_before_epoch - 1.0 and int(stats.get("orphans_destroyed") or 0) >= 1:
                    evidence["reconciler_stats_after_injection"] = True
                    break
            if time.monotonic() >= stats_deadline:
                break
            await asyncio.sleep(1.0)
        evidence["foreign_survived"] = await container_exists(docker, foreign_id)
    finally:
        cleanup = await cleanup_injected_containers(
            docker,
            container_ids=[orphan_id, foreign_id],
            run_ids=[orphan_run_id, foreign_run_id],
        )
        evidence["injected_remaining_after_cleanup"] = cleanup["injected_remaining_after_cleanup"]
        evidence["cleanup_errors"] = cleanup["cleanup_errors"]
    return evidence


async def run_proof() -> dict[str, Any]:
    import aiodocker

    dsn = _database_url()
    redis_url = _redis_url()
    docker_host = _docker_host()
    workspace_network = _workspace_network()
    expected_machine_id = _expected_machine_id()
    denied_proxy_status = await probe_denied_proxy_path(docker_host)

    redis_client = await open_redis(redis_url)
    initial_ids, initial_raw = await worker_ids_from_stats(redis_client)
    if len(initial_ids) < 2:
        initial_ids = await wait_for_workers(redis_client, expected=2, deadline_seconds=120)
        _, initial_raw = await worker_ids_from_stats(redis_client)

    conn = await open_database(dsn)
    docker = aiodocker.Docker(url=docker_host)
    observer: WorkspaceObserver | None = None
    try:
        topology = await seed_topology(conn, cap=ORG_CAP, run_count=RUN_COUNT, workspace_network=workspace_network)
        await seed_policy_decisions(_sqlalchemy_database_url(), topology)
        observer = WorkspaceObserver(docker, run_ids=topology.run_ids)
        await observer.start()
        sampler_stop = asyncio.Event()
        attribution_stop = asyncio.Event()
        marker_task = asyncio.create_task(sample_peak_live_markers(dsn, topology.run_ids, sampler_stop))
        attribution_task = asyncio.create_task(capture_job_attribution(redis_client, topology.run_ids, attribution_stop))
        try:
            await enqueue_runs(redis_client, topology)
            statuses = await wait_for_terminal(conn, topology.run_ids, deadline_seconds=300)
        finally:
            sampler_stop.set()
            attribution_stop.set()
            peak_markers, peak_marker_ids, marker_samples = await marker_task
            attribution = await attribution_task
        attempts = await wait_for_completed_attempts(conn, topology.run_ids, deadline_seconds=120)
        initial_markers, final_markers = await wait_for_no_remaining_markers(conn, topology.run_ids, deadline_seconds=130)
        remaining_containers = await wait_for_workspace_cleanup(docker, topology.run_ids, deadline_seconds=90)
        registered_ids, registered_raw = await worker_ids_from_stats(redis_client)
        claim_rows = await conn.fetch(
            "SELECT id::text AS id, status, claim_count FROM runs WHERE id = ANY($1::uuid[])",
            list(topology.run_ids),
        )
    finally:
        if observer is not None:
            with contextlib.suppress(Exception):
                await observer.stop()
        with contextlib.suppress(Exception):
            await docker.close()
        await conn.close()
        with contextlib.suppress(Exception):
            await redis_client.aclose()

    run_ids = [str(run_id) for run_id in topology.run_ids]
    claim_counts = {row["id"]: int(row["claim_count"] or 0) for row in claim_rows}
    resets = [row for row in attempts if row["terminal_reason"] == "reset"]
    networks = {run_id: sorted(values) for run_id, values in sorted(observer.networks_by_run.items())}
    evidence = {
        "cap": ORG_CAP,
        "run_ids": run_ids,
        "statuses": statuses,
        "peak_live_markers": peak_markers,
        "peak_live_marker_run_ids": peak_marker_ids,
        "marker_samples": marker_samples,
        "creates_per_run": {key: int(value) for key, value in sorted(observer.creates.items())},
        "peak_concurrent_workspace_containers": observer.peak_concurrent,
        "peak_concurrent_run_ids": observer.peak_run_ids,
        "container_samples": observer.samples,
        "reset_capacity_attempts": len(resets),
        "reset_error_codes": sorted({str(row["error_code"]) for row in resets}),
        "runs_with_completed_attempt": len({row["run_id"] for row in attempts if row["terminal_reason"] == "completed"}),
        "completed_attempt_rows": sum(1 for row in attempts if row["terminal_reason"] == "completed"),
        "runs_claimed_more_than_once": sum(1 for count in claim_counts.values() if count > 1),
        "claim_counts": claim_counts,
        "attempt_rows": attempts,
        "terminal_markers_initial": initial_markers,
        "terminal_markers_final": final_markers,
        "remaining_workspace_containers": remaining_containers,
        "workspace_network": workspace_network,
        "workspace_networks_by_run": networks,
        "expected_machine_id": expected_machine_id,
        "workspace_machine_ids_by_run": {run_id: list(labels) for run_id, labels in sorted(observer.machine_ids_by_run.items())},
        "workspace_machine_ids": sorted(observer.machine_ids),
        "workspace_images": sorted(observer.images),
        "workspace_sampling_list_errors": observer.list_errors,
        "workspace_inspection_errors": observer.inspect_errors,
        "initial_worker_ids": sorted(initial_ids),
        "initial_worker_stats_members": initial_raw,
        "registered_worker_ids": sorted(registered_ids),
        "registered_worker_stats_members": registered_raw,
        "job_worker_ids": sorted(attribution.job_worker_ids),
        "job_attributed_runs": sorted(attribution.runs_attributed),
        "attribution_samples": attribution.samples,
        "socket_proxy_denied_path": PROXY_DENIED_PROBE_PATH,
        "socket_proxy_denied_status": denied_proxy_status,
    }
    try:
        validate_evidence(evidence)
    except EvidenceError:
        summary = {
            key: evidence.get(key)
            for key in (
                "initial_worker_ids",
                "registered_worker_ids",
                "initial_worker_stats_members",
                "registered_worker_stats_members",
                "job_worker_ids",
                "job_attributed_runs",
                "claim_counts",
                "attempt_rows",
                "peak_live_markers",
                "peak_concurrent_workspace_containers",
                "reset_capacity_attempts",
                "reset_error_codes",
                "socket_proxy_denied_path",
                "socket_proxy_denied_status",
            )
        }
        print(f"evidence summary: {json.dumps(summary, sort_keys=True, default=list)}", file=sys.stderr)
        raise
    return evidence


def _parse_payload(raw: str) -> dict[str, Any]:
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise EvidenceError("orphan payload must be a JSON object")
    return parsed


def _orphan_inject_main(payload: dict[str, Any]) -> int:
    async def _run() -> dict[str, Any]:
        import aiodocker

        docker = aiodocker.Docker(url=_docker_host())
        try:
            return await inject_orphan_containers(
                docker,
                orphan_run_id=str(payload["orphan_run_id"]),
                foreign_run_id=str(payload["foreign_run_id"]),
                machine_id=_expected_machine_id(),
                foreign_machine_id=str(payload["foreign_machine_id"]),
                created_at_epoch=int(payload["created_at_epoch"]),
                image=str(payload.get("image") or SANDBOX_IMAGE),
            )
        finally:
            with contextlib.suppress(Exception):
                await docker.close()

    try:
        evidence = asyncio.run(_run())
    except Exception as exc:
        print(f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps({'error': f'{type(exc).__name__}: {exc}'})}", flush=True)
        return 1
    print(f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps(evidence, sort_keys=True)}", flush=True)
    return 0


def _orphan_observe_main(payload: dict[str, Any]) -> int:
    async def _run() -> dict[str, Any]:
        import aiodocker

        docker = aiodocker.Docker(url=_docker_host())
        redis_client = await open_redis(_redis_url())
        try:
            return await observe_and_cleanup_orphans(
                docker,
                redis_client,
                orphan_id=str(payload["orphan_container_id"]),
                foreign_id=str(payload["foreign_container_id"]),
                orphan_run_id=str(payload["orphan_run_id"]),
                foreign_run_id=str(payload["foreign_run_id"]),
                not_before_epoch=float(payload["not_before_epoch"]),
                deadline_seconds=float(payload["deadline_seconds"]),
            )
        finally:
            with contextlib.suppress(Exception):
                await docker.close()
            with contextlib.suppress(Exception):
                await redis_client.aclose()

    try:
        evidence = asyncio.run(_run())
    except Exception as exc:
        print(f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps({'error': f'{type(exc).__name__}: {exc}'})}", flush=True)
        return 1
    print(f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps(evidence, sort_keys=True)}", flush=True)
    ok = evidence.get("orphan_destroyed") is True and evidence.get("foreign_survived") is True and evidence.get("reconciler_stats_after_injection") is True and evidence.get("injected_remaining_after_cleanup") == 0 and not evidence.get("cleanup_errors")
    return 0 if ok else 1


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("orphan-inject", "orphan-observe"):
        try:
            payload = _parse_payload(sys.argv[2])
        except Exception as exc:
            print(f"{ORPHAN_EVIDENCE_PREFIX}{json.dumps({'error': f'{type(exc).__name__}: {exc}'})}", flush=True)
            return 1
        if sys.argv[1] == "orphan-inject":
            return _orphan_inject_main(payload)
        return _orphan_observe_main(payload)
    os.environ.setdefault("SAQ_REENQUEUE_WINDOW", "2")
    os.environ.setdefault("RUNNER_CAPACITY_GATE_ENABLED", "true")
    os.environ.setdefault("SAQ_RUNS_QUEUE", RUNS_QUEUE)
    os.environ.setdefault("SAQ_RUN_RETRIES", "20")
    os.environ.setdefault("SAQ_RETRY_DELAY", "2")
    os.environ.setdefault("SAQ_RUN_TIMEOUT", "600")
    os.environ.setdefault("SAQ_WORKER_CONCURRENCY", "3")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        evidence = asyncio.run(run_proof())
    except EvidenceError as exc:
        print(f"Helm runner replica proof failed: {exc}", file=sys.stderr)
        return 1
    print(f"{EVIDENCE_PREFIX}{json.dumps(evidence, sort_keys=True, default=list)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
