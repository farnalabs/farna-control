"""Closed port set, contract versions and capability vocabularies."""

from __future__ import annotations

import re
from dataclasses import dataclass

from farna.core.capability_manifest.errors import (
    IncompatibleContractVersionError,
    UnknownContractVersionError,
)
from farna.port_contracts import (
    CLOSED_PORT_SET,
    CURRENT_CONTRACT_VERSION,
    CURRENT_KIT_CONTRACT_VERSION,
    CURRENT_MAJOR,
    PORT_CONTRACTS,
    Port,
    PortContract,
    contract_versions_compatible,
    port_contract,
    registered_ports,
)

_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)$")


@dataclass(frozen=True, slots=True)
class ContractVersion:
    """Parsed major.minor contract version."""

    major: int
    minor: int


def validate_contract_version(raw_version: object, *, port: str, adapter: str) -> ContractVersion:
    """Validate a contract version under the major/minor compatibility policy.

    Minor versions are additive within a major version and therefore compatible;
    an incompatible major version or a malformed version fails closed with a
    named error naming the port, contract version and adapter.
    """
    text = str(raw_version)
    match = _VERSION_PATTERN.fullmatch(text)
    if match is None:
        raise UnknownContractVersionError(
            port=port,
            contract_version=text,
            adapter=adapter,
            reason="contract version must be written as major.minor with integer components",
        )
    parsed = ContractVersion(major=int(match.group(1)), minor=int(match.group(2)))
    if parsed.major != CURRENT_MAJOR:
        raise IncompatibleContractVersionError(
            port=port,
            contract_version=text,
            adapter=adapter,
            supported_version=CURRENT_CONTRACT_VERSION,
        )
    return parsed


__all__ = [
    "CLOSED_PORT_SET",
    "CURRENT_CONTRACT_VERSION",
    "CURRENT_KIT_CONTRACT_VERSION",
    "PORT_CONTRACTS",
    "ContractVersion",
    "Port",
    "PortContract",
    "contract_versions_compatible",
    "port_contract",
    "registered_ports",
    "validate_contract_version",
]
