"""Composition root for the Beta reference stack.

This is the only package allowed to import concrete adapters from
:mod:`farna.adapters`. It selects and assembles adapters and evaluates their
capability manifests through the core controller's decision. Installation
binding slots are rejected at mint when a required slot is unbound.
"""

from farna.composition_root.execution_environment import (
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    build_execution_environment_adapter,
    execution_environment_refusal_message,
    require_execution_environment_binding,
)
from farna.composition_root.installation import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    AssembledInstallationBindings,
    InstallationBindingSelection,
    mint_installation_bindings,
)

__all__ = [
    "EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT",
    "REQUIRED_INSTALLATION_SLOTS",
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "AssembledInstallationBindings",
    "InstallationBindingSelection",
    "build_execution_environment_adapter",
    "execution_environment_refusal_message",
    "mint_installation_bindings",
    "require_execution_environment_binding",
]
