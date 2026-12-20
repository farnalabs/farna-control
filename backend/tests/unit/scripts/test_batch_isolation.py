"""Executable tests for bounded targeted failure isolation and healthy recomposition (FAR-3476)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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


isolation = _load("batch_isolation.py")
runner_module = _load("batch_isolation_runner.py")
batch_state = isolation.batch_state

BASE = "a" * 40
BATCH_HEAD = "b" * 40
COMPOSITION = "c" * 64
FAILING_FILE = "backend/tests/unit/test_example.py"


def _sources(count: int, *, start: int = 101) -> list[dict[str, Any]]:
    return [{"number": start + index, "head_sha": f"{index + 1:040x}"} for index in range(count)]


def _run(
    *,
    sources: list[dict[str, Any]] | None = None,
    run_subset: Any = None,
    failing_files: list[str] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    if sources is None:
        sources = _sources(8)
    if run_subset is None:

        def run_subset(request: dict[str, Any]) -> dict[str, Any]:
            return {"outcome": "failed" if 103 in request["subset"] else "passed"}

    kwargs: dict[str, Any] = {
        "base_sha": BASE,
        "batch_head": BATCH_HEAD,
        "composition_fingerprint": COMPOSITION,
        "sources": sources,
        "failing_files": failing_files or [FAILING_FILE],
        "run_subset": run_subset,
        "batch_id": "batch-1",
        "session_id": "iso-1",
    }
    kwargs.update(overrides)
    return isolation.run_isolation(**kwargs)


def _state_with_batch(sources: list[dict[str, Any]]) -> dict[str, Any]:
    state = batch_state.initial_manifest()
    batch_state.reserve_sources(state, "batch-1", base_sha=BASE, sources=sources)
    batch_state.record_validation_attempt(state, "batch-1", "attempt-1", outcome="started", head_sha=BATCH_HEAD)
    return state


# --- bounded targeted evidence ----------------------------------------------


def test_evidence_rejects_empty_wildcard_escaping_and_non_test_inputs() -> None:
    for bad in (
        {"failing_files": []},
        {"failing_files": ["backend/tests/unit/*.py"]},
        {"failing_files": ["../secret/test_x.py"]},
        {"failing_files": ["/abs/backend/tests/unit/test_x.py"]},
        {"failing_files": ["backend/src/farna/example.py"]},
        {"failing_files": ["backend/tests/unit/test_x.py"] * 1 + [f"backend/tests/unit/test_{i}.py" for i in range(25)]},
    ):
        with pytest.raises(isolation.IsolationError):
            isolation.validate_failing_evidence(bad)


def test_evidence_normalises_and_deduplicates_targeted_files() -> None:
    normalised = isolation.validate_failing_evidence({"failing_files": ["backend/tests/unit/test_b.py", "./backend/tests/unit/test_a.py", "backend/tests/unit/test_b.py"]})
    assert normalised["failing_files"] == ["backend/tests/unit/test_a.py", "backend/tests/unit/test_b.py"]


def test_targeted_plan_runs_only_failing_files_never_full_suite() -> None:
    plan = isolation.build_targeted_test_plan(["backend/tests/unit/test_b.py", "frontend/src/__tests__/Badge.spec.ts"])
    assert plan["full_suite"] is False
    assert plan["bounded"] is True
    assert plan["files"] == ["backend/tests/unit/test_b.py", "frontend/src/__tests__/Badge.spec.ts"]
    assert plan["backend_files"] == ["tests/unit/test_b.py"]
    assert plan["frontend_files"] == ["src/__tests__/Badge.spec.ts"]
    assert len(plan["commands"]) == 2
    backend_argv = plan["commands"][0]["argv"]
    frontend_argv = plan["commands"][1]["argv"]
    assert "pytest" in backend_argv
    assert "tests/unit/test_b.py" in backend_argv
    assert "--maxfail=20" in backend_argv
    assert "vitest" in frontend_argv
    assert "src/__tests__/Badge.spec.ts" in frontend_argv
    assert "--bail=20" in frontend_argv
    for command in plan["commands"]:
        assert any(part.endswith((".py", ".ts")) for part in command["argv"])


def test_single_source_failure_is_broken_without_spending_a_split_run() -> None:
    calls: list[dict[str, Any]] = []
    result = _run(
        sources=_sources(1),
        run_subset=lambda request: calls.append(request) or {"outcome": "passed"},
    )
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [101]
    assert not calls
    assert not result["attempts"]


# --- broken member isolated from 8 ------------------------------------------


def test_broken_member_is_isolated_from_eight_with_targeted_halves() -> None:
    requests: list[dict[str, Any]] = []

    def runner(request: dict[str, Any]) -> dict[str, Any]:
        requests.append(request)
        return {"outcome": "failed" if 103 in request["subset"] else "passed"}

    result = _run(run_subset=runner)
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [103]
    assert len(result["healthy"]) == 7
    assert 103 not in result["healthy"]
    assert result["parked"] == [103]
    assert result["member_outcomes"]["103"] == "broken"
    assert all(value == "healthy" for number, value in result["member_outcomes"].items() if number != "103")
    assert len(requests) == 6
    assert len(result["attempts"]) == 6
    assert not any(len(request["subset"]) == 8 for request in requests)
    for request in requests:
        assert request["failing_files"] == [FAILING_FILE]
        assert request["plan"]["files"] == [FAILING_FILE]
        assert request["plan"]["full_suite"] is False
        assert not request["failing_tests"]


def test_broken_member_in_newer_half_is_isolated() -> None:
    result = _run(run_subset=lambda request: {"outcome": "failed" if 108 in request["subset"] else "passed"})
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [108]
    assert result["member_outcomes"]["108"] == "broken"
    assert len(result["healthy"]) == 7


def test_two_broken_members_are_each_isolated_from_eight() -> None:
    def runner(request: dict[str, Any]) -> dict[str, Any]:
        return {"outcome": "failed" if {103, 107}.intersection(request["subset"]) else "passed"}

    result = _run(run_subset=runner)
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [103, 107]
    assert len(result["healthy"]) == 6
    assert result["member_outcomes"]["103"] == "broken"
    assert result["member_outcomes"]["107"] == "broken"


# --- healthy recomposition and parking without re-admission -----------------


def test_healthy_sources_recompose_and_parked_revision_is_never_readmitted() -> None:
    result = _run(run_subset=lambda request: {"outcome": "failed" if 103 in request["subset"] else "passed"})
    state = _state_with_batch(_sources(8))
    transition = isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert transition["status"] == batch_state.BATCH_PARTITIONED
    assert transition["partitioned"] is True
    batch = state["batches"]["batch-1"]
    assert batch["status"] == batch_state.BATCH_PARTITIONED
    states = {source["number"]: source["state"] for source in batch["sources"]}
    assert states[103] == batch_state.SOURCE_PARKED
    assert all(states[number] == batch_state.SOURCE_RELEASED for number in states if number != 103)

    parked_reason = batch_state.exclusion_reason(state, number=103, head_sha=f"{3:040x}")
    assert "parked" in str(parked_reason)
    assert batch_state.exclusion_reason(state, number=102, head_sha=f"{2:040x}") is None
    assert batch_state.exclusion_reason(state, number=103) is not None

    healthy_sources = [source for source in _sources(8) if source["number"] != 103]
    batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=healthy_sources)
    assert state["batches"]["batch-2"]["status"] == batch_state.BATCH_ACTIVE

    with pytest.raises(batch_state.BatchStateError, match="parked"):
        batch_state.reserve_sources(state, "batch-3", base_sha=BASE, sources=[{"number": 103, "head_sha": f"{3:040x}"}])
    # A newer head on the same source PR is new work and may be reserved fresh.
    batch_state.reserve_sources(state, "batch-4", base_sha=BASE, sources=[{"number": 103, "head_sha": "f" * 40}])
    assert state["batches"]["batch-4"]["status"] == batch_state.BATCH_ACTIVE

    with pytest.raises(batch_state.BatchStateError, match="partitioned"):
        batch_state.record_landing(state, "batch-1", landing_commit="d" * 40, approver="merge-queue")
    with pytest.raises(batch_state.BatchStateError):
        batch_state.mark_parked(state, "batch-1", reason="cannot overwrite partition")


def test_released_healthy_revision_can_be_reserved_in_new_batch_and_partition_has_artefact_abandoned() -> None:
    sources = _sources(4)
    result = _run(
        sources=sources,
        run_subset=lambda request: {"outcome": "failed" if 102 in request["subset"] else "passed"},
    )
    state = _state_with_batch(sources)
    batch_state.register_artefact(state, 900, head_sha=BATCH_HEAD, batch_id="batch-1")
    isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert state["artefacts"]["900"]["status"] == batch_state.ARTEFACT_ABANDONED
    assert batch_state.exclusion_reason(state, number=101, head_sha=f"{1:040x}") is None
    batch_state.reserve_sources(
        state,
        "batch-2",
        base_sha=BASE,
        sources=[source for source in sources if source["number"] != 102],
    )
    assert [source["number"] for source in state["batches"]["batch-2"]["sources"]] == [101, 103, 104]


# --- interaction detection --------------------------------------------------


def test_both_halves_passing_is_an_interaction_and_blames_neither() -> None:
    requests: list[dict[str, Any]] = []
    result = _run(
        sources=_sources(4),
        run_subset=lambda request: requests.append(request) or {"outcome": "passed"},
    )
    assert result["classification"] == isolation.CLASSIFICATION_INTERACTION
    assert result["interactions"] == [[101, 102, 103, 104]]
    assert not result["broken"]
    assert not result["healthy"]
    assert not result["unresolved"]
    assert result["parked"] == [101, 102, 103, 104]
    assert all(value == "interaction" for value in result["member_outcomes"].values())
    assert "interaction" in result["reason"]
    assert "neither is blamed" in result["reason"]
    assert len(requests) == 2

    state = _state_with_batch(_sources(4))
    isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_PARKED
    assert all(source["state"] == batch_state.SOURCE_PARKED for source in state["batches"]["batch-1"]["sources"])
    with pytest.raises(batch_state.BatchStateError, match="parked"):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=[{"number": 101, "head_sha": f"{1:040x}"}])
    batch_state.reserve_sources(state, "batch-3", base_sha=BASE, sources=[{"number": 101, "head_sha": "f" * 40}])
    assert state["batches"]["batch-3"]["status"] == batch_state.BATCH_ACTIVE


def test_interaction_in_one_half_parks_that_half_and_releases_the_healthy_half() -> None:
    sources = _sources(4)

    def runner(request: dict[str, Any]) -> dict[str, Any]:
        subset = request["subset"]
        if subset == [101, 102]:
            return {"outcome": "failed"}
        return {"outcome": "passed"}

    result = _run(sources=sources, run_subset=runner)
    assert result["classification"] == isolation.CLASSIFICATION_INTERACTION
    assert result["member_outcomes"] == {
        "101": "interaction",
        "102": "interaction",
        "103": "healthy",
        "104": "healthy",
    }
    assert result["parked"] == [101, 102]
    assert result["healthy"] == [103, 104]


# --- budget exhaustion and hook ---------------------------------------------


def test_budget_exhaustion_stops_work_before_more_splits_and_parks_unresolved() -> None:
    calls: list[list[int]] = []

    def runner(request: dict[str, Any]) -> dict[str, Any]:
        calls.append(list(request["subset"]))
        return {"outcome": "failed"}

    result = _run(
        sources=_sources(4),
        run_subset=runner,
        max_split_runs=1,
    )
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert len(calls) == 1
    assert len(result["attempts"]) == 1
    assert result["unresolved"] == [101, 102, 103, 104]
    assert result["parked"] == [101, 102, 103, 104]
    assert result["budget"]["limit"] == 1
    assert result["budget"]["consumed"] == 1
    assert result["budget"]["stopped"] is True
    assert result["budget"]["exhausted"] is True
    assert "budget exhausted" in result["reason"]

    state = _state_with_batch(_sources(4))
    isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_PARKED
    with pytest.raises(batch_state.BatchStateError, match="parked"):
        batch_state.reserve_sources(state, "batch-2", base_sha=BASE, sources=[{"number": 101, "head_sha": f"{1:040x}"}])


def test_budget_exhaustion_after_partial_conclusion_releases_healthy_and_parks_unresolved() -> None:
    calls: list[list[int]] = []

    def runner(request: dict[str, Any]) -> dict[str, Any]:
        calls.append(list(request["subset"]))
        return {"outcome": "failed" if 101 in request["subset"] else "passed"}

    result = _run(
        sources=_sources(4),
        run_subset=runner,
        max_split_runs=3,
    )
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert len(calls) == 3
    assert result["broken"] == [101]
    assert result["healthy"] == [102]
    assert result["unresolved"] == [103, 104]
    assert result["parked"] == [101, 103, 104]
    assert result["attempts"][-1]["outcome"] == "passed"

    state = _state_with_batch(_sources(4))
    isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert state["batches"]["batch-1"]["status"] == batch_state.BATCH_PARTITIONED
    states = {source["number"]: source["state"] for source in state["batches"]["batch-1"]["sources"]}
    assert states == {
        101: batch_state.SOURCE_PARKED,
        102: batch_state.SOURCE_RELEASED,
        103: batch_state.SOURCE_PARKED,
        104: batch_state.SOURCE_PARKED,
    }


@pytest.mark.parametrize(
    "hook",
    [
        lambda **payload: False,
        lambda **payload: {"allow": False, "reason": "rolling ledger cap"},
        lambda **payload: {"verdict": "block", "reasons": "over budget"},
        lambda **payload: {"verdict": "unknown", "reason": "accounting unknown"},
        lambda **payload: "stop",
    ],
    ids=["false", "allow-false", "block-verdict", "unknown-verdict", "stop-string"],
)
def test_budget_hook_stops_before_any_split_runs(hook: Any) -> None:
    payloads: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    def wrapped(**payload: Any) -> Any:
        payloads.append(payload)
        return hook(**payload)

    result = _run(
        run_subset=lambda request: calls.append(request) or {"outcome": "failed"},
        budget_hook=wrapped,
    )
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert not calls
    assert not result["attempts"]
    assert result["budget"]["stopped"] is True
    assert len(payloads) == 1
    assert payloads[0]["kind"] == "isolation_split"
    assert payloads[0]["session_id"] == "iso-1"
    assert result["parked"] == [101, 102, 103, 104, 105, 106, 107, 108]
    assert "budget hook stopped isolation" in result["reason"]


def test_budget_hook_exception_or_unknown_decision_fails_closed() -> None:
    def broken_hook(**payload: Any) -> Any:
        raise RuntimeError("ledger unavailable")

    result = _run(run_subset=lambda request: {"outcome": "failed"}, budget_hook=broken_hook)
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert not result["attempts"]
    assert "ledger unavailable" in result["reason"]

    unknown = _run(
        sources=_sources(4),
        run_subset=lambda request: {"outcome": "failed"},
        budget_hook=lambda **payload: {"unexpected": True},
    )
    assert unknown["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert not unknown["attempts"]


def test_budget_exhaustion_works_without_separate_cost_ledger_module(tmp_path: Path) -> None:
    hook = isolation.make_rolling_cost_ledger_hook(
        ledger_state=tmp_path / "ledger.json",
        config_path=tmp_path / "config.json",
        script_dir=tmp_path,
    )
    assert hook is None
    result = _run(
        sources=_sources(4),
        run_subset=lambda request: {"outcome": "failed"},
        max_split_runs=0,
    )
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert not result["attempts"]
    assert result["budget"]["limit"] == 0


# --- durable state validation / idempotency ---------------------------------


def test_isolation_record_is_idempotent_and_never_rewrites_a_different_result() -> None:
    result = _run(sources=_sources(4), run_subset=lambda request: {"outcome": "failed" if 102 in request["subset"] else "passed"})
    state = _state_with_batch(_sources(4))
    first = isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert first["changed"] is True
    revision = state["revision"]
    repeat = isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    assert repeat["changed"] is False
    assert state["revision"] == revision
    different = dict(result)
    different["reason"] = "a different reason"
    with pytest.raises(batch_state.BatchStateError):
        isolation.apply_isolation_to_state(state, batch_id="batch-1", result=different)


def test_isolation_cannot_be_recorded_after_authority_transfer_or_with_invalid_member_outcomes() -> None:
    sources = _sources(2)
    result = _run(sources=sources, run_subset=lambda request: {"outcome": "failed" if 101 in request["subset"] else "passed"})
    state = _state_with_batch(sources)
    batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")
    with pytest.raises(batch_state.BatchStateError, match="authority has already transferred"):
        isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)

    clean = _state_with_batch(sources)
    bad = dict(result)
    bad["member_outcomes"] = {"101": "healthy", "102": "healthy"}
    with pytest.raises(batch_state.ManifestInvalidError):
        isolation.apply_isolation_to_state(clean, batch_id="batch-1", result=bad)

    missing = dict(result)
    missing["member_outcomes"] = {"101": "broken"}
    with pytest.raises(batch_state.ManifestInvalidError):
        isolation.apply_isolation_to_state(clean, batch_id="batch-1", result=missing)


def test_partitioned_batch_refuses_transfer_and_cleanup_accepts_partition() -> None:
    source = Path(__file__).resolve().parents[4] / ".github" / "scripts" / "batch_pr.py"
    assert source.is_file()
    assert "BATCH_PARTITIONED" in source.read_text(encoding="utf-8")
    result = _run(
        sources=_sources(2),
        run_subset=lambda request: {"outcome": "failed" if 101 in request["subset"] else "passed"},
    )
    state = _state_with_batch(_sources(2))
    isolation.apply_isolation_to_state(state, batch_id="batch-1", result=result)
    with pytest.raises(batch_state.BatchStateError, match="only an active batch can transfer"):
        batch_state.record_authority_transfer(state, "batch-1", batch_head=BATCH_HEAD, transferred_at="2026-12-19T12:00:00Z")


# --- CLI --------------------------------------------------------------------


def test_cli_run_uses_targeted_outcomes_and_writes_result(tmp_path: Path) -> None:
    sources = _sources(4)
    sources_file = tmp_path / "sources.json"
    evidence_file = tmp_path / "evidence.json"
    outcomes_file = tmp_path / "outcomes.json"
    out_file = tmp_path / "result.json"
    sources_file.write_text(json.dumps(sources), encoding="utf-8")
    evidence_file.write_text(json.dumps({"failing_files": [FAILING_FILE]}), encoding="utf-8")
    outcomes_file.write_text(
        json.dumps({"101,102": "failed", "103,104": "passed", "101": "failed", "102": "passed"}),
        encoding="utf-8",
    )
    script = Path(isolation.__file__)
    proc = subprocess.run(  # noqa: S603 - fixed argv against the repo script under test
        [
            sys.executable,
            str(script),
            "run",
            "--sources",
            str(sources_file),
            "--evidence",
            str(evidence_file),
            "--base-sha",
            BASE,
            "--batch-head",
            BATCH_HEAD,
            "--composition-fingerprint",
            COMPOSITION,
            "--session-id",
            "iso-cli",
            "--batch-id",
            "batch-cli",
            "--outcomes",
            str(outcomes_file),
            "--max-split-runs",
            "4",
            "--out",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(out_file.read_text(encoding="utf-8"))
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [101]
    assert result["healthy"] == [102, 103, 104]
    assert result["budget"]["consumed"] == 4


def test_cli_validate_evidence_rejects_unsafe_test_path() -> None:
    proc = subprocess.run(  # noqa: S603 - fixed argv against the repo script under test
        [
            sys.executable,
            str(Path(isolation.__file__)),
            "validate-evidence",
            "--failing-files",
            "backend/tests/unit/*.py",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 1
    assert "wildcard" in proc.stderr


def test_runner_rejects_incomplete_request_without_running_anything(tmp_path: Path) -> None:
    result = runner_module.execute_request({"base_sha": "", "sources": [], "plan": {}}, repo_root=tmp_path)
    assert result["outcome"] == "indeterminate"
    assert "incomplete" in result["detail"]


def test_runner_rejects_malformed_base_sha_without_creating_a_worktree(tmp_path: Path) -> None:
    result = runner_module.execute_request({"base_sha": "HEAD; rm -rf /", "sources": [{"number": 101}], "plan": {"files": [FAILING_FILE]}}, repo_root=tmp_path)
    assert result["outcome"] == "indeterminate"
    assert "base_sha" in result["detail"]
    assert not any(tmp_path.iterdir())


def test_runner_rejects_plan_commands_outside_the_bounded_suites(tmp_path: Path) -> None:
    malicious_plan = {
        "files": [FAILING_FILE],
        "commands": [{"cwd": "backend", "argv": ["sh", "-c", "cat /etc/passwd"]}],
    }
    result = runner_module._run_plan(tmp_path, malicious_plan, repo_root=tmp_path, timeout=5)
    assert result["outcome"] == "indeterminate"
    assert "outside the bounded suites" in result["detail"]


def _write_fake_farna(backend_root: Path, marker: str) -> Path:
    package = backend_root / "src" / "farna"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    return backend_root


def test_backend_pythonpath_prepends_composed_src_and_preserves_existing_entries(tmp_path: Path) -> None:
    backend = tmp_path / "worktree" / "backend"
    composed = str((backend / "src").resolve())
    existing = os.pathsep.join(["", str(tmp_path / "other"), composed])
    value = runner_module._backend_pythonpath(backend, existing)
    assert value.split(os.pathsep) == [composed, str(tmp_path / "other")]


def test_backend_targeted_plan_imports_composed_worktree_src_not_workspace_editable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = tmp_path / "workspace"
    worktree = tmp_path / "worktree"
    wrong_backend = _write_fake_farna(repo_root / "backend", "main-checkout")
    right_backend = _write_fake_farna(worktree / "backend", "composed-worktree")
    (wrong_backend / ".venv").mkdir()
    stale_site = tmp_path / "workspace-venv-site"
    stale_site.mkdir()
    stale_pth = stale_site / "stale_editable.pth"
    stale_pth.write_text(str((wrong_backend / "src").resolve()) + "\n", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    probe = "import site, sys; site.addsitedir(sys.argv[1]); import farna; print(farna.MARKER); raise SystemExit(0 if farna.MARKER == 'composed-worktree' else 1)"
    fake_uv = bindir / "uv"
    fake_uv.write_text(
        f"""#!{sys.executable}
