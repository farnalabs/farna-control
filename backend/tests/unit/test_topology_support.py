"""Unit tests for the deferred topology register and the high-availability claim check."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from farna.topology_support import (
    DEFERRED_MILESTONE,
    DEFERRED_TOPOLOGIES,
    DEFERRED_TOPOLOGY_IDS,
    SUPPORTED_TOPOLOGIES,
    DeferredTopologyClaimError,
    InvalidDeferredTopologyError,
    SupportedTopologyEntry,
    TopologyRequirement,
    UnknownDeferredTopologyError,
    deferred_topology,
    find_high_availability_claims,
    validate_declared_packaging_shape,
    validate_deferred_topology,
    validate_deferred_topology_register,
    validate_supported_topologies,
    validate_supported_topology_entry,
)
from farna.version_manifest import VersionManifestError, load_manifest, validate_manifest_data


def _entry() -> Any:
    return DEFERRED_TOPOLOGIES[0]


def test_deferred_register_records_named_requirements_and_trigger() -> None:
    assert {"higher_availability", "multi_host"} == DEFERRED_TOPOLOGY_IDS
    assert validate_deferred_topology_register() == DEFERRED_TOPOLOGIES
    for entry in DEFERRED_TOPOLOGIES:
        assert entry.milestone == DEFERRED_MILESTONE
        assert entry.named_requirements
        assert entry.trigger_to_specify == "Named topology requirements, failure model and support proof exist."
        assert "support entry" in entry.support_entry_requirement
        assert "recorded" in entry.proof_requirement
        requirement_ids = [requirement.id for requirement in entry.named_requirements]
        assert len(requirement_ids) == len(set(requirement_ids))
        assert any("support entry" in requirement.description for requirement in entry.named_requirements)


def test_deferred_topology_lookup_returns_the_recorded_entry() -> None:
    entry = deferred_topology("higher_availability")

    assert entry.id == "higher_availability"
    assert entry.name == "Higher-availability topology"


def test_deferred_topology_lookup_rejects_an_unknown_id() -> None:
    with pytest.raises(UnknownDeferredTopologyError) as exc_info:
        deferred_topology("single_node_ha")

    assert "unknown deferred topology" in str(exc_info.value)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"id": " "}, "must record an id"),
        ({"name": ""}, "must record a name"),
        ({"milestone": "Beta"}, "must be parked at milestone 'Later'"),
        ({"why_deferred": ""}, "must state why it is deferred"),
        ({"named_requirements": ()}, "must name the requirements"),
        ({"named_requirements": (TopologyRequirement(id=" ", description="desc"),)}, "requirement must record an id"),
        ({"named_requirements": (TopologyRequirement(id="req", description=" "),)}, "must describe the requirement"),
        (
            {
                "named_requirements": (
                    TopologyRequirement(id="req", description="first"),
                    TopologyRequirement(id="req", description="second"),
                )
            },
            "repeats requirement id",
        ),
        ({"trigger_to_specify": ""}, "must record a trigger to specify it"),
        ({"support_entry_requirement": "  "}, "must record its support-entry requirement"),
        ({"proof_requirement": ""}, "must record its proof requirement"),
    ],
    ids=[
        "blank-id",
        "blank-name",
        "wrong-milestone",
        "blank-why",
        "no-requirements",
        "blank-requirement-id",
        "blank-requirement-description",
        "duplicate-requirement-id",
        "blank-trigger",
        "blank-support-entry-requirement",
        "blank-proof-requirement",
    ],
)
def test_validate_deferred_topology_rejects_an_incomplete_entry(overrides: dict[str, object], message: str) -> None:
    entry = replace(_entry(), **overrides)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_deferred_topology(entry)

    assert message in str(exc_info.value)


def test_validate_deferred_topology_returns_a_valid_entry() -> None:
    entry = validate_deferred_topology(_entry())

    assert entry == _entry()


def test_validate_deferred_topology_register_rejects_an_empty_register() -> None:
    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_deferred_topology_register(())

    assert "must not be empty" in str(exc_info.value)


def test_validate_deferred_topology_register_rejects_a_duplicate_id() -> None:
    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_deferred_topology_register((_entry(), _entry()))

    assert "is repeated" in str(exc_info.value)


def test_no_topology_is_supported_today() -> None:
    assert not SUPPORTED_TOPOLOGIES
    assert not validate_supported_topologies()
    assert not validate_supported_topologies(SUPPORTED_TOPOLOGIES)


def test_supported_topology_entry_requires_support_entry_and_proof() -> None:
    valid = SupportedTopologyEntry(topology_id="named", support_entry="support-entry: named", proof="proof:named:passed")
    assert validate_supported_topology_entry(valid) == valid
    assert validate_supported_topologies((valid,)) == (valid,)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(SupportedTopologyEntry(topology_id=" ", support_entry="entry", proof="proof"))
    assert "must record a topology id" in str(exc_info.value)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(SupportedTopologyEntry(topology_id="named", support_entry=" ", proof="proof"))
    assert "must record its own support entry" in str(exc_info.value)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(SupportedTopologyEntry(topology_id="named", support_entry="entry", proof=""))
    assert "must record its own proof" in str(exc_info.value)


def test_validate_supported_topologies_rejects_duplicate_topology_entry() -> None:
    entry = SupportedTopologyEntry(topology_id="named", support_entry="support-entry: named", proof="proof:named:passed")

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topologies((entry, entry))

    assert "is repeated" in str(exc_info.value)


@pytest.mark.parametrize(
    "phrase",
    [
        "High availability deployment is supported.",
        "The stack is highly available.",
        "Higher-availability topology is available.",
        "HA deployment is supported.",
        "Multi-host topology is supported.",
        "The install is multi-host.",
        "A multi-node deployment is supported.",
        "Runs across multiple hosts.",
        "Zero-downtime upgrades are supported.",
        "An active-active deployment is supported.",
        "An active-passive deployment is supported.",
        "A hot standby worker is supported.",
        "Automatic failover between nodes is supported.",
        "Failover readiness is measured.",
        "Failover targets are met.",
        "Failover between nodes is handled.",
        "Uptime SLA of 99.9%.",
        "Five nines availability.",
        "High availability is supported and the upgrade is deferred.",
        "There is no limit and high availability is included.",
        "Database failover is supported.",
        "Failover is automatic.",
        "Failover takes under 30 seconds.",
        "Multiple hosts are supported.",
        "Deploy on two hosts for redundancy.",
        "Behind a load balancer.",
        "A deployment survives a single replica loss.",
        "Multi-AZ Kubernetes deployment.",
        "High availability is deferred and high availability is offered.",
        "Multiple hosts supported.",
        "A deployment survives a replica loss.",
        "The stack survives one replica loss at full load.",
        "Behind a reverse proxy/load balancer.",
        "HA deployment is supported, and TLS is not proven.",
        "High availability is supported and TLS is not supported.",
        "HA is supported and upgrades are deferred.",
        "High availability is offered and multi-host is deferred.",
        "HA deployment is supported (TLS is not proven).",
        "Failover to the standby node.",
        "Failover to the replica is automatic.",
    ],
    ids=[
        "high-availability",
        "highly-available",
        "higher-availability",
        "ha",
        "multi-host",
        "multi-host-predicate",
        "multi-node",
        "across-multiple-hosts",
        "zero-downtime",
        "active-active",
        "active-passive",
        "hot-standby",
        "automatic-failover",
        "failover-readiness",
        "failover-targets",
        "failover-between-nodes",
        "uptime-sla",
        "five-nines",
        "availability-with-unrelated-deferral",
        "negation-before-and",
        "database-failover",
        "failover-is-automatic",
        "failover-takes-time",
        "multiple-hosts-supported",
        "deploy-on-two-hosts",
        "behind-load-balancer",
        "survive-replica-loss",
        "multi-az",
        "repeated-claim-after-disclaimed",
        "multiple-hosts-bare",
        "survive-a-replica-loss",
        "survive-one-replica-loss",
        "behind-reverse-proxy-load-balancer",
        "proven-in-unrelated-clause",
        "coordinated-clause-and",
        "coordinated-tense-and",
        "coordinated-subject-and",
        "parenthetical-unrelated-not-proven",
        "failover-to-the-standby",
        "failover-to-the-replica-automatic",
    ],
)
def test_claim_detector_flags_high_availability_claims(phrase: str) -> None:
    assert find_high_availability_claims(phrase)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "The Beta proven shape is Linux amd64, Docker Engine, Compose v2, one host, one runner.",
        "Model backend failover uses a fallback chain and records a model_failover audit event.",
        "Higher-availability and multi-host topologies are deferred design work with named requirements and a trigger to specify them.",
        "No Beta or v1 surface or claim states high availability.",
        "High availability is not supported.",
        "The multi-host topology is explicitly unsupported.",
        "A zero-downtime upgrade is deferred design work (PKG-10) and not a Beta or v1 claim.",
        "The rehearsal runs a kind cluster with more than one node and does not claim a multi-node shape.",
        "A single fixed report lists one host, one runner.",
        "The deployment is deferred to the Later milestone: high availability is excluded.",
        "High availability is not yet supported.",
        "High availability is not currently supported.",
        "Higher-availability deployments, which are deferred to Later, are not supported.",
        "High availability is out of scope.",
        "Hub failover is per-process healthy-state.",
        "**Higher-availability topology** (`higher_availability`) is deferred design work.",
        "High availability (deferred).",
        "Higher-availability topology (deferred design work).",
        "Multi-host topology (out of scope).",
        "High availability (not supported).",
        "High availability is not part of the Beta shape.",
        "Model-backend failover is configured through the fallback chain.",
        "Model backend failover is enabled.",
        "Hub failover is configured.",
    ],
    ids=[
        "empty",
        "single-host-shape",
        "model-failover",
        "deferred-register",
        "no-claim",
        "not-supported",
        "unsupported-multi-host",
        "deferred-zero-downtime",
        "more-than-one-node",
        "single-report",
        "later-excluded",
        "not-yet-supported",
        "not-currently-supported",
        "deferred-relative-clause",
        "out-of-scope",
        "model-hub-failover",
        "markup-and-parenthetical",
        "parenthetical-deferred",
        "parenthetical-topology-deferred",
        "parenthetical-out-of-scope",
        "parenthetical-not-supported",
        "not-part-of-beta",
        "model-backend-failover-configured",
        "model-backend-failover-enabled",
        "hub-failover-configured",
    ],
)
def test_claim_detector_allows_deferred_and_disclaimed_wording(text: str) -> None:
    assert not find_high_availability_claims(text)


def test_claim_detector_still_flags_availability_offered_alongside_a_deferral() -> None:
    assert find_high_availability_claims("High availability is not optional.")
    assert find_high_availability_claims("High availability is supported, and the upgrade is deferred.")


def test_claim_detector_deduplicates_a_repeated_phrase() -> None:
    claims = find_high_availability_claims("High availability here. High availability there.")

    assert claims == ("High availability",)


def test_claim_detector_strips_blockquote_markers_from_deferred_wording() -> None:
    text = "> No Beta or v1 surface or claim states high availability\n\n> **Higher-availability topology** is deferred design work.\n"

    assert not find_high_availability_claims(text)


def test_claim_detector_handles_blank_lines_and_block_boundaries() -> None:
    text = "\n- First line\n  continuation line\n# Heading after continuation\nnext line\n\n\nHigh availability deployment.\n\n"

    claims = find_high_availability_claims(text)

    assert claims == ("High availability",)


def test_claim_detector_joins_wrapped_lines_and_respects_negation_across_them() -> None:
    text = "Runs across multiple\nhosts is supported; zero downtime cannot be\nclaimed until events are shared."

    claims = find_high_availability_claims(text)

    assert "across multiple hosts" in claims
    assert all("downtime" not in claim for claim in claims)


def test_validate_declared_packaging_shape_accepts_the_single_host_shape() -> None:
    shape = "Linux amd64, Docker Engine, Compose v2, one host, one runner"

    assert validate_declared_packaging_shape(shape) == shape


def test_validate_declared_packaging_shape_rejects_a_claim() -> None:
    with pytest.raises(DeferredTopologyClaimError) as exc_info:
        validate_declared_packaging_shape("High availability Kubernetes deployment")

    assert exc_info.value.claims == ("High availability",)
    assert "declared packaging shape" in str(exc_info.value)


def test_validate_declared_packaging_shape_rejects_a_blank_shape() -> None:
    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_declared_packaging_shape(" ")

    assert "must not be blank" in str(exc_info.value)


@pytest.mark.parametrize(
    "shape",
    [
        "Kubernetes multi-replica Helm chart",
        "Kubernetes cluster with three backend replicas",
        "Docker Compose on two hosts",
        "Postgres with a standby replica",
        "one host, one runner, three backend replicas",
        "one host, one runner, Kubernetes multi-replica Helm chart",
        "one host, one runner, Docker Compose on two hosts",
    ],
)
def test_validate_declared_packaging_shape_rejects_a_non_single_host_shape(shape: str) -> None:
    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_declared_packaging_shape(shape)

    assert "single-host Beta shape: one host and one runner" in str(exc_info.value)


@pytest.mark.parametrize(
    "shape",
    [
        "Multi-AZ Kubernetes deployment",
        "Kubernetes with a load balancer and three replicas",
    ],
)
def test_validate_declared_packaging_shape_rejects_claimed_topologies(shape: str) -> None:
    with pytest.raises(DeferredTopologyClaimError):
        validate_declared_packaging_shape(shape)


def test_manifest_rejects_high_availability_packaging_shape() -> None:
    data: dict[str, Any] = load_manifest().model_dump()
    data["ci_matrix"]["base_cell"]["packaging_shape"] = "Kubernetes multi-host topology"

    with pytest.raises(VersionManifestError) as exc_info:
        validate_manifest_data(data)

    assert "cannot state high availability" in str(exc_info.value)


def test_manifest_rejects_a_multi_replica_packaging_shape() -> None:
    data: dict[str, Any] = load_manifest().model_dump()
    data["ci_matrix"]["base_cell"]["packaging_shape"] = "Kubernetes multi-replica Helm chart"

    with pytest.raises(VersionManifestError) as exc_info:
        validate_manifest_data(data)

    assert "single-host Beta shape: one host and one runner" in str(exc_info.value)
