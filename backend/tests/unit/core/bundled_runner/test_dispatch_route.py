"""Unit tests for the Bundled Runner dispatch route resolution (FAR-590 D4).

Covers: the pipeline-level profile -> dispatch route resolution, the D4
upgrade rule (never-dispatch-relevant providers raise a typed config error
instead of silently activating), the locked-ephemeral persistence policy,
the loud E2B dispatch-time timeout validation (GraphValidator parity), and
the hardened WorkspaceSpec construction.

Also covers FAR-1558: the pipeline's environment-profile binding reaches
dispatch THROUGH the frozen snapshot — ``create_snapshot_from_live_graph``
copies ``pipelines.environment_profile_id`` onto
``PipelineSnapshot.environment_profile_id``, and that snapshot value is what
route resolution queries with.

And FAR-1598: the dispatch-time team-scope backstop — a team-private
profile not owned by the pipeline's effective owner team is refused with
the typed error (shared FAR-1558 predicate + named code) BEFORE any
provider is selected — plus the REAL run-path chain test (snapshot freeze
-> executor ctx seeding -> the production node_runner seam -> route
resolution) that fails if the enforcement is removed.
"""

import json
import uuid
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.air_gap import AIR_GAP_MODE_KEY
from farna.core.bundled_runner.profile import (
    TEMPLATE_CONFIG_JSON,
    is_placeholder_bundled_runner_image_ref,
)
from farna.core.bundled_runner.runner_dispatch import (
    AirGapSubstrateRefusedError,
    RunnerDispatchRoute,
    SandboxDispatchTimeoutValidationError,
    SandboxDispatchUnboundError,
    _run_broker_for,
    _workspace_spec_for_dispatch,
    resolve_sandbox_dispatch_route,
    validate_e2b_dispatch_timeout,
)
from farna.core.pipeline_engine import node_runner
from farna.core.pipeline_engine.node_runner import SandboxTierRefusedError
from farna.core.pipeline_engine.sandbox_agent import entrypoint as sandbox_entrypoint
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store
from farna.db.crud.pipeline_snapshot import create_snapshot_from_live_graph
from farna.util import WorkspaceNetworkValidationError
from tests.unit.db.test_pipeline_snapshot import (
    _allocation_lock_result,
    _bind_lock_connection,
    _lock_attempt_result,
    _scalar_result,
    _scalars_result,
)

_ORG = uuid.uuid4()
_PROFILE_ID = uuid.uuid4()
_PIPELINE_ID = uuid.uuid4()
_EGRESS_POSTURE_KEY = "modulo.egress.posture"


class _NullTransaction:
    """Async CM standing in for ``session.begin()`` on a session double.

    The dispatch reads own their transaction (the ``set_rls_*`` helpers
    require an active one), so a double only has to provide the context
    manager; ``in_transaction()`` already reports True.
    """

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


def _profile(provider_type: str, **kwargs: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": _PROFILE_ID,
        "organisation_id": _ORG,
        "name": "Bundled Runner (Docker)",
        "provider_type": provider_type,
        # A realistic, non-placeholder pinned digest — the all-zero sha256 is the
        # release-advanced placeholder that cannot provision (see the Bundled
        # Runner operator guide) and is rejected at dispatch.
        "image_ref": "modulo-runner:opencode@sha256:" + "a" * 64,
        "persistence_policy": "ephemeral",
        "network_policy": "outbound",
        "capabilities_json": [],
        "config_json": {"timeout_seconds": 1800, "memory_mb": 1024, "workspace_network": "modulo-runner-workspace"},
        "max_node_seconds": 3300,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class _SessionCM:
    """Async context manager standing in for ``session_factory()``.

    The fake session satisfies ``set_rls_org``'s preamble (active
    transaction + generic dialect) and resolves the profile on the SELECT.
    """

    def __init__(self, profile: object) -> None:
        self._session = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: profile)),
            begin=lambda: _NullTransaction(),
            in_transaction=lambda: True,
            get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
            info={},
        )

    async def __aenter__(self) -> SimpleNamespace:
        return self._session

    async def __aexit__(self, *args: object) -> None:
        return None


def _session_factory_returning(profile: object) -> object:
    """A session_factory() async-context-manager yielding a session whose
    execute() resolves the profile (same-org enforced by the query contract)."""
    cm = _SessionCM(profile)
    return lambda: cm


@pytest.fixture
def enable_air_gap() -> Generator[None, None, None]:
    """Turn the FAR-1784 air-gap toggle ON for one test, then restore OFF."""
    RuntimeConfigStore.reset()
    get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, "true")
    yield
    RuntimeConfigStore.reset()


@pytest.fixture
def disable_air_gap() -> Generator[None, None, None]:
    """Guarantee the FAR-1784 air-gap toggle is OFF for one test (the default)."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


@pytest.fixture(autouse=True)
def _default_e2b_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bound e2b profile routes are now selected at dispatch; register a fake key."""
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "unit-e2b-api-key")


# ---------------------------------------------------------------------------
# Route resolution
# ---------------------------------------------------------------------------


async def test_no_bound_profile_resolves_none_route() -> None:
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(None), _ORG, None)
    assert isinstance(route, RunnerDispatchRoute)
    assert route.provider_type == "none"
    assert route.profile is None
    assert route.provider is None


async def test_declared_missing_profile_fails_closed() -> None:
    with pytest.raises(SandboxDispatchUnboundError, match="pipeline_environment_profile_invalid"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(None), _ORG, _PROFILE_ID)


async def test_missing_session_factory_resolves_none_route_for_null_binding() -> None:
    route = await resolve_sandbox_dispatch_route(None, _ORG, None)
    assert route.provider_type == "none"


async def test_missing_session_factory_fails_closed_for_declared_binding() -> None:
    with pytest.raises(SandboxDispatchUnboundError, match="pipeline_environment_profile_invalid"):
        await resolve_sandbox_dispatch_route(None, _ORG, _PROFILE_ID)


async def test_e2b_profile_resolves_e2b_route() -> None:
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("e2b")), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "e2b"
        assert route.profile is not None
        # Selection happens in the composition root at route resolution; the
        # selected provider is carried so node_runner reuses it.
        assert route.provider is not None
        assert route.hub is not None
        # The e2b route keeps the node's own template_id; no image override.
        assert route.image_ref_override is None
    finally:
        if route.hub is not None:
            await route.hub.aclose()


async def test_local_without_sandbox_setting_is_dispatch_unbound() -> None:
    """FAR-3279: a `local` profile is OS-sandboxed only — without an explicit
    config_json.sandbox.engine it is refused with a typed config error."""
    profile = _profile("local", config_json={"timeout_seconds": 1800, "memory_mb": 1024})
    with pytest.raises(SandboxDispatchUnboundError, match="must declare an OS sandbox"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)


