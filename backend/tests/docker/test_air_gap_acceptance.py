"""FAR-1770 slice 4: opt-in deny-all-egress acceptance rig.

Run with::

    FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1 \
    FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE='ghcr.io/farnalabs/farna-control/runner-opencode@sha256:7c6fc4dea44fed37a1e7194a364ae2e513929e67b61384c76f26f441d486e147' \
    uv run --no-sync pytest tests/docker/test_air_gap_acceptance.py -m docker -q --tb=short --timeout=900 -W error::pytest.PytestUnraisableExceptionWarning --disable-warnings

from ``backend/``.

The module is opt-in: without ``FARNA_CONTROL_AIR_GAP_ACCEPTANCE=1`` it skips
at collection. With the flag set, a missing Docker engine or a missing
``FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE`` is a FAILURE, never a skip. The image
reference must be digest-pinned; the published example is above.

What is asserted:

* a workspace can be created from a locally-tagged copy of the image while the
  image's synthetic registry (``airgap.invalid``) is deliberately unreachable
  - loading a present image is either skipped or fails best-effort, and
  container create still succeeds from local content;
* the workspace is genuinely isolated (``NetworkMode=none``, no default route,
  loopback works, a public TCP connect fails);
* a live ``sandbox_agent`` node runs end to end on the Bundled Runner route
  under that isolation (real ``run_bundled_runner_node`` -> real provider ->
  real streaming exec -> real ``output.json`` read -> real teardown);
* the workspace container is gone after destroy;
* the real orphan reconciler sweep spares a workspace labelled with an active
  run while still destroying a genuine orphan (so the spare assertion cannot
  pass vacuously).

Known model-endpoint gap (explicit, not fabricated)
---------------------------------------------------
This rig uses ``sandbox_mode="script"``. A full LLM-mode turn on this path
would need an OpenAI-compatible model endpoint reachable from inside the
workspace. ``NetworkMode=none`` gives the container loopback only, so an
external host endpoint cannot satisfy that requirement, and this change does
not add an in-image model server. The rig therefore proves the live node
dispatch and the deny-all network boundary in script mode, and does not claim
a model turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
import uuid
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock, patch

import aiodocker
import pytest

from farna.core.bundled_runner.runner_dispatch import RunnerDispatchRoute, run_bundled_runner_node
from farna.core.bundled_runner.runner_reconciler import reconcile_runner_workspaces
from farna.core.pipeline_engine.node_runner import _build_sandbox_node_config
from farna.core.runtime_provider import WorkspaceSpec
from farna.core.runtime_provider.docker import DockerRuntimeProvider
from farna.core.workspace_labels import CREATED_AT, MACHINE_ID, NODE_ID, ORG_ID, RUN_ID

pytestmark = [pytest.mark.docker]

_AIRGAP_FLAG = "FARNA_CONTROL_AIR_GAP_ACCEPTANCE"
_IMAGE_ENV = "FARNA_CONTROL_AIR_GAP_RUNNER_IMAGE"
_SYNTHETIC_IMAGE = "airgap.invalid/farnalabs/runner-opencode:acceptance"
_PUBLISHED_IMAGE_EXAMPLE = "ghcr.io/farnalabs/farna-control/runner-opencode@sha256:7c6fc4dea44fed37a1e7194a364ae2e513929e67b61384c76f26f441d486e147"

if os.environ.get(_AIRGAP_FLAG) != "1":
    pytest.skip(
        f"deny-all-egress acceptance is opt-in; set {_AIRGAP_FLAG}=1 to run it",
        allow_module_level=True,
    )

_AIRGAP_IMAGE = (os.environ.get(_IMAGE_ENV) or "").strip()
if not _AIRGAP_IMAGE:
    pytest.fail(
        f"{_IMAGE_ENV} is required when {_AIRGAP_FLAG}=1; use the published digest, for example {_PUBLISHED_IMAGE_EXAMPLE}",
        pytrace=False,
    )
if re.fullmatch(r".+@sha256:[0-9a-f]{64}", _AIRGAP_IMAGE) is None:
    pytest.fail(
        f"{_IMAGE_ENV} must be digest-pinned (got {_AIRGAP_IMAGE!r}); use the published digest, for example {_PUBLISHED_IMAGE_EXAMPLE}",
        pytrace=False,
    )


async def _engine_reachable() -> bool:
    try:
        docker = aiodocker.Docker()
    except Exception:
        return False
    try:
        await docker.version()
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            await docker.close()
    return True


@pytest.fixture(autouse=True)
def _require_engine() -> None:
    """Fail (never skip) when opted in but no engine is reachable."""
    if not asyncio.run(_engine_reachable()):
        pytest.fail("a reachable Docker engine is required when the air-gap acceptance rig is enabled")


async def _ensure_image(docker: aiodocker.Docker, image: str) -> None:
    try:
        await docker.images.inspect(image)
    except aiodocker.exceptions.DockerError:
        await asyncio.wait_for(docker.images.pull(image), timeout=600)


@pytest.fixture(scope="module")
def runner_image() -> str:
    """Ensure the digest and its synthetic air-gap alias are present locally."""

    async def prepare() -> None:
        async with aiodocker.Docker() as docker:
            await _ensure_image(docker, _AIRGAP_IMAGE)
            await docker.images.tag(
                _AIRGAP_IMAGE,
                repo="airgap.invalid/farnalabs/runner-opencode",
                tag="acceptance",
            )
            published = await docker.images.inspect(_AIRGAP_IMAGE)
            synthetic = await docker.images.inspect(_SYNTHETIC_IMAGE)
            assert published["Id"] == synthetic["Id"]

    asyncio.run(prepare())
    return _AIRGAP_IMAGE


def _spec(image_ref: str, *, run_id: uuid.UUID | None = None, node_id: str = "air-gap-node") -> WorkspaceSpec:
    run_uuid = run_id or uuid.uuid4()
    org_uuid = uuid.uuid4()
    return WorkspaceSpec(
        environment_profile_id=uuid.uuid4(),
        organisation_id=org_uuid,
        run_id=run_uuid,
        image_ref=image_ref,
        capabilities=[],
        timeout_seconds=120,
        resource_limits={"memory_mb": 1024},
        egress_policy="none",
        persistence_policy="ephemeral",
        workspace_metadata={RUN_ID: str(run_uuid), ORG_ID: str(org_uuid), NODE_ID: node_id},
    )


class _EntrypointNeutralisedProvider(DockerRuntimeProvider):
    """Test-only provider that neutralises the published image's Entrypoint conflict.

    The published runner image declares
    ``ENTRYPOINT ["/usr/bin/tini", "--", "sleep", "infinity"]`` while
    ``DockerRuntimeProvider._build_container_config`` also sets
    ``Cmd=["sleep", "infinity"]``. Docker appends Cmd to Entrypoint, so the
    container exits 1 with ``sleep: invalid time interval 'sleep'``. The
    acceptance test below deliberately uses the UNMODIFIED provider and fails
    on that defect. This subclass changes only the entrypoint (to
    ``tini --``), leaving every other create option - and the whole pull, exec,
    streaming, output and teardown chain - identical, so the rest of the
    air-gap behaviour can be proven while the acceptance gate stays red.
    """

    @staticmethod
    def _build_container_config(  # type: ignore[override]
        image: str,
        memory_mb: int,
        env: list[str],
        network_mode: str,
        workspace_labels: dict[str, str],
        *,
        allow_root_user: bool = False,
        egress_broker_enabled: bool = False,
        host_workspace_path: str = "",
        host_workspace_read_only: bool = False,
        host_workspace_daemon_mapped: bool = False,
    ) -> dict[str, Any]:
        config = DockerRuntimeProvider._build_container_config(
            image,
            memory_mb,
            env,
            network_mode,
            workspace_labels,
            allow_root_user=allow_root_user,
            egress_broker_enabled=egress_broker_enabled,
            host_workspace_path=host_workspace_path,
            host_workspace_read_only=host_workspace_read_only,
            host_workspace_daemon_mapped=host_workspace_daemon_mapped,
        )
        config["Entrypoint"] = ["/usr/bin/tini", "--"]
        return config


_NODE_LOOPBACK = (
    "const net=require('net');const s=net.createServer(c=>c.end('ok'));s.listen(0,'127.0.0.1',()=>{const p=s.address().port;const c=net.connect(p,'127.0.0.1',()=>{c.end();s.close();console.log('LOOPBACK_OK');});c.on('error',e=>{console.log('LOOPBACK_FAIL:'+e.code);process.exit(1);});});"
)

_NODE_PUBLIC_TCP = (
    "const net=require('net');"
    "const s=net.connect({host:'1.1.1.1',port:443,timeout:3000});"
    "s.on('connect',()=>{s.destroy();console.log('PUBLIC_CONNECTED');process.exit(0);});"
    "s.on('timeout',()=>{s.destroy();console.log('PUBLIC_TIMEOUT');process.exit(2);});"
    "s.on('error',e=>{console.log('PUBLIC_ERROR:'+e.code);process.exit(3);});"
)

_NODE_LIVE_SCRIPT = """
const fs = require("fs");
const net = require("net");
const input = JSON.parse(fs.readFileSync("/home/user/input.json", "utf8"));
const route = fs.readFileSync("/proc/net/route", "utf8");
function finish(tcp) {
  const server = net.createServer((socket) => socket.end("ok"));
  server.listen(0, "127.0.0.1", () => {
    const port = server.address().port;
    const loop = net.connect(port, "127.0.0.1", () => {
      loop.end();
      server.close();
      fs.writeFileSync(
        "/home/user/output.json",
        JSON.stringify({result: "air-gap-script-ok", task: input.task, route: route, tcp: tcp, loopback: "ok"}),
      );
      console.log("AIRGAP_SCRIPT_OK");
    });
    loop.on("error", (error) => {
      server.close();
      console.error(error.code);
      process.exit(2);
    });
  });
}
const publicProbe = net.connect({host: "1.1.1.1", port: 443, timeout: 3000});
publicProbe.on("connect", () => { publicProbe.destroy(); process.exit(3); });
publicProbe.on("timeout", () => { publicProbe.destroy(); finish("timeout"); });
publicProbe.on("error", (error) => finish("error:" + error.code));
"""


async def _show_container(provider: DockerRuntimeProvider, provider_ref: str) -> tuple[str, dict[str, Any]]:
    client = await provider._get_client()
    container_id = provider._workspaces[provider_ref]
    container = await client.containers.get(container_id)
    return container_id, await container.show()


async def _assert_workspace_running(provider: DockerRuntimeProvider, provider_ref: str) -> dict[str, Any]:
    """Require the container to stay running through a stability window.

    A single inspect can catch the brief 'running' state before the published
    image's ``sleep`` argument conflict kills the process, so the rig observes
    the container for ~2 seconds before declaring it healthy.
    """
    client = await provider._get_client()
    container_id = provider._workspaces[provider_ref]
    info: dict[str, Any] | None = None
    for _ in range(30):
        try:
            container = await client.containers.get(container_id)
            info = await container.show()
        except aiodocker.exceptions.DockerError as exc:
            if getattr(exc, "status", None) == 404:
                pytest.fail(
                    "workspace container exited and was auto-removed before it could serve an exec. "
                    "The published runner image declares ENTRYPOINT "
                    "['/usr/bin/tini','--','sleep','infinity'] while the provider also sets "
                    "Cmd=['sleep','infinity'], so Docker runs 'sleep infinity sleep infinity' and the "
                    "container exits 1 with 'sleep: invalid time interval'. This is a product defect "
                    "in the provider/image contract, not a rig defect."
                )
            raise
        state = info["State"]
        if state.get("Status") in {"exited", "dead", "removing"}:
            config = info.get("Config", {})
            logs = ""
            with contextlib.suppress(Exception):
                logs = str(await container.log(stdout=True, stderr=True))[:300]
            pytest.fail(
                "workspace container is not running "
                f"(status={state.get('Status')!r}, exit={state.get('ExitCode')!r}, "
                f"Cmd={config.get('Cmd')!r}, Entrypoint={config.get('Entrypoint')!r}, logs={logs!r}). "
                "The published runner image embeds 'sleep infinity' in ENTRYPOINT and the "
                "provider also sets it as Cmd, so Docker appends them and the container exits 1."
            )
        if not state.get("Running"):
            pytest.fail(f"workspace container is not running (status={state.get('Status')!r})")
        await asyncio.sleep(0.1)
    assert info is not None
    return info


async def _assert_container_gone(provider: DockerRuntimeProvider, container_id: str) -> None:
    client = await provider._get_client()
    for _ in range(50):
        try:
            await (await client.containers.get(container_id)).show()
        except aiodocker.exceptions.DockerError as exc:
            if getattr(exc, "status", None) == 404:
                return
            raise
        await asyncio.sleep(0.1)
    pytest.fail(f"workspace container {container_id} still exists after destroy")


async def _assert_deny_all_isolation(provider: DockerRuntimeProvider, provider_ref: str) -> None:
    _, info = await _show_container(provider, provider_ref)
    assert info["HostConfig"]["NetworkMode"] == "none"

    route = await provider.exec_command(provider_ref, ["cat", "/proc/net/route"], cmd_timeout=15)
    assert route.exit_code == 0
    route_rows = [line.split() for line in route.stdout.splitlines()[1:] if line.strip()]
    default_routes = [row for row in route_rows if len(row) > 1 and row[1] == "00000000"]
    assert not default_routes, f"workspace must have no default route, got {default_routes}"

    loopback = await provider.exec_command(provider_ref, ["node", "-e", _NODE_LOOPBACK], cmd_timeout=15)
    assert loopback.exit_code == 0
    assert loopback.stdout.strip() == "LOOPBACK_OK"

    public = await provider.exec_command(provider_ref, ["node", "-e", _NODE_PUBLIC_TCP], cmd_timeout=15)
    assert public.exit_code != 0
    assert "PUBLIC_CONNECTED" not in public.stdout


async def _destroy_and_assert_gone(provider: DockerRuntimeProvider, provider_ref: str) -> None:
    container_id = provider._workspaces.get(provider_ref)
    await provider.destroy_workspace(provider_ref)
    assert container_id is not None
    await _assert_container_gone(provider, container_id)


async def _containers_for_run(run_id: uuid.UUID) -> list[str]:
    async with aiodocker.Docker() as docker:
        containers = await docker.containers.list(all=True, filters={"label": [f"{RUN_ID}={run_id}"]})
        return [container.id for container in containers]


async def _delete_container(container_id: str) -> None:
    async with aiodocker.Docker() as docker:
        with contextlib.suppress(aiodocker.exceptions.DockerError):
            await (await docker.containers.get(container_id)).delete(force=True)


async def test_published_digest_workspace_provisions_and_is_isolated(runner_image: str) -> None:
    """Acceptance gate: the published digest must provision a running, isolated workspace.

    This test deliberately uses the UNMODIFIED production provider. It is
    expected to fail while the published image's ENTRYPOINT and the provider's
    Cmd both carry ``sleep infinity``.
    """
    provider = DockerRuntimeProvider(default_image=runner_image)
    provider_ref = await asyncio.wait_for(
        provider.create_workspace(_spec(runner_image)),
        timeout=120,
    )
    try:
        await _assert_workspace_running(provider, provider_ref)
        await _assert_deny_all_isolation(provider, provider_ref)
    finally:
        with contextlib.suppress(Exception):
            await provider.destroy_workspace(provider_ref)
        await provider.close()


async def test_workspace_is_deny_all_isolated_and_destroyed(runner_image: str) -> None:
    """A deny-all workspace has no route or public egress, but loopback works."""
    provider = _EntrypointNeutralisedProvider(default_image=runner_image)
    provider_ref = await asyncio.wait_for(
        provider.create_workspace(_spec(runner_image)),
        timeout=120,
    )
    try:
        await _assert_workspace_running(provider, provider_ref)
        await _assert_deny_all_isolation(provider, provider_ref)
    finally:
        await _destroy_and_assert_gone(provider, provider_ref)
        await provider.close()


async def test_unreachable_registry_pull_fails_and_create_uses_local_image(
    runner_image: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The synthetic registry is unreachable; create still succeeds from local content.

    The image is present locally (the module fixture tags it), so provisioning
    must not depend on the unreachable registry. The contract pinned here is
    that create succeeds from local content: the inspect-first ensure path
    (FAR-1770 slice 2) logs that the pull was skipped, while the older
    best-effort path logs a failed pull; either is acceptable, and create still
    succeeds. The log check accepts both wordings on purpose - it pins the
    contract, not one internal log string.
    """
    async with aiodocker.Docker() as docker:
        with pytest.raises(aiodocker.exceptions.DockerError):
            await asyncio.wait_for(docker.images.pull(_SYNTHETIC_IMAGE), timeout=60)
        published = await docker.images.inspect(runner_image)
        synthetic = await docker.images.inspect(_SYNTHETIC_IMAGE)
        assert published["Id"] == synthetic["Id"]

    caplog.set_level("INFO", logger="farna.core.runtime_provider.docker")
    provider = DockerRuntimeProvider(default_image=_SYNTHETIC_IMAGE)
    provider_ref = await asyncio.wait_for(
        provider.create_workspace(_spec(_SYNTHETIC_IMAGE)),
        timeout=120,
    )
    try:
        assert provider_ref
        assert provider._workspaces.get(provider_ref)
        pulled_but_skipped = "workspace image found locally; pull skipped" in caplog.text
        pull_failed_best_effort = "workspace image pull skipped/failed" in caplog.text
        assert pulled_but_skipped or pull_failed_best_effort, caplog.text
        assert _SYNTHETIC_IMAGE in caplog.text
    finally:
        with contextlib.suppress(Exception):
            await provider.destroy_workspace(provider_ref)
        await provider.close()


