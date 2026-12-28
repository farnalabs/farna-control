"""Job egress mediation: mode, network, proxy routing and fail-closed checks.

A mediated Docker dispatch attaches to one deployment-owned *internal* network.
That network has no route out, so the only thing a job container can reach is
the egress mediator (:mod:`farna.core.egress_mediator`), which applies the
destination policy sealed in the job's token. The internal network is the
enforcement; the proxy variables handed to the job are only routing.

``FARNA_CONTROL_EGRESS_MEDIATION`` selects the mode. ``required`` is the
default. ``unmediated`` is an explicit opt-out for installs that have no
mediator. Any other value is refused, so a typo can never switch mediation off.

Values are read when they are needed, never cached at import, so one process
cannot hold a stale mode.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv6Address, ip_address
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from farna.core.egress_broker import (
    EGRESS_AUDIENCE_GENERAL,
    SEALED_EGRESS_OUTBOUND,
    SEALED_EGRESS_SELECTED,
    EgressBrokerError,
    EgressTokenBroker,
    SealedEgressPolicy,
    default_egress_broker,
)
from farna.core.ssrf import pinned_async_client

_log = logging.getLogger(__name__)

EGRESS_MEDIATION_ENV = "FARNA_CONTROL_EGRESS_MEDIATION"
EGRESS_MEDIATED_NETWORK_ENV = "FARNA_CONTROL_EGRESS_MEDIATED_NETWORK"
EGRESS_MEDIATOR_URL_ENV = "FARNA_CONTROL_EGRESS_MEDIATOR_URL"
EGRESS_MEDIATOR_PROBE_URL_ENV = "FARNA_CONTROL_EGRESS_MEDIATOR_PROBE_URL"

DEFAULT_MEDIATED_NETWORK = "farna-runner-mediated"
DEFAULT_MEDIATOR_URL = "http://egress-mediator:3128"
MEDIATOR_HEALTH_PATH = "/health"
MEDIATOR_SERVICE_NAME = "farna-egress-mediator"

ERROR_CODE_MEDIATION_MISCONFIGURED = "egress.mediation_misconfigured"
ERROR_CODE_MEDIATOR_UNAVAILABLE = "egress.mediator_unavailable"
ERROR_CODE_WORKSPACE_NETWORK_UNMEDIATED = "egress.workspace_network_unmediated"
ERROR_CODE_UNMEDIATED_PATH = "egress.unmediated_path"

_PROBE_TIMEOUT_SECONDS = 5.0
_PROBE_ATTEMPTS = 2
_PROXY_URL_ENV_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_NO_PROXY_ENV_NAMES = ("NO_PROXY", "no_proxy")
PROXY_ENV_NAMES = _PROXY_URL_ENV_NAMES + _NO_PROXY_ENV_NAMES
_NO_PROXY = "localhost,127.0.0.1,::1"


class EgressMediationMode(StrEnum):
    """Whether broker-enabled Docker jobs must go through the mediator."""

    REQUIRED = "required"
    UNMEDIATED = "unmediated"


class EgressMediationMisconfiguredError(EgressBrokerError):
    """The mediation settings are unusable, so no job may start."""

    error_code = ERROR_CODE_MEDIATION_MISCONFIGURED


class EgressMediatorUnavailableError(EgressBrokerError):
    """The mediator did not answer as healthy, so no job may start."""

    error_code = ERROR_CODE_MEDIATOR_UNAVAILABLE


class EgressWorkspaceNetworkRefusedError(EgressBrokerError):
    """A profile names a custom network that would bypass the mediator."""

    error_code = ERROR_CODE_WORKSPACE_NETWORK_UNMEDIATED


class EgressUnmediatedPathError(EgressBrokerError):
    """A job container has, or would have, a network path around the mediator."""

    error_code = ERROR_CODE_UNMEDIATED_PATH


@dataclass(frozen=True)
class MediatedEgress:
    """How one mediated dispatch is routed and what it may reach."""

    policy: SealedEgressPolicy
    network: str
    mediator_url: str
    probe_url: str


def egress_mediation_mode() -> EgressMediationMode:
    """Return the configured mode; an unrecognised value is refused."""
    raw = os.environ.get(EGRESS_MEDIATION_ENV, "").strip().lower()
    if not raw:
        return EgressMediationMode.REQUIRED
    try:
        return EgressMediationMode(raw)
    except ValueError:
        raise EgressMediationMisconfiguredError(f"{EGRESS_MEDIATION_ENV} must be 'required' or 'unmediated'") from None


def docker_tier_is_mediated(tier: str) -> bool:
    """Whether dispatches on ``tier`` are mediated under the current mode."""
    return tier == "docker" and egress_mediation_mode() is EgressMediationMode.REQUIRED


def mediated_network_name() -> str:
    """Return the validated name of the deployment-owned internal job network."""
    from farna.util import WorkspaceNetworkValidationError, validate_workspace_network

    try:
        return validate_workspace_network(os.environ.get(EGRESS_MEDIATED_NETWORK_ENV)) or DEFAULT_MEDIATED_NETWORK
    except WorkspaceNetworkValidationError as exc:
        raise EgressMediationMisconfiguredError(f"{EGRESS_MEDIATED_NETWORK_ENV} is not a usable network name") from exc


def _mediator_base_url(env_name: str, default: str) -> str:
    value = (os.environ.get(env_name) or default).strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        usable = value.startswith("http://") and parsed.scheme == "http" and bool(parsed.hostname) and parsed.port is not None
    except ValueError:
        usable = False
    if not usable or parsed.username is not None or parsed.path or parsed.query or parsed.fragment:
        raise EgressMediationMisconfiguredError(f"{env_name} must look like http://host:port")
    return value


def destination_key(host: str, port: int) -> str:
    """Return the canonical ``host:port`` form used for exact allowlist matching."""
    name = host.strip().lower().strip("[]").rstrip(".")
    try:
        address = ip_address(name)
    except ValueError:
        return f"{name}:{port}"
    return f"[{address.compressed}]:{port}" if isinstance(address, IPv6Address) else f"{address}:{port}"


def _sealed_policy(egress_policy: str, allowlist: Sequence[Mapping[str, Any]]) -> SealedEgressPolicy:
    if egress_policy == SEALED_EGRESS_OUTBOUND:
        return SealedEgressPolicy(mode=SEALED_EGRESS_OUTBOUND)
    if egress_policy != SEALED_EGRESS_SELECTED or not allowlist:
        raise EgressUnmediatedPathError(f"egress policy {egress_policy!r} cannot be applied by the egress mediator")
    try:
        keys = {destination_key(str(entry["host"]), int(entry["port"])) for entry in allowlist}
    except (KeyError, TypeError, ValueError) as exc:
        raise EgressUnmediatedPathError("the selected egress allowlist has an entry without a usable host and port") from exc
    return SealedEgressPolicy(mode=SEALED_EGRESS_SELECTED, allowlist=tuple(sorted(keys)))


def _allowlist_from_metadata(raw: str | None) -> list[Mapping[str, Any]]:
    try:
        decoded = json.loads(raw or "[]")
    except ValueError:
        return []
    return decoded if isinstance(decoded, list) else []


def mediated_egress_for_workspace(
    *,
    broker_enabled: bool,
    egress_policy: str | None,
    allowlist_json: str | None,
    workspace_network: str | None,
    default_workspace_network: str,
) -> MediatedEgress | None:
    """Decide how a Docker workspace is mediated.

    Returns ``None`` when the workspace is not mediated: it has no network, it
    is not broker-enabled, or the operator opted out. Raises a typed refusal
    whenever mediation is required but cannot be applied.
    """
    policy = (egress_policy or SEALED_EGRESS_OUTBOUND).strip().lower()
    if policy == "none":
        return None
    if not broker_enabled or egress_mediation_mode() is EgressMediationMode.UNMEDIATED:
        if policy == SEALED_EGRESS_SELECTED:
            raise EgressUnmediatedPathError("a selected egress allowlist needs the egress mediator, which is not in use for this workspace")
        return None
    network = mediated_network_name()
    requested = (workspace_network or "").strip()
    if requested not in {"", default_workspace_network, network}:
        raise EgressWorkspaceNetworkRefusedError(f"workspace network {requested!r} would bypass the egress mediator")
    mediator_url = _mediator_base_url(EGRESS_MEDIATOR_URL_ENV, DEFAULT_MEDIATOR_URL)
    return MediatedEgress(
        policy=_sealed_policy(policy, _allowlist_from_metadata(allowlist_json)),
        network=network,
        mediator_url=mediator_url,
        probe_url=_mediator_base_url(EGRESS_MEDIATOR_PROBE_URL_ENV, mediator_url),
    )


async def _probe_allow_networks(url: str) -> tuple[str, ...]:
    """Allow exactly the addresses the configured mediator URL resolves to.

    The mediator URL is operator-set deployment configuration, not tenant
    input, and it usually resolves to an internal Docker address that the
    default SSRF policy blocks. Pinning it still runs through the shared
    validated transport, with the exact addresses resolved here as the only
    private-network allowance.
    """
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return ()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        literal = ip_address(host)
    except ValueError:
        try:
            infos = await asyncio.wait_for(
                asyncio.to_thread(socket.getaddrinfo, host, port, socket.AF_UNSPEC, socket.SOCK_STREAM),
                timeout=_PROBE_TIMEOUT_SECONDS,
            )
        except (OSError, TimeoutError):
            return ()
        raw_addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    else:
        raw_addresses = [str(literal)]
    networks: list[str] = []
    for raw in raw_addresses:
        try:
            address = ip_address(raw.split("%", 1)[0])
        except ValueError:
            continue
        networks.append(f"{address}/{address.max_prefixlen}")
    return tuple(networks)


async def _probe_once(url: str) -> str | None:
    """Return why the mediator is not usable, or ``None`` when it is healthy."""
    allow_networks = await _probe_allow_networks(url)
    if not allow_networks:
        return "the mediator host could not be resolved"
    try:
        pinned_client = await pinned_async_client(
            url,
            allow_networks=list(allow_networks),
            trust_env=False,
            timeout=_PROBE_TIMEOUT_SECONDS,
            follow_redirects=False,
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return type(exc).__name__
    try:
        async with pinned_client as client:
            response = await client.get(url)
        body = response.json()
    except httpx.HTTPError as exc:
        return type(exc).__name__
    except ValueError:
        return "unrecognised health response"
    if not isinstance(body, dict) or body.get("service") != MEDIATOR_SERVICE_NAME:
        return "another service answered"
    if response.status_code != httpx.codes.OK or body.get("status") != "ok":
        return f"unhealthy: {body.get('reason') or response.status_code}"
    return None


async def assert_mediator_available(mediated: MediatedEgress) -> None:
    """Fail closed unless the mediator answers its health check."""
    problem: str | None = None
    for _attempt in range(_PROBE_ATTEMPTS):
        problem = await _probe_once(f"{mediated.probe_url}{MEDIATOR_HEALTH_PATH}")
        if problem is None:
            return
    _log.error("egress_mediation.mediator_unavailable", extra={"probe_url": mediated.probe_url, "reason": problem})
    raise EgressMediatorUnavailableError(f"the egress mediator is not available ({problem}); refusing to start the job")


def assert_container_only_on_mediated_network(inspected: Mapping[str, Any], mediated: MediatedEgress) -> None:
    """Refuse a container whose attached networks offer any other way out.

    The engine reports a gateway for an ordinary bridge and none for an
    internal one, so a same-named network that is not internal is refused too.
    """
    settings = inspected.get("NetworkSettings")
    networks = settings.get("Networks") if isinstance(settings, Mapping) else None
    if not isinstance(networks, Mapping) or set(networks) != {mediated.network}:
        raise EgressUnmediatedPathError("the job container is not attached only to the mediated job network")
    endpoint = networks[mediated.network]
    if not isinstance(endpoint, Mapping) or endpoint.get("Gateway") or endpoint.get("IPv6Gateway"):
        raise EgressUnmediatedPathError("the job network is not internal, so the job container could bypass the egress mediator")


def build_mediated_proxy_env(
    mediated: MediatedEgress,
    *,
    run_id: str | uuid.UUID,
    org_id: str | uuid.UUID | None,
    node_id: str | None,
    ttl_seconds: int,
    broker: EgressTokenBroker | None = None,
) -> dict[str, str]:
    """Mint the general egress token and return the job's proxy variables."""
    issued = (broker or default_egress_broker()).mint_token(
        run_id=run_id,
        audience=EGRESS_AUDIENCE_GENERAL,
        org_id=org_id,
        ttl_seconds=ttl_seconds,
        node_id=node_id,
        egress_policy=mediated.policy,
    )
    authority = urlsplit(mediated.mediator_url).netloc
    proxy_url = f"http://{quote(issued.run_id, safe='')}:{quote(issued.token, safe='')}@{authority}"
    env = dict.fromkeys(_PROXY_URL_ENV_NAMES, proxy_url)
    env.update(dict.fromkeys(_NO_PROXY_ENV_NAMES, _NO_PROXY))
    return env
