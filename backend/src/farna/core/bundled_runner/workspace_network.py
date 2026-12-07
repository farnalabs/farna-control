"""Ensure the Bundled Runner workspace bridge network exists (FAR-3050).

Every workspace container is attached at create-time to the dedicated
``modulo-runner-workspace`` bridge (``NetworkingConfig.NetworkMode``), never to
the compose/backend network (ADR 029, FAR-1020). Two install shapes exist and
only one of them used to create that network:

- **Compose installs** declare the network in ``deploy/compose/runner.yml`` (and
  ``deploy/compose/runner-all-in-one.yml``) and reference it from a holder
  service, because ``--profile`` never creates an unreferenced network.
- **Native launcher installs** (the macOS/Linux desktop bundle; the Windows
  launcher is not landed yet) own the engine directly and had nothing that
  created it. A freshly seeded "Bundled
  Runner (Docker)" profile therefore points at a network that does not exist,
  and the FIRST ``sandbox_agent`` run fails at container create with
  ``DockerError: [404] failed to set up container networking: network
  modulo-runner-workspace not found`` — recorded against the run as an opaque
  ``harness.unknown`` failure.

This module closes that gap for the native launcher: :func:`ensure_workspace_network`
inspects the engine and creates the bridge when it is genuinely absent, and is
an idempotent no-op when it is already there — which is also why it cannot
duplicate the compose path: a compose deployment never runs the launcher at
all, and on an install where the network already exists the inspect returns
present and nothing is created.

Typed calls only: the engine's ``networks`` API (inspect -> 404 = absent,
create) through **aiodocker**, the same client the runner health probe and the
orphan reconciler already use. Never a ``docker network create`` subprocess
whose English output would have to be parsed.

Failure posture (principle: no silent failure paths, but boot must not depend
on Docker):

- the engine being ABSENT (Docker not installed, no local socket) is
  ``not_applicable`` — a native install without Docker simply has no Bundled
  Runner tier; nothing to create and nothing broken;
- an endpoint that cannot be reached, or one that refuses ``/networks/*`` (the
  compose filtered socket proxy denies that category by design), is
  ``unreachable`` — reported, never treated as "absent", so we never try to
  create a network through an endpoint that cannot manage networks;
- a create that the engine rejects is ``failed``.

All three are RETURNED and LOGGED, never raised at boot: a Docker problem must
never prevent the launcher from starting Postgres, Redis and the API. The
operator-facing surface is ``farna-control doctor``
(:func:`farna.launcher.doctor.check_runner_workspace_network`), which reports
the same states and fails the check when the engine is reachable and the
network is genuinely missing — the exact condition that breaks every run.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Literal

from aiohttp import ClientTimeout

from farna.db.bundled_runner_template import BUNDLED_RUNNER_WORKSPACE_NETWORK

_log = logging.getLogger(__name__)

#: Everything this module can conclude. ``present``/``created`` are success;
#: ``missing`` is only produced by the read-only inspect (the doctor);
#: ``not_applicable`` and ``unreachable`` are "could not act / nothing to do";
#: ``failed`` is a create the engine rejected.
WorkspaceNetworkState = Literal["present", "created", "missing", "not_applicable", "unreachable", "failed"]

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

    @property
    def available(self) -> bool:
        """True when the network is known to exist after this call."""
        return self.state in ("present", "created")


#: One inspect/ensure coroutine, as driven by :func:`run_workspace_network`.
_NetworkAction = Callable[..., Coroutine[Any, Any, "WorkspaceNetworkReport"]]


def _resolve_docker_host() -> str | None:
    """Same endpoint chain as the provider/health probe/reconciler.

    ``FARNA_CONTROL_DOCKER_HOST`` first (the filtered socket proxy on compose,
    a rented engine when set), then ``DOCKER_HOST``, else ``None`` so
    aiodocker resolves the local socket (or a Docker context) itself.
    """
    return os.environ.get("FARNA_CONTROL_DOCKER_HOST") or os.environ.get("DOCKER_HOST")


def _docker_error_status(exc: BaseException) -> int | None:
    """The Docker API HTTP status carried by *exc*, or None for other failures.

    Read structurally (``getattr``): the boundary is also driven by test
    doubles, which raise whatever shape they were told to. A real aiodocker
    ``DockerError`` carries ``status``.
    """
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


class _EngineNetworkBoundary:
    """Docker engine boundary for the workspace network (aiodocker).

    Mirrors :class:`farna.core.bundled_runner.health_probe._EngineBoundary`:
    lazy client construction, the same host resolution, and a bounded
    timeout so a hung endpoint surfaces as a failure instead of a stall.
    FAR-1038: the same TLS gate the provider/reconciler apply, so a remote
    cleartext endpoint refused at registration is refused here too.
    """

    def __init__(self, docker_host: str | None) -> None:
        from farna.core.runtime_provider.endpoint_tls import validate_docker_endpoint_tls

        validate_docker_endpoint_tls(docker_host)
        self._docker_host = docker_host
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            import aiodocker

            self._client = aiodocker.Docker(
                url=self._docker_host,
                timeout=ClientTimeout(total=_NETWORK_API_TIMEOUT_S, connect=_NETWORK_CONNECT_TIMEOUT_S),
            )
        return self._client

    async def network_exists(self, name: str) -> bool:
        """True when *name* exists; False when the engine answered 404.

        Any other failure RAISES: "could not tell" must never be reported as
        "absent", or an endpoint that cannot list networks (the filtered
        socket proxy denies ``/networks/*``) would be treated as a missing
        network and drive a create the same endpoint also refuses.
        """
        client = self._get_client()
        try:
            await client.networks.get(name)
        except Exception as exc:
            if _docker_error_status(exc) == _HTTP_NOT_FOUND:
                return False
            raise
        return True

    async def create_network(self, name: str) -> None:
        """Create the deployment-owned bridge network."""
        client = self._get_client()
        await client.networks.create({"Name": name, "Driver": "bridge", "CheckDuplicate": True})

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            finally:
                self._client = None


def _not_applicable_reason() -> str | None:
    """Why there is no engine to act on, or None when one is configured."""
    from farna.core.bundled_runner.runner_reconciler import docker_endpoint_skip_reason

    return docker_endpoint_skip_reason()


async def _open_boundary(boundary: Any | None) -> tuple[Any, bool]:
    """Return ``(boundary, owns_boundary)`` for an injected or new boundary."""
    if boundary is not None:
        return boundary, False
    return _EngineNetworkBoundary(_resolve_docker_host()), True


async def inspect_workspace_network(
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
) -> WorkspaceNetworkReport:
    """READ-ONLY: is the workspace network present? (the doctor's probe).

    Returns ``missing`` when the engine says 404, ``not_applicable`` when no
    engine is configured at all, and ``unreachable`` when a configured
    endpoint could not be inspected. Never creates anything.
    """
    reason = _not_applicable_reason()
    if reason is not None:
        return WorkspaceNetworkReport(network=network, state="not_applicable", detail=reason)
    try:
        engine, owns_engine = await _open_boundary(boundary)
    except Exception as exc:
        # No usable engine client at all (an endpoint that cannot be resolved,
        # a TLS gate refusal): the same class as an unreachable engine, and NOT
        # "absent" — we never create on the strength of a guess.
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not build a Docker client: {type(exc).__name__}: {exc}")
    try:
        exists = await engine.network_exists(network)
    except Exception as exc:
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not inspect the Docker engine: {type(exc).__name__}: {exc}")
    finally:
        if owns_engine:
            await _close_quietly(engine)
    if exists:
        return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' present on the Docker engine")
    return WorkspaceNetworkReport(network=network, state="missing", detail=f"network '{network}' is MISSING on the Docker engine — sandbox_agent runs will fail at container create until it exists")


async def ensure_workspace_network(
    network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK,
    *,
    boundary: Any | None = None,
) -> WorkspaceNetworkReport:
    """Idempotently ensure the workspace network exists (the boot action).

    ``present`` when it already exists (nothing is created — the compose
    install and every later boot land here), ``created`` when it was genuinely
    absent and the engine accepted the create, ``not_applicable`` with no
    engine configured, ``unreachable`` when the engine could not be inspected,
    and ``failed`` when the create was rejected.
    """
    reason = _not_applicable_reason()
    if reason is not None:
        return WorkspaceNetworkReport(network=network, state="not_applicable", detail=reason)
    try:
        engine, owns_engine = await _open_boundary(boundary)
    except Exception as exc:
        # No usable engine client at all (an endpoint that cannot be resolved,
        # a TLS gate refusal): the same class as an unreachable engine, and NOT
        # "absent" — we never create on the strength of a guess.
        return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not build a Docker client: {type(exc).__name__}: {exc}")
    try:
        try:
            if await engine.network_exists(network):
                return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' already present")
        except Exception as exc:
            return WorkspaceNetworkReport(network=network, state="unreachable", detail=f"could not inspect the Docker engine: {type(exc).__name__}: {exc}")
        try:
            await engine.create_network(network)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Lost a create race with another process (a second launcher, an
            # operator's `docker network create`): the network now exists, so
            # this boot succeeded. Anything else is a genuine failure.
            if _docker_error_status(exc) == _HTTP_CONFLICT and await _exists_after_conflict(engine, network):
                return WorkspaceNetworkReport(network=network, state="present", detail=f"network '{network}' already present (created concurrently)")
            return WorkspaceNetworkReport(network=network, state="failed", detail=f"could not create network '{network}': {type(exc).__name__}: {exc}")
    finally:
        if owns_engine:
            await _close_quietly(engine)
    return WorkspaceNetworkReport(network=network, state="created", detail=f"created network '{network}'")


async def _exists_after_conflict(engine: Any, network: str) -> bool:
    """Re-inspect after a 409 create conflict; a failed re-check is not success."""
    try:
        return bool(await engine.network_exists(network))
    except Exception:
        return False


async def _close_quietly(engine: Any) -> None:
    """Close an owned boundary; a close failure must never mask the result."""
    closer = getattr(engine, "close", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        _log.debug("runner.workspace_network.close_failed", exc_info=True)


def run_workspace_network(action: _NetworkAction, network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK, *, boundary: Any | None = None) -> WorkspaceNetworkReport:
    """Drive one async inspect/ensure call from synchronous code (the launcher).

    Never raises: a failure is a ``failed`` report with the exception type, so
    the launcher boot path cannot be broken by a Docker problem.
    """
    try:
        return asyncio.run(action(network, boundary=boundary))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # `callable_label`-style safety: `action` may be a partial or callable
        # object with no `__name__`, and a raise inside this handler would
        # mask the original failure with an AttributeError.
        label = getattr(action, "__name__", "command")
        return WorkspaceNetworkReport(network=network, state="failed", detail=f"workspace network {label} failed: {type(exc).__name__}: {exc}")


def ensure_workspace_network_at_boot(network: str = BUNDLED_RUNNER_WORKSPACE_NETWORK, *, boundary: Any | None = None) -> WorkspaceNetworkReport:
    """Best-effort boot-time ensure; logs the outcome and never raises.

    Called from the native launcher boot. A boot must never fail because
    Docker is absent, stopped, or answers late — the report is logged and the
    operator-facing verdict is ``farna-control doctor``'s.
    """
    report = run_workspace_network(ensure_workspace_network, network, boundary=boundary)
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
