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

from farna.composition_root.agent_runtime import (
    AGENT_RUNTIME_ARTIFACT_PATH,
    AGENT_RUNTIME_BINDING_NAME,
    AGENT_RUNTIME_MAX_TASK_CHARS,
    AgentRuntimeError,
    build_agent_runtime_adapter,
)
from farna.composition_root.execution_environment import (
    SANDBOX_TEST_REQUIRED_CAPABILITIES,
    build_execution_environment_adapter,
    execution_environment_capability_manifest,
    execution_environment_refusal_message,
    register_execution_environment_adapter,
    require_execution_environment_binding,
)
from farna.composition_root.model_endpoint import (
    DIRECT_PROVIDER_ENDPOINT_BINDING,
    GATEWAY_ENDPOINT_BINDING,
    MODEL_ENDPOINT_BINDING_NAME,
    MODEL_ENDPOINT_MAX_PROMPT_CHARS,
    ModelEndpointError,
    build_endpoint_profile_adapter,
    build_endpoint_profile_adapter_for_binding,
    build_model_endpoint_adapter,
    endpoint_profile_adapter_identity,
)
from farna.composition_root.rules_projection import (
    BETA_RULES_PROJECTION_BINDING_NAME,
    build_rules_projection_adapter,
    register_rules_projection_adapter,
    require_rules_projection_binding,
    rules_projection_binding_manifest_payload,
    rules_projection_capability_manifest,
)
from farna.composition_root.selection import (
    EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT,
    REQUIRED_INSTALLATION_SLOTS,
    is_runtime_provider_registered,
    select_execution_environment_provider,
    select_registered_execution_environment_provider,
)
from farna.composition_root.source_host import (
    BETA_SOURCE_HOST_BINDING_NAME,
    build_gitlab_source_host_adapter,
    build_source_host_adapter,
    build_source_host_adapter_for_connector_type,
    register_source_host_adapter,
    require_source_host_binding,
    source_host_binding_manifest_payload,
    source_host_capability_manifest,
)
from farna.composition_root.tracker import (
    BETA_TRACKER_BINDING_NAME,
    build_jira_tracker_adapter,
    build_tracker_adapter,
    build_tracker_adapter_for_connector_type,
    register_tracker_adapter,
    require_tracker_binding,
    tracker_binding_manifest_payload,
    tracker_capability_manifest,
)

__all__ = [
    "AGENT_RUNTIME_ARTIFACT_PATH",
    "AGENT_RUNTIME_BINDING_NAME",
    "AGENT_RUNTIME_MAX_TASK_CHARS",
    "BETA_RULES_PROJECTION_BINDING_NAME",
    "BETA_SOURCE_HOST_BINDING_NAME",
    "BETA_TRACKER_BINDING_NAME",
    "DIRECT_PROVIDER_ENDPOINT_BINDING",
    "EXECUTION_ENVIRONMENT_SLOT_REQUIREMENT",
    "GATEWAY_ENDPOINT_BINDING",
    "MODEL_ENDPOINT_BINDING_NAME",
    "MODEL_ENDPOINT_MAX_PROMPT_CHARS",
    "REQUIRED_INSTALLATION_SLOTS",
    "SANDBOX_TEST_REQUIRED_CAPABILITIES",
    "AgentRuntimeError",
    "ModelEndpointError",
    "build_agent_runtime_adapter",
    "build_endpoint_profile_adapter",
    "build_endpoint_profile_adapter_for_binding",
    "build_execution_environment_adapter",
    "build_gitlab_source_host_adapter",
    "build_jira_tracker_adapter",
    "build_model_endpoint_adapter",
    "build_rules_projection_adapter",
    "build_source_host_adapter",
    "build_source_host_adapter_for_connector_type",
    "build_tracker_adapter",
    "build_tracker_adapter_for_connector_type",
    "endpoint_profile_adapter_identity",
    "execution_environment_capability_manifest",
    "execution_environment_refusal_message",
    "is_runtime_provider_registered",
    "register_execution_environment_adapter",
    "register_rules_projection_adapter",
    "register_source_host_adapter",
    "register_tracker_adapter",
    "require_execution_environment_binding",
    "require_rules_projection_binding",
    "require_source_host_binding",
    "require_tracker_binding",
    "rules_projection_binding_manifest_payload",
    "rules_projection_capability_manifest",
    "select_execution_environment_provider",
    "select_registered_execution_environment_provider",
    "source_host_binding_manifest_payload",
    "source_host_capability_manifest",
    "tracker_binding_manifest_payload",
    "tracker_capability_manifest",
]
