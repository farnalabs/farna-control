"""Composition-root assembly for the local-process agent-runtime binding."""

from __future__ import annotations

from farna.adapters.agent_runtime import (
    ARTIFACT_PATH,
    MAX_TASK_CHARS,
    AgentRuntimeError,
    LocalProcessAgentRuntimeAdapter,
)
from farna.reference_bindings import LOCAL_AGENT_RUNTIME_BINDING

AGENT_RUNTIME_BINDING_NAME = LOCAL_AGENT_RUNTIME_BINDING
AGENT_RUNTIME_ARTIFACT_PATH = ARTIFACT_PATH
AGENT_RUNTIME_MAX_TASK_CHARS = MAX_TASK_CHARS


def build_agent_runtime_adapter(*, executable: str | None = None) -> LocalProcessAgentRuntimeAdapter:
    """Assemble the named local-process agent-runtime adapter."""
    return LocalProcessAgentRuntimeAdapter(executable=executable)


__all__ = [
    "AGENT_RUNTIME_ARTIFACT_PATH",
    "AGENT_RUNTIME_BINDING_NAME",
    "AGENT_RUNTIME_MAX_TASK_CHARS",
    "AgentRuntimeError",
    "build_agent_runtime_adapter",
]
