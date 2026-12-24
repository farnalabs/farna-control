from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CHART = _REPO_ROOT / "deploy" / "helm" / "farna-control"
_VALUES = _CHART / "values.yaml"
_CHART_YAML = _CHART / "Chart.yaml"
_TEMPLATE = _CHART / "templates" / "migration-job.yaml"
_APP_VERSION = str(yaml.safe_load(_CHART_YAML.read_text(encoding="utf-8"))["appVersion"])
_RELEASE = "snap-test"
_FULLNAME = f"{_RELEASE}-farna-control"
_CLAIM_NAME = f"{_FULLNAME}-snapshots"

_BASE_ARGS = (
    "--set",
    "backend.env.SECRET_KEY=test-secret-key-012345678901234567890123",
    "--set",
    "backend.env.FERNET_KEY=test-fernet-key-012345678901234567890123",
    "--set",
    "backend.admin.users=admin@example.com:test-password",
    "--set",
    "postgres.host=pg",
    "--set",
    "postgres.password=test",
)


def _render(*extra: str) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not installed, so the chart cannot be rendered here")
    command = [helm, "template", _RELEASE, str(_CHART), *_BASE_ARGS, *extra]
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=120)  # noqa: S603


def _render_docs(*extra: str) -> list[dict[str, Any]]:
    result = _render(*extra)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _upgrade_args(*extra: str) -> tuple[str, ...]:
    return ("--is-upgrade", "--set", "evidenceSigningKey.mint=false", *extra)


def _docs_with_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [doc for doc in docs if doc.get("kind") == kind]