async def test_local_with_missing_executor_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3279: with the sandbox declared but no usable executor, dispatch fails
    closed with the typed error naming the executor (never a silent fallback)."""
    from farna.core.runtime_provider import process_sandbox as _ps_module

    monkeypatch.delenv("FARNA_CONTROL_MXC_EXECUTOR", raising=False)
    monkeypatch.setenv("PATH", "")
    _ps_module._DISCOVERY_CACHE.clear()
    profile = _profile("local", config_json={"sandbox": {"engine": "mxc"}})
    with pytest.raises(SandboxDispatchUnboundError, match="No OS-sandbox executor"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)


async def test_local_with_selected_allowlist_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3279: a selective egress allowlist is unsupported on this host — a
    typed refusal, never a silent drop."""
    from farna.core.runtime_provider import process_sandbox as _ps_module

    monkeypatch.setenv("FARNA_CONTROL_MXC_EXECUTOR", __file__)
    _ps_module._DISCOVERY_CACHE.clear()
    profile = _profile("local", config_json={"sandbox": {"engine": "mxc"}}, network_policy="selected")
    with pytest.raises(SandboxDispatchUnboundError, match="cannot enforce"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)


async def test_local_with_discovered_executor_resolves_local_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-3279: a sandboxed local profile whose executor is discovered resolves
    to the local route with the hub-resolved provider."""
    from farna.core.runtime_provider import process_sandbox

    async def _fake_discover(**kwargs: object) -> process_sandbox.SandboxExecutorInfo:
        return process_sandbox.SandboxExecutorInfo(path="wxc-exec.exe", tier="fake", needs_dacl_augmentation=False)

    monkeypatch.setattr(process_sandbox, "discover_executor", _fake_discover)
    profile = _profile("local", config_json={"sandbox": {"engine": "mxc"}})
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)
    assert route.provider_type == "local"
    assert route.provider is not None
    assert route.hub is not None
    await route.hub.aclose()


@pytest.mark.parametrize(
    ("network_policy", "expected_policy", "expect_allow"),
    [
        pytest.param("none", "deny_all", False, id="none-denied-by-default"),
        pytest.param(None, "deny_all", False, id="unset-defaults-to-deny"),
        pytest.param("outbound", None, True, id="outbound-explicit-opt-in"),
    ],
)
async def test_local_dispatch_egress_posture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: object,
    network_policy: str | None,
    expected_policy: str | None,
    expect_allow: bool,
) -> None:
    """Dispatch-level through the REAL `_sandbox_create_workspace` path.

    The real node_runner provisioning step builds the WorkspaceSpec from the
    canonical egress resolution and hands it to the real LocalRuntimeProvider;
    the provider's captured per-workspace config is what a later command would
    use. Local `none`/unset is denied; `outbound` allows only as an explicit
    opt-in.
    """
    import sys

    from farna.core.runtime_provider import process_sandbox
    from farna.core.runtime_provider.local import LocalRuntimeProvider
    from farna.core.runtime_provider.process_sandbox import SandboxPolicy, build_sandbox_request

    async def _fake_discover(**kwargs: object) -> process_sandbox.SandboxExecutorInfo:
        return process_sandbox.SandboxExecutorInfo(path="wxc-exec.exe", tier="fake", needs_dacl_augmentation=False)

    monkeypatch.setattr(process_sandbox, "discover_executor", _fake_discover)
    profile = _profile("local", config_json={"sandbox": {"engine": "mxc"}}, network_policy=network_policy)
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "local"
        assert isinstance(route.provider, LocalRuntimeProvider)
        metadata, egress_resolved = node_runner._sandbox_build_dispatch_metadata(
            resource_limits=None,
            egress_policy=None,
            egress_allowlist=None,
            _profile_net_policy=network_policy,
            _resolved_provider="local",
            node_id="n1",
            run_id="",
            org_id="",
        )
        assert egress_resolved.refusal is None
        assert egress_resolved.policy == expected_policy
        monkeypatch.setattr(node_runner, "_exec_store_dispatch_marker_sandbox", AsyncMock())
        exec_ctx = node_runner._SandboxExecContext(
            session_factory=None,
            org_id="",
            run_id="",
            node_id="n1",
            claim_lease=None,
            sandbox_timeout=30,
            provider="local",
        )
        provisioned = await node_runner._sandbox_create_workspace(
            exec_ctx,
            node_runner._SandboxCreateWorkspaceRequest(
                node_id="n1",
                run_id="",
                org_id="",
                template_id="local",
                sandbox_mode="llm",
                sandbox_timeout=30,
                resource_limits=None,
                _metadata=metadata,
                _egress_resolved=egress_resolved,
                _route_provider=route.provider,
                _route_image_ref="local",
                _resolved_provider="local",
            ),
        )
        sandbox_id = provisioned.sandbox_id
        assert sandbox_id in route.provider._workspaces
        try:
            config = route.provider._configs[sandbox_id]
            assert config.allow_network is expect_allow
            request = build_sandbox_request(
                SandboxPolicy(workspace_dir=str(tmp_path), allow_network=config.allow_network),
                ["cmd", "/c", "echo hi"],
                container_id="c",
            )
            if sys.platform == "win32":
                assert ("internetClient" in request["processContainer"]["capabilities"]) is expect_allow
            else:
                assert (request["network"]["egress"]["default"] == "allow") is expect_allow
        finally:
            await route.provider.destroy_workspace(sandbox_id)
    finally:
        await route.hub.aclose()


async def test_legacy_inert_local_docker_provider_is_dispatch_unbound() -> None:
    """D4 upgrade rule: `local_docker` under its old inert (conformance-only)
    semantics is dispatch-unbound — typed config error at dispatch only."""
    with pytest.raises(SandboxDispatchUnboundError, match="not dispatch-relevant"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("local_docker")), _ORG, _PROFILE_ID)


async def test_runner_docker_route_resolves_hub_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the registration signal set, the hub resolves the Docker provider."""
    monkeypatch.setenv("FARNA_CONTROL_RUNNER_MACHINE_ID", "unit-test-machine")
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://localhost:2375")
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("runner_docker")), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "runner_docker"
        assert route.profile is not None
        assert route.provider is not None
        assert route.hub is not None
        from farna.core.runtime_provider.docker import DockerRuntimeProvider

        assert isinstance(route.provider, DockerRuntimeProvider)
    finally:
        if route.hub is not None:
            await route.hub.aclose()


