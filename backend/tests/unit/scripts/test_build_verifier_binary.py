"""Static contract for the native standalone evidence-verifier build (FAR-3262).

These checks are deliberately static and fast: the real proof is the local build
and the per-platform workflow run. They pin the build entry, that the PyInstaller
spec packages the ONE canonical verifier script, and that the workflow matrix
covers all five supported targets and runs the golden-fixture smoke on each.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_verifier_binary.py"
SPEC = REPO_ROOT / "scripts" / "farna-verifier.spec"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-binaries.yml"
VERIFIER = REPO_ROOT / "scripts" / "verify_evidence_pack.py"

EXPECTED_TARGETS = [
    ("ubuntu-24.04", "linux", "x86_64"),
    ("ubuntu-24.04-arm", "linux", "arm64"),
    ("macos-14", "macos", "arm64"),
    ("macos-15-intel", "macos", "x64"),
    ("windows-latest", "windows", "x64"),
]


def _workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _run_blocks(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run") or "") for step in job.get("steps") or [])


def test_the_build_entry_and_spec_exist() -> None:
    """The build script, the PyInstaller spec and the canonical source are present."""
    assert VERIFIER.is_file()
    assert BUILD_SCRIPT.is_file()
    assert SPEC.is_file()
    assert WORKFLOW.is_file()


def test_the_spec_packages_the_canonical_verifier_as_the_one_file_entry() -> None:
    """The spec's Analysis entry is scripts/verify_evidence_pack.py, named farna-verifier."""
    spec_text = SPEC.read_text(encoding="utf-8")
    assert 'SCRIPT = Path(SPECPATH).resolve() / "verify_evidence_pack.py"' in spec_text
    assert "[str(SCRIPT)]" in spec_text
    assert 'name="farna-verifier"' in spec_text
    assert "console=True" in spec_text
    assert 'excludes=["farna", "tkinter"]' in spec_text
    assert 'collect_dynamic_libs("cryptography")' in spec_text
    assert 'collect_submodules("cryptography")' in spec_text


def test_the_build_script_runs_pyinstaller_against_the_spec() -> None:
    """The build entry invokes PyInstaller on the spec and reports size and digest."""
    script_text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert '"scripts" / "farna-verifier.spec"' in script_text
    assert '"scripts" / "verify_evidence_pack.py"' in script_text
    assert '"-m",' in script_text
    assert '"PyInstaller"' in script_text
    assert "farna-verifier.exe" in script_text


def test_the_workflow_triggers_on_dispatch_and_verifier_paths() -> None:
    """workflow_dispatch plus path triggers on the canonical script and build files."""
    triggers = _workflow()[True]  # PyYAML parses the bare `on` key as True.
    assert "workflow_dispatch" in triggers
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert "scripts/verify_evidence_pack.py" in paths
        assert "scripts/build_verifier_binary.py" in paths
        assert "scripts/farna-verifier.spec" in paths


def test_the_workflow_matrix_covers_the_five_supported_targets() -> None:
    """All five OS/architecture targets build on their own runner."""
    matrix = _workflow()["jobs"]["build-and-smoke"]["strategy"]["matrix"]
    actual = [(entry["runner"], entry["os_name"], entry["arch"]) for entry in matrix["include"]]
    assert actual == EXPECTED_TARGETS


def test_the_workflow_runs_the_golden_fixture_smoke_on_every_target() -> None:
    """Each matrix job runs the five smoke checks against the frozen golden packs."""
    job = _workflow()["jobs"]["build-and-smoke"]
    runs = _run_blocks(job)
    assert "backend/tests/fixtures/evidence_packs" in runs
    assert "public_key.pem" in runs
    assert '"valid": 0' in runs
    assert '"tampered": 1' in runs
    assert '"outcome_not_verified": 4' in runs
    assert 'run(["--help"])' in runs
    assert 'run(["--self-check"])' in runs
    assert '"--expect-digest"' in runs
    assert '"0" * 64' in runs
    assert "TemporaryDirectory" in runs
    assert "shutil.copy2" in runs


def test_the_workflow_uploads_a_per_platform_artefact_and_sha256_file() -> None:
    """The uploaded artefact is named farna-verifier-<version>-<os>-<arch> with a .sha256."""
    job = _workflow()["jobs"]["build-and-smoke"]
    runs = _run_blocks(job)
    assert 'version="$(python - <<' in runs
    assert 'echo "version=${version}" >> "$GITHUB_OUTPUT"' in runs
    assert ".sha256" in runs
    assert "farna-verifier-${VERIFIER_VERSION}-${ASSET_OS}-${ASSET_ARCH}" in runs
    upload = [step for step in job["steps"] if step.get("name") == "Upload the verifier binary and checksum"]
    assert len(upload) == 1
    assert upload[0]["with"]["name"] == ("farna-verifier-${{ steps.version.outputs.version }}-${{ matrix.os_name }}-${{ matrix.arch }}")
    assert upload[0]["with"]["if-no-files-found"] == "error"
