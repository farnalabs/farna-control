"""Executable tests for .github/scripts/merge_train_triage.py.

These run the ACTUAL triage decision helper (not a copy of its rules) against
temporary evidence reports, PR changed-files maps and failed job strings, and
pin the conservative attribution contract:

* incomplete evidence (empty failed job list, missing report, parse error,
  empty report, unattributed failing file, non-test failing job) is ALWAYS
  inconclusive;
* every failed job is parsed (a later job is never lost);
* unknown/partial attribution notifies every admitted PR and implicates nobody.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest


def _load(script_name: str) -> Any:
    for parent in Path(__file__).resolve().parents:
        script_path = parent / ".github" / "scripts" / script_name
        if script_path.exists():
            break
    else:
        raise RuntimeError(f"Could not find .github/scripts/{script_name}")
    module_name = script_name.removesuffix(".py").replace("-", "_")
    loader = SourceFileLoader(module_name, str(script_path))
    module = module_from_spec(spec_from_loader(module_name, loader))
    loader.exec_module(module)
    return module


triage = _load("merge_train_triage.py")


def _write_evidence(directory: Path, shard: str, tests: list[dict[str, Any]], parse_errors: list[str] | None = None) -> None:
    payload = {
        "schema_version": 1,
        "shard": shard,
        "suite": "python",
        "tests": tests,
        "parse_errors": parse_errors or [],
    }
    (directory / f"{shard}.json").write_text(json.dumps(payload), encoding="utf-8")


def _four_unit_shards(directory: Path, failing_file: str) -> None:
    for shard in range(1, 5):
        tests = [{"file": "backend/tests/unit/test_ok.py", "seconds": 0.1, "outcome": "passed"}]
        if shard == 1:
            tests.append({"file": failing_file, "seconds": 0.2, "outcome": "failed"})
        _write_evidence(directory, f"backend-unit-shard-{shard}", tests)


def test_conclusive_when_every_failing_file_is_touched_by_an_admitted_pr(tmp_path: Path) -> None:
    """All unit shards present + attributed file -> conclusive implicated subset."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["backend/src/unrelated.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is True
    assert decision["reliable"] is True
    assert decision["implicated"] == [12]
    assert decision["notify"] == [12]
    assert decision["failed_jobs"] == ["backend-unit"]


def test_partial_match_is_inconclusive_and_notifies_everyone(tmp_path: Path) -> None:
    """One attributed file plus one unattributed file notifies all, blames none."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    with (evidence / "backend-unit-shard-2.json").open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    payload["tests"].append({"file": "backend/tests/unit/test_other.py", "seconds": 0.1, "outcome": "error"})
    (evidence / "backend-unit-shard-2.json").write_text(json.dumps(payload), encoding="utf-8")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["backend/src/x.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is False
    # The failure evidence is still real and trusted even though attribution is
    # not conclusive: the composition failure is recordable (FAR-3468).
    assert decision["reliable"] is True
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]
    assert "tests/unit/test_other.py" in decision["unattributed_files"]
    assert "not touched by any admitted PR" in decision["reason"]


def test_missing_shard_report_is_inconclusive(tmp_path: Path) -> None:
    """A missing matrix shard report makes the whole attribution inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    for shard in (1, 2, 3):
        _write_evidence(
            evidence,
            f"backend-unit-shard-{shard}",
            [{"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"}],
        )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert "missing train-evidence report" in decision["reason"]
    assert decision["notify"] == [12]


def test_parse_errors_and_empty_reports_are_inconclusive(tmp_path: Path) -> None:
    """Parse errors (including missing files) and empty reports are never conclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(evidence, "backend-unit-shard-2", [], parse_errors=["missing report: unit-shard-2.xml"])
    parsed = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert parsed["conclusive"] is False
    assert "parse error" in parsed["reason"]
    _write_evidence(evidence, "backend-unit-shard-2", [])
    empty = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert empty["conclusive"] is False
    assert "empty train-evidence report" in empty["reason"]


def test_empty_failed_jobs_is_inconclusive(tmp_path: Path) -> None:
    """An empty failed job list never yields a conclusive attribution."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="",
        admitted=[12],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert "empty or unavailable" in decision["reason"]
    assert not decision["implicated"]


