"""Sandbox-agent dispatch cluster moved from :mod:`node_runner` FAR-3163).

Moved verbatim out of :mod:`node_runner` (slice 9 cut 3): the sandbox
dispatch orchestration helpers - dispatch-route resolution, the fenced
dispatch-marker acquire, per-agent runner-binding resolution, host-side
managed workspace-input resolution, dispatch metadata construction (egress
resolution plus attribution) and the ordered prepare-dispatch shell - together
with the coupled binding-resolution timeout/error/constant helpers and the
legacy workspace-metadata label constants they use.

No behaviour change: dispatch-route resolution, fenced dispatch acquire
ordering/fencing semantics, runner-binding resolution and secret handling,
managed workspace-input resolution, dispatch metadata construction and
prepare-dispatch behaviour are verbatim the code that lived in
:mod:`node_runner` and must stay that way.

Dependency direction: this module imports only ``farna.core`` boundaries and
sibling modules (including :mod:`sandbox_agent.execution`) and never from
:mod:`node_runner` - that would reintroduce the cycle this extraction exists
to remove. ``node_runner`` re-imports and re-exports every name here, so its
intra-module references and the test monkeypatch strings that target
``...node_runner.<name>`` keep resolving for call sites that stay in
``node_runner``.
"""

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import replace as _dc_replace
from typing import Any, cast

from farna.core.pipeline_engine.error_codes import _CODE_SANDBOX_WORKSPACE_INPUTS_DISABLED
from farna.core.pipeline_engine.node_inflight import SupersededNodeError
from farna.core.pipeline_engine.node_runner_common import (
    _log,
    _parse_uuid_opt,
    _runner_binding_env_profile_id,
    get_conformance_ctx,
)
from farna.core.pipeline_engine.node_sandbox_commands import (
    _MAX_ERROR_MSG,
    _exec_acquire_dispatch_marker,
    _SandboxExecContext,
    validate_runner_binding_targets,
)
from farna.core.pipeline_engine.sandbox_agent.execution import _SandboxDispatchState
from farna.core.pipeline_engine.sandbox_errors import SandboxNodeFailedError, SandboxTierRefusedError
from farna.core.workspace_labels import EGRESS_POSTURE, NODE_ID, ORG_ID, RUN_ID, stamp
from farna.db.rls import set_rls_org
from farna.util.uuid import coerce_uuid as _coerce_optional_uuid

# FAR-2693: the pre-rename workspace-metadata keys. Stamped alongside the
# current keys and read as a fallback, so a workspace created before the
# dual-write release is still attributed and reclaimable; remove once no live
# workspace can predate it (see farna.core.workspace_labels).
_LEGACY_RUN_ID_LABEL = "modulo.run.id"
_LEGACY_ORG_ID_LABEL = "modulo.org.id"
_LEGACY_NODE_ID_LABEL = "modulo.node.id"
_LEGACY_EGRESS_POSTURE_LABEL = "modulo.egress.posture"


class SandboxBindingResolutionError(SandboxNodeFailedError):
    """Provision-time per-agent runner-binding resolution failed FAR-592 D6).

    A bound model backend vanished, decrypted unsuccessfully, or no longer
    carries the bound source field. RETRYABLE config error: the run fails with
    the ``sandbox.binding_resolution`` code — the D6 rollback trigger reads
    that code's rate — so a re-dispatch re-resolves the (possibly reconfigured)
    binding. The sandbox was NEVER created and the script PROCESS was NEVER
    started, so re-dispatch is safe.
    """

    error_code: str = "sandbox.binding_resolution"


# FAR-766 module-level fallback. The runtime value is read at call time from
# settings so tests can patch it without a full settings round-trip; a settings
# read/parse failure falls back to this default (fail-open in the FAILED-
# direction of a too-tight bound, never an unbounded provisioning hang).
_SANDBOX_BINDING_RESOLVE_TIMEOUT_DEFAULT_S = 30.0