async def test_runner_docker_without_endpoint_env_is_dispatch_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Registration matrix (ADR 029): with NO FARNA_CONTROL_RUNNER_* and no Docker
    endpoint env, `runner_docker` is not registered — the typed config error
    carries remediation copy instead of a silent fallback."""
    for var in ("FARNA_CONTROL_RUNNER_MACHINE_ID", "FARNA_CONTROL_DOCKER_HOST", "DOCKER_HOST"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(SandboxDispatchUnboundError, match="FARNA_CONTROL_DOCKER_HOST"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("runner_docker")), _ORG, _PROFILE_ID)


async def test_unknown_provider_type_is_dispatch_unbound() -> None:
    with pytest.raises(SandboxDispatchUnboundError, match="not dispatchable"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("warp_drive")), _ORG, _PROFILE_ID)


async def test_build_dispatch_hub_provider_splits_local_concurrency_across_runs_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import farna.core.runtime_config.key_bridge as key_bridge
    import farna.settings as settings_module
    from farna.composition_root import selection
    from farna.core.bundled_runner import runner_dispatch

    captured: list[int] = []
    real_build_hub = runner_dispatch.build_hub

    def fake_build_hub(max_local_concurrency: int | None = None) -> Any:
        hub = real_build_hub(max_local_concurrency=max_local_concurrency)
        captured.append(hub.get("local")._max_concurrency)
        return hub

    monkeypatch.setattr(runner_dispatch, "build_hub", fake_build_hub)
    monkeypatch.delenv("FARNA_CONTROL_MAX_LOCAL_CONCURRENCY", raising=False)
    monkeypatch.setattr(key_bridge, "get_override", lambda key: None)
    monkeypatch.setattr(settings_module, "get_settings", lambda: SimpleNamespace(max_local_concurrency=4))
    monkeypatch.setattr(
        selection,
        "select_execution_environment_provider",
        lambda profile, *, hub, unbound_error_types: SimpleNamespace(
            provider_type="local",
            create_workspace=AsyncMock(),
            exec_command=AsyncMock(),
            destroy_workspace=AsyncMock(),
            read_file=AsyncMock(),
            write_file=AsyncMock(),
            list_files=AsyncMock(),
            get_info=AsyncMock(),
        ),
    )
    monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
    monkeypatch.delenv("SAQ_RUNS_WORKER_INDEX", raising=False)

    await runner_dispatch._build_dispatch_hub_provider(SimpleNamespace())

    monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "2")
    monkeypatch.setenv("SAQ_RUNS_WORKER_INDEX", "1")
    await runner_dispatch._build_dispatch_hub_provider(SimpleNamespace())

    assert captured == [4, 2]


# ---------------------------------------------------------------------------
# Kubernetes route (FAR-1051)
# ---------------------------------------------------------------------------


async def test_kubernetes_profile_resolves_hub_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kubernetes profile resolves through the hub, mirroring runner_docker:
    provider + hub ride the route so node_runner reuses that ONE instance as
    the dispatch provider (and disposes the hub)."""
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("kubernetes")), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "kubernetes"
        assert route.profile is not None
        assert route.provider is not None
        assert route.hub is not None
        # FAR-1051 review: the profile's declared image_ref rides the route so
        # node_runner's sandbox spec uses the same image the bundled-runner
        # mapper maps, instead of the node's E2B template_id.
        assert route.image_ref_override == "modulo-runner:opencode@sha256:" + "a" * 64
        from farna.core.runtime_provider.k8s import KubernetesRuntimeProvider

        assert isinstance(route.provider, KubernetesRuntimeProvider)
    finally:
        if route.hub is not None:
            await route.hub.aclose()


async def test_kubernetes_without_image_ref_is_dispatch_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-1051 review: a kubernetes profile with no image_ref would fall
    through to the node's E2B ``template_id`` as the pod image and fail at
    provision time (ImagePullBackOff). Route resolution fails LOUD instead,
    naming the missing image_ref, before the hub is even built."""
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")

    with pytest.raises(SandboxDispatchUnboundError, match="image_ref"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("kubernetes", image_ref=None)), _ORG, _PROFILE_ID)


async def test_kubernetes_without_opt_in_is_dispatch_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """No silent fallback: without ``FARNA_CONTROL_KUBERNETES_ENABLED`` the typed
    config error carries the remediation env var — never E2B, never local,
    even with an E2B key sitting in the environment."""
    monkeypatch.delenv("FARNA_CONTROL_KUBERNETES_ENABLED", raising=False)
    monkeypatch.setenv("FARNA_CONTROL_E2B_API_KEY", "test-key")
    monkeypatch.setenv("E2B_API_KEY", "test-key")

    with pytest.raises(SandboxDispatchUnboundError, match="FARNA_CONTROL_KUBERNETES_ENABLED"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("kubernetes")), _ORG, _PROFILE_ID)


async def test_kubernetes_route_new_family_error_propagates_unwrapped() -> None:
    """Error-family site map A: the route's config-error handler maps ONLY the
    config family — a new-family error (rate limit, workspace gone) from the
    hub must escape as itself, never flattened into a config error."""
    from farna.core.bundled_runner import runner_dispatch
    from farna.core.runtime_provider import RateLimitedError

    def _boom_hub(**_kwargs: object) -> object:
        raise RateLimitedError("substrate rate limit / quota exceeded")

    with (
        patch.object(runner_dispatch, "build_hub", side_effect=_boom_hub),
        pytest.raises(RateLimitedError, match="rate limit"),
    ):
        await runner_dispatch.resolve_sandbox_dispatch_route(_session_factory_returning(_profile("kubernetes")), _ORG, _PROFILE_ID)


def test_placeholder_digest_detection() -> None:
    assert is_placeholder_bundled_runner_image_ref("modulo-runner:opencode@sha256:" + "0" * 64) is True
    assert is_placeholder_bundled_runner_image_ref("modulo-runner:opencode@sha256:" + "a" * 64) is False
    assert is_placeholder_bundled_runner_image_ref(None) is False
    assert is_placeholder_bundled_runner_image_ref("") is False


async def test_runner_docker_placeholder_digest_is_dispatch_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail-loud (don't silently break at container-create) when the profile still
    carries the release-advanced placeholder digest — a known GA follow-up."""
    monkeypatch.setenv("FARNA_CONTROL_RUNNER_MACHINE_ID", "unit-test-machine")
    placeholder_profile = _profile(
        "runner_docker",
        image_ref="modulo-runner:opencode@sha256:" + "0" * 64,
    )
    with pytest.raises(SandboxDispatchUnboundError, match="placeholder digest"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(placeholder_profile), _ORG, _PROFILE_ID)


# ---------------------------------------------------------------------------
# Locked-ephemeral persistence (model/crud validator parity)
# ---------------------------------------------------------------------------


async def test_runner_docker_retained_persistence_rejected_at_dispatch() -> None:
    profile = _profile("runner_docker", persistence_policy="retained")
    with pytest.raises(SandboxDispatchUnboundError, match="locks persistence_policy"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)


async def test_runner_docker_cache_persistence_rejected_at_dispatch() -> None:
    profile = _profile("runner_docker", persistence_policy="cache")
    with pytest.raises(SandboxDispatchUnboundError, match="locks persistence_policy"):
        await resolve_sandbox_dispatch_route(_session_factory_returning(profile), _ORG, _PROFILE_ID)


async def test_e2b_profile_keeps_non_ephemeral_persistence() -> None:
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("e2b", persistence_policy="cache")), _ORG, _PROFILE_ID)
    assert route.provider_type == "e2b"


# ---------------------------------------------------------------------------
# Loud E2B dispatch-time timeout validation (no silent clamp)
# ---------------------------------------------------------------------------


def test_e2b_timeout_at_graph_validator_bound_passes() -> None:
    assert validate_e2b_dispatch_timeout(3300) is None


def test_e2b_timeout_over_bound_raises_loudly() -> None:
    with pytest.raises(SandboxDispatchTimeoutValidationError, match="3301"):
        validate_e2b_dispatch_timeout(3301)


