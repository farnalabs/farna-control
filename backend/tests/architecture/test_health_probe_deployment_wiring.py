"""Architecture test: the shipped deployment health-probe wiring stays intact.

The product map (``docs/product-map/infra/health-checks.md``) makes three
deployment-level claims about how health is observed in production:

- Fly's ``[[http_service.checks]]`` readiness probe targets ``/healthz/ready``
  (the deployment-scoped gate a rolling deploy waits on);
- the worker process group carries its own top-level ``[checks.worker_health]``
  probe (ADR 021) so a machine that is up but running no SAQ workers is visible
  to ``fly checks list`` instead of silently wedged;
- the external ``.github/workflows/uptime-monitor.yml`` off-platform probe is
  gone, replaced by the product's own in-app alerting (FAR-400 / FAR-1156).

These are config/artefact claims with no unit-test home, so a well-meaning
edit to ``fly.toml`` or a workflow re-add could silently break them while the
application test suite stayed green. This module pins the shipped artefacts
directly.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_FLY_TOML = _REPO_ROOT / "fly.toml"
_UPTIME_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "uptime-monitor.yml"


def _fly_config() -> dict:
    with _FLY_TOML.open("rb") as handle:
        return tomllib.load(handle)


def test_fly_http_service_check_probes_readiness() -> None:
    """The Fly service check probes ``/healthz/ready``, not the advisory liveness path."""
    http_service = _fly_config().get("http_service")
    assert isinstance(http_service, dict), "fly.toml must declare an [http_service] block"
    checks = http_service.get("checks")
    assert isinstance(checks, list), "fly.toml [http_service].checks must be a list of [[http_service.checks]] probes"
    assert checks, "fly.toml [http_service] must declare at least one [[http_service.checks]] probe"
    readiness = [check for check in checks if check.get("path") == "/healthz/ready"]
    assert readiness, "fly.toml has no [[http_service.checks]] probe of /healthz/ready - the deployment readiness gate is gone"
    assert readiness[0].get("method") == "GET", "the readiness [[http_service.checks]] probe must use GET"


def test_fly_worker_process_group_has_a_toplevel_health_check() -> None:
    """The worker group's health is observed via top-level ``[checks.worker_health]``.

    It must stay top-level (inside ``[http_service]`` it would not apply to the
    worker process group) and it must target the worker group alone.
    """
    config = _fly_config()
    checks = config.get("checks")
    assert isinstance(checks, dict), "fly.toml must declare a top-level [checks] block (ADR 021)"
    worker_health = checks.get("worker_health")
    assert isinstance(worker_health, dict), "fly.toml [checks] is missing [checks.worker_health] - a worker running no SAQ processes is invisible again"
    assert worker_health.get("processes") == ["worker"], "the worker_health check must apply to the worker process group only"
    assert worker_health.get("type") == "http", "the worker_health check must be an HTTP liveness probe"

    http_service = config.get("http_service") or {}
    nested_ports = {check.get("port") for check in http_service.get("checks") or [] if isinstance(check, dict)}
    assert worker_health.get("port") not in nested_ports, "the worker_health check must not be duplicated under [[http_service.checks]] (it would not reach the worker group)"


def test_external_uptime_monitor_workflow_is_removed() -> None:
    """The off-platform ``uptime-monitor`` workflow stays removed.

    It false-fired and GitHub dropped its cron (FAR-492 / FAR-1512); the
    product now alerts through its own in-app channels. Re-adding it would
    resurrect a probe the product explicitly retired.
    """
    assert not _UPTIME_WORKFLOW.exists(), f"{_UPTIME_WORKFLOW.relative_to(_REPO_ROOT)} exists again - the external uptime probe was removed in favour of in-app alerting (FAR-400 / FAR-1156)"
    workflows_dir = _REPO_ROOT / ".github" / "workflows"
    stale = sorted(path.name for path in workflows_dir.glob("*.yml") if "uptime-monitor" in path.read_text(encoding="utf-8"))
    assert not stale, "workflows still reference the removed uptime-monitor probe: " + ", ".join(stale)