def _sandbox_binding_resolve_timeout() -> float:
    """FAR-766: bound for ``resolve_agent_bindings`` at provision time (seconds).

    Previously unbounded — a hard secrets-backend / DB stall also rode to the
    node timeout. A timeout classifies as a retryable binding resolution
    failure (never the terminal ``harness.unknown`` path).
    """
    try:
        from farna.settings import get_settings

        return float(get_settings().sandbox_binding_resolve_timeout_seconds)
    except Exception:
        return _SANDBOX_BINDING_RESOLVE_TIMEOUT_DEFAULT_S


async def _resolve_sandbox_dispatch_route_for_run(state: dict[str, Any], session_factory: Any) -> Any:  # NOSONAR S3776 - one dispatch-route resolution step; frozen and live arms are one documented contract
    """FAR-1598: the production seam from the run's conformance ctx to dispatch.

    Route resolution needs TWO values the executor froze from the snapshot
    into the conformance ctx: the bound ``environment_profile_id`` (slot 2,
    the FAR-1558 snapshot copy) and the ``pipeline_id`` (slot 3) that the
    FAR-1598 team-scope backstop resolves the pipeline's effective owner team
    from. Reading both here — the seam ``_sandbox_agent_impl`` itself calls —
    is what makes the dispatch chain testable end-to-end without re-wiring
    the ctx read in the test.

    Absent/short ctx (direct dispatch, unit tests) yields ``None`` for both:
    no bound profile resolves the default route, and a bound team-private
    profile with no pipeline id fails CLOSED at the backstop (owner team
    unknown) rather than dispatching unjudged.

    Before any route is resolved the frozen execution-environment slot's pinned
    capabilities are checked against the required set regardless of whether a
    profile is bound (a profile-less snapshot pins the default provider
    adapter), so a snapshot missing a required capability raises
    :class:`SandboxCapabilityRefusedError` before any provider is selected or
    workspace/job is created.
    """
    from farna.binding_snapshot import (
        ensure_run_binding_snapshot,
        frozen_environment_profile,
        get_run_binding_snapshot,
        get_run_binding_snapshot_run_id,
        set_run_binding_snapshot,
        snapshot_by_slot,
    )
    from farna.core.bundled_runner.runner_dispatch import (
        SandboxCapabilityRefusedError,
        SandboxDispatchUnboundError,
        resolve_sandbox_dispatch_route,
    )
    from farna.execution_environment_capabilities import missing_required_capabilities

    ctx = get_conformance_ctx()
    environment_profile_id = ctx[2] if ctx is not None and len(ctx) > 2 else None
    pipeline_id = ctx[3] if ctx is not None and len(ctx) > 3 else None
    ctx_org_id = ctx[1] if ctx is not None and len(ctx) > 1 else None
    run_id_raw = ctx[6] if ctx is not None and len(ctx) > 6 else None
    run_scoped = run_id_raw is not None
    run_uuid = _coerce_optional_uuid(run_id_raw) if run_scoped else None
    org_id_raw = state.get("_org_id") if state.get("_org_id") is not None else ctx_org_id
    org_uuid = _coerce_optional_uuid(org_id_raw)
    snapshots = get_run_binding_snapshot()
    snapshot_run_id = get_run_binding_snapshot_run_id()
    if snapshots is not None and run_scoped and snapshot_run_id is not None and snapshot_run_id != run_uuid:
        snapshots = None
    if snapshots is None and run_scoped:
        if run_uuid is None or org_uuid is None or session_factory is None:
            raise SandboxDispatchUnboundError("Run binding snapshot could not be resolved for this run; refusing live dispatch without the frozen binding.")
        snapshots = await ensure_run_binding_snapshot(session_factory, org_id=org_uuid, run_id=run_uuid)
        if snapshots is None:
            raise SandboxDispatchUnboundError("Run binding snapshot could not be loaded or minted for this run; refusing live dispatch without the frozen binding.")
        set_run_binding_snapshot(snapshots, run_id=run_uuid)
    if snapshots is not None:
        slot = snapshot_by_slot(snapshots).get("execution_environment")
        if slot is None:
            raise SandboxDispatchUnboundError("Run binding snapshot is missing the execution_environment slot; refusing to dispatch without the frozen binding.")
        frozen_profile = frozen_environment_profile(slot)
        missing_required = missing_required_capabilities(slot.resolved_capabilities)
        if missing_required:
            raise SandboxCapabilityRefusedError(
                adapter_identity=slot.adapter_identifier,
                missing_capabilities=missing_required,
            )
        return await resolve_sandbox_dispatch_route(
            session_factory,
            org_id_raw,
            environment_profile_id,
            pipeline_id=pipeline_id,
            frozen_profile=frozen_profile,
        )
    return await resolve_sandbox_dispatch_route(
        session_factory,
        org_id_raw,
        environment_profile_id,
        pipeline_id=pipeline_id,
    )


