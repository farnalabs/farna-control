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
    DeferredTopologyTrigger,
    InvalidDeferredTopologyError,
    ProofCellReference,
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
from farna.version_manifest import ProofCell, VersionManifestError, load_manifest, validate_manifest_data

_PASSING_PROOF_CELLS = {
    "named-ha-proof": ProofCell(
        id="named-ha-proof",
        kind="base_end_to_end",
        stack="python-uv-pytest",
        status="passed",
        evidence="green run recorded",
    )
}


def _valid_supported_entry() -> SupportedTopologyEntry:
    return SupportedTopologyEntry(
        topology_id="named",
        support_entry="support-entry:named",
        proof=ProofCellReference(proof_cell_id="named-ha-proof"),
    )


def _entry() -> Any:
    return DEFERRED_TOPOLOGIES[0]


def test_deferred_register_records_named_requirements_and_trigger() -> None:
    assert {"higher_availability", "multi_host"} == DEFERRED_TOPOLOGY_IDS
    assert validate_deferred_topology_register() == DEFERRED_TOPOLOGIES
    for entry in DEFERRED_TOPOLOGIES:
        assert entry.milestone == DEFERRED_MILESTONE
        assert entry.named_requirements
        trigger = entry.trigger_to_specify
        assert "named" in trigger.observable_condition.lower()
        assert any(actor in trigger.observable_condition.lower() for actor in ("customer", "operator", "prospect"))
        assert trigger.required_inputs
        joined_inputs = " ".join(trigger.required_inputs).lower()
        assert "failover test matrix" in joined_inputs or "host-loss test matrix" in joined_inputs
        assert "capacity" in joined_inputs
        assert "slo" in joined_inputs
        assert "owner" in trigger.owner_condition.lower()
        assert entry.trigger_to_specify.render() == trigger.render()
        assert "support proof" not in entry.trigger_to_specify.render().lower()
        assert "support entry" in entry.support_entry_requirement
        assert "ProofCellReference" in entry.proof_requirement
        assert "passed" in entry.proof_requirement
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
        (
            {"trigger_to_specify": DeferredTopologyTrigger(observable_condition="", required_inputs=("failover test matrix", "capacity", "SLO"), owner_condition="a named owner is assigned")},
            "must record an observable condition",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A requirement exists.",
                    required_inputs=("failover test matrix", "capacity", "SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "must name a customer or operator requirement",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket.",
                    required_inputs=(),
                    owner_condition="a named owner is assigned",
                )
            },
            "must record the inputs",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket.",
                    required_inputs=("the failure model", "capacity and SLO targets"),
                    owner_condition="a named owner is assigned",
                )
            },
            "must require a failover or host-loss test matrix",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket.",
                    required_inputs=("failover test matrix", "the failure model"),
                    owner_condition="a named owner is assigned",
                )
            },
            "must require capacity and SLO targets",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket.",
                    required_inputs=("failover test matrix", "capacity and SLO targets"),
                    owner_condition="someone will look at it",
                )
            },
            "must name an assigned owner",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="Named topology requirements, failure model and support proof exist.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "must name a customer or operator requirement",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is raised once the failure model is written.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "must name a tracker ticket",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket with supporting proof.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket and passes once the proof cell exists.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket; the proof cell is passed.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket once the topology is supported.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket once support is recorded.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket once the failover test matrix passes.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
        (
            {
                "trigger_to_specify": DeferredTopologyTrigger(
                    observable_condition="A named customer requirement is recorded as a tracker ticket with a support entry is recorded.",
                    required_inputs=("failover test matrix", "capacity and SLO"),
                    owner_condition="a named owner is assigned",
                )
            },
            "is circular",
        ),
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
        "blank-trigger-condition",
        "trigger-without-actor",
        "trigger-without-inputs",
        "trigger-without-test-matrix",
        "trigger-without-capacity-slo",
        "trigger-without-owner",
        "trigger-without-actor-proof",
        "trigger-without-tracker",
        "trigger-circular",
        "trigger-circular-proof-exists",
        "trigger-circular-proof-passed",
        "trigger-circular-supported",
        "trigger-circular-support-recorded",
        "trigger-circular-matrix-passes",
        "trigger-circular-support-entry",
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


