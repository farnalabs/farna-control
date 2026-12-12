"""FAR-3159: pin junit emission for the integration suites.

The merge-train and deploy integration shards retry a failed shard once, so a
flaky shard can pass on attempt 2, the run goes green, and the only trace is a
``::warning::`` annotation. These wiring tests fail if the per-attempt junit XML,
the attempt-1 flake copy, or the artifact uploads are removed or renamed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

MERGE_VALIDATE = WORKFLOWS / "merge-validate.yml"
DEPLOY = WORKFLOWS / "deploy.yml"
MAIN_INTEGRATION = WORKFLOWS / "main-integration.yml"

#: The job in each workflow that runs the sharded (or single) integration suite.
INTEGRATION_JOB = {
    MERGE_VALIDATE: "integration",
    DEPLOY: "integration-tests",
    MAIN_INTEGRATION: "integration",
}

#: The junit artifact name each workflow must publish.
JUNIT_ARTIFACT = {
    MERGE_VALIDATE: "junit-integration-shard-${{ matrix.shard }}",
    DEPLOY: "junit-deploy-integration-shard-${{ matrix.shard }}",
    MAIN_INTEGRATION: "junit-integration-main",
}

ALL_WORKFLOWS = [MERGE_VALIDATE, DEPLOY, MAIN_INTEGRATION]
RETRYING_WORKFLOWS = [MERGE_VALIDATE, DEPLOY]


def _steps(path: Path) -> list[dict[str, Any]]:
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    job = workflow["jobs"][INTEGRATION_JOB[path]]
    return list(job["steps"])


def _integration_step(path: Path) -> dict[str, Any]:
    """The one step that runs the integration pytest selection (non-vacuous)."""
    return next(step for step in _steps(path) if "pytest tests/integration/" in (step.get("run") or ""))


def _upload_step(path: Path, name: str) -> dict[str, Any]:
    """The upload-artifact step publishing ``name`` (non-vacuous)."""
    return next(step for step in _steps(path) if str(step.get("uses") or "").startswith("actions/upload-artifact@") and (step.get("with") or {}).get("name") == name)


def _flake_upload_step(path: Path) -> dict[str, Any]:
    """The upload-artifact step whose artifact name marks flake evidence."""
    return next(step for step in _steps(path) if str(step.get("uses") or "").startswith("actions/upload-artifact@") and "flake" in str((step.get("with") or {}).get("name") or ""))


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=lambda p: p.name)
def test_integration_step_emits_junit_xml(path: Path) -> None:
    """A run with no junit XML cannot tell a flake from a clean pass."""
    assert "--junitxml=" in _integration_step(path)["run"]


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=lambda p: p.name)
def test_junit_artifact_is_uploaded(path: Path) -> None:
    """The junit XML must leave the runner, or it is lost with the sandbox."""
    step = _upload_step(path, JUNIT_ARTIFACT[path])
    assert step["if"] == "always()"
    assert step["with"]["if-no-files-found"] == "ignore"
    assert step["with"]["path"].startswith("${{ runner.temp }}/junit/")


@pytest.mark.parametrize("path", RETRYING_WORKFLOWS, ids=lambda p: p.name)
def test_flake_artifact_is_uploaded(path: Path) -> None:
    """Attempt-1 failures are overwritten by the retry, so they are copied out."""
    step = _flake_upload_step(path)
    assert step["if"] == "always()"
    assert step["with"]["if-no-files-found"] == "ignore"
    assert step["with"]["path"].startswith("${{ runner.temp }}/junit/flake-")


@pytest.mark.parametrize("path", RETRYING_WORKFLOWS, ids=lambda p: p.name)
def test_retrying_integration_step_preserves_the_failed_attempt(path: Path) -> None:
    """The failing attempt's XML must be copied aside before the retry runs."""
    assert "flake-" in _integration_step(path)["run"]


@pytest.mark.parametrize("path", ALL_WORKFLOWS, ids=lambda p: p.name)
def test_junit_paths_stay_under_runner_temp(path: Path) -> None:
    """Writing the XML outside the runner temp dir would not be uploaded."""
    run = _integration_step(path)["run"]
    junit_paths = re.findall(r"--junitxml=(\S+)", run)
    assert junit_paths
    for junit_path in junit_paths:
        assert junit_path.startswith('"${RUNNER_TEMP}/junit/')