async def _sandbox_fenced_dispatch_acquire(
    _exec_ctx: _SandboxExecContext,
    *,
    node_id: str,
    run_id: str,
) -> tuple[_SandboxExecContext, str]:
    """Phase A: DB-atomic dispatch-marker acquire, then re-bind the exec context.

    Extracted from ``_sandbox_prepare_dispatch`` FAR-310 hardening wave 4).
    The pre-D8 script-only racy check-then-act capacity pre-gate is REPLACED by
    this atomic gate — one transaction reserves the slot for EVERY sandbox_agent
    dispatch (any sandbox_mode, any provider tier) before provisioning. Exactly
    ONE executor wins the dispatch slot; a superseded claim / non-running run is
    refused BEFORE any sandbox is created. Fail-open when no session factory or
    no claim lease is available (the heartbeat claim fence remains the primary
    guard).
    """
    attempt_key = await _exec_acquire_dispatch_marker(_exec_ctx)
    if attempt_key is None:
        _log.warning(
            "sandbox_agent.dispatch_marker_denied",
            extra={"node_id": node_id, "run_id": run_id},
        )
        raise SupersededNodeError("E2B dispatch marker denied — run superseded or not running; sandbox not created")
    # The acquire produced the attempt key, so re-bind the exec context — the
    # marker-rewrite and script-lease helpers carry it, exactly as the former
    # nested helpers read the late-bound local.
    return _dc_replace(_exec_ctx, attempt_key=attempt_key), attempt_key


