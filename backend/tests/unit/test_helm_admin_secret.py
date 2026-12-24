"""FAR-3082 - the Helm first admin comes from a Secret and closes browser setup.

Kubernetes is the enterprise automated path, so the first admin must come from
the customer's secret manager: never the browser first-run setup screen and
never a plaintext value in the pod spec.

The chart therefore:

* seeds ``FARNA_CONTROL_USERS`` from ``backend.admin.existingSecret`` (the
  preferred, operator-managed Secret) or, for a quick start, from
  ``backend.admin.users`` rendered into the chart's own Secret;
* fails at render when both are empty, or when the retired plain
  ``backend.env.FARNA_CONTROL_USERS`` form is used;
* renders ``FARNA_CONTROL_FIRST_RUN_SETUP=false`` so the browser setup screen is
  closed.

A render test executes ``helm template`` when ``helm`` is available (the pattern
``test_helm_cold_start_probes.py`` uses); the structural assertions read the
templates directly so they still run without a helm binary.
"""

from __future__ import annotations

import base64
import copy
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"
_VALUES = _CHART / "values.yaml"
_SECRET_TEMPLATE = _CHART / "templates" / "secret.yaml"
_DEPLOYMENT_TEMPLATE = _CHART / "templates" / "backend-deployment.yaml"

#: Minimal values satisfying the chart's other ``required`` secrets so a render
#: reaches the admin logic. Test-only keys - never a real secret.
_BASE_VALUES: dict[str, Any] = {
    "backend": {
        "env": {
            "SECRET_KEY": "test-secret-key-012345678901234567890123",
            "FERNET_KEY": "test-fernet-key-012345678901234567890123",
        }
    }
}


def _values(**admin: Any) -> dict[str, Any]:
    """Base render values with an explicit ``backend.admin`` block."""
    values = copy.deepcopy(_BASE_VALUES)
    values["backend"]["admin"] = admin
    return values


def _render(values: dict[str, Any], tmp_path: Path, *, show_only: str | None = None) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")

    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values), encoding="utf-8")
    command = [helm, "template", "admin-test", str(_CHART), "-f", str(values_file)]
    if show_only is not None:
        command += ["--show-only", show_only]
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=120)  # noqa: S603


def _render_ok(values: dict[str, Any], tmp_path: Path, *, show_only: str | None = None) -> dict[str, Any]:
    result = _render(values, tmp_path, show_only=show_only)
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    assert len(docs) == 1
    return docs[0]


def _users_env(container: dict[str, Any]) -> dict[str, Any]:
    env = {entry["name"]: entry for entry in container["env"]}
    assert "FARNA_CONTROL_USERS" in env, "the backend container must carry FARNA_CONTROL_USERS"
    return env["FARNA_CONTROL_USERS"]


# --------------------------------------------------------------------------
# values.yaml default shape
# --------------------------------------------------------------------------


def test_admin_defaults_are_empty_and_never_a_literal_secret() -> None:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    assert values["backend"]["admin"] == {
        "existingSecret": "",
        "existingSecretKey": "FARNA_CONTROL_USERS",
        "users": "",
    }


# --------------------------------------------------------------------------
# Render-failure contract
# --------------------------------------------------------------------------


def test_missing_admin_fails_at_render(tmp_path: Path) -> None:
    result = _render(copy.deepcopy(_BASE_VALUES), tmp_path)

    assert result.returncode != 0, "the chart must refuse to render without a first admin"
    combined = (result.stdout + result.stderr).lower()
    assert "backend.admin.existingsecret" in combined, "the failure must name backend.admin.existingSecret"
    assert "backend.admin.users" in combined, "the failure must name backend.admin.users"


def test_legacy_plain_env_admin_is_rejected(tmp_path: Path) -> None:
    values = copy.deepcopy(_BASE_VALUES)
    values["backend"]["env"]["FARNA_CONTROL_USERS"] = "admin:admin"
    values["backend"]["admin"] = {"users": "admin@example.com:safe-password"}

    result = _render(values, tmp_path)

    assert result.returncode != 0, "backend.env.FARNA_CONTROL_USERS must be refused (pre-alpha, no compatibility tax)"
    combined = result.stdout + result.stderr
    assert "backend.admin" in combined.lower(), "the failure must point at backend.admin"