async def test_live_sandbox_agent_script_mode_runs_under_deny_all(runner_image: str) -> None:
    """The real Bundled Runner node dispatch completes a script turn, isolated."""
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    node_id = f"air-gap-node-{uuid.uuid4().hex[:8]}"
    provider = _EntrypointNeutralisedProvider(default_image=runner_image)
    profile = SimpleNamespace(
        id=uuid.uuid4(),
        name="air-gap-acceptance",
        provider_type="runner_docker",
        network_policy="none",
        image_ref=runner_image,
        capabilities_json=[],
        persistence_policy="ephemeral",
        config_json={"timeout_seconds": 120, "memory_mb": 1024},
        visibility="org",
        owner_team_id=None,
        max_node_seconds=300,
    )
    route = RunnerDispatchRoute(provider_type="runner_docker", profile=profile, provider=provider, hub=None)
    node_def = {
        "id": node_id,
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "node /home/user/main.js",
        "context_files": {"/home/user/main.js": _NODE_LIVE_SCRIPT},
        "timeout_seconds": 120,
    }
    config = _build_sandbox_node_config(node_def, session_factory=None)
    state = {
        "run_context": {"input": {"task": "air-gap-acceptance"}},
        "_run_id": str(run_id),
        "_pipeline_id": str(pipeline_id),
        "_org_id": str(org_id),
    }
    leftovers: list[str] = []
    try:
        # This live runtime harness runs without a control-plane database
        # (session_factory=None), so the policy gate must be stubbed to reach
        # the container. The production enforcement read path against a real
        # RLS/FORCE policy_decisions table is covered by
        # tests/integration/test_policy_decision_control_plane.py.
        with patch("farna.core.bundled_runner.policy_gate.enforce_runner_dispatch_policy", new=AsyncMock()):
            result = await asyncio.wait_for(run_bundled_runner_node(state, config, route), timeout=180)
        assert result["telemetry"]["status"] == "completed"
        assert result["telemetry"]["exit_code"] == 0
        output = result["output"]
        assert output["result"] == "air-gap-script-ok"
        assert output["task"] == "air-gap-acceptance"
        assert "Iface" in output["route"]
        assert "Iface\tDestination" in output["route"]
        route_rows = [line.split() for line in output["route"].splitlines()[1:] if line.strip()]
        default_routes = [row for row in route_rows if len(row) > 1 and row[1] == "00000000"]
        assert not default_routes, f"live node workspace had a default route: {default_routes}"
        assert "CONNECTED" not in output["tcp"]
        assert output["tcp"].startswith("error:") or output["tcp"] == "timeout"
        assert output["loopback"] == "ok"
    finally:
        leftovers = await _containers_for_run(run_id)
        for container_id in leftovers:
            await _delete_container(container_id)
        with contextlib.suppress(Exception):
            await provider.close()
    assert not leftovers, f"sandbox_agent teardown left workspace containers: {leftovers}"