def test_e2b_timeout_uses_selected_profile_cap() -> None:
    assert validate_e2b_dispatch_timeout(300, max_timeout_seconds=300) is None
    with pytest.raises(SandboxDispatchTimeoutValidationError, match="301"):
        validate_e2b_dispatch_timeout(301, max_timeout_seconds=300)


def test_e2b_timeout_none_and_unparsable_are_noops() -> None:
    assert validate_e2b_dispatch_timeout(None) is None
    assert validate_e2b_dispatch_timeout("not-a-number") is None
    assert validate_e2b_dispatch_timeout(0) is None


# ---------------------------------------------------------------------------
# WorkspaceSpec construction
# ---------------------------------------------------------------------------


def test_workspace_spec_carries_structured_labels_and_network() -> None:
    spec = _workspace_spec_for_dispatch(
        _profile("runner_docker"),
        org_id=_ORG,
        run_id="run-123",
        node_id="node-9",
        run_uuid=uuid.uuid4(),
    )
    assert spec.workspace_metadata == {
        "modulo.run.id": "run-123",
        "modulo.org.id": str(_ORG),
        "modulo.node.id": "node-9",
        # FAR-1690: the typed egress posture rides the workspace metadata —
        # never a boolean. A mediated Docker dispatch (the default mode)
        # enforces the posture through its internal job network.
        _EGRESS_POSTURE_KEY: "enforced_by_substrate",
        # FAR-2693 dual-write: the current key is stamped alongside the
        # legacy spelling so the reconciler can prefer it.
        "farna-control.run.id": "run-123",
        "farna-control.org.id": str(_ORG),
        "farna-control.node.id": "node-9",
        "farna-control.egress.posture": "enforced_by_substrate",
    }
    assert spec.workspace_network == "modulo-runner-workspace"
    assert spec.egress_policy == "outbound"
    assert spec.image_ref.startswith("modulo-runner:opencode@sha256:")
    assert spec.resource_limits == {"memory_mb": 1024}
    assert spec.timeout_seconds == 1800


def test_workspace_spec_timeout_default_matches_template_constant() -> None:
    """FAR-1494: the dispatch workspace-spec timeout DEFAULT is sourced from
    the shared template constant. This is the coupling guard for the dispatch
    site (``_workspace_spec_for_dispatch``): a profile whose ``config_json``
    omits ``timeout_seconds`` must fall back to
    ``TEMPLATE_CONFIG_JSON["timeout_seconds"]``. This catches divergence
    between this site and the constant (e.g. a re-hardcoded literal); a pure
    constant-value drift is not detected here (the site and the assertion move
    together) and is covered by the constant-pinning tests in
    ``tests/unit/core/bundled_runner/test_profile.py``. (The sandbox-test route
    default is guarded separately by
    test_build_workspace_spec_timeout_default_matches_template_constant.)"""
    profile = _profile(
        "runner_docker",
        config_json={"memory_mb": 1024, "workspace_network": "modulo-runner-workspace"},
    )
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=_ORG,
        run_id="run-123",
        node_id="node-9",
        run_uuid=uuid.uuid4(),
    )
    assert spec.timeout_seconds == TEMPLATE_CONFIG_JSON["timeout_seconds"]


def test_workspace_spec_none_egress_opt_in_maps_to_none_policy() -> None:
    profile = _profile("runner_docker", network_policy="none")
    spec = _workspace_spec_for_dispatch(profile, org_id=_ORG, run_id="run-123", node_id="node-9", run_uuid=uuid.uuid4())
    assert spec.egress_policy == "none"


