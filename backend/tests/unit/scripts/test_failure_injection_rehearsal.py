"""Unit tests for the kind failure-injection rehearsal pure logic (FAR-3140).

No cluster, no Docker, no clock: request-log parsing, redaction, verdict
classification against the documented boundary, matrix/report rendering.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from failure_injection_lib import (  # noqa: E402
    CASE_IDS,
    CASE_TITLES,
    CONTRACT_BOUNDARY,
    REQUIRED_INFRASTRUCTURE,
    VERDICT_DEFECT,
    VERDICT_INSIDE,
    VERDICT_OUTSIDE,
    CaseResult,
    Evidence,
    RequestMeasurement,
    derive_stub_executions,
    evaluate_case,
    observed_rpo,
    parse_case_selection,
    parse_request_log,
    parse_worker_stats_zrange,
    redact,
    render_matrix_table,
    render_report,
    summarise_redis_timeline,
)
from failure_injection_rehearsal import Rehearsal, parse_args  # noqa: E402


def _clean_work() -> dict[str, int]:
    return {"lost_committed": 0, "duplicated_completed": 0, "stranded": 0}


def _clean_requests() -> dict[str, int]:
    return {"http_5xx": 0, "connection_errors": 0, "ready_5xx": 0, "ready_connection_errors": 0}


def _inside_case(case_id: str) -> dict:
    """A minimal clean fact set for an inside-contract case."""
    if case_id == "backend-pod-kill":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "recovered_within_window": True,
            "pdb_present": True,
            "pdb_permits_disruption": True,
            "seeded_state_intact": True,
        }
    if case_id == "worker-graceful-stop":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "handback_observed": True,
            "handback_seconds": 31.0,
            "recovered_within_window": True,
            "seeded_state_intact": True,
            "run_final_status": "complete",
            "interrupted_executions": 1,
            "completed_executions": 1,
        }
    if case_id == "worker-hard-kill":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "recovered_within_window": True,
            "seeded_state_intact": True,
            "recovery_seconds": 640.0,
            "recovery_bound_seconds": 900.0,
            "run_final_status": "complete",
            "run_error_code": None,
            "completed_executions": 1,
        }
    if case_id == "node-drain":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "drain_completed": True,
            "pdb_present": True,
            "pdb_permits_disruption": True,
            "workloads_recovered": True,
            "node_uncordoned": True,
            "seeded_state_intact": True,
        }
    if case_id == "postgres-restart":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "recovered_within_window": True,
            "seeded_state_intact": True,
            "failover_exercised": False,
        }
    if case_id == "redis-restart":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "recovered_within_window": True,
            "seeded_state_intact": True,
            "post_recovery_run_completed_once": True,
            "failover_exercised": False,
        }
    if case_id == "migration-db-failure":
        return {
            "work": _clean_work(),
            "requests": _clean_requests(),
            "migration_job_failed": True,
            "postgres_kill_issued": True,
            "schema_revision_stable_at_k": True,
            "partial_objects_absent": True,
            "old_release_serving_during_failure": True,
            "fix_forward_succeeded": True,
            "seeded_state_intact": True,
            "chart_snapshot_present": True,
        }
    raise AssertionError(f"unhandled case {case_id}")


def test_all_required_cases_are_declared_with_infrastructure_and_title() -> None:
    for case_id in CASE_IDS:
        assert case_id in CASE_TITLES
        assert CASE_TITLES[case_id].strip()
        assert case_id in REQUIRED_INFRASTRUCTURE
        assert REQUIRED_INFRASTRUCTURE[case_id].strip()
    assert set(CASE_IDS) == {
        "backend-pod-kill",
        "worker-graceful-stop",
        "worker-hard-kill",
        "node-drain",
        "postgres-restart",
        "redis-restart",
        "migration-db-failure",
    }


def test_contract_boundary_defines_inside_outside_and_defect() -> None:
    assert "Inside the documented contract:" in CONTRACT_BOUNDARY
    assert "Outside the documented contract" in CONTRACT_BOUNDARY
    assert "A defect is any observation" in CONTRACT_BOUNDARY
    assert "single-instance Postgres restart is not a failover" in CONTRACT_BOUNDARY
    assert "90s shutdown ceiling" in CONTRACT_BOUNDARY
    assert "FAR-2675" in CONTRACT_BOUNDARY
    assert "pre-upgrade snapshot" in CONTRACT_BOUNDARY
    assert "replacement saq-runner pod is Ready only once its own heartbeat" in CONTRACT_BOUNDARY
    assert "zero readiness 503/timeouts" in CONTRACT_BOUNDARY
    assert "API contract index" in CONTRACT_BOUNDARY


def test_parse_args_defaults_to_all_cases_and_accepts_a_filter(tmp_path: Path) -> None:
    default = parse_args(["--evidence-dir", str(tmp_path)])
    assert not default.cases
    filtered = parse_args(["--evidence-dir", str(tmp_path), "--cases", "node-drain"])
    assert filtered.cases == "node-drain"


def test_parse_args_rejects_an_unknown_case_selection(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--evidence-dir", str(tmp_path), "--cases", "node-drain,not-a-case"])
    assert excinfo.value.code == 2
    assert "unknown case id" in capsys.readouterr().err


def _snapshot(t: float, *, pods: list[dict], endpoints: list[str] | None = None) -> str:
    return json.dumps(
        {
            "t": t,
            "pods": pods,
            "endpoints": {"addresses": endpoints or [], "not_ready": []},
            "endpoint_slices": [],
        }
    )


def test_timeline_summary_reports_deletion_endpoint_and_replacement_times(tmp_path: Path) -> None:
    args = parse_args(["--evidence-dir", str(tmp_path)])
    rehearsal = Rehearsal(args)
    path = tmp_path / "timeline.jsonl"
    initial = {
        "name": "backend-old",
        "component": "backend",
        "node": "worker",
        "ip": "10.0.1.1",
        "ready": "True",
        "deletion_timestamp": None,
        "containers": [{"state": {"running": {}}}],
    }
    deleted = {
        **initial,
        "ready": "True",
        "deletion_timestamp": "2026-12-22T12:00:10Z",
    }
    replacement = {
        "name": "backend-new",
        "component": "backend",
        "node": "control-plane",
        "ip": "10.0.0.2",
        "ready": "True",
        "deletion_timestamp": None,
        "containers": [{"state": {"running": {}}}],
    }
    from datetime import UTC, datetime

    base = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC).timestamp()
    lines = [
        _snapshot(base, pods=[initial], endpoints=["10.0.1.1"]),
        _snapshot(base + 1.0, pods=[deleted], endpoints=[]),
        _snapshot(base + 12.0, pods=[], endpoints=[]),
        _snapshot(base + 50.0, pods=[replacement], endpoints=["10.0.0.2"]),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    summary = rehearsal.timeline_summary({"path": path}, base, target_pod="backend-old", target_node="worker")
    hits = summary["first_observed_seconds"]
    assert summary["available"] is True
    assert summary["snapshots"] == 4
    assert hits["pod_deletion_observed_seconds"] == 1.0
    assert hits["pod_deletion_deadline_seconds"] == 10.0
    assert hits["target_ip_removed_from_ready_endpoints_seconds"] == 1.0
    assert hits["pod_gone_observed_seconds"] == 12.0
    assert hits["replacement_backend_ready_seconds"] == 50.0


def test_timeline_summary_is_unavailable_without_file(tmp_path: Path) -> None:
    args = parse_args(["--evidence-dir", str(tmp_path)])
    rehearsal = Rehearsal(args)
    summary = rehearsal.timeline_summary({"path": tmp_path / "missing.jsonl"}, 1.0, target_pod="p")
    assert summary == {"available": False}


def test_client_diagnostics_splits_error_slow_and_body_lines(tmp_path: Path) -> None:
    rehearsal = Rehearsal(parse_args(["--evidence-dir", str(tmp_path)]))
    rehearsal.client_logs["worker-graceful"] = "\n".join(
        [
            "REQ 100.0 200 200",
            "ERR 101.0 http://x/api/v1/deployment phase=response elapsed=5.000 TimeoutError: timed out",
            "SLOW 102.0 http://x/healthz/ready 200 1.079",
            'BODY 103.0 http://x/healthz/ready 503 {"status":"unavailable"}',
        ]
    )
    diagnostics = rehearsal.client_diagnostics("worker-graceful")
    assert diagnostics["error_lines"] == ["ERR 101.0 http://x/api/v1/deployment phase=response elapsed=5.000 TimeoutError: timed out"]
    assert diagnostics["slow_lines"] == ["SLOW 102.0 http://x/healthz/ready 200 1.079"]
    assert diagnostics["body_lines"] == ['BODY 103.0 http://x/healthz/ready 503 {"status":"unavailable"}']
    assert not rehearsal.client_diagnostics("missing")["error_lines"]


def test_worker_graceful_case_reads_diagnostics_from_the_client_log_it_wrote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the case must pass the same client-log key finish_client used."""
    import failure_injection_rehearsal as rehearsal_mod

    monkeypatch.setattr(rehearsal_mod.time, "sleep", lambda _seconds: None)
    rehearsal = Rehearsal(parse_args(["--evidence-dir", str(tmp_path)]))
    rehearsal.pipeline_runs["graceful"] = "pipeline-1"
    baseline = "START /slow/graceful 1.0\nDONE /slow/graceful 2.0"
    combined = "\n".join(
        [
            baseline,
            "START /slow/graceful 100.0",
            "DONE /slow/graceful 4000000000.0",
            "START /slow/graceful 4000000000.0",
            "DONE /slow/graceful 4100000000.0",
        ]
    )
    error_line = "ERR 101.0 http://x/api/v1/deployment phase=response elapsed=5.0 TimeoutError: timed out"
    rehearsal.slow_stub_logs = MagicMock(side_effect=[baseline, combined])
    rehearsal._runs_worker_pod = MagicMock(return_value="worker-pod")
    rehearsal.start_timeline_sampler = MagicMock(return_value={"path": tmp_path / "timeline.jsonl"})
    rehearsal.stop_timeline_sampler = MagicMock()
    rehearsal.timeline_summary = MagicMock(return_value={"available": True})
    rehearsal.start_client = MagicMock(return_value="client-pod")
    rehearsal.trigger_run = MagicMock(return_value="run-1")
    rehearsal.wait_run_status = MagicMock()
    rehearsal.wait_inflight_start = MagicMock()
    rehearsal.kube = MagicMock()
    rehearsal._poll_run_until_terminal = MagicMock(return_value=({"status": "complete", "error_code": None, "error_detail": ""}, [], 31.0))
    rehearsal.wait_for = MagicMock()
    rehearsal.seeded_state_intact = MagicMock(return_value=(True, "seeded pipeline and completed run intact"))

    def _finish_client(name: str, _pod: str, *, wait_timeout: float) -> RequestMeasurement:
        rehearsal.client_logs[name] = f"REQ 100.0 200 200\n{error_line}"
        return RequestMeasurement()

    rehearsal.finish_client = _finish_client  # type: ignore[method-assign]

    result = rehearsal.case_worker_graceful_stop()

    assert result.extra["client_diagnostics"]["error_lines"] == [error_line]


