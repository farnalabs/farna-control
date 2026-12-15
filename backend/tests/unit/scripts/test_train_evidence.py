"""Unit tests for scripts/train_evidence.py.

Covers the structured/sanitised evidence contract, the retry classification
(never retry an assertion into green), the exact-input fingerprint + bounded
revalidation guard and the conservative attribution rule.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import train_evidence as te

PYTEST_JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" tests="3" failures="1" errors="1" skipped="1" time="2.5">
    <testcase classname="tests.unit.test_a" name="test_ok" file="tests/unit/test_a.py" line="1" time="0.125" />
    <testcase classname="tests.unit.test_a" name="test_bad" file="tests/unit/test_a.py" line="9" time="1.5">
      <failure message="secret-token-xyz">Traceback with /home/runner/work/x/backend/src/secret.py</failure>
    </testcase>
    <testcase classname="tests.unit.test_b" name="test_err" file="tests/unit/test_b.py" line="4" time="0.001">
      <error message="boom">stderr text</error>
    </testcase>
    <testcase classname="tests.unit.test_c" name="test_skip" file="tests/unit/test_c.py" line="2" time="0">
      <skipped message="reason" />
    </testcase>
  </testsuite>
</testsuites>
"""


def test_collect_junit_contract_and_sanitisation(tmp_path: Path) -> None:
    """Only file/seconds/outcome survive; messages and runner paths are dropped."""
    report = tmp_path / "unit.xml"
    report.write_text(PYTEST_JUNIT, encoding="utf-8")
    payload = te.collect_reports([report], "backend", "python", "backend-unit-shard-1")
    assert payload["schema_version"] == 1
    assert payload["shard"] == "backend-unit-shard-1"
    assert payload["suite"] == "python"
    assert not payload["parse_errors"]
    tests = payload["tests"]
    assert len(tests) == 4
    for entry in tests:
        assert set(entry) == {"file", "seconds", "outcome"}
        assert entry["file"].startswith("backend/tests/unit/")
        assert isinstance(entry["seconds"], float)
        assert entry["outcome"] in te.OUTCOMES
    wire = json.dumps(payload)
    assert "secret-token-xyz" not in wire
    assert "/home/runner" not in wire
    assert "Traceback" not in wire
    outcomes = sorted(entry["outcome"] for entry in tests)
    assert outcomes == ["error", "failed", "passed", "skipped"]
    assert payload["summarised"]["failing_files"] == ["backend/tests/unit/test_a.py", "backend/tests/unit/test_b.py"]


def test_collect_junit_without_file_attr_uses_classname(tmp_path: Path) -> None:
    """Older pytest XML without a ``file`` attribute still maps to a repo path."""
    xml = '<testsuite tests="1"><testcase classname="tests.unit.api.test_x.TestClass" name="test_y" time="0.25" /></testsuite>'
    (tmp_path / "old.xml").write_text(xml, encoding="utf-8")
    payload = te.collect_reports([tmp_path / "old.xml"], "backend", "python", "s")
    assert payload["tests"] == [{"file": "backend/tests/unit/api/test_x.py", "seconds": 0.25, "outcome": "passed"}]


VITEST_JSON: dict[str, Any] = {
    "testResults": [
        {
            "name": "/home/runner/work/r/r/frontend/src/__tests__/Badge.spec.ts",
            "status": "failed",
            "startTime": 1000,
            "endTime": 1500,
            "message": "secret-vitest-output",
            "assertionResults": [
                {"title": "passes", "fullName": "Badge passes", "status": "passed", "duration": 16.0},
                {"title": "fails", "fullName": "Badge fails", "status": "failed", "duration": 250.0, "failureMessages": ["secret"]},
                {"title": "later", "fullName": "Badge later", "status": "pending", "duration": 0},
            ],
        }
    ]
}


def test_collect_vitest_json_contract_and_sanitisation(tmp_path: Path) -> None:
    """Vitest JSON maps to repo-relative files with seconds and outcomes."""
    report = tmp_path / "vitest.json"
    report.write_text(json.dumps(VITEST_JSON), encoding="utf-8")
    payload = te.collect_reports([report], "frontend", "vitest", "frontend")
    assert not payload["parse_errors"]
    tests = payload["tests"]
    assert len(tests) == 3
    assert tests[0] == {"file": "frontend/src/__tests__/Badge.spec.ts", "seconds": 0.016, "outcome": "passed"}
    assert tests[1] == {"file": "frontend/src/__tests__/Badge.spec.ts", "seconds": 0.25, "outcome": "failed"}
    assert tests[2]["outcome"] == "skipped"
    wire = json.dumps(payload)
    assert "secret-vitest-output" not in wire
    assert "/home/runner" not in wire


