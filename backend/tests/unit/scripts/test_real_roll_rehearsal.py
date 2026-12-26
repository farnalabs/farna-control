"""Pure logic tests for the real-image kind roll rehearsal."""

from __future__ import annotations

import importlib.util
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT = _REPO_ROOT / "scripts" / "real_roll_rehearsal.py"
_SPEC = importlib.util.spec_from_file_location("real_roll_rehearsal", _SCRIPT)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError("could not load real_roll_rehearsal.py")
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["real_roll_rehearsal"] = _MODULE
_SPEC.loader.exec_module(_MODULE)


def test_resolve_release_pair_uses_previous_stable_for_head() -> None:
    pair = _MODULE.resolve_release_pair({"v0.4.8", "v0.4.9", "v0.4.10", "v0.4.10-rc1"}, "", "head")

    assert pair == ("v0.4.10", "head")


def test_resolve_release_pair_uses_stable_below_candidate() -> None:
    pair = _MODULE.resolve_release_pair({"v0.4.8", "v0.4.9", "v0.4.10", "v0.4.11-rc1"}, "", "v0.4.11-rc1")

    assert pair == ("v0.4.10", "v0.4.11-rc1")


def test_resolve_release_pair_rejects_missing_explicit_tag() -> None:
    with pytest.raises(_MODULE.RehearsalError, match="does not exist"):
        _MODULE.resolve_release_pair({"v0.4.10"}, "v0.4.9", "head")


def test_verify_migration_order_accepts_equal_timestamps() -> None:
    timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    job = {"status": {"completionTime": timestamp}}
    pod = {"metadata": {"creationTimestamp": timestamp}}

    assert _MODULE.verify_migration_order(job, pod)


def test_verify_migration_order_rejects_late_job() -> None:
    job = {"status": {"completionTime": "2026-12-20T12:00:01Z"}}
    pod = {"metadata": {"creationTimestamp": "2026-12-20T12:00:00Z"}}

    assert not _MODULE.verify_migration_order(job, pod)


def test_traffic_metrics_records_request_counts_and_interruption() -> None:
    metrics = _MODULE.TrafficMetrics()
    metrics.record(200)
    metrics.record(503)
    metrics.record(200)

    snapshot = metrics.snapshot()

    assert snapshot["requests"] == 3
    assert snapshot["status_5xx"] == 1
    assert snapshot["recovered"]
    assert snapshot["interruption_window_seconds"] >= 0


_DEFAULT_BODY = object()


def _v0410_readiness_503_body(**overrides: Any) -> dict[str, Any]:
    detail = "no live saq workers on queue(s) ['system'], live_by_queue={'runs': {'backend-1'}, 'system': set()}, probe_host=backend-1 (4 consecutive probes)"
    body: dict[str, Any] = {
        "status": "unavailable",
        "version": "0.4.10",
        "uptime_seconds": 90.0,
        "checks": {
            "database": {"status": "ok", "latency_ms": 1.0, "detail": "database reachable"},
            "saq_workers": {"status": "unavailable", "latency_ms": 4.0, "detail": detail},
        },
    }
    body.update(overrides)
    return body


def _classify(body: Any = _DEFAULT_BODY, **overrides: Any) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "method": "GET",
        "path": "/healthz/ready",
        "status": 503,
        "body": _v0410_readiness_503_body() if body is _DEFAULT_BODY else body,
        "from_version": "v0.4.10",
        "from_pod_names": {"backend-1"},
        "request_time": 10.0,
        "roll_completed_at": 20.0,
        "from_pods_gone_at": 25.0,
    }
    kwargs.update(overrides)
    return _MODULE.classify_known_from_readiness_defect(**kwargs)


def test_classifier_attributes_pre_fix_from_system_queue_readiness_503() -> None:
    result = _classify()

    assert result is not None
    assert result["ticket"] == "FAR-3507"
    assert result["path"] == "/healthz/ready"
    assert result["status"] == 503
    assert result["probe_host"] == "backend-1"
    assert "['system']" in result["detail"]
    assert "(4 consecutive probes)" in result["detail"]