async def _sandbox_resolve_runner_bindings(  # NOSONAR S3776 - one runner-binding resolution step; frozen snapshot and live arms are one documented contract
    *,
    agent_id: uuid.UUID | None,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
) -> dict[str, str]:
    """Phase B: per-agent runner bindings, resolved BEFORE ``create``.

    Extracted from ``_sandbox_prepare_dispatch`` FAR-310 hardening wave 4).
    FAR-592 (D6): resolution happens at PROVISION time so a resolution failure
    (or a Local tier refusal) leaves the sandbox NEVER created and the script
    PROCESS never started: both error classes stay pre-claim/re-dispatch safe.
    A fresh short-lived hub per dispatch resolves ONLY the referenced backends
    and is explicitly disposed inside ``resolve_agent_bindings``. Resolved
    bindings are provider credentials retained host-side on the egress broker
    and never merged into the job container environment (see
    ``_build_sandbox_envs``).
    """
    from farna.binding_snapshot import (
        ensure_run_binding_snapshot,
        get_run_binding_snapshot,
        get_run_binding_snapshot_run_id,
        set_run_binding_snapshot,
    )
    from farna.core.model_backend_hub import AirGapModelBackendRefusedError
    from farna.core.runner_bindings import (
        AgentBindingResolutionError,
        LocalProviderBindingsRefusedError,
        resolve_agent_bindings,
    )

    _runner_bindings: dict[str, str] = {}
    if agent_id is None:
        return _runner_bindings
    try:
        frozen_bindings_snapshot = get_run_binding_snapshot()
        snapshot_run_id = get_run_binding_snapshot_run_id()
        current_run_id = _parse_uuid_opt(run_id)
        org_uuid = _parse_uuid_opt(org_id)
        snapshot_mismatch = False
        if frozen_bindings_snapshot is not None and snapshot_run_id is not None and current_run_id is not None and snapshot_run_id != current_run_id:
            frozen_bindings_snapshot = None
            snapshot_mismatch = True
        ctx = get_conformance_ctx()
        run_scoped = ctx is not None and len(ctx) > 6 and ctx[6] is not None
        if frozen_bindings_snapshot is None and run_scoped and current_run_id is not None and org_uuid is not None and session_factory is not None:
            frozen_bindings_snapshot = await ensure_run_binding_snapshot(cast("Any", session_factory), org_id=org_uuid, run_id=current_run_id)
            if frozen_bindings_snapshot is not None:
                set_run_binding_snapshot(frozen_bindings_snapshot, run_id=current_run_id)
            else:
                snapshot_mismatch = True
        elif frozen_bindings_snapshot is None and run_scoped:
            snapshot_mismatch = True
        if frozen_bindings_snapshot is None and snapshot_mismatch:
            raise AgentBindingResolutionError("Run binding snapshot could not be resolved for this run; refusing live runner-binding dispatch.")
        _runner_bindings = await asyncio.wait_for(
            resolve_agent_bindings(
                session_factory=session_factory,
                org_id=org_id,
                agent_id=agent_id,
                environment_profile_id=_runner_binding_env_profile_id(),
                run_id=run_id,
                node_id=node_id,
                frozen_snapshot=frozen_bindings_snapshot,
            ),
            # FAR-766: bound the previously-unbounded pre-claim secrets
            # backend / DB read. A hard stall here also used to ride the
            # slow nodeless sweep — a timeout is a retryable binding
            # resolution failure (never terminal harness.unknown).
            timeout=_sandbox_binding_resolve_timeout(),
        )
    except TimeoutError:
        _log.warning(
            "sandbox_agent.bindings_resolution_timed_out",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "timeout_seconds": _sandbox_binding_resolve_timeout(),
            },
        )
        raise SandboxBindingResolutionError(f"Runner binding resolution timed out after {_sandbox_binding_resolve_timeout()}s for node '{node_id}'") from None
    except LocalProviderBindingsRefusedError as exc:
        _log.warning(
            "sandbox_agent.bindings_local_refused",
            extra={"run_id": run_id, "node_id": node_id},
        )
        # The typed refusal carries the remediation copy (opt-in flag
        # / tier alternatives) — surface it, never drop it.
        raise SandboxTierRefusedError(f"Local provider tier refused runner bindings for node '{node_id}': {str(exc)[:_MAX_ERROR_MSG]}") from exc
    except AgentBindingResolutionError as exc:
        _log.warning(
            "sandbox_agent.bindings_resolution_failed",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "exc_msg": str(exc)[:_MAX_ERROR_MSG],
            },
        )
        raise SandboxBindingResolutionError(f"Runner binding resolution failed for node '{node_id}': {str(exc)[:_MAX_ERROR_MSG]}") from exc
    except AirGapModelBackendRefusedError:
        # FAR-2978: a bound model backend outside the perimeter is a
        # DETERMINISTIC config refusal, not a retryable secrets/resolution
        # failure. Re-raise the typed error untouched so the node fails with
        # ``error_type=AirGapModelBackendRefusedError`` (which the taxonomy maps
        # to ``model.air_gap_refused``) rather than being wrapped as the
        # RETRYABLE ``sandbox.binding_resolution`` — mirroring the connector/SSE
        # air-gap refusals. The sandbox is never created.
        _log.warning(
            "sandbox_agent.bindings_air_gap_refused",
            extra={"run_id": run_id, "node_id": node_id},
        )
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # FAR-592 (D6 F12): a SECRETS-BACKEND hard failure (DB down,
        # fernet misconfig, unexpected exception shape) must NOT fall
        # through to the generic ``harness.unknown`` classification —
        # the pre-claim bindings block is re-dispatch safe, so
        # non-timeout secrets failures classify as the RETRYABLE
        # ``sandbox.binding_resolution`` code the D6 rollback trigger
        # reads.
        _log.warning(
            "sandbox_agent.bindings_resolution_failed",
            extra={"run_id": run_id, "node_id": node_id, "exc_type": type(exc).__name__},
        )
        raise SandboxBindingResolutionError(f"Runner binding resolution failed for node '{node_id}': {str(exc)[:_MAX_ERROR_MSG]}") from exc
    return _runner_bindings


