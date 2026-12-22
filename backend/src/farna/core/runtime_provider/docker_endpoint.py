"""Single Docker-endpoint resolution shared by the launcher, the status probe and the hub.

FAR-3070: a fresh native install launched the way a user launches it (the app
bundle, with no ``DOCKER_HOST`` in the shell, launchd or the Info.plist) passed
the Runners status probe — which resolved the local Docker socket — while every
``sandbox_agent`` dispatch failed with ``SandboxDispatchUnboundError: No runtime
provider registered for provider_type 'runner_docker'``. The two consumers were
reading two different resolutions:

- the STATUS probe asked "is a Docker endpoint present anywhere on this host?"
  (env, Docker context, local socket), but
- the HUB registers the ``runner_docker`` provider only when an explicit env
  endpoint (``FARNA_CONTROL_DOCKER_HOST`` / ``DOCKER_HOST``) is set — the
  deliberate consent gate (FAR-996 / FAR-1038), never auto-registered.

This module is the one resolution that closes the gap without weakening the
gate. It answers three questions from one place:

1. :func:`resolve_docker_host` — the endpoint this process will actually use
   (the env chain, exactly as the provider and the engine clients read it).
2. :func:`discover_local_docker_endpoint` — a *local* endpoint (unix socket,
   loopback TCP, Windows named pipe, or a local Docker context) that the native
   LAUNCHER may establish by setting ``FARNA_CONTROL_DOCKER_HOST`` at boot.
3. :func:`docker_provider_would_register` / :func:`docker_endpoint_unusable_reason`
   — whether that configured endpoint passes the FAR-1038 TLS gate. This is
   the endpoint half of Docker registration only; :func:`configured_runner_providers`
   adds the provider-module importability check and is what the Runners status
   probe and first-run readiness report, so status and dispatch never disagree.

CONSENT SEMANTICS — why the launcher setting the variable is an operator-level
opt-in, not a silent capability grant:

- The provider gate stays exactly as it is. ``build_hub`` still registers
  ``runner_docker`` only when an explicit env endpoint is present; nothing here
  changes a runtime process's gate.
- A NATIVE INSTALL is itself the opt-in: running ``install.sh`` / dragging the
  app into place installs and starts the Bundled Runner tier for this machine.
  The operator's own local Docker engine is part of the machine they installed
  onto; making that local tier usable at boot is honouring the install, not
  granting a new capability the operator never asked for.
- Only LOCAL endpoints qualify (unix socket, loopback TCP, named pipe, or a
  Docker context whose endpoint is local). Those never cross a privilege or
  network boundary: the container runtime is the same user's engine on the same
  host. Auto-establishing one cannot let an agent execute anywhere the operator
  could not already run a container.
- A REMOTE endpoint is deliberately NOT auto-established. Pointing the runner at
  another machine is a capability the operator must name explicitly, and it
  carries the FAR-1038 TLS requirement. A selected Docker context that resolves
  to a remote host is reported as unusable (with remediation) rather than
  silently converted into ``FARNA_CONTROL_DOCKER_HOST``.

Leaf-module discipline: this module imports only stdlib plus the sibling
:mod:`farna.core.runtime_provider.endpoint_tls` classifier, so it can be used by
the launcher before the rest of the runtime-provider package is imported.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from farna.core.runtime_provider.endpoint_tls import (
    is_loopback_hostname,
    validate_docker_endpoint_tls,
)

_log = logging.getLogger(__name__)

#: The env chain the Docker provider and every engine client read, in order.
DOCKER_ENDPOINT_ENV_VARS: tuple[str, ...] = ("FARNA_CONTROL_DOCKER_HOST", "DOCKER_HOST")
#: The canonical name the launcher establishes (a discovered LOCAL endpoint).
ESTABLISHED_ENV_VAR = "FARNA_CONTROL_DOCKER_HOST"
#: The Docker CLI / aiodocker context-selection variable.
DOCKER_CONTEXT_ENV_VAR = "DOCKER_CONTEXT"
#: Docker's per-user config/context directory under the home directory.
DOCKER_DIR_NAME = ".docker"


def resolve_docker_host(env: Mapping[str, str] | None = None) -> str | None:
    """Return the Docker endpoint this process will use, or ``None``.

    This is THE env resolution every Docker consumer shares:
    ``FARNA_CONTROL_DOCKER_HOST`` first (the value the native launcher
    establishes, or an operator override), then ``DOCKER_HOST``. Blank values
    are treated as unset. ``None`` means "nothing explicit" — aiodocker would
    fall back to a context or a local socket, which is exactly the second-class
    path this module replaces for a native install.
    """
    source = os.environ if env is None else env
    for name in DOCKER_ENDPOINT_ENV_VARS:
        value = (source.get(name) or "").strip()
        if value:
            return value
    return None


def local_docker_socket_paths(home: Path | None = None) -> tuple[Path, ...]:
    """The local unix-socket paths aiodocker auto-detects, plus Docker Desktop's.

    Mirrors ``aiodocker.docker._sock_search_paths`` (which is private): the two
    system paths first, then Docker Desktop's per-user socket. ``home`` is a
    test seam; production uses the real home directory.
    """
    paths: list[Path] = [Path("/run/docker.sock"), Path("/var/run/docker.sock")]
    try:
        home_dir = home if home is not None else Path.home()
    except (OSError, RuntimeError):  # no home dir resolvable — skip the last path
        return tuple(paths)
    paths.append(home_dir / DOCKER_DIR_NAME / "run" / "docker.sock")
    return tuple(paths)


def _is_unix_socket(path: Path) -> bool:
    """Return whether *path* is a live unix socket (test seam; never raises)."""
    try:
        return path.is_socket()
    except OSError:
        return False


def windows_docker_engine_pipe_present() -> bool:
    """True when the Docker Desktop named pipe exists (Windows only)."""
    if sys.platform != "win32":
        return False
    try:
        return Path(r"\\.\pipe\docker_engine").exists()
    except OSError:
        return False


def docker_socket_endpoint(home: Path | None = None) -> str | None:
    """Return the first present local socket as an ``unix://`` / ``npipe://`` URL."""
    for path in local_docker_socket_paths(home):
        if _is_unix_socket(path):
            return "unix://" + str(path)
    if windows_docker_engine_pipe_present():
        return "npipe:////./pipe/docker_engine"
    return None