@pytest.mark.parametrize("queue_name", ["system", "staging-system", "system-prod", "farna_control_system"])
def test_classifier_accepts_system_queue_name_forms(queue_name: str) -> None:
    body = _v0410_readiness_503_body()
    body["checks"]["saq_workers"]["detail"] = f"no live saq workers on queue(s) ['{queue_name}'], live_by_queue={{}}, probe_host=backend-1 (5 consecutive probes)"

    assert _classify(body=body) is not None


def test_classifier_rejects_api_path_non_get_and_non_503() -> None:
    assert _classify(path="/api/v1/pipelines") is None
    assert _classify(method="POST") is None
    assert _classify(status=500) is None


def test_classifier_rejects_wrong_readiness_body() -> None:
    assert _classify(body=None) is None
    assert _classify(body=_v0410_readiness_503_body(status="degraded")) is None
    assert _classify(body={"status": "unavailable", "version": "0.4.10"}) is None


@pytest.mark.parametrize(
    "detail",
    [
        "no live saq workers on queue(s) ['runs'], live_by_queue={}, probe_host=backend-1 (4 consecutive probes)",
        "no live saq workers on queue(s) ['runs', 'system'], live_by_queue={}, probe_host=backend-1 (4 consecutive probes)",
        "no live saq workers on queue(s) ['system'] (sibling read failed for ['runs']), live_by_queue={}, probe_host=backend-1 (4 consecutive probes)",
        "saq worker check undeterminable: read failed for queue(s) ['system']",
        "no live saq workers on queue(s) ['system'], live_by_queue={}",
        "no live saq workers on queue(s) ['system'], live_by_queue={}, probe_host=backend-1",
        "no live saq workers on queue(s) ['system'], live_by_queue={}, probe_host=backend-1 (4/5 probes)",
        "database unreachable",
    ],
    ids=[
        "runs-queue-only",
        "runs-and-system-queue",
        "sibling-read-failed",
        "undeterminable-wording",
        "missing-probe-host",
        "missing-probes-suffix",
        "degraded-probes-suffix",
        "unrelated-detail",
    ],
)
def test_classifier_rejects_non_system_queue_or_other_wording(detail: str) -> None:
    body = _v0410_readiness_503_body()
    body["checks"]["saq_workers"]["detail"] = detail

    assert _classify(body=body) is None


def test_classifier_rejects_probe_host_from_a_candidate_pod() -> None:
    assert _classify(from_pod_names={"from-backend-1", "from-backend-2"}) is None


def test_classifier_rejects_from_version_not_in_explicit_allowlist() -> None:
    assert _classify(from_version="v0.4.11") is None
    assert _classify(from_version="head-abc1234") is None
    assert _classify(from_version="v0.4.9") is None


def test_classifier_rejects_response_after_rollout_completed_or_from_pods_gone() -> None:
    assert _classify(request_time=20.0, roll_completed_at=20.0, from_pods_gone_at=25.0) is None
    assert _classify(request_time=22.0, roll_completed_at=30.0, from_pods_gone_at=22.0) is None
    assert _classify(request_time=26.0, roll_completed_at=20.0, from_pods_gone_at=25.0) is None


def test_classifier_rejects_missing_timeline_bounds() -> None:
    assert _classify(roll_completed_at=None) is None
    assert _classify(from_pods_gone_at=None) is None


def test_classifier_rejects_other_release_body_version_even_before_roll() -> None:
    candidate_body = _v0410_readiness_503_body(version="0.4.11")

    assert _classify(body=candidate_body, request_time=10.0, roll_completed_at=20.0, from_pods_gone_at=25.0) is None


def test_classifier_rejects_matching_body_from_candidate_after_roll_or_from_pods_gone() -> None:
    assert _classify(request_time=21.0, roll_completed_at=20.0, from_pods_gone_at=30.0) is None
    assert _classify(request_time=21.0, roll_completed_at=30.0, from_pods_gone_at=20.0) is None


