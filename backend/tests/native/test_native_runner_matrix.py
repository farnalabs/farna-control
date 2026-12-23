"""FAR-3494: a native install proves multiple runners under one org cap.

This suite drives a REAL native install (the signed Linux bundle installed from
``scripts/install.sh --from-file`` and booted by the launcher, orchestrated by
``scripts/linux/native-runner-matrix.sh``). It is collected only when the
smoke driver hands over the install facts (``FARNA_NATIVE_MATRIX_*``); every
other run skips the module.

What it proves, all from real runtime evidence:

* the bundled MXC executor resolves from ``<install_root>/mxc/lxc-exec`` and the
  launcher establishes a LOCAL Docker endpoint at boot (Runners status reports
  the local sandbox proven and the engine configured; the seeded Bundled Runner
  (Docker) profile is dispatchable);
* **Native default: two ``saq-runs`` workers, split local concurrency**: the
  launcher starts two runs workers (``SAQ_RUNS_WORKER_COUNT`` unset, default
  2; child names ``saq-runs`` and ``saq-runs-2``). Asserted from product
  records at runtime: ``farna-control status --json`` reports both workers
  alive with distinct pids; each worker's ``/proc/<pid>/environ`` carries
  ``SAQ_RUNS_WORKER_COUNT=2`` and its own ``SAQ_RUNS_WORKER_INDEX`` (0/1) with
  no ``FARNA_CONTROL_MAX_LOCAL_CONCURRENCY`` override; the shipped
  ``effective_local_concurrency(2, worker_count=2, worker_index=i)`` is 1 per
  worker, so the deployment-wide total of 2 is a per-worker semaphore of 1 and
  a host total of 2. The scenario proves both halves from runtime evidence:
  the per-worker semaphore bounds each worker's overlapping executor processes
  at 1 (parent-pid attribute), and the host reaches 2 with the two distinct
  worker parents.
* **Matrix A (cap 2, two local MXC profiles)**: four sandbox_agent nodes across
  two local MXC profiles, triggered in two stages so the cap binds
  deterministically: an admission batch of exactly ``cap`` runs first (each
  admission snapshot excludes its own row and counts at most ``cap - 1``
  others, so the batch cannot all-park), then the remaining runs while the
  admission batch's live markers hold the cap. The remaining runs are waited
  into the sustained parked state (``pending`` + ``org_capacity_limited``) and
  re-claimed after the re-dispatch TTL. Sampled maxima (0.2s DB poll, 0.2s
  ``/proc`` poll): the live dispatch-marker population reaches 2 and is never
  sampled above 2, and at most 2 REAL bundled-executor processes overlap (the
  org cap; the two admission runs may both land on either worker, so the
  exact host-capacity-2 reach is proved by the cap-absent scenario below,
  where SAQ job concurrency guarantees both workers take work). All
  four complete, each runs once in its own workspace, both profiles' workspaces
  are used, and no dispatch marker leaks (after terminal or after the shipped
  reconciliation sweep);
* **Matrix A (cap absent)**: with no org cap the gate does not hold the five
  runs (sampled markers reach 5). The matrix pins ``SAQ_WORKER_CONCURRENCY=3``
  (operator setting) so two workers offer 6 SAQ job slots: all five runs are
  claimed at once (live markers reach 5, above the absent-key default 4) while
  no single worker can hold all five (max 3 each), so BOTH workers provably
  execute work. Each worker's effective local semaphore is 1, so the real
  host execution peak is exactly 2, reached with the two distinct worker
  parent pids, and no single worker parent ever overlaps two executions; the
  runs' ``claimed_by`` records name exactly those two worker identities; every
  run is claimed exactly once (product records);
* **Matrix B (Docker)**: a sandbox_agent node runs through the seeded Bundled
  Runner (Docker) profile - the Docker engine records the workspace container
  create/start/exec, the node output proves the in-container command ran, and
  the container is gone after teardown;
* **Matrix B (mixed providers)**: one local MXC node and one Docker node run
  concurrently under the same org cap 2 (both markers live at once, both
  providers execute, each claimed once), and under cap 1 the local run is
  admitted first, holds the cap, the Docker run is triggered into it, parks
  (``pending`` + ``org_capacity_limited``), is re-claimed after the TTL, and
  the two executions never overlap - the cap holds across ``local`` and
  ``runner_docker``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncGenerator
from typing import Any

import aiodocker
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from farna.db.crud.run import ERROR_CODE_ORG_CAPACITY_LIMITED
from farna.settings import effective_local_concurrency
from tests.docker._two_worker_harness import claim_counts, wait_for_completed_attempts
from tests.native._native_matrix import (
    DockerEngineObserver,
    MxcProcessObserver,
    NativeMatrixApi,
    NativeMatrixConfig,
    NativeMatrixError,
    child_pids_of,
    container_absent,
    launcher_status,
    marker_bearing_run_ids,
    read_proc_cmdline,
    read_proc_environ,
    run_claimed_by,
    run_diagnostics,
    sample_markers_until_terminal,
    script_node,
    seed_stale_terminal_marker,
    wait_until_live_markers_reach,
    wait_until_markers_cleared,
    wait_until_runs_parked,
)

pytestmark = [pytest.mark.integration]

_log = logging.getLogger(__name__)

_seed_config = NativeMatrixConfig.from_env()
if _seed_config is None:
    pytest.skip(
        "native runner matrix preconditions are not configured (run scripts/linux/native-runner-matrix.sh, which exports FARNA_NATIVE_MATRIX_*)",
        allow_module_level=True,
    )

#: Script hold time: wide enough that the cap-sized admission batch holds the
#: cap long enough for the test to observe the live markers, trigger the
#: remaining runs while the cap is held, and wait them into the sustained
#: parked state (pending + org_capacity_limited), without relying on trigger
#: latency. The parked state itself persists for the re-dispatch TTL (~300s).
_HOLD_SECONDS = 30


@pytest.fixture(scope="module")
def matrix_config() -> NativeMatrixConfig:
    assert _seed_config is not None
    return _seed_config


@pytest_asyncio.fixture(scope="module")
async def matrix_engine(matrix_config: NativeMatrixConfig) -> AsyncGenerator[AsyncEngine, None]:
    engine = create_async_engine(matrix_config.database_admin_url, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="module")
async def api(matrix_config: NativeMatrixConfig) -> AsyncGenerator[NativeMatrixApi, None]:
    client = NativeMatrixApi(matrix_config)
    await client.login()
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture(scope="module")
async def docker_engine() -> AsyncGenerator[Any, None]:
    docker = aiodocker.Docker()
    try:
        await docker.version()
    except Exception as exc:
        with contextlib.suppress(Exception):
            await docker.close()
        raise NativeMatrixError(f"the native runner matrix requires a reachable Docker engine: {exc}") from exc
    try:
        yield docker
    finally:
        with contextlib.suppress(Exception):
            await docker.close()


def _log_evidence(scenario: str, values: dict[str, Any]) -> None:
    detail = " ".join(f"{key}={value}" for key, value in values.items())
    _log.info("FAR-3494 native matrix [%s] %s", scenario, detail)


async def _create_bound_pipeline(api: NativeMatrixApi, *, name: str, profile_id: str, node_id: str) -> str:
    pipeline_id = await api.create_pipeline(name)
    await api.bind_environment_profile(pipeline_id, profile_id)
    await api.replace_graph(pipeline_id, script_node(node_id, hold_seconds=_HOLD_SECONDS))
    return pipeline_id


async def _trigger_runs(api: NativeMatrixApi, plan: list[tuple[str, str]]) -> list[tuple[uuid.UUID, str]]:
    """Trigger every run in *plan* concurrently from one barrier, preserving order.

    The barrier is only used where it CANNOT park every run:

    * an ADMISSION BATCH of exactly ``cap`` runs: each run's claim-time
      admission snapshot excludes its own row, so with a batch of ``cap``
      concurrent claims every snapshot can count at most ``cap - 1`` other
      running runs (strictly below the cap) and all are admitted;
    * the OVERFLOW batch, triggered by the caller only AFTER the admission
      batch's live markers are observed holding the cap: every overflow run
      then sees a full cap and is demoted to ``pending``
      (``org_capacity_limited``), which the caller waits for on the sustained
      product-record state.

    Stateless concurrent triggering of more than ``cap`` runs is deliberately
    NOT used: when every run claims in the same admission window each snapshot
    can count the other claimed runs, demote ALL of them, and the recovery
    waits a full re-dispatch TTL (SAQ_RUN_TTL=300s plus the reconcile tick).
    """
    if not plan:
        return []
    release = asyncio.Event()

    async def _one(pipeline_id: str, token: str) -> tuple[uuid.UUID, str]:
        await release.wait()
        return uuid.UUID(await api.trigger_run(pipeline_id, matrix_token=token)), token

    tasks = [asyncio.create_task(_one(pipeline_id, token)) for pipeline_id, token in plan]
    # Let every task reach the barrier before releasing them together.
    for _ in range(10):
        await asyncio.sleep(0)
    release.set()
    return list(await asyncio.gather(*tasks))


async def _stop_observers(observers: tuple[Any, ...], *, active_error: BaseException | None) -> None:
    """Stop every started observer, surfacing stop errors only without a primary error.

    Each stop is isolated in its own suppression so a failed observer's stop
    can never mask the original failure; when the test body succeeded, a
    sampler/consumer failure recorded in stop() is still raised.
    """
    stop_errors: list[Exception] = []
    for observer in observers:
        try:
            await observer.stop()
        except Exception as exc:
            _log.warning("observer stop failed: %r", exc)
            stop_errors.append(exc)
    if active_error is None and stop_errors:
        raise stop_errors[0]


async def _assert_node_output(api: NativeMatrixApi, run_id: uuid.UUID, node_id: str, token: str) -> None:
    payload = await api.node_output(run_id, node_id)
    output = payload.get("output")
    assert isinstance(output, dict), f"node output for run {run_id} is not an object: {payload}"
    assert output.get("status") == "completed", f"node output for run {run_id} did not report completed: {output}"
    assert output.get("summary") == f"matrix-proof-{token}", f"node output for run {run_id} does not carry this run's token: {output}"


async def _seeded_bundled_runner_profile(api: NativeMatrixApi) -> dict[str, Any]:
    profiles = await api.list_profiles()
    matches = [profile for profile in profiles if profile.get("name") == "Bundled Runner (Docker)"]
    assert len(matches) == 1, f"expected exactly one seeded Bundled Runner (Docker) profile, saw {len(matches)}"
    profile = matches[0]
    assert profile.get("provider_type") == "runner_docker", f"seeded Bundled Runner profile has provider_type={profile.get('provider_type')!r}"
    return profile


async def _wait_for_docker_teardown(docker: Any, observer: DockerEngineObserver, run_id: uuid.UUID, *, deadline_seconds: float = 45.0) -> bool:
    """Wait until every workspace container created for *run_id* is gone."""
    deadline = time.monotonic() + deadline_seconds
    container_ids: frozenset[str] = frozenset()
    while time.monotonic() < deadline:
        container_ids = observer.container_ids_for_run(run_id)
        if container_ids:
            break
        await asyncio.sleep(0.25)
    if not container_ids:
        return False
    for container_id in container_ids:
        if not await container_absent(docker, container_id, deadline_seconds=deadline_seconds):
            return False
    return True


def _intervals_overlap(first: tuple[float, float], second: tuple[float, float]) -> bool:
    return max(first[0], second[0]) < min(first[1], second[1])


async def _wait_for_two_runs_workers(matrix_config: NativeMatrixConfig, *, deadline_seconds: float = 90.0) -> dict[str, Any]:
    """Wait until the installed CLI reports BOTH default runs workers alive.

    The ``saq-runs`` component is the launcher's own product record: it lists
    the worker child names and pids, the observed alive count and the expected
    count. The native default is two runs workers (``SAQ_RUNS_WORKER_COUNT``
    unset, Settings default 2).
    """
    deadline = time.monotonic() + deadline_seconds
    last_component: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        status = await launcher_status(matrix_config)
        component = (status.get("components") or {}).get("saq-runs")
        if isinstance(component, dict):
            last_component = component
            pids = component.get("pids")
            if component.get("alive") is True and component.get("workers") == 2 and component.get("workers_expected") == 2 and isinstance(pids, dict) and len(pids) == 2:
                return component
        await asyncio.sleep(1.0)
    raise NativeMatrixError(f"the installed launcher did not report two alive saq-runs workers within {deadline_seconds:.0f}s; last component={last_component}")


async def _assert_default_two_worker_split(matrix_config: NativeMatrixConfig) -> tuple[dict[str, int], dict[str, int]]:
    """Assert the launcher's native two-worker topology and per-worker limits.

    Returns ``(worker_pids_by_name, per_worker_limit_by_name)``. Every fact
    comes from runtime evidence: the CLI's status product record for the two
    runs-worker shims the supervisor kept alive, the single real SAQ worker
    child each shim spawned, that worker's own ``/proc/<pid>/environ`` for the
    count/index split env the launcher composed, and the shipped split
    resolver applied to that real total/count/index.
    """
    component = await _wait_for_two_runs_workers(matrix_config)
    raw_shim_pids = component.get("pids")
    assert isinstance(raw_shim_pids, dict), f"the saq-runs status carries no pid map: {component}"
    shim_pids = {str(name): int(pid) for name, pid in raw_shim_pids.items()}
    assert set(shim_pids) == {"saq-runs", "saq-runs-2"}, f"the native default must launch saq-runs and saq-runs-2, status reported {sorted(shim_pids)}"
    assert len(set(shim_pids.values())) == 2, f"the two runs-worker shims must have distinct pids, status reported {shim_pids}"
    expected_index = {"saq-runs": 0, "saq-runs-2": 1}
    worker_pids: dict[str, int] = {}
    limits: dict[str, int] = {}
    worker_envs: dict[str, dict[str, str]] = {}
    for name, index in expected_index.items():
        children = child_pids_of(shim_pids[name])
        assert len(children) == 1, f"runs-worker shim {name} (pid {shim_pids[name]}) should have exactly one child worker, saw {children}"
        worker_pid = children[0]
        cmdline = read_proc_cmdline(worker_pid)
        assert any("saq" in arg for arg in cmdline), f"the child of shim {name} (pid {worker_pid}) is not the SAQ worker: cmdline={cmdline}"
        worker_pids[name] = worker_pid
        env = read_proc_environ(worker_pid)
        worker_envs[name] = {
            "SAQ_RUNS_WORKER_COUNT": env.get("SAQ_RUNS_WORKER_COUNT", ""),
            "SAQ_RUNS_WORKER_INDEX": env.get("SAQ_RUNS_WORKER_INDEX", ""),
            "SAQ_WORKER_CONCURRENCY": env.get("SAQ_WORKER_CONCURRENCY", ""),
            "MAX_LOCAL_OVERRIDE": env.get("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", ""),
        }
        assert env.get("SAQ_RUNS_WORKER_COUNT") == "2", f"worker {name} (pid {worker_pid}) does not carry the native default count 2: {worker_envs[name]}"
        assert env.get("SAQ_RUNS_WORKER_INDEX") == str(index), f"worker {name} (pid {worker_pid}) carries the wrong worker index: {worker_envs[name]}"
        assert env.get("SAQ_WORKER_CONCURRENCY") == "3", f"worker {name} (pid {worker_pid}) does not carry the matrix-pinned SAQ job concurrency 3: {worker_envs[name]}"
        assert "FARNA_CONTROL_MAX_LOCAL_CONCURRENCY" not in env, f"worker {name} (pid {worker_pid}) carries an explicit local-concurrency override; this scenario proves the default total of 2: {env.get('FARNA_CONTROL_MAX_LOCAL_CONCURRENCY')!r}"
        limits[name] = effective_local_concurrency(2, worker_count=2, worker_index=index)
    assert len(set(worker_pids.values())) == 2, f"the two runs workers must be distinct processes, saw {worker_pids}"
    assert limits == {"saq-runs": 1, "saq-runs-2": 1}, f"each of the two workers must get a local-concurrency share of 1 from total 2, got {limits}"
    assert sum(limits.values()) == 2, f"the host local-concurrency total (sum across workers) must be 2, got {sum(limits.values())}"
    _log_evidence(
        "worker split",
        {
            "shim_pids": shim_pids,
            "worker_pids": worker_pids,
            "per_worker_limits": limits,
            "host_total": sum(limits.values()),
            "worker_envs": worker_envs,
        },
    )
    return worker_pids, limits


# ---------------------------------------------------------------------------
# Preconditions: the native install's bundled executor and Docker path
# ---------------------------------------------------------------------------


async def test_native_bundle_provides_bundled_executor_and_docker_path(
    matrix_config: NativeMatrixConfig,
    api: NativeMatrixApi,
) -> None:
    executor = matrix_config.bundled_executor
    assert executor.is_file(), f"the bundled MXC executor is missing at {executor}"
    assert os.access(executor, os.X_OK), f"the bundled MXC executor at {executor} is not executable"
    assert not os.environ.get("FARNA_CONTROL_MXC_EXECUTOR"), "FARNA_CONTROL_MXC_EXECUTOR is set; the proof must resolve the bundled executor from the install root"
    status = await api.runners_status()
    assert status.get("engine_configured") is True, f"Runners status reports no Docker engine configured: {status}"
    assert status.get("local_runner_proven") is True, f"Runners status does not report the local sandbox proven: {status}"
    assert status.get("execution_path") == "local_sandboxed", f"Runners status execution_path is {status.get('execution_path')!r}"
    # No structured status field distinguishes "the launcher established
    # FARNA_CONTROL_DOCKER_HOST" from "a local socket happens to answer" —
    # engine_configured is true from the socket alone. The launcher log line
    # is the only direct signal of the boot-time establishment step, so it is
    # asserted here; Matrix B then proves the established endpoint reached the
    # runtime hub (the seeded Bundled Runner profile dispatches a real
    # container with DOCKER_HOST scrubbed from the environment).
    launcher_log = matrix_config.launcher_log_text()
    assert "Bundled Runner using" in launcher_log, "the launcher log carries no Docker endpoint discovery line"
    assert "FARNA_CONTROL_DOCKER_HOST" in launcher_log, "the launcher log does not name the established FARNA_CONTROL_DOCKER_HOST"
    seeded = await _seeded_bundled_runner_profile(api)
    image_ref = str(seeded.get("image_ref") or "")
    assert image_ref.startswith("ghcr.io/farnalabs/farna-control/runner-opencode@sha256:"), f"the seeded Bundled Runner profile carries no first-party image pin: {seeded}"
    assert not image_ref.endswith("sha256:" + "0" * 64), f"the seeded Bundled Runner profile still carries the placeholder digest: {seeded}"
    status_profiles = {str(profile.get("id")): profile for profile in status.get("profiles", [])}
    seeded_health = status_profiles.get(str(seeded.get("id")))
    assert seeded_health is not None, f"Runners status does not list the seeded Bundled Runner profile {seeded.get('id')}: {sorted(status_profiles)}"
    assert seeded_health.get("placeholder_digest") is False, f"Runners status flags the seeded Bundled Runner profile as a placeholder digest: {seeded_health}"
    _log_evidence(
        "preconditions",
        {
            "executor": executor,
            "execution_path": status.get("execution_path"),
            "engine_configured": status.get("engine_configured"),
            "seeded_image_ref": image_ref,
        },
    )


# ---------------------------------------------------------------------------
# Matrix A: two local MXC profiles under one org cap of 2
# ---------------------------------------------------------------------------


async def test_matrix_a_two_local_mxc_profiles_under_org_cap(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
) -> None:
    cap = 2
    suffix = uuid.uuid4().hex[:8]
    set_response = await api.set_concurrency(cap)
    assert set_response.get("sandbox_concurrency_limit") == cap, f"setting the org cap did not persist: {set_response}"
    profile_a = await api.create_local_profile(f"native-matrix-local-a-{suffix}")
    profile_b = await api.create_local_profile(f"native-matrix-local-b-{suffix}")
    node_id = str(uuid.uuid4())
    pipeline_a = await _create_bound_pipeline(api, name=f"native-matrix-pipe-a-{suffix}", profile_id=profile_a, node_id=node_id)
    pipeline_b = await _create_bound_pipeline(api, name=f"native-matrix-pipe-b-{suffix}", profile_id=profile_b, node_id=node_id)
    tokens = [f"mat-{index}-{uuid.uuid4().hex[:10]}" for index in range(4)]
    plan = [(pipeline_a, tokens[0]), (pipeline_b, tokens[1]), (pipeline_a, tokens[2]), (pipeline_b, tokens[3])]
    # Staged trigger schedule: an admission batch of exactly `cap` runs first
    # (cannot all-park: each snapshot excludes its own row and counts at most
    # cap-1 others < cap); once its live markers are observed holding the cap,
    # the remaining runs are triggered into the held cap and parked.
    admission_plan = plan[:cap]
    overflow_plan = plan[cap:]

    observer = MxcProcessObserver(matrix_config.bundled_executor)
    try:
        await observer.start()
        admission_triggered = await _trigger_runs(api, admission_plan)
        admission_run_ids = tuple(run_id for run_id, _token in admission_triggered)
        cap_held_markers = await wait_until_live_markers_reach(
            matrix_engine,
            admission_run_ids,
            expected=cap,
            deadline_seconds=120.0,
        )
        overflow_triggered = await _trigger_runs(api, overflow_plan)
        overflow_run_ids = tuple(run_id for run_id, _token in overflow_triggered)
        # Deterministic: wait for each overflow run's SUSTAINED product-record
        # park state (pending + org_capacity_limited, held for the ~300s
        # re-dispatch TTL), not a sampled pending window.
        parked_errors = await wait_until_runs_parked(
            matrix_engine,
            overflow_run_ids,
            expected_error_code=ERROR_CODE_ORG_CAPACITY_LIMITED,
            deadline_seconds=120.0,
        )
        triggered = admission_triggered + overflow_triggered
        run_ids = admission_run_ids + overflow_run_ids
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=720.0)
    finally:
        await _stop_observers((observer,), active_error=sys.exc_info()[1])

    attempts = await wait_for_completed_attempts(matrix_engine, run_ids, deadline_seconds=120.0)
    statuses = observation.statuses
    claims = await claim_counts(matrix_engine, run_ids)
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    workspaces = {execution.workspace_dir for execution in observer.executions.values()}
    containers_by_workspace = Counter(execution.workspace_dir for execution in observer.executions.values())
    containers_by_profile = Counter(execution.profile_id for execution in observer.executions.values())
    attempts_per_run = Counter(row.run_id for row in attempts)
    completed_attempts = [row for row in attempts if row.terminal_reason == "completed"]
    completed_per_run = Counter(row.run_id for row in completed_attempts)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    _log_evidence(
        "A cap=2",
        {
            "runs": len(run_ids),
            "statuses": sorted(statuses.values()),
            "cap_held_markers": len(cap_held_markers),
            "peak_live_markers": observation.peak,
            "marker_samples": observation.samples,
            "peak_mxc_executions": observer.peak_concurrent,
            "peak_mxc_parents": sorted(observer.peak_parent_pids),
            "per_parent_peak": dict(sorted(observer.per_parent_peak.items())),
            "mxc_samples": observer.samples,
            "executions": len(observer.executions),
            "distinct_workspaces": len(workspaces),
            "workspaces_per_profile": dict(containers_by_profile),
            "claims": sorted(claims.values()),
            "attempts_per_run": sorted(attempts_per_run.values()),
            "parked_runs": len(parked_errors),
            "parked_codes": sorted(set(parked_errors.values())),
        },
    )

    # 1. All four runs completed.
    incomplete = {str(run_id): status for run_id, status in statuses.items() if status != "complete"}
    assert len(statuses) == 4, f"expected 4 runs, saw {len(statuses)}\n{diagnostics}"
    assert not incomplete, f"runs did not all complete: {incomplete}\n{diagnostics}"

    # 2. The org cap bound the live dispatch-marker population (SAMPLED at
    #    ~0.2s, not a zero-tolerance claim): reached 2, never observed above 2.
    assert observation.samples > 0, "the live dispatch-marker sampler never sampled"
    assert observation.peak <= cap, f"live dispatch markers peaked at {observation.peak}, above the org cap of {cap} (runs at peak: {sorted(str(rid) for rid in observation.peak_run_ids)})\n{diagnostics}"
    assert observation.peak == cap, f"live dispatch markers only reached {observation.peak} of the cap of {cap}\n{diagnostics}"
    # The admission batch was observed holding the cap before the overflow
    # batch was triggered (product-record live markers, a sustained state).
    assert len(cap_held_markers) == cap, f"the admission batch held {len(cap_held_markers)} live marker(s), expected the cap of {cap}: {cap_held_markers}"

    # 3. The REAL bundled executor followed the same bound: never more than the
    #    cap of 2 executions overlapped, and no single worker parent overlapped
    #    more than its effective per-worker semaphore of 1. Process evidence
    #    from /proc, not a mock. The exact host-total reach of 2 (both workers
    #    busy at once) is proved deterministically in the cap-absent scenario:
    #    here the two admission runs may both land on either worker, in which
    #    case that worker's per-worker semaphore of 1 serialises them, so an
    #    exact-peak assertion would be a scheduling race.
    assert observer.samples > 0, "the MXC process observer never sampled"
    assert observer.peak_concurrent <= cap, f"{observer.peak_concurrent} bundled MXC executions overlapped, above the cap of {cap} (containers: {sorted(observer.peak_container_ids)})"
    assert observer.peak_concurrent >= 1, "the bundled MXC executor never ran during the cap=2 scenario"
    assert max(observer.per_parent_peak.values(), default=0) <= 1, f"one SAQ runs worker overlapped more than one bundled MXC execution at once (per-worker semaphore is 1): {observer.per_parent_peak}"
    assert observer.executor_paths_seen == {str(matrix_config.bundled_executor.resolve())}, f"executions did not all resolve the bundled executor under <install_root>/mxc: {sorted(observer.executor_paths_seen)}"

    # 4. Each of the four runs executed exactly once, in its own workspace.
    assert len(observer.executions) == 4, f"expected 4 real MXC executions (one per run), observed {len(observer.executions)} (containers: {sorted(observer.executions)})"
    assert len(workspaces) == 4, f"expected 4 distinct MXC workspaces, observed {len(workspaces)}: {sorted(workspaces)}"
    assert set(containers_by_workspace.values()) == {1}, f"a workspace ran more than one execution: {dict(containers_by_workspace)}"

    # 5. Both local MXC profiles were used, with two workspaces each.
    assert set(containers_by_profile) == {profile_a, profile_b}, f"both local MXC profiles must be used; observed profile ids {sorted(str(key) for key in containers_by_profile)} vs expected {sorted([profile_a, profile_b])}"
    assert sorted(containers_by_profile.values()) == [2, 2], f"expected two executions per profile, observed {dict(containers_by_profile)}"

    # 6. The cap was genuinely binding. These are DETERMINISTIC assertions on
    #    the product's own records (not samples):
    #    - the overflow runs were waited into the sustained parked state
    #      (pending with error_code='org_capacity_limited', held for the
    #      ~300s re-dispatch TTL);
    #    - after completion, the parked set is exactly the re-claimed set:
    #      every parked run carries claim_count >= 2, and the admission batch
    #      carries claim_count == 1 (never parked or re-claimed);
    #    - every run recorded exactly ONE execution attempt -- the completed
    #      one -- so a denied claim opened no execution attempt (no run started
    #      while the cap was full: the attempt row is opened only after the
    #      claim-time capacity check passes).
    parked_run_ids = set(parked_errors)
    reclaimed_run_ids = {run_id for run_id, count in claims.items() if count > 1}
    assert parked_run_ids == set(overflow_run_ids), f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} differ from the runs triggered into the held cap {sorted(str(rid) for rid in overflow_run_ids)}\n{diagnostics}"
    assert set(parked_errors.values()) == {ERROR_CODE_ORG_CAPACITY_LIMITED}, f"parked runs did not carry {ERROR_CODE_ORG_CAPACITY_LIMITED}: { {str(key): value for key, value in parked_errors.items()} }"
    assert reclaimed_run_ids == parked_run_ids, f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} differ from the re-claimed runs {sorted(str(rid) for rid in reclaimed_run_ids)}; claims={ {str(key): value for key, value in claims.items()} }\n{diagnostics}"
    assert all(claims[rid] >= 2 for rid in parked_run_ids), f"a parked run was not re-claimed: { {str(k): v for k, v in claims.items()} }"
    assert all(claims[rid] == 1 for rid in admission_run_ids), f"an admission-batch run was re-claimed: { {str(k): v for k, v in claims.items()} }"
    assert set(attempts_per_run) == set(run_ids), f"runs with no execution attempt row: {sorted(str(rid) for rid in set(run_ids) - set(attempts_per_run))}\n{diagnostics}"
    assert set(attempts_per_run.values()) == {1}, f"a run opened more than one execution attempt (a parked claim must open none): { {str(key): value for key, value in attempts_per_run.items()} }\n{diagnostics}"
    assert set(completed_attempts), "no attempt recorded terminal_reason='completed'"
    assert {row.run_id for row in completed_attempts} == set(run_ids), f"runs without a completed attempt: {sorted(str(rid) for rid in set(run_ids) - {row.run_id for row in completed_attempts})}"
    assert set(completed_per_run.values()) == {1}, f"a run recorded more than one completed attempt: { {str(key): value for key, value in completed_per_run.items()} }"

    # 7. Each run's own node output proves its in-workspace execution ran once.
    for run_id, token in triggered:
        await _assert_node_output(api, run_id, node_id, token)

    # 8. No dispatch marker leaked at terminal (population read regardless of status).
    assert not markers_after_terminal, f"a dispatch marker survived the terminal transition: {sorted(str(rid) for rid in markers_after_terminal)}\n{diagnostics}"

    # 9. The shipped reconciliation sweep clears a real candidate. Seed a
    #    deliberately-stale terminal marker and wait for the installed
    #    dispatcher_reconcile cron (saq-system) to clear it.
    stale_run = run_ids[-1]
    await seed_stale_terminal_marker(matrix_engine, stale_run, provider="local")
    markers_before_sweep = await marker_bearing_run_ids(matrix_engine, run_ids)
    assert stale_run in markers_before_sweep, f"the seeded stale marker was not visible on terminal run {stale_run}"
    sweep_seconds = await wait_until_markers_cleared(matrix_engine, run_ids, deadline_seconds=180.0)
    markers_after_sweep = await marker_bearing_run_ids(matrix_engine, run_ids)
    assert not markers_after_sweep, f"a dispatch marker survived the shipped reconcile sweep: {sorted(str(rid) for rid in markers_after_sweep)}"
    _log_evidence("A cap=2 reconcile", {"sweep_seconds": round(sweep_seconds, 1), "markers_after_sweep": len(markers_after_sweep)})


# ---------------------------------------------------------------------------
# Matrix A (cap absent): no org gate; the native two-worker split bounds real
# execution at the default host total of 2 (1 per worker)
# ---------------------------------------------------------------------------


async def test_matrix_a_without_org_cap_local_semaphore_bounds(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
) -> None:
    async with matrix_engine.begin() as conn:
        await conn.execute(
            text("UPDATE organisations SET settings_json = settings_json - 'sandbox_concurrency_limit' WHERE settings_json ? 'sandbox_concurrency_limit'"),
        )
    contract = await api.get_concurrency()
    assert contract.get("sandbox_concurrency_limit") == 4, f"the absent-key default should report 4: {contract}"
    assert contract.get("is_default") is True, f"the absent-key default must report is_default=true: {contract}"
    raw_default = os.environ.get("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "").strip()
    assert raw_default in ("", "2"), f"FARNA_CONTROL_MAX_LOCAL_CONCURRENCY is {raw_default!r}; this scenario proves the documented default of 2"
    # The deployment-wide default total is 2. The native launcher starts TWO
    # runs workers by default (SAQ_RUNS_WORKER_COUNT unset -> Settings 2), and
    # each splits the total to an effective per-worker semaphore of 1, so the
    # host total is the sum across the two workers: 2. Assert the topology and
    # the split from product records/status and each worker's own env first.
    worker_pids, worker_limits = await _assert_default_two_worker_split(matrix_config)
    expected_host_concurrency = sum(worker_limits.values())
    assert expected_host_concurrency == 2, f"expected the two-worker host local-concurrency total to be 2, got {expected_host_concurrency}"

    suffix = uuid.uuid4().hex[:8]
    profile_id = await api.create_local_profile(f"native-matrix-local-nocap-{suffix}")
    node_id = str(uuid.uuid4())
    pipeline_id = await _create_bound_pipeline(api, name=f"native-matrix-pipe-nocap-{suffix}", profile_id=profile_id, node_id=node_id)
    tokens = [f"mat-nocap-{index}-{uuid.uuid4().hex[:10]}" for index in range(5)]
    plan = [(pipeline_id, token) for token in tokens]

    observer = MxcProcessObserver(matrix_config.bundled_executor)
    try:
        await observer.start()
        triggered = await _trigger_runs(api, plan)
        run_ids = tuple(run_id for run_id, _token in triggered)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=300.0)
    finally:
        await _stop_observers((observer,), active_error=sys.exc_info()[1])

    attempts = await wait_for_completed_attempts(matrix_engine, run_ids, deadline_seconds=120.0)
    statuses = observation.statuses
    claims = await claim_counts(matrix_engine, run_ids)
    claimed_by = await run_claimed_by(matrix_engine, run_ids)
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    workspaces = {execution.workspace_dir for execution in observer.executions.values()}
    resets = [row for row in attempts if row.terminal_reason == "reset"]
    worker_identities = {identity for identity in claimed_by.values() if identity}
    _log_evidence(
        "A cap absent",
        {
            "runs": len(run_ids),
            "statuses": sorted(statuses.values()),
            "peak_live_markers": observation.peak,
            "peak_mxc_executions": observer.peak_concurrent,
            "peak_mxc_parents": sorted(observer.peak_parent_pids),
            "per_parent_peak": dict(sorted(observer.per_parent_peak.items())),
            "worker_pids": worker_pids,
            "per_worker_limits": worker_limits,
            "expected_host_local_concurrency": expected_host_concurrency,
            "worker_identities": sorted(worker_identities),
            "claimed_by": {str(key): value for key, value in claimed_by.items()},
            "executions": len(observer.executions),
            "distinct_workspaces": len(workspaces),
            "claims": sorted(claims.values()),
        },
    )

    incomplete = {str(run_id): status for run_id, status in statuses.items() if status != "complete"}
    assert len(statuses) == 5, f"expected 5 runs, saw {len(statuses)}\n{diagnostics}"
    assert not incomplete, f"runs did not all complete: {incomplete}\n{diagnostics}"

    # No org cap: every run's dispatch marker is live at once - the gate is OFF.
    # Five runs exceed the absent-key default of 4, so a flag-on default cap
    # would park one; peak 5 proves the gate is genuinely absent here.
    assert observation.peak == 5, f"with no org cap the live dispatch-marker population should reach 5, saw {observation.peak}\n{diagnostics}"

    # The matrix pins SAQ_WORKER_CONCURRENCY=3, so the two workers offer 6 SAQ
    # job slots (>= 5) and NO single worker can hold all five runs (max 3
    # each): by pigeonhole BOTH workers hold work, which makes the two-worker
    # host peak below deterministic instead of a scheduling race.
    assert len(worker_identities) == 2, f"the five runs must have been claimed by the two distinct runs workers; claimed_by={ {str(k): v for k, v in claimed_by.items()} }"
    assert all(claimed_by.get(run_id) for run_id in run_ids), f"a run carries no claimed_by worker identity: { {str(k): v for k, v in claimed_by.items()} }"
    claim_pids = {identity.rsplit(":", 1)[-1] for identity in worker_identities}
    assert claim_pids == {str(pid) for pid in worker_pids.values()}, f"runs.claimed_by identities {sorted(worker_identities)} do not name the launcher's two runs-worker pids {sorted(worker_pids.values())}"

    # Each worker's effective semaphore is 1 (from the split asserted above).
    # Real process evidence from /proc: at most one bundled executor process
    # per worker parent overlapped, the host peak reached 2 (the sum across the
    # two workers), and the peak sample carried the two distinct worker pids.
    assert observer.samples > 0, "the MXC process observer never sampled"
    assert observer.peak_concurrent <= expected_host_concurrency, f"real MXC executions peaked at {observer.peak_concurrent}, above the two-worker host total {expected_host_concurrency}"
    assert observer.peak_concurrent == expected_host_concurrency, f"real MXC executions only reached {observer.peak_concurrent} of the two-worker host total {expected_host_concurrency}\n{diagnostics}"
    assert max(observer.per_parent_peak.values(), default=0) <= 1, f"one SAQ runs worker overlapped more than one bundled MXC execution at once (effective per-worker semaphore is 1): {observer.per_parent_peak}"
    assert set(observer.per_parent_peak) == set(worker_pids.values()), f"the observed MXC parent pids {sorted(observer.per_parent_peak)} are not exactly the two runs-worker pids {sorted(worker_pids.values())}"
    assert set(observer.peak_parent_pids) == set(worker_pids.values()), f"the peak overlapped MXC executions did not come from both runs workers: peak parents={sorted(observer.peak_parent_pids)} worker pids={sorted(worker_pids.values())}"
    assert observer.executor_paths_seen == {str(matrix_config.bundled_executor.resolve())}, f"unexpected executor paths observed: {sorted(observer.executor_paths_seen)}"
    assert len(observer.executions) == 5, f"expected 5 real MXC executions, observed {len(observer.executions)}"
    assert len(workspaces) == 5, f"expected 5 distinct MXC workspaces, observed {len(workspaces)}"
    assert not [row for row in resets if row.error_code == "capacity.org"], f"an uncapped org recorded a capacity denial: {resets}"
    # Deterministic, from product records: no run was re-claimed (claim_count
    # stays 1 for every run), so no run was ever parked and re-dispatched.
    assert all(count == 1 for count in claims.values()), f"an uncapped org re-claimed a run: { {str(key): value for key, value in claims.items()} }"
    assert not markers_after_terminal, f"a dispatch marker survived the terminal transition: {sorted(str(rid) for rid in markers_after_terminal)}"

    for run_id, token in triggered:
        await _assert_node_output(api, run_id, node_id, token)


# ---------------------------------------------------------------------------
# Matrix B: Docker runner on the native install
# ---------------------------------------------------------------------------


async def test_matrix_b_docker_runner_executes_in_container_and_tears_down(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
    docker_engine: Any,
) -> None:
    cap = 2
    await api.set_concurrency(cap)
    seeded = await _seeded_bundled_runner_profile(api)
    suffix = uuid.uuid4().hex[:8]
    node_id = str(uuid.uuid4())
    pipeline_id = await _create_bound_pipeline(api, name=f"native-matrix-docker-{suffix}", profile_id=str(seeded["id"]), node_id=node_id)
    token = f"mat-docker-{uuid.uuid4().hex[:10]}"

    observer = DockerEngineObserver(docker_engine)
    try:
        await observer.start()
        triggered = await _trigger_runs(api, [(pipeline_id, token)])
        run_id = triggered[0][0]
        run_ids = (run_id,)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=300.0)
        attempts = await wait_for_completed_attempts(matrix_engine, run_ids, deadline_seconds=120.0)
        teardown_complete = await _wait_for_docker_teardown(docker_engine, observer, run_id, deadline_seconds=45.0)
    finally:
        await _stop_observers((observer,), active_error=sys.exc_info()[1])

    statuses = observation.statuses
    claims = await claim_counts(matrix_engine, run_ids)
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    container_ids = observer.container_ids_for_run(run_id)
    action_counts = Counter(event.action.split(":", 1)[0].strip() for event in observer.events_for_run(run_id))
    _log_evidence(
        "B docker single",
        {
            "cap": cap,
            "status": statuses.get(run_id),
            "peak_live_markers": observation.peak,
            "marker_providers": sorted(set(observation.peak_providers.values())),
            "container_ids": len(container_ids),
            "actions": dict(sorted(action_counts.items())),
            "teardown_complete": teardown_complete,
            "claims": sorted(claims.values()),
            "reset_attempts": len([row for row in attempts if row.terminal_reason == "reset"]),
        },
    )

    assert statuses.get(run_id) == "complete", f"the Docker runner run did not complete: {statuses}\n{diagnostics}"
    assert observation.peak == 1, f"expected exactly one live dispatch marker for the single run, saw {observation.peak}"
    assert observation.peak_providers.get(run_id) == "runner_docker", f"the dispatch marker did not attribute the run to runner_docker: {observation.peak_providers}"
    assert len(container_ids) == 1, f"expected exactly one workspace container for the run, engine created {len(container_ids)}: {sorted(container_ids)}"
    assert action_counts.get("create", 0) == 1, f"engine create events: {dict(action_counts)}"
    assert action_counts.get("start", 0) >= 1, f"the workspace container never started: {dict(action_counts)}"
    assert action_counts.get("exec_create", 0) >= 1, f"the engine recorded no in-container exec: {dict(action_counts)}"
    assert action_counts.get("exec_start", 0) >= 1, f"no in-container exec started: {dict(action_counts)}"
    assert teardown_complete, f"the workspace container survived teardown: {sorted(container_ids)}"
    assert not markers_after_terminal, f"a dispatch marker survived the terminal transition: {sorted(str(rid) for rid in markers_after_terminal)}"
    assert not [row for row in attempts if row.terminal_reason == "reset"], f"the single Docker run was capacity-denied at dispatch: {attempts}"
    assert claims.get(run_id) == 1, f"the single Docker run was re-claimed/re-parked: {claims}"
    await _assert_node_output(api, run_id, node_id, token)


async def test_matrix_b_mixed_local_and_docker_under_org_cap(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
    docker_engine: Any,
) -> None:
    cap = 2
    await api.set_concurrency(cap)
    suffix = uuid.uuid4().hex[:8]
    local_profile = await api.create_local_profile(f"native-matrix-mixed-local-{suffix}")
    seeded = await _seeded_bundled_runner_profile(api)
    local_node = str(uuid.uuid4())
    docker_node = str(uuid.uuid4())
    local_pipeline = await _create_bound_pipeline(api, name=f"native-matrix-mixed-local-{suffix}", profile_id=local_profile, node_id=local_node)
    docker_pipeline = await _create_bound_pipeline(api, name=f"native-matrix-mixed-docker-{suffix}", profile_id=str(seeded["id"]), node_id=docker_node)
    local_token = f"mat-mixed-local-{uuid.uuid4().hex[:10]}"
    docker_token = f"mat-mixed-docker-{uuid.uuid4().hex[:10]}"

    mxc_observer = MxcProcessObserver(matrix_config.bundled_executor)
    docker_observer = DockerEngineObserver(docker_engine)
    try:
        await mxc_observer.start()
        await docker_observer.start()
        triggered = await _trigger_runs(api, [(local_pipeline, local_token), (docker_pipeline, docker_token)])
        local_run_id, docker_run_id = triggered[0][0], triggered[1][0]
        run_ids = (local_run_id, docker_run_id)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=300.0)
        attempts = await wait_for_completed_attempts(matrix_engine, run_ids, deadline_seconds=120.0)
        teardown_complete = await _wait_for_docker_teardown(docker_engine, docker_observer, docker_run_id, deadline_seconds=45.0)
        await asyncio.sleep(0.5)
    finally:
        await _stop_observers((mxc_observer, docker_observer), active_error=sys.exc_info()[1])

    statuses = observation.statuses
    claims = await claim_counts(matrix_engine, run_ids)
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    docker_interval = docker_observer.activity_interval(docker_run_id)
    local_executions = list(mxc_observer.executions.values())
    local_interval = (min(entry.first_seen for entry in local_executions), max(entry.last_seen for entry in local_executions)) if local_executions else None
    _log_evidence(
        "B mixed cap=2",
        {
            "cap": cap,
            "statuses": sorted(statuses.values()),
            "peak_live_markers": observation.peak,
            "peak_marker_providers": sorted(set(observation.peak_providers.values())),
            "mxc_executions": len(local_executions),
            "mxc_peak": mxc_observer.peak_concurrent,
            "docker_creates": len(docker_observer.container_ids_for_run(docker_run_id)),
            "mixed_intervals_overlap": bool(local_interval and docker_interval and _intervals_overlap(local_interval, docker_interval)),
            "claims": sorted(claims.values()),
        },
    )

    assert len(statuses) == 2, f"expected 2 runs, saw {len(statuses)}\n{diagnostics}"
    assert all(status == "complete" for status in statuses.values()), f"the mixed pair did not both complete: {statuses}\n{diagnostics}"
    assert observation.peak == cap, f"live dispatch markers should reach the shared cap of {cap} across both providers, saw {observation.peak}\n{diagnostics}"
    assert set(observation.peak_providers.values()) == {"local", "runner_docker"}, f"the live marker population at peak did not carry both providers: {observation.peak_providers}"
    assert mxc_observer.peak_concurrent == 1, f"expected exactly one local MXC execution for the local run, saw {mxc_observer.peak_concurrent}"
    assert len(mxc_observer.executions) == 1, f"expected exactly one real MXC execution, saw {len(mxc_observer.executions)}"
    assert docker_observer.peak_concurrent_for(run_ids) == 1, f"expected exactly one live workspace container for the Docker run, saw {docker_observer.peak_concurrent_for(run_ids)}"
    assert teardown_complete, "the Docker workspace container survived teardown"
    assert local_interval is not None, "no real MXC execution was observed for the local run"
    assert docker_interval is not None, "no Docker container activity interval was observed"
    assert _intervals_overlap(local_interval, docker_interval), f"the local MXC execution and the Docker container did not overlap: local={local_interval} docker={docker_interval}"
    assert not markers_after_terminal, f"a dispatch marker survived the terminal transition: {sorted(str(rid) for rid in markers_after_terminal)}"
    assert not [row for row in attempts if row.terminal_reason == "reset"], f"a run in the cap=2 mixed pair was capacity-denied at dispatch: {attempts}"
    # Deterministic from product records: a cap-sized pair at cap 2 cannot
    # all-park (each admission snapshot excludes its own row and counts at
    # most 1 other < 2), so every run was claimed exactly once.
    assert all(count == 1 for count in claims.values()), f"a run in the cap=2 mixed pair was re-claimed/re-parked: { {str(k): v for k, v in claims.items()} }"
    await _assert_node_output(api, local_run_id, local_node, local_token)
    await _assert_node_output(api, docker_run_id, docker_node, docker_token)


async def test_matrix_b_cross_provider_cap_binds_at_one(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
    docker_engine: Any,
) -> None:
    cap = 1
    await api.set_concurrency(cap)
    suffix = uuid.uuid4().hex[:8]
    local_profile = await api.create_local_profile(f"native-matrix-mixed1-local-{suffix}")
    seeded = await _seeded_bundled_runner_profile(api)
    local_node = str(uuid.uuid4())
    docker_node = str(uuid.uuid4())
    local_pipeline = await _create_bound_pipeline(api, name=f"native-matrix-mixed1-local-{suffix}", profile_id=local_profile, node_id=local_node)
    docker_pipeline = await _create_bound_pipeline(api, name=f"native-matrix-mixed1-docker-{suffix}", profile_id=str(seeded["id"]), node_id=docker_node)
    local_token = f"mat-one-local-{uuid.uuid4().hex[:10]}"
    docker_token = f"mat-one-docker-{uuid.uuid4().hex[:10]}"

    mxc_observer = MxcProcessObserver(matrix_config.bundled_executor)
    docker_observer = DockerEngineObserver(docker_engine)
    try:
        await mxc_observer.start()
        await docker_observer.start()
        # Staged trigger schedule at cap 1: the local run is the admission
        # batch (a single run at cap 1 cannot self-demote: its snapshot
        # excludes its own row and counts 0 others < 1). Once its live marker
        # is observed holding the cap, the Docker run is triggered into the
        # held cap, demoted to pending (org_capacity_limited) and waited for on
        # that sustained product-record state.
        local_triggered = await _trigger_runs(api, [(local_pipeline, local_token)])
        local_run_id = local_triggered[0][0]
        cap_held_markers = await wait_until_live_markers_reach(
            matrix_engine,
            (local_run_id,),
            expected=cap,
            deadline_seconds=120.0,
        )
        docker_triggered = await _trigger_runs(api, [(docker_pipeline, docker_token)])
        docker_run_id = docker_triggered[0][0]
        parked_errors = await wait_until_runs_parked(
            matrix_engine,
            (docker_run_id,),
            expected_error_code=ERROR_CODE_ORG_CAPACITY_LIMITED,
            deadline_seconds=120.0,
        )
        run_ids = (local_run_id, docker_run_id)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=720.0)
        attempts = await wait_for_completed_attempts(matrix_engine, run_ids, deadline_seconds=120.0)
        teardown_complete = await _wait_for_docker_teardown(docker_engine, docker_observer, docker_run_id, deadline_seconds=45.0)
        await asyncio.sleep(0.5)
    finally:
        await _stop_observers((mxc_observer, docker_observer), active_error=sys.exc_info()[1])

    statuses = observation.statuses
    claims = await claim_counts(matrix_engine, run_ids)
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    completed_attempts = [row for row in attempts if row.terminal_reason == "completed"]
    completed_per_run = Counter(row.run_id for row in completed_attempts)
    docker_interval = docker_observer.activity_interval(docker_run_id)
    local_executions = list(mxc_observer.executions.values())
    local_interval = (min(entry.first_seen for entry in local_executions), max(entry.last_seen for entry in local_executions)) if local_executions else None
    intervals_overlap = bool(local_interval and docker_interval and _intervals_overlap(local_interval, docker_interval))
    _log_evidence(
        "B mixed cap=1",
        {
            "cap": cap,
            "statuses": sorted(statuses.values()),
            "cap_held_markers": len(cap_held_markers),
            "peak_live_markers": observation.peak,
            "mxc_executions": len(local_executions),
            "docker_creates": len(docker_observer.container_ids_for_run(docker_run_id)),
            "claims": sorted(claims.values()),
            "parked_runs": len(parked_errors),
            "parked_codes": sorted(set(parked_errors.values())),
            "intervals_overlap": intervals_overlap,
        },
    )

    parked_run_ids = set(parked_errors)
    reclaimed_run_ids = {run_id for run_id, count in claims.items() if count > 1}
    attempts_per_run = Counter(row.run_id for row in attempts)
    assert len(statuses) == 2, f"expected 2 runs, saw {len(statuses)}\n{diagnostics}"
    assert all(status == "complete" for status in statuses.values()), f"the mixed pair did not both complete: {statuses}\n{diagnostics}"
    assert observation.peak <= cap, f"live dispatch markers peaked at {observation.peak}, above the shared org cap of {cap} across both providers\n{diagnostics}"
    assert observation.peak == cap, f"live dispatch markers only reached {observation.peak} of the cap of {cap}\n{diagnostics}"
    assert len(cap_held_markers) == cap, f"the local run held {len(cap_held_markers)} live marker(s), expected the cap of {cap}"
    # Deterministic, from product records: the Docker run triggered while the
    # local run held the cap was waited into the sustained parked state and is
    # exactly the re-claimed run; the local admission run was claimed once.
    assert parked_run_ids == {docker_run_id}, f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} are not exactly the Docker run triggered into the held cap ({docker_run_id})\n{diagnostics}"
    assert set(parked_errors.values()) == {ERROR_CODE_ORG_CAPACITY_LIMITED}, f"parked runs did not carry {ERROR_CODE_ORG_CAPACITY_LIMITED}: { {str(key): value for key, value in parked_errors.items()} }"
    assert reclaimed_run_ids == parked_run_ids, f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} differ from the re-claimed runs {sorted(str(rid) for rid in reclaimed_run_ids)}; claims={ {str(key): value for key, value in claims.items()} }\n{diagnostics}"
    assert all(claims[rid] >= 2 for rid in parked_run_ids), f"a parked run was not re-claimed: { {str(k): v for k, v in claims.items()} }"
    assert claims.get(local_run_id) == 1, f"the local admission run was re-claimed: { {str(k): v for k, v in claims.items()} }"
    assert set(attempts_per_run.values()) == {1}, f"a run opened more than one execution attempt (a parked claim must open none): { {str(key): value for key, value in attempts_per_run.items()} }\n{diagnostics}"
    assert {row.run_id for row in completed_attempts} == set(run_ids), f"runs without a completed attempt: {sorted(str(rid) for rid in set(run_ids) - {row.run_id for row in completed_attempts})}"
    assert set(completed_per_run.values()) == {1}, f"a run recorded more than one completed attempt: { {str(key): value for key, value in completed_per_run.items()} }"
    assert len(local_executions) == 1, f"expected exactly one real MXC execution for the local run, saw {len(local_executions)}"
    assert len(docker_observer.container_ids_for_run(docker_run_id)) == 1, f"expected exactly one workspace container for the Docker run, saw {len(docker_observer.container_ids_for_run(docker_run_id))}"
    assert teardown_complete, "the Docker workspace container survived teardown"
    assert local_interval is not None, "no real MXC execution was observed for the local run"
    assert docker_interval is not None, "no Docker container activity interval was observed"
    assert not intervals_overlap, f"the local MXC execution and the Docker container overlapped under cap 1: local={local_interval} docker={docker_interval}"
    assert not markers_after_terminal, f"a dispatch marker survived the terminal transition: {sorted(str(rid) for rid in markers_after_terminal)}"
    await _assert_node_output(api, local_run_id, local_node, local_token)
    await _assert_node_output(api, docker_run_id, docker_node, docker_token)
