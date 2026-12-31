"""Parity guard: the standalone verifier must agree with the platform verifier.

``scripts/verify_evidence_pack.py`` is a dependency-light re-implementation of
``farna-control evidence verify`` for an outside auditor who has only Python and
``cryptography``. Because it carries its own copy of the checks (it must not
import ``farna``), it can drift from the platform. This test runs BOTH verifiers
over the same fixtures and fails if their verdict, exit code or full result dict
diverges.

For every fixture it:

1. builds the pack in-process with the real ``build_evidence_pack`` and the real
   ``generate_keypair``;
2. derives the platform verdict from the real ``verify_evidence_pack`` (and, for
   a raw-text fixture that cannot be a pack object, from the CLI's own read
   path) and the exit code from ``exit_code_for_result``;
3. writes the pack and key to ``tmp_path`` and runs the standalone script as a
   subprocess with the current interpreter;
4. asserts the script's exit code equals the platform's AND the script's
   ``--json`` result dict equals ``platform_result.to_dict()``.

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
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_VERIFIED = "verified"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_TAMPERED = "tampered"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_UNCHECKED = "unchecked"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_CAPTURE_DEGRADED = "capture_degraded"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_JSON = "--json"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_BUILD_FIXTURE = "build_fixture"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_2026_01_01T00_00_00_00_00 = "2026-01-01T00:00:00+00:00"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_RUN_STARTED = "run.started"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_EXCLUSION_MANIFEST = "exclusion_manifest"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_EXPORTER_IDENTITY = "exporter_identity"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_STATUS = "status"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_RAW_OUTPUT = "raw_output"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PACK_VERSION = "pack_version"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_SIGNATURE = "signature"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_MANIFEST = "manifest"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_NOTES_TXT = "notes.txt"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_CREATED_AT = "created_at"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PREVIOUS_HASH = "previous_hash"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_REQUEST_ID = "request_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_PAYLOAD_JSON = "payload_json"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_RESOURCE_ID = "resource_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_RESOURCE_TYPE = "resource_type"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_ACTOR_USER_ID = "actor_user_id"

# Extracted duplicate string literal (Sonar python:S1192).
_DUP_EVENT_TYPE = "event_type"

ORG = "00000000-0000-0000-0000-0000000000aa"
CREATED_AT = "2026-12-12T12:00:00+00:00"

#: The repository-root script under test.
SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "verify_evidence_pack.py"

#: The only non-stdlib package the standalone verifier may import. Everything
#: else must be in ``sys.stdlib_module_names``; ``farna`` is never permitted.
ALLOWED_THIRD_PARTY_ROOTS = frozenset({"cryptography"})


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
            _DUP_EVENT_TYPE: f"event.{index}",
            _DUP_ACTOR_USER_ID: None,
            _DUP_RESOURCE_TYPE: "run",
            _DUP_RESOURCE_ID: None,
            _DUP_PAYLOAD_JSON: {"n": index},
            _DUP_REQUEST_ID: None,
            _DUP_PREVIOUS_HASH: previous,
            _DUP_CREATED_AT: f"2026-01-01T00:00:{index:02d}+00:00",
        }
        previous = api.compute_event_hash(
            event[_DUP_EVENT_TYPE],
            event[_DUP_ACTOR_USER_ID],
            event[_DUP_RESOURCE_TYPE],
            event[_DUP_RESOURCE_ID],
            event[_DUP_PAYLOAD_JSON],
            event[_DUP_REQUEST_ID],
            previous,
            event["id"],
            ORG,
            event[_DUP_CREATED_AT],
        )
        events.append(event)
    return events


def _broken_events() -> list[dict[str, Any]]:
    """A chain whose second link points at a predecessor that does not exist."""
    events = _linked_events(2)
    events[1][_DUP_PREVIOUS_HASH] = "deadbeef"
    return events


def _build_pack(
    private_pem: str,
    *,
    events: list[dict[str, Any]] | None = None,
    extra_files: dict[str, bytes] | None = None,
    scope: str = "org",
    capture_degraded: bool = False,
    capture_degraded_note: str | None = None,
) -> dict[str, Any]:
    return _api().build_evidence_pack(
        organisation_id=ORG,
        events=events if events is not None else _linked_events(2),
        extra_files=extra_files,
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        scope=scope,
        capture_degraded=capture_degraded,
        capture_degraded_note=capture_degraded_note,
    )


def _truncated_pack(private_pem: str) -> dict[str, Any]:
    """A valid run-scope pack retaining only the newest of two linked events."""
    api = _api()
    events = _linked_events(2)
    retained = events[1]
    descriptor = {
        "dropped_end": "oldest",
        "dropped_event_count": 1,
        "retained_event_count": 1,
        "total_event_count": 2,
        "first_retained_id": retained["id"],
        "first_retained_previous_hash": retained[_DUP_PREVIOUS_HASH],
        "pinned_event_count": 0,
        "pinned_event_types": [],
    }
    return api.build_evidence_pack(
        organisation_id=ORG,
        events=[retained],
        run_ids=["run-1"],
        exporter_identity="test-suite",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        truncated=True,
        truncation=descriptor,
        scope="run",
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
    pack = _build_pack(private_pem, extra_files={_DUP_NOTES_TXT: b"hello"})
    pack["files"][_DUP_NOTES_TXT]["content_b64"] = base64.b64encode(b"HELLO").decode("ascii")
    return json.dumps(pack), public_pem, pack


def _fixture_manifest_edited_after_signing() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_CREATED_AT] = "2030-01-01T00:00:00+00:00"
    return json.dumps(pack), public_pem, pack


def _fixture_broken_chain_honestly_signed() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, events=_broken_events())
    return json.dumps(pack), public_pem, pack


def _fixture_falsified_chain_resigned() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST]["audit_chain"]["head_hash"] = "0" * 64
    pack[_DUP_MANIFEST]["audit_chain"]["valid"] = False
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_unsupported_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """A correctly-signed pack declaring a format version the verifier does not know.

    The signature covers the mutated manifest, so authorship and every other check
    are intact: the ONLY reason this must not read ``verified`` is the enforced
    ``pack_version`` membership test (FAR-3277).
    """
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = "2"
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_non_string_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """A correctly-signed pack whose ``pack_version`` is an integer, not a string."""
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = 2
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_overlong_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3277: an overlong string version is reported bounded, not verbatim."""
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = "x" * 100
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_integer_one_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3277: integer ``1`` must be refused, not coerced via ``str(1) == "1"``."""
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = 1
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_float_one_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3277: float ``1.0`` must be refused as a non-string version."""
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = 1.0
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_unsupported_envelope_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """A valid manifest (``"1"``) whose envelope declares ``"2"``.

    The signature covers only the manifest, so every signed check passes; the
    envelope's copy must still be enforced (FAR-3277).
    """
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    assert pack[_DUP_MANIFEST][_DUP_PACK_VERSION] == "1"
    pack[_DUP_PACK_VERSION] = "2"
    return json.dumps(pack), public_pem, pack


