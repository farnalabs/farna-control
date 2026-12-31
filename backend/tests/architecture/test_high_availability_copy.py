"""Architecture check: no Beta or v1 surface or claim states high availability (PKG-10).

Higher-availability and multi-host topologies are deferred design work at the
Later milestone, not implied by the single-host Beta shape. This suite scans the
documentation, buyer-facing frontend copy, the deployment tree (Helm, Compose
and kind entrypoints), operational scripts, CI configuration and the shipped
plugin for high-availability claims, proves the claim detector catches a range
of claims and allows explicit deferral or negation wording, and checks the
product-map deferred register matches the machine-readable register in
:mod:`farna.topology_support`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from farna.topology_support import (
    DEFERRED_TOPOLOGIES,
    DEFERRED_TOPOLOGY_IDS,
    SUPPORTED_TOPOLOGIES,
    find_high_availability_claims,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS_ROOT = REPO_ROOT / "docs"
FRONTEND_SRC_ROOT = REPO_ROOT / "frontend" / "src"
DEPLOY_ROOT = REPO_ROOT / "deploy"
PLUGINS_ROOT = REPO_ROOT / "plugins"
GITHUB_ROOT = REPO_ROOT / ".github"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
DEFERRED_REGISTER_DOC = REPO_ROOT / "docs" / "product-map" / "infra" / "deferred-topologies.md"
FRONTEND_COPY_SUFFIXES = frozenset({".vue", ".ts", ".js", ".json", ".yaml", ".yml"})
SCRIPT_SURFACE_SUFFIXES = frozenset({".py", ".sh", ".ps1", ".mjs", ".md", ".json", ".env", ".txt"})
ROOT_COMPOSE_FILES = ("docker-compose.yml", "docker-compose.local.yml", "docker-compose.dev.yml")
_BINARY_SURFACE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".woff", ".woff2", ".zip", ".gz", ".tgz", ".whl", ".so", ".dll", ".dylib", ".pyc"})
_INJECTED_CLAIM = "\n\nHigh availability deployment is supported.\n"
#: Shipped Beta/v1 surfaces previously outside the scan: the plugin skills,
#: the full deploy tree (Compose, kind entrypoints, Helm) and .github config.
PREVIOUSLY_UNSCANNED_SHIPPED_SURFACES = (
    "plugins/modulo/skills/install/SKILL.md",
    "deploy/compose/docker-compose.coexistence.yml",
    "deploy/kind/verify_helm_runner_replicas.py",
    ".github/pipeline-heartbeat.json",
)


def _add_surfaces(surfaces: dict[str, str], root: Path, suffixes: frozenset[str], *, skip_parts: frozenset[str] = frozenset()) -> None:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in suffixes:
            continue
        if any(part in skip_parts for part in path.parts):
            continue
        surfaces[path.relative_to(REPO_ROOT).as_posix()] = path.read_text(encoding="utf-8")


def _add_text_surfaces(surfaces: dict[str, str], root: Path, *, skip_parts: frozenset[str] = frozenset()) -> None:
    """Add every shipped text file under *root*; fail closed on unexpected binary content."""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in skip_parts for part in path.parts):
            continue
        if path.suffix.lower() in _BINARY_SURFACE_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        assert "\x00" not in text, f"unexpected NUL byte in scanned shipped surface {path}"
        surfaces[path.relative_to(REPO_ROOT).as_posix()] = text


def _copy_surfaces() -> dict[str, str]:
    """Return every shipped Beta/v1 surface that carries user- or operator-facing wording."""
    surfaces: dict[str, str] = {}
    _add_text_surfaces(surfaces, DOCS_ROOT)
    _add_surfaces(surfaces, FRONTEND_SRC_ROOT, FRONTEND_COPY_SUFFIXES, skip_parts=frozenset({"__tests__"}))
    _add_surfaces(surfaces, SCRIPTS_ROOT, SCRIPT_SURFACE_SUFFIXES, skip_parts=frozenset({"__pycache__"}))
    _add_text_surfaces(surfaces, DEPLOY_ROOT, skip_parts=frozenset({"__pycache__"}))
    _add_text_surfaces(surfaces, PLUGINS_ROOT)
    _add_text_surfaces(surfaces, GITHUB_ROOT, skip_parts=frozenset({"__pycache__"}))
    for name in ROOT_COMPOSE_FILES:
        path = REPO_ROOT / name
        if path.is_file():
            surfaces[name] = path.read_text(encoding="utf-8")
    return surfaces


def test_no_beta_or_v1_surface_states_high_availability() -> None:
    surfaces = _copy_surfaces()

    assert surfaces
    offenders: list[str] = []
    for name, text in surfaces.items():
        for claim in find_high_availability_claims(text):
            offenders.append(f"  {name}: {claim!r}")
    assert not offenders, "a Beta or v1 surface or claim states high availability:\n" + "\n".join(offenders)


def test_injected_claim_is_caught_in_every_scanned_surface() -> None:
    surfaces = _copy_surfaces()

    survivors = [name for name, text in surfaces.items() if not find_high_availability_claims(text + _INJECTED_CLAIM)]
    assert not survivors, "these copy surfaces did not fail closed on an injected high-availability claim: " + ", ".join(survivors)


def test_copy_surfaces_include_the_shipped_chart_scripts_and_workflows() -> None:
    surfaces = _copy_surfaces()

    expected = (
        "deploy/helm/farna-control/values.yaml",
        "deploy/helm/farna-control/values.eks.example.yaml",
        "deploy/helm/farna-control/README.md",
        "scripts/helm-lifecycle-test.sh",
        "scripts/failure_injection_lib.py",
        "scripts/failure_injection_rehearsal.py",
        "scripts/verify_compose_coexistence.py",
        "scripts/verify_helm_runner_replicas.py",
        ".github/workflows/failure-injection-rehearsal.yml",
        ".github/workflows/coexistence-rehearsal.yml",
        ".github/workflows/real-roll-rehearsal.yml",
        "docs/deployment.md",
        "docs/operations/topology.md",
        *ROOT_COMPOSE_FILES,
        *PREVIOUSLY_UNSCANNED_SHIPPED_SURFACES,
    )
    missing = [name for name in expected if name not in surfaces]
    assert not missing, "shipped surfaces missing from the high-availability claim scan: " + ", ".join(missing)


@pytest.mark.parametrize("surface", PREVIOUSLY_UNSCANNED_SHIPPED_SURFACES)
def test_a_claim_injected_into_a_previously_unscanned_shipped_surface_is_caught(surface: str) -> None:
    text = (REPO_ROOT / surface).read_text(encoding="utf-8")

    assert not find_high_availability_claims(text)
    assert find_high_availability_claims(text + _INJECTED_CLAIM)


def test_top_of_document_disclaimer_does_not_mask_a_later_positive_claim() -> None:
    text = "Higher-availability and multi-host topologies are deferred design work (PKG-10).\n\n## Runner evidence\n\nThe two-replica Helm topology is proven end to end in kind.\n"

    assert find_high_availability_claims(text)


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
        "Multiple hosts supported.",
        "A deployment survives a replica loss.",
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
        "The two-pod topology is live-proven in kind.",
        "Live multi-node kind proof for two Helm saq-runner replicas.",
        "The chart runs two replicas by default.",
        "A rolling update keeps a ready pod serving.",
        "Helm chart maxSurge 1 / maxUnavailable 0 keeps every backend replica serving through a roll.",
        "At two or more replicas minAvailable 1 keeps the service up through a voluntary disruption.",
        "The Helm runner replica proof runs in kind.",
        "That is the topology proved by --mode distinct-engines.",
        "A second live proof runs two releases.",
        "Changing saqSystem.replicaCount: two is safe.",
        "The chart is multi-replica by default.",
        "The stack proves two real saq-runner replicas on the chart.",
        "High availability is supported and this document is not a support claim.",
        "The frontend defaults to two replicas.",
        "Two saq-runner replicas across nodes.",
        "The live kind proof exercises this path.",
        "All observed live proofs run on one host.",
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
        "multiple-hosts-bare",
        "survive-a-replica-loss",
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
        "two-replicas-rollout-leaves-worker-serving",
        "two-replicas-now-safe",
        "concurrent-replicas-safe",
        "two-pod-live-proven",
        "live-multi-node-kind-proof",
        "chart-runs-two-replicas-by-default",
        "rolling-update-keeps-serving",
        "keeps-every-backend-replica-serving",
        "keeps-the-service-up",
        "runner-replica-proof",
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
        "The Beta proven shape is Linux amd64, Docker Engine, Compose v2, one host, one runner.",
        "Higher-availability and multi-host topologies are deferred design work with named requirements and a trigger to specify them.",
        "No Beta or v1 surface or claim states high availability.",
        "High availability is not supported.",
        "The multi-host topology is explicitly unsupported.",
        "A zero-downtime upgrade is deferred design work (PKG-10) and not a Beta or v1 claim.",
        "Model backend failover uses a fallback chain and records a model_failover audit event.",
        "High availability is not yet supported.",
        "High availability is not currently supported.",
        "Higher-availability deployments, which are deferred to Later, are not supported.",
        "High availability is out of scope.",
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
        "Automatic failover between model backends is supported on the server.",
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
        "single-host-shape",
        "deferred-register",
        "no-claim",
        "not-supported",
        "unsupported-multi-host",
        "deferred-zero-downtime",
        "model-failover",
        "not-yet-supported",
        "not-currently-supported",
        "deferred-relative-clause",
        "out-of-scope",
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
        "model-backend-failover-on-server",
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
def test_claim_detector_allows_deferred_register_wording(text: str) -> None:
    assert not find_high_availability_claims(text)


def test_claim_detector_still_flags_availability_offered_alongside_a_deferral() -> None:
    assert find_high_availability_claims("High availability is not optional.")
    assert find_high_availability_claims("High availability is supported, and the upgrade is deferred.")


def test_deferred_register_document_matches_the_module() -> None:
    text = DEFERRED_REGISTER_DOC.read_text(encoding="utf-8")
    normalised = re.sub(r"\s+", " ", text)

    assert {entry.id for entry in DEFERRED_TOPOLOGIES} == DEFERRED_TOPOLOGY_IDS
    assert not SUPPORTED_TOPOLOGIES
    assert "No topology is listed as supported today" in normalised
    for entry in DEFERRED_TOPOLOGIES:
        for field in (
            entry.id,
            entry.name,
            entry.why_deferred,
            entry.trigger_to_specify.render(),
            entry.support_entry_requirement,
            entry.proof_requirement,
        ):
            assert field in normalised, f"deferred register document is missing {field!r}"
        for requirement in entry.named_requirements:
            assert requirement.id in normalised, f"deferred register document is missing requirement {requirement.id!r}"
            assert requirement.description in normalised, f"deferred register document is missing the description of {requirement.id!r}"
