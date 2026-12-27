"""Sandbox-agent provisioning/materialisation cluster moved from :mod:`node_runner` FAR-3163).

Moved verbatim out of :mod:`node_runner` (slice 9 cut 2): the sandbox
provisioning and materialisation helpers (workspace create with rate-limit
backoff + provisioning watchdog, context-file upload, advisory schema-contract
write, prompt/input write, in-sandbox managed-input provisioning and env-var
resolution), together with the provisioning-only timeout/error/constant helpers
and the small coupled helpers they call.

No behaviour change: workspace creation and rate-limit backoff, context-file
upload escaping, schema-contract write, prompt/input write ordering, env-var
precedence and unresolved-secret omission, and materialisation ordering are
verbatim the code that lived in :mod:`node_runner` and must stay that way.

Dependency direction: this module imports only ``farna.core`` boundaries and
sibling modules (including :mod:`sandbox_agent.execution`) and never from
:mod:`node_runner` - that would reintroduce the cycle this extraction exists
to remove. ``node_runner`` re-imports and re-exports every name here, so its
intra-module references and the test monkeypatch strings that target
``...node_runner.<name>`` keep resolving for call sites that stay in
``node_runner``.
"""

import asyncio
import base64
import json
import typing
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from farna.core.egress_broker import (
    assert_no_provider_credentials_in_container,
    collect_provider_secret_values,
    decode_context_files_for_inspection,
)
from farna.core.guardrails.loop_intercept import LoopInterceptConfig
from farna.core.pipeline_engine import node_provider_seams as _provider_seams
from farna.core.pipeline_engine.node_runner_common import (
    _log,
    _parse_uuid_opt,
    _runner_binding_env_profile_id,
    get_conformance_ctx,
)
from farna.core.pipeline_engine.node_sandbox_commands import (
    _MAX_ERROR_MSG,
    _emit_script_span_event,
    _exec_store_dispatch_marker_sandbox,
    _SandboxExecContext,
    resolve_env_var_refs,
)
from farna.core.pipeline_engine.sandbox_agent.execution import (
    _SANDBOX_IO_TIMEOUT,
    _SandboxDispatchState,
    _SandboxMaterialisation,
)
from farna.core.pipeline_engine.sandbox_errors import SandboxNodeFailedError
from farna.core.schema_registry.contract import write_schema_contract
from farna.core.schema_registry.rendering import SchemaProfile
from farna.core.secret_use import audit_secret_resolution

# FAR-296 Phase 4a: E2B concurrent-sandbox rate-limit (429 / resource exhausted)
# retry. ``AsyncSandbox.create`` can be rate-limited by the E2B provisioner; a
# 429 is TRANSIENT. Retry with exponential backoff, bounded by the create-timeout
# window and the node timeout. Exhausting the retries fails RETRYABLY
# (sandbox.rate_limited) — never the permanent ``harness.unknown`` fallback.
_SANDBOX_RATE_LIMIT_MAX_RETRIES = 3
_SANDBOX_RATE_LIMIT_BASE_BACKOFF_S = 5


# FAR-487: the E2B sandbox LIFETIME must outlast the runner's command timeout.
# Both used to be set from the same ``sandbox_timeout`` value, so the platform
# killed the sandbox (``endAt``) at the same instant the runner's command
# timeout fired. In that race the SDK's command event stream closes first and
# ``handle.wait()`` resolves a zero-exit CommandResult (no exit event ever
# arrives — the process died with the sandbox), so the runner took the
# "completed, exit 0" path and then tried to read /home/user/output.json from
# a DEAD sandbox: the read raised, ``output_json`` stayed None, and the node
# failed as "Sandbox agent produced no parseable output.json (exit code 0)" —
# 15+ production PR-Reviewer runs on 2026-08-29. The grace window makes the
# runner's OWN timeout path (clean kill + correct stall/timeout
# classification) win the race deterministically.
# FAR-489: this MUST be an int. The E2B create API (Go) unmarshals
# ``NewSandbox.timeout`` into an int32 — a float payload ("360.0") is
# rejected with HTTP 400 and every sandbox create fails instantly. The
# int() cast at the create call site is the load-bearing guard; keep both.
_SANDBOX_LIFETIME_GRACE_S = 120


# FAR-766 module-level fallback. The runtime value is read at call time from
# settings so tests can patch it without a full settings round-trip; a settings
# read/parse failure falls back to this default (fail-open in the FAILED-
# direction of a too-tight bound, never an unbounded provisioning hang).
_SANDBOX_PROVISIONING_TIMEOUT_DEFAULT_S = 90.0


class SandboxQueueTimeoutError(SandboxNodeFailedError):
    """E2B rate-limit retry budget exhausted — sandbox queue timed out FAR-296 Phase 4b).

    Raised when ``AsyncSandbox.create`` exhausts the bounded retry/backoff loop
    FAR-296 Phase 4a). The sandbox was NEVER created and the script PROCESS was
    NEVER started, so this is a PRE-CLAIM failure — retryable. Maps to the
    distinct ``sandbox.queue_timeout`` code via the executor's LEGACY_ALIASES,
    separate from the single-event ``sandbox.rate_limited`` code.
    """

    error_code: str = "sandbox.queue_timeout"


def _sandbox_provisioning_timeout() -> float:
    """FAR-766: the pre-sandbox-create provisioning watchdog bound (seconds).

    Bound the phase from the ``dispatching`` dispatch marker to a created
    sandbox so a stuck ``AsyncSandbox.create`` fails the node RETRYABLY within
    this window instead of riding the 35-min ``dispatcher_reconcile`` nodeless
    sweep. Read at call time (patchable); a settings error falls back to the
    safe default.
    """
    try:
        from farna.settings import get_settings

        return float(get_settings().sandbox_provisioning_timeout_seconds)
    except Exception:
        return _SANDBOX_PROVISIONING_TIMEOUT_DEFAULT_S


