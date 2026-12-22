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
    port_contract,
    registered_ports,
)

_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)$")


@dataclass(frozen=True, slots=True)
class ContractVersion:
    """Parsed major.minor contract version."""

    major: int
    minor: int


def _major_component(raw_version: object) -> int | None:
    match = _VERSION_PATTERN.fullmatch(str(raw_version))
    if match is None:
        return None
    return int(match.group(1))


def contract_versions_compatible(left: object, right: object) -> bool:
    """Whether two contract versions are compatible under the additive-major policy.

    Contract versions are additive within a major version: a minor version adds
    capabilities or events without breaking the base contract, so every minor
    under the supported major is compatible. Versions with different or malformed
    major components are incompatible.
    """
    left_major = _major_component(left)
    right_major = _major_component(right)
    if left_major is None or right_major is None:
        return False
    return left_major == right_major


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
