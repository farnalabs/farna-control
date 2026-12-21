"""Install and list the pinned Beta reference stack bindings.

The reference stack recorded in the pinned version manifest is the named
default set of bindings for every closed port. Resolving its pinned installation
loads each port's adapter capability manifest, verifies the manifest binding
names that adapter and runs the full conformance kit against the adapter's
contract-reference binding, requiring the executed kit result to pass and match
the adapter manifest. Listing it prints every bound port with its adapter and
the executed conformance proof digest.

Run ``python -m farna.reference_stack`` to install the reference stack and list
each bound port; the package smoke test uses that entry point.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from farna.core.capability_manifest import CapabilityManifestError
from farna.core.capability_manifest.conformance import contract_reference_manifest
from farna.core.conformance_kit import contract_reference_adapter, run_conformance_kit
from farna.port_contracts import Port, registered_ports
from farna.version_manifest import (
    ReferenceStackBinding,
    VersionManifest,
    VersionManifestError,
    load_manifest,
)


class ReferenceStackError(VersionManifestError):
    """The reference stack cannot be installed as declared."""


@dataclass(frozen=True, slots=True)
class ReferenceStackBoundPort:
    """The installed view of one bound reference-stack port."""

    port: str
    adapter: str
    adapter_version: str
    adapter_digest: str
    contract_version: str
    manifest_digest: str
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple[str, ...]
    conformance_proof: str
    claimable_as_supported: bool


@dataclass(frozen=True, slots=True)
class ReferenceStackInstallation:
    """The installed reference stack, with one binding for every closed port."""

    id: str
    name: str
    version: str
    stack_tuple: str
    bindings: tuple[ReferenceStackBoundPort, ...]


def _resolve_declared_port(declared: ReferenceStackBinding, seen_ports: set[str]) -> Port:
    try:
        port = Port(declared.port)
    except ValueError as exc:
        raise ReferenceStackError(f"reference stack binds unknown port {declared.port!r}") from exc
    if port.value in seen_ports:
        raise ReferenceStackError(f"reference stack binds port {port.value!r} more than once")
    seen_ports.add(port.value)
    return port


def _verify_reference_binding(declared: ReferenceStackBinding, port: Port) -> ReferenceStackBoundPort:
    try:
        adapter_manifest = contract_reference_manifest(port)
    except CapabilityManifestError as exc:
        raise ReferenceStackError(f"reference stack port {port.value!r} adapter manifest failed: {exc}") from exc
    if adapter_manifest.adapter.identifier != declared.adapter:
        raise ReferenceStackError(
            f"reference stack port {port.value!r} declares adapter {declared.adapter!r} but its adapter manifest is {adapter_manifest.adapter.identifier!r}",
        )
    try:
        kit_result = run_conformance_kit(contract_reference_adapter(port))
    except CapabilityManifestError as exc:
        raise ReferenceStackError(f"reference stack port {port.value!r} conformance kit could not run: {exc}") from exc
    if not kit_result.passed:
        raise ReferenceStackError(f"reference stack adapter {declared.adapter!r} for port {port.value!r} did not pass the conformance kit")
    if kit_result.adapter_digest != adapter_manifest.adapter.digest:
        raise ReferenceStackError(f"conformance kit result adapter digest does not match the adapter manifest for port {port.value!r}")
    if kit_result.manifest_digest != adapter_manifest.manifest_digest:
        raise ReferenceStackError(f"conformance kit result manifest digest does not match the adapter manifest for port {port.value!r}")
    return ReferenceStackBoundPort(
        port=port.value,
        adapter=adapter_manifest.adapter.identifier,
        adapter_version=adapter_manifest.adapter.version,
        adapter_digest=adapter_manifest.adapter.digest,
        contract_version=adapter_manifest.contract_version,
        manifest_digest=adapter_manifest.manifest_digest,
        required_capabilities=tuple(sorted(adapter_manifest.required_capabilities)),
        optional_capabilities=tuple(sorted(adapter_manifest.optional_capabilities)),
        conformance_proof=f"conformance_kit:{kit_result.kit_contract_version}:{kit_result.kit_result_digest}:passed",
        claimable_as_supported=kit_result.passed,
    )


def install_reference_stack(manifest: VersionManifest | None = None) -> ReferenceStackInstallation:
    """Resolve and verify every reference-stack binding against its adapter manifest."""
    resolved_manifest = load_manifest() if manifest is None else manifest
    reference = resolved_manifest.reference_stack
    bound: list[ReferenceStackBoundPort] = []
    seen_ports: set[str] = set()
    for declared in reference.bindings:
        port = _resolve_declared_port(declared, seen_ports)
        bound.append(_verify_reference_binding(declared, port))
    missing = [port.value for port in registered_ports() if port.value not in {binding.port for binding in bound}]
    if missing:
        raise ReferenceStackError(f"reference stack is missing closed port binding(s): {', '.join(missing)}")
    return ReferenceStackInstallation(
        id=reference.id,
        name=reference.name,
        version=reference.version,
        stack_tuple=reference.stack_tuple,
        bindings=tuple(bound),
    )


def render_reference_stack_listing(installation: ReferenceStackInstallation) -> str:
    """Render the installed reference stack as one line per bound port."""
    header = f"{installation.name} ({installation.id}) version {installation.version}; stack tuple {installation.stack_tuple}"
    lines = [header]
    lines.extend(f"{binding.port} -> {binding.adapter} (adapter {binding.adapter_version}, contract {binding.contract_version}, manifest {binding.manifest_digest}, proof {binding.conformance_proof})" for binding in installation.bindings)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the pinned reference stack and list each bound port.")
    parser.parse_args(argv)
    try:
        installation = install_reference_stack()
    except VersionManifestError as exc:
        sys.stderr.write(f"FAILED: {exc}\n")
        return 1
    sys.stdout.write(render_reference_stack_listing(installation) + "\n")
    return 0


__all__ = [
    "ReferenceStackBoundPort",
    "ReferenceStackError",
    "ReferenceStackInstallation",
    "install_reference_stack",
    "main",
    "render_reference_stack_listing",
]

if __name__ == "__main__":
    sys.exit(main())
