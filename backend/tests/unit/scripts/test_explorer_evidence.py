"""FAR-2707 - the explorer evidence schema, redaction, fingerprint and store."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from explorer import evidence
from explorer import main as explorer_main

REPO_ROOT = Path(__file__).resolve().parents[4]
DRIVE_SCRIPT = REPO_ROOT / "scripts" / "explorer" / "drive.mjs"
EXPLORER_CONFIG = REPO_ROOT / "configs" / "nightly-explorer.json"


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
        screenshot="screenshots/runs-error.png",
    )
    record.update(overrides)
    return record


def test_valid_record_has_no_problems() -> None:
    assert not evidence.validate_record(make_record())


@pytest.mark.parametrize("field", evidence.REQUIRED_FIELDS)
def test_every_required_field_is_required(field: str) -> None:
    record = make_record()
    del record[field]
    problems = evidence.validate_record(record)
    assert f"missing field: {field}" in problems


def test_error_record_requires_a_signature() -> None:
    problems = evidence.validate_record(make_record(kind="error", error_signature="   ", screenshot="shot.png", console="boom"))
    assert "error_signature must be non-empty for an error record" in problems


def test_an_error_record_without_a_screenshot_is_rejected() -> None:
    """An error with no artifact is a claim, not evidence."""

    problems = evidence.validate_record(error_record(screenshot=""))

    assert "an error record needs a non-empty screenshot or video" in problems


def test_an_error_record_without_an_observation_is_rejected() -> None:
    problems = evidence.validate_record(error_record(console="", network=""))

    assert "an error record needs at least one non-empty console or network observation" in problems


def test_an_error_record_with_a_video_is_accepted() -> None:
    assert not evidence.validate_record(error_record(screenshot="", video="screenshots/runs-error.webm"))


def test_a_skipped_record_must_say_who_skipped_it() -> None:
    record = make_record(kind="skipped", action="skipped", skipped_by="policy")
    assert not evidence.validate_record(record)

    problems = evidence.validate_record({key: value for key, value in record.items() if key != "skipped_by"})
    assert any("skipped_by" in problem for problem in problems)

    assert any("skipped_by" in problem for problem in evidence.validate_record({**record, "skipped_by": "nobody"}))


def test_bad_timestamp_and_step_are_rejected() -> None:
    problems = evidence.validate_record(make_record(timestamp="not-a-time", step=-1))
    assert "timestamp must be an ISO-8601 string" in problems
    assert "step must be a non-negative integer" in problems


def test_unknown_kind_is_rejected() -> None:
    assert any("kind must be one of" in problem for problem in evidence.validate_record(make_record(kind="boom")))


def test_a_known_schema_version_is_accepted() -> None:
    assert not evidence.validate_record(make_record(schema_version=evidence.SCHEMA_VERSION))
    # A lower version is a legacy record the current schema still validates.
    assert not evidence.validate_record(make_record(schema_version=1))


def test_a_newer_or_malformed_schema_version_is_rejected() -> None:
    """``SCHEMA_VERSION`` is a contract, not a free-form integer."""

    newer = evidence.validate_record(make_record(schema_version=evidence.SCHEMA_VERSION + 1))
    assert any("schema_version must be between" in problem for problem in newer)

    malformed = evidence.validate_record(make_record(schema_version="2"))
    assert any("schema_version must be an integer" in problem for problem in malformed)

    boolean = evidence.validate_record(make_record(schema_version=True))
    assert any("schema_version must be an integer" in problem for problem in boolean)


def test_the_driver_schema_version_matches_the_intake() -> None:
    """One source of truth: the Python constant and the driver default agree.

    ``main.py`` passes ``evidence.SCHEMA_VERSION`` to the driver on every
    production run, and this pins the driver's standalone default so the two
    cannot drift silently.
    """

    source = DRIVE_SCRIPT.read_text(encoding="utf-8")
    declared = re.search(r"export const SCHEMA_VERSION = (\d+)", source)

    assert declared is not None, "drive.mjs no longer declares SCHEMA_VERSION"
    assert int(declared.group(1)) == evidence.SCHEMA_VERSION


def test_partition_records_keeps_valid_and_reports_reasons() -> None:
    partition = evidence.partition_records([make_record(), make_record(route=""), make_record(action="navigate", selector=123)])

    assert len(partition.valid) == 1
    assert len(partition.rejected) == 2
    assert "route must be a non-empty string" in partition.rejected[0]["reason"]
    assert "selector must be a string" in partition.rejected[1]["reason"]


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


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


@pytest.mark.parametrize(
    "key",
    ["accessToken", "refreshToken", "idToken", "apiKey", "clientSecret", "privateKey", "sessionId", "authToken", "X-Api-Key", "refresh_token"],
    ids=["access-token", "refresh-token", "id-token", "api-key", "client-secret", "private-key", "session-id", "auth-token", "x-api-key", "refresh-token-snake"],
)
def test_redacts_a_camel_case_secret_key_in_json(key: str) -> None:
    payload = json.dumps({key: "super-sekret-value", "page": 2})

    redacted = evidence.redact_text(payload)

    assert "super-sekret-value" not in redacted
    assert f'"{key}": "[REDACTED]"' in redacted
    assert '"page": 2' in redacted


@pytest.mark.parametrize("key", ["keyword", "monkey", "page"])
def test_a_benign_key_containing_key_is_not_redacted(key: str) -> None:
    payload = json.dumps({key: "visible-value"})

    assert "visible-value" in evidence.redact_text(payload)


def test_redacts_a_camel_case_assignment_outside_json() -> None:
    redacted = evidence.redact_text("debug accessToken=sekret-xyz next=ok")

    assert "sekret-xyz" not in redacted
    assert "accessToken=[REDACTED]" in redacted
    assert "next=ok" in redacted


@pytest.mark.parametrize("marker", ["reset", "invite", "verify", "accept"])
def test_redacts_the_one_time_token_in_a_path(marker: str) -> None:
    redacted = evidence.redact_text(f"https://control.farna.dev/{marker}/one-time-token-123?x=1")

    assert "one-time-token-123" not in redacted
    assert f"/{marker}/[REDACTED]" in redacted


def test_redact_record_covers_every_free_text_field() -> None:
    secret = "sekret-value-123"
    record = error_record(
        console=f"Authorization: Bearer {secret}",
        network=f"GET /x?token={secret}",
        error_signature=f"http_500 ?api_key={secret}",
        screenshot=f"/evidence/screenshots/shot.png?accessToken={secret}",
        selector=f"a[href=/x?accessToken={secret}]",
    )

    redacted = evidence.redact_record(record)

    for field in ("console", "network", "error_signature", "screenshot", "selector"):
        assert secret not in redacted[field], field
        assert "[REDACTED]" in redacted[field], field


def test_redact_record_redacts_a_one_time_token_in_the_route() -> None:
    """The navigation crawler records the URL it visited.

    A discovered ``/verify/<token>`` link must be redacted exactly like every
    other free-text field, or the token leaks into the evidence, the store and
    the issue body.
    """

    record = make_record(route="/verify/SUPER-SECRET-TOKEN-123")

    redacted = evidence.redact_record(record)

    assert redacted["route"] == "/verify/[REDACTED]"
    assert "SUPER-SECRET-TOKEN-123" not in redacted["route"]


def test_a_route_token_never_reaches_the_store_or_the_issue_body(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """End-to-end: a token in ``route`` is redacted by the intake.

    The driver redacts too, but a driver bug must not be able to leak the token
    into the committed store or the issue body, so this exercises the Python
    second pass through the real run pipeline.
    """

    token = "SUPER-SECRET-TOKEN-123"
    raw = tmp_path / "raw.jsonl"
    raw.write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "build_sha": "abc1234",
                "environment": "control.farna.dev",
                "route": f"/verify/{token}",
                "action": "navigate",
                "selector": f"/verify/{token}",
                "step": 1,
                "timestamp": "2026-12-01T03:30:00+00:00",
                "error_signature": f"http_500 GET /verify/{token}",
                "screenshot": "screenshots/verify.png",
                "console": "",
                "network": f"500 GET /verify/{token}",
                "kind": "error",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    evidence_dir = tmp_path / "evidence"
    store_path = tmp_path / "store.json"

    exit_code = explorer_main.main(
        [
            "--raw-jsonl",
            str(raw),
            "--config",
            str(EXPLORER_CONFIG),
            "--evidence-dir",
            str(evidence_dir),
            "--store",
            str(store_path),
            "--report-only",
            "--print-issue-body",
        ]
    )

    assert exit_code == explorer_main.EXIT_OK, capsys.readouterr().err
    issue_body = capsys.readouterr().out
    store_text = store_path.read_text(encoding="utf-8")
    evidence_text = (evidence_dir / "evidence.jsonl").read_text(encoding="utf-8")
    summary_text = (evidence_dir / "summary.json").read_text(encoding="utf-8")

    for label, text in (
        ("issue body", issue_body),
        ("store", store_text),
        ("evidence", evidence_text),
        ("summary", summary_text),
    ):
        assert token not in text, label
    assert "/verify/[REDACTED]" in store_text
    store = json.loads(store_text)
    finding = next(iter(store["findings"].values()))
    assert finding["route"] == "/verify/[REDACTED]"


# --------------------------------------------------------------------------- #
# Fingerprinting
# --------------------------------------------------------------------------- #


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


def test_two_cache_buster_values_yield_one_fingerprint() -> None:
    first = error_record(error_signature="http_500 GET /api/v1/runs?v=abc123")
    second = error_record(error_signature="http_500 GET /api/v1/runs?v=xyz789")

    assert evidence.fingerprint(first) == evidence.fingerprint(second)
    assert "?" not in evidence.normalise_signature(first["error_signature"])


def test_a_short_alphanumeric_id_with_a_digit_is_collapsed() -> None:
    normalised = evidence.normalise_signature("chunk a1b2c3 failed to load")

    assert normalised == "chunk <id> failed to load"


def test_a_long_signature_is_capped_before_hashing() -> None:
    normalised = evidence.normalise_signature("x" * 500)

    assert len(normalised) <= evidence.SIGNATURE_MAX_CHARS


def test_two_iso_timestamps_yield_one_fingerprint() -> None:
    first = error_record(error_signature="request timed out at 2026-12-01T03:30:00.000Z after retry")
    second = error_record(error_signature="request timed out at 2026-12-02T11:22:33.444+01:00 after retry")

    assert evidence.fingerprint(first) == evidence.fingerprint(second)
    assert "<ts>" in evidence.normalise_signature(first["error_signature"])


def test_two_epoch_ms_timestamps_yield_one_fingerprint() -> None:
    first = error_record(error_signature="stalled since 1733020200000")
    second = error_record(error_signature="stalled since 1733098680123")

    assert evidence.fingerprint(first) == evidence.fingerprint(second)
    assert "<ts>" in evidence.normalise_signature(first["error_signature"])


def test_fingerprint_requires_a_signature() -> None:
    with pytest.raises(evidence.EvidenceError):
        evidence.fingerprint(make_record(kind="error"))


# --------------------------------------------------------------------------- #
# Store and triage
# --------------------------------------------------------------------------- #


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
    assert not second.new
    assert len(second.repeated) == 1
    stored = store["findings"][key]
    assert stored["count"] == 3
    assert stored["run_count"] == 2
    assert stored["first_seen"] == now.isoformat()
    assert stored["last_seen"] == later.isoformat()

    stored["accepted"] = True
    evidence.update_store(store, [record], run_id="run-3", now=later + timedelta(days=1))
    assert stored["accepted"] is True, "an accepted finding must stay accepted across runs"


def test_false_positive_rate_is_none_until_something_is_triaged() -> None:
    store = evidence.empty_store()
    now = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)

    assert evidence.false_positive_rate(store) is None
    assert evidence.triage_counts(store)["total"] == 0

    evidence.update_store(store, [error_record()], run_id="run-1", now=now)
    assert evidence.false_positive_rate(store) is None, "an unjudged store is not a measured 0.0"
    assert evidence.triage_counts(store) == {"total": 1, "accepted": 0, "confirmed": 0, "triaged": 0}

    finding = next(iter(store["findings"].values()))
    evidence.mark_finding(store, finding["fingerprint"], accepted=True)
    assert evidence.false_positive_rate(store) == 1.0


def test_a_confirmed_finding_is_triaged_but_not_a_false_positive() -> None:
    store = evidence.empty_store()
    evidence.update_store(store, [error_record()], run_id="run-1", now=datetime(2026, 12, 1, tzinfo=UTC))
    accepted = next(iter(store["findings"].values()))
    evidence.mark_finding(store, accepted["fingerprint"], accepted=True)
    second = error_record(route="/evidence", error_signature="http_500 GET /api/v1/evidence")
    evidence.update_store(store, [second], run_id="run-1", now=datetime(2026, 12, 1, tzinfo=UTC))
    confirmed = store["findings"][evidence.fingerprint(second)]
    evidence.mark_finding(store, confirmed["fingerprint"], accepted=False, confirmed=True)

    counts = evidence.triage_counts(store)
    assert counts == {"total": 2, "accepted": 1, "confirmed": 1, "triaged": 2}
    assert evidence.false_positive_rate(store) == 0.5


def test_marking_an_unknown_fingerprint_is_refused() -> None:
    with pytest.raises(evidence.StoreError):
        evidence.mark_finding(evidence.empty_store(), "deadbeef", accepted=True)


def test_the_triage_stage_marks_a_finding_accepted(tmp_path: Path) -> None:
    """The false-positive rate needs a real, executable triage path."""

    store_path = tmp_path / "findings-store.json"
    store = evidence.empty_store()
    record = error_record()
    evidence.update_store(store, [record], run_id="run-1", now=datetime(2026, 12, 1, tzinfo=UTC))
    evidence.save_store(store_path, store)
    fingerprint_value = evidence.fingerprint(record)

    exit_code = explorer_main.main(["--stage", "triage", "--store", str(store_path), "--accept", fingerprint_value])

    assert exit_code == explorer_main.EXIT_OK
    reloaded = evidence.load_store(store_path)
    assert reloaded["findings"][fingerprint_value]["accepted"] is True
    assert evidence.false_positive_rate(reloaded) == 1.0


def test_the_triage_stage_refuses_an_unknown_fingerprint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store_path = tmp_path / "findings-store.json"

    exit_code = explorer_main.main(["--stage", "triage", "--store", str(store_path), "--accept", "nope"])

    assert exit_code == explorer_main.EXIT_FAILURE
    assert "no finding with fingerprint" in capsys.readouterr().err


def test_store_round_trips_through_disk(tmp_path: Path) -> None:
    store = evidence.empty_store()
    now = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    evidence.update_store(store, [error_record()], run_id="run-1", now=now)
    path = tmp_path / "store.json"

    evidence.save_store(path, store)

    assert evidence.load_store(path) == store
    assert evidence.load_store(tmp_path / "missing.json") == evidence.empty_store()


# --------------------------------------------------------------------------- #
# Raw stream
# --------------------------------------------------------------------------- #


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
    assert objects[0]["_source_line"] == 1
    assert rejected[0]["reason"].startswith("invalid_json:")
    assert rejected[1]["reason"] == "not_an_object"


def test_a_rejected_record_carries_its_source_line(tmp_path: Path) -> None:
    path = tmp_path / "raw.jsonl"
    path.write_text("\n".join([json.dumps(make_record()), json.dumps(make_record(route=""))]), encoding="utf-8")

    objects, _ = evidence.read_jsonl(path)
    partition = evidence.partition_records(objects)

    assert partition.rejected[0]["line"] == 2
    assert "route must be a non-empty string" in partition.rejected[0]["reason"]


def test_a_rejected_record_carries_its_kind_and_route() -> None:
    """A rejection must say WHAT was dropped, or a lost error looks like noise."""

    partition = evidence.partition_records(
        [
            make_record(),
            error_record(screenshot=""),
            make_record(kind="skipped", action="skipped", skipped_by="nobody"),
        ]
    )

    error_entry, skipped_entry = partition.rejected
    assert error_entry["kind"] == "error"
    assert error_entry["route"] == "/runs"
    assert skipped_entry["kind"] == "skipped"
    assert skipped_entry["route"] == "/runs"


def test_rejected_errors_selects_only_error_records() -> None:
    partition = evidence.partition_records([error_record(screenshot=""), make_record(timestamp="not-a-time")])

    lost = evidence.rejected_errors(partition.rejected)

    assert len(lost) == 1
    assert lost[0]["kind"] == "error"
    assert not evidence.rejected_errors([{"reason": "invalid_json: x"}])


def test_write_jsonl_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "evidence.jsonl"

    assert evidence.write_jsonl(path, [make_record(), error_record()]) == 2
    objects, rejected = evidence.read_jsonl(path)

    assert len(objects) == 2
    assert not rejected


def test_write_jsonl_strips_the_internal_source_line(tmp_path: Path) -> None:
    path = tmp_path / "evidence.jsonl"
    record = {**make_record(), "_source_line": 7}

    evidence.write_jsonl(path, [record])

    assert "_source_line" not in path.read_text(encoding="utf-8")