def test_supported_topology_entry_requires_support_entry_and_a_passing_proof_cell() -> None:
    valid = _valid_supported_entry()
    assert validate_supported_topology_entry(valid, _PASSING_PROOF_CELLS) == valid
    assert validate_supported_topologies((valid,), _PASSING_PROOF_CELLS) == (valid,)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(
            SupportedTopologyEntry(topology_id=" ", support_entry="support-entry:named", proof=ProofCellReference("named-ha-proof")),
            _PASSING_PROOF_CELLS,
        )
    assert "must record a topology id" in str(exc_info.value)

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(
            SupportedTopologyEntry(topology_id="named", support_entry=" ", proof=ProofCellReference("named-ha-proof")),
            _PASSING_PROOF_CELLS,
        )
    assert "must record its own support entry" in str(exc_info.value)


@pytest.mark.parametrize(
    "support_entry",
    [
        "entry",
        "TBD",
        "failed",
        "support-entry:",
        "support-entry: named",
        "support-entry:UPPER",
        "support-entry:tbd",
        "support-entry:failed",
        "support-entry:proof",
        "support-entry:pending",
        "support-entry:none",
        "support-entry:placeholder",
    ],
    ids=[
        "bare-entry",
        "tbd",
        "failed",
        "empty-slug",
        "space-slug",
        "uppercase-slug",
        "slug-tbd",
        "slug-failed",
        "slug-proof",
        "slug-pending",
        "slug-none",
        "slug-placeholder",
    ],
)
def test_supported_topology_entry_rejects_a_placeholder_or_malformed_support_entry(support_entry: str) -> None:
    entry = SupportedTopologyEntry(topology_id="named", support_entry=support_entry, proof=ProofCellReference("named-ha-proof"))

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(entry, _PASSING_PROOF_CELLS)

    assert "support-contract entry id" in str(exc_info.value)


@pytest.mark.parametrize("proof_cell_id", ["", " ", "TBD", "failed", "proof", "proof:named:passed", "Passed"])
def test_supported_topology_entry_rejects_a_placeholder_or_malformed_proof_reference(proof_cell_id: str) -> None:
    entry = SupportedTopologyEntry(topology_id="named", support_entry="support-entry:named", proof=ProofCellReference(proof_cell_id))

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(entry, _PASSING_PROOF_CELLS)

    assert "must record its own proof as a declared proof cell id" in str(exc_info.value)


@pytest.mark.parametrize(
    ("cell", "message"),
    [
        (None, "is not a declared passing proof cell"),
        (ProofCell(id="named-ha-proof", kind="base_end_to_end", stack="python-uv-pytest", status="failed", note="red"), "not a passing proof cell"),
        (ProofCell(id="named-ha-proof", kind="base_end_to_end", stack="python-uv-pytest", status="not_run", note="pending"), "not a passing proof cell"),
        (ProofCell(id="named-ha-proof", kind="base_end_to_end", stack="python-uv-pytest", status="passed"), "records no evidence"),
    ],
    ids=["undeclared", "failed", "not-run", "passed-without-evidence"],
)
def test_supported_topology_entry_rejects_a_proof_that_is_not_a_declared_passing_proof_cell(cell: ProofCell | None, message: str) -> None:
    proof_cells = {} if cell is None else {cell.id: cell}
    entry = SupportedTopologyEntry(topology_id="named", support_entry="support-entry:named", proof=ProofCellReference("named-ha-proof"))

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(entry, proof_cells)

    assert message in str(exc_info.value)


def test_supported_topology_entry_cannot_pass_against_the_packaged_manifest() -> None:
    entry = _valid_supported_entry()

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topology_entry(entry)

    assert "is not a declared passing proof cell" in str(exc_info.value)