def test_traffic_metrics_records_server_error_events_with_path_and_body() -> None:
    metrics = _MODULE.TrafficMetrics()
    body = {"status": "unavailable"}
    metrics.record(503, path="/healthz/ready", body=body, at=12.5)
    metrics.record(200, path="/api/v1/pipelines", at=12.6)

    events = metrics.server_error_events()

    assert len(events) == 1
    assert events[0]["path"] == "/healthz/ready"
    assert events[0]["status"] == 503
    assert events[0]["at"] == 12.5
    assert events[0]["body"] == body


def test_values_dict_omits_worker_readiness_probe_for_pre_worker_ready_from() -> None:
    values = _MODULE._values_dict(
        backend_repo="r/backend",
        backend_tag="v0.4.10",
        frontend_repo="r/frontend",
        frontend_tag="v0.4.10",
        password="p",
        secret_key="s" * 32,
        fernet_key="f" * 32,
        saq_password="q",
        admin_password="a",
        evidence_key_pem="k",
        worker_readiness_probe=False,
    )

    assert values["saqRunner"]["readinessProbe"] is None
    assert values["saqSystem"]["readinessProbe"] is None
    assert "v0.4.10" in _MODULE.FROM_VERSIONS_WITHOUT_WORKER_READY_ENDPOINT
    assert len(_MODULE.FROM_VERSIONS_WITHOUT_WORKER_READY_ENDPOINT) == 1

    default_values = _MODULE._values_dict(
        backend_repo="r/backend",
        backend_tag="v0.4.10",
        frontend_repo="r/frontend",
        frontend_tag="v0.4.10",
        password="p",
        secret_key="s" * 32,
        fernet_key="f" * 32,
        saq_password="q",
        admin_password="a",
        evidence_key_pem="k",
    )

    assert "readinessProbe" not in default_values["saqRunner"]
    assert "readinessProbe" not in default_values["saqSystem"]


def _rehearsal_for_classification() -> Any:
    rehearsal = object.__new__(_MODULE.Rehearsal)
    rehearsal.from_tag = "v0.4.10"
    rehearsal.from_pod_names = {"backend-1"}
    rehearsal.roll_start = 100.0
    rehearsal.roll_end = 120.0
    rehearsal.from_pods_gone_at = 125.0
    rehearsal.from_pre_events = {"http": 500, "events": 0, "error": "events failed"}
    rehearsal.metrics = _MODULE.TrafficMetrics()
    rehearsal.known_readiness_defects = []
    return rehearsal


def test_server_error_classification_partitions_known_and_unclassified() -> None:
    rehearsal = _rehearsal_for_classification()
    rehearsal.metrics.record(503, path="/healthz/ready", body=_v0410_readiness_503_body(), at=110.0)
    rehearsal.metrics.record(503, path="/api/v1/pipelines", body=_v0410_readiness_503_body(), at=111.0)
    rehearsal.metrics.record(503, path="/healthz/ready", body=_v0410_readiness_503_body(), at=121.0)
    rehearsal.metrics.record(500, path="/healthz/ready", body={"status": "error"}, at=112.0)

    known, unclassified = rehearsal._classify_server_errors()

    assert len(known) == 1
    assert known[0]["ticket"] == "FAR-3507"
    assert len(unclassified) == 3
    assert {event["path"] for event in unclassified} == {"/api/v1/pipelines", "/healthz/ready"}


def test_known_from_defects_meta_records_far3507_entry() -> None:
    rehearsal = _rehearsal_for_classification()
    rehearsal.metrics.record(503, path="/healthz/ready", body=_v0410_readiness_503_body(), at=110.0)
    known, _unclassified = rehearsal._classify_server_errors()
    rehearsal.known_readiness_defects = known

    meta = rehearsal._known_from_defects_meta()

    assert "events_endpoint_pre_roll" in meta
    entry = meta["system_queue_readiness_503"]
    assert entry["ticket"] == "FAR-3507"
    assert entry["count"] == 1
    assert "['system']" in entry["body_detail"]
    assert entry["probe_hosts"] == ["backend-1"]
    assert entry["responses"][0]["at_seconds_from_roll_start"] == 10.0
    assert entry["responses"][0]["version"] == "0.4.10"
    assert entry["responses"][0]["probe_host"] == "backend-1"


