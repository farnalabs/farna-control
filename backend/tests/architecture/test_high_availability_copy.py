"""Architecture check: no Beta or v1 surface or claim states high availability (PKG-10).

Higher-availability and multi-host topologies are deferred design work at the
Later milestone, not implied by the single-host Beta shape. This suite scans the
documentation surfaces under ``docs/`` and the buyer-facing frontend source for
high-availability claims, proves the claim detector catches a range of claims
and allows explicit deferral or negation wording, and checks the product-map
deferred register matches the machine-readable register in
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
DEFERRED_REGISTER_DOC = REPO_ROOT / "docs" / "product-map" / "infra" / "deferred-topologies.md"
FRONTEND_COPY_SUFFIXES = frozenset({".vue", ".ts", ".js", ".json", ".yaml", ".yml"})
_INJECTED_CLAIM = "\n\nHigh availability deployment is supported.\n"


def _copy_surfaces() -> dict[str, str]:
    """Return every documentation and buyer-facing frontend copy surface."""
    surfaces: dict[str, str] = {}
    for path in sorted(DOCS_ROOT.rglob("*.md")):
        surfaces[path.relative_to(REPO_ROOT).as_posix()] = path.read_text(encoding="utf-8")
    for path in sorted(FRONTEND_SRC_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in FRONTEND_COPY_SUFFIXES:
            continue
        if "__tests__" in path.parts:
            continue
        surfaces[path.relative_to(REPO_ROOT).as_posix()] = path.read_text(encoding="utf-8")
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
            entry.trigger_to_specify,
            entry.support_entry_requirement,
            entry.proof_requirement,
        ):
            assert field in normalised, f"deferred register document is missing {field!r}"
        for requirement in entry.named_requirements:
            assert requirement.id in normalised, f"deferred register document is missing requirement {requirement.id!r}"
            assert requirement.description in normalised, f"deferred register document is missing the description of {requirement.id!r}"
