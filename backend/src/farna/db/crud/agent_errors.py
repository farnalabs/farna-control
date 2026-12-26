"""Shared domain errors for the Farna Agents API services."""

from __future__ import annotations


class AgentDomainError(ValueError):
    """Base class for agent and snippet domain refusals."""


class AgentValidationError(AgentDomainError):
    """A caller-supplied agent or snippet field is invalid."""


class AgentConflictError(AgentDomainError):
    """The requested mutation conflicts with the current resource state."""


class AgentNotFoundError(AgentDomainError):
    """The requested agent, snippet, folder or version does not exist in the organisation."""
