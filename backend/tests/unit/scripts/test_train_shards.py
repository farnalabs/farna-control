"""Unit tests for scripts/train_shards.py and the merge-train shard contract."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import train_shards as ts
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
MERGE_VALIDATE = REPO_ROOT / ".github" / "workflows" / "merge-validate.yml"


def _write_evidence(directory: Path, name: str, tests: list[dict[str, Any]]) -> Path:
    path = directory / name
    payload = {
        "schema_version": 1,
        "shard": "backend-unit-shard-1",
        "suite": "python",
        "tests": tests,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _entry(file_path: str, seconds: float, outcome: str = "passed") -> dict[str, Any]:
    return {"file": file_path, "seconds": seconds, "outcome": outcome}


def _load_job_run(job_name: str) -> str:
    workflow = yaml.safe_load(MERGE_VALIDATE.read_text(encoding="utf-8"))
    job = workflow["jobs"][job_name]
    return "\n".join(str(step.get("run") or "") for step in job.get("steps") or [] if isinstance(step, dict))


def test_duration_balancing_from_evidence_spreads_load_evenly(tmp_path: Path) -> None:
    """Measured durations drive a balanced split instead of round-robin dealing."""
    history = tmp_path / "history"
    history.mkdir()
    _write_evidence(
        history,
        "train-evidence-backend-unit-shard-1.json",
        [
            _entry("backend/tests/unit/test_a.py", 8.0),
            _entry("backend/tests/unit/test_b.py", 7.0),
        ],
    )
    _write_evidence(
        history,
        "train-evidence-backend-unit-shard-2.json",
        [
            _entry("backend/tests/unit/test_c.py", 6.0),
            _entry("backend/tests/unit/test_d.py", 5.0),
        ],
    )
    loaded = ts.load_history([history], root="backend", suite="python")
    assert loaded.sources_loaded == 2
    assert loaded.durations["backend/tests/unit/test_a.py"] == 8.0
    files = [
        "tests/unit/test_a.py",
        "tests/unit/test_b.py",
        "tests/unit/test_c.py",
        "tests/unit/test_d.py",
    ]
    partition = ts.assign_shards(files, 2, loaded.durations, root="backend")
    assert partition.method == "measured"
    assert partition.totals == {1: 13.0, 2: 13.0}
    assert partition.shards[1] == ["tests/unit/test_a.py", "tests/unit/test_d.py"]
    assert partition.shards[2] == ["tests/unit/test_b.py", "tests/unit/test_c.py"]


def test_unknown_files_use_median_measured_duration(tmp_path: Path) -> None:
    """A file absent from history gets the median measured weight, still balanced."""
    history = tmp_path / "history"
    history.mkdir()
    _write_evidence(
        history,
        "train-evidence-1.json",
        [
            _entry("backend/tests/unit/test_a.py", 10.0),
            _entry("backend/tests/unit/test_b.py", 1.0),
        ],
    )
    loaded = ts.load_history([history], root="backend")
    files = ["tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_new.py"]
    partition = ts.assign_shards(files, 2, loaded.durations, root="backend")
    assert partition.method == "measured"
    assert partition.totals == {1: 10.0, 2: 6.5}
    flattened = [item for shard in partition.shards.values() for item in shard]
    assert sorted(flattened) == sorted(files)


def test_fallback_preserves_round_robin_when_history_absent(tmp_path: Path) -> None:
    """Missing history keeps the existing unit-shard round-robin mapping."""
    loaded = ts.load_history([tmp_path / "absent"], root="backend")
    assert not loaded.durations
    assert loaded.sources_loaded == 0
    files = [
        "tests/unit/test_a.py",
        "tests/unit/test_b.py",
        "tests/unit/test_c.py",
        "tests/unit/test_d.py",
    ]
    partition = ts.assign_shards(files, 4, loaded.durations, root="backend")
    assert partition.method == "round-robin"
    assert partition.shards == {
        1: ["tests/unit/test_d.py"],
        2: ["tests/unit/test_a.py"],
        3: ["tests/unit/test_b.py"],
        4: ["tests/unit/test_c.py"],
    }


def test_fallback_preserves_round_robin_when_history_is_bad(tmp_path: Path) -> None:
    """Unparseable or malformed history falls back instead of failing the shard."""
    history = tmp_path / "history"
    history.mkdir()
    (history / "train-evidence-broken.json").write_text("{not-json", encoding="utf-8")
    (history / "train-evidence-shape.json").write_text(json.dumps({"tests": "nope"}), encoding="utf-8")
    _write_evidence(history, "train-evidence-wrong-suite.json", [_entry("backend/tests/unit/test_a.py", 5.0)])
    bad_suite = json.loads((history / "train-evidence-wrong-suite.json").read_text(encoding="utf-8"))
    bad_suite["suite"] = "vitest"
    (history / "train-evidence-wrong-suite.json").write_text(json.dumps(bad_suite), encoding="utf-8")
    loaded = ts.load_history([history], root="backend", suite="python")
    assert not loaded.durations
    assert loaded.sources_loaded == 0
    files = ["tests/unit/test_a.py", "tests/unit/test_b.py"]
    partition = ts.assign_shards(files, 2, loaded.durations, root="backend")
    assert partition.method == "round-robin"
    flattened = [item for shard in partition.shards.values() for item in shard]
    assert sorted(flattened) == sorted(files)


def test_history_rejects_untrusted_malformed_and_oversized_sources(tmp_path: Path) -> None:
    """Only validated regular JSON evidence files contribute timings."""
    history = tmp_path / "history"
    history.mkdir()
    valid = _write_evidence(
        history,
        "train-evidence-valid.json",
        [_entry("backend/tests/unit/test_good.py", 4.0)],
    )
    (history / "untrusted.json").write_text(json.dumps({"tests": [_entry("backend/tests/unit/test_evil.py", 99.0)]}), encoding="utf-8")
    (history / "train-evidence-notjson.json").write_text("not json", encoding="utf-8")
    (history / "train-evidence-wrong-schema.json").write_text(json.dumps({"schema_version": 2, "tests": []}), encoding="utf-8")
    (history / "train-evidence-nonlist.json").write_text(json.dumps({"tests": {}}), encoding="utf-8")
    (history / "train-evidence-bad-entry.json").write_text(
        json.dumps({"tests": [{"file": "backend/tests/unit/test_x.py", "seconds": -1, "outcome": "passed"}]}),
        encoding="utf-8",
    )
    (history / "train-evidence-traversal.json").write_text(
        json.dumps({"tests": [{"file": "../etc/passwd", "seconds": 1, "outcome": "passed"}]}),
        encoding="utf-8",
    )
    (history / "train-evidence-absolute.json").write_text(
        json.dumps({"tests": [{"file": "/etc/passwd", "seconds": 1, "outcome": "passed"}]}),
        encoding="utf-8",
    )
    (history / "train-evidence-unknown-outcome.json").write_text(
        json.dumps({"tests": [{"file": "backend/tests/unit/test_y.py", "seconds": 1, "outcome": "weird"}]}),
        encoding="utf-8",
    )
    (history / "train-evidence-nan.json").write_text(
        '{"schema_version": 1, "tests": [{"file": "backend/tests/unit/test_nan.py", "seconds": NaN, "outcome": "passed"}]}',
        encoding="utf-8",
    )
    (history / "train-evidence-huge-seconds.json").write_text(
        json.dumps({"tests": [{"file": "backend/tests/unit/test_huge.py", "seconds": 999999, "outcome": "passed"}]}),
        encoding="utf-8",
    )
    (history / "train-evidence-oversize.json").write_text(json.dumps({"tests": []}) + " " * 4096, encoding="utf-8")
    (history / "train-evidence-shell.sh").write_text("#!/bin/sh\ntouch should-not-run\n", encoding="utf-8")
    (history / "train-evidence-link.json").symlink_to(valid)
    loaded = ts.load_history([history], root="backend", suite="python", max_file_bytes=1024)
    assert loaded.durations == {"backend/tests/unit/test_good.py": 4.0}
    assert loaded.sources_loaded == 1
    assert loaded.sources_skipped >= 10
    explicit_untrusted = tmp_path / "evil.json"
    explicit_untrusted.write_text(json.dumps({"tests": [_entry("backend/tests/unit/test_evil.py", 99.0)]}), encoding="utf-8")
    rejected = ts.load_history([explicit_untrusted], root="backend")
    assert not rejected.durations
    assert rejected.sources_loaded == 0
    assert not (tmp_path / "should-not-run").exists()


def test_history_loading_is_bounded(tmp_path: Path) -> None:
    """File-count, entry-count and byte bounds stop loading beyond the caps."""
    history = tmp_path / "history"
    history.mkdir()
    for index in (1, 2, 3):
        _write_evidence(
            history,
            f"train-evidence-{index}.json",
            [_entry(f"backend/tests/unit/test_bound{index}.py", float(index))],
        )
    loaded = ts.load_history([history], root="backend", max_files=2)
    assert loaded.sources_loaded == 2
    assert sorted(loaded.durations) == ["backend/tests/unit/test_bound1.py", "backend/tests/unit/test_bound2.py"]
    no_entries = ts.load_history([history / "train-evidence-1.json"], root="backend", max_entries=0)
    assert not no_entries.durations
    assert no_entries.sources_loaded == 0


@pytest.mark.parametrize("use_history", [True, False], ids=["measured", "fallback"])
def test_cli_select_partitions_the_selected_set_exactly_once(tmp_path: Path, use_history: bool) -> None:
    """Every selected file appears in exactly one shard and in the others' ignores."""
    files = [f"tests/unit/test_{name}.py" for name in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta")]
    list_file = tmp_path / "files.txt"
    list_file.write_text("".join(f"{item}\n" for item in files), encoding="utf-8")
    history = tmp_path / "history"
    history.mkdir()
    if use_history:
        _write_evidence(
            history,
            "train-evidence-1.json",
            [
                _entry("backend/tests/unit/test_alpha.py", 12.0),
                _entry("backend/tests/unit/test_beta.py", 1.0),
                _entry("backend/tests/unit/test_gamma.py", 8.0),
            ],
        )
    selected_by_shard: dict[int, list[str]] = {}
    all_selected: list[str] = []
    for shard in range(1, 5):
        files_out = tmp_path / f"files-{shard}.txt"
        ignores_out = tmp_path / f"ignores-{shard}.txt"
        rc = ts.main(
            [
                "select",
                "--list",
                str(list_file),
                "--shard",
                str(shard),
                "--total-shards",
                "4",
                "--root",
                "backend",
                "--suite",
                "python",
                "--history-dir",
                str(history),
                "--files-out",
                str(files_out),
                "--ignores-out",
                str(ignores_out),
            ]
        )
        assert rc == 0
        selected = files_out.read_text(encoding="utf-8").splitlines()
        ignores = ignores_out.read_text(encoding="utf-8").splitlines()
        selected_by_shard[shard] = selected
        all_selected.extend(selected)
        assert sorted(ignores) == sorted(set(files) - set(selected))
    assert len(all_selected) == len(files)
    assert sorted(all_selected) == sorted(files)
    assert len(set(all_selected)) == len(files)
    if not use_history:
        assert selected_by_shard[1] == ["tests/unit/test_epsilon.py"]
        assert selected_by_shard[2] == ["tests/unit/test_alpha.py", "tests/unit/test_gamma.py"]


def test_integration_pins_preserve_auth_shard_and_exclusion_rules() -> None:
    """Pinned auth/IdP modules stay on shard 4; non-auth files fill shards 1-3."""
    files = [
        "tests/integration/auth/test_keycloak_flow.py",
        "tests/integration/auth/test_oidc_flow.py",
        "tests/integration/auth/test_saml_flow.py",
        "tests/integration/test_sso_licence_degradation.py",
        "tests/integration/test_alpha.py",
        "tests/integration/test_beta.py",
        "tests/integration/test_delta.py",
        "tests/integration/test_gamma.py",
    ]
    pins = [
        ("tests/integration/auth/test_keycloak_*", 4),
        ("tests/integration/auth/test_oidc_*", 4),
        ("tests/integration/auth/test_saml_*", 4),
        ("tests/integration/test_sso_licence_degradation.py", 4),
    ]
    pinned = {
        "tests/integration/auth/test_keycloak_flow.py",
        "tests/integration/auth/test_oidc_flow.py",
        "tests/integration/auth/test_saml_flow.py",
        "tests/integration/test_sso_licence_degradation.py",
    }
    partition = ts.assign_shards(files, 4, {}, root="backend", pins=pins, exclusive_shards=[4])
    assert partition.method == "round-robin"
    assert set(partition.shards[4]) == pinned
    non_auth = [item for shard in (1, 2, 3) for item in partition.shards[shard]]
    assert sorted(non_auth) == sorted(set(files) - pinned)
    assert "tests/integration/test_alpha.py" in partition.shards[1]
    assert "tests/integration/test_gamma.py" in partition.shards[1]
    assert "tests/integration/test_beta.py" in partition.shards[2]
    assert "tests/integration/test_delta.py" in partition.shards[3]
    measured = ts.assign_shards(
        files,
        4,
        {
            "tests/integration/test_alpha.py": 40.0,
            "tests/integration/test_beta.py": 30.0,
            "tests/integration/test_delta.py": 20.0,
            "tests/integration/test_gamma.py": 10.0,
        },
        root="backend",
        pins=pins,
        exclusive_shards=[4],
    )
    assert measured.method == "measured"
    assert set(measured.shards[4]) == pinned
    measured_non_auth = [item for shard in (1, 2, 3) for item in measured.shards[shard]]
    assert sorted(measured_non_auth) == sorted(set(files) - pinned)
    assert len(measured_non_auth) == len(set(measured_non_auth))


def test_snapshot_validation_and_select_argument_errors(tmp_path: Path) -> None:
    """Malformed snapshots and contradictory select arguments fail loudly, never silently fallback."""
    with pytest.raises(ValueError, match="invalid snapshot suite name"):
        ts.build_snapshot({"": []})
    with pytest.raises(ValueError, match="invalid snapshot suite name"):
        ts.build_snapshot({"bad=name": []})
    out = tmp_path / "snapshot.json"
    assert ts.main(["snapshot", "--out", str(out)]) == 2
    assert ts.main(["snapshot", "--history", "missing-equals", "--out", str(out)]) == 2
    assert ts.main(["snapshot", "--history", "a=one", "--history", "a=two", "--out", str(out)]) == 2
    for name, content in (
        ("missing.json", None),
        ("bad.json", "{not-json"),
        ("nested.json", "[" * 3000 + "]" * 3000),
        ("schema.json", json.dumps({"schema_version": 999, "suites": {}})),
        ("suites-list.json", json.dumps({"schema_version": 1, "suites": []})),
        ("suite-missing.json", json.dumps({"schema_version": 1, "suites": {}})),
        ("durations-list.json", json.dumps({"schema_version": 1, "suites": {"backend-unit": {"durations": []}}})),
    ):
        path = tmp_path / name
        if content is not None:
            path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match="timing snapshot"):
            ts.load_snapshot(path, "backend-unit")
    sanitised = tmp_path / "sanitised.json"
    sanitised.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "suites": {
                    "backend-unit": {
                        "durations": {
                            "backend/tests/unit/test_ok.py": 2.0,
                            "backend/tests/unit/test_huge.py": 10**400,
                            "backend/tests/unit/test_bool.py": True,
                            "/abs/test_bad.py": 1.0,
                        },
                        "sources_loaded": True,
                        "sources_skipped": -1,
                        "entries_loaded": "many",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = ts.load_snapshot(sanitised, "backend-unit", root="backend")
    assert loaded.durations == {"backend/tests/unit/test_ok.py": 2.0}
    assert loaded.sources_loaded == 0
    assert loaded.sources_skipped == 0
    assert loaded.entries_loaded == 0
    list_file = tmp_path / "files.txt"
    list_file.write_text("tests/unit/test_ok.py\n", encoding="utf-8")
    history = tmp_path / "history"
    history.mkdir()
    common = ["select", "--list", str(list_file), "--shard", "1", "--total-shards", "1", "--root", "backend"]
    assert ts.main([*common, "--snapshot", str(sanitised), "--history-dir", str(history)]) == 2
    assert ts.main([*common, "--snapshot", str(sanitised)]) == 2
    assert ts.main([*common, "--snapshot-key", "backend-unit"]) == 2


def _job_step(job_name: str, predicate: Any) -> dict[str, Any] | None:
    workflow = yaml.safe_load(MERGE_VALIDATE.read_text(encoding="utf-8"))
    job = workflow["jobs"].get(job_name) or {}
    for step in job.get("steps") or []:
        if isinstance(step, dict) and predicate(step):
            return step
    return None


def _needs(job: dict[str, Any]) -> set[str]:
    raw = job.get("needs") or []
    if isinstance(raw, str):
        return {raw}
    return set(raw)


def test_workflow_wires_measured_shards_and_preserves_marker_fixture_rules() -> None:
    """merge-validate builds one timing snapshot before shards and keeps markers/fixtures/exact selections."""
    workflow = yaml.safe_load(MERGE_VALIDATE.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert jobs["train-shard-plan"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["backend-unit"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["integration"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["backend-unit"]["strategy"]["matrix"]["shard"] == [1, 2, 3, 4, 5, 6]
    assert jobs["integration"]["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    assert jobs["frontend"]["strategy"]["matrix"]["shard"] == [1, 2]
    plan_run = _load_job_run("train-shard-plan")
    unit_run = _load_job_run("backend-unit")
    integration_run = _load_job_run("integration")
    violation_reasons: list[str] = []
    violation_reasons.extend(
        f"train-shard-plan missing {needle!r}"
        for needle in (
            "gh run list",
            "--branch main",
            "--status success",
            "--limit 5",
            "train-evidence-backend-unit-shard-*",
            "train-evidence-integration-shard-*",
            "gh run download",
            "train_shards.py snapshot",
            '--history "backend-unit=',
            '--history "integration=',
            "train-shard-timing.json",
        )
        if needle not in plan_run
    )
    plan_upload = _job_step(
        "train-shard-plan",
        lambda step: str(step.get("uses") or "").startswith("actions/upload-artifact@") and (step.get("with") or {}).get("name") == "train-shard-timing",
    )
    if plan_upload is None:
        violation_reasons.append("train-shard-plan does not upload the train-shard-timing snapshot artifact")
    else:
        if plan_upload.get("if") != "always()":
            violation_reasons.append("train-shard-plan snapshot upload is not if: always()")
        upload_with = plan_upload.get("with") or {}
        if upload_with.get("if-no-files-found") != "error":
            violation_reasons.append("train-shard-plan snapshot upload must fail when the snapshot is missing")
        if "train-shard-timing.json" not in str(upload_with.get("path") or ""):
            violation_reasons.append("train-shard-plan snapshot upload path does not name train-shard-timing.json")
    for job_name in ("backend-unit", "integration"):
        job = jobs[job_name]
        if "train-shard-plan" not in _needs(job):
            violation_reasons.append(f"{job_name} does not depend on train-shard-plan")
        download_step = _job_step(
            job_name,
            lambda step: str(step.get("uses") or "").startswith("actions/download-artifact@") and (step.get("with") or {}).get("name") == "train-shard-timing",
        )
        if download_step is None:
            violation_reasons.append(f"{job_name} does not download the train-shard-timing snapshot artifact")
        elif "run-id" in (download_step.get("with") or {}):
            violation_reasons.append(f"{job_name} timing snapshot download is not the current-run artifact (run-id set)")
    violation_reasons.extend(
        f"backend-unit missing {needle!r}"
        for needle in (
            "train_shards.py select",
            "--root backend --suite python",
            "--snapshot",
            "--snapshot-key backend-unit",
            "train-shard-timing.json",
            "pytest tests/unit/",
            "(^|/)test_[^/]*\\.py$",
        )
        if needle not in unit_run
    )
    violation_reasons.extend(
        f"integration missing {needle!r}"
        for needle in (
            "train_shards.py select",
            "--snapshot",
            "--snapshot-key integration",
            "train-shard-timing.json",
            "--pin 'tests/integration/auth/test_keycloak_*=4'",
            "--pin 'tests/integration/auth/test_oidc_*=4'",
            "--pin 'tests/integration/auth/test_saml_*=4'",
            "--pin 'tests/integration/test_sso_licence_degradation.py=4'",
            "--exclusive-shard 4",
            "find tests/integration -type f -name 'test_*.py' ! -name 'test_tier1b_*.py'",
            "pytest tests/integration/ -m integration",
            "--ignore-glob='tests/integration/test_tier1b_*.py'",
        )
        if needle not in integration_run
    )
    for job_name, run_text in (("backend-unit", unit_run), ("integration", integration_run)):
        for forbidden in ("gh run list", "gh run download", "shard-history"):
            if forbidden in run_text:
                violation_reasons.append(f"{job_name} still fetches timing history itself ({forbidden!r}) instead of using the plan snapshot")
    summary = jobs["summary"]
    if "train-shard-plan" not in _needs(summary):
        violation_reasons.append("summary does not depend on train-shard-plan, so a plan failure could be masked as skipped shards")
    if "R_TRAIN_SHARD_PLAN" not in str(summary):
        violation_reasons.append("summary does not report the train-shard-plan result")
    raw_workflow = MERGE_VALIDATE.read_text(encoding="utf-8")
    if "git ls-files -- 'tests/unit/'" not in raw_workflow:
        violation_reasons.append("unit selection lost its exhaustive git ls-files selector")
    if "find tests/unit -type f -name 'test_*.py' | wc -l" not in raw_workflow and "find tests/unit -type f -name 'test_*.py'" not in raw_workflow:
        violation_reasons.append("unit selection lost its on-disk fixture-file count check")
    if "conftest.py" in unit_run:
        violation_reasons.append("unit selection should not enumerate conftest.py fixture files")
    frontend_run = _load_job_run("frontend")
    frontend_merge_run = _load_job_run("frontend-coverage-merge")
    frontend_checks_run = _load_job_run("frontend-checks")
    for needle in (
        '--shard="${{ matrix.shard }}/2"',
        "--reporter=blob",
        "--coverage.provider=v8",
        "--coverage.thresholds.lines=0",
        "--coverage.thresholds.statements=0",
        'train_evidence.py collect --suite vitest --shard "frontend-shard-${{ matrix.shard }}"',
    ):
        if needle not in frontend_run:
            violation_reasons.append(f"frontend unit shard missing {needle!r}")
    for needle in ("--merge-reports", "--coverage", "--coverage.reporter=lcov"):
        if needle not in frontend_merge_run:
            violation_reasons.append(f"frontend coverage merge missing {needle!r}")
    if "--coverage.thresholds.lines=0" in frontend_merge_run:
        violation_reasons.append("frontend coverage merge disables coverage thresholds; thresholds must be enforced on the merged map")
    if "frontend" not in _needs(jobs["frontend-coverage-merge"]):
        violation_reasons.append("frontend-coverage-merge does not depend on the frontend unit matrix")
    if "frontend-coverage-merge" not in _needs(jobs["coverage"]):
        violation_reasons.append("coverage does not depend on frontend-coverage-merge")
    for needle in ("route_coverage_rc", "pnpm run lint", "pnpm run type-check", "pnpm run build"):
        if needle not in frontend_checks_run:
            violation_reasons.append(f"frontend-checks no longer runs {needle!r}")
    assert not violation_reasons, "merge-validate shard wiring drifted:\n" + "\n".join(violation_reasons)


def test_snapshot_command_merges_sanitises_and_selects_from_one_artifact(tmp_path: Path) -> None:
    """The plan snapshot merges trusted history once, records empty fallback and drives shard selection."""
    unit_history = tmp_path / "unit-history"
    unit_history.mkdir()
    _write_evidence(
        unit_history,
        "train-evidence-unit.json",
        [_entry("backend/tests/unit/test_a.py", 8.0), _entry("backend/tests/unit/test_b.py", 4.0)],
    )
    bad = unit_history / "train-evidence-huge.json"
    bad.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "suite": "python",
                "tests": [{"file": "backend/tests/unit/test_evil.py", "seconds": 10**400, "outcome": "passed"}],
            }
        ),
        encoding="utf-8",
    )
    integration_history = tmp_path / "integration-history"
    integration_history.mkdir()
    snapshot_file = tmp_path / "plans" / "train-shard-timing.json"
    rc = ts.main(
        [
            "snapshot",
            "--root",
            "backend",
            "--suite",
            "python",
            "--history",
            f"backend-unit={unit_history}",
            "--history",
            f"integration={integration_history}",
            "--out",
            str(snapshot_file),
        ]
    )
    assert rc == 0
    snapshot = json.loads(snapshot_file.read_text(encoding="utf-8"))
    assert snapshot["schema_version"] == ts.SNAPSHOT_SCHEMA_VERSION
    assert snapshot["suites"]["backend-unit"]["durations"] == {
        "backend/tests/unit/test_a.py": 8.0,
        "backend/tests/unit/test_b.py": 4.0,
    }
    assert snapshot["suites"]["backend-unit"]["fallback"] is False
    assert snapshot["suites"]["backend-unit"]["sources_skipped"] >= 1
    assert snapshot["suites"]["integration"] == {
        "durations": {},
        "sources_loaded": 0,
        "sources_skipped": 0,
        "entries_loaded": 0,
        "fallback": True,
    }
    files = ["tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_c.py"]
    list_file = tmp_path / "files.txt"
    list_file.write_text("".join(f"{item}\n" for item in files), encoding="utf-8")
    selected_by_shard: list[str] = []
    for shard in (1, 2):
        files_out = tmp_path / f"files-{shard}.txt"
        ignores_out = tmp_path / f"ignores-{shard}.txt"
        assert (
            ts.main(
                [
                    "select",
                    "--list",
                    str(list_file),
                    "--shard",
                    str(shard),
                    "--total-shards",
                    "2",
                    "--root",
                    "backend",
                    "--suite",
                    "python",
                    "--snapshot",
                    str(snapshot_file),
                    "--snapshot-key",
                    "backend-unit",
                    "--files-out",
                    str(files_out),
                    "--ignores-out",
                    str(ignores_out),
                ]
            )
            == 0
        )
        selected_by_shard.extend(files_out.read_text(encoding="utf-8").splitlines())
    assert sorted(selected_by_shard) == sorted(files)
    assert len(set(selected_by_shard)) == len(files)


def test_history_skips_huge_integer_and_deeply_nested_json_sources(tmp_path: Path) -> None:
    """Overflowing numeric values and recursion-bomb JSON are skipped without aborting valid history."""
    history = tmp_path / "history"
    history.mkdir()
    _write_evidence(
        history,
        "train-evidence-good.json",
        [_entry("backend/tests/unit/test_good.py", 3.0)],
    )
    (history / "train-evidence-huge-int.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "suite": "python",
                "tests": [{"file": "backend/tests/unit/test_huge.py", "seconds": 10**400, "outcome": "passed"}],
            }
        ),
        encoding="utf-8",
    )
    (history / "train-evidence-nested.json").write_text(
        '{"schema_version": 1, "suite": "python", "tests": ' + "[" * 3000 + "]" * 3000 + "}",
        encoding="utf-8",
    )
    loaded = ts.load_history([history], root="backend", suite="python")
    assert loaded.durations == {"backend/tests/unit/test_good.py": 3.0}
    assert loaded.sources_loaded == 1
    assert loaded.sources_skipped >= 2