def test_collect_vitest_suite_error_without_assertions(tmp_path: Path) -> None:
    """A collection/import error becomes one file-level ``error`` entry."""
    payload_in = {
        "testResults": [
            {
                "name": "/w/frontend/src/__tests__/Broken.spec.ts",
                "status": "failed",
                "startTime": 0,
                "endTime": 2000,
                "assertionResults": [],
            }
        ]
    }
    report = tmp_path / "v.json"
    report.write_text(json.dumps(payload_in), encoding="utf-8")
    payload = te.collect_reports([report], "frontend", "vitest", "frontend")
    assert payload["tests"] == [{"file": "frontend/src/__tests__/Broken.spec.ts", "seconds": 2.0, "outcome": "error"}]


def test_collect_reports_records_missing_and_malformed(tmp_path: Path) -> None:
    """A missing or malformed report never crashes collection; it is recorded."""
    bad = tmp_path / "bad.xml"
    bad.write_text("<not-xml", encoding="utf-8")
    payload = te.collect_reports([bad, tmp_path / "absent.xml"], "", "python", "s")
    assert not payload["tests"]
    assert len(payload["parse_errors"]) == 2


def test_collect_reports_records_unreadable_path_as_parse_error(tmp_path: Path) -> None:
    """An unreadable report path is recorded in parse_errors, never raised."""
    directory_report = tmp_path / "unreadable.xml"
    directory_report.mkdir()
    payload = te.collect_reports([directory_report], "", "python", "s")
    assert not payload["tests"]
    assert payload["parse_errors"] == ["unreadable report: unreadable.xml"]


@pytest.mark.parametrize(
    ("raw", "root", "expected"),
    [
        ("/home/runner/work/r/r/backend/src/a.py", "backend", "backend/src/a.py"),
        ("tests/unit/test_a.py", "backend", "backend/tests/unit/test_a.py"),
        ("tests/unit/scripts/test_x.py", "backend", "backend/tests/unit/scripts/test_x.py"),
        ("/home/runner/work/r/r/backend/tests/unit/scripts/test_x.py", "backend", "backend/tests/unit/scripts/test_x.py"),
        ("tests/unit/frontend/test_y.py", "backend", "backend/tests/unit/frontend/test_y.py"),
        ("backend/tests/unit/test_a.py", "backend", "backend/tests/unit/test_a.py"),
        ("../outside/test_a.py", "backend", None),
        ("/etc/passwd", "backend", None),
        ("https://example.com/x.py", "", None),
        ("C:\\agent\\_work\\x\\backend\\tests\\t.py", "", "backend/tests/t.py"),
    ],
    ids=["abs-backend", "relative-tests", "backend-prefixed", "nested-scripts", "abs-nested-scripts", "nested-frontend", "parent-escape", "abs-root", "url", "windows-abs"],
)
def test_repo_relative_sanitises(raw: str, root: str, expected: str | None) -> None:
    """Machine paths reduce to repo-relative tails; unsafe shapes are rejected."""
    assert te.repo_relative(raw, root) == expected


def test_classify_retry_never_retries_an_assertion() -> None:
    """A recorded failed test outcome is never retried, whatever the exit code."""
    tests = [{"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"}]
    for exit_code in (1, 124, 137, 143):
        decision, reason = te.classify_retry(exit_code, tests, readable_evidence=True)
        assert decision == "no-retry"
        assert "never retried into green" in reason