def test_parse_request_log_extracts_samples_and_derived_timings() -> None:
    text = "\n".join(
        [
            "REQ 100.000 200 200",
            "REQ 101.500 0 503",
            "REQ 103.000 503 503",
            "REQ 105.250 200 200",
            "REQ 106.000 200 503",
            "SUMMARY done",
        ]
    )
    measurement = parse_request_log(text)
    assert len(measurement.samples) == 5
    summary = measurement.summary(after=101.0)
    assert summary["total"] == 4
    assert summary["ok"] == 2
    assert summary["http_5xx"] == 1
    assert summary["connection_errors"] == 1
    assert summary["statuses"]["503"] == 1
    timings = measurement.timings_after(100.0)
    assert timings["first_success_seconds"] == 0.0
    assert timings["first_success_after_last_failure_seconds"] == 5.25
    assert timings["last_failure_seconds"] == 3.0
    assert timings["last_error_seconds"] == 6.0


def test_parse_request_log_rejects_malformed_lines() -> None:
    with pytest.raises(ValueError, match="malformed"):
        parse_request_log("REQ 100.0 200")
    with pytest.raises(ValueError, match="malformed"):
        parse_request_log("REQ not-a-time 200 200")


def test_parse_case_selection_defaults_to_all_in_declared_order() -> None:
    assert parse_case_selection("") == CASE_IDS
    assert parse_case_selection("  ") == CASE_IDS


