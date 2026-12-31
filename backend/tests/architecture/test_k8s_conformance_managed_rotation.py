"""Architecture guard: the managed Kubernetes conformance rotation and its documented secrets stay in sync."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "k8s-conformance.yml"
PARITY_DOC_PATH = REPO_ROOT / "docs" / "deployment" / "k8s-conformance-parity.md"

_WEEK_ARM_RE = re.compile(r'(\d+)\) CLOUD="([a-z]+)"')
_SECRET_ARM_RE = re.compile(r'([a-z]+)\) SECRET="(K8S_CONFORMANCE_[A-Z]+_KUBECONFIG)"')


def _pick_script() -> str:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    for step in workflow["jobs"]["pick"]["steps"]:
        if step.get("id") == "pick":
            script = step.get("run")
            assert isinstance(script, str)
            return script
    raise AssertionError("pick job has no step with id 'pick'")


def _parity_doc() -> str:
    return PARITY_DOC_PATH.read_text(encoding="utf-8")


def test_pick_script_rotates_weekly_arms_over_three_clouds() -> None:
    script = _pick_script()
    assert "case $(( 10#$WEEK % 3 )) in" in script
    assert "% 4" not in script
    arms = {int(week): cloud for week, cloud in _WEEK_ARM_RE.findall(script)}
    assert arms == {0: "eks", 1: "aks", 2: "gke"}


def test_secret_arms_map_each_cloud_to_its_kubeconfig_secret() -> None:
    script = _pick_script()
    secrets = dict(_SECRET_ARM_RE.findall(script))
    assert secrets == {
        "eks": "K8S_CONFORMANCE_EKS_KUBECONFIG",
        "aks": "K8S_CONFORMANCE_AKS_KUBECONFIG",
        "gke": "K8S_CONFORMANCE_GKE_KUBECONFIG",
    }


def test_parity_doc_names_every_rotated_cloud_and_secret() -> None:
    script = _pick_script()
    doc = _parity_doc()
    clouds = {cloud for _, cloud in _WEEK_ARM_RE.findall(script)}
    secrets = dict(_SECRET_ARM_RE.findall(script))
    for cloud in sorted(clouds):
        assert cloud.upper() in doc
        assert secrets[cloud] == f"K8S_CONFORMANCE_{cloud.upper()}_KUBECONFIG"
        assert secrets[cloud] in doc
    assert "three weeks" in doc
    assert "all three" in doc
    assert "four weeks" not in doc
    assert "all four" not in doc


def test_doks_is_absent_from_rotation_and_parity_doc() -> None:
    script = _pick_script()
    doc = _parity_doc()
    assert "doks" not in script
    assert "K8S_CONFORMANCE_DOKS_KUBECONFIG" not in script
    assert "DOKS" not in doc
    assert "K8S_CONFORMANCE_DOKS_KUBECONFIG" not in doc
