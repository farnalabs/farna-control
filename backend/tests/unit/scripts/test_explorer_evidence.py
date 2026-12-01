"""FAR-2707 - the explorer evidence schema, redaction, fingerprint and store."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from explorer import evidence


def make_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": "run-1",
        "build_sha": "abc1234",
        "environment": "control.farna.dev",
        "route": "/runs",
        "action": "navigate",
        "selector": "/runs",
        "step": 1,
        "timestamp": "2026-12-01T03:30:00+00:00",
        "error_signature": "",
        "screenshot": "",
        "console": "",
        "network": "",
        "kind": "ok",
    }
    record.update(overrides)
    return record


def error_record(**overrides: Any) -> dict[str, Any]:
    record = make_record(
        action="navigate",
        error_signature="http_500 GET /api/v1/runs",
        kind="error",
        console="Uncaught TypeError: boom",
        network="500 GET /api/v1/runs",
    )
    record.update(overrides)
    return record


def test_valid_record_has_no_problems() -> None:
    assert evidence.validate_record(make_record()) == []


@pytest.mark.parametrize("field", evidence.REQUIRED_FIELDS)
def test_every_required_field_is_required(field: str) -> None:
    record = make_record()
    del record[field]
    problems = evidence.validate_record(record)
    assert f"missing field: {field}" in problems


def test_error_record_requires_a_signature() -> None:
    problems = evidence.validate_record(make_record(kind="error", error_signature="   "))
    assert "error_signature must be non-empty for an error record" in problems


def test_bad_timestamp_and_step_are_rejected() -> None:
    problems = evidence.validate_record(make_record(timestamp="not-a-time", step=-1))
    assert "timestamp must be an ISO-8601 string" in problems
    assert "step must be a non-negative integer" in problems


def test_unknown_kind_is_rejected() -> None:
    assert any("kind must be one of" in problem for problem in evidence.validate_record(make_record(kind="boom")))


def test_partition_records_keeps_valid_and_reports_reasons() -> None:
    partition = evidence.partition_records([make_record(), make_record(route=""), make_record(action="navigate", selector=123)])

    assert len(partition.valid) == 1
    assert len(partition.rejected) == 2
    assert "route must be a non-empty string" in partition.rejected[0]["reason"]
    assert "selector must be a string" in partition.rejected[1]["reason"]


def test_redacts_authorization_cookie_and_query_tokens() -> None:
    text = "Authorization: Bearer super-secret-token\nCookie: session=abc123; theme=dark\nGET https://control.farna.dev/api?access_token=leaked&page=2"

    redacted = evidence.redact_text(text)

    assert "super-secret-token" not in redacted
    assert "abc123" not in redacted
    assert "leaked" not in redacted
    assert "[REDACTED]" in redacted
    assert "page=2" in redacted


def test_redacts_bearer_and_url_userinfo() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue123"
    text = f"Bearer {jwt} https://user:password@example.test/x"

    redacted = evidence.redact_text(text)

    assert jwt not in redacted
    assert "password" not in redacted
    assert "Bearer [REDACTED]" in redacted


def test_redacts_a_bare_jwt() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue123"

    redacted = evidence.redact_text(f"token value was {jwt}")

    assert jwt not in redacted
    assert "[REDACTED_JWT]" in redacted


def test_redacts_a_bare_secret_assignment_in_a_console_line() -> None:
    redacted = evidence.redact_text("debug token=sekret-abc password=also-secret")

    assert "sekret-abc" not in redacted
    assert "also-secret" not in redacted
    assert "token=[REDACTED]" in redacted


def test_redact_record_covers_every_free_text_field() -> None:
    secret = "sekret-value-123"
    record = error_record(
        console=f"Authorization: Bearer {secret}",
        network=f"GET /x?token={secret}",
        error_signature=f"http_500 ?api_key={secret}",
    )

    redacted = evidence.redact_record(record)

    assert secret not in redacted["console"]
    assert secret not in redacted["network"]
    assert secret not in redacted["error_signature"]


def test_fingerprint_is_stable_across_volatile_ids() -> None:
    first = error_record(error_signature="TypeError: run 3f1c2b4a-1111-2222-3333-444455556666 failed at line 42")
    second = error_record(error_signature="TypeError: run 9a8b7c6d-1111-2222-3333-444455556666 failed at line 99")

    assert evidence.fingerprint(first) == evidence.fingerprint(second)


def test_fingerprint_differs_by_route_and_action() -> None:
    base = error_record()
    other_route = error_record(route="/evidence")
    other_action = error_record(action="click")

    assert evidence.fingerprint(base) != evidence.fingerprint(other_route)
    assert evidence.fingerprint(base) != evidence.fingerprint(other_action)


def test_fingerprint_preserves_the_http_status() -> None:
    server_error = error_record(error_signature="http_500 GET /api/v1/runs")
    not_found = error_record(error_signature="http_404 GET /api/v1/runs")

    assert evidence.fingerprint(server_error) != evidence.fingerprint(not_found)


def test_fingerprint_requires_a_signature() -> None:
    with pytest.raises(evidence.EvidenceError):
        evidence.fingerprint(make_record(kind="error"))


def test_update_store_tracks_first_last_count_and_run_count() -> None:
    store = evidence.empty_store()
    now = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    record = error_record()

    first = evidence.update_store(store, [record, record], run_id="run-1", now=now)
    key = evidence.fingerprint(record)
    assert len(first.new) == 1
    assert first.new[0]["count"] == 2
    assert first.new[0]["run_count"] == 1
    assert first.new[0]["first_seen"] == now.isoformat()

    later = now + timedelta(days=1)
    second = evidence.update_store(store, [record], run_id="run-2", now=later)
    assert second.new == []
    assert len(second.repeated) == 1
    stored = store["findings"][key]
    assert stored["count"] == 3
    assert stored["run_count"] == 2
    assert stored["first_seen"] == now.isoformat()
    assert stored["last_seen"] == later.isoformat()

    stored["accepted"] = True
    evidence.update_store(store, [record], run_id="run-3", now=later + timedelta(days=1))
    assert stored["accepted"] is True, "an accepted finding must stay accepted across runs"


def test_false_positive_rate_defaults_to_zero_and_counts_accepted() -> None:
    store = evidence.empty_store()
    now = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    evidence.update_store(store, [error_record()], run_id="run-1", now=now)
    assert evidence.false_positive_rate(store) == 0.0
    assert evidence.false_positive_rate(evidence.empty_store()) == 0.0

    finding = next(iter(store["findings"].values()))
    finding["accepted"] = True
    assert evidence.false_positive_rate(store) == 1.0


def test_store_round_trips_through_disk(tmp_path: Path) -> None:
    store = evidence.empty_store()
    now = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    evidence.update_store(store, [error_record()], run_id="run-1", now=now)
    path = tmp_path / "store.json"

    evidence.save_store(path, store)

    assert evidence.load_store(path) == store
    assert evidence.load_store(tmp_path / "missing.json") == evidence.empty_store()


def test_read_jsonl_rejects_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "raw.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(make_record()),
                "not json",
                json.dumps(["not", "an", "object"]),
                "",
            ]
        ),
        encoding="utf-8",
    )

    objects, rejected = evidence.read_jsonl(path)

    assert len(objects) == 1
    assert rejected[0]["reason"].startswith("invalid_json:")
    assert rejected[1]["reason"] == "not_an_object"


def test_write_jsonl_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "evidence.jsonl"

    assert evidence.write_jsonl(path, [make_record(), error_record()]) == 2
    objects, rejected = evidence.read_jsonl(path)

    assert len(objects) == 2
    assert rejected == []
