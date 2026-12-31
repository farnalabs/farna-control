"""Architecture test: the SCIM acceptance contract stays frozen and complete.

FAR-3218 freezes the acceptance contract for the SCIM conformance epic
(FAR-3217) and ships the record/replay harness. This test is a cheap structural
guard, not a conformance test: it proves the contract document and the harness
exist and that every criterion AC1 to AC14 still states the observation that
passes and the evidence artefact that must exist. It never contacts a live
server.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT = REPO_ROOT / "docs" / "scim" / "acceptance-contract.md"
HARNESS = REPO_ROOT / "scripts" / "scim_conformance"

REQUIRED_CRITERIA = tuple(f"AC{number}" for number in range(1, 15))
REQUIRED_PROTOCOL_TERMS = (
    "application/scim+json",
    "invalidFilter",
    "invalidPath",
    "/Schemas",
    "/ResourceTypes",
    "externalId",
    "urn:ietf:params:scim:api:messages:2.0:Error",
)
REQUIRED_HARNESS_FILES = ("__init__.py", "__main__.py", "cli.py", "core.py", "scenarios.py", "README.md")


def _contract_text() -> str:
    assert CONTRACT.is_file(), f"missing SCIM acceptance contract at {CONTRACT}"
    return CONTRACT.read_text(encoding="utf-8")


def test_contract_has_every_criterion_heading_in_order() -> None:
    headings = re.findall(r"^## (AC\d+):", _contract_text(), flags=re.MULTILINE)
    assert headings == list(REQUIRED_CRITERIA)


def test_each_criterion_states_an_observation_and_an_evidence_artefact() -> None:
    blocks = re.split(r"^## AC\d+:", _contract_text(), flags=re.MULTILINE)[1:]
    assert len(blocks) == len(REQUIRED_CRITERIA)
    for criterion, block in zip(REQUIRED_CRITERIA, blocks, strict=True):
        assert "**Observation that passes.**" in block, f"{criterion} has no passing observation"
        assert "**Evidence artefact.**" in block, f"{criterion} has no evidence artefact"


def test_contract_names_the_protocol_surface_it_freezes() -> None:
    text = _contract_text()
    for term in REQUIRED_PROTOCOL_TERMS:
        assert term in text, f"contract no longer names {term}"


def test_contract_records_postgresql_17_11_as_the_verified_target() -> None:
    """FAR-3661: the contract's verified target install is PostgreSQL 17.11."""
    text = _contract_text()
    assert "PostgreSQL 17.11" in text
    environment = text.split("## Environment", 1)[1].split("##", 1)[0]
    assert "PostgreSQL 17.11" in environment
    ac13 = text.split("## AC13:", 1)[1].split("## AC14:", 1)[0]
    assert "`PostgreSQL 17.11`" in ac13
    assert "PostgreSQL 16" not in ac13


def test_harness_is_a_standalone_cli_not_a_test_module() -> None:
    for filename in REQUIRED_HARNESS_FILES:
        assert (HARNESS / filename).is_file(), f"missing harness file {filename}"
    readme = (HARNESS / "README.md").read_text(encoding="utf-8")
    assert "--scenario" in readme
    assert "capture" in readme
    assert "replay" in readme