def _is_auto_establishable_local_endpoint(host: str) -> bool:
    """True only for a unix socket, named pipe, or a LOOPBACK TCP endpoint.

    Deliberately stricter than :func:`farna.core.runtime_provider.endpoint_tls.is_local_endpoint`:
    that classifier also exempts the shipped compose-internal
    ``tcp://docker-socket-proxy:2375`` proxy from the TLS gate, but a NATIVE
    install must never auto-establish a non-loopback hostname — only an endpoint
    that cannot leave this machine.
    """
    try:
        parsed = urlparse(host if "://" in host else f"unix://{host}")
    except ValueError:
        # Malformed context host (e.g. an unclosed IPv6 bracket): not an
        # endpoint we may auto-establish. Discovery reports it as unusable.
        return False
    scheme = parsed.scheme.lower()
    if scheme in ("unix", "", "npipe"):
        return True
    if scheme == "tcp" and parsed.hostname:
        return is_loopback_hostname(parsed.hostname)
    return False


#: Terminators for a URL userinfo block: the path/query/fragment delimiters and
#: the ``:``/``@`` that separate its credential halves. Whitespace terminates
#: too (checked via ``str.isspace``). This is the character class the previous
#: regex encoded; the scrubber below replaced that regex with a single linear
#: scan (SonarCloud S8786 — no super-linear backtracking).
_USERINFO_TERMINATORS = frozenset("/?#:@")


def _is_userinfo_char(ch: str) -> bool:
    """True when *ch* may appear inside a userinfo half (user or password)."""
    return ch not in _USERINFO_TERMINATORS and not ch.isspace()


def _userinfo_end(text: str, start: int) -> int | None:
    """Return the index just past a ``user:password@`` block beginning at *start*.

    The block is exactly ``user`` ``:`` ``password`` ``@`` where each half is
    non-empty and free of userinfo terminators — meaning a block with an
    embedded ``:`` (a password containing ``:``) does not match, and neither
    does a bare ``:`` pair with an empty half. Returns ``None`` when no such
    block begins at *start*.

    Single forward scan: *start* .. the ``@`` is walked once, never re-read.
    """
    length = len(text)
    cursor = start
    while cursor < length and _is_userinfo_char(text[cursor]):
        cursor += 1
    if cursor == start or cursor >= length or text[cursor] != ":":
        return None
    password_start = cursor + 1
    cursor = password_start
    while cursor < length and _is_userinfo_char(text[cursor]):
        cursor += 1
    if cursor == password_start or cursor >= length or text[cursor] != "@":
        return None
    return cursor + 1


