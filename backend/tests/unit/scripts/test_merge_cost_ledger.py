"""Executable tests for .github/scripts/merge_cost_ledger.py (FAR-3478).

Covers the internal rolling merge-queue cost ledger:

* atomic worst-case reservation before dispatch, idempotency and refusal on
  over-budget / unknown accounting state;
* partial, cancelled, failed and not-dispatched settlement releasing only
  confirmed unused amounts;
* orphan reconciliation (holds worst-case; never releases without a terminal
  record) and unmatched observed records blocking until explicitly resolved;
* threshold precedence (unknown > block > warn > ok);
* GitHub run observation building and the git-backed single-writer lease store.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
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
    spec = spec_from_loader(module_name, loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


ledger = _load("merge_cost_ledger.py")

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _config(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "schema_version": 1,
        "window_hours": 48,
        "max_runner_minutes": 100.0,
        "warn_runner_minutes": 80.0,
        "max_cost_usd": 1.0,
        "warn_cost_usd": 0.8,
        "runner_usd_per_minute": 0.001,
        "orphan_after_minutes": 60.0,
        "worst_case": {
            "validation": {"runner_minutes": 50.0, "sandbox_usd": 0.0, "model_usd": 0.0},
            "repair": {"runner_minutes": 10.0, "sandbox_usd": 0.2, "model_usd": 0.1},
            "diagnostic": {"runner_minutes": 5.0, "sandbox_usd": 0.0, "model_usd": 0.0},
        },
    }
    raw.update(overrides)
    return raw


def _vector(runner_minutes: float = 50.0, sandbox_usd: float = 0.0, model_usd: float = 0.0) -> dict[str, float]:
    return {"runner_minutes": runner_minutes, "sandbox_usd": sandbox_usd, "model_usd": model_usd}


def _observation(
    *,
    state: str = "complete",
    terminal: bool = True,
    runner_minutes: float = 10.0,
    sandbox_usd: float = 0.0,
    model_usd: float = 0.0,
    source: str = ledger.SOURCE_PROVIDER,
    reference: str = "provider/run-1",
    observed_at: str = "2026-12-20T12:05:00Z",
    confirmed: bool = False,
) -> dict[str, Any]:
    return {
        "source": source,
        "reference": reference,
        "observed_at": observed_at,
        "observed_state": state,
        "terminal": terminal,
        "runner_minutes": runner_minutes,
        "sandbox_usd": sandbox_usd,
        "model_usd": model_usd,
        "confirmed": confirmed,
    }


def _record(record_id: str, **kwargs: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"record_id": record_id}
    data.update(kwargs)
    return data


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - fixed git argv against a temp repo
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=Test", *args],  # noqa: S607
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout.strip()


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()
    _git(remote, "init", "--bare", "-q")
    _git(repo, "init", "-q")
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "-M", "main")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo, remote


# --- reservation before dispatch --------------------------------------------


def test_reserve_takes_worst_case_hold_before_dispatch_and_is_idempotent() -> None:
    state = ledger.initial_ledger()
    config = ledger.validate_config(_config())
    result = ledger.reserve_cost(
        state,
        "cost-validation-1",
        ledger.KIND_VALIDATION,
        _vector(50.0),
        now=NOW,
        config=config,
        dispatch_ref="merge-queue:1:1",
    )
    assert result["changed"] is True
    assert result["status"] == ledger.STATUS_RESERVED
    assert result["verdict"] == ledger.VERDICT_OK
    reservation = state["reservations"]["cost-validation-1"]
    assert reservation["worst_case"] == _vector(50.0)
    assert reservation["actual"] is None
    assert state["revision"] == 1
    consumption = ledger.current_consumption(state, now=NOW, config=config)
    assert consumption["runner_minutes"] == 50.0
    assert consumption["active_reservations"] == 1

    again = ledger.reserve_cost(
        state,
        "cost-validation-1",
        ledger.KIND_VALIDATION,
        _vector(50.0),
        now=NOW,
        config=config,
        dispatch_ref="merge-queue:1:1",
    )
    assert again["changed"] is False
    assert state["revision"] == 1
    with pytest.raises(ledger.LedgerStateError):
        ledger.reserve_cost(
            state,
            "cost-validation-1",
            ledger.KIND_VALIDATION,
            _vector(55.0),
            now=NOW,
            config=config,
            dispatch_ref="merge-queue:1:1",
        )
    assert state["revision"] == 1


def test_reserve_refuses_over_budget_and_leaves_state_untouched() -> None:
    state = ledger.initial_ledger()
    config = ledger.validate_config(_config(max_runner_minutes=100.0, warn_runner_minutes=80.0, max_cost_usd=10.0, warn_cost_usd=8.0))
    ledger.reserve_cost(state, "r1", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    # Exactly at the limit is allowed (not over budget) and crosses warn.
    warning = ledger.reserve_cost(state, "r2", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    assert warning["verdict"] == ledger.VERDICT_WARN
    assert warning["changed"] is True
    before = ledger.serialize_ledger(state)
    with pytest.raises(ledger.LedgerBudgetError):
        ledger.reserve_cost(state, "r3", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    assert ledger.serialize_ledger(state) == before
    assert len(state["reservations"]) == 2


def test_reserve_refuses_cost_budget_overage() -> None:
    state = ledger.initial_ledger()
    config = ledger.validate_config(_config(max_runner_minutes=1000.0, warn_runner_minutes=900.0, max_cost_usd=0.04, warn_cost_usd=0.03))
    with pytest.raises(ledger.LedgerBudgetError):
        ledger.reserve_cost(state, "repair-1", ledger.KIND_REPAIR, _vector(10.0, 0.2, 0.1), now=NOW, config=config)
    assert not state["reservations"]


# --- settlement -------------------------------------------------------------


def test_partial_cancelled_failed_settlement_releases_only_confirmed_unused() -> None:
    config = ledger.validate_config(_config(max_cost_usd=10.0, warn_cost_usd=8.0))
    state = ledger.initial_ledger()
    ledger.reserve_cost(state, "r-cancelled", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    provisional = ledger.settle_reservation(
        state,
        "r-cancelled",
        _observation(state="partial", terminal=False, runner_minutes=20.0),
    )
    assert provisional["changed"] is True
    assert provisional["status"] == ledger.STATUS_RESERVED
    assert provisional["provisional"] is True
    assert state["reservations"]["r-cancelled"]["actual"] is None
    # A non-terminal observation never releases the hold.
    held = ledger.current_consumption(state, now=NOW, config=config)
    assert held["runner_minutes"] == 50.0

    cancelled = ledger.settle_reservation(
        state,
        "r-cancelled",
        _observation(state="cancelled", terminal=True, runner_minutes=5.0),
    )
    assert cancelled["status"] == ledger.STATUS_SETTLED
    assert cancelled["released"]["runner_minutes"] == 45.0
    reservation = state["reservations"]["r-cancelled"]
    assert reservation["actual"]["runner_minutes"] == 5.0
    assert reservation["observed_state"] == "cancelled"
    charged = ledger.current_consumption(state, now=NOW, config=config)
    assert charged["runner_minutes"] == 5.0
    assert charged["settled_in_window"] == 1

    ledger.reserve_cost(state, "r-failed", ledger.KIND_VALIDATION, _vector(50.0, 1.0, 0.5), now=NOW, config=config)
    failed = ledger.settle_reservation(
        state,
        "r-failed",
        _observation(state="failed", terminal=True, runner_minutes=60.0, sandbox_usd=0.25, model_usd=0.5),
    )
    assert failed["status"] == ledger.STATUS_SETTLED
    assert failed["released"]["runner_minutes"] == 0.0
    assert failed["released"]["sandbox_usd"] == 0.75
    assert failed["released"]["model_usd"] == 0.0
    assert state["reservations"]["r-failed"]["actual"]["runner_minutes"] == 60.0

    ledger.reserve_cost(state, "r-partial", ledger.KIND_REPAIR, _vector(10.0, 0.2, 0.1), now=NOW, config=config)
    partial = ledger.settle_reservation(
        state,
        "r-partial",
        _observation(state="partial", terminal=True, runner_minutes=4.0, sandbox_usd=0.05, model_usd=0.0),
    )
    assert partial["released"] == _vector(6.0, 0.15, 0.1)
    again = ledger.settle_reservation(
        state,
        "r-partial",
        _observation(state="partial", terminal=True, runner_minutes=4.0, sandbox_usd=0.05, model_usd=0.0),
    )
    assert again["changed"] is False
    with pytest.raises(ledger.LedgerStateError):
        ledger.settle_reservation(
            state,
            "r-partial",
            _observation(state="partial", terminal=True, runner_minutes=4.5, sandbox_usd=0.05, model_usd=0.0),
        )


def test_not_dispatched_settlement_releases_full_hold_and_rejects_nonzero_cost() -> None:
    config = ledger.validate_config(_config())
    state = ledger.initial_ledger()
    ledger.reserve_cost(state, "r-diag", ledger.KIND_DIAGNOSTIC, _vector(5.0), now=NOW, config=config)
    settled = ledger.settle_reservation(
        state,
        "r-diag",
        _observation(state="not_dispatched", terminal=True, runner_minutes=0.0, source=ledger.SOURCE_WORKFLOW, reference="dispatch-failed", confirmed=True),
    )
    assert settled["released"] == _vector(5.0)
    assert state["reservations"]["r-diag"]["actual"] == _vector(0.0)
    before = ledger.serialize_ledger(state)
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.settle_reservation(
            state,
            "r-diag",
            _observation(state="not_dispatched", terminal=True, runner_minutes=1.0, source=ledger.SOURCE_WORKFLOW, reference="dispatch-failed", confirmed=True),
        )
    assert ledger.serialize_ledger(state) == before


# --- orphan and unknown-state reconciliation --------------------------------


def test_orphan_reconciliation_holds_worst_case_and_never_releases_unconfirmed() -> None:
    config = ledger.validate_config(_config(orphan_after_minutes=60.0))
    state = ledger.initial_ledger()
    ledger.reserve_cost(state, "r1", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    early = ledger.reconcile_ledger(state, records=[], now=NOW + timedelta(minutes=30), config=config)
    assert not early["orphaned"]
    assert state["reservations"]["r1"]["status"] == ledger.STATUS_RESERVED

    orphaned = ledger.reconcile_ledger(state, records=[], now=NOW + timedelta(minutes=61), config=config)
    assert orphaned["orphaned"] == ["r1"]
    reservation = state["reservations"]["r1"]
    assert reservation["status"] == ledger.STATUS_ORPHAN
    assert reservation["actual"] is None
    assert reservation["released"] is None
    assert "nothing released" in reservation["reason"]
    consumption = ledger.current_consumption(state, now=NOW + timedelta(minutes=61), config=config)
    assert consumption["runner_minutes"] == 50.0
    assert orphaned["blocked"] is False

    # A later terminal provider record settles the orphan and releases only the
    # confirmed unused amount.
    settled = ledger.reconcile_ledger(
        state,
        records=[
            _record(
                "provider-r1",
                reservation_id="r1",
                **_observation(state="cancelled", terminal=True, runner_minutes=2.0),
            )
        ],
        now=NOW + timedelta(minutes=90),
        config=config,
    )
    assert settled["settled"] == ["r1"]
    assert state["reservations"]["r1"]["status"] == ledger.STATUS_SETTLED
    assert state["reservations"]["r1"]["released"]["runner_minutes"] == 48.0
    assert state["reservations"]["r1"]["actual"]["runner_minutes"] == 2.0


def test_unmatched_observed_record_blocks_reservations_until_confirmed_resolution() -> None:
    config = ledger.validate_config(_config())
    state = ledger.initial_ledger()
    result = ledger.reconcile_ledger(
        state,
        records=[
            _record(
                "provider-orphan-9",
                reservation_id="missing-reservation",
                **_observation(state="complete", terminal=True, runner_minutes=7.0),
            )
        ],
        now=NOW,
        config=config,
    )
    assert result["blocked"] is True
    assert result["unmatched"] == ["provider-orphan-9"]
    assert state["unmatched"]["provider-orphan-9"]["runner_minutes"] == 7.0
    with pytest.raises(ledger.LedgerAccountingUnknownError):
        ledger.reserve_cost(state, "r-new", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    assert not state["reservations"]

    with pytest.raises(ledger.LedgerStateError):
        ledger.resolve_unmatched(state, "provider-orphan-9", confirmed=False, reason="no", now=NOW)
    resolved = ledger.resolve_unmatched(state, "provider-orphan-9", confirmed=True, reason="confirmed external spend", now=NOW)
    assert resolved["changed"] is True
    assert not state["unmatched"]
    synthetic = state["reservations"]["unmatched:provider-orphan-9"]
    assert synthetic["status"] == ledger.STATUS_SETTLED
    assert synthetic["actual"]["runner_minutes"] == 7.0
    assert synthetic["kind"] == ledger.KIND_UNMATCHED
    # Charged actual stays in the rolling budget; a new reserve is now allowed.
    consumption = ledger.current_consumption(state, now=NOW, config=config)
    assert consumption["runner_minutes"] == 7.0
    allowed = ledger.reserve_cost(state, "r-new", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    assert allowed["changed"] is True


def test_unknown_state_refuses_reservation_for_invalid_ledger_and_config() -> None:
    config = ledger.validate_config(_config())
    state = ledger.initial_ledger()
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.parse_ledger_text("{not-json")
    malformed = ledger.initial_ledger()
    malformed["reservations"]["r1"] = {"reservation_id": "r1"}
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.validate_ledger(malformed)
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.reserve_cost(state, "r1", "unknown-kind", _vector(50.0), now=NOW, config=config)
    with pytest.raises(ledger.LedgerConfigError):
        ledger.validate_config(_config(max_runner_minutes=0.0))
    with pytest.raises(ledger.LedgerConfigError):
        ledger.validate_config(_config(warn_runner_minutes=101.0))
    bad = _config()
    bad.pop("max_cost_usd")
    with pytest.raises(ledger.LedgerConfigError):
        ledger.reserve_cost(state, "r1", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=bad)
    assert not state["reservations"]
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.reserve_cost(state, "r1", ledger.KIND_VALIDATION, _vector(0.0), now=NOW, config=config)


# --- threshold precedence ---------------------------------------------------


def test_threshold_precedence_block_outranks_warn_and_unknown_outranks_all() -> None:
    assert ledger.strictest_verdict([]) == ledger.VERDICT_OK
    assert ledger.strictest_verdict(["warn"]) == ledger.VERDICT_WARN
    assert ledger.strictest_verdict(["warn", "block"]) == ledger.VERDICT_BLOCK
    assert ledger.strictest_verdict(["block", "warn"]) == ledger.VERDICT_BLOCK
    assert ledger.strictest_verdict(["warn", "unknown", "block"]) == ledger.VERDICT_UNKNOWN
    with pytest.raises(ledger.LedgerInvalidError):
        ledger.strictest_verdict(["ok", "bogus"])

    state = ledger.initial_ledger()
    # Runner block (50 > 45) and cost warn (0.05 >= 0.04) both trigger: block wins.
    config = ledger.validate_config(
        _config(
            max_runner_minutes=45.0,
            warn_runner_minutes=40.0,
            max_cost_usd=0.1,
            warn_cost_usd=0.04,
        )
    )
    verdict = ledger.evaluate_budget(state, _vector(50.0), now=NOW, config=config)
    assert verdict["verdict"] == ledger.VERDICT_BLOCK
    assert len(verdict["reasons"]) == 2
    # Runner warn and cost block also collapse to block.
    config2 = ledger.validate_config(
        _config(
            max_runner_minutes=100.0,
            warn_runner_minutes=40.0,
            max_cost_usd=0.04,
            warn_cost_usd=0.03,
        )
    )
    verdict2 = ledger.evaluate_budget(state, _vector(50.0), now=NOW, config=config2)
    assert verdict2["verdict"] == ledger.VERDICT_BLOCK
    # Warning threshold is reached at equality and does not block.
    config3 = ledger.validate_config(_config(max_runner_minutes=100.0, warn_runner_minutes=50.0, max_cost_usd=10.0, warn_cost_usd=5.0))
    verdict3 = ledger.evaluate_budget(state, _vector(50.0), now=NOW, config=config3)
    assert verdict3["verdict"] == ledger.VERDICT_WARN


# --- GitHub run observation records -----------------------------------------


def _job(
    name: str,
    started: str,
    completed: str,
    conclusion: str = "success",
    workflow_name: str | None = None,
) -> dict[str, Any]:
    job: dict[str, Any] = {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "started_at": started,
        "completed_at": completed,
    }
    if workflow_name is not None:
        job["workflow_name"] = workflow_name
    return job


def test_build_run_observations_measures_validation_jobs_and_undelivered_dispatches() -> None:
    jobs_payload = [
        {
            "jobs": [
                _job("Merge train: build", "2026-12-20T12:00:00Z", "2026-12-20T12:02:00Z"),
                _job("Validation: backend-unit", "2026-12-20T12:02:00Z", "2026-12-20T12:12:00Z"),
                _job("Validation: summary", "2026-12-20T12:12:00Z", "2026-12-20T12:12:00Z", conclusion="skipped"),
                _job("Merge train: merge", "2026-12-20T12:12:00Z", "2026-12-20T12:13:00Z"),
            ]
        }
    ]
    records = ledger.build_run_observations(
        jobs_payload,
        run_id="123",
        run_attempt="2",
        validation_reserved="true",
        validation_reservation_id="cost-validation-123-2",
        validation_result="failure",
        repair_reserved="true",
        repair_reservation_id="cost-repair-123-2",
        repair_delivered="no",
        diagnostic_reserved="true",
        diagnostic_reservation_id="cost-diagnostic-123-2",
        diagnostic_delivered="true",
        observed_at=NOW,
    )
    by_reservation = {record["reservation_id"]: record for record in records}
    validation = by_reservation["cost-validation-123-2"]
    assert validation["observed_state"] == "failed"
    assert validation["terminal"] is True
    assert validation["runner_minutes"] == 10.0
    assert validation["source"] == ledger.SOURCE_GITHUB
    repair = by_reservation["cost-repair-123-2"]
    assert repair["observed_state"] == "not_dispatched"
    assert repair["runner_minutes"] == 0.0
    assert repair["source"] == ledger.SOURCE_WORKFLOW
    assert "cost-diagnostic-123-2" not in by_reservation

    skipped = ledger.build_run_observations(
        jobs_payload,
        run_id="123",
        run_attempt="2",
        validation_reserved="true",
        validation_reservation_id="cost-validation-123-2",
        validation_result="skipped",
        repair_reserved="false",
        repair_reservation_id="",
        repair_delivered="false",
        diagnostic_reserved="false",
        diagnostic_reservation_id="",
        diagnostic_delivered="false",
        observed_at=NOW,
    )
    assert skipped[0]["observed_state"] == "not_dispatched"
    assert skipped[0]["runner_minutes"] == 0.0


def test_build_run_observations_matches_prefixed_reusable_workflow_validation_jobs() -> None:
    jobs_payload = [
        {
            "jobs": [
                _job("Merge train: build", "2026-12-20T12:00:00Z", "2026-12-20T12:02:00Z", workflow_name="Merge: Queue"),
                _job(
                    "Merge train: validate / Validation: backend non-unit suites",
                    "2026-12-20T12:02:00Z",
                    "2026-12-20T12:12:00Z",
                    workflow_name="Merge: Queue",
                ),
                _job(
                    "Merge train: validate / Validation: summary",
                    "2026-12-20T12:12:00Z",
                    "2026-12-20T12:12:00Z",
                    conclusion="skipped",
                    workflow_name="Merge: Queue",
                ),
                _job(
                    "Merge train: targeted preflight / Validation: targeted preflight",
                    "2026-12-20T12:02:00Z",
                    "2026-12-20T12:05:00Z",
                    workflow_name="Merge: Queue",
                ),
                _job("Merge train: merge", "2026-12-20T12:12:00Z", "2026-12-20T12:14:00Z", workflow_name="Merge: Queue"),
            ]
        }
    ]
    records = ledger.build_run_observations(
        jobs_payload,
        run_id="50648892987",
        run_attempt="1",
        validation_reserved="true",
        validation_reservation_id="cost-validation-50648892987-1",
        validation_result="success",
        repair_reserved="false",
        repair_reservation_id="",
        repair_delivered="false",
        diagnostic_reserved="false",
        diagnostic_reservation_id="",
        diagnostic_delivered="false",
        observed_at=NOW,
    )
    assert len(records) == 1
    validation = records[0]
    assert validation["observed_state"] == "complete"
    assert validation["runner_minutes"] == 13.0


def test_build_run_observations_keeps_legacy_validation_workflow_name_match() -> None:
    jobs_payload = {
        "jobs": [
            _job(
                "Merge train: validate",
                "2026-12-20T12:02:00Z",
                "2026-12-20T12:07:00Z",
                workflow_name="Merge train: validate",
            ),
            _job("Merge train: build", "2026-12-20T12:00:00Z", "2026-12-20T12:02:00Z", workflow_name="Merge: Queue"),
        ]
    }
    records = ledger.build_run_observations(
        jobs_payload,
        run_id="123",
        run_attempt="1",
        validation_reserved="true",
        validation_reservation_id="cost-validation-123-1",
        validation_result="success",
        repair_reserved="false",
        repair_reservation_id="",
        repair_delivered="false",
        diagnostic_reserved="false",
        diagnostic_reservation_id="",
        diagnostic_delivered="false",
        observed_at=NOW,
    )
    assert len(records) == 1
    assert records[0]["runner_minutes"] == 5.0


def test_is_validation_job_matches_direct_job_name_containing_slash() -> None:
    assert ledger.is_validation_job("Validation: x / y") is True
    assert ledger.is_validation_job("Merge train: validate / Validation: summary") is True
    assert ledger.is_validation_job("Merge train: build", "Merge: Queue") is False


def test_build_run_observations_fails_closed_on_missing_validation_timing() -> None:
    jobs_payload = {
        "jobs": [
            {
                "name": "Validation: backend-unit",
                "status": "completed",
                "conclusion": "success",
                "started_at": None,
                "completed_at": None,
            }
        ]
    }
    with pytest.raises(ledger.LedgerStateError):
        ledger.build_run_observations(
            jobs_payload,
            run_id="123",
            run_attempt="1",
            validation_reserved="true",
            validation_reservation_id="cost-validation-123-1",
            validation_result="success",
            repair_reserved="false",
            repair_reservation_id="",
            repair_delivered="false",
            diagnostic_reserved="false",
            diagnostic_reservation_id="",
            diagnostic_delivered="false",
            observed_at=NOW,
        )
    with pytest.raises(ledger.LedgerStateError):
        ledger.build_run_observations(
            {"jobs": []},
            run_id="123",
            run_attempt="1",
            validation_reserved="true",
            validation_reservation_id="cost-validation-123-1",
            validation_result="success",
            repair_reserved="false",
            repair_reservation_id="",
            repair_delivered="false",
            diagnostic_reserved="false",
            diagnostic_reservation_id="",
            diagnostic_delivered="false",
            observed_at=NOW,
        )


# --- durable git store / single writer --------------------------------------


def test_git_backed_ledger_roundtrip_and_single_writer_lease(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    config = ledger.validate_config(_config())
    fetched, ref = ledger.fetch_state_from_git(repo)
    assert ref == ""
    assert fetched == ledger.initial_ledger()

    state = ledger.initial_ledger()
    ledger.reserve_cost(state, "r1", ledger.KIND_VALIDATION, _vector(50.0), now=NOW, config=config)
    first_ref = ledger.write_state_to_git(
        repo,
        remote="origin",
        branch="merge-cost-ledger",
        path_in_branch="merge_cost_ledger.json",
        ledger=state,
        expected_ref="",
        message="seed ledger",
    )
    fetched, fetched_ref = ledger.fetch_state_from_git(repo)
    assert fetched_ref == first_ref
    assert fetched["reservations"]["r1"]["status"] == ledger.STATUS_RESERVED

    ledger.reserve_cost(fetched, "r2", ledger.KIND_DIAGNOSTIC, _vector(5.0), now=NOW, config=config)
    second_ref = ledger.write_state_to_git(
        repo,
        remote="origin",
        branch="merge-cost-ledger",
        path_in_branch="merge_cost_ledger.json",
        ledger=fetched,
        expected_ref=first_ref,
        message="second reservation",
    )
    assert second_ref != first_ref
    # A writer holding the stale ref (lost race) is rejected by --force-with-lease.
    with pytest.raises(ledger.LedgerStateError):
        ledger.write_state_to_git(
            repo,
            remote="origin",
            branch="merge-cost-ledger",
            path_in_branch="merge_cost_ledger.json",
            ledger=fetched,
            expected_ref=first_ref,
            message="stale writer",
        )
    latest, latest_ref = ledger.fetch_state_from_git(repo)
    assert latest_ref == second_ref
    assert sorted(latest["reservations"]) == ["r1", "r2"]


def test_cli_reserve_reconcile_and_build_records_roundtrip(tmp_path: Path) -> None:
    repo, _remote = _repo_with_remote(tmp_path)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_config()), encoding="utf-8")
    state_path = tmp_path / "ledger.json"
    ref_path = tmp_path / "ledger.ref"
    common = [
        "--state",
        str(state_path),
        "--ref-file",
        str(ref_path),
        "--repo-root",
        str(repo),
        "--remote",
        "origin",
        "--branch",
        "merge-cost-ledger",
    ]
    assert ledger.main(["fetch", *common]) == 0
    assert (
        ledger.main(
            [
                "reserve",
                *common,
                "--config",
                str(config_path),
                "--reservation-id",
                "cost-validation-9-1",
                "--kind",
                "validation",
                "--dispatch-ref",
                "merge-queue:9:1",
                "--now",
                "2026-12-20T12:00:00Z",
            ]
        )
        == 0
    )
    jobs_path = tmp_path / "jobs.json"
    jobs_path.write_text(
        json.dumps(
            {
                "jobs": [
                    _job("Validation: backend-unit", "2026-12-20T12:00:00Z", "2026-12-20T12:08:00Z"),
                ]
            }
        ),
        encoding="utf-8",
    )
    records_path = tmp_path / "records.json"
    assert (
        ledger.main(
            [
                "build-records",
                "--jobs-file",
                str(jobs_path),
                "--out",
                str(records_path),
                "--run-id",
                "9",
                "--run-attempt",
                "1",
                "--validation-reserved",
                "true",
                "--validation-reservation-id",
                "cost-validation-9-1",
                "--validation-result",
                "cancelled",
                "--observed-at",
                "2026-12-20T12:10:00Z",
            ]
        )
        == 0
    )
    assert (
        ledger.main(
            [
                "reconcile",
                *common,
                "--config",
                str(config_path),
                "--records",
                str(records_path),
                "--now",
                "2026-12-20T12:10:00Z",
            ]
        )
        == 0
    )
    stored = ledger.load_ledger(state_path)
    reservation = stored["reservations"]["cost-validation-9-1"]
    assert reservation["status"] == ledger.STATUS_SETTLED
    assert reservation["observed_state"] == "cancelled"
    assert reservation["actual"]["runner_minutes"] == 8.0
    assert reservation["released"]["runner_minutes"] == 42.0
    fetched, _ = ledger.fetch_state_from_git(repo)
    assert fetched["reservations"]["cost-validation-9-1"]["status"] == ledger.STATUS_SETTLED