import subprocess
import sys

probe = {probe!r}
raise SystemExit(subprocess.run([sys.executable, "-S", "-c", probe, {str(stale_site)!r}]).returncode)
""",
        encoding="utf-8",
    )
    fake_uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("ISOLATION_BACKEND_ENV", raising=False)

    env = runner_module._command_env("backend", right_backend, repo_root)
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str((right_backend / "src").resolve())

    files = [FAILING_FILE]
    argv = runner_module._expected_command_argv("backend", files)
    assert argv is not None
    plan = {"files": files, "commands": [{"cwd": "backend", "argv": argv}]}
    result = runner_module._run_plan(worktree, plan, repo_root=repo_root, timeout=30)
    assert result["outcome"] == "passed"

    # Control: without the composed-src PYTHONPATH the simulated stale workspace
    # editable install resolves farna from the main checkout, so the assertion
    # above is not vacuous.
    control_env = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    control = subprocess.run(  # noqa: S603 - fixed argv against the test interpreter
        [sys.executable, "-S", "-c", probe, str(stale_site)],
        cwd=str(right_backend),
        env=control_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert control.returncode == 1
    assert control.stdout.strip() == "main-checkout"


def test_record_isolation_rejects_a_path_instead_of_reading_it(tmp_path: Path) -> None:
    with pytest.raises(isolation.IsolationError, match="mapping"):
        isolation.record_isolation(
            batch_id="batch-1",
            result="/etc/passwd",
            state_path=tmp_path / "state.json",
            ref_path=tmp_path / "state.ref",
            repo_root=tmp_path,
        )


def test_rolling_cost_ledger_adapter_stops_work_on_block_verdict(tmp_path: Path) -> None:
    fake_ledger = tmp_path / "merge_cost_ledger.py"
    fake_ledger.write_text(
        """