def _is_rate_limited_error(exc: BaseException) -> bool:
    """True when *exc* is (or wraps) a rate-limit failure FAR-1050 R4 T8).

    The provider's typed :class:`RateLimitedError` matches directly. The E2B
    provider's ``create_workspace`` wraps every SDK failure in a
    ``RuntimeError(... from exc)``, so the original ``RateLimitException``
    travels on ``__cause__`` — walked here so a REAL 429 still enters the
    existing backoff loop on the dispatch path instead of degrading to a
    terminal ``harness.unknown`` (retry classification does not move, ADR 040).
    """
    from farna.core.runtime_provider import RateLimitedError

    if isinstance(exc, RateLimitedError):
        return True
    # Matched by class NAME rather than ``isinstance`` against the SDK type:
    # node_runner is not a sanctioned ``e2b`` host (ADR 040 T2a conformance,
    # activated by FAR-1050 R6), so the SDK exception must not be imported
    # here. The E2B provider wraps every SDK failure in
    # ``RuntimeError(... from exc)``, so a real 429 travels on ``__cause__``.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if type(current).__name__ == "RateLimitException":
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


# FIX 4: canonical value set derived from SchemaProfile — single source of truth.
_VALID_SCHEMA_PROFILES = frozenset(typing.get_args(SchemaProfile))


def _provider_id_from_binding_snapshot(  # NOSONAR S3776 - snapshot-binding precedence chain; each branch is one documented fallback tier
    snapshots: Any,
    *,
    node_def: dict[str, Any] | None,
    agent_id: uuid.UUID | None,
) -> str | None:
    """Resolve the provider identifier from the run's frozen binding snapshot.

    Reads only the model_endpoint slot's frozen model-backend entries (and the
    frozen agent -> model_backend_id binding captured at mint). Never reads a
    live Agent/ModelBackend row, so a model backend changed after mint (for
    example while the run is paused) cannot alter the schema-contract provider.
    """
    from farna.binding_snapshot import frozen_model_backends, snapshot_by_slot

    by_slot = snapshot_by_slot(snapshots)
    frozen_backends = frozen_model_backends(by_slot.get("model_endpoint"))
    candidate_ids: list[str] = []
    if isinstance(node_def, dict):
        raw_backend_id = node_def.get("model_backend_id")
        if isinstance(raw_backend_id, str) and raw_backend_id.strip():
            candidate_ids.append(raw_backend_id.strip())
    if agent_id is not None:
        env_slot = by_slot.get("execution_environment")
        config = env_slot.binding_config if env_slot is not None and isinstance(env_slot.binding_config, dict) else {}
        entries = config.get("conformance_agents")
        if isinstance(entries, list):
            for entry in entries:
                if not isinstance(entry, dict) or str(entry.get("agent_id")) != str(agent_id):
                    continue
                backend_id = entry.get("model_backend_id")
                if isinstance(backend_id, str) and backend_id.strip():
                    candidate_ids.append(backend_id.strip())
    for backend_id in candidate_ids:
        entry = frozen_backends.get(backend_id)
        if entry is None:
            continue
        provider = entry.get("provider")
        if isinstance(provider, str) and provider.strip():
            return provider.strip().lower()
    return None


async def _resolve_provider_id_from_agent(  # NOSONAR S3776 - ordered live-provider resolution chain; each branch is a documented fallback tier
    session_factory: Any,
    agent_id: uuid.UUID | None,
    *,
    node_def: dict[str, Any] | None = None,
) -> str | None:
    """Resolve the schema-contract provider identifier for a node.

    When a run binding snapshot is active it is the ONLY source: the frozen
    model_endpoint slot (and frozen agent binding) supplies the provider, and
    no live Agent/ModelBackend row is read. The legacy live path below is only
    reachable outside a minted-run snapshot context (never for run dispatch).
    Returns ``None`` on absence/failure — never raises.
    """
    from farna.binding_snapshot import (
        ensure_run_binding_snapshot,
        get_run_binding_snapshot,
        get_run_binding_snapshot_run_id,
        set_run_binding_snapshot,
    )

    snapshots = get_run_binding_snapshot()
    ctx = get_conformance_ctx()
    run_uuid = _parse_uuid_opt(ctx[6]) if ctx is not None and len(ctx) > 6 else None
    if snapshots is not None:
        snapshot_run_id = get_run_binding_snapshot_run_id()
        if run_uuid is not None and snapshot_run_id is not None and snapshot_run_id != run_uuid:
            snapshots = None
        else:
            return _provider_id_from_binding_snapshot(snapshots, node_def=node_def, agent_id=agent_id)
    if run_uuid is not None:
        org_uuid = _parse_uuid_opt(ctx[1]) if ctx is not None and len(ctx) > 1 else None
        if org_uuid is not None and session_factory is not None:
            try:
                snapshots = await ensure_run_binding_snapshot(session_factory, org_id=org_uuid, run_id=run_uuid)
            except Exception:
                _log.warning(
                    "contract.snapshot_resolve_failed",
                    extra={"run_id": str(run_uuid), "agent_id": str(agent_id)},
                    exc_info=True,
                )
                return None
            if snapshots is None:
                _log.warning("contract.snapshot_unresolved", extra={"run_id": str(run_uuid), "agent_id": str(agent_id)})
                return None
            set_run_binding_snapshot(snapshots, run_id=run_uuid)
            return _provider_id_from_binding_snapshot(snapshots, node_def=node_def, agent_id=agent_id)
        _log.warning("contract.snapshot_unresolved", extra={"run_id": str(run_uuid), "agent_id": str(agent_id)})
        return None
    if session_factory is None or agent_id is None:
        return None
    try:
        from sqlalchemy import select

        from farna.db.models.agent import Agent
        from farna.db.models.model_backend import ModelBackend

        async with session_factory() as session, session.begin():
            agent = (await session.execute(select(Agent).where(Agent.id == agent_id))).scalar_one_or_none()
            if agent is None:
                return None
            mb_id = getattr(agent, "model_backend_id", None)
            if mb_id is None:
                return None
            mb = (await session.execute(select(ModelBackend).where(ModelBackend.id == mb_id))).scalar_one_or_none()
            if mb is None:
                return None
            provider = getattr(mb, "provider", None)
            if isinstance(provider, str) and provider:
                return provider.lower()
    except Exception:
        _log.debug("contract.provider_resolve_failed", extra={"agent_id": str(agent_id)}, exc_info=True)
    return None


