"""Helm chart renders Pod Security Admission labels on the Namespace.

Kubernetes reads the ``pod-security.kubernetes.io/*`` keys from namespace labels,
so the chart's ``podSecurity`` values must render under ``metadata.labels``
rather than ``metadata.annotations`` for ``restricted`` admission to apply.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"

_PSA_KEYS = (
    "pod-security.kubernetes.io/enforce",
    "pod-security.kubernetes.io/audit",
    "pod-security.kubernetes.io/warn",
)


def _rendered_namespace(extra_args: list[str] | None = None) -> dict:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")
    command = [
        helm,
        "template",
        "psa-test",
        str(_CHART),
        "--set",
        "backend.env.SECRET_KEY=test-secret-key-012345678901234567890123",
        "--set",
        "backend.env.FERNET_KEY=test-fernet-key-012345678901234567890123",
        "--set-string",
        "backend.admin.users=admin@example.com:test-password",
    ]
    if extra_args is not None:
        command.extend(extra_args)
    result = subprocess.run(  # noqa: S603
        command,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    for doc in yaml.safe_load_all(result.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "Namespace":
            return doc
    raise AssertionError("rendered chart has no Namespace document")


def test_namespace_carries_psa_restricted_labels() -> None:
    namespace = _rendered_namespace()
    labels = namespace["metadata"]["labels"]
    for key in _PSA_KEYS:
        assert labels[key] == "restricted"


def test_psa_keys_are_not_namespace_annotations() -> None:
    namespace = _rendered_namespace()
    annotations = namespace["metadata"].get("annotations") or {}
    for key in _PSA_KEYS:
        assert key not in annotations


def test_psa_enforce_label_is_configurable() -> None:
    namespace = _rendered_namespace(["--set", "podSecurity.enforce=baseline"])
    labels = namespace["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "baseline"
