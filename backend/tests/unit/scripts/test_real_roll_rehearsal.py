"""Pure logic tests for the real-image kind roll rehearsal."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT = _REPO_ROOT / "deploy" / "kind" / "real_roll_rehearsal.py"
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