class _ActiveRunConnection:
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, *_args: object, **kwargs: object) -> Any:
        params = kwargs.get("params")
        if params is None and len(_args) > 1 and isinstance(_args[1], dict):
            params = _args[1]
        if isinstance(params, dict) and "rid" in params:
            rid = str(params["rid"])
            return SimpleNamespace(fetchone=lambda: [1] if rid == str(_ACTIVE_RUN) else None)
        return SimpleNamespace(all=lambda: [[str(_ACTIVE_RUN)]])


class _ActiveRunEngine:
    def connect(self) -> _ActiveRunConnection:
        return _ActiveRunConnection()


class _DestroyEnabled:
    runner_reconciler_destroy_enabled = True


_ACTIVE_RUN = uuid.uuid4()


async def _labelled_workspace_container(name: str, run_id: str, machine: str, age_s: int) -> str:
    async with aiodocker.Docker() as docker:
        container = await docker.containers.create(
            config={
                "Image": _AIRGAP_IMAGE,
                "Labels": {
                    RUN_ID: run_id,
                    ORG_ID: str(uuid.uuid4()),
                    NODE_ID: "air-gap-reconciler",
                    MACHINE_ID: machine,
                    CREATED_AT: str(int(time.time()) - age_s),
                },
                "HostConfig": {"AutoRemove": False, "NetworkMode": "none"},
            },
            name=name,
        )
        await container.start()
        return container.id


