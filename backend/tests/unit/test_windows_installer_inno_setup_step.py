"""Structural and behavioural gate: windows-installer.yml pins Inno Setup (FAR-3126).

Both installer jobs call scripts/windows/inno-setup.ps1, which downloads the
exact Inno Setup installer recorded in scripts/bundle-versions-windows.env,
verifies its SHA-256 before running it, installs it silently and proves the
resolved ISCC compiler engine reports the pinned version. The runner's
preinstalled compiler and a floating Chocolatey install are no longer accepted
as the toolchain.

The PowerShell helper is exercised with fake compilers/installers so the probe
is proven by behaviour rather than by substring matching.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "windows-installer.yml"
PINS = REPO_ROOT / "scripts" / "bundle-versions-windows.env"
SCRIPT = REPO_ROOT / "scripts" / "windows" / "inno-setup.ps1"


def resolve_powershell() -> str | None:
    for name in ("pwsh", "powershell"):
        resolved = shutil.which(name)
        if resolved is not None:
            return resolved
    return None


POWERSHELL = resolve_powershell()
requires_powershell = pytest.mark.skipif(
    POWERSHELL is None,
    reason="no PowerShell interpreter (pwsh or powershell) on PATH",
)


def _install_steps() -> dict[str, dict[str, Any]]:
    doc = cast(dict[str, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    steps: dict[str, dict[str, Any]] = {}
    for job_name in ("compile-check", "build"):
        matches = [step for step in doc["jobs"][job_name]["steps"] if step.get("name") == "Install pinned Inno Setup"]
        assert len(matches) == 1, job_name
        steps[job_name] = matches[0]
    return steps


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in PINS.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        pins[key] = value
    return pins


def _run_pwsh(script: str, *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    assert POWERSHELL is not None  # guaranteed by requires_powershell
    command = [POWERSHELL, "-NoProfile", "-NonInteractive"]
    if sys.platform == "win32":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-Command", script]
    environment = dict(os.environ)
    if env_extra:
        environment.update(env_extra)
    return subprocess.run(  # noqa: S603 - resolved PowerShell runs a fixed test script with isolated temp paths
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=environment,
    )


def _write_fake_iscc(tmp_path: Path, *, line: str, exit_code: int = 0) -> Path:
    """Write an ISCC stand-in that checks it receives a real .iss probe script."""
    if sys.platform == "win32":
        path = tmp_path / "iscc.cmd"
        path.write_text(
            f'@echo off\r\nif not exist "%~1" ( echo missing probe script 1>&2 & exit /b 3 )\r\necho {line}\r\nexit /b {exit_code}\r\n',
            encoding="utf-8",
        )
        return path
    path = tmp_path / "iscc"
    path.write_text(
        f"#!/bin/sh\nif [ ! -f \"$1\" ]; then echo 'missing probe script' >&2; exit 3; fi\ngrep -q '\\[Setup\\]' \"$1\" || {{ echo 'probe script is not an Inno Setup script' >&2; exit 4; }}\nprintf '%s\\n' '{line}'\nexit {exit_code}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def test_both_jobs_have_an_inno_setup_install_step() -> None:
    assert sorted(_install_steps()) == ["build", "compile-check"]


@pytest.mark.parametrize("job_name", ["compile-check", "build"])
def test_both_jobs_call_the_pinned_installer_helper(job_name: str) -> None:
    step = _install_steps()[job_name]
    run = cast(str, step["run"])
    assert step.get("shell") == "pwsh"
    assert ". ./scripts/windows/inno-setup.ps1" in run
    assert "Install-PinnedInnoSetup -PinsPath 'scripts/bundle-versions-windows.env'" in run
    assert "choco install innosetup" not in run


def test_helper_reads_pins_and_verifies_hash_before_installing() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    for name in ("INNO_SETUP_VERSION", "INNO_SETUP_URL", "INNO_SETUP_SHA256"):
        assert f"-Name '{name}'" in source, name
    assert "Get-FileHash -Algorithm SHA256" in source
    assert source.index("Assert-InnoSetupInstallerDigest") < source.index("Start-Process -FilePath $installerPath")
    assert "/VERYSILENT" in source
    assert "choco install innosetup" not in source
    assert "--allow-downgrade" not in source
    assert "--version=" not in source
    assert "GITHUB_PATH" in source
    assert "GITHUB_ENV" in source


def test_pins_file_records_the_version_and_digest() -> None:
    pins = _pins()
    assert pins["INNO_SETUP_VERSION"] == "6.7.3"
    assert pins["INNO_SETUP_URL"] == "https://github.com/jrsoftware/issrc/releases/download/is-6_7_3/innosetup-6.7.3.exe"
    assert pins["INNO_SETUP_SHA256"] == "9c73c3bae7ed48d44112a0f48e66742c00090bdb5bef71d9d3c056c66e97b732"


@requires_powershell
def test_pin_reader_returns_the_pinned_value_and_rejects_missing_or_duplicate(tmp_path: Path) -> None:
    pins = tmp_path / "pins.env"
    pins.write_text("# comment\nINNO_SETUP_VERSION=6.7.3\n", encoding="utf-8")
    result = _run_pwsh(f". '{SCRIPT}'; Read-InnoSetupPin -PinsPath '{pins}' -Name 'INNO_SETUP_VERSION'")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "6.7.3"

    missing = _run_pwsh(f". '{SCRIPT}'; Read-InnoSetupPin -PinsPath '{pins}' -Name 'INNO_SETUP_URL'")
    assert missing.returncode != 0
    assert "Expected exactly one INNO_SETUP_URL pin" in missing.stderr

    pins.write_text("INNO_SETUP_VERSION=6.7.3\nINNO_SETUP_VERSION=6.7.4\n", encoding="utf-8")
    duplicate = _run_pwsh(f". '{SCRIPT}'; Read-InnoSetupPin -PinsPath '{pins}' -Name 'INNO_SETUP_VERSION'")
    assert duplicate.returncode != 0
    assert "Expected exactly one INNO_SETUP_VERSION pin" in duplicate.stderr


@requires_powershell
def test_installer_digest_check_passes_matching_bytes_and_fails_tampered(tmp_path: Path) -> None:
    installer = tmp_path / "innosetup-6.7.3.exe"
    installer.write_bytes(b"installer-bytes")
    good = hashlib.sha256(b"installer-bytes").hexdigest()
    result = _run_pwsh(f". '{SCRIPT}'; Assert-InnoSetupInstallerDigest -Path '{installer}' -ExpectedSha256 '{good}'")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().lower() == good

    tampered = _run_pwsh(f". '{SCRIPT}'; Assert-InnoSetupInstallerDigest -Path '{installer}' -ExpectedSha256 '{'0' * 64}'")
    assert tampered.returncode != 0
    assert "SHA-256 mismatch" in tampered.stderr


@requires_powershell
@pytest.mark.parametrize(
    ("line", "should_pass"),
    [
        ("Compiler engine version: Inno Setup 6.7.3 (2026-01-01)", True),
        ("Compiler engine version: Inno Setup 6.7.30 (2026-01-01)", False),
        ("Compiler engine version: Inno Setup 6.7.2 (2026-01-01)", False),
        ("Successful compile", False),
    ],
)
def test_compiler_version_probe_matches_the_pinned_engine_exactly(tmp_path: Path, line: str, should_pass: bool) -> None:
    iscc = _write_fake_iscc(tmp_path, line=line)
    result = _run_pwsh(f". '{SCRIPT}'; Assert-InnoSetupCompilerVersion -IsccPath '{iscc}' -ExpectedVersion '6.7.3'")
    if should_pass:
        assert result.returncode == 0, result.stderr
        assert "Compiler engine version: Inno Setup 6.7.3" in result.stdout
    else:
        assert result.returncode != 0
        assert "Inno Setup version mismatch" in result.stderr


@requires_powershell
def test_compiler_version_probe_fails_on_nonzero_compile(tmp_path: Path) -> None:
    iscc = _write_fake_iscc(tmp_path, line="Compiler engine version: Inno Setup 6.7.3", exit_code=2)
    result = _run_pwsh(f". '{SCRIPT}'; Assert-InnoSetupCompilerVersion -IsccPath '{iscc}' -ExpectedVersion '6.7.3'")
    assert result.returncode != 0
    assert "Inno Setup version probe compile exited 2" in result.stderr
