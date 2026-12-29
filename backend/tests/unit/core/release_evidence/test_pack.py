"""Unit tests: the release pack builds, verifies offline and rejects tampering."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from farna.core.crypto import generate_keypair
from farna.core.evidence_pack.verify import verify_evidence_pack
from farna.core.release_evidence import pack as pack_module
from farna.core.release_evidence.pack import ReleasePackError, build_release_pack, run_record_path, verify_release_pack
from farna.core.release_evidence.verify import verify_release_manifest
from tests.unit.core.release_evidence._release_support import RECORD, RUN_ID, edit_json, members_of, release_pack, resigned, zipped

RECORD_PATH = run_record_path(RUN_ID)


@pytest.fixture(scope="module")
def keys() -> tuple[str, str]:
    return generate_keypair()


@pytest.fixture(scope="module")
def data(keys: tuple[str, str]) -> bytes:
    return release_pack(keys[0])


def _set_member(data: bytes, name: str, content: bytes | None) -> bytes:
    members = members_of(data)
    if content is None:
        del members[name]
    else:
        members[name] = content
    return zipped(members)


class TestValidPack:
    def test_it_verifies_with_only_the_published_key(self, data: bytes, keys: tuple[str, str]) -> None:
        result = verify_release_pack(data, public_key_pem=keys[1])

        assert result.valid is True, result.errors
        assert not result.errors
        assert result.manifest is not None
        assert result.manifest["release"]["from_ref"] == "v1.0.0"
        assert result.to_dict()["valid"] is True

    def test_it_carries_the_exact_run_record_bytes(self, data: bytes) -> None:
        assert members_of(data)[RECORD_PATH] == RECORD

    def test_the_contained_manifest_verifies_on_its_own(self, data: bytes, keys: tuple[str, str]) -> None:
        envelope = json.loads(members_of(data)["release-evidence.json"])

        assert verify_release_manifest(envelope, public_key_pem=keys[1]).valid is True

    def test_it_is_an_ordinary_evidence_pack(self, data: bytes, keys: tuple[str, str]) -> None:
        import base64

        members = members_of(data)
        pack = json.loads(members.pop("pack.json"))
        pack["files"] = {name: {"content_b64": base64.b64encode(content).decode()} for name, content in members.items()}

        assert verify_evidence_pack(pack, public_key_pem=keys[1]).valid is True

    def test_the_same_inputs_give_the_same_bytes(self, keys: tuple[str, str]) -> None:
        assert release_pack(keys[0]) == release_pack(keys[0])


class TestTampering:
    @pytest.mark.parametrize(
        ("member", "content"),
        [
            (RECORD_PATH, b'{"status":"failed"}'),
            (RECORD_PATH, None),
            ("runs/added/run-record.json", b"{}"),
            ("notes.txt", b"added"),
            ("audit-events.ndjson", None),
            ("release-evidence.json", None),
            ("pack.json", None),
        ],
    )
    def test_a_changed_added_or_removed_file_fails(self, data: bytes, keys: tuple[str, str], member: str, content: bytes | None) -> None:
        result = verify_release_pack(_set_member(data, member, content), public_key_pem=keys[1])

        assert result.valid is False
        assert result.errors

    def test_a_changed_pack_manifest_field_fails(self, data: bytes, keys: tuple[str, str]) -> None:
        tampered = edit_json(data, "pack.json", lambda doc: doc["manifest"].update(exporter_identity="someone-else"))

        assert verify_release_pack(tampered, public_key_pem=keys[1]).valid is False

    def test_a_changed_release_manifest_field_fails(self, data: bytes, keys: tuple[str, str]) -> None:
        tampered = edit_json(data, "release-evidence.json", lambda doc: doc["manifest"]["signoff"].update(authored_in_window=True))

        assert verify_release_pack(tampered, public_key_pem=keys[1]).valid is False

    def test_the_wrong_key_fails_and_is_reported_as_a_key_mismatch(self, data: bytes) -> None:
        result = verify_release_pack(data, public_key_pem=generate_keypair()[1])

        assert result.valid is False
        assert result.key_mismatch is True

    def test_an_unusable_key_is_invalid_not_a_crash(self, data: bytes) -> None:
        assert verify_release_pack(data, public_key_pem="not-a-key").valid is False


class TestKeyHolderInconsistencies:
    """Both signatures valid: only the release cross-checks can catch these."""

    @pytest.mark.parametrize(
        ("edit", "expected"),
        [
            (lambda m: m["runs"][0].update(record_sha256="0" * 64), "does not match the release manifest's digest"),
            (lambda m: m["runs"].append(dict(m["runs"][0])), "names a run more than once"),
            (lambda m: m["runs"].append({"run_id": "ghost", "record_sha256": "0" * 64}), "is missing"),
            (lambda m: m.update(runs=[]), "a run record the release does not name"),
            (lambda m: m.update(runs=["not-an-object"]), "runs are malformed"),
            (lambda m: m.update(runs="not-a-list"), "runs are malformed"),
            (lambda m: m.update(organisation_id="another-org"), "different organisations"),
        ],
    )
    def test_the_inconsistency_is_reported(self, data: bytes, keys: tuple[str, str], edit, expected: str) -> None:
        result = verify_release_pack(resigned(data, keys[0], edit), public_key_pem=keys[1])

        assert result.valid is False
        assert any(expected in error for error in result.errors), result.errors


class TestHostileInput:
    @pytest.mark.parametrize(
        "name",
        ["../escape", "/absolute", "a\\b", "C:/drive", "a//b", "a/./b"],
    )
    def test_an_unsafe_member_name_is_rejected(self, keys: tuple[str, str], name: str) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("placeholder")
            info.filename = name
            archive.writestr(info, b"x")

        result = verify_release_pack(buffer.getvalue(), public_key_pem=keys[1])

        assert result.valid is False
        assert "unsafe member name" in result.errors[0]

    def test_a_duplicate_member_is_rejected(self, keys: tuple[str, str]) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("a", b"1")
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr("a", b"2")

        result = verify_release_pack(buffer.getvalue(), public_key_pem=keys[1])

        assert "duplicate member" in result.errors[0]

    @pytest.mark.parametrize(
        ("limit", "value", "expected"),
        [
            ("MAX_PACK_BYTES", 10, "larger than the size limit"),
            ("_MAX_MEMBERS", 1, "too many members"),
            ("_MAX_MEMBER_BYTES", 10, "uncompressed content exceeds"),
            ("_MAX_TOTAL_BYTES", 10, "uncompressed content exceeds"),
        ],
    )
    def test_the_read_limits_are_enforced(self, data: bytes, keys: tuple[str, str], monkeypatch: pytest.MonkeyPatch, limit: str, value: int, expected: str) -> None:
        monkeypatch.setattr(pack_module, limit, value)

        result = verify_release_pack(data, public_key_pem=keys[1])

        assert result.valid is False
        assert expected in result.errors[0]

    @pytest.mark.parametrize(
        "payload",
        [
            b"",
            b"PK\x03\x04 not really a zip",
            zipped({}),
            zipped({"pack.json": b"[]", "release-evidence.json": b"{}"}),
            zipped({"pack.json": b"\xff", "release-evidence.json": b"{}"}),
            zipped({"pack.json": b"[" * 100_000, "release-evidence.json": b"{}"}),
            zipped({"pack.json": b'{"files": {}}', "release-evidence.json": b"{}"}),
            zipped({"pack.json": b"{}", "release-evidence.json": b"{}"}),
            zipped({"pack.json": b'{"manifest": 1, "signature": 2}', "release-evidence.json": b'{"manifest": 3}'}),
        ],
        ids=["empty", "truncated", "no-members", "list-envelope", "bad-utf8", "deep-nesting", "embedded-files", "empty-documents", "wrong-types"],
    )
    def test_garbage_is_invalid_rather_than_a_crash(self, keys: tuple[str, str], payload: bytes) -> None:
        result = verify_release_pack(payload, public_key_pem=keys[1])

        assert result.valid is False
        assert result.errors


class TestBuildLimits:
    def _envelope(self, data: bytes) -> dict:
        return json.loads(members_of(data)["release-evidence.json"])

    def test_run_records_must_match_the_manifest(self, data: bytes, keys: tuple[str, str]) -> None:
        with pytest.raises(ReleasePackError, match="do not match"):
            build_release_pack(self._envelope(data), {}, private_key_pem=keys[0])

    @pytest.mark.parametrize(("limit", "expected"), [("_MAX_MEMBER_BYTES", "member limits"), ("MAX_PACK_BYTES", "size limit"), ("_MAX_TOTAL_BYTES", "size limit")])
    def test_a_pack_that_could_not_be_verified_is_not_built(self, data: bytes, keys: tuple[str, str], monkeypatch: pytest.MonkeyPatch, limit: str, expected: str) -> None:
        monkeypatch.setattr(pack_module, limit, 10)

        with pytest.raises(ReleasePackError, match=expected):
            build_release_pack(self._envelope(data), {RUN_ID: RECORD}, private_key_pem=keys[0])
