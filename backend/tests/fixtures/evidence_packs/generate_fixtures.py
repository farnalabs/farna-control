"""One-off provenance record for the frozen evidence-pack fixtures (FAR-3261).

THIS MODULE IS NOT RUN BY ANY TEST. It exists only to record exactly how the
immutable artefacts under this directory were produced, so a future maintainer
can see the real exporter calls (``build_evidence_pack`` / ``generate_keypair``)
that minted them.

The packs in ``valid/``, ``tampered/`` and ``outcome_not_verified/`` are
**immutable artefacts**. Re-running this script mints a FRESH Ed25519 keypair and
therefore DIFFERENT pack bytes and a DIFFERENT public key; it does NOT reproduce
the committed fixtures byte-for-byte. The golden test
(``tests/unit/scripts/test_verify_evidence_pack_golden.py``) reads the committed
packs and key directly and never imports this module, so the current exporter
cannot rebuild (and therefore cannot silently bless a format regression in) the
fixtures it verifies.

To regenerate deliberately (a maintenance action, not a routine one), run from
``backend/``::

    uv run --no-sync python tests/fixtures/evidence_packs/generate_fixtures.py <git-commit>

where ``<git-commit>`` is the commit the packs are being generated from (recorded
in ``expected.json``). Omit the argument to let the script read ``git rev-parse
HEAD`` itself.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

#: The fixture organisation id (obviously a placeholder, never a real tenant).
ORG = "00000000-0000-0000-0000-0000000000aa"

#: Fixed creation timestamp so the packs are reproducible given a fixed keypair.
CREATED_AT = "2026-12-12T12:00:00+00:00"

#: A minimal run record, carried as a signed bundle file beside the events.
RUN_RECORD = (json.dumps({"run_id": "run-1", "status": "complete", "run_number": 1}, sort_keys=True) + "\n").encode()

HERE = Path(__file__).resolve().parent


def _linked_events(count: int = 2) -> list[dict[str, Any]]:
    """A gapless, correctly-linked org-scope audit chain in the export dict shape."""
    from farna.core.audit_logger.hashing import compute_event_hash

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
        previous = compute_event_hash(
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


def _build(private_pem: str, *, events: list[dict[str, Any]], truncated: bool = False, truncation: dict[str, Any] | None = None, scope: str = "org") -> dict[str, Any]:
    """Build and sign one pack with the real exporter."""
    from farna.core.evidence_pack import build_evidence_pack

    return build_evidence_pack(
        organisation_id=ORG,
        events=events,
        extra_files={"run-record.json": RUN_RECORD},
        run_ids=["run-1"],
        exporter_identity="golden-fixture",
        created_at=CREATED_AT,
        private_key_pem=private_pem,
        truncated=truncated,
        truncation=truncation,
        scope=scope,
    )


def _write_pack(relative: str, pack: dict[str, Any]) -> None:
    target = HERE / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(pack, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _resolve_commit(argv: list[str]) -> str:
    if len(argv) > 1 and argv[1].strip():
        return argv[1].strip()
    try:
        completed = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, timeout=30)  # noqa: S607 - fixed argv, no shell
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return completed.stdout.strip()


def main(argv: list[str]) -> int:
    """Mint the fixtures from a fresh keypair and record the expected verdicts."""
    from farna.core.crypto import generate_keypair

    commit = _resolve_commit(argv)
    private_pem, public_pem = generate_keypair()

    # 1. valid: a well-formed, correctly-signed pack that verifies.
    valid = _build(private_pem, events=_linked_events(2))
    _write_pack("valid/evidence-pack.json", valid)

    # 2. tampered: the run-record bundle bytes are mutated AFTER signing, so the
    #    recomputed SHA-256 no longer matches the signed manifest.
    tampered = _build(private_pem, events=_linked_events(2))
    tampered["files"]["run-record.json"]["content_b64"] = base64.b64encode(b'{"run_id": "run-1", "status": "FORGED"}\n').decode("ascii")
    _write_pack("tampered/evidence-pack.json", tampered)

    # 3. outcome_not_verified: a truncated org-scope chain. The oldest event is
    #    dropped, so the retained segment no longer starts at genesis and the
    #    re-derived chain honestly declares valid=False. The exporter signs that
    #    truthful verdict; integrity is intact but the evidence is not verified.
    events = _linked_events(2)
    retained = [events[1]]
    truncation = {
        "dropped_end": "oldest",
        "dropped_event_count": 1,
        "retained_event_count": 1,
        "total_event_count": 2,
        "first_retained_id": retained[0]["id"],
        "first_retained_previous_hash": retained[0]["previous_hash"],
        "pinned_event_count": 0,
        "pinned_event_types": [],
    }
    truncated = _build(private_pem, events=retained, truncated=True, truncation=truncation, scope="org")
    _write_pack("outcome_not_verified/evidence-pack.json", truncated)

    (HERE / "public_key.pem").write_text(public_pem, encoding="utf-8")

    expected = {
        "valid": {"outcome": "verified", "exit_code": 0, "generated_from_commit": commit},
        "tampered": {"outcome": "tampered", "exit_code": 1, "generated_from_commit": commit},
        "outcome_not_verified": {"outcome": "outcome_not_verified", "exit_code": 4, "generated_from_commit": commit},
    }
    (HERE / "expected.json").write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
