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

WINDOWS_SECRETS = ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID")
MACOS_SECRETS = (
    "MACOS_DEVELOPER_ID_CERTIFICATE_P12",
    "MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD",
    "MACOS_NOTARY_API_KEY_P8",
    "MACOS_NOTARY_KEY_ID",
    "MACOS_NOTARY_ISSUER_ID",
)
EXPECTED_CALL_SECRETS = set(WINDOWS_SECRETS) | set(MACOS_SECRETS)
PROTECTED_ENVIRONMENT = "verifier-release"
CI_ENVIRONMENT = "verifier-ci"
PYPI_ENVIRONMENT = "pypi"
ATTEST_ACTION_SHA = "4d101475d8b20a2381f78447822ac1eab6504dd8"
AZURE_LOGIN_ACTION_SHA = "a641126d1b8aa4d1fa005f4f92df94a3a4c4c906"
TRUSTED_SIGNING_ACTION_SHA = "c7ab2a863ab5f9a846ddb8265964877ef296ee82"
PYPI_PUBLISH_ACTION_SHA = "7245906fb61fa33a13554f9d5fb856fe61758086"


def _invented_secret_names() -> tuple[str, ...]:
    """The made-up signing secret names FAR-3448 removed, built from parts so a grep of the tests finds none."""
    return (
        "_".join(("WINDOWS", "CERT", "PFX", "BASE64")),
        "_".join(("WINDOWS", "CERT", "PASSWORD")),
        "_".join(("MACOS", "DEVELOPER", "ID", "P12", "BASE64")),
        "_".join(("MACOS", "DEVELOPER", "ID", "P12", "PASSWORD")),
        "_".join(("MACOS", "NOTARY", "APPLE", "ID")),
        "_".join(("MACOS", "NOTARY", "TEAM", "ID")),
        "_".join(("MACOS", "NOTARY", "PASSWORD")),
    )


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


_TAG_SCRIPT_TEMPLATE = '#!/usr/bin/env python3\nimport os\nfrom pathlib import Path\n\n_execution_marker = os.environ.get("VERIFIER_TAG_EXECUTION_MARKER")\nif _execution_marker:\n    Path(_execution_marker).write_text("executed", encoding="utf-8")\n\nTOOL_VERSION = "{version}"\n'


