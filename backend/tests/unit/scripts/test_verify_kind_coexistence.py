"""Unit tests for the kind coexistence rehearsal harness (FAR-3150).

The live cluster path needs Docker and kind, so these tests pin the pure pieces
that decide which releases run, what values the chart receives, and how the
shared report renders a kind run. The A-D assertions themselves are covered by
``test_verify_compose_coexistence.py`` against the shared module.
"""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
import yaml

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "deploy" / "kind" / "verify_kind_coexistence.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (deploy/kind/verify_kind_coexistence.py)")

_REPO_ROOT = _script_path.parents[2]
_SHARED_PATH = _REPO_ROOT / "scripts" / "coexistence_assertions.py"

_shared_loader = SourceFileLoader("coexistence_assertions", str(_SHARED_PATH))
_shared_spec = spec_from_file_location("coexistence_assertions", _SHARED_PATH, loader=_shared_loader)
if _shared_spec is None:
    raise RuntimeError("Could not load coexistence_assertions.py")
_shared = module_from_spec(_shared_spec)
sys.modules["coexistence_assertions"] = _shared
_shared_loader.exec_module(_shared)

_loader = SourceFileLoader("verify_kind_coexistence", str(_script_path))
_spec = spec_from_file_location("verify_kind_coexistence", _script_path, loader=_loader)
if _spec is None:
    raise RuntimeError("Could not load verify_kind_coexistence.py")
module = module_from_spec(_spec)
sys.modules["verify_kind_coexistence"] = module
_loader.exec_module(module)


def test_resolve_targets_defaults_to_newest_stable_and_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.8", "v0.4.9", "v0.4.10"})
    monkeypatch.setattr(module, "_head_sha", lambda: "abc1234")

    resolved = module.resolve_targets("", "head")

    assert resolved == ("v0.4.10", "head", True, "abc1234")


def test_resolve_targets_explicit_published_tag_picks_previous_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.8", "v0.4.9", "v0.4.10", "v0.4.10-rc1"})

    resolved = module.resolve_targets("", "v0.4.10")

    assert resolved == ("v0.4.9", "v0.4.10", False, "")


def test_resolve_targets_keeps_explicit_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.8", "v0.4.9", "v0.4.10"})

    resolved = module.resolve_targets("v0.4.8", "v0.4.10")

    assert resolved == ("v0.4.8", "v0.4.10", False, "")