def test_workspace_spec_selected_egress_refused_on_docker_tier() -> None:
    """FAR-1064: network_policy='selected' (egress allowlist) must be refused on
    the Docker / Bundled Runner tier — Docker cannot enforce per-host egress
    allowlists, so granting full outbound would be a fail-open on a security
    control.  The operator must use 'outbound' or 'none', or switch tiers."""
    profile = _profile("runner_docker", network_policy="selected")
    with pytest.raises(SandboxTierRefusedError, match="egress refused on Docker tier"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


# ---------------------------------------------------------------------------
# WorkspaceSpec egress tier follows the RESOLVED provider (FAR-1051)
# ---------------------------------------------------------------------------


def test_workspace_spec_kubernetes_tier_refuses_unenforceable_egress() -> None:
    """FAR-1051, FAR-2068: the tier follows the profile's resolved provider.
    A kubernetes profile with network_policy='selected' is refused — the
    Kubernetes tier cannot express a host:port allowlist via NetworkPolicy
    without a higher-level controller. deny_all (network_policy='none') is
    now accepted as DECLARED posture (Helm-rendered NetworkPolicy)."""
    profile = _profile("kubernetes", network_policy="selected")
    with pytest.raises(SandboxTierRefusedError, match="egress refused on Kubernetes tier"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_kubernetes_deny_all_accepted_when_chart_policy_deployed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-2068: with the chart's workspace NetworkPolicy deployed (the chart
    injects the signal), a kubernetes deny_all profile maps to the spec's
    'none' egress and records the DECLARED posture metadata."""
    monkeypatch.setenv("FARNA_CONTROL_WORKSPACE_NETWORK_POLICY", "enabled")
    profile = _profile("kubernetes", network_policy="none")
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=_ORG,
        run_id="run-123",
        node_id="node-9",
        run_uuid=uuid.uuid4(),
    )
    assert spec.egress_policy == "none"
    assert spec.workspace_metadata[_EGRESS_POSTURE_KEY] == "declared"


def test_workspace_spec_kubernetes_deny_all_refused_without_chart_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-2068 fail-closed default: with no workspace NetworkPolicy deployed,
    the chart injects no signal and a deny_all profile is refused at dispatch
    instead of certifying an enforcement nothing performs."""
    monkeypatch.delenv("FARNA_CONTROL_WORKSPACE_NETWORK_POLICY", raising=False)
    profile = _profile("kubernetes", network_policy="none")
    with pytest.raises(SandboxTierRefusedError, match="workspace NetworkPolicy"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_kubernetes_tier_allows_provider_default_egress() -> None:
    """The same kubernetes profile on the provider-default posture resolves
    normally — only the unenforceable policy is refused, never the dispatch."""
    profile = _profile("kubernetes", network_policy="outbound")
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=_ORG,
        run_id="run-123",
        node_id="node-9",
        run_uuid=uuid.uuid4(),
    )
    assert spec.egress_policy == "outbound"


def test_workspace_spec_unknown_provider_type_fails_closed() -> None:
    """An unrecognised provider_type passes through RAW as the tier, so the
    resolver refuses it as an unknown tier (fail-closed) — it must never
    silently fall back to an enforceable tier."""
    profile = _profile("quantum_entangler", network_policy="outbound")
    with pytest.raises(SandboxTierRefusedError, match="unknown tier"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_selected_maps_losslessly_when_resolution_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAR-1050: when egress resolution succeeds with 'selected' (allowlist
    present), the WorkspaceSpec must carry 'selected' — never collapse it
    into the permissive 'outbound' (the ADR 040 fail-open defect class).

    The Docker tier refuses 'selected' upstream today (tier capability —
    see the test above), so this exercises the defence-in-depth mapping
    branch directly.
    """
    from farna.core.pipeline_engine.egress import EgressResolution

    selected_with_allowlist = EgressResolution(
        policy="selected",
        allowlist=[{"host": "api.github.com", "port": 443}],
        refusal=None,
    )
    monkeypatch.setattr(
        "farna.core.pipeline_engine.egress.resolve_egress",
        lambda **_kwargs: selected_with_allowlist,
    )

    spec = _workspace_spec_for_dispatch(_profile("runner_docker"), org_id=_ORG, run_id="run-123", node_id="node-9", run_uuid=uuid.uuid4())

    assert spec.egress_policy == "selected"
    # FAR-1050 review follow-up: the selected-mode allowlist must ride the
    # WorkspaceSpec metadata carrier (the key the E2B provider reads), not be
    # dropped — otherwise 'selected' would behave as deny_all.
    assert json.loads(spec.workspace_metadata["egress_allowlist"]) == [{"host": "api.github.com", "port": 443}]


def test_workspace_spec_unknown_canonical_policy_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrecognised canonical policy must map to the deny value, never to
    the permissive 'outbound'."""
    from farna.core.pipeline_engine.egress import EgressResolution

    monkeypatch.setattr(
        "farna.core.pipeline_engine.egress.resolve_egress",
        lambda **_kwargs: EgressResolution(policy="bogus_policy", allowlist=None, refusal=None),
    )

    spec = _workspace_spec_for_dispatch(_profile("runner_docker"), org_id=_ORG, run_id="run-123", node_id="node-9", run_uuid=uuid.uuid4())

    assert spec.egress_policy == "none"


def test_workspace_spec_blank_metadata_values_dropped() -> None:
    spec = _workspace_spec_for_dispatch(_profile("runner_docker"), org_id=None, run_id="", node_id="node-9", run_uuid=None)
    # Empty run/org values are dropped (both spellings, FAR-2693); the
    # FAR-1690 typed egress posture is always present under both keys
    # (enforced_by_substrate for the default mediated Docker dispatch).
    assert spec.workspace_metadata == {
        "modulo.node.id": "node-9",
        _EGRESS_POSTURE_KEY: "enforced_by_substrate",
        "farna-control.node.id": "node-9",
        "farna-control.egress.posture": "enforced_by_substrate",
    }


def test_workspace_spec_unmediated_docker_keeps_none_posture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FARNA_CONTROL_EGRESS_MEDIATION", "unmediated")
    spec = _workspace_spec_for_dispatch(_profile("runner_docker"), org_id=_ORG, run_id="run-123", node_id="node-9", run_uuid=uuid.uuid4())
    assert spec.workspace_metadata["farna-control.egress.posture"] == "none"
    assert spec.workspace_metadata[_EGRESS_POSTURE_KEY] == "none"


# ---------------------------------------------------------------------------
# Run-event broker resolution (live stream publication)
# ---------------------------------------------------------------------------


def test_run_broker_for_unknown_run_returns_none() -> None:
    assert _run_broker_for("") is None
    assert _run_broker_for(str(uuid.uuid4())) is None


def test_run_broker_for_invalid_id_returns_none() -> None:
    assert _run_broker_for("not-a-uuid") is None


# ---------------------------------------------------------------------------
# workspace_network validation at dispatch (FAR-1020)
# ---------------------------------------------------------------------------


def test_workspace_spec_rejects_host_network_mode() -> None:
    """Structural test: _workspace_spec_for_dispatch must reject host."""
    profile = _profile("runner_docker", config_json={"workspace_network": "host"})
    with pytest.raises(WorkspaceNetworkValidationError, match="host"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_rejects_container_sharing() -> None:
    """Structural test: _workspace_spec_for_dispatch must reject container:*."""
    profile = _profile("runner_docker", config_json={"workspace_network": "container:abc123"})
    with pytest.raises(WorkspaceNetworkValidationError, match="container:"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_rejects_bridge_network() -> None:
    """Structural test: _workspace_spec_for_dispatch must reject bridge."""
    profile = _profile("runner_docker", config_json={"workspace_network": "bridge"})
    with pytest.raises(WorkspaceNetworkValidationError, match="bridge"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


def test_workspace_spec_rejects_default_network() -> None:
    """Structural test: _workspace_spec_for_dispatch must reject default."""
    profile = _profile("runner_docker", config_json={"workspace_network": "default"})
    with pytest.raises(WorkspaceNetworkValidationError, match="default"):
        _workspace_spec_for_dispatch(
            profile,
            org_id=_ORG,
            run_id="run-123",
            node_id="node-9",
            run_uuid=uuid.uuid4(),
        )


# ---------------------------------------------------------------------------
# FAR-1558: pipeline -> frozen snapshot -> dispatch route
# ---------------------------------------------------------------------------


class _MatchingProfileSessionCM:
    """Session double that serves the profile row ONLY when the executed
    same-org SELECT actually asks for ``expected_id``.

    This is what makes the FAR-1558 chain test discriminating: route
    resolution must hand the SNAPSHOT's frozen id to
    ``load_environment_profile``'s query. A resolution that read some other
    source would get ``None`` back and resolve the default route instead.
    """

    def __init__(self, profile: object, expected_id: uuid.UUID) -> None:
        self._expected = expected_id
        self._profile = profile
        self._session = SimpleNamespace(
            execute=AsyncMock(side_effect=self._execute),
            begin=lambda: _NullTransaction(),
            in_transaction=lambda: True,
            get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
            info={},
        )

    def _execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        try:
            params = {str(value) for value in stmt.compile().params.values()}
        except (AttributeError, TypeError, ValueError):
            params = set()
        found = self._profile if str(self._expected) in params else None
        return SimpleNamespace(scalar_one_or_none=lambda: found)

    async def __aenter__(self) -> SimpleNamespace:
        return self._session

    async def __aexit__(self, *args: object) -> None:
        return None


def _matching_session_factory(profile: object, expected_id: uuid.UUID) -> Any:
    cm = _MatchingProfileSessionCM(profile, expected_id)
    return lambda: cm


async def test_run_dispatch_uses_the_profile_frozen_onto_the_snapshot() -> None:
    """FAR-1558: a run's resolved route comes from the SNAPSHOT's binding.

    Both halves run for real: ``create_snapshot_from_live_graph`` performs the
    pipeline -> snapshot copy, and ``resolve_sandbox_dispatch_route`` ->
    ``load_environment_profile`` performs the same-org lookup. Only the DB rows
    are faked — and the session double refuses to serve the profile unless the
    lookup asked for the id the snapshot froze, so the chain cannot pass by
    accident. The provider itself is faked (no container/cluster touched).
    """
    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    bound_profile_id = uuid.uuid4()
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()

    pipeline = MagicMock()
    pipeline.id = pipeline_id
    pipeline.organisation_id = org_id
    pipeline.environment_profile_id = bound_profile_id
    pipeline.graph_nodes_json = [
        {"id": str(source_id), "agent_id": None, "connector_binding": None},
        {"id": str(target_id), "agent_id": None, "connector_binding": None},
    ]
    pipeline.run_context_defaults = {}

    edge = MagicMock()
    edge.id = uuid.uuid4()
    edge.source_node_id = source_id
    edge.target_node_id = target_id
    edge.edge_type = "normal"
    edge.hitl_review_config = None
    edge.condition_expression = None

    snapshot_session = AsyncMock(spec=AsyncSession)
    snapshot_session.execute.side_effect = [
        _scalar_result(pipeline),
        _scalars_result([edge]),
        _scalars_result([_profile("e2b", id=bound_profile_id, organisation_id=org_id)]),
        _allocation_lock_result(),  # FAR-1625 allocation row lock (result ignored)
        _scalar_result(1),
        _scalars_result([]),
        _scalars_result([]),
    ]

    with _bind_lock_connection(snapshot_session, _lock_attempt_result(True)):
        snapshot = await create_snapshot_from_live_graph(snapshot_session, pipeline_id=pipeline_id)

    assert snapshot is not None
    assert snapshot.environment_profile_id == bound_profile_id

    route = await resolve_sandbox_dispatch_route(
        _matching_session_factory(_profile("e2b", id=bound_profile_id), bound_profile_id),
        org_id,
        snapshot.environment_profile_id,
    )

    assert route.provider_type == "e2b"
    assert route.profile is not None
    assert route.profile.id == snapshot.environment_profile_id


async def test_null_snapshot_binding_keeps_the_default_route() -> None:
    """FAR-1558 regression guard for the default path: an UNBOUND pipeline
    freezes NULL, and a NULL binding resolves the default (provider-less)
    route exactly as before the binding existed."""
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("e2b")), _ORG, None)
    assert route.provider_type == "none"
    assert route.profile is None


# ---------------------------------------------------------------------------
# FAR-1598: dispatch-time team-scope backstop (+ the real run-path chain)
# ---------------------------------------------------------------------------


class _TeamScopeSessionCM:
    """Session double serving BOTH reads of the FAR-1598 backstop.

    Serves the profile row only when the same-org SELECT asks for
    ``expected_profile_id``, and the pipeline owner team only when the
    owner-team SELECT asks for ``expected_pipeline_id`` — so the run-path
    chain cannot pass by accident: the profile id must come from the frozen
    snapshot and the pipeline id from the executor-seeded conformance ctx.
    ``info`` is asserted afterwards for the team-blind (execution-context)
    widening of the load read.
    """

    def __init__(
        self,
        profile: object,
        *,
        expected_profile_id: uuid.UUID,
        pipeline_owner_team: uuid.UUID | None,
        expected_pipeline_id: uuid.UUID | None,
    ) -> None:
        self._profile = profile
        self._expected_profile_id = expected_profile_id
        self._pipeline_owner_team = pipeline_owner_team
        self._expected_pipeline_id = expected_pipeline_id
        self.profile_queries = 0
        self.owner_team_queries = 0
        self._session = SimpleNamespace(
            execute=AsyncMock(side_effect=self._execute),
            begin=lambda: _NullTransaction(),
            in_transaction=lambda: True,
            get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")),
            info={},
        )

    @property
    def session(self) -> SimpleNamespace:
        return self._session

    def _execute(self, stmt: Any, *_args: Any, **_kwargs: Any) -> Any:
        try:
            sql = str(stmt)
            params = {str(value) for value in stmt.compile().params.values()}
        except (AttributeError, TypeError, ValueError):
            sql, params = "", set()
        if "environment_profiles" in sql:
            self.profile_queries += 1
            found = self._profile if str(self._expected_profile_id) in params else None
            return SimpleNamespace(scalar_one_or_none=lambda: found)
        if "pipelines" in sql:
            self.owner_team_queries += 1
            found = self._pipeline_owner_team if self._expected_pipeline_id is not None and str(self._expected_pipeline_id) in params else None
            return SimpleNamespace(scalar_one_or_none=lambda: found)
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    async def __aenter__(self) -> SimpleNamespace:
        return self._session

    async def __aexit__(self, *args: object) -> None:
        return None


async def _freeze_snapshot_with_bound_profile(
    *,
    org_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    bound_profile_id: uuid.UUID,
) -> Any:
    """REAL ``create_snapshot_from_live_graph`` freeze of a live pipeline
    (two-node graph) whose environment-profile binding is set."""
    source_id = uuid.uuid4()
    target_id = uuid.uuid4()

    pipeline = MagicMock()
    pipeline.id = pipeline_id
    pipeline.organisation_id = org_id
    pipeline.environment_profile_id = bound_profile_id
    pipeline.graph_nodes_json = [
        {"id": str(source_id), "agent_id": None, "connector_binding": None},
        {"id": str(target_id), "agent_id": None, "connector_binding": None},
    ]
    pipeline.run_context_defaults = {}

    edge = MagicMock()
    edge.id = uuid.uuid4()
    edge.source_node_id = source_id
    edge.target_node_id = target_id
    edge.edge_type = "normal"
    edge.hitl_review_config = None
    edge.condition_expression = None

    snapshot_session = AsyncMock(spec=AsyncSession)
    snapshot_session.execute.side_effect = [
        _scalar_result(pipeline),
        _scalars_result([edge]),
        _scalars_result([_profile("e2b", id=bound_profile_id, organisation_id=org_id)]),
        _allocation_lock_result(),  # FAR-1625 allocation row lock (result ignored)
        _scalar_result(1),
        _scalars_result([]),
        _scalars_result([]),
    ]
    with _bind_lock_connection(snapshot_session, _lock_attempt_result(True)):
        snapshot = await create_snapshot_from_live_graph(snapshot_session, pipeline_id=pipeline_id)
    assert snapshot is not None
    assert snapshot.environment_profile_id == bound_profile_id
    return snapshot


async def test_team_private_profile_cross_team_binding_refused_at_dispatch() -> None:
    """Backstop shape: a team-private profile owned by ANOTHER team is refused
    with the typed error carrying the shared named code — no route, no provider."""
    cm = _TeamScopeSessionCM(
        _profile("e2b", visibility="team", owner_team_id=uuid.uuid4()),
        expected_profile_id=_PROFILE_ID,
        pipeline_owner_team=uuid.uuid4(),
        expected_pipeline_id=_PIPELINE_ID,
    )
    with pytest.raises(SandboxDispatchUnboundError, match="environment_profile_team_mismatch"):
        await resolve_sandbox_dispatch_route(lambda: cm, _ORG, _PROFILE_ID, pipeline_id=_PIPELINE_ID)


async def test_team_private_profile_without_a_pipeline_id_fails_closed() -> None:
    """Unknown pipeline team (no id threaded) must REFUSE a team-private
    profile — fail closed, never dispatch it unjudged."""
    cm = _TeamScopeSessionCM(
        _profile("e2b", visibility="team", owner_team_id=uuid.uuid4()),
        expected_profile_id=_PROFILE_ID,
        pipeline_owner_team=None,
        expected_pipeline_id=None,
    )
    with pytest.raises(SandboxDispatchUnboundError, match="environment_profile_team_mismatch"):
        await resolve_sandbox_dispatch_route(lambda: cm, _ORG, _PROFILE_ID, pipeline_id=None)
    # No pipeline id -> no owner-team query was even attempted.
    assert cm.owner_team_queries == 0


async def test_org_visible_profile_dispatch_is_unchanged() -> None:
    """Org-visible profiles never mismatch: the backstop neither refuses nor
    issues the owner-team read, and the load read is team-BLIND (execution
    context) so a team-owned profile row would be visible to dispatch."""
    cm = _TeamScopeSessionCM(
        _profile("e2b", visibility="org", owner_team_id=uuid.uuid4()),
        expected_profile_id=_PROFILE_ID,
        pipeline_owner_team=uuid.uuid4(),
        expected_pipeline_id=_PIPELINE_ID,
    )
    route = await resolve_sandbox_dispatch_route(lambda: cm, _ORG, _PROFILE_ID, pipeline_id=_PIPELINE_ID)
    assert route.provider_type == "e2b"
    assert route.profile is not None
    assert cm.owner_team_queries == 0
    assert cm.session.info.get("execution_context") is True


async def test_run_dispatch_refuses_a_drifted_team_mismatched_binding() -> None:
    """FAR-1598 acceptance: the PRODUCTION consumption chain refuses a drifted
    team-mismatched binding — typed error, no provider selected.

    Every step is real: ``create_snapshot_from_live_graph`` freezes the
    binding -> ``set_conformance_ctx`` (the executor's own call shape) seeds
    the run ctx -> ``_resolve_sandbox_dispatch_route_for_run`` (the seam
    ``_sandbox_agent_impl`` itself calls) reads the ctx ->
    ``resolve_sandbox_dispatch_route`` loads the profile and applies the
    shared FAR-1558 predicate. Only the DB rows are faked, and the double
    answers ONLY for the frozen profile id / ctx pipeline id.

    Prove-the-fix: delete the backstop from route resolution and this test
    fails — the mismatched binding resolves a route and builds a hub instead
    of raising (the ``pytest.raises`` sees no exception, and
    ``build_hub`` is called).
    """
    from farna.core.bundled_runner import runner_dispatch
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    bound_profile_id = uuid.uuid4()
    team_a = uuid.uuid4()
    team_b = uuid.uuid4()

    snapshot = await _freeze_snapshot_with_bound_profile(org_id=org_id, pipeline_id=pipeline_id, bound_profile_id=bound_profile_id)

    # DRIFT: the profile is now team-private and owned by team_b while the
    # pipeline belongs to team_a — a binding no REST writer would accept
    # (e.g. a direct DB write), exactly the FAR-1598 backstop case.
    profile = _profile("runner_docker", id=bound_profile_id, visibility="team", owner_team_id=team_b)
    cm = _TeamScopeSessionCM(
        profile,
        expected_profile_id=bound_profile_id,
        pipeline_owner_team=team_a,
        expected_pipeline_id=pipeline_id,
    )

    def session_factory() -> object:
        return cm

    set_conformance_ctx(session_factory, org_id, snapshot.environment_profile_id, pipeline_id, [], False)
    state = {"_org_id": str(org_id), "_pipeline_id": str(pipeline_id)}
    try:
        with (
            patch.object(runner_dispatch, "build_hub") as build_hub_mock,
            pytest.raises(SandboxDispatchUnboundError, match="environment_profile_team_mismatch"),
        ):
            await node_runner._resolve_sandbox_dispatch_route_for_run(state, session_factory)
        # No provider was selected: the refusal precedes hub resolution.
        build_hub_mock.assert_not_called()
        # Both halves of the chain really ran, against the frozen ids.
        assert cm.profile_queries == 1
        assert cm.owner_team_queries == 1
    finally:
        node_runner._conformance_ctx_cv.set(None)


async def test_run_dispatch_same_team_binding_resolves_through_the_real_chain() -> None:
    """The mirror: a LEGAL same-team binding dispatches through the same chain.

    Two wiring facts the refusal test depends on, pinned here: the owner-team
    read actually happens (the ctx's pipeline id reaches it — absent that,
    the unknown team would fail-closed and THIS test would refuse), and the
    profile load is team-BLIND (``app.execution_context`` set — without the
    widening, Postgres RLS would hide the row and this binding would silently
    resolve the DEFAULT route).
    """
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    bound_profile_id = uuid.uuid4()
    team_a = uuid.uuid4()

    snapshot = await _freeze_snapshot_with_bound_profile(org_id=org_id, pipeline_id=pipeline_id, bound_profile_id=bound_profile_id)
    profile = _profile("e2b", id=bound_profile_id, visibility="team", owner_team_id=team_a)
    cm = _TeamScopeSessionCM(
        profile,
        expected_profile_id=bound_profile_id,
        pipeline_owner_team=team_a,
        expected_pipeline_id=pipeline_id,
    )

    def session_factory() -> object:
        return cm

    set_conformance_ctx(session_factory, org_id, snapshot.environment_profile_id, pipeline_id, [], False)
    state = {"_org_id": str(org_id), "_pipeline_id": str(pipeline_id)}
    try:
        route = await node_runner._resolve_sandbox_dispatch_route_for_run(state, session_factory)
    finally:
        node_runner._conformance_ctx_cv.set(None)

    assert route.provider_type == "e2b"
    assert route.profile is not None
    assert route.profile.id == snapshot.environment_profile_id
    assert cm.owner_team_queries == 1
    assert cm.session.info.get("execution_context") is True


async def test_sandbox_impl_runner_docker_validates_profile_timeout_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-E2B providers (runner_docker) validate sandbox_timeout against profile effective cap."""
    from farna.core.pipeline_engine import node_runner
    from farna.core.pipeline_engine.node_runner import set_conformance_ctx

    org_id = uuid.uuid4()
    pipeline_id = uuid.uuid4()
    bound_profile_id = uuid.uuid4()
    team_a = uuid.uuid4()

    snapshot = await _freeze_snapshot_with_bound_profile(org_id=org_id, pipeline_id=pipeline_id, bound_profile_id=bound_profile_id)
    profile = _profile(
        "runner_docker",
        id=bound_profile_id,
        visibility="team",
        owner_team_id=team_a,
        max_node_seconds=300,
    )
    cm = _TeamScopeSessionCM(
        profile,
        expected_profile_id=bound_profile_id,
        pipeline_owner_team=team_a,
        expected_pipeline_id=pipeline_id,
    )

    def session_factory() -> object:
        return cm

    set_conformance_ctx(session_factory, org_id, snapshot.environment_profile_id, pipeline_id, [], False)
    state = {"_org_id": str(org_id), "_pipeline_id": str(pipeline_id)}

    config = MagicMock()
    config.node_id = "node-1"
    config.node_def = {}
    config.sandbox_mode = "script"
    config.agent_command = []
    config.agent_prompt_template = ""
    config.template_id = "opencode"
    config.egress_policy = None
    config.egress_allowlist = None
    config.resource_limits = None
    config.read_only = False
    config.git_credentials = False
    config.wallclock_budget_seconds = None
    config.output_schema_json = None
    config.sandbox_timeout = 301
    config.stall_timeout_override = None
    config.context_files = None
    config.enable_heartbeat = False
    config.watch_log_path = None
    config.stdout_percentage_delta = None
    config.watch_globs = None
    config.stdout_retention_mode = None
    config.stdout_max_bytes = None
    config.delivery_sentinel = None
    config.single_pr_per_run = False
    config.loop_intercept_config = None
    config.session_factory = session_factory
    config.workspace_inputs = None
    config.schema_id = None
    config.schema_version = None

    fake_hub = MagicMock()
    fake_hub.resolve.return_value = MagicMock()
    monkeypatch.setattr("farna.core.bundled_runner.runner_dispatch.build_hub", lambda **_: fake_hub)
    monkeypatch.setattr(sandbox_entrypoint, "_run_conformance_gate", AsyncMock())
    monkeypatch.setattr(sandbox_entrypoint, "_resolve_schema_validator_mode", AsyncMock(return_value="lenient"))

    try:
        with pytest.raises(SandboxDispatchTimeoutValidationError, match="301"):
            await node_runner._sandbox_agent_impl(state, config=config)
    finally:
        node_runner._conformance_ctx_cv.set(None)


# ---------------------------------------------------------------------------
# FAR-1784: air-gap substrate enforcement at the dispatch boundary
#
# Catalogue/listing filtering alone is not a control: a stored environment
# profile (e2b) or a profile-less sandbox node can still dispatch. These tests
# pin the dispatch-time refusal so air-gap mode actually enforces the boundary.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider_type", "provider_fragment"),
    [
        pytest.param("e2b", "e2b", id="refuses-e2b-profile"),
        pytest.param("warp_drive", "warp_drive", id="refuses-unrecognised-profile"),
    ],
)
async def test_air_gap_on_refuses_non_capable_profile_at_dispatch(
    enable_air_gap: None,
    provider_type: str,
    provider_fragment: str,
) -> None:
    """Air-gap ON refuses e2b and any unrecognised provider at route resolution.

    The refusal is an ``AirGapSubstrateRefusedError`` — a
    ``SandboxDispatchUnboundError`` subclass, so every existing dispatch-unbound
    handler catches it — and its message names the provider and the remediation.
    """
    with pytest.raises(AirGapSubstrateRefusedError) as exc_info:
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile(provider_type)), _ORG, _PROFILE_ID)

    error = exc_info.value
    # Subclass contract: existing handlers catch the dispatch-unbound family.
    assert isinstance(error, SandboxDispatchUnboundError)
    message = str(error)
    assert provider_fragment in message
    # Remediation names both in-perimeter providers and the toggle.
    assert "runner_docker" in message
    assert "kubernetes" in message
    assert "air-gap" in message.lower()


async def test_air_gap_on_allows_runner_docker_substrate(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Air-gap ON must NOT block an in-perimeter runner_docker profile."""
    monkeypatch.setenv("FARNA_CONTROL_RUNNER_MACHINE_ID", "unit-test-machine")
    monkeypatch.setenv("FARNA_CONTROL_DOCKER_HOST", "tcp://localhost:2375")
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("runner_docker")), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "runner_docker"
    finally:
        if route.hub is not None:
            await route.hub.aclose()


async def test_air_gap_on_allows_kubernetes_substrate(enable_air_gap: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Air-gap ON must NOT block an in-perimeter kubernetes profile."""
    monkeypatch.setenv("FARNA_CONTROL_KUBERNETES_ENABLED", "1")
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("kubernetes")), _ORG, _PROFILE_ID)
    try:
        assert route.provider_type == "kubernetes"
    finally:
        if route.hub is not None:
            await route.hub.aclose()


async def test_air_gap_off_e2b_route_is_unchanged(disable_air_gap: None) -> None:
    """Air-gap OFF (the default) leaves the e2b route exactly as it was."""
    route = await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("e2b")), _ORG, _PROFILE_ID)
    assert route.provider_type == "e2b"


async def test_air_gap_off_unrecognised_profile_stays_generic_dispatch_unbound(disable_air_gap: None) -> None:
    """Air-gap OFF keeps the pre-existing generic refusal for an unknown type
    (never the air-gap error)."""
    with pytest.raises(SandboxDispatchUnboundError, match="not dispatchable") as exc_info:
        await resolve_sandbox_dispatch_route(_session_factory_returning(_profile("warp_drive")), _ORG, _PROFILE_ID)
    assert not isinstance(exc_info.value, AirGapSubstrateRefusedError)


def _bare_sandbox_config(session_factory: object, *, sandbox_timeout: int = 300) -> MagicMock:
    """A minimal ``_SandboxNodeConfig``-shaped double for the node-level guard.

    Only the attributes read BEFORE the air-gap guard need real values; a
    MagicMock covers the rest, matching the existing ``_sandbox_agent_impl``
    timeout test's shape.
    """
    config = MagicMock()
    for name, value in {
        "node_id": "node-1",
        "node_def": {},
        "sandbox_mode": "script",
        "agent_command": [],
        "agent_prompt_template": "",
        "template_id": "opencode",
        "egress_policy": None,
        "egress_allowlist": None,
        "resource_limits": None,
        "read_only": False,
        "git_credentials": False,
        "wallclock_budget_seconds": None,
        "output_schema_json": None,
        "sandbox_timeout": sandbox_timeout,
        "stall_timeout_override": None,
        "context_files": None,
        "enable_heartbeat": False,
        "watch_log_path": None,
        "stdout_percentage_delta": None,
        "watch_globs": None,
        "stdout_retention_mode": None,
        "stdout_max_bytes": None,
        "delivery_sentinel": None,
        "single_pr_per_run": False,
        "loop_intercept_config": None,
        "session_factory": session_factory,
        "workspace_inputs": None,
        "schema_id": None,
        "schema_version": None,
    }.items():
        setattr(config, name, value)
    return config


async def test_air_gap_on_refuses_legacy_e2b_sandbox_impl_without_bound_profile(
    enable_air_gap: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PRODUCTION no-bound-profile path (session_factory present, no bound
    profile -> the historical "none" default route) must be refused by the node
    guard before any provider or sandbox is created."""
    node_runner._conformance_ctx_cv.set(None)
    monkeypatch.setattr(sandbox_entrypoint, "_run_conformance_gate", AsyncMock())
    monkeypatch.setattr(sandbox_entrypoint, "_resolve_schema_validator_mode", AsyncMock(return_value="lenient"))
    provision = AsyncMock()
    monkeypatch.setattr(sandbox_entrypoint, "_sandbox_provision_and_materialise", provision)

    config = _bare_sandbox_config(_session_factory_returning(None))

    try:
        with pytest.raises(AirGapSubstrateRefusedError) as exc_info:
            await node_runner._sandbox_agent_impl({"_org_id": str(_ORG)}, config=config)
    finally:
        node_runner._conformance_ctx_cv.set(None)

    assert "e2b" in str(exc_info.value)
    provision.assert_not_awaited()
