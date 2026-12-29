from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from aiohttp import ClientTimeout

from farna.core.bundled_runner.engine_boundary import DockerEngineBoundary, resolve_docker_host
from farna.db.bundled_runner_template import BUNDLED_RUNNER_WORKSPACE_NETWORK

_log = logging.getLogger(__name__)

#: Everything this module can conclude. ``present``/``created`` are success;
#: ``missing`` is only produced by the read-only inspect (the doctor);
#: ``not_applicable`` and ``unreachable`` are "could not act / nothing to do";
#: ``failed`` is a create the engine rejected.
WorkspaceNetworkState = Literal["present", "created", "missing", "misconfigured", "not_applicable", "unreachable", "failed"]

#: Bounded engine calls: a hung socket proxy must not stall the launcher boot
#: (the same 10s bound the runner health probe uses for its engine probe).
_NETWORK_API_TIMEOUT_S = 10
_NETWORK_CONNECT_TIMEOUT_S = 5

#: Docker's HTTP conflict status, returned by ``networks/create`` when another
#: process created the same-named network between our inspect and our create.
_HTTP_CONFLICT = 409
_HTTP_NOT_FOUND = 404


@dataclass(frozen=True)
class WorkspaceNetworkReport:
    """The outcome of one ensure/inspect call (never raised at boot)."""

    network: str
    state: WorkspaceNetworkState
    detail: str
    gateway: str = ""

    @property
    def available(self) -> bool:
        """True when the network is known to exist after this call."""
        return self.state in ("present", "created")


#: One inspect/ensure coroutine, as driven by :func:`run_workspace_network`.
_NetworkAction = Callable[..., Coroutine[Any, Any, "WorkspaceNetworkReport"]]


def _docker_error_status(exc: BaseException) -> int | None:
    """The Docker API HTTP status carried by *exc*, or None for other failures.

    Read structurally (``getattr``): the boundary is also driven by test
    doubles, which raise whatever shape they were told to. A real aiodocker
    ``DockerError`` carries ``status``.
    """
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


class _EngineNetworkBoundary(DockerEngineBoundary):
    """Docker engine boundary for the workspace network (aiodocker).

    The shared :class:`~farna.core.bundled_runner.engine_boundary.DockerEngineBoundary`
    owns the lazy client, the host resolution and the bounded timeout, and
    applies the FAR-1038 TLS gate so a remote cleartext endpoint refused at
    registration is refused here too. This class adds only the network
    inspect/create operations the ensure drives.
    """

    _validate_endpoint = True
    _client_timeout = ClientTimeout(total=_NETWORK_API_TIMEOUT_S, connect=_NETWORK_CONNECT_TIMEOUT_S)

    async def network_inspect(self, name: str) -> dict[str, Any] | None:
        client = self._get_client()
        try:
            info = await client.networks.get(name)
        except Exception as exc:
            if _docker_error_status(exc) == _HTTP_NOT_FOUND:
                return None
            raise
        if isinstance(info, Mapping):
            return dict(info)
        show = getattr(info, "show", None)
        if callable(show):
            payload = await show()
            if isinstance(payload, Mapping):
                return dict(payload)
            return {}
        return {}

    async def network_exists(self, name: str) -> bool:
        return await self.network_inspect(name) is not None

    async def create_network(self, name: str, *, internal: bool = False) -> None:
        client = self._get_client()
        config: dict[str, Any] = {"Name": name, "Driver": "bridge", "CheckDuplicate": True}
        if internal:
            config["Internal"] = True
        await client.networks.create(config)


def _not_applicable_reason() -> str | None:
    """Why there is no engine to act on, or None when one is configured."""
    from farna.core.bundled_runner.runner_reconciler import docker_endpoint_skip_reason

    return docker_endpoint_skip_reason()


def _open_boundary(boundary: Any | None) -> tuple[Any, bool]:
    """Return ``(boundary, owns_boundary)`` for an injected or new boundary."""
    if boundary is not None:
        return boundary, False
    return _EngineNetworkBoundary(resolve_docker_host()), True


@dataclass(frozen=True)
class _NetworkObservation:
    exists: bool
    internal: bool | None
    gateway: str = ""


def _network_gateway(info: Any) -> str:
    if not isinstance(info, Mapping):
        return ""
    ipam = info.get("IPAM")
    if not isinstance(ipam, Mapping):
        return ""
    configs = ipam.get("Config")
    if not isinstance(configs, list):
        return ""
    for config in configs:
        if not isinstance(config, Mapping):
            continue
        candidate = config.get("Gateway")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


