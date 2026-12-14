#!/usr/bin/env python3
"""Generate the SYNTHETIC sample evidence pack shipped in this directory (FAR-3271).

These artefacts exist so a reader of the published documentation can run the
shipped offline verifier against a real evidence pack without ever touching a
customer instance. Every identifier, timestamp and payload below is invented
placeholder data. No organisation, person, repository, pipeline or agent named
here exists: the organisation is "Example Organisation", the pipeline is
"Sample Daily Check", and every id is an obvious filler UUID.

The bytes are produced by the real exporter, never hand-assembled.
``build_evidence_pack`` (``farna.core.evidence_pack``) writes the audit events,
re-derives the hash chain, builds the canonical manifest, digests every bundle
file and signs the manifest with Ed25519 through ``sign_manifest``;
``encode_run_record`` (``farna.core.evidence_pack.run_record``) produces
``run-record.json``. Only the DATA is fictional, so the artefact is genuine in
every way the verification claims: the signature, the chain and the digests are
real, and ``scripts/verify_evidence_pack.py`` re-derives them from the emitted
bytes exactly as it would for a customer pack.

The signing key is minted fresh in memory on every run
(``farna.core.crypto.generate_keypair``). The public half is written to
``verification-key.pem``; the private half is never written, printed or logged,
and is discarded when the process exits.

Determinism and re-running. The sample data, the event timestamps and the
manifest's ``created_at`` are fixed constants, and the tampering is computed
from those bytes, so a re-run reproduces the same data and the same one-byte
mutation. The KEY is not reproducible (a fresh keypair per run), so neither is
the signature or the public key file. The generator therefore refuses to
overwrite the committed artefacts unless ``--force`` is passed: a silent re-run
would replace the pack that the transcript in ``docs/evidence-pack-sample.md``
was captured against. After ``--force``, that transcript must be recaptured.

Run it from the repository root:

    uv run --project backend python docs/examples/evidence-pack/generate_sample.py

Outputs, written next to this script:

* ``pack.json`` - the intact, signed pack.
* ``verification-key.pem`` - the public key its manifest is signed with.
* ``tampered-pack.json`` - the same pack with one byte of ``run-record.json``
  changed after signing, so the shipped verifier rejects it.
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from farna.core.audit_logger.hashing import compute_event_hash
from farna.core.crypto import generate_keypair
from farna.core.evidence_pack import build_evidence_pack, verify_evidence_pack
from farna.core.evidence_pack.run_record import RUN_RECORD_FILE, encode_run_record

OUTPUT_DIR = Path(__file__).resolve().parent
PACK_PATH = OUTPUT_DIR / "pack.json"
TAMPERED_PATH = OUTPUT_DIR / "tampered-pack.json"
PUBLIC_KEY_PATH = OUTPUT_DIR / "verification-key.pem"

#: Every identifier below is a filler UUID, not a real one.
ORGANISATION_ID = "11111111-1111-4111-8111-111111111111"
PIPELINE_ID = "22222222-2222-4222-8222-222222222222"
RUN_ID = "33333333-3333-4333-8333-333333333333"
SNAPSHOT_ID = "44444444-4444-4444-8444-444444444444"
ACTOR_ID = "55555555-5555-4555-8555-555555555555"
EVENT_CREATED_ID = "66666666-6666-4666-8666-666666666661"
EVENT_DECIDED_ID = "66666666-6666-4666-8666-666666666662"
EVENT_COMPLETED_ID = "66666666-6666-4666-8666-666666666663"

#: Fixed timestamps, so the sample data is identical on every run.
RUN_CREATED_AT = datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC)
RUN_STARTED_AT = datetime(2026, 1, 15, 10, 0, 4, tzinfo=UTC)
RUN_COMPLETED_AT = datetime(2026, 1, 15, 10, 4, 30, tzinfo=UTC)
PACK_CREATED_AT = "2026-01-15T10:05:00+00:00"

#: The exporter identity stamped into the manifest - not a credential.
EXPORTER_IDENTITY = "farna-control (synthetic sample)"

#: The byte sequence the tampered copy is derived from, and what it edits.
TAMPERED_FILE = RUN_RECORD_FILE
TAMPER_TARGET = b'"status":"complete"'
TAMPER_VALUE_PREFIX = b'"status":"'


@dataclass(frozen=True, slots=True)
class SampleRun:
    """A duck-typed stand-in for a ``Run`` row, carrying placeholder values only.

    ``encode_run_record`` reads simple attributes off the row, so a frozen
    dataclass of the same shape exercises the real serializer without a database.
    """

    id: str
    organisation_id: str
    run_number: int
    pipeline_id: str
    snapshot_id: str
    trigger_type: str
    execution_origin: str | None
    status: str
    created_at: datetime
    started_at: datetime
    completed_at: datetime
    error_code: str | None
    error_detail: str | None
    work_intact: bool | None
    total_cost_usd: Decimal
    total_tokens: int
    owner_team_id: str | None
    run_classification: dict[str, Any]


def _sample_run() -> SampleRun:
    """The fictional run whose record travels inside the pack."""
    return SampleRun(
        id=RUN_ID,
        organisation_id=ORGANISATION_ID,
        run_number=42,
        pipeline_id=PIPELINE_ID,
        snapshot_id=SNAPSHOT_ID,
        trigger_type="cron",
        execution_origin=None,
        status="complete",
        created_at=RUN_CREATED_AT,
        started_at=RUN_STARTED_AT,
        completed_at=RUN_COMPLETED_AT,
        error_code=None,
        error_detail=None,
        work_intact=None,
        total_cost_usd=Decimal("0.4231"),
        total_tokens=18450,
        owner_team_id=None,
        run_classification={
            "value": "delivered",
            "reason": "Sample determination: the fictional node reported a completed result.",
            "delivered_pr_urls": ["https://example.invalid/example-org/example-repo/pull/1"],
            "delivery_confidence": "high",
            "work_intact": True,
        },
    )


def _raw_events() -> list[dict[str, Any]]:
    """The three fictional audit events, before their chain links are derived."""
    return [
        {
            "id": EVENT_CREATED_ID,
            "event_type": "run.created",
            "actor_user_id": ACTOR_ID,
            "resource_type": "run",
            "resource_id": RUN_ID,
            "payload_json": {"pipeline_name": "Sample Daily Check", "trigger_type": "cron"},
            "request_id": "sample-request-0001",
            "created_at": "2026-01-15T10:00:00+00:00",
        },
        {
            "id": EVENT_DECIDED_ID,
            "event_type": "hitl.gate_decided",
            "actor_user_id": ACTOR_ID,
            "resource_type": "run",
            "resource_id": RUN_ID,
            "payload_json": {"decision": "approved", "gate": "Sample approval gate"},
            "request_id": "sample-request-0002",
            "created_at": "2026-01-15T10:02:30+00:00",
        },
        {
            "id": EVENT_COMPLETED_ID,
            "event_type": "run.completed",
            "actor_user_id": ACTOR_ID,
            "resource_type": "run",
            "resource_id": RUN_ID,
            "payload_json": {"status": "complete", "run_number": 42},
            "request_id": "sample-request-0003",
            "created_at": "2026-01-15T10:04:30+00:00",
        },
    ]


def _chain(events: Sequence[Mapping[str, Any]], organisation_id: str) -> list[dict[str, Any]]:
    """Link *events* into the org hash chain, using the one real hash function.

    ``previous_hash`` is set from the real ``compute_event_hash`` rather than
    typed in, so the intact pack's chain is genuinely intact.
    """
    chained: list[dict[str, Any]] = []
    previous_hash: str | None = None
    for event in events:
        record = dict(event, previous_hash=previous_hash)
        chained.append(record)
        previous_hash = compute_event_hash(
            str(record["event_type"]),
            record["actor_user_id"],
            record["resource_type"],
            record["resource_id"],
            record["payload_json"],
            record["request_id"],
            record["previous_hash"],
            record["id"],
            organisation_id,
            record["created_at"],
        )
    return chained


def build_sample_pack() -> tuple[dict[str, Any], str]:
    """Build the intact, signed sample pack with a freshly minted ephemeral key.

    Returns ``(pack, public_key_pem)``, never the private key: the private half
    never leaves this frame, is written or printed nowhere, and is discarded when
    this function returns.
    """
    private_key_pem, public_key_pem = generate_keypair()
    pack = build_evidence_pack(
        organisation_id=ORGANISATION_ID,
        events=_chain(_raw_events(), ORGANISATION_ID),
        extra_files={RUN_RECORD_FILE: encode_run_record(_sample_run())},
        run_ids=[RUN_ID],
        exporter_identity=EXPORTER_IDENTITY,
        created_at=PACK_CREATED_AT,
        private_key_pem=private_key_pem,
    )
    del private_key_pem
    return pack, public_key_pem


def tamper(pack: Mapping[str, Any]) -> tuple[dict[str, Any], int, int, int]:
    """Return *pack* with ONE byte of ``run-record.json`` changed after signing.

    The mutation is derived from the emitted bytes, so it is reproducible and
    provably a single byte: byte ``offset`` of the run record is XOR-ed with
    ``0x01``, which keeps the record valid JSON while changing its digest. The
    signed manifest still carries the original digest, so the shipped verifier
    reports the file as tampered.

    Returns ``(tampered_pack, offset, byte_before, byte_after)``.
    """
    tampered = copy.deepcopy(dict(pack))
    files = tampered["files"]
    original = base64.b64decode(files[TAMPERED_FILE]["content_b64"])
    if original.count(TAMPER_TARGET) != 1:
        raise RuntimeError(f"expected exactly one {TAMPER_TARGET!r} in {TAMPERED_FILE}, found {original.count(TAMPER_TARGET)}")
    offset = original.index(TAMPER_TARGET) + len(TAMPER_VALUE_PREFIX)
    mutated = bytearray(original)
    before = mutated[offset]
    mutated[offset] ^= 0x01
    after = mutated[offset]
    files[TAMPERED_FILE] = {"content_b64": base64.b64encode(bytes(mutated)).decode("ascii")}
    return tampered, offset, before, after


def _assert_sample_pair(pack: Mapping[str, Any], tampered: Mapping[str, Any], public_key_pem: str) -> None:
    """Fail loud unless the pair really is (verifies, rejected) before anything is written.

    This runs the verifier the exporter ships, so a future change to the pack
    format cannot silently turn this sample into a pair that no longer
    demonstrates anything.
    """
    intact = verify_evidence_pack(dict(pack), public_key_pem=public_key_pem)
    if not intact.valid:
        raise RuntimeError(f"the generated sample pack does not verify: {intact.errors}")
    mutated = verify_evidence_pack(dict(tampered), public_key_pem=public_key_pem)
    if mutated.valid:
        raise RuntimeError("the tampered sample pack still verifies, so it would demonstrate nothing")
    if mutated.files_ok:
        raise RuntimeError(f"the tampered sample pack was rejected for a reason other than its file digest: {mutated.errors}")


def _pack_document(pack: Mapping[str, Any]) -> str:
    """Serialise a pack for commit: stable key order, trailing newline."""
    return json.dumps(dict(pack), indent=2, sort_keys=True) + "\n"


def _refuse_to_overwrite(force: bool) -> None:
    """Refuse a silent re-run, which would invalidate the captured transcript."""
    existing = [path.name for path in (PACK_PATH, TAMPERED_PATH, PUBLIC_KEY_PATH) if path.exists()]
    if existing and not force:
        raise SystemExit(f"refusing to overwrite the committed sample ({', '.join(existing)}): a re-run mints a NEW signing key, so the pack bytes and the transcript captured against them would no longer match. Pass --force only if you will recapture docs/evidence-pack-sample.md.")


def main(argv: Sequence[str] | None = None) -> int:
    """Write the three sample artefacts; return a process exit code."""
    parser = argparse.ArgumentParser(description="Generate the synthetic sample evidence pack (FAR-3271).")
    parser.add_argument("--force", action="store_true", help="Overwrite existing artefacts (mints a new key; recapture the documented transcript).")
    args = parser.parse_args(argv)
    _refuse_to_overwrite(args.force)

    pack, public_key_pem = build_sample_pack()
    tampered, offset, before, after = tamper(pack)
    _assert_sample_pair(pack, tampered, public_key_pem)

    # Written as bytes, not text: a text-mode write translates "\n" to the
    # platform's line ending on Windows, so the working-tree bytes would differ
    # from the LF blob git stores and the digests quoted in the documentation
    # would not describe the committed files.
    PACK_PATH.write_bytes(_pack_document(pack).encode("utf-8"))
    TAMPERED_PATH.write_bytes(_pack_document(tampered).encode("utf-8"))
    PUBLIC_KEY_PATH.write_bytes(public_key_pem.encode("utf-8"))

    print(f"wrote {PACK_PATH.name} ({PACK_PATH.stat().st_size} bytes)")
    print(f"wrote {TAMPERED_PATH.name} ({TAMPERED_PATH.stat().st_size} bytes)")
    print(f"wrote {PUBLIC_KEY_PATH.name} ({PUBLIC_KEY_PATH.stat().st_size} bytes)")
    print(f"tampered {TAMPERED_FILE} at byte offset {offset}: {bytes([before])!r} -> {bytes([after])!r}")
    print("the Ed25519 private key was generated in memory and discarded; only the public key is on disk")
    return 0


if __name__ == "__main__":
    sys.exit(main())
