"""Unit tests: the signed release-evidence manifest and offline verification (FAR-2936)."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from farna.core.crypto import generate_keypair
from farna.core.release_evidence.build import build_release_evidence
from farna.core.release_evidence.export import encode_release_evidence
from farna.core.release_evidence.model import (
    CheckOutcome,
    EvidenceGap,
    RunReference,
    SignOff,
    SkippedCheck,
    WaiverRecord,
    build_release_manifest,
    build_signoff,
)
from farna.core.release_evidence.range import ReleaseRange, build_release_range
from farna.core.release_evidence.verify import verify_release_manifest

ORG = "00000000-0000-0000-0000-0000000000aa"
CREATED_AT = "2026-12-06T10:00:00+00:00"


def _range() -> ReleaseRange:
    return build_release_range(
        "v1.0.0",
        "v1.1.0",
        [
            {"sha": "a" * 40, "subject": "feat(FAR-101): add release evidence", "author_email": "dev@example.com", "message": ""},
            {"sha": "b" * 40, "subject": "fix(FAR-102): follow up", "author_email": "reviewer@example.com", "message": ""},
        ],
    )


def _runs() -> list[RunReference]:
    return [
        RunReference(run_id="run-1", run_number=1, status="complete", record_sha256="d" * 64, matched_refs=("FAR-101",)),
        RunReference(run_id="run-2", run_number=2, status="failed", record_sha256="e" * 64, matched_refs=("FAR-102",)),
    ]


def _checks() -> list[CheckOutcome]:
    return [
        CheckOutcome(run_id="run-1", check_id="check-1", check_type="regex", outcome="pass", passed=True, score=1.0, error_code=None),
        CheckOutcome(run_id="run-2", check_id="check-2", check_type="model_judge", outcome="fail", passed=False, score=0.2, error_code=None),
        CheckOutcome(run_id="run-2", check_id="check-3", check_type="json_schema", outcome="error", passed=False, score=None, error_code="judge.timeout"),
    ]


def _skipped() -> list[SkippedCheck]:
    return [
        SkippedCheck(scope="run", run_id="run-2", name="node_output_edge", state="degraded", reason="no node-output guardrail is bound to this run"),
    ]


def _waivers() -> list[WaiverRecord]:
    return [
        WaiverRecord(
            finding_key="pkg:AGPL-3.0",
            package_name="pkg",
            licence="AGPL-3.0",
            severity="high",
            kind="waiver",
            owner_identity="operator@example.com",
            reason="reviewed",
            expires_at="2027-01-01T00:00:00+00:00",
            expired=False,
        )
    ]


def _gaps() -> list[EvidenceGap]:
    return [EvidenceGap("ci_checks", "not recorded")]


def _signoff(*, signer_emails: Sequence[str] = ("dev@example.com",)) -> SignOff:
    return build_signoff(signer_identity="Dana Signer", signer_emails=signer_emails, range_=_range(), signed_at=CREATED_AT)


def _envelope(private_pem: str, *, signoff: SignOff | None = None) -> dict[str, object]:
    return build_release_evidence(
        organisation_id=ORG,
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        range_=_range(),
        runs=_runs(),
        check_outcomes=_checks(),
        skipped_checks=_skipped(),
        waivers=_waivers(),
        gaps=_gaps(),
        signoff=signoff or _signoff(),
        private_key_pem=private_pem,
    )


class TestSignVerify:
    def test_a_signed_release_manifest_verifies_with_only_artefact_and_key(self) -> None:
        private_pem, public_pem = generate_keypair()
        result = verify_release_manifest(_envelope(private_pem), public_key_pem=public_pem)

        assert result.valid is True
        assert result.structure_ok is True
        assert result.authorship_ok is True
        assert not result.errors

    def test_a_tampered_manifest_fails_authorship(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        manifest = envelope["manifest"]
        assert isinstance(manifest, dict)
        manifest["release"]["tickets"] = ["FAR-999"]  # type: ignore[index]

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.valid is False
        assert result.authorship_ok is False
        assert "manifest signature did not verify under the supplied public key" in result.errors

    def test_a_different_key_does_not_verify(self) -> None:
        private_pem, _public_pem = generate_keypair()
        _other_private, other_public = generate_keypair()
        result = verify_release_manifest(_envelope(private_pem), public_key_pem=other_public)

        assert result.valid is False
        assert result.authorship_ok is False

    def test_a_swapped_embedded_key_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        _other_private, other_public = generate_keypair()
        envelope = _envelope(private_pem)
        envelope["verification_key"]["public_key_pem"] = other_public  # type: ignore[index]

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.valid is False
        assert "the artefact's embedded verification key is not the key supplied for verification" in result.errors

    def test_a_missing_manifest_section_is_reported(self) -> None:
        _private_pem, public_pem = generate_keypair()
        result = verify_release_manifest({"signature": {}}, public_key_pem=public_pem)

        assert result.valid is False
        assert result.structure_ok is False

    def test_wrong_kind_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        manifest = envelope["manifest"]
        assert isinstance(manifest, dict)
        manifest["kind"] = "run-pack"

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.structure_ok is False
        assert result.valid is False

    def test_non_ed25519_signature_block_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        envelope["signature"]["algorithm"] = "rsa"  # type: ignore[index]

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert result.valid is False

    def test_a_manifest_that_cannot_be_canonicalised_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        manifest = envelope["manifest"]
        assert isinstance(manifest, dict)
        manifest["release"]["bad"] = object()

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.valid is False
        assert any("cannot be canonicalised" in error for error in result.errors)


class TestManifestContent:
    def test_negative_evidence_records_counts_and_records(self) -> None:
        manifest = _envelope(generate_keypair()[0])["manifest"]
        assert isinstance(manifest, dict)
        evaluations = manifest["negative_evidence"]["evaluations"]

        assert evaluations["ran"] == 3
        assert evaluations["passed"] == 1
        assert evaluations["failed"] == 1
        assert evaluations["errored"] == 1
        assert len(evaluations["results"]) == 3

    def test_skipped_checks_and_waivers_appear(self) -> None:
        manifest = _envelope(generate_keypair()[0])["manifest"]
        assert isinstance(manifest, dict)
        negative = manifest["negative_evidence"]

        assert negative["skipped_checks"][0]["name"] == "node_output_edge"
        assert negative["waivers"][0]["owner_identity"] == "operator@example.com"
        assert negative["waivers"][0]["expires_at"] == "2027-01-01T00:00:00+00:00"
        assert negative["gaps"][0]["signal"] == "ci_checks"

    def test_runs_are_recorded_with_their_record_digest(self) -> None:
        manifest = _envelope(generate_keypair()[0])["manifest"]
        assert isinstance(manifest, dict)
        runs = manifest["runs"]

        assert [run["run_id"] for run in runs] == ["run-1", "run-2"]
        assert runs[0]["record_sha256"] == "d" * 64

    def test_the_same_inputs_canonicalise_identically(self) -> None:
        private_pem, _public_pem = generate_keypair()
        first = _envelope(private_pem)["manifest"]
        second = _envelope(private_pem)["manifest"]

        assert json.dumps(first, sort_keys=True, separators=(",", ":")) == json.dumps(second, sort_keys=True, separators=(",", ":"))


class TestSignOff:
    def test_authorship_is_recorded_when_the_signer_authored_a_commit(self) -> None:
        signoff = _signoff(signer_emails=("DEV@example.com",))

        assert signoff.authored_in_window is True
        assert signoff.authored_refs == ("a" * 40,)
        assert signoff.signer_emails == ("dev@example.com",)

    def test_a_signer_who_did_not_author_a_commit_is_recorded_as_such(self) -> None:
        signoff = _signoff(signer_emails=("nobody@example.com",))

        assert signoff.authored_in_window is False
        assert not signoff.authored_refs

    def test_no_signer_email_cannot_be_evaluated(self) -> None:
        signoff = _signoff(signer_emails=())

        assert signoff.authored_in_window is False
        assert not signoff.signer_emails

    def test_a_blank_signer_identity_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="requires a signer identity"):
            build_signoff(signer_identity="   ", signer_emails=(), range_=_range(), signed_at=CREATED_AT)


class TestExport:
    def test_the_export_is_json_and_round_trips(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        encoded = encode_release_evidence(envelope)
        decoded = json.loads(encoded)

        assert decoded == json.loads(json.dumps(envelope))
        assert verify_release_manifest(decoded, public_key_pem=public_pem).valid is True


class TestBuildManifestDirect:
    def test_build_release_manifest_orders_runs_and_results(self) -> None:
        manifest = build_release_manifest(
            organisation_id=ORG,
            exporter_identity="x",
            created_at=CREATED_AT,
            range_=_range(),
            runs=list(reversed(_runs())),
            check_outcomes=list(reversed(_checks())),
            skipped_checks=_skipped(),
            waivers=_waivers(),
            gaps=_gaps(),
            signoff=_signoff(),
        )

        assert [run["run_id"] for run in manifest["runs"]] == ["run-1", "run-2"]
        assert manifest["negative_evidence"]["evaluations"]["results"][0]["check_id"] == "check-1"


class TestVerifyStructureBranches:
    def test_every_structural_mismatch_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        manifest = envelope["manifest"]
        assert isinstance(manifest, dict)
        manifest["manifest_version"] = "0"
        manifest["release"] = "not-an-object"
        manifest["runs"] = {"not": "a list"}
        manifest["negative_evidence"] = ["not", "an", "object"]
        manifest["signoff"] = 0

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.structure_ok is False
        assert result.valid is False
        assert any("manifest_version" in error for error in result.errors)
        assert any("'release' must be an object" in error for error in result.errors)
        assert any("'runs' must be a list" in error for error in result.errors)
        assert any("'negative_evidence' must be an object" in error for error in result.errors)
        assert any("'signoff' must be an object" in error for error in result.errors)

    def test_a_signature_without_a_value_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        envelope["signature"] = {"algorithm": "ed25519"}

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert any("no signature value" in error for error in result.errors)

    def test_an_envelope_without_an_embedded_key_still_verifies(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        del envelope["verification_key"]

        assert verify_release_manifest(envelope, public_key_pem=public_pem).valid is True

    def test_an_empty_embedded_key_is_ignored(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        envelope["verification_key"] = {"algorithm": "ed25519", "public_key_pem": ""}

        assert verify_release_manifest(envelope, public_key_pem=public_pem).valid is True

    def test_an_unusable_embedded_key_is_reported(self) -> None:
        private_pem, public_pem = generate_keypair()
        envelope = _envelope(private_pem)
        envelope["verification_key"] = {"algorithm": "ed25519", "public_key_pem": "not-a-pem-key"}

        result = verify_release_manifest(envelope, public_key_pem=public_pem)

        assert result.valid is False
        assert any("not a usable PEM public key" in error for error in result.errors)