def test_all_failed_jobs_are_parsed_and_non_test_jobs_block_conclusive(tmp_path: Path) -> None:
    """A later non-test job is not lost to greedy parsing and keeps it inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    for shard in range(1, 5):
        _write_evidence(
            evidence,
            f"integration-shard-{shard}",
            [{"file": "backend/tests/integration/test_a.py", "seconds": 0.1, "outcome": "failed"}] if shard == 1 else [{"file": "backend/tests/integration/test_a.py", "seconds": 0.1, "outcome": "passed"}],
        )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/integration/test_a.py"]},
        failed_jobs_raw="integration (failure), sonar (failure)",
        admitted=[12],
        blocked=False,
    )
    assert decision["failed_jobs"] == ["integration", "sonar"]
    assert decision["conclusive"] is False
    assert "sonar" in decision["reason"]
    assert decision["notify"] == [12]


def test_blocked_revalidation_is_not_treated_as_a_failure() -> None:
    """The revalidation-blocked path is inconclusive and blames nobody."""
    decision = triage.decide(
        report_dir=None,
        pr_files=None,
        failed_jobs_raw="",
        admitted=[12, 13],
        blocked=True,
    )
    assert decision["conclusive"] is False
    assert decision["reliable"] is False
    assert "revalidation was skipped" in decision["reason"]
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]


def test_cli_writes_decision_file(tmp_path: Path) -> None:
    """The CLI writes the decision JSON consumed by the workflow."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(json.dumps({"12": ["backend/tests/unit/test_a.py"]}), encoding="utf-8")
    out = tmp_path / "decision.json"
    code = triage.main(
        [
            "--evidence-dir",
            str(evidence),
            "--pr-files",
            str(pr_files),
            "--failed-jobs",
            "backend-unit (failure)",
            "--admitted",
            "12",
            "--blocked",
            "false",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    decision = json.loads(out.read_text(encoding="utf-8"))
    assert decision["conclusive"] is True
    assert decision["implicated"] == [12]


def test_parse_failed_jobs_handles_multiple_results() -> None:
    """Every comma-separated entry survives, regardless of result spelling."""
    parsed = triage.parse_failed_jobs("backend-unit (failure), bdd (timed_out), sonar-new-issues (cancelled)")
    assert parsed == ["backend-unit", "bdd", "sonar-new-issues"]


def test_parse_failed_jobs_strips_only_valid_trailing_result_suffix() -> None:
    """Only a trailing ASCII ``(result)`` suffix is removed from an entry."""
    parsed = triage.parse_failed_jobs("plain, weird), nested (a(b)), empty (), spaced\t(timed_out), a (x) (failure)")
    assert parsed == ["plain", "weird)", "nested (a(b))", "empty ()", "spaced", "a (x)"]


def test_resolve_within_accepts_path_inside_base(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    accepted = base / "pr_files.json"
    resolved = triage.resolve_within(str(accepted), (base,))
    assert resolved == accepted
    assert resolved.is_relative_to(base)


def test_resolve_within_rejects_parent_escape(tmp_path: Path) -> None:
    base = (tmp_path / "workspace").resolve()
    base.mkdir()
    escape = base / ".." / "escape.json"
    with pytest.raises(SystemExit, match="refusing path"):
        triage.resolve_within(str(escape), (base,))


def _isolated_tmp(monkeypatch, tmp_path: Path) -> Path:
    isolated_tmp = (tmp_path / "isolated_tmp").resolve()
    isolated_tmp.mkdir()
    monkeypatch.setattr(triage.tempfile, "gettempdir", lambda: str(isolated_tmp))
    return isolated_tmp


def test_main_rejects_pr_files_outside_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    allowed = _isolated_tmp(monkeypatch, tmp_path)
    escape = tmp_path / "escape_pr_files.json"
    escape.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit, match="refusing path"):
        triage.main(["--pr-files", str(escape), "--out", str(allowed / "decision.json")])


def test_main_rejects_evidence_dir_outside_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    allowed = _isolated_tmp(monkeypatch, tmp_path)
    escape = tmp_path / "escape_evidence"
    escape.mkdir()
    with pytest.raises(SystemExit, match="refusing path"):
        triage.main(["--evidence-dir", str(escape), "--out", str(allowed / "decision.json")])


def test_main_rejects_out_path_outside_allowed_bases(monkeypatch, tmp_path: Path) -> None:
    _isolated_tmp(monkeypatch, tmp_path)
    escape = tmp_path / "escape_decision.json"
    with pytest.raises(SystemExit, match="refusing path"):
        triage.main(["--out", str(escape)])
    assert not escape.exists()


def test_every_failed_job_must_record_a_failure_outcome(tmp_path: Path) -> None:
    """A failed job whose report is non-empty but all-passing keeps attribution inconclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(
        evidence,
        "frontend",
        [{"file": "frontend/src/__tests__/App.spec.ts", "seconds": 0.1, "outcome": "passed"}],
    )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["frontend/src/__tests__/App.spec.ts"]},
        failed_jobs_raw="backend-unit (failure), frontend (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is False
    assert not decision["implicated"]
    assert decision["notify"] == [12, 13]
    assert "frontend" in decision["reason"]
    assert "no recorded failed/error test outcome" in decision["reason"]


def test_mixed_failed_jobs_are_conclusive_when_each_has_failure_evidence(tmp_path: Path) -> None:
    """Every failed job recording a failure outcome still allows conclusive attribution."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    _write_evidence(
        evidence,
        "frontend",
        [{"file": "frontend/src/__tests__/App.spec.ts", "seconds": 0.1, "outcome": "error"}],
    )
    decision = triage.decide(
        report_dir=evidence,
        pr_files={
            "12": ["backend/tests/unit/test_a.py"],
            "13": ["frontend/src/__tests__/App.spec.ts"],
        },
        failed_jobs_raw="backend-unit (failure), frontend (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is True
    assert decision["implicated"] == [12, 13]
    assert decision["notify"] == [12, 13]


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / ".github" / "workflows" / "merge-queue.yml").exists():
            return parent
    raise RuntimeError("Could not find the repository root")


def _workflow_pr_files_fetch_block() -> str:
    workflow = (_repo_root() / ".github" / "workflows" / "merge-queue.yml").read_text(encoding="utf-8")
    start = workflow.index("# merge-train-pr-files-fetch:start")
    end = workflow.index("# merge-train-pr-files-fetch:end")
    return textwrap.dedent(workflow[start:end])


def _workflow_fingerprint_comments_fetch_block() -> str:
    workflow = (_repo_root() / ".github" / "workflows" / "merge-queue.yml").read_text(encoding="utf-8")
    start = workflow.index("# merge-train-fingerprint-comments-fetch:start")
    end = workflow.index("# merge-train-fingerprint-comments-fetch:end")
    return textwrap.dedent(workflow[start:end])


def _run_fetch_block_process(tmp_path: Path, modes: dict[str, str], outputs: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Execute the workflow's real changed-file fetch shell block with a fake gh."""
    bash = shutil.which("bash")
    if bash is None or shutil.which("jq") is None:
        pytest.skip("bash and jq are required to execute the workflow fetch block")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "has_slurp=0\n"
        "has_filter=0\n"
        'url=""\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        "    --slurp) has_slurp=1 ;;\n"
        "    --jq|--jq=*|-q|-q=*|--template|--template=*|-t|-t=*) has_filter=1 ;;\n"
        '    repos/*/pulls/*/files*) url="$arg" ;;\n'
        "  esac\n"
        "done\n"
        'if [ "$has_slurp" = 1 ] && [ "$has_filter" = 1 ]; then\n'
        "  echo 'the `--slurp` option is not supported with `--jq` or `--template`' >&2\n"
        "  exit 1\n"
        "fi\n"
        'rest="${url#repos/*/pulls/}"\n'
        'num="${rest%%/*}"\n'
        'mode=$(cat "$FAKE_GH_DIR/$num.mode")\n'
        'case "$mode" in\n'
        '  fail) echo "HTTP 500: Internal Server Error" >&2; exit 1 ;;\n'
        "  empty) exit 0 ;;\n"
        "  blank) printf '\\n'; exit 0 ;;\n"
        "  malformed) printf '[{\"filename\"'; exit 0 ;;\n"
        '  valid) cat "$FAKE_GH_DIR/$num.out" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    config_dir = tmp_path / "fake-gh-config"
    config_dir.mkdir()
    for num, mode in modes.items():
        (config_dir / f"{num}.mode").write_text(mode, encoding="utf-8")
    for num, output in outputs.items():
        (config_dir / f"{num}.out").write_text(output, encoding="utf-8")
    train_dir = tmp_path / "train"
    train_dir.mkdir()
    admitted = " ".join(sorted(modes))
    script = f"set -euo pipefail\nBLOCKED=false\nPREFLIGHT_FAST_FAIL=false\nREPO=owner/repo\nADMITTED_ARR=({admitted})\n" + _workflow_pr_files_fetch_block()
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["TRAIN_TMPDIR"] = str(train_dir)
    env["FAKE_GH_DIR"] = str(config_dir)
    result = subprocess.run([bash, "-c", script], env=env, check=False, capture_output=True, text=True, timeout=60)  # noqa: S603 - resolved bash executable and workflow-authored script
    assert result.returncode == 0, result.stderr
    return result


def _read_fetch_payload(tmp_path: Path) -> dict[str, Any]:
    payload = json.loads((tmp_path / "train" / "train_pr_files.json").read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _run_fetch_block(tmp_path: Path, modes: dict[str, str], outputs: dict[str, str]) -> dict[str, Any]:
    """Execute the fetch block and return the recorded per-PR changed-file map."""
    result = _run_fetch_block_process(tmp_path, modes, outputs)
    assert result.returncode == 0, result.stderr
    return _read_fetch_payload(tmp_path)


def _run_comments_fetch_block_process(tmp_path: Path, modes: dict[str, str], outputs: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Execute the workflow's real failure-fingerprint comments fetch block with a fake gh."""
    bash = shutil.which("bash")
    if bash is None or shutil.which("jq") is None:
        pytest.skip("bash and jq are required to execute the workflow comments fetch block")
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "has_slurp=0\n"
        "has_filter=0\n"
        'url=""\n'
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        "    --slurp) has_slurp=1 ;;\n"
        "    --jq|--jq=*|-q|-q=*|--template|--template=*|-t|-t=*) has_filter=1 ;;\n"
        '    repos/*/issues/*/comments*) url="$arg" ;;\n'
        "  esac\n"
        "done\n"
        'if [ "$has_slurp" = 1 ] && [ "$has_filter" = 1 ]; then\n'
        "  echo 'the `--slurp` option is not supported with `--jq` or `--template`' >&2\n"
        "  exit 1\n"
        "fi\n"
        'rest="${url#repos/*/issues/}"\n'
        'num="${rest%%/*}"\n'
        'mode=$(cat "$FAKE_GH_DIR/$num.mode")\n'
        'case "$mode" in\n'
        '  fail) echo "HTTP 500: Internal Server Error" >&2; exit 1 ;;\n'
        "  empty) exit 0 ;;\n"
        "  blank) printf '\\n'; exit 0 ;;\n"
        "  malformed) printf '[{\"user\"'; exit 0 ;;\n"
        '  valid) cat "$FAKE_GH_DIR/$num.out" ;;\n'
        "  *) exit 2 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    config_dir = tmp_path / "fake-gh-config"
    config_dir.mkdir()
    for num, mode in modes.items():
        (config_dir / f"{num}.mode").write_text(mode, encoding="utf-8")
    for num, output in outputs.items():
        (config_dir / f"{num}.out").write_text(output, encoding="utf-8")
    train_dir = tmp_path / "train"
    train_dir.mkdir()
    admitted = " ".join(sorted(modes))
    script = "set -euo pipefail\nREPO=owner/repo\n" + f'ADMITTED="{admitted}"\n' + _workflow_fingerprint_comments_fetch_block()
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["TRAIN_TMPDIR"] = str(train_dir)
    env["FAKE_GH_DIR"] = str(config_dir)
    result = subprocess.run([bash, "-c", script], env=env, check=False, capture_output=True, text=True, timeout=60)  # noqa: S603 - resolved bash executable and workflow-authored script
    assert result.returncode == 0, result.stderr
    return result


def _read_comments_payload(tmp_path: Path) -> list[Any]:
    payload = json.loads((tmp_path / "train" / "train_fingerprint_comments.json").read_text(encoding="utf-8"))
    assert isinstance(payload, list)
    return payload


def _run_triage_cli(tmp_path: Path, evidence: Path, pr_files_map: dict[str, Any], admitted: str) -> dict[str, Any]:
    pr_files = tmp_path / "pr_files.json"
    pr_files.write_text(json.dumps(pr_files_map), encoding="utf-8")
    out = tmp_path / "decision.json"
    helper = _repo_root() / ".github" / "scripts" / "merge_train_triage.py"
    result = subprocess.run(  # noqa: S603 - sys.executable and fixed argv
        [
            sys.executable,
            str(helper),
            "--evidence-dir",
            str(evidence),
            "--pr-files",
            str(pr_files),
            "--failed-jobs",
            "backend-unit (failure)",
            "--admitted",
            admitted,
            "--blocked",
            "false",
            "--out",
            str(out),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_unknown_changed_files_is_inconclusive_and_notifies_whole_batch(tmp_path: Path) -> None:
    """A null, malformed, missing or non-list entry is unknown, never 'no files'."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    bad_values: list[Any] = [None, "unknown", {"files": []}, [123]]
    for bad in bad_values:
        decision = triage.decide(
            report_dir=evidence,
            pr_files={"12": bad, "13": ["backend/tests/unit/test_a.py"]},
            failed_jobs_raw="backend-unit (failure)",
            admitted=[12, 13],
            blocked=False,
        )
        assert decision["conclusive"] is False
        # Failing PR changed files affect blame only: the failure is reliable.
        assert decision["reliable"] is True
        assert not decision["implicated"]
        assert decision["notify"] == [12, 13]
        assert "changed-file list is unknown" in decision["reason"]
        assert decision["failing_files"] == ["tests/unit/test_a.py"]
    missing = triage.decide(
        report_dir=evidence,
        pr_files={"13": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert missing["conclusive"] is False
    assert not missing["implicated"]
    assert missing["notify"] == [12, 13]


def test_genuinely_empty_changed_files_array_is_preserved(tmp_path: Path) -> None:
    """A real empty files array is a valid list and does not poison attribution."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    decision = triage.decide(
        report_dir=evidence,
        pr_files={"12": [], "13": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert decision["conclusive"] is True
    assert decision["implicated"] == [13]
    assert decision["notify"] == [13]


def test_workflow_fetch_failure_forces_whole_batch_unknown_decision(tmp_path: Path) -> None:
    """Execute the real workflow fetch shell + triage helper on API failure, empty, blank and malformed output."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    expected_reasons = {"fail": "HTTP 500", "empty": "empty response", "blank": "parse", "malformed": "parse"}
    for mode, expected_reason in expected_reasons.items():
        case_dir = tmp_path / mode
        case_dir.mkdir()
        result = _run_fetch_block_process(
            case_dir,
            modes={"12": mode, "13": "valid"},
            outputs={"13": '[[{"filename":"backend/tests/unit/test_a.py"}]]'},
        )
        assert result.returncode == 0
        assert "::warning::" in result.stdout
        assert "PR #12" in result.stdout
        assert expected_reason in result.stdout
        payload = _read_fetch_payload(case_dir)
        assert payload["12"] is None
        assert payload["13"] == ["backend/tests/unit/test_a.py"]
        decision = _run_triage_cli(case_dir, evidence, payload, "12 13")
        assert decision["conclusive"] is False
        assert not decision["implicated"]
        assert decision["notify"] == [12, 13]
        assert "changed-file list is unknown" in decision["reason"]


def test_workflow_fingerprint_comments_preserves_valid_bot_comments(tmp_path: Path) -> None:
    """Valid bot-authored comment pages are parsed (an empty page stays empty) with no warning."""
    result = _run_comments_fetch_block_process(
        tmp_path,
        modes={"12": "valid", "13": "valid"},
        outputs={
            "12": '[[{"user":{"login":"github-actions[bot]"},"body":"merge-train-failure-fingerprint: marker","created_at":"2026-01-01T00:00:00Z"},{"user":{"login":"human"},"body":"ignore me","created_at":"2026-01-01T00:00:00Z"}]]',
            "13": "[[]]",
        },
    )
    assert result.returncode == 0
    assert "::warning::" not in result.stdout
    comments = _read_comments_payload(tmp_path)
    assert comments == [{"body": "merge-train-failure-fingerprint: marker", "created_at": "2026-01-01T00:00:00Z"}]


def test_workflow_fingerprint_comments_empty_response_warns_and_fails_open(tmp_path: Path) -> None:
    """Empty, blank, malformed or failed comment reads warn loudly and fail open (allow revalidation)."""
    expected_reasons = {"fail": "HTTP 500", "empty": "empty response", "blank": "parse", "malformed": "parse"}
    for mode, expected_reason in expected_reasons.items():
        case_dir = tmp_path / mode
        case_dir.mkdir()
        result = _run_comments_fetch_block_process(case_dir, modes={"12": mode}, outputs={})
        assert result.returncode == 0
        assert "::warning::" in result.stdout
        assert "PR #12" in result.stdout
        assert expected_reason in result.stdout
        assert "allowing revalidation" in result.stdout
        assert not _read_comments_payload(case_dir)


def test_workflow_fetch_preserves_a_genuine_empty_files_array(tmp_path: Path) -> None:
    """A successful fetch returning [] stays [] and attribution remains conclusive."""
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _four_unit_shards(evidence, "backend/tests/unit/test_a.py")
    payload = _run_fetch_block(
        tmp_path,
        modes={"12": "valid", "13": "valid"},
        outputs={"12": "[]", "13": '[[{"filename":"backend/tests/unit/test_a.py"}]]'},
    )
    assert isinstance(payload["12"], list)
    assert not payload["12"]
    assert payload["13"] == ["backend/tests/unit/test_a.py"]
    decision = _run_triage_cli(tmp_path, evidence, payload, "12 13")
    assert decision["conclusive"] is True
    assert decision["implicated"] == [13]
    assert decision["notify"] == [13]


def test_workflow_fetch_flattens_single_and_multi_page_gh_slurp_pages(tmp_path: Path) -> None:
    """`gh --paginate --slurp` page arrays (`[[...]]` / `[[...],[...]]`) flatten to filenames."""
    result = _run_fetch_block_process(
        tmp_path,
        modes={"12": "valid", "13": "valid"},
        outputs={
            "12": '[[{"filename":"backend/a.py"},{"filename":"frontend/b.ts"}]]',
            "13": '[[{"filename":"backend/c.py"}],[{"filename":"backend/d.py"},{"filename":"frontend/e.vue"}]]',
        },
    )
    assert result.returncode == 0
    assert "::warning::" not in result.stdout
    payload = _read_fetch_payload(tmp_path)
    assert payload["12"] == ["backend/a.py", "frontend/b.ts"]
    assert payload["13"] == ["backend/c.py", "backend/d.py", "frontend/e.vue"]


def test_workflow_fetch_preserves_an_empty_page_array_as_empty_files(tmp_path: Path) -> None:
    """A paginated response with an empty page (`[[]]`) still yields a valid empty list."""
    result = _run_fetch_block_process(
        tmp_path,
        modes={"12": "valid"},
        outputs={"12": "[[]]"},
    )
    assert result.returncode == 0
    assert "::warning::" not in result.stdout
    payload = _read_fetch_payload(tmp_path)
    assert isinstance(payload["12"], list)
    assert not payload["12"]


def test_workflow_fetch_failure_warning_carries_the_underlying_reason(tmp_path: Path) -> None:
    """A retrieval failure warns with the gh stderr reason (bounded) and records null."""
    result = _run_fetch_block_process(
        tmp_path,
        modes={"12": "fail", "13": "valid"},
        outputs={"13": '[[{"filename":"backend/tests/unit/test_a.py"}]]'},
    )
    assert result.returncode == 0
    assert "::warning::" in result.stdout
    assert "PR #12" in result.stdout
    assert "HTTP 500: Internal Server Error" in result.stdout
    payload = _read_fetch_payload(tmp_path)
    assert payload["12"] is None
    assert payload["13"] == ["backend/tests/unit/test_a.py"]


def test_workflow_fetch_rejects_unexpected_response_shape_with_a_warning(tmp_path: Path) -> None:
    """A response that is not an array of pages/files is warned about and recorded as null."""
    result = _run_fetch_block_process(
        tmp_path,
        modes={"12": "valid"},
        outputs={"12": '[{"filename":"backend/tests/unit/test_a.py"}]'},
    )
    assert result.returncode == 0
    assert "::warning::" in result.stdout
    assert "PR #12" in result.stdout
    assert "parse" in result.stdout.lower()
    payload = _read_fetch_payload(tmp_path)
    assert payload["12"] is None


def test_reliability_is_false_for_infrastructure_missing_and_unreliable_evidence(tmp_path: Path) -> None:
    """Infrastructure/missing/unreliable evidence is NEVER reliable (never recorded)."""
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    for shard in (1, 2, 3):
        _write_evidence(
            incomplete,
            f"backend-unit-shard-{shard}",
            [{"file": "backend/tests/unit/test_a.py", "seconds": 0.1, "outcome": "failed"}],
        )
    missing = triage.decide(
        report_dir=incomplete,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert missing["reliable"] is False
    assert "missing train-evidence report" in missing["reason"]

    empty_failed_jobs = triage.decide(
        report_dir=None,
        pr_files=None,
        failed_jobs_raw="",
        admitted=[12],
        blocked=False,
    )
    assert empty_failed_jobs["reliable"] is False

    parse_error_dir = tmp_path / "parse_error"
    parse_error_dir.mkdir()
    _four_unit_shards(parse_error_dir, "backend/tests/unit/test_a.py")
    _write_evidence(parse_error_dir, "backend-unit-shard-2", [], parse_errors=["missing report: unit-shard-2.xml"])
    parse_error = triage.decide(
        report_dir=parse_error_dir,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert parse_error["reliable"] is False

    empty_report_dir = tmp_path / "empty_report"
    empty_report_dir.mkdir()
    _four_unit_shards(empty_report_dir, "backend/tests/unit/test_a.py")
    _write_evidence(empty_report_dir, "backend-unit-shard-2", [])
    empty_report = triage.decide(
        report_dir=empty_report_dir,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure)",
        admitted=[12],
        blocked=False,
    )
    assert empty_report["reliable"] is False

    # A non-test failing job (e.g. sonar / a cancelled or timed-out job with no
    # test evidence) is infrastructure/unexplained, not a reliable test failure.
    non_test_dir = tmp_path / "non_test_job"
    non_test_dir.mkdir()
    _four_unit_shards(non_test_dir, "backend/tests/unit/test_a.py")
    non_test = triage.decide(
        report_dir=non_test_dir,
        pr_files={"12": ["backend/tests/unit/test_a.py"]},
        failed_jobs_raw="backend-unit (failure), sonar (failure)",
        admitted=[12],
        blocked=False,
    )
    assert non_test["reliable"] is False
    assert "without test-level evidence" in non_test["reason"]

    # A failed test job whose report has no failed/error outcome is unexplained.
    no_failure_dir = tmp_path / "no_failure_outcome"
    no_failure_dir.mkdir()
    _four_unit_shards(no_failure_dir, "backend/tests/unit/test_a.py")
    _write_evidence(
        no_failure_dir,
        "frontend",
        [{"file": "frontend/src/__tests__/App.spec.ts", "seconds": 0.1, "outcome": "passed"}],
    )
    no_failure = triage.decide(
        report_dir=no_failure_dir,
        pr_files={"12": ["backend/tests/unit/test_a.py"], "13": ["frontend/src/__tests__/App.spec.ts"]},
        failed_jobs_raw="backend-unit (failure), frontend (failure)",
        admitted=[12, 13],
        blocked=False,
    )
    assert no_failure["reliable"] is False
    assert "no recorded failed/error test outcome" in no_failure["reason"]


def test_merge_queue_never_combines_gh_slurp_with_jq_or_template() -> None:
    """gh 2.76 rejects `--slurp` with `--jq`/`--template`; no workflow call may combine them."""
    workflow = (_repo_root() / ".github" / "workflows" / "merge-queue.yml").read_text(encoding="utf-8")
    normalized = workflow.replace("\r\n", "\n").replace("\\\n", " ")
    violations: list[str] = []
    for line in normalized.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "gh api" not in stripped:
            continue
        tokens = stripped.split()
        if "--slurp" not in tokens:
            continue
        has_filter = any(token in {"--jq", "-q", "--template", "-t"} or token.startswith(("--jq=", "-q=", "--template=", "-t=")) for token in tokens)
        if has_filter:
            violations.append(stripped)
    assert not violations, "gh api combines --slurp with --jq/--template (rejected by gh 2.76):\n" + "\n".join(violations)