# --------------------------------------------------------------------------
# existingSecret path (preferred)
# --------------------------------------------------------------------------


def test_existing_secret_renders_a_secret_key_ref(tmp_path: Path) -> None:
    deployment = _render_ok(
        _values(existingSecret="farna-control-admin", existingSecretKey="ADMIN_USERS"),
        tmp_path,
        show_only="templates/backend-deployment.yaml",
    )
    users_env = _users_env(deployment["spec"]["template"]["spec"]["containers"][0])

    assert "value" not in users_env, "the admin credential must never be a plaintext env value"
    ref = users_env["valueFrom"]["secretKeyRef"]
    assert ref["name"] == "farna-control-admin"
    assert ref["key"] == "ADMIN_USERS"


def test_existing_secret_key_defaults_to_users(tmp_path: Path) -> None:
    deployment = _render_ok(
        _values(existingSecret="farna-control-admin"),
        tmp_path,
        show_only="templates/backend-deployment.yaml",
    )
    users_env = _users_env(deployment["spec"]["template"]["spec"]["containers"][0])

    assert users_env["valueFrom"]["secretKeyRef"]["key"] == "FARNA_CONTROL_USERS"


def test_existing_secret_does_not_render_users_into_the_chart_secret(tmp_path: Path) -> None:
    secret = _render_ok(
        _values(existingSecret="farna-control-admin"),
        tmp_path,
        show_only="templates/secret.yaml",
    )

    assert "FARNA_CONTROL_USERS" not in secret["data"], "an operator-managed Secret owns the credential; the chart must not also render it"


# --------------------------------------------------------------------------
# users path (quick start)
# --------------------------------------------------------------------------


def test_users_renders_the_chart_secret_and_a_secret_key_ref(tmp_path: Path) -> None:
    values = _values(users="admin@example.com:s3cret-pass")

    secret = _render_ok(values, tmp_path, show_only="templates/secret.yaml")
    encoded = secret["data"]["FARNA_CONTROL_USERS"]
    assert base64.b64decode(encoded).decode() == "admin@example.com:s3cret-pass"

    deployment = _render_ok(values, tmp_path, show_only="templates/backend-deployment.yaml")
    users_env = _users_env(deployment["spec"]["template"]["spec"]["containers"][0])
    assert "value" not in users_env, "the admin credential must never be a plaintext env value"
    ref = users_env["valueFrom"]["secretKeyRef"]
    assert ref["name"] == secret["metadata"]["name"], "the deployment must reference the chart Secret that holds the value"
    assert ref["key"] == "FARNA_CONTROL_USERS"


# --------------------------------------------------------------------------
# Browser setup stays closed; the ConfigMap never carries the credential
# --------------------------------------------------------------------------


def test_first_run_setup_is_explicitly_false(tmp_path: Path) -> None:
    configmap = _render_ok(
        _values(existingSecret="farna-control-admin"),
        tmp_path,
        show_only="templates/configmap.yaml",
    )

    assert configmap["data"]["FARNA_CONTROL_FIRST_RUN_SETUP"] == "false"


def test_first_run_setup_is_false_in_the_template_source() -> None:
    text = (_CHART / "templates" / "configmap.yaml").read_text(encoding="utf-8")

    assert 'FARNA_CONTROL_FIRST_RUN_SETUP: "false"' in text


def test_configmap_never_carries_the_admin_credential(tmp_path: Path) -> None:
    configmap = _render_ok(
        _values(users="admin@example.com:s3cret-pass"),
        tmp_path,
        show_only="templates/configmap.yaml",
    )

    assert "FARNA_CONTROL_USERS" not in configmap["data"]


# --------------------------------------------------------------------------
# Structural guards (run without a helm binary)
# --------------------------------------------------------------------------