async def _observe_network(engine: Any, network: str, *, internal: bool) -> _NetworkObservation:
    inspector = getattr(engine, "network_inspect", None)
    if inspector is None:
        if internal:
            raise RuntimeError("Docker engine boundary cannot verify whether a network is internal")
        return _NetworkObservation(exists=bool(await engine.network_exists(network)), internal=None)
    info = await inspector(network)
    if info is None:
        return _NetworkObservation(exists=False, internal=None)
    return _NetworkObservation(
        exists=True,
        internal=bool(isinstance(info, Mapping) and info.get("Internal") is True),
        gateway=_network_gateway(info),
    )


def _is_usable_observation(observation: _NetworkObservation, *, internal: bool) -> bool:
    return not internal or observation.internal is True


def _misconfigured_detail(network: str) -> str:
    return f"network '{network}' exists but is NOT internal - mediated jobs would have a route around the egress mediator"


async def inspect_workspace_network(
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
    internal: bool = False,
) -> WorkspaceNetworkReport:
    """READ-ONLY: is the workspace network present? (the doctor's probe).

    Returns ``missing`` when the engine says 404, ``misconfigured`` when an
    internal network is required but the existing network is not internal,
    ``not_applicable`` when no engine is configured at all, and ``unreachable``
    when a configured endpoint could not be inspected. Never creates anything.
    """
    reason = _not_applicable_reason()
    if reason is not None:
        return WorkspaceNetworkReport(network=network, state="not_applicable", detail=reason)
    try:
        engine, owns_engine = _open_boundary(boundary)
    except Exception as exc:
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not build a Docker client: {type(exc).__name__}: {exc}")
    try:
        observation = await _observe_network(engine, network, internal=internal)
    except Exception as exc:
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not inspect the Docker engine: {type(exc).__name__}: {exc}")
    finally:
        if owns_engine:
            await _close_quietly(engine)
    if not observation.exists:
        return WorkspaceNetworkReport(network=network, state="missing", detail=f"network '{network}' is MISSING on the Docker engine - sandbox_agent runs will fail at container create until it exists")
    if not _is_usable_observation(observation, internal=internal):
        return WorkspaceNetworkReport(network=network, state="misconfigured", detail=_misconfigured_detail(network), gateway=observation.gateway)
    return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' present on the Docker engine", gateway=observation.gateway)


async def _reobserve_after_create_error(engine: Any, network: str, *, internal: bool) -> _NetworkObservation | None:
    try:
        return await _observe_network(engine, network, internal=internal)
    except Exception:
        return None


async def _create_conflict_or_failure(engine: Any, network: str, *, internal: bool, exc: Exception) -> WorkspaceNetworkReport:
    if _docker_error_status(exc) == _HTTP_CONFLICT:
        conflict_observation = await _reobserve_after_create_error(engine, network, internal=internal)
        if conflict_observation is not None and conflict_observation.exists:
            if not _is_usable_observation(conflict_observation, internal=internal):
                return WorkspaceNetworkReport(network=network, state="misconfigured", detail=_misconfigured_detail(network), gateway=conflict_observation.gateway)
            return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' already present (created concurrently)", gateway=conflict_observation.gateway)
    return WorkspaceNetworkReport(network=network, state="failed", detail=f"could not create network '{network}': {type(exc).__name__}: {exc}")


async def _created_network_gateway(engine: Any, network: str, *, internal: bool) -> str:
    if not internal:
        return ""
    created_observation = await _reobserve_after_create_error(engine, network, internal=True)
    return created_observation.gateway if created_observation is not None and created_observation.exists else ""