def test_classify_retry_retries_only_proven_transient_infra() -> None:
    """Retry only when nothing failed at test level and the exit code is transient."""
    passed = [{"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "passed"}]
    for exit_code in (124, 137, 143):
        decision, _reason = te.classify_retry(exit_code, passed, readable_evidence=True)
        assert decision == "retry"
    decision, reason = te.classify_retry(1, passed, readable_evidence=True)
    assert decision == "no-retry"
    assert "not a proven transient" in reason


def test_classify_retry_handles_missing_report() -> None:
    """A killed runner may write no report: transient exit retries, others do not."""
    decision, reason = te.classify_retry(137, [], readable_evidence=False)
    assert decision == "retry"
    assert "process killed" in reason
    no_report_non_transient, _ = te.classify_retry(1, [], readable_evidence=False)
    assert no_report_non_transient == "no-retry"


def _fingerprint(tmp_path: Path, *, tree: str, heads: str, marker: str = "v1") -> dict[str, Any]:
    asset = tmp_path / "merge-validate.yml"
    asset.write_text(marker, encoding="utf-8")
    return te.compute_fingerprint(
        base_sha="a" * 40,
        tree_sha=tree,
        heads=te.parse_heads(heads),
        repo_root=tmp_path,
        assets=["merge-validate.yml"],
        environment={"runner": "ubicloud-standard-2", "python": "3.12", "node": "26"},
    )


def test_fingerprint_is_exact_and_order_sensitive(tmp_path: Path) -> None:
    """Base, ordered heads, tree, workflow and environment all change the hash."""
    first = _fingerprint(tmp_path, tree="t1", heads="12:abc1234,13:def5678")
    same = _fingerprint(tmp_path, tree="t1", heads="12:abc1234,13:def5678")
    assert first["train_fingerprint"] == same["train_fingerprint"]
    reordered = _fingerprint(tmp_path, tree="t1", heads="13:def5678,12:abc1234")
    assert reordered["inputs_fingerprint"] != first["inputs_fingerprint"]
    other_tree = _fingerprint(tmp_path, tree="t2", heads="12:abc1234,13:def5678")
    assert other_tree["inputs_fingerprint"] == first["inputs_fingerprint"]
    assert other_tree["train_fingerprint"] != first["train_fingerprint"]
    other_asset = _fingerprint(tmp_path, tree="t1", heads="12:abc1234,13:def5678", marker="v2")
    assert other_asset["inputs_fingerprint"] != first["inputs_fingerprint"]


def test_fingerprint_guard_blocks_only_exact_fresh_matches(tmp_path: Path) -> None:
    """Blocked only on an exact fingerprint match within the TTL (bounded escape)."""
    current = _fingerprint(tmp_path, tree="t1", heads="12:abc1234")
    marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], 10_000)
    comments = [{"body": f"failure note\n{marker}", "created_at": "1970-01-01T02:46:40Z"}]
    blocked = te.check_fingerprint_guard(current, comments, ttl_minutes=120, now_epoch=10_000 + 600)
    assert blocked["blocked"] is True
    expired = te.check_fingerprint_guard(current, comments, ttl_minutes=120, now_epoch=10_000 + 7201)
    assert expired["blocked"] is False
    assert "liveness window" in expired["reason"]
    changed = _fingerprint(tmp_path, tree="t2", heads="12:abc1234")
    allowed = te.check_fingerprint_guard(changed, comments, ttl_minutes=120, now_epoch=10_000 + 60)
    assert allowed["blocked"] is False
    no_marker = te.check_fingerprint_guard(current, [{"body": "unrelated"}], ttl_minutes=120, now_epoch=10_000)
    assert no_marker["blocked"] is False


def test_fingerprint_guard_ignores_future_markers_and_uses_any_fresh_match(tmp_path: Path) -> None:
    """A fresh marker beats an older expired one; a future-dated marker is ignored."""
    current = _fingerprint(tmp_path, tree="t1", heads="12:abc1234")
    old_marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], 10_000)
    new_marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], 20_000)
    now = 20_000 + 600
    both = te.check_fingerprint_guard(
        current,
        [{"body": old_marker}, {"body": new_marker}],
        ttl_minutes=120,
        now_epoch=now,
    )
    assert both["blocked"] is True
    future_marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], now + 86400)
    future = te.check_fingerprint_guard(current, [{"body": future_marker}], ttl_minutes=120, now_epoch=now)
    assert future["blocked"] is False
    only_old = te.check_fingerprint_guard(current, [{"body": old_marker}], ttl_minutes=120, now_epoch=now)
    assert only_old["blocked"] is False
    assert "liveness window" in only_old["reason"]


def test_fingerprint_marker_round_trips_through_parse_markers(tmp_path: Path) -> None:
    """A formatted marker is parsed back to the same fingerprints and epoch."""
    current = _fingerprint(tmp_path, tree="t1", heads="12:abc1234")
    marker = te.format_marker(current["inputs_fingerprint"], current["train_fingerprint"], 1234)
    parsed = te.parse_markers([{"body": marker, "created_at": None}])
    assert len(parsed) == 1
    assert parsed[0]["inputs_fingerprint"] == current["inputs_fingerprint"]
    assert parsed[0]["train_fingerprint"] == current["train_fingerprint"]
    assert parsed[0]["recorded_epoch"] == 1234


