"""Tests: offline-verifiable evidence packs, Ed25519 signed (FAR-1697)."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import farna.core.evidence_pack.verify as verify_module
from farna.cli.evidence import evidence as evidence_cli
from farna.core.audit_logger import compute_event_hash
from farna.core.audit_logger.hashing import compute_event_hash as direct_compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import (
    AUDIT_EVENTS_FILE,
    EvidenceSigningError,
    build_evidence_pack,
    canonical_json_bytes,
    configured_public_key_pem,
    decode_ndjson,
    encode_ndjson,
    key_fingerprint,
    public_key_pem_from_private,
    recompute_chain,
    sign_manifest,
    verify_evidence_pack,
)
from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
from farna.core.evidence_pack.redaction import EXCLUSION_MANIFEST_NOTE, PACK_EXCLUDED_FIELDS
from farna.core.evidence_pack.verify import (
    OUTCOME_NOT_VERIFIED,
    OUTCOME_TAMPERED,
    OUTCOME_UNCHECKED,
    OUTCOME_UNSIGNED,
    OUTCOME_VERIFIED,
)

ORG = "00000000-0000-0000-0000-0000000000aa"
CREATED_AT = "2026-10-13T12:00:00+00:00"


def _make_events() -> list[dict[str, Any]]:
    """A two-event, correctly-linked audit chain, in the export dict shape."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    specs = (("event.a", {}), ("event.b", {"x": 1}))
    for index, (event_type, payload) in enumerate(specs, start=1):
        event_id = f"00000000-0000-0000-0000-00000000000{index}"
        created_at = f"2026-01-0{index}T00:00:00+00:00"
        previous_hash = previous
        previous = compute_event_hash(event_type, None, None, None, payload, None, previous_hash, event_id, ORG, created_at)
        events.append(
            {
                "id": event_id,
                "event_type": event_type,
                "actor_user_id": None,
                "resource_type": None,
                "resource_id": None,
                "payload_json": payload,
                "request_id": None,
                "previous_hash": previous_hash,
                "created_at": created_at,
            }
        )
    return events


def _keypair() -> tuple[str, str]:
    private_pem, public_pem = generate_keypair()
    return private_pem, public_pem


