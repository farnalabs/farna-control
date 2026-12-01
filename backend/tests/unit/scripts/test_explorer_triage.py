"""FAR-2707 - the explorer run summary, false-positive rate and issue-body cap."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from explorer import evidence, triage


def make_record(route: str = "/runs", signature: str = "http_500 GET /api/v1/runs", **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": "run-1",
        "build_sha": "abc1234",
        "environment": "control.farna.dev",
        "route": route,
        "action": "navigate",
        "selector": route,
        "step": 1,
        "timestamp": "2026-12-01T03:30:00+00:00",
        "error_signature": signature,
        "screenshot": "shot.png",
        "console": "",
        "network": "",
        "kind": "error",
    }
    record.update(overrides)
    return record


def make_ok(route: str = "/runs") -> dict[str, Any]:
    return make_record(route=route, signature="", kind="ok", screenshot="")


def make_skip(reason: str = "skipped: denied_phrase:sign out", skipped_by: str = "policy") -> dict[str, Any]:
    return make_record(route="/runs", signature=reason, kind="skipped", action="skipped", screenshot="", skipped_by=skipped_by)


def run_update(store: dict[str, Any], records: list[dict[str, Any]], run_id: str, day: int) -> evidence.StoreUpdate:
    now = datetime(2026, 12, day, 3, 30, tzinfo=UTC)
    return evidence.update_store(store, records, run_id=run_id, now=now)


def meta(run_id: str = "run-2") -> dict[str, str]:
    return {
        "run_id": run_id,
        "build_sha": "abc1234",
        "environment": "control.farna.dev",
        "generated_at": "2026-12-02T03:30:00+00:00",
    }


def test_summary_counts_new_and_repeated_findings() -> None:
    store = evidence.empty_store()
    first = [make_ok(), make_record()]
    first_update = run_update(store, first, "run-1", 1)

    first_summary = triage.build_summary(first, first_update, meta("run-1"), store=store)
    assert first_summary["new_count"] == 1
    assert first_summary["repeated_count"] == 0
    assert first_summary["error_records"] == 1
    assert first_summary["ok_records"] == 1
    assert first_summary["has_new"] is True

    repeat = make_record()
    fresh = make_record(route="/evidence", signature="http_500 GET /api/v1/evidence")
    second = [repeat, fresh]
    second_update = run_update(store, second, "run-2", 2)

    second_summary = triage.build_summary(second, second_update, meta("run-2"), store=store)
    assert second_summary["new_count"] == 1
    assert second_summary["repeated_count"] == 1
    assert second_summary["repeated_findings"][0]["count"] == 2
    assert second_summary["total_findings"] == 2

    # Only findings observed in THIS run are new/repeated, even when the store
    # still holds others from earlier runs.
    third_update = run_update(store, [make_record()], "run-3", 3)
    third_summary = triage.build_summary([make_record()], third_update, meta("run-3"), store=store)
    assert third_summary["new_count"] == 0
    assert third_summary["repeated_count"] == 1
    assert third_summary["total_findings"] == 2


def test_issue_body_caps_new_findings_at_ten() -> None:
    store = evidence.empty_store()
    records = [make_record(route=f"/route-{index}", signature=f"boom number {index}") for index in range(15)]
    update = run_update(store, records, "run-1", 1)

    summary = triage.build_summary(records, update, meta("run-1"), store=store)
    body = triage.render_issue_body(summary)

    assert summary["new_count"] == 15
    assert body.count("| `/route-") == 10
    assert "showing 10 of 15" in body
    assert "5 more new finding(s) omitted" in body


def test_issue_body_respects_an_explicit_cap() -> None:
    store = evidence.empty_store()
    records = [make_record(route=f"/route-{index}", signature=f"boom number {index}") for index in range(4)]
    update = run_update(store, records, "run-1", 1)
    summary = triage.build_summary(records, update, meta("run-1"), store=store)

    body = triage.render_issue_body(summary, cap=2)

    assert body.count("| `/route-") == 2
    assert "2 more new finding(s) omitted" in body


def test_only_policy_skips_are_reported_as_safety_skips() -> None:
    """A driver skip is crawler mechanics, not evidence the guard refused a write."""

    store = evidence.empty_store()
    records = [make_ok(), make_skip(), make_skip("skipped: control_not_found_on_reload", "driver")]
    update = run_update(store, records, "run-1", 1)

    summary = triage.build_summary(records, update, meta("run-1"), store=store)

    assert summary["actions_skipped"] == 1
    assert summary["actions_skipped_driver"] == 1
    assert "actions skipped by the safety policy | 1" in triage.render_issue_body(summary)


def test_false_positive_rate_is_reported_as_untriaged_when_nothing_is_triaged() -> None:
    store = evidence.empty_store()
    records = [
        make_record(route="/runs", signature="boom one"),
        make_record(route="/evidence", signature="boom two"),
    ]
    update = run_update(store, records, "run-1", 1)

    summary = triage.build_summary(records, update, meta("run-1"), store=store)
    assert summary["false_positive_rate"] is None
    assert summary["triaged_findings"] == 0
    body = triage.render_issue_body(summary)
    assert "untriaged (2 findings, 0 triaged)" in body
    assert "%" not in body.split("false-positive rate")[1].split("\n")[0]


def test_false_positive_rate_reflects_a_triage_verdict() -> None:
    store = evidence.empty_store()
    records = [
        make_record(route="/runs", signature="boom one"),
        make_record(route="/evidence", signature="boom two"),
    ]
    update = run_update(store, records, "run-1", 1)
    finding = next(iter(store["findings"].values()))
    evidence.mark_finding(store, finding["fingerprint"], accepted=True)

    summary = triage.build_summary(records, update, meta("run-1"), store=store)

    assert summary["accepted_findings"] == 1
    assert summary["triaged_findings"] == 1
    assert summary["false_positive_rate"] == 1.0
    assert "100.0% (1 of 1 triaged findings accepted)" in triage.render_issue_body(summary)


def test_an_empty_store_reports_untriaged_not_a_zero_rate() -> None:
    store = evidence.empty_store()
    update = evidence.StoreUpdate(new=[], repeated=[], error_records=0)

    summary = triage.build_summary([make_ok()], update, meta("run-1"), store=store)

    assert summary["false_positive_rate"] is None
    assert "untriaged (0 findings, 0 triaged)" in triage.render_issue_body(summary)


def test_issue_body_escapes_markdown_control_characters() -> None:
    store = evidence.empty_store()
    record = make_record(signature="bad | value | <b>**bold**</b> `code` [link](x)")
    update = run_update(store, [record], "run-1", 1)
    summary = triage.build_summary([record], update, meta("run-1"), store=store)

    body = triage.render_issue_body(summary)

    assert "bad \\| value \\|" in body
    assert "<b>" not in body
    assert "&lt;b&gt;" in body
    assert "\\*\\*bold\\*\\*" in body
    assert "\\`code\\`" in body
    assert "\\[link\\](x)" in body


def test_all_clear_body_says_no_new_findings() -> None:
    store = evidence.empty_store()
    records = [make_ok()]
    update = evidence.update_store(store, records, run_id="run-1", now=datetime(2026, 12, 1, tzinfo=UTC))
    assert not update.new

    summary = triage.build_summary(records, update, meta("run-1"), store=store)
    body = triage.render_issue_body(summary)

    assert summary["has_new"] is False
    assert "_No new findings._" in body


def test_markdown_summary_reports_the_run() -> None:
    store = evidence.empty_store()
    records = [make_record()]
    update = run_update(store, records, "run-1", 1)
    summary = triage.build_summary(records, update, meta("run-1"), rejected_count=2, store=store)

    rendered = triage.render_markdown_summary(summary)

    assert "Nightly explorer run" in rendered
    assert "new findings: 1" in rendered
    assert "2 rejected" in rendered
    assert "false-positive rate: untriaged (1 findings, 0 triaged)" in rendered