def _resolve_schema_profile(node_def: dict[str, Any]) -> "SchemaProfile | None":
    """Resolve the effective ``schema_profile`` for a node.

    Resolution order FAR-900):
    1. **Node-level** ``schema_profile`` — embedded in the snapshot
       ``graph_json`` node dict (e.g. set by composite-engine expansion or
       a per-node override).
    2. **Agent-level default** — ``Agent.schema_profile`` embedded into the
       snapshot node dict by ``_apply_agent_fields`` (pipeline_snapshot.py).
       The node dict carries both values; node-level is already present via
       ``setdefault`` so it is never overwritten.
    3. ``None`` → the caller treats it as ``"verbatim"`` (identity).

    Returns ``None`` when no override is set (caller defaults to verbatim).
    """
    profile = node_def.get("schema_profile")
    if profile in _VALID_SCHEMA_PROFILES:
        return profile  # validated against _VALID_SCHEMA_PROFILES
    return None


async def _read_org_vault_secret(
    session_factory: Callable[..., Any],
    org_uuid: uuid.UUID,
    secret_key: str,
    *,
    run_id: str | None = None,
    node_id: str | None = None,
) -> str | None:
    """Read one secret from the org vault under the org's RLS context.

    Returns ``None`` when the key is not in the vault or the read fails (the
    failure is logged, never raised) — the ref is then omitted from the
    sandbox env rather than failing the node. Every resolution attempt emits a
    value-free ``secret_resolved`` audit event carrying run/node/secret key name.
    """
    from farna.core.secrets_backend import create_secrets_backend
    from farna.db.rls import set_rls_execution_context, set_rls_org
    from farna.settings import get_settings

    async def _audit_missing() -> None:
        try:
            async with session_factory() as session, session.begin():
                await set_rls_org(session, org_uuid)
                await set_rls_execution_context(session)
                await audit_secret_resolution(
                    session,
                    org_id=org_uuid,
                    run_id=run_id,
                    node_id=node_id,
                    secret_key=secret_key,
                    outcome="missing",
                )
        except Exception:
            _log.warning(
                "env_var.secret_resolve_missing_audit_failed",
                extra={"secret_key": secret_key, "run_id": run_id, "node_id": node_id},
                exc_info=True,
            )

    try:
        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_uuid)
            await set_rls_execution_context(session)
            backend = create_secrets_backend(fernet_key=get_settings().fernet_key, session=session)
            value = await backend.get_secret(secret_key)
            await audit_secret_resolution(
                session,
                org_id=org_uuid,
                run_id=run_id,
                node_id=node_id,
                secret_key=secret_key,
                outcome="resolved" if value is not None else "missing",
            )
            return value
    except KeyError:
        await _audit_missing()
        return None  # not in vault -> return None
    except Exception:
        _log.exception("env_var.secret_resolve_error", extra={"secret_key": secret_key, "run_id": run_id, "node_id": node_id})
        await _audit_missing()
        return None


async def _sandbox_resolve_secret_ref(
    secret_key: str,
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str | None = None,
    node_id: str | None = None,
) -> str | None:
    """Resolve a ``{{ secrets.KEY }}`` reference to a string value.

    The org vault (per-org encrypted secrets table) is consulted first
    so pipelines resolve against the tenant's stored secrets and honour
    rotation on every run. Returns None if the key is not in the vault
    (does NOT fall back to the process environment to prevent secret
    exfiltration via pipeline references).

    FAR-480: the unresolvable-context paths (no session_factory, missing or
    invalid org_id) log a warning naming the secret key — they used to be
    silent, which made an unresolved ``{{ secrets.X }}`` env ref invisible in
    production until the sandbox failed on the missing credential.
    """
    if session_factory is None:
        _log.warning(
            "env_var.secret_ref_no_db_context: secret %r cannot be resolved from the org vault (no DB session factory on this execution path) — ref will be omitted from sandbox envs",
            secret_key,
        )
        return None
    org_uuid = _parse_uuid_opt(org_id)
    if org_uuid is None:
        _log.warning(
            "env_var.secret_ref_no_org_context: secret %r cannot be resolved from the org vault (run org_id is missing or invalid) — ref will be omitted from sandbox envs",
            secret_key,
        )
        return None
    return await _read_org_vault_secret(session_factory, org_uuid, secret_key, run_id=run_id, node_id=node_id)