def test_parse_case_selection_orders_a_subset_by_case_ids() -> None:
    assert parse_case_selection("redis-restart, backend-pod-kill") == ("backend-pod-kill", "redis-restart")


def test_parse_case_selection_rejects_unknown_and_empty_selections() -> None:
    with pytest.raises(ValueError, match="unknown case id"):
        parse_case_selection("redis-restart,not-a-case")
    with pytest.raises(ValueError, match="no case id"):
        parse_case_selection(",,")


def test_parse_worker_stats_zrange_counts_only_future_ms_scores() -> None:
    raw = "saq:runs:stats:live\n1700000005000\nsaq:runs:stats:expired\n1699999999000\n"
    queue, live = parse_worker_stats_zrange("saq:runs:stats", raw, 1_700_000_000_000)
    assert queue == "runs"
    assert live == 1


def test_parse_worker_stats_zrange_rejects_malformed_input() -> None:
    with pytest.raises(ValueError, match="unexpected SAQ stats key"):
        parse_worker_stats_zrange("other:key", "", 1)
    with pytest.raises(ValueError, match="alternate"):
        parse_worker_stats_zrange("saq:runs:stats", "member-only", 1)
    with pytest.raises(ValueError, match="non-numeric"):
        parse_worker_stats_zrange("saq:runs:stats", "member\nnot-a-score\n", 1)


