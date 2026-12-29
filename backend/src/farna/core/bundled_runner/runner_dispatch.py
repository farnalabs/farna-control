"""Bundled Runner dispatch adapter (FAR-590, D4).

Branch point of the sandbox_agent dispatch path: when the pipeline-level
bound profile (``PipelineSnapshot.environment_profile_id``, consumed and
same-org validated at dispatch) declares ``provider_type == runner_docker``,
the dispatch runs through the hub-resolved :class:`DockerRuntimeProvider`
(the bundled ``modulo-runner:opencode`` workspace behind the filtered
socket proxy) instead of the legacy direct ``AsyncSandbox.create`` E2B
path. Both ``sandbox_mode`` values are supported (script + llm); the E2B
path in ``node_runner._sandbox_agent_impl`` is untouched.

Upgrade rule (committed by this delivery): pipeline-level profile refs to
providers that were NEVER dispatch-relevant — the legacy-inert ``local_docker``
— are treated as **dispatch-unbound**: a typed
:class:`SandboxDispatchUnboundError` is raised only at dispatch (never silently
activated as dispatch reality); the operator re-binds the profile deliberately.
``local`` is now dispatch-relevant when OS-sandboxed: it requires an
explicit ``config_json.sandbox.engine`` setting and a discovered, usable MXC
executor, and fails closed with a typed error when either is absent.

FAR-1598 team-scope backstop: the three REST writers FAR-1558 closed
(bind time, pipeline scope change, profile scope change) can all be
bypassed by a path that writes the binding without going through a route
(a direct DB write, a race). Dispatch therefore re-validates the loaded
profile with the SAME shared predicate
(``core.team_visibility.environment_profile_team_mismatch``): a
team-private profile not owned by the pipeline's effective owner team
raises the typed :class:`SandboxDispatchUnboundError` (detail prefixed
with the named ``environment_profile_team_mismatch`` code) BEFORE any
provider is selected — never a silent fallback to another provider or to
the default route. The profile read is team-BLIND but org-scoped for the
same reason (see :func:`load_environment_profile`); org-visible profiles
and NULL bindings resolve exactly as before.

E2B keeps its existing path; the adapter only LOUDLY validates legacy
timeout values for it (:func:`validate_e2b_dispatch_timeout`, GraphValidator
parity at <=3300, no silent clamp).

Environment contract: the workspace env is assembled by the shared
:func:`farna.core.pipeline_engine.node_runner._build_sandbox_envs`. Per-agent
Model Backend runner bindings are resolved through
:func:`_sandbox_resolve_runner_bindings` before workspace provisioning and stay
host-side on the egress broker; the container environment receives only the
per-run broker token, never a provider credential.

Pull-request path limitation (FAR-3003): the shipped ``runner-opencode`` image
installs ``git``, ``curl``, ``jq`` and ``opencode`` but NOT the GitHub CLI. An
agent that must open a pull request has to call the GitHub REST API
(``POST /repos/{owner}/{repo}/pulls``) with a node-supplied token — a
``GITHUB_TOKEN`` / ``GH_TOKEN`` binding can reach ``GET /user`` successfully —
rather than assuming ``gh pr create`` exists. Adding ``gh`` to the image is a
separate, deliberately scoped image change, not something this adapter does.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shlex
import time
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

import jinja2

from farna.core.air_gap import is_air_gap_mode_enabled, provider_type_is_air_gap_capable
from farna.core.bundled_runner.profile import (
    TEMPLATE_CONFIG_JSON,
    is_placeholder_bundled_runner_image_ref,
)
from farna.core.egress_broker import (
    assert_no_provider_credentials_in_container,
    collect_provider_secret_values,
    decode_context_files_for_inspection,
)
from farna.core.egress_mediation import (
    PROXY_ENV_NAMES,
    MediatedEgress,
    assert_mediator_available,
    docker_tier_is_mediated,
    mediated_egress_for_workspace,
)
from farna.core.policy_bundle import BAKED_CONTROL_PLANE_POLICY_BUNDLE, control_plane_policy_bundle_pin
from farna.core.runtime_provider import (
    ExecProcess,
    ProviderNotConfiguredError,
    WorkspaceSpec,
    build_hub,
    egress_tier_for_provider_type,
)
from farna.core.runtime_provider.hub import RuntimeProviderHub
from farna.core.workspace_errors import SandboxDispatchUnboundError as SandboxDispatchUnboundError  # noqa: PLC0414 - explicit re-export
from farna.core.workspace_errors import WorkspaceFolderRefusedError as WorkspaceFolderRefusedError  # noqa: PLC0414 - explicit re-export
from farna.core.workspace_labels import EGRESS_POSTURE, NODE_ID, ORG_ID, RUN_ID, stamp
from farna.core.workspace_selection import (
    PendingWorkspaceSelection,
    WorkspaceSelectionRefusedError,
    build_workspace_audit_payload,
    reject_unsupported_workspace_selection,
    resolve_selected_workspace,
)
from farna.db.bundled_runner_template import BUNDLED_RUNNER_WORKSPACE_NETWORK
from farna.ports import REFUSAL_MISSING_REQUIRED_CAPABILITY, SLOT_EXECUTION_ENVIRONMENT, BindingDecision, UnboundSlotError
from farna.settings import MAX_NODE_TIMEOUT_SECONDS
from farna.util import validate_workspace_network
from farna.util.sandbox_render import TemplateRenderError, render_template

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from farna.core.pipeline_engine.node_runner import SandboxNodeFailedError, ScriptInvalidOutputError


_log = logging.getLogger(__name__)

# FAR-2693: the pre-rename workspace-metadata keys. Stamped alongside the
# current keys and read as a fallback, so a workspace created before the
# dual-write release is still attributed and reclaimable; remove once no live
# workspace can predate it (see farna.core.workspace_labels).
_LEGACY_RUN_ID = "modulo.run.id"
_LEGACY_ORG_ID = "modulo.org.id"
_LEGACY_NODE_ID = "modulo.node.id"
_LEGACY_EGRESS_POSTURE = "modulo.egress.posture"

_E2B_MAX_TIMEOUT_SECONDS = MAX_NODE_TIMEOUT_SECONDS
_OUTPUT_JSON_PATH = "/home/user/output.json"
_INPUT_JSON_PATH = "/home/user/input.json"
_PROMPT_PATH = "/home/user/prompt.md"
_STREAM_THROTTLE_INTERVAL = 1.0
_PROVIDER_ACLOSE_TIMEOUT = 60.0
_DESTROY_TIMEOUT = 30.0
_LOOP_BRIDGE_CLOSE_TIMEOUT = 30.0


class AirGapSubstrateRefusedError(SandboxDispatchUnboundError):
    """Air-gap mode is on but the selected substrate is not in-perimeter (FAR-1784).

    Subclasses :class:`SandboxDispatchUnboundError` deliberately: every existing
    handler of the dispatch-unbound family catches it unchanged (it is a
    :class:`ValueError` too), and the refusal is still a typed config error, not
    a generic runtime failure. Raised at dispatch time by both the Bundled
    Runner route resolution (:func:`resolve_sandbox_dispatch_route`) and the
    legacy E2B sandbox path in ``node_runner`` so a stored non-capable profile
    or a profile-less sandbox node cannot dispatch off-perimeter.

    The message names the offending provider type and the remediation.
    """

    def __init__(self, provider_type: str) -> None:
        self.provider_type = provider_type
        super().__init__(f"Air-gap mode is enabled, but the execution substrate provider type '{provider_type}' is not air-gap capable: it dispatches outside the network perimeter. Bind an in-perimeter provider (runner_docker or kubernetes) to the pipeline, or turn air-gap mode off.")


class SandboxCapabilityRefusedError(SandboxDispatchUnboundError):
    """A required execution-environment capability is absent before dispatch.

    Subclasses :class:`SandboxDispatchUnboundError` so every existing
    dispatch-unbound handler catches it, and names the port, missing
    capability and adapter. Raised before any provider is used or workspace is
    created; ``code`` matches the capability-binding refusal code.
    """

    code = REFUSAL_MISSING_REQUIRED_CAPABILITY

    def __init__(
        self,
        *,
        adapter_identity: str,
        missing_capabilities: tuple[str, ...],
        port: str = SLOT_EXECUTION_ENVIRONMENT,
    ) -> None:
        self.port = port
        self.adapter_identity = adapter_identity
        self.missing_capabilities = tuple(sorted(missing_capabilities))
        missing = ", ".join(self.missing_capabilities)
        super().__init__(
            f"Execution environment binding refused at dispatch: adapter '{adapter_identity}' on port '{port}' does not provide required capabilities: {missing}; no job was started.",
        )


class SandboxDispatchTimeoutValidationError(ValueError):
    """Loud validation error for an out-of-range legacy timeout at dispatch."""


class EnvironmentProfilePinMismatchError(SandboxDispatchUnboundError):
    """The effective profile runtime digest no longer matches the snapshot pin."""

    error_code = "environment_profile_pin_mismatch"

    def __init__(self, *, node_id: str | None, profile_id: str | None, pinned_digest: str | None, current_digest: str | None) -> None:
        self.node_id = node_id
        self.profile_id = profile_id
        self.pinned_digest = pinned_digest
        self.current_digest = current_digest
        super().__init__(f"environment_profile_pin_mismatch: environment profile '{profile_id}' for node '{node_id or 'unknown'}' changed after the snapshot was minted (pinned runtime digest {pinned_digest!r}, current {current_digest!r}); start a new run to re-pin the profile")


_UNSET_PROFILE = object()


@dataclass(frozen=True)
class RunnerDispatchRoute:
    """The resolved dispatch route for a sandbox_agent node."""

    provider_type: str  # "runner_docker" | "e2b" | "kubernetes" | "none"
    profile: Any = None
    provider: Any = None
    hub: RuntimeProviderHub | None = None
    # FAR-1051 review: on a kubernetes route the bound profile's declared
    # image_ref is the authoritative workspace/pod image. Carried on the route
    # so node_runner's sandbox spec uses the same source as the bundled-runner
    # mapper (``_workspace_spec_for_dispatch``); None on every other route.
    image_ref_override: str | None = None
    # Local route selection is queued per dispatch identity and installed by
    # the sandbox entrypoint immediately before workspace creation. It must not
    # live in one provider-global slot because the provider is shared.
    pending_workspace_selection: PendingWorkspaceSelection | None = None


async def load_environment_profile(
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    environment_profile_id: uuid.UUID | None,
) -> Any:
    """Load the pipeline-level bound EnvironmentProfile row (same-org enforced).

    FAR-1598: the read is team-BLIND but org-scoped — dispatch is background
    machinery, so it runs with the background grant (org scope plus
    ``app.execution_context``), the documented ``db.rls`` seam for
    executor/cron/dispatch reads. Without that widened context
    ``rls_team_isolation`` hides a team-owned profile row from this org-only
    session, the lookup would return ``None`` for a binding that demonstrably
    exists, and the dispatch would silently resolve the DEFAULT route —
    precisely the silent fallback the FAR-1598 backstop exists to prevent. A
    genuinely absent / cross-organisation id still resolves to ``None`` (org
    scope unchanged), i.e. the historical default route.

    The read runs in its OWN transaction, acquired from
    ``background_session`` (ADR 070 §3) — the ``set_rls_*`` helpers require an
    active transaction, and a bare ``async with session_factory() as session``
    leaves none (with every real session factory — the executor's is
    ``autobegin=False`` — the missing ``begin()`` raised ``RuntimeError:
    set_rls_* requires an active transaction`` on the first dispatch that
    carried a bound profile id; latent since FAR-1558 made the snapshot carry
    one, and every unit double hid it by reporting ``in_transaction() ==
    True``). Same one-transaction-per-read shape as the 13 node_runner readers.
    """
    from sqlalchemy import select

    from farna.db.background import background_session
    from farna.db.models.environment_profile import EnvironmentProfile

    if session_factory is None or org_id is None or environment_profile_id is None:
        return None
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        result = await session.execute(
            select(EnvironmentProfile).where(
                EnvironmentProfile.id == environment_profile_id,
                EnvironmentProfile.organisation_id == org_id,
                EnvironmentProfile.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()


async def _pipeline_owner_team_for_dispatch(
    session_factory: Callable[..., Any] | None,
    org_id: uuid.UUID | None,
    pipeline_id: Any,
) -> uuid.UUID | None:
    """Resolve the pipeline's EFFECTIVE owner team for the FAR-1598 backstop.

    Source of truth — documented per FAR-1598 ("documenting your source is
    part of the task"):

    * ``PipelineSnapshot`` carries NO owner team of its own (verified: the
      model has ``pipeline_id`` and ``environment_profile_id`` only), so the
      frozen snapshot cannot answer the question;
    * ``runs.owner_team_id`` is stamped FROM this same pipeline row at run
      create (``db.crud.run._resolve_owner_team_id``), and the audited REST
      route path blocks a team transfer while a non-terminal run exists
      (``PipelineHasActiveRunsError``) — so on THAT path, for an in-flight
      run, the live pipeline row and the run's frozen team agree. The block
      is path-scoped, not universal: ``db.crud.update_pipeline`` only applies
      it when audit context is supplied, so callers that pass none (internal
      tooling, MCP) transfer without the check and the two CAN diverge. This
      read therefore re-validates against the live row at dispatch instead of
      assuming agreement; where they have drifted the shared predicate
      refuses — fail-closed over-refusal, never a silent allow;
    * the three FAR-1558 writers all validate against
      ``pipelines.owner_team_id`` — this read re-validates a possibly
      DRIFTED binding against exactly the quantity they enforce, live at
      dispatch time.

    The row is read team-BLIND via the background grant acquired from
    ``background_session`` (org scope plus ``app.execution_context``) because
    ``rls_team_isolation`` would otherwise hide a team-private pipeline from
    this org-only session and turn a legal same-team binding into a refusal;
    ``include_soft_deleted`` matches the executor's in-flight-run posture
    (a soft-deleted pipeline's runs still dispatch).

    Returns ``None`` when the id is absent/unparseable, no session factory
    is available, or no row resolves — a value the shared predicate treats
    as "no owner team", so a team-private profile then mismatches every
    pipeline (fail closed, never fail open).
    """
    from sqlalchemy import select

    from farna.db.background import background_session
    from farna.db.models.pipeline import Pipeline
    from farna.db.soft_delete import include_soft_deleted

    pipeline_uuid = _parse_uuid(pipeline_id)
    if session_factory is None or org_id is None or pipeline_uuid is None:
        return None
    # Own transaction — the ``set_rls_*`` contract (see load_environment_profile).
    async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
        result = await session.execute(
            include_soft_deleted(
                select(Pipeline.owner_team_id).where(
                    Pipeline.id == pipeline_uuid,
                    Pipeline.organisation_id == org_id,
                )
            )
        )
        owner_team: Any = result.scalar_one_or_none()
        # Anything that is not a UUID (a hidden row -> None, or a malformed
        # value from a stand-in session) is treated as "no owner team", which
        # the shared predicate then refuses for a team-private profile —
        # fail closed, never fail open.
        return owner_team if isinstance(owner_team, uuid.UUID) else None


def _assert_profile_team_scope_for_dispatch(
    profile: Any,
    *,
    pipeline_owner_team_id: uuid.UUID | None,
) -> None:
    """FAR-1598: refuse a team-private profile the pipeline's team does not own.

    Verdict comes from the SHARED ``environment_profile_team_mismatch``
    predicate and the named ``environment_profile_team_mismatch`` code in
    ``core.team_visibility`` — the same rule the three FAR-1558 REST writers
    apply — so write-time and dispatch-time can never drift. The refusal is
    the existing typed :class:`SandboxDispatchUnboundError` family (no new
    exception type): the caller invokes this BEFORE any provider/hub
    resolution, so a refused binding selects no provider and never falls
    back to the default route.

    ``pipeline_owner_team_id`` is the effective owner team resolved by
    :func:`_pipeline_owner_team_for_dispatch`; ``None`` (unknown/unresolvable)
    is a fail-closed input — a team-private profile then mismatches every
    pipeline.

    Detail is generic on purpose (FAR-1558 F3 parity): the run's error may be
    readable by a caller who is NOT a member of the profile's owner team, so
    it must not leak the profile's name, id or owning team — clients branch
    on the named code, and the identifying detail is logged server-side only.
    """
    from farna.core.team_visibility import (
        ENVIRONMENT_PROFILE_TEAM_MISMATCH,
        environment_profile_team_mismatch,
    )

    visibility = getattr(profile, "visibility", None)
    owner_team_id = getattr(profile, "owner_team_id", None)
    if not environment_profile_team_mismatch(visibility, owner_team_id, pipeline_owner_team_id):
        return
    _log.warning(
        "runner_dispatch.team_scope_refused",
        extra={
            "profile_id": str(getattr(profile, "id", "")),
            "profile_owner_team_id": str(owner_team_id),
            "pipeline_owner_team_id": str(pipeline_owner_team_id),
        },
    )
    raise SandboxDispatchUnboundError(
        f"{ENVIRONMENT_PROFILE_TEAM_MISMATCH}: the bound environment profile is team-private and is not owned by this pipeline's owner team. Dispatch refuses the binding and selects no provider — re-bind the pipeline to a profile its owner team owns, or re-scope the profile."
    )


def validate_persistence_for_provider(profile: Any) -> None:
    """``runner_docker`` persistence is LOCKED to ephemeral (model-validator parity)."""
    provider_type = (getattr(profile, "provider_type", "") or "").strip().lower()
    persistence = getattr(profile, "persistence_policy", "ephemeral")
    if provider_type == "runner_docker" and persistence != "ephemeral":
        raise SandboxDispatchUnboundError(f"Environment profile '{getattr(profile, 'name', profile)}': the Bundled Runner (runner_docker) locks persistence_policy to 'ephemeral' (got '{persistence}'); retained/cache workspaces are not supported on this provider.")


async def _assert_team_scope_backstop(
    session_factory: Callable[..., Any] | None,
    org_uuid: Any,
    pipeline_id: Any,
    profile: Any,
) -> None:
    """FAR-1598 team-scope backstop: refuse a cross-team private profile.

    The owner-team read is skipped unless the profile is team-private — the
    shared predicate can only return False for an org-visible one, so the
    org/NULL path issues no extra query.
    """
    if (getattr(profile, "visibility", None) or "org") != "team":
        return
    _assert_profile_team_scope_for_dispatch(
        profile,
        pipeline_owner_team_id=await _pipeline_owner_team_for_dispatch(session_factory, org_uuid, pipeline_id),
    )


def _assert_bundled_runner_image_provisionable(profile: Any) -> None:
    """Fail loud when a runner_docker profile still carries the placeholder digest."""
    if not is_placeholder_bundled_runner_image_ref(getattr(profile, "image_ref", None)):
        return
    raise SandboxDispatchUnboundError(
        f"Environment profile '{getattr(profile, 'name', profile)}' is bound to the Bundled "
        "Runner (runner_docker) but its image_ref still carries the release-advanced placeholder "
        "digest (sha256:0000…0000) and cannot provision a workspace. This is a known GA follow-up: "
        "the GHCR publish job bumps the pinned digest. See "
        "docs/security/bundled-runner-operator-guide.md. Re-bind the pipeline to a provisionable "
        "profile, or wait for the digest to land."
    )


def _assert_kubernetes_image_ref(profile: Any) -> None:
    """Fail loud when a kubernetes profile declares no workspace pod image."""
    if (getattr(profile, "image_ref", None) or "").strip():
        return
    raise SandboxDispatchUnboundError(
        f"Environment profile '{getattr(profile, 'name', profile)}' is bound to the "
        "Kubernetes provider but declares no image_ref; the Kubernetes tier requires the "
        "workspace pod image (an E2B template_id is not a container image), so set the "
        "profile's image_ref to a runner container image before dispatching."
    )


def _dispatch_capability_refusal(decision: BindingDecision, *, adapter_identity: str) -> SandboxDispatchUnboundError:
    """Map an ineligible execution-environment binding to a named dispatch refusal."""
    if decision.refusal_code == REFUSAL_MISSING_REQUIRED_CAPABILITY and decision.missing_required:
        return SandboxCapabilityRefusedError(
            adapter_identity=adapter_identity,
            missing_capabilities=decision.missing_required,
        )
    missing_note = f"; missing required capabilities: {', '.join(decision.missing_required)}" if decision.missing_required else ""
    return SandboxDispatchUnboundError(
        f"Execution environment binding refused at dispatch ({decision.refusal_code or 'ineligible'}) for adapter '{adapter_identity}' on port '{decision.port}'{missing_note}; no job was started.",
    )


def _require_dispatch_provider_capabilities(provider: Any) -> None:
    """Fail closed when the bound provider lacks a required execution capability."""
    from farna.composition_root.binding_validation import require_execution_environment_binding
    from farna.ports import BindingRefusedError

    try:
        require_execution_environment_binding(provider)
    except BindingRefusedError as exc:
        raise _dispatch_capability_refusal(exc.decision, adapter_identity=exc.adapter_identity) from exc


async def _build_dispatch_hub_provider(profile: Any) -> tuple[Any, Any]:
    """Build a fresh hub (concurrency-wired) and select *profile* through the composition root.

    Binding selection is owned by the composition root: an unbound required
    execution-environment slot fails closed as :class:`UnboundSlotError`
    naming the slot and requirement, which this dispatch seam surfaces as the
    typed :class:`SandboxDispatchUnboundError` (never a silent fallback).
    A bound provider that lacks a required capability fails closed with the
    named :class:`SandboxCapabilityRefusedError` before any job starts. The
    fresh hub is disposed before raising so a refused dispatch leaks no
    provider client.
    """
    from farna.composition_root.selection import select_execution_environment_provider

    try:
        hub = build_hub()
    except ProviderNotConfiguredError as exc:
        raise SandboxDispatchUnboundError(str(exc)) from exc
    try:
        provider = select_execution_environment_provider(
            profile,
            hub=hub,
            unbound_error_types=(ProviderNotConfiguredError,),
        )
        _require_dispatch_provider_capabilities(provider)
    except (UnboundSlotError, ProviderNotConfiguredError) as exc:
        await hub.aclose()
        raise SandboxDispatchUnboundError(str(exc)) from exc
    except Exception:
        await hub.aclose()
        raise
    return hub, provider


async def _resolve_local_dispatch_route(profile: Any) -> RunnerDispatchRoute:
    """Resolve a ``local`` (OS-sandboxed) dispatch route, failing closed.

    The local tier is dispatch-relevant ONLY when an OS sandbox is available and
    enforced. This guard:

    1. requires an explicit ``config_json.sandbox.engine = "mxc"`` (a ``local``
       profile cannot exist without one — mirrors the create/save guard);
    2. refuses an unsupported isolation control (selective egress allowlist,
       read-only seal) rather than silently dropping it;
    3. discovers the host executor (its real platform probe) BEFORE the first
       run, so a missing/unusable executor is a typed :class:`SandboxDispatchUnboundError`
       naming the binary and the remediation — never an opaque failure deep in
       execution.

    On success it returns the hub-resolved ``LocalRuntimeProvider`` (which routes
    every exec through the MXC sandbox) so node_runner reuses that one instance
    and disposes the hub in its ``finally``.
    """
    from farna.core.runtime_provider.process_sandbox import (
        LocalSandboxConfigError,
        SandboxExecutorUnavailableError,
        discover_executor,
        local_unsupported_controls,
        require_local_sandbox_setting,
    )

    profile_name = getattr(profile, "name", profile)
    try:
        require_local_sandbox_setting(getattr(profile, "config_json", None))
    except LocalSandboxConfigError as exc:
        raise SandboxDispatchUnboundError(str(exc)) from exc

    unsupported = local_unsupported_controls(
        getattr(profile, "config_json", None),
        getattr(profile, "network_policy", None),
    )
    if unsupported is not None:
        raise SandboxDispatchUnboundError(
            f"Environment profile '{profile_name}' requests {unsupported}, which the OS-sandboxed local runner cannot enforce on this host. Nothing is silently dropped: choose a network policy of 'none' or 'outbound', drop the read-only seal, or bind a Docker or E2B profile."
        )

    try:
        info = await discover_executor()
    except SandboxExecutorUnavailableError as exc:
        # Fail closed with the typed dispatch error, preserving the remediation.
        raise SandboxDispatchUnboundError(str(exc)) from exc

    _log.info(
        "runner_dispatch.local_sandbox_ready",
        extra={
            "profile_id": str(getattr(profile, "id", "")),
            "executor": info.path,
            "tier": info.tier,
            "needs_dacl_augmentation": info.needs_dacl_augmentation,
        },
    )
    hub, provider = await _build_dispatch_hub_provider(profile)
    return RunnerDispatchRoute(
        provider_type="local",
        profile=profile,
        provider=provider,
        hub=hub,
    )


async def resolve_sandbox_dispatch_route(  # NOSONAR S3776 - ordered per-node binding resolution contract
    session_factory: Callable[..., Any] | None,
    org_id_raw: Any,
    environment_profile_id_raw: Any,
    pipeline_id: Any = None,
    *,
    frozen_profile: Any = _UNSET_PROFILE,
) -> RunnerDispatchRoute:
    """Resolve the dispatch route for a sandbox_agent node (D4 dispatch adapter).

    - No bound (or missing) profile -> ``provider_type="none"`` (the
      historical E2B default route).
    - ``e2b`` -> e2b route (the caller applies the LOUD timeout validation
      before provisioning).
    - ``runner_docker`` -> hub-resolved Docker provider (the registration
      matrix per ADR 029: ``FARNA_CONTROL_DOCKER_HOST`` or ``DOCKER_HOST``
      registers the provider), plus the locked-ephemeral check.

    - ``kubernetes`` (FAR-1051) -> hub-resolved Kubernetes provider — the
      registration matrix's ``FARNA_CONTROL_KUBERNETES_ENABLED`` gate — so an
      unregistered provider fails LOUD here with the typed config error
      (carrying its remediation) instead of deep inside provisioning. The
      route carries provider + hub so node_runner reuses that ONE instance
      as the dispatch provider and disposes the hub in its finally.
    - ``local`` -> an OS-sandboxed local route: guarded by an
      explicit ``config_json.sandbox.engine`` setting, a discovered usable MXC
      executor, and a refusal for any isolation control the OS sandbox cannot
      enforce. Fails closed with the typed config error naming the executor.
    - ``local_docker`` -> dispatch-unbound: typed config error (the D4 upgrade
      rule for the legacy inert semantics — never silently activated).
    - Any non-capable substrate while air-gap mode is ON (``e2b``, or an
      unrecognised ``provider_type``) -> :class:`AirGapSubstrateRefusedError`
      (a :class:`SandboxDispatchUnboundError` subclass) naming the provider and
      the remediation, raised before a provider or sandbox is created. The
      toggle is read at dispatch time. A capable substrate (``runner_docker``,
      ``kubernetes`` and the on-host ``local``) is unaffected.

    FAR-1598 team-scope backstop: right after the profile loads — and BEFORE
    any provider branch — a team-private profile is validated against
    ``pipeline_id``'s effective owner team with the shared FAR-1558
    predicate; a mismatch raises the typed
    :class:`SandboxDispatchUnboundError` (named
    ``environment_profile_team_mismatch`` detail) so no provider is selected
    and there is no fallback to another provider or to the default route.
    ``pipeline_id`` is the run's pipeline (the caller threads it from the
    conformance ctx the executor froze); absent it, the owner team resolves
    to ``None`` and a team-private profile is refused (fail closed).
    Org-visible profiles and NULL bindings are unaffected.
    """
    from farna.core.environment_profile_pinning import (
        NODE_ENV_PROFILE_INVALID,
        PIPELINE_ENV_PROFILE_INVALID,
        canonical_profile_runtime_digest,
        get_node_profile_binding_context,
    )

    node_ctx = get_node_profile_binding_context()
    if node_ctx is not None:
        effective_raw = node_ctx.effective_profile_id
        if effective_raw is None:
            return RunnerDispatchRoute(provider_type="none", profile=None)
        effective_uuid = _parse_uuid(effective_raw)
        if effective_uuid is None:
            raise SandboxDispatchUnboundError(f"{NODE_ENV_PROFILE_INVALID}: node '{node_ctx.node_id}' declares an invalid environment_profile_id '{effective_raw}'.")
        org_uuid = _parse_uuid(org_id_raw)
        profile = await load_environment_profile(session_factory, org_uuid, effective_uuid)
        if profile is None:
            code = PIPELINE_ENV_PROFILE_INVALID if node_ctx.scope_source == "pipeline_default" else NODE_ENV_PROFILE_INVALID
            raise SandboxDispatchUnboundError(f"{code}: environment profile '{effective_uuid}' for node '{node_ctx.node_id}' (scope {node_ctx.scope_source or 'node'}) does not resolve to a usable same-organisation environment profile; refusing dispatch.")
        if node_ctx.has_pin:
            current_digest = canonical_profile_runtime_digest(profile)
            if node_ctx.pinned_digest is None or current_digest != node_ctx.pinned_digest:
                raise EnvironmentProfilePinMismatchError(
                    node_id=node_ctx.node_id,
                    profile_id=str(effective_uuid),
                    pinned_digest=node_ctx.pinned_digest,
                    current_digest=current_digest,
                )
        await _assert_team_scope_backstop(session_factory, org_uuid, pipeline_id, profile)
        await _reject_unsupported_workspace_selection(
            profile,
            org_id_raw=org_id_raw,
            session_factory=session_factory,
        )
        route = await _resolve_route_for_profile(profile)
        return _attach_pending_workspace_selection(
            route,
            profile,
            org_id_raw=org_id_raw,
            session_factory=session_factory,
        )

    org_uuid = _parse_uuid(org_id_raw)
    profile_uuid = _parse_uuid(environment_profile_id_raw)
    if environment_profile_id_raw is not None and profile_uuid is None:
        raise SandboxDispatchUnboundError(f"{PIPELINE_ENV_PROFILE_INVALID}: environment_profile_id '{environment_profile_id_raw}' is not a valid profile identifier; refusing dispatch.")
    if frozen_profile is _UNSET_PROFILE:
        profile = await load_environment_profile(session_factory, org_uuid, profile_uuid)
    else:
        profile = frozen_profile
    if profile is None:
        if environment_profile_id_raw is None:
            return RunnerDispatchRoute(provider_type="none", profile=None)
        raise SandboxDispatchUnboundError(f"{PIPELINE_ENV_PROFILE_INVALID}: environment profile '{environment_profile_id_raw}' does not resolve to a usable same-organisation environment profile; refusing the default route.")
    # FAR-1598: the backstop runs FIRST, before any provider branch, so a
    # drifted/forged cross-team binding can never select a provider or reach
    # the default route. The owner-team read is skipped unless the profile is
    # team-private — the shared predicate can only return False for an
    # org-visible one, so the org/NULL path issues no extra query and behaves
    # exactly as before.
    await _assert_team_scope_backstop(session_factory, org_uuid, pipeline_id, profile)
    await _reject_unsupported_workspace_selection(
        profile,
        org_id_raw=org_id_raw,
        session_factory=session_factory,
    )
    route = await _resolve_route_for_profile(profile)
    return _attach_pending_workspace_selection(
        route,
        profile,
        org_id_raw=org_id_raw,
        session_factory=session_factory,
    )


async def _resolve_route_for_profile(profile: Any) -> RunnerDispatchRoute:
    provider_type = (getattr(profile, "provider_type", "") or "").strip().lower()
    if provider_type == "local_docker":
        raise SandboxDispatchUnboundError(f"Pipeline-level environment profile '{getattr(profile, 'name', profile)}' is bound to provider 'local_docker' which is not dispatch-relevant — re-bind the pipeline to a Runner provider (runner_docker or e2b), or unbind it.")
    if is_air_gap_mode_enabled() and not provider_type_is_air_gap_capable(provider_type):
        raise AirGapSubstrateRefusedError(provider_type)
    validate_persistence_for_provider(profile)
    if provider_type == "e2b":
        hub, provider = await _build_dispatch_hub_provider(profile)
        return RunnerDispatchRoute(
            provider_type="e2b",
            profile=profile,
            provider=provider,
            hub=hub,
        )
    if provider_type == "local":
        return await _resolve_local_dispatch_route(profile)
    if provider_type == "runner_docker":
        _assert_bundled_runner_image_provisionable(profile)
        hub, provider = await _build_dispatch_hub_provider(profile)
        return RunnerDispatchRoute(
            provider_type="runner_docker",
            profile=profile,
            provider=provider,
            hub=hub,
        )
    if provider_type == "kubernetes":
        _assert_kubernetes_image_ref(profile)
        hub, provider = await _build_dispatch_hub_provider(profile)
        return RunnerDispatchRoute(
            provider_type="kubernetes",
            profile=profile,
            provider=provider,
            hub=hub,
            image_ref_override=getattr(profile, "image_ref", None),
        )
    raise SandboxDispatchUnboundError(f"Environment profile provider_type '{provider_type}' is not dispatchable.")


def validate_e2b_dispatch_timeout(sandbox_timeout: Any, *, max_timeout_seconds: int | None = None) -> None:
    """Loud validation for the active profile/transport timeout cap (no clamp)."""
    if sandbox_timeout is None:
        return
    try:
        timeout_value = int(sandbox_timeout)
    except (TypeError, ValueError):
        return
    cap = _E2B_MAX_TIMEOUT_SECONDS if max_timeout_seconds is None else int(max_timeout_seconds)
    if timeout_value > cap:
        cap_name = "E2B provisioning" if max_timeout_seconds is None else "selected environment profile"
        raise SandboxDispatchTimeoutValidationError(f"sandbox_agent timeout_seconds={timeout_value} exceeds the {cap_name} cap (loud validation, effective cap <= {cap}) — adjust the node configuration instead of relying on a silent clamp.")


def _reject_workspace_selection_for_unsupported_provider(profile: Any, provider_type: str) -> None:
    """Refuse a workspace selection on a provider that cannot mount it.

    Delegates to the shared rule so the dispatch route and the environment-
    profile sandbox test refuse the same configurations with the same code.
    """
    try:
        reject_unsupported_workspace_selection(getattr(profile, "config_json", None), provider_type)
    except WorkspaceSelectionRefusedError as refusal:
        raise WorkspaceFolderRefusedError(refusal.code, refusal.detail) from refusal


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


async def _emit_workspace_mount_audit(
    session_factory: Callable[..., Any] | None,
    org_uuid: uuid.UUID,
    *,
    event_type: str,
    resource_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    """Record one workspace mount/refusal decision (delegates to the shared helper)."""
    from farna.core.workspace_selection import emit_workspace_mount_audit

    await emit_workspace_mount_audit(
        session_factory,
        org_uuid,
        event_type=event_type,
        resource_id=resource_id,
        payload=payload,
    )


async def _resolve_workspace_folder_for_dispatch(
    profile: Any,
    *,
    org_id: Any,
    session_factory: Callable[..., Any] | None,
    run_id: str,
    node_id: str,
    provider_type: str = "runner_docker",
) -> Any | None:
    """Resolve the allowlisted host workspace folder from the CURRENT allowlist.

    Selection is explicit in the environment profile's ``config_json``; the
    allowlist is read and the stored path revalidated at dispatch time (right
    before workspace creation), never during route resolution. Returns the
    selected folder or ``None``; a refusal emits a path-free
    ``runner_workspace_mount_refused`` audit event and raises
    :class:`WorkspaceFolderRefusedError` (fail closed). The
    ``runner_workspace_mounted`` event is emitted by the caller only after the
    workspace was actually created.
    """
    org_uuid = _parse_uuid(org_id)
    profile_id = str(getattr(profile, "id", "") or "")
    try:
        return await resolve_selected_workspace(
            profile_config=getattr(profile, "config_json", None),
            org_id=org_id,
            session_factory=session_factory,
            provider_type=provider_type,
        )
    except WorkspaceSelectionRefusedError as refusal:
        if org_uuid is not None:
            await _emit_workspace_mount_audit(
                session_factory,
                org_uuid,
                event_type="runner_workspace_mount_refused",
                resource_id=refusal.folder_id,
                payload=build_workspace_audit_payload(
                    provider_type=provider_type,
                    run_id=run_id,
                    node_id=node_id,
                    profile_id=profile_id,
                    folder_id=refusal.folder_id,
                    code=refusal.code,
                ),
            )
        raise WorkspaceFolderRefusedError(refusal.code, refusal.detail) from refusal


async def _reject_unsupported_workspace_selection(
    profile: Any,
    *,
    org_id_raw: Any,
    session_factory: Callable[..., Any] | None,
) -> None:
    """Refuse a workspace selection on a provider that cannot mount it.

    Runs before provider selection (route resolution), and emits the path-free
    ``runner_workspace_mount_refused`` audit event when the organisation context
    is present before re-raising the typed refusal.
    """
    provider_type = (getattr(profile, "provider_type", "") or "").strip().lower()
    try:
        _reject_workspace_selection_for_unsupported_provider(profile, provider_type)
    except WorkspaceFolderRefusedError as refusal:
        org_uuid = _parse_uuid(org_id_raw)
        if org_uuid is not None:
            cfg = getattr(profile, "config_json", None)
            raw_folder_id = cfg.get("workspace_folder_id") if isinstance(cfg, dict) else None
            await _emit_workspace_mount_audit(
                session_factory,
                org_uuid,
                event_type="runner_workspace_mount_refused",
                resource_id=_parse_uuid(raw_folder_id),
                payload=build_workspace_audit_payload(
                    provider_type=provider_type,
                    profile_id=str(getattr(profile, "id", "") or ""),
                    folder_id=_parse_uuid(raw_folder_id),
                    code=refusal.code,
                ),
            )
        raise


def _attach_pending_workspace_selection(
    route: RunnerDispatchRoute,
    profile: Any,
    *,
    org_id_raw: Any,
    session_factory: Callable[..., Any] | None,
) -> RunnerDispatchRoute:
    """Carry the raw workspace selection to a resolved local route.

    The local tier provisions through the legacy sandbox provisioning seam,
    which builds a bare WorkspaceSpec. Carry the RAW selection to the provider;
    the bound callbacks resolve_selected_workspace against the CURRENT allowlist
    immediately before create_workspace (so a folder removed after route
    resolution is refused at mount time) with real run/node ids and emit the
    mount audit only after successful creation. The callbacks keep the DB/audit
    imports out of the runtime provider module (import-linter: connectors ->
    runtime_provider must not reach the API layer).
    """
    if getattr(route, "provider_type", None) != "local":
        return route
    profile_config = getattr(profile, "config_json", None)
    config_copy = dict(profile_config) if isinstance(profile_config, dict) else {}

    async def _resolve_local_selection(
        *,
        org_id: Any,
        session_factory: Any,
        run_id: str,
        node_id: str,
        profile_id: str,
    ) -> Any | None:
        try:
            return await resolve_selected_workspace(
                profile_config=config_copy,
                org_id=org_id,
                session_factory=session_factory,
                provider_type="local",
            )
        except WorkspaceSelectionRefusedError as refusal:
            org_uuid = _parse_uuid(org_id)
            if org_uuid is not None:
                await _emit_workspace_mount_audit(
                    session_factory,
                    org_uuid,
                    event_type="runner_workspace_mount_refused",
                    resource_id=refusal.folder_id,
                    payload=build_workspace_audit_payload(
                        provider_type="local",
                        run_id=run_id,
                        node_id=node_id,
                        profile_id=profile_id,
                        folder_id=refusal.folder_id,
                        code=refusal.code,
                    ),
                )
            raise WorkspaceFolderRefusedError(refusal.code, refusal.detail) from refusal

    async def _audit_local_mount(
        *,
        event_type: str,
        folder: Any,
        run_id: str,
        node_id: str,
        profile_id: str,
        code: str | None = None,
    ) -> None:
        org_uuid = _parse_uuid(org_id_raw)
        if org_uuid is None:
            return
        await _emit_workspace_mount_audit(
            session_factory,
            org_uuid,
            event_type=event_type,
            resource_id=folder.id,
            payload=build_workspace_audit_payload(
                provider_type="local",
                run_id=run_id,
                node_id=node_id,
                profile_id=profile_id,
                folder_id=folder.id,
                is_default=getattr(folder, "is_default", None),
                read_only=getattr(folder, "read_only", None),
                code=code,
            ),
        )

    pending_selection = PendingWorkspaceSelection(
        profile_config=config_copy,
        org_id=str(org_id_raw) if org_id_raw is not None else None,
        session_factory=session_factory,
        resolve=_resolve_local_selection,
        audit=_audit_local_mount,
    )
    # ``dataclasses.replace`` already returns the concrete dataclass to mypy,
    # but SonarCloud only sees the stdlib's ``_DataclassInstance`` return type
    # (S5886/S5890). Cast for the analyser and tell mypy it is deliberate.
    return cast(  # type: ignore[redundant-cast]
        RunnerDispatchRoute,
        replace(
            route,
            pending_workspace_selection=pending_selection,
        ),
    )


def _workspace_spec_for_dispatch(
    profile: Any,
    *,
    org_id: uuid.UUID | None,
    run_id: str,
    node_id: str,
    run_uuid: uuid.UUID | None,
    node_egress_policy: str | None = None,
    node_egress_allowlist: list[dict[str, str | int]] | None = None,
    secret_values: tuple[str, ...] = (),
    workspace_folder: Any | None = None,
) -> WorkspaceSpec:
    """Build the hardened WorkspaceSpec for a Bundled Runner dispatch.

    Hardening (ADR 029 / plan D4): non-root user, read-only rootfs + tmpfs
    workdir (adequate $HOME sizing), dropped caps + no-new-privileges, 1.0
    CPU / 1 GiB (fixed committed value), structured labels mapped to
    container Labels (run/org/node id), the internal mediated job network by
    default (or the dedicated workspace bridge for unmediated/broker-less
    jobs; never the compose/backend network), and the egress default
    permitted (the tier's purpose) with the per-profile ``none`` opt-in.

    Egress resolution (FAR-1085): uses :func:`resolve_egress` with the TIER
    the profile's provider resolves to (FAR-1051 — previously hardcoded to
    ``docker``), so both node-level and profile-level policies are
    considered, and ``selected`` without an allowlist or on a
    non-enforcing tier returns a refusal.
    """
    from farna.core.pipeline_engine.egress import (
        WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY,
        resolve_egress,
        spec_egress_for_canonical,
    )

    cfg = getattr(profile, "config_json", None) or {}
    # FAR-2693 dual-write: each attribution key is stamped under its current
    # AND legacy name so a workspace created after this release is
    # recognisable both by the current reader and by anything still reading
    # the pre-rename spelling during the transition.
    metadata: dict[str, str] = {}
    stamp(metadata, RUN_ID, _LEGACY_RUN_ID, run_id)
    stamp(metadata, ORG_ID, _LEGACY_ORG_ID, str(org_id) if org_id else "")
    stamp(metadata, NODE_ID, _LEGACY_NODE_ID, node_id)

    # FAR-1085: canonical egress resolution — node -> profile -> provider default,
    # with tier capability check (e.g. Docker enforces "selected" only when the
    # dispatch is mediated).
    #
    # FAR-1051: the TIER follows the profile's RESOLVED provider instead of the
    # historical hardcoded "docker", so a kubernetes-bound profile resolves —
    # and, where the tier cannot enforce the policy, REFUSES by name — on the
    # tier its dispatch actually runs (a hardcoded docker tier let such a
    # profile certify an enforcement the provider never performs). An
    # unrecognised provider_type fails CLOSED: the raw value is passed through
    # so ``resolve_egress`` refuses it as an unknown tier rather than silently
    # defaulting to an enforceable one. A profile with no declared type keeps
    # this arm's historical Docker tier (the Bundled Runner is the only route
    # that reached this mapper before FAR-1051).
    _provider_type = getattr(profile, "provider_type", None)
    _provider_type = _provider_type.strip().lower() if isinstance(_provider_type, str) else ""
    _tier = egress_tier_for_provider_type(_provider_type) or (_provider_type or "docker")
    egress_resolved = resolve_egress(
        node_egress_policy=node_egress_policy,
        node_egress_allowlist=node_egress_allowlist,
        profile_network_policy=getattr(profile, "network_policy", None),
        tier=_tier,
        mediated=docker_tier_is_mediated(_tier),
    )
    if egress_resolved.refusal is not None:
        from farna.core.pipeline_engine.node_runner import SandboxTierRefusedError

        raise SandboxTierRefusedError(f"Node '{node_id}' egress refused on {_tier.capitalize()} tier: {egress_resolved.refusal}")

    # FAR-1690: record the TYPED egress posture on the workspace, never a
    # boolean. On this route the reachable tiers (docker, kubernetes) yield
    # ``enforced_by_substrate`` for a restrictive or mediated docker policy and
    # ``none`` for the unmediated default; the value names HOW the posture is
    # established so a permissive tier is never read as an enforcement it
    # does not perform. FAR-2693 dual-write: both the current and legacy key.
    stamp(metadata, EGRESS_POSTURE, _LEGACY_EGRESS_POSTURE, egress_resolved.posture.value)

    # Map canonical policy to WorkspaceSpec egress_policy vocabulary
    # LOSSLESSLY (FAR-1050): the shared helper is the single owner of this
    # mapping — identical to the profile-path mapper in
    # api/routes/environment_profiles.py, so the two cannot drift (ADR 040).
    # "selected" is reachable on a mediated Docker dispatch; every other tier
    # this mapper runs on refuses it above.
    spec_egress = spec_egress_for_canonical(egress_resolved.policy)
    # FAR-1050 R5 parity: carry the selected-mode allowlist in the same
    # metadata key the legacy E2B create path stamps and the E2B provider
    # reads. A mediated Docker dispatch reads it to seal the approved
    # destinations into the job's general egress token.
    if egress_resolved.policy == "selected" and egress_resolved.allowlist:
        metadata[WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY] = json.dumps(egress_resolved.allowlist)

    # Defense-in-depth (FAR-1020): validate workspace_network at dispatch
    # even if the CRUD boundary already validated it — a value written
    # directly to the DB could bypass the route validation.
    raw_network = cfg.get("workspace_network")
    validated_network = validate_workspace_network(raw_network)
    # FAR-1051 (qa-iterate): the FALLBACK timeout is read from the shipped
    # profile default block (``TEMPLATE_CONFIG_JSON["timeout_seconds"]``) —
    # the same constant the seeded profile's own config starts from — so the
    # dispatch default and the profile default can never drift apart. This is
    # the previous expression with ONLY the magic literal replaced: an
    # explicitly-set ``config_json.timeout_seconds`` keeps its exact
    # historical coercion (``int`` of the raw value, TypeError on a
    # non-numeric one, AttributeError on a malformed non-dict config — never
    # a silent substitute default).
    _timeout_seconds = int(cfg.get("timeout_seconds", TEMPLATE_CONFIG_JSON["timeout_seconds"]))
    host_bind_path = ""
    host_bind_mapped = False
    if workspace_folder is not None:
        bind_path, bind_mapped = workspace_folder.docker_bind_path()
        host_bind_path = str(bind_path or "")
        host_bind_mapped = bool(bind_mapped)
    return WorkspaceSpec(
        environment_profile_id=profile.id,
        organisation_id=org_id,  # type: ignore[arg-type]
        run_id=run_uuid,
        image_ref=getattr(profile, "image_ref", None) or "",
        capabilities=getattr(profile, "capabilities_json", None) or [],
        timeout_seconds=_timeout_seconds,
        resource_limits={"memory_mb": int(cfg.get("memory_mb", 1024))},
        egress_policy=spec_egress,
        persistence_policy=getattr(profile, "persistence_policy", "ephemeral"),
        labels={},
        workspace_metadata={key: value for key, value in metadata.items() if value},
        workspace_network=validated_network,
        secret_values=tuple(secret_values),
        egress_broker_enabled=True,
        # Validated allowlisted host workspace selection (empty when
        # the run keeps the provider's default ephemeral workspace). Docker
        # uses the daemon-visible bind path (the explicit Compose default
        # mapping is marked daemon-mapped so the provider skips the
        # app-container existence check).
        host_workspace_path=host_bind_path,
        host_workspace_read_only=bool(getattr(workspace_folder, "read_only", False)) if workspace_folder is not None else False,
        host_workspace_daemon_mapped=host_bind_mapped,
    )


async def _write_file_via_exec(provider: Any, provider_ref: str, path: str, content: str) -> None:
    """Write a file into the workspace via a base64 exec (container archive
    endpoints stay outside the socket-proxy allowlist on purpose)."""
    from farna.core.bundled_runner.policy_bundle_guard import (
        PolicyBundleImmutabilityError,
        is_protected_policy_bundle_path,
    )

    if is_protected_policy_bundle_path(path):
        raise PolicyBundleImmutabilityError(operation="write", reason=f"protected_policy_bundle_path:{path}")
    payload = base64.b64encode(content.encode("utf-8")).decode("ascii")
    parent = path.rsplit("/", 1)[0] or "/"
    cmd = [
        "sh",
        "-c",
        f"mkdir -p {shlex.quote(parent)} && printf '%s' {shlex.quote(payload)} | base64 -d > {shlex.quote(path)}",
    ]
    result = await provider.exec_command(provider_ref, cmd, cmd_timeout=30)
    if result.exit_code != 0:
        raise RuntimeError(f"Bundled Runner workspace file write failed for {path} (exit {result.exit_code}): {(result.stderr or '')[:200]}")


async def _assert_runner_runtime_preflight(provider: Any, provider_ref: str) -> None:
    """Fail closed when a BYO runner image lacks the wrapper runtime."""
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.bundled_runner.runner_wrapper import RUNNER_RUNTIME_PREFLIGHT_SCRIPT

    script = RUNNER_RUNTIME_PREFLIGHT_SCRIPT
    try:
        result = await provider.exec_command(provider_ref, ["sh", "-c", script], cmd_timeout=30)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise AgentBundleGrantError("bootstrap.runtime_missing", f"runner runtime preflight failed: {type(exc).__name__}") from exc
    if getattr(result, "exit_code", None) != 0:
        raise AgentBundleGrantError(
            "bootstrap.runtime_missing",
            "runner image lacks farna-runner-wrapper, farna-bootstrapper, node or python3 (or wrapper preflight failed); use a first-party runner image or build one with the required runtime",
        )


async def _raise_on_runner_wrapper_error(
    provider: Any,
    provider_ref: str,
    *,
    exit_code: int,
    stderr_tail: str,
) -> None:
    from farna.core.agent_bundle_grants import AgentBundleGrantError
    from farna.core.bundled_runner.runner_wrapper import ERROR_FILE

    raw = await _read_file_via_exec(provider, provider_ref, ERROR_FILE)
    payload: dict[str, Any] | None = None
    if raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("error_code"), str) and parsed["error_code"]:
            payload = parsed
    if payload is not None:
        code = str(payload["error_code"])
        detail = str(payload.get("detail") or stderr_tail or code)[:500]
        raise AgentBundleGrantError(code, detail)
    if exit_code == 78:
        raise AgentBundleGrantError("bootstrap.wrapper_failed", stderr_tail or "runner wrapper exited without a typed error envelope")


async def _read_file_via_exec(provider: Any, provider_ref: str, path: str) -> str:
    """Read a file from the workspace via ``cat`` ("" on absence/error)."""
    try:
        result = await provider.exec_command(
            provider_ref,
            ["sh", "-c", f"if [ -f {shlex.quote(path)} ]; then cat {shlex.quote(path)}; fi"],
            cmd_timeout=30,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.info("runner_dispatch.file_read_failed", extra={"path": path}, exc_info=True)
        return ""
    if result.exit_code != 0:
        _log.info(
            "runner_dispatch.file_read_failed",
            extra={"path": path, "exit": result.exit_code},
        )
        return ""
    return str(result.stdout)


def _publish_stream_chunk(
    broker: Any,
    *,
    node_id: str,
    chunk: str,
    stream: str,
    throttle_state: dict[str, Any],
) -> None:
    """Throttled live node.stdout_chunk / node.stderr_chunk publish (FAR-98 shape).

    Redaction rides the shared node_runner redactor; a broker failure is
    best-effort and never fatal (same contract as the E2B publication).
    """
    if broker is None or not chunk:
        return
    now = time.monotonic()
    throttle_state.setdefault("buf", []).append(chunk)
    if now - throttle_state.get("last_ts", 0.0) < _STREAM_THROTTLE_INTERVAL:
        return
    from farna.core.pipeline_engine.node_runner import _redact_raw_output

    payload = {
        "node_id": node_id,
        "chunk": _redact_raw_output("".join(throttle_state.pop("buf", []))),
        "ts": int(now * 1000),
    }
    throttle_state["last_ts"] = now
    try:
        broker.publish(f"node.{stream}_chunk", payload)
    except RuntimeError:
        return  # Broker closed (run finalised) — stop publishing.
    except Exception:
        _log.info("runner_dispatch.stream_publish_failed", extra={"node_id": node_id}, exc_info=True)


async def _consume_stream(
    exec_process: ExecProcess,
    *,
    node_id: str,
    sandbox_timeout: float,
    stall_timeout: float,
    stream_broker: Any | None = None,
    stall_detector: Any | None = None,
    touch_heartbeat: bool = True,
) -> tuple[list[tuple[str, str]], bool, bool]:
    """Consume a streaming exec to deadline with stall detection (D4).

    Returns ``(collected_chunks, timed_out, stalled)`` — each chunk a
    ``(stream, data)`` tuple. On a stall (no output within ``stall_timeout``)
    OR a total timeout the kill handle fires — the exec is terminated, never
    left running past its budget. On a stream error (engine/proxy drop) the
    consume exits with ``stalled=timed_out=False``, ``exit_code`` stays None,
    and the caller classifies the RETRYABLE failure (a zero exit code is
    NEVER fabricated).
    """

    queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
    collected: list[tuple[str, str]] = []
    throttle_state: dict[str, Any] = {"buf": [], "last_ts": 0.0}

    pump_task = asyncio.create_task(
        _pump_exec_to_queue(
            exec_process,
            queue,
            stream_broker=stream_broker,
            node_id=node_id,
            throttle_state=throttle_state,
        )
    )
    deadline = time.monotonic() + sandbox_timeout
    last_progress = time.monotonic()
    timed_out = False
    stalled = False
    try:
        while True:
            kind, item = await _next_stream_item(queue, deadline=deadline, last_progress=last_progress, stall_timeout=stall_timeout)
            if kind == "timeout":
                timed_out = True
                break
            if kind == "stall":
                stalled = True
                break
            if item is None:
                break
            collected.append(item)
            last_progress = time.monotonic()
            if stall_detector is not None:
                stall_detector.touch("output")
                if touch_heartbeat:
                    stall_detector.touch("heartbeat")
    finally:
        await _finalize_stream_consume(exec_process, pump_task, node_id=node_id, kill=timed_out or stalled)
    if exec_process.error:
        _log.info(
            "runner_dispatch.exec_stream_error",
            extra={"node_id": node_id, "error": exec_process.error[:200]},
        )
    return collected, timed_out, stalled


async def _pump_exec_to_queue(
    exec_process: ExecProcess,
    queue: asyncio.Queue[tuple[str, str] | None],
    *,
    stream_broker: Any | None,
    node_id: str,
    throttle_state: dict[str, Any],
) -> None:
    """Pump exec chunks into the queue (publishing to the broker), then None."""
    try:
        async for chunk in exec_process.chunks:
            data = chunk.data or ""
            if data:
                _publish_stream_chunk(
                    stream_broker,
                    node_id=node_id,
                    chunk=data,
                    stream=chunk.stream,
                    throttle_state=throttle_state,
                )
            await queue.put((chunk.stream, data))
    finally:
        await queue.put(None)


async def _next_stream_item(
    queue: asyncio.Queue[tuple[str, str] | None],
    *,
    deadline: float,
    last_progress: float,
    stall_timeout: float,
) -> tuple[str, tuple[str, str] | None]:
    """Wait for the next queued chunk within the deadline/stall window.

    Returns ``("item", chunk)`` (chunk ``None`` is the stream-end sentinel),
    ``("timeout", None)`` when the total deadline passed, or
    ``("stall", None)`` when no output arrived within ``stall_timeout``.
    """
    while True:
        now = time.monotonic()
        if now >= deadline:
            return "timeout", None
        wait = min(deadline, last_progress + stall_timeout) - now
        if wait <= 0:
            return "stall", None
        try:
            item = await asyncio.wait_for(queue.get(), timeout=max(wait, 0.05))
        except TimeoutError:
            continue
        return "item", item


async def _finalize_stream_consume(
    exec_process: ExecProcess,
    pump_task: asyncio.Task[None],
    *,
    node_id: str,
    kill: bool,
) -> None:
    """Kill the exec (when timed out/stalled), cancel the pump and join it."""
    if kill:
        try:
            await asyncio.wait_for(exec_process.kill(), timeout=30)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("runner_dispatch.exec_kill_failed", extra={"node_id": node_id})
    pump_task.cancel()
    try:
        await asyncio.wait_for(asyncio.wait([pump_task], timeout=5.0), timeout=5.5)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.info("runner_dispatch.pump_join_failed", extra={"node_id": node_id}, exc_info=True)


def _run_broker_for(run_id: str) -> Any:
    """The process-local run event broker for live output (never in state)."""
    if not run_id:
        return None
    try:
        from farna.core.pipeline_engine.event_broker import get_registry

        return get_registry().get(uuid.UUID(run_id))
    except (TypeError, ValueError, ImportError):
        return None


def _no_output_message(node_id: str) -> str:
    return f"Bundled Runner agent produced no parseable output.json for node '{node_id}' (a sandbox agent with zero usable work must not complete silently)"


def _schema_failure_message(node_id: str, schema_exc: str) -> str:
    return f"Bundled Runner output for node '{node_id}' failed its declared output schema validation — retry in a fresh sandbox: {schema_exc}"


def _budget_killed_message(node_id: str) -> str:
    return f"Bundled Runner sandbox exceeded its wall-clock budget for node '{node_id}' — killed by the platform-side runtime killer"


def _resolve_stall_timeout(stall_timeout_override: Any) -> float:
    from farna.core.pipeline_engine.node_runner import _SANDBOX_IDLE_TIMEOUT

    if stall_timeout_override is None:
        return float(_SANDBOX_IDLE_TIMEOUT)
    try:
        return float(stall_timeout_override)
    except (TypeError, ValueError):
        _log.warning(
            "runner_dispatch.stall_timeout_invalid_fallback value=%s",
            stall_timeout_override,
        )
        return float(_SANDBOX_IDLE_TIMEOUT)


def _resolve_stdout_cap(
    node_def: dict[str, Any],
    *,
    org_ceiling: int | None = None,
    pipeline_default: dict[str, Any] | None = None,
) -> int:
    """Resolve the effective stdout/stderr retention cap for a node (FAR-792).

    Node-level free-form config (mirroring the E2B path): ``"tail"`` keeps the
    legacy bounded 512KB artifact cap; ``"full"`` retains up to
    ``stdout_max_bytes`` when set (defaulting to the 5MB fallback when absent).
    Coercion + resolution delegate to the shared node_runner helpers so this
    path can never drift from the E2B retention semantics.

    ``org_ceiling`` (FAR-811) is the org-level hard ceiling from
    ``system_config.sandbox_stdout_retention_max_bytes``; when set the resolved
    cap is hard-clamped to it, so the Bundled Runner path enforces the same
    "no node can exceed the org ceiling" invariant as the E2B path. When
    ``None`` (the default, used by the pure-coercion tests) the node's own cap
    applies unchanged.

    ``pipeline_default`` (FAR-811) is the pipeline-level default for stdout
    retention.  When the node did NOT explicitly set stdout_retention_mode
    (raw key absent from node_def), the pipeline default's mode/max_bytes are
    inherited before the org ceiling clamp.  Node-explicit settings always win.
    """
    from farna.core.pipeline_engine.node_runner import (
        _coerce_stdout_max_bytes,
        _coerce_stdout_retention_mode,
    )
    from farna.core.pipeline_engine.node_runner import (
        _resolve_stdout_cap as _resolve_shared_cap,
    )

    # FAR-811: node > pipeline > org resolution.  Node-explicit settings always
    # win — including a node that sets ONLY stdout_max_bytes without
    # stdout_retention_mode: its explicit max_bytes must win, while the mode is
    # inherited from the pipeline default (or the legacy "tail" default).
    _node_raw_mode = node_def.get("stdout_retention_mode")
    _node_raw_max_bytes = node_def.get("stdout_max_bytes")
    if _node_raw_mode is not None:
        mode = _coerce_stdout_retention_mode(_node_raw_mode)
        max_bytes = _coerce_stdout_max_bytes(_node_raw_max_bytes)
    elif _node_raw_max_bytes is not None:
        mode = _coerce_stdout_retention_mode(pipeline_default.get("mode")) if pipeline_default is not None else "tail"
        max_bytes = _coerce_stdout_max_bytes(_node_raw_max_bytes)
    elif pipeline_default is not None:
        mode = _coerce_stdout_retention_mode(pipeline_default.get("mode"))
        max_bytes = _coerce_stdout_max_bytes(pipeline_default.get("max_bytes"))
    else:
        mode = "tail"
        max_bytes = None

    return _resolve_shared_cap(
        mode,
        max_bytes,
        org_ceiling=org_ceiling,
    )


def _combine_raw_outputs(raw_file: str, stdout_raw: str) -> str:
    from farna.core.pipeline_engine.node_runner import _normalize_marker_text

    return "\n".join(p for p in (_normalize_marker_text(raw_file), stdout_raw) if p)


def _source_contains_sentinel(text: Any, sentinel: Any) -> bool:
    from farna.core.pipeline_engine.node_runner import _source_contains_delivery_sentinel

    return _source_contains_delivery_sentinel(text, sentinel)


async def _check_idempotency_gate(
    *,
    session_factory: Callable[..., Any] | None,
    state: dict[str, Any],
    run_id: str,
    org_id: str,
    node_id: str,
    delivery_sentinel: str | None,
) -> dict[str, Any] | None:
    """Guard A: delivery-sentinel idempotency gate (shared with E2B path).

    The marker lookup is per-node (run_id + node_id in the attempt_key), so a
    node with its own delivery_sentinel consults its OWN marker on any graph
    shape; a sibling node's marker never matches.

    Returns the skip envelope when the node was already delivered, or ``None``
    to continue normal dispatch.
    """
    if not delivery_sentinel:
        return None
    try:
        from farna.settings import get_settings

        gate_enabled = bool(getattr(get_settings(), "idempotency_gate_enabled", True))
    except Exception:
        gate_enabled = True
    if not gate_enabled:
        return None
    from farna.core.pipeline_engine.node_runner import (
        _idempotency_gate_skipped_envelope,
        _marker_delivery_done_for_node,
        _read_run_raw_output_markers_for_gate,
    )

    markers = await _read_run_raw_output_markers_for_gate(
        session_factory,
        run_id=run_id,
        org_id_raw=org_id,
        claim_lease=state.get("_claim_lease"),
        node_id=node_id,
    )
    if _marker_delivery_done_for_node(markers, run_id, node_id):
        _log.info(
            "sandbox_agent.runner.idempotency_gate.skipped",
            extra={"node_id": node_id, "run_id": run_id},
        )
        return _idempotency_gate_skipped_envelope(node_id)
    return None


def _apply_model_template_var(
    template_vars: dict[str, Any],
    node_def: dict[str, Any] | None,
    state: dict[str, Any],
    node_id: str,
) -> None:
    """Populate ``template_vars["model"]`` from the snapshot's baked model.

    FAR-1743 / ADR 037 rev 2 (EXPERIMENTAL): the top-level ``{{ model }}``
    template variable is the SNAPSHOT's baked ``_resolved_model`` with the run's
    frozen ``_run_overrides.model`` folded in pre-dispatch (run override wins) -
    the same interpolation the E2B node-runner path performs; never a registry
    read and never a write to ``input.model``. Fail closed when an opted-in node
    has no value. Lazy import keeps this module dependency-light (mirrors the
    jinja helper).
    """
    from farna.core.model_class_registry import effective_model_template_value

    _node_def = node_def or {}
    _model_value = effective_model_template_value(_node_def, state.get("run_context") or {})
    if _model_value is not None:
        template_vars["model"] = _model_value
    elif _node_def.get("model_class"):
        raise ValueError(f"sandbox_agent node '{node_id}' declares model_class {_node_def.get('model_class')!r} but no model was resolved at snapshot mint (no baked _resolved_model and no run-override model) — refusing to dispatch pre-sandbox (ADR 037 D3)")


def _render_agent_template(
    *,
    sandbox_mode: str,
    agent_command: str,
    agent_prompt_template: str,
    state: dict[str, Any],
    scoped_run_context: dict[str, Any],
    raw_input: Any,
    run_id: str,
    node_id: str,
    node_def: dict[str, Any] | None = None,
) -> tuple[str, str, str] | dict[str, Any]:
    """Render agent prompt and command templates for the sandbox.

    Returns ``(rendered_prompt, rendered_agent_command, input_json)`` on
    success, or a skip-status dict when the template references missing input
    fields (the caller returns this dict directly as the node result).
    """
    if sandbox_mode == "script":
        return ("", agent_command, json.dumps(raw_input))
    # FAR-226: route through the shared sandbox Jinja helper (single source of
    # truth with the save-time validator + the E2B node-runner path). Imported
    # lazily so this dependency-light module does not drag in pipeline_engine.
    from farna.core.pipeline_engine.sandbox_mode import sandbox_jinja_environment

    env = sandbox_jinja_environment()
    scoped_state = dict(state)
    scoped_state["run_context"] = scoped_run_context
    template_vars: dict[str, Any] = {
        "state": scoped_state,
        "run_context": scoped_run_context,
        "input": raw_input,
    }
    # FAR-1743 / ADR 037 rev 2 (EXPERIMENTAL): resolve the top-level `{{ model }}`
    # template variable (baked snapshot model with run override folded in). See
    # ``_apply_model_template_var``. Fail closed before any workspace
    # provisioning when an opted-in node has no value.
    _apply_model_template_var(template_vars, node_def, state, node_id)
    try:
        rendered_prompt = render_template(env, agent_prompt_template, context=template_vars, label="Prompt template")
    except TemplateRenderError as _exc:
        if not isinstance(_exc.cause, jinja2.UndefinedError):
            raise
        _log.warning("runner_dispatch.template_missing_input run=%s: %s", run_id, _exc)
        return {
            "status": "skipped",
            "summary": f"Skipped: prompt template references missing input fields ({_exc})",
            "agent_stdout": "",
            "agent_stderr": "",
            "exit_code": 0,
        }
    try:
        rendered_agent_command = render_template(env, agent_command, context=template_vars, label="agent_command template")
    except TemplateRenderError as _exc:
        if isinstance(_exc.cause, jinja2.UndefinedError):
            _log.warning("runner_dispatch.template_missing_input run=%s: %s", run_id, _exc)
            return {
                "status": "skipped",
                "summary": f"Skipped: prompt template references missing input fields ({_exc})",
                "agent_stdout": "",
                "agent_stderr": "",
                "exit_code": 0,
            }
        if isinstance(_exc.cause, (TypeError, jinja2.TemplateSyntaxError)):
            _log.warning(
                "runner_dispatch.agent_command_not_template run=%s node=%s; verbatim: %s",
                run_id,
                node_id,
                _exc,
            )
            rendered_agent_command = agent_command
        else:
            # A pathological template or a render that exceeded the output cap is
            # a hard failure, never a silent skip/verbatim fallback.
            raise
    if rendered_agent_command and not rendered_agent_command.strip():
        raise ValueError(f"sandbox_agent node '{node_id}' rendered agent_command is empty after template resolution — a sandbox agent cannot run an empty command") from None
    return (rendered_prompt, rendered_agent_command, json.dumps(raw_input))


def _mediated_egress_would_apply(route: Any, node_def: dict[str, Any]) -> bool:
    """Whether a Docker dispatch on this route will attach the mediated network."""
    profile = getattr(route, "profile", None)
    if profile is None:
        return False
    provider_type = (getattr(route, "provider_type", None) or "").strip().lower()
    tier = egress_tier_for_provider_type(provider_type) or (provider_type or "docker")
    if not docker_tier_is_mediated(tier):
        return False
    from farna.core.pipeline_engine.egress import resolve_egress, spec_egress_for_canonical

    try:
        resolved = resolve_egress(
            node_egress_policy=node_def.get("egress_policy"),
            node_egress_allowlist=node_def.get("egress_allowlist"),
            profile_network_policy=getattr(profile, "network_policy", None),
            tier=tier,
            mediated=True,
        )
    except Exception:
        return False
    if resolved.refusal is not None:
        return False
    return spec_egress_for_canonical(resolved.policy) != "none"


def _refuse_mediated_loop_intercept(loop_intercept: Any, route: Any, node_def: dict[str, Any], node_id: str) -> None:
    if loop_intercept is None or not loop_intercept.enabled:
        return
    if not _mediated_egress_would_apply(route, node_def):
        return
    from farna.core.pipeline_engine.node_runner import SandboxTierRefusedError

    raise SandboxTierRefusedError(f"Node '{node_id}' has loop_intercept enabled, which the egress mediator cannot expose on a mediated Docker job; use an unmediated tier or disable loop_intercept.")


@dataclass(frozen=True)
class _ProvisionResult:
    """Result of workspace provisioning for a Bundled Runner dispatch."""

    attempt_key: str
    provider_ref: str
    mediated_egress: MediatedEgress | None = None


@dataclass(frozen=True)
class _ProvisionRequest:
    """Inputs to ``_provision_workspace`` (grouped to keep the call short)."""

    state: dict[str, Any]
    org_id: str
    run_id: str
    node_id: str
    route: RunnerDispatchRoute
    org_uuid: uuid.UUID | None
    run_uuid: uuid.UUID | None
    sandbox_mode: str
    context_files: dict[str, str]
    input_json: str
    raw_input: Any
    rendered_prompt: str
    node_egress_policy: str | None = None
    node_egress_allowlist: list[dict[str, str | int]] | None = None
    secret_values: tuple[str, ...] = ()
    policy_bundle_pin: Any = None


async def _write_context_files(
    provider: Any,
    provider_ref: str,
    request: _ProvisionRequest,
    *,
    session_factory: Callable[..., Any] | None,
) -> None:
    """Write the request's context files, refusing protected policy bundle paths."""
    from farna.core.bundled_runner.policy_bundle_guard import (
        is_protected_policy_bundle_path,
        reject_policy_bundle_modification,
    )

    for raw_path, raw_content in request.context_files.items():
        write_path = raw_path.removesuffix(".b64") if raw_path.endswith(".b64") else raw_path
        if is_protected_policy_bundle_path(write_path):
            await reject_policy_bundle_modification(
                session_factory=session_factory,
                org_id=request.org_uuid,
                run_id=request.run_id,
                pin=request.policy_bundle_pin,
                operation="replace",
                target_path=write_path,
            )
        write_content = base64.b64decode(raw_content).decode() if raw_path.endswith(".b64") else raw_content
        await _write_file_via_exec(provider, provider_ref, write_path, write_content)


async def _emit_provision_mount_audit(
    session_factory: Callable[..., Any] | None,
    audit_org_uuid: uuid.UUID | None,
    *,
    event_type: str,
    selected_workspace: Any | None,
    request: _ProvisionRequest,
    profile_id: str,
    code: str | None = None,
) -> None:
    """Emit one path-free workspace mount audit when a folder was selected."""
    if selected_workspace is None or audit_org_uuid is None:
        return
    await _emit_workspace_mount_audit(
        session_factory,
        audit_org_uuid,
        event_type=event_type,
        resource_id=selected_workspace.id,
        payload=build_workspace_audit_payload(
            provider_type=request.route.provider_type,
            run_id=request.run_id,
            node_id=request.node_id,
            profile_id=profile_id,
            folder_id=selected_workspace.id,
            is_default=selected_workspace.is_default,
            read_only=selected_workspace.read_only,
            code=code,
        ),
    )


async def _write_provision_inputs(provider: Any, provider_ref: str, request: _ProvisionRequest) -> None:
    """Write input.json (bounded in exec mode) and the prompt into the sandbox."""
    if request.sandbox_mode == "script":
        await _write_file_via_exec(provider, provider_ref, _INPUT_JSON_PATH, request.input_json)
        return
    safe_input = request.input_json
    if len(request.input_json) > 10240:
        safe_input = json.dumps(
            {
                "_truncated": True,
                "_key_count": len(request.raw_input) if isinstance(request.raw_input, dict) else 0,
            }
        )
    await _write_file_via_exec(provider, provider_ref, _INPUT_JSON_PATH, safe_input)
    await _write_file_via_exec(provider, provider_ref, _PROMPT_PATH, request.rendered_prompt)


async def _provision_workspace(
    session_factory: Callable[..., Any] | None,
    request: _ProvisionRequest,
) -> _ProvisionResult:
    """Acquire the dispatch marker, provision a workspace, and write context/input files.

    Raises :class:`SupersededNodeError` when the dispatch marker is denied.
    Returns the attempt key and provider reference on success.
    """
    from farna.core.pipeline_engine.egress import WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY
    from farna.core.pipeline_engine.node_runner import (
        SupersededNodeError,
        _emit_script_span_event,
        _sandbox_acquire_dispatch_marker,
        _sandbox_store_dispatch_marker_sandbox,
    )

    attempt_key = await _sandbox_acquire_dispatch_marker(
        session_factory=session_factory,
        claim_lease=request.state.get("_claim_lease"),
        org_id=request.org_id,
        run_id=request.run_id,
        node_id=request.node_id,
        provider=request.route.provider_type,
    )
    if attempt_key is None:
        raise SupersededNodeError("Bundled Runner dispatch marker denied — run superseded or not running; workspace not created")

    profile = request.route.profile
    provider = request.route.provider
    if profile is None or provider is None:
        raise RuntimeError("Bundled Runner route resolved without a profile/provider")
    # Resolve/revalidate against the CURRENT allowlist immediately before
    # provisioning. A refusal emits runner_workspace_mount_refused with the
    # real run/node ids and fails closed; the mounted audit is emitted only
    # AFTER provider.create_workspace succeeds (same semantics as the local
    # provider).
    selected_workspace = await _resolve_workspace_folder_for_dispatch(
        profile,
        org_id=request.org_id,
        session_factory=session_factory,
        run_id=request.run_id,
        node_id=request.node_id,
        provider_type=request.route.provider_type,
    )
    spec = _workspace_spec_for_dispatch(
        profile,
        org_id=request.org_uuid,
        run_id=request.run_id,
        node_id=request.node_id,
        run_uuid=request.run_uuid,
        node_egress_policy=request.node_egress_policy,
        node_egress_allowlist=request.node_egress_allowlist,
        secret_values=request.secret_values,
        workspace_folder=selected_workspace,
    )
    # The provider makes the same decision before it creates the container; this
    # copy carries the sealed policy forward to the token mint. Only a Docker
    # dispatch is mediated — every other tier keeps its own egress path.
    _provider_type = (request.route.provider_type or "").strip().lower()
    _tier = egress_tier_for_provider_type(_provider_type) or (_provider_type or "docker")
    mediated_egress = (
        mediated_egress_for_workspace(
            broker_enabled=spec.egress_broker_enabled,
            egress_policy=spec.egress_policy,
            allowlist_json=spec.workspace_metadata.get(WORKSPACE_METADATA_EGRESS_ALLOWLIST_KEY),
            workspace_network=spec.workspace_network,
            default_workspace_network=BUNDLED_RUNNER_WORKSPACE_NETWORK,
        )
        if docker_tier_is_mediated(_tier)
        else None
    )
    audit_org_uuid = request.org_uuid if request.org_uuid is not None else _parse_uuid(request.org_id)
    profile_id = str(getattr(profile, "id", "") or "")
    try:
        provider_ref = await provider.create_workspace(spec)
    except Exception:
        await _emit_provision_mount_audit(
            session_factory,
            audit_org_uuid,
            event_type="runner_workspace_mount_refused",
            selected_workspace=selected_workspace,
            request=request,
            profile_id=profile_id,
            code="workspace_provision_failed",
        )
        raise
    await _emit_provision_mount_audit(
        session_factory,
        audit_org_uuid,
        event_type="runner_workspace_mounted",
        selected_workspace=selected_workspace,
        request=request,
        profile_id=profile_id,
    )
    _emit_script_span_event(
        "script.provisioned",
        {"sandbox_id": provider_ref, "provider": "runner_docker", "mode": request.sandbox_mode},
    )
    await _sandbox_store_dispatch_marker_sandbox(
        provider_ref,
        session_factory=session_factory,
        claim_lease=request.state.get("_claim_lease"),
        org_id=request.org_id,
        run_id=request.run_id,
        attempt_key=attempt_key,
        provider=request.route.provider_type,
    )

    from farna.core.bundled_runner.policy_bundle_guard import install_read_only_policy_bundle

    await install_read_only_policy_bundle(
        provider,
        provider_ref,
        pin=request.policy_bundle_pin,
        bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE,
        session_factory=session_factory,
        org_id=request.org_uuid,
        run_id=request.run_id,
    )

    await _write_context_files(provider, provider_ref, request, session_factory=session_factory)
    await _write_provision_inputs(provider, provider_ref, request)

    return _ProvisionResult(attempt_key=attempt_key, provider_ref=provider_ref, mediated_egress=mediated_egress)


@dataclass(frozen=True)
class _SandboxEnvSetupRequest:
    """The inputs ``_resolve_sandbox_envs_with_script_setup`` consumes.

    Grouped into one immutable request instead of a long keyword-only
    parameter list (Sonar S107). Field names and order mirror the former
    parameters exactly and call sites build it from the same locals, so every
    value passed is unchanged.
    """

    node_def: dict[str, Any]
    run_id: str
    pipeline_id: str
    org_id: str
    sandbox_mode: str
    state: dict[str, Any]
    session_factory: Callable[..., Any] | None
    wallclock_budget_seconds: int | None
    start_time: float
    attempt_key: str
    sandbox_timeout: int
    input_json: str
    provider: str
    runner_bindings: dict[str, str] | None = None
    bootstrap_sink: list[Any] | None = None
    mediated_egress: MediatedEgress | None = None


async def _resolve_sandbox_envs_with_script_setup(
    request: _SandboxEnvSetupRequest,
) -> tuple[dict[str, str], bool]:
    """Resolve sandbox env vars and perform pre-run setup.

    Returns ``(sandbox_envs, script_lease_claimed)``. In script mode this also
    claims the script lease, mints a run API key, and checks the wallclock
    budget (raising :class:`ScriptBudgetKilledError` on overrun). EVERY mode
    (script AND llm) issues a run-scoped credential through the
    ``CredentialIssuer`` seam (FAR-1690 A1) and stamps its issuance provenance.

    Per-agent Model Backend credential bindings are resolved through the
    shared ``_sandbox_resolve_runner_bindings`` seam. Resolved bindings stay
    host-side on the egress broker; ``_build_sandbox_envs`` places only the
    per-run broker token and audience in the container environment.
    """
    from farna.core.credential_issuer import RUN_CREDENTIAL_PROVENANCE_ENV, assert_run_broker_token_mintable
    from farna.core.pipeline_engine.node_runner import (
        ScriptBudgetKilledError,
        _build_sandbox_envs,
        _emit_script_span_event,
        _sandbox_issue_run_credential_for_sandbox,
        _sandbox_resolve_runner_bindings,
        _sandbox_resolve_secret_ref,
        _sandbox_store_script_lease,
        _sandbox_wallclock_budget_exceeded,
        resolve_env_var_refs,
    )

    node_def = request.node_def
    run_id = request.run_id
    pipeline_id = request.pipeline_id
    org_id = request.org_id
    sandbox_mode = request.sandbox_mode
    state = request.state
    session_factory = request.session_factory
    wallclock_budget_seconds = request.wallclock_budget_seconds
    start_time = request.start_time
    attempt_key = request.attempt_key
    sandbox_timeout = request.sandbox_timeout
    input_json = request.input_json
    provider = request.provider
    runner_bindings = request.runner_bindings

    if runner_bindings is None:
        runner_bindings = await _sandbox_resolve_runner_bindings(
            agent_id=_parse_uuid(node_def.get("agent_id")),
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_def.get("node_id", ""),
        )

    env_vars_extra: dict[str, str] = await resolve_env_var_refs(
        node_def.get("env_vars") or {},
        lambda key: _sandbox_resolve_secret_ref(
            key,
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_def.get("node_id", ""),
        ),
    )
    node_scope = node_def.get("capability_scope") or {}
    allowed_tools = node_scope.get("allowed_tools")
    if allowed_tools:
        env_vars_extra["FARNA_CONTROL_ALLOWED_TOOLS"] = ",".join(str(t) for t in allowed_tools)
    # The mediator may have gone away since the container was created, so check
    # again before any token exists.
    if request.mediated_egress is not None:
        await assert_mediator_available(request.mediated_egress)
    # KEYS-04: a revoked run credential (or a revoked owner state / grant
    # state) denies a new broker token BEFORE any token is issued.
    await assert_run_broker_token_mintable(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
    )
    sandbox_envs = _build_sandbox_envs(
        run_id=run_id,
        pipeline_id=pipeline_id,
        org_id=org_id,
        input_json=input_json,
        sandbox_mode=sandbox_mode,
        env_vars_extra=env_vars_extra,
        runner_bindings=runner_bindings,
        sandbox_timeout=sandbox_timeout,
        provider_type=provider,
        node_id=node_def.get("node_id") or node_def.get("id"),
        mediated_egress=request.mediated_egress,
    )

    script_lease_claimed = False
    if sandbox_mode == "script":
        if _sandbox_wallclock_budget_exceeded(
            sandbox_mode=sandbox_mode,
            wallclock_budget_seconds=wallclock_budget_seconds,
            start_time=start_time,
        ):
            _log.warning(
                "sandbox_agent.runner.wallclock_budget_overrun_pre_run",
                extra={"run_id": run_id, "node_id": node_def.get("node_id", "")},
            )
            raise ScriptBudgetKilledError(_budget_killed_message(node_def.get("node_id", ""))) from None
        await _sandbox_store_script_lease(
            session_factory=session_factory,
            claim_lease=state.get("_claim_lease"),
            org_id=org_id,
            run_id=run_id,
            attempt_key=attempt_key,
            provider=provider,
        )
        script_lease_claimed = True
        _emit_script_span_event(
            "script.lease_claimed",
            {"run_id": run_id, "node_id": node_def.get("node_id", "")},
        )

    # FAR-1690 slice A1: EVERY dispatch mode (script AND llm) issues a
    # short-TTL, run-scoped credential through the CredentialIssuer seam and
    # stamps its issuance provenance (``self_minted`` — attested, NEVER
    # ``observed``). Fail-open: an issuance failure leaves the key absent (the
    # workspace still runs).
    issued = await _sandbox_issue_run_credential_for_sandbox(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_def.get("node_id", ""),
        sandbox_timeout=sandbox_timeout,
    )
    if issued is not None:
        sandbox_envs["FARNA_CONTROL_API_KEY"] = issued.secret
        sandbox_envs[RUN_CREDENTIAL_PROVENANCE_ENV] = issued.provenance
    from farna.core.agent_bundle_grants import AGENT_BUNDLE_PATH_ENV, prepare_agent_bundle_bootstrap

    bootstrap = await prepare_agent_bundle_bootstrap(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_def.get("node_id") or node_def.get("id", ""),
        attempt_id=attempt_key,
        agent_version_id=node_def.get("_resolved_agent_version_id"),
        sandbox_timeout=sandbox_timeout,
        provider_type=provider,
    )
    if request.bootstrap_sink is not None:
        request.bootstrap_sink.append(bootstrap)
    if bootstrap is not None:
        sandbox_envs[AGENT_BUNDLE_PATH_ENV] = bootstrap.bundle_path
        # The isolated fetch has its own environment, so it needs the mediated
        # route as well to reach this deployment.
        if request.mediated_egress is not None:
            bootstrap.fetch_env.update({name: sandbox_envs[name] for name in PROXY_ENV_NAMES})
    assert_no_provider_credentials_in_container(environment=sandbox_envs)

    return sandbox_envs, script_lease_claimed


def _classify_exec_result(
    exec_process: Any,
    *,
    timed_out: bool,
    stalled: bool,
    sandbox_mode: str,
    script_lease_claimed: bool,
    stall_timeout: float,
    sandbox_timeout: int,
    node_id: str,
) -> int:
    """Classify the exec result: raise on error, return exit_code on success.

    Raises :class:`SandboxNodeFailedError` on stream error, stall, timeout,
    or missing exit code.  Raises :class:`ScriptSideEffectUnknownError` when
    a script-mode run is killed mid-execution.
    """
    from farna.core.pipeline_engine.node_runner import (
        SandboxNodeFailedError,
        ScriptSideEffectUnknownError,
    )

    if exec_process.error:
        raise SandboxNodeFailedError(
            f"Bundled Runner exec stream error (retryable, engine/proxy drop): {exec_process.error[:500]}",
            node_id=node_id,
        )
    if timed_out or stalled:
        if sandbox_mode == "script" and script_lease_claimed:
            raise ScriptSideEffectUnknownError("Bundled Runner script-mode terminated mid-execution (side effect unknown): " + (f"stalled — no output for {stall_timeout:.0f}s" if stalled else f"no output within {sandbox_timeout}s"))
        raise SandboxNodeFailedError(
            (f"agent produced no output for {stall_timeout:.0f}s" if stalled else f"Bundled Runner command produced no output within {sandbox_timeout}s"),
            node_id=node_id,
        )
    if exec_process.exit_code is None:
        raise SandboxNodeFailedError(
            "Bundled Runner exec stream ended without an inspectable exit code (retryable)",
            node_id=node_id,
        )
    exit_code: int = exec_process.exit_code
    return exit_code


@dataclass(frozen=True)
class _OutputReadRequest:
    """Inputs to ``_read_and_validate_output`` (grouped to keep the call short)."""

    provider: Any
    provider_ref: str
    session_factory: Callable[..., Any] | None
    run_id: str
    org_id: str
    node_id: str
    attempt_key: str
    agent_stdout_raw: str
    agent_stderr_raw: str
    delivery_sentinel: str | None
    stdout_cap: int
    exit_code: int
    sandbox_mode: str
    script_lease_claimed: bool
    output_schema_json: Any
    schema_validator_mode: str = "lenient"


def _output_parse_error(raw_output_str: str, output_json: Any) -> str:
    """Human-readable reason the output.json payload could not be used."""
    if raw_output_str and not isinstance(output_json, dict) and output_json is not None:
        return f"output.json parsed to non-dict type {type(output_json).__name__}"
    if raw_output_str:
        return "output.json is not valid JSON"
    return "output.json is empty or JSON null"


def _no_output_error(node_id: str, sandbox_mode: str, script_lease_claimed: bool) -> SandboxNodeFailedError | ScriptInvalidOutputError:
    """The typed error for a genuinely-empty output.json (script vs runner).

    The return annotation names the two CONCRETE exception types rather than
    bare ``Exception`` so the raise site is typed (Sonar S112) and callers can
    narrow on the specific failure.
    """
    from farna.core.pipeline_engine.node_runner import (
        SandboxNodeFailedError,
        ScriptInvalidOutputError,
    )

    if sandbox_mode == "script" and script_lease_claimed:
        return ScriptInvalidOutputError(_no_output_message(node_id))
    return SandboxNodeFailedError(_no_output_message(node_id), node_id=node_id)


async def _handle_schema_validation_failure(request: _OutputReadRequest, raw_output_str: str, schema_exc: ValueError) -> None:
    """Retain the marker and raise the typed failure for a schema violation."""
    from farna.core.pipeline_engine.node_runner import (
        SandboxNodeFailedError,
        ScriptInvalidOutputError,
        _RawOutputMarkerRequest,
        _retain_raw_output_marker,
    )

    _log.exception(
        "sandbox_agent.runner.schema_validation_failed",
        extra={"node_id": request.node_id},
    )
    if request.sandbox_mode == "script" and request.script_lease_claimed:
        raise ScriptInvalidOutputError(f"Script-mode output failed schema validation for node {request.node_id!r}: {schema_exc}") from None
    await _retain_raw_output_marker(
        request.session_factory,
        _RawOutputMarkerRequest(
            run_id=request.run_id,
            org_id_raw=request.org_id,
            node_id=request.node_id,
            attempt_key=request.attempt_key,
            summary=("Bundled Runner agent output failed declared output schema validation — raw output retained"),
            source=_combine_raw_outputs(raw_output_str, request.agent_stdout_raw),
            parse_error=str(schema_exc),
            exit_code=request.exit_code,
            stdout_length=len(request.agent_stdout_raw),
            stderr_length=len(request.agent_stderr_raw),
            delivery_sentinel=request.delivery_sentinel,
            max_artifact_bytes=request.stdout_cap,
        ),
    )
    raise SandboxNodeFailedError(
        _schema_failure_message(node_id=request.node_id, schema_exc=str(schema_exc)),
        node_id=request.node_id,
    ) from None


async def _read_and_validate_output(request: _OutputReadRequest) -> Any:
    """Read output.json from the workspace, parse it, and validate against schema.

    Returns the parsed output dict (or a non-dict parseable value).  Raises
    on truly-empty output, script-mode non-zero exit, or schema validation
    failure.  Retains raw-output markers on every error path.
    """
    from farna.core.pipeline_engine.node_runner import (
        ScriptFailedError,
        _RawOutputMarkerRequest,
        _retain_raw_output_marker,
        _validate_against_schema,
    )

    raw_output_str = await _read_file_via_exec(request.provider, request.provider_ref, _OUTPUT_JSON_PATH)
    output_json: Any = None
    if raw_output_str:
        try:
            output_json = json.loads(raw_output_str)
        except json.JSONDecodeError:
            output_json = None

    if output_json is None or not isinstance(output_json, dict):
        parse_error = _output_parse_error(raw_output_str, output_json)
        await _retain_raw_output_marker(
            request.session_factory,
            _RawOutputMarkerRequest(
                run_id=request.run_id,
                org_id_raw=request.org_id,
                node_id=request.node_id,
                attempt_key=request.attempt_key,
                summary="Bundled Runner agent produced no parseable output.json — raw output retained",
                source=_combine_raw_outputs(raw_output_str, request.agent_stdout_raw),
                parse_error=parse_error,
                exit_code=request.exit_code,
                stdout_length=len(request.agent_stdout_raw),
                stderr_length=len(request.agent_stderr_raw),
                delivery_sentinel=request.delivery_sentinel,
                max_artifact_bytes=request.stdout_cap,
            ),
        )
        if output_json is None:
            raise _no_output_error(request.node_id, request.sandbox_mode, request.script_lease_claimed)

    if request.sandbox_mode == "script" and request.exit_code != 0:
        raise ScriptFailedError(f"Script-mode Bundled Runner exited with code {request.exit_code} (post-claim, terminal)")

    if isinstance(request.output_schema_json, dict) and isinstance(output_json, dict):
        try:
            # FAR-899: honour the operator-toggled schema validator mode
            # (resolved by _sandbox_agent_impl and threaded through the config).
            _validate_against_schema(output_json, request.output_schema_json, mode=request.schema_validator_mode)
        except ValueError as schema_exc:
            await _handle_schema_validation_failure(request, raw_output_str, schema_exc)

    return output_json


@dataclass(frozen=True)
class _ResultShape:
    """Shaped result envelope fields for a Bundled Runner node."""

    status: str
    result_summary: str
    agent_status: str | None
    agent_outcome: str | None
    changed_files: list[str]
    pr_url: str
    cost: float
    sandbox_session_lost: bool


def _shape_result(
    *,
    exit_code: int,
    output_json: Any,
    sandbox_mode: str,
    elapsed: float,
) -> _ResultShape:
    """Determine the final status, summary, and agent-failure fields from the exec result.

    Surfaces the agent's own ``status`` / ``outcome`` verdicts verbatim
    (A1 elevation input for agent-failure UX) — never derived from
    ``exit_code``.
    """
    from farna.core.pipeline_engine.node_runner import (
        _compute_sandbox_cost,
        _is_sandbox_session_lost_echo,
    )

    cost = _compute_sandbox_cost(elapsed, output_json)
    status = "completed" if exit_code == 0 else "failed"
    result_summary = ""
    agent_status: str | None = None
    agent_outcome: str | None = None
    changed_files: list[str] = []
    pr_url: str = ""
    sandbox_session_lost = False
    if sandbox_mode == "script":
        result_summary = f"script mode: exit_code={exit_code}"
    elif isinstance(output_json, dict):
        result_summary = output_json.get("summary", "")
        changed_files = output_json.get("changed_files", [])
        pr_url = output_json.get("pr_url", "")
        sandbox_session_lost = _is_sandbox_session_lost_echo(output_json)
        _raw_status = output_json.get("status")
        _raw_outcome = output_json.get("outcome")
        if isinstance(_raw_status, str) and not sandbox_session_lost:
            agent_status = _raw_status
        if isinstance(_raw_outcome, str) and not sandbox_session_lost:
            agent_outcome = _raw_outcome
        if sandbox_session_lost:
            status = "failed"
    if status == "failed" and not result_summary:
        result_summary = "Bundled Runner command failed"

    return _ResultShape(
        status=status,
        result_summary=result_summary,
        agent_status=agent_status,
        agent_outcome=agent_outcome,
        changed_files=changed_files,
        pr_url=pr_url,
        cost=cost,
        sandbox_session_lost=sandbox_session_lost,
    )


async def _maybe_retain_delivery_sentinel(
    *,
    session_factory: Callable[..., Any] | None,
    run_id: str,
    org_id: str,
    node_id: str,
    attempt_key: str,
    agent_stdout_raw: str,
    exit_code: int,
    stdout_len: int,
    stderr_len: int,
    delivery_sentinel: str | None,
    status: str,
    stdout_cap: int,
) -> None:
    """Best-effort retention of the delivery-sentinel idempotency marker."""
    from farna.core.pipeline_engine.node_runner import _RawOutputMarkerRequest, _retain_raw_output_marker

    if not (delivery_sentinel and _source_contains_sentinel(agent_stdout_raw, delivery_sentinel)):
        return
    try:
        await _retain_raw_output_marker(
            session_factory,
            _RawOutputMarkerRequest(
                run_id=run_id,
                org_id_raw=org_id,
                node_id=node_id,
                attempt_key=attempt_key,
                summary="Bundled Runner completed with delivery sentinel observed (idempotency gate)",
                source=agent_stdout_raw,
                parse_error="",
                exit_code=exit_code,
                stdout_length=stdout_len,
                stderr_length=stderr_len,
                delivery_sentinel=delivery_sentinel,
                status=status,
                max_artifact_bytes=stdout_cap,
            ),
        )
    except Exception:
        _log.exception(
            "sandbox_agent.runner.delivery_marker_persist_failed",
            extra={"node_id": node_id},
        )


async def _resolve_effective_stdout_cap(config: Any, node_def: dict[str, Any], *, node_id: str) -> int:
    """Resolve the node's effective stdout/stderr retention cap (FAR-792 / FAR-811).

    The org-level hard ceiling (``system_config.sandbox_stdout_retention_max_bytes``)
    is read and applied here too, so the "no node can exceed the org ceiling"
    invariant holds on the Bundled Runner path exactly as on the E2B path; a
    clamp is logged.
    """
    from farna.core.pipeline_engine.node_runner import _read_org_stdout_retention_ceiling

    org_stdout_ceiling = await _read_org_stdout_retention_ceiling(config.session_factory)
    pipeline_ret_cfg = getattr(config, "pipeline_stdout_retention_config", None)
    stdout_cap_unclamped = _resolve_stdout_cap(node_def, pipeline_default=pipeline_ret_cfg)
    stdout_cap = _resolve_stdout_cap(node_def, org_ceiling=org_stdout_ceiling, pipeline_default=pipeline_ret_cfg)
    if org_stdout_ceiling is not None and stdout_cap < stdout_cap_unclamped:
        _log.warning(
            "sandbox_agent.runner.stdout_cap_clamped_by_org_ceiling",
            extra={
                "node_id": node_id,
                "cap_without_ceiling": stdout_cap_unclamped,
                "org_ceiling": org_stdout_ceiling,
                "effective_cap": stdout_cap,
            },
        )
    return stdout_cap


def _runner_retention_artifacts(
    *,
    node_id: str,
    run_id: str,
    org_id: str,
    attempt_key: str,
    agent_stdout_raw: str,
    agent_stderr_raw: str,
    stdout_cap: int,
) -> tuple[str, str, int, int, bool, dict[str, Any] | None, dict[str, Any] | None]:
    """Redact+truncate the streams and persist the over-cap side-car artifacts.

    Returns ``(agent_stdout, agent_stderr, stdout_len, stderr_len,
    stdout_truncated, stdout_artifact, stderr_artifact)``. FAR-792/811/879:
    redaction happens BEFORE truncation (credential-scrubbing sees the full
    stream); the full redacted transcripts are persisted best-effort when they
    exceed the inline cap.
    """
    from farna.core.pipeline_engine.node_runner import (
        _persist_full_stderr_artifact,
        _persist_full_stdout_artifact,
        _redact_raw_output,
    )

    agent_stdout = _redact_raw_output(agent_stdout_raw)[:stdout_cap]
    agent_stderr = _redact_raw_output(agent_stderr_raw)[:stdout_cap]
    stdout_len = len(agent_stdout_raw)
    stderr_len = len(agent_stderr_raw)
    stdout_truncated = stdout_len > stdout_cap
    if stdout_truncated or stderr_len > stdout_cap:
        _log.warning(
            "sandbox_agent.stdout_stderr_truncated",
            extra={
                "node_id": node_id,
                "run_id": run_id,
                "retention_cap_bytes": stdout_cap,
                "stderr_truncated": stderr_len > stdout_cap,
                "stdout_length": stdout_len,
                "stderr_length": stderr_len,
            },
        )
    stdout_artifact: dict[str, Any] | None = None
    if stdout_truncated:
        stdout_artifact = _persist_full_stdout_artifact(
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=attempt_key,
            node_cap=stdout_cap,
            redacted_stdout=_redact_raw_output(agent_stdout_raw),
        )
    stderr_artifact: dict[str, Any] | None = None
    if stderr_len > stdout_cap:
        stderr_artifact = _persist_full_stderr_artifact(
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
            attempt_key=attempt_key,
            node_cap=stdout_cap,
            redacted_stderr=_redact_raw_output(agent_stderr_raw),
        )
    return agent_stdout, agent_stderr, stdout_len, stderr_len, stdout_truncated, stdout_artifact, stderr_artifact


async def _harvest_gh_claim_receipt(provider: Any, provider_ref: str, run_id: str) -> tuple[bool | None, asyncio.CancelledError | None]:
    """Bounded, cancellation-safe harvest of the one-PR guard receipt (FAR-1315).

    Returns ``(receipt, cancellation)``. The probe task is always
    awaited-or-cancelled (never left running against a container the teardown
    destroys); a cancellation is RECORDED, not re-raised here, so teardown still
    runs and the dispatch re-raises it afterwards.
    """
    if provider is None or not provider_ref:
        return None, None
    from farna.core.pipeline_engine.sandbox_policy import harvest_gh_pr_claim_bounded

    async def _claim_receipt_exec(command: list[str]) -> Any:
        return await provider.exec_command(provider_ref, command, cmd_timeout=15)

    try:
        receipt = await harvest_gh_pr_claim_bounded(_claim_receipt_exec, run_scope=run_id)
        return receipt, None
    except asyncio.CancelledError as cancel_exc:  # NOSONAR S7497
        return None, cancel_exc
    except Exception:
        return None, None


async def _settle_single_pr_guard(
    *,
    armed: bool,
    provider: Any,
    provider_ref: str,
    run_id: str,
    node_id: str,
    agent_stdout_raw: str,
    agent_stderr_raw: str,
    pr_url: str,
    output_json: Any,
    install_status: str | None,
) -> asyncio.CancelledError | None:
    """Settle this node's run-scoped one-PR guard slot (FAR-1315), exception-safe.

    Returns a cancellation to re-raise AFTER teardown (or ``None``). Runs BEFORE
    ``_teardown_and_clear`` so the shim's success receipt can still be harvested.
    """
    if not armed:
        return None
    from farna.core.pipeline_engine.sandbox_policy import settle_run_pr_guard

    cancelled: asyncio.CancelledError | None = None
    try:
        claim_receipt, cancelled = await _harvest_gh_claim_receipt(provider, provider_ref, run_id)
        settle_run_pr_guard(
            run_id,
            node_id,
            agent_stdout_raw,
            agent_stderr_raw,
            pr_url=pr_url or (output_json.get("pr_url") if isinstance(output_json, dict) else None),
            claim_receipt=claim_receipt,
            # FAR-1315 (MAJOR 2b): only a LIVE install makes a definitive
            # receipt=False mean "confirmed no create".
            guard_install_status=install_status,
        )
    except asyncio.CancelledError as cancel_exc:  # NOSONAR S7497
        # Defence in depth: settle itself is synchronous, but never let a
        # cancellation skip ``_teardown_and_clear``.
        if cancelled is None:
            cancelled = cancel_exc
    except Exception:
        _log.debug("runner_dispatch.gh_guard_settle_failed", exc_info=True)
    return cancelled


async def run_bundled_runner_node(  # NOSONAR S3776 - bundled-runner dispatch contract delegates stages across pinned and legacy arms
    state: dict[str, Any],
    config: Any,
    route: RunnerDispatchRoute,
) -> dict[str, Any]:
    """Execute a sandbox_agent node on the Bundled Runner (Docker) packaging.

    Mirrors the E2B dispatch's structured-output contract (same envelope
    shape, same DB-atomic dispatch-marker machinery, same error classes)
    while provisioning a hardened workspace through the resolved provider
    and consuming the D4 streaming-exec primitive for live output +
    stall/no-output detection. Both ``sandbox_mode`` values are supported.

    Reduced-parity note (for D8 cohesion): the E2B path's dispatch-time
    check-then-act capacity pre-gate is not duplicated here — the DB-atomic
    dispatch marker is the correctness fence, and D8's uniform advisory
    gate replaces all pre-gates for every tier.
    """
    from farna.core.pipeline_engine.node_runner import (
        _UNSET,
        SandboxNodeFailedError,
        _build_sandbox_node_envelope,
        _compute_sandbox_cost,
        _configure_stall_detector,
        _emit_script_span_event,
        _run_identity_strs,
        _SandboxNodeOutput,
    )

    node_id: str = config.node_id
    node_def: dict[str, Any] = config.node_def
    sandbox_mode: str = config.sandbox_mode
    agent_command: str = config.agent_command
    agent_prompt_template: str = config.agent_prompt_template
    wallclock_budget_seconds: int | None = config.wallclock_budget_seconds
    output_schema_json = config.output_schema_json
    sandbox_timeout: int = config.sandbox_timeout
    stall_timeout_override = config.stall_timeout_override
    context_files: dict[str, str] = config.context_files
    delivery_sentinel: str | None = config.delivery_sentinel
    session_factory = config.session_factory
    loop_intercept = config.loop_intercept_config
    workspace_inputs: list[dict[str, Any]] = getattr(config, "workspace_inputs", None) or []
    # FAR-899: schema validator mode resolved by the async caller
    # (_sandbox_agent_impl) and threaded through the config. Defaults to
    # "lenient" when unset (e.g. direct callers / tests).
    schema_validator_mode: str = getattr(config, "schema_validator_mode", "lenient")

    # FAR-800 follow-up: the Bundled Runner path does NOT yet support managed
    # workspace inputs (no host-side ref resolution, no in-workspace clone
    # provisioning).  Fail CLOSED with a clear error when inputs are configured
    # rather than silently ignoring them.
    if workspace_inputs:
        raise SandboxNodeFailedError(
            f"Bundled Runner (runner_docker) does not support managed workspace inputs yet — node '{node_id}' has {len(workspace_inputs)} input(s) configured. Use the E2B path (provider_type=e2b) or remove workspace_inputs from the node configuration.",
            node_id=node_id,
        )

    run_id, pipeline_id, org_id = _run_identity_strs(state)
    org_uuid = _parse_uuid(org_id)
    run_uuid = _parse_uuid(run_id)

    attempt_key: str | None = None
    dispatch_marker_set = False
    script_lease_claimed = False
    output_json: Any = None
    start_time = time.monotonic()
    # FAR-1315: pre-bound at function scope so the finally-block settle and
    # the harvest reference them DIRECTLY (no ``locals()`` string lookups —
    # see tests/architecture/test_no_locals_lookup.py). An unbound value is
    # simply "" / None, which contributes no spend evidence.
    provider: Any = None
    provider_ref: str = ""
    agent_stdout_raw: str = ""
    agent_stderr_raw: str = ""
    pr_url: str = ""
    # FAR-1315: set once this node's run-scoped one-PR guard install ran (so
    # the finally settles the ledger slot only for nodes that actually armed).
    _single_pr_guard_armed = False
    # FAR-1315 (MAJOR 2b): the guard install's status (installed /
    # pre_planted / absent / failed), threaded into the finally's settle so a
    # receipt probe against a path no shim ever wrote is UNKNOWN rather than
    # "confirmed no create".
    _gh_guard_install_status: str | None = None

    try:
        # Guard A (delivery-sentinel skip) — shared with the E2B path.
        gate_result = await _check_idempotency_gate(
            session_factory=session_factory,
            state=state,
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            delivery_sentinel=delivery_sentinel,
        )
        if gate_result is not None:
            return gate_result

        from farna.core.bundled_runner.policy_gate import enforce_runner_dispatch_policy

        await enforce_runner_dispatch_policy(
            session_factory=session_factory,
            org_id=org_uuid,
            run_id=run_id,
        )
        policy_bundle_pin = control_plane_policy_bundle_pin()

        run_context: dict[str, Any] = state.get("run_context") or {}
        raw_input: Any = run_context.get("input", {})
        from farna.core.capability_scope import filter_run_context_scope

        scoped_run_context = filter_run_context_scope(run_context, (node_def.get("capability_scope") or {}).get("context_scope"))
        template_result = _render_agent_template(
            sandbox_mode=sandbox_mode,
            agent_command=agent_command,
            agent_prompt_template=agent_prompt_template,
            state=state,
            scoped_run_context=scoped_run_context,
            raw_input=raw_input,
            run_id=run_id,
            node_id=node_id,
            # FAR-1743 / ADR 037: the snapshot-baked model_class metadata the
            # `{{ model }}` interpolation (and its fail-closed backstop) reads.
            node_def=node_def,
        )
        if isinstance(template_result, dict):
            return template_result
        rendered_prompt, rendered_agent_command, input_json = template_result

        from farna.core.pipeline_engine.node_runner import _sandbox_resolve_runner_bindings, validate_runner_binding_targets

        resolved_runner_bindings = await _sandbox_resolve_runner_bindings(
            agent_id=_parse_uuid(node_def.get("agent_id")),
            session_factory=session_factory,
            org_id=org_id,
            run_id=run_id,
            node_id=node_id,
        )
        _provider_secret_values = collect_provider_secret_values(resolved_runner_bindings)
        assert_no_provider_credentials_in_container(
            files={
                **decode_context_files_for_inspection(context_files),
                "/home/user/prompt.md": rendered_prompt,
                "/home/user/input.json": input_json,
                "/home/user/agent_command.sh": rendered_agent_command,
            },
            configuration={
                "agent_commands": node_def.get("agent_commands") or [agent_command],
                "rendered_agent_command": rendered_agent_command,
            },
            secret_values=_provider_secret_values,
        )
        validate_runner_binding_targets(
            sandbox_mode=sandbox_mode,
            runner_bindings=resolved_runner_bindings,
        )
        _refuse_mediated_loop_intercept(loop_intercept, route, node_def, node_id)

        # DB-atomic dispatch fence (same fenced WHERE as the E2B path).
        provision = await _provision_workspace(
            session_factory,
            _ProvisionRequest(
                state=state,
                org_id=org_id,
                run_id=run_id,
                node_id=node_id,
                route=route,
                org_uuid=org_uuid,
                run_uuid=run_uuid,
                sandbox_mode=sandbox_mode,
                context_files=context_files,
                input_json=input_json,
                raw_input=raw_input,
                rendered_prompt=rendered_prompt,
                node_egress_policy=node_def.get("egress_policy"),
                node_egress_allowlist=node_def.get("egress_allowlist"),
                secret_values=_provider_secret_values,
                policy_bundle_pin=policy_bundle_pin,
            ),
        )
        attempt_key = provision.attempt_key
        dispatch_marker_set = True
        provider_ref = provision.provider_ref
        provider = route.provider

        # FAR-1315: the one-PR-per-run ``gh`` guard on the Bundled Runner
        # tier. The engine's sandbox-policy step (E2B-only) never runs on this
        # dispatch branch — it returns to ``run_bundled_runner_node`` before
        # the policy block — so a flagged node installs the SAME run-scoped
        # shim here through the provider's exec primitive. The shared run
        # LEDGER decides: the first flagged node of the run gets the live
        # guard, a later or concurrent one gets a pre-planted refusal. Any
        # absence or failure is surfaced LOUDLY at dispatch naming the tier
        # (silent absence on a non-E2B tier is exactly the gap this closes).
        if node_def.get("single_pr_per_run") is True:
            _single_pr_guard_armed = True
            _gh_guard_install_status = await _install_single_pr_guard(
                provider,
                provider_ref,
                run_id=run_id,
                node_id=node_id,
                provider_type=route.provider_type,
            )

        bootstrap_sink: list[Any] = []
        sandbox_envs, script_lease_claimed = await _resolve_sandbox_envs_with_script_setup(
            _SandboxEnvSetupRequest(
                node_def=node_def,
                run_id=run_id,
                pipeline_id=pipeline_id,
                org_id=org_id,
                sandbox_mode=sandbox_mode,
                state=state,
                session_factory=session_factory,
                wallclock_budget_seconds=wallclock_budget_seconds,
                start_time=start_time,
                attempt_key=attempt_key,
                sandbox_timeout=sandbox_timeout,
                input_json=input_json,
                provider=route.provider_type,
                runner_bindings=resolved_runner_bindings,
                bootstrap_sink=bootstrap_sink,
                mediated_egress=provision.mediated_egress,
            )
        )

        effective_command = rendered_agent_command
        if loop_intercept is not None and loop_intercept.enabled:
            effective_command = (
                await _maybe_start_loop_bridge(
                    state,
                    provider=provider,
                    provider_ref=provider_ref,
                    sandbox_envs=sandbox_envs,
                    loop_intercept=loop_intercept,
                    rendered_command=rendered_agent_command,
                    session_factory=session_factory,
                    org_id=state.get("_org_id"),
                    pipeline_id=state.get("_pipeline_id"),
                    run_id=run_id,
                    node_id=node_id,
                )
                or rendered_agent_command
            )

        bootstrap = next((item for item in bootstrap_sink if item is not None), None)
        wrapper_used = bootstrap is not None
        if bootstrap is not None:
            await _assert_runner_runtime_preflight(provider, provider_ref)
            from farna.core.bundled_runner.runner_wrapper import (
                RUNNER_COMMAND_PATH,
                RUNNER_MANIFEST_PATH,
                build_manifest_payload,
                runner_wrapper_command,
            )

            manifest = build_manifest_payload(
                agent_version_id=str(bootstrap.grant.agent_version_id),
                expected_bundle_digest=bootstrap.grant.bundle_digest,
                harness=bootstrap.grant.agent_harness or str(node_def.get("harness") or "opencodev1"),
                persona=bootstrap.grant.agent_persona or str(node_def.get("persona") or "default"),
                model=bootstrap.grant.model_id or str(node_def.get("_resolved_model") or node_def.get("model") or "default"),
                prompt_path=_PROMPT_PATH,
                source="farna-control",
            )
            await _write_file_via_exec(provider, provider_ref, RUNNER_MANIFEST_PATH, json.dumps(manifest, sort_keys=True))
            await _write_file_via_exec(provider, provider_ref, RUNNER_COMMAND_PATH, effective_command)
            wrapped_command = runner_wrapper_command(RUNNER_MANIFEST_PATH, RUNNER_COMMAND_PATH)
        else:
            wrapped_command = f"( {effective_command} ) 2>&1"
        stall_timeout = _resolve_stall_timeout(stall_timeout_override)
        stall = _configure_stall_detector(
            enable_heartbeat=config.enable_heartbeat,
            watch_log_path=None,
            stdout_percentage_delta=config.stdout_percentage_delta,
            watch_globs=[],
            sandbox_mode=sandbox_mode,
        )
        stream_broker = _run_broker_for(run_id)
        if bootstrap is not None:
            from farna.core.agent_bundle_grants import run_agent_bundle_bootstrap_fetch

            await run_agent_bundle_bootstrap_fetch(
                provider,
                provider_ref,
                bootstrap,
                timeout_seconds=min(120.0, float(sandbox_timeout)),
            )

        from farna.core.bundled_runner.policy_bundle_guard import verify_read_only_policy_bundle

        await verify_read_only_policy_bundle(
            provider,
            provider_ref,
            pin=policy_bundle_pin,
            session_factory=session_factory,
            org_id=org_uuid,
            run_id=run_id,
            phase="pre_exec",
        )

        start_time = time.monotonic()
        exec_process = await provider.exec_command_stream(
            provider_ref,
            ["bash", "-lc", wrapped_command],
            environment=sandbox_envs,
        )
        _emit_script_span_event(
            "script.command_started",
            {
                "run_id": run_id,
                "node_id": node_id,
                "command": (rendered_agent_command[:200] if sandbox_mode == "script" else "llm"),
            },
        )
        collected, timed_out, stalled = await _consume_stream(
            exec_process,
            node_id=node_id,
            sandbox_timeout=sandbox_timeout,
            stall_timeout=stall_timeout,
            stream_broker=stream_broker,
            stall_detector=stall,
            touch_heartbeat=config.enable_heartbeat,
        )
        agent_stdout_raw = "".join(data for (stream_name, data) in collected if stream_name == "stdout")
        agent_stderr_raw = "".join(data for (stream_name, data) in collected if stream_name == "stderr")
        await verify_read_only_policy_bundle(
            provider,
            provider_ref,
            pin=policy_bundle_pin,
            session_factory=session_factory,
            org_id=org_uuid,
            run_id=run_id,
            phase="post_exec",
        )
        elapsed = time.monotonic() - start_time
        # FAR-792 + FAR-811: resolve the node's effective stdout/stderr retention
        # cap early so both the envelope artifacts AND the raw-output retention
        # markers honour it (E2B parity). The org-level hard ceiling is read and
        # applied inside the helper, so the "no node can exceed the org ceiling"
        # invariant holds here exactly as on the E2B path.
        stdout_cap = await _resolve_effective_stdout_cap(config, node_def, node_id=node_id)

        # Stream error / engine-proxy drop / no exit code: RETRYABLE — never
        # a fabricated zero-exit completion (D4 acceptance criteria).
        exit_code = _classify_exec_result(
            exec_process,
            timed_out=timed_out,
            stalled=stalled,
            sandbox_mode=sandbox_mode,
            script_lease_claimed=script_lease_claimed,
            stall_timeout=stall_timeout,
            sandbox_timeout=sandbox_timeout,
            node_id=node_id,
        )
        if wrapper_used:
            await _raise_on_runner_wrapper_error(
                provider,
                provider_ref,
                exit_code=exit_code,
                stderr_tail=agent_stderr_raw[-200:],
            )

        output_json = await _read_and_validate_output(
            _OutputReadRequest(
                provider=provider,
                provider_ref=provider_ref,
                session_factory=session_factory,
                run_id=run_id,
                org_id=org_id,
                node_id=node_id,
                attempt_key=attempt_key,
                agent_stdout_raw=agent_stdout_raw,
                agent_stderr_raw=agent_stderr_raw,
                delivery_sentinel=delivery_sentinel,
                stdout_cap=stdout_cap,
                exit_code=exit_code,
                sandbox_mode=sandbox_mode,
                script_lease_claimed=script_lease_claimed,
                output_schema_json=output_schema_json,
                schema_validator_mode=schema_validator_mode,
            )
        )

        # FAR-792 / FAR-811 / FAR-879: redact BEFORE truncation, slice to the
        # effective cap, and persist the full over-cap transcripts to the
        # artifact store (side-car pointer) — extracted verbatim.
        (
            agent_stdout,
            agent_stderr,
            stdout_len,
            stderr_len,
            stdout_truncated,
            _stdout_artifact,
            _stderr_artifact,
        ) = _runner_retention_artifacts(
            node_id=node_id,
            run_id=run_id,
            org_id=org_id,
            attempt_key=attempt_key,
            agent_stdout_raw=agent_stdout_raw,
            agent_stderr_raw=agent_stderr_raw,
            stdout_cap=stdout_cap,
        )

        cost = _compute_sandbox_cost(elapsed, output_json)
        result = _shape_result(
            exit_code=exit_code,
            output_json=output_json,
            sandbox_mode=sandbox_mode,
            elapsed=elapsed,
        )
        status = result.status
        result_summary = result.result_summary
        agent_status = result.agent_status
        agent_outcome = result.agent_outcome
        changed_files = result.changed_files
        pr_url = result.pr_url
        sandbox_session_lost = result.sandbox_session_lost

        await _maybe_retain_delivery_sentinel(
            session_factory=session_factory,
            run_id=run_id,
            org_id=org_id,
            node_id=node_id,
            attempt_key=attempt_key,
            agent_stdout_raw=agent_stdout_raw,
            exit_code=exit_code,
            stdout_len=stdout_len,
            stderr_len=stderr_len,
            delivery_sentinel=delivery_sentinel,
            status=status,
            stdout_cap=stdout_cap,
        )

        return _build_sandbox_node_envelope(
            node_id=node_id,
            output=_SandboxNodeOutput(
                status=status,
                summary=result_summary,
                exit_code=exit_code,
                wall_clock_time_ms=int(elapsed * 1000),
                cost_estimate_usd=cost,
                cost_source=output_json,
                output_json=output_json,
                agent_stdout=agent_stdout,
                agent_stderr=agent_stderr,
                stdout_length=stdout_len,
                stderr_length=stderr_len,
                stdout_truncated=stdout_truncated,
                stdout_artifact=_stdout_artifact if _stdout_artifact is not None else _UNSET,
                stderr_artifact=_stderr_artifact if _stderr_artifact is not None else _UNSET,
                attempt_key=attempt_key,
                agent_status=agent_status,
                agent_outcome=agent_outcome,
                changed_files=changed_files,
                pr_url=pr_url,
                sandbox_session_lost=sandbox_session_lost,
            ),
            exclude_from_output=frozenset({"changed_files", "pr_url"}),
        )
    finally:
        # FAR-1315: settle this node's run-scoped one-PR guard slot (only if
        # the install ran above). Exception-safe and best-effort; runs BEFORE
        # ``_teardown_and_clear`` destroys the workspace, so the shim's success
        # receipt can still be HARVESTED here. SPEND EVIDENCE: harvested
        # receipt -> a CORROBORATED delivered ``pr_url`` -> the captured
        # streams (sentinel) only as a fallback when the receipt is UNKNOWN.
        # A definitive receipt=False (LIVE install + probe ran) ignores pr_url
        # and the sentinel and RELEASES this node's hold so a later flagged
        # node of the run may claim; an ABSENT/FAILED install (the shipped
        # runner image: no ``gh``) leaves the receipt meaningless rather than
        # "confirmed no create". The streams / ``pr_url`` / install status are
        # pre-bound at function scope and referenced DIRECTLY (no ``locals()``
        # string lookups); an unbound value simply contributes nothing.
        #
        # CANCELLATION (re-gate MAJOR 1): the harvest is the first await in
        # this finally and ``asyncio.CancelledError`` is a BaseException the
        # ``except Exception`` below would not catch — a cancel landing here
        # used to unwind the finally BEFORE ``_teardown_and_clear`` (leaked
        # workspace, stale dispatch marker, stranded hold). The bounded
        # harvest records the cancellation instead, teardown runs
        # UNCONDITIONALLY, and the cancellation is re-raised at the end.
        _gh_settle_cancelled = await _settle_single_pr_guard(
            armed=_single_pr_guard_armed,
            provider=provider,
            provider_ref=provider_ref,
            run_id=run_id,
            node_id=node_id,
            agent_stdout_raw=agent_stdout_raw,
            agent_stderr_raw=agent_stderr_raw,
            pr_url=pr_url,
            output_json=output_json,
            install_status=_gh_guard_install_status,
        )
        await _teardown_and_clear(
            route=route,
            session_factory=session_factory,
            state=state,
            run_id=run_id,
            org_id=org_id,
            _attempt_key=attempt_key,
            dispatch_marker_set=dispatch_marker_set,
        )
        # FAR-1315 (re-gate MAJOR 1): teardown has now run — deliver the
        # cancellation that landed during the receipt harvest.
        if _gh_settle_cancelled is not None:
            raise _gh_settle_cancelled


async def _install_single_pr_guard(provider: Any, provider_ref: str, *, run_id: str, node_id: str, provider_type: str) -> str | None:
    """Install the run-scoped one-PR ``gh`` guard on the Bundled Runner tier.

    FAR-1315: the engine's sandbox-policy step is E2B-only, so a flagged bundled
    node installs the SAME run-scoped shim here through the provider's exec
    primitive. Returns the install status (``installed`` / ``pre_planted`` /
    ``absent`` / ``failed``) for the finally's settle, and logs the outcome
    LOUDLY naming the tier.
    """
    from farna.core.pipeline_engine.sandbox_policy import install_gh_pr_guard_via_exec

    async def _guard_exec(command: list[str]) -> Any:
        return await provider.exec_command(provider_ref, command, cmd_timeout=30)

    guard_install = await install_gh_pr_guard_via_exec(
        _guard_exec,
        run_scope=run_id,
        guard_owner=node_id,
    )
    status = guard_install.status
    if status in ("absent", "failed"):
        _log.warning(
            "runner_dispatch.gh_pr_guard_unavailable: tier=%s status=%s node=%s run=%s detail=%s",
            provider_type,
            status,
            node_id,
            run_id,
            (guard_install.detail or "no detail")[:300],
        )
    elif status == "pre_planted":
        _log.warning(
            "runner_dispatch.gh_guard_run_claim_denied: tier=%s node=%s run=%s - pre-planted refusal, this node cannot create a PR (FAR-1315)",
            provider_type,
            node_id,
            run_id,
        )
    else:
        _log.info(
            "runner_dispatch.gh_pr_guard_installed: tier=%s node=%s run=%s",
            provider_type,
            node_id,
            run_id,
        )
    return status


async def _maybe_start_loop_bridge(
    state: dict[str, Any],
    *,
    provider: Any,
    provider_ref: str,
    sandbox_envs: dict[str, str],
    loop_intercept: Any,
    rendered_command: str,
    session_factory: Callable[..., Any] | None,
    org_id: Any,
    pipeline_id: Any,
    run_id: str,
    node_id: str,
) -> str | None:
    """Best-effort loop-intercept bridge (Docker packaging) — fail-open.

    The bridge server binds on the SAQ host; workspaces reach it via
    ``host.docker.internal`` on Docker (ADR 044 amendment: a setup failure
    disables the bridge for this node and NEVER blocks the dispatch).
    Returns the bridge-wrapped command, or None (no bridge).
    """
    try:
        from functools import partial

        from farna.core.check_engine import CheckEngine
        from farna.core.guardrails.loop_intercept import (
            LoopInterceptCallbackServer,
            bridge_client_source,
            load_loop_intercept_guardrails,
            persist_loop_interception_audit,
        )

        bridge_defs = await load_loop_intercept_guardrails(
            session_factory,
            org_id=org_id,
            pipeline_id=pipeline_id,
        )
        if not bridge_defs:
            return None
        bridge_server = LoopInterceptCallbackServer(
            engine=CheckEngine(),
            definitions=bridge_defs,
            config=loop_intercept,
            audit_sink=partial(
                persist_loop_interception_audit,
                session_factory=session_factory,
                org_id=str(org_id) if org_id else "",
                run_id=run_id,
                node_id=node_id,
            ),
        )
        bridge_port = await bridge_server.start()
        state["_loop_intercept_bridge_server"] = bridge_server
        await _write_file_via_exec(provider, provider_ref, "/home/user/modulo_bridge.py", bridge_client_source())
        await _write_file_via_exec(
            provider,
            provider_ref,
            "/home/user/modulo_bridge_config.json",
            json.dumps(loop_intercept.model_dump(mode="json")),
        )
        sandbox_envs["FARNA_CONTROL_BRIDGE_ENDPOINT"] = f"http://host.docker.internal:{bridge_port}"
        sandbox_envs["FARNA_CONTROL_BRIDGE_CONFIG"] = "/home/user/modulo_bridge_config.json"
        return f"python3 /home/user/modulo_bridge.py --wrap -- {rendered_command}"
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(
            "sandbox_agent.runner.loop_intercept_setup_failed",
            extra={"node_id": node_id, "run_id": run_id},
        )
        return None


async def _teardown_one_resource(
    res: Awaitable[Any],
    *,
    log_event: str,
    timeout_seconds: float | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Run one best-effort teardown step: log-and-continue on failure.

    ``asyncio.CancelledError`` is re-raised — a teardown ladder must never
    swallow a cancellation. Any other failure is logged under ``log_event``
    (with ``extra`` merged into the record) and swallowed, so the remaining
    steps still run. ``timeout_seconds`` bounds the step via
    ``asyncio.wait_for``; ``None`` awaits unbounded (matching a plain
    ``await``).
    """
    try:
        await asyncio.wait_for(res, timeout=timeout_seconds)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.exception(log_event, extra=extra)


async def _teardown_and_clear(
    *,
    route: RunnerDispatchRoute,
    session_factory: Callable[..., Any] | None,
    state: dict[str, Any],
    run_id: str,
    org_id: str,
    _attempt_key: str | None,
    dispatch_marker_set: bool,
) -> None:
    """Best-effort workspace destroy + client close + fenced marker clear."""
    provider = route.provider
    hub = route.hub
    if provider is not None:
        refs = list(getattr(provider, "_workspaces", {}).keys())
        for ref in refs:
            await _teardown_one_resource(
                provider.destroy_workspace(ref),
                log_event="runner_dispatch.workspace_destroy_failed",
                timeout_seconds=_DESTROY_TIMEOUT,
                extra={"ref": ref},
            )
        if refs:
            await _teardown_one_resource(
                provider.close(),
                log_event="runner_dispatch.provider_close_failed",
                timeout_seconds=_PROVIDER_ACLOSE_TIMEOUT,
            )
    if hub is not None:
        await _teardown_one_resource(
            hub.aclose(),
            log_event="runner_dispatch.hub_aclose_failed",
            timeout_seconds=_PROVIDER_ACLOSE_TIMEOUT,
        )
    bridge_server = state.get("_loop_intercept_bridge_server")
    if bridge_server is not None:
        await _teardown_one_resource(
            asyncio.shield(bridge_server.close()),
            log_event="runner_dispatch.loop_intercept_teardown_failed",
            timeout_seconds=_LOOP_BRIDGE_CLOSE_TIMEOUT,
        )
    if dispatch_marker_set:
        from farna.core.pipeline_engine.node_runner import _sandbox_clear_dispatch_marker

        await _teardown_one_resource(
            _sandbox_clear_dispatch_marker(
                session_factory=session_factory,
                claim_lease=state.get("_claim_lease"),
                org_id=org_id,
                run_id=run_id,
            ),
            log_event="runner_dispatch.dispatch_marker_clear_failed",
        )
    if _attempt_key:
        from farna.core.agent_bundle_grants import revoke_agent_bundle_grants_for_attempt_with_factory

        await _teardown_one_resource(
            revoke_agent_bundle_grants_for_attempt_with_factory(
                session_factory,
                org_id=org_id,
                run_id=run_id,
                attempt_id=_attempt_key,
                reason="node_completed",
            ),
            log_event="runner_dispatch.agent_bundle_grant_revoke_failed",
        )