@dataclass(frozen=True)
class _SandboxNodeConfig:
    """Immutable per-node configuration for a sandbox-agent dispatch.

    Groups the node_def-derived parameters that previously flowed into
    ``_sandbox_agent_impl`` as ~20 separate keyword arguments. Building this
    once at node-construction time (``make_sandbox_agent_fn``) gives the
    dispatch path a single cohesive config object and removes the excess
    argument surface. ``frozen=True`` keeps the config read-only for the
    duration of a dispatch — a node must never mutate its own configuration.
    """

    node_id: str
    node_def: dict[str, Any]
    sandbox_mode: str
    agent_command: str
    agent_prompt_template: str
    template_id: str
    egress_policy: str | None
    egress_allowlist: list[dict[str, Any]] | None
    resource_limits: dict[str, Any] | None
    read_only: bool
    git_credentials: str | None
    wallclock_budget_seconds: int | None
    output_schema_json: dict[str, Any] | None
    input_schema_json: dict[str, Any] | None
    sandbox_timeout: int
    stall_timeout_override: Any
    context_files: dict[str, str]
    enable_heartbeat: bool
    watch_log_path: str | None
    stdout_percentage_delta: float | None
    watch_globs: list[str]
    stdout_retention_mode: str
    stdout_max_bytes: int | None
    # FAR-811: pipeline-level default for sandbox stdout retention, threaded
    # from the pipeline model through graph compilation.  When the node did not
    # explicitly set stdout_retention_mode (raw key absent from node_def), the
    # pipeline default's mode/max_bytes are inherited before the org ceiling
    # clamp.  Node-explicit settings always win.
    pipeline_stdout_retention_config: dict[str, Any] | None
    delivery_sentinel: str | None
    # FAR-1273: explicit trigger for the FAR-1264 one-PR-per-run gh guard.
    # Distinct from delivery_sentinel FAR-228 idempotency only) — the guard
    # arms on THIS flag and nothing else.
    single_pr_per_run: bool
    loop_intercept_config: LoopInterceptConfig | None
    session_factory: Callable[..., Any] | None
    # FAR-800: managed workspace inputs.  List of input dicts from the node
    # definition (url, dest, ref, connector_instance_id).  Resolved host-side
    # before sandbox creation, provisioned inside the sandbox.
    workspace_inputs: list[dict[str, Any]]
    # FAR-899: schema validator mode for output validation.
    # Resolved at runtime from the effective-setting store via
    # resolve_schema_validator_mode(); the env var FARNA_CONTROL_SCHEMA_VALIDATOR_MODE
    # is a first-boot seed only.  Default: "lenient".
    schema_validator_mode: str = "lenient"
    # FAR-899: schema identifier and version for logging/repair.
    schema_id: str = "unknown"
    schema_version: int = 0


class _SandboxProvisioned(NamedTuple):
    """What workspace provisioning hands the materialisation steps (phase F)."""

    dispatch_provider: Any
    sandbox_id: str
    handle: Any


@dataclass(frozen=True)
class _SandboxCreateWorkspaceRequest:
    """The phase F provisioning inputs ``_sandbox_create_workspace`` consumes.

    Grouped into one immutable request so the helper takes the shared
    ``_exec_ctx`` plus this bundle instead of a long keyword-only parameter
    list (Sonar S107). Field names and order mirror the former parameters
    exactly and the call site builds it from the same locals, so every value
    passed is unchanged.
    """

    node_id: str
    run_id: str
    org_id: str
    template_id: str
    sandbox_mode: str
    sandbox_timeout: int
    resource_limits: dict[str, Any] | None
    _metadata: dict[str, str]
    _egress_resolved: Any
    _route_provider: Any
    _route_image_ref: str | None
    _resolved_provider: str
    _pending_workspace_selection: Any | None = None
    secret_values: tuple[str, ...] = ()