def _redis_timeline_sample(
    at: float,
    *,
    redis_up: bool,
    ready_endpoints: list[str],
    workers: dict[str, int],
    http: int,
    degraded: list[str],
    unavailable: list[str],
) -> dict:
    return {
        "at": at,
        "redis_up": redis_up,
        "ready_endpoints": ready_endpoints,
        "workers_by_queue": workers,
        "replicas": {
            "pod-a": {"http": http, "degraded": degraded, "unavailable": unavailable},
            "pod-b": {"http": http, "degraded": degraded, "unavailable": unavailable},
        },
    }


def test_summarise_redis_timeline_localises_flaps_against_the_injection() -> None:
    samples = [
        _redis_timeline_sample(99.5, redis_up=True, ready_endpoints=["a", "b"], workers={"runs": 2}, http=200, degraded=[], unavailable=[]),
        _redis_timeline_sample(100.5, redis_up=False, ready_endpoints=["a", "b"], workers={}, http=200, degraded=["redis", "saq_workers"], unavailable=[]),
        _redis_timeline_sample(101.5, redis_up=False, ready_endpoints=[], workers={}, http=503, degraded=["redis"], unavailable=["saq_workers"]),
        _redis_timeline_sample(102.5, redis_up=True, ready_endpoints=[], workers={"runs": 0}, http=503, degraded=["redis"], unavailable=["saq_workers", "dispatcher_reconcile"]),
        _redis_timeline_sample(104.5, redis_up=True, ready_endpoints=["a", "b"], workers={"runs": 1}, http=200, degraded=["saq_workers"], unavailable=[]),
    ]
    summary = summarise_redis_timeline(samples, injection_epoch=100.0)
    assert summary["sample_count"] == 5
    assert summary["skipped_samples"] == 0
    assert summary["first_redis_up_seconds"] == 2.5
    assert summary["redis_down_last_seconds"] == 1.5
    assert summary["min_ready_endpoints"] == 0
    assert summary["max_ready_endpoints"] == 2
    assert summary["endpoints_zero_first_seconds"] == 1.5
    assert summary["endpoints_zero_last_seconds"] == 2.5
    assert summary["readiness_200_samples"] == 4
    assert summary["readiness_503_samples"] == 4
    assert summary["unavailable_checks"]["saq_workers"] == {"first_seconds": 1.5, "last_seconds": 2.5, "samples": 4}
    assert summary["degraded_checks"]["saq_workers"]["last_seconds"] == 4.5
    assert summary["workers_lost_first_seconds"] == 0.5
    assert summary["workers_restored_seconds"] == 4.5


def test_summarise_redis_timeline_skips_failed_probes_instead_of_zeroing() -> None:
    samples: list[dict] = [
        {"at": 100.5, "redis_up": None, "ready_endpoints": None, "workers_by_queue": None, "replicas": {"pod-a": None}},
        {"at": 101.5, "error": "TimeoutExpired: kubectl"},
        {"at": 102.5, "redis_up": True, "ready_endpoints": ["a", "b"], "workers_by_queue": {"runs": 1}, "replicas": None},
        _redis_timeline_sample(103.5, redis_up=True, ready_endpoints=["a", "b"], workers={"runs": 1}, http=200, degraded=[], unavailable=[]),
    ]
    summary = summarise_redis_timeline(samples, injection_epoch=100.0)
    assert summary["skipped_samples"] == 1
    assert summary["min_ready_endpoints"] == 2
    assert summary["max_ready_endpoints"] == 2
    assert summary["endpoints_zero_first_seconds"] is None
    assert summary["redis_down_last_seconds"] is None
    assert summary["workers_lost_first_seconds"] is None
    assert summary["readiness_200_samples"] == 2
    assert summary["readiness_503_samples"] == 0


