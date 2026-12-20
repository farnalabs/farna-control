"""Unit tests for the kind coexistence rehearsal harness (FAR-3150).

The live cluster path needs Docker and kind, so these tests pin the pure pieces
that decide which releases run, what values the chart receives, and how the
shared report renders a kind run. The A-D assertions themselves are covered by
``test_verify_compose_coexistence.py`` against the shared module.
"""

from __future__ import annotations

import sys
import time
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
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


def test_resolve_targets_refuses_a_missing_explicit_from_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.9", "v0.4.10"})

    with pytest.raises(module.KindError, match=r"from_tag 'v0\.4\.8' does not exist"):
        module.resolve_targets("v0.4.8", "v0.4.10")


def test_resolve_targets_refuses_a_missing_semver_candidate_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.9"})

    with pytest.raises(module.KindError, match=r"candidate tag 'v0\.4\.10-rc1' does not exist"):
        module.resolve_targets("", "v0.4.10-rc1")


def test_resolve_targets_refuses_a_non_release_candidate_without_explicit_from(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.10"})

    with pytest.raises(module.KindError, match=r"not a vX\.Y\.Z or vX\.Y\.Z-rcN release tag"):
        module.resolve_targets("", "2ed0f87")


def test_resolve_targets_uses_canonical_resolver_for_weekly_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_git_tags", lambda: {"v0.4.9", "v0.4.10", "v0.4.11-rc1", "latest"})
    monkeypatch.setattr(module, "_head_sha", lambda: "abc1234")

    resolved = module.resolve_targets("", "head")

    assert resolved == ("v0.4.10", "head", True, "abc1234")


def test_git_tags_wraps_canonical_resolution_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(repo: Path) -> set[str]:
        raise module.TagResolutionError("git tag --list failed in repo: fatal")

    monkeypatch.setattr(module, "list_git_tags", fail)

    with pytest.raises(module.KindError, match="git tag --list failed"):
        module._git_tags()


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


def _make_rehearsal(tmp_path: Path) -> Any:
    evidence = _shared.Evidence(tmp_path / "evidence", secrets=set())
    return module.KindRehearsal(
        cluster="rehearsal",
        from_namespace="from-ns",
        to_namespace="to-ns",
        from_release="from-rel",
        to_release="to-rel",
        env_file=tmp_path / "env" / "rehearsal.env",
        project_name="rehearsal",
        from_image="from:v1",
        to_image="to:v2",
        from_version="v0.4.9",
        to_version="v0.4.10",
        from_port=18001,
        to_port=18002,
        evidence=evidence,
        timeout=5,
    )


def _make_files(tmp_path: Path) -> Any:
    return module._RehearsalFiles(
        env_dir=tmp_path / "env",
        values_dir=tmp_path / "values",
        env_file=tmp_path / "env" / "rehearsal.env",
        from_values=tmp_path / "values" / "from.yaml",
        to_values=tmp_path / "values" / "to.yaml",
        deps_manifest=tmp_path / "values" / "deps.yaml",
    )


def test_list_kind_clusters_parses_names_and_surfaces_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="alpha\n\nbeta\n", stderr=""))
    assert module._list_kind_clusters() == {"alpha", "beta"}
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="kind unavailable"))
    with pytest.raises(module.KindError, match="kind get clusters failed"):
        module._list_kind_clusters()


def test_preflight_cluster_name_refuses_existing_and_accepts_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_list_kind_clusters", lambda: {"taken"})
    with pytest.raises(module.KindError, match="already exists"):
        module._preflight_cluster_name("taken")
    module._preflight_cluster_name("fresh")


def test_teardown_cluster_deletes_then_verifies_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append(argv)
        stdout = "other\n" if argv[:2] == ["kind", "get"] else ""
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    module._teardown_cluster("rehearsal")

    assert calls == [["kind", "delete", "cluster", "--name", "rehearsal"], ["kind", "get", "clusters"]]


def test_teardown_cluster_reports_delete_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom"))

    with pytest.raises(module.KindError, match="kind delete cluster --name rehearsal failed"):
        module._teardown_cluster("rehearsal")


def test_teardown_cluster_reports_a_surviving_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="rehearsal\n", stderr=""),
    ]
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: replies.pop(0))

    with pytest.raises(module.KindError, match="still lists"):
        module._teardown_cluster("rehearsal")