from __future__ import annotations
from datetime import UTC, datetime

def load_ledger(path):
    return {"ok": True}

def load_config(path):
    return {"worst_case": {"diagnostic": {"runner_minutes": 1, "sandbox_usd": 0, "model_usd": 0}}}

def _parse_now(now):
    return datetime.now(UTC)

def _require_accounting_known(ledger):
    return None

def evaluate_budget(ledger, proposed, *, now, config):
    return {"verdict": "block", "reasons": ["projected cost exceeds max_cost_usd"]}
""",
        encoding="utf-8",
    )
    hook = isolation.make_rolling_cost_ledger_hook(
        ledger_state=tmp_path / "ledger.json",
        config_path=tmp_path / "config.json",
        script_dir=tmp_path,
    )
    assert hook is not None
    result = _run(
        sources=_sources(4),
        run_subset=lambda request: {"outcome": "failed"},
        budget_hook=hook,
    )
    assert result["classification"] == isolation.CLASSIFICATION_BUDGET_EXHAUSTED
    assert not result["attempts"]
    assert "projected cost exceeds max_cost_usd" in result["reason"]


def test_rolling_cost_ledger_adapter_allows_ok_verdict(tmp_path: Path) -> None:
    fake_ledger = tmp_path / "merge_cost_ledger.py"
    fake_ledger.write_text(
        """
from __future__ import annotations
from datetime import UTC, datetime

def load_ledger(path):
    return {"ok": True}

def load_config(path):
    return {"worst_case": {"diagnostic": {"runner_minutes": 1, "sandbox_usd": 0, "model_usd": 0}}}

def _parse_now(now):
    return datetime.now(UTC)

def _require_accounting_known(ledger):
    return None

def evaluate_budget(ledger, proposed, *, now, config):
    return {"verdict": "ok", "reasons": []}
""",
        encoding="utf-8",
    )
    hook = isolation.make_rolling_cost_ledger_hook(
        ledger_state=tmp_path / "ledger.json",
        config_path=tmp_path / "config.json",
        script_dir=tmp_path,
    )
    assert hook is not None
    result = _run(
        sources=_sources(2),
        run_subset=lambda request: {"outcome": "failed" if 101 in request["subset"] else "passed"},
        budget_hook=hook,
        max_split_runs=2,
    )
    assert result["classification"] == isolation.CLASSIFICATION_ISOLATED
    assert result["broken"] == [101]