def scrub_url_credentials(text: str) -> str:
    """Replace any ``user:password@`` userinfo in URL occurrences with ``***@``.

    Docker URLs may embed registry/proxy credentials
    (``tcp://user:pass@host:2375``); aiohttp/aiodocker error strings include
    the URL verbatim, so every persisted ``probe_error``, log line and
    remediation message derived from an engine exception must pass through
    here first.

    Implemented as a single forward scan over the string (no regular
    expression), so it cannot exhibit super-linear backtracking (S8786). A
    candidate block is only considered immediately after a ``//``; the scan
    then consumes the two userinfo halves once and requires the ``@``.
    """
    out: list[str] = []
    cursor = 0
    search = 0
    length = len(text)
    while search < length - 1:
        slash = text.find("//", search)
        if slash == -1:
            break
        end = _userinfo_end(text, slash + 2)
        if end is None:
            # No block here; advance one char so an overlapping ``//`` later in
            # the string is still considered (regex scan semantics).
            search = slash + 1
            continue
        out.append(text[cursor : slash + 2])
        out.append("***@")
        cursor = end
        search = end
    out.append(text[cursor:])
    return "".join(out)


@dataclass(frozen=True)
class DockerContextEndpoint:
    """The endpoint a selected Docker context resolves to, or why it does not."""

    context_name: str | None
    host: str | None
    error: str | None


def _read_docker_config(config_path: Path) -> tuple[dict[str, object] | None, str | None]:
    """Read the Docker CLI config file; return the object or an error string.

    A missing file is not an error (no config, no context). A malformed or
    non-object config IS an error: aiodocker raises
    ``DockerContextInvalidError`` / ``AttributeError`` at client construction,
    so the launcher must report it rather than default to a socket and silently
    disagree with what a runtime process would do.
    """
    try:
        raw = config_path.read_bytes()
    except (OSError, RuntimeError):
        return None, None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return None, f"Docker config {config_path} is not valid JSON ({exc}); fix or remove it, then restart"
    if not isinstance(parsed, dict):
        return None, f"Docker config {config_path} is not a JSON object; fix or remove it, then restart"
    return parsed, None


def _context_name_from_env(source: Mapping[str, str]) -> str | None:
    """The ``DOCKER_CONTEXT`` value, normalised; ``default`` / empty mean none."""
    raw = source.get(DOCKER_CONTEXT_ENV_VAR)
    stripped = raw.strip() if raw is not None else ""
    if stripped in ("", "default"):
        return None
    return stripped


def _context_name_from_config(home_dir: Path) -> tuple[str | None, str | None]:
    """The ``currentContext`` from ``~/.docker/config.json``, or an error string."""
    config, error = _read_docker_config(home_dir / DOCKER_DIR_NAME / "config.json")
    if error is not None:
        return None, error
    if config is None:
        return None, None
    current = config.get("currentContext")
    if current is None or current == "default":
        return None, None
    if not isinstance(current, str) or not current:
        return None, f"Docker config's currentContext {current!r} is not a context name; fix or remove it, then restart"
    return current, None


def _select_context_name(
    source: Mapping[str, str],
    home: Path | None,
) -> tuple[str | None, str | None]:
    """Pick the selected Docker context name, or return a config error string.

    Selection order is aiodocker's: ``DOCKER_CONTEXT`` (when set, even to
    ``default``/empty, it suppresses the config file) then ``currentContext`` in
    ``~/.docker/config.json``. ``default`` / absent means "no context".
    """
    if source.get(DOCKER_CONTEXT_ENV_VAR) is not None:
        return _context_name_from_env(source), None
    home_dir = _home(home)
    if home_dir is None:
        return None, None
    return _context_name_from_config(home_dir)


