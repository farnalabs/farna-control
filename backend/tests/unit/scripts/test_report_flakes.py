"""Unit tests for scripts/report_flakes.py (FAR-3159 phase 2).

The script turns the per-attempt junit evidence written by the integration
surfaces into a measurable retry-masked-flake report. These tests build
synthetic junit XML in ``tmp_path`` and drive ``main`` directly, so nothing here
touches the network or a real artifact store.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import report_flakes


def _now_iso(days_ago: int = 0) -> str:
    """An ISO-8601 UTC timestamp inside the default 7-day window."""
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_junit(path: Path, test_id: str) -> None:
    """Write a minimal junit XML with one failing testcase."""
    classname, _, name = test_id.partition("::")
    path.write_text(
        f'<?xml version="1.0"?><testsuite><testcase classname="{classname}" name="{name}"><failure message="boom">traceback</failure></testcase></testsuite>',
        encoding="utf-8",
    )


def _make_artifact(artifacts_root: Path, artifact_id: int, test_id: str) -> Path:
    """Create <artifacts_root>/<artifact_id>/flake.xml naming one failing test."""
    artifact_dir = artifacts_root / str(artifact_id)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    _write_junit(artifact_dir / "flake.xml", test_id)
    return artifact_dir


def _entry(artifact_id: int, name: str, run_id: int, head_sha: str, conclusion: str, created_at: str | None = None) -> dict[str, object]:
    """One input-contract entry."""
    return {
        "artifact_id": artifact_id,
        "artifact_name": name,
        "run_id": run_id,
        "head_sha": head_sha,
        "run_conclusion": conclusion,
        "run_created_at": created_at if created_at is not None else _now_iso(),
    }


def _run(capsys: pytest.CaptureFixture[str], tmp_path: Path, artifacts_root: Path, inputs: list[dict[str, object]], window_days: int = 7) -> tuple[int, str]:
    """Write inputs.json and run the script's main, returning (exit code, stdout)."""
    inputs_path = tmp_path / "inputs.json"
    inputs_path.write_text(json.dumps(inputs), encoding="utf-8")
    code = report_flakes.main(
        [
            "--inputs",
            str(inputs_path),
            "--artifacts-root",
            str(artifacts_root),
            "--window-days",
            str(window_days),
        ]
    )
    return code, capsys.readouterr().out


def test_success_run_flake_is_counted_and_shown(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A success run with a flake artifact records one retry-masked flake."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_a::test_flaky")
    inputs = [_entry(1, "integration-flake-shard-2", 10, "sha1", "success")]

    code, out = _run(capsys, tmp_path, artifacts_root, inputs)

    assert code == 0
    assert "Retry-masked integration flakes" in out
    assert "1 events across 1 tests." in out
    assert "tests.test_a::test_flaky" in out


def test_failure_run_is_not_a_flake(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A failed run's attempt-1 failures are reported separately, never as flakes."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_b::test_broken")
    inputs = [_entry(1, "integration-flake-shard-1", 11, "sha1", "failure")]

    code, out = _run(capsys, tmp_path, artifacts_root, inputs)

    assert code == 0
    assert "No retry-masked integration flakes were recorded in the window." in out
    assert "Attempt-1 failures in failed runs (not flakes):" in out
    assert "tests.test_b::test_broken" in out
    assert "| Test | Masked flakes |" not in out


def test_same_test_on_two_commits_aggregates(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """Two artifacts naming the same test on two shas aggregate to 2 events / 2 commits."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_c::test_x")
    _make_artifact(artifacts_root, 2, "tests.test_c::test_x")
    inputs = [
        _entry(1, "integration-flake-shard-1", 20, "aaa", "success"),
        _entry(2, "deploy-integration-flake-shard-2", 21, "bbb", "success"),
    ]

    code, out = _run(capsys, tmp_path, artifacts_root, inputs)

    assert code == 0
    assert "2 events across 1 tests." in out
    row = next(line for line in out.splitlines() if "tests.test_c::test_x" in line)
    assert "| 2 | 2 |" in row
    assert "deploy, integration" in row


def test_malformed_xml_and_missing_dir_are_tolerated(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A malformed XML and a missing artifact directory are counted, never crash."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_d::test_ok")
    malformed_dir = artifacts_root / "2"
    malformed_dir.mkdir()
    (malformed_dir / "flake.xml").write_text("<testsuite><testcase", encoding="utf-8")
    # artifact_id 3 has no directory at all.
    inputs = [
        _entry(1, "integration-flake-shard-1", 30, "sha1", "success"),
        _entry(2, "integration-flake-shard-2", 31, "sha2", "success"),
        _entry(3, "integration-flake-shard-3", 32, "sha3", "success"),
    ]

    code, out = _run(capsys, tmp_path, artifacts_root, inputs)

    assert code == 0
    assert "tests.test_d::test_ok" in out
    assert "Unreadable inputs skipped: 2" in out


def test_empty_inputs_reports_no_findings(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """An empty inputs array prints exactly the no-findings line."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()

    code, out = _run(capsys, tmp_path, artifacts_root, [])

    assert code == 0
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines == ["No retry-masked integration flakes were recorded in the window."]


def test_missing_inputs_file_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """An unreadable --inputs file is a clear exit 2."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()

    code = report_flakes.main(
        [
            "--inputs",
            str(tmp_path / "does-not-exist.json"),
            "--artifacts-root",
            str(artifacts_root),
        ]
    )

    assert code == 2
    assert "cannot read --inputs" in capsys.readouterr().err


def test_missing_artifacts_root_exits_two(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """A missing --artifacts-root is a clear exit 2."""
    inputs_path = tmp_path / "inputs.json"
    inputs_path.write_text("[]", encoding="utf-8")

    code = report_flakes.main(
        [
            "--inputs",
            str(inputs_path),
            "--artifacts-root",
            str(tmp_path / "absent"),
        ]
    )

    assert code == 2
    assert "does not exist" in capsys.readouterr().err


def test_summary_file_gets_the_block_appended(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """--summary-file appends the report block without clobbering existing content."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_e::test_summary")
    inputs = [_entry(1, "integration-flake-shard-1", 40, "sha1", "success")]
    inputs_path = tmp_path / "inputs.json"
    inputs_path.write_text(json.dumps(inputs), encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    summary_file.write_text("existing line\n", encoding="utf-8")

    code = report_flakes.main(
        [
            "--inputs",
            str(inputs_path),
            "--artifacts-root",
            str(artifacts_root),
            "--summary-file",
            str(summary_file),
        ]
    )

    assert code == 0
    captured = capsys.readouterr().out
    contents = summary_file.read_text(encoding="utf-8")
    # Existing content is preserved and the rendered block is appended after it.
    assert contents.startswith("existing line\n")
    assert "Retry-masked integration flakes" in contents
    assert "tests.test_e::test_summary" in contents
    assert captured.strip() in contents


def test_unresolved_conclusion_is_counted_unreadable(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    """An empty (unresolved) run conclusion is tallied, never silently ignored."""
    artifacts_root = tmp_path / "artifacts"
    artifacts_root.mkdir()
    _make_artifact(artifacts_root, 1, "tests.test_f::test_unknown")
    inputs = [_entry(1, "integration-flake-shard-1", 50, "sha1", "")]

    code, out = _run(capsys, tmp_path, artifacts_root, inputs)

    assert code == 0
    assert "No retry-masked integration flakes were recorded in the window." in out
    assert "Unreadable inputs skipped: 1" in out
    assert "tests.test_f::test_unknown" not in out