def _fixture_non_string_envelope_pack_version() -> tuple[str, str, dict[str, Any] | None]:
    """A valid manifest (``"1"``) whose envelope declares a non-string version."""
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    assert pack[_DUP_MANIFEST][_DUP_PACK_VERSION] == "1"
    pack[_DUP_PACK_VERSION] = 2
    return json.dumps(pack), public_pem, pack


def _fixture_unsupported_version_in_both() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3277: manifest and envelope both declare ``"2"`` - refused once.

    The manifest is mutated and re-signed, and the envelope carries the same
    unsupported value. The refusal must name the manifest version only, with no
    second near-identical envelope error.
    """
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_MANIFEST][_DUP_PACK_VERSION] = "2"
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    pack[_DUP_PACK_VERSION] = "2"
    return json.dumps(pack), public_pem, pack


def _fixture_capture_degraded() -> tuple[str, str, dict[str, Any] | None]:
    """OBS-07: a signed manifest carrying the capture-degraded marker and note."""
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(
        private_pem,
        capture_degraded=True,
        capture_degraded_note="This run record is capture-degraded and is not complete.",
    )
    return json.dumps(pack), public_pem, pack


def _fixture_capture_degraded_without_note() -> tuple[str, str, dict[str, Any] | None]:
    """OBS-07: degraded marker with no note exercises the shared fallback wording."""
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, capture_degraded=True)
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_capture_degraded() -> tuple[str, str, dict[str, Any] | None]:
    """OBS-07: a redacted pack whose signed exclusion manifest notes the degraded state."""
    _private_pem, public_pem, pack = _build_redacted_pack(capture_degraded=True)
    return json.dumps(pack), public_pem, pack


def _fixture_gapped_run_chain() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    events = _linked_events(2)
    # A foreign predecessor for the second event: the run-scope walk records a
    # gap instead of a break, and re-anchors on the recorded hash.
    events[1][_DUP_PREVIOUS_HASH] = "f" * 64
    pack = _build_pack(private_pem, events=events, scope="run")
    return json.dumps(pack), public_pem, pack


def _fixture_truncated_pack() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _truncated_pack(private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_truncation_anchor_mismatch() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    pack = _truncated_pack(private_pem)
    pack[_DUP_MANIFEST]["truncation"]["first_retained_previous_hash"] = "deadbeef"
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _build_redacted_pack(*, capture_degraded: bool = False) -> tuple[str, str, dict[str, Any]]:
    from farna.core.evidence_pack.redaction import (
        PACK_EXCLUDED_FIELDS,
        PACK_REDACTION_CLASSES,
        build_exclusion_manifest,
        build_redaction_descriptor,
        redact_event_payloads,
    )
    from farna.core.evidence_redaction import REDACTED_SENTINEL

    api = _api()
    private_pem, public_pem = api.generate_keypair()
    events: list[dict[str, Any]] = []
    previous: str | None = None
    for index, payload in enumerate(({_DUP_RAW_OUTPUT: "secret", "seq": 1}, {_DUP_STATUS: "ok", "seq": 2})):
        event = {
            "id": f"00000000-0000-0000-0000-{index:012d}",
            _DUP_EVENT_TYPE: f"run.event.{index}",
            _DUP_ACTOR_USER_ID: None,
            _DUP_RESOURCE_TYPE: "run",
            _DUP_RESOURCE_ID: "run-1",
            _DUP_PAYLOAD_JSON: payload,
            _DUP_REQUEST_ID: None,
            _DUP_PREVIOUS_HASH: previous,
            _DUP_CREATED_AT: f"2026-01-01T00:00:{index:02d}+00:00",
        }
        previous = api.compute_event_hash(
            event[_DUP_EVENT_TYPE],
            event[_DUP_ACTOR_USER_ID],
            event[_DUP_RESOURCE_TYPE],
            event[_DUP_RESOURCE_ID],
            event[_DUP_PAYLOAD_JSON],
            event[_DUP_REQUEST_ID],
            previous,
            event["id"],
            ORG,
            event[_DUP_CREATED_AT],
        )
        events.append(event)
    redacted_events, changed, fields = redact_event_payloads(events, frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = fields | {_DUP_EXPORTER_IDENTITY}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
        capture_degraded=capture_degraded,
        degraded_capture_count=1 if capture_degraded else 0,
        degraded_capture_classes=("approval",) if capture_degraded else (),
    )
    pack = api.build_evidence_pack(
        organisation_id=ORG,
        events=redacted_events,
        run_ids=["run-1"],
        exporter_identity=REDACTED_SENTINEL,
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
        capture_degraded=capture_degraded,
        capture_degraded_note=("This run record is capture-degraded and is not complete." if capture_degraded else None),
    )
    return private_pem, public_pem, pack


def _fixture_redacted_pack() -> tuple[str, str, dict[str, Any] | None]:
    _private_pem, public_pem, pack = _build_redacted_pack()
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_malformed_exclusion_manifest() -> tuple[str, str, dict[str, Any] | None]:
    _private_pem, public_pem, pack = _build_redacted_pack()
    pack[_DUP_MANIFEST][_DUP_EXCLUSION_MANIFEST] = "not-an-object"
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_tampered_exclusion_manifest() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, public_pem, pack = _build_redacted_pack()
    pack[_DUP_MANIFEST][_DUP_EXCLUSION_MANIFEST]["redacted_fields"] = []
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_exclusion_manifest_object_item() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: an object item in redacted_fields is a manifest shape error (unchecked)."""
    api = _api()
    private_pem, public_pem, pack = _build_redacted_pack()
    pack[_DUP_MANIFEST][_DUP_EXCLUSION_MANIFEST]["redacted_fields"] = [{"field": _DUP_RAW_OUTPUT}]
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_exclusion_manifest_array_item() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: an array item in excluded_fields is a manifest shape error (unchecked)."""
    api = _api()
    private_pem, public_pem, pack = _build_redacted_pack()
    pack[_DUP_MANIFEST][_DUP_EXCLUSION_MANIFEST]["excluded_fields"] = [["input_payload"]]
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_exclusion_manifest_missing_real_field() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: omitting a real excluded field from the inventory fails completeness."""
    from farna.core.evidence_pack.redaction import PACK_EXCLUDED_FIELDS

    api = _api()
    private_pem, public_pem, pack = _build_redacted_pack()
    pack[_DUP_MANIFEST][_DUP_EXCLUSION_MANIFEST]["excluded_fields"] = [field for field in PACK_EXCLUDED_FIELDS if field != "input_payload"]
    pack[_DUP_SIGNATURE] = api.sign_manifest(pack[_DUP_MANIFEST], private_pem)
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_binding_snapshot_default_params() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: default_params.fixture_map inside binding_snapshot is not a leak."""
    from farna.binding_snapshot_identity import seal_binding_snapshot_payload
    from farna.core.evidence_pack import canonical_json_bytes
    from farna.core.evidence_pack.manifest import RUN_RECORD_FILE
    from farna.core.evidence_pack.redaction import (
        PACK_EXCLUDED_FIELDS,
        PACK_REDACTION_CLASSES,
        build_exclusion_manifest,
        build_redaction_descriptor,
        redact_run_record,
    )
    from farna.core.evidence_redaction import REDACTED_SENTINEL

    api = _api()
    private_pem, public_pem = api.generate_keypair()
    event = {
        "id": "00000000-0000-0000-0000-0000000000d3",
        _DUP_EVENT_TYPE: _DUP_RUN_STARTED,
        _DUP_ACTOR_USER_ID: None,
        _DUP_RESOURCE_TYPE: "run",
        _DUP_RESOURCE_ID: "run-1",
        _DUP_PAYLOAD_JSON: {_DUP_STATUS: "ok"},
        _DUP_REQUEST_ID: None,
        _DUP_PREVIOUS_HASH: None,
        _DUP_CREATED_AT: _DUP_2026_01_01T00_00_00_00_00,
    }
    record = {
        "record_version": "1",
        "run_id": "run-1",
        _DUP_STATUS: "complete",
        "error_detail": "INTERNAL-ERR",
        "binding_snapshot": seal_binding_snapshot_payload(
            {
                "schema_version": "1",
                "snapshot_identity": {"run_id": "run-1", "minted_at": "2026-12-22T12:00:00+00:00"},
                "slots": [
                    {
                        "slot": "model_endpoint",
                        "binding_config": {
                            "model_backends": [
                                {
                                    "model_backend_id": "00000000-0000-0000-0000-0000000000b1",
                                    "provider": "stub",
                                    "model_id": "stub-model",
                                    "default_params": {"fixture_map": {"k": "v"}},
                                }
                            ]
                        },
                    }
                ],
            }
        ),
    }
    redacted_record, record_fields = redact_run_record(record, frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = record_fields | {_DUP_EXPORTER_IDENTITY}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, 0)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=0,
    )
    pack = api.build_evidence_pack(
        organisation_id=ORG,
        events=[event],
        extra_files={RUN_RECORD_FILE: canonical_json_bytes(redacted_record)},
        run_ids=["run-1"],
        exporter_identity=REDACTED_SENTINEL,
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_provenance_nested_redacted() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: a vocabulary key nested in a provenance value is redacted and verifies."""
    from farna.core.evidence_pack.redaction import (
        PACK_EXCLUDED_FIELDS,
        PACK_REDACTION_CLASSES,
        build_exclusion_manifest,
        build_redaction_descriptor,
        redact_event_payloads,
    )
    from farna.core.evidence_redaction import REDACTED_SENTINEL

    api = _api()
    private_pem, public_pem = api.generate_keypair()
    event = {
        "id": "00000000-0000-0000-0000-0000000000d4",
        _DUP_EVENT_TYPE: _DUP_RUN_STARTED,
        _DUP_ACTOR_USER_ID: None,
        _DUP_RESOURCE_TYPE: "run",
        _DUP_RESOURCE_ID: "run-1",
        _DUP_PAYLOAD_JSON: {"field_provenance": [{"field": "custom", "value": {_DUP_RAW_OUTPUT: "SECRET"}}]},
        _DUP_REQUEST_ID: None,
        _DUP_PREVIOUS_HASH: None,
        _DUP_CREATED_AT: _DUP_2026_01_01T00_00_00_00_00,
    }
    redacted_events, changed, event_fields = redact_event_payloads([event], frozenset(PACK_REDACTION_CLASSES))
    redacted_fields = event_fields | {_DUP_EXPORTER_IDENTITY}
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, redacted_fields, changed)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=redacted_fields,
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=changed,
    )
    pack = api.build_evidence_pack(
        organisation_id=ORG,
        events=redacted_events,
        run_ids=["run-1"],
        exporter_identity=REDACTED_SENTINEL,
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )
    return json.dumps(pack), public_pem, pack


