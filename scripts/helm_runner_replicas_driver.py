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
from typing import Any

RUNS_QUEUE = "runs"
PROOF_WORKSPACE_NETWORK = "farna-runner-proof-workspace"
RUN_LABEL = "farna-control.run.id"
MACHINE_LABEL = "farna-control.machine.id"
TERMINAL_STATUSES = frozenset({"complete", "failed", "cancelled", "rejected", "superseded"})
SANDBOX_IMAGE = "bash:5.2"
ORG_CAP = 2
RUN_COUNT = 4
NODE_ID = "capacity-node"
SCRIPT_COMMAND = "printf '%s' '{\"status\":\"completed\"}' > /home/user/output.json; sleep 8"
EVIDENCE_PREFIX = "HELM_RUNNER_REPLICA_EVIDENCE "
POSTGRESQL_URL = "postgresql://"
POSTGRESQL_ASYNCPG_URL = "postgresql+asyncpg://"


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


async def run_proof() -> dict[str, Any]:
    import aiodocker

    dsn = _database_url()
    redis_url = _redis_url()
    docker_host = _docker_host()
    workspace_network = _workspace_network()
    expected_machine_id = _expected_machine_id()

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
            )
        }
        print(f"evidence summary: {json.dumps(summary, sort_keys=True, default=list)}", file=sys.stderr)
        raise
    return evidence


def main() -> int:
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