def test_resolve_targets_allows_a_published_sha_tag_with_explicit_from(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.10"})

    resolved = module.resolve_targets("v0.4.10", "2ed0f87")

    assert resolved == ("v0.4.10", "2ed0f87", False, "")


def test_resolve_targets_rejects_identical_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.10"})

    with pytest.raises(module.KindError, match="different releases"):
        module.resolve_targets("v0.4.10", "v0.4.10")


def test_resolve_targets_rejects_rejected_tag_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.10"})

    with pytest.raises(module.KindError, match="not a valid image tag"):
        module.resolve_targets("v0.4.10", "bad tag;rm")


def test_values_overlay_renders_distinct_release_images_and_shared_settings() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n-----END PRIVATE KEY-----\n"
    values = module._values_text(
        backend_repo="ghcr.io/farnalabs/farna-control/backend",
        backend_tag="v0.4.10",
        frontend_repo="ghcr.io/farnalabs/farna-control/frontend",
        frontend_tag="v0.4.10",
        password="db-password",
        secret_key="secret-key",
        fernet_key="fernet-key",
        saq_password="saq-password",
        admin_password="admin-password",
        evidence_key_pem=pem,
        replicas=1,
    )
    parsed: dict[str, Any] = yaml.safe_load(values)

    assert parsed["backend"]["image"]["repository"] == "ghcr.io/farnalabs/farna-control/backend"
    assert parsed["backend"]["image"]["tag"] == "v0.4.10"
    assert parsed["frontend"]["image"]["repository"] == "ghcr.io/farnalabs/farna-control/frontend"
    assert parsed["migration"]["image"]["tag"] == "v0.4.10"
    assert parsed["evidenceSigningKey"]["mint"] is False
    assert "BEGIN PRIVATE KEY" in parsed["backend"]["env"]["FARNA_CONTROL_EVIDENCE_SIGNING_KEY"]
    assert parsed["saqRunner"]["command"] == ["/bin/sh", "-c", "python -m saq farna.core.saq_worker.runs_settings & wait"]


def test_values_overlay_uses_concrete_images_for_a_built_head() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
    values = module._values_text(
        backend_repo="farna-coexistence/backend",
        backend_tag="head-abc1234",
        frontend_repo="farna-coexistence/frontend",
        frontend_tag="head-abc1234",
        password="db-password",
        secret_key="secret-key",
        fernet_key="fernet-key",
        saq_password="saq-password",
        admin_password="admin-password",
        evidence_key_pem=pem,
        replicas=1,
    )
    parsed: dict[str, Any] = yaml.safe_load(values)

    assert parsed["backend"]["image"]["repository"] == "farna-coexistence/backend"
    assert parsed["saqRunner"]["image"]["tag"] == "head-abc1234"
    assert parsed["frontend"]["image"]["repository"] == "farna-coexistence/frontend"


def test_dependency_manifest_installs_shared_postgres_and_redis() -> None:
    documents = list(yaml.safe_load_all(module._dependency_manifest("db-password")))
    kinds = [document["kind"] for document in documents]

    assert kinds.count("Service") == 2
    assert kinds.count("Deployment") == 2
    names = {document["metadata"]["name"] for document in documents}
    assert names == {"postgres", "redis"}


def test_worker_signal_script_compiles_for_both_signals() -> None:
    for signal_name in ("SIGSTOP", "SIGCONT"):
        script = _shared.build_worker_signal_script(signal_name)
        compile(script, f"<worker-signal-{signal_name}>", "exec")
        assert "os.path.basename(parts[0])" in script


def test_kind_report_renders_shape_phases_and_timings() -> None:
    result = _shared.AssertionResult(
        assertion_id="A-from-serves",
        title="Previous release serves reads and writes",
        expected="pass",
        status="PASS",
        detail="GET and POST succeeded",
        evidence={},
        elapsed_seconds=0.2,
    )
    meta = {
        "shape": "kind",
        "from_image": "ghcr.io/farnalabs/farna-control/backend:v0.4.10",
        "to_image": "farna-coexistence/backend:head-abc1234",
        "from_version": "v0.4.10",
        "to_version": "head-abc1234",
        "from_release": "coexist-from",
        "to_release": "coexist-to",
        "cluster": "farna-coexist-abc123",
        "namespace": "from-ns / to-ns",
        "chart": "deploy/helm/farna-control",
        "from_port": 18001,
        "to_port": 18002,
        "host": "host",
        "phases": [{"phase": "cluster-create", "elapsed_seconds": 12.5}],
        "elapsed_seconds": 99.5,
    }
    matrix = _shared.render_matrix([result], meta)

    report = _shared.render_report(matrix)

    assert "cluster      : farna-coexist-abc123" in report
    assert "Phase timings" in report
    assert "cluster-create: 12.5s" in report
    assert "total elapsed: 99.5s" in report
    assert "PASS  A-from-serves" in report
    assert "All expectations matched: True" in report


def test_kind_report_shows_step_error_and_failed_expectation() -> None:
    meta = {
        "shape": "kind",
        "from_image": "a",
        "to_image": "b",
        "from_version": "1",
        "to_version": "2",
        "from_release": "from",
        "to_release": "to",
        "cluster": "c",
        "namespace": "n",
        "chart": "ch",
        "from_port": 1,
        "to_port": 2,
        "host": "h",
    }
    matrix = _shared.render_matrix([], meta)
    matrix["step_error"] = "KindError: boom"
    matrix["passed_expectations"] = False

    report = _shared.render_report(matrix)

    assert "Step error: KindError: boom" in report
    assert "All expectations matched: False" in report


def test_kind_parse_args_defaults_to_head(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("FROM_TAG", raising=False)
    monkeypatch.delenv("TO_TAG", raising=False)

    args = module.parse_args(["--evidence-dir", str(tmp_path / "evidence")])

    assert args.to_tag == "head"
    assert not args.from_tag
