"""Static and behavioural contracts for the native verifier build (FAR-3262).

These checks are deliberately fast and offline: the real proof is the local
build and the per-platform workflow run. They pin the build entry, that the
PyInstaller spec packages the ONE canonical verifier script, that the reusable
workflow matrix covers all five supported targets and runs the golden-fixture
smoke on each, that the release/signing jobs carry the protected GitHub
Environment, that the verifier release is keyed by the verifier's TOOL_VERSION
and built from an immutable SHA resolved once, and that code signing is
secret-gated with all-empty/warn-or-fail, partial/fail and complete/sign-and-
verify behaviour.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_verifier_binary.py"
SPEC = REPO_ROOT / "scripts" / "farna-verifier.spec"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-binaries.yml"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "verifier-release.yml"
VERIFIER = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
CHECKSUM_SCRIPT = REPO_ROOT / "scripts" / "verify_release_checksums.sh"

EXPECTED_TARGETS = [
    ("ubuntu-24.04", "linux", "x86_64"),
    ("ubuntu-24.04-arm", "linux", "arm64"),
    ("macos-14", "macos", "arm64"),
    ("macos-15-intel", "macos", "x64"),
    ("windows-latest", "windows", "x64"),
]

WINDOWS_SECRETS = ("WINDOWS_CERT_PFX_BASE64", "WINDOWS_CERT_PASSWORD")
MACOS_SECRETS = (
    "MACOS_DEVELOPER_ID_P12_BASE64",
    "MACOS_DEVELOPER_ID_P12_PASSWORD",
    "MACOS_NOTARY_APPLE_ID",
    "MACOS_NOTARY_TEAM_ID",
    "MACOS_NOTARY_PASSWORD",
)
EXPECTED_CALL_SECRETS = set(WINDOWS_SECRETS) | set(MACOS_SECRETS)
PROTECTED_ENVIRONMENT = "verifier-release"
CI_ENVIRONMENT = "verifier-ci"
ATTEST_ACTION_SHA = "4d101475d8b20a2381f78447822ac1eab6504dd8"


def _load_build_module() -> Any:
    spec = importlib.util.spec_from_file_location("build_verifier_binary_under_test", BUILD_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_workflow(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _workflow() -> dict[str, Any]:
    return _load_workflow(WORKFLOW)


def _triggers(workflow: dict[str, Any] | None = None) -> dict[str, Any]:
    loaded = _workflow() if workflow is None else workflow
    # PyYAML parses the bare `on` key as True (YAML 1.1).
    triggers = loaded.get("on", loaded.get(True))
    assert isinstance(triggers, dict)
    return triggers


def _run_blocks(job: dict[str, Any]) -> str:
    return "\n".join(str(step.get("run") or "") for step in job.get("steps") or [])


def _step_named(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [step for step in job.get("steps") or [] if step.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}, found {len(matches)}"
    return dict(matches[0])


def _step_names(job: dict[str, Any]) -> list[str]:
    return [str(step.get("name") or "") for step in job.get("steps") or []]


def _run_build_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _working_bash() -> str | None:
    """Return a bash that actually runs (the WSL stub on Windows does not)."""
    candidates: list[str] = []
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    for path in (
        "C:/Program Files/Git/bin/bash.exe",
        "C:/Program Files/Git/usr/bin/bash.exe",
    ):
        if Path(path).is_file() and path not in candidates:
            candidates.append(path)
    for candidate in candidates:
        try:
            probe = subprocess.run(  # noqa: S603 - fixed interpreter under test
                [candidate, "-c", "echo bash-ok"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except OSError:
            continue
        if probe.returncode == 0 and probe.stdout.strip() == "bash-ok":
            return candidate
    return None


def _release_recheck_steps() -> list[tuple[int, dict[str, Any]]]:
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    return [(index, dict(step)) for index, step in enumerate(release["steps"]) if "git ls-remote origin" in str(step.get("run") or "")]


def test_the_build_entry_and_spec_exist() -> None:
    """The build script, the PyInstaller spec and the canonical source are present."""
    assert VERIFIER.is_file()
    assert BUILD_SCRIPT.is_file()
    assert SPEC.is_file()
    assert WORKFLOW.is_file()
    assert CI_WORKFLOW.is_file()
    assert RELEASE_WORKFLOW.is_file()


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


def test_the_build_script_exposes_the_verifier_version_and_asset_names(tmp_path: Path) -> None:
    """The release workflows derive version and asset names from this one helper."""
    module = _load_build_module()

    # The target list is the build matrix contract, not an independent guess.
    assert tuple((os_name, arch) for _runner, os_name, arch in EXPECTED_TARGETS) == module.SUPPORTED_TARGETS

    # read_tool_version really reads TOOL_VERSION: prove it against a synthetic source.
    synthetic = tmp_path / "verifier.py"
    synthetic.write_text('X = 1\nTOOL_VERSION = "7.8.9"\n', encoding="utf-8")
    assert module.read_tool_version(synthetic) == "7.8.9"
    missing = tmp_path / "missing-version.py"
    missing.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="TOOL_VERSION not found"):
        module.read_tool_version(missing)

    # The release tag helper matches TOOL_VERSION and refuses every mismatch form.
    assert module.check_release_version("verifier-v7.8.9", synthetic) == "7.8.9"
    assert module.check_release_version("7.8.9", synthetic) == "7.8.9"
    assert module.check_release_version("refs/tags/verifier-v7.8.9", synthetic) == "7.8.9"
    with pytest.raises(SystemExit, match="does not match TOOL_VERSION"):
        module.check_release_version("verifier-v9.9.9", synthetic)
    with pytest.raises(SystemExit, match="does not match TOOL_VERSION"):
        module.check_release_version("9.9.9", synthetic)
    with pytest.raises(SystemExit, match="must not be empty"):
        module.check_release_version("verifier-v", synthetic)

    # Deterministic platform-identifying names, with .exe only for Windows.
    assert module.executable_name("linux") == "farna-verifier"
    assert module.executable_name("macos") == "farna-verifier"
    assert module.executable_name("windows") == "farna-verifier.exe"
    with pytest.raises(SystemExit, match="unsupported target OS"):
        module.executable_name("solaris")
    assert module.release_asset_name("1.2.3", "linux", "x86_64") == "farna-verifier-1.2.3-linux-x86_64"
    assert module.release_asset_name("1.2.3", "linux", "arm64") == "farna-verifier-1.2.3-linux-arm64"
    assert module.release_asset_name("1.2.3", "macos", "arm64") == "farna-verifier-1.2.3-macos-arm64"
    assert module.release_asset_name("1.2.3", "macos", "x64") == "farna-verifier-1.2.3-macos-x64"
    assert module.release_asset_name("1.2.3", "windows", "x64") == "farna-verifier-1.2.3-windows-x64.exe"
    assert module.expected_release_assets("1.2.3") == [
        "farna-verifier-1.2.3-linux-x86_64",
        "farna-verifier-1.2.3-linux-arm64",
        "farna-verifier-1.2.3-macos-arm64",
        "farna-verifier-1.2.3-macos-x64",
        "farna-verifier-1.2.3-windows-x64.exe",
    ]

    # The CLI modes run without the build dependencies (PyInstaller/cryptography).
    version_run = _run_build_script("--print-version")
    assert version_run.returncode == 0, version_run.stderr
    printed_version = version_run.stdout.strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", printed_version), printed_version
    assert printed_version == module.read_tool_version()

    assets_run = _run_build_script("--print-release-assets")
    assert assets_run.returncode == 0, assets_run.stderr
    assets = assets_run.stdout.strip().splitlines()
    assert assets == module.expected_release_assets(printed_version)
    assert len(assets) == len(module.SUPPORTED_TARGETS)

    # The per-target modes derive the executable and asset names from the same
    # helper the build workflow calls.
    for os_name, arch in module.SUPPORTED_TARGETS:
        binary_run = _run_build_script("--print-binary-name", os_name)
        assert binary_run.returncode == 0, binary_run.stderr
        assert binary_run.stdout.strip() == module.executable_name(os_name)
        asset_run = _run_build_script("--print-asset-name", os_name, arch)
        assert asset_run.returncode == 0, asset_run.stderr
        assert asset_run.stdout.strip() == module.release_asset_name(printed_version, os_name, arch)
    unsupported = _run_build_script("--print-asset-name", "linux", "s390x")
    assert unsupported.returncode != 0
    assert "unsupported release target" in unsupported.stderr

    # The CLI modes are mutually exclusive.
    conflicting = _run_build_script("--print-version", "--print-release-assets")
    assert conflicting.returncode != 0
    assert "not allowed with argument" in conflicting.stderr


def test_the_release_tag_is_the_verifier_version_and_a_mismatch_fails() -> None:
    """Tag/version equality is enforced by the build script the release workflow calls.

    A verifier release is keyed by the verifier's own TOOL_VERSION, not the
    product version, so the check mode must accept the matching tag and FAIL on
    any mismatch - proved both in-process and through the CLI subprocess.
    """
    module = _load_build_module()
    version_run = _run_build_script("--print-version")
    assert version_run.returncode == 0, version_run.stderr
    version = version_run.stdout.strip()

    matching_tag = f"{module.RELEASE_TAG_PREFIX}{version}"
    matched = _run_build_script("--check-release-version", matching_tag)
    assert matched.returncode == 0, matched.stderr
    assert matched.stdout.strip() == version
    matched_ref = _run_build_script("--check-release-version", f"refs/tags/{matching_tag}")
    assert matched_ref.returncode == 0, matched_ref.stderr
    assert matched_ref.stdout.strip() == version
    matched_bare = _run_build_script("--check-release-version", version)
    assert matched_bare.returncode == 0, matched_bare.stderr
    assert matched_bare.stdout.strip() == version

    wrong_version = "0.0.0" if version != "0.0.0" else "9.9.9"
    mismatch = _run_build_script("--check-release-version", f"{module.RELEASE_TAG_PREFIX}{wrong_version}")
    assert mismatch.returncode != 0
    assert "does not match TOOL_VERSION" in mismatch.stderr

    # The release workflow's push trigger prefix is the same verifier-v prefix.
    triggers = _triggers(_load_workflow(RELEASE_WORKFLOW))
    assert triggers["push"]["tags"] == [f"{module.RELEASE_TAG_PREFIX}*"]


def test_the_reusable_workflow_is_workflow_call_only_with_an_explicit_ref_environment_and_signing_secrets() -> None:
    """No pull_request trigger; the ref, environment and require_signing are required, no caller-sha fallback."""
    workflow = _workflow()
    triggers = _triggers(workflow)
    assert set(triggers) == {"workflow_call"}
    for forbidden in ("pull_request", "push", "workflow_dispatch"):
        assert forbidden not in triggers

    call = triggers["workflow_call"]
    inputs = call["inputs"]
    assert set(inputs) == {"ref", "environment", "require_signing"}
    assert inputs["ref"]["required"] is True
    assert inputs["ref"]["type"] == "string"
    assert inputs["environment"]["required"] is True
    assert inputs["environment"]["type"] == "string"
    assert inputs["require_signing"]["required"] is True
    assert inputs["require_signing"]["type"] == "boolean"

    secrets = call["secrets"]
    # MINISIGN_SECRET_KEY is not part of the reusable workflow's secret set: the
    # release job reads it directly.
    assert set(secrets) == EXPECTED_CALL_SECRETS
    assert "MINISIGN_SECRET_KEY" not in secrets
    for name in EXPECTED_CALL_SECRETS:
        assert secrets[name]["required"] is False, f"{name} must stay optional so an absent credential warns rather than failing the call"

    job = workflow["jobs"]["build-and-smoke"]
    assert job["environment"] == "${{ inputs.environment }}"
    checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["ref"] == "${{ inputs.ref }}"
    assert checkouts[0]["with"]["persist-credentials"] is False
    # No implicit fallback to the caller's sha anywhere in the reusable workflow.
    assert "github.sha" not in WORKFLOW.read_text(encoding="utf-8")
    assert "inputs.ref ||" not in WORKFLOW.read_text(encoding="utf-8")


def test_the_ci_workflow_triggers_on_pr_and_push_paths_and_passes_no_secrets() -> None:
    """The PR/push gate calls the reusable workflow with no credentials and the unprotected environment."""
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"\$\{\{[^}]*\bsecrets\.", ci_text) is None
    assert "secrets:" not in ci_text

    workflow = _load_workflow(CI_WORKFLOW)
    triggers = _triggers(workflow)
    assert "pull_request" in triggers
    assert "push" in triggers
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert "scripts/verify_evidence_pack.py" in paths
        assert "scripts/build_verifier_binary.py" in paths
        assert "scripts/farna-verifier.spec" in paths
    assert triggers["push"]["branches"] == ["main"]

    job = workflow["jobs"]["verifier-binaries"]
    assert job["uses"] == "./.github/workflows/verifier-binaries.yml"
    assert "secrets" not in job
    assert job["with"] == {
        "ref": "${{ github.ref }}",
        "environment": CI_ENVIRONMENT,
        "require_signing": False,
    }
    assert job["permissions"] == {"contents": "read"}


def test_the_pr_path_passes_no_secrets_and_the_release_path_uses_the_protected_environment() -> None:
    """The PR path supplies NO secrets; the release/signing jobs name the environment the release requires."""
    ci_workflow = _load_workflow(CI_WORKFLOW)
    for job in ci_workflow["jobs"].values():
        assert isinstance(job, dict)
        assert "secrets" not in job

    release_workflow = _load_workflow(RELEASE_WORKFLOW)
    build_job = release_workflow["jobs"]["build"]
    # Explicit mapping, never `inherit`: GitHub resolves environment-scoped
    # secrets for an explicitly mapped secret in the called job that declares
    # the environment.
    assert build_job["secrets"] == {name: f"${{{{ secrets.{name} }}}}" for name in sorted(EXPECTED_CALL_SECRETS)}
    assert build_job["secrets"] != "inherit"
    assert build_job["with"]["environment"] == PROTECTED_ENVIRONMENT
    assert build_job["with"]["require_signing"] is True

    release_job = release_workflow["jobs"]["release"]
    assert release_job["environment"] == PROTECTED_ENVIRONMENT

    # The reusable workflow job is the job that receives the environment, so a
    # caller choosing verifier-release reaches the environment-scoped secrets.
    build_and_smoke = _workflow()["jobs"]["build-and-smoke"]
    assert build_and_smoke["environment"] == "${{ inputs.environment }}"

    # verifier-ci names an unprotected environment, never the protected one.
    ci_job = ci_workflow["jobs"]["verifier-binaries"]
    assert ci_job["with"]["environment"] != PROTECTED_ENVIRONMENT
    assert ci_job["with"]["require_signing"] is False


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


def test_the_smoke_runs_after_signing_so_a_broken_signed_binary_fails_the_job() -> None:
    """The signed binary is what gets smoke-tested, not the unsigned build."""
    job = _workflow()["jobs"]["build-and-smoke"]
    names = _step_names(job)
    smoke = names.index("Run the five golden-fixture smoke checks")
    windows_sign = names.index("Sign the Windows binary and verify the Authenticode signature")
    macos_sign = names.index("Sign and notarize the macOS binary and verify signature and notarization")
    assert windows_sign < smoke
    assert macos_sign < smoke


def test_the_job_timeout_leaves_room_for_notarization_latency() -> None:
    """The 30-minute timeout was too tight once notarytool --wait is in the job."""
    job = _workflow()["jobs"]["build-and-smoke"]
    assert job["timeout-minutes"] >= 60


def test_the_workflow_names_each_release_asset_and_checksum_deterministically() -> None:
    """The built executable is renamed to the release asset name, then checksummed."""
    job = _workflow()["jobs"]["build-and-smoke"]
    runs = _run_blocks(job)
    assert 'version="$(python scripts/build_verifier_binary.py --print-version)"' in runs
    assert 'echo "version=${version}" >> "$GITHUB_OUTPUT"' in runs
    # Both the executable name and the asset name are derived from the helper,
    # not re-implemented in shell.
    assert 'built_name="$(python scripts/build_verifier_binary.py --print-binary-name "${ASSET_OS}")"' in runs
    assert 'asset="$(python scripts/build_verifier_binary.py --print-asset-name "${ASSET_OS}" "${ASSET_ARCH}")"' in runs
    assert 'asset="farna-verifier-${VERIFIER_VERSION}' not in runs
    assert 'built="${built}.exe"' not in runs
    assert 'asset="${asset}.exe"' not in runs
    assert 'mv -- "$built" "dist/release/${asset}"' in runs
    assert 'echo "BINARY_PATH=dist/release/${asset}"' in runs
    assert 'checksum_file.write_text(f"{digest}  {asset}\\n"' in runs
    assert ".sha256" in runs
    upload = _step_named(job, "Upload the verifier binary and checksum")
    assert upload["with"]["name"] == ("farna-verifier-${{ steps.version.outputs.version }}-${{ matrix.os_name }}-${{ matrix.arch }}")
    assert upload["with"]["path"] == "dist/release/*"
    assert upload["with"]["if-no-files-found"] == "error"


def test_the_signing_steps_are_gated_on_their_secret_groups_in_three_cases() -> None:
    """Windows and macOS signing: all-empty warns, partial fails, complete signs and verifies."""
    workflow = _workflow()
    job = workflow["jobs"]["build-and-smoke"]
    text = WORKFLOW.read_text(encoding="utf-8")

    for secret in EXPECTED_CALL_SECRETS:
        assert secret in text, f"{secret} is not named in verifier-binaries.yml"

    windows = _step_named(job, "Sign the Windows binary and verify the Authenticode signature")
    assert windows["if"] == "matrix.os_name == 'windows'"
    assert windows["shell"] == "pwsh"
    assert windows["env"] == {
        "WINDOWS_CERT_PFX_BASE64": "${{ secrets.WINDOWS_CERT_PFX_BASE64 }}",
        "WINDOWS_CERT_PASSWORD": "${{ secrets.WINDOWS_CERT_PASSWORD }}",
        "REQUIRE_SIGNING": "${{ inputs.require_signing }}",
    }
    win_script = windows["run"]

    # Case 1 - the WHOLE Windows group is empty: require_signing true fails
    # loudly; require_signing false warns loudly and continues unsigned.
    assert "$hasPfx = -not [string]::IsNullOrWhiteSpace($pfxBase64)" in win_script
    assert "$hasPassword = -not [string]::IsNullOrEmpty($pfxPassword)" in win_script
    all_empty_open = "if (-not $hasPfx -and -not $hasPassword) {"
    assert all_empty_open in win_script
    partial_open = "if (-not $hasPfx -or -not $hasPassword) {"
    all_empty_branch = win_script[win_script.index(all_empty_open) : win_script.index(partial_open)]
    required_branch = all_empty_branch[all_empty_branch.index("if ($env:REQUIRE_SIGNING -eq 'true') {") : all_empty_branch.index('Write-Host "::warning::')]
    assert "::error::" in required_branch
    assert "require_signing is true" in required_branch
    assert "exit 1" in required_branch
    assert "::warning::" in all_empty_branch
    assert "require_signing is false" in all_empty_branch
    assert "UNSIGNED" in all_empty_branch
    assert "exit 0" in all_empty_branch

    # Case 2 - ANY secret present but the group incomplete: fail loudly.
    partial_open = "if (-not $hasPfx -or -not $hasPassword) {"
    assert partial_open in win_script
    partial_branch = win_script[win_script.index(partial_open) :]
    partial_branch = partial_branch[: partial_branch.index("}")]
    assert "::error::" in partial_branch
    assert "incomplete" in partial_branch
    assert "exit 1" in partial_branch

    # Case 3 - the group is complete: sign, verify and fail on any error. The PFX
    # is imported with a SecureString and signed by THUMBPRINT, so the password is
    # never on an external process command line.
    assert "ConvertTo-SecureString -String $pfxPassword -AsPlainText -Force" in win_script
    assert "Import-PfxCertificate -FilePath $pfxPath -CertStoreLocation 'Cert:\\CurrentUser\\My' -Password $securePassword" in win_script
    assert "$thumbprint = $cert.Thumbprint" in win_script
    assert "& $signtool sign /sha1 $thumbprint /fd SHA256 /tr" in win_script
    assert "/td SHA256 $binary" in win_script
    assert "/p $pfxPassword" not in win_script
    assert "/f $pfxPath" not in win_script
    assert "& $signtool verify /pa /v $binary" in win_script
    assert win_script.count("if ($LASTEXITCODE -ne 0) { throw") == 2
    assert "Get-AuthenticodeSignature" in win_script
    assert "if ($signature.Status -ne 'Valid')" in win_script
    assert "$securePassword.Dispose()" in win_script
    assert 'Remove-Item -Path "Cert:\\CurrentUser\\My\\$thumbprint"' in win_script
    assert "Remove-Item -LiteralPath $workDir -Recurse -Force" in win_script

    macos = _step_named(job, "Sign and notarize the macOS binary and verify signature and notarization")
    assert macos["if"] == "matrix.os_name == 'macos'"
    assert macos["shell"] == "bash"
    assert macos["env"] == {
        **{name: f"${{{{ secrets.{name} }}}}" for name in MACOS_SECRETS},
        "REQUIRE_SIGNING": "${{ inputs.require_signing }}",
    }
    mac_script = macos["run"]

    # Case 1 - the WHOLE macOS group is empty: require_signing true fails
    # loudly; require_signing false warns loudly and continues unsigned.
    assert "macos_secrets=(MACOS_DEVELOPER_ID_P12_BASE64 MACOS_DEVELOPER_ID_P12_PASSWORD MACOS_NOTARY_APPLE_ID MACOS_NOTARY_TEAM_ID MACOS_NOTARY_PASSWORD)" in mac_script
    all_empty_mac = 'if [ "$has_any" -eq 0 ]; then'
    assert all_empty_mac in mac_script
    mac_empty_start = mac_script.index(all_empty_mac)
    mac_empty_branch = mac_script[mac_empty_start : mac_script.index('for name in "${macos_secrets[@]}"; do', mac_empty_start)]
    required_mac = mac_empty_branch[mac_empty_branch.index('if [ "${REQUIRE_SIGNING}" = "true" ]; then') : mac_empty_branch.index('echo "::warning::')]
    assert "::error::" in required_mac
    assert "require_signing is true" in required_mac
    assert "exit 1" in required_mac
    assert "::warning::" in mac_empty_branch
    assert "require_signing is false" in mac_empty_branch
    assert "UNSIGNED and NOT NOTARIZED" in mac_empty_branch
    assert "exit 0" in mac_empty_branch

    # Case 2 - ANY secret present but the group incomplete: fail loudly.
    assert 'for name in "${macos_secrets[@]}"; do' in mac_script
    partial_loop = mac_script.rindex('for name in "${macos_secrets[@]}"; do')
    partial_mac = mac_script[partial_loop : mac_script.index("done", partial_loop)]
    assert "::error::" in partial_mac
    assert "incomplete" in partial_mac
    assert "exit 1" in partial_mac

    # Case 3 - complete: sign with the entitlements and hardened runtime, add the
    # temporary keychain to the search list and pass --keychain, verify, notarize.
    assert "com.apple.security.cs.disable-library-validation" in mac_script
    assert 'security list-keychains -d user -s "$keychain"' in mac_script
    assert '--entitlements "$entitlements"' in mac_script
    assert "--options runtime" in mac_script
    assert '--keychain "$keychain"' in mac_script
    assert '--sign "$identity"' in mac_script
    assert 'codesign --verify --strict --verbose=2 "$binary"' in mac_script
    assert "codesign -d --entitlements :-" in mac_script
    assert "disable-library-validation" in mac_script
    assert "grep -q '^Authority=Developer ID Application: '" in mac_script
    assert "grep -q 'flags=.*runtime'" in mac_script
    assert "grep -q '^Timestamp='" in mac_script
    assert "ditto -c -k" in mac_script
    assert "xcrun notarytool submit" in mac_script
    assert "--wait --output-format json" in mac_script
    assert 'if status != "Accepted":' in mac_script
    # The P12 is decoded from an environment variable inside a script, never
    # passed on a command line (the base64 blob is read from os.environ).
    assert 'os.environ["MACOS_DEVELOPER_ID_P12_BASE64"]' in mac_script
    assert '"$MACOS_DEVELOPER_ID_P12_BASE64"' not in mac_script

    # No secret literal is hard-coded: every secret-bearing env value is an expression.
    for step in (windows, macos):
        for key, value in step["env"].items():
            if key == "REQUIRE_SIGNING":
                assert value == "${{ inputs.require_signing }}"
                continue
            assert re.fullmatch(r"\$\{\{ secrets\.[A-Z0-9_]+ \}\}", value), value
    assert "BEGIN CERTIFICATE" not in text
    assert "BEGIN PRIVATE KEY" not in text


def test_the_release_triggers_and_concurrency_isolate_it_from_pr_and_main_pushes() -> None:
    """The verifier release is tag-only and is never cancelled by an unrelated push."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    triggers = _triggers(workflow)
    assert triggers["push"]["tags"] == ["verifier-v*"]
    # Tag-only dispatch: no free-text version input; the tag ref supplies both
    # the version and the attestation commit.
    assert "workflow_dispatch" in triggers
    assert not triggers["workflow_dispatch"]
    assert "inputs.version" not in RELEASE_WORKFLOW.read_text(encoding="utf-8")

    release_concurrency = workflow["concurrency"]
    assert release_concurrency["cancel-in-progress"] is False
    # Keyed per version tag ref: push and dispatch both run on the same
    # verifier-v<version> tag ref, so github.ref_name is the tag name for both,
    # and two different versions do not block one another.
    assert release_concurrency["group"] == "verifier-release-${{ github.ref_name }}"
    assert "github.ref_name" in str(release_concurrency["group"])
    assert "verifier-ci" not in str(release_concurrency["group"])

    ci_concurrency = _load_workflow(CI_WORKFLOW)["concurrency"]
    assert str(ci_concurrency["group"]).startswith("verifier-ci-")
    assert ci_concurrency["cancel-in-progress"] is True
    assert ci_concurrency["group"] != release_concurrency["group"]

    # The reusable workflow itself carries no concurrency group that could share
    # a cancel-with-the-caller group.
    assert "concurrency" not in _workflow()


