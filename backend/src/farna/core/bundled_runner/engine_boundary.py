"""Shared Docker-engine client boundary for the Bundled Runner (FAR-3050).

The runner health probe, the workspace-orphan reconciler and the
workspace-network ensure each need a lazily-built ``aiodocker`` client with the
same Docker-endpoint resolution chain, an optional FAR-1038 TLS gate, a bounded
(or aiodocker-default) client timeout, and a close that cannot mask the caller's
result. That scaffolding lived in three near-identical boundaries; this module
is its single home so the three copies cannot drift apart. Each owner keeps its
own engine operations (probe, list/destroy, network inspect/create) on top of
one shared client.

Behaviour is unchanged by the extraction:

- :func:`resolve_docker_host` is the same endpoint chain every consumer already
  read (``FARNA_CONTROL_DOCKER_HOST`` then ``DOCKER_HOST``, else ``None`` so
  aiodocker resolves the local socket or a Docker context itself).
- The TLS gate is applied only where the consumer already applied it: the
  reconciler and the workspace-network ensure. The health probe has historically
  not gated its endpoint and is left exactly as it was.

The client is built on first use (:meth:`DockerEngineBoundary._get_client`) so
construction stays cheap and a failed boot path touches no socket.
"""

from __future__ import annotations

import os
from typing import Any

from aiohttp import ClientTimeout


def resolve_docker_host() -> str | None:
    """The Docker endpoint chain shared by the provider, probe and reconciler.

    ``FARNA_CONTROL_DOCKER_HOST`` first (the filtered socket proxy on compose,
    a rented engine when set), then ``DOCKER_HOST``, else ``None`` so aiodocker
    resolves the local socket (or a Docker context) itself.
    """
    return os.environ.get("FARNA_CONTROL_DOCKER_HOST") or os.environ.get("DOCKER_HOST")


class DockerEngineBoundary:
    """Lazy ``aiodocker`` client shared by the probe/reconciler/network owners.

    A subclass sets two class attributes:

    - ``_validate_endpoint``: apply the FAR-1038 TLS gate at construction, so a
      remote cleartext endpoint refused at provider registration is refused
      here too.
    - ``_client_timeout``: the ``aiodocker`` client timeout. ``None`` keeps
      aiodocker's default (no timeout), which is what the reconciler uses; a
      ``ClientTimeout`` bounds a hung endpoint so it surfaces as a failure
      instead of a stall.
    """

    _validate_endpoint: bool = False
    _client_timeout: ClientTimeout | None = None

    def __init__(self, docker_host: str | None) -> None:
        if self._validate_endpoint:
            from farna.core.runtime_provider.endpoint_tls import validate_docker_endpoint_tls

            validate_docker_endpoint_tls(docker_host)
        self._docker_host = docker_host
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            import aiodocker

            self._client = aiodocker.Docker(url=self._docker_host, timeout=self._client_timeout)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            finally:
                self._client = None
