"""Composition root for the Beta reference stack.

This is the only package allowed to import concrete adapters from
:mod:`farna.adapters`. It selects and assembles adapters and evaluates their
capability manifests through the core controller's decision.
"""

from farna.composition_root.execution_environment import (
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    build_execution_environment_adapter,
    execution_environment_capability_manifest,
    execution_environment_refusal_message,
    register_execution_environment_adapter,
    require_execution_environment_binding,
)

__all__ = [
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "build_execution_environment_adapter",
    "execution_environment_capability_manifest",
    "execution_environment_refusal_message",
    "register_execution_environment_adapter",
    "require_execution_environment_binding",
]
