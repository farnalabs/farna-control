"""Execution-environment capability facts derived from concrete providers.

Neutral leaf shared by the execution-environment adapter (which exposes the
manifest/probe view) and the run binding snapshot builder (which records the
resolved capabilities at mint). The declared optional capabilities come from the
concrete provider class overrides, never from a hard-coded provider list.
"""

from __future__ import annotations

import importlib
from typing import Any

from farna.ports.execution_environment import (
    CAPABILITY_ISOLATION_ENFORCE,
    CAPABILITY_LOG_TAIL,
    CAPABILITY_WORKSPACE_CREATE,
    CAPABILITY_WORKSPACE_EXEC,
    CAPABILITY_WORKSPACE_FILE_READ,
    CAPABILITY_WORKSPACE_FILE_WRITE,
    CAPABILITY_WORKSPACE_TEARDOWN,
)
from farna.provider_class import resolve_provider_class

EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_FILE_READ,
        CAPABILITY_WORKSPACE_FILE_WRITE,
        CAPABILITY_WORKSPACE_TEARDOWN,
    },
)

_OPTIONAL_CAPABILITY_METHODS: tuple[tuple[str, str], ...] = (
    (CAPABILITY_LOG_TAIL, "read_log_tail"),
    (CAPABILITY_ISOLATION_ENFORCE, "apply_isolation"),
)

#: provider_type vocabulary -> concrete provider implementation. Mirrors the
#: hub's registration/alias vocabulary; the concrete classes are imported
#: lazily only for the requested type.
_DOCKER_RUNTIME_PROVIDER_MODULE = "farna.core.runtime_provider.docker"

_PROVIDER_CLASS_SOURCES: dict[str, tuple[str, str]] = {
    "e2b": ("farna.core.runtime_provider.e2b", "E2BRuntimeProvider"),
    "runner_docker": (_DOCKER_RUNTIME_PROVIDER_MODULE, "DockerRuntimeProvider"),
    "docker": (_DOCKER_RUNTIME_PROVIDER_MODULE, "DockerRuntimeProvider"),
    "local_docker": (_DOCKER_RUNTIME_PROVIDER_MODULE, "DockerRuntimeProvider"),
    "local": ("farna.core.runtime_provider.local", "LocalRuntimeProvider"),
    "kubernetes": ("farna.core.runtime_provider.k8s", "KubernetesRuntimeProvider"),
    "k8s": ("farna.core.runtime_provider.k8s", "KubernetesRuntimeProvider"),
}


def runtime_provider_class_for_type(provider_type: str | None) -> type[Any] | None:
    """Return the concrete provider class for a profile ``provider_type``."""
    return resolve_provider_class(_PROVIDER_CLASS_SOURCES, provider_type, importlib.import_module)


def provider_identity_for_class(provider_cls: type[Any] | None, *, fallback: str) -> str:
    """Return the adapter identity for a concrete provider class."""
    if provider_cls is not None:
        raw_identity = getattr(provider_cls, "provider_id", None)
        if isinstance(raw_identity, str) and raw_identity.strip():
            return raw_identity.strip()
        return provider_cls.__name__
    return fallback


def declared_optional_capabilities_for_provider_class(provider_cls: type[Any] | None) -> tuple[str, ...]:
    """Return the optional capabilities a concrete provider class overrides."""
    if provider_cls is None:
        return ()
    return tuple(sorted(capability for capability, method_name in _OPTIONAL_CAPABILITY_METHODS if _class_declares_method(provider_cls, method_name)))


def execution_environment_capabilities_for_provider_class(provider_cls: type[Any] | None) -> tuple[str, ...]:
    """Return the resolved execution-environment capabilities for a concrete class."""
    if provider_cls is None:
        return ()
    optional = frozenset(declared_optional_capabilities_for_provider_class(provider_cls))
    return tuple(sorted(EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES | optional))


def execution_environment_capabilities_for_provider_type(provider_type: str | None) -> tuple[str, ...]:
    """Return the resolved capabilities for a profile ``provider_type``."""
    return execution_environment_capabilities_for_provider_class(runtime_provider_class_for_type(provider_type))


def _class_declares_method(provider_cls: type[Any], method_name: str) -> bool:
    for klass in provider_cls.__mro__:
        if method_name not in klass.__dict__:
            continue
        # The RuntimeProvider base supplies the default refusal body; only an
        # override below it declares the optional capability.
        return not (klass.__name__ == "RuntimeProvider" and klass.__module__ == "farna.core.runtime_provider")
    return False


__all__ = [
    "EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES",
    "declared_optional_capabilities_for_provider_class",
    "execution_environment_capabilities_for_provider_class",
    "execution_environment_capabilities_for_provider_type",
    "provider_identity_for_class",
    "runtime_provider_class_for_type",
]