async def _sandbox_resolve_managed_workspace_inputs(
    workspace_inputs: list[dict[str, Any]],
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
) -> list[Any]:
    """Phase C: resolve managed workspace-input refs → SHA HOST-SIDE.

    Extracted from ``_sandbox_prepare_dispatch`` FAR-310 hardening wave 4).
    FAR-800: resolution happens BEFORE any sandbox is created — a resolution
    failure (ref not found, transient network error) must NEVER create a
    sandbox. FAR-802: killswitch — when MWI is disabled (default), refuse to
    provision inputs with a clear error code so the run is never silently
    pretending inputs were provisioned. The resolved inputs' audit record is
    persisted best-effort FAR-801).
    """
    _resolved_workspace_inputs: list[Any] = []
    if not workspace_inputs:
        return _resolved_workspace_inputs
    from farna.core.pipeline_engine.workspace_input_orchestration import (
        ProvisioningError as WorkspaceProvisioningError,
    )
    from farna.settings import get_settings as _get_mwi_settings

    if not _get_mwi_settings().workspace_inputs_enabled:
        raise WorkspaceProvisioningError(
            "Managed workspace inputs are disabled (FARNA_CONTROL_WORKSPACE_INPUTS_ENABLED is not set or false)",
            error_code=_CODE_SANDBOX_WORKSPACE_INPUTS_DISABLED,
            retryable=False,
        )
    from farna.core.pipeline_engine.workspace_input_orchestration import (
        resolve_managed_inputs_host_side,
    )

    # Wire a real (pinned-transport) httpx client so the least-privilege
    # read-only credential assertion is ACTIVE in production (the assertion
    # probes https://api.github.com/user; without a client it is unreachable
    # and the advertised guarantee silently no-ops). The client is built
    # through the SSRF egress factory so the resolved address is pinned onto
    # the connection (no DNS-rebinding window).
    from farna.core.ssrf import pinned_async_client_sync

    _http_client = pinned_async_client_sync("https://api.github.com", timeout=10.0)
    try:
        _resolved_workspace_inputs = await resolve_managed_inputs_host_side(
            workspace_inputs,
            org_id=org_id,
            session_factory=session_factory,
            http_client=_http_client,
        )
    except WorkspaceProvisioningError as exc:
        _log.warning(
            "workspace_input.resolution_failed",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "error_code": exc.error_code,
                "retryable": exc.retryable,
                "detail": str(exc)[:_MAX_ERROR_MSG],
            },
        )
        raise SandboxNodeFailedError(
            f"Workspace input resolution failed: {str(exc)[:_MAX_ERROR_MSG]}",
            node_id=node_id,
        ) from exc
    finally:
        await _http_client.aclose()

    # FAR-801: persist the resolved inputs audit record (best-effort).
    if _resolved_workspace_inputs and session_factory is not None and run_id and org_id:
        try:
            import uuid as _uuid

            from farna.core.pipeline_engine.workspace_input_audit import (
                WorkspaceInputAuditRecord,
                record_resolved_inputs,
                redact_url,
            )
            from farna.core.pipeline_engine.workspace_input_orchestration import (
                _extract_host_from_url,
            )
            from farna.db.models.run_node_outputs import FINAL_ATTEMPT_KEY

            # Map each resolved input back to its requested ref (kind/value)
            # for auditability — the audit record should carry the real
            # movable ref that was resolved, not empty strings.
            _ref_by_dest = {(wi.get("dest")): (wi.get("ref") or {}) for wi in (workspace_inputs or [])}

            _audit_records = [
                WorkspaceInputAuditRecord(
                    input_name=inp.dest,
                    connector_instance_id=getattr(inp, "connector_instance_id", None),
                    host=_extract_host_from_url(inp.url) if hasattr(inp, "url") else "",
                    url_redacted=redact_url(inp.url) if hasattr(inp, "url") else "",
                    requested_ref_kind=(_ref_by_dest.get(inp.dest) or {}).get("kind", "branch"),
                    requested_ref_value=(_ref_by_dest.get(inp.dest) or {}).get("value", ""),
                    resolved_sha=inp.resolved_sha,
                    final_sha=None,
                    drift_detected=False,
                    dest=inp.dest,
                    status="resolved",
                )
                for inp in _resolved_workspace_inputs
            ]
            _run_uuid = _uuid.UUID(run_id)
            _org_uuid = _uuid.UUID(org_id)
            async with session_factory() as _audit_session, _audit_session.begin():
                # FAR-801/RBAC: run_node_outputs + runs are RLS FORCE, so
                # the audit write must run with the tenant context set or
                # Postgres raises 42501 (swallowed by the best-effort
                # except) and the row never persists.
                await set_rls_org(_audit_session, _org_uuid)
                await record_resolved_inputs(
                    _audit_session,
                    run_id=_run_uuid,
                    organisation_id=_org_uuid,
                    node_id=node_id,
                    attempt_key=FINAL_ATTEMPT_KEY,
                    records=_audit_records,
                    status="resolved",
                )
        except Exception:
            _log.exception(
                "workspace_input.audit_record_failed",
                extra={"run_id": run_id, "node_id": node_id},
            )
    return _resolved_workspace_inputs