async def _sandbox_create_workspace(  # NOSONAR S3776 - one provisioning step; the nested rate-limit backoff + provisioning watchdog are a single documented retry contract
    _exec_ctx: _SandboxExecContext,
    request: _SandboxCreateWorkspaceRequest,
) -> _SandboxProvisioned:
    """Phase F: create the workspace, wrap its handle and stamp its id.

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). The nested ``try`` around ``create_workspace`` (rate-limit backoff
    and the provisioning watchdog) is preserved verbatim.

    FAR-296 Phase 4a: E2B concurrent-sandbox rate limits (429 / resource
    exhausted) are TRANSIENT. ``create_workspace`` is retried with exponential
    backoff, bounded by the create timeout window and the node timeout. A run
    that exhausts the retries fails RETRYABLY (``sandbox.rate_limited``) — it
    must NOT permanently fail as ``harness.unknown``. FAR-766: the dispatch
    marker is written ("dispatching") BEFORE ``create``; if create never
    returns the node would sit claimed-but-never-dispatched until the slow
    35-min ``dispatcher_reconcile`` nodeless sweep, so the provisioning await
    (create AND the backoff sleeps) is bounded and a bound breach fails
    RETRYABLY within the window.
    """
    from farna.core.pipeline_engine.egress import spec_egress_for_canonical
    from farna.core.runtime_provider import RuntimeProviderError, WorkspaceSpec

    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    template_id = request.template_id
    sandbox_mode = request.sandbox_mode
    sandbox_timeout = request.sandbox_timeout
    resource_limits = request.resource_limits
    _metadata = request._metadata
    _egress_resolved = request._egress_resolved
    _route_provider = request._route_provider
    _route_image_ref = request._route_image_ref
    _resolved_provider = request._resolved_provider
    secret_values = request.secret_values
    _rate_limit_attempt = 0
    _provision_timeout = _sandbox_provisioning_timeout()
    _dispatch_spec: WorkspaceSpec | None = None
    _dispatch_ref: str | None = None
    _dispatch_provider = _provider_seams._require_dispatch_provider(_route_provider) if _route_provider is not None else _provider_seams._require_dispatch_provider(await _provider_seams._build_dispatch_provider(_resolved_provider))
    # FAR-1050 R5: ``E2BRuntimeProvider.create_workspace`` now carries
    # ``spec.egress_policy`` into the SDK's ``allow_internet_access``
    # (deny_all/selected/none -> False; default/None -> True), and the
    # selected-mode allowlist rides the spec's ``workspace_metadata``
    # under the same key the legacy create stamps. A restrictive
    # policy is therefore ENFORCED at provision time on this path, so
    # the earlier "cannot express egress yet — refuse" stopgap is
    # gone. ``_egress_resolved.refusal`` above still fires for a
    # genuine tier refusal (e.g. an unrecognised policy).
    _dispatch_spec = WorkspaceSpec(
        environment_profile_id=_runner_binding_env_profile_id() or uuid.UUID(int=0),
        organisation_id=_parse_uuid_opt(org_id) or uuid.UUID(int=0),
        run_id=_parse_uuid_opt(run_id),
        # T2 parity with the legacy create kwargs: same template, same
        # strictly-greater-than-command lifetime FAR-487/FAR-489).
        # NOTE FAR-1051): on a kubernetes route ``_route_image_ref`` is the
        # kubernetes-bound profile's own ``image_ref`` when set (same source
        # the bundled-runner mapper, runner_dispatch.py, reads), so one
        # profile resolves one image on both arms. Only when the profile
        # declares no image_ref does the E2B-template ``template_id`` fall
        # through as the pod image — and a non-image template_id then fails
        # loudly at provision time (ImagePullBackOff ->
        # ProvisionTimeoutError). Non-kubernetes routes are unchanged.
        image_ref=_route_image_ref or template_id,
        timeout_seconds=int(sandbox_timeout + _SANDBOX_LIFETIME_GRACE_S),
        resource_limits=dict(resource_limits or {}),
        # One explicit allow/deny action for every provider: the canonical
        # resolution is mapped once through the shared helper into the
        # WorkspaceSpec dialect ("outbound" = ALLOW, "none" = DENY). The local
        # OS-sandboxed provider consumes this same value, so dispatch, /test,
        # and the sandbox_mode capability derivation can never disagree.
        egress_policy=spec_egress_for_canonical(_egress_resolved.policy),
        workspace_metadata=dict(_metadata),
        pending_workspace_selection=request._pending_workspace_selection,
        secret_values=tuple(secret_values),
        egress_broker_enabled=True,
    )
    try:
        while True:
            try:
                _dispatch_ref = await asyncio.wait_for(
                    _provider_seams._require_dispatch_provider(_dispatch_provider).create_workspace(_provider_seams._require_dispatch_spec(_dispatch_spec)),
                    timeout=min(sandbox_timeout, _provision_timeout),
                )
                break
            except Exception as _rle:
                # The provider's typed RateLimitedError AND the
                # RateLimitException the E2B provider wraps onto
                # ``__cause__`` (T8) both land here, so a real 429
                # still enters this backoff instead of degrading to a
                # terminal ``harness.unknown``.
                _rate_limited = _is_rate_limited_error(_rle)
                if not _rate_limited:
                    raise
                _rate_limit_attempt += 1
                if _rate_limit_attempt > _SANDBOX_RATE_LIMIT_MAX_RETRIES:
                    raise SandboxQueueTimeoutError(f"E2B rate-limited after {_rate_limit_attempt} attempts creating sandbox for node '{node_id}'") from None
                _backoff = _SANDBOX_RATE_LIMIT_BASE_BACKOFF_S * (2 ** (_rate_limit_attempt - 1))
                _log.warning(
                    "sandbox_agent.e2b_rate_limited_retrying",
                    extra={
                        "run_id": run_id,
                        "node_id": node_id,
                        "attempt": _rate_limit_attempt,
                        "backoff_seconds": _backoff,
                    },
                )
                _emit_script_span_event(
                    "script.rate_limited_retry",
                    {
                        "attempt": _rate_limit_attempt,
                        "backoff_seconds": _backoff,
                    },
                )
                await asyncio.wait_for(
                    asyncio.sleep(_backoff),
                    timeout=min(sandbox_timeout, _provision_timeout),
                )
    except TimeoutError:
        _log.warning(
            "sandbox_agent.provisioning_watchdog_fired",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "timeout_seconds": _provision_timeout,
                "state": "dispatching",
            },
        )
        raise SandboxQueueTimeoutError(f"Sandbox provisioning for node '{node_id}' exceeded {_provision_timeout}s bound (AsyncSandbox.create never returned — stuck dispatching; provider may be degraded)") from None
    if _dispatch_provider is None or _dispatch_ref is None or not _dispatch_ref:
        raise RuntimeProviderError("FAR-1050 dispatch lost its runtime provider after create")
    _sandbox_id = _dispatch_ref
    sandbox = _provider_seams._ProviderMediatedHandle(_dispatch_provider, _sandbox_id)
    _emit_script_span_event(
        "script.provisioned",
        {
            "sandbox_id": _sandbox_id,
            "template": template_id,
            "mode": sandbox_mode,
        },
    )
    # Persist the real sandbox id so the heartbeat-lost path
    # (run_executor_with_watchdog) can kill the sandbox by id.
    await _exec_store_dispatch_marker_sandbox(_sandbox_id, _exec_ctx)
    return _SandboxProvisioned(dispatch_provider=_dispatch_provider, sandbox_id=_sandbox_id, handle=sandbox)