def _git_test_env(tmp_path: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for test git commands and workflow bash steps: fixed identity, no user config."""
    empty_config = tmp_path / "empty.gitconfig"
    if not empty_config.exists():
        empty_config.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": str(empty_config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Verifier Release Test",
        "GIT_AUTHOR_EMAIL": "verifier-release-test@example.invalid",
        "GIT_COMMITTER_NAME": "Verifier Release Test",
        "GIT_COMMITTER_EMAIL": "verifier-release-test@example.invalid",
    }
    if extra is not None:
        env.update(extra)
    return env


def _git(cwd: Path, tmp_path: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None, "git must be on PATH to build the release fixture repository"
    result = subprocess.run(  # noqa: S603 - resolved git executable driving a throwaway test repository
        [git, *args],
        cwd=str(cwd),
        env=_git_test_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"git {' '.join(args)} in {cwd}: {result.stderr}"
    return result.stdout.strip()


def _write_verifier_tree(work: Path, version: str) -> None:
    scripts = work / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "verify_evidence_pack.py").write_text(_TAG_SCRIPT_TEMPLATE.format(version=version), encoding="utf-8", newline="\n")
    shutil.copy2(BUILD_SCRIPT, scripts / "build_verifier_binary.py")


def _commit_verifier(work: Path, tmp_path: Path, version: str, message: str) -> str:
    _write_verifier_tree(work, version)
    _git(work, tmp_path, "add", "--", "scripts")
    _git(work, tmp_path, "commit", "-m", message)
    return _git(work, tmp_path, "rev-parse", "HEAD")


def _make_release_fixture(tmp_path: Path) -> dict[str, Any]:
    """A local origin repository plus a working clone of its main branch.

    main carries TOOL_VERSION 1.2.3 with the annotated tag verifier-v1.2.3; a
    branch that is not on main carries TOOL_VERSION 2.0.0 with the lightweight
    tag verifier-v2.0.0. Every verify_evidence_pack.py written here leaves a
    marker at $VERIFIER_TAG_EXECUTION_MARKER if it is ever executed.
    """
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, tmp_path, "init", "--initial-branch=main")
    main_sha = _commit_verifier(seed, tmp_path, "1.2.3", "main verifier 1.2.3")
    _git(seed, tmp_path, "tag", "-a", "verifier-v1.2.3", "-m", "verifier release 1.2.3", main_sha)

    _git(seed, tmp_path, "checkout", "-b", "offmain")
    off_main_sha = _commit_verifier(seed, tmp_path, "2.0.0", "off-main verifier 2.0.0")
    _git(seed, tmp_path, "tag", "verifier-v2.0.0", off_main_sha)
    _git(seed, tmp_path, "checkout", "main")

    origin = tmp_path / "origin.git"
    _git(tmp_path, tmp_path, "clone", "--bare", str(seed), str(origin))
    work = tmp_path / "work"
    _git(tmp_path, tmp_path, "clone", str(origin), str(work))
    return {"origin": origin, "work": work, "main_sha": main_sha, "off_main_sha": off_main_sha}


def _python3_shim_dir(tmp_path: Path) -> Path:
    shim_dir = tmp_path / "python3-bin"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "python3"
    python_exe = Path(sys.executable).as_posix()
    shim.write_text(f'#!/usr/bin/env bash\nexec "{python_exe}" "$@"\n', encoding="utf-8", newline="\n")
    return shim_dir


def _run_workflow_bash_step(
    tmp_path: Path,
    script: str,
    *,
    cwd: Path,
    extra_env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the workflow step")
    script_path = tmp_path / "workflow-step.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")
    shim_dir = _python3_shim_dir(tmp_path)
    path = str(shim_dir) + os.pathsep + os.environ.get("PATH", "")
    env = _git_test_env(tmp_path, {"PATH": path, **extra_env})
    return subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
        [bash, script_path.as_posix()],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _verify_version_step(name: str) -> dict[str, Any]:
    return _step_named(_load_workflow(RELEASE_WORKFLOW)["jobs"]["verify-version"], name)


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

    # parse_tool_version parses the constant from TEXT only (it never executes
    # the text); this is how the release workflow reads a tag commit's script.
    assert module.parse_tool_version('X = 1\nTOOL_VERSION = "4.5.6"\n', "tag blob") == "4.5.6"
    with pytest.raises(SystemExit, match="TOOL_VERSION not found in <stdin>"):
        module.parse_tool_version("X = 1\n", "<stdin>")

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

    # --print-version-from-stdin parses TOOL_VERSION from TEXT on stdin and
    # never executes the text: the release workflow feeds it `git show`.
    stdin_run = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), "--print-version-from-stdin"],
        cwd=REPO_ROOT,
        input='X = 1\nTOOL_VERSION = "6.7.8"\n',
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stdin_run.returncode == 0, stdin_run.stderr
    assert stdin_run.stdout.strip() == "6.7.8"
    stdin_missing = subprocess.run(  # noqa: S603 - fixed repository script under test
        [sys.executable, str(BUILD_SCRIPT), "--print-version-from-stdin"],
        cwd=REPO_ROOT,
        input="X = 1\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert stdin_missing.returncode != 0
    assert "TOOL_VERSION not found" in stdin_missing.stderr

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

    # The release workflow has NO push (tag) trigger: a tag push would run the
    # workflow file as it exists at the tag commit, so an off-main tag commit
    # carrying an edited workflow would run its edited copy.
    triggers = _triggers(_load_workflow(RELEASE_WORKFLOW))
    assert "push" not in triggers
    assert module.RELEASE_TAG_PREFIX == "verifier-v"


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
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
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
    assert job["permissions"] == {"contents": "read", "id-token": "write"}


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
    windows_sign = names.index("Sign the Windows binary with Azure Trusted Signing")
    windows_verify = names.index("Verify the Windows Authenticode signature")
    macos_sign = names.index("Sign and notarize the macOS binary and verify signature and notarization")
    assert windows_sign < windows_verify < smoke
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

    gate = _step_named(job, "Gate the Windows signing credentials")
    assert gate["id"] == "windows-signing-gate"
    assert gate["if"] == "matrix.os_name == 'windows'"
    assert gate["shell"] == "pwsh"
    assert gate["env"] == {
        "AZURE_CLIENT_ID": "${{ secrets.AZURE_CLIENT_ID }}",
        "AZURE_TENANT_ID": "${{ secrets.AZURE_TENANT_ID }}",
        "AZURE_SUBSCRIPTION_ID": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
        "REQUIRE_SIGNING": "${{ inputs.require_signing }}",
    }
    gate_script = gate["run"]
    assert "$required = @('AZURE_CLIENT_ID', 'AZURE_TENANT_ID', 'AZURE_SUBSCRIPTION_ID')" in gate_script
    # Case 1 - the WHOLE Windows group is empty: require_signing true fails
    # loudly; require_signing false warns loudly and continues unsigned.
    all_empty_open = "if ($present.Count -eq 0) {"
    assert all_empty_open in gate_script
    partial_open = "if ($missing.Count -gt 0) {"
    assert partial_open in gate_script
    all_empty_branch = gate_script[gate_script.index(all_empty_open) : gate_script.index(partial_open)]
    assert "if ($env:REQUIRE_SIGNING -eq 'true') {" in all_empty_branch
    assert "::error::" in all_empty_branch
    assert "require_signing is true" in all_empty_branch
    assert "exit 1" in all_empty_branch
    assert "::warning::" in all_empty_branch
    assert "require_signing is false" in all_empty_branch
    assert "UNSIGNED" in all_empty_branch
    assert "sign=false" in all_empty_branch
    assert "exit 0" in all_empty_branch
    # Case 2 - ANY secret present but the group incomplete: fail loudly.
    partial_branch = gate_script[gate_script.index(partial_open) :]
    assert "::error::" in partial_branch
    assert "incomplete" in partial_branch
    assert "exit 1" in partial_branch
    # Case 3 - complete: emit sign=true for the login/sign/verify steps.
    assert "sign=true" in gate_script

    login = _step_named(job, "Log in to Azure (OIDC)")
    sign = _step_named(job, "Sign the Windows binary with Azure Trusted Signing")
    verify = _step_named(job, "Verify the Windows Authenticode signature")
    expected_condition = "matrix.os_name == 'windows' && steps.windows-signing-gate.outputs.sign == 'true'"
    assert login["if"] == expected_condition
    assert sign["if"] == expected_condition
    assert verify["if"] == expected_condition
    assert str(login["uses"]).startswith(f"azure/login@{AZURE_LOGIN_ACTION_SHA}")
    assert login["with"] == {
        "client-id": "${{ secrets.AZURE_CLIENT_ID }}",
        "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
        "subscription-id": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
    }
    assert str(sign["uses"]).startswith(f"Azure/trusted-signing-action@{TRUSTED_SIGNING_ACTION_SHA}")
    assert sign["with"] == {
        "endpoint": "https://eus.codesigning.azure.net/",
        "signing-account-name": "farnasigning",
        "certificate-profile-name": "farna-public-trust",
        "files-folder": "dist/release",
        "file-digest": "SHA256",
        "timestamp-rfc3161": "http://timestamp.acs.microsoft.com",
        "timestamp-digest": "SHA256",
    }
    assert verify["shell"] == "pwsh"
    verify_script = verify["run"]
    assert "Get-AuthenticodeSignature -LiteralPath $binary" in verify_script
    assert "if ($signature.Status -ne 'Valid')" in verify_script
    assert "SignerCertificate" in verify_script
    assert "throw" in verify_script

    names = _step_names(job)
    assert names.index("Gate the Windows signing credentials") < names.index("Log in to Azure (OIDC)")
    assert names.index("Log in to Azure (OIDC)") < names.index("Sign the Windows binary with Azure Trusted Signing")
    assert names.index("Sign the Windows binary with Azure Trusted Signing") < names.index("Verify the Windows Authenticode signature")
    assert "Import-PfxCertificate" not in text
    assert "signtool" not in text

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
    assert "macos_secrets=(MACOS_DEVELOPER_ID_CERTIFICATE_P12 MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD MACOS_NOTARY_API_KEY_P8 MACOS_NOTARY_KEY_ID MACOS_NOTARY_ISSUER_ID)" in mac_script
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
    # temporary keychain to the search list and pass --keychain, verify, notarize
    # with the notary API key.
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
    assert '--key "$notary_key"' in mac_script
    assert '--key-id "$MACOS_NOTARY_KEY_ID"' in mac_script
    assert '--issuer "$MACOS_NOTARY_ISSUER_ID"' in mac_script
    assert "--apple-id" not in mac_script
    assert "--team-id" not in mac_script
    assert "--password" not in mac_script
    assert "--wait --output-format json" in mac_script
    assert 'if status != "Accepted":' in mac_script
    assert 'security import "$p12" -P "$MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD"' in mac_script
    assert 'chmod 600 "$notary_key"' in mac_script
    # The P12 and notary key are decoded from environment variables inside a
    # script, never passed on a command line (the base64 blobs are read from
    # os.environ).
    assert 'os.environ["MACOS_DEVELOPER_ID_CERTIFICATE_P12"]' in mac_script
    assert 'os.environ["MACOS_NOTARY_API_KEY_P8"]' in mac_script
    assert '"$MACOS_DEVELOPER_ID_CERTIFICATE_P12"' not in mac_script
    assert '"$MACOS_NOTARY_API_KEY_P8"' not in mac_script

    # No secret literal is hard-coded: every secret-bearing env value is an expression.
    for step in (gate, macos):
        for key, value in step["env"].items():
            if key == "REQUIRE_SIGNING":
                assert value == "${{ inputs.require_signing }}"
                continue
            assert re.fullmatch(r"\$\{\{ secrets\.[A-Z0-9_]+ \}\}", value), value
    assert "BEGIN CERTIFICATE" not in text
    assert "BEGIN PRIVATE KEY" not in text


def test_no_invented_signing_secret_names_remain_in_the_verifier_workflows() -> None:
    """FAR-3448: the verifier workflows read only the repository's existing signing secret names."""
    invented = _invented_secret_names()
    allowed = EXPECTED_CALL_SECRETS | {"MINISIGN_SECRET_KEY", "PYPI_TOKEN"}
    for path in (WORKFLOW, CI_WORKFLOW, RELEASE_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        for name in invented:
            assert name not in text, f"{path.name} references the invented signing secret {name}"
        referenced = set(re.findall(r"secrets\.([A-Z0-9_]+)", text))
        unexpected = referenced - allowed
        assert not unexpected, f"{path.name} references unexpected secret(s): {sorted(unexpected)}"
    binaries_text = WORKFLOW.read_text(encoding="utf-8")
    release_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    for name in EXPECTED_CALL_SECRETS:
        assert f"secrets.{name}" in binaries_text
        assert f"secrets.{name}" in release_text


def test_the_release_workflow_has_no_push_trigger_and_dispatches_from_main_with_a_required_version_input() -> None:
    """A trusted workflow definition: dispatch only, from the default branch, with a required version input."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    triggers = _triggers(workflow)

    # A `push: tags` trigger (or a dispatch on a tag ref) runs the workflow file
    # AS IT EXISTS AT THAT REF, so an off-main tag commit carrying an edited
    # workflow file would run its edited copy and no in-workflow gate could
    # stop it. The release is therefore dispatch-only from the default branch.
    assert "push" not in triggers, "verifier-release.yml must NOT declare a push trigger: a verifier-v* tag push would run the workflow file at the tag commit"
    assert set(triggers) == {"workflow_dispatch"}

    dispatch = triggers["workflow_dispatch"]
    assert isinstance(dispatch, dict)
    inputs = dispatch["inputs"]
    assert set(inputs) == {"version"}
    version_input = inputs["version"]
    assert version_input["required"] is True, "the version dispatch input must be required"
    assert version_input["type"] == "string"
    assert str(version_input["description"]).strip()

    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    # The version input is consumed via an env variable, never interpolated into
    # a shell script; the dispatch ref check fails closed on anything but main.
    assert "REQUESTED_VERSION: ${{ inputs.version }}" in text
    assert "REF: ${{ github.ref }}" in text
    assert "refs/heads/main" in text

    # Concurrency is keyed per NORMALISED version at job level (the version is
    # normalised inside verify-version, so the raw input cannot be the key) and
    # is never cancellable: a release must never be cancelled by a later run
    # for the same version.
    assert "concurrency" not in workflow
    build_concurrency = workflow["jobs"]["build"]["concurrency"]
    release_concurrency = workflow["jobs"]["release"]["concurrency"]
    for job_concurrency in (build_concurrency, release_concurrency):
        assert job_concurrency["cancel-in-progress"] is False
        assert "needs.verify-version.outputs.version" in str(job_concurrency["group"])
        assert "ref_name" not in str(job_concurrency["group"])
        assert str(job_concurrency["group"]).startswith("verifier-release-")
    assert build_concurrency["group"] != release_concurrency["group"], "build and release must not share a concurrency group within one run"

    ci_concurrency = _load_workflow(CI_WORKFLOW)["concurrency"]
    assert str(ci_concurrency["group"]).startswith("verifier-ci-")
    assert ci_concurrency["cancel-in-progress"] is True
    assert ci_concurrency["group"] != build_concurrency["group"]
    assert ci_concurrency["group"] != release_concurrency["group"]

    # The reusable workflow itself carries no concurrency group that could share
    # a cancel-with-the-caller group.
    assert "concurrency" not in _workflow()


def test_a_dispatch_from_a_non_main_ref_fails_closed_and_the_version_input_is_required_and_normalised(tmp_path: Path) -> None:
    """Only a workflow_dispatch from refs/heads/main with a valid version input may proceed."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    step = _step_named(job, "Validate the dispatch ref and the requested version")
    assert step["id"] == "request"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert step["env"]["REF"] == "${{ github.ref }}"
    assert step["env"]["REQUESTED_VERSION"] == "${{ inputs.version }}"
    script = step["run"]
    assert "refs/heads/main" in script

    bash = _working_bash()
    if bash is None:
        pytest.skip("no working bash interpreter available to execute the dispatch-ref validation")
    script_path = tmp_path / "request.sh"
    script_path.write_text(script, encoding="utf-8", newline="\n")

    def run(event_name: str, ref: str, version: str, output_name: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        output = tmp_path / output_name
        result = subprocess.run(  # noqa: S603 - fixed interpreter running workflow-owned shell
            [bash, script_path.as_posix()],
            env={
                **os.environ,
                "EVENT_NAME": event_name,
                "REF": ref,
                "REQUESTED_VERSION": version,
                "GITHUB_OUTPUT": output.as_posix(),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return result, output

    for index, ref in enumerate(("refs/tags/verifier-v1.2.3", "refs/heads/feature", "refs/pull/12/merge")):
        refused, refused_output = run("workflow_dispatch", ref, "1.2.3", f"refused-{index}.txt")
        assert refused.returncode != 0, f"a dispatch from {ref} must fail closed"
        combined = refused.stdout + refused.stderr
        assert "refs/heads/main" in combined
        assert ref in combined
        assert not refused_output.exists(), "a refused dispatch must not write any output"

    wrong_event, wrong_event_output = run("push", "refs/heads/main", "1.2.3", "wrong-event.txt")
    assert wrong_event.returncode != 0, "a non-workflow_dispatch event must fail closed"
    assert "workflow_dispatch" in wrong_event.stdout + wrong_event.stderr
    assert not wrong_event_output.exists()

    for index, raw in enumerate(("", "   ", "verifier-v")):
        empty, empty_output = run("workflow_dispatch", "refs/heads/main", raw, f"empty-{index}.txt")
        assert empty.returncode != 0, f"version input {raw!r} must be refused"
        assert "required" in empty.stdout + empty.stderr
        assert not empty_output.exists()

    for index, raw in enumerate(("not-a-version", "1.2", "verifier-v1.2", "refs/tags/verifier-v1.2.3")):
        malformed, malformed_output = run("workflow_dispatch", "refs/heads/main", raw, f"malformed-{index}.txt")
        assert malformed.returncode != 0, f"version input {raw!r} must be refused"
        assert "bare semver" in malformed.stdout + malformed.stderr
        assert not malformed_output.exists()

    accepted_cases = (("1.2.3", "1.2.3"), ("verifier-v1.2.3", "1.2.3"), ("  verifier-v1.2.3  ", "1.2.3"), ("1.2.3-rc1", "1.2.3-rc1"))
    for index, (raw, expected) in enumerate(accepted_cases):
        accepted, accepted_output = run("workflow_dispatch", "refs/heads/main", raw, f"accepted-{index}.txt")
        assert accepted.returncode == 0, accepted.stdout + accepted.stderr
        written = accepted_output.read_text(encoding="utf-8")
        assert f"version={expected}" in written
        assert f"tag=verifier-v{expected}" in written


def test_the_release_workflow_resolves_and_proves_the_tag_before_checking_it_out_and_passes_the_sha_on() -> None:
    """verify-version resolves the tag with git, reads its TOOL_VERSION as text, proves ancestry, then checks it out."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["verify-version"]
    assert job["timeout-minutes"] > 0, "verify-version needs a bounded timeout"
    assert job["outputs"]["version"] == "${{ steps.check.outputs.version }}"
    assert job["outputs"]["sha"] == "${{ steps.resolve.outputs.sha }}"
    assert "ref" not in job["outputs"]
    names = _step_names(job)

    request_name = "Validate the dispatch ref and the requested version"
    main_checkout_name = "Check out the dispatched default-branch commit"
    resolve_name = "Resolve the tag commit and read its TOOL_VERSION without running tag code"
    ancestry_name = "Prove the tag commit is reachable from origin/main"
    tag_checkout_name = "Check out the verified tag commit"
    check_name = "Assert TOOL_VERSION and require the committed signing key"
    request_index = names.index(request_name)
    main_checkout_index = names.index(main_checkout_name)
    resolve_index = names.index(resolve_name)
    ancestry_index = names.index(ancestry_name)
    tag_checkout_index = names.index(tag_checkout_name)
    check_index = names.index(check_name)

    # Ordering: validate -> check out the default-branch tree -> resolve the tag
    # with git and read TOOL_VERSION as text -> prove ancestry -> check out the
    # tag SHA -> run the repository helper.
    assert request_index == 0
    assert request_index < main_checkout_index < resolve_index < ancestry_index < tag_checkout_index < check_index

    checkouts = [(index, step) for index, step in enumerate(job["steps"]) if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 2
    main_checkout = checkouts[0][1]
    assert checkouts[0][0] == main_checkout_index
    # The first checkout is the dispatched default-branch commit (the trusted
    # tree): it names no ref (so it is the dispatched commit, never a tag ref)
    # and fetches full history so the tag commit's tree can be read with git show.
    assert "ref" not in (main_checkout.get("with") or {}), "the first checkout must be the dispatched default-branch commit, not a tag ref"
    assert main_checkout["with"]["persist-credentials"] is False
    assert main_checkout["with"]["fetch-depth"] == 0
    tag_checkout = checkouts[1][1]
    assert checkouts[1][0] == tag_checkout_index
    assert tag_checkout_index > ancestry_index, "the tag commit must not be checked out before the ancestry gate has run"
    assert tag_checkout["with"]["ref"] == "${{ steps.resolve.outputs.sha }}"
    assert "refs/tags" not in str(tag_checkout["with"]["ref"])
    assert tag_checkout["with"]["persist-credentials"] is False

    resolve = _step_named(job, resolve_name)
    assert resolve["id"] == "resolve"
    assert resolve["env"]["TAG"] == "${{ steps.request.outputs.tag }}"
    assert resolve["env"]["VERSION"] == "${{ steps.request.outputs.version }}"
    assert "GITHUB_TOKEN" not in (resolve.get("env") or {}), "the resolve step needs no token"
    resolve_script = resolve["run"]
    # The tag is resolved with git ONLY: peeled ^{} with a lightweight fallback.
    assert 'sha="$(git ls-remote origin "refs/tags/${tag}^{}" | awk \'{print $1}\')"' in resolve_script
    assert 'sha="$(git ls-remote origin "refs/tags/${tag}" | awk \'{print $1}\')"' in resolve_script
    assert "does not exist on origin" in resolve_script
    # TOOL_VERSION is read from the tag commit's blob with `git show` and parsed
    # as text by the trusted main-checkout helper.
    assert 'git show "${sha}:scripts/verify_evidence_pack.py"' in resolve_script
    assert "python3 scripts/build_verifier_binary.py --print-version-from-stdin" in resolve_script
    assert 'if [ "$tag_version" != "$version" ]' in resolve_script
    assert "TOOL_VERSION ${tag_version}" in resolve_script
    assert "not been checked out or executed" in resolve_script
    assert 'echo "sha=${sha}"' in resolve_script
    # Nothing from the tag commit is executed here.
    assert "python3 scripts/verify_evidence_pack.py" not in resolve_script
    assert "bash scripts/verify_evidence_pack.py" not in resolve_script
    assert "./scripts/verify_evidence_pack.py" not in resolve_script
    assert "git checkout" not in resolve_script
    assert "git switch" not in resolve_script

    ancestry = _step_named(job, ancestry_name)
    assert ancestry["id"] == "ancestry"
    assert ancestry["env"]["TAG"] == "${{ steps.request.outputs.tag }}"
    assert ancestry["env"]["SHA"] == "${{ steps.resolve.outputs.sha }}"
    assert ancestry["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    ancestry_script = ancestry["run"]
    # The token reaches git through environment-based config, never `-c` on the
    # argv (where it would be visible in the process list).
    assert "git -c" not in ancestry_script
    assert "export GIT_CONFIG_COUNT=1" in ancestry_script
    assert "export GIT_CONFIG_KEY_0=http.extraheader" in ancestry_script
    assert 'export GIT_CONFIG_VALUE_0="${token_header}"' in ancestry_script
    assert "unset GITHUB_TOKEN token_header" in ancestry_script
    assert "fetch --no-tags origin +refs/heads/main:refs/remotes/origin/main" in ancestry_script
    assert "unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0" in ancestry_script
    assert 'git merge-base --is-ancestor "$sha" refs/remotes/origin/main' in ancestry_script
    assert "not reachable from origin/main" in ancestry_script
    assert "build_verifier_binary.py" not in ancestry_script
    assert "python" not in ancestry_script
    # The GitHub token is confined to the single step that fetches main.
    token_steps = [str(step.get("name")) for step in job["steps"] if "GITHUB_TOKEN" in (step.get("env") or {})]
    assert token_steps == [ancestry_name]

    check = _step_named(job, check_name)
    assert check["id"] == "check"
    assert check["env"]["SHA"] == "${{ steps.resolve.outputs.sha }}"
    assert check["env"]["VERSION"] == "${{ steps.request.outputs.version }}"
    assert "GITHUB_TOKEN" not in check["env"], "the helper must not receive a GitHub token"
    check_script = check["run"]
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in check_script
    assert "scripts/build_verifier_binary.py --print-release-assets" in check_script
    assert '"$GITHUB_OUTPUT"' in check_script

    # No step before the ancestry gate executes the verifier script or checks
    # out a tag ref; the ancestry check precedes the tag checkout and the helper.
    for step in job["steps"][:ancestry_index]:
        run = str(step.get("run") or "")
        assert "python3 scripts/verify_evidence_pack.py" not in run
        assert "scripts/farna-verifier.spec" not in run
    for step in job["steps"][:tag_checkout_index]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert "ref" not in (step.get("with") or {}), "no checkout before the ancestry gate may name a ref (the tag ref must wait for the gate)"
    ordered = "\n".join(str(step.get("run") or "") for step in job["steps"])
    assert ordered.index("git merge-base --is-ancestor") < ordered.index("python3 scripts/build_verifier_binary.py --check-release-version")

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


def test_the_resolve_step_reads_tool_version_from_the_tag_blob_without_executing_tag_code(tmp_path: Path) -> None:
    """TOOL_VERSION comes from `git show <sha>:scripts/verify_evidence_pack.py`; tag code never runs."""
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "resolve-output.txt"
    marker = tmp_path / "tag-code-executed.marker"

    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v1.2.3",
            "VERSION": "1.2.3",
            "GITHUB_OUTPUT": output.as_posix(),
            "VERIFIER_TAG_EXECUTION_MARKER": marker.as_posix(),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    written = output.read_text(encoding="utf-8")
    assert f"sha={fixture['main_sha']}" in written
    # The scripts/verify_evidence_pack.py in the tree would leave a marker if it
    # were ever executed; the step only reads the tag commit's blob with git show
    # and parses the constant as text.
    assert not marker.exists(), "the resolve step executed scripts/verify_evidence_pack.py; the tag script must only be read as a git blob and parsed as text"

    # The lightweight-tag fallback (no peeled ^{} line) resolves the same way.
    lightweight_output = tmp_path / "resolve-lightweight-output.txt"
    lightweight = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v2.0.0",
            "VERSION": "2.0.0",
            "GITHUB_OUTPUT": lightweight_output.as_posix(),
            "VERIFIER_TAG_EXECUTION_MARKER": marker.as_posix(),
        },
    )
    assert lightweight.returncode == 0, lightweight.stdout + lightweight.stderr
    assert f"sha={fixture['off_main_sha']}" in lightweight_output.read_text(encoding="utf-8")
    assert not marker.exists()


def test_the_resolve_step_fails_when_the_tag_does_not_exist(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "missing-tag-output.txt"
    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={"TAG": "verifier-v9.9.9", "VERSION": "9.9.9", "GITHUB_OUTPUT": output.as_posix()},
    )
    assert result.returncode != 0, "a missing tag must fail the resolve step"
    combined = result.stdout + result.stderr
    assert "does not exist on origin" in combined
    assert "verifier-v9.9.9" in combined
    assert not output.exists()


def test_the_resolve_step_fails_when_the_tag_commit_tool_version_differs_from_the_requested_version(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    resolve = _verify_version_step("Resolve the tag commit and read its TOOL_VERSION without running tag code")
    output = tmp_path / "mismatch-output.txt"
    result = _run_workflow_bash_step(
        tmp_path,
        resolve["run"],
        cwd=fixture["work"],
        extra_env={"TAG": "verifier-v1.2.3", "VERSION": "1.3.0", "GITHUB_OUTPUT": output.as_posix()},
    )
    assert result.returncode != 0, "a tag whose TOOL_VERSION disagrees with the requested version must fail"
    combined = result.stdout + result.stderr
    assert "TOOL_VERSION 1.2.3" in combined
    assert "the requested version is 1.3.0" in combined
    assert not output.exists()


def test_the_ancestry_step_rejects_an_off_main_tag_commit_and_accepts_one_on_main(tmp_path: Path) -> None:
    fixture = _make_release_fixture(tmp_path)
    ancestry = _verify_version_step("Prove the tag commit is reachable from origin/main")

    off_main = _run_workflow_bash_step(
        tmp_path,
        ancestry["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v2.0.0",
            "SHA": fixture["off_main_sha"],
            "GITHUB_TOKEN": "test-token-not-a-real-secret",
        },
    )
    assert off_main.returncode != 0, "a tag commit that is not reachable from origin/main must fail closed"
    off_main_output = off_main.stdout + off_main.stderr
    assert "not reachable from origin/main" in off_main_output
    assert fixture["off_main_sha"] in off_main_output

    on_main = _run_workflow_bash_step(
        tmp_path,
        ancestry["run"],
        cwd=fixture["work"],
        extra_env={
            "TAG": "verifier-v1.2.3",
            "SHA": fixture["main_sha"],
            "GITHUB_TOKEN": "test-token-not-a-real-secret",
        },
    )
    assert on_main.returncode == 0, on_main.stdout + on_main.stderr
    assert "reachable from origin/main" in on_main.stdout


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


def test_the_release_workflow_publishes_the_verifier_wheel_to_pypi() -> None:
    """FAR-3448: a verifier release builds, checks, publishes and verifies the farna-verifier wheel."""
    workflow = _load_workflow(RELEASE_WORKFLOW)
    job = workflow["jobs"]["publish-pypi"]
    names = _step_names(job)

    assert set(job["needs"]) == {"verify-version", "release"}
    assert job["environment"] == PYPI_ENVIRONMENT
    assert job["env"]["VERSION"] == "${{ needs.verify-version.outputs.version }}"
    assert job["env"]["RELEASE_SHA"] == "${{ needs.verify-version.outputs.sha }}"
    assert job["permissions"] == {"contents": "read"}
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["group"] == "verifier-release-pypi-${{ needs.verify-version.outputs.version }}"
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ needs.verify-version.outputs.sha }}"
    assert "refs/tags" not in str(checkout["with"]["ref"])
    assert "outputs.ref" not in str(checkout["with"]["ref"])

    assert_commit = _step_named(job, "Assert the checkout is the verified commit and the version matches TOOL_VERSION")
    assert "git rev-parse HEAD" in assert_commit["run"]
    assert 'if [ "$head_sha" != "${RELEASE_SHA}" ]' in assert_commit["run"]
    assert "python3 scripts/build_verifier_binary.py --check-release-version" in assert_commit["run"]
    assert 'check-release-version "${VERSION}"' in assert_commit["run"]

    build = _step_named(job, "Build the farna-verifier distributions")
    assert build["working-directory"] == "packaging/farna-verifier"
    assert "uv build" in build["run"]
    assert "uvx --no-build --from twine==7.0.0 twine check dist/*" in build["run"]

    metadata = _step_named(job, "Assert the built wheel name and version match this release")
    assert metadata["working-directory"] == "packaging/farna-verifier"
    assert 'metadata["Name"] != "farna-verifier"' in metadata["run"]
    assert 'metadata["Version"] != version' in metadata["run"]
    assert 'os.environ["VERSION"]' in metadata["run"]

    state = _step_named(job, "Check whether this version is already published on PyPI")
    assert state["id"] == "pypi-state"
    state_script = state["run"]
    assert "scripts/pypi_publication_state.py" in state_script
    assert "--package farna-verifier" in state_script
    assert '--version "$VERSION"' in state_script
    assert 'case "$STATE_RC" in' in state_script
    assert 'echo "publish=false" >> "$GITHUB_OUTPUT"' in state_script
    assert "already published on PyPI with the same file set; skipping the upload." in state_script
    assert 'echo "publish=true" >> "$GITHUB_OUTPUT"' in state_script
    assert "not published on PyPI yet" in state_script
    assert "Could not determine the PyPI publication state" in state_script

    publish = _step_named(job, "Publish farna-verifier to PyPI")
    assert publish["if"] == "steps.pypi-state.outputs.publish == 'true'"
    assert str(publish["uses"]).startswith(f"pypa/gh-action-pypi-publish@{PYPI_PUBLISH_ACTION_SHA}")
    assert publish["with"] == {
        "packages-dir": "packaging/farna-verifier/dist",
        "attestations": False,
        "password": "${{ secrets.PYPI_TOKEN }}",
    }

    verify = _step_named(job, "Verify the PyPI publication after upload")
    assert verify["if"] == "steps.pypi-state.outputs.publish == 'true'"
    assert verify["working-directory"] == "packaging/farna-verifier"
    verify_script = verify["run"]
    assert "scripts/pypi_publication_state.py" in verify_script
    assert "--package farna-verifier" in verify_script
    assert "MAX_POLLS=10" in verify_script
    assert "did not appear on PyPI within" in verify_script
    assert 'if [ "$LOCAL_FILES" != "$PUBLISHED_FILES" ]' in verify_script
    assert "different file set than this build after upload" in verify_script
    assert 'f"https://pypi.org/pypi/farna-verifier/{version}/json"' in verify_script
    assert 'entry.get("digests")' in verify_script
    assert "published.get(name) != digest" in verify_script

    assert names.index("Build the farna-verifier distributions") < names.index("Check whether this version is already published on PyPI")
    assert names.index("Check whether this version is already published on PyPI") < names.index("Publish farna-verifier to PyPI")
    assert names.index("Publish farna-verifier to PyPI") < names.index("Verify the PyPI publication after upload")


def test_the_docs_state_the_operator_requirements_and_the_dispatch_from_main_model() -> None:
    """The docs must state the main-branch dispatch model and the operator requirements accurately."""
    docs = (REPO_ROOT / "docs" / "offline-verifiable-evidence.md").read_text(encoding="utf-8")
    flat = " ".join(docs.split())

    # The old tag-ref model claims must be gone: the ref-name restriction is not
    # the control, and the release is not tag-only.
    assert "live in the protected GitHub Environment" not in flat
    assert "restricted to `verifier-v*` tag refs" not in flat
    assert "The verifier release is tag-only" not in flat
    assert "no version input" not in flat
    assert "dispatch from a branch is refused" not in flat
    assert "the build-provenance attestation's commit SHA is the tag commit" not in flat
    # The old environment-secret claims and invented secret names must be gone.
    assert "seven Windows and macOS platform signing credentials there as environment secrets" not in flat
    assert "a same-repo pull request (whose ref is not `main`) cannot reach its secrets" not in flat
    assert "`MINISIGN_SECRET_KEY` remains repository-scoped today" not in flat
    for name in _invented_secret_names():
        assert name not in flat, f"the docs must not name the invented signing secret {name}"

    # Dispatch-from-main model and how to run it.
    assert "has no `push` trigger and accepts only a `workflow_dispatch` from `main`" in flat
    assert 'select the `main` branch in the "Use workflow from" picker' in flat
    assert "supply the required `version` input" in flat
    assert "any other dispatch ref fails closed" in flat
    assert "reads `TOOL_VERSION` from that tag commit's `scripts/verify_evidence_pack.py` with `git show`" in flat
    assert "without executing anything from the tag" in flat
    assert "an ancestor of `origin/main`" in flat
    assert "The build and release jobs receive that verified SHA, never the mutable tag" in flat

    # Attestation honesty: the run's main commit vs the verified tag SHA built.
    assert "The attestation names the run's main commit, not the tag commit" in flat
    assert "the binaries are built from the verified tag SHA" in flat
    assert "the dispatched default-branch commit that ran the reviewed workflow definition" in flat

    # Approval gate + reused repository signing credentials (no new credentials).
    assert "requires an operator to create the GitHub Environment `verifier-release` restricted to the `main` branch, with required reviewers set" in flat
    assert "required reviewers are mandatory" in flat
    assert "That environment is the approval gate" in flat
    assert "No new signing credentials are needed" in flat
    assert "reuses the repository's existing release signing credentials" in flat
    for name in (
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
        "MACOS_DEVELOPER_ID_CERTIFICATE_P12",
        "MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD",
        "MACOS_NOTARY_API_KEY_P8",
        "MACOS_NOTARY_KEY_ID",
        "MACOS_NOTARY_ISSUER_ID",
    ):
        assert name in flat, f"the docs must name the reused repository secret {name}"
    assert "`MINISIGN_SECRET_KEY` is likewise repository-scoped today" in flat
    assert "like the product release workflows" in flat
    assert "moving shared secrets into a protected environment for every release workflow is tracked under FAR-3432" in flat

    # PyPI wheel publication.
    assert "A verifier release also publishes the standalone `farna-verifier` wheel to PyPI" in flat
    assert "packaging/farna-verifier" in flat
    assert "checked with `twine check`" in flat
    assert "skipped with a clear message when that version is already on PyPI" in flat
    assert "published file set and SHA-256 digests" in flat
    assert "`pypi` environment" in flat

    # The tag ruleset is the closure for a force-move; the rechecks are detection.
    assert "repository tag ruleset" in flat
    assert "blocking force-push and deletion of `refs/tags/verifier-v*`" in flat
    assert "closure for a force-moved tag" in flat
    assert "are detection of a move, not prevention" in flat
