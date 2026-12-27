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
_NAMESPACE_TEMPLATE = _CHART / "templates" / "namespace.yaml"

_PSA_KEYS = (
    "pod-security.kubernetes.io/enforce",
    "pod-security.kubernetes.io/audit",
    "pod-security.kubernetes.io/warn",
)


def _metadata_block(header: str) -> list[str]:
    lines = _NAMESPACE_TEMPLATE.read_text(encoding="utf-8").splitlines()
    header_line = f"  {header}:"
    assert header_line in lines, f"{_NAMESPACE_TEMPLATE.name} has no {header} block"
    block: list[str] = []
    for line in lines[lines.index(header_line) + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return block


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
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell, no untrusted input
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


def test_psa_keys_are_template_labels_not_annotations() -> None:
    labels = "\n".join(_metadata_block("labels"))
    annotations = "\n".join(_metadata_block("annotations"))
    for key in _PSA_KEYS:
        assert key in labels
        assert key not in annotations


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
