"""Unit tests: the evidence verify CLI states the outcome and maps exit codes (FAR-3146).

These tests drive the REAL ``farna-control evidence verify`` command through
Click's runner. Before FAR-3146 the command printed ``INVALID`` with every check
``ok`` and no reason for an ``outcome_not_verified`` pack, and every non-verified
outcome exited ``1`` — so a caller could not tell a tampered artefact from one
the verifier could not check. Each test pins one part of the fixed contract.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from farna.cli.evidence import evidence as evidence_cli
from farna.core.audit_logger import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import build_evidence_pack
from farna.core.evidence_pack.verify import (
    OUTCOME_NOT_VERIFIED,
    OUTCOME_TAMPERED,
    OUTCOME_UNCHECKED,
    OUTCOME_UNSIGNED,
    OUTCOME_VERIFIED,
)

_ORG = "00000000-0000-0000-0000-0000000000aa"
_CREATED_AT = "2026-12-11T12:00:00+00:00"


def _make_events(*, broken_link: bool = False) -> list[dict[str, Any]]:
    """A two-event audit chain, optionally with a broken second link."""
    events: list[dict[str, Any]] = []
    previous: str | None = None
    specs = (("event.a", {}), ("event.b", {"x": 1}))
    for index, (event_type, payload) in enumerate(specs, start=1):
        event_id = f"00000000-0000-0000-0000-00000000000{index}"
        created_at = f"2026-01-0{index}T00:00:00+00:00"
        previous_hash = previous
        previous = compute_event_hash(event_type, None, None, None, payload, None, previous_hash, event_id, _ORG, created_at)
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
    if broken_link:
        # Break the link WITHOUT altering the signed file list: the pack is
        # internally consistent (its signed audit chain records valid=false and
        # the recomputed chain agrees), so every check passes and the outcome is
        # ``outcome_not_verified`` rather than ``tampered``.
        events[1]["previous_hash"] = "deadbeef"
    return events


def _pack(private_pem: str, *, broken_link: bool = False) -> dict[str, Any]:
    return build_evidence_pack(
        organisation_id=_ORG,
        events=_make_events(broken_link=broken_link),
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=_CREATED_AT,
        private_key_pem=private_pem,
    )


def _write(tmp_path: Path, pack: dict[str, Any], public_pem: str) -> tuple[Path, Path]:
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")
    key_path.write_text(public_pem, encoding="utf-8")
    return pack_path, key_path


def _invoke(pack_path: Path, key_path: Path, *extra: str) -> Any:
    return CliRunner().invoke(evidence_cli, ["verify", str(pack_path), "--public-key", str(key_path), *extra])


class TestOutcomeNotVerified:
    def test_human_output_names_the_outcome_and_gives_a_reason(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _pack(private_pem, broken_link=True)
        pack_path, key_path = _write(tmp_path, pack, public_pem)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 4, result.output
        lines = result.output.splitlines()
        assert lines[0] == "INVALID"
        # The outcome is stated in plain words, not just VALID/INVALID.
        assert "not verified" in result.output
        # A reason is given even though every individual check is `ok` and there
        # are no `error:` lines — the exact defect this ticket fixes.
        assert "signed audit chain does not declare the evidence verified" in result.output
        assert "error:" not in result.output
        # Every individual check is `ok`, yet the result is still INVALID — the
        # outcome line is what supplies the missing explanation.
        assert "  authorship:  ok" in result.output
        assert "  files:       ok" in result.output
        assert "  audit chain: ok" in result.output
        assert "  manifest:    ok" in result.output

    def test_json_output_agrees_with_the_human_output(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _pack(private_pem, broken_link=True)
        pack_path, key_path = _write(tmp_path, pack, public_pem)

        human = _invoke(pack_path, key_path)
        machine = _invoke(pack_path, key_path, "--json")

        assert human.exit_code == 4
        assert machine.exit_code == 4
        payload = json.loads(machine.output)
        assert payload["outcome"] == OUTCOME_NOT_VERIFIED
        assert payload["valid"] is False
        assert human.output.splitlines()[0] == "INVALID"
        assert "not verified" in human.output


class TestOutcomeExitCodes:
    def test_verified_exits_zero_and_states_the_outcome(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[0] == "VALID"
        assert "verified" in result.output

    def test_tampered_exits_one_and_states_the_outcome(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _pack(private_pem)
        pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"
        pack_path, key_path = _write(tmp_path, pack, public_pem)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 1, result.output
        assert result.output.splitlines()[0] == "INVALID"
        assert "tampered" in result.output

    def test_unchecked_exits_two_when_the_supplied_key_does_not_match(self, tmp_path: Path) -> None:
        private_pem, _public_pem = generate_keypair()
        _other_private, other_public = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), other_public)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 2, result.output
        assert result.output.splitlines()[0] == "INVALID"
        assert "unchecked" in result.output

    def test_unsigned_exits_three_when_the_pack_has_no_signature(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack = _pack(private_pem)
        del pack["signature"]
        pack_path, key_path = _write(tmp_path, pack, public_pem)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 3, result.output
        assert result.output.splitlines()[0] == "INVALID"
        assert "unsigned" in result.output

    def test_usage_error_is_clicks_code_two_and_never_reaches_the_outcome_path(self, tmp_path: Path) -> None:
        """A usage error also exits 2; it is raised by Click before verification."""
        private_pem, public_pem = generate_keypair()
        pack_path, _key_path = _write(tmp_path, _pack(private_pem), public_pem)

        # --public-key is required, so Click refuses before the command body runs.
        result = CliRunner().invoke(evidence_cli, ["verify", str(pack_path)])

        assert result.exit_code == 2
        assert "Missing option" in result.output


class TestUnreadableInput:
    """A file that exists but cannot be used is "unchecked", never "tampered".

    Before this fix the read helpers raised ``click.ClickException`` (exit 1),
    which now means specifically "tampered" — so a truncated or malformed
    download was reported as tampering. Each case below drives a real read
    failure through the CLI and asserts the unchecked outcome and exit 2.
    """

    def test_unparseable_json_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        pack_path.write_text("not json at all", encoding="utf-8")

        human = _invoke(pack_path, key_path)
        machine = _invoke(pack_path, key_path, "--json")

        assert human.exit_code == 2, human.output
        assert human.output.splitlines()[0] == "INVALID"
        assert "unchecked" in human.output
        assert "could not read the evidence pack" in human.output
        payload = json.loads(machine.output)
        assert machine.exit_code == 2
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False

    def test_non_object_root_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        pack_path.write_text("[]", encoding="utf-8")

        result = _invoke(pack_path, key_path, "--json")

        assert result.exit_code == 2, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False
        assert "root must be a JSON object" in " ".join(payload["errors"])

    def test_huge_integer_pack_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        # A >4300-digit integer exceeds Python's int-string limit, so json.loads
        # raises ValueError. That is a read failure ("could not check"), never a
        # traceback that exits 1 (which would read as tampering).
        _, public_pem = generate_keypair()
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text('{"n": ' + "9" * 5000 + "}", encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")

        human = _invoke(pack_path, key_path)
        machine = _invoke(pack_path, key_path, "--json")

        assert human.exit_code == 2, human.output
        assert human.output.splitlines()[0] == "INVALID"
        assert "unchecked" in human.output
        assert "could not read the evidence pack" in human.output
        assert "Traceback" not in human.output
        payload = json.loads(machine.output)
        assert machine.exit_code == 2
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False

    def test_deeply_nested_pack_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        # ~50000 levels of nesting exhausts the JSON decoder's recursion limit, so
        # json.loads raises RecursionError. That too is "could not check", never a
        # traceback.
        _, public_pem = generate_keypair()
        pack_path = tmp_path / "pack.json"
        key_path = tmp_path / "key.pem"
        pack_path.write_text("[" * 50_000 + "]" * 50_000, encoding="utf-8")
        key_path.write_text(public_pem, encoding="utf-8")

        human = _invoke(pack_path, key_path)
        machine = _invoke(pack_path, key_path, "--json")

        assert human.exit_code == 2, human.output
        assert human.output.splitlines()[0] == "INVALID"
        assert "unchecked" in human.output
        assert "could not read the evidence pack" in human.output
        assert "Traceback" not in human.output
        payload = json.loads(machine.output)
        assert machine.exit_code == 2
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False

    def test_unreadable_key_is_unchecked_and_exits_two(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        original_read_text = Path.read_text

        def _selective_read(path: Path, *args: object, **kwargs: object) -> str:
            if path == key_path:
                raise OSError("permission denied")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _selective_read)

        result = _invoke(pack_path, key_path, "--json")

        assert result.exit_code == 2, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False
        assert "could not read the public key" in " ".join(payload["errors"])

    def test_non_utf8_pack_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        # A corrupted or non-UTF-8 download is a read failure, not tampering:
        # the decode error must route through the unchecked outcome, not escape
        # as a traceback that exits 1 (tampered).
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        pack_path.write_bytes(b"\xff\xfe\x00not utf-8")

        human = _invoke(pack_path, key_path)
        machine = _invoke(pack_path, key_path, "--json")

        assert human.exit_code == 2, human.output
        assert human.output.splitlines()[0] == "INVALID"
        assert "unchecked" in human.output
        assert "could not read the evidence pack" in human.output
        payload = json.loads(machine.output)
        assert machine.exit_code == 2
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False

    def test_non_utf8_key_is_unchecked_and_exits_two(self, tmp_path: Path) -> None:
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        key_path.write_bytes(b"\xff\xfe\x00not utf-8")

        result = _invoke(pack_path, key_path, "--json")

        assert result.exit_code == 2, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == OUTCOME_UNCHECKED
        assert payload["valid"] is False
        assert "could not read the public key" in " ".join(payload["errors"])

    def test_key_only_read_failure_reports_the_checks_it_could_still_make(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # When only the key fails to read, the pack itself is intact, so the
        # per-check breakdown must not mark every check FAILED: files, audit
        # chain and manifest were all checkable, only authorship was not.
        private_pem, public_pem = generate_keypair()
        pack_path, key_path = _write(tmp_path, _pack(private_pem), public_pem)
        original_read_text = Path.read_text

        def _selective_read(path: Path, *args: object, **kwargs: object) -> str:
            if path == key_path:
                raise OSError("permission denied")
            return original_read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _selective_read)

        result = _invoke(pack_path, key_path)

        assert result.exit_code == 2, result.output
        assert "  authorship:  FAILED" in result.output
        assert "  files:       ok" in result.output
        assert "  audit chain: ok" in result.output
        assert "  manifest:    ok" in result.output
        assert "could not read the public key" in result.output

    def test_genuine_tampering_still_exits_one(self, tmp_path: Path) -> None:
        # Negative control: routing read failures to "unchecked" must not
        # swallow a real contradiction in a parseable, signed pack.
        private_pem, public_pem = generate_keypair()
        pack = _pack(private_pem)
        pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"
        pack_path, key_path = _write(tmp_path, pack, public_pem)

        result = _invoke(pack_path, key_path, "--json")

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == OUTCOME_TAMPERED


class TestExitCodeMapping:
    def test_every_outcome_maps_to_its_code(self) -> None:
        from farna.cli._verify_command import exit_code_for_result

        cases = {
            OUTCOME_VERIFIED: 0,
            OUTCOME_TAMPERED: 1,
            OUTCOME_UNCHECKED: 2,
            OUTCOME_UNSIGNED: 3,
            OUTCOME_NOT_VERIFIED: 4,
        }
        for outcome, expected in cases.items():
            assert exit_code_for_result(SimpleNamespace(valid=outcome == OUTCOME_VERIFIED, outcome=outcome)) == expected

    def test_result_without_an_outcome_keeps_the_valid_invalid_contract(self) -> None:
        from farna.cli._verify_command import exit_code_for_result

        # The release-evidence verifier exposes only `valid`; it must keep 0/1.
        assert exit_code_for_result(SimpleNamespace(valid=True)) == 0
        assert exit_code_for_result(SimpleNamespace(valid=False)) == 1

    def test_an_unrecognised_outcome_fails_closed(self) -> None:
        from farna.cli._verify_command import exit_code_for_result

        assert exit_code_for_result(SimpleNamespace(valid=False, outcome="something_new")) == 1