def test_validate_supported_topologies_rejects_duplicate_topology_entry() -> None:
    entry = _valid_supported_entry()

    with pytest.raises(InvalidDeferredTopologyError) as exc_info:
        validate_supported_topologies((entry, entry), _PASSING_PROOF_CELLS)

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
        "Proof for the two-replica shape.",
        "Proved: two Helm-managed runner pod replicas on two distinct kind nodes.",
        "The two-replica Helm topology is proven end to end in kind.",
        "Helm chart runs two replicas with maxSurge 1 / maxUnavailable 0 so a rollout or a crash leaves a system worker serving.",
        "Two replicas are now safe because of three structural invariants.",
        "This page explains what makes concurrent replicas safe.",
        "The two-pod topology is live-proven in kind across two distinct nodes.",
        "Live multi-node kind proof for two Helm saq-runner replicas.",
        "The chart runs two replicas by default.",
        "Two replicas are the Helm chart default.",
        "A rolling update keeps a ready pod serving.",
        "The chart defaults to two-replica deployment.",
        "Helm chart maxSurge 1 / maxUnavailable 0 keeps every backend replica serving through a roll.",
        "At two or more replicas minAvailable 1 keeps the service up through a voluntary disruption.",
        "The Helm runner replica proof runs in kind.",
        "Runner replica proof (kind) passed.",
        "That is the topology proved by --mode distinct-engines.",
        "A second live proof runs two releases on distinct nodes.",
        "Changing saqSystem.replicaCount: two is safe.",
        "The chart is multi-replica by default.",
        "The stack proves two real saq-runner replicas on the chart.",
        "High availability is supported and this document is not a support claim.",
        "The frontend defaults to two replicas.",
        "Two saq-runner replicas across nodes.",
        "The live kind proof exercises this path.",
        "All observed live proofs run on one host.",
        "The proof asserts from observed state.",
        "The proof's observer is widened.",
        "Model backends are configured in the admin UI. Failover is automatic.",
        "## Model backends\n\nFailover is automatic.",
        "Model backends are configured in Admin.\n\nFailover is automatic.",
        "- Model backends are configured\n- Failover is automatic.",
        "## Model backends\nFailover is automatic.",
        "> Model backends\nFailover is automatic.",
        "| Model backends | configured |\nFailover is automatic.",
        "High availability deployment is supported (deferred).",
        "High availability is available (deferred).",
        "HA deployment is supported (deferred).",
        "Two replicas are supported (deferred).",
        "Scale the backend to two replicas for resilience.",
        "Horizontal scaling across hosts is supported.",
        "High availability deployment is currently supported (deferred).",
        "Two replicas are currently supported (deferred).",
        "High availability deployment is fully supported (deferred).",
        "High availability deployment is officially supported (deferred).",
        "Horizontal scaling across hosts is currently supported.",
        "Horizontal scaling is fully supported (deferred).",
        "High availability deployment is widely supported (deferred).",
        "High availability deployment is natively supported (deferred).",
        "High availability deployment is actively supported (deferred).",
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
        "proof-for-two-replica-shape",
        "proved-two-helm-managed-pod-replicas",
        "two-replica-topology-proven-in-kind",
        "two-replicas-rollout-leaves-a-worker-serving",
        "two-replicas-now-safe",
        "concurrent-replicas-safe",
        "two-pod-live-proven-in-kind",
        "live-multi-node-kind-proof",
        "chart-runs-two-replicas-by-default",
        "two-replicas-helm-default",
        "rolling-update-keeps-serving",
        "two-replica-deployment-default",
        "keeps-every-backend-replica-serving",
        "keeps-the-service-up",
        "runner-replica-proof",
        "runner-replica-proof-kind",
        "topology-proved-by",
        "second-live-proof",
        "two-is-safe",
        "multi-replica",
        "proves-two-real-replicas",
        "contradictory-deferral-marker",
        "defaults-to-two-replicas",
        "two-saq-runner-replicas-across-nodes",
        "live-kind-proof",
        "observed-live-proofs",
        "proof-asserts",
        "proofs-observer",
        "model-context-next-sentence",
        "model-context-next-heading",
        "model-context-next-paragraph",
        "model-context-next-list-item",
        "model-context-tight-heading",
        "model-context-tight-blockquote",
        "model-context-tight-table",
        "parenthetical-deferred-positive-availability",
        "parenthetical-deferred-available",
        "parenthetical-deferred-ha-supported",
        "parenthetical-deferred-two-replicas-supported",
        "scale-backend-to-two-replicas",
        "horizontal-scaling-across-hosts",
        "parenthetical-deferred-currently-supported",
        "parenthetical-deferred-currently-two-replicas",
        "parenthetical-deferred-fully-supported",
        "parenthetical-deferred-officially-supported",
        "horizontal-scaling-across-hosts-currently",
        "horizontal-scaling-fully-supported-deferred",
        "parenthetical-deferred-widely-supported",
        "parenthetical-deferred-natively-supported",
        "parenthetical-deferred-actively-supported",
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
        "Automatic failover between model backends is supported.",
        "Failover between model backends is automatic.",
        "Model backend failover to a fallback model is supported.",
        "The two-replica Helm topology is deferred design work (PKG-10), not a Beta or v1 supported topology.",
        "Two replicas are the Helm chart default, deferred design work (PKG-10), not a Beta or v1 supported topology.",
        "This page records design evidence for deferred replica work, not a support claim.",
        "Automatic failover between model backends is supported on the server.",
        "Providers are tried in order; failover occurs on a rate limit.",
        "Provider failover is built in.",
        "The LLM backend failover is automatic.",
        "On Fly the app and DB run on separate machines with no mounted volume.",
        "Higher-availability and multi-replica topologies are deferred design work (PKG-10), not a Beta or v1 supported topology.",
        "High availability is not supported (deferred).",
        "Two replicas are not supported (deferred).",
        "Horizontal scaling is deferred design work (PKG-10), not a Beta or v1 supported topology.",
        "High availability is not supported, and the single-host shape is supported.",
        "High availability is deferred, and the single-host shape is supported.",
        "The multi-host topology is deferred design work (PKG-10), and the Beta single-host shape is supported.",
        "No high availability is supported.",
        "Neither multi-host nor HA is supported.",
        "High availability is deferred, though the single-host shape is supported.",
        "High availability is not supported, although the single-host shape is supported.",
        "High availability is deferred, yet the single-host shape is supported.",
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
        "model-backend-failover-between-backends",
        "failover-between-model-backends-automatic",
        "model-backend-failover-fallback",
        "two-replica-deferred-design-work",
        "two-replicas-default-explicit-deferral",
        "not-a-support-claim",
        "model-backend-failover-on-server",
        "provider-failover-after-semicolon",
        "provider-failover-built-in",
        "llm-backend-failover-automatic",
        "factual-separate-machines",
        "deferred-ha-and-multi-replica",
        "negated-availability-deferred",
        "negated-two-replicas-deferred",
        "deferred-horizontal-scaling",
        "negated-availability-and-unrelated-positive",
        "deferred-availability-and-unrelated-positive",
        "deferred-multi-host-and-unrelated-positive",
        "prefix-negated-availability",
        "neither-nor-negated-availability",
        "deferred-availability-though-unrelated-positive",
        "negated-availability-although-unrelated-positive",
        "deferred-availability-yet-unrelated-positive",
    ],
)
def test_claim_detector_allows_deferred_and_disclaimed_wording(text: str) -> None:
    assert not find_high_availability_claims(text)


