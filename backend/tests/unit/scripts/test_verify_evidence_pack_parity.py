"""Parity guard: the standalone verifier must agree with the platform verifier.

``scripts/verify_evidence_pack.py`` is a dependency-light re-implementation of
``farna-control evidence verify`` for an outside auditor who has only Python and
``cryptography``. Because it carries its own copy of the checks (it must not
import ``farna``), it can drift from the platform. This test runs BOTH verifiers
over the same fixtures and fails if their verdict or exit code diverges.

For every fixture it:

1. builds the pack in-process with the real ``build_evidence_pack`` and the real
   ``generate_keypair``;
2. derives the platform verdict and exit code from the real
   ``verify_evidence_pack`` + ``exit_code_for_result`` (and, for a raw-text
   fixture that cannot be a pack object, from the CLI's own read path);
3. writes the pack and key to ``tmp_path`` and runs the standalone script as a
   subprocess with the current interpreter;
4. asserts the script's exit code and its ``--json`` outcome/``valid`` equal the
   platform's.

The assertion is always *script == platform*; no expected code is hard-coded, so
the test cannot encode a wrong expectation as a passing check.

The platform helpers are imported lazily (inside :func:`_api`) rather than at
module scope. That is deliberate: ruff classifies ``farna`` as first-party when
this file is linted from ``backend/`` and as third-party when it is linted
alongside ``scripts/`` from the repo root, so a top-level ``farna`` import block
cannot satisfy both invocations. A stdlib + ``pytest`` top block is stable in
both.
"""

from __future__ import annotations

import ast
import base64
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ORG = "00000000-0000-0000-0000-0000000000aa"
CREATED_AT = "2026-12-12T12:00:00+00:00"

#: The repository-root script under test.
SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "verify_evidence_pack.py"

#: Third-party roots the standalone verifier is allowed to import. Everything
#: else must be the standard library; ``farna`` is never permitted.
ALLOWED_THIRD_PARTY_ROOTS = frozenset({"cryptography"})

STDLIB_ROOTS = frozenset(
    {
        "__future__",
        "argparse",
        "base64",
        "collections",
        "dataclasses",
        "hashlib",
        "json",
        "pathlib",
        "sys",
        "typing",
    }
)


def _api() -> SimpleNamespace:
    """Import the platform verification helpers (see the module docstring)."""
    from farna.cli._verify_command import (
        _ArtefactReadError,
        _read_json_object,
        _unreadable_result,
        exit_code_for_result,
    )
    from farna.core.audit_logger.hashing import compute_event_hash
    from farna.core.crypto import generate_keypair
    from farna.core.evidence_pack import (
        build_evidence_pack,
        sign_manifest,
        verify_evidence_pack,
    )

    return SimpleNamespace(
        ArtefactReadError=_ArtefactReadError,
        read_json_object=_read_json_object,
        unreadable_result=_unreadable_result,
        exit_code_for_result=exit_code_for_result,
        compute_event_hash=compute_event_hash,
        generate_keypair=generate_keypair,
        build_evidence_pack=build_evidence_pack,
        sign_manifest=sign_manifest,
        verify_evidence_pack=verify_evidence_pack,
    )


# ---------------------------------------------------------------------------
# Fixture construction (mirrors the FAR-3117 suites)
# ---------------------------------------------------------------------------


def _linked_events(count: int = 2) -> list[dict[str, Any]]:
    """A gapless, correctly-linked org-scope chain in the export dict shape."""
    api = _api()
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index in range(count):
        event: dict[str, Any] = {
            "id": f"00000000-0000-0000-0000-{index:012d}",
            "event_type": f"event.{index}",
            "actor_user_id": None,
            "resource_type": "run",
            "resource_id": None,
            "payload_json": {"n": index},
            "request_id": None,
            "previous_hash": previous,
            "created_at": f"2026-01-01T00:00:{index:02d}+00:00",
        }
        previous = api.compute_event_hash(
            event["event_type"],
            event["actor_user_id"],
            event["resource_type"],
            event["resource_id"],
            event["payload_json"],
            event["request_id"],
            previous,
            event["id"],
            ORG,
            event["created_at"],
        )
        events.append(event)
    return events


def _broken_events() -> list[dict[str, Any]]:
    """A chain whose second link points at a predecessor that does not exist."""
    events = _linked_events(2)
    events[1]["previous_hash"] = "deadbeef"
    return events


def _build_pack(
    private_pem: str,
    *,
    events: list[dict[str, Any]] | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    return _api().build_evidence_pack(
        organisation_id=ORG,
        events=events if events is not None else _linked_events(2),
        extra_files=extra_files,
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
    )


# Each fixture returns ``(pack_text, key_text, pack_obj)``. ``pack_obj`` is the
# in-memory pack when the fixture is a pack object, and ``None`` for a raw-text
# fixture whose platform verdict comes from the CLI's own read path.


def _fixture_valid() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_digest_mismatch() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, extra_files={"notes.txt": b"hello"})
    pack["files"]["notes.txt"]["content_b64"] = base64.b64encode(b"HELLO").decode("ascii")
    return json.dumps(pack), public_pem, pack


def _fixture_manifest_edited_after_signing() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack["manifest"]["created_at"] = "2030-01-01T00:00:00+00:00"
    return json.dumps(pack), public_pem, pack