async def ensure_workspace_network(
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
    internal: bool = False,
) -> WorkspaceNetworkReport:
    """Idempotently ensure the workspace network exists (the boot action).

    ``present`` when it already exists (nothing is created - the compose
    install and every later boot land here), ``created`` when it was genuinely
    absent and the engine accepted the create, ``misconfigured`` when an
    internal network is required but the existing network is not internal,
    ``not_applicable`` with no engine configured, ``unreachable`` when the
    engine could not be inspected, and ``failed`` when the create was rejected.
    """
    reason = _not_applicable_reason()
    if reason is not None:
        return WorkspaceNetworkReport(network=network, state="not_applicable", detail=reason)
    try:
        engine, owns_engine = _open_boundary(boundary)
    except Exception as exc:
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not build a Docker client: {type(exc).__name__}: {exc}")
    try:
        try:
            observation = await _observe_network(engine, network, internal=internal)
        except Exception as exc:
            return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not inspect the Docker engine: {type(exc).__name__}: {exc}")
        if observation.exists:
            if not _is_usable_observation(observation, internal=internal):
                return WorkspaceNetworkReport(network=network, state="misconfigured", detail=_misconfigured_detail(network), gateway=observation.gateway)
            return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' already present", gateway=observation.gateway)
        try:
            if internal:
                await engine.create_network(network, internal=True)
            else:
                await engine.create_network(network)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return await _create_conflict_or_failure(engine, network, internal=internal, exc=exc)
        gateway = await _created_network_gateway(engine, network, internal=internal)
    finally:
        if owns_engine:
            await _close_quietly(engine)
    return WorkspaceNetworkReport(network=network, state="created", detail=f"created network '{network}'", gateway=gateway)


async def _close_quietly(engine: Any) -> None:
    """Close an owned boundary; a close failure must never mask the result."""
    closer = getattr(engine, "close", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        _log.debug("runner.workspace_network.close_failed", exc_info=True)


def run_workspace_network(
    action: _NetworkAction,
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
    internal: bool = False,
) -> WorkspaceNetworkReport:
    """Drive one async inspect/ensure call from synchronous code (the launcher).

    Never raises: a failure is a ``failed`` report with the exception type, so
    the launcher boot path cannot be broken by a Docker problem.
    """
    try:
        if internal:
            return asyncio.run(action(network, boundary=boundary, internal=True))
        return asyncio.run(action(network, boundary=boundary))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # `callable_label`-style safety: `action` may be a partial or callable
        # object with no `__name__`, and a raise inside this handler would
        # mask the original failure with an AttributeError.
        label = getattr(action, "__name__", "command")
        return WorkspaceNetworkReport(network=network, state="failed", detail=f"workspace network {label} failed: {type(exc).__name__}: {exc}")


def _log_boot_report(report: WorkspaceNetworkReport) -> WorkspaceNetworkReport:
    if report.state == "created":
        _log.info("runner.workspace_network.created network=%s", report.network)
    elif report.state == "present":
        _log.debug("runner.workspace_network.present network=%s", report.network)
    elif report.state == "not_applicable":
        _log.info("runner.workspace_network.not_applicable network=%s reason=%s", report.network, report.detail)
    elif report.state == "unreachable":
        # Loud, but never fatal: a stopped Docker Desktop is a recoverable
        # state, not a broken install. `farna-control doctor` reports it too.
        _log.warning("runner.workspace_network.unreachable network=%s detail=%s", report.network, report.detail)
    else:
        _log.error("runner.workspace_network.failed network=%s detail=%s", report.network, report.detail)
    return report


def ensure_workspace_network_at_boot(
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
    internal: bool = False,
) -> WorkspaceNetworkReport:
    report = run_workspace_network(ensure_workspace_network, network, boundary=boundary, internal=internal)
    return _log_boot_report(report)


def _mediated_network_setting() -> tuple[str, str | None]:
    from farna.core.egress_mediation import (
        DEFAULT_MEDIATED_NETWORK,
        EgressMediationMisconfiguredError,
        egress_mediation_mode,
        mediated_network_name,
    )

    try:
        egress_mediation_mode()
        return mediated_network_name(), None
    except EgressMediationMisconfiguredError as exc:
        return DEFAULT_MEDIATED_NETWORK, str(exc)


def inspect_mediated_network(*, boundary: Any | None = None) -> WorkspaceNetworkReport:
    network, config_error = _mediated_network_setting()
    if config_error is not None:
        return WorkspaceNetworkReport(network=network, state="misconfigured", detail=config_error)
    return run_workspace_network(inspect_workspace_network, network, boundary=boundary, internal=True)


def ensure_mediated_network_at_boot(*, boundary: Any | None = None) -> WorkspaceNetworkReport:
    network, config_error = _mediated_network_setting()
    report = WorkspaceNetworkReport(network=network, state="misconfigured", detail=config_error) if config_error is not None else run_workspace_network(ensure_workspace_network, network, boundary=boundary, internal=True)
    return _log_boot_report(report)
