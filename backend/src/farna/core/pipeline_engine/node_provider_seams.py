"""RuntimeProvider seam adapters extracted from :mod:`node_runner` (FAR-3163).

The log-tail, isolation, file-I/O, profile-resolution and dispatch provider
seams (plus the ABC-mediated dispatch handle) live here so ``node_runner`` can
keep shrinking. Dependency direction is strictly one-way:

    node_runner_common  <-  node_provider_seams  <-  node_runner

This module MUST NOT import from :mod:`node_runner` - that would recreate the
cycle the extraction exists to remove. Every shared low-level helper it needs
(``_parse_uuid_opt``, ``_runner_binding_env_profile_id``, ``_SANDBOX_LOG_PATH``,
``_path_matches_any_glob``, ``_refuse_e2b_probe_when_air_gapped``, ``_log``)
comes from :mod:`farna.core.pipeline_engine.node_runner_common``, and
``node_runner`` re-exports every public seam name below so existing importers
and monkeypatch string targets resolve against this module.

Pure move: the function bodies are byte-for-byte the pre-extraction versions.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from farna.core.air_gap import AirGapProbeRefusedError
from farna.core.pipeline_engine.node_runner_common import (
    _SANDBOX_LOG_PATH,
    _log,
    _parse_uuid_opt,
    _path_matches_any_glob,
    _refuse_e2b_probe_when_air_gapped,
    _runner_binding_env_profile_id,
)
from farna.core.pipeline_engine.sandbox_errors import SandboxTierRefusedError
from farna.core.runtime_provider import WorkspaceMetrics
from farna.core.secret_patterns import mask_secret_values_in_text

if TYPE_CHECKING:
    from farna.core.runtime_provider import (
        RuntimeProvider,
        WorkspaceFileInfo,
        WorkspaceSpec,
    )

type _RuntimeProviderOrNone = "RuntimeProvider | None"


#: Probe-operation labels for the FAR-2977 air-gap refusal. One per probe
#: entrypoint so ``AirGapProbeRefusedError`` names exactly what was attempted.
_PROBE_OP_LOG_TAIL = "log tail"
_PROBE_OP_READ_FILE = "read file"
_PROBE_OP_WRITE_FILE = "write file"
_PROBE_OP_FILE_STAT = "file stat"
_PROBE_OP_FILE_LIST = "file listing"


def _build_log_tail_provider(api_key: str) -> _RuntimeProviderOrNone:
    """Build the E2B RuntimeProvider for the sandbox log probe (FAR-1050 R1).

    A dedicated seam so unit tests can substitute a
    ``FakeRuntimeProvider`` without touching the hub. Returns ``None`` when
    the provider cannot be constructed (never raises) — the caller maps that
    to an empty tail, matching the legacy probe's fail-open contract.
    """
    from farna.composition_root.selection import select_registered_execution_environment_provider
    from farna.core.runtime_provider.hub import RuntimeProviderHub

    try:
        provider_hub = RuntimeProviderHub()
        provider_hub.initialise({"e2b": {"type": "e2b", "api_key": api_key}})
    except Exception:
        return None
    return select_registered_execution_environment_provider(provider_hub, "e2b")


async def _read_log_tail_via_provider(
    sandbox_id: str | None,
    *,
    max_bytes: int = 6000,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> str:
    """Read the workspace log tail via the ``read_log_tail`` ABC primitive (FAR-1050 R1).

    The only log-probe path since FAR-1050 R6 retired the legacy urllib
    helper. Resolves the key through the runtime bridge /
    ``FARNA_CONTROL_E2B_API_KEY`` (override then env var), then the legacy
    ``E2B_API_KEY`` env var; empty on no key. Never raises — provider build
    failure, provider error and fetch failure all yield ``""`` (
    ``CancelledError`` propagates).

    FAR-1051: ``provider_type`` (the run's bound profile's declared type)
    selects a non-E2B provider through the hub, so a ``kubernetes`` dispatch
    reads its pod log tail through the same probe; the never-raises contract
    is unchanged on both arms (an unregistered provider degrades this
    best-effort probe to ``""`` — the probe is diagnostics, never
    enforcement).

    ``borrowed_provider`` (FAR-1051 follow-up): the dispatch's own
    already-resolved provider. When given (profile arm), it is reused and
    NEVER closed here; when the seam builds one, it closes it in the
    ``finally`` below so a probe can never leak a client. The legacy E2B
    arm ignores it entirely (unchanged).

    Credential scrubbing: the returned tail is a LIVE WORKSPACE LOG — the
    sandbox runs with ``GITHUB_TOKEN`` (a PAT) and a per-run egress broker
    token injected (host-side provider credentials never enter the container),
    and agent ``git push``/``clone``/``gh`` output routinely embeds tokenized
    URLs (``https://x-access-token:<PAT>@github.com/...``). Every
    consumer persists this value (``sandbox_log_tail`` on the node telemetry /
    retention markers, and inside the no-output error message), so it is
    masked HERE at the single capture seam with the canonical value masker,
    which covers tokenized URLs and the canonical token formats before any
    consumer persists the tail. It is NOT identical to the cancel path's
    ``_redact_raw_output``: that remains a BROADER downstream scrub because it
    also masks bare ``x-access-token:`` / ``token=`` labels this value masker
    does not match outside a URL. The two passes are idempotent, so masking a
    clean or already-redacted tail is a no-op and the existing cancel-path
    scrub remains safe.

    FAR-2977: when air-gap mode is ON this raises ``AirGapProbeRefusedError``
    for the E2B route BEFORE a provider is built or contacted — the one
    exception to the never-raises contract, and deliberate: an E2B log probe
    is external vendor contact the air-gap promise forbids. OFF mode and every
    non-E2B route keep the never-raises contract unchanged.
    """
    if not isinstance(sandbox_id, str) or not sandbox_id:
        return ""
    _refuse_e2b_probe_when_air_gapped(_PROBE_OP_LOG_TAIL, sandbox_id, provider_type)
    if not _is_legacy_e2b_route(provider_type):
        profile_provider: RuntimeProvider | None = None
        try:
            profile_provider = borrowed_provider if borrowed_provider is not None else _build_profile_provider(str(provider_type))
            profile_raw = await profile_provider.read_log_tail(sandbox_id, max_bytes=max_bytes)
        except asyncio.CancelledError:
            raise
        except Exception:
            return ""
        finally:
            if borrowed_provider is None:
                await _close_seam_provider(profile_provider)
        return mask_secret_values_in_text(bytes(profile_raw).decode("utf-8", errors="replace"))
    from farna.core.runtime_config.key_bridge import get_e2b_api_key

    api_key = get_e2b_api_key() or os.environ.get("E2B_API_KEY")
    if not api_key:
        return ""
    try:
        provider = _build_log_tail_provider(api_key)
        if provider is None:
            return ""
        raw = await provider.read_log_tail(sandbox_id, max_bytes=max_bytes)
        return mask_secret_values_in_text(raw.decode("utf-8", errors="replace"))
    except Exception:
        return ""


async def _read_diagnostic_log_tail_via_provider(
    sandbox_id: str | None,
    *,
    max_bytes: int = 6000,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> str:
    """Best-effort log-tail fetch for DIAGNOSTIC / terminal paths (FAR-2977).

    :func:`_read_log_tail_via_provider` is an ENFORCEMENT seam: under air-gap
    mode it raises ``AirGapProbeRefusedError`` for the E2B route before any
    vendor contact. A diagnostic caller must never let that typed refusal mask
    its own terminal classification — a stall/timeout must stay the retryable
    ``SandboxNodeFailedError``, an invalid-output / schema failure must keep
    its own error class, and a generic dispatch failure must not be replaced by
    the refusal. This wrapper therefore catches the refusal and degrades to
    ``""``, exactly the never-raises contract those paths already relied on for
    every other provider failure. The air-gap promise still holds: the refusal
    fires BEFORE the seam would contact the vendor, so no external call escapes.

    Enforcement paths that must surface the refusal (the direct probe seams and
    their tests) keep calling :func:`_read_log_tail_via_provider`.
    """
    try:
        return await _read_log_tail_via_provider(
            sandbox_id,
            max_bytes=max_bytes,
            provider_type=provider_type,
            borrowed_provider=borrowed_provider,
        )
    except AirGapProbeRefusedError:
        return ""


def _build_isolation_provider(api_key: str) -> _RuntimeProviderOrNone:
    """FAR-1050 R3 isolation: build the E2B RuntimeProvider.

    Sibling seam of :func:`_build_log_tail_provider` — delegates to it so
    the hub-construction logic exists once, while giving the isolation path
    its own test-substitutable injection point. Returns ``None`` when the
    provider cannot be constructed — the caller fails CLOSED (isolation is
    enforcement-critical), never open.
    """
    return _build_log_tail_provider(api_key)


async def _apply_isolation_via_provider(
    sandbox_id: str | None,
    *,
    org_id: str | None,
    run_id: str | None,
    read_only: bool,
    git_credentials: str | None,
    egress_policy: str | None,
    egress_allowlist: list[dict[str, Any]] | None,
    allowed_hosts: dict[str, str] | None = None,
    command_timeout: float = 60.0,
    single_pr_per_run: bool = False,
    guard_owner: str | None = None,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> str | None:
    """FAR-1050 R3: enforce the sandbox policy via ``apply_isolation`` (ADR 040).

    FAR-1315: returns the one-PR guard's INSTALL STATUS as reported by the
    provider (``installed``/``pre_planted``/``absent``/``failed``) or ``None``
    when no guard was armed — the dispatch ``finally`` threads it into
    ``settle_run_pr_guard`` so a receipt probe against a path no shim ever
    wrote is UNKNOWN, never "confirmed no create".

    The single enforcement path since FAR-1050 R6 retired the engine-side
    ``apply_sandbox_policy(sandbox, ...)`` invocation.

    FAR-1051 provider resolution: ``provider_type`` is the run's bound
    environment profile's declared type. ``None``/``"e2b"`` is the legacy
    profile-less route and resolves EXACTLY as before (key resolution
    mirrors the enforcement gate: runtime bridge / ``FARNA_CONTROL_E2B_API_KEY``
    (override then env var), then the legacy ``E2B_API_KEY`` env var). Any
    other declared type resolves through the composition root, so a
    ``kubernetes`` profile reaches the Kubernetes provider — and an
    unregistered one fails closed with :class:`UnboundSlotError` naming the
    unbound execution-environment slot and requirement (carrying the hub's
    remediation through ``ProviderNotConfiguredError`` as its cause), never a
    fallback to E2B or local.

    ``borrowed_provider`` (FAR-1051 follow-up): the dispatch's own
    already-resolved provider. On the profile arm it is reused when given
    (one provider per dispatch, closed by the dispatch's ``finally``); when
    this seam builds its own, it closes that one in its own ``finally``
    below — a built provider is never left to GC. The legacy arm ignores
    the argument entirely (its historical behaviour is untouched).

    Failure semantics at this invocation point:
      - enforcement-critical step failures propagate UNCHANGED (the same
        exception the legacy path raises at this spot — parity);
      - a capability refusal (``ProviderCapabilityUnsupportedError`` — the
        ABC default on a non-overriding provider) maps to
        :class:`SandboxTierRefusedError`, carrying the existing TERMINAL
        named code ``sandbox.tier_refused`` — a deterministic refusal must
        never retry-loop (ADR 040);
      - no key / provider build failure / missing sandbox id fail CLOSED as
        the same tier refusal (isolation is enforcement-critical: never
        silently skipped), while an unregistered profile provider fails
        CLOSED as the typed :class:`UnboundSlotError` naming the slot and
        requirement.

    FAR-1273: ``single_pr_per_run`` (optional, default ``False`` — existing
    callers unaffected) rides the TYPED ``IsolationPolicy`` to the E2B
    provider's ``apply_isolation``, which threads it into
    ``apply_sandbox_policy`` for the one-PR-per-run ``gh`` guard. The
    ``IsolationPolicy`` is the SINGLE carrier: the pre-FAR-1273
    ``workspace_metadata`` sentinel key is deleted, and ``spec`` here carries
    workspace attribution only.

    FAR-1315: ``guard_owner`` (optional, default ``None`` — the node id at the
    call site) rides the same carrier into the run ledger, so a SECOND flagged
    node of the same run is denied a fresh claimable marker and installs a
    pre-planted refusal instead.
    """
    from farna.core.runtime_config.key_bridge import get_e2b_api_key
    from farna.core.runtime_provider import (
        IsolationPolicy,
        ProviderCapabilityUnsupportedError,
        WorkspaceSpec,
    )

    if not isinstance(sandbox_id, str) or not sandbox_id:
        raise SandboxTierRefusedError("sandbox isolation requires the dispatch sandbox id")
    # FAR-1051: tracks a provider THIS call built (profile arm, no borrowed
    # handle) so its ``finally`` disposes it. ``None`` on the legacy arm and
    # whenever the dispatch's own provider is borrowed — neither is ever
    # closed here.
    _seam_built_provider: RuntimeProvider | None = None
    if _is_legacy_e2b_route(provider_type):
        api_key = get_e2b_api_key() or os.environ.get("E2B_API_KEY")
        provider = _build_isolation_provider(api_key) if api_key else None
        if provider is None:
            raise SandboxTierRefusedError("sandbox isolation could not resolve the E2B runtime provider (set FARNA_CONTROL_E2B_API_KEY and restart)")
    elif borrowed_provider is not None:
        # FAR-1051: reuse the dispatch's already-resolved provider — no hub
        # build per policy step; the dispatch's finally closes it.
        provider = borrowed_provider
    else:
        # FAR-1051: selected by the composition root for the profile's own
        # provider type. UnboundSlotError (naming the slot and requirement,
        # carrying the hub remediation as cause) propagates unchanged; the
        # selected provider (when selection succeeds) is closed below.
        _seam_built_provider = _build_profile_provider(str(provider_type))
        provider = _seam_built_provider
    # WorkspaceSpec requires profile/org UUIDs; a session-factory-less
    # dispatch has no bound profile (unit tests / direct dispatch), so the
    # missing ids fall back to the nil UUID. E2B's apply_isolation does not
    # read spec (the controls and the guard flag ride in policy) — slice R4
    # may tighten this once dispatch moves through create_workspace(spec).
    spec = WorkspaceSpec(
        environment_profile_id=_runner_binding_env_profile_id() or uuid.UUID(int=0),
        organisation_id=_parse_uuid_opt(org_id) or uuid.UUID(int=0),
        run_id=_parse_uuid_opt(run_id),
        egress_policy=egress_policy,
    )
    policy = IsolationPolicy(
        read_only=read_only,
        git_credentials=git_credentials,
        egress_policy=egress_policy,
        egress_allowlist=egress_allowlist,
        allowed_hosts=allowed_hosts,
        command_timeout=command_timeout,
        single_pr_per_run=single_pr_per_run,
        guard_owner=guard_owner,
    )
    try:
        return await provider.apply_isolation(sandbox_id, spec, policy)
    except asyncio.CancelledError:
        raise
    except ProviderCapabilityUnsupportedError as exc:
        raise SandboxTierRefusedError(f"Runtime provider refused in-sandbox isolation for sandbox {sandbox_id}: {exc}") from exc
    finally:
        if _seam_built_provider is not None:
            # FAR-1051 client lifecycle: dispose the per-call provider on
            # EVERY exit (success, mapped refusal, unexpected failure) —
            # bounded and best-effort, never masking the result above.
            await _close_seam_provider(_seam_built_provider)


def _build_file_io_provider(api_key: str) -> _RuntimeProviderOrNone:
    """FAR-1050 R2b file I/O: build the E2B RuntimeProvider.

    Sibling seam of :func:`_build_isolation_provider` — delegates to
    :func:`_build_log_tail_provider` so the hub-construction logic exists
    once while giving the file-I/O path its own test-substitutable
    injection point (a test patches THIS name to substitute a fake
    provider without disturbing the R1/R3 seams). Returns ``None`` when the
    provider cannot be constructed (never raises) — the caller maps that to
    a typed failure rather than silently degrading to ``sandbox.files``.
    """
    return _build_log_tail_provider(api_key)


async def _file_io_provider_for(  # NOSONAR S7503 - async seam, see docstring
    sandbox_id: str | None,
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> "tuple[RuntimeProvider, str]":
    """Resolve ``(provider, provider_ref)`` for a file call (FAR-1050 R2b).

    Fails CLOSED: a missing/blank dispatch sandbox id, a missing E2B
    credential, or a provider-construction failure raises
    :class:`RuntimeProviderError` — there is no legacy ``sandbox.files``
    handle to fall back to (FAR-1050 R6 deleted it). Key resolution mirrors
    the R1/R3 helpers (runtime bridge / ``FARNA_CONTROL_E2B_API_KEY``, then the
    legacy ``E2B_API_KEY`` env var).

    FAR-1051: ``provider_type`` is the run's bound profile's declared type
    (``None``/``"e2b"`` = the legacy route, unchanged above). Another
    declared type is selected by the composition root, so file I/O reaches
    that provider; an unregistered one fails closed with
    :class:`UnboundSlotError` naming the slot and requirement (and carrying
    the hub's remediation as cause) — never a fallback to E2B or local.

    ``borrowed_provider`` (FAR-1051 follow-up): the dispatch's OWN
    already-resolved provider, threaded in by ``_sandbox_agent_impl`` so a
    profile-typed file call reuses ONE provider for the whole dispatch
    instead of building a hub per call. Only consulted on the profile arm
    (the legacy E2B arm is byte-for-byte unchanged); ownership stays with
    the caller — a borrowed provider is never closed here.

    Kept ``async`` deliberately (Sonar S7503): it is a provider SEAM — every
    caller awaits it and tests patch it with an async seam — so converting it
    to a plain function would ripple through the dispatch/test contract for no
    behavioural gain. The body itself performs no I/O.
    """
    from farna.core.runtime_config.key_bridge import get_e2b_api_key
    from farna.core.runtime_provider import RuntimeProviderError

    if not isinstance(sandbox_id, str) or not sandbox_id:
        raise RuntimeProviderError("sandbox file I/O requires the dispatch sandbox id")
    if not _is_legacy_e2b_route(provider_type):
        if borrowed_provider is not None:
            return borrowed_provider, sandbox_id
        return _build_profile_provider(str(provider_type)), sandbox_id
    api_key = get_e2b_api_key() or os.environ.get("E2B_API_KEY")
    provider = _build_file_io_provider(api_key) if api_key else None
    if provider is None:
        raise RuntimeProviderError("sandbox file I/O could not resolve the E2B runtime provider (set FARNA_CONTROL_E2B_API_KEY and restart)")
    return provider, sandbox_id


@asynccontextmanager
async def _file_io_provider_session(
    sandbox_id: str | None,
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> AsyncIterator["tuple[RuntimeProvider, str]"]:
    """Yield ``(provider, ref)`` for ONE file call, disposing what it built.

    FAR-1051 client lifecycle: on a profile-declared route the session either
    BORROWS the dispatch's already-resolved provider (no hub build; the
    dispatch's ``finally`` closes it) or builds one per call — in which case
    THIS scope owns it and closes it on exit, so a per-tick probe can never
    leak a client. The legacy E2B arm never closes (historical behaviour,
    unchanged): its per-call key-based provider is owned exactly as before.
    """
    provider, ref = await _file_io_provider_for(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    )
    owns_provider = borrowed_provider is None and not _is_legacy_e2b_route(provider_type)
    try:
        yield provider, ref
    finally:
        if owns_provider:
            await _close_seam_provider(provider)


async def _write_file_via_provider(
    sandbox_id: str | None,
    path: str,
    content: str,
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> None:
    """ABC write prim (FAR-1050 R2b), replacing ``sandbox.files.write(path, content)``.

    Text is UTF-8 encoded for the bytes-typed ABC primitive (same encoding
    the SDK applies to the ``str`` the legacy arm passes). The caller keeps
    its ``asyncio.wait_for`` bound, so the I/O timeout threading is
    identical on both arms. ``provider_type`` (FAR-1051) selects the
    profile's provider exactly as :func:`_file_io_provider_for` documents.

    FAR-2977: air-gap mode ON refuses this E2B-route write BEFORE a provider
    is built or contacted (``AirGapProbeRefusedError``); OFF mode and every
    non-E2B route are unchanged.
    """
    _refuse_e2b_probe_when_air_gapped(_PROBE_OP_WRITE_FILE, sandbox_id, provider_type)
    async with _file_io_provider_session(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    ) as (provider, ref):
        await provider.write_file(ref, path, content.encode("utf-8"))


async def _read_file_via_provider(
    sandbox_id: str | None,
    path: str,
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> str:
    """ABC read prim (FAR-1050 R2b), replacing ``sandbox.files.read(path, format="text")``.

    Decodes the primitive's bytes the way the SDK's text read does (UTF-8,
    replacement on undecodable input) so both arms hand downstream code the
    same ``str`` type and the same length semantics. ``provider_type``
    (FAR-1051) selects the profile's provider.

    FAR-2977: air-gap mode ON refuses this E2B-route read BEFORE a provider
    is built or contacted (``AirGapProbeRefusedError``); OFF mode and every
    non-E2B route are unchanged.
    """
    _refuse_e2b_probe_when_air_gapped(_PROBE_OP_READ_FILE, sandbox_id, provider_type)
    async with _file_io_provider_session(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    ) as (provider, ref):
        data = await provider.read_file(ref, path)
    return bytes(data).decode("utf-8", errors="replace")


async def _exec_command_via_provider(
    sandbox_id: str | None,
    command: list[str],
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
    cmd_timeout: int = 30,
) -> Any:
    """Run one bounded collect-then-return command through the dispatch provider.

    Used by runner-runtime preflight probes (wrapper/bootstrapper/node/python3)
    on the provider-mediated sandbox path. Fails closed when no provider can be
    resolved (same contract as the file-I/O seams); the caller maps transport
    failures and a non-zero exit to ``bootstrap.runtime_missing``.
    """
    _refuse_e2b_probe_when_air_gapped("command preflight", sandbox_id, provider_type)
    async with _file_io_provider_session(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    ) as (provider, ref):
        return await provider.exec_command(ref, list(command), cmd_timeout=cmd_timeout)


async def _get_info_via_provider(
    sandbox_id: str | None,
    path: str | None,
    *,
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> "WorkspaceFileInfo":
    """ABC stat prim (FAR-1050 R2b), replacing ``sandbox.files.get_info(path)``.

    The returned :class:`WorkspaceFileInfo` carries ``.size``, which is the
    only field the probe call sites read off the legacy SDK entry too.
    ``path`` is typed ``str | None`` because the watch-log probe is
    addressed by an optional node setting; a missing path fails the same
    way the legacy SDK call would (the probe's ``except Exception`` turns
    it into a quiet probe failure). ``provider_type`` (FAR-1051) selects
    the profile's provider exactly as :func:`_file_io_provider_for` documents.

    FAR-2977: air-gap mode ON refuses this E2B-route stat BEFORE a provider is
    built or contacted (``AirGapProbeRefusedError``).
    """
    from farna.core.runtime_provider import RuntimeProviderError

    _refuse_e2b_probe_when_air_gapped(_PROBE_OP_FILE_STAT, sandbox_id, provider_type)
    async with _file_io_provider_session(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    ) as (provider, ref):
        if not isinstance(path, str) or not path:
            raise RuntimeProviderError("sandbox file I/O stat requires a non-empty path")
        return await provider.get_info(ref, path)


async def _list_fs_entries_via_provider(
    sandbox_id: str | None,
    path: str,
    *,
    watch_log_path: str | None,
    watch_globs: list[str],
    provider_type: str | None = None,
    borrowed_provider: _RuntimeProviderOrNone = None,
) -> "list[WorkspaceFileInfo]":
    """ABC list prim (FAR-1050 R2b), replacing the watchdog's ``sandbox.files.list`` probe.

    ``list_files`` yields full child paths only, while the fs tracker reads
    ``path`` + ``size`` off each row (its stat key is ``(mtime, size)``, and
    neither the legacy SDK entry nor the ABC model exposes ``mtime`` — the
    legacy key's mtime component is ``None`` too), so size is resolved per
    entry through ``get_info``.

    Only rows the tracker would keep are statted: the log-path exclusions
    and the watch-glob filter run first, so a broad listing costs one stat
    per *matching* entry instead of one per child. Rows the tracker
    discards are simply absent from the returned list, which leaves
    ``seen`` (and the prune that consumes it) identical to the legacy arm.
    A listing or stat failure propagates to the caller's existing
    probe-failure handling. ``provider_type`` (FAR-1051) selects the
    profile's provider; ``borrowed_provider`` threads the dispatch's own
    provider through the per-call session (see
    :func:`_file_io_provider_session`).

    FAR-2977: air-gap mode ON refuses this E2B-route listing BEFORE a provider
    is built or contacted (``AirGapProbeRefusedError``).
    """
    _refuse_e2b_probe_when_air_gapped(_PROBE_OP_FILE_LIST, sandbox_id, provider_type)
    async with _file_io_provider_session(
        sandbox_id,
        provider_type=provider_type,
        borrowed_provider=borrowed_provider,
    ) as (provider, ref):
        paths = await provider.list_files(ref, path)
        entries: list[WorkspaceFileInfo] = []
        for raw_path in paths:
            if not isinstance(raw_path, str):
                continue
            if raw_path == _SANDBOX_LOG_PATH or (watch_log_path and raw_path == watch_log_path):
                continue
            if not _path_matches_any_glob(raw_path, watch_globs):
                continue
            entries.append(await provider.get_info(ref, raw_path))
    return entries


def _is_legacy_e2b_route(provider_type: str | None) -> bool:
    """True for the legacy / profile-less E2B dispatch route (FAR-1051).

    Every provider seam in this module keeps its EXACT pre-FAR-1051
    behaviour on this route (key-based E2B resolution, the same refusal
    messages); only a profile that declares a different ``provider_type``
    (``kubernetes`` today) takes the hub-resolved arm.
    """
    from farna.core.runner_capacity import RUNNER_PROVIDER_E2B

    return not provider_type or provider_type == RUNNER_PROVIDER_E2B


@dataclass(frozen=True)
class _ProfileTypeRef:
    """Minimal profile view consumed by composition-root binding selection (FAR-1051).

    Selection reads only ``provider_hint`` and ``provider_type`` off a profile
    (ADR 029), so a dispatch seam that knows just the profile's DECLARED type
    passes this to :func:`farna.composition_root.selection.select_execution_environment_provider`
    instead of re-loading the row. Selection (not this seam) resolves the
    binding through the hub: an unregistered known type fails closed as
    :class:`UnboundSlotError` naming the slot and requirement with the hub's
    remediation cause, and an unrecognised type is preserved as that cause.
    """

    provider_type: str
    provider_hint: str | None = None


def _build_profile_provider(provider_type: str) -> "RuntimeProvider":
    """Select a profile-declared ``provider_type`` binding through the composition root (FAR-1051).

    No silent fallback: selection is owned by the composition root, which
    resolves ``profile_type`` through :meth:`RuntimeProviderHub.resolve` and
    fails closed with :class:`UnboundSlotError` naming the unbound required
    execution-environment slot and its requirement when no provider is
    registered — never another provider, never ``local``. The hub is per-call
    (the same shape the Docker route and the E2B arm use); its other
    registrations hold no external resources until used, so the returned
    provider is the only handle the dispatch disposes.

    Caller owns the result: every seam that builds through this helper either
    hands the provider back to the dispatch (which closes it) or closes it
    itself in a ``finally`` via :func:`_close_seam_provider` — a profile-typed
    seam must never build a provider it does not dispose (FAR-1051 follow-up).
    """
    from farna.composition_root.selection import select_execution_environment_provider
    from farna.core.runtime_provider import ProviderNotConfiguredError, build_hub

    return cast(
        "RuntimeProvider",
        select_execution_environment_provider(
            _ProfileTypeRef(provider_type),
            hub=build_hub(),
            unbound_error_types=(ProviderNotConfiguredError,),
        ),
    )


# Bound for a seam-built provider's close (FAR-1051 client lifecycle): the
# dispose only releases the client the seam opened (no workspace teardown —
# a seam-built provider never created one), so it must be quick AND bounded;
# a hung backend cannot stall the caller's own result.
_SEAM_PROVIDER_CLOSE_TIMEOUT = 30.0


async def _close_seam_provider(provider: _RuntimeProviderOrNone) -> None:
    """Close a provider a seam built for its own single call (FAR-1051).

    Best-effort per the ABC ``close()`` contract: a failure is logged and
    never masks the operation whose ``finally`` is running, and a
    ``CancelledError`` propagates (it is already unwinding). A borrowed
    provider (the dispatch's own) is NEVER passed here — the dispatch's
    finally disposes that one.
    """
    if provider is None:
        return
    try:
        await asyncio.wait_for(provider.close(), timeout=_SEAM_PROVIDER_CLOSE_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.debug("sandbox_agent.seam_provider_close_failed", exc_info=True)


async def _build_dispatch_provider(  # NOSONAR S7503 - async seam, see docstring
    provider_type: str | None = None,
) -> _RuntimeProviderOrNone:
    """FAR-1050 R4 dispatch: resolve the run's RuntimeProvider.

    Builds a PER-DISPATCH fresh hub through :func:`build_hub` — the same
    shape the Docker route uses in ``resolve_sandbox_dispatch_route`` — and
    returns the provider for the run's profile type. The legacy route
    (``provider_type`` unset / ``"e2b"`` — the profile-less default) returns
    the hub's registered ``e2b`` provider, or ``None`` when it is not
    registered (no ``FARNA_CONTROL_E2B_API_KEY`` / runtime override) or the hub
    cannot be constructed; the caller fails CLOSED with a typed error rather
    than silently falling back to ``AsyncSandbox.create``.

    FAR-1051: any OTHER declared type resolves through
    :func:`_build_profile_provider`, which fails closed with
    :class:`UnboundSlotError` (naming the unbound execution-environment slot
    and requirement, with the hub's remediation as the cause) instead of
    returning ``None`` — a ``kubernetes`` profile must never fall back to E2B
    (or to local) when its provider is unregistered.

    Test seam: unit tests substitute a ``FakeRuntimeProvider`` by patching
    THIS name (the hub is never constructed in that case). The ephemeral
    hub's other registrations hold no external resources until used, so the
    returned provider is the only handle the dispatch needs to dispose.

    Kept ``async`` deliberately (Sonar S7503): it is a dispatch SEAM — the
    create/stream call sites await it and the test bridge patches it with an
    async seam — so converting it to a plain function would ripple through the
    dispatch/test contract for no behavioural gain. The body only builds a hub.
    """
    if not _is_legacy_e2b_route(provider_type):
        return _build_profile_provider(str(provider_type))
    from farna.composition_root.selection import select_registered_execution_environment_provider
    from farna.core.runtime_provider import build_hub

    try:
        provider_hub = build_hub()
    except Exception:
        _log.warning("sandbox_agent.dispatch_hub_build_failed", exc_info=True)
        return None
    return select_registered_execution_environment_provider(provider_hub, "e2b")


def _require_dispatch_provider(provider: _RuntimeProviderOrNone) -> "RuntimeProvider":
    """Narrow a resolved dispatch provider, failing CLOSED when it is missing.

    The ``None`` case is already refused at resolution time; this helper keeps
    that refusal typed AND gives the type-checker a non-Optional handle at the
    create / stream call sites (a dispatch must never reach them with
    no provider — there is no direct-path fallback (FAR-1050 R6 deleted it)).
    """
    from farna.core.runtime_provider import RuntimeProviderError

    if provider is None:
        raise RuntimeProviderError("FAR-1050 dispatch could not resolve the E2B runtime provider (set FARNA_CONTROL_E2B_API_KEY and restart) — refusing to provision without a provider")
    return provider


def _require_dispatch_spec(spec: "WorkspaceSpec | None") -> "WorkspaceSpec":
    """Narrow the dispatch create spec (built just above the create loop)."""
    from farna.core.runtime_provider import RuntimeProviderError

    if spec is None:
        raise RuntimeProviderError("FAR-1050 dispatch create spec was not built before create")
    return spec


def _map_agent_text_for_provider(provider: _RuntimeProviderOrNone, provider_ref: str, text: str) -> str:
    mapper = getattr(type(provider), "map_agent_text", None)
    if callable(mapper):
        return str(mapper(provider, provider_ref, text))
    return text


def _map_agent_command_for_provider(provider: _RuntimeProviderOrNone, provider_ref: str, text: str) -> str:
    mapper = getattr(type(provider), "map_agent_command", None)
    if callable(mapper):
        return str(mapper(provider, provider_ref, text))
    return text


def _map_agent_path_for_provider(provider: _RuntimeProviderOrNone, provider_ref: str, path: str) -> str:
    mapper = getattr(type(provider), "map_agent_path", None)
    if callable(mapper):
        return str(mapper(provider, provider_ref, path))
    return path


def _register_workspace_input_dests_for_provider(provider: _RuntimeProviderOrNone, provider_ref: str, workspace_inputs: Any) -> None:
    mapper = getattr(type(provider), "map_workspace_input_dest", None)
    if not callable(mapper):
        return
    from farna.core.runtime_provider import RuntimeProviderError
    from farna.core.runtime_provider.workspace_layout import InvalidManagedInputDestError, canonicalise_managed_input_dest

    for inp in workspace_inputs:
        dest = getattr(inp, "dest", None)
        if not isinstance(dest, str) or not dest:
            continue
        try:
            canonical = canonicalise_managed_input_dest(dest)
        except InvalidManagedInputDestError as exc:
            raise RuntimeProviderError(f"Managed workspace input destination {dest!r} is not a safe run directory subdirectory: {exc.detail}") from None
        mapper(provider, provider_ref, canonical)


class _ProviderCommands:
    """``sandbox.commands`` stand-in on the FAR-1050 R4 dispatch path.

    Exposes ONLY the collect-then-return ``run(script, timeout=...)`` shape the
    duck-typed workspace-input helpers call (T10 ``provision_workspace_inputs_
    in_sandbox`` and ``detect_workspace_input_drift``), routed through the ABC's
    ``exec_command``. A non-zero exit RAISES, matching the E2B SDK behaviour
    those helpers rely on (``commands.run`` raises ``CommandExitException``) —
    the ABC returns an ``ExecResult`` instead, so without this the helper would
    silently accept a failed clone.
    """

    def __init__(self, provider: "RuntimeProvider", provider_ref: str) -> None:
        self._provider = provider
        self._provider_ref = provider_ref

    async def run(
        self,
        command: str,
        *,
        # mirrors the E2B SDK sandbox.commands.run signature the T10 helpers call;
        # S7483 accepted - this duck-typed stand-in has no timeout context manager.
        timeout: float | None = None,  # noqa: ASYNC109  # NOSONAR
        background: bool = False,
        **_kwargs: Any,
    ) -> Any:
        if background:
            # The streaming start is dispatched through ``exec_command_stream``
            # at the T3 gate; a background request on this handle is a bug, not
            # a downgrade path.
            raise RuntimeError("background command start is dispatched through exec_command_stream (FAR-1050 R4)")
        # Route the command string through the provider's own shell seam when
        # it declares one (the OS-sandboxed local runner picks cmd.exe on
        # Windows / bash-or-sh on POSIX). Only providers without that seam keep
        # the historical container-shaped ``bash -c`` wrap (a container image
        # always ships bash — a bare host is not guaranteed to).
        shell_builder = getattr(self._provider, "sandbox_shell_argv", None)
        # FAR-1470 (fallback arm): bash, not sh — ``sh`` on the sandbox image is
        # dash (no ``pipefail``), which aborted every ``agent_commands`` script
        # that started with ``set -euo pipefail``. bash is a superset of sh for
        # the POSIX helper scripts routed through here.
        if callable(shell_builder):
            argv = shell_builder(self._provider_ref, command, log_path=None)
        else:
            mapped_command = _map_agent_command_for_provider(self._provider, self._provider_ref, command)
            argv = ["bash", "-c", mapped_command]
        result = await self._provider.exec_command(
            self._provider_ref,
            argv,
            cmd_timeout=int(timeout) if timeout else None,
        )
        if result.exit_code != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"command exited with code {result.exit_code}" + (f": {detail[:500]}" if detail else ""))
        return result


class _ProviderMediatedHandle:
    """The ABC-mediated sandbox handle the FAR-1050 R4 dispatch holds.

    Presents the subset of the legacy ``AsyncSandbox`` surface the dispatch
    body and its duck-typed helpers consume, with every method routed through
    the :class:`RuntimeProvider` ABC:

    - ``sandbox_id`` — the provider ref returned by ``create_workspace``;
    - ``kill(...)`` — ``destroy_workspace`` (T5 budget + stall kills);
    - ``commands.run(script, timeout=...)`` — ``exec_command`` (T10 workspace
      inputs + drift probe);
    - ``get_metrics()`` — the ABC's ``get_metrics`` primitive (FAR-1050 R6,
      the ADR 040 metrics-gap close): the resource-cap killer polls it, so
      ``resource_limits`` are enforced on this path exactly as on the
      legacy SDK handle when the provider implements the primitive. A
      provider that does not implement it refuses with the typed
      ``ProviderCapabilityUnsupportedError``, which the watchdog turns into
      its explicit, once-per-dispatch
      ``sandbox_agent.resource_caps_not_enforced_via_provider`` warning —
      fail open, never a crash.

    Deliberately ABSENT: ``files`` (every file site is gated onto the ABC
    primitives by FAR-1050 R2b). Touching ``files`` therefore means only
    one thing: a call site that still expects the deleted legacy surface,
    which must be loud, never a silent downgrade.
    """

    def __init__(self, provider: "RuntimeProvider", provider_ref: str) -> None:
        self._provider = provider
        self.sandbox_id = provider_ref
        self.commands = _ProviderCommands(provider, provider_ref)

    @property
    def files(self) -> Any:
        raise RuntimeError("FAR-1050 dispatch handle has no legacy files surface (a legacy-path call site survived R6?)")

    async def kill(self, **_kwargs: Any) -> None:
        """T5 kill site: ``destroy_workspace`` on the provider that created it."""
        await self._provider.destroy_workspace(self.sandbox_id)

    def map_workspace_input_dest(self, dest: str) -> str:
        mapper = getattr(type(self._provider), "map_workspace_input_dest", None)
        if callable(mapper):
            return str(mapper(self._provider, self.sandbox_id, dest))
        return dest

    async def get_metrics(self) -> list[WorkspaceMetrics]:
        """Resource-cap poll site: the ABC's ``get_metrics`` primitive (FAR-1050 R6).

        Addressed by the provider ref this handle wraps — the same
        ref-first convention as ``kill``/``commands``. Raises the typed
        ``ProviderCapabilityUnsupportedError`` verbatim when the provider
        does not implement the primitive (the watchdog fails open on it).
        """
        return await self._provider.get_metrics(self.sandbox_id)