def _sandbox_build_dispatch_metadata(
    *,
    resource_limits: dict[str, Any] | None,
    egress_policy: str | None,
    egress_allowlist: list[dict[str, Any]] | None,
    _profile_net_policy: str | None,
    _resolved_provider: str,
    node_id: str,
    run_id: str,
    org_id: str,
) -> tuple[dict[str, str], Any]:
    """Phase D/E: egress resolution, attribution metadata and the spec's inputs.

    Extracted from ``_sandbox_prepare_dispatch`` FAR-310 hardening wave 4).
    Returns the metadata dict (a FRESH dict, as the pre-split body built — the
    caller publishes it back by reference because the OTel/reporting path reads
    it) and the typed egress resolution the provision/policy phases consume.
    """
    # FAR-296 Phase 3/3b-3: egress control + resource limits. deny_all
    # and selected map to allow_internet_access=False; resource_limits
    # and the selected-mode host:port allowlist are carried as sandbox
    # metadata (e2b tags) so a server-side template/config can enforce
    # them (the e2b SDK has no native allowlist / cap enforcement).
    _metadata: dict[str, str] = {}
    if resource_limits:
        _metadata["resource_limits"] = json.dumps(resource_limits)
    # FAR-1085: use canonical egress resolution instead of ad-hoc mapping.
    # The route threads the profile's network_policy (resolved above) so
    # the canonical resolver can apply the node→profile→provider-default
    # precedence chain. FAR-1051: the TIER is the resolved provider type
    # ("e2b" on the legacy route — unchanged; "kubernetes" for a
    # Kubernetes-bound profile), so a tier that cannot enforce the policy
    # (e.g. deny_all/selected on Kubernetes, where bounded egress is the
    # customer's NetworkPolicy) refuses here by name instead of
    # certifying an enforcement the provider never performs.
    from farna.core.pipeline_engine.egress import resolve_egress

    _egress_tier = _resolved_provider
    _egress_resolved = resolve_egress(
        node_egress_policy=egress_policy,
        node_egress_allowlist=egress_allowlist,
        profile_network_policy=_profile_net_policy,
        tier=_egress_tier,
    )
    if _egress_resolved.refusal is not None:
        raise SandboxTierRefusedError(f"Node '{node_id}' egress refused on {_egress_tier} tier: {_egress_resolved.refusal}")
    # FAR-1690: record the TYPED egress posture (never a boolean) on the
    # workspace, riding the same provider-neutral workspace_metadata carrier
    # as the allowlist below. Full rationale lives on EgressPosture in
    # core/pipeline_engine/egress.py and the mirrored comment in
    # runner_dispatch._workspace_spec_for_dispatch; kept as a pointer here so
    # the two dispatch sites cannot drift. FAR-2693 dual-write: the current
    # and legacy key carry the same value.
    stamp(_metadata, EGRESS_POSTURE, _LEGACY_EGRESS_POSTURE_LABEL, _egress_resolved.posture.value)
    if _egress_resolved.policy == "selected" and _egress_resolved.allowlist:
        _metadata["egress_allowlist"] = json.dumps(_egress_resolved.allowlist)
    # FAR-1051 (qa-iterate): run/org/node attribution rides the spec's
    # workspace_metadata — the SAME provider-neutral keys the Docker
    # route stamps in ``runner_dispatch._workspace_spec_for_dispatch``.
    # Without them the Kubernetes workspace pod carries no run-id
    # LABEL, and the workspace-orphan reconciler deliberately skips pods
    # without one (no run to cross-reference), so a pod that outlives its
    # dispatch could never be reclaimed. Empty identity values are dropped
    # (parity with that mapper's ``if value`` filter) rather than stamped as
    # "". FAR-2693 dual-write: the current and legacy key each carry the
    # same value.
    for _new_key, _legacy_key, _attribution_value in (
        (RUN_ID, _LEGACY_RUN_ID_LABEL, run_id),
        (ORG_ID, _LEGACY_ORG_ID_LABEL, org_id),
        (NODE_ID, _LEGACY_NODE_ID_LABEL, node_id),
    ):
        if _attribution_value:
            stamp(_metadata, _new_key, _legacy_key, str(_attribution_value))
    return _metadata, _egress_resolved