def _snapshot_pvcs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [doc for doc in _docs_with_kind(docs, "PersistentVolumeClaim") if doc["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "snapshot"]


def _migration_job(docs: list[dict[str, Any]]) -> dict[str, Any]:
    jobs = [doc for doc in _docs_with_kind(docs, "Job") if doc["metadata"].get("labels", {}).get("app.kubernetes.io/component") == "migrate"]
    assert len(jobs) == 1
    return jobs[0]


def _container(job: dict[str, Any]) -> dict[str, Any]:
    return job["spec"]["template"]["spec"]["containers"][0]


def _env(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in _container(job).get("env", [])}


def _volume_names(job: dict[str, Any]) -> list[str]:
    return [volume["name"] for volume in job["spec"]["template"]["spec"].get("volumes", [])]


def _volume(job: dict[str, Any], name: str) -> dict[str, Any]:
    for volume in job["spec"]["template"]["spec"].get("volumes", []):
        if volume["name"] == name:
            return volume
    raise AssertionError(f"volume {name!r} is not rendered")


def _mount(job: dict[str, Any], name: str) -> dict[str, Any]:
    for mount in _container(job).get("volumeMounts", []):
        if mount["name"] == name:
            return mount
    raise AssertionError(f"volume mount {name!r} is not rendered")


def _script_from_template() -> str:
    lines = _TEMPLATE.read_text(encoding="utf-8").splitlines()
    marker = "            - |"
    start = next(index for index, line in enumerate(lines) if line == marker) + 1
    script_lines: list[str] = []
    for line in lines[start:]:
        if not line.strip():
            script_lines.append("")
            continue
        if not line.startswith(" " * 14):
            break
        script_lines.append(line[14:])
    return "\n".join(script_lines).rstrip() + "\n"


def test_values_default_snapshot_shape() -> None:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    snapshot = values["migration"]["snapshot"]
    assert values["migration"]["enabled"] is True
    assert snapshot["enabled"] is True
    assert not snapshot["existingClaim"]
    assert snapshot["size"] == "10Gi"
    assert not snapshot["storageClass"]
    assert snapshot["accessModes"] == ["ReadWriteOnce"]
    assert snapshot["mountPath"] == "/backups"


def test_install_render_creates_snapshot_pvc_and_mounts_it() -> None:
    docs = _render_docs()
    pvcs = _snapshot_pvcs(docs)
    assert len(pvcs) == 1
    pvc = pvcs[0]
    annotations = pvc["metadata"]["annotations"]
    assert pvc["metadata"]["name"] == _CLAIM_NAME
    assert annotations["helm.sh/resource-policy"] == "keep"
    assert annotations["helm.sh/hook"] == "pre-install"
    assert annotations["helm.sh/hook-weight"] == "-20"
    assert annotations["meta.helm.sh/release-name"] == _RELEASE
    assert annotations["meta.helm.sh/release-namespace"] == "default"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "10Gi"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert "storageClassName" not in pvc["spec"]
    job = _migration_job(docs)
    env = _env(job)
    assert env["FARNA_CONTROL_SNAPSHOT_DIR"]["value"] == "/backups"
    assert env["FARNA_CONTROL_VERSION"]["value"] == _APP_VERSION
    assert _mount(job, "snapshots")["mountPath"] == "/backups"
    assert _volume(job, "snapshots")["persistentVolumeClaim"]["claimName"] == _CLAIM_NAME


def test_snapshot_templates_mount_on_install_and_upgrade_without_helm() -> None:
    """Structural assertion so the install/upgrade mount proof cannot silently skip.

    The backend test jobs do not install helm, so the render tests above skip
    there. This reads the committed templates directly and proves the snapshot
    volume is enabled on install as well as upgrade (no `.Release.IsInstall`
    gate on the Job), mounts the chart or operator claim, and keeps the
    pristine-install skip.
    """
    job_template = _TEMPLATE.read_text(encoding="utf-8")
    pvc_template = (_CHART / "templates" / "snapshot-pvc.yaml").read_text(encoding="utf-8")
    assert "$snapshotEnabled := .Values.migration.snapshot.enabled" in job_template
    assert "not .Release.IsInstall" not in job_template
    assert "FARNA_CONTROL_SNAPSHOT_DIR" in job_template
    assert "farna-control.snapshotClaimName" in job_template
    assert "--skip-if-pristine" in job_template
    assert '"helm.sh/hook": {{ ternary "pre-install" "pre-upgrade" .Release.IsInstall }}' in pvc_template


def test_snapshot_pvc_ownership_uses_the_release_namespace() -> None:
    result = _render("--namespace", "release-ns", "--set", "namespace.name=chart-ns")
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
    pvc = _snapshot_pvcs(docs)[0]
    assert pvc["metadata"]["namespace"] == "chart-ns"
    assert pvc["metadata"]["annotations"]["meta.helm.sh/release-namespace"] == "release-ns"


def test_upgrade_render_mounts_chart_managed_snapshot_claim() -> None:
    docs = _render_docs(*_upgrade_args())
    pvcs = _snapshot_pvcs(docs)
    assert len(pvcs) == 1
    assert pvcs[0]["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    job = _migration_job(docs)
    env = _env(job)
    assert env["FARNA_CONTROL_SNAPSHOT_DIR"]["value"] == "/backups"
    assert env["FARNA_CONTROL_VERSION"]["value"] == _APP_VERSION
    assert _mount(job, "snapshots")["mountPath"] == "/backups"
    assert _volume(job, "snapshots")["persistentVolumeClaim"]["claimName"] == _CLAIM_NAME


def test_existing_claim_mounts_without_a_chart_created_pvc() -> None:
    docs = _render_docs(*_upgrade_args("--set", "migration.snapshot.existingClaim=my-snapshots"))
    assert not _snapshot_pvcs(docs)
    job = _migration_job(docs)
    assert _env(job)["FARNA_CONTROL_SNAPSHOT_DIR"]["value"] == "/backups"
    assert _volume(job, "snapshots")["persistentVolumeClaim"]["claimName"] == "my-snapshots"


def test_existing_claim_mounts_on_install_too() -> None:
    docs = _render_docs("--set", "migration.snapshot.existingClaim=my-snapshots")
    assert not _snapshot_pvcs(docs)
    job = _migration_job(docs)
    assert _env(job)["FARNA_CONTROL_SNAPSHOT_DIR"]["value"] == "/backups"
    assert _volume(job, "snapshots")["persistentVolumeClaim"]["claimName"] == "my-snapshots"


def test_snapshot_disabled_removes_the_pvc_and_the_mount() -> None:
    for extra in (("--set", "migration.snapshot.enabled=false"), _upgrade_args("--set", "migration.snapshot.enabled=false")):
        docs = _render_docs(*extra)
        assert not _snapshot_pvcs(docs)
        job = _migration_job(docs)
        assert "FARNA_CONTROL_SNAPSHOT_DIR" not in _env(job)
        assert "snapshots" not in _volume_names(job)


def test_snapshot_pvc_honours_storage_class_and_size() -> None:
    docs = _render_docs("--set", "migration.snapshot.storageClass=fast-ssd", "--set", "migration.snapshot.size=25Gi")
    pvc = _snapshot_pvcs(docs)[0]
    assert pvc["spec"]["storageClassName"] == "fast-ssd"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "25Gi"


def test_workloads_never_receive_snapshot_dir() -> None:
    for extra in ((), _upgrade_args()):
        docs = _render_docs(*extra)
        deployments = _docs_with_kind(docs, "Deployment")
        assert deployments
        for deployment in deployments:
            container = deployment["spec"]["template"]["spec"]["containers"][0]
            names = {entry["name"] for entry in container.get("env", [])}
            assert "FARNA_CONTROL_SNAPSHOT_DIR" not in names, deployment["metadata"]["name"]


def test_job_command_orders_ahead_check_snapshot_and_alembic() -> None:
    script = _script_from_template()
    ahead_index = script.index('if [ "$ALIGNMENT_STATE" = "ahead" ]')
    snapshot_index = script.index("PGOPTIONS='' python -m farna.launcher.upgrade")
    alembic_index = script.index("\nalembic upgrade heads\n")
    assert ahead_index < snapshot_index
    assert snapshot_index < alembic_index
    assert '--db-url "$DATABASE_ADMIN_URL"' in script
    assert '--output-dir "$FARNA_CONTROL_SNAPSHOT_DIR"' in script
    assert "--skip-if-pristine" in script


_SH = shutil.which("sh")
_SH_AVAILABLE = _SH is not None


def _write_stub_bins(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python_stub = bin_dir / "python"
    python_stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "-m farna.db.bootstrap_role") printf "python %s\\n" "$*" >> "$CALL_LOG"; exit 0 ;;\n'
        '  "-m farna.db.alignment --report") printf "python %s\\n" "$*" >> "$CALL_LOG"; printf "%s\\n" "$ALIGNMENT_STATE"; exit 0 ;;\n'
        '  "-m farna.launcher.upgrade"*)\n'
        '    printf "python %s [PGOPTIONS=%s]\\n" "$*" "${PGOPTIONS-<unset>}" >> "$CALL_LOG"\n'
        '    if [ -n "${UPGRADE_OUTPUT:-}" ]; then printf "%s\\n" "$UPGRADE_OUTPUT"; fi\n'
        '    exit "${UPGRADE_EXIT:-0}" ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    python_stub.chmod(0o755)
    alembic_stub = bin_dir / "alembic"
    alembic_stub.write_text('#!/bin/sh\nprintf "alembic %s\\n" "$*" >> "$CALL_LOG"\nexit 0\n', encoding="utf-8")
    alembic_stub.chmod(0o755)
    return bin_dir


def _run_job(
    tmp_path: Path,
    script: str,
    *,
    alignment: str = "ok",
    upgrade_output: str = "",
    upgrade_exit: int = 0,
    drop: set[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = _write_stub_bins(tmp_path)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "CALL_LOG": str(tmp_path / "calls.log"),
        "ALIGNMENT_STATE": alignment,
        "UPGRADE_OUTPUT": upgrade_output,
        "UPGRADE_EXIT": str(upgrade_exit),
        "DATABASE_ADMIN_URL": "postgresql://owner:ownerpw@db:5432/farna_control",
        "DATABASE_URL": "postgresql://app:apppw@db:5432/farna_control",
        "FARNA_CONTROL_SNAPSHOT_DIR": "/backups",
        "FARNA_CONTROL_VERSION": _APP_VERSION,
        "FARNA_CONTROL_DB": "postgres",
        "PGOPTIONS": "-c lock_timeout=60000 -c statement_timeout=1500000",
    }
    for key in drop or set():
        env.pop(key, None)
    assert _SH is not None
    return subprocess.run(  # noqa: S603
        [_SH, "-ec", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "calls.log"
    if not log.exists():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.skipif(not _SH_AVAILABLE, reason="POSIX sh is required to execute the Job command")
class TestJobShell:
    def _script(self) -> str:
        return _script_from_template()

    def test_takes_owner_snapshot_before_alembic(self, tmp_path: Path) -> None:
        snapshot_path = "/backups/pre-upgrade-dump-0.4.10-20261222-000000"
        result = _run_job(tmp_path, self._script(), upgrade_output=snapshot_path)
        assert result.returncode == 0, result.stderr
        calls = _calls(tmp_path)
        assert len(calls) == 4
        assert calls[0] == "python -m farna.db.bootstrap_role"
        assert calls[1] == "python -m farna.db.alignment --report"
        assert calls[2].startswith("python -m farna.launcher.upgrade ")
        assert "--db-url postgresql://owner:ownerpw@db:5432/farna_control" in calls[2]
        assert "--output-dir /backups" in calls[2]
        assert f"--release {_APP_VERSION}" in calls[2]
        assert "--skip-if-pristine" in calls[2]
        assert "[PGOPTIONS=]" in calls[2]
        assert calls[3] == "alembic upgrade heads"
        assert f"Pre-upgrade snapshot verified: {snapshot_path}" in result.stdout

    def test_skips_snapshot_and_migration_when_database_is_ahead(self, tmp_path: Path) -> None:
        result = _run_job(tmp_path, self._script(), alignment="ahead")
        assert result.returncode == 0, result.stderr
        calls = _calls(tmp_path)
        assert calls == ["python -m farna.db.bootstrap_role", "python -m farna.db.alignment --report"]
        assert "skipped (database ahead; no snapshot or migration)" in result.stdout

    def test_skips_snapshot_when_no_migration_is_pending(self, tmp_path: Path) -> None:
        result = _run_job(tmp_path, self._script())
        assert result.returncode == 0, result.stderr
        calls = _calls(tmp_path)
        assert len(calls) == 4
        assert calls[2].startswith("python -m farna.launcher.upgrade ")
        assert calls[3] == "alembic upgrade heads"
        assert "No pre-upgrade snapshot was needed" in result.stdout

    def test_fails_before_migration_when_the_snapshot_fails(self, tmp_path: Path) -> None:
        result = _run_job(tmp_path, self._script(), upgrade_exit=1)
        assert result.returncode != 0
        calls = _calls(tmp_path)
        assert len(calls) == 3
        assert calls[2].startswith("python -m farna.launcher.upgrade ")
        assert "=== Migration Job: alembic upgrade heads ===" not in result.stdout

    def test_requires_the_owner_database_url(self, tmp_path: Path) -> None:
        result = _run_job(tmp_path, self._script(), drop={"DATABASE_ADMIN_URL"})
        assert result.returncode != 0
        assert "DATABASE_ADMIN_URL is required" in result.stderr
        assert not _calls(tmp_path)

    def test_without_snapshot_dir_still_migrates_without_a_snapshot(self, tmp_path: Path) -> None:
        result = _run_job(tmp_path, self._script(), drop={"FARNA_CONTROL_SNAPSHOT_DIR"})
        assert result.returncode == 0, result.stderr
        calls = _calls(tmp_path)
        assert len(calls) == 3
        assert calls[0] == "python -m farna.db.bootstrap_role"
        assert calls[1] == "python -m farna.db.alignment --report"
        assert calls[2] == "alembic upgrade heads"


def test_helm_snapshot_cli_refuses_on_a_full_volume_before_dumping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from farna.launcher import upgrade as upgrade_module

    monkeypatch.setattr(upgrade_module, "_database_is_pristine", lambda _url, **_kwargs: False)
    monkeypatch.setattr(upgrade_module, "migration_pending", lambda _url, **_kwargs: True)
    monkeypatch.setattr(upgrade_module, "_database_size_bytes", lambda _url, **_kwargs: 0)
    monkeypatch.setattr(upgrade_module, "_database_revisions", lambda _url, **_kwargs: ["0388_policy_decisions"])
    monkeypatch.setattr(upgrade_module.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1 * 1024**3))

    output_dir = tmp_path / "backups"
    code = upgrade_module.main(
        [
            "--db-url",
            "postgresql://owner:ownerpw@db:5432/farna_control",
            "--output-dir",
            str(output_dir),
            "--release",
            _APP_VERSION,
            "--skip-if-pristine",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "ERROR: Refusing to upgrade" in captured.err
    assert "Nothing has been changed" in captured.err
    assert not captured.out
    assert not list(output_dir.glob(f"{upgrade_module.SNAPSHOT_PREFIX}*"))