def test_summarise_redis_timeline_ignores_pre_injection_endpoint_counts() -> None:
    samples = [
        {"at": 99.5, "redis_up": True, "ready_endpoints": [], "workers_by_queue": {"runs": 1}, "replicas": {}},
        _redis_timeline_sample(101.5, redis_up=True, ready_endpoints=["a", "b"], workers={"runs": 1}, http=200, degraded=[], unavailable=[]),
    ]
    summary = summarise_redis_timeline(samples, injection_epoch=100.0)
    assert summary["min_ready_endpoints"] == 2
    assert summary["max_ready_endpoints"] == 2
    assert summary["endpoints_zero_first_seconds"] is None


def test_derive_stub_executions_subtracts_baselines_and_counts_events() -> None:
    logs = "\n".join(
        [
            "START /slow/graceful 99.000",
            "DONE /slow/graceful 99.500",
            "START /slow/graceful 100.000",
            "ABORT /slow/graceful 145.000",
            "START /slow/graceful 191.000",
            "DONE /slow/graceful 236.000",
            "START /slow/sigkill 300.000",
            "DONE /slow/sigkill 345.000",
        ]
    )
    counts = derive_stub_executions(
        logs,
        "graceful",
        baseline_start=1,
        baseline_done=1,
        baseline_abort=0,
        injection_epoch=101.0,
    )
    assert (counts.started, counts.done, counts.aborted, counts.completed, counts.interrupted) == (2, 1, 1, 1, 1)


def test_derive_stub_executions_rejects_counts_below_baseline() -> None:
    with pytest.raises(ValueError, match="regressed against baseline"):
        derive_stub_executions(
            "START /slow/sigkill 1.0",
            "sigkill",
            baseline_start=2,
            baseline_done=0,
            baseline_abort=0,
            injection_epoch=0.0,
        )


def test_documented_graceful_two_start_two_done_zero_abort_is_inside_contract() -> None:
    logs = "\n".join(
        [
            "START /slow/graceful 100.000",
            "DONE /slow/graceful 145.000",
            "START /slow/graceful 191.000",
            "DONE /slow/graceful 236.000",
        ]
    )
    counts = derive_stub_executions(
        logs,
        "graceful",
        baseline_start=0,
        baseline_done=0,
        baseline_abort=0,
        injection_epoch=101.0,
    )
    assert (counts.started, counts.done, counts.aborted) == (2, 2, 0)
    assert (counts.completed, counts.interrupted) == (1, 1)
    facts = _inside_case("worker-graceful-stop")
    facts["interrupted_executions"] = counts.interrupted
    facts["completed_executions"] = counts.completed
    facts["work"] = {"lost_committed": 0, "duplicated_completed": max(0, counts.completed - 1), "stranded": 0}
    verdict = evaluate_case("worker-graceful-stop", facts)
    assert verdict.verdict == VERDICT_INSIDE
    assert not verdict.defects


def test_documented_hard_kill_one_start_one_done_reports_zero_completed() -> None:
    logs = "\n".join(
        [
            "START /slow/sigkill 100.000",
            "DONE /slow/sigkill 145.000",
        ]
    )
    counts = derive_stub_executions(
        logs,
        "sigkill",
        baseline_start=0,
        baseline_done=0,
        baseline_abort=0,
        injection_epoch=101.0,
    )
    assert (counts.started, counts.done, counts.aborted) == (1, 1, 0)
    assert (counts.completed, counts.interrupted) == (0, 1)
    facts = _inside_case("worker-hard-kill")
    facts["completed_executions"] = counts.completed
    facts["work"] = {"lost_committed": 0, "duplicated_completed": max(0, counts.completed - 1), "stranded": 0}
    verdict = evaluate_case("worker-hard-kill", facts)
    assert verdict.verdict == VERDICT_OUTSIDE
    assert not verdict.defects