async def test_reconciler_spares_active_run_and_destroys_orphan(
    monkeypatch: pytest.MonkeyPatch,
    runner_image: str,
) -> None:
    """A real sweep spares an active-run workspace and still reaps an orphan."""
    machine = f"air-gap-{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("FARNA_CONTROL_RUNNER_MACHINE_ID", machine)
    active_id = await _labelled_workspace_container(
        f"airgap-active-{uuid.uuid4().hex[:8]}",
        str(_ACTIVE_RUN),
        machine,
        age_s=600,
    )
    orphan_id = await _labelled_workspace_container(
        f"airgap-orphan-{uuid.uuid4().hex[:8]}",
        str(uuid.uuid4()),
        machine,
        age_s=600,
    )
    try:
        monkeypatch.setattr("farna.settings.get_settings", _DestroyEnabled)
        result = await reconcile_runner_workspaces(
            _ActiveRunEngine(),
            grace_seconds=1,
            max_lifetime_seconds=3600,
        )
        assert result["scanned"] >= 2
        assert result["orphans_destroyed"] == 1
        async with aiodocker.Docker() as docker:
            active = await (await docker.containers.get(active_id)).show()
            assert active["State"]["Running"] is True
            with pytest.raises(aiodocker.exceptions.DockerError):
                await (await docker.containers.get(orphan_id)).show()
    finally:
        await _delete_container(active_id)
        await _delete_container(orphan_id)