def _fixture_redacted_provenance_nested_unredacted() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: a plaintext vocabulary key nested in a provenance value is tampered."""
    from farna.core.evidence_pack.redaction import (
        PACK_EXCLUDED_FIELDS,
        PACK_REDACTION_CLASSES,
        build_exclusion_manifest,
        build_redaction_descriptor,
    )

    api = _api()
    private_pem, public_pem = api.generate_keypair()
    event = {
        "id": "00000000-0000-0000-0000-0000000000d5",
        _DUP_EVENT_TYPE: _DUP_RUN_STARTED,
        _DUP_ACTOR_USER_ID: None,
        _DUP_RESOURCE_TYPE: "run",
        _DUP_RESOURCE_ID: "run-1",
        _DUP_PAYLOAD_JSON: {"field_provenance": [{"field": "custom", "value": {_DUP_RAW_OUTPUT: "PLAINTEXT"}}]},
        _DUP_REQUEST_ID: None,
        _DUP_PREVIOUS_HASH: None,
        _DUP_CREATED_AT: _DUP_2026_01_01T00_00_00_00_00,
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(
        redacted_fields=set(),
        excluded_fields=set(PACK_EXCLUDED_FIELDS),
        redacted_event_count=0,
    )
    pack = api.build_evidence_pack(
        organisation_id=ORG,
        events=[event],
        run_ids=["run-1"],
        exporter_identity="analyst",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )
    return json.dumps(pack), public_pem, pack


def _fixture_deeply_nested_event_payload() -> tuple[str, str, dict[str, Any] | None]:
    """FAR-3424: a pathologically nested artefact reads unchecked in both verifiers."""
    from farna.core.evidence_pack.redaction import (
        PACK_EXCLUDED_FIELDS,
        PACK_REDACTION_CLASSES,
        build_exclusion_manifest,
        build_redaction_descriptor,
    )

    api = _api()
    private_pem, public_pem = api.generate_keypair()
    nested: Any = "leaf"
    for _ in range(1500):
        nested = {"n": nested}
    event = {
        "id": "00000000-0000-0000-0000-0000000000d1",
        _DUP_EVENT_TYPE: _DUP_RUN_STARTED,
        _DUP_ACTOR_USER_ID: None,
        _DUP_RESOURCE_TYPE: "run",
        _DUP_RESOURCE_ID: "run-1",
        _DUP_PAYLOAD_JSON: {"nested": nested},
        _DUP_REQUEST_ID: None,
        _DUP_PREVIOUS_HASH: None,
        _DUP_CREATED_AT: _DUP_2026_01_01T00_00_00_00_00,
    }
    descriptor = build_redaction_descriptor(PACK_REDACTION_CLASSES, set(), 0)
    exclusion_manifest = build_exclusion_manifest(redacted_fields=set(), excluded_fields=set(PACK_EXCLUDED_FIELDS), redacted_event_count=0)
    pack = api.build_evidence_pack(
        organisation_id=ORG,
        events=[event],
        run_ids=["run-1"],
        exporter_identity="analyst",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        redaction=descriptor,
        exclusion_manifest=exclusion_manifest,
        scope="run",
    )
    return json.dumps(pack), public_pem, pack


def _fixture_wrong_supplied_key() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, _ = api.generate_keypair()
    _, other_public = api.generate_keypair()
    pack = _build_pack(private_pem)
    return json.dumps(pack), other_public, pack


def _fixture_embedded_key_mismatch() -> tuple[str, str, dict[str, Any] | None]:
    api = _api()
    private_pem, public_pem = api.generate_keypair()
    _, other_public = api.generate_keypair()
    pack = _build_pack(private_pem)
    pack["verification_key"]["public_key_pem"] = other_public
    return json.dumps(pack), public_pem, pack


def _fixture_unsigned() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    del pack[_DUP_SIGNATURE]
    return json.dumps(pack), public_pem, pack


def _fixture_non_ed25519_signature() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_SIGNATURE] = {"algorithm": "rsa", "value": "x"}
    return json.dumps(pack), public_pem, pack


def _fixture_unlisted_file() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack["files"]["smuggled.txt"] = {"content_b64": base64.b64encode(b"x").decode("ascii")}
    return json.dumps(pack), public_pem, pack


def _fixture_missing_listed_file() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem, extra_files={_DUP_NOTES_TXT: b"hello"})
    del pack["files"][_DUP_NOTES_TXT]
    return json.dumps(pack), public_pem, pack


def _fixture_unknown_key_id() -> tuple[str, str, dict[str, Any] | None]:
    private_pem, public_pem = _api().generate_keypair()
    pack = _build_pack(private_pem)
    pack[_DUP_SIGNATURE]["key_id"] = "0" * 16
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


def _fixture_deeply_nested_root() -> tuple[str, str, dict[str, Any] | None]:
    _, public_pem = _api().generate_keypair()
    return "[" * 50_000 + "]" * 50_000, public_pem, None


def _fixture_huge_integer_root() -> tuple[str, str, dict[str, Any] | None]:
    _, public_pem = _api().generate_keypair()
    return '{"n": ' + "9" * 5000 + "}", public_pem, None


_CASES = [
    pytest.param(_fixture_valid, id="valid"),
    pytest.param(_fixture_digest_mismatch, id="digest-mismatch"),
    pytest.param(_fixture_manifest_edited_after_signing, id="manifest-edited"),
    pytest.param(_fixture_broken_chain_honestly_signed, id="broken-chain-honestly-signed"),
    pytest.param(_fixture_falsified_chain_resigned, id="falsified-chain-resigned"),
    pytest.param(_fixture_unsupported_pack_version, id="unsupported-pack-version"),
    pytest.param(_fixture_non_string_pack_version, id="non-string-pack-version"),
    pytest.param(_fixture_overlong_pack_version, id="overlong-pack-version"),
    pytest.param(_fixture_integer_one_pack_version, id="integer-one-pack-version"),
    pytest.param(_fixture_float_one_pack_version, id="float-one-pack-version"),
    pytest.param(_fixture_unsupported_envelope_pack_version, id="unsupported-envelope-pack-version"),
    pytest.param(_fixture_non_string_envelope_pack_version, id="non-string-envelope-pack-version"),
    pytest.param(_fixture_unsupported_version_in_both, id="unsupported-version-in-both"),
    pytest.param(_fixture_capture_degraded, id="capture-degraded"),
    pytest.param(_fixture_capture_degraded_without_note, id="capture-degraded-without-note"),
    pytest.param(_fixture_redacted_capture_degraded, id="redacted-capture-degraded"),
    pytest.param(_fixture_gapped_run_chain, id="gapped-run-chain"),
    pytest.param(_fixture_truncated_pack, id="truncated-pack"),
    pytest.param(_fixture_truncation_anchor_mismatch, id="truncation-anchor-mismatch"),
    pytest.param(_fixture_redacted_pack, id="redacted-pack"),
    pytest.param(_fixture_redacted_malformed_exclusion_manifest, id="redacted-malformed-exclusion-manifest"),
    pytest.param(_fixture_redacted_tampered_exclusion_manifest, id="redacted-tampered-exclusion-manifest"),
    pytest.param(_fixture_redacted_exclusion_manifest_object_item, id="redacted-exclusion-object-item"),
    pytest.param(_fixture_redacted_exclusion_manifest_array_item, id="redacted-exclusion-array-item"),
    pytest.param(_fixture_redacted_exclusion_manifest_missing_real_field, id="redacted-exclusion-missing-real-field"),
    pytest.param(_fixture_redacted_binding_snapshot_default_params, id="redacted-binding-snapshot-default-params"),
    pytest.param(_fixture_redacted_provenance_nested_redacted, id="redacted-provenance-nested-redacted"),
    pytest.param(_fixture_redacted_provenance_nested_unredacted, id="redacted-provenance-nested-unredacted"),
    pytest.param(_fixture_deeply_nested_event_payload, id="deeply-nested-event-payload"),
    pytest.param(_fixture_wrong_supplied_key, id="wrong-supplied-key"),
    pytest.param(_fixture_embedded_key_mismatch, id="embedded-key-mismatch"),
    pytest.param(_fixture_unsigned, id="unsigned"),
    pytest.param(_fixture_non_ed25519_signature, id="non-ed25519-signature"),
    pytest.param(_fixture_unlisted_file, id="unlisted-file"),
    pytest.param(_fixture_missing_listed_file, id="missing-listed-file"),
    pytest.param(_fixture_unknown_key_id, id="unknown-key-id"),
    pytest.param(_fixture_empty_pack, id="empty-pack"),
    pytest.param(_fixture_unparseable_pack, id="unparseable-pack"),
    pytest.param(_fixture_non_object_root, id="non-object-root"),
    pytest.param(_fixture_deeply_nested_root, id="deeply-nested-root"),
    pytest.param(_fixture_huge_integer_root, id="huge-integer-root"),
]


# ---------------------------------------------------------------------------
# Platform verdict derivation and script invocation
# ---------------------------------------------------------------------------


def _cli_verifier(document: dict[str, Any], key: str) -> Any:
    """The same ``(document, key)`` adapter the evidence CLI passes to the runner."""
    return _api().verify_evidence_pack(document, public_key_pem=key)


def _platform_result(pack_path: Path, key_text: str, pack_obj: dict[str, Any] | None) -> Any:
    """Derive the platform verdict exactly as ``run_verify_command`` does.

    A pack object is verified in-process. A raw-text fixture (unparseable, a
    non-object root, hostile JSON) goes through the CLI's own read path, so the
    platform side is derived from platform code rather than a hand-written
    expectation.
    """
    api = _api()
    if pack_obj is not None:
        return api.verify_evidence_pack(pack_obj, public_key_pem=key_text)
    try:
        document = api.read_json_object(pack_path, "evidence pack")
    except api.ArtefactReadError as exc:
        return api.unreadable_result(_cli_verifier, str(exc), probe={})
    return api.verify_evidence_pack(document, public_key_pem=key_text)


def _write_inputs(tmp_path: Path, pack_text: str, key_text: str) -> tuple[Path, Path]:
    pack_path = tmp_path / "pack.json"
    key_path = tmp_path / "key.pem"
    pack_path.write_text(pack_text, encoding="utf-8")
    key_path.write_text(key_text, encoding="utf-8")
    return pack_path, key_path


def _run_script(pack_path: Path, key_path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell, no untrusted input
        [sys.executable, str(SCRIPT), str(pack_path), "--public-key", str(key_path), *extra],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


# ---------------------------------------------------------------------------
# The parity checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(_DUP_BUILD_FIXTURE, _CASES)
def test_standalone_verifier_matches_platform(build_fixture: Any, tmp_path: Path) -> None:
    api = _api()
    pack_text, key_text, pack_obj = build_fixture()
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = _platform_result(pack_path, key_text, pack_obj)
    platform_code = api.exit_code_for_result(platform_result)

    completed = _run_script(pack_path, key_path, _DUP_JSON)

    standalone = json.loads(completed.stdout)
    assert completed.returncode == platform_code, completed.stderr
    assert standalone == platform_result.to_dict()


@pytest.mark.parametrize(
    _DUP_BUILD_FIXTURE,
    [
        pytest.param(_fixture_capture_degraded, id="capture-degraded"),
        pytest.param(_fixture_capture_degraded_without_note, id="capture-degraded-without-note"),
        pytest.param(_fixture_redacted_capture_degraded, id="redacted-capture-degraded"),
    ],
)
def test_standalone_text_and_json_surface_capture_degraded_like_platform(build_fixture: Any, tmp_path: Path) -> None:
    """OBS-07 parity: the standalone verifier surfaces the degraded marker and note.

    Without the marker in the standalone result, a degraded pack read
    ``VALID verified`` with no degraded mention (the platform printed
    ``capture degraded: yes - ...``), and the generic JSON parity test passed
    because it had no degraded fixture. This pins the standalone JSON fields, the
    exact platform human output, and a negative control on a clean pack.
    """
    from farna.cli.evidence import _format_result

    api = _api()
    pack_text, key_text, pack_obj = build_fixture()
    assert pack_obj is not None
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = api.verify_evidence_pack(pack_obj, public_key_pem=key_text)
    assert platform_result.capture_degraded is True
    platform_json = platform_result.to_dict()
    assert platform_json[_DUP_CAPTURE_DEGRADED] is True
    if "capture_degraded_note" in platform_json:
        assert "not complete" in platform_json["capture_degraded_note"]

    completed = _run_script(pack_path, key_path, _DUP_JSON)
    standalone = json.loads(completed.stdout)
    assert completed.returncode == api.exit_code_for_result(platform_result), completed.stderr
    assert standalone == platform_json
    assert standalone[_DUP_CAPTURE_DEGRADED] is True

    text_result = _run_script(pack_path, key_path)
    assert text_result.returncode == 0, text_result.stderr
    assert "capture degraded: yes - " in text_result.stdout
    assert "not complete" in text_result.stdout
    assert text_result.stdout == _format_result(platform_result) + "\n"


def test_clean_pack_has_no_capture_degraded_surface(tmp_path: Path) -> None:
    """Negative control: a clean pack's JSON and text never mention capture degradation.

    Fails if the degraded qualifier leaks onto an ordinary pack.
    """
    pack_text, key_text, pack_obj = _fixture_valid()
    assert pack_obj is not None
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = _api().verify_evidence_pack(pack_obj, public_key_pem=key_text)
    assert platform_result.capture_degraded is None
    assert _DUP_CAPTURE_DEGRADED not in platform_result.to_dict()

    completed = _run_script(pack_path, key_path, _DUP_JSON)
    standalone = json.loads(completed.stdout)
    assert _DUP_CAPTURE_DEGRADED not in standalone
    assert completed.returncode == 0, completed.stderr

    text_result = _run_script(pack_path, key_path)
    assert text_result.returncode == 0, text_result.stderr
    assert "capture degraded" not in text_result.stdout


@pytest.mark.parametrize(
    (_DUP_BUILD_FIXTURE, "expected_got"),
    [
        pytest.param(_fixture_unsupported_pack_version, "'2'", id="unsupported-version"),
        pytest.param(_fixture_non_string_pack_version, "int", id="non-string-version"),
        pytest.param(_fixture_overlong_pack_version, repr("x" * 64 + "..."), id="overlong-version-bounded"),
        pytest.param(_fixture_integer_one_pack_version, "int", id="integer-one-no-coercion"),
        pytest.param(_fixture_float_one_pack_version, "float", id="float-one-no-coercion"),
        pytest.param(_fixture_unsupported_envelope_pack_version, "'2'", id="unsupported-envelope-version"),
        pytest.param(_fixture_non_string_envelope_pack_version, "int", id="non-string-envelope-version"),
    ],
)
def test_unrecognised_pack_version_reads_unchecked_in_both_verifiers(build_fixture: Any, expected_got: str, tmp_path: Path) -> None:
    """FAR-3277: an unknown or non-string format version is refused, not verified.

    The pack is correctly signed, so every other check passes; the two verifiers
    must still agree that verification could not be COMPLETED - ``unchecked`` -
    rather than reporting the pack ``verified`` under this format's rules. The
    generic parity case above already asserts the two result dicts are equal in
    full; here the outcome and exit code are asserted for both verifiers.
    """
    api = _api()
    pack_text, key_text, pack_obj = build_fixture()
    assert pack_obj is not None
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = api.verify_evidence_pack(pack_obj, public_key_pem=key_text)
    assert platform_result.outcome == _DUP_UNCHECKED
    assert platform_result.valid is False
    assert api.exit_code_for_result(platform_result) == 2
    assert any(message.endswith(f"; got {expected_got}") and _DUP_PACK_VERSION in message for message in platform_result.errors)

    completed = _run_script(pack_path, key_path, _DUP_JSON)
    standalone = json.loads(completed.stdout)
    assert completed.returncode == 2, completed.stderr
    assert standalone["outcome"] == _DUP_UNCHECKED


def test_the_same_bad_version_in_both_places_is_reported_once(tmp_path: Path) -> None:
    """FAR-3277: the same unsupported version in manifest and envelope reports one error.

    Both verifiers must agree: the manifest's pack_version error refuses the pack
    and the envelope check is suppressed, so no second near-identical error is
    emitted.
    """
    api = _api()
    pack_text, key_text, pack_obj = _fixture_unsupported_version_in_both()
    assert pack_obj is not None
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = api.verify_evidence_pack(pack_obj, public_key_pem=key_text)
    version_errors = [message for message in platform_result.errors if _DUP_PACK_VERSION in message]
    assert version_errors == ["manifest 'pack_version' must be a supported version string (supported: 1); got '2'"]

    completed = _run_script(pack_path, key_path, _DUP_JSON)
    standalone = json.loads(completed.stdout)
    assert completed.returncode == 2, completed.stderr
    assert standalone["outcome"] == _DUP_UNCHECKED
    assert standalone["errors"] == list(platform_result.errors)


@pytest.mark.parametrize(
    _DUP_BUILD_FIXTURE,
    [
        pytest.param(_fixture_valid, id="valid"),
        pytest.param(_fixture_manifest_edited_after_signing, id=_DUP_TAMPERED),
    ],
)
def test_human_output_first_line_matches_platform_validity(build_fixture: Any, tmp_path: Path) -> None:
    api = _api()
    pack_text, key_text, pack_obj = build_fixture()
    pack_path, key_path = _write_inputs(tmp_path, pack_text, key_text)

    platform_result = _platform_result(pack_path, key_text, pack_obj)
    completed = _run_script(pack_path, key_path)

    expected_first_line = "VALID" if platform_result.valid else "INVALID"
    assert completed.stdout.splitlines()[0] == expected_first_line
    assert completed.returncode == api.exit_code_for_result(platform_result)


# ---------------------------------------------------------------------------
# Import hygiene: the script must be stdlib + cryptography only, with no dynamic
# import or exec escape hatch.
# ---------------------------------------------------------------------------


def _import_roots(tree: ast.Module) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                roots.add("")
            elif node.module:
                roots.add(node.module.split(".")[0])
    return roots


def test_standalone_verifier_imports_are_stdlib_or_cryptography() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    roots = _import_roots(tree)

    assert "farna" not in roots
    unexpected = roots - sys.stdlib_module_names - ALLOWED_THIRD_PARTY_ROOTS - {""}
    assert not unexpected, f"non-stdlib import roots: {sorted(unexpected)}"


def test_standalone_verifier_has_no_dynamic_imports_or_exec() -> None:
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    banned = {"__import__", "import_module", "exec", "eval"}
    dynamic_calls: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            continue
        if name in banned:
            dynamic_calls.append(name)

    assert not dynamic_calls, f"dynamic import/exec calls: {dynamic_calls}"


# ---------------------------------------------------------------------------
# PACK_FORMAT pinned to its single source of truth
#
# ``PACK_FORMAT`` duplicates ``EVIDENCE_PACK_VERSION`` and has no runtime link
# (the script must not import ``farna``), so this test is the link: it fails the
# moment the constant drifts from the value it mirrors. ``TOOL_VERSION`` is
# deliberately NOT pinned here - it is the verifier's own independent semantic
# version, not a copy of the product release (see the self-check suite).
# ---------------------------------------------------------------------------


def _load_script_module() -> ModuleType:
    """Import the standalone script as a module so its constants can be read."""
    spec = importlib.util.spec_from_file_location("_verify_evidence_pack_parity_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_pack_format_matches_the_platform_evidence_pack_version() -> None:
    from farna.core.evidence_pack.manifest import EVIDENCE_PACK_VERSION

    module = _load_script_module()

    assert module.PACK_FORMAT == EVIDENCE_PACK_VERSION


def test_supported_pack_version_set_matches_the_platform_supported_set() -> None:
    # FAR-3277: the SET both verifiers enforce must match, not merely the single
    # format string they advertise. A change that widened one side's supported set
    # (and therefore one side's acceptance) would otherwise pass the PACK_FORMAT
    # pin above while the two verifiers diverged on what they accept.
    from farna.core.evidence_pack.manifest import SUPPORTED_PACK_VERSIONS as PLATFORM_SUPPORTED

    module = _load_script_module()

    assert module.SUPPORTED_PACK_VERSIONS == PLATFORM_SUPPORTED


@pytest.mark.parametrize(
    (_DUP_BUILD_FIXTURE, "expected_outcome"),
    [
        pytest.param(_fixture_redacted_pack, _DUP_VERIFIED, id="redacted-valid"),
        pytest.param(_fixture_redacted_malformed_exclusion_manifest, _DUP_UNCHECKED, id="redacted-malformed-exclusion"),
        pytest.param(_fixture_redacted_tampered_exclusion_manifest, _DUP_TAMPERED, id="redacted-tampered-exclusion"),
        pytest.param(_fixture_redacted_exclusion_manifest_object_item, _DUP_UNCHECKED, id="redacted-exclusion-object-item"),
        pytest.param(_fixture_redacted_exclusion_manifest_array_item, _DUP_UNCHECKED, id="redacted-exclusion-array-item"),
        pytest.param(_fixture_redacted_exclusion_manifest_missing_real_field, _DUP_TAMPERED, id="redacted-exclusion-missing-real-field"),
        pytest.param(_fixture_redacted_binding_snapshot_default_params, _DUP_VERIFIED, id="redacted-binding-snapshot-default-params"),
        pytest.param(_fixture_redacted_provenance_nested_redacted, _DUP_VERIFIED, id="redacted-provenance-nested-redacted"),
        pytest.param(_fixture_redacted_provenance_nested_unredacted, _DUP_TAMPERED, id="redacted-provenance-nested-unredacted"),
        pytest.param(_fixture_deeply_nested_event_payload, _DUP_UNCHECKED, id="deeply-nested-event-payload"),
    ],
)
def test_redacted_parity_fixtures_have_expected_verdicts(build_fixture: Any, expected_outcome: str) -> None:
    api = _api()
    _text, key_text, pack_obj = build_fixture()
    assert pack_obj is not None
    result = api.verify_evidence_pack(pack_obj, public_key_pem=key_text)
    assert result.outcome == expected_outcome


def test_standalone_redaction_vocabulary_matches_platform() -> None:
    from farna.core.redaction_vocabulary import (
        PACK_EXCLUDED_FIELDS as PLATFORM_EXCLUDED,
    )
    from farna.core.redaction_vocabulary import (
        PACK_NEVER_EXPORTED_FIELDS as PLATFORM_NEVER_EXPORTED,
    )
    from farna.core.redaction_vocabulary import (
        PACK_STRUCTURAL_REDACTED_KEYS as PLATFORM_STRUCTURAL,
    )
    from farna.core.redaction_vocabulary import (
        REDACTION_CLASS_FIELDS as PLATFORM_CLASSES,
    )

    module = _load_script_module()

    assert module.REDACTION_CLASS_FIELDS == PLATFORM_CLASSES
    assert module.PACK_STRUCTURAL_REDACTED_KEYS == PLATFORM_STRUCTURAL
    assert module.PACK_EXCLUDED_FIELDS == PLATFORM_EXCLUDED
    assert module.PACK_NEVER_EXPORTED_FIELDS == PLATFORM_NEVER_EXPORTED