def test_claim_detector_still_flags_availability_offered_alongside_a_deferral() -> None:
    assert find_high_availability_claims("High availability is not optional.")
    assert find_high_availability_claims("High availability is supported, and the upgrade is deferred.")
    assert find_high_availability_claims("High availability is supported and it is deferred design work.")


def test_claim_detector_does_not_grant_blanket_immunity_to_a_later_section() -> None:
    text = "Higher-availability and multi-host topologies are deferred design work (PKG-10).\n\n## Proof for the two-replica shape\n\nThe two-replica Helm topology is proven end to end in kind.\n"

    claims = find_high_availability_claims(text)

    assert claims
    assert any("two-replica" in claim or "proven" in claim for claim in claims)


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
        "Kubernetes cluster with three backend replicas",
        "Docker Compose on two hosts",
        "Postgres with a standby replica",
        "one host, one runner, three backend replicas",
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
        "Kubernetes multi-replica Helm chart",
        "one host, one runner, Kubernetes multi-replica Helm chart",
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

    assert "cannot state high availability" in str(exc_info.value)


def test_supported_topologies_validate_without_import_cycle_when_version_manifest_loads_first(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys

    import farna
    import farna.topology_support as topology_support
    import farna.version_manifest as version_manifest

    monkeypatch.setattr(topology_support, "SUPPORTED_TOPOLOGIES", (_valid_supported_entry(),))
    monkeypatch.setattr(topology_support, "_declared_proof_cells", lambda: _PASSING_PROOF_CELLS)
    original = sys.modules.pop("farna.version_manifest")
    try:
        reloaded = importlib.import_module("farna.version_manifest")
        assert callable(reloaded.validate_passing_proof_cell)
    finally:
        sys.modules["farna.version_manifest"] = original
        farna.version_manifest = original
    assert version_manifest is original
    assert sys.modules["farna.version_manifest"] is original
    assert farna.version_manifest is original


def test_version_manifest_import_validates_the_current_supported_topologies(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys

    import farna
    import farna.topology_support as topology_support

    invalid = SupportedTopologyEntry(
        topology_id="named",
        support_entry="support-entry:named",
        proof=ProofCellReference(proof_cell_id="TBD"),
    )
    monkeypatch.setattr(topology_support, "SUPPORTED_TOPOLOGIES", (invalid,))
    original = sys.modules.pop("farna.version_manifest")
    try:
        with pytest.raises(InvalidDeferredTopologyError) as exc_info:
            importlib.import_module("farna.version_manifest")
        assert "declared proof cell id" in str(exc_info.value)
    finally:
        sys.modules["farna.version_manifest"] = original
        farna.version_manifest = original
    assert sys.modules["farna.version_manifest"] is original
    assert farna.version_manifest is original