def _context_meta_path(context_name: str, home_dir: Path) -> Path:
    """The context metadata path (``~/.docker/contexts/meta/<sha256(name)>/meta.json``)."""
    context_dir_name = hashlib.sha256(context_name.encode("utf-8")).hexdigest()
    return home_dir / DOCKER_DIR_NAME / "contexts" / "meta" / context_dir_name / "meta.json"


def _parse_context_meta(
    raw_meta: bytes,
    context_name: str,
    meta_path: Path,
) -> tuple[dict[str, object] | None, str | None]:
    """Parse one context's metadata bytes; return the object or an error string."""
    try:
        meta = json.loads(raw_meta)
    except ValueError as exc:
        return None, f"Docker context '{context_name}' metadata at {meta_path} is not valid JSON ({exc}); recreate the context, then restart"
    if not isinstance(meta, dict):
        return None, f"Docker context '{context_name}' metadata at {meta_path} is not a JSON object; recreate the context, then restart"
    return meta, None


def _context_host(meta: dict[str, object] | None) -> str | None:
    """The docker ``Host`` in a context's metadata ``Endpoints``, or ``None``."""
    endpoints = meta.get("Endpoints") if isinstance(meta, dict) else None
    docker_endpoint = endpoints.get("docker") if isinstance(endpoints, dict) else None
    host = docker_endpoint.get("Host") if isinstance(docker_endpoint, dict) else None
    if isinstance(host, str) and host:
        return host
    return None


def _read_context_host(meta_path: Path, context_name: str) -> tuple[str | None, str | None]:
    """Read a context's metadata and return its docker Host, or an error string."""
    try:
        raw_meta = meta_path.read_bytes()
    except (OSError, RuntimeError):
        return None, f"Docker context '{context_name}' metadata was not found at {meta_path}; recreate the context or unset DOCKER_CONTEXT, then restart"
    meta, error = _parse_context_meta(raw_meta, context_name, meta_path)
    if error is not None:
        return None, error
    host = _context_host(meta)
    if host is None:
        return None, f"Docker context '{context_name}' has no docker Host endpoint; recreate the context, then restart"
    return host, None