def _fixture_broken_chain_honestly_signed() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, events=_broken_events())
    return json.dumps(pack), public_pem, pack


def _fixture_falsified_chain_resigned() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack["manifest"]["audit_chain"]["head_hash"] = "0" * 64
    pack["manifest"]["audit_chain"]["valid"] = False
    pack["signature"] = api.sign_manifest(pack["manifest"], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_wrong_supplied_key() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, _ = api.generate_keypair()
    _, other_public = api.generate_keypair()
    pack = _build_pack(private_pem)
    return json.dumps(pack), other_public, pack


def _fixture_unsigned() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    del pack["signature"]
    return json.dumps(pack), public_pem, pack


def _fixture_unlisted_file() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack["files"]["smuggled.txt"] = {"content_b64": base64.b64encode(b"x").decode("ascii")}
    return json.dumps(pack), public_pem, pack


def _fixture_missing_listed_file() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, extra_files={"notes.txt": b"hello"})
    del pack["files"]["notes.txt"]
    return json.dumps(pack), public_pem, pack


def _fixture_unknown_key_id() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack["signature"]["key_id"] = "0" * 16
    return json.dumps(pack), public_pem, pack


def _fixture_empty_pack() -> tuple[str, str, dict[str, Any] | None]:
    _, public_pem = _api().generate_keypair()
    return "{}", public_pem, {}


def _fixture_unparseable_pack() -> tuple[str, str, dict[str, Any] | None]:
    _, public_pem = _api().generate_keypair()
    return "{ this is not json", public_pem, None


def _fixture_non_object_root() -> tuple[str, str, dict[str, Any] | None]:
    _, public_pem = _api().generate_keypair()
    return "[1, 2, 3]", public_pem, None


_CASES = [
    pytest.param(_fixture_valid, id="valid"),
    pytest.param(_fixture_digest_mismatch, id="digest-mismatch"),
    pytest.param(_fixture_manifest_edited_after_signing, id="manifest-edited"),
    pytest.param(_fixture_broken_chain_honestly_signed, id="broken-chain-honestly-signed"),
    pytest.param(_fixture_falsified_chain_resigned, id="falsified-chain-resigned"),
    pytest.param(_fixture_wrong_supplied_key, id="wrong-supplied-key"),
    pytest.param(_fixture_unsigned, id="unsigned"),
    pytest.param(_fixture_unlisted_file, id="unlisted-file"),
    pytest.param(_fixture_missing_listed_file, id="missing-listed-file"),
    pytest.param(_fixture_unknown_key_id, id="unknown-key-id"),
    pytest.param(_fixture_empty_pack, id="empty-pack"),
    pytest.param(_fixture_unparseable_pack, id="unparseable-pack"),
    pytest.param(_fixture_non_object_root, id="non-object-root"),
]


# ---------------------------------------------------------------------------
# Platform verdict derivation
# ---------------------------------------------------------------------------


def _cli_verifier(document: dict[str, Any], key: str) -> Any:
    """The same ``(document, key)`` adapter the evidence CLI passes to the runner."""
    return _api().verify_evidence_pack(document, public_key_pem=key)


def _platform_result_via_cli(pack_path: Path, key_text: str) -> Any:
    """Derive the platform verdict exactly as ``run_verify_command`` does.

    Used for a raw-text fixture that is not a pack object: the CLI's own read
    path decides the result, so the parity comparison derives the platform side
    from the platform code rather than a hand-written expectation.
    """
    api = _api()
    try:
        document = api.read_json_object(pack_path, "evidence pack")
    except api.ArtefactReadError as exc:
        return api.unreadable_result(_cli_verifier, str(exc), probe={})
    return api.verify_evidence_pack(document, public_key_pem=key_text)


# ---------------------------------------------------------------------------
# The parity check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("build_fixture", _CASES)
def test_standalone_verifier_matches_platform(build_fixture: Any, tmp_path: Path) -> None:
    api = _api()
    pack_text, key_text, pack_obj = build_fixture()

    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(pack_text, encoding="utf-8")
    key_path.write_text(key_text, encoding="utf-8")

    platform_result = api.verify_evidence_pack(pack_obj, public_key_pem=key_text) if pack_obj is not None else _platform_result_via_cli(pack_path, key_text)
    platform_code = api.exit_code_for_result(platform_result)

    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell, no untrusted input
        [sys.executable, str(SCRIPT), str(pack_path), "--public-key", str(key_path), "--json"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    standalone = json.loads(completed.stdout)
    assert completed.returncode == platform_code, completed.stderr
    assert standalone["valid"] == platform_result.valid
    assert standalone["outcome"] == platform_result.outcome


# ---------------------------------------------------------------------------
# Import hygiene: the script must be stdlib + cryptography only
# ---------------------------------------------------------------------------


def test_standalone_verifier_imports_only_stdlib_and_cryptography() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add("")
            elif node.module:
                roots.add(node.module.split(".")[0])

    assert "farna" not in roots
    unexpected = roots - STDLIB_ROOTS - ALLOWED_THIRD_PARTY_ROOTS
    assert not unexpected, f"unexpected import roots: {sorted(unexpected)}"
