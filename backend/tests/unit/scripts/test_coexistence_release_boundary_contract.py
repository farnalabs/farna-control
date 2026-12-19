"""Workflow-contract tests for the release-boundary coexistence wiring (FAR-3151).

``coexistence-rehearsal.yml`` is a reusable workflow called by
``rc-validate.yml``. Inside a called workflow the ``github`` context belongs to
the caller (``rc-validate.yml`` is ``workflow_dispatch``), so the release-boundary
mode must be passed as an explicit input - ``github.event_name ==
'workflow_call'`` is always false there and would silently leave
``--require-candidate`` dead. These tests pin the explicit input, its call site
and the flag wiring so the gate cannot regress.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

for parent in Path(__file__).resolve().parents:
    workflow_dir = parent / ".github" / "workflows"
    if workflow_dir.is_dir():
        break
else:
    raise RuntimeError("Could not find repo root (.github/workflows)")

COEXISTENCE_WORKFLOW = workflow_dir / "coexistence-rehearsal.yml"
RC_VALIDATE_WORKFLOW = workflow_dir / "rc-validate.yml"


def _triggers(workflow: dict[str, Any]) -> dict[Any, Any]:
    # PyYAML resolves the unquoted `on` key to boolean True (YAML 1.1).
    raw = workflow.get("on", workflow.get(True))
    assert isinstance(raw, dict), "workflow must declare at least one trigger"
    return raw


def _coexistence_workflow() -> dict[str, Any]:
    return yaml.safe_load(COEXISTENCE_WORKFLOW.read_text(encoding="utf-8"))


def _rc_validate_workflow() -> dict[str, Any]:
    return yaml.safe_load(RC_VALIDATE_WORKFLOW.read_text(encoding="utf-8"))


def _resolve_step(workflow: dict[str, Any]) -> dict[str, Any]:
    steps = workflow["jobs"]["compose-coexistence"]["steps"]
    matching = [step for step in steps if step.get("id") == "resolve"]
    assert len(matching) == 1, f"expected exactly one resolve step, found {len(matching)}"
    return matching[0]


def test_workflow_call_declares_the_explicit_require_candidate_input() -> None:
    triggers = _triggers(_coexistence_workflow())
    call = triggers["workflow_call"]["inputs"]

    assert "require_candidate" in call, "workflow_call must declare an explicit require_candidate input"
    assert call["require_candidate"]["type"] == "boolean"
    assert call["require_candidate"]["default"] is False


def test_resolve_step_uses_the_explicit_input_not_the_caller_event_name() -> None:
    step = _resolve_step(_coexistence_workflow())
    env = step["env"]

    assert env["REQUIRE_CANDIDATE"] == "${{ inputs.require_candidate }}"
    assert "github.event_name" not in env["REQUIRE_CANDIDATE"], "inside a called workflow the github context belongs to the caller, so event_name is never workflow_call"
    assert "--require-candidate" in step["run"]


def test_rc_validate_passes_release_boundary_mode_to_the_rehearsal() -> None:
    job = _rc_validate_workflow()["jobs"]["compose-coexistence"]

    assert job["uses"] == "./.github/workflows/coexistence-rehearsal.yml"
    inputs = job["with"]
    assert inputs["to_tag"] == "${{ inputs.rc_tag }}"
    assert inputs["require_candidate"] is True, "the release-boundary caller must require an explicit candidate tag"
