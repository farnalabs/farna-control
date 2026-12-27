"""Architecture guard: the managed Kubernetes conformance rotation cannot drift.

FAR-3636 added DigitalOcean Kubernetes (DOKS) to the weekly managed conformance
rotation. The workflow now rotates EKS -> AKS -> GKE -> DOKS over four ISO
weeks, the parity document names all four clouds, and the needs-human section
names all four kubeconfig secrets. A rotation that silently dropped back to
three clouds, mismapped a week to the wrong cloud, or lost a secret name would
leave one substrate permanently unclaimed without any other test noticing.

What is pinned:

- the ``pick`` job's script rotates by ``% 4`` (not a leftover ``% 3``);
- each ISO-week remainder maps to the expected cloud and secret;
- every cloud name and every ``K8S_CONFORMANCE_<CLOUD>_KUBECONFIG`` secret in
  the workflow is documented in ``docs/deployment/k8s-conformance-parity.md``;
- the parity document carries no leftover "three weeks" / "all three" wording.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "k8s-conformance.yml"
PARITY_DOC_PATH = REPO_ROOT / "docs" / "deployment" / "k8s-conformance-parity.md"

#: (cloud, ISO-week remainder arm) pairs in the ``pick`` job's rotation.
CLOUD_ROTATION: tuple[tuple[str, str], ...] = (
    ("eks", "0)"),
    ("aks", "1)"),
    ("gke", "2)"),
    ("doks", "3)"),
)


def _pick_script() -> str:
    """Return the bash script of the ``pick`` job's step with id ``pick``."""
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["pick"]["steps"]
    for step in steps:
        if step.get("id") == "pick":
            script = step.get("run")
            assert isinstance(script, str), "the pick step has no shell script"
            return script
    raise AssertionError("the pick job has no step with id 'pick'")


def _parity_doc() -> str:
    return PARITY_DOC_PATH.read_text(encoding="utf-8")


def test_pick_script_uses_four_week_rotation() -> None:
    script = _pick_script()
    assert "% 4" in script, "the managed cloud rotation must rotate over four clouds"
    assert "% 3" not in script, "a leftover three-cloud rotation would drop DOKS from the cycle"


@pytest.mark.parametrize(("cloud", "arm"), CLOUD_ROTATION)
def test_pick_branches_assign_cloud_and_secret(cloud: str, arm: str) -> None:
    script = _pick_script()
    assert f'{arm} CLOUD="{cloud}"' in script, f"ISO-week arm {arm} must select {cloud}"
    assert f'CLOUD="{cloud}"' in script
    secret = f"K8S_CONFORMANCE_{cloud.upper()}_KUBECONFIG"
    assert f'{cloud}) SECRET="{secret}"' in script, f"{cloud} must map to the {secret} secret"


@pytest.mark.parametrize(("cloud", "_arm"), CLOUD_ROTATION)
def test_parity_doc_names_every_cloud_and_secret(cloud: str, _arm: str) -> None:
    doc = _parity_doc()
    assert cloud.upper() in doc, f"the parity document must name the {cloud.upper()} managed cloud"
    secret = f"K8S_CONFORMANCE_{cloud.upper()}_KUBECONFIG"
    assert secret in doc, f"the parity document must name the {secret} needs-human secret"


def test_parity_doc_has_no_three_cloud_leftovers() -> None:
    doc = _parity_doc()
    assert "three weeks" not in doc
    assert "all three" not in doc
