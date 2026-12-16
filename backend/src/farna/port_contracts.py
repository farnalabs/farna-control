"""Closed port set, contract versions and capability vocabularies.

Neutral leaf shared by the core capability-manifest validation and the
run-binding snapshot builder.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

CURRENT_MAJOR = 1
CURRENT_MINOR = 0
CURRENT_CONTRACT_VERSION = f"{CURRENT_MAJOR}.{CURRENT_MINOR}"


class Port(StrEnum):
    """Closed set of ports above the core controller."""

    AGENT_RUNTIME = "agent_runtime"
    MODEL_ENDPOINT = "model_endpoint"
    EXECUTION_ENVIRONMENT = "execution_environment"
    RULES_PROJECTION = "rules_projection"
    POLICY_DECISION = "policy_decision"
    POLICY_ENFORCEMENT = "policy_enforcement"
    TRACKER = "tracker"
    SOURCE_HOST = "source_host"


@dataclass(frozen=True, slots=True)
class PortContract:
    """Closed capability and governance-event vocabulary for one port."""

    port: Port
    contract_version: str
    capabilities: frozenset[str]
    governance_events: frozenset[str]


_PORT_CONTRACT_DEFINITIONS: tuple[tuple[Port, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        Port.AGENT_RUNTIME,
        (
            "artifact.read",
            "log.tail",
            "session.cancel",
            "session.create",
            "session.execute",
            "session.stream",
            "session.teardown",
            "tool.call",
            "usage.report",
        ),
        (
            "agent.event",
            "artifact.produced",
            "model.called",
            "redaction.applied",
            "tool.called",
            "usage.recorded",
        ),
    ),
    (
        Port.MODEL_ENDPOINT,
        (
            "completion.invoke",
            "completion.stream",
            "completion.structured",
            "embeddings.create",
            "health.probe",
            "model.list",
            "usage.report",
        ),
        (
            "egress.recorded",
            "model.called",
            "model.identity.recorded",
            "usage.recorded",
        ),
    ),
    (
        Port.EXECUTION_ENVIRONMENT,
        (
            "egress.mediate",
            "isolation.enforce",
            "log.tail",
            "workspace.create",
            "workspace.exec",
            "workspace.file.read",
            "workspace.file.write",
            "workspace.teardown",
        ),
        (
            "artifact.produced",
            "egress.recorded",
            "redaction.applied",
            "workspace.lifecycle",
        ),
    ),
    (
        Port.RULES_PROJECTION,
        (
            "rules.compile",
            "rules.digest.pin",
            "rules.drift.detect",
            "rules.project",
        ),
        (
            "rules.compiled",
            "rules.drift.recorded",
            "rules.projected",
        ),
    ),
    (
        Port.POLICY_DECISION,
        (
            "policy.bundle.resolve",
            "policy.decision.record",
            "policy.evaluate",
        ),
        (
            "policy.bundle.resolved",
            "policy.decided",
            "policy.evidence.recorded",
        ),
    ),
    (
        Port.POLICY_ENFORCEMENT,
        (
            "policy.bundle.consume",
            "policy.enforce",
            "policy.event.emit",
        ),
        (
            "policy.decided",
            "policy.enforced",
            "policy.violation.recorded",
        ),
    ),
    (
        Port.TRACKER,
        (
            "ticket.link",
            "ticket.read",
            "ticket.write",
            "work_item.list",
        ),
        (
            "tracker.linked",
            "tracker.read",
            "tracker.written",
        ),
    ),
    (
        Port.SOURCE_HOST,
        (
            "branch.create",
            "commit.create",
            "pull_request.create",
            "pull_request.read",
            "repo.read",
            "repo.write",
        ),
        (
            "source.branch.created",
            "source.pr.opened",
            "source.read",
            "source.written",
        ),
    ),
)


def _build_port_contracts() -> dict[Port, PortContract]:
    contracts: dict[Port, PortContract] = {}
    for port, capabilities, events in _PORT_CONTRACT_DEFINITIONS:
        contracts[port] = PortContract(
            port=port,
            contract_version=CURRENT_CONTRACT_VERSION,
            capabilities=frozenset(capabilities),
            governance_events=frozenset(events),
        )
    return contracts


PORT_CONTRACTS: dict[Port, PortContract] = _build_port_contracts()

CLOSED_PORT_SET: frozenset[Port] = frozenset(Port)


def port_contract(port: Port) -> PortContract:
    """Return the closed contract for a port."""
    return PORT_CONTRACTS[port]


def registered_ports() -> tuple[Port, ...]:
    """Return every registered port in declaration order."""
    return tuple(Port)


__all__ = [
    "CLOSED_PORT_SET",
    "CURRENT_CONTRACT_VERSION",
    "CURRENT_MAJOR",
    "CURRENT_MINOR",
    "PORT_CONTRACTS",
    "Port",
    "PortContract",
    "port_contract",
    "registered_ports",
]
