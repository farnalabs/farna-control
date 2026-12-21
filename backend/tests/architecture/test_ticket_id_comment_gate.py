"""Architecture tests: the ticket-id comment ratchet stays a blocking CI gate (FAR-3280).

``scripts/run_check_ticket_id_comments.py`` fails on a NEW bracketed Linear
ticket id in a production comment or docstring. It runs as a named step in
``ci.yml``'s ``workflow-contract`` job (FAR-3255). A gate step whose failure
cannot fail the job, whose command ends in a swallowed exit, or that carries a
step-level ``if:`` does not stop the regression it exists for, so this pin
asserts the step stays wired and blocking. The arm set lives in
``_ci_gate_pins.py`` so it cannot drift from its siblings (FAR-3257).
"""

from __future__ import annotations

from pathlib import Path

import yaml

from tests.architecture._ci_gate_pins import (
    TICKET_ID_COMMENT_RATCHET_SCRIPT,
    ticket_id_comment_gate_violations,
)

CI_YML = Path(__file__).resolve().parent.parent.parent.parent / ".github" / "workflows" / "ci.yml"


def _workflow_contract_job() -> dict:
    """ci.yml's ``workflow-contract`` job."""
    assert CI_YML.exists(), f"Workflow file missing: {CI_YML}"
    workflow = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "ci.yml did not parse to a mapping"
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "ci.yml declares no jobs mapping"
    job = jobs.get("workflow-contract")
    assert isinstance(job, dict), "ci.yml has no `workflow-contract` job - the ticket-id comment ratchet has no CI home"
    return job


_TICKET_ID_RATCHET_STEP_RUN = "uv run --no-build --project backend --no-sync python scripts/run_check_ticket_id_comments.py"


def _synthetic_ticket_id_ratchet_job(step_overrides: dict | None = None) -> dict:
    """A minimal ``workflow-contract``-shaped job carrying one ratchet step."""
    step: dict = {
        "name": "No new bracketed ticket ids in production comments (shrink-only ratchet)",
        "run": _TICKET_ID_RATCHET_STEP_RUN,
    }
    step.update(step_overrides or {})
    return {"steps": [step]}


def test_ticket_id_comment_ratchet_guard_flags_a_missing_gate_step() -> None:
    """A job that no longer runs the ratchet script has dropped the gate."""
    violations = ticket_id_comment_gate_violations({"steps": [{"name": "Ratchet baselines", "run": "echo ok"}]})
    assert any("has no step running" in violation for violation in violations), "guard did not flag a missing ticket-id comment ratchet step:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_an_ambiguous_gate_step() -> None:
    """Two matching steps leave the blocking guard ambiguous."""
    job = _synthetic_ticket_id_ratchet_job()
    job["steps"].append({"name": "Ticket-id ratchet duplicate", "run": _TICKET_ID_RATCHET_STEP_RUN})
    violations = ticket_id_comment_gate_violations(job)
    assert any("has 2 steps running" in violation for violation in violations), "guard did not flag an ambiguous ticket-id comment ratchet step:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_an_advisory_step() -> None:
    """A step-level `continue-on-error` makes a failing ratchet non-blocking."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"continue-on-error": True}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag an advisory ticket-id comment ratchet step:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_job_level_advisory() -> None:
    """A job-level `continue-on-error: true` also makes a failing ratchet non-blocking."""
    job = _synthetic_ticket_id_ratchet_job()
    job["continue-on-error"] = True
    violations = ticket_id_comment_gate_violations(job)
    assert any("job is advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag a job-level advisory workflow-contract job:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_swallowed_exit() -> None:
    """A `|| true` suffix discards the ratchet's non-zero exit."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"run": _TICKET_ID_RATCHET_STEP_RUN + " || true"}))
    assert any("no-op fallback" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `|| true` no-op fallback on the ticket-id comment ratchet:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_swallowed_exit_via_exit_zero() -> None:
    """A `|| exit 0` suffix turns a failing ratchet into a green step."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"run": _TICKET_ID_RATCHET_STEP_RUN + " || exit 0"}))
    assert any("no-op fallback" in violation and "'|| exit 0'" in violation for violation in violations), "guard did not flag a `|| exit 0` no-op fallback on the ticket-id comment ratchet:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_swallowed_exit_on_a_block_terminator() -> None:
    """`if ...; then ratchet; fi || true` puts the no-op on the closing `fi`."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"run": f"if true; then\n  {_TICKET_ID_RATCHET_STEP_RUN}\nfi || true\n"}))
    assert any("compound terminator" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `fi || true` block fallback:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_step_condition() -> None:
    """A step-level `if:` can skip the ratchet on some PRs."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"if": "false"}))
    assert any("step carries an `if:`" in violation and "can skip the ticket-id comment ratchet" in violation for violation in violations), "guard did not flag a step-level `if:` on the ticket-id comment ratchet:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_flags_a_commented_out_gate() -> None:
    """Commenting out the ratchet command is the most likely way it gets disabled."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job({"run": "# " + _TICKET_ID_RATCHET_STEP_RUN}))
    assert any("as a shell statement" in violation and TICKET_ID_COMMENT_RATCHET_SCRIPT in violation for violation in violations), "guard did not flag a commented-out ticket-id comment ratchet:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_guard_accepts_a_clean_blocking_step() -> None:
    """The blocking form passes: unconditional, non-advisory, no swallowed exit."""
    violations = ticket_id_comment_gate_violations(_synthetic_ticket_id_ratchet_job())
    assert not violations, "guard must pass on a clean blocking ticket-id comment ratchet step:\n" + "\n".join(violations)


def test_ticket_id_comment_ratchet_runs_as_a_blocking_gate_in_the_workflow_contract_job() -> None:
    """The repo-wide ratchet must stay a blocking step of the workflow-contract job."""
    violations = ticket_id_comment_gate_violations(_workflow_contract_job())
    assert not violations, "ci.yml no longer runs the ticket-id comment ratchet as a blocking gate:\n" + "\n".join(violations)


def test_workflow_contract_job_stays_gated_only_on_the_current_head_gate() -> None:
    """The job's condition must stay the current-head gate, not something that skips PRs."""
    job = _workflow_contract_job()
    assert job.get("if") == "needs.current-head-gate.outputs.current == 'true'", f"workflow-contract job `if:` changed to {job.get('if')!r} - the ticket-id comment ratchet could be skipped"
    needs = job.get("needs") or []
    assert isinstance(needs, list), "workflow-contract job `needs:` must stay a list"
    assert "current-head-gate" in needs, "workflow-contract job no longer needs current-head-gate - its condition would be unsatisfiable or weakened"