def test_backend_template_excludes_users_from_the_plain_env_range() -> None:
    text = _DEPLOYMENT_TEMPLATE.read_text(encoding="utf-8")

    assert '(ne $key "FARNA_CONTROL_USERS")' in text, "FARNA_CONTROL_USERS must never be rendered from the plain backend.env range"


def test_backend_template_excludes_first_run_setup_from_the_plain_env_range() -> None:
    text = _DEPLOYMENT_TEMPLATE.read_text(encoding="utf-8")

    assert '(ne $key "FARNA_CONTROL_FIRST_RUN_SETUP")' in text, "FARNA_CONTROL_FIRST_RUN_SETUP must never be rendered from the plain backend.env range, or a value there would override the ConfigMap's closed gate"


def test_first_run_setup_cannot_be_overridden_through_the_plain_env_range(tmp_path: Path) -> None:
    values = _values(users="admin@example.com:s3cret-pass")
    values["backend"]["env"]["FARNA_CONTROL_FIRST_RUN_SETUP"] = "true"

    deployment = _render_ok(values, tmp_path, show_only="templates/backend-deployment.yaml")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}

    assert "FARNA_CONTROL_FIRST_RUN_SETUP" not in env, "a backend.env value must not override the ConfigMap's FARNA_CONTROL_FIRST_RUN_SETUP=false"


def test_secret_template_renders_users_only_without_an_existing_secret() -> None:
    text = _SECRET_TEMPLATE.read_text(encoding="utf-8")

    assert "if and (not .Values.saqRunnerOnly) $admin.users (not $admin.existingSecret)" in text, "backend.admin.users is rendered only when no operator Secret is used and the release is not runner-only"


def test_secret_template_requires_admin_and_guards_a_malformed_users_value() -> None:
    # Runs without helm: CI's Test (Backend) job does not install helm, so this is
    # the static pin of the render-fail contract.
    text = _SECRET_TEMPLATE.read_text(encoding="utf-8")

    assert "the first admin is required" in text, "the chart must name the missing-admin failure"
    assert "backend.admin.existingSecret" in text, "the failure must name the preferred existingSecret path"
    assert "backend.admin.users" in text, "the failure must name the users path"
    # The seeder silently ignores an entry with no colon, so the chart must fail
    # at render rather than leave the operator locked out.
    assert 'contains ":"' in text, "backend.admin.users must be rejected at render when it has no colon"


def test_backend_template_excludes_saq_auth_password_from_the_plain_env_range() -> None:
    text = _DEPLOYMENT_TEMPLATE.read_text(encoding="utf-8")

    assert '(ne $key "SAQ_AUTH_PASSWORD")' in text, "SAQ_AUTH_PASSWORD must never be rendered from the plain backend.env range"
    assert "key: SAQ_AUTH_PASSWORD" in text, "SAQ_AUTH_PASSWORD must be read from the chart Secret via secretKeyRef"


def test_backend_pod_has_no_plaintext_saq_auth_password(tmp_path: Path) -> None:
    values = _values(users="admin@example.com:s3cret-pass")
    values["backend"]["env"]["SAQ_AUTH_PASSWORD"] = "saq-web-secret-value"

    deployment = _render_ok(values, tmp_path, show_only="templates/backend-deployment.yaml")
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry for entry in container["env"]}

    assert "SAQ_AUTH_PASSWORD" in env, "the backend must still receive SAQ auth"
    saq_env = env["SAQ_AUTH_PASSWORD"]
    assert "value" not in saq_env, "SAQ_AUTH_PASSWORD must not be a plaintext env value"
    ref = saq_env["valueFrom"]["secretKeyRef"]
    assert ref["key"] == "SAQ_AUTH_PASSWORD"
    assert ref["name"].endswith("-secrets"), "SAQ_AUTH_PASSWORD must be read from the chart Secret"
    assert all(entry.get("value") != "saq-web-secret-value" for entry in container["env"]), "the SAQ password must not leak as a plaintext env value anywhere"