def test_duplicate_completion_derived_from_stub_events_is_a_defect() -> None:
    logs = "\n".join(
        [
            "START /slow/graceful 100.000",
            "DONE /slow/graceful 145.000",
            "START /slow/graceful 191.000",
            "DONE /slow/graceful 236.000",
            "START /slow/graceful 237.000",
            "DONE /slow/graceful 282.000",
        ]
    )
    counts = derive_stub_executions(
        logs,
        "graceful",
        baseline_start=0,
        baseline_done=0,
        baseline_abort=0,
        injection_epoch=101.0,
    )
    assert counts.completed == 2
    facts = _inside_case("worker-graceful-stop")
    facts["completed_executions"] = counts.completed
    facts["work"] = {"lost_committed": 0, "duplicated_completed": max(0, counts.completed - 1), "stranded": 0}
    verdict = evaluate_case("worker-graceful-stop", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("completed 2 time(s)" in item for item in verdict.defects)
    assert any("duplicated" in item for item in verdict.defects)


def test_observed_rpo_reflects_seeded_state_fact() -> None:
    assert observed_rpo(True, "committed rows") == "0 committed rows lost"
    intact_with_detail = observed_rpo(True, "committed rows", "schema stayed at K")
    assert intact_with_detail == "0 committed rows lost; schema stayed at K"
    lost = observed_rpo(False, "committed rows")
    assert "NOT intact" in lost
    assert "0 committed rows lost" not in lost


def test_redact_replaces_longest_secret_first() -> None:
    secrets = {"secret", "secret-extended"}
    assert redact("token secret-extended and secret", secrets) == "token [REDACTED] and [REDACTED]"
    assert redact("nothing here", secrets) == "nothing here"


def test_evidence_redacts_transcript_and_scrubs_after_new_secret(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path, secrets={"alpha-secret"})
    evidence.record("cmd", ["tool", "--token", "alpha-secret"], 0, "out alpha-secret", "", outcome="ok")
    evidence.add_secret("late-secret")
    evidence.record("cmd2", ["tool", "late-secret"], 0, "out late-secret", "", outcome="ok")
    transcript = (tmp_path / "commands.jsonl").read_text(encoding="utf-8")
    assert "alpha-secret" not in transcript
    assert "late-secret" not in transcript
    assert "[REDACTED]" in transcript
    assert "late-secret" not in (tmp_path / "0001-cmd.stdout").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("case_id", "expected_verdict"),
    [
        ("backend-pod-kill", VERDICT_INSIDE),
        ("worker-graceful-stop", VERDICT_INSIDE),
        ("worker-hard-kill", VERDICT_OUTSIDE),
        ("node-drain", VERDICT_INSIDE),
        ("postgres-restart", VERDICT_OUTSIDE),
        ("redis-restart", VERDICT_OUTSIDE),
        ("migration-db-failure", VERDICT_INSIDE),
    ],
)
def test_clean_facts_produce_expected_verdict(case_id: str, expected_verdict: str) -> None:
    verdict = evaluate_case(case_id, _inside_case(case_id))
    assert verdict.verdict == expected_verdict
    assert not verdict.defects


def test_non_inside_verdicts_are_findings_and_defects_are_not() -> None:
    outside = evaluate_case("postgres-restart", _inside_case("postgres-restart"))
    assert outside.is_finding
    assert not outside.defects
    defects = _inside_case("postgres-restart")
    defects["seeded_state_intact"] = False
    defect = evaluate_case("postgres-restart", defects)
    assert defect.verdict == VERDICT_DEFECT
    assert defect.is_finding
    assert defect.defects


def test_missing_observation_raises_instead_of_defaulting_to_pass() -> None:
    facts = _inside_case("backend-pod-kill")
    del facts["pdb_present"]
    with pytest.raises(ValueError, match="missing required observation"):
        evaluate_case("backend-pod-kill", facts)


def test_lost_or_duplicated_committed_work_is_always_a_defect() -> None:
    for case_id in CASE_IDS:
        facts = _inside_case(case_id)
        facts["work"] = {"lost_committed": 1, "duplicated_completed": 0, "stranded": 0}
        verdict = evaluate_case(case_id, facts)
        assert verdict.verdict == VERDICT_DEFECT
        assert any("lost" in item for item in verdict.defects)
        facts["work"] = {"lost_committed": 0, "duplicated_completed": 2, "stranded": 0}
        verdict = evaluate_case(case_id, facts)
        assert verdict.verdict == VERDICT_DEFECT
        assert any("duplicated" in item for item in verdict.defects)