def _build(
    private_pem: str,
    *,
    events: list[dict[str, Any]] | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    return build_evidence_pack(
        organisation_id=ORG,
        events=events if events is not None else _make_events(),
        extra_files=extra_files,
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
    )


class TestSignVerifyRoundTrip:
    def test_valid_pack_verifies_with_only_artefact_and_key(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True
        assert result.authorship_ok is True
        assert result.files_ok is True
        assert result.chain_ok is True
        assert result.manifest_ok is True
        assert not result.errors

    def test_pre_scope_manifest_still_verifies(self) -> None:
        """A pack signed before FAR-2903 added scope/gaps must still verify.

        The org-wide pack issued before this PR has a correctly-signed v1
        manifest with no ``scope``/``gaps`` in its ``audit_chain``. Verification
        must treat those as their defaults (``"org"`` / ``0``) rather than
        declaring the signed artefact invalid.
        """
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        del pack["manifest"]["audit_chain"]["scope"]
        del pack["manifest"]["audit_chain"]["gaps"]
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is True
        assert result.chain_ok is True
        assert result.valid is True, result.errors

    def test_pack_is_self_describing_and_json_serialisable(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)

        assert pack["signature"]["algorithm"] == "ed25519"
        assert pack["signature"]["key_id"] == key_fingerprint(public_pem)
        assert pack["verification_key"]["public_key_pem"] == public_pem
        assert AUDIT_EVENTS_FILE in pack["files"]
        # Round-trips through the wire form the CLI reads.
        assert json.loads(json.dumps(pack))["manifest"] == pack["manifest"]

    def test_key_fingerprint_is_stable_and_short(self) -> None:
        _, public_pem = _keypair()
        assert key_fingerprint(public_pem) == key_fingerprint(public_pem)
        assert len(key_fingerprint(public_pem)) == 16


class TestAuthorship:
    def test_verify_fails_under_a_different_key(self) -> None:
        private_pem, _ = _keypair()
        _, other_public = _keypair()
        pack = _build(private_pem)

        result = verify_evidence_pack(pack, public_key_pem=other_public)

        assert result.valid is False
        assert result.authorship_ok is False

    def test_manifest_tamper_after_signing_fails_authorship(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert result.valid is False

    def test_embedded_key_swap_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        _, other_public = _keypair()
        pack = _build(private_pem)
        pack["verification_key"]["public_key_pem"] = other_public

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert any("embedded verification key" in message for message in result.errors)


class TestFileIntegrity:
    def test_digest_mismatch_on_an_extra_file_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, extra_files={"notes.txt": b"hello"})
        pack["files"]["notes.txt"]["content_b64"] = base64.b64encode(b"HELLO").decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False
        assert result.valid is False

    def test_missing_listed_file_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, extra_files={"notes.txt": b"hello"})
        del pack["files"]["notes.txt"]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False

    def test_unlisted_file_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["files"]["smuggled.txt"] = {"content_b64": base64.b64encode(b"x").decode("ascii")}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False


class TestChainReverification:
    def test_tampered_chain_claim_is_caught_even_when_re_signed(self) -> None:
        """A malicious exporter that lies about the chain cannot pass."""
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        # Falsify the signed chain claim, then re-sign so authorship still holds
        # — proving the verifier catches the lie, not merely a broken signature.
        pack["manifest"]["audit_chain"]["head_hash"] = "0" * 64
        pack["manifest"]["audit_chain"]["valid"] = False
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is True
        assert result.files_ok is True
        assert result.chain_ok is False
        assert result.valid is False
        assert any("audit chain" in message for message in result.errors)

    def test_broken_link_is_detected_by_recompute(self) -> None:
        events = _make_events()
        events[1]["previous_hash"] = "deadbeef"

        chain = recompute_chain(events, ORG)

        assert chain["valid"] is False
        assert chain["first_gap_index"] == 1
        assert chain["first_tampered_id"] == events[1]["id"]

    def test_empty_chain_is_a_valid_empty_chain(self) -> None:
        chain = recompute_chain([], ORG)

        assert chain["valid"] is True
        assert chain["head_hash"] is None
        assert chain["event_count"] == 0

    def test_mutated_event_payload_changes_the_recomputed_head(self) -> None:
        events = _make_events()
        original = recompute_chain(events, ORG)["head_hash"]
        events[0]["payload_json"] = {"tampered": True}

        assert recompute_chain(events, ORG)["head_hash"] != original

    def test_org_chain_records_scope_and_zero_gaps(self) -> None:
        chain = recompute_chain(_make_events(), ORG)

        assert chain["scope"] == "org"
        assert chain["gaps"] == 0

    def test_run_scope_reanchors_across_interleaved_events(self) -> None:
        """A run's events are a subsequence: an interleaved event is a gap, not a break."""
        full = _make_events()
        # Re-link the second event to a *different* predecessor to simulate another
        # run's event sitting between this run's two events.
        gap_event = dict(full[1])
        gap_event["id"] = "00000000-0000-0000-0000-000000000099"
        gap_event["previous_hash"] = "f" * 64

        chain = recompute_chain([full[0], gap_event], ORG, scope="run")

        assert chain["valid"] is True
        assert chain["scope"] == "run"
        assert chain["gaps"] == 1
        assert chain["first_gap_index"] is None

    def test_run_scope_without_gaps_reports_zero(self) -> None:
        chain = recompute_chain(_make_events(), ORG, scope="run")

        assert chain["valid"] is True
        assert chain["gaps"] == 0
        assert chain["head_hash"] == recompute_chain(_make_events(), ORG)["head_hash"]

    def test_gapped_run_chain_can_leave_its_first_event_unlinked(self) -> None:
        """A gap severs hash inheritance, so mutating the unlinked first event
        need not change the run-chain summary (FAR-3141 documents this limit).

        The linkage check is not a per-event tamper proof: the pack's tamper
        defence is the signed manifest's per-file SHA-256. This test pins the
        limitation so a code change that links the first event across a gap must
        update the documentation.
        """
        full = _make_events()
        gapped = [full[0], dict(full[1])]
        # Sever inheritance between the two included events: the second's
        # recorded predecessor is a different run's event, so the walk crosses a
        # gap and the first event's derived hash no longer feeds the second.
        gapped[1]["previous_hash"] = "f" * 64

        before = recompute_chain(gapped, ORG, scope="run")
        gapped[0]["payload_json"] = {"tampered": True}
        after = recompute_chain(gapped, ORG, scope="run")

        assert before["gaps"] == 1
        assert after["valid"] is True
        assert after["event_count"] == before["event_count"]
        assert after["gaps"] == before["gaps"]
        assert after["head_hash"] == before["head_hash"]

    def test_org_scope_still_flags_a_broken_link_in_a_run_scope_pack(self) -> None:
        """The strict gapless check is preserved for org-scoped packs."""
        events = _make_events()
        events[1]["previous_hash"] = "deadbeef"

        assert recompute_chain(events, ORG, scope="org")["valid"] is False


class TestCanonicalSerialisation:
    def test_key_order_does_not_change_the_canonical_bytes(self) -> None:
        first = {"b": 2, "a": 1}
        second = {"a": 1, "b": 2}
        assert canonical_json_bytes(first) == canonical_json_bytes(second)

    def test_ndjson_round_trips(self) -> None:
        events = _make_events()
        assert decode_ndjson(encode_ndjson(events)) == events

    def test_ndjson_rejects_a_non_object_record(self) -> None:
        with pytest.raises(ValueError, match="non-object record"):
            decode_ndjson(b"[1, 2, 3]\n")

    def test_ndjson_ignores_blank_lines(self) -> None:
        events = _make_events()
        blank_padded = encode_ndjson(events[:1]) + b"\n  \n" + encode_ndjson(events[1:])
        assert decode_ndjson(blank_padded) == events

    def test_ndjson_rejects_a_non_json_line(self) -> None:
        with pytest.raises(ValueError, match="non-JSON line"):
            decode_ndjson(b"not json\n")

    def test_ndjson_rejects_a_deeply_nested_line_as_valueerror(self) -> None:
        # A ~50000-level nested value exhausts the JSON decoder's recursion limit;
        # decode_ndjson must wrap that as ValueError so the chain check reads
        # "unavailable" (unchecked), not a crashing RecursionError.
        deeply_nested = ("[" * 50_000 + "]" * 50_000).encode()

        with pytest.raises(ValueError, match="non-JSON line"):
            decode_ndjson(deeply_nested)


class TestSigningFailsClosed:
    def test_build_without_a_configured_key_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core.evidence_pack import signing

        monkeypatch.setattr(signing, "get_settings", lambda: SimpleNamespace(evidence_signing_key=""))

        with pytest.raises(EvidenceSigningError, match="No evidence signing key configured"):
            build_evidence_pack(organisation_id=ORG, events=[], private_key_pem=None)

    def test_non_ed25519_key_is_rejected(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        rsa_pem = (
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
            .private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            .decode()
        )

        with pytest.raises(EvidenceSigningError, match="could not sign the evidence manifest"):
            build_evidence_pack(
                organisation_id=ORG,
                events=[],
                exporter_identity="t",
                created_at=CREATED_AT,
                private_key_pem=rsa_pem,
            )


class TestHostileInput:
    def test_empty_pack_does_not_raise(self) -> None:
        _, public_pem = _keypair()
        result = verify_evidence_pack({}, public_key_pem=public_pem)
        assert result.valid is False
        assert not result.manifest_ok

    def test_malformed_manifest_shape_is_reported(self) -> None:
        _, public_pem = _keypair()
        pack: dict[str, Any] = {
            "manifest": {"files": "not-a-list"},
            "signature": {"algorithm": "ed25519", "value": "x"},
            "files": {},
        }
        result = verify_evidence_pack(pack, public_key_pem=public_pem)
        assert result.valid is False
        assert result.manifest_ok is False


class TestHashingIsSharedWithAuditLogger:
    def test_alias_is_the_same_implementation(self) -> None:
        assert compute_event_hash is direct_compute_event_hash


class TestEvidenceCli:
    def test_verify_command_exits_zero_for_a_valid_pack(self, tmp_path: Path) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code == 0
        assert "VALID" in result.output

    def test_verify_command_exits_nonzero_for_a_tampered_pack(self, tmp_path: Path) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

        assert result.exit_code == 1
        assert '"valid": false' in result.output

    def test_verify_command_exits_two_for_an_unsupported_pack_version(self, tmp_path: Path) -> None:
        """FAR-3277: the CLI path refuses an unknown format version as unchecked.

        The pack is correctly signed after the version mutation, so the CLI exit
        code 2 can only come from the enforced ``pack_version`` check flowing
        through the shared ``run_verify_command`` path - the same path every caller
        (CLI, any MCP verifier) uses.
        """
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["pack_version"] = "2"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), "--json"])

        assert result.exit_code == 2
        assert '"outcome": "unchecked"' in result.output

    def test_verify_help_documents_the_enforced_pack_version(self) -> None:
        """FAR-3277: the CLI help names the enforced version check and its outcome."""
        result = CliRunner().invoke(evidence_cli, ["verify", "--help"])

        assert result.exit_code == 0
        assert "pack_version" in result.output
        assert "unchecked" in result.output
        assert "unsupported" in result.output