async def _sandbox_upload_context_files(
    context_files: dict[str, str],
    *,
    sandbox_id: str,
    dispatch_provider: Any,
    _resolved_provider: str,
) -> None:
    """Phase G (part): upload the node's context files into the sandbox.

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). ``.b64`` entries are base64-decoded and written under the
    extension-stripped path, exactly as before.
    """
    for raw_path, raw_content in context_files.items():
        write_path = raw_path.removesuffix(".b64") if raw_path.endswith(".b64") else raw_path
        write_content = base64.b64decode(raw_content).decode() if raw_path.endswith(".b64") else raw_content
        await asyncio.wait_for(
            _provider_seams._write_file_via_provider(
                sandbox_id,
                write_path,
                write_content,
                provider_type=_resolved_provider,
                borrowed_provider=dispatch_provider,
            ),
            timeout=_SANDBOX_IO_TIMEOUT,
        )


async def _sandbox_write_schema_contract(  # NOSONAR S3776 - one advisory-contract write step; the upload/best-effort arms are a single documented FAR-901 seam
    *,
    node_id: str,
    node_def: dict[str, Any],
    config: _SandboxNodeConfig,
    sandbox_mode: str,
    sandbox_id: str,
    dispatch_provider: Any,
    _resolved_provider: str,
    session_factory: Callable[..., Any] | None,
    rendered_prompt: str,
) -> tuple[str, Any]:
    """Phase H: write the advisory schema contract files into the sandbox.

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). FAR-901: the contract is ADVISORY — Modulo validates
    independently; these files are inputs for the dispatched runtime's own
    tooling. Returns the (possibly schema-injection-extended) prompt and the
    resolved schema profile the caller must publish on ``_state``.
    """
    _sandbox_schema_dir = "/home/user/schemas"
    _node_schema_profile: SchemaProfile = _resolve_schema_profile(node_def) or "verbatim"
    # Resolve the provider_id from the node's agent → model backend.
    # Best-effort: the resolver returns None on absence/failure and never raises.
    _schema_provider_id = await _resolve_provider_id_from_agent(
        session_factory,
        _parse_uuid_opt(node_def.get("agent_id")),
        node_def=node_def,
    )
    # Write to a LOCAL temp dir, then upload to the sandbox.  The contract
    # writer is E2B-decoupled — it writes to a real filesystem Path.
    _contract_local_tmp: Path | None = None
    try:
        import tempfile

        _contract_local_tmp = Path(tempfile.mkdtemp(prefix="schema_contract_"))
        _contract_result = write_schema_contract(
            _contract_local_tmp,
            node_id=node_id,
            input_schema=config.input_schema_json,
            output_schema=config.output_schema_json,
            profile=_node_schema_profile,
            provider_id=_schema_provider_id,
        )
        if _contract_result.warnings:
            _log.warning(
                "contract.write_warnings",
                extra={"node_id": node_id, "warnings": _contract_result.warnings},
            )
        # Upload the schema files into the sandbox via the file API.
        if _contract_result.schema_files_written:
            _local_schema_dir = _contract_local_tmp / "schemas" / node_id
            if _local_schema_dir.is_dir():
                for _schema_file in _local_schema_dir.iterdir():
                    if _schema_file.is_file():
                        _file_content = _schema_file.read_text(encoding="utf-8")
                        _sandbox_rel = f"{_sandbox_schema_dir}/{node_id}/{_schema_file.name}"
                        await asyncio.wait_for(
                            _provider_seams._write_file_via_provider(
                                sandbox_id,
                                _sandbox_rel,
                                _file_content,
                                provider_type=_resolved_provider,
                                borrowed_provider=dispatch_provider,
                            ),
                            timeout=_SANDBOX_IO_TIMEOUT,
                        )
                # LLM mode: inject schema file paths into the rendered prompt.
                if sandbox_mode != "script":
                    _input_schema_path = f"{_sandbox_schema_dir}/{node_id}/input.active.json"
                    _output_schema_path = f"{_sandbox_schema_dir}/{node_id}/output.active.json"
                    _schema_injection = (
                        f"\n\n---\nSchema contract files (advisory — Modulo validates independently):\n  Input schema:  {_input_schema_path}\n  Output schema: {_output_schema_path}\n"
                        f"  Schema dir:    {_sandbox_schema_dir}/{node_id}/\n  Environment:   FARNA_CONTROL_SCHEMA_DIR={_sandbox_schema_dir}\n---"
                    )
                    rendered_prompt = rendered_prompt + _schema_injection
    except Exception:
        _log.warning(
            "contract.sandbox_write_failed",
            extra={"node_id": node_id},
            exc_info=True,
        )
    finally:
        # FAR-901: the contract files are uploaded to the sandbox above, so
        # the local temp dir is removed here on EVERY path.  Cleaning up
        # only in the output-schema validation ``finally`` (further below)
        # leaked the dir whenever a node declared an input schema but no
        # output schema, because that validation block never ran.
        if _contract_local_tmp is not None:
            import shutil

            shutil.rmtree(_contract_local_tmp, ignore_errors=True)
    return rendered_prompt, _node_schema_profile