def _rehearsal_for_pod_watch() -> Any:
    rehearsal = object.__new__(_MODULE.Rehearsal)
    rehearsal.cluster = "test-cluster"
    rehearsal.from_pod_names = {"from-backend-1"}
    rehearsal.from_pods_gone_at = None
    rehearsal._from_pod_watch_error = None
    rehearsal._timeline_lock = threading.RLock()
    rehearsal._pod_watch_stop = threading.Event()
    return rehearsal


@pytest.mark.parametrize(
    ("stdout", "pods_gone"),
    [
        ('{"items": [{"metadata": {"name": "from-backend-1"}}]}', False),
        ('{"items": [{"metadata": {"name": "to-backend-1"}}]}', True),
        ("{}", True),
    ],
)
def test_poll_from_pods_once_detects_from_pods_gone(monkeypatch: pytest.MonkeyPatch, stdout: str, pods_gone: bool) -> None:
    rehearsal = _rehearsal_for_pod_watch()
    monkeypatch.setattr(_MODULE.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=stdout, stderr=""))

    assert rehearsal._poll_from_pods_once() is pods_gone
    assert rehearsal._from_pod_watch_error is None
    assert (rehearsal.from_pods_gone_at is not None) is pods_gone


def test_poll_from_pods_once_preserves_first_from_pods_gone_time(monkeypatch: pytest.MonkeyPatch) -> None:
    rehearsal = _rehearsal_for_pod_watch()
    rehearsal.from_pods_gone_at = 42.0
    monkeypatch.setattr(_MODULE.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='{"items": []}', stderr=""))

    assert rehearsal._poll_from_pods_once() is True
    assert rehearsal.from_pods_gone_at == 42.0


def test_poll_from_pods_once_records_kubectl_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    rehearsal = _rehearsal_for_pod_watch()
    rehearsal._from_pod_watch_error = "old"
    monkeypatch.setattr(_MODULE.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="forbidden"))

    assert rehearsal._poll_from_pods_once() is False
    assert rehearsal._from_pod_watch_error == "kubectl rc=1: forbidden"


def test_poll_from_pods_once_records_subprocess_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    rehearsal = _rehearsal_for_pod_watch()

    def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise _MODULE.subprocess.TimeoutExpired(cmd="kubectl", timeout=15)

    monkeypatch.setattr(_MODULE.subprocess, "run", raise_timeout)

    assert rehearsal._poll_from_pods_once() is False
    assert rehearsal._from_pod_watch_error is not None
    assert rehearsal._from_pod_watch_error.startswith("TimeoutExpired:")


def test_watch_from_pods_exits_immediately_when_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    rehearsal = _rehearsal_for_pod_watch()
    rehearsal._pod_watch_stop.set()

    def unexpected_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run should not be called")

    monkeypatch.setattr(_MODULE.subprocess, "run", unexpected_run)
    rehearsal._watch_from_pods()


def test_from_pod_timeline_reports_offsets_and_watch_error() -> None:
    rehearsal = _rehearsal_for_pod_watch()
    rehearsal.roll_start = 100.0
    rehearsal.roll_end = 120.5
    rehearsal.from_pods_gone_at = 125.25

    assert rehearsal._from_pod_timeline() == {
        "from_pod_names": ["from-backend-1"],
        "roll_completed_seconds_from_roll_start": 20.5,
        "last_from_pod_gone_seconds_from_roll_start": 25.25,
        "watch_error": None,
    }


def test_from_pod_timeline_omits_offsets_without_roll_start() -> None:
    rehearsal = _rehearsal_for_pod_watch()
    rehearsal.roll_start = 0.0
    rehearsal.roll_end = 120.5
    rehearsal.from_pods_gone_at = 125.25

    timeline = rehearsal._from_pod_timeline()

    assert timeline["roll_completed_seconds_from_roll_start"] is None
    assert timeline["last_from_pod_gone_seconds_from_roll_start"] is None
