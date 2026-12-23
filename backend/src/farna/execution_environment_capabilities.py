"""Execution-environment capability facts derived from concrete providers.

Neutral leaf shared by the execution-environment adapter (which exposes the
manifest/probe view) and the run binding snapshot builder (which records the
resolved capabilities at mint). The declared optional capabilities come from the
concrete provider class overrides, never from a hard-coded provider list.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterable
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

EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES: frozenset[str] = frozenset(
    {
        CAPABILITY_WORKSPACE_CREATE,
        CAPABILITY_WORKSPACE_EXEC,
        CAPABILITY_WORKSPACE_FILE_READ,
        CAPABILITY_WORKSPACE_FILE_WRITE,
        CAPABILITY_WORKSPACE_TEARDOWN,
    },
)

#: The default-route execution-environment provider for a pipeline/run with no
#: bound environment profile (the pre-FAR-1558 legacy E2B route). Mint pins
#: this concrete adapter in the run snapshot's execution-environment slot and
#: dispatch resolves the same default provider through the hub.
DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER = "e2b"

_OPTIONAL_CAPABILITY_METHODS: tuple[tuple[str, str], ...] = (
    (CAPABILITY_LOG_TAIL, "read_log_tail"),
    (CAPABILITY_ISOLATION_ENFORCE, "apply_isolation"),
)

#: Provider class -> canonical egress-tier sources. The tier a profile
#: dispatches on is read from the runtime-provider classes THEMSELVES
#: (provider_id + provider_aliases) rather than restated here, so a new
#: provider alias cannot drift from the class/tier it maps to. Shared by the
#: runtime-provider hub helpers and run-mint capability derivation.
_PROVIDER_TIER_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("farna.core.runtime_provider.e2b", "E2BRuntimeProvider", "e2b"),
    ("farna.core.runtime_provider.docker", "DockerRuntimeProvider", "docker"),
    ("farna.core.runtime_provider.local", "LocalRuntimeProvider", "local"),
    # Without this entry a ``kubernetes`` (or its ``k8s`` alias) profile falls
    # through to the raw provider_type as the tier, so the alias reads as an
    # unknown tier and a supported profile refuses.
    ("farna.core.runtime_provider.k8s", "KubernetesRuntimeProvider", "kubernetes"),
)


def provider_source_for_type(provider_type: str | None) -> tuple[type[Any], str] | None:
    """Resolve a profile ``provider_type`` to its concrete provider class and tier.

    One source of truth for provider_type -> concrete class/tier topology,
    read from the provider classes' own ``provider_id``/``provider_aliases``
    metadata. An optional provider dependency that cannot be imported is
    SKIPPED, never fatal: a profile bound to that provider cannot have resolved
    either.
    """
    normalized = (provider_type or "").strip().lower()
    if not normalized:
        return None
    for module_name, class_name, tier in _PROVIDER_TIER_SOURCES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        provider_cls = getattr(module, class_name, None)
        if not isinstance(provider_cls, type):
            continue
        provider_id = getattr(provider_cls, "provider_id", None)
        provider_aliases = getattr(provider_cls, "provider_aliases", ())
        if normalized == provider_id or normalized in provider_aliases:
            return provider_cls, tier
    return None


def runtime_provider_class_for_type(provider_type: str | None) -> type[Any] | None:
    """Return the concrete provider class for a profile ``provider_type``."""
    resolved = provider_source_for_type(provider_type)
    return resolved[0] if resolved is not None else None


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


def missing_required_capabilities(
    resolved_capabilities: Iterable[str],
    *,
    required_capabilities: Iterable[str] = EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES,
) -> tuple[str, ...]:
    """Return the required execution-environment capabilities absent from *resolved_capabilities*."""
    resolved = frozenset(resolved_capabilities)
    return tuple(sorted(frozenset(required_capabilities) - resolved))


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
    "DEFAULT_EXECUTION_ENVIRONMENT_PROVIDER",
    "EXECUTION_ENVIRONMENT_REQUIRED_CAPABILITIES",
    "declared_optional_capabilities_for_provider_class",
    "execution_environment_capabilities_for_provider_class",
    "execution_environment_capabilities_for_provider_type",
    "missing_required_capabilities",
    "provider_identity_for_class",
    "provider_source_for_type",
    "runtime_provider_class_for_type",
]