async def _sandbox_write_prompt_or_input(
    *,
    sandbox_mode: str,
    sandbox_id: str,
    dispatch_provider: Any,
    _resolved_provider: str,
    rendered_prompt: str,
    raw_input: Any,
    workspace_inputs: list[Any] | tuple[Any, ...] = (),
) -> str:
    """Phase I (part): write ``prompt.md`` (llm) or ``input.json`` (script).

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). FAR-296 mode split: llm mode writes the rendered prompt to
    prompt.md; script mode writes the FULL run input (no 10KB truncation) to
    /home/user/input.json and never writes a prompt. Returns the input JSON
    string the sandbox env carries.
    """
    _input_json = json.dumps(raw_input)
    _provider_seams._register_workspace_input_dests_for_provider(dispatch_provider, sandbox_id, workspace_inputs)
    if sandbox_mode == "script":
        await asyncio.wait_for(
            _provider_seams._write_file_via_provider(
                sandbox_id,
                "/home/user/input.json",
                _input_json,
                provider_type=_resolved_provider,
                borrowed_provider=dispatch_provider,
            ),
            timeout=_SANDBOX_IO_TIMEOUT,
        )
    else:
        if len(_input_json) > 10240:
            _input_json = json.dumps({"_truncated": True, "_key_count": len(raw_input) if isinstance(raw_input, dict) else 0})
        mapped_prompt = _provider_seams._map_agent_text_for_provider(dispatch_provider, sandbox_id, rendered_prompt)
        await asyncio.wait_for(
            _provider_seams._write_file_via_provider(
                sandbox_id,
                "/home/user/prompt.md",
                mapped_prompt,
                provider_type=_resolved_provider,
                borrowed_provider=dispatch_provider,
            ),
            timeout=_SANDBOX_IO_TIMEOUT,
        )
    return _input_json


async def _sandbox_provision_inputs_in_sandbox(
    sandbox: Any,
    _resolved_workspace_inputs: list[Any],
    *,
    run_id: str,
    node_id: str,
) -> None:
    """Phase I (rest): provision the managed workspace inputs INSIDE the sandbox.

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). FAR-800: runs AFTER context files and prompt are written but
    BEFORE the sandbox policy (credential helper, egress) and the agent
    command. A provisioning failure must KILL the sandbox — the agent command
    must never run on partial provision.
    """
    if not _resolved_workspace_inputs:
        return
    from farna.core.pipeline_engine.workspace_input_orchestration import (
        ProvisioningError as WorkspaceProvisioningError,
    )
    from farna.core.pipeline_engine.workspace_input_orchestration import (
        provision_workspace_inputs_in_sandbox,
    )

    try:
        await provision_workspace_inputs_in_sandbox(
            sandbox,
            _resolved_workspace_inputs,
        )
    except WorkspaceProvisioningError as exc:
        _log.warning(
            "workspace_input.provisioning_failed",
            extra={
                "run_id": run_id,
                "node_id": node_id,
                "error_code": exc.error_code,
                "detail": str(exc)[:_MAX_ERROR_MSG],
            },
        )
        raise SandboxNodeFailedError(
            f"Workspace input provisioning failed: {str(exc)[:_MAX_ERROR_MSG]}",
            node_id=node_id,
        ) from exc


async def _sandbox_build_env_vars_extra(
    node_def: dict[str, Any],
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str | None = None,
    node_id: str | None = None,
) -> dict[str, str]:
    """Phase J: resolve the node's env vars and its tool-scope header value.

    Extracted from ``_sandbox_provision_and_materialise`` FAR-310 hardening
    wave 4). FAR-418: exposes ``capability_scope.allowed_tools`` so the
    sandbox agent runtime's MCP client can forward it as the
    ``X-Farna-Control-Allowed-Tools`` header (the MCP server's McpAuthMiddleware
    lifts it into the request-scoped allow-list consumed by
    check_tool_scope). Absent/empty (the UNRESTRICTED default) sets nothing,
    preserving pre-scope behaviour.
    """
    env_vars_extra: dict[str, str] = await resolve_env_var_refs(
        node_def.get("env_vars") or {},
        lambda k: _sandbox_resolve_secret_ref(
            k,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id or str(node_def.get("node_id") or "") or None,
        ),
    )
    _node_scope = node_def.get("capability_scope") or {}
    _allowed_tools = _node_scope.get("allowed_tools")
    if _allowed_tools:
        env_vars_extra["FARNA_CONTROL_ALLOWED_TOOLS"] = ",".join(str(t) for t in _allowed_tools)
    return env_vars_extra


@dataclass(frozen=True)
class _SandboxMaterialiseRequest:
    """The phase F-J inputs ``_sandbox_provision_and_materialise`` consumes.

    Grouped into one immutable request so the phase shell takes the shared
    ``_state`` plus this bundle instead of a long keyword-only parameter list
    (Sonar S107). Field names and order mirror the former parameters exactly
    and the call site builds it from the same locals, so every value passed is
    unchanged.
    """

    node_id: str
    run_id: str
    org_id: str
    session_factory: Callable[..., Any] | None
    config: _SandboxNodeConfig
    node_def: dict[str, Any]
    sandbox_mode: str
    template_id: str
    sandbox_timeout: int
    resource_limits: dict[str, Any] | None
    context_files: dict[str, str]
    raw_input: Any
    rendered_prompt: str
    rendered_agent_command: str
    _route_provider: Any
    _route_image_ref: str | None
    _resolved_provider: str
    _pending_workspace_selection: Any | None = None


