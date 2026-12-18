"""Composition root for the Beta reference stack.

This is the only package allowed to import concrete adapters from
:mod:`farna.adapters`. It selects and assembles adapters and evaluates their
capability manifests through the core controller's decision. Installation
binding slots are rejected at mint when a required slot is unbound.

Only the adapter-free selection API is re-exported here so core and connector
callers can depend on the composition root without transitively importing
concrete adapters; adapter assembly lives in
``farna.composition_root.installation``.
"""

from farna.composition_root.execution_environment import (
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    build_execution_environment_adapter,
    execution_environment_capability_manifest,
    execution_environment_refusal_message,
    register_execution_environment_adapter,
    require_execution_environment_binding,
)
from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    is_runtime_provider_registered,
    select_execution_environment_provider,
    select_registered_execution_environment_provider,
)

__all__ = [
    "EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT",
    "REQUIRED_INSTALLATION_SLOTS",
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "build_execution_environment_adapter",
    "execution_environment_capability_manifest",
    "execution_environment_refusal_message",
    "is_runtime_provider_registered",
    "register_execution_environment_adapter",
    "require_execution_environment_binding",
    "select_execution_environment_provider",
    "select_registered_execution_environment_provider",
]