async def _sandbox_prepare_dispatch(
    _state: _SandboxDispatchState,
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    agent_id: uuid.UUID | None,
    session_factory: Callable[..., Any] | None,
    workspace_inputs: list[dict[str, Any]],
    resource_limits: dict[str, Any] | None,
    egress_policy: str | None,
    egress_allowlist: list[dict[str, Any]] | None,
    _profile_net_policy: str | None,
    _resolved_provider: str,
    sandbox_mode: str,
) -> None:
    """Phases A-E: fenced dispatch acquire, runner bindings, managed workspace
    inputs, egress resolution and the attribution metadata.

    Extracted from ``_sandbox_agent_impl`` FAR-310 hardening wave 2); every
    branch, log line, raise type and ordering is unchanged. Wave 4 moved each
    phase into its own helper (``_sandbox_fenced_dispatch_acquire``,
    ``_sandbox_resolve_runner_bindings``,
    ``_sandbox_resolve_managed_workspace_inputs``,
    ``_sandbox_build_dispatch_metadata``) leaving this function as the ordered
    shell. Results land on ``_state`` even when a later phase of this function
    raises, so the caller's recovery handlers see exactly what the former
    in-body locals held.
    """
    _exec_ctx = _state.exec_ctx
    attempt_key: str | None = _state.attempt_key
    dispatch_marker_set: bool = _state.dispatch_marker_set
    _runner_bindings: dict[str, str] = _state.runner_bindings
    _resolved_workspace_inputs: list[Any] = _state.resolved_workspace_inputs
    _metadata: dict[str, str] = _state.metadata
    _egress_resolved: Any = _state.egress_resolved
    try:
        # Phase A: fenced dispatch acquire (the D8 atomic gate — see the helper).
        _exec_ctx, attempt_key = await _sandbox_fenced_dispatch_acquire(
            _exec_ctx,
            node_id=node_id,
            run_id=run_id,
        )
        dispatch_marker_set = True

        # Phase B: per-agent runner bindings (pre-claim safe — see the helper).
        _runner_bindings = await _sandbox_resolve_runner_bindings(
            agent_id=agent_id,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
        )
        validate_runner_binding_targets(
            sandbox_mode=sandbox_mode,
            runner_bindings=_runner_bindings,
        )

        # Phase C: managed workspace inputs, resolved host-side (see the helper).
        _resolved_workspace_inputs = await _sandbox_resolve_managed_workspace_inputs(
            workspace_inputs,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
        )

        # Phase D/E: egress resolution + attribution metadata (see the helper).
        _metadata, _egress_resolved = _sandbox_build_dispatch_metadata(
            resource_limits=resource_limits,
            egress_policy=egress_policy,
            egress_allowlist=egress_allowlist,
            _profile_net_policy=_profile_net_policy,
            _resolved_provider=_resolved_provider,
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
        )
    finally:
        _state.exec_ctx = _exec_ctx
        _state.attempt_key = attempt_key
        _state.dispatch_marker_set = dispatch_marker_set
        _state.runner_bindings = _runner_bindings
        _state.resolved_workspace_inputs = _resolved_workspace_inputs
        _state.metadata = _metadata
        _state.egress_resolved = _egress_resolved
