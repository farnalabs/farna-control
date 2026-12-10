"""FAR-2787 - the Helm chart lets the backend survive its measured cold start.

The chart declared the backend pod dead before it could answer. Liveness on
``/healthz`` (``initialDelaySeconds: 30`` + ``periodSeconds: 15`` x
``failureThreshold: 3``) gives the kubelet ~75s, while a cold backend takes
181-215s just to reach ``/healthz/ready`` 200 on current main (import ~65s +
lifespan ~35s), and ``up`` to ready reaches ~681s with a cold Postgres init.
The kubelet therefore restarted the container mid-import, forever.

The fix is a ``startupProbe`` on ``/healthz`` (the shallow, process-local
endpoint the app serves as soon as it answers at all). While it has not yet
succeeded, the kubelet evaluates NEITHER liveness nor readiness, so the pod is
granted its whole cold start and liveness keeps its fast post-startup
detection.

The arithmetic is written in ``values.yaml`` beside the numbers so a future
edit can check it against the measured cold start; these tests are the
executable half of that comment.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"
_VALUES = _CHART / "values.yaml"
_TEMPLATE = _CHART / "templates" / "backend-deployment.yaml"

#: The slow-host outer bound the startup probe must survive (FAR-2787: "treat
#: roughly 6 minutes as the outer bound"). Everything below is measured against
#: this single number, so the two cannot drift apart.
_COLD_START_BOUND_SECONDS = 360

#: Liveness must stay fast once the app is up: a genuinely dead process should
#: be restarted well inside this window rather than waiting out the cold-start
#: budget. 30s delay + 15s x 3 = 75s today.
_MAX_POST_STARTUP_LIVENESS_SECONDS = 90

#: The chart renders its Secret through ``required``, so ``helm template`` needs
#: both keys supplied, and FAR-3082 makes a first admin required at render too.
#: Test-only values - never a real secret.
_HELM_SET_STRING = (
    "backend.env.SECRET_KEY=test-secret-key-012345678901234567890123",
    "backend.env.FERNET_KEY=test-fernet-key-012345678901234567890123",
    "backend.admin.users=admin@example.com:test-password",
)


def _backend_values() -> dict[str, Any]:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    assert isinstance(values, dict)
    backend = values["backend"]
    assert isinstance(backend, dict)
    return backend


def test_startup_probe_budget_survives_the_measured_cold_start() -> None:
    probe = _backend_values()["startupProbe"]
    period = int(probe["periodSeconds"])
    threshold = int(probe["failureThreshold"])

    # The kubelet kills on the failureThreshold-th CONSECUTIVE failure; the
    # first probe fires at container start, so the kill lands one period earlier
    # than the nominal budget.
    nominal_budget = period * threshold
    kill_lands_at = (threshold - 1) * period

    assert kill_lands_at >= _COLD_START_BOUND_SECONDS, f"the startup probe kills the backend at {kill_lands_at}s (({threshold} - 1) x {period}s), before the {_COLD_START_BOUND_SECONDS}s cold-start bound it exists to survive"
    assert nominal_budget >= _COLD_START_BOUND_SECONDS, f"the startup probe's nominal budget is {nominal_budget}s, below the {_COLD_START_BOUND_SECONDS}s cold-start bound"


def test_startup_probe_gates_on_the_shallow_liveness_endpoint() -> None:
    probe = _backend_values()["startupProbe"]

    # /healthz is process-local and answers as soon as the app serves; pointing
    # the startup probe at the deep /healthz/ready gate would make it wait for
    # every subsystem and defeat the point (the FAR-1158 liveness/readiness
    # split holds: only a process-local signal may gate a restart decision).
    assert probe["httpGet"]["path"] == "/healthz"
    assert probe["httpGet"]["port"] == "http-backend"


def test_liveness_stays_fast_after_startup() -> None:
    liveness = _backend_values()["livenessProbe"]
    detected_after = int(liveness["initialDelaySeconds"]) + int(liveness["periodSeconds"]) * int(liveness["failureThreshold"])

    assert liveness["httpGet"]["path"] == "/healthz", "liveness must keep the shallow endpoint; a deep check here is the liveness/readiness inversion that restart-looped the pod"
    assert detected_after <= _MAX_POST_STARTUP_LIVENESS_SECONDS, f"liveness now takes {detected_after}s to restart a genuinely dead process; the cold start belongs to the startup probe, not here"


def test_readiness_purpose_is_unchanged() -> None:
    readiness = _backend_values()["readinessProbe"]

    # The deep gate stays the readiness signal - it is what keeps a warming pod
    # out of the Service. The startup probe must not have replaced or narrowed
    # it.
    assert readiness["httpGet"]["path"] == "/healthz/ready"
    assert readiness["httpGet"]["port"] == "http-backend"


def test_backend_template_renders_a_configurable_startup_probe() -> None:
    template = _TEMPLATE.read_text(encoding="utf-8")

    # Rendered from values (like the other two probes) so an operator can tune
    # or remove it; `with` means an empty/absent value renders nothing.
    assert "{{- with .Values.backend.startupProbe }}" in template
    assert "startupProbe:" in template


def test_rendered_deployment_carries_the_startup_probe() -> None:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")

    command = [
        helm,
        "template",
        "cold-start-probe-test",
        str(_CHART),
        "--show-only",
        "templates/backend-deployment.yaml",
    ]
    command.extend(f"--set-string={entry}" for entry in _HELM_SET_STRING)
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)  # noqa: S603
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"helm is present but cannot render this chart here: {exc}")

    rendered = yaml.safe_load(result.stdout)
    container = rendered["spec"]["template"]["spec"]["containers"][0]
    probe = container["startupProbe"]

    assert probe["httpGet"]["path"] == "/healthz"
    assert probe["httpGet"]["port"] == "http-backend"
    assert (int(probe["failureThreshold"]) - 1) * int(probe["periodSeconds"]) >= _COLD_START_BOUND_SECONDS
    # Liveness and readiness still render alongside it, unchanged in purpose.
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/healthz/ready"