def test_a_workflow_dispatch_from_a_non_tag_ref_fails_closed(tmp_path: Path) -> None:
    """A branch dispatch cannot satisfy the tag-only, protected-environment contract."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    tagref = _step_named(workflow["jobs"]["verify-version"], "Validate the release tag ref")
    script = tagref["run"]
    assert "refs/tags/verifier-v*" in script
    assert "github.ref_name" in str(tagref["env"]["REF_NAME"])

    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the tag-ref validation")
    script_path = tmp_path / "tagref.sh"
    script_path.write_text(script, encoding="utf-8")

    non_tag_output = tmp_path / "non-tag-output.txt"
    non_tag = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        env={
            **os.environ,
            "EVENT_NAME": "workflow_dispatch",
            "REF": "refs/heads/main",
            "REF_NAME": "main",
            "GITHUB_OUTPUT": non_tag_output.as_posix(),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert non_tag.returncode != 0, "a workflow_dispatch from a non-tag ref must fail"
    non_tag_output_text = non_tag.stdout + non_tag.stderr
    assert "refs/tags/verifier-v*" in non_tag_output_text
    assert "refs/heads/main" in non_tag_output_text
    assert not non_tag_output.exists()

    # A well-formed tag ref passes and supplies the tag_ref output.
    tag_output = tmp_path / "tag-output.txt"
    tagged = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        env={
            **os.environ,
            "EVENT_NAME": "workflow_dispatch",
            "REF": "refs/tags/verifier-v1.2.3",
            "REF_NAME": "verifier-v1.2.3",
            "GITHUB_OUTPUT": tag_output.as_posix(),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert tagged.returncode == 0, tagged.stderr
    assert "tag_ref=refs/tags/verifier-v1.2.3" in tag_output.read_text(encoding="utf-8")


def test_the_release_workflow_asserts_tool_version_and_passes_the_resolved_sha_not_the_tag() -> None:
    """verify-version resolves the tag ONCE to a commit SHA, proves it on main, and passes that SHA on."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    assert job["timeout-minutes"] > 0, "verify-version needs a bounded timeout"
    assert job["outputs"]["version"] == "${{ steps.check.outputs.version }}"
    assert job["outputs"]["sha"] == "${{ steps.check.outputs.sha }}"
    assert "ref" not in job["outputs"]

    tagref = _step_named(job, "Validate the release tag ref")
    assert tagref["id"] == "tagref"
    assert tagref["env"]["REF"] == "${{ github.ref }}"
    assert tagref["env"]["REF_NAME"] == "${{ github.ref_name }}"
    normalise = tagref["run"]
    # The tag ref is the only input: it must be refs/tags/verifier-v<version>.
    assert "refs/tags/verifier-v*" in normalise
    assert 'raw="${REF_NAME#verifier-v}"' in normalise
    assert 'echo "tag_ref=${REF}" >> "$GITHUB_OUTPUT"' in normalise

    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ steps.tagref.outputs.tag_ref }}"
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0

    ancestry = _step_named(job, "Resolve the tag commit and verify it is reachable from origin/main")
    ancestry_index = next(index for index, step in enumerate(job["steps"]) if step.get("name") == "Resolve the tag commit and verify it is reachable from origin/main")
    ancestry_script = ancestry["run"]
    # Pure git, before any repository helper: resolve HEAD, fetch main, merge-base.
    assert 'sha="$(git rev-parse "HEAD^{commit}")"' in ancestry_script
    assert 'echo "sha=${sha}"' in ancestry_script
    assert "git -c" in ancestry_script
    assert "fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main" in ancestry_script
    assert 'git merge-base --is-ancestor "$sha" refs/remotes/origin/main' in ancestry_script
    assert "not reachable from origin/main" in ancestry_script
    assert "build_verifier_binary.py" not in ancestry_script
    assert "python" not in ancestry_script
    assert "unset GITHUB_TOKEN token_header" in ancestry_script

    check_name = "Assert TOOL_VERSION and require the committed signing key"
    check = _step_named(job, check_name)
    check_index = next(index for index, step in enumerate(job["steps"]) if step.get("name") == check_name)
    assert ancestry_index < check_index, "the ancestry gate must run before the repository helpers"
    assert check["id"] == "check"
    assert check["env"]["SHA"] == "${{ steps.ancestry.outputs.sha }}"
    assert "GITHUB_TOKEN" not in check["env"], "the helper must not receive a GitHub token"
    script = check["run"]
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in script
    assert "scripts/build_verifier_binary.py --print-release-assets" in script
    assert 'echo "sha=${sha}"' in script
    assert '"$GITHUB_OUTPUT"' in script

    # Ordered across the job, merge-base precedes the first helper call, and no
    # step before the ancestry gate invokes a repository helper.
    ordered = "\n".join(str(step.get("run") or "") for step in job["steps"])
    assert ordered.index("git merge-base --is-ancestor") < ordered.index("scripts/build_verifier_binary.py")
    for step in job["steps"][:ancestry_index]:
        assert "build_verifier_binary.py" not in str(step.get("run") or "")
    # The GitHub token is confined to the single ancestry step that fetches main.
    token_steps = [str(step.get("name")) for step in job["steps"] if "GITHUB_TOKEN" in (step.get("env") or {})]
    assert token_steps == ["Resolve the tag commit and verify it is reachable from origin/main"]

    build = workflow["jobs"]["build"]
    assert build["uses"] == "./.github/workflows/verifier-binaries.yml"
    # The build job receives the resolved SHA, never the mutable tag ref.
    assert build["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "refs/tags" not in build["with"]["ref"]
    assert "needs.verify-version.outputs.ref" not in str(build["with"]["ref"])

    release = workflow["jobs"]["release"]
    assert release["env"]["TAG"] == "verifier-v${{ needs.verify-version.outputs.version }}"
    assert release["env"]["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    assert release["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    assert release["needs"] == ["verify-version", "build"]
    release_checkout = next(step for step in release["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert release_checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "needs.verify-version.outputs.ref" not in str(release_checkout["with"]["ref"])


def test_the_release_fails_before_the_build_when_the_tag_has_no_committed_signing_key() -> None:
    """A verifier release MUST be signed: the committed public key is checked before the build starts."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    check = _step_named(job, "Assert TOOL_VERSION and require the committed signing key")
    script = check["run"]
    assert "if [ ! -s release/minisign.pub ]; then" in script
    assert "the tag has no committed release/minisign.pub; verifier releases require it" in script
    assert "exit 1" in script.split("if [ ! -s release/minisign.pub ]; then", 1)[1]
    # The build job depends on verify-version, so this check runs before anything is built.
    assert workflow["jobs"]["build"]["needs"] == "verify-version"
    assert workflow["jobs"]["release"]["needs"] == ["verify-version", "build"]


def test_the_release_workflow_derives_asset_names_from_the_script_and_attests_each_binary() -> None:
    """Asset names come from --print-release-assets; every binary is attested."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    release = workflow["jobs"]["release"]
    names = _step_names(release)

    resolve = _step_named(release, "Resolve and verify the expected release assets")
    assert resolve["id"] == "assets"
    resolve_script = resolve["run"]
    assert "mapfile -t expected < <(python3 scripts/build_verifier_binary.py --print-release-assets)" in resolve_script
    # The expected count is derived from the script's output, never a literal.
    assert "-ne 5" not in resolve_script
    assert 'if [ "${#expected[@]}" -eq 0 ]; then' in resolve_script
    assert 'paths="${paths}release-assets/${asset}"' in resolve_script
    assert 'echo "paths<<EOF"' in resolve_script

    sums = _step_named(release, "Write SHA256SUMS over the verifier binaries")
    assert "python3 ../scripts/build_verifier_binary.py --print-release-assets" in sums["run"]
    assert 'expected_count="$(python3 ../scripts/build_verifier_binary.py --print-release-assets | wc -l)"' in sums["run"]
    assert 'if [ "$(wc -l < SHA256SUMS)" -ne "$expected_count" ]; then' in sums["run"]
    assert "-ne 5" not in sums["run"]
    assert 'sha256sum "$asset" >> SHA256SUMS' in sums["run"]

    attest = _step_named(release, "Attest each verifier binary with build provenance")
    assert str(attest["uses"]).startswith(f"actions/attest-build-provenance@{ATTEST_ACTION_SHA}")
    assert attest["with"]["subject-path"] == "${{ steps.assets.outputs.paths }}"
    assert "attestations" in release["permissions"]
    assert "id-token" in release["permissions"]
    assert names.index("Resolve and verify the expected release assets") < names.index("Attest each verifier binary with build provenance")

    publish = _step_named(release, "Create or update the verifier GitHub release")
    publish_script = publish["run"]
    assert 'gh release view "${TAG}"' in publish_script
    assert 'gh release upload "${TAG}" "${assets[@]}" --clobber' in publish_script
    assert 'gh release create "${TAG}" "${assets[@]}"' in publish_script
    assert "--verify-tag" in publish_script
    assert "assets=(release-assets/SHA256SUMS release-assets/SHA256SUMS.minisig)" in publish_script
    assert 'assets+=("release-assets/minisign.pub")' in publish_script
    assert "python3 scripts/build_verifier_binary.py --print-release-assets" in publish_script


def test_the_verifier_release_is_never_marked_latest_on_create_or_existing_paths() -> None:
    """A verifier-v* release must never become /releases/latest (the bundle-v* install pointer)."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    publish = _step_named(release, "Create or update the verifier GitHub release")
    script = publish["run"]

    existing_open = 'if gh release view "${TAG}" >/dev/null 2>&1; then'
    assert existing_open in script
    existing_branch, new_branch = script[script.index(existing_open) :].split("\nelse\n", maxsplit=1)
    # Existing release: edit to Latest=false before re-uploading assets.
    assert 'gh release edit "${TAG}" --latest=false' in existing_branch
    assert existing_branch.index('gh release edit "${TAG}" --latest=false') < existing_branch.index("gh release upload")
    # New release: create with --latest=false.
    create_index = new_branch.index('gh release create "${TAG}"')
    create_command = new_branch[create_index : new_branch.index("\nfi")]
    assert "--latest=false" in create_command
    assert "--verify-tag" in create_command


def test_the_release_workflow_proves_the_published_assets_with_the_shipped_auditor_after_upload() -> None:
    """Post-upload, download the released assets and run verify_release_checksums.sh."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    names = _step_names(release)
    publish_index = names.index("Create or update the verifier GitHub release")
    audit_name = "Download the published assets and prove them with the shipped checksum script"
    audit_index = names.index(audit_name)
    assert publish_index < audit_index

    audit = _step_named(release, audit_name)
    script = audit["run"]
    assert 'gh release download "${TAG}" --dir "$audit_dir"' in script
    assert "cmp -s release/minisign.pub" in script
    assert "python3 scripts/build_verifier_binary.py --print-release-assets" in script
    assert 'bash scripts/verify_release_checksums.sh "$audit_dir"' in script

    # The shipped auditor proves the signature before trusting the checksum list.
    checksum_script = CHECKSUM_SCRIPT.read_text(encoding="utf-8")
    assert checksum_script.index("minisign -V ") < checksum_script.index("sha256sum --check")


def test_the_release_workflow_publishes_a_signed_checksum_list_and_the_committed_key() -> None:
    """The release signs SHA256SUMS and ships the committed minisign.pub as an asset."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    release = workflow["jobs"]["release"]
    names = _step_names(release)
    assert "Sign SHA256SUMS with minisign and verify the signature" in names
    sign_step = _step_named(release, "Sign SHA256SUMS with minisign and verify the signature")
    assert sign_step["env"]["SIGN_CHECKSUMS"] == "release-assets/SHA256SUMS"
    assert sign_step["env"]["MINISIGN_SECRET_KEY"] == "${{ secrets.MINISIGN_SECRET_KEY }}"

    require = _step_named(release, "Require the signed checksum list and committed key before publishing")
    assert "release-assets/SHA256SUMS.minisig" in require["run"]
    assert "release/minisign.pub" in require["run"]

    stage = _step_named(release, "Stage the committed public key for the release")
    assert "cp -- release/minisign.pub release-assets/minisign.pub" in stage["run"]
    # Unconditional: the key's presence was enforced before the build.
    assert "if [ -f release/minisign.pub ]" not in stage["run"]

    # The install block is inlined and the release carries the marked blocks.
    install = _step_named(release, "Install the pinned minisign the sign step needs")
    assert "# >>> far-3268 minisign install" in install["run"]
    assert "# >>> far-3268 sign and verify" in sign_step["run"]


def test_the_release_rechecks_the_remote_tag_sha_immediately_before_publish_and_before_proof() -> None:
    """A force-moved tag must fail immediately before publishing and again before the post-upload proof."""
    release = _load_workflow(RELEASE_WORKFLOW)["jobs"]["release"]
    assert release["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    rechecks = _release_recheck_steps()
    assert len(rechecks) == 2, f"expected two remote tag SHA rechecks, found {len(rechecks)}"

    publish_index = next(index for index, step in enumerate(release["steps"]) if step.get("name") == "Create or update the verifier GitHub release")
    audit_index = next(index for index, step in enumerate(release["steps"]) if step.get("name") == "Download the published assets and prove them with the shipped checksum script")
    recheck_indices = [index for index, _step in rechecks]
    assert recheck_indices == [publish_index - 1, audit_index - 1], "each tag-SHA recheck must sit immediately before its publish/proof step"
    for _index, step in rechecks:
        script = step["run"]
        assert 'git ls-remote origin "refs/tags/${TAG}^{}"' in script
        assert '"$peeled" != "${RELEASE_SHA}"' in script
        assert "exit 1" in script
        assert "refusing to" in script


def test_the_tag_sha_recheck_fails_when_the_remote_tag_moved_and_passes_on_the_verified_sha(tmp_path: Path) -> None:
    """Execute both recheck scripts: a moved tag fails closed, the verified SHA passes."""
    rechecks = _release_recheck_steps()
    assert len(rechecks) == 2
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the tag-SHA rechecks")

    verified_sha = "a" * 40
    moved_sha = "b" * 40
    for index, step in rechecks:
        wrapper = tmp_path / f"recheck-{index}.sh"
        fake_git = "git() {\n  printf '%s\\trefs/tags/verifier-v1.2.3^{}\\n' \"${FAKE_SHA}\"\n}\n"
        wrapper.write_text(fake_git + step["run"], encoding="utf-8")
        env_base = {
            **os.environ,
            "TAG": "verifier-v1.2.3",
            "RELEASE_SHA": verified_sha,
        }
        moved = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, wrapper.as_posix()],
            env={**env_base, "FAKE_SHA": moved_sha},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert moved.returncode != 0, "a remote tag moved off the verified commit must fail the check"
        moved_output = moved.stdout + moved.stderr
        assert "refusing to" in moved_output
        assert moved_sha in moved_output
        assert verified_sha in moved_output

        verified = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, wrapper.as_posix()],
            env={**env_base, "FAKE_SHA": verified_sha},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert verified.returncode == 0, verified.stdout + verified.stderr


def test_the_docs_state_the_signing_environment_as_a_requirement_not_a_present_fact() -> None:
    """The docs must not claim the protected environment already exists, and must state the repository-scoped key honestly."""
    docs = (REPO_ROOT / "docs" / "offline-verifiable-evidence.md").read_text(encoding="utf-8")
    flat = " ".join(docs.split())

    assert "live in the protected GitHub Environment" not in flat
    assert "restricted to `verifier-v*` tag refs, not at repository level" not in flat
    assert "requires an operator to create the GitHub Environment `verifier-release`, restricted to `verifier-v*` tag refs" in flat
    assert "`MINISIGN_SECRET_KEY` remains repository-scoped today" in flat
    assert "product release workflows read it there" in flat
    assert "deliberately untouched" in flat
    assert "separate follow-up" in flat
    assert "dispatch from a branch is refused" in flat
    assert "no version input" in flat