async def _sandbox_provision_and_materialise(
    _state: _SandboxDispatchState,
    request: _SandboxMaterialiseRequest,
) -> _SandboxMaterialisation:
    """Phases F-J: provision the workspace, upload context/contract files,
    write the prompt (or ``input.json``), provision managed inputs and resolve
    the sandbox env.

    Wave 4 moved each step into its own helper
    (``_sandbox_create_workspace`` — which preserves the nested ``try`` around
    ``create_workspace``, its rate-limit backoff and the provisioning watchdog
    verbatim — then ``_sandbox_upload_context_files``,
    ``_sandbox_write_schema_contract``, ``_sandbox_write_prompt_or_input``,
    ``_sandbox_provision_inputs_in_sandbox`` and
    ``_sandbox_build_env_vars_extra``), leaving this function as the ordered
    shell. Returns the three values the exec phase needs that are produced
    here.

    The former keyword-only parameters arrive as ``request`` (Sonar S107); each
    is unpacked into the same-named local below, so the body is unchanged.
    """
    node_id = request.node_id
    run_id = request.run_id
    org_id = request.org_id
    session_factory = request.session_factory
    config = request.config
    node_def = request.node_def
    sandbox_mode = request.sandbox_mode
    template_id = request.template_id
    sandbox_timeout = request.sandbox_timeout
    resource_limits = request.resource_limits
    context_files = request.context_files
    raw_input = request.raw_input
    rendered_prompt = request.rendered_prompt
    rendered_agent_command = request.rendered_agent_command
    _route_provider = request._route_provider
    _route_image_ref = request._route_image_ref
    _resolved_provider = request._resolved_provider
    _pending_workspace_selection = request._pending_workspace_selection
    _exec_ctx = _state.exec_ctx
    sandbox = _state.sandbox
    _sandbox_id: str | None = _state.sandbox_id
    _dispatch_provider = _state.dispatch_provider
    _metadata: dict[str, str] = _state.metadata
    _egress_resolved: Any = _state.egress_resolved
    _resolved_workspace_inputs: list[Any] = _state.resolved_workspace_inputs
    _node_schema_profile: Any = _state.node_schema_profile
    try:
        # FAR-901: set FARNA_CONTROL_SCHEMA_DIR at sandbox creation time (not
        # per-command). The env var is set unconditionally — the schema files
        # may or may not be written (they're advisory), but the env var must be
        # present for any consumer that checks it.
        _schema_dir_for_sandbox: dict[str, str] = {
            "FARNA_CONTROL_SCHEMA_DIR": "/home/user/schemas",
        }
        _provider_secret_values = collect_provider_secret_values(_state.runner_bindings)
        assert_no_provider_credentials_in_container(
            files={
                **decode_context_files_for_inspection(context_files),
                "/home/user/prompt.md": rendered_prompt,
                "/home/user/input.json": json.dumps(raw_input, default=str),
                "/home/user/agent_command.sh": rendered_agent_command,
            },
            configuration={
                "agent_commands": node_def.get("agent_commands") or [],
                "rendered_agent_command": rendered_agent_command,
            },
            secret_values=_provider_secret_values,
        )

        # Phase F: create the workspace (rate-limit backoff + provisioning
        # watchdog — see the helper) and wrap its handle.
        _provisioned = await _sandbox_create_workspace(
            _exec_ctx,
            _SandboxCreateWorkspaceRequest(
                node_id=node_id,
                run_id=run_id,
                org_id=org_id,
                template_id=template_id,
                sandbox_mode=sandbox_mode,
                sandbox_timeout=sandbox_timeout,
                resource_limits=resource_limits,
                _metadata=_metadata,
                _egress_resolved=_egress_resolved,
                _route_provider=_route_provider,
                _route_image_ref=_route_image_ref,
                _resolved_provider=_resolved_provider,
                _pending_workspace_selection=_pending_workspace_selection,
                secret_values=_provider_secret_values,
            ),
        )
        _dispatch_provider = _provisioned.dispatch_provider
        _sandbox_id = _provisioned.sandbox_id
        sandbox = _provisioned.handle

        # Phase G: context files (see the helper).
        await _sandbox_upload_context_files(
            context_files,
            sandbox_id=_sandbox_id,
            dispatch_provider=_dispatch_provider,
            _resolved_provider=_resolved_provider,
        )

        # Phase H: advisory schema contract files (see the helper). The helper
        # returns the prompt it may have extended plus the resolved profile the
        # finally below must publish.
        rendered_prompt, _node_schema_profile = await _sandbox_write_schema_contract(
            node_id=node_id,
            node_def=node_def,
            config=config,
            sandbox_mode=sandbox_mode,
            sandbox_id=_sandbox_id,
            dispatch_provider=_dispatch_provider,
            _resolved_provider=_resolved_provider,
            session_factory=session_factory,
            rendered_prompt=rendered_prompt,
        )

        # Phase I: prompt/input write then in-sandbox managed-input provisioning
        # (see the helpers).
        _input_json = await _sandbox_write_prompt_or_input(
            sandbox_mode=sandbox_mode,
            sandbox_id=_sandbox_id,
            dispatch_provider=_dispatch_provider,
            _resolved_provider=_resolved_provider,
            rendered_prompt=rendered_prompt,
            raw_input=raw_input,
            workspace_inputs=_resolved_workspace_inputs,
        )
        await _sandbox_provision_inputs_in_sandbox(
            sandbox,
            _resolved_workspace_inputs,
            run_id=run_id,
            node_id=node_id,
        )

        # Phase J: env vars + the tool-scope header value (see the helper).
        env_vars_extra: dict[str, str] = await _sandbox_build_env_vars_extra(
            node_def,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
        )
    finally:
        _state.sandbox = sandbox
        _state.sandbox_id = _sandbox_id
        _state.dispatch_provider = _dispatch_provider
        _state.node_schema_profile = _node_schema_profile
    return _SandboxMaterialisation(
        schema_dir=_schema_dir_for_sandbox,
        input_json=_input_json,
        env_vars_extra=env_vars_extra,
    )
