"""FAR-2707 - structural invariants of the nightly read-only explorer workflow.

CI never exercises ``.github/workflows/`` itself, so these invariants pin the
load-bearing properties of ``nightly-explorer.yml`` and of the config it drives:

* no ``pull_request`` (or any other write-triggering) trigger, and exactly the
  nightly cron plus ``workflow_dispatch``;
* permissions are exactly ``contents: read`` + ``issues: write`` - the issue is
  the only write surface;
* the credential preflight fails the job loudly when ``EXPLORER_EMAIL`` /
  ``EXPLORER_PASSWORD`` are absent;
* the issue step is guarded by ``has_new`` OR a recurring finding, so an
  all-clear run opens nothing but a repeat is still reported;
* evidence (raw JSONL, screenshots and the summary) is uploaded on every run;
* a single target, and no configured route touches billing/integrations/admin;
* every configured route is reachable by the READ-ONLY role: it is a real
  non-redirect Vue route and carries ``minimum_role: viewer``. A viewer that
  gets a 403 on an admin page is a nightly false positive, so admin-only pages
  are not in the list at all.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
WORKFLOW_PATH = REPO / ".github" / "workflows" / "nightly-explorer.yml"
CONFIG_PATH = REPO / "configs" / "nightly-explorer.json"
ROUTER_PATH = REPO / "frontend" / "src" / "router" / "index.ts"
DRIVE_PATH = REPO / "scripts" / "explorer" / "drive.mjs"


def safety_module() -> Any:
    """Import ``scripts/explorer/safety.py`` - the single source of truth.

    The architecture test must not re-implement the deny list (a substring
    check missed percent-encoded routes); it calls the same predicate the
    driver and startup check call.
    """

    scripts = str(REPO / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("explorer.safety")


EXPECTED_CRON = "30 3 * * *"
ALLOWED_PERMISSIONS = {"contents": "read", "issues": "write"}

#: Pages whose manifest gate is admin / system-admin only. A read-only account
#: cannot open them, so they are not crawled.
ADMIN_ONLY_ROUTES = (
    "/settings/monitoring",  # system.config.manage
    "/settings/rate-limits",  # *admin
    "/settings/license",  # org.license.manage
    "/settings/runtime-config",  # *admin
    "/settings/error-forwarders",  # *admin
    "/settings/teams",  # *admin
    "/settings/sso",  # *admin
    "/settings/email",  # *admin
)

#: Routes that redirect (or are a legacy alias) and would now fail the crawl's
#: unexpected-redirect check if listed.
REDIRECTING_ROUTES = ("/dashboard", "/remy", "/settings/remy", "/admin/remy")


def load_workflow() -> dict[str, Any]:
    assert WORKFLOW_PATH.exists(), f"workflow missing: {WORKFLOW_PATH}"
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "workflow root is not a mapping"
    return data


def load_config() -> dict[str, Any]:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    assert isinstance(config, dict), "config root is not a mapping"
    return config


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
    assert '--evidence-dir "$EVIDENCE_DIR"' in run, "the crawl must write to the workflow's EVIDENCE_DIR"


def test_issue_step_is_guarded_by_has_new_or_a_repeat() -> None:
    job = only_job(load_workflow())
    report_steps = [step for step in steps(job) if "--stage report" in str(step.get("run", ""))]
    assert len(report_steps) == 1, f"expected exactly one report step, found {len(report_steps)}"
    issue_step = report_steps[0]
    condition = str(issue_step.get("if"))
    assert "steps.explore.outputs.has_new == 'true'" in condition
    assert "repeated_count" in condition
    assert "> 0" in condition
    assert "issue" in str(issue_step.get("name", "")).lower()
    assert '--evidence-dir "$EVIDENCE_DIR"' in str(issue_step.get("run", ""))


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
    config = load_config()

    assert (job.get("env") or {}).get("EXPLORER_BASE_URL") == "https://control.farna.dev"
    assert config["target"]["base_url"] == "https://control.farna.dev"
    assert "read-only" in config["target"]["account"].lower() or "read only" in config["target"]["account"].lower()


def test_configured_routes_never_touch_denied_areas() -> None:
    """Call the policy predicate, never a re-implemented substring check.

    The old substring check here would have missed ``/%61dmin``.
    """

    routes = load_config()["routes"]

    assert routes, "config declares no routes"
    violations = safety_module().check_routes(routes)
    assert not violations, f"a configured route hits the safety deny list: {violations}"


def test_the_policy_rejects_percent_encoded_denied_routes() -> None:
    safety = safety_module()

    for encoded, marker in (("/%61dmin", "admin"), ("/b%69lling", "billing"), ("/integrat%69ons", "integrations")):
        assert safety.denied_route_marker(encoded) == marker, encoded


def test_no_configured_route_is_admin_only_for_the_read_only_role() -> None:
    routes = {route["path"] for route in load_config()["routes"]}

    removed = routes & set(ADMIN_ONLY_ROUTES)
    assert not removed, f"a read-only crawl cannot open admin-only pages: {sorted(removed)}"


def test_no_configured_route_redirects() -> None:
    routes = {route["path"] for route in load_config()["routes"]}

    redirecting = routes & set(REDIRECTING_ROUTES)
    assert not redirecting, f"a redirecting route fails the unexpected-redirect check: {sorted(redirecting)}"


def test_every_configured_route_is_a_real_non_redirect_vue_route() -> None:
    router_source = ROUTER_PATH.read_text(encoding="utf-8")
    config = load_config()

    for route in config["routes"]:
        matches = [match.start() for match in re.finditer(re.escape(f"path: '{route['path']}'"), router_source)]
        assert matches, f"route {route['path']} is not declared in frontend/src/router/index.ts"
        for start in matches:
            tail = router_source[start : start + 400]
            assert "redirect:" not in tail.split("component:")[0], f"route {route['path']} redirects"


def test_every_configured_route_is_viewer_reachable() -> None:
    config = load_config()

    for route in config["routes"]:
        assert route.get("minimum_role") == "viewer", f"route {route['path']} is not viewer-reachable"


def test_route_ignore_patterns_are_scoped_to_read_only_false_positives() -> None:
    """Ignore patterns exist only for reads a viewer legitimately 403s on."""

    allowed_by_route = {
        "/settings/notifications": ("/api/v1/notifications/in-app/preferences",),
        "/settings/mcp": ("/api/v1/api-keys", "/api/v1/mcp/oauth/clients"),
        # The governance page renders the same API-key and MCP OAuth client
        # panels, so a viewer is refused both reads there too - the page must
        # not expose keys to a viewer. Both were recorded by the first live
        # crawl (FAR-2707).
        "/governance": ("/api/v1/api-keys", "/api/v1/mcp/oauth/clients"),
    }
    for route in load_config()["routes"]:
        patterns = route.get("ignore") or []
        allowed = allowed_by_route.get(route["path"], ())
        for pattern in patterns:
            assert str(pattern).startswith("403 "), f"{route['path']} ignores a non-403: {pattern}"
            assert any(endpoint in str(pattern) for endpoint in allowed), f"{route['path']} ignores an unexpected endpoint: {pattern}"


def test_the_config_declares_the_read_only_verification() -> None:
    auth = load_config()["auth"]

    assert auth["verify_endpoint"] == "/api/v1/auth/me"
    assert auth["role_field"] == "org_role"
    assert auth["read_only_role"] == "viewer"
    # A system admin writes independently of org_role, so a viewer role alone is
    # not read-only. The driver must see is_system_admin === false.
    assert auth["require_not_system_admin"] is True


def test_the_guard_whitelist_matches_the_driver() -> None:
    """The config's allowlist and the driver constant must not drift."""

    config = load_config()["guard"]
    config_paths = set(config["allowed_post_paths"])
    config_prefixes = set(config.get("allowed_post_prefixes") or [])
    source = DRIVE_PATH.read_text(encoding="utf-8")
    declared = re.search(r"AUTH_POST_PATHS = Object\.freeze\(\[([^\]]*)\]\)", source)
    assert declared is not None, "drive.mjs no longer declares AUTH_POST_PATHS"
    driver_paths = set(re.findall(r"'([^']+)'", declared.group(1)))
    declared_prefixes = re.search(r"AUTH_POST_PREFIXES = Object\.freeze\(\[([^\]]*)\]\)", source)
    assert declared_prefixes is not None, "drive.mjs no longer declares AUTH_POST_PREFIXES"
    driver_prefixes = set(re.findall(r"'([^']+)'", declared_prefixes.group(1)))

    assert config_paths == driver_paths
    assert config_paths == {"/api/v1/auth/login", "/api/v1/auth/refresh"}
    assert config_prefixes == driver_prefixes
    assert config_prefixes == {"/api/v1/auth/org-login/"}
    assert "/api/v1/auth/logout" not in config_paths, "a read-only crawl must never be able to log itself out"
    assert not any("logout" in prefix for prefix in config_prefixes)


def test_the_dead_config_keys_are_wired_or_deleted() -> None:
    config = load_config()
    main_source = (REPO / "scripts" / "explorer" / "main.py").read_text(encoding="utf-8")

    triage_block = config.get("triage") or {}
    assert "false_positive_default_accepted" not in triage_block, "a default acceptance fabricates the triage rate"
    assert "top_n_new_findings" in triage_block
    assert "top_n_new_findings" in main_source
    assert config["issue"]["title_prefix"] == "[nightly-explorer]"
    assert "title_prefix" in main_source


def test_login_selectors_are_configured() -> None:
    login = load_config()["login"]

    # /login is the two-step entry: it asks for an org slug, then navigates to
    # /login/:slug, which renders OrgLoginView. Going straight at /login/default
    # skips that step, so the form ids are the org-login-* ones - the login-*
    # ids belong to LoginView's slug page and are never rendered on this route.
    assert login["path"] == "/login/default"
    for key in ("email_selector", "password_selector", "submit_selector"):
        assert login.get(key), f"login.{key} is not configured"
    assert login["email_selector"] == '[data-testid="org-login-email"]'
    assert login["password_selector"] == '[data-testid="org-login-password"]'
    assert login["submit_selector"] == '[data-testid="org-login-submit"]'
