"""Structural gate: windows-installer.yml pins Inno Setup version and digest (FAR-3126).

The workflows download the exact Inno Setup installer recorded in
scripts/bundle-versions-windows.env, verify its SHA-256 before running it,
install it silently and prove the resolved ISCC reports the pinned version.
The runner's preinstalled compiler and a floating Chocolatey install are no
longer accepted as the toolchain.
"""

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "windows-installer.yml"
PINS = Path(__file__).resolve().parents[3] / "scripts" / "bundle-versions-windows.env"


def _install_steps() -> list[tuple[str, str]]:
    doc = cast(dict[str, Any], yaml.safe_load(WORKFLOW.read_text(encoding="utf-8")))
    steps: list[tuple[str, str]] = []
    for job_name, job in doc["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run", "")
            if "innosetup" in run.lower() or "ISCC.exe" in run:
                steps.append((job_name, run))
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


def test_both_jobs_have_an_inno_setup_install_step() -> None:
    jobs = sorted(name for name, _ in _install_steps())
    assert jobs == ["build", "compile-check"]


@pytest.mark.parametrize("job_name", ["compile-check", "build"])
def test_pinned_installer_is_hash_verified_before_silent_install(job_name: str) -> None:
    run = dict(_install_steps())[job_name]
    assert "Read-PinnedValue 'INNO_SETUP_VERSION'" in run
    assert "Read-PinnedValue 'INNO_SETUP_URL'" in run
    assert "Read-PinnedValue 'INNO_SETUP_SHA256'" in run
    assert "Get-FileHash -Algorithm SHA256" in run
    assert "if ($actualSha256 -ne $expectedSha256)" in run
    assert run.index("if ($actualSha256 -ne $expectedSha256)") < run.index("Start-Process -FilePath $installerPath")
    assert "/VERYSILENT" in run
    assert "Inno Setup version mismatch" in run
    assert "--allow-downgrade" not in run
    assert "--version=" not in run
    assert "choco install innosetup" not in run


@pytest.mark.parametrize("job_name", ["compile-check", "build"])
def test_iscc_directory_is_exported_to_github_path(job_name: str) -> None:
    run = dict(_install_steps())[job_name]
    assert "GITHUB_PATH" in run


def test_pins_file_records_the_version_and_digest() -> None:
    pins = _pins()
    assert pins["INNO_SETUP_VERSION"] == "6.7.3"
    assert pins["INNO_SETUP_URL"] == "https://github.com/jrsoftware/issrc/releases/download/is-6_7_3/innosetup-6.7.3.exe"
    assert pins["INNO_SETUP_SHA256"] == "9c73c3bae7ed48d44112a0f48e66742c00090bdb5bef71d9d3c056c66e97b732"