def resolve_docker_context_endpoint(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> DockerContextEndpoint:
    """Resolve the selected Docker context to its endpoint, mirroring aiodocker.

    Selection order is aiodocker's: ``DOCKER_CONTEXT`` (when set, even to
    ``default``/empty, it suppresses the config file) then ``currentContext`` in
    ``~/.docker/config.json``. ``default`` / absent means "no context" (fall back
    to a local socket). The context metadata lives at
    ``~/.docker/contexts/meta/<sha256(name)>/meta.json``.
    """
    source = os.environ if env is None else env
    context_name, error = _select_context_name(source, home)
    if error is not None:
        return DockerContextEndpoint(None, None, error)
    if context_name is None:
        return DockerContextEndpoint(None, None, None)
    home_dir = _home(home)
    if home_dir is None:
        return DockerContextEndpoint(context_name, None, None)
    host, meta_error = _read_context_host(_context_meta_path(context_name, home_dir), context_name)
    if meta_error is not None:
        return DockerContextEndpoint(context_name, None, meta_error)
    return DockerContextEndpoint(context_name, host, None)


def _home(home: Path | None) -> Path | None:
    """Resolve the home directory, or ``None`` when it is not resolvable."""
    if home is not None:
        return home
    try:
        return Path.home()
    except (OSError, RuntimeError):
        return None


@dataclass(frozen=True)
class DockerEndpointDiscovery:
    """A local Docker endpoint the launcher may establish, or why it cannot."""

    endpoint: str | None
    source: str  # "context" | "socket" | "none"
    detail: str
    unusable_reason: str | None


def discover_local_docker_endpoint(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> DockerEndpointDiscovery:
    """Find a LOCAL Docker endpoint the native launcher may auto-establish.

    A selected Docker context wins over the default socket (it is the operator's
    engine choice). Only a context endpoint that is local may be established;
    a remote one is returned as an ``unusable_reason`` so the launcher can log
    the explicit-configuration/TLS remediation instead of silently switching
    engines. With no context selected, the aiodocker socket search order is used.
    """
    resolved = resolve_docker_context_endpoint(env, home=home)
    if resolved.error is not None:
        return DockerEndpointDiscovery(None, "none", "", resolved.error)
    if resolved.host is not None:
        if _is_auto_establishable_local_endpoint(resolved.host):
            return DockerEndpointDiscovery(
                resolved.host,
                "context",
                f"Docker context '{resolved.context_name}' endpoint {resolved.host}",
                None,
            )
        return DockerEndpointDiscovery(
            None,
            "none",
            "",
            (f"Docker context '{resolved.context_name}' points at the remote endpoint {resolved.host!r}. A remote engine must be opted into explicitly: set FARNA_CONTROL_DOCKER_HOST to a TLS-protected remote endpoint (DOCKER_TLS_VERIFY=1 and DOCKER_CERT_PATH), then restart."),
        )
    socket_endpoint = docker_socket_endpoint(home)
    if socket_endpoint is not None:
        return DockerEndpointDiscovery(socket_endpoint, "socket", f"local Docker socket {socket_endpoint}", None)
    return DockerEndpointDiscovery(None, "none", "", None)


@dataclass(frozen=True)
class DockerEndpointEstablishment:
    """The outcome of the launcher's one boot-time Docker-endpoint resolution."""

    endpoint: str | None
    source: str  # "already-configured" | "context" | "socket" | "none" | "unusable"
    detail: str
    unusable_reason: str | None
    changed: bool


def establish_local_docker_endpoint(
    env: MutableMapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> DockerEndpointEstablishment:
    """Establish ``FARNA_CONTROL_DOCKER_HOST`` from a discovered LOCAL endpoint.

    Called ONCE by the native launcher at boot, before the API serves and before
    the SAQ children spawn, so the in-process API and every child inherit one
    resolved endpoint (and therefore the hub, the status probe and the health
    probe all read the same value).

    An explicitly configured endpoint is never touched (an operator override
    always wins, and remote endpoints keep their explicit-configuration + TLS
    requirement). When nothing is configured and no local endpoint is
    discoverable/findable, nothing is set and the status probe reports "not
    configured" rather than a healthy engine that cannot dispatch.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    existing = resolve_docker_host(target)
    if existing is not None:
        return DockerEndpointEstablishment(
            existing,
            "already-configured",
            f"operator-configured Docker endpoint {existing}",
            docker_endpoint_unusable_reason(target),
            False,
        )
    discovery = discover_local_docker_endpoint(target, home=home)
    if discovery.endpoint is not None:
        target[ESTABLISHED_ENV_VAR] = discovery.endpoint
        return DockerEndpointEstablishment(discovery.endpoint, discovery.source, discovery.detail, None, True)
    if discovery.unusable_reason is not None:
        return DockerEndpointEstablishment(None, "unusable", discovery.detail, discovery.unusable_reason, False)
    return DockerEndpointEstablishment(None, "none", "no local Docker engine discovered", None, False)


def docker_endpoint_unusable_reason(env: Mapping[str, str] | None = None) -> str | None:
    """Why a PRESENT configured Docker endpoint cannot be used, or ``None``.

    ``None`` means either "usable" or "not configured at all". The returned text
    is the FAR-1038 TLS remediation (it names ``DOCKER_TLS_VERIFY`` /
    ``DOCKER_CERT_PATH``), suitable for a boot log or a typed error message.
    Any URL userinfo (``tcp://user:secret@host:2375``) is scrubbed to ``***@``
    before returning, so every caller (seed remediation, hub warning, typed
    error message) gets credential-safe text.
    """
    host = resolve_docker_host(env)
    if host is None:
        return None
    try:
        validate_docker_endpoint_tls(host)
    except ValueError as exc:
        return scrub_url_credentials(str(exc))
    return None


def docker_provider_would_register(env: Mapping[str, str] | None = None) -> bool:
    """Whether the Docker endpoint/TLS gate passes for this process.

    This is one half of the registration decision, not the whole of it: an
    explicit env endpoint is set AND it passes the FAR-1038 TLS gate. The hub
    also requires the concrete Docker provider module to import, which
    :func:`farna.core.runtime_provider.configured_runner_providers` checks on
    top of this predicate. Status probes and readiness must read the shared
    gate (``configured_runner_providers()``), not this predicate alone, or they
    report a Docker engine the hub will not register (FAR-3070).
    """
    return resolve_docker_host(env) is not None and docker_endpoint_unusable_reason(env) is None