def test_backend_pod_kill_5xx_is_a_defect_but_connection_reset_is_not() -> None:
    facts = _inside_case("backend-pod-kill")
    facts["requests"] = {"http_5xx": 1, "connection_errors": 0}
    assert evaluate_case("backend-pod-kill", facts).verdict == VERDICT_DEFECT
    facts["requests"] = {"http_5xx": 0, "connection_errors": 4}
    assert evaluate_case("backend-pod-kill", facts).verdict == VERDICT_INSIDE


def test_graceful_stop_requires_handback_within_window_and_one_completion() -> None:
    facts = _inside_case("worker-graceful-stop")
    facts["handback_observed"] = False
    assert evaluate_case("worker-graceful-stop", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-graceful-stop")
    facts["handback_seconds"] = 90.0
    assert evaluate_case("worker-graceful-stop", facts).verdict == VERDICT_INSIDE
    facts = _inside_case("worker-graceful-stop")
    facts["handback_seconds"] = 91.0
    assert evaluate_case("worker-graceful-stop", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-graceful-stop")
    facts["completed_executions"] = 2
    assert evaluate_case("worker-graceful-stop", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-graceful-stop")
    facts["run_final_status"] = "failed"
    assert evaluate_case("worker-graceful-stop", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-graceful-stop")
    facts["requests"] = {"http_5xx": 0, "connection_errors": 0, "ready_5xx": 56, "ready_connection_errors": 0}
    verdict = evaluate_case("worker-graceful-stop", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("5xx" in item for item in verdict.defects)
    facts = _inside_case("worker-graceful-stop")
    facts["requests"] = {"http_5xx": 0, "connection_errors": 0, "ready_5xx": 0, "ready_connection_errors": 1}
    verdict = evaluate_case("worker-graceful-stop", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("readiness probe saw" in item for item in verdict.defects)


def test_hard_kill_stuck_or_misattributed_is_a_defect() -> None:
    facts = _inside_case("worker-hard-kill")
    facts["recovered_within_window"] = False
    assert evaluate_case("worker-hard-kill", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-hard-kill")
    facts["recovery_seconds"] = 901.0
    assert evaluate_case("worker-hard-kill", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-hard-kill")
    facts["run_final_status"] = "failed"
    facts["run_error_code"] = "harness.dispatch_failed"
    assert evaluate_case("worker-hard-kill", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("worker-hard-kill")
    facts["completed_executions"] = 2
    assert evaluate_case("worker-hard-kill", facts).verdict == VERDICT_DEFECT


def test_node_drain_blocked_or_erroring_is_a_defect() -> None:
    facts = _inside_case("node-drain")
    facts["drain_completed"] = False
    assert evaluate_case("node-drain", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("node-drain")
    facts["requests"] = {"http_5xx": 0, "connection_errors": 2, "ready_5xx": 0, "ready_connection_errors": 0}
    assert evaluate_case("node-drain", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("node-drain")
    facts["requests"] = {"http_5xx": 3, "connection_errors": 0, "ready_5xx": 0, "ready_connection_errors": 0}
    assert evaluate_case("node-drain", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("node-drain")
    facts["requests"] = {"http_5xx": 0, "connection_errors": 0, "ready_5xx": 1, "ready_connection_errors": 0}
    verdict = evaluate_case("node-drain", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("5xx" in item for item in verdict.defects)
    facts = _inside_case("node-drain")
    facts["requests"] = {"http_5xx": 0, "connection_errors": 0, "ready_5xx": 0, "ready_connection_errors": 1}
    verdict = evaluate_case("node-drain", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("readiness probe saw" in item for item in verdict.defects)


def test_single_instance_dependency_cases_must_not_claim_failover() -> None:
    facts = _inside_case("postgres-restart")
    facts["failover_exercised"] = True
    with pytest.raises(ValueError, match="not claim a failover"):
        evaluate_case("postgres-restart", facts)
    facts = _inside_case("redis-restart")
    facts["failover_exercised"] = True
    with pytest.raises(ValueError, match="not claim a failover"):
        evaluate_case("redis-restart", facts)


def test_redis_restart_requires_post_recovery_run_once() -> None:
    facts = _inside_case("redis-restart")
    facts["post_recovery_run_completed_once"] = False
    assert evaluate_case("redis-restart", facts).verdict == VERDICT_DEFECT


def test_migration_failure_requires_k_preserved_absence_of_partial_and_fix_forward() -> None:
    facts = _inside_case("migration-db-failure")
    facts["schema_revision_stable_at_k"] = False
    assert evaluate_case("migration-db-failure", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("migration-db-failure")
    facts["partial_objects_absent"] = False
    assert evaluate_case("migration-db-failure", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("migration-db-failure")
    facts["fix_forward_succeeded"] = False
    assert evaluate_case("migration-db-failure", facts).verdict == VERDICT_DEFECT
    facts = _inside_case("migration-db-failure")
    facts["chart_snapshot_present"] = False
    assert evaluate_case("migration-db-failure", facts).verdict == VERDICT_DEFECT


def test_migration_failure_requires_the_outage_was_actually_injected() -> None:
    facts = _inside_case("migration-db-failure")
    facts["migration_job_failed"] = False
    verdict = evaluate_case("migration-db-failure", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("never failed" in item for item in verdict.defects)
    facts = _inside_case("migration-db-failure")
    facts["postgres_kill_issued"] = False
    verdict = evaluate_case("migration-db-failure", facts)
    assert verdict.verdict == VERDICT_DEFECT
    assert any("no Postgres kill was issued" in item for item in verdict.defects)


def _result(case_id: str) -> CaseResult:
    facts = _inside_case(case_id)
    verdict = evaluate_case(case_id, facts)
    return CaseResult(
        case_id=case_id,
        title=CASE_TITLES[case_id],
        injection="injected precisely",
        facts=facts,
        verdict=verdict,
        elapsed_seconds=1.5,
        rto_seconds=0.25,
        rpo="0 committed items lost",
        required_infrastructure=REQUIRED_INFRASTRUCTURE[case_id],
        errors={"http_5xx": 0, "connection_errors": 0},
        work={"lost_committed": 0, "duplicated_completed": 0},
        timings={"first_success_seconds": 0.1, "steady_healthy_seconds": 2.0},
    )


def test_render_matrix_table_has_expected_columns_and_rows() -> None:
    cases = [_result("backend-pod-kill"), _result("postgres-restart")]
    table = render_matrix_table(cases)
    assert "| Case | Verdict |" in table
    assert "| backend-pod-kill | INSIDE-CONTRACT |" in table
    assert "| postgres-restart | OUTSIDE-CONTRACT |" in table
    assert "Lost | Duplicated | RTO | RPO |" in table


def test_render_report_includes_boundary_findings_and_case_details() -> None:
    cases = [_result("backend-pod-kill").to_dict(), _result("worker-hard-kill").to_dict()]
    matrix = {
        "generated_at": "2026-12-19T00:00:00+00:00",
        "host": "test-host",
        "cluster": "fi-test",
        "teardown": "deleted",
        "chart": "deploy/helm/farna-control",
        "images": {"release_tag": "v0.4.10"},
        "namespace": "farna-fi",
        "completed": True,
        "exit_code": 0,
        "total_elapsed_seconds": 12.5,
        "findings": ["worker-hard-kill"],
        "contract_boundary": CONTRACT_BOUNDARY,
        "cases": cases,
        "phases": [{"phase": "cluster-create", "elapsed_seconds": 1.0}],
    }
    report = render_report(matrix)
    assert "CASE backend-pod-kill" in report
    assert "CASE worker-hard-kill" in report
    assert "verdict: OUTSIDE-CONTRACT" in report
    assert "findings (outside contract or defect): worker-hard-kill" in report
    assert "Contract boundary" in report
    assert "A defect is any observation" in report
    assert "injected precisely" in report


def test_case_result_dict_is_json_serializable() -> None:
    payload = _result("node-drain").to_dict()
    text = json.dumps(payload, sort_keys=True)
    assert "node-drain" in text
    assert payload["verdict"] == VERDICT_INSIDE
    assert payload["inside_contract"] is True


def test_documented_kind_entrypoint_delegates_to_scripts_harness() -> None:
    entrypoint = REPO_ROOT / "deploy" / "kind" / "failure_injection_rehearsal.py"
    proc = subprocess.run(  # noqa: S603 - fixed argv: interpreter + repo entrypoint, no shell
        [sys.executable, str(entrypoint), "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout.lower()
