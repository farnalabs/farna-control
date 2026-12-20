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
* **Matrix A (cap 2, two local MXC profiles)**: four concurrent sandbox_agent
  nodes across two local MXC profiles - the live dispatch-marker population
  reaches 2 and never exceeds 2, at most 2 REAL bundled-executor processes
  overlap (observed from ``/proc``), all four complete, each runs once in its
  own workspace, both profiles' workspaces are used, at least one attempt was
  capacity-denied and recovered, and no dispatch marker leaks (after terminal or
  after the shipped reconciliation sweep);
* **Matrix A (cap absent)**: with no org cap the gate does not hold the four
  runs (markers reach 4) and the local provider's process-wide semaphore bounds
  real executions at ``FARNA_CONTROL_MAX_LOCAL_CONCURRENCY`` (default 2);
* **Matrix B (Docker)**: a sandbox_agent node runs through the seeded Bundled
  Runner (Docker) profile - the Docker engine records the workspace container
  create/start/exec, the node output proves the in-container command ran, and
  the container is gone after teardown;
* **Matrix B (mixed providers)**: one local MXC node and one Docker node run
  concurrently under the same org cap 2 (both markers live at once, both
  providers execute), and under cap 1 the same mixed pair serialises - the cap
  holds across ``local`` and ``runner_docker``.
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
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from tests.native._native_matrix import (
    DockerEngineObserver,
    MxcProcessObserver,
    NativeMatrixApi,
    NativeMatrixConfig,
    NativeMatrixError,
    claim_counts,
    container_absent,
    marker_bearing_run_ids,
    run_diagnostics,
    sample_markers_until_terminal,
    script_node,
    seed_stale_terminal_marker,
    wait_for_completed_attempts,
    wait_until_markers_cleared,
)

pytestmark = [pytest.mark.integration]

_log = logging.getLogger(__name__)

_seed_config = NativeMatrixConfig.from_env()
if _seed_config is None:
    pytest.skip(
        "native runner matrix preconditions are not configured (run scripts/linux/native-runner-matrix.sh, which exports FARNA_NATIVE_MATRIX_*)",
        allow_module_level=True,
    )