def _rsa_private_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )


def _file_entry(pack: dict[str, Any], path: str) -> dict[str, Any]:
    for entry in pack["manifest"]["files"]:
        if entry["path"] == path:
            return entry
    raise AssertionError(f"no manifest entry for {path!r}")


class TestManifestShapeValidation:
    def _pack_and_key(self) -> tuple[dict[str, Any], str]:
        private_pem, public_pem = _keypair()
        return _build(private_pem), public_pem

    def test_audit_chain_that_is_not_an_object_is_reported(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["manifest"]["audit_chain"] = "not-an-object"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert result.chain_ok is False
        assert "manifest 'audit_chain' must be an object" in result.errors

    def test_non_mapping_file_entry_is_reported(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["manifest"]["files"].append("not-an-object")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert result.files_ok is False
        assert any("file entries must be objects" in message for message in result.errors)

    def test_file_entry_without_string_path_or_digest_is_reported(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["manifest"]["files"].append({"path": None, "sha256": None, "size": 1})

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any("string 'path' and 'sha256'" in message for message in result.errors)

    def test_file_entry_with_non_integer_size_is_reported(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["manifest"]["files"].append({"path": "p", "sha256": "d", "size": "big"})

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert any("integer 'size'" in message for message in result.errors)

    def test_a_non_mapping_redaction_descriptor_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["redaction"] = "not-an-object"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert "manifest 'redaction' must be an object" in result.errors

    def test_an_audit_chain_missing_a_required_field_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        del pack["manifest"]["audit_chain"]["head_hash"]
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.manifest_ok is False
        assert "manifest audit_chain is missing 'head_hash'" in result.errors


class TestAuthorshipBlockValidation:
    def test_non_ed25519_algorithm_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["signature"] = {"algorithm": "rsa", "value": "x"}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert any("ed25519 algorithm" in message for message in result.errors)

    def test_missing_signature_value_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["signature"] = {"algorithm": "ed25519", "value": ""}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert any("no signature value" in message for message in result.errors)

    def test_manifest_that_cannot_be_canonicalised_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["organisation_id"] = {"not", "json", "serialisable"}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert any("cannot be canonicalised" in message for message in result.errors)


class TestFileIntegrityEdges:
    def test_declared_size_that_disagrees_with_digest_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, extra_files={"notes.txt": b"hello"})
        _file_entry(pack, "notes.txt")["size"] += 1

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False
        assert any("size does not match" in message for message in result.errors)

    def test_non_string_content_is_treated_as_missing(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["files"][AUDIT_EVENTS_FILE] = {"content_b64": 123}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False
        assert result.chain_ok is False

    def test_invalid_base64_content_is_treated_as_missing(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["files"][AUDIT_EVENTS_FILE] = {"content_b64": "!!! not base64 !!!"}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.files_ok is False
        assert result.chain_ok is False


class TestChainFileEdges:
    def test_missing_events_file_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        del pack["files"][AUDIT_EVENTS_FILE]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.chain_ok is False
        assert any("missing the audit-events file" in message for message in result.errors)

    def test_undecodable_events_file_is_caught(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["files"][AUDIT_EVENTS_FILE] = {"content_b64": base64.b64encode(b"this is not json\n").decode("ascii")}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.chain_ok is False
        assert any("could not be decoded" in message for message in result.errors)


class TestEmbeddedKeyCrossCheck:
    def test_empty_embedded_key_is_ignored(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["verification_key"] = {"public_key_pem": ""}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True
        assert not any("embedded" in message for message in result.errors)

    def test_non_string_embedded_key_is_ignored(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["verification_key"] = {"public_key_pem": 123}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is True

    def test_unusable_embedded_key_is_reported(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["verification_key"] = {"public_key_pem": "not-a-pem"}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert any("not a usable PEM" in message for message in result.errors)


class TestChainBreakWithoutId:
    def test_break_on_event_without_id_reports_none(self) -> None:
        chain = recompute_chain([{"previous_hash": "bogus"}], ORG)

        assert chain["valid"] is False
        assert chain["first_gap_index"] == 0
        assert chain["first_tampered_id"] is None


class TestSigningKeyEdges:
    def test_non_ed25519_private_key_cannot_derive_a_public_key(self) -> None:
        with pytest.raises(EvidenceSigningError, match="not an Ed25519 private key"):
            public_key_pem_from_private(_rsa_private_pem())

    def test_configured_public_key_is_derived_from_settings(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from farna.core.evidence_pack import signing

        private_pem, public_pem = _keypair()
        monkeypatch.setattr(signing, "get_settings", lambda: SimpleNamespace(evidence_signing_key=private_pem))

        assert configured_public_key_pem() == public_pem


class TestBuildValidation:
    def test_duplicate_bundle_path_is_rejected(self) -> None:
        private_pem, _ = _keypair()

        with pytest.raises(ValueError, match="duplicate bundle file path"):
            build_evidence_pack(
                organisation_id=ORG,
                events=[],
                extra_files={AUDIT_EVENTS_FILE: b"shadow"},
                private_key_pem=private_pem,
            )

    def test_non_bytes_bundle_content_is_rejected(self) -> None:
        private_pem, _ = _keypair()

        with pytest.raises(TypeError, match="content must be bytes"):
            build_evidence_pack(
                organisation_id=ORG,
                events=[],
                extra_files={"notes.txt": "not-bytes"},  # type: ignore[dict-item]
                private_key_pem=private_pem,
            )


class TestEvidenceCommandRegistration:
    def test_conflicting_registration_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.cli.main as cli_main

        monkeypatch.setitem(cli_main.cli.commands, "evidence", object())

        with pytest.raises(RuntimeError, match="already registered"):
            cli_main._init_once_register_evidence_command()


class TestEvidenceCliErrors:
    def _write_key(self, tmp_path: Path) -> Path:
        _, public_pem = _keypair()
        key_path = tmp_path / "key.pem"
        key_path.write_text(public_pem, encoding="utf-8")
        return key_path

    def test_non_json_pack_is_reported(self, tmp_path: Path) -> None:
        pack_path = tmp_path / "pack.json"
        pack_path.write_text("{ not json", encoding="utf-8")
        key_path = self._write_key(tmp_path)

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "could not read the evidence pack" in result.output

    def test_non_object_pack_root_is_reported(self, tmp_path: Path) -> None:
        pack_path = tmp_path / "pack.json"
        pack_path.write_text("[1, 2, 3]", encoding="utf-8")
        key_path = self._write_key(tmp_path)

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "must be a JSON object" in result.output

    def test_unreadable_public_key_is_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, public_pem = _keypair()
        pack_path = tmp_path / "pack.json"
        pack_path.write_text(json.dumps(_build(private_pem)), encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text(public_pem, encoding="utf-8")

        real_read_text = Path.read_text

        def _fake_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == key_path:
                raise OSError("permission denied")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _fake_read_text)

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code != 0
        assert "could not read the public key" in result.output

    def test_human_output_lists_errors(self, tmp_path: Path) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"
        pack_path = tmp_path / "pack.json"
        pack_path.write_text(json.dumps(pack), encoding="utf-8")
        key_path = tmp_path / "key.pem"
        key_path.write_text(public_pem, encoding="utf-8")

        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path)])

        assert result.exit_code == 1
        assert "INVALID" in result.output
        assert "error:" in result.output


class TestEvidencePublicKeyCli:
    def test_prints_the_configured_pem(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, public_pem = _keypair()
        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", lambda: public_pem)

        result = CliRunner().invoke(evidence_cli, ["public-key"])

        assert result.exit_code == 0
        assert public_pem.strip() in result.output

    def test_json_flag_emits_the_key_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, public_pem = _keypair()
        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", lambda: public_pem)

        result = CliRunner().invoke(evidence_cli, ["public-key", "--json"])

        assert result.exit_code == 0
        assert '"algorithm": "ed25519"' in result.output
        assert key_fingerprint(public_pem) in result.output

    def test_unconfigured_key_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise() -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", _raise)
        # Isolate the launcher data dir: a developer machine may have a native
        # install whose minted key the CLI would otherwise fall back to.
        monkeypatch.setattr("farna.launcher.entry.default_data_dir", lambda: None)

        result = CliRunner().invoke(evidence_cli, ["public-key"])

        assert result.exit_code != 0
        assert "No evidence signing key configured" in result.output

    def test_malformed_data_dir_key_is_a_clean_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        key_path = data_dir / "evidence-signing-key.pem"
        key_path.write_text("not a pem key", encoding="utf-8")
        (data_dir / "config.env").write_text(
            f"FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE={key_path}\n",
            encoding="utf-8",
        )

        def _raise() -> str:
            raise EvidenceSigningError("No evidence signing key configured")

        monkeypatch.setattr("farna.core.evidence_pack.configured_public_key_pem", _raise)

        result = CliRunner().invoke(evidence_cli, ["public-key", "--data-dir", str(data_dir)])

        assert result.exit_code != 0
        assert "not a usable Ed25519 private key" in result.output
        assert "Traceback" not in result.output


def _broken_events() -> list[dict[str, Any]]:
    """A chain whose second link points at a predecessor that does not exist."""
    events = _make_events()
    events[1]["previous_hash"] = "deadbeef"
    return events


class TestVerifyOutcomeVocabulary:
    """FAR-2813: every verify path fails closed to an explicit non-verified outcome.

    Each test exercises the real ``verify_evidence_pack`` path (a pack built by
    the real exporter, or a structurally-real hostile variant of it) and pins
    the outcome, so the VERIFIED-vs-UNCHECKED distinction cannot silently
    regress.
    """

    def _pack_and_key(self) -> tuple[dict[str, Any], str]:
        private_pem, public_pem = _keypair()
        return _build(private_pem), public_pem

    def test_a_valid_pack_reads_verified(self) -> None:
        pack, public_pem = self._pack_and_key()

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True

    @pytest.mark.parametrize(
        ("version", "expected_got"),
        [
            pytest.param("2", "'2'", id="unsupported-string"),
            pytest.param("x" * 64, repr("x" * 64), id="exactly-64-not-truncated"),
            pytest.param("x" * 65, repr("x" * 64 + "..."), id="65-truncated"),
            pytest.param("x" * 100, repr("x" * 64 + "..."), id="overlong-string-bounded"),
            pytest.param(2, "int", id="int"),
            pytest.param(1, "int", id="int-one-no-coercion"),
            pytest.param(1.0, "float", id="float-one-no-coercion"),
            pytest.param(True, "bool", id="bool"),
            pytest.param(None, "NoneType", id="none"),
            pytest.param(["1"], "list", id="list"),
        ],
    )
    def test_an_unrecognised_pack_version_reads_unchecked(self, version: Any, expected_got: str) -> None:
        """FAR-3277: only a string in the supported set may verify.

        The manifest is mutated and re-signed, so authorship still holds: the pack
        is refused solely because its declared format version is not a supported
        string. An integer, bool, null or list is a contradiction, not a coercion
        candidate, and a pack from a newer format is refused, not attempted. The
        integer ``1`` and float ``1.0`` specifically pin the no-coercion rule: a
        regression that compared ``str(version)`` against the supported set would
        otherwise accept integer ``1``. The message names the offending value for
        a string (``got '2'``) and its type for a non-string (``got int``).
        """
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["pack_version"] = version
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False
        expected_message = f"manifest 'pack_version' must be a supported version string (supported: 1); got {expected_got}"
        assert expected_message in result.errors

    @pytest.mark.parametrize(
        "version",
        [
            pytest.param("2", id="unsupported-string"),
            pytest.param(2, id="int"),
            pytest.param(True, id="bool"),
            pytest.param(None, id="none"),
            pytest.param(["1"], id="list"),
            pytest.param("", id="empty-string"),
            pytest.param({}, id="dict"),
            pytest.param(1, id="int-one-no-coercion"),
            pytest.param(1.0, id="float-one-no-coercion"),
        ],
    )
    def test_an_unsupported_envelope_pack_version_reads_unchecked(self, version: Any) -> None:
        """FAR-3277: the top-level envelope's ``pack_version`` is enforced as well.

        The manifest stays at the supported ``"1"`` and the signature covers only
        the manifest, so every signed check passes; a pack whose envelope declares
        an unsupported or non-string version is still refused as ``unchecked``
        rather than verified.
        """
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        assert pack["manifest"]["pack_version"] == "1"
        pack["pack_version"] = version

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is True
        assert any("envelope 'pack_version'" in message for message in result.errors)

    def test_the_same_bad_version_in_both_places_is_reported_once(self) -> None:
        # FAR-3277: when the manifest and the envelope carry the same unsupported
        # version, the manifest error already refuses the pack; the envelope error
        # is suppressed so the refusal is reported once, not twice.
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["pack_version"] = "2"
        pack["pack_version"] = "2"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False
        version_errors = [message for message in result.errors if "pack_version" in message]
        assert version_errors == ["manifest 'pack_version' must be a supported version string (supported: 1); got '2'"]

    def test_an_absent_envelope_pack_version_relies_on_the_manifest(self) -> None:
        # FAR-3277: when the top-level envelope declares no pack_version, the
        # signed manifest's declaration is the one enforced (and "1" verifies).
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack.pop("pack_version")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True

    def test_an_unsigned_pack_with_an_unsupported_version_reads_unsigned(self) -> None:
        # Precedence pinned: the classifier checks for an absent signature value
        # first, so an unsigned pack with an unsupported version reads ``unsigned``
        # (exit 3), never ``verified`` and not ``unchecked``. The signature mapping
        # is present so the manifest validation (and its version error) runs.
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["signature"] = {"algorithm": "ed25519", "key_id": pack["signature"]["key_id"]}
        pack["manifest"]["pack_version"] = "2"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNSIGNED
        assert result.valid is False
        assert any("pack_version" in message for message in result.errors)

    def test_a_supported_string_pack_version_still_verifies(self) -> None:
        # Control for the refusal above: the genuine supported version ("1") that
        # the exporter emits still reads verified, so the refusal is keyed on the
        # value, not on the presence of the field or a re-sign.
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        assert pack["manifest"]["pack_version"] == "1"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True

    def test_the_supported_version_list_renders_every_supported_entry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(verify_module, "SUPPORTED_PACK_VERSIONS", frozenset({"1", "2"}))
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["pack_version"] = "3"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert "manifest 'pack_version' must be a supported version string (supported: 1, 2); got '3'" in result.errors

    def test_a_redaction_descriptor_is_returned_for_a_verified_pack(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["redaction"] = {"applied": True}
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True
        assert result.redaction == {"applied": True}
        assert result.to_dict()["redaction"] == {"applied": True}

    def test_a_redaction_descriptor_is_withheld_when_authorship_fails(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["redaction"] = {"applied": True}
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)
        pack["signature"]["value"] = base64.b64encode(b"\x00" * 64).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert result.valid is False
        assert result.redaction is None

    def test_oversize_blob_outranks_a_failed_signature_as_unchecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(verify_module, "_MAX_BASE64_CHARS", 4)
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["signature"]["value"] = base64.b64encode(b"\x00" * 64).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_valid_is_true_only_for_the_verified_outcome(self) -> None:
        pack, public_pem = self._pack_and_key()
        verified = verify_evidence_pack(pack, public_key_pem=public_pem)

        unsigned_pack = _build(_keypair()[0])
        del unsigned_pack["signature"]
        unsigned = verify_evidence_pack(unsigned_pack, public_key_pem=public_pem)

        assert verified.valid is True
        assert verified.outcome == OUTCOME_VERIFIED
        assert unsigned.valid is False
        assert unsigned.outcome == OUTCOME_UNSIGNED

    def test_unknown_signature_key_id_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["signature"]["key_id"] = "0" * 16

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.authorship_ok is False

    def test_absent_signature_key_id_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()
        del pack["signature"]["key_id"]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_a_different_key_reads_unchecked_never_verified(self) -> None:
        private_pem, _ = _keypair()
        _, other_public = _keypair()
        pack = _build(private_pem)

        result = verify_evidence_pack(pack, public_key_pem=other_public)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_an_unusable_supplied_key_reads_unchecked(self) -> None:
        pack, _ = self._pack_and_key()

        result = verify_evidence_pack(pack, public_key_pem="not-a-pem-key")

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_an_unusable_embedded_key_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["verification_key"]["public_key_pem"] = "not-a-pem-key"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_an_unsupported_signature_algorithm_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["signature"] = {"algorithm": "rsa", "value": "x"}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_a_non_mapping_pack_reads_unchecked_without_raising(self) -> None:
        _, public_pem = _keypair()

        result = verify_evidence_pack([1, 2, 3], public_key_pem=public_pem)  # type: ignore[arg-type]

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False
        assert result.authorship_ok is False
        assert result.files_ok is False
        assert result.chain_ok is False
        assert result.errors == ("the evidence pack must be a mapping, not list",)

    def test_a_present_signature_with_a_missing_section_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()

        result = verify_evidence_pack(
            {"manifest": pack["manifest"], "signature": pack["signature"]},
            public_key_pem=public_pem,
        )

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False
        assert result.authorship_ok is False
        assert result.files_ok is False
        assert result.chain_ok is False
        assert result.errors == ("pack is missing a manifest, signature or files section",)

    def test_an_empty_signature_value_reads_unsigned(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["signature"] = {"algorithm": "ed25519", "value": ""}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNSIGNED
        assert result.valid is False

    def test_a_missing_signature_section_reads_unsigned(self) -> None:
        pack, public_pem = self._pack_and_key()
        del pack["signature"]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNSIGNED
        assert result.valid is False

    def test_a_digest_mismatch_reads_tampered(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(b"not the signed bytes").decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert result.valid is False

    def test_a_chain_mismatch_reads_tampered(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["audit_chain"]["head_hash"] = "0" * 64
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert result.valid is False

    def test_an_unlisted_file_reads_tampered(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["files"]["smuggled.txt"] = {"content_b64": base64.b64encode(b"x").decode("ascii")}

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert result.valid is False

    def test_an_embedded_key_swap_reads_tampered(self) -> None:
        pack, public_pem = self._pack_and_key()
        _, other_public = _keypair()
        pack["verification_key"]["public_key_pem"] = other_public

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_TAMPERED
        assert result.valid is False

    def test_a_missing_provenance_document_reads_unchecked(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, extra_files={RUN_RECORD_FILE: b'{"record_version":"1"}'})
        del pack["files"][RUN_RECORD_FILE]

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.files_ok is False

    def test_a_provenance_pointer_not_covered_by_the_manifest_reads_unchecked(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, extra_files={RUN_RECORD_FILE: b'{"record_version":"1"}'})
        pack["manifest"]["run_record_file"] = "not-covered.json"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_an_oversize_declared_size_reads_unchecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(verify_module, "_MAX_FILE_BYTES", 8)
        pack, public_pem = self._pack_and_key()

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_an_oversize_base64_blob_reads_unchecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(verify_module, "_MAX_BASE64_CHARS", 4)
        pack, public_pem = self._pack_and_key()

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_a_broken_but_honestly_signed_chain_reads_outcome_not_verified(self) -> None:
        """Authentic evidence of a broken ledger must never read VERIFIED."""
        private_pem, public_pem = _keypair()
        pack = _build(private_pem, events=_broken_events())

        assert pack["manifest"]["audit_chain"]["valid"] is False
        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_NOT_VERIFIED
        assert result.valid is False
        # The artefact is internally consistent: the signed claim matches the
        # recomputation, so this is not a tampering accusation.
        assert result.chain_ok is True

    def test_an_unknown_key_id_outranks_a_secondary_tamper(self) -> None:
        """The cross-product of hostile classes still never reads verified."""
        pack, public_pem = self._pack_and_key()
        pack["signature"]["key_id"] = "0" * 16
        pack["files"][AUDIT_EVENTS_FILE]["content_b64"] = base64.b64encode(b"mutated").decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False

    def test_a_negative_declared_size_reads_unchecked(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["manifest"]["files"][0]["size"] = -1

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False

    def test_a_non_mapping_manifest_files_section_reads_unchecked(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["files"] = "not-a-list"
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_UNCHECKED
        assert result.valid is False
        assert result.manifest_ok is False
        assert "manifest 'files' must be a list" in result.errors

    def test_a_non_mapping_embedded_key_is_ignored(self) -> None:
        pack, public_pem = self._pack_and_key()
        pack["verification_key"] = "not-a-mapping"

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        # The embedded key is informational; a non-mapping value is ignored and
        # the same-key signature still verifies.
        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True

    def test_an_oversize_blob_is_never_decoded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(verify_module, "_MAX_BASE64_CHARS", 4)

        decoded = verify_module._file_bytes({"p": {"content_b64": "AAAAAAAA"}}, "p")

        assert decoded is None

    def test_the_outcome_is_serialised(self) -> None:
        pack, public_pem = self._pack_and_key()

        payload = verify_evidence_pack(pack, public_key_pem=public_pem).to_dict()

        assert payload["outcome"] == OUTCOME_VERIFIED
        assert payload["valid"] is True


def _exclusion_manifest(excluded_fields: list[str]) -> dict[str, Any]:
    return {
        "version": "1",
        "redacted_fields": [],
        "excluded_fields": excluded_fields,
        "redacted_event_count": 0,
        "note": EXCLUSION_MANIFEST_NOTE,
    }


class TestCaptureDegradedAndExclusionSurfaces:
    def test_clean_pack_serialises_the_full_result_without_optional_markers(self) -> None:
        private_pem, public_pem = _keypair()

        result = verify_evidence_pack(_build(private_pem), public_key_pem=public_pem)

        assert result.exclusion_manifest is None
        assert result.capture_degraded is None
        assert result.capture_degraded_note is None
        assert result.to_dict() == {
            "valid": True,
            "outcome": OUTCOME_VERIFIED,
            "manifest_ok": True,
            "authorship_ok": True,
            "files_ok": True,
            "chain_ok": True,
            "errors": [],
        }

    def test_capture_degraded_and_exclusion_manifest_surface_and_serialise(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        exclusion = _exclusion_manifest(sorted(PACK_EXCLUDED_FIELDS))
        pack["manifest"]["capture_degraded"] = True
        pack["manifest"]["capture_degraded_note"] = "This run record is capture-degraded and is not complete."
        pack["manifest"]["exclusion_manifest"] = exclusion
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.outcome == OUTCOME_VERIFIED
        assert result.valid is True
        assert result.capture_degraded is True
        assert result.capture_degraded_note == "This run record is capture-degraded and is not complete."
        assert result.exclusion_manifest == exclusion
        payload = result.to_dict()
        assert payload["capture_degraded"] is True
        assert payload["capture_degraded_note"] == "This run record is capture-degraded and is not complete."
        assert payload["exclusion_manifest"] == exclusion

    def test_invalid_capture_degraded_marker_and_note_are_not_surfaced(self) -> None:
        private_pem, public_pem = _keypair()
        cases: tuple[tuple[Any, Any, Any, Any], ...] = (
            ("yes", "not empty", None, "not empty"),
            (True, "", True, None),
            (True, 123, True, None),
        )
        for degraded, note, expected_degraded, expected_note in cases:
            pack = _build(private_pem)
            pack["manifest"]["capture_degraded"] = degraded
            pack["manifest"]["capture_degraded_note"] = note
            pack["signature"] = sign_manifest(pack["manifest"], private_pem)

            result = verify_evidence_pack(pack, public_key_pem=public_pem)

            assert result.capture_degraded is expected_degraded
            assert result.capture_degraded_note == expected_note

    def test_capture_degraded_and_exclusion_surfaces_are_withheld_when_authorship_fails(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["capture_degraded"] = True
        pack["manifest"]["capture_degraded_note"] = "degraded"
        pack["manifest"]["exclusion_manifest"] = _exclusion_manifest(sorted(PACK_EXCLUDED_FIELDS))
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)
        pack["signature"]["value"] = base64.b64encode(b"\x00" * 64).decode("ascii")

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.authorship_ok is False
        assert result.exclusion_manifest is None
        assert result.capture_degraded is None
        assert result.capture_degraded_note is None
        assert "capture_degraded" not in result.to_dict()

    def test_incomplete_exclusion_manifest_is_rejected(self) -> None:
        private_pem, public_pem = _keypair()
        pack = _build(private_pem)
        pack["manifest"]["exclusion_manifest"] = _exclusion_manifest([])
        pack["signature"] = sign_manifest(pack["manifest"], private_pem)

        result = verify_evidence_pack(pack, public_key_pem=public_pem)

        assert result.valid is False
        assert result.outcome == OUTCOME_TAMPERED
        assert any("exclusion manifest does not enumerate excluded field(s)" in error for error in result.errors)