def test_attribute_is_conclusive_only_when_every_failing_file_is_attributed() -> None:
    """Every failing file must be touched by an admitted PR; otherwise unknown."""
    evidence = [
        {
            "tests": [
                {"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"},
                {"file": "backend/tests/unit/test_b.py", "seconds": 0.1, "outcome": "passed"},
            ]
        }
    ]
    conclusive = te.attribute_failures(evidence, {"12": ["backend/tests/unit/test_a.py", "backend/src/a.py"]})
    assert conclusive["conclusive"] is True
    assert conclusive["implicated"] == [12]
    assert not conclusive["unattributed_files"]
    partial = te.attribute_failures(
        [
            {
                "tests": [
                    {"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"},
                    {"file": "backend/tests/unit/test_other.py", "seconds": 0.1, "outcome": "error"},
                ]
            }
        ],
        {"12": ["backend/tests/unit/test_a.py"]},
    )
    assert partial["conclusive"] is False
    assert partial["unattributed_files"] == ["tests/unit/test_other.py"]
    empty = te.attribute_failures([{"tests": []}], {"12": ["backend/tests/unit/test_a.py"]})
    assert empty["conclusive"] is False
    assert not empty["implicated"]


def test_attribute_maps_failing_test_to_changed_source_module() -> None:
    """A source-only PR that breaks an untouched test is attributable."""
    evidence = [{"tests": [{"file": "backend/tests/unit/core/test_license.py", "seconds": 0.1, "outcome": "failed"}]}]
    backend = te.attribute_failures(evidence, {"12": ["backend/src/farna/core/license.py"], "13": ["backend/src/farna/core/unrelated.py"]})
    assert backend["conclusive"] is True
    assert backend["implicated"] == [12]
    assert backend["matched_source_files"] == {"tests/unit/core/test_license.py": ["src/farna/core/license.py"]}

    frontend_evidence = [{"tests": [{"file": "frontend/src/__tests__/PipelineEditorViewArrangeGraph.spec.ts", "seconds": 0.1, "outcome": "failed"}]}]
    frontend = te.attribute_failures(frontend_evidence, {"7": ["frontend/src/views/PipelineEditorView.vue"]})
    assert frontend["conclusive"] is True
    assert frontend["implicated"] == [7]

    unrelated = te.attribute_failures(evidence, {"12": ["backend/src/farna/core/unrelated.py"]})
    assert unrelated["conclusive"] is False
    assert unrelated["unattributed_files"] == ["tests/unit/core/test_license.py"]


def test_combine_folds_payloads_and_dedupes() -> None:
    """Multiple shard payloads fold into one sanitized payload."""
    one = {"tests": [{"file": "backend/tests/unit/test_a.py", "seconds": 0.5, "outcome": "passed"}], "parse_errors": []}
    two = {
        "tests": [
            {"file": "backend/tests/unit/test_a.py", "seconds": 0.5, "outcome": "passed"},
            {"file": "frontend/src/a.spec.ts", "seconds": 0.1, "outcome": "failed"},
        ],
        "parse_errors": ["missing report: x.xml"],
    }
    combined = te.combine_evidence([one, two], "diagnose-base")
    assert combined["shard"] == "diagnose-base"
    assert len(combined["tests"]) == 2
    assert combined["summarised"]["failing_files"] == ["frontend/src/a.spec.ts"]
    assert combined["parse_errors"] == ["missing report: x.xml"]


def test_cli_round_trip_collect_attribute_and_guard(tmp_path: Path) -> None:
    """The CLI surfaces write contract JSON that the other commands consume."""
    report = tmp_path / "unit.xml"
    report.write_text(PYTEST_JUNIT, encoding="utf-8")
    out = tmp_path / "train-evidence.json"
    assert te.main(["collect", "--report", str(report), "--root", "backend", "--suite", "python", "--shard", "s1", "--out", str(out)]) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["tests"]
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(
        json.dumps({"7": ["backend/tests/unit/test_a.py", "backend/tests/unit/test_b.py"]}),
        encoding="utf-8",
    )
    attr_out = tmp_path / "attribution.json"
    assert te.main(["attribute", "--evidence", str(out), "--pr-files", str(pr_files), "--out", str(attr_out)]) == 0
    attribution = json.loads(attr_out.read_text(encoding="utf-8"))
    assert attribution["conclusive"] is True
    assert attribution["implicated"] == [7]
    retry_code = te.main(["classify-retry", "--exit-code", "137", "--evidence", str(report), "--root", "backend"])
    assert retry_code == 0