def test_finalize_rehearsal_does_not_delete_a_cluster_it_did_not_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(module, "_teardown_cluster", lambda cluster: calls.append(cluster))
    original = module.KindError("kind create cluster failed")

    error, matrix = module._finalize_rehearsal(
        _make_rehearsal(tmp_path),
        cluster="rehearsal",
        cluster_created=False,
        keep=False,
        step_error=original,
        files=_make_files(tmp_path),
        evidence_dir=tmp_path / "evidence",
        from_port=18001,
        to_port=18002,
        started=time.monotonic(),
    )

    assert error is original
    assert calls == []
    assert matrix["metadata"]["teardown"] == "not-created"
    assert matrix["step_error"] == "KindError: kind create cluster failed"


def test_finalize_rehearsal_deletes_a_cluster_it_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(module, "_teardown_cluster", lambda cluster: calls.append(cluster))

    error, matrix = module._finalize_rehearsal(
        _make_rehearsal(tmp_path),
        cluster="rehearsal",
        cluster_created=True,
        keep=False,
        step_error=None,
        files=_make_files(tmp_path),
        evidence_dir=tmp_path / "evidence",
        from_port=18001,
        to_port=18002,
        started=time.monotonic(),
    )

    assert error is None
    assert calls == ["rehearsal"]
    assert matrix["metadata"]["teardown"] == "deleted"


def test_finalize_rehearsal_keeps_the_cluster_when_requested(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(module, "_teardown_cluster", lambda cluster: calls.append(cluster))

    error, matrix = module._finalize_rehearsal(
        _make_rehearsal(tmp_path),
        cluster="rehearsal",
        cluster_created=True,
        keep=True,
        step_error=None,
        files=_make_files(tmp_path),
        evidence_dir=tmp_path / "evidence",
        from_port=18001,
        to_port=18002,
        started=time.monotonic(),
    )

    assert error is None
    assert calls == []
    assert matrix["metadata"]["teardown"] == "kept"


def test_finalize_rehearsal_records_teardown_failure_without_masking_the_original_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(cluster: str) -> None:
        raise module.KindError(f"delete failed for {cluster}")

    monkeypatch.setattr(module, "_teardown_cluster", fail)
    original = RuntimeError("rehearsal boom")

    error, matrix = module._finalize_rehearsal(
        _make_rehearsal(tmp_path),
        cluster="rehearsal",
        cluster_created=True,
        keep=False,
        step_error=original,
        files=_make_files(tmp_path),
        evidence_dir=tmp_path / "evidence",
        from_port=18001,
        to_port=18002,
        started=time.monotonic(),
    )

    assert error is original
    assert matrix["metadata"]["teardown"] == "failed"


def test_finalize_rehearsal_surfaces_teardown_failure_as_the_step_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(cluster: str) -> None:
        raise module.KindError(f"delete failed for {cluster}")

    monkeypatch.setattr(module, "_teardown_cluster", fail)

    error, matrix = module._finalize_rehearsal(
        _make_rehearsal(tmp_path),
        cluster="rehearsal",
        cluster_created=True,
        keep=False,
        step_error=None,
        files=_make_files(tmp_path),
        evidence_dir=tmp_path / "evidence",
        from_port=18001,
        to_port=18002,
        started=time.monotonic(),
    )

    assert isinstance(error, module.KindError)
    assert matrix["step_error"] == "KindError: delete failed for rehearsal"
    assert matrix["metadata"]["teardown"] == "failed"


def test_verify_migration_preceded_backends_accepts_earlier_or_equal_completion() -> None:
    assert module._verify_migration_preceded_backends("2026-12-19T10:00:00Z", "2026-12-19T10:00:05Z") is None
    assert module._verify_migration_preceded_backends("2026-12-19T10:00:00Z", "2026-12-19T10:00:00Z") is None


def test_verify_migration_preceded_backends_refuses_late_completion() -> None:
    with pytest.raises(module.KindError, match="completed AFTER"):
        module._verify_migration_preceded_backends("2026-12-19T10:00:06Z", "2026-12-19T10:00:05Z")


def test_verify_migration_preceded_backends_refuses_unparseable_timestamps() -> None:
    with pytest.raises(module.KindError, match="could not parse"):
        module._verify_migration_preceded_backends("not-a-time", "2026-12-19T10:00:05Z")
