"""FAR-2707 - structural invariants of the nightly read-only explorer workflow.

CI never exercises ``.github/workflows/`` itself, so these invariants pin the
load-bearing properties of ``nightly-explorer.yml``:

* no ``pull_request`` (or any other write-triggering) trigger, and exactly the
  nightly cron plus ``workflow_dispatch``;
* permissions are exactly ``contents: read`` + ``issues: write`` - the issue is
  the only write surface;
* the credential preflight fails the job loudly when ``EXPLORER_EMAIL`` /
  ``EXPLORER_PASSWORD`` are absent;
* the issue step is guarded by ``has_new`` so an all-clear run opens nothing;
* evidence (raw JSONL, screenshots and the summary) is uploaded on every run;
* a single target, and no configured route touches billing/integrations/admin.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
WORKFLOW_PATH = REPO / ".github" / "workflows" / "nightly-explorer.yml"
CONFIG_PATH = REPO / "configs" / "nightly-explorer.json"

EXPECTED_CRON = "30 3 * * *"
ALLOWED_PERMISSIONS = {"contents": "read", "issues": "write"}


def load_workflow() -> dict[str, Any]:
    assert WORKFLOW_PATH.exists(), f"workflow missing: {WORKFLOW_PATH}"
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "workflow root is not a mapping"
    return data


def on_block(workflow: dict[str, Any]) -> dict[str, Any]:
    """Return the trigger mapping - PyYAML parses the bare key ``on`` as True."""

    block = workflow.get("on", workflow.get(True))
    assert isinstance(block, dict), "top-level 'on' block is not a mapping"
    return block


def jobs(workflow: dict[str, Any]) -> dict[str, Any]:
    block = workflow.get("jobs")
    assert isinstance(block, dict), "workflow jobs is not a mapping"
    assert block, "workflow has no jobs"
    return block


def only_job(workflow: dict[str, Any]) -> dict[str, Any]:
    block = jobs(workflow)
    assert len(block) == 1, f"expected exactly one explorer job, found {sorted(block)}"
    return next(iter(block.values()))


def steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    block = job.get("steps")
    assert isinstance(block, list), "explorer job steps is not a list"
    assert block, "explorer job has no steps"
    return block


def test_has_no_pull_request_or_push_trigger() -> None:
    triggers = set(on_block(load_workflow()))

    assert triggers == {"schedule", "workflow_dispatch"}, f"unexpected triggers: {sorted(triggers)}"
    forbidden = {"pull_request", "pull_request_target", "push", "workflow_run", "repository_dispatch"}
    assert triggers.isdisjoint(forbidden), f"write-triggering event present: {sorted(triggers & forbidden)}"


def test_schedule_is_the_nightly_cron() -> None:
    schedule = on_block(load_workflow())["schedule"]

    assert schedule == [{"cron": EXPECTED_CRON}]


def test_permissions_are_exactly_contents_read_and_issues_write() -> None:
    workflow = load_workflow()

    assert workflow.get("permissions") == ALLOWED_PERMISSIONS
    for name, job in jobs(workflow).items():
        job_permissions = job.get("permissions")
        if job_permissions is None:
            continue
        assert isinstance(job_permissions, dict), f"job {name} permissions is not a mapping"
        assert set(job_permissions) <= set(ALLOWED_PERMISSIONS), f"job {name} broadens permissions: {job_permissions}"
        for scope, level in job_permissions.items():
            assert level == ALLOWED_PERMISSIONS[scope], f"job {name} sets {scope}: {level}"


def test_preflight_refuses_to_run_without_the_read_only_credentials() -> None:
    job = only_job(load_workflow())
    job_env = job.get("env") or {}

    assert job_env.get("EXPLORER_EMAIL") == "${{ secrets.EXPLORER_EMAIL }}"
    assert job_env.get("EXPLORER_PASSWORD") == "${{ secrets.EXPLORER_PASSWORD }}"

    preflight = next((step for step in steps(job) if "preflight" in str(step.get("name", "")).lower()), None)
    assert preflight is not None, "no preflight step found"
    run = str(preflight.get("run", ""))
    assert "EXPLORER_EMAIL" in run
    assert "EXPLORER_PASSWORD" in run
    assert "exit 1" in run


def test_the_crawl_step_cannot_open_an_issue_on_its_own() -> None:
    job = only_job(load_workflow())
    crawl = next(step for step in steps(job) if step.get("id") == "explore")

    run = str(crawl.get("run", ""))
    assert "--report-only" in run
    assert "--github-output" in run


def test_issue_step_is_guarded_by_has_new() -> None:
    job = only_job(load_workflow())
    report_steps = [step for step in steps(job) if "--stage report" in str(step.get("run", ""))]
    assert len(report_steps) == 1, f"expected exactly one report step, found {len(report_steps)}"
    issue_step = report_steps[0]
    assert issue_step.get("if") == "steps.explore.outputs.has_new == 'true'"
    assert "issue" in str(issue_step.get("name", "")).lower()


def test_evidence_is_uploaded_on_every_run() -> None:
    job = only_job(load_workflow())
    upload = next((step for step in steps(job) if str(step.get("uses", "")).startswith("actions/upload-artifact@")), None)

    assert upload is not None, "no artifact upload step found"
    assert upload.get("if") == "always()", "evidence must upload even when the crawl fails"
    paths = str((upload.get("with") or {}).get("path", ""))
    assert ".nightly-explorer" in paths
    assert "screenshots" in paths or ".nightly-explorer/**" in paths


def test_concurrency_guard_is_present() -> None:
    concurrency = load_workflow().get("concurrency")

    assert isinstance(concurrency, dict)
    assert concurrency.get("group") == "nightly-explorer"
    assert concurrency.get("cancel-in-progress") is False


def test_single_target_is_control_farna_dev() -> None:
    job = only_job(load_workflow())
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    assert (job.get("env") or {}).get("EXPLORER_BASE_URL") == "https://control.farna.dev"
    assert config["target"]["base_url"] == "https://control.farna.dev"
    assert "read-only" in config["target"]["account"].lower() or "read only" in config["target"]["account"].lower()


def test_configured_routes_never_touch_denied_areas() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    routes = [route["path"] for route in config["routes"]]

    assert routes, "config declares no routes"
    for route in routes:
        lowered = route.lower()
        for marker in ("billing", "integrations", "admin"):
            assert marker not in lowered, f"configured route {route} hits the denied marker {marker}"


def test_login_selectors_are_configured() -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    login = config["login"]

    assert login["path"] == "/login"
    for key in ("email_selector", "password_selector", "submit_selector"):
        assert login.get(key), f"login.{key} is not configured"
