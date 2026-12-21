"""Install and list the pinned Beta reference stack bindings.

The reference stack recorded in the pinned version manifest is the named
default set of bindings for every closed port. Installing it resolves each
port's adapter capability manifest, verifies the manifest binding names that
adapter, runs the conformance capability probe and requires a current passing
conformance kit proof. Listing it prints every bound port with its adapter.

Run ``python -m farna.reference_stack`` to install the reference stack and list
each bound port; the package smoke test uses that entry point.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from farna.core.capability_manifest import CapabilityManifest
from farna.core.capability_manifest.conformance import (
    contract_reference_manifest,
    run_capability_probe,
)
from farna.port_contracts import Port, port_contract, registered_ports
from farna.version_manifest import (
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
    proof_references: tuple[str, ...]
    claimable_as_supported: bool


@dataclass(frozen=True, slots=True)
class ReferenceStackInstallation:
    """The installed reference stack, with one binding for every closed port."""

    id: str
    name: str
    version: str
    stack_tuple: str
    bindings: tuple[ReferenceStackBoundPort, ...]


def _proof_reference_labels(adapter_manifest: CapabilityManifest) -> tuple[str, ...]:
    labels: list[str] = []
    for proof in adapter_manifest.proof_references:
        state = "passed" if proof.passed else "not_passed"
        labels.append(f"{proof.kind}:{proof.reference}:{state}")
    return tuple(labels)


def install_reference_stack(manifest: VersionManifest | None = None) -> ReferenceStackInstallation:
    """Resolve and verify every reference-stack binding against its adapter manifest."""
    resolved_manifest = load_manifest() if manifest is None else manifest
    reference = resolved_manifest.reference_stack
    bound: list[ReferenceStackBoundPort] = []
    seen_ports: set[str] = set()
    for declared in reference.bindings:
        try:
            port = Port(declared.port)
        except ValueError as exc:
            raise ReferenceStackError(f"reference stack binds unknown port {declared.port!r}") from exc
        if port.value in seen_ports:
            raise ReferenceStackError(f"reference stack binds port {port.value!r} more than once")
        seen_ports.add(port.value)
        adapter_manifest = contract_reference_manifest(port)
        if adapter_manifest.adapter.identifier != declared.adapter:
            raise ReferenceStackError(
                f"reference stack port {port.value!r} declares adapter {declared.adapter!r} but its adapter manifest is {adapter_manifest.adapter.identifier!r}",
            )
        probe = run_capability_probe(adapter_manifest, sorted(port_contract(port).capabilities))
        if not probe.claimable_as_supported:
            raise ReferenceStackError(
                f"reference stack adapter {declared.adapter!r} for port {port.value!r} has no current passing conformance kit proof",
            )
        bound.append(
            ReferenceStackBoundPort(
                port=port.value,
                adapter=adapter_manifest.adapter.identifier,
                adapter_version=adapter_manifest.adapter.version,
                adapter_digest=adapter_manifest.adapter.digest,
                contract_version=adapter_manifest.contract_version,
                manifest_digest=adapter_manifest.manifest_digest,
                required_capabilities=tuple(sorted(adapter_manifest.required_capabilities)),
                optional_capabilities=tuple(sorted(adapter_manifest.optional_capabilities)),
                proof_references=_proof_reference_labels(adapter_manifest),
                claimable_as_supported=probe.claimable_as_supported,
            ),
        )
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
    lines.extend(f"{binding.port} -> {binding.adapter} (adapter {binding.adapter_version}, contract {binding.contract_version}, manifest {binding.manifest_digest})" for binding in installation.bindings)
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
