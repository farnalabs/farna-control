"""Doctor local-runner check (FAR-3279): the three execution-path states."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from farna.launcher.doctor import CheckResult, DoctorProbes, check_local_runner


@dataclass
class _Status:
    state: str
    detail: str = ""
    executor: str | None = "wxc-exec.exe"
    tier: str | None = "appcontainer-dacl"


def _probes(status: object | None) -> DoctorProbes:
    # Only the local-runner probe is exercised; the rest of DoctorProbes has
    # defaults, so no other probe is called by check_local_runner.
    probes = DoctorProbes(
        disk_free_bytes=lambda p: 0,
        assert_writable=lambda p: None,
        listening_on=lambda port: [],
        probe_postgres=lambda: None,
        role_violations=list,
        probe_redis=lambda: None,
        migrations_at_head=lambda: True,
        effective_uid=lambda: None,
        username_of_uid=lambda uid: None,
        file_owner=lambda p: None,
    )
    if status is not None:
        probes.local_runner_status = lambda: status
    return probes


def test_available_state_passes(tmp_path: Path) -> None:
    result = check_local_runner(tmp_path, None, _probes(_Status("available", "tier=appcontainer-dacl")))
    assert isinstance(result, CheckResult)
    assert result.ok
    assert not result.warning
    assert "available" in result.detail


def test_executor_missing_is_an_informational_pass(tmp_path: Path) -> None:
    result = check_local_runner(tmp_path, None, _probes(_Status("executor_missing", "no executor")))
    assert result.ok
    assert not result.warning
    assert "Docker or E2B" in result.detail


def test_executor_unusable_fails(tmp_path: Path) -> None:
    result = check_local_runner(tmp_path, None, _probes(_Status("executor_unusable", "probe exited 1")))
    assert not result.ok


def test_unwired_probe_is_an_honest_skip(tmp_path: Path) -> None:
    result = check_local_runner(tmp_path, None, _probes(None))
    assert result.ok
    assert "skipped" in result.detail