#: Script hold time: wide enough that barriered concurrent triggers all land
#: inside one hold and the samplers observe each admitted execution as a
#: sustained fact (not a lucky sample), without relying on trigger latency.
_HOLD_SECONDS = 20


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
    """Trigger every run concurrently from one barrier, preserving *plan* order.

    A sequential trigger loop can let earlier runs get claimed and finish before
    later ones are submitted; releasing all HTTP requests together puts every
    run in the same admission window so the cap binds deterministically.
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

    observer = MxcProcessObserver(matrix_config.bundled_executor)
    try:
        await observer.start()
        triggered = await _trigger_runs(api, plan)
        run_ids = tuple(run_id for run_id, _token in triggered)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=600.0)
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
            "peak_live_markers": observation.peak,
            "marker_samples": observation.samples,
            "peak_mxc_executions": observer.peak_concurrent,
            "mxc_samples": observer.samples,
            "executions": len(observer.executions),
            "distinct_workspaces": len(workspaces),
            "workspaces_per_profile": dict(containers_by_profile),
            "claims": sorted(claims.values()),
            "attempts_per_run": sorted(attempts_per_run.values()),
            "parked_runs": len(observation.parked_errors),
            "parked_codes": sorted(set(observation.parked_errors.values())),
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

    # 3. The REAL bundled executor followed the same bound: at most 2 executions
    #    overlapped, and it was reached. Process evidence from /proc, not a mock.
    assert observer.samples > 0, "the MXC process observer never sampled"
    assert observer.peak_concurrent <= cap, f"{observer.peak_concurrent} bundled MXC executions overlapped, above the cap of {cap} (containers: {sorted(observer.peak_container_ids)})"
    assert observer.peak_concurrent == cap, f"bundled MXC executions only reached {observer.peak_concurrent} of the cap of {cap}\n{diagnostics}"
    assert observer.executor_paths_seen == {str(matrix_config.bundled_executor.resolve())}, f"executions did not all resolve the bundled executor under <install_root>/mxc: {sorted(observer.executor_paths_seen)}"

    # 4. Each of the four runs executed exactly once, in its own workspace.
    assert len(observer.executions) == 4, f"expected 4 real MXC executions (one per run), observed {len(observer.executions)} (containers: {sorted(observer.executions)})"
    assert len(workspaces) == 4, f"expected 4 distinct MXC workspaces, observed {len(workspaces)}: {sorted(workspaces)}"
    assert set(containers_by_workspace.values()) == {1}, f"a workspace ran more than one execution: {dict(containers_by_workspace)}"

    # 5. Both local MXC profiles were used, with two workspaces each.
    assert set(containers_by_profile) == {profile_a, profile_b}, f"both local MXC profiles must be used; observed profile ids {sorted(str(key) for key in containers_by_profile)} vs expected {sorted([profile_a, profile_b])}"
    assert sorted(containers_by_profile.values()) == [2, 2], f"expected two executions per profile, observed {dict(containers_by_profile)}"

    # 6. The cap was genuinely binding. These are DETERMINISTIC assertions on
    #    the product's own admission/claim records (not samples):
    #    - exactly the two over-cap runs were seen pending with
    #      error_code='org_capacity_limited' (claim-time admission demotion);
    #    - each carried claim_count > 1 (re-claimed after the park) and each
    #      non-parked run carried claim_count == 1;
    #    - every run recorded exactly ONE execution attempt -- the completed
    #      one -- so the denied claim opened no execution attempt (no run
    #      started while the cap was full: the attempt row is opened only
    #      after the claim-time capacity check passes).
    parked_run_ids = set(observation.parked_errors)
    reclaimed_run_ids = {run_id for run_id, count in claims.items() if count > 1}
    assert parked_run_ids, f"no run was observed parked (pending with an error code); the cap never bound\n{diagnostics}"
    assert len(parked_run_ids) == len(run_ids) - cap, f"expected exactly {len(run_ids) - cap} parked runs under the cap of {cap}, saw {len(parked_run_ids)}: {sorted(str(rid) for rid in parked_run_ids)}\n{diagnostics}"
    assert set(observation.parked_errors.values()) == {"org_capacity_limited"}, f"parked runs did not carry org_capacity_limited: { {str(key): value for key, value in observation.parked_errors.items()} }"
    assert parked_run_ids == reclaimed_run_ids, f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} differ from the re-claimed runs {sorted(str(rid) for rid in reclaimed_run_ids)}; claims={ {str(key): value for key, value in claims.items()} }\n{diagnostics}"
    assert set(claims.values()) == {1, 2}, f"expected claim_count 2 for the two parked runs and 1 for the two directly admitted runs, saw {sorted(claims.values())}\n{diagnostics}"
    assert all(claims[rid] == 2 for rid in parked_run_ids), f"a parked run was not re-claimed exactly once: { {str(k): v for k, v in claims.items()} }"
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
# Matrix A (cap absent): no org gate; the local semaphore bounds at the default
# ---------------------------------------------------------------------------


async def test_matrix_a_without_org_cap_local_semaphore_bounds(
    matrix_config: NativeMatrixConfig,
    matrix_engine: AsyncEngine,
    api: NativeMatrixApi,
) -> None:
    set_response = await api.set_concurrency(None)
    assert set_response.get("sandbox_concurrency_limit") is None, f"clearing the org cap did not persist: {set_response}"
    contract = await api.get_concurrency()
    assert contract.get("sandbox_concurrency_limit") is None, f"the org cap is not absent: {contract}"
    assert contract.get("is_default") is False, f"an explicit no-gate null must not read as the absent-key default: {contract}"
    raw_default = os.environ.get("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", "").strip()
    assert raw_default in ("", "2"), f"FARNA_CONTROL_MAX_LOCAL_CONCURRENCY is {raw_default!r}; this scenario proves the documented default of 2"
    expected_local_concurrency = 2

    suffix = uuid.uuid4().hex[:8]
    profile_id = await api.create_local_profile(f"native-matrix-local-nocap-{suffix}")
    node_id = str(uuid.uuid4())
    pipeline_id = await _create_bound_pipeline(api, name=f"native-matrix-pipe-nocap-{suffix}", profile_id=profile_id, node_id=node_id)
    tokens = [f"mat-nocap-{index}-{uuid.uuid4().hex[:10]}" for index in range(4)]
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
    markers_after_terminal = await marker_bearing_run_ids(matrix_engine, run_ids)
    diagnostics = await run_diagnostics(matrix_engine, run_ids)
    workspaces = {execution.workspace_dir for execution in observer.executions.values()}
    resets = [row for row in attempts if row.terminal_reason == "reset"]
    _log_evidence(
        "A cap absent",
        {
            "runs": len(run_ids),
            "statuses": sorted(statuses.values()),
            "peak_live_markers": observation.peak,
            "peak_mxc_executions": observer.peak_concurrent,
            "executions": len(observer.executions),
            "distinct_workspaces": len(workspaces),
            "expected_local_concurrency": expected_local_concurrency,
            "parked_runs": len(observation.parked_errors),
        },
    )

    incomplete = {str(run_id): status for run_id, status in statuses.items() if status != "complete"}
    assert len(statuses) == 4, f"expected 4 runs, saw {len(statuses)}\n{diagnostics}"
    assert not incomplete, f"runs did not all complete: {incomplete}\n{diagnostics}"

    # No org cap: every run's dispatch marker is live at once - the gate is OFF.
    # (Sampled population; all four holding markers at once is the observation.)
    assert observation.peak == 4, f"with no org cap the live dispatch-marker population should reach 4, saw {observation.peak}\n{diagnostics}"

    # The local provider's process-wide semaphore bounds REAL executions at the
    # documented default (2) even though four runs hold dispatch markers.
    assert observer.samples > 0, "the MXC process observer never sampled"
    assert observer.peak_concurrent <= expected_local_concurrency, f"real MXC executions peaked at {observer.peak_concurrent}, above the documented default {expected_local_concurrency} (semaphore did not bound)"
    assert observer.peak_concurrent == expected_local_concurrency, f"real MXC executions only reached {observer.peak_concurrent} of the default {expected_local_concurrency}\n{diagnostics}"
    assert observer.executor_paths_seen == {str(matrix_config.bundled_executor.resolve())}, f"unexpected executor paths observed: {sorted(observer.executor_paths_seen)}"
    assert len(observer.executions) == 4, f"expected 4 real MXC executions, observed {len(observer.executions)}"
    assert len(workspaces) == 4, f"expected 4 distinct MXC workspaces, observed {len(workspaces)}"
    assert not [row for row in resets if row.error_code == "capacity.org"], f"an uncapped org recorded a capacity denial: {resets}"
    assert not observation.parked_errors, f"an uncapped org parked a run for capacity: { {str(key): value for key, value in observation.parked_errors.items()} }"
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
    assert not observation.parked_errors, f"the single Docker run was parked for capacity: { {str(key): value for key, value in observation.parked_errors.items()} }"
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
    assert not observation.parked_errors, f"a run in the cap=2 mixed pair was parked for capacity: { {str(key): value for key, value in observation.parked_errors.items()} }"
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
        triggered = await _trigger_runs(api, [(local_pipeline, local_token), (docker_pipeline, docker_token)])
        local_run_id, docker_run_id = triggered[0][0], triggered[1][0]
        run_ids = (local_run_id, docker_run_id)
        observation = await sample_markers_until_terminal(matrix_engine, run_ids, deadline_seconds=600.0)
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
            "peak_live_markers": observation.peak,
            "mxc_executions": len(local_executions),
            "docker_creates": len(docker_observer.container_ids_for_run(docker_run_id)),
            "claims": sorted(claims.values()),
            "parked_runs": len(observation.parked_errors),
            "parked_codes": sorted(set(observation.parked_errors.values())),
            "intervals_overlap": intervals_overlap,
        },
    )

    parked_run_ids = set(observation.parked_errors)
    reclaimed_run_ids = {run_id for run_id, count in claims.items() if count > 1}
    attempts_per_run = Counter(row.run_id for row in attempts)
    assert len(statuses) == 2, f"expected 2 runs, saw {len(statuses)}\n{diagnostics}"
    assert all(status == "complete" for status in statuses.values()), f"the mixed pair did not both complete: {statuses}\n{diagnostics}"
    assert observation.peak <= cap, f"live dispatch markers peaked at {observation.peak}, above the shared org cap of {cap} across both providers\n{diagnostics}"
    assert observation.peak == cap, f"live dispatch markers only reached {observation.peak} of the cap of {cap}\n{diagnostics}"
    assert parked_run_ids, f"no run was observed parked (pending with an error code); the shared cap never bound across the mixed providers\n{diagnostics}"
    assert len(parked_run_ids) == 1, f"expected exactly one parked run with the cap at {cap}, saw {len(parked_run_ids)}\n{diagnostics}"
    assert set(observation.parked_errors.values()) == {"org_capacity_limited"}, f"parked runs did not carry org_capacity_limited: { {str(key): value for key, value in observation.parked_errors.items()} }"
    assert parked_run_ids == reclaimed_run_ids, f"the parked runs {sorted(str(rid) for rid in parked_run_ids)} differ from the re-claimed runs {sorted(str(rid) for rid in reclaimed_run_ids)}; claims={ {str(key): value for key, value in claims.items()} }\n{diagnostics}"
    assert set(claims.values()) == {1, 2}, f"expected claim_count 2 for the parked run and 1 for the directly admitted run, saw {sorted(claims.values())}\n{diagnostics}"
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
